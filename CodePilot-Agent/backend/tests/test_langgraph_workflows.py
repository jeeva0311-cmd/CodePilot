"""
Tests for real LangGraph workflows (CodePilot + Factory), typed state,
conditional routing, and persistent SQLite checkpointing.
"""
import json
from unittest.mock import patch


def test_sqlite_checkpointer_persistence_across_reopen(tmp_path):
    from langgraph.graph import START, END, StateGraph
    from typing import TypedDict
    from app.agent.checkpointer import SqliteCheckpointSaver

    class CounterState(TypedDict):
        count: int

    db_file = tmp_path / "cp_test.db"
    cp1 = SqliteCheckpointSaver(db_file)
    g1 = StateGraph(CounterState)
    g1.add_node("inc", lambda s: {"count": s["count"] + 1})
    g1.add_edge(START, "inc")
    g1.add_edge("inc", END)
    app1 = g1.compile(checkpointer=cp1)

    cfg = {"configurable": {"thread_id": "thread-persist-1"}}
    res = app1.invoke({"count": 5}, cfg)
    assert res["count"] == 6
    cp1.close()

    # Re-open from disk with a new SqliteCheckpointSaver instance
    cp2 = SqliteCheckpointSaver(db_file)
    g2 = StateGraph(CounterState)
    g2.add_node("inc", lambda s: {"count": s["count"] + 1})
    g2.add_edge(START, "inc")
    g2.add_edge("inc", END)
    app2 = g2.compile(checkpointer=cp2)

    state = app2.get_state(cfg)
    assert state.values["count"] == 6
    cp2.close()


def test_codepilot_langgraph_chat_and_task_execution(tmp_path):
    from app.database import SessionLocal, init_db
    from app.models import AgentTask
    from app.agent.loop import AgentLoop
    from app.agent.checkpointer import SqliteCheckpointSaver
    from app.agent.workflow import build_agent_workflow

    init_db()
    cp = SqliteCheckpointSaver(tmp_path / "agent_cp.db")
    db = SessionLocal()
    try:
        # 1) Chat intent flow
        t_chat = AgentTask(prompt="Explain what Python is", workspace_path=str(tmp_path))
        db.add(t_chat)
        db.commit()
        db.refresh(t_chat)

        loop_chat = AgentLoop(task=t_chat, db=db)
        with patch("app.agent.llm_client.llm_client.chat", return_value={"content": "Python is a high-level language.", "tool_calls": [], "finish_reason": "stop", "usage": {"prompt_tokens": 5, "completion_tokens": 6}}):
            graph = build_agent_workflow(checkpointer=cp)
            out = graph.invoke(
                {
                    "task_id": t_chat.id,
                    "conversation_id": "",
                    "workspace": str(tmp_path),
                    "prompt": t_chat.prompt,
                    "iteration": 0,
                    "max_iterations": 5,
                    "replan_count": 0,
                    "max_replans": 2,
                    "finished": False,
                    "cancelled": False,
                    "finish_status": "completed",
                    "had_failure": False,
                    "errors_encountered": [],
                },
                config={"configurable": {"thread_id": t_chat.id, "runner": loop_chat}},
            )
        assert out["mode"] == "chat"
        assert out["finished"] is True
        saved = graph.get_state({"configurable": {"thread_id": t_chat.id}})
        assert saved.values["mode"] == "chat"

        # 2) Task intent flow: intent -> plan -> write_file -> finish_task
        t_task = AgentTask(prompt="Create greet.py in this workspace", workspace_path=str(tmp_path))
        db.add(t_task)
        db.commit()
        db.refresh(t_task)

        loop_task = AgentLoop(task=t_task, db=db)
        llm_responses = iter([
            {"content": '{"mode": "TASK", "confidence": 0.95, "reason": "workspace file"}', "tool_calls": [], "finish_reason": "stop", "usage": {}},
            {"content": json.dumps([{"description": "Write greet.py", "status": "pending"}, {"description": "Finish", "status": "pending"}]), "tool_calls": [], "finish_reason": "stop", "usage": {}},
            {
                "content": None,
                "tool_calls": [{"id": "tc1", "name": "write_file", "arguments": {"path": "greet.py", "content": "def greet(): return 'hi'\n"}}],
                "finish_reason": "tool_calls",
                "usage": {"prompt_tokens": 20, "completion_tokens": 15},
            },
            {
                "content": None,
                "tool_calls": [{"id": "tc2", "name": "finish_task", "arguments": {"summary": "Created greet.py", "task_status": "completed"}}],
                "finish_reason": "tool_calls",
                "usage": {"prompt_tokens": 15, "completion_tokens": 10},
            },
        ])
        with patch("app.agent.llm_client.llm_client.chat", side_effect=lambda *a, **kw: next(llm_responses)):
            out2 = graph.invoke(
                {
                    "task_id": t_task.id,
                    "conversation_id": "",
                    "workspace": str(tmp_path),
                    "prompt": t_task.prompt,
                    "iteration": 0,
                    "max_iterations": 6,
                    "replan_count": 0,
                    "max_replans": 2,
                    "finished": False,
                    "cancelled": False,
                    "finish_status": "completed",
                    "had_failure": False,
                    "errors_encountered": [],
                },
                config={"configurable": {"thread_id": t_task.id, "runner": loop_task}},
            )
        assert out2["mode"] == "task"
        assert out2["finished"] is True
        assert "greet.py" in out2["files_created"]
        assert (tmp_path / "greet.py").exists()
        assert graph.get_state({"configurable": {"thread_id": t_task.id}}).values["finish_status"] == "completed"
    finally:
        cp.close()
        db.close()


def test_factory_langgraph_conditional_routing_and_checkpointing(tmp_path):
    from app.factory.db import SessionLocal as FactorySession, init_factory_db
    from app.factory.models import User, Project, Workflow, Requirement, ArchitectureDecision, AgentTask, BugReport, TestCase, Documentation
    from app.factory.graph import build_forgeflow_graph
    from app.agent.checkpointer import SqliteCheckpointSaver

    init_factory_db()
    cp = SqliteCheckpointSaver(tmp_path / "factory_cp.db")
    fdb = FactorySession()
    try:
        u = fdb.query(User).filter(User.email == "lgfactory@test.dev").first()
        if not u:
            u = User(email="lgfactory@test.dev", username="lgfactory", hashed_password="x")
            fdb.add(u)
            fdb.commit()
            fdb.refresh(u)

        proj = Project(name="LG Test App", description="Test app", user_id=u.id, status="running", workspace_path=str(tmp_path))
        fdb.add(proj)
        fdb.commit()
        fdb.refresh(proj)
        wf = Workflow(project_id=proj.id, current_stage="requirements", status="running")
        fdb.add(wf)
        fdb.commit()

        # Patch all 8 factory agents to exercise the real LangGraph conditional debug loop
        def fake_req(self, p):
            fdb.add(Requirement(project_id=p.id, code="FR-1", title="Req", description="d", kind="functional", priority="high"))
            fdb.commit()
            return {"success": True, "summary": "ok"}

        def fake_arch(self, p):
            fdb.add(ArchitectureDecision(project_id=p.id, style="modular", tech_stack=[], rationale="r", project_structure=[]))
            fdb.commit()
            return {"success": True, "summary": "ok"}

        def fake_plan(self, p):
            fdb.add(AgentTask(project_id=p.id, title="Code", description="code", agent_name="coder"))
            fdb.commit()
            return {"success": True, "summary": "ok"}

        def fake_code(self, p, t):
            return {"success": True, "summary": "ok", "files_written": ["app.py"]}

        def fake_qa(self, p):
            fdb.add(TestCase(project_id=p.id, name="test_a", description="a", status="failed"))
            fdb.add(BugReport(project_id=p.id, title="Bug A", severity="high", description="fail", test_name="test_a", error_output="err", status="open"))
            fdb.commit()
            return {"success": True, "summary": "1 failed", "passed": 0, "failed": 1}

        def fake_debug(self, p, bug):
            bug.status = "fixed"
            tc = fdb.query(TestCase).filter(TestCase.project_id == p.id, TestCase.name == "test_a").first()
            if tc:
                tc.status = "passed"
            fdb.commit()
            return {"success": True, "summary": "fixed", "resolved": True}

        def fake_sec(self, p):
            return {"success": True, "summary": "clean", "findings": []}

        def fake_docs(self, p):
            fdb.add(Documentation(project_id=p.id, doc_type="readme", title="README", content="# App"))
            fdb.commit()
            return {"success": True, "summary": "ok"}

        with patch("app.factory.agents.product_analyst.ProductAnalystAgent.execute", fake_req), \
             patch("app.factory.agents.architect.ArchitectureAgent.execute", fake_arch), \
             patch("app.factory.agents.planner.PlanningAgent.execute", fake_plan), \
             patch("app.factory.agents.coder.CodingAgent.execute", fake_code), \
             patch("app.factory.agents.qa.QA_Agent.execute", fake_qa), \
             patch("app.factory.agents.debugger.DebuggingAgent.execute", fake_debug), \
             patch("app.factory.agents.security.SecurityAgent.execute", fake_sec), \
             patch("app.factory.agents.docs.DocumentationAgent.execute", fake_docs):
            graph = build_forgeflow_graph(checkpointer=cp)
            out = graph.invoke(
                {
                    "project_id": proj.id,
                    "current_stage": "requirements",
                    "completed_stages": [],
                    "debug_attempts": 0,
                    "max_debug_retries": 2,
                    "status": "running",
                },
                config={"configurable": {"thread_id": proj.id, "db": fdb}},
            )

        assert out["status"] == "completed"
        assert "debugging" in out["completed_stages"]
        assert "scoring" in out["completed_stages"]
        assert out["quality_score"] > 0
        cp_state = graph.get_state({"configurable": {"thread_id": proj.id}})
        assert cp_state.values["status"] == "completed"

        # Cleanup created test project
        fdb.delete(proj)
        fdb.commit()
    finally:
        cp.close()
        fdb.close()
