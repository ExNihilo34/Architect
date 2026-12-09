// Unit tests for architect/web/assets/ui/paircode.js (the pairing code as it is typed).
//   node --test tests/web/*.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { formatCode, caretAfter, editCode } from '../../architect/web/assets/ui/paircode.js';

test('formatCode: capitals, eight characters, a dash after the fourth', () => {
  assert.equal(formatCode('abcd'), 'ABCD');
  assert.equal(formatCode('abcde'), 'ABCD-E');
  assert.equal(formatCode(' ab-cd ef.gh ij'), 'ABCD-EFGH');
  assert.equal(formatCode(null), '');
});

test('caretAfter: typing goes on behind the dash', () => {
  assert.equal(caretAfter('ABCD-EFGH', 0), 0);
  assert.equal(caretAfter('ABCD-EFGH', 3), 3);
  assert.equal(caretAfter('ABCD-EFGH', 4), 5);
  assert.equal(caretAfter('ABCD-EFGH', 8), 9);
  assert.equal(caretAfter('ABCD', 4), 4);
});

test('editCode: a character typed in the middle keeps the caret there', () => {
  // "ABCE-FGH", caret after C, "d" typed.
  assert.deepEqual(editCode('ABCdE-FGH', 4, { before: 'ABCE-FGH' }), { value: 'ABCD-EFGH', caret: 5 });
  // A field that needs no reformatting is left alone.
  assert.deepEqual(editCode('ABC', 2, { before: 'ABCD', deleted: 'backward' }), { value: 'ABC', caret: 2 });
});

test('editCode: Backspace in the middle deletes that character', () => {
  // "ABCD-EFGH", caret after B.
  assert.deepEqual(editCode('ACD-EFGH', 1, { before: 'ABCD-EFGH', deleted: 'backward' }), { value: 'ACDE-FGH', caret: 1 });
});

test('editCode: Backspace right after the dash deletes the character before the dash', () => {
  // "ACDE-FGH" with the caret behind the dash: the key removes the dash, which formatting would put
  // straight back, again and again.
  assert.deepEqual(editCode('ACDEFGH', 4, { before: 'ACDE-FGH', deleted: 'backward' }), { value: 'ACDF-GH', caret: 3 });
  // ... and pressing it again goes on deleting towards the start.
  assert.deepEqual(editCode('ACF-GH', 2, { before: 'ACDF-GH', deleted: 'backward' }), { value: 'ACFG-H', caret: 2 });
  // The last character after the dash goes, and the dash with it.
  assert.deepEqual(editCode('ABCD-', 5, { before: 'ABCD-E', deleted: 'backward' }), { value: 'ABCD', caret: 4 });
});

test('editCode: Delete right before the dash deletes the character after the dash', () => {
  assert.deepEqual(editCode('ACDEFGH', 4, { before: 'ACDE-FGH', deleted: 'forward' }), { value: 'ACDE-GH', caret: 5 });
});

test('editCode: without knowing which key it was, the dash just comes back', () => {
  assert.deepEqual(editCode('ACDEFGH', 4, { before: 'ACDE-FGH' }), { value: 'ACDE-FGH', caret: 5 });
});
