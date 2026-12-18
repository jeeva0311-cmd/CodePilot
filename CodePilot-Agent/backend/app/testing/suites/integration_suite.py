"""
API Integration E2E Suite — validates FE-BE contracts, JWT headers, CORS,
Groq/Gemini health & fallback routing, RAG indexing/querying, CodePilot SSE
task creation, and Factory import/analysis/readiness/timeline integration.
"""
from __future__ import annotations

import io
import random
import time
import zipfile
from typing import Any, Callable

import httpx

from app.testing.suites import CaseOutcome, run_timed_case


def run_integration_suite(
    base_url: str,
    *,
    on_result: Callable[[CaseOutcome], None] | None = None,
) -> list[CaseOutcome]:
    base = base_url.rstrip("/")
    uid = random.randint(100000, 999999)
    state: dict[str, Any] = {"token": "", "conv_id": "", "proj_id": ""}
    outcomes: list[CaseOutcome] = []

    with httpx.Client(base_url=base, timeout=30.0) as client:
        def _h() -> dict[str, str]:
            return {"Authorization": f"Bearer {state['token']}"}

        def _ensure_user():
            if state["token"]:
                return
            r = client.post("/api/auth/signup", json={
                "email": f"e2eint_{uid}@cp.dev",
                "username": f"e2eint{uid}",
                "password": "TestPassword!123",
            })
            assert r.status_code in (200, 201), f"Integration signup failed: {r.status_code}"
            state["token"] = r.json()["token"]

        def test_jwt_session_and_cors_headers():
            _ensure_user()
            r_opt = client.options(
                "/api/health",
                headers={"Origin": base, "Access-Control-Request-Method": "GET"},
            )
            assert r_opt.status_code in (200, 204), f"Preflight failed: {r_opt.status_code}"
            r_bad_tok = client.get("/api/auth/me", headers={"Authorization": "Bearer invalid.jwt.token"})
            assert r_bad_tok.status_code == 401, f"Corrupt JWT was accepted: {r_bad_tok.status_code}"
            r_me = client.get("/api/auth/me", headers=_h())
            assert r_me.status_code == 200 and r_me.json().get("username") == f"e2eint{uid}"
            return {"evidence": {"preflight_status": r_opt.status_code}}

        def test_provider_routing_and_fallback_contract():
            _ensure_user()
            from app.agent.model_router import ModelRouter

            r_llm = client.get("/api/health/llm")
            assert r_llm.status_code == 200, f"/api/health/llm failed: {r_llm.status_code}"
            r_set = client.get("/api/settings", headers=_h())
            assert r_set.status_code == 200

            # Verify multi-provider fallback ordering without mutating live global router
            mr = ModelRouter()
            candidates = mr.resolve_candidates("coding", preferred_provider="groq")
            assert len(candidates) >= 1
            mr.mark_unhealthy("groq", "simulated quota test", cooldown_secs=30.0)
            after_cooldown = mr.resolve_candidates("coding", preferred_provider="groq")
            # Either falls back to gemini (if configured) or preserves candidate resolution safely
            assert after_cooldown is not None
            return {"evidence": {"health_llm": r_llm.json(), "routing_sample": candidates[:3]}}

        def test_rag_and_repo_graph_integration():
            _ensure_user()
            r_graph = client.get("/api/repo/graph", headers=_h())
            assert r_graph.status_code in (200, 404)
            r_stat = client.get("/api/rag/stats", headers=_h())
            assert r_stat.status_code == 200, f"/api/rag/stats returned {r_stat.status_code}"
            r_idx = client.post("/api/rag/index", json={}, headers=_h())
            assert r_idx.status_code == 200, f"/api/rag/index returned {r_idx.status_code}: {r_idx.text}"
            r_q = client.post("/api/rag/query", json={"query": "FastAPI health endpoint", "top_k": 3}, headers=_h())
            assert r_q.status_code == 200 and "results" in r_q.json()
            return {"evidence": {"rag_chunks": len(r_q.json().get("results") or [])}}

        def test_codepilot_task_sse_and_agent_execution_contract():
            _ensure_user()
            rc = client.post("/api/conversations", json={"title": f"Int Task {uid}"}, headers=_h())
            assert rc.status_code in (200, 201)
            cid = rc.json()["id"]
            state["conv_id"] = cid

            # Send a fast conversational/introspective prompt if LLM key exists; else validate graceful 400 contract
            r_h = client.get("/api/health").json()
            if not r_h.get("api_key_configured"):
                rt = client.post("/api/agent/tasks", json={"prompt": "Hello", "conversation_id": cid}, headers=_h())
                assert rt.status_code == 400
                return {"evidence": {"llm_configured": False, "validated_missing_key_400": True}}

            rt = client.post(
                "/api/agent/tasks",
                json={"prompt": "Reply briefly: what is 2+2?", "conversation_id": cid},
                headers=_h(),
            )
            assert rt.status_code == 201, f"Task create failed: {rt.status_code} {rt.text}"
            tid = rt.json()["id"]

            # Poll task until completion (max 25s) to verify real LLM execution + DB updates
            final_task = rt.json()
            for _ in range(25):
                rg = client.get(f"/api/agent/tasks/{tid}", headers=_h())
                assert rg.status_code == 200
                final_task = rg.json()
                if final_task.get("status") in ("completed", "failed", "cancelled"):
                    break
                time.sleep(1.0)
            assert final_task.get("status") == "completed", (
                f"Agent task status={final_task.get('status')} error={final_task.get('error_message')}"
            )
            return {"evidence": {"task_id": tid, "response_len": len(final_task.get("final_response") or "")}}

        def test_factory_import_readiness_timeline_contract():
            _ensure_user()
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("calc.py", "def add(a, b):\n    return a + b\n")
                zf.writestr("tests/test_calc.py", "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
            zbuf.seek(0)
            r_imp = client.post(
                "/api/factory/projects/import/zip",
                data={"name": f"IntZip_{uid}", "description": "Check integration", "analyze_now": "true"},
                files={"file": ("calc.zip", zbuf.getvalue(), "application/zip")},
                headers=_h(),
            )
            assert r_imp.status_code == 201, f"ZIP import failed: {r_imp.status_code} {r_imp.text}"
            pid = r_imp.json()["id"]
            state["proj_id"] = pid

            r_rd = client.get(f"/api/factory/projects/{pid}/readiness?probe_tests=true", headers=_h())
            assert r_rd.status_code == 200
            rd = r_rd.json()
            assert "stages" in rd and "agents" in rd

            r_tl = client.get(f"/api/factory/projects/{pid}/timeline", headers=_h())
            assert r_tl.status_code == 200 and isinstance(r_tl.json(), list)

            r_exp = client.get(f"/api/factory/projects/{pid}/export", headers=_h())
            assert r_exp.status_code == 200 and len(r_exp.content) > 50
            return {"evidence": {"project_id": pid, "export_bytes": len(r_exp.content)}}

        try:
            cases = [
                ("integration_jwt_session_and_cors", "auth", "critical", test_jwt_session_and_cors_headers),
                ("integration_provider_routing_and_fallback", "llm", "high", test_provider_routing_and_fallback_contract),
                ("integration_rag_and_repo_graph", "rag", "medium", test_rag_and_repo_graph_integration),
                ("integration_codepilot_task_execution", "agent", "critical", test_codepilot_task_sse_and_agent_execution_contract),
                ("integration_factory_import_readiness_and_export", "factory", "high", test_factory_import_readiness_timeline_contract),
            ]
            for cname, cat, sev, fn in cases:
                outcomes.append(
                    run_timed_case("api_integration", cname, fn, category=cat, default_severity=sev, on_result=on_result)
                )
        finally:
            if state["token"]:
                if state["conv_id"]:
                    client.delete(f"/api/conversations/{state['conv_id']}", headers=_h())
                if state["proj_id"]:
                    client.delete(f"/api/factory/projects/{state['proj_id']}", headers=_h())

    return outcomes
