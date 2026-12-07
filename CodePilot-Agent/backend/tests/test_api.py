"""
API endpoint tests.
"""
import pytest


def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    data = r.json()
    assert "status" in data
    assert data["status"] == "ok"
    assert "version" in data


def test_health_llm_no_key(client, monkeypatch):
    from app.config import settings
    # Patch the underlying GROQ_API_KEY (OPENAI_API_KEY is now a property)
    monkeypatch.setattr(settings, "GROQ_API_KEY", "")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    r = client.get("/api/health/llm")
    assert r.status_code == 200
    assert r.json()["status"] == "not_configured"


# ── Auth isolation ─────────────────────────────────────────────────────────────

def test_conversations_require_auth(client):
    """Unauthenticated access must be rejected."""
    assert client.get("/api/conversations").status_code == 401
    r = client.post("/api/conversations", json={"title": "X"})
    assert r.status_code == 401


def test_create_conversation(auth_client):
    r = auth_client.post("/api/conversations", json={"title": "Test Conv", "workspace_path": "."})
    assert r.status_code == 201
    data = r.json()
    assert data["title"] == "Test Conv"
    assert "id" in data
    assert data.get("user_id")  # conversation is owned by the authenticated user


def test_list_conversations(auth_client):
    r = auth_client.get("/api/conversations")
    assert r.status_code == 200
    assert isinstance(r.json(), list)


def test_get_conversation(auth_client):
    r = auth_client.post("/api/conversations", json={"title": "Get Test"})
    cid = r.json()["id"]
    r2 = auth_client.get(f"/api/conversations/{cid}")
    assert r2.status_code == 200
    data = r2.json()
    assert data["id"] == cid
    assert "messages" in data


def test_update_conversation(auth_client):
    r = auth_client.post("/api/conversations", json={"title": "Old Title"})
    cid = r.json()["id"]
    r2 = auth_client.patch(f"/api/conversations/{cid}", json={"title": "New Title"})
    assert r2.status_code == 200
    assert r2.json()["title"] == "New Title"


def test_delete_conversation(auth_client):
    r = auth_client.post("/api/conversations", json={"title": "To Delete"})
    cid = r.json()["id"]
    r2 = auth_client.delete(f"/api/conversations/{cid}")
    assert r2.status_code == 204
    r3 = auth_client.get(f"/api/conversations/{cid}")
    assert r3.status_code == 404


def test_add_message(auth_client):
    r = auth_client.post("/api/conversations", json={"title": "Msg Test"})
    cid = r.json()["id"]
    r2 = auth_client.post(f"/api/conversations/{cid}/messages", json={
        "role": "user", "content": "Hello agent"
    })
    assert r2.status_code == 201
    assert r2.json()["content"] == "Hello agent"


def test_conversation_user_isolation(client, auth_client):
    """A conversation created by one user must not be visible to another."""
    # auth_client's user creates a conversation
    r = auth_client.post("/api/conversations", json={"title": "Private Conv"})
    cid = r.json()["id"]

    # A second, different user signs up
    r2 = client.post("/api/auth/signup", json={
        "email": "otheruser@cp.dev", "username": "otheruser", "password": "otherpass1",
    })
    if r2.status_code != 201:
        r2 = client.post("/api/auth/login", json={
            "email": "otheruser@cp.dev", "password": "otherpass1",
        })
    tok2 = r2.json()["token"]

    # Second user must NOT see the first user's conversation
    import urllib.request, json as _json
    req = urllib.request.Request(
        "http://testserver/api/conversations",
        headers={"Authorization": f"Bearer {tok2}"},
    )
    # Use TestClient with a fresh header set instead:
    from fastapi.testclient import TestClient
    from app.main import app
    other = TestClient(app, headers={"Authorization": f"Bearer {tok2}"})
    lst = other.get("/api/conversations").json()
    ids = [c["id"] for c in lst]
    # Only legacy (user_id NULL) conversations may appear; not the new private one
    assert cid not in ids, "Second user must not see another user's conversation"

    # And cannot read it directly either
    assert other.get(f"/api/conversations/{cid}").status_code == 403


def test_get_workspace(client):
    r = client.get("/api/workspace")
    assert r.status_code == 200
    assert "path" in r.json()


def test_set_workspace_invalid(client):
    r = client.post("/api/workspace", json={"path": "C:/nonexistent/path/xyz123"})
    assert r.status_code == 400


def test_settings_get(client):
    r = client.get("/api/settings")
    assert r.status_code == 200
    data = r.json()
    assert "model" in data
    assert "max_iterations" in data


def test_settings_save(client):
    r = client.post("/api/settings", json={"key": "model", "value": "gpt-4o"})
    assert r.status_code == 200
    assert r.json()["success"] is True


def test_settings_no_api_key_storage(client):
    r = client.post("/api/settings", json={"key": "api_key", "value": "sk-secret"})
    assert r.status_code == 200
    assert "error" in r.json()


def test_create_task_no_api_key(auth_client, monkeypatch):
    from app.config import settings
    # Patch underlying keys — OPENAI_API_KEY is now a computed property
    monkeypatch.setattr(settings, "GROQ_API_KEY", "")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    r = auth_client.post("/api/agent/tasks", json={"prompt": "Hello"})
    assert r.status_code == 400


def test_pending_approvals(client):
    r = client.get("/api/approvals/pending")
    assert r.status_code == 200
    assert isinstance(r.json(), list)
