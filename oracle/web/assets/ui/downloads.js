// Model downloads as the page shows them (Settings → Models → Download and first-run setup): a
// progress bar with Cancel while one runs, and the reason with "Continue download" and "Delete
// partial files" when it stopped. Status.downloads (docs/API.md) is the source.
import { api } from '../api.js';
import { h, icon, iconButton, progressBar, setProgress, fmtBytes, pct } from './dom.js';
import { state, on, navigate } from './store.js';
import { toast } from './toasts.js';

const FAILED_FALLBACK = 'The download stopped before it finished.';

/** What a download looks like on the page: 'downloading', 'failed', 'done' or '' (nothing to show). */
export function downloadState(d) {
  const s = d && d.state;
  return s === 'downloading' || s === 'failed' || s === 'done' ? s : '';
}

export const downloadFraction = (d) => (d && d.total ? Math.max(0, Math.min(1, d.done / d.total)) : 0);

export function findDownload(id) {
  return (state.status?.downloads || []).find((d) => d.id === id) || null;
}

/** Start (or continue) a download. Resolves true when the PC accepted it; shows the reason when not. */
export async function startDownload(id) {
  try {
    await api.post('/api/models/download', { id });
    return true;
  } catch (err) {
    toast(err.message, { kind: 'error' });
    return false;
  }
}

/** Cancel a running download, or delete what is left of one that stopped. */
export async function cancelDownload(id) {
  try {
    await api.post('/api/models/download/cancel', { id });
    return true;
  } catch (err) {
    toast(err.message, { kind: 'error' });
    return false;
  }
}

const isOff = (btn) => btn.getAttribute('aria-disabled') === 'true';
function setOff(btn, off) {
  if (off) btn.setAttribute('aria-disabled', 'true');
  else btn.removeAttribute('aria-disabled');
}

/**
 * The part of a model card or row that follows one download.
 *
 *   el    the controls: idle() while nothing is going on (the Download button, or "On this PC"),
 *         the progress bar with Cancel while it runs, "Continue download" and "Delete partial
 *         files" when it stopped.
 *   note  the line that says why it stopped (hidden otherwise); the caller places it.
 *
 * update(download) rebuilds the controls only when the state changes. Progress is written into the
 * existing elements, so a button that is being pressed stays under the pointer and keyboard focus
 * stays where it is; when the controls do change, focus moves to the new control in the same place
 * (to the slot itself when nothing is left to press, as after "On this PC"). A button that was
 * just pressed is therefore never given the disabled attribute, which would make the browser
 * drop the focus: it is marked aria-disabled and ignores clicks until the PC has answered.
 *
 * opts: id, name, idle(download, start) -> Element, progressText(download) -> string,
 *       sizeBytes (used until the PC knows the total), onState(state), cls,
 *       onStart() -> undo function (called before a download is requested from here).
 */
export function downloadSlot({ id, name, idle, progressText, sizeBytes = 0, onState, cls = '', onStart }) {
  const el = h('div', { class: `dl-slot ${cls}`.trim(), 'data-download': id });
  const noteText = h('span', {});
  const note = h('div', { class: 'form-error dl-note', role: 'alert', hidden: true }, icon('alert', 16), noteText);
  let key = null;
  let refs = null;
  let busy = false;

  async function start(btn) {
    if (busy || (btn && isOff(btn))) return;
    busy = true;
    if (btn) setOff(btn, true);
    const undo = onStart?.();
    const ok = await startDownload(id);
    busy = false;
    if (!ok) undo?.();
    // The PC answers with a status update, which replaces this button. If none comes, give it back.
    if (btn) setTimeout(() => { if (btn.isConnected) setOff(btn, false); }, ok ? 4000 : 0);
  }

  /** Cancel or delete, once per press. */
  const stopOn = (btn) => btn.addEventListener('click', async () => {
    if (isOff(btn)) return;
    setOff(btn, true);
    await cancelDownload(id);
    setOff(btn, false);
  });

  const text = (d) => (progressText ? progressText(d) : `${fmtBytes(d.done || 0)} of ${fmtBytes(d.total || sizeBytes)}`);

  function build(k, d) {
    refs = null;
    if (k === 'downloading') {
      const label = h('span', {}, text(d));
      const percent = h('span', {}, pct(downloadFraction(d)));
      const bar = progressBar(downloadFraction(d), '', `Downloading ${name}`);
      const cancel = iconButton('x', `Cancel download of ${name}`, { size: 16, cls: 'sm', tip: 'Cancel download' });
      stopOn(cancel);
      refs = { label, percent, bar };
      return [h('div', { class: 'dl-progress' },
        h('div', { class: 'card-progress' }, h('div', { class: 'card-progress-text' }, label, percent), bar), cancel)];
    }
    if (k === 'failed') {
      const again = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, icon('download', 14), 'Continue download');
      again.addEventListener('click', () => start(again));
      const remove = iconButton('trash', `Delete partial files of ${name}`, { size: 16, cls: 'sm', tip: 'Delete partial files' });
      stopOn(remove);
      return [h('div', { class: 'dl-failed' }, again, remove)];
    }
    return [idle(d, start)];
  }

  function update(d) {
    const k = downloadState(d);
    if (k !== key) {
      const hadFocus = el.contains(document.activeElement);
      key = k;
      el.replaceChildren(...build(k, d).filter(Boolean));
      el.dataset.state = k;
      note.hidden = k !== 'failed';
      onState?.(k);
      if (hadFocus) {
        const control = el.querySelector('button:not(:disabled), a[href]');
        if (!control) el.tabIndex = -1; // nothing to press any more: the keyboard stays at this place
        (control || el).focus({ preventScroll: true });
      }
    } else if (k === 'downloading' && refs) {
      const t = text(d);
      if (refs.label.textContent !== t) refs.label.textContent = t;
      const p = pct(downloadFraction(d));
      if (refs.percent.textContent !== p) refs.percent.textContent = p;
      setProgress(refs.bar, downloadFraction(d));
    }
    if (k === 'failed') {
      const why = (d && d.error) || FAILED_FALLBACK;
      if (noteText.textContent !== why) noteText.textContent = why;
    }
  }

  return { el, note, update, start, get state() { return key; } };
}

let watching = false;
/**
 * Say so when a download that was running stops with a problem, wherever the owner is in the app
 * (a download takes long enough that the page that started it is usually closed by then). The
 * message is short; "Show" opens the page with the reason and "Continue download". Nothing is
 * said while that download's card or row is on screen: the reason has just appeared there.
 */
export function initDownloadWatch() {
  if (watching) return;
  watching = true;
  const last = new Map(); // id -> state
  const check = () => {
    const seen = new Set();
    for (const d of state.status?.downloads || []) {
      seen.add(d.id);
      if (d.state === 'failed' && last.get(d.id) === 'downloading'
        && !document.querySelector(`.dl-slot[data-download="${CSS.escape(d.id)}"]`)) {
        toast(`${d.name || 'The model'} wasn’t downloaded.`, {
          kind: 'error', duration: 9000,
          action: { label: 'Show', onClick: () => navigate('#/settings/models/download') },
        });
      }
      last.set(d.id, d.state);
    }
    for (const id of [...last.keys()]) if (!seen.has(id)) last.delete(id);
  };
  check();
  on('status', check);
}
