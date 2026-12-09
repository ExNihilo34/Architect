// Architect's own updates (Status.appUpdate, see architect/selfupdate.py): the words Settings → About
// shows, and the one-time notices in the app ("Architect was updated to 2.2.0", "2.2.0 is ready").
// Nothing here touches the page (no imports), so tests/web/updates.test.mjs runs it in Node.

/** "5 min ago" (as dom.js's timeAgo, which needs a page). */
function timeAgo(iso, now) {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return '';
  const m = Math.round(Math.max(0, now - t) / 60000);
  if (m < 1) return 'just now';
  if (m < 60) return `${m} min ago`;
  const hr = Math.round(m / 60);
  if (hr < 24) return `${hr} hour${hr === 1 ? '' : 's'} ago`;
  const d = Math.round(hr / 24);
  return `${d} day${d === 1 ? '' : 's'} ago`;
}

export const UPDATE_MODES = Object.freeze([
  { value: 'auto', label: 'Automatically', desc: 'Architect downloads new versions and installs them when it isn’t busy. It restarts by itself, which takes about half a minute. Your chats, settings and models are kept.' },
  { value: 'ask', label: 'Ask me', desc: 'Architect downloads new versions and tells you. You choose when to install them.' },
  { value: 'off', label: 'Off', desc: 'Architect doesn’t look for new versions. You can still check by hand.' },
]);

/** What changes the Updates section's shape (progress only moves its bar). */
export function updateKey(u = {}) {
  return [u.state, u.latest, u.skipped, u.message, u.checkedAt, u.updatedFrom, u.mode, u.canInstall].join('|');
}

/** The sentence under "Architect 2.1.1" in Settings → About → Updates: {text, kind: '' | 'err'}. */
export function updateLine(u = {}, now = Date.now()) {
  const checked = u.checkedAt ? ` Last checked ${timeAgo(u.checkedAt, now)}.` : '';
  const problem = u.message ? { text: u.message, kind: 'err' } : null;
  switch (u.state) {
    case 'checking':
      return { text: 'Looking for a new version…', kind: '' };
    case 'downloading':
      return { text: `Downloading Architect ${u.latest || ''}…`.replace(' …', '…'), kind: '' };
    case 'installing':
      return { text: `Installing Architect ${u.latest || ''}. Architect closes and opens again by itself in a moment.`.replace('  ', ' '), kind: '' };
    case 'available':
    case 'ready': {
      if (problem) return problem;
      if (u.skipped) return { text: `You went back from ${u.latest}, so it isn’t installed by itself. Install it when you’re ready.`, kind: '' };
      if (u.mode === 'auto' && u.canInstall) {
        return { text: u.state === 'ready'
          ? `Architect ${u.latest} is downloaded and checked. It installs itself the next time Architect isn’t busy, or now if you like.`
          : `Architect ${u.latest} is out. Architect downloads it and installs it when it isn’t busy.`, kind: '' };
      }
      return { text: u.state === 'ready' ? `Architect ${u.latest} is downloaded, checked and ready to install.` : `Architect ${u.latest} is out.`, kind: '' };
    }
    default: {
      if (problem) return problem;
      const back = u.updateKind === 'rollback' && u.updatedFrom ? `Went back from ${u.updatedFrom}.` : '';
      if (back) return { text: `${back}${checked}`, kind: '' };
      return { text: `You have the newest version.${checked}`, kind: '' };
    }
  }
}

/**
 * The one-time notice for a status, or null: after an update ("Architect was updated to 2.2.0"),
 * and when a new version is waiting for the owner (mode "ask", or "auto" that can't install).
 * ``seen(key)`` says whether that notice was shown before on this device.
 */
export function updateNotice(u = {}, seen = () => false, now = Date.now()) {
  if (u.updatedFrom && u.updatedAt && u.updateKind !== 'rollback') {
    const recent = now - Date.parse(u.updatedAt) < 3 * 24 * 3600 * 1000;
    const key = `updated:${u.current}`;
    if (recent && !seen(key)) return { key, text: `Architect was updated to ${u.current}.`, action: 'What’s new' };
  }
  if ((u.state === 'available' || u.state === 'ready') && u.latest && !u.skipped && !(u.mode === 'auto' && u.canInstall)) {
    const key = `available:${u.latest}`;
    if (!seen(key)) return { key, text: `Architect ${u.latest} is available.`, action: 'See what’s new' };
  }
  return null;
}

/**
 * Whether this page runs older code than the PC now serves: Architect was updated (or went back) while
 * the page stayed open, so it should load again. ``first`` is the version the page started with.
 */
export function pageOutdated(first, status) {
  const now = status?.app?.version;
  return !!(first && now && now !== first);
}

/**
 * Show updateNotice() as a toast, once per device, and load the page again once the PC runs another
 * version of Architect (right away when nothing would be lost: no dialog and no text being typed;
 * otherwise a toast offers it). The helpers come from store.js, toasts.js and dom.js.
 */
export function initUpdateNotices({ on, state, toast, navigate, storage, canReloadNow = () => true, reload = () => location.reload() }) {
  const seen = (key) => storage(`update.${key}`) === '1';
  let first = state.status?.app?.version || '';
  let offered = false;
  const check = () => {
    if (!first) first = state.status?.app?.version || '';
    if (pageOutdated(first, state.status)) {
      if (canReloadNow()) { reload(); return; }
      if (!offered) {
        offered = true;
        toast(`Architect is now version ${state.status.app.version}. Reload to use it.`, { kind: 'info', duration: 600000, action: { label: 'Reload', onClick: reload } });
      }
      return;
    }
    const n = updateNotice(state.status?.appUpdate || {}, seen);
    if (!n) return;
    storage(`update.${n.key}`, '1');
    toast(n.text, { kind: 'info', duration: 10000, action: { label: n.action, onClick: () => navigate('#/settings/about') } });
  };
  on('status', check);
  if (state.status) check(); // (the first status may have come before the app was built)
}
