from dataclasses import dataclass

from config import (
    MAX_ASK_PRICE, MAX_MARKET_CAPITAL_USDC, MAX_SPREAD, MAX_WORST_PNL_LOSS,
    MIN_SCORE, MIN_SECONDS_BETWEEN_TRADES, PAPER_LOTS, START_DELAY_SEC,
    STOP_BEFORE_END_SEC,
)
from models import BookSide, Market, Portfolio


@dataclass(slots=True)
class Decision:
    side: str
    price: float
    quantity: float
    score: float
    reason: str
    before: dict
    after: dict


def _state(portfolio: Portfolio) -> dict:
    return {
        "up_qty": round(portfolio.up_qty, 6),
        "down_qty": round(portfolio.down_qty, 6),
        "up_spent": round(portfolio.up_spent, 6),
        "down_spent": round(portfolio.down_spent, 6),
        "total_spent": round(portfolio.total_spent, 6),
        "pnl_if_up": round(portfolio.pnl_if_up, 6),
        "pnl_if_down": round(portfolio.pnl_if_down, 6),
        "worst_pnl": round(portfolio.worst_pnl, 6),
    }


def _simulate(portfolio: Portfolio, side: str, price: float, quantity: float) -> Portfolio:
    clone = Portfolio(
        condition_id=portfolio.condition_id, coin=portfolio.coin,
        up_qty=portfolio.up_qty, down_qty=portfolio.down_qty,
        up_spent=portfolio.up_spent, down_spent=portfolio.down_spent,
        last_trade_timestamp=portfolio.last_trade_timestamp, trade_count=portfolio.trade_count,
    )
    cost = price * quantity
    if side == "UP":
        clone.up_qty += quantity
        clone.up_spent += cost
    else:
        clone.down_qty += quantity
        clone.down_spent += cost
    clone.trade_count += 1
    return clone


def choose_decision(
    now: float,
    market: Market,
    portfolio: Portfolio,
    up: BookSide,
    down: BookSide,
    reference_change_5s: float | None,
    reference_change_20s: float | None,
) -> Decision | None:
    market_second = now - market.start_timestamp
    seconds_left = market.end_timestamp - now
    if market_second < START_DELAY_SEC or seconds_left <= STOP_BEFORE_END_SEC:
        return None
    if now - portfolio.last_trade_timestamp < MIN_SECONDS_BETWEEN_TRADES:
        return None
    if portfolio.total_spent >= MAX_MARKET_CAPITAL_USDC:
        return None

    before = _state(portfolio)
    quantity = PAPER_LOTS[market.coin]
    candidates: list[Decision] = []

    for side, book in (("UP", up), ("DOWN", down)):
        if book.ask is None or book.spread is None:
            continue
        if book.ask <= 0 or book.ask > MAX_ASK_PRICE or book.spread > MAX_SPREAD:
            continue
        candidate = _simulate(portfolio, side, book.ask, quantity)
        if candidate.total_spent > MAX_MARKET_CAPITAL_USDC:
            continue
        if candidate.worst_pnl < -MAX_WORST_PNL_LOSS:
            continue

        worst_improvement = candidate.worst_pnl - portfolio.worst_pnl
        balance_before = abs(portfolio.pnl_if_up - portfolio.pnl_if_down)
        balance_after = abs(candidate.pnl_if_up - candidate.pnl_if_down)
        balance_improvement = balance_before - balance_after
        cheapness = 0.50 - book.ask
        spread_penalty = book.spread * 1.5

        impulse_bonus = 0.0
        change = reference_change_5s or 0.0
        # Контртрендовый бонус остаётся небольшим: данные показывают, что Binance — фильтр,
        # а не основной сигнал. Рост базового актива слегка поддерживает DOWN, падение — UP.
        if side == "DOWN" and change > 0:
            impulse_bonus = min(abs(change) / (100 if market.coin == "BTC" else 5), 0.20)
        elif side == "UP" and change < 0:
            impulse_bonus = min(abs(change) / (100 if market.coin == "BTC" else 5), 0.20)

        score = (
            worst_improvement * 1.25
            + balance_improvement * 0.20
            + cheapness * 0.35
            + impulse_bonus
            - spread_penalty
        )
        if portfolio.trade_count == 0:
            score += 0.10 - abs(book.ask - 0.50) * 0.08

        if score < MIN_SCORE:
            continue
        after = _state(candidate)
        reason = (
            f"worst Δ={worst_improvement:+.3f}; balance Δ={balance_improvement:+.3f}; "
            f"ask={book.ask:.4f}; spread={book.spread:.4f}; "
            f"ref5s={(reference_change_5s or 0):+.2f}; ref20s={(reference_change_20s or 0):+.2f}"
        )
        candidates.append(Decision(side, book.ask, quantity, score, reason, before, after))

    return max(candidates, key=lambda item: item.score, default=None)


def apply_decision(portfolio: Portfolio, decision: Decision, now: float) -> None:
    cost = decision.price * decision.quantity
    if decision.side == "UP":
        portfolio.up_qty += decision.quantity
        portfolio.up_spent += cost
    else:
        portfolio.down_qty += decision.quantity
        portfolio.down_spent += cost
    portfolio.last_trade_timestamp = now
    portfolio.trade_count += 1
