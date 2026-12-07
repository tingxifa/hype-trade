from __future__ import annotations

from pathlib import Path
from typing import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings


class Base(DeclarativeBase):
    pass


def _ensure_sqlite_dir(url: str) -> None:
    if url.startswith("sqlite:///"):
        raw_path = url.replace("sqlite:///", "", 1)
        if raw_path and raw_path != ":memory:":
            Path(raw_path).parent.mkdir(parents=True, exist_ok=True)


def create_db_engine(database_url: str | None = None):
    url = database_url or settings.database_url
    _ensure_sqlite_dir(url)
    connect_args = {"check_same_thread": False, "timeout": 15} if url.startswith("sqlite") else {}
    eng = create_engine(url, connect_args=connect_args, future=True)

    if url.startswith("sqlite"):
        @event.listens_for(eng, "connect")
        def _set_sqlite_pragma(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA busy_timeout=15000;")
            cursor.close()

    return eng


engine = create_db_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def init_db(target_engine=None) -> None:
    from sqlalchemy import text
    from app import models  # noqa: F401
    eng = target_engine or engine
    Base.metadata.create_all(bind=eng)
    # Lightweight SQLite schema migration for existing DBs
    if str(eng.url).startswith("sqlite"):
        with eng.begin() as conn:
            ev_cols = [row[1] for row in conn.execute(text("PRAGMA table_info(event_logs)")).fetchall()]
            if ev_cols and "trading_mode" not in ev_cols:
                conn.execute(text("ALTER TABLE event_logs ADD COLUMN trading_mode VARCHAR(16) NOT NULL DEFAULT 'PAPER'"))

            st_cols = [row[1] for row in conn.execute(text("PRAGMA table_info(strategies)")).fetchall()]
            if st_cols:
                migrations = [
                    ("stop_loss_ref", "VARCHAR(16) NOT NULL DEFAULT 'ANCHOR'"),
                    ("take_profit_pct", "FLOAT NOT NULL DEFAULT 0.0"),
                    ("on_take_profit", "VARCHAR(16) NOT NULL DEFAULT 'PAUSE'"),
                    ("reversal_stop_pct", "FLOAT NOT NULL DEFAULT 0.0"),
                    ("strategy_peak_price", "FLOAT"),
                    ("reentry_mode", "VARCHAR(20) NOT NULL DEFAULT 'REBOUND'"),
                    ("reentry_rebound_pct", "FLOAT NOT NULL DEFAULT 0.8"),
                    ("reentry_candle_interval", "VARCHAR(8) NOT NULL DEFAULT '5m'"),
                    ("reentry_confirm_candles", "INTEGER NOT NULL DEFAULT 2"),
                    ("reentry_require_ema", "BOOLEAN NOT NULL DEFAULT 1"),
                    ("max_consecutive_losses", "INTEGER NOT NULL DEFAULT 3"),
                    ("consecutive_losses", "INTEGER NOT NULL DEFAULT 0"),
                    ("last_stop_price", "FLOAT"),
                    ("reentry_extreme_price", "FLOAT"),
                    ("stop_reason", "TEXT"),
                    ("on_reversal", "VARCHAR(20) NOT NULL DEFAULT 'TREND_WAIT'"),
                    ("trend_recovery_interval", "VARCHAR(8) NOT NULL DEFAULT '1h'"),
                    ("trend_recovery_rebound_pct", "FLOAT NOT NULL DEFAULT 5.0"),
                    ("trend_recovery_reset_margin", "BOOLEAN NOT NULL DEFAULT 0"),
                    ("breakeven_trigger_roe_pct", "FLOAT NOT NULL DEFAULT 0.0"),
                ]
                for col_name, col_def in migrations:
                    if col_name not in st_cols:
                        conn.execute(text(f"ALTER TABLE strategies ADD COLUMN {col_name} {col_def}"))


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
