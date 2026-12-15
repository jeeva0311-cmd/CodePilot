"""
Integrate ForgeFlow AI (Project2) into CodePilot Agent (P1) as app/factory package.

Steps:
1. Copy P2 backend modules (agents, api[minus auth], models, security, services)
   into P1 backend app/factory/, excluding __pycache__.
2. Rewrite imports mechanically:
     app.agents.*      -> app.factory.agents.*
     app.api.auth      -> app.factory.bridge          (get_current_user bridge)
     app.api.*         -> app.factory.api.*
     app.config        -> app.factory.config
     app.database      -> app.factory.db              (SessionLocal / get_db / Base)
     app.database.database import Base -> app.factory.db import Base
     app.models.user   -> app.factory.models.user
     app.models        -> app.factory.models
     app.security      -> app.factory.security
     app.services.*    -> app.factory.services.*
3. Write factory/__init__.py, config.py, db.py, bridge.py (auth + session bridge).
"""
import re
import shutil
from pathlib import Path

P2_APP = Path(r"c:\Users\JEEVA PRAKASINI G\Documents\Aiver projects\Project1\Project2\backend\app")
P1_BACKEND = Path(r"c:\Users\JEEVA PRAKASINI G\Documents\Aiver projects\Project1\CodePilot-Agent\backend")
FACTORY = P1_BACKEND / "app" / "factory"
P2_ROOT = Path(r"c:\Users\JEEVA PRAKASINI G\Documents\Aiver projects\Project1\Project2")

REWRITES = [
    # auth dependency bridge FIRST (before generic app.api rule)
    (re.compile(r"from app\.api\.auth import get_current_user"),
     "from app.factory.bridge import get_current_user"),
    (re.compile(r"from app\.agents\.(\S+)"), r"from app.factory.agents.\1"),
    (re.compile(r"from app\.agents import"), "from app.factory.agents import"),
    (re.compile(r"from app\.api\.(\S+)"), r"from app.factory.api.\1"),
    (re.compile(r"from app\.config import"), "from app.factory.config import"),
    (re.compile(r"from app\.config\.(\S+) import"), r"from app.factory.config import"),
    (re.compile(r"from app\.database\.database import Base"), "from app.factory.db import Base"),
    (re.compile(r"from app\.database import"), "from app.factory.db import"),
    (re.compile(r"from app\.database\.(\S+) import"), r"from app.factory.db import"),
    (re.compile(r"from app\.models\.user import User"), "from app.factory.models.user import User"),
    (re.compile(r"from app\.models\.(\S+) import"), r"from app.factory.models.\1 import"),
    (re.compile(r"from app\.models import"), "from app.factory.models import"),
    (re.compile(r"from app\.security import"), "from app.factory.security import"),
    (re.compile(r"from app\.security\.(\S+) import"), r"from app.factory.security.\1 import"),
    (re.compile(r"from app\.services\.(\S+) import"), r"from app.factory.services.\1 import"),
    (re.compile(r"from app\.services import"), "from app.factory.services import"),
    (re.compile(r"from app\.workspace\.(\S+) import"), r"from app.factory.workspace.\1 import"),
    (re.compile(r"^import app\.(\S+)", re.M), r"import app.factory.\1"),
]


def rewrite(text: str) -> str:
    for pat, repl in REWRITES:
        text = pat.sub(repl, text)
    return text


def copy_tree(src: Path, dst: Path, skip_names=()):
    for item in src.iterdir():
        if item.name in ("__pycache__",) or item.name in skip_names:
            continue
        target = dst / item.name
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            copy_tree(item, target, skip_names)
        elif item.suffix == ".py":
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(rewrite(item.read_text(encoding="utf-8")), encoding="utf-8")


def main():
    if FACTORY.exists():
        shutil.rmtree(FACTORY)
    FACTORY.mkdir(parents=True)

    # Copy module trees (skip P2's own auth route + database/config packages — replaced)
    copy_tree(P2_APP / "agents", FACTORY / "agents")
    copy_tree(P2_APP / "api", FACTORY / "api", skip_names=("auth.py",))
    copy_tree(P2_APP / "models", FACTORY / "models")
    copy_tree(P2_APP / "security", FACTORY / "security")
    copy_tree(P2_APP / "services", FACTORY / "services")
    if (P2_APP / "workspace").exists():
        copy_tree(P2_APP / "workspace", FACTORY / "workspace")

    # api package init
    api_init = FACTORY / "api" / "__init__.py"
    api_init.write_text('"""ForgeFlow API routers (mounted under /api/factory)."""\n', encoding="utf-8")

    # ── factory/__init__.py ────────────────────────────────────────────────
    (FACTORY / "__init__.py").write_text(
        '"""ForgeFlow AI — Factory module integrated into CodePilot Agent.\n\n'
        'Owns its own database engine bound to the original forgeflow.db so all\n'
        'existing records and generated projects are preserved.\n"""\n',
        encoding="utf-8",
    )

    # ── factory/config.py ─────────────────────────────────────────────────
    (FACTORY / "config.py").write_text(
        '''"""
Factory (ForgeFlow AI) configuration.

Paths deliberately point at the ORIGINAL Project2 locations so existing
database records and generated project files are preserved when the
module runs inside CodePilot Agent.
"""
import os
from pathlib import Path
from dotenv import load_dotenv

# Reuse CodePilot's .env (same provider keys)
_P1_ROOT = Path(__file__).resolve().parents[3]
load_dotenv(_P1_ROOT / ".env", override=False)

# Original ForgeFlow project root (kept as backup/reference AND as the live
# storage location for factory data + generated projects)
FORGEFLOW_ROOT = Path(r"{p2_root}")


class FactorySettings:
    # LLM — primary (OpenAI-compatible / Groq). Falls back to CodePilot's key.
    OPENAI_API_KEY: str = (
        os.getenv("OPENAI_API_KEY")
        or os.getenv("GROQ_API_KEY")
        or ""
    )
    OPENAI_MODEL: str = os.getenv("OPENAI_MODEL", os.getenv("GROQ_MODEL", "openai/gpt-oss-20b"))
    OPENAI_BASE_URL: str = os.getenv("OPENAI_BASE_URL", "https://api.groq.com/openai/v1")
    OPENAI_MAX_TOKENS: int = int(os.getenv("OPENAI_MAX_TOKENS", "8192"))
    OPENAI_TEMPERATURE: float = float(os.getenv("OPENAI_TEMPERATURE", "0.3"))

    # LLM — Gemini fallback (same key CodePilot uses)
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
    GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

    # Workflow
    MAX_DEBUG_RETRIES: int = int(os.getenv("MAX_DEBUG_RETRIES", "3"))
    COMMAND_TIMEOUT: int = int(os.getenv("COMMAND_TIMEOUT", "30"))
    MAX_FILE_SIZE_BYTES: int = int(os.getenv("MAX_FILE_SIZE_BYTES", str(512 * 1024)))
    WORKFLOW_MAX_STEPS: int = int(os.getenv("WORKFLOW_MAX_STEPS", "30"))

    # Storage — ORIGINAL ForgeFlow locations (records preserved)
    DATABASE_PATH: str = os.getenv(
        "FORGEFLOW_DATABASE_PATH", str(FORGEFLOW_ROOT / "backend" / "forgeflow.db")
    )
    GENERATED_ROOT: str = os.getenv(
        "FORGEFLOW_GENERATED_ROOT", str(FORGEFLOW_ROOT / "backend" / "generated")
    )

    CORS_ORIGINS: list = ["*"]

    @property
    def api_key_configured(self) -> bool:
        return bool(self.OPENAI_API_KEY) or bool(self.GEMINI_API_KEY)

    @property
    def database_url(self) -> str:
        return f"sqlite:///{{self.DATABASE_PATH.replace(chr(92), '/')}}"


settings = FactorySettings()
'''.format(p2_root=str(P2_ROOT)),
        encoding="utf-8",
    )

    # ── factory/db.py ─────────────────────────────────────────────────────
    (FACTORY / "db.py").write_text(
        '''"""
Factory database — separate engine bound to the ORIGINAL forgeflow.db.

Kept fully independent from CodePilot's database so neither module can
corrupt the other and all existing ForgeFlow records remain intact.
"""
import threading
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, declarative_base

from app.factory.config import settings

engine = create_engine(
    "sqlite:///" + settings.DATABASE_PATH.replace("\\\\", "/"),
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
    Workflow, AgentTask, AgentExecution, GeneratedFile,
    TestCase, BugReport, Documentation, Approval, ProjectMemory,
)

_MIGRATIONS = [
    ("agent_tasks", "workflow_id", "VARCHAR(64)"),
]


def init_factory_db():
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        for table, column, col_type in _MIGRATIONS:
            try:
                cur = conn.exec_driver_sql(f"PRAGMA table_info({{table}})")
                cols = [r[1] for r in cur.fetchall()]
                if column not in cols:
                    conn.exec_driver_sql(
                        f"ALTER TABLE {{table}} ADD COLUMN {{column}} {{col_type}}"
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
''',
        encoding="utf-8",
    )

    # ── factory/bridge.py ────────────────────────────────────────────────
    (FACTORY / "bridge.py").write_text(
        '''"""
Authentication bridge — one CodePilot login grants Factory access.

Resolves the CodePilot JWT (P1 token), then finds-or-creates the matching
ForgeFlow user row by email. Legacy ForgeFlow accounts with the same email
keep ownership of their existing projects.
"""
import secrets
from fastapi import Depends
from sqlalchemy.orm import Session

from app.api.auth import get_current_user as cp_get_current_user
from app.factory.db import get_db
from app.factory.models.user import User


def get_current_user(
    user=Depends(cp_get_current_user),
    db: Session = Depends(get_db),
) -> User:
    fu = db.query(User).filter(User.email == user.email).first()
    if fu is None:
        base = (user.username or user.email.split("@")[0] or "factory_user")
        username = base
        n = 1
        while db.query(User).filter(User.username == username).first():
            username = f"{{base}}{{n}}"
            n += 1
        fu = User(
            email=user.email,
            username=username,
            password_hash=secrets.token_hex(24),  # never used for login
        )
        db.add(fu)
        db.commit()
        db.refresh(fu)
    return fu
''',
        encoding="utf-8",
    )

    files = [p for p in FACTORY.rglob("*.py")]
    print(f"Copied + rewrote {len(files)} files into {FACTORY}")
    for p in sorted(files)[:60]:
        print("  ", p.relative_to(P1_BACKEND))


if __name__ == "__main__":
    main()
