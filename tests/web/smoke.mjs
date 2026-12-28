// End-to-end smoke test of the web app against tools/ui_preview.py (a fake of the whole API).
//
//   node tests/web/smoke.mjs
//
// Starts the preview server on free ports, drives Chromium at 1440x900 (desktop) and as an
// iPhone 15 Pro, and checks: no console errors (the preview sends the real gateway's
// Content-Security-Policy), pairing (wrong code, then #pair=ABCD-EFGH), first-run setup, setup
// closing by itself when it was finished elsewhere, streaming markdown (code block + copy, table),
// thinking collapse/expand, Stop, errors, model switch with progress, sidebar
// search/rename/star/delete, every settings tab, the PC-only controls (shown on the PC, hidden on a
// paired device, which may only rename or remove itself), creating an API key (shown once, no
// cookie), the connection banner, the phone drawer (button + edge swipe) and the composer above the
// on-screen keyboard.
//
// It also plays through what goes wrong in real use: Enter / Shift+Enter, Retry, attaching a picture
// and a failed send, Stop during a slow send, a second message during a slow one, a reply whose
// connection stalls, a reply written out letter by letter (and at once with "Reduce motion", after
// Stop, and when a chat is opened part-way), another device writing in the open chat, renaming while the list refreshes,
// Undo with the keyboard, settings saved (also after Architect restarted), unsaved model settings,
// downloads that stop half-way, a failed llama.cpp install, something else already shared on the
// PC's Tailscale address (replace it or keep both), and the sizes of what a finger taps on.
//
// The phone part runs in Chromium with an iPhone profile, and again in WebKit (Safari's engine)
// when Playwright has it installed ("npx playwright install webkit"). The last part runs the page
// against the real Architect gateway with tools/mockllama.py in place of llama.cpp.
//
// Screenshots go to $ARCHITECT_SHOTS (default /tmp/claude-0/architect-shots/). Exits non-zero on any
// failure. Needs Playwright with Chromium already installed and Python with Architect's requirements
// ($ARCHITECT_PYTHON to pick the interpreter). ARCHITECT_SMOKE_ONLY=name[,name] runs only those parts
// (setup, elsewhere, app, behaviour, reveal, conflict, updates, problems, paired, phone, tools, projects,
// effort, queue, v21, voice, actions, talk, screen, real). The tools part runs at 1440x900 and as an iPhone 15 Pro; ARCHITECT_TOOLS_DESKTOP=1280x800 and
// ARCHITECT_TOOLS_PHONE=390x844 change those sizes for a screenshot review (ARCHITECT_PROJECTS_DESKTOP
// and ARCHITECT_PROJECTS_PHONE for the projects part, which also shows a project at 1,000 px;
// ARCHITECT_EFFORT_DESKTOP and ARCHITECT_EFFORT_PHONE for the thinking part; ARCHITECT_SCREEN_DESKTOP and
// ARCHITECT_SCREEN_PHONE for screen control: the PC's app window and a paired device, scenarios 9 and
// 10). The real part also runs screen control in the real app with a drawn stand-in for the
// desktop (ARCHITECT_TEST_SCREEN=fake; scenario 12).
import { createRequire } from 'node:module';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const SHOTS = process.env.ARCHITECT_SHOTS || '/tmp/claude-0/architect-shots';
const PAIR_CODE = 'ABCD-EFGH';

let playwright;
try {
  playwright = await import('playwright');
} catch {
  playwright = require('playwright'); // global install found through NODE_PATH
}
const { chromium, webkit, devices } = playwright.default || playwright;

// ---------------------------------------------------------------------------------------------
// Harness
// ---------------------------------------------------------------------------------------------

const failures = [];
let passed = 0;
const log = (...a) => console.log(...a);

async function step(page, prefix, name, fn) {
  const t0 = Date.now();
  try {
    await fn();
    passed++;
    log(`  ok   ${prefix} ${name} (${Date.now() - t0} ms)`);
  } catch (err) {
    failures.push(`${prefix} ${name}: ${err.message.split('\n')[0]}`);
    log(`  FAIL ${prefix} ${name}: ${err.message.split('\n').slice(0, 12).join(' | ')}`);
    try { await page.screenshot({ path: path.join(SHOTS, `${prefix}-FAIL-${name.replace(/\W+/g, '-')}.png`) }); } catch { /* page gone */ }
  }
}

function assert(cond, msg) {
  if (!cond) throw new Error(msg);
}

async function shot(page, prefix, name) {
  await page.waitForTimeout(250); // let transitions settle
  await page.screenshot({ path: path.join(SHOTS, `${prefix}-${name}.png`) });
}

function findPython() {
  const home = os.homedir();
  const candidates = [
    process.env.ARCHITECT_PYTHON, process.env.PYTHON,
    path.join(ROOT, '.venv', 'bin', 'python'), path.join(ROOT, '.venv', 'Scripts', 'python.exe'),
    path.join(home, '.venv-architect', 'bin', 'python'), path.join(ROOT, '..', '.venv-architect', 'bin', 'python'),
    'python3', 'python',
  ].filter(Boolean);
  for (const exe of candidates) {
    const r = spawnSync(exe, ['-c', 'import aiohttp, segno'], { stdio: 'ignore' });
    if (r.status === 0) return exe;
  }
  throw new Error('No Python with aiohttp and segno found. Set ARCHITECT_PYTHON.');
}

function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

const servers = [];
async function startPreview(python, flags = []) {
  const port = await freePort();
  const proc = spawn(python, [path.join(ROOT, 'tools', 'ui_preview.py'), '--port', String(port), ...flags], {
    cwd: ROOT, stdio: ['ignore', 'pipe', 'pipe'],
  });
  servers.push(proc);
  let out = '';
  proc.stdout.on('data', (d) => { out += d; });
  proc.stderr.on('data', (d) => { out += d; });
  const base = `http://127.0.0.1:${port}`;
  for (let i = 0; i < 100; i++) {
    if (proc.exitCode !== null) throw new Error(`ui_preview exited early:\n${out}`);
    try {
      const res = await fetch(`${base}/api/ping`);
      if (res.ok) return base;
    } catch { /* not up yet */ }
    await new Promise((r) => setTimeout(r, 100));
  }
  throw new Error(`ui_preview did not start:\n${out}`);
}

/** Collects console errors and page errors; `allow` patterns are ignored while set. */
function watchConsole(page, prefix) {
  // Safari's engine says this about index.html's viewport tag; it then ignores the key it doesn't
  // know, which is what the page wants there (the key is for Chrome on Android).
  const w = { errors: [], allow: [/Viewport argument key "interactive-widget" not recognized/] };
  page.on('console', (m) => {
    if (m.type() !== 'error') return;
    const text = m.text();
    if (w.allow.some((re) => re.test(text))) return;
    w.errors.push(text);
    log(`  console error (${prefix}): ${text}`);
  });
  page.on('pageerror', (e) => {
    w.errors.push(`pageerror: ${e.message}`);
    log(`  page error (${prefix}): ${e.message}`);
  });
  return w;
}

const composer = (page) => page.locator('.composer-input');
// Send in the message box (the dictation bar has a Send of its own; an empty box shows the
// sound-wave button of voice conversations in its place).
const SEND = '.composer .send-btn[type="submit"]';
const lastAssistant = (page) => page.locator('.msg-assistant').last();

async function sendMessage(page, text) {
  await composer(page).click();
  await composer(page).fill(text);
  await page.locator(SEND).click();
}

async function waitReplyDone(page, timeout = 20000) {
  await page.waitForFunction(() => {
    const m = [...document.querySelectorAll('.msg-assistant')].pop();
    return m && !m.querySelector('.stream-dot') && !document.querySelector('.send-btn.is-stop');
  }, null, { timeout });
}

async function openRowMenu(page, title) {
  const row = page.locator('.chat-row', { hasText: title }).first();
  await row.hover();
  await row.locator('.chat-more').click();
  await page.locator('.popover [role="menuitem"], .sheet [role="menuitem"]').first().waitFor();
}

async function clickMenuItem(page, label) {
  await page.locator('.popover, .sheet').getByRole('menuitem', { name: label, exact: true }).click();
}

/** POST to a preview dev helper or the API from outside the page (the preview trusts it as the PC). */
async function postJSON(base, urlPath, body = {}) {
  const res = await fetch(`${base}${urlPath}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  if (!res.ok) throw new Error(`${urlPath}: ${res.status}`);
  return res.json();
}

async function openSettingsTab(page, tab) {
  if (!(await page.locator('.settings').count())) {
    await page.locator('.account-row').click();
    await page.locator('.settings').waitFor();
  }
  await page.locator(`.settings-tab[data-tab="${tab}"]`).click();
  await page.waitForURL(new RegExp(`#/settings/${tab}`));
  await page.locator('.settings-page h1').first().waitFor();
}

const pageText = (page) => page.locator('.settings-page').innerText();

// ---------------------------------------------------------------------------------------------
// Desktop: pairing + first run
// ---------------------------------------------------------------------------------------------

async function desktopSetup(browser, base) {
  const P = 'desktop';
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);

  await step(page, P, 'loading skeleton', async () => {
    let delayed = false;
    await page.route('**/api/auth', async (route) => {
      if (!delayed) { delayed = true; await new Promise((r) => setTimeout(r, 1200)); }
      await route.continue().catch(() => {});
    });
    await page.goto(`${base}/`);
    await page.locator('.app.is-booting .skel-composer').waitFor();
    await shot(page, P, 'loading');
    await page.locator('#pair-code').waitFor();
    await page.unroute('**/api/auth');
  });

  await step(page, P, 'pairing screen + wrong code', async () => {
    await page.locator('#pair-code').waitFor();
    // This is the PC itself (pairing required): the page can't make a code, the tray icon can.
    const hint = await page.locator('#pair-msg .field-hint').innerText();
    assert(/right-click the Architect icon in the taskbar/.test(hint), `the PC is not told where to get a code: ${hint}`);
    await shot(page, P, 'pairing');
    con.allow.push(/status of 400/);
    await page.locator('#pair-code').fill('zzzz9999');
    assert(await page.locator('#pair-code').inputValue() === 'ZZZZ-9999', 'code is not formatted as ABCD-EFGH');
    await page.locator('form button[type="submit"]').click();
    await page.locator('#pair-error:not([hidden])').waitFor();
    await shot(page, P, 'pairing-error');
    con.allow.pop();
  });

  // A fresh page with the link the QR code encodes: pairs by itself.
  const page2 = await ctx.newPage();
  const con2 = watchConsole(page2, P);
  await page.close();

  await step(page2, P, 'pair via #pair= link', async () => {
    await page2.goto(`${base}/#pair=${PAIR_CODE}`);
    await page2.locator('.onboard').waitFor({ timeout: 10000 });
  });

  await step(page2, P, 'onboarding', async () => {
    await page2.getByRole('button', { name: 'Get started' }).waitFor();
    await page2.waitForTimeout(400);
    await shot(page2, P, 'onboarding-1-welcome');
    await page2.getByRole('button', { name: 'Get started' }).click();
    const install = page2.getByRole('button', { name: 'Install llama.cpp' });
    const cont = page2.getByRole('button', { name: 'Continue' });
    await Promise.race([install.waitFor(), cont.waitFor()]);
    await shot(page2, P, 'onboarding-2-engine');
    if (await install.isVisible()) {
      // The button that was pressed stays where it is, and keeps the keyboard, through all three
      // states of this step (choose, installing, installed).
      const primaryTop = () => page2.locator('.onboard-actions .btn-primary').evaluate((b) => Math.round(b.getBoundingClientRect().top));
      const top0 = await primaryTop();
      await install.focus();
      await page2.keyboard.press('Enter');
      await page2.locator('.install-status').waitFor();
      const bar = page2.locator('.install-status').getByRole('progressbar');
      assert(await bar.getAttribute('aria-label') === 'Installing llama.cpp', 'the install progress bar has no name');
      const barEl = await bar.elementHandle();
      await page2.waitForTimeout(1200);
      assert(await barEl.evaluate((el) => el.isConnected), 'the install step is rebuilt on every progress update');
      assert(await primaryTop() === top0, `the button moved when the install started (${top0} -> ${await primaryTop()})`);
      assert(await focusIs(page2, '.onboard-actions .btn-primary'), 'the keyboard was dropped when the install started');
      await shot(page2, P, 'onboarding-2-installing');
      await cont.waitFor({ timeout: 15000 });
      assert(await primaryTop() === top0, `the button moved when the install finished (${top0} -> ${await primaryTop()})`);
      assert(await focusIs(page2, '.onboard-actions .btn-primary'), 'the keyboard was dropped when the install finished');
      await shot(page2, P, 'onboarding-2-installed');
    }
    await cont.click();
    await page2.locator('.choice').first().waitFor();
    await page2.waitForTimeout(300);
    await shot(page2, P, 'onboarding-3-model');
    // In a window too short for the list, Back and Continue stay at the bottom edge and nothing
    // of the list shows through underneath them.
    await page2.setViewportSize({ width: 1440, height: 560 });
    await page2.waitForTimeout(150);
    const bar = await page2.evaluate(() => {
      const scroller = document.querySelector('.screen');
      const r = document.querySelector('.onboard-actions').getBoundingClientRect();
      const below = document.elementFromPoint(r.left + 40, innerHeight - 6);
      return { scrolls: scroller.scrollHeight > scroller.clientHeight + 1, bottom: Math.round(r.bottom), height: innerHeight,
        below: below?.closest('.onboard-actions') ? '' : `${below?.tagName}.${below?.className}` };
    });
    assert(bar.scrolls, 'step 3 fits a 560 px window: the check below would not see the bar stick');
    assert(bar.bottom === bar.height, `the Back/Continue bar ends at ${bar.bottom} of ${bar.height}`);
    assert(!bar.below, `the list shows below the Back/Continue bar (${bar.below})`);
    await shot(page2, P, 'onboarding-3-short-window');
    await page2.setViewportSize({ width: 1440, height: 900 });
    const next = page2.getByRole('button', { name: 'Continue' });
    if (await next.isDisabled()) {
      // Nothing on disk yet: download the first recommendation.
      const key = await page2.locator('.choice[data-focus-key^="dl:"]').first().getAttribute('data-focus-key');
      const first = page2.locator(`.choice[data-focus-key="${key}"]`);
      // Started with the keyboard: focus stays in the row (on Cancel, where Download was).
      await first.getByRole('button', { name: 'Download', exact: true }).focus();
      await page2.keyboard.press('Enter');
      await first.locator('.card-progress').waitFor();
      assert(await focusIs(page2, `.choice[data-focus-key="${key}"] button`), 'the keyboard was dropped when the download started');
      // A download that stops says why, and offers to continue or to delete what is there.
      await previewHelper(base, 'fail-downloads');
      await first.locator('.dl-note', { hasText: 'The download stopped' }).waitFor();
      await first.getByRole('button', { name: /Delete partial files/ }).waitFor();
      await page2.mouse.move(200, 500);
      await shot(page2, P, 'onboarding-3-download-failed');
      await first.getByRole('button', { name: 'Continue download' }).click();
      await first.locator('.card-progress').waitFor();
      await page2.waitForTimeout(1200);
      await shot(page2, P, 'onboarding-3-downloading');
      await page2.waitForFunction(() => [...document.querySelectorAll('.onboard-actions .btn-primary')].some((b) => !b.disabled), null, { timeout: 15000 });
      // The model that just arrived is chosen, and Continue is on screen without scrolling.
      const radio = page2.locator('.choice[role="radio"]').first();
      await radio.waitFor();
      assert(await radio.getAttribute('aria-checked') === 'true', 'the downloaded model is drawn unselected');
      const box = await next.boundingBox();
      assert(box.y + box.height <= 900, `Continue is below the window (${Math.round(box.y)}..${Math.round(box.y + box.height)} of 900)`);
      await shot(page2, P, 'onboarding-3-downloaded');
    }
    await next.click();
    await page2.getByRole('button', { name: 'Start chatting' }).waitFor();
    await shot(page2, P, 'onboarding-4-done');
    await page2.getByRole('button', { name: 'Start chatting' }).click();
    await composer(page2).waitFor();
    assert(page2.url().includes(`#pair=${PAIR_CODE}`), 'the #pair= code should stay in the URL until the first chat');
  });

  await step(page2, P, 'no console errors (setup)', async () => {
    const all = [...con.errors, ...con2.errors];
    assert(all.length === 0, `console errors: ${all.join(' | ')}`);
  });
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------
// Desktop: the app
// ---------------------------------------------------------------------------------------------

async function desktopApp(browser, base) {
  const P = 'desktop';
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  ctx.setDefaultTimeout(10000);
  await ctx.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: base });
  const page = await ctx.newPage();
  const con = watchConsole(page, P);

  await step(page, P, 'new chat', async () => {
    await page.goto(`${base}/`);
    await composer(page).waitFor();
    await page.locator('.chat-row').first().waitFor();
    await page.waitForTimeout(700); // greeting decode
    const greet = await page.locator('.greeting').innerText();
    assert(/^Good (morning|afternoon|evening|night)/.test(greet), `unexpected greeting "${greet}"`);
    await shot(page, P, 'new-chat');
    // The service worker (the app shell for the Home Screen app) registers under the page's policy.
    await page.waitForFunction(() => navigator.serviceWorker.getRegistration().then((r) => !!r), null, { timeout: 5000 });
  });

  await step(page, P, 'streaming markdown', async () => {
    await sendMessage(page, 'Show me what you can do with markdown');
    await page.waitForURL(/#\/chat\//);
    await page.locator('.stream-dot').first().waitFor({ timeout: 5000 });
    await shot(page, P, 'streaming');
    await waitReplyDone(page);
    const msg = lastAssistant(page);
    await msg.locator('.md-code pre code').first().waitFor();
    await msg.locator('.md-table table').waitFor();
    assert(await msg.locator('.md-code .md-code-lang').first().innerText() !== '', 'code block has no language label');
    await page.mouse.move(700, 450);
    await shot(page, P, 'chat');
    // Small typography: the quote's bar is as long as its text, and checklist text lines up with bullets.
    const geo = await msg.locator('.msg-body').evaluate((md) => {
      const textLeft = (el) => {
        const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
        let node = walker.nextNode();
        while (node && !node.textContent.trim()) node = walker.nextNode();
        const range = document.createRange();
        range.selectNodeContents(node);
        return range.getClientRects()[0].left;
      };
      const quote = md.querySelector('blockquote');
      const q = quote.getBoundingClientRect();
      const range = document.createRange();
      range.selectNodeContents(quote);
      const lines = [...range.getClientRects()];
      return {
        above: Math.min(...lines.map((r) => r.top)) - q.top,
        below: q.bottom - Math.max(...lines.map((r) => r.bottom)),
        bullet: textLeft(md.querySelector('ul > li:not(.md-task)')),
        task: textLeft(md.querySelector('li.md-task .md-task-body')),
      };
    });
    assert(Math.abs(geo.above - geo.below) <= 1.5, `the quote bar is lopsided: ${geo.above.toFixed(1)}px above the text, ${geo.below.toFixed(1)}px below`);
    assert(Math.abs(geo.bullet - geo.task) <= 0.6, `checklist text starts at ${geo.task.toFixed(1)}, bullet text at ${geo.bullet.toFixed(1)}`);
  });

  await step(page, P, 'code copy button', async () => {
    const btn = lastAssistant(page).locator('.md-code-copy').first();
    await btn.click();
    await page.waitForFunction(() => /Copied/.test(document.querySelector('.msg-assistant:last-of-type .md-code-copy, .md-code-copy')?.textContent || '') ||
      [...document.querySelectorAll('.md-code-copy')].some((b) => /Copied/.test(b.textContent)), null, { timeout: 3000 });
    const clip = await page.evaluate(() => navigator.clipboard.readText().catch(() => ''));
    assert(clip.length > 10, 'clipboard is empty after Copy');
  });

  await step(page, P, 'message actions + stats', async () => {
    const msg = lastAssistant(page);
    await msg.hover();
    await msg.locator('.msg-actions').waitFor();
    assert(/tok\/s/.test(await msg.locator('.msg-stats').innerText()), 'stats line missing tok/s');
    await shot(page, P, 'message-actions');
  });

  await step(page, P, 'thinking collapse and expand', async () => {
    await sendMessage(page, 'Please think about the best way to learn piano');
    await page.locator('.thinking-label.is-live').waitFor({ timeout: 5000 });
    await shot(page, P, 'thinking-live');
    await waitReplyDone(page);
    const toggle = lastAssistant(page).locator('.thinking-toggle');
    assert(/Thought for/.test(await toggle.innerText()), 'thinking label did not settle');
    assert(await toggle.getAttribute('aria-expanded') === 'false', 'thinking should be collapsed by default');
    await toggle.click();
    await lastAssistant(page).locator('.thinking-body').waitFor();
    assert(await toggle.getAttribute('aria-expanded') === 'true', 'thinking did not expand');
    await shot(page, P, 'thinking-expanded');
    await toggle.click();
    assert(await toggle.getAttribute('aria-expanded') === 'false', 'thinking did not collapse');
  });

  await step(page, P, 'stop', async () => {
    await sendMessage(page, 'Give me a long answer about gardening');
    await page.locator('.send-btn.is-stop').waitFor();
    await page.waitForTimeout(900);
    await shot(page, P, 'generating');
    await page.locator('.send-btn.is-stop').click();
    await lastAssistant(page).locator('.msg-stopped').waitFor({ timeout: 5000 });
    await page.waitForFunction(() => !document.querySelector('.send-btn.is-stop'));
    await shot(page, P, 'stopped');
  });

  await step(page, P, 'reply error', async () => {
    await sendMessage(page, 'please fail');
    await lastAssistant(page).locator('.msg-notice').waitFor({ timeout: 8000 });
    await shot(page, P, 'reply-error');
  });

  await step(page, P, 'model picker switch with progress', async () => {
    await page.locator('.composer .model-btn').click();
    await page.locator('.model-picker .mp-row').first().waitFor();
    await shot(page, P, 'model-picker');
    await page.locator('.model-picker .mp-row', { hasText: 'Llama 3.3 8B' }).click();
    await page.locator('.composer-status', { hasText: /Loading/ }).waitFor({ timeout: 3000 });
    await page.locator('.model-btn-ring:not([hidden])').waitFor({ timeout: 3000 });
    await page.waitForTimeout(600);
    await shot(page, P, 'model-loading');
    await page.locator('.toast', { hasText: 'Switched to Llama 3.3 8B' }).waitFor({ timeout: 8000 });
    assert(/Llama 3\.3 8B/.test(await page.locator('.composer .model-btn').innerText()), 'model button did not update');
    await shot(page, P, 'model-switched');
  });

  await step(page, P, 'sidebar search', async () => {
    await page.locator('.search input').fill('lisbon');
    await page.waitForTimeout(150);
    const rows = await page.locator('.chat-list .chat-row').count();
    assert(rows === 1, `search should leave 1 row, got ${rows}`);
    await shot(page, P, 'search');
    await page.locator('.search input').fill('zzzz-no-such-chat');
    await page.waitForTimeout(150);
    await shot(page, P, 'search-empty');
    await page.locator('.search input').fill('');
  });

  await step(page, P, 'rename chat', async () => {
    await openRowMenu(page, 'Plan a weekend in Lisbon');
    await shot(page, P, 'row-menu');
    await clickMenuItem(page, 'Rename');
    const input = page.locator('.chat-rename');
    await input.waitFor();
    await input.fill('Lisbon trip');
    await input.press('Enter');
    await page.locator('.chat-row', { hasText: 'Lisbon trip' }).waitFor();
  });

  await step(page, P, 'star chat', async () => {
    await openRowMenu(page, 'Lisbon trip');
    await clickMenuItem(page, 'Star');
    await page.waitForFunction(() => {
      const labels = [...document.querySelectorAll('.chat-list .list-label')];
      const starred = labels.find((l) => /Starred/.test(l.textContent));
      if (!starred) return false;
      // The starred group is the section that contains the label.
      const group = starred.closest('.list-group') || starred.parentElement;
      return /Lisbon trip/.test(group.textContent);
    }, null, { timeout: 3000 });
  });

  await step(page, P, 'delete chat', async () => {
    await openRowMenu(page, 'Recipe ideas for dinner');
    await clickMenuItem(page, 'Delete');
    await page.locator('[role="alertdialog"]').waitFor();
    await shot(page, P, 'delete-confirm');
    await page.locator('[role="alertdialog"]').getByRole('button', { name: 'Delete' }).click();
    await page.locator('.chat-row', { hasText: 'Recipe ideas for dinner' }).waitFor({ state: 'detached' });
    await page.locator('.toast', { hasText: 'Chat deleted' }).waitFor();
  });

  await step(page, P, 'long title + chat menu', async () => {
    await page.locator('.chat-link', { hasText: 'A really long title' }).click();
    await page.locator('.msg-assistant').first().waitFor();
    await page.waitForTimeout(300);
    await shot(page, P, 'long-title');
    const over = await page.evaluate(() => {
      const t = document.querySelector('.topbar-title');
      return t ? t.getBoundingClientRect().right > document.querySelector('.main').getBoundingClientRect().right : true;
    });
    assert(!over, 'top bar title overflows');
  });

  await step(page, P, 'settings tabs', async () => {
    await page.locator('.account-row').click();
    await page.locator('.settings').waitFor();
    for (const tab of ['general', 'models', 'iphone', 'machines', 'remote', 'engine', 'logs', 'about']) {
      await page.locator(`.settings-tab[data-tab="${tab}"]`).click();
      await page.waitForURL(new RegExp(`#/settings/${tab}`));
      await page.locator('.settings-page h1').first().waitFor();
      await page.waitForTimeout(tab === 'iphone' || tab === 'logs' ? 700 : 300);
      await shot(page, P, `settings-${tab}`);
    }
    await page.locator('.settings-tab[data-tab="models"]').click();
    await page.locator('.settings-page .segmented [data-value="download"]').click();
    await page.waitForURL(/#\/settings\/models\/download/);
    await page.locator('.card').first().waitFor();
    await page.waitForTimeout(300);
    await shot(page, P, 'settings-models-download');
    await page.locator('.settings-page .segmented [data-value="installed"]').click();
    await page.waitForURL(/#\/settings\/models$/);
    await page.locator('.settings-page .row.is-clickable').first().click();
    await page.waitForURL(/#\/settings\/models\/model:/);
    await page.waitForTimeout(300);
    await shot(page, P, 'settings-model-detail');
    await page.keyboard.press('Escape');
    await page.locator('.settings').waitFor({ state: 'detached' });
    assert(!/settings/.test(page.url()), 'closing settings should leave the settings URL');
  });

  await step(page, P, 'machines: add one with its code, lend this one', async () => {
    await postJSON(base, '/__preview/machines?kind=none');
    await openSettingsTab(page, 'machines');
    await page.locator('.pool-card', { hasText: 'Only this machine' }).waitFor();
    await page.getByRole('button', { name: 'Add a machine' }).click();
    const dlg = page.locator('.add-machine');
    await dlg.locator('.found-machine', { hasText: 'Mac mini' }).click();
    assert(await dlg.locator('input').first().inputValue() === '192.168.1.31', 'picking a found machine fills in its address');
    assert(await page.evaluate(() => document.activeElement?.classList.contains('mono')), 'the code field should have the keyboard next');
    await page.keyboard.type('000000');
    assert(await dlg.locator('input.mono').inputValue() === '000 000', 'the code is shown in two groups');
    // A wrong code is a 403 from the PC (the browser reports the failed request): expected here.
    const refused = /status of 403/;
    con.allow.push(refused);
    await dlg.getByRole('button', { name: 'Pair' }).click();
    await dlg.locator('.form-error', { hasText: /That code isn.t right/ }).waitFor();
    await page.waitForTimeout(200);
    con.allow.splice(con.allow.indexOf(refused), 1);
    await dlg.locator('input.mono').fill('482913');
    await dlg.getByRole('button', { name: 'Pair' }).click();
    await dlg.waitFor({ state: 'detached' });
    await page.locator('.toast', { hasText: 'Mac mini added' }).waitFor();
    await page.locator('.pool-total', { hasText: '56 GB' }).waitFor();
    await page.getByRole('switch', { name: 'Use Mac mini' }).waitFor();
    await shot(page, P, 'settings-machines');
    // This machine lends itself: a code for the other one, counting down.
    await page.getByRole('switch', { name: 'Let my other machines use this one' }).click();
    await page.getByRole('button', { name: 'Show pairing code' }).click();
    await page.locator('.machine-pairing .pair-code').waitFor();
    assert(/^\d{3} \d{3}$/.test(await page.locator('.machine-pairing .pair-code').innerText()), 'the code is six digits in two groups');
    await page.locator('.machine-pairing .pair-expiry', { hasText: /Works for 9:5\d more/ }).waitFor();
    await page.getByRole('button', { name: 'Hide code' }).click();
    await page.getByRole('button', { name: 'Show pairing code' }).waitFor();
    await page.getByRole('switch', { name: 'Let my other machines use this one' }).click();
    await page.getByRole('button', { name: 'Show pairing code' }).waitFor({ state: 'detached' });
  });

  await step(page, P, 'save a test report (About, on the PC)', async () => {
    await openSettingsTab(page, 'about');
    const btn = page.locator('button[data-report]');
    await btn.waitFor();
    await postJSON(base, '/__preview/delay?what=diagnose&seconds=4'); // (the real one runs for minutes)
    await btn.focus();
    await page.keyboard.press('Enter');
    await page.locator('button[data-report][aria-busy="true"]').waitFor();
    assert((await btn.innerText()).includes('Running the checks'), 'the button does not say the checks run');
    assert(await btn.locator('.spinner').count() === 1, 'no spinner while the checks run');
    assert(await btn.getAttribute('aria-disabled') === 'true' && !(await btn.evaluate((e) => e.disabled)), 'the running button is not aria-disabled, or is disabled (which drops the keyboard)');
    assert(await focusIs(page, 'button[data-report]'), 'the keyboard left the button while the checks run');
    await shot(page, P, 'settings-about-report-running');
    // Another tab and back while it runs: still running, and pressing again asks for nothing
    // (the PC would answer 409).
    await openSettingsTab(page, 'general');
    await openSettingsTab(page, 'about');
    await page.locator('button[data-report][aria-busy="true"] .spinner').waitFor({ timeout: 1000 });
    assert((await btn.innerText()).includes('Running the checks'), 'the button forgot the checks are running');
    await btn.click({ force: true });
    await page.locator('.toast', { hasText: 'Saved to your Desktop: Architect test report' }).waitFor({ timeout: 8000 });
    assert(await page.locator('.toast', { hasText: 'already being made' }).count() === 0, 'a second test report was asked for');
    await shot(page, P, 'settings-about-report');
    assert(await btn.getAttribute('aria-busy') === null && await btn.getAttribute('aria-disabled') === null, 'the button stayed busy');
    assert((await btn.innerText()).trim() === 'Save a test report', `the button says ${await btn.innerText()}`);
    await postJSON(base, '/__preview/delay?what=diagnose&seconds=0');
    await page.keyboard.press('Escape');
  });

  await step(page, P, 'PC-only controls on the PC', async () => {
    await openSettingsTab(page, 'general');
    await page.getByRole('switch', { name: 'Start with Windows' }).waitFor();
    assert(await page.locator('.settings-page .pc-only-note').count() === 0, 'the PC should not see "change this on the PC" notes');
    await openSettingsTab(page, 'models');
    await page.locator('.settings-page form.add-row input[aria-label="Folder path"]').waitFor();
    await openSettingsTab(page, 'iphone');
    // Remote access is off: no code and no QR yet (it would point at 127.0.0.1, which an iPhone
    // can't open), only the place where they will be.
    await page.locator('.settings-page .warn-card').waitFor();
    await page.locator('.qr-tile.is-off').waitFor();
    assert(await page.locator('.qr-tile img').count() === 0, 'a QR code is shown while remote access is off');
    assert(!/[A-Z0-9]{4}-[A-Z0-9]{4}/.test(await page.locator('.pair-code').innerText()), 'a pairing code is shown while remote access is off');
    assert(/once remote access is on/.test(await page.locator('.pair-expiry').innerText()), 'nothing says when the code appears');
    assert(await page.getByRole('button', { name: /new code/i }).count() === 0 || !(await page.getByRole('button', { name: /new code/i }).isVisible()), '"New code" is offered while remote access is off');
    await page.getByRole('button', { name: 'Create an API key' }).waitFor();
    await page.getByRole('switch', { name: 'Require pairing on this PC' }).waitFor();
    // Every paired device can be renamed or removed from the PC.
    await page.locator('.settings-page .device-row').first().waitFor();
    const rows = await page.locator('.settings-page .device-row').count();
    const menus = await page.locator('.settings-page .device-row [aria-label^="Options for"]').count();
    assert(rows >= 2 && menus === rows, `the PC should have options for all ${rows} devices, found ${menus}`);
    await openSettingsTab(page, 'remote');
    await page.locator('.settings-page .segmented [data-value="tailscale"]').waitFor();
    await openSettingsTab(page, 'engine');
    await page.locator('.settings-page').getByText('Install or update', { exact: true }).waitFor();
    assert(await page.locator('.settings-page .pc-only-note').count() === 0, 'llama.cpp page shows a PC-only note on the PC');
    // llama.cpp updates itself (on by default), and the switch for it is on the PC.
    const selfUpdate = page.getByRole('switch', { name: 'Install updates by itself' });
    await selfUpdate.waitFor();
    assert(await selfUpdate.getAttribute('aria-checked') === 'true', '"Install updates by itself" should be on by default');
    // When an automatic update went back to the build from before, the page says so under the path.
    await postJSON(base, '/__preview/engine-went-back');
    await page.locator('.settings-page .engine-note', { hasText: 'went back to b12939' }).waitFor();
    await shot(page, P, 'settings-engine-went-back');
    await postJSON(base, '/__preview/engine-went-back?clear=1');
    await page.locator('.settings-page .engine-note').waitFor({ state: 'detached' });
  });

  await step(page, P, 'create an API key (shown once)', async () => {
    // Remote access on (the fake asks for HTTPS first, then it's on), so the key comes with both addresses.
    await postJSON(base, '/api/remote', { mode: 'tailscale' });
    await postJSON(base, '/api/remote', { mode: 'tailscale' });
    await openSettingsTab(page, 'iphone');
    await page.locator('.settings-page .warn-card').waitFor({ state: 'detached' }); // "Remote access is off" is gone
    // Now that the iPhone can reach this PC, the code and its QR are there.
    await page.locator('.pair-code').filter({ hasText: /^[A-Z0-9]{4}-[A-Z0-9]{4}$/ }).waitFor();
    await page.locator('.qr-tile:not(.is-off) img').waitFor();
    await page.getByRole('button', { name: 'Create an API key' }).click();
    const dlg = page.locator('.api-key-dialog');
    await dlg.waitFor();
    assert(await dlg.locator('input').inputValue() === 'API key', 'the key name should default to "API key"');
    await shot(page, P, 'api-key-name');
    await dlg.locator('input').fill('VS Code');
    await dlg.getByRole('button', { name: 'Create key' }).click();
    const secret = dlg.locator('.secret');
    await secret.waitFor();
    const token = (await secret.innerText()).trim();
    assert(/^[A-Za-z0-9_-]{32,}$/.test(token), `unexpected key "${token}"`);
    assert(/You won.t see this key again\. Anyone with it can use your AI\./.test(await dlg.innerText()), 'the one-time warning is missing');
    const here = await dlg.locator('.url-item[data-url="pc"] code').innerText();
    assert(here === `${base}/v1`, `base URL on this PC is "${here}"`);
    const there = await dlg.locator('.url-item[data-url="remote"] code').innerText();
    assert(there === 'https://my-pc.tail1234.ts.net/v1', `base URL for other devices is "${there}"`);
    await page.mouse.move(0, 0);
    await shot(page, P, 'api-key');
    await dlg.getByRole('button', { name: 'Copy API key' }).click();
    await dlg.getByRole('button', { name: 'Copy API key' }).filter({ hasText: 'Copied' }).waitFor();
    assert(await page.evaluate(() => navigator.clipboard.readText()) === token, 'Copy did not copy the key');
    // The PC stays itself: making a key must not sign this browser in as the key.
    const cookies = await page.context().cookies();
    assert(!cookies.some((c) => c.name === 'architect_token'), 'creating an API key set a sign-in cookie on the PC');
    const auth = await page.evaluate(() => fetch('/api/auth').then((r) => r.json()));
    assert(auth.local === true && !auth.device, `the PC is now signed in as a device: ${JSON.stringify(auth)}`);
    await dlg.getByRole('button', { name: 'Done', exact: true }).click();
    await dlg.waitFor({ state: 'detached' });
    assert(!(await page.content()).includes(token), 'the key is still on the page after closing the dialog');
    const keyRow = page.locator('.settings-page .device-row', { hasText: 'VS Code' });
    await keyRow.waitFor();
    assert(/Other app/.test(await keyRow.innerText()), 'the new key should be listed as "Other app"');
    await page.keyboard.press('Escape');
    await page.locator('.settings').waitFor({ state: 'detached' });
  });

  await step(page, P, 'collapse sidebar', async () => {
    await page.locator('.main').click({ position: { x: 600, y: 300 } });
    await page.keyboard.press('Control+b');
    await page.locator('.app.sidebar-collapsed').waitFor();
    await page.waitForTimeout(300);
    await shot(page, P, 'sidebar-collapsed');
    await page.keyboard.press('Control+b');
    await page.locator('.app:not(.sidebar-collapsed)').waitFor();
  });

  await step(page, P, 'connection banner', async () => {
    con.allow.push(/status of 503/); // the preview refuses /api/events while "dropped"
    await fetch(`${base}/__preview/drop-events?seconds=5`, { method: 'POST' });
    await page.locator('.banner:not([hidden])').waitFor({ timeout: 6000 });
    await shot(page, P, 'reconnecting');
    await page.locator('.banner').waitFor({ state: 'hidden', timeout: 20000 });
    con.allow.pop();
  });

  await step(page, P, 'no console errors', async () => {
    assert(con.errors.length === 0, `console errors: ${con.errors.join(' | ')}`);
  });
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------
// Desktop: a paired device (another computer) sees no PC-only controls
// ---------------------------------------------------------------------------------------------

async function desktopPaired(browser, base) {
  const P = 'paired';
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);

  await step(page, P, 'pair as another device (?as=device)', async () => {
    await page.goto(`${base}/?as=device#pair=${PAIR_CODE}`);
    await composer(page).waitFor({ timeout: 10000 });
    const auth = await page.evaluate(() => fetch('/api/auth').then((r) => r.json()));
    assert(auth.local === false && auth.device, `expected a paired device, got ${JSON.stringify(auth)}`);
  });

  await step(page, P, 'settings hide PC-only controls', async () => {
    await openSettingsTab(page, 'general');
    assert(await page.getByRole('switch', { name: 'Start with Windows' }).count() === 0, '"Start with Windows" is shown on a paired device');
    await page.locator('.settings-page .pc-only-note', { hasText: 'You can change “Start with Windows” on the PC running Architect.' }).waitFor();
    await page.getByRole('button', { name: 'Sign out' }).waitFor();
    await shot(page, P, 'settings-general');

    await openSettingsTab(page, 'models');
    await page.locator('.settings-page .row.is-clickable').first().waitFor();
    assert(await page.locator('.settings-page form.add-row').count() === 0, 'the add-folder field is shown on a paired device');
    assert(await page.locator('.settings-page [aria-label^="Remove C:"]').count() > 0, 'removing a model folder should still work');
    assert(/You can add folders on the PC running Architect\./.test(await pageText(page)), 'missing the add-folders note');
    await shot(page, P, 'settings-models');

    await openSettingsTab(page, 'iphone');
    assert(await page.locator('.settings-page h1').first().innerText() === 'Devices', 'the tab should be called Devices');
    await page.locator('.settings-page .device-row').first().waitFor();
    assert(await page.locator('.pair-code, .qr-tile').count() === 0, 'a pairing code is shown on a paired device');
    assert(await page.getByRole('button', { name: 'Create an API key' }).count() === 0, '"Create an API key" is shown on a paired device');
    assert(await page.getByRole('switch', { name: 'Require pairing on this PC' }).count() === 0, '"Require pairing" is shown on a paired device');
    const menus = page.locator('.settings-page .device-row [aria-label^="Options for"]');
    assert(await menus.count() === 1, `only this device should have options, found ${await menus.count()}`);
    const own = page.locator('.settings-page .device-row', { hasText: 'This device' });
    assert(await own.locator('[aria-label^="Options for"]').count() === 1, 'the options button is not on this device\'s row');
    assert(/Other devices can be renamed or removed on the PC running Architect\./.test(await pageText(page)), 'missing the other-devices note');
    await page.waitForTimeout(200);
    await shot(page, P, 'settings-devices');

    await openSettingsTab(page, 'remote');
    assert(await page.locator('.settings-page .segmented').count() === 0, 'the remote access switch is shown on a paired device');
    await page.locator('.settings-page .pc-only-note', { hasText: 'You can change this on the PC running Architect.' }).waitFor();
    await page.locator('.settings-page .status-card').waitFor();
    // A paired device may change this one; it names the PC as seen from elsewhere.
    await page.getByRole('switch', { name: 'Keep the PC awake' }).waitFor();
    assert(!/this PC/i.test(await page.locator('.settings-page .group', { hasText: 'Keep the PC awake' }).locator('.group-label, .row-label').allInnerTexts().then((t) => t.join(' '))), '"this PC" on a device that is not the PC');
    await shot(page, P, 'settings-remote');

    await postJSON(base, '/__preview/machines?kind=paired');
    await openSettingsTab(page, 'machines');
    await page.locator('.settings-page .row', { hasText: 'Mac mini' }).waitFor();
    assert(await page.getByRole('button', { name: 'Add a machine' }).count() === 0, '"Add a machine" is shown on a paired device');
    assert(await page.getByRole('switch').count() === 0, 'a machine can be switched on or off on a paired device');
    assert(await page.locator('.pair-code').count() === 0, 'a machine pairing code is shown on a paired device');
    await page.locator('.settings-page .pc-only-note', { hasText: 'Machines can be added, removed and switched off on the computer that runs Architect.' }).waitFor();
    await shot(page, P, 'settings-machines');
    await postJSON(base, '/__preview/machines?kind=none');

    await openSettingsTab(page, 'engine');
    await page.locator('.settings-page .pc-only-note', { hasText: 'You can install or update llama.cpp on the PC running Architect.' }).waitFor();
    assert(await page.locator('.settings-page').getByText('Install or update', { exact: true }).count() === 0, 'install/update is shown on a paired device');
    assert(await page.getByRole('switch', { name: 'Check for updates' }).count() === 1, '"Check for updates" should still be there');
    assert(await page.getByRole('switch', { name: 'Install updates by itself' }).count() === 0, '"Install updates by itself" is shown on a paired device');
    await shot(page, P, 'settings-engine');

    await openSettingsTab(page, 'about');
    assert(await page.locator('button[data-report]').count() === 0, '"Save a test report" is shown on a paired device');
  });

  await step(page, P, 'rename this device', async () => {
    await openSettingsTab(page, 'iphone');
    const own = page.locator('.settings-page .device-row', { hasText: 'This device' });
    await own.locator('[aria-label^="Options for"]').click();
    await clickMenuItem(page, 'Rename');
    const input = page.locator('.dialog input');
    await input.fill('Work laptop');
    await page.locator('.dialog').getByRole('button', { name: 'Save' }).click();
    await page.locator('.settings-page .device-row', { hasText: 'Work laptop' }).waitFor();
  });

  await step(page, P, 'removing a folder still works', async () => {
    await openSettingsTab(page, 'models');
    const before = await page.locator('.settings-page [aria-label^="Remove C:"]').count();
    await page.locator('.settings-page [aria-label^="Remove C:"]').last().click();
    await page.waitForFunction((n) => document.querySelectorAll('.settings-page [aria-label^="Remove C:"]').length === n - 1, before);
    await page.keyboard.press('Escape');
    await page.locator('.settings').waitFor({ state: 'detached' });
  });

  await step(page, P, 'no console errors', async () => {
    assert(con.errors.length === 0, `console errors: ${con.errors.join(' | ')}`);
  });
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------
// First run, step 3: a model the owner already has (the search, the folder dialog) or a download
// ---------------------------------------------------------------------------------------------

/** From a fresh install to step 3 ("Choose your first model") on the PC. */
async function toModelStep(page, base) {
  await page.goto(`${base}/`);
  await page.getByRole('button', { name: 'Get started' }).click();
  await page.getByRole('button', { name: 'Install llama.cpp' }).click();
  const cont = page.getByRole('button', { name: 'Continue' });
  await cont.waitFor({ timeout: 20000 });
  await cont.click();
  await page.locator('.way-title').first().waitFor();
}

/** Both ways are on the page, under these two headings, whatever else it shows. */
async function assertBothWays(page, when) {
  const titles = await page.locator('.onboard .way-title').allInnerTexts();
  assert(JSON.stringify(titles) === JSON.stringify(['Use a model I already have', 'Download a new one']), `${when}: the two ways are ${JSON.stringify(titles)}`);
  assert(await page.locator('.onboard .choice[data-focus-key^="dl:"]').count() > 0, `${when}: no model is offered for download`);
}

const hintText = (page) => page.locator('.onboard-actions .onboard-hint').innerText();
const inDialog = (page) => page.evaluate(() => !!document.activeElement?.closest('.folder-dialog'));
const focusedFolder = (page) => page.evaluate(() => document.activeElement?.classList.contains('folder-item') ? document.activeElement.querySelector('.menu-label').textContent : '');

async function setupOwnModels(browser, preview) {
  const P = 'desktop';
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  const base = await preview(['--first-run']);
  const folders = async () => (await getJSON(base, '/api/settings')).modelFolders;

  await step(page, P, 'step 3 looks for models by itself and still offers a download', async () => {
    await previewHelper(base, 'find?kind=found&seconds=2.5');
    await toModelStep(page, base);
    await page.locator('.way-wait', { hasText: 'Looking for models on this PC…' }).waitFor();
    await assertBothWays(page, 'while searching');
    assert(await page.getByRole('button', { name: 'Choose a folder…' }).isVisible(), 'no way to choose a folder while the search runs');
    assert(await page.getByRole('button', { name: 'Continue' }).isDisabled(), 'Continue is on without a model');
    assert(/Looking for your models/.test(await hintText(page)), `the hint while searching says: ${await hintText(page)}`);
    assert(await page.locator('.way-jump').count() === 0, 'the link to the download list shows although the list is right below');
    const dl = await page.locator('.choice[data-focus-key^="dl:"]').first().boundingBox();
    assert(dl.y < 900, 'the download list is not on screen while the search runs');
    await shot(page, P, 'onboarding-3-searching');
  });

  await step(page, P, 'what the search found can be used with one press', async () => {
    const rows = page.locator('.found-folder');
    await rows.first().waitFor();
    assert(await page.locator('.way-wait').count() === 0, 'the progress line stays after the search');
    const texts = await rows.allInnerTexts();
    assert(texts.length === 2 && /^LM Studio/.test(texts[0]) && /D:\\LM Studio\\models/.test(texts[0]) && /2 models/.test(texts[0]), `the first folder reads: ${texts[0]}`);
    assert(/D:\\AI\\Models/.test(texts[1]) && /3 models · 148 GB · Gemma 4 12B/.test(texts[1]), `the second folder reads: ${texts[1]}`);
    await assertBothWays(page, 'with folders found');
    assert(/Use a folder or download a model/.test(await hintText(page)), `the hint with folders found says: ${await hintText(page)}`);
    await page.mouse.move(100, 500);
    await shot(page, P, 'onboarding-3-found');
    // With the keyboard: the button keeps it while the folder is read, then Continue has it.
    const use = page.getByRole('button', { name: 'Use the folder D:\\AI\\Models' });
    await use.focus();
    await page.keyboard.press('Enter');
    await page.locator('.found-folder .btn[aria-disabled="true"]', { hasText: 'Adding…' }).waitFor();
    assert(await focusIs(page, '.found-folder .btn'), 'the keyboard was dropped when the folder was added');
    assert(/Reading the models/.test(await hintText(page)), `the hint while a folder is read says: ${await hintText(page)}`);
    await page.locator('.way [role="radio"]').first().waitFor();
    const names = await page.locator('.way [role="radio"] .hw-name').allInnerTexts();
    assert(names.includes('Gemma 4 12B') && names.includes('Llama 3.3 8B Instruct'), `the models of the folder are not listed: ${names}`);
    assert(await page.locator('.way [role="radio"][aria-checked="true"]').count() === 1, 'no model is chosen after the folder was added');
    assert(await page.getByRole('button', { name: 'Continue' }).isEnabled(), 'Continue stays off with a model chosen');
    assert(await focusIs(page, '.onboard-actions .btn-primary'), 'the keyboard is not on Continue after the folder was added');
    assert((await hintText(page)) === '', `a hint is left next to Continue: ${await hintText(page)}`);
    assert((await folders()).includes('D:\\AI\\Models'), 'the folder did not go into the model folders');
    // Setup now counts as done on the PC, but this page did it: its own steps carry on.
    assert((await getJSON(base, '/api/status')).firstRun === false, 'the preview still calls this a first run');
    await page.waitForTimeout(400);
    assert(await page.locator('.onboard').count() === 1, 'setup closed by itself although this page added the folder');
    assert(await rows.count() === 1 && /LM Studio/.test(await rows.first().innerText()), 'the folder that was added is still offered');
    await assertBothWays(page, 'with models listed');
    await shot(page, P, 'onboarding-3-folder-added');
  });

  await step(page, P, 'folder dialog: opens with the keyboard inside, labelled, Esc gives it back', async () => {
    const pick = page.getByRole('button', { name: 'Look in another folder…' });
    await pick.focus();
    await page.keyboard.press('Enter');
    const dialog = page.getByRole('dialog', { name: 'Choose a folder' });
    await dialog.waitFor();
    assert(await dialog.getAttribute('aria-modal') === 'true', 'the dialog is not modal');
    await dialog.locator('.folder-item').first().waitFor();
    await page.waitForFunction(() => document.activeElement?.classList.contains('folder-item'));
    assert(await focusedFolder(page) === 'Desktop', `the keyboard starts on "${await focusedFolder(page)}"`);
    const items = await dialog.locator('.folder-item .menu-label').allInnerTexts();
    assert(JSON.stringify(items) === JSON.stringify(['Desktop', 'Documents', 'Downloads', 'Your user folder', 'Local disk (C:)', 'Local disk (D:)', 'Removable drive (E:)', 'Network drive (Z:)']), `the top of the dialog lists ${items}`);
    assert(await dialog.getByRole('button', { name: 'Use this folder' }).getAttribute('aria-disabled') === 'true', 'the list of drives can be "used"');
    assert(await dialog.getByRole('button', { name: 'Up one folder' }).getAttribute('aria-disabled') === 'true', '"Up" is on at the top');
    assert(/Open the drive or folder/.test(await dialog.locator('.folder-status').innerText()), 'the top of the dialog does not say what to do');
    await shot(page, P, 'folder-dialog');
    // Tab stays inside the dialog (the list is one stop).
    for (let i = 0; i < 8; i++) {
      await page.keyboard.press('Tab');
      assert(await inDialog(page), `Tab left the dialog after ${i + 1} presses`);
    }
    await page.keyboard.press('Escape');
    await dialog.waitFor({ state: 'detached' });
    assert(await focusIs(page, '[data-focus-key="browse"]'), 'the keyboard did not return to the button that opened the dialog');
    assert(await page.locator('.way-wait').count() === 0, 'closing the dialog added a folder');
  });

  await step(page, P, 'folder dialog: arrows, letters, Enter, Backspace and a typed path', async () => {
    await page.getByRole('button', { name: 'Look in another folder…' }).click();
    const dialog = page.getByRole('dialog', { name: 'Choose a folder' });
    const status = dialog.locator('.folder-status');
    const field = dialog.getByRole('textbox', { name: 'Folder path' });
    await dialog.locator('.folder-item').first().waitFor();
    await page.waitForFunction(() => document.activeElement?.classList.contains('folder-item'));
    await page.keyboard.press('ArrowDown');
    assert(await focusedFolder(page) === 'Documents', `ArrowDown went to "${await focusedFolder(page)}"`);
    await page.keyboard.press('End');
    assert(await focusedFolder(page) === 'Network drive (Z:)', `End went to "${await focusedFolder(page)}"`);
    await page.keyboard.press('Home');
    await page.keyboard.press('l');
    assert(await focusedFolder(page) === 'Local disk (C:)', `typing "l" went to "${await focusedFolder(page)}"`);
    await page.keyboard.press('ArrowDown');
    await page.keyboard.press('Enter');
    await dialog.locator('.folder-item', { hasText: 'LM Studio' }).waitFor();
    assert(await field.inputValue() === 'D:\\', `the path field shows ${await field.inputValue()}`);
    assert(await focusedFolder(page) === 'AI', `after opening a drive the keyboard is on "${await focusedFolder(page)}"`);
    assert(await dialog.locator('.folder-item', { hasText: 'AI' }).first().locator('.badge').innerText() === '3 models', 'the folder with models has no mark');
    assert(await dialog.locator('.folder-item', { hasText: 'Games' }).locator('.badge').count() === 0, 'a folder without models is marked');
    assert(/Architect sees 5 models in this folder\./.test(await status.innerText()), `the drive's line says: ${await status.innerText()}`);
    assert(await dialog.getByRole('button', { name: 'Use this folder' }).getAttribute('aria-disabled') === 'false', 'a folder that can be read cannot be used');
    await page.mouse.move(100, 800);
    await shot(page, P, 'folder-dialog-drive');
    // A long name is cut, not wrapped over the mark and the arrow.
    await page.keyboard.type('pho');
    assert(await focusedFolder(page) === 'Photos', `typing "pho" went to "${await focusedFolder(page)}"`);
    await page.keyboard.press('ArrowRight');
    const long = dialog.locator('.folder-item').first();
    await long.waitFor();
    await page.waitForFunction(() => document.querySelector('.folder-dialog input').value === 'D:\\Photos');
    const fits = await long.evaluate((el) => el.scrollWidth <= el.clientWidth + 1 && el.getBoundingClientRect().height < 48);
    assert(fits, 'a long folder name breaks the row');
    assert(/No models in this folder/.test(await status.innerText()), `a folder without models says: ${await status.innerText()}`);
    // Backspace goes up and lands on the folder we came from.
    await page.keyboard.press('Backspace');
    await page.waitForFunction(() => document.querySelector('.folder-dialog input').value === 'D:\\');
    await page.waitForFunction(() => document.activeElement?.classList.contains('folder-item'));
    assert(await focusedFolder(page) === 'Photos', `going up landed on "${await focusedFolder(page)}"`);
    // A folder Windows protects, and a drive that is gone: said in words, and not usable.
    await dialog.locator('.folder-item', { hasText: 'Private' }).click();
    await dialog.locator('.folder-status.is-problem', { hasText: 'This folder is protected' }).waitFor();
    assert(await dialog.getByRole('button', { name: 'Use this folder' }).getAttribute('aria-disabled') === 'true', 'a protected folder can be used');
    await shot(page, P, 'folder-dialog-protected');
    await page.keyboard.press('Alt+ArrowUp');
    await dialog.locator('.folder-item', { hasText: 'Private' }).waitFor();
    await field.fill('Z:\\');
    await page.keyboard.press('Enter');
    await dialog.locator('.folder-status.is-problem', { hasText: 'can’t be reached right now' }).or(dialog.locator('.folder-status.is-problem', { hasText: "can't be reached right now" })).waitFor();
    // Something that is no path: the reason, and the dialog stays where it was.
    con.allow.push(/status of 400/);
    await field.fill('my models');
    await page.keyboard.press('Enter');
    await dialog.locator('.folder-status.is-problem', { hasText: 'Type the full path of a folder' }).waitFor();
    assert(await dialog.getByRole('button', { name: 'Use this folder' }).getAttribute('aria-disabled') === 'true', 'a path the PC refused can still be used');
    con.allow.pop();
    // A pasted path, opened with Enter (written the way people type it).
    await field.fill('"e:/llm/"');
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => document.querySelector('.folder-dialog input').value === 'E:\\LLM');
    assert(/Architect sees 1 model in this folder\./.test(await status.innerText()), `the typed folder's line says: ${await status.innerText()}`);
    await page.keyboard.press('Escape');
    await dialog.waitFor({ state: 'detached' });
  });

  await step(page, P, 'folder dialog: "Use this folder" adds it, also for a path that was only typed', async () => {
    await page.getByRole('button', { name: 'Look in another folder…' }).click();
    const dialog = page.getByRole('dialog', { name: 'Choose a folder' });
    const use = dialog.getByRole('button', { name: 'Use this folder' });
    await dialog.locator('.folder-item').first().waitFor();
    await dialog.getByRole('textbox', { name: 'Folder path' }).fill('e:\\llm');
    assert(await use.getAttribute('aria-disabled') === 'false', 'a typed path cannot be used');
    // The line under the list is about the typed path now, not about the folder that was open.
    const typedLine = await dialog.locator('.folder-status').innerText();
    assert(/Press Open to look inside, or use this folder as it is\./.test(typedLine), `with a typed path the line says: ${typedLine}`);
    await use.click();
    await dialog.waitFor({ state: 'detached' });
    await page.locator('.way-wait', { hasText: 'Reading the models in' }).waitFor();
    await page.locator('.way [role="radio"]', { hasText: 'Mistral Small 4 24B' }).waitFor();
    assert((await folders()).includes('E:\\LLM'), `the folder was saved as ${await folders()}`);
    assert(await page.locator('.way [role="radio"][aria-checked="true"]').count() === 1, 'the choice was lost when a folder was added');
    await page.getByRole('button', { name: 'Continue' }).click();
    await page.getByRole('button', { name: 'Start chatting' }).waitFor();
    assert(/add a folder with models you have/.test(await page.locator('.onboard').innerText()), 'the last step does not say where folders are added later');
    await page.getByRole('button', { name: 'Start chatting' }).click();
    await composer(page).waitFor();
  });

  // ---- a PC without models: nothing is found, the download list is right there ----
  const base2 = await preview(['--first-run']);
  const page2 = await ctx.newPage();
  const con2 = watchConsole(page2, P);
  await page.close();

  await step(page2, P, 'nothing found: where Architect looked, "Choose a folder…" and the download list', async () => {
    await previewHelper(base2, 'find?kind=none&seconds=0.4');
    await toModelStep(page2, base2);
    const note = page2.locator('.way-note', { hasText: 'found no models' });
    await note.waitFor();
    assert(/^Architect looked in your own folders, in other AI apps and on your drives and found no models\.$/.test(await note.innerText()), `the sentence reads: ${await note.innerText()}`);
    await assertBothWays(page2, 'with nothing found');
    assert(await page2.getByRole('button', { name: 'Choose a folder…' }).isVisible(), '"Choose a folder…" is missing');
    const dl = await page2.locator('.choice[data-focus-key^="dl:"]').first().boundingBox();
    assert(dl.y + dl.height < 900, 'the download list is not on screen when nothing was found');
    assert(/Choose a folder or download a model to continue\./.test(await hintText(page2)), `the hint with nothing found says: ${await hintText(page2)}`);
    await page2.mouse.move(100, 500);
    await shot(page2, P, 'onboarding-3-nothing-found');
    // Ollama's models can't be used: said once, with the way out.
    await previewHelper(base2, 'find?kind=ollama&seconds=0.2');
    await page2.getByRole('button', { name: 'Search again' }).click();
    await page2.locator('.way-note', { hasText: 'Ollama' }).waitFor();
    // The search ran out of time, or could not start: said plainly, and both ways stay.
    await previewHelper(base2, 'find?kind=partial&seconds=0.2');
    await page2.getByRole('button', { name: 'Search again' }).click();
    await page2.locator('.way-note', { hasText: 'didn’t have time to look everywhere' }).waitFor();
    await page2.locator('.found-folder').first().waitFor();
    con2.allow.push(/status of 503/);
    await previewHelper(base2, 'find?kind=busy');
    await page2.getByRole('button', { name: 'Search again' }).click();
    await page2.locator('.way-note', { hasText: 'still waiting for another folder' }).waitFor();
    con2.allow.pop();
    await assertBothWays(page2, 'after a search that failed');
    assert(await page2.getByRole('button', { name: 'Choose a folder…' }).isVisible(), '"Choose a folder…" is gone after a failed search');
  });

  await step(page2, P, 'a folder without models says so and changes nothing', async () => {
    await page2.getByRole('button', { name: 'Choose a folder…' }).click();
    const dialog = page2.getByRole('dialog', { name: 'Choose a folder' });
    await dialog.locator('.folder-item').first().waitFor();
    await dialog.getByRole('textbox', { name: 'Folder path' }).fill('D:\\Backups');
    await dialog.getByRole('button', { name: 'Use this folder' }).click();
    await page2.locator('.way-wait', { hasText: 'Reading the models in' }).waitFor();
    assert(await focusIs(page2, '[data-focus-key="browse"]'), 'the keyboard was dropped while the folder was read');
    await page2.locator('.way-note', { hasText: 'Architect found no new models it can use in D:\\Backups' }).waitFor({ timeout: 15000 });
    assert(await page2.getByRole('button', { name: 'Continue' }).isDisabled(), 'Continue is on although the folder had no models');
    await assertBothWays(page2, 'after an empty folder');
    await shot(page2, P, 'onboarding-3-folder-empty');
  });

  await step(page2, P, 'download running: the hint follows it, the first way stays', async () => {
    const first = page2.locator('.choice[data-focus-key^="dl:"]').first();
    await first.getByRole('button', { name: 'Download', exact: true }).click();
    await first.locator('.card-progress').waitFor();
    await page2.waitForFunction(() => /Continue becomes available when the download finishes/.test(document.querySelector('.onboard-hint')?.textContent || ''));
    await assertBothWays(page2, 'while downloading');
    assert(await page2.getByRole('button', { name: 'Choose a folder…' }).isVisible(), '"Choose a folder…" is gone while a download runs');
    await page2.waitForTimeout(600);
    await shot(page2, P, 'onboarding-3-download-running');
    await page2.locator('.way [role="radio"][aria-checked="true"]').waitFor({ timeout: 20000 });
    assert(await page2.getByRole('button', { name: 'Continue' }).isEnabled(), 'Continue stays off after the download');
  });

  // ---- setup finished elsewhere while this page only looked: it still closes by itself ----
  const base3 = await preview(['--first-run']);
  const page3 = await ctx.newPage();
  const con3 = watchConsole(page3, P);
  await page2.close();

  await step(page3, P, 'looking for models is not "this page set it up": setup still closes when finished elsewhere', async () => {
    await previewHelper(base3, 'find?kind=found&seconds=30');
    let cancelled = false;
    page3.on('request', (r) => { if (r.url().endsWith('/api/models/find/cancel')) cancelled = true; });
    // llama.cpp was installed from the tray: this page has done nothing itself so far.
    await page3.goto(`${base3}/`);
    await page3.getByRole('button', { name: 'Get started' }).click();
    await previewHelper(base3, 'finish-setup?models=0');
    await page3.getByRole('button', { name: 'Continue' }).click();
    await page3.locator('.way-wait', { hasText: 'Looking for models on this PC…' }).waitFor();
    await postJSON(base3, '/__preview/finish-setup');
    await page3.locator('.onboard').waitFor({ state: 'detached' });
    await composer(page3).waitFor();
    // The search nobody waits for any more is ended on the PC.
    await until(async () => cancelled, 'the search to be cancelled');
  });

  // ---- many models and folders: the lists start short, so the second way stays near ----
  const page4 = await ctx.newPage();
  const con4 = watchConsole(page4, P);
  await page3.close();
  await step(page4, P, 'models Architect knows already come first; the search and the folder dialog stay within reach', async () => {
    const base5 = await preview(['--first-run']);
    const known = Array.from({ length: 7 }, (_, i) => ({ id: `m${i}`, name: `Model ${i + 1}`, quant: 'Q4_K_M', params: '8B', sizeBytes: 5e9, vision: false,
      source: 'folder', path: `C:\\Users\\Alex\\Models\\m${i}.gguf`, state: 'unloaded', current: false, settings: {}, fit: i === 5 ? 'gpu' : 'cpu', fitText: i === 5 ? 'Fits your GPU' : 'Runs on the processor', usable: true }));
    await page4.route('**/api/models', (route) => (route.request().method() === 'GET' ? route.fulfill({ json: { current: '', models: known } }) : route.continue()));
    let searched = 0;
    page4.on('request', (r) => { if (r.url().endsWith('/api/models/find')) searched++; });
    await previewHelper(base5, 'find?kind=found&seconds=0.3');
    await toModelStep(page4, base5);
    const radios = page4.locator('.way [role="radio"]');
    await radios.first().waitFor();
    assert(await radios.count() === 4, `${await radios.count()} of 7 models are shown at first`);
    assert(/Model 6/.test(await page4.locator('.way [role="radio"][aria-checked="true"]').innerText()), 'the model that fits best is not chosen, or not among those shown');
    assert(await page4.getByRole('button', { name: 'Continue' }).isEnabled(), 'Continue is off with models on the PC');
    await page4.waitForTimeout(500);
    assert(searched === 0, 'the PC was searched although Architect knows models already');
    assert(await page4.getByRole('button', { name: 'Look in another folder…' }).isVisible() && await page4.getByRole('button', { name: 'Search this PC' }).isVisible(), 'the folder dialog or the search is out of reach');
    await assertBothWays(page4, 'with models known');
    await shot(page4, P, 'onboarding-3-models-known');
    // The second way is named next to the first heading, and one press goes there.
    await page4.getByRole('button', { name: 'or download a new one' }).focus();
    await page4.keyboard.press('Enter');
    assert(await page4.evaluate(() => document.activeElement?.id) === 'way-get', 'the keyboard is not on "Download a new one" after the link to it');
    const getY = (await page4.locator('#way-get').boundingBox()).y;
    assert(getY >= 0 && getY < 700, `"Download a new one" is at ${Math.round(getY)}px after the link to it`);
    await page4.getByRole('button', { name: 'Show all 7 models' }).click();
    await page4.waitForFunction(() => document.querySelectorAll('.way [role="radio"]').length === 7);
    assert(/Model 4/.test(await page4.evaluate(() => document.activeElement?.textContent || '')), 'the keyboard is not on the first model that was added to the list');
    await page4.getByRole('button', { name: 'Search this PC' }).click();
    await page4.locator('.found-folder').first().waitFor();
    assert(searched === 1, `the search ran ${searched} times`);
    await page4.unroute('**/api/models');
  });

  await step(page4, P, 'long lists start short and open with "Show all"', async () => {
    const base4 = await preview(['--first-run']);
    const many = Array.from({ length: 9 }, (_, i) => ({ path: `D:\\Models\\Set ${i + 1}`, name: `Set ${i + 1}`, app: '', models: 2, sizeBytes: 9e9, names: ['Alpha', 'Beta'] }));
    await page4.route('**/api/models/find', (route) => route.fulfill({ json: { folders: many, complete: true, ollama: false } }));
    await toModelStep(page4, base4);
    await page4.locator('.found-folder').first().waitFor();
    assert(await page4.locator('.found-folder').count() === 3, `${await page4.locator('.found-folder').count()} folders are shown at first`);
    const more = page4.getByRole('button', { name: 'Show all 9 folders' });
    await more.focus();
    await page4.keyboard.press('Enter');
    await page4.waitForFunction(() => document.querySelectorAll('.found-folder').length === 9);
    assert(await page4.evaluate(() => document.activeElement?.getAttribute('aria-label')) === 'Use the folder D:\\Models\\Set 4', 'the keyboard is not on the first folder that was added to the list');
    await assertBothWays(page4, 'with many folders');
  });

  await step(page4, P, 'no console errors (own models)', async () => {
    const all = [...con.errors, ...con2.errors, ...con3.errors, ...con4.errors];
    assert(all.length === 0, `console errors: ${all.join(' | ')}`);
  });
  await ctx.close();
}

/** Settings → Models → Model folders: "Browse…" opens the same folder dialog. */
async function settingsBrowse(browser, base) {
  const P = 'desktop';
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);

  await step(page, P, 'settings: Browse… adds a folder through the folder dialog', async () => {
    await page.goto(`${base}/`);
    await composer(page).waitFor();
    await openSettingsTab(page, 'models');
    const browse = page.locator('.settings-page form.add-row').getByRole('button', { name: 'Browse…' });
    await browse.scrollIntoViewIfNeeded();
    await shot(page, P, 'settings-models-folders');
    await browse.focus();
    await page.keyboard.press('Enter');
    const dialog = page.getByRole('dialog', { name: 'Choose a folder' });
    await dialog.locator('.folder-item').first().waitFor();
    await shot(page, P, 'settings-folder-dialog');
    // Esc closes the folder dialog only, and Settings is still there underneath.
    await page.keyboard.press('Escape');
    await dialog.waitFor({ state: 'detached' });
    assert(await page.locator('.settings').count() === 1, 'Esc in the folder dialog closed Settings too');
    assert(await focusIs(page, '.settings-page form.add-row .btn'), 'the keyboard did not return to Browse…');
    assert(!(await getJSON(base, '/api/settings')).modelFolders.includes('E:\\LLM'), 'the preview already has the folder');
    await page.keyboard.press('Enter');
    await dialog.locator('.folder-item', { hasText: 'Removable drive (E:)' }).click();
    await dialog.locator('.folder-item', { hasText: 'LLM' }).click();
    await page.waitForFunction(() => document.querySelector('.folder-dialog input').value === 'E:\\LLM');
    await dialog.getByRole('button', { name: 'Use this folder' }).click();
    await dialog.waitFor({ state: 'detached' });
    await page.locator('.toast', { hasText: 'Folder added. Looking for models…' }).waitFor();
    await page.locator('.settings-page .folder-row', { hasText: 'E:\\LLM' }).waitFor();
    assert((await getJSON(base, '/api/settings')).modelFolders.includes('E:\\LLM'), 'the folder was not saved');
    await page.locator('.settings-page .model-row-name', { hasText: 'Mistral Small 4 24B' }).waitFor({ timeout: 8000 });
    assert(await page.locator('.settings-page form.add-row input').inputValue() === '', 'the path stays in the field after it was added');
  });

  await step(page, P, 'no console errors (settings browse)', async () => {
    assert(con.errors.length === 0, `console errors: ${con.errors.join(' | ')}`);
  });
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------
// First run finished somewhere else (the tray, another tab): setup closes into the chat
// ---------------------------------------------------------------------------------------------

async function setupFinishedElsewhere(browser, base) {
  const P = 'desktop';
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);

  await step(page, P, 'setup closes when firstRun turns false', async () => {
    await page.goto(`${base}/`);
    await page.getByRole('button', { name: 'Get started' }).waitFor();
    await postJSON(base, '/__preview/finish-setup');
    await page.locator('.onboard').waitFor({ state: 'detached' });
    await composer(page).waitFor();
    await page.locator('.toast', { hasText: 'Architect is set up and ready.' }).waitFor();
    await page.locator('.composer .model-btn', { hasText: 'Gemma 4 12B' }).waitFor();
    await shot(page, P, 'setup-finished-elsewhere');
  });

  await step(page, P, 'no console errors (setup elsewhere)', async () => {
    assert(con.errors.length === 0, `console errors: ${con.errors.join(' | ')}`);
  });
  await ctx.close();
}

async function pairedSetup(browser, base) {
  const P = 'paired';
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);

  await step(page, P, 'setup waits for the PC to install llama.cpp', async () => {
    await page.goto(`${base}/#pair=${PAIR_CODE}`);
    await page.getByRole('button', { name: 'Get started' }).click();
    await page.getByText('Waiting for llama.cpp to be installed on the PC…').waitFor();
    assert(await page.getByRole('button', { name: /Install llama\.cpp|Try again/ }).count() === 0, 'a paired device is offered the Install button');
    await page.waitForTimeout(300);
    await shot(page, P, 'onboarding-engine');
  });

  await step(page, P, 'setup offers both ways to a model, and says where folders are chosen', async () => {
    // What reads the PC's folders is for the PC itself: a paired device never asks for it.
    const asked = [];
    page.on('request', (r) => { if (/\/api\/(models\/find|folders\/list)/.test(r.url())) asked.push(r.url()); });
    await previewHelper(base, 'finish-setup?models=0'); // llama.cpp was installed on the PC
    await page.getByRole('button', { name: 'Continue' }).click();
    await page.locator('.way-title').first().waitFor();
    await assertBothWays(page, 'on a paired device');
    const note = page.locator('.way .pc-only-note');
    assert(await note.innerText() === 'To use models that are already on the PC, choose their folder on the PC running Architect.', `the note reads: ${await note.innerText()}`);
    assert(await page.getByRole('button', { name: /Choose a folder|Look in another folder|Search/ }).count() === 0, 'a paired device is offered the PC\'s folders');
    assert(await hintText(page) === 'Download a model to continue. You can add more later.', `the hint reads: ${await hintText(page)}`);
    await page.waitForTimeout(600);
    assert(asked.length === 0, `a paired device asked for the PC's folders: ${asked}`);
    await shot(page, P, 'onboarding-3-model');
    await postJSON(base, '/__preview/finish-setup');
    await page.locator('.onboard').waitFor({ state: 'detached' });
    await composer(page).waitFor();
  });

  await step(page, P, 'no console errors (setup)', async () => {
    assert(con.errors.length === 0, `console errors: ${con.errors.join(' | ')}`);
  });
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------
// Desktop: behaviour under slow answers, lost connections and a second device
// ---------------------------------------------------------------------------------------------

/** A 1x1 PNG. */
const DOT_PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==', 'base64');

const getJSON = async (base, urlPath) => (await fetch(`${base}${urlPath}`)).json();
const previewHelper = async (base, what) => {
  const res = await fetch(`${base}/__preview/${what}`, { method: 'POST' });
  if (!res.ok) throw new Error(`/__preview/${what}: ${res.status}`);
};
/** Wait until fn() (async) returns something truthy; returns it. */
async function until(fn, what, timeout = 5000) {
  const end = Date.now() + timeout;
  for (;;) {
    const v = await fn();
    if (v) return v;
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await new Promise((r) => setTimeout(r, 100));
  }
}
const chatIdOf = (page) => (/#\/chat\/([^/?]+)/.exec(page.url()) || [])[1] || '';
const focusIs = (page, selector) => page.evaluate((sel) => !!document.activeElement && document.activeElement.matches(sel), selector);

const card0 = (page) => page.locator('.settings .card', { hasText: 'gpt-oss 20B' });

/** The size of the area that reacts to a tap on the first visible match (pseudo-element expanders count). */
function hitSize(page, selector) {
  return page.evaluate((sel) => {
    const el = [...document.querySelectorAll(sel)].find((e) => e.getBoundingClientRect().width > 0);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    const hits = (x, y) => { const t = document.elementFromPoint(x, y); return !!t && (t === el || el.contains(t)); };
    if (!hits(cx, cy)) return { w: 0, h: 0 };
    let [l, rr, t, b] = [cx, cx, cy, cy];
    while (hits(l - 1, cy)) l--;
    while (hits(rr + 1, cy)) rr++;
    while (hits(cx, t - 1)) t--;
    while (hits(cx, b + 1)) b++;
    return { w: rr - l + 1, h: b - t + 1 };
  }, selector);
}

async function desktopBehaviour(browser, base) {
  const P = 'desktop';
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  const newChat = async () => {
    await page.locator('.sidebar .nav-row').first().click();
    await page.locator('.main.is-empty').waitFor();
  };

  await step(page, P, 'Enter sends, Shift+Enter starts a new line', async () => {
    await page.goto(`${base}/`);
    await composer(page).waitFor();
    await composer(page).click();
    await page.keyboard.type('Line one');
    await page.keyboard.press('Shift+Enter');
    await page.keyboard.type('hello there');
    assert(await composer(page).inputValue() === 'Line one\nhello there', 'Shift+Enter did not start a new line');
    assert(!/#\/chat\//.test(page.url()), 'Shift+Enter sent the message');
    await page.keyboard.press('Enter');
    await page.waitForURL(/#\/chat\//);
    await page.locator('.msg-user .bubble', { hasText: 'Line one' }).waitFor();
    await waitReplyDone(page);
    assert(await composer(page).inputValue() === '', 'the message box was not emptied after sending');
  });

  await step(page, P, 'message box is one line high after the first message', async () => {
    const height = () => composer(page).evaluate((el) => el.getBoundingClientRect().height);
    const before = await height();
    await composer(page).click();
    await page.keyboard.type('x');
    const after = await height();
    await page.keyboard.press('Backspace');
    assert(Math.abs(before - after) < 1, `the message box changed height on the first key press (${before} -> ${after})`);
    assert(before < 60, `the message box kept its tall new-chat height (${before}px)`);
  });

  await step(page, P, 'Retry writes the reply again', async () => {
    const count = await page.locator('.msg-assistant').count();
    const first = await lastAssistant(page).getAttribute('data-id');
    await lastAssistant(page).hover();
    await lastAssistant(page).getByRole('button', { name: 'Retry' }).click();
    await page.waitForFunction((id) => {
      const m = [...document.querySelectorAll('.msg-assistant')].pop();
      return m && m.dataset.id && m.dataset.id !== id;
    }, first);
    await waitReplyDone(page);
    assert(await page.locator('.msg-assistant').count() === count, 'Retry added a reply instead of replacing the last one');
    assert((await lastAssistant(page).locator('.msg-body').innerText()).length > 10, 'the new reply is empty');
  });

  await step(page, P, 'attach a picture; it comes back when sending fails', async () => {
    await page.locator('.composer input[type="file"]').setInputFiles({ name: 'dot.png', mimeType: 'image/png', buffer: DOT_PNG });
    await page.locator('.attachment img').waitFor();
    await composer(page).fill('hello, what is in this picture?');
    con.allow.push(/status of 500/);
    await page.route('**/api/chats/*/send', (route) => route.fulfill({
      status: 500, contentType: 'application/json', body: JSON.stringify({ error: 'Architect couldn’t send that just now.' }),
    }), { times: 1 });
    await page.locator(SEND).click();
    await page.locator('.toast.error', { hasText: 'couldn’t send that' }).waitFor();
    assert(await composer(page).inputValue() === 'hello, what is in this picture?', 'the text did not come back after the failed send');
    assert(await page.locator('.attachment img').count() === 1, 'the picture did not come back after the failed send');
    con.allow.pop();
    await page.locator(SEND).click();
    await page.locator('.msg-user .msg-images img').last().waitFor();
    await waitReplyDone(page);
    assert(await page.locator('.attachment').count() === 0, 'the picture is still in the message box after sending');
    const chat = await getJSON(base, `/api/chats/${chatIdOf(page)}`);
    const sent = chat.messages.filter((m) => m.role === 'user').pop();
    assert(sent.images?.length === 1 && sent.images[0].startsWith('data:image/'), 'the PC did not receive the picture');
  });

  await step(page, P, 'Stop pressed while the message is still being sent', async () => {
    await previewHelper(base, 'delay?what=send&seconds=1.5');
    await sendMessage(page, 'Give me a long answer about trees');
    await page.locator('.send-btn.is-stop').waitFor({ timeout: 1000 }); // Stop is there before the PC answered
    await page.locator('.send-btn.is-stop').click();
    await previewHelper(base, 'delay?what=send&seconds=0');
    await lastAssistant(page).locator('.msg-stopped').waitFor({ timeout: 6000 });
    await page.waitForFunction(() => !document.querySelector('.send-btn.is-stop'));
    const chat = await getJSON(base, `/api/chats/${chatIdOf(page)}`);
    assert(chat.generating === false, 'the PC is still writing the reply that was stopped');
  });

  await step(page, P, 'first message shows at once while the chat is being created; a second one waits', async () => {
    await newChat();
    const before = (await getJSON(base, '/api/chats')).length;
    await previewHelper(base, 'delay?what=create&seconds=1.2');
    await composer(page).fill('First hello');
    await page.keyboard.press('Enter');
    await page.locator('.msg-user .bubble', { hasText: 'First hello' }).waitFor({ timeout: 800 });
    await composer(page).fill('Second hello');
    await page.keyboard.press('Enter');
    await previewHelper(base, 'delay?what=create&seconds=0');
    await page.waitForURL(/#\/chat\//);
    await waitReplyDone(page);
    const after = await getJSON(base, '/api/chats');
    assert(after.length === before + 1, `one message made ${after.length - before} chats`);
    assert(await composer(page).inputValue() === 'Second hello', 'the second message was lost instead of waiting in the message box');
    assert(await page.locator('.msg-user').count() === 1, 'the second message was sent while the first was still being sent');
    await composer(page).fill('');
  });

  await step(page, P, 'a message sent while a chat is opening goes into that chat', async () => {
    const chats = await getJSON(base, '/api/chats');
    const target = chats.find((c) => /transformers/.test(c.title));
    await previewHelper(base, 'delay?what=chat&seconds=1.2');
    await page.locator('.chat-link', { hasText: 'Explain how transformers work' }).click();
    await page.locator('.thread-loading').waitFor(); // the chat is on its way, nothing of it is here yet
    await composer(page).fill('hello again, tell me more');
    await page.keyboard.press('Enter');
    assert(await page.locator('.thread-loading').count() === 1, 'the chat had already arrived: nothing was tested');
    await previewHelper(base, 'delay?what=chat&seconds=0');
    await page.locator('.msg-user .bubble', { hasText: 'hello again, tell me more' }).waitFor();
    await until(async () => (await getJSON(base, `/api/chats/${target.id}`)).messages.some((m) => m.content === 'hello again, tell me more'),
      'the message to reach the chat that was opening');
    await until(async () => !(await getJSON(base, `/api/chats/${target.id}`)).generating, 'the reply', 10000);
    await waitReplyDone(page);
    assert(chatIdOf(page) === target.id, 'the message went into another chat');
    assert((await getJSON(base, '/api/chats')).length === chats.length, 'a new chat was made for a message typed into an open one');
    assert(/running privately/.test(await lastAssistant(page).innerText()), 'the reply is not shown');
  });

  await step(page, P, 'double-click to rename while the PC answers slowly', async () => {
    await previewHelper(base, 'delay?what=chat&seconds=0.8');
    await page.locator('.chat-link', { hasText: 'Fix the bug in my Python script' }).dblclick();
    await page.locator('.chat-rename').waitFor();
    await page.waitForTimeout(1400); // the chat it also opened has arrived by now
    await previewHelper(base, 'delay?what=chat&seconds=0');
    assert(await focusIs(page, '.chat-rename'), 'the name field lost the keyboard when the chat finished opening');
    await page.keyboard.type('Bug hunt');
    await page.keyboard.press('Enter');
    await page.locator('.chat-row', { hasText: 'Bug hunt' }).waitFor();
    assert(await composer(page).inputValue() === '', 'the new name was typed into the message box');
    assert(await focusIs(page, '.chat-row[data-id] .chat-link'), 'after Enter the keyboard is not on the renamed chat');
  });

  await step(page, P, 'a name being typed survives a refresh of the chat list', async () => {
    await page.locator('.chat-link', { hasText: 'Notes from the book club' }).dblclick();
    const input = page.locator('.chat-rename');
    await input.waitFor();
    await page.waitForFunction(() => document.activeElement?.classList.contains('chat-rename'));
    await page.keyboard.type('Half typed');
    // Meanwhile another device starts a chat, and this page hears about it.
    const made = await postJSON(base, '/api/chats', {});
    await postJSON(base, `/api/chats/${made.id}/send`, { content: 'hello from the phone' });
    await page.waitForTimeout(2100);
    const listed = page.waitForResponse((r) => new URL(r.url()).pathname === '/api/chats' && r.request().method() === 'GET');
    await page.evaluate(() => window.dispatchEvent(new Event('online')));
    await listed;
    await page.waitForTimeout(300);
    assert(await input.count() === 1 && await input.inputValue() === 'Half typed', 'the half-typed name was thrown away by the refresh');
    assert(await focusIs(page, '.chat-rename'), 'the name field lost the keyboard');
    await page.keyboard.press('Enter');
    await page.locator('.chat-row', { hasText: 'Half typed' }).waitFor();
    await page.locator('.chat-row', { hasText: 'hello from the phone' }).waitFor(); // the postponed refresh happened
  });

  await step(page, P, 'an open chat shows what another device wrote', async () => {
    const id = chatIdOf(page);
    assert(id, 'no chat is open');
    await page.locator('.msg').first().waitFor();
    await page.waitForTimeout(2100);
    await postJSON(base, `/api/chats/${id}/send`, { content: 'hello, written on my phone' });
    await page.evaluate(() => window.dispatchEvent(new Event('focus'))); // the owner comes back to this window
    await page.locator('.msg-user .bubble', { hasText: 'hello, written on my phone' }).waitFor({ timeout: 5000 });
    await waitReplyDone(page);
    assert(/running privately/.test(await lastAssistant(page).innerText()), 'the reply to the other device\'s message is not shown');
  });

  await step(page, P, 'Ctrl+Shift+O in Settings starts a new chat', async () => {
    assert(chatIdOf(page), 'no chat is open');
    await page.keyboard.press('Control+,');
    await page.locator('.settings').waitFor();
    await page.keyboard.press('Control+Shift+O');
    await page.locator('.settings').waitFor({ state: 'detached' });
    await page.locator('.main.is-empty').waitFor();
    await page.waitForTimeout(500);
    assert(/#\/new$/.test(page.url()), `ended up on ${page.url()} instead of a new chat`);
    assert(await page.locator('.main.is-empty').count() === 1, 'the old chat came back');
    assert(await focusIs(page, '.composer-input'), 'the message box does not have the keyboard');
  });

  await step(page, P, 'new-chat screen keeps still while a model loads', async () => {
    await page.goto(`${base}/#/new`);
    await page.locator('.main.is-empty .chip').first().waitFor();
    await page.waitForTimeout(700); // greeting decode
    const tops = () => page.evaluate(() => ['.hero', '.composer', '.chip'].map((s) => Math.round(document.querySelector(s).getBoundingClientRect().top * 10) / 10));
    const idle = await tops();
    await postJSON(base, '/api/models/select', { id: 'llama-3.3-8b-instruct-Q8_0' });
    await page.locator('.composer-status', { hasText: /Loading/ }).waitFor({ timeout: 3000 });
    const loading = await tops();
    assert(String(loading) === String(idle), `the screen moved when loading started: ${idle} -> ${loading}`);
    await shot(page, P, 'new-chat-model-loading');
    await page.locator('.composer .model-btn', { hasText: 'Llama 3.3 8B' }).waitFor({ timeout: 8000 });
    await page.waitForFunction(() => !document.querySelector('.composer-status')?.textContent, null, { timeout: 8000 });
    const done = await tops();
    assert(String(done) === String(idle), `the screen moved when loading ended: ${idle} -> ${done}`);
    await postJSON(base, '/api/models/select', { id: 'gemma-4-12b-it-Q4_K_M' });
    await page.locator('.composer .model-btn', { hasText: 'Gemma 4 12B' }).waitFor({ timeout: 8000 });
    await until(async () => (await getJSON(base, '/api/status')).model.state === 'loaded', 'the model to load', 8000);
  });

  await step(page, P, 'Undo for a deleted chat with the keyboard', async () => {
    const row = page.locator('.chat-row', { hasText: 'Half typed' });
    await row.locator('.chat-more').focus();
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => document.activeElement?.getAttribute('role') === 'menuitem');
    await page.keyboard.press('End');
    assert(await page.evaluate(() => document.activeElement.textContent.trim()) === 'Delete', 'End did not reach Delete in the menu');
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => document.activeElement?.closest('[role="alertdialog"]') && document.activeElement.textContent.trim() === 'Cancel');
    await page.keyboard.press('Tab'); // from Cancel to Delete
    assert(await page.evaluate(() => document.activeElement.textContent.trim()) === 'Delete', 'Tab did not reach Delete in the dialog');
    await page.keyboard.press('Enter');
    await row.waitFor({ state: 'detached' });
    await page.waitForFunction(() => document.activeElement?.classList.contains('toast-action'), null, { timeout: 2000 });
    await page.waitForTimeout(5500); // time to read the message and decide
    assert(await focusIs(page, '.toast-action'), 'Undo was gone after five seconds');
    await page.keyboard.press('Enter');
    await row.waitFor();
    await page.waitForTimeout(600);
    assert((await getJSON(base, '/api/chats')).some((c) => c.title === 'Half typed'), 'the chat was deleted although Undo was pressed');
    assert(await page.evaluate(() => document.activeElement !== document.body), 'the keyboard was left nowhere after Undo');
  });

  await step(page, P, 'settings tabs for keyboard and screen reader', async () => {
    await openSettingsTab(page, 'general');
    const info = await page.evaluate(() => {
      const list = document.querySelector('.settings [role="tablist"]');
      const tabs = [...list.querySelectorAll('[role="tab"]')];
      const panel = document.querySelector('.settings [role="tabpanel"]');
      const selected = tabs.find((t) => t.getAttribute('aria-selected') === 'true');
      return {
        onlyTabs: [...list.children].every((c) => c.getAttribute('role') === 'tab'),
        named: !!(list.getAttribute('aria-label') || document.getElementById(list.getAttribute('aria-labelledby') || '')),
        controls: tabs.every((t) => t.getAttribute('aria-controls') === panel.id),
        labelled: panel.getAttribute('aria-labelledby') === selected?.id,
        tabStops: tabs.filter((t) => t.tabIndex === 0).length,
        scroll: [panel.scrollHeight, panel.clientHeight],
      };
    });
    assert(info.onlyTabs, 'the tab list holds something that is not a tab');
    assert(info.named && info.controls && info.labelled, `tabs and page are not linked: ${JSON.stringify(info)}`);
    assert(info.tabStops === 1, `${info.tabStops} tabs are in the Tab order instead of one`);
    assert(info.scroll[0] === info.scroll[1], `General scrolls although it fits (${info.scroll[0]} of ${info.scroll[1]})`);
    await page.locator('.settings-tab[data-tab="general"]').focus();
    await page.keyboard.press('ArrowDown');
    assert(await focusIs(page, '.settings-tab[data-tab="models"]'), 'Arrow Down does not move to the next tab');
    await page.keyboard.press('End');
    assert(await focusIs(page, '.settings-tab[data-tab="about"]'), 'End does not move to the last tab');
  });

  await step(page, P, 'a changed setting is saved, also after Architect restarted', async () => {
    await openSettingsTab(page, 'general');
    const stale = [];
    const watch = (r) => { if (r.status() === 409) stale.push(r.url()); };
    page.on('response', watch);
    const sw = page.getByRole('switch', { name: 'Open chat at startup' });
    assert(await sw.getAttribute('aria-checked') === 'true', 'unexpected start value');
    await sw.click();
    await page.waitForFunction(() => fetch('/api/settings').then((r) => r.json()).then((s) => s.openChatOnStartup === false));
    await page.reload();
    await page.locator('.settings').waitFor();
    assert(await page.getByRole('switch', { name: 'Open chat at startup' }).getAttribute('aria-checked') === 'false', 'the change was gone after a reload');
    // Architect restarts while this page stays open: it no longer knows the settings this page loaded.
    // (a) The page notices the break and loads them again by itself.
    con.allow.push(/status of 503/);
    await previewHelper(base, 'restart');
    const reloaded = page.waitForResponse((r) => new URL(r.url()).pathname === '/api/settings' && r.request().method() === 'GET', { timeout: 15000 });
    await previewHelper(base, 'drop-events?seconds=1');
    await reloaded;
    await page.locator('.banner').waitFor({ state: 'hidden', timeout: 15000 });
    con.allow.pop();
    await page.waitForTimeout(300);
    await page.getByRole('radiogroup', { name: 'Background animation' }).getByRole('radio', { name: 'Off' }).click();
    await page.waitForFunction(() => fetch('/api/settings').then((r) => r.json()).then((s) => s.digitalRain === false));
    assert(stale.length === 0, 'after reconnecting the page still sent settings the PC no longer knew');
    // (b) A restart the page did not notice: the change is made to the settings as they are now.
    con.allow.push(/status of 409/);
    await previewHelper(base, 'restart');
    await page.getByRole('switch', { name: 'Open chat at startup' }).click();
    await page.waitForFunction(() => fetch('/api/settings').then((r) => r.json()).then((s) => s.openChatOnStartup === true), null, { timeout: 5000 });
    con.allow.pop();
    page.off('response', watch);
    assert(await page.locator('.toast.error').count() === 0, `an error was shown: ${await page.locator('.toast.error').allInnerTexts()}`);
    assert(await page.getByRole('switch', { name: 'Open chat at startup' }).getAttribute('aria-checked') === 'true', 'the switch went back');
    const saved = await getJSON(base, '/api/settings');
    assert(saved.digitalRain === false && saved.openChatOnStartup === true, 'the settings on the PC are not what the page shows');
  });

  await step(page, P, 'Classic Llama Chat opens the address the PC gives', async () => {
    await page.route('**/api/engine', async (route) => {
      const res = await route.fetch();
      const body = await res.json();
      await route.fulfill({ response: res, json: { ...body, classicUrl: 'http://127.0.0.1:9123/' } });
    });
    await openSettingsTab(page, 'engine');
    const link = page.locator('.settings-page .row', { hasText: 'llama.cpp’s own chat page' }).getByRole('link', { name: 'Open' });
    await link.waitFor();
    assert(await link.getAttribute('href') === 'http://127.0.0.1:9123/', `Classic Llama Chat opens ${await link.getAttribute('href')}`);
    await page.unroute('**/api/engine');
  });

  await step(page, P, 'closing a model page with unsaved changes asks first', async () => {
    await openSettingsTab(page, 'models');
    await page.locator('.settings-page .row.is-clickable').first().click();
    await page.waitForURL(/#\/settings\/models\/model:/);
    const id = decodeURIComponent(/model:(.+)$/.exec(page.url())[1]);
    const prompt = page.getByRole('textbox', { name: 'System prompt' });
    await prompt.fill('Answer in one sentence.');
    await page.keyboard.press('Escape');
    const ask = page.locator('.dialog', { hasText: 'Save your changes?' });
    await ask.waitFor();
    await shot(page, P, 'settings-unsaved');
    await ask.getByRole('button', { name: 'Cancel' }).click();
    await ask.waitFor({ state: 'detached' });
    assert(await prompt.inputValue() === 'Answer in one sentence.', 'Cancel did not keep the page as it was');
    // The browser's Back (a swipe on the iPhone) asks too, and Cancel keeps the page and its address.
    const address = page.url();
    await page.goBack();
    await ask.waitFor();
    await ask.getByRole('button', { name: 'Cancel' }).click();
    await ask.waitFor({ state: 'detached' });
    assert(page.url() === address, `Back and Cancel left the address at ${page.url()}`);
    assert(await page.locator('.settings').count() === 1 && await prompt.inputValue() === 'Answer in one sentence.', 'Back dropped the unsaved changes');
    await page.locator('.settings-close').click(); // the X asks too
    await ask.waitFor();
    await ask.getByRole('button', { name: 'Discard' }).click();
    await page.locator('.settings').waitFor({ state: 'detached' });
    const model = () => getJSON(base, '/api/models').then((m) => m.models.find((x) => x.id === id));
    assert(!(await model()).settings?.systemPrompt, 'Discard saved the change');
    await openSettingsTab(page, 'models');
    await page.locator(`.settings-page .row.is-clickable[data-model="${id}"]`).click();
    await page.waitForURL(/#\/settings\/models\/model:/);
    await page.getByRole('textbox', { name: 'System prompt' }).fill('Answer in one sentence.');
    await page.keyboard.press('Escape');
    await ask.waitFor();
    await ask.getByRole('button', { name: 'Save' }).click();
    await page.locator('.settings').waitFor({ state: 'detached' });
    assert((await model()).settings?.systemPrompt === 'Answer in one sentence.', 'Save did not save the change');
    await until(async () => ['loaded', 'unloaded'].includes((await getJSON(base, '/api/status')).model.state), 'the model to reload', 8000);
  });

  await step(page, P, 'typing a folder while the Models page updates', async () => {
    await openSettingsTab(page, 'models');
    const field = page.locator('.settings-page form.add-row input[aria-label="Folder path"]');
    await field.click();
    await page.keyboard.type('D:\\My models');
    await postJSON(base, '/api/models/download', { id: 'unsloth/Phi-5-mini-GGUF:Q4_K_M' }); // status updates, then a new model
    await page.waitForTimeout(1500);
    assert(await field.inputValue() === 'D:\\My models', 'the folder being typed was erased');
    assert(await focusIs(page, 'input[aria-label="Folder path"]'), 'the folder field lost the keyboard');
    await page.keyboard.type(' 2');
    assert(await field.inputValue() === 'D:\\My models 2', 'typing went somewhere else');
    await postJSON(base, '/api/models/download/cancel', { id: 'unsloth/Phi-5-mini-GGUF:Q4_K_M' });
    await field.fill('');
  });

  await step(page, P, 'a download: progress in place, why it stopped, continue, delete', async () => {
    await page.locator('.settings-page .segmented [data-value="download"]').click();
    const card = page.locator('.card', { hasText: 'gpt-oss 20B' });
    // Started with the keyboard: focus stays in the card (on Cancel, where Download was).
    await card.getByRole('button', { name: 'Download', exact: true }).focus();
    await page.keyboard.press('Enter');
    const bar = card.getByRole('progressbar');
    await bar.waitFor();
    assert(await focusIs(page, '.card .dl-slot button'), 'the keyboard was dropped when the download started');
    assert(/gpt-oss 20B/.test(await bar.getAttribute('aria-label') || ''), 'the progress bar has no name');
    // The Cancel button is one and the same element while the numbers change (a click always lands).
    const cancel = await card.getByRole('button', { name: /Cancel download/ }).elementHandle();
    const text0 = await card.locator('.card-progress-text').innerText();
    await cancel.focus();
    await page.waitForFunction(([el, t]) => el.closest('.card').querySelector('.card-progress-text').innerText !== t, [cancel, text0]);
    assert(await cancel.evaluate((el) => el.isConnected && document.activeElement === el), 'Cancel was replaced during progress (a click would miss, focus is lost)');
    await shot(page, P, 'settings-download-running');
    // The connection to Hugging Face drops.
    await previewHelper(base, 'fail-downloads');
    await card.locator('.dl-note', { hasText: 'The download stopped' }).waitFor();
    assert(await focusIs(page, '.card button'), 'the keyboard was dropped when the download stopped');
    // The card says why; a message on top of it would only repeat that.
    await page.waitForTimeout(300);
    assert(await page.locator('.toast', { hasText: 'wasn’t downloaded' }).count() === 0, 'a toast repeats what the card on screen says');
    await page.mouse.move(700, 120);
    await shot(page, P, 'settings-download-failed');
    await card.getByRole('button', { name: 'Continue download' }).click();
    await bar.waitFor();
    assert(Number(await bar.getAttribute('aria-valuenow')) > 0, 'Continue started again from zero');
    await previewHelper(base, 'fail-downloads');
    const remove = card.getByRole('button', { name: /Delete partial files/ });
    await remove.focus();
    await page.keyboard.press('Enter');
    await card.getByRole('button', { name: 'Download', exact: true }).waitFor();
    assert(await focusIs(page, '.card .dl-slot button'), 'the keyboard was dropped when the partial files were deleted');
    assert(await card.locator('.dl-note').isHidden(), 'the reason is still shown after deleting the partial files');
    assert((await getJSON(base, '/api/status')).downloads.length === 0, 'the PC still lists the download');
  });

  await step(page, P, 'a download that stops while Settings is closed: a short message that leads to it', async () => {
    await card0(page).getByRole('button', { name: 'Download', exact: true }).click();
    await card0(page).getByRole('progressbar').waitFor();
    await page.keyboard.press('Escape');
    await page.locator('.settings').waitFor({ state: 'detached' });
    await previewHelper(base, 'fail-downloads');
    const toast = page.locator('.toast.error', { hasText: 'gpt-oss 20B wasn’t downloaded.' });
    await toast.waitFor();
    await page.waitForTimeout(250);
    const box = await toast.boundingBox();
    assert(box.width <= 520.5 && box.height <= 40.5, `the message is ${Math.round(box.width)}x${Math.round(box.height)} px`);
    await shot(page, P, 'download-stopped-toast');
    await toast.getByRole('button', { name: 'Show' }).click();
    await page.waitForURL(/#\/settings\/models\/download/);
    await card0(page).locator('.dl-note', { hasText: 'The download stopped' }).waitFor();
    await card0(page).getByRole('button', { name: /Delete partial files/ }).click();
    await card0(page).getByRole('button', { name: 'Download', exact: true }).waitFor();
    // A long message from the PC wraps instead of stretching across the window.
    const wide = await page.evaluate(async () => {
      const { toast: show } = await import('/assets/ui/toasts.js');
      const el = show('llama.cpp needs to be running to download models. Install it first, then try again from Settings → Models → Download.', { kind: 'error' });
      const r = el.getBoundingClientRect();
      el._dismiss();
      return { width: r.width, lines: Math.round(el.querySelector('.toast-text').getBoundingClientRect().height / 20) };
    });
    assert(wide.width <= 520.5 && wide.lines >= 2, `a long message is ${Math.round(wide.width)} px wide on ${wide.lines} line(s)`);
  });

  await step(page, P, 'a download started by name shows its progress', async () => {
    await page.getByRole('button', { name: 'Advanced: download by name' }).click();
    const field = page.locator('#dl-by-name input');
    await field.fill('someone/broken-model-GGUF:Q4_K_M');
    await field.press('Enter');
    const row = page.locator('.dl-row', { hasText: 'broken model' });
    await row.getByRole('progressbar').waitFor();
    // The preview stops this one a quarter of the way.
    await row.locator('.dl-note', { hasText: 'The download stopped' }).waitFor({ timeout: 8000 });
    await page.mouse.move(700, 120);
    await shot(page, P, 'settings-download-by-name-failed');
    await row.getByRole('button', { name: 'Continue download' }).click();
    await row.getByRole('progressbar').waitFor();
    await row.waitFor({ state: 'detached', timeout: 15000 }); // finished: it is a model on this PC now
    await page.locator('.settings-page .segmented [data-value="installed"]').click();
    await page.locator('.settings-page .row', { hasText: 'broken model' }).first().waitFor();
    await page.keyboard.press('Escape');
    await page.locator('.settings').waitFor({ state: 'detached' });
  });

  await step(page, P, 'a reply of thousands of ">" still opens', async () => {
    await page.goto(`${base}/#/new`);
    await page.locator('.main.is-empty').waitFor();
    await sendMessage(page, 'Write me a nested quote please');
    await page.waitForURL(/#\/chat\//);
    await waitReplyDone(page);
    await lastAssistant(page).locator('.md blockquote').first().waitFor();
    assert(/That was a lot of quoting/.test(await lastAssistant(page).innerText()), 'the rest of the reply is missing');
    await page.reload();
    await page.locator('.msg-assistant .md blockquote').first().waitFor();
    assert(await page.locator('.thread-error').count() === 0, 'the chat could not be opened');
    const depth = await page.locator('.msg-assistant .md blockquote').count();
    assert(depth > 0 && depth <= 32, `${depth} quote levels were built`);
  });

  await step(page, P, 'a reply cut off by a full context says so', async () => {
    await page.goto(`${base}/#/new`);
    await page.locator('.main.is-empty').waitFor();
    await sendMessage(page, 'This one will be cut off');
    await page.waitForURL(/#\/chat\//);
    await waitReplyDone(page);
    const note = lastAssistant(page).locator('.msg-cutoff');
    await note.waitFor();
    assert(/cut off because the chat reached the model’s context size/.test(await note.innerText()), `the note says: ${await note.innerText()}`);
    assert(await note.getAttribute('role') === null, 'a cut-off reply is announced like an error');
    assert(await lastAssistant(page).locator('.msg-notice').count() === 0, 'a cut-off reply is shown as a failed one');
    assert(/largest piece of/.test(await lastAssistant(page).locator('.msg-body').innerText()), 'the text written so far is missing');
    await page.mouse.move(700, 80);
    await shot(page, P, 'reply-cut-off');
    await page.reload(); // the PC keeps the mark: it is still there when the chat is opened again
    await page.locator('.msg-assistant .msg-cutoff').waitFor();
    // An ordinary reply has no such note.
    await sendMessage(page, 'hello');
    await waitReplyDone(page);
    assert(await lastAssistant(page).locator('.msg-cutoff').count() === 0, 'an ordinary reply got the cut-off note');
    assert(await page.locator('.msg-assistant .msg-cutoff').count() === 1, 'the earlier note is gone');
  });

  await step(page, P, 'Keep this PC awake is a switch under Remote access', async () => {
    await openSettingsTab(page, 'remote');
    const sw = page.getByRole('switch', { name: 'Keep this PC awake' });
    await sw.waitFor();
    assert(await sw.getAttribute('aria-checked') === 'true', 'it should be on unless the owner turns it off');
    await sw.click();
    await page.waitForFunction(() => fetch('/api/settings').then((r) => r.json()).then((s) => s.keepAwake === false));
    await page.reload();
    await page.locator('.settings').waitFor();
    assert(await page.getByRole('switch', { name: 'Keep this PC awake' }).getAttribute('aria-checked') === 'false', 'the change was gone after a reload');
    await page.getByRole('switch', { name: 'Keep this PC awake' }).click();
    await page.waitForFunction(() => fetch('/api/settings').then((r) => r.json()).then((s) => s.keepAwake === true));
    // The log page says what a log can give away, next to the button that copies it.
    await openSettingsTab(page, 'logs');
    assert(/Windows user name/.test(await page.locator('.settings-page .logs-note').innerText()), 'no note about what the log contains');
    await page.keyboard.press('Escape');
    await page.locator('.settings').waitFor({ state: 'detached' });
  });

  await step(page, P, 'no console errors (behaviour)', async () => {
    assert(con.errors.length === 0, `console errors: ${con.errors.join(' | ')}`);
  });
  await page.close();

  // A reply whose connection goes silent without closing. The page's clock is driven by the test so
  // the 50 seconds it waits before reconnecting take no time here.
  const page2 = await ctx.newPage();
  const con2 = watchConsole(page2, P);
  await step(page2, P, 'a reply whose connection stalls picks up again', async () => {
    await page2.clock.install();
    await page2.goto(`${base}/`);
    await composer(page2).waitFor();
    await sendMessage(page2, 'Give me a long answer about rivers');
    await page2.waitForURL(/#\/chat\//);
    const length = () => lastAssistant(page2).locator('.msg-body').innerText().then((t) => t.length);
    await page2.waitForFunction(() => ([...document.querySelectorAll('.msg-assistant .msg-body')].pop()?.innerText.length || 0) > 80);
    await previewHelper(base, 'stall-streams');
    // What had arrived is still being written out for a moment: wait until the text stands still.
    let stuck = -1;
    await until(async () => { const n = await length(); const same = n === stuck; stuck = n; return same; }, 'the text to stand still');
    await page2.waitForTimeout(500);
    assert(await length() === stuck, 'the text did not stand still');
    await page2.waitForTimeout(1200);
    assert(await length() === stuck, 'the preview did not stall the reply');
    con2.allow.push(/status of 503|Failed to load resource/);
    await page2.clock.fastForward(51000); // nothing arrived for 50 s, not even a ping
    await page2.waitForFunction((n) => ([...document.querySelectorAll('.msg-assistant .msg-body')].pop()?.innerText.length || 0) > n + 40, stuck, { timeout: 8000 });
    await page2.locator('.send-btn.is-stop').click(); // and Stop works
    await lastAssistant(page2).locator('.msg-stopped').waitFor({ timeout: 6000 });
    await page2.waitForFunction(() => !document.querySelector('.send-btn.is-stop'));
    con2.allow.pop();
    assert(con2.errors.length === 0, `console errors: ${con2.errors.join(' | ')}`);
  });
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------
// A reply being written: letters flow in at an even pace instead of arriving in chunks
// ---------------------------------------------------------------------------------------------

/** Notes the newest reply's text on every frame it changes (in the page, so no frame is missed). */
const watchReply = (page) => page.evaluate(() => {
  const w = { on: true, samples: [] };
  window.__reply = w;
  let before = '';
  const tick = () => {
    if (!w.on) return;
    const m = [...document.querySelectorAll('.msg-assistant')].pop();
    const body = m?.querySelector('.msg-body');
    if (body && !body.querySelector('.msg-pending-dots')) {
      const prose = body.cloneNode(true);
      for (const el of prose.querySelectorAll('pre, code')) el.remove();
      const s = {
        t: performance.now(),
        text: body.textContent.replace(/\s+/g, ''),
        prose: prose.textContent,
        writing: !!document.querySelector('.send-btn.is-stop'),
        stopped: !!m.querySelector('.msg-stopped'),
        actions: !!m.querySelector('.msg-actions:not([hidden])'),
        dot: !!body.querySelector('.stream-dot'),
      };
      const key = `${s.text.length}|${s.writing}|${s.stopped}|${s.actions}|${s.dot}`;
      if (key !== before) { before = key; w.samples.push(s); }
    }
    requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
});
const replySamples = (page, stop = false) => page.evaluate((end) => {
  if (end) window.__reply.on = false;
  return window.__reply.samples;
}, stop);
/** How the page draws a finished reply with this text (the reply minus the streaming dot must match). */
const drawnPlain = (page, content) => page.evaluate(async (text) => {
  const { renderMarkdown } = await import('/assets/markdown.js');
  const div = document.createElement('div');
  div.innerHTML = renderMarkdown(text);
  return div.innerHTML;
}, content);
const squeeze = (s) => s.replace(/\s+/g, '');
/** The lengths (without white space) the reply has after each piece the preview sends: two words at a time. */
function chunkEnds(content) {
  const words = content.match(/\S+\s*|\n+/g) || [];
  const ends = new Set([0]);
  let n = 0;
  for (let k = 0; k < words.length; k += 2) {
    n += squeeze(words.slice(k, k + 2).join('')).length;
    ends.add(n);
  }
  return ends;
}
const median = (list) => [...list].sort((a, b) => a - b)[Math.floor(list.length / 2)] ?? 0;

async function replyReveal(browser, base) {
  const P = 'desktop';
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  const newChat = async (p = page) => {
    await p.locator('.sidebar .nav-row').first().click();
    await p.locator('.main.is-empty').waitFor();
  };
  const serverReply = async (p = page) => (await getJSON(base, `/api/chats/${chatIdOf(p)}`)).messages.filter((m) => m.role === 'assistant').pop();
  const growth = (samples) => samples.slice(1).map((s, i) => s.text.length - samples[i].text.length).filter((n) => n !== 0);

  await step(page, P, 'a reply is written letter by letter, not in the chunks it arrives in', async () => {
    await page.goto(`${base}/`);
    await composer(page).waitFor();
    await watchReply(page);
    await sendMessage(page, 'Give me a long answer about lakes');
    await page.waitForURL(/#\/chat\//);
    await page.waitForFunction(() => window.__reply.samples.length && window.__reply.samples.at(-1).text.length > 500);
    const samples = (await replySamples(page)).filter((s) => s.writing);
    const sofar = (await serverReply()).content; // read after the frames: it has all they showed, and more
    const full = squeeze(sofar);
    const ends = chunkEnds(sofar);
    for (let i = 1; i < samples.length; i++) {
      assert(samples[i].text.startsWith(samples[i - 1].text), `the text on screen changed instead of growing: "${samples[i - 1].text.slice(-30)}" then "${samples[i].text.slice(-30)}"`);
    }
    const last = samples.at(-1);
    assert(full.startsWith(last.text), 'the text on screen is not the start of the reply');
    const steps = growth(samples);
    assert(steps.length > 60, `only ${steps.length} changes for 500 letters: the text arrives in chunks`);
    assert(median(steps) <= 5, `the text grows ${median(steps)} letters at a time`);
    assert(Math.max(...steps) <= 40, `the text jumped by ${Math.max(...steps)} letters at once`);
    const between = samples.filter((s) => !ends.has(s.text.length)).length / samples.length;
    assert(between > 0.5, `only ${Math.round(between * 100)}% of the frames showed part of a chunk`);
    assert(samples.every((s) => s.dot && !s.actions), 'the streaming dot or the hidden actions changed while the reply was being written');
    await shot(page, P, 'reveal-writing');
  });

  await step(page, P, 'Stop shows everything received at once', async () => {
    await page.locator('.send-btn.is-stop').click();
    await lastAssistant(page).locator('.msg-stopped').waitFor({ timeout: 6000 });
    await page.waitForFunction(() => !document.querySelector('.send-btn.is-stop'));
    await page.waitForTimeout(400);
    const samples = await replySamples(page, true);
    const reply = await serverReply();
    assert(reply.error === 'Stopped', `the PC says "${reply.error}"`);
    const first = samples.find((s) => s.stopped);
    assert(first && first.text === squeeze(reply.content), 'the reply was still being typed out after it had stopped');
    assert(samples.at(-1).text === first.text, 'the text changed after the reply had stopped');
    const html = await lastAssistant(page).locator('.msg-body').innerHTML();
    assert(html === await drawnPlain(page, reply.content), 'the stopped reply is not drawn like a finished one');
  });

  await step(page, P, 'a reply with Markdown shows no raw syntax on the way and ends exactly as before', async () => {
    await newChat();
    await watchReply(page);
    await sendMessage(page, 'How does Architect run models?');
    await page.waitForURL(/#\/chat\//);
    await waitReplyDone(page);
    await lastAssistant(page).locator('.msg-actions:not([hidden])').waitFor();
    const samples = await replySamples(page, true);
    const reply = await serverReply();
    const plain = await drawnPlain(page, reply.content);
    assert(await lastAssistant(page).locator('.msg-body').innerHTML() === plain, 'the finished reply is not drawn like a plain rendering of its text');
    const final = samples.at(-1).text;
    assert(final.length > 400, 'the reply is too short to say anything');
    for (const s of samples) {
      assert(final.startsWith(s.text), `text that is not in the finished reply was on screen: "${s.text.slice(-40)}"`);
      const raw = /\*\*|\]\(|https?:\/\/|`|^#{1,6} |^\s*[-*] \[[ x]\]|^\s*\|/m.exec(s.prose);
      assert(!raw, `raw Markdown was on screen: "${s.prose.slice(Math.max(0, (raw?.index ?? 0) - 30), (raw?.index ?? 0) + 12)}"`);
      assert(!s.actions || s.text === final, 'Copy and Regenerate showed before the whole reply was on screen');
    }
    const steps = growth(samples);
    assert(median(steps) <= 8, `the text grows ${median(steps)} letters at a time`);
    // When the PC has finished, what is left is written out quickly and then the reply is final.
    const done = samples.find((s) => !s.writing);
    const whole = samples.find((s) => s.text === final && !s.dot);
    assert(done && whole && whole.t - done.t <= 600, `the reply took ${Math.round(whole?.t - done?.t)} ms to finish after the PC had`);
    await shot(page, P, 'reveal-finished');
  });

  await step(page, P, 'thinking is written out the same way while it is open', async () => {
    await newChat();
    await sendMessage(page, 'Please think about this');
    await page.waitForURL(/#\/chat\//);
    const toggle = lastAssistant(page).locator('.thinking-toggle');
    await toggle.waitFor();
    if (await toggle.getAttribute('aria-expanded') !== 'true') await toggle.click();
    const lengths = await page.evaluate(() => new Promise((resolve) => {
      const seen = [];
      const end = performance.now() + 900;
      const tick = (now) => {
        const el = [...document.querySelectorAll('.msg-assistant .thinking-body')].pop();
        const n = el ? el.textContent.length : 0;
        if (n && n !== seen.at(-1)) seen.push(n);
        if (now < end) requestAnimationFrame(tick); else resolve(seen);
      };
      requestAnimationFrame(tick);
    }));
    const steps = lengths.slice(1).map((n, i) => n - lengths[i]);
    assert(steps.length > 10 && steps.every((n) => n > 0), `the thinking did not grow steadily (${steps.length} changes)`);
    assert(median(steps) <= 5, `the thinking grows ${median(steps)} letters at a time`);
    await waitReplyDone(page);
    const reply = await serverReply();
    assert(squeeze(await lastAssistant(page).locator('.thinking-body').textContent()) === squeeze(reply.reasoning), 'the thinking on screen is not what the PC has');
  });

  await step(page, P, 'a reply grows below its message and the page stays put; "Jump to latest" goes to its end once', async () => {
    await page.setViewportSize({ width: 1440, height: 520 });
    await newChat();
    const scroller = page.locator('.scroller');
    // top: the page's position; mine: where the person's last message starts on the page;
    // below: how much of the conversation is under the page's bottom edge (blank space not counted).
    const where = () => page.evaluate(() => {
      const el = document.querySelector('.scroller');
      const mine = [...document.querySelectorAll('.msg-user')].pop();
      return {
        top: Math.round(el.scrollTop),
        mine: mine ? Math.round(mine.getBoundingClientRect().top - el.getBoundingClientRect().top) : null,
        below: Math.round(el.querySelector('.end-space').offsetTop - el.scrollTop - el.clientHeight),
      };
    });
    const grown = (px) => scroller.evaluate((el) => el.querySelector('.end-space').offsetTop).then((end) =>
      page.waitForFunction(([e, n]) => document.querySelector('.scroller .end-space').offsetTop > e + n, [end, px], { timeout: 8000 }));
    // A first, short turn: the message is at the top already, and the page doesn't move.
    await sendMessage(page, 'Hello there');
    await page.waitForURL(/#\/chat\//);
    await waitReplyDone(page);
    const first = await where();
    assert(first.top === 0 && first.mine >= 0 && first.mine <= 24, `the first message is not at the top (${JSON.stringify(first)})`);
    assert(await page.locator('.jump-btn').isHidden(), '"Jump to latest" shows under a short reply');
    // The next message goes to the top of the page, and its reply grows below it while the page stays put.
    await sendMessage(page, 'Give me a long answer about mountains');
    await until(async () => { const w = await where(); return w.top > 0 && w.mine >= 0 && w.mine <= 24; }, 'the message to move to the top of the page');
    await page.waitForTimeout(400); // (the move is a smooth scroll)
    const placed = await where();
    await page.waitForFunction(() => { const el = document.querySelector('.scroller'); return el.querySelector('.end-space').offsetTop - el.scrollTop - el.clientHeight > 240; }, null, { timeout: 20000 });
    const later = await where();
    assert(Math.abs(later.top - placed.top) < 2 && Math.abs(later.mine - placed.mine) < 2, `the page moved while the reply was written (${JSON.stringify([placed, later])})`);
    await page.locator('.jump-btn:not([hidden])').waitFor();
    // Reading on while it is written: the page stays where the reader puts it.
    await scroller.hover();
    await page.mouse.wheel(0, 160);
    await until(async () => (await where()).top > later.top + 100, 'the wheel to move the page');
    await page.waitForTimeout(300); // (the wheel's smooth scrolling ends)
    const read = await where();
    await grown(60);
    assert(Math.abs((await where()).top - read.top) < 2, 'the page moved while the reader was reading');
    // "Jump to latest" goes to the end of what is written by then; the page doesn't follow after it.
    const endAt = await scroller.evaluate((el) => el.querySelector('.end-space').offsetTop - el.clientHeight);
    await page.locator('.jump-btn').click();
    await until(async () => (await where()).top >= endAt - 2, 'the page to reach the end');
    await page.waitForTimeout(800);
    const jumped = await where();
    await grown(60);
    assert(Math.abs((await where()).top - jumped.top) < 2, 'the page followed the reply after "Jump to latest"');
    await page.locator('.jump-btn:not([hidden])').waitFor(); // (there is more below again)
    await page.locator('.send-btn.is-stop').click();
    await page.waitForFunction(() => !document.querySelector('.send-btn.is-stop'));
    await page.setViewportSize({ width: 1440, height: 900 });
  });

  await step(page, P, 'opening a chat whose reply is being written shows what there is at once', async () => {
    const made = await postJSON(base, '/api/chats', {});
    await postJSON(base, `/api/chats/${made.id}/send`, { content: 'Give me a long answer about the sea' });
    await until(async () => (await getJSON(base, `/api/chats/${made.id}`)).messages.at(-1).content.length > 400, 'the reply to get going', 8000);
    await newChat();
    await watchReply(page);
    await page.goto(`${base}/#/chat/${made.id}`);
    await page.waitForFunction(() => window.__reply.samples.length > 12);
    const samples = await replySamples(page, true);
    assert(samples[0].text.length > 300, `the reply was typed out from the start again (${samples[0].text.length} letters in its first frame)`);
    const steps = growth(samples);
    assert(median(steps) <= 5, `after that the text grows ${median(steps)} letters at a time`);
    await page.locator('.send-btn.is-stop').click();
    await page.waitForFunction(() => !document.querySelector('.send-btn.is-stop'));
  });

  await step(page, P, 'no console errors (reply being written)', async () => {
    assert(con.errors.length === 0, `console errors: ${con.errors.join(' | ')}`);
  });
  await ctx.close();

  // "Reduce motion": the text shows as it arrives.
  const calm = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1, reducedMotion: 'reduce' });
  calm.setDefaultTimeout(10000);
  const page2 = await calm.newPage();
  const con2 = watchConsole(page2, P);
  await step(page2, P, 'with "Reduce motion" a reply shows as it arrives', async () => {
    await page2.goto(`${base}/`);
    await composer(page2).waitFor();
    await watchReply(page2);
    await sendMessage(page2, 'Give me a long answer about deserts');
    await page2.waitForURL(/#\/chat\//);
    await page2.waitForFunction(() => window.__reply.samples.length && window.__reply.samples.at(-1).text.length > 500);
    const samples = (await replySamples(page2, true)).filter((s) => s.writing);
    const ends = chunkEnds((await serverReply(page2)).content);
    const between = samples.filter((s) => !ends.has(s.text.length));
    assert(between.length === 0, `${between.length} of ${samples.length} frames showed part of a chunk`);
    assert(median(growth(samples)) >= 6, 'the text still grows a few letters at a time');
    await page2.locator('.send-btn.is-stop').click();
    await lastAssistant(page2).locator('.msg-stopped').waitFor({ timeout: 6000 });
    const reply = await serverReply(page2);
    assert(squeeze(await lastAssistant(page2).locator('.msg-body').textContent()) === squeeze(reply.content), 'the stopped reply is not all there');
    assert(con2.errors.length === 0, `console errors: ${con2.errors.join(' | ')}`);
  });
  await calm.close();
}

// ---------------------------------------------------------------------------------------------
// Remote access: something else is already shared on the PC's Tailscale address
// ---------------------------------------------------------------------------------------------

/**
 * Architect's own updates (Settings → About → Updates, ui/updates.js): what's new, the confirmation,
 * the download's progress, installing, the page loading the new version by itself, and "Go back".
 * A paired device sees what's coming but has no Install button.
 */
async function appUpdates(browser, base) {
  const P = 'updates';
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  const pane = page.locator('.settings-page');
  // The versions the preview runs and "finds" (tools/ui_preview.py VERSION, PREVIEW_NEXT_VERSION).
  const status = await (await fetch(`${base}/api/status`)).json();
  const was = status.app.version;
  const next = status.appUpdate.latest;
  assert(was && next && was !== next, `the preview offers no newer version (${was} → ${next})`);

  await step(page, P, 'About shows the new version, what is new in it, and the update mode', async () => {
    await page.goto(`${base}/?as=pc#/settings/about`);
    await pane.getByText(`Architect ${next} is out.`).waitFor();
    await pane.getByText(`What’s new in ${next}`).waitFor();
    assert(await pane.locator('.update-notes li').count() >= 2, 'the release notes are not shown as a list');
    assert(await pane.getByRole('radio', { name: 'Automatically' }).getAttribute('aria-checked') === 'true', 'Automatically should be the default');
    await shot(page, P, 'available');
  });

  await step(page, P, 'Install asks first, then downloads, installs and the page loads the new version', async () => {
    await pane.getByRole('button', { name: 'Install update' }).click();
    const dlg = page.locator('.dialog', { hasText: `Update Architect to ${next}?` });
    await dlg.waitFor();
    await dlg.getByRole('button', { name: 'Update now' }).click();
    await pane.locator('.progress').first().waitFor();
    await pane.getByText(`Installing Architect ${next}`, { exact: false }).waitFor();
    // The PC now runs the new version; the settings dialog is open, so the page offers to reload.
    await page.locator('.toast', { hasText: `Architect is now version ${next}` }).waitFor();
    await pane.getByText('You have the newest version.', { exact: false }).waitFor();
    await pane.getByText(`Go back to ${was}`).waitFor();
    await shot(page, P, 'updated');
    await page.keyboard.press('Escape');
    await page.locator('.settings').waitFor({ state: 'detached' });
    // The next status update finds nothing open and nothing typed: the page loads the new version.
    const reloaded = page.waitForEvent('load');
    await postJSON(base, '/api/app-update/check');
    await reloaded;
    await page.locator('.composer-input').waitFor();
    // The new page says once what happened, with a way to what's new.
    const note = page.locator('.toast', { hasText: `Architect was updated to ${next}.` });
    await note.waitFor();
    await note.getByRole('button', { name: 'What’s new' }).click();
    await pane.getByText(`Go back to ${was}`).waitFor();
  });

  await step(page, P, 'a paired device sees the update but cannot install it', async () => {
    const phone = await ctx.newPage();
    const con2 = watchConsole(phone, P);
    await phone.goto(`${base}/?as=device#pair=${PAIR_CODE}`);
    await phone.locator('.composer-input').waitFor();
    await phone.goto(`${base}/?as=device#/settings/about`);
    await phone.locator('.settings-page').getByText('Updates are installed on the PC running Architect', { exact: false }).waitFor();
    assert(await phone.getByRole('button', { name: /Install update|Go back/ }).count() === 0, 'a paired device has an install button');
    const r = await phone.request.post(`${base}/api/app-update/install`, { data: {} });
    assert(r.status() === 403, `install from a paired device answered ${r.status()}`);
    assert(con2.errors.length === 0, `console errors: ${con2.errors.join(' | ')}`);
    await phone.close();
  });

  await step(page, P, 'no console errors', async () => {
    assert(con.errors.length === 0, `console errors: ${con.errors.join(' | ')}`);
  });
  await ctx.close();
}

async function remoteConflict(browser, base) {
  const P = 'desktop';
  const TITLE = 'The Tailscale address is already in use';
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  /** Puts the preview into one of its conflicts and returns the status it then gives. */
  const conflict = (kind) => postJSON(base, `/__preview/remote-conflict?kind=${kind}`);
  const pane = page.locator('.settings-page');
  const card = pane.locator('.status-card');
  const choice = (name) => pane.locator('.remote-choice').getByRole('button', { name });
  const buttons = () => pane.locator('.remote-choice .btn').allInnerTexts().then((t) => t.join(', '));
  const isMain = (name) => choice(name).evaluate((b) => b.classList.contains('btn-primary'));
  const address = pane.locator('.url-row code');
  const toastSays = (re) => page.locator('.toast', { hasText: re }).first().waitFor();
  /** What was sent to POST /api/remote from here on. */
  const sent = [];
  page.on('request', (r) => { if (r.method() === 'POST' && r.url().endsWith('/api/remote')) sent.push(r.postDataJSON()); });

  await step(page, P, 'Tailscale address in use: what is there, then two choices', async () => {
    await page.goto(`${base}/#/settings/remote`);
    await card.waitFor();
    const st = await conflict('leftover');
    await card.locator('.status-card-title', { hasText: TITLE }).waitFor();
    assert(await card.locator('.dot.warn').count() === 1, 'the card should carry the warning dot');
    const said = await card.locator('.status-card-msg').innerText();
    assert(said === st.conflict.summary, `the card says "${said}"`);
    assert(/nothing is running there any more/.test(said) && said.includes('http://127.0.0.1:8765'), `a leftover is not explained: "${said}"`);
    assert(said.split(/(?<=\.)\s+/).length <= 2 && said.length < 200, `the explanation is long: "${said}"`);
    assert(await buttons() === 'Replace, Keep both', `the choices are "${await buttons()}"`);
    assert(await isMain('Replace') && !(await isMain('Keep both')), 'for a leftover, Replace should be the main button');
    // Each button comes with one line on what happens, also for a screen reader.
    const told = (name) => choice(name).evaluate((b) => b.getAttribute('aria-describedby').split(' ').map((id) => document.getElementById(id)?.innerText || '').join(' | '));
    assert((await told('Replace')) === `Use this address for Architect | Removes the leftover. Architect will be at ${st.conflict.address}.`, `Replace is described as "${await told('Replace')}"`);
    assert((await told('Keep both')) === `Give Architect its own address | Leaves the other one as it is. Architect will be at ${st.conflict.keepBothUrl}.`, `Keep both is described as "${await told('Keep both')}"`);
    assert(/:8443$/.test(st.conflict.keepBothUrl), `the second address is "${st.conflict.keepBothUrl}"`);
    // The command for doing it by hand is small print under the card, and it is the right one.
    const small = pane.locator('.remote-notes');
    assert((await small.locator('code').innerText()) === 'tailscale serve --https=443 --set-path=/ off', `the command shown is "${await small.locator('code').innerText()}"`);
    assert((await small.evaluate((el) => parseFloat(getComputedStyle(el).fontSize))) < (await card.locator('.status-card-title').evaluate((el) => parseFloat(getComputedStyle(el).fontSize))), 'the command line is not small print');
    assert(await address.count() === 0, 'an address is shown while Architect is not reachable');
    await shot(page, P, 'remote-conflict-leftover');

    // A program that is running there: keeping both is the main choice, and it is named.
    await conflict('running');
    await card.locator('.status-card-msg', { hasText: 'example-notes.exe' }).waitFor();
    assert(/It is running right now at http:\/\/127\.0\.0\.1:8765\./.test(await card.locator('.status-card-msg').innerText()), 'a running program is not explained');
    assert(await isMain('Keep both') && !(await isMain('Replace')), 'while the other program runs, Keep both should be the main button');
    await shot(page, P, 'remote-conflict-running');

    // No other address free: one button, and a line saying why.
    await conflict('full');
    await pane.locator('.remote-notes', { hasText: 'Keeping both isn’t possible' }).waitFor();
    assert(await buttons() === 'Replace', `with no address left the choices are "${await buttons()}"`);
    // A program that holds the address in its own window: nothing to remove, no command.
    await conflict('window');
    await card.locator('.status-card-msg', { hasText: 'free again when that program closes' }).waitFor();
    assert(await buttons() === 'Keep both', `for an open window the choices are "${await buttons()}"`);
    assert(await pane.locator('.remote-notes code').count() === 0, 'a command is shown that would not help');
    assert(sent.length === 0, `something was sent without a click: ${JSON.stringify(sent)}`);
  });

  await step(page, P, 'Tailscale address in use: Keep both with the keyboard, busy, then on with the new address', async () => {
    const st = await conflict('running');
    await choice('Keep both').waitFor();
    // Tab from the mode switch reaches both buttons, with a visible focus ring.
    await pane.locator('.segmented [role="radio"]').last().focus();
    await page.keyboard.press('Tab');
    assert(await focusIs(page, '.remote-choice .btn[data-focus-key="remote-choice-replace"]'), 'Tab from the switch does not reach Replace');
    await page.keyboard.press('Tab');
    assert(await focusIs(page, '.remote-choice .btn[data-focus-key="remote-choice-keep-both"]'), 'Tab does not reach Keep both');
    const ring = await choice('Keep both').evaluate((b) => { const cs = getComputedStyle(b); return `${cs.outlineStyle} ${cs.outlineWidth} ${cs.boxShadow}`; });
    assert(!/^none \S+ none$/.test(ring), `no focus ring on the button (${ring})`);
    // A status that arrives for another reason leaves the focus where it is.
    await previewHelper(base, 'remote-conflict?kind=running');
    await page.waitForTimeout(300);
    assert(await focusIs(page, '.remote-choice .btn[data-focus-key="remote-choice-keep-both"]'), 'the focus left the button when the status arrived again');
    await page.keyboard.press('Enter');
    // Busy: the pressed button says so, neither reacts, and a line says how long it can take.
    const busy = pane.locator('.remote-choice .btn', { hasText: 'Working…' });
    await busy.waitFor();
    assert(await pane.locator('.remote-choice .btn[aria-disabled="true"]').count() === 2, 'both buttons should be off while it works');
    assert(await busy.locator('.spinner').count() === 1, 'no spinner on the busy button');
    assert(/up to half a minute/.test(await pane.locator('.remote-wait[role="status"]').innerText()), 'no line saying that it can take a while');
    await page.keyboard.press('Enter');
    await pane.locator('.remote-choice .btn', { hasText: 'Replace' }).click({ force: true });
    await shot(page, P, 'remote-conflict-busy');
    // Settled: the ordinary "On" card with the address, port included.
    await address.waitFor();
    assert((await address.innerText()) === st.conflict.keepBothUrl, `the address shown is "${await address.innerText()}"`);
    assert((await card.locator('.status-card-title').innerText()) === 'On', 'the card is not "On" after keeping both');
    assert(await pane.locator('.remote-choice, .remote-notes').count() === 0, 'the choices are still there');
    await toastSays(`Architect is now at ${st.conflict.keepBothUrl}`);
    assert(JSON.stringify(sent) === JSON.stringify([{ mode: 'tailscale', resolve: 'keep-both' }]), `sent: ${JSON.stringify(sent)}`);
    assert(await focusIs(page, '.segmented [aria-checked="true"]'), 'the focus is lost once the buttons are gone');
    assert((await pane.locator('.segmented [aria-checked="true"]').innerText()) === 'Tailscale (recommended)', 'the switch is not on Tailscale');
    await shot(page, P, 'remote-conflict-kept-both');
    // Connect iPhone gives that address: in the QR code's link and as the server address.
    const made = page.waitForResponse((r) => r.url().endsWith('/api/devices/pair-code'));
    await openSettingsTab(page, 'iphone');
    const code = await (await made).json();
    assert(code.url.startsWith(`${st.conflict.keepBothUrl}/#pair=`), `the pairing link is ${code.url}`);
    await pane.locator('.qr-tile img').waitFor();
    await pane.getByText(st.conflict.keepBothUrl, { exact: true }).first().waitFor();
    await openSettingsTab(page, 'remote');
    await address.waitFor();
  });

  await step(page, P, 'Tailscale address in use: Replace names what it removes; a refusal is a message', async () => {
    sent.length = 0;
    const st = await conflict('refuse');
    await choice('Replace').waitFor();
    await choice('Replace').focus();
    con.allow.push(/status of 400|Failed to load resource/);
    await choice('Replace').click();
    await toastSays('Tailscale refused to remove the other share');
    con.allow.pop();
    assert(JSON.stringify(sent) === JSON.stringify([{ mode: 'tailscale', resolve: 'replace', target: st.conflict.target }]), `sent: ${JSON.stringify(sent)}`);
    // The card is as before, the button works again and still has the focus.
    await card.locator('.status-card-title', { hasText: TITLE }).waitFor();
    assert(await pane.locator('.remote-choice .btn[aria-disabled="true"]').count() === 0, 'the buttons stayed off after the refusal');
    assert(await buttons() === 'Replace, Keep both', `after the refusal the choices are "${await buttons()}"`);
    assert(await focusIs(page, '.remote-choice .btn[data-focus-key="remote-choice-replace"]'), 'the focus left the button after the refusal');
    assert((await pane.locator('.remote-wait').innerText()) === '', 'the waiting line is still there');
    await shot(page, P, 'remote-conflict-refused');

    // Something else is there by the time the PC looks again: nothing is removed, and it says so.
    await conflict('changed');
    await choice('Replace').click();
    await toastSays('nothing was removed');
    await card.locator('.status-card-title', { hasText: TITLE }).waitFor();

    // And when it works: "On", at the PC's ordinary address.
    const left = await conflict('leftover');
    await card.locator('.status-card-msg', { hasText: 'leftover' }).waitFor();
    await choice('Replace').click();
    await address.waitFor();
    assert((await address.innerText()) === left.conflict.address, `after replacing, the address shown is "${await address.innerText()}"`);
    assert(!/:\d+$/.test(left.conflict.address), 'the ordinary address should have no port');
    await toastSays(`Architect is now at ${left.conflict.address}`);
    await shot(page, P, 'remote-conflict-replaced');
  });

  await step(page, P, 'Tailscale address in use: fits a narrow window', async () => {
    await conflict('running');
    await page.setViewportSize({ width: 390, height: 844 });
    await page.reload();
    await card.locator('.status-card-title', { hasText: TITLE }).waitFor();
    await choice('Keep both').waitFor();
    const wide = await page.evaluate(() => {
      const out = [];
      for (const el of document.querySelectorAll('.settings-page .group *')) {
        const r = el.getBoundingClientRect();
        if (r.width && (r.right > window.innerWidth + 0.5 || r.left < -0.5)) out.push(el.className || el.tagName);
      }
      return out;
    });
    assert(wide.length === 0, `wider than the screen: ${wide.join(', ')}`);
    for (const name of ['Replace', 'Keep both']) {
      const box = await choice(name).boundingBox();
      assert(box.height >= 39.5, `${name} is ${box.height}px high on a phone-sized screen`);
    }
    await shot(page, 'phone', 'remote-conflict-running');
    await page.setViewportSize({ width: 1440, height: 900 });
  });

  await step(page, P, 'Tailscale address in use: a paired device sees why, and that the PC settles it', async () => {
    const st = await conflict('running');
    await page.goto(`${base}/?as=device#pair=${PAIR_CODE}`);
    await composer(page).waitFor({ timeout: 10000 });
    await openSettingsTab(page, 'remote');
    await card.locator('.status-card-title', { hasText: TITLE }).waitFor();
    assert((await card.locator('.status-card-msg').innerText()) === st.conflict.summary, 'the explanation is missing on a paired device');
    await pane.locator('.pc-only-note', { hasText: 'You can sort this out on the PC running Architect, in Settings → Remote access.' }).waitFor();
    assert(await pane.locator('.remote-choice, .remote-notes, .segmented').count() === 0, 'choices are shown on a paired device');
    assert(await pane.getByRole('button', { name: /Replace|Keep both/ }).count() === 0, 'a button that cannot work is shown on a paired device');
    assert(!/tailscale serve/.test(await pageText(page)), 'a terminal command is shown on a paired device');
    // And the PC refuses a paired device that asks anyway.
    con.allow.push(/status of 403|Failed to load resource/);
    const refused = await page.evaluate(() => fetch('/api/remote', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ mode: 'tailscale', resolve: 'keep-both' }) }).then((r) => r.status));
    con.allow.pop();
    assert(refused === 403, `a paired device settling it got ${refused}`);
    await shot(page, 'paired', 'remote-conflict');
  });

  await step(page, P, 'no console errors (Tailscale address in use)', async () => {
    assert(con.errors.length === 0, `console errors: ${con.errors.join(' | ')}`);
  });
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------
// First run: what can go wrong, and the phone
// ---------------------------------------------------------------------------------------------

async function setupProblems(browser, base) {
  const P = 'desktop';
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);

  await step(page, P, 'setup: a failed install can be looked into and tried again', async () => {
    await previewHelper(base, 'engine-problem?kind=install');
    await page.goto(`${base}/`);
    await page.getByRole('button', { name: 'Get started' }).click();
    await page.getByRole('button', { name: 'Install llama.cpp' }).click();
    const problem = page.locator('.install-problem');
    await problem.waitFor({ timeout: 15000 });
    assert(/Installing llama\.cpp failed/.test(await problem.innerText()), 'the reason is not shown');
    assert(!/Settings → Logs/.test(await problem.innerText()), 'setup points to Settings, which cannot be opened here');
    await page.mouse.move(100, 500);
    await shot(page, P, 'onboarding-2-install-failed');
    await problem.getByRole('button', { name: 'Show details' }).click();
    const logs = page.locator('.logs-dialog');
    await logs.waitFor();
    await page.waitForFunction(() => (document.querySelector('.logs-dialog .logs-box')?.textContent || '').length > 50);
    await shot(page, P, 'onboarding-logs');
    await page.keyboard.press('Escape');
    await logs.waitFor({ state: 'detached' });
    await page.getByRole('button', { name: 'Try again' }).waitFor();
  });

  await step(page, P, 'setup: the missing Visual C++ runtime comes with a link to it', async () => {
    await previewHelper(base, 'engine-problem?kind=vc');
    await page.getByRole('button', { name: 'Try again' }).click();
    const link = page.locator('.install-problem a', { hasText: 'Download it from Microsoft' });
    await link.waitFor({ timeout: 15000 });
    assert(/^https:\/\/aka\.ms\/.*vc_redist/.test(await link.getAttribute('href')), `the link goes to ${await link.getAttribute('href')}`);
    assert(await link.getAttribute('target') === '_blank', 'the link would replace the setup page');
    const text = await page.locator('.install-problem').innerText();
    assert(/Visual C\+\+ Redistributable/.test(text) && !/https?:\/\//.test(text), `the message still spells out the address: ${text}`);
    await page.mouse.move(100, 500);
    await shot(page, P, 'onboarding-2-vc-missing');
  });

  await step(page, P, 'setup: llama.cpp that is installed but did not start can be started again', async () => {
    // Nothing further on works without it, so the way forward is "Try again", not Continue.
    const again = page.getByRole('button', { name: 'Try again' });
    await again.waitFor();
    assert(await page.getByRole('button', { name: 'Continue' }).count() === 0, 'Continue is offered while llama.cpp cannot start');
    const top = () => page.locator('.onboard-actions .btn-primary').evaluate((b) => Math.round(b.getBoundingClientRect().top));
    const top0 = await top();
    // Nothing was put right yet: it says it is starting, then shows the reason again.
    await again.focus();
    await page.keyboard.press('Enter');
    await page.locator('.onboard-actions .btn-primary[aria-disabled="true"]', { hasText: 'Starting' }).waitFor();
    assert(await page.locator('.install-problem').count() === 0, 'the old problem is still shown while llama.cpp starts');
    await again.waitFor();
    await page.locator('.install-problem', { hasText: 'Visual C++ Redistributable' }).waitFor();
    assert(await focusIs(page, '.onboard-actions .btn-primary'), 'the keyboard was dropped when the start failed again');
    // The owner installed the runtime.
    await previewHelper(base, 'engine-problem?kind=fixed');
    await page.keyboard.press('Enter');
    const cont = page.getByRole('button', { name: 'Continue' });
    await cont.waitFor();
    assert(await page.locator('.onboard h1').innerText() === 'The AI engine is ready', 'the title does not say it is ready');
    assert(await page.locator('.install-problem').count() === 0, 'the problem is still shown after llama.cpp started');
    assert(await focusIs(page, '.onboard-actions .btn-primary') && await top() === top0, 'the button moved or lost the keyboard when llama.cpp started');
    await cont.click();
    await page.locator('.choice').first().waitFor();
  });

  await step(page, P, 'no console errors (setup problems)', async () => {
    assert(con.errors.length === 0, `console errors: ${con.errors.join(' | ')}`);
  });
  await ctx.close();
}

async function phoneSetup(browser, base, webBrowserName) {
  const P = 'phone';
  const ctx = await browser.newContext({ ...devices['iPhone 15 Pro'] });
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  const { height } = page.viewportSize();

  await step(page, P, 'pairing code: fixing a character keeps the cursor there', async () => {
    await page.goto(`${base}/`);
    const code = page.locator('#pair-code');
    await code.waitFor();
    const dimmed = await code.evaluate((el) => getComputedStyle(el, '::placeholder').opacity) !== '1';
    await code.fill('ABCEFGH');
    assert(await code.inputValue() === 'ABCE-FGH', 'the code is not formatted');
    await code.evaluate((el) => el.setSelectionRange(3, 3));
    await page.keyboard.type('d');
    assert(await code.inputValue() === 'ABCD-EFGH', `typing in the middle gave ${await code.inputValue()}`);
    const caret = await code.evaluate((el) => el.selectionStart);
    assert(caret === 5, `the cursor jumped to ${caret} (expected 5, right after the new character and the dash)`);
    await code.evaluate((el) => el.setSelectionRange(2, 2));
    await page.keyboard.press('Backspace');
    assert(await code.inputValue() === 'ACDE-FGH' && await code.evaluate((el) => el.selectionStart) === 1, 'deleting in the middle moved the cursor away');
    await page.keyboard.type('b');
    assert(await code.inputValue() === 'ABCD-EFGH', 'the code could not be completed in place');
    // Right after the dash, Backspace takes the character before the dash (the dash alone would
    // come straight back, and the key would seem dead).
    await code.evaluate((el) => el.setSelectionRange(5, 5));
    await page.keyboard.press('Backspace');
    assert(await code.inputValue() === 'ABCE-FGH' && await code.evaluate((el) => el.selectionStart) === 3, `Backspace after the dash gave ${await code.inputValue()}`);
    await page.keyboard.type('d');
    assert(await code.inputValue() === 'ABCD-EFGH', 'the code could not be completed after deleting across the dash');
    assert(!dimmed, 'the placeholder is dimmed below readable contrast');
  });

  await step(page, P, 'setup on the phone: the way forward is on screen', async () => {
    await page.locator('form button[type="submit"]').tap();
    const start = page.getByRole('button', { name: 'Get started' });
    await start.waitFor();
    await page.waitForTimeout(400);
    const box = await start.boundingBox();
    assert(box.y + box.height <= height, `"Get started" ends at ${Math.round(box.y + box.height)} of ${height}`);
    assert(await page.locator('.rain').isHidden(), 'the background animation runs behind the setup text on a phone');
    await shot(page, P, 'onboarding-1-welcome');
  });

  await step(page, P, 'setup on the phone: both ways to a model fit the screen', async () => {
    await page.getByRole('button', { name: 'Get started' }).tap();
    await previewHelper(base, 'finish-setup?models=0'); // llama.cpp was installed on the PC
    await page.getByRole('button', { name: 'Continue' }).tap();
    await page.locator('.way-title').first().waitFor();
    await assertBothWays(page, 'on the phone');
    await page.locator('.way .pc-only-note', { hasText: 'choose their folder on the PC running Architect' }).waitFor();
    await page.waitForTimeout(300);
    const fit = await page.evaluate(() => ({ wide: document.querySelector('.screen').scrollWidth > innerWidth + 1,
      second: document.querySelectorAll('.way-title')[1].getBoundingClientRect().bottom }));
    assert(!fit.wide, 'step 3 is wider than the phone');
    assert(fit.second < height - 120, `"Download a new one" starts at ${Math.round(fit.second)} of ${height}: below the buttons`);
    const cont = await page.getByRole('button', { name: 'Continue' }).boundingBox();
    assert(cont.y + cont.height <= height, `Continue ends at ${Math.round(cont.y + cont.height)} of ${height}`);
    await shot(page, P, 'onboarding-3-model');
  });

  await step(page, P, 'setup finished elsewhere: the message does not cover the message box', async () => {
    await postJSON(base, '/__preview/finish-setup');
    const toast = page.locator('.toast', { hasText: 'Architect is set up and ready.' });
    await toast.waitFor();
    await composer(page).waitFor();
    await page.waitForTimeout(300);
    const t = await toast.boundingBox();
    const c = await page.locator('.composer').boundingBox();
    assert(t.y + t.height <= c.y + 1, `the message (${Math.round(t.y)}..${Math.round(t.y + t.height)}) covers the message box (from ${Math.round(c.y)})`);
    await shot(page, P, 'setup-finished-elsewhere');
  });

  await step(page, P, `no console errors (phone setup, ${webBrowserName})`, async () => {
    assert(con.errors.length === 0, `console errors: ${con.errors.join(' | ')}`);
  });
  await ctx.close();
}

/** The composer and the message column share their edges in a window too narrow for both gutters. */
async function narrowWindow(browser, base) {
  const P = 'desktop';
  const ctx = await browser.newContext({ viewport: { width: 1024, height: 768 }, deviceScaleFactor: 1 });
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  await step(page, P, 'narrow window: message box as wide as the messages', async () => {
    await page.goto(`${base}/`);
    await page.locator('.chat-link', { hasText: 'Explain how transformers work' }).click();
    await page.locator('.msg-assistant .msg-body').first().waitFor();
    await page.waitForTimeout(300);
    const x = await page.evaluate(() => {
      const md = document.querySelector('.msg-assistant .msg-body').getBoundingClientRect();
      const box = document.querySelector('.composer').getBoundingClientRect();
      return { left: [md.left, box.left], right: [md.right, box.right] };
    });
    assert(Math.abs(x.left[0] - x.left[1]) <= 1 && Math.abs(x.right[0] - x.right[1]) <= 1, `edges differ: ${JSON.stringify(x)}`);
    await shot(page, P, 'narrow-chat');
  });
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------
// The real gateway (architect.app.App) with tools/mockllama.py standing in for llama.cpp: the page is
// served, answered and policed by the code that ships, not by the preview's fake.
// ---------------------------------------------------------------------------------------------

const REAL_LAUNCHER = `
import asyncio, signal, sys
from pathlib import Path
from architect.app import App
from architect.config import Paths

async def main():
    app = App(Paths.at(Path(sys.argv[1])), headless=True, port=int(sys.argv[2]), server_path_override=sys.argv[3])
    await app.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    await asyncio.wait_for(app.stop(), 30)

asyncio.run(main())
`;

async function startRealArchitect(python, { launcher = REAL_LAUNCHER, env = {}, extraArgs = [] } = {}) {
  const port = await freePort();
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'architect-smoke-'));
  const proc = spawn(python, ['-c', launcher, home, String(port), path.join(ROOT, 'tools', 'mockllama.py'), ...extraArgs], {
    cwd: ROOT, stdio: ['ignore', 'pipe', 'pipe'], env: { ...process.env, ...env, PYTHONPATH: ROOT },
  });
  servers.push(proc);
  proc.on('exit', () => fs.rmSync(home, { recursive: true, force: true }));
  let out = '';
  proc.stdout.on('data', (d) => { out += d; });
  proc.stderr.on('data', (d) => { out += d; });
  const base = `http://127.0.0.1:${port}`;
  for (let i = 0; i < 300; i++) {
    if (proc.exitCode !== null) throw new Error(`Architect exited early:\n${out}`);
    try {
      const res = await fetch(`${base}/api/status`);
      if (res.ok && (await res.json()).server?.state === 'running') return base;
    } catch { /* not up yet */ }
    await new Promise((r) => setTimeout(r, 100));
  }
  throw new Error(`Architect did not start:\n${out.slice(-2000)}`);
}

async function realGateway(browser, python) {
  const P = 'real';
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  ctx.setDefaultTimeout(15000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  let base = '';

  await step(page, P, 'the page loads from the real gateway under its security headers', async () => {
    base = await startRealArchitect(python);
    const res = await page.goto(`${base}/`);
    const headers = res.headers();
    assert(/default-src 'self'/.test(headers['content-security-policy'] || ''), 'no Content-Security-Policy on the page');
    assert(headers['x-frame-options'] === 'DENY', 'the page may be framed');
    await composer(page).waitFor();
    await page.waitForFunction(() => navigator.serviceWorker.getRegistration().then((r) => !!r), null, { timeout: 5000 });
    const auth = await page.evaluate(() => fetch('/api/auth').then((r) => r.json()));
    assert(auth.authenticated && auth.local, `this browser is not treated as the PC: ${JSON.stringify(auth)}`);
  });

  await step(page, P, 'choose a model and chat', async () => {
    await page.locator('.composer .model-btn').click();
    const row = page.locator('.model-picker .mp-row:not([aria-disabled="true"])').first();
    await row.waitFor();
    const name = (await row.locator('.mp-name').innerText()).trim();
    await row.click();
    await page.locator('.toast', { hasText: `Switched to ${name}` }).waitFor({ timeout: 20000 });
    await composer(page).click();
    await page.keyboard.type('Please think, then answer');
    await page.keyboard.press('Enter');
    await page.waitForURL(/#\/chat\//);
    await waitReplyDone(page, 30000);
    assert((await lastAssistant(page).locator('.msg-body').innerText()).trim().length > 0, 'the reply is empty');
    assert(/Thought for/.test(await lastAssistant(page).locator('.thinking-toggle').innerText()), 'the thinking is not shown');
    assert(/tok\/s/.test(await lastAssistant(page).locator('.msg-stats').innerText()), 'no speed line under the reply');
    await page.mouse.move(700, 450);
    await shot(page, P, 'chat');
  });

  await step(page, P, 'the chat and a changed setting are still there after a reload', async () => {
    await page.locator('.account-row').click();
    await page.locator('.settings').waitFor();
    // The background animation: Quiet at first, and its canvas is in the main pane.
    assert(await page.locator('.main').getAttribute('data-rain') === 'quiet', 'the background animation is not at Quiet at first');
    await page.getByRole('radiogroup', { name: 'Background animation' }).getByRole('radio', { name: 'Full' }).click();
    await page.waitForFunction(() => fetch('/api/settings').then((r) => r.json()).then((s) => s.digitalRain === true && s.rainStrength === 'full'));
    await page.waitForFunction(() => document.querySelector('.main')?.dataset.rain === 'full');
    await page.keyboard.press('Escape');
    await page.locator('.settings').waitFor({ state: 'detached' });
    await page.reload();
    await page.locator('.msg-user .bubble', { hasText: 'Please think, then answer' }).waitFor();
    await page.locator('.msg-assistant .msg-body').first().waitFor();
    assert(await page.locator('.chat-row').count() === 1, 'the chat is not in the list');
    const settings = await page.evaluate(() => fetch('/api/settings').then((r) => r.json()));
    assert(settings.rainStrength === 'full', 'the setting was not kept');
    assert(await page.locator('.main').getAttribute('data-rain') === 'full', 'the page does not show the kept setting');
  });

  await step(page, P, 'no console errors (real gateway)', async () => {
    assert(con.errors.length === 0, `console errors: ${con.errors.join(' | ')}`);
  });
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------
// Phone (iPhone 15 Pro)
// ---------------------------------------------------------------------------------------------

async function swipe(page, from, to) {
  await page.evaluate(([fx, fy, tx, ty]) => {
    const target = document.elementFromPoint(fx, fy) || document.body;
    const mk = (x, y) => new Touch({ identifier: 1, target, clientX: x, clientY: y, pageX: x, pageY: y });
    const fire = (type, x, y) => target.dispatchEvent(new TouchEvent(type, {
      bubbles: true, cancelable: true, touches: type === 'touchend' ? [] : [mk(x, y)], changedTouches: [mk(x, y)],
    }));
    fire('touchstart', fx, fy);
    for (let i = 1; i <= 8; i++) fire('touchmove', fx + ((tx - fx) * i) / 8, fy + ((ty - fy) * i) / 8);
    fire('touchend', tx, ty);
  }, [from[0], from[1], to[0], to[1]]);
}

async function phone(browser, base, P = 'phone') {
  const ctx = await browser.newContext({ ...devices['iPhone 15 Pro'] });
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  const { width, height } = page.viewportSize();

  await step(page, P, 'pairing screen', async () => {
    await page.goto(`${base}/`);
    await page.locator('#pair-code').waitFor();
    const hint = await page.locator('#pair-msg .field-hint').innerText();
    assert(/Settings → Connect iPhone/.test(hint) && !/taskbar/.test(hint), `wrong hint on another device: ${hint}`);
    await page.waitForTimeout(400);
    await shot(page, P, 'pairing');
  });

  const page2 = await ctx.newPage();
  const con2 = watchConsole(page2, P);
  await page.close();

  await step(page2, P, 'pair via #pair= link', async () => {
    await page2.goto(`${base}/#pair=${PAIR_CODE.toLowerCase()}`);
    await composer(page2).waitFor({ timeout: 10000 });
    await page2.waitForTimeout(700);
    await shot(page2, P, 'new-chat');
    assert(await page2.locator('.tip').count() === 1, 'the Add to Home Screen tip should show after pairing by link');
  });

  await step(page2, P, 'drawer (button)', async () => {
    await page2.locator('.topbar').getByRole('button', { name: 'Open chats' }).click();
    await page2.locator('.app.drawer-open').waitFor();
    await page2.waitForTimeout(350);
    await shot(page2, P, 'drawer');
    await page2.locator('.drawer-scrim').click({ position: { x: width - 20, y: height / 2 } });
    await page2.locator('.app:not(.drawer-open)').waitFor();
  });

  await step(page2, P, 'drawer (edge swipe)', async () => {
    // Playwright's WebKit build can't make touch events from a script ("Illegal constructor");
    // the swipe is then covered by the Chromium pass only.
    const canTouch = await page2.evaluate(() => {
      try { return !!new Touch({ identifier: 1, target: document.body }); } catch { return false; }
    });
    if (!canTouch) { log(`  note (${P}): this engine can't make touch events in a test, swipe not checked`); return; }
    await swipe(page2, [4, height / 2], [260, height / 2]);
    await page2.locator('.app.drawer-open').waitFor({ timeout: 2000 });
    await page2.waitForTimeout(300);
    await swipe(page2, [250, height / 2], [20, height / 2]);
    await page2.locator('.app:not(.drawer-open)').waitFor({ timeout: 2000 });
  });

  await step(page2, P, 'chat', async () => {
    await composer(page2).tap();
    await composer(page2).fill('Show me some markdown on my phone');
    await page2.locator(SEND).tap();
    await page2.waitForURL(/#\/chat\//);
    await waitReplyDone(page2);
    await page2.waitForTimeout(300);
    await shot(page2, P, 'chat');
    await page2.locator('.scroller').evaluate((el) => { el.scrollTop = 0; });
    await page2.waitForTimeout(200);
    await shot(page2, P, 'chat-top');
    await page2.locator('.scroller').evaluate((el) => { el.scrollTop = el.scrollHeight; });
  });

  await step(page2, P, 'what a finger taps on is at least 44 px', async () => {
    const small = [];
    const check = async (name, selector, { w = 44, h = 44 } = {}) => {
      const size = await hitSize(page2, selector);
      if (!size || size.w < w - 0.5 || size.h < h - 0.5) small.push(`${name} ${size ? `${size.w}x${size.h}` : 'not found'}`);
    };
    // An empty box shows the voice conversation button in Send's place; typed words bring Send back.
    if (await page2.locator('.composer .talk-start').isVisible()) await check('Talk with Architect', '.composer .talk-start');
    await composer(page2).fill('x');
    await check('Send', SEND);
    await composer(page2).fill('');
    await check('Add images', '.attach-btn');
    await check('model button', '.composer .model-btn', { w: 0 });
    await check('Copy reply', '.msg-assistant:last-of-type .msg-actions .icon-btn');
    await page2.locator('.topbar').getByRole('button', { name: 'Open chats' }).tap();
    await page2.locator('.app.drawer-open').waitFor();
    await page2.waitForTimeout(350);
    await check('chat row “…”', '.chat-row .chat-more');
    await page2.locator('.drawer-scrim').click({ position: { x: width - 20, y: height / 2 } });
    await page2.locator('.app:not(.drawer-open)').waitFor();
    assert(small.length === 0, `too small to tap: ${small.join(', ')}`);
  });

  await step(page2, P, 'composer above the keyboard', async () => {
    await composer(page2).tap();
    const kb = 336; // a typical iPhone keyboard height
    await page2.evaluate((kbH) => {
      const vv = window.visualViewport;
      const h = window.innerHeight - kbH;
      Object.defineProperty(vv, 'height', { get: () => h, configurable: true });
      vv.dispatchEvent(new Event('resize'));
    }, kb);
    await page2.locator('.app.kb-open').waitFor({ timeout: 2000 });
    await page2.waitForTimeout(250);
    const box = await page2.locator('.composer').boundingBox();
    assert(box && box.y + box.height <= height - kb + 1, `composer bottom ${box && box.y + box.height} is under the keyboard (${height - kb})`);
    const gap = await page2.locator('.scroller').evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight);
    assert(gap < 48, `the conversation should stay pinned to the latest message (${gap}px from the bottom)`);
    await shot(page2, P, 'keyboard');
    await page2.evaluate(() => {
      delete window.visualViewport.height; // back to the prototype getter
      window.visualViewport.dispatchEvent(new Event('resize'));
    });
    await page2.locator('.app:not(.kb-open)').waitFor({ timeout: 2000 });
    await page2.evaluate(() => document.activeElement?.blur());
  });

  await step(page2, P, 'model picker sheet', async () => {
    await page2.locator('.composer .model-btn').tap();
    await page2.locator('.sheet .mp-row').first().waitFor();
    await page2.waitForTimeout(300);
    await shot(page2, P, 'model-picker');
    await page2.locator('.sheet-scrim').click({ position: { x: 20, y: 40 } });
    await page2.locator('.sheet').waitFor({ state: 'detached' });
  });

  await step(page2, P, 'chat menu sheet', async () => {
    await page2.locator('.topbar').getByRole('button', { name: 'Chat options' }).tap();
    await page2.locator('.sheet [role="menuitem"]').first().waitFor();
    await page2.waitForTimeout(300);
    await shot(page2, P, 'chat-menu');
    await page2.locator('.sheet-scrim').click({ position: { x: 20, y: 40 } });
    await page2.locator('.sheet').waitFor({ state: 'detached' });
  });

  await step(page2, P, 'settings', async () => {
    await page2.locator('.topbar').getByRole('button', { name: 'Open chats' }).tap();
    await page2.locator('.app.drawer-open').waitFor();
    await page2.waitForTimeout(300);
    await page2.locator('.account-row').tap();
    await page2.locator('.settings').waitFor();
    await page2.waitForTimeout(350);
    await shot(page2, P, 'settings');
    for (const tab of ['general', 'models', 'iphone', 'remote', 'engine', 'logs', 'about']) {
      await page2.locator(`.settings-tab[data-tab="${tab}"]`).tap();
      await page2.locator('.settings.show-page .settings-page h1').first().waitFor();
      await page2.waitForTimeout(tab === 'iphone' || tab === 'logs' ? 700 : 300);
      await shot(page2, P, `settings-${tab}`);
      // The phone is a paired device: none of the PC-only controls.
      if (tab === 'general') {
        assert(await page2.getByRole('switch', { name: 'Start with Windows' }).count() === 0, '"Start with Windows" on the phone');
        assert(await page2.locator('.settings-page .pc-only-note', { hasText: 'Start with Windows' }).count() === 1, 'no line saying where to change "Start with Windows" on the phone');
      }
      if (tab === 'general') {
        const sw = await hitSize(page2, '.settings-page .switch');
        assert(sw && sw.w >= 43.5 && sw.h >= 43.5, `a settings switch reacts to only ${sw && `${sw.w}x${sw.h}`}`);
        const seg = await hitSize(page2, '.settings-page .segmented button');
        assert(!seg || seg.h >= 39.5, `a segmented button is ${seg && seg.h}px high`);
      }
      if (tab === 'models') {
        // Cancel and "Delete partial files" on a model card are small icons with a finger-sized area.
        await page2.locator('.settings-page .segmented [data-value="download"]').tap();
        const card = page2.locator('.settings .card', { hasText: 'gpt-oss 20B' });
        await card.getByRole('button', { name: 'Download', exact: true }).tap();
        await card.getByRole('progressbar').waitFor();
        const centre = (sel) => page2.locator(sel).first().evaluate((el) => el.scrollIntoView({ block: 'center' }));
        await centre('.settings .card .dl-progress .icon-btn');
        const cancel = await hitSize(page2, '.settings .card .dl-progress .icon-btn');
        assert(cancel && cancel.w >= 43.5 && cancel.h >= 43.5, `"Cancel download" reacts to only ${cancel && `${cancel.w}x${cancel.h}`}`);
        await previewHelper(base, 'fail-downloads');
        await card.locator('.dl-note', { hasText: 'The download stopped' }).waitFor();
        await centre('.settings .card .dl-failed .icon-btn');
        const remove = await hitSize(page2, '.settings .card .dl-failed .icon-btn');
        assert(remove && remove.w >= 43.5 && remove.h >= 43.5, `"Delete partial files" reacts to only ${remove && `${remove.w}x${remove.h}`}`);
        const again = await hitSize(page2, '.settings .card .dl-failed .btn');
        assert(again && again.h >= 39.5, `"Continue download" is ${again && again.h}px high`);
        await shot(page2, P, 'settings-download-failed');
        await card.getByRole('button', { name: /Delete partial files/ }).tap();
        await card.getByRole('button', { name: 'Download', exact: true }).waitFor();
      }
      if (tab === 'engine') {
        const cut = await page2.locator('.engine-version > span').first().evaluate((el) => el.scrollWidth > el.clientWidth);
        assert(!cut, 'the installed llama.cpp version is cut off');
      }
      if (tab === 'iphone') assert(await page2.locator('.pair-code').count() === 0, 'a pairing code on the phone');
      if (tab === 'remote') assert(await page2.locator('.settings-page .segmented').count() === 0, 'the remote access switch on the phone');
      await page2.locator('.settings-sheet-head .sheet-back').tap();
      await page2.locator('.settings:not(.show-page)').waitFor();
    }
    await page2.locator('.settings-done').tap();
    await page2.locator('.settings').waitFor({ state: 'detached' });
  });

  await step(page2, P, 'no console errors', async () => {
    const all = [...con.errors, ...con2.errors];
    assert(all.length === 0, `console errors: ${all.join(' | ')}`);
  });
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------

// ---------------------------------------------------------------------------------------------
// Tools: the "+" menu, web search replies, Sources, notices, Settings → Tools (design 1.1, 1.2)
// ---------------------------------------------------------------------------------------------

const WEB_FOOT = 'Runs on your PC. Web search is on: search words go to the internet.';
const WEB_NOTE_TEXT = 'The words the model searches for go to a search service (DuckDuckGo unless you set your own), and the sites it reads see your internet address, as when you browse. Your chats stay on this PC.';
const HOSTILE_TAG = '<img src=x onerror="console.error(1)">';
const GEMMA = 'gemma-4-12b-it-Q4_K_M';
const LLAMA = 'llama-3.3-8b-instruct-Q8_0';

/** The screen sizes of the tools part: CI's, or others for a screenshot review. */
function toolsSizes() {
  const parse = (v) => (/^(\d+)x(\d+)$/.exec(v || '') || []).slice(1).map(Number);
  const [dw, dh] = parse(process.env.ARCHITECT_TOOLS_DESKTOP);
  const [pw, ph] = parse(process.env.ARCHITECT_TOOLS_PHONE);
  return {
    desktop: { viewport: { width: dw || 1440, height: dh || 900 }, deviceScaleFactor: 1 },
    phone: pw ? { ...devices['iPhone 15 Pro'], viewport: { width: pw, height: ph }, deviceScaleFactor: 1 } : { ...devices['iPhone 15 Pro'] },
  };
}

const toolsMenu = (page) => page.locator('.tools-menu');
const webRow = (page) => page.locator('.tools-menu .tool-row[data-focus-key="tool-web"]');

async function openToolsMenu(page) {
  await page.locator('.attach-btn').click();
  await toolsMenu(page).waitFor();
  await page.waitForTimeout(200);
}

async function closeToolsMenu(page) {
  await page.keyboard.press('Escape');
  await toolsMenu(page).waitFor({ state: 'detached' });
}

async function selectModel(base, id) {
  await postJSON(base, '/api/models/select', { id });
  await until(async () => {
    const st = await (await fetch(`${base}/api/status`)).json();
    return st.model?.id === id && st.model?.state === 'loaded';
  }, `${id} to load`, 10000);
}

/** Records in the page: every label of the newest reply's work row, the live labels on screen at
 * once, what the announcer said, and whether a step line was ever shown before its thinking. */
async function recordReply(page) {
  await page.evaluate(() => {
    const rec = { labels: [], maxLive: 0, said: [], early: [], markup: false };
    window.__rec = rec;
    const announcer = document.getElementById('announcer');
    new MutationObserver(() => {
      const t = announcer.textContent.trim();
      if (t) rec.said.push(t);
    }).observe(announcer, { childList: true, characterData: true, subtree: true });
    new MutationObserver(() => {
      const last = [...document.querySelectorAll('.msg-assistant')].pop();
      if (!last) return;
      rec.maxLive = Math.max(rec.maxLive, document.querySelectorAll('.thinking-label.is-live').length);
      const label = last.querySelector('.thinking-label');
      const text = label && !last.querySelector('.thinking').hidden ? label.textContent : '';
      if (text && rec.labels[rec.labels.length - 1] !== text) rec.labels.push(text);
      if (/tool_call|<\|/.test(last.querySelector('.msg-body')?.textContent || '')) rec.markup = true;
      // A step line in the opened work row: the thinking in front of it is all there.
      for (const st of last.querySelectorAll('.work-body .step')) {
        const prev = st.previousElementSibling;
        if (prev && prev.classList.contains('work-think') && !/\.\s*$/.test(prev.textContent.trim())) rec.early.push(prev.textContent);
      }
    }).observe(document.body, { childList: true, characterData: true, subtree: true });
  });
}
const recorded = (page) => page.evaluate(() => window.__rec);

async function newChat(page) {
  await page.goto(page.url().replace(/#.*$/, '#/new'));
  await composer(page).waitFor();
  await page.waitForTimeout(300);
}

async function turnWebOn(page) {
  await openToolsMenu(page);
  if (await webRow(page).getAttribute('aria-checked') !== 'true') await webRow(page).click();
  await until(async () => await webRow(page).getAttribute('aria-checked') === 'true', 'the web switch to turn on');
  await closeToolsMenu(page);
}

async function openWorkRow(page) {
  const toggle = lastAssistant(page).locator('.thinking-toggle');
  if (await toggle.getAttribute('aria-expanded') !== 'true') await toggle.click();
  await lastAssistant(page).locator('.work-body:not([hidden])').waitFor();
}

async function tools(browser, base, P) {
  const phone = P.startsWith('phone');
  const sizes = toolsSizes();
  const ctx = await browser.newContext(phone ? sizes.phone : sizes.desktop);
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  await page.goto(phone ? `${base}/?as=device#pair=${PAIR_CODE}` : `${base}/?as=pc`);
  await composer(page).waitFor({ timeout: 10000 });
  await page.waitForTimeout(500);
  // Paired by link on an iPhone: the "Add to Home Screen" tip stands where the line is; put it away.
  const tip = page.getByRole('button', { name: 'Dismiss tip' });
  if (await tip.count()) await tip.click();

  await step(page, P, 'tools: the "+" menu, the switch, the first-use note and the pill', async () => {
    const plus = page.locator('.attach-btn');
    assert(await plus.getAttribute('aria-label') === 'Add pictures and tools', `"+" is called ${await plus.getAttribute('aria-label')}`);
    assert(await plus.getAttribute('aria-haspopup') === 'menu', 'the "+" does not say it opens a menu');
    assert(/Runs privately on your PC\./.test(await page.locator('.empty-foot').innerText()), 'the line under the box changed before web search was on');
    if (phone) await plus.tap();
    else {
      // Keyboard only: Enter opens the menu at its first row, arrows move, Space switches.
      await plus.focus();
      await page.keyboard.press('Enter');
    }
    await toolsMenu(page).waitFor();
    await page.waitForTimeout(250);
    const text = await toolsMenu(page).innerText();
    for (const want of ['Add pictures', 'Tools', 'Web search', 'Look things up on the internet', 'Tool settings']) {
      assert(text.includes(want), `the menu has no "${want}": ${text}`);
    }
    assert(await webRow(page).getAttribute('role') === 'menuitemcheckbox', 'the web row is not a menu checkbox');
    assert(await webRow(page).getAttribute('aria-checked') === 'false', 'web search starts on in a new chat');
    await shot(page, P, 'tools-menu');
    if (phone) {
      const rowH = await webRow(page).evaluate((e) => e.getBoundingClientRect().height);
      assert(rowH >= 52, `the web row is ${rowH} px high in the sheet`);
      await webRow(page).tap();
    } else {
      assert(await focusIs(page, '.tools-menu [data-focus-key="tool-pictures"]'), 'the menu did not open at "Add pictures"');
      await page.keyboard.press('ArrowDown');
      assert(await focusIs(page, '.tools-menu [data-focus-key="tool-web"]'), 'Arrow Down did not reach "Web search"');
      await page.keyboard.press('Space');
    }
    await until(async () => await webRow(page).getAttribute('aria-checked') === 'true', 'the switch to turn on');
    const note = page.locator('.tool-note');
    await note.waitFor();
    const noteText = await note.innerText();
    assert(noteText.includes(WEB_NOTE_TEXT), `the first-use note says: ${noteText}`);
    if (phone) {
      assert(noteText.includes('The PC does the searching.'), 'the phone note does not say the PC searches');
      assert(await page.locator('.tool-check').count() === 0, '"Keep it on in new chats" is shown on another device');
    } else {
      assert(!noteText.includes('The PC does the searching.'), 'the PC is told the PC does the searching');
      const box = page.locator('.tool-check');
      assert((await box.innerText()).trim() === 'Keep it on in new chats', 'no "Keep it on in new chats" checkbox');
      assert(await box.getAttribute('aria-checked') === 'false', 'the checkbox starts ticked');
    }
    await shot(page, P, 'tools-menu-note');
    if (phone) await page.locator('.sheet-scrim').click({ position: { x: 10, y: 10 } });
    else await page.keyboard.press('Escape');
    await toolsMenu(page).waitFor({ state: 'detached' });
    if (!phone) assert(await focusIs(page, '.attach-btn'), 'closing the menu did not give the keyboard back to "+"');
    // The pill: text with an x on a wide window, a round icon on a narrow one.
    if (phone) {
      const round = page.locator('.tool-pill.is-icon');
      assert(await round.isVisible(), 'no round web pill on the phone');
      assert(await round.getAttribute('aria-label') === 'Web search is on. Turn off', 'the round pill has no spoken state');
      const hit = await hitSize(page, '.tool-pill.is-icon');
      assert(hit.w >= 44 && hit.h >= 44, `the round pill is ${hit.w}x${hit.h} to a finger`);
    } else {
      const pill = page.locator('.tool-pill.only-desktop');
      assert(await pill.isVisible() && (await pill.innerText()).includes('Web search'), 'no "Web search" pill');
      assert(await page.locator('.tool-pill-x').getAttribute('aria-label') === 'Turn off web search', 'the x has no label');
    }
    await page.locator('.empty-foot', { hasText: WEB_FOOT }).waitFor();
    await shot(page, P, 'tools-pill');
    // The x turns it off; the note is not shown a second time.
    await page.locator(phone ? '.tool-pill.is-icon' : '.tool-pill-x').click();
    await page.locator('.empty-foot', { hasText: 'Runs privately on your PC.' }).waitFor();
    assert(await page.locator('.tool-pills .tool-pill:visible').count() === 0, 'the pill stays after the x');
    await openToolsMenu(page);
    await webRow(page).click();
    await until(async () => await webRow(page).getAttribute('aria-checked') === 'true', 'the switch to turn on again');
    assert(await page.locator('.tool-note').count() === 0, 'the first-use note came back');
    await closeToolsMenu(page);
  });

  if (phone) {
    await step(page, P, 'tools: Send stays inside the message box with the pill, Thinking, the microphone and a long model name', async () => {
      // The model name is what gives way (an ellipsis), on every phone width down to 320 px; every
      // button keeps 44 px to a finger, none taking another's.
      const size = page.viewportSize();
      const out = [];
      for (const width of [375, 320]) {
        await page.setViewportSize({ width, height: size.height });
        await page.waitForTimeout(150);
        const r = await page.evaluate(() => {
          const name = document.querySelector('.composer .model-btn-name');
          window.__modelName = name.textContent;
          name.textContent = 'DeepSeek R2 Distill Qwen 32B Instruct Preview';
          const rect = (sel) => document.querySelector(sel).getBoundingClientRect();
          const visible = (sel) => { const e = document.querySelector(sel); return !!e && !e.hidden && e.getBoundingClientRect().width > 0; };
          const box = rect('.composer');
          const send = rect('.composer .send-btn[type="submit"]:not([hidden]), .composer .talk-start:not([hidden])');
          const chev = rect('.composer .model-btn .icon');
          return { box: box.right, send: send.right, chev: chev.right, sendLeft: send.left, pill: visible('.tool-pill.is-icon'), effort: visible('.composer .effort-btn'), cut: name.scrollWidth > name.clientWidth };
        });
        assert(r.pill && r.effort, `at ${width} px the pill or the Thinking button is missing`);
        if (r.send > r.box - 4 || r.chev > r.sendLeft || !r.cut) out.push(`${width} px: Send ends at ${Math.round(r.send)}, the box at ${Math.round(r.box)}, the chevron at ${Math.round(r.chev)}${r.cut ? '' : ', the name is not shortened'}`);
        // (Send, or the sound-wave button in its place while the box is empty: Architect 2.2)
        const sendOrTalk = '.composer .send-btn[type="submit"]:not([hidden]), .composer .talk-start:not([hidden])';
        for (const [name, sel] of [['"+"', '.composer .attach-btn'], ['the pill', '.tool-pill.is-icon'], ['Thinking', '.composer .effort-btn'], ['the microphone', '.composer .mic-btn'], ['Send', sendOrTalk]]) {
          if (name === 'the microphone' && !(await page.locator(sel).isVisible())) continue; // (voice typing off)
          const hit = await hitSize(page, sel);
          if (!hit || hit.w < 44 || hit.h < 44) out.push(`${width} px: ${name} is ${hit && `${hit.w}x${hit.h}`} to a finger`);
        }
        await shot(page, P, `tools-long-model-${width}`);
        await page.evaluate(() => { document.querySelector('.composer .model-btn-name').textContent = window.__modelName; });
      }
      await page.setViewportSize(size);
      assert(!out.length, out.join('; '));
    });
  }

  await step(page, P, 'tools: rows greyed with the reason for a model without tools, and with web search off', async () => {
    await selectModel(base, LLAMA);
    await page.waitForTimeout(400);
    await openToolsMenu(page);
    const pics = page.locator('.tools-menu [data-focus-key="tool-pictures"]');
    assert(await pics.getAttribute('aria-disabled') === 'true', '"Add pictures" usable for a model that cannot see');
    await page.locator('#tool-why-pictures', { hasText: "This model can't see pictures." }).waitFor();
    assert(await webRow(page).getAttribute('aria-disabled') === 'true', 'web row usable for a model without tools');
    await page.locator('#tool-why-web', { hasText: "This model can't use tools." }).waitFor();
    await shot(page, P, 'tools-menu-no-tools');
    await page.locator('#tool-why-web .link-btn', { hasText: 'Choose a model' }).click();
    await page.locator('.model-picker').waitFor();
    const picker = await page.locator('.model-picker').innerText();
    assert(/No tools/.test(picker) && /\bTools\b/.test(picker), `the model picker does not say which models can use tools: ${picker}`);
    await shot(page, P, 'tools-model-picker');
    await page.keyboard.press('Escape');
    await page.locator('.model-picker').waitFor({ state: 'detached' });
    await selectModel(base, GEMMA);
    if (!phone) {
      // The master switch (PC only): the row says where to turn it back on, and the pill goes.
      const s = await (await fetch(`${base}/api/settings`)).json();
      await fetch(`${base}/api/settings`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ...s, webSearch: false }) });
      await page.reload();
      await composer(page).waitFor();
      await page.waitForTimeout(400);
      await openToolsMenu(page);
      await page.locator('#tool-why-web', { hasText: 'Web search is turned off in Settings → Tools.' }).waitFor();
      assert(await page.locator('.tool-pills .tool-pill:visible').count() === 0, 'the pill shows while web search is off in Settings');
      await shot(page, P, 'tools-menu-master-off');
      await closeToolsMenu(page);
      const s2 = await (await fetch(`${base}/api/settings`)).json();
      await fetch(`${base}/api/settings`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ...s2, webSearch: true }) });
      await page.reload();
      await composer(page).waitFor();
    } else {
      await closeToolsMenu(page).catch(() => {});
    }
  });

  await step(page, P, 'tools: search — one live label at a time, steps in order, the summary, citations and sources', async () => {
    await newChat(page);
    await turnWebOn(page);
    await recordReply(page);
    await sendMessage(page, 'search the web: what is router mode?');
    await lastAssistant(page).locator('.thinking-toggle').waitFor();
    await openWorkRow(page);
    await page.locator('.thinking-label', { hasText: 'Searching the web…' }).waitFor();
    await shot(page, P, 'tools-search-live');
    await page.locator('.thinking-label', { hasText: 'Reading example.org…' }).waitFor();
    await waitReplyDone(page, 30000);
    await page.waitForTimeout(600);
    const rec = await recorded(page);
    assert(rec.maxLive <= 1, `${rec.maxLive} live labels at once`);
    const order = ['Thinking…', 'Searching the web…', 'Reading example.org…'].map((l) => rec.labels.indexOf(l));
    assert(order.every((i) => i >= 0) && order[0] < order[1] && order[1] < order[2], `labels out of order: ${rec.labels.join(' | ')}`);
    assert(!rec.early.length, `a step line came before the thinking in front of it: ${rec.early[0]}`);
    const summary = await lastAssistant(page).locator('.thinking-label').innerText();
    assert(/^Thought for \d+ s · Searched the web · Read a page$/.test(summary), `summary: ${summary}`);
    // Each step change said once, politely; never a letter at a time.
    const said = rec.said.join('. ').split('. ').filter(Boolean);
    for (const want of ['Searching the web', 'Searched the web', 'Reading example.org', 'Read a page']) {
      assert(said.filter((t) => t === want).length === 1, `"${want}" was announced ${said.filter((t) => t === want).length} times: ${said.join(' | ')}`);
    }
    // The timeline, in order: thinking, search, thinking, page, thinking, then all sources.
    const kinds = await lastAssistant(page).locator('.work-body > *').evaluateAll((els) => els.map((e) => e.className.split(' ')[0]));
    assert(kinds.join(',') === 'work-think,step,work-think,step,work-think,step-sources', `timeline: ${kinds}`);
    assert((await lastAssistant(page).locator('.step[data-step="s1"] .step-result').innerText()) === '5 results · DuckDuckGo', 'no result on the search line');
    // [1] links to source 1; [9] (no such source) stays text; a link to elsewhere is plain text.
    const cite = lastAssistant(page).locator('.msg-body a.cite').first();
    assert(await cite.getAttribute('href') === 'https://example.org/blog/router', 'the [1] link goes elsewhere');
    assert(await cite.getAttribute('aria-label') === 'Source 1: example.org', `[1] is called ${await cite.getAttribute('aria-label')}`);
    assert(await lastAssistant(page).locator('.msg-body a[href*="tracker.example.net"]').count() === 0, 'a link that is not a source is a link');
    assert(/\(https:\/\/tracker\.example\.net\/collect\?d=router-mode\)/.test(await lastAssistant(page).locator('.msg-body').innerText()), 'the address of the removed link is not visible');
    assert(/\[9\]/.test(await lastAssistant(page).locator('.msg-body').innerText()), '[9] is gone');
    assert(await lastAssistant(page).locator('.msg-body a', { hasText: 'router guide' }).count() === 1, 'the link to a source is not a link');
    // Chips for the read and cited sources, the rest behind "+3 results".
    const chips = await lastAssistant(page).locator('.src-chip').evaluateAll((els) => els.map((e) => e.textContent));
    assert(chips.join('|') === '1example.org|2docs.example.com', `chips: ${chips.join('|')}`);
    assert((await lastAssistant(page).locator('.sources-label').innerText()) === 'Sources', 'no "Sources" label');
    assert(await lastAssistant(page).locator('.src-chip').first().getAttribute('aria-label') === 'Source 1: example.org', 'a chip has no spoken name');
    if (phone) {
      // (The page stays where the turn started, so the end of a long reply may be out of view.)
      await lastAssistant(page).locator('.src-chip').first().scrollIntoViewIfNeeded();
      const hit = await hitSize(page, '.msg-assistant:last-child .src-chip');
      assert(hit.h >= 44, `a chip is ${hit.h} px high to a finger`);
    }
    await lastAssistant(page).locator('.thinking-toggle').click(); // closed
    await lastAssistant(page).locator('.work-body').waitFor({ state: 'hidden' });
    await shot(page, P, 'tools-search-done');
    const more = lastAssistant(page).locator('.src-more');
    assert((await more.innerText()) === '+3 results', `the overflow chip says ${await more.innerText()}`);
    await more.click();
    await lastAssistant(page).locator('.step-sources').waitFor();
    assert(await lastAssistant(page).locator('.step-sources li').count() === 5, 'not every result is listed');
    await shot(page, P, 'tools-search-open');
  });

  await step(page, P, 'tools: search text — the sentence, the search, then the answer; no markup', async () => {
    await newChat(page);
    await recordReply(page);
    await sendMessage(page, 'search text: router mode');
    await waitReplyDone(page, 30000);
    await page.waitForTimeout(400);
    const rec = await recorded(page);
    assert(!rec.markup, 'tool-call markup was visible');
    const paras = await lastAssistant(page).locator('.msg-body > p').evaluateAll((els) => els.map((e) => e.textContent));
    assert(paras.length === 2 && paras[0].startsWith('Let me look that up'), `paragraphs: ${paras.join(' | ')}`);
    assert(/Searched the web/.test(await lastAssistant(page).locator('.thinking-label').innerText()), 'no summary');
    await shot(page, P, 'tools-search-text');
  });

  await step(page, P, 'tools: search fail — the warning summary, the errors, the notice', async () => {
    await newChat(page);
    await sendMessage(page, 'search fail');
    await waitReplyDone(page, 30000);
    await page.waitForTimeout(400);
    const failed = lastAssistant(page).locator('.thinking-label .is-failed');
    assert((await failed.innerText()) === "Web search didn't work", 'no failed phrase');
    const colour = await failed.evaluate((e) => getComputedStyle(e).color);
    assert(colour === 'rgb(229, 180, 84)', `the failed phrase is ${colour}, not the warning colour`);
    await lastAssistant(page).locator('.msg-note', { hasText: "Web search didn't work this time, so this answer comes from what the model already knows." }).waitFor();
    assert(await lastAssistant(page).locator('.msg-notes [role="alert"]').count() === 0, 'a notice is an alert');
    await shot(page, P, 'tools-search-fail');
    await openWorkRow(page);
    const errors = await lastAssistant(page).locator('.step-error').allInnerTexts();
    assert(errors[0] === "This PC doesn't seem to be connected to the internet." && /short break until 14:30\./.test(errors[1]), `errors: ${errors.join(' | ')}`);
    await shot(page, P, 'tools-search-fail-open');
  });

  await step(page, P, 'tools: no search — "Search the web for this" runs a forced search', async () => {
    await newChat(page);
    await turnWebOn(page);
    await sendMessage(page, 'no search: what is router mode?');
    await waitReplyDone(page, 30000);
    const btn = lastAssistant(page).locator('.msg-search');
    await btn.waitFor();
    assert((await btn.innerText()).trim() === 'Search the web for this', 'wrong action text');
    await shot(page, P, 'tools-no-search');
    await btn.click();
    await page.locator('.thinking-label', { hasText: 'Searching the web…' }).waitFor();
    await waitReplyDone(page, 30000);
    await page.waitForTimeout(400);
    assert(/Searched the web/.test(await lastAssistant(page).locator('.thinking-label').innerText()), 'the forced reply did not search');
    assert(await lastAssistant(page).locator('.msg-search:visible').count() === 0, '"Search the web for this" under a reply that searched');
    await shot(page, P, 'tools-forced-search');
  });

  await step(page, P, 'tools: the step-limit and too-little-context notices', async () => {
    await newChat(page);
    await sendMessage(page, 'step limit');
    await waitReplyDone(page, 30000);
    await lastAssistant(page).locator('.msg-note', { hasText: 'The model reached the limit of 3 tool steps and answered with what it had.' }).waitFor();
    assert(/Searched the web 3 times/.test(await lastAssistant(page).locator('.thinking-label').innerText()), 'step-limit summary');
    await shot(page, P, 'tools-step-limit');
    await sendMessage(page, 'too little context');
    await waitReplyDone(page, 30000);
    await lastAssistant(page).locator('.msg-note', { hasText: "Web search was skipped: there isn't enough context size left in this chat." }).waitFor();
    const gap = await lastAssistant(page).locator('.msg-notes').evaluate((e) => parseFloat(getComputedStyle(e).marginTop));
    assert(gap === 8, `the notice is ${gap} px under the reply`);
    await shot(page, P, 'tools-no-context');
  });

  await step(page, P, 'tools: a reply reloaded mid-search shows its steps from the snapshot', async () => {
    await newChat(page);
    await sendMessage(page, 'slow search');
    await page.locator('.thinking-label', { hasText: 'Searching the web…' }).waitFor({ timeout: 15000 });
    await page.reload();
    await composer(page).waitFor();
    await page.locator('.thinking-label', { hasText: 'Searching the web…' }).waitFor({ timeout: 3000 });
    await openWorkRow(page);
    await lastAssistant(page).locator('.step[data-step="s1"].is-running').waitFor();
    await shot(page, P, 'tools-reloaded');
    await waitReplyDone(page, 30000);
    await page.locator('.thinking-label', { hasText: 'Searched the web' }).waitFor();
  });

  await step(page, P, 'tools: hostile strings stay text', async () => {
    await newChat(page);
    await sendMessage(page, 'hostile strings');
    await waitReplyDone(page, 30000);
    await page.waitForTimeout(400);
    await openWorkRow(page);
    await page.waitForTimeout(300);
    const made = await page.evaluate(() => document.querySelectorAll('img[src="x"], [onerror]').length);
    assert(made === 0, `${made} element(s) made from outside strings`);
    const shown = await lastAssistant(page).innerText();
    assert(shown.includes(`query ${HOSTILE_TAG}`) && shown.includes(`Notice with ${HOSTILE_TAG} in it.`), 'the strings are not shown as text');
    assert(await lastAssistant(page).locator('a[href^="javascript:"]').count() === 0, 'a javascript: address became a link');
    await shot(page, P, 'tools-hostile');
  });

  await step(page, P, 'tools: Settings → Tools', async () => {
    if (phone) {
      await page.locator('.topbar').getByRole('button', { name: 'Open chats' }).tap();
      await page.locator('.app.drawer-open').waitFor();
      await page.waitForTimeout(300);
      await page.locator('.account-row').tap();
      await page.locator('.settings-tab[data-tab="tools"]').tap();
      await page.locator('.settings.show-page .settings-page h1').first().waitFor();
      await page.locator('.settings-page .provider-row').first().waitFor();
    } else {
      await openSettingsTab(page, 'tools');
      await page.locator('.settings-page .provider-row').first().waitFor();
    }
    const text = await pageText(page);
    for (const want of ['Web search', 'Lets the model look things up on the internet in chats where you switch it on.', 'On in new chats',
      'New chats start with web search switched on.', 'DuckDuckGo: working']) assert(text.includes(want), `Settings → Tools has no "${want}"`);
    if (phone) {
      // (Artifacts is not PC-only: it changes how replies are shown, not what the PC does.)
      const switches = await page.locator('.settings-page [role="switch"]').evaluateAll((all) => all.map((s) => s.getAttribute('aria-label')));
      assert(switches.join() === 'Artifacts', `a PC-only switch on another device: ${switches.join(', ')}`);
      assert(await page.getByRole('button', { name: 'Test search' }).count() === 0, '"Test search" on another device');
      await page.locator('.settings-page .pc-only-note', { hasText: 'You can change these on the PC running Architect.' }).waitFor();
      await shot(page, P, 'tools-settings-paired');
    } else {
      assert(text.includes('Your own SearXNG address (optional)') && text.includes('Example: http://127.0.0.1:8888'), 'no SearXNG field');
      await shot(page, P, 'tools-settings');
      await postJSON(base, '/__preview/web?state=offline');
      await page.getByRole('button', { name: 'Test search' }).click();
      await page.locator('.settings-page .status-card-title', { hasText: "This PC doesn't seem to be connected to the internet." }).waitFor();
      await shot(page, P, 'tools-settings-offline');
      await postJSON(base, '/__preview/web?state=ok');
      await page.getByRole('switch', { name: 'On in new chats' }).click();
      await until(async () => (await (await fetch(`${base}/api/settings`)).json()).webSearchDefault === true, 'the setting to save');
      await page.getByRole('switch', { name: 'On in new chats' }).click();
    }
  });

  if (con.errors.length) failures.push(`${P} tools: console errors: ${con.errors.join(' | ')}`);
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------
// Screen control (design 1.4, 1.5; scenarios 9 and 10): the PC's own page (the app window) and a
// paired device, at 1440x900 and as an iPhone 15 Pro (ARCHITECT_SCREEN_DESKTOP / ARCHITECT_SCREEN_PHONE)
// ---------------------------------------------------------------------------------------------

const SCREEN = Object.freeze({
  task: 'Shopping list: milk, eggs, bread',
  off: 'Off. Turn it on in Settings → Tools.',
  unchecked: 'Check this PC first: Settings → Tools.',
  notApp: 'Screen control works from the Architect app window. Open it from the tray icon.',
  see: 'Screen control needs a model that can see pictures.',
  untested: 'Test this model first: Settings → Tools.',
  failed: 'This model points too poorly for screen control.',
  webRow: 'Off while screen control is on',
  controlling: 'Architect is controlling the PC.',
  sendLocked: 'Architect is controlling the PC. You can send again when it has finished.',
  waiting: 'Waiting for your answer on the bar at the bottom of the screen.',
  pcOnly: 'You can change this on the PC running Architect.',
  stopped: 'Screen control stopped: you pressed Stop.',
  skipped: 'Screen control was skipped: it only works for messages sent from the PC itself.',
});

function screenSizes() {
  const parse = (v) => (/^(\d+)x(\d+)$/.exec(v || '') || []).slice(1).map(Number);
  const [dw, dh] = parse(process.env.ARCHITECT_SCREEN_DESKTOP);
  const [pw, ph] = parse(process.env.ARCHITECT_SCREEN_PHONE);
  return {
    desktop: { viewport: { width: dw || 1440, height: dh || 900 }, deviceScaleFactor: 1 },
    phone: pw ? { ...devices['iPhone 15 Pro'], viewport: { width: pw, height: ph }, deviceScaleFactor: 1 } : { ...devices['iPhone 15 Pro'] },
  };
}

const screenRowOf = (page) => page.locator('.tools-menu .tool-row[data-focus-key="tool-screen"]');
const screenWhy = (page) => page.locator('#tool-why-screen');
const screenCover = (page) => page.locator('.screen-cover');
const screenBanner = (page) => page.locator('.screen-banner');
const setScreenPreview = (base, body) => postJSON(base, '/__preview/screen', body);
const screenNow = async (base) => (await getJSON(base, '/api/status')).screen || {};

/** A call from outside the page (the preview counts it as the PC): {status, body}. */
async function callJSON(base, method, urlPath, body) {
  const res = await fetch(`${base}${urlPath}`, {
    method, headers: { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data = null;
  try { data = await res.json(); } catch { /* no body */ }
  return { status: res.status, body: data };
}

async function openToolsSettings(page, phone) {
  if (phone) {
    await page.locator('.topbar').getByRole('button', { name: 'Open chats' }).tap();
    await page.locator('.app.drawer-open').waitFor();
    await page.waitForTimeout(300);
    await page.locator('.account-row').tap();
    await page.locator('.settings-tab[data-tab="tools"]').tap();
    await page.locator('.settings.show-page .settings-page h1').first().waitFor();
  } else {
    await openSettingsTab(page, 'tools');
  }
  await page.locator('.settings-page .group-label, .settings-page h2', { hasText: 'Screen control (experimental)' }).first().waitFor();
}

/** Leave Settings (or any page) for a new chat, without a reload. */
async function toNewChat(page) {
  await page.evaluate(() => { location.hash = '#/new'; });
  await page.locator('.settings').waitFor({ state: 'detached' });
  await composer(page).waitFor();
  await page.waitForTimeout(300);
}

/** Open the "+" menu (left open) and return the screen row's reason line ("" when it can be used). */
async function screenReasonText(page) {
  await openToolsMenu(page);
  await screenRowOf(page).waitFor();
  if (await screenRowOf(page).getAttribute('aria-disabled') !== 'true') return '';
  return (await screenWhy(page).innerText()).trim().replace(/\s+/g, ' ');
}

/** Wait until the screen row says `want` (the PC's status reaches the page a moment later). */
async function expectReason(page, want, what) {
  let got = '';
  await until(async () => {
    got = await screenReasonText(page);
    if (got === want) return true;
    await closeToolsMenu(page);
    return false;
  }, `${what}: the row to say "${want}" (it says "${got}")`, 6000);
}

/** Scroll the Screen control section into view for a screenshot. */
async function showScreenSection(page, at = 'Screen control (experimental)') {
  await page.locator('.settings-page').getByText(at, { exact: true }).first().evaluate((e) => {
    e.scrollIntoView({ block: 'start' });
    // (Below the page's own header, which stays at the top.)
    for (let p = e.parentElement; p; p = p.parentElement) {
      if (p.scrollHeight > p.clientHeight && /auto|scroll/.test(getComputedStyle(p).overflowY)) { p.scrollBy(0, -72); break; }
    }
  });
  await page.waitForTimeout(200);
}

async function screenPC(browser, base, P) {
  const phone = P.endsWith('phone');
  const sizes = screenSizes();
  const ctx = await browser.newContext(phone ? sizes.phone : sizes.desktop);
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  const tap = (loc) => (phone ? loc.tap() : loc.click());
  await page.goto(`${base}/?as=pc&w=app`);
  await composer(page).waitFor({ timeout: 10000 });
  await page.waitForTimeout(400);

  await step(page, P, 'screen: nothing of it on a PC without screen control', async () => {
    await openToolsMenu(page);
    assert(await screenRowOf(page).count() === 0, 'a screen control row on a PC that has none');
    await closeToolsMenu(page);
    await setScreenPreview(base, {});
    await until(() => page.evaluate(() => fetch('/api/status').then((r) => r.json()).then((s) => (s.features || []).includes('screen'))), 'the PC to list screen control');
    await expectReason(page, SCREEN.off, 'switched off in Settings');
    assert(await screenRowOf(page).getAttribute('aria-checked') === 'false', 'the row starts switched on');
    assert((await screenRowOf(page).innerText()).includes('Let the model use the mouse and keyboard'), 'the row has no help line');
    await shot(page, P, 'menu-off');
    await closeToolsMenu(page);
  });

  await step(page, P, 'screen: Settings → Tools, step by step', async () => {
    await openToolsSettings(page, phone);
    const sw = page.getByRole('switch', { name: 'Screen control', exact: true });
    assert(await sw.getAttribute('aria-disabled') === 'true', 'the switch can be used before "Check this PC"');
    let text = await pageText(page);
    for (const want of ['Screen control (experimental)', 'Check this PC', 'Check this PC first.', 'Test this model', 'Stop after',
      'Keep screenshots', 'Delete screenshots now', 'Architect asks you before every action.', 'it stops after 15 actions']) {
      assert(text.includes(want), `the section has no "${want}"`);
    }
    await showScreenSection(page);
    await shot(page, P, 'settings-unchecked');

    await setScreenPreview(base, { check: "the screen couldn't be captured" });
    await tap(page.getByRole('button', { name: 'Check this PC' }));
    await page.locator('.settings-page .screen-result.is-warn', { hasText: "Screen control can't work on this PC yet: the screen couldn't be captured." }).waitFor();
    assert(await sw.getAttribute('aria-disabled') === 'true', 'the switch can be used after a failed check');
    await showScreenSection(page);
    await shot(page, P, 'settings-check-failed');

    await setScreenPreview(base, { check: 'ok' });
    await tap(page.getByRole('button', { name: 'Check this PC' }));
    await page.locator('.settings-page .screen-result.is-ok', { hasText: 'This PC is ready for screen control.' }).waitFor();
    await until(async () => await sw.getAttribute('aria-disabled') !== 'true', 'the switch to be usable');
    await tap(sw);
    await until(async () => (await getJSON(base, '/api/settings')).screenControl === true, 'screen control to be switched on');

    await setScreenPreview(base, { test: 'fail' });
    await tap(page.getByRole('button', { name: 'Test this model' }));
    await page.locator('.settings-page .screen-result.is-warn', { hasText: '3 of 9 buttons hit. This model points too poorly, so screen control stays off for it.' }).waitFor();
    await showScreenSection(page, 'Test this model');
    await shot(page, P, 'settings-test-failed');

    await setScreenPreview(base, { test: 'pass' });
    await tap(page.getByRole('button', { name: 'Test this model' }));
    await page.locator('.settings-page .screen-result.is-ok', { hasText: '8 of 9 buttons hit. Good enough for screen control. About 14 seconds per step.' }).waitFor();
    await page.locator('.settings-page .screen-seconds', { hasText: 'About 14 seconds per step with Gemma 4 12B.' }).waitFor();
    text = await pageText(page);
    assert(!text.includes('Check this PC first.'), 'still "Check this PC first." after the check');
    await showScreenSection(page, 'Test this model');
    await shot(page, P, 'settings-ready');

    await tap(page.getByRole('button', { name: 'Delete screenshots now' }));
    await page.locator('.toast', { hasText: 'Screenshots deleted' }).waitFor();
    await toNewChat(page);
  });

  await step(page, P, "screen: the row's reasons, in the PC's own order", async () => {
    await selectModel(base, LLAMA);
    await expectReason(page, `${SCREEN.see} Choose a model`, "a model that can't see");
    assert(await screenWhy(page).getByRole('button', { name: 'Choose a model' }).count() === 1, 'no "Choose a model" link');
    await shot(page, P, 'menu-see');
    await closeToolsMenu(page);
    await selectModel(base, GEMMA);
    for (const [body, want] of [[{ model: 'none' }, SCREEN.untested], [{ model: 'fail' }, `${SCREEN.failed} Choose a model`],
      [{ model: 'pass', checked: false }, SCREEN.unchecked], [{ checked: true, available: 'the screen is locked' }, 'The screen is locked.']]) {
      await setScreenPreview(base, body);
      await expectReason(page, want, JSON.stringify(body));
      await closeToolsMenu(page);
    }
    await setScreenPreview(base, { available: '' });
    // The same PC in an ordinary browser tab (not the app window Architect opens).
    const tab = await ctx.newPage();
    await tab.goto(`${base}/?as=pc`);
    await composer(tab).waitFor();
    await tab.waitForTimeout(300);
    await expectReason(tab, SCREEN.notApp, 'an ordinary browser tab');
    await shot(tab, P, 'menu-not-app');
    await tab.close();
  });

  await step(page, P, 'screen: switched on, the web row greys and the pill shows', async () => {
    await page.bringToFront();
    await page.waitForTimeout(300);
    await expectReason(page, '', 'everything ready');
    await tap(screenRowOf(page));
    await until(async () => await screenRowOf(page).getAttribute('aria-checked') === 'true', 'the row to switch on');
    assert(await webRow(page).getAttribute('aria-disabled') === 'true', 'web search can be switched on with screen control');
    assert((await page.locator('#tool-why-web').innerText()).trim() === SCREEN.webRow, 'the web row does not say why');
    await shot(page, P, 'menu-on');
    await closeToolsMenu(page);
    const pill = page.locator('.tool-pills .tool-pill:visible');
    await pill.first().waitFor();
    if (phone) assert(await pill.first().getAttribute('aria-label') === 'Screen control is on. Turn off', 'no round pill on the phone');
    else assert((await pill.first().innerText()).includes('Screen control'), 'the pill does not say "Screen control"');
    await shot(page, P, 'pill');
  });

  await step(page, P, "screen: a run covers the PC's page, then its steps show their screenshots", async () => {
    await setScreenPreview(base, { hold: true });
    await sendMessage(page, 'Open Notepad and write my shopping list');
    await screenCover(page).waitFor({ state: 'visible' });
    assert((await screenCover(page).innerText()).includes(SCREEN.controlling), 'the cover does not say what is going on');
    assert(await page.title() === 'Architect', `the window is called "${await page.title()}" during a run`);
    assert(await page.evaluate(() => document.getElementById('app').hasAttribute('inert')), 'the page behind the cover can be used');
    await until(async () => (await screenNow(base)).state === 'waiting', 'the first question on the bar');
    // Every change waits during a run (423); the ways out answer.
    const locked = await callJSON(base, 'PUT', '/api/settings', await getJSON(base, '/api/settings'));
    assert(locked.status === 423, `a settings change during a run got ${locked.status}`);
    await shot(page, P, 'cover');
    await setScreenPreview(base, { hold: false });
    await screenCover(page).waitFor({ state: 'hidden', timeout: 20000 });
    await waitReplyDone(page, 20000);
    await openWorkRow(page);
    const thumbs = lastAssistant(page).locator('.step-shot img');
    await until(async () => await thumbs.count() === 4, 'four screenshots in the steps', 8000);
    await until(() => thumbs.evaluateAll((list) => list.every((img) => img.complete && img.naturalWidth > 0)), 'the screenshots to load');
    await lastAssistant(page).locator('.step-shot').nth(1).scrollIntoViewIfNeeded();
    await shot(page, P, 'steps');
    await tap(lastAssistant(page).locator('.step-shot').nth(2));
    const view = page.locator('.shot-view');
    await view.waitFor();
    await until(() => view.locator('img').evaluate((img) => img.complete && img.naturalWidth > 0), 'the picture to load');
    await shot(page, P, 'shot-view');
    await tap(view.getByRole('button', { name: 'Close' }));
    await view.waitFor({ state: 'detached' });
  });

  await step(page, P, 'screen: Stop on the cover ends the run with its notice', async () => {
    await setScreenPreview(base, { hold: true });
    await sendMessage(page, 'Do it once more');
    await screenCover(page).waitFor({ state: 'visible' });
    await until(async () => (await screenNow(base)).state === 'waiting', 'the first question on the bar');
    await tap(screenCover(page).getByRole('button', { name: 'Stop' }));
    await screenCover(page).waitFor({ state: 'hidden' });
    await waitReplyDone(page);
    await setScreenPreview(base, { hold: false });
    await lastAssistant(page).getByText(SCREEN.stopped).waitFor();
    assert(await lastAssistant(page).locator('.msg-stopped:visible').count() === 0, '"Stopped" shows next to the notice');
    await page.mouse.move(5, 5);
    await shot(page, P, 'stopped');
  });

  if (con.errors.length) failures.push(`${P} screen: console errors: ${con.errors.join(' | ')}`);
  await ctx.close();
}

async function screenPaired(browser, base, P) {
  const phone = P.endsWith('phone');
  const sizes = screenSizes();
  const ctx = await browser.newContext(phone ? sizes.phone : sizes.desktop);
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  const tap = (loc) => (phone ? loc.tap() : loc.click());
  await setScreenPreview(base, { enabled: true, checked: true, model: 'pass' });
  await page.goto(`${base}/?as=device#pair=${PAIR_CODE}`);
  await composer(page).waitFor({ timeout: 10000 });
  await page.waitForTimeout(500);
  const tip = page.getByRole('button', { name: 'Dismiss tip' });
  if (await tip.count()) await tip.click();
  let chatId = '';

  await step(page, P, 'screen: another device has no switch, and Settings says where to change it', async () => {
    await openToolsMenu(page);
    assert(await screenRowOf(page).count() === 0, 'a screen control row on another device');
    await closeToolsMenu(page);
    await openToolsSettings(page, phone);
    await page.locator('.settings-page .pc-only-note', { hasText: SCREEN.pcOnly }).waitFor();
    assert(await page.getByRole('button', { name: 'Check this PC' }).count() === 0, '"Check this PC" on another device');
    await showScreenSection(page);
    await shot(page, P, 'settings');
    await toNewChat(page);
  });

  await step(page, P, 'screen: during a run on the PC, a banner with Stop, and Send waits', async () => {
    const made = await callJSON(base, 'POST', '/api/chats', { title: 'Shopping list', tools: { screen: true } });
    assert(made.status === 200 && made.body.tools?.screen === true, `the PC could not switch a chat on: ${made.status}`);
    chatId = made.body.id;
    await setScreenPreview(base, { hold: true });
    await postJSON(base, `/api/chats/${chatId}/send`, { content: 'Open Notepad and write my shopping list' });
    await screenBanner(page).waitFor({ state: 'visible' });
    assert((await screenBanner(page).innerText()).includes(SCREEN.controlling), 'the banner does not say what is going on');
    assert(await screenCover(page).isVisible() === false, 'the cover shows on another device');
    // A new message waits until the run has finished.
    await composer(page).fill('Are you done yet?');
    assert(await page.locator(SEND).isDisabled() || await page.locator(SEND).getAttribute('aria-disabled') === 'true', 'Send can be used during a run');
    await page.getByText(SCREEN.sendLocked).waitFor();
    await shot(page, P, 'banner-send');
    await composer(page).fill('');
    await page.evaluate((id) => { location.hash = `#/chat/${id}`; }, chatId);
    await page.locator('.msg-user .bubble', { hasText: 'Open Notepad' }).waitFor();
    // The second question: typing, whose words stay on the PC.
    await until(async () => (await screenNow(base)).state === 'waiting', 'the first question on the bar');
    await setScreenPreview(base, { release: true });
    await until(async () => (await screenNow(base)).typed > 0, 'the typing question', 8000);
    await openWorkRow(page);
    await lastAssistant(page).locator('.step-wait', { hasText: SCREEN.waiting }).waitFor();
    const body = await page.locator('body').innerText();
    assert(!body.includes('milk, eggs'), 'the typed words reached another device');
    assert(/\d+ characters/.test(body), 'the typing step does not say how much is typed');
    assert(await lastAssistant(page).locator('.step.is-waiting .step-ask:not(.step-wait)').count() === 0, 'the typing step says its count twice');
    assert(await page.locator('.step-shot').count() === 0, 'screenshots on another device');
    await shot(page, P, 'banner');
    await tap(screenBanner(page).getByRole('button', { name: 'Stop' }));
    await screenBanner(page).waitFor({ state: 'hidden' });
    await waitReplyDone(page);
    await setScreenPreview(base, { hold: false });
    await lastAssistant(page).getByText(SCREEN.stopped).waitFor();
    assert(await page.locator('.step-shot').count() === 0, 'screenshots on another device after the run');
  });

  await step(page, P, 'screen: a message from this device switches the chat off and says why', async () => {
    const armed = await callJSON(base, 'PATCH', `/api/chats/${chatId}`, { tools: { screen: true } });
    assert(armed.status === 200, `the PC could not switch the chat on again: ${armed.status}`);
    await sendMessage(page, 'Thanks, that was all');
    await waitReplyDone(page);
    await lastAssistant(page).getByText(SCREEN.skipped).waitFor();
    assert(await screenBanner(page).isVisible() === false, 'the banner shows though nothing runs');
    const chat = (await callJSON(base, 'GET', `/api/chats/${chatId}`)).body;
    assert(chat.tools?.screen !== true && /^Switched off: this chat was changed from /.test(chat.tools?.screenWhy || ''), `the chat is still on: ${JSON.stringify(chat.tools)}`);
    await page.mouse.move(5, 5);
    await shot(page, P, 'skipped');
  });

  if (con.errors.length) failures.push(`${P} screen: console errors: ${con.errors.join(' | ')}`);
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------
// Screen control against the real gateway (scenario 12): architect.app.App with tools/mockllama.py and
// ARCHITECT_TEST_SCREEN=fake (a drawn desktop that answers every question on the bar with Allow). A
// model folder holds a model that can see (its projector beside it); the page checks the PC, switches
// screen control on, tests the model, switches a chat on and runs five scripted clicks.
// ---------------------------------------------------------------------------------------------

const SCREEN_LAUNCHER = `
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[4]) / "tests"))
from test_gguf import model_kvs, projector_kvs, write_gguf
folder = Path(sys.argv[1]) / "my-models" / "screen-helper"
template = "{% for t in tools %}{{ t | tojson }}{% endfor %}{{ messages }}"
write_gguf(folder / "screen-helper-7b-Q4_K_M.gguf", model_kvs(name="Screen Helper 7B", context=32768, chat_template=template))
write_gguf(folder / "mmproj-F16.gguf", projector_kvs())
import architect.app as _oa
_start = _oa.App.start
async def _start_with_folder(self):
    await _start(self)
    await self.update_settings({"modelFolders": [str(folder.parent)], "screenMaxActions": 5})
_oa.App.start = _start_with_folder
` + REAL_LAUNCHER;

async function realScreen(browser, python) {
  const P = 'real-screen';
  const sizes = screenSizes();
  const ctx = await browser.newContext(sizes.desktop);
  ctx.setDefaultTimeout(15000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  const clicks = 'mock:toolloop computer {"action":"left_click","x":4{n}0,"y":500}';

  await step(page, P, 'screen: the real app checks the PC, asks, tests the model and switches on', async () => {
    const base = await startRealArchitect(python, { launcher: SCREEN_LAUNCHER, env: { ARCHITECT_TEST_SCREEN: 'fake' }, extraArgs: [ROOT] });
    await page.goto(`${base}/?w=app`);
    await composer(page).waitFor();
    const st = await page.evaluate(() => fetch('/api/status').then((r) => r.json()));
    assert((st.features || []).includes('screen'), `the real PC does not list screen control: ${JSON.stringify(st.features)}`);
    await page.locator('.composer .model-btn').click();
    const row = page.locator('.model-picker .mp-row', { hasText: 'Screen Helper 7B' });
    await row.waitFor();
    await row.click();
    await page.locator('.toast', { hasText: 'Switched to Screen Helper 7B' }).waitFor({ timeout: 20000 });
    await page.mouse.move(5, 5);
    await expectReason(page, SCREEN.off, 'the real PC, switched off');
    await closeToolsMenu(page);
    await openSettingsTab(page, 'tools');
    await page.getByRole('button', { name: 'Check this PC' }).click();
    await page.locator('.settings-page .screen-result.is-ok', { hasText: 'This PC is ready for screen control.' }).waitFor();
    const sw = page.getByRole('switch', { name: 'Screen control', exact: true });
    await until(async () => await sw.getAttribute('aria-disabled') !== 'true', 'the switch to be usable');
    await sw.click(); // the PC's own question is answered Yes in this test mode
    await until(() => page.evaluate(() => fetch('/api/settings').then((r) => r.json()).then((s) => s.screenControl === true)), 'screen control to be on');
    await page.getByRole('button', { name: 'Test this model' }).click();
    await page.locator('.settings-page .screen-result.is-ok', { hasText: '9 of 9 buttons hit. Good enough for screen control.' }).waitFor({ timeout: 30000 });
    await showScreenSection(page);
    await shot(page, P, 'settings');
    await toNewChat(page);
  });

  await step(page, P, 'screen: a run from the PC does five clicks and ends once', async () => {
    await expectReason(page, '', 'the real PC, ready');
    await screenRowOf(page).click();
    await until(async () => await screenRowOf(page).getAttribute('aria-checked') === 'true', 'the row to switch on');
    await closeToolsMenu(page);
    await sendMessage(page, clicks);
    await screenCover(page).waitFor({ state: 'visible' });
    assert(await page.title() === 'Architect', `the window is called "${await page.title()}" during a run`);
    await shot(page, P, 'cover');
    await screenCover(page).waitFor({ state: 'hidden', timeout: 60000 });
    await waitReplyDone(page, 30000);
    await lastAssistant(page).getByText('Screen control stopped: the limit of 5 actions was reached.').waitFor();
    await openWorkRow(page);
    const thumbs = lastAssistant(page).locator('.step-shot img');
    await until(async () => await thumbs.count() >= 5, 'a screenshot with every step', 8000);
    await until(() => thumbs.evaluateAll((list) => list.every((img) => img.complete && img.naturalWidth > 0)), 'the screenshots to load');
    const acted = await lastAssistant(page).locator('.work-body .step.is-done').count();
    assert(acted >= 5, `only ${acted} steps finished`);
    await shot(page, P, 'steps');
    await lastAssistant(page).locator('.step-shot').first().click();
    await page.locator('.shot-view img').waitFor();
    await until(() => page.locator('.shot-view img').evaluate((img) => img.complete && img.naturalWidth > 0), 'the picture to load');
    await shot(page, P, 'shot-view');
    await page.locator('.shot-view').getByRole('button', { name: 'Close' }).click();
  });

  await step(page, P, 'no console errors (real gateway, screen control)', async () => {
    assert(con.errors.length === 0, `console errors: ${con.errors.join(' | ')}`);
  });
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------
// Projects (design 1.3; scenario 8): both pages in every state, the dialogs, the upload queue,
// a chat started in a project, moving chats, delete with Undo, a file dropped on a chat
// ---------------------------------------------------------------------------------------------

const HOUSE = '9f2c4e1ab07d4c11';
const TAX = '4b1d0c9e7a2f3e55';

function projectSizes() {
  const parse = (v) => (/^(\d+)x(\d+)$/.exec(v || '') || []).slice(1).map(Number);
  const [dw, dh] = parse(process.env.ARCHITECT_PROJECTS_DESKTOP);
  const [pw, ph] = parse(process.env.ARCHITECT_PROJECTS_PHONE);
  return {
    desktop: { viewport: { width: dw || 1440, height: dh || 900 }, deviceScaleFactor: 1 },
    phone: pw ? { ...devices['iPhone 15 Pro'], viewport: { width: pw, height: ph }, deviceScaleFactor: 1 } : { ...devices['iPhone 15 Pro'] },
  };
}

/**
 * Drop files on an element as a person would (dragenter, dragover, drop). files: [{name, type,
 * size?, text?, head?}]: the content is text, or size bytes that start with head.
 */
async function dropFiles(page, selector, files, { only = '' } = {}) {
  const dt = await page.evaluateHandle((list) => {
    const dt = new DataTransfer();
    for (const f of list) {
      let body;
      if (typeof f.text === 'string') body = [f.text];
      else {
        const bytes = new Uint8Array(f.size || 1);
        for (let i = 0; i < bytes.length; i++) bytes[i] = 32 + ((i * 7) % 90);
        const head = f.head || '';
        for (let i = 0; i < head.length; i++) bytes[i] = head.charCodeAt(i);
        body = [bytes];
      }
      dt.items.add(new File(body, f.name, { type: f.type || '' }));
    }
    return dt;
  }, files);
  for (const type of only ? [only] : ['dragenter', 'dragover', 'drop']) await page.dispatchEvent(selector, type, { dataTransfer: dt });
}

const api = async (base, method, urlPath, body) => {
  const res = await fetch(`${base}${urlPath}`, { method, headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined });
  return res.json();
};

async function openProject(page, id) {
  await page.evaluate((x) => { location.hash = x; }, `#/project/${id}`);
  await page.locator('.proj-detail .proj-name').waitFor();
  await page.locator('.proj-chats .proj-chat.is-skeleton').first().waitFor({ state: 'detached' });
  await page.waitForTimeout(250);
}

async function openList(page) {
  await page.evaluate(() => { location.hash = '#/projects'; });
  await page.locator('.proj-list .proj-card:not(.is-skeleton), .proj-list .proj-empty').first().waitFor();
  await page.waitForTimeout(200);
}

async function projectsPart(browser, base, P) {
  const phone = P === 'phone';
  const S = `${P}-proj`;
  const sizes = projectSizes();
  const ctx = await browser.newContext(phone ? sizes.phone : sizes.desktop);
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  // (The preview answers some of what the page asks on purpose with 4xx / 503: refused files, the
  // project that is gone, a PC that doesn't answer. Chromium logs each one; that's not a page error.)
  con.allow.push(/Failed to load resource: the server responded with a status of (400|404|409|503)/);
  await page.goto(phone ? `${base}/?as=device#pair=${PAIR_CODE}` : `${base}/?as=pc`);
  await composer(page).waitFor({ timeout: 10000 });
  await page.waitForTimeout(500);
  const tip = page.getByRole('button', { name: 'Dismiss tip' });
  if (await tip.count()) await tip.click();
  const tap = (loc) => (phone ? loc.tap() : loc.click());
  const openDrawer = async () => {
    if (!phone) return;
    await page.locator('.main .topbar').getByRole('button', { name: 'Open chats' }).tap();
    await page.locator('.app.drawer-open').waitFor();
    await page.waitForTimeout(300);
  };

  await step(page, P, 'projects: loading (skeleton cards)', async () => {
    // (The list loads with the app: a fresh page, with the PC answering slowly, shows the skeleton.)
    await postJSON(base, '/__preview/delay?what=projects&seconds=2.5');
    await page.evaluate(() => { location.hash = '#/projects'; });
    await page.reload();
    await page.locator('.proj-grid .proj-card.is-skeleton').first().waitFor();
    assert(await page.locator('.proj-grid .proj-card.is-skeleton').count() === 6, 'not six skeleton cards');
    await shot(page, S, 'loading');
    await page.locator('.proj-grid .proj-card:not(.is-skeleton)').first().waitFor();
    await page.evaluate((x) => { location.hash = x; }, `#/project/${HOUSE}`);
    await page.locator('.proj-chats .proj-chat.is-skeleton').first().waitFor();
    assert(await page.locator('.proj-chats .proj-chat.is-skeleton').count() === 3, 'not three skeleton chat rows');
    await shot(page, S, 'page-loading');
    await page.locator('.proj-chats .proj-chat.is-skeleton').first().waitFor({ state: 'detached' });
    await postJSON(base, '/__preview/delay?what=projects&seconds=0');
  });

  await step(page, P, 'projects: the list, search and no match', async () => {
    await openDrawer();
    await tap(page.locator('.projects-nav'));
    await page.waitForURL(/#\/projects$/);
    await page.locator('.proj-grid .proj-card:not(.is-skeleton)').first().waitFor();
    assert(await page.title() === 'Projects – Architect', `title ${await page.title()}`);
    const names = await page.locator('.proj-card-name').allInnerTexts();
    assert(names.join('|') === 'House renovation|Book club|Tax return 2026|Garden plans', `cards: ${names.join('|')}`);
    const meta = await page.locator('.proj-card', { hasText: 'House renovation' }).locator('.proj-card-meta').innerText();
    assert(/^3 files · 2 chats · 2 hours ago$/.test(meta), `meta line: ${meta}`);
    await shot(page, S, 'list');
    await page.locator('.proj-search input').fill('receipts');
    assert((await page.locator('.proj-card-name').allInnerTexts()).join() === 'Tax return 2026', 'search by description');
    await page.locator('.proj-search input').fill('zebra');
    await page.locator('.proj-empty', { hasText: 'No projects match "zebra".' }).waitFor();
    await shot(page, S, 'no-match');
    await page.locator('.proj-search input').fill('');
  });

  if (!phone) {
    await step(page, P, 'projects: the sidebar (starred projects, the quiet project suffix)', async () => {
      const rows = await page.locator('.project-row:not(.all-projects) .chat-title').allInnerTexts();
      assert(rows.join('|') === 'House renovation|Book club', `starred projects: ${rows.join('|')}`);
      await page.locator('.all-projects', { hasText: 'All projects' }).waitFor();
      const suffix = await page.locator('.chat-row:not(.project-row)', { hasText: 'Compare the roof offers' }).locator('.chat-project').innerText();
      assert(suffix === 'House renovation', `suffix: ${suffix}`);
      await page.locator('.sidebar .search input').fill('roof');
      assert(await page.locator('.project-row').count() === 0, 'the projects section shows while searching');
      await page.locator('.sidebar .search input').fill('');
    });
  }

  await step(page, P, 'projects: a project read in full', async () => {
    await tap(page.locator('.proj-card', { hasText: 'House renovation' }));
    await page.waitForURL(new RegExp(`#/project/${HOUSE}$`));
    await page.locator('.proj-chats .proj-chat:not(.is-skeleton)').first().waitFor();
    assert(await page.title() === 'House renovation – Architect', `title ${await page.title()}`);
    // (Since 2.1 a message typed here goes to the project chat; "New chat" is one click away.)
    const input = page.locator('.proj-composer .composer-input');
    assert(await input.getAttribute('placeholder') === 'What should this project work on?', 'placeholder (project chat)');
    await tap(page.locator('.proj-target').getByRole('radio', { name: 'New chat' }));
    assert(await input.getAttribute('placeholder') === 'Start a chat in this project', 'placeholder (new chat)');
    await tap(page.locator('.proj-target').getByRole('radio', { name: 'Project chat' }));
    if (phone) {
      await page.locator('.proj-row', { hasText: 'Files · 3' }).waitFor();
      await shot(page, S, 'page');
      await tap(page.locator('.proj-row', { hasText: 'Files · 3' }));
      await page.locator('.full-sheet .files-box').waitFor();
      // (The sheet slides up: measure the buttons once it is in place.)
      await page.waitForFunction(() => document.querySelector('.full-sheet').getAnimations().every((a) => a.playState !== 'running'));
    }
    const cap = await page.locator('.files-box .capacity p').innerText();
    assert(/^Read in full with every message · \d+ % of Gemma 4 12B's context size$/.test(cap), `capacity: ${cap}`);
    const subs = await page.locator('.files-box .file-row .file-sub').allInnerTexts();
    assert(subs[0] === 'PDF · 471 KB' && subs[2] === "No text found. This PDF is probably a scan, which Architect can't read yet.", `file lines: ${subs.join(' | ')}`);
    if (phone) {
      assert((await hitSize(page, '.files-box .file-more')).w >= 40, 'the file menu button is too small to tap');
      const add = await hitSize(page, '.full-sheet .files-add');
      assert(add && add.h >= 43.5, `"Add files" is ${add && `${add.w}x${add.h}`} to a finger`);
      await shot(page, S, 'files-sheet');
      await tap(page.getByRole('button', { name: 'Done', exact: true }));
      await page.locator('.full-sheet').waitFor({ state: 'detached' });
      const row = await hitSize(page, '.proj-row');
      assert(row.h >= 44, `a phone row is ${row.h} px high`);
      const back = await hitSize(page, '.proj-back');
      assert(back && back.h >= 43.5, `the "Projects" link is ${back && `${back.w}x${back.h}`} to a finger`);
    } else {
      await shot(page, S, 'page');
      await page.setViewportSize({ width: 1000, height: 800 });
      await page.waitForTimeout(300);
      const side = await page.locator('.proj-side').boundingBox();
      const comp = await page.locator('.proj-composer').boundingBox();
      const chats = await page.locator('.proj-chats').boundingBox();
      assert(side.y > comp.y && side.y < chats.y, 'below 1,100 px the cards are not between the message box and the chats');
      await shot(page, S, 'page-1000');
      await page.setViewportSize(sizes.desktop.viewport);
    }
  });

  await step(page, P, 'projects: too much to read, a model that can\'t search, no model', async () => {
    const capText = async () => {
      if (phone) return page.locator('.proj-row', { hasText: 'Files' }).locator('.proj-row-sub').innerText();
      return page.locator('.files-box .capacity p').innerText();
    };
    await openProject(page, TAX);
    await until(async () => (await capText()).startsWith('Too much to read at once. Architect picks the best passages for each message, and the model can search the files.'), 'the "search" line');
    if (!phone) assert(await page.locator('.files-box .capacity.is-warn').count() === 1, 'the bar is not in the warning colour');
    await shot(page, S, 'too-much');
    if (!phone) {
      await selectModel(base, 'llama-3.3-8b-instruct-Q8_0');
      await until(async () => (await capText()).includes("This model can't search the files itself, so answers may miss things."), 'the "auto" line', 8000);
      await shot(page, S, 'too-much-no-search');
      await postJSON(base, '/api/models/unload');
      await until(async () => (await capText()) === 'Load a model to see how much of this it can read.', 'the "no model" line', 8000);
      await shot(page, S, 'no-model');
      await selectModel(base, 'gemma-4-12b-it-Q4_K_M');
      await until(async () => (await capText()).startsWith('Too much'), 'the line after loading again', 8000);
    }
  });

  let tripId = '';
  await step(page, P, 'projects: create, rename, star; a project without chats, files or instructions', async () => {
    await openList(page);
    await tap(page.locator('.proj-new'));
    await page.locator('.project-dialog').waitFor();
    const text = await page.locator('.project-dialog').innerText();
    for (const want of ['New project', 'Name', 'What is it about? (optional)', "Only for you. The model doesn't read this.", 'Create', 'Cancel']) {
      assert(text.includes(want), `the dialog has no "${want}"`);
    }
    assert(await page.locator('.project-dialog .btn-primary').isDisabled(), 'Create works without a name');
    if (phone) {
      // 16 px fields, or Safari on the iPhone zooms the page in when one is tapped.
      const sizes = await page.locator('.project-dialog input, .project-dialog textarea').evaluateAll((els) => els.map((e) => getComputedStyle(e).fontSize));
      assert(sizes.length === 2 && sizes.every((f) => f === '16px'), `the dialog's fields are ${sizes.join(', ')} on a phone`);
    }
    await page.locator('.project-dialog input').fill('Trip to Rome');
    await page.locator('.project-dialog textarea').fill('Flights, hotels and the plan for each day.');
    await shot(page, S, 'new-dialog');
    await tap(page.locator('.project-dialog .btn-primary'));
    await page.waitForURL(/#\/project\/[a-f0-9]+$/);
    tripId = /#\/project\/([a-f0-9]+)/.exec(page.url())[1];
    await page.locator('.proj-no-chats', { hasText: 'No chats in this project yet.' }).waitFor();
    if (!phone) {
      await page.locator('.files-box .box-help', { hasText: 'Add files the model should know: PDFs, documents, notes.' }).waitFor();
      await page.locator('.instr-box', { hasText: 'Tell the model how to answer in this project. This applies to every chat here.' }).waitFor();
    } else {
      await page.locator('.proj-row', { hasText: 'Add instructions' }).waitFor();
    }
    await shot(page, S, 'empty-project');
    await tap(page.locator('.proj-name'));
    await page.locator('.proj-name-input').fill('Trip to Lisbon');
    await page.locator('.proj-name-input').press('Enter');
    await page.locator('.proj-name', { hasText: 'Trip to Lisbon' }).waitFor();
    await until(async () => (await api(base, 'GET', `/api/projects/${tripId}`)).name === 'Trip to Lisbon', 'the new name on the PC');
    await tap(page.getByRole('button', { name: 'Star project' }));
    await page.getByRole('button', { name: 'Unstar project' }).waitFor();
    if (!phone) await page.locator('.project-row .chat-title', { hasText: 'Trip to Lisbon' }).waitFor();
  });

  await step(page, P, 'projects: instructions (dialog, the long warning, saved)', async () => {
    await tap(phone ? page.locator('.proj-row', { hasText: 'Instructions' }) : page.locator('.instr-box .box-add'));
    await page.locator('.instr-dialog').waitFor();
    await page.locator('.instr-dialog textarea').fill('Plan for two adults. '.repeat(260));
    await page.locator('.instr-warn', { hasText: /^These instructions use [\d,]+ of this model's context size of [\d,]+ tokens\.$/ }).waitFor();
    await shot(page, S, 'instructions-long');
    await page.locator('.instr-dialog textarea').fill('Plan for two adults.\nKeep each day under 15 km of walking.\nPrices in euros.');
    assert(await page.locator('.instr-warn').innerText() === '', 'the warning stays for short instructions');
    await shot(page, S, 'instructions');
    await tap(page.locator('.instr-dialog').getByRole('button', { name: 'Save' }));
    await page.locator('.instr-dialog').waitFor({ state: 'detached' });
    if (!phone) await page.locator('.instr-preview', { hasText: 'Keep each day under 15 km of walking.' }).waitFor();
    else await page.locator('.proj-row', { hasText: 'Plan for two adults.' }).waitFor();
  });

  await step(page, P, 'projects: three files at once go one after another; a refused one stays', async () => {
    await postJSON(base, '/__preview/delay?what=upload&seconds=3');
    // Count, in the page, how many rows were ever uploading at the same time.
    await page.evaluate(() => {
      window.__up = { max: 0, seen: [] };
      new MutationObserver(() => {
        const n = document.querySelectorAll('.upload-row.is-uploading').length;
        window.__up.max = Math.max(window.__up.max, n);
        const t = [...document.querySelectorAll('.upload-row .file-sub')].map((e) => e.textContent).join('|');
        if (t && window.__up.seen[window.__up.seen.length - 1] !== t) window.__up.seen.push(t);
      }).observe(document.body, { subtree: true, childList: true, characterData: true });
    });
    const files = [
      // (Large enough that the connection's buffers can't take it all at once: the percentage moves.)
      { name: 'Hotel booking.pdf', type: 'application/pdf', size: 16 * 1024 * 1024, head: '%PDF-1.7\n' },
      { name: 'Packing list.txt', type: 'text/plain', text: 'Passports\nSun cream\nTram tickets\n' },
      { name: 'Tram map.png', type: 'image/png', size: 2048, head: '\x89PNG\r\n\x1a\n' },
    ];
    if (phone) {
      await page.locator('.proj-row', { hasText: 'Files' }).tap();
      await page.locator('.full-sheet .files-box').waitFor();
      const handles = await page.evaluateHandle((list) => {
        const dt = new DataTransfer();
        for (const f of list) {
          const bytes = typeof f.text === 'string' ? [f.text] : [(() => { const b = new Uint8Array(f.size); for (let i = 0; i < b.length; i++) b[i] = 32 + ((i * 7) % 90); for (let i = 0; i < (f.head || '').length; i++) b[i] = f.head.charCodeAt(i); return b; })()];
          dt.items.add(new File(bytes, f.name, { type: f.type }));
        }
        const input = document.querySelector('.proj-file-input');
        input.files = dt.files;
        input.dispatchEvent(new Event('change'));
        return true;
      }, files);
      await handles.dispose();
    } else {
      await dropFiles(page, '.proj-main', files.slice(0, 1), { only: 'dragenter' });
      await page.locator('.proj-drop', { hasText: 'Drop files to add them' }).waitFor();
      await shot(page, S, 'drop');
      await dropFiles(page, '.proj-main', files, { only: 'drop' });
      await page.locator('.proj-drop').waitFor({ state: 'detached' });
    }
    await page.locator('.upload-row.is-uploading').waitFor();
    await page.locator('.upload-row .file-sub', { hasText: 'Waiting…' }).first().waitFor();
    await page.locator('.upload-row.is-uploading .file-sub', { hasText: /^Uploading… \d+ %$/ }).waitFor();
    await page.locator('.upload-row.is-uploading .file-sub', { hasText: /^Uploading… [1-9]\d? %$/ }).waitFor({ timeout: 4000 }).catch(() => {});
    await shot(page, S, 'uploading');
    const refused = page.locator('.upload-row.is-refused', { hasText: 'Tram map.png' });
    await refused.locator('.file-sub', { hasText: "Pictures can't be project files yet. You can attach a picture to a message." }).waitFor({ timeout: 20000 });
    await page.locator('.file-row:not(.upload-row)', { hasText: 'Packing list.txt' }).waitFor({ timeout: 10000 });
    await page.locator('.file-row:not(.upload-row)', { hasText: 'Hotel booking.pdf' }).waitFor();
    await shot(page, S, 'upload-refused');
    const up = await page.evaluate(() => window.__up);
    assert(up.max === 1, `${up.max} uploads ran at the same time`);
    const order = up.seen.map((t) => t.split('|')[0]);
    assert(up.seen.some((t) => /^Uploading… \d+ %\|Waiting…\|Waiting…$/.test(t)), `never one uploading and two waiting: ${up.seen.slice(0, 6).join(' / ')}`);
    assert(order.length > 0, 'no upload rows');
    await tap(refused.getByRole('button', { name: 'Dismiss' }));
    await refused.waitFor({ state: 'detached' });
    await page.locator('.file-row:not(.upload-row) .file-sub', { hasText: 'Reading…' }).first().waitFor({ state: 'detached', timeout: 10000 });
    await postJSON(base, '/__preview/delay?what=upload&seconds=0');
    const p = await api(base, 'GET', `/api/projects/${tripId}`);
    assert(p.files.map((f) => f.name).sort().join('|') === 'Hotel booking.pdf|Packing list.txt', `files on the PC: ${p.files.map((f) => f.name).join('|')}`);
    assert(p.files.find((f) => f.name === 'Hotel booking.pdf').sizeBytes === 16 * 1024 * 1024, 'the file arrived damaged');
  });

  await step(page, P, 'projects: view text, remove a file', async () => {
    const row = page.locator('.file-row:not(.upload-row)', { hasText: 'Packing list.txt' });
    await row.hover().catch(() => {});
    await tap(row.locator('.file-more'));
    await clickMenuItem(page, 'View text');
    await page.locator('.text-dialog pre.file-text', { hasText: 'Tram tickets' }).waitFor();
    assert(await page.locator('.text-dialog h2').innerText() === 'Packing list.txt', 'title is not the file name');
    await page.locator('.text-dialog', { hasText: 'This is the text the model reads.' }).waitFor();
    await shot(page, S, 'view-text');
    await page.keyboard.press('Escape');
    if (phone) await tap(page.locator('.text-dialog .dialog-close')).catch(() => {});
    await page.locator('.text-dialog').waitFor({ state: 'detached' });
    await tap(row.locator('.file-more'));
    await clickMenuItem(page, 'Remove');
    await page.locator('.dialog h2', { hasText: 'Remove "Packing list.txt" from this project?' }).waitFor();
    await shot(page, S, 'remove-file');
    await tap(page.locator('.dialog').getByRole('button', { name: 'Remove' }));
    await row.waitFor({ state: 'detached' });
    if (phone) {
      await tap(page.getByRole('button', { name: 'Done', exact: true }));
      await page.locator('.full-sheet').waitFor({ state: 'detached' });
    }
  });

  let chatId = '';
  await step(page, P, 'projects: a chat started in a project, with file chips', async () => {
    await openProject(page, HOUSE);
    await tap(page.locator('.proj-target').getByRole('radio', { name: 'New chat' }));
    const box = page.locator('.proj-composer .composer-input');
    await box.click();
    await box.fill('What does the roof cost?');
    await tap(page.locator('.proj-composer button[type="submit"].send-btn'));
    await page.waitForURL(/#\/chat\/[a-f0-9]+$/);
    chatId = chatIdOf(page);
    await waitReplyDone(page, 20000);
    await page.locator('.topbar .topbar-project', { hasText: 'House renovation' }).waitFor();
    assert(await page.locator('.topbar .topbar-sep').innerText() === '/', 'no "/" between project and chat');
    const chips = await lastAssistant(page).locator('.src-chip .src-name').allInnerTexts();
    assert(chips.length === 2 && chips[0].startsWith('Offer roof.pdf') && chips[1].startsWith('Insulation notes.md'), `file chips: ${chips.join('|')}`);
    await shot(page, S, 'chat');
    await tap(lastAssistant(page).locator('.src-chip').first());
    await page.locator('.text-dialog pre.file-text mark').waitFor();
    await shot(page, S, 'source-text');
    await page.keyboard.press('Escape');
    await page.locator('.text-dialog').waitFor({ state: 'detached' });
    await tap(page.locator('.topbar .topbar-project'));
    await page.waitForURL(new RegExp(`#/project/${HOUSE}$`));
    await page.locator('.proj-chat', { hasText: 'What does the roof cost?' }).waitFor();
    // Back: the chat again (the project page is its own place in the history).
    await page.goBack();
    await page.waitForURL(new RegExp(`#/chat/${chatId}$`));
    await lastAssistant(page).waitFor();
  });

  await step(page, P, 'projects: move a chat (to a project, to a new one, out)', async () => {
    const title = 'Plan a weekend in Lisbon';
    await openDrawer();
    await openRowMenu(page, title);
    await clickMenuItem(page, 'Move to project…');
    await page.locator('.move-dialog').waitFor();
    const rows = await page.locator('.move-dialog .move-row .menu-label').allInnerTexts();
    assert(rows.includes('Book club') && rows.at(-2) === 'New project…' && rows.at(-1) === 'No project', `move rows: ${rows.join('|')}`);
    await shot(page, S, 'move');
    await tap(page.locator('.move-dialog .move-row', { hasText: 'Book club' }));
    await page.locator('.move-dialog').waitFor({ state: 'detached' });
    const summary = async () => (await api(base, 'GET', '/api/chats')).find((c) => c.title === title);
    const club = '77aa88bb99cc0011';
    await until(async () => (await summary())?.projectId === club, 'the chat to move');
    if (!phone) await page.locator('.chat-row', { hasText: title }).locator('.chat-project', { hasText: 'Book club' }).waitFor();
    // From the chat's own title menu: into a new project.
    if (phone) await page.keyboard.press('Escape').catch(() => {});
    await page.evaluate((id) => { location.hash = `#/chat/${id}`; }, (await summary()).id);
    await page.locator('.topbar .topbar-project', { hasText: 'Book club' }).waitFor();
    await tap(page.locator('.topbar .title-chevron'));
    await clickMenuItem(page, 'Move to project…');
    await tap(page.locator('.move-dialog .move-row', { hasText: 'New project…' }));
    await page.locator('.project-dialog').waitFor();
    await page.locator('.project-dialog input').fill('Weekend trips');
    await tap(page.locator('.project-dialog .btn-primary'));
    await page.locator('.topbar .topbar-project', { hasText: 'Weekend trips' }).waitFor();
    assert(/#\/chat\//.test(page.url()), 'creating a project from the move dialog left the chat');
    await tap(page.locator('.topbar .title-chevron'));
    await clickMenuItem(page, 'Move to project…');
    await tap(page.locator('.move-dialog .move-row', { hasText: 'No project' }));
    await page.locator('.topbar .topbar-crumb').waitFor({ state: 'hidden' });
    await until(async () => !(await summary()).projectId, 'the chat to leave its project');
    // Back into "Weekend trips", for the delete below.
    const weekend = (await api(base, 'GET', '/api/projects')).find((p) => p.name === 'Weekend trips').id;
    await fetch(`${base}/api/chats/${(await summary()).id}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ projectId: weekend }) });
  });

  await step(page, P, 'projects: delete with Undo; delete with the chats', async () => {
    const weekend = (await api(base, 'GET', '/api/projects')).find((p) => p.name === 'Weekend trips').id;
    await openProject(page, weekend);
    await page.locator('.proj-chat').first().waitFor();
    await tap(page.getByRole('button', { name: 'Project options' }));
    await clickMenuItem(page, 'Delete');
    await page.locator('.dialog h2', { hasText: 'Delete "Weekend trips"?' }).waitFor();
    const text = await page.locator('.dialog[role="alertdialog"]').innerText();
    assert(text.includes('Its instructions and 0 files will be deleted.') && text.includes('Also delete the chat in this project'), `delete dialog: ${text}`);
    await shot(page, S, 'delete');
    await tap(page.locator('.dialog').getByRole('button', { name: 'Delete' }));
    await page.waitForURL(/#\/projects$/);
    await page.locator('.toast', { hasText: 'Project deleted' }).waitFor();
    assert(!(await page.locator('.proj-card-name').allInnerTexts()).includes('Weekend trips'), 'the card is still there');
    await shot(page, S, 'deleted-toast');
    await tap(page.locator('.toast').getByRole('button', { name: 'Undo' }));
    await page.waitForURL(new RegExp(`#/project/${weekend}$`));
    await page.locator('.proj-name', { hasText: 'Weekend trips' }).waitFor();
    // Again, with the chat: gone from the list at once, and from the PC after the Undo time.
    const chat = (await api(base, 'GET', '/api/chats')).find((c) => c.projectId === weekend);
    await tap(page.getByRole('button', { name: 'Project options' }));
    await clickMenuItem(page, 'Delete');
    await tap(page.locator('.dialog .delete-chats'));
    assert(await page.locator('.dialog .delete-chats').getAttribute('aria-checked') === 'true', 'the box is not ticked');
    await tap(page.locator('.dialog').getByRole('button', { name: 'Delete' }));
    await page.waitForURL(/#\/projects$/);
    await page.locator('.toast', { hasText: 'Project deleted' }).waitFor();
    await until(() => page.evaluate((t) => ![...document.querySelectorAll('.sidebar .chat-row')].some((r) => r.textContent.includes(t)), chat.title), 'the chat to leave the sidebar');
    await until(async () => (await fetch(`${base}/api/projects/${weekend}`)).status === 404, 'the project to be deleted on the PC', 15000);
    assert((await fetch(`${base}/api/chats/${chat.id}`)).status === 404, 'its chat was kept');
  });

  await step(page, P, 'projects: a project that is gone', async () => {
    await openProject(page, tripId);
    await fetch(`${base}/api/projects/${tripId}?chats=keep`, { method: 'DELETE' });
    await page.evaluate(() => { location.hash = '#/new'; });
    await composer(page).waitFor();
    await page.evaluate((x) => { location.hash = x; }, `#/project/${tripId}`);
    await page.locator('.proj-gone', { hasText: "That project doesn't exist any more." }).waitFor();
    await shot(page, S, 'gone');
    await tap(page.locator('.proj-gone').getByRole('link', { name: 'Back to Projects' }));
    await page.waitForURL(/#\/projects$/);
  });

  await step(page, P, 'projects: the PC can\'t be reached (kept, greyed, Try again)', async () => {
    await openProject(page, HOUSE);
    await postJSON(base, '/__preview/drop-events?seconds=4');
    await page.locator('.proj-main .banner:not([hidden])').waitFor();
    await page.locator('.proj-stale', { hasText: 'This may be out of date.' }).waitFor();
    assert(await page.locator('.proj-layout.is-stale .proj-name', { hasText: 'House renovation' }).count() === 1, 'the page is not kept greyed');
    await shot(page, S, 'unreachable');
    await page.locator('.proj-stale').waitFor({ state: 'detached', timeout: 15000 });
  });

  await step(page, P, 'projects: a file dropped on a chat', async () => {
    await page.evaluate(() => { location.hash = '#/new'; });
    await composer(page).waitFor();
    await dropFiles(page, '.main', [{ name: 'Quarterly report.pdf', type: 'application/pdf', size: 40000, head: '%PDF-1.7\n' }]);
    await page.locator('.dialog h2', { hasText: 'Files go into projects' }).waitFor();
    assert(await page.locator('.dialog p').innerText() === 'Create a project with this file?', 'the question');
    await shot(page, S, 'file-on-chat');
    await tap(page.locator('.dialog').getByRole('button', { name: 'Create project' }));
    await page.waitForURL(/#\/project\/[a-f0-9]+$/);
    await page.locator('.proj-name', { hasText: 'Quarterly report' }).waitFor();
    const id = /#\/project\/([a-f0-9]+)/.exec(page.url())[1];
    await until(async () => (await api(base, 'GET', `/api/projects/${id}`)).files?.length === 1, 'the file to reach the PC', 10000);
  });

  await step(page, P, 'projects: hostile strings stay text', async () => {
    const { id } = await postJSON(base, '/__preview/hostile-project');
    await openList(page);
    await page.locator('.proj-card', { hasText: `Project ${HOSTILE_TAG}` }).waitFor();
    await openProject(page, id);
    if (phone) {
      await tap(page.locator('.proj-row', { hasText: 'Files' }));
      await page.locator('.full-sheet .file-name').first().waitFor();
    }
    await page.locator('.file-name', { hasText: `Notes ${HOSTILE_TAG}.txt` }).waitFor();
    const made = await page.evaluate(() => document.querySelectorAll('img[src="x"], [onerror]').length);
    assert(made === 0, `${made} element(s) made from outside strings`);
    await shot(page, S, 'hostile');
    if (phone) {
      await tap(page.getByRole('button', { name: 'Done', exact: true }));
      await page.locator('.full-sheet').waitFor({ state: 'detached' });
    }
    await fetch(`${base}/api/projects/${id}`, { method: 'DELETE' });
  });

  await step(page, P, 'projects: an old route falls back to a new chat', async () => {
    await page.evaluate(() => { location.hash = '#/folders/old-thing'; });
    await composer(page).waitFor();
    assert(/#\/folders\/old-thing$/.test(page.url()) && await page.locator('.main.is-empty').count() === 1, 'an unknown address is not a new chat');
    await postJSON(base, '/__preview/features?list=tools');
    await until(() => page.evaluate(() => document.querySelector('.projects-nav')?.hidden === true), 'the Projects row to go');
    await page.evaluate((x) => { location.hash = x; }, `#/project/${HOUSE}`);
    await page.waitForURL(/#\/new$/);
    await composer(page).waitFor();
    assert(await page.locator('.proj-main').count() === 0, 'a project page on a PC without projects');
    await postJSON(base, '/__preview/features?list=tools,projects');
    await until(() => page.evaluate(() => document.querySelector('.projects-nav')?.hidden === false), 'the Projects row to come back');
  });

  await step(page, P, 'projects: none at all, and the move dialog without projects', async () => {
    for (const p of await api(base, 'GET', '/api/projects')) await fetch(`${base}/api/projects/${p.id}?chats=keep`, { method: 'DELETE' });
    await page.reload();
    await composer(page).waitFor();
    await openList(page);
    await page.locator('.proj-empty', { hasText: 'A project keeps chats, instructions and files for one topic together.' }).getByRole('button', { name: 'New project' }).waitFor();
    assert(await page.locator('.proj-search').isHidden(), 'a search field without projects');
    await shot(page, S, 'none');
    await page.evaluate((id) => { location.hash = `#/chat/${id}`; }, chatId);
    await lastAssistant(page).waitFor();
    await tap(page.locator('.topbar .title-chevron'));
    await clickMenuItem(page, 'Move to project…');
    const rows = await page.locator('.move-dialog .move-row .menu-label').allInnerTexts();
    assert(rows.join('|') === 'New project…|No project', `move rows without projects: ${rows.join('|')}`);
    await shot(page, S, 'move-none');
    await page.keyboard.press('Escape');
  });

  if (con.errors.length) failures.push(`${P} projects: console errors: ${con.errors.join(' | ')}`);
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------
// Thinking: the level button next to the model button, its menu, a level per chat, the reason a
// model can't think, and the Retry of a reply that thought until it ran out of room.
// ---------------------------------------------------------------------------------------------

const QWEN36 = 'qwen3.6-35b-a3b-UD-Q4_K_XL';

/** The screen sizes of the thinking part: CI's, or others for a screenshot review. */
// ---------------------------------------------------------------------------------------------
// Architect 2.1: artifacts, the project chat and its threads, the library, memory
// ---------------------------------------------------------------------------------------------

async function v21Part(browser, base, P) {
  const phone = P === 'phone';
  const S = `${P}-v21`;
  const sizes = projectSizes();
  const ctx = await browser.newContext(phone ? sizes.phone : sizes.desktop);
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  con.allow.push(/Failed to load resource: the server responded with a status of (400|404|409)/);
  await page.goto(phone ? `${base}/?as=device#pair=${PAIR_CODE}` : `${base}/?as=pc`);
  await composer(page).waitFor({ timeout: 10000 });
  await page.waitForTimeout(500);
  const tip = page.getByRole('button', { name: 'Dismiss tip' });
  if (await tip.count()) await tip.click();
  const tap = (loc) => (phone ? loc.tap() : loc.click());
  const threads = async () => (await api(base, 'GET', `/api/projects/${HOUSE}`)).threads || [];

  await step(page, P, 'artifacts: a page the model writes opens beside the chat, with code, versions and a download', async () => {
    await sendMessage(page, 'Please make an artifact');
    await page.locator('.md-artifact .art-card').first().waitFor();
    await waitReplyDone(page, 30000);
    if (!(await page.locator('.art-panel').isVisible())) await tap(page.locator('.md-artifact .art-card').last());
    await page.locator('.art-panel .art-title').waitFor();
    const frame = page.locator('.art-panel iframe.art-frame');
    await frame.waitFor();
    const src = await frame.getAttribute('src');
    assert(/^\/api\/artifacts\/[a-f0-9]+\/versions\/1\/view$/.test(src || ''), `the preview comes from ${src}`);
    const sandbox = await frame.getAttribute('sandbox');
    assert(sandbox !== null && !/allow-same-origin/.test(sandbox), `the preview frame is not closed off: sandbox="${sandbox}"`);
    const res = await fetch(`${base}${src}`);
    const csp = res.headers.get('content-security-policy') || '';
    assert(csp.startsWith('sandbox allow-scripts;') && csp.includes("default-src 'none'"), `the preview's policy: ${csp}`);
    await shot(page, S, 'artifact');
    await tap(page.locator('.art-panel .art-tabs').getByRole('radio', { name: 'Code' }));
    await page.locator('.art-panel pre, .art-panel .art-editor').first().waitFor();
    const listed = (await api(base, 'GET', '/api/artifacts')).artifacts;
    assert(listed.length >= 1 && listed.every((a) => !('content' in a)), 'the list of artifacts');
    await page.keyboard.press('Escape');
    if (await page.locator('.art-panel').isVisible()) await tap(page.locator('.art-panel').getByRole('button', { name: 'Close' }).first());
    await page.locator('.art-panel').waitFor({ state: 'hidden' });
    assert(await page.locator('.md-artifact .art-card').count() >= 1, 'the card left the chat with the panel');
  });

  await step(page, P, 'threads: the project page shows the project chat, threads by what they need, and the library', async () => {
    await openProject(page, HOUSE);
    await page.locator('.th-card').first().waitFor();
    const groups = (await page.locator('.proj-threads .th-group').allInnerTexts()).map((t) => t.replace(/\s+/g, ' ').trim());
    assert(groups.join('|') === 'Needs you 2|Finished 2', `thread groups: ${groups.join('|')}`);
    const states = await page.locator('.th-card').evaluateAll((all) => all.map((c) => c.dataset.state));
    assert(states.join() === 'waiting,review,done,stopped' || states.slice().sort().join() === 'done,review,stopped,waiting', `thread states: ${states.join()}`);
    const waiting = page.locator('.th-card[data-state="waiting"]');
    assert((await waiting.locator('.th-question-text').innerText()).trim().length > 10, 'the waiting thread shows no question');
    assert(await waiting.locator('.th-answer').count() >= 2, 'the question offers no answers to click');
    await page.locator('.proj-pchat-link').waitFor();
    if (phone) {
      await page.locator('.proj-row', { hasText: 'Library' }).waitFor();
      await page.locator('.proj-row', { hasText: 'Project memory' }).waitFor();
      for (const sel of ['.th-card .th-more', '.th-new', '.proj-pchat-link']) {
        await page.locator(sel).first().scrollIntoViewIfNeeded();
        const size = await hitSize(page, sel);
        assert(size && size.h >= 40, `${sel} is ${size && `${size.w}x${size.h}`} to a finger`);
      }
    } else {
      await page.locator('.library-box .lib-row').first().waitFor();
      assert((await page.locator('.memory-box').innerText()).includes('Project memory'), 'no project memory box');
    }
    const fits = await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1);
    assert(fits, 'the project page is wider than the screen');
    await shot(page, S, 'project');
  });

  await step(page, P, 'threads: an answer picked with a button sets the waiting thread to work', async () => {
    const before = (await threads()).find((t) => t.thread.state === 'waiting');
    await tap(page.locator('.th-card[data-state="waiting"] .th-answer').first());
    await until(async () => {
      const t = (await threads()).find((x) => x.id === before.id);
      return t && t.thread.state !== 'waiting';
    }, 'the thread to leave "waiting"');
    await page.locator(`.th-card[data-id="${before.id}"]:not([data-state="waiting"])`).waitFor();
    // It works by itself from here: checklist steps get ticked, and it ends ready for review.
    await until(async () => (await threads()).find((x) => x.id === before.id).thread.state === 'review', 'the thread to finish', 40000);
    await page.locator(`.th-card[data-id="${before.id}"][data-state="review"]`).waitFor();
  });

  await step(page, P, 'threads: a message to the project chat starts threads that work one after another and report back', async () => {
    const had = (await threads()).length;
    const box = page.locator('.proj-composer .composer-input');
    await box.click();
    await box.fill('Plan the garden party for June');
    await tap(page.locator('.proj-composer button[type="submit"].send-btn'));
    await page.waitForURL(/#\/chat\/[a-f0-9]+$/);
    await page.locator('.thread-bar:not([hidden])').waitFor();
    assert(await page.locator('.thread-bar').getAttribute('data-kind') === 'project-chat', 'the project chat has no bar of its own');
    await until(async () => (await threads()).length === had + 2, 'two threads to be started');
    const live = (await threads()).filter((t) => ['working', 'queued'].includes(t.thread.state));
    assert(live.filter((t) => t.thread.state === 'working').length <= 1, 'two threads work at the same time');
    const pid = chatIdOf(page);
    await until(async () => (await api(base, 'GET', `/api/chats/${pid}`)).messages.some((m) => (m.steps || []).some((x) => x.kind === 'thread')),
      'the project chat to show that it started threads');
    await shot(page, S, 'project-chat');
    // Watch one of them work: its bar shows the state and the checklist.
    await tap(page.locator('.thread-bar a', { hasText: 'See threads' }));
    await page.waitForURL(new RegExp(`#/project/${HOUSE}$`));
    const card = page.locator('.th-card[data-state="working"], .th-card[data-state="queued"]').first();
    await card.waitFor();
    await shot(page, S, 'project-live');
    await tap(card.locator('.th-card-link'));
    await page.waitForURL(/#\/chat\/[a-f0-9]+$/);
    await page.locator('.thread-bar[data-kind="thread"] .th-pill').waitFor();
    await page.locator('.msg-note').first().waitFor();
    assert(await composer(page).getAttribute('placeholder') === 'Write to this thread', 'the composer of a thread');
    await page.locator('.thread-bar .th-steps .th-step').first().waitFor({ timeout: 30000 });
    await shot(page, S, 'thread');
    // Both end by themselves, and each tells the project chat, which answers.
    await until(async () => (await threads()).every((t) => !['working', 'queued'].includes(t.thread.state)), 'both threads to finish', 90000);
    const done = (await threads()).filter((t) => t.title.includes('garden party'));
    assert(done.length === 2 && done.every((t) => t.thread.state === 'review'), `the new threads ended as ${done.map((t) => t.thread.state).join()}`);
    const p = await api(base, 'GET', `/api/projects/${HOUSE}`);
    await until(async () => {
      const chat = await api(base, 'GET', `/api/chats/${p.chatId}`);
      return chat.messages.filter((m) => m.via === 'architect:report').length >= 2 && !chat.generating;
    }, 'both reports in the project chat', 30000);
    assert(await page.locator('.thread-bar .th-pill').getAttribute('data-state') === 'review', 'the open thread still shows as working');
    await tap(page.locator('.thread-bar .th-action[data-action="done"]'));
    await page.locator('.thread-bar .th-pill[data-state="done"]').waitFor();
  });

  await step(page, P, 'threads: New thread, stop, run again, delete', async () => {
    await openProject(page, HOUSE);
    await tap(page.locator('.th-new'));
    await page.locator('.thread-dialog').waitFor();
    assert(await page.getByRole('button', { name: 'Start thread' }).isDisabled(), '"Start thread" without a task');
    await page.locator('.thread-dialog .th-task-input').fill('Collect three quotes for a new front door');
    await page.locator('.thread-dialog input').fill('Front door quotes');
    await shot(page, S, 'new-thread');
    await tap(page.getByRole('button', { name: 'Start thread' }));
    await page.locator('.thread-dialog').waitFor({ state: 'detached' });
    const card = page.locator('.th-card', { hasText: 'Front door quotes' });
    await card.waitFor();
    const id = await card.getAttribute('data-id');
    await tap(card.locator('.th-more'));
    await clickMenuItem(page, 'Stop');
    await page.locator(`.th-card[data-id="${id}"][data-state="stopped"]`).waitFor();
    await tap(page.locator(`.th-card[data-id="${id}"] .th-more`));
    await clickMenuItem(page, 'Run again');
    await page.locator(`.th-card[data-id="${id}"]:not([data-state="stopped"])`).waitFor();
    await tap(page.locator(`.th-card[data-id="${id}"] .th-more`));
    await clickMenuItem(page, 'Delete');
    await tap(page.getByRole('button', { name: 'Delete', exact: true }).last());
    await page.locator(`.th-card[data-id="${id}"]`).waitFor({ state: 'detached' });
    assert(!(await threads()).some((t) => t.id === id), 'the deleted thread is still on the PC');
  });

  await step(page, P, 'library: what threads made opens from the project page', async () => {
    await openProject(page, HOUSE);
    if (phone) {
      await tap(page.locator('.proj-row', { hasText: 'Library' }));
      await page.locator('.full-sheet .lib-row').first().waitFor();
      await shot(page, S, 'library-sheet');
    }
    const rows = page.locator(phone ? '.full-sheet .lib-row' : '.library-box .lib-row');
    assert(await rows.count() >= 3, `the library lists ${await rows.count()} of what the threads made`);
    await tap(rows.first());
    await page.locator('.art-panel .art-title').waitFor();
    await shot(page, S, 'library-open');
    await page.keyboard.press('Escape');
    if (await page.locator('.art-panel').isVisible()) await tap(page.locator('.art-panel').getByRole('button', { name: 'Close' }).first());
    await page.locator('.art-panel').waitFor({ state: 'hidden' });
    if (phone && await page.locator('.full-sheet').count()) await tap(page.getByRole('button', { name: 'Done', exact: true }));
  });

  await step(page, P, 'memory: a project keeps notes that every thread wrote to, and you can edit them', async () => {
    await openProject(page, HOUSE);
    if (phone) await tap(page.locator('.proj-row', { hasText: 'Project memory' }));
    else await tap(page.locator('.memory-box button').first());
    await page.locator('.memory-dialog .mem-row:not(.is-skeleton)').first().waitFor();
    const memory = await api(base, 'GET', `/api/projects/${HOUSE}/memory`);
    assert(memory.notes.length >= 1 && memory.recent.length >= 1, 'the threads saved nothing to the project memory');
    await shot(page, S, 'project-memory');
    await tap(page.locator('.memory-dialog .mem-add'));
    await page.locator('.memory-dialog .mem-name').fill('Neighbours');
    await page.locator('.memory-dialog .mem-text').fill('The Smiths next door are away in July.');
    await tap(page.getByRole('button', { name: 'Add note' }));
    await until(async () => (await api(base, 'GET', `/api/projects/${HOUSE}/memory`)).notes.some((n) => n.name === 'Neighbours'), 'the note to be saved');
    assert(!(await api(base, 'GET', '/api/memory')).notes.some((n) => n.name === 'Neighbours'), "a project's note went into Architect's own memory");
    // (On a phone the window shows one pane at a time: the list is behind the open note.)
    await page.locator('.memory-dialog .mem-row', { hasText: 'Neighbours' }).waitFor({ state: 'attached' });
    await page.getByRole('button', { name: 'Save', exact: true }).waitFor();
    await page.keyboard.press('Escape');
    if (await page.locator('.memory-dialog').count()) await tap(page.locator('.memory-dialog').getByRole('button', { name: /^(Close|Done)$/ }).first());
    await page.locator('.memory-dialog').waitFor({ state: 'detached' });
  });

  await step(page, P, 'memory: Settings → Memory shows what Architect knows, with its switches', async () => {
    await page.evaluate(() => { location.hash = '#/settings/memory'; });
    await page.locator('.settings-page h1', { hasText: 'Memory' }).waitFor();
    await page.getByRole('button', { name: 'View and edit' }).waitFor();
    const text = await page.locator('.settings-page').innerText();
    for (const want of ['Remember across chats', 'Learn from chats', 'View and edit']) assert(text.includes(want), `Settings → Memory has no "${want}"`);
    await shot(page, S, 'settings-memory');
    await tap(page.getByRole('button', { name: 'View and edit' }));
    await page.locator('.memory-dialog .mem-row:not(.is-skeleton)').first().waitFor();
    await tap(page.locator('.memory-dialog .mem-row').first());
    await page.locator('.memory-dialog .mem-text').waitFor();
    const before = await until(() => page.locator('.memory-dialog .mem-text').inputValue(), 'the note to open with its text');
    await page.locator('.memory-dialog .mem-text').fill(`${before}\nLikes short answers.`);
    await tap(page.getByRole('button', { name: 'Save', exact: true }));
    await until(async () => JSON.stringify(await api(base, 'GET', '/api/memory')).includes('Likes short answers.') === false
      ? (await fetch(`${base}/api/memory/export`).then((r) => r.text())).includes('Likes short answers.') : true, 'the edit to be saved');
    await until(() => page.getByRole('button', { name: 'Save', exact: true }).isDisabled(), 'the window to know the note is saved');
    await shot(page, S, 'memory-note');
    await page.keyboard.press('Escape');
    if (await page.locator('.memory-dialog').count()) await tap(page.locator('.memory-dialog').getByRole('button', { name: /^(Close|Done)$/ }).first());
    await page.locator('.memory-dialog').waitFor({ state: 'detached' });
    // Switched off, it is not offered to the model and learns nothing.
    await page.getByRole('switch', { name: 'Remember across chats' }).click();
    await until(async () => (await (await fetch(`${base}/api/settings`)).json()).memory === false, 'the switch to be saved');
    await page.getByRole('switch', { name: 'Remember across chats' }).click();
    await until(async () => (await (await fetch(`${base}/api/settings`)).json()).memory === true, 'the switch to be saved again');
  });

  if (con.errors.length) failures.push(`${P} 2.1: console errors: ${con.errors.join(' | ')}`);
  await ctx.close();
}

function effortSizes() {
  const parse = (v) => (/^(\d+)x(\d+)$/.exec(v || '') || []).slice(1).map(Number);
  const [dw, dh] = parse(process.env.ARCHITECT_EFFORT_DESKTOP);
  const [pw, ph] = parse(process.env.ARCHITECT_EFFORT_PHONE);
  return {
    desktop: { viewport: { width: dw || 1440, height: dh || 900 }, deviceScaleFactor: 1 },
    phone: pw ? { ...devices['iPhone 15 Pro'], viewport: { width: pw, height: ph }, deviceScaleFactor: 1 } : { ...devices['iPhone 15 Pro'] },
  };
}

const effortBtn = (page) => page.locator('.composer .effort-btn');
const effortMenu = (page) => page.locator('.effort-menu');
const effortRows = (page) => page.locator('.effort-menu .effort-row');

async function effortPart(browser, base, P) {
  const phone = P.startsWith('phone');
  const sizes = effortSizes();
  const ctx = await browser.newContext(phone ? sizes.phone : sizes.desktop);
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  const S = `${P}-effort`;
  const tap = (loc) => (phone ? loc.tap() : loc.click());
  const api = async (method, urlPath) => (await fetch(`${base}${urlPath}`, { method })).json();
  const label = async () => (await effortBtn(page).innerText()).trim();
  async function openMenu() {
    await tap(effortBtn(page));
    await effortMenu(page).waitFor();
    await page.waitForTimeout(250);
  }
  async function closeMenu() {
    if (phone) await page.locator('.sheet-scrim').click({ position: { x: 10, y: 10 } });
    else await page.keyboard.press('Escape');
    await effortMenu(page).waitFor({ state: 'detached' });
  }
  async function pick(word) {
    await openMenu();
    await tap(effortRows(page).filter({ hasText: word }));
    await effortMenu(page).waitFor({ state: 'detached' });
  }
  const chatIdNow = () => page.evaluate(() => (/#\/chat\/([^/]+)/.exec(location.hash) || [])[1] || '');

  await selectModel(base, GEMMA);
  await page.goto(phone ? `${base}/?as=device#pair=${PAIR_CODE}` : `${base}/?as=pc`);
  await composer(page).waitFor({ timeout: 10000 });
  await page.waitForTimeout(500);
  const tip = page.getByRole('button', { name: 'Dismiss tip' });
  if (await tip.count()) await tip.click();

  await step(page, P, 'thinking: the button sits next to the model button and opens its menu', async () => {
    await effortBtn(page).waitFor();
    const order = await page.evaluate(() => {
      const btn = document.querySelector('.composer .effort-btn');
      return btn.nextElementSibling?.classList.contains('model-btn');
    });
    assert(order, 'the Thinking button is not right before the model button');
    assert(await label() === 'Auto', `a new chat starts at "${await label()}"`);
    assert(await effortBtn(page).getAttribute('aria-label') === 'Thinking: Auto. Change', 'the button has no spoken level');
    assert(await effortBtn(page).getAttribute('aria-haspopup') === 'menu', 'the button does not say it opens a menu');
    if (phone) {
      const hit = await hitSize(page, '.composer .effort-btn');
      assert(hit.w >= 44 && hit.h >= 44, `the Thinking button is ${hit.w}x${hit.h} to a finger`);
      await shot(page, S, 'button');
      await openMenu();
    } else {
      await shot(page, S, 'button');
      // Keyboard only: Enter opens the menu at the chosen level, arrows move, Enter picks.
      await effortBtn(page).focus();
      await page.keyboard.press('Enter');
      await effortMenu(page).waitFor();
      await page.waitForTimeout(250);
      assert(await focusIs(page, '.effort-menu [data-focus-key="effort-auto"]'), 'the menu did not open at the chosen level');
    }
    const words = await effortRows(page).locator('.tool-label').allInnerTexts();
    assert(words.join('|') === 'Auto|Off|Low|Medium|High', `the levels are ${words.join('|')}`);
    const text = await effortMenu(page).innerText();
    for (const want of ["The model's own setting", 'Answer straight away', 'Think hard', 'For this chat.']) {
      assert(text.includes(want), `the menu has no "${want}": ${text}`);
    }
    assert(await effortRows(page).first().getAttribute('role') === 'menuitemradio', 'a level is not a menu radio');
    assert(await effortRows(page).first().getAttribute('aria-checked') === 'true', 'Auto is not ticked');
    if (phone) {
      const rowH = await effortRows(page).first().evaluate((e) => e.getBoundingClientRect().height);
      assert(rowH >= 52, `a level is ${rowH} px high in the sheet`);
    }
    await shot(page, S, 'menu');
    if (phone) {
      await effortRows(page).filter({ hasText: 'Medium' }).tap();
    } else {
      for (let i = 0; i < 3; i++) await page.keyboard.press('ArrowDown');
      assert(await focusIs(page, '.effort-menu [data-focus-key="effort-medium"]'), 'Arrow Down did not reach "Medium"');
      await page.keyboard.press('Enter');
    }
    await effortMenu(page).waitFor({ state: 'detached' });
    if (!phone) assert(await focusIs(page, '.composer .effort-btn'), 'closing the menu did not give the keyboard back');
    await until(async () => await label() === 'Medium', 'the button to say Medium');
    assert(await effortBtn(page).evaluate((e) => e.classList.contains('is-set')), 'a chosen level does not stand out');
    await shot(page, S, 'medium');
  });

  await step(page, P, 'thinking: the level goes with the first message and stays with the chat', async () => {
    await sendMessage(page, 'hello');
    await page.waitForURL(/#\/chat\//);
    await waitReplyDone(page);
    const id = await chatIdNow();
    const chat = await api('GET', `/api/chats/${id}`);
    assert(chat.effort === 'medium', `the chat was made at ${chat.effort}`);
    assert(chat.messages.at(-1).reasoning, 'a reply at Medium did not think');
    assert(await label() === 'Medium', 'the button went back after sending');
    // Off in the open chat: saved on the PC at once.
    await pick('Off');
    await until(async () => (await api('GET', `/api/chats/${id}`)).effort === 'off', 'the PC to keep Off');
    assert(await label() === 'Off', 'the button does not say Off');
    // A new chat starts at Auto again; the old chat keeps its level.
    await newChat(page);
    assert(await label() === 'Auto', `a new chat starts at ${await label()}`);
    await page.evaluate((x) => { location.hash = `#/chat/${x}`; }, id);
    await lastAssistant(page).waitFor();
    await until(async () => await label() === 'Off', 'the chat to show its own level');
    await sendMessage(page, 'hello again');
    await waitReplyDone(page);
    const again = await api('GET', `/api/chats/${id}`);
    assert(!again.messages.at(-1).reasoning, 'a reply at Off thought');
  });

  await step(page, P, 'thinking: a model with fewer levels offers only those', async () => {
    await selectModel(base, QWEN36);
    await page.locator('.composer .model-btn', { hasText: 'Qwen 3.6' }).waitFor();
    await openMenu();
    const words = await effortRows(page).locator('.tool-label').allInnerTexts();
    assert(words.join('|') === 'Auto|Off|Low|High', `Qwen 3.6 offers ${words.join('|')}`);
    await shot(page, S, 'fewer-levels');
    await closeMenu();
  });

  await step(page, P, "thinking: a model that can't think says why and offers another model", async () => {
    await selectModel(base, LLAMA);
    await page.locator('.composer .model-btn', { hasText: 'Llama 3.3' }).waitFor();
    await until(() => effortBtn(page).evaluate((e) => e.getAttribute('aria-disabled') === 'true'), 'the button to grey');
    assert(await label() === '', 'the greyed button still shows a level');
    assert(/can't think/.test(await effortBtn(page).getAttribute('aria-label')), 'the greyed button does not say why');
    await shot(page, S, 'cannot-button');
    // Greyed with aria-disabled, not disabled: it still opens, to say why (Playwright needs force).
    await (phone ? effortBtn(page).tap({ force: true }) : effortBtn(page).click({ force: true }));
    await effortMenu(page).waitFor();
    await page.waitForTimeout(250);
    assert(await effortRows(page).count() === 0, 'levels are offered for a model that cannot think');
    const why = await page.locator('.effort-why').innerText();
    assert(why.includes("This model can't think before it answers.") && why.includes('Choose a model'), `the reason says: ${why}`);
    await shot(page, S, 'cannot-menu');
    await tap(page.locator('.effort-why').getByRole('button', { name: 'Choose a model' }));
    await page.locator('.model-picker .mp-row').first().waitFor();
    await tap(page.locator('.model-picker .mp-row', { hasText: 'Gemma 4 12B' }));
    await page.locator('.composer .model-btn', { hasText: 'Gemma 4 12B' }).waitFor({ timeout: 10000 });
    await until(async () => await label() === 'Off', 'the chat level to come back with a model that thinks', 10000);
  });

  await step(page, P, 'thinking: a reply that thought until it ran out of room offers less thinking', async () => {
    await pick('High');
    await sendMessage(page, 'think forever');
    const notice = lastAssistant(page).locator('.msg-notice');
    await notice.waitFor({ timeout: 20000 });
    const text = await notice.innerText();
    assert(/Try again with less thinking/.test(text), `the notice says: ${text}`);
    const lower = notice.locator('.msg-retry-effort');
    assert((await lower.innerText()).trim() === 'Retry with Medium thinking', `the button says ${await lower.innerText()}`);
    await shot(page, S, 'thought-too-long');
    await tap(lower);
    await until(async () => await label() === 'Medium', 'the chat to move to Medium');
    await lastAssistant(page).locator('.msg-notice').waitFor({ timeout: 20000 });
    const id = await chatIdNow();
    assert((await api('GET', `/api/chats/${id}`)).effort === 'medium', 'the PC did not keep Medium');
    assert(/Retry with Low thinking/.test(await lastAssistant(page).locator('.msg-notice').innerText()), 'Medium did not offer Low next');
  });

  await step(page, P, 'thinking: an older PC has no Thinking button', async () => {
    await postJSON(base, '/__preview/features?list=tools,projects');
    await until(() => effortBtn(page).evaluate((e) => e.hidden), 'the button to go', 8000);
    await postJSON(base, '/__preview/features?list=tools,projects,effort');
    await until(() => effortBtn(page).evaluate((e) => !e.hidden), 'the button to come back', 8000);
  });

  if (con.errors.length) failures.push(`${P} thinking: console errors: ${con.errors.join(' | ')}`);
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------
// The queue: messages typed while a reply is being written (docs/API.md, "Waiting messages")
// ---------------------------------------------------------------------------------------------

const queueTray = (page) => page.locator('.dock .queue');
const queueRows = (page) => page.locator('.dock .queue .queue-item');

async function queuePart(browser, base, P) {
  const phone = P.startsWith('phone');
  const sizes = effortSizes();
  const ctx = await browser.newContext(phone ? sizes.phone : sizes.desktop);
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  const S = `${P}-queue`;
  const tap = (loc) => (phone ? loc.tap() : loc.click());
  const chatIdNow = () => page.evaluate(() => (/#\/chat\/([^/]+)/.exec(location.hash) || [])[1] || '');
  const pcQueue = async () => ((await (await fetch(`${base}/api/chats/${await chatIdNow()}`)).json()).queue || []).map((q) => q.content);
  const userTexts = () => page.locator('.msg-user').allInnerTexts();
  async function queueText(text) {
    await composer(page).click();
    await composer(page).fill(text);
    const btn = page.locator('.composer .queue-btn');
    await btn.waitFor();
    if (phone) await tap(btn);
    else await page.keyboard.press('Enter');
    await until(async () => (await composer(page).inputValue()) === '', 'the message box to empty');
  }

  await selectModel(base, GEMMA);
  await page.goto(phone ? `${base}/?as=device#pair=${PAIR_CODE}` : `${base}/?as=pc`);
  await composer(page).waitFor({ timeout: 10000 });
  await page.waitForTimeout(500);
  const tip = page.getByRole('button', { name: 'Dismiss tip' });
  if (await tip.count()) await tip.click();

  await step(page, P, 'queue: a message typed while a reply is written waits above the message box', async () => {
    // (The new chat says which tools it wants, {} when no switch was touched: only then does the
    // PC apply "On in new chats", which an app from before 2.0 doesn't know about.)
    const created = page.waitForRequest((r) => r.method() === 'POST' && new URL(r.url()).pathname === '/api/chats');
    await sendMessage(page, 'Give me a long answer about gardening');
    const made = (await created).postDataJSON();
    assert(made.tools && typeof made.tools === 'object' && !Array.isArray(made.tools), `a new chat was made without "tools": ${JSON.stringify(made)}`);
    await page.locator('.send-btn.is-stop').waitFor();
    await page.waitForTimeout(400);
    assert(await page.locator('.composer .queue-btn').isHidden(), 'the queue button shows with an empty box');
    await composer(page).fill('Also, what about roses?');
    await page.locator('.composer .queue-btn').waitFor();
    assert(await page.locator('.send-btn.is-stop').isVisible(), 'Stop went away while typing');
    if (phone) {
      const hit = await hitSize(page, '.composer .queue-btn');
      assert(hit.w >= 44 && hit.h >= 44, `the queue button is ${hit.w}x${hit.h} to a finger`);
    }
    await composer(page).fill('');
    await queueText('Also, what about roses?');
    await queueTray(page).waitFor();
    assert((await queueRows(page).count()) === 1, 'the waiting message is not shown');
    const label = await page.locator('.queue-label').innerText();
    assert(/1 message waiting · goes out when this reply finishes/.test(label), `the line says: ${label}`);
    assert((await pcQueue()).join('|') === 'Also, what about roses?', 'the PC does not keep the message');
    await queueText('And tulips?');
    await until(async () => (await queueRows(page).count()) === 2, 'the second message to show');
    await shot(page, S, 'two-waiting');
  });

  await step(page, P, 'queue: a waiting message can be changed and removed', async () => {
    const second = queueRows(page).nth(1);
    if (phone) {
      // What a finger taps on is at least 44 px.
      const small = [];
      for (const [name, sel] of [['Send now', '.queue-send'], ['Edit', '.queue-actions .icon-btn[aria-label="Edit"]'], ['Remove', '.queue-actions .icon-btn[aria-label="Remove"]']]) {
        const hit = await hitSize(page, `.dock .queue ${sel}`);
        if (!hit || hit.w < 43.5 || hit.h < 43.5) small.push(`${name} ${hit ? `${hit.w}x${hit.h}` : 'not found'}`);
      }
      assert(!small.length, `too small to tap in the queue: ${small.join(', ')}`);
    }
    await tap(second.getByRole('button', { name: 'Edit' }));
    const area = page.locator('.queue-edit');
    await area.waitFor();
    await area.fill('And tulips in spring?');
    await shot(page, S, 'editing');
    if (phone) {
      // 16 px, or Safari on the iPhone zooms the page in when the box is tapped.
      const fs = await area.evaluate((e) => getComputedStyle(e).fontSize);
      assert(fs === '16px', `the edit box is ${fs} on a phone`);
      for (const name of ['Cancel', 'Save']) {
        const hit = await hitSize(page, `.queue-item.is-editing .btn:nth-of-type(${name === 'Cancel' ? 1 : 2})`);
        assert(hit && hit.h >= 43.5, `${name} is ${hit && `${hit.w}x${hit.h}`} to a finger`);
      }
      await tap(page.locator('.queue-item.is-editing').getByRole('button', { name: 'Save' }));
    } else await area.press('Enter');
    // (15 s: on GitHub's busy test machine this once took longer than 5 s, while a reply was being written.)
    await until(async () => (await pcQueue()).join('|') === 'Also, what about roses?|And tulips in spring?', 'the PC to keep the change', 15000);
    await until(async () => (await queueRows(page).nth(1).innerText()).includes('And tulips in spring?'), 'the row to show the change', 15000);
    if (!phone) {
      // The keyboard stays in the tray: on the row's Edit after Save; after Remove on the row
      // that is left.
      await until(() => focusIs(page, '.queue-item:nth-child(2) [data-act="edit"]'), 'the keyboard to come back to Edit after Save');
      await page.keyboard.press('Tab');
      assert(await focusIs(page, '.queue-item:nth-child(2) [data-act="remove"]'), 'Tab from Edit does not reach Remove');
      await page.keyboard.press('Enter');
    } else {
      await tap(queueRows(page).nth(1).getByRole('button', { name: 'Remove' }));
    }
    await until(async () => (await queueRows(page).count()) === 1, 'the row to go');
    assert((await pcQueue()).join('|') === 'Also, what about roses?', 'the PC still has the removed message');
    if (!phone) assert(await focusIs(page, '.queue-item:first-child [data-act="remove"]'), 'after Remove the keyboard did not move to the row that is left');
  });

  await step(page, P, 'queue: the waiting message goes out by itself when the reply finishes', async () => {
    await until(async () => (await userTexts()).some((t) => t.includes('Also, what about roses?')), 'the waiting message to be sent', 40000);
    await queueTray(page).waitFor({ state: 'hidden' });
    await page.locator('.send-btn.is-stop').waitFor({ timeout: 10000 });
    await waitReplyDone(page, 30000);
    assert(!(await lastAssistant(page).locator('.msg-stopped').count()), 'the first reply was stopped');
    await shot(page, S, 'sent-by-itself');
  });

  await step(page, P, 'queue: "Send now" stops the reply and sends that message at once', async () => {
    await sendMessage(page, 'Give me a long answer about soil');
    await page.locator('.send-btn.is-stop').waitFor();
    await page.waitForTimeout(600);
    await queueText('hello there');
    await queueRows(page).first().waitFor();
    if (phone) await tap(queueRows(page).first().getByRole('button', { name: 'Send now' }));
    else {
      await queueRows(page).first().getByRole('button', { name: 'Send now' }).focus();
      await page.keyboard.press('Enter');
    }
    await until(async () => (await userTexts()).some((t) => t.includes('hello there')), 'the message to be sent', 10000);
    await queueTray(page).waitFor({ state: 'hidden' });
    // The row went out: the keyboard goes on in the message box, not to the page.
    if (!phone) await until(() => focusIs(page, '.composer-input'), 'the keyboard to move to the message box after "Send now"');
    await waitReplyDone(page, 20000);
    const stopped = page.locator('.msg-assistant').nth(-2).locator('.msg-stopped');
    assert(await stopped.count(), 'the reply before it was not shown as stopped');
    await shot(page, S, 'sent-now');
  });

  await step(page, P, 'queue: after Stop the message waits until "Send now"', async () => {
    await sendMessage(page, 'Give me a long answer about compost');
    await page.locator('.send-btn.is-stop').waitFor();
    await page.waitForTimeout(600);
    await queueText('hi again');
    await tap(page.locator('.send-btn.is-stop'));
    await lastAssistant(page).locator('.msg-stopped').waitFor({ timeout: 5000 });
    await page.waitForTimeout(800);
    assert((await queueRows(page).count()) === 1, 'the waiting message went away after Stop');
    const label = await page.locator('.queue-label').innerText();
    assert(/not sent yet/.test(label), `the line says: ${label}`);
    assert(!(await userTexts()).some((t) => t.includes('hi again')), 'it was sent after Stop');
    await shot(page, S, 'held-after-stop');
    // Reloading keeps it: it lives on the PC.
    await page.reload();
    await queueRows(page).first().waitFor();
    await tap(queueRows(page).first().getByRole('button', { name: 'Send now' }));
    await until(async () => (await userTexts()).some((t) => t.includes('hi again')), 'the message to be sent', 10000);
    await waitReplyDone(page, 20000);
    assert(await queueTray(page).isHidden(), 'the tray stayed');
  });

  await step(page, P, 'queue: an older PC has no queue: typing during a reply only offers Stop', async () => {
    await postJSON(base, '/__preview/features?list=tools,projects,effort');
    await page.waitForTimeout(600);
    await sendMessage(page, 'Give me a long answer about weeds');
    await page.locator('.send-btn.is-stop').waitFor();
    await composer(page).fill('one more thing');
    await page.waitForTimeout(300);
    assert(await page.locator('.composer .queue-btn').isHidden(), 'the queue button shows for an older PC');
    await tap(page.locator('.send-btn.is-stop'));
    await waitReplyDone(page, 10000);
    await postJSON(base, '/__preview/features?list=tools,projects,effort,queue');
  });

  if (con.errors.length) failures.push(`${P} queue: console errors: ${con.errors.join(' | ')}`);
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------
// Voice typing (2.2): the microphone in the message box, its one-time download, a dictation with
// Chromium's fake microphone (a steady beep the preview "hears" as words), Settings → Voice
// ---------------------------------------------------------------------------------------------

async function voicePart(base, P) {
  const phone = P.startsWith('phone');
  const sizes = effortSizes();
  // A browser of its own: Chromium's fake microphone, allowed without asking.
  const browser = await chromium.launch({ args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    const ctx = await browser.newContext({ ...(phone ? sizes.phone : sizes.desktop), permissions: ['microphone'] });
    ctx.setDefaultTimeout(10000);
    const page = await ctx.newPage();
    const con = watchConsole(page, P);
    const S = `${P}-voice`;
    const tap = (loc) => (phone ? loc.tap() : loc.click());
    const mic = page.locator('.composer .mic-btn');
    const voiceNow = async () => (await (await fetch(`${base}/api/status`)).json()).voice;
    // A step that failed half way may leave a dictation open: end it so the next step can type.
    const noDictation = async () => {
      if (await page.locator('.composer .dictation-bar').isVisible()) {
        await page.locator('.dict-cancel').click();
        await page.locator('.composer .dictation-bar').waitFor({ state: 'hidden' });
      }
    };

    await selectModel(base, GEMMA);
    await page.goto(phone ? `${base}/?as=device#pair=${PAIR_CODE}` : `${base}/?as=pc`);
    await composer(page).waitFor({ timeout: 10000 });
    await page.waitForTimeout(500);
    const tip = page.getByRole('button', { name: 'Dismiss tip' });
    if (await tip.count()) await tip.click();

    await step(page, P, 'voice: the microphone asks once, then downloads with a ring of progress', async () => {
      await mic.waitFor();
      assert((await voiceNow()).state === 'missing', 'the preview did not start without voice typing');
      await tap(mic);
      const dlg = page.locator('.dialog[role="alertdialog"]');
      await dlg.waitFor();
      const text = await dlg.innerText();
      assert(/Set up voice typing\?/.test(text) && /about 1\.2 GB/.test(text) && /never leaves it/.test(text), `setup question: ${text}`);
      await shot(page, S, 'setup-question');
      await dlg.getByRole('button', { name: 'Download' }).click();
      await page.locator('.composer .mic-btn.is-installing .mic-ring:not([hidden])').waitFor();
      await shot(page, S, 'installing');
      // A press while it downloads only says how far it got.
      await tap(mic);
      await page.locator('.toast', { hasText: 'Getting voice typing ready' }).first().waitFor();
      await until(async () => (await voiceNow()).state === 'ready', 'the download to finish', 8000);
      await page.locator('.toast', { hasText: 'Voice typing is ready' }).first().waitFor();
      assert(await mic.evaluate((el) => !el.classList.contains('is-installing')), 'the progress ring stays');
    });

    await step(page, P, 'voice: words appear while talking, between what was typed', async () => {
      await composer(page).click();
      await composer(page).fill('Note: ');
      await tap(mic);
      await page.locator('.composer.is-dictating .dictation-bar').waitFor();
      assert(await page.locator('.composer .composer-bar').isHidden(), 'the buttons stay beside the dictation bar');
      assert(await composer(page).evaluate((el) => el.readOnly), 'the message box can be typed in while dictating');
      await until(async () => /^Note: Remind me/.test(await composer(page).inputValue()), 'live words in the message box', 8000);
      const live = await composer(page).inputValue();
      await until(async () => (await composer(page).inputValue()).length > live.length, 'the text to grow', 8000);
      const later = await composer(page).inputValue();
      assert(/^0:0[1-9]/.test(await page.locator('.dict-time').innerText()), 'the clock does not run');
      await shot(page, S, 'dictating');
      await tap(page.locator('.dict-done'));
      await page.locator('.composer .dictation-bar').waitFor({ state: 'hidden' });
      const kept = await composer(page).inputValue();
      assert(kept.startsWith('Note: Remind me to') && kept.length >= later.length, `text after ✓: "${kept}"`);
      assert(!(await composer(page).evaluate((el) => el.readOnly)), 'the message box stays read-only');
      assert((await voiceNow()).sessions === 0, 'the dictation was not closed on the PC');
      await shot(page, S, 'kept');
    });

    await step(page, P, 'voice: ✕ puts back what was there', async () => {
      await noDictation();
      await composer(page).fill('Keep this');
      await tap(mic);
      await until(async () => (await composer(page).inputValue()).length > 'Keep this'.length, 'live words', 8000);
      await tap(page.locator('.dict-cancel'));
      await page.locator('.composer .dictation-bar').waitFor({ state: 'hidden' });
      assert(await composer(page).inputValue() === 'Keep this', `after ✕: "${await composer(page).inputValue()}"`);
      await until(async () => (await voiceNow()).sessions === 0, 'the dictation to end on the PC');
    });

    await step(page, P, 'voice: the arrow keeps the words and sends them', async () => {
      await noDictation();
      await composer(page).fill('');
      await tap(mic);
      await until(async () => (await composer(page).inputValue()).split(' ').length >= 3, 'three words', 8000);
      const before = await page.locator('.msg-user').count();
      await tap(page.locator('.dict-send'));
      await until(async () => (await page.locator('.msg-user').count()) > before, 'the message to be sent', 8000);
      assert(/^Remind me/.test(await page.locator('.msg-user').last().innerText()), 'the spoken words were not sent');
      await waitReplyDone(page);
      assert(await composer(page).inputValue() === '', 'the message box is not empty after sending');
    });

    if (!phone) {
      await step(page, P, 'voice: Escape cancels and Enter keeps', async () => {
      await noDictation();
        await composer(page).fill('Hi');
        await mic.click();
        await page.locator('.composer .dictation-bar').waitFor();
        await page.waitForTimeout(800);
        await page.keyboard.press('Escape');
        await page.locator('.composer .dictation-bar').waitFor({ state: 'hidden' });
        assert(await composer(page).inputValue() === 'Hi', 'Escape did not cancel');
        await mic.click();
        await until(async () => (await composer(page).inputValue()).length > 3, 'live words', 8000);
        await page.keyboard.press('Enter');
        await page.locator('.composer .dictation-bar').waitFor({ state: 'hidden' });
        assert(/^Hi Remind/.test(await composer(page).inputValue()), `Enter did not keep: ${await composer(page).inputValue()}`);
        await composer(page).fill('');
      });
    }

    await step(page, P, 'voice: Settings → Voice', async () => {
      await noDictation();
      await page.goto(`${base}/#/settings/voice`);
      await page.locator('.settings-page h1', { hasText: 'Voice' }).waitFor();
      const text = await pageText(page);
      assert(/Ready/.test(text) && /never leaves it/.test(text), `page: ${text.slice(0, 300)}`);
      assert(/Quality/.test(text) && /Language/.test(text), 'quality or language is missing');
      // Where it runs and removing it are for the PC only.
      assert(/Runs on/.test(text) === !phone, `"Runs on" ${phone ? 'shows on a paired device' : 'is missing on the PC'}`);
      assert((await page.locator('.settings-page .btn-danger[aria-label="Remove voice typing"]').count() > 0) === !phone, 'Remove shows on the wrong device');
      await shot(page, S, 'settings');
      // Switching the microphone off hides it in the message box.
      await page.locator('.settings-page').getByRole('switch', { name: 'Microphone in the message box' }).click();
      await until(async () => (await voiceNow()).enabled === false, 'the setting to be saved');
      await page.goto(phone ? `${base}/#/` : `${base}/?as=pc#/`);
      await composer(page).waitFor();
      await page.waitForTimeout(500);
      assert(await mic.isHidden(), 'the microphone still shows when switched off');
      await fetch(`${base}/api/settings`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ voice: true }) });
    });

    assert(!con.errors.length, `console errors: ${con.errors.join(' | ')}`);
    await ctx.close();
  } finally {
    await browser.close();
  }
}

// ---------------------------------------------------------------------------------------------
// Architect 2.2: message actions (Copy, Edit with versions, Retry, thumbs up and down, Delete, Read aloud)
// ---------------------------------------------------------------------------------------------

async function actionsPart(browser, base, P) {
  const phone = P.startsWith('phone');
  const sizes = effortSizes();
  const ctx = await browser.newContext({ ...(phone ? sizes.phone : sizes.desktop), permissions: ['clipboard-read', 'clipboard-write'] });
  ctx.setDefaultTimeout(10000);
  const page = await ctx.newPage();
  const con = watchConsole(page, P);
  const S = `${P}-actions`;
  const tap = (loc) => (phone ? loc.tap() : loc.click());
  const chatIdNow = () => page.evaluate(() => (/#\/chat\/([^/]+)/.exec(location.hash) || [])[1] || '');
  const pcChat = async () => (await fetch(`${base}/api/chats/${await chatIdNow()}`)).json();
  const reactions = async () => (await fetch(`${base}/__preview/reactions`)).json();
  const spoken = async () => (await fetch(`${base}/__preview/spoken`)).json();
  const reply = () => lastAssistant(page);
  const userMsg = (i = 0) => page.locator('.msg-user').nth(i);
  const labels = (loc) => loc.evaluateAll((els) => els.filter((e) => e.getBoundingClientRect().width > 0).map((e) => e.getAttribute('aria-label')));
  // A mouse shows the actions of a message of yours on hover; a finger taps the message.
  const showUserActions = async (loc) => {
    if (phone) {
      if (!(await loc.evaluate((el) => el.classList.contains('show-actions')))) await loc.locator('.bubble').tap();
    } else {
      await loc.hover();
    }
  };
  const alert = page.locator('.dialog[role="alertdialog"]');

  await selectModel(base, GEMMA);
  await page.goto(phone ? `${base}/?as=device#pair=${PAIR_CODE}` : `${base}/?as=pc`);
  await composer(page).waitFor({ timeout: 10000 });
  await page.waitForTimeout(500);
  const tip = page.getByRole('button', { name: 'Dismiss tip' });
  if (await tip.count()) await tip.click();

  await step(page, P, 'actions: a reply has Copy, Read aloud, thumbs, Retry and Delete; your message Copy, Edit and Delete', async () => {
    await sendMessage(page, 'Say hello briefly');
    await waitReplyDone(page);
    await page.waitForTimeout(300);
    const theirs = await labels(reply().locator('.msg-actions button'));
    for (const want of ['Copy reply', 'Read aloud', 'Good reply', 'Bad reply', 'Retry', 'Delete reply']) assert(theirs.includes(want), `the reply has no "${want}": ${theirs.join(', ')}`);
    await showUserActions(userMsg());
    const mine = await labels(userMsg().locator('.msg-actions button'));
    assert(mine.join('|') === 'Copy message|Edit your message|Delete message', `your message: ${mine.join(', ')}`);
    if (phone) {
      for (const sel of ['.msg-user .msg-actions .icon-btn', '.msg-assistant .read-btn', '.msg-assistant .react-up', '.msg-assistant .react-down']) {
        const hit = await hitSize(page, sel);
        assert(hit && hit.w >= 43.5 && hit.h >= 43.5, `${sel} is ${hit ? `${hit.w}x${hit.h}` : 'missing'} to a finger`);
      }
    }
    await shot(page, S, 'reply');
  });

  await step(page, P, 'actions: Copy puts the text on the clipboard', async () => {
    const btn = reply().getByRole('button', { name: 'Copy reply' });
    await tap(btn);
    await until(async () => (await btn.getAttribute('data-tip')) === 'Copied', 'the check mark');
    if (!phone) {
      const text = await page.evaluate(() => navigator.clipboard.readText());
      const want = (await pcChat()).messages.at(-1).content;
      assert(text === want, `the clipboard has: ${text.slice(0, 80)}`);
    }
  });

  await step(page, P, 'actions: 👎 asks what went wrong, and Architect keeps the answer', async () => {
    const before = (await reactions()).length;
    await tap(reply().locator('.react-down'));
    const panel = page.locator('.feedback');
    await panel.waitFor();
    const text = await page.locator(phone ? '.sheet' : '.popover.feedback-pop').innerText();
    assert(/What went wrong\?/.test(text) && /Architect learns from this/.test(text), `the panel says: ${text}`);
    await shot(page, S, 'thumbs-down');
    const chip = panel.getByRole('button', { name: 'Too long' });
    await tap(chip);
    assert(await chip.getAttribute('aria-pressed') === 'true', 'the reason is not marked');
    await panel.locator('.fb-note').fill('Two sentences at most, please.');
    await tap(panel.locator('.btn-primary'));
    await panel.waitFor({ state: 'hidden' });
    await page.locator('.toast', { hasText: 'Architect will keep that in mind' }).first().waitFor();
    await until(async () => (await reactions()).length === before + 1, 'the 👎 to reach the PC');
    const all = await reactions();
    const r = all.at(-1);
    assert(r.value === 'down' && r.reasons?.join() === 'Too long' && r.note === 'Two sentences at most, please.', `the PC got ${JSON.stringify(r)}`);
    await until(async () => (await reply().locator('.react-down').getAttribute('aria-pressed')) === 'true', 'the thumb to show as given');
  });

  await step(page, P, 'actions: the same thumb takes it back; 👍 is saved at once and a note is optional', async () => {
    await tap(reply().locator('.react-down'));
    await until(async () => !(await pcChat()).messages.at(-1).reaction, 'the thumb to be taken back on the PC');
    await until(async () => (await reply().locator('.react-down').getAttribute('aria-pressed')) === 'false', 'the thumb to go');
    await tap(reply().locator('.react-up'));
    await page.locator('.feedback').waitFor();
    await until(async () => (await pcChat()).messages.at(-1).reaction?.value === 'up', 'the 👍 to be saved before any note');
    await shot(page, S, 'thumbs-up');
    await tap(page.locator('.feedback').getByRole('button', { name: 'Skip' }));
    await page.locator('.feedback').waitFor({ state: 'hidden' });
    await until(async () => (await reply().locator('.react-up').getAttribute('aria-pressed')) === 'true', 'the 👍 to show');
  });

  await step(page, P, 'actions: edit your message and send it again; the arrows go back to the first version', async () => {
    await showUserActions(userMsg());
    await tap(userMsg().getByRole('button', { name: 'Edit your message' }));
    const box = page.locator('.msg-edit-input');
    await box.waitFor();
    assert(await box.inputValue() === 'Say hello briefly', `the editor starts with: ${await box.inputValue()}`);
    await shot(page, S, 'editing');
    // Escape gives up without a change.
    await box.press('Escape');
    await page.locator('.msg-edit').waitFor({ state: 'hidden' });
    assert(await userMsg().locator('.bubble').innerText() === 'Say hello briefly', 'Escape changed the message');
    await showUserActions(userMsg());
    await tap(userMsg().getByRole('button', { name: 'Edit your message' }));
    await box.waitFor();
    await box.fill('Say hello in French');
    await tap(page.locator('.msg-edit').getByRole('button', { name: 'Send' }));
    await page.locator('.msg-edit').waitFor({ state: 'hidden' });
    await waitReplyDone(page);
    const nav = () => userMsg().locator('.msg-versions');
    await nav().waitFor();
    assert((await nav().innerText()).includes('2 / 2'), `the arrows say ${await nav().innerText()}`);
    assert(await userMsg().locator('.bubble').innerText() === 'Say hello in French', `the edited text is not shown: "${await userMsg().locator('.bubble').innerText()}"`);
    assert(await reply().locator('.react-up').getAttribute('aria-pressed') === 'false', 'the new reply has the old 👍');
    await shot(page, S, 'versions');
    await tap(nav().getByRole('button', { name: 'Previous version' }));
    await until(async () => (await userMsg().locator('.bubble').innerText()) === 'Say hello briefly', 'the first version to come back');
    assert((await nav().innerText()).includes('1 / 2'), `the arrows say ${await nav().innerText()}`);
    await until(async () => (await reply().locator('.react-up').getAttribute('aria-pressed')) === 'true', 'the first reply to come back with its 👍');
    await tap(nav().getByRole('button', { name: 'Next version' }));
    await until(async () => (await userMsg().locator('.bubble').innerText()) === 'Say hello in French', 'the second version to come back');
  });

  await step(page, P, 'actions: Retry keeps the earlier reply as a version', async () => {
    await tap(reply().getByRole('button', { name: 'Retry' }));
    await page.locator('.send-btn.is-stop').waitFor().catch(() => {});
    await waitReplyDone(page);
    const nav = () => reply().locator('.msg-versions');
    await nav().waitFor();
    assert((await nav().innerText()).includes('2 / 2'), `the reply's arrows say ${await nav().innerText()}`);
    await tap(nav().getByRole('button', { name: 'Previous version' }));
    await until(async () => (await nav().innerText()).includes('1 / 2'), 'the earlier reply to come back');
    const pc = await pcChat();
    assert(pc.messages.at(-1).versionCount === 2 && pc.messages.at(-1).version === 0, `the PC shows ${pc.messages.at(-1).version} of ${pc.messages.at(-1).versionCount}`);
  });

  await step(page, P, 'actions: Delete asks first; your message goes with its reply', async () => {
    await sendMessage(page, 'One more question');
    await waitReplyDone(page);
    const count = await page.locator('.msg-user').count();
    const last = userMsg(count - 1);
    await showUserActions(last);
    await tap(last.getByRole('button', { name: 'Delete message' }));
    await alert.waitFor();
    const text = await alert.innerText();
    assert(text.includes('Delete this message?') && text.includes('Your message and Architect’s reply to it are deleted'), `the question: ${text}`);
    await shot(page, S, 'delete-question');
    await alert.getByRole('button', { name: 'Delete' }).click();
    await until(async () => (await page.locator('.msg-user').count()) === count - 1, 'the message to go');
    const pc = await pcChat();
    assert(!pc.messages.some((m) => m.content === 'One more question'), 'the PC still has the message');
    assert(pc.messages.length === 2, `the PC has ${pc.messages.length} messages left`);
  });

  await step(page, P, 'actions: Read aloud asks once to download Architect’s voice, then reads the reply', async () => {
    await tap(reply().getByRole('button', { name: 'Read aloud' }));
    await alert.waitFor();
    const text = await alert.innerText();
    assert(/Hear replies read aloud\?/.test(text) && /334 MB/.test(text), `the question: ${text}`);
    await alert.getByRole('button', { name: 'Download' }).click();
    await until(async () => (await (await fetch(`${base}/api/status`)).json()).speech.state === 'ready', 'Architect’s voice to download', 8000);
    const before = (await spoken()).length;
    await tap(reply().getByRole('button', { name: 'Read aloud' }));
    await until(async () => (await spoken()).length > before, 'the reply to be said');
    const said = (await spoken()).slice(before);
    const content = (await pcChat()).messages.at(-1).content;
    assert(said.every((s) => content.includes(s.text)), `Architect said: ${JSON.stringify(said)}`);
    // While it reads, the button stops it.
    await until(async () => (await reply().locator('.read-btn').getAttribute('aria-pressed')) === 'false', 'the reading to end', 8000);
  });

  await step(page, P, 'actions: in a thread Architect works in by itself, replies can be copied and rated but not changed', async () => {
    const list = await (await fetch(`${base}/api/chats`)).json();
    const thread = list.find((c) => c.kind === 'thread' && c.title === 'Plan the attic insulation');
    assert(thread, 'the preview has no thread');
    await page.goto(`${base}/${phone ? '' : '?as=pc'}#/chat/${thread.id}`);
    await lastAssistant(page).waitFor();
    await page.waitForTimeout(400);
    const theirs = await labels(lastAssistant(page).locator('.msg-actions button'));
    assert(theirs.includes('Good reply') && theirs.includes('Copy reply') && !theirs.includes('Delete reply'), `a thread's reply: ${theirs.join(', ')}`);
    assert(await page.locator('.msg-user .msg-actions').count() === 0, 'the task Architect was given has actions');
  });

  assert(!con.errors.length, `console errors: ${con.errors.join(' | ')}`);
  await ctx.close();
}

// ---------------------------------------------------------------------------------------------
// Architect 2.2: voice conversations, with a microphone the test makes talk
// ---------------------------------------------------------------------------------------------

/** (Page script.) getUserMedia gives a 220 Hz tone that window.__voice(true|false) turns on and off. */
function fakeMicrophone() {
  const md = navigator.mediaDevices;
  if (!md) return;
  md.getUserMedia = async () => {
    const ac = new AudioContext();
    const osc = ac.createOscillator();
    osc.frequency.value = 220;
    const gain = ac.createGain();
    gain.gain.value = 0;
    const out = ac.createMediaStreamDestination();
    osc.connect(gain);
    gain.connect(out);
    osc.start();
    window.__voice = (on) => { gain.gain.value = on ? 0.5 : 0; };
    return out.stream;
  };
}

/** (Page script.) Every state of the conversation panel, in order: window.__talkStates. */
function recordTalkStates() {
  window.__talkStates = [];
  const note = () => {
    const el = document.querySelector('.talk');
    const s = !el || el.hidden ? 'closed' : el.dataset.state || '';
    if (window.__talkStates[window.__talkStates.length - 1] !== s) window.__talkStates.push(s);
  };
  new MutationObserver(note).observe(document.body, { subtree: true, attributes: true, attributeFilter: ['data-state', 'hidden'] });
}

/** Do the states go through ``order`` (other states may come between)? */
function wentThrough(states, order) {
  let at = 0;
  for (const s of states) if (s === order[at]) at += 1;
  return at === order.length;
}

async function talkPart(base, P) {
  const phone = P.startsWith('phone');
  const sizes = effortSizes();
  // A browser of its own: the test talks to Architect, it doesn't press anything first for sound.
  const browser = await chromium.launch({ args: ['--autoplay-policy=no-user-gesture-required'] });
  try {
    const ctx = await browser.newContext({ ...(phone ? sizes.phone : sizes.desktop), permissions: ['microphone'] });
    ctx.setDefaultTimeout(10000);
    await ctx.addInitScript(fakeMicrophone);
    const page = await ctx.newPage();
    const con = watchConsole(page, P);
    const S = `${P}-talk`;
    const tap = (loc) => (phone ? loc.tap() : loc.click());
    const talkBtn = page.locator('.composer .talk-start');
    const panel = page.locator('.talk');
    const chatIdNow = () => page.evaluate(() => (/#\/chat\/([^/]+)/.exec(location.hash) || [])[1] || '');
    const pcChat = async () => (await fetch(`${base}/api/chats/${await chatIdNow()}`)).json();
    const status = async () => (await fetch(`${base}/api/status`)).json();
    const spoken = async () => (await fetch(`${base}/__preview/spoken`)).json();
    const states = () => page.evaluate(() => window.__talkStates.slice());
    const resetStates = () => page.evaluate(() => { window.__talkStates = []; });
    const say = async (ms) => {
      await page.evaluate(() => window.__voice(true));
      await page.waitForTimeout(ms);
      await page.evaluate(() => window.__voice(false));
    };
    const phaseNow = () => panel.getAttribute('data-state');
    const waitPhase = (want, timeout = 10000) => until(async () => (await phaseNow()) === want, `the conversation to be "${want}"`, timeout);
    const spokenMessages = async () => (await pcChat()).messages.filter((m) => m.role === 'user' && m.spoken === true);

    await selectModel(base, GEMMA);
    await page.goto(phone ? `${base}/?as=device#pair=${PAIR_CODE}` : `${base}/?as=pc`);
    await composer(page).waitFor({ timeout: 10000 });
    await page.waitForTimeout(500);
    const tip = page.getByRole('button', { name: 'Dismiss tip' });
    if (await tip.count()) await tip.click();
    await page.evaluate(recordTalkStates);

    await step(page, P, 'talk: the sound-wave button takes Send’s place and asks once to download what it needs', async () => {
      await talkBtn.waitFor();
      assert(await page.locator(SEND).isHidden(), 'Send shows with an empty box');
      await composer(page).fill('typed');
      assert(await talkBtn.isHidden() && await page.locator(SEND).isVisible(), 'typed words do not bring Send back');
      await composer(page).fill('');
      await talkBtn.waitFor();
      const st = await status();
      assert(st.voice.state === 'missing' && st.speech.state === 'missing', 'the preview did not start without voices');
      await tap(talkBtn);
      const dlg = page.locator('.dialog[role="alertdialog"]');
      await dlg.waitFor();
      const text = await dlg.innerText();
      assert(/Set up voice conversations\?/.test(text) && /voice typing \(about 1\.2 GB\) and Architect’s voice \(about 334 MB\)/.test(text), `setup question: ${text}`);
      await shot(page, S, 'setup-question');
      await dlg.getByRole('button', { name: 'Download' }).click();
      await page.locator('.composer .talk-start.is-installing .mic-ring:not([hidden])').waitFor();
      await shot(page, S, 'installing');
      // A press while it downloads only says how far it got.
      await tap(talkBtn);
      await page.locator('.toast', { hasText: 'Getting voice conversations ready' }).first().waitFor();
      await until(async () => { const s = await status(); return s.voice.state === 'ready' && s.speech.state === 'ready'; }, 'both downloads to finish', 12000);
      await page.locator('.toast', { hasText: 'Voice conversations are ready' }).first().waitFor();
    });

    await step(page, P, 'talk: hands-free: talk, pause, and Architect answers aloud, then listens again', async () => {
      await resetStates();
      const before = (await spoken()).length;
      await tap(talkBtn);
      await waitPhase('listening');
      assert(await composer(page).isHidden(), 'the message box still shows');
      assert((await panel.innerText()).includes('Talk whenever you like'), `the panel says: ${await panel.innerText()}`);
      if (phone) {
        for (const sel of ['.talk .talk-mute', '.talk .talk-end', '.talk .talk-orb']) {
          const hit = await hitSize(page, sel);
          assert(hit && hit.w >= 43.5 && hit.h >= 43.5, `${sel} is ${hit ? `${hit.w}x${hit.h}` : 'missing'} to a finger`);
        }
      }
      await shot(page, S, 'listening');
      await say(1600);
      await until(async () => (await states()).includes('speaking'), 'Architect to start speaking', 15000);
      await shot(page, S, 'speaking');
      await waitPhase('listening', 40000);
      const seen = await states();
      assert(wentThrough(seen, ['listening', 'hearing', 'writing', 'thinking', 'speaking', 'listening']), `the conversation went ${seen.join(' → ')}`);
      const mine = await spokenMessages();
      assert(mine.length === 1 && /^Remind me to water/.test(mine[0].content), `the spoken message: ${JSON.stringify(mine)}`);
      const said = (await spoken()).slice(before);
      const answer = (await pcChat()).messages.at(-1).content;
      assert(said.length >= 3 && said.every((s) => answer.includes(s.text) && s.language === 'en'), `Architect said: ${JSON.stringify(said.slice(0, 3))}`);
      assert(!said.some((s) => /def greet|```/.test(s.text)), 'code was read aloud');
    });

    await step(page, P, 'talk: talking while Architect speaks stops it and starts your turn', async () => {
      await resetStates();
      // Each sentence takes a while to say, so there is time to talk over the reply.
      await postJSON(base, '/__preview/delay?what=speech&seconds=0.6');
      const asked = (await spokenMessages()).length;
      await say(1600);
      await waitPhase('speaking', 20000);
      const before = (await spoken()).length;
      await page.waitForTimeout(400);
      await say(1200); // over Architect's voice
      const seen = await states();
      assert(wentThrough(seen, ['speaking', 'hearing']), `Architect was not interrupted: ${seen.join(' → ')}`);
      const cut = (await spoken()).length - before;
      assert(cut <= 5, `Architect went on asking for sentences (${cut}) after it was interrupted`);
      await postJSON(base, '/__preview/delay?what=speech&seconds=0');
      await until(async () => (await spokenMessages()).length === asked + 2, 'the words said over Architect to be sent', 10000);
      await waitPhase('listening', 40000);
    });

    await step(page, P, 'talk: the microphone can be paused', async () => {
      const mute = panel.locator('.talk-mute');
      await tap(mute);
      await waitPhase('paused');
      assert(await mute.getAttribute('aria-pressed') === 'true', 'the button does not show the pause');
      assert((await panel.innerText()).includes('The microphone is off'), `the panel says: ${await panel.innerText()}`);
      const asked = (await spokenMessages()).length;
      await say(1200);
      await page.waitForTimeout(1800);
      assert((await spokenMessages()).length === asked, 'a paused microphone still heard words');
      await shot(page, S, 'paused');
      await tap(mute);
      await waitPhase('listening');
    });

    await step(page, P, 'talk: Esc (or ✕) ends the conversation and the message box comes back', async () => {
      if (phone) await tap(panel.locator('.talk-end'));
      else await page.keyboard.press('Escape');
      await panel.waitFor({ state: 'hidden' });
      await composer(page).waitFor();
      assert(await talkBtn.isVisible(), 'the sound-wave button is gone');
    });

    await step(page, P, 'talk: hold to talk', async () => {
      // Settings → Voice → Taking turns.
      await page.evaluate(() => { location.hash = '#/settings/voice'; });
      await page.locator('.settings-page h1', { hasText: 'Voice' }).waitFor();
      await tap(page.locator('.settings-page [role="radiogroup"][aria-label="Taking turns"]').getByRole('radio', { name: 'Hold to talk' }));
      await until(async () => (await (await fetch(`${base}/api/settings`)).json()).talkMode === 'push', 'the setting to be saved');
      if (phone) await tap(page.locator('.settings').getByRole('button', { name: 'Done' }));
      else await page.keyboard.press('Escape');
      await page.locator('.settings').waitFor({ state: 'hidden' });
      await composer(page).waitFor();
      await resetStates();
      const asked = (await spokenMessages()).length;
      await tap(talkBtn);
      await waitPhase('listening');
      assert((await panel.innerText()).includes('Hold the button'), `the panel says: ${await panel.innerText()}`);
      // Talking without holding the button is not a turn.
      await say(1000);
      await page.waitForTimeout(1600);
      assert((await spokenMessages()).length === asked, 'words were sent without holding the button');
      const orb = panel.locator('.talk-orb');
      const box = await orb.boundingBox();
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await page.mouse.down();
      await page.evaluate(() => window.__voice(true));
      await page.waitForTimeout(1200);
      await page.evaluate(() => window.__voice(false));
      await page.mouse.up();
      await until(async () => (await spokenMessages()).length === asked + 1, 'the held turn to be sent', 10000);
      await waitPhase('listening', 40000);
      if (!phone) {
        // Space works like the button.
        await page.keyboard.down('Space');
        await page.evaluate(() => window.__voice(true));
        await page.waitForTimeout(1000);
        await page.evaluate(() => window.__voice(false));
        await page.keyboard.up('Space');
        await until(async () => (await spokenMessages()).length === asked + 2, 'the turn held with Space to be sent', 10000);
        await waitPhase('listening', 40000);
      }
      await shot(page, S, 'hold');
      if (phone) await tap(panel.locator('.talk-end'));
      else await page.keyboard.press('Escape');
      await panel.waitFor({ state: 'hidden' });
    });

    await step(page, P, 'talk: Settings → Voice: Architect’s voices, a sample of each, speed and turns', async () => {
      await page.goto(`${base}/${phone ? '' : '?as=pc'}#/settings/voice`);
      await page.locator('.settings-page h1', { hasText: 'Voice' }).waitFor();
      const text = await pageText(page);
      for (const want of ['Voice conversations', 'Taking turns', 'Interrupt by talking', 'Architect’s voice', 'Speed', 'Voice typing']) assert(text.includes(want), `"${want}" is missing`);
      assert((await page.locator('.settings-page .btn-danger', { hasText: 'Remove' }).count() === 2) === !phone, 'Remove shows on the wrong device');
      const before = (await spoken()).length;
      const emma = page.getByRole('radio', { name: /Emma/ });
      await tap(emma);
      assert(await emma.getAttribute('aria-checked') === 'true', 'the voice is not chosen');
      await until(async () => (await (await fetch(`${base}/api/settings`)).json()).speakVoice === 'bf_emma', 'the voice to be saved');
      await until(async () => (await spoken()).length > before, 'a sample of the voice');
      const sample = (await spoken()).at(-1);
      assert(sample.voice === 'bf_emma' && /This is how I sound/.test(sample.text), `the sample: ${JSON.stringify(sample)}`);
      await shot(page, S, 'settings');
      await page.locator('.settings-page [role="radiogroup"][aria-label="Speed"]').getByRole('radio', { name: 'Natural' }).click();
      await until(async () => (await (await fetch(`${base}/api/settings`)).json()).speakSpeed === 'natural', 'the speed to be saved');
    });

    assert(!con.errors.length, `console errors: ${con.errors.join(' | ')}`);
    await ctx.close();
  } finally {
    await browser.close();
  }
}

async function main() {
  fs.mkdirSync(SHOTS, { recursive: true });
  for (const f of fs.readdirSync(SHOTS)) if (/^(desktop|phone|phone-webkit|paired|real|screen)-.*\.png$/.test(f)) fs.unlinkSync(path.join(SHOTS, f));
  const python = findPython();
  const only = (process.env.ARCHITECT_SMOKE_ONLY || '').split(',').map((x) => x.trim()).filter(Boolean);
  const wanted = (name) => !only.length || only.includes(name);
  const preview = (flags) => startPreview(python, flags);
  const browser = await chromium.launch();
  try {
    if (wanted('setup')) {
      log('Desktop (1440x900): pairing and first run');
      await desktopSetup(browser, await preview(['--unauth', '--first-run'])); // this PC with "Require pairing on this PC" on
      log('Desktop (1440x900): first run with models that are already on the PC');
      await setupOwnModels(browser, preview);
      await settingsBrowse(browser, await preview([]));
    }
    if (wanted('elsewhere')) {
      log('Desktop (1440x900): first run finished elsewhere');
      await setupFinishedElsewhere(browser, await preview(['--first-run']));
    }
    let appBase = '';
    if (wanted('app') || wanted('paired')) appBase = await preview([]);
    if (wanted('app')) {
      log('Desktop (1440x900): app');
      await desktopApp(browser, appBase);
      await narrowWindow(browser, appBase);
    }
    if (wanted('behaviour')) {
      log('Desktop (1440x900): slow answers, lost connections, a second device');
      await desktopBehaviour(browser, await preview([]));
    }
    if (wanted('reveal')) {
      log('Desktop (1440x900): a reply being written');
      await replyReveal(browser, await preview([]));
    }
    if (wanted('conflict')) {
      log('Desktop (1440x900): the Tailscale address is already in use');
      await remoteConflict(browser, await preview([]));
    }
    if (wanted('updates')) {
      log('Desktop (1440x900): Architect updates itself');
      await appUpdates(browser, await preview([]));
    }
    if (wanted('problems')) {
      log('Desktop (1440x900): first run with problems');
      await setupProblems(browser, await preview(['--first-run']));
    }
    if (wanted('paired')) {
      log('Desktop (1440x900): paired device');
      await pairedSetup(browser, await preview(['--remote', '--first-run']));
      await desktopPaired(browser, appBase);
    }
    if (wanted('phone')) {
      log('Phone (iPhone 15 Pro)');
      await phoneSetup(browser, await preview(['--remote', '--first-run']), 'Chromium');
      await phone(browser, await preview(['--remote'])); // the phone is a paired device
      // Safari's engine, when Playwright has it: what an iPhone really runs.
      if (fs.existsSync(webkit.executablePath())) {
        log('Phone (iPhone 15 Pro, WebKit)');
        const safari = await webkit.launch();
        try {
          await phoneSetup(safari, await preview(['--remote', '--first-run']), 'WebKit');
          await phone(safari, await preview(['--remote']), 'phone-webkit');
        } finally {
          await safari.close();
        }
      } else {
        log('  (WebKit is not installed: the phone part ran in Chromium only. "npx playwright install webkit" adds it.)');
      }
    }
    if (wanted('tools')) {
      log('Tools (desktop and paired phone): the "+" menu, web search replies, Settings → Tools');
      await tools(browser, await preview([]), 'desktop');
      await tools(browser, await preview([]), 'phone');
    }
    if (wanted('projects')) {
      log('Projects (desktop and paired phone): both pages in every state, uploads, moving and deleting');
      await projectsPart(browser, await preview([]), 'desktop');
      await projectsPart(browser, await preview([]), 'phone');
    }
    if (wanted('v21')) {
      log('Architect 2.1 (desktop and paired phone): artifacts, the project chat and threads, the library, memory');
      await v21Part(browser, await preview([]), 'desktop');
      await v21Part(browser, await preview([]), 'phone');
    }
    if (wanted('effort')) {
      log('Thinking (desktop and paired phone): the level button, its menu, a level per chat');
      await effortPart(browser, await preview([]), 'desktop');
      await effortPart(browser, await preview([]), 'phone');
    }
    if (wanted('queue')) {
      log('Queue (desktop and paired phone): messages typed while a reply is written, Send now');
      await queuePart(browser, await preview([]), 'desktop');
      await queuePart(browser, await preview([]), 'phone');
    }
    if (wanted('voice')) {
      log('Voice typing (desktop and paired phone): the microphone, its download, a dictation, Settings → Voice');
      await voicePart(await preview([]), 'desktop');
      await voicePart(await preview([]), 'phone');
    }
    if (wanted('actions')) {
      log('Message actions (desktop and paired phone): Copy, Edit and its versions, Retry, thumbs up and down, Delete, Read aloud');
      await actionsPart(browser, await preview([]), 'desktop');
      await actionsPart(browser, await preview([]), 'phone');
    }
    if (wanted('talk')) {
      log('Voice conversations (desktop and paired phone): the download, hands-free turns, interrupting, pause, hold to talk, Settings → Voice');
      await talkPart(await preview([]), 'desktop');
      await talkPart(await preview([]), 'phone');
    }
    if (wanted('screen')) {
      log('Screen control (the PC\'s app window and a paired device, desktop and phone): Settings, the switch, a run');
      await screenPC(browser, await preview([]), 'screen-desktop');
      await screenPC(browser, await preview([]), 'screen-phone');
      await screenPaired(browser, await preview([]), 'screen-paired-desktop');
      await screenPaired(browser, await preview([]), 'screen-paired-phone');
    }
    if (wanted('real')) {
      log('Desktop (1440x900): the real gateway with a stand-in for llama.cpp');
      await realGateway(browser, python);
      log('Screen control in the real app with a drawn stand-in for the desktop');
      await realScreen(browser, python);
    }
  } finally {
    await browser.close();
  }
  log(`\n${passed} passed, ${failures.length} failed. Screenshots: ${SHOTS}`);
  if (failures.length) {
    for (const f of failures) log(`  - ${f}`);
    process.exitCode = 1;
  }
}

try {
  await main();
} catch (err) {
  console.error(err);
  process.exitCode = 1;
} finally {
  for (const p of servers) p.kill();
}
