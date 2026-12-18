"""
Tests for context compaction, tool-call pairing preservation, pinned repo context,
AgentContext sanitization, and conversation compaction persistence.
"""
import json
from unittest.mock import MagicMock, patch


def test_messages_total_chars_counts_tool_calls():
    from app.agent.compactor import messages_total_chars
    msgs = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "tc1",
                    "type": "function",
                    "function": {"name": "write_file", "arguments": json.dumps({"path": "a.py", "content": "x" * 1000})},
                }
            ],
        }
    ]
    assert messages_total_chars(msgs) > 1000


def test_compact_preserves_repo_context_and_tool_pairing():
    from app.agent.compactor import compact_messages, inject_repo_context

    msgs = inject_repo_context([], "Repo: hello.py, util.py")
    # Add 8 early user/assistant turns (16 msgs)
    for i in range(6):
        msgs.append({"role": "user", "content": f"User turn {i}: " + ("a" * 2000)})
        msgs.append({"role": "assistant", "content": f"Assistant turn {i}: " + ("b" * 2000)})

    # Put a tool_calls + tool response pair right across the RECENCY_WINDOW boundary
    msgs.append({
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "tc_boundary", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"hello.py"}'}}],
    })
    for j in range(4):
        msgs.append({"role": "tool", "tool_call_id": f"tc_boundary_{j}", "name": "read_file", "content": "file content " * 50})
    msgs.append({"role": "assistant", "content": "Done reading files."})
    msgs.append({"role": "user", "content": "Now update it."})

    captured_history = {}

    def fake_llm(sum_msgs):
        captured_history["prompt"] = sum_msgs[1]["content"]
        return "User worked on hello.py and read files."

    cr = compact_messages(msgs, fake_llm)
    assert cr.summary_text == "User worked on hello.py and read files."
    assert cr.tokens_saved > 0

    # Pinned repo context must be preserved at index 0
    assert "[REPOSITORY CONTEXT]" in cr.compacted[0]["content"]
    # Summary message at index 1
    assert "[CONTEXT SUMMARY" in cr.compacted[1]["content"]

    # Recent verbatim messages MUST NOT start with an orphaned role == 'tool'
    recent = cr.compacted[2:]
    assert recent[0]["role"] != "tool"
    # Every tool message in recent must have an assistant(tool_calls) before it
    seen_assistant_tc = False
    for m in recent:
        if m["role"] == "assistant" and m.get("tool_calls"):
            seen_assistant_tc = True
        if m["role"] == "tool":
            assert seen_assistant_tc, "Orphaned tool message found in compacted recent window"


def test_compact_force_works_with_fewer_than_recency_window_messages():
    from app.agent.compactor import compact_messages

    msgs = [
        {"role": "user", "content": "First message " * 40},
        {"role": "assistant", "content": "First reply " * 40},
        {"role": "user", "content": "Second message " * 40},
        {"role": "assistant", "content": "Second reply " * 40},
    ]

    cr = compact_messages(msgs, lambda _: "Summary of first messages.", force=True)
    assert cr.summary_text == "Summary of first messages."
    assert cr.retained_verbatim == 2
    assert any("[CONTEXT SUMMARY" in (m.get("content") or "") for m in cr.compacted)


def test_compact_oversized_few_messages_without_force():
    from app.agent.compactor import compact_messages, COMPACT_THRESHOLD_CHARS

    huge = "z" * (COMPACT_THRESHOLD_CHARS // 2 + 1000)
    msgs = [
        {"role": "user", "content": huge},
        {"role": "assistant", "content": huge},
        {"role": "user", "content": "Continue"},
        {"role": "assistant", "content": "Continuing"},
    ]
    cr = compact_messages(msgs, lambda _: "Summary of huge initial exchange.", force=False)
    assert cr.summary_text == "Summary of huge initial exchange."
    assert cr.tokens_saved > 0
    assert len(cr.compacted) == 3  # summary + last 2


def test_agent_context_sanitizes_internal_keys_and_preserves_pinned():
    from app.agent.context import AgentContext
    from app.agent.compactor import inject_repo_context

    ctx = AgentContext("System prompt", max_messages=5)
    ctx.messages = inject_repo_context([], "Repo summary")
    ctx.messages.append({"role": "system", "content": "[CONTEXT SUMMARY — earlier]\nSummary", "_compacted": True})
    for i in range(6):
        ctx.add_user(f"User {i}")
        ctx.add_assistant(f"Assistant {i}")

    api_msgs = ctx.get_messages()
    # No private keys leaked
    for m in api_msgs:
        assert not any(k.startswith("_") for k in m.keys()), f"Private key leaked: {m.keys()}"
    # Pinned repo context & summary survived trimming
    contents = "\n".join(m.get("content") or "" for m in api_msgs)
    assert "[REPOSITORY CONTEXT]" in contents
    assert "[CONTEXT SUMMARY" in contents


def test_compact_endpoint_and_history_reload(auth_client):
    r = auth_client.post("/api/conversations", json={"title": "Compact Test"})
    assert r.status_code == 201
    cid = r.json()["id"]

    for i in range(4):
        auth_client.post(f"/api/conversations/{cid}/messages", json={
            "role": "user" if i % 2 == 0 else "assistant",
            "content": f"Turn {i}: working on feature X with details " + ("data " * 30),
        })

    with patch("app.agent.llm_client.llm_client.chat", return_value={"content": "User built feature X."}):
        res = auth_client.post("/api/agent/compact", json={"conversation_id": cid, "force": True})

    assert res.status_code == 200
    data = res.json()
    assert data["compacted"] is True
    assert "feature X" in data["summary"]

    # Verify AgentLoop loads starting from the persisted compaction summary
    from app.database import SessionLocal
    from app.models import AgentTask
    from app.agent.loop import AgentLoop

    db = SessionLocal()
    try:
        task = AgentTask(conversation_id=cid, prompt="What did we work on?", workspace_path=".")
        db.add(task)
        db.commit()
        db.refresh(task)

        loop = AgentLoop(task=task, db=db)
        hist = loop._load_conversation_history("What did we work on?")
        assert len(hist) == 3  # 1 summary + 2 retained verbatim turns (Turn 2 & Turn 3)
        assert hist[0]["role"] == "system"
        assert "feature X" in hist[0]["content"]
        assert "Turn 2:" in hist[1]["content"]
        assert "Turn 3:" in hist[2]["content"]
    finally:
        db.close()
