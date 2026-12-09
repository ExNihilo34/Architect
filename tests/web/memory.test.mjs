// Architect's memory: what the page says about it (ui/memorystate.js).
// Run with: node --test tests/web/

import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  memorySupported, memoryPath, notesOf, factsText, memoryLine, recentOf, editorText, noteText, isDirty,
} from '../../architect/web/assets/ui/memorystate.js';

test('which Architect has a memory, and where each memory lives', () => {
  assert.equal(memorySupported({ features: ['tools', 'memory'] }), true);
  assert.equal(memorySupported({ features: ['tools'] }), false);
  assert.equal(memorySupported(undefined), false);
  assert.equal(memoryPath('app'), '/api/memory');
  assert.equal(memoryPath(''), '/api/memory');
  assert.equal(memoryPath('9f2c4e1ab07d4c11'), '/api/projects/9f2c4e1ab07d4c11/memory');
  assert.equal(memoryPath('a/b'), '/api/projects/a%2Fb/memory');
});

test('notes are cleaned before they are shown', () => {
  const memory = { notes: [
    { id: 'about-you', name: ' About you ', facts: 3, chars: 120, updatedAt: '2026-12-01T10:00:00Z' },
    { id: 'work', name: '', facts: -1, chars: 'x' },
    { id: '../etc', name: 'Bad' }, null, 'x', { name: 'No id' },
  ] };
  assert.deepEqual(notesOf(memory), [
    { id: 'about-you', name: 'About you', facts: 3, chars: 120, updatedAt: '2026-12-01T10:00:00Z' },
    { id: 'work', name: 'work', facts: 0, chars: 0, updatedAt: '' },
  ]);
  assert.deepEqual(notesOf(null), []);
  assert.equal(factsText(1), '1 fact');
  assert.equal(factsText(4), '4 facts');
  assert.equal(factsText(0), 'Empty');
  assert.equal(memoryLine(memory), '2 notes · 3 facts');
  assert.equal(memoryLine({ notes: [{ id: 'a', facts: 1 }] }), '1 note · 1 fact');
  assert.equal(memoryLine({ notes: [{ id: 'a', facts: 0 }] }), '1 note · empty');
  assert.equal(memoryLine({}), '');
});

test('what Architect learned by itself, newest first, in plain words', () => {
  const recent = [
    { at: 't1', action: 'remember', scope: 'app', subject: 'About you', fact: 'Is a nurse.', chatId: 'a'.repeat(16), chatTitle: 'Lisbon' },
    { at: 't2', action: 'forget', subject: 'Home', fact: 'Lives in Porto.', chatId: '<x>' },
    { at: 't3', action: 'tidy', subject: 'Work', fact: 'ignored' },
    { at: 't4', action: 'explode', subject: 'X' }, null,
  ];
  assert.deepEqual(recentOf({ recent }), [
    { verb: 'Remembered', subject: 'About you', fact: 'Is a nurse.', from: 'Lisbon', chatId: 'a'.repeat(16), at: 't1' },
    { verb: 'Forgot', subject: 'Home', fact: 'Lives in Porto.', from: '', chatId: '', at: 't2' },
    { verb: 'Tidied', subject: 'Work', fact: '', from: '', chatId: '', at: 't3' },
  ]);
  assert.equal(recentOf({ recent }, 1).length, 1);
  assert.deepEqual(recentOf({}), []);
});

test('the editor shows one fact per line and saves them as a list', () => {
  assert.equal(editorText('- Is a nurse.\n- Works nights.\n'), 'Is a nurse.\nWorks nights.');
  assert.equal(editorText('* One\n• Two\nThree'), 'One\nTwo\nThree');
  assert.equal(editorText(undefined), '');
  assert.equal(noteText('Is a nurse.\n\n  - Works nights.  \n'), '- Is a nurse.\n- Works nights.');
  assert.equal(noteText('   \n'), '');
  assert.equal(noteText(editorText('- A\n- B')), '- A\n- B');
});

test('unsaved changes are noticed, and only those', () => {
  const note = { name: 'Work', text: '- Is a nurse.\n- Works nights.' };
  assert.equal(isDirty(note, 'Work', 'Is a nurse.\nWorks nights.'), false);
  assert.equal(isDirty(note, 'Work ', '- Is a nurse.\n\n- Works nights.\n'), false);
  assert.equal(isDirty(note, 'Job', 'Is a nurse.\nWorks nights.'), true);
  assert.equal(isDirty(note, 'Work', 'Is a nurse.'), true);
  assert.equal(isDirty(null, '', '  '), false);
  assert.equal(isDirty(null, 'New', ''), true);
});
