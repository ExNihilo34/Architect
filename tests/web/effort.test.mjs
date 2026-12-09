// Unit tests for architect/web/assets/ui/effort.js (the Thinking button's words, which levels a model
// offers, the level of the open chat and the field of send and regenerate).   node --test tests/web/
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  LEVELS, T, effortSupported, isLevel, levelWords, modelLevels, chatLevel, shownLevel, effortBody, retryLabel,
  resetDraftEffort, adoptLevel, setLevel,
} from '../../architect/web/assets/ui/effort.js';
import { state, set, on } from '../../architect/web/assets/ui/store.js';

const withEffort = { features: ['tools', 'projects', 'effort'] };

test('the button is only offered when the PC lists the feature', () => {
  assert.equal(effortSupported(withEffort), true);
  assert.equal(effortSupported({ features: ['tools', 'projects'] }), false); // an older PC
  assert.equal(effortSupported({}), false);
  assert.equal(effortSupported(null), false);
  assert.equal(effortSupported({ features: 'effort' }), false);
});

test('the levels and their words', () => {
  assert.deepEqual([...LEVELS], ['auto', 'off', 'low', 'medium', 'high']);
  assert.equal(isLevel('medium'), true);
  assert.equal(isLevel('xhigh'), false);
  assert.equal(isLevel(undefined), false);
  assert.deepEqual(levelWords('off'), { label: 'Off', help: 'Answer straight away' });
  assert.equal(levelWords('high').label, 'High');
  assert.equal(levelWords('nonsense').label, 'Auto');
  assert.equal(T.title, 'Thinking');
  assert.match(T.noThinking, /can't think/);
});

test('which levels a model offers', () => {
  // Not known yet (never loaded, or an older PC): every level, the PC decides at send time.
  assert.deepEqual(modelLevels(undefined), { can: true, levels: [...LEVELS] });
  assert.deepEqual(modelLevels({ id: 'x' }), { can: true, levels: [...LEVELS] });
  // A model that can't think: no levels.
  assert.deepEqual(modelLevels({ thinking: false, effort: [] }), { can: false, levels: [] });
  // A model with a thinking budget: all of them.
  assert.deepEqual(modelLevels({ thinking: true, effort: ['auto', 'off', 'low', 'medium', 'high'] }).levels, [...LEVELS]);
  // Trained levels without a middle one: Auto always comes first, the order is the app's.
  assert.deepEqual(modelLevels({ thinking: true, effort: ['high', 'off', 'low'] }).levels, ['auto', 'off', 'low', 'high']);
  // Junk in the list is ignored.
  assert.deepEqual(modelLevels({ thinking: true, effort: ['xhigh', 'low', 7] }).levels, ['auto', 'low']);
  // thinking true without a list (an odd PC): every level.
  assert.deepEqual(modelLevels({ thinking: true }).levels, [...LEVELS]);
});

test('the level of the open chat, and of the chat about to be made', () => {
  assert.equal(chatLevel(null, null), 'auto');
  assert.equal(chatLevel(null, 'high'), 'high');
  assert.equal(chatLevel({ _draft: true }, 'low'), 'low');
  assert.equal(chatLevel(null, 'bogus'), 'auto');
  assert.equal(chatLevel({ id: 'c1' }, 'high'), 'auto'); // a made chat: its own level, not the draft's
  assert.equal(chatLevel({ id: 'c1', effort: 'off' }, null), 'off');
  assert.equal(chatLevel({ id: 'c1', effort: 'xhigh' }, null), 'auto');
});

test('the button shows the next level up when the model has no such level', () => {
  const noMedium = { thinking: true, effort: ['auto', 'off', 'low', 'high'] };
  assert.equal(shownLevel({ id: 'c', effort: 'medium' }, noMedium, null), 'high');
  assert.equal(shownLevel({ id: 'c', effort: 'low' }, noMedium, null), 'low');
  const onlyHigh = { thinking: true, effort: ['auto', 'off', 'high'] };
  assert.equal(shownLevel({ id: 'c', effort: 'low' }, onlyHigh, null), 'high');
  const noOff = { thinking: true, effort: ['auto', 'low', 'high'] };
  assert.equal(shownLevel({ id: 'c', effort: 'off' }, noOff, null), 'low');
  const none = { thinking: true, effort: ['auto'] };
  assert.equal(shownLevel({ id: 'c', effort: 'high' }, none, null), 'auto');
  // A model that can't think keeps the chat's level (it is used again with the next model).
  assert.equal(shownLevel({ id: 'c', effort: 'high' }, { thinking: false }, null), 'high');
  assert.equal(shownLevel(null, undefined, 'medium'), 'medium');
});

test('the field of send and regenerate', () => {
  state.status = withEffort;
  try {
    assert.deepEqual(effortBody('low'), { effort: 'low' });
    assert.deepEqual(effortBody('auto'), { effort: 'auto' });
    assert.deepEqual(effortBody('xhigh'), {});
    state.status = { features: ['tools'] }; // an older PC keeps its own setting
    assert.deepEqual(effortBody('low'), {});
  } finally {
    state.status = null;
  }
});

test('the Retry button of a reply that thought until it ran out of room', () => {
  assert.equal(retryLabel('off'), 'Retry without thinking');
  assert.equal(retryLabel('low'), 'Retry with Low thinking');
  assert.equal(retryLabel('medium'), 'Retry with Medium thinking');
});

test('a level chosen on the new-chat screen waits in the draft', async () => {
  let calls = 0;
  const off = on('draftEffort', () => calls++);
  try {
    set({ chat: null, draftEffort: null });
    assert.equal(await setLevel('high'), true);
    assert.equal(state.draftEffort, 'high');
    assert.equal(chatLevel(), 'high');
    assert.equal(await setLevel('auto'), true);
    assert.equal(state.draftEffort, null);
    assert.equal(await setLevel('xhigh'), false);
    set({ draftEffort: 'low' });
    resetDraftEffort();
    assert.equal(state.draftEffort, null);
    assert.equal(calls, 4);
  } finally {
    off();
  }
});

test('adopting a level from a send changes the open chat at once', () => {
  const chat = { id: 'c1', effort: 'low' };
  adoptLevel(chat, 'high');
  assert.equal(chat.effort, 'high');
  adoptLevel(chat, 'auto');
  assert.equal('effort' in chat, false);
  adoptLevel(chat, 'bogus');
  assert.equal('effort' in chat, false);
  const draft = { _draft: true };
  adoptLevel(draft, 'low');
  assert.equal('effort' in draft, false);
});

function fakeFetch(handler) {
  const calls = [];
  const prev = globalThis.fetch;
  globalThis.fetch = async (path, opts) => {
    calls.push({ path, method: opts.method, body: opts.body ? JSON.parse(opts.body) : null });
    const [status, data] = handler(path, opts);
    return new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json' } });
  };
  return { calls, restore: () => { globalThis.fetch = prev; } };
}

test('choosing a level of a made chat saves it on the PC', async () => {
  const chat = { id: 'c 1', effort: 'low' };
  set({ chat });
  const f = fakeFetch(() => [200, { id: 'c 1', effort: 'high' }]);
  try {
    assert.equal(await setLevel('high'), true);
    assert.deepEqual(f.calls, [{ path: '/api/chats/c%201', method: 'PATCH', body: { effort: 'high' } }]);
    assert.equal(chat.effort, 'high');
  } finally {
    f.restore();
    set({ chat: null });
  }
});

test('a level the PC refuses is put back, and the reason is shown', async () => {
  const chat = { id: 'c2' };
  set({ chat });
  const f = fakeFetch(() => [400, { error: 'No.' }]);
  const errors = [];
  try {
    const kept = await setLevel('off', { onError: (m) => errors.push(m) });
    assert.equal(kept, false);
    assert.equal('effort' in chat, false);
    assert.deepEqual(errors, ['No.']);
  } finally {
    f.restore();
    set({ chat: null });
  }
});
