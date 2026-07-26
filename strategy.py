from dataclasses import dataclass

from config import (
    MAX_ASK_PRICE,
    MAX_MARKET_CAPITAL_USDC,
    MAX_SPREAD,
    MAX_WORST_PNL_LOSS,
    MIN_SCORE,
    MIN_SECONDS_BETWEEN_TRADES,
    PAPER_LOTS,
    START_DELAY_SEC,
    STOP_BEFORE_END_SEC,
)
from models import BookSide, Market, Portfolio


# ============================================================
# ПАРАМЕТРЫ СТРАТЕГИИ V2.2
# ============================================================

# Желаемая минимальная прибыль при любом исходе.
TARGET_GUARANTEED_PNL = 0.02

# В последние секунды допускается защитный хедж
# с небольшим гарантированным минусом.
MAX_EMERGENCY_HEDGE_LOSS = 0.04

# За сколько секунд до завершения разрешается
# защитная ребалансировка с небольшим минусом.
EMERGENCY_HEDGE_WINDOW_SEC = 60.0


# ============================================================
# РЕШЕНИЕ
# ============================================================

@dataclass(slots=True)
class Decision:
    side: str
    price: float
    quantity: float
    score: float
    reason: str
    before: dict
    after: dict


# ============================================================
# СОСТОЯНИЕ ПОРТФЕЛЯ
# ============================================================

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
        "trade_count": portfolio.trade_count,
    }


def _simulate(
    portfolio: Portfolio,
    side: str,
    price: float,
    quantity: float,
) -> Portfolio:
    clone = Portfolio(
        condition_id=portfolio.condition_id,
        coin=portfolio.coin,
        up_qty=portfolio.up_qty,
        down_qty=portfolio.down_qty,
        up_spent=portfolio.up_spent,
        down_spent=portfolio.down_spent,
        last_trade_timestamp=portfolio.last_trade_timestamp,
        trade_count=portfolio.trade_count,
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


# ============================================================
# BINANCE
# ============================================================

def _normalized_change(
    coin: str,
    change: float | None,
) -> float:
    if change is None:
        return 0.0

    divisor = 50.0 if coin == "BTC" else 2.0
    normalized = change / divisor

    return max(
        -3.0,
        min(3.0, normalized),
    )


def _impulse_score(
    coin: str,
    side: str,
    change_5s: float | None,
    change_20s: float | None,
) -> float:
    short_change = _normalized_change(
        coin,
        change_5s,
    )

    medium_change = _normalized_change(
        coin,
        change_20s,
    )

    combined = (
        short_change * 0.70
        + medium_change * 0.30
    )

    # Небольшой контртрендовый бонус.
    if side == "DOWN" and combined > 0:
        return min(
            combined * 0.06,
            0.18,
        )

    if side == "UP" and combined < 0:
        return min(
            abs(combined) * 0.06,
            0.18,
        )

    return 0.0


# ============================================================
# СТАКАН
# ============================================================

def _valid_book(book: BookSide) -> bool:
    if book.ask is None:
        return False

    if book.spread is None:
        return False

    if book.ask <= 0:
        return False

    if book.ask > MAX_ASK_PRICE:
        return False

    if book.spread < 0:
        return False

    if book.spread > MAX_SPREAD:
        return False

    return True


# ============================================================
# ПЕРВАЯ СДЕЛКА
# ============================================================

def _first_trade_decisions(
    market: Market,
    portfolio: Portfolio,
    up: BookSide,
    down: BookSide,
    quantity: float,
    reference_change_5s: float | None,
    reference_change_20s: float | None,
) -> list[Decision]:
    decisions: list[Decision] = []
    before = _state(portfolio)

    for side, book in (
        ("UP", up),
        ("DOWN", down),
    ):
        if not _valid_book(book):
            continue

        price = float(book.ask)
        spread = float(book.spread)

        candidate = _simulate(
            portfolio,
            side,
            price,
            quantity,
        )

        if candidate.total_spent > MAX_MARKET_CAPITAL_USDC:
            continue

        if candidate.worst_pnl < -MAX_WORST_PNL_LOSS:
            continue

        selected_profit = (
            candidate.pnl_if_up
            if side == "UP"
            else candidate.pnl_if_down
        )

        value_score = 1.0 - price

        expensive_penalty = max(
            0.0,
            price - 0.65,
        ) * 1.40

        spread_penalty = spread * 2.0

        impulse_bonus = _impulse_score(
            market.coin,
            side,
            reference_change_5s,
            reference_change_20s,
        )

        score = (
            value_score * 0.65
            + selected_profit * 0.04
            + impulse_bonus
            - spread_penalty
            - expensive_penalty
        )

        first_trade_threshold = min(
            MIN_SCORE,
            0.10,
        )

        if score < first_trade_threshold:
            continue

        after = _state(candidate)

        reason = (
            "FIRST_ENTRY; "
            f"value={value_score:+.3f}; "
            f"selected_pnl={selected_profit:+.3f}; "
            f"ask={price:.4f}; "
            f"spread={spread:.4f}; "
            f"impulse={impulse_bonus:+.3f}; "
            f"ref5s={(reference_change_5s or 0):+.2f}; "
            f"ref20s={(reference_change_20s or 0):+.2f}"
        )

        decisions.append(
            Decision(
                side=side,
                price=price,
                quantity=quantity,
                score=score,
                reason=reason,
                before=before,
                after=after,
            )
        )

    return decisions


# ============================================================
# РЕБАЛАНСИРОВКА
# ============================================================

def _rebalance_decisions(
    now: float,
    market: Market,
    portfolio: Portfolio,
    up: BookSide,
    down: BookSide,
    quantity: float,
    reference_change_5s: float | None,
    reference_change_20s: float | None,
) -> list[Decision]:
    decisions: list[Decision] = []
    before = _state(portfolio)

    seconds_left = market.end_timestamp - now

    current_worst = portfolio.worst_pnl

    current_gap = abs(
        portfolio.pnl_if_up
        - portfolio.pnl_if_down
    )

    weaker_side = (
        "UP"
        if portfolio.pnl_if_up < portfolio.pnl_if_down
        else "DOWN"
    )

    # После первой покупки рассматриваем только слабую сторону.
    selected_book = (
        up
        if weaker_side == "UP"
        else down
    )

    if not _valid_book(selected_book):
        return decisions

    price = float(selected_book.ask)
    spread = float(selected_book.spread)

    candidate = _simulate(
        portfolio,
        weaker_side,
        price,
        quantity,
    )

    if candidate.total_spent > MAX_MARKET_CAPITAL_USDC:
        return decisions

    if candidate.worst_pnl < -MAX_WORST_PNL_LOSS:
        return decisions

    worst_improvement = (
        candidate.worst_pnl
        - current_worst
    )

    new_gap = abs(
        candidate.pnl_if_up
        - candidate.pnl_if_down
    )

    balance_improvement = (
        current_gap
        - new_gap
    )

    # --------------------------------------------------------
    # НОРМАЛЬНЫЙ ВЫГОДНЫЙ ХЕДЖ
    # --------------------------------------------------------

    profitable_hedge = (
        candidate.worst_pnl
        >= TARGET_GUARANTEED_PNL
    )

    # --------------------------------------------------------
    # ЗАЩИТНЫЙ ХЕДЖ ПЕРЕД КОНЦОМ
    # --------------------------------------------------------

    emergency_window = (
        seconds_left
        <= EMERGENCY_HEDGE_WINDOW_SEC
    )

    emergency_hedge = (
        emergency_window
        and candidate.worst_pnl
        >= -MAX_EMERGENCY_HEDGE_LOSS
        and candidate.worst_pnl
        > current_worst
    )

    # Если выгодной пары нет и до конца ещё далеко —
    # ждём улучшения цены.
    if not profitable_hedge and not emergency_hedge:
        return decisions

    impulse_bonus = _impulse_score(
        market.coin,
        weaker_side,
        reference_change_5s,
        reference_change_20s,
    )

    spread_penalty = spread * 1.75

    cheapness = 0.50 - price

    score = (
        worst_improvement * 1.10
        + balance_improvement * 0.25
        + cheapness * 0.12
        + impulse_bonus
        - spread_penalty
    )

    if profitable_hedge:
        mode = "PROFITABLE_HEDGE"
        score += 0.40
    else:
        mode = "EMERGENCY_HEDGE"
        score -= 0.10

    effective_threshold = min(
        MIN_SCORE,
        0.05,
    )

    if score < effective_threshold:
        return decisions

    after = _state(candidate)

    # При равных количествах UP и DOWN эта величина
    # показывает среднюю суммарную цену пары.
    pair_average = None

    if (
        candidate.up_qty > 0
        and candidate.down_qty > 0
    ):
        up_average = (
            candidate.up_spent
            / candidate.up_qty
        )

        down_average = (
            candidate.down_spent
            / candidate.down_qty
        )

        pair_average = (
            up_average
            + down_average
        )

    reason = (
        f"{mode}; "
        f"weaker={weaker_side}; "
        f"worst_delta={worst_improvement:+.3f}; "
        f"worst_after={candidate.worst_pnl:+.3f}; "
        f"balance_delta={balance_improvement:+.3f}; "
        f"pair_avg={pair_average:.4f}; "
        f"ask={price:.4f}; "
        f"spread={spread:.4f}; "
        f"seconds_left={seconds_left:.1f}; "
        f"impulse={impulse_bonus:+.3f}; "
        f"ref5s={(reference_change_5s or 0):+.2f}; "
        f"ref20s={(reference_change_20s or 0):+.2f}"
    )

    decisions.append(
        Decision(
            side=weaker_side,
            price=price,
            quantity=quantity,
            score=score,
            reason=reason,
            before=before,
            after=after,
        )
    )

    return decisions


# ============================================================
# ВЫБОР РЕШЕНИЯ
# ============================================================

def choose_decision(
    now: float,
    market: Market,
    portfolio: Portfolio,
    up: BookSide,
    down: BookSide,
    reference_change_5s: float | None,
    reference_change_20s: float | None,
) -> Decision | None:
    market_second = (
        now - market.start_timestamp
    )

    seconds_left = (
        market.end_timestamp - now
    )

    if market_second < START_DELAY_SEC:
        return None

    if seconds_left <= STOP_BEFORE_END_SEC:
        return None

    if (
        portfolio.last_trade_timestamp > 0
        and now - portfolio.last_trade_timestamp
        < MIN_SECONDS_BETWEEN_TRADES
    ):
        return None

    if portfolio.total_spent >= MAX_MARKET_CAPITAL_USDC:
        return None

    # Если уже получили нужную гарантированную прибыль,
    # больше позицию не увеличиваем.
    if (
        portfolio.trade_count > 0
        and portfolio.worst_pnl
        >= TARGET_GUARANTEED_PNL
    ):
        return None

    quantity = float(
        PAPER_LOTS[market.coin]
    )

    if quantity <= 0:
        return None

    if portfolio.trade_count == 0:
        candidates = _first_trade_decisions(
            market=market,
            portfolio=portfolio,
            up=up,
            down=down,
            quantity=quantity,
            reference_change_5s=reference_change_5s,
            reference_change_20s=reference_change_20s,
        )
    else:
        candidates = _rebalance_decisions(
            now=now,
            market=market,
            portfolio=portfolio,
            up=up,
            down=down,
            quantity=quantity,
            reference_change_5s=reference_change_5s,
            reference_change_20s=reference_change_20s,
        )

    if not candidates:
        return None

    return max(
        candidates,
        key=lambda item: item.score,
    )


# ============================================================
# ПРИМЕНЕНИЕ СДЕЛКИ
# ============================================================

def apply_decision(
    portfolio: Portfolio,
    decision: Decision,
    now: float,
) -> None:
    cost = (
        decision.price
        * decision.quantity
    )

    if decision.side == "UP":
        portfolio.up_qty += decision.quantity
        portfolio.up_spent += cost
    else:
        portfolio.down_qty += decision.quantity
        portfolio.down_spent += cost

    portfolio.last_trade_timestamp = now
    portfolio.trade_count += 1
