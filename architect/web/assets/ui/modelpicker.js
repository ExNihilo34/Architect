// Model picker: popover above the composer's model button (a bottom sheet on phones).
import { api } from '../api.js';
import { h, icon, progressBar, pct, metaLine, fitInfo } from './dom.js';
import { state, set, on, navigate } from './store.js';
import { openPopover, closePopover, menuKeys } from './overlay.js';
import { toast } from './toasts.js';
import { onPC } from './access.js';

let pendingSwitch = null; // model id the user just picked; a toast follows when it is ready

export async function refreshModels() {
  try {
    const models = await api.get('/api/models');
    if (models && Array.isArray(models.models)) set({ models });
  } catch { /* keep the last list */ }
}

export async function selectModel(model) {
  pendingSwitch = model.id;
  // Optimistic: show loading at once in the button and the status line.
  const st = state.status;
  if (st) set({ status: { ...st, model: { id: model.id, name: model.name, state: 'loading', progress: 0, vision: !!model.vision } } });
  try {
    await api.post('/api/models/select', { id: model.id });
  } catch (err) {
    pendingSwitch = null;
    toast(err.message, { kind: 'error' });
  }
}

export async function unloadModel() {
  try {
    await api.post('/api/models/unload', {});
    toast('Model unloaded. Your GPU memory is free.', { kind: 'success' });
  } catch (err) {
    toast(err.message, { kind: 'error' });
  }
}

/** Watch status for the model the user picked and confirm with a toast. */
export function initModelWatch() {
  let last = '';
  on('status', () => {
    const m = state.status?.model || {};
    const key = `${m.id}|${m.state}`;
    if (key === last) return;
    const prevId = last.split('|')[0];
    last = key;
    refreshSoon();
    if (!pendingSwitch || m.id !== pendingSwitch) {
      if (pendingSwitch && m.id && m.id !== pendingSwitch && prevId === pendingSwitch) pendingSwitch = null;
      return;
    }
    if (m.state === 'loaded') {
      toast(`Switched to ${m.name}`, { kind: 'success' });
      pendingSwitch = null;
    } else if (m.state === 'failed') {
      toast(m.message || `${m.name} couldn't load. Try a smaller model.`, { kind: 'error', duration: 7000 });
      pendingSwitch = null;
    }
  });
}

let refreshTimer = null;
function refreshSoon() {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(refreshModels, 150);
}

/** Installed models in a stable, alphabetical order (the current one doesn't jump to the top). */
export function sortedModels(models) {
  return [...(models || [])].sort((a, b) => String(a.name || a.id).localeCompare(String(b.name || b.id), undefined, { numeric: true, sensitivity: 'base' }));
}

/** Why a model can't be picked, or '' when it can. */
function blockedReason(m) {
  const f = fitInfo(m);
  if (!f.blocked) return '';
  if (m.usable === false) return m.problem || 'Architect can’t load this model.';
  return 'This model needs more memory than this PC has.';
}

export function openModelPicker(anchor, { placement = 'top-end' } = {}) {
  const content = h('div', { class: 'model-picker' });
  const list = h('div', { class: 'mp-list', role: 'menu', 'aria-label': 'Models' });
  const getMore = h('button', { type: 'button', class: 'menu-item', role: 'menuitem' }, icon('download', 16), h('span', { class: 'menu-label' }, 'Get more models…'));
  const unload = h('button', { type: 'button', class: 'menu-item', role: 'menuitem' }, icon('eject', 16), h('span', { class: 'menu-label' }, 'Unload model (free GPU memory)'));
  content.append(list, h('div', { class: 'mp-foot', role: 'group' }, getMore, unload));
  getMore.addEventListener('click', () => { closePopover(); navigate('#/settings/models/download'); });
  unload.addEventListener('click', () => { closePopover(); unloadModel(); });
  content.addEventListener('keydown', (e) => menuKeys(e, content));

  let focusedOnce = false;
  function render() {
    const focusedId = document.activeElement?.dataset?.modelId;
    const cur = state.status?.model || {};
    const models = state.models?.models;
    list.replaceChildren();
    if (!models) {
      for (let i = 0; i < 3; i++) list.appendChild(h('div', { class: 'mp-row is-skeleton', 'aria-hidden': 'true' }, h('div', { class: 'mp-text' }, h('div', { class: 'skeleton-line', style: { width: `${60 - i * 10}%` } }), h('div', { class: 'skeleton-line', style: { width: '40%', marginTop: '8px', height: '8px' } }))));
    } else if (!models.length) {
      list.appendChild(h('div', { class: 'mp-empty' }, 'No models on this PC yet.', h('br'),
        onPC(state.auth) ? 'Use “Get more models…” to download one, or add the folder your models are in under Settings → Models.' : 'Use “Get more models…” to download one.'));
    } else {
      for (const m of sortedModels(models)) {
        const isCurrent = m.id === cur.id;
        const loading = isCurrent ? cur.state === 'loading' : m.state === 'loading';
        const progress = isCurrent ? cur.progress : m.progress;
        const failed = isCurrent && cur.state === 'failed';
        const blocked = blockedReason(m);
        // Unavailable models stay in the list (and reachable by keyboard) with the reason as a tooltip.
        const row = h('button', {
          type: 'button', class: `mp-row${isCurrent ? ' is-current' : ''}`, role: 'menuitemradio', 'aria-checked': String(isCurrent),
          'aria-disabled': blocked ? 'true' : undefined, 'data-tip': blocked || undefined,
          'aria-description': blocked || undefined, 'data-model-id': m.id, 'data-menu-item': '',
        },
        h('div', { class: 'mp-text' },
          h('div', { class: 'mp-name' }, m.name),
          metaLine(m, { cls: 'mp-detail', tools: true }),
          loading ? h('div', { class: 'mp-progress' }, progressBar(progress, 'warning', `Loading ${m.name}`), h('span', { class: 'tnum' }, `Loading · ${pct(progress)}`)) : null,
          failed ? h('div', { class: 'mp-failed' }, "Couldn't load. It may need more memory than your PC has free.") : null),
        isCurrent && !loading && !failed ? icon('check', 16, 'menu-check') : null);
        row.addEventListener('click', () => {
          if (blocked) return;
          closePopover();
          if (!isCurrent || failed || cur.state === 'unloaded') selectModel(m);
        });
        list.appendChild(row);
      }
    }
    unload.disabled = !(cur.id && (cur.state === 'loaded' || cur.state === 'loading' || cur.state === 'sleeping'));
    if (focusedId) list.querySelector(`[data-model-id="${CSS.escape(focusedId)}"]`)?.focus({ preventScroll: true });
    else if (!focusedOnce && models) {
      focusedOnce = true;
      (list.querySelector('.mp-row.is-current:not([aria-disabled])') || list.querySelector('.mp-row:not([aria-disabled])'))?.focus({ preventScroll: true });
    }
    pop?.reposition();
  }

  const off = on('models status', render);
  let pop = null;
  pop = openPopover(anchor, content, { placement, width: 340, title: 'Models', label: 'Choose a model', onClose: off, className: 'mp-pop' });
  render();
  refreshModels();
  return pop;
}
