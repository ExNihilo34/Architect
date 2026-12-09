// Screen control in the web app (design 1.4): what the page knows and says about it, as plain
// functions over the store. No DOM here, so this module loads in Node (tests/web/screenstate.test.mjs);
// ui/screenbar.js draws the parts (the "+" menu row, the cover, the banner, the Settings section).
//
// Status.screen (the PC's Architect 2.0 with "screen" in Status.features) says whether screen control
// is switched on, whether "Check this PC" passed, whether the loaded model passed "Test this model",
// whether a run is going on, and (an Architect 2.0 addition for this page) `armed`: the chats it is
// switched on in. The PC refuses what it must (403/409, with these same sentences); the page only
// says beforehand why the switch can't be used.
import { state } from './store.js';
import { onPC } from './access.js';

export const T = Object.freeze({
  row: 'Screen control',
  help: 'Let the model use the mouse and keyboard',
  off: 'Off. Turn it on in Settings → Tools.',
  unchecked: 'Check this PC first: Settings → Tools.',
  notApp: 'Screen control works from the Architect app window. Open it from the tray icon.',
  see: 'Screen control needs a model that can see pictures.',
  tools: "This model can't use tools.",
  untested: 'Test this model first: Settings → Tools.',
  failed: 'This model points too poorly for screen control.',
  web: 'This chat has web pages in it. Start a new chat for screen control.',
  webRow: 'Off while screen control is on',
  controlling: 'Architect is controlling the PC.',
  sendLocked: 'Architect is controlling the PC. You can send again when it has finished.',
  waiting: 'Waiting for your answer on the bar at the bottom of the screen.',
  pcOnly: 'You can change this on the PC running Architect.',
});

/** The line for a model whose context is too small (the model's name is the person's to read). */
export const contextLine = (model) => `Screen control needs a context size of 16K or more: Settings → Models → ${model || 'the model'} → Context size.`;

const MIN_CONTEXT = 16000; // tokens (architect/screen.py MIN_CONTEXT)
const APP_KEY = 'architect.appWindow';
const SHOT_RE = /^([a-f0-9]{12})\/([0-9]{1,3})$/;

/** Does the PC's Architect have screen control at all (its banner and Stop)? */
export function hasScreen(status = state.status) {
  const f = status?.features;
  return Array.isArray(f) && f.includes('screen');
}

/** Status.screen, or null on a PC without it. */
export function screenStatus(status = state.status) {
  const s = hasScreen(status) ? status?.screen : null;
  return s && typeof s === 'object' && !Array.isArray(s) ? s : null;
}

function session() {
  try {
    return typeof sessionStorage === 'undefined' ? null : sessionStorage;
  } catch {
    return null; // storage switched off: only the address counts
  }
}

/**
 * Remember that this page is Architect's app window: the PC opens it with `?w=app` in its address
 * (architect/winsys.py). The mark is kept for the window's life, so it survives the page's own
 * navigation and a reload that lost the query.
 */
export function rememberAppWindow(search = typeof location === 'undefined' ? '' : location.search) {
  let app = false;
  try {
    app = new URLSearchParams(search || '').get('w') === 'app';
  } catch {
    app = false;
  }
  if (app) {
    try { session()?.setItem(APP_KEY, '1'); } catch { /* not kept: the address still says it */ }
  }
  return app;
}

/** Is this page Architect's app window (not an ordinary browser tab)? */
export function isAppWindow(search = typeof location === 'undefined' ? '' : location.search) {
  if (rememberAppWindow(search)) return true;
  try {
    return session()?.getItem(APP_KEY) === '1';
  } catch {
    return false;
  }
}

const isDraft = (chat) => !chat || !!chat._draft;

/** Is screen control switched on for this chat (or for the chat about to be made)? */
export function screenArmed(chat = state.chat, status = state.status) {
  const s = screenStatus(status);
  if (!s || !onPC(state.auth)) return false;
  if (isDraft(chat)) return state.draftTools?.screen === true;
  if (chat.tools?.screen !== true) return false;
  // The PC's list follows it live: the 30 minutes, a restart, a write from another device.
  return Array.isArray(s.armed) ? s.armed.includes(chat.id) : true;
}

/** Why it was switched off from elsewhere ("Switched off: this chat was changed from ..."), or "". */
export function whyOff(chat = state.chat) {
  if (isDraft(chat) || screenArmed(chat)) return '';
  const why = chat.tools?.screenWhy;
  return typeof why === 'string' ? why : '';
}

/** Does this chat hold web pages (a reply with web sources)? */
export function hasWebSources(chat) {
  for (const m of Array.isArray(chat?.messages) ? chat.messages : []) {
    for (const s of Array.isArray(m?.sources) ? m.sources : []) if (s && s.kind === 'web') return true;
  }
  return false;
}

/**
 * Why the switch can't be used now: null, or {text, link} ("model": Choose a model). The same
 * order as the PC's own check (architect/screen.py arm_problem).
 */
export function screenReason(chat = state.chat, { status = state.status, appWindow = isAppWindow() } = {}) {
  const s = screenStatus(status);
  if (!s) return null;
  if (s.enabled !== true) return { text: T.off };
  if (s.checked !== true) return { text: T.unchecked };
  if (!appWindow) return { text: T.notApp };
  const m = status?.model || {};
  if (m.vision === false || (!m.id && !m.vision)) return { text: T.see, link: 'model' };
  if (m.tools === false) return { text: T.tools, link: 'model' };
  if (s.model === 'fail') return { text: T.failed, link: 'model' };
  if (s.model !== 'pass') return { text: T.untested };
  if (Number.isInteger(m.contextSize) && m.contextSize > 0 && m.contextSize < MIN_CONTEXT) return { text: contextLine(m.name) };
  if (!isDraft(chat) && hasWebSources(chat)) return { text: T.web };
  if (typeof s.available === 'string' && s.available.trim()) {
    const why = s.available.trim();
    return { text: `${why[0].toUpperCase()}${why.slice(1)}${/[.!?]$/.test(why) ? '' : '.'}` };
  }
  return null;
}

/** Is Architect controlling the PC right now (Status.screen.active)? */
export function screenRunning(status = state.status) {
  return screenStatus(status)?.active === true;
}

/** The PC's own page during a run: the full-page cover. */
export function coverShown(status = state.status) {
  return screenRunning(status) && onPC(state.auth);
}

/** Another device during a run: the banner, and Send waits. */
export function bannerShown(status = state.status) {
  return screenRunning(status) && !onPC(state.auth);
}

/** The address of a screen step's screenshot, for the PC's own page only (else null). */
export function shotUrl(chatId, step) {
  if (!onPC(state.auth) || !chatId || step?.kind !== 'screen') return null;
  const found = SHOT_RE.exec(typeof step.shot === 'string' ? step.shot : '');
  if (!found) return null;
  return `/api/chats/${encodeURIComponent(chatId)}/shots/${found[1]}/${Number(found[2])}.jpg`;
}

/** "About 14 seconds per step with Qwen 3.6 27B." once the loaded model was tested, else "". */
export function secondsLine(status = state.status) {
  const n = screenStatus(status)?.test?.secondsPerStep;
  const name = status?.model?.name;
  if (!Number.isInteger(n) || n <= 0 || !name) return '';
  return `About ${n} ${n === 1 ? 'second' : 'seconds'} per step with ${name}.`;
}

/** The "said honestly" paragraph of Settings, with the action limit as set. */
export function honestNote(maxActions = state.settings?.screenMaxActions) {
  const n = Number.isInteger(maxActions) ? maxActions : 15;
  return 'Screen control lets the model click and type on this PC for short, simple jobs: open a program, change a setting in a dialog, fill in a short form, put some text in a document. '
    + 'It is slow (often 10 to 30 seconds per step, because the model looks at a screenshot and thinks before each one), it sometimes clicks the wrong thing or gives up, '
    + `and it stops after ${n} actions. Architect asks you before every action. Watch while it works, and press Esc to take over. `
    + 'It works best with the larger models and on a 1920 x 1080 screen. Don’t use it for banking, shopping, passwords or anything you could not easily undo.';
}
