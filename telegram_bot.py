import logging
import threading

import requests

from config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, TELEGRAM_POLLING_ENABLED
from database import statistics

logger = logging.getLogger("TELEGRAM")
_STOP = threading.Event()


def configured() -> bool:
    return bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)


def send_message(text: str) -> bool:
    if not configured():
        return False
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text[:4096]}, timeout=30,
        )
        response.raise_for_status()
        return True
    except Exception as exc:
        logger.warning("Telegram send failed: %s", exc)
        return False


def status_text() -> str:
    stats = statistics()
    return (
        "🧪 PAPER REBALANCER STATUS\n\n"
        f"Рынков найдено: {stats['markets']}\n"
        f"Снимков: {stats['snapshots']}\n"
        f"Виртуальных сделок: {stats['trades']}\n"
        f"Завершённых симуляций: {stats['results']}\n"
        f"Реализованный paper PnL: ${stats['realized_pnl']:.2f}\n"
        f"Гарантированных позиций: {stats['guaranteed']}"
    )


def _polling_loop() -> None:
    offset = 0
    while not _STOP.is_set():
        try:
            response = requests.get(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates",
                params={"offset": offset, "timeout": 25}, timeout=35,
            )
            response.raise_for_status()
            for update in response.json().get("result", []):
                offset = max(offset, int(update.get("update_id", 0)) + 1)
                message = update.get("message") or {}
                chat_id = str((message.get("chat") or {}).get("id") or "")
                text = str(message.get("text") or "").split("@")[0].strip().lower()
                if chat_id != str(TELEGRAM_CHAT_ID):
                    continue
                if text in {"/start", "/help"}:
                    send_message("Команды:\n/status — статистика\n/ping — проверка\n\nБот работает только в PAPER MODE.")
                elif text == "/status":
                    send_message(status_text())
                elif text == "/ping":
                    send_message("🏓 Pong. Paper bot работает.")
        except Exception as exc:
            logger.warning("Telegram polling failed: %s", exc)
            _STOP.wait(5)


def start_polling() -> threading.Thread | None:
    if not configured() or not TELEGRAM_POLLING_ENABLED:
        return None
    _STOP.clear()
    thread = threading.Thread(target=_polling_loop, name="telegram", daemon=True)
    thread.start()
    return thread


def stop() -> None:
    _STOP.set()
