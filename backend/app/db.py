"""SQLite 저장소. 표준 라이브러리 sqlite3만 사용합니다."""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS news (
    id TEXT PRIMARY KEY,              -- url 해시
    symbol TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT,
    source TEXT,
    published_at TEXT,                -- ISO8601 UTC
    fetched_at TEXT,
    analysis_json TEXT                -- LLM 구조화 결과
);
CREATE INDEX IF NOT EXISTS idx_news_symbol ON news(symbol, published_at);

CREATE TABLE IF NOT EXISTS scores (
    run_at TEXT NOT NULL,
    symbol TEXT NOT NULL,
    payload_json TEXT NOT NULL,       -- 점수·근거·비중 전체
    PRIMARY KEY (run_at, symbol)
);

CREATE TABLE IF NOT EXISTS recommendations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    symbol TEXT NOT NULL,
    score REAL NOT NULL,
    price REAL NOT NULL,
    currency TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    name TEXT,
    market TEXT,
    currency TEXT NOT NULL,
    shares REAL NOT NULL,
    entry_price REAL NOT NULL,
    stop_price REAL,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    exit_price REAL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS alerts_sent (
    key TEXT PRIMARY KEY,             -- 중복 알림 방지용
    sent_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings_kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@contextmanager
def connect(db_path: Path | None = None):
    conn = sqlite3.connect(db_path or settings.db_path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(db_path: Path | None = None) -> None:
    with connect(db_path) as conn:
        conn.executescript(SCHEMA)


# ---------- 사용자 설정 (앱에서 변경) ----------
DEFAULT_USER_SETTINGS = {
    "capital_krw": 10_000_000,        # 모의 투자 원금 (₩)
    "risk_per_trade_pct": 1.0,        # 1회 최대 손실 허용 (원금 대비 %)
    "max_position_pct": 15.0,         # 한 종목 최대 비중 (%)
    "max_total_exposure_pct": 80.0,   # 전체 주식 비중 상한 (%)
    "atr_stop_multiple": 2.0,         # 손절폭 = ATR × 배수
}


def get_user_settings() -> dict:
    out = dict(DEFAULT_USER_SETTINGS)
    with connect() as conn:
        for row in conn.execute("SELECT key, value FROM settings_kv"):
            if row["key"] in out:
                out[row["key"]] = json.loads(row["value"])
    return out


def update_user_settings(patch: dict) -> dict:
    with connect() as conn:
        for k, v in patch.items():
            if k in DEFAULT_USER_SETTINGS and v is not None:
                conn.execute(
                    "INSERT INTO settings_kv(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (k, json.dumps(v)),
                )
    return get_user_settings()
