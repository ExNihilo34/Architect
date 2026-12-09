// Voice conversations (Architect 2.2): talk with Architect and hear it answer, like the voice mode of
// the Claude app, all of it on the PC. The microphone stays open for the whole conversation. A
// turn starts when the person starts talking (TurnDetector, ui/talkstate.js) or holds the button,
// and is written down on the PC like voice typing (a dictation, ui/dictation.js); a pause ends it.
// It is sent as a message marked "spoken" (the PC asks the model for a short answer that sounds
// natural read aloud), and the reply is said sentence by sentence while it is still being written
// (ui/speaker.js). Talking while Architect speaks stops it, when Settings → Voice allows that.
//
// ui/chat.js puts the panel in place of the message box and hands every reply over (reply()).
// The conversation is also the chat: what was said and answered stays there as text.
import { api } from '../api.js';
import { h, icon, announce, reducedMotion } from './dom.js';
import { state, on } from './store.js';
import { toast } from './toasts.js';
import { confirmDialog, dialogOpen, popoverOpen } from './overlay.js';
import { Dictation, SEND_MS, askMic, openCapture, micSupported, micSecure } from './dictation.js';
import { Resampler, level as loudness, micProblem, spokenText, RATE } from './voicestate.js';
import { T, TurnDetector, sentences, orbScale, talkAction, missingParts, partsText, installProgress } from './talkstate.js';
import { Speaker } from './speaker.js';

const PREROLL_MS = 700; // audio kept from before speech was heard, so its first word isn't cut off
const HOLD_PREROLL_MS = 250;
const INTERRUPT_PREROLL_MS = 500;
const SILENCE_MS = 1300; // a pause this long ends a turn (hands-free)
const MAX_TURN_MS = 120000;
const MAX_HOLD_SECONDS = 600;
const MIN_HOLD_MS = 350; // a shorter press is a tap, not a turn
const AFTER_SPEECH_MS = 350; // the room settles after Architect has spoken before it listens again
const WAIT_IDLE_MS = 6000; // a reply that was talked over has this long to end before the next turn goes
const NOTE_MS = 4500;
const CAPTION_CHARS = 140;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const tail = (text) => (text.length > CAPTION_CHARS ? `…${text.slice(-CAPTION_CHARS + 1).replace(/^\S*\s/, '')}` : text);

/** One turn: a dictation on the PC, fed by the conversation's microphone instead of its own. */
class Turn extends Dictation {
  start() {
    this.opened = api.post('/api/dictation', {}).then((s) => {
      this.id = s.id;
      if (this.closed) { api.del(`/api/dictation/${s.id}`).catch(() => {}); return; }
      this.timer = setInterval(() => this.tick(), SEND_MS);
    });
    return this.opened;
  }

  push(pcm) {
    if (this.closed || !pcm.length) return;
    this.pending.push(pcm);
    this.samples += pcm.length;
  }

  async finish() {
    await this.opened;
    return super.finish();
  }
}

/** The conversation's microphone: 16 kHz pieces and their loudness to onAudio(pcm, level). */
class Mic {
  constructor(onAudio) {
    this.onAudio = onAudio;
    this.stream = null;
    this.ctx = null;
    this.nodes = [];
    this.resampler = null;
    this.closed = false;
  }

  async start() {
    const stream = await askMic();
    if (this.closed) { for (const t of stream.getTracks()) t.stop(); return; }
    this.stream = stream;
    const { ctx, nodes } = await openCapture(stream, (floats) => {
      if (this.closed || !this.resampler) return;
      this.onAudio(this.resampler.push(floats), loudness(floats));
    }, (rate) => { this.resampler = new Resampler(rate); });
    this.ctx = ctx;
    this.nodes = nodes;
    if (this.closed) this.stop();
  }

  /** A muted microphone hears nothing (the browser shows it as paused). */
  set muted(on) {
    for (const t of this.stream?.getAudioTracks() || []) t.enabled = !on;
  }

  resume() {
    if (this.ctx && this.ctx.state === 'suspended') this.ctx.resume().catch(() => {});
  }

  stop() {
    this.closed = true;
    for (const n of this.nodes) { try { n.disconnect(); } catch { /* already */ } }
    this.nodes = [];
    if (this.stream) for (const t of this.stream.getTracks()) t.stop();
    this.stream = null;
    if (this.ctx) this.ctx.close().catch(() => {});
    this.ctx = null;
  }
}

/**
 * The conversation and its panel.
 * send(text, onAssistant): send a spoken message in the open chat (made when there is none);
 *   onAssistant(id) is told the id of its reply before the reply starts. Resolves true when sent.
 * stopReply(): stop the reply being written. generating(): is one being written?
 * onStart() / onEnd(): the panel is shown / gone (chat.js swaps it with the message box).
 */
export function createTalk({ send, stopReply, generating, onStart = () => {}, onEnd = () => {} }) {
  // ---- the panel ---------------------------------------------------------------------------
  const core = h('span', { class: 'talk-orb-core' });
  const orb = h('button', { type: 'button', class: 'talk-orb' }, h('span', { class: 'talk-orb-halo', 'aria-hidden': 'true' }), core);
  const title = h('div', { class: 'talk-title' });
  const hint = h('div', { class: 'talk-hint' });
  const muteBtn = h('button', { type: 'button', class: 'talk-btn talk-mute', 'aria-pressed': 'false' });
  const endBtn = h('button', { type: 'button', class: 'talk-btn talk-end', 'aria-label': T.end, 'data-tip': T.end, 'data-kbd': 'Esc' }, icon('x', 20));
  const el = h('div', { class: 'talk', role: 'group', 'aria-label': 'Voice conversation', hidden: true },
    muteBtn, h('div', { class: 'talk-mid' }, orb, h('div', { class: 'talk-words' }, title, hint)), endBtn);

  // ---- the conversation --------------------------------------------------------------------
  let active = false;
  let phase = ''; // starting | listening | hearing | writing | thinking | speaking | paused
  let mic = null;
  let turn = null;
  let detector = new TurnDetector({ silenceMs: SILENCE_MS, maxMs: MAX_TURN_MS });
  let preroll = [];
  let prerollSamples = 0;
  let muted = false;
  let holding = false;
  let holdAt = 0;
  let reply = null; // {id, said, done}: the reply being said
  let language = ''; // the language the person speaks (from the dictation), for Architect's voice
  let voiceless = null; // a language Architect's voice can't say (or the voice is missing): answers are text only
  let quietUntil = 0;
  let caption = '';
  let note = '';
  let noteTimer = 0;
  let level = 0;
  let shown = 0;
  let frame = 0;
  let wakeLock = null;

  const mode = () => (state.settings?.talkMode === 'push' ? 'push' : 'hands-free');
  const interruptOn = () => state.settings?.talkInterrupt !== false;

  const speaker = new Speaker({
    onState: (s) => {
      if (!active) return;
      if (s === 'speaking' && phase === 'thinking') setPhase('speaking');
      else if (s === 'idle' && phase === 'speaking') {
        if (reply && reply.done) afterReply(reply);
        else setPhase('thinking'); // (the reply goes on in writing: its voice stopped)
      }
    },
    onLevel: (l) => { if (phase === 'speaking') level = l; },
    onError: (message, fatal) => {
      if (!active) return;
      // The voice is missing, or can't say this language: the rest of the conversation is answered
      // in writing (tried again when the person speaks another language).
      if (fatal) voiceless = language;
      showNote(message);
    },
  });

  function setPhase(p) {
    if (phase === p) return;
    phase = p;
    el.dataset.state = p;
    detector.strict = p === 'speaking' || p === 'thinking';
    if (p !== 'hearing' && p !== 'writing') caption = '';
    render();
    const said = { listening: mode() === 'push' ? T.hold : T.listening, thinking: T.thinking, speaking: T.speaking, paused: T.paused }[p];
    if (said) announce(said);
  }

  function showNote(text) {
    note = text || '';
    clearTimeout(noteTimer);
    if (note) noteTimer = setTimeout(() => { note = ''; render(); }, NOTE_MS);
    render();
  }

  function render() {
    const push = mode() === 'push';
    el.classList.toggle('is-push', push);
    el.classList.toggle('is-muted', muted);
    muteBtn.hidden = push;
    const muteTip = muted ? T.unmute : T.mute;
    muteBtn.setAttribute('aria-pressed', String(muted));
    muteBtn.setAttribute('aria-label', muteTip);
    muteBtn.dataset.tip = muteTip;
    muteBtn.replaceChildren(icon(muted ? 'micOff' : 'mic', 20));
    let head = '';
    let words = '';
    let orbLabel = T.talk;
    switch (phase) {
      case 'starting': head = T.starting; break;
      case 'listening': head = push ? T.hold : T.listening; words = push ? T.holdHint : T.listeningHint; orbLabel = push ? T.hold : T.listening; break;
      case 'hearing': head = T.hearing; words = caption; orbLabel = push ? T.hold : T.sendNow; break;
      case 'writing': head = T.writing; words = caption; break;
      case 'thinking': head = T.thinking; words = push ? T.holdInterrupt : ''; orbLabel = push ? T.hold : T.interrupt; break;
      case 'speaking': head = T.speaking; words = push ? T.holdInterrupt : interruptOn() ? T.speakingHint : T.tapHint; orbLabel = push ? T.hold : T.interrupt; break;
      case 'paused': head = T.paused; words = T.pausedHint; orbLabel = T.unmute; break;
      default: break;
    }
    if (note) words = note;
    if (title.textContent !== head) title.textContent = head;
    if (hint.textContent !== words) hint.textContent = words;
    orb.setAttribute('aria-label', orbLabel);
    orb.dataset.tip = orbLabel;
    if (push) orb.dataset.kbd = 'Space';
    else delete orb.dataset.kbd;
  }

  // ---- hearing -----------------------------------------------------------------------------

  function onAudio(pcm, lvl) {
    if (!active) return;
    if (pcm.length) {
      preroll.push(pcm);
      prerollSamples += pcm.length;
      const keep = (PREROLL_MS * RATE) / 1000;
      while (preroll.length > 1 && prerollSamples - preroll[0].length >= keep) prerollSamples -= preroll.shift().length;
    }
    if (turn) turn.push(pcm);
    if (phase === 'listening' || phase === 'hearing') level = muted ? 0 : lvl;
    if (muted) return;
    if (mode() === 'push') {
      if (turn && turn.seconds >= MAX_HOLD_SECONDS) endTurn();
      return;
    }
    const now = performance.now();
    if (now < quietUntil) return;
    const overArchitect = phase === 'speaking' || phase === 'thinking';
    if (overArchitect && !interruptOn()) return;
    if (!overArchitect && phase !== 'listening' && phase !== 'hearing') return;
    const ev = detector.feed(lvl, now);
    if (ev === 'start') {
      // (Over Architect's voice it takes longer to be sure it is the person: their first words are
      // in the last half second; before that the microphone may have heard Architect.)
      if (overArchitect) interrupt();
      if (phase === 'listening') beginTurn(overArchitect ? INTERRUPT_PREROLL_MS : PREROLL_MS);
    } else if (ev === 'end' && phase === 'hearing') {
      endTurn();
    }
  }

  function beginTurn(prerollMs) {
    const t = new Turn({
      onText: (text, partial) => {
        if (t !== turn && phase !== 'writing') return;
        caption = tail(spokenText(text, partial));
        render();
      },
      onError: (message) => {
        if (t !== turn) return;
        turn = null;
        showNote(message);
        listen();
      },
    });
    turn = t;
    // The audio from just before speech was heard (it holds the first syllables).
    const need = (prerollMs * RATE) / 1000;
    let have = 0;
    let from = preroll.length;
    while (from > 0 && have < need) { from -= 1; have += preroll[from].length; }
    for (const p of preroll.slice(from)) t.push(p);
    t.start().catch((err) => {
      if (t !== turn) return;
      turn = null;
      t.cancel();
      showNote(err.message);
      listen();
    });
    setPhase('hearing');
  }

  async function endTurn() {
    const t = turn;
    if (!t) return;
    turn = null;
    if (mode() === 'push' && performance.now() - holdAt < MIN_HOLD_MS) {
      t.cancel();
      showNote(T.holdLonger);
      listen();
      return;
    }
    setPhase('writing');
    let text = '';
    try {
      text = (await t.finish()).trim();
    } catch (err) {
      text = (err.partialText || '').trim();
      if (!text) {
        if (active && phase === 'writing') { showNote(err.message); listen(); }
        return;
      }
    }
    if (!active || phase !== 'writing') return;
    if (!text) { showNote(T.notHeard); listen(); return; }
    if (t.language) language = t.language;
    await sendTurn(text);
  }

  async function sendTurn(text) {
    const r = { id: '', said: 0, done: false };
    reply = r;
    setPhase('thinking');
    // A reply the person talked over may still be ending on the PC.
    const until = performance.now() + WAIT_IDLE_MS;
    while (generating() && performance.now() < until) {
      await sleep(100);
      if (!active || reply !== r) return;
    }
    const ok = await send(text, (id) => { r.id = id; });
    if (!active || reply !== r) return;
    if (!ok) { reply = null; listen(); }
  }

  /** The person spoke over Architect (or tapped): it stops saying, and writing, this reply. */
  function interrupt() {
    reply = null;
    if (phase === 'speaking' || phase === 'thinking') setPhase(muted ? 'paused' : 'listening');
    speaker.stop();
    if (generating()) stopReply();
  }

  function listen({ afterSpeech = false } = {}) {
    if (!active) return;
    detector.reset();
    if (afterSpeech) {
      // (What the microphone heard while Architect spoke is not the person.)
      preroll = [];
      prerollSamples = 0;
      quietUntil = performance.now() + AFTER_SPEECH_MS;
    }
    setPhase(muted ? 'paused' : 'listening');
  }

  function afterReply(r) {
    if (reply !== r) return;
    reply = null;
    listen({ afterSpeech: true });
  }

  /**
   * A reply in the open chat changed (chat.js calls this for every piece of it and when it ends).
   * The one answering this conversation's turn is said, sentence by sentence.
   */
  function onReply(m, finished) {
    const r = reply;
    if (!active || !r || !m || !r.id || m.id !== r.id || r.done) return;
    const list = sentences(m.content || '', finished);
    if (voiceless !== null && voiceless === language) r.said = list.length;
    for (; r.said < list.length; r.said += 1) speaker.say(list[r.said], { language });
    if (!finished) return;
    r.done = true;
    if (m.error && m.error !== 'Stopped' && !m.content) showNote(m.error);
    speaker.end();
    if (!speaker.speaking) afterReply(r);
  }

  // ---- buttons and keys ----------------------------------------------------------------------

  function toggleMute() {
    if (!active) return;
    muted = !muted;
    if (mic) mic.muted = muted;
    if (muted) {
      if (turn) { turn.cancel(); turn = null; }
      if (phase === 'listening' || phase === 'hearing') setPhase('paused');
    } else {
      detector.reset();
      if (phase === 'paused') setPhase('listening');
    }
    level = 0;
    render();
  }

  function holdDown() {
    if (!active || holding || mode() !== 'push' || phase === 'starting' || phase === 'writing') return;
    holding = true;
    holdAt = performance.now();
    el.classList.add('is-holding');
    if (phase === 'speaking' || phase === 'thinking') interrupt();
    if (muted) toggleMute();
    if (!turn) beginTurn(HOLD_PREROLL_MS);
  }

  function holdUp() {
    if (!holding) return;
    holding = false;
    el.classList.remove('is-holding');
    if (phase === 'hearing') endTurn();
  }

  orb.addEventListener('click', () => {
    if (!active || mode() === 'push') return;
    if (phase === 'speaking' || phase === 'thinking') {
      interrupt();
      quietUntil = performance.now() + AFTER_SPEECH_MS;
    } else if (phase === 'hearing') {
      endTurn();
    } else if (phase === 'paused') {
      toggleMute();
    }
  });
  orb.addEventListener('pointerdown', (e) => {
    if (mode() !== 'push' || e.button > 0) return;
    e.preventDefault();
    try { orb.setPointerCapture(e.pointerId); } catch { /* fine */ }
    holdDown();
  });
  for (const type of ['pointerup', 'pointercancel', 'lostpointercapture']) orb.addEventListener(type, holdUp);
  orb.addEventListener('contextmenu', (e) => { if (mode() === 'push') e.preventDefault(); });
  muteBtn.addEventListener('click', toggleMute);
  endBtn.addEventListener('click', () => end());

  const typing = (t) => !!t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName));
  document.addEventListener('keydown', (e) => {
    if (!active || dialogOpen() || popoverOpen()) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      end();
    } else if ((e.key === ' ' || e.code === 'Space') && mode() === 'push' && !typing(e.target)) {
      e.preventDefault();
      if (!e.repeat) holdDown();
    }
  });
  document.addEventListener('keyup', (e) => {
    if (active && (e.key === ' ' || e.code === 'Space') && holding) {
      e.preventDefault();
      holdUp();
    }
  });
  document.addEventListener('visibilitychange', () => {
    if (!active || document.visibilityState !== 'visible') return;
    mic?.resume();
    speaker.unlock();
    if (!wakeLock) lockScreen();
  });
  window.addEventListener('pagehide', () => end());

  // The voice was switched off, or a part went missing, while talking: the conversation ends.
  on('status', () => {
    if (!active || phase === 'starting') return;
    const action = talkAction(state.status);
    if (action === 'talk') return;
    end();
    toast(action === 'off' ? T.off : state.status?.speech?.message || T.unavailable, { kind: 'warning' });
  });
  on('settings', () => { if (active) render(); });

  // ---- the orb -----------------------------------------------------------------------------

  function animate() {
    cancelAnimationFrame(frame);
    const tick = () => {
      if (!active) return;
      const target = phase === 'speaking' || phase === 'listening' || phase === 'hearing' ? level : 0;
      shown += (target - shown) * (target > shown ? 0.35 : 0.12);
      core.style.transform = reducedMotion() ? '' : `scale(${orbScale(shown).toFixed(3)})`;
      frame = requestAnimationFrame(tick);
    };
    frame = requestAnimationFrame(tick);
  }

  async function lockScreen() {
    try { wakeLock = (await navigator.wakeLock?.request('screen')) || null; } catch { wakeLock = null; }
    wakeLock?.addEventListener?.('release', () => { wakeLock = null; });
  }

  // ---- start and end -----------------------------------------------------------------------

  async function start() {
    if (active) return;
    const problem = micProblem({ secure: micSecure(), hasMedia: micSupported(), hasAudio: true });
    if (problem) { toast(problem, { kind: 'warning', duration: 7000 }); return; }
    active = true;
    muted = false;
    holding = false;
    reply = null;
    turn = null;
    language = '';
    voiceless = null;
    note = '';
    caption = '';
    level = 0;
    shown = 0;
    preroll = [];
    prerollSamples = 0;
    detector = new TurnDetector({ silenceMs: SILENCE_MS, maxMs: MAX_TURN_MS });
    speaker.unlock(); // (inside the press: phones allow sound only after one)
    try { if (navigator.audioSession) navigator.audioSession.type = 'play-and-record'; } catch { /* older Safari */ }
    phase = '';
    el.hidden = false;
    setPhase('starting');
    onStart();
    // Wake the PC's parts while the microphone starts: voice typing (a dictation opened and
    // closed again loads its model) and Architect's voice.
    api.post('/api/speech/warm', {}).catch(() => {});
    api.post('/api/dictation', {}).then((s) => s?.id && api.del(`/api/dictation/${s.id}`)).catch(() => {});
    const m = new Mic(onAudio);
    mic = m;
    try {
      await m.start();
    } catch (err) {
      if (mic === m) {
        end();
        toast(err.message, { kind: 'error', duration: 7000 });
      }
      return;
    }
    if (!active || mic !== m) return;
    lockScreen();
    animate();
    listen();
    (mode() === 'push' ? orb : endBtn).focus({ preventScroll: true });
  }

  function end() {
    if (!active) return;
    active = false;
    if (turn) { turn.cancel(); turn = null; }
    reply = null;
    holding = false;
    speaker.close();
    mic?.stop();
    mic = null;
    cancelAnimationFrame(frame);
    clearTimeout(noteTimer);
    wakeLock?.release?.().catch(() => {});
    wakeLock = null;
    try { if (navigator.audioSession) navigator.audioSession.type = 'auto'; } catch { /* older Safari */ }
    phase = '';
    el.hidden = true;
    el.classList.remove('is-holding');
    onEnd();
  }

  /** The conversation button: talk, or first set up what is missing (or say why it can't). */
  async function press() {
    const status = state.status;
    const action = talkAction(status);
    if (action === 'talk') { await start(); return; }
    if (action === 'off') { toast(T.off); return; }
    if (action === 'unavailable') { toast(status?.speech?.message || status?.voice?.message || T.unavailable, { kind: 'warning' }); return; }
    if (action === 'wait') { toast(T.installing(installProgress(status))); return; }
    const parts = missingParts(status);
    const failed = [status?.voice, status?.speech].filter((x) => x && x.state === 'failed' && x.message).map((x) => x.message);
    const ok = await confirmDialog({
      title: T.setupTitle,
      message: `${failed.length ? `${failed.join(' ')} ` : ''}${T.setupMessage(partsText(parts))}`,
      confirm: T.setupConfirm,
    });
    if (!ok) return;
    try {
      for (const p of parts) await api.post(p.what === 'voice' ? '/api/voice/install' : '/api/speech/install', {});
      toast(T.installing(0));
    } catch (err) {
      toast(err.message, { kind: 'error' });
    }
  }

  return {
    el,
    press,
    start,
    end,
    reply: onReply,
    get active() { return active; },
    /** The id of the reply being said, if any (chat.js hands over its end after a reload). */
    get replyId() { return reply?.id || ''; },
  };
}
