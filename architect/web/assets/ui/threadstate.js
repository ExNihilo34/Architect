// Project chat and threads (Architect 2.1): what the page says about them. Pure: no DOM, no network,
// so the tests can read it (tests/web/threads.test.mjs).
//
// A project has one chat of its own (Chat.kind "project-chat") and threads (kind "thread", with
// Chat.thread: state, task, checklist, result, question, options). Architect sends messages of its
// own into both (Message.via "architect:task", "architect:go-on", "architect:report", "architect:note"):
// the page shows those as notes, never as something the person wrote.

export const T = Object.freeze({
  projectChat: 'Project chat',
  projectChatHelp: 'Tell the project what you need. It answers, or hands the work to threads that work by themselves and report back.',
  placeholder: 'What should this project work on?',
  plainPlaceholder: 'Start a chat in this project',
  threads: 'Threads',
  noThreads: 'No threads yet. Ask for something in the project chat, or start a thread yourself.',
  newThread: 'New thread',
  newThreadHelp: 'A thread works on one task by itself, step by step, and reports to the project chat when it is done. Threads take turns: one works at a time.',
  taskLabel: 'What should it do?',
  taskPlaceholder: 'Say everything it needs to know: what to make, for whom, and what matters.',
  titleLabel: 'Name (optional)',
  needsModel: "The model that is loaded can't use tools, so the project chat can't start threads by itself. You can start them here, and each one is a single reply. For the full thing, load a model marked “Tools”.",
  noModel: 'No model is loaded. Threads start when a model is ready.',
  typeAnswer: 'Or type your own answer in the box below.',
  goOn: 'Architect asked it to go on',
  task: 'Task',
  note: 'From the project chat',
  report: 'Report',
  library: 'Library',
  noLibrary: 'What threads and chats of this project make appears here.',
  memory: 'Project memory',
  memoryHelp: 'What every chat and thread of this project knows, whichever model is loaded.',
});

const STATES = ['queued', 'working', 'waiting', 'review', 'done', 'failed', 'stopped'];
const LABELS = {
  queued: 'Waiting for its turn',
  working: 'Working',
  waiting: 'Needs your answer',
  review: 'Ready to look at',
  done: 'Done',
  failed: "Couldn't finish",
  stopped: 'Stopped',
};
// How a state is coloured: 'live' (accent, moving), 'you' (it waits for the person), 'ok', 'bad', 'idle'.
const TONES = { queued: 'idle', working: 'live', waiting: 'you', review: 'ok', done: 'idle', failed: 'bad', stopped: 'idle' };

const str = (v) => (typeof v === 'string' ? v : '');
const obj = (v) => (v && typeof v === 'object' && !Array.isArray(v) ? v : null);

/** Does this Architect have a project chat and threads (2.1)? */
export function threadsSupported(status) {
  return Array.isArray(status?.features) && status.features.includes('threads') && status.features.includes('projects');
}

/** A chat the project keeps itself: its own chat or one of its threads ('' for an ordinary chat). */
export function kindOf(chat) {
  const kind = str(chat?.kind);
  return kind === 'thread' || kind === 'project-chat' ? kind : '';
}

/** The chats people started themselves (the sidebar and a project's "Chats" show only these). */
export function plainChats(chats) {
  return (Array.isArray(chats) ? chats : []).filter((c) => !kindOf(c));
}

/** Chat.thread of a thread, or null. */
export function infoOf(chat) {
  return kindOf(chat) === 'thread' ? obj(chat.thread) : null;
}

/** A thread's state; one this page doesn't know reads as "done" (nothing to press). */
export function stateOf(chat) {
  const state = str(infoOf(chat)?.state);
  return STATES.includes(state) ? state : 'done';
}

export const stateLabel = (state) => LABELS[state] || LABELS.done;
export const stateTone = (state) => TONES[state] || 'idle';

/** The checklist as the page shows it: [{text, state}], state "todo" | "doing" | "done". */
export function checklistOf(chat) {
  const list = infoOf(chat)?.checklist;
  return (Array.isArray(list) ? list : []).filter((s) => obj(s) && str(s.text).trim())
    .map((s) => ({ text: str(s.text).trim(), state: s.state === 'done' || s.state === 'doing' ? s.state : 'todo' }));
}

/** {done, total, current}: current is the step in work ('' when none is). */
export function progressOf(chat) {
  const steps = checklistOf(chat);
  const doing = steps.find((s) => s.state === 'doing');
  return { done: steps.filter((s) => s.state === 'done').length, total: steps.length, current: doing ? doing.text : '' };
}

/** "2 of 5 steps", or '' without a checklist. */
export function progressText(chat) {
  const { done, total } = progressOf(chat);
  return total ? `${done} of ${total} ${total === 1 ? 'step' : 'steps'}` : '';
}

/** The one line under a thread's name on the project's page. */
export function threadLine(chat) {
  const info = infoOf(chat) || {};
  const state = stateOf(chat);
  if (state === 'waiting') return str(info.question).trim() || 'It has a question for you.';
  if (state === 'working') return progressOf(chat).current || 'Getting started…';
  if (state === 'queued') return 'Starts when the thread before it is done.';
  if (state === 'failed') return str(info.note).trim() || 'The reply could not be written.';
  if (state === 'stopped') return progressText(chat) ? `Stopped after ${progressText(chat)}.` : 'Stopped before it began.';
  return str(info.result).trim() || str(info.note).trim() || 'It gave no summary.';
}

/** The answers a waiting thread offers (at most four, as the PC allows). */
export function optionsOf(chat) {
  const list = infoOf(chat)?.options;
  return stateOf(chat) === 'waiting' && Array.isArray(list) ? list.filter((o) => str(o).trim()).map((o) => o.trim()).slice(0, 4) : [];
}

/** What the person can do with a thread in this state, in the order of the buttons. */
export function actionsFor(state) {
  if (state === 'queued' || state === 'working' || state === 'waiting') return ['stop'];
  if (state === 'review') return ['done', 'resume'];
  if (state === 'failed' || state === 'stopped') return ['resume', 'done'];
  return ['resume'];
}

export const ACTION_LABELS = Object.freeze({ stop: 'Stop', resume: 'Run again', done: 'Mark as done' });

/**
 * A project's threads in the groups of its page: the ones that need the person, the ones at work
 * or in line, and the rest. Empty groups are left out; the PC's order is kept within a group.
 */
export function groupThreads(threads) {
  const list = (Array.isArray(threads) ? threads : []).filter((c) => kindOf(c) === 'thread');
  const groups = [
    { key: 'you', title: 'Needs you', states: ['waiting', 'review', 'failed'] },
    { key: 'work', title: 'At work', states: ['working', 'queued'] },
    { key: 'rest', title: 'Finished', states: ['done', 'stopped'] },
  ];
  return groups.map((g) => ({ key: g.key, title: g.title, threads: list.filter((c) => g.states.includes(stateOf(c))) }))
    .filter((g) => g.threads.length);
}

/** "1 working · 2 need you", for the project chat's bar and a project's card ('' when all is quiet). */
export function countsLine(threads) {
  const states = (Array.isArray(threads) ? threads : []).filter((c) => kindOf(c) === 'thread').map(stateOf);
  const n = (...which) => states.filter((s) => which.includes(s)).length;
  const parts = [];
  if (n('working')) parts.push('1 working');
  if (n('queued')) parts.push(`${n('queued')} in line`);
  const you = n('waiting', 'review', 'failed');
  if (you) parts.push(you === 1 ? '1 needs you' : `${you} need you`);
  return parts.join(' · ');
}

/** The same for a project in the list (ProjectSummary.threads and .review are numbers there). */
export function summaryBadge(p) {
  const open = Number.isInteger(p?.threads) ? p.threads : 0;
  const review = Number.isInteger(p?.review) ? p.review : 0;
  const parts = [];
  if (open > 0) parts.push(open === 1 ? '1 thread at work' : `${open} threads at work`);
  if (review > 0) parts.push(`${review} to look at`);
  return parts.join(' · ');
}

/** "Report from the thread “Title”: it has finished.\n<summary>\nIt made: …" taken apart. */
export function reportParts(content) {
  const lines = str(content).split('\n');
  const head = lines[0] || '';
  const m = /“(.*)”/.exec(head);
  return {
    title: m ? m[1] : '',
    failed: /could not finish/.test(head),
    body: lines.slice(1).join('\n').trim(),
  };
}

/**
 * A message Architect sent itself, as the page shows it: {kind, label, text, title?, failed?}, or
 * null for a message of the person. kind: "task" | "go-on" | "report" | "note".
 */
export function architectNote(m) {
  const via = str(m?.via);
  if (m?.role !== 'user' || !via.startsWith('architect')) return null;
  const text = str(m.content).trim();
  if (via === 'architect:task') return { kind: 'task', label: T.task, text };
  if (via === 'architect:report') {
    const r = reportParts(text);
    return { kind: 'report', label: r.title ? `${T.report}: ${r.title}` : T.report, text: r.body, title: r.title, failed: r.failed };
  }
  if (via === 'architect:note') return { kind: 'note', label: T.note, text };
  return { kind: 'go-on', label: T.goOn, text: '' };
}

/** May the last reply of this chat be written again by the person? Not while Architect runs it. */
export function canRegenerate(chat) {
  return kindOf(chat) !== 'thread' || !['queued', 'working'].includes(stateOf(chat));
}

/** A name for a thread made from its task when the person gave none (as the PC does). */
export function titleFromTask(task) {
  return str(task).split(/\s+/).filter(Boolean).join(' ').slice(0, 60);
}
