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


def _timestamp
