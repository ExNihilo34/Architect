// The letter-by-letter reveal of a reply while it is being written: how fast (paceStep) and where
// the text may be cut (the "units" further down). No DOM in here; ui/chat.js draws, and
// tests/web/typewriter.test.mjs tests it. The iPhone app has the same in Support/Typewriter.swift.
//
// Pacing. Let b be the backlog (letters received but not on screen yet), a the model's own speed
// (letters per second, smoothed) and T = CATCH_UP_MS. Letters are shown at the rate
//
//     r = max(FLOOR, a, b / T)
//
// * b / T alone makes the backlog fall like e^(-t/T): what arrives is on screen about T later,
//   and a model that writes a letters per second is followed at most a * T letters behind, which
//   is T = 0.2 s of its writing however fast it is. Taken exactly over a frame of dt, this term
//   shows b * (1 - e^(-dt/T)) letters, so 60 Hz and 120 Hz screens draw the same curve and a late
//   frame never shows more than there is.
// * a keeps the pace even for a slow model. Its tokens come one at a time, so b is small and
//   b / T < a: each token's letters are spread over the time until the next token instead of
//   popping in and waiting. a is a low-pass filter of what arrives,
//   a <- a * e^(-dt/W) + arrived / W with W = RATE_WINDOW_MS; for a steady stream its average is
//   exactly the stream's speed.
// * FLOOR finishes what is left at a typing pace (33 ms a letter) when the model pauses, and types
//   the tokens of a model slower than that one after the other.
// * When the reply has ended, the rest has to be on screen FINISH_MS later: the rate is at least
//   b / (time left), a straight line to that moment.
// The fraction of a letter that is left over is carried to the next frame.

export const PACE = Object.freeze({
  FLOOR: 30, // letters per second
  CATCH_UP_MS: 200,
  RATE_WINDOW_MS: 600,
  FINISH_MS: 250,
  // More than this many letters behind (a reply that arrived in one piece): shown at once.
  SNAP_CHARS: 2000,
  // A frame this late (a background tab, a window that was covered): shown at once, not replayed.
  STALL_MS: 400,
  // A frame counts as at most this long, so one slow frame doesn't show a burst.
  MAX_FRAME_MS: 100,
});

/**
 * How many letters to show in a frame (a fraction is fine: the caller carries it over).
 * backlog: letters received but not shown; dtMs: time since the last frame; rate: the model's
 * speed in letters per second (arrivalRate); finishMs: when the reply has ended, the time left for
 * the rest, counted from the last frame (Infinity while the reply is still being written).
 */
export function paceStep(backlog, dtMs, rate = 0, finishMs = Infinity) {
  if (!(backlog > 0) || !(dtMs > 0)) return 0;
  if (finishMs <= dtMs) return backlog;
  const steady = Math.max(PACE.FLOOR, rate) * dtMs / 1000;
  const catchUp = backlog * (1 - Math.exp(-dtMs / PACE.CATCH_UP_MS));
  const finish = Number.isFinite(finishMs) ? backlog * dtMs / finishMs : 0;
  return Math.min(backlog, Math.max(steady, catchUp, finish));
}

/** The model's speed in letters per second: the old value, dtMs later, after `arrived` more letters. */
export function arrivalRate(rate, arrived, dtMs) {
  return rate * Math.exp(-Math.max(0, dtMs) / PACE.RATE_WINDOW_MS) + arrived * 1000 / PACE.RATE_WINDOW_MS;
}

// ---------------------------------------------------------------------------------------------
// Things that wait behind the reveal: a tool step
// ---------------------------------------------------------------------------------------------
//
// Things appear in the order they happened (design 1.1, "Tools and the typewriter"). A step line
// is not typed, it appears at once, but only when the text and thinking that arrived before it
// are on screen: a gate holds how long the two texts were when the step arrived.

/** The gate of something that arrived when the reply's text and thinking had these lengths. */
export function gateAt(contentLength, reasoningLength) {
  return { content: Math.max(0, contentLength | 0), reasoning: Math.max(0, reasoningLength | 0) };
}

/** Is everything that arrived before the gate on screen? (content and reasoning: the two reveals.) */
export function gateOpen(gate, content, reasoning) {
  return !gate || ((content?.shown ?? Infinity) >= gate.content && (reasoning?.shown ?? Infinity) >= gate.reasoning);
}

// ---------------------------------------------------------------------------------------------
// Units: where the text may be cut
// ---------------------------------------------------------------------------------------------
//
// The text on screen is always the first `shown` characters of the reply's Markdown source, drawn
// by markdown.js in its "open" mode (which already shows "**bol" as bold and "[link te" as link
// text). The cut never falls inside a unit:
// * a grapheme cluster (what a reader sees as one character: an emoji with its modifiers, a
//   letter with its accents, a flag);
// * markers together with the first character they apply to ("## T", "- [x] T", "**b", "`c"), so
//   a bare marker is never drawn as text first;
// * a line that only makes sense whole: a code fence ("```python"), a table row, a table's first
//   two lines, a rule;
// * what a link hides: "](https://…)" appears in one step when the link text is complete;
//   brackets that are not a link ("[1]") appear whole;
// * maths ($…$, $$…$$, \(…\), \[…\]), an HTML entity, "<br>", "<https://…>", and the start of a
//   bare address up to where it becomes a link.
// When a unit isn't all there yet, the reveal waits in front of it (the letters before it are on
// screen) until the rest arrives, the reply ends, or it is clear that it won't come. These rules
// only decide when a character appears, never whether: a reply that has ended is shown in full.

const BOL = 0; // at the start of a line that hasn't been looked at yet
const TEXT = 1; // inside a line of ordinary text
const PLAIN = 2; // inside a line of a code or maths block: nothing in it is Markdown

const LEAD_RE = /^[ \t]*(?:>[ \t]?)*[ \t]*/; // indentation and quote markers
const FENCE_RE = /^(`{3,}|~{3,})(.*)$/;
const FENCE_END_RE = /^(`{3,}|~{3,}|\$\$|\\\])[ \t]*$/;
const MATH_OPEN_RE = /^(\$\$|\\\[)[ \t]*$/;
const HEADING_RE = /^#{1,6}(?=[ \t]|$)[ \t]*/;
const RULE_RE = /^(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$/;
const RULE_START_RE = /^([-*_])(?:[ \t]*\1)*[ \t]*$/;
const LIST_RE = /^(?:[-*+]|\d{1,9}[.)])(?:[ \t]+|$)(?:\[[ xX]\](?:[ \t]+|$))?/;
const LIST_START_RE = /^(?:[-*+]|\d{1,9}[.)]?)$/;
const TASK_START_RE = /^\[[ xX]?\]?$/;
const TABLE_DELIM_RE = /^\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$/;
const TABLE_DELIM_START_RE = /^[ \t|:-]*$/;
const ENTITY_RE = /^&(?:[a-zA-Z][a-zA-Z0-9]{1,31}|#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6});/;
const ENTITY_START_RE = /^&(?:[a-zA-Z][a-zA-Z0-9]*|#[0-9]*|#[xX][0-9a-fA-F]*)?$/;
const ANGLE_RE = /^<(?:br\s*\/?|(?:https?:\/\/|mailto:)[^\s<>]+|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+)>/i;
const ANGLE_START_RE = /^<(?:b|br[\s/]*|h|ht|htt|https?|https?:|https?:\/|https?:\/\/[^\s<>]*|m|ma|mai|mail|mailt|mailto|mailto:[^\s<>]*)?$/i;
const URL_HEAD_RE = /^(?:https:\/\/[^\s<>]|http:\/\/[^\s<>]{2})/i; // nine characters: from there markdown.js links it
const URL_START_RE = /^h(?:t(?:t(?:p(?:s?(?::(?:\/(?:\/[^\s<>]?)?)?)?)?)?)?)?$/i;
// A cluster at the very end of what has arrived that may still grow: an emoji waiting for its
// modifier or its other half, half a flag, half a surrogate pair.
const OPEN_CLUSTER_RE = /[\p{Extended_Pictographic}‍\u{1F1E6}-\u{1F1FF}]|[\uD800-\uDBFF]$/u;
// Without Intl.Segmenter: a code point with the marks, modifiers and joined code points after it.
const CLUSTER_RE = /^(?:\r\n|[\u{1F1E6}-\u{1F1FF}]{2}|[\s\S](?:[\p{M}\u{FE0F}\u{200C}\u{1F3FB}-\u{1F3FF}\u{E0020}-\u{E007F}\u{20E3}]|\u{200D}[\s\S])*)/u;

let segmenter = null;
try {
  if (typeof Intl !== 'undefined' && Intl.Segmenter) segmenter = new Intl.Segmenter(undefined, { granularity: 'grapheme' });
} catch { /* the fallback below */ }

/** The end of the grapheme cluster that starts at i. useSegmenter is for the tests. */
export function clusterEnd(text, i, useSegmenter = true) {
  if (i >= text.length) return text.length;
  const c = text.charCodeAt(i);
  const d = text.charCodeAt(i + 1);
  // Plain ASCII with nothing after it that attaches to it: the usual case, and a fast one.
  if (c < 0x80 && !(d >= 0x300) && !(c === 13 && d === 10)) return i + 1;
  for (let size = 64; ; size *= 4) {
    const win = text.slice(i, i + size);
    let n = 1;
    if (segmenter && useSegmenter) n = segmenter.segment(win).containing(0).segment.length;
    else n = (CLUSTER_RE.exec(win) || [win[0]])[0].length;
    // A cluster that fills the window may go on after it: look again with a wider one.
    if (n < win.length || i + size >= text.length) return i + n;
  }
}

/**
 * A reveal: how much of a text is on screen and what the pacing needs to remember. Starts with
 * all of `text` shown (what is there when a reply is first seen isn't typed out again).
 */
export function newReveal(text = '', now = 0) {
  const r = {
    shown: 0, // characters (UTF-16 units) of the text that are on screen
    mode: BOL, fence: '', table: false, code: 0, link: false, // where `shown` is, for the units
    carry: 0, rate: 0, seen: 0, rateAt: now, last: now, deadline: 0, resting: true, // pacing
  };
  revealAll(r, text);
  r.seen = text.length;
  return r;
}

/** Text arrived at `now`: a reveal that had nothing left to show starts its clock again. */
export function feedReveal(r, now) {
  if (!r.resting) return;
  r.resting = false;
  r.last = now;
}

/**
 * One frame: shows more of `text` (which only ever grows by having text added at its end; for any
 * other change make a new reveal). ended: the reply is complete, nothing more will be added.
 * Returns true while there is more to show without waiting for new text (ask for another frame).
 */
export function revealStep(r, text, now, ended = false) {
  const len = text.length;
  r.rate = arrivalRate(r.rate, Math.max(0, len - r.seen), now - r.rateAt);
  r.rateAt = now;
  r.seen = len;
  if (r.shown > len) r.shown = len;
  const backlog = len - r.shown;
  if (backlog > PACE.SNAP_CHARS) revealAll(r, text);
  if (r.shown >= len) return rest(r);
  let dt = Math.min(PACE.MAX_FRAME_MS, Math.max(0, now - r.last));
  if (r.resting) dt = Math.min(dt, 1000 / 60);
  r.resting = false;
  r.last = now;
  if (!ended) r.deadline = 0;
  else if (!r.deadline) r.deadline = now + PACE.FINISH_MS;
  const budget = r.carry + paceStep(backlog, dt, r.rate, ended ? r.deadline - now + dt : Infinity);
  const whole = Math.floor(budget);
  if (whole < 1) {
    r.carry = budget;
    return true;
  }
  const from = r.shown;
  const waiting = advance(r, text, from + whole, ended);
  // A unit longer than the budget is not owed back, and nothing is saved up while waiting.
  r.carry = !waiting && r.shown - from === whole ? budget - whole : 0;
  return r.shown >= len || waiting ? rest(r) : true;
}

function rest(r) {
  r.resting = true;
  r.carry = 0;
  return false;
}

/** Show everything at once. */
export function revealAll(r, text) {
  const len = text.length;
  r.carry = 0;
  if (r.shown >= len) {
    r.shown = len;
    return;
  }
  // The lines in between only matter for what they change for the lines after them (a code block
  // that opens, a table); the last line is gone through unit by unit to end up in the right state.
  let p = r.shown;
  if (r.mode !== BOL) p = text.indexOf('\n', p) + 1; // the rest of the line `shown` is in
  if (p > 0 || r.mode === BOL) {
    for (let eol = text.indexOf('\n', p); eol >= 0; eol = text.indexOf('\n', p)) {
      passLine(r, text.slice(p, eol));
      p = eol + 1;
    }
    r.shown = p;
    r.mode = BOL;
    r.code = 0;
    r.link = false;
  }
  advance(r, text, len, true);
  r.shown = len;
}

/**
 * Moves r.shown forward to `want`, or just past it to the end of the unit `want` falls in. Returns
 * true when it stopped earlier to wait for more text. (revealStep is the way to use it; exported
 * for the tests.)
 */
export function advance(r, text, want, ended) {
  const len = text.length;
  while (r.shown < want && r.shown < len) {
    let end;
    if (r.mode === BOL) end = lineUnit(r, text, ended);
    else if (r.mode === PLAIN) end = plainUnit(r, text, r.shown, ended);
    else end = inlineUnit(r, text, r.shown, ended);
    if (end < 0) return true;
    r.shown = Math.min(len, Math.max(end, r.shown + 1));
  }
  return false;
}

const fenceCloses = (fence, run) => (fence === '$$' || fence === '\\['
  ? run === (fence === '$$' ? '$$' : '\\]')
  : run[0] === fence[0] && run.length >= fence.length);

function fenceOpens(rest) {
  const m = FENCE_RE.exec(rest);
  return m && !(m[1][0] === '`' && m[2].includes('`')) ? m[1] : '';
}

/** A whole line is skipped: what it changes for the lines after it. */
function passLine(r, line) {
  const rest = line.replace(/\r$/, '').replace(LEAD_RE, '');
  if (r.fence) {
    const m = FENCE_END_RE.exec(rest);
    if (m && fenceCloses(r.fence, m[1])) r.fence = '';
    return;
  }
  const maths = MATH_OPEN_RE.exec(rest);
  r.fence = fenceOpens(rest) || (maths ? maths[1] : '');
  r.table = !r.fence && rest[0] === '|';
}

/** The unit at the start of a line (r.shown is there). Returns its end, or -1 to wait for more text. */
function lineUnit(r, text, ended) {
  const len = text.length;
  const p = r.shown;
  let eol = text.indexOf('\n', p);
  const whole = eol >= 0 || ended; // the line is all there
  if (eol < 0) eol = len;
  const next = Math.min(len, eol + 1);
  const line = text.slice(p, eol).replace(/\r$/, '');
  const lead = LEAD_RE.exec(line)[0].length;
  const rest = line.slice(lead);
  const q = p + lead;
  const inText = (from) => {
    if (from >= eol && !whole) return -1;
    r.mode = TEXT;
    const end = from >= eol ? from : inlineUnit(r, text, from, ended);
    if (end < 0) r.mode = BOL;
    return end;
  };

  if (r.fence) {
    const m = FENCE_END_RE.exec(rest);
    if (m && fenceCloses(r.fence, m[1])) {
      if (!whole) return -1;
      r.fence = '';
      return next;
    }
    // Nothing of the line yet but (part of) what could close the block: wait and see.
    if (!whole && /^[`~$\\\]]*$/.test(rest)) return -1;
    r.mode = PLAIN;
    return plainUnit(r, text, p, ended);
  }
  if (rest === '') {
    if (!whole) return -1;
    r.code = 0;
    r.link = false;
    r.table = false;
    return next;
  }
  const maths = MATH_OPEN_RE.exec(rest);
  const fence = fenceOpens(rest) || (maths ? maths[1] : '');
  if (fence) {
    if (!whole) return -1;
    r.fence = fence;
    r.code = 0;
    r.table = false;
    return next;
  }
  if (!whole && /^(?:`{1,2}|~{1,2})$/.test(rest)) return -1; // may become a fence
  if (rest[0] === '|') {
    if (!whole) return line.length > 2000 ? inText(q) : -1;
    if (r.table) return next; // one more row
    // The first line of a table is only a table with the line under it: show the two together.
    if (eol < len) {
      let eol2 = text.indexOf('\n', next);
      const whole2 = eol2 >= 0 || ended;
      if (eol2 < 0) eol2 = len;
      const under = text.slice(next, eol2).replace(/\r$/, '').replace(LEAD_RE, '');
      if (whole2 && under.includes('-') && TABLE_DELIM_RE.test(under)) {
        r.table = true;
        return Math.min(len, eol2 + 1);
      }
      if (!whole2 && TABLE_DELIM_START_RE.test(under)) return -1;
    }
    return inText(q);
  }
  r.table = false;
  const heading = HEADING_RE.exec(rest);
  if (heading) {
    if (heading[0].length >= rest.length) return whole ? next : -1;
    return inText(q + heading[0].length);
  }
  if (RULE_RE.test(rest)) return whole ? next : -1;
  if (!whole && RULE_START_RE.test(rest)) return -1;
  const item = LIST_RE.exec(rest);
  if (item) {
    if (item[0].length >= rest.length) return whole ? next : -1;
    if (!whole && TASK_START_RE.test(rest.slice(item[0].length))) return -1; // "- [x" may become a checkbox
    return inText(q + item[0].length);
  }
  if (!whole && LIST_START_RE.test(rest)) return -1; // "1" may become "1. "
  return inText(q);
}

/** A unit inside a code or maths block: one character. */
function plainUnit(r, text, q, ended) {
  if (text[q] === '\n') {
    r.mode = BOL;
    return q + 1;
  }
  return cluster(text, q, ended);
}

function cluster(text, q, ended) {
  const end = clusterEnd(text, q);
  if (end >= text.length && !ended && OPEN_CLUSTER_RE.test(text.slice(q, end))) return -1;
  return end;
}

/**
 * Looks for `closer` after `from`, within `max` characters and the same paragraph. Returns the
 * index after it, 0 when it isn't there and won't come, -1 when it may still arrive.
 */
function closeWithin(text, closer, from, max, ended) {
  const stop = Math.min(text.length, from + max);
  const k = text.indexOf(closer, from);
  const para = text.indexOf('\n\n', from);
  if (k > from && k < stop && (para < 0 || k < para)) return k + closer.length;
  return ended || stop < text.length || para >= 0 ? 0 : -1;
}

/** text[open] is the "(" after a link's "]". The index after its ")", 0 for "not a link", -1 for "may still arrive". */
function linkEnd(text, open, ended) {
  const stop = Math.min(text.length, open + 2000);
  let depth = 0;
  for (let k = open + 1; k < stop; k++) {
    const c = text[k];
    if (c === '\\') k++;
    else if (c === '\n') return 0;
    else if (c === '(') depth++;
    else if (c === ')') {
      if (depth === 0) return k + 1;
      depth--;
    }
  }
  return ended || stop < text.length ? 0 : -1;
}

/** text[q] is "$" before something that isn't a space or a digit. As closeWithin, for $…$ on one line. */
function mathEnd(text, q, ended) {
  const stop = Math.min(text.length, q + 80);
  for (let k = q + 2; k < stop; k++) {
    const c = text[k];
    if (c === '\n') return 0;
    if (c !== '$' || /\s/.test(text[k - 1]) || text[k - 1] === '\\') continue;
    if (k + 1 >= text.length && !ended) return -1; // "$5" may follow: a price, not the end
    if (!/\d/.test(text[k + 1] || '')) return k + 1;
  }
  return ended || stop < text.length ? 0 : -1;
}

/** The unit at q inside a line of text. Returns its end, or -1 to wait for more text. */
function inlineUnit(r, text, q, ended) {
  const len = text.length;
  const ch = text[q];
  if (ch === '\n') {
    r.mode = BOL;
    r.link = false;
    return q + 1;
  }
  if (ch === '`') {
    let run = 1;
    while (text[q + run] === '`') run++;
    if (r.code) {
      if (run === r.code) r.code = 0;
      return q + run;
    }
    if (q + run >= len) return ended ? len : -1;
    r.code = run;
    return text[q + run] === '\n' ? q + run : clusterEnd(text, q + run);
  }
  if (r.code) return cluster(text, q, ended); // inside `code`: nothing is Markdown
  if (ch === '\\') {
    const n = text[q + 1];
    if (n === undefined) return ended ? len : -1;
    if (n === '(' || n === '[') {
      const end = closeWithin(text, n === '(' ? '\\)' : '\\]', q + 2, 400, ended);
      if (end) return end;
    }
    if (n === '\n') r.mode = BOL;
    return n === '\n' ? q + 2 : clusterEnd(text, q + 1);
  }
  if (ch === '*' || ch === '_' || ch === '~') {
    let run = 1;
    while (text[q + run] === ch) run++;
    if (q + run >= len) return ended ? len : -1;
    // With what they apply to, so "**" alone is never drawn (closing markers change nothing on screen).
    return /\s/.test(text[q + run]) ? q + run : inlineUnit(r, text, q + run, ended);
  }
  if (ch === '!' && text[q + 1] === '[') return inlineUnit(r, text, q + 1, ended);
  if (ch === '[') {
    const stop = Math.min(len, q + 1000);
    let depth = 0;
    let j = q;
    for (; j < stop; j++) {
      const c = text[j];
      if (c === '\\') j++;
      else if (c === '\n') break;
      else if (c === '[') depth++;
      else if (c === ']' && --depth === 0) break;
    }
    j = Math.min(j, stop);
    if (j < stop && text[j] === ']') {
      const end = text[j + 1] === '(' ? linkEnd(text, j + 1, ended) : 0;
      // "[1]", "[see below]": not a link, so it appears in one piece with its brackets.
      if (j + 1 < len ? end === 0 : ended) return j + 1;
    } else if (j < len || ended) {
      return Math.max(j, q + 1); // never closed on this line: not a link either
    }
    // A link, or it may become one: its text is shown letter by letter (markdown.js draws it as link text).
    r.link = true;
    return q + 1;
  }
  if (ch === ']' && r.link) {
    if (q + 1 >= len && !ended) return -1; // is "(" next?
    const end = text[q + 1] === '(' ? linkEnd(text, q + 1, ended) : 0;
    if (end < 0) return -1; // the address is still arriving: it is never shown, so wait here
    r.link = false;
    return end || q + 1;
  }
  if (ch === '$') {
    const n = text[q + 1];
    if (n === undefined) return ended ? len : -1;
    const end = n === '$' ? closeWithin(text, '$$', q + 2, 400, ended) : /[\s\d]/.test(n) ? 0 : mathEnd(text, q, ended);
    return end || (n === '$' ? q + 2 : q + 1);
  }
  if (ch === '&') {
    const m = ENTITY_RE.exec(text.slice(q, q + 40));
    if (m) return q + m[0].length;
    return !ended && len - q < 40 && ENTITY_START_RE.test(text.slice(q)) ? -1 : q + 1;
  }
  if (ch === '<') {
    const m = ANGLE_RE.exec(text.slice(q, q + 300));
    if (m) return q + m[0].length;
    return !ended && len - q < 300 && ANGLE_START_RE.test(text.slice(q)) ? -1 : q + 1;
  }
  if ((ch === 'h' || ch === 'H') && (q === 0 || /[\s*_~('"]/.test(text[q - 1]))) {
    const m = URL_HEAD_RE.exec(text.slice(q, q + 9));
    if (m) return q + m[0].length;
    if (!ended && len - q >= 4 && len - q < 9 && URL_START_RE.test(text.slice(q))) return -1;
  }
  return cluster(text, q, ended);
}
