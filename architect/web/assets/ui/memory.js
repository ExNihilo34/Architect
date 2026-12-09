// Architect's memory (2.1): the window where the person reads and edits what Architect remembers. One
// for the whole app (Settings) and one for each project (its page). What it says is decided in
// memorystate.js; the notes are the PC's.

import { api } from '../api.js';
import { state, on } from './store.js';
import { h, icon, iconButton, clear, timeAgo, announce, isPhone } from './dom.js';
import { openModal, confirmDialog } from './overlay.js';
import { toast } from './toasts.js';
import { T, memoryPath, notesOf, factsText, recentOf, editorText, noteText, isDirty } from './memorystate.js';

let dlgSeq = 0;

export const loadMemory = (scope) => api.get(memoryPath(scope));

/**
 * Open the memory of a scope ("app", or a project's id). title: the project's name for a project.
 * onChange is called after the person changed something.
 */
export function openMemory({ scope = 'app', title = '', onChange = null } = {}) {
  const base = memoryPath(scope);
  const isApp = scope === 'app';
  const id = `mdlg-${++dlgSeq}`;
  let memory = null; // the PC's answer
  let failed = '';
  let cur = null; // the open note ({id, name, text}), or {id: ''} for a new one
  let loadSeq = 0;
  let saving = false;
  let closed = false;

  const closeBtn = iconButton('x', 'Close', { cls: 'sm dialog-close' });
  const notice = h('p', { class: 'mem-notice', role: 'status', hidden: true });
  const list = h('div', { class: 'mem-list', role: 'list', 'aria-label': 'Notes' });
  const addBtn = h('button', { type: 'button', class: 'btn btn-secondary btn-sm mem-add' }, icon('plus', 14), T.addNote);
  const recentBox = h('div', { class: 'mem-recent' });
  const listPane = h('div', { class: 'mem-pane mem-pane-list scroll' }, list, addBtn, recentBox);

  const backBtn = h('button', { type: 'button', class: 'btn btn-ghost btn-sm mem-back' }, icon('chevronLeft', 14), 'Notes');
  const nameInput = h('input', { class: 'input mem-name', maxlength: '60', autocomplete: 'off', 'aria-label': 'Name of the note', placeholder: 'Name, for example “About you”' });
  const area = h('textarea', { class: 'textarea mem-text', maxlength: '6000', spellcheck: 'true', 'aria-label': 'Facts in this note', 'aria-describedby': `${id}-facts`, placeholder: 'One fact per line' });
  const saveBtn = h('button', { type: 'button', class: 'btn btn-primary btn-sm' }, 'Save');
  const deleteBtn = h('button', { type: 'button', class: 'btn btn-ghost btn-sm mem-delete' }, icon('trash', 14), 'Delete note');
  const editMeta = h('span', { class: 'mem-edit-meta', id: `${id}-facts` }, T.factsHelp);
  const editor = h('div', { class: 'mem-editor' }, backBtn, nameInput, area,
    h('div', { class: 'mem-edit-bar' }, editMeta, deleteBtn, saveBtn));
  const blank = h('div', { class: 'mem-blank' });
  const editPane = h('div', { class: 'mem-pane mem-pane-edit' }, blank, editor);

  const exportBtn = h('a', { class: 'btn btn-ghost btn-sm', href: `${base}/export`, download: isApp ? 'Architect memory.md' : 'Project memory.md' }, icon('download', 14), 'Save a copy');
  const clearBtn = h('button', { type: 'button', class: 'btn btn-ghost btn-sm mem-clear' }, 'Clear all');
  const folderLine = h('span', { class: 'mem-folder' });
  const el = h('div', { class: 'dialog memory-dialog', 'aria-labelledby': id },
    h('div', { class: 'dialog-head' }, h('h2', { id }, isApp ? T.appTitle : title ? `${T.projectTitle}: ${title}` : T.projectTitle), closeBtn),
    h('p', { class: 'mem-help' }, isApp ? T.appHelp : T.projectHelp),
    notice,
    h('div', { class: 'mem-body' }, listPane, editPane),
    h('div', { class: 'mem-foot' }, folderLine, exportBtn, clearBtn));

  const dirty = () => !!cur && isDirty(cur.id ? cur : null, nameInput.value, area.value);
  // (While a note is being saved the window stays: its text is not lost, and not asked about.)
  const leaveOk = async () => (saving ? false : !dirty() || confirmDialog({ title: 'Discard your changes?', message: 'What you typed in this note will be lost.', confirm: 'Discard', danger: true }));

  function renderList() {
    clear(list);
    clear(recentBox);
    el.classList.toggle('is-editing', !!cur);
    if (failed) {
      const retry = h('button', { type: 'button', class: 'link-btn' }, 'Try again');
      retry.addEventListener('click', () => load());
      list.appendChild(h('p', { class: 'mem-empty' }, failed, ' ', retry));
      addBtn.hidden = true;
      return;
    }
    if (!memory) {
      for (const w of [62, 48, 70]) list.appendChild(h('div', { class: 'mem-row is-skeleton', 'aria-hidden': 'true' }, h('span', { class: 'skeleton-line', style: { width: `${w}%` } })));
      addBtn.hidden = true;
      return;
    }
    addBtn.hidden = false;
    notice.hidden = memory.enabled !== false && memory.auto !== false;
    notice.textContent = memory.enabled === false ? T.off : memory.auto === false && isApp ? T.autoOff : '';
    if (!notice.textContent) notice.hidden = true;
    const notes = notesOf(memory);
    if (!notes.length) list.appendChild(h('p', { class: 'mem-empty' }, isApp ? T.empty : T.projectEmpty));
    for (const n of notes) {
      const row = h('button', { type: 'button', class: `mem-row${cur && cur.id === n.id ? ' is-open' : ''}`, role: 'listitem', 'data-id': n.id, 'aria-current': cur && cur.id === n.id ? 'true' : undefined },
        icon('bookmark', 16, 'mem-row-icon'),
        h('span', { class: 'mem-row-text' }, h('span', { class: 'mem-row-name' }, n.name),
          h('span', { class: 'mem-row-meta' }, [factsText(n.facts), n.updatedAt ? timeAgo(n.updatedAt) : ''].filter(Boolean).join(' · '))),
        icon('chevronRight', 14, 'mem-row-chev'));
      row.addEventListener('click', () => openNote(n.id));
      list.appendChild(row);
    }
    exportBtn.hidden = !notes.length;
    clearBtn.hidden = !notes.length;
    folderLine.textContent = typeof memory.folder === 'string' && memory.folder ? `Kept on this PC in ${memory.folder}` : '';
    const recent = recentOf(memory);
    if (recent.length) {
      recentBox.appendChild(h('h3', { class: 'mem-recent-title' }, T.recent));
      const ul = h('ul', { class: 'mem-recent-list' });
      for (const r of recent) {
        ul.appendChild(h('li', {},
          h('span', { class: 'mem-recent-what' }, h('strong', {}, r.verb), r.subject ? ` · ${r.subject}` : ''),
          r.fact ? h('span', { class: 'mem-recent-fact' }, r.fact) : null,
          h('span', { class: 'mem-recent-from' }, [r.from ? `From “${r.from}”` : '', r.at ? timeAgo(r.at) : ''].filter(Boolean).join(' · '))));
      }
      recentBox.appendChild(ul);
    }
  }

  function renderEditor() {
    el.classList.toggle('is-editing', !!cur);
    editor.hidden = !cur;
    blank.hidden = !!cur;
    if (!cur) {
      blank.replaceChildren(icon('bookmark', 20), h('p', {}, memory && notesOf(memory).length ? 'Choose a note to read or change it.' : isApp ? T.empty : T.projectEmpty));
      return;
    }
    deleteBtn.hidden = !cur.id;
    saveBtn.textContent = cur.id ? 'Save' : 'Add note';
    syncSave();
  }

  function syncSave() {
    saveBtn.disabled = saving || !nameInput.value.trim() || !dirty();
  }
  nameInput.addEventListener('input', syncSave);
  area.addEventListener('input', syncSave);

  async function openNote(noteId) {
    if (cur && cur.id === noteId) return;
    if (!(await leaveOk())) return;
    const seq = ++loadSeq;
    cur = { id: noteId, name: notesOf(memory).find((n) => n.id === noteId)?.name || '', text: '' };
    nameInput.value = cur.name;
    area.value = '';
    area.disabled = true;
    renderList();
    renderEditor();
    try {
      const note = await api.get(`${base}/notes/${encodeURIComponent(noteId)}`);
      if (seq !== loadSeq || closed) return;
      cur = { id: noteId, name: typeof note.name === 'string' ? note.name : cur.name, text: typeof note.text === 'string' ? note.text : '' };
      nameInput.value = cur.name;
      area.value = editorText(cur.text);
    } catch (err) {
      if (seq !== loadSeq || closed) return;
      toast(err.message, { kind: 'error' });
      cur = null;
      load();
    } finally {
      if (seq === loadSeq) {
        area.disabled = false;
        renderList();
        renderEditor();
        if (cur && !isPhone()) area.focus({ preventScroll: true });
      }
    }
  }

  async function newNote() {
    if (!(await leaveOk())) return;
    loadSeq++;
    cur = { id: '', name: '', text: '' };
    nameInput.value = '';
    area.value = '';
    area.disabled = false;
    renderList();
    renderEditor();
    nameInput.focus({ preventScroll: true });
  }
  addBtn.addEventListener('click', newNote);
  backBtn.addEventListener('click', async () => {
    if (!(await leaveOk())) return;
    loadSeq++;
    cur = null;
    renderList();
    renderEditor();
  });

  async function save() {
    if (!cur || saving || !nameInput.value.trim()) return;
    saving = true;
    syncSave();
    const body = { name: nameInput.value.trim(), text: noteText(area.value) };
    try {
      const saved = cur.id
        ? await api.patch(`${base}/notes/${encodeURIComponent(cur.id)}`, body)
        : await api.post(`${base}/notes`, body);
      cur = { id: saved.id, name: typeof saved.name === 'string' ? saved.name : body.name, text: typeof saved.text === 'string' ? saved.text : body.text };
      nameInput.value = cur.name;
      area.value = editorText(cur.text);
      announce('Note saved.');
      onChange?.();
      await load();
    } catch (err) {
      toast(err.message, { kind: 'error' });
    } finally {
      saving = false;
      syncSave();
    }
  }
  saveBtn.addEventListener('click', save);
  area.addEventListener('keydown', (e) => {
    if (e.key === 's' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); save(); }
  });

  deleteBtn.addEventListener('click', async () => {
    if (!cur || !cur.id) return;
    const note = cur;
    const ok = await confirmDialog({ title: `Delete the note "${note.name}"?`, message: 'Architect forgets what is in it.', confirm: 'Delete', danger: true });
    if (!ok || cur !== note) return;
    try {
      await api.del(`${base}/notes/${encodeURIComponent(note.id)}`);
    } catch (err) {
      if (err.status !== 404) { toast(err.message, { kind: 'error' }); return; }
    }
    cur = null;
    announce('Note deleted.');
    onChange?.();
    load();
  });

  clearBtn.addEventListener('click', async () => {
    const ok = await confirmDialog({ title: T.clearTitle, message: T.clearMessage, confirm: 'Clear all', danger: true });
    if (!ok) return;
    try {
      await api.del(base);
      cur = null;
      announce('Memory cleared.');
      onChange?.();
      load();
    } catch (err) {
      toast(err.message, { kind: 'error' });
    }
  });

  async function load() {
    try {
      const got = await loadMemory(scope);
      if (closed) return;
      memory = got && typeof got === 'object' ? got : { notes: [] };
      failed = '';
      // The open note was deleted somewhere else: close it (what was typed is kept on screen until then).
      if (cur && cur.id && !notesOf(memory).some((n) => n.id === cur.id) && !dirty()) cur = null;
    } catch (err) {
      if (closed) return;
      if (!memory) failed = err.status === 404 ? 'This project no longer exists.' : err.message;
    }
    renderList();
    renderEditor();
  }

  // Architect learned something while the window is open: the list follows (not the note being edited).
  let version = state.status?.memory?.version;
  const off = on('status', () => {
    const v = state.status?.memory?.version;
    if (v === version) return;
    version = v;
    load();
  });

  const modal = openModal(el, {
    initialFocus: closeBtn,
    canClose: leaveOk,
    onClose: () => { closed = true; off(); },
  });
  closeBtn.addEventListener('click', () => modal.requestClose());
  renderList();
  renderEditor();
  load();
  return modal;
}
