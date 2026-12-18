"""
Tests for dynamic replanning when tools fail or tests return errors.
"""
import json
from unittest.mock import MagicMock, patch


def test_planner_replan_llm_and_fallback(tmp_path):
    from app.agent.planner import TaskPlanner

    mock_llm = MagicMock()
    planner = TaskPlanner(mock_llm, str(tmp_path))
    planner.steps = [
        {"description": "Inspect code", "status": "completed"},
        {"description": "Run tests", "status": "in_progress"},
        {"description": "Finish task", "status": "pending"},
    ]

    mock_llm.chat.return_value = {
        "content": json.dumps([
            {"description": "Fix ZeroDivisionError in calc.py", "status": "pending"},
            {"description": "Re-run pytest", "status": "pending"},
            {"description": "Report results with finish_task", "status": "pending"},
        ])
    }
    revised = planner.replan("Fix calculator", failed_tool="run_tests", failure_output="ZeroDivisionError")
    assert revised[0]["status"] == "completed"
    assert revised[1]["status"] == "failed"
    assert revised[2]["status"] == "in_progress"
    assert "ZeroDivisionError" in revised[2]["description"]

    # Fallback when LLM errors
    mock_llm.chat.side_effect = RuntimeError("LLM down")
    revised_fb = planner.replan("Fix calculator", failed_tool="edit_file", failure_output="old_string not found")
    assert any(s["status"] == "in_progress" for s in revised_fb)
    assert any("Diagnose and fix" in s["description"] for s in revised_fb)


def test_langgraph_triggers_dynamic_replan_on_test_failure(tmp_path):
    from app.database import SessionLocal, init_db
    from app.models import AgentTask
    from app.agent.loop import AgentLoop
    from app.agent.checkpointer import SqliteCheckpointSaver
    from app.agent.workflow import build_agent_workflow

    init_db()
    (tmp_path / "calc.py").write_text("def div(a, b):\n    return a * b  # bug\n")
    (tmp_path / "test_calc.py").write_text("from calc import div\ndef test_div():\n    assert div(6, 2) == 3\n")

    cp = SqliteCheckpointSaver(tmp_path / "replan_cp.db")
    db = SessionLocal()
    try:
        task = AgentTask(prompt="Fix calc.py and run tests", workspace_path=str(tmp_path))
        db.add(task)
        db.commit()
        db.refresh(task)

        loop = AgentLoop(task=task, db=db)
        llm_seq = iter([
            # 1) Initial plan
            {"content": json.dumps([{"description": "Run tests", "status": "pending"}, {"description": "Finish", "status": "pending"}]), "tool_calls": [], "finish_reason": "stop", "usage": {}},
            # 2) Agent calls run_tests -> FAILS!
            {"content": None, "tool_calls": [{"id": "tc1", "name": "run_tests", "arguments": {}}], "finish_reason": "tool_calls", "usage": {}},
            # 3) Dynamic replan LLM call
            {"content": json.dumps([{"description": "Fix div in calc.py", "status": "pending"}, {"description": "Re-run pytest", "status": "pending"}]), "tool_calls": [], "finish_reason": "stop", "usage": {}},
            # 4) Agent fixes calc.py
            {"content": None, "tool_calls": [{"id": "tc2", "name": "edit_file", "arguments": {"path": "calc.py", "old_string": "return a * b  # bug", "new_string": "return a / b"}}], "finish_reason": "tool_calls", "usage": {}},
            # 5) Agent re-runs tests -> PASSES!
            {"content": None, "tool_calls": [{"id": "tc3", "name": "run_tests", "arguments": {}}], "finish_reason": "tool_calls", "usage": {}},
            # 6) Agent finishes
            {"content": None, "tool_calls": [{"id": "tc4", "name": "finish_task", "arguments": {"summary": "Fixed div and verified tests pass", "task_status": "completed"}}], "finish_reason": "tool_calls", "usage": {}},
        ])

        with patch("app.agent.llm_client.llm_client.chat", side_effect=lambda *a, **kw: next(llm_seq)):
            graph = build_agent_workflow(checkpointer=cp)
            out = graph.invoke(
                {
                    "task_id": task.id,
                    "conversation_id": "",
                    "workspace": str(tmp_path),
                    "prompt": task.prompt,
                    "iteration": 0,
                    "max_iterations": 8,
                    "replan_count": 0,
                    "max_replans": 3,
                    "finished": False,
                    "cancelled": False,
                    "finish_status": "completed",
                    "had_failure": False,
                    "errors_encountered": [],
                },
                config={"configurable": {"thread_id": task.id, "runner": loop}, "recursion_limit": 50},
            )

        assert out["replan_count"] == 1
        assert out["finished"] is True
        assert out["finish_status"] == "completed"
        assert "1 passed, 0 failed" in out["tests_run"][-1]
    finally:
        cp.close()
        db.close()
