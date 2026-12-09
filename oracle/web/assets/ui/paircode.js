// The pairing code as it is typed ("ABCD-EFGH"): formatting, and where the caret belongs after an
// edit. No DOM in here, so tests/web/paircode.test.mjs can run it in Node.

export function formatCode(raw) {
  const clean = String(raw || '').toUpperCase().replace(/[^A-Z0-9]/g, '').slice(0, 8);
  return clean.length > 4 ? `${clean.slice(0, 4)}-${clean.slice(4)}` : clean;
}

/** Where the caret belongs in a formatted code so that `count` of its characters are before it. */
export function caretAfter(formatted, count) {
  if (count <= 0) return 0;
  let seen = 0;
  for (let i = 0; i < formatted.length; i++) {
    if (formatted[i] !== '-' && ++seen === count) {
      // After the 4th character the dash follows at once: typing goes on behind it.
      return formatted[i + 1] === '-' ? i + 2 : i + 1;
    }
  }
  return formatted.length;
}

/**
 * What the code field should show after an edit: {value, caret}.
 *
 * `typed` is the field as the browser left it and `caret` the caret in it. Reformatting (capitals,
 * the dash) rewrites the field; the caret stays after the same character of the code, so a
 * correction in the middle doesn't jump to the end.
 *
 * `before` is the field before the edit and `deleted` says which key removed something:
 * 'backward' (Backspace) or 'forward' (Delete). When that key took only the dash, formatting would
 * put the dash straight back and the key would seem dead; it takes the character on the other
 * side of the dash instead, which is what the key was aimed at.
 */
export function editCode(typed, caret, { before = '', deleted = '' } = {}) {
  let raw = String(typed || '');
  let pos = Math.max(0, Math.min(caret ?? raw.length, raw.length));
  if (deleted && before[pos] === '-' && raw === before.slice(0, pos) + before.slice(pos + 1)) {
    if (deleted === 'backward' && pos > 0) {
      raw = raw.slice(0, pos - 1) + raw.slice(pos);
      pos -= 1;
    } else if (deleted === 'forward') {
      raw = raw.slice(0, pos) + raw.slice(pos + 1);
    }
  }
  const value = formatCode(raw);
  if (value === raw) return { value, caret: pos };
  return { value, caret: caretAfter(value, formatCode(raw.slice(0, pos)).replace('-', '').length) };
}
