// Project chat and threads: what the page says about them (ui/threadstate.js).
// Run with: node --test tests/web/

import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  T, threadsSupported, kindOf, plainChats, infoOf, stateOf, stateLabel, stateTone, checklistOf, progressOf, progressText,
  threadLine, optionsOf, actionsFor, groupThreads, countsLine, summaryBadge, reportParts, architectNote, canRegenerate, titleFromTask,
} from '../../architect/web/assets/ui/threadstate.js';

const thread = (state, more = {}, extra = {}) => ({ id: state, title: `T ${state}`, kind: 'thread', thread: { state, task: 'Do it', ...more }, ...extra });
const steps = (done, total) => Array.from({ length: total }, (_, k) => ({ text: `Step ${k + 1}`, state: k < done ? 'done' : k === done ? 'doing' : 'todo' }));

test('an Architect without threads, and chats that are not the project’s own', () => {
  assert.equal(threadsSupported({ features: ['projects', 'threads'] }), true);
  assert.equal(threadsSupported({ features: ['projects'] }), false);
  assert.equal(threadsSupported({ features: ['threads'] }), false);
  assert.equal(threadsSupported(null), false);
  assert.equal(kindOf({ kind: 'thread' }), 'thread');
  assert.equal(kindOf({ kind: 'project-chat' }), 'project-chat');
  assert.equal(kindOf({ kind: '<b>' }), '');
  assert.equal(kindOf({}), '');
  assert.deepEqual(plainChats([{ id: 'a' }, thread('working'), { id: 'b', kind: 'project-chat' }]).map((c) => c.id), ['a']);
  assert.deepEqual(plainChats(null), []);
  assert.equal(infoOf({ kind: 'project-chat', thread: {} }), null);
  assert.equal(infoOf({ kind: 'thread', thread: [] }), null);
});

test('states have a label and a tone; an unknown one reads as done', () => {
  assert.equal(stateOf(thread('waiting')), 'waiting');
  assert.equal(stateOf(thread('exploded')), 'done');
  assert.equal(stateOf({ kind: 'thread' }), 'done');
  assert.equal(stateLabel('working'), 'Working');
  assert.equal(stateLabel('waiting'), 'Needs your answer');
  assert.equal(stateLabel('nope'), 'Done');
  assert.equal(stateTone('working'), 'live');
  assert.equal(stateTone('failed'), 'bad');
  assert.equal(stateTone('nope'), 'idle');
});

test('the checklist and its progress', () => {
  const c = thread('working', { checklist: [...steps(2, 4), null, { text: '  ' }, { text: 'Odd', state: 'weird' }] });
  assert.equal(checklistOf(c).length, 5);
  assert.equal(checklistOf(c)[4].state, 'todo');
  assert.deepEqual(progressOf(c), { done: 2, total: 5, current: 'Step 3' });
  assert.equal(progressText(c), '2 of 5 steps');
  assert.equal(progressText(thread('working', { checklist: steps(0, 1) })), '0 of 1 step');
  assert.equal(progressText(thread('queued')), '');
  assert.deepEqual(checklistOf({ kind: 'thread', thread: { checklist: 'no' } }), []);
});

test('the line under a thread’s name says what matters in its state', () => {
  assert.equal(threadLine(thread('waiting', { question: 'Which budget?' })), 'Which budget?');
  assert.equal(threadLine(thread('waiting')), 'It has a question for you.');
  assert.equal(threadLine(thread('working', { checklist: steps(1, 3) })), 'Step 2');
  assert.equal(threadLine(thread('working')), 'Getting started…');
  assert.match(threadLine(thread('queued')), /thread before it/);
  assert.equal(threadLine(thread('failed', { note: 'The model stopped.' })), 'The model stopped.');
  assert.equal(threadLine(thread('stopped', { checklist: steps(1, 4) })), 'Stopped after 1 of 4 steps.');
  assert.equal(threadLine(thread('stopped')), 'Stopped before it began.');
  assert.equal(threadLine(thread('review', { result: 'All done.' })), 'All done.');
  assert.equal(threadLine(thread('done')), 'It gave no summary.');
});

test('answers are offered only while it waits; buttons follow the state', () => {
  assert.deepEqual(optionsOf(thread('waiting', { options: ['A', ' B ', '', 5, 'C', 'D', 'E'] })), ['A', 'B', 'C', 'D']);
  assert.deepEqual(optionsOf(thread('review', { options: ['A'] })), []);
  assert.deepEqual(actionsFor('working'), ['stop']);
  assert.deepEqual(actionsFor('waiting'), ['stop']);
  assert.deepEqual(actionsFor('review'), ['done', 'resume']);
  assert.deepEqual(actionsFor('failed'), ['resume', 'done']);
  assert.deepEqual(actionsFor('done'), ['resume']);
});

test('threads are grouped by who has the next move', () => {
  const list = [thread('waiting'), thread('working'), thread('queued'), thread('review'), thread('failed'), thread('stopped'), thread('done'), { id: 'x' }];
  const groups = groupThreads(list);
  assert.deepEqual(groups.map((g) => [g.key, g.threads.map((c) => c.id)]), [
    ['you', ['waiting', 'review', 'failed']], ['work', ['working', 'queued']], ['rest', ['stopped', 'done']]]);
  assert.deepEqual(groupThreads([thread('done')]).map((g) => g.title), ['Finished']);
  assert.deepEqual(groupThreads(undefined), []);
  assert.equal(countsLine(list), '1 working · 1 in line · 3 need you');
  assert.equal(countsLine([thread('review')]), '1 needs you');
  assert.equal(countsLine([thread('done')]), '');
  assert.equal(summaryBadge({ threads: 2, review: 1 }), '2 threads at work · 1 to look at');
  assert.equal(summaryBadge({ threads: 1, review: 0 }), '1 thread at work');
  assert.equal(summaryBadge({ threads: [], review: '3' }), '');
});

test('Architect’s own messages are notes, never the person’s words', () => {
  assert.equal(architectNote({ role: 'user', content: 'Hello' }), null);
  assert.equal(architectNote({ role: 'user', content: 'Hello', via: 'dev1a2b3c' }), null);
  assert.equal(architectNote({ role: 'assistant', content: 'x', via: 'architect:task' }), null);
  assert.deepEqual(architectNote({ role: 'user', content: ' Compare the offers. ', via: 'architect:task' }), { kind: 'task', label: T.task, text: 'Compare the offers.' });
  assert.deepEqual(architectNote({ role: 'user', content: 'Go on with the next step.', via: 'architect:go-on' }), { kind: 'go-on', label: T.goOn, text: '' });
  assert.equal(architectNote({ role: 'user', content: 'x', via: 'architect' }).kind, 'go-on');
  assert.equal(architectNote({ role: 'user', content: 'Use oak.', via: 'architect:note' }).kind, 'note');
  const done = architectNote({ role: 'user', via: 'architect:report', content: 'Report from the thread “Roof “A” offers”: it has finished.\nFirst is cheaper.\nIt made: “Table”.' });
  assert.deepEqual(done, { kind: 'report', label: 'Report: Roof “A” offers', text: 'First is cheaper.\nIt made: “Table”.', title: 'Roof “A” offers', failed: false });
  assert.equal(reportParts('Report from the thread “X”: it could not finish.\nNo model.').failed, true);
  assert.deepEqual(reportParts('Something else'), { title: '', failed: false, body: '' });
  assert.deepEqual(reportParts(undefined), { title: '', failed: false, body: '' });
});

test('a thread Architect is running is not written again by hand; names come from the task', () => {
  assert.equal(canRegenerate(thread('working')), false);
  assert.equal(canRegenerate(thread('queued')), false);
  assert.equal(canRegenerate(thread('review')), true);
  assert.equal(canRegenerate({ kind: 'project-chat' }), true);
  assert.equal(canRegenerate({}), true);
  assert.equal(titleFromTask('  Compare   the\nroof offers  '), 'Compare the roof offers');
  assert.equal(titleFromTask('x'.repeat(100)).length, 60);
});
