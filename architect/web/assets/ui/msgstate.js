// Message actions (Architect 2.2), the parts without a page, so tests/web can import them: which
// actions a message offers, their words, the reasons a reply can get a thumbs down for, and the
// bodies of the calls (docs/API.md, "Message actions"). ui/chat.js draws them.
//
// Like the Claude app: copy any message; edit one of yours and send it again; retry any reply;
// earlier versions stay, with ‹ 1 / 2 › to go between them; a thumbs up or down on a reply, which
// Architect learns from; delete a message. In a project chat or a thread, where Architect works by
// itself, messages can't be edited or deleted and versions can't be switched.
import { kindOf, architectNote } from './threadstate.js';

/** architect/schema.py FEEDBACK_REASONS: what can be wrong with a reply. */
export const REASONS = Object.freeze([
  'Not true', "Didn't do what I asked", 'Too long', 'Too short', 'Should have searched the web', 'Hard to follow', 'Other',
]);
export const MAX_NOTE = 500;

export const T = Object.freeze({
  copy: 'Copy',
  copied: 'Copied',
  copyFailed: "Couldn't copy. Select the text and copy it instead.",
  edit: 'Edit',
  editLabel: 'Edit your message',
  editHint: 'Sending it again keeps the earlier version. Use the arrows to go back to it.',
  cancel: 'Cancel',
  send: 'Send',
  emptyEdit: 'Write something first.',
  delete: 'Delete',
  deleteTitle: 'Delete this message?',
  deleteUser: 'Your message and Architect’s reply to it are deleted from this chat.',
  deleteUserAlone: 'Your message is deleted from this chat.',
  deleteReply: 'This reply is deleted from this chat.',
  deleteVersion: 'Only the version you see is deleted. The other versions stay, and the one before it is shown.',
  deleted: 'Deleted.',
  retry: 'Retry',
  retryOlder: 'Write this reply again. What came after it is kept as an earlier version.',
  good: 'Good reply',
  bad: 'Bad reply',
  undoReaction: 'Take back your rating',
  upTitle: 'What did you like?',
  upPlaceholder: 'Anything Architect should keep doing? (optional)',
  downTitle: 'What went wrong?',
  downPlaceholder: 'Tell Architect more (optional)',
  learns: 'Architect learns from this. It stays on your PC.',
  save: 'Save',
  skip: 'Skip',
  sendFeedback: 'Send',
  thanks: 'Thanks. Architect will keep that in mind.',
  previous: 'Previous version',
  next: 'Next version',
  readAloud: 'Read aloud',
  stopReading: 'Stop reading',
  busy: 'Wait until Architect has finished this reply.',
});

/**
 * Can the person's messages in this chat be edited and deleted, and versions be switched? Not in
 * a project chat or a thread (Architect works in those by itself), and not before the chat exists.
 */
export function editable(chat) {
  return !!chat && !!chat.id && !chat._draft && !kindOf(chat);
}

/** Is this one of the person's own messages (not a note Architect sent itself in a thread)? */
export function ownMessage(m) {
  return m?.role === 'user' && !architectNote(m);
}

/** The versions of a message: {count, index} (index from 0), or null when it has none. */
export function versionsOf(m) {
  const n = Number(m?.versionCount);
  if (!Number.isInteger(n) || n < 2) return null;
  const i = Number(m.version);
  return { count: n, index: Number.isInteger(i) && i >= 0 && i < n ? i : n - 1 };
}

/** "2 / 3" and "Version 2 of 3". */
export function versionText(v) {
  return v ? `${v.index + 1} / ${v.count}` : '';
}
export function versionLabel(v) {
  return v ? `Version ${v.index + 1} of ${v.count}` : '';
}

/** The reaction of a reply: {value: "up"|"down", reasons, note}, or null. */
export function reactionOf(m) {
  const r = m?.reaction;
  if (!r || (r.value !== 'up' && r.value !== 'down')) return null;
  const reasons = Array.isArray(r.reasons) ? r.reasons.filter((x) => REASONS.includes(x)) : [];
  return { value: r.value, reasons: r.value === 'down' ? reasons : [], note: typeof r.note === 'string' ? r.note : '' };
}

/** The body of PUT /api/chats/{id}/messages/{message}/reaction ("" takes the reaction back). */
export function reactionBody(value, reasons = [], note = '') {
  if (value !== 'up' && value !== 'down') return { value: null };
  const body = { value };
  const picked = value === 'down' ? REASONS.filter((r) => reasons.includes(r)) : [];
  if (picked.length) body.reasons = picked;
  const text = String(note || '').trim().slice(0, MAX_NOTE);
  if (text) body.note = text;
  return body;
}

/** What deleting ``m`` takes away, in words, for the confirmation. */
export function deleteText(chat, m) {
  if (versionsOf(m)) return T.deleteVersion;
  if (m?.role !== 'user') return T.deleteReply;
  const msgs = chat?.messages || [];
  const i = msgs.findIndex((x) => x.id === m.id);
  return i >= 0 && msgs[i + 1]?.role === 'assistant' ? T.deleteUser : T.deleteUserAlone;
}

/**
 * The messages that stay on the page while the PC deletes ``m`` (it answers with the whole chat;
 * this is only what is shown until then). A message of the person's goes with the replies after
 * it; a message with versions is left alone (the PC decides what is shown next).
 */
export function withoutMessage(messages, m) {
  const msgs = Array.isArray(messages) ? messages : [];
  const i = msgs.findIndex((x) => x.id === m?.id);
  if (i < 0 || versionsOf(msgs[i])) return msgs.slice();
  let end = i + 1;
  if (msgs[i].role === 'user') while (end < msgs.length && msgs[end].role === 'assistant') end += 1;
  return [...msgs.slice(0, i), ...msgs.slice(end)];
}

/**
 * Which actions a message shows. ``live``: a reply is being written in the chat (or a message is
 * on its way): nothing that changes the chat can be used then.
 */
export function actionsFor(chat, m, { live = false, newest = false } = {}) {
  const edit = editable(chat);
  if (m?.role === 'user') {
    const own = ownMessage(m);
    return {
      copy: own && !!m.content,
      edit: own && edit && !live,
      delete: own && edit && !live,
      versions: edit && !!versionsOf(m),
    };
  }
  const pending = !!m?.pending;
  const written = !pending && !!(m?.content || m?.error);
  return {
    copy: written && !!m.content,
    react: written && !!m.content && !!m.id && !String(m.id).startsWith('local-'),
    retry: written && !live && (newest || edit),
    delete: written && edit && !live,
    versions: edit && !!versionsOf(m),
  };
}
