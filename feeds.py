import json
import logging
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any

import requests
import websocket

from config import BINANCE_WS_URL, CLOB_API_URL, GAMMA_API_URL, HTTP_TIMEOUT
from models import BookSide, Market

logger = logging.getLogger("FEEDS")

_STOP = threading.Event()
_LOCK = threading.RLock()
_LATEST: dict[str, tuple[float, float]] = {}
_HISTORY: dict[str, deque[tuple[float, float]]] = {
    "BTC": deque(maxlen=5000),
    "ETH": deque(maxlen=5000),
}


def _decode_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


def _timestamp(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _coin_from_text(*values: Any) -> str | None:
    text = " ".join(str(v or "") for v in values).lower()
    if "bitcoin" in text or "btc" in text:
        return "BTC"
    if "ethereum" in text or "eth" in text:
        return "ETH"
    return None


def _parse_market(raw: dict[str, Any], event: dict[str, Any] | None = None) -> Market | None:
    condition_id = raw.get("conditionId") or raw.get("condition_id")
    title = raw.get("question") or raw.get("title") or (event or {}).get("title") or "Unknown"
    slug = raw.get("slug")
    coin = _coin_from_text(title, slug, (event or {}).get("slug"))
    if not condition_id or coin not in {"BTC", "ETH"}:
        return None

    outcomes = [str(x).strip().upper() for x in _decode_list(raw.get("outcomes"))]
    tokens = [str(x) for x in _decode_list(raw.get("clobTokenIds"))]
    if len(tokens) < 2:
        return None

    up_token = down_token = None
    for index, outcome in enumerate(outcomes):
        if index >= len(tokens):
            break
        if outcome in {"UP", "YES"}:
            up_token = tokens[index]
        elif outcome in {"DOWN", "NO"}:
            down_token = tokens[index]
    up_token = up_token or tokens[0]
    down_token = down_token or tokens[1]

    start = _timestamp(raw.get("startDate")) or _timestamp((event or {}).get("startDate"))
    end = _timestamp(raw.get("endDate")) or _timestamp((event or {}).get("endDate"))
    if end and not start:
        start = end - 300
    if start and not end:
        end = start + 300
    if not start or not end:
        return None

    return Market(
        condition_id=str(condition_id), coin=coin, title=str(title), slug=str(slug) if slug else None,
        start_timestamp=start, end_timestamp=end, up_token_id=up_token, down_token_id=down_token,
    )


def discover_current_markets() -> dict[str, Market]:
    now = time.time()
    response = requests.get(
        f"{GAMMA_API_URL}/events",
        params={"active": "true", "closed": "false", "limit": 200, "order": "endDate", "ascending": "true"},
        timeout=HTTP_TIMEOUT,
    )
    response.raise_for_status()
    events = response.json()
    found: dict[str, Market] = {}
    if not isinstance(events, list):
        return found
    for event in events:
        if not isinstance(event, dict):
            continue
        for raw in event.get("markets", []):
            if not isinstance(raw, dict):
                continue
            market = _parse_market(raw, event)
            if not market:
                continue
            duration = market.end_timestamp - market.start_timestamp
            if not 240 <= duration <= 360:
                continue
            if market.start_timestamp - 45 <= now <= market.end_timestamp + 10:
                existing = found.get(market.coin)
                if existing is None or abs(now - market.start_timestamp) < abs(now - existing.start_timestamp):
                    found[market.coin] = market
    return found


def fetch_books(markets: list[Market]) -> dict[str, dict[str, BookSide]]:
    token_map: dict[str, tuple[str, str]] = {}
    payload = []
    for market in markets:
        token_map[market.up_token_id] = (market.condition_id, "UP")
        token_map[market.down_token_id] = (market.condition_id, "DOWN")
        payload.extend([{"token_id": market.up_token_id}, {"token_id": market.down_token_id}])
    if not payload:
        return {}
    response = requests.post(f"{CLOB_API_URL}/books", json=payload, timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    result: dict[str, dict[str, BookSide]] = {}
    for book in response.json():
        if not isinstance(book, dict):
            continue
        token_id = str(book.get("asset_id") or "")
        mapped = token_map.get(token_id)
        if not mapped:
            continue
        condition_id, side = mapped
        bids = [(float(x["price"]), float(x["size"])) for x in book.get("bids", []) if isinstance(x, dict)]
        asks = [(float(x["price"]), float(x["size"])) for x in book.get("asks", []) if isinstance(x, dict)]
        best_bid = max((price for price, _ in bids), default=None)
        best_ask = min((price for price, _ in asks), default=None)
        bid_size = next((size for price, size in bids if price == best_bid), None)
        ask_size = next((size for price, size in asks if price == best_ask), None)
        result.setdefault(condition_id, {})[side] = BookSide(
            bid=best_bid, ask=best_ask, bid_size=bid_size, ask_size=ask_size,
            spread=(best_ask - best_bid) if best_bid is not None and best_ask is not None else None,
        )
    return result


def latest_reference(coin: str) -> float | None:
    with _LOCK:
        item = _LATEST.get(coin)
        return item[1] if item else None


def reference_change(coin: str, seconds: float) -> float | None:
    with _LOCK:
        latest = _LATEST.get(coin)
        history = list(_HISTORY.get(coin, []))
    if not latest or not history:
        return None
    target = latest[0] - seconds
    old = min(history, key=lambda item: abs(item[0] - target))
    return latest[1] - old[1]


def _on_message(_ws: websocket.WebSocketApp, message: str) -> None:
    try:
        payload = json.loads(message)
        data = payload.get("data") or payload
        symbol = str(data.get("s") or "")
        coin = "BTC" if symbol == "BTCUSDT" else "ETH" if symbol == "ETHUSDT" else None
        if not coin:
            return
        timestamp = float(data.get("T") or data.get("E") or int(time.time() * 1000)) / 1000
        price = float(data["p"])
        with _LOCK:
            _LATEST[coin] = (timestamp, price)
            _HISTORY[coin].append((timestamp, price))
    except Exception:
        logger.exception("Binance message processing failed")


def _binance_loop() -> None:
    while not _STOP.is_set():
        try:
            app = websocket.WebSocketApp(BINANCE_WS_URL, on_message=_on_message)
            app.run_forever(ping_interval=20, ping_timeout=10)
        except Exception:
            logger.exception("Binance websocket failed")
        _STOP.wait(5)


def start_binance() -> threading.Thread:
    _STOP.clear()
    thread = threading.Thread(target=_binance_loop, name="binance", daemon=True)
    thread.start()
    return thread


def stop() -> None:
    _STOP.set()
