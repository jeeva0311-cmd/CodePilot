"""
Tests for Factory flexible SDLC pipeline execution:
  - Strict stage readiness verification (never skips just because files exist)
  - Auto-skipping verified stages in LangGraph while preserving prior outputs
  - Sequential all-agent execution mode
  - Custom agent selection & explicit stage skipping (including standalone coding)
  - Stop-at-stage / mid-run stop + LangGraph SQLite checkpoint resume
  - Automatic failure routing to PlanningAgent.replan() and recovery
  - Readiness, start-with-options, stop, resume, and timeline API endpoints
"""
import time
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _factory_env(tmp_path, monkeypatch):
    from app.factory.config import settings as fsettings
    from app.factory.db import init_factory_db

    gen_root = tmp_path / "factory_gen"
    gen_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(fsettings, "GENERATED_ROOT", str(gen_root))
    init_factory_db()
    yield


def _new_project(fdb, tmp_path, mode="new", desc="Build a CLI calculator"):
    from app.factory.models import Project, User, Workflow

    u = fdb.query(User).filter(User.email == "flex@test.dev").first()
    if not u:
        u = User(email="flex@test.dev", username="flexuser", hashed_password="x")
        fdb.add(u)
        fdb.commit()
        fdb.refresh(u)

    proj = Project(
        name="Flex Test Project",
        description=desc,
        user_id=u.id,
        status="idle",
        project_mode=mode,
        workspace_path=str(tmp_path / "ws"),
    )
    fdb.add(proj)
    fdb.commit()
    fdb.refresh(proj)
    (tmp_path / "ws").mkdir(parents=True, exist_ok=True)
    wf = Workflow(project_id=proj.id, current_stage="requirements", status="idle")
    fdb.add(wf)
    fdb.commit()
    return proj, wf


def test_stage_verifier_strictness_never_skips_incomplete_files(tmp_path):
    from app.factory.db import SessionLocal as FactorySession
    from app.factory.models import GeneratedFile
    from app.factory.services.stage_verifier import verify_stage_readiness, verify_all_stages

    fdb = FactorySession()
    try:
        proj, _ = _new_project(fdb, tmp_path, mode="new")
        # Mere file existence with syntax error / stub / unexecuted test / short README must NOT pass
        fdb.add_all([
            GeneratedFile(project_id=proj.id, path="app.py", content="def broken(:\n    pass\n", created_by="coder"),
            GeneratedFile(project_id=proj.id, path="todo.py", content="def run():\n    raise NotImplementedError\n", created_by="coder"),
            GeneratedFile(project_id=proj.id, path="tests/test_app.py", content="def test_x():\n    assert True\n", created_by="qa"),
            GeneratedFile(project_id=proj.id, path="README.md", content="# Short", created_by="docs"),
        ])
        fdb.commit()

        assert verify_stage_readiness(fdb, proj, "requirements")["valid"] is False
        assert verify_stage_readiness(fdb, proj, "architecture")["valid"] is False
        assert verify_stage_readiness(fdb, proj, "planning")["valid"] is False
        coding_chk = verify_stage_readiness(fdb, proj, "coding")
        assert coding_chk["valid"] is False
        assert "syntax" in coding_chk["reason"].lower() or "placeholder" in coding_chk["reason"].lower()

        testing_chk = verify_stage_readiness(fdb, proj, "testing", run_pytest_probe=False)
        assert testing_chk["valid"] is False

        docs_chk = verify_stage_readiness(fdb, proj, "documentation")
        assert docs_chk["valid"] is False

        report = verify_all_stages(fdb, proj, execution_mode="auto")
        assert "coding" in report["to_execute"]
        assert "testing" in report["to_execute"]
        assert "documentation" in report["to_execute"]
    finally:
        fdb.close()


def test_langgraph_auto_skip_preserves_verified_outputs(tmp_path):
    from app.agent.checkpointer import SqliteCheckpointSaver
    from app.factory.db import SessionLocal as FactorySession
    from app.factory.graph import build_forgeflow_graph
    from app.factory.models import (
        AgentExecution,
        AgentTask,
        ArchitectureDecision,
        BugReport,
        Documentation,
        GeneratedFile,
        Requirement,
        TestCase,
    )

    fdb = FactorySession()
    cp = SqliteCheckpointSaver(tmp_path / "cp_auto.db")
    try:
        proj, _ = _new_project(fdb, tmp_path, mode="new")
        # Pre-seed valid, complete requirements, architecture & pending plan tasks
        req = Requirement(
            project_id=proj.id,
            code="FR-001",
            title="Keep Existing Req",
            description="Do not overwrite",
            kind="functional",
            priority="high",
            acceptance_criteria=["add works"],
        )
        arch = ArchitectureDecision(
            project_id=proj.id,
            style="modular_cli",
            tech_stack=[{"name": "Python", "purpose": "runtime"}],
            components=[{"name": "calc", "responsibility": "math"}],
            project_structure=["calc.py", "tests/test_calc.py"],
            rationale="Simple CLI",
        )
        task = AgentTask(
            project_id=proj.id,
            title="Implement calc",
            description="Write calc.py",
            agent_name="coder",
            status="pending",
        )
        fdb.add_all([req, arch, task])
        fdb.commit()

        calls = []

        def fail_if_called(name):
            def _fn(self, *args, **kwargs):
                calls.append(name)
                raise AssertionError(f"{name} should have been skipped in auto mode!")
            return _fn

        def ok_coder(self, p, t):
            calls.append("coder")
            fdb.add(GeneratedFile(project_id=p.id, path="calc.py", content="def add(a, b):\n    return a + b\n", created_by="coder"))
            fdb.commit()
            return {"success": True, "summary": "wrote calc.py", "files_written": ["calc.py"]}

        def ok_qa(self, p):
            calls.append("qa")
            fdb.add(TestCase(project_id=p.id, name="test_add", description="add", status="passed"))
            fdb.commit()
            return {"success": True, "summary": "1/1 passed", "passed": 1, "failed": 0}

        def ok_sec(self, p):
            calls.append("security")
            return {"success": True, "summary": "clean", "findings": []}

        def ok_docs(self, p):
            calls.append("docs")
            fdb.add(Documentation(project_id=p.id, doc_type="readme", title="README", content="# Calc\n\n## Usage\nRun python calc.py\n" + "x" * 160))
            fdb.commit()
            return {"success": True, "summary": "wrote README"}

        with patch("app.factory.agents.product_analyst.ProductAnalystAgent.execute", fail_if_called("product_analyst")), \
             patch("app.factory.agents.architect.ArchitectureAgent.execute", fail_if_called("architect")), \
             patch("app.factory.agents.planner.PlanningAgent.execute", fail_if_called("planner")), \
             patch("app.factory.agents.coder.CodingAgent.execute", ok_coder), \
             patch("app.factory.agents.qa.QA_Agent.execute", ok_qa), \
             patch("app.factory.agents.security.SecurityAgent.execute", ok_sec), \
             patch("app.factory.agents.docs.DocumentationAgent.execute", ok_docs):
            graph = build_forgeflow_graph(checkpointer=cp)
            out = graph.invoke(
                {
                    "project_id": proj.id,
                    "project_mode": "new",
                    "execution_mode": "auto",
                    "selected_stages": [],
                    "skip_stages": [],
                    "completed_stages": [],
                    "status": "running",
                },
                config={"configurable": {"thread_id": proj.id, "db": fdb}},
            )

        assert out["status"] == "completed"
        assert calls == ["coder", "qa", "security", "docs"]
        assert "requirements" in out["skipped_stages"]
        assert "architecture" in out["skipped_stages"]
        assert "planning" in out["skipped_stages"]

        # Original requirements & architecture untouched
        reqs = fdb.query(Requirement).filter(Requirement.project_id == proj.id).all()
        assert len(reqs) == 1 and reqs[0].title == "Keep Existing Req"

        # Timeline shows skipped execution decisions clearly
        skip_logs = fdb.query(AgentExecution).filter(
            AgentExecution.project_id == proj.id,
            AgentExecution.status == "skipped",
        ).all()
        skipped_names = {s.stage for s in skip_logs}
        assert {"requirements", "architecture", "planning"}.issubset(skipped_names)
        # Fair quality score despite skipped upstream stages
        assert out["quality_score"] >= 70.0
    finally:
        cp.close()
        fdb.close()


def test_langgraph_sequential_mode_runs_all_agents(tmp_path):
    from app.agent.checkpointer import SqliteCheckpointSaver
    from app.factory.db import SessionLocal as FactorySession
    from app.factory.graph import build_forgeflow_graph
    from app.factory.models import ArchitectureDecision, Documentation, Requirement, TestCase

    fdb = FactorySession()
    cp = SqliteCheckpointSaver(tmp_path / "cp_seq.db")
    try:
        proj, _ = _new_project(fdb, tmp_path, mode="new")
        # Even with valid req & arch present, sequential mode executes every agent
        fdb.add(Requirement(project_id=proj.id, code="FR-1", title="Existing", description="d", kind="functional", priority="high", acceptance_criteria=["ok"]))
        fdb.add(ArchitectureDecision(project_id=proj.id, style="modular", tech_stack=[], components=[{"name": "c"}], project_structure=["a.py"], rationale="r"))
        fdb.commit()

        calls = []

        def fake(name):
            def _fn(self, *args, **kwargs):
                calls.append(name)
                if name == "qa":
                    fdb.add(TestCase(project_id=proj.id, name="t1", description="d", status="passed"))
                    fdb.commit()
                    return {"success": True, "summary": "1/1", "passed": 1, "failed": 0}
                if name == "docs":
                    fdb.add(Documentation(project_id=proj.id, doc_type="readme", title="README", content="# App\n\n## Run\n" + "x" * 160))
                    fdb.commit()
                return {"success": True, "summary": "ok", "files_written": ["a.py"], "findings": []}
            return _fn

        with patch("app.factory.agents.product_analyst.ProductAnalystAgent.execute", fake("requirements")), \
             patch("app.factory.agents.architect.ArchitectureAgent.execute", fake("architecture")), \
             patch("app.factory.agents.planner.PlanningAgent.execute", fake("planning")), \
             patch("app.factory.agents.coder.CodingAgent.execute", fake("coding")), \
             patch("app.factory.agents.qa.QA_Agent.execute", fake("testing")), \
             patch("app.factory.agents.security.SecurityAgent.execute", fake("security")), \
             patch("app.factory.agents.docs.DocumentationAgent.execute", fake("documentation")):
            graph = build_forgeflow_graph(checkpointer=cp)
            out = graph.invoke(
                {
                    "project_id": proj.id,
                    "project_mode": "new",
                    "execution_mode": "sequential",
                    "completed_stages": [],
                    "status": "running",
                },
                config={"configurable": {"thread_id": proj.id, "db": fdb}},
            )

        assert out["status"] == "completed"
        assert calls == ["requirements", "architecture", "planning", "coding", "testing", "security", "documentation"]
        assert out["skipped_stages"] == []
    finally:
        cp.close()
        fdb.close()


def test_langgraph_custom_selected_agents_and_fallback_coding_task(tmp_path):
    from app.agent.checkpointer import SqliteCheckpointSaver
    from app.factory.db import SessionLocal as FactorySession
    from app.factory.graph import build_forgeflow_graph
    from app.factory.models import AgentTask, TestCase

    fdb = FactorySession()
    cp = SqliteCheckpointSaver(tmp_path / "cp_sel.db")
    try:
        proj, _ = _new_project(fdb, tmp_path, mode="new")
        calls = []

        def fake_code(self, p, t):
            calls.append(("coder", t.title))
            return {"success": True, "summary": "coded", "files_written": ["main.py"]}

        def fake_qa(self, p):
            calls.append(("qa", "run"))
            fdb.add(TestCase(project_id=p.id, name="t1", description="d", status="passed"))
            fdb.commit()
            return {"success": True, "summary": "ok", "passed": 1, "failed": 0}

        def fail_if_called(name):
            def _fn(self, *args, **kwargs):
                raise AssertionError(f"{name} must not run when only coding+testing selected")
            return _fn

        with patch("app.factory.agents.product_analyst.ProductAnalystAgent.execute", fail_if_called("req")), \
             patch("app.factory.agents.architect.ArchitectureAgent.execute", fail_if_called("arch")), \
             patch("app.factory.agents.planner.PlanningAgent.execute", fail_if_called("plan")), \
             patch("app.factory.agents.coder.CodingAgent.execute", fake_code), \
             patch("app.factory.agents.qa.QA_Agent.execute", fake_qa), \
             patch("app.factory.agents.security.SecurityAgent.execute", fail_if_called("sec")), \
             patch("app.factory.agents.docs.DocumentationAgent.execute", fail_if_called("docs")):
            graph = build_forgeflow_graph(checkpointer=cp)
            out = graph.invoke(
                {
                    "project_id": proj.id,
                    "project_mode": "new",
                    "execution_mode": "selected",
                    "selected_stages": ["coding", "testing"],
                    "completed_stages": [],
                    "status": "running",
                },
                config={"configurable": {"thread_id": proj.id, "db": fdb}},
            )

        assert out["status"] == "completed"
        assert calls[0][0] == "coder" and calls[1][0] == "qa"
        assert len(calls) == 2
        # Fallback task synthesized when planning was skipped
        tasks = fdb.query(AgentTask).filter(AgentTask.project_id == proj.id).all()
        assert len(tasks) == 1 and tasks[0].status == "completed"
    finally:
        cp.close()
        fdb.close()


def test_stop_at_stage_and_resume_from_checkpoint_without_repeating_work(tmp_path):
    from app.agent.checkpointer import SqliteCheckpointSaver
    from app.factory.db import SessionLocal as FactorySession
    from app.factory.graph import build_forgeflow_graph
    from app.factory.models import AgentTask, ArchitectureDecision, Documentation, Requirement, TestCase, Workflow

    fdb = FactorySession()
    cp = SqliteCheckpointSaver(tmp_path / "cp_stop.db")
    try:
        proj, _ = _new_project(fdb, tmp_path, mode="new")
        calls = []

        def fake_req(self, p):
            calls.append("req")
            fdb.add(Requirement(project_id=p.id, code="FR-1", title="Req", description="d", kind="functional", priority="high", acceptance_criteria=["a"]))
            fdb.commit()
            return {"success": True, "summary": "req ok"}

        def fake_arch(self, p):
            calls.append("arch")
            fdb.add(ArchitectureDecision(project_id=p.id, style="modular", tech_stack=[], components=[{"name": "core"}], project_structure=["main.py"], rationale="r"))
            fdb.commit()
            return {"success": True, "summary": "arch ok"}

        def fake_plan(self, p):
            calls.append("plan")
            fdb.add_all([
                AgentTask(project_id=p.id, title="Task 1", description="t1", agent_name="coder"),
                AgentTask(project_id=p.id, title="Task 2", description="t2", agent_name="coder"),
            ])
            fdb.commit()
            return {"success": True, "summary": "plan ok"}

        def fake_code(self, p, t):
            calls.append(f"code:{t.title}")
            return {"success": True, "summary": f"done {t.title}", "files_written": ["main.py"]}

        def fake_qa(self, p):
            calls.append("qa")
            fdb.add(TestCase(project_id=p.id, name="t1", description="d", status="passed"))
            fdb.commit()
            return {"success": True, "summary": "ok", "passed": 1, "failed": 0}

        def fake_sec(self, p):
            calls.append("sec")
            return {"success": True, "summary": "clean", "findings": []}

        def fake_docs(self, p):
            calls.append("docs")
            fdb.add(Documentation(project_id=p.id, doc_type="readme", title="README", content="# App\n\n## Guide\n" + "x" * 160))
            fdb.commit()
            return {"success": True, "summary": "ok"}

        graph = build_forgeflow_graph(checkpointer=cp)

        # Phase 1: Stop right after planning
        with patch("app.factory.agents.product_analyst.ProductAnalystAgent.execute", fake_req), \
             patch("app.factory.agents.architect.ArchitectureAgent.execute", fake_arch), \
             patch("app.factory.agents.planner.PlanningAgent.execute", fake_plan), \
             patch("app.factory.agents.coder.CodingAgent.execute", fake_code):
            out1 = graph.invoke(
                {
                    "project_id": proj.id,
                    "project_mode": "new",
                    "execution_mode": "auto",
                    "stop_after_stage": "planning",
                    "completed_stages": [],
                    "status": "running",
                },
                config={"configurable": {"thread_id": proj.id, "db": fdb}},
            )

        assert out1["status"] == "stopped"
        assert calls == ["req", "arch", "plan"]
        wf = fdb.query(Workflow).filter(Workflow.project_id == proj.id).first()
        assert wf.status == "stopped"

        # Phase 2: Resume from saved checkpoint -> must NOT re-run req/arch/plan!
        calls.clear()
        snap = graph.get_state({"configurable": {"thread_id": proj.id}})
        assert snap and snap.values
        assert set(["requirements", "architecture", "planning"]).issubset(set(snap.values["completed_stages"]))

        with patch("app.factory.agents.product_analyst.ProductAnalystAgent.execute", fake_req), \
             patch("app.factory.agents.architect.ArchitectureAgent.execute", fake_arch), \
             patch("app.factory.agents.planner.PlanningAgent.execute", fake_plan), \
             patch("app.factory.agents.coder.CodingAgent.execute", fake_code), \
             patch("app.factory.agents.qa.QA_Agent.execute", fake_qa), \
             patch("app.factory.agents.security.SecurityAgent.execute", fake_sec), \
             patch("app.factory.agents.docs.DocumentationAgent.execute", fake_docs):
            out2 = graph.invoke(
                {
                    **dict(snap.values),
                    "stop_after_stage": "",
                    "status": "running",
                },
                config={"configurable": {"thread_id": proj.id, "db": fdb}},
            )

        assert out2["status"] == "completed"
        assert calls == ["code:Task 1", "code:Task 2", "qa", "sec", "docs"]
    finally:
        cp.close()
        fdb.close()


def test_failure_routes_to_replanning_and_recovers(tmp_path):
    from app.agent.checkpointer import SqliteCheckpointSaver
    from app.factory.db import SessionLocal as FactorySession
    from app.factory.graph import build_forgeflow_graph
    from app.factory.models import (
        AgentExecution,
        AgentTask,
        ArchitectureDecision,
        BugReport,
        Documentation,
        Requirement,
        TestCase,
    )

    fdb = FactorySession()
    cp = SqliteCheckpointSaver(tmp_path / "cp_replan.db")
    try:
        proj, _ = _new_project(fdb, tmp_path, mode="new")
        fdb.add(Requirement(project_id=proj.id, code="FR-1", title="Req", description="d", kind="functional", priority="high", acceptance_criteria=["a"]))
        fdb.add(ArchitectureDecision(project_id=proj.id, style="modular", tech_stack=[], components=[{"name": "core"}], project_structure=["main.py"], rationale="r"))
        fdb.add(AgentTask(project_id=proj.id, title="Initial Broken Impl", description="d", agent_name="coder", status="pending"))
        fdb.commit()

        qa_runs = {"n": 0}
        debug_runs = {"n": 0}

        def ok_code(self, p, t):
            return {"success": True, "summary": f"coded {t.title}", "files_written": ["main.py"]}

        def qa_fail_first_pass_after_replan(self, p):
            qa_runs["n"] += 1
            if qa_runs["n"] == 1:
                fdb.add(TestCase(project_id=p.id, name="test_edge", description="edge", status="failed"))
                fdb.add(BugReport(project_id=p.id, title="Edge Failure", severity="high", description="fails", test_name="test_edge", error_output="AssertionError", status="open"))
                fdb.commit()
                return {"success": True, "summary": "0/1", "passed": 0, "failed": 1}
            # After replan + recoding, test passes!
            tc = fdb.query(TestCase).filter(TestCase.project_id == p.id, TestCase.name == "test_edge").first()
            if tc:
                tc.status = "passed"
            fdb.commit()
            return {"success": True, "summary": "1/1", "passed": 1, "failed": 0}

        def debug_fails(self, p, bug):
            debug_runs["n"] += 1
            return {"success": False, "summary": "still broken", "resolved": False}

        def ok_replan(self, p, failed_stage="", failure_reason=""):
            fdb.add(AgentTask(project_id=p.id, title="Recovery Fix Task", description="fix edge bug", agent_name="coder", status="pending"))
            fdb.add(AgentExecution(project_id=p.id, agent_name="planner", stage="replanning", action="replan", status="completed", output_summary=f"Replanned after {failed_stage}"))
            fdb.commit()
            return {"success": True, "summary": "Created recovery task"}

        def ok_sec(self, p):
            return {"success": True, "summary": "clean", "findings": []}

        def ok_docs(self, p):
            fdb.add(Documentation(project_id=p.id, doc_type="readme", title="README", content="# App\n\n## Done\n" + "x" * 160))
            fdb.commit()
            return {"success": True, "summary": "ok"}

        with patch("app.factory.agents.coder.CodingAgent.execute", ok_code), \
             patch("app.factory.agents.qa.QA_Agent.execute", qa_fail_first_pass_after_replan), \
             patch("app.factory.agents.debugger.DebuggingAgent.execute", debug_fails), \
             patch("app.factory.agents.planner.PlanningAgent.replan", ok_replan), \
             patch("app.factory.agents.security.SecurityAgent.execute", ok_sec), \
             patch("app.factory.agents.docs.DocumentationAgent.execute", ok_docs):
            graph = build_forgeflow_graph(checkpointer=cp)
            out = graph.invoke(
                {
                    "project_id": proj.id,
                    "project_mode": "new",
                    "execution_mode": "auto",
                    "max_debug_retries": 1,
                    "max_replans": 1,
                    "completed_stages": [],
                    "status": "running",
                },
                config={"configurable": {"thread_id": proj.id, "db": fdb}},
            )

        assert out["status"] == "completed"
        assert debug_runs["n"] == 1
        assert qa_runs["n"] == 2
        assert out["replan_attempts"] == 1
        assert "replanning" in out["completed_stages"]
        replan_rows = fdb.query(AgentExecution).filter(
            AgentExecution.project_id == proj.id,
            AgentExecution.stage == "replanning",
        ).all()
        assert len(replan_rows) >= 1
    finally:
        cp.close()
        fdb.close()


def test_flexible_workflow_api_endpoints_and_checkpoint_resume(auth_client, tmp_path):
    r_create = auth_client.post("/api/factory/projects", json={
        "name": "API Flex App",
        "description": "Verify readiness, start options, stop, and resume endpoints",
    })
    assert r_create.status_code == 201, r_create.text
    pid = r_create.json()["id"]

    # 1. Readiness endpoint works before run
    r_ready = auth_client.get(f"/api/factory/projects/{pid}/readiness?probe_tests=false")
    assert r_ready.status_code == 200, r_ready.text
    rdata = r_ready.json()
    assert rdata["execution_mode"] == "auto"
    assert len(rdata["agents"]) >= 8
    assert "requirements" in rdata["planned_execute"]

    # 2. Start workflow with flexible options (patch _run so background thread simulates controlled run)
    events = []

    def fake_run(project_id, options=None, resume=False):
        events.append((project_id, options, resume))
        from app.factory.db import SessionLocal
        from app.factory.models import Workflow, Project
        db = SessionLocal()
        try:
            wf = db.query(Workflow).filter(Workflow.project_id == project_id).first()
            pr = db.query(Project).filter(Project.id == project_id).first()
            if wf:
                wf.status = "stopped" if (options or {}).get("stop_after_stage") else "completed"
                wf.current_stage = (options or {}).get("stop_after_stage") or "done"
                wf.checkpoint_thread_id = project_id
                wf.skipped_stages = ["repo_analysis"] if not resume else ["repo_analysis", "requirements"]
                wf.stage_decisions = {
                    "requirements": {"status": "completed", "reason": "done"},
                }
            if pr:
                pr.status = wf.status if wf else "idle"
            db.commit()
        finally:
            db.close()

    with patch("app.factory.agents.orchestrator._run", fake_run), \
         patch("app.factory.config.settings.OPENAI_API_KEY", "test-key"):
        r_start = auth_client.post(f"/api/factory/projects/{pid}/workflow/start", json={
            "execution_mode": "selected",
            "selected_stages": ["coder", "qa"],
            "stop_after_stage": "coding",
        })
        assert r_start.status_code == 200, r_start.text
        time.sleep(0.15)

        r_proj = auth_client.get(f"/api/factory/projects/{pid}")
        assert r_proj.status_code == 200
        pdata = r_proj.json()
        assert pdata["execution_mode"] == "selected"
        assert pdata["selected_stages"] == ["coding", "testing"]
        assert pdata["checkpoint_available"] is True

        # 3. Stop endpoint works cleanly
        r_stop = auth_client.post(f"/api/factory/projects/{pid}/workflow/stop")
        assert r_stop.status_code == 200

        # 4. Resume from checkpoint triggers _run(..., resume=True)
        r_resume = auth_client.post(f"/api/factory/projects/{pid}/workflow/resume", json={
            "execution_mode": "auto",
            "stop_after_stage": "",
        })
        assert r_resume.status_code == 200, r_resume.text
        time.sleep(0.15)

    assert len(events) == 2
    assert events[0][1]["selected_stages"] == ["coding", "testing"]
    assert events[0][2] is False
    assert events[1][2] is True
    assert events[1][1]["execution_mode"] == "auto"
