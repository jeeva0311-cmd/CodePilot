import json, urllib.request, urllib.error

P1 = "http://127.0.0.1:8000/api"

def req(method, path, body=None, token=None, timeout=25):
    data = json.dumps(body).encode() if body else None
    hdrs = {"Content-Type": "application/json"}
    if token: hdrs["Authorization"] = f"Bearer {token}"
    r = urllib.request.Request(f"{P1}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise Exception(f"HTTP {e.code}: {e.read().decode()[:200]}")

tok = req("POST", "/auth/login", {"email": "accept6227@cp.dev", "password": "accept1234"})["token"]

for provider in ("groq", "gemini"):
    try:
        r = req("GET", f"/settings/test/{provider}", token=tok, timeout=25)
        print(f"[PASS] {provider.upper()} test-connection: status={r.get('status')} model={r.get('model','')}")
    except Exception as e:
        print(f"[FAIL] {provider.upper()} test-connection: {e}")

try:
    r2 = req("GET", "/rag/stats", token=tok)
    print(f"[PASS] RAG stats: chunk_count={r2.get('chunk_count', '?')}")
except Exception as e:
    print(f"[FAIL] RAG stats: {e}")
