import json
import logging
import signal
import threading
import time
from dataclasses import asdict
from typing import Any

import requests

from config import (
    DECISION_INTERVAL,
    GAMMA_API_URL,
    HEARTBEAT_INTERVAL,
    HTTP_TIMEOUT,
    LOG_FILE,
    MARKET_REFRESH_INTERVAL,
)
from database import (
    init_database,
    insert_paper_trade,
    insert_snapshot,
    upsert_market,
    upsert_result,
)
from feeds import (
    discover_current_markets,
    fetch_books,
    latest_reference,
    reference_change,
    start_binance,
    stop as stop_feeds,
)
from models import Market, Portfolio
from strategy import apply_decision, choose_decision
from telegram_bot import (
    send_message,
    start_polling,
    stop as stop_telegram,
)


# ============================================================
# ЛОГИРОВАНИЕ
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(
            LOG_FILE,
            encoding="utf-8",
        ),
    ],
)

logger = logging.getLogger("PAPER_BOT")


# ============================================================
# СОСТОЯНИЕ
# ============================================================

STOP = threading.Event()

HTTP = requests.Session()
HTTP.headers.update(
    {
        "User-Agent": "Polymarket-Paper-Rebalancer/2.1",
        "Accept": "application/json",
    }
)

RESOLUTION_CHECK_INTERVAL = 10.0
RESOLUTION_GRACE_PERIOD = 3.0


# ============================================================
# ОСТАНОВКА
# ============================================================

def shutdown(*_args) -> None:
    logger.info("Получен сигнал остановки")

    STOP.set()

    try:
        stop_feeds()
    except Exception:
        logger.exception("Ошибка остановки feeds")

    try:
        stop_telegram()
    except Exception:
        logger.exception("Ошибка остановки Telegram")


# ============================================================
# ФОРМАТ ПОРТФЕЛЯ
# ============================================================

def portfolio_text(portfolio: Portfolio) -> str:
    return (
        f"UP {portfolio.up_qty:.2f} / ${portfolio.up_spent:.2f}\n"
        f"DOWN {portfolio.down_qty:.2f} / ${portfolio.down_spent:.2f}\n"
        f"Всего вложено: ${portfolio.total_spent:.2f}\n"
        f"PnL UP: ${portfolio.pnl_if_up:+.2f}\n"
        f"PnL DOWN: ${portfolio.pnl_if_down:+.2f}\n"
        f"Worst: ${portfolio.worst_pnl:+.2f}"
    )


# ============================================================
# РАЗБОР СПИСКОВ GAMMA API
# ============================================================

def decode_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value

    if isinstance(value, tuple):
        return list(value)

    if isinstance(value, str):
        try:
            parsed = json.loads(value)

            if isinstance(parsed, list):
                return parsed

        except (json.JSONDecodeError, TypeError):
            return []

    return []


def normalize_outcome(value: Any) -> str | None:
    text = str(value or "").strip().upper()

    if text in {"UP", "YES"}:
        return "UP"

    if text in {"DOWN", "NO"}:
        return "DOWN"

    return None


# ============================================================
# ПОЛУЧЕНИЕ СОБЫТИЯ ПО SLUG
# ============================================================

def fetch_event_by_slug(slug: str) -> dict[str, Any] | None:
    if not slug:
        return None

    urls = [
        (
            f"{GAMMA_API_URL}/events/slug/{slug}",
            None,
        ),
        (
            f"{GAMMA_API_URL}/events",
            {"slug": slug},
        ),
    ]

    for url, params in urls:
        try:
            response = HTTP.get(
                url,
                params=params,
                timeout=HTTP_TIMEOUT,
            )

            if response.status_code == 404:
                continue

            response.raise_for_status()

            payload = response.json()

            if isinstance(payload, dict):
                return payload

            if (
                isinstance(payload, list)
                and payload
                and isinstance(payload[0], dict)
            ):
                return payload[0]

        except requests.RequestException as error:
            logger.warning(
                "Ошибка Gamma API для slug=%s: %s",
                slug,
                error,
            )

        except ValueError:
            logger.warning(
                "Gamma API вернул некорректный JSON: slug=%s",
                slug,
            )

    return None


# ============================================================
# ОПРЕДЕЛЕНИЕ ПОБЕДИТЕЛЯ
# ============================================================

def resolve_market_winner(market: Market) -> str | None:
    """
    Возвращает:
        "UP"
        "DOWN"
        None — результат ещё не опубликован.
    """

    if not market.slug:
        return None

    event = fetch_event_by_slug(market.slug)

    if not event:
        return None

    raw_markets = event.get("markets")

    if not isinstance(raw_markets, list):
        return None

    selected_market: dict[str, Any] | None = None

    for raw in raw_markets:
        if not isinstance(raw, dict):
            continue

        condition_id = str(
            raw.get("conditionId")
            or raw.get("condition_id")
            or ""
        )

        if condition_id == market.condition_id:
            selected_market = raw
            break

    # Для 5m события обычно один рынок.
    if selected_market is None and len(raw_markets) == 1:
        raw = raw_markets[0]

        if isinstance(raw, dict):
            selected_market = raw

    if selected_market is None:
        return None

    outcomes = [
        normalize_outcome(item)
        for item in decode_list(
            selected_market.get("outcomes")
        )
    ]

    raw_prices = decode_list(
        selected_market.get("outcomePrices")
        or selected_market.get("outcome_prices")
    )

    prices: list[float] = []

    for value in raw_prices:
        try:
            prices.append(float(value))
        except (TypeError, ValueError):
            prices.append(0.0)

    if len(outcomes) < 2 or len(prices) < 2:
        return None

    closed = bool(
        selected_market.get("closed")
        or event.get("closed")
    )

    # Иногда prices уже становятся 1/0 чуть раньше,
    # чем обновится closed.
    maximum_price = max(prices)
    minimum_price = min(prices)

    clearly_resolved = (
        maximum_price >= 0.99
        and minimum_price <= 0.01
    )

    if not closed and not clearly_resolved:
        return None

    winning_index = max(
        range(len(prices)),
        key=lambda index: prices[index],
    )

    if prices[winning_index] < 0.99:
        return None

    if winning_index >= len(outcomes):
        return None

    return outcomes[winning_index]


# ============================================================
# ФАКТИЧЕСКИЙ PAPER PNL
# ============================================================

def realized_pnl(
    portfolio: Portfolio,
    winner: str,
) -> float:
    if winner == "UP":
        return portfolio.pnl_if_up

    if winner == "DOWN":
        return portfolio.pnl_if_down

    raise ValueError(
        f"Неизвестный победитель: {winner}"
    )


# ============================================================
# СОХРАНЕНИЕ РЕЗУЛЬТАТА
# ============================================================

def finalize_market(
    market: Market,
    portfolio: Portfolio,
    winner: str,
    now: float,
) -> None:
    pnl = realized_pnl(
        portfolio,
        winner,
    )

    portfolio.finalized = True

    upsert_result(
        {
            "condition_id": market.condition_id,
            "coin": market.coin,
            "title": market.title,
            "end_timestamp": market.end_timestamp,
            "up_qty": portfolio.up_qty,
            "down_qty": portfolio.down_qty,
            "total_spent": portfolio.total_spent,
            "pnl_if_up": portfolio.pnl_if_up,
            "pnl_if_down": portfolio.pnl_if_down,
            "winner": winner,
            "realized_pnl": pnl,
            "trade_count": portfolio.trade_count,
            "finalized_at": now,
        }
    )

    result_emoji = "✅" if pnl > 0 else "➖" if pnl == 0 else "❌"

    message = (
        f"🏁 РЫНОК РАССЧИТАН | {market.coin}\n\n"
        f"{market.title}\n\n"
        f"Победитель: {winner}\n"
        f"{portfolio_text(portfolio)}\n\n"
        f"{result_emoji} Фактический paper PnL: ${pnl:+.2f}\n"
        f"Сделок: {portfolio.trade_count}"
    )

    logger.info(
        message.replace("\n", " | ")
    )

    send_message(message)


# ============================================================
# ГЛАВНАЯ ФУНКЦИЯ
# ============================================================

def main() -> None:
    signal.signal(
        signal.SIGTERM,
        shutdown,
    )

    signal.signal(
        signal.SIGINT,
        shutdown,
    )

    init_database()
    start_binance()
    start_polling()

    send_message(
        "🧪 Paper Rebalancer v2.1 запущен.\n"
        "Реальные ордера отключены.\n"
        "Автоматический расчёт результатов включён."
    )

    # Текущий рынок каждого актива.
    active_markets: dict[str, Market] = {}

    # Все обнаруженные рынки, включая ожидающие расчёта.
    all_markets: dict[str, Market] = {}

    portfolios: dict[str, Portfolio] = {}

    last_resolution_check: dict[str, float] = {}
    end_notifications_sent: set[str] = set()

    last_market_refresh = 0.0
    last_decision = 0.0
    last_heartbeat = 0.0

    while not STOP.is_set():
        now = time.time()

        try:
            # =================================================
            # ПОИСК НОВЫХ РЫНКОВ
            # =================================================

            if (
                now - last_market_refresh
                >= MARKET_REFRESH_INTERVAL
            ):
                discovered = discover_current_markets()

                for coin, market in discovered.items():
                    previous = active_markets.get(coin)

                    if (
                        previous is None
                        or previous.condition_id
                        != market.condition_id
                    ):
                        logger.info(
                            "Новый рынок | coin=%s | condition=%s | "
                            "slug=%s",
                            coin,
                            market.condition_id,
                            market.slug,
                        )

                    active_markets[coin] = market
                    all_markets[market.condition_id] = market

                    portfolios.setdefault(
                        market.condition_id,
                        Portfolio(
                            condition_id=market.condition_id,
                            coin=market.coin,
                        ),
                    )

                    upsert_market(
                        asdict(market),
                        now,
                    )

                last_market_refresh = now

            # =================================================
            # СНИМКИ И РЕШЕНИЯ
            # =================================================

            if (
                now - last_decision
                >= DECISION_INTERVAL
                and active_markets
            ):
                current_markets = [
                    market
                    for market in active_markets.values()
                    if now < market.end_timestamp
                ]

                books = fetch_books(
                    current_markets
                )

                for coin, market in list(
                    active_markets.items()
                ):
                    if now >= market.end_timestamp:
                        continue

                    portfolio = portfolios.setdefault(
                        market.condition_id,
                        Portfolio(
                            condition_id=market.condition_id,
                            coin=coin,
                        ),
                    )

                    pair = books.get(
                        market.condition_id,
                        {},
                    )

                    up = pair.get("UP")
                    down = pair.get("DOWN")

                    if not up or not down:
                        continue

                    market_second = (
                        now - market.start_timestamp
                    )

                    ref = latest_reference(coin)
                    change5 = reference_change(
                        coin,
                        5,
                    )
                    change20 = reference_change(
                        coin,
                        20,
                    )

                    insert_snapshot(
                        {
                            "timestamp": now,
                            "condition_id": market.condition_id,
                            "coin": coin,
                            "market_second": market_second,
                            "reference_price": ref,
                            "reference_change_5s": change5,
                            "reference_change_20s": change20,
                            "up_bid": up.bid,
                            "up_ask": up.ask,
                            "up_spread": up.spread,
                            "down_bid": down.bid,
                            "down_ask": down.ask,
                            "down_spread": down.spread,
                        }
                    )

                    if portfolio.finalized:
                        continue

                    decision = choose_decision(
                        now,
                        market,
                        portfolio,
                        up,
                        down,
                        change5,
                        change20,
                    )

                    if not decision:
                        continue

                    apply_decision(
                        portfolio,
                        decision,
                        now,
                    )

                    insert_paper_trade(
                        {
                            "timestamp": now,
                            "condition_id": market.condition_id,
                            "coin": coin,
                            "side": decision.side,
                            "price": decision.price,
                            "quantity": decision.quantity,
                            "cost": (
                                decision.price
                                * decision.quantity
                            ),
                            "score": decision.score,
                            "reason": decision.reason,
                            "before_json": decision.before,
                            "after_json": decision.after,
                        }
                    )

                    message = (
                        f"🧪 PAPER BUY {decision.side} | {coin}\n\n"
                        f"{market.title}\n"
                        f"Цена: ${decision.price:.4f}\n"
                        f"Количество: {decision.quantity:.2f}\n"
                        f"Score: {decision.score:.3f}\n"
                        f"Причина: {decision.reason}\n\n"
                        f"{portfolio_text(portfolio)}"
                    )

                    logger.info(
                        message.replace("\n", " | ")
                    )

                    send_message(message)

                last_decision = now

            # =================================================
            # ПРОВЕРКА ЗАВЕРШИВШИХСЯ РЫНКОВ
            # =================================================

            for condition_id, market in list(
                all_markets.items()
            ):
                portfolio = portfolios.get(
                    condition_id
                )

                if portfolio is None:
                    continue

                if portfolio.finalized:
                    continue

                if (
                    now
                    < market.end_timestamp
                    + RESOLUTION_GRACE_PERIOD
                ):
                    continue

                if condition_id not in end_notifications_sent:
                    send_message(
                        f"⏳ Торговое окно завершено | {market.coin}\n\n"
                        f"{market.title}\n\n"
                        f"{portfolio_text(portfolio)}\n\n"
                        "Ожидаю официальный результат Polymarket."
                    )

                    end_notifications_sent.add(
                        condition_id
                    )

                previous_check = last_resolution_check.get(
                    condition_id,
                    0.0,
                )

                if (
                    now - previous_check
                    < RESOLUTION_CHECK_INTERVAL
                ):
                    continue

                last_resolution_check[
                    condition_id
                ] = now

                winner = resolve_market_winner(
                    market
                )

                if winner is None:
                    logger.info(
                        "Результат ещё не опубликован | %s | %s",
                        market.coin,
                        market.condition_id,
                    )
                    continue

                finalize_market(
                    market,
                    portfolio,
                    winner,
                    now,
                )

            # =================================================
            # HEARTBEAT
            # =================================================

            if (
                now - last_heartbeat
                >= HEARTBEAT_INTERVAL
            ):
                waiting_resolution = sum(
                    1
                    for condition_id, market
                    in all_markets.items()
                    if (
                        time.time() >= market.end_timestamp
                        and not portfolios[
                            condition_id
                        ].finalized
                    )
                )

                finalized_count = sum(
                    1
                    for portfolio in portfolios.values()
                    if portfolio.finalized
                )

                logger.info(
                    "HEARTBEAT | active_markets=%s | "
                    "all_markets=%s | portfolios=%s | "
                    "waiting_resolution=%s | finalized=%s",
                    len(active_markets),
                    len(all_markets),
                    len(portfolios),
                    waiting_resolution,
                    finalized_count,
                )

                last_heartbeat = now

            STOP.wait(0.2)

        except Exception:
            logger.exception(
                "Main loop error"
            )

            STOP.wait(5)

    logger.info(
        "Paper bot stopped"
    )


if __name__ == "__main__":
    main()
