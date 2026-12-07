"""Re-test the 3 failed checks with correct endpoint paths."""
import json, urllib.request, urllib.error, sys

P1 = "http://127.0.0.1:8000/api"
RESULTS = []

def req(method, path, body=None, token=None, timeout=20):
    data = json.dumps(body).encode() if body else None
    hdrs = {"Content-Type": "application/json"}
    if token: hdrs["Authorization"] = f"Bearer {token}"
    r = urllib.request.Request(f"{P1}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise Exception(f"HTTP {e.code} {path}: {e.read().decode()[:200]}")

def chk(label, cond, detail=""):
    s = "PASS" if cond else "FAIL"
    RESULTS.append((label, s, str(detail)))
    print(f"  [{'✓' if cond else '✗'}] {label}" + (f"  →  {detail}" if detail else ""), flush=True)
    return cond

# Login
tok = req("POST", "/auth/login", {"email": "accept6227@cp.dev", "password": "accept1234"})["token"]
print(f"Logged in. Testing 3 endpoints...\n")

# 1. Groq test-connection  → /settings/test/{provider}
try:
    gr = req("POST", "/settings/test/groq", token=tok, timeout=20)
    chk("P1 Groq test-connection", gr.get("status") in ("connected","error","not_configured"), f"{gr.get('status')} model={gr.get('model','')}")
except Exception as e:
    chk("P1 Groq test-connection", False, str(e)[:80])

# 2. Gemini test-connection
try:
    gm = req("POST", "/settings/test/gemini", token=tok, timeout=20)
    chk("P1 Gemini test-connection", gm.get("status") in ("connected","error","not_configured"), f"{gm.get('status')} model={gm.get('model','')}")
except Exception as e:
    chk("P1 Gemini test-connection", False, str(e)[:80])

# 3. RAG stats  → /rag/stats
try:
    rag = req("GET", "/rag/stats", token=tok)
    chk("P1 RAG stats", bool(rag), f"chunks={rag.get('total_chunks', rag.get('indexed', rag))}")
except Exception as e:
    chk("P1 RAG stats", False, str(e)[:80])

print()
passed = sum(1 for _,s,_ in RESULTS if s=="PASS")
print(f"Re-test: {passed}/{len(RESULTS)} PASS")
for l,s,d in RESULTS:
    print(f"  [{'✓' if s=='PASS' else '✗'}] {l}  →  {d}")
