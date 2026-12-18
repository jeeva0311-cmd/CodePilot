"""
End-to-end verification tests for the Autonomous E2E Testing & Self-Healing System:
  1. Real backend + API integration suites against live FastAPI HTTP server
  2. Real Playwright interactive frontend + responsive layout + user journey suites
  3. Autonomous Playwright bug detection (JS error + screenshot) -> root cause -> transactional patch -> verify fixed -> regression rollback
  4. LangGraph testing workflow stop-at-checkpoint and resume without repeating suites
  5. Testing Dashboard API endpoints, artifact path-traversal protection, and Playwright UI verification
"""
from __future__ import annotations

import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _init_dbs():
    from app.database import init_db
    from app.factory.db import init_factory_db
    init_db()
    init_factory_db()
    yield


def test_backend_and_integration_suites_against_live_server():
    from app.testing.target import ensure_live_target
    from app.testing.suites.backend_suite import run_backend_suite
    from app.testing.suites.integration_suite import run_integration_suite

    with ensure_live_target("http://127.0.0.1:59999") as base_url:
        be_res = run_backend_suite(base_url)
        assert len(be_res) == 6
        for r in be_res:
            assert r.status == "passed", f"Backend case {r.name} failed: {r.error_message}\n{r.stack_trace}"

        int_res = run_integration_suite(base_url)
        assert len(int_res) == 5
        for r in int_res:
            assert r.status == "passed", f"Integration case {r.name} failed: {r.error_message}\n{r.stack_trace}"


def test_playwright_frontend_and_journeys_against_live_server():
    import uuid
    from app.testing.target import ensure_live_target
    from app.testing.suites.frontend_playwright import run_frontend_suite
    from app.testing.suites.journeys_suite import run_user_journeys_suite

    run_id = f"pwtest_{uuid.uuid4().hex[:8]}"
    with ensure_live_target("http://127.0.0.1:59998") as base_url:
        fe_res = run_frontend_suite(base_url, run_id)
        assert len(fe_res) == 4
        for r in fe_res:
            assert r.status == "passed", (
                f"Frontend case {r.name} failed: {r.error_message} "
                f"console={r.console_errors} net={r.network_failures} layout={r.layout_issues}"
            )

        jr_res = run_user_journeys_suite(base_url, run_id, journey_mode="fast")
        assert len(jr_res) == 2
        for r in jr_res:
            assert r.status == "passed", f"Journey {r.name} failed: {r.error_message}\n{r.stack_trace}"


def test_autonomous_playwright_bug_detection_heal_and_rollback(tmp_path):
    from playwright.sync_api import sync_playwright
    from app.agent.checkpointer import SqliteCheckpointSaver
    from app.database import SessionLocal
    from app.testing.graph import build_testing_graph
    from app.testing.healer import apply_edits_transactionally, classify_failure, rollback_snapshots
    from app.testing.models import E2EHealAttempt, E2ETestCaseResult, E2ETestRun
    from app.testing.suites import CaseOutcome
    from app.testing.suites.frontend_playwright import _attach_listeners, _launch_browser
    from app.testing.target import artifacts_root

    # Seed a small standalone web page with an intentional JS/DOM bug inside isolated tmp_path
    app_dir = tmp_path / "mini_webapp"
    app_dir.mkdir()
    index_html = app_dir / "index.html"
    index_html.write_text(
        """<!DOCTYPE html>
<html><body>
<h1 id="out">0</h1>
<button id="inc" onclick="brokenIncrement()">+</button>
<script>
function brokenIncrement() {
  document.getElementById('out').textContent = nonExistentHelper();
}
</script>
</body></html>""",
        encoding="utf-8",
    )

    class QuietHandler(SimpleHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

    handler = partial(QuietHandler, directory=str(app_dir))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    db = SessionLocal()
    cp = SqliteCheckpointSaver(tmp_path / "heal_cp.db")
    try:
        run = E2ETestRun(
            target_url=f"http://127.0.0.1:{port}",
            suites=["frontend"],
            auto_heal=True,
            max_heal_attempts=2,
            status="running",
        )
        db.add(run)
        db.commit()
        db.refresh(run)

        def playwright_button_runner(target_url, run_id, on_res):
            art = artifacts_root(run_id)
            shot = art / "mini_webapp_bug.png"
            with sync_playwright() as pw:
                browser = _launch_browser(pw)
                page = browser.new_page()
                bucket = _attach_listeners(page)
                page.goto(f"{target_url}/index.html", wait_until="load")
                page.click("#inc")
                page.wait_for_timeout(150)
                val = page.text_content("#out")
                if bucket["page_errors"] or val != "1":
                    page.screenshot(path=str(shot), full_page=True)
                    out = CaseOutcome(
                        suite="frontend",
                        name="mini_webapp_increment_button",
                        category="ui",
                        status="failed",
                        severity="high",
                        duration_ms=50.0,
                        error_message=f"Expected #out=='1' got '{val}'; page_errors={bucket['page_errors']}",
                        console_errors=bucket["page_errors"],
                        screenshot_path=shot.name,
                    )
                else:
                    out = CaseOutcome(
                        suite="frontend",
                        name="mini_webapp_increment_button",
                        category="ui",
                        status="passed",
                        severity="info",
                        duration_ms=40.0,
                    )
                browser.close()
                if on_res:
                    on_res(out)
                return [out]

        # Diagnosis fixes index.html in isolated app_dir
        def scripted_diagnose(case_data, repo_root):
            return {
                "blocker": False,
                "severity": "high",
                "category": "frontend_ui_or_js_error",
                "root_cause": "brokenIncrement() calls undefined nonExistentHelper() causing ReferenceError",
                "proposed_fix": "Increment integer directly in brokenIncrement()",
                "edits": [{
                    "path": "index.html",
                    "old_string": "document.getElementById('out').textContent = nonExistentHelper();",
                    "new_string": "document.getElementById('out').textContent = String(parseInt(document.getElementById('out').textContent || '0', 10) + 1);",
                }],
            }

        graph = build_testing_graph(checkpointer=cp)
        final_state = graph.invoke(
            {
                "run_id": run.id,
                "target_url": f"http://127.0.0.1:{port}",
                "suites": ["frontend"],
                "completed_suites": [],
                "auto_heal": True,
                "max_heal_attempts": 2,
                "heal_attempts": 0,
                "heal_workspace": str(app_dir),
                "status": "running",
                "next_action": "run",
            },
            config={
                "configurable": {
                    "thread_id": run.id,
                    "db": db,
                    "suite_runners": {"frontend": playwright_button_runner},
                    "diagnose_fn": scripted_diagnose,
                    "regression_fn": lambda: True,
                }
            },
        )

        assert final_state["status"] == "passed"
        db.refresh(run)
        assert run.fixed_count == 1
        assert run.failed_tests == 0
        assert run.heal_attempts == 1
        assert (artifacts_root(run.id) / "mini_webapp_bug.png").is_file()

        case_row = db.query(E2ETestCaseResult).filter(E2ETestCaseResult.run_id == run.id).first()
        assert case_row.status == "fixed"
        assert "index.html" in (case_row.healed_files or [])

        heal_row = db.query(E2EHealAttempt).filter(E2EHealAttempt.run_id == run.id).first()
        assert heal_row.status == "verified_fixed"
        assert heal_row.regression_passed is True
        assert "-  document.getElementById('out').textContent = nonExistentHelper();" in heal_row.diff_preview

        # Verify rollback protection on syntax breakage + human blocker classification
        bad_patch = apply_edits_transactionally(
            [{"path": "bad.py", "old_string": "x", "new_string": "y"}],
            app_dir,
        )
        assert bad_patch["applied"] is False

        (app_dir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        broken_py = apply_edits_transactionally(
            [{"path": "calc.py", "old_string": "return a + b", "new_string": "return a + ("}],
            app_dir,
        )
        assert broken_py["applied"] is False
        assert "return a + b" in (app_dir / "calc.py").read_text(encoding="utf-8")

        blk = classify_failure({"error_message": "OpenAI API key not configured", "suite": "api_integration"})
        assert blk["blocker"] is True and blk["severity"] == "critical"
    finally:
        srv.shutdown()
        srv.server_close()
        cp.close()
        db.close()


def test_testing_graph_checkpoint_stop_and_resume(tmp_path):
    from app.agent.checkpointer import SqliteCheckpointSaver
    from app.database import SessionLocal
    from app.testing.graph import build_testing_graph
    from app.testing.models import E2ETestRun
    from app.testing.suites import CaseOutcome

    db = SessionLocal()
    cp = SqliteCheckpointSaver(tmp_path / "cp_stop.db")
    try:
        run = E2ETestRun(target_url="http://127.0.0.1:8000", suites=["backend", "api_integration"], status="running")
        db.add(run)
        db.commit()
        db.refresh(run)

        calls = []

        def be_runner(url, rid, on_res):
            calls.append("backend")
            return [CaseOutcome(suite="backend", name="be_ok", status="passed")]

        def int_runner(url, rid, on_res):
            calls.append("api_integration")
            return [CaseOutcome(suite="api_integration", name="int_ok", status="passed")]

        stop_after_backend = {"flag": False}

        def be_then_stop(url, rid, on_res):
            res = be_runner(url, rid, on_res)
            stop_after_backend["flag"] = True
            return res

        graph = build_testing_graph(checkpointer=cp)
        out1 = graph.invoke(
            {
                "run_id": run.id,
                "target_url": "http://127.0.0.1:8000",
                "suites": ["backend", "api_integration"],
                "completed_suites": [],
                "status": "running",
                "next_action": "run",
            },
            config={
                "configurable": {
                    "thread_id": run.id,
                    "db": db,
                    "should_stop": lambda _id: stop_after_backend["flag"],
                    "suite_runners": {"backend": be_then_stop, "api_integration": int_runner},
                }
            },
        )
        assert out1["status"] == "stopped"
        assert calls == ["backend"]

        # Resume from checkpoint -> backend MUST NOT re-run
        calls.clear()
        stop_after_backend["flag"] = False
        snap = graph.get_state({"configurable": {"thread_id": run.id}})
        out2 = graph.invoke(
            {**dict(snap.values), "status": "running", "next_action": "run"},
            config={
                "configurable": {
                    "thread_id": run.id,
                    "db": db,
                    "should_stop": lambda _id: False,
                    "suite_runners": {"backend": be_runner, "api_integration": int_runner},
                }
            },
        )
        assert out2["status"] == "passed"
        assert calls == ["api_integration"]
    finally:
        cp.close()
        db.close()


def test_testing_dashboard_api_and_ui_rendering(auth_client):
    from playwright.sync_api import sync_playwright
    from app.testing.suites.frontend_playwright import _attach_listeners, _launch_browser
    from app.testing.target import ensure_live_target

    # 1. Start run via API (mocking background thread so test runs fast & deterministically)
    with patch("app.api.testing.start_testing_run") as mock_start:
        r_new = auth_client.post("/api/testing/runs", json={"suites": ["backend"], "auto_heal": True})
        assert r_new.status_code == 201, r_new.text
        run_id = r_new.json()["id"]
        assert mock_start.called

    r_list = auth_client.get("/api/testing/runs")
    assert r_list.status_code == 200 and any(x["id"] == run_id for x in r_list.json())

    r_get = auth_client.get(f"/api/testing/runs/{run_id}")
    assert r_get.status_code == 200 and r_get.json()["id"] == run_id

    # Path traversal blocked on artifacts endpoint
    r_trav = auth_client.get(f"/api/testing/artifacts/{run_id}/..%2Fsecret.txt")
    assert r_trav.status_code in (400, 404)

    # 2. Verify Testing Dashboard HTML loads cleanly in headless Playwright
    with ensure_live_target("http://127.0.0.1:59997") as base_url:
        with sync_playwright() as pw:
            browser = _launch_browser(pw)
            page = browser.new_page()
            bucket = _attach_listeners(page)
            page.goto(f"{base_url}/static/testing.html", wait_until="networkidle")
            assert page.locator("#btn-start-e2e").is_visible()
            assert page.locator("table.responsive-table").is_visible()
            page.click("#ttab-repairs")
            assert not page.locator("#tpanel-repairs").is_hidden()
            page.click("#ttab-logs")
            assert not page.locator("#tpanel-logs").is_hidden()
            assert not bucket["page_errors"], f"Testing UI JS errors: {bucket['page_errors']}"
            browser.close()
