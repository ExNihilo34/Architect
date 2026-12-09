// First-run setup: (1) welcome + detected hardware, (2) install llama.cpp, (3) pick a model,
// (4) done. Card-less, centred, over the faint background animation.
//
// Step 3 always offers both ways to a first model: one that is already on the PC (Architect looks
// for them by itself when it knows of none, and there is a folder dialog) or a download.
//
// Setup closes by itself (into the chat) when the server says it is done (Status.firstRun turns
// false) and this page didn't do it: setup was finished from the tray or another tab, or a model
// became ready. On a paired device llama.cpp can't be installed (the PC refuses it), so step 2
// waits for the PC instead of offering the Install button.
//
// A step is drawn once and then updated in place: progress (several updates a second) goes into
// the elements that show it, and choosing an option only moves the mark. The step is redrawn when
// it changes state (installing, installed, a model arrived); keyboard focus then goes back to the
// control in the same place.
import { api } from '../api.js';
import { h, icon, mark, fmtGB, fmtBytes, progressBar, setProgress, pct, metaLine, keepFocus, radioKeys, announce } from './dom.js';
import { state, on } from './store.js';
import { startRain, rainLevel } from '../rain.js';
import { toast } from './toasts.js';
import { onPC, setupDoneElsewhere } from './access.js';
import { downloadSlot, downloadState, downloadFraction } from './downloads.js';
import { openLogsDialog, addModelFolder } from './settings.js';
import { openFolderPicker, modelCount } from './folderpicker.js';

const BACKEND_INFO = {
  cuda: ['CUDA', 'Fastest on NVIDIA graphics cards'],
  vulkan: ['Vulkan', 'Works on most graphics cards (NVIDIA, AMD, Intel)'],
  hip: ['ROCm', 'For AMD Radeon graphics cards'],
  sycl: ['SYCL', 'For Intel Arc graphics cards'],
  cpu: ['Processor only', 'Works on every PC, but slower'],
};
const VC_REDIST_URL = 'https://aka.ms/vc14/vc_redist.x64.exe';
const VC_REDIST_RE = /https:\/\/aka\.ms\/[\w./-]*vc_redist[\w.-]*/i;
const SETTINGS_LOGS_RE = /\s*Details are in Settings → Logs\./;
const RETRY_PATIENCE_MS = 6000;

/**
 * An install problem in words, with what the owner can do about it next to it: the Microsoft
 * download as a real link when the Visual C++ runtime is what is missing, and the log.
 */
function installProblem(message, { vcMissing = false, details = true } = {}) {
  const url = VC_REDIST_RE.exec(message)?.[0] || '';
  // The address is offered as a link below; in the sentence it reads better in words. Settings
  // can't be opened during setup, so the PC's pointer to Settings → Logs is left out: "Show
  // details" below opens the same log.
  const text = (url ? message.replace(url, 'Microsoft') : message).replace(SETTINGS_LOGS_RE, '').trim();
  const links = [];
  if (url || vcMissing) {
    links.push(h('a', { class: 'link-btn', href: url || VC_REDIST_URL, target: '_blank', rel: 'noopener noreferrer' }, 'Download it from Microsoft', icon('external', 14)));
  }
  if (details) {
    const show = h('button', { type: 'button', class: 'link-btn' }, 'Show details');
    show.addEventListener('click', () => openLogsDialog({ source: 'app' }));
    links.push(show);
  }
  return h('div', { class: 'form-error install-problem', role: 'alert' }, icon('alert', 16),
    h('div', { class: 'install-problem-text' }, h('span', {}, text), links.length ? h('div', { class: 'install-problem-links' }, links) : null));
}

export function mountOnboarding(container, { onDone }) {
  const canvas = h('canvas', { class: 'rain', 'aria-hidden': 'true' });
  const progress = h('div', { class: 'onboard-progress', role: 'progressbar', 'aria-valuemin': '1', 'aria-valuemax': '4' },
    h('span'), h('span'), h('span'), h('span'));
  const stepBox = h('div', {});
  const screen = h('div', { class: 'screen', role: 'main' },
    canvas,
    h('div', { class: 'screen-brand' }, mark(18), h('span', { class: 'wordmark' }, 'Architect')),
    h('div', { class: 'screen-inner onboard' }, progress, stepBox));
  container.replaceChildren(screen);
  const anim = startRain(canvas, { enabled: rainLevel(state.settings) !== 'off', level: rainLevel(state.settings) });

  let step = 0;
  let hardware = null;
  let engine = null;
  let backend = '';
  let catalog = null;
  let models = null;
  let chosen = '';
  let installError = '';
  // Set while llama.cpp is being started again from step 2: {moved} turns true once the PC's
  // status has left the error it was in.
  let retrying = null;
  let retryTimer = 0;
  // True once this page started an install or a download: then reaching "set up" is this page's own
  // doing, and its steps carry on instead of closing.
  let ownAction = false;
  // Step 3, on the PC: the search for models that are already there (null until it was asked for;
  // {state: 'running' | 'done' | 'failed', folders, complete, ollama, error}), the folder that is
  // being added right now, and what there is to say about the last one that was added.
  let search = null;
  let adding = '';
  let folderNote = '';
  // Long lists start short, so both ways stay in view: {models, folders} turn true on "Show all".
  const showAll = { models: false, folders: false };
  const SHORT_MODELS = 4;
  const SHORT_FOLDERS = 3;
  let left = false;
  let bodyMin = 0; // step 2 keeps the height of its tallest state, so its buttons don't jump
  let live = null; // what the current step updates in place: {slots, hint, ...}
  const pc = onPC(state.auth);
  const subs = [];

  let entering = true; // animate a step only when it first appears, not on progress updates
  const go = (n) => {
    step = n;
    entering = true;
    bodyMin = 0;
    render();
    screen.scrollTop = 0;
    requestAnimationFrame(() => stepBox.querySelector('.btn-primary:not(:disabled):not([aria-disabled="true"])')?.focus({ preventScroll: true }));
    searchIfEmpty();
  };

  function frame(n, title, lead, body, actions) {
    [...progress.children].forEach((s, i) => { s.className = i < n ? 'is-done' : i === n ? 'is-current' : ''; });
    progress.setAttribute('aria-valuenow', String(n + 1));
    progress.setAttribute('aria-label', `Step ${n + 1} of 4`);
    return h('section', { class: 'onboard-step', 'aria-labelledby': 'onboard-title' },
      h('div', { class: 'onboard-kicker' }, `Step ${n + 1} of 4`),
      h('h1', { id: 'onboard-title' }, title),
      h('p', { class: 'lead' }, lead),
      body ? h('div', { class: 'onboard-body' }, body) : null,
      h('div', { class: 'onboard-actions' }, actions));
  }

  const backButton = (to) => {
    const back = h('button', { type: 'button', class: 'btn btn-ghost btn-lg', 'data-focus-key': 'back' }, 'Back');
    back.addEventListener('click', () => go(to));
    return back;
  };

  /** A list of role="radio" choices: clicking one moves the mark (nothing is redrawn). */
  function choiceList(label, items, isChosen, onChoose) {
    const list = h('div', { class: 'choice-list', role: 'radiogroup', 'aria-label': label });
    let sync = () => {};
    for (const it of items) {
      const choice = h('button', { type: 'button', class: 'choice', role: 'radio', 'aria-checked': String(isChosen(it.value)), 'data-focus-key': `choice:${it.value}` },
        h('span', { class: 'choice-radio' }), it.content);
      choice.addEventListener('click', () => {
        for (const c of list.children) c.setAttribute('aria-checked', String(c === choice));
        sync();
        onChoose(it.value);
      });
      list.appendChild(choice);
    }
    sync = radioKeys(list);
    return list;
  }

  // ---- step 1: welcome -------------------------------------------------------------------
  function hwItem(iconName, name, detail) {
    return h('div', { class: 'hw-item' }, h('span', { class: 'row-icon' }, icon(iconName, 16)),
      h('div', { class: 'row-text' }, h('div', { class: 'hw-name' }, name), detail ? h('div', { class: 'hw-detail' }, detail) : null));
  }
  function welcome() {
    let list;
    if (!hardware) {
      list = h('div', { class: 'hw-list', 'aria-label': 'Checking your PC' },
        ...[0, 1, 2].map(() => h('div', { class: 'hw-item' }, h('span', { class: 'row-icon' }), h('div', { class: 'row-text' }, h('div', { class: 'skeleton-line', style: { width: '55%' } }), h('div', { class: 'skeleton-line', style: { width: '35%', height: '8px', marginTop: '8px' } })))));
    } else {
      const gpu = (hardware.gpus || []).find((g) => !g.integrated) || (hardware.gpus || [])[0];
      list = h('div', { class: 'hw-list', 'aria-label': 'Your PC' },
        gpu ? hwItem('monitor', gpu.name, gpu.vramBytes ? `${fmtGB(gpu.vramBytes)} video memory` : 'Graphics card')
          : hwItem('monitor', 'No graphics card found', 'Models will run on the processor (slower)'),
        hwItem('memory', `${fmtGB(hardware.ramBytes || 0)} memory`, hardware.ramFreeBytes ? `${fmtGB(hardware.ramFreeBytes)} free right now` : ''),
        hwItem('chip', hardware.cpu || 'Processor', [hardware.cores ? `${hardware.cores} cores` : '', hardware.threads ? `${hardware.threads} threads` : '', hardware.os || ''].filter(Boolean).join(' · ')));
    }
    const next = h('button', { type: 'button', class: 'btn btn-primary btn-lg', 'data-focus-key': 'next' }, 'Get started', icon('chevronRight', 16));
    next.addEventListener('click', () => go(1));
    return frame(0, 'Welcome to Architect', 'Architect runs AI models privately on this PC. Nothing you type leaves your computer. Setup takes a few minutes.',
      h('div', {}, h('div', { class: 'section-label', style: { marginTop: '0', marginBottom: '8px' } }, 'Your PC'), list), [h('div', { class: 'grow' }), next]);
  }

  // ---- step 2: llama.cpp -----------------------------------------------------------------
  function engineStep() {
    const es = state.status?.engine || {};
    const sv = state.status?.server || {};
    const back = backButton(0);
    const vcMissing = engine?.vcRuntimeOk === false;
    if (es.state === 'ready') {
      const label = BACKEND_INFO[es.backend]?.[0] || es.backend || '';
      const installed = h('div', { class: 'install-done' }, icon('check', 18), h('span', {}, `llama.cpp ${es.version || ''}${label ? ` (${label})` : ''} is installed.`));
      const lead = 'Architect uses llama.cpp, a free and open-source engine, to run models on your PC.';
      // Installed is not yet running: when llama.cpp can't start (most often the Visual C++ runtime
      // is missing on a fresh Windows), say so here, where something can be done about it. Nothing
      // further on works without it (a download needs it running), and Architect doesn't start it
      // again by itself, so the way forward is "Try again", not Continue.
      const stuck = sv.state === 'error' && sv.message ? sv.message : '';
      if (stuck || retrying) {
        // While it starts the button stays where it is and keeps keyboard focus; it just does nothing.
        const again = h('button', { type: 'button', class: 'btn btn-primary btn-lg', 'aria-disabled': retrying ? 'true' : undefined, 'data-focus-key': 'next' },
          retrying ? [h('span', { class: 'spinner', 'aria-hidden': 'true' }), 'Starting…'] : 'Try again');
        again.addEventListener('click', () => { if (!retrying) startAgain(); });
        return frame(1, 'The AI engine is installed', lead,
          h('div', { style: { display: 'flex', flexDirection: 'column', gap: '12px' } }, installed,
            retrying ? h('div', { class: 'wait-line', role: 'status' }, h('span', { class: 'spinner', 'aria-hidden': 'true' }), h('span', {}, 'Starting llama.cpp…'))
              : installProblem(stuck, { vcMissing })),
          [back, h('div', { class: 'grow' }), again]);
      }
      const next = h('button', { type: 'button', class: 'btn btn-primary btn-lg', 'data-focus-key': 'next' }, 'Continue', icon('chevronRight', 16));
      next.addEventListener('click', () => go(2));
      return frame(1, 'The AI engine is ready', lead, h('div', { style: { display: 'flex', flexDirection: 'column', gap: '12px' } }, installed),
        [back, h('div', { class: 'grow' }), next]);
    }
    const installing = es.state === 'installing';
    const backends = engine?.backends || [];
    if (!backend) backend = backends[0] || 'cpu';
    if (!pc && !installing) {
      // Only the PC may install llama.cpp: say so, and move on by itself once it is installed there.
      return frame(1, 'Install the AI engine on your PC', 'Architect uses llama.cpp, a free and open-source engine, to run models. For your security, it can only be installed on the PC running Architect.',
        h('div', { class: 'install-status pc-only-wait' },
          h('div', { class: 'wait-line' }, h('span', { class: 'spinner', 'aria-hidden': 'true' }), h('span', {}, 'Waiting for llama.cpp to be installed on the PC…')),
          es.state === 'error' && es.message ? installProblem(es.message, { details: false }) : null),
        [back, h('p', { class: 'onboard-hint', role: 'status' }, 'This page moves on by itself once it’s installed.')]);
    }
    const problem = installing ? '' : (installError || (es.state === 'error' ? es.message || "llama.cpp couldn't be installed." : ''));
    let body;
    if (installing) {
      const msg = h('span', {}, es.message || 'Installing llama.cpp…');
      const percent = h('span', { class: 'tnum' }, pct(es.progress));
      const bar = progressBar(es.progress, 'thick', 'Installing llama.cpp');
      live = { install: { msg, percent, bar } };
      body = h('div', { class: 'install-status' }, h('div', { class: 'row-text' }, msg, percent), bar);
    } else if (!engine) {
      body = h('div', { class: 'choice-list' }, ...[0, 1].map(() => h('div', { class: 'choice' }, h('div', { class: 'skeleton-line', style: { width: '50%' } }))));
    } else {
      const list = choiceList('Engine version', backends.map((b, i) => {
        const [label, desc] = BACKEND_INFO[b] || [b, ''];
        return { value: b, content: [
          h('span', { class: 'choice-text' }, h('div', { class: 'hw-name' }, label), h('div', { class: 'row-desc' }, desc)),
          i === 0 ? h('span', { class: 'badge accent' }, 'Recommended') : null] };
      }), (b) => b === backend, (b) => { backend = b; });
      body = h('div', { style: { display: 'flex', flexDirection: 'column', gap: '12px' } }, list,
        problem ? installProblem(problem, { vcMissing }) : null);
    }
    // While it installs the button stays where it is and keeps keyboard focus; it just does nothing.
    const install = h('button', { type: 'button', class: 'btn btn-primary btn-lg', disabled: !installing && !engine, 'aria-disabled': installing ? 'true' : undefined, 'data-focus-key': 'next' },
      installing ? [h('span', { class: 'spinner', 'aria-hidden': 'true' }), 'Installing…'] : (problem ? 'Try again' : 'Install llama.cpp'));
    install.addEventListener('click', async () => {
      if (install.getAttribute('aria-disabled') === 'true') return;
      installError = '';
      const before = ownAction;
      ownAction = true; // before the request: the install may finish before its answer arrives
      install.setAttribute('aria-disabled', 'true');
      try {
        await api.post('/api/engine/install', { backend: backend === (engine?.backends || [])[0] ? 'auto' : backend });
      } catch (err) {
        ownAction = before;
        installError = err.message;
        render();
      }
    });
    return frame(1, 'Install the AI engine', 'Architect uses llama.cpp, a free and open-source engine, to run models. We picked the best version for your hardware.',
      body, [back, h('div', { class: 'grow' }), install]);
  }

  /**
   * "Try again" when llama.cpp is installed but didn't start: ask the PC to start it. The answer
   * comes as status updates (starting, then running, or the problem again).
   */
  async function startAgain() {
    retrying = { moved: false };
    render();
    try {
      await api.post('/api/server/restart', {});
    } catch (err) {
      retrying = null;
      toast(err.message, { kind: 'error' });
      if (step === 1 && !left) render();
      return;
    }
    // A start that fails at once can end in the very status it began with. If nothing has moved
    // after a while, show what is there instead of waiting for ever.
    clearTimeout(retryTimer);
    retryTimer = setTimeout(() => {
      if (!retrying || left || ['starting', 'restarting'].includes(state.status?.server?.state)) return;
      retrying = null;
      if (step === 1) render();
    }, RETRY_PATIENCE_MS);
  }

  // ---- step 3: model ---------------------------------------------------------------------
  // Two ways, always both on the page: use a model that is already on the PC, or download one.
  // On the PC the first way can look for models by itself (POST /api/models/find: other AI apps'
  // folders, the user's folders, the drives) and offers a folder dialog; a folder that is chosen
  // goes into the model-folder setting, Architect reads it, and its models join the list above. A
  // paired device can't look at the PC's folders (the PC refuses it), so it is told where to do it.
  const usable = (list) => (list?.models || []).filter((m) => m.usable !== false);

  /** Look for models on this PC (PC only). The answer takes up to about 15 seconds. */
  async function runSearch() {
    if (!pc || search?.state === 'running') return;
    const mine = { state: 'running', folders: [], complete: true, ollama: false, error: '' };
    search = mine;
    folderNote = '';
    if (step === 2) render();
    try {
      const out = await api.post('/api/models/find', {});
      mine.folders = (Array.isArray(out?.folders) ? out.folders : []).filter((f) => f && typeof f.path === 'string' && f.path);
      mine.complete = out?.complete !== false;
      mine.ollama = out?.ollama === true;
      mine.state = 'done';
    } catch (err) {
      mine.state = 'failed';
      mine.error = err.message;
    }
    if (left || search !== mine) return;
    if (step === 2) {
      render();
      if (mine.state === 'done') announce(mine.folders.length ? `Found ${mine.folders.length === 1 ? 'a folder' : `${mine.folders.length} folders`} with models on this PC.` : 'No models were found on this PC.');
    }
  }

  /** Start looking by itself when step 3 has no model to offer yet. */
  function searchIfEmpty() {
    if (pc && step === 2 && !left && models && !search && !adding && !usable(models).length) runSearch();
  }

  /**
   * Use a folder: add it to the model folders, let Architect read it and wait for its models.
   * expected: how many models the PC counted in it (null when it didn't count).
   */
  async function useFolder(path, expected = null) {
    if (adding || !path) return;
    const before = ownAction;
    // Before the request: with a model on the PC, setup counts as done, and it is this page's doing.
    ownAction = true;
    adding = path;
    folderNote = '';
    render();
    const known = new Set((models?.models || []).map((m) => m.id));
    let fresh = [];
    try {
      await addModelFolder(path);
      // Architect reads the folder in the background and doesn't say when it is done: ask for the
      // list until the new models are in it. A folder that should have models gets more patience.
      const until = Date.now() + (expected === 0 ? 5000 : expected ? 30000 : 12000);
      while (!left && !fresh.length && Date.now() < until) {
        await new Promise((r) => { setTimeout(r, 600); });
        try {
          const now = await api.get('/api/models');
          fresh = usable(now).filter((m) => !known.has(m.id));
          if (fresh.length) models = now;
        } catch { /* try again */ }
      }
      if (!fresh.length) folderNote = `Architect found no new models it can use in ${path}. Model files end in .gguf.`;
    } catch { /* the reason was shown as a toast */ }
    if (left) return;
    adding = '';
    if (fresh.length) {
      if (search) search.folders = search.folders.filter((f) => f.path !== path);
      if (!chosen) chosen = (fresh.find((m) => m.fit === 'gpu') || fresh[0]).id;
      announce(`${fresh.length === 1 ? `${fresh[0].name} is` : `${fresh.length} models are`} ready to choose.`);
    } else {
      ownAction = before;
    }
    if (step === 2) render();
  }

  async function browse() {
    if (adding) return;
    const picked = await openFolderPicker();
    if (picked && !left) useFolder(picked.path, picked.models);
  }

  /** "Show all 12 models": opens a list that started short; the keyboard goes to the first new row. */
  function showAllLink(what, label) {
    const link = h('button', { type: 'button', class: 'link-btn way-more', 'data-focus-key': `all:${what}` }, label);
    link.addEventListener('click', () => {
      const rows = () => [...stepBox.querySelectorAll(what === 'models' ? '.way [role="radio"]' : '.found-folder .btn')];
      const before = new Set(rows().map((r) => r.dataset.focusKey));
      showAll[what] = true;
      render();
      (rows().find((r) => !before.has(r.dataset.focusKey)) || rows().pop())?.focus({ preventScroll: true });
    });
    return link;
  }

  /** One folder the search found, with its one action. */
  function foundRow(f) {
    const n = Number(f.models) || 0;
    const names = (Array.isArray(f.names) ? f.names : []).filter((x) => typeof x === 'string');
    const more = n - names.length;
    const what = [n ? modelCount(n) : '', f.sizeBytes ? fmtBytes(f.sizeBytes) : '', names.length ? `${names.join(', ')}${more > 0 ? ` and ${more} more` : ''}` : ''].filter(Boolean).join(' · ');
    const busy = adding === f.path;
    const btn = h('button', { type: 'button', class: 'btn btn-secondary btn-sm', 'aria-disabled': adding ? 'true' : undefined, 'aria-label': `Use the folder ${f.path}`, 'data-focus-key': `use:${f.path}` },
      busy ? [h('span', { class: 'spinner', 'aria-hidden': 'true' }), 'Adding…'] : 'Use this folder');
    btn.addEventListener('click', () => { if (!adding) useFolder(f.path, n || null); });
    return h('div', { class: 'choice found-folder', style: { cursor: 'default' } },
      h('span', { class: 'row-icon' }, icon('folder', 16)),
      h('span', { class: 'choice-text' },
        h('div', { class: 'hw-name' }, f.app || f.name || f.path),
        h('div', { class: 'found-path', title: f.path }, f.path),
        what ? h('div', { class: 'model-meta' }, what) : null),
      btn);
  }

  /** "Use a model I already have": the models Architect knows, what the search found, and the folder dialog. */
  function haveSection(local, next) {
    const found = pc && search?.state === 'done' ? search.folders : [];
    const head = h('div', { class: 'way-head' }, h('h2', { class: 'way-title', id: 'way-have' }, 'Use a model I already have'));
    if (local.length || found.length) {
      // With models or folders listed the other way can lie below the edge of the window:
      // it is named up here too, and one press goes there.
      const jump = h('button', { type: 'button', class: 'link-btn way-jump', 'data-focus-key': 'jump' }, 'or download a new one', icon('arrowDown', 14));
      jump.addEventListener('click', () => {
        const to = stepBox.querySelector('#way-get');
        to?.scrollIntoView({ block: 'start' });
        to?.focus({ preventScroll: true });
      });
      head.appendChild(jump);
    }
    const box = h('section', { class: 'way', 'aria-labelledby': 'way-have' }, head);
    if (local.length) {
      // A long list starts with its first few models (the chosen one among them).
      let shown = local;
      if (!showAll.models && local.length > SHORT_MODELS + 1) {
        shown = local.slice(0, SHORT_MODELS);
        const picked = local.find((m) => m.id === chosen);
        if (picked && !shown.includes(picked)) shown[SHORT_MODELS - 1] = picked;
      }
      box.appendChild(choiceList('Models on this PC', shown.map((m) => ({
        value: m.id,
        content: h('span', { class: 'choice-text' }, h('div', { class: 'hw-name' }, m.name), metaLine(m, { cls: 'model-meta' })),
      })), (id) => id === chosen, (id) => { chosen = id; next.disabled = false; updateModelStep(); }));
      if (shown.length < local.length) box.appendChild(showAllLink('models', `Show all ${local.length} models`));
    }
    if (!pc) {
      box.appendChild(h('p', { class: 'group-note pc-only-note' }, local.length
        ? 'To use models from another folder, choose the folder on the PC running Architect.'
        : 'To use models that are already on the PC, choose their folder on the PC running Architect.'));
      return box;
    }
    if (search?.state === 'running') {
      box.appendChild(h('div', { class: 'wait-line way-wait', role: 'status' }, h('span', { class: 'spinner', 'aria-hidden': 'true' }), h('span', {}, 'Looking for models on this PC…')));
    } else if (found.length) {
      const shown = showAll.folders || found.length <= SHORT_FOLDERS + 1 ? found : found.slice(0, SHORT_FOLDERS);
      box.appendChild(h('div', { class: 'section-label' }, 'Found on this PC'));
      box.appendChild(h('div', { class: 'choice-list' }, shown.map(foundRow)));
      if (shown.length < found.length) box.appendChild(showAllLink('folders', `Show all ${found.length} folders`));
      if (!search.complete) box.appendChild(h('p', { class: 'way-note' }, 'Architect didn’t have time to look everywhere. If your models aren’t listed, choose their folder.'));
    } else if (search?.state === 'done') {
      const where = search.complete ? 'Architect looked in your own folders, in other AI apps and on your drives' : 'Architect looked through part of this PC';
      box.appendChild(h('p', { class: 'way-note' }, local.length ? `${where} and found no other models.` : `${where} and found no models.`,
        search.ollama ? ' Models from Ollama are kept in Ollama’s own format, which Architect can’t read: download the model below instead.' : ''));
    } else if (search?.state === 'failed') {
      box.appendChild(h('p', { class: 'way-note' }, search.error || 'Architect couldn’t look for models just now.'));
    }
    // A folder from the dialog is being read: what was found stays where it is.
    if (adding && !found.some((f) => f.path === adding)) {
      box.appendChild(h('div', { class: 'wait-line way-wait', role: 'status' }, h('span', { class: 'spinner', 'aria-hidden': 'true' }), h('span', {}, 'Reading the models in ', h('span', { class: 'found-path inline' }, adding), '…')));
    }
    if (folderNote && !adding) box.appendChild(h('p', { class: 'way-note', role: 'status' }, folderNote));
    const pick = h('button', { type: 'button', class: 'btn btn-secondary btn-sm', 'aria-disabled': adding ? 'true' : undefined, 'data-focus-key': 'browse' },
      icon('folder', 14), local.length || found.length ? 'Look in another folder…' : 'Choose a folder…');
    pick.addEventListener('click', browse);
    const actions = h('div', { class: 'way-actions' }, pick);
    if (search?.state !== 'running') {
      const again = h('button', { type: 'button', class: 'btn btn-ghost btn-sm', 'aria-disabled': adding ? 'true' : undefined, 'data-focus-key': 'search' },
        icon('search', 14), search ? 'Search again' : 'Search this PC');
      again.addEventListener('click', () => { if (!adding) runSearch(); });
      actions.appendChild(again);
    }
    box.appendChild(actions);
    return box;
  }

  function modelStep() {
    const back = backButton(1);
    const downloads = state.status?.downloads || [];
    const body = h('div', { class: 'ways' });
    const local = usable(models);
    // A model that just arrived is chosen already when the list is drawn (not one redraw later).
    if (chosen && !local.some((m) => m.id === chosen)) chosen = '';
    if (!chosen && local.length) chosen = (local.find((m) => m.current) || local.find((m) => m.fit === 'gpu') || local[0]).id;
    const next = h('button', { type: 'button', class: 'btn btn-primary btn-lg', disabled: !chosen, 'data-focus-key': 'next' }, 'Continue', icon('chevronRight', 16));
    const slots = new Map();
    if (!models || !catalog) {
      body.append(...[0, 1, 2].map(() => h('div', { class: 'choice' }, h('div', { class: 'choice-text' }, h('div', { class: 'skeleton-line', style: { width: '45%' } }), h('div', { class: 'skeleton-line', style: { width: '70%', height: '8px', marginTop: '10px' } })))));
    } else {
      body.appendChild(haveSection(local, next));
      const get = h('section', { class: 'way', 'aria-labelledby': 'way-get' },
        h('h2', { class: 'way-title', id: 'way-get', tabindex: '-1' }, 'Download a new one'));
      const installedNames = new Set(local.map((m) => m.name));
      // Keep the choice short: models that run on this PC, best fit first, at most four. A download
      // that is running or stopped half-way always has its row, whatever its rank.
      const rank = { gpu: 0, partial: 1, cpu: 2 };
      const active = (c) => ['downloading', 'failed'].includes(downloadState(downloads.find((d) => d.id === c.id)));
      const fits = catalog.filter((c) => !installedNames.has(c.name) && c.fit !== 'too-big')
        .sort((a, b) => (rank[a.fit] ?? 3) - (rank[b.fit] ?? 3));
      const recs = [...fits.slice(0, 4), ...catalog.filter((c) => active(c) && !fits.slice(0, 4).includes(c))];
      if (recs.length) {
        get.appendChild(h('div', { class: 'section-label' }, 'Recommended for your PC'));
        const list = h('div', { class: 'choice-list' });
        for (const c of recs) {
          const slot = downloadSlot({
            id: c.id, name: c.name, cls: 'choice-dl',
            progressText: () => 'Downloading',
            idle: (d, start) => {
              if (downloadState(d) === 'done') return h('span', { class: 'installed-label' }, icon('check', 14), 'Downloaded');
              const btn = h('button', { type: 'button', class: 'btn btn-secondary btn-sm' }, icon('download', 14), 'Download');
              btn.addEventListener('click', () => start(btn));
              return btn;
            },
            onStart: () => {
              const before = ownAction;
              ownAction = true;
              return () => { ownAction = before; };
            },
          });
          slots.set(c.id, slot);
          list.appendChild(h('div', { class: 'choice', style: { cursor: 'default' }, 'data-focus-key': `dl:${c.id}` },
            h('span', { class: 'choice-text' }, h('div', { class: 'hw-name' }, c.name),
              h('div', { class: 'row-desc' }, c.description),
              metaLine({ sizeBytes: c.sizeBytes, fit: c.fit, fitText: c.fitText }, { cls: 'model-meta' }),
              slot.note),
            slot.el));
        }
        get.appendChild(list);
      } else {
        get.appendChild(h('p', { class: 'way-note' }, 'The models that fit this PC are on it already. You can download others later in Settings → Models.'));
      }
      body.appendChild(get);
    }
    next.addEventListener('click', async () => {
      next.disabled = true;
      ownAction = true; // from here on this page finishes setup itself
      try {
        if (state.status?.model?.id !== chosen) await api.post('/api/models/select', { id: chosen });
        go(3);
      } catch (err) {
        toast(err.message, { kind: 'error' });
        next.disabled = false;
      }
    });
    // Say why Continue is off instead of leaving a dead button.
    const hint = models && catalog ? h('p', { class: 'onboard-hint', role: 'status' }) : null;
    live = { slots, hint };
    updateModelStep();
    return frame(2, 'Choose your first model', 'A model is the “brain” Architect runs. Use one you already have, or download a new one. Each shows how well it fits this PC.',
      body, [back, hint || h('div', { class: 'grow' }), next]);
  }

  /** Step 3 follows the downloads without being redrawn. */
  function updateModelStep() {
    if (!live?.slots) return;
    const downloads = state.status?.downloads || [];
    for (const [id, slot] of live.slots) slot.update(downloads.find((d) => d.id === id));
    if (live.hint) {
      const running = downloads.find((d) => d.state === 'downloading');
      let text = '';
      if (!chosen) {
        if (adding) text = 'Reading the models in that folder…';
        else if (running) text = `Continue becomes available when the download finishes${running.total ? ` (${pct(downloadFraction(running))})` : ''}.`;
        else if (!pc) text = 'Download a model to continue. You can add more later.';
        else if (search?.state === 'running') text = 'Looking for your models. You can also download one.';
        else if (search?.state === 'done' && search.folders.length) text = 'Use a folder or download a model to continue.';
        else text = 'Choose a folder or download a model to continue.';
      }
      if (live.hint.textContent !== text) live.hint.textContent = text;
    }
  }

  // ---- step 4: done ----------------------------------------------------------------------
  function doneStep() {
    const name = (models?.models || []).find((m) => m.id === chosen)?.name || state.status?.model?.name || 'your model';
    const start = h('button', { type: 'button', class: 'btn btn-primary btn-lg', 'data-focus-key': 'next' }, 'Start chatting', icon('chevronRight', 16));
    start.addEventListener('click', () => finish());
    return frame(3, 'You’re all set', `Architect starts with your PC and loads ${name} automatically. You can switch models any time from the model button in the message box.`,
      h('div', { class: 'hw-list' },
        pc ? hwItem('phone', 'Use Architect on your iPhone', 'Settings → Remote access, then Connect iPhone') : null,
        hwItem('cube', 'Add more models', pc ? 'Settings → Models: download one, or add a folder with models you have' : 'Settings → Models → Download')),
      [h('div', { class: 'grow' }), start]);
  }

  function render() {
    const views = [welcome, engineStep, modelStep, doneStep];
    // Step 2 goes through three states of different height: keep the tallest, so the button that
    // was just pressed stays under the pointer.
    if (step === 1) bodyMin = Math.max(bodyMin, stepBox.querySelector('.onboard-body')?.offsetHeight || 0);
    live = null;
    const view = views[step]();
    if (entering) view.classList.add('is-new');
    entering = false;
    const body = view.querySelector('.onboard-body');
    if (step === 1 && bodyMin && body) body.style.minHeight = `${bodyMin}px`;
    const hadFocus = stepBox.contains(document.activeElement) && document.activeElement !== document.body;
    keepFocus(stepBox, () => stepBox.replaceChildren(view));
    if (hadFocus && !stepBox.contains(document.activeElement)) {
      // The control that had focus is gone (a download became a model on this PC): the way forward.
      (stepBox.querySelector('.btn-primary:not(:disabled)') || stepBox.querySelector('button:not(:disabled)'))?.focus({ preventScroll: true });
    }
  }

  function finish() {
    destroy();
    onDone();
  }

  /** Setup was finished somewhere else: close and go to the chat. */
  function leave() {
    if (left) return;
    destroy();
    // The app first, then the message: a toast finds its place from the page it lands on.
    onDone();
    toast('Architect is set up and ready.', { kind: 'success' });
  }

  function destroy() {
    left = true;
    // A search nobody is waiting for any more ends at once on the PC.
    if (search?.state === 'running') api.post('/api/models/find/cancel', {}).catch(() => {});
    clearTimeout(retryTimer);
    anim.stop();
    subs.forEach((off) => off());
  }

  // Data
  api.get('/api/hardware').then((hw) => { hardware = hw; if (step === 0) render(); }).catch(() => { hardware = {}; if (step === 0) render(); });
  const loadEngine = () => api.get('/api/engine').then((e) => { engine = e; if (step === 1 && !left) render(); }).catch(() => { if (!engine) engine = { backends: ['cpu'] }; });
  loadEngine();
  const loadModels = () => Promise.all([api.get('/api/models'), api.get('/api/catalog')]).then(([m, c]) => {
    models = m;
    catalog = c;
    if (step === 2 && !left) render();
    searchIfEmpty();
  }).catch(() => {});
  loadModels();

  let lastEngine = '';
  const doneSeen = new Set((state.status?.downloads || []).filter((d) => d.state === 'done').map((d) => d.id));
  subs.push(on('status', () => {
    if (setupDoneElsewhere(state.status, { ownAction })) { leave(); return; }
    const es = state.status?.engine || {};
    // Redraw step 2 when the install changes state; its progress goes into the bar that is there.
    const sv = state.status?.server || {};
    if (retrying) {
      if (sv.state !== 'error') retrying.moved = true;
      // It runs, or it failed again (the same message or another).
      if (sv.state === 'running' || (sv.state === 'error' && retrying.moved)) retrying = null;
    }
    const ek = `${es.state}|${es.state === 'installing' ? '' : es.message}|${sv.state === 'error' ? sv.message : ''}|${retrying ? 'starting' : ''}`;
    if (step === 1) {
      if (ek !== lastEngine) {
        const wasInstalling = lastEngine.startsWith('installing');
        lastEngine = ek;
        render();
        // After an install ends, ask the PC again: on success for what it installed, on failure for
        // why (e.g. whether the Visual C++ runtime is missing).
        if (wasInstalling && es.state !== 'installing') loadEngine();
      } else if (es.state === 'installing' && live?.install) {
        const msg = es.message || 'Installing llama.cpp…';
        if (live.install.msg.textContent !== msg) live.install.msg.textContent = msg;
        live.install.percent.textContent = pct(es.progress);
        setProgress(live.install.bar, es.progress);
      }
    } else {
      lastEngine = ek;
    }
    const downloads = state.status?.downloads || [];
    const fresh = downloads.filter((d) => d.state === 'done' && !doneSeen.has(d.id));
    for (const d of fresh) doneSeen.add(d.id);
    if (step === 2) updateModelStep();
    if (fresh.length) loadModels(); // a model arrived: the list of models on this PC changes
  }));
  render();

  return { destroy };
}
