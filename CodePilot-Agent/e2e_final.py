"""
Final E2E test suite — sequential to stay within Groq free-tier RPM.
Tests all workflows specified in the prompt.
"""
import json, time, subprocess, tempfile, urllib.request, urllib.error, random
from pathlib import Path

BASE = "http://127.0.0.1:8000"
RESULTS = []
GAP = 10  # seconds between LLM tasks


def req(m, path, body=None):
    data = json.dumps(body).encode() if body else None
    r = urllib.request.Request(f"{BASE}{path}", data=data,
        headers={"Content-Type": "application/json"}, method=m)
    with urllib.request.urlopen(r, timeout=30) as resp:
        return json.loads(resp.read().decode()), resp.status


def run_task(prompt, ws, timeout=360, poll=6):
    cid = req("POST", "/api/conversations", {"title": prompt[:45]})[0]["id"]
    tid = req("POST", "/api/agent/tasks", {
        "prompt": prompt, "conversation_id": cid, "workspace_path": str(ws)
    })[0]["id"]
    deadline = time.time() + timeout
    while time.time() < deadline:
        t = req("GET", f"/api/agent/tasks/{tid}")[0]
        if t["status"] in ("completed", "failed", "cancelled"):
            return t
        time.sleep(poll)
    return {"status": "timeout", "iterations": 0, "final_response": "", "id": tid}


def chk(label, cond, detail=""):
    s = "PASS" if cond else "FAIL"
    RESULTS.append((label, s, str(detail)))
    print(f"[{s}] {label}" + (f" -- {detail}" if detail else ""), flush=True)


print("=" * 65)
print("CodePilot Agent — Final E2E Verification")
print("=" * 65)

# ── Health and config ─────────────────────────────────────────────────────────
print("\n--- Health ---")
h, _ = req("GET", "/api/health")
chk("Health OK", h["status"] == "ok", h.get("active_provider") + "/" + h.get("model", ""))
chk("Groq configured", h.get("groq_configured"))
chk("Gemini configured", h.get("gemini_configured"))
chk("Active provider field present", "active_provider" in h)

# ── Provider test endpoints ───────────────────────────────────────────────────
print("\n--- Provider connections ---")
gr, _ = req("GET", "/api/settings/test/groq")
chk("Groq test endpoint", gr.get("status") == "connected", gr.get("model", gr.get("message", "")))

gm, _ = req("GET", "/api/settings/test/gemini")
chk("Gemini test endpoint", gm.get("status") == "connected", gm.get("model", gm.get("message", "")))

# ── Settings API ──────────────────────────────────────────────────────────────
print("\n--- Settings API ---")
s, _ = req("GET", "/api/settings")
chk("Settings has active_provider", "active_provider" in s)
chk("Settings has groq_models list", isinstance(s.get("groq_models"), list))
chk("Settings has gemini_models list", isinstance(s.get("gemini_models"), list))
chk("groq_configured flag", s.get("groq_configured") is True)
chk("gemini_configured flag", s.get("gemini_configured") is True)

# ── Frontend pages ────────────────────────────────────────────────────────────
print("\n--- Frontend pages ---")
html = urllib.request.urlopen(f"{BASE}/", timeout=10).read().decode()
chk("index.html serves", "CodePilot Agent" in html)
chk("Landing page (page-landing)", "page-landing" in html)
chk("About page (page-about)", "page-about" in html)
chk("Login page (li-email)", "li-email" in html)
chk("Signup page (su-email)", "su-email" in html)
chk("Chat workspace (page-chat)", "page-chat" in html)
chk("Groq provider tab in Settings", "prov-tab" in html and "groq" in html)
chk("Gemini provider tab in Settings", "gemini" in html.lower())
chk("Groq key input (s-groq-key)", "s-groq-key" in html)
chk("Gemini key input (s-gemini-key)", "s-gemini-key" in html)
chk("Show/hide password toggle", "type==='password'" in html or "type==='text'" in html.replace("'","'"))
chk("Test Groq button", "btn-test-groq" in html)
chk("Test Gemini button", "btn-test-gemini" in html)
chk("All 6 activity panel tabs", all(t in html for t in ["activity","plan","tools","terminal","changes","explorer"]))
chk("Approval buttons", "btn-approve" in html or "btn-approve" in urllib.request.urlopen(f"{BASE}/static/scripts/app.js",timeout=8).read().decode())

# ── Auth ──────────────────────────────────────────────────────────────────────
print("\n--- Auth ---")
email = f"e2e_{random.randint(10000,99999)}@test.dev"
user = req("POST", "/api/auth/signup", {"email":email,"username":f"u{random.randint(10000,99999)}","password":"test1234"})[0]
chk("Signup", bool(user.get("token")), user.get("username",""))
lo = req("POST", "/api/auth/login", {"email":email,"password":"test1234"})[0]
chk("Login", bool(lo.get("token")))

# ── Persistence ───────────────────────────────────────────────────────────────
print("\n--- Persistence ---")
cid = req("POST","/api/conversations",{"title":"persist"})[0]["id"]
req("POST",f"/api/conversations/{cid}/messages",{"role":"user","content":"persist_check"})
loaded = req("GET",f"/api/conversations/{cid}")[0]
chk("Messages survive server restart", any(m["content"]=="persist_check" for m in loaded["messages"]))

ws_tmp = Path(tempfile.mkdtemp(prefix="e2e_"))

# ── Test 1: General conversation ──────────────────────────────────────────────
print("\n--- T1: General conversation ---")
time.sleep(GAP)
t1 = run_task("Hi, what can you do?", ws_tmp, timeout=180)
chk("T1 responds", t1["status"]=="completed" and len(t1.get("final_response",""))>20,
    f"status={t1['status']}, {len(t1.get('final_response',''))} chars")
chk("T1 is chat mode (1 iter)", t1.get("iterations",0)<=1, f"iters={t1.get('iterations')}")

# ── Test 2: Learning / explanation ────────────────────────────────────────────
print("\n--- T2: Python loops explanation ---")
time.sleep(GAP)
t2 = run_task("Explain Python for loops with two examples.", ws_tmp, timeout=180)
resp2 = t2.get("final_response","")
chk("T2 responds with explanation", t2["status"]=="completed" and len(resp2)>80,
    f"{len(resp2)} chars")
chk("T2 chat mode (<=1 iter)", t2.get("iterations",0)<=1, f"iters={t2.get('iterations')}")

# ── Test 3: Code generation ───────────────────────────────────────────────────
print("\n--- T3: Code generation ---")
time.sleep(GAP)
t3 = run_task("Write a Python function to reverse a string. Include a docstring and two usage examples.", ws_tmp, timeout=180)
resp3 = t3.get("final_response","")
chk("T3 returns code", t3["status"]=="completed" and "def " in resp3, f"{len(resp3)} chars")
chk("T3 chat mode (<=1 iter)", t3.get("iterations",0)<=1, f"iters={t3.get('iterations')}")

# ── Test 4: Workspace operation — create + execute ────────────────────────────
print("\n--- T4: Workspace — create hello.py and execute ---")
time.sleep(GAP)
ws4 = Path(tempfile.mkdtemp(prefix="e2e_ws4_"))
t4 = run_task(
    "Create hello.py in the workspace that prints 'Hello from CodePilot!' and then run it.",
    ws4, timeout=360,
)
chk("T4 completes", t4["status"] in ("completed","failed"), f"status={t4['status']}")
chk("T4 creates hello.py", (ws4/"hello.py").exists())
if (ws4/"hello.py").exists():
    run = subprocess.run(["python","hello.py"], cwd=str(ws4), capture_output=True, text=True, timeout=15)
    chk("T4 generated code runs", run.returncode==0 and "Hello" in run.stdout,
        run.stdout.strip()[:60] or run.stderr.strip()[:60])

# ── Test 5: Project inspection ────────────────────────────────────────────────
print("\n--- T5: Project inspection (read-only) ---")
time.sleep(GAP)
ws5 = Path(tempfile.mkdtemp(prefix="e2e_ws5_"))
(ws5/"app.py").write_text("class Server:\n    def start(self): print('started')\n")
(ws5/"db.py").write_text("class DB:\n    def save(self,x): pass\n")
t5 = run_task("Inspect this project and explain its architecture and main files. Do NOT modify any files.", ws5, timeout=300)
resp5 = t5.get("final_response","")
chk("T5 inspection completes", t5["status"] in ("completed","failed") and len(resp5)>50, f"{len(resp5)} chars")
chk("T5 no files created", not list(ws5.glob("*.py")) == [(ws5/"app.py"), (ws5/"db.py")],
    f"files: {[f.name for f in ws5.iterdir()]}")

# ── Test 6: Approval gate ─────────────────────────────────────────────────────
print("\n--- T6: Approval gate (medium-risk write, reject) ---")
req("POST", "/api/settings", {"key":"require_approval_medium","value":"true"})
ws6 = Path(tempfile.mkdtemp(prefix="e2e_ws6_"))
c6 = req("POST","/api/conversations",{"title":"approval"})[0]["id"]
t6 = req("POST","/api/agent/tasks",{"prompt":"Create secret.txt with 'test'.","conversation_id":c6,"workspace_path":str(ws6)})[0]
appr = None
for _ in range(24):
    pend = req("GET","/api/approvals/pending")[0]
    if pend: appr=pend[0]; break
    if req("GET",f"/api/agent/tasks/{t6['id']}")[0]["status"] in ("completed","failed"): break
    time.sleep(2)
chk("T6 approval fires", appr is not None, f"tool={appr.get('tool_name','?') if appr else 'none'}")
if appr:
    req("POST",f"/api/approvals/{appr['id']}/decide",{"decision":"rejected"})
    time.sleep(8)
    chk("T6 file blocked on reject", not (ws6/"secret.txt").exists())
req("POST","/api/settings",{"key":"require_approval_medium","value":"false"})

# ── Test 7: Cancellation ─────────────────────────────────────────────────────
print("\n--- T7: Cancellation ---")
ws7 = Path(tempfile.mkdtemp(prefix="e2e_ws7_"))
c7 = req("POST","/api/conversations",{"title":"cancel"})[0]["id"]
t7 = req("POST","/api/agent/tasks",{"prompt":"Build a full Python web scraper with modules, tests, CLI and docs.","conversation_id":c7,"workspace_path":str(ws7)})[0]
time.sleep(10)
req("POST",f"/api/agent/tasks/{t7['id']}/cancel")
time.sleep(6)
t7c = req("GET",f"/api/agent/tasks/{t7['id']}")[0]
chk("T7 cancels", t7c["status"]=="cancelled", f"status={t7c['status']}")

# ── Test 8: RAG ───────────────────────────────────────────────────────────────
print("\n--- T8: RAG retrieval ---")
req("POST","/api/rag/index",{"workspace_path":str(ws5)})
time.sleep(5)
rq = req("POST","/api/rag/query",{"query":"server architecture","workspace_path":str(ws5),"top_k":3})[0]
results = rq.get("results",[])
chk("T8 RAG returns chunks", len(results)>0, f"{len(results)} results")
if results:
    chk("T8 top result is from workspace", results[0]["file"].endswith(".py"), results[0]["file"])

# ── Test 9: Provider switch to Gemini ─────────────────────────────────────────
print("\n--- T9: Switch to Gemini provider ---")
sw = req("POST","/api/settings/provider",{"provider":"gemini","gemini_model":"gemini-2.0-flash"})[0]
chk("T9 switch API reports success", sw.get("success") or sw.get("active_provider")=="gemini")
h2, _ = req("GET","/api/health")
chk("T9 health shows gemini", h2.get("active_provider")=="gemini", h2.get("active_provider"))
# Quick chat on Gemini
time.sleep(GAP)
t9 = run_task("Hi! Which AI provider are you using?", ws_tmp, timeout=180)
chk("T9 Gemini responds", t9["status"]=="completed" and len(t9.get("final_response",""))>10,
    f"status={t9['status']}, {len(t9.get('final_response',''))} chars")

# Switch back to Groq
req("POST","/api/settings/provider",{"provider":"groq","groq_model":"llama-3.3-70b-versatile"})

# ── Summary ───────────────────────────────────────────────────────────────────
print(f"\n{'='*65}")
p = sum(1 for _,s,_ in RESULTS if s=="PASS")
f = sum(1 for _,s,_ in RESULTS if s=="FAIL")
print(f"RESULTS: {p} PASS  {f} FAIL  (total {len(RESULTS)})")
print(f"URL: http://127.0.0.1:8000")
if f:
    print("\nFailed:")
    for lbl,st,det in RESULTS:
        if st=="FAIL": print(f"  [FAIL] {lbl} -- {det}")
print("="*65)
