// Unit tests for architect/web/assets/ui/voicestate.js (voice typing without a page or microphone).
//   node --test tests/web/
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  RATE, T, fmtMB, voiceShown, micAction, micProblem, micError, clock, Resampler, toInt16, level, pcmBase64,
  spokenText, composeText,
} from '../../architect/web/assets/ui/voicestate.js';

const st = (voice, features = ['voice']) => ({ features, voice });

test('micAction and voiceShown follow Status.voice', () => {
  assert.equal(micAction(st({ enabled: true, state: 'ready' })), 'record');
  assert.equal(micAction(st({ enabled: true, state: 'missing' })), 'setup');
  assert.equal(micAction(st({ enabled: true, state: 'failed' })), 'setup');
  assert.equal(micAction(st({ enabled: true, state: 'installing' })), 'wait');
  assert.equal(micAction(st({ enabled: false, state: 'ready' })), 'off');
  assert.equal(micAction(st({ enabled: true, state: 'unavailable' })), 'unavailable');
  // An older PC (no "voice" feature) or no status: no microphone.
  assert.equal(micAction(st({ enabled: true, state: 'ready' }, ['tools'])), 'unavailable');
  assert.equal(micAction(null), 'unavailable');
  assert.equal(voiceShown(st({ enabled: true, state: 'missing' })), true);
  assert.equal(voiceShown(st({ enabled: false, state: 'ready' })), false);
  assert.equal(voiceShown(st({ enabled: true, state: 'unavailable' })), false);
  assert.equal(voiceShown({ features: ['voice'] }), false);
});

test('micProblem and micError explain in plain words', () => {
  assert.equal(micProblem({ secure: false, hasMedia: true, hasAudio: true }), T.insecure);
  assert.equal(micProblem({ secure: true, hasMedia: false, hasAudio: true }), T.noBrowser);
  assert.equal(micProblem({ secure: true, hasMedia: true, hasAudio: true }), '');
  assert.equal(micError({ name: 'NotAllowedError' }), T.denied);
  assert.equal(micError({ name: 'NotFoundError' }), T.noMic);
  assert.equal(micError({ name: 'NotReadableError' }), T.busyMic);
  assert.equal(micError({ name: 'Weird', message: 'odd' }), 'odd');
  assert.equal(micError(null), T.noBrowser);
});

test('numbers and words', () => {
  assert.equal(fmtMB(574), '574 MB');
  assert.equal(fmtMB(1227), '1.2 GB');
  assert.equal(fmtMB(0.2), '1 MB');
  assert.equal(clock(0), '0:00');
  assert.equal(clock(75.9), '1:15');
  assert.equal(clock(-3), '0:00');
  assert.match(T.setupMessage(1227), /about 1\.2 GB/);
  assert.doesNotMatch(T.setupMessage(0), /about/);
  assert.equal(T.installing(0.424), 'Getting voice typing ready… 42%');
});

test('Resampler turns 48 kHz into 16 kHz and keeps its place between pieces', () => {
  const r = new Resampler(48000);
  const tone = new Float32Array(48000);
  for (let i = 0; i < tone.length; i++) tone[i] = 0.5 * Math.sin((2 * Math.PI * 440 * i) / 48000);
  let n = 0;
  // Uneven pieces, like an AudioWorklet's 128-sample blocks.
  for (let i = 0; i < tone.length; i += 1000) n += r.push(tone.subarray(i, i + 1000)).length;
  assert.ok(Math.abs(n - RATE) <= 2, `got ${n} samples`);
  // 44.1 kHz too.
  const r2 = new Resampler(44100);
  const out = r2.push(new Float32Array(44100).fill(0.25));
  assert.ok(Math.abs(out.length - RATE) <= 2);
  assert.ok(out.every((v) => Math.abs(v - 8192) <= 1));
});

test('toInt16, level and pcmBase64', () => {
  assert.deepEqual(Array.from(toInt16([0, 1, -1, 2, -2, 0.5])), [0, 32767, -32768, 32767, -32768, 16384]);
  assert.equal(level(new Float32Array(100)), 0);
  assert.equal(level([]), 0);
  assert.ok(level(new Float32Array(100).fill(0.5)) > level(new Float32Array(100).fill(0.01)));
  assert.equal(level(new Float32Array(10).fill(1)), 1);
  const b64 = pcmBase64([Int16Array.from([1, -1]), Int16Array.from([256])]);
  assert.deepEqual(Array.from(Buffer.from(b64, 'base64')), [1, 0, 0xff, 0xff, 0, 1]);
  // Large pieces (over 32 KB) too.
  const big = new Int16Array(40000).fill(7);
  assert.equal(Buffer.from(pcmBase64(big), 'base64').length, 80000);
});

test('spokenText and composeText', () => {
  assert.equal(spokenText('Hello there.', ' how are'), 'Hello there. how are');
  assert.equal(spokenText('', 'how'), 'how');
  assert.equal(spokenText(' Done. ', ''), 'Done.');
  assert.deepEqual(composeText('', '', 'Hi'), { value: 'Hi', caret: 2 });
  assert.deepEqual(composeText('Note:', '', 'Hi'), { value: 'Note: Hi', caret: 8 });
  assert.deepEqual(composeText('Note: ', '', 'Hi'), { value: 'Note: Hi', caret: 8 });
  assert.deepEqual(composeText('Call', 'tomorrow', 'Sam'), { value: 'Call Sam tomorrow', caret: 9 });
  assert.deepEqual(composeText('Call', '.', 'Sam'), { value: 'Call Sam.', caret: 8 });
  assert.deepEqual(composeText('Call', ' now', ''), { value: 'Call now', caret: 4 });
});
