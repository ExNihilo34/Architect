// The artifact panel: what a reply made (a page, a document, a program, a drawing), shown beside
// the chat with a live preview, its versions, Copy and Download. One panel for the whole app:
// the chat opens it for a card in a reply, a project's library for an artifact in its list.
//
// Where the content comes from:
// * "local": the text of the reply itself (ui/artifactparse.js). This is all there is while the
//   reply is being written, and for a PC that keeps no artifacts (the setting is off).
// * "kept": the artifact as the PC keeps it (GET /api/artifacts/{id}), with every version.
// The live preview of a page or drawing is a frame that loads the PC's sandboxed copy
// (/api/artifacts/{id}/versions/{n}/view): it may run its own scripts and can reach nothing else.
// Text and Markdown are drawn by this page (markdown.js), never as HTML of their own.

import { api } from '../api.js';
import { renderMarkdown, highlight } from '../markdown.js';
import { h, icon, iconButton, copyText, timeAgo, announce, isPhone } from './dom.js';
import { openMenu, confirmDialog, promptDialog, dialogOpen, popoverOpen } from './overlay.js';
import { toast } from './toasts.js';
import { kindOf, describeArtifact, fileName, artifactIcon } from './artifactparse.js';

export const T = Object.freeze({
  panel: 'Artifact',
  preview: 'Preview',
  code: 'Code',
  text: 'Text',
  copy: 'Copy',
  copied: 'Copied',
  download: 'Download',
  close: 'Close',
  more: 'More',
  wider: 'Use the whole window',
  narrower: 'Back to the side',
  writing: 'Being written…',
  noPreviewYet: 'The preview appears when the reply is finished.',
  gone: 'This artifact was deleted. What you see is the text from the reply.',
  loadFailed: 'Couldn’t load this artifact.',
  edit: 'Edit',
  save: 'Save as a new version',
  cancel: 'Cancel',
  rename: 'Rename…',
  remove: 'Delete artifact…',
  older: 'Older version',
  newer: 'Newer version',
});

const HIGHLIGHT_MAX = 200_000; // characters; longer code is shown without colours
const ICONS = { page: 'globe', image: 'image', doc: 'fileText', code: 'code' };
const WIDE = 1100; // px: from here the panel sits beside the chat; under it, over it

let panel = null;

/** The one panel (made on first use). app: the element it is added to (the app's flex row). */
export function mountArtifactPanel(app) {
  if (panel) return panel;
  panel = createPanel(app);
  return panel;
}

export const artifactPanel = () => panel;

/** "Version 2 of 3". */
export function versionLabel(n, history) {
  const list = Array.isArray(history) ? history : [];
  const at = list.findIndex((v) => v.n === n);
  if (at < 0 || list.length < 2) return list.length === 1 ? 'Version 1' : '';
  return `Version ${at + 1} of ${list.length}`;
}

/** Which tab a kind of artifact opens on, and what its tabs are. */
export function tabsFor(kind, { kept = false, writing = false } = {}) {
  if (kind === 'html' || kind === 'svg') {
    const canPreview = kept && !writing;
    return { tabs: ['preview', 'code'], first: canPreview ? 'preview' : 'code', canPreview };
  }
  if (kind === 'markdown') return { tabs: ['preview', 'code'], first: 'preview', canPreview: true };
  return { tabs: [], first: 'code', canPreview: false };
}

function createPanel(app) {
  // cur: what is open. { title, language, kind, local: { content, writing }, ref: { id, version } | null,
  //   source: { chatId, messageId, at } | null, data: the kept artifact | null, version: n shown,
  //   tab, tabChosen, editing, gone, loading, failed }
  let cur = null;
  let wide = false;
  let frameKey = '';
  let lastFocus = null;
  let loadSeq = 0;

  const iconBox = h('span', { class: 'art-icon' });
  const titleEl = h('h2', { class: 'art-title' });
  const metaEl = h('div', { class: 'art-meta' });
  const tabsEl = h('div', { class: 'segmented art-tabs', role: 'radiogroup', 'aria-label': 'Show' });
  const copyBtn = iconButton('copy', T.copy, { onClick: copy });
  const dlBtn = iconButton('download', T.download, { onClick: download });
  const wideBtn = iconButton('external', T.wider, { cls: 'only-wide', onClick: () => { wide = !wide; render(); } });
  const moreBtn = iconButton('more', T.more, { onClick: openMore });
  const closeBtn = iconButton('x', T.close, { onClick: () => close() });
  const head = h('header', { class: 'art-head' },
    iconBox, h('div', { class: 'art-head-text' }, titleEl, metaEl),
    h('div', { class: 'art-actions' }, tabsEl, copyBtn, dlBtn, wideBtn, moreBtn, closeBtn));

  const body = h('div', { class: 'art-body' });
  const prevBtn = iconButton('chevronLeft', T.older, { cls: 'sm', onClick: () => step(-1) });
  const nextBtn = iconButton('chevronRight', T.newer, { cls: 'sm', onClick: () => step(1) });
  const versionEl = h('span', { class: 'art-version' });
  const aboutEl = h('span', { class: 'art-about' });
  const editBtn = h('button', { type: 'button', class: 'btn btn-ghost btn-sm' }, icon('pencil', 14), T.edit);
  const foot = h('footer', { class: 'art-foot' },
    h('div', { class: 'art-versions' }, prevBtn, versionEl, nextBtn), aboutEl, editBtn);
  editBtn.addEventListener('click', startEdit);

  const el = h('aside', { class: 'art-panel', 'aria-label': T.panel, hidden: true }, head, body, foot);
  app.appendChild(el);

  el.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || dialogOpen() || popoverOpen()) return;
    if (cur?.editing) return; // Esc in the editor must not throw the text away
    e.preventDefault();
    close();
  });

  const history = () => (cur?.data && Array.isArray(cur.data.history) ? cur.data.history : []);
  const shown = () => history().find((v) => v.n === cur.version) || null;
  const kind = () => cur.data?.kind || cur.kind || kindOf(cur.language, cur.local?.content || '');
  const language = () => cur.data?.language ?? cur.language ?? '';
  const title = () => cur.data?.title || cur.title || 'Untitled';
  const content = () => (shown() ? shown().content : cur.local?.content || '');
  const writing = () => !shown() && !!cur.local?.writing;

  function setTab(tab) {
    cur.tab = tab;
    cur.tabChosen = true;
    render();
  }

  function render() {
    if (!cur) return;
    const k = kind();
    const text = content();
    const { tabs, first, canPreview } = tabsFor(k, { kept: !!shown(), writing: writing() });
    if (!cur.tabChosen || !tabs.includes(cur.tab)) cur.tab = first;
    if (cur.tab === 'preview' && !canPreview && (k === 'html' || k === 'svg') && !cur.tabChosen) cur.tab = 'code';
    app.classList.toggle('art-open', true);
    app.classList.toggle('art-wide', wide);
    wideBtn.setAttribute('aria-label', wide ? T.narrower : T.wider);
    wideBtn.dataset.tip = wide ? T.narrower : T.wider;
    wideBtn.setAttribute('aria-pressed', String(wide));

    iconBox.replaceChildren(icon(ICONS[artifactIcon(k)], 18));
    titleEl.textContent = title();
    metaEl.textContent = writing() ? `${T.writing} ${describeArtifact({ kind: k, language: language(), content: text })}`
      : describeArtifact({ kind: k, language: language(), content: text });

    tabsEl.hidden = !tabs.length || !!cur.editing;
    tabsEl.replaceChildren(...tabs.map((t) => {
      const b = h('button', { type: 'button', role: 'radio', 'aria-checked': String(cur.tab === t) },
        t === 'preview' ? T.preview : k === 'markdown' ? T.text : T.code);
      b.addEventListener('click', () => setTab(t));
      return b;
    }));

    renderBody(k, text, canPreview);

    const list = history();
    const at = list.findIndex((v) => v.n === cur.version);
    const many = list.length > 1;
    prevBtn.hidden = nextBtn.hidden = !many;
    prevBtn.disabled = at <= 0;
    nextBtn.disabled = at < 0 || at >= list.length - 1;
    versionEl.textContent = versionLabel(cur.version, list);
    versionEl.hidden = !versionEl.textContent;
    const v = shown();
    const bits = [];
    if (v?.modelName) bits.push(v.modelName);
    else if (v?.by) bits.push('Edited by you');
    if (v?.createdAt) bits.push(timeAgo(v.createdAt));
    if (cur.gone) bits.length = 0;
    aboutEl.textContent = cur.gone ? T.gone : cur.failed ? T.loadFailed : bits.join(' · ');
    editBtn.hidden = !cur.data || !!cur.editing || cur.gone || at !== list.length - 1;
    foot.hidden = !!cur.editing || (!many && !aboutEl.textContent && editBtn.hidden);
    moreBtn.hidden = !cur.data || cur.gone;
  }

  function renderBody(k, text, canPreview) {
    if (cur.editing) return; // the editor stays as it is while it is open
    if (cur.tab === 'preview' && (k === 'html' || k === 'svg')) {
      if (!canPreview) {
        frameKey = '';
        body.className = 'art-body is-note';
        body.replaceChildren(h('p', { class: 'art-note' }, T.noPreviewYet));
        return;
      }
      const key = `${cur.data.id}/${cur.version}`;
      if (frameKey === key && body.querySelector('iframe')) return;
      frameKey = key;
      body.className = 'art-body is-frame';
      // sandbox here and in the answer's own policy: scripts, and nothing else.
      body.replaceChildren(h('iframe', {
        class: 'art-frame', title: `${T.preview}: ${title()}`, sandbox: 'allow-scripts', referrerpolicy: 'no-referrer',
        src: `/api/artifacts/${cur.data.id}/versions/${cur.version}/view`,
      }));
      return;
    }
    frameKey = '';
    if (cur.tab === 'preview' && k === 'markdown') {
      body.className = 'art-body is-doc';
      const doc = h('div', { class: 'md art-doc' });
      try {
        doc.innerHTML = renderMarkdown(text);
      } catch {
        doc.textContent = text;
      }
      keepScroll(() => body.replaceChildren(doc));
      return;
    }
    body.className = 'art-body is-code';
    const code = h('code', {});
    if (text.length <= HIGHLIGHT_MAX) code.innerHTML = highlight(text, k === 'markdown' ? 'markdown' : language());
    else code.textContent = text;
    const pre = h('pre', { class: `art-code${k === 'text' || k === 'markdown' ? ' wrap' : ''}`, tabindex: '0' }, code);
    keepScroll(() => body.replaceChildren(pre));
  }

  /** Redraw the body where the reader was; while text is being written, stay at its end. */
  function keepScroll(draw) {
    const atEnd = body.scrollHeight - body.scrollTop - body.clientHeight < 40;
    const top = body.scrollTop;
    draw();
    body.scrollTop = writing() && atEnd ? body.scrollHeight : top;
  }

  function step(by) {
    const list = history();
    const at = list.findIndex((v) => v.n === cur.version);
    const next = list[at + by];
    if (!next) return;
    cur.version = next.n;
    render();
    announce(versionLabel(cur.version, list));
  }

  async function copy() {
    const ok = await copyText(content());
    if (!ok) { toast("Couldn't copy. Select the text and copy it instead.", { kind: 'error' }); return; }
    copyBtn.replaceChildren(icon('check', 18));
    copyBtn.classList.add('is-copied');
    announce(T.copied);
    setTimeout(() => { copyBtn.replaceChildren(icon('copy', 18)); copyBtn.classList.remove('is-copied'); }, 1600);
  }

  function download() {
    const a = document.createElement('a');
    let url = '';
    if (shown() && !cur.gone) {
      a.href = `/api/artifacts/${cur.data.id}/versions/${cur.version}/download`;
    } else {
      url = URL.createObjectURL(new Blob([content()], { type: 'application/octet-stream' }));
      a.href = url;
    }
    a.download = fileName(title(), language(), kind());
    a.rel = 'noopener';
    document.body.appendChild(a);
    a.click();
    a.remove();
    if (url) setTimeout(() => URL.revokeObjectURL(url), 10_000);
  }

  function openMore() {
    openMenu(moreBtn, [
      { label: T.rename, icon: 'pencil', onSelect: rename },
      { sep: true },
      { label: T.remove, icon: 'trash', danger: true, onSelect: remove },
    ]);
  }

  async function rename() {
    const id = cur?.data?.id;
    if (!id) return;
    const name = await promptDialog({ title: 'Rename artifact', label: 'Title', value: title(), maxLength: 120 });
    if (!name || !cur || cur.data?.id !== id) return;
    try {
      cur.data = await api.patch(`/api/artifacts/${id}`, { title: name });
      render();
      changed();
    } catch (err) {
      toast(err.message, { kind: 'error' });
    }
  }

  async function remove() {
    const id = cur?.data?.id;
    if (!id) return;
    const ok = await confirmDialog({
      title: 'Delete this artifact?',
      message: 'All its versions are deleted from your PC. The replies that wrote it keep their text.',
      confirm: 'Delete', danger: true,
    });
    if (!ok) return;
    try {
      await api.del(`/api/artifacts/${id}`);
      changed();
      close();
    } catch (err) {
      toast(err.message, { kind: 'error' });
    }
  }

  function startEdit() {
    if (!cur?.data) return;
    cur.editing = true;
    const area = h('textarea', { class: 'art-editor', spellcheck: 'false', 'aria-label': `${T.edit}: ${title()}` });
    area.value = content();
    const save = h('button', { type: 'button', class: 'btn btn-primary btn-sm' }, T.save);
    const cancel = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, T.cancel);
    const bar = h('div', { class: 'art-edit-bar' }, cancel, save);
    body.className = 'art-body is-edit';
    body.replaceChildren(area, bar);
    frameKey = '';
    render();
    area.focus();
    const stop = () => { cur.editing = false; render(); };
    cancel.addEventListener('click', stop);
    save.addEventListener('click', async () => {
      const id = cur.data.id;
      save.disabled = true;
      try {
        const data = await api.post(`/api/artifacts/${id}/versions`, { content: area.value });
        if (!cur || cur.data?.id !== id) return;
        cur.data = data;
        cur.version = data.version;
        cur.editing = false;
        cur.tabChosen = false;
        render();
        changed();
      } catch (err) {
        save.disabled = false;
        toast(err.message, { kind: 'error' });
      }
    });
  }

  /** Others on this page (a library list) hear that an artifact changed. */
  function changed() {
    document.dispatchEvent(new CustomEvent('architect:artifacts'));
  }

  async function load(id, version) {
    const seq = ++loadSeq;
    cur.loading = true;
    try {
      const data = await api.get(`/api/artifacts/${id}`);
      if (seq !== loadSeq || !cur) return;
      cur.data = data;
      const list = history();
      cur.version = list.some((v) => v.n === version) ? version : data.version;
      cur.gone = false;
      cur.failed = false;
    } catch (err) {
      if (seq !== loadSeq || !cur) return;
      cur.data = null;
      cur.gone = err.status === 404;
      cur.failed = err.status !== 404;
    } finally {
      if (seq === loadSeq && cur) {
        cur.loading = false;
        render();
      }
    }
  }

  /**
   * Open an artifact. spec: { title, language, kind, content, writing, ref: { id, version } | null,
   * source: { chatId, messageId, at } | null }. Text from the reply shows at once; the kept
   * artifact (versions, preview) arrives a moment later.
   */
  function open(spec, { focus = true } = {}) {
    lastFocus = focus ? document.activeElement : lastFocus;
    const same = cur && spec.ref && cur.data?.id === spec.ref.id;
    cur = {
      title: spec.title || '', language: spec.language || '', kind: spec.kind || '',
      local: { content: spec.content || '', writing: !!spec.writing },
      ref: spec.ref || null, source: spec.source || null,
      data: same ? cur.data : null, version: spec.ref?.version || 0,
      tab: 'code', tabChosen: false, editing: false, gone: false, failed: false, loading: false,
    };
    frameKey = same ? frameKey : '';
    loadSeq++;
    el.hidden = false;
    render();
    if (spec.ref) load(spec.ref.id, spec.ref.version);
    if (focus) requestAnimationFrame(() => closeBtn.focus({ preventScroll: true }));
  }

  /** Open a kept artifact by its id (a library list). */
  function openKept(summary, opts) {
    open({
      title: summary.title, language: summary.language, kind: summary.kind, content: '',
      ref: { id: summary.id, version: summary.version }, source: null,
    }, opts);
  }

  /**
   * The reply the open artifact comes from was drawn again: found is its artifact in the text now
   * ({ title, language, content, closed }) and ref what the PC kept of it (once the reply is done).
   */
  function sync(source, found, ref) {
    if (!cur || !cur.source || cur.source.messageId !== source.messageId || cur.source.at !== source.at) return;
    if (cur.source.chatId !== source.chatId) return;
    if (found) {
      const local = { content: found.content, writing: !found.closed };
      const moved = local.content !== cur.local.content || local.writing !== cur.local.writing;
      cur.local = local;
      cur.title = found.title || cur.title;
      cur.language = found.language ?? cur.language;
      if (moved && !shown()) render();
    }
    if (ref && (!cur.ref || cur.ref.id !== ref.id || cur.ref.version !== ref.version)) {
      cur.ref = { id: ref.id, version: ref.version };
      cur.version = ref.version;
      cur.tabChosen = false; // the preview can take over now
      load(ref.id, ref.version);
    }
  }

  function close({ restore = true } = {}) {
    if (!cur) return;
    cur = null;
    loadSeq++;
    frameKey = '';
    wide = false;
    el.hidden = true;
    body.replaceChildren(); // (a page that plays sound or runs a timer stops with its frame)
    app.classList.remove('art-open', 'art-wide');
    if (restore && lastFocus && lastFocus.isConnected) lastFocus.focus({ preventScroll: true });
    lastFocus = null;
    document.dispatchEvent(new CustomEvent('architect:artifact-closed'));
  }

  return {
    el,
    open,
    openKept,
    sync,
    close,
    isOpen: () => !!cur,
    /** { chatId, messageId, at } of the reply the open artifact is from, or null. */
    source: () => cur?.source || null,
    /** True when the panel covers the chat instead of sitting beside it. */
    covers: () => !!cur && (wide || window.innerWidth < WIDE || isPhone()),
    WIDE,
  };
}
