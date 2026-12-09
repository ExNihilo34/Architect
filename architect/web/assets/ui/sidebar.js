// Sidebar: brand, New chat, Projects, search, starred projects, Starred + Recents grouped by date,
// model status, account.
import { h, icon, mark, iconButton, clear, dateGroup, DATE_GROUPS, kbd, isPhone } from './dom.js';
import { state, set, on, navigate } from './store.js';
import { openMenu } from './overlay.js';
import { chatTitle, setStarred, renameChat, deleteChat } from './chatops.js';
import { projectsSupported, projectName, starredProjects } from './projectops.js';
import { openMoveDialog, renameProject, deleteProject, setProjectStarred } from './projects.js';
import { plainChats, threadsSupported, stateOf } from './threadstate.js';

/** "NVIDIA GeForce RTX 4070 (12 GB) · 32 GB RAM" → "RTX 4070 (12 GB) · 32 GB RAM" (fits the row). */
function shortHardware(text) {
  return text.replace(/\b(NVIDIA|AMD|Intel)\s+/gi, '').replace(/\b(GeForce|Radeon)\s+(?=[A-Z0-9])/g, '').replace(/\((R|TM)\)/gi, '').replace(/\s{2,}/g, ' ').trim();
}

export function createSidebar({ openModelPicker, toggleSidebar, closeDrawer }) {
  let renamingId = null;
  let renameEl = null; // the name field while a chat is being renamed
  let menuRow = null; // the row whose "More options" menu is open
  let listStale = false; // the list changed while one of those was in use: rebuild afterwards

  const collapseBtn = iconButton('sidebar', 'Close sidebar', { cls: 'only-desktop', kbd: kbd('mod', 'B'), onClick: () => toggleSidebar() });
  const head = h('div', { class: 'sidebar-head' },
    h('a', { class: 'sidebar-brand', href: '#/new', 'aria-label': 'Architect, new chat' }, mark(18), h('span', { class: 'wordmark' }, 'Architect')),
    collapseBtn);

  const newChat = h('button', { type: 'button', class: 'nav-row', 'aria-keyshortcuts': 'Control+Shift+O' },
    h('span', { class: 'new-chat-icon' }, icon('plus', 14)), h('span', {}, 'New chat'), h('span', { class: 'kbd' }, kbd('mod', 'shift', 'O')));
  newChat.addEventListener('click', () => {
    closeDrawer();
    navigate('#/new');
    document.dispatchEvent(new CustomEvent('architect:focus-composer'));
  });

  const projectsNav = h('a', { class: 'nav-row projects-nav', href: '#/projects', hidden: true }, icon('folder', 18), h('span', {}, 'Projects'));
  projectsNav.addEventListener('click', () => closeDrawer());

  const searchInput = h('input', { type: 'search', placeholder: 'Search chats', 'aria-label': 'Search chats', autocomplete: 'off', spellcheck: 'false', enterkeyhint: 'search' });
  const clearBtn = iconButton('x', 'Clear search', { size: 14, cls: 'xs search-clear', onClick: () => { searchInput.value = ''; set({ search: '' }); searchInput.focus(); } });
  clearBtn.hidden = true;
  searchInput.addEventListener('input', () => {
    clearBtn.hidden = !searchInput.value;
    set({ search: searchInput.value });
  });
  searchInput.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && searchInput.value) {
      e.stopPropagation();
      searchInput.value = '';
      clearBtn.hidden = true;
      set({ search: '' });
    }
  });
  const search = h('div', { class: 'search', role: 'search' }, icon('search', 16), searchInput, clearBtn);

  const list = h('nav', { class: 'chat-list scroll', 'aria-label': 'Chat history' });

  // Bottom: model status + account
  const statusDot = h('span', { class: 'dot' });
  const statusName = h('span', {});
  const statusHw = h('span', { class: 'status-hw' });
  const statusRow = h('button', { type: 'button', class: 'status-row', 'aria-haspopup': 'dialog', 'data-tip': 'Choose a model' },
    h('span', { class: 'status-text' }, h('span', { class: 'status-model' }, statusDot, statusName), statusHw),
    icon('chevronUp', 16));
  statusRow.addEventListener('click', () => openModelPicker(statusRow, { placement: 'top-start' }));

  const avatar = h('span', { class: 'avatar', 'aria-hidden': 'true' });
  const accountName = h('span', { class: 'account-name' });
  const accountRow = h('button', { type: 'button', class: 'account-row', 'aria-label': 'Settings', 'data-tip': 'Settings', 'data-kbd': kbd('mod', ',') },
    avatar, accountName, icon('gear', 18));
  accountRow.addEventListener('click', () => {
    closeDrawer();
    navigate(isPhone() ? '#/settings' : '#/settings/general');
  });

  const el = h('aside', { class: 'sidebar', id: 'sidebar', 'aria-label': 'Chats' },
    head,
    h('div', { class: 'sidebar-nav' }, newChat, projectsNav, search),
    list,
    h('div', { class: 'sidebar-foot' }, statusRow, accountRow));

  // ---- chat list -------------------------------------------------------------------------

  function rowMenu(anchor, c, rowEl) {
    rowEl.classList.add('menu-open');
    menuRow = rowEl;
    openMenu(anchor, [
      { label: c.starred ? 'Unstar' : 'Star', icon: c.starred ? 'starFilled' : 'star', onSelect: () => setStarred(c.id, !c.starred) },
      { label: 'Rename', icon: 'pencil', keepFocus: true, onSelect: () => { renamingId = c.id; renderList(); } },
      projectsSupported() ? { label: 'Move to project…', icon: 'folder', onSelect: () => openMoveDialog(c) } : null,
      { sep: true },
      { label: 'Delete', icon: 'trash', danger: true, onSelect: () => deleteChat(c.id) },
    ].filter(Boolean), {
      placement: 'bottom-start',
      title: chatTitle(c),
      onClose: () => {
        rowEl.classList.remove('menu-open');
        if (menuRow === rowEl) menuRow = null;
        if (listStale) renderList();
      },
    });
  }

  function renameInput(c) {
    const input = h('input', { class: 'chat-rename', value: chatTitle(c), 'aria-label': 'Chat name', maxlength: '200' });
    let done = false;
    const finish = (save, refocus = false) => {
      if (done) return;
      done = true;
      renamingId = null;
      renameEl = null;
      if (save) renameChat(c.id, input.value);
      renderList();
      // Enter and Esc leave the keyboard on the chat that was renamed, not at the top of the page.
      if (refocus) list.querySelector(`.chat-row[data-id="${CSS.escape(c.id)}"] .chat-link`)?.focus({ preventScroll: true });
    };
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); finish(true, true); }
      else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); finish(false, true); }
    });
    input.addEventListener('blur', () => finish(true));
    renameEl = input;
    requestAnimationFrame(() => { input.focus(); input.select(); });
    return input;
  }

  function row(c) {
    const current = state.route.name === 'chat' && state.route.id === c.id;
    const title = chatTitle(c);
    const rowEl = h('div', { class: `chat-row${current ? ' is-current' : ''}${c.generating ? ' has-dot' : ''}`, role: 'listitem', 'data-id': c.id });
    if (renamingId === c.id) {
      rowEl.appendChild(renameInput(c));
      return rowEl;
    }
    // A chat in a project: the project's name as a quiet suffix.
    const project = c.projectId ? state.projects.find((p) => p.id === c.projectId) : null;
    const link = h('a', { class: 'chat-link', href: `#/chat/${c.id}`, 'aria-current': current ? 'page' : undefined, draggable: 'false' },
      h('span', { class: `chat-title${project ? ' has-project' : ''}` }, title),
      project ? h('span', { class: 'chat-project' }, projectName(project)) : null);
    link.addEventListener('click', () => closeDrawer());
    link.addEventListener('dblclick', (e) => {
      if (isPhone()) return;
      e.preventDefault();
      renamingId = c.id;
      renderList();
    });
    rowEl.appendChild(link);
    if (c.generating) rowEl.appendChild(h('span', { class: 'dot ok pulse gen-dot', role: 'img', 'aria-label': 'Writing a reply' }));
    const more = iconButton('more', `More options for ${title}`, { size: 16, cls: 'sm chat-more', tip: 'More options', attrs: { 'aria-haspopup': 'menu' } });
    more.addEventListener('click', (e) => {
      e.preventDefault();
      rowMenu(more, c, rowEl);
    });
    rowEl.appendChild(more);
    return rowEl;
  }

  function renderList() {
    // The list is refreshed from the PC at any moment (a reply finished, another device did
    // something). A name being typed or an open menu would be thrown away by a rebuild: wait.
    if (renameEl?.isConnected || menuRow?.isConnected) {
      listStale = true;
      return;
    }
    listStale = false;
    const scrollTop = list.scrollTop;
    // Keyboard focus stays on the same chat (and the same control of its row) across a rebuild.
    const active = list.contains(document.activeElement) ? document.activeElement : null;
    const focusId = active?.closest('.chat-row')?.dataset.id;
    const focusSel = active?.classList.contains('chat-more') ? '.chat-more' : '.chat-link';
    try {
      buildList();
    } finally {
      list.scrollTop = scrollTop;
      if (focusId && !renameEl) list.querySelector(`.chat-row[data-id="${CSS.escape(focusId)}"] ${focusSel}`)?.focus({ preventScroll: true });
    }
  }

  function buildList() {
    clear(list);
    if (!state.chatsLoaded) {
      for (const w of [72, 88, 64, 80, 56]) list.appendChild(h('div', { class: 'chat-row', 'aria-hidden': 'true' }, h('span', { class: 'skeleton-line', style: { width: `${w}%`, margin: '0 10px' } })));
      return;
    }
    const q = state.search.trim().toLowerCase();
    // (A project's own chat and its threads are on the project's page, not among the chats.)
    const own = plainChats(state.chats);
    const chats = q ? own.filter((c) => chatTitle(c).toLowerCase().includes(q)) : own;
    if (!chats.length) {
      list.appendChild(h('div', { class: 'list-empty' },
        icon(q ? 'search' : 'compose', 18),
        q ? `No chats match “${state.search.trim()}”.` : 'No chats yet. Your conversations will appear here.'));
      return;
    }
    const section = (label, items, iconName) => {
      if (!items.length) return;
      list.appendChild(h('div', { class: 'list-label' }, iconName ? icon(iconName, 12) : null, label));
      const group = h('div', { role: 'list', 'aria-label': label });
      for (const c of items) group.appendChild(row(c));
      list.appendChild(group);
    };
    if (!q) projectSection();
    section('Starred', chats.filter((c) => c.starred));
    const now = Date.now();
    const groups = new Map(DATE_GROUPS.map((g) => [g, []]));
    for (const c of chats) if (!c.starred) groups.get(dateGroup(c.updatedAt, now)).push(c);
    for (const [label, items] of groups) section(label, items);
  }

  // ---- starred projects ------------------------------------------------------------------

  function projectMenu(anchor, p, rowEl) {
    rowEl.classList.add('menu-open');
    menuRow = rowEl;
    openMenu(anchor, [
      { label: p.starred ? 'Unstar' : 'Star', icon: p.starred ? 'starFilled' : 'star', onSelect: () => setProjectStarred(p, !p.starred) },
      { label: 'Rename', icon: 'pencil', onSelect: () => renameProject(p) },
      { sep: true },
      { label: 'Delete', icon: 'trash', danger: true, onSelect: () => deleteProject(p) },
    ], {
      placement: 'bottom-start',
      title: projectName(p),
      onClose: () => {
        rowEl.classList.remove('menu-open');
        if (menuRow === rowEl) menuRow = null;
        if (listStale) renderList();
      },
    });
  }

  /** Before "Starred": the starred projects (at most five), then "All projects". */
  function projectSection() {
    if (!projectsSupported()) return;
    const starred = starredProjects(state.projects);
    if (!starred.length) return;
    list.appendChild(h('div', { class: 'list-label' }, 'Projects'));
    const group = h('div', { role: 'list', 'aria-label': 'Starred projects' });
    for (const p of starred) {
      const current = state.route.name === 'project' && state.route.id === p.id;
      const name = projectName(p);
      const rowEl = h('div', { class: `chat-row project-row${current ? ' is-current' : ''}`, role: 'listitem', 'data-project': p.id });
      const link = h('a', { class: 'chat-link', href: `#/project/${encodeURIComponent(p.id)}`, 'aria-current': current ? 'page' : undefined, draggable: 'false' },
        icon('folder', 16), h('span', { class: 'chat-title' }, name));
      // A dot when one of its threads has a question or a result to look at.
      const waiting = threadsSupported(state.status) ? state.chats.filter((c) => c.projectId === p.id && c.kind === 'thread' && ['waiting', 'review', 'failed'].includes(stateOf(c))).length : 0;
      if (waiting) {
        link.appendChild(h('span', { class: 'row-dot', role: 'img', 'aria-label': waiting === 1 ? '1 thread needs you' : `${waiting} threads need you` }));
      }
      link.addEventListener('click', () => closeDrawer());
      const more = iconButton('more', `More options for ${name}`, { size: 16, cls: 'sm chat-more', tip: 'More options', attrs: { 'aria-haspopup': 'menu' } });
      more.addEventListener('click', (e) => {
        e.preventDefault();
        projectMenu(more, p, rowEl);
      });
      rowEl.append(link, more);
      group.appendChild(rowEl);
    }
    const all = h('a', { class: 'chat-row project-row all-projects', role: 'listitem', href: '#/projects' },
      h('span', { class: 'chat-link' }, icon('more', 16), h('span', { class: 'chat-title' }, 'All projects')));
    all.addEventListener('click', () => closeDrawer());
    group.appendChild(all);
    list.appendChild(group);
  }

  function renderNav() {
    projectsNav.hidden = !projectsSupported();
    const here = state.route.name === 'projects';
    projectsNav.classList.toggle('is-current', here);
    if (here) projectsNav.setAttribute('aria-current', 'page');
    else projectsNav.removeAttribute('aria-current');
  }

  // ---- status + account ------------------------------------------------------------------

  function renderStatus() {
    const st = state.status;
    const m = st?.model || {};
    let dot = '';
    let name = m.name || 'No model selected';
    // The banner over the conversation explains connection problems; here only the dot changes.
    if (state.connection === 'reconnecting') dot = 'warn pulse';
    else if (state.connection === 'offline') dot = 'err';
    else if (!m.id) dot = '';
    else if (m.state === 'loaded') dot = 'ok';
    else if (m.state === 'loading') { dot = 'warn pulse'; name = `${m.name} · ${Math.round((m.progress || 0) * 100)}%`; }
    else if (m.state === 'failed') dot = 'err';
    else if (m.state === 'downloading') dot = 'warn';
    statusDot.className = `dot ${dot}`.trim();
    statusName.textContent = name;
    statusHw.textContent = shortHardware(st?.hardware?.text || '');
    const conn = state.connection === 'reconnecting' ? ' Reconnecting to your PC.' : state.connection === 'offline' ? ' Can’t reach your PC.' : '';
    statusRow.setAttribute('aria-label', `Model: ${name}.${conn} Choose a model`);
  }

  function renderAccount() {
    const n = (state.settings?.userName || '').trim();
    avatar.textContent = n ? n[0].toUpperCase() : '';
    if (!n) avatar.appendChild(icon('users', 14));
    accountName.textContent = n || 'Settings';
    accountName.classList.toggle('is-placeholder', !n);
  }

  on('chats chatsLoaded route search projects', renderList);
  on('route status', renderNav);
  on('status connection', renderStatus);
  on('settings', renderAccount);
  renderList();
  renderNav();
  renderStatus();
  renderAccount();

  return {
    el,
    focusSearch() { searchInput.focus(); },
    setCollapsedLabel(collapsed) {
      collapseBtn.setAttribute('aria-label', collapsed ? 'Open sidebar' : 'Close sidebar');
      collapseBtn.dataset.tip = collapsed ? 'Open sidebar' : 'Close sidebar';
    },
  };
}
