// The folder dialog: choose a folder on the PC for Architect to read models from.
//
// The browser can't show the PC's folders by itself, so the PC lists them: POST /api/folders/list
// gives the sub-folders of one folder by name (and how many models lie in each), or the user's
// folders and the drives for an empty path. Only the PC itself may ask (a paired device gets 403),
// so this dialog is only ever opened on the PC. Nothing is added here: the dialog resolves the
// path that was chosen, and the caller puts it into the model-folder setting.
//
// Keyboard: the list is one Tab stop; Up/Down/Home/End move through it and a letter jumps to the
// next folder that starts with it; Enter or Right opens a folder, Left or Backspace goes up;
// Esc closes. A path can also be typed or pasted into the field (Enter opens it).
import { api } from '../api.js';
import { h, icon, iconButton } from './dom.js';
import { openModal } from './overlay.js';

/** "1 model", "3 models". */
export function modelCount(n) {
  return `${n} model${n === 1 ? '' : 's'}`;
}

/**
 * The line under the list: what choosing the folder that is open would give.
 * Returns {text, problem}; problem is true for a folder that can't be used.
 */
export function folderSummary(listing) {
  if (!listing) return { text: '', problem: false };
  if (listing.error) return { text: listing.error, problem: listing.usable !== true };
  if (listing.parent === null) return { text: 'Open the drive or folder your models are in.', problem: false };
  if (listing.usable !== true) return { text: 'This folder can’t be used.', problem: true };
  const n = Number(listing.models) || 0;
  const cut = listing.truncated ? ' Only the first folders are listed: type a path to open another one.' : '';
  return { text: (n ? `Architect sees ${modelCount(n)} in this folder.` : 'No models in this folder. Model files end in .gguf.') + cut, problem: false };
}

/** Shown while the path in the field is not the folder the list shows. */
const TYPED_HINT = 'Press Open to look inside, or use this folder as it is.';

const sameFolder = (a, b) => String(a ?? '').replace(/[\\/]+$/, '').toLowerCase() === String(b ?? '').replace(/[\\/]+$/, '').toLowerCase();

/**
 * Open the dialog. Resolves {path, models} for the folder that was chosen (models: how many the
 * PC counted in it, or null when it didn't count), or null when the dialog was closed.
 */
export function openFolderPicker({ start = '' } = {}) {
  return new Promise((resolve) => {
    let result = null;
    let listing = null; // what the PC last answered
    let seq = 0; // only the newest answer is shown
    let busy = false;
    let busyTimer = 0;
    let typed = ''; // letters typed in the list, to jump to a folder by name
    let typedAt = 0;

    const id = `dlg-${Math.random().toString(36).slice(2, 8)}`;
    const up = iconButton('arrowUp', 'Up one folder', { attrs: { 'aria-disabled': 'true' } });
    const input = h('input', { class: 'input mono', type: 'text', 'aria-label': 'Folder path', placeholder: 'Type or paste a path, e.g. D:\\AI\\Models', spellcheck: 'false', autocomplete: 'off', autocapitalize: 'off', maxlength: '1024' });
    const go = h('button', { type: 'submit', class: 'btn btn-secondary' }, 'Open');
    const bar = h('form', { class: 'add-row folder-bar' }, up, input, go);
    const list = h('div', { class: 'folder-list', role: 'group', 'aria-label': 'Folders', tabindex: '-1' });
    const status = h('p', { class: 'folder-status', role: 'status' });
    const cancel = h('button', { type: 'button', class: 'btn btn-secondary' }, 'Cancel');
    const use = h('button', { type: 'button', class: 'btn btn-primary', 'aria-disabled': 'true' }, 'Use this folder');
    const el = h('div', { class: 'dialog folder-dialog', 'aria-labelledby': id },
      h('h2', { id }, 'Choose a folder'),
      h('p', {}, 'Pick the folder your models are in. Architect reads the model files (.gguf) in it and in the folders inside it. It never changes them.'),
      bar, list, status,
      h('div', { class: 'dialog-actions' }, cancel, use));

    const items = () => [...list.querySelectorAll('.folder-item')];
    const setStop = (item) => { for (const it of items()) it.tabIndex = it === item ? 0 : -1; };
    const focusItem = (item) => {
      if (!item) return false;
      setStop(item);
      item.focus({ preventScroll: true });
      item.scrollIntoView({ block: 'nearest' });
      return true;
    };

    let refused = ''; // the typed path the PC last refused
    let statusKey = '';
    function showStatus(text, problem) {
      // The same line again is left alone, so a screen reader doesn't read it twice.
      const key = `${problem ? '!' : ''}${text}`;
      if (key === statusKey) return;
      statusKey = key;
      status.replaceChildren(...(problem ? [icon('alert', 16)] : []), h('span', {}, text));
      status.classList.toggle('is-problem', !!problem);
    }

    function draw(focusPath) {
      const inList = list.contains(document.activeElement) || document.activeElement === list;
      const rows = [];
      let kind = '';
      for (const f of listing.folders || []) {
        if (listing.parent === null && f.kind !== kind) {
          kind = f.kind;
          rows.push(h('div', { class: 'menu-heading' }, kind === 'drive' ? 'Drives' : 'Your folders'));
        }
        const n = Number(f.models) || 0;
        const item = h('button', { type: 'button', class: 'menu-item folder-item', tabindex: '-1', title: f.path },
          icon(f.kind === 'drive' ? 'drive' : 'folder', 16),
          h('span', { class: 'menu-label' }, f.name),
          n ? h('span', { class: 'badge accent' }, modelCount(n)) : null,
          icon('chevronRight', 16, 'chev'));
        item.dataset.path = f.path;
        item.addEventListener('click', () => open(f.path));
        rows.push(item);
      }
      if (!rows.length && !listing.error) rows.push(h('div', { class: 'folder-empty' }, 'No folders in here.'));
      list.replaceChildren(...rows);
      typed = ''; // another folder: what was typed for the last one doesn't count here
      list.setAttribute('aria-label', listing.parent === null ? 'Drives and folders on this PC' : `Folders in ${listing.name || listing.path}`);
      list.scrollTop = 0;
      const all = items();
      const back = focusPath ? all.find((it) => sameFolder(it.dataset.path, focusPath)) : null;
      setStop(back || all[0]);
      if (inList && !focusItem(back || all[0])) list.focus({ preventScroll: true });
      else if (back) back.scrollIntoView({ block: 'nearest' });
      input.value = listing.path || '';
      up.setAttribute('aria-disabled', String(listing.parent === null));
      syncUse();
      syncStatus();
    }

    /** A path that was typed but not opened yet (the folder "Use this folder" then means). */
    const typedPath = () => {
      const text = input.value.trim();
      return text && !sameFolder(text, listing?.path) ? text : '';
    };
    function syncUse() {
      // A typed path that the PC just refused can't be used until it is changed.
      const text = typedPath();
      const ok = text ? text !== refused : listing?.usable === true;
      use.setAttribute('aria-disabled', String(!ok));
    }
    /** The line under the list: about the folder that is open, or about the path being typed. */
    function syncStatus() {
      if (!listing || busy) return;
      const sum = typedPath() ? { text: TYPED_HINT, problem: false } : folderSummary(listing);
      showStatus(sum.text, sum.problem);
    }

    /** Ask the PC for a folder and show it. Resolves true when it is the folder now shown. */
    async function open(path, { focusPath = '' } = {}) {
      const mine = ++seq;
      busy = true;
      clearTimeout(busyTimer);
      // A local disk answers at once; say "Opening…" only when it takes a moment.
      busyTimer = setTimeout(() => { if (busy && mine === seq) showStatus('Opening…', false); }, 400);
      let out = null;
      let failed = '';
      try {
        out = await api.post('/api/folders/list', { path });
      } catch (err) {
        failed = err.message;
      }
      if (mine !== seq || closed) return false;
      busy = false;
      clearTimeout(busyTimer);
      if (!out || typeof out !== 'object' || typeof out.path !== 'string') {
        // The path isn't one (or the PC can't be reached): stay where we are and say so.
        refused = String(path).trim();
        syncUse();
        showStatus(failed || 'That folder couldn’t be opened.', true);
        return false;
      }
      refused = '';
      listing = out;
      draw(focusPath);
      return true;
    }

    const goUp = () => {
      if (!listing || listing.parent === null || busy) return;
      open(listing.parent, { focusPath: listing.path });
    };

    up.addEventListener('click', goUp);
    input.addEventListener('input', () => { syncUse(); syncStatus(); });
    el.addEventListener('keydown', (e) => {
      if (e.altKey && e.key === 'ArrowUp') { e.preventDefault(); goUp(); }
    });
    bar.addEventListener('submit', (e) => {
      e.preventDefault();
      open(input.value.trim());
    });
    list.addEventListener('focusin', (e) => {
      if (e.target.classList?.contains('folder-item')) setStop(e.target);
    });
    list.addEventListener('keydown', (e) => {
      if (e.altKey) return; // Alt+Up goes up one folder (handled by the dialog)
      const all = items();
      const i = all.indexOf(document.activeElement);
      let next = null;
      if (e.key === 'ArrowDown') next = all[Math.min(i + 1, all.length - 1)];
      else if (e.key === 'ArrowUp') next = all[Math.max(i - 1, 0)];
      else if (e.key === 'Home') next = all[0];
      else if (e.key === 'End') next = all[all.length - 1];
      else if (e.key === 'ArrowRight' && i >= 0) { e.preventDefault(); all[i].click(); return; }
      else if ((e.key === 'ArrowLeft' && !e.altKey) || e.key === 'Backspace') { e.preventDefault(); goUp(); return; }
      else if (e.key.length === 1 && e.key !== ' ' && !e.ctrlKey && !e.metaKey && !e.altKey) {
        // Typing a name jumps to it, as in a file manager.
        const now = Date.now();
        typed = now - typedAt < 700 ? typed + e.key.toLowerCase() : e.key.toLowerCase();
        typedAt = now;
        const from = typed.length === 1 ? i + 1 : Math.max(i, 0);
        const order = [...all.slice(from), ...all.slice(0, from)];
        next = order.find((it) => it.querySelector('.menu-label').textContent.toLowerCase().startsWith(typed));
        if (!next) return;
      }
      if (next) {
        e.preventDefault();
        focusItem(next);
      }
    });
    cancel.addEventListener('click', () => modal.close());
    use.addEventListener('click', async () => {
      if (busy) return;
      const text = typedPath();
      if (text && !(await open(text))) return;
      if (listing?.usable !== true) return;
      result = { path: listing.path, models: typeof listing.models === 'number' && !listing.error ? listing.models : null };
      modal.close();
    });

    let closed = false;
    const modal = openModal(el, {
      initialFocus: list,
      onClose: () => {
        closed = true;
        clearTimeout(busyTimer);
        resolve(result);
      },
    });
    open(start).then((ok) => {
      // A starting folder that is gone: begin at the list of drives instead.
      if (!ok && start && !closed) open('');
    });
  });
}
