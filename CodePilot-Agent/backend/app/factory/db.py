"""
Factory database — separate engine bound to the ORIGINAL forgeflow.db.

Kept fully independent from CodePilot's database so neither module can
corrupt the other and all existing ForgeFlow records remain intact.
"""
import threading
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, declarative_base

from app.factory.config import settings

engine = create_engine(
    "sqlite:///" + settings.DATABASE_PATH.replace("\\", "/"),
    connect_args={"check_same_thread": False},
    echo=False,
)


@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_conn, _):
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

# Import every model so create_all registers all tables
from app.factory.models import (  # noqa: E402,F401
    User, Project, Requirement, ArchitectureDecision,
    Workflow, AgentTask, AgentExecution, GeneratedFile, FileVersion,
    TestCase, BugReport, Documentation, Approval, ProjectMemory,
)

_MIGRATIONS = [
    ("agent_tasks", "workflow_id", "VARCHAR(64)"),
    ("projects", "project_mode", "VARCHAR(32) DEFAULT 'new'"),
    ("projects", "source_type", "VARCHAR(32) DEFAULT ''"),
    ("projects", "source_path", "TEXT DEFAULT ''"),
    ("projects", "require_approval", "BOOLEAN DEFAULT 0"),
    ("projects", "repo_analysis", "JSON"),
    ("workflows", "execution_mode", "VARCHAR(24) DEFAULT 'auto'"),
    ("workflows", "selected_stages", "JSON"),
    ("workflows", "skip_stages", "JSON"),
    ("workflows", "skipped_stages", "JSON"),
    ("workflows", "stage_decisions", "JSON"),
    ("workflows", "stop_after_stage", "VARCHAR(48) DEFAULT ''"),
    ("workflows", "checkpoint_thread_id", "VARCHAR(64) DEFAULT ''"),
]


def init_factory_db():
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        for table, column, col_type in _MIGRATIONS:
            try:
                cur = conn.exec_driver_sql(f"PRAGMA table_info({table})")
                cols = [r[1] for r in cur.fetchall()]
                if column not in cols:
                    conn.exec_driver_sql(
                        f"ALTER TABLE {table} ADD COLUMN {column} {col_type}"
                    )
                    conn.commit()
            except Exception:
                pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
