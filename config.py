import os
from pathlib import Path

DATA_DIR = Path(os.getenv("DATA_DIR", "/var/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_FILE = str(DATA_DIR / "paper_rebalancer.db")
LOG_FILE = str(DATA_DIR / "paper_rebalancer.log")

GAMMA_API_URL = "https://gamma-api.polymarket.com"
CLOB_API_URL = "https://clob.polymarket.com"
BINANCE_WS_URL = (
    "wss://stream.binance.com:9443/stream"
    "?streams=btcusdt@aggTrade/ethusdt@aggTrade"
)

SUPPORTED_COINS = {"BTC": "BTCUSDT", "ETH": "ETHUSDT"}

MARKET_REFRESH_INTERVAL = float(os.getenv("MARKET_REFRESH_INTERVAL", "10"))
DECISION_INTERVAL = float(os.getenv("DECISION_INTERVAL", "1"))
HEARTBEAT_INTERVAL = float(os.getenv("HEARTBEAT_INTERVAL", "30"))
HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT", "15"))

# Только симуляция. В этой версии реальные ордера отсутствуют намеренно.
PAPER_MODE = True

START_DELAY_SEC = int(os.getenv("START_DELAY_SEC", "5"))
STOP_BEFORE_END_SEC = int(os.getenv("STOP_BEFORE_END_SEC", "35"))
MAX_MARKET_CAPITAL_USDC = float(os.getenv("MAX_MARKET_CAPITAL_USDC", "20"))
MAX_WORST_PNL_LOSS = float(os.getenv("MAX_WORST_PNL_LOSS", "4"))
MIN_SCORE = float(os.getenv("MIN_SCORE", "0.08"))
MIN_SECONDS_BETWEEN_TRADES = float(os.getenv("MIN_SECONDS_BETWEEN_TRADES", "5"))
MAX_SPREAD = float(os.getenv("MAX_SPREAD", "0.08"))
MAX_ASK_PRICE = float(os.getenv("MAX_ASK_PRICE", "0.96"))

PAPER_LOTS = {
    "BTC": float(os.getenv("BTC_PAPER_LOT", "2")),
    "ETH": float(os.getenv("ETH_PAPER_LOT", "2")),
}

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
TELEGRAM_POLLING_ENABLED = os.getenv("TELEGRAM_POLLING_ENABLED", "true").lower() == "true"
