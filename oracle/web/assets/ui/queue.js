// The rows of waiting messages above the message box (the words and rules: ui/queuestate.js).
import { h, icon, iconButton } from './dom.js';
import { T, queueLabel, previewOf } from './queuestate.js';

/**
 * The rows. onSendNow(item), onEdit(item, text) and onRemove(item) return promises; a row is busy
 * while its call is on its way. render(queue, generating) draws the current state and keeps a
 * row that is being edited as it is. onLeave() is called when the keyboard was in the rows and
 * there is nothing left there for it (the message box takes it).
 *
 * The keyboard stays where it was: busy buttons are aria-disabled (never disabled, which would
 * drop the focus to the page), and each redraw puts the focus back on the same control of the
 * same row. When that row went away, it goes to the same control of the next row (else the one
 * before); after "Send now", and when no row is left, to the message box.
 */
export function createQueue({ onSendNow, onEdit, onRemove, onLeave = () => {} }) {
  const label = h('div', { class: 'queue-label', id: 'queue-label' });
  const list = h('ul', { class: 'queue-list', 'aria-labelledby': 'queue-label' });
  const el = h('section', { class: 'queue', 'aria-label': T.region, hidden: true }, label, list);
  let items = [];
  let generating = false;
  let editing = null; // { id, draft }
  const busy = new Set();

  async function run(item, fn) {
    if (busy.has(item.id)) return;
    busy.add(item.id);
    draw();
    try {
      await fn();
    } finally {
      busy.delete(item.id);
      draw();
    }
  }

  /** A button of a row: aria-disabled while the row is busy, and then it ignores presses. */
  function action(btn, act, isBusy, fn) {
    btn.dataset.act = act;
    if (isBusy) btn.setAttribute('aria-disabled', 'true');
    btn.addEventListener('click', () => { if (btn.getAttribute('aria-disabled') !== 'true') fn(); });
    return btn;
  }

  function row(item) {
    const isBusy = busy.has(item.id);
    if (editing && editing.id === item.id) {
      const area = h('textarea', { class: 'queue-edit', rows: '2', 'aria-label': T.editLabel, value: editing.draft, 'data-act': 'area' });
      const fit = () => { area.style.height = 'auto'; area.style.height = `${Math.min(area.scrollHeight, 132)}px`; };
      const save = () => {
        const text = area.value;
        if (busy.has(item.id) || (!text.trim() && !(item.images || []).length)) return;
        run(item, async () => {
          const ok = await onEdit(item, text);
          if (ok !== false) editing = null;
        });
      };
      const cancel = () => { editing = null; draw(); };
      area.addEventListener('input', () => { editing.draft = area.value; fit(); });
      area.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); cancel(); }
        else if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); save(); }
      });
      const li = h('li', { class: 'queue-item is-editing', 'data-id': item.id },
        area,
        h('div', { class: 'queue-actions' },
          action(h('button', { type: 'button', class: 'btn btn-ghost btn-sm' }, T.cancel), 'cancel', false, cancel),
          action(h('button', { type: 'button', class: 'btn btn-primary btn-sm' }, T.save), 'save', isBusy, save)));
      // (The box takes the keyboard when Edit was pressed, not at every redraw: someone who has
      // moved on to the message box meanwhile keeps typing there.)
      const fresh = editing.fresh;
      editing.fresh = false;
      requestAnimationFrame(() => {
        fit();
        if (fresh && li.isConnected) {
          if (!li.contains(document.activeElement)) area.focus();
          area.setSelectionRange(area.value.length, area.value.length);
        }
      });
      return li;
    }
    const pics = Array.isArray(item.images) ? item.images.length : 0;
    const send = action(h('button', {
      type: 'button', class: 'btn btn-secondary btn-sm queue-send', 'data-tip': generating ? T.sendNowTip : T.sendNowIdleTip,
    }, icon('arrowUp', 14), T.sendNow), 'send', isBusy, () => run(item, () => onSendNow(item)));
    const edit = action(iconButton('pencil', T.edit, { size: 16, cls: 'sm' }), 'edit', isBusy, () => { editing = { id: item.id, draft: item.content || '', fresh: true }; draw(); });
    const remove = action(iconButton('x', T.remove, { size: 16, cls: 'sm' }), 'remove', isBusy, () => run(item, () => onRemove(item)));
    return h('li', { class: `queue-item${isBusy ? ' is-busy' : ''}`, 'data-id': item.id, 'aria-busy': isBusy ? 'true' : null },
      pics && (item.content || '').trim() ? h('span', { class: 'queue-pics', 'aria-label': pics === 1 ? '1 image' : `${pics} images` }, icon('image', 14)) : null,
      h('span', { class: 'queue-text' }, previewOf(item)),
      h('div', { class: 'queue-actions' }, send, edit, remove));
  }

  /** Where the keyboard is in the rows before a redraw: {id, act, ids}, or null. */
  function focusBefore() {
    const active = document.activeElement;
    if (!active || active === document.body || !list.contains(active)) return null;
    const li = active.closest('.queue-item');
    return li ? { id: li.dataset.id, act: active.dataset.act || '', ids: [...list.children].map((x) => x.dataset.id) } : null;
  }

  /** After a redraw: the same control of the same row, else of the next row, else the message box. */
  function focusAfter(was) {
    if (!was || list.contains(document.activeElement)) return;
    const rowOf = (id) => [...list.children].find((x) => x.dataset.id === id);
    // (The edit box, its Save and Cancel: once the row is a plain row again, its Edit button.)
    const act = ['area', 'save', 'cancel'].includes(was.act) ? 'edit' : was.act || 'edit';
    let li = rowOf(was.id);
    if (!li) {
      if (was.act === 'send') { onLeave(); return; } // the message went out: write the next one
      const i = was.ids.indexOf(was.id);
      li = was.ids.slice(i + 1).map(rowOf).find(Boolean) || was.ids.slice(0, i).reverse().map(rowOf).find(Boolean);
    }
    const target = li && (li.classList.contains('is-editing') ? li.querySelector('textarea') : li.querySelector(`[data-act="${act}"]`) || li.querySelector('[data-act]'));
    if (target) target.focus({ preventScroll: true });
    else onLeave();
  }

  function draw() {
    if (editing && !items.some((q) => q.id === editing.id)) editing = null;
    const was = focusBefore();
    el.hidden = items.length === 0;
    label.textContent = items.length ? queueLabel(items.length, generating) : '';
    const keep = editing && list.querySelector('.queue-item.is-editing');
    const focusedEdit = keep && keep.dataset.id === editing.id && keep.contains(document.activeElement);
    const fresh = items.map((item) => (focusedEdit && item.id === editing.id ? keep : row(item)));
    list.replaceChildren(...fresh);
    if (focusedEdit) keep.querySelector('textarea')?.focus();
    else focusAfter(was);
  }

  return {
    el,
    render(queue, isGenerating) {
      items = queue;
      generating = !!isGenerating;
      draw();
    },
    get editing() { return !!editing; },
  };
}
