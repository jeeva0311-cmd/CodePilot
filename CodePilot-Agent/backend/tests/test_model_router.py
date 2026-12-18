"""
Tests for task-specific model routing and intelligent bidirectional provider fallback.
"""
from unittest.mock import patch


def test_task_specific_model_routing_candidates(monkeypatch):
    from app.agent.model_router import ModelRouter
    from app.config import settings

    router = ModelRouter()
    monkeypatch.setattr(settings, "ACTIVE_PROVIDER", "groq")
    monkeypatch.setattr(settings, "GROQ_API_KEY", "gsk-test-123")
    monkeypatch.setattr(settings, "GROQ_MODEL", "openai/gpt-oss-20b")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "gem-test-123")
    monkeypatch.setattr(settings, "GEMINI_MODEL", "gemini-3.5-flash-lite")

    # Planning routes to heavier reasoning model first, then baseline, then Gemini fallback
    plan_cands = router.resolve_candidates(task_type="planning")
    assert plan_cands[0] == ("groq", "openai/gpt-oss-120b")
    assert ("groq", "openai/gpt-oss-20b") in plan_cands
    assert any(p == "gemini" for p, _ in plan_cands)

    # Intent routes directly to fast baseline model
    intent_cands = router.resolve_candidates(task_type="intent")
    assert intent_cands[0] == ("groq", "openai/gpt-oss-20b")

    # When Gemini is active, planning uses gemini-3.8-flash first, coding uses gemini-3.5-flash
    monkeypatch.setattr(settings, "ACTIVE_PROVIDER", "gemini")
    assert router.resolve_candidates(task_type="planning")[0] == ("gemini", "gemini-3.8-flash")
    assert router.resolve_candidates(task_type="coding")[0] == ("gemini", "gemini-3.5-flash")
    assert router.resolve_candidates(task_type="intent")[0] == ("gemini", "gemini-3.5-flash-lite")


def test_bidirectional_provider_fallback_on_failure(monkeypatch):
    from app.agent.llm_client import llm_client
    from app.agent.model_router import model_router
    from app.config import settings

    model_router.reset()
    monkeypatch.setattr(settings, "ACTIVE_PROVIDER", "groq")
    monkeypatch.setattr(settings, "GROQ_API_KEY", "gsk-test-123")
    monkeypatch.setattr(settings, "GROQ_MODEL", "openai/gpt-oss-20b")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "gem-test-123")
    monkeypatch.setattr(settings, "GEMINI_MODEL", "gemini-3.5-flash-lite")

    # Groq fails -> falls back to Gemini seamlessly
    with patch.object(llm_client._groq, "chat", side_effect=ValueError("Groq rate limit")), \
         patch.object(llm_client._gemini, "chat", return_value={"content": "OK from Gemini", "tool_calls": [], "finish_reason": "stop", "usage": {}, "provider": "gemini"}) as mock_gem:
        res = llm_client.chat([{"role": "user", "content": "hi"}], task_type="chat", bypass_semaphore=True)
        assert res["provider"] == "gemini"
        assert res["content"] == "OK from Gemini"
        mock_gem.assert_called()

    # Gemini active & fails -> falls back to Groq seamlessly
    model_router.reset()
    monkeypatch.setattr(settings, "ACTIVE_PROVIDER", "gemini")
    with patch.object(llm_client._gemini, "chat", side_effect=ConnectionError("Gemini down")), \
         patch.object(llm_client._groq, "chat", return_value={"content": "OK from Groq", "tool_calls": [], "finish_reason": "stop", "usage": {}, "provider": "groq"}) as mock_groq:
        res = llm_client.chat([{"role": "user", "content": "hi"}], task_type="coding", bypass_semaphore=True)
        assert res["provider"] == "groq"
        assert res["content"] == "OK from Groq"
        mock_groq.assert_called()


def test_unhealthy_provider_cooldown_prioritizes_healthy_provider(monkeypatch):
    from app.agent.model_router import ModelRouter
    from app.config import settings

    router = ModelRouter()
    monkeypatch.setattr(settings, "ACTIVE_PROVIDER", "groq")
    monkeypatch.setattr(settings, "GROQ_API_KEY", "gsk-test-123")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "gem-test-123")

    router.mark_unhealthy("groq", "429 rate limited", cooldown_secs=30.0)
    cands = router.resolve_candidates(task_type="coding")
    assert cands[0][0] == "gemini"


def test_langchain_chat_model_instantiation(monkeypatch):
    from app.agent.model_router import ModelRouter
    from app.config import settings

    router = ModelRouter()
    monkeypatch.setattr(settings, "ACTIVE_PROVIDER", "groq")
    monkeypatch.setattr(settings, "GROQ_API_KEY", "gsk-test-123")
    m = router.get_langchain_chat_model(task_type="coding")
    assert m.__class__.__name__ == "ChatGroq"
