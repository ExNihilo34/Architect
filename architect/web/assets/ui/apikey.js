// "Create an API key" (Settings → Connect iPhone, on the PC only).
//
// An API key lets another app on this PC or the user's network (an editor, a script) use Architect
// through the OpenAI-compatible API (/v1). It is a paired device of kind "api": the PC makes an
// API-only pairing code and redeems it at once with the name the user typed. /api/pair sets no
// cookie for an API key, so this browser stays signed in as itself. The key is shown once, in this
// dialog, and the web app never stores it anywhere.
import { api } from '../api.js';
import { h, icon, copyText } from './dom.js';
import { openModal } from './overlay.js';
import { state } from './store.js';
import { toast } from './toasts.js';
import { apiBaseUrls } from './access.js';

export const DEFAULT_KEY_NAME = 'API key';
const MAX_NAME = 64; // the server's limit for device names

/** A text button that copies, then says "Copied" for a moment. */
function copyTextButton(getText, label, ariaLabel) {
  const btn = h('button', { type: 'button', class: 'btn btn-secondary btn-sm', 'aria-label': ariaLabel }, icon('copy', 14), h('span', {}, label));
  let timer = 0;
  btn.addEventListener('click', async () => {
    if (await copyText(getText())) {
      clearTimeout(timer);
      btn.replaceChildren(icon('check', 14), h('span', {}, 'Copied'));
      timer = setTimeout(() => btn.replaceChildren(icon('copy', 14), h('span', {}, label)), 1500);
    } else {
      toast("Couldn't copy. Select the text and copy it instead.", { kind: 'error' });
    }
  });
  return btn;
}

function copyIconButton(getText, label) {
  const btn = h('button', { type: 'button', class: 'icon-btn sm', 'aria-label': label, 'data-tip': label }, icon('copy', 16));
  btn.addEventListener('click', async () => {
    if (await copyText(getText())) {
      btn.replaceChildren(icon('check', 16));
      setTimeout(() => btn.replaceChildren(icon('copy', 16)), 1500);
    } else {
      toast("Couldn't copy. Select the text and copy it instead.", { kind: 'error' });
    }
  });
  return btn;
}

/**
 * Open the dialog. onCreated(device) is called once the key exists (even if the dialog was closed
 * while it was being made), so the device list can show it.
 */
export function openApiKeyDialog({ onCreated } = {}) {
  const titleId = `dlg-${Math.random().toString(36).slice(2, 8)}`;
  const el = h('div', { class: 'dialog api-key-dialog', 'aria-labelledby': titleId });
  let closed = false;

  // ---- step 1: name it ----------------------------------------------------------------------
  const input = h('input', { class: 'input', type: 'text', value: DEFAULT_KEY_NAME, maxlength: String(MAX_NAME), 'aria-label': 'Name', autocomplete: 'off', spellcheck: 'false' });
  const error = h('div', { class: 'form-error', role: 'alert', hidden: true });
  const cancel = h('button', { type: 'button', class: 'btn btn-secondary' }, 'Cancel');
  const create = h('button', { type: 'submit', class: 'btn btn-primary' }, 'Create key');
  const form = h('form', {},
    h('h2', { id: titleId }, 'Create an API key'),
    h('p', {}, 'A key lets another app on your network use Architect through the OpenAI API, like an editor or a script.'),
    h('label', { class: 'field' }, h('span', { class: 'field-label' }, 'Name'), input,
      h('span', { class: 'field-hint' }, 'So you can tell it apart in your list of devices later.')),
    error,
    h('div', { class: 'dialog-actions' }, cancel, create));
  el.appendChild(form);
  // Not closed by a click beside it: once the key is showing, that click would lose it for good.
  const modal = openModal(el, { closeOnScrim: false, initialFocus: input, onClose: () => { closed = true; } });
  requestAnimationFrame(() => input.select());
  cancel.addEventListener('click', () => modal.close());

  const showError = (message) => {
    error.replaceChildren(icon('alert', 16), h('span', {}, message));
    error.hidden = false;
  };

  let busy = false;
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (busy) return;
    const name = input.value.trim() || DEFAULT_KEY_NAME;
    busy = true;
    error.hidden = true;
    input.disabled = true;
    create.disabled = true;
    create.replaceChildren(h('span', { class: 'spinner', 'aria-hidden': 'true' }), 'Creating…');
    let result = null;
    try {
      // An API-only code, redeemed right away: the person never needs to see it.
      const code = await api.post('/api/devices/pair-code', { kind: 'api' });
      result = await api.post('/api/pair', { code: code.code, name, kind: 'api' });
    } catch (err) {
      busy = false;
      if (closed) return;
      input.disabled = false;
      create.disabled = false;
      create.replaceChildren('Create key');
      showError(err.message);
      input.focus({ preventScroll: true });
      return;
    }
    onCreated?.(result.device);
    if (!closed) showKey(result.token, result.device || { name });
  });

  // ---- step 2: show the key once -------------------------------------------------------------
  function showKey(token, device) {
    const keyCode = h('code', { class: 'secret' }, token);
    const urls = apiBaseUrls(location.origin, state.status?.remote);
    const done = h('button', { type: 'button', class: 'btn btn-primary' }, 'Done');
    done.addEventListener('click', () => modal.close());
    const copyKey = copyTextButton(() => token, 'Copy', 'Copy API key');
    el.replaceChildren(
      h('h2', { id: titleId }, 'Your new API key'),
      h('p', {}, `In the other app, paste this key where it asks for an API key, and use ${urls.length > 1 ? 'one of the base URLs' : 'the base URL'} below. It’s listed under Paired devices as “${device.name || DEFAULT_KEY_NAME}”.`),
      h('div', { class: 'warn-card', role: 'note' }, icon('warning', 16), h('div', {}, 'You won’t see this key again. Anyone with it can use your AI.')),
      h('div', { class: 'field' }, h('span', { class: 'field-label' }, 'API key'), h('div', { class: 'secret-row' }, keyCode, copyKey)),
      urls.length ? h('div', { class: 'field' }, h('span', { class: 'field-label' }, 'Base URL'),
        h('div', { class: 'url-list' }, urls.map((u) => h('div', { class: 'url-item', 'data-url': u.id },
          h('div', { class: 'url-item-text' }, h('div', { class: 'url-item-label' }, u.label), h('code', {}, u.url)),
          copyIconButton(() => u.url, u.id === 'pc' ? 'Copy the address for this PC' : 'Copy the address for other devices'))))) : null,
      h('div', { class: 'dialog-actions' }, done));
    requestAnimationFrame(() => copyKey.focus({ preventScroll: true }));
  }

  return modal;
}
