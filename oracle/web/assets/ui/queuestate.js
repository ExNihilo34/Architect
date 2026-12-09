// Messages waiting to be sent (docs/API.md, "Waiting messages"): while a reply is being written,
// a message sent from the message box waits in the chat's queue on the PC and goes out by itself
// when the reply finishes well. They are shown as compact rows above the message box, each with
// "Send now" (stops the reply, keeping what was written, and sends this one), Edit and Remove.
// This module holds the words and the small helpers; it is pure, so tests/web/queue.test.mjs can
// check it. The rows themselves are drawn by ui/queue.js.

export const T = {
  region: 'Messages waiting to be sent',
  afterReply: (n) => (n === 1 ? '1 message waiting · goes out when this reply finishes' : `${n} messages waiting · they go out one by one when this reply finishes`),
  held: (n) => (n === 1 ? '1 message waiting · not sent yet' : `${n} messages waiting · not sent yet`),
  sendNow: 'Send now',
  sendNowTip: 'Stop the reply and send this now',
  sendNowIdleTip: 'Send this now',
  edit: 'Edit',
  remove: 'Remove',
  save: 'Save',
  cancel: 'Cancel',
  editLabel: 'Edit the waiting message',
  image: 'Image',
  images: (n) => `${n} images`,
  queued: 'Added to the queue. It goes out when the reply finishes.',
};

/** The line above the rows. */
export function queueLabel(n, generating) {
  return generating ? T.afterReply(n) : T.held(n);
}

/** One line of a waiting message: its text (whitespace folded), else what it carries. */
export function previewOf(item) {
  const text = String(item?.content || '').replace(/\s+/g, ' ').trim();
  if (text) return text.length > 300 ? `${text.slice(0, 300)}…` : text;
  const n = Array.isArray(item?.images) ? item.images.length : 0;
  return n > 1 ? T.images(n) : T.image;
}

/** The chat's waiting messages, as the PC sent them (absent: none). */
export function queueOf(chat) {
  return Array.isArray(chat?.queue) ? chat.queue.filter((q) => q && typeof q.id === 'string') : [];
}

/** Whether this PC can keep a queue (Status.features has "queue"). */
export function canQueue(status) {
  return Array.isArray(status?.features) && status.features.includes('queue');
}

