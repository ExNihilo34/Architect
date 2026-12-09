// Tiny app state store: components subscribe to keys and re-render the parts they own.

export const state = {
  auth: null, // {authenticated, local, device, pairingRequired}
  status: null, // Status
  settings: null, // Settings
  models: null, // {current, models: Model[]}
  chats: [], // ChatSummary[]
  chatsLoaded: false,
  route: { name: 'new' }, // {name: 'new' | 'chat' | 'projects' | 'project' | 'settings', id?, tab?, sub?}
  chat: null, // the open Chat (with messages), null on a new chat
  chatStatus: 'idle', // idle | loading | ready | error
  chatError: '',
  connection: 'connecting', // connecting | ok | reconnecting | offline
  sidebarCollapsed: false,
  drawerOpen: false,
  search: '',
  draftTools: null, // {web} chosen in the "+" menu before the new chat exists (ui/toolsmenu.js)
  draftEffort: null, // the thinking level chosen before the new chat exists (ui/effort.js)
  projects: [], // ProjectSummary[] (ui/projectops.js)
  projectsLoaded: false,
  projectsError: '', // the last load failed: the pages keep what they had, greyed
  project: null, // the Project whose page is open
};

const subs = new Map();

/** Subscribe fn to one or more keys ("chats route"). Returns an unsubscribe function. */
export function on(keys, fn) {
  const list = keys.split(/\s+/).filter(Boolean);
  for (const k of list) {
    if (!subs.has(k)) subs.set(k, new Set());
    subs.get(k).add(fn);
  }
  return () => list.forEach((k) => subs.get(k)?.delete(fn));
}

/** Merge a patch into the state and notify subscribers of the changed keys (once per fn). */
export function set(patch) {
  const changed = [];
  for (const [k, v] of Object.entries(patch)) {
    if (state[k] !== v) {
      state[k] = v;
      changed.push(k);
    }
  }
  notify(...changed);
}

/** Go to a hash route ("#/chat/<id>", "#/new", "#/settings/<tab>"). */
export function navigate(hash, { replace = false } = {}) {
  if (location.hash === hash) {
    window.dispatchEvent(new HashChangeEvent('hashchange'));
    return;
  }
  if (replace) {
    history.replaceState(history.state, '', hash);
    window.dispatchEvent(new HashChangeEvent('hashchange'));
  } else {
    location.hash = hash;
  }
}

/** Notify subscribers after an in-place change (e.g. a message received a delta). */
export function notify(...keys) {
  const fns = new Set();
  for (const k of keys) for (const fn of subs.get(k) || []) fns.add(fn);
  for (const fn of fns) {
    try {
      fn(state);
    } catch (err) {
      console.warn('render failed', err); // keep the rest of the UI alive
    }
  }
}
