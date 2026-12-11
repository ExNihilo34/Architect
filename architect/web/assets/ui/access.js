// What this browser may do, as plain functions (no DOM, so tests/web can import them).
//
// The PC itself (auth.local) may do everything. A paired device (an iPhone, another computer) may
// not do what decides what runs on the PC or who can reach it: make pairing codes, rename or
// remove other devices, change remote access (or settle what else is shared on the PC's Tailscale
// address), install or update llama.cpp, add model folders, or change the settings in
// PC_ONLY_SETTINGS (which also hold what leaves the PC, web search, and what may act on it, screen
// control). The gateway refuses those with 403 (architect/gateway/server.py); the web app hides them
// instead of letting them fail.

/** Settings only the PC itself may change (server.py PC_ONLY_SETTINGS: keep the two the same). */
export const PC_ONLY_SETTINGS = Object.freeze([
  'enginePath', 'engineBackend', 'remoteMode', 'requireLoginOnPC', 'startAtLogin', 'appUpdates', 'engineAutoUpdate',
  'webSearch', 'webSearchDefault', 'searxngUrl',
  'screenControl', 'screenConfirm', 'screenMaxActions', 'screenMaxMinutes', 'screenKeepDays',
  'voiceDevice', 'lendMachine', 'machineName', 'lendMemory',
]);

/** The one line shown where a PC-only control would be. */
export const PC_ONLY_NOTE = 'You can change this on the PC running Architect.';

/**
 * True when this browser is the PC running Architect. Anything else (including an answer without
 * "local", which no current server sends) counts as another device, so PC-only controls stay hidden.
 */
export function onPC(auth) {
  return !!auth && auth.local === true;
}

/** May this browser rename or remove that device? On the PC: any device. Elsewhere: only itself. */
export function canManageDevice(auth, device) {
  return onPC(auth) || !!(device && device.current === true);
}

const LOOPBACK = /^(localhost|127(\.\d+){3}|\[?::1\]?)$/i;

/** False for addresses only the PC itself can open (127.0.0.1, localhost) and for anything that isn't http(s). */
export function reachableFromOtherDevices(url) {
  try {
    const u = new URL(url);
    return (u.protocol === 'http:' || u.protocol === 'https:') && !LOOPBACK.test(u.hostname);
  } catch {
    return false;
  }
}

function v1(base) {
  try {
    const u = new URL(base);
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return '';
    return `${u.origin}${u.pathname.replace(/\/+$/, '')}/v1`;
  } catch {
    return '';
  }
}

/**
 * The OpenAI-compatible base URLs to show with a new API key: this PC's own address (the page's
 * origin, e.g. http://127.0.0.1:8686) and, when remote access is on, the address other devices use
 * (Tailscale or home network). Returns [{label, url}], the PC first.
 */
export function apiBaseUrls(origin, remote) {
  const out = [];
  const here = v1(origin);
  if (here) out.push({ id: 'pc', label: 'On this PC', url: here });
  if (remote && remote.state === 'on' && remote.url && reachableFromOtherDevices(remote.url)) {
    const there = v1(remote.url);
    if (there && there !== here) {
      out.push({ id: 'remote', label: remote.mode === 'lan' ? 'From your home network' : 'From your other devices', url: there });
    }
  }
  return out;
}

/** The card's short title when something else already uses the PC's Tailscale address. */
export const REMOTE_CONFLICT_TITLE = 'The Tailscale address is already in use';

/** Where a paired device is told to settle it (it can't: the gateway refuses with 403). */
export const REMOTE_CONFLICT_PC_NOTE = 'You can sort this out on the PC running Architect, in Settings → Remote access.';

const text = (v) => (typeof v === 'string' ? v.trim() : '');

/**
 * What Settings → Remote access shows when Tailscale already shares something else on the PC's
 * address (the status carries "conflict", see docs/API.md), or null when there is no conflict.
 *
 *   summary   one or two plain sentences on what is there
 *   choices   the buttons, PC only: [{id: 'replace' | 'keep-both', label, desc, button, primary,
 *             body}], body being what to POST to /api/remote. Exactly one is primary: keeping both
 *             while the other program is running, replacing otherwise (it is probably a leftover).
 *   notes     small print under the card: [{text, command?, after?}]
 *   pcNote    on a paired device: where this is settled instead (no buttons there)
 */
export function remoteConflictView(remote, auth) {
  const c = remote && remote.mode === 'tailscale' && remote.state === 'error' ? remote.conflict : null;
  if (!c || typeof c !== 'object') return null;
  const view = { title: REMOTE_CONFLICT_TITLE, summary: text(c.summary) || text(remote.message), choices: [], notes: [], pcNote: '' };
  if (!onPC(auth)) {
    view.pcNote = REMOTE_CONFLICT_PC_NOTE;
    return view;
  }
  const target = text(c.target);
  const address = text(c.address);
  const keepUrl = text(c.keepBothUrl);
  if (c.canReplace === true && target) {
    view.choices.push({
      id: 'replace',
      label: 'Use this address for Architect',
      desc: `${c.listening === false ? 'Removes the leftover.' : 'Stops sharing what is there now through Tailscale.'} Architect will be at ${address || 'this address'}.`,
      button: 'Replace',
      body: { mode: 'tailscale', resolve: 'replace', target },
    });
  }
  if (keepUrl) {
    view.choices.push({
      id: 'keep-both',
      label: 'Give Architect its own address',
      desc: `Leaves the other one as it is. Architect will be at ${keepUrl}.`,
      button: 'Keep both',
      body: { mode: 'tailscale', resolve: 'keep-both' },
    });
  } else {
    view.notes.push({ text: 'Keeping both isn’t possible: the other Tailscale addresses of this PC are in use too.' });
  }
  const preferred = c.listening === true ? 'keep-both' : 'replace';
  const primary = view.choices.find((x) => x.id === preferred) || view.choices[0];
  for (const x of view.choices) x.primary = x === primary;
  const command = text(c.command);
  if (command) view.notes.push({ text: 'Or remove it yourself: in a terminal, run', command, after: 'then choose Tailscale again.' });
  return view;
}

/**
 * Should first-run setup close by itself? Yes once the server says setup is done (firstRun is
 * false) and this page didn't get there itself: setup was finished from the tray or another tab,
 * or a model became ready. When this page started the install or download, its own steps carry
 * on (pick the model, "You're all set") instead.
 */
export function setupDoneElsewhere(status, { ownAction = false } = {}) {
  return !!status && status.firstRun === false && !ownAction;
}
