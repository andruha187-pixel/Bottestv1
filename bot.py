import logging
from dataclasses import asdict
import signal
import threading
import time

from config import DECISION_INTERVAL, HEARTBEAT_INTERVAL, LOG_FILE, MARKET_REFRESH_INTERVAL
from database import init_database, insert_paper_trade, insert_snapshot, upsert_market, upsert_result
from feeds import (
    discover_current_markets, fetch_books, latest_reference, reference_change,
    start_binance, stop as stop_feeds,
)
from models import Market, Portfolio
from strategy import apply_decision, choose_decision
from telegram_bot import send_message, start_polling, stop as stop_telegram

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler(LOG_FILE, encoding="utf-8")],
)
logger = logging.getLogger("PAPER_BOT")
STOP = threading.Event()


def shutdown(*_args) -> None:
    STOP.set()
    stop_feeds()
    stop_telegram()


def portfolio_text(portfolio: Portfolio) -> str:
    return (
        f"UP {portfolio.up_qty:.2f} / ${portfolio.up_spent:.2f}\n"
        f"DOWN {portfolio.down_qty:.2f} / ${portfolio.down_spent:.2f}\n"
        f"PnL UP: ${portfolio.pnl_if_up:+.2f}\n"
        f"PnL DOWN: ${portfolio.pnl_if_down:+.2f}\n"
        f"Worst: ${portfolio.worst_pnl:+.2f}"
    )


def main() -> None:
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    init_database()
    start_binance()
    start_polling()
    send_message("🧪 Paper Rebalancer запущен. Реальные ордера отключены.")

    markets: dict[str, Market] = {}
    portfolios: dict[str, Portfolio] = {}
    last_market_refresh = 0.0
    last_decision = 0.0
    last_heartbeat = 0.0

    while not STOP.is_set():
        now = time.time()
        try:
            if now - last_market_refresh >= MARKET_REFRESH_INTERVAL:
                discovered = discover_current_markets()
                for coin, market in discovered.items():
                    markets[coin] = market
                    portfolios.setdefault(
                        market.condition_id,
                        Portfolio(condition_id=market.condition_id, coin=market.coin),
                    )
                    upsert_market(asdict(market), now)
                last_market_refresh = now

            if now - last_decision >= DECISION_INTERVAL and markets:
                books = fetch_books(list(markets.values()))
                for coin, market in list(markets.items()):
                    portfolio = portfolios.setdefault(
                        market.condition_id,
                        Portfolio(condition_id=market.condition_id, coin=coin),
                    )
                    pair = books.get(market.condition_id, {})
                    up = pair.get("UP")
                    down = pair.get("DOWN")
                    if not up or not down:
                        continue
                    market_second = now - market.start_timestamp
                    ref = latest_reference(coin)
                    change5 = reference_change(coin, 5)
                    change20 = reference_change(coin, 20)
                    insert_snapshot({
                        "timestamp": now, "condition_id": market.condition_id, "coin": coin,
                        "market_second": market_second, "reference_price": ref,
                        "reference_change_5s": change5, "reference_change_20s": change20,
                        "up_bid": up.bid, "up_ask": up.ask, "up_spread": up.spread,
                        "down_bid": down.bid, "down_ask": down.ask, "down_spread": down.spread,
                    })
                    decision = choose_decision(now, market, portfolio, up, down, change5, change20)
                    if decision:
                        apply_decision(portfolio, decision, now)
                        insert_paper_trade({
                            "timestamp": now, "condition_id": market.condition_id, "coin": coin,
                            "side": decision.side, "price": decision.price,
                            "quantity": decision.quantity, "cost": decision.price * decision.quantity,
                            "score": decision.score, "reason": decision.reason,
                            "before_json": decision.before, "after_json": decision.after,
                        })
                        message = (
                            f"🧪 PAPER BUY {decision.side} | {coin}\n\n"
                            f"{market.title}\n"
                            f"Цена: ${decision.price:.4f}\n"
                            f"Количество: {decision.quantity:.2f}\n"
                            f"Score: {decision.score:.3f}\n"
                            f"Причина: {decision.reason}\n\n"
                            f"{portfolio_text(portfolio)}"
                        )
                        logger.info(message.replace("\n", " | "))
                        send_message(message)

                    if now >= market.end_timestamp and not portfolio.finalized:
                        portfolio.finalized = True
                        upsert_result({
                            "condition_id": market.condition_id, "coin": coin, "title": market.title,
                            "end_timestamp": market.end_timestamp, "up_qty": portfolio.up_qty,
                            "down_qty": portfolio.down_qty, "total_spent": portfolio.total_spent,
                            "pnl_if_up": portfolio.pnl_if_up, "pnl_if_down": portfolio.pnl_if_down,
                            "winner": None, "realized_pnl": None, "trade_count": portfolio.trade_count,
                            "finalized_at": now,
                        })
                        send_message(
                            f"🏁 Рынок завершил торговое окно | {coin}\n\n{market.title}\n\n"
                            f"{portfolio_text(portfolio)}\n\n"
                            "Фактический победитель пока не подставляется автоматически в v1."
                        )
                last_decision = now

            if now - last_heartbeat >= HEARTBEAT_INTERVAL:
                logger.info(
                    "HEARTBEAT | active_markets=%s | portfolios=%s",
                    len(markets), len(portfolios),
                )
                last_heartbeat = now

            STOP.wait(0.2)
        except Exception:
            logger.exception("Main loop error")
            STOP.wait(5)

    logger.info("Paper bot stopped")


if __name__ == "__main__":
    main()
