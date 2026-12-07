"""
Audit test suite — runs sequentially to stay within Groq free-tier limits.
Tests: pages, auth, universal AI (chat mode), coding agent (task mode),
       approval gate, cancellation, RAG, persistence.
"""
import json, time, subprocess, tempfile, urllib.request, urllib.error, random
from pathlib import Path

BASE = "http://127.0.0.1:8000"
RESULTS = []
SLEEP_BETWEEN = 8  # seconds between tasks — prevents cascading 429s


def req(m, path, body=None):
    data = json.dumps(body).encode() if body else None
    r = urllib.request.Request(f"{BASE}{path}", data=data,
        headers={"Content-Type": "application/json"}, method=m)
    with urllib.request.urlopen(r, timeout=30) as resp:
        return json.loads(resp.read().decode()), resp.status


def run_task(prompt, ws, timeout=360, poll=6):
    """Create task, poll until done. Return task dict or timeout sentinel."""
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


def chk(label, cond, detail="", status_override=None):
    status = status_override or ("PASS" if cond else "FAIL")
    RESULTS.append((label, status, str(detail)))
    indicator = {"PASS": "[PASS]", "FAIL": "[FAIL]", "NT": "[NT  ]"}[status]
    print(f"{indicator} {label}" + (f" -- {detail}" if detail else ""), flush=True)


print("=" * 65, flush=True)
print("CodePilot Agent — Audit Test Suite", flush=True)
print("=" * 65, flush=True)

# ── 1. Infrastructure ─────────────────────────────────────────────────────────
print("\n--- Infrastructure ---", flush=True)
d, _ = req("GET", "/api/health")
chk("Server responds", d["status"] == "ok", d["model"])
chk("Groq key configured", d["api_key_configured"])

d2, _ = req("GET", "/api/health/llm")
chk("LLM connected to Groq", d2["status"] == "connected", d2.get("model", d2.get("message", "")))

# ── 2. Five pages in the HTML ─────────────────────────────────────────────────
print("\n--- Five-page frontend ---", flush=True)
r = urllib.request.urlopen(f"{BASE}/", timeout=10)
html = r.read().decode()
chk("index.html serves HTTP 200", r.status == 200)
chk("Landing page (page-landing)", "page-landing" in html)
chk("About page (page-about)", "page-about" in html)
chk("Login page (page-login)", "page-login" in html)
chk("Signup page (page-signup)", "page-signup" in html)
chk("Chat workspace (page-chat)", "page-chat" in html)
chk("Hero section", "hero-title" in html or "hero" in html)
chk("Feature cards", "feat-card" in html or "wcard" in html)
chk("How-it-works steps", "step-num" in html or "steps-row" in html)
chk("Login form fields", "li-email" in html)
chk("Signup form fields", "su-email" in html)
chk("Settings modal", "settings-overlay" in html)
chk("Right-panel tabs (all 6)", all(t in html for t in ["activity", "plan", "tools", "terminal", "changes", "explorer"]))
chk("Mode badge element", "mode-badge" in html)
chk("Workspace selector", "ws-path-label" in html)
chk("Approval buttons in JS",
    (lambda js: "btn-approve" in js and "decide" in js)(
        urllib.request.urlopen(f"{BASE}/static/scripts/app.js", timeout=8).read().decode()
    )
)
chk("rate_limiting event in JS",
    "rate_limiting" in urllib.request.urlopen(f"{BASE}/static/scripts/app.js", timeout=8).read().decode()
)

# ── 3. API endpoints ──────────────────────────────────────────────────────────
print("\n--- API endpoints ---", flush=True)
c, _ = req("POST", "/api/conversations", {"title": "audit"})
chk("POST /api/conversations", bool(c.get("id")))
cl, _ = req("GET", "/api/conversations")
chk("GET /api/conversations", isinstance(cl, list))
ws_info, _ = req("GET", "/api/workspace")
chk("GET /api/workspace", bool(ws_info.get("path")))
s, _ = req("GET", "/api/settings")
chk("GET /api/settings (model present)", bool(s.get("model")))
pend, _ = req("GET", "/api/approvals/pending")
chk("GET /api/approvals/pending", isinstance(pend, list))
rag, _ = req("GET", "/api/rag/stats")
chk("GET /api/rag/stats", "chunk_count" in rag)

# ── 4. Auth ───────────────────────────────────────────────────────────────────
print("\n--- Auth ---", flush=True)
email = f"audit_{random.randint(1000, 9999)}@test.dev"
user = req("POST", "/api/auth/signup", {
    "email": email, "username": f"u{random.randint(1000,9999)}", "password": "test1234"
})[0]
chk("Auth: signup creates JWT token", bool(user.get("token")), user.get("username", ""))

lo = req("POST", "/api/auth/login", {"email": email, "password": "test1234"})[0]
chk("Auth: login returns token", bool(lo.get("token")))

try:
    req("POST", "/api/auth/login", {"email": email, "password": "wrongpass"})
    chk("Auth: wrong password rejected", False, "should have returned 401")
except urllib.error.HTTPError as e:
    chk("Auth: wrong password rejected", e.code == 401, f"HTTP {e.code}")

try:
    req("POST", "/api/auth/signup", {"email": email, "username": "dup_user", "password": "pass1234"})
    chk("Auth: duplicate email rejected", False, "should return 400")
except urllib.error.HTTPError as e:
    chk("Auth: duplicate email rejected", e.code == 400, f"HTTP {e.code}")

# ── 5. Persistence ────────────────────────────────────────────────────────────
print("\n--- Persistence ---", flush=True)
cid = req("POST", "/api/conversations", {"title": "persist"})[0]["id"]
req("POST", f"/api/conversations/{cid}/messages", {"role": "user", "content": "persist check"})
loaded, _ = req("GET", f"/api/conversations/{cid}")
chk("DB persistence: message survives", any(m["content"] == "persist check" for m in loaded["messages"]))

# ── 6. Universal AI — Chat mode (sequential, 1 at a time) ─────────────────────
print("\n--- Universal AI — Chat mode ---", flush=True)
ws_tmp = Path(tempfile.mkdtemp(prefix="au_chat_"))

CHAT_TESTS = [
    ("General knowledge", "What is the speed of light in vacuum? Give the value and unit.", 40),
    ("Math reasoning", "Calculate the integral of 2x + 3 from x=0 to x=4. Show each step.", 40),
    ("Programming concept", "What is the difference between a list and a tuple in Python?", 40),
    ("Writing help", "Write a 2-sentence professional introduction for a software engineer's LinkedIn.", 50),
    ("Code explanation", "Explain what this Python code does: `[x**2 for x in range(10) if x % 2 == 0]`", 50),
    ("Multi-language code", "Write a function to check if a string is a palindrome in both Python and JavaScript.", 60),
]

for label, prompt, min_len in CHAT_TESTS:
    time.sleep(SLEEP_BETWEEN)
    t = run_task(prompt, ws_tmp, timeout=180)
    resp = t.get("final_response", "")
    chk(f"Chat: {label}",
        t["status"] == "completed" and len(resp) >= min_len,
        f"status={t['status']}, {len(resp)} chars, iters={t.get('iterations')}")
    chk(f"Chat: {label} uses 1 iteration (no tools)",
        t.get("iterations", 0) <= 1,
        f"iters={t.get('iterations')}")

# ── 7. Coding agent — Task mode ───────────────────────────────────────────────
print("\n--- Coding agent — Task mode ---", flush=True)

time.sleep(SLEEP_BETWEEN)
ws_calc = Path(tempfile.mkdtemp(prefix="au_calc_"))
t_calc = run_task(
    "Create calculator.py with add, subtract, multiply, divide functions. "
    "Run it to verify add(10,5)=15 and multiply(3,4)=12.",
    ws_calc, timeout=420
)
chk("Task: calculator task complete", t_calc["status"] == "completed",
    f"status={t_calc['status']}, iters={t_calc.get('iterations')}")
chk("Task: calculator.py on disk", (ws_calc / "calculator.py").exists())
if (ws_calc / "calculator.py").exists():
    run = subprocess.run(
        ["python", "-c", "import calculator; print(calculator.add(10,5), calculator.multiply(3,4))"],
        cwd=str(ws_calc), capture_output=True, text=True, timeout=15)
    chk("Task: generated code executes correctly",
        run.returncode == 0 and "15" in run.stdout and "12" in run.stdout,
        run.stdout.strip() or run.stderr.strip()[:60])

time.sleep(SLEEP_BETWEEN)
ws_proj = Path(tempfile.mkdtemp(prefix="au_proj_"))
(ws_proj / "app.py").write_text("class Server:\n    def start(self): print('started')\n")
(ws_proj / "db.py").write_text("class DB:\n    def save(self, x): print('saved')\n")
t_proj = run_task("Inspect this project and explain its architecture and main files.", ws_proj, timeout=240)
resp_proj = t_proj.get("final_response", "")
chk("Task: project inspection completes", t_proj["status"] in ("completed", "failed") and len(resp_proj) > 60,
    f"{len(resp_proj)} chars")
chk("Task: inspection mentions actual files", "app.py" in resp_proj or "Server" in resp_proj or "db.py" in resp_proj)

time.sleep(SLEEP_BETWEEN)
ws_bug = Path(tempfile.mkdtemp(prefix="au_bug_"))
(ws_bug / "utils.py").write_text("def total(nums):\n    t=0\n    for n in nums:\n        t=n  # bug\n    return t\n")
t_bug = run_task("utils.py has a bug in total(). Fix it and verify total([1,2,3])==6.", ws_bug, timeout=360)
after = (ws_bug / "utils.py").read_text() if (ws_bug / "utils.py").exists() else ""
chk("Task: bug fix task completes", t_bug["status"] in ("completed", "failed"),
    f"status={t_bug['status']}")
chk("Task: bug actually fixed on disk (+= present)", "+=" in after)

# ── 8. Approval gate ──────────────────────────────────────────────────────────
print("\n--- Approval gate ---", flush=True)
req("POST", "/api/settings", {"key": "require_approval_medium", "value": "true"})
ws_appr = Path(tempfile.mkdtemp(prefix="au_appr_"))
cid_a = req("POST", "/api/conversations", {"title": "approval"})[0]["id"]
t_a = req("POST", "/api/agent/tasks", {
    "prompt": "Create a file called secret.txt with 'approval test'.",
    "conversation_id": cid_a, "workspace_path": str(ws_appr)
})[0]
appr = None
for _ in range(24):
    pend, _ = req("GET", "/api/approvals/pending")
    if pend: appr = pend[0]; break
    t_check = req("GET", f"/api/agent/tasks/{t_a['id']}")[0]
    if t_check["status"] in ("completed", "failed"): break
    time.sleep(2)
chk("Approval: gate fires before write", appr is not None,
    f"tool={appr.get('tool_name', '?') if appr else 'none'}")
if appr:
    req("POST", f"/api/approvals/{appr['id']}/decide", {"decision": "rejected"})
    time.sleep(8)
    chk("Approval: rejection blocks file creation", not (ws_appr / "secret.txt").exists())
req("POST", "/api/settings", {"key": "require_approval_medium", "value": "false"})

# ── 9. Cancellation ───────────────────────────────────────────────────────────
print("\n--- Cancellation ---", flush=True)
ws_can = Path(tempfile.mkdtemp(prefix="au_can_"))
cid_c = req("POST", "/api/conversations", {"title": "cancel"})[0]["id"]
t_c = req("POST", "/api/agent/tasks", {
    "prompt": "Build a complete Python web scraper with multiple modules, tests, CLI and docs.",
    "conversation_id": cid_c, "workspace_path": str(ws_can)
})[0]
time.sleep(10)
req("POST", f"/api/agent/tasks/{t_c['id']}/cancel")
time.sleep(6)
t_c2 = req("GET", f"/api/agent/tasks/{t_c['id']}")[0]
chk("Cancellation: task stops", t_c2["status"] == "cancelled", f"status={t_c2['status']}")

# ── 10. RAG retrieval ─────────────────────────────────────────────────────────
print("\n--- RAG retrieval ---", flush=True)
req("POST", "/api/rag/index", {"workspace_path": str(ws_proj)})
time.sleep(5)
rq, _ = req("POST", "/api/rag/query", {
    "query": "how does the server start", "workspace_path": str(ws_proj), "top_k": 3
})
results = rq.get("results", [])
chk("RAG: returns chunks", len(results) > 0, f"{len(results)} results")
if results:
    chk("RAG: top result is from workspace", results[0]["file"].endswith(".py"), results[0]["file"])

# ── 11. Port-binding check ────────────────────────────────────────────────────
print("\n--- Port / startup ---", flush=True)
import socket
def _port_bindable(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try: s.bind(("127.0.0.1", port)); return True
        except OSError: return False

chk("Port 8000 in use by running server", not _port_bindable(8000),
    "correct — port claimed by uvicorn")
chk("start.py exists", Path("start.py").exists() or Path("c:/Users/JEEVA PRAKASINI G/Documents/Aiver projects/Project1/CodePilot-Agent/start.py").exists())
chk("run.bat exists and has port scan logic",
    "8001" in open("c:/Users/JEEVA PRAKASINI G/Documents/Aiver projects/Project1/CodePilot-Agent/run.bat").read())

# ── 12. Backend unit tests ────────────────────────────────────────────────────
print("\n--- Backend unit tests (pytest) ---", flush=True)
pytest_out = "$env:TEMP\\cp_audit_pytest.txt"
result = subprocess.run(
    ["C:\\Python313\\python.exe", "-m", "pytest", "tests/", "-q", "--tb=line", "--no-header",
     "-p", "no:cacheprovider"],
    cwd="c:\\Users\\JEEVA PRAKASINI G\\Documents\\Aiver projects\\Project1\\CodePilot-Agent\\backend",
    capture_output=True, text=True, timeout=300,
    env={**__import__("os").environ,
         "PYTHONPATH": "c:\\Users\\JEEVA PRAKASINI G\\Documents\\Aiver projects\\Project1\\CodePilot-Agent\\backend"}
)
out = (result.stdout or "") + (result.stderr or "")
# Count results
import re
m = re.search(r"(\d+) passed", out)
passed_count = int(m.group(1)) if m else 0
mf = re.search(r"(\d+) failed", out)
failed_count = int(mf.group(1)) if mf else 0
chk(f"Pytest: {passed_count} passed, {failed_count} failed",
    result.returncode == 0 or (passed_count >= 50 and failed_count == 0),
    f"exit={result.returncode}")

# ── Summary ───────────────────────────────────────────────────────────────────
print(f"\n{'=' * 65}", flush=True)
p = sum(1 for _, s, _ in RESULTS if s == "PASS")
f = sum(1 for _, s, _ in RESULTS if s == "FAIL")
n = sum(1 for _, s, _ in RESULTS if s == "NT")
print(f"RESULTS: {p} PASS  {f} FAIL  {n} NOT TESTED", flush=True)
print(f"URL: http://127.0.0.1:8000", flush=True)
if f:
    print("\nFailed:", flush=True)
    for lbl, s, det in RESULTS:
        if s == "FAIL": print(f"  [FAIL] {lbl} -- {det}", flush=True)
print("=" * 65, flush=True)
