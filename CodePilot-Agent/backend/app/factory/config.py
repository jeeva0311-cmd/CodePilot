"""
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
FORGEFLOW_ROOT = Path(r"c:\Users\JEEVA PRAKASINI G\Documents\Aiver projects\Project1\Project2")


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
        return f"sqlite:///{self.DATABASE_PATH.replace(chr(92), '/')}"


settings = FactorySettings()
