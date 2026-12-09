// Chat list operations shared by the sidebar and the chat top bar: star, rename, delete (with Undo).
// (Moving a chat into a project: ui/projectops.js moveChat, and the dialog in ui/projects.js.)
import { api } from '../api.js';
import { state, set, notify, navigate } from './store.js';
import { usingKeyboard } from './dom.js';
import { confirmDialog } from './overlay.js';
import { toast } from './toasts.js';

// Long enough to read the message and reach "Undo" with the keyboard or a screen reader.
const UNDO_MS = 10000;
// Deleting waits UNDO_MS before it reaches the PC, so "Undo" can simply cancel it (the API has no
// way to bring a deleted chat back). id -> {timer, done}
const pendingDeletes = new Map();

// Leaving the page during the Undo window still deletes the chat.
window.addEventListener('pagehide', () => {
  for (const [id, entry] of pendingDeletes) {
    entry.done = true;
    clearTimeout(entry.timer);
    fetch(`/api/chats/${encodeURIComponent(id)}`, { method: 'DELETE', credentials: 'same-origin', keepalive: true }).catch(() => {});
  }
  pendingDeletes.clear();
});

// Chats of a project that is being deleted with its chats (ui/projects.js): out of the list
// until the delete is done or undone.
const hidden = new Set();
export function hideChats(ids, hide = true) {
  for (const id of ids) {
    if (hide) hidden.add(id);
    else hidden.delete(id);
  }
  if (hide) set({ chats: state.chats.filter((c) => !hidden.has(c.id)) });
}

export function chatTitle(c) {
  return (c && typeof c.title === 'string' && c.title.trim()) || 'New chat';
}

export async function refreshChats() {
  try {
    let chats = await api.get('/api/chats');
    if (!Array.isArray(chats)) return;
    if (pendingDeletes.size || hidden.size) chats = chats.filter((c) => !pendingDeletes.has(c.id) && !hidden.has(c.id));
    // Asked every few seconds: when nothing changed, nothing is redrawn (the sidebar keeps its
    // focus, an open menu stays open).
    if (!state.chatsLoaded || JSON.stringify(chats) !== JSON.stringify(state.chats)) set({ chats, chatsLoaded: true });
    // The PC names new chats after the first message: show the new title in the top bar too.
    // (And a chat moved into or out of a project on another device.)
    const open = state.chat && chats.find((c) => c.id === state.chat.id);
    if (open && (open.title !== state.chat.title || open.starred !== state.chat.starred || (open.projectId || '') !== (state.chat.projectId || ''))) {
      Object.assign(state.chat, { title: open.title, starred: open.starred });
      if (open.projectId) state.chat.projectId = open.projectId;
      else delete state.chat.projectId;
      notify('chat');
    }
    // A thread's state and checklist change while it works: the open one shows what the list says.
    if (open && open.kind && JSON.stringify(open.thread || null) !== JSON.stringify(state.chat.thread || null)) {
      state.chat.kind = open.kind;
      if (open.thread) state.chat.thread = open.thread;
      notify('chat');
    }
  } catch {
    if (!state.chatsLoaded) set({ chatsLoaded: true });
  }
}

function patchLocal(id, patch) {
  const summary = state.chats.find((c) => c.id === id);
  if (summary) Object.assign(summary, patch);
  if (state.chat && state.chat.id === id) Object.assign(state.chat, patch);
  notify('chats', 'chat');
}

export async function setStarred(id, starred) {
  patchLocal(id, { starred });
  try {
    await api.patch(`/api/chats/${encodeURIComponent(id)}`, { starred });
  } catch (err) {
    patchLocal(id, { starred: !starred });
    toast(err.message, { kind: 'error' });
  }
}

export async function renameChat(id, title) {
  const clean = title.trim().replace(/\s+/g, ' ').slice(0, 200);
  const before = state.chats.find((c) => c.id === id)?.title ?? state.chat?.title ?? '';
  if (!clean || clean === before) return;
  patchLocal(id, { title: clean });
  try {
    await api.patch(`/api/chats/${encodeURIComponent(id)}`, { title: clean });
  } catch (err) {
    patchLocal(id, { title: before });
    toast(err.message, { kind: 'error' });
  }
}

export async function deleteChat(id) {
  const summary = state.chats.find((c) => c.id === id) || (state.chat?.id === id ? state.chat : null);
  const ok = await confirmDialog({
    title: 'Delete this chat?',
    message: `“${chatTitle(summary)}” will be deleted from all your devices.`,
    confirm: 'Delete',
    danger: true,
  });
  if (!ok || pendingDeletes.has(id)) return false;
  const index = state.chats.findIndex((c) => c.id === id);
  const saved = index >= 0 ? state.chats[index] : null;
  const wasOpen = !!(state.chat && state.chat.id === id);
  const entry = { timer: 0, done: false };
  pendingDeletes.set(id, entry);
  set({ chats: state.chats.filter((c) => c.id !== id) });
  if (wasOpen) navigate('#/new', { replace: true });

  entry.timer = setTimeout(async () => {
    if (entry.done) return;
    entry.done = true;
    try {
      await api.del(`/api/chats/${encodeURIComponent(id)}`);
    } catch (err) {
      if (err.status !== 404) {
        toast(`The chat couldn't be deleted. ${err.message}`, { kind: 'error' });
        pendingDeletes.delete(id);
        refreshChats();
        return;
      }
    }
    pendingDeletes.delete(id);
  }, UNDO_MS);

  const undo = () => {
    if (entry.done) return;
    entry.done = true;
    clearTimeout(entry.timer);
    pendingDeletes.delete(id);
    if (saved && !state.chats.some((c) => c.id === id)) {
      const chats = [...state.chats];
      chats.splice(Math.min(index, chats.length), 0, saved);
      set({ chats });
    }
    if (wasOpen) navigate(`#/chat/${encodeURIComponent(id)}`);
    refreshChats();
  };
  // With the keyboard, "Undo" would be at the far end of the page and gone before Tab gets there:
  // put the keyboard on it. With a mouse or a finger it is simply clicked.
  toast('Chat deleted', { kind: 'success', duration: UNDO_MS, action: { label: 'Undo', onClick: undo, focus: usingKeyboard() } });
  return true;
}
