// Settings: a centred dialog with a left nav on desktop; a full-screen sheet with a grouped list on
// phones. Pages: General, Models (installed, per-model settings, folders, Download), Tools (web
// search, and screen control from ui/screenbar.js; only with "tools" in Status.features), Memory
// (only with "memory" there; the notes open in ui/memory.js), Connect iPhone (called Devices on
// other devices), Machines (ui/machinestate.js), Remote access, llama.cpp, Logs, About.
//
// On a paired device (not the PC itself) the controls only the PC may use are left out, with one
// short line saying where to change them instead (see access.js for the list).
import { api } from '../api.js';
import { h, icon, mark, iconButton, switchControl, segmented, radioKeys, progressBar, setProgress, keepFocus, fmtBytes, fmtGB, timeAgo, copyText, pct, isPhone, metaLine, fitInfo, storage } from './dom.js';
import { state, set, on, navigate } from './store.js';
import { openModal, openMenu, confirmDialog, promptDialog, choiceDialog } from './overlay.js';
import { toast } from './toasts.js';
import { refreshModels, unloadModel, sortedModels } from './modelpicker.js';
import { onPC, canManageDevice, reachableFromOtherDevices, remoteConflictView, PC_ONLY_NOTE, PC_ONLY_SETTINGS } from './access.js';
import { openApiKeyDialog } from './apikey.js';
import { downloadSlot, downloadState } from './downloads.js';
import { openFolderPicker } from './folderpicker.js';
import { screenSettings } from './screenbar.js';
import { openMemory, loadMemory } from './memory.js';
import { T as MEMORY_T, memoryLine, recentOf } from './memorystate.js';
import { fmtMB } from './voicestate.js';
import { Speaker } from './speaker.js';
import { renderMarkdown } from '../markdown.js';
import { UPDATE_MODES, updateLine, updateKey } from './updates.js';
import { machineState, memoryText, osName, poolLine, poolSegments, countdown, codeDigits, formatCodeInput, PLACEMENTS, placementText } from './machinestate.js';
import { councilSettings } from './council.js';

/** Architect runs on a Mac (status.app.os): the few words that differ from a Windows PC. */
const hostIsMac = () => state.status?.app?.os === 'darwin';
const hostWord = () => (hostIsMac() ? 'Mac' : 'PC');
const loginLabel = () => (hostIsMac() ? 'Open at login' : 'Start with Windows');

const REPO_URL = 'https://github.com/ExNihilo34/architect';
const DOCS_URL = 'https://github.com/ExNihilo34/architect/tree/main/docs';
const VC_REDIST_URL = 'https://aka.ms/vc14/vc_redist.x64.exe';

export const TABS = [
  { id: 'general', label: 'General', icon: 'sliders' },
  { id: 'models', label: 'Models', icon: 'cube' },
  { id: 'tools', label: 'Tools', icon: 'tool', feature: 'tools' },
  { id: 'memory', label: 'Memory', icon: 'bookmark', feature: 'memory' },
  { id: 'voice', label: 'Voice', icon: 'mic', feature: 'voice' },
  { id: 'iphone', label: 'Connect iPhone', remoteLabel: 'Devices', icon: 'phone' },
  { id: 'machines', label: 'Machines', icon: 'machines' },
  { id: 'remote', label: 'Remote access', icon: 'globe' },
  { id: 'engine', label: 'llama.cpp', icon: 'chip' },
  { id: 'logs', label: 'Logs', icon: 'terminal' },
  { id: 'about', label: 'About', icon: 'info' },
];

const BACKEND_LABELS = { auto: 'Recommended', cuda: 'CUDA (NVIDIA)', vulkan: 'Vulkan', cpu: 'Processor only', hip: 'ROCm (AMD)', sycl: 'SYCL (Intel)', custom: 'My own build' };
const REMOTE_STATES = {
  off: ['Off', ''],
  'needs-install': ['Tailscale isn’t installed', 'warn'],
  'needs-login': ['Sign in to Tailscale', 'warn'],
  'needs-https': ['Turn on HTTPS in Tailscale', 'warn'],
  starting: ['Starting…', 'warn pulse'],
  on: ['On', 'ok'],
  error: ['Something needs attention', 'err'],
};

let dlg = null;

/** True when this browser is another device (an iPhone, a laptop) rather than the PC itself. */
const isRemoteClient = () => !onPC(state.auth);
const tabLabel = (t) => (isRemoteClient() && t.remoteLabel ? t.remoteLabel : t.label);

export function settingsOpen() {
  return !!dlg;
}

export function closeSettings() {
  dlg?.modal.close();
}

/** Resolves true when Settings may be left now (asks first when a page has unsaved changes). */
export async function settingsMayClose() {
  return !dlg || dlg.mayLeave();
}

/**
 * The page ({tab, sub}) that wants to be asked before it is left (a model's settings), or null.
 * Its own ways out ask by themselves; the app asks for the ones it can't see coming (the
 * browser's Back).
 */
export function settingsGuardedPage() {
  return dlg && dlg.guard ? { tab: dlg.tab || '', sub: dlg.sub || '' } : null;
}

// ---------------------------------------------------------------------------------------------
// Building blocks
// ---------------------------------------------------------------------------------------------

function row({ label, desc, control, onClick, cls = '', mono = false, id }) {
  const text = h('div', { class: 'row-text' },
    typeof label === 'string' ? h('div', { class: `row-label${mono ? ' mono' : ''}`, id }, label) : label,
    desc ? (typeof desc === 'string' ? h('div', { class: 'row-desc' }, desc) : desc) : null);
  const r = h('div', { class: `row ${cls}`.trim() }, text, control ? h('div', { class: 'row-control' }, control) : null);
  if (onClick) {
    r.classList.add('is-clickable');
    r.tabIndex = 0;
    r.setAttribute('role', 'button');
    r.addEventListener('click', onClick);
    r.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onClick(); } });
  }
  return r;
}

function group(label, rows, { note, action } = {}) {
  return h('section', { class: 'group' },
    label || action ? h('div', { class: 'group-label' }, h('span', {}, label || ''), action || null) : null,
    h('div', { class: 'group-body' }, rows.filter(Boolean)),
    note ? (note instanceof Element && note.classList.contains('group-note') ? note : h('p', { class: 'group-note' }, note)) : null);
}

/** The muted line shown instead of a control only the PC may use. */
function pcOnlyNote(text = PC_ONLY_NOTE) {
  return h('p', { class: 'group-note pc-only-note' }, text);
}

/** A section whose controls are all PC-only: its label and one muted line, no empty box. */
function pcOnlySection(label, text = PC_ONLY_NOTE, { action } = {}) {
  return h('section', { class: 'group' }, h('div', { class: 'group-label' }, h('span', {}, label), action || null), pcOnlyNote(text));
}

/** The page title row. The dialog adds its close button to it (see showPage). */
function pageHead(title, { back = null, titleAttr } = {}) {
  return h('div', { class: 'page-head' }, back, h('h1', { title: titleAttr }, title));
}

function loadingPage(title) {
  return h('div', {}, pageHead(title), h('div', { class: 'page-loading' },
    h('div', { class: 'skeleton-block', style: { height: '56px' } }), h('div', { class: 'skeleton-block', style: { height: '56px' } }), h('div', { class: 'skeleton-block', style: { height: '112px' } })));
}

function errorBox(message, retry) {
  const btn = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, 'Try again');
  btn.addEventListener('click', retry);
  return h('div', { class: 'page-error', role: 'alert' }, icon('alert', 18), h('span', {}, message), btn);
}

/** A select that looks like the rest of the app (menu of options with a check). */
function selectControl(options, value, onChange, label) {
  const text = h('span', {});
  const btn = h('button', { type: 'button', class: 'select-btn', 'aria-haspopup': 'menu', 'aria-label': label }, text, icon('chevronDown', 16));
  let current = value;
  const show = () => { text.textContent = (options.find((o) => String(o.value) === String(current)) || options[0]).label; };
  btn.addEventListener('click', () => {
    openMenu(btn, options.map((o) => ({
      label: o.label, checked: String(o.value) === String(current),
      onSelect: () => { current = o.value; show(); onChange(o.value); },
    })), { placement: 'bottom-end', title: label });
  });
  show();
  btn.setValue = (v) => { current = v; show(); };
  return btn;
}

function externalButton(label, href, cls = 'btn btn-secondary btn-sm') {
  return h('a', { class: cls, href, target: '_blank', rel: 'noopener noreferrer' }, label, icon('external', 14));
}

function copyButton(getText, label = 'Copy') {
  const btn = iconButton('copy', label, { size: 16, cls: 'sm' });
  btn.addEventListener('click', async () => {
    if (await copyText(getText())) {
      btn.replaceChildren(icon('check', 16));
      setTimeout(() => btn.replaceChildren(icon('copy', 16)), 1500);
    } else {
      toast("Couldn't copy. Select the text and copy it instead.", { kind: 'error' });
    }
  });
  return btn;
}

/** Load the settings from the PC again (after a reconnect: Architect may have restarted meanwhile). */
export async function loadSettings() {
  const settings = await api.get('/api/settings');
  // Nothing new: leave the pages that show the settings (and what is being typed in them) alone.
  if (settings && typeof settings === 'object' && JSON.stringify(settings) !== JSON.stringify(state.settings)) set({ settings });
  return settings;
}

/** Save some settings (the PC applies only what changed; a stale page loads them again once). */
export async function saveSettings(patch) {
  let prev = state.settings || {};
  set({ settings: { ...prev, ...patch } });
  try {
    let saved;
    try {
      saved = await api.put('/api/settings', { ...prev, ...patch });
    } catch (err) {
      if (err.status !== 409) throw err;
      // The PC no longer knows the settings this page loaded (Architect restarted or was updated, or
      // they were changed a lot somewhere else): load them again and make just this change to them.
      prev = await api.get('/api/settings');
      saved = await api.put('/api/settings', { ...prev, ...patch });
    }
    if (saved && typeof saved === 'object') set({ settings: saved });
  } catch (err) {
    set({ settings: prev });
    toast(err.message, { kind: 'error' });
    throw err;
  }
}

/**
 * Add a folder to the model folders (PC only) and have Architect read it: the one way a folder gets
 * there, from Settings and from first-run setup alike. A failure is shown as a toast and thrown.
 */
export async function addModelFolder(path) {
  if (!Array.isArray(state.settings?.modelFolders)) await loadSettings();
  const folders = Array.isArray(state.settings?.modelFolders) ? state.settings.modelFolders : [];
  if (!folders.includes(path)) await saveSettings({ modelFolders: [...folders, path] });
  api.post('/api/models/rescan', {}).catch(() => {});
}

/** Does the PC have this part of Architect (Status.features)? */
const hasFeature = (name) => Array.isArray(state.status?.features) && state.status.features.includes(name);

function settingSwitch(key, label) {
  if (PC_ONLY_SETTINGS.includes(key) && isRemoteClient()) return null; // the PC would refuse it (403)
  return switchControl(state.settings?.[key] !== false && !!state.settings?.[key], (v, el) => {
    saveSettings({ [key]: v }).catch(() => el.setAttribute('aria-checked', String(!v)));
  }, label);
}

// ---------------------------------------------------------------------------------------------
// Pages
// ---------------------------------------------------------------------------------------------

function generalPage() {
  const s = state.settings || {};
  const nameInput = h('input', { class: 'input', type: 'text', value: s.userName || '', placeholder: 'Your first name', maxlength: '40', 'aria-labelledby': 'set-name', autocomplete: 'given-name' });
  let t = null;
  const saveName = () => {
    clearTimeout(t);
    const v = nameInput.value.trim();
    if (v !== (state.settings?.userName || '')) saveSettings({ userName: v }).catch(() => {});
  };
  nameInput.addEventListener('input', () => { clearTimeout(t); t = setTimeout(saveName, 700); });
  nameInput.addEventListener('blur', saveName);
  nameInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); saveName(); nameInput.blur(); } });

  const openAs = segmented([{ value: 'app', label: 'App window' }, { value: 'browser', label: 'Browser tab' }], s.openAs || 'app',
    (v) => saveSettings({ openAs: v }).catch(() => openAs.setValue(state.settings?.openAs || 'app')), { label: 'Open Architect as' });

  const rainNow = () => (state.settings?.digitalRain === false ? 'off' : state.settings?.rainStrength === 'full' ? 'full' : 'quiet');
  const rain = segmented([{ value: 'off', label: 'Off' }, { value: 'quiet', label: 'Quiet' }, { value: 'full', label: 'Full' }], rainNow(),
    (v) => saveSettings(v === 'off' ? { digitalRain: false } : { digitalRain: true, rainStrength: v })
      .then(() => { storage('digitalRain', v === 'off' ? '0' : '1'); if (v !== 'off') storage('rainStrength', v); })
      .catch(() => rain.setValue(rainNow())), { label: 'Background animation' });

  const el = h('div', {}, pageHead('General'),
    group('Profile', [row({ label: 'Your name', id: 'set-name', desc: 'Used in the greeting on a new chat.', control: nameInput, cls: 'wrap-control' })]),
    group(`On your ${hostWord()}`, [
      isRemoteClient() ? null : row({ label: loginLabel(), desc: hostIsMac() ? 'Architect starts quietly when you log in to your Mac, so it’s ready in seconds.' : 'Architect starts quietly when you sign in, so it’s ready in seconds.', control: settingSwitch('startAtLogin', loginLabel()) }),
      row({ label: 'Open chat at startup', desc: 'Show the chat window when Architect starts.', control: settingSwitch('openChatOnStartup', 'Open chat at startup') }),
      row({ label: 'Open Architect as', desc: 'An app window has no browser toolbars.', control: openAs, cls: 'wrap-control' }),
    ], { note: isRemoteClient() ? pcOnlyNote(`You can change “${loginLabel()}” on the ${hostWord()} running Architect.`) : undefined }),
    group('Chat', [
      row({ label: 'Enter to send', desc: s.sendWithEnter === false ? 'Press Ctrl+Enter to send. Enter adds a new line.' : 'Shift+Enter adds a new line.', control: switchControl(s.sendWithEnter !== false, (v, sw) => {
        saveSettings({ sendWithEnter: v }).then(() => { sw.closest('.row').querySelector('.row-desc').textContent = v ? 'Shift+Enter adds a new line.' : 'Press Ctrl+Enter to send. Enter adds a new line.'; }).catch(() => sw.setAttribute('aria-checked', String(!v)));
      }, 'Enter to send') }),
      row({ label: 'Background animation', desc: 'Falling green glyphs around the chat, never behind text.', control: rain }),
    ]));

  if (isRemoteClient()) {
    const out = h('button', { type: 'button', class: 'btn btn-danger btn-sm' }, icon('logout', 14), 'Sign out');
    out.addEventListener('click', async () => {
      const ok = await confirmDialog({ title: 'Sign out of this device?', message: 'You’ll need a new pairing code from your PC to use Architect here again.', confirm: 'Sign out', danger: true });
      if (!ok) return;
      try { await api.post('/api/logout', {}); } catch { /* signed out anyway */ }
      location.hash = '';
      location.reload();
    });
    el.appendChild(group('This device', [row({ label: state.auth.device?.name || 'This device', desc: 'Connected to your PC with a pairing code.', control: out })]));
  }
  return el;
}

// ---- Models ---------------------------------------------------------------------------------

function modelMeta(m, cls = 'model-meta') {
  return metaLine(m, { cls, params: true });
}

/** {cls, text} of the state badge for a model row, or null when it has none. */
function badgeSpec(m, cur) {
  const isCur = m.id === cur.id;
  const st = isCur ? cur.state : m.state;
  if (st === 'loaded') return { cls: 'badge accent', text: 'Loaded' };
  if (st === 'loading') return { cls: 'badge warning tnum', text: `Loading ${pct(isCur ? cur.progress : m.progress)}` };
  if (st === 'failed') return { cls: 'badge danger', text: 'Failed' };
  if (st === 'sleeping') return { cls: 'badge', text: 'Sleeping' };
  return null;
}

/**
 * The Installed view. Each part redraws only itself: the model list when the list changes, the
 * state badges when a model loads (in place), the folder rows when a folder is added or removed.
 * The page is never rebuilt as a whole, so the folder field keeps what is typed in it and keyboard
 * focus stays where it is while a model loads.
 */
function modelsInstalled(ctx) {
  const pc = !isRemoteClient();

  // ---- models on this PC
  const listBox = h('div', {});
  let names = new Map(); // model id -> {model, nameEl, badge}
  function renderBadges() {
    const cur = state.status?.model || {};
    for (const entry of names.values()) {
      const spec = badgeSpec(entry.model, cur);
      if (!spec) {
        entry.badge?.remove();
        entry.badge = null;
        continue;
      }
      if (!entry.badge) {
        entry.badge = h('span', {});
        entry.nameEl.appendChild(entry.badge);
      }
      if (entry.badge.className !== spec.cls) entry.badge.className = spec.cls;
      if (entry.badge.textContent !== spec.text) entry.badge.textContent = spec.text;
    }
  }
  function renderList() {
    const models = state.models?.models;
    if (!models) {
      listBox.replaceChildren(h('div', { class: 'page-loading', style: { marginBottom: '24px' } },
        h('div', { class: 'skeleton-block', style: { height: '64px' } }), h('div', { class: 'skeleton-block', style: { height: '64px' } })));
      return;
    }
    const focused = listBox.contains(document.activeElement) ? document.activeElement.closest('[data-model]')?.dataset.model : null;
    names = new Map();
    const rows = sortedModels(models).map((m) => {
      const nameEl = h('div', { class: 'model-row-name' }, h('span', {}, m.name));
      names.set(m.id, { model: m, nameEl, badge: null });
      const r = row({
        label: nameEl,
        desc: h('div', {}, modelMeta(m), m.usable === false && m.problem ? h('div', { class: 'model-problem' }, m.problem) : null),
        control: icon('chevronRight', 16, 'chev'),
        cls: m.usable === false || m.fit === 'too-big' ? 'is-muted' : '',
        onClick: () => ctx.show('models', `model:${m.id}`),
      });
      r.dataset.model = m.id;
      return r;
    });
    listBox.replaceChildren(group('On this PC', rows.length ? rows : [row({ label: 'No models yet', desc: pc ? 'Download one from the Download tab, or add the folder your models are in below.' : 'Download one from the Download tab.' })]));
    renderBadges();
    if (focused) listBox.querySelector(`[data-model="${CSS.escape(focused)}"]`)?.focus({ preventScroll: true });
  }
  renderList();
  ctx.watch('models', renderList);
  ctx.watch('status', renderBadges);

  // ---- folders
  const currentFolders = () => (Array.isArray(state.settings?.modelFolders) ? state.settings.modelFolders : []);
  const addInput = h('input', { class: 'input mono', type: 'text', placeholder: 'Add a folder, e.g. D:\\AI\\Models', 'aria-label': 'Folder path', spellcheck: 'false' });
  const addBtn = h('button', { type: 'submit', class: 'btn btn-secondary' }, 'Add');
  // "Browse…" opens the folder dialog; the folder chosen there is added like a typed one.
  const browseBtn = h('button', { type: 'button', class: 'btn btn-secondary' }, icon('folder', 16), 'Browse…');
  browseBtn.addEventListener('click', async () => {
    const picked = await openFolderPicker();
    if (!picked) return;
    addInput.value = picked.path;
    addForm.requestSubmit();
  });
  const addForm = h('form', { class: 'add-row folder-add' }, addInput, browseBtn, addBtn);
  const addRow = h('div', { class: 'row' }, addForm);
  const rescan = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, icon('refresh', 14), 'Rescan');
  rescan.addEventListener('click', async () => {
    try {
      await api.post('/api/models/rescan', {});
      toast('Looking for new models…', { kind: 'info' });
      setTimeout(refreshModels, 1200);
    } catch (err) { toast(err.message, { kind: 'error' }); }
  });
  // Adding a folder is PC-only (a folder is something the PC opens); removing one works anywhere.
  const folderNote = 'Architect looks for .gguf files in these folders. It never changes or deletes your own files.';
  const folderBox = h('div', {});
  let folderKey = null;
  function folderRow(f) {
    const r = row({
      label: h('div', { class: 'folder-path', title: f }, f),
      control: iconButton('x', `Remove ${f}`, { size: 16, cls: 'sm', tip: 'Remove folder', onClick: async () => {
        const all = [...folderBox.querySelectorAll('.folder-row .icon-btn')];
        const at = all.findIndex((b) => r.contains(b));
        try { await saveSettings({ modelFolders: currentFolders().filter((x) => x !== f) }); } catch { return; /* toast shown */ }
        renderFolders();
        // Keep the keyboard's place: the next folder's button, else the last one, else the field.
        const left = [...folderBox.querySelectorAll('.folder-row .icon-btn')];
        (left[Math.min(at, left.length - 1)] || (pc ? addInput : rescan)).focus({ preventScroll: true });
      } }),
      cls: 'folder-row',
    });
    return r;
  }
  function renderFolders() {
    const folders = currentFolders();
    const key = JSON.stringify(folders);
    if (key === folderKey) return;
    const rows = folders.map(folderRow);
    if (pc && folderKey !== null) {
      // The row with the field stays where it is (it may have focus and half a path in it).
      for (const old of folderBox.querySelectorAll('.folder-row')) old.remove();
      addRow.before(...rows);
    } else if (pc) {
      folderBox.replaceChildren(group('Model folders', [...rows, addRow], { action: rescan, note: folderNote }));
    } else if (rows.length) {
      folderBox.replaceChildren(group('Model folders', rows, { action: rescan, note: pcOnlyNote(`${folderNote} You can add folders on the PC running Architect.`) }));
    } else {
      folderBox.replaceChildren(pcOnlySection('Model folders', 'You can add folders on the PC running Architect.', { action: rescan }));
    }
    folderKey = key;
  }
  addForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const v = addInput.value.trim();
    if (!v) return;
    if (currentFolders().includes(v)) { toast('That folder is already in the list.', { kind: 'info' }); return; }
    addBtn.disabled = true;
    try {
      await addModelFolder(v);
      if (addInput.value.trim() === v) addInput.value = '';
      toast('Folder added. Looking for models…', { kind: 'success' });
      renderFolders();
      // Architect reads the folder in the background: show what it found (a big folder takes longer).
      setTimeout(refreshModels, 1200);
      setTimeout(refreshModels, 5000);
    } catch { /* toast shown */ }
    addBtn.disabled = false;
  });
  renderFolders();
  ctx.watch('settings', renderFolders);

  // ---- memory
  const s = state.settings || {};
  const idle = selectControl([
    { value: 0, label: 'Never' }, { value: 10, label: 'After 10 minutes' }, { value: 30, label: 'After 30 minutes' }, { value: 60, label: 'After 1 hour' },
  ], s.idleUnloadMinutes || 0, (v) => saveSettings({ idleUnloadMinutes: Number(v) }).catch(() => {}), 'Free GPU memory when idle');
  return h('div', {},
    listBox,
    councilSettings(ctx, { row, group }),
    folderBox,
    group('Memory', [
      row({ label: 'Load the last model at startup', desc: 'So you can chat right after turning on your PC.', control: settingSwitch('autoLoadLastModel', 'Load the last model at startup') }),
      row({ label: 'Free GPU memory when idle', desc: 'Unload the model when Architect hasn’t been used for a while.', control: idle }),
      row({ label: 'Unload model now', desc: 'Frees GPU memory, for example before gaming.', control: (() => { const b = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, icon('eject', 14), 'Unload'); b.addEventListener('click', unloadModel); return b; })() }),
    ]));
}

const CONTEXT_OPTIONS = [
  { value: 0, label: 'Auto' }, { value: 4096, label: '4K' }, { value: 8192, label: '8K' }, { value: 16384, label: '16K' },
  { value: 32768, label: '32K' }, { value: 65536, label: '64K' }, { value: 131072, label: '128K' }, { value: -1, label: 'Max' },
];
const SAMPLING = [
  { key: 'temperature', label: 'Temperature', desc: 'Higher is more creative, lower is more focused.', min: 0, max: 2, step: 0.05, def: 0.8 },
  { key: 'topP', label: 'Top-p', desc: 'Only consider the most likely words that add up to this share.', min: 0, max: 1, step: 0.01, def: 0.95 },
  { key: 'topK', label: 'Top-k', desc: 'Only consider this many of the most likely words.', min: 0, max: 200, step: 1, def: 40 },
  { key: 'minP', label: 'Min-p', desc: 'Ignore words much less likely than the best one.', min: 0, max: 1, step: 0.01, def: 0.05 },
];

function slider(spec, value, onInput) {
  const input = h('input', { type: 'range', class: 'slider', min: String(spec.min), max: String(spec.max), step: String(spec.step), value: String(value), 'aria-label': spec.label });
  const out = h('span', { class: 'slider-value' });
  const update = () => {
    const v = Number(input.value);
    out.textContent = spec.step >= 1 ? String(v) : v.toFixed(2);
    input.style.setProperty('--fill', `${((v - spec.min) / (spec.max - spec.min)) * 100}%`);
  };
  input.addEventListener('input', () => { update(); onInput(Number(input.value)); });
  update();
  const wrap = h('div', { class: 'slider-wrap' }, input, out);
  wrap.setValue = (v) => { input.value = String(v); update(); };
  return wrap;
}

function modelSettingsView(ctx, modelId) {
  const m = (state.models?.models || []).find((x) => x.id === modelId);
  const backBtn = h('button', { type: 'button', class: 'icon-btn back-btn', 'aria-label': 'Back to models', 'data-tip': 'Back' }, icon('chevronLeft', 18));
  backBtn.addEventListener('click', () => ctx.show('models'));
  if (!m) return h('div', {}, pageHead('Model', { back: backBtn }), errorBox('This model is no longer on your PC.', () => ctx.show('models')));
  const s = { ...(m.settings || {}) };
  const ctxOptions = CONTEXT_OPTIONS.map((o) => (o.value === -1 && m.contextMax ? { ...o, label: `Max (${Math.round(m.contextMax / 1024)}K)` } : o));
  const gpuMode = !s.gpuLayers || s.gpuLayers === 'auto' ? '' : s.gpuLayers === 'all' ? 'all' : 'custom';

  // Changes are collected here and saved together: saving reloads the model if it is loaded, so
  // saving on every slider move would reload it again and again.
  const cleaned = () => Object.fromEntries(Object.entries(s).filter(([, v]) => v !== '' && v !== undefined && v !== null));
  const sig = (o) => JSON.stringify(Object.keys(o).sort().map((k) => [k, o[k]]));
  const original = sig(Object.fromEntries(Object.entries(m.settings || {}).filter(([, v]) => v !== '' && v !== undefined && v !== null)));
  const save = h('button', { type: 'button', class: 'btn btn-primary btn-sm', disabled: true }, 'Save');
  const cancel = h('button', { type: 'button', class: 'btn btn-ghost btn-sm' }, 'Cancel');
  const note = h('span', { class: 'foot-note' }, m.state === 'loaded' ? 'Saving reloads the model.' : 'Changes apply the next time the model loads.');
  const changed = () => { save.disabled = sig(cleaned()) === original; };

  const layersInput = h('input', { class: 'input', type: 'number', min: '0', max: '999', value: gpuMode === 'custom' ? s.gpuLayers : '', placeholder: 'Layers', 'aria-label': 'Number of GPU layers', style: { width: '96px' }, hidden: gpuMode !== 'custom' });
  const gpuSelect = selectControl([{ value: '', label: 'Auto' }, { value: 'all', label: 'All' }, { value: 'custom', label: 'Custom number' }], gpuMode, (v) => {
    layersInput.hidden = v !== 'custom';
    s.gpuLayers = v === 'custom' ? (layersInput.value || '32') : v;
    if (v === 'custom') { layersInput.value = s.gpuLayers; layersInput.focus(); }
    changed();
  }, 'GPU layers');
  layersInput.addEventListener('input', () => { s.gpuLayers = String(Math.max(0, parseInt(layersInput.value || '0', 10))); changed(); });
  const sliders = SAMPLING.map((spec) => {
    const sl = slider(spec, s[spec.key] ?? spec.def, (v) => { s[spec.key] = v; changed(); });
    return { spec, sl };
  });
  const reset = h('button', { type: 'button', class: 'link-btn' }, 'Reset');
  reset.addEventListener('click', () => {
    for (const { spec, sl } of sliders) { delete s[spec.key]; sl.setValue(spec.def); }
    changed();
  });
  const prompt = h('textarea', { class: 'textarea', rows: '4', placeholder: 'For example: You are a friendly assistant. Answer briefly.', 'aria-label': 'System prompt' });
  prompt.value = s.systemPrompt || '';
  prompt.addEventListener('input', () => { s.systemPrompt = prompt.value; changed(); });

  /** Save the changes. Resolves true when the PC has them. */
  async function saveNow() {
    save.disabled = true;
    try {
      await api.post('/api/models/settings', { id: m.id, settings: cleaned() });
      toast(m.state === 'loaded' ? `Saved. Reloading ${m.name}…` : 'Saved', { kind: 'success' });
      await refreshModels();
      return true;
    } catch (err) {
      toast(err.message, { kind: 'error' });
      changed();
      return false;
    }
  }
  cancel.addEventListener('click', () => ctx.leave('models'));
  save.addEventListener('click', async () => { if (await saveNow()) ctx.leave('models'); });
  // Done, the X, Esc and Back would otherwise drop the changes without a word.
  ctx.guard(async () => {
    if (sig(cleaned()) === original) return true;
    const choice = await choiceDialog({
      title: 'Save your changes?',
      message: `You changed the settings for ${m.name}, but they aren’t saved yet.`,
      buttons: [{ label: 'Cancel', value: 'stay', cls: 'btn-ghost' }, { label: 'Discard', value: 'discard' }, { label: 'Save', value: 'save', cls: 'btn-primary' }],
    });
    if (choice === 'save') return saveNow();
    return choice === 'discard';
  });
  // Where it runs (ModelSettings.placement): shown once there are other machines (Settings →
  // Machines), or when it was set before.
  function placementRow() {
    if (!(state.status?.machines?.paired > 0) && !s.placement) return null;
    const desc = h('div', { class: 'row-desc' }, placementText(s.placement || ''));
    const seg = segmented(PLACEMENTS, s.placement || '', (v) => {
      s.placement = v;
      desc.textContent = placementText(v);
      changed();
    }, { label: 'Where it runs' });
    return row({ label: 'Where it runs', desc, control: seg, cls: 'wrap-control' });
  }
  let removeGroup = null;
  if (m.source === 'cache') {
    const del = h('button', { type: 'button', class: 'btn btn-danger btn-sm' }, icon('trash', 14), 'Delete');
    del.addEventListener('click', async () => {
      const ok = await confirmDialog({ title: `Delete ${m.name}?`, message: `This frees ${fmtBytes(m.sizeBytes)} on your PC. You can download it again later.`, confirm: 'Delete', danger: true });
      if (!ok) return;
      try {
        await api.del(`/api/models?id=${encodeURIComponent(m.id)}`);
        toast(`${m.name} deleted`, { kind: 'success' });
        await refreshModels();
        ctx.leave('models');
      } catch (err) { toast(err.message, { kind: 'error' }); }
    });
    removeGroup = group('', [row({ label: 'Delete this model', desc: `Frees ${fmtBytes(m.sizeBytes)}. You can download it again later.`, control: del })]);
  }

  return h('div', {},
    pageHead(m.name, { back: backBtn, titleAttr: m.name }),
    modelMeta(m, 'page-intro meta-line'),
    m.usable === false && m.problem ? h('div', { class: 'warn-card', role: 'note' }, icon('warning', 16), h('div', {}, m.problem)) : null,
    group('Performance', [
      row({ label: 'Context size', desc: 'How much of the conversation the model can see at once. Bigger uses more memory.', control: selectControl(ctxOptions, s.contextSize ?? 0, (v) => { s.contextSize = Number(v); changed(); }, 'Context size') }),
      row({ label: 'GPU layers', desc: 'How much of the model runs on the graphics card. Auto fits it for you.', control: h('div', { style: { display: 'flex', gap: '8px' } }, layersInput, gpuSelect) }),
      placementRow(),
    ]),
    group('Behavior', [
      row({ label: 'Thinking', desc: 'Let models that support it think before answering.', control: segmented([{ value: '', label: 'Auto' }, { value: 'on', label: 'On' }, { value: 'off', label: 'Off' }], s.thinking === 'auto' ? '' : (s.thinking || ''), (v) => { s.thinking = v; changed(); }, { label: 'Thinking' }), cls: 'wrap-control' }),
      m.vision ? row({ label: 'Images', desc: 'Let this model look at pictures you attach.', control: switchControl(s.vision !== false, (v) => { s.vision = v; changed(); }, 'Images') }) : null,
      h('div', { class: 'row stack' }, h('div', { class: 'row-text' }, h('div', { class: 'row-label' }, 'System prompt'), h('div', { class: 'row-desc' }, 'Instructions this model follows in new chats.')), prompt),
    ]),
    group('Sampling', sliders.map(({ spec, sl }) => row({ label: spec.label, desc: spec.desc, control: sl, cls: 'wrap-control' })), { action: reset }),
    removeGroup,
    h('div', { class: 'settings-foot' }, note, h('div', { class: 'grow' }), cancel, save));
}

function modelsDownload(ctx) {
  const field = h('input', { class: 'input mono', type: 'text', placeholder: 'user/repo:QUANT', 'aria-label': 'Hugging Face model', spellcheck: 'false', autocapitalize: 'off' });
  const btn = h('button', { type: 'submit', class: 'btn btn-secondary' }, icon('download', 14), 'Download');
  const form = h('form', { class: 'add-row' }, field, btn);
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const id = field.value.trim();
    if (!id) { field.focus(); return; }
    try {
      await api.post('/api/models/download', { id });
      field.value = '';
      toast('Download started', { kind: 'success' });
    } catch (err) { toast(err.message, { kind: 'error' }); }
  });
  const grid = h('div', { class: 'cards' });
  // Downloads without a card above (started by name): their progress, and what is left of them.
  const others = h('div', { class: 'dl-others' });
  // The by-name field is for people who know Hugging Face; it stays folded away under the catalog.
  const advancedBody = h('div', { id: 'dl-by-name', hidden: true },
    group('', [h('div', { class: 'row stack' }, form)], {
      note: h('span', {}, 'Paste a GGUF model as user/repo:QUANT, for example ', h('span', { class: 'example' }, 'unsloth/gemma-4-12b-it-GGUF:Q4_K_M'), '.'),
    }));
  const toggle = h('button', { type: 'button', class: 'disclosure', 'aria-expanded': 'false', 'aria-controls': 'dl-by-name' },
    icon('chevronRight', 14), 'Advanced: download by name');
  toggle.addEventListener('click', () => {
    const open = toggle.getAttribute('aria-expanded') !== 'true';
    toggle.setAttribute('aria-expanded', String(open));
    advancedBody.hidden = !open;
    if (open) field.focus();
  });
  const box = h('div', {},
    h('div', { class: 'group-label' }, h('span', {}, 'Recommended for this PC')),
    grid,
    others,
    h('div', { class: 'advanced' }, toggle, advancedBody));
  let catalog = null;
  let failed = '';
  const slots = new Map(); // catalog id -> download slot
  const otherSlots = new Map(); // other download id -> download slot
  const doneSeen = new Set();

  /**
   * Rebuild `into` and put focus back on the control of the same card or row, if it had it. A card
   * with nothing left to press (its model is on this PC now) keeps the keyboard at its place; when
   * the row itself is gone (a download by name was cancelled), focus goes to the next control below.
   */
  const keepingFocus = (into, build) => {
    const id = into.contains(document.activeElement) ? document.activeElement.closest('[data-id]')?.dataset.id : null;
    build();
    if (!id) return;
    const home = into.querySelector(`[data-id="${CSS.escape(id)}"]`);
    const target = home ? home.querySelector('button:not(:disabled)') || home.querySelector('.dl-slot') : toggle;
    if (!target) return;
    if (target.classList.contains('dl-slot')) target.tabIndex = -1;
    target.focus({ preventScroll: true });
  };

  function renderGrid() {
    keepingFocus(grid, () => {
      grid.replaceChildren();
      slots.clear();
      if (failed) { grid.appendChild(errorBox(failed, load)); return; }
      if (!catalog) { for (let i = 0; i < 4; i++) grid.appendChild(h('div', { class: 'skeleton-block', style: { height: '164px' } })); return; }
      for (const c of catalog) {
        const meta = h('div', { class: 'card-meta' }, h('span', { class: 'mono' }, fmtBytes(c.sizeBytes)));
        const fit = fitInfo(c);
        const slot = downloadSlot({
          id: c.id, name: c.name, sizeBytes: c.sizeBytes,
          idle: (d, start) => {
            if (c.installed || downloadState(d) === 'done') return h('span', { class: 'installed-label' }, icon('check', 14), 'On this PC');
            const b = h('button', { type: 'button', class: 'btn btn-secondary btn-sm', disabled: fit.blocked, 'data-tip': fit.blocked ? 'This model needs more memory than this PC has.' : undefined }, icon('download', 14), 'Download');
            b.addEventListener('click', () => start(b));
            return b;
          },
          onState: (k) => { meta.hidden = k === 'downloading' || k === 'failed'; },
        });
        slots.set(c.id, slot);
        grid.appendChild(h('article', { class: 'card', 'data-id': c.id },
          h('div', { class: 'card-title' }, h('span', {}, c.name), c.params ? h('span', { class: 'card-params' }, c.params) : null),
          h('p', { class: 'card-desc' }, c.description || ''),
          fit.text ? h('div', { class: `fit-label ${fit.cls}`, title: fit.detail || undefined }, h('span', { class: 'dot' }), fit.text) : null,
          slot.note,
          h('div', { class: 'card-foot' }, meta, slot.el)));
      }
    });
    sync();
  }

  let otherKey = '';
  function sync() {
    const downloads = state.status?.downloads || [];
    for (const [id, slot] of slots) slot.update(downloads.find((d) => d.id === id));
    // Until the catalog is here, nobody knows which downloads have a card.
    const extra = catalog || failed ? downloads.filter((d) => !slots.has(d.id) && ['downloading', 'failed'].includes(downloadState(d))) : [];
    const key = extra.map((d) => d.id).join('\n');
    if (key !== otherKey) {
      otherKey = key;
      keepingFocus(others, () => {
        for (const id of [...otherSlots.keys()]) if (!extra.some((d) => d.id === id)) otherSlots.delete(id);
        const rows = extra.map((d) => {
          const name = d.name || d.id;
          let slot = otherSlots.get(d.id);
          if (!slot) {
            slot = downloadSlot({ id: d.id, name, idle: () => null });
            otherSlots.set(d.id, slot);
          }
          return h('div', { class: 'row dl-row', 'data-id': d.id },
            h('div', { class: 'row-text' }, h('div', { class: 'row-label' }, name),
              name !== d.id ? h('div', { class: 'row-desc mono dl-id', title: d.id }, d.id) : null, slot.note),
            slot.el);
        });
        others.replaceChildren(...(rows.length ? [group('Other downloads', rows)] : []));
      });
    }
    for (const d of extra) otherSlots.get(d.id)?.update(d);
    // A download that just finished: the model list and the "On this PC" marks need to catch up.
    const fresh = downloads.filter((d) => d.state === 'done' && !doneSeen.has(d.id));
    for (const id of [...doneSeen]) if (!downloads.some((d) => d.id === id)) doneSeen.delete(id);
    if (fresh.length) {
      for (const d of fresh) doneSeen.add(d.id);
      refreshModels();
      api.get('/api/catalog').then((c) => { catalog = c; failed = ''; renderGrid(); }).catch(() => {});
    }
  }
  async function load() {
    failed = '';
    renderGrid();
    try { catalog = await api.get('/api/catalog'); } catch (err) { failed = err.message; }
    renderGrid();
  }
  // Finished downloads that were already there when the page opened need no catching up.
  for (const d of state.status?.downloads || []) if (d.state === 'done') doneSeen.add(d.id);
  load();
  ctx.watch('status', sync);
  return box;
}

function modelsPage(ctx, sub) {
  if (sub && sub.startsWith('model:')) return modelSettingsView(ctx, sub.slice(6));
  const view = sub === 'download' ? 'download' : 'installed';
  const seg = segmented([{ value: 'installed', label: 'Installed' }, { value: 'download', label: 'Download' }], view, (v) => ctx.show('models', v === 'download' ? 'download' : ''), { label: 'Models view' });
  const body = view === 'download' ? modelsDownload(ctx) : modelsInstalled(ctx);
  seg.classList.add('models-view');
  if (view === 'installed') refreshModels();
  return h('div', {}, pageHead('Models'), h('div', { class: 'page-tabs' }, seg), body);
}

// ---- Connect iPhone (on the PC) / Devices (on other devices) ---------------------------------

const KIND_LABELS = { app: 'Architect app', api: 'Other app', browser: 'Browser' };

/**
 * The "Paired devices" group, loaded from the PC. On the PC every device has Rename and Remove;
 * on a paired device only its own entry does (the PC refuses the others). box.reload() loads it again.
 */
function pairedDevices() {
  const box = h('div', {});
  async function load() {
    box.replaceChildren(group('Paired devices', [h('div', { class: 'row' }, h('div', { class: 'row-text' }, h('div', { class: 'skeleton-line', style: { width: '40%' } }), h('div', { class: 'skeleton-line', style: { width: '60%', height: '8px', marginTop: '10px' } })))]));
    let devices;
    try { devices = await api.get('/api/devices'); } catch (err) { box.replaceChildren(errorBox(err.message, load)); return; }
    devices = [...devices].sort((a, b) => (b.current ? 1 : 0) - (a.current ? 1 : 0));
    const rows = devices.map((d) => {
      const kind = KIND_LABELS[d.kind] || KIND_LABELS.browser;
      const label = h('div', { class: 'model-row-name' }, h('span', {}, d.name), d.current ? h('span', { class: 'badge accent' }, 'This device') : null);
      const desc = `${kind} · last used ${timeAgo(d.lastSeen || d.createdAt)}`;
      if (!canManageDevice(state.auth, d)) return row({ label, desc, cls: 'device-row' });
      const more = iconButton('more', `Options for ${d.name}`, { size: 16, cls: 'sm', tip: 'Options' });
      more.addEventListener('click', () => openMenu(more, [
        { label: 'Rename', icon: 'pencil', onSelect: async () => {
          const name = await promptDialog({ title: 'Rename device', label: 'Name', value: d.name });
          if (!name) return;
          try { await api.patch(`/api/devices?id=${encodeURIComponent(d.id)}`, { name }); load(); } catch (err) { toast(err.message, { kind: 'error' }); }
        } },
        { sep: true },
        { label: 'Remove', icon: 'trash', danger: true, onSelect: async () => {
          const ok = await confirmDialog({ title: `Remove ${d.name}?`, message: d.current ? 'This device will be signed out right away.' : 'It will need a new pairing code to use Architect again.', confirm: 'Remove', danger: true });
          if (!ok) return;
          try { await api.del(`/api/devices?id=${encodeURIComponent(d.id)}`); toast(`${d.name} removed`, { kind: 'success' }); if (d.current) location.reload(); else load(); } catch (err) { toast(err.message, { kind: 'error' }); }
        } },
      ], { placement: 'bottom-end', title: d.name }));
      return row({ label, desc, control: more, cls: 'device-row' });
    });
    const others = devices.some((d) => !canManageDevice(state.auth, d));
    box.replaceChildren(group('Paired devices', rows.length ? rows : [row({ label: 'No devices yet', desc: 'Devices you connect with a code appear here.' })],
      { note: others ? pcOnlyNote('Other devices can be renamed or removed on the PC running Architect.') : undefined }));
  }
  load();
  box.reload = load;
  return box;
}

/** On a phone or another computer: nothing to scan here, just this connection and the device list. */
function devicesPage() {
  const ua = navigator.userAgent;
  const what = /iPhone|iPod/.test(ua) ? 'this iPhone' : /iPad/.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1) ? 'this iPad' : 'this device';
  const here = state.auth?.device?.name;
  return h('div', {}, pageHead('Devices'),
    group('', [h('div', { class: 'status-card' }, icon('check', 18),
      h('div', { class: 'row-text' },
        h('div', { class: 'status-card-title' }, `You’re connected from ${what}`),
        h('div', { class: 'status-card-msg' }, `${here ? `It’s paired as “${here}”. ` : ''}Everything still runs on your PC. To add another device, open Settings → Connect iPhone on the PC.`)))]),
    pairedDevices());
}

function iphonePage(ctx) {
  if (isRemoteClient()) return devicesPage(ctx);
  const qr = h('div', { class: 'qr-tile is-loading' });
  const code = h('div', { class: 'pair-code', 'aria-live': 'polite' }, '····-····');
  const expiry = h('div', { class: 'pair-expiry' });
  const regen = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, icon('refresh', 14), 'Generate new code');
  const remoteNote = h('div', {});
  const serverBox = h('div', {});
  let pc = null;
  let timer = null;
  const remoteOn = () => state.status?.remote?.state === 'on';
  const goRemote = (label) => {
    const b = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, label, icon('chevronRight', 14));
    b.addEventListener('click', () => ctx.show('remote'));
    return b;
  };

  // The iPhone can only reach this PC once remote access is on: say so instead of showing a QR code
  // and an address (127.0.0.1) that would never work on the phone.
  function renderReach() {
    remoteNote.replaceChildren(remoteOn() ? '' : h('div', { class: 'warn-card', role: 'note' }, icon('warning', 16),
      h('div', { style: { flex: '1', minWidth: '0' } }, h('div', {}, 'Remote access is off, so your iPhone can’t reach this PC yet. Turn it on first, then scan the code.'),
        h('div', { style: { marginTop: '12px' } }, goRemote('Turn on remote access')))));
    const url = pc?.serverUrl || state.status?.remote?.url || '';
    if (remoteOn() && url && reachableFromOtherDevices(url)) {
      const text = h('code', {}, url);
      serverBox.replaceChildren(h('div', { class: 'url-row' }, text, copyButton(() => url, 'Copy address')));
    } else {
      serverBox.replaceChildren(h('div', { class: 'url-row' }, h('span', { class: 'row-desc', style: { marginTop: '0', flex: '1' } }, 'Turn on Remote access first. The address appears here once it’s on.')));
    }
  }

  // While remote access is off the iPhone can't reach this PC, and a code made now would point at
  // an address only this PC can open (127.0.0.1): show where the code will be instead of a code.
  function showOff() {
    pc = null;
    qr.className = 'qr-tile is-off';
    qr.style.opacity = '';
    qr.replaceChildren(icon('phone', 28));
    code.textContent = '····-····';
    code.style.opacity = '';
    code.classList.add('is-off');
    expiry.replaceChildren('Your code appears here once remote access is on.');
    regen.hidden = true;
  }

  const tick = () => {
    if (!pc) return;
    const left = Math.max(0, Math.round((Date.parse(pc.expiresAt) - Date.now()) / 1000));
    if (left <= 0) {
      expiry.replaceChildren(icon('clock', 14), 'This code has expired.');
      code.style.opacity = '0.4';
      qr.style.opacity = '0.25';
      return;
    }
    expiry.replaceChildren(icon('clock', 14), `Expires in ${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`);
  };
  async function newCode() {
    if (!remoteOn()) { showOff(); return; }
    regen.hidden = false;
    regen.disabled = true;
    if (!pc) {
      qr.className = 'qr-tile is-loading';
      qr.replaceChildren();
      expiry.replaceChildren();
    }
    try {
      const made = await api.post('/api/devices/pair-code', {});
      if (!remoteOn()) { showOff(); return; } // it was turned off meanwhile
      pc = made;
      code.textContent = pc.code;
      code.style.opacity = '';
      code.classList.remove('is-off');
      qr.className = 'qr-tile';
      qr.style.opacity = '';
      qr.replaceChildren(pc.qr && pc.qr.startsWith('data:image/') ? h('img', { src: pc.qr, alt: `QR code for pairing code ${pc.code}` }) : h('span', {}));
      renderReach();
      tick();
    } catch (err) {
      expiry.replaceChildren(h('span', { style: { color: 'var(--danger)' } }, err.message));
    }
    regen.disabled = false;
  }
  regen.addEventListener('click', newCode);
  newCode();
  renderReach();
  timer = setInterval(tick, 1000);
  ctx.cleanup(() => clearInterval(timer));
  // When remote access comes on, the QR code needs the new address: make a fresh code.
  let wasOn = remoteOn();
  ctx.watch('status', () => {
    const on = remoteOn();
    if (on === wasOn) return;
    wasOn = on;
    if (on) newCode();
    else { showOff(); renderReach(); }
  });

  const devices = pairedDevices();
  const createKey = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, 'Create an API key');
  createKey.addEventListener('click', () => openApiKeyDialog({ onCreated: () => devices.reload() }));

  const steps = [
    'Install Tailscale on this PC and on your iPhone, and sign in with the same account on both.',
    'Turn on remote access in Settings → Remote access.',
    'Scan this code with the iPhone camera.',
    'In Safari, tap Share → Add to Home Screen.',
  ];
  return h('div', {}, pageHead('Connect iPhone'),
    h('p', { class: 'page-intro' }, 'Use Architect on your iPhone, at home or away. Everything still runs on this PC.'),
    remoteNote,
    h('div', { class: 'pair-card' }, qr, h('div', { class: 'pair-info' }, h('div', { class: 'pair-label' }, 'Pairing code'), code, expiry, regen)),
    h('section', { class: 'group', style: { marginTop: '24px' } }, h('div', { class: 'group-label' }, h('span', {}, 'How to connect')),
      h('div', { class: 'group-body' }, h('ol', { class: 'steps' }, steps.map((s, i) => h('li', {}, h('span', { class: 'step-num' }, String(i + 1)), h('span', {}, s)))))),
    group('Using the Architect iPhone app?', [h('div', { class: 'row stack' }, h('div', { class: 'row-desc', style: { marginTop: '0' } }, 'Enter this server address in the app, then the pairing code above.'), serverBox)]),
    devices,
    group('Other apps', [row({ label: 'API keys', desc: 'For other apps on your network that speak the OpenAI API, like editors or scripts.', control: createKey, cls: 'api-keys-row' })]),
    group('Security', [row({ label: 'Require pairing on this PC too', desc: 'Normally this PC’s own browser is trusted automatically.', control: settingSwitch('requireLoginOnPC', 'Require pairing on this PC') })]));
}

// ---- Remote access --------------------------------------------------------------------------

function remotePage(ctx) {
  const remote = () => state.status?.remote || {};
  const statusBox = h('div', {});
  // Only the PC may turn remote access on or off: elsewhere the page shows the status alone.
  const pc = !isRemoteClient();
  let busy = false;
  let shown = ''; // the status the card shows, as JSON
  const seg = !pc ? null : segmented([
    { value: 'off', label: 'Off' }, { value: 'tailscale', label: 'Tailscale (recommended)' }, { value: 'lan', label: 'Home Wi-Fi only' },
  ], remote().mode || state.settings?.remoteMode || 'off', async (mode) => {
    busy = true;
    renderStatus({ mode, state: mode === 'off' ? 'off' : 'starting', message: mode === 'off' ? '' : 'Setting things up…' });
    try {
      const rs = await api.post('/api/remote', { mode });
      busy = false;
      if (state.settings) set({ settings: { ...state.settings, remoteMode: mode } });
      renderStatus(rs);
    } catch (err) {
      busy = false;
      toast(err.message, { kind: 'error' });
      seg.setValue(remote().mode || 'off');
      renderStatus(remote());
    }
  }, { label: 'Remote access', block: true });

  // Something else is already shared on the PC's Tailscale address: the person at the PC chooses
  // (replace it, or keep both). The pressed button stays where it is, marked busy, until the PC
  // has answered (Tailscale can take up to 25 seconds); then the card shows how things are now.
  async function settle(choice, btn) {
    if (busy) return;
    busy = true;
    const before = remote();
    for (const b of statusBox.querySelectorAll('.remote-choice .btn')) b.setAttribute('aria-disabled', 'true');
    btn.replaceChildren(h('span', { class: 'spinner', 'aria-hidden': 'true' }), 'Working…');
    statusBox.querySelector('.remote-wait')?.replaceChildren('Setting things up. This can take up to half a minute.');
    let rs = null;
    try {
      rs = await api.post('/api/remote', choice.body);
      if (state.settings) set({ settings: { ...state.settings, remoteMode: 'tailscale' } });
    } catch (err) {
      toast(err.message, { kind: 'error' });
    }
    busy = false;
    // A refusal leaves things as they were. The answer can arrive before the PC's own news that
    // it stopped "Setting things up"; until that news comes, the card shows the choice again.
    const now = rs || (remote().state === 'starting' ? before : remote());
    const hadFocus = statusBox.contains(document.activeElement);
    keepFocus(statusBox, () => renderStatus(now));
    seg?.setValue(now.mode || 'off');
    if (rs?.state === 'on' && rs.url) toast(`Architect is now at ${rs.url}`, { kind: 'success' });
    else if (rs?.conflict && choice.id === 'replace') toast('What is shared there changed in the meantime, so nothing was removed.', { kind: 'info' });
    // The buttons are gone once it is settled: the keyboard goes on from the mode switch above.
    if (hadFocus && !statusBox.contains(document.activeElement)) seg?.querySelector('[aria-checked="true"]')?.focus({ preventScroll: true });
  }

  function choiceRow(choice) {
    const id = `remote-choice-${choice.id}`;
    // A screen reader hears the button's name, then the row's two lines: what the choice does.
    const btn = h('button', { type: 'button', class: `btn btn-sm ${choice.primary ? 'btn-primary' : 'btn-secondary'}`, 'data-focus-key': id, 'aria-describedby': `${id} ${id}-desc` }, choice.button);
    btn.addEventListener('click', () => { if (btn.getAttribute('aria-disabled') !== 'true') settle(choice, btn); });
    return row({ label: choice.label, desc: h('div', { class: 'row-desc', id: `${id}-desc` }, choice.desc), control: btn, cls: 'remote-choice', id });
  }

  function renderStatus(rs) {
    shown = JSON.stringify(rs);
    const conflict = remoteConflictView(rs, state.auth);
    const [label, dot] = conflict ? [conflict.title, 'warn'] : REMOTE_STATES[rs.state] || [rs.state || 'Off', ''];
    const kids = [h('div', { class: 'status-card-title' }, label)];
    const message = conflict ? conflict.summary : rs.message;
    if (message) kids.push(h('div', { class: 'status-card-msg' }, message));
    if (rs.actionUrl) kids.push(externalButton(rs.state === 'needs-install' ? 'Download Tailscale' : rs.state === 'needs-login' ? 'Sign in to Tailscale' : 'Open Tailscale settings', rs.actionUrl));
    const rows = [h('div', { class: 'status-card' }, h('span', { class: `dot ${dot}`.trim() }), h('div', { class: 'row-text' }, kids))];
    if (conflict) rows.push(...conflict.choices.map(choiceRow));
    if (rs.url) {
      const code = h('code', {}, rs.url);
      rows.push(row({ label: 'Address for your other devices', desc: h('div', { class: 'url-row' }, code), control: copyButton(() => rs.url, 'Copy address') }));
    }
    let note = pc ? undefined : pcOnlyNote(conflict ? conflict.pcNote : undefined);
    if (pc && conflict) {
      // The first line also says what is going on while a choice is being carried out.
      note = h('div', { class: 'group-note remote-notes' },
        h('p', { class: 'remote-wait', role: 'status' }),
        conflict.notes.map((n) => h('p', {}, n.text, n.command ? [' ', h('code', {}, n.command), n.after ? `, ${n.after}` : ''] : null)));
    }
    statusBox.replaceChildren(group('Status', rows, { note }));
  }
  renderStatus(remote());
  // Redrawn only when remote access itself has news (the status also changes for a model that
  // loads, a download…), and the keyboard stays on the card's button through a redraw.
  ctx.watch('status', () => {
    if (busy || JSON.stringify(remote()) === shown) return;
    keepFocus(statusBox, () => renderStatus(remote()));
    seg?.setValue(remote().mode || 'off');
  });

  return h('div', {}, pageHead('Remote access'),
    h('p', { class: 'page-intro' }, 'Reach Architect from your iPhone or another computer. Tailscale is a free private network between your own devices: nothing is opened to the public internet.'),
    seg ? h('div', { style: { marginBottom: '24px' } }, seg) : null,
    statusBox,
    // On a phone "this PC" would be the wrong word for the computer at home.
    group(pc ? `This ${hostWord()}` : `Your ${hostWord()}`, [row({ label: pc ? `Keep this ${hostWord()} awake` : `Keep the ${hostWord()} awake`, desc: hostIsMac() ? 'While remote access is on and the Mac is plugged in, it won’t go to sleep by itself. Closing a laptop’s lid or choosing Sleep still stops access.' : 'While remote access is on and the PC is plugged in, Windows won’t put it to sleep by itself. Closing a laptop’s lid or choosing Sleep still stops access.', control: settingSwitch('keepAwake', pc ? `Keep this ${hostWord()} awake` : `Keep the ${hostWord()} awake`) })]));
}

// ---- Machines -------------------------------------------------------------------------------

/**
 * Settings → Machines (architect.cluster): your other computers lend this one their memory, so
 * bigger models fit. Here: the memory models can use in all, the machines this one uses ("Add a
 * machine" pairs one with the code it shows), and this machine's own side: whether it lends
 * itself, its pairing code, and who may use it. A paired phone sees it all without the controls.
 */
function machinesPage(ctx) {
  const pc = !isRemoteClient();
  const body = h('div', {}, h('div', { class: 'page-loading' },
    h('div', { class: 'skeleton-block', style: { height: '112px' } }), h('div', { class: 'skeleton-block', style: { height: '56px' } })));
  let view = null;
  let shown = '';
  let deadline = 0; // when the pairing code shown stops working (Date.now() ms)
  let codeLeft = null; // the countdown under the code, while one is shown

  async function refresh() {
    try {
      paint(await api.get('/api/machines'));
    } catch (err) {
      if (!view) body.replaceChildren(errorBox(err.message, refresh));
    }
  }
  /** Show a view from the PC; the page is drawn again only when something in it changed. */
  function paint(v, force = false) {
    if (!v || typeof v !== 'object' || !v.this) return;
    view = v;
    if (v.pairing?.open) deadline = Date.now() + (v.pairing.secondsLeft || 0) * 1000;
    // (The seconds left count down by themselves: they alone don't redraw the page.)
    const sig = JSON.stringify({ ...v, pairing: v.pairing ? { ...v.pairing, secondsLeft: 0 } : null, s: state.settings?.lendMachine });
    if (sig === shown && !force) return;
    shown = sig;
    keepFocus(body, render);
  }

  function render() {
    body.replaceChildren(poolGroup(), useGroup(), lendGroup());
    tick();
  }

  function tick() {
    if (!codeLeft) return;
    const left = Math.round((deadline - Date.now()) / 1000);
    if (left <= 0) { codeLeft.replaceChildren(icon('clock', 14), 'This code has expired. Show a new one.'); return; }
    codeLeft.replaceChildren(icon('clock', 14), `Works for ${countdown(left)} more, once.`);
  }

  function poolGroup() {
    const { total, segments } = poolSegments(view);
    const label = (s) => (s.mine ? `${s.name} (this one)` : s.name);
    const bar = h('div', { class: 'pool-bar', role: 'img', 'aria-label': `Memory for models: ${segments.map((s) => `${label(s)} ${fmtGB(s.bytes)}`).join(', ')}` },
      segments.map((s, i) => h('span', { class: `pool-seg pool-c${s.mine ? 0 : 1 + ((i - 1) % 4)}`, style: { flexGrow: String(Math.max(s.share, 0.015)) } })));
    const keys = h('div', { class: 'pool-keys' }, segments.map((s, i) => h('span', { class: 'pool-key' },
      h('span', { class: `pool-swatch pool-c${s.mine ? 0 : 1 + ((i - 1) % 4)}` }), `${label(s)} · ${fmtGB(s.bytes)}`)));
    const names = (view.models || []).map((id) => (state.models?.models || []).find((m) => m.id === id)?.name || id);
    return group('Memory for models', [h('div', { class: 'pool-card' },
      h('div', { class: 'pool-total' }, fmtGB(total)),
      h('div', { class: 'row-desc' }, poolLine(view, fmtGB)),
      segments.length > 1 ? bar : null, segments.length > 1 ? keys : null)],
    { note: names.length ? `Runs across your machines: ${names.join(', ')}. Choose per model in Models → its settings → “Where it runs”.` : undefined });
  }

  function machineRow(m) {
    const st = machineState(m);
    const parts = [st.text];
    if (m.online && m.memory?.bytes) parts.push(memoryText(m.memory, fmtGB));
    if (m.state === 'installing' && m.installing?.progress) parts.push(pct(m.installing.progress));
    const desc = h('div', { class: 'row-desc machine-state' }, h('span', { class: `dot ${st.dot}`.trim(), 'aria-hidden': 'true' }), h('span', {}, parts.join(' · ')));
    let control = null;
    if (pc) {
      const sw = switchControl(m.enabled, async (v, el) => {
        try {
          paint(await api.patch(`/api/machines/${encodeURIComponent(m.id)}`, { enabled: v }), true);
        } catch (err) {
          toast(err.message, { kind: 'error' });
          el.setAttribute('aria-checked', String(!v));
        }
      }, `Use ${m.name}`);
      const remove = iconButton('trash', `Remove ${m.name}`, { tip: 'Remove', attrs: { 'data-focus-key': `remove-${m.id}` } });
      remove.addEventListener('click', () => removeMachine(m));
      control = h('div', { class: 'row-actions' }, sw, remove);
    }
    return row({ label: m.name, desc, control });
  }

  async function removeMachine(m) {
    const ok = await confirmDialog({ title: `Remove ${m.name}?`, message: `Models stop using ${m.name}, and it forgets this machine too. You can add it again later with a new code.`, confirm: 'Remove', danger: true });
    if (!ok) return;
    try {
      paint(await api.del(`/api/machines/${encodeURIComponent(m.id)}`), true);
      toast(`${m.name} removed`, { kind: 'success' });
    } catch (err) { toast(err.message, { kind: 'error' }); }
  }

  function useGroup() {
    const rows = (view.machines || []).map(machineRow);
    if (!rows.length) {
      rows.push(row({ label: 'No other machines yet', desc: pc
        ? 'Add your other Mac or PC. It needs Architect too, with “Let my other machines use this one” switched on.'
        : 'Machines are added on the computer that runs Architect.' }));
    }
    let add = null;
    if (pc) {
      add = h('button', { type: 'button', class: 'btn btn-secondary btn-sm', 'data-focus-key': 'add-machine' }, icon('plus', 14), 'Add a machine');
      add.addEventListener('click', () => openAddMachine(view, (v) => paint(v, true)));
    }
    return group('Machines this one uses', rows, {
      action: add,
      note: pc ? 'A network cable between the machines is much faster than Wi-Fi.' : pcOnlyNote('Machines can be added, removed and switched off on the computer that runs Architect.'),
    });
  }

  function lendGroup() {
    const me = view.this || {};
    const lending = !!me.lending;
    const rows = [];
    if (pc) {
      // (What the PC says, not this page's copy of the settings: it may have changed elsewhere.)
      const sw = switchControl(lending, (v, el) => {
        saveSettings({ lendMachine: v }).then(refresh).catch(() => el.setAttribute('aria-checked', String(!v)));
      }, 'Let my other machines use this one');
      rows.push(row({ label: 'Let my other machines use this one', desc: 'They can run part of a big model here. Only machines you pair with a code can, one at a time.', control: sw }));
    } else {
      rows.push(row({ label: 'Lends itself to your other machines', desc: lending ? 'On' : 'Off' }));
    }
    if (lending && me.lendingError) rows.push(h('div', { class: 'warn-card', role: 'note' }, icon('warning', 16), h('div', {}, me.lendingError)));
    if (lending && pc && view.pairing) rows.push(pairingRow(me));
    for (const u of view.users || []) rows.push(userRow(u));
    if (pc && lending && me.canLendMemory) rows.push(memoryRow(me));
    if (pc) rows.push(nameRow(me));
    if (pc && (me.cacheBytes || lending)) rows.push(cacheRow(me));
    return group('This machine', rows, { note: lending ? `Others see it as “${me.name}”, ${memoryText(me.memory, fmtGB)}.` : undefined });
  }

  function pairingRow(me) {
    codeLeft = null;
    if (!view.pairing.open) {
      const show = h('button', { type: 'button', class: 'btn btn-secondary btn-sm', 'data-focus-key': 'show-code' }, 'Show pairing code');
      show.addEventListener('click', async () => {
        show.disabled = true;
        try { paint(await api.post('/api/machines/pairing', {}), true); } catch (err) { toast(err.message, { kind: 'error' }); show.disabled = false; }
      });
      return row({ label: 'Pair a machine', desc: 'Shows a code to type on the machine that will use this one.', control: show });
    }
    const hide = h('button', { type: 'button', class: 'btn btn-ghost btn-sm', 'data-focus-key': 'hide-code' }, 'Hide code');
    hide.addEventListener('click', async () => {
      try { paint(await api.del('/api/machines/pairing'), true); } catch (err) { toast(err.message, { kind: 'error' }); }
    });
    codeLeft = h('div', { class: 'pair-expiry' });
    const where = (me.addresses || []).map((a) => (me.port && me.port !== 8688 ? `${a}:${me.port}` : a));
    return h('div', { class: 'row machine-pairing' }, h('div', { class: 'row-text' },
      h('div', { class: 'row-label' }, 'Type this code on your other machine'),
      h('div', { class: 'pair-code', 'aria-live': 'polite' }, view.pairing.code),
      codeLeft,
      h('div', { class: 'row-desc' }, `There: Settings → Machines → Add a machine${where.length ? `. If this one isn’t listed, its address is ${where.join(' or ')}` : ''}.`)),
    h('div', { class: 'row-control' }, hide));
  }

  function userRow(u) {
    const desc = u.active ? 'Using this machine now' : `May use this machine · paired ${timeAgo(u.pairedAt)}`;
    let control = null;
    if (pc) {
      control = iconButton('trash', `Stop ${u.name} using this machine`, { tip: 'Remove', attrs: { 'data-focus-key': `forget-${u.id}` } });
      control.addEventListener('click', async () => {
        const ok = await confirmDialog({ title: `Stop ${u.name} using this machine?`, message: `${u.name} can’t use this machine any more until you pair them again.`, confirm: 'Remove', danger: true });
        if (!ok) return;
        try { paint(await api.del(`/api/machines/users/${encodeURIComponent(u.id)}`), true); } catch (err) { toast(err.message, { kind: 'error' }); }
      });
    }
    return row({ label: u.name, desc, control });
  }

  function memoryRow(me) {
    // With an NVIDIA card, rpc-server can offer the computer's memory as well as the card's.
    const sw = switchControl(!!me.lendMemory, (v, el) => {
      saveSettings({ lendMemory: v }).then(refresh).catch(() => el.setAttribute('aria-checked', String(!v)));
    }, 'Lend this computer’s memory too');
    const extra = me.ramBytes ? ` (about ${fmtGB(me.ramBytes * 0.7)})` : '';
    return row({ label: 'Lend this computer’s memory too', desc: `Besides the graphics card, your other machines can use this computer’s memory${extra} for a model. Much bigger models fit, but answers come more slowly. Best when nobody needs this computer for other work.`, control: sw });
  }

  function nameRow(me) {
    const input = h('input', { class: 'input', type: 'text', value: state.settings?.machineName || '', placeholder: me.name || 'This computer', maxlength: '60', 'aria-labelledby': 'set-machine-name', autocomplete: 'off', 'data-focus-key': 'machine-name' });
    let t = null;
    const save = () => {
      clearTimeout(t);
      const v = input.value.trim();
      if (v !== (state.settings?.machineName || '')) saveSettings({ machineName: v }).then(refresh).catch(() => {});
    };
    input.addEventListener('input', () => { clearTimeout(t); t = setTimeout(save, 800); });
    input.addEventListener('blur', save);
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); save(); input.blur(); } });
    return row({ label: 'This machine’s name', id: 'set-machine-name', desc: 'How your other machines show it.', control: input, cls: 'wrap-control' });
  }

  function cacheRow(me) {
    const del = h('button', { type: 'button', class: 'btn btn-secondary btn-sm', disabled: !me.cacheBytes, 'data-focus-key': 'clear-cache' }, 'Delete');
    del.addEventListener('click', async () => {
      const ok = await confirmDialog({ title: 'Delete the model parts kept here?', message: `This frees ${fmtBytes(me.cacheBytes)}. The next time another machine uses this one, it sends them again (slower once).`, confirm: 'Delete', danger: true });
      if (!ok) return;
      try { paint(await api.del('/api/machines/cache'), true); toast('Deleted', { kind: 'success' }); } catch (err) { toast(err.message, { kind: 'error' }); }
    });
    return row({ label: 'Model parts kept here', desc: me.cacheBytes ? `${fmtBytes(me.cacheBytes)}. Kept so a model starts faster the next time.` : 'None yet.', control: del });
  }

  refresh();
  const timer = setInterval(() => { tick(); }, 1000);
  const poll = setInterval(refresh, 5000);
  ctx.cleanup(() => { clearInterval(timer); clearInterval(poll); });
  // News from the PC (a machine became ready, lending was switched on): look again at once.
  let last = JSON.stringify(state.status?.machines || {});
  ctx.watch('status', () => {
    const now = JSON.stringify(state.status?.machines || {});
    if (now !== last) { last = now; refresh(); }
  });
  ctx.watch('settings', () => { if (view && !!state.settings?.lendMachine !== !!view.this?.lending) refresh(); });

  return h('div', {}, pageHead('Machines'),
    h('p', { class: 'page-intro' }, 'Join your computers so their memory adds up and bigger models fit. Every machine runs Architect, on the same home network. A model too big for one machine runs across them.'),
    body);
}

/**
 * "Add a machine": pick one found on the network (or type its address) and type the code it
 * shows. done(view) gets the Machines page's new view once it is paired.
 */
function openAddMachine(view, done) {
  const id = `dlg-${Math.random().toString(36).slice(2, 8)}`;
  const address = h('input', { class: 'input', type: 'text', placeholder: 'For example 192.168.1.20 or mac-mini.local', maxlength: '255', autocomplete: 'off', spellcheck: 'false', autocapitalize: 'off' });
  const code = h('input', { class: 'input mono', type: 'text', inputmode: 'numeric', placeholder: '123 456', maxlength: '7', autocomplete: 'one-time-code', spellcheck: 'false' });
  const error = h('p', { class: 'form-error', role: 'alert', hidden: true });
  const foundBox = h('div', { class: 'found-list', 'aria-live': 'polite' });
  const okBtn = h('button', { type: 'submit', class: 'btn btn-primary' }, 'Pair');
  const cancelBtn = h('button', { type: 'button', class: 'btn btn-secondary' }, 'Cancel');
  const form = h('form', { class: 'dialog add-machine', 'aria-labelledby': id, novalidate: true },
    h('h2', { id }, 'Add a machine'),
    h('ol', { class: 'add-machine-steps' },
      h('li', {}, 'On the other machine, open Architect, then Settings → Machines.'),
      h('li', {}, 'Switch on “Let my other machines use this one”, then press “Show pairing code”.'),
      h('li', {}, 'Pick it below (or type its address), and type the code it shows.')),
    h('div', { class: 'field' }, h('span', { class: 'field-label' }, 'Found on your network'), foundBox),
    h('label', { class: 'field' }, h('span', { class: 'field-label' }, 'Its address'), address),
    h('label', { class: 'field' }, h('span', { class: 'field-label' }, 'Pairing code'), code),
    error,
    h('div', { class: 'dialog-actions' }, cancelBtn, okBtn));
  let added = null;
  const before = new Set((view.machines || []).map((m) => m.id));
  const modal = openModal(form, {
    initialFocus: address,
    onClose: () => {
      if (!added) return;
      done(added);
      const m = (added.machines || []).find((x) => !before.has(x.id));
      toast(m ? `${m.name} added` : 'Added', { kind: 'success' });
    },
  });
  const showError = (text) => { error.textContent = text; error.hidden = !text; };

  function paintFound(list) {
    const again = h('button', { type: 'button', class: 'btn btn-ghost btn-sm' }, icon('refresh', 14), 'Search again');
    again.addEventListener('click', search);
    if (!list.length) {
      foundBox.replaceChildren(h('p', { class: 'row-desc' }, 'None found. Check that the other machine lends itself, or type its address below.'), again);
      return;
    }
    const buttons = list.map((f) => {
      const b = h('button', { type: 'button', class: 'found-machine', 'aria-pressed': String(address.value === f.address) },
        icon('monitor', 16), h('span', { class: 'found-name' }, f.name),
        h('span', { class: 'row-desc' }, `${osName(f.os)} · ${f.address}${f.pairing ? ' · showing a code' : ''}`));
      b.addEventListener('click', () => {
        address.value = f.address;
        for (const x of buttons) x.setAttribute('aria-pressed', String(x === b));
        showError('');
        code.focus();
      });
      return b;
    });
    foundBox.replaceChildren(...buttons, again);
  }
  async function search() {
    foundBox.replaceChildren(h('p', { class: 'row-desc' }, h('span', { class: 'spinner', 'aria-hidden': 'true' }), ' Looking for your machines…'));
    try {
      const v = await api.post('/api/machines/search', {});
      paintFound(v.found || []);
    } catch (err) {
      foundBox.replaceChildren(h('p', { class: 'row-desc' }, err.message));
    }
  }
  code.addEventListener('input', () => { code.value = formatCodeInput(code.value); showError(''); });
  address.addEventListener('input', () => {
    showError('');
    for (const x of foundBox.querySelectorAll('.found-machine')) x.setAttribute('aria-pressed', 'false');
  });
  cancelBtn.addEventListener('click', () => modal.close());
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const where = address.value.trim();
    const digits = codeDigits(code.value);
    if (!where) { showError('Pick the machine above, or type its address.'); address.focus(); return; }
    if (!digits) { showError('Type the six-digit code the other machine shows.'); code.focus(); return; }
    okBtn.disabled = true;
    okBtn.replaceChildren(h('span', { class: 'spinner', 'aria-hidden': 'true' }), 'Pairing…');
    try {
      added = await api.post('/api/machines', { address: where, code: digits });
      modal.close();
    } catch (err) {
      showError(err.message);
      okBtn.disabled = false;
      okBtn.replaceChildren('Pair');
      code.focus();
      code.select();
    }
  });
  search();
}

// ---- Tools ----------------------------------------------------------------------------------

const WEB_PRIVACY = 'When web search is on in a chat, the words the model searches for are sent to a search service (DuckDuckGo, or Mojeek, Wikipedia, or your own SearXNG), and the sites it reads see your internet address, just as when you browse. Your chats stay on this PC. Every search and every page it reads is shown in the chat.';
const WEB_OFFLINE = "This PC doesn't seem to be connected to the internet.";
const PROVIDER_DOTS = { ok: 'ok', resting: 'warn', error: 'err' };

/** On a paired device a PC-only switch is shown as its state in words. */
// ---- Memory ---------------------------------------------------------------------------------

/** Settings → Memory: the two switches, what is remembered, and what Architect learned lately. */
function memoryPage(ctx) {
  const summary = h('div', { class: 'row-desc', 'aria-live': 'polite' }, 'Loading…');
  const openBtn = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, 'View and edit');
  const recentBody = h('div', { class: 'group-body' });
  const recentGroup = h('section', { class: 'group', hidden: true }, h('div', { class: 'group-label' }, h('span', {}, MEMORY_T.recent)), recentBody);
  let seq = 0;
  async function load() {
    const mine = ++seq;
    try {
      const memory = await loadMemory('app');
      if (mine !== seq) return;
      const line = memoryLine(memory);
      const learning = state.status?.memory?.learning === true;
      summary.textContent = [line || 'Nothing is remembered yet.', learning ? MEMORY_T.learning : ''].filter(Boolean).join(' ');
      const recent = recentOf(memory, 6);
      recentGroup.hidden = !recent.length;
      recentBody.replaceChildren(...recent.map((r) => row({
        label: h('div', { class: 'row-label' }, r.verb, r.subject ? h('span', { class: 'mem-set-subject' }, ` · ${r.subject}`) : null),
        desc: h('div', { class: 'row-desc' }, r.fact ? h('div', {}, r.fact) : null,
          h('div', { class: 'mem-set-from' }, [r.from ? `From “${r.from}”` : '', r.at ? timeAgo(r.at) : ''].filter(Boolean).join(' · '))),
      })));
    } catch (err) {
      if (mine !== seq) return;
      summary.textContent = err.message;
    }
  }
  openBtn.addEventListener('click', () => openMemory({ scope: 'app', onChange: load }));
  let version = state.status?.memory?.version;
  let learning = state.status?.memory?.learning;
  ctx.watch('status', () => {
    const m = state.status?.memory || {};
    if (m.version === version && m.learning === learning) return;
    version = m.version;
    learning = m.learning;
    load();
  });
  load();
  return h('div', {}, pageHead('Memory'),
    group('Memory', [
      row({ label: 'Remember across chats', desc: 'Architect reads its memory before it answers, in every chat and with every model. Everything stays on your PC.', control: settingSwitch('memory', 'Remember across chats') }),
      row({ label: 'Learn from chats', desc: 'After a reply, Architect notes down lasting things you told it, such as your work or how you like answers. Passwords and codes are never kept.', control: settingSwitch('memoryAuto', 'Learn from chats') }),
    ]),
    group('What Architect remembers', [row({ label: MEMORY_T.appTitle, desc: summary, control: openBtn })],
      { note: 'Each project also has a memory of its own, on the project’s page. Its threads and chats share it.' }),
    recentGroup);
}

function stateText(on) {
  return h('span', { class: 'row-value' }, on ? 'On' : 'Off');
}

function toolsPage(ctx) {
  const s = state.settings || {};
  const pc = !isRemoteClient();
  let searx = null;
  if (pc) {
    searx = h('input', { class: 'input mono', type: 'url', value: s.searxngUrl || '', placeholder: 'http://127.0.0.1:8888', maxlength: '300', 'aria-labelledby': 'set-searxng', spellcheck: 'false', autocomplete: 'off' });
    const saveSearx = () => {
      const v = searx.value.trim();
      if (v === (state.settings?.searxngUrl || '')) return;
      searx.classList.remove('is-invalid');
      saveSettings({ searxngUrl: v }).catch(() => searx.classList.add('is-invalid'));
    };
    searx.addEventListener('blur', saveSearx);
    searx.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); saveSearx(); } });
    searx.addEventListener('input', () => searx.classList.remove('is-invalid'));
  }
  const web = group('Web search', [
    row({ label: 'Web search', desc: 'Lets the model look things up on the internet in chats where you switch it on.', control: pc ? settingSwitch('webSearch', 'Web search') : stateText(s.webSearch !== false) }),
    row({ label: 'On in new chats', desc: 'New chats start with web search switched on.', control: pc ? settingSwitch('webSearchDefault', 'On in new chats') : stateText(s.webSearchDefault === true) }),
    pc
      ? row({ label: 'Your own SearXNG address (optional)', id: 'set-searxng', desc: 'If you run SearXNG, Architect searches through it first. Example: http://127.0.0.1:8888', control: searx, cls: 'wrap-control searx-row' })
      : row({ label: 'Your own SearXNG address', desc: s.searxngUrl ? h('code', { class: 'row-desc mono' }, s.searxngUrl) : 'Not set' }),
  ], { note: pc ? undefined : pcOnlyNote('You can change these on the PC running Architect.') });

  // The search services, in the order Architect tries them, and how each one did last.
  const list = h('div', { class: 'group-body', 'aria-live': 'polite' }, h('div', { class: 'row' }, h('div', { class: 'row-text' }, h('div', { class: 'skeleton-line', style: { width: '40%' } }))));
  let testBtn = null;
  function renderProviders(st) {
    const rows = [];
    if (st.offline) rows.push(h('div', { class: 'status-card' }, h('span', { class: 'dot err' }), h('div', { class: 'row-text' }, h('div', { class: 'status-card-title' }, WEB_OFFLINE))));
    for (const p of Array.isArray(st.providers) ? st.providers : []) {
      rows.push(h('div', { class: 'row provider-row' }, h('span', { class: `dot ${PROVIDER_DOTS[p.state] || ''}`.trim(), 'aria-hidden': 'true' }),
        h('div', { class: 'row-text' }, h('div', { class: 'row-desc' }, typeof p.message === 'string' && p.message ? p.message : p.name || ''))));
    }
    if (!rows.length) rows.push(h('div', { class: 'row' }, h('div', { class: 'row-text' }, h('div', { class: 'row-desc' }, 'No search service is set up.'))));
    list.replaceChildren(...rows);
  }
  async function load() {
    try {
      renderProviders(await api.get('/api/web/status'));
    } catch (err) {
      list.replaceChildren(errorBox(err.message, load));
    }
  }
  if (pc) {
    testBtn = h('button', { type: 'button', class: 'btn btn-secondary btn-sm', 'data-focus-key': 'web-test' }, 'Test search');
    testBtn.addEventListener('click', async () => {
      if (testBtn.getAttribute('aria-disabled') === 'true') return;
      testBtn.setAttribute('aria-disabled', 'true');
      testBtn.replaceChildren(h('span', { class: 'spinner', 'aria-hidden': 'true' }), 'Testing…');
      try {
        renderProviders(await api.post('/api/web/test', {}));
      } catch (err) {
        toast(err.message, { kind: 'error' });
      }
      testBtn.removeAttribute('aria-disabled');
      testBtn.replaceChildren('Test search');
    });
  }
  const services = h('section', { class: 'group' }, h('div', { class: 'group-label' }, h('span', {}, 'Search services'), testBtn), list,
    h('p', { class: 'group-note' }, pc ? 'Architect tries them in this order. “Test search” asks each one once.' : 'Architect tries them in this order.'));
  load();
  ctx.watch('settings', () => {
    // Changed somewhere else (the tray, another device): the switches follow.
    const now = state.settings || {};
    for (const [key, label] of [['webSearch', 'Web search'], ['webSearchDefault', 'On in new chats']]) {
      const sw = web.querySelector(`.switch[aria-label="${label}"]`);
      if (sw) sw.setAttribute('aria-checked', String(key === 'webSearch' ? now[key] !== false : now[key] === true));
    }
    if (searx && document.activeElement !== searx) searx.value = now.searxngUrl || '';
  });
  const screen = screenSettings(ctx, { row, group, selectControl, pcOnlySection, saveSettings });
  const artifacts = hasFeature('artifacts') ? group('Artifacts', [
    row({ label: 'Artifacts', desc: 'Pages, documents and programs the model writes open beside the chat, where you can preview, edit and download them.', control: settingSwitch('artifacts', 'Artifacts') }),
  ]) : null;
  return h('div', {}, pageHead('Tools'), h('p', { class: 'page-intro' }, WEB_PRIVACY), web, services, artifacts, screen);
}

// ---- Voice ----------------------------------------------------------------------------------

const VOICE_QUALITY = [
  { value: 'auto', label: 'Automatic' }, { value: 'fast', label: 'Fast' }, { value: 'balanced', label: 'Balanced' }, { value: 'best', label: 'Best' },
];
const VOICE_DEVICE = [{ value: 'auto', label: 'Automatic' }, { value: 'gpu', label: 'Graphics card' }, { value: 'cpu', label: 'Processor' }];
const VOICE_LANGUAGES = [['auto', 'Detect automatically'], ['en', 'English'], ['es', 'Spanish'], ['fr', 'French'], ['de', 'German'], ['it', 'Italian'],
  ['pt', 'Portuguese'], ['nl', 'Dutch'], ['sv', 'Swedish'], ['da', 'Danish'], ['no', 'Norwegian'], ['fi', 'Finnish'], ['pl', 'Polish'], ['cs', 'Czech'],
  ['el', 'Greek'], ['tr', 'Turkish'], ['ru', 'Russian'], ['uk', 'Ukrainian'], ['ar', 'Arabic'], ['he', 'Hebrew'], ['hi', 'Hindi'], ['ja', 'Japanese'],
  ['ko', 'Korean'], ['zh', 'Chinese'], ['vi', 'Vietnamese'], ['th', 'Thai'], ['id', 'Indonesian'], ['ms', 'Malay'], ['tl', 'Tagalog'], ['ro', 'Romanian'],
  ['hu', 'Hungarian']].map(([value, label]) => ({ value, label }));
const QUALITY_DESC = {
  fast: 'Fast: quick on any PC, a little less accurate.',
  balanced: 'Balanced: accurate, and quick enough on a good processor.',
  best: 'Best: the most accurate, close to the Claude app. Needs a graphics card to keep up.',
};

const SPEAK_SPEED = [{ value: 'slow', label: 'Slow' }, { value: 'unhurried', label: 'Unhurried' }, { value: 'natural', label: 'Natural' }, { value: 'brisk', label: 'Brisk' }];
const TALK_MODE = [{ value: 'hands-free', label: 'Hands-free' }, { value: 'push', label: 'Hold to talk' }];
const TALK_MODE_DESC = {
  'hands-free': 'Hands-free: talk whenever you like; Architect answers when you pause.',
  push: 'Hold to talk: hold the circle (or Space on a keyboard) while you talk, and let go to send.',
};
const ACCENT_NAMES = { us: 'American', gb: 'British' };
export const VOICE_SAMPLE = 'Hello, I’m Architect. This is how I sound when I answer you.';

/** Settings → Voice: whether the microphone is shown, the one-time download, quality, language. */
function voicePage(ctx) {
  const box = h('div', {});
  let lastKey = '';
  let sampling = ''; // the voice whose sample is playing
  const sampler = new Speaker({
    onState: (st) => { if (st === 'idle' && sampling) { sampling = ''; lastKey = ''; render(); } },
    onError: (message) => toast(message, { kind: 'error' }),
  });
  ctx.cleanup(() => sampler.close());

  function playSample(id) {
    if (sampling === id) { sampler.stop(); return; }
    sampler.unlock(); // (from the click: phones allow sound only after one)
    sampler.stop();
    sampling = id;
    sampler.say(VOICE_SAMPLE, { voice: id, speed: state.settings?.speakSpeed || 'unhurried', language: 'en' });
    sampler.end();
    lastKey = '';
    render();
  }

  function speechCard(sp, pc) {
    if (sp.state === 'ready') {
      const chosen = (sp.voices || []).find((x) => x.id === sp.voice);
      return h('div', { class: 'status-card' }, h('span', { class: 'dot ok' }),
        h('div', { class: 'row-text' }, h('div', { class: 'status-card-title' }, 'Ready'),
          h('div', { class: 'status-card-msg' }, `Architect speaks${chosen ? ` as ${chosen.name}` : ''} on ${pc ? 'this PC' : 'your PC'}${sp.running ? ', loaded now' : ''}. Press the sound-wave button in the message box to talk, or Read aloud under a reply.`)));
    }
    if (sp.state === 'installing') {
      const cancel = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, 'Cancel');
      cancel.addEventListener('click', () => api.post('/api/speech/install/cancel', {}).catch((err) => toast(err.message, { kind: 'error' })));
      return h('div', { class: 'status-card' }, h('span', { class: 'dot warn pulse' }),
        h('div', { class: 'row-text', style: { flex: '1' } }, h('div', { class: 'status-card-title' }, 'Getting Architect’s voice ready'),
          h('div', { class: 'card-progress-text' }, h('span', {}, sp.message || 'Downloading…'), h('span', {}, pct(sp.progress))),
          progressBar(sp.progress || 0, 'thick', 'Downloading Architect’s voice')), cancel);
    }
    if (sp.state === 'unavailable') {
      return h('div', { class: 'status-card' }, h('span', { class: 'dot err' }),
        h('div', { class: 'row-text' }, h('div', { class: 'status-card-title' }, 'Not available'), h('div', { class: 'status-card-msg' }, sp.message || '')));
    }
    const dl = h('button', { type: 'button', class: 'btn btn-primary btn-sm', 'data-focus-key': 'speech-install' }, icon('download', 14), sp.state === 'failed' ? 'Try again' : 'Download');
    dl.addEventListener('click', async () => {
      try { await api.post('/api/speech/install', {}); } catch (err) { toast(err.message, { kind: 'error' }); }
    });
    return h('div', { class: 'status-card' }, h('span', { class: `dot ${sp.state === 'failed' ? 'err' : ''}`.trim() }),
      h('div', { class: 'row-text' }, h('div', { class: 'status-card-title' }, sp.state === 'failed' ? 'The download didn’t finish' : 'One-time download needed'),
        h('div', { class: 'status-card-msg' }, `${sp.state === 'failed' && sp.message ? `${sp.message} ` : ''}Architect downloads its voice once${sp.downloadMB ? `, about ${fmtMB(sp.downloadMB)}` : ''}. It speaks English and Chinese; another language gets a small voice of its own the first time Architect needs it.`)), dl);
  }

  /** The voices, each with a sample to hear; choosing one also plays it. */
  function voiceList(sp) {
    const ready = sp.state === 'ready';
    const chosenId = state.settings?.speakVoice || sp.voice || 'af_heart';
    const list = h('div', { class: 'voice-list', role: 'radiogroup', 'aria-label': 'Architect’s voice' });
    let sync = () => {};
    for (const v of sp.voices || []) {
      const pick = h('button', { type: 'button', class: 'voice-pick', role: 'radio', 'aria-checked': String(v.id === chosenId), 'data-focus-key': `voice:${v.id}` },
        h('span', { class: 'choice-radio' }),
        h('span', { class: 'voice-text' }, h('span', { class: 'voice-name' }, v.name),
          h('span', { class: 'voice-desc' }, [v.description, /British/.test(v.description) ? '' : ACCENT_NAMES[v.accent] || ''].filter(Boolean).join(', '))));
      pick.addEventListener('click', () => {
        for (const p of list.querySelectorAll('.voice-pick')) p.setAttribute('aria-checked', String(p === pick));
        sync();
        if (ready) playSample(v.id);
        if ((state.settings?.speakVoice || 'af_heart') === v.id) return;
        saveSettings({ speakVoice: v.id }).catch(() => { lastKey = ''; render(); });
      });
      const playing = sampling === v.id;
      const play = h('button', {
        type: 'button', class: 'icon-btn sm voice-play', 'aria-label': playing ? `Stop ${v.name}’s sample` : `Hear ${v.name}`,
        'aria-pressed': String(playing), 'data-focus-key': `voice-play:${v.id}`, 'data-tip': ready ? (playing ? 'Stop' : 'Hear this voice') : 'Download Architect’s voice first',
        disabled: !ready,
      }, icon(playing ? 'stop' : 'speaker', 15));
      play.addEventListener('click', () => playSample(v.id));
      list.appendChild(h('div', { class: `voice-item${playing ? ' is-playing' : ''}` }, pick, play));
    }
    sync = radioKeys(list);
    return list;
  }

  function render() {
    const s = state.settings || {};
    const v = state.status?.voice || {};
    const sp = state.status?.speech || null;
    const talk = hasFeature('talk') && !!sp;
    const pc = !isRemoteClient();
    const key = JSON.stringify([v.state, Math.round((v.progress || 0) * 100), v.message, v.quality, v.device, v.running, v.note, v.downloadMB, s.voice, s.voiceQuality, s.voiceLanguage, s.voiceDevice, pc,
      talk && [sp.state, Math.round((sp.progress || 0) * 100), sp.message, sp.running, sp.downloadMB, sp.voice, (sp.voices || []).length, s.talk, s.speakVoice, s.speakSpeed, s.talkMode, s.talkInterrupt, sampling]]);
    if (key === lastKey) return;
    lastKey = key;

    const where = v.device === 'gpu' ? 'on the graphics card' : 'on the processor';
    let card;
    if (v.state === 'ready') {
      card = h('div', { class: 'status-card' }, h('span', { class: 'dot ok' }),
        h('div', { class: 'row-text' }, h('div', { class: 'status-card-title' }, 'Ready'),
          h('div', { class: 'status-card-msg' }, `${v.model || 'Voice'} model, ${where}${v.running ? ', loaded now' : ''}. Press the microphone in the message box and talk.`)));
    } else if (v.state === 'installing') {
      const cancel = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, 'Cancel');
      cancel.addEventListener('click', () => api.post('/api/voice/install/cancel', {}).catch((err) => toast(err.message, { kind: 'error' })));
      card = h('div', { class: 'status-card' }, h('span', { class: 'dot warn pulse' }),
        h('div', { class: 'row-text', style: { flex: '1' } }, h('div', { class: 'status-card-title' }, 'Getting voice typing ready'),
          h('div', { class: 'card-progress-text' }, h('span', {}, v.message || 'Downloading…'), h('span', {}, pct(v.progress))),
          progressBar(v.progress || 0, 'thick', 'Downloading voice typing')), cancel);
    } else if (v.state === 'unavailable') {
      card = h('div', { class: 'status-card' }, h('span', { class: 'dot err' }),
        h('div', { class: 'row-text' }, h('div', { class: 'status-card-title' }, 'Not available'), h('div', { class: 'status-card-msg' }, v.message || '')));
    } else {
      const dl = h('button', { type: 'button', class: 'btn btn-primary btn-sm', 'data-focus-key': 'voice-install' }, icon('download', 14), v.state === 'failed' ? 'Try again' : 'Download');
      dl.addEventListener('click', async () => {
        try { await api.post('/api/voice/install', {}); } catch (err) { toast(err.message, { kind: 'error' }); }
      });
      card = h('div', { class: 'status-card' }, h('span', { class: `dot ${v.state === 'failed' ? 'err' : ''}`.trim() }),
        h('div', { class: 'row-text' }, h('div', { class: 'status-card-title' }, v.state === 'failed' ? 'The download didn’t finish' : 'One-time download needed'),
          h('div', { class: 'status-card-msg' }, `${v.state === 'failed' && v.message ? `${v.message} ` : ''}Architect downloads a speech recognizer (whisper.cpp) and the ${v.model || ''} voice model${v.downloadMB ? `, about ${fmtMB(v.downloadMB)}` : ''}. It runs on your PC.`)), dl);
    }

    const quality = segmented(VOICE_QUALITY, s.voiceQuality || 'auto',
      (val) => saveSettings({ voiceQuality: val }).catch(() => quality.setValue(state.settings?.voiceQuality || 'auto')), { label: 'Quality' });
    const language = selectControl(VOICE_LANGUAGES, s.voiceLanguage || 'auto',
      (val) => saveSettings({ voiceLanguage: val }).catch(() => language.setValue(state.settings?.voiceLanguage || 'auto')), 'Language');
    const device = pc ? segmented(VOICE_DEVICE, s.voiceDevice || 'auto',
      (val) => saveSettings({ voiceDevice: val }).catch(() => device.setValue(state.settings?.voiceDevice || 'auto')), { label: 'Runs on' }) : null;
    const autoDesc = `Automatic picks the best model this PC can run while you talk${v.quality ? `: ${QUALITY_NAMES[v.quality] || v.quality} here` : ''}.`;

    let talkGroups = [];
    if (talk) {
      const speed = segmented(SPEAK_SPEED, s.speakSpeed || 'unhurried',
        (val) => saveSettings({ speakSpeed: val }).catch(() => speed.setValue(state.settings?.speakSpeed || 'unhurried')), { label: 'Speed' });
      const mode = segmented(TALK_MODE, s.talkMode || 'hands-free',
        (val) => saveSettings({ talkMode: val }).catch(() => mode.setValue(state.settings?.talkMode || 'hands-free')), { label: 'Taking turns' });
      talkGroups = [
        group('Voice conversations', [
          speechCard(sp, pc),
          row({ label: 'Voice conversations', desc: 'The sound-wave button in the message box, and Read aloud under replies.', control: settingSwitch('talk', 'Voice conversations') }),
          row({ label: 'Taking turns', desc: TALK_MODE_DESC[s.talkMode] || TALK_MODE_DESC['hands-free'], control: mode, cls: 'wrap-control' }),
          row({ label: 'Interrupt by talking', desc: 'Start talking while Architect speaks and it stops to listen. If it hears itself through your speakers, use headphones or turn this off.', control: settingSwitch('talkInterrupt', 'Interrupt by talking') }),
        ]),
        group('Architect’s voice', [
          (sp.voices || []).length ? voiceList(sp) : null,
          row({ label: 'Speed', desc: 'How fast Architect speaks. Unhurried suits a calm voice; Natural is everyday speech.', control: speed, cls: 'wrap-control' }),
        ], { note: sp.state === 'ready' ? undefined : 'You can hear the voices once Architect’s voice is downloaded.' }),
      ];
    }

    const parts = [pageHead('Voice'),
      h('p', { class: 'page-intro' }, talk
        ? 'Talk with Architect hands-free, or speak instead of typing. Your words are written down on your PC with whisper.cpp and Architect answers aloud with a voice that also runs there: your voice never leaves it.'
        : 'Speak instead of typing: press the microphone in the message box, talk as long as you like, and your words appear as you go. Everything is turned into text on your PC with whisper.cpp; your voice never leaves it.'),
      ...talkGroups,
      v.note ? h('div', { class: 'warn-card', role: 'status' }, icon('warning', 16), h('div', {}, v.note)) : null,
      group('Voice typing', [
        card,
        row({ label: 'Microphone in the message box', desc: talk ? 'Show the microphone button on every device. Voice conversations use voice typing to hear you, so they need it on too.' : 'Show the microphone button on every device.', control: settingSwitch('voice', 'Microphone in the message box') }),
        row({ label: 'Quality', desc: QUALITY_DESC[s.voiceQuality] || autoDesc, control: quality, cls: 'wrap-control' }),
        row({ label: 'Language', desc: 'The language you speak. Automatic detection works for most languages; choosing yours makes short phrases more accurate.', control: language }),
        device ? row({ label: 'Runs on', desc: 'A graphics card is much faster. Voice typing frees its memory after 10 minutes without use.', control: device, cls: 'wrap-control' }) : null,
      ], { note: pc ? undefined : pcOnlyNote('You can choose where voice typing runs on the PC running Architect.') }),
    ];
    const removable = [];
    if (pc && v.state && v.state !== 'unavailable' && v.state !== 'installing') {
      const remove = h('button', { type: 'button', class: 'btn btn-danger btn-sm', 'aria-label': 'Remove voice typing' }, icon('trash', 14), 'Remove');
      remove.addEventListener('click', async () => {
        const ok = await confirmDialog({ title: 'Remove voice typing?', message: 'The speech recognizer and voice models are deleted from this PC. You can download them again at any time.', confirm: 'Remove', danger: true });
        if (!ok) return;
        try { await api.del('/api/voice'); toast('Voice typing was removed.'); } catch (err) { toast(err.message, { kind: 'error' }); }
      });
      removable.push(row({ label: 'Speech recognizer and voice models', desc: 'Voice typing. Free the disk space they use.', control: remove }));
    }
    if (pc && talk && sp.state && sp.state !== 'unavailable' && sp.state !== 'installing') {
      const remove = h('button', { type: 'button', class: 'btn btn-danger btn-sm', 'aria-label': 'Remove Architect’s voice' }, icon('trash', 14), 'Remove');
      remove.addEventListener('click', async () => {
        const ok = await confirmDialog({ title: 'Remove Architect’s voice?', message: 'Its voices are deleted from this PC. Voice conversations and Read aloud ask to download it again when you next use them.', confirm: 'Remove', danger: true });
        if (!ok) return;
        sampler.stop();
        try { await api.del('/api/speech'); toast('Architect’s voice was removed.'); } catch (err) { toast(err.message, { kind: 'error' }); }
      });
      removable.push(row({ label: 'Architect’s voice', desc: 'Voice conversations and Read aloud. Free the disk space its voices use.', control: remove }));
    }
    if (removable.length) parts.push(group('Downloads', removable));
    keepFocus(box, () => box.replaceChildren(...parts.filter(Boolean)));
  }
  ctx.watch('status settings', render);
  render();
  return box;
}
const QUALITY_NAMES = { fast: 'Fast', balanced: 'Balanced', best: 'Best' };

// ---- llama.cpp ------------------------------------------------------------------------------

/**
 * One `llama-server --list-devices` line in plain words:
 * "CUDA0: NVIDIA GeForce RTX 4070 (12281 MiB, 11034 MiB free)" -> name "NVIDIA GeForce RTX 4070",
 * detail "12 GB · 10.8 GB free · CUDA". Lines in another format are shown as they are.
 */
export function describeDevice(line) {
  const m = /^\s*([A-Za-z]+)(\d*)\s*:\s*(.+?)\s*\(\s*(\d+)\s*MiB\s*,\s*(\d+)\s*MiB\s+free\s*\)\s*$/i.exec(line || '');
  if (!m) return { name: String(line || '').trim(), detail: '' };
  const MiB = 1024 * 1024;
  const api = { cuda: 'CUDA', vulkan: 'Vulkan', rocm: 'ROCm', hip: 'ROCm', sycl: 'SYCL', metal: 'Metal', cpu: 'CPU' }[m[1].toLowerCase()] || m[1];
  return { name: m[3], detail: `${fmtGB(Number(m[4]) * MiB)} · ${fmtGB(Number(m[5]) * MiB)} free · ${api}` };
}

function enginePage(ctx) {
  const box = h('div', {}, loadingPage('llama.cpp'));
  let info = null;
  let backend = 'auto';
  let lastKey = '';
  let installing = null; // {msg, percent, bar} while an install shows its progress

  function render() {
    if (!info) return;
    // Installing or updating llama.cpp is PC-only: elsewhere the page shows what's installed.
    const pc = !isRemoteClient();
    const es = { ...(info.status || {}), ...(state.status?.engine || {}) };
    const isInstalling = es.state === 'installing';
    installing = isInstalling ? { msg: h('span', {}, es.message || 'Installing…'), percent: h('span', {}, pct(es.progress)), bar: progressBar(es.progress, 'thick', 'Installing llama.cpp') } : null;
    const ready = es.state === 'ready';
    const options = [{ value: 'auto', label: `Recommended${info.backends?.[0] ? ` · ${(BACKEND_LABELS[info.backends[0]] || info.backends[0]).replace(/\s*\(.*\)$/, '')}` : ''}` },
      ...(info.backends || []).map((b) => ({ value: b, label: BACKEND_LABELS[b] || b }))];
    // While it installs the button keeps keyboard focus (so it is not "disabled"); it just does nothing.
    const install = h('button', { type: 'button', class: 'btn btn-primary btn-sm', 'aria-disabled': isInstalling ? 'true' : undefined, 'data-focus-key': 'engine-install' },
      isInstalling ? 'Installing…' : ready ? (es.updateAvailable ? 'Update' : 'Reinstall') : 'Install');
    install.addEventListener('click', async () => {
      if (install.getAttribute('aria-disabled') === 'true') return;
      install.setAttribute('aria-disabled', 'true');
      let ok = true;
      try {
        await api.post('/api/engine/install', { backend });
        toast(ready ? 'Updating llama.cpp…' : 'Installing llama.cpp…', { kind: 'info' });
      } catch (err) {
        ok = false;
        toast(err.message, { kind: 'error' });
      }
      // The PC answers with a status update, which redraws this page. If none comes, give the button back.
      setTimeout(() => { if (install.isConnected) install.removeAttribute('aria-disabled'); }, ok ? 4000 : 0);
    });
    const versionLabel = ready ? `${es.version || 'Installed'}${es.backend ? ` · ${BACKEND_LABELS[es.backend] || es.backend}` : ''}` : es.state === 'missing' ? 'Not installed' : es.state === 'error' ? 'Problem' : 'Installing';
    const versionRow = row({
      label: h('div', { class: 'model-row-name engine-version' }, h('span', {}, versionLabel), es.updateAvailable ? h('span', { class: 'badge accent' }, `Update available: ${es.updateAvailable}`) : null),
      // (Ready with a message: why another build than planned is installed, or that an automatic
      // update went back to the build from before.)
      desc: es.state === 'error' ? h('span', { style: { color: 'var(--danger)' } }, es.message || 'llama.cpp has a problem.')
        : es.path ? (ready && es.message ? h('div', {}, h('div', { class: 'row-desc mono row-path', title: es.path }, es.path), h('div', { class: 'row-desc engine-note' }, es.message))
          : h('div', { class: 'row-desc mono row-path', title: es.path }, es.path))
          : (info.latest ? `Latest version: ${info.latest}` : ''),
    });
    const installRow = !pc ? null : row({
      label: 'Install or update',
      desc: installing ? h('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px', marginTop: '6px' } }, h('div', { class: 'card-progress-text' }, installing.msg, installing.percent), installing.bar)
        : 'Downloads the right llama.cpp build for this PC. Your models and chats are kept.',
      control: h('div', { style: { display: 'flex', gap: '8px' } }, selectControl(options, backend, (v) => { backend = v; }, 'Engine build'), install),
      cls: 'wrap-control',
    });
    const deviceRows = (info.devices || []).filter((l) => String(l).trim()).map((l) => {
      const d = describeDevice(l);
      return h('div', { class: 'row' }, h('span', { class: 'row-icon' }, icon('monitor', 16)), h('div', { class: 'row-text' }, h('div', { class: 'row-label' }, d.name), d.detail ? h('div', { class: 'row-desc' }, d.detail) : null));
    });
    const serverState = state.status?.server || {};
    const restart = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, icon('refresh', 14), 'Restart');
    restart.addEventListener('click', async () => {
      try { await api.post('/api/server/restart', {}); toast('Restarting llama.cpp…', { kind: 'info' }); } catch (err) { toast(err.message, { kind: 'error' }); }
    });
    const sLabel = { running: 'Running', starting: 'Starting…', restarting: 'Restarting…', stopped: 'Stopped', error: 'Stopped with a problem' }[serverState.state] || 'Unknown';
    const sDot = { running: 'ok', starting: 'warn pulse', restarting: 'warn pulse', error: 'err' }[serverState.state] || '';
    const parts = [pageHead('llama.cpp'),
      h('p', { class: 'page-intro' }, 'llama.cpp is the free, open-source engine that runs models on your PC. Architect installs and updates it for you.')];
    if (info.vcRuntimeOk === false) {
      parts.push(h('div', { class: 'warn-card', role: 'alert' }, icon('warning', 16), pc
        ? h('div', {}, 'llama.cpp needs the Microsoft Visual C++ runtime, which isn’t installed on this PC. ',
          h('a', { class: 'link-btn', href: VC_REDIST_URL, target: '_blank', rel: 'noopener noreferrer' }, 'Download it from Microsoft'), ', run it, then restart Architect.')
        : h('div', {}, 'llama.cpp needs the Microsoft Visual C++ runtime, which isn’t installed on the PC running Architect. Install it on the PC, then restart Architect.')));
    }
    const autoRow = !pc ? null : row({ label: 'Install updates by itself', desc: 'At most once a week, while you aren’t using Architect. If a new version doesn’t start, Architect goes back to the one before.', control: settingSwitch('engineAutoUpdate', 'Install updates by itself') });
    parts.push(group('Engine', [versionRow, installRow, row({ label: 'Check for updates', desc: 'Look for a newer llama.cpp once a day.', control: settingSwitch('checkUpdates', 'Check for updates') }), autoRow],
      { note: pc ? undefined : pcOnlyNote('You can install or update llama.cpp on the PC running Architect.') }));
    parts.push(group('Server', [row({ label: h('div', { class: 'model-row-name' }, h('span', { class: `dot ${sDot}` }), h('span', {}, sLabel)), desc: serverState.message || 'The background program that runs the model.', control: restart })]));
    parts.push(group('Graphics devices', deviceRows.length ? deviceRows : [row({ label: 'No graphics card found', desc: 'Models will run on the processor, which is slower.' })]));
    // The PC says where its classic page is ("" when it couldn't be started, e.g. the port is in use
    // by another program). A PC that doesn't say yet uses the usual address.
    const classic = typeof info.classicUrl === 'string' ? info.classicUrl : 'http://127.0.0.1:8687/';
    if (pc && /^https?:\/\//.test(classic)) {
      parts.push(group('Classic Llama Chat', [row({ label: 'llama.cpp’s own chat page', desc: 'The original web page that comes with llama.cpp. Only on this PC.', control: externalButton('Open', classic) })]));
    }
    keepFocus(box, () => box.replaceChildren(...parts));
  }
  async function load() {
    try {
      info = await api.get('/api/engine');
      render();
    } catch (err) {
      box.replaceChildren(pageHead('llama.cpp'), errorBox(err.message, load));
    }
  }
  load();
  ctx.watch('status', () => {
    const es = state.status?.engine || {};
    const sv = state.status?.server || {};
    // The page is rebuilt when something changes state. An install's progress (several updates a
    // second) is written into the row that shows it, so the rest of the page stays usable.
    const key = `${es.state}|${es.state === 'installing' ? '' : es.message}|${es.updateAvailable || ''}|${sv.state}|${sv.message || ''}`;
    if (key === lastKey) {
      if (es.state === 'installing' && installing) {
        const msg = es.message || 'Installing…';
        if (installing.msg.textContent !== msg) installing.msg.textContent = msg;
        installing.percent.textContent = pct(es.progress);
        setProgress(installing.bar, es.progress);
      }
      return;
    }
    const wasInstalling = lastKey.startsWith('installing');
    lastKey = key;
    if (wasInstalling && es.state !== 'installing') load();
    else render();
  });
  return box;
}

// ---- Logs -----------------------------------------------------------------------------------

/** The log viewer's toolbar and text box (Settings → Logs, and "Show details" in first-run setup). */
function logsView(cleanup, first = 'server') {
  let source = first;
  const pre = h('pre', { class: 'logs-box scroll', tabindex: '0', 'aria-label': 'Log' }, 'Loading…');
  const seg = segmented([{ value: 'server', label: 'llama.cpp' }, { value: 'app', label: 'Architect' }], source, (v) => { source = v; pre.textContent = 'Loading…'; load(true); }, { label: 'Log source' });
  const copy = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, icon('copy', 14), 'Copy');
  copy.addEventListener('click', async () => {
    if (await copyText(pre.textContent)) toast('Log copied', { kind: 'success' });
  });
  const live = h('span', { class: 'live' }, h('span', { class: 'dot ok pulse' }), 'Updating live');
  async function load(force = false) {
    if (document.hidden && !force) return;
    const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 24;
    try {
      const text = await api.get(`/api/logs?source=${source}&tail=500`);
      const t = typeof text === 'string' ? text : JSON.stringify(text, null, 2);
      if (pre.textContent !== t) {
        pre.textContent = t || 'Nothing here yet.';
        if (atBottom || force) pre.scrollTop = pre.scrollHeight;
      }
      live.hidden = false;
    } catch (err) {
      pre.textContent = err.message;
      live.hidden = true;
    }
  }
  load(true);
  const timer = setInterval(() => load(), 2000);
  cleanup(() => clearInterval(timer));
  // People paste logs into public bug reports: say what is in them before they copy.
  const note = h('p', { class: 'logs-note' }, `The log can contain your ${hostIsMac() ? 'Mac' : 'Windows'} user name, folder names, network addresses and device names. Read it through before posting it publicly.`);
  return [h('div', { class: 'logs-toolbar' }, seg, copy, live), pre, note];
}

function logsPage(ctx) {
  return h('div', { class: 'logs-page' }, pageHead('Logs'), ...logsView(ctx.cleanup));
}

/** The logs in a dialog of their own, for places where Settings can't be opened (first-run setup). */
export function openLogsDialog({ source = 'app' } = {}) {
  const cleanups = [];
  const close = iconButton('x', 'Close', { tip: 'Close', kbd: 'Esc' });
  const el = h('div', { class: 'dialog logs-dialog', 'aria-labelledby': 'logs-dialog-title' },
    h('div', { class: 'logs-dialog-head' }, h('h2', { id: 'logs-dialog-title' }, 'Logs'), close),
    ...logsView((f) => cleanups.push(f), source));
  const modal = openModal(el, { onClose: () => cleanups.forEach((f) => f()), initialFocus: close });
  close.addEventListener('click', () => modal.close());
  return modal;
}

// ---- About ----------------------------------------------------------------------------------

function aboutPage(ctx) {
  const v = state.status?.app?.version || '';
  const es = state.status?.engine || {};
  return h('div', {}, pageHead('About'),
    h('div', { class: 'about' }, h('div', { class: 'about-brand' }, mark(36), h('span', { class: 'wordmark' }, 'Architect')), v ? h('div', { class: 'about-version' }, `Version ${v}`) : null),
    h('p', { class: 'page-intro' }, 'Private AI that runs on your own PC. Your chats stay on this computer.'),
    state.status?.appUpdate ? updatesGroup(ctx) : null,
    group('', [
      row({ label: 'Source code', desc: 'Architect on GitHub', control: externalButton('Open', REPO_URL) }),
      row({ label: 'Documentation', desc: 'How Architect works and how to set it up', control: externalButton('Open', DOCS_URL) }),
      row({ label: 'Engine', desc: es.version ? `llama.cpp ${es.version}` : 'llama.cpp', control: externalButton('Open', 'https://github.com/ggml-org/llama.cpp') }),
      onPC(state.auth) ? row({ label: 'Test report', desc: 'Checks what only this PC can tell (the model, tools, web search, screen control) and saves the results to your Desktop. Takes a few minutes. No chats are included.', control: reportButton() }) : null,
    ].filter(Boolean)));
}

/**
 * Settings → About → Updates: Architect's own updates from its GitHub releases (Status.appUpdate,
 * GET /api/app-update for the release notes). Installing restarts Architect, so only the PC may start
 * it; other devices see what's coming and when it will happen.
 */
function updatesGroup(ctx) {
  const box = h('div', {});
  let info = null; // GET /api/app-update: the notes of the new version
  let infoFor = '';
  let lastKey = '';
  let progress = null; // {bar, percent} while downloading
  let busy = false;

  async function loadInfo() {
    try {
      info = await api.get('/api/app-update');
      infoFor = info.latest || '';
      render();
    } catch { /* the status alone still says what's going on */ }
  }

  async function act(path, body, doneText) {
    if (busy) return;
    busy = true;
    render();
    try {
      const out = await api.post(path, body || {});
      if (path.endsWith('/check')) { info = out; infoFor = out.latest || ''; }
      if (doneText) toast(doneText, { kind: 'info', duration: 6000 });
    } catch (err) {
      toast(err.message, { kind: 'error' });
    } finally {
      busy = false;
      render();
    }
  }

  function render() {
    const u = state.status?.appUpdate || {};
    const pc = !isRemoteClient();
    if ((u.latest || '') !== infoFor) { infoFor = u.latest || ''; loadInfo(); }
    const line = updateLine(u);
    const btn = (label, cls, onClick, extra = {}) => {
      const b = h('button', { type: 'button', class: `btn ${cls} btn-sm`, 'aria-disabled': busy ? 'true' : undefined, ...extra }, label);
      b.addEventListener('click', () => { if (!busy) onClick(); });
      return b;
    };
    let control = null;
    if (u.state === 'available' || u.state === 'ready') {
      control = pc && u.canInstall
        ? btn(u.state === 'ready' ? 'Restart to update' : 'Install update', 'btn-primary', async () => {
          const ok = await confirmDialog({ title: `Update Architect to ${u.latest}?`, message: 'Architect closes, installs the new version and opens again by itself. It takes about half a minute. Your chats, settings and models are kept. Replies being written now are stopped.', confirm: 'Update now' });
          if (ok) act('/api/app-update/install', {}, 'Updating Architect… it opens again by itself in a moment.');
        }, { 'data-focus-key': 'app-update-install' })
        : null;
    } else if (u.state !== 'downloading' && u.state !== 'installing') {
      control = btn(u.state === 'checking' || busy ? 'Checking…' : 'Check now', 'btn-secondary', () => act('/api/app-update/check'), { 'data-focus-key': 'app-update-check' });
    }
    progress = u.state === 'downloading' ? { bar: progressBar(u.progress || 0, 'thick', 'Downloading the update'), percent: h('span', {}, pct(u.progress || 0)) } : null;
    const desc = progress
      ? h('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px', marginTop: '6px' } }, h('div', { class: 'card-progress-text' }, h('span', {}, line.text), progress.percent), progress.bar)
      : h('div', { class: `row-desc${line.kind === 'err' ? ' update-problem' : ''}` }, line.text);
    const statusRow = row({
      label: h('div', { class: 'model-row-name' }, h('span', {}, `Architect ${u.current || ''}`), u.latest && !u.skipped ? h('span', { class: 'badge accent' }, `${u.latest} ${u.state === 'ready' ? 'ready' : 'available'}`) : null),
      desc, control, cls: 'wrap-control',
    });
    const rows = [statusRow];
    const notes = info && info.latest && info.latest === u.latest ? info.notes : '';
    if (notes) {
      const doc = h('div', { class: 'md update-notes' });
      try { doc.innerHTML = renderMarkdown(notes); } catch { doc.textContent = notes; }
      rows.push(h('div', { class: 'row update-notes-row' }, h('div', { class: 'row-text' },
        h('div', { class: 'row-label' }, `What’s new in ${u.latest}`), doc,
        info.url ? h('a', { class: 'link-btn', href: info.url, target: '_blank', rel: 'noopener noreferrer' }, 'Read it on GitHub') : null)));
    }
    if (pc) {
      const mode = segmented(UPDATE_MODES, state.settings?.appUpdates || u.mode || 'auto',
        (val) => saveSettings({ appUpdates: val }).catch(() => mode.setValue(state.settings?.appUpdates || 'auto')), { label: 'Install updates' });
      rows.push(row({ label: 'Install updates', desc: (UPDATE_MODES.find((m) => m.value === (state.settings?.appUpdates || u.mode || 'auto')) || UPDATE_MODES[0]).desc, control: mode, cls: 'wrap-control' }));
      if (u.updatedFrom && u.updatedFrom !== u.current && u.state !== 'installing' && u.canInstall) {
        rows.push(row({
          label: `Go back to ${u.updatedFrom}`,
          desc: u.updateKind === 'rollback' ? `Architect went back to ${u.current}.` : `If something doesn’t work as well since the update, Architect can reinstall ${u.updatedFrom}. ${u.current} then isn’t installed again by itself.`,
          control: btn('Go back', 'btn-secondary', async () => {
            const ok = await confirmDialog({ title: `Go back to Architect ${u.updatedFrom}?`, message: 'Architect closes, installs the earlier version and opens again by itself. Your chats, settings and models are kept.', confirm: 'Go back' });
            if (ok) act('/api/app-update/rollback', {}, `Going back to Architect ${u.updatedFrom}…`);
          }),
        }));
      }
    }
    keepFocus(box, () => box.replaceChildren(group('Updates', rows, {
      note: pc ? undefined : pcOnlyNote('Updates are installed on the PC running Architect. With automatic updates on, it installs them by itself when it isn’t busy.'),
    })));
  }

  render();
  ctx.watch('status settings', () => {
    const u = state.status?.appUpdate || {};
    const key = `${updateKey(u)}|${state.settings?.appUpdates || ''}`;
    if (key === lastKey && u.state === 'downloading' && progress) {
      setProgress(progress.bar, u.progress || 0);
      progress.percent.textContent = pct(u.progress || 0);
      return;
    }
    if (key === lastKey) return;
    lastKey = key;
    render();
  });
  return box;
}

/**
 * "Save a test report" (POST /api/diagnose): the request stays open while the checks run, for
 * minutes. The run belongs to the page, not to the button, so a redraw (another tab and back)
 * still shows it running; the button is aria-disabled meanwhile, so it keeps the keyboard.
 */
let reportRun = null;

function paintReport(btn) {
  if (reportRun) {
    btn.setAttribute('aria-disabled', 'true');
    btn.setAttribute('aria-busy', 'true');
    btn.replaceChildren(h('span', { class: 'spinner', 'aria-hidden': 'true' }), 'Running the checks…');
  } else {
    btn.removeAttribute('aria-disabled');
    btn.removeAttribute('aria-busy');
    btn.replaceChildren('Save a test report');
  }
}

async function runReport() {
  if (reportRun) return;
  reportRun = api.post('/api/diagnose', {});
  const repaint = () => document.querySelectorAll('button[data-report]').forEach(paintReport);
  repaint();
  try {
    const res = await reportRun;
    toast(res?.message || 'The test report was saved.', { kind: 'success' });
  } catch (err) {
    toast(err.message, { kind: 'error' });
  } finally {
    reportRun = null;
    repaint();
  }
}

function reportButton() {
  const btn = h('button', { type: 'button', class: 'btn btn-secondary btn-sm', 'data-report': '', 'data-focus-key': 'report' });
  paintReport(btn);
  btn.addEventListener('click', () => { if (btn.getAttribute('aria-disabled') !== 'true') runReport(); });
  return btn;
}

const PAGES = { general: generalPage, models: modelsPage, tools: toolsPage, memory: memoryPage, voice: voicePage, iphone: iphonePage, machines: machinesPage, remote: remotePage, engine: enginePage, logs: logsPage, about: aboutPage };

/** A tab that needs a part of Architect this PC doesn't have (Status.features) is left out. */
const tabShown = (t) => !t.feature || (Array.isArray(state.status?.features) && state.status.features.includes(t.feature));

// ---------------------------------------------------------------------------------------------
// Dialog
// ---------------------------------------------------------------------------------------------

/**
 * Open (or switch) the settings dialog. tab: one of TABS ids or '' (phone: the list).
 * navigate(tab, sub) is called when the user moves inside settings; onClose when it closes.
 */
export function openSettings(tab, sub, { navigateTo, onClose }) {
  if (!dlg) {
    // Leaving a page with changes that weren't saved asks first (see ctx.guard in showPage).
    // One question at a time, however many ways of leaving are tried while it is open.
    let asking = null;
    const mayLeave = async () => {
      if (!dlg?.guard) return true;
      const guard = dlg.guard;
      asking = asking || Promise.resolve(guard()).finally(() => { asking = null; });
      const ok = await asking;
      // Answered: whoever asked leaves the page now, and nothing on the way out asks again.
      if (ok && dlg?.guard === guard) dlg.guard = null;
      return ok;
    };
    const go = async (t, s) => { if (await mayLeave()) navigateTo(t, s || ''); };
    const done = h('button', { type: 'button', class: 'btn btn-ghost settings-done' }, 'Done');
    // The tab list holds the tabs and nothing else; one of them is in the Tab order, the arrow
    // keys move between them.
    const tablist = h('div', { class: 'settings-tabs', role: 'tablist', 'aria-orientation': 'vertical', 'aria-labelledby': 'settings-title' });
    const nav = h('nav', { class: 'settings-nav', 'aria-label': 'Settings' },
      h('div', { class: 'settings-nav-head' }, h('h2', { id: 'settings-title' }, 'Settings'), done), tablist);
    const tabs = {};
    for (const t of TABS.filter(tabShown)) {
      const b = h('button', { type: 'button', class: 'settings-tab', role: 'tab', id: `settings-tab-${t.id}`, 'aria-selected': 'false', 'aria-controls': 'settings-panel', 'data-tab': t.id },
        icon(t.icon, 16), h('span', {}, tabLabel(t)), icon('chevronRight', 16, 'chev'));
      b.addEventListener('click', () => go(t.id, ''));
      tabs[t.id] = b;
      tablist.appendChild(b);
    }
    tablist.addEventListener('keydown', (e) => {
      const list = Object.values(tabs);
      const i = list.indexOf(document.activeElement);
      if (i < 0) return;
      let next = null;
      if (e.key === 'ArrowDown') next = list[(i + 1) % list.length];
      else if (e.key === 'ArrowUp') next = list[(i - 1 + list.length) % list.length];
      else if (e.key === 'Home') next = list[0];
      else if (e.key === 'End') next = list[list.length - 1];
      if (!next) return;
      e.preventDefault();
      next.focus();
    });
    // Desktop: an X in each page's title row. Phone: "‹ Settings" (or "‹ Models") and "Done" in a bar.
    const closeBtn = iconButton('x', 'Close settings', { cls: 'settings-close', tip: 'Close', kbd: 'Esc' });
    const backLabel = h('span', {}, 'Settings');
    const back = h('button', { type: 'button', class: 'btn btn-ghost sheet-back' }, icon('chevronLeft', 18), backLabel);
    const pageDone = h('button', { type: 'button', class: 'btn btn-ghost settings-done' }, 'Done');
    const sheetHead = h('div', { class: 'settings-sheet-head' }, back, pageDone);
    const page = h('div', { class: 'settings-page scroll', role: 'tabpanel', id: 'settings-panel' });
    page.addEventListener('scroll', () => page.classList.toggle('is-scrolled', page.scrollTop > 2), { passive: true });
    // Pages that finish loading later rebuild their title row: keep the close button in it.
    new MutationObserver(() => {
      const head = page.querySelector('.page-head');
      if (head && closeBtn.parentNode !== head) head.appendChild(closeBtn);
    }).observe(page, { childList: true, subtree: true });
    const main = h('div', { class: 'settings-main' }, page);
    const el = h('div', { class: 'settings', 'aria-labelledby': 'settings-title' }, nav, main);
    const modal = openModal(el, {
      onClose: () => {
        dlg?.cleanupPage();
        dlg = null;
        onClose();
      },
      canClose: mayLeave, // Esc and a click outside ask too
      initialFocus: () => (isPhone() ? (dlg?.tab ? back : done) : tabs[dlg?.tab]) || closeBtn,
    });
    closeBtn.addEventListener('click', () => modal.requestClose());
    done.addEventListener('click', () => modal.requestClose());
    pageDone.addEventListener('click', () => modal.requestClose());
    back.addEventListener('click', () => {
      // Inside a model's settings, "back" goes to the Models list; otherwise to the settings list.
      if (dlg?.tab === 'models' && dlg.sub.startsWith('model:')) go('models', '');
      else go('', '');
    });
    dlg = {
      modal, el, nav, tabs, page, back, backLabel, sheetHead, closeBtn, go, mayLeave, tab: null, sub: null, guard: null, cleanups: [],
      cleanupPage() { this.guard = null; this.cleanups.forEach((f) => f()); this.cleanups = []; },
    };
  }
  showPage(tab, sub, navigateTo);
}

function showPage(tab, sub, navigateTo) {
  const d = dlg;
  const phone = isPhone();
  if (!tab && !phone) tab = 'general';
  d.el.classList.toggle('show-page', !!tab);
  const first = Object.keys(d.tabs)[0];
  for (const [id, b] of Object.entries(d.tabs)) {
    b.setAttribute('aria-selected', String(id === tab));
    b.tabIndex = id === (tab || first) ? 0 : -1;
  }
  if (d.tabs[tab]) d.page.setAttribute('aria-labelledby', d.tabs[tab].id);
  if (d.tab === tab && d.sub === sub && d.page.firstChild) return;
  d.cleanupPage();
  d.tab = tab;
  d.sub = sub || '';
  if (!tab) { d.page.replaceChildren(); return; }
  d.backLabel.textContent = tab === 'models' && d.sub.startsWith('model:') ? 'Models' : 'Settings';
  const fn = (TABS.some((t) => t.id === tab && tabShown(t)) && PAGES[tab]) || PAGES.general;
  const ctx = {
    /** Go to another settings page; asks first when this page has changes that weren't saved. */
    show: (t, s) => d.go(t, s),
    /** Go there without asking (the page saved, or the owner chose to drop the changes). */
    leave: (t, s) => { d.guard = null; navigateTo(t, s || ''); },
    watch: (keys, f) => d.cleanups.push(on(keys, f)),
    cleanup: (f) => d.cleanups.push(f),
    /** f() resolves true when the page may be left (nothing unsaved, saved now, or discarded). */
    guard: (f) => { d.guard = f; },
  };
  const content = fn(ctx, d.sub);
  // The close button lives in the page's title row (centred on the title, sticky with it).
  const head = content.querySelector('.page-head');
  if (head) head.appendChild(d.closeBtn);
  const scroll = d.page.scrollTop;
  const sameTab = d.page.dataset.tab === tab && !sub;
  d.page.dataset.tab = tab;
  d.page.replaceChildren(...(phone ? [d.sheetHead, content] : [content]));
  d.page.scrollTop = sameTab ? scroll : 0;
  d.page.classList.toggle('is-scrolled', d.page.scrollTop > 2);
}
