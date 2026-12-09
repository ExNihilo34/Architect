// Small DOM and formatting helpers shared by the UI components.
import { icon as iconSvg, logoMark } from '../icons.js';

/** Create an element: h('button', {class: 'btn', onClick}, 'Label', child, [more]). */
export function h(tag, props, ...children) {
  const el = document.createElement(tag);
  if (props) {
    for (const [key, value] of Object.entries(props)) {
      if (value === undefined || value === null || value === false) continue;
      if (key === 'class') el.className = value;
      else if (key === 'text') el.textContent = value;
      else if (key === 'html') el.innerHTML = value; // trusted static markup only (icons)
      else if (key === 'dataset') Object.assign(el.dataset, value);
      else if (key === 'style' && typeof value === 'object') Object.assign(el.style, value);
      else if (key.startsWith('on') && typeof value === 'function') el.addEventListener(key.slice(2).toLowerCase(), value);
      else if (key === 'value' || key === 'checked' || key === 'disabled' || key === 'hidden' || key === 'selected') el[key] = value;
      else el.setAttribute(key, value === true ? '' : String(value));
    }
  }
  append(el, children);
  return el;
}

function append(el, children) {
  for (const c of children) {
    if (c === null || c === undefined || c === false) continue;
    if (Array.isArray(c)) append(el, c);
    else if (c instanceof Node) el.appendChild(c);
    else el.appendChild(document.createTextNode(String(c)));
  }
}

const tpl = document.createElement('template');
/** An SVG icon element. */
export function icon(name, size = 18, cls = '') {
  tpl.innerHTML = iconSvg(name, size, cls);
  return tpl.content.firstElementChild;
}
export function mark(size = 18, cls = '') {
  tpl.innerHTML = logoMark(size, cls);
  return tpl.content.firstElementChild;
}

/** Icon-only button with an accessible label and a tooltip. */
export function iconButton(name, label, { size = 18, cls = '', onClick, kbd, tip = label, type = 'button', attrs = {} } = {}) {
  return h('button', {
    type, class: `icon-btn ${cls}`.trim(), 'aria-label': label, 'data-tip': tip, 'data-kbd': kbd, onClick, ...attrs,
  }, icon(name, size));
}

export function clear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
  return el;
}

const focusName = (el) => `${el.tagName}|${el.dataset.focusKey || el.getAttribute('aria-label') || el.textContent.trim()}`;

/**
 * Run rebuild() (which replaces what is inside container) and put keyboard focus back on the
 * control with the same name, so a view that redraws doesn't throw the keyboard to the top of the
 * page. Controls can carry data-focus-key when their label changes between redraws.
 */
export function keepFocus(container, rebuild) {
  const before = document.activeElement;
  const key = before && before !== document.body && container.contains(before) ? focusName(before) : null;
  rebuild();
  if (key === null) return;
  const now = document.activeElement;
  if (now && now !== document.body && now.isConnected && container.contains(now)) return;
  const match = [...container.querySelectorAll('button, a[href], input, textarea, select, [tabindex]')]
    .find((el) => !el.disabled && focusName(el) === key);
  match?.focus({ preventScroll: true });
}

/**
 * Arrow keys and a single Tab stop for a group of role="radio" buttons (role="radiogroup"): the
 * checked one (or the first) is in the Tab order, the arrows move to the next one and choose it.
 * Call sync() after changing aria-checked from code.
 */
export function radioKeys(group) {
  const radios = () => [...group.querySelectorAll('[role="radio"]')].filter((r) => !r.disabled);
  const sync = () => {
    const all = radios();
    const stop = all.find((r) => r.getAttribute('aria-checked') === 'true') || all[0];
    for (const r of all) r.tabIndex = r === stop ? 0 : -1;
  };
  group.addEventListener('keydown', (e) => {
    const step = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 }[e.key];
    if (!step) return;
    const all = radios();
    const i = all.indexOf(document.activeElement);
    if (i < 0) return;
    e.preventDefault();
    const next = all[(i + step + all.length) % all.length];
    next.focus();
    next.click();
  });
  sync();
  return sync;
}

export function switchControl(checked, onChange, label) {
  const btn = h('button', { type: 'button', role: 'switch', class: 'switch', 'aria-checked': String(!!checked), 'aria-label': label });
  btn.addEventListener('click', () => {
    const next = btn.getAttribute('aria-checked') !== 'true';
    btn.setAttribute('aria-checked', String(next));
    onChange(next, btn);
  });
  return btn;
}

/** options: [{value, label}] */
export function segmented(options, value, onChange, { label = '', block = false } = {}) {
  const group = h('div', { class: `segmented${block ? ' block' : ''}`, role: 'radiogroup', 'aria-label': label });
  const set = (v) => {
    for (const b of group.children) b.setAttribute('aria-checked', String(b.dataset.value === String(v)));
  };
  for (const opt of options) {
    const b = h('button', { type: 'button', role: 'radio', 'data-value': String(opt.value), 'aria-checked': 'false' }, opt.label);
    b.addEventListener('click', () => {
      if (b.getAttribute('aria-checked') === 'true') return;
      set(opt.value);
      onChange(opt.value);
    });
    group.appendChild(b);
  }
  group.addEventListener('keydown', (e) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    const items = [...group.children];
    const i = items.findIndex((b) => b.getAttribute('aria-checked') === 'true');
    const next = items[(i + (e.key === 'ArrowRight' ? 1 : -1) + items.length) % items.length];
    next.focus();
    next.click();
    e.preventDefault();
  });
  set(value);
  group.setValue = set;
  return group;
}

/** A progress bar. label says what is progressing ("Downloading Gemma 4 12B") for screen readers. */
export function progressBar(fraction, cls = '', label = '') {
  const bar = h('div', { class: `progress ${cls}`.trim(), role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': '100', 'aria-label': label || 'Progress' }, h('span'));
  setProgress(bar, fraction);
  return bar;
}
export function setProgress(bar, fraction) {
  const pct = Math.max(0, Math.min(100, Math.round((fraction || 0) * 100)));
  bar.style.setProperty('--p', `${pct}%`);
  bar.setAttribute('aria-valuenow', String(pct));
}

// ---------------------------------------------------------------------------------------------
// Formatting
// ---------------------------------------------------------------------------------------------

export function fmtBytes(n) {
  if (!n && n !== 0) return '';
  const gb = n / 1024 ** 3;
  if (gb >= 100) return `${Math.round(gb)} GB`;
  if (gb >= 1) return `${gb.toFixed(1)} GB`;
  const mb = n / 1024 ** 2;
  return `${Math.max(1, Math.round(mb))} MB`;
}

/** Whole gigabytes when close to one ("12 GB"), otherwise one decimal ("10.8 GB"). */
export function fmtGB(bytes) {
  const gb = (bytes || 0) / 1024 ** 3;
  return Math.abs(gb - Math.round(gb)) < 0.06 ? `${Math.round(gb)} GB` : `${gb.toFixed(1)} GB`;
}

// ---------------------------------------------------------------------------------------------
// How well a model fits this PC: one wording everywhere (model picker, Settings, Download, setup).
// The server's own fitText is longer and is kept for the tooltip.
// ---------------------------------------------------------------------------------------------

const FIT = {
  gpu: { text: 'Fits your GPU', cls: 'fit-gpu' },
  partial: { text: 'Partly on CPU', cls: 'fit-partial' },
  cpu: { text: 'Runs on CPU', cls: 'fit-cpu' },
  pool: { text: 'Across your machines', cls: 'fit-pool' },
  'pool-partial': { text: 'Across machines, partly CPU', cls: 'fit-partial' },
  'too-big': { text: 'Too big for this PC', cls: 'fit-too-big' },
};

/** "Too big for this Mac" / "...for your machines": the server's text says which. */
function tooBigText(detail) {
  if (/machines/i.test(detail)) return 'Too big for your machines';
  if (/\bMac\b/.test(detail)) return 'Too big for this Mac';
  return FIT['too-big'].text;
}

/** {text, cls, detail, blocked} for a Model or CatalogEntry; text is '' when the fit is unknown. */
export function fitInfo(m) {
  if (m && m.usable === false) return { text: 'Can’t load', cls: 'fit-broken', detail: m.problem || '', blocked: true };
  const f = FIT[m?.fit] || { text: '', cls: 'fit-unknown' };
  const detail = m?.fitText || '';
  const text = m?.fit === 'too-big' ? tooBigText(detail) : f.text;
  return { ...f, text, detail, blocked: m?.fit === 'too-big' };
}

/**
 * The detail line under a model name: "Q4_K_M · 7.3 GB · Images · Fits your GPU". The quant/size
 * part shortens with an ellipsis when space runs out; the fit label never does (and moves to its
 * own line on narrow screens). tools: also say "Tools" or "No tools" when Architect has seen the
 * model loaded (Model.tools; nothing when it never was).
 */
export function metaLine(m, { cls = '', params = false, size = true, fit = true, tools = false } = {}) {
  const specs = [m.quant, params ? m.params : '', size && m.sizeBytes ? fmtBytes(m.sizeBytes) : ''].filter(Boolean);
  const line = h('div', { class: `meta-line ${cls}`.trim() });
  const sep = (extra = '') => h('span', { class: `sep ${extra}`.trim(), 'aria-hidden': 'true' }, '·');
  if (specs.length) {
    const specEl = h('span', { class: 'meta-specs' });
    specs.forEach((s, i) => {
      if (i) specEl.appendChild(h('span', { class: 'sep', 'aria-hidden': 'true' }, '·'));
      specEl.appendChild(document.createTextNode(s));
    });
    line.appendChild(specEl);
  }
  if (m.vision) {
    if (line.firstChild) line.appendChild(sep());
    line.appendChild(h('span', {}, 'Images'));
  }
  if (tools && typeof m.tools === 'boolean') {
    if (line.firstChild) line.appendChild(sep());
    line.appendChild(h('span', { class: m.tools ? 'tools-yes' : 'tools-no' }, m.tools ? 'Tools' : 'No tools'));
  }
  const f = fitInfo(m);
  if (fit && f.text) {
    if (line.firstChild) line.appendChild(sep('sep-fit'));
    line.appendChild(h('span', { class: `fit-text ${f.cls}`, title: f.detail || undefined }, f.text));
  }
  return line;
}

export function fmtNumber(n) {
  return Number(n || 0).toLocaleString('en-US');
}

export function pct(fraction) {
  return `${Math.round(Math.max(0, Math.min(1, fraction || 0)) * 100)}%`;
}

const DAY = 86400000;
function startOfDay(d) {
  const x = new Date(d);
  x.setHours(0, 0, 0, 0);
  return x.getTime();
}

/** "Today" | "Yesterday" | "Previous 7 days" | "Previous 30 days" | "Older" */
export function dateGroup(iso, now = Date.now()) {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return 'Older';
  const today = startOfDay(now);
  if (t >= today) return 'Today';
  if (t >= today - DAY) return 'Yesterday';
  if (t >= today - 7 * DAY) return 'Previous 7 days';
  if (t >= today - 30 * DAY) return 'Previous 30 days';
  return 'Older';
}
export const DATE_GROUPS = ['Today', 'Yesterday', 'Previous 7 days', 'Previous 30 days', 'Older'];

export function timeAgo(iso, now = Date.now()) {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return '';
  const s = Math.max(0, Math.round((now - t) / 1000));
  if (s < 60) return 'just now';
  const m = Math.round(s / 60);
  if (m < 60) return `${m} min ago`;
  const hr = Math.round(m / 60);
  if (hr < 24) return `${hr} hour${hr === 1 ? '' : 's'} ago`;
  const d = Math.round(hr / 24);
  if (d < 30) return `${d} day${d === 1 ? '' : 's'} ago`;
  return new Date(t).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
}

export function greetingFor(name, date = new Date()) {
  const hr = date.getHours();
  const part = hr < 5 ? 'Good evening' : hr < 12 ? 'Good morning' : hr < 18 ? 'Good afternoon' : 'Good evening';
  const n = (name || '').trim();
  return n ? `${part}, ${n}` : part;
}

// ---------------------------------------------------------------------------------------------
// Environment
// ---------------------------------------------------------------------------------------------

export const isMac = /Mac|iPhone|iPad|iPod/.test(navigator.platform || navigator.userAgent);
export const isIOS = /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
export const isStandalone = () => window.navigator.standalone === true || matchMedia('(display-mode: standalone)').matches;
export const coarsePointer = () => matchMedia('(hover: none) and (pointer: coarse)').matches;
export const isPhone = () => window.innerWidth < 900;
export const reducedMotion = () => matchMedia('(prefers-reduced-motion: reduce)').matches;

/** Keyboard hint text, e.g. kbd('mod', 'shift', 'O') -> "Ctrl ⇧ O" or "⌘ ⇧ O". */
export function kbd(...keys) {
  return keys.map((k) => {
    if (k === 'mod') return isMac ? '⌘' : 'Ctrl';
    if (k === 'shift') return '⇧';
    if (k === 'enter') return isMac ? '↩' : 'Enter';
    return k;
  }).join(' ');
}

export async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch { /* fall back below */ }
  const ta = h('textarea', { style: { position: 'fixed', top: '-1000px', opacity: '0' }, readonly: true });
  ta.value = text;
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch { ok = false; }
  ta.remove();
  return ok;
}

let lastInput = 'pointer';
document.addEventListener('keydown', (e) => { if (!e.metaKey && !e.ctrlKey && !e.altKey) lastInput = 'keyboard'; }, true);
document.addEventListener('pointerdown', () => { lastInput = 'pointer'; }, true);
/** True when the person's last action was a key press (they are driving the app with the keyboard). */
export const usingKeyboard = () => lastInput === 'keyboard';

let announcing = [];
/**
 * Say something politely to a screen reader (the #announcer live region). Things said within the
 * same moment (a step that ended and the next one that started) are said together, in order.
 */
export function announce(text) {
  const el = document.getElementById('announcer');
  if (!el || !text) return;
  announcing.push(String(text));
  if (announcing.length > 1) return;
  el.textContent = '';
  setTimeout(() => {
    el.textContent = announcing.join('. ');
    announcing = [];
  }, 30);
}

export function storage(key, value) {
  try {
    if (value === undefined) return localStorage.getItem(`architect.${key}`);
    if (value === null) localStorage.removeItem(`architect.${key}`);
    else localStorage.setItem(`architect.${key}`, String(value));
  } catch { /* private mode */ }
  return null;
}
