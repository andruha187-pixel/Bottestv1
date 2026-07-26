import json
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterator

from config import DB_FILE

_LOCK = threading.RLock()


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=30000")
    return con


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    with _LOCK:
        con = connect()
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()


def init_database() -> None:
    with transaction() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS markets (
                condition_id TEXT PRIMARY KEY,
                coin TEXT NOT NULL,
                title TEXT NOT NULL,
                slug TEXT,
                start_timestamp INTEGER NOT NULL,
                end_timestamp INTEGER NOT NULL,
                up_token_id TEXT NOT NULL,
                down_token_id TEXT NOT NULL,
                first_seen REAL NOT NULL,
                last_seen REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL,
                condition_id TEXT NOT NULL,
                coin TEXT NOT NULL,
                market_second REAL,
                reference_price REAL,
                reference_change_5s REAL,
                reference_change_20s REAL,
                up_bid REAL,
                up_ask REAL,
                up_spread REAL,
                down_bid REAL,
                down_ask REAL,
                down_spread REAL
            );

            CREATE TABLE IF NOT EXISTS paper_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL,
                condition_id TEXT NOT NULL,
                coin TEXT NOT NULL,
                side TEXT NOT NULL,
                price REAL NOT NULL,
                quantity REAL NOT NULL,
                cost REAL NOT NULL,
                score REAL NOT NULL,
                reason TEXT NOT NULL,
                before_json TEXT NOT NULL,
                after_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS paper_results (
                condition_id TEXT PRIMARY KEY,
                coin TEXT NOT NULL,
                title TEXT NOT NULL,
                end_timestamp INTEGER NOT NULL,
                up_qty REAL NOT NULL,
                down_qty REAL NOT NULL,
                total_spent REAL NOT NULL,
                pnl_if_up REAL NOT NULL,
                pnl_if_down REAL NOT NULL,
                winner TEXT,
                realized_pnl REAL,
                trade_count INTEGER NOT NULL,
                finalized_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_snapshots_condition_time
            ON snapshots(condition_id, timestamp);
            CREATE INDEX IF NOT EXISTS idx_paper_trades_condition_time
            ON paper_trades(condition_id, timestamp);
            """
        )


def upsert_market(market: dict[str, Any], now: float) -> None:
    with transaction() as con:
        con.execute(
            """
            INSERT INTO markets (
                condition_id, coin, title, slug, start_timestamp, end_timestamp,
                up_token_id, down_token_id, first_seen, last_seen
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(condition_id) DO UPDATE SET
                title=excluded.title,
                slug=excluded.slug,
                start_timestamp=excluded.start_timestamp,
                end_timestamp=excluded.end_timestamp,
                up_token_id=excluded.up_token_id,
                down_token_id=excluded.down_token_id,
                last_seen=excluded.last_seen
            """,
            (
                market["condition_id"], market["coin"], market["title"], market.get("slug"),
                market["start_timestamp"], market["end_timestamp"], market["up_token_id"],
                market["down_token_id"], now, now,
            ),
        )


def insert_snapshot(row: dict[str, Any]) -> None:
    columns = list(row)
    values = [row[column] for column in columns]
    with transaction() as con:
        con.execute(
            f"INSERT INTO snapshots ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
            values,
        )


def insert_paper_trade(row: dict[str, Any]) -> None:
    data = dict(row)
    data["before_json"] = json.dumps(data["before_json"], ensure_ascii=False)
    data["after_json"] = json.dumps(data["after_json"], ensure_ascii=False)
    columns = list(data)
    with transaction() as con:
        con.execute(
            f"INSERT INTO paper_trades ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
            [data[column] for column in columns],
        )


def upsert_result(row: dict[str, Any]) -> None:
    columns = list(row)
    placeholders = ",".join("?" for _ in columns)
    updates = ",".join(f"{column}=excluded.{column}" for column in columns if column != "condition_id")
    with transaction() as con:
        con.execute(
            f"INSERT INTO paper_results ({','.join(columns)}) VALUES ({placeholders}) "
            f"ON CONFLICT(condition_id) DO UPDATE SET {updates}",
            [row[column] for column in columns],
        )


def statistics() -> dict[str, float | int]:
    with connect() as con:
        markets = con.execute("SELECT COUNT(*) FROM markets").fetchone()[0]
        snapshots = con.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
        trades = con.execute("SELECT COUNT(*) FROM paper_trades").fetchone()[0]
        results = con.execute("SELECT COUNT(*) FROM paper_results").fetchone()[0]
        realized = con.execute("SELECT COALESCE(SUM(realized_pnl),0) FROM paper_results").fetchone()[0]
        guaranteed = con.execute(
            "SELECT COUNT(*) FROM paper_results WHERE pnl_if_up > 0 AND pnl_if_down > 0"
        ).fetchone()[0]
    return {
        "markets": int(markets), "snapshots": int(snapshots), "trades": int(trades),
        "results": int(results), "realized_pnl": float(realized), "guaranteed": int(guaranteed),
    }
