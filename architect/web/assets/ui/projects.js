// Projects (design 1.3): the Projects page (#/projects), a project's page (#/project/<id>) with its
// message box, chats, Instructions and Files, and the dialogs the sidebar and the chat use too:
// new project, edit, delete (with Undo), move a chat, view a file's text, and "Files go into
// projects" for a file dropped on a chat. Words and pure helpers: ui/projectops.js.
//
// Everything that comes from outside (names, descriptions, instructions, file names, a file's
// text) is put on the page as text nodes; the text viewer is one <pre>.
import { api } from '../api.js';
import { h, icon, iconButton, clear, kbd, timeAgo, coarsePointer, announce, usingKeyboard, segmented } from './dom.js';
import { state, set, on, notify, navigate } from './store.js';
import { openMenu, openModal, confirmDialog, choiceDialog, promptDialog } from './overlay.js';
import { toast } from './toasts.js';
import { createComposer } from './composer.js';
import { newChatTools, resetDraftTools } from './toolsmenu.js';
import { newChatCouncil } from './council.js';
import { setFileSourceOpener } from './steps.js';
import { chatTitle, refreshChats, hideChats } from './chatops.js';
import {
  T, UNDO_MS, projectsSupported, projectName, plural, metaLine, filterProjects, kindLabel, fmtSize, capacity,
  instructionsWarning, instructionsPreview, fileLine, plainPreview, nameFromFile, stillReading, chatsOf, moveTargets, uploadText,
  loadProjects, getProject, createProject, patchProject, removeFile, fileText, downloadUrl, moveChat, pendingDeletes,
  uploadsOf, queueUploads, dropUpload, retryUpload, dropUploadsOf, setUploadListener,
} from './projectops.js';
import { T as TT, threadsSupported, plainChats, groupThreads, countsLine, summaryBadge } from './threadstate.js';
import { projectChat, newThreadDialog, threadCard, onThreadChange } from './threads.js';
import { openMemory } from './memory.js';
import { memorySupported } from './memorystate.js';
import { artifactPanel } from './artifacts.js';
import { artifactIcon, describeArtifact } from './artifactparse.js';

const enc = encodeURIComponent;
const LIB_ICONS = { page: 'globe', image: 'image', doc: 'fileText', code: 'code' };
const fileCount = (p) => (Array.isArray(p?.files) ? p.files.length : Number(p?.files) || 0);

// ---------------------------------------------------------------------------------------------
// Dialogs
// ---------------------------------------------------------------------------------------------

let dlgSeq = 0;

/** Name + description: "New project" and "Edit details". Resolves {name, description} or null. */
function detailsDialog({ title, confirm, name = '', description = '' }) {
  return new Promise((resolve) => {
    let result = null;
    const id = `pdlg-${++dlgSeq}`;
    const nameInput = h('input', { class: 'input', type: 'text', value: name, maxlength: '200', autocomplete: 'off', 'aria-label': 'Name' });
    const descInput = h('textarea', { class: 'textarea', rows: '3', maxlength: '2000', 'aria-label': T.descLabel, 'aria-describedby': `${id}-help` });
    descInput.value = description;
    const okBtn = h('button', { type: 'submit', class: 'btn btn-primary' }, confirm);
    const cancelBtn = h('button', { type: 'button', class: 'btn btn-secondary' }, 'Cancel');
    const error = h('p', { class: 'form-error', role: 'alert', hidden: true });
    const sync = () => { okBtn.disabled = !nameInput.value.trim(); };
    nameInput.addEventListener('input', sync);
    sync();
    const form = h('form', { class: 'dialog project-dialog', 'aria-labelledby': id, novalidate: true },
      h('h2', { id }, title),
      h('label', { class: 'field' }, h('span', { class: 'field-label' }, 'Name'), nameInput),
      h('label', { class: 'field' }, h('span', { class: 'field-label' }, T.descLabel), descInput,
        h('span', { class: 'field-hint', id: `${id}-help` }, T.descHelp)),
      error,
      h('div', { class: 'dialog-actions' }, cancelBtn, okBtn));
    const modal = openModal(form, { onClose: () => resolve(result), initialFocus: nameInput });
    cancelBtn.addEventListener('click', () => modal.close());
    form.addEventListener('submit', (e) => {
      e.preventDefault();
      const n = nameInput.value.trim().replace(/\s+/g, ' ');
      if (!n) { nameInput.focus(); return; }
      result = { name: n, description: descInput.value.trim() };
      modal.close();
    });
  });
}

/** "New project": creates it and opens it (or, with thenMove, moves that chat into it and stays). */
export async function newProjectDialog({ thenMove = '' } = {}) {
  const got = await detailsDialog({ title: 'New project', confirm: 'Create' });
  if (!got) return null;
  let p;
  try {
    p = await createProject(got);
  } catch (err) {
    toast(err.message, { kind: 'error' });
    return null;
  }
  if (thenMove) {
    try {
      await moveChat(thenMove, p.id);
      toast(`Moved to ${projectName(p)}`, { kind: 'success' });
    } catch (err) {
      toast(err.message, { kind: 'error' });
    }
  } else {
    navigate(`#/project/${enc(p.id)}`);
  }
  return p;
}

export async function editDetails(p) {
  const got = await detailsDialog({ title: 'Edit details', confirm: 'Save', name: p.name, description: p.description || '' });
  if (!got) return;
  try {
    await patchProject(p.id, got);
  } catch (err) {
    toast(err.message, { kind: 'error' });
  }
}

export async function renameProject(p) {
  const name = await promptDialog({ title: 'Rename project', label: 'Name', value: projectName(p), maxLength: 200 });
  if (!name || name === p.name) return;
  try {
    await patchProject(p.id, { name: name.replace(/\s+/g, ' ') });
  } catch (err) {
    toast(err.message, { kind: 'error' });
  }
}

export async function setProjectStarred(p, starred) {
  try {
    await patchProject(p.id, { starred });
  } catch (err) {
    toast(err.message, { kind: 'error' });
  }
}

/** The delete dialog: resolves {chats: 'keep' | 'delete'} or null. */
function deleteDialog(p, chatCount) {
  return new Promise((resolve) => {
    let result = null;
    const id = `pdlg-${++dlgSeq}`;
    const n = fileCount(p);
    let also = false;
    const box = h('span', { class: 'check-box', 'aria-hidden': 'true' }, icon('check', 12));
    const check = h('button', { type: 'button', role: 'checkbox', class: 'tool-check delete-chats', 'aria-checked': 'false' }, box,
      chatCount === 1 ? 'Also delete the chat in this project' : `Also delete the ${chatCount} chats in this project`);
    check.addEventListener('click', () => {
      also = !also;
      check.setAttribute('aria-checked', String(also));
    });
    const cancelBtn = h('button', { type: 'button', class: 'btn btn-secondary' }, 'Cancel');
    const okBtn = h('button', { type: 'button', class: 'btn btn-danger-fill' }, 'Delete');
    const el = h('div', { class: 'dialog', role: 'alertdialog', 'aria-labelledby': id },
      h('h2', { id }, `Delete "${projectName(p)}"?`),
      h('p', {}, `Its instructions and ${plural(n, 'file')} will be deleted.`),
      chatCount ? check : null,
      h('div', { class: 'dialog-actions' }, cancelBtn, okBtn));
    const modal = openModal(el, { onClose: () => resolve(result), initialFocus: cancelBtn });
    cancelBtn.addEventListener('click', () => modal.close());
    okBtn.addEventListener('click', () => { result = { chats: also ? 'delete' : 'keep' }; modal.close(); });
  });
}

/** Delete a project: asks, takes it off the page, and only tells the PC after the Undo time. */
export async function deleteProject(p) {
  const chatIds = chatsOf(state.chats, p.id).map((c) => c.id);
  const how = await deleteDialog(p, chatIds.length);
  if (!how || pendingDeletes.has(p.id)) return false;
  const index = state.projects.findIndex((x) => x.id === p.id);
  const saved = index >= 0 ? state.projects[index] : null;
  const wasOpen = state.route.name === 'project' && state.route.id === p.id;
  const openChatGoes = how.chats === 'delete' && state.chat && chatIds.includes(state.chat.id);
  const entry = { timer: 0, done: false, chats: how.chats };
  pendingDeletes.set(p.id, entry);
  set({ projects: state.projects.filter((x) => x.id !== p.id) });
  if (how.chats === 'delete') hideChats(chatIds);
  else notify('chats');
  if (wasOpen) navigate('#/projects', { replace: true });
  else if (openChatGoes) navigate('#/new', { replace: true });

  const finish = async () => {
    try {
      await api.del(`/api/projects/${enc(p.id)}?chats=${how.chats}`);
    } catch (err) {
      if (err.status !== 404) {
        toast(`The project couldn't be deleted. ${err.message}`, { kind: 'error' });
        pendingDeletes.delete(p.id);
        hideChats(chatIds, false);
        loadProjects();
        refreshChats();
        return;
      }
    }
    pendingDeletes.delete(p.id);
    dropUploadsOf(p.id);
    hideChats(chatIds, false);
    loadProjects();
    refreshChats();
  };
  entry.timer = setTimeout(() => {
    if (entry.done) return;
    entry.done = true;
    finish();
  }, UNDO_MS);
  entry.flush = () => {
    fetch(`/api/projects/${enc(p.id)}?chats=${how.chats}`, { method: 'DELETE', credentials: 'same-origin', keepalive: true }).catch(() => {});
  };

  const undo = () => {
    if (entry.done) return;
    entry.done = true;
    clearTimeout(entry.timer);
    pendingDeletes.delete(p.id);
    hideChats(chatIds, false);
    if (saved && !state.projects.some((x) => x.id === p.id)) {
      const list = [...state.projects];
      list.splice(Math.min(index, list.length), 0, saved);
      set({ projects: list });
    }
    if (wasOpen) navigate(`#/project/${enc(p.id)}`);
    loadProjects();
    refreshChats();
  };
  toast(T.deleted, { kind: 'success', duration: UNDO_MS, action: { label: 'Undo', onClick: undo, focus: usingKeyboard() } });
  return true;
}

// Leaving the page during the Undo time still deletes the project.
window.addEventListener('pagehide', () => {
  for (const entry of pendingDeletes.values()) {
    if (entry.done) continue;
    entry.done = true;
    clearTimeout(entry.timer);
    entry.flush?.();
  }
  pendingDeletes.clear();
});

/** "Move chat": the projects (the current one checked), "New project…" and "No project". */
export function openMoveDialog(chat) {
  if (!chat || !chat.id) return;
  const id = `pdlg-${++dlgSeq}`;
  const current = chat.projectId || '';
  const list = h('div', { class: 'move-list', role: 'listbox', 'aria-labelledby': id });
  const searchInput = h('input', { type: 'search', placeholder: 'Search projects', 'aria-label': 'Search projects', autocomplete: 'off', spellcheck: 'false' });
  const search = h('div', { class: 'search move-search', role: 'search' }, icon('search', 16), searchInput);
  const closeBtn = iconButton('x', 'Close', { cls: 'sm dialog-close' });
  const el = h('div', { class: 'dialog move-dialog', 'aria-labelledby': id },
    h('div', { class: 'dialog-head' }, h('h2', { id }, 'Move chat'), closeBtn),
    state.projects.length ? search : null,
    list);
  let modal = null;
  const pick = async (projectId) => {
    modal.close();
    if (projectId === current) return;
    try {
      await moveChat(chat.id, projectId);
      const p = state.projects.find((x) => x.id === projectId);
      toast(p ? `Moved to ${projectName(p)}` : 'Moved out of the project', { kind: 'success' });
    } catch (err) {
      toast(err.message, { kind: 'error' });
    }
  };
  const row = (label, iconName, selected, onClick, cls = '') => {
    const b = h('button', { type: 'button', role: 'option', class: `menu-item move-row ${cls}`.trim(), 'aria-selected': String(!!selected) },
      icon(iconName, 16), h('span', { class: 'menu-label' }, label), selected ? icon('check', 16, 'menu-check') : null);
    b.addEventListener('click', onClick);
    return b;
  };
  const render = () => {
    clear(list);
    const targets = moveTargets(state.projects, searchInput.value, current);
    for (const t of targets) list.appendChild(row(t.name, 'folder', t.current, () => pick(t.id)));
    if (state.projects.length && !targets.length) list.appendChild(h('p', { class: 'move-empty' }, T.noMatch(searchInput.value.trim())));
    if (list.childElementCount) list.appendChild(h('div', { class: 'menu-sep', role: 'separator' }));
    list.appendChild(row('New project…', 'plus', false, () => { modal.close(); newProjectDialog({ thenMove: chat.id }); }));
    list.appendChild(row('No project', 'x', !current, () => pick('')));
  };
  searchInput.addEventListener('input', render);
  list.addEventListener('keydown', (e) => {
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
    const items = [...list.querySelectorAll('.move-row')];
    const i = items.indexOf(document.activeElement);
    const next = items[(i + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length];
    next?.focus();
    e.preventDefault();
  });
  render();
  modal = openModal(el, { initialFocus: () => (state.projects.length && !coarsePointer() ? searchInput : list.querySelector('.move-row')) });
  closeBtn.addEventListener('click', () => modal.close());
}

/** Wrap the first place where quote occurs in text (spaces may differ) in <mark>. */
function textWithQuote(text, quote) {
  const q = (quote || '').trim();
  if (q.length >= 4) {
    let at = text.indexOf(q);
    let len = q.length;
    if (at < 0) {
      const words = q.split(/\s+/).slice(0, 16).map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
      const m = new RegExp(words.join('\\s+')).exec(text);
      if (m) { at = m.index; len = m[0].length; }
    }
    if (at >= 0) {
      const mark = h('mark', {}, text.slice(at, at + len));
      return { nodes: [text.slice(0, at), mark, text.slice(at + len)], mark };
    }
  }
  return { nodes: [text], mark: null };
}

/** "View text": the text the model reads, in pieces of 200,000 characters. */
export function openFileText(projectId, file, quote = '') {
  const id = `pdlg-${++dlgSeq}`;
  const pre = h('pre', { class: 'file-text' });
  const body = h('div', { class: 'file-text-body scroll', tabindex: '0', 'aria-label': 'Text of the file' },
    h('div', { class: 'file-text-loading', 'aria-hidden': 'true' }, [88, 94, 72, 90, 60].map((w) => h('span', { class: 'skeleton-line', style: { width: `${w}%` } }))));
  const more = h('button', { type: 'button', class: 'btn btn-secondary btn-sm', hidden: true }, 'Show more');
  const closeBtn = iconButton('x', 'Close', { cls: 'sm dialog-close' });
  const el = h('div', { class: 'dialog text-dialog', 'aria-labelledby': id },
    h('div', { class: 'dialog-head' }, h('h2', { id }, file.name || 'File'), closeBtn),
    h('p', { class: 'text-dialog-line' }, T.viewTextLine),
    body,
    h('div', { class: 'text-dialog-foot' }, more));
  const modal = openModal(el, { initialFocus: closeBtn });
  closeBtn.addEventListener('click', () => modal.close());
  let shown = 0;
  const load = async () => {
    more.disabled = true;
    try {
      const got = await fileText(projectId, file.id, shown);
      const text = typeof got?.text === 'string' ? got.text : '';
      if (!shown) {
        const { nodes, mark } = textWithQuote(text, quote);
        pre.replaceChildren(...nodes.map((n) => (typeof n === 'string' ? document.createTextNode(n) : n)));
        body.replaceChildren(text ? pre : h('p', { class: 'file-text-empty' }, 'No text found in this file.'));
        if (mark) requestAnimationFrame(() => mark.scrollIntoView({ block: 'center' }));
      } else {
        pre.appendChild(document.createTextNode(text));
      }
      shown += text.length;
      more.hidden = !(Number(got?.total) > shown) || !text;
    } catch (err) {
      body.replaceChildren(h('p', { class: 'file-text-empty' }, err.status === 404 ? T.fileGone : err.message));
    } finally {
      more.disabled = false;
    }
  };
  more.addEventListener('click', load);
  load();
}

// A file chip or citation under a reply in a project opens the file's text at the passage.
setFileSourceOpener((s) => {
  const pid = state.chat?.projectId;
  if (!pid || typeof s.fileId !== 'string' || !s.fileId) {
    toast(T.fileGone, { kind: 'warning' });
    return;
  }
  openFileText(pid, { id: s.fileId, name: typeof s.title === 'string' ? s.title : '' }, typeof s.quote === 'string' ? s.quote : '');
});

/** A file that isn't a picture was dropped on a chat: offer a project made from it. */
export async function filesOnChat(files) {
  if (!files.length) return;
  if (!projectsSupported()) {
    toast('Only pictures can be added to a message.', { kind: 'warning' });
    return;
  }
  const one = files.length === 1;
  const choice = await choiceDialog({
    title: 'Files go into projects',
    message: one ? 'Create a project with this file?' : 'Create a project with these files?',
    buttons: [{ label: 'Cancel', value: null }, { label: 'Create project', value: 'create', cls: 'btn-primary' }],
  });
  if (choice !== 'create') return;
  let p;
  try {
    p = await createProject({ name: nameFromFile(files[0].name) });
  } catch (err) {
    toast(err.message, { kind: 'error' });
    return;
  }
  queueUploads(p.id, files);
  navigate(`#/project/${enc(p.id)}`);
}

/** Download a file: always saved, never opened (the PC sends it as an attachment). */
function download(projectId, f) {
  const a = h('a', { href: downloadUrl(projectId, f.id), download: f.name || 'file', hidden: true });
  document.body.appendChild(a);
  a.click();
  a.remove();
}

// ---------------------------------------------------------------------------------------------
// The two pages
// ---------------------------------------------------------------------------------------------

export function createProjectsView({ toggleSidebar, openDrawer, openModelPicker, newChat, startChat }) {
  // ---- top bar (the same controls as on a chat) ------------------------------------------
  const menuBtn = iconButton('menu', 'Open chats', { cls: 'only-phone', onClick: () => openDrawer() });
  const expandBtn = iconButton('sidebar', 'Open sidebar', { cls: 'only-desktop', kbd: kbd('mod', 'B'), onClick: () => toggleSidebar() });
  const newBtnDesktop = iconButton('compose', 'New chat', { cls: 'only-desktop', kbd: kbd('mod', 'shift', 'O'), onClick: () => newChat() });
  const newBtnPhone = iconButton('compose', 'New chat', { cls: 'only-phone', onClick: () => newChat() });
  const topbar = h('header', { class: 'topbar' }, h('div', { class: 'topbar-left' }, menuBtn, expandBtn, newBtnDesktop),
    h('div', { class: 'topbar-right' }, newBtnPhone));
  const banner = h('div', { class: 'banner', role: 'status', hidden: true });
  const page = h('div', { class: 'proj-page' });
  const scroller = h('div', { class: 'proj-scroll scroll' }, page);
  const el = h('main', { class: 'main proj-main', id: 'main' }, topbar, banner, scroller);

  let mode = ''; // 'list' | 'project' | ''
  let projectId = '';
  let loadSeq = 0;
  let pollTimer = 0;
  let loadFailed = false;
  let devices = null; // device id -> name (on the PC)

  function renderTopbar() {
    const collapsed = state.sidebarCollapsed;
    expandBtn.hidden = !collapsed;
    newBtnDesktop.hidden = !collapsed;
  }

  function renderBanner() {
    const conn = state.connection;
    banner.hidden = !(conn === 'reconnecting' || conn === 'offline');
    if (banner.hidden) return;
    banner.classList.toggle('is-offline', conn === 'offline');
    banner.replaceChildren(
      conn === 'offline' ? h('span', { class: 'dot err' }) : h('span', { class: 'spinner', 'aria-hidden': 'true' }),
      conn === 'offline' ? "Can't reach Architect on your PC. Retrying…" : 'Reconnecting…');
  }
  scroller.addEventListener('scroll', () => topbar.classList.toggle('has-divider', scroller.scrollTop > 0), { passive: true });

  /** The page can't reach the PC: what it shows is kept, greyed, with "Try again". */
  function staleLine(onRetry) {
    const retry = h('button', { type: 'button', class: 'link-btn' }, 'Try again');
    retry.addEventListener('click', onRetry);
    return h('div', { class: 'proj-stale', role: 'status' }, icon('alert', 14), h('span', {}, T.stale), retry);
  }

  // ---- Projects page ---------------------------------------------------------------------
  const listSearch = h('input', { type: 'search', placeholder: 'Search projects', 'aria-label': 'Search projects', autocomplete: 'off', spellcheck: 'false', enterkeyhint: 'search' });
  const listSearchBox = h('div', { class: 'search proj-search', role: 'search' }, icon('search', 16), listSearch);
  const newBtn = h('button', { type: 'button', class: 'btn btn-primary proj-new' }, icon('plus', 16), 'New project');
  newBtn.addEventListener('click', () => newProjectDialog());
  const grid = h('div', { class: 'proj-grid', role: 'list', 'aria-label': 'Projects' });
  const listNote = h('div', { class: 'proj-list-note' });
  const listPage = h('div', { class: 'proj-list' },
    h('div', { class: 'proj-list-head' }, h('h1', {}, 'Projects'), newBtn),
    listSearchBox, listNote, grid);
  listSearch.addEventListener('input', () => renderList());
  listSearch.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && listSearch.value) {
      e.stopPropagation();
      listSearch.value = '';
      renderList();
    }
  });

  function card(p) {
    const name = projectName(p);
    const a = h('a', { class: 'proj-card', href: `#/project/${enc(p.id)}`, role: 'listitem', 'data-id': p.id },
      h('div', { class: 'proj-card-name' }, h('span', {}, name), p.starred ? icon('starFilled', 14, 'proj-star') : null),
      h('p', { class: 'proj-card-desc' }, typeof p.description === 'string' ? p.description : ''),
      h('div', { class: 'proj-card-meta' }, metaLine(p, timeAgo(p.updatedAt))));
    const badge = threadsSupported(state.status) ? summaryBadge(p) : '';
    if (badge) a.appendChild(h('div', { class: `proj-card-work${p.review > 0 ? ' is-you' : ''}` }, h('span', { class: 'th-dot', 'aria-hidden': 'true' }), badge));
    if (p.starred) a.setAttribute('aria-label', `${name}, starred`);
    return a;
  }

  function renderList() {
    if (mode !== 'list') return;
    clear(grid);
    clear(listNote);
    const stale = !!state.projectsError || (state.connection !== 'ok' && state.connection !== 'connecting');
    listPage.classList.toggle('is-stale', stale && state.projectsLoaded && state.projects.length > 0);
    if (!state.projectsLoaded) {
      grid.setAttribute('aria-busy', 'true');
      for (let i = 0; i < 6; i++) {
        grid.appendChild(h('div', { class: 'proj-card is-skeleton', 'aria-hidden': 'true' },
          h('span', { class: 'skeleton-line', style: { width: `${[46, 58, 38, 52, 44, 60][i]}%`, height: '14px' } }),
          h('span', { class: 'skeleton-line', style: { width: '88%' } }),
          h('span', { class: 'skeleton-line', style: { width: '64%' } }),
          h('span', { class: 'skeleton-line', style: { width: '40%', marginTop: '4px' } })));
      }
      return;
    }
    grid.removeAttribute('aria-busy');
    if (stale) listNote.appendChild(staleLine(() => loadProjects()));
    const q = listSearch.value.trim();
    listSearchBox.hidden = !state.projects.length && !q;
    if (!state.projects.length) {
      if (state.projectsError) {
        listNote.replaceChildren();
        grid.appendChild(h('div', { class: 'proj-empty' }, icon('alert', 20), h('p', {}, state.projectsError), (() => {
          const b = h('button', { type: 'button', class: 'btn btn-secondary' }, 'Try again');
          b.addEventListener('click', () => loadProjects());
          return b;
        })()));
        return;
      }
      const b = h('button', { type: 'button', class: 'btn btn-primary' }, icon('plus', 16), 'New project');
      b.addEventListener('click', () => newProjectDialog());
      grid.appendChild(h('div', { class: 'proj-empty' }, icon('folder', 20), h('p', {}, T.empty), b));
      return;
    }
    const shown = filterProjects(state.projects, q);
    if (!shown.length) {
      grid.appendChild(h('div', { class: 'proj-empty is-search' }, icon('search', 20), h('p', {}, T.noMatch(q))));
      return;
    }
    for (const p of shown) grid.appendChild(card(p));
  }

  // ---- a project's page ------------------------------------------------------------------
  let starting = false;
  const composer = createComposer({
    onSend: (payload) => start(payload),
    onStop: () => {},
    openModelPicker,
    busy: () => starting,
    placeholder: T.placeholder,
    onFiles: (files) => { if (projectId) queueUploads(projectId, files); },
  });
  const back = h('a', { class: 'proj-back', href: '#/projects' }, icon('chevronLeft', 16), 'Projects');
  const head = h('div', { class: 'proj-head' });
  // Where a message typed here goes: the project chat (which can start threads), or a new chat.
  let target = 'project';
  const useProjectChat = () => threadsSupported(state.status) && target === 'project';
  const targetPick = segmented([{ value: 'project', label: TT.projectChat }, { value: 'chat', label: 'New chat' }], target, (v) => {
    target = v;
    syncTarget();
    composer.focus();
  }, { label: 'Where your message goes' });
  const targetHelp = h('p', { class: 'proj-target-help' });
  const targetBox = h('div', { class: 'proj-target', hidden: true }, targetPick, targetHelp);
  const composerBox = h('div', { class: 'proj-composer' }, targetBox, composer.el, composer.statusEl);
  const instrCard = h('section', { class: 'proj-box instr-box', 'aria-label': 'Instructions' });
  const filesCard = h('section', { class: 'proj-box files-box', 'aria-label': 'Files' });
  const filesHome = h('div', { class: 'files-home' }, filesCard);
  const memoryCard = h('section', { class: 'proj-box memory-box', 'aria-label': TT.memory, hidden: true });
  const libraryCard = h('section', { class: 'proj-box library-box', 'aria-label': TT.library, hidden: true });
  const libraryHome = h('div', { class: 'files-home' }, libraryCard);
  const side = h('div', { class: 'proj-side' }, instrCard, filesHome, memoryCard, libraryHome);
  const phoneRows = h('div', { class: 'proj-rows' });
  const pchatBox = h('section', { class: 'proj-pchat', 'aria-label': TT.projectChat, hidden: true });
  const threadsBox = h('section', { class: 'proj-threads', 'aria-label': TT.threads, hidden: true });
  const chatsBox = h('section', { class: 'proj-chats', 'aria-label': 'Chats in this project' });
  const lower = h('div', { class: 'proj-lower' }, pchatBox, threadsBox, chatsBox);
  const layout = h('div', { class: 'proj-layout' }, head, composerBox, side, phoneRows, lower);

  function syncTarget() {
    const on = threadsSupported(state.status);
    targetBox.hidden = !on;
    targetPick.setValue(target);
    targetHelp.textContent = target === 'project' ? TT.projectChatHelp : 'A chat of your own in this project, with its instructions, files and memory.';
    const input = composer.el.querySelector('.composer-input');
    if (input) input.placeholder = useProjectChat() ? TT.placeholder : T.placeholder;
  }
  const gone = h('div', { class: 'proj-gone', hidden: true });
  const projectNote = h('div', { class: 'proj-list-note' });
  const projectPage = h('div', { class: 'proj-detail' }, back, projectNote, layout, gone);
  const fileInput = h('input', { type: 'file', class: 'proj-file-input', multiple: true, hidden: true, 'aria-label': 'Add files' });
  fileInput.addEventListener('change', () => {
    if (projectId && fileInput.files?.length) queueUploads(projectId, [...fileInput.files]);
    fileInput.value = '';
  });
  projectPage.appendChild(fileInput);
  let renaming = false;
  let filesSheet = null;

  async function start(payload) {
    const p = state.project;
    if (!p || starting) { composer.restore(payload.content, payload.images); return; }
    starting = true;
    composer.update();
    let created;
    try {
      if (useProjectChat()) {
        created = await projectChat(p.id);
      } else {
        const tools = newChatTools();
        created = await api.post('/api/chats', { title: '', systemPrompt: '', projectId: p.id, ...(tools ? { tools } : {}), ...newChatCouncil() });
      }
    } catch (err) {
      composer.restore(payload.content, payload.images);
      if (err.status === 404) showGone();
      else toast(err.message, { kind: 'error' });
      return;
    } finally {
      starting = false;
      composer.update();
    }
    resetDraftTools();
    startChat(created, payload);
  }

  function nameEditor(p) {
    renaming = true;
    const input = h('input', { class: 'proj-name-input', value: projectName(p), 'aria-label': 'Project name', maxlength: '200' });
    let done = false;
    const finish = async (save) => {
      if (done) return;
      done = true;
      renaming = false;
      const value = input.value.trim().replace(/\s+/g, ' ');
      if (save && value && value !== p.name) {
        try {
          await patchProject(p.id, { name: value });
        } catch (err) {
          toast(err.message, { kind: 'error' });
        }
      }
      renderProject();
      head.querySelector('.proj-name')?.focus({ preventScroll: true });
    };
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); finish(true); }
      else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); finish(false); }
    });
    input.addEventListener('blur', () => finish(true));
    requestAnimationFrame(() => { input.focus(); input.select(); });
    return input;
  }

  function renderHead(p) {
    if (renaming) return;
    clear(head);
    if (!p) {
      head.append(h('span', { class: 'skeleton-line', style: { width: '36%', height: '22px' } }),
        h('span', { class: 'skeleton-line', style: { width: '62%', marginTop: '14px' } }));
      return;
    }
    const name = projectName(p);
    const nameBtn = h('button', { type: 'button', class: 'proj-name', 'data-tip': 'Rename' }, name);
    nameBtn.addEventListener('click', () => {
      nameBtn.replaceWith(nameEditor(p));
    });
    const star = iconButton(p.starred ? 'starFilled' : 'star', p.starred ? 'Unstar project' : 'Star project',
      { size: 16, cls: `sm proj-star-btn${p.starred ? ' is-on' : ''}`, attrs: { 'aria-pressed': String(!!p.starred) } });
    star.addEventListener('click', () => setProjectStarred(p, !p.starred));
    const more = iconButton('more', 'Project options', { size: 16, cls: 'sm', attrs: { 'aria-haspopup': 'menu' } });
    more.addEventListener('click', () => openMenu(more, [
      { label: p.starred ? 'Unstar' : 'Star', icon: p.starred ? 'starFilled' : 'star', onSelect: () => setProjectStarred(p, !p.starred) },
      { label: 'Edit details', icon: 'pencil', onSelect: () => editDetails(p) },
      { sep: true },
      { label: 'Delete', icon: 'trash', danger: true, onSelect: () => deleteProject(p) },
    ], { placement: 'bottom-start', title: name }));
    head.append(h('div', { class: 'proj-title-row' }, h('h1', {}, nameBtn), star, more));
    if (typeof p.description === 'string' && p.description.trim()) head.append(h('p', { class: 'proj-desc' }, p.description));
  }

  function renderInstructions(p) {
    clear(instrCard);
    const editBtn = iconButton('pencil', 'Edit instructions', { size: 16, cls: 'sm' });
    editBtn.addEventListener('click', () => instructionsDialog(p));
    instrCard.appendChild(h('div', { class: 'box-head' }, h('h2', {}, 'Instructions'), p && p.instructions ? editBtn : null));
    if (!p) {
      instrCard.append(h('span', { class: 'skeleton-line', style: { width: '90%' } }), h('span', { class: 'skeleton-line', style: { width: '70%' } }));
      return;
    }
    const text = instructionsPreview(p.instructions);
    if (text) {
      const b = h('button', { type: 'button', class: 'instr-preview', 'aria-label': 'Edit instructions' }, text);
      b.addEventListener('click', () => instructionsDialog(p));
      instrCard.appendChild(b);
    } else {
      const b = h('button', { type: 'button', class: 'box-add' }, icon('plus', 16), T.addInstructions);
      b.addEventListener('click', () => instructionsDialog(p));
      instrCard.append(b, h('p', { class: 'box-help' }, T.instructionsHelp));
    }
  }

  function fileRow(p, f) {
    const line = fileLine(f, devices);
    const more = iconButton('more', `Options for ${f.name}`, { size: 16, cls: 'sm file-more', tip: 'More options', attrs: { 'aria-haspopup': 'menu' } });
    more.addEventListener('click', () => openMenu(more, [
      { label: 'View text', icon: 'fileText', disabled: f.status !== 'ready', onSelect: () => openFileText(p.id, f) },
      { label: 'Download', icon: 'download', onSelect: () => download(p.id, f) },
      { sep: true },
      { label: 'Remove', icon: 'trash', danger: true, onSelect: () => removeFileFlow(p, f) },
    ], { placement: 'bottom-end', title: f.name }));
    return h('div', { class: `file-row is-${f.status}`, role: 'listitem', 'data-id': f.id },
      icon('fileText', 16, 'file-icon'),
      h('div', { class: 'file-main' },
        h('span', { class: 'file-name' }, f.name),
        h('span', { class: `file-sub${line.warn ? ' is-warn' : ''}${f.status === 'processing' ? ' is-live' : ''}` }, line.text),
        line.by ? h('span', { class: 'file-note' }, line.by) : null,
        line.note ? h('span', { class: 'file-note' }, line.note) : null),
      more);
  }

  function uploadRow(u) {
    const kids = [icon('fileText', 16, 'file-icon')];
    const main = h('div', { class: 'file-main' }, h('span', { class: 'file-name' }, u.name),
      h('span', { class: `file-sub${u.state === 'refused' ? ' is-warn' : ''}`, 'aria-live': u.state === 'uploading' ? undefined : 'polite' }, uploadText(u)));
    if (u.state === 'uploading') {
      const bar = h('div', { class: 'progress upload-bar', role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': '100', 'aria-label': `Uploading ${u.name}` }, h('span'));
      const pctv = Math.round((u.progress || 0) * 100);
      bar.style.setProperty('--p', `${pctv}%`);
      bar.setAttribute('aria-valuenow', String(pctv));
      main.appendChild(bar);
    }
    kids.push(main);
    if (u.state === 'refused') {
      const b = h('button', { type: 'button', class: 'btn btn-ghost btn-sm upload-action' }, 'Dismiss');
      b.addEventListener('click', () => dropUpload(u.id));
      kids.push(b);
    } else if (u.state === 'interrupted') {
      const b = h('button', { type: 'button', class: 'btn btn-ghost btn-sm upload-action' }, 'Try again');
      b.addEventListener('click', () => retryUpload(u.id));
      kids.push(b, iconButton('x', `Remove ${u.name}`, { size: 16, cls: 'sm', tip: 'Remove', onClick: () => dropUpload(u.id) }));
    } else {
      kids.push(iconButton('x', `Cancel ${u.name}`, { size: 16, cls: 'sm upload-cancel', tip: 'Cancel', onClick: () => dropUpload(u.id) }));
    }
    return h('div', { class: `file-row upload-row is-${u.state}`, role: 'listitem', 'data-upload': u.id }, kids);
  }

  function renderFiles(p) {
    const row = filesCard.contains(document.activeElement) ? document.activeElement.closest('[data-id],[data-upload]') : null;
    const focusKey = row ? row.dataset.id || row.dataset.upload : null;
    clear(filesCard);
    const addBtn = h('button', { type: 'button', class: 'btn btn-secondary btn-sm files-add' }, icon('plus', 14), 'Add files');
    addBtn.addEventListener('click', () => fileInput.click());
    const files = p && Array.isArray(p.files) ? p.files : [];
    filesCard.appendChild(h('div', { class: 'box-head' }, h('h2', {}, 'Files'), p ? addBtn : null));
    if (!p) {
      filesCard.append(h('span', { class: 'skeleton-line', style: { width: '80%' } }), h('span', { class: 'skeleton-line', style: { width: '60%' } }));
      return;
    }
    const cap = capacity(p.knowledge, files);
    if (cap) {
      const capEl = h('div', { class: `capacity${cap.warn ? ' is-warn' : ''}` }, h('p', {}, cap.text));
      if (cap.bar) {
        const bar = h('div', { class: 'cap-bar', 'aria-hidden': 'true' }, h('span'));
        bar.style.setProperty('--p', `${Math.round(cap.fill * 100)}%`);
        capEl.appendChild(bar);
      }
      filesCard.appendChild(capEl);
    }
    const ups = uploadsOf(p.id);
    if (!files.length && !ups.length) {
      filesCard.appendChild(h('p', { class: 'box-help' }, T.noFiles));
      return;
    }
    const list = h('div', { class: 'file-list', role: 'list' });
    for (const u of ups) list.appendChild(uploadRow(u));
    for (const f of files) list.appendChild(fileRow(p, f));
    filesCard.appendChild(list);
    if (focusKey) {
      const target = filesCard.querySelector(`[data-id="${CSS.escape(focusKey)}"] button, [data-upload="${CSS.escape(focusKey)}"] button`);
      target?.focus({ preventScroll: true });
    }
  }

  function renderRows(p) {
    clear(phoneRows);
    if (!p) return;
    const files = Array.isArray(p.files) ? p.files : [];
    const ups = uploadsOf(p.id);
    const instr = h('button', { type: 'button', class: 'proj-row' }, icon('sliders', 18),
      h('span', { class: 'proj-row-text' }, h('span', { class: 'proj-row-title' }, 'Instructions'),
        h('span', { class: 'proj-row-sub' }, instructionsPreview(p.instructions).split('\n')[0] || T.addInstructions)),
      icon('chevronRight', 16, 'proj-row-chev'));
    instr.addEventListener('click', () => instructionsDialog(p));
    const cap = capacity(p.knowledge, files);
    const busy = ups.find((u) => u.state === 'uploading' || u.state === 'waiting');
    const filesRow = h('button', { type: 'button', class: 'proj-row', 'aria-haspopup': 'dialog' }, icon('fileText', 18),
      h('span', { class: 'proj-row-text' }, h('span', { class: 'proj-row-title' }, `Files · ${files.length}`),
        h('span', { class: 'proj-row-sub' }, busy ? uploadText(busy) : cap ? cap.text : files.length ? `${files.length} files` : T.noFiles)),
      icon('chevronRight', 16, 'proj-row-chev'));
    filesRow.addEventListener('click', () => openFilesSheet());
    phoneRows.append(instr, filesRow);
    const row = (iconName, title, sub, onClick) => {
      const b = h('button', { type: 'button', class: 'proj-row' }, icon(iconName, 18),
        h('span', { class: 'proj-row-text' }, h('span', { class: 'proj-row-title' }, title), h('span', { class: 'proj-row-sub' }, sub)),
        icon('chevronRight', 16, 'proj-row-chev'));
      b.addEventListener('click', onClick);
      return b;
    };
    if (memorySupported(state.status)) {
      const n = Number(p.memoryNotes) || 0;
      phoneRows.appendChild(row('bookmark', TT.memory, n ? plural(n, 'note') : 'Nothing yet', () => showMemory(p)));
    }
    if (threadsSupported(state.status) || Number(p.artifacts) > 0) {
      const n = Number(p.artifacts) || 0;
      phoneRows.appendChild(row('layers', TT.library, n ? plural(n, 'item') : 'Nothing yet', () => openSheet(libraryCard, libraryHome)));
    }
  }

  // ---- project chat, threads, memory, library (2.1) ---------------------------------------
  function showMemory(p) {
    openMemory({ scope: p.id, title: projectName(p), onChange: () => loadProject({ quiet: true }) });
  }

  function renderProjectChat(p) {
    const on = !!p && threadsSupported(state.status);
    pchatBox.hidden = !on;
    if (!on) return;
    clear(pchatBox);
    const threads = Array.isArray(p.threads) ? p.threads : [];
    const summary = p.chatId ? state.chats.find((c) => c.id === p.chatId) : null;
    if (!p.chatId) return void (pchatBox.hidden = true);
    const line = countsLine(threads);
    pchatBox.appendChild(h('a', { class: 'proj-chat proj-pchat-link', href: `#/chat/${enc(p.chatId)}` },
      h('span', { class: 'proj-chat-title' }, icon('chat', 16, 'proj-pchat-icon'), TT.projectChat,
        summary?.generating ? h('span', { class: 'th-pill is-live' }, h('span', { class: 'th-dot', 'aria-hidden': 'true' }), 'Writing') : null,
        h('span', { class: 'proj-chat-when' }, summary ? timeAgo(summary.updatedAt) : '')),
      h('span', { class: 'proj-chat-preview' }, line ? `Threads: ${line}` : summary?.preview ? plainPreview(summary.preview) : 'Open the conversation with this project.')));
  }

  function renderThreads(p) {
    const on = !!p && threadsSupported(state.status);
    threadsBox.hidden = !on;
    if (!on) return;
    const focusId = threadsBox.contains(document.activeElement) ? document.activeElement.closest('[data-id]')?.dataset.id : null;
    clear(threadsBox);
    const add = h('button', { type: 'button', class: 'btn btn-secondary btn-sm th-new' }, icon('plus', 14), TT.newThread);
    add.addEventListener('click', () => newThreadDialog(p));
    threadsBox.appendChild(h('div', { class: 'proj-threads-head' }, h('h2', { class: 'proj-chats-label' }, TT.threads), add));
    const model = state.status?.model;
    const note = !model || model.state !== 'loaded' ? TT.noModel : model.tools === false ? TT.needsModel : '';
    const threads = Array.isArray(p.threads) ? p.threads : [];
    if (note && (threads.length || model?.tools === false)) threadsBox.appendChild(h('p', { class: 'proj-threads-note' }, icon('info', 14), h('span', {}, note)));
    if (!threads.length) {
      threadsBox.appendChild(h('p', { class: 'proj-no-chats' }, TT.noThreads));
      return;
    }
    for (const g of groupThreads(threads)) {
      const list = h('div', { class: 'th-list', role: 'list', 'aria-label': g.title });
      for (const c of g.threads) list.appendChild(threadCard(c));
      threadsBox.append(h('h3', { class: `th-group is-${g.key}` }, g.title, h('span', { class: 'th-group-n' }, String(g.threads.length))), list);
    }
    if (focusId) threadsBox.querySelector(`[data-id="${CSS.escape(focusId)}"] .th-card-link`)?.focus({ preventScroll: true });
  }

  function renderMemoryBox(p) {
    const on = !!p && memorySupported(state.status);
    memoryCard.hidden = !on;
    if (!on) return;
    clear(memoryCard);
    const n = Number(p.memoryNotes) || 0;
    const open = h('button', { type: 'button', class: 'btn btn-secondary btn-sm files-add' }, n ? 'Open' : 'Add a note');
    open.addEventListener('click', () => showMemory(p));
    memoryCard.append(h('div', { class: 'box-head' }, h('h2', {}, TT.memory), open),
      h('p', { class: 'box-help' }, n ? `${plural(n, 'note')}. ${TT.memoryHelp}` : TT.memoryHelp));
  }

  // The library: what the project's chats and threads made (artifacts), newest first.
  let library = { id: '', key: '', items: null };
  async function loadLibrary(p) {
    const key = `${p.id}|${p.artifacts}|${state.status?.threads?.version ?? ''}`;
    if (library.key === key) return;
    library = { id: p.id, key, items: library.id === p.id ? library.items : null };
    try {
      const got = await api.get(`/api/artifacts?project=${enc(p.id)}`);
      if (library.key !== key) return;
      library.items = Array.isArray(got?.artifacts) ? got.artifacts : [];
    } catch {
      if (library.key !== key) return;
      library.items = library.items || [];
      library.key = '';
    }
    if (mode === 'project' && state.project?.id === p.id) renderLibrary(state.project);
  }

  function renderLibrary(p) {
    const on = !!p && (threadsSupported(state.status) || Number(p.artifacts) > 0);
    libraryCard.hidden = !on;
    if (!on) return;
    clear(libraryCard);
    libraryCard.appendChild(h('div', { class: 'box-head' }, h('h2', {}, TT.library)));
    const items = library.id === p.id ? library.items : null;
    if (!Number(p.artifacts) && !(items && items.length)) {
      libraryCard.appendChild(h('p', { class: 'box-help' }, TT.noLibrary));
      return;
    }
    if (!items) {
      libraryCard.append(h('span', { class: 'skeleton-line', style: { width: '80%' } }), h('span', { class: 'skeleton-line', style: { width: '60%' } }));
    } else {
      const list = h('div', { class: 'file-list lib-list', role: 'list' });
      for (const a of items) {
        if (!a || typeof a.id !== 'string') continue;
        const title = typeof a.title === 'string' && a.title.trim() ? a.title : 'Untitled';
        const b = h('button', { type: 'button', class: 'file-row lib-row', role: 'listitem', 'data-id': a.id },
          icon(LIB_ICONS[artifactIcon(a.kind)] || 'code', 16, 'file-icon'),
          h('span', { class: 'file-main' }, h('span', { class: 'file-name' }, title),
            h('span', { class: 'file-sub' }, [describeArtifact(a), typeof a.chatTitle === 'string' && a.chatTitle ? `from “${a.chatTitle}”` : ''].filter(Boolean).join(' · '))));
        b.addEventListener('click', () => {
          libSheet?.close();
          artifactPanel()?.openKept(a);
        });
        list.appendChild(b);
      }
      libraryCard.appendChild(list);
    }
    loadLibrary(p);
  }

  let libSheet = null;
  function openSheet(card, home) {
    if (libSheet) return;
    const id = `pdlg-${++dlgSeq}`;
    const closeBtn = h('button', { type: 'button', class: 'sheet-done' }, 'Done');
    const sheet = h('div', { class: 'dialog full-sheet', 'aria-labelledby': id },
      h('div', { class: 'full-sheet-head' }, h('h2', { id }, projectName(state.project)), closeBtn),
      h('div', { class: 'full-sheet-body scroll' }, card));
    libSheet = openModal(sheet, { onClose: () => { libSheet = null; home.appendChild(card); }, initialFocus: closeBtn });
    closeBtn.addEventListener('click', () => libSheet?.close());
  }

  function openFilesSheet() {
    if (filesSheet) return;
    const id = `pdlg-${++dlgSeq}`;
    const closeBtn = h('button', { type: 'button', class: 'sheet-done' }, 'Done');
    const sheet = h('div', { class: 'dialog full-sheet', 'aria-labelledby': id },
      h('div', { class: 'full-sheet-head' }, h('h2', { id }, projectName(state.project)), closeBtn),
      h('div', { class: 'full-sheet-body scroll' }, filesCard));
    filesSheet = openModal(sheet, {
      onClose: () => {
        filesSheet = null;
        filesHome.appendChild(filesCard);
      },
      initialFocus: closeBtn,
    });
    closeBtn.addEventListener('click', () => filesSheet?.close());
  }

  function renderChats(p) {
    clear(chatsBox);
    if (!p) {
      chatsBox.appendChild(h('h2', { class: 'proj-chats-label' }, 'Chats'));
      for (const w of [70, 54, 62]) {
        chatsBox.appendChild(h('div', { class: 'proj-chat is-skeleton', 'aria-hidden': 'true' },
          h('span', { class: 'skeleton-line', style: { width: `${w}%` } }), h('span', { class: 'skeleton-line', style: { width: `${w + 20}%` } })));
      }
      return;
    }
    const chats = chatsOf(plainChats(state.chats), p.id);
    chatsBox.appendChild(h('h2', { class: 'proj-chats-label' }, 'Chats'));
    if (!chats.length) {
      chatsBox.appendChild(h('p', { class: 'proj-no-chats' }, T.noChats));
      return;
    }
    const list = h('div', { role: 'list' });
    for (const c of chats) {
      list.appendChild(h('a', { class: 'proj-chat', href: `#/chat/${enc(c.id)}`, role: 'listitem' },
        h('span', { class: 'proj-chat-title' }, chatTitle(c), h('span', { class: 'proj-chat-when' }, timeAgo(c.updatedAt))),
        c.preview ? h('span', { class: 'proj-chat-preview' }, plainPreview(c.preview)) : null));
    }
    chatsBox.appendChild(list);
  }

  function renderProject() {
    if (mode !== 'project') return;
    const p = state.project && state.project.id === projectId ? state.project : null;
    const stale = !!p && (loadFailed || (state.connection !== 'ok' && state.connection !== 'connecting'));
    layout.classList.toggle('is-stale', stale);
    clear(projectNote);
    if (stale) projectNote.appendChild(staleLine(() => loadProject()));
    renderHead(p);
    renderInstructions(p);
    renderFiles(p);
    renderRows(p);
    syncTarget();
    renderProjectChat(p);
    renderThreads(p);
    renderMemoryBox(p);
    renderLibrary(p);
    renderChats(p);
    if (p && p.files?.some((f) => f.addedBy && f.addedBy !== 'pc') && !devices && state.auth?.local) loadDevices();
  }

  async function loadDevices() {
    devices = new Map();
    try {
      const list = await api.get('/api/devices');
      for (const d of Array.isArray(list) ? list : list?.devices || []) if (d && d.id) devices.set(d.id, typeof d.name === 'string' ? d.name : '');
      renderProject();
    } catch { /* names are a nicety */ }
  }

  function showGone() {
    layout.hidden = true;
    clear(projectNote);
    const btn = h('a', { class: 'btn btn-secondary', href: '#/projects' }, 'Back to Projects');
    gone.replaceChildren(icon('folder', 24), h('p', {}, T.gone), btn);
    gone.hidden = false;
    dropUploadsOf(projectId);
    if (state.project?.id === projectId) set({ project: null });
  }

  async function loadProject({ quiet = false } = {}) {
    const id = projectId;
    const seq = ++loadSeq;
    clearTimeout(pollTimer);
    try {
      const p = await getProject(id);
      if (seq !== loadSeq || id !== projectId || mode !== 'project') return;
      loadFailed = false;
      if (!p || typeof p !== 'object') throw new Error('bad answer');
      p.files = Array.isArray(p.files) ? p.files : [];
      set({ project: p });
      renderProject();
      if (stillReading(p) || uploadsOf(p.id).some((u) => u.state === 'uploading' || u.state === 'waiting')) {
        pollTimer = setTimeout(() => loadProject({ quiet: true }), 1000);
      }
    } catch (err) {
      if (seq !== loadSeq || id !== projectId || mode !== 'project') return;
      if (err.status === 404) {
        showGone();
        return;
      }
      loadFailed = true;
      renderProject();
      if (!state.project && !quiet) {
        // Nothing to keep: say so where the page would be.
        layout.hidden = true;
        const retry = h('button', { type: 'button', class: 'btn btn-secondary' }, 'Try again');
        retry.addEventListener('click', () => { gone.hidden = true; layout.hidden = false; renderProject(); loadProject(); });
        gone.replaceChildren(icon('alert', 24), h('p', {}, err.message), retry);
        gone.hidden = false;
      }
    }
  }

  /** The instructions dialog: a large text field, Save; full screen on a phone. */
  function instructionsDialog(p) {
    const id = `pdlg-${++dlgSeq}`;
    const area = h('textarea', { class: 'textarea instr-input', 'aria-labelledby': id, 'aria-describedby': `${id}-help`, maxlength: '200000', spellcheck: 'true' });
    area.value = p.instructions || '';
    const warn = h('p', { class: 'instr-warn', 'aria-live': 'polite' });
    const sync = () => { warn.textContent = instructionsWarning(area.value, state.status?.model?.contextSize); };
    area.addEventListener('input', sync);
    sync();
    const saveBtn = h('button', { type: 'submit', class: 'btn btn-primary' }, 'Save');
    const cancelBtn = h('button', { type: 'button', class: 'btn btn-secondary' }, 'Cancel');
    const form = h('form', { class: 'dialog instr-dialog', 'aria-labelledby': id, novalidate: true },
      h('h2', { id }, 'Instructions'),
      h('p', { id: `${id}-help`, class: 'instr-help' }, T.instructionsHelp),
      area, warn,
      h('div', { class: 'dialog-actions' }, cancelBtn, saveBtn));
    const before = area.value;
    let saving = false;
    const modal = openModal(form, {
      initialFocus: area,
      canClose: async () => saving || area.value === before || confirmDialog({ title: 'Discard your changes?', message: 'The instructions you typed will be lost.', confirm: 'Discard', danger: true }),
    });
    cancelBtn.addEventListener('click', () => modal.requestClose());
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (area.value === before) { modal.close(); return; }
      saving = true;
      saveBtn.disabled = true;
      try {
        await patchProject(p.id, { instructions: area.value });
        modal.close();
        announce('Instructions saved.');
      } catch (err) {
        toast(err.message, { kind: 'error' });
        saving = false;
        saveBtn.disabled = false;
      }
    });
  }

  async function removeFileFlow(p, f) {
    const ok = await confirmDialog({ title: `Remove "${f.name}" from this project?`, confirm: 'Remove', danger: true });
    if (!ok) return;
    try {
      await removeFile(p.id, f.id);
    } catch (err) {
      if (err.status !== 404) toast(err.message, { kind: 'error' });
    }
    if (state.project?.id === p.id) {
      state.project.files = state.project.files.filter((x) => x.id !== f.id);
      notify('project');
    }
    loadProject({ quiet: true });
    loadProjects();
  }

  // Dropping files anywhere on a project's page adds them.
  let dropDepth = 0;
  let dropOverlay = null;
  const hasFiles = (e) => mode === 'project' && !layout.hidden && [...(e.dataTransfer?.types || [])].includes('Files');
  const hideDrop = () => { dropDepth = 0; dropOverlay?.remove(); dropOverlay = null; };
  el.addEventListener('dragenter', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    dropDepth++;
    if (dropOverlay) return;
    dropOverlay = h('div', { class: 'proj-drop' }, h('div', {}, icon('fileText', 24), h('p', {}, T.dropHere)));
    el.appendChild(dropOverlay);
  });
  el.addEventListener('dragover', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = 'copy';
  });
  el.addEventListener('dragleave', (e) => {
    if (!hasFiles(e)) return;
    dropDepth = Math.max(0, dropDepth - 1);
    if (!dropDepth) hideDrop();
  });
  el.addEventListener('drop', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    hideDrop();
    if (projectId && e.dataTransfer.files?.length) queueUploads(projectId, [...e.dataTransfer.files]);
  });
  window.addEventListener('dragend', hideDrop);

  // A file reached the PC: its own row ("Reading…") replaces the upload's, then the page asks again.
  setUploadListener((pid, file) => {
    loadProjects();
    if (mode !== 'project' || pid !== projectId || !state.project) return;
    if (file && file.id && !state.project.files.some((f) => f.id === file.id)) state.project.files.unshift(file);
    renderProject();
    clearTimeout(pollTimer);
    pollTimer = setTimeout(() => loadProject({ quiet: true }), 800);
  });

  // ---- switching -------------------------------------------------------------------------
  function showList() {
    const fresh = mode !== 'list';
    mode = 'list';
    projectId = '';
    clearTimeout(pollTimer);
    if (state.project) set({ project: null });
    if (fresh) {
      page.replaceChildren(listPage);
      scroller.scrollTop = 0;
    }
    renderList();
    loadProjects();
  }

  function showProject(id) {
    const fresh = mode !== 'project' || projectId !== id;
    mode = 'project';
    if (fresh) {
      projectId = id;
      loadFailed = false;
      renaming = false;
      filesSheet?.close();
      layout.hidden = false;
      gone.hidden = true;
      const cached = state.projects.find((x) => x.id === id);
      set({ project: null });
      page.replaceChildren(projectPage);
      scroller.scrollTop = 0;
      renderProject();
      // (The name is known from the list already: show it at once.)
      if (cached) renderHead({ ...cached, files: [] });
      // A chat may have moved here from another device since the list was last fetched.
      refreshChats();
    }
    loadProject();
    if (fresh) requestAnimationFrame(() => composer.focus());
  }

  function leave() {
    mode = '';
    projectId = '';
    clearTimeout(pollTimer);
    filesSheet?.close();
    libSheet?.close();
    if (state.project) set({ project: null });
  }

  function resume() {
    if (mode === 'list') loadProjects();
    else if (mode === 'project') loadProject({ quiet: true });
  }

  on('sidebarCollapsed', renderTopbar);
  on('connection', () => {
    renderBanner();
    if (state.connection === 'ok') resume();
    else if (mode === 'list') renderList();
    else renderProject();
  });
  on('projects projectsLoaded projectsError', () => renderList());
  on('project', () => { if (mode === 'project' && state.project) renderProject(); });
  on('chats', () => {
    if (mode !== 'project') return;
    const p = state.project && state.project.id === projectId ? state.project : null;
    renderChats(p);
    renderProjectChat(p);
  });
  // A thread changed (here, or the PC says so): the page asks again, quietly.
  onThreadChange(() => {
    refreshChats();
    loadProjects();
    if (mode === 'project') loadProject({ quiet: true });
  });
  let workKey = '';
  on('status', () => {
    const key = `${state.status?.threads?.version ?? ''}|${state.status?.memory?.version ?? ''}|${threadsSupported(state.status)}`;
    if (key === workKey) return;
    const first = !workKey;
    workKey = key;
    if (first) return;
    if (mode === 'project') loadProject({ quiet: true });
    else if (mode === 'list') loadProjects();
  });
  on('uploads', () => {
    if (mode !== 'project') return;
    const p = state.project && state.project.id === projectId ? state.project : null;
    renderFiles(p);
    renderRows(p);
    if (p && uploadsOf(p.id).some((u) => u.state === 'waiting' || u.state === 'uploading')) {
      clearTimeout(pollTimer);
      pollTimer = setTimeout(() => loadProject({ quiet: true }), 1000);
    }
  });
  let lastModelKey = '';
  on('status', () => {
    // The capacity line follows the model (loaded, another one, none).
    if (mode === 'project' && state.project) {
      const ctx = state.status?.model?.contextSize || 0;
      const key = `${state.status?.model?.id || ''}|${state.status?.model?.state || ''}|${ctx}`;
      if (key !== lastModelKey) { lastModelKey = key; loadProject({ quiet: true }); }
    }
  });
  renderTopbar();
  renderBanner();

  return {
    el,
    composer,
    showList,
    showProject,
    leave,
    resume,
    get mode() { return mode; },
  };
}
