// The council (Architect 0.2) without the page: who sits on it, what each member is doing, and the
// words for it. Pure, so tests/web/council.test.mjs can check it.
//
// In a chat with the council switched on (Chat.council), the models of Settings.councilModels answer
// first, one after the other (Message.council, one CouncilAnswer each), and the model chosen in the
// model picker then writes the reply with their answers in front of it.

export const MAX_MEMBERS = 4;

export const T = {
  row: 'Council',
  help: 'Several models answer, then yours sums up',
  pill: 'Council',
  off: 'Turn off the council',
  pillPhone: 'The council is on. Turn off',
  noMembers: 'Choose its models first.',
  choose: 'Choose models',
  dialogTitle: 'Your council',
  dialogIntro: 'These models answer first, one after the other. The model you chat with then reads their answers and writes the reply.',
  slow: 'Each model loads in turn, so a council reply takes longer than a normal one.',
  chairNote: (name) => `${name} is the model you chat with now: it writes the reply, so it doesn’t need a seat.`,
  tooMany: `A council has at most ${MAX_MEMBERS} models.`,
  none: 'No models yet. Download some in Settings → Models.',
  settingsDesc: 'In chats where you switch it on (the + button in the message box), these models answer first and the model you chat with sums up.',
  empty: 'No models chosen yet.',
};

const STATE_TEXT = {
  waiting: 'Waiting',
  loading: 'Loading…',
  thinking: 'Thinking…',
  writing: 'Writing…',
  stopped: 'Stopped',
};

/** Does this PC's Architect have the council (Status.features)? */
export function hasCouncil(status) {
  const f = status?.features;
  return Array.isArray(f) && f.includes('council');
}

/** The answers of a message, tidy: [] when it has none. */
export function answersOf(message) {
  const list = message?.council;
  return Array.isArray(list) ? list.filter((a) => a && typeof a === 'object' && typeof a.modelId === 'string') : [];
}

/** A "council" stream event applied to a message's answers (a new array; the message is not changed). */
export function mergeCouncil(answers, ev) {
  if (Array.isArray(ev?.council)) return ev.council.filter((a) => a && typeof a === 'object');
  const out = Array.isArray(answers) ? [...answers] : [];
  if (Number.isInteger(ev?.at) && ev.at >= 0 && ev.at < MAX_MEMBERS && ev.answer && typeof ev.answer === 'object') {
    while (out.length < ev.at) out.push({ modelId: '', status: 'waiting', content: '' });
    out[ev.at] = ev.answer;
  }
  return out;
}

/** "14 s", "1 min 5 s". */
export function secondsText(ms) {
  const s = Math.max(0, Math.round((Number(ms) || 0) / 1000));
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60);
  return s % 60 ? `${m} min ${s % 60} s` : `${m} min`;
}

/** What one member is doing, in a few words: "Thinking…", "Answered in 14 s", its error. */
export function memberText(a) {
  if (!a) return '';
  if (a.status === 'done') return a.ms ? `Answered in ${secondsText(a.ms)}` : 'Answered';
  if (a.status === 'error') return a.error || 'Couldn’t answer';
  return STATE_TEXT[a.status] || STATE_TEXT.waiting;
}

/** The dot colour of a member's state (CSS class). */
export function memberDot(a) {
  if (a?.status === 'done') return 'is-ok';
  if (a?.status === 'error') return 'is-error';
  if (['loading', 'thinking', 'writing'].includes(a?.status)) return 'is-busy';
  return '';
}

const BUSY = ['waiting', 'loading', 'thinking', 'writing'];

/**
 * The label of the council row above a reply: {text, live}. While members work: "Council: Gemma
 * 12B is thinking (2 of 3)"; after: "Council · 3 models answered" or "Council · 2 of 3 answered".
 */
export function councilLabel(answers, live) {
  const list = answersOf({ council: answers });
  if (!list.length) return { text: '', live: false };
  const n = list.length;
  const busy = live ? list.findIndex((a) => BUSY.includes(a.status) && a.status !== 'waiting') : -1;
  if (busy >= 0) {
    const a = list[busy];
    const verb = { loading: 'is loading', thinking: 'is thinking', writing: 'is answering' }[a.status];
    return { text: `Council: ${a.modelName || 'a model'} ${verb} (${busy + 1} of ${n})`, live: true };
  }
  if (live && list.some((a) => a.status === 'waiting')) return { text: 'Council: waiting for llama.cpp…', live: true };
  const done = list.filter((a) => a.status === 'done').length;
  if (live) return { text: `Council · ${done === n ? `${n === 1 ? 'one model' : `${n} models`} answered` : `${done} of ${n} answered`} · writing the reply`, live: true };
  return { text: `Council · ${done === n ? `${n === 1 ? 'one model' : `${n} models`} answered` : `${done} of ${n} answered`}`, live: false };
}

/**
 * The council as the settings show it: [{id, name, missing, chair}] for Settings.councilModels in
 * their order. missing: the model isn't on the PC any more; chair: it is the model chosen now
 * (it writes the reply and sits out as a member).
 */
export function councilMembers(settings, models, currentId) {
  const ids = Array.isArray(settings?.councilModels) ? settings.councilModels.filter((x) => typeof x === 'string') : [];
  const byId = new Map((models || []).map((m) => [m.id, m]));
  return ids.slice(0, MAX_MEMBERS).map((id) => {
    const m = byId.get(id);
    return { id, name: m?.name || id, missing: !m, chair: id === currentId };
  });
}

/** The members who really answer (on the PC, not the chosen model). */
export function seated(settings, models, currentId) {
  return councilMembers(settings, models, currentId).filter((m) => !m.missing && !m.chair);
}

/** The ids after a member is ticked or unticked in the dialog (null: one too many). */
export function toggleMember(ids, id, on) {
  const list = (ids || []).filter((x) => x !== id);
  if (!on) return list;
  if (list.length >= MAX_MEMBERS) return null;
  return [...list, id];
}
