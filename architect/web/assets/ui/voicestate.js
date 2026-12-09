// Voice typing (Architect 2.2), the parts without a page or a microphone, so tests/web can import
// them: what the microphone button should do (from Status.voice), turning the browser's audio
// into what the PC reads (16 kHz mono 16-bit, base64), and putting the spoken words into the
// message box between what was there before and after the cursor.

export const RATE = 16000;

export const T = Object.freeze({
  mic: 'Dictate',
  micTip: 'Speak instead of typing',
  setupTitle: 'Set up voice typing?',
  setupMessage: (mb) => `Architect downloads a speech recognizer (whisper.cpp) and a voice model to your PC once${mb ? `, about ${fmtMB(mb)}` : ''}. Everything you say is turned into text on your PC and never leaves it.`,
  setupConfirm: 'Download',
  setupPcOnly: 'The download runs on your PC and may take a few minutes.',
  installing: (p) => `Getting voice typing ready… ${Math.round((p || 0) * 100)}%`,
  ready: 'Voice typing is ready. Press the microphone and talk.',
  off: 'Voice typing is switched off. Switch it on in Settings → Voice.',
  insecure: 'The microphone only works over a secure (https://) address or on the PC itself. Use remote access through Tailscale, which is secure.',
  noBrowser: 'This browser can’t record audio. Try Safari, Chrome or Edge.',
  denied: 'Architect isn’t allowed to use the microphone. Allow it in the browser’s site settings (the icon left of the address), then try again.',
  noMic: 'No microphone was found. Plug one in or check your sound settings, then try again.',
  busyMic: 'The microphone is in use by another program. Close it, then try again.',
  starting: 'Starting…',
  loadingModel: 'Loading the voice model…',
  listening: 'Listening…',
  finishing: 'Writing it down…',
  cancel: 'Cancel dictation',
  done: 'Keep the text',
  tooLong: 'That was a long one! Voice typing stops after 30 minutes. Your text is kept.',
  lost: 'Voice typing lost the connection to your PC. The text so far is kept.',
});

export function fmtMB(mb) {
  return mb >= 1000 ? `${(mb / 1024).toFixed(1)} GB` : `${Math.max(1, Math.round(mb))} MB`;
}

/** Does this PC have voice typing at all (Status.features), and is the button wanted? */
export function voiceShown(status) {
  const v = status?.voice;
  if (!v || !Array.isArray(status?.features) || !status.features.includes('voice')) return false;
  return v.enabled !== false && v.state !== 'unavailable';
}

/**
 * What a press of the microphone does: "record", "setup" (ask, then download), "wait" (the
 * download is running), "off" or "unavailable".
 */
export function micAction(status) {
  const v = status?.voice;
  if (!v || !Array.isArray(status?.features) || !status.features.includes('voice')) return 'unavailable';
  if (v.enabled === false) return 'off';
  if (v.state === 'unavailable') return 'unavailable';
  if (v.state === 'ready') return 'record';
  if (v.state === 'installing') return 'wait';
  return 'setup'; // missing, failed
}

/** Can this browser record at all? (env: {secure, hasMedia}) */
export function micProblem({ secure, hasMedia, hasAudio }) {
  if (!secure) return T.insecure;
  if (!hasMedia || !hasAudio) return T.noBrowser;
  return '';
}

/** A plain-English message for a getUserMedia failure. */
export function micError(err) {
  const name = err && err.name;
  if (name === 'NotAllowedError' || name === 'SecurityError' || name === 'PermissionDeniedError') return T.denied;
  if (name === 'NotFoundError' || name === 'DevicesNotFoundError' || name === 'OverconstrainedError') return T.noMic;
  if (name === 'NotReadableError' || name === 'TrackStartError' || name === 'AbortError') return T.busyMic;
  return (err && err.message) || T.noBrowser;
}

/** mm:ss of a duration in seconds. */
export function clock(seconds) {
  const s = Math.max(0, Math.floor(seconds || 0));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

// ---- audio ----------------------------------------------------------------------------------

/**
 * Turns the browser's audio (Float32 at its own rate, often 48 kHz) into 16 kHz samples. Each
 * output sample is the average of the input samples it stands for (a simple low-pass, enough for
 * speech), so high tones don't fold back into the speech band. Keeps its place between pieces.
 */
export class Resampler {
  constructor(srcRate, dstRate = RATE) {
    this.ratio = srcRate / dstRate;
    this.width = Math.max(1, Math.round(this.ratio));
    this.pos = 0;
    this.buf = new Float32Array(0);
  }

  /** Float32Array in, Int16Array out. */
  push(input) {
    const data = new Float32Array(this.buf.length + input.length);
    data.set(this.buf);
    data.set(input, this.buf.length);
    const out = [];
    while (Math.floor(this.pos) + this.width <= data.length) {
      const i = Math.floor(this.pos);
      let sum = 0;
      for (let k = 0; k < this.width; k++) sum += data[i + k];
      out.push(sum / this.width);
      this.pos += this.ratio;
    }
    const drop = Math.min(Math.floor(this.pos), data.length);
    this.buf = data.slice(drop);
    this.pos -= drop;
    return toInt16(out);
  }
}

export function toInt16(floats) {
  const out = new Int16Array(floats.length);
  for (let i = 0; i < floats.length; i++) {
    const x = Math.max(-1, Math.min(1, floats[i]));
    out[i] = x < 0 ? Math.round(x * 32768) : Math.round(x * 32767);
  }
  return out;
}

/** Loudness 0..1 of a piece of audio, for the meter (speech sits around 0.3 to 0.8). */
export function level(floats) {
  if (!floats || !floats.length) return 0;
  let sum = 0;
  for (let i = 0; i < floats.length; i++) sum += floats[i] * floats[i];
  const rms = Math.sqrt(sum / floats.length);
  return Math.max(0, Math.min(1, (20 * Math.log10(rms + 1e-9) + 60) / 50));
}

/** Little-endian 16-bit samples (Int16Array, or several) as base64. */
export function pcmBase64(chunks) {
  const list = Array.isArray(chunks) ? chunks : [chunks];
  const total = list.reduce((n, c) => n + c.length, 0);
  const bytes = new Uint8Array(total * 2);
  let o = 0;
  for (const c of list) {
    for (let i = 0; i < c.length; i++) {
      const v = c[i];
      bytes[o++] = v & 0xff;
      bytes[o++] = (v >> 8) & 0xff;
    }
  }
  let bin = '';
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(bin);
}

// ---- text -----------------------------------------------------------------------------------

/** "fixed" and "partial" text as one, with one space between. */
export function spokenText(text, partial) {
  const a = (text || '').trim();
  const b = (partial || '').trim();
  return a && b ? `${a} ${b}` : a || b;
}

/**
 * The message box while someone speaks: what was before the cursor, the spoken words, what was
 * after it. Spaces are added where words would otherwise run together. Returns {value, caret}.
 */
export function composeText(before, after, spoken) {
  let mid = spoken || '';
  if (mid) {
    if (before && !/\s$/.test(before)) mid = ` ${mid}`;
    if (after && !/^[\s.,!?;:)]/.test(after)) mid = `${mid} `;
  }
  return { value: before + mid + after, caret: (before + mid).length };
}
