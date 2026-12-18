"""
Backend E2E Suite — exercises real HTTP endpoints, auth/JWT boundaries,
authorization isolation, DB CRUD/business logic, input validation,
path-traversal protections, and endpoint latency thresholds.
"""
from __future__ import annotations

import io
import random
import zipfile
from typing import Any, Callable

import httpx

from app.testing.suites import CaseOutcome, run_timed_case


def run_backend_suite(
    base_url: str,
    *,
    latency_warn_ms: float = 2000.0,
    on_result: Callable[[CaseOutcome], None] | None = None,
) -> list[CaseOutcome]:
    base = base_url.rstrip("/")
    uid = random.randint(100000, 999999)
    state: dict[str, Any] = {
        "email_a": f"e2ebe_{uid}_a@cp.dev",
        "email_b": f"e2ebe_{uid}_b@cp.dev",
        "user_a": f"e2ebea{uid}",
        "user_b": f"e2ebeb{uid}",
        "password": "TestPassword!123",
        "token_a": "",
        "token_b": "",
        "conv_a": "",
        "proj_a": "",
    }
    outcomes: list[CaseOutcome] = []

    with httpx.Client(base_url=base, timeout=20.0) as client:
        def _h(tok: str) -> dict[str, str]:
            return {"Authorization": f"Bearer {tok}"} if tok else {}

        def test_health_endpoints():
            r1 = client.get("/api/health")
            r2 = client.get("/api/factory/health")
            assert r1.status_code == 200, f"/api/health returned {r1.status_code}: {r1.text}"
            assert r2.status_code == 200, f"/api/factory/health returned {r2.status_code}: {r2.text}"
            d1 = r1.json()
            assert d1.get("status") == "ok", f"Unexpected /api/health payload: {d1}"
            return {"evidence": {"codepilot_health": d1, "factory_health": r2.json()}}

        def test_auth_signup_login_and_rejection():
            r_su = client.post("/api/auth/signup", json={
                "email": state["email_a"],
                "username": state["user_a"],
                "password": state["password"],
            })
            assert r_su.status_code in (200, 201), f"Signup failed: {r_su.status_code} {r_su.text}"
            d_su = r_su.json()
            assert d_su.get("token"), "Signup did not return JWT token"
            state["token_a"] = d_su["token"]

            # Duplicate email must fail with 4xx
            r_dup = client.post("/api/auth/signup", json={
                "email": state["email_a"],
                "username": f"{state['user_a']}_dup",
                "password": state["password"],
            })
            assert 400 <= r_dup.status_code < 500, f"Duplicate signup returned {r_dup.status_code}"

            # Wrong password must fail with 401
            r_bad = client.post("/api/auth/login", json={
                "email": state["email_a"],
                "password": "WrongPassword999",
            })
            assert r_bad.status_code == 401, f"Bad login returned {r_bad.status_code}"

            # Valid login + /api/auth/me
            r_li = client.post("/api/auth/login", json={
                "email": state["email_a"],
                "password": state["password"],
            })
            assert r_li.status_code == 200, f"Login failed: {r_li.status_code} {r_li.text}"
            state["token_a"] = r_li.json()["token"]

            r_me = client.get("/api/auth/me", headers=_h(state["token_a"]))
            assert r_me.status_code == 200 and r_me.json().get("email") == state["email_a"]

            # Unauthenticated access rejected
            assert client.get("/api/conversations").status_code == 401
            assert client.get("/api/factory/projects").status_code == 401
            return {"evidence": {"user": state["user_a"]}}

        def test_conversations_crud_and_user_isolation():
            r_sub = client.post("/api/auth/signup", json={
                "email": state["email_b"],
                "username": state["user_b"],
                "password": state["password"],
            })
            assert r_sub.status_code in (200, 201)
            state["token_b"] = r_sub.json()["token"]

            r_c = client.post("/api/conversations", json={"title": f"E2E Conv {uid}"}, headers=_h(state["token_a"]))
            assert r_c.status_code in (200, 201), f"Create conv failed: {r_c.status_code}"
            cid = r_c.json()["id"]
            state["conv_a"] = cid

            r_m = client.post(
                f"/api/conversations/{cid}/messages",
                json={"role": "user", "content": "Hello persistence"},
                headers=_h(state["token_a"]),
            )
            assert r_m.status_code in (200, 201), f"Add message failed: {r_m.status_code}"

            r_get = client.get(f"/api/conversations/{cid}", headers=_h(state["token_a"]))
            assert r_get.status_code == 200
            msgs = r_get.json().get("messages") or []
            assert any(m.get("content") == "Hello persistence" for m in msgs), "Persisted message missing"

            # User B must not access User A's conversation
            r_iso = client.get(f"/api/conversations/{cid}", headers=_h(state["token_b"]))
            assert r_iso.status_code in (403, 404), f"Cross-user isolation breached: {r_iso.status_code}"

            # 404 on unknown conversation
            assert client.get("/api/conversations/nonexistent-conv-id", headers=_h(state["token_a"])).status_code == 404
            return {"evidence": {"conversation_id": cid}}

        def test_settings_and_workspace_validation():
            r_ws = client.get("/api/workspace", headers=_h(state["token_a"]))
            assert r_ws.status_code == 200 and r_ws.json().get("path")

            r_bad_ws = client.post(
                "/api/workspace",
                json={"path": r"Z:\this\path\definitely\does\not\exist_99999"},
                headers=_h(state["token_a"]),
            )
            assert r_bad_ws.status_code == 400, f"Invalid workspace allowed: {r_bad_ws.status_code}"

            # Settings must not persist raw API keys
            r_key = client.post(
                "/api/settings",
                json={"key": "OPENAI_API_KEY", "value": "secret-should-not-save"},
                headers=_h(state["token_a"]),
            )
            assert r_key.status_code in (200, 400)
            r_set = client.get("/api/settings", headers=_h(state["token_a"]))
            assert r_set.status_code == 200
            assert "secret-should-not-save" not in r_set.text
            return {"evidence": {"workspace": r_ws.json().get("path")}}

        def test_factory_projects_validation_and_zip_security():
            # Empty fields rejected
            r_empty = client.post(
                "/api/factory/projects",
                json={"name": "", "description": ""},
                headers=_h(state["token_a"]),
            )
            assert r_empty.status_code in (400, 422)

            # Malicious zip-slip upload rejected cleanly
            bad_buf = io.BytesIO()
            with zipfile.ZipFile(bad_buf, "w") as zf:
                zf.writestr("../../evil.txt", "pwn")
            bad_buf.seek(0)
            r_zbad = client.post(
                "/api/factory/projects/import/zip",
                data={"name": "BadZip", "description": "test", "analyze_now": "false"},
                files={"file": ("evil.zip", bad_buf.getvalue(), "application/zip")},
                headers=_h(state["token_a"]),
            )
            assert r_zbad.status_code == 400, f"Zip-slip upload was not rejected: {r_zbad.status_code}"

            # Safe project creation + DB + isolation + readiness check
            r_p = client.post(
                "/api/factory/projects",
                json={"name": f"E2E Backend Proj {uid}", "description": "Build CLI calc with pytest"},
                headers=_h(state["token_a"]),
            )
            assert r_p.status_code == 201, f"Factory create failed: {r_p.status_code} {r_p.text}"
            pid = r_p.json()["id"]
            state["proj_a"] = pid

            assert client.get(f"/api/factory/projects/{pid}", headers=_h(state["token_b"])).status_code in (403, 404)
            r_rd = client.get(f"/api/factory/projects/{pid}/readiness?probe_tests=false", headers=_h(state["token_a"]))
            assert r_rd.status_code == 200 and "requirements" in r_rd.json().get("planned_execute", [])
            return {"evidence": {"project_id": pid}}

        def test_api_latency_and_cleanup():
            # Probe core read endpoints under latency SLA and clean up test records
            timings: dict[str, float] = {}
            for ep in ("/api/health", "/api/conversations", "/api/factory/projects", "/api/settings"):
                r = client.get(ep, headers=_h(state["token_a"]))
                assert r.status_code == 200, f"{ep} returned {r.status_code}"
                ms = r.elapsed.total_seconds() * 1000.0
                timings[ep] = round(ms, 2)
                assert ms < latency_warn_ms, f"Slow response on {ep}: {ms:.1f}ms >= {latency_warn_ms}ms"

            if state["conv_a"]:
                client.delete(f"/api/conversations/{state['conv_a']}", headers=_h(state["token_a"]))
            if state["proj_a"]:
                client.delete(f"/api/factory/projects/{state['proj_a']}", headers=_h(state["token_a"]))
            return {"evidence": {"latencies_ms": timings}}

        cases = [
            ("backend_health_endpoints", "health", "critical", test_health_endpoints),
            ("backend_auth_jwt_and_unauth_guards", "auth", "critical", test_auth_signup_login_and_rejection),
            ("backend_conversations_crud_and_isolation", "security", "high", test_conversations_crud_and_user_isolation),
            ("backend_workspace_and_settings_validation", "validation", "high", test_settings_and_workspace_validation),
            ("backend_factory_validation_and_zip_slip_guard", "security", "critical", test_factory_projects_validation_and_zip_security),
            ("backend_api_latency_and_cleanup", "performance", "medium", test_api_latency_and_cleanup),
        ]
        for cname, cat, sev, fn in cases:
            outcomes.append(
                run_timed_case("backend", cname, fn, category=cat, default_severity=sev, on_result=on_result)
            )

    return outcomes
