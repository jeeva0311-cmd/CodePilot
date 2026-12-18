"""
SQLite database setup using SQLAlchemy (synchronous core + ORM).
"""
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, declarative_base
from app.config import settings

engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False},
    echo=False,
)

# Enable WAL mode for better concurrency
@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_conn, _):
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    """FastAPI dependency — yields a DB session and closes it afterwards."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db():
    """Create all tables. Safe to call multiple times.

    Also applies light in-place migrations for columns added after
    initial deployment (SQLite can't ALTER via create_all).
    """
    # Import models so SQLAlchemy registers them before create_all
    from app.models import conversation, task, tool_execution, file_change, setting, user  # noqa: F401
    from app.models import approval  # noqa: F401
    from app.testing import models as _testing_models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    _migrate(engine)


def _migrate(engine):
    """Add columns that older databases may be missing (idempotent)."""
    import sqlite3

    migrations = [
        # (table, column, ddl_type)
        ("conversations", "user_id", "VARCHAR(64)"),
        ("agent_tasks",   "tokens_in",  "INTEGER DEFAULT 0"),
        ("agent_tasks",   "tokens_out", "INTEGER DEFAULT 0"),
    ]

    with engine.connect() as conn:
        for table, column, col_type in migrations:
            try:
                cur = conn.exec_driver_sql(f"PRAGMA table_info({table})")
                cols = [row[1] for row in cur.fetchall()]
                if column not in cols:
                    conn.exec_driver_sql(
                        f"ALTER TABLE {table} ADD COLUMN {column} {col_type}"
                    )
                    conn.commit()
            except Exception:
                pass
