/**
 * Real browser-level acceptance test using Edge (chromium) via puppeteer-core.
 * Covers: P1 auth + conversation persistence across refresh, P2 auth + project + refresh.
 */
const puppeteer = require('puppeteer-core');

const EDGE = 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
const P1 = 'http://127.0.0.1:8000';
const P2 = 'http://127.0.0.1:8010';

const results = [];
function chk(label, cond, detail = '') {
  results.push([label, !!cond, String(detail)]);
  console.log(`  [${cond ? 'PASS' : 'FAIL'}] ${label}${detail ? '  ->  ' + detail : ''}`);
}

const sleep = ms => new Promise(r => setTimeout(r, ms));

(async () => {
  const browser = await puppeteer.launch({
    executablePath: EDGE,
    headless: 'new',
    args: ['--no-sandbox', '--disable-gpu'],
  });

  try {
    // ══════════════════════════════════════════════════════════
    // PROJECT 1 — CodePilot Agent
    // ══════════════════════════════════════════════════════════
    console.log('\n═══ PROJECT 1 — CodePilot Agent ═══');
    const p1 = await browser.newPage();
    await p1.setViewport({ width: 1400, height: 900 });

    // 1. Open landing page
    await p1.goto(P1, { waitUntil: 'networkidle2', timeout: 30000 });
    chk('P1 landing page loads', true, p1.url());

    // 2. Go to signup (showPage directly — router has no hashchange listener)
    await p1.evaluate(() => showPage('signup'));
    await sleep(400);
    const suEmail = `bt${Date.now() % 100000}@cp.dev`;
    const suUser = `bt${Date.now() % 100000}`;

    await p1.waitForSelector('#su-email', { timeout: 10000, visible: true });
    await p1.type('#su-email', suEmail);
    await p1.type('#su-user', suUser);
    await p1.type('#su-pass', 'browsetest1');
    await p1.click('#btn-signup');

    // 3. Wait for redirect to chat
    await p1.waitForFunction(() => location.hash.includes('chat'), { timeout: 15000 });
    await sleep(2500); // let initChat run
    chk('P1 signup → lands in chat', true, suUser);

    // 4. Verify token stored
    const tok1 = await p1.evaluate(() => localStorage.getItem('cp_token'));
    chk('P1 token stored in localStorage', !!tok1, tok1 ? tok1.substring(0, 20) + '…' : 'none');

    // 5. Send message 1
    await p1.waitForSelector('#prompt', { timeout: 10000 });
    await p1.type('#prompt', 'Hello, my name is Tester. Just say hi back.');
    await p1.keyboard.press('Enter');
    // wait for bot response
    await sleep(12000);
    let msgCount1 = await p1.evaluate(() => document.querySelectorAll('#messages .msg-wrap').length);
    chk('P1 message 1 sent + response', msgCount1 >= 2, `${msgCount1} bubbles`);

    // 6. Send message 2
    await p1.type('#prompt', 'What did I say my name was?');
    await p1.keyboard.press('Enter');
    await sleep(12000);
    let msgCount2 = await p1.evaluate(() => document.querySelectorAll('#messages .msg-wrap').length);
    chk('P1 message 2 sent + response', msgCount2 >= 4, `${msgCount2} bubbles`);

    // 7. Verify a conversation was created & selected
    const convId1 = await p1.evaluate(() => localStorage.getItem('cp_conv'));
    chk('P1 conversation persisted (cp_conv)', !!convId1, convId1 ? convId1.substring(0, 8) : 'none');

    // 8. REFRESH the page
    await p1.reload({ waitUntil: 'networkidle2' });
    await sleep(4000);

    // 9. Still authenticated?
    const stillAuth = await p1.evaluate(() => !!localStorage.getItem('cp_token'));
    const notOnLogin = !(await p1.evaluate(() => location.hash.includes('login')));
    chk('P1 still authenticated after refresh', stillAuth && notOnLogin, `hash=${await p1.evaluate(() => location.hash)}`);

    // 10. Conversation restored?
    const convIdAfter = await p1.evaluate(() => localStorage.getItem('cp_conv'));
    chk('P1 conversation id survives refresh', convIdAfter === convId1, convIdAfter ? convIdAfter.substring(0, 8) : 'none');

    // 11. Messages restored on reopen?
    await sleep(4000);
    const restoredMsgs = await p1.evaluate(() => document.querySelectorAll('#messages .msg-wrap').length);
    chk('P1 history restored after refresh', restoredMsgs >= 4, `${restoredMsgs} bubbles`);

    // 12. Open another conversation and come back
    const otherConv = await p1.evaluate(async () => {
      // create a second conversation via API
      const r = await fetch('/api/conversations', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + localStorage.getItem('cp_token') },
        body: JSON.stringify({ title: 'Second Conversation' }),
      });
      return (await r.json()).id;
    });
    chk('P1 second conversation created', !!otherConv, otherConv ? otherConv.substring(0, 8) : 'none');

    // click the second conversation in the sidebar
    await p1.evaluate(() => loadConversations());
    await sleep(1000);
    const clicked = await p1.evaluate((id) => {
      const items = document.querySelectorAll('.conv-item');
      for (const it of items) {
        if (it.dataset.id === id) { it.click(); return true; }
      }
      return false;
    }, otherConv);
    await sleep(2000);
    const msgA = await p1.evaluate(() => document.querySelectorAll('#messages .msg-wrap').length);
    chk('P1 switched to other conversation', clicked && msgA === 0, `${msgA} bubbles (should be 0 — empty conv)`);

    // click back to the first conversation
    const clickedBack = await p1.evaluate((id) => {
      const items = document.querySelectorAll('.conv-item');
      for (const it of items) {
        if (it.dataset.id === id) { it.click(); return true; }
      }
      return false;
    }, convId1);
    await sleep(2000);
    const msgB = await p1.evaluate(() => document.querySelectorAll('#messages .msg-wrap').length);
    chk('P1 switched back — history intact', clickedBack && msgB >= 4, `${msgB} bubbles`);

    await p1.close();

    // ══════════════════════════════════════════════════════════
    // PROJECT 2 — ForgeFlow AI
    // ══════════════════════════════════════════════════════════
    console.log('\n═══ PROJECT 2 — ForgeFlow AI ═══');
    const p2 = await browser.newPage();
    await p2.setViewport({ width: 1400, height: 900 });
    p2.on('dialog', async d => { await d.accept(); });

    // 1. Open app — auth overlay must appear
    await p2.goto(P2, { waitUntil: 'networkidle2', timeout: 30000 });
    await sleep(1000);
    const overlayVisible = await p2.evaluate(() => {
      const o = document.getElementById('auth-overlay');
      return o && o.style.display !== 'none';
    });
    chk('P2 auth overlay shown (not logged in)', overlayVisible);

    // 2. Signup
    const ffEmail = `ff${Date.now() % 100000}@ff.dev`;
    const ffUser = `ff${Date.now() % 100000}`;
    await p2.evaluate(() => switchAuthTab('signup'));
    await p2.waitForSelector('#su-email', { visible: true, timeout: 5000 });
    await p2.type('#su-email', ffEmail);
    await p2.type('#su-user', ffUser);
    await p2.type('#su-pass', 'browsetest1');
    await p2.click('#su-btn');

    // wait for overlay to hide
    await p2.waitForFunction(() => {
      const o = document.getElementById('auth-overlay');
      return !o || o.style.display === 'none';
    }, { timeout: 15000 });
    chk('P2 signup → overlay hidden (logged in)', true, ffUser);

    // 3. Token stored?
    const tok2 = await p2.evaluate(() => localStorage.getItem('ff_token'));
    chk('P2 token stored in localStorage', !!tok2, tok2 ? tok2.substring(0, 20) + '…' : 'none');

    // 4. Create project
    await p2.type('#np-name', 'Browser Test Greeter');
    await p2.type('#np-desc', 'Build a Python module greeter.py with a function greet(name) returning a greeting string. Include pytest tests. Add a README.');
    await p2.click('#np-start');

    // Wait for pipeline to start and project view to show
    await p2.waitForFunction(() => !document.getElementById('view-project').classList.contains('hidden'), { timeout: 30000 });
    chk('P2 project created + view shown', true);

    // 5. Wait for pipeline to complete (poll up to 8 min)
    console.log('    Waiting for pipeline (up to 8 min)…');
    const pipelineDone = await p2.waitForFunction(() => {
      const st = document.getElementById('pw-status');
      return st && ['completed', 'failed'].includes(st.textContent);
    }, { timeout: 480000, polling: 5000 }).then(() => true).catch(() => false);

    const finalStatus = await p2.evaluate(() => document.getElementById('pw-status').textContent);
    chk('P2 pipeline completed', pipelineDone && finalStatus === 'completed', `status=${finalStatus}`);

    // 6. Check artifacts visible
    const reqCount = await p2.evaluate(() => document.querySelectorAll('#req-list .req-item').length);
    chk('P2 requirements rendered in UI', reqCount >= 2, `${reqCount} items`);
    const fileCount = await p2.evaluate(() => document.querySelectorAll('#files-list .file-item').length);
    chk('P2 generated files rendered in UI', fileCount >= 2, `${fileCount} files`);
    const testRows = await p2.evaluate(() => document.querySelectorAll('#test-list .test-row').length);
    chk('P2 tests rendered in UI', testRows >= 2, `${testRows} rows`);
    const docsText = await p2.evaluate(() => document.getElementById('doc-view').textContent);
    chk('P2 documentation rendered', docsText.length > 100, `${docsText.length} chars`);
    const lastProject = await p2.evaluate(() => localStorage.getItem('ff_last_project'));
    chk('P2 last project persisted', !!lastProject, lastProject ? lastProject.substring(0, 8) : 'none');

    // 7. REFRESH — auth + project must be restored
    await p2.reload({ waitUntil: 'networkidle2' });
    await sleep(3000);

    const overlayAfter = await p2.evaluate(() => {
      const o = document.getElementById('auth-overlay');
      const hidden = !o || o.style.display === 'none';
      return hidden;
    });
    chk('P2 auth retained after refresh (no overlay)', overlayAfter);

    const projRestored = await p2.waitForFunction(() => !document.getElementById('view-project').classList.contains('hidden'), { timeout: 15000 }).then(() => true).catch(() => false);
    chk('P2 project restored after refresh', projRestored);

    const titleAfter = await p2.evaluate(() => document.getElementById('pw-title').textContent);
    chk('P2 project details accessible after refresh', titleAfter.includes('Greeter') || titleAfter.length > 0, titleAfter);

    const reqAfter = await p2.evaluate(() => document.querySelectorAll('#req-list .req-item').length);
    chk('P2 requirements still visible after refresh', reqAfter >= 2, `${reqAfter} items`);

    // 8. Protected API works without re-login
    const apiOk = await p2.evaluate(async () => {
      const r = await fetch('http://127.0.0.1:8010/api/projects', {
        headers: { 'Authorization': 'Bearer ' + localStorage.getItem('ff_token') },
      });
      return r.ok ? (await r.json()).length : -1;
    });
    chk('P2 protected API works without re-login', apiOk >= 1, `${apiOk} projects`);

    await p2.close();

    // ══════════════════════════════════════════════════════════
    // SUMMARY
    // ══════════════════════════════════════════════════════════
  } catch (err) {
    console.error('\nTEST RUN ERROR:', err.message);
    chk('Test run completed without crash', false, err.message);
  } finally {
    await browser.close();
  }

  console.log('\n════════════ RESULTS ════════════');
  const pass = results.filter(r => r[1]).length;
  console.log(`  ${pass}/${results.length} PASS`);
  results.forEach(([l, ok, d]) => {
    if (!ok) console.log(`  [FAIL] ${l}  ->  ${d}`);
  });
  process.exit(pass === results.length ? 0 : 1);
})();
