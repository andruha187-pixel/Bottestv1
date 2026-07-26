import json
import logging
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any

import requests
import websocket

from config import (
    BINANCE_WS_URL,
    CLOB_API_URL,
    GAMMA_API_URL,
    HTTP_TIMEOUT,
)
from models import BookSide, Market


logger = logging.getLogger("FEEDS")

_STOP = threading.Event()
_LOCK = threading.RLock()

_LATEST: dict[str, tuple[float, float]] = {}

_HISTORY: dict[str, deque[tuple[float, float]]] = {
    "BTC": deque(maxlen=5000),
    "ETH": deque(maxlen=5000),
}

_HTTP = requests.Session()
_HTTP.headers.update({
    "User-Agent": "Polymarket-Paper-Rebalancer/1.1",
    "Accept": "application/json",
})


# ============================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================

def _decode_list(value: Any) -> list[Any]:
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


def _timestamp(value: Any) -> int | None:
    if isinstance(value, (int, float)):
        return int(value)

    if not isinstance(value, str):
        return None

    try:
        return int(
            datetime.fromisoformat(
                value.replace("Z", "+00:00")
            ).timestamp()
        )

    except ValueError:
        return None


def _coin_from_text(*values: Any) -> str | None:
    text = " ".join(
        str(value or "")
        for value in values
    ).lower()

    if "bitcoin" in text or "btc" in text:
        return "BTC"

    if "ethereum" in text or "eth" in text:
        return "ETH"

    return None


def _slug_candle_timestamp(slug: str | None) -> int | None:
    if not slug:
        return None

    try:
        return int(
            str(slug).rstrip("/").split("-")[-1]
        )

    except (TypeError, ValueError):
        return None


# ============================================================
# РАЗБОР РЫНКА
# ============================================================

def _parse_market(
    raw: dict[str, Any],
    event: dict[str, Any] | None = None,
) -> Market | None:

    event = event or {}

    condition_id = (
        raw.get("conditionId")
        or raw.get("condition_id")
    )

    title = (
        raw.get("question")
        or raw.get("title")
        or event.get("title")
        or "Unknown"
    )

    slug = (
        raw.get("slug")
        or event.get("slug")
    )

    coin = _coin_from_text(
        title,
        slug,
        event.get("slug"),
        event.get("ticker"),
    )

    if not condition_id:
        logger.debug(
            "Рынок пропущен: отсутствует conditionId | %s",
            title,
        )
        return None

    if coin not in {"BTC", "ETH"}:
        return None

    outcomes = [
        str(item).strip().upper()
        for item in _decode_list(
            raw.get("outcomes")
        )
    ]

    tokens = [
        str(item)
        for item in _decode_list(
            raw.get("clobTokenIds")
            or raw.get("clob_token_ids")
        )
    ]

    if len(tokens) < 2:
        logger.warning(
            "%s: не найдены два CLOB token ID | slug=%s",
            coin,
            slug,
        )
        return None

    up_token: str | None = None
    down_token: str | None = None

    for index, outcome in enumerate(outcomes):
        if index >= len(tokens):
            break

        if outcome in {"UP", "YES"}:
            up_token = tokens[index]

        elif outcome in {"DOWN", "NO"}:
            down_token = tokens[index]

    # В криптовалютных Up/Down рынках обычно:
    # token 0 = UP, token 1 = DOWN.
    up_token = up_token or tokens[0]
    down_token = down_token or tokens[1]

    slug_start = _slug_candle_timestamp(
        str(slug) if slug else None
    )

    start_timestamp = (
        slug_start
        or _timestamp(raw.get("startDate"))
        or _timestamp(raw.get("startDateIso"))
        or _timestamp(event.get("startDate"))
        or _timestamp(event.get("startDateIso"))
    )

    end_timestamp = (
        _timestamp(raw.get("endDate"))
        or _timestamp(raw.get("endDateIso"))
        or _timestamp(event.get("endDate"))
        or _timestamp(event.get("endDateIso"))
    )

    # Timestamp в slug является началом конкретной пятиминутки.
    # Это надёжнее общих дат события Gamma.
    if slug_start:
        start_timestamp = slug_start
        end_timestamp = slug_start + 300

    elif start_timestamp and not end_timestamp:
        end_timestamp = start_timestamp + 300

    elif end_timestamp and not start_timestamp:
        start_timestamp = end_timestamp - 300

    if not start_timestamp or not end_timestamp:
        logger.warning(
            "%s: не удалось определить время рынка | slug=%s",
            coin,
            slug,
        )
        return None

    return Market(
        condition_id=str(condition_id),
        coin=coin,
        title=str(title),
        slug=str(slug) if slug else None,
        start_timestamp=int(start_timestamp),
        end_timestamp=int(end_timestamp),
        up_token_id=str(up_token),
        down_token_id=str(down_token),
    )


# ============================================================
# ПОЛУЧЕНИЕ СОБЫТИЯ ПО SLUG
# ============================================================

def _fetch_event_by_slug(
    slug: str,
) -> dict[str, Any] | None:

    urls = [
        f"{GAMMA_API_URL}/events/slug/{slug}",
        f"{GAMMA_API_URL}/events",
    ]

    for index, url in enumerate(urls):
        try:
            if index == 0:
                response = _HTTP.get(
                    url,
                    timeout=HTTP_TIMEOUT,
                )
            else:
                response = _HTTP.get(
                    url,
                    params={"slug": slug},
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
            logger.debug(
                "Ошибка поиска slug=%s через %s: %s",
                slug,
                url,
                error,
            )

        except ValueError:
            logger.debug(
                "Gamma вернул некорректный JSON для slug=%s",
                slug,
            )

    return None


def _market_from_event(
    event: dict[str, Any],
) -> Market | None:

    markets = event.get("markets")

    if not isinstance(markets, list):
        return None

    for raw in markets:
        if not isinstance(raw, dict):
            continue

        market = _parse_market(
            raw,
            event,
        )

        if market:
            return market

    return None


# ============================================================
# ПОИСК АКТУАЛЬНЫХ РЫНКОВ
# ============================================================

def discover_current_markets() -> dict[str, Market]:
    now = int(time.time())

    current_start = (
        now // 300
    ) * 300

    found: dict[str, Market] = {}

    slug_prefixes = {
        "BTC": "btc-updown-5m",
        "ETH": "eth-updown-5m",
    }

    # Проверяем текущую пятиминутку, следующую и предыдущую.
    # Следующая нужна около границы свечи, когда Gamma уже
    # опубликовала новый рынок.
    candidate_starts = [
        current_start,
        current_start + 300,
        current_start - 300,
    ]

    for coin, prefix in slug_prefixes.items():
        candidates: list[Market] = []

        for candle_start in candidate_starts:
            slug = (
                f"{prefix}-{candle_start}"
            )

            event = _fetch_event_by_slug(
                slug
            )

            if not event:
                logger.debug(
                    "%s: событие не найдено | slug=%s",
                    coin,
                    slug,
                )
                continue

            market = _market_from_event(
                event
            )

            if not market:
                logger.warning(
                    "%s: событие найдено, но рынок не разобран | slug=%s",
                    coin,
                    slug,
                )
                continue

            duration = (
                market.end_timestamp
                - market.start_timestamp
            )

            if not 240 <= duration <= 360:
                logger.warning(
                    "%s: некорректная длительность %s сек | slug=%s",
                    coin,
                    duration,
                    slug,
                )
                continue

            candidates.append(
                market
            )

        if not candidates:
            logger.warning(
                "%s: текущий 5m рынок не найден",
                coin,
            )
            continue

        # Предпочитаем рынок, который открыт прямо сейчас.
        active_candidates = [
            market
            for market in candidates
            if (
                market.start_timestamp - 5
                <= now
                <= market.end_timestamp + 5
            )
        ]

        if active_candidates:
            selected = min(
                active_candidates,
                key=lambda market: abs(
                    now - market.start_timestamp
                ),
            )
        else:
            # На границе пятиминуток разрешаем выбрать ближайший.
            selected = min(
                candidates,
                key=lambda market: abs(
                    now - market.start_timestamp
                ),
            )

        found[coin] = selected

        market_second = (
            now - selected.start_timestamp
        )

        logger.info(
            "%s рынок найден | slug=%s | second=%s | "
            "condition=%s",
            coin,
            selected.slug,
            market_second,
            selected.condition_id,
        )

    logger.info(
        "Найдено актуальных рынков: %s",
        len(found),
    )

    return found


# ============================================================
# СТАКАНЫ POLYMARKET
# ============================================================

def fetch_books(
    markets: list[Market],
) -> dict[str, dict[str, BookSide]]:

    token_map: dict[
        str,
        tuple[str, str],
    ] = {}

    payload: list[dict[str, str]] = []

    for market in markets:
        token_map[
            market.up_token_id
        ] = (
            market.condition_id,
            "UP",
        )

        token_map[
            market.down_token_id
        ] = (
            market.condition_id,
            "DOWN",
        )

        payload.extend([
            {
                "token_id": (
                    market.up_token_id
                )
            },
            {
                "token_id": (
                    market.down_token_id
                )
            },
        ])

    if not payload:
        return {}

    try:
        response = _HTTP.post(
            f"{CLOB_API_URL}/books",
            json=payload,
            timeout=HTTP_TIMEOUT,
        )

        response.raise_for_status()

        books_payload = response.json()

    except requests.RequestException:
        logger.exception(
            "Ошибка получения стаканов Polymarket"
        )
        return {}

    except ValueError:
        logger.exception(
            "Некорректный JSON стаканов Polymarket"
        )
        return {}

    if not isinstance(books_payload, list):
        logger.warning(
            "CLOB /books вернул не список"
        )
        return {}

    result: dict[
        str,
        dict[str, BookSide],
    ] = {}

    for book in books_payload:
        if not isinstance(book, dict):
            continue

        token_id = str(
            book.get("asset_id")
            or book.get("assetId")
            or ""
        )

        mapped = token_map.get(
            token_id
        )

        if not mapped:
            continue

        condition_id, side = mapped

        bids: list[
            tuple[float, float]
        ] = []

        asks: list[
            tuple[float, float]
        ] = []

        for item in book.get("bids", []):
            if not isinstance(item, dict):
                continue

            try:
                bids.append((
                    float(item["price"]),
                    float(item["size"]),
                ))
            except (
                KeyError,
                TypeError,
                ValueError,
            ):
                continue

        for item in book.get("asks", []):
            if not isinstance(item, dict):
                continue

            try:
                asks.append((
                    float(item["price"]),
                    float(item["size"]),
                ))
            except (
                KeyError,
                TypeError,
                ValueError,
            ):
                continue

        best_bid = max(
            (
                price
                for price, _size in bids
            ),
            default=None,
        )

        best_ask = min(
            (
                price
                for price, _size in asks
            ),
            default=None,
        )

        bid_size = next(
            (
                size
                for price, size in bids
                if price == best_bid
            ),
            None,
        )

        ask_size = next(
            (
                size
                for price, size in asks
                if price == best_ask
            ),
            None,
        )

        spread = None

        if (
            best_bid is not None
            and best_ask is not None
        ):
            spread = (
                best_ask - best_bid
            )

        result.setdefault(
            condition_id,
            {},
        )[side] = BookSide(
            bid=best_bid,
            ask=best_ask,
            bid_size=bid_size,
            ask_size=ask_size,
            spread=spread,
        )

    return result


# ============================================================
# BINANCE REFERENCE PRICE
# ============================================================

def latest_reference(
    coin: str,
) -> float | None:

    with _LOCK:
        item = _LATEST.get(
            coin
        )

        return (
            item[1]
            if item
            else None
        )


def reference_change(
    coin: str,
    seconds: float,
) -> float | None:

    with _LOCK:
        latest = _LATEST.get(
            coin
        )

        history = list(
            _HISTORY.get(
                coin,
                [],
            )
        )

    if not latest or not history:
        return None

    target_timestamp = (
        latest[0] - seconds
    )

    old_item = min(
        history,
        key=lambda item: abs(
            item[0]
            - target_timestamp
        ),
    )

    return (
        latest[1]
        - old_item[1]
    )


def _on_message(
    _ws: websocket.WebSocketApp,
    message: str,
) -> None:

    try:
        payload = json.loads(
            message
        )

        data = (
            payload.get("data")
            or payload
        )

        symbol = str(
            data.get("s")
            or ""
        )

        if symbol == "BTCUSDT":
            coin = "BTC"

        elif symbol == "ETHUSDT":
            coin = "ETH"

        else:
            return

        timestamp = (
            float(
                data.get("T")
                or data.get("E")
                or int(time.time() * 1000)
            )
            / 1000
        )

        price = float(
            data["p"]
        )

        with _LOCK:
            _LATEST[coin] = (
                timestamp,
                price,
            )

            _HISTORY[coin].append((
                timestamp,
                price,
            ))

    except Exception:
        logger.exception(
            "Binance message processing failed"
        )


def _on_open(
    _ws: websocket.WebSocketApp,
) -> None:
    logger.info(
        "Binance WebSocket connected"
    )


def _on_error(
    _ws: websocket.WebSocketApp,
    error: Any,
) -> None:
    logger.warning(
        "Binance WebSocket error: %s",
        error,
    )


def _on_close(
    _ws: websocket.WebSocketApp,
    status_code: Any,
    message: Any,
) -> None:
    logger.warning(
        "Binance WebSocket closed: %s | %s",
        status_code,
        message,
    )


def _binance_loop() -> None:
    while not _STOP.is_set():
        try:
            app = websocket.WebSocketApp(
                BINANCE_WS_URL,
                on_open=_on_open,
                on_message=_on_message,
                on_error=_on_error,
                on_close=_on_close,
            )

            app.run_forever(
                ping_interval=20,
                ping_timeout=10,
            )

        except Exception:
            logger.exception(
                "Binance websocket failed"
            )

        if not _STOP.is_set():
            logger.info(
                "Переподключение Binance через 5 секунд"
            )

        _STOP.wait(
            5
        )


def start_binance() -> threading.Thread:
    _STOP.clear()

    thread = threading.Thread(
        target=_binance_loop,
        name="binance",
        daemon=True,
    )

    thread.start()

    return thread


def stop() -> None:
    _STOP.set()
