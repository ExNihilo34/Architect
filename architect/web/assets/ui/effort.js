// How much the model thinks before it answers ("effort"): the words, the pure helpers and the
// calls to the PC. No DOM here, so tests/web/effort.test.mjs runs it in node; the button and the
// menu of the message box are in ui/effortpicker.js.
//
// The level belongs to the open chat (Chat.effort, absent = Auto; PATCH /api/chats/{id}
// {"effort": ...}). On the new-chat screen it is kept in state.draftEffort until the chat is made,
// then it goes with the first send. Every send and regenerate carries the level the picker shows.
// Shown only when the PC lists "effort" in Status.features (an older PC keeps its own setting).
import { api } from '../api.js';
import { state, set, notify } from './store.js';

export const LEVELS = Object.freeze(['auto', 'off', 'low', 'medium', 'high']);

export const T = Object.freeze({
  title: 'Thinking',
  tip: 'How much the model thinks before it answers',
  noThinking: "This model can't think before it answers.",
  chooseModel: 'Choose a model',
  footnote: 'For this chat. More thinking can help with harder questions, but takes longer.',
});

const WORDS = Object.freeze({
  auto: { label: 'Auto', help: "The model's own setting" },
  off: { label: 'Off', help: 'Answer straight away' },
  low: { label: 'Low', help: 'Think briefly' },
  medium: { label: 'Medium', help: 'Think a normal amount' },
  high: { label: 'High', help: 'Think hard' },
});

/** Does this PC's Architect take a thinking level (Status.features)? */
export function effortSupported(status = state.status) {
  const f = status?.features;
  return Array.isArray(f) && f.includes('effort');
}

export const isLevel = (value) => LEVELS.includes(value);

/** The label and the help line of a level. */
export function levelWords(level) {
  return WORDS[isLevel(level) ? level : 'auto'];
}

/**
 * What the current model offers (Status.model.thinking / .effort):
 * {can: false} when it can't think (the picker says why), else {can: true, levels} with "auto"
 * first. Not known yet (never loaded, or an older PC): every level, the PC decides at send time.
 */
export function modelLevels(model = state.status?.model) {
  if (model && model.thinking === false) return { can: false, levels: [] };
  const offered = model && model.thinking === true && Array.isArray(model.effort)
    ? LEVELS.filter((l) => l !== 'auto' && model.effort.includes(l))
    : LEVELS.slice(1);
  return { can: true, levels: ['auto', ...offered] };
}

const isDraft = (chat) => !chat || !!chat._draft;

/** The level of the open chat (or of the chat about to be made). */
export function chatLevel(chat = state.chat, draft = state.draftEffort) {
  if (isDraft(chat)) return isLevel(draft) ? draft : 'auto';
  return isLevel(chat.effort) && chat.effort !== 'auto' ? chat.effort : 'auto';
}

/** What the button shows: the level's word, or "Medium" as "High" when the model has no Medium. */
export function shownLevel(chat = state.chat, model = state.status?.model, draft = state.draftEffort) {
  const level = chatLevel(chat, draft);
  const { can, levels } = modelLevels(model);
  if (!can || levels.includes(level)) return level;
  return ['low', 'medium', 'high'].find((l) => levels.includes(l) && LEVELS.indexOf(l) >= LEVELS.indexOf(level)) || 'auto';
}

/** The field for the body of send and regenerate: {effort} or {} (an older PC, or nothing to say). */
export function effortBody(level = chatLevel()) {
  return effortSupported() && isLevel(level) ? { effort: level } : {};
}

/** The text of the Retry button of a reply that thought until it ran out of room. */
export function retryLabel(level) {
  if (level === 'off') return 'Retry without thinking';
  return `Retry with ${levelWords(level).label} thinking`;
}

export function resetDraftEffort() {
  if (state.draftEffort) set({ draftEffort: null });
}

/** The chat's level was changed by a send or regenerate: show it at once (the PC stores it too). */
export function adoptLevel(chat, level) {
  if (!chat || isDraft(chat) || !isLevel(level)) return;
  if (level === 'auto') delete chat.effort;
  else chat.effort = level;
  notify('chat');
}

/**
 * Choose the level of the open chat (or of the chat about to be made). Changed at once and put
 * back when the PC refuses; onError(message) shows why. Returns true when it was kept.
 */
export async function setLevel(level, { onError } = {}) {
  if (!isLevel(level)) return false;
  const chat = state.chat;
  if (isDraft(chat)) {
    set({ draftEffort: level === 'auto' ? null : level });
    return true;
  }
  const prev = chat.effort;
  adoptLevel(chat, level);
  try {
    const fresh = await api.patch(`/api/chats/${encodeURIComponent(chat.id)}`, { effort: level });
    if (state.chat === chat && fresh) {
      if (isLevel(fresh.effort)) chat.effort = fresh.effort;
      else delete chat.effort;
      notify('chat');
    }
    return true;
  } catch (err) {
    if (state.chat === chat) {
      if (prev === undefined) delete chat.effort;
      else chat.effort = prev;
      notify('chat');
    }
    onError?.(err.message);
    return false;
  }
}
