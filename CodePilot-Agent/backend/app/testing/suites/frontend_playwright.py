"""
Playwright Interactive Frontend Suite — exercises actual UI elements, forms,
navigation, modals, file uploads, CodePilot & Factory views, responsive layout,
console/JS error listeners, network failures, and failure screenshot capture.
"""
from __future__ import annotations

import io
import os
import random
import zipfile
from pathlib import Path
from typing import Any, Callable

from app.testing.suites import CaseOutcome, run_timed_case
from app.testing.target import artifacts_root


def _launch_browser(pw):
    """Launch headless Chromium using installed MS Edge channel, falling back to Chromium."""
    try:
        return pw.chromium.launch(channel="msedge", headless=True, args=["--no-sandbox"])
    except Exception:
        return pw.chromium.launch(headless=True, args=["--no-sandbox"])


def _attach_listeners(page):
    bucket = {
        "page_errors": [],
        "console_errors": [],
        "network_failures": [],
    }

    def on_pageerror(err):
        bucket["page_errors"].append(str(err))

    def on_console(msg):
        if msg.type == "error":
            txt = msg.text or ""
            if "favicon.ico" not in txt.lower():
                bucket["console_errors"].append(txt[:400])

    def on_requestfailed(req):
        reason = str(req.failure or "request failed")
        url = req.url or ""
        # Ignore external Google Fonts CDN aborts on offline/fast navigation
        if "fonts.gstatic.com" in url or "fonts.googleapis.com" in url:
            return
        bucket["network_failures"].append({
            "url": url,
            "method": req.method,
            "reason": reason,
            "status": 0,
        })

    def on_response(resp):
        if resp.status >= 500:
            bucket["network_failures"].append({
                "url": resp.url,
                "method": resp.request.method,
                "status": resp.status,
                "reason": resp.status_text or f"HTTP {resp.status}",
            })

    page.on("pageerror", on_pageerror)
    page.on("console", on_console)
    page.on("requestfailed", on_requestfailed)
    page.on("response", on_response)
    return bucket


def _check_responsive_layout(page, label: str) -> list[dict[str, Any]]:
    issues = page.evaluate("""(lbl) => {
      const probs = [];
      const doc = document.documentElement;
      if (doc.scrollWidth > doc.clientWidth + 4) {
        probs.push({ viewport: lbl, issue: `Horizontal overflow: scrollWidth=${doc.scrollWidth} > clientWidth=${doc.clientWidth}` });
      }
      document.querySelectorAll('button, input:not([type="hidden"]), select, textarea, a.btn-hero').forEach(el => {
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return;
        if (el.closest('[hidden], .hidden, .page:not(.active), #settings-overlay:not(.open), #ws-modal:not(.open)')) return;
        if (el.offsetParent === null && style.position !== 'fixed') return;
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) {
          probs.push({ viewport: lbl, issue: `Zero-size visible interactive control: ${el.id || el.tagName}` });
        }
      });
      return probs;
    }""", label)
    return list(issues or [])


def _run_pw_case(
    run_id: str,
    name: str,
    category: str,
    severity: str,
    base_url: str,
    fn: Callable[[Any, dict], dict[str, Any] | None],
    on_result: Callable[[CaseOutcome], None] | None = None,
) -> CaseOutcome:
    from playwright.sync_api import sync_playwright

    art_dir = artifacts_root(run_id)
    shot_file = art_dir / f"{name}.png"
    bucket_holder: dict[str, Any] = {}

    def _wrapped():
        with sync_playwright() as pw:
            browser = _launch_browser(pw)
            ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            bucket = _attach_listeners(page)
            bucket_holder["bucket"] = bucket
            bucket_holder["page"] = page
            try:
                res = fn(page, bucket) or {}
                if bucket["page_errors"] or bucket["console_errors"] or bucket["network_failures"]:
                    try:
                        page.screenshot(path=str(shot_file), full_page=True)
                    except Exception:
                        pass
                    return {
                        "status": "failed",
                        "severity": "high",
                        "error_message": "; ".join(
                            bucket["page_errors"]
                            or bucket["console_errors"]
                            or [f"Network {n['status']} on {n['url']}" for n in bucket["network_failures"]]
                        )[:600],
                        "console_errors": bucket["page_errors"] + bucket["console_errors"],
                        "network_failures": bucket["network_failures"],
                        "layout_issues": res.get("layout_issues") or [],
                        "screenshot_path": shot_file.name if shot_file.exists() else "",
                        "evidence": res.get("evidence") or {},
                    }
                if res.get("layout_issues"):
                    try:
                        page.screenshot(path=str(shot_file), full_page=True)
                    except Exception:
                        pass
                    return {
                        "status": "failed",
                        "severity": "medium",
                        "error_message": f"Layout issue: {res['layout_issues'][0]}",
                        "layout_issues": res["layout_issues"],
                        "screenshot_path": shot_file.name if shot_file.exists() else "",
                        "evidence": res.get("evidence") or {},
                    }
                return res
            except Exception:
                try:
                    page.screenshot(path=str(shot_file), full_page=True)
                except Exception:
                    pass
                raise
            finally:
                try:
                    ctx.close()
                    browser.close()
                except Exception:
                    pass

    outcome = run_timed_case("frontend", name, _wrapped, category=category, default_severity=severity)
    if outcome.status != "passed" and shot_file.exists() and not outcome.screenshot_path:
        outcome.screenshot_path = shot_file.name
    if outcome.status != "passed" and "bucket" in bucket_holder:
        b = bucket_holder["bucket"]
        if not outcome.console_errors:
            outcome.console_errors = b["page_errors"] + b["console_errors"]
        if not outcome.network_failures:
            outcome.network_failures = b["network_failures"]
    if on_result:
        on_result(outcome)
    return outcome


def run_frontend_suite(
    base_url: str,
    run_id: str,
    *,
    on_result: Callable[[CaseOutcome], None] | None = None,
) -> list[CaseOutcome]:
    base = base_url.rstrip("/")
    uid = random.randint(100000, 999999)
    creds = {
        "name": f"PW User {uid}",
        "username": f"pwuser{uid}",
        "email": f"pwuser_{uid}@cp.dev",
        "password": "Password!123",
    }
    outcomes: list[CaseOutcome] = []

    def case_landing_about_responsive(page, _bucket):
        page.goto(base, wait_until="networkidle")
        assert page.locator("#page-landing.active").count() == 1, "Landing page did not render active"
        layout = _check_responsive_layout(page, "desktop_1280x800_landing")
        page.click('a.nav-link:has-text("About")')
        page.wait_for_selector("#page-about.active", timeout=5000)
        layout.extend(_check_responsive_layout(page, "desktop_1280x800_about"))
        page.set_viewport_size({"width": 390, "height": 844})
        layout.extend(_check_responsive_layout(page, "mobile_390x844_about"))
        page.set_viewport_size({"width": 1280, "height": 800})
        return {"layout_issues": layout, "evidence": {"viewports_checked": ["1280x800", "390x844"]}}

    def case_signup_refresh_and_login(page, _bucket):
        page.goto(f"{base}/#signup", wait_until="networkidle")
        page.fill("#su-name", creds["name"])
        page.fill("#su-user", creds["username"])
        page.fill("#su-email", creds["email"])
        page.fill("#su-pass", creds["password"])
        page.click("#btn-signup")
        page.wait_for_selector("#page-chat.active", timeout=15000)
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)

        # Reload verifies JWT persistence across browser refresh
        page.reload(wait_until="networkidle")
        page.wait_for_selector("#page-chat.active", timeout=10000)
        tok = page.evaluate("() => localStorage.getItem('cp_token')")
        assert tok, "JWT missing after page reload"

        # Logout via UI button and log back in via UI form
        page.click("#btn-logout")
        page.wait_for_selector("#page-landing.active", timeout=5000)
        page.click('a.nav-link:has-text("Sign In")')
        page.wait_for_selector("#page-login.active", timeout=5000)
        page.fill("#li-email", creds["email"])
        page.fill("#li-pass", creds["password"])
        page.click("#btn-login")
        page.wait_for_selector("#page-chat.active", timeout=15000)
        page.wait_for_function("() => (document.getElementById('ws-path-label')?.textContent || '').trim() !== 'Loading…'", timeout=15000)
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(400)
        layout = _check_responsive_layout(page, "desktop_1280x800_chat")
        return {"layout_issues": layout, "evidence": {"user": creds["username"]}}

    def case_codepilot_modals_and_workspace_tabs(page, _bucket):
        page.goto(base, wait_until="networkidle")
        # Ensure logged in via login form
        page.click('a.nav-link:has-text("Sign In")')
        page.wait_for_selector("#page-login.active", timeout=5000)
        page.fill("#li-email", creds["email"])
        page.fill("#li-pass", creds["password"])
        page.click("#btn-login")
        page.wait_for_selector("#page-chat.active", timeout=15000)

        # Settings modal + provider tabs
        page.click('button:has-text("Settings")')
        page.wait_for_selector("#settings-overlay", state="visible", timeout=5000)
        page.click('[data-prov="gemini"]')
        assert page.locator('.prov-panel[data-panel="gemini"]').is_visible()
        page.click('[data-prov="groq"]')
        page.click(".sm-close")

        # Workspace modal open + cancel
        page.click("#btn-change-ws")
        page.wait_for_selector("#ws-modal", state="visible", timeout=5000)
        assert page.locator("#ws-input").is_visible()
        page.click('#ws-modal button:has-text("Cancel")')

        # Right panel tabs & Explorer tree
        for tab in ("plan", "tools", "terminal", "changes", "explorer"):
            page.click(f'.r-tab[data-tab="{tab}"]')
            assert page.locator(f'.r-pane[data-pane="{tab}"].show').count() == 1
        page.wait_for_timeout(600)
        return {"evidence": {"tabs_verified": ["plan", "tools", "terminal", "changes", "explorer"]}}

    def case_factory_tabs_zip_upload_and_dialogs(page, _bucket):
        # Authenticate first via login, then interact with Factory UI directly
        page.goto(f"{base}/#login", wait_until="networkidle")
        page.fill("#li-email", creds["email"])
        page.fill("#li-pass", creds["password"])
        page.click("#btn-login")
        page.wait_for_selector("#page-chat.active", timeout=15000)
        page.wait_for_function("() => (document.getElementById('ws-path-label')?.textContent || '').trim() !== 'Loading…'", timeout=15000)
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(400)

        page.goto(f"{base}/static/factory.html", wait_until="networkidle")
        page.wait_for_selector("#mode-tab-import", timeout=10000)
        page.click("#mode-tab-import")
        page.wait_for_selector("#panel-import:not([hidden])", timeout=5000)

        # Real ZIP file upload via Playwright set_input_files
        page.click("#imp-src-zip")
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as zf:
            zf.writestr("sample_app.py", "def greet():\n    return 'hello'\n")
            zf.writestr("requirements.txt", "pytest\n")
        zip_path = artifacts_root(run_id) / "pw_sample_upload.zip"
        zip_path.write_bytes(zbuf.getvalue())

        try:
            page.set_input_files("#imp-zip", str(zip_path))
            page.fill("#imp-name", f"PW_Zip_{uid}")
            page.click("#imp-scan-only")
            page.wait_for_selector("#view-project:not(.hidden)", timeout=20000)
            page.wait_for_selector("#files-list .file-item", timeout=15000)
            page.wait_for_selector("#agent-select-grid .ag-chk", timeout=15000)

            # Verify flexible agent selection controls & file inspector <dialog>
            chk_cnt = page.locator("#agent-select-grid .ag-chk").count()
            assert chk_cnt >= 8, f"Expected >=8 selectable agents, found {chk_cnt}"

            page.click("#files-list .file-item >> nth=0")
            page.wait_for_selector("#file-dialog[open]", timeout=5000)
            page.click("#ftab-history")
            assert page.locator("#fpanel-history").is_visible()
            page.click('#file-dialog button:has-text("Close")')

            layout = _check_responsive_layout(page, "desktop_1280x800_factory")
            return {"layout_issues": layout, "evidence": {"selectable_agents": chk_cnt}}
        finally:
            try:
                pid = page.evaluate("() => localStorage.getItem('ff_last_project')")
                tok = page.evaluate("() => localStorage.getItem('cp_token')")
                if pid and tok:
                    page.evaluate(
                        "async ([p, t]) => { await fetch('/api/factory/projects/' + p, { method: 'DELETE', headers: { Authorization: 'Bearer ' + t } }); }",
                        [pid, tok],
                    )
            except Exception:
                pass
            if zip_path.exists():
                zip_path.unlink(missing_ok=True)

    specs = [
        ("frontend_landing_about_responsive_layout", "layout", "medium", case_landing_about_responsive),
        ("frontend_signup_refresh_logout_login", "auth", "critical", case_signup_refresh_and_login),
        ("frontend_codepilot_modals_and_tabs", "ui", "high", case_codepilot_modals_and_workspace_tabs),
        ("frontend_factory_zip_upload_dialog_and_agents", "factory_ui", "high", case_factory_tabs_zip_upload_and_dialogs),
    ]
    for cname, cat, sev, fn in specs:
        outcomes.append(_run_pw_case(run_id, cname, cat, sev, base, fn, on_result=on_result))
    return outcomes
