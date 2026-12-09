// Voice typing (Architect 2.2): one dictation. Records the microphone, sends 16 kHz audio to the PC
// about once a second (POST /api/dictation/{id}/audio, docs/API.md) and reports the text so far,
// which the PC sends back while the person is still talking. finish() sends the rest and returns
// the whole text; cancel() throws it away. ui/composer.js shows it.
import { api, ApiError } from '../api.js';
import { Resampler, level, pcmBase64, micError, RATE } from './voicestate.js';

export const SEND_MS = 900; // how often audio goes to the PC
const MAX_SECONDS = 30 * 60 - 10; // the PC takes 30 minutes; stop just before
const RETRIES = 3;

export function micSupported() {
  return !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia)
    && !!(window.AudioContext || window.webkitAudioContext);
}

export function micSecure() {
  return window.isSecureContext !== false;
}

/** The microphone's audio, as it comes: getUserMedia with the settings that suit speech. */
export function askMic() {
  return navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } })
    .catch((err) => { throw new Error(micError(err)); });
}

/**
 * Hand the samples of ``stream`` to take(Float32Array) in pieces of about 40 ms (an audio
 * worklet where the browser has one). ready(sampleRate) is called first. Returns {ctx, nodes}
 * for stopCapture: close the context and disconnect the nodes.
 */
export async function openCapture(stream, take, ready = () => {}) {
  const Ctx = window.AudioContext || window.webkitAudioContext;
  const ctx = new Ctx();
  if (ctx.state === 'suspended') await ctx.resume().catch(() => {});
  ready(ctx.sampleRate);
  const src = ctx.createMediaStreamSource(stream);
  let node = null;
  if (ctx.audioWorklet && window.AudioWorkletNode) {
    try {
      await ctx.audioWorklet.addModule('/assets/ui/micworklet.js');
      node = new AudioWorkletNode(ctx, 'architect-mic');
      node.port.onmessage = (e) => take(e.data);
    } catch {
      node = null;
    }
  }
  if (!node) {
    node = ctx.createScriptProcessor(4096, 1, 1);
    node.onaudioprocess = (e) => take(e.inputBuffer.getChannelData(0).slice(0));
  }
  // Nothing is heard: the node feeds a silent gain (some browsers only run nodes that lead somewhere).
  const mute = ctx.createGain();
  mute.gain.value = 0;
  src.connect(node);
  node.connect(mute);
  mute.connect(ctx.destination);
  return { ctx, nodes: [src, node, mute] };
}

/**
 * onText(text, partial): the fixed text and the guess for what is being said now.
 * onLevel(0..1): loudness, about 20 times a second. onState("starting"|"listening"|"finishing").
 * onError(message): the dictation stopped by itself (the text so far was already reported).
 * onLimit(): the 30 minutes are almost up (the composer then finishes).
 */
export class Dictation {
  constructor({ onText = () => {}, onLevel = () => {}, onState = () => {}, onError = () => {}, onLimit = () => {} } = {}) {
    Object.assign(this, { onText, onLevel, onState, onError, onLimit });
    this.id = '';
    this.seq = 0;
    this.pending = []; // Int16Array pieces not sent yet
    this.samples = 0;
    this.text = '';
    this.partial = '';
    this.language = ''; // what the PC heard ("en", "es", ...), once it knows
    this.closed = false;
    this.sending = null;
    this.timer = 0;
    this.stream = null;
    this.ctx = null;
    this.nodes = [];
  }

  get seconds() { return this.samples / RATE; }

  /** Ask for the microphone and open the dictation on the PC. Throws with a plain message. */
  async start() {
    this.onState('starting');
    let opened;
    try {
      const [stream, session] = await Promise.all([askMic(), (opened = api.post('/api/dictation', {}))]);
      this.stream = stream;
      this.id = session.id;
    } catch (err) {
      // The PC opened a dictation that will never be used (the microphone was refused): end it.
      opened?.then((s) => s?.id && api.del(`/api/dictation/${s.id}`).catch(() => {})).catch(() => {});
      this.stopCapture();
      throw err;
    }
    if (this.closed) {
      this.stopCapture();
      api.del(`/api/dictation/${this.id}`).catch(() => {});
      return;
    }
    await this.capture();
    if (this.closed) { this.stopCapture(); return; } // (cancelled while the microphone started)
    this.onState('listening');
    this.timer = setInterval(() => this.tick(), SEND_MS);
  }

  async capture() {
    const { ctx, nodes } = await openCapture(this.stream, (floats) => {
      if (this.closed) return;
      this.onLevel(level(floats));
      const pcm = this.resampler.push(floats);
      if (pcm.length) {
        this.pending.push(pcm);
        this.samples += pcm.length;
      }
      if (this.seconds >= MAX_SECONDS) this.onLimit();
    }, (rate) => { this.resampler = new Resampler(rate); });
    this.ctx = ctx;
    this.nodes = nodes;
  }

  stopCapture() {
    clearInterval(this.timer);
    this.timer = 0;
    for (const n of this.nodes) { try { n.disconnect(); } catch { /* already */ } }
    this.nodes = [];
    if (this.stream) for (const t of this.stream.getTracks()) t.stop();
    this.stream = null;
    if (this.ctx) this.ctx.close().catch(() => {});
    this.ctx = null;
    this.onLevel(0);
  }

  tick() {
    if (this.closed || this.sending || !this.pending.length) return;
    this.sending = this.send(false).catch((err) => {
      if (this.closed) return;
      this.closed = true;
      this.stopCapture();
      this.onError(err.message || String(err));
    }).finally(() => { this.sending = null; });
  }

  /** Send what is waiting (all of it, with final). Retries a lost request with the same number. */
  async send(final) {
    const pieces = this.pending;
    this.pending = [];
    this.seq += 1;
    const body = { seq: this.seq, audio: pcmBase64(pieces), final };
    let lastErr = null;
    for (let i = 0; i <= RETRIES; i++) {
      try {
        const r = await api.post(`/api/dictation/${this.id}/audio`, body);
        this.text = r.text || '';
        this.partial = r.partial || '';
        if (typeof r.language === 'string' && r.language) this.language = r.language;
        if (!this.closed || final) this.onText(this.text, this.partial);
        return r;
      } catch (err) {
        lastErr = err;
        // Only a lost connection is tried again; an answer from the PC is final.
        if (!(err instanceof ApiError) || err.status !== 0) break;
        await new Promise((r) => setTimeout(r, 600 * (i + 1)));
      }
    }
    throw lastErr;
  }

  /** Stop listening, send the rest and return the whole text. */
  async finish() {
    if (!this.id) {
      this.cancel();
      return this.text;
    }
    this.closed = true;
    this.onState('finishing');
    this.stopCapture();
    if (this.sending) await this.sending;
    try {
      const r = await this.send(true);
      return r.text || '';
    } catch (err) {
      // Keep what was understood so far; say why the rest is missing.
      const words = [this.text, this.partial].filter(Boolean).join(' ');
      err.partialText = words;
      throw err;
    }
  }

  cancel() {
    const was = this.closed;
    this.closed = true;
    this.stopCapture();
    if (this.id && !was) api.del(`/api/dictation/${this.id}`).catch(() => {});
  }
}
