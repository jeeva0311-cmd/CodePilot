"""Settings endpoints — dual-provider (Groq + Gemini), model selection, test connections."""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional
from datetime import datetime
import os

from app.database import get_db
from app.models import Setting
from app.config import settings as app_settings

router = APIRouter()


class SettingUpdate(BaseModel):
    key: str
    value: str


class ProviderSwitch(BaseModel):
    provider: str           # "groq" | "gemini"
    groq_api_key: str = ""
    groq_model: str = ""
    gemini_api_key: str = ""
    gemini_model: str = ""


_GROQ_MODELS = [
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
    "gemma2-9b-it",
]

_GEMINI_MODELS = [
    "gemini-3.8-flash",
    "gemini-2.0-flash-exp",
    "gemini-2.0-flash-lite",
    "gemini-1.5-flash",
    "gemini-1.5-pro",
]


@router.get("/settings")
def get_settings(db: Session = Depends(get_db)):
    rows = {r.key: r.value for r in db.query(Setting).all()}
    return {
        # Active provider
        "active_provider": rows.get("active_provider", app_settings.ACTIVE_PROVIDER),
        # Groq
        "groq_model": rows.get("groq_model", app_settings.GROQ_MODEL),
        "groq_configured": bool(app_settings.GROQ_API_KEY and app_settings.GROQ_API_KEY != "your-groq-key-here"),
        "groq_models": _GROQ_MODELS,
        # Gemini
        "gemini_model": rows.get("gemini_model", app_settings.GEMINI_MODEL),
        "gemini_configured": bool(app_settings.GEMINI_API_KEY and app_settings.GEMINI_API_KEY != "your-gemini-key-here"),
        "gemini_models": _GEMINI_MODELS,
        # Legacy / convenience fields
        "model": rows.get("groq_model" if app_settings.ACTIVE_PROVIDER == "groq" else "gemini_model",
                          app_settings.active_model),
        "api_key_configured": app_settings.api_key_configured,
        # Agent behaviour
        "max_iterations": rows.get("max_iterations", str(app_settings.MAX_AGENT_ITERATIONS)),
        "command_timeout": rows.get("command_timeout", str(app_settings.COMMAND_TIMEOUT)),
        "require_approval_high": rows.get("require_approval_high", "true"),
        "require_approval_medium": rows.get("require_approval_medium", "false"),
        # RAG
        "rag_enabled": str(app_settings.RAG_ENABLED).lower(),
        "rag_top_k": str(app_settings.RAG_TOP_K),
    }


@router.post("/settings")
def update_setting(body: SettingUpdate, db: Session = Depends(get_db)):
    """Generic key/value setting — does NOT accept raw API keys."""
    blocked = ("groq_api_key", "gemini_api_key", "api_key", "openai_api_key", "secret")
    if body.key.lower() in blocked:
        return {"error": "API keys must be set via /api/settings/provider — not stored in DB."}

    _upsert(db, body.key, body.value)

    # Apply live
    if body.key == "max_iterations":
        try:
            app_settings.MAX_AGENT_ITERATIONS = int(body.value)
        except ValueError:
            pass
    elif body.key == "command_timeout":
        try:
            app_settings.COMMAND_TIMEOUT = int(body.value)
        except ValueError:
            pass
    elif body.key == "require_approval_high":
        app_settings.REQUIRE_APPROVAL_FOR_HIGH_RISK = body.value.lower() == "true"
    elif body.key == "require_approval_medium":
        app_settings.REQUIRE_APPROVAL_FOR_MEDIUM_RISK = body.value.lower() == "true"
    elif body.key in ("groq_model", "gemini_model"):
        if body.key == "groq_model":
            app_settings.GROQ_MODEL = body.value
        else:
            app_settings.GEMINI_MODEL = body.value
        app_settings.reset_llm_client()
    elif body.key == "active_provider":
        app_settings.set_provider(body.value)

    return {"success": True, "key": body.key}


@router.post("/settings/provider")
def update_provider(body: ProviderSwitch, db: Session = Depends(get_db)):
    """
    Switch active provider and update API keys and model selections.
    Keys are stored only in memory — never persisted to DB.
    """
    provider = body.provider.lower()
    if provider not in ("groq", "gemini"):
        return {"error": f"Unknown provider: {provider}. Must be 'groq' or 'gemini'."}

    # Apply keys to in-memory settings (never to DB)
    if body.groq_api_key:
        app_settings.GROQ_API_KEY = body.groq_api_key
    if body.groq_model:
        app_settings.GROQ_MODEL = body.groq_model
    if body.gemini_api_key:
        app_settings.GEMINI_API_KEY = body.gemini_api_key
    if body.gemini_model:
        app_settings.GEMINI_MODEL = body.gemini_model

    app_settings.set_provider(provider)

    # Persist non-sensitive parts
    _upsert(db, "active_provider", provider)
    if body.groq_model:
        _upsert(db, "groq_model", body.groq_model)
    if body.gemini_model:
        _upsert(db, "gemini_model", body.gemini_model)

    return {
        "success": True,
        "active_provider": provider,
        "groq_model": app_settings.GROQ_MODEL,
        "gemini_model": app_settings.GEMINI_MODEL,
        "groq_configured": bool(app_settings.GROQ_API_KEY and app_settings.GROQ_API_KEY != "your-groq-key-here"),
        "gemini_configured": bool(app_settings.GEMINI_API_KEY and app_settings.GEMINI_API_KEY != "your-gemini-key-here"),
    }


@router.get("/settings/test/{provider}")
async def test_provider(provider: str):
    """Test a specific provider's connection without switching the active one."""
    from app.agent.llm_client import llm_client
    p = provider.lower()
    if p not in ("groq", "gemini"):
        return {"status": "error", "message": f"Unknown provider: {provider}"}
    result = llm_client.test_provider(p)
    return result


@router.get("/settings/db-info")
def db_info():
    db_path = app_settings.DATABASE_PATH
    size = os.path.getsize(db_path) if os.path.exists(db_path) else 0
    return {"path": db_path, "size_bytes": size, "size_kb": round(size / 1024, 2)}


def _upsert(db, key: str, value: str):
    row = db.query(Setting).filter(Setting.key == key).first()
    if row:
        row.value = value
        row.updated_at = datetime.utcnow()
    else:
        db.add(Setting(key=key, value=value))
    db.commit()
