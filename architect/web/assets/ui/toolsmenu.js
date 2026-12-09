// The "+" menu of the message box (design 1.1): "Add pictures", the tools with their switches and
// "Tool settings"; and the pill that shows a tool is on. A popover on the PC, a bottom sheet on a
// phone. Shown only when the PC lists "tools" in Status.features (an Architect 1.0 PC gets the old
// "Add images" button).
//
// A switch belongs to the chat that is open (PATCH /api/chats/{id} {"tools": {"web": bool}}). On
// the new-chat screen it is kept here until the chat is made (state.draftTools); until then the
// setting "On in new chats" (webSearchDefault) decides, as it does on the PC for any client.
//
// Screen control adds its own row and pill (ui/screenbar.js, through addToolRow and addToolPill);
// while it is on in a chat, web search is off there and its pill is hidden (design 1.1).
import { api } from '../api.js';
import { h, icon, storage, keepFocus } from './dom.js';
import { state, set, notify, navigate, on } from './store.js';
import { openPopover, closePopover, menuKeys } from './overlay.js';
import { toast } from './toasts.js';
import { onPC } from './access.js';
import { saveSettings } from './settings.js';
import { screenArmed, T as SCREEN_T } from './screenstate.js';

export const TOOLS_TIP = 'Add pictures and tools';
const NO_PICTURES = "This model can't see pictures.";
const WEB_MASTER_OFF = 'Web search is turned off in Settings → Tools.';
const NO_TOOLS = "This model can't use tools.";
export const WEB_NOTE = 'The words the model searches for go to a search service (DuckDuckGo unless you set your own), and the sites it reads see your internet address, as when you browse. Your chats stay on this PC.';
const WEB_NOTE_PHONE = 'The PC does the searching.';

/** Does this PC's Architect have tools at all (Status.features)? */
export function hasTools() {
  const f = state.status?.features;
  return Array.isArray(f) && f.includes('tools');
}

/** The switches chosen on the new-chat screen, to send with POST /api/chats, or null. */
export function draftTools() {
  const d = state.draftTools || {};
  const out = {};
  if (typeof d.web === 'boolean') out.web = d.web;
  if (d.screen === true && screenArmed(null)) out.screen = true;
  return Object.keys(out).length ? out : null;
}

/**
 * The "tools" of POST /api/chats. With tools on the PC it is always sent, {} when no switch was
 * touched: the PC then applies "On in new chats" (webSearchDefault), as this page shows it. (An
 * app from before 2.0 sends no "tools", and the PC leaves web search off for it.) Without tools
 * on the PC: null, nothing to send.
 */
export function newChatTools() {
  const tools = draftTools();
  return hasTools() ? tools || {} : tools;
}

export function resetDraftTools() {
  if (state.draftTools) set({ draftTools: null });
}

const isDraft = (chat) => !chat || !!chat._draft;

/**
 * Web search for the chat that is open (or the one being started): {on, switchOn, master}.
 * switchOn: the chat's switch; master: the setting webSearch; on: it really searches.
 */
export function webState() {
  if (!hasTools()) return { on: false, switchOn: false, master: false };
  const master = state.settings?.webSearch !== false;
  const chat = state.chat;
  const switchOn = isDraft(chat)
    ? (state.draftTools?.web ?? state.settings?.webSearchDefault === true)
    : chat.tools?.web === true;
  return { on: switchOn && master && !screenArmed(chat), switchOn, master };
}

/** Why the web search row can't be used now: null, or {text, link} ("model": Choose a model). */
export function webBlocked() {
  if (screenArmed()) return { text: SCREEN_T.webRow };
  if (state.settings?.webSearch === false) return { text: WEB_MASTER_OFF };
  if (state.status?.model?.tools === false) return { text: NO_TOOLS, link: 'model' };
  return null;
}

/** Turn web search on or off for the open chat (or the chat about to be made). */
export async function setWeb(on) {
  const chat = state.chat;
  if (isDraft(chat)) {
    set({ draftTools: { ...(state.draftTools || {}), web: on } });
    return true;
  }
  const prev = chat.tools;
  chat.tools = { ...(chat.tools || {}), web: on };
  notify('chat');
  try {
    const fresh = await api.patch(`/api/chats/${encodeURIComponent(chat.id)}`, { tools: { web: on } });
    if (state.chat === chat && fresh && typeof fresh.tools === 'object') {
      chat.tools = fresh.tools;
      notify('chat');
    }
    return true;
  } catch (err) {
    if (state.chat === chat) {
      chat.tools = prev;
      notify('chat');
    }
    toast(err.message, { kind: 'error' });
    return false;
  }
}

// Other tools (screen control) add their row here: fn(ctx) returns an element or null.
const extraRows = [];
export function addToolRow(fn) {
  extraRows.push(fn);
}

// ... and their pill: fn() returns {key, nodes} while the tool is on, else null.
const extraPills = [];
export function addToolPill(fn) {
  extraPills.push(fn);
}

/** A row of the menu for a tool: icon, label and help, the switch on the right, and why not. */
export function toolRow({ id, iconName, label, help, checked, blocked, onToggle, onLink }) {
  const reasonId = `tool-why-${id}`;
  const sw = h('span', { class: 'switch', 'aria-hidden': 'true', role: 'presentation' });
  sw.setAttribute('aria-checked', String(!!checked));
  const btn = h('button', {
    type: 'button', class: 'menu-item tool-row', role: 'menuitemcheckbox', 'aria-checked': String(!!checked),
    'aria-disabled': blocked ? 'true' : undefined, 'aria-describedby': blocked ? reasonId : undefined, 'data-focus-key': `tool-${id}`,
  }, icon(iconName, 18), h('span', { class: 'tool-text' }, h('span', { class: 'tool-label' }, label), h('span', { class: 'tool-help' }, help)), sw);
  btn.addEventListener('click', () => {
    if (btn.getAttribute('aria-disabled') === 'true') return;
    onToggle(btn.getAttribute('aria-checked') !== 'true');
  });
  const out = [btn];
  if (blocked) {
    const why = h('div', { class: 'tool-why', id: reasonId }, blocked.text);
    if (blocked.link === 'model' && onLink) {
      const link = h('button', { type: 'button', class: 'link-btn', 'data-menu-item': '', 'data-focus-key': `tool-${id}-link` }, 'Choose a model');
      link.addEventListener('click', () => onLink(blocked.link));
      why.append(' ', link);
    }
    out.push(why);
  }
  return out;
}

/**
 * Open the menu above the "+" button. onPictures(): choose pictures; openModelPicker(anchor):
 * the model picker (from "Choose a model").
 */
export function openToolsMenu(anchor, { onPictures, openModelPicker }) {
  const list = h('div', { class: 'menu tools-menu', role: 'menu', 'aria-label': TOOLS_TIP });
  let noteShown = false;
  let showNote = false;

  function render() {
    const vision = !!state.status?.model?.vision;
    const pics = h('button', {
      type: 'button', class: 'menu-item', role: 'menuitem', 'data-focus-key': 'tool-pictures',
      'aria-disabled': vision ? undefined : 'true', 'aria-describedby': vision ? undefined : 'tool-why-pictures',
    }, icon('image', 18), h('span', { class: 'menu-label' }, 'Add pictures'));
    pics.addEventListener('click', () => {
      if (pics.getAttribute('aria-disabled') === 'true') return;
      closePopover();
      onPictures();
    });
    const web = webState();
    const blocked = webBlocked();
    const rows = [pics, vision ? null : h('div', { class: 'tool-why', id: 'tool-why-pictures' }, NO_PICTURES),
      h('div', { class: 'menu-sep', role: 'separator' }), h('div', { class: 'menu-heading', role: 'presentation' }, 'Tools'),
      ...toolRow({
        id: 'web', iconName: 'globe', label: 'Web search', help: 'Look things up on the internet',
        checked: web.switchOn && web.master && !screenArmed(), blocked,
        onToggle: async (next) => {
          if (next && storage('webNoteSeen') !== '1') showNote = true;
          await setWeb(next);
        },
        onLink: () => { closePopover(); openModelPicker(); },
      })];
    if (showNote && web.switchOn) rows.push(webNote());
    for (const fn of extraRows) {
      const extra = fn({ close: closePopover });
      if (extra) rows.push(...[].concat(extra));
    }
    const settingsItem = h('button', { type: 'button', class: 'menu-item', role: 'menuitem', 'data-focus-key': 'tool-settings' },
      icon('sliders', 18), h('span', { class: 'menu-label' }, 'Tool settings'));
    settingsItem.addEventListener('click', () => { closePopover(); navigate('#/settings/tools'); });
    rows.push(h('div', { class: 'menu-sep', role: 'separator' }), settingsItem);
    list.replaceChildren(...rows.filter(Boolean));
    pop?.reposition();
  }

  /** The first time web search is switched on (in this browser): what leaves the PC. */
  function webNote() {
    noteShown = true;
    // Another device (a phone): its searches are made by the PC, from the PC's internet address.
    const note = h('div', { class: 'tool-note', role: 'note' }, h('p', {}, onPC(state.auth) ? WEB_NOTE : `${WEB_NOTE} ${WEB_NOTE_PHONE}`));
    if (onPC(state.auth)) {
      const keep = state.settings?.webSearchDefault === true;
      const box = h('button', { type: 'button', class: 'tool-check', role: 'menuitemcheckbox', 'aria-checked': String(keep), 'data-menu-item': '', 'data-focus-key': 'tool-keep' },
        h('span', { class: 'check-box', 'aria-hidden': 'true' }, icon('check', 14)), 'Keep it on in new chats');
      box.addEventListener('click', () => {
        const next = box.getAttribute('aria-checked') !== 'true';
        box.setAttribute('aria-checked', String(next));
        saveSettings({ webSearchDefault: next }).catch(() => box.setAttribute('aria-checked', String(!next)));
      });
      note.appendChild(box);
    }
    return note;
  }

  list.addEventListener('keydown', (e) => menuKeys(e, list));
  let pop = null;
  const off = on('chat status settings draftTools', () => keepFocus(list, render));
  render();
  pop = openPopover(anchor, list, {
    placement: 'top-start', width: 320, label: TOOLS_TIP, className: 'tools-pop', role: 'presentation',
    onClose: () => {
      off();
      if (noteShown) storage('webNoteSeen', '1');
    },
  });
  requestAnimationFrame(() => list.querySelector('.menu-item:not([aria-disabled="true"])')?.focus({ preventScroll: true }));
  return pop;
}

/**
 * The pills of the tools that are on, for the message box's bottom row. A text pill with an x on
 * wide windows, a round icon on narrow ones (CSS picks). Returns {el, update()}.
 */
export function toolPills() {
  const el = h('span', { class: 'tool-pills' });
  let key = '';
  function update() {
    const web = webState();
    const extras = extraPills.map((fn) => fn()).filter(Boolean);
    const k = [web.on ? 'web' : '', ...extras.map((x) => x.key)].join('|');
    if (k === key) return;
    key = k;
    const kids = extras.flatMap((x) => x.nodes);
    if (web.on) {
      const x = h('button', { type: 'button', class: 'tool-pill-x', 'aria-label': 'Turn off web search', 'data-tip': 'Turn off' }, icon('x', 16));
      x.addEventListener('click', () => setWeb(false));
      const roundBtn = h('button', { type: 'button', class: 'tool-pill is-icon only-phone', 'aria-label': 'Web search is on. Turn off', 'data-tip': 'Web search is on. Turn off' }, icon('globe', 16));
      roundBtn.addEventListener('click', () => setWeb(false));
      kids.push(h('span', { class: 'tool-pill only-desktop' }, icon('globe', 16), h('span', { class: 'tool-pill-label' }, 'Web search'), x), roundBtn);
    }
    keepFocus(el, () => el.replaceChildren(...kids));
    el.hidden = !kids.length;
  }
  update();
  return { el, update };
}
