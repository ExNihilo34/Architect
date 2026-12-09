// Unit tests for architect/web/assets/ui/screenstate.js: what the page says about screen control
// (design 1.4): the reasons under the "+" menu's row, whether a chat is switched on, the cover and
// the banner during a run, the screenshots' addresses and the Settings lines.   node --test tests/web/
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  T, contextLine, hasScreen, screenStatus, rememberAppWindow, isAppWindow, screenArmed, whyOff, hasWebSources, screenReason,
  screenRunning, coverShown, bannerShown, shotUrl, secondsLine, honestNote,
} from '../../architect/web/assets/ui/screenstate.js';
import { state } from '../../architect/web/assets/ui/store.js';

const PC = { authenticated: true, local: true };
const PHONE = { authenticated: true, local: false, device: { id: 'd3v1ce00', name: "Alex's iPhone" } };
const ready = (over = {}) => ({ enabled: true, available: '', checked: true, model: 'pass', active: false, chatId: '', action: 0,
  maxActions: 15, state: '', phase: '', seconds: 0, ask: '', armed: [], ...over });
const status = (screen = ready(), model = {}) => ({
  features: ['tools', 'projects', 'screen'], screen,
  model: { id: 'qwen', name: 'Qwen 3.6 27B', state: 'loaded', vision: true, tools: true, contextSize: 32768, ...model },
});
const chat = (over = {}) => ({ id: 'c0ffee01', messages: [], tools: { web: false }, ...over });

function reset({ auth = PC, st = status(), open = chat(), draft = null } = {}) {
  state.auth = auth;
  state.status = st;
  state.chat = open;
  state.draftTools = draft;
}

const fakeStorage = () => {
  const m = new Map();
  return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: (k) => m.delete(k) };
};

test('a PC without "screen" in its features has none of it', () => {
  reset({ st: { features: ['tools'], screen: ready() } });
  assert.equal(hasScreen(), false);
  assert.equal(screenStatus(), null);
  assert.equal(screenReason(), null);
  assert.equal(screenRunning({ features: ['tools'], screen: ready({ active: true }) }), false);
  assert.equal(hasScreen({}), false);
  assert.equal(screenStatus({ features: ['screen'], screen: [] }), null);
});

test('the app window is told by ?w=app and remembered for the window', () => {
  globalThis.sessionStorage = fakeStorage();
  try {
    assert.equal(isAppWindow(''), false);
    assert.equal(rememberAppWindow('?x=1'), false);
    assert.equal(rememberAppWindow('?x=1&w=app'), true);
    assert.equal(isAppWindow(''), true, 'kept after the address lost its query');
    globalThis.sessionStorage = fakeStorage();
    assert.equal(isAppWindow('?w=browser'), false);
  } finally {
    delete globalThis.sessionStorage;
  }
  assert.equal(isAppWindow('?w=app'), true, 'no storage: the address alone');
});

test('the reasons under the row, in the PC\'s own order', () => {
  const why = (screen, model = {}, open = chat(), appWindow = true) => {
    reset({ st: status(ready(screen), model), open });
    return screenReason(open, { appWindow })?.text ?? null;
  };
  assert.equal(why({}), null);
  assert.equal(why({ enabled: false, checked: false }), T.off);
  assert.equal(T.off, 'Off. Turn it on in Settings → Tools.');
  assert.equal(why({ checked: false }), 'Check this PC first: Settings → Tools.');
  assert.equal(why({}, {}, chat(), false), 'Screen control works from the Architect app window. Open it from the tray icon.');
  assert.equal(why({}, { vision: false }), 'Screen control needs a model that can see pictures.');
  assert.equal(why({}, { id: '', name: '', vision: false }), T.see);
  assert.equal(why({}, { tools: false }), "This model can't use tools.");
  assert.equal(why({ model: '' }), 'Test this model first: Settings → Tools.');
  assert.equal(why({ model: 'fail' }), 'This model points too poorly for screen control.');
  assert.equal(why({}, { contextSize: 8192 }), contextLine('Qwen 3.6 27B'));
  assert.equal(contextLine('Qwen'), 'Screen control needs a context size of 16K or more: Settings → Models → Qwen → Context size.');
  assert.equal(why({}, {}, chat({ messages: [{ role: 'assistant', sources: [{ n: 1, kind: 'web', url: 'https://example.com' }] }] })),
    'This chat has web pages in it. Start a new chat for screen control.');
  assert.equal(why({}, {}, chat({ messages: [{ role: 'assistant', sources: [{ n: 1, kind: 'file' }] }] })), null);
  assert.equal(why({ available: 'Architect was started as administrator' }), 'Architect was started as administrator.');
  // "Choose a model" goes with the reasons a model can fix.
  reset({ st: status(ready(), { tools: false }) });
  assert.equal(screenReason(state.chat, { appWindow: true }).link, 'model');
});

test('a chat is switched on while the PC lists it; the draft keeps its own choice', () => {
  reset({ open: chat({ tools: { screen: true } }), st: status(ready({ armed: ['c0ffee01'] })) });
  assert.equal(screenArmed(), true);
  assert.equal(whyOff(), '');
  // The PC dropped it (30 minutes, a restart, another device wrote): off, with the reason.
  reset({ open: chat({ tools: { screen: true, screenWhy: "Switched off: this chat was changed from Alex's iPhone." } }), st: status(ready({ armed: [] })) });
  assert.equal(screenArmed(), false);
  assert.equal(whyOff(), "Switched off: this chat was changed from Alex's iPhone.");
  // A PC that doesn't send the list: the chat's own field.
  const noList = ready();
  delete noList.armed;
  reset({ open: chat({ tools: { screen: true } }), st: status(noList) });
  assert.equal(screenArmed(), true);
  // The new-chat screen.
  reset({ open: null, draft: { screen: true } });
  assert.equal(screenArmed(), true);
  reset({ open: null, draft: { web: true } });
  assert.equal(screenArmed(), false);
  // Never on another device.
  reset({ auth: PHONE, open: chat({ tools: { screen: true } }), st: status(ready({ armed: ['c0ffee01'] })) });
  assert.equal(screenArmed(), false);
});

test('during a run: the cover on the PC, the banner and a waiting Send elsewhere', () => {
  reset({ st: status(ready({ active: true, chatId: 'c0ffee01' })) });
  assert.equal(screenRunning(), true);
  assert.equal(coverShown(), true);
  assert.equal(bannerShown(), false);
  reset({ auth: PHONE, st: status(ready({ active: true })) });
  assert.equal(coverShown(), false);
  assert.equal(bannerShown(), true);
  reset({ auth: PHONE });
  assert.equal(bannerShown(), false);
  assert.equal(T.controlling, 'Architect is controlling the PC.');
  assert.equal(T.sendLocked, 'Architect is controlling the PC. You can send again when it has finished.');
});

test('screenshots have an address on the PC only, and only for a well-formed step', () => {
  reset();
  const step = { id: 's1', kind: 'screen', shot: '1e96dcd06a9d/3' };
  assert.equal(shotUrl('c0ffee01', step), '/api/chats/c0ffee01/shots/1e96dcd06a9d/3.jpg');
  assert.equal(shotUrl('c0ffee01', { ...step, shot: '../../etc/1' }), null);
  assert.equal(shotUrl('c0ffee01', { ...step, kind: 'search' }), null);
  assert.equal(shotUrl('', step), null);
  reset({ auth: PHONE });
  assert.equal(shotUrl('c0ffee01', step), null);
});

test('the Settings lines', () => {
  reset({ st: status(ready({ test: { message: '8 of 9 buttons hit.', secondsPerStep: 14 } })) });
  assert.equal(secondsLine(), 'About 14 seconds per step with Qwen 3.6 27B.');
  reset();
  assert.equal(secondsLine(), '');
  assert.match(honestNote(20), /it stops after 20 actions\. Architect asks you before every action\./);
  assert.match(honestNote(undefined), /stops after 15 actions/);
  assert.equal(hasWebSources({}), false);
});

test('a screen step waiting for the person says where to answer', async () => {
  const { activeLabel, SCREEN_WAITING } = await import('../../architect/web/assets/ui/steps.js');
  assert.equal(SCREEN_WAITING, T.waiting);
  assert.equal(activeLabel({ id: 's1', kind: 'screen', status: 'waiting', title: 'Click here' }), T.waiting);
  assert.equal(activeLabel({ id: 's1', kind: 'other', status: 'waiting' }), 'Waiting for your answer on the bar…');
});
