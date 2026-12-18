"""
Comprehensive tests for Factory Existing Repository / Folder & ZIP Import:
  - Safe folder import & secret/VCS exclusions
  - Safe ZIP upload extraction & Zip-Slip path traversal blocking
  - Real static + dynamic repository scanning & analysis
  - FileVersion snapshots, unified diff calculation, single-file & full rollback
  - Destructive-change human approval gating in CodingAgent
  - Apply-to-source sync back to original local folder
  - LangGraph conditional routing (`import` -> `repo_analysis`, `new` -> `requirements`)
"""
import io
import json
import threading
import time
import zipfile
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _factory_tables_and_root(tmp_path, monkeypatch):
    from app.factory.config import settings as fsettings
    from app.factory.db import init_factory_db

    gen_root = tmp_path / "factory_gen"
    gen_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(fsettings, "GENERATED_ROOT", str(gen_root))
    init_factory_db()
    yield


def _seed_sample_repo(base_dir):
    base_dir.mkdir(parents=True, exist_ok=True)
    (base_dir / "requirements.txt").write_text("pytest\n", encoding="utf-8")
    (base_dir / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a + b  # bug\n",
        encoding="utf-8",
    )
    (base_dir / "main.py").write_text(
        "from calc import add, sub\n\ndef run():\n    return add(2, 3), sub(5, 2)\n",
        encoding="utf-8",
    )
    tests_dir = base_dir / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_calc.py").write_text(
        "from calc import add, sub\n\ndef test_add():\n    assert add(2, 3) == 5\n\ndef test_sub():\n    assert sub(5, 2) == 3\n",
        encoding="utf-8",
    )
    # Secrets & excluded artifacts that MUST NOT be imported
    (base_dir / ".env").write_text("SECRET_KEY=super-secret-value\n", encoding="utf-8")
    git_dir = base_dir / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("[core]\n", encoding="utf-8")
    (base_dir / "data.db").write_bytes(b"sqlite-binary-ignored")


def test_import_local_folder_scan_diff_rollback_and_apply(auth_client, tmp_path):
    src_repo = tmp_path / "my_legacy_app"
    _seed_sample_repo(src_repo)

    # 1. Invalid / root folder rejected
    r_bad = auth_client.post("/api/factory/projects/import/folder", json={"folder_path": str(tmp_path / "missing")})
    assert r_bad.status_code == 400

    # 2. Valid local folder import
    r = auth_client.post("/api/factory/projects/import/folder", json={
        "name": "Legacy Calc",
        "description": "Fix subtraction bug and add multiply()",
        "folder_path": str(src_repo),
        "analyze_now": True,
    })
    assert r.status_code == 201, r.text
    proj = r.json()
    pid = proj["id"]
    assert proj["project_mode"] == "import"
    assert proj["source_type"] == "local_folder"

    # Secrets / .git / .db excluded
    r_files = auth_client.get(f"/api/factory/projects/{pid}/files")
    paths = [f["path"] for f in r_files.json()]
    assert "calc.py" in paths
    assert "main.py" in paths
    assert "tests/test_calc.py" in paths
    assert ".env" not in paths
    assert ".git/config" not in paths
    assert "data.db" not in paths

    # Real baseline scan detected dependencies, entry point, import edge & failing baseline pytest
    scan = proj["repo_analysis"]["scan"]
    assert "pytest" in scan["dependencies"]["requirements.txt"]
    assert "main.py" in scan["entry_points"]
    assert scan["baseline_tests"]["ran"] is True
    assert scan["baseline_tests"]["passed"] == 1
    assert scan["baseline_tests"]["failed"] == 1

    # 3. Modify calc.py -> check version history & unified diff
    new_calc = "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n"
    r_save = auth_client.post(f"/api/factory/projects/{pid}/files/save", json={"path": "calc.py", "content": new_calc})
    assert r_save.status_code == 200
    assert r_save.json()["version"] == 2

    r_hist = auth_client.get(f"/api/factory/projects/{pid}/files/history", params={"path": "calc.py"})
    assert r_hist.status_code == 200
    hist = r_hist.json()
    assert [h["version_number"] for h in hist] == [2, 1]
    assert hist[0]["action"] == "modified"
    assert hist[1]["action"] == "baseline"

    r_chg = auth_client.get(f"/api/factory/projects/{pid}/changes")
    chg_data = r_chg.json()
    assert chg_data["summary"]["modified"] == 1
    calc_chg = next(c for c in chg_data["changes"] if c["path"] == "calc.py")
    assert "+    return a - b" in calc_chg["diff"]
    assert "-    return a + b  # bug" in calc_chg["diff"]

    # 4. Rollback calc.py to baseline v1, verify restored, then roll forward again via save for source sync test
    r_rb = auth_client.post(f"/api/factory/projects/{pid}/files/rollback", json={"path": "calc.py", "target_version": 1})
    assert r_rb.status_code == 200
    r_content = auth_client.get(f"/api/factory/projects/{pid}/files/content", params={"path": "calc.py"})
    assert "return a + b  # bug" in r_content.json()["content"]

    auth_client.post(f"/api/factory/projects/{pid}/files/save", json={"path": "calc.py", "content": new_calc})

    # 5. Apply-to-source requires explicit confirm=true
    r_no_conf = auth_client.post(f"/api/factory/projects/{pid}/apply-to-source", json={"confirm": False})
    assert r_no_conf.status_code == 400

    r_apply = auth_client.post(f"/api/factory/projects/{pid}/apply-to-source", json={"confirm": True})
    assert r_apply.status_code == 200
    assert "calc.py" in r_apply.json()["written"]
    assert "return a - b" in (src_repo / "calc.py").read_text(encoding="utf-8")
    # Untouched .env in source folder remained untouched
    assert "SECRET_KEY" in (src_repo / ".env").read_text(encoding="utf-8")


def test_import_zip_upload_and_zip_slip_protection(auth_client):
    # 1. Clean ZIP with top-level repo folder wrapper
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("demo-main/app.py", "def greet():\n    return 'hi'\n")
        zf.writestr("demo-main/tests/test_app.py", "from app import greet\n\ndef test_greet():\n    assert greet() == 'hi'\n")
        zf.writestr("demo-main/.env", "TOKEN=secret\n")
    buf.seek(0)

    r_ok = auth_client.post(
        "/api/factory/projects/import/zip",
        files={"file": ("demo.zip", buf.getvalue(), "application/zip")},
        data={"name": "Zip Demo", "description": "Enhance demo", "analyze_now": "true"},
    )
    assert r_ok.status_code == 201, r_ok.text
    p = r_ok.json()
    assert p["source_type"] == "zip_upload"
    files = auth_client.get(f"/api/factory/projects/{p['id']}/files").json()
    fpaths = {f["path"] for f in files}
    assert fpaths == {"app.py", "tests/test_app.py"}

    # 2. Zip-slip traversal blocked
    evil = io.BytesIO()
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../../outside.py", "print('pwn')\n")
    evil.seek(0)
    r_evil = auth_client.post(
        "/api/factory/projects/import/zip",
        files={"file": ("evil.zip", evil.getvalue(), "application/zip")},
        data={"name": "Evil", "description": "Should fail"},
    )
    assert r_evil.status_code == 400
    assert "traversal" in r_evil.text.lower() or "unsafe" in r_evil.text.lower()


def test_destructive_change_approval_gate_and_rollback(tmp_path):
    from app.factory.db import SessionLocal
    from app.factory.models import Approval, AgentTask, FileVersion, GeneratedFile, Project
    from app.factory.agents.coder import CodingAgent
    from app.factory.services.repo_importer import import_local_folder, rollback_project_to_baseline

    src = tmp_path / "app_approve"
    _seed_sample_repo(src)

    db = SessionLocal()
    try:
        proj = Project(
            user_id="u-1", name="ApprovalRepo", description="Remove unused helper or update calc",
            project_mode="import", source_type="local_folder", source_path=str(src), require_approval=True,
        )
        db.add(proj)
        db.commit()
        db.refresh(proj)
        import_local_folder(db, proj, str(src))

        task = AgentTask(project_id=proj.id, agent_name="coder", title="Cleanup legacy file", description="Remove main.py or fix calc.py")
        db.add(task)
        db.commit()
        db.refresh(task)

        coder = CodingAgent(proj.id, db)

        # Simulate coder proposing to delete `main.py` (blocked on approval -> reject it)
        def _reject_pending():
            for _ in range(40):
                adb = SessionLocal()
                try:
                    pend = adb.query(Approval).filter(Approval.project_id == proj.id, Approval.status == "pending").first()
                    if pend:
                        from app.factory.services.approval_service import approval_service
                        pend.status = "rejected"
                        adb.commit()
                        approval_service.signal(pend.id, "rejected")
                        return
                finally:
                    adb.close()
                time.sleep(0.05)

        t = threading.Thread(target=_reject_pending, daemon=True)
        t.start()

        with patch.object(
            coder,
            "ask_llm_json",
            return_value={
                "data": {"files": [{"path": "main.py", "action": "delete", "content": "", "purpose": "remove"}], "summary": "delete"},
                "tokens_in": 10,
                "tokens_out": 5,
            },
        ):
            res = coder.execute(proj, task)
        t.join(timeout=3)

        assert res["success"] is True
        # Because user rejected deletion, main.py MUST still exist in DB & workspace!
        assert db.query(GeneratedFile).filter(GeneratedFile.project_id == proj.id, GeneratedFile.path == "main.py").first() is not None

        # Now add a new file without destructive approval needed, then rollback project to baseline
        with patch.object(
            coder,
            "ask_llm_json",
            return_value={
                "data": {"files": [{"path": "extra.py", "action": "create", "content": "X = 1\n", "purpose": "add extra"}], "summary": "add"},
                "tokens_in": 10,
                "tokens_out": 5,
            },
        ):
            coder.execute(proj, task)
        assert db.query(GeneratedFile).filter(GeneratedFile.project_id == proj.id, GeneratedFile.path == "extra.py").first() is not None

        rb = rollback_project_to_baseline(db, proj.id)
        assert rb["restored_count"] == 1
        assert db.query(GeneratedFile).filter(GeneratedFile.project_id == proj.id, GeneratedFile.path == "extra.py").first() is None
        assert db.query(FileVersion).filter(FileVersion.project_id == proj.id, FileVersion.file_path == "extra.py", FileVersion.action == "deleted").first() is not None
    finally:
        db.close()


def test_langgraph_import_workflow_runs_repo_analysis_and_fixes_repo(tmp_path):
    from langgraph.checkpoint.memory import MemorySaver
    from app.factory.db import SessionLocal
    from app.factory.graph import build_forgeflow_graph
    from app.factory.models import AgentExecution, GeneratedFile, Project, Workflow
    from app.factory.services.repo_importer import import_local_folder
    from app.factory.agents.llm_client import llm_client as ff_llm_client

    src = tmp_path / "langgraph_import_src"
    _seed_sample_repo(src)

    db = SessionLocal()
    try:
        proj = Project(
            user_id="u-lg",
            name="LGImport",
            description="Fix sub(a,b) bug in calc.py and add unit test",
            project_mode="import",
            source_type="local_folder",
            source_path=str(src),
        )
        db.add(proj)
        db.commit()
        db.refresh(proj)
        db.add(Workflow(project_id=proj.id, current_stage="repo_analysis", status="idle"))
        db.commit()
        import_local_folder(db, proj, str(src))

        def fake_chat_json(messages, temperature=None, max_tokens=None, task_type="coding"):
            sys_txt = (messages[0].get("content") or "").lower()
            usr_txt = (messages[1].get("content") or "") if len(messages) > 1 else ""
            if "principal software architect" in sys_txt:
                return ({
                    "summary": "Calculator repo with a subtraction bug in calc.py",
                    "architecture_style": "modular",
                    "existing_features": ["calc.add", "main.run"],
                    "missing_features": ["mul function"],
                    "bugs_detected": ["calc.sub returns a + b instead of a - b"],
                    "technical_debt": ["minimal docstrings"],
                    "improvement_opportunities": ["fix sub and expand tests"],
                    "risk_areas": ["calc.py"],
                    "recommended_changes": [{"path": "calc.py", "action": "modify", "reason": "fix sub"}],
                }, 40, 20)
            if "product analyst" in sys_txt:
                return ({
                    "project_type": "library",
                    "summary": "Fix calc.sub while keeping add",
                    "functional_requirements": [
                        {"code": "FR-1", "title": "Fix subtraction", "description": "sub(a,b) returns a-b", "acceptance_criteria": ["sub(5,2)==3", "add(2,3)==5"], "priority": "must"},
                    ],
                    "non_functional_requirements": [],
                }, 30, 15)
            if "architecture agent" in sys_txt:
                return ({
                    "style": "modular",
                    "summary": "Preserve calc/main interface",
                    "tech_stack": [{"name": "Python", "purpose": "runtime", "reason": "existing"}],
                    "components": [{"name": "calc", "responsibility": "math ops", "interacts_with": ["main"]}],
                    "database_schema": "none",
                    "api_plan": [],
                    "project_structure": ["calc.py", "main.py", "tests/test_calc.py"],
                    "diagrams": "graph TD; main-->calc;",
                    "rationale": "Minimal surgical fix",
                    "alternatives": [{"name": "rewrite", "pros": "clean", "cons": "risky", "verdict": "rejected"}],
                    "final_choice": "Surgical update",
                }, 30, 15)
            if "planning agent" in sys_txt:
                return ({
                    "tasks": [
                        {"title": "Fix sub in calc.py", "description": "Fix sub(a,b) in calc.py keeping add()", "assigned_to": "coder", "task_type": "modify_source", "depends_on": [], "files": ["calc.py"]},
                    ],
                }, 20, 10)
            if "coding agent" in sys_txt:
                return ({
                    "files": [
                        {"path": "calc.py", "language": "python", "action": "modify", "content": "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n", "purpose": "Fix sub bug"},
                    ],
                    "summary": "Fixed sub(a,b) in calc.py while preserving add(a,b)",
                }, 30, 20)
            if "qa agent" in sys_txt:
                return ({
                    "files": [
                        {"path": "tests/test_calc.py", "language": "python", "content": "from calc import add, sub\n\ndef test_add():\n    assert add(2, 3) == 5\n\ndef test_sub():\n    assert sub(5, 2) == 3\n"},
                    ],
                    "test_cases": [
                        {"name": "test_add", "description": "add", "file_path": "tests/test_calc.py", "linked_requirement": "FR-1"},
                        {"name": "test_sub", "description": "sub", "file_path": "tests/test_calc.py", "linked_requirement": "FR-1"},
                    ],
                    "summary": "Verified add and sub",
                }, 20, 15)
            if "security review agent" in sys_txt:
                return ({"overall_risk": "low", "findings": [], "summary": "No issues found."}, 10, 5)
            if "documentation agent" in sys_txt:
                return ({"readme": "# Legacy Calc Enhanced\nFixed sub.", "architecture_doc": "Modular", "api_doc": "None", "test_report": "2 passed", "summary": "Done"}, 20, 15)
            return ({}, 5, 5)

        graph = build_forgeflow_graph(checkpointer=MemorySaver())
        with patch.object(ff_llm_client, "chat_json", side_effect=fake_chat_json):
            final = graph.invoke(
                {
                    "project_id": proj.id,
                    "project_mode": "import",
                    "current_stage": "repo_analysis",
                    "completed_stages": [],
                    "debug_attempts": 0,
                    "max_debug_retries": 2,
                    "status": "running",
                },
                config={
                    "configurable": {"thread_id": proj.id, "db": db, "wait_if_paused": lambda _: None, "should_cancel": lambda _: False},
                    "recursion_limit": 40,
                },
            )

        assert final["status"] == "completed"
        assert "repo_analysis" in final["completed_stages"]
        assert final["tests_passed"] == 2
        assert final["tests_failed"] == 0

        # Confirm repo_analysis timeline record was created
        ra_exec = db.query(AgentExecution).filter(AgentExecution.project_id == proj.id, AgentExecution.stage == "repo_analysis").first()
        assert ra_exec is not None

        # Confirm modified file saved and baseline calc.py preserved intact for add()
        calc_row = db.query(GeneratedFile).filter(GeneratedFile.project_id == proj.id, GeneratedFile.path == "calc.py").first()
        assert "return a - b" in calc_row.content
        assert "return a + b" in calc_row.content
    finally:
        db.close()
