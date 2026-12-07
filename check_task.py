import json, urllib.request

def req(m, path, body=None, token=None):
    data = json.dumps(body).encode() if body else None
    hdrs = {"Content-Type": "application/json"}
    if token: hdrs["Authorization"] = f"Bearer {token}"
    r = urllib.request.Request(f"http://127.0.0.1:8000/api{path}", data=data, headers=hdrs, method=m)
    with urllib.request.urlopen(r, timeout=10) as resp:
        return json.loads(resp.read())

tok = req("POST", "/auth/login", {"email":"v3@cp.dev","password":"verify1234"})["token"]

# Check specific tasks
task_ids = [
    "53642b6c-c1d0-497a-a54d-6b3439f675b7",
    "caf3c583-7b50-4ce2-b719-44c4fd9b4848",
]
for tid in task_ids:
    t = req("GET", f"/agent/tasks/{tid}", token=tok)
    print(f"\nTask {tid[:8]}:")
    print(f"  status: {t.get('status')}")
    print(f"  result: {repr(t.get('result'))}")
    print(f"  output: {repr(t.get('output'))}")
    print(f"  response: {repr(t.get('response'))}")
    print(f"  keys: {list(t.keys())}")
    # print full
    print(json.dumps(t, indent=2)[:600])
