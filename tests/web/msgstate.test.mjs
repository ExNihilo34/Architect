// Unit tests for architect/web/assets/ui/msgstate.js (message actions without a page).
//   node --test tests/web/
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  REASONS, MAX_NOTE, T, editable, ownMessage, versionsOf, versionText, versionLabel, reactionOf, reactionBody, deleteText,
  withoutMessage, actionsFor,
} from '../../architect/web/assets/ui/msgstate.js';

const chat = (extra = {}) => ({ id: 'c1', messages: [], ...extra });
const user = (id, extra = {}) => ({ id, role: 'user', content: `said ${id}`, ...extra });
const reply = (id, extra = {}) => ({ id, role: 'assistant', content: `answer ${id}`, ...extra });

test('the reasons are the PC’s (architect/schema.py FEEDBACK_REASONS)', () => {
  assert.deepEqual(REASONS, ['Not true', "Didn't do what I asked", 'Too long', 'Too short', 'Should have searched the web', 'Hard to follow', 'Other']);
  assert.equal(MAX_NOTE, 500);
});

test('messages can be changed in the person’s own chats only', () => {
  assert.equal(editable(chat()), true);
  assert.equal(editable(chat({ kind: 'thread' })), false);
  assert.equal(editable(chat({ kind: 'project-chat' })), false);
  assert.equal(editable({ messages: [] }), false); // not saved yet
  assert.equal(editable(chat({ _draft: true })), false);
  assert.equal(editable(null), false);
});

test('a note Architect sent itself in a thread is not the person’s own', () => {
  assert.equal(ownMessage(user('u1')), true);
  assert.equal(ownMessage(user('u1', { via: 'architect:task' })), false);
  assert.equal(ownMessage(reply('a1')), false);
});

test('versions: counted from 0, shown from 1, the newest when the number is missing', () => {
  assert.equal(versionsOf(user('u1')), null);
  assert.equal(versionsOf(user('u1', { versionCount: 1, version: 0 })), null);
  assert.deepEqual(versionsOf(user('u1', { versionCount: 3, version: 0 })), { count: 3, index: 0 });
  assert.deepEqual(versionsOf(user('u1', { versionCount: 3 })), { count: 3, index: 2 });
  assert.deepEqual(versionsOf(user('u1', { versionCount: 3, version: 7 })), { count: 3, index: 2 });
  assert.equal(versionText({ count: 3, index: 1 }), '2 / 3');
  assert.equal(versionLabel({ count: 3, index: 1 }), 'Version 2 of 3');
  assert.equal(versionText(null), '');
});

test('a reaction is read safely and sent in the PC’s shape', () => {
  assert.equal(reactionOf(reply('a1')), null);
  assert.equal(reactionOf(reply('a1', { reaction: { value: 'sideways' } })), null);
  assert.deepEqual(reactionOf(reply('a1', { reaction: { value: 'down', reasons: ['Too long', 'made up'], note: 'Shorter' } })),
    { value: 'down', reasons: ['Too long'], note: 'Shorter' });
  assert.deepEqual(reactionOf(reply('a1', { reaction: { value: 'up', reasons: ['Too long'] } })), { value: 'up', reasons: [], note: '' });
  assert.deepEqual(reactionBody('down', ['Other', 'Too long', 'nonsense'], '  Be brief.  '), { value: 'down', reasons: ['Too long', 'Other'], note: 'Be brief.' });
  assert.deepEqual(reactionBody('up', ['Too long'], ''), { value: 'up' });
  assert.deepEqual(reactionBody('up', [], 'x'.repeat(600)).note.length, MAX_NOTE);
  assert.deepEqual(reactionBody(null), { value: null });
  assert.deepEqual(reactionBody('sideways'), { value: null });
});

test('deleting says what goes', () => {
  const c = chat({ messages: [user('u1'), reply('a1'), user('u2')] });
  assert.equal(deleteText(c, c.messages[0]), T.deleteUser);
  assert.equal(deleteText(c, c.messages[2]), T.deleteUserAlone);
  assert.equal(deleteText(c, c.messages[1]), T.deleteReply);
  assert.equal(deleteText(c, user('u1', { versionCount: 2, version: 1 })), T.deleteVersion);
});

test('what stays on the page while the PC deletes', () => {
  const msgs = [user('u1'), reply('a1'), reply('a2'), user('u2'), reply('a3')];
  assert.deepEqual(withoutMessage(msgs, msgs[0]).map((m) => m.id), ['u2', 'a3']);
  assert.deepEqual(withoutMessage(msgs, msgs[2]).map((m) => m.id), ['u1', 'a1', 'u2', 'a3']);
  assert.deepEqual(withoutMessage(msgs, msgs[3]).map((m) => m.id), ['u1', 'a1', 'a2']);
  assert.deepEqual(withoutMessage(msgs, { id: 'gone' }).map((m) => m.id), ['u1', 'a1', 'a2', 'u2', 'a3']);
  const forked = [user('u1', { versionCount: 2, version: 1 }), reply('a1')];
  assert.deepEqual(withoutMessage(forked, forked[0]).map((m) => m.id), ['u1', 'a1']); // the PC decides
});

test('which actions a message offers', () => {
  const c = chat();
  assert.deepEqual(actionsFor(c, user('u1')), { copy: true, edit: true, delete: true, versions: false });
  assert.deepEqual(actionsFor(c, user('u1'), { live: true }), { copy: true, edit: false, delete: false, versions: false });
  assert.deepEqual(actionsFor(c, user('u1', { versionCount: 2, version: 0 })).versions, true);
  assert.deepEqual(actionsFor(chat({ kind: 'thread' }), user('u1')), { copy: true, edit: false, delete: false, versions: false });
  assert.deepEqual(actionsFor(c, user('u1', { via: 'architect:task' })), { copy: false, edit: false, delete: false, versions: false });

  assert.deepEqual(actionsFor(c, reply('a1')), { copy: true, react: true, retry: true, delete: true, versions: false });
  assert.deepEqual(actionsFor(c, reply('a1', { pending: true })), { copy: false, react: false, retry: false, delete: false, versions: false });
  assert.equal(actionsFor(c, reply('local-1')).react, false); // not saved on the PC yet
  assert.deepEqual(actionsFor(c, reply('a1'), { live: true }), { copy: true, react: true, retry: false, delete: false, versions: false });
  // In a thread: only the newest reply can be retried, and a reaction is still welcome.
  const t = chat({ kind: 'thread' });
  assert.deepEqual(actionsFor(t, reply('a1')), { copy: true, react: true, retry: false, delete: false, versions: false });
  assert.equal(actionsFor(t, reply('a1'), { newest: true }).retry, true);
  // A reply that failed has nothing to copy or rate, but can be retried.
  assert.deepEqual(actionsFor(c, { id: 'a9', role: 'assistant', content: '', error: 'It failed.' }),
    { copy: false, react: false, retry: true, delete: true, versions: false });
});
