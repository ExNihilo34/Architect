// Tests for architect/web/assets/ui/queuestate.js: the words and helpers of the message queue.
//   node --test tests/web/*.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { T, queueLabel, previewOf, queueOf, canQueue } from '../../architect/web/assets/ui/queuestate.js';

test('the line above the waiting messages says when they go out', () => {
  assert.equal(queueLabel(1, true), '1 message waiting · goes out when this reply finishes');
  assert.equal(queueLabel(3, true), '3 messages waiting · they go out one by one when this reply finishes');
  assert.equal(queueLabel(1, false), '1 message waiting · not sent yet');
  assert.equal(queueLabel(2, false), '2 messages waiting · not sent yet');
});

test('a waiting message shows as one line', () => {
  assert.equal(previewOf({ content: '  Also check\n\nthe  logs  ' }), 'Also check the logs');
  assert.equal(previewOf({ content: '', images: ['data:a'] }), T.image);
  assert.equal(previewOf({ content: ' ', images: ['data:a', 'data:b'] }), '2 images');
  const long = previewOf({ content: 'x'.repeat(400) });
  assert.equal(long.length, 301);
  assert.ok(long.endsWith('…'));
  assert.equal(previewOf(null), T.image);
});

test('the queue of a chat or an event: absent means none, junk is left out', () => {
  assert.deepEqual(queueOf({}), []);
  assert.deepEqual(queueOf(null), []);
  assert.deepEqual(queueOf({ queue: 'x' }), []);
  assert.deepEqual(queueOf({ queue: [null, 5, { id: 1 }, { id: 'a1', content: 'hi' }] }), [{ id: 'a1', content: 'hi' }]);
});

test('only a PC that lists "queue" keeps a queue', () => {
  assert.equal(canQueue({ features: ['tools', 'queue'] }), true);
  assert.equal(canQueue({ features: ['tools'] }), false);
  assert.equal(canQueue({}), false);
  assert.equal(canQueue(null), false);
});
