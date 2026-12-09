// Project chat and threads (Architect 2.1): the pieces the pages draw. What they say is decided in
// threadstate.js (pure, tested); the PC does the work (docs/API.md, "Threads").
//
//   threadCard        a thread on its project's page: name, state, progress, question, actions
//   createThreadBar   the strip above a thread's (or the project chat's) conversation
//   noteEl            a message Architect sent itself (the task, "go on", a report), drawn as a note
//   newThreadDialog   "New thread": a task and an optional name

import { api } from '../api.js';
import { state, navigate } from './store.js';
import { h, icon, iconButton, clear, timeAgo, announce } from './dom.js';
import { openModal, openMenu, confirmDialog } from './overlay.js';
import { toast } from './toasts.js';
import { chatTitle, refreshChats } from './chatops.js';
import {
  T, kindOf, infoOf, stateOf, stateLabel, stateTone, checklistOf, progressOf, progressText, threadLine, optionsOf,
  actionsFor, ACTION_LABELS, countsLine,
} from './threadstate.js';

const enc = encodeURIComponent;
let dlgSeq = 0;

// ---- the PC ----------------------------------------------------------------------------------

/** The project's own chat (the PC makes it the first time it is asked for). */
export const projectChat = (projectId) => api.post(`/api/projects/${enc(projectId)}/chat`, {});
export const startThread = (projectId, title, task) => api.post(`/api/projects/${enc(projectId)}/threads`, { title, task });
export const threadAction = (chatId, action, answer = '') => api.post(`/api/chats/${enc(chatId)}/thread`, answer ? { action, answer } : { action });

const listeners = new Set();
/** Called after this page changed a thread (so pages that show it can ask the PC again). */
export function onThreadChange(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}
function changed(chat) {
  for (const fn of listeners) {
    try { fn(chat); } catch (err) { console.warn('thread listener failed', err); }
  }
}

/** Stop, run again, mark as done, or answer: tell the PC, then everyone who shows the thread. */
export async function runAction(chat, action, answer = '') {
  try {
    const fresh = await threadAction(chat.id, action, answer);
    announce(action === 'stop' ? 'Thread stopped.' : action === 'resume' ? 'The thread is in line again.' : action === 'done' ? 'Marked as done.' : 'Answer sent.');
    changed(fresh);
    return fresh;
  } catch (err) {
    toast(err.message, { kind: 'error' });
    changed(null);
    return null;
  }
}

// ---- small parts -----------------------------------------------------------------------------

/** The state of a thread as a pill: a dot (it moves while the thread works) and the words. */
export function statePill(chat) {
  const st = stateOf(chat);
  return h('span', { class: `th-pill is-${stateTone(st)}`, 'data-state': st }, h('span', { class: 'th-dot', 'aria-hidden': 'true' }), stateLabel(st));
}

/** The checklist: done steps ticked, the one in work marked. */
export function checklistEl(chat) {
  const steps = checklistOf(chat);
  const list = h('ol', { class: 'th-steps', 'aria-label': 'Checklist' });
  for (const s of steps) {
    list.appendChild(h('li', { class: `th-step is-${s.state}` },
      h('span', { class: 'th-step-mark', 'aria-hidden': 'true' }, s.state === 'done' ? icon('check', 12) : null),
      h('span', { class: 'th-step-text' }, s.text),
      h('span', { class: 'sr-only' }, s.state === 'done' ? ' (done)' : s.state === 'doing' ? ' (in progress)' : '')));
  }
  return list;
}

function progressEl(chat) {
  const { done, total } = progressOf(chat);
  if (!total) return null;
  const bar = h('span', { class: 'th-bar', role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': String(total), 'aria-valuenow': String(done), 'aria-label': progressText(chat) }, h('span'));
  bar.style.setProperty('--p', `${Math.round((done / total) * 100)}%`);
  return h('span', { class: 'th-progress' }, bar, h('span', { class: 'th-progress-text' }, progressText(chat)));
}

/** The question of a waiting thread with a button for each answer it offers. */
function questionEl(chat, { hint = true } = {}) {
  const info = infoOf(chat) || {};
  if (stateOf(chat) !== 'waiting') return null;
  const box = h('div', { class: 'th-question' }, h('p', { class: 'th-question-text' }, icon('question', 16), h('span', {}, typeof info.question === 'string' && info.question.trim() ? info.question.trim() : 'It has a question for you.')));
  const options = optionsOf(chat);
  if (options.length) {
    const row = h('div', { class: 'th-answers', role: 'group', 'aria-label': 'Answers' });
    for (const option of options) {
      const b = h('button', { type: 'button', class: 'btn btn-secondary btn-sm th-answer' }, option);
      b.addEventListener('click', async (e) => {
        e.preventDefault();
        e.stopPropagation();
        for (const x of row.querySelectorAll('button')) x.disabled = true;
        await runAction(chat, 'answer', option);
      });
      row.appendChild(b);
    }
    box.appendChild(row);
  }
  if (hint) box.appendChild(h('p', { class: 'th-question-hint' }, T.typeAnswer));
  return box;
}

function actionButton(chat, action, cls = 'btn btn-secondary btn-sm') {
  const b = h('button', { type: 'button', class: `${cls} th-action`, 'data-action': action }, action === 'stop' ? icon('stop', 12) : null, ACTION_LABELS[action]);
  b.addEventListener('click', async (e) => {
    e.preventDefault();
    e.stopPropagation();
    b.disabled = true;
    await runAction(chat, action);
    b.disabled = false;
  });
  return b;
}

async function removeThread(chat) {
  const ok = await confirmDialog({ title: `Delete the thread "${chatTitle(chat)}"?`, message: 'Its conversation is deleted. What it made stays in the library until you remove it there.', confirm: 'Delete', danger: true });
  if (!ok) return;
  // (Asked once, here: no second question from the chat list, and nothing left running.)
  if (['queued', 'working', 'waiting'].includes(stateOf(chat))) await threadAction(chat.id, 'stop').catch(() => {});
  try {
    await api.del(`/api/chats/${enc(chat.id)}`);
  } catch (err) {
    if (err.status !== 404) {
      toast(`The thread couldn't be deleted. ${err.message}`, { kind: 'error' });
      changed(null);
      return;
    }
  }
  announce('Thread deleted.');
  if (state.chat && state.chat.id === chat.id) navigate(`#/project/${enc(chat.projectId || '')}`, { replace: true });
  await refreshChats().catch(() => {});
  changed(null);
}

// ---- a thread on the project's page ------------------------------------------------------------

export function threadCard(chat) {
  const st = stateOf(chat);
  const name = chatTitle(chat);
  const more = iconButton('more', `Options for ${name}`, { size: 16, cls: 'sm th-more', tip: 'More options', attrs: { 'aria-haspopup': 'menu' } });
  more.addEventListener('click', (e) => {
    e.preventDefault();
    e.stopPropagation();
    openMenu(more, [
      ...actionsFor(st).map((a) => ({ label: ACTION_LABELS[a], icon: a === 'stop' ? 'stop' : a === 'done' ? 'check' : 'retry', onSelect: () => runAction(chat, a) })),
      { sep: true },
      { label: 'Delete', icon: 'trash', danger: true, onSelect: () => removeThread(chat) },
    ], { placement: 'bottom-end', title: name });
  });
  const link = h('a', { class: 'th-card-link', href: `#/chat/${enc(chat.id)}` }, h('span', { class: 'th-card-name' }, name));
  const head = h('div', { class: 'th-card-head' }, link, statePill(chat), more);
  const line = h('p', { class: `th-card-line${st === 'failed' ? ' is-bad' : ''}` }, st === 'waiting' ? '' : threadLine(chat));
  const card = h('article', { class: `th-card is-${stateTone(st)}`, 'data-id': chat.id, 'data-state': st, role: 'listitem' }, head);
  if (st !== 'waiting') card.appendChild(line);
  const q = questionEl(chat, { hint: false });
  if (q) card.appendChild(q);
  const foot = h('div', { class: 'th-card-foot' });
  const prog = st === 'working' || st === 'stopped' || st === 'waiting' ? progressEl(chat) : null;
  if (prog) foot.appendChild(prog);
  foot.appendChild(h('span', { class: 'th-card-when' }, timeAgo(chat.updatedAt)));
  if (st === 'review' || st === 'failed') {
    foot.appendChild(h('span', { class: 'th-card-actions' }, ...actionsFor(st).map((a) => actionButton(chat, a, a === 'done' ? 'btn btn-secondary btn-sm' : 'btn btn-ghost btn-sm'))));
  }
  card.appendChild(foot);
  return card;
}

// ---- the strip above a thread's conversation ---------------------------------------------------

/**
 * The bar between the top bar and the conversation of a thread or a project chat. render(chat)
 * draws it for the open chat (hidden for an ordinary chat).
 */
export function createThreadBar() {
  const inner = h('div', { class: 'th-bar-inner' });
  const el = h('section', { class: 'thread-bar', hidden: true, 'aria-label': 'Thread' }, inner);
  let open = null; // is the checklist shown? null = follow the state (shown while it works)
  let shownFor = '';
  let key = '';

  function render(chat) {
    const kind = kindOf(chat);
    if (!kind) {
      el.hidden = true;
      key = '';
      return;
    }
    if (chat.id !== shownFor) { shownFor = chat.id; open = null; }
    const sig = kind === 'thread'
      ? JSON.stringify([chat.id, chat.thread, open])
      : JSON.stringify([chat.id, countsLine(state.chats.filter((c) => c.projectId === chat.projectId))]);
    el.hidden = false;
    if (sig === key) return;
    key = sig;
    clear(inner);
    el.dataset.kind = kind;
    if (kind === 'project-chat') {
      const line = countsLine(state.chats.filter((c) => c.projectId === chat.projectId));
      inner.append(h('div', { class: 'th-bar-row' },
        icon('chat', 16, 'th-bar-icon'),
        h('span', { class: 'th-bar-text' }, line ? `Threads: ${line}` : 'This chat hands work to threads and gets their reports.'),
        h('a', { class: 'btn btn-ghost btn-sm', href: `#/project/${enc(chat.projectId || '')}` }, 'See threads')));
      return;
    }
    const st = stateOf(chat);
    const steps = checklistOf(chat);
    const showSteps = steps.length > 0 && (open ?? (st === 'working' || st === 'waiting'));
    const row = h('div', { class: 'th-bar-row' }, statePill(chat));
    const text = st === 'working' || st === 'queued' || st === 'failed' || st === 'stopped' ? threadLine(chat) : '';
    row.appendChild(h('span', { class: `th-bar-text${st === 'failed' ? ' is-bad' : ''}` }, text));
    if (steps.length) {
      const toggle = h('button', { type: 'button', class: 'btn btn-ghost btn-sm th-bar-toggle', 'aria-expanded': String(showSteps) }, progressText(chat), icon(showSteps ? 'chevronUp' : 'chevronDown', 14));
      toggle.addEventListener('click', () => { open = !showSteps; render(chat); });
      row.appendChild(toggle);
    }
    for (const a of actionsFor(st)) {
      if (st === 'done') continue; // (a finished thread is run again from its card's menu)
      row.appendChild(actionButton(chat, a, a === 'done' ? 'btn btn-secondary btn-sm' : 'btn btn-ghost btn-sm'));
    }
    inner.appendChild(row);
    if (showSteps) inner.appendChild(checklistEl(chat));
    const q = questionEl(chat);
    if (q) inner.appendChild(q);
  }

  return { el, render };
}

// ---- Architect's own messages ---------------------------------------------------------------------

/** A message Architect sent itself (threadstate.architectNote), drawn as a note in the conversation. */
export function noteEl(note) {
  if (note.kind === 'go-on') return h('div', { class: 'msg-note is-quiet' }, h('span', { class: 'msg-note-line' }, note.label));
  const iconName = note.kind === 'report' ? (note.failed ? 'alert' : 'check') : note.kind === 'task' ? 'checklist' : 'chat';
  return h('div', { class: `msg-note is-${note.kind}${note.failed ? ' is-bad' : ''}` },
    h('div', { class: 'msg-note-head' }, icon(iconName, 14), h('span', {}, note.label)),
    note.text ? h('div', { class: 'msg-note-text' }, note.text) : null);
}

// ---- "New thread" ------------------------------------------------------------------------------

/** Ask for a task (and a name), start the thread. Resolves to the new thread's chat, or null. */
export function newThreadDialog(project) {
  return new Promise((resolve) => {
    const id = `tdlg-${++dlgSeq}`;
    const task = h('textarea', { class: 'textarea th-task-input', id: `${id}-task`, maxlength: '8000', placeholder: T.taskPlaceholder, spellcheck: 'true', required: true });
    const title = h('input', { class: 'input', id: `${id}-title`, maxlength: '80', autocomplete: 'off', placeholder: 'For example: Compare the offers' });
    const startBtn = h('button', { type: 'submit', class: 'btn btn-primary', disabled: true }, 'Start thread');
    const cancelBtn = h('button', { type: 'button', class: 'btn btn-secondary' }, 'Cancel');
    const error = h('p', { class: 'dialog-error', role: 'alert', hidden: true });
    const form = h('form', { class: 'dialog project-dialog thread-dialog', 'aria-labelledby': id, novalidate: true },
      h('h2', { id }, T.newThread),
      h('p', { class: 'thread-dialog-help' }, T.newThreadHelp),
      h('label', { class: 'field' }, h('span', { class: 'field-label' }, T.taskLabel), task),
      h('label', { class: 'field' }, h('span', { class: 'field-label' }, T.titleLabel), title),
      error,
      h('div', { class: 'dialog-actions' }, cancelBtn, startBtn));
    let result = null;
    let busy = false;
    const modal = openModal(form, {
      initialFocus: task,
      onClose: () => resolve(result),
      canClose: async () => busy || !task.value.trim() || confirmDialog({ title: 'Discard this thread?', message: 'The task you typed will be lost.', confirm: 'Discard', danger: true }),
    });
    task.addEventListener('input', () => { startBtn.disabled = !task.value.trim(); error.hidden = true; });
    task.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && (e.metaKey || e.ctrlKey) && task.value.trim()) { e.preventDefault(); form.requestSubmit(); }
    });
    cancelBtn.addEventListener('click', () => modal.requestClose());
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (busy || !task.value.trim()) return;
      busy = true;
      startBtn.disabled = true;
      try {
        result = await startThread(project.id, title.value.trim(), task.value.trim());
        modal.close();
        announce('Thread started.');
        changed(result);
      } catch (err) {
        error.textContent = err.message;
        error.hidden = false;
        busy = false;
        startBtn.disabled = false;
      }
    });
  });
}
