// Unit tests for architect/web/assets/ui/talkstate.js (voice conversations without a page, a
// microphone or a speaker).
//   node --test tests/web/
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  T, talkShown, talkAction, readAloudShown, speechAction, missingParts, partsText, installProgress, withoutCode, sentences, scriptLanguage,
  TurnDetector, orbScale,
} from '../../architect/web/assets/ui/talkstate.js';

const st = (voice, speech, features = ['voice', 'talk']) => ({ features, voice, speech });
const ready = { enabled: true, state: 'ready' };

test('talkAction and talkShown need both voice typing and Architect’s voice', () => {
  assert.equal(talkAction(st(ready, ready)), 'talk');
  assert.equal(talkAction(st(ready, { enabled: true, state: 'missing', downloadMB: 334 })), 'setup');
  assert.equal(talkAction(st({ enabled: true, state: 'failed' }, ready)), 'setup');
  assert.equal(talkAction(st(ready, { enabled: true, state: 'installing' })), 'wait');
  assert.equal(talkAction(st({ enabled: true, state: 'installing' }, { enabled: true, state: 'missing' })), 'wait');
  assert.equal(talkAction(st(ready, { enabled: false, state: 'ready' })), 'off');
  assert.equal(talkAction(st({ enabled: false, state: 'ready' }, ready)), 'off');
  assert.equal(talkAction(st(ready, { enabled: true, state: 'unavailable' })), 'unavailable');
  assert.equal(talkAction(st(ready, ready, ['voice'])), 'unavailable'); // an older PC
  assert.equal(talkAction(null), 'unavailable');
  assert.equal(talkShown(st(ready, { enabled: true, state: 'missing' })), true);
  assert.equal(talkShown(st(ready, { enabled: false, state: 'ready' })), false);
  assert.equal(talkShown(st({ enabled: true, state: 'unavailable' }, ready)), false);
  assert.equal(talkShown({ features: ['talk'] }), false);
});

test('what still has to be downloaded, in words', () => {
  const both = st({ state: 'missing', downloadMB: 1227 }, { state: 'missing', downloadMB: 334 });
  assert.deepEqual(missingParts(both), [{ what: 'voice', mb: 1227 }, { what: 'speech', mb: 334 }]);
  assert.equal(partsText(missingParts(both)), 'voice typing (about 1.2 GB) and Architect’s voice (about 334 MB)');
  assert.equal(partsText(missingParts(st(ready, { state: 'failed', downloadMB: 334 }))), 'Architect’s voice (about 334 MB)');
  assert.deepEqual(missingParts(st(ready, ready)), []);
  assert.equal(installProgress(st({ state: 'installing', progress: 0.5 }, { state: 'installing', progress: 1 })), 0.75);
  assert.equal(installProgress(st(ready, ready)), 0);
  assert.match(T.setupMessage('x'), /stays on your PC/);
});

test('code is never read out', () => {
  assert.deepEqual(withoutCode('Run this:\n```js\nx()\n```\nDone.'), { text: 'Run this:\n\n\nDone.', open: false });
  assert.deepEqual(withoutCode('Run this:\n```js\nx('), { text: 'Run this:\n', open: true });
  assert.deepEqual(sentences('Run this:\n```js\nx();\n```\nThat is all.', true), ['Run this:', 'That is all.']);
  // An open block holds back what comes after it until it closes.
  assert.deepEqual(sentences('First. Then:\n```\nlet a = 1. b', false), ['First.', 'Then:']);
  assert.deepEqual(sentences('First. Then:\n```\nlet a = 1. b', true), ['First.', 'Then:']);
});

test('sentences grow while the reply is written, and never change', () => {
  const reply = 'Hello there! I’m Architect. Dr. Smith said 3.5 is fine, e.g. for tests. Is that right? Yes…  Done';
  const done = sentences(reply, true);
  assert.deepEqual(done, ['Hello there!', 'I’m Architect.', 'Dr. Smith said 3.5 is fine, e.g. for tests.', 'Is that right?', 'Yes…', 'Done']);
  let seen = [];
  for (let n = 1; n <= reply.length; n++) {
    const now = sentences(reply.slice(0, n), false);
    assert.deepEqual(now.slice(0, seen.length), seen, `prefix ${n}`);
    seen = now;
  }
  assert.deepEqual(seen, done.slice(0, -1)); // the last bit waits for the end
  assert.deepEqual(sentences('“Quoted.” Next one.', true), ['“Quoted.”', 'Next one.']);
});

test('lines, lists and headings end sentences; markup-only lines are skipped', () => {
  const md = '## Plan\n1. Buy milk\n2. Call Sam\n- one more\n|---|---|\nThat’s it';
  assert.deepEqual(sentences(md, true), ['## Plan', '1. Buy milk', '2. Call Sam', '- one more', 'That’s it']);
  assert.deepEqual(sentences('Step 3. Then go.', true), ['Step 3.', 'Then go.']);
});

test('a sentence that never ends is cut at a comma or a space', () => {
  const long = `${'word, '.repeat(80)}end`;
  const parts = sentences(long, true);
  assert.ok(parts.length >= 2 && parts.every((p) => p.length <= 370), parts.map((p) => p.length).join());
  assert.equal(parts.join(' ').replace(/\s+/g, ' '), long.replace(/\s+/g, ' ').trim());
});

test('TurnDetector hears a turn start and end', () => {
  const d = new TurnDetector({ silenceMs: 1000, minSpeechMs: 200 });
  let t = 0;
  const feed = (level, ms) => {
    const out = [];
    for (let k = 0; k < ms; k += 50) {
      t += 50;
      const e = d.feed(level, t);
      if (e) out.push([e, t]);
    }
    return out;
  };
  assert.deepEqual(feed(0.1, 2000), []); // a quiet room
  assert.deepEqual(feed(0.7, 100), []); // a click
  assert.deepEqual(feed(0.1, 300), []);
  const start = feed(0.7, 400);
  assert.equal(start.length, 1);
  assert.equal(start[0][0], 'start');
  assert.deepEqual(feed(0.1, 600), []); // a pause inside the turn
  assert.deepEqual(feed(0.65, 500), []);
  const end = feed(0.1, 1200);
  assert.equal(end.length, 1);
  assert.equal(end[0][0], 'end');
  assert.equal(d.talking, false);
});

test('TurnDetector learns a noisy room and is strict while Architect speaks', () => {
  const d = new TurnDetector();
  let t = 0;
  for (let k = 0; k < 200; k++) d.feed(0.3, (t += 50)); // a fan
  assert.ok(d.threshold() > 0.4, String(d.threshold()));
  let events = [];
  for (let k = 0; k < 20; k++) { const e = d.feed(0.36, (t += 50)); if (e) events.push(e); }
  assert.deepEqual(events, []); // the fan doesn't start a turn
  const s = new TurnDetector({ strict: true });
  events = [];
  for (let k = 0; k < 20; k++) { const e = s.feed(0.5, (t += 50)); if (e) events.push(e); }
  assert.deepEqual(events, []); // Architect's own voice in the microphone
  for (let k = 0; k < 10; k++) { const e = s.feed(0.8, (t += 50)); if (e) events.push(e); }
  assert.deepEqual(events, ['start']);
  // A turn that never pauses ends at maxMs.
  const m = new TurnDetector({ maxMs: 1000 });
  events = [];
  for (let k = 0; k < 24; k++) { const e = m.feed(0.8, (t += 50)); if (e) events.push(e); }
  assert.deepEqual(events, ['start', 'end']);
});

test('orbScale', () => {
  assert.equal(orbScale(0), 1);
  assert.equal(orbScale(2), orbScale(1));
  assert.ok(orbScale(0.5) > 1 && orbScale(0.5) < orbScale(1));
});

test('Read aloud needs only Architect’s voice', () => {
  const missing = { enabled: true, state: 'missing', downloadMB: 334 };
  assert.equal(speechAction(st(null, ready)), 'speak');
  assert.equal(speechAction(st(null, missing)), 'setup');
  assert.equal(speechAction(st(null, { enabled: true, state: 'failed' })), 'setup');
  assert.equal(speechAction(st(null, { enabled: true, state: 'installing' })), 'wait');
  assert.equal(speechAction(st(null, { enabled: false, state: 'ready' })), 'off');
  assert.equal(speechAction(st(null, { enabled: true, state: 'unavailable' })), 'unavailable');
  assert.equal(speechAction(st(null, ready, ['voice'])), 'unavailable'); // an older PC
  assert.equal(speechAction({}), 'unavailable');
  assert.equal(readAloudShown(st(null, missing)), true);
  assert.equal(readAloudShown(st({ enabled: false, state: 'ready' }, ready)), true); // voice typing off: still reads
  assert.equal(readAloudShown(st(null, { enabled: false, state: 'ready' })), false);
  assert.equal(readAloudShown(st(null, { enabled: true, state: 'unavailable' })), false);
  assert.equal(readAloudShown(st(null, ready, ['voice'])), false);
});

test('a reply’s letters pick the voice for its language', () => {
  assert.equal(scriptLanguage('Hello there, how are you?'), '');
  assert.equal(scriptLanguage('¿Dónde está la biblioteca?'), ''); // Latin letters: the chosen voice
  assert.equal(scriptLanguage('你好，我是 Architect。今天想聊什么？'), 'zh');
  assert.equal(scriptLanguage('こんにちは、元気ですか'), ''); // Japanese: no voice yet
  assert.equal(scriptLanguage('Καλημέρα, τι κάνεις;'), 'el');
  assert.equal(scriptLanguage('مرحبا كيف حالك'), 'ar');
  assert.equal(scriptLanguage('नमस्ते, आप कैसे हैं?'), 'hi');
  assert.equal(scriptLanguage('Привет, как дела?'), 'ru');
  assert.equal(scriptLanguage('Привіт, як справи? Їжак і ґанок.'), 'uk');
  assert.equal(scriptLanguage('The word 你好 means hello in Chinese, and it is said often.'), '');
  assert.equal(scriptLanguage(''), '');
  assert.equal(scriptLanguage('12345 !!!'), '');
});
