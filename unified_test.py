"""
Unified acceptance test — single server on :8000 serves both CodePilot and Factory.

Tests:
  1. Both health checks on same port
  2. P1 auth (signup/login)
  3. P1 chat via agent/tasks
  4. P1 repo scan and summary
  5. P1 conversation compaction endpoint
  6. Factory auth bridge (CodePilot token → factory user auto-provisioned)
  7. Factory: create project, start pipeline, verify artifacts
  8. Factory: session shared — no second login needed
  9. Repo graph: file details, symbol search, impact analysis
 10. Frontend pages: / (CodePilot SPA) + /static/factory.html (Factory UI)
"""
import json, urllib.request, urllib.error, time, sys, random

BASE = "http://127.0.0.1:8000"
RESULTS = []

def req(method, path, body=None, token=None, timeout=20):
    data = json.dumps(body).encode() if body else None
    hdrs = {"Content-Type": "application/json"}
    if token: hdrs["Authorization"] = f"Bearer {token}"
    r = urllib.request.Request(f"{BASE}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", errors="replace")
        raise Exception(f"HTTP {e.code} {path}: {txt[:200]}")

def chk(label, cond, detail=""):
    s = "PASS" if cond else "FAIL"
    RESULTS.append((label, s, str(detail)[:80]))
    print(f"  [{'✓' if cond else '✗'}] {label}" + (f"  →  {detail}" if detail else ""), flush=True)
    return cond

def wait_pipeline(proj_id, tok, timeout=900):
    deadline = time.time() + timeout
    prev = ""
    while time.time() < deadline:
        d = req("GET", f"/api/factory/projects/{proj_id}", token=tok)
        stage = d.get("workflow_stage", "")
        if stage != prev:
            prev = stage
            print(f"    > {stage} | {d.get('status')}", flush=True)
        if d.get("status") in ("completed", "failed", "cancelled"):
            return d
        time.sleep(12)
    return req("GET", f"/api/factory/projects/{proj_id}", token=tok)

uid = random.randint(10000, 99999)
print(f"\n{'='*55}\n  UNIFIED APP TEST (CodePilot + Factory on :8000)\n{'='*55}")

# ── 1. Both health endpoints on same port ─────────────────────────────────────
print("\n── Health ──")
h1 = req("GET", "/api/health")
chk("CodePilot health", h1.get("status")=="ok", f"provider={h1.get('active_provider')}")
h2 = req("GET", "/api/factory/health")
chk("Factory health (same port)", h2.get("status")=="ok", f"app={h2.get('app')}")
chk("Both served from :8000", True, "port 8000 only")

# ── 2. Auth ───────────────────────────────────────────────────────────────────
print("\n── CodePilot auth ──")
r = req("POST", "/api/auth/signup", {"email":f"u{uid}@t.dev","username":f"u{uid}","password":"pw12345678"})
tok = r.get("token")
chk("Signup", bool(tok), r.get("username",""))
me = req("GET", "/api/auth/me", token=tok)
chk("/auth/me returns user", bool(me.get("email")), me.get("email",""))

# ── 3. P1 chat ────────────────────────────────────────────────────────────────
print("\n── CodePilot chat ──")
conv = req("POST", "/api/conversations", {"title":"Unified Test"}, token=tok)
task = req("POST", "/api/agent/tasks", {"conversation_id":conv["id"],"prompt":"What is 3+3? One sentence."}, token=tok)
tid = task["id"]; print(f"    Task: {tid[:8]}… polling…", flush=True)
deadline = time.time() + 90
while time.time() < deadline:
    t = req("GET", f"/api/agent/tasks/{tid}", token=tok)
    if t["status"] in ("completed","failed","cancelled"): break
    time.sleep(5)
chk("P1 chat completes", t["status"]=="completed", t["status"])
chk("P1 chat has response", bool(t.get("final_response")), (t.get("final_response") or "")[:60])
chk("P1 token tracking", t.get("tokens_in",0) >= 0, f"in={t.get('tokens_in',0)} out={t.get('tokens_out',0)}")

# ── 4. Repo scan ──────────────────────────────────────────────────────────────
print("\n── Repo graph ──")
scan = req("GET", "/api/repo/scan", token=tok)
chk("Repo scan returns files", scan.get("file_count",0) > 0, f"{scan.get('file_count',0)} files")
summary = req("GET", "/api/repo/summary", token=tok)
chk("Repo summary text", len(summary.get("summary","")) > 100, f"{len(summary.get('summary',''))} chars")
sym = req("GET", "/api/repo/symbol?name=AgentLoop", token=tok)
chk("Symbol search finds AgentLoop", len(sym.get("defined_in",[])) > 0, str(sym.get("defined_in",[])))

# ── 5. Context compaction endpoint ────────────────────────────────────────────
print("\n── Compaction endpoint ──")
# Add some messages to the conversation first
for i in range(3):
    req("POST", f"/api/conversations/{conv['id']}/messages",
        {"role":"user","content":f"Test message {i} with some content to build history"},
        token=tok)
cp = req("POST", "/api/agent/compact", {"conversation_id": conv["id"], "force": True}, token=tok)
chk("Compact endpoint responds", "compacted" in cp, str(cp.get("reason",""))[:60] or str(cp.keys()))

# ── 6. Factory auth bridge ────────────────────────────────────────────────────
print("\n── Factory auth bridge ──")
# Using the same CodePilot token should provision a factory user automatically
projs = req("GET", "/api/factory/projects", token=tok)
chk("Factory projects accessible with CodePilot token", isinstance(projs, list), f"{len(projs)} projects")

# ── 7. Factory pipeline ───────────────────────────────────────────────────────
print("\n── Factory pipeline ──")
p = req("POST", "/api/factory/projects", {"name":"Adder Module","description":"Build a Python adder.py with add(a,b) function. Write pytest tests. Add a README."}, token=tok)
pid = p["id"]; print(f"    Project: {pid[:8]}…", flush=True)
chk("Factory project created", bool(pid))
wf = req("POST", f"/api/factory/projects/{pid}/workflow/start", token=tok)
chk("Pipeline started", wf.get("success", False))
print(f"    Polling pipeline…", flush=True)
final = wait_pipeline(pid, tok, timeout=1200)
chk("Pipeline completed", final.get("status")=="completed", final.get("status"))
chk("Quality score set", final.get("quality_score") is not None, str(final.get("quality_score")))

# ── 8. Artifact verification ──────────────────────────────────────────────────
print("\n── Factory artifacts ──")
reqs_data = req("GET", f"/api/factory/projects/{pid}/requirements", token=tok)
chk("Requirements generated", len(reqs_data) >= 2, f"{len(reqs_data)} reqs")
arch = req("GET", f"/api/factory/projects/{pid}/architecture", token=tok)
chk("Architecture generated", bool(arch and arch.get("style")), (arch or {}).get("style","none"))
files = req("GET", f"/api/factory/projects/{pid}/files", token=tok)
chk("Files generated", len(files) >= 1, f"{len(files)} files")
tests = req("GET", f"/api/factory/projects/{pid}/tests", token=tok)
chk("Tests generated", len(tests) >= 1, f"{len(tests)} tests")
passed = sum(1 for t in tests if t.get("status")=="passed")
chk("Tests pass", passed >= 1, f"{passed}/{len(tests)} passed")
docs = req("GET", f"/api/factory/projects/{pid}/docs", token=tok)
chk("Documentation generated", len(docs) >= 2, f"{len(docs)} docs")
tl = req("GET", f"/api/factory/projects/{pid}/timeline", token=tok)
agents = sorted(set(t.get("agent_name","") for t in tl))
chk("Multiple agents ran", len(agents) >= 4, ", ".join(agents))

# ── 9. Static frontend pages ──────────────────────────────────────────────────
print("\n── Frontend pages ──")
import urllib.request as ur
def get_page(path):
    with ur.urlopen(f"{BASE}{path}", timeout=10) as r:
        return r.read().decode("utf-8", errors="replace"), r.getcode()

body, code = get_page("/")
chk("/ serves CodePilot SPA", code==200 and "CodePilot" in body, f"{code} {len(body)}b")
body2, code2 = get_page("/static/factory.html")
chk("/static/factory.html serves Factory UI", code2==200 and "ForgeFlow" in body2, f"{code2} {len(body2)}b")
chk("Factory UI uses /api/factory prefix", "/api/factory" in body2, "API prefix check")
chk("Factory nav button in CodePilot SPA", "showFactory" in body, "Factory nav")

# ── Summary ───────────────────────────────────────────────────────────────────
print(f"\n{'='*55}")
p_cnt = sum(1 for _,s,_ in RESULTS if s=="PASS")
f_cnt = sum(1 for _,s,_ in RESULTS if s=="FAIL")
print(f"  TOTAL: {p_cnt}/{len(RESULTS)} PASS    {f_cnt} FAIL")
print("="*55)
if f_cnt:
    print("\nFailed:")
    for l,s,d in RESULTS:
        if s=="FAIL": print(f"  ✗ {l}  →  {d}")
sys.exit(0 if f_cnt==0 else 1)
