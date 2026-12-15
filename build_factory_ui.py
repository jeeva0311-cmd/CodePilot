"""Build CodePilot frontend/factory.html from the original ForgeFlow UI."""
from pathlib import Path

SRC = Path(r"c:\Users\JEEVA PRAKASINI G\Documents\Aiver projects\Project1\Project2\frontend\index.html")
DST = Path(r"c:\Users\JEEVA PRAKASINI G\Documents\Aiver projects\Project1\CodePilot-Agent\frontend\factory.html")

html = SRC.read_text(encoding="utf-8")

# 1. API base — same-origin factory prefix inside CodePilot
html = html.replace(
    "const API = 'http://127.0.0.1:8010/api';",
    "const API = '/api/factory';   // ForgeFlow backend mounted inside CodePilot",
)

# 2. Session bridge — reuse the CodePilot login token/user
html = html.replace("KEY_TOKEN: 'ff_token',", "KEY_TOKEN: 'cp_token',")
html = html.replace("KEY_USER:  'ff_user',", "KEY_USER:  'cp_user',")
html = html.replace(
    "localStorage.setItem(this.KEY_TOKEN, token);",
    "localStorage.setItem(this.KEY_TOKEN, token);",
)

# 3. Boot health check — use CodePilot's own health endpoint
html = html.replace(
    "const h = await fetch(API + '/health').then(r=>r.json());",
    "const h = await fetch('/api/health').then(r=>r.json());",
)

# 4. Session validation — CodePilot /auth/me
html = html.replace(
    "await fetch(API + '/auth/me', {",
    "await fetch('/api/auth/me', {",
)

# 5. Overlay hidden by default (session is owned by CodePilot sign-in)
html = html.replace(
    '<div id="auth-overlay">',
    '<div id="auth-overlay" style="display:none">',
)

# 6. 401 path: instead of a local login overlay, hand control back to CodePilot
html = html.replace(
    """    if (r.status === 401) {
      // Session expired — clear token and show login
      Auth.clear();
      showAuthOverlay('Session expired. Please sign in again.');
    }""",
    """    if (r.status === 401) {
      // Session expired — delegate sign-in back to the CodePilot shell
      try { parent.postMessage({ type: 'cp-session-expired' }, '*'); } catch (e) {}
    }""",
)

# 7. Boot: remove local login/signup gate; CodePilot guarantees a session.
#    Keep token validation (falls through to the same delegate path on 401).
html = html.replace(
    """  // 2. Check stored token
  if (!Auth.loggedIn()) {
    showAuthOverlay();
    return;
  }""",
    """  // 2. Session is owned by the CodePilot shell — verify quietly
  if (!Auth.loggedIn()) {
    try { parent.postMessage({ type: 'cp-session-expired' }, '*'); } catch (e) {}
    return;
  }""",
)
html = html.replace(
    """  } catch {
    Auth.clear();
    showAuthOverlay('Session expired. Please sign in again.');
    return;
  }""",
    """  } catch {
    try { parent.postMessage({ type: 'cp-session-expired' }, '*'); } catch (e) {}
    return;
  }""",
)

# 8. Sidebar footer — replace local logout with a return-to-chat control
html = html.replace(
    '<button class="sfb" onclick="doLogout()" title="Sign out"><span>⎋</span>Logout</button>',
    '<button class="sfb" onclick="backToCodePilot()" title="Back to CodePilot chat"><span>💬</span>Chat</button>',
)
html = html.replace(
    "function doLogout() {",
    """function backToCodePilot() {
  try { parent.postMessage({ type: 'cp-show-chat' }, '*'); } catch (e) {}
}
function doLogout() {""",
)

# 9. Page title (document title) — context inside CodePilot
html = html.replace(
    "<title>ForgeFlow AI — Agentic Software Factory</title>",
    "<title>ForgeFlow Factory — CodePilot</title>",
)

DST.write_text(html, encoding="utf-8")
print(f"Wrote {DST} ({len(html)} chars)")
for marker in ("/api/factory", "cp_token", "cp-session-expired", "backToCodePilot"):
    assert marker in html, marker
print("All bridge markers present.")
