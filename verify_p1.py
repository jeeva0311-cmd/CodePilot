"""Verify P1 chat and coding task end-to-end."""
import json, urllib.request, urllib.error, time, sys

BASE = "http://127.0.0.1:8000/api"

def req(method, path, body=None, token=None):
    data = json.dumps(body).encode() if body else None
    hdrs = {"Content-Type": "application/json"}
    if token: hdrs["Authorization"] = f"Bearer {token}"
    r = urllib.request.Request(f"{BASE}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body_text = e.read().decode()
        raise Exception(f"HTTP {e.code} {path}: {body_text[:200]}")

RESULTS = []
def chk(label, cond, detail=""):
    s = "PASS" if cond else "FAIL"
    RESULTS.append((label, s, detail))
    print(f"[{s}] {label}" + (f" — {detail}" if detail else ""), flush=True)

# ── Auth ──────────────────────────────────────────────────────────────────────
print("=== P1 VERIFICATION ===", flush=True)
try:
    r = req("POST", "/auth/signup", {"email":"v3@cp.dev","username":"v3","password":"verify1234"})
    tok = r["token"]
    print(f"[OK] Signup → {r['username']}", flush=True)
except:
    r = req("POST", "/auth/login", {"email":"v3@cp.dev","password":"verify1234"})
    tok = r["token"]
    print(f"[OK] Login → {r['username']}", flush=True)

chk("Auth works", bool(tok))

# ── Health ──────────────────────────────────────────────────────────────────
h = req("GET", "/health")
chk("Health OK", h["status"] == "ok", f"provider={h['active_provider']} model={h['model']}")
chk("API key configured", h["api_key_configured"])
chk("Groq configured", h.get("groq_configured", False))
chk("Gemini configured", h.get("gemini_configured", False))

# ── Chat task ──────────────────────────────────────────────────────────────────
conv = req("POST", "/conversations", {"title": "Verify"}, token=tok)
task = req("POST", "/agent/tasks", {"conversation_id": conv["id"], "prompt": "What is 2+2? Reply in one sentence."}, token=tok)
tid = task["id"]
print(f"Chat task created: {tid}", flush=True)

deadline = time.time() + 60
while time.time() < deadline:
    t = req("GET", f"/agent/tasks/{tid}", token=tok)
    if t["status"] in ("completed", "failed", "cancelled"):
        break
    time.sleep(5)

chk("Chat task completed", t["status"] == "completed", t["status"])
chk("Chat has response", bool(t.get("final_response")), (t.get("final_response") or "")[:80])
print(f"  Response: {(t.get('final_response') or '')[:100]}", flush=True)

# ── Coding task ──────────────────────────────────────────────────────────────
conv2 = req("POST", "/conversations", {"title": "Code"}, token=tok)
task2 = req("POST", "/agent/tasks", {"conversation_id": conv2["id"], "prompt": "Write a Python function called greet(name) that returns 'Hello, {name}!' and save it to greet.py"}, token=tok)
tid2 = task2["id"]
print(f"\nCoding task created: {tid2}", flush=True)

deadline2 = time.time() + 90
while time.time() < deadline2:
    t2 = req("GET", f"/agent/tasks/{tid2}", token=tok)
    if t2["status"] in ("completed", "failed", "cancelled"):
        break
    time.sleep(5)

chk("Coding task completed", t2["status"] == "completed", t2["status"])
chk("Coding has response", bool(t2.get("final_response")), (t2.get("final_response") or "")[:80])
print(f"  Result: {(t2.get('final_response') or '')[:120]}", flush=True)

# ── Conversation history persists ──────────────────────────────────────────────
conv_data = req("GET", f"/conversations/{conv['id']}", token=tok)
chk("Conversation history", len(conv_data.get("messages", [])) >= 1, f"{len(conv_data.get('messages',[]))} messages")

# ── Summary ──────────────────────────────────────────────────────────────────
print(f"\n{'='*50}", flush=True)
p = sum(1 for _,s,_ in RESULTS if s=="PASS")
f = sum(1 for _,s,_ in RESULTS if s=="FAIL")
print(f"P1 RESULTS: {p} PASS  {f} FAIL", flush=True)
for l,s,d in RESULTS:
    if s == "FAIL": print(f"  [FAIL] {l} — {d}", flush=True)
print("="*50, flush=True)
sys.exit(0 if f == 0 else 1)
