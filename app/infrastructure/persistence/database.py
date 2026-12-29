"""Database connection setup, WAL mode configuration, and session factories."""

from __future__ import annotations

from pathlib import Path
from sqlite3 import Connection as SqliteConnection

from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.orm import Session, scoped_session, sessionmaker
from sqlalchemy.pool import QueuePool

from app.infrastructure.persistence.models import Base

# F1a: columns added to `downloads` after the table first shipped. An existing
# SQLite file's schema predates them, and create_all() only creates missing
# tables, never missing columns on a table that already exists, so a startup
# migration has to add them explicitly. Each DDL fragment must be valid on its
# own as an ADD COLUMN clause, and nullable/defaulted so it's safe against rows
# already in the table.
_DOWNLOADS_MIGRATED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("media_type", "TEXT"),
    ("variant", "TEXT"),
    ("companion_audio_url", "TEXT"),
    ("is_live", "BOOLEAN NOT NULL DEFAULT 0"),
    ("codecs", "TEXT"),
    ("expected_checksum", "TEXT"),
    ("checksum_algo", "TEXT"),
    ("retry_policy", "TEXT"),
)


def configure_sqlite_pragmas(db_engine: Engine) -> None:
    """Apply high-performance and concurrency PRAGMAs to SQLite connection."""

    @event.listens_for(db_engine, "connect")
    def set_pragmas(dbapi_connection: SqliteConnection, connection_record: object) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode = WAL;")
        cursor.execute("PRAGMA synchronous = NORMAL;")
        cursor.execute("PRAGMA busy_timeout = 5000;")
        cursor.execute("PRAGMA foreign_keys = ON;")
        cursor.execute("PRAGMA cache_size = -65536;")  # 64 MB RAM cache
        cursor.execute("PRAGMA mmap_size = 268435456;")  # 256 MB memory-mapped I/O
        cursor.execute("PRAGMA temp_store = MEMORY;")
        cursor.close()


def create_sqlite_engine(db_path: Path) -> Engine:
    """Create an SQLite engine configured with QueuePool for connection reuse."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        poolclass=QueuePool,
        pool_size=5,
        max_overflow=0,
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    configure_sqlite_pragmas(engine)
    return engine


def _migrate_downloads_table_columns(engine: Engine) -> None:
    """Add any `downloads` columns missing from a pre-existing SQLite file.

    Idempotent: a fresh database (columns already present via create_all()) or
    an already-migrated one is left untouched. Only ever adds columns to the
    `downloads` table; no other table or column is touched.
    """
    inspector = inspect(engine)
    if "downloads" not in inspector.get_table_names():
        return

    existing_columns = {column["name"] for column in inspector.get_columns("downloads")}
    missing_columns = [
        (name, ddl_type)
        for name, ddl_type in _DOWNLOADS_MIGRATED_COLUMNS
        if name not in existing_columns
    ]
    if not missing_columns:
        return

    with engine.begin() as connection:
        for name, ddl_type in missing_columns:
            connection.execute(text(f"ALTER TABLE downloads ADD COLUMN {name} {ddl_type}"))


def init_database(engine: Engine) -> None:
    """Initialize database tables from Declarative Base."""
    Base.metadata.create_all(engine)
    _migrate_downloads_table_columns(engine)


def create_session_factory(engine: Engine) -> scoped_session[Session]:
    """Create a thread-safe scoped session factory."""
    return scoped_session(
        sessionmaker(
            bind=engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
        )
    )
