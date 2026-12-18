/**
 * CodePilot Agent — Full Application Logic
 * Multi-page SPA: Landing → About → Signup/Login → Chat Workspace
 */

// ── Page Router ────────────────────────────────────────────────────────────────
const PAGES = ['landing', 'about', 'signup', 'login', 'chat', 'factory', 'testing'];

function showPage(name) {
  PAGES.forEach(p => {
    const el = document.getElementById(`page-${p}`);
    if (el) el.classList.toggle('active', p === name);
  });
  document.body.style.overflow = (name === 'chat' || name === 'factory' || name === 'testing') ? 'hidden' : '';
  if (name === 'chat') initChat();
  if (name === 'landing') checkHealthBadge();
  history.pushState({ page: name }, '', '#' + name);
}

function showFactory(projectId) {
  if (!Auth.loggedIn()) { showPage('login'); return; }
  if (projectId) localStorage.setItem('ff_last_project', projectId);
  showPage('factory');
  const frame = document.getElementById('factory-frame');
  if (frame) {
    try { frame.contentWindow.location.reload(); } catch { frame.src = '/static/factory.html'; }
  }
}

function showTesting() {
  if (!Auth.loggedIn()) { showPage('login'); return; }
  showPage('testing');
  const frame = document.getElementById('testing-frame');
  if (frame) {
    try { frame.contentWindow.location.reload(); } catch { frame.src = '/static/testing.html'; }
  }
}

// Factory/Testing iframe → shell messages (session expiry / navigation)
window.addEventListener('message', (e) => {
  const d = e.data || {};
  if (d.type === 'cp-session-expired') {
    const hash = location.hash.replace('#', '');
    if (!Auth.loggedIn() && hash !== 'chat' && hash !== 'factory' && hash !== 'testing') return;
    Auth.clear();
    localStorage.removeItem('cp_conv');
    chatState.initialized = false; chatState.convId = null; chatState.taskId = null;
    showPage('login');
    showToast('Session expired — please sign in again.', 'warn');
  }
  if (d.type === 'cp-show-chat') showPage('chat');
  if (d.type === 'cp-show-factory') showFactory();
  if (d.type === 'cp-show-testing') showTesting();
});

window.addEventListener('popstate', e => {
  showPage(e.state?.page || 'landing');
});

// ── Auth state ─────────────────────────────────────────────────────────────────
const Auth = {
  get token() { return localStorage.getItem('cp_token'); },
  get user() { try { return JSON.parse(localStorage.getItem('cp_user') || 'null'); } catch { return null; } },
  set(token, user) { localStorage.setItem('cp_token', token); localStorage.setItem('cp_user', JSON.stringify(user)); },
  clear() { localStorage.removeItem('cp_token'); localStorage.removeItem('cp_user'); },
  loggedIn() { return !!this.token; },
};

// ── Boot ───────────────────────────────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
  const hash = location.hash.replace('#', '') || 'landing';
  const page = PAGES.includes(hash) ? hash : 'landing';
  if ((page === 'chat' || page === 'factory' || page === 'testing') && !Auth.loggedIn()) {
    showPage('login');
  } else {
    showPage(page);
  }
  checkHealthBadge();
});

async function checkHealthBadge() {
  try {
    const h = await API.health();
    const el = document.getElementById('hero-status');
    if (el) el.textContent = h.api_key_configured ? `● ${h.model} ready` : '● API key not configured — open Settings';
  } catch {}
}

// ── Auth — Signup ──────────────────────────────────────────────────────────────
async function handleSignup(e) {
  e.preventDefault();
  const btn = document.getElementById('btn-signup');
  const alert = document.getElementById('signup-alert');
  const email = document.getElementById('su-email').value.trim();
  const username = document.getElementById('su-user').value.trim();
  const password = document.getElementById('su-pass').value;
  const fullName = document.getElementById('su-name').value.trim();

  alert.className = 'auth-alert'; alert.textContent = '';
  if (!email || !username || !password) { showAuthAlert('signup-alert', 'Fill in all required fields.', 'error'); return; }
  btn.disabled = true; btn.innerHTML = '<span class="spinner"></span> Creating account…';

  try {
    const r = await API.signup({ email, username, password, full_name: fullName });
    Auth.set(r.token, r);
    showAuthAlert('signup-alert', 'Account created! Redirecting…', 'success');
    setTimeout(() => showPage('chat'), 700);
  } catch (err) {
    showAuthAlert('signup-alert', err.message, 'error');
  } finally {
    btn.disabled = false; btn.innerHTML = 'Create Account →';
  }
}

async function handleLogin(e) {
  e.preventDefault();
  const btn = document.getElementById('btn-login');
  const email = document.getElementById('li-email').value.trim();
  const password = document.getElementById('li-pass').value;

  document.getElementById('login-alert').className = 'auth-alert';
  if (!email || !password) { showAuthAlert('login-alert', 'Enter email and password.', 'error'); return; }
  btn.disabled = true; btn.innerHTML = '<span class="spinner"></span> Signing in…';

  try {
    const r = await API.login({ email, password });
    Auth.set(r.token, r);
    showAuthAlert('login-alert', 'Welcome back! Redirecting…', 'success');
    setTimeout(() => showPage('chat'), 600);
  } catch (err) {
    showAuthAlert('login-alert', err.message, 'error');
  } finally {
    btn.disabled = false; btn.innerHTML = 'Sign In →';
  }
}

function showAuthAlert(id, msg, type) {
  const el = document.getElementById(id);
  if (el) { el.textContent = msg; el.className = `auth-alert ${type}`; }
}

function logout() {
  API.logout().catch(() => {});
  Auth.clear();
  localStorage.removeItem('cp_conv');  // clear persisted conversation selection
  chatState.initialized = false;
  chatState.convId = null;
  chatState.taskId = null;
  showPage('landing');
  showToast('Logged out', 'ok');
}

// ── Chat state ─────────────────────────────────────────────────────────────────
const chatState = {
  convId: null, taskId: null, status: 'idle', mode: 'idle',
  eventSource: null, workspace: '',
  toolCount: 0, fileChangeCount: 0, errorCount: 0, iterCount: 0,
  _lastBotMsg: null, rTab: 'activity', initialized: false,
};

const MODEL_MAP = {
  groq:    ['openai/gpt-oss-20b','openai/gpt-oss-120b','qwen/qwen3.8-27b','meta-llama/llama-4-scout-17b-16e-instruct','meta-llama/llama-4-maverick-17b-128e-instruct','gemma2-9b-it'],
  gemini:  ['gemini-2.0-flash-exp','gemini-2.0-flash-lite','gemini-1.5-flash','gemini-1.5-pro','gemini-3.8-flash'],
  openai:  ['gpt-4o-mini','gpt-4o','gpt-3.5-turbo'],
  openrouter: ['meta-llama/llama-3.3-70b-instruct','openai/gpt-4o-mini','anthropic/claude-3.5-sonnet'],
  ollama:  ['llama3.2','mistral','codellama'],
  custom:  [],
};

// ── Chat init (once) ───────────────────────────────────────────────────────────
async function initChat() {
  if (chatState.initialized) { syncUserDisplay(); return; }
  chatState.initialized = true;
  syncUserDisplay();
  setupInput();
  setupConvSearch();
  await checkHealth();

  // Validate the stored token on boot — expired/invalid → back to login
  try {
    await API.me();
  } catch (err) {
    if (String(err.message).includes('Session expired')) return;  // api.js already redirected
    showToast('Session invalid — please sign in again.', 'err');
    Auth.clear();
    showPage('login');
    return;
  }

  await loadWorkspace();
  await loadConversations();

  // Restore the last-opened conversation after refresh
  const savedConv = localStorage.getItem('cp_conv');
  if (savedConv && !chatState.convId) {
    // Verify it still exists in the user's list before opening
    try {
      const convs = await API.listConversations();
      if (convs.some(c => c.id === savedConv)) {
        await openConversation(savedConv);
      } else {
        localStorage.removeItem('cp_conv');
      }
    } catch { /* list already rendered — skip restore */ }
  }
  loadFileTree();
}

function syncUserDisplay() {
  const user = Auth.user;
  if (user) {
    const nameEl = document.getElementById('tb-title');
    if (nameEl) nameEl.textContent = `CodePilot Agent`;
    // Update sidebar footer with user info if wanted
  }
}

// ── Health ─────────────────────────────────────────────────────────────────────
async function checkHealth() {
  try {
    const h = await API.health();
    const badge = document.getElementById('api-badge');
    const prov = h.active_provider || 'groq';
    const provLabel = prov === 'gemini' ? '✦ Gemini' : '⚡ Groq';
    if (h.api_key_configured) { badge.className = 'tb-badge tb-ok'; badge.textContent = `${provLabel}: ${h.model}`; }
    else { badge.className = 'tb-badge tb-warn'; badge.textContent = `${provLabel}: key missing`; }
  } catch {
    const badge = document.getElementById('api-badge');
    if (badge) { badge.className = 'tb-badge tb-err'; badge.textContent = 'Backend offline'; }
  }
}

// ── Workspace ──────────────────────────────────────────────────────────────────
async function loadWorkspace() {
  try {
    const ws = await API.getWorkspace();
    chatState.workspace = ws.path || '';
    document.getElementById('ws-path-label').textContent = ws.path || '(none)';
    document.getElementById('ws-path-label').title = ws.path || '';
  } catch {}
}
function openWorkspaceModal() { document.getElementById('ws-input').value = chatState.workspace; document.getElementById('ws-modal').classList.add('open'); }
function closeWorkspaceModal() { document.getElementById('ws-modal').classList.remove('open'); }
async function applyWorkspace() {
  const p = document.getElementById('ws-input').value.trim();
  if (!p) return;
  try {
    const r = await API.setWorkspace(p);
    chatState.workspace = r.workspace;
    document.getElementById('ws-path-label').textContent = r.workspace;
    closeWorkspaceModal(); loadFileTree(); showToast('Workspace updated', 'ok');
  } catch (e) { showToast('Invalid path: ' + e.message, 'err'); }
}

// ── File explorer ──────────────────────────────────────────────────────────────
async function loadFileTree() {
  const tree = document.getElementById('file-tree');
  if (!tree) return;
  tree.innerHTML = '<div style="font-size:10px;color:var(--txt3)">Loading…</div>';
  try {
    const d = await API.listFiles('', 3);
    tree.innerHTML = '';
    renderTree(tree, d.files || [], 0);
  } catch { tree.innerHTML = '<div style="font-size:10px;color:var(--txt3)">Could not load files.</div>'; }
}
function renderTree(parent, items, depth) {
  items.forEach(item => {
    const el = document.createElement('div');
    el.className = 'tree-item';
    el.style.paddingLeft = (depth * 11 + 4) + 'px';
    if (item.type === 'directory') {
      el.innerHTML = `<span class="ti-icon">📁</span><span>${esc(item.name)}</span>`;
      el.onclick = () => { const c = el.nextElementSibling; if (c?.classList.contains('tree-children')) { c.style.display = c.style.display === 'none' ? '' : 'none'; el.querySelector('.ti-icon').textContent = c.style.display === 'none' ? '📁' : '📂'; } };
      parent.appendChild(el);
      if (item.children?.length) { const sub = document.createElement('div'); sub.className = 'tree-children'; renderTree(sub, item.children, depth + 1); parent.appendChild(sub); }
    } else {
      el.innerHTML = `<span class="ti-icon">${fileIcon(item.name)}</span><span>${esc(item.name)}</span>`;
      el.onclick = () => previewFile(item.path);
      parent.appendChild(el);
    }
  });
}
function fileIcon(n) {
  const e = n.split('.').pop().toLowerCase();
  return {py:'🐍',js:'📜',ts:'📘',html:'🌐',css:'🎨',json:'{}',md:'📝',txt:'📄',sh:'🔧',bat:'🔧',sql:'🗄',yml:'⚙',yaml:'⚙',toml:'⚙'}[e] || '📄';
}
async function previewFile(path) {
  try {
    const f = await API.readFile(path);
    const m = document.createElement('div');
    m.className = 'modal-overlay open';
    m.innerHTML = `<div class="modal-box" style="width:680px;max-width:95vw"><div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:9px"><span style="font-family:var(--font);font-size:11px;color:var(--txt2)">${esc(path)}</span><button class="sm-close" onclick="this.closest('.modal-overlay').remove()">✕</button></div><div class="terminal-panel" style="max-height:63vh">${esc(f.content)}</div></div>`;
    m.onclick = e => { if (e.target === m) m.remove(); };
    document.body.appendChild(m);
  } catch (e) { showToast('Cannot read: ' + e.message, 'err'); }
}

// ── Conversations ──────────────────────────────────────────────────────────────
async function loadConversations() {
  try {
    renderConvList(await API.listConversations());
  } catch (err) {
    // 401 handled by api.js (redirect); surface other errors
    if (!String(err.message).includes('Session expired')) {
      showToast('Could not load conversations: ' + err.message, 'err');
    }
  }
}
function renderConvList(convs) {
  const el = document.getElementById('conv-list');
  if (!el) return;
  el.innerHTML = '';
  if (!convs.length) { el.innerHTML = '<div style="padding:9px 7px;font-size:10px;color:var(--txt3)">No conversations yet</div>'; return; }
  convs.forEach(c => {
    const div = document.createElement('div');
    div.className = 'conv-item' + (c.id === chatState.convId ? ' active' : '');
    div.dataset.id = c.id;
    div.innerHTML = `<span style="font-size:11px">💬</span><span class="c-title">${esc(c.title)}</span><button class="c-del" onclick="delConv('${c.id}',event)">✕</button>`;
    div.addEventListener('click', e => { if (!e.target.classList.contains('c-del')) openConversation(c.id); });
    el.appendChild(div);
  });
}
async function openConversation(id) {
  chatState.convId = id;
  localStorage.setItem('cp_conv', id);  // persist across refresh
  document.querySelectorAll('.conv-item').forEach(e => e.classList.toggle('active', e.dataset.id === id));
  hideWelcome();
  document.getElementById('messages').innerHTML = '';
  try {
    const conv = await API.getConversation(id);
    document.getElementById('tb-title').textContent = conv.title;
    conv.messages.forEach(m => {
      if (m.role === 'user') appendUserMsg(m.content, false);
      else if (m.role === 'assistant' && m.message_type === 'approval') appendApprovalCard(JSON.parse(m.metadata_json || '{}'), false);
      else if (m.role === 'assistant') appendBotMsg(m.content, false, 'chat');
    });
    scrollMsgs();
  } catch (e) { showToast('Could not load conversation', 'err'); }
}
async function newConversation() {
  try {
    const c = await API.createConversation({ title: 'New Chat', workspace_path: chatState.workspace });
    chatState.convId = c.id;
    localStorage.setItem('cp_conv', c.id);  // persist
    await loadConversations();
    clearChat(); document.getElementById('tb-title').textContent = 'New Chat'; resetPanels();
  } catch (e) { showToast('Failed', 'err'); }
}
async function delConv(id, e) {
  e.stopPropagation();
  if (!confirm('Delete this conversation?')) return;
  try {
    await API.deleteConversation(id);
    if (chatState.convId === id) {
      chatState.convId = null;
      localStorage.removeItem('cp_conv');  // clear persisted selection
      clearChat();
    }
    await loadConversations();
  } catch { showToast('Delete failed', 'err'); }
}
function clearChat() {
  document.getElementById('messages').innerHTML = '';
  document.getElementById('welcome').classList.remove('hidden');
  document.getElementById('tb-title').textContent = 'CodePilot Agent';
}

// ── Send message ───────────────────────────────────────────────────────────────
async function sendMessage() {
  const ta = document.getElementById('prompt');
  const prompt = ta.value.trim();
  if (!prompt) return;
  if (chatState.status === 'running') { showToast('Agent is running. Wait or Stop.', 'warn'); return; }

  if (!chatState.convId) {
    try {
      const c = await API.createConversation({ title: prompt.slice(0, 55) + (prompt.length > 55 ? '…' : ''), workspace_path: chatState.workspace });
      chatState.convId = c.id;
      localStorage.setItem('cp_conv', c.id);  // persist selection
      loadConversations().catch(() => {});
    } catch (e) { showToast('Could not start: ' + e.message, 'err'); return; }
  }

  ta.value = ''; ta.style.height = 'auto';
  hideWelcome();
  appendUserMsg(prompt, true);
  chatState.status = 'running';
  setRunning(true); resetPanels();
  const tid = appendTyping();

  try {
    const task = await API.createTask({ prompt, conversation_id: chatState.convId, workspace_path: chatState.workspace });
    chatState.taskId = task.id;
    setAgentStatus('running', prompt);
    document.getElementById('tb-title').textContent = prompt.slice(0, 50) + (prompt.length > 50 ? '…' : '');
    subscribeSSE(task.id, tid);
    loadConversations().catch(() => {});
  } catch (err) {
    removeTyping(tid); setRunning(false); chatState.status = 'idle';
    appendBotMsg(`**Could not start task:** ${err.message}\n\nCheck your API key in Settings.`, true, 'chat');
    showToast(err.message, 'err');
  }
}

// ── SSE ────────────────────────────────────────────────────────────────────────
function subscribeSSE(taskId, typingId) {
  if (chatState.eventSource) { chatState.eventSource.close(); chatState.eventSource = null; }
  const es = new EventSource(`/api/agent/tasks/${taskId}/events`);
  chatState.eventSource = es;
  let typingGone = false;
  function dropTyping() { if (!typingGone) { typingGone = true; removeTyping(typingId); } }
  es.onmessage = e => {
    try {
      const d = JSON.parse(e.data);
      if (['agent_message','tool_started','task_completed','task_failed'].includes(d.type)) dropTyping();
      handleEvent(d);
    } catch {}
  };
  es.onerror = () => {
    dropTyping(); es.close(); chatState.eventSource = null;
    if (chatState.status === 'running') {
      chatState.status = 'idle'; setRunning(false);
      appendBotMsg('**Connection to agent lost.** The task may have completed — scroll up or refresh.', true, 'task');
    }
  };
}

// ── Event handler ──────────────────────────────────────────────────────────────
function handleEvent(d) {
  switch (d.type) {
    case 'heartbeat': break;
    case 'agent_started':
      chatState.mode = d.mode || 'task'; updateModeBadge(d.mode || 'task');
      setAgentStatusDot('running');
      addLog('Started', d.mode === 'chat' ? 'chat mode' : d.mode === 'factory' ? 'factory pipeline' : 'task mode — autonomous');
      break;
    case 'factory_launched':
      addLog('🏭 Factory launched', `${d.project_name || 'Project'} (${(d.project_id || '').slice(0, 8)})`);
      if (d.project_id) localStorage.setItem('ff_last_project', d.project_id);
      showToast(`Factory started: ${d.project_name || 'Project'}`, 'ok');
      break;
    case 'inspecting': addLog('Inspecting workspace', d.message || ''); break;
    case 'workspace_inspected': addLog('Workspace', (d.project_type || 'project') + (d.languages?.length ? ` (${d.languages.join(', ')})` : '')); break;
    case 'planning': addLog('Planning', d.message || ''); break;
    case 'rate_limiting':
      addLog('⏳ Rate limited', d.message || 'Waiting for API quota…');
      // Show a subtle status update in the topbar so user knows we're not stuck
      {const b = document.getElementById('api-badge'); if (b) { b.className='tb-badge tb-warn'; b.textContent='⏳ Rate limited…'; }}
      break;
    case 'plan_generated': case 'plan_updated': renderPlan(d.plan || []); break;
    case 'replan_triggered':
      if (d.plan) renderPlan(d.plan);
      addLog(`↻ Replan #${d.attempt || 1}`, `${d.failed_tool || 'tool'} failed — revising plan`);
      break;
    case 'context_compacted':
      addLog('🗜 Compacted', `${d.messages_before || '?'} → ${d.messages_after || '?'} msgs (~${d.tokens_saved || 0} tokens freed)`);
      break;
    case 'rag_context': addLog('RAG', `${d.chunks} relevant chunks retrieved`); break;
    case 'iteration_started':
      chatState.iterCount = d.iteration;
      document.getElementById('stat-iters').textContent = d.iteration;
      document.getElementById('as-iter').textContent = `${d.iteration}/${d.max}`;
      break;
    case 'agent_message':
      if (d.content?.trim()) { chatState._lastBotMsg = d.content; appendBotMsg(d.content, true, d.mode || 'task'); }
      break;
    case 'tool_started':
      chatState.toolCount++; document.getElementById('stat-tools').textContent = chatState.toolCount;
      addToolCard(d); addLog('Tool: ' + d.tool, sumArgs(d.arguments));
      if (['run_command','run_tests'].includes(d.tool)) switchRTab('terminal');
      break;
    case 'tool_completed':
      updateToolCard(d.tool, d.status, d.duration, d.result_summary);
      if (d.status === 'failed') { chatState.errorCount++; document.getElementById('stat-errors').textContent = chatState.errorCount; addLog('✗ ' + d.tool, d.result_summary || ''); }
      else addLog('✓ ' + d.tool, d.result_summary || '');
      break;
    case 'tool_rejected': updateToolCard(d.tool, 'rejected', 0, d.reason); addLog('Rejected: ' + d.tool, d.reason || ''); break;
    case 'terminal_output':
      appendTerminal(d.command || '', d.stdout || '', d.stderr || '', d.exit_code);
      break;
    case 'approval_requested':
      appendApprovalCard(d, true); addLog('Approval needed', d.summary || d.tool); switchRTab('activity');
      break;
    case 'approval_approved': addLog('Approved', d.tool || ''); break;
    case 'approval_rejected': case 'approval_timeout': addLog('Rejected', d.tool || ''); break;
    case 'task_completed': {
      chatState.status = 'idle'; chatState.mode = 'idle';
      setRunning(false); setAgentStatusDot('completed'); updateModeBadge('idle');
      // Restore api badge after rate-limiting
      checkHealth().catch(() => {});
      const files = [
        ...(d.files_created || []).map(f => ({path:f,type:'created'})),
        ...(d.files_modified || []).map(f => ({path:f,type:'modified'})),
        ...(d.files_deleted || []).map(f => ({path:f,type:'deleted'})),
        ...(d.files_moved || []).map(f => ({path:f,type:'moved'})),
      ];
      chatState.fileChangeCount = files.length;
      document.getElementById('stat-files').textContent = files.length;
      renderFileChanges(files);
      if (files.length) { switchRTab('changes'); loadFileTree(); }
      const resp = d.final_response || '';
      if (resp.trim() && resp !== chatState._lastBotMsg) appendBotMsg(resp, true, d.mode || 'task');
      chatState._lastBotMsg = null;
      addLog('Completed', `${d.iterations || 1} iteration(s)`);
      loadConversations().catch(() => {});
      break;
    }
    case 'task_failed':
      chatState.status = 'idle'; chatState.mode = 'idle';
      setRunning(false); setAgentStatusDot('failed'); updateModeBadge('idle');
      chatState._lastBotMsg = null;
      checkHealth().catch(() => {});
      appendBotMsg(`**Task failed:** ${d.error || 'Unknown error'}\n\nCheck Settings — your API key and model must be correct.`, true, 'task');
      addLog('Failed', d.error || '');
      break;
    case 'task_cancelled':
      chatState.status = 'idle'; chatState.mode = 'idle';
      setRunning(false); setAgentStatusDot('cancelled'); updateModeBadge('idle');
      chatState._lastBotMsg = null;
      appendBotMsg('**Task was cancelled.**', true, 'task');
      addLog('Cancelled', '');
      break;
  }
}

// ── Message rendering ──────────────────────────────────────────────────────────
function hideWelcome() { document.getElementById('welcome')?.classList.add('hidden'); }
function appendUserMsg(text, animate) {
  const wrap = document.createElement('div'); wrap.className = 'msg-wrap';
  wrap.innerHTML = `<div class="msg-row user-row" ${animate?'style="animation:toast-in .18s"':''}><div class="msg-av user">${esc((Auth.user?.username||'U')[0].toUpperCase())}</div><div class="msg-content"><div class="msg-bubble user-bubble">${esc(text)}</div><div class="msg-meta">${ts()}</div></div></div>`;
  document.getElementById('messages').appendChild(wrap);
  if (animate) scrollMsgs();
}
function appendBotMsg(text, animate, mode) {
  const isTask = mode === 'task';
  const wrap = document.createElement('div'); wrap.className = 'msg-wrap';
  const badge = isTask ? `<div class="msg-mode">⚡ Agent Task</div>` : '';
  wrap.innerHTML = `<div class="msg-row" ${animate?'style="animation:toast-in .18s"':''}><div class="msg-av ${isTask?'task-bot':'bot'}">${isTask?'⚡':'🤖'}</div><div class="msg-content">${badge}<div class="msg-bubble bot-bubble ${isTask?'task-bubble':''}">${renderMarkdown(text)}</div><div class="msg-meta">${ts()}${isTask?' · autonomous':''}</div></div></div>`;
  document.getElementById('messages').appendChild(wrap);
  if (animate) scrollMsgs();
}
function appendTyping() {
  const id = 'typ-' + Date.now();
  const wrap = document.createElement('div'); wrap.className = 'msg-wrap'; wrap.id = id;
  wrap.innerHTML = `<div class="msg-row"><div class="msg-av bot">🤖</div><div class="msg-content"><div class="msg-bubble bot-bubble"><div class="typing-ind"><span></span><span></span><span></span></div></div></div></div>`;
  document.getElementById('messages').appendChild(wrap); scrollMsgs(); return id;
}
function removeTyping(id) { document.getElementById(id)?.remove(); }
function appendApprovalCard(d, animate) {
  const id = d.approval_id || '';
  const wrap = document.createElement('div'); wrap.className = 'msg-wrap';
  const args = d.arguments ? JSON.stringify(d.arguments, null, 2) : '';
  wrap.innerHTML = `<div class="msg-row" ${animate?'style="animation:toast-in .18s"':''}><div class="msg-av bot">⚠️</div><div class="msg-content"><div class="approval-card" id="appr-${id}"><div class="appr-hd"><span class="appr-title">Approval Required</span><span class="risk-chip">${esc((d.risk||'high').toUpperCase())}</span></div><div class="appr-body"><strong>${esc(d.tool||'')}</strong> — ${esc(d.summary||'')}</div>${args?`<div class="appr-cmd">${esc(args)}</div>`:''}<div class="appr-btns"><button class="btn-approve" onclick="decide('${id}','approved')">✓ Approve</button><button class="btn-reject" onclick="decide('${id}','rejected')">✕ Reject</button></div></div></div></div>`;
  document.getElementById('messages').appendChild(wrap);
  if (animate) scrollMsgs();
}
async function decide(id, decision) {
  try {
    await API.decideApproval(id, decision);
    const card = document.getElementById(`appr-${id}`);
    if (card) {
      card.style.opacity = '.6'; card.style.pointerEvents = 'none';
      const btns = card.querySelector('.appr-btns');
      if (btns) btns.innerHTML = `<span style="font-size:11px;font-weight:700;color:${decision==='approved'?'var(--green)':'var(--red)'}">${decision==='approved'?'✓ Approved':'✕ Rejected'}</span>`;
    }
    showToast(`Operation ${decision}`, decision === 'approved' ? 'ok' : 'warn');
  } catch (e) { showToast('Failed: ' + e.message, 'err'); }
}
function scrollMsgs() { const m = document.getElementById('messages'); requestAnimationFrame(() => m.scrollTop = m.scrollHeight); }

// ── Terminal ───────────────────────────────────────────────────────────────────
function appendTerminal(cmd, stdout, stderr, exitCode) {
  const panel = document.getElementById('terminal-output');
  if (panel.querySelector('[style*="No commands"]')) panel.innerHTML = '';
  const div = document.createElement('div'); div.style.borderBottom = '1px solid rgba(255,255,255,.04)'; div.style.paddingBottom = '5px'; div.style.marginBottom = '5px';
  div.innerHTML = (cmd ? `<div class="term-cmd">$ ${esc(cmd)}</div>` : '') + (stdout ? `<div style="color:#c9d1d9">${esc(stdout.slice(0,3000))}</div>` : '') + (stderr ? `<div class="term-err">${esc(stderr.slice(0,2000))}</div>` : '') + `<div class="${exitCode===0?'term-ok':'term-err'}">${exitCode===0?'✓ exit 0':'✗ exit '+exitCode}</div>`;
  panel.appendChild(div); panel.scrollTop = panel.scrollHeight;
}
function clearTerminal() { document.getElementById('terminal-output').innerHTML = '<span style="color:var(--txt3)">Cleared.</span>'; }

// ── Activity panel ─────────────────────────────────────────────────────────────
function resetPanels() {
  chatState.toolCount = chatState.fileChangeCount = chatState.errorCount = chatState.iterCount = 0;
  chatState._lastBotMsg = null;
  ['stat-tools','stat-files','stat-iters','stat-errors'].forEach(id => { const e = document.getElementById(id); if (e) e.textContent = '0'; });
  const alog = document.getElementById('activity-log'); if (alog) alog.innerHTML = '';
  const pc = document.getElementById('plan-container'); if (pc) pc.innerHTML = '<div style="font-size:10px;color:var(--txt3);padding:7px 0">Plan appears when a task starts.</div>';
  const tc = document.getElementById('tools-container'); if (tc) tc.innerHTML = '<div style="font-size:10px;color:var(--txt3);padding:7px 0">Tool executions appear here.</div>';
  const cc = document.getElementById('changes-container'); if (cc) cc.innerHTML = '<div style="font-size:10px;color:var(--txt3);padding:7px 0">File changes appear here.</div>';
  setAgentStatus('idle', '');
}
function addLog(title, detail) {
  const log = document.getElementById('activity-log'); if (!log) return;
  const el = document.createElement('div'); el.className = 'log-line';
  el.innerHTML = `<strong style="color:var(--txt)">${esc(title)}</strong>${detail?`<span>${esc(detail.slice(0,70))}</span>`:''}`;
  log.appendChild(el); log.scrollTop = log.scrollHeight;
}
function setAgentStatus(status, prompt) {
  const dot = document.getElementById('as-dot'); const lbl = document.getElementById('as-label');
  const pr = document.getElementById('as-prompt'); const mb = document.getElementById('as-mode-badge');
  if (dot) dot.className = `as-dot ${status}`;
  if (lbl) lbl.textContent = status.charAt(0).toUpperCase() + status.slice(1);
  if (pr) pr.textContent = prompt ? prompt.slice(0, 70) : '';
  if (mb) mb.style.display = status === 'running' ? 'inline-flex' : 'none';
}
function setAgentStatusDot(status) {
  const dot = document.getElementById('as-dot'); const lbl = document.getElementById('as-label');
  if (dot) dot.className = `as-dot ${status}`;
  if (lbl) lbl.textContent = status.charAt(0).toUpperCase() + status.slice(1);
}
function renderPlan(steps) {
  const c = document.getElementById('plan-container'); if (!c) return; c.innerHTML = '';
  if (!steps?.length) return;
  const icons = {completed:'✅',in_progress:'🔄',pending:'○',failed:'❌',skipped:'⏭'};
  steps.forEach(s => { const el = document.createElement('div'); el.className = 'plan-step'; const cls = s.status==='completed'?'done':s.status==='in_progress'?'active':''; el.innerHTML = `<span class="ps-icon">${icons[s.status]||'○'}</span><span class="ps-desc ${cls}">${esc(s.description)}</span>`; c.appendChild(el); });
}
function addToolCard(d) {
  const c = document.getElementById('tools-container'); if (!c) return;
  if (c.querySelector('[style*="appear"]')) c.innerHTML = '';
  const card = document.createElement('div'); card.className = 'tool-card'; card.dataset.tool = d.tool;
  const args = d.arguments ? JSON.stringify(d.arguments, null, 2) : '';
  card.innerHTML = `<div class="tc-head" onclick="this.nextElementSibling.classList.toggle('open')"><span style="font-size:9px;color:${({low:'var(--green)',medium:'var(--amber)',high:'var(--red)'})[d.risk||'low']}">●</span><span class="tc-name">${esc(d.tool)}</span><span class="tc-chip chip-run">running</span></div><div class="tc-body"><div class="tc-label">Arguments</div><div class="tc-code">${esc(args)}</div><div class="tc-dur">Running…</div></div>`;
  c.insertBefore(card, c.firstChild);
}
function updateToolCard(tool, status, duration, summary) {
  const cards = Array.from(document.querySelectorAll(`.tool-card[data-tool="${tool}"]`));
  const card = cards.find(c => c.querySelector('.chip-run')); if (!card) return;
  const chip = card.querySelector('.tc-chip');
  chip.className = `tc-chip ${status==='completed'?'chip-ok':status==='failed'?'chip-err':'chip-rej'}`;
  chip.textContent = status.charAt(0).toUpperCase() + status.slice(1);
  const dur = card.querySelector('.tc-dur');
  if (dur) dur.textContent = (duration ? `${duration.toFixed(2)}s — ` : '') + (summary || '');
}
function renderFileChanges(files) {
  const c = document.getElementById('changes-container'); if (!c) return; c.innerHTML = '';
  if (!files.length) { c.innerHTML = '<div style="font-size:10px;color:var(--txt3);padding:7px 0">No file changes.</div>'; return; }
  files.forEach(f => { const el = document.createElement('div'); el.className = 'fc-item'; el.innerHTML = `<span class="fc-badge fc-${f.type}">${f.type}</span><span class="fc-path" title="${esc(f.path)}">${esc(f.path)}</span>`; c.appendChild(el); });
}
function updateModeBadge(mode) {
  const b = document.getElementById('mode-badge'); if (!b) return;
  if (mode==='chat') { b.className='tb-badge tb-chat'; b.textContent='💬 Chat'; }
  else if (mode==='factory') { b.className='tb-badge tb-task'; b.textContent='🏭 Factory'; }
  else if (mode==='task') { b.className='tb-badge tb-task'; b.textContent='⚡ Task Mode'; }
  else { b.className='tb-badge tb-idle'; b.textContent='Ready'; }
}

// ── Stop agent ─────────────────────────────────────────────────────────────────
async function stopAgent() {
  if (!chatState.taskId) return;
  try { await API.cancelTask(chatState.taskId); showToast('Cancellation requested', 'warn'); }
  catch (e) { showToast('Cancel failed: ' + e.message, 'err'); }
}

// ── UI state ───────────────────────────────────────────────────────────────────
function setRunning(running) {
  const send = document.getElementById('btn-send');
  const stopIn = document.getElementById('btn-stop-input');
  const stopTop = document.getElementById('btn-stop-top');
  const ta = document.getElementById('prompt');
  if (send) send.disabled = running;
  if (ta) ta.disabled = running;
  if (stopIn) stopIn.classList.toggle('show', running);
  if (stopTop) stopTop.style.display = running ? 'inline-flex' : 'none';
}

// ── Panel tabs ─────────────────────────────────────────────────────────────────
function switchRTab(tab) {
  chatState.rTab = tab;
  document.querySelectorAll('.r-tab').forEach(t => t.classList.toggle('active', t.dataset.tab === tab));
  document.querySelectorAll('.r-pane').forEach(p => p.classList.toggle('show', p.dataset.pane === tab));
}
function toggleRight() { document.getElementById('right')?.classList.toggle('closed'); }
function switchSidebarView(view) {
  document.querySelectorAll('.sf-btn').forEach(b => b.classList.toggle('active', b.dataset.view === view));
  if (view === 'files') {
    document.getElementById('right')?.classList.remove('closed');
    switchRTab('explorer');
    loadFileTree();
  } else if (view === 'chat') {
    switchRTab('activity');
  }
}

// ── Settings ───────────────────────────────────────────────────────────────────
let _selProv = 'groq';

async function openSettings() {
  document.getElementById('settings-overlay').classList.add('open');
  try {
    const s = await API.getSettings();
    // Behaviour settings
    document.getElementById('s-maxiter').value = s.max_iterations || 12;
    document.getElementById('s-timeout').value = s.command_timeout || 30;
    document.getElementById('s-appr-high').checked = s.require_approval_high === 'true';
    document.getElementById('s-appr-med').checked = s.require_approval_medium === 'true';

    // Active provider
    _selProv = s.active_provider || 'groq';
    updateProvTabs();

    // Groq fields
    const groqModel = document.getElementById('s-groq-model');
    if (groqModel) {
      groqModel.innerHTML = (s.groq_models || MODEL_MAP.groq)
        .map(m => `<option value="${m}" ${m === s.groq_model ? 'selected' : ''}>${m}</option>`).join('');
    }
    const groqStatus = document.getElementById('s-groq-status');
    if (groqStatus) groqStatus.innerHTML = s.groq_configured
      ? '<span style="color:var(--green)">✓ Configured</span>'
      : '<span style="color:var(--amber)">⚠ Key not set</span>';

    // Gemini fields
    const gemModel = document.getElementById('s-gemini-model');
    if (gemModel) {
      gemModel.innerHTML = (s.gemini_models || MODEL_MAP.gemini)
        .map(m => `<option value="${m}" ${m === s.gemini_model ? 'selected' : ''}>${m}</option>`).join('');
    }
    const gemStatus = document.getElementById('s-gemini-status');
    if (gemStatus) gemStatus.innerHTML = s.gemini_configured
      ? '<span style="color:var(--green)">✓ Configured</span>'
      : '<span style="color:var(--amber)">⚠ Key not set</span>';

    try { const db = await API.getDbInfo(); document.getElementById('s-db-info').textContent = `${db.path} (${db.size_kb} KB)`; } catch {}
  } catch (e) { showToast('Failed to load settings', 'err'); }
}

function closeSettings() { document.getElementById('settings-overlay').classList.remove('open'); }

function selectProvider(p) {
  _selProv = p;
  updateProvTabs();
  // Show/hide provider-specific panels
  document.querySelectorAll('.prov-panel').forEach(el =>
    el.style.display = el.dataset.panel === p ? 'block' : 'none');
}

function updateProvTabs() {
  document.querySelectorAll('.prov-tab').forEach(t => t.classList.toggle('active', t.dataset.prov === _selProv));
  document.querySelectorAll('.prov-panel').forEach(el =>
    el.style.display = el.dataset.panel === _selProv ? 'block' : 'none');
}

function updateModelList(prov, current) {
  // legacy fallback — now handled per-panel
  const sel = document.getElementById('s-model'); if (!sel) return;
  const models = MODEL_MAP[prov] || [];
  sel.innerHTML = models.map(m => `<option value="${m}" ${m===current?'selected':''}>${m}</option>`).join('');
  if (current && !models.includes(current)) sel.innerHTML += `<option value="${current}" selected>${current}</option>`;
}

async function saveProvider() {
  const groqKey   = (document.getElementById('s-groq-key')   || {}).value?.trim() || '';
  const groqModel = (document.getElementById('s-groq-model') || {}).value || '';
  const gemKey    = (document.getElementById('s-gemini-key')   || {}).value?.trim() || '';
  const gemModel  = (document.getElementById('s-gemini-model') || {}).value || '';

  try {
    await API.updateProvider({
      provider:       _selProv,
      groq_api_key:   groqKey,
      groq_model:     groqModel,
      gemini_api_key: gemKey,
      gemini_model:   gemModel,
    });
    showToast(`${_selProv === 'gemini' ? 'Gemini' : 'Groq'} settings saved`, 'ok');
    await checkHealth();
  } catch (e) { showToast('Failed: ' + e.message, 'err'); }
}

async function saveGeneralSettings() {
  const pairs = [
    ['max_iterations', document.getElementById('s-maxiter').value],
    ['command_timeout', document.getElementById('s-timeout').value],
    ['require_approval_high',  document.getElementById('s-appr-high').checked ? 'true' : 'false'],
    ['require_approval_medium', document.getElementById('s-appr-med').checked ? 'true' : 'false'],
  ];
  try { for (const [k, v] of pairs) await API.saveSetting(k, v); showToast('Settings saved', 'ok'); }
  catch (e) { showToast('Failed: ' + e.message, 'err'); }
}

async function testLLM() {
  // Test the currently selected provider tab
  return testProvider(_selProv);
}

async function testProvider(provider) {
  const btnId = provider === 'gemini' ? 'btn-test-gemini' : 'btn-test-groq';
  const btn = document.getElementById(btnId) || document.getElementById('btn-test-llm');
  if (btn) { btn.disabled = true; btn.textContent = 'Testing…'; }
  try {
    const r = await API.testProvider(provider);
    const msg = r.status === 'connected' ? `${provider}: connected (${r.model})` : `${provider}: ${r.message}`;
    showToast(msg, r.status === 'connected' ? 'ok' : 'err');
  } catch (e) { showToast(`${provider} error: ${e.message}`, 'err'); }
  finally { if (btn) { btn.disabled = false; btn.textContent = `Test ${provider.charAt(0).toUpperCase()+provider.slice(1)}`; } }
}

// ── Input helpers ──────────────────────────────────────────────────────────────
function setupInput() {
  const ta = document.getElementById('prompt'); if (!ta) return;
  ta.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendMessage(); } });
  ta.addEventListener('input', function() { this.style.height = 'auto'; this.style.height = Math.min(this.scrollHeight, 170) + 'px'; });
}
function setupConvSearch() {
  const el = document.getElementById('conv-search'); if (!el) return;
  el.addEventListener('input', function() { const q = this.value.toLowerCase(); document.querySelectorAll('.conv-item').forEach(e => { e.style.display = e.querySelector('.c-title').textContent.toLowerCase().includes(q) ? '' : 'none'; }); });
}
function setPrompt(text) { hideWelcome(); const ta = document.getElementById('prompt'); if (ta) { ta.value = text; ta.focus(); } }

// ── API client adds missing auth header ────────────────────────────────────────
// (patch API.apiFetch to include Bearer token when logged in)
(function patchAPI() {
  const orig = window._apiFetchOrig || (window._apiFetchOrig = null);
  // The api.js uses apiFetch; we need to override it to add auth
  if (typeof apiFetch === 'function') {
    const _orig = apiFetch;
    window.apiFetch = function(path, options = {}) {
      const token = Auth.token;
      if (token) {
        options.headers = { ...options.headers, 'Authorization': `Bearer ${token}` };
      }
      return _orig(path, options);
    };
    // Rebind API methods to use new apiFetch
    // (they already reference the module-level apiFetch via closure — this won't work)
    // So we patch a global interceptor instead via fetch
  }
})();

// ── Fetch interceptor — inject auth header on all /api/ calls ─────────────────
(function patchFetch() {
  const _orig = window.fetch;
  window.fetch = function(input, init = {}) {
    const token = Auth.token;
    if (token && typeof input === 'string' && input.includes('/api/')) {
      init.headers = { ...(init.headers || {}), 'Authorization': `Bearer ${token}` };
    }
    return _orig.call(this, input, init);
  };
})();

// ── Toast ──────────────────────────────────────────────────────────────────────
function showToast(msg, type = 'ok') {
  const c = document.getElementById('toasts'); if (!c) return;
  const t = document.createElement('div'); t.className = `toast ${type}`;
  t.innerHTML = `<span>${{ok:'✅',err:'❌',warn:'⚠️'}[type]||''}</span><span>${esc(msg)}</span>`;
  c.appendChild(t); setTimeout(() => t.remove(), 3200);
}

// ── Utils ──────────────────────────────────────────────────────────────────────
function esc(s) { return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }
function ts() { return new Date().toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'}); }
function sumArgs(args) {
  if (!args) return '';
  if (args.path) return args.path;
  if (args.command) return args.command.slice(0,55);
  if (args.query) return args.query.slice(0,55);
  if (args.summary) return args.summary.slice(0,55);
  return JSON.stringify(args).slice(0,55);
}
