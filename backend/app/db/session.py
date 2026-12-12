from __future__ import annotations

import logging
from typing import Any, Generator
from urllib.parse import urlparse

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.db.base import Base

logger = logging.getLogger(__name__)


def normalize_database_url(raw_url: str | None) -> str:
    """Normalize PostgreSQL/Neon connection strings for SQLAlchemy + psycopg2."""
    settings = get_settings()
    if not raw_url or not raw_url.strip():
        # Local dev fallback file inside javis/data so the app remains inspectable
        # before the user provides their Neon DATABASE_URL in .env.
        fallback_path = (settings.data_dir / "yoursbuddy_dev.sqlite3").resolve()
        return f"sqlite:///{fallback_path.as_posix()}"

    url = raw_url.strip()
    if url.startswith("postgres://"):
        url = "postgresql+psycopg2://" + url[len("postgres://") :]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg2://" + url[len("postgresql://") :]
    return url


def build_engine(database_url: str | None = None) -> Engine:
    settings = get_settings()
    normalized = normalize_database_url(database_url if database_url is not None else settings.database_url)
    if normalized.startswith("sqlite"):
        eng = create_engine(
            normalized,
            connect_args={"check_same_thread": False, "timeout": 30.0},
            future=True,
        )

        @event.listens_for(eng, "connect")
        def _set_sqlite_pragmas(dbapi_conn, _conn_record):
            cur = dbapi_conn.cursor()
            try:
                cur.execute("PRAGMA journal_mode=WAL;")
                cur.execute("PRAGMA busy_timeout=30000;")
            finally:
                cur.close()

        return eng

    return create_engine(
        normalized,
        pool_pre_ping=True,
        pool_recycle=60,
        pool_size=5,
        max_overflow=10,
        future=True,
        connect_args={"connect_timeout": 15},
    )


engine: Engine = build_engine()
SessionLocal = sessionmaker(
    autocommit=False, autoflush=False, expire_on_commit=False, bind=engine, future=True
)
_primary_db_error: str | None = None


def reconfigure_engine(database_url: str | None = None) -> Engine:
    global engine, _primary_db_error
    if database_url == "":
        pass
    else:
        _primary_db_error = None
    engine = build_engine(database_url)
    SessionLocal.configure(bind=engine)
    return engine


def init_db(target_engine: Engine | None = None) -> None:
    # Ensure all models are imported before create_all
    import app.db.models  # noqa: F401
    import time

    global _primary_db_error
    active_engine = target_engine or engine
    last_exc: Exception | None = None
    for attempt in range(1, 4):
        try:
            Base.metadata.create_all(bind=active_engine)
            logger.info("Database schema verified successfully on attempt %d", attempt)
            return
        except Exception as exc:
            last_exc = exc
            logger.warning("Database init attempt %d failed: %s", attempt, exc)
            if "exceeded the quota" in str(exc).lower() or "quota" in str(exc).lower():
                break
            if attempt < 3:
                time.sleep(2)

    if target_engine is None and active_engine.dialect.name != "sqlite" and get_settings().environment != "test":
        _primary_db_error = str(last_exc) if last_exc else "Primary database unavailable"
        logger.warning(
            "Primary PostgreSQL unavailable (%s). Falling back to local SQLite so Jarvis stays online.",
            _primary_db_error,
        )
        try:
            get_settings().ensure_directories()
            fallback_eng = reconfigure_engine("")
            Base.metadata.create_all(bind=fallback_eng)
            logger.info("Local SQLite fallback schema initialized successfully.")
            return
        except Exception as fb_exc:
            logger.error("SQLite fallback init failed: %s", fb_exc)

    logger.error("Database init could not complete all tables, proceeding with available schema.")


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_database_status() -> dict[str, Any]:
    settings = get_settings()
    raw_url = settings.database_url
    is_neon_configured = bool(raw_url and raw_url.strip() and not raw_url.strip().startswith("sqlite"))
    provider = "sqlite_local_fallback"
    masked_host = "local_sqlite"

    if engine.dialect.name == "sqlite":
        provider = "sqlite_local_fallback"
        masked_host = "local_sqlite"
    elif is_neon_configured and raw_url:
        parsed = urlparse(raw_url.strip())
        hostname = parsed.hostname or "unknown"
        provider = "neon_postgresql" if "neon" in hostname.lower() else "postgresql"
        masked_host = hostname

    connected = False
    error: str | None = _primary_db_error
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        connected = True
    except Exception as exc:  # noqa: BLE001
        error = str(exc)

    return {
        "configured": is_neon_configured,
        "provider": provider,
        "host": masked_host,
        "connected": connected,
        "fallback_active": engine.dialect.name == "sqlite" and is_neon_configured,
        "error": error,
    }

