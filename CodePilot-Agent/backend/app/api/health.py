"""Health check and API status endpoints."""
from fastapi import APIRouter
from app.config import settings

router = APIRouter()


@router.get("/health")
async def health():
    return {
        "status": "ok",
        "version": "1.1.0",
        "active_provider": settings.ACTIVE_PROVIDER,
        "model": settings.active_model,
        "api_key_configured": settings.api_key_configured,
        "groq_configured": bool(settings.GROQ_API_KEY and settings.GROQ_API_KEY != "your-groq-key-here"),
        "gemini_configured": bool(settings.GEMINI_API_KEY and settings.GEMINI_API_KEY != "your-gemini-key-here"),
    }


@router.get("/health/llm")
async def test_llm_connection():
    """Test the active provider's connection."""
    if not settings.api_key_configured:
        prov = settings.ACTIVE_PROVIDER
        return {
            "status": "not_configured",
            "message": f"{prov.upper()}_API_KEY is not set. Add it in Settings.",
            "provider": prov,
        }
    try:
        from app.agent.llm_client import llm_client
        ok = await llm_client.test_connection()
        if ok:
            return {
                "status": "connected",
                "model": settings.active_model,
                "provider": settings.ACTIVE_PROVIDER,
            }
        return {"status": "error", "message": "LLM returned unexpected response.", "provider": settings.ACTIVE_PROVIDER}
    except (ValueError, ConnectionError) as exc:
        return {"status": "error", "message": str(exc), "provider": settings.ACTIVE_PROVIDER}
    except Exception as exc:
        return {"status": "error", "message": f"Unexpected: {exc}", "provider": settings.ACTIVE_PROVIDER}
