// Popovers, menus (bottom sheets on phones), modal dialogs and tooltips.
import { h, icon, isPhone, coarsePointer } from './dom.js';

const root = () => document.getElementById('overlay');
const appEl = () => document.getElementById('app');

// ---------------------------------------------------------------------------------------------
// Popovers and menus
// ---------------------------------------------------------------------------------------------

let current = null; // the open popover/sheet: {close}

export function closePopover() {
  current?.close();
}
export function popoverOpen() {
  return !!current;
}

function position(pop, anchor, placement) {
  const r = anchor.getBoundingClientRect();
  const overlayRect = root().getBoundingClientRect();
  const vw = overlayRect.width;
  const vh = overlayRect.height;
  const pw = pop.offsetWidth;
  const ph = pop.offsetHeight;
  const gap = 6;
  const top = r.top - overlayRect.top;
  const bottom = r.bottom - overlayRect.top;
  let [side, align] = placement.split('-');
  const spaceAbove = top - 8;
  const spaceBelow = vh - bottom - 8;
  if (side === 'top' && ph > spaceAbove && spaceBelow > spaceAbove) side = 'bottom';
  else if (side === 'bottom' && ph > spaceBelow && spaceAbove > spaceBelow) side = 'top';
  let y = side === 'top' ? top - ph - gap : bottom + gap;
  const maxH = side === 'top' ? spaceAbove - gap : spaceBelow - gap;
  if (ph > maxH) pop.style.maxHeight = `${Math.max(160, maxH)}px`;
  y = Math.max(8, Math.min(y, vh - Math.min(ph, maxH) - 8));
  let x = align === 'end' ? r.right - pw : align === 'center' ? r.left + r.width / 2 - pw / 2 : r.left;
  x = Math.max(8, Math.min(x, vw - pw - 8));
  pop.style.left = `${x}px`;
  pop.style.top = `${y}px`;
  pop.classList.toggle('from-top', side === 'bottom');
}

/**
 * Open content anchored to an element (or as a bottom sheet on phones).
 * opts: {placement: 'top-start'|'bottom-end'|..., width, sheet: bool, title, onClose, className, role}
 */
export function openPopover(anchor, content, opts = {}) {
  closePopover();
  const asSheet = opts.sheet ?? (isPhone() || coarsePointer());
  const prevFocus = document.activeElement;
  let scrim = null;
  const pop = h('div', { class: `${asSheet ? 'sheet' : 'popover'} ${opts.className || ''}`.trim(), role: opts.role || 'dialog', tabindex: '-1' });
  if (opts.label) pop.setAttribute('aria-label', opts.label);
  if (asSheet && opts.title) pop.appendChild(h('div', { class: 'sheet-title' }, opts.title));
  pop.appendChild(content);
  if (asSheet) {
    scrim = h('div', { class: 'sheet-scrim' });
    scrim.addEventListener('click', () => close());
    root().appendChild(scrim);
  } else if (opts.width) {
    pop.style.width = `${opts.width}px`;
  }
  root().appendChild(pop);
  if (!asSheet) position(pop, anchor, opts.placement || 'bottom-start');
  anchor?.setAttribute?.('aria-expanded', 'true');

  const onDown = (e) => {
    if (asSheet) return;
    if (pop.contains(e.target) || anchor?.contains?.(e.target)) return;
    close(false);
  };
  const onKey = (e) => {
    if (e.key === 'Escape') {
      e.stopPropagation();
      e.preventDefault();
      close();
    }
  };
  const onResize = () => close(false);
  setTimeout(() => document.addEventListener('pointerdown', onDown, true), 0);
  document.addEventListener('keydown', onKey, true);
  window.addEventListener('resize', onResize);

  let closed = false;
  function close(restoreFocus = true) {
    if (closed) return;
    closed = true;
    document.removeEventListener('pointerdown', onDown, true);
    document.removeEventListener('keydown', onKey, true);
    window.removeEventListener('resize', onResize);
    anchor?.setAttribute?.('aria-expanded', 'false');
    pop.remove();
    scrim?.remove();
    if (current?.pop === pop) current = null;
    opts.onClose?.();
    if (restoreFocus && prevFocus && document.contains(prevFocus)) prevFocus.focus({ preventScroll: true });
  }
  const api = { close, pop, reposition: () => !asSheet && position(pop, anchor, opts.placement || 'bottom-start'), asSheet };
  current = api;
  return api;
}

/**
 * Open a menu. items: [{label, icon, onSelect, danger, checked, disabled, kbd} | {sep: true} | {heading}]
 */
export function openMenu(anchor, items, opts = {}) {
  const list = h('div', { class: 'menu', role: 'menu' });
  for (const it of items) {
    if (it.sep) { list.appendChild(h('div', { class: 'menu-sep', role: 'separator' })); continue; }
    if (it.heading) { list.appendChild(h('div', { class: 'menu-heading' }, it.heading)); continue; }
    const btn = h('button', {
      type: 'button', role: it.checked !== undefined ? 'menuitemradio' : 'menuitem',
      class: `menu-item${it.danger ? ' danger' : ''}`, disabled: !!it.disabled,
      'aria-checked': it.checked !== undefined ? String(!!it.checked) : undefined,
    },
    it.icon ? icon(it.icon, 16) : null,
    h('span', { class: 'menu-label' }, it.label),
    it.kbd ? h('span', { class: 'kbd' }, it.kbd) : null,
    it.checked ? icon('check', 16, 'menu-check') : null);
    btn.addEventListener('click', () => {
      menu.close(!it.keepFocus);
      it.onSelect?.();
    });
    list.appendChild(btn);
  }
  list.addEventListener('keydown', (e) => menuKeys(e, list));
  const menu = openPopover(anchor, list, { placement: opts.placement || 'bottom-end', role: 'presentation', width: opts.width, title: opts.title, className: opts.className, onClose: opts.onClose });
  const first = list.querySelector('.menu-item:not(:disabled)');
  requestAnimationFrame(() => first?.focus({ preventScroll: true }));
  return menu;
}

export function menuKeys(e, list) {
  const items = [...list.querySelectorAll('.menu-item:not(:disabled), [data-menu-item]:not(:disabled)')];
  if (!items.length) return;
  const i = items.indexOf(document.activeElement);
  let next = null;
  if (e.key === 'ArrowDown') next = items[(i + 1) % items.length];
  else if (e.key === 'ArrowUp') next = items[(i - 1 + items.length) % items.length];
  else if (e.key === 'Home') next = items[0];
  else if (e.key === 'End') next = items[items.length - 1];
  else if (e.key === 'Tab') { closePopover(); return; }
  if (next) {
    e.preventDefault();
    next.focus();
  }
}

// ---------------------------------------------------------------------------------------------
// Dialogs
// ---------------------------------------------------------------------------------------------

const dialogStack = [];

function focusables(el) {
  return [...el.querySelectorAll('a[href], button:not(:disabled), input:not(:disabled), textarea:not(:disabled), select:not(:disabled), [tabindex]:not([tabindex="-1"])')]
    .filter((x) => x.offsetParent !== null || x === document.activeElement);
}

/**
 * Open a modal surface. el is the dialog element (already styled). Returns {close, requestClose}.
 * canClose() may hold a close that the person asked for (Esc, a click outside, requestClose()):
 * it resolves false to stay open, e.g. after asking about unsaved changes. close() always closes.
 */
export function openModal(el, { onClose, initialFocus, scrimClass = 'dialog-scrim', closeOnScrim = true, canClose } = {}) {
  closePopover();
  const prevFocus = document.activeElement;
  const scrim = h('div', { class: scrimClass });
  if (closeOnScrim) scrim.addEventListener('click', () => requestClose());
  el.setAttribute('role', el.getAttribute('role') || 'dialog');
  el.setAttribute('aria-modal', 'true');
  root().append(scrim, el);
  appEl()?.setAttribute('inert', '');
  const onKey = (e) => {
    if (dialogStack[dialogStack.length - 1] !== api) return;
    if (e.key === 'Escape' && !current) {
      e.preventDefault();
      requestClose();
    } else if (e.key === 'Tab') {
      const f = focusables(el);
      if (!f.length) return;
      const first = f[0];
      const last = f[f.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
  };
  document.addEventListener('keydown', onKey);
  let closed = false;
  function close() {
    if (closed) return;
    closed = true;
    document.removeEventListener('keydown', onKey);
    el.remove();
    scrim.remove();
    dialogStack.splice(dialogStack.indexOf(api), 1);
    if (!dialogStack.length) appEl()?.removeAttribute('inert');
    onClose?.();
    if (prevFocus && document.contains(prevFocus)) prevFocus.focus({ preventScroll: true });
  }
  let asking = false;
  async function requestClose() {
    if (closed || asking) return;
    if (canClose) {
      asking = true;
      let ok = false;
      try { ok = await canClose(); } finally { asking = false; }
      if (!ok) return;
    }
    close();
  }
  const api = { close, requestClose, el };
  dialogStack.push(api);
  requestAnimationFrame(() => {
    const target = (typeof initialFocus === 'function' ? initialFocus() : initialFocus) || focusables(el)[0] || el;
    target.focus({ preventScroll: true });
  });
  return api;
}

export function dialogOpen() {
  return dialogStack.length > 0;
}

/** Confirmation dialog. Resolves true when confirmed. */
export function confirmDialog({ title, message, confirm = 'OK', cancel = 'Cancel', danger = false }) {
  return new Promise((resolve) => {
    let result = false;
    const id = `dlg-${Math.random().toString(36).slice(2, 8)}`;
    const cancelBtn = h('button', { type: 'button', class: 'btn btn-secondary' }, cancel);
    const okBtn = h('button', { type: 'button', class: `btn ${danger ? 'btn-danger-fill' : 'btn-primary'}` }, confirm);
    const el = h('div', { class: 'dialog', 'aria-labelledby': id, role: 'alertdialog' },
      h('h2', { id }, title),
      message ? h('p', {}, message) : null,
      h('div', { class: 'dialog-actions' }, cancelBtn, okBtn));
    const modal = openModal(el, { onClose: () => resolve(result), initialFocus: danger ? cancelBtn : okBtn });
    cancelBtn.addEventListener('click', () => modal.close());
    okBtn.addEventListener('click', () => { result = true; modal.close(); });
  });
}

/**
 * A question with several answers, e.g. Save / Discard / Cancel.
 * buttons: [{label, value, cls}] in the order shown; the last one gets focus. Resolves the chosen
 * value, or null when the dialog is dismissed (Esc, a click outside).
 */
export function choiceDialog({ title, message, buttons }) {
  return new Promise((resolve) => {
    let result = null;
    const id = `dlg-${Math.random().toString(36).slice(2, 8)}`;
    const els = buttons.map((b) => h('button', { type: 'button', class: `btn ${b.cls || 'btn-secondary'}` }, b.label));
    const el = h('div', { class: 'dialog', 'aria-labelledby': id, role: 'alertdialog' },
      h('h2', { id }, title),
      message ? h('p', {}, message) : null,
      h('div', { class: 'dialog-actions' }, els));
    const modal = openModal(el, { onClose: () => resolve(result), initialFocus: els[els.length - 1] });
    els.forEach((b, i) => b.addEventListener('click', () => { result = buttons[i].value; modal.close(); }));
  });
}

/** Single text field dialog. Resolves the new value, or null when cancelled. */
export function promptDialog({ title, label, value = '', confirm = 'Save', placeholder = '', maxLength = 120 }) {
  return new Promise((resolve) => {
    let result = null;
    const id = `dlg-${Math.random().toString(36).slice(2, 8)}`;
    const input = h('input', { class: 'input', type: 'text', value, placeholder, maxlength: String(maxLength), 'aria-label': label || title });
    const okBtn = h('button', { type: 'submit', class: 'btn btn-primary' }, confirm);
    const cancelBtn = h('button', { type: 'button', class: 'btn btn-secondary' }, 'Cancel');
    const form = h('form', { class: 'dialog', 'aria-labelledby': id },
      h('h2', { id }, title),
      h('label', { class: 'field' }, label ? h('span', { class: 'field-label' }, label) : null, input),
      h('div', { class: 'dialog-actions' }, cancelBtn, okBtn));
    const modal = openModal(form, { onClose: () => resolve(result), initialFocus: input });
    requestAnimationFrame(() => input.select());
    cancelBtn.addEventListener('click', () => modal.close());
    form.addEventListener('submit', (e) => {
      e.preventDefault();
      const v = input.value.trim();
      if (!v) { input.focus(); return; }
      result = v;
      modal.close();
    });
  });
}

// ---------------------------------------------------------------------------------------------
// Tooltips: any element with data-tip (and optional data-kbd) gets one on hover / keyboard focus.
// ---------------------------------------------------------------------------------------------

export function initTooltips() {
  let tipEl = null;
  let timer = null;
  let target = null;
  // A redraw can take the element away under the pointer (a page that reloads itself while files
  // are read): no pointerout comes then, so a tip whose element has left the page goes with it.
  const gone = new MutationObserver(() => { if (target && !target.isConnected) hide(); });
  const hide = () => {
    clearTimeout(timer);
    timer = null;
    tipEl?.remove();
    tipEl = null;
    target = null;
    gone.disconnect();
  };
  const show = (el) => {
    hide();
    const text = el.getAttribute('data-tip');
    if (!text || !document.contains(el)) return;
    target = el;
    gone.observe(document.body, { childList: true, subtree: true });
    tipEl = h('div', { class: 'tooltip', role: 'tooltip' }, text, el.dataset.kbd ? h('span', { class: 'kbd' }, el.dataset.kbd) : null);
    if (text.length > 48) tipEl.classList.add('wrap');
    root().appendChild(tipEl);
    const r = el.getBoundingClientRect();
    const o = root().getBoundingClientRect();
    const tw = tipEl.offsetWidth;
    const th = tipEl.offsetHeight;
    let y = r.top - o.top - th - 8;
    if (y < 8) y = r.bottom - o.top + 8;
    let x = r.left + r.width / 2 - tw / 2;
    x = Math.max(8, Math.min(x, o.width - tw - 8));
    tipEl.style.left = `${x}px`;
    tipEl.style.top = `${y}px`;
  };
  document.addEventListener('pointerover', (e) => {
    if (e.pointerType === 'touch') return;
    const el = e.target.closest?.('[data-tip]');
    if (!el || el === target) return;
    hide();
    timer = setTimeout(() => show(el), 450);
  });
  document.addEventListener('pointerout', (e) => {
    const el = e.target.closest?.('[data-tip]');
    if (el && !el.contains(e.relatedTarget)) hide();
  });
  document.addEventListener('focusin', (e) => {
    const el = e.target.closest?.('[data-tip]');
    if (el && el.matches(':focus-visible')) show(el);
  });
  document.addEventListener('focusout', hide);
  document.addEventListener('pointerdown', hide, true);
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') hide(); }, true);
  document.addEventListener('scroll', hide, true);
  window.addEventListener('blur', hide);
  return hide;
}
