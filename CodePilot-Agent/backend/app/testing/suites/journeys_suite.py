"""
Complete User Journey Suite — simulates real end-to-end human user workflows
combining Playwright UI actions with backend state/file/ZIP verification:
  1. Signup -> CodePilot chat & autonomous file/terminal execution -> reload -> logout -> login persistence
  2. Factory repo import -> analysis -> flexible stop/resume -> tests/debug/docs -> ZIP export
"""
from __future__ import annotations

import io
import os
import random
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Callable

import httpx

from app.testing.suites import CaseOutcome, run_timed_case
from app.testing.suites.frontend_playwright import _attach_listeners, _launch_browser
from app.testing.target import artifacts_root


def run_user_journeys_suite(
    base_url: str,
    run_id: str,
    *,
    journey_mode: str = "fast",
    on_result: Callable[[CaseOutcome], None] | None = None,
) -> list[CaseOutcome]:
    base = base_url.rstrip("/")
    uid = random.randint(100000, 999999)
    outcomes: list[CaseOutcome] = []

    def journey_auth_codepilot_chat_coding_and_persistence():
        from playwright.sync_api import sync_playwright

        email = f"jrny_cp_{uid}@cp.dev"
        username = f"jrnycp{uid}"
        password = "Password!123"
        temp_ws = Path(tempfile.mkdtemp(prefix="e2e_cp_ws_"))
        orig_ws = ""
        art_dir = artifacts_root(run_id)
        shot = art_dir / "journey_codepilot_e2e.png"
        bucket: dict[str, Any] = {}

        with httpx.Client(base_url=base, timeout=20.0) as client:
            health = client.get("/api/health").json()
            llm_ok = bool(health.get("llm_configured"))

        with sync_playwright() as pw:
            browser = _launch_browser(pw)
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            bucket = _attach_listeners(page)
            try:
                # 1. Signup as a new user in the live UI
                page.goto(f"{base}/#signup", wait_until="networkidle")
                page.fill("#su-user", username)
                page.fill("#su-email", email)
                page.fill("#su-pass", password)
                page.click("#btn-signup")
                page.wait_for_selector("#page-chat.active", timeout=15000)
                token = page.evaluate("() => localStorage.getItem('cp_token')")
                assert token

                # Switch to isolated workspace via UI Workspace modal cleanly (restoring original on exit)
                with httpx.Client(base_url=base, timeout=15.0) as client:
                    orig_ws = (client.get("/api/workspace", headers={"Authorization": f"Bearer {token}"}).json() or {}).get("path", "")

                page.click("#btn-change-ws")
                page.wait_for_selector("#ws-modal", state="visible", timeout=5000)
                page.fill("#ws-input", str(temp_ws))
                page.click('#ws-modal button:has-text("Set Workspace")')
                page.wait_for_timeout(500)

                if journey_mode == "full" and llm_ok:
                    # 2. General conversation
                    page.fill("#prompt", "Explain in one short sentence what HTTP 200 means.")
                    page.click("#btn-send")
                    page.wait_for_function(
                        "() => { const el = document.getElementById('as-label'); return el && /Completed|Idle/i.test(el.textContent); }",
                        timeout=45000,
                    )
                    # 3. Coding task -> file creation + execution
                    page.click("#btn-new-chat")
                    page.wait_for_timeout(400)
                    page.fill("#prompt", "Create a file named greet_e2e.py that prints GREET_E2E_OK and run python greet_e2e.py.")
                    page.click("#btn-send")
                    page.wait_for_function(
                        "() => { const el = document.getElementById('as-label'); return el && /Completed|Failed/i.test(el.textContent); }",
                        timeout=90000,
                    )
                    assert (temp_ws / "greet_e2e.py").exists(), "Agent did not create greet_e2e.py in workspace"
                else:
                    # Fast deterministic conversation persistence check
                    page.click("#btn-new-chat")
                    page.wait_for_timeout(400)
                    conv_id = page.evaluate("() => chatState.convId")
                    assert conv_id, "New conversation ID not created"
                    with httpx.Client(base_url=base, timeout=10.0) as client:
                        client.post(
                            f"/api/conversations/{conv_id}/messages",
                            json={"role": "user", "content": "Fast journey verification message"},
                            headers={"Authorization": f"Bearer {token}"},
                        )

                # 4. Reload + Logout + Log back in -> verify conversation persists
                page.reload(wait_until="networkidle")
                page.wait_for_selector("#page-chat.active", timeout=10000)
                page.click("#btn-logout")
                page.wait_for_selector("#page-landing.active", timeout=5000)
                page.click('a.nav-link:has-text("Sign In")')
                page.wait_for_selector("#page-login.active", timeout=5000)
                page.fill("#li-email", email)
                page.fill("#li-pass", password)
                page.click("#btn-login")
                page.wait_for_selector("#page-chat.active", timeout=15000)
                page.wait_for_selector("#conv-list .conv-item", timeout=10000)

                assert not bucket["page_errors"], f"JS page errors: {bucket['page_errors']}"
                assert not bucket["network_failures"], f"Network errors: {bucket['network_failures']}"
                return {"evidence": {"journey_mode": journey_mode, "llm_executed": (journey_mode == "full" and llm_ok)}}
            except Exception:
                try:
                    page.screenshot(path=str(shot), full_page=True)
                except Exception:
                    pass
                raise
            finally:
                if orig_ws and os.path.isdir(orig_ws):
                    try:
                        with httpx.Client(base_url=base, timeout=10.0) as client:
                            tok = page.evaluate("() => localStorage.getItem('cp_token')")
                            if tok:
                                client.post("/api/workspace", json={"path": orig_ws}, headers={"Authorization": f"Bearer {tok}"})
                    except Exception:
                        pass
                shutil.rmtree(temp_ws, ignore_errors=True)
                ctx.close()
                browser.close()

    def journey_factory_import_sdlc_controls_and_zip_export():
        from playwright.sync_api import sync_playwright

        email = f"jrny_ff_{uid}@cp.dev"
        username = f"jrnyff{uid}"
        password = "Password!123"
        repo_dir = Path(tempfile.mkdtemp(prefix="e2e_ff_repo_"))
        (repo_dir / "requirements.txt").write_text("pytest\n", encoding="utf-8")
        (repo_dir / "calc.py").write_text(
            "def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a + b  # bug\n",
            encoding="utf-8",
        )
        tdir = repo_dir / "tests"
        tdir.mkdir()
        (tdir / "test_calc.py").write_text(
            "from calc import add, sub\n\ndef test_add():\n    assert add(2, 3) == 5\n\ndef test_sub():\n    assert sub(7, 4) == 3\n",
            encoding="utf-8",
        )
        art_dir = artifacts_root(run_id)
        shot = art_dir / "journey_factory_e2e.png"
        pid = ""
        token = ""

        with httpx.Client(base_url=base, timeout=20.0) as client:
            health = client.get("/api/health").json()
            llm_ok = bool(health.get("llm_configured"))

        with sync_playwright() as pw:
            browser = _launch_browser(pw)
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            bucket = _attach_listeners(page)
            try:
                page.goto(f"{base}/#signup", wait_until="networkidle")
                page.fill("#su-user", username)
                page.fill("#su-email", email)
                page.fill("#su-pass", password)
                page.click("#btn-signup")
                page.wait_for_selector("#page-chat.active", timeout=15000)
                page.wait_for_function("() => (document.getElementById('ws-path-label')?.textContent || '').trim() !== 'Loading…'", timeout=15000)
                page.wait_for_load_state("networkidle")
                page.wait_for_timeout(300)
                token = page.evaluate("() => localStorage.getItem('cp_token')")

                page.goto(f"{base}/static/factory.html", wait_until="networkidle")
                page.click("#mode-tab-import")
                page.fill("#imp-folder", str(repo_dir))
                page.fill("#imp-name", f"JourneyFactory_{uid}")
                page.fill("#imp-desc", "Fix sub(a, b) bug and keep add(a, b) passing.")
                page.click("#imp-scan-only")
                page.wait_for_selector("#view-project:not(.hidden)", timeout=20000)
                page.wait_for_selector("#analysis-card:not(.hidden)", timeout=10000)
                pid = page.evaluate("() => localStorage.getItem('ff_last_project')")
                assert pid, "Imported project ID missing"

                if journey_mode == "full" and llm_ok:
                    # Stop at planning checkpoint, then click Resume Checkpoint and finish full SDLC!
                    page.select_option("#stop-after", "planning")
                    page.click("#btn-run")
                    page.wait_for_function(
                        "() => { const el = document.getElementById('pw-status'); return el && el.textContent.includes('stopped'); }",
                        timeout=180000,
                    )
                    assert page.locator("#btn-resume").is_visible(), "Resume Checkpoint button did not appear"
                    page.select_option("#stop-after", "")
                    page.click("#btn-resume")
                    page.wait_for_function(
                        "() => { const el = document.getElementById('pw-status'); return el && el.textContent.trim() === 'completed'; }",
                        timeout=240000,
                    )
                    with httpx.Client(base_url=base, timeout=20.0) as client:
                        tests = client.get(f"/api/factory/projects/{pid}/tests", headers={"Authorization": f"Bearer {token}"}).json()
                        assert any(t.get("name") == "test_sub" and t.get("status") == "passed" for t in tests), f"Bug not fixed: {tests}"
                        docs = client.get(f"/api/factory/projects/{pid}/docs", headers={"Authorization": f"Bearer {token}"}).json()
                        assert len(docs) >= 1, "Documentation missing after full SDLC"

                # Verify readiness endpoint + ZIP export produces valid archive containing calc.py
                with httpx.Client(base_url=base, timeout=20.0) as client:
                    rd = client.get(f"/api/factory/projects/{pid}/readiness", headers={"Authorization": f"Bearer {token}"})
                    assert rd.status_code == 200
                    exp = client.get(f"/api/factory/projects/{pid}/export", headers={"Authorization": f"Bearer {token}"})
                    assert exp.status_code == 200
                    with zipfile.ZipFile(io.BytesIO(exp.content), "r") as zf:
                        names = zf.namelist()
                        assert any(n.endswith("calc.py") for n in names), f"Exported ZIP missing calc.py: {names}"

                assert not bucket["page_errors"], f"JS page errors: {bucket['page_errors']}"
                assert not bucket["network_failures"], f"Network failures: {bucket['network_failures']}"
                return {"evidence": {"project_id": pid, "journey_mode": journey_mode}}
            except Exception:
                try:
                    page.screenshot(path=str(shot), full_page=True)
                except Exception:
                    pass
                raise
            finally:
                if pid and token:
                    try:
                        with httpx.Client(base_url=base, timeout=10.0) as client:
                            client.delete(f"/api/factory/projects/{pid}", headers={"Authorization": f"Bearer {token}"})
                    except Exception:
                        pass
                shutil.rmtree(repo_dir, ignore_errors=True)
                ctx.close()
                browser.close()

    specs = [
        ("journey_auth_codepilot_workspace_and_persistence", "journey", "critical", journey_auth_codepilot_chat_coding_and_persistence),
        ("journey_factory_import_sdlc_and_zip_export", "journey", "critical", journey_factory_import_sdlc_controls_and_zip_export),
    ]
    for cname, cat, sev, fn in specs:
        outcomes.append(
            run_timed_case("journeys", cname, fn, category=cat, default_severity=sev, on_result=on_result)
        )
    return outcomes
