// Tests for architect/web/assets/ui/councilstate.js: the council's members, states and words.
//   node --test tests/web/*.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  MAX_MEMBERS, hasCouncil, answersOf, mergeCouncil, secondsText, memberText, memberDot, councilLabel, councilMembers,
  seated, toggleMember,
} from '../../architect/web/assets/ui/councilstate.js';

const a = (modelName, status, extra = {}) => ({ modelId: modelName.toLowerCase(), modelName, status, content: '', ...extra });

test('the council is there only when the PC lists it', () => {
  assert.equal(hasCouncil({ features: ['tools', 'council'] }), true);
  assert.equal(hasCouncil({ features: ['tools'] }), false);
  assert.equal(hasCouncil({}), false);
  assert.equal(hasCouncil(null), false);
});

test('stream events build the answers: the whole list, or one member growing', () => {
  let list = mergeCouncil(undefined, { council: [a('Gemma', 'waiting'), a('Llama', 'waiting')] });
  assert.equal(list.length, 2);
  list = mergeCouncil(list, { at: 0, answer: a('Gemma', 'writing', { content: 'Par' }) });
  assert.equal(list[0].content, 'Par');
  assert.equal(list[1].status, 'waiting');
  assert.deepEqual(mergeCouncil(list, { at: 9, answer: a('X', 'done') }), list); // (out of range: ignored)
  assert.deepEqual(mergeCouncil(list, {}), list);
  assert.deepEqual(answersOf({ council: [a('Gemma', 'done'), null, 'x'] }).map((x) => x.modelName), ['Gemma']);
  assert.deepEqual(answersOf({}), []);
});

test('each member says what it is doing', () => {
  assert.equal(memberText(a('G', 'waiting')), 'Waiting');
  assert.equal(memberText(a('G', 'loading')), 'Loading…');
  assert.equal(memberText(a('G', 'thinking')), 'Thinking…');
  assert.equal(memberText(a('G', 'done', { ms: 14_200 })), 'Answered in 14 s');
  assert.equal(memberText(a('G', 'done', { ms: 65_000 })), 'Answered in 1 min 5 s');
  assert.equal(memberText(a('G', 'error', { error: 'It couldn’t be loaded.' })), 'It couldn’t be loaded.');
  assert.equal(memberText(a('G', 'stopped')), 'Stopped');
  assert.equal(memberDot(a('G', 'done')), 'is-ok');
  assert.equal(memberDot(a('G', 'writing')), 'is-busy');
  assert.equal(memberDot(a('G', 'error')), 'is-error');
  assert.equal(secondsText(120_000), '2 min');
});

test('the row above the reply follows the council', () => {
  const working = [a('Gemma 12B', 'done'), a('Llama 8B', 'thinking'), a('Mistral', 'waiting')];
  assert.deepEqual(councilLabel(working, true), { text: 'Council: Llama 8B is thinking (2 of 3)', live: true });
  assert.deepEqual(councilLabel([a('G', 'waiting')], true), { text: 'Council: waiting for llama.cpp…', live: true });
  const answered = [a('Gemma 12B', 'done'), a('Llama 8B', 'done')];
  assert.deepEqual(councilLabel(answered, true), { text: 'Council · 2 models answered · writing the reply', live: true });
  assert.deepEqual(councilLabel(answered, false), { text: 'Council · 2 models answered', live: false });
  assert.deepEqual(councilLabel([a('G', 'done'), a('L', 'error')], false), { text: 'Council · 1 of 2 answered', live: false });
  assert.deepEqual(councilLabel([a('G', 'done')], false), { text: 'Council · one model answered', live: false });
  assert.deepEqual(councilLabel([], false), { text: '', live: false });
});

test('the members as the settings show them, and who really answers', () => {
  const models = [{ id: 'g', name: 'Gemma 12B' }, { id: 'q', name: 'Qwen 27B' }, { id: 'l', name: 'Llama 8B' }];
  const settings = { councilModels: ['g', 'gone', 'q'] };
  assert.deepEqual(councilMembers(settings, models, 'q'), [
    { id: 'g', name: 'Gemma 12B', missing: false, chair: false },
    { id: 'gone', name: 'gone', missing: true, chair: false },
    { id: 'q', name: 'Qwen 27B', missing: false, chair: true },
  ]);
  assert.deepEqual(seated(settings, models, 'q').map((m) => m.id), ['g']);
  assert.deepEqual(seated({}, models, 'q'), []);
});

test('ticking models in the dialog keeps at most four', () => {
  let ids = [];
  for (const id of ['a', 'b', 'c', 'd']) ids = toggleMember(ids, id, true);
  assert.equal(ids.length, MAX_MEMBERS);
  assert.equal(toggleMember(ids, 'e', true), null);
  assert.deepEqual(toggleMember(ids, 'b', false), ['a', 'c', 'd']);
  assert.deepEqual(toggleMember(['a'], 'a', true), ['a']);
});
