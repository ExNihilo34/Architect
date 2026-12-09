// What a reply did with its tools (design 1.1): the work row (steps between the thinking), the
// Sources row, the notices and the citation links in the answer text.
//
// The pure functions at the top need no DOM and are unit-tested (tests/web/steps.test.mjs). The
// builders below them make elements for ui/chat.js; they touch `document` only when called, so
// this module also loads in Node. Outside strings (step details, page titles, site and file names,
// notices) only ever go into text nodes, never into markup; an address becomes a link only after
// safeUrl says it is http or https.
import { icon as iconSvg } from '../icons.js';
import { safeUrl } from '../markdown.js';

export const STEP_STATUSES = Object.freeze(['running', 'waiting', 'done', 'error', 'refused', 'stopped']);
const STEP_ICONS = {
  search: 'search', page: 'fileText', files: 'folder', screen: 'monitor',
  thread: 'thread', 'thread-info': 'thread', memory: 'bookmark', checklist: 'checklist',
};
/** The summary phrase that says every web search of a reply failed (shown in the warning colour). */
export const FAILED_PHRASE = "Web search didn't work";
const MAX_CITE = 999;
/** A screen step waiting for the person at the PC (design 1.4). */
export const SCREEN_WAITING = 'Waiting for your answer on the bar at the bottom of the screen.';

const str = (v) => (typeof v === 'string' ? v : '');
const isStep = (s) => !!s && typeof s === 'object' && !Array.isArray(s) && typeof s.id === 'string' && !!s.id;
const isSource = (s) => !!s && typeof s === 'object' && !Array.isArray(s) && Number.isInteger(s.n) && s.n >= 1;

// ---------------------------------------------------------------------------------------------
// Steps
// ---------------------------------------------------------------------------------------------

/** The steps of a message that can be shown, in order (anything malformed is left out). */
export function stepsOf(m) {
  return Array.isArray(m?.steps) ? m.steps.filter(isStep) : [];
}

/** The sources of a message that can be shown, by number. */
export function sourcesOf(m) {
  if (!Array.isArray(m?.sources)) return [];
  const byN = new Map();
  for (const s of m.sources) if (isSource(s) && (s.kind === 'web' || s.kind === 'file')) byN.set(s.n, s);
  return [...byN.values()].sort((a, b) => a.n - b.n);
}

/** The quiet lines under a reply (strings only, at most five). */
export function noticesOf(m) {
  return Array.isArray(m?.notices) ? m.notices.filter((t) => typeof t === 'string' && t.trim()).slice(0, 5) : [];
}

/** A `step` event's step put into a list: it replaces the step with the same id, or is added. */
export function mergeStep(steps, step) {
  const list = Array.isArray(steps) ? steps.slice() : [];
  if (!isStep(step)) return list;
  const i = list.findIndex((s) => isStep(s) && s.id === step.id);
  if (i >= 0) list[i] = { ...step, at: Number.isInteger(step.at) ? step.at : list[i].at };
  else list.push(step);
  return list;
}

/** A `step` event's sources put into a reply's: one whose number is there replaces it, others are added. */
export function mergeSources(have, incoming) {
  const list = Array.isArray(have) ? have.slice() : [];
  if (!Array.isArray(incoming)) return list;
  for (const s of incoming) {
    if (!isSource(s)) continue;
    const i = list.findIndex((x) => isSource(x) && x.n === s.n);
    if (i >= 0) list[i] = s;
    else list.push(s);
  }
  return list;
}

const statusOf = (s) => (STEP_STATUSES.includes(s.status) ? s.status : 'done');
const isActive = (s) => s.status === 'running' || s.status === 'waiting';

/**
 * The opened work row: one timeline in the order things happened. The thinking is cut where each
 * step began (Step.at, an offset into the thinking text): [{type: 'think', text, start}, {type:
 * 'step', step}, ...]. Passages that are only white space are left out.
 */
export function timeline(reasoning, steps) {
  const text = str(reasoning);
  const out = [];
  let from = 0;
  const think = (to) => {
    const part = text.slice(from, to);
    if (/\S/.test(part)) out.push({ type: 'think', text: part, start: from });
    from = Math.max(from, to);
  };
  for (const step of steps.filter(isStep)) {
    const at = Number.isInteger(step.at) ? Math.max(from, Math.min(text.length, step.at)) : from;
    think(at);
    out.push({ type: 'step', step });
  }
  think(text.length);
  return out;
}

/** Things that count: the number of steps with this kind that ended "done". */
const doneOf = (steps, kind) => steps.filter((s) => s.kind === kind && statusOf(s) === 'done').length;

/** Project work that is named once however often it happened (the PC's list: tools/prompt.py). */
const WORK_PHRASES = [
  ['message_thread', 'Wrote to a thread'],
  ['update_checklist', 'Updated the checklist'],
  ['remember', 'Saved to memory'],
  ['ask_user', 'Asked you a question'],
  ['finish', 'Finished the work'],
];

/**
 * The collapsed summary of a finished reply, as the PC writes it (architect/tools/prompt.py,
 * steps_summary): "Thought for 12 s · Searched the web · Read 2 pages". The page shows the PC's
 * `stepsSummary`; this is for a reply that is still being written, or one without it.
 */
export function summaryText(steps, thinkingMs = 0) {
  const list = (Array.isArray(steps) ? steps : []).filter(isStep);
  const parts = [];
  if (thinkingMs > 0) parts.push(`Thought for ${Math.max(1, Math.round(thinkingMs / 1000))} s`);
  const searches = list.filter((s) => s.kind === 'search');
  const found = doneOf(list, 'search');
  if (found) parts.push(found === 1 ? 'Searched the web' : `Searched the web ${found} times`);
  else if (searches.some((s) => statusOf(s) === 'error')) parts.push(FAILED_PHRASE);
  const pages = doneOf(list, 'page');
  if (pages) parts.push(pages === 1 ? 'Read a page' : `Read ${pages} pages`);
  if (doneOf(list, 'files')) parts.push('Looked in the project files');
  const actions = list.filter((s) => s.kind === 'screen' && s.acted === true).length;
  if (actions) parts.push(actions === 1 ? '1 screen action' : `${actions} screen actions`);
  const used = (tool) => list.filter((s) => s.tool === tool && statusOf(s) === 'done').length;
  const started = used('start_thread');
  if (started) parts.push(started === 1 ? 'Started a thread' : `Started ${started} threads`);
  for (const [tool, phrase] of WORK_PHRASES) if (used(tool)) parts.push(phrase);
  return parts.join(' · ');
}

/** A summary sentence cut into its phrases; the one that says web search failed is marked. */
export function summaryParts(summary) {
  return str(summary).split(' · ').filter(Boolean).map((text) => ({ text, failed: text === FAILED_PHRASE }));
}

/** The line of a step that is shown while it runs: "Searching the web…", "Reading example.org…". */
export function activeLabel(step) {
  if (step.status === 'waiting') return step.kind === 'screen' ? SCREEN_WAITING : 'Waiting for your answer on the bar…';
  const title = str(step.title).trim() || 'Using a tool';
  return /[….]$/.test(title) ? title : `${title}…`;
}

/**
 * What the work row says. live: the reply is still being written (or typed out). steps: the steps
 * on screen. writing: answer text has come after the last of them. Returns {text, live, failed}:
 * live labels shimmer; a finished reply has the PC's summary.
 */
export function workLabel(m, { live, steps, writing, thinkingMs = 0 }) {
  const last = steps[steps.length - 1];
  if (live && last && isActive(last)) return { text: activeLabel(last), live: true };
  if (live && !writing) return { text: 'Thinking…', live: true };
  const summary = (!live && str(m?.stepsSummary).trim()) || summaryText(steps, thinkingMs);
  if (summary) return { text: summary, live: false };
  return { text: str(last?.title).trim() || 'Used a tool', live: false };
}

// ---------------------------------------------------------------------------------------------
// Sources
// ---------------------------------------------------------------------------------------------

/** The host of an address without "www.", or ''. */
export function hostOf(url) {
  try {
    return new URL(url).hostname.replace(/^www\./i, '');
  } catch {
    return '';
  }
}

/** What a chip says after the number: the site, or the file name and the place in it. */
export function sourceName(s) {
  if (s.kind === 'file') {
    const name = str(s.title).trim() || 'File';
    const where = str(s.where).trim();
    return where ? `${name}, ${where}` : name;
  }
  return str(s.site).trim() || hostOf(str(s.url)) || str(s.title).trim() || 'Web page';
}

/** The address a web source opens, or null (only http and https). */
export function sourceHref(s) {
  if (s.kind !== 'web') return null;
  const href = safeUrl(str(s.url));
  return href && /^https?:\/\//i.test(href) ? href : null;
}

/**
 * Which chips the Sources row shows: those the model read or the answer cites, else the first
 * three. The rest are behind "+n results". Returns {chips, more}.
 */
export function chipPlan(sources) {
  const all = sources.filter(isSource);
  let chips = all.filter((s) => s.read === true || s.cited === true);
  if (!chips.length) chips = all.slice(0, 3);
  return { chips, more: all.length - chips.length };
}

// ---------------------------------------------------------------------------------------------
// Citations and links
// ---------------------------------------------------------------------------------------------

const CITE_RE = /\[(\d{1,3}(?:\s*[,;]\s*\d{1,3})*)\]/g;

/**
 * A piece of answer text cut into plain strings and citations of sources that exist:
 * "see [2]" -> ['see ', {text: '[2]', ns: [2]}]. In "[1, 7]" with no source 7 only 1 is a
 * citation: {text: '[1, 7]', ns: [1, null]} keeps the separators. Unknown numbers stay text.
 */
export function citeParts(text, known) {
  const out = [];
  let last = 0;
  for (const m of str(text).matchAll(CITE_RE)) {
    const nums = m[1].split(/\s*[,;]\s*/).map(Number);
    if (!nums.some((n) => n <= MAX_CITE && known.has(n))) continue;
    if (m.index > last) out.push(text.slice(last, m.index));
    out.push({ text: m[0], ns: nums.map((n) => (known.has(n) ? n : null)) });
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

const URL_TAIL = /[?!.,:;*_~'"]/;
function trimUrl(url) {
  for (;;) {
    const last = url[url.length - 1];
    if (last && URL_TAIL.test(last)) { url = url.slice(0, -1); continue; }
    if (last === ')' || last === ']') {
      const open = last === ')' ? '(' : '[';
      if (url.split(last).length > url.split(open).length) { url = url.slice(0, -1); continue; }
    }
    return url;
  }
}

/**
 * An address in the form two addresses are compared in (architect/tools/prompt.py,
 * canonical_address): scheme and host in lower case, no #fragment, "/" for an empty path, https://
 * before a bare "www."; path and query exactly as they are. '' for anything that isn't http, https
 * or mailto.
 */
export function canonicalAddress(raw) {
  // eslint-disable-next-line no-control-regex
  let url = str(raw).trim().replace(/[\u0000-\u001f\u007f]/g, '');
  if (!url || /\s/.test(url)) return '';
  if (/^www\./i.test(url)) url = `https://${url}`;
  if (/^mailto:/i.test(url)) {
    const rest = url.slice(7);
    const q = rest.indexOf('?');
    const address = q >= 0 ? rest.slice(0, q) : rest;
    return address.includes('@') ? `mailto:${address.toLowerCase()}${q >= 0 ? rest.slice(q) : ''}` : '';
  }
  const m = /^(https?):\/\/([^/?#\\]+)([\s\S]*)$/i.exec(url);
  if (!m) return '';
  let rest = m[3].split('#')[0];
  if (!rest.startsWith('/')) rest = `/${rest}`;
  return `${m[1].toLowerCase()}://${m[2].toLowerCase()}${rest}`;
}

const BARE_URL_RE = /(?:https?:\/\/|www\.)[^\s<>]+/gi;
const MAILTO_RE = /mailto:[^\s<>`)\]]+/gi;
const EMAIL_RE = /[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+/g;
const PLAIN_HOST_RE = /(?<![\w@./:-])(?:[a-z0-9-]+\.)+[a-z]{2,24}(?::\d{1,5})?(?:\/[^\s<>`]*)?/gi;

/** Every web and e-mail address in a text the user typed, canonical (prompt.py, find_addresses). */
export function findAddresses(text) {
  const out = new Set();
  const s = str(text);
  const add = (a) => { if (a) out.add(a); };
  for (const m of s.matchAll(BARE_URL_RE)) add(canonicalAddress(trimUrl(m[0].split('`')[0])));
  for (const m of s.matchAll(MAILTO_RE)) add(canonicalAddress(trimUrl(m[0])));
  for (const m of s.matchAll(EMAIL_RE)) add(`mailto:${m[0].toLowerCase()}`);
  for (const m of s.matchAll(PLAIN_HOST_RE)) {
    for (const scheme of ['https://', 'http://']) add(canonicalAddress(scheme + trimUrl(m[0])));
  }
  return [...out];
}

/**
 * The addresses a reply in this chat may link to: every web source of the chat and every address
 * the user typed in it. extra: sources of the reply being written that the chat doesn't hold yet.
 */
export function allowedAddresses(chat, extra = []) {
  const ok = new Set();
  for (const m of chat?.messages || []) {
    if (m?.role === 'user') for (const a of findAddresses(m.content)) ok.add(a);
    for (const s of Array.isArray(m?.sources) ? m.sources : []) {
      const a = canonicalAddress(str(s?.url));
      if (a) ok.add(a);
    }
  }
  for (const s of extra) {
    const a = canonicalAddress(str(s?.url));
    if (a) ok.add(a);
  }
  return ok;
}

/**
 * Does the live link rule apply to this reply? Yes when its context may hold outside text: the
 * chat is in a project, or a reply of it (this one included) used a tool or has sources.
 */
export function guardsLinks(chat, m) {
  if (chat?.projectId) return true;
  const used = (x) => (Array.isArray(x?.steps) && x.steps.length > 0) || (Array.isArray(x?.sources) && x.sources.length > 0);
  return used(m) || (chat?.messages || []).some(used);
}

/** May a reply link to this address? */
export function linkAllowed(href, allowed) {
  const a = canonicalAddress(href);
  return !!a && allowed.has(a);
}

// ---------------------------------------------------------------------------------------------
// DOM builders (ui/chat.js)
// ---------------------------------------------------------------------------------------------

function el(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === 'class') e.className = v;
    else if (k === 'hidden') e.hidden = !!v;
    else e.setAttribute(k, v === true ? '' : String(v));
  }
  for (const k of kids.flat()) {
    if (k === null || k === undefined || k === false) continue;
    e.appendChild(k instanceof Node ? k : document.createTextNode(String(k)));
  }
  return e;
}

const svgTpl = () => document.createElement('template');
function svg(name, size, cls = '') {
  const t = svgTpl();
  t.innerHTML = iconSvg(name, size, cls); // markup from icons.js only
  return t.content.firstElementChild;
}

/** The icon name for a step's kind (an unknown kind gets the generic one). */
export function stepIcon(kind) {
  return STEP_ICONS[kind] || 'tool';
}

let openFileSource = null;
/** Who opens a file source ("View text" of a project file). Until one is set, file chips are text. */
export function setFileSourceOpener(fn) {
  openFileSource = typeof fn === 'function' ? fn : null;
}

let shotSource = null;
/**
 * Who knows a screen step's screenshot (the PC's own page only): fn(step) -> {src, open()} or null.
 * Until one is set, screen steps have no picture.
 */
export function setShotSource(fn) {
  shotSource = typeof fn === 'function' ? fn : null;
}

function shotThumb(step) {
  let shot = null;
  try { shot = shotSource ? shotSource(step) : null; } catch { shot = null; }
  if (!shot || typeof shot.src !== 'string') return null;
  const img = el('img', { src: shot.src, alt: '', width: '96', height: '54', loading: 'lazy', decoding: 'async' });
  img.addEventListener('error', () => btn.remove()); // deleted meanwhile (its days were up)
  const btn = el('button', { type: 'button', class: 'step-shot', 'aria-label': 'Open the screenshot of this step' }, img);
  btn.addEventListener('click', () => shot.open?.());
  return btn;
}

/** One step line of the opened work row: icon, title, detail, then the result or the error. */
export function stepLine(step) {
  const status = statusOf(step);
  const failed = status === 'error' || status === 'refused';
  const result = status === 'stopped' ? 'Stopped' : failed ? '' : str(step.result);
  const head = el('div', { class: 'step-head' },
    svg(stepIcon(step.kind), 16, 'step-icon'),
    el('span', { class: 'step-title' }, str(step.title).trim() || 'Used a tool'),
    str(step.detail).trim() ? el('span', { class: 'step-detail' }, step.detail) : null,
    result ? el('span', { class: 'step-result' }, result) : null,
    step.kind === 'screen' && step.shot ? shotThumb(step) : null);
  const kids = [head];
  if (failed && str(step.error).trim()) kids.push(el('div', { class: 'step-error' }, step.error));
  // (Another device gets the same words for the detail and the question of a typing step: once is enough.)
  if (status === 'waiting' && str(step.ask).trim() && str(step.ask).trim() !== str(step.detail).trim()) kids.push(el('div', { class: 'step-ask' }, step.ask));
  if (status === 'waiting' && step.kind === 'screen') kids.push(el('div', { class: 'step-ask step-wait' }, SCREEN_WAITING));
  return el('div', { class: `step is-${status}`, 'data-step': step.id }, kids);
}

/** The numbered list of every source of a reply, at the end of the opened work row. */
export function sourceList(sources) {
  const list = el('ol', { class: 'step-sources', 'aria-label': 'All sources' });
  for (const s of sources) {
    const href = sourceHref(s);
    const name = sourceName(s);
    const title = str(s.title).trim();
    const label = [el('span', { class: 'src-n' }, String(s.n)), el('span', { class: 'src-site' }, name),
      title && s.kind === 'web' ? el('span', { class: 'src-title' }, title) : null];
    list.appendChild(el('li', {}, href
      ? el('a', { class: 'src-item', href, target: '_blank', rel: 'noopener noreferrer', 'aria-label': `Source ${s.n}: ${name}` }, label)
      : el('span', { class: 'src-item' }, label)));
  }
  return list;
}

/** A source chip: a link for the web, a button for a file (when something can open it). */
function sourceChip(s) {
  const name = sourceName(s);
  const kids = [el('span', { class: 'src-n' }, String(s.n)), el('span', { class: 'src-name' }, name)];
  const label = `Source ${s.n}: ${name}`;
  const href = sourceHref(s);
  if (href) return el('a', { class: 'src-chip', href, target: '_blank', rel: 'noopener noreferrer', 'aria-label': label, title: str(s.title) || undefined }, kids);
  if (s.kind === 'file' && openFileSource) {
    const b = el('button', { type: 'button', class: 'src-chip', 'aria-label': label, title: str(s.quote) || undefined }, kids);
    b.addEventListener('click', () => openFileSource?.(s));
    return b;
  }
  return el('span', { class: 'src-chip is-static', 'aria-label': label, title: str(s.title) || undefined }, kids);
}

const moreLabel = (n) => `+${n} result${n === 1 ? '' : 's'}`;

/**
 * The Sources row under an answer. onMore() opens the work row at the list of all sources.
 * Returns the element; call fitSourcesRow(el) once it is on screen (desktop: two rows at most).
 */
let rowSeq = 0;
export function sourcesRow(sources, { onMore } = {}) {
  const { chips, more } = chipPlan(sources);
  const labelId = `sources-${++rowSeq}`;
  const row = el('div', { class: 'src-chips' });
  for (const s of chips) row.appendChild(sourceChip(s));
  const moreBtn = el('button', { type: 'button', class: 'src-more', hidden: more <= 0, 'data-more': String(more) }, moreLabel(more));
  moreBtn.addEventListener('click', () => onMore?.());
  row.appendChild(moreBtn);
  return el('div', { class: 'sources', role: 'group', 'aria-labelledby': labelId }, el('div', { class: 'sources-label', id: labelId }, 'Sources'), row);
}

/**
 * At most two rows of chips on a wide screen: chips that would start a third row are folded into
 * "+n results". (A phone shows one row that scrolls sideways; there nothing is folded.)
 */
export function fitSourcesRow(box) {
  const row = box?.querySelector('.src-chips');
  if (!row) return;
  const chips = [...row.querySelectorAll('.src-chip')];
  const more = row.querySelector('.src-more');
  const base = Number(more.dataset.more) || 0;
  const show = (extra) => {
    more.hidden = base + extra <= 0;
    more.textContent = moreLabel(base + extra);
  };
  for (const c of chips) c.hidden = false;
  show(0);
  if (!row.offsetParent || getComputedStyle(row).flexWrap !== 'wrap') return;
  const rows = () => new Set([...chips.filter((c) => !c.hidden), ...(more.hidden ? [] : [more])].map((e) => e.offsetTop)).size;
  let folded = 0;
  for (let i = chips.length - 1; i >= 1 && rows() > 2; i--) {
    chips[i].hidden = true;
    show(++folded);
  }
}

/** The quiet lines under a reply. */
export function noticeList(notices) {
  return el('div', { class: 'msg-notes' }, notices.map((t) => el('p', { class: 'msg-note' }, t)));
}

/** A small part of the reply's text as code (what a link that may not be followed becomes). */
function codeOf(text) {
  return el('code', {}, text);
}

/**
 * The pass over drawn answer text (design 1.1 "Tools and the typewriter", rule 5): a citation
 * "[2]" of a source that exists becomes a small link to it; with `allowed` (the live link rule
 * while a reply is being written) a link whose address the chat doesn't hold becomes
 * "label (address)" with the address as code, as the PC writes it in the finished reply. Nothing
 * inside code, and nothing that was already done, is touched. Returns true when a link was taken
 * out. Never part of renderMarkdown, so what is drawn stays a pure function of the text.
 */
export function decorate(root, { sources = [], allowed = null } = {}) {
  let unlinked = false;
  if (allowed) {
    for (const a of root.querySelectorAll('a[href]:not(.cite)')) {
      if (linkAllowed(a.getAttribute('href'), allowed)) continue;
      const href = a.getAttribute('href');
      const label = a.textContent;
      const frag = document.createDocumentFragment();
      if (!label.trim() || label.trim() === href) frag.appendChild(codeOf(href));
      else frag.append(label, ' (', codeOf(href), ')');
      a.replaceWith(frag);
      unlinked = true;
    }
  }
  const byN = new Map(sources.filter(isSource).map((s) => [s.n, s]));
  if (!byN.size) return unlinked;
  const known = new Set(byN.keys());
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode: (n) => (n.parentElement?.closest('code, pre, a, .cite-group') || !n.data.includes('[')
      ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
  });
  const found = [];
  for (let n = walker.nextNode(); n; n = walker.nextNode()) found.push(n);
  for (const node of found) {
    const parts = citeParts(node.data, known);
    if (parts.length === 1 && typeof parts[0] === 'string') continue;
    const frag = document.createDocumentFragment();
    for (const p of parts) {
      if (typeof p === 'string') { frag.append(p); continue; }
      frag.appendChild(citeGroup(p, byN));
    }
    node.replaceWith(frag);
  }
  return unlinked;
}

function citeLink(s, text) {
  const label = `Source ${s.n}: ${sourceName(s)}`;
  const href = sourceHref(s);
  if (href) return el('a', { class: 'cite', href, target: '_blank', rel: 'noopener noreferrer', 'aria-label': label, title: str(s.title) || undefined }, text);
  if (s.kind === 'file' && openFileSource) {
    const b = el('button', { type: 'button', class: 'cite', 'aria-label': label, title: str(s.quote) || undefined }, text);
    b.addEventListener('click', () => openFileSource?.(s));
    return b;
  }
  return el('span', { class: 'cite is-static', 'aria-label': label }, text);
}

function citeGroup(part, byN) {
  const nums = part.text.slice(1, -1).split(/(\s*[,;]\s*)/);
  if (part.ns.length === 1) return el('span', { class: 'cite-group' }, citeLink(byN.get(part.ns[0]), part.text));
  const g = el('span', { class: 'cite-group' }, '[');
  let k = 0;
  for (const piece of nums) {
    if (/^\s*[,;]\s*$/.test(piece)) { g.append(piece); continue; }
    const n = part.ns[k++];
    g.append(n ? citeLink(byN.get(n), piece) : piece);
  }
  g.append(']');
  return g;
}
