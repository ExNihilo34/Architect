// Main column: top bar, conversation (streaming, markdown, thinking, actions), new-chat empty state
// with the greeting decode, and the composer dock. Architect 2.2: message actions (copy, edit, retry,
// versions, thumbs up and down, read aloud, delete; ui/msgstate.js) and voice conversations (the
// panel of ui/talk.js takes the place of the message box while one is going on).
import { api, readSSE } from '../api.js';
import { renderMarkdown, renderMarkdownBlocks, normalizeMarkdown } from '../markdown.js';
import { PACE, newReveal, feedReveal, revealStep, revealAll, gateAt, gateOpen } from './typewriter.js';
import { startRain, rainLevel } from '../rain.js';
import { h, icon, mark, iconButton, clear, fmtNumber, greetingFor, kbd, copyText, announce, isIOS, isStandalone, isPhone, reducedMotion, storage, coarsePointer } from './dom.js';
import { state, set, on, notify, navigate } from './store.js';
import { openMenu, openPopover, confirmDialog } from './overlay.js';
import { toast } from './toasts.js';
import { createComposer, modelInfo } from './composer.js';
import { stepsOf, sourcesOf, noticesOf, mergeStep, mergeSources, timeline, workLabel, summaryParts, stepLine, sourceList,
  sourcesRow, fitSourcesRow, noticeList as noticeLines, decorate, allowedAddresses, guardsLinks, stepIcon } from './steps.js';
import { webState, newChatTools, resetDraftTools } from './toolsmenu.js';
import { effortBody, effortSupported, chatLevel, adoptLevel, resetDraftEffort, retryLabel, isLevel } from './effort.js';
import { chatTitle, setStarred, renameChat, deleteChat, refreshChats } from './chatops.js';
import { projectsSupported, projectName } from './projectops.js';
import { openMoveDialog, filesOnChat } from './projects.js';
import { createQueue } from './queue.js';
import { queueOf, T as QUEUE_T } from './queuestate.js';
import { mountArtifactPanel } from './artifacts.js';
import { parseArtifacts, titleKey, kindOf } from './artifactparse.js';
import { kindOf as chatKind, architectNote, canRegenerate, stateOf as threadState, T as THREAD_T } from './threadstate.js';
import { createThreadBar, noteEl, onThreadChange } from './threads.js';
import { T as MSG_T, REASONS, MAX_NOTE, actionsFor, versionsOf, versionText, versionLabel, reactionOf, reactionBody, deleteText, withoutMessage } from './msgstate.js';
import { T as TALK_T, sentences, scriptLanguage, readAloudShown, speechAction } from './talkstate.js';
import { Speaker } from './speaker.js';
import { createTalk } from './talk.js';
import { screenRunning, T as SCREEN_T } from './screenstate.js';
import { councilBlock, newChatCouncil } from './council.js';
import { mergeCouncil } from './councilstate.js';

const SUGGESTIONS = [
  { icon: 'book', label: 'Explain a concept', text: 'Explain this concept in simple terms: ' },
  { icon: 'code', label: 'Write code', text: 'Write code that ' },
  { icon: 'fileText', label: 'Summarize text', text: 'Summarize this text:\n\n' },
  { icon: 'lightbulb', label: 'Brainstorm ideas', text: 'Brainstorm ideas for ' },
];

const FRIENDLY_ERRORS = {
  Interrupted: 'This reply was interrupted before it finished.',
};

// The notice of a stopped screen run (design 1.4); with it, "Stopped" is not shown as well.
const SCREEN_STOPPED = 'Screen control stopped:';

// Shown under a reply the PC marks "truncated": the model ran out of room in the middle of it.
const CUT_OFF_NOTE = 'This reply was cut off because the chat reached the model’s context size. Start a new chat or raise the context size in the model’s settings.';

// The PC sends something on a chat stream at least every 20 s (a ping when nothing else). Silence for
// this long means the connection died without saying so (the phone changed networks, the PC slept).
const STREAM_IDLE_MS = 50000;

let localSeq = 0;
const localId = (p) => `local-${p}-${++localSeq}`;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const ARTIFACT_MD = Object.freeze({ artifacts: true }); // a reply's text: artifacts are drawn as cards

const blockTpl = document.createElement('template');
/** The element for one block of rendered Markdown (markup from markdown.js only). */
function blockElement(html) {
  blockTpl.innerHTML = html;
  return blockTpl.content.firstElementChild;
}

/**
 * Makes `old` the same as `fresh` while keeping every node that didn't change: text that grew has
 * the new letters added to its text node, so a selection in the reply survives and nothing that
 * stayed the same is laid out again. `caret` (the streaming dot) is not part of the text: it is
 * left where it is.
 */
function patch(old, fresh, caret) {
  for (const a of [...old.attributes]) if (!fresh.hasAttribute(a.name)) old.removeAttribute(a.name);
  for (const a of fresh.attributes) if (old.getAttribute(a.name) !== a.value) old.setAttribute(a.name, a.value);
  let o = old.firstChild;
  let f = fresh.firstChild;
  while (f) {
    const nextF = f.nextSibling;
    if (o === caret && o) o = o.nextSibling;
    if (!o) {
      old.insertBefore(f, caret && caret.parentNode === old ? caret : null);
    } else if (o.nodeType !== f.nodeType || o.nodeName !== f.nodeName) {
      const nextO = o.nextSibling;
      old.replaceChild(f, o);
      o = nextO;
    } else {
      if (o.nodeType === Node.TEXT_NODE) {
        if (f.data.startsWith(o.data)) {
          if (f.data.length > o.data.length) o.appendData(f.data.slice(o.data.length));
        } else o.data = f.data;
      } else if (o.nodeType === Node.ELEMENT_NODE && !o.isEqualNode(f)) {
        patch(o, f, caret);
      }
      o = o.nextSibling;
    }
    f = nextF;
  }
  while (o) {
    const nextO = o.nextSibling;
    if (o !== caret) old.removeChild(o);
    o = nextO;
  }
}

export function createMain({ openModelPicker, toggleSidebar, openDrawer, pairTip }) {
  // ---- top bar ---------------------------------------------------------------------------
  const menuBtn = iconButton('menu', 'Open chats', { cls: 'only-phone', onClick: () => openDrawer() });
  const expandBtn = iconButton('sidebar', 'Open sidebar', { cls: 'only-desktop', kbd: kbd('mod', 'B'), onClick: () => toggleSidebar() });
  const newBtnDesktop = iconButton('compose', 'New chat', { cls: 'only-desktop', kbd: kbd('mod', 'shift', 'O'), onClick: () => newChat() });
  const newBtnPhone = iconButton('compose', 'New chat', { cls: 'only-phone', onClick: () => newChat() });
  // With the sidebar collapsed, the mark stays visible at the top left (desktop).
  const topMark = h('a', { class: 'topbar-mark only-desktop', href: '#/new', 'aria-label': 'Architect, new chat', hidden: true }, mark(18));
  const titleText = h('span', {});
  const titleBtn = h('button', { type: 'button', class: 'topbar-title', 'data-tip': 'Rename' }, titleText);
  const titleMenuBtn = iconButton('chevronDown', 'Chat options', { size: 16, cls: 'sm title-chevron', tip: 'Chat options', attrs: { 'aria-haspopup': 'menu' } });
  // Connection problems show in the banner under the top bar (one indicator, not three); this pill
  // only says that the app is being used from another device.
  const remotePill = h('span', { class: 'conn-pill only-desktop', hidden: true, 'data-tip': 'Connected to your PC from this device' }, icon('globe', 14), 'Remote');
  const topLeft = h('div', { class: 'topbar-left' }, menuBtn, topMark, expandBtn, newBtnDesktop);
  // A chat in a project: "Project name / Chat title", the name links back to the project.
  const crumbLink = h('a', { class: 'topbar-project', href: '#/' });
  const crumb = h('span', { class: 'topbar-crumb', hidden: true }, crumbLink, h('span', { class: 'topbar-sep', 'aria-hidden': 'true' }, '/'));
  const topbar = h('header', { class: 'topbar' }, topLeft, crumb, titleBtn, titleMenuBtn, h('div', { class: 'topbar-right' }, remotePill, newBtnPhone));

  const banner = h('div', { class: 'banner', role: 'status', hidden: true });
  // A thread's state, checklist and question (or the project chat's threads), above the conversation.
  const threadBar = createThreadBar();

  // ---- thread ----------------------------------------------------------------------------
  const thread = h('div', { class: 'thread', role: 'log', 'aria-label': 'Conversation' });
  // Room under the conversation that lets a turn's message stay at the top of the page while its
  // reply is shorter than the page (see "where the page is" below).
  const endSpace = h('div', { class: 'end-space', 'aria-hidden': 'true' });
  const scroller = h('div', { class: 'scroller scroll' }, thread, endSpace);

  // ---- empty state -----------------------------------------------------------------------
  const greetingFinal = h('span', { class: 'greeting-final' });
  const greeting = h('h1', { class: 'greeting' }, greetingFinal);
  const hero = h('div', { class: 'hero' }, mark(28), greeting);
  const chips = h('div', { class: 'chips', role: 'group', 'aria-label': 'Suggestions' });
  for (const s of SUGGESTIONS) {
    const chip = h('button', { type: 'button', class: 'chip' }, icon(s.icon, 16), s.label);
    chip.addEventListener('click', () => composer.setText(s.text));
    chips.appendChild(chip);
  }
  const foot = h('div', { class: 'empty-foot' });

  // ---- composer dock ---------------------------------------------------------------------
  const composer = createComposer({ onSend: send, onStop: stop, openModelPicker, busy: () => sending, onFiles: (files) => filesOnChat(files), onQueue: queueMessage, onTalk: startTalk });
  // Messages waiting to be sent after the reply (docs/API.md, "Waiting messages"), above the box.
  const queueRows = createQueue({ onSendNow: sendQueuedNow, onEdit: editQueued, onRemove: removeQueued, onLeave: () => composer.focus() });
  // A voice conversation (ui/talk.js): while one is going on, its panel takes the message box's place.
  const talk = createTalk({
    send: (text, onAssistant) => sendSpoken(text, onAssistant),
    stopReply: () => stop(),
    generating: () => !!state.chat?.generating || sending,
    onStart: () => { composer.el.hidden = true; dock.classList.add('is-talking'); },
    onEnd: () => {
      composer.el.hidden = false;
      dock.classList.remove('is-talking');
      composer.update();
      composer.focus();
    },
  });
  const jumpBtn = h('button', { type: 'button', class: 'jump-btn', 'aria-label': 'Scroll to the latest message', 'data-tip': 'Jump to latest', hidden: true }, icon('arrowDown', 16));
  const dock = h('div', { class: 'dock' }, h('div', { class: 'dock-inner' }, jumpBtn, queueRows.el, composer.el, talk.el, composer.statusEl));

  // The background animation (rain.js): behind the new-chat screen and in the margins of a
  // conversation; app.css keeps it out from behind the text.
  const rainCanvas = h('canvas', { class: 'rain rain-main', 'aria-hidden': 'true' });
  let rainAnim = null;
  let rainKey = '';
  const syncRain = () => {
    const level = rainLevel(state.settings);
    if (level === rainKey) return;
    rainKey = level;
    rainAnim?.stop();
    main.dataset.rain = level;
    rainAnim = startRain(rainCanvas, { enabled: level !== 'off', level });
  };

  const main = h('main', { class: 'main is-empty', id: 'main' },
    rainCanvas, topbar, banner, threadBar.el, scroller,
    h('div', { class: 'empty-spacer top' }), hero, dock, chips, foot, h('div', { class: 'empty-spacer bottom' }));
  composer.attachDropTarget(main);

  // ---- state for rendering ---------------------------------------------------------------
  const nodes = new Map(); // message id -> node
  const expanded = new Set(); // message ids with thinking expanded
  let renderLimit = Infinity;
  let frame = 0;
  let frameAsked = 0; // when the frame that is on its way was asked for
  let stream = null;
  // The reply that is being written out letter by letter (ui/typewriter.js), at most one:
  // { id, content, reasoning }, with a reveal for each of the two texts. null: every reply is
  // shown in full, as it arrives.
  let typing = null;
  let instant = false; // Stop was pressed: what still arrives of this reply is shown as it comes
  const afterDraw = []; // things to do once the reply is on screen in full ("Reply finished.")
  // Where each tool step of a reply came in: message id -> step id -> gate (typewriter.js, gateAt).
  // A step is drawn once the text and thinking that arrived before it are on screen.
  const gates = new Map();
  // A message (or a retry) is on its way to the PC and the reply hasn't started there yet. Until it
  // has, the PC has nothing to stop or to stream, so Stop is remembered and applied afterwards.
  let sending = false;
  let pendingStop = false;
  let opening = null; // the chat being loaded by openChat (a promise), null when none is
  let ownUntil = 0; // until then, news about the open chat in the chat list is this page's own doing

  // The conversation's scrollbar gutters (one on each side) narrow its text column; the composer
  // below has no scrollbar, so it gets the same amount as padding and both share their edges.
  const syncGutter = () => {
    if (scroller.offsetWidth > 0) main.style.setProperty('--sb-gutter', `${Math.max(0, (scroller.offsetWidth - scroller.clientWidth) / 2)}px`);
  };
  if (typeof ResizeObserver !== 'undefined') new ResizeObserver(syncGutter).observe(scroller);

  // ---- top bar rendering -----------------------------------------------------------------
  let renaming = false;
  function renderTopbar() {
    const chat = state.chat;
    const inChat = state.route.name === 'chat' && !!chat;
    const collapsed = state.sidebarCollapsed;
    expandBtn.hidden = !collapsed;
    newBtnDesktop.hidden = !collapsed;
    topMark.hidden = !collapsed;
    const own = inChat ? chatKind(chat) : '';
    if (!renaming) {
      titleBtn.hidden = !inChat;
      titleMenuBtn.hidden = !inChat || own === 'project-chat';
      titleText.textContent = inChat ? chatTitle(chat) : '';
      titleBtn.disabled = own === 'project-chat';
      if (own === 'project-chat') titleBtn.removeAttribute('data-tip');
      else titleBtn.dataset.tip = 'Rename';
    }
    threadBar.render(inChat ? chat : null);
    const box = composer.el.querySelector('.composer-input');
    const words = own === 'project-chat' ? THREAD_T.placeholder
      : own === 'thread' ? (threadState(chat) === 'waiting' ? 'Type your answer' : 'Write to this thread') : 'How can I help you today?';
    if (box && box.placeholder !== words) box.placeholder = words;
    const project = inChat && chat.projectId && projectsSupported() ? state.projects.find((p) => p.id === chat.projectId) : null;
    crumb.hidden = !project || renaming;
    topbar.classList.toggle('in-project', !!project);
    if (project) {
      crumbLink.textContent = projectName(project);
      crumbLink.href = `#/project/${encodeURIComponent(project.id)}`;
      crumbLink.setAttribute('aria-label', `Project: ${projectName(project)}`);
    }
    const conn = state.connection;
    remotePill.hidden = !(state.auth && state.auth.local === false) || conn === 'reconnecting' || conn === 'offline';
  }

  function startRenameTitle() {
    const chat = state.chat;
    if (!chat || renaming) return;
    renaming = true;
    crumb.hidden = true;
    const input = h('input', { class: 'topbar-title-input', value: chatTitle(chat), 'aria-label': 'Chat name', maxlength: '200' });
    titleBtn.hidden = true;
    titleMenuBtn.hidden = true;
    titleBtn.after(input);
    let done = false;
    const finish = (save) => {
      if (done) return;
      done = true;
      renaming = false;
      if (save) renameChat(chat.id, input.value);
      input.remove();
      renderTopbar();
    };
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); finish(true); }
      else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); finish(false); }
    });
    input.addEventListener('blur', () => finish(true));
    input.focus();
    input.select();
  }

  function openTitleMenu(anchor) {
    const chat = state.chat;
    if (!chat) return;
    openMenu(anchor, [
      { label: chat.starred ? 'Unstar' : 'Star', icon: chat.starred ? 'starFilled' : 'star', onSelect: () => setStarred(chat.id, !chat.starred) },
      { label: 'Rename', icon: 'pencil', keepFocus: true, onSelect: () => startRenameTitle() },
      projectsSupported() && !chatKind(chat) ? { label: 'Move to project…', icon: 'folder', onSelect: () => openMoveDialog(chat) } : null,
      { sep: true },
      { label: 'Delete', icon: 'trash', danger: true, onSelect: () => deleteChat(chat.id) },
    ].filter(Boolean), { placement: 'bottom-start', title: chatTitle(chat) });
  }
  titleBtn.addEventListener('click', () => (isPhone() ? openTitleMenu(titleBtn) : startRenameTitle()));
  titleMenuBtn.addEventListener('click', () => openTitleMenu(titleMenuBtn));

  function renderBanner() {
    const conn = state.connection;
    banner.hidden = !(conn === 'reconnecting' || conn === 'offline');
    if (banner.hidden) return;
    banner.classList.toggle('is-offline', conn === 'offline');
    banner.replaceChildren(
      conn === 'offline' ? h('span', { class: 'dot err' }) : h('span', { class: 'spinner', 'aria-hidden': 'true' }),
      conn === 'offline' ? "Can't reach Architect on your PC. Retrying…" : 'Reconnecting…');
  }

  // ---- empty state -----------------------------------------------------------------------
  let decodeRun = 0;
  function decodeGreeting() {
    const text = greetingFor(state.settings?.userName);
    greetingFinal.textContent = text;
    greeting.querySelector('.greeting-scramble')?.remove();
    greetingFinal.classList.remove('is-hidden');
    if (reducedMotion()) return;
    const run = ++decodeRun;
    const layer = h('span', { class: 'greeting-scramble', 'aria-hidden': 'true' });
    greeting.appendChild(layer);
    greetingFinal.classList.add('is-hidden');
    const glyphs = '0123456789ABCDEFGHJKLMNPQRSTUVWXYZ#$%&*+=<>';
    const t0 = performance.now();
    const dur = 450;
    const tick = (now) => {
      if (run !== decodeRun) return;
      const p = Math.min(1, (now - t0) / dur);
      const resolved = Math.floor(p * text.length);
      if (p >= 1) {
        layer.remove();
        greetingFinal.classList.remove('is-hidden');
        return;
      }
      layer.textContent = text.slice(0, resolved);
      const rest = h('span', { class: 'g-glyph' });
      let s = '';
      for (let i = resolved; i < text.length; i++) s += text[i] === ' ' ? ' ' : glyphs[(Math.random() * glyphs.length) | 0];
      rest.textContent = s;
      layer.appendChild(rest);
      requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  }

  function renderFoot() {
    foot.replaceChildren();
    if (pairTip() && isIOS && !isStandalone() && storage('tipDismissed') !== '1') {
      const close = iconButton('x', 'Dismiss tip', { size: 14, onClick: () => { storage('tipDismissed', '1'); renderFoot(); } });
      foot.appendChild(h('div', { class: 'tip' }, icon('share', 16), h('span', {}, 'Tip: tap Share → Add to Home Screen to use Architect like an app.'), close));
    } else if (webState().on) {
      foot.append(icon('globe', 12), 'Runs on your PC. Web search is on: search words go to the internet.');
    } else {
      foot.append(icon('lock', 12), 'Runs privately on your PC.');
    }
  }

  function renderMode() {
    const empty = state.route.name !== 'chat' && !state.chat;
    const wasEmpty = main.classList.contains('is-empty');
    main.classList.toggle('is-empty', empty);
    // The message box is taller on the new-chat screen: size it again for the view it is in now.
    if (empty !== wasEmpty) composer.autosize();
    if (empty && !wasEmpty) {
      decodeGreeting();
      renderFoot();
    }
    jumpBtn.hidden = true;
  }

  // ---- where the page is ------------------------------------------------------------------
  // The page doesn't follow the end of a reply while it is written, so the reply can be read from
  // its start while the rest is still coming. A turn (a message sent, a retry, an edit, a waiting
  // message that goes out) starts with the person's message moved to the top of the page; the
  // reply grows below it and the page stays where it is. Under a reply that is shorter than the
  // page, blank space keeps the message where it was put; it shrinks as the reply grows. Opening
  // a chat shows its end (or, while a reply is being written, the turn being written). "Jump to
  // latest" shows when the end is out of view, and goes there once.
  const END_PX = 48; // within this of the end, the end counts as in view
  const ANCHOR_GAP = 16; // above the turn's message
  let anchor = null; // the turn's message (its element) that the page keeps room for, or null
  let spaceH = 0;
  let landing = null; // a chat was just opened: 'end' or 'turn', until it has been drawn in full
  let jumpingUntil = 0; // "Jump to latest" is on its way there: the button stays away meanwhile

  /** Where an element starts in the conversation (pixels from its top). */
  function topOf(el) {
    return el.getBoundingClientRect().top - scroller.getBoundingClientRect().top - scroller.clientTop + scroller.scrollTop;
  }

  /** Where the conversation's text ends (the blank space under it not counted). */
  function contentEnd() {
    return endSpace.offsetTop;
  }

  /** The page position that shows the turn at its top: its message, or for a long message, the
   *  last part of it with the reply starting in the upper half. */
  function anchorTop() {
    let want = topOf(anchor) - ANCHOR_GAP;
    const reply = anchor.nextElementSibling;
    if (reply) want = Math.max(want, topOf(reply) - Math.round(scroller.clientHeight * 0.4));
    return Math.max(0, Math.round(want));
  }

  /** Size the blank space under the conversation for the anchored turn. Returns the turn's page position (or null). */
  function fitSpace() {
    let top = null;
    let need = 0;
    if (anchor && !anchor.isConnected) anchor = null; // (deleted, or written again)
    if (anchor && scroller.clientHeight > 0) {
      top = anchorTop();
      need = Math.max(0, Math.ceil(top + scroller.clientHeight - contentEnd()));
    }
    if (need !== spaceH) {
      spaceH = need;
      endSpace.style.height = need ? `${need}px` : '';
    }
    return top;
  }

  /** A turn starts: its message goes to the top of the page and its reply grows below it. */
  function anchorTurn(el, smooth = true) {
    if (!el || !el.isConnected) return;
    anchor = el;
    const top = fitSpace();
    if (top !== null) scroller.scrollTo({ top, behavior: smooth && !reducedMotion() ? 'smooth' : 'auto' });
    updateJump();
  }

  /** Let go of the anchored turn (another chat, a new chat). */
  function dropAnchor() {
    anchor = null;
    landing = null;
    fitSpace();
  }

  function atEnd() {
    return contentEnd() - scroller.scrollTop - scroller.clientHeight < END_PX;
  }

  function scrollToEnd(smooth = false) {
    scroller.scrollTo({ top: Math.max(0, contentEnd() - scroller.clientHeight), behavior: smooth && !reducedMotion() ? 'smooth' : 'auto' });
  }

  function updateJump() {
    jumpBtn.hidden = !state.chat?.messages?.length || main.classList.contains('is-empty') || performance.now() < jumpingUntil || atEnd();
  }

  /** A chat was just opened: show its end, or the turn that is being written in it. */
  function land() {
    if (landing === 'turn' && !anchor) {
      const lastUser = [...thread.children].reverse().find((el) => el.classList.contains('msg-user'));
      if (lastUser) anchor = lastUser;
    }
    if (landing === 'turn' && anchor) anchorTurn(anchor, false);
    else scrollToEnd();
  }

  scroller.addEventListener('scroll', () => {
    updateJump();
    topbar.classList.toggle('has-divider', scroller.scrollTop > 4);
  }, { passive: true });
  jumpBtn.addEventListener('click', () => {
    jumpingUntil = performance.now() + 700;
    jumpBtn.hidden = true;
    scrollToEnd(true);
    setTimeout(updateJump, 720);
  });
  // A taller or shorter window: the blank space is sized again so the turn keeps its place.
  if (typeof ResizeObserver !== 'undefined') new ResizeObserver(() => { if (anchor) fitSpace(); updateJump(); }).observe(scroller);

  /** Draw on the next frame: at most once per frame, however many events ask for it. */
  function scheduleRender() {
    if (frame) return;
    frameAsked = performance.now();
    frame = requestAnimationFrame((now) => {
      frame = 0;
      // A frame that comes late (the tab was in the background, the window was covered): what
      // arrived in the meantime is shown at once, not played back.
      if (now - frameAsked > PACE.STALL_MS) endTyping();
      const more = stepTyping(now);
      renderThread();
      if (!typing) for (const fn of afterDraw.splice(0)) fn();
      if (more) scheduleRender();
    });
  }

  // ---- the reveal ------------------------------------------------------------------------
  // New text of the reply that is being written goes on screen letter by letter, at an even pace
  // that follows the model (ui/typewriter.js has the rules). Only text that arrives while the
  // page watches is typed out. Shown at once: what a chat already holds when it is opened or
  // reconnects (the PC's snapshot), everything when Stop is pressed, under "reduce motion", in a
  // background tab, and when the page falls far behind.

  /** Show everything of the reply at once, from the next draw on. */
  function endTyping() {
    typing = null;
  }

  /** The reveal for new text of reply m, or null when text is shown as it comes. now: performance.now(). */
  function typingFor(m, now) {
    if (instant || reducedMotion() || document.hidden) {
      endTyping();
      return null;
    }
    // (Everything m holds at this point is on screen already.)
    if (!typing || typing.id !== m.id) typing = { id: m.id, content: newReveal(m.content || '', now), reasoning: newReveal(m.reasoning || '', now) };
    return typing;
  }

  /** One frame of the reveal. Returns true while there is more to show without waiting for new text. */
  function stepTyping(now) {
    const t = typing;
    if (!t) return false;
    const m = findMsg(t.id);
    if (!m || reducedMotion() || document.hidden) {
      endTyping();
      return false;
    }
    const ended = !m.pending;
    const content = m.content || '';
    const reasoning = m.reasoning || '';
    // The thinking is only drawn while its section is open: closed, there is nothing to type out.
    let more = false;
    if (expanded.has(m.id)) more = revealStep(t.reasoning, reasoning, now, ended || !!content);
    else revealAll(t.reasoning, reasoning);
    more = revealStep(t.content, content, now, ended) || more;
    if (ended && t.content.shown >= content.length && t.reasoning.shown >= reasoning.length) endTyping();
    return more;
  }

  /** Run fn when the reply is on screen in full (at once when nothing is being typed out). */
  function whenShown(fn) {
    if (!typing || document.hidden) fn();
    else afterDraw.push(fn);
  }

  /** Screen readers wait with reading the conversation while a reply is being written into it. */
  function setBusy(busy) {
    if (busy) thread.setAttribute('aria-busy', 'true');
    else thread.removeAttribute('aria-busy');
  }

  function renderThread() {
    const chat = state.chat;
    setBusy(!!chat && (!!chat.generating || !!typing));
    if (state.chatStatus === 'loading' && !chat) {
      nodes.clear();
      thread.replaceChildren(h('div', { class: 'thread-loading', 'aria-label': 'Loading chat' },
        h('div', { class: 'skeleton-block', style: { alignSelf: 'flex-end', width: '46%', height: '44px', borderRadius: '18px' } }),
        h('div', {}, h('div', { class: 'skeleton-line', style: { width: '92%' } }), h('div', { class: 'skeleton-line', style: { width: '84%', marginTop: '12px' } }), h('div', { class: 'skeleton-line', style: { width: '58%', marginTop: '12px' } }))));
      return;
    }
    if (state.chatStatus === 'error') {
      nodes.clear();
      const back = h('button', { type: 'button', class: 'btn btn-secondary' }, 'Start a new chat');
      back.addEventListener('click', () => newChat());
      const retry = h('button', { type: 'button', class: 'btn btn-ghost' }, icon('retry', 16), 'Try again');
      retry.addEventListener('click', () => openChat(state.route.id, true));
      thread.replaceChildren(h('div', { class: 'thread-error' }, icon('alert', 24), h('h2', {}, "This chat couldn't be opened"), h('p', {}, state.chatError), h('div', { style: { display: 'flex', gap: '8px', marginTop: '8px' } }, retry, back)));
      return;
    }
    if (!chat) {
      if (thread.firstChild) { nodes.clear(); clear(thread); }
      return;
    }
    const all = (chat.messages || []).filter((m) => m.role === 'user' || m.role === 'assistant');
    const msgs = Number.isFinite(renderLimit) ? all.slice(-renderLimit) : all;
    const lastAssistant = [...all].reverse().find((m) => m.role === 'assistant');
    let prevModel = null;
    const offset = all.length - msgs.length;
    for (let i = 0; i < offset; i++) if (all[i].role === 'assistant' && all[i].modelName) prevModel = all[i].modelName;
    const wanted = [];
    msgs.forEach((m, i) => {
      let node = nodes.get(m.id);
      if (!node || node.role !== m.role) {
        node = m.role === 'user' ? userNode(m) : assistantNode(m);
        nodes.set(m.id, node);
      }
      if (m.role === 'assistant') {
        const showModel = !!(prevModel && m.modelName && m.modelName !== prevModel);
        if (m.modelName) prevModel = m.modelName;
        updateAssistant(node, m, { showModel, isLast: m === lastAssistant && i === msgs.length - 1, generating: !!chat.generating });
      } else {
        updateUser(node, m);
      }
      wanted.push(node.el);
    });
    // Reconcile DOM order.
    const keep = new Set(wanted);
    for (const [id, node] of nodes) if (!keep.has(node.el)) { node.el.remove(); nodes.delete(id); }
    let ref = thread.firstChild;
    if (ref && !keep.has(ref)) { clear(thread); ref = null; }
    for (const el of wanted) {
      if (el === ref) { ref = ref.nextSibling; continue; }
      thread.insertBefore(el, ref);
    }
    // The page stays where it is (see "where the page is"): only the blank space under the
    // conversation changes, and the jump button with the end.
    fitSpace();
    if (landing) land();
    updateJump();
    if (Number.isFinite(renderLimit)) {
      renderLimit = Infinity;
      requestAnimationFrame(() => renderThread());
    } else {
      landing = null;
    }
  }

  function userNode(m) {
    const el = h('div', { class: 'msg msg-user', 'data-id': m.id });
    // Touch screens: a tap on a message of the person's shows its actions (a mouse shows them on hover).
    el.addEventListener('click', (e) => {
      if (!coarsePointer() || e.target.closest('button, a, textarea, .msg-edit')) return;
      el.classList.toggle('show-actions');
    });
    return { el, role: 'user', sig: '', msg: m };
  }

  function updateUser(node, m) {
    const chat = state.chat;
    const busy = !!chat?.generating || sending;
    const acts = actionsFor(chat, m, { live: busy });
    const v = versionsOf(m);
    const editingThis = !!editing && editing.id === m.id;
    const sig = [m.content, (m.images || []).length, m.via || '', editingThis ? 'edit' : '', versionText(v),
      acts.copy, acts.edit, acts.delete, acts.versions, busy].join('|');
    node.msg = m;
    if (node.sig === sig) return;
    node.sig = sig;
    node.el.dataset.id = m.id;
    node.el.replaceChildren();
    const note = architectNote(m); // the task, "go on", a thread's report: Architect's words, not the person's
    node.el.classList.toggle('msg-architect', !!note);
    if (note) {
      node.el.appendChild(noteEl(note));
      return;
    }
    if (m.images && m.images.length) {
      const imgs = h('div', { class: 'msg-images' });
      m.images.forEach((src, i) => {
        if (typeof src === 'string' && src.startsWith('data:image/')) imgs.appendChild(h('img', { src, alt: `Image ${i + 1}`, loading: 'lazy', decoding: 'async' }));
      });
      node.el.appendChild(imgs);
    }
    if (editingThis) {
      node.el.appendChild(editing.el);
      return;
    }
    if (m.content) node.el.appendChild(h('div', { class: 'bubble' }, m.content));
    // Actions: versions, Copy, Edit, Delete (under the message; on hover, or a tap on a phone).
    const row = h('div', { class: `msg-actions msg-user-actions${acts.versions ? ' has-versions' : ''}` });
    if (acts.versions) row.appendChild(versionNav(m, busy));
    if (acts.copy) row.appendChild(copyButton(() => node.msg.content || '', 'Copy message'));
    if (acts.edit) row.appendChild(iconButton('pencil', MSG_T.editLabel, { size: 16, tip: MSG_T.edit, onClick: () => startEdit(node.msg) }));
    if (acts.delete) row.appendChild(iconButton('trash', 'Delete message', { size: 16, tip: MSG_T.delete, onClick: () => deleteMsg(node.msg) }));
    if (row.firstChild) node.el.appendChild(row);
  }

  /** A Copy button that shows a check for a moment once the text is on the clipboard. */
  function copyButton(text, label = 'Copy') {
    const btn = iconButton('copy', label, { size: 16, tip: MSG_T.copy });
    btn.addEventListener('click', async () => {
      const ok = await copyText(text());
      if (!ok) { toast(MSG_T.copyFailed, { kind: 'error' }); return; }
      btn.replaceChildren(icon('check', 16));
      btn.dataset.tip = MSG_T.copied;
      announce(MSG_T.copied);
      setTimeout(() => { btn.replaceChildren(icon('copy', 16)); btn.dataset.tip = MSG_T.copy; }, 1500);
    });
    return btn;
  }

  /** ‹ 2 / 3 ›: the versions of an edited message or a retried reply. */
  function versionNav(m, busy) {
    const v = versionsOf(m);
    const prev = iconButton('chevronLeft', MSG_T.previous, { size: 16, cls: 'ver-btn', attrs: { 'data-focus-key': 'ver-prev' } });
    const next = iconButton('chevronRight', MSG_T.next, { size: 16, cls: 'ver-btn', attrs: { 'data-focus-key': 'ver-next' } });
    prev.disabled = busy || v.index <= 0;
    next.disabled = busy || v.index >= v.count - 1;
    prev.addEventListener('click', () => showVersion(m, v.index - 1, 'ver-prev'));
    next.addEventListener('click', () => showVersion(m, v.index + 1, 'ver-next'));
    return h('div', { class: 'msg-versions', role: 'group', 'aria-label': versionLabel(v) },
      prev, h('span', { class: 'ver-label tnum', 'aria-hidden': 'true' }, versionText(v)), next);
  }

  function assistantNode(m) {
    const modelEl = h('div', { class: 'msg-model', hidden: true });
    const thinkLabel = h('span', { class: 'thinking-label' });
    const thinkIcon = h('span', { class: 'thinking-icon', hidden: true });
    const thinkToggle = h('button', { type: 'button', class: 'thinking-toggle', 'aria-expanded': 'false' }, thinkIcon, thinkLabel, icon('chevronRight', 14, 'chev'));
    const thinkBody = h('div', { class: 'thinking-body md', hidden: true });
    // A reply that used tools: the same row, opened to one timeline (thinking, step, thinking, ...).
    const workBody = h('div', { class: 'work-body', hidden: true });
    const thinking = h('div', { class: 'thinking', hidden: true }, thinkToggle, thinkBody, workBody);
    const body = h('div', { class: 'md msg-body' });
    const dot = h('span', { class: 'stream-dot', 'aria-hidden': 'true' });
    const sources = h('div', { class: 'msg-sources', hidden: true });
    const notes = h('div', { hidden: true });
    const notice = h('div', { hidden: true });
    const versions = h('div', { class: 'msg-versions-slot', hidden: true });
    const copyBtn = copyButton(() => node.msg.content || '', 'Copy reply');
    const readBtn = iconButton('speaker', MSG_T.readAloud, { size: 16, tip: MSG_T.readAloud, cls: 'read-btn', attrs: { 'aria-pressed': 'false' } });
    const upBtn = iconButton('thumbUp', MSG_T.good, { size: 16, tip: MSG_T.good, cls: 'react-btn react-up', attrs: { 'aria-pressed': 'false' } });
    const downBtn = iconButton('thumbDown', MSG_T.bad, { size: 16, tip: MSG_T.bad, cls: 'react-btn react-down', attrs: { 'aria-pressed': 'false' } });
    const retryBtn = iconButton('retry', 'Retry', { size: 16, tip: 'Retry' });
    const delBtn = iconButton('trash', 'Delete reply', { size: 16, tip: MSG_T.delete });
    const searchBtn = h('button', { type: 'button', class: 'msg-search', hidden: true }, icon('globe', 16), 'Search the web for this');
    const stats = h('span', { class: 'msg-stats' });
    const actions = h('div', { class: 'msg-actions', hidden: true }, versions, copyBtn, readBtn, upBtn, downBtn, retryBtn, delBtn, searchBtn, stats);
    const council = councilBlock(); // (a council reply: what each member answered first)
    const el = h('div', { class: 'msg msg-assistant', 'data-id': m.id }, modelEl, council.el, thinking, body, sources, notes, notice, actions);
    const node = {
      el, role: 'assistant', modelEl, council, thinking, thinkToggle, thinkIcon, thinkLabel, thinkBody, workBody, body, dot, sources, notes, notice, actions,
      versions, copyBtn, readBtn, upBtn, downBtn, retryBtn, delBtn, searchBtn, stats, last: {}, md: null, thinkMd: null, msg: m, tl: { items: new Map(), md: null }, said: new Map(), unlinked: false,
    };
    thinkToggle.addEventListener('click', () => {
      const id = node.msg.id;
      if (expanded.has(id)) expanded.delete(id);
      else expanded.add(id);
      node.last.expanded = null;
      updateAssistant(node, node.msg, node.opts);
    });
    readBtn.addEventListener('click', () => readAloud(node.msg));
    upBtn.addEventListener('click', () => react(node, 'up'));
    downBtn.addEventListener('click', () => react(node, 'down'));
    retryBtn.addEventListener('click', () => regenerate({ message: node.msg }));
    delBtn.addEventListener('click', () => deleteMsg(node.msg));
    searchBtn.addEventListener('click', () => regenerate({ force: 'web_search' }));
    return node;
  }

  // A window made narrower or wider: the Sources rows fold their chips again (two rows at most).
  let refitFrame = 0;
  window.addEventListener('resize', () => {
    cancelAnimationFrame(refitFrame);
    refitFrame = requestAnimationFrame(() => {
      for (const box of document.querySelectorAll('.msg-sources > .sources')) fitSourcesRow(box);
    });
  });

  /** Opens the work row of a reply at the list of all its sources ("+12 results"). */
  function openSources(node) {
    expanded.add(node.msg.id);
    node.last.expanded = null;
    updateAssistant(node, node.msg, node.opts);
    const list = node.workBody.querySelector('.step-sources');
    if (!list) return;
    list.scrollIntoView({ block: 'nearest', behavior: reducedMotion() ? 'auto' : 'smooth' });
    list.querySelector('a, button')?.focus({ preventScroll: true });
  }

  /** Render markdown into el. Text the renderer can't handle is shown as plain text, so one odd reply never hides the chat. */
  function setMarkdown(el, text, onBlock = null, mdOpts = undefined) {
    try {
      el.innerHTML = renderMarkdown(text, mdOpts);
      el.classList.remove('is-plain');
      onBlock?.(el);
    } catch (err) {
      console.warn('markdown failed', err);
      el.textContent = text;
      el.classList.add('is-plain');
    }
  }

  /**
   * Draws `text` as Markdown in el. live: the text is still being written. Then it is drawn block
   * by block (markdown.js, renderMarkdownBlocks): blocks that no later text can change are left
   * alone, and of the others only what is different is touched (patch), so a long reply costs no
   * more per frame than a short one, and a selection in it survives. st is what the last call for
   * this el returned; returns the same for the next call (null once the text is final).
   * onBlock(blockEl) is called for every block that was drawn or changed (and with el itself after
   * a whole redraw): the pass of ui/steps.js (citations, the live link rule) runs there.
   * mdOpts: options for markdown.js ({ artifacts: true } draws artifacts as cards).
   */
  function drawMarkdown(el, st, text, live, caret = null, onBlock = null, mdOpts = undefined) {
    if (!st && !live) {
      setMarkdown(el, text, onBlock, mdOpts);
      return null;
    }
    try {
      const src = normalizeMarkdown(text);
      if (!st || st.src === null || !src.startsWith(st.src)) {
        // New, or not the text from before with more at its end: start over.
        el.replaceChildren();
        el.classList.remove('is-plain');
        st = { src: '', at: 0, kept: [], anchor: null, tail: [] };
      }
      st.src = src;
      // st.at: where in src the first block that can still change starts. kept: the HTML of the
      // settled blocks before it; anchor: the last of their elements; tail: the others ({ html, el }).
      const { blocks, settled } = renderMarkdownBlocks(src.slice(st.at), { ...mdOpts, open: live });
      let ref = st.anchor;
      blocks.forEach((b, k) => {
        const old = st.tail[k];
        if (!old) {
          const fresh = blockElement(b.html);
          el.insertBefore(fresh, ref ? ref.nextSibling : el.firstChild);
          st.tail[k] = { html: b.html, el: fresh };
          onBlock?.(fresh);
        } else if (old.html !== b.html) {
          const fresh = blockElement(b.html);
          if (fresh.nodeName === old.el.nodeName) patch(old.el, fresh, caret);
          else {
            old.el.replaceWith(fresh);
            old.el = fresh;
          }
          old.html = b.html;
          onBlock?.(old.el);
        }
        ref = st.tail[k].el;
      });
      for (const gone of st.tail.splice(blocks.length)) gone.el.remove();
      if (live) {
        if (settled) {
          for (const done of st.tail.splice(0, settled)) {
            st.kept.push(done.html);
            st.anchor = done.el;
          }
          st.at += blocks[settled].start;
        }
        return st;
      }
      // Final: what is on screen must be exactly the ordinary rendering of the whole text.
      const whole = renderMarkdown(src, mdOpts);
      if (st.kept.join('') + blocks.map((b) => b.html).join('') !== whole) el.innerHTML = whole;
      onBlock?.(el);
      return null;
    } catch (err) {
      console.warn('markdown failed', err);
      el.textContent = text;
      el.classList.add('is-plain');
      return live ? { src: null } : null;
    }
  }

  const thinkMs = (m) => m.stats?.thinkingMs || (m._thinkStart && m._thinkEnd ? m._thinkEnd - m._thinkStart : 0);

  function thinkingText(m) {
    if (m.pending && !m.content) return { text: 'Thinking…', live: true };
    const ms = thinkMs(m);
    if (ms) return { text: `Thought for ${Math.max(1, Math.round(ms / 1000))} s`, live: false };
    return { text: 'Thought for a few seconds', live: false };
  }

  /**
   * The steps of m that are on screen. While m is being typed out, a step waits until the text and
   * thinking that arrived before it are shown (its gate, see the "step" event); then it appears at
   * once. Steps the page found already there (a chat opened, a snapshot) have no gate.
   */
  function shownSteps(m) {
    const steps = stepsOf(m);
    const t = typing && typing.id === m.id ? typing : null;
    if (!t) return steps;
    const g = gates.get(m.id);
    return steps.filter((st) => gateOpen(g?.get(st.id), t.content, t.reasoning));
  }

  /** The addresses the reply being written may link to (the live link rule), or null when it doesn't apply. */
  function linkRule(node, m) {
    const chat = state.chat;
    if (!chat || !guardsLinks(chat, m)) return null;
    const key = `${chat.messages.length}|${(m.sources || []).length}|${(chat.messages.at(-2)?.content || '').length}`;
    if (node.allowed?.key !== key) node.allowed = { key, set: allowedAddresses(chat, m.sources || []) };
    return node.allowed.set;
  }

  /** Say each step once, politely, when it starts and when it ends (never letter by letter). */
  function announceSteps(node, m, steps) {
    for (const st of steps) {
      const say = st.status === 'error' || st.status === 'refused' ? [st.title, st.error].filter(Boolean).join('. ') : st.title || '';
      const key = `${st.status}|${say}`;
      if (node.said.get(st.id) === key) continue;
      node.said.set(st.id, key);
      if (m.pending && say && st.status !== 'stopped') announce(say);
    }
  }

  /** The kind of tool the work row's icon shows: the step happening now, else the first one. */
  function rowKind(steps) {
    return (steps.find((st) => st.status === 'running' || st.status === 'waiting') || steps[0]).kind;
  }

  /** The label of the thinking or work row: a live label shimmers, a finished summary is quiet. */
  function drawRowLabel(node, label, tools, steps) {
    node.thinkLabel.classList.toggle('is-live', label.live);
    if (tools && !label.live) {
      // (Each phrase stays whole and " ·" stays with the phrase before it, so a summary too long
      // for the line wraps after a dot, never in the middle of a phrase: the only place it can
      // wrap is the plain space after the dot.)
      node.thinkLabel.replaceChildren(...summaryParts(label.text).flatMap((p, i) => [
        i ? h('span', { class: 'sep', 'aria-hidden': 'true' }, ' ·') : null,
        i ? ' ' : null,
        h('span', { class: p.failed ? 'phrase is-failed' : 'phrase' }, p.text)]).filter(Boolean));
    } else node.thinkLabel.textContent = label.text;
    // A reply without tools keeps the Thinking row as it was (no icon in front).
    node.thinkIcon.hidden = !tools;
    if (tools) {
      node.thinkIcon.replaceChildren(icon(stepIcon(rowKind(steps)), 16));
    }
  }

  /**
   * The opened work row: thinking passages and step lines in the order they happened, then (once
   * the reply is finished) every source with its number. Parts that didn't change stay as they are;
   * only the passage being written grows.
   */
  function drawTimeline(node, m, reasoning, steps, live, thinkLive) {
    const tl = node.tl;
    const items = timeline(reasoning, steps);
    const want = [];
    items.forEach((it, k) => {
      if (it.type === 'step') {
        const key = `s:${it.step.id}`;
        const sig = JSON.stringify(it.step);
        let rec = tl.items.get(key);
        if (!rec || rec.sig !== sig) {
          const el = stepLine(it.step);
          rec?.el.replaceWith(el);
          rec = { el, sig };
          tl.items.set(key, rec);
        }
        want.push(rec.el);
        return;
      }
      const key = `t:${it.start}`;
      let rec = tl.items.get(key);
      if (!rec) {
        rec = { el: h('div', { class: 'work-think md' }), text: null, md: null, live: false };
        tl.items.set(key, rec);
      }
      const passageLive = thinkLive && k === items.length - 1;
      if (rec.text !== it.text || rec.live !== passageLive) {
        rec.md = drawMarkdown(rec.el, rec.md, it.text, passageLive);
        rec.text = it.text;
        rec.live = passageLive;
      }
      want.push(rec.el);
    });
    const srcs = live ? [] : sourcesOf(m);
    if (srcs.length) {
      const sig = JSON.stringify(srcs);
      let rec = tl.items.get('sources');
      if (!rec || rec.sig !== sig) {
        const el = sourceList(srcs);
        rec?.el.replaceWith(el);
        rec = { el, sig };
        tl.items.set('sources', rec);
      }
      want.push(rec.el);
    }
    const keep = new Set(want);
    for (const [key, rec] of tl.items) if (!keep.has(rec.el)) { rec.el.remove(); tl.items.delete(key); }
    let ref = node.workBody.firstChild;
    for (const el of want) {
      if (el === ref) { ref = ref.nextSibling; continue; }
      node.workBody.insertBefore(el, ref);
    }
  }

  function updateAssistant(node, m, opts) {
    node.msg = m;
    node.opts = opts;
    const L = node.last;
    // While the reply is typed out, the first letters of it are on screen (see typing), and it
    // counts as being written until all of it is, also when the PC has finished it meanwhile.
    const t = typing && typing.id === m.id ? typing : null;
    const live = !!m.pending || !!t;
    const content = t ? (m.content || '').slice(0, t.content.shown) : m.content || '';
    const reasoning = t ? (m.reasoning || '').slice(0, t.reasoning.shown) : m.reasoning || '';
    node.el.dataset.id = m.id;
    node.el.classList.toggle('is-last', !!opts.isLast);
    // Model label
    if (L.showModel !== opts.showModel || L.modelName !== m.modelName) {
      L.showModel = opts.showModel;
      L.modelName = m.modelName;
      node.modelEl.hidden = !opts.showModel;
      node.modelEl.textContent = m.modelName || '';
    }
    node.council.update(m, live);
    // Thinking, or for a reply that used tools the work row that takes its place
    const steps = shownSteps(m);
    const tools = steps.length > 0;
    announceSteps(node, m, steps);
    const hasThinking = !!m.reasoning && /\S/.test(m.reasoning);
    node.thinking.hidden = !hasThinking && !tools;
    if (hasThinking || tools) {
      let label;
      if (tools) {
        const gate = gates.get(m.id)?.get(steps[steps.length - 1].id);
        const writing = gate ? content.length > gate.content : !!content;
        label = workLabel(m, { live, steps, writing, thinkingMs: thinkMs(m) });
      } else label = thinkingText(m);
      const labelKey = `${tools ? 1 : 0}|${label.live ? 1 : 0}|${label.text}|${tools ? rowKind(steps) : ''}`;
      if (L.thinkText !== labelKey) {
        L.thinkText = labelKey;
        drawRowLabel(node, label, tools, steps);
      }
      const isOpen = expanded.has(m.id);
      if (L.expanded !== isOpen || L.tools !== tools) {
        L.expanded = isOpen;
        L.tools = tools;
        node.thinkToggle.setAttribute('aria-expanded', String(isOpen));
        node.thinkBody.hidden = !isOpen || tools;
        node.workBody.hidden = !isOpen || !tools;
        L.reasoning = null;
      }
      // (Still being written: while the answer hasn't started, or its last letters are on their way.)
      const thinkLive = live && (!m.content || reasoning.length < (m.reasoning || '').length);
      if (isOpen && tools) drawTimeline(node, m, reasoning, steps, live, live);
      else if (isOpen && (L.reasoning !== reasoning || L.thinkLive !== thinkLive)) {
        L.reasoning = reasoning;
        L.thinkLive = thinkLive;
        node.thinkMd = drawMarkdown(node.thinkBody, node.thinkMd, reasoning, thinkLive);
      }
    }
    // Body: drawn as Markdown, then citations become links to their sources and, while the reply
    // is being written in a chat with outside text, links the chat doesn't hold become plain text.
    const srcs = sourcesOf(m);
    const srcKey = srcs.map((x) => `${x.n}:${x.url || x.fileId || ''}`).join(' ');
    const waiting = live && !content;
    const waitKey = waiting ? `${hasThinking || tools ? 1 : 0}|${hasThinking || tools ? '' : modelInfo().state}` : '';
    if (!live && (node.unlinked || (L.srcKey !== undefined && L.srcKey !== srcKey))) {
      // Finished: what the PC wrote is shown as it is (a link held back while it streamed comes
      // back if the PC kept it), and citations follow the reply's final sources.
      node.unlinked = false;
      node.md = null;
      L.body = null;
    }
    L.srcKey = srcKey;
    if (waiting) {
      if (L.wait !== waitKey) {
        L.wait = waitKey;
        L.body = null;
        node.md = null;
        const loading = modelInfo().state === 'loading';
        node.body.classList.remove('is-plain');
        node.body.replaceChildren(h('div', { class: 'msg-pending-dots' }, h('span', { class: 'stream-dot' }),
          loading && !hasThinking ? h('span', { class: 'msg-waiting' }, `Waiting for ${modelInfo().name} to finish loading…`) : null));
        node.body.hidden = hasThinking || tools;
      }
    } else if (L.wait || L.body !== content || L.live !== live) {
      if (L.wait) node.body.replaceChildren(); // the waiting dots
      L.wait = '';
      L.body = content;
      L.live = live;
      node.body.hidden = !content && !live;
      const allowed = live ? linkRule(node, m) : null;
      const onBlock = srcs.length || allowed ? (blk) => { if (decorate(blk, { sources: srcs, allowed })) node.unlinked = true; } : null;
      node.md = drawMarkdown(node.body, node.md, content, live, node.dot, onBlock, ARTIFACT_MD);
      if (live) placeCaret(node.body, node.dot);
      else node.dot.remove();
      syncArtifacts(node, m, live);
    }
    if (L.artRefs !== (m.artifacts || null)) { // (what the PC kept arrives with the reply's end)
      L.artRefs = m.artifacts || null;
      syncArtifacts(node, m, live);
    }
    // Sources and notices: with Copy and Retry, once the reply is on screen in full.
    const srcShowKey = live ? '' : JSON.stringify(srcs);
    if (L.sources !== srcShowKey) {
      L.sources = srcShowKey;
      node.sources.hidden = !srcShowKey || !srcs.length;
      if (node.sources.hidden) node.sources.replaceChildren();
      else {
        node.sources.replaceChildren(sourcesRow(srcs, { onMore: () => openSources(node) }));
        requestAnimationFrame(() => fitSourcesRow(node.sources.firstChild));
      }
    }
    const notes = live ? [] : noticesOf(m);
    const notesKey = notes.join('\n');
    if (L.notes !== notesKey) {
      L.notes = notesKey;
      node.notes.hidden = !notes.length;
      node.notes.replaceChildren(...(notes.length ? [noticeLines(notes)] : []));
    }
    // Error / stopped / cut off
    const err = live ? '' : m.error || '';
    const cutOff = !!m.truncated && !err && !live;
    // A reply that thought until it ran out of room offers Retry at the level the PC suggests.
    const retryLevel = err && isLevel(m.retryEffort) && effortSupported() ? m.retryEffort : '';
    // A stopped screen run says why in its notice ("Screen control stopped: ..."): that line only.
    const screenStopped = err === 'Stopped' && notes.some((n) => n.startsWith(SCREEN_STOPPED));
    const noticeKey = `${err}|${opts.isLast && !opts.generating ? 1 : 0}|${cutOff ? 1 : 0}|${retryLevel}|${screenStopped ? 1 : 0}`;
    if (L.notice !== noticeKey) {
      L.notice = noticeKey;
      node.notice.removeAttribute('role');
      if (cutOff) {
        node.notice.hidden = false;
        node.notice.className = 'msg-cutoff';
        node.notice.textContent = CUT_OFF_NOTE;
      } else if (!err || screenStopped) {
        node.notice.hidden = true;
        node.notice.replaceChildren();
      } else if (err === 'Stopped') {
        node.notice.hidden = false;
        node.notice.className = 'msg-stopped';
        node.notice.textContent = 'Stopped';
      } else {
        node.notice.hidden = false;
        node.notice.className = 'msg-notice';
        node.notice.setAttribute('role', 'alert');
        const kids = [icon('alert', 16), h('span', {}, FRIENDLY_ERRORS[err] || err)];
        if (opts.isLast && !opts.generating) {
          const retry = h('button', { type: 'button', class: `btn ${retryLevel ? 'btn-ghost' : 'btn-secondary'} btn-sm` }, icon('retry', 14), 'Retry');
          retry.addEventListener('click', () => regenerate());
          if (retryLevel) {
            const lower = h('button', { type: 'button', class: 'btn btn-secondary btn-sm msg-retry-effort' }, icon('thinking', 14), retryLabel(retryLevel));
            lower.addEventListener('click', () => regenerate({ effort: retryLevel }));
            kids.push(h('div', { class: 'msg-notice-actions' }, lower, retry));
          } else {
            kids.push(retry);
          }
        }
        node.notice.replaceChildren(...kids);
      }
    }
    // Actions + stats
    const showActions = !live && !!(m.content || m.error);
    node.actions.hidden = !showActions;
    if (showActions) {
      const chat = state.chat;
      const busy = !!opts.generating || sending;
      const acts = actionsFor(chat, m, { live: busy, newest: !!opts.isLast });
      node.copyBtn.hidden = !acts.copy;
      // A failed reply already offers Retry in its notice: one Retry is enough.
      const noticeHasRetry = !!err && err !== 'Stopped' && !!opts.isLast;
      const newest = !!opts.isLast && !opts.generating && canRegenerate(chat);
      node.retryBtn.hidden = !acts.retry || (opts.isLast ? !newest : false) || noticeHasRetry;
      const retryTip = opts.isLast ? MSG_T.retry : MSG_T.retryOlder;
      if (node.retryBtn.dataset.tip !== retryTip) node.retryBtn.dataset.tip = retryTip;
      node.delBtn.hidden = !acts.delete;
      node.readBtn.hidden = !acts.copy || !readAloudShown(state.status);
      const reading = !!readingId && readingId === m.id;
      if (L.reading !== reading) {
        L.reading = reading;
        node.readBtn.replaceChildren(icon(reading ? 'stop' : 'speaker', 16));
        node.readBtn.setAttribute('aria-pressed', String(reading));
        node.readBtn.setAttribute('aria-label', reading ? MSG_T.stopReading : MSG_T.readAloud);
        node.readBtn.dataset.tip = reading ? MSG_T.stopReading : MSG_T.readAloud;
      }
      node.upBtn.hidden = !acts.react;
      node.downBtn.hidden = !acts.react;
      const r = reactionOf(m);
      const rKey = r ? r.value : '';
      if (L.reaction !== rKey) {
        L.reaction = rKey;
        node.upBtn.classList.toggle('is-on', rKey === 'up');
        node.downBtn.classList.toggle('is-on', rKey === 'down');
        node.upBtn.setAttribute('aria-pressed', String(rKey === 'up'));
        node.downBtn.setAttribute('aria-pressed', String(rKey === 'down'));
      }
      const v = acts.versions ? versionsOf(m) : null;
      const vKey = v ? `${versionText(v)}|${busy ? 1 : 0}` : '';
      if (L.versions !== vKey) {
        L.versions = vKey;
        node.versions.hidden = !v;
        node.versions.replaceChildren(...(v ? [versionNav(m, busy)] : []));
      }
      // Small models often answer "I can't browse" with the tool in front of them: one click
      // writes the reply again with a web search as its first step.
      node.searchBtn.hidden = !(newest && !err && m.content && !stepsOf(m).length && webState().on);
      const s = m.stats;
      const bits = [];
      if (s && s.tokensPerSecond) bits.push(`${s.tokensPerSecond >= 10 ? Math.round(s.tokensPerSecond) : s.tokensPerSecond.toFixed(1)} tok/s`);
      if (s && s.completionTokens) bits.push(`${fmtNumber(s.completionTokens)} tokens`);
      if (m.modelName) bits.push(m.modelName);
      const line = bits.join(' · ');
      if (L.stats !== line) {
        L.stats = line;
        node.stats.textContent = line;
      }
    }
  }

  /**
   * Put the streaming dot right after the last word: descend through the last block of the reply
   * (lists, list items, quotes, task bodies) to the paragraph, item or heading that holds the text
   * being written, and append the dot there. After a code block or table it goes under the block.
   * The dot is one element that is only moved when its place changes, so it keeps pulsing evenly
   * while the text grows in front of it.
   */
  function placeCaret(container, dot) {
    const lastContent = (el) => {
      let n = el.lastChild;
      while (n && (n === dot || (n.nodeType === Node.TEXT_NODE && !n.textContent.trim()))) n = n.previousSibling;
      return n;
    };
    const CONTAINERS = 'ul, ol, li, blockquote, .md-task-body';
    const TEXT_BLOCKS = 'p, li, h1, h2, h3, h4, h5, h6, .md-task-body';
    let target = container;
    for (;;) {
      const n = lastContent(target);
      if (!n || n.nodeType !== Node.ELEMENT_NODE) break;
      if (n.matches(CONTAINERS) || n.matches(TEXT_BLOCKS)) { target = n; continue; }
      break;
    }
    // Inside an item whose last child is a nested list's item etc. the loop already went deeper; a
    // quote or list without text of its own falls back to the reply itself.
    if (target !== container && !target.matches(TEXT_BLOCKS)) target = container;
    if (dot.parentNode !== target || dot.nextSibling) target.appendChild(dot);
  }

  // ---- artifacts: the cards in a reply and the panel beside the chat (ui/artifacts.js) ------
  const artPanel = mountArtifactPanel(document.getElementById('app'));
  const artSeen = new Set(); // replies whose artifact has opened the panel by itself once

  /** The artifacts in the text of this reply that is on screen (parsed once per text). */
  function artifactsOf(node) {
    const text = node.last.body || '';
    if (node.artSrc !== text) {
      node.artSrc = text;
      node.artFound = parseArtifacts(text);
    }
    return node.artFound;
  }

  /** What the panel needs to open the artifact at place `at` of this reply. */
  function artifactSpec(node, at) {
    const f = artifactsOf(node)[at];
    if (!f || !state.chat) return null;
    const ref = (node.msg.artifacts || []).find((r) => r && r.at === at) || null;
    return {
      title: f.title, language: f.language, kind: kindOf(f.language, f.content), content: f.content, writing: !f.closed,
      ref: ref ? { id: ref.id, version: ref.version } : null,
      source: { chatId: state.chat.id, messageId: node.msg.id, at },
    };
  }

  /** The place among the reply's artifacts of the card that was pressed. */
  function cardPlace(node, card) {
    const key = titleKey(card.dataset.artTitle);
    const same = [...node.body.querySelectorAll('.md-artifact')].filter((c) => titleKey(c.dataset.artTitle) === key);
    const places = artifactsOf(node).map((f, at) => (titleKey(f.title) === key ? at : -1)).filter((at) => at >= 0);
    const nth = Math.max(0, same.indexOf(card));
    return places.length ? places[Math.min(nth, places.length - 1)] : -1;
  }

  /**
   * After a reply's text was drawn: the open panel follows it, and on a wide window the first
   * artifact of a reply that is being written opens the panel by itself, once.
   */
  function syncArtifacts(node, m, live) {
    const found = artifactsOf(node);
    if (!found.length || !state.chat) return;
    const src = artPanel.source();
    if (src && src.chatId === state.chat.id && src.messageId === m.id) {
      const ref = (m.artifacts || []).find((r) => r && r.at === src.at) || null;
      artPanel.sync(src, found[src.at] || null, ref);
    }
    for (const card of node.body.querySelectorAll('.md-artifact')) {
      const at = cardPlace(node, card);
      card.classList.toggle('is-open', !!src && src.messageId === m.id && src.at === at && src.chatId === state.chat.id);
    }
    if (live && !artSeen.has(m.id) && window.innerWidth >= artPanel.WIDE && !isPhone()) {
      artSeen.add(m.id);
      const mine = artPanel.source();
      // Never take the panel away from something the person opened themselves in another reply
      // of this chat while it is still being read: only when it is closed or shows this chat's
      // previous version of the same thing.
      if (!artPanel.isOpen() || (mine && mine.chatId === state.chat.id)) {
        const spec = artifactSpec(node, found.length - 1);
        if (spec) {
          clearOpenCards();
          artPanel.open(spec, { focus: false });
        }
        syncArtifacts(node, m, live);
      }
    }
  }

  thread.addEventListener('click', (e) => {
    const card = e.target.closest('.art-card')?.closest('.md-artifact');
    if (!card) return;
    const node = nodes.get(card.closest('.msg-assistant')?.dataset.id);
    if (!node) return;
    const at = cardPlace(node, card);
    const src = artPanel.source();
    if (src && state.chat && src.chatId === state.chat.id && src.messageId === node.msg.id && src.at === at) {
      artPanel.close();
      return;
    }
    const spec = at >= 0 ? artifactSpec(node, at) : null;
    if (!spec) return;
    artSeen.add(node.msg.id);
    clearOpenCards();
    artPanel.open(spec);
    syncArtifacts(node, node.msg, !!node.msg.pending);
  });
  function clearOpenCards() {
    for (const card of thread.querySelectorAll('.md-artifact.is-open')) card.classList.remove('is-open');
  }
  document.addEventListener('architect:artifact-closed', clearOpenCards);

  // Code block copy buttons (delegated: the markup comes from markdown.js).
  thread.addEventListener('click', async (e) => {
    const btn = e.target.closest('.md-code-copy');
    if (!btn) return;
    const code = btn.closest('.md-code')?.querySelector('pre code');
    if (!code) return;
    const ok = await copyText(code.textContent);
    if (!ok) { toast("Couldn't copy. Select the code and copy it instead.", { kind: 'error' }); return; }
    btn.classList.add('is-copied');
    btn.querySelector('span').textContent = 'Copied';
    btn.querySelector('svg').replaceWith(icon('check', 14));
    setTimeout(() => {
      if (!btn.isConnected) return;
      btn.classList.remove('is-copied');
      btn.querySelector('span').textContent = 'Copy';
      btn.querySelector('svg').replaceWith(icon('copy', 14));
    }, 1600);
  });

  // ---- chat lifecycle --------------------------------------------------------------------
  function stopStream() {
    if (stream) {
      stream.ctrl.abort();
      stream = null;
    }
  }

  function findMsg(id) {
    return state.chat?.messages?.find((m) => m.id === id);
  }

  function upsertMessage(msg) {
    const chat = state.chat;
    if (!chat) return;
    const i = chat.messages.findIndex((m) => m.id === msg.id);
    if (i >= 0) {
      const prev = chat.messages[i];
      chat.messages[i] = { ...msg, _thinkStart: prev._thinkStart, _thinkEnd: prev._thinkEnd };
      return;
    }
    // Replace the local placeholder (pending assistant without a server id).
    const j = chat.messages.findIndex((m) => m._local && m.role === msg.role && m.pending);
    if (j >= 0) {
      const old = chat.messages[j];
      const node = nodes.get(old.id);
      if (node) { nodes.delete(old.id); nodes.set(msg.id, node); }
      chat.messages[j] = msg;
    } else {
      chat.messages.push(msg);
    }
  }

  /** Refresh the chat list after something this page did to the open chat (sent, finished a reply). */
  function refreshOwn() {
    ownUntil = Date.now() + 5000;
    refreshChats();
  }

  function handleStreamEvent(chatId, ev) {
    const chat = state.chat;
    if (!chat || chat.id !== chatId || !ev || typeof ev.type !== 'string') return false;
    switch (ev.type) {
      case 'snapshot':
        chat.queue = queueOf(ev);
        renderQueue();
        if (ev.message) {
          upsertMessage(ev.message);
          // Steps the PC already had are shown at once (a reload, a reconnect), each where it was.
          const g = new Map();
          for (const st of stepsOf(ev.message)) g.set(st.id, gateAt((ev.message.content || '').length, (ev.message.reasoning || '').length));
          gates.set(ev.message.id, g);
          talk.reply(findMsg(ev.message.id), false);
        }
        endTyping(); // what the PC has so far is shown at once; what arrives after it is typed out
        chat.generating = true;
        scheduleRender();
        notify('chat');
        return false;
      case 'delta': {
        let m = findMsg(ev.messageId);
        if (!m) {
          upsertMessage({ id: ev.messageId, role: 'assistant', content: '', reasoning: '', pending: true });
          m = findMsg(ev.messageId);
        }
        const now = performance.now();
        const t = typingFor(m, now);
        if (ev.reasoning) {
          if (!m._thinkStart) m._thinkStart = Date.now();
          m.reasoning = (m.reasoning || '') + ev.reasoning;
          if (t) feedReveal(t.reasoning, now);
        }
        if (ev.content) {
          if (m._thinkStart && !m._thinkEnd) m._thinkEnd = Date.now();
          m.content = (m.content || '') + ev.content;
          if (t) feedReveal(t.content, now);
          talk.reply(m, false); // (a voice conversation says each sentence as soon as it is complete)
        }
        m.pending = true;
        scheduleRender();
        return false;
      }
      case 'queue':
        chat.queue = queueOf(ev);
        renderQueue();
        return false;
      case 'council': {
        if (typeof ev.messageId !== 'string') return false;
        let m = findMsg(ev.messageId);
        if (!m) {
          upsertMessage({ id: ev.messageId, role: 'assistant', content: '', reasoning: '', pending: true });
          m = findMsg(ev.messageId);
        }
        m.council = mergeCouncil(m.council, ev);
        m.pending = true;
        scheduleRender();
        return false;
      }
      case 'step': {
        if (!ev.step || typeof ev.step !== 'object' || typeof ev.messageId !== 'string') return false;
        let m = findMsg(ev.messageId);
        if (!m) {
          upsertMessage({ id: ev.messageId, role: 'assistant', content: '', reasoning: '', pending: true });
          m = findMsg(ev.messageId);
        }
        // A new step waits behind the text and thinking that arrived before it (rule 1 of "Tools
        // and the typewriter"); a change to a step that is there already shows at once.
        let g = gates.get(m.id);
        if (!g) gates.set(m.id, (g = new Map()));
        if (typeof ev.step.id === 'string' && !g.has(ev.step.id)) g.set(ev.step.id, gateAt((m.content || '').length, (m.reasoning || '').length));
        m.steps = mergeStep(m.steps, ev.step);
        m.sources = mergeSources(m.sources, ev.sources);
        m.pending = true;
        scheduleRender();
        return false;
      }
      case 'done':
      case 'error': {
        const was = typing && findMsg(typing.id);
        const onScreen = was ? [(was.content || '').slice(0, typing.content.shown), (was.reasoning || '').slice(0, typing.reasoning.shown)] : null;
        if (ev.message) upsertMessage({ ...ev.message, pending: false });
        else {
          const m = findMsg(ev.messageId) || chat.messages.find((x) => x.pending);
          if (m) { m.pending = false; if (ev.type === 'error') m.error = ev.error || 'Something went wrong while writing the reply.'; }
        }
        const ended = findMsg(ev.message?.id || ev.messageId);
        if (ended) talk.reply(ended, true);
        // The letters still on their way follow quickly (typewriter.js, FINISH_MS), then the reply
        // gets its final look. At once when it was stopped, or when the final text isn't what is
        // on screen with more at its end.
        const fin = typing && findMsg(typing.id);
        if (!fin || !onScreen || fin.error === 'Stopped' || !(fin.content || '').startsWith(onScreen[0]) || !(fin.reasoning || '').startsWith(onScreen[1])) endTyping();
        instant = false;
        chat.generating = false;
        chat.queue = queueOf(ev);
        scheduleRender();
        notify('chat');
        refreshOwn();
        const note = ev.type === 'done' ? 'Reply finished.' : 'The reply stopped with an error.';
        whenShown(() => announce(note));
        // A waiting message went out as this reply finished: follow its reply.
        if (ev.type === 'done' && ev.next && typeof ev.next === 'object') whenShown(() => reloadChat(chatId));
        return true;
      }
      case 'idle':
        endTyping();
        instant = false;
        chat.queue = queueOf(ev);
        renderQueue();
        if (chat.generating || chat.messages.some((m) => m.pending)) {
          chat.generating = false;
          reloadChat(chatId);
        } else {
          feedTalk();
        }
        return true;
      default:
        return false;
    }
  }

  /**
   * Follow the reply being written in a chat until it ends. Reconnects after network errors (with
   * a growing pause), at once when the connection went silent (see STREAM_IDLE_MS) and when the
   * app comes back to the foreground; each new connection starts with the reply so far.
   */
  function connectStream(chatId) {
    stopStream();
    const ctrl = new AbortController(); // ends the whole thing; each connection has its own
    const s = { chatId, ctrl, attempt: null, lastActivity: Date.now(), again: false, wake: null };
    /** Called when the app wakes up: a connection that has been quiet may be dead, so replace it. */
    s.poke = () => {
      if (Date.now() - s.lastActivity < 2000) return;
      s.again = true;
      s.attempt?.abort();
      s.wake?.();
    };
    stream = s;
    (async () => {
      let failures = 0;
      while (!ctrl.signal.aborted && state.chat?.id === chatId) {
        let finished = false;
        const attempt = new AbortController();
        const endAttempt = () => attempt.abort();
        ctrl.signal.addEventListener('abort', endAttempt);
        s.attempt = attempt;
        let watchdog = 0;
        const kick = () => {
          s.lastActivity = Date.now();
          clearTimeout(watchdog);
          watchdog = setTimeout(() => { s.again = true; attempt.abort(); }, STREAM_IDLE_MS);
        };
        kick();
        try {
          await readSSE(`/api/chats/${encodeURIComponent(chatId)}/stream`, {
            signal: attempt.signal,
            onOpen: () => { failures = 0; },
            onActivity: kick,
            onEvent: (_name, ev) => { if (handleStreamEvent(chatId, ev)) finished = true; },
          });
        } catch (err) {
          if (err && (err.status === 404 || err.status === 401)) finished = true;
        } finally {
          clearTimeout(watchdog);
          ctrl.signal.removeEventListener('abort', endAttempt);
          s.attempt = null;
        }
        if (finished || ctrl.signal.aborted) break;
        if (s.again) { s.again = false; continue; }
        failures++;
        await Promise.race([sleep(Math.min(8000, 400 * 2 ** failures)), new Promise((r) => { s.wake = r; })]);
        s.wake = null;
        s.again = false;
      }
      if (stream === s) stream = null;
    })();
  }

  /**
   * Load the open chat again from the PC. turn: a message of the person's went out from this page
   * (a waiting one: "Send now", or the reply had just finished); its turn gets the top of the page.
   */
  async function reloadChat(chatId, { turn = false } = {}) {
    try {
      const chat = await api.get(`/api/chats/${encodeURIComponent(chatId)}`);
      if (state.chat?.id !== chatId || sending) return;
      chat.messages = chat.messages || [];
      const started = newTurn(state.chat, chat, turn);
      set({ chat });
      if (started) {
        renderThread();
        anchorTurn(nodes.get(started)?.el);
      } else {
        scheduleRender();
      }
      if (chat.generating) connectStream(chatId);
      else feedTalk();
    } catch { /* keep what we have */ }
  }

  /**
   * The id of the person's message whose reply the PC has started writing in ``fresh`` (the chat
   * as the PC has it now) and the page didn't have yet, when its turn should get the top of the
   * page: always when the person sent it here (turn), else when the reader is at the end (a
   * waiting message went out by itself, a message from another device). Else null.
   */
  function newTurn(shown, fresh, turn) {
    if (!fresh.generating) return null;
    const last = [...fresh.messages].reverse().find((m) => m.role === 'user');
    if (!last) return null;
    if ((shown?.messages || []).some((m) => m.id === last.id)) return null;
    return turn || atEnd() ? last.id : null;
  }

  async function openChat(id, force = false) {
    if (!force && state.chat?.id === id) {
      renderMode();
      renderTopbar();
      // (While a message is on its way the PC has nothing to stream yet: send() connects afterwards.)
      if (state.chat.generating && !stream && !sending) connectStream(id);
      return;
    }
    stopStream();
    endTyping();
    leaveChat();
    instant = false;
    nodes.clear();
    gates.clear();
    clear(thread);
    if (artPanel.source() && artPanel.source().chatId !== id) artPanel.close({ restore: false });
    set({ chat: null, chatStatus: 'loading', chatError: '' });
    renderMode();
    renderThread();
    const load = (async () => {
      try {
        const chat = await api.get(`/api/chats/${encodeURIComponent(id)}`);
        if (state.route.name !== 'chat' || state.route.id !== id) return;
        chat.messages = chat.messages || [];
        renderLimit = chat.messages.length > 40 ? 24 : Infinity;
        landing = chat.generating ? 'turn' : 'end';
        set({ chat, chatStatus: 'ready' });
        renderThread();
        if (chat.generating) connectStream(id);
        composer.focus();
      } catch (err) {
        if (state.route.id !== id) return;
        set({ chatStatus: 'error', chatError: err.status === 404 ? 'It may have been deleted on another device.' : err.message });
        renderThread();
      }
    })();
    opening = load;
    await load;
    if (opening === load) opening = null;
  }

  /** Another chat (or none) is shown: what belonged to the open one ends with it. */
  function leaveChat() {
    talk.end();
    if (readingId) stopReading();
    editing = null;
    dropAnchor();
  }

  function openNew() {
    stopStream();
    endTyping();
    leaveChat();
    instant = false;
    nodes.clear();
    gates.clear();
    resetDraftTools();
    resetDraftEffort(); // (a new chat starts at Auto)
    clear(thread);
    if (artPanel.source()) artPanel.close({ restore: false });
    set({ chat: null, chatStatus: 'idle', chatError: '' });
    renderMode();
    renderTopbar();
    composer.focus();
  }

  function newChat() {
    navigate('#/new');
    requestAnimationFrame(() => composer.forceFocus());
  }

  /** A project's page is shown instead: let go of the open chat (its reply goes on on the PC). */
  function park() {
    if (!state.chat && state.chatStatus === 'idle') return;
    stopStream();
    endTyping();
    leaveChat();
    instant = false;
    nodes.clear();
    gates.clear();
    clear(thread);
    if (artPanel.source()) artPanel.close({ restore: false });
    set({ chat: null, chatStatus: 'idle', chatError: '' });
  }

  /**
   * The first message of a chat started on a project's page: the page made the chat (created, in
   * the project); it opens here and the message is sent as in any chat.
   */
  function adoptChat(created, payload) {
    stopStream();
    endTyping();
    leaveChat();
    instant = false;
    nodes.clear();
    gates.clear();
    clear(thread);
    const chat = { ...created, messages: Array.isArray(created.messages) ? created.messages : [] };
    set({ chat, chatStatus: 'ready', chatError: '', route: { name: 'chat', id: chat.id } });
    renderMode();
    navigate(`#/chat/${encodeURIComponent(chat.id)}`);
    refreshChats();
    if (chat.generating) {
      // (The project chat is answering a thread's report: the message waits its turn.)
      connectStream(chat.id);
      renderThread();
      queueMessage(payload);
    } else {
      send(payload);
    }
    resetDraftEffort(); // (the level chosen on the project's page went with the first message)
  }

  /**
   * Send a message (making the chat first on the new-chat screen). spoken: said in a voice
   * conversation; onAssistant(id) learns the id of its reply before the reply starts. Resolves
   * true when the message reached the PC.
   */
  async function send({ content, images, effort = chatLevel(), spoken = false, onAssistant = null }) {
    if (sending) { composer.restore(content, images); return false; }
    sending = true;
    pendingStop = false;
    instant = false;
    let chat = null;
    let userMsg = null;
    let placeholder = null;
    // Nothing reached the PC: take the message off the page and put it back in the message box.
    const giveBack = (message) => {
      if (chat && state.chat === chat) {
        if (chat._draft) {
          set({ chat: null, chatStatus: 'idle' });
          renderMode();
          renderThread();
        } else {
          chat.messages = chat.messages.filter((m) => m !== userMsg && m !== placeholder);
          chat.generating = false;
          scheduleRender();
        }
      }
      composer.restore(content, images);
      if (message) toast(message, { kind: 'error' });
    };
    try {
      if (!state.chat && state.chatStatus === 'loading' && opening) {
        // The chat is still opening (a slow connection): the message belongs in it, not in a new chat.
        notify('chat');
        await opening;
        if (!state.chat) { giveBack(''); return false; } // it couldn't be opened; the page says why
      }
      chat = state.chat;
      const creating = !chat;
      if (creating) {
        // Show the message at once; the chat gets its id (and its address) when the PC has made it.
        chat = { id: '', title: '', starred: false, messages: [], _draft: true };
        set({ chat, chatStatus: 'ready' });
      }
      userMsg = { id: localId('u'), role: 'user', content, images, createdAt: new Date().toISOString(), _local: true, ...(spoken ? { spoken: true } : {}) };
      placeholder = { id: localId('a'), role: 'assistant', content: '', reasoning: '', pending: true, _local: true, modelName: modelInfo().name };
      chat.messages.push(userMsg, placeholder);
      chat.generating = true;
      notify('chat');
      renderMode();
      renderThread();
      anchorTurn(nodes.get(userMsg.id)?.el);
      if (creating) {
        let created;
        try {
          // A switch changed in the menu before the chat existed goes with it; otherwise the PC
          // applies "On in new chats" (it does so only for an app that sends "tools").
          const tools = newChatTools();
          created = await api.post('/api/chats', { title: '', systemPrompt: '', ...(tools ? { tools } : {}), ...newChatCouncil() });
        } catch (err) {
          giveBack(err.message);
          return false;
        }
        if (state.chat !== chat) { composer.restore(content, images); return false; } // the owner moved on meanwhile
        Object.assign(chat, created, { messages: chat.messages, generating: true });
        delete chat._draft;
        resetDraftTools();
        resetDraftEffort();
        notify('chat');
        navigate(`#/chat/${chat.id}`);
      }
      let res;
      try {
        res = await api.post(`/api/chats/${encodeURIComponent(chat.id)}/send`, { content, images, ...effortBody(effort), ...(spoken ? { spoken: true } : {}) });
      } catch (err) {
        if (state.chat !== chat) return false;
        const busy = err.status === 409; // the PC is already writing a reply in this chat
        giveBack(err.message);
        if (busy) {
          chat.generating = true;
          sending = false;
          connectStream(chat.id);
        }
        return false;
      }
      if (state.chat !== chat) return false;
      adoptLevel(chat, effort); // (the PC keeps the level as the chat's own)
      // Adopt the server ids.
      const ui = chat.messages.indexOf(userMsg);
      if (ui >= 0 && res.message) {
        const node = nodes.get(userMsg.id);
        if (node) { nodes.delete(userMsg.id); nodes.set(res.message.id, node); }
        chat.messages[ui] = res.message;
      }
      if (res.assistantId) {
        const node = nodes.get(placeholder.id);
        if (node) { nodes.delete(placeholder.id); nodes.set(res.assistantId, node); }
        placeholder.id = res.assistantId;
        delete placeholder._local;
      }
      onAssistant?.(placeholder.id);
      refreshOwn();
      sending = false;
      connectStream(chat.id);
      if (pendingStop) stop();
      return true;
    } finally {
      sending = false;
      pendingStop = false;
      notify('chat');
    }
  }

  // ---- the queue ---------------------------------------------------------------------------

  function renderQueue() {
    const chat = state.chat;
    queueRows.render(chat && chat.id ? queueOf(chat) : [], !!chat?.generating);
  }

  const queuePath = (chat, item = null) => `/api/chats/${encodeURIComponent(chat.id)}/queue${item ? `/${encodeURIComponent(item.id)}` : ''}`;

  /** A message sent while a reply is being written waits in the chat's queue on the PC. */
  async function queueMessage({ content, images, effort = chatLevel() }) {
    const chat = state.chat;
    if (!chat || !chat.id) { composer.restore(content, images); return; }
    try {
      const res = await api.post(queuePath(chat), { content, images, ...effortBody(effort) });
      if (state.chat !== chat) return;
      chat.queue = queueOf(res);
      renderQueue();
      if (res.sent) reloadChat(chat.id, { turn: true }); // (the reply had just finished: it went out at once)
      else announce(QUEUE_T.queued);
    } catch (err) {
      if (state.chat === chat) composer.restore(content, images);
      toast(err.message, { kind: 'error' });
    }
  }

  /** "Send now": the PC stops the reply (keeping what was written) and sends this message. */
  async function sendQueuedNow(item) {
    const chat = state.chat;
    if (!chat || !chat.id) return;
    if (chat.generating) {
      instant = true; // what is still on its way of the stopped reply is shown at once
      endTyping();
      scheduleRender();
    }
    try {
      await api.post(`${queuePath(chat, item)}/send`, {});
    } catch (err) {
      instant = false;
      toast(err.message, { kind: 'error' });
      if (err.status === 404 && state.chat === chat) reloadChat(chat.id);
      return;
    }
    if (state.chat !== chat) return;
    instant = false;
    chat.queue = queueOf(chat).filter((q) => q.id !== item.id);
    renderQueue(); // (the row goes at once, and the keyboard with it to the message box)
    reloadChat(chat.id, { turn: true });
  }

  async function editQueued(item, content) {
    const chat = state.chat;
    if (!chat || !chat.id) return false;
    try {
      const res = await api.patch(queuePath(chat, item), { content });
      if (state.chat === chat) { chat.queue = queueOf(res); renderQueue(); }
      return true;
    } catch (err) {
      toast(err.message, { kind: 'error' });
      if (err.status === 404 && state.chat === chat) reloadChat(chat.id);
      return err.status === 404;
    }
  }

  async function removeQueued(item) {
    const chat = state.chat;
    if (!chat || !chat.id) return;
    try {
      const res = await api.del(queuePath(chat, item));
      if (state.chat === chat) { chat.queue = queueOf(res); renderQueue(); }
    } catch (err) {
      toast(err.message, { kind: 'error' });
    }
  }

  async function stop() {
    const chat = state.chat;
    if (!chat || !chat.generating) return;
    if (sending) {
      // The message is still on its way (pictures can take a while on a phone): the PC has nothing
      // to stop yet. Stop as soon as it has.
      pendingStop = true;
      return;
    }
    // What has arrived is shown right away, and so is what still arrives before the PC has stopped.
    instant = true;
    endTyping();
    scheduleRender();
    try {
      await api.post(`/api/chats/${encodeURIComponent(chat.id)}/stop`, {});
    } catch (err) {
      instant = false;
      toast(err.message, { kind: 'error' });
      return;
    }
    // The reply normally ends through the stream within a moment. If this page still shows it being
    // written after that, its stream has gone quiet: ask the PC where things stand.
    setTimeout(() => {
      const cur = state.chat;
      if (cur && cur.id === chat.id && cur.generating && !sending) connectStream(cur.id);
    }, 2000);
  }

  /**
   * Write a reply again: the last one, or ``message`` (an older reply: it and what came after it
   * make way, and are kept as an earlier version). force: 'web_search' makes its first step a web
   * search; effort: its thinking level (else the chat's).
   */
  async function regenerate({ force = '', effort = '', message = null } = {}) {
    const chat = state.chat;
    if (!chat || chat.generating || sending) return;
    if (!modelInfo().usable) {
      openModelPicker(composer.modelBtn, { placement: 'top-end' });
      return;
    }
    const msgs = chat.messages;
    let at = msgs.length;
    while (at > 0 && msgs[at - 1].role === 'assistant') at -= 1; // (the replies at the end: the PC writes them again as one)
    let older = false;
    if (message) {
      const i = msgs.findIndex((x) => x.id === message.id);
      if (i < 0) return;
      if (i < at) { at = i; older = true; }
    }
    const removed = msgs.slice(at);
    const placeholder = { id: localId('a'), role: 'assistant', content: '', reasoning: '', pending: true, _local: true };
    // The versions it will have (the PC says for sure as the reply starts).
    const v0 = versionsOf(removed[0]);
    const count = removed.some((x) => x.content) ? Math.min(10, (v0 ? v0.count : 1) + 1) : (v0 ? v0.count : 0);
    if (count >= 2) Object.assign(placeholder, { versionCount: count, version: count - 1 });
    msgs.splice(at, removed.length, placeholder);
    chat.generating = true;
    sending = true;
    pendingStop = false;
    instant = false;
    // The Retry button is about to go away: keep the keyboard's place instead of dropping it.
    const hadFocus = thread.contains(document.activeElement);
    notify('chat');
    renderThread();
    if (hadFocus) composer.focus();
    const asked = at > 0 && msgs[at - 1].role === 'user' ? nodes.get(msgs[at - 1].id) : null;
    anchorTurn(asked?.el);
    try {
      const level = effort || chatLevel(chat);
      const res = await api.post(`/api/chats/${encodeURIComponent(chat.id)}/regenerate`, {
        ...(force ? { force } : {}), ...effortBody(level), ...(older ? { messageId: message.id } : {}),
      });
      if (state.chat !== chat) return;
      adoptLevel(chat, level);
      if (res.assistantId) {
        const node = nodes.get(placeholder.id);
        if (node) { nodes.delete(placeholder.id); nodes.set(res.assistantId, node); }
        placeholder.id = res.assistantId;
        delete placeholder._local;
      }
      sending = false;
      connectStream(chat.id);
      if (pendingStop) stop();
    } catch (err) {
      if (state.chat !== chat) return;
      const i = chat.messages.indexOf(placeholder);
      if (i >= 0) chat.messages.splice(i, 1, ...removed);
      chat.generating = false;
      renderThread();
      toast(err.message, { kind: 'error' });
    } finally {
      sending = false;
      pendingStop = false;
      notify('chat');
    }
  }

  // ---- message actions (ui/msgstate.js) ------------------------------------------------------

  /** The PC answered a change with the whole chat: show it (it is this page's own doing). */
  function adoptFresh(fresh) {
    fresh.messages = fresh.messages || [];
    set({ chat: fresh });
    renderThread();
    refreshOwn();
  }

  /** The chat can't be changed while a reply is being written in it. */
  function changeable(chat) {
    if (!chat || !chat.id || chat._draft) return false;
    if (chat.generating || sending) { toast(MSG_T.busy); return false; }
    return true;
  }

  // Editing a message of the person's: at most one at a time, in place of its bubble.
  let editing = null; // {id, el, input}

  function startEdit(m) {
    const chat = state.chat;
    if (!changeable(chat)) return;
    if (editing) closeEdit();
    const input = h('textarea', { class: 'msg-edit-input', rows: '1', 'aria-label': MSG_T.editLabel, spellcheck: 'true', autocomplete: 'off' });
    input.value = m.content || '';
    const cancelBtn = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, MSG_T.cancel);
    const sendBtn = h('button', { type: 'button', class: 'btn btn-primary btn-sm', 'data-kbd': kbd('enter') }, MSG_T.send);
    const el = h('div', { class: 'msg-edit' }, input,
      h('div', { class: 'msg-edit-bar' }, h('span', { class: 'msg-edit-hint' }, MSG_T.editHint), cancelBtn, sendBtn));
    const size = () => {
      input.style.height = 'auto';
      input.style.height = `${Math.min(input.scrollHeight, Math.round(window.innerHeight * 0.5))}px`;
    };
    const sync = () => { sendBtn.disabled = !input.value.trim() && !(m.images || []).length; };
    const submit = () => { if (!sendBtn.disabled) editMessage(m, input.value); };
    input.addEventListener('input', () => { size(); sync(); });
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        closeEdit(true);
        return;
      }
      if (e.key !== 'Enter' || e.isComposing || e.keyCode === 229) return;
      const withEnter = state.settings?.sendWithEnter !== false;
      if (e.ctrlKey || e.metaKey || (withEnter && !e.shiftKey && !coarsePointer())) {
        e.preventDefault();
        submit();
      }
    });
    cancelBtn.addEventListener('click', () => closeEdit(true));
    sendBtn.addEventListener('click', submit);
    editing = { id: m.id, el, input };
    sync();
    renderThread();
    requestAnimationFrame(() => {
      size();
      // The caret goes to the end, unless the box already has the focus (and maybe a selection).
      if (document.activeElement !== input) {
        input.focus({ preventScroll: true });
        input.setSelectionRange(input.value.length, input.value.length);
      }
      el.scrollIntoView({ block: 'nearest', behavior: reducedMotion() ? 'auto' : 'smooth' });
    });
  }

  function closeEdit(refocus = false) {
    const was = editing;
    editing = null;
    if (!was) return;
    renderThread();
    if (refocus) {
      // Back to the Edit button of the message (or the message box).
      const btn = thread.querySelector(`.msg[data-id="${CSS.escape(was.id)}"] [aria-label="${MSG_T.editLabel}"]`);
      if (btn) btn.focus({ preventScroll: true });
      else composer.focus();
    }
  }

  /** Send an edited message: it is answered again, and the version before stays (‹ 1 / 2 ›). */
  async function editMessage(m, content) {
    const chat = state.chat;
    if (!changeable(chat)) return;
    if (!modelInfo().usable) {
      openModelPicker(composer.modelBtn, { placement: 'top-end' });
      return;
    }
    const text = String(content || '').replace(/\s+$/, '');
    if (!text.trim() && !(m.images || []).length) { toast(MSG_T.emptyEdit); return; }
    const i = chat.messages.findIndex((x) => x.id === m.id);
    if (i < 0) { closeEdit(); return; }
    const removed = chat.messages.slice(i);
    const v = versionsOf(m);
    const count = Math.min(10, (v ? v.count : 1) + 1);
    const userMsg = { id: localId('u'), role: 'user', content: text, images: m.images, createdAt: new Date().toISOString(), _local: true, versionCount: count, version: count - 1 };
    const placeholder = { id: localId('a'), role: 'assistant', content: '', reasoning: '', pending: true, _local: true, modelName: modelInfo().name };
    editing = null;
    chat.messages.splice(i, removed.length, userMsg, placeholder);
    chat.generating = true;
    sending = true;
    pendingStop = false;
    instant = false;
    notify('chat');
    renderThread();
    anchorTurn(nodes.get(userMsg.id)?.el);
    composer.focus();
    try {
      const level = chatLevel(chat);
      const res = await api.post(`/api/chats/${encodeURIComponent(chat.id)}/messages/${encodeURIComponent(m.id)}/edit`, { content: text, ...effortBody(level) });
      if (state.chat !== chat) return;
      adoptLevel(chat, level);
      const ui = chat.messages.indexOf(userMsg);
      if (ui >= 0 && res.message) {
        const node = nodes.get(userMsg.id);
        if (node) { nodes.delete(userMsg.id); nodes.set(res.message.id, node); }
        chat.messages[ui] = res.message;
      }
      if (res.assistantId) {
        const node = nodes.get(placeholder.id);
        if (node) { nodes.delete(placeholder.id); nodes.set(res.assistantId, node); }
        placeholder.id = res.assistantId;
        delete placeholder._local;
      }
      refreshOwn();
      sending = false;
      connectStream(chat.id);
      if (pendingStop) stop();
    } catch (err) {
      if (state.chat !== chat) return;
      const at = chat.messages.indexOf(userMsg);
      if (at >= 0) chat.messages.splice(at, chat.messages.length - at, ...removed);
      chat.generating = false;
      sending = false;
      renderThread();
      toast(err.message, { kind: 'error' });
      // What was written comes back in the editor, so nothing is lost.
      const back = chat.messages.find((x) => x.id === m.id);
      if (back && err.status !== 404) {
        startEdit(back);
        if (editing) { editing.input.value = text; editing.input.dispatchEvent(new Event('input')); }
      }
    } finally {
      sending = false;
      pendingStop = false;
      notify('chat');
    }
  }

  async function deleteMsg(m) {
    const chat = state.chat;
    if (!changeable(chat)) return;
    const ok = await confirmDialog({ title: MSG_T.deleteTitle, message: deleteText(chat, m), confirm: MSG_T.delete, danger: true });
    if (!ok || state.chat !== chat || !changeable(chat)) return;
    if (readingId === m.id) stopReading();
    const before = chat.messages;
    chat.messages = withoutMessage(before, m);
    renderThread();
    try {
      const fresh = await api.del(`/api/chats/${encodeURIComponent(chat.id)}/messages/${encodeURIComponent(m.id)}`);
      if (state.chat !== chat) return;
      adoptFresh(fresh);
      announce(MSG_T.deleted);
      composer.focus();
    } catch (err) {
      if (state.chat === chat) { chat.messages = before; renderThread(); }
      toast(err.message, { kind: 'error' });
      if (err.status === 404 && state.chat === chat) reloadChat(chat.id);
    }
  }

  /** Show another version of the place where ``m`` is (‹ and ›). focusKey: the arrow to keep the keyboard on. */
  async function showVersion(m, version, focusKey = '') {
    const chat = state.chat;
    if (!changeable(chat)) return;
    const at = chat.messages.findIndex((x) => x.id === m.id);
    try {
      const fresh = await api.post(`/api/chats/${encodeURIComponent(chat.id)}/messages/${encodeURIComponent(m.id)}/version`, { version });
      if (state.chat !== chat) return;
      if (readingId) stopReading();
      adoptFresh(fresh);
      const shown = fresh.messages[at];
      const v = versionsOf(shown);
      if (v) announce(versionLabel(v));
      if (shown && focusKey) {
        const btn = thread.querySelector(`.msg[data-id="${CSS.escape(shown.id)}"] [data-focus-key="${focusKey}"]`);
        if (btn && !btn.disabled) btn.focus({ preventScroll: true });
        else thread.querySelector(`.msg[data-id="${CSS.escape(shown.id)}"] .ver-btn:not(:disabled)`)?.focus({ preventScroll: true });
      }
    } catch (err) {
      toast(err.message, { kind: 'error' });
      if (err.status === 404 && state.chat === chat) reloadChat(chat.id);
    }
  }

  // ---- thumbs up and down --------------------------------------------------------------------

  /** Save the reaction of reply ``m`` (null takes it back). Shown at once; put back if the PC refuses. */
  async function saveReaction(m, body) {
    const chat = state.chat;
    if (!chat || !chat.id) return false;
    const prev = m.reaction;
    if (body && body.value) m.reaction = { ...body, at: new Date().toISOString() };
    else delete m.reaction;
    scheduleRender();
    try {
      const res = await api.put(`/api/chats/${encodeURIComponent(chat.id)}/messages/${encodeURIComponent(m.id)}/reaction`, body || { value: null });
      const cur = state.chat === chat ? findMsg(m.id) : null;
      if (cur) {
        if (res?.message?.reaction) cur.reaction = res.message.reaction;
        else delete cur.reaction;
      }
      refreshOwn();
      scheduleRender();
      return true;
    } catch (err) {
      const cur = state.chat === chat ? findMsg(m.id) : null;
      if (cur) {
        if (prev) cur.reaction = prev;
        else delete cur.reaction;
        scheduleRender();
      }
      toast(err.message, { kind: 'error' });
      return false;
    }
  }

  /**
   * A thumb was pressed. The one that is on already takes the reaction back. A thumbs up counts at
   * once and offers a note; a thumbs down asks what went wrong first (Skip saves it without).
   */
  async function react(node, value) {
    const m = node.msg;
    if (!m || m.pending) return;
    const cur = reactionOf(m);
    if (cur && cur.value === value) {
      await saveReaction(m, null);
      announce(MSG_T.undoReaction);
      return;
    }
    const anchor = value === 'up' ? node.upBtn : node.downBtn;
    if (value === 'up') {
      if (!(await saveReaction(m, reactionBody('up')))) return;
      announce(MSG_T.good);
    }
    openFeedback(anchor, m, value);
  }

  function openFeedback(anchor, m, value) {
    const down = value === 'down';
    const picked = new Set();
    const chips = down ? REASONS.map((reason) => {
      const chip = h('button', { type: 'button', class: 'fb-chip', 'aria-pressed': 'false' }, reason);
      chip.addEventListener('click', () => {
        if (picked.has(reason)) picked.delete(reason);
        else picked.add(reason);
        chip.setAttribute('aria-pressed', String(picked.has(reason)));
        sync();
      });
      return chip;
    }) : [];
    const note = h('textarea', { class: 'textarea fb-note', rows: '3', maxlength: String(MAX_NOTE), 'aria-label': down ? MSG_T.downPlaceholder : MSG_T.upPlaceholder, placeholder: down ? MSG_T.downPlaceholder : MSG_T.upPlaceholder });
    const skipBtn = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, MSG_T.skip);
    const saveBtn = h('button', { type: 'button', class: 'btn btn-primary btn-sm' }, down ? MSG_T.sendFeedback : MSG_T.save);
    const titleId = `fb-${Math.random().toString(36).slice(2, 8)}`;
    const panel = h('div', { class: 'feedback' },
      h('div', { class: 'fb-title', id: titleId }, down ? MSG_T.downTitle : MSG_T.upTitle),
      down ? h('div', { class: 'fb-chips', role: 'group', 'aria-label': 'Reasons' }, chips) : null,
      note,
      h('div', { class: 'fb-foot' }, h('span', { class: 'fb-learns' }, icon('lock', 12), MSG_T.learns), skipBtn, saveBtn));
    let done = false;
    const sync = () => { saveBtn.disabled = !down && !note.value.trim(); };
    const finish = async (body) => {
      if (done) return;
      done = true;
      pop.close();
      if (!body) return;
      if (await saveReaction(m, body)) {
        if (body.value === 'down' || body.note) toast(MSG_T.thanks, { kind: 'success' });
      }
    };
    note.addEventListener('input', sync);
    note.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); saveBtn.click(); }
    });
    // Skip: a thumbs down is still saved, without words; a thumbs up already was.
    skipBtn.addEventListener('click', () => finish(down ? reactionBody('down') : null));
    saveBtn.addEventListener('click', () => finish(reactionBody(value, [...picked], note.value)));
    const pop = openPopover(anchor, panel, { placement: 'bottom-start', width: 380, title: down ? MSG_T.downTitle : MSG_T.upTitle, label: down ? MSG_T.downTitle : MSG_T.upTitle, className: 'feedback-pop', onClose: () => { done = true; } });
    pop.pop.setAttribute('aria-labelledby', titleId);
    sync();
    requestAnimationFrame(() => (down ? chips[0] : note)?.focus({ preventScroll: true }));
  }

  // ---- read aloud --------------------------------------------------------------------------

  let readingId = ''; // the reply being read aloud
  const reader = new Speaker({
    onState: (st) => { if (st === 'idle' && readingId) { readingId = ''; scheduleRender(); } },
    onError: (message, fatal) => { toast(message, { kind: fatal ? 'warning' : 'error' }); },
  });

  function stopReading() {
    readingId = '';
    reader.stop();
    scheduleRender();
  }

  async function readAloud(m) {
    if (readingId === m.id) { stopReading(); return; }
    const status = state.status;
    const action = speechAction(status);
    if (action === 'off') { toast(TALK_T.off); return; }
    if (action === 'unavailable') { toast(status?.speech?.message || TALK_T.unavailable, { kind: 'warning' }); return; }
    if (action === 'wait') { toast(TALK_T.readInstalling(status?.speech?.progress)); return; }
    if (action === 'setup') {
      const s = status?.speech || {};
      const ok = await confirmDialog({ title: TALK_T.readSetupTitle, message: `${s.state === 'failed' && s.message ? `${s.message} ` : ''}${TALK_T.readSetupMessage(s.downloadMB)}`, confirm: TALK_T.setupConfirm });
      if (!ok) return;
      try {
        await api.post('/api/speech/install', {});
        toast(TALK_T.readInstalling(0));
      } catch (err) {
        toast(err.message, { kind: 'error' });
      }
      return;
    }
    const list = sentences(m.content || '', true);
    if (!list.length) { toast(TALK_T.nothingToRead); return; }
    reader.stop();
    reader.unlock(); // (inside the press: phones allow sound only after one)
    readingId = m.id;
    const language = scriptLanguage(m.content);
    for (const sentence of list) reader.say(sentence, { language });
    reader.end();
    scheduleRender();
  }

  // ---- voice conversations -----------------------------------------------------------------

  /** The conversation button in the message box. */
  function startTalk() {
    if (talk.active) return;
    if (!modelInfo().usable) {
      openModelPicker(composer.modelBtn, { placement: 'top-end' });
      return;
    }
    if (screenRunning()) { toast(SCREEN_T.sendLocked); return; }
    if (readingId) stopReading();
    talk.press();
  }

  /** A turn of the conversation, sent as a spoken message. */
  async function sendSpoken(text, onAssistant) {
    if (!modelInfo().usable) {
      toast(TALK_T.noModel, { kind: 'warning' });
      return false;
    }
    return send({ content: text, images: [], spoken: true, onAssistant });
  }

  /** The reply the conversation waits for, as the open chat has it now (after a reload, an idle stream). */
  function feedTalk() {
    const id = talk.replyId;
    if (!id || !state.chat) return;
    const m = findMsg(id);
    if (m) talk.reply(m, !m.pending && !state.chat.generating);
    else if (!state.chat.generating) talk.reply({ id, content: '' }, true); // (deleted on another device)
  }

  /** Load the open chat again when the PC has something this page doesn't show (written from another device). */
  function catchUp() {
    const chat = state.chat;
    if (!chat || !chat.id || chat.generating || sending) return;
    api.get(`/api/chats/${encodeURIComponent(chat.id)}`).then((fresh) => {
      const cur = state.chat;
      if (!cur || cur.id !== fresh.id || cur.generating || sending) return;
      fresh.messages = fresh.messages || [];
      if (!fresh.generating && fresh.updatedAt === cur.updatedAt && fresh.messages.length === cur.messages.length) return;
      const started = newTurn(cur, fresh, false);
      set({ chat: fresh });
      renderThread();
      if (started) anchorTurn(nodes.get(started)?.el);
      if (fresh.generating) connectStream(fresh.id);
    }).catch(() => {});
  }

  /** The chat list changed: when it has news about the open chat that isn't this page's own doing, load it. */
  function noticeList() {
    const chat = state.chat;
    if (!chat || !chat.id || state.route.name !== 'chat') return;
    const summary = state.chats.find((c) => c.id === chat.id);
    if (!summary) return;
    if (chat.generating || sending || Date.now() < ownUntil) {
      if (summary.updatedAt) chat.updatedAt = summary.updatedAt; // this page is up to date with that
      return;
    }
    if (summary.generating || (summary.updatedAt && summary.updatedAt !== chat.updatedAt)) catchUp();
  }

  /** Called when the app returns to the foreground or the network comes back. */
  function resume() {
    const chat = state.chat;
    if (!chat || !chat.id || state.route.name !== 'chat' || sending) return;
    if (chat.generating) {
      if (stream) stream.poke();
      else connectStream(chat.id);
    } else {
      catchUp(); // replies written while we were away (e.g. on another device)
    }
  }

  // ---- subscriptions ---------------------------------------------------------------------
  on('chat route sidebarCollapsed connection auth projects', renderTopbar);
  // The line under the message box says when a new chat would send search words to the internet.
  let footKey = '';
  on('chat settings status draftTools', () => {
    const key = `${webState().on}`;
    if (key !== footKey && main.classList.contains('is-empty')) renderFoot();
    footKey = key;
  });
  on('connection', renderBanner);
  on('chat chatStatus', () => scheduleRender());
  on('chat chatStatus status', renderQueue);
  on('chats', noticeList);
  on('chats', () => { if (state.route.name === 'chat' && state.chat && chatKind(state.chat)) threadBar.render(state.chat); });
  // Architect works in project chats and threads by itself: when the PC says something changed there
  // (Status.threads.version), the open one is read again, and a reply being written is followed.
  let threadsVersion = null;
  const followWork = () => {
    const chat = state.chat;
    if (!chat || !chat.id || state.route.name !== 'chat' || !chatKind(chat)) return;
    refreshChats(); // (the state and the checklist of the open thread come with the list)
    catchUp();
  };
  on('status', () => {
    const v = state.status?.threads?.version ?? null;
    if (v === threadsVersion) return;
    const first = threadsVersion === null;
    threadsVersion = v;
    if (!first) followWork();
  });
  onThreadChange((fresh) => {
    const chat = state.chat;
    if (fresh && chat && fresh.id === chat.id && !chat.generating && !sending) {
      Object.assign(chat, { thread: fresh.thread, kind: fresh.kind, updatedAt: chat.updatedAt });
      notify('chat');
    }
    followWork();
  });
  on('status', () => { if (state.chat?.generating) scheduleRender(); });
  on('settings', syncRain);
  on('settings', () => {
    if (main.classList.contains('is-empty')) {
      const text = greetingFor(state.settings?.userName);
      if (greetingFinal.textContent !== text) decodeGreeting();
    }
  });
  renderTopbar();
  renderBanner();
  syncRain();
  decodeGreeting();
  renderFoot();

  return {
    el: main,
    composer,
    openChat,
    openNew,
    newChat,
    park,
    adoptChat,
    stop,
    resume,
    get generating() { return !!state.chat?.generating; },
  };
}
