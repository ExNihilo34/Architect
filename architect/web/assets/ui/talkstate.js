// Voice conversations (Architect 2.2), the parts without a page, a microphone or a speaker, so
// tests/web can import them: what the conversation button should do (from Status.voice and
// Status.speech), cutting a reply into the sentences Architect says one after another while it is
// still being written, and hearing when the person has started and finished talking.

export const T = Object.freeze({
  talk: 'Talk with Architect',
  talkTip: 'Voice conversation',
  setupTitle: 'Set up voice conversations?',
  setupMessage: (parts) => `To talk with Architect, your PC downloads ${parts} once. Everything you say and everything Architect says stays on your PC.`,
  setupConfirm: 'Download',
  installing: (p) => `Getting voice conversations ready… ${Math.round((p || 0) * 100)}%`,
  ready: 'Voice conversations are ready. Press the sound-wave button and talk.',
  off: 'Voice conversations are switched off. Switch them on in Settings → Voice.',
  starting: 'Starting…',
  listening: 'Listening',
  listeningHint: 'Talk whenever you like. Pause when you’re done.',
  holdHint: 'Hold the button (or Space) while you talk.',
  hold: 'Hold to talk',
  hearing: 'Listening…',
  writing: 'Writing it down…',
  thinking: 'Thinking…',
  speaking: 'Speaking',
  speakingHint: 'Talk or tap to interrupt.',
  paused: 'Paused',
  pausedHint: 'The microphone is off.',
  noModel: 'Choose a model first.',
  end: 'End conversation',
  mute: 'Pause the microphone',
  unmute: 'Turn the microphone back on',
  interrupt: 'Stop speaking',
  readAloud: 'Read aloud',
  stopReading: 'Stop reading',
  voiceMissing: 'Architect’s voice needs a one-time download first. Start it from Settings → Voice.',
  notHeard: 'Architect didn’t catch that. Try again.',
  tapHint: 'Tap the circle to interrupt.',
  holdInterrupt: 'Hold the button to interrupt and talk.',
  holdLonger: 'Hold the button down the whole time you talk.',
  sendNow: 'Send now',
  unavailable: 'Voice conversations aren’t available on this PC.',
  readSetupTitle: 'Hear replies read aloud?',
  readSetupMessage: (mb) => `Architect’s voice is a one-time download to your PC${mb ? ` of about ${mb} MB` : ''}. It speaks on your PC; nothing leaves it.`,
  readInstalling: (p) => `Getting Architect’s voice ready… ${Math.round((p || 0) * 100)}%`,
  nothingToRead: 'There is nothing to read aloud in this reply.',
});

/** Does this PC have voice conversations at all, and is the button wanted? */
export function talkShown(status) {
  if (!Array.isArray(status?.features) || !status.features.includes('talk')) return false;
  const s = status.speech;
  const v = status.voice;
  if (!s || !v) return false;
  return s.enabled !== false && s.state !== 'unavailable' && v.enabled !== false && v.state !== 'unavailable';
}

/**
 * What a press of the conversation button does: "talk", "setup" (ask, then download what is
 * missing), "wait" (a download is running), "off" or "unavailable".
 */
export function talkAction(status) {
  if (!Array.isArray(status?.features) || !status.features.includes('talk') || !status.speech || !status.voice) return 'unavailable';
  const s = status.speech;
  const v = status.voice;
  if (s.enabled === false || v.enabled === false) return 'off';
  if (s.state === 'unavailable' || v.state === 'unavailable') return 'unavailable';
  if (s.state === 'ready' && v.state === 'ready') return 'talk';
  if (s.state === 'installing' || v.state === 'installing') return 'wait';
  return 'setup';
}

/** Is "Read aloud" offered on replies (Architect's voice is there, or can be downloaded)? */
export function readAloudShown(status) {
  if (!Array.isArray(status?.features) || !status.features.includes('talk')) return false;
  const s = status.speech;
  return !!s && s.enabled !== false && s.state !== 'unavailable';
}

/** What "Read aloud" does: "speak", "setup", "wait", "off" or "unavailable". */
export function speechAction(status) {
  if (!Array.isArray(status?.features) || !status.features.includes('talk') || !status.speech) return 'unavailable';
  const s = status.speech;
  if (s.enabled === false) return 'off';
  if (s.state === 'unavailable') return 'unavailable';
  if (s.state === 'ready') return 'speak';
  if (s.state === 'installing') return 'wait';
  return 'setup';
}

/** The downloads a conversation still needs: [{what: "voice"|"speech", mb}]. */
export function missingParts(status) {
  const out = [];
  const v = status?.voice || {};
  const s = status?.speech || {};
  if (v.state !== 'ready' && v.state !== 'installing') out.push({ what: 'voice', mb: v.downloadMB || 0 });
  if (s.state !== 'ready' && s.state !== 'installing') out.push({ what: 'speech', mb: s.downloadMB || 0 });
  return out;
}

/** "voice typing (about 1.2 GB) and Architect's voice (about 334 MB)" */
export function partsText(parts) {
  const name = { voice: 'voice typing', speech: 'Architect’s voice' };
  const mb = (n) => (n >= 1000 ? `${(n / 1024).toFixed(1)} GB` : `${Math.max(1, Math.round(n))} MB`);
  const items = parts.map((p) => (p.mb ? `${name[p.what]} (about ${mb(p.mb)})` : name[p.what]));
  return items.length > 1 ? `${items.slice(0, -1).join(', ')} and ${items[items.length - 1]}` : items[0] || '';
}

/** Progress 0..1 of the downloads that are running (both count). */
export function installProgress(status) {
  const parts = [status?.voice, status?.speech].filter((x) => x && x.state === 'installing');
  if (!parts.length) return 0;
  return parts.reduce((n, x) => n + (x.progress || 0), 0) / parts.length;
}

// ---- what is said -----------------------------------------------------------------------------

const ABBREVIATIONS = new Set(['mr', 'mrs', 'ms', 'dr', 'st', 'vs', 'etc', 'e.g', 'i.e', 'no', 'fig', 'approx', 'jr', 'sr', 'prof', 'mt']);
const CLOSERS = '"”’\')]*_';
const MAX_SENTENCE = 360; // a sentence that never ends is cut at a comma or a space before this

/**
 * Text without its code: closed ``` blocks become a paragraph break; an open one (still being
 * written) ends the text there. Returns {text, open}.
 */
export function withoutCode(text) {
  const src = text || '';
  const lines = src.split('\n');
  const out = [];
  let inFence = false;
  for (const line of lines) {
    if (/^\s{0,3}(```|~~~)/.test(line)) {
      inFence = !inFence;
      out.push('');
      continue;
    }
    if (!inFence) out.push(line);
  }
  return { text: out.join('\n'), open: inFence };
}

function speakableBit(s) {
  return /[\p{L}\p{N}]/u.test(s);
}

/**
 * The sentences of a reply, in order, as Architect says them. ``done``: the reply has ended (the last
 * bit counts too); otherwise only sentences that are surely complete are returned, so the list
 * only ever grows while the reply is being written: sentence n stays sentence n.
 */
export function sentences(text, done = false) {
  const { text: plain, open } = withoutCode(text);
  const src = plain;
  const out = [];
  let start = 0;
  const push = (end) => {
    const piece = src.slice(start, end).replace(/\s+/g, ' ').trim();
    if (piece && speakableBit(piece)) out.push(piece);
    start = end;
  };
  let i = 0;
  while (i < src.length) {
    const ch = src[i];
    if (ch === '\n') {
      push(i + 1);
      i += 1;
      continue;
    }
    if (ch === '.' || ch === '!' || ch === '?' || ch === '…') {
      let j = i + 1;
      while (j < src.length && (src[j] === '.' || src[j] === '!' || src[j] === '?')) j += 1;
      while (j < src.length && CLOSERS.includes(src[j])) j += 1;
      if (j >= src.length) break; // (the next character decides; it isn't there yet)
      if (/\s/.test(src[j])) {
        const sofar = src.slice(start, i).trim();
        const word = sofar.split(/\s+/).pop().toLowerCase().replace(/^[("'“‘]+/, '');
        // Not an end: "Dr.", "e.g.", "A.", and the "1." of a numbered list.
        const abbreviation = ch === '.' && (ABBREVIATIONS.has(word) || /^[a-z]$/.test(word) || /^\d+$/.test(sofar));
        if (!abbreviation) {
          push(j);
          i = j;
          continue;
        }
      }
      i = j;
      continue;
    }
    if (i - start >= MAX_SENTENCE) {
      const piece = src.slice(start, i);
      const cut = Math.max(piece.lastIndexOf(', '), piece.lastIndexOf('; '));
      const at = cut > MAX_SENTENCE / 3 ? cut + 1 : piece.lastIndexOf(' ');
      push(start + (at > 0 ? at : piece.length));
      continue;
    }
    i += 1;
  }
  if (done && !open) push(src.length);
  return out;
}

/**
 * The language of a reply when its letters say it ("zh", "el", "ru", ...), for reading it aloud
 * with the right voice; "" (English, or the voice chosen in Settings) for Latin letters.
 */
export function scriptLanguage(text) {
  const src = String(text || '').slice(0, 2000);
  const count = (re) => (src.match(re) || []).length;
  const letters = count(/\p{L}/gu);
  if (!letters) return '';
  const share = (n) => n / letters >= 0.3;
  if (share(count(/[\u3040-\u30ff]/g))) return ''; // Japanese: no voice for it yet
  if (share(count(/\p{Script=Han}/gu))) return 'zh';
  if (share(count(/\p{Script=Greek}/gu))) return 'el';
  if (share(count(/\p{Script=Arabic}/gu))) return 'ar';
  if (share(count(/\p{Script=Devanagari}/gu))) return 'hi';
  if (share(count(/\p{Script=Cyrillic}/gu))) return /[іїєґІЇЄҐ]/.test(src) ? 'uk' : 'ru';
  return '';
}

// ---- hearing turns ------------------------------------------------------------------------------

/**
 * Hears when someone starts and stops talking, from the loudness the microphone reports about
 * 20 times a second (ui/voicestate.js level(): 0..1, speech is about 0.4 to 0.8, a quiet room
 * under 0.2). It learns how loud the room is while nobody talks.
 *
 * feed(level, ms) returns "start" when speech begins, "end" when the turn is over (speech, then
 * ``silenceMs`` of quiet, or ``maxMs`` of talking), or "".
 * ``strict``: while Architect speaks, only clear, sustained speech counts (its own voice can reach
 * the microphone).
 */
export class TurnDetector {
  constructor({ silenceMs = 1200, minSpeechMs = 250, maxMs = 90000, strict = false } = {}) {
    Object.assign(this, { silenceMs, minSpeechMs, maxMs, strict });
    this.reset();
  }

  reset() {
    this.noise = 0.15;
    this.loudMs = 0;
    this.quietMs = 0;
    this.talking = false;
    this.talkedMs = 0;
    this.last = null;
  }

  threshold() {
    return this.strict ? Math.max(0.55, this.noise + 0.3) : Math.max(0.32, this.noise + 0.14);
  }

  feed(level, now) {
    const dt = this.last === null ? 50 : Math.max(0, Math.min(500, now - this.last));
    this.last = now;
    const loud = level >= this.threshold();
    if (!this.talking) {
      if (!loud) this.noise = this.noise * 0.97 + Math.min(level, 0.5) * 0.03;
      this.loudMs = loud ? this.loudMs + dt : Math.max(0, this.loudMs - dt * 2);
      if (this.loudMs >= (this.strict ? Math.max(this.minSpeechMs, 350) : this.minSpeechMs)) {
        this.talking = true;
        this.quietMs = 0;
        this.talkedMs = this.loudMs;
        return 'start';
      }
      return '';
    }
    this.talkedMs += dt;
    this.quietMs = loud ? 0 : this.quietMs + dt;
    if (this.quietMs >= this.silenceMs || this.talkedMs >= this.maxMs) {
      this.talking = false;
      this.loudMs = 0;
      return 'end';
    }
    return '';
  }
}

/** The orb's size for a loudness 0..1 (calm when quiet, a gentle swell when loud). */
export function orbScale(level) {
  const x = Math.max(0, Math.min(1, level || 0));
  return 1 + 0.28 * x * x;
}
