// ui/machinestate.js: what Settings → Machines shows (node --test tests/web/machines.test.mjs).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  MACHINE_STATES, machineState, machineUsable, osName, poolSegments, poolLine, memoryText, countdown, codeDigits,
  formatCodeInput, PLACEMENTS, placementText,
} from '../../architect/web/assets/ui/machinestate.js';

const GB = 1024 ** 3;
const fmt = (b) => `${Math.round(b / GB)} GB`;
const view = (machines = []) => ({
  this: { id: 'me', name: 'Gaming PC', memory: { bytes: 8 * GB, kind: 'gpu', label: 'NVIDIA GeForce RTX 4060' } },
  machines,
});
const mac = (state, gb = 48) => ({ id: `m-${state}-${gb}`, name: `Mac ${gb}`, state, memory: { bytes: gb * GB, kind: 'apple', label: 'Apple M5 Pro' } });

test('every state the PC sends has a dot and a label', () => {
  for (const s of ['ready', 'working', 'busy', 'installing', 'waiting', 'paused', 'off', 'problem', 'offline']) {
    assert.ok(MACHINE_STATES[s], s);
  }
  assert.deepEqual(machineState({ state: 'ready', stateText: 'Ready' }), { dot: 'ok', label: 'Ready', text: 'Ready' });
  assert.equal(machineState({ state: 'offline', stateText: 'Mac mini doesn’t answer.' }).text, 'Mac mini doesn’t answer.');
  assert.deepEqual(machineState({ state: 'something new' }), { dot: '', label: 'Unknown', text: 'Unknown' });
  assert.equal(machineState(null).label, 'Unknown');
  assert.equal(machineUsable({ state: 'working' }), true);
  assert.equal(machineUsable({ state: 'busy' }), false);
  assert.equal(osName('macos'), 'Mac');
  assert.equal(osName('windows'), 'Windows PC');
  assert.equal(osName('plan9'), 'Computer');
});

test('the pool counts this machine and the machines a model can use now', () => {
  const v = view([mac('ready', 48), mac('offline', 16), mac('working', 24), mac('paused', 64)]);
  const { total, segments } = poolSegments(v);
  assert.equal(total, (8 + 48 + 24) * GB);
  assert.deepEqual(segments.map((s) => [s.name, s.mine]), [['Gaming PC', true], ['Mac 48', false], ['Mac 24', false]]);
  assert.ok(Math.abs(segments.reduce((a, s) => a + s.share, 0) - 1) < 1e-9);
  assert.match(poolLine(v, fmt), /plus 2 other machines/);
  assert.match(poolLine(view([mac('ready')]), fmt), /plus 1 other machine\./);
  assert.match(poolLine(view([mac('offline')]), fmt), /None of your other machines can help right now/);
  assert.match(poolLine(view(), fmt), /Only this machine \(8 GB\)/);
  assert.deepEqual(poolSegments({}).segments.map((s) => s.bytes), [0]);
  // Lending its memory too, the PC tells the others 30 GB; a model run on it counts its card's 8 GB.
  const lends = { ...view(), this: { ...view().this, memory: { bytes: 30 * GB, kind: 'gpu+ram', label: 'RTX 4060 + memory' } }, pool: { thisBytes: 8 * GB } };
  assert.equal(poolSegments(lends).total, 8 * GB);
});

test('memory, countdown and codes read the way people say them', () => {
  assert.equal(memoryText({ bytes: 48 * GB, kind: 'apple', label: 'Apple M5 Pro' }, fmt), 'Apple M5 Pro · 48 GB');
  assert.equal(memoryText({ bytes: 22 * GB, kind: 'cpu', label: 'processor and memory' }, fmt), 'processor and memory · 22 GB');
  assert.equal(memoryText({ bytes: 0 }, fmt), '');
  assert.equal(countdown(600), '10:00');
  assert.equal(countdown(59.9), '0:59');
  assert.equal(countdown(-3), '0:00');
  assert.equal(codeDigits('482 913'), '482913');
  assert.equal(codeDigits('482-913'), '482913');
  assert.equal(codeDigits('48291'), '');
  assert.equal(codeDigits('4829134'), '');
  assert.equal(formatCodeInput('4829'), '482 9');
  assert.equal(formatCodeInput('48a2 9139'), '482 913');
  assert.equal(formatCodeInput('48'), '48');
});

test('where a model runs: Auto first, and each choice explained', () => {
  assert.deepEqual(PLACEMENTS.map((p) => p.value), ['', 'local', 'pool']);
  assert.ok(Object.isFrozen(PLACEMENTS));
  assert.match(placementText(''), /only when it wouldn’t run well/);
  assert.match(placementText('local'), /this machine alone/);
  assert.match(placementText('pool'), /across your machines/);
});
