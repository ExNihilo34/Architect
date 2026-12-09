// Pairing screen ("Connect to Architect"): shown when this device isn't paired with the PC yet.
import { api } from '../api.js';
import { h, icon, mark, isIOS } from './dom.js';
import { startRain } from '../rain.js';
import { formatCode, editCode } from './paircode.js';

function defaultDeviceName() {
  const ua = navigator.userAgent;
  if (/iPad/.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)) return 'iPad';
  if (/iPhone|iPod/.test(ua)) return 'iPhone';
  if (/Android/.test(ua)) return 'Android phone';
  return 'Browser';
}

/** Pair this device. Resolves {token, device}; throws ApiError with a friendly message. */
export async function pairDevice(code, name) {
  try {
    return await api.post('/api/pair', { code: formatCode(code), name: name.trim() || defaultDeviceName(), kind: 'browser' });
  } catch (err) {
    if (err.status === 400) err.message = err.message && !/^Something went wrong/.test(err.message) ? err.message : "That code didn't work or has expired. Make a new one on your PC in Settings → Connect iPhone.";
    if (err.status === 429) err.message = 'Too many tries. Wait a few minutes, then try again.';
    throw err;
  }
}

// Where to find a code. On the PC itself (with "Require pairing on this PC" on) the page can't make
// one, but the tray icon can.
export const HINT_DEVICE = 'On your PC, open Architect and go to Settings → Connect iPhone to see the code.';
export const HINT_PC = 'On this PC, right-click the Architect icon in the taskbar and choose Connect iPhone… to see a code.';

/**
 * Mount the pairing screen into container. opts: {code, autoSubmit, onPaired(result), rain, local}
 * (local: this is the PC itself, from /api/auth). Returns {destroy()}.
 */
export function mountPairing(container, { code = '', autoSubmit = false, onPaired, rain = true, rainStrength = 'quiet', local = false }) {
  const canvas = h('canvas', { class: 'rain', 'aria-hidden': 'true' });
  const codeInput = h('input', {
    class: 'input code-input', id: 'pair-code', type: 'text', inputmode: 'text', autocomplete: 'one-time-code',
    autocapitalize: 'characters', autocorrect: 'off', spellcheck: 'false', maxlength: '9', placeholder: 'XXXX-XXXX',
    value: formatCode(code), 'aria-describedby': 'pair-msg',
  });
  const nameInput = h('input', { class: 'input', id: 'pair-name', type: 'text', value: defaultDeviceName(), maxlength: '60', autocomplete: 'off' });
  // One reserved line under the code: a hint, replaced by the error (so nothing below moves).
  const hintEl = h('span', { class: 'field-hint' }, local ? HINT_PC : HINT_DEVICE);
  const errorEl = h('div', { class: 'form-error', id: 'pair-error', role: 'alert', hidden: true });
  const msgEl = h('div', { class: 'field-msg', id: 'pair-msg' }, hintEl, errorEl);
  const submitBtn = h('button', { type: 'submit', class: 'btn btn-primary btn-lg btn-block' }, 'Connect');
  const form = h('form', { novalidate: true },
    h('label', { class: 'field', for: 'pair-code' }, h('span', { class: 'field-label' }, 'Pairing code'), codeInput),
    msgEl,
    h('label', { class: 'field', for: 'pair-name' }, h('span', { class: 'field-label' }, 'Name for this device'), nameInput),
    submitBtn);
  const screen = h('div', { class: 'screen', role: 'main' },
    canvas,
    h('div', { class: 'screen-inner pair' },
      mark(44),
      h('h1', {}, 'Connect to Architect'),
      h('p', { class: 'lead' }, 'Enter the code shown on your PC to use Architect on this device.'),
      form));
  container.replaceChildren(screen);
  const anim = startRain(canvas, { enabled: rain, level: rainStrength === 'full' ? 'full' : 'quiet' });

  let busy = false;
  const setBusy = (b) => {
    busy = b;
    submitBtn.disabled = b;
    submitBtn.replaceChildren(...(b ? [h('span', { class: 'spinner', 'aria-hidden': 'true' }), 'Connecting…'] : ['Connect']));
  };
  const showError = (msg) => {
    errorEl.hidden = !msg;
    hintEl.hidden = !!msg;
    errorEl.replaceChildren(...(msg ? [icon('alert', 16), h('span', {}, msg)] : []));
    codeInput.classList.toggle('is-invalid', !!msg);
    codeInput.setAttribute('aria-invalid', String(!!msg));
  };

  let lastCode = codeInput.value;
  codeInput.addEventListener('input', (e) => {
    const typed = codeInput.value;
    const deleted = { deleteContentBackward: 'backward', deleteContentForward: 'forward' }[e.inputType] || '';
    const next = editCode(typed, codeInput.selectionStart ?? typed.length, { before: lastCode, deleted });
    if (next.value !== typed) {
      codeInput.value = next.value;
      codeInput.setSelectionRange(next.caret, next.caret);
    }
    lastCode = next.value;
    if (!errorEl.hidden) showError('');
  });

  async function submit() {
    if (busy) return;
    const c = formatCode(codeInput.value);
    if (c.replace('-', '').length !== 8) {
      showError('Enter the 8-character code shown on your PC.');
      codeInput.focus();
      return;
    }
    showError('');
    setBusy(true);
    try {
      const result = await pairDevice(c, nameInput.value);
      anim.stop();
      onPaired(result);
    } catch (err) {
      setBusy(false);
      showError(err.message);
      codeInput.focus();
      codeInput.select();
    }
  }
  form.addEventListener('submit', (e) => {
    e.preventDefault();
    submit();
  });

  if (autoSubmit && formatCode(code).length === 9) submit();
  else requestAnimationFrame(() => (isIOS ? null : codeInput.focus()));

  return { destroy: () => anim.stop(), showError };
}
