"""
Tests for intelligent intent routing (chat vs task vs factory).
"""
from unittest.mock import patch


def test_intent_router_general_chat(tmp_path):
    from app.agent.intent_router import IntentRouter, clear_intent_cache
    clear_intent_cache()
    router = IntentRouter()

    for q in [
        "Hi there!",
        "Explain how binary search works.",
        "Write an email to my manager asking for PTO.",
        "What is the difference between TCP and UDP?",
    ]:
        dec = router.classify(q, workspace=str(tmp_path), use_llm=False)
        assert dec.mode == "chat", f"Expected chat for {q!r}, got {dec}"


def test_intent_router_workspace_task(tmp_path):
    from app.agent.intent_router import IntentRouter, clear_intent_cache
    clear_intent_cache()
    (tmp_path / "calculator.py").write_text("def add(a, b): return a + b\n")
    router = IntentRouter()

    for q in [
        "Fix the bug in calculator.py and run pytest",
        "Inspect this project and list all files",
        "Run the tests in tests/",
        "Delete temp.py from workspace",
    ]:
        dec = router.classify(q, workspace=str(tmp_path), use_llm=False)
        assert dec.mode == "task", f"Expected task for {q!r}, got {dec}"


def test_intent_router_factory_software_building(tmp_path):
    from app.agent.intent_router import IntentRouter, clear_intent_cache
    clear_intent_cache()
    router = IntentRouter()

    for q in [
        "Build me a complete Python CLI task manager application with tests and README",
        "Create a full-stack todo web app with FastAPI and React",
        "Develop a REST API service for inventory management from scratch",
    ]:
        dec = router.classify(q, workspace=str(tmp_path), use_llm=False)
        assert dec.mode == "factory", f"Expected factory for {q!r}, got {dec}"


def test_intent_router_llm_structured_and_existing_file_guardrail(tmp_path):
    from app.agent.intent_router import IntentRouter, clear_intent_cache
    clear_intent_cache()
    (tmp_path / "app.py").write_text("print('hi')\n")
    router = IntentRouter()

    # Ambiguous prompt where LLM returns structured JSON for factory
    with patch(
        "app.agent.llm_client.llm_client.chat",
        return_value={"content": '{"mode": "FACTORY", "confidence": 0.91, "reason": "New app"}'},
    ):
        dec = router.classify("I need an expense tracker with reports and export", workspace=str(tmp_path), use_llm=True)
        assert dec.mode == "factory"
        assert dec.source == "llm"

    clear_intent_cache()
    # Even if LLM says FACTORY, referencing an existing file in workspace keeps it as TASK
    with patch(
        "app.agent.llm_client.llm_client.chat",
        return_value={"content": '{"mode": "FACTORY", "confidence": 0.85, "reason": "App"}'},
    ):
        dec = router.classify("Please update app.py to add an expense summary command", workspace=str(tmp_path), use_llm=True)
        assert dec.mode == "task"
