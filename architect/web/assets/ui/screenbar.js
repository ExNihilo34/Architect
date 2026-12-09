// Screen control in the web app (design 1.4, 1.5): the "Screen control" row of the "+" menu and
// its pill, the full-page cover on the PC's own page while Architect controls the PC, the banner with
// Stop on other devices, the screenshots of screen steps (PC only) and the Settings section.
// What the page knows about screen control is in ui/screenstate.js; this module draws it.
//
// Everything here appears only when the PC lists "screen" in Status.features (an Architect 1.0 PC or
// one without screen control shows none of it).
import { api } from '../api.js';
import { h, icon, mark, switchControl } from './dom.js';
import { state, set, on, notify } from './store.js';
import { openModal, closePopover } from './overlay.js';
import { toast } from './toasts.js';
import { onPC } from './access.js';
import { addToolRow, addToolPill, toolRow } from './toolsmenu.js';
import { setShotSource } from './steps.js';
import {
  T, hasScreen, screenStatus, screenArmed, whyOff, screenReason, coverShown, bannerShown, shotUrl, secondsLine, honestNote,
  rememberAppWindow,
} from './screenstate.js';

const STOP = 'Stop';

/** Ask the PC to stop the run (anyone may; never refused while a run goes on). */
export async function stopScreen(btn) {
  btn?.setAttribute('aria-disabled', 'true');
  try {
    await api.post('/api/screen/stop', {});
  } catch (err) {
    toast(err.message, { kind: 'error' });
  } finally {
    btn?.removeAttribute('aria-disabled');
  }
}

// ---------------------------------------------------------------------------------------------
// The switch of a chat
// ---------------------------------------------------------------------------------------------

/** Switch screen control on or off for the open chat (or the chat about to be made). */
export async function setScreen(next) {
  const chat = state.chat;
  if (!chat || chat._draft) {
    set({ draftTools: { ...(state.draftTools || {}), screen: next } });
    return true;
  }
  const prev = chat.tools;
  chat.tools = { ...(chat.tools || {}), screen: next };
  if (next) delete chat.tools.screenWhy;
  const s = screenStatus();
  if (s && Array.isArray(s.armed)) {
    // The PC's next status says so too; until it comes, the row and the pill don't flicker.
    s.armed = next ? [...new Set([...s.armed, chat.id])] : s.armed.filter((id) => id !== chat.id);
  }
  notify('chat', 'status');
  try {
    const fresh = await api.patch(`/api/chats/${encodeURIComponent(chat.id)}`, { tools: { screen: next } });
    if (state.chat === chat && fresh && typeof fresh.tools === 'object') {
      chat.tools = fresh.tools;
      notify('chat');
    }
    return true;
  } catch (err) {
    if (state.chat === chat) {
      chat.tools = prev;
      if (s && Array.isArray(s.armed)) s.armed = s.armed.filter((id) => id !== chat.id || prev?.screen === true);
      notify('chat', 'status');
    }
    toast(err.message, { kind: 'error' });
    return false;
  }
}

function screenRow({ close, openModelPicker }) {
  if (!hasScreen() || !onPC(state.auth)) return null; // paired devices never see the row
  const armed = screenArmed();
  const blocked = armed ? null : screenReason();
  const rows = toolRow({
    id: 'screen', iconName: 'monitor', label: T.row, help: T.help, checked: armed, blocked,
    onToggle: (next) => setScreen(next),
    onLink: () => { close(); openModelPicker?.(); },
  });
  const why = blocked ? '' : whyOff();
  if (why) rows.push(h('div', { class: 'tool-why' }, why));
  return rows;
}

function screenPill() {
  if (!hasScreen() || !screenArmed()) return null;
  const off = () => setScreen(false);
  const x = h('button', { type: 'button', class: 'tool-pill-x', 'aria-label': 'Turn off screen control', 'data-tip': 'Turn off' }, icon('x', 16));
  x.addEventListener('click', off);
  const round = h('button', { type: 'button', class: 'tool-pill is-icon only-phone', 'aria-label': 'Screen control is on. Turn off', 'data-tip': 'Screen control is on. Turn off' }, icon('monitor', 16));
  round.addEventListener('click', off);
  return { key: 'screen', nodes: [h('span', { class: 'tool-pill only-desktop' }, icon('monitor', 16), h('span', { class: 'tool-pill-label' }, T.row), x), round] };
}

// ---------------------------------------------------------------------------------------------
// While Architect controls the PC: the cover (the PC's page) and the banner (other devices)
// ---------------------------------------------------------------------------------------------

let cover = null;
let banner = null;

function buildCover() {
  const stop = h('button', { type: 'button', class: 'btn btn-secondary' }, STOP);
  stop.addEventListener('click', () => stopScreen(stop));
  // In the page only while it shows (a hidden dialog would still be one to whoever looks for dialogs).
  return h('div', { class: 'screen-cover', role: 'alertdialog', 'aria-modal': 'true', 'aria-labelledby': 'screen-cover-text' },
    h('div', { class: 'screen-cover-inner' }, mark(40, 'screen-cover-mark'), h('p', { class: 'screen-cover-text', id: 'screen-cover-text' }, T.controlling), stop));
}

function buildBanner() {
  const stop = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, STOP);
  stop.addEventListener('click', () => stopScreen(stop));
  return h('div', { class: 'screen-banner', role: 'status', hidden: true },
    icon('monitor', 16, 'screen-banner-icon'), h('span', { class: 'screen-banner-text' }, T.controlling), stop);
}

function syncRun() {
  const showCover = coverShown();
  if (cover && cover.isConnected !== showCover) {
    const app = document.getElementById('app');
    if (showCover) {
      document.body.appendChild(cover);
      closePopover();
      app?.setAttribute('inert', '');
      document.documentElement.classList.add('screen-covered');
      requestAnimationFrame(() => cover.querySelector('button')?.focus({ preventScroll: true }));
    } else {
      cover.remove();
      if (!document.querySelector('.dialog, .sheet')) app?.removeAttribute('inert');
      document.documentElement.classList.remove('screen-covered');
    }
  }
  if (banner) {
    banner.hidden = !bannerShown();
    // At the top of whichever main column is shown (the chat, or the projects pages).
    const top = document.querySelector('#main > .topbar');
    if (top && banner.previousElementSibling !== top) top.after(banner);
  }
}

// ---------------------------------------------------------------------------------------------
// Screenshots of screen steps (PC only)
// ---------------------------------------------------------------------------------------------

/** The existing picture viewer, for one screenshot. */
export function openShot(src) {
  const close = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, 'Close');
  const img = h('img', { src, alt: 'Screenshot of the PC’s screen after this step', class: 'shot-view-img' });
  const box = h('div', { class: 'dialog shot-view', 'aria-label': 'Screenshot' }, img, h('div', { class: 'shot-view-foot' }, close));
  const dlg = openModal(box, { initialFocus: close });
  close.addEventListener('click', () => dlg.close());
  img.addEventListener('error', () => {
    img.replaceWith(h('p', { class: 'shot-view-gone' }, 'That screenshot isn’t there any more.'));
  });
  return dlg;
}

// ---------------------------------------------------------------------------------------------
// Settings → Tools → Screen control (experimental)
// ---------------------------------------------------------------------------------------------

const CHECK_HELP = 'Architect moves the mouse a little, types into its own test window and takes a screenshot, to see whether screen control can work here. It takes a few seconds.';
const SWITCH_HELP = 'Lets the model use the mouse and keyboard of this PC in chats where you switch it on.';
const TEST_HELP = 'Shows the model a picture with nine buttons and asks it to point at each. Nothing is clicked.';
const ACTIONS = [10, 15, 20, 30];
const MINUTES = [5, 10, 15, 20];
const KEEP = [{ value: 0, label: 'Until the task ends' }, { value: 1, label: '1 day' }, { value: 7, label: '7 days' }];

/** Busy state of a settings button: a spinner and words, then back. */
async function working(btn, words, fn) {
  if (btn.getAttribute('aria-disabled') === 'true') return;
  const label = btn.textContent;
  btn.setAttribute('aria-disabled', 'true');
  btn.replaceChildren(h('span', { class: 'spinner', 'aria-hidden': 'true' }), words);
  try {
    await fn();
  } finally {
    btn.removeAttribute('aria-disabled');
    btn.replaceChildren(label);
  }
}

const withCurrent = (list, value) => (list.includes(value) || !Number.isInteger(value) ? list : [...list, value].sort((a, b) => a - b));

/**
 * The section of Settings → Tools. kit: the page's building blocks from ui/settings.js ({row,
 * group, selectControl, pcOnlySection, saveSettings}). Returns an element, or null on a PC
 * without screen control.
 */
export function screenSettings(ctx, kit) {
  if (!hasScreen()) return null;
  const label = 'Screen control (experimental)';
  if (!onPC(state.auth)) return kit.pcOnlySection(label, T.pcOnly);
  const box = h('div', {});
  let checkLine = '';
  let testLine = '';

  function render() {
    const s = screenStatus() || {};
    const st = state.settings || {};
    const checkBtn = h('button', { type: 'button', class: 'btn btn-secondary btn-sm', 'data-focus-key': 'screen-check' }, 'Check this PC');
    checkBtn.addEventListener('click', () => working(checkBtn, 'Checking…', async () => {
      try {
        const r = await api.post('/api/screen/check', {});
        checkLine = typeof r?.message === 'string' ? r.message : '';
      } catch (err) {
        toast(err.message, { kind: 'error' });
      }
      render();
    }));
    const checkText = checkLine || (typeof s.checkMessage === 'string' && s.checkMessage) || (s.checked ? 'This PC is ready for screen control.' : '');
    const checkDesc = h('div', {}, h('div', { class: 'row-desc' }, CHECK_HELP),
      checkText ? h('div', { class: `row-desc screen-result${s.checked ? ' is-ok' : ' is-warn'}`, role: 'status' }, checkText) : null);

    const sw = switchControl(st.screenControl === true, (v, el) => {
      kit.saveSettings({ screenControl: v }).catch(() => el.setAttribute('aria-checked', String(!v)));
    }, 'Screen control');
    if (!s.checked && st.screenControl !== true) {
      sw.setAttribute('aria-disabled', 'true');
      sw.disabled = true;
    }
    const swDesc = h('div', {}, h('div', { class: 'row-desc' }, SWITCH_HELP),
      !s.checked && st.screenControl !== true ? h('div', { class: 'row-desc screen-result is-muted' }, 'Check this PC first.') : null);

    const testBtn = h('button', { type: 'button', class: 'btn btn-secondary btn-sm', 'data-focus-key': 'screen-test' }, 'Test this model');
    testBtn.addEventListener('click', () => working(testBtn, 'Testing…', async () => {
      try {
        const r = await api.post('/api/screen/test', {});
        testLine = typeof r?.message === 'string' ? r.message : '';
      } catch (err) {
        toast(err.message, { kind: 'error' });
      }
      render();
    }));
    const tested = testLine || (typeof s.test?.message === 'string' ? s.test.message : '');
    const testDesc = h('div', {}, h('div', { class: 'row-desc' }, TEST_HELP),
      tested ? h('div', { class: `row-desc screen-result${s.model === 'pass' ? ' is-ok' : ' is-warn'}`, role: 'status' }, tested) : null);

    const actions = kit.selectControl(withCurrent(ACTIONS, st.screenMaxActions).map((n) => ({ value: n, label: `${n} actions` })), st.screenMaxActions ?? 15,
      (v) => kit.saveSettings({ screenMaxActions: Number(v) }).catch(() => {}), 'Stop after this many actions');
    const minutes = kit.selectControl(withCurrent(MINUTES, st.screenMaxMinutes).map((n) => ({ value: n, label: `${n} minutes` })), st.screenMaxMinutes ?? 10,
      (v) => kit.saveSettings({ screenMaxMinutes: Number(v) }).catch(() => {}), 'Stop after this many minutes');
    const keep = kit.selectControl(KEEP, st.screenKeepDays ?? 1, (v) => kit.saveSettings({ screenKeepDays: Number(v) }).catch(() => {}), 'Keep screenshots');
    const del = h('button', { type: 'button', class: 'btn btn-ghost btn-sm', 'data-focus-key': 'screen-delete' }, 'Delete screenshots now');
    del.addEventListener('click', () => working(del, 'Deleting…', async () => {
      try {
        await api.del('/api/screen/shots');
        toast('Screenshots deleted');
      } catch (err) {
        toast(err.message, { kind: 'error' });
      }
    }));

    const seconds = secondsLine(); // (the note already says "Architect asks you before every action.")
    const note = h('div', { class: 'group-note screen-note' }, h('p', {}, honestNote(st.screenMaxActions)), seconds ? h('p', { class: 'screen-seconds' }, seconds) : null);
    box.replaceChildren(kit.group(label, [
      kit.row({ label: 'Check this PC', desc: checkDesc, control: checkBtn, cls: 'wrap-control' }),
      kit.row({ label: 'Screen control', desc: swDesc, control: sw }),
      kit.row({ label: 'Test this model', desc: testDesc, control: testBtn, cls: 'wrap-control' }),
      kit.row({ label: 'Stop after', desc: 'A run ends at whichever comes first.', control: h('div', { class: 'screen-limits' }, actions, minutes), cls: 'wrap-control' }),
      kit.row({ label: 'Keep screenshots', desc: 'The screenshots the model saw, shown with each step on this PC.', control: h('div', { class: 'screen-limits' }, keep, del), cls: 'wrap-control' }),
    ], { note }));
  }

  let key = '';
  const sync = () => {
    const s = screenStatus() || {};
    const st = state.settings || {};
    const k = JSON.stringify([s.checked, s.model, s.checkMessage, s.test, s.available, st.screenControl, st.screenMaxActions, st.screenMaxMinutes, st.screenKeepDays, state.status?.model?.name]);
    if (k === key) return;
    key = k;
    const focusKey = document.activeElement?.closest?.('[data-focus-key]')?.dataset.focusKey;
    render();
    if (focusKey) box.querySelector(`[data-focus-key="${focusKey}"]`)?.focus({ preventScroll: true });
  };
  sync();
  ctx.watch('status settings', sync);
  return box;
}

// ---------------------------------------------------------------------------------------------
// Start
// ---------------------------------------------------------------------------------------------

let started = false;

/** Mount the parts that live outside any one view. Once, when the app's shell is built. */
export function initScreenUI({ openModelPicker } = {}) {
  rememberAppWindow();
  if (started) return;
  started = true;
  addToolRow(({ close }) => screenRow({ close, openModelPicker }));
  addToolPill(screenPill);
  setShotSource((step) => {
    const src = shotUrl(state.chat?.id, step);
    return src ? { src, open: () => openShot(src) } : null;
  });
  cover = buildCover();
  banner = buildBanner();
  on('status route chat', syncRun);
  syncRun();
}
