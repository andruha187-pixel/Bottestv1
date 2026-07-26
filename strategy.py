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
# РЕШЕНИЕ СТРАТЕГИИ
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
# НОРМАЛИЗАЦИЯ ИМПУЛЬСА BINANCE
# ============================================================

def _normalized_change(
    coin: str,
    change: float | None,
) -> float:
    """
    Приводит изменение Binance к приблизительно сопоставимой шкале.

    BTC: $50 движения ≈ 1 единица.
    ETH: $2 движения ≈ 1 единица.
    """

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
    """
    Небольшой контртрендовый фильтр.

    Рост Binance немного повышает оценку DOWN.
    Падение Binance немного повышает оценку UP.

    Импульс не является основным сигналом.
    """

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
# ПРОВЕРКА СТАКАНА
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
    """
    Первая покупка не может улучшить worst PnL относительно нуля.

    Поэтому первая сделка оценивается отдельно:
    - цена;
    - спред;
    - потенциальная прибыль выбранной стороны;
    - умеренный контртрендовый бонус;
    - ограничение максимального риска.
    """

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

        # Чем контракт дешевле, тем выше потенциальная выплата
        # относительно вложенной суммы.
        value_score = 1.0 - price

        # Не хотим начинать с экстремально дорогого контракта.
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

        # Базовый исследовательский score первой сделки.
        score = (
            value_score * 0.65
            + selected_profit * 0.04
            + impulse_bonus
            - spread_penalty
            - expensive_penalty
        )

        # В paper v2 первая сделка использует более мягкий порог.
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
# РЕБАЛАНСИРОВКА ПОЗИЦИИ
# ============================================================

def _rebalance_decisions(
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

        new_gap = abs(
            candidate.pnl_if_up
            - candidate.pnl_if_down
        )

        worst_improvement = (
            candidate.worst_pnl
            - current_worst
        )

        balance_improvement = (
            current_gap
            - new_gap
        )

        selected_side_bonus = (
            0.22
            if side == weaker_side
            else -0.10
        )

        cheapness = (
            0.50 - price
        )

        impulse_bonus = _impulse_score(
            market.coin,
            side,
            reference_change_5s,
            reference_change_20s,
        )

        spread_penalty = (
            spread * 1.75
        )

        expensive_penalty = max(
            0.0,
            price - 0.75,
        ) * 0.80

        # Если оба сценария уже прибыльны, защищаем прибыль
        # и требуем более сильного основания для новой сделки.
        guaranteed_profit_penalty = (
            0.25
            if portfolio.worst_pnl > 0
            else 0.0
        )

        score = (
            worst_improvement * 0.90
            + balance_improvement * 0.22
            + selected_side_bonus
            + cheapness * 0.18
            + impulse_bonus
            - spread_penalty
            - expensive_penalty
            - guaranteed_profit_penalty
        )

        # Покупка сильной стороны допускается только при
        # заметно привлекательной цене.
        if (
            side != weaker_side
            and price > 0.35
        ):
            score -= 0.20

        # Для исследования немного ослабляем основной порог,
        # но не разрешаем явно плохие сделки.
        effective_threshold = min(
            MIN_SCORE,
            0.05,
        )

        improves_portfolio = (
            worst_improvement > 0.01
            or balance_improvement > quantity * 0.20
            or (
                side == weaker_side
                and price <= 0.35
            )
        )

        if not improves_portfolio:
            continue

        if score < effective_threshold:
            continue

        after = _state(candidate)

        reason = (
            "REBALANCE; "
            f"weaker={weaker_side}; "
            f"worst_delta={worst_improvement:+.3f}; "
            f"balance_delta={balance_improvement:+.3f}; "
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
# ГЛАВНАЯ ФУНКЦИЯ ВЫБОРА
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

    # Не входим сразу после открытия рынка.
    if market_second < START_DELAY_SEC:
        return None

    # Не открываем новые позиции слишком близко к расчёту.
    if seconds_left <= STOP_BEFORE_END_SEC:
        return None

    # Защита от слишком частых покупок.
    if (
        portfolio.last_trade_timestamp > 0
        and now - portfolio.last_trade_timestamp
        < MIN_SECONDS_BETWEEN_TRADES
    ):
        return None

    # Лимит капитала одного рынка.
    if portfolio.total_spent >= MAX_MARKET_CAPITAL_USDC:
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
# ПРИМЕНЕНИЕ ВИРТУАЛЬНОЙ СДЕЛКИ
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
