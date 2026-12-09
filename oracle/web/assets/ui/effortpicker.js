// The Thinking button of the message box (next to the model button) and its menu: Auto / Off /
// Low / Medium / High for the open chat. A popover above the button on the PC, the bottom sheet on
// a phone. When the model can't think, the button is greyed (still focusable) and the menu says
// why, with "Choose a model". Words and rules: ui/effort.js.
import { h, icon, keepFocus, isPhone, coarsePointer } from './dom.js';
import { state, on } from './store.js';
import { openPopover, closePopover, menuKeys } from './overlay.js';
import { toast } from './toasts.js';
import { T, LEVELS, effortSupported, levelWords, modelLevels, chatLevel, shownLevel, setLevel } from './effort.js';

/** The button for the composer bar. Returns {el, update()}; openModelPicker() opens the model picker. */
export function effortButton({ openModelPicker }) {
  const label = h('span', { class: 'effort-btn-label' });
  const el = h('button', { type: 'button', class: 'effort-btn', 'aria-haspopup': 'menu', 'aria-expanded': 'false' },
    icon('thinking', 16), label);
  let key = '';

  function update() {
    const supported = effortSupported();
    el.hidden = !supported;
    if (!supported) return;
    const { can } = modelLevels();
    const level = shownLevel();
    const k = `${can}|${level}`;
    if (k === key) return;
    key = k;
    const word = levelWords(level).label;
    label.textContent = can ? word : '';
    label.hidden = !can;
    el.classList.toggle('is-set', can && level !== 'auto');
    el.classList.toggle('is-off', !can);
    if (can) {
      el.removeAttribute('aria-disabled');
      el.setAttribute('aria-label', `Thinking: ${word}. Change`);
      el.dataset.tip = `Thinking: ${word}`;
    } else {
      el.setAttribute('aria-disabled', 'true');
      el.setAttribute('aria-label', `Thinking. ${T.noThinking}`);
      el.dataset.tip = T.noThinking;
    }
  }

  el.addEventListener('click', () => openEffortMenu(el, { openModelPicker }));
  on('status chat draftEffort', update);
  update();
  return { el, update };
}

/** Open the menu above the button. */
export function openEffortMenu(anchor, { openModelPicker }) {
  const asSheet = isPhone() || coarsePointer();
  const list = h('div', { class: 'menu effort-menu', role: 'menu', 'aria-label': T.title });

  function render() {
    const { can, levels } = modelLevels();
    const current = shownLevel();
    const rows = [];
    if (!asSheet) rows.push(h('div', { class: 'menu-heading', role: 'presentation' }, T.title));
    // (A model that can't think: no levels, only why and the way out.)
    for (const level of LEVELS.filter((l) => can && levels.includes(l))) {
      const words = levelWords(level);
      const checked = level === current;
      const row = h('button', {
        type: 'button', class: 'menu-item effort-row', role: 'menuitemradio', 'aria-checked': String(checked),
        'data-focus-key': `effort-${level}`,
      }, h('span', { class: 'tool-text' }, h('span', { class: 'tool-label' }, words.label), h('span', { class: 'tool-help' }, words.help)),
      checked ? icon('check', 16, 'menu-check') : h('span', { class: 'effort-check-space', 'aria-hidden': 'true' }));
      row.addEventListener('click', async () => {
        // The level changes first (setLevel shows it before it waits for the PC), so the
        // button's tip is already right when the keyboard comes back to it.
        const saving = level !== chatLevel() ? setLevel(level, { onError: (message) => toast(message, { kind: 'error' }) }) : null;
        closePopover();
        await saving;
      });
      rows.push(row);
    }
    if (!can) {
      const link = h('button', { type: 'button', class: 'link-btn', 'data-menu-item': '', 'data-focus-key': 'effort-model' }, T.chooseModel);
      link.addEventListener('click', () => { closePopover(); openModelPicker(); });
      rows.push(h('div', { class: 'effort-why' }, h('p', {}, T.noThinking), link));
    } else {
      rows.push(h('div', { class: 'effort-note' }, T.footnote));
    }
    list.replaceChildren(...rows);
    pop?.reposition();
  }

  list.addEventListener('keydown', (e) => menuKeys(e, list));
  let pop = null;
  const off = on('chat status draftEffort', () => keepFocus(list, render));
  render();
  pop = openPopover(anchor, list, {
    placement: 'top-end', width: 288, label: T.title, title: T.title, className: 'effort-pop', role: 'presentation',
    onClose: off,
  });
  requestAnimationFrame(() => {
    const target = list.querySelector('.menu-item[aria-checked="true"]') || list.querySelector('.menu-item, [data-menu-item]');
    target?.focus({ preventScroll: true });
  });
  return pop;
}
