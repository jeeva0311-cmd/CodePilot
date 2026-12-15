# CodePilot Agent — Unified AI Engineering Workspace

An AI-powered coding assistant that also contains a full multi-agent software development factory, both accessible from a single login.

## Modules

| Module | Description | URL |
|--------|-------------|-----|
| **CodePilot** | AI chat + autonomous coding agent | `http://127.0.0.1:8000` |
| **Factory** | 7-agent SDLC software factory (ForgeFlow AI) | `http://127.0.0.1:8000` → Factory nav |

---

## Quick Start

```bat
set PYTHONPATH=c:\...\CodePilot-Agent\backend
set GEMINI_MODEL=gemini-3.5-flash-lite
set GROQ_MODEL=openai/gpt-oss-20b
cd /d "...\CodePilot-Agent\backend"
C:\Python313\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000` — sign up once, then switch between **Chat** and **Factory** in the sidebar.

---

## Architecture

```
Browser SPA (single login)
  ├── CodePilot chat (/#chat)        ← existing
  └── Factory (/#factory)            ← NEW — embedded factory.html via iframe
        │
FastAPI unified backend (:8000)
  ├── /api/*              CodePilot routes (auth, conversations, agent, workspace, files, settings, RAG)
  ├── /api/repo/*         NEW: Repository graph (scan, file, symbol, impact, context)
  ├── /api/agent/compact  NEW: Context compaction endpoint
  └── /api/factory/*      NEW: ForgeFlow Factory routes (projects, workflow, agent-data, approvals)
        └── forgeflow.db  ← ORIGINAL ForgeFlow database (records preserved)

Agent layer
  ├── LLM client (Groq + Gemini auto-fallback)
  ├── Repo scanner (AST-based file/dependency graph)
  ├── Context compactor (summarise + preserve recent messages)
  └── Factory workflow graph (8 nodes, conditional edges, QA-fail→Debug loop)
```

---

## Advanced Features Added

### 1. Repository Understanding (`app/repo/`)
- AST-based scanner for Python and JS/TS
- Builds a file/class/function/import graph across the workspace
- Endpoints: `/api/repo/scan`, `/api/repo/file`, `/api/repo/symbol`, `/api/repo/impact`, `/api/repo/neighbours`, `/api/repo/context`
- Repo summary auto-injected into agent context on coding tasks

### 2. Context Compaction (`app/agent/compactor.py`)
- Triggers when conversation exceeds ~6,000 tokens (24,000 chars)
- Summarises older messages preserving: original goal, completed actions, errors, decisions, remaining work
- Recent 10 messages always kept verbatim
- Full history preserved in DB — only in-memory LLM context is compacted
- Explicit endpoint: `POST /api/agent/compact` with `force: true` option

### 3. Token Usage Tracking
- `tokens_in` / `tokens_out` stored per task (new columns, auto-migrated)
- Returned in `/api/agent/tasks/{id}` response

### 4. LangGraph-style Factory Workflow (`app/factory/graph.py`)
- 8 nodes: requirements → architecture → planning → coding → testing → debugging → security → documentation
- Conditional edges: QA-fail routes to debugging; debugging routes back to coding (up to 3 retries) or forward to security on exhaustion
- `WorkflowGraph` / `WorkflowState` classes implement the same semantics as LangGraph nodes/edges in pure Python (zero extra dependencies)

### 5. Factory Integration (`app/factory/`)
- Complete ForgeFlow AI backend mounted as `app/factory/` package inside CodePilot
- Own engine bound to the original `forgeflow.db` — all existing records preserved
- Auth bridge: CodePilot JWT → auto-provisions matching ForgeFlow user by email
- Routers mounted under `/api/factory/` — no conflicts with `/api/`
- UI: `frontend/factory.html` adapted from P2 with same-origin API calls
- Factory nav button added to CodePilot sidebar next to Settings

---

## Tests

| Suite | Command | Result |
|-------|---------|--------|
| Backend unit | `pytest tests/ -q` from `backend/` | **59/59 PASS** |
| Unified integration | `python unified_test.py` | **28/28 PASS** |

---

## Changed / New Files

**New files:**
- `backend/app/factory/` — 42 files (complete ForgeFlow module)
- `backend/app/factory/graph.py` — LangGraph-style workflow graph
- `backend/app/factory/bridge.py` — CodePilot→ForgeFlow auth bridge
- `backend/app/factory/config.py` — Factory config (uses original forgeflow.db)
- `backend/app/factory/db.py` — Factory engine (separate from codepilot.db)
- `backend/app/repo/__init__.py`, `scanner.py` — AST repo graph
- `backend/app/api/repo.py` — Repo understanding endpoints
- `backend/app/agent/compactor.py` — Context compaction
- `frontend/factory.html` — Factory UI (from P2, same-origin bridged)
- `unified_test.py` — 28-check integration test

**Modified files:**
- `backend/app/main.py` — mounted factory + repo routers, factory DB init
- `backend/app/api/agent.py` — added `/compact` endpoint, tokens_in/out in response
- `backend/app/agent/loop.py` — repo context injection, compaction in iteration loop, token tracking
- `backend/app/models/task.py` — added `tokens_in`, `tokens_out` columns
- `backend/app/database/database.py` — extended auto-migration list
- `frontend/index.html` — Factory nav button, `page-factory` div, iframe, message listener
- `frontend/scripts/app.js` — `showFactory()`, page routing, postMessage handler
- `frontend/styles/main.css` — `#page-factory` and `#factory-frame` styles
- `backend/tests/test_api.py`, `conftest.py` — auth fixtures, isolation tests

---

## Environment Variables (`.env`)

```
GROQ_API_KEY=gsk_...
GROQ_MODEL=openai/gpt-oss-20b
GEMINI_API_KEY=...
GEMINI_MODEL=gemini-3.5-flash-lite
ACTIVE_PROVIDER=groq
JWT_SECRET=...
```
