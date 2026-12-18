"""
Application configuration — reads from environment / .env file.
Never put secrets directly in this file.
Supports two AI providers: Groq (OpenAI-compatible) and Google Gemini.
"""
import os
from pathlib import Path
from dotenv import load_dotenv

_ROOT = Path(__file__).resolve().parents[3]
# Always reload from disk so the latest .env is picked up
load_dotenv(_ROOT / ".env", override=True)


class Settings:
    # ── Active provider ───────────────────────────────────────────────────
    ACTIVE_PROVIDER: str = os.getenv("ACTIVE_PROVIDER", "groq")  # "groq" | "gemini"

    # ── Groq ──────────────────────────────────────────────────────────────
    GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "")
    GROQ_BASE_URL: str = os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1")
    GROQ_MODEL: str = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")

    # ── Google Gemini ─────────────────────────────────────────────────────
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
    GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

    # ── Derived active-provider settings (used by llm_client) ─────────────
    # These are computed from the active provider and can be patched live.
    @property
    def OPENAI_API_KEY(self) -> str:
        return self.GROQ_API_KEY if self.ACTIVE_PROVIDER == "groq" else ""

    @property
    def OPENAI_BASE_URL(self) -> str:
        return self.GROQ_BASE_URL if self.ACTIVE_PROVIDER == "groq" else ""

    @property
    def OPENAI_MODEL(self) -> str:
        return self.GROQ_MODEL if self.ACTIVE_PROVIDER == "groq" else self.GEMINI_MODEL

    # ── LLM parameters ────────────────────────────────────────────────────
    OPENAI_MAX_TOKENS: int = int(os.getenv("OPENAI_MAX_TOKENS", "4096"))
    OPENAI_TEMPERATURE: float = float(os.getenv("OPENAI_TEMPERATURE", "0.2"))

    # ── Auth ──────────────────────────────────────────────────────────────
    JWT_SECRET: str = os.getenv("JWT_SECRET", "codepilot-change-me")
    JWT_EXPIRE_MINUTES: int = int(os.getenv("JWT_EXPIRE_MINUTES", "10080"))

    # ── Agent ─────────────────────────────────────────────────────────────
    MAX_AGENT_ITERATIONS: int = int(os.getenv("MAX_AGENT_ITERATIONS", "12"))
    COMMAND_TIMEOUT: int = int(os.getenv("COMMAND_TIMEOUT", "30"))
    MAX_FILE_SIZE_BYTES: int = int(os.getenv("MAX_FILE_SIZE_BYTES", str(1024 * 512)))

    # ── RAG ───────────────────────────────────────────────────────────────
    RAG_ENABLED: bool = os.getenv("RAG_ENABLED", "true").lower() == "true"
    RAG_CHUNK_SIZE: int = int(os.getenv("RAG_CHUNK_SIZE", "800"))
    RAG_CHUNK_OVERLAP: int = int(os.getenv("RAG_CHUNK_OVERLAP", "100"))
    RAG_TOP_K: int = int(os.getenv("RAG_TOP_K", "5"))

    # ── Server ────────────────────────────────────────────────────────────
    HOST: str = os.getenv("HOST", "127.0.0.1")
    PORT: int = int(os.getenv("PORT", "8000"))
    DEBUG: bool = os.getenv("DEBUG", "false").lower() == "true"

    # ── Database ──────────────────────────────────────────────────────────
    DATABASE_PATH: str = os.getenv(
        "DATABASE_PATH", str(_ROOT / "backend" / "codepilot.db"),
    )

    # ── Workspace ─────────────────────────────────────────────────────────
    DEFAULT_WORKSPACE: str = os.getenv("DEFAULT_WORKSPACE", str(_ROOT))

    # ── Security ──────────────────────────────────────────────────────────
    REQUIRE_APPROVAL_FOR_HIGH_RISK: bool = (
        os.getenv("REQUIRE_APPROVAL_FOR_HIGH_RISK", "true").lower() == "true"
    )
    REQUIRE_APPROVAL_FOR_MEDIUM_RISK: bool = (
        os.getenv("REQUIRE_APPROVAL_FOR_MEDIUM_RISK", "false").lower() == "true"
    )

    CORS_ORIGINS: list[str] = ["*"]

    # ── Status helpers ─────────────────────────────────────────────────────
    @property
    def api_key_configured(self) -> bool:
        if self.ACTIVE_PROVIDER == "gemini":
            return bool(self.GEMINI_API_KEY and self.GEMINI_API_KEY not in ("", "your-gemini-key-here"))
        return bool(self.GROQ_API_KEY and self.GROQ_API_KEY not in ("", "your-groq-key-here"))

    @property
    def active_model(self) -> str:
        return self.GEMINI_MODEL if self.ACTIVE_PROVIDER == "gemini" else self.GROQ_MODEL

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.DATABASE_PATH}"

    # ── Live reload helpers ────────────────────────────────────────────────
    def set_provider(self, provider: str):
        """Switch the active provider in memory."""
        if provider in ("groq", "gemini"):
            self.ACTIVE_PROVIDER = provider
            self.reset_llm_client()

    def reload_from_db(self, db):
        """Pull overrides from the settings table so UI changes take effect live."""
        try:
            from app.models.setting import Setting
            rows = {r.key: r.value for r in db.query(Setting).all()}

            if "active_provider" in rows:
                self.ACTIVE_PROVIDER = rows["active_provider"]

            # Groq fields
            if "groq_model" in rows:
                self.GROQ_MODEL = rows["groq_model"]
            if "groq_api_key" in rows and rows["groq_api_key"]:
                self.GROQ_API_KEY = rows["groq_api_key"]

            # Gemini fields
            if "gemini_model" in rows:
                self.GEMINI_MODEL = rows["gemini_model"]
            if "gemini_api_key" in rows and rows["gemini_api_key"]:
                self.GEMINI_API_KEY = rows["gemini_api_key"]

            # Legacy fields (only when provider-specific key is absent and model matches provider)
            if "model" in rows and rows["model"]:
                legacy_m = rows["model"]
                if self.ACTIVE_PROVIDER == "groq" and "groq_model" not in rows and not legacy_m.lower().startswith("gemini"):
                    self.GROQ_MODEL = legacy_m
                elif self.ACTIVE_PROVIDER == "gemini" and "gemini_model" not in rows and legacy_m.lower().startswith("gemini"):
                    self.GEMINI_MODEL = legacy_m

            if "max_iterations" in rows:
                self.MAX_AGENT_ITERATIONS = int(rows["max_iterations"])
            if "command_timeout" in rows:
                self.COMMAND_TIMEOUT = int(rows["command_timeout"])
            if "require_approval_high" in rows:
                self.REQUIRE_APPROVAL_FOR_HIGH_RISK = rows["require_approval_high"].lower() == "true"
            if "require_approval_medium" in rows:
                self.REQUIRE_APPROVAL_FOR_MEDIUM_RISK = rows["require_approval_medium"].lower() == "true"
            if "rag_top_k" in rows:
                try:
                    self.RAG_TOP_K = int(rows["rag_top_k"])
                except ValueError:
                    pass
        except Exception:
            pass

    def reset_llm_client(self):
        """Force the LLM client to reconnect with updated credentials."""
        try:
            from app.agent.llm_client import llm_client
            llm_client.reset()
        except Exception:
            pass


settings = Settings()
