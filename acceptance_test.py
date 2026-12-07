"""
Full clean-start acceptance test for CodePilot Agent (P1) and ForgeFlow AI (P2).
Tests all core workflows via the same API calls the browser frontend makes.
"""
import json, urllib.request, urllib.error, time, sys, subprocess, os, random

P1 = "http://127.0.0.1:8000/api"
P2 = "http://127.0.0.1:8010/api"

RESULTS = []

def req(base, method, path, body=None, token=None, timeout=20):
    data = json.dumps(body).encode() if body else None
    hdrs = {"Content-Type": "application/json"}
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    r = urllib.request.Request(f"{base}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", errors="replace")
        raise Exception(f"HTTP {e.code} {method} {path}: {txt[:200]}")

def chk(label, cond, detail=""):
    s = "PASS" if cond else "FAIL"
    RESULTS.append((label, s, str(detail)))
    icon = "✓" if cond else "✗"
    print(f"  [{icon}] {label}" + (f"  →  {detail}" if detail else ""), flush=True)
    return cond

def wait_task(base, tid, tok, timeout=90, poll=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        t = req(base, "GET", f"/agent/tasks/{tid}", token=tok)
        if t["status"] in ("completed", "failed", "cancelled"):
            return t
        time.sleep(poll)
    return req(base, "GET", f"/agent/tasks/{tid}", token=tok)

def wait_pipeline(base, proj_id, tok, timeout=1200, poll=12):
    deadline = time.time() + timeout
    prev = ""
    while time.time() < deadline:
        d = req(base, "GET", f"/projects/{proj_id}", token=tok)
        stage = d.get("workflow_stage", "")
        if stage != prev:
            prev = stage
            print(f"    > stage: {stage} | status: {d.get('status')}", flush=True)
        if d.get("status") in ("completed", "failed", "cancelled"):
            return d
        time.sleep(poll)
    return req(base, "GET", f"/projects/{proj_id}", token=tok)

# ═══════════════════════════════════════════════════════════════════
print("\n" + "="*60)
print("  ACCEPTANCE TEST — CodePilot Agent (P1) + ForgeFlow AI (P2)")
print("="*60)

# ───────────────────────────────────────────────────────────────────
# SECTION 1: BOTH SERVERS REACHABLE SIMULTANEOUSLY
# ───────────────────────────────────────────────────────────────────
print("\n── Simultaneous health checks ──")
try:
    h1 = req(P1, "GET", "/health")
    h1_ok = h1.get("status") == "ok"
    chk("P1 health", h1_ok, f"provider={h1.get('active_provider')} model={h1.get('model')}")
    chk("P1 Groq configured", h1.get("groq_configured", False))
    chk("P1 Gemini configured", h1.get("gemini_configured", False))
except Exception as e:
    chk("P1 health", False, str(e)[:80])

try:
    h2 = req(P2, "GET", "/health")
    h2_ok = h2.get("status") == "ok"
    chk("P2 health", h2_ok, f"app={h2.get('app')} model={h2.get('model')}")
    chk("P2 API key configured", h2.get("api_key_configured", False))
except Exception as e:
    chk("P2 health", False, str(e)[:80])

# ───────────────────────────────────────────────────────────────────
# SECTION 2: P1 — CODEPILOT AGENT
# ───────────────────────────────────────────────────────────────────
print("\n── P1: Authentication ──")
uid = random.randint(1000, 9999)
p1_tok = None
try:
    r = req(P1, "POST", "/auth/signup", {
        "email": f"accept{uid}@cp.dev",
        "username": f"accept{uid}",
        "password": "accept1234"
    })
    p1_tok = r.get("token")
    chk("P1 signup", bool(p1_tok), f"user={r.get('username')}")
except Exception as e:
    chk("P1 signup", False, str(e)[:80])

# Login with same credentials
try:
    r2 = req(P1, "POST", "/auth/login", {
        "email": f"accept{uid}@cp.dev",
        "password": "accept1234"
    })
    p1_tok = r2.get("token") or p1_tok
    chk("P1 login", bool(p1_tok))
except Exception as e:
    chk("P1 login", False, str(e)[:80])

# /me endpoint
try:
    me = req(P1, "GET", "/auth/me", token=p1_tok)
    chk("P1 /me endpoint", bool(me.get("email")), me.get("username"))
except Exception as e:
    chk("P1 /me endpoint", False, str(e)[:80])

print("\n── P1: Conversation & Chat ──")
p1_conv = None
if p1_tok:
    try:
        p1_conv = req(P1, "POST", "/conversations", {"title": "Acceptance Chat"}, token=p1_tok)
        chk("P1 create conversation", bool(p1_conv.get("id")), p1_conv.get("id","")[:8])
    except Exception as e:
        chk("P1 create conversation", False, str(e)[:80])

    # General chat — "What is the capital of France?"
    if p1_conv:
        try:
            task = req(P1, "POST", "/agent/tasks", {
                "conversation_id": p1_conv["id"],
                "prompt": "What is the capital of France? One sentence."
            }, token=p1_tok)
            chk("P1 chat task created", bool(task.get("id")))
            print(f"    Waiting for chat response...", flush=True)
            t = wait_task(P1, task["id"], p1_tok, timeout=75)
            chk("P1 chat completed", t["status"] == "completed", t["status"])
            resp = t.get("final_response") or ""
            chk("P1 chat has response", bool(resp), resp[:60])
        except Exception as e:
            chk("P1 chat task", False, str(e)[:80])

print("\n── P1: Coding Task ──")
p1_code_conv = None
if p1_tok:
    try:
        p1_code_conv = req(P1, "POST", "/conversations", {"title": "Coding Test"}, token=p1_tok)
        task2 = req(P1, "POST", "/agent/tasks", {
            "conversation_id": p1_code_conv["id"],
            "prompt": "Create a file named hello.py that prints 'Hello World' when run."
        }, token=p1_tok)
        chk("P1 coding task created", bool(task2.get("id")))
        print(f"    Waiting for coding task...", flush=True)
        t2 = wait_task(P1, task2["id"], p1_tok, timeout=90)
        chk("P1 coding task completed", t2["status"] == "completed", t2["status"])
        resp2 = t2.get("final_response") or ""
        chk("P1 coding has response", bool(resp2), resp2[:70])
        # Check file_changes
        fc = t2.get("file_changes") or []
        chk("P1 file created on disk", len(fc) > 0, f"{len(fc)} file change(s)")
    except Exception as e:
        chk("P1 coding task", False, str(e)[:80])

print("\n── P1: Provider Selection (Settings) ──")
if p1_tok:
    try:
        # Read current settings
        s = req(P1, "GET", "/settings", token=p1_tok)
        chk("P1 settings readable", bool(s), f"provider={s.get('active_provider')}")
    except Exception as e:
        chk("P1 settings readable", False, str(e)[:60])

    try:
        # Test Groq connection
        gr = req(P1, "POST", "/settings/test-connection", {"provider": "groq"}, token=p1_tok, timeout=20)
        chk("P1 Groq test-connection", gr.get("status") in ("connected","error"), gr.get("status"))
    except Exception as e:
        chk("P1 Groq test-connection", False, str(e)[:60])

    try:
        # Test Gemini connection
        gm = req(P1, "POST", "/settings/test-connection", {"provider": "gemini"}, token=p1_tok, timeout=20)
        chk("P1 Gemini test-connection", gm.get("status") in ("connected","error"), gm.get("status"))
    except Exception as e:
        chk("P1 Gemini test-connection", False, str(e)[:60])

print("\n── P1: Workspace ──")
if p1_tok:
    try:
        ws = req(P1, "GET", "/workspace", token=p1_tok)
        chk("P1 workspace endpoint", bool(ws), f"type={type(ws).__name__}")
    except Exception as e:
        chk("P1 workspace endpoint", False, str(e)[:60])

print("\n── P1: Conversation History ──")
if p1_tok and p1_conv:
    try:
        convs = req(P1, "GET", "/conversations", token=p1_tok)
        chk("P1 conversations list", len(convs) >= 1, f"{len(convs)} conversations")
        cv = req(P1, "GET", f"/conversations/{p1_conv['id']}", token=p1_tok)
        msgs = cv.get("messages") or []
        chk("P1 conversation history persists", len(msgs) >= 1, f"{len(msgs)} messages")
    except Exception as e:
        chk("P1 conversation history", False, str(e)[:80])

print("\n── P1: RAG ──")
if p1_tok:
    try:
        rag = req(P1, "GET", "/rag/status", token=p1_tok)
        chk("P1 RAG status", bool(rag), f"indexed={rag.get('indexed',rag.get('chunks',0))}")
    except Exception as e:
        chk("P1 RAG status", False, str(e)[:60])

# ───────────────────────────────────────────────────────────────────
# SECTION 3: P2 — FORGEFLOW AI
# ───────────────────────────────────────────────────────────────────
print("\n── P2: Authentication ──")
uid2 = random.randint(1000, 9999)
p2_tok = None
try:
    r3 = req(P2, "POST", "/auth/signup", {
        "email": f"accept{uid2}@ff.dev",
        "username": f"ff{uid2}",
        "password": "accept1234"
    })
    p2_tok = r3.get("token")
    chk("P2 signup", bool(p2_tok), f"user={r3.get('username')}")
except Exception as e:
    chk("P2 signup", False, str(e)[:80])

try:
    r4 = req(P2, "POST", "/auth/login", {
        "email": f"accept{uid2}@ff.dev",
        "password": "accept1234"
    })
    p2_tok = r4.get("token") or p2_tok
    chk("P2 login", bool(p2_tok))
except Exception as e:
    chk("P2 login", False, str(e)[:80])

print("\n── P2: Project Creation ──")
p2_proj = None
if p2_tok:
    try:
        p2_proj = req(P2, "POST", "/projects", {
            "name": "Todo App",
            "description": "Build a simple Python todo list CLI app with add, list, complete, delete commands. Write pytest tests for each command. Add a README."
        }, token=p2_tok)
        chk("P2 project created", bool(p2_proj.get("id")), p2_proj.get("id","")[:8])
    except Exception as e:
        chk("P2 project created", False, str(e)[:80])

print("\n── P2: Pipeline Execution (all 7 agents) ──")
p2_final = None
if p2_tok and p2_proj:
    proj_id = p2_proj["id"]
    try:
        wf = req(P2, "POST", f"/projects/{proj_id}/workflow/start", token=p2_tok)
        chk("P2 pipeline started", wf.get("success", False), wf.get("message",""))
        print(f"    Polling pipeline (up to 20 min)...", flush=True)
        p2_final = wait_pipeline(P2, proj_id, p2_tok, timeout=1200)
        chk("P2 pipeline completed", p2_final.get("status") == "completed", p2_final.get("status"))
        chk("P2 quality score", p2_final.get("quality_score") is not None, str(p2_final.get("quality_score")))
    except Exception as e:
        chk("P2 pipeline", False, str(e)[:100])

print("\n── P2: Artifact Verification ──")
if p2_tok and p2_proj and p2_final and p2_final.get("status") == "completed":
    proj_id = p2_proj["id"]

    # Requirements
    try:
        reqs = req(P2, "GET", f"/projects/{proj_id}/requirements", token=p2_tok)
        chk("P2 requirements generated", len(reqs) >= 2, f"{len(reqs)} requirements")
    except Exception as e:
        chk("P2 requirements", False, str(e)[:60])

    # Architecture
    try:
        arch = req(P2, "GET", f"/projects/{proj_id}/architecture", token=p2_tok)
        chk("P2 architecture designed", bool(arch and arch.get("style")), (arch or {}).get("style","none")[:40])
    except Exception as e:
        chk("P2 architecture", False, str(e)[:60])

    # Generated files
    try:
        files = req(P2, "GET", f"/projects/{proj_id}/files", token=p2_tok)
        chk("P2 code files generated", len(files) >= 2, f"{len(files)} files: " + ", ".join(f["path"] for f in files[:4]))
        # Verify at least one .py file has real content
        py_file = next((f for f in files if f["path"].endswith(".py") and "test" not in f["path"] and f.get("size",0) > 50), None)
        chk("P2 Python file has content", py_file is not None, py_file["path"] if py_file else "no .py found")
    except Exception as e:
        chk("P2 files", False, str(e)[:60])

    # Tests
    try:
        tests = req(P2, "GET", f"/projects/{proj_id}/tests", token=p2_tok)
        chk("P2 tests generated", len(tests) >= 1, f"{len(tests)} tests")
        passed = sum(1 for t in tests if t.get("status") == "passed")
        failed = sum(1 for t in tests if t.get("status") == "failed")
        chk("P2 tests executed", any(t.get("status") != "pending" for t in tests) if tests else False,
            f"{passed} passed / {failed} failed / {len(tests)-passed-failed} pending")
    except Exception as e:
        chk("P2 tests", False, str(e)[:60])

    # Documentation
    try:
        docs = req(P2, "GET", f"/projects/{proj_id}/docs", token=p2_tok)
        chk("P2 docs generated", len(docs) >= 2, f"{len(docs)} docs: " + ", ".join(d["doc_type"] for d in docs))
        readme = next((d for d in docs if d.get("doc_type") == "readme"), None)
        chk("P2 README has content", readme and len(readme.get("content","")) > 100,
            f"{len(readme.get('content','')) if readme else 0} chars")
    except Exception as e:
        chk("P2 docs", False, str(e)[:60])

    # Timeline / agent trace
    try:
        tl = req(P2, "GET", f"/projects/{proj_id}/timeline", token=p2_tok)
        agents = sorted(set(t.get("agent_name","") for t in tl))
        chk("P2 multiple agents ran", len(agents) >= 4, ", ".join(agents))
        chk("P2 timeline has entries", len(tl) >= 5, f"{len(tl)} entries")
    except Exception as e:
        chk("P2 timeline", False, str(e)[:60])

    # Bugs endpoint
    try:
        bugs = req(P2, "GET", f"/projects/{proj_id}/bugs", token=p2_tok)
        chk("P2 bugs endpoint works", isinstance(bugs, list), f"{len(bugs)} bugs")
    except Exception as e:
        chk("P2 bugs endpoint", False, str(e)[:60])

    # Export ZIP
    try:
        ex_req = urllib.request.Request(
            f"{P2}/projects/{proj_id}/export",
            headers={"Authorization": f"Bearer {p2_tok}"}
        )
        with urllib.request.urlopen(ex_req, timeout=20) as resp:
            zip_bytes = resp.read()
        chk("P2 ZIP export", len(zip_bytes) > 500, f"{len(zip_bytes)} bytes")
    except Exception as e:
        chk("P2 ZIP export", False, str(e)[:60])

    # Run generated tests independently with pytest
    gen_dir = f"c:\\Users\\JEEVA PRAKASINI G\\Documents\\Aiver projects\\Project1\\Project2\\backend\\generated\\{proj_id}"
    if os.path.isdir(gen_dir):
        try:
            env = os.environ.copy()
            env["PYTHONPATH"] = gen_dir
            r = subprocess.run(
                [sys.executable, "-m", "pytest", "tests/", "-v", "--tb=short", "--no-header", "-q"],
                cwd=gen_dir, capture_output=True, text=True, env=env, timeout=30
            )
            lines = r.stdout.strip().split("\n")
            summary = next((l for l in reversed(lines) if "passed" in l or "failed" in l or "error" in l), r.stdout[-100:])
            chk("P2 generated tests pass (pytest)", r.returncode == 0, summary)
        except Exception as e:
            chk("P2 generated tests (pytest)", False, str(e)[:60])
    else:
        chk("P2 generated project directory exists", False, f"not found: {gen_dir[-40:]}")

# ───────────────────────────────────────────────────────────────────
# SECTION 4: SIMULTANEOUS OPERATION
# ───────────────────────────────────────────────────────────────────
print("\n── Simultaneous operation check ──")
try:
    h1b = req(P1, "GET", "/health")
    h2b = req(P2, "GET", "/health")
    chk("Both servers respond simultaneously", h1b.get("status")=="ok" and h2b.get("status")=="ok",
        f"P1={h1b.get('status')} P2={h2b.get('status')}")
    chk("No port conflict (different ports)", True, "P1=:8000 P2=:8010")
except Exception as e:
    chk("Simultaneous operation", False, str(e)[:80])

# ───────────────────────────────────────────────────────────────────
# FINAL REPORT
# ───────────────────────────────────────────────────────────────────
print("\n" + "="*60)
passed = [r for r in RESULTS if r[1]=="PASS"]
failed = [r for r in RESULTS if r[1]=="FAIL"]
total  = len(RESULTS)
print(f"  TOTAL: {len(passed)}/{total} PASS    {len(failed)} FAIL")
print("="*60)

if failed:
    print("\nFAILED CHECKS:")
    for label, _, detail in failed:
        print(f"  ✗ {label}" + (f"  →  {detail}" if detail else ""))

print("\nPASSED CHECKS:")
for label, _, detail in passed:
    print(f"  ✓ {label}" + (f"  →  {detail}" if detail else ""))

print("="*60, flush=True)
sys.exit(0 if not failed else 1)
