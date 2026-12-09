// Unit tests for architect/web/assets/ui/typewriter.js (the pacing and the cut points of the
// letter-by-letter reveal) and for the block-by-block rendering in markdown.js that goes with it.
//   node --test tests/web/*.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { PACE, paceStep, arrivalRate, clusterEnd, newReveal, feedReveal, revealStep, revealAll, advance, gateAt, gateOpen } from '../../architect/web/assets/ui/typewriter.js';
import { renderMarkdown, renderMarkdownBlocks, normalizeMarkdown } from '../../architect/web/assets/markdown.js';

const FRAME = 1000 / 60;
const near = (a, b, eps, msg) => assert.ok(Math.abs(a - b) <= eps, `${msg || ''} expected ${b} ± ${eps}, got ${a}`);
const visible = (html) => html.replace(/<[^>]*>/g, '').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
const openHtml = (src) => renderMarkdownBlocks(src, { open: true }).blocks.map((b) => b.html).join('');

// A reply with everything in it, like the ones the models write.
const DOC = `Here's a quick overview of **how Architect runs models** on your PC 🚀, with a *small* example.

## How it works

1. Architect starts *llama.cpp* in the background.
2. The model loads into \`GPU memory\` (this takes a few seconds).

Things worth knowing:

- Models are files ending in \`.gguf\`. See [llama.cpp](https://github.com/ggml-org/llama.cpp) for details.
- **Bigger** models need more memory 👩‍💻 and time [1].
- [x] Works offline
- [ ] Needs an account

### Example

\`\`\`python
def greet(name: str) -> str:
    # **not bold** in code, [not](a link)
    return f"Hello, {name}!"
\`\`\`

| Model | Size | Speed |
|:------|-----:|:-----:|
| Gemma 4 12B | 7.3 GB | Fast |
| Qwen 3.6 | 20.6 GB | **Quick** |

The area is $a^2 + b^2$ and costs $5 or $10. Visit https://example.com/page or <https://example.org>.

> Everything stays on your PC. ~~Nothing~~ is sent &amp; that's it.

---

Want me to go deeper?`;

/** Token-like pieces: words with the space before them, punctuation and line breaks on their own. */
const tokens = (text) => text.match(/\s*[\p{L}\p{N}]+|\s+|[^\s\p{L}\p{N}]/gu);

/**
 * Plays a reply as the page does: pieces arrive every `interval` ms, a frame is drawn every
 * `frame` ms. Returns one entry per frame: { t, shown, received }.
 */
function play(pieces, { interval, frame = FRAME, tailMs = 600 }) {
  let text = '';
  const r = newReveal('', 0);
  const frames = [];
  let next = 0;
  let k = 0;
  let endedAt = Infinity;
  for (let t = 0; t <= endedAt + tailMs; t += frame) {
    while (k < pieces.length && next <= t) {
      text += pieces[k++];
      feedReveal(r, next);
      next += interval;
    }
    const ended = k >= pieces.length;
    if (ended && endedAt === Infinity) endedAt = t;
    revealStep(r, text, t, ended);
    frames.push({ t, shown: r.shown, received: text.length, text: text.slice(0, r.shown), ended });
  }
  return { frames, text, endedAt };
}

// ---------------------------------------------------------------------------------------------
// Pacing
// ---------------------------------------------------------------------------------------------

test('pace: nothing to show, or no time passed, shows nothing', () => {
  assert.equal(paceStep(0, FRAME), 0);
  assert.equal(paceStep(-3, FRAME), 0);
  assert.equal(paceStep(10, 0), 0);
});

test('pace: a small backlog is typed at the base speed', () => {
  near(paceStep(3, FRAME), PACE.FLOOR * FRAME / 1000, 1e-9);
  near(paceStep(3, 1000 / 120), PACE.FLOOR / 120, 1e-9);
});

test('pace: a large backlog is worked off like e^(-t/T), the same at 60 Hz and 120 Hz', () => {
  near(paceStep(600, FRAME), 600 * (1 - Math.exp(-FRAME / PACE.CATCH_UP_MS)), 1e-9);
  for (const hz of [30, 60, 120]) {
    let b = 1000;
    for (let i = 0; i < hz / 5; i++) b -= paceStep(b, 1000 / hz); // 200 ms
    near(b, 1000 / Math.E, 1e-6, `${hz} Hz:`);
  }
});

test('pace: a frame never shows more than there is, however late it comes', () => {
  assert.equal(paceStep(2, 1000), 2);
  assert.equal(paceStep(500, 60000), 500);
});

test('pace: the model’s own speed is the pace while the backlog is small', () => {
  near(paceStep(5, FRAME, 90), 90 * FRAME / 1000, 1e-9);
  // ... and a growing backlog takes over from it.
  assert.ok(paceStep(400, FRAME, 90) > 20);
});

test('pace: after the end, the rest arrives in a straight line by the deadline', () => {
  near(paceStep(100, 25, 0, 100), 25, 1e-9);
  // (With more time left than the usual pace needs, the usual pace stands.)
  near(paceStep(100, 25, 0, 5000), 100 * (1 - Math.exp(-25 / PACE.CATCH_UP_MS)), 1e-9);
  assert.equal(paceStep(100, 25, 0, 25), 100);
  assert.equal(paceStep(100, 25, 0, 0), 100);
  assert.equal(paceStep(100, 25, 0, -40), 100);
});

test('arrival rate: for a steady stream the average is the stream’s speed', () => {
  // 5 letters every 125 ms = 40 letters per second.
  let rate = 0;
  const seen = [];
  for (let t = 0; t < 6000; t += 5) {
    rate = arrivalRate(rate, t % 125 === 0 ? 5 : 0, 5);
    if (t >= 3000) seen.push(rate);
  }
  near(seen.reduce((a, b) => a + b, 0) / seen.length, 40, 0.5);
  assert.ok(Math.min(...seen) > 33 && Math.max(...seen) < 47, `ripple ${Math.min(...seen)}..${Math.max(...seen)}`);
  // It fades when nothing arrives.
  near(arrivalRate(40, 0, PACE.RATE_WINDOW_MS), 40 / Math.E, 1e-9);
});

test('a slow model (8 tokens a second): letters flow one by one, without pauses or bursts', () => {
  const words = 'the quick brown foxes jumps over a lazy dog and then walks slowly back home again '.repeat(4).match(/\S+\s/g);
  const { frames } = play(words, { interval: 125 });
  const steady = frames.filter((f) => f.t > 2000 && !f.ended);
  let longestWait = 0;
  let wait = 0;
  let biggestStep = 0;
  for (let i = 1; i < steady.length; i++) {
    const step = steady[i].shown - steady[i - 1].shown;
    biggestStep = Math.max(biggestStep, step);
    wait = step ? 0 : wait + 1;
    longestWait = Math.max(longestWait, wait);
  }
  assert.ok(biggestStep <= 2, `a frame showed ${biggestStep} letters at once`);
  assert.ok(longestWait <= 4, `nothing new for ${longestWait} frames in a row`);
  // The words come about 5 letters at a time: far more steps than words.
  const steps = steady.filter((f, i) => i && f.shown !== steady[i - 1].shown).length;
  assert.ok(steps > 3 * (steady.length * FRAME / 125), `${steps} steps`);
  // Never far behind: at most about one word.
  assert.ok(Math.max(...steady.map((f) => f.received - f.shown)) <= 12);
});

test('a fast model (150 tokens a second) is never more than a blink behind', () => {
  const words = 'the quick brown foxes jumps over a lazy dog and then walks slowly back home again '.repeat(40).match(/\S+\s/g);
  const perSecond = words.join('').length / (words.length / 150);
  const { frames } = play(words, { interval: 1000 / 150 });
  const steady = frames.filter((f) => f.t > 1000 && !f.ended);
  const worst = Math.max(...steady.map((f) => f.received - f.shown));
  const lagMs = worst / perSecond * 1000;
  assert.ok(lagMs <= PACE.CATCH_UP_MS + 2 * FRAME, `${Math.round(lagMs)} ms behind (${worst} letters at ${Math.round(perSecond)} letters/s)`);
  // And it still flows: every frame shows something, and no frame much more than its share.
  const steps = steady.slice(1).map((f, i) => f.shown - steady[i].shown);
  assert.ok(Math.min(...steps) >= 1, 'a frame showed nothing');
  assert.ok(Math.max(...steps) <= 3 * perSecond * FRAME / 1000, `a frame showed ${Math.max(...steps)} letters`);
});

test('when the reply ends, the rest is on screen within a quarter second, in several steps', () => {
  const { frames, endedAt, text } = play(['x'.repeat(300)], { interval: 10 });
  const after = frames.filter((f) => f.t >= endedAt);
  const doneAt = after.find((f) => f.shown === text.length).t;
  assert.ok(doneAt - endedAt <= PACE.FINISH_MS + FRAME, `took ${doneAt - endedAt} ms`);
  const steps = after.filter((f) => f.t <= doneAt).length;
  assert.ok(steps >= 8, `only ${steps} steps`);
});

test('more than SNAP_CHARS behind (a reply that came in one piece) is shown at once', () => {
  const text = 'word '.repeat(PACE.SNAP_CHARS / 5 + 10);
  const r = newReveal('', 0);
  feedReveal(r, 0);
  assert.equal(revealStep(r, text, FRAME), false);
  assert.equal(r.shown, text.length);
});

test('what is there when a reply is first seen is not typed out again', () => {
  const r = newReveal('Hello **wor', 0);
  assert.equal(r.shown, 11);
  assert.equal(revealStep(r, 'Hello **wor', 500), false);
  // New text is: one frame later only a letter or two of it is on screen.
  feedReveal(r, 1000);
  assert.equal(revealStep(r, 'Hello **world** and more', 1000 + FRAME), true);
  assert.ok(r.shown > 11 && r.shown < 16, `shown ${r.shown}`);
});

test('a pause in the stream does not turn into a burst afterwards', () => {
  const r = newReveal('', 0);
  let text = 'abcdefgh';
  feedReveal(r, 0);
  for (let t = FRAME; r.shown < text.length; t += FRAME) revealStep(r, text, t);
  text += ' ijklmnop';
  feedReveal(r, 5000); // five seconds later
  revealStep(r, text, 5000 + FRAME);
  assert.ok(r.shown - 8 <= 2, `${r.shown - 8} letters in the first frame after the pause`);
});

// ---------------------------------------------------------------------------------------------
// Units
// ---------------------------------------------------------------------------------------------

/** Every cut position when all of `text` has arrived and is shown as slowly as possible. */
function cuts(text, ended = true) {
  const r = newReveal('');
  const out = [];
  while (r.shown < text.length) {
    const before = r.shown;
    if (advance(r, text, r.shown + 1, ended)) break;
    assert.ok(r.shown > before, 'no progress');
    out.push(r.shown);
  }
  return out;
}
const pieces = (text, ended = true) => {
  let at = 0;
  return cuts(text, ended).map((c) => { const s = text.slice(at, c); at = c; return s; });
};

test('grapheme clusters stay whole (with Intl.Segmenter and with the fallback)', () => {
  const samples = ['👩‍💻', '🇫🇷', '👍🏽', 'e\u0301', '1️⃣', '🏴󠁧󠁢󠁥󠁮󠁧󠁿', '\r\n', '😀', '한', 'a'];
  for (const useSegmenter of [true, false]) {
    for (const s of samples) {
      assert.equal(clusterEnd(`${s}x`, 0, useSegmenter), s.length, `${JSON.stringify(s)} segmenter=${useSegmenter}`);
      assert.equal(clusterEnd(`ab${s}`, 2, useSegmenter), 2 + s.length);
    }
    assert.equal(clusterEnd('ab', 5, useSegmenter), 2);
  }
  assert.deepEqual(pieces('a👩‍💻b🇫🇷e\u0301!'), ['a', '👩‍💻', 'b', '🇫🇷', 'e\u0301', '!']);
});

test('no cut ever falls inside a grapheme cluster', () => {
  const seg = new Intl.Segmenter(undefined, { granularity: 'grapheme' });
  const text = `${DOC}\n\nFlags 🇩🇪🇯🇵, families 👨‍👩‍👧‍👦, tones 👋🏿, accents ñ and Z͑ͫ̓ͪ̂ͫ̽͏̴̙̤̞͉͚̯̞̠͍, keycaps 3️⃣.`;
  const bounds = new Set([...seg.segment(text)].map((s) => s.index));
  bounds.add(text.length);
  for (const c of cuts(text)) assert.ok(bounds.has(c), `cut at ${c}: ${JSON.stringify(text.slice(c - 4, c + 4))}`);
});

test('an emoji at the very end of what has arrived waits for what may still attach to it', () => {
  const r = newReveal('');
  assert.equal(advance(r, 'ok 👩', 99, false), true);
  assert.equal(r.shown, 3);
  assert.equal(advance(r, 'ok 👩‍💻 done', 99, false), false);
  assert.equal(r.shown, 'ok 👩‍💻 done'.length);
  // When the reply has ended, nothing is held back.
  const e = newReveal('');
  assert.equal(advance(e, 'ok 👩', 99, true), false);
  assert.equal(e.shown, 5);
});

test('markers appear together with the first character they apply to', () => {
  assert.deepEqual(pieces('a **bo** c').slice(0, 5), ['a', ' ', '**b', 'o', '**']);
  assert.deepEqual(pieces('## Title\n').slice(0, 2), ['## T', 'i']);
  assert.deepEqual(pieces('- item\n').slice(0, 2), ['- i', 't']);
  assert.deepEqual(pieces('12. item\n').slice(0, 2), ['12. i', 't']);
  assert.deepEqual(pieces('- [x] done\n').slice(0, 2), ['- [x] d', 'o']);
  assert.deepEqual(pieces('- **Bold**: x\n').slice(0, 2), ['- **B', 'o']);
  assert.deepEqual(pieces('> quote\n').slice(0, 2), ['> q', 'u']);
  assert.deepEqual(pieces('use `code` now').slice(4, 8), ['`c', 'o', 'd', 'e']);
  assert.deepEqual(pieces('a ~~del~~').slice(2, 4), ['~~d', 'e']);
  assert.deepEqual(pieces('snake_case'), ['s', 'n', 'a', 'k', 'e', '_c', 'a', 's', 'e']);
});

test('lines that only make sense whole appear whole', () => {
  assert.deepEqual(pieces('```python\nx = 1\n```\nafter'), ['```python\n', 'x', ' ', '=', ' ', '1', '\n', '```\n', 'a', 'f', 't', 'e', 'r']);
  assert.deepEqual(pieces('| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n\nx'), ['| a | b |\n|---|---|\n', '| 1 | 2 |\n', '| 3 | 4 |\n', '\n', 'x']);
  assert.deepEqual(pieces('a\n\n---\n\nb'), ['a', '\n', '\n', '---\n', '\n', 'b']);
  assert.deepEqual(pieces('$$\nx^2\n$$\n'), ['$$\n', 'x', '^', '2', '\n', '$$\n']);
  // A line with pipes that is not a table is ordinary text.
  assert.deepEqual(pieces('| not a table\nnext').slice(0, 3), ['|', ' ', 'n']);
});

test('nothing inside a code block is taken for Markdown', () => {
  const p = pieces('```\n**a** [b](c) $x$ `d`\n```\n');
  assert.deepEqual(p.slice(1, 7), ['*', '*', 'a', '*', '*', ' ']);
  // ... also when the reveal joins in the middle of it.
  const r = newReveal('```js\nlet a = 1');
  advance(r, '```js\nlet a = 1 **b', r.shown + 1, false);
  assert.equal(r.shown, '```js\nlet a = 1 '.length);
  const s = newReveal('let a = 1');
  advance(s, 'let a = 1 **b', s.shown + 2, false);
  assert.equal(s.shown, 'let a = 1 **b'.length);
});

test('a link: its text letter by letter, its address never', () => {
  assert.deepEqual(pieces('see [docs](https://example.com/a_(b)) now'), ['s', 'e', 'e', ' ', '[', 'd', 'o', 'c', 's', '](https://example.com/a_(b))', ' ', 'n', 'o', 'w']);
  assert.deepEqual(pieces('![alt](https://example.com/x.png)'), ['![', 'a', 'l', 't', '](https://example.com/x.png)']);
  // Brackets that are not a link appear in one piece.
  assert.deepEqual(pieces('as shown [1] here').slice(9, 11), ['[1]', ' ']);
  assert.deepEqual(pieces('a [b] (c)').slice(2, 3), ['[b]']);
  // The address is still arriving: wait in front of "]", with the link text on screen.
  const r = newReveal('');
  const partial = 'see [docs](https://exam';
  assert.equal(advance(r, partial, 99, false), true);
  assert.equal(partial.slice(0, r.shown), 'see [docs');
  assert.equal(visible(openHtml(partial.slice(0, r.shown))), 'see docs');
  const full = `${partial}ple.com) now`;
  assert.equal(advance(r, full, r.shown + 1, false), false);
  assert.equal(full.slice(0, r.shown), 'see [docs](https://example.com)');
  // The reply ended in the middle of it: everything is shown.
  const e = newReveal('');
  assert.equal(advance(e, partial, 99, true), false);
  assert.equal(e.shown, partial.length);
});

test('maths, entities, <br>, <links> and the start of a bare address appear whole', () => {
  assert.deepEqual(pieces('so $a^2 + b^2$ is').slice(3, 5), ['$a^2 + b^2$', ' ']);
  assert.deepEqual(pieces('so $$x + y$$ is').slice(3, 4), ['$$x + y$$']);
  assert.deepEqual(pieces('so \\(x + y\\) is').slice(3, 4), ['\\(x + y\\)']);
  assert.deepEqual(pieces('it costs $5 or $10').slice(9, 11), ['$', '5']);
  assert.deepEqual(pieces('a &amp; b &#39; c').filter((s) => s.length > 1), ['&amp;', '&#39;']);
  assert.deepEqual(pieces('AT&T'), ['A', 'T', '&', 'T']);
  assert.deepEqual(pieces('a<br>b <https://example.com> c').filter((s) => s.length > 1), ['<br>', '<https://example.com>']);
  assert.deepEqual(pieces('a < b'), ['a', ' ', '<', ' ', 'b']);
  assert.deepEqual(pieces('at https://example.com now').slice(3, 5), ['https://e', 'x']);
  assert.deepEqual(pieces('at http://example.com now').slice(3, 5), ['http://ex', 'a']);
  assert.deepEqual(pieces('an escaped \\* star').slice(11, 12), ['\\*']);
});

test('what is not all there yet is waited for, and only as long as it can still come', () => {
  const stopsAt = (text) => { const r = newReveal(''); advance(r, text, 9999, false); return text.slice(0, r.shown); };
  assert.equal(stopsAt('a **'), 'a ');
  assert.equal(stopsAt('a `'), 'a ');
  assert.equal(stopsAt('text\n```py'), 'text\n');
  assert.equal(stopsAt('text\n``'), 'text\n');
  assert.equal(stopsAt('text\n#'), 'text\n');
  assert.equal(stopsAt('text\n## '), 'text\n');
  assert.equal(stopsAt('text\n-'), 'text\n');
  assert.equal(stopsAt('text\n1.'), 'text\n');
  assert.equal(stopsAt('text\n- [x'), 'text\n');
  assert.equal(stopsAt('text\n| a | b'), 'text\n');
  assert.equal(stopsAt('text\n| a | b |\n|--'), 'text\n');
  assert.equal(stopsAt('text\n| a | b |\n|---|---|\n| 1 '), 'text\n| a | b |\n|---|---|\n');
  assert.equal(stopsAt('```\ncode\n``'), '```\ncode\n');
  assert.equal(stopsAt('so $a^2 + '), 'so ');
  assert.equal(stopsAt('a &am'), 'a ');
  assert.equal(stopsAt('a <https://exa'), 'a ');
  assert.equal(stopsAt('at http'), 'at ');
  assert.equal(stopsAt('a \\'), 'a ');
  // It can't come any more: carry on.
  assert.equal(stopsAt('so $HOME is where the heart is, as they say, and nobody ever closed that dollar sign at all'), 'so $HOME is where the heart is, as they say, and nobody ever closed that dollar sign at all');
  assert.equal(stopsAt('so $HOME is set\nnext'), 'so $HOME is set\nnext');
  assert.equal(stopsAt('text\n| a | b |\nplain'), 'text\n| a | b |\nplain');
  assert.equal(stopsAt('a [b](c\nd'), 'a [b](c\nd');
  assert.equal(stopsAt('at http is'), 'at http is');
  assert.equal(stopsAt('2 < 3'), '2 < 3');
});

test('whatever the text and however it arrives, a reply that has ended is shown in full', () => {
  let seed = 7;
  const rnd = (n) => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed % n; };
  const bits = ['**', '*', '_', '`', '```', '~~~', '[', ']', '(', ')', '|', '\n', '\n\n', '- ', '1. ', '# ', '> ', '$', '$$', '\\', '&', '<', 'http', 's://', ' ', 'word', 'x', '👩‍💻', '🇫🇷', '---', '[x] ', ';', '!', '\r\n', 'é'];
  for (let round = 0; round < 300; round++) {
    let text = '';
    const r = newReveal('');
    const n = 5 + rnd(60);
    let last = 0;
    for (let k = 0; k < n; k++) {
      text += bits[rnd(bits.length)];
      // Sometimes show as much as possible, sometimes a little, sometimes jump to the end.
      const how = rnd(5);
      if (how === 0) revealAll(r, text);
      else if (how < 3) advance(r, text, r.shown + 1 + rnd(4), false);
      else advance(r, text, text.length, false);
      assert.ok(r.shown >= last && r.shown <= text.length, `shown went from ${last} to ${r.shown} of ${text.length}`);
      last = r.shown;
    }
    let guard = 0;
    while (r.shown < text.length) {
      const before = r.shown;
      assert.equal(advance(r, text, r.shown + 1, true), false, `waited after the end in ${JSON.stringify(text)}`);
      assert.ok(r.shown > before && ++guard < 5000, `stuck at ${before} in ${JSON.stringify(text)}`);
    }
  }
});

test('played token by token, raw Markdown never shows (slow and fast)', () => {
  const linkUrl = 'github.com';
  for (const interval of [125, 1000 / 150]) {
    const { frames, text } = play(tokens(DOC), { interval });
    assert.equal(frames[frames.length - 1].shown, text.length);
    let last = -1;
    for (const f of frames) {
      assert.ok(f.shown >= last, 'the text on screen got shorter');
      if (f.shown === last) continue;
      last = f.shown;
      const html = openHtml(f.text);
      // (What is inside code is shown as it is written, markers and all.)
      const seen = visible(html.replace(/<pre>[\s\S]*?<\/pre>|<code[^>]*>[\s\S]*?<\/code>/g, ''));
      const where = `at ${f.shown} (interval ${Math.round(interval)} ms): ${JSON.stringify(f.text.slice(-40))} -> ${JSON.stringify(seen.slice(-60))}`;
      assert.ok(!/\*\*|~~|`/.test(seen), `emphasis or code markers ${where}`);
      assert.ok(!/\]\(|\[llama|\[x|\[ \]/.test(seen), `link or checkbox syntax ${where}`);
      assert.ok(!seen.includes(linkUrl), `the link's address ${where}`);
      assert.ok(!/\|/.test(seen) && !/:--/.test(seen), `table syntax ${where}`);
      assert.ok(!/^#|\n#/.test(seen) && !/(^|\n)- /.test(seen), `a heading or list marker ${where}`);
      assert.ok(!/\$a|\^2/.test(seen), `half a formula ${where}`);
      assert.ok(!/<https|&am$|&amp$/.test(seen), `half an autolink or entity ${where}`);
    }
    // The end result is the ordinary rendering.
    assert.equal(renderMarkdownBlocks(text).blocks.map((b) => b.html).join(''), renderMarkdown(text));
  }
});

test('reveals steps are small: letters, not words', () => {
  const { frames } = play(tokens(DOC), { interval: 50 });
  const steps = [];
  for (let i = 1; i < frames.length; i++) if (!frames[i].ended && frames[i].shown > frames[i - 1].shown) steps.push(frames[i].shown - frames[i - 1].shown);
  steps.sort((a, b) => a - b);
  const median = steps[steps.length >> 1];
  assert.ok(median <= 2, `the median step is ${median} characters`);
});

// ---------------------------------------------------------------------------------------------
// markdown.js: block by block, and "open"
// ---------------------------------------------------------------------------------------------

const TRICKY = [
  DOC,
  'para one\nstill one\n\n1. a\n\n2. b\n\n3. c\n\nafter the loose list\n',
  '1. a\n2. b\n\npara\n\n- x\n- y\n   continued\n\n  - nested\n\ntail',
  'title\n===\n\ntext\n| a | b |\n|---|---|\n| 1 | 2 |\nmore | pipes\n\nend',
  'a | b\n--- | ---\n1 | 2\n\n> quote\nlazy line\n\n> second quote\n\n# h\ntext right after\n- list right after\n```\ncode\n```\ntail',
  '```\nnever closed\n\nstill code\n',
  '$$\nx^2\n$$\n\ntext\n\n\\[\ny\n\\]\n\ndone',
  '- [ ] a\n- [x] b\n\n\n\nmany blank lines\n\n---\n***\n\n#\n\n#nothash\n',
  '1. step\n   ```bash\n   npm i\n   ```\n2. next\n\n10. ten\n\ntext\n2. two\n',
  'x\r\ny\r\n\r\nz\u0000\n',
  '> a\n>\n> b\n\n>> deep\n> > deeper\n\ntext\n-\n\n-\ntext\n',
];

test('renderMarkdownBlocks: the blocks joined are renderMarkdown', () => {
  for (const doc of TRICKY) {
    const src = normalizeMarkdown(doc);
    const { blocks } = renderMarkdownBlocks(src);
    assert.equal(blocks.map((b) => b.html).join(''), renderMarkdown(doc));
    assert.ok(blocks.every((b, k) => b.start >= 0 && (k === 0 || b.start > blocks[k - 1].start)));
  }
});

/** Draws a growing text the way the page does: settled blocks are kept, the rest is drawn again. */
function drawIncrementally(doc, stepOf, open) {
  const src = normalizeMarkdown(doc);
  const kept = [];
  let at = 0;
  for (let end = 0; ; end = Math.min(src.length, end + stepOf())) {
    const r = renderMarkdownBlocks(src.slice(at, end), { open });
    const html = kept.join('') + renderMarkdownBlocks(src.slice(at, end)).blocks.map((b) => b.html).join('');
    assert.equal(html, renderMarkdown(src.slice(0, end)), `after ${end} characters of ${JSON.stringify(doc.slice(0, 40))}`);
    if (r.settled) {
      for (const b of r.blocks.slice(0, r.settled)) kept.push(b.html);
      at += r.blocks[r.settled].start;
    }
    if (end >= src.length) break;
  }
  return kept.length;
}

test('renderMarkdownBlocks: settled blocks never change, whatever is added (every prefix)', () => {
  let kept = 0;
  for (const doc of TRICKY) {
    for (const open of [false, true]) kept += drawIncrementally(doc, () => 1, open);
  }
  assert.ok(kept > 50, `only ${kept} blocks ever settled`);
});

test('renderMarkdownBlocks: the same for random texts cut at random places', () => {
  let seed = 11;
  const rnd = (n) => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed % n; };
  const lines = ['text', 'more text here', '', '', '- item', '  - nested', '1. one', '2. two', '   indented', '> quote', '```', '~~~js', '| a | b |', '|---|---|',
    'a | b', '---', '===', '# head', '#', '$$', '\\[', '\\]', '    four spaces', '- [x] task', '-', '*', '***', '10) ten', '>', 'x | y | z', ':--|--:'];
  for (let round = 0; round < 400; round++) {
    let doc = '';
    for (let k = 0, n = 3 + rnd(25); k < n; k++) doc += `${lines[rnd(lines.length)]}\n`;
    if (rnd(2)) doc = doc.slice(0, -1);
    drawIncrementally(doc, () => 1 + rnd(7), rnd(2) === 1);
  }
});

test('open: what is being written at the very end is drawn as it will end up', () => {
  assert.equal(openHtml('This is **bol'), '<p>This is <strong>bol</strong></p>');
  assert.equal(openHtml('This is *ital'), '<p>This is <em>ital</em></p>');
  assert.equal(openHtml('a ***both'), '<p>a <em><strong>both</strong></em></p>');
  assert.equal(openHtml('a **b *c'), '<p>a <strong>b <em>c</em></strong></p>');
  assert.equal(openHtml('x ~~gone'), '<p>x <del>gone</del></p>');
  assert.equal(openHtml('use `npm ins'), '<p>use <code>npm ins</code></p>');
  assert.equal(openHtml('see [llama'), '<p>see <a>llama</a></p>');
  assert.equal(openHtml('see [llama.cpp](https://gith'), '<p>see <a>llama.cpp</a></p>');
  assert.equal(openHtml('- one\n- **Two'), '<ul><li>one</li><li><strong>Two</strong></li></ul>');
  assert.equal(openHtml('> quoted *wor'), '<blockquote><p>quoted <em>wor</em></p></blockquote>');
  assert.equal(openHtml('## A `hea'), '<h2>A <code>hea</code></h2>');
  assert.equal(openHtml('- [x] done **no'), renderMarkdown('- [x] done **no**'));
});

test('open: only the very end is treated that way, and plain renderMarkdown never is', () => {
  // A star in the middle of a word is not emphasis; neither is anything in a finished paragraph.
  assert.equal(openHtml('2*3 = 6'), '<p>2*3 = 6</p>');
  assert.equal(openHtml('a [1] b'), '<p>a [1] b</p>');
  assert.equal(openHtml('*Note: x\n\nnext'), '<p>*Note: x</p><p>next</p>');
  assert.equal(openHtml('*Note: x\n'), '<p><em>Note: x</em></p>');
  assert.equal(openHtml('*Note: x\n\n'), '<p>*Note: x</p>');
  assert.equal(openHtml('one **two** three'), renderMarkdown('one **two** three'));
  for (const s of ['This is **bol', 'use `npm ins', 'see [llama', 'see [llama.cpp](https://gith']) {
    assert.doesNotMatch(renderMarkdown(s), /<strong>|<code>|<a>/);
  }
  // A link without an address has no href at all (nothing to click, nothing unsafe).
  assert.doesNotMatch(openHtml('[x](javascript:alert(1)'), /href/);
  assert.doesNotMatch(openHtml('[<img src=x onerror=alert(1)>'), /<img/);
});

// ---- tools: a step waits behind the reveal (design 1.1, "Tools and the typewriter") -----------

test('a step waits behind the reveal of the text that arrived before it', () => {
  const text = 'Let me look that up so the answer is current.';
  const content = newReveal('', 0);
  const reasoning = newReveal('', 0);
  feedReveal(content, 0);
  // The step arrives when all of this text has arrived, but little of it is on screen.
  const gate = gateAt(text.length, 0);
  revealStep(content, text, FRAME);
  assert.ok(content.shown < text.length);
  assert.equal(gateOpen(gate, content, reasoning), false, 'the step is not shown before the text in front of it');
  let now = FRAME;
  while (revealStep(content, text, (now += FRAME), true)) { /* the reply ends: the rest is typed out */ }
  assert.equal(content.shown, text.length);
  assert.equal(gateOpen(gate, content, reasoning), true, 'once that text is on screen, so is the step');
});

test('a step also waits for the thinking before it, and a snapshot opens every gate', () => {
  const thinking = 'I should search for this.';
  const reasoning = newReveal('', 0);
  feedReveal(reasoning, 0);
  const gate = gateAt(0, thinking.length);
  revealStep(reasoning, thinking, FRAME);
  assert.equal(gateOpen(gate, null, reasoning), false);
  revealAll(reasoning, thinking);
  assert.equal(gateOpen(gate, null, reasoning), true);
  // No gate (a step from a snapshot or a finished reply) or no reveal running: shown at once.
  assert.equal(gateOpen(undefined, null, null), true);
  assert.equal(gateOpen(gateAt(500, 500), null, null), true);
  assert.deepEqual(gateAt(-3, 2.7), { content: 0, reasoning: 2 });
});
