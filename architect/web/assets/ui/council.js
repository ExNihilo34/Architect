// The council (Architect 0.2; the words and rules are in ui/councilstate.js): the switch of a chat (a
// row of the "+" menu and a pill, like web search), the dialog that chooses its models, the group in
// Settings → Models, and the row above a council reply that shows what each member answered.
//
// The switch belongs to the chat that is open (PATCH /api/chats/{id} {"council": bool}). On the
// new-chat screen it is kept in state.draftTools.council until the chat is made (POST /api/chats
// {"council": true}).
import { api } from '../api.js';
import { renderMarkdown } from '../markdown.js';
import { h, icon, keepFocus, metaLine, fitInfo } from './dom.js';
import { state, set, notify, on } from './store.js';
import { openModal } from './overlay.js';
import { toast } from './toasts.js';
import { addToolRow, addToolPill, toolRow } from './toolsmenu.js';
import { saveSettings } from './settings.js';
import { refreshModels, sortedModels } from './modelpicker.js';
import { T, hasCouncil, answersOf, councilLabel, memberText, memberDot, councilMembers, seated, toggleMember } from './councilstate.js';

// ---------------------------------------------------------------------------------------------
// The switch of a chat
// ---------------------------------------------------------------------------------------------

/** Is the council switched on in the open chat (or the one about to be made)? */
export function councilOn() {
  const chat = state.chat;
  if (!chat || chat._draft) return state.draftTools?.council === true;
  return chat.council === true;
}

/** What POST /api/chats gets: {council: true} when it was switched on before the chat existed. */
export function newChatCouncil() {
  return state.draftTools?.council === true && hasCouncil(state.status) ? { council: true } : {};
}

/** Switch the council on or off for the open chat (or the chat about to be made). */
export async function setCouncil(next) {
  const chat = state.chat;
  if (!chat || chat._draft) {
    set({ draftTools: { ...(state.draftTools || {}), council: next } });
    return true;
  }
  const prev = chat.council === true;
  const show = (v) => { if (v) chat.council = true; else delete chat.council; };
  show(next);
  notify('chat');
  try {
    const fresh = await api.patch(`/api/chats/${encodeURIComponent(chat.id)}`, { council: next });
    if (state.chat === chat && fresh && typeof fresh === 'object') {
      show(fresh.council === true);
      notify('chat');
    }
    return true;
  } catch (err) {
    if (state.chat === chat) {
      show(prev);
      notify('chat');
    }
    toast(err.message, { kind: 'error' });
    return false;
  }
}

function names(list) {
  const n = list.map((m) => m.name);
  if (n.length <= 1) return n.join('');
  return `${n.slice(0, -1).join(', ')} and ${n[n.length - 1]}`;
}

function councilRow({ close }) {
  if (!hasCouncil(state.status)) return null;
  const members = seated(state.settings, state.models?.models, state.status?.model?.id);
  const isOn = councilOn();
  const help = members.length ? `${names(members)} answer first, then yours sums up` : T.help;
  const rows = toolRow({
    id: 'council', iconName: 'council', label: T.row, help, checked: isOn, blocked: null,
    onToggle: async (next) => {
      if (next && !members.length) {
        close();
        openCouncilDialog({ onSaved: (ids) => { if (ids.length) setCouncil(true); } });
        return;
      }
      await setCouncil(next);
    },
  });
  const choose = h('button', { type: 'button', class: 'link-btn tool-link', 'data-menu-item': '', 'data-focus-key': 'tool-council-choose' },
    members.length ? 'Change the council’s models' : T.choose);
  choose.addEventListener('click', () => { close(); openCouncilDialog(); });
  rows.push(h('div', { class: 'tool-why' }, choose));
  return rows;
}

function councilPill() {
  if (!hasCouncil(state.status) || !councilOn()) return null;
  const off = () => setCouncil(false);
  const x = h('button', { type: 'button', class: 'tool-pill-x', 'aria-label': T.off, 'data-tip': 'Turn off' }, icon('x', 16));
  x.addEventListener('click', off);
  const round = h('button', { type: 'button', class: 'tool-pill is-icon only-phone', 'aria-label': T.pillPhone, 'data-tip': T.pillPhone }, icon('council', 16));
  round.addEventListener('click', off);
  return { key: 'council', nodes: [h('span', { class: 'tool-pill only-desktop' }, icon('council', 16), h('span', { class: 'tool-pill-label' }, T.pill), x), round] };
}

// ---------------------------------------------------------------------------------------------
// Choosing the models
// ---------------------------------------------------------------------------------------------

/** The dialog that chooses the council's models (Settings.councilModels). onSaved(ids) after a save. */
export function openCouncilDialog({ onSaved } = {}) {
  if (!state.models) refreshModels();
  let ids = null; // (the ticks, from the settings when the models are known)
  const list = h('div', { class: 'council-pick', role: 'group', 'aria-label': 'Models on the council' });
  const error = h('div', { class: 'form-error', role: 'alert', hidden: true });
  const chairLine = h('p', { class: 'dialog-note', hidden: true });
  const save = h('button', { type: 'button', class: 'btn btn-primary' }, 'Save');
  const cancel = h('button', { type: 'button', class: 'btn btn-secondary' }, 'Cancel');

  function usable() {
    return sortedModels(state.models?.models || []).filter((m) => m.usable !== false);
  }
  function render() {
    const models = usable();
    if (ids === null && state.models) {
      const known = new Set(models.map((m) => m.id));
      ids = (state.settings?.councilModels || []).filter((id) => known.has(id));
    }
    const current = state.status?.model?.id || '';
    const chair = models.find((m) => m.id === current);
    chairLine.hidden = !chair;
    chairLine.textContent = chair ? T.chairNote(chair.name) : '';
    if (!state.models) {
      list.replaceChildren(h('div', { class: 'skeleton-block', style: { height: '48px' } }));
      return;
    }
    if (!models.length) {
      list.replaceChildren(h('p', { class: 'row-desc' }, T.none));
      return;
    }
    keepFocus(list, () => list.replaceChildren(...models.map((m) => {
      const ticked = (ids || []).includes(m.id);
      const blocked = !ticked && fitInfo(m).blocked; // (too big even with your other machines)
      const btn = h('button', {
        type: 'button', class: 'council-pick-item', role: 'checkbox', 'aria-checked': String(ticked), 'data-focus-key': `pick-${m.id}`,
        'aria-disabled': blocked ? 'true' : undefined,
      }, h('span', { class: 'check-box', 'aria-hidden': 'true' }, icon('check', 14)),
      h('span', { class: 'council-pick-text' }, h('span', { class: 'council-pick-name' }, m.name),
        m.id === current ? h('span', { class: 'council-pick-meta' }, 'The model you chat with now') : metaLine(m, { cls: 'council-pick-meta' })));
      btn.addEventListener('click', () => {
        if (blocked) return;
        const next = toggleMember(ids || [], m.id, !ticked);
        if (!next) {
          error.textContent = T.tooMany;
          error.hidden = false;
          return;
        }
        error.hidden = true;
        ids = next;
        render();
      });
      return btn;
    })));
  }

  const box = h('div', { class: 'dialog council-dialog', 'aria-labelledby': 'council-title' },
    h('h2', { id: 'council-title' }, T.dialogTitle),
    h('p', {}, T.dialogIntro),
    list, chairLine, error,
    h('p', { class: 'dialog-note' }, T.slow),
    h('div', { class: 'dialog-actions' }, cancel, save));
  const off = on('models status settings', render);
  render();
  const dlg = openModal(box, { initialFocus: list.querySelector('button') || save, onClose: off });
  cancel.addEventListener('click', () => dlg.close());
  save.addEventListener('click', async () => {
    save.disabled = true;
    try {
      await saveSettings({ councilModels: ids || [] });
    } catch {
      save.disabled = false;
      return; // (saveSettings showed why)
    }
    dlg.close();
    onSaved?.(ids || []);
  });
  return dlg;
}

/** Settings → Models → Council (kit: the settings page's row and group). */
export function councilSettings(ctx, kit) {
  if (!hasCouncil(state.status)) return null;
  const box = h('div', {});
  let key = '';
  function render() {
    const list = councilMembers(state.settings, state.models?.models, state.status?.model?.id);
    const k = JSON.stringify([list, !!state.models]);
    if (k === key) return;
    key = k;
    const choose = h('button', { type: 'button', class: 'btn btn-secondary btn-sm', 'data-focus-key': 'council-choose' }, icon('council', 14), T.choose);
    choose.addEventListener('click', () => openCouncilDialog());
    const shown = list.map((m) => (m.missing ? `${m.name} (not on this PC any more)` : m.chair ? `${m.name} (writes the reply while it’s the chosen model)` : m.name));
    keepFocus(box, () => box.replaceChildren(kit.group('Council', [
      kit.row({ label: shown.length ? shown.join(', ') : T.empty, desc: T.settingsDesc, control: choose }),
    ], { note: T.slow })));
  }
  render();
  ctx.watch('settings models status', render);
  return box;
}

// ---------------------------------------------------------------------------------------------
// Above a council reply: what each member answered
// ---------------------------------------------------------------------------------------------

const opened = new Set(); // message ids whose council row is open
const shownAnswers = new Set(); // "<message id>/<index>" of answers shown in full

/** The council row of an assistant message: {el, update(message, live)}. */
export function councilBlock() {
  // (Classes of its own, styled like the Thinking row: a reply can have both rows.)
  const label = h('span', { class: 'council-label' });
  const toggle = h('button', { type: 'button', class: 'council-toggle', 'aria-expanded': 'false' },
    h('span', { class: 'council-icon' }, icon('council', 16)), label, icon('chevronRight', 14, 'chev'));
  const list = h('div', { class: 'council-list', hidden: true });
  const el = h('div', { class: 'council', hidden: true }, toggle, list);
  let msg = null;
  let live = false;
  let key = '';
  toggle.addEventListener('click', () => {
    if (!msg) return;
    if (opened.has(msg.id)) opened.delete(msg.id);
    else opened.add(msg.id);
    key = '';
    update(msg, live);
  });

  function member(a, i) {
    const id = `${msg.id}/${i}`;
    const full = shownAnswers.has(id);
    const hasText = !!(a.content || '').trim();
    const head = h('button', { type: 'button', class: 'council-member-head', 'aria-expanded': String(full && hasText), disabled: hasText ? undefined : '', 'data-focus-key': `council-${i}` },
      h('span', { class: `dot ${memberDot(a)}`.trim(), 'aria-hidden': 'true' }),
      h('span', { class: 'council-member-name' }, a.modelName || a.modelId),
      h('span', { class: `council-member-state${a.status === 'error' ? ' is-error' : ''}` }, memberText(a)),
      hasText ? icon('chevronRight', 14, 'chev') : null);
    head.addEventListener('click', () => {
      if (shownAnswers.has(id)) shownAnswers.delete(id);
      else shownAnswers.add(id);
      key = '';
      update(msg, live);
    });
    const out = h('div', { class: 'council-member' }, head);
    if (full && hasText) {
      const body = h('div', { class: 'md council-answer' });
      try {
        body.innerHTML = renderMarkdown(a.content);
      } catch {
        body.textContent = a.content;
      }
      out.appendChild(body);
    }
    return out;
  }

  function update(m, isLive) {
    msg = m;
    live = !!isLive;
    const answers = answersOf(m);
    const k = JSON.stringify([m.id, live, opened.has(m.id), answers.map((a, i) => [a.status, (a.content || '').length, a.error, a.ms, shownAnswers.has(`${m.id}/${i}`)])]);
    if (k === key) return;
    key = k;
    el.hidden = !answers.length;
    if (!answers.length) return;
    const lab = councilLabel(answers, live);
    label.textContent = lab.text;
    label.classList.toggle('is-live', lab.live);
    const isOpen = opened.has(m.id);
    toggle.setAttribute('aria-expanded', String(isOpen));
    list.hidden = !isOpen;
    if (isOpen) keepFocus(list, () => list.replaceChildren(...answers.map(member)));
  }

  return { el, update };
}

// ---------------------------------------------------------------------------------------------
// Start
// ---------------------------------------------------------------------------------------------

let started = false;

/** Add the council's row and pill to the "+" menu. Once, when the app's shell is built. */
export function initCouncilUI() {
  if (started) return;
  started = true;
  addToolRow(councilRow);
  addToolPill(councilPill);
}
