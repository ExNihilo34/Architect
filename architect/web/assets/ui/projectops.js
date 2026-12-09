// Projects without the page: the words, the pure helpers the pages draw from (capacity line, card
// meta line, search, file rows, the upload queue's states) and the calls to the PC. No DOM here, so
// tests/web/projects.test.mjs runs it in node. The pages and dialogs are in ui/projects.js.
import { api, ApiError, NETWORK_ERROR } from '../api.js';
import { state, set, notify } from './store.js';

// ---- words (design 1.3) -----------------------------------------------------------------------

export const T = Object.freeze({
  empty: 'A project keeps chats, instructions and files for one topic together.',
  noMatch: (q) => `No projects match "${q}".`,
  noChats: 'No chats in this project yet.',
  gone: "That project doesn't exist any more.",
  fileGone: "That file isn't in the project any more.",
  addInstructions: 'Add instructions',
  instructionsHelp: 'Tell the model how to answer in this project. This applies to every chat here.',
  noFiles: 'Add files the model should know: PDFs, documents, notes.',
  placeholder: 'Start a chat in this project',
  descHelp: "Only for you. The model doesn't read this.",
  descLabel: 'What is it about? (optional)',
  viewTextLine: 'This is the text the model reads.',
  noModel: 'Load a model to see how much of this it can read.',
  tooMuchSearch: 'Too much to read at once. Architect picks the best passages for each message, and the model can search the files.',
  tooMuchAuto: "Too much to read at once. Architect picks the best passages for each message. This model can't search the files itself, so answers may miss things.",
  dropHere: 'Drop files to add them',
  waiting: 'Waiting…',
  reading: 'Reading…',
  interrupted: 'Upload interrupted.',
  tooLarge: 'This file is larger than 20 MB.',
  emptyFile: 'This file is empty.',
  fileOnChat: 'Files go into projects. Create a project with this file?',
  filesOnChat: 'Files go into projects. Create a project with these files?',
  deleted: 'Project deleted',
  stale: 'This may be out of date.',
});

export const MAX_FILE_BYTES = 20 * 1024 * 1024;
export const UPLOAD_BUSY = 'Another file is being uploaded. Try again in a moment.';
export const UNDO_MS = 10000;

const KIND_LABELS = { pdf: 'PDF', docx: 'Word', pptx: 'PowerPoint', xlsx: 'Excel', epub: 'EPUB', html: 'HTML', text: 'Text' };

// ---- pure helpers -------------------------------------------------------------------------------

const str = (v) => (typeof v === 'string' ? v : '');
const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : 0);

/** Does the PC have projects (Status.features)? An older Architect doesn't. */
export function projectsSupported(status = state.status) {
  return Array.isArray(status?.features) && status.features.includes('projects');
}

export function projectName(p) {
  return str(p?.name).trim() || 'Project';
}

export function plural(n, one, many = `${one}s`) {
  return `${n} ${n === 1 ? one : many}`;
}

/** The mono line of a project card: "5 files · 12 chats · 3 days ago" (ago is already worded). */
export function metaLine(p, ago = '') {
  const files = Array.isArray(p?.files) ? p.files.length : num(p?.files);
  return [plural(files, 'file'), plural(num(p?.chats), 'chat'), ago].filter(Boolean).join(' · ');
}

/** The projects whose name or description contains q (any case); all of them for an empty q. */
export function filterProjects(list, q) {
  const needle = str(q).trim().toLowerCase();
  if (!Array.isArray(list)) return [];
  if (!needle) return list;
  return list.filter((p) => projectName(p).toLowerCase().includes(needle) || str(p?.description).toLowerCase().includes(needle));
}

/** "471 KB", "3.7 MB", "512 B". */
export function fmtSize(n) {
  const b = num(n);
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${Math.round(b / 1024)} KB`;
  return `${(b / (1024 * 1024)).toFixed(1)} MB`;
}

export function kindLabel(kind) {
  return KIND_LABELS[kind] || 'File';
}

/** About how many tokens a text is, as architect.tools.est_tokens counts (errs on the high side). */
export function estTokens(text) {
  const s = str(text);
  if (!s) return 0;
  let ascii = 0;
  let other = 0;
  for (const ch of s) {
    if (ch.codePointAt(0) < 0x80) ascii++;
    else other++;
  }
  return Math.ceil(ascii / 3 + other / 1.5);
}

const fmtInt = (n) => Math.round(n).toLocaleString('en-US');

/**
 * The capacity line of the Files card: {text, fill (0..1), warn}, or null when there is nothing to
 * say (no file the model can read yet). knowledge is Project.knowledge.
 */
export function capacity(knowledge, files) {
  const ready = (Array.isArray(files) ? files : []).some((f) => f && f.status === 'ready');
  if (!ready || !knowledge || typeof knowledge !== 'object') return null;
  const ctx = num(knowledge.contextSize);
  if (!ctx || !knowledge.mode) return { text: T.noModel, fill: 0, warn: false, bar: false };
  const tokens = num(knowledge.tokens);
  const budget = num(knowledge.budget) || ctx;
  if (knowledge.mode === 'full') {
    const p = Math.max(1, Math.round((tokens / ctx) * 100));
    const model = str(knowledge.modelName).trim() || 'the model';
    return { text: `Read in full with every message · ${p} % of ${model}'s context size`, fill: Math.min(1, tokens / budget), warn: false, bar: true };
  }
  return { text: knowledge.mode === 'search' ? T.tooMuchSearch : T.tooMuchAuto, fill: 1, warn: true, bar: true };
}

/**
 * The line under the instructions field: how much of the loaded model's context they take, once
 * that is worth saying (a tenth of it or more). '' otherwise or when no model is loaded.
 */
export function instructionsWarning(text, contextSize) {
  const ctx = num(contextSize);
  const a = estTokens(text);
  if (!ctx || a < ctx / 10) return '';
  return `These instructions use ${fmtInt(a)} of this model's context size of ${fmtInt(ctx)} tokens.`;
}

/** The first lines of the instructions for the card (at most 4 lines, 280 characters). */
export function instructionsPreview(text) {
  const lines = str(text).replace(/\r/g, '').split('\n').map((l) => l.trim()).filter(Boolean).slice(0, 4);
  const out = lines.join('\n');
  return out.length > 280 ? `${out.slice(0, 279).trimEnd()}…` : out;
}

/** A file row's second line: {text, warn}. devices maps device ids to names (PC only). */
export function fileLine(f, devices = null) {
  if (!f || typeof f !== 'object') return { text: '', warn: false };
  if (f.status === 'processing') return { text: T.reading, warn: false };
  if (f.status === 'empty' || f.status === 'failed') return { text: str(f.note) || 'No text found in this file.', warn: true };
  const who = str(f.addedBy);
  const device = who && who !== 'pc' && devices ? devices.get(who) : '';
  return { text: `${kindLabel(f.kind)} · ${fmtSize(f.sizeBytes)}`, warn: false, by: device ? `added from ${device}` : '', note: str(f.note) };
}

/** A chat's preview line without the marks of Markdown ("**EUR 14,200**" → "EUR 14,200"). */
export function plainPreview(text) {
  return str(text).replace(/\s*\[\d{1,3}\]/g, '').replace(/[*_`#>~]+/g, '').replace(/\s+/g, ' ').trim();
}

/** "Offer roof.pdf" → "Offer roof": the name of a project made from a dropped file. */
export function nameFromFile(name) {
  const base = str(name).split(/[\\/]/).pop() || '';
  const stem = base.replace(/\.[A-Za-z0-9]{1,8}$/, '').replace(/[_]+/g, ' ').replace(/\s+/g, ' ').trim();
  return (stem || 'New project').slice(0, 200);
}

const PICTURE_TYPES = /^image\//;
const PICTURE_EXT = /\.(png|jpe?g|gif|webp|heic|heif|bmp|tiff?)$/i;
/** Is this a picture (it goes into the message, not into a project)? */
export function isPicture(file) {
  return PICTURE_TYPES.test(str(file?.type)) || (!str(file?.type) && PICTURE_EXT.test(str(file?.name)));
}

/** What can be said about a file before it is sent: a refusal sentence, or ''. */
export function precheck(file) {
  const size = num(file?.size);
  if (size === 0) return T.emptyFile;
  if (size > MAX_FILE_BYTES) return T.tooLarge;
  return '';
}

/**
 * What a failed upload means: {kind: 'retry' | 'interrupted' | 'refused', text}. 409 "busy" (another
 * device is uploading) is tried again by itself; no answer at all means the connection broke.
 */
export function uploadOutcome(status, message) {
  const msg = str(message);
  if (!status) return { kind: 'interrupted', text: T.interrupted };
  if (status === 409 && msg === UPLOAD_BUSY) return { kind: 'retry', text: T.waiting };
  if (status === 408) return { kind: 'interrupted', text: T.interrupted };
  return { kind: 'refused', text: msg || 'Architect couldn’t add this file.' };
}

/** The status words of an upload row. */
export function uploadText(u) {
  if (!u) return '';
  if (u.state === 'uploading') return `Uploading… ${Math.max(0, Math.min(100, Math.round((u.progress || 0) * 100)))} %`;
  if (u.state === 'interrupted') return T.interrupted;
  if (u.state === 'refused') return u.error || '';
  return T.waiting;
}

/** Does the project still have files being read (so the page asks again in a second)? */
export function stillReading(p) {
  return Array.isArray(p?.files) && p.files.some((f) => f && f.status === 'processing');
}

/** The chats of one project from the chat list, newest first (the list is already sorted). */
export function chatsOf(chats, id) {
  return (Array.isArray(chats) ? chats : []).filter((c) => c && c.projectId === id);
}

/** Starred projects for the sidebar: at most five. */
export function starredProjects(list) {
  return (Array.isArray(list) ? list : []).filter((p) => p && p.starred).slice(0, 5);
}

/** Where a chat would be moved, filtered by the move dialog's search. */
export function moveTargets(list, q, currentId = '') {
  return filterProjects(list, q).map((p) => ({ id: p.id, name: projectName(p), current: p.id === currentId }));
}

// ---- the PC -----------------------------------------------------------------------------------

const enc = encodeURIComponent;
export const pendingDeletes = new Map(); // project id -> {timer, done}

/** Load the list into state.projects. Keeps what it had when the PC can't be reached. */
export async function loadProjects() {
  if (!projectsSupported()) return;
  try {
    let list = await api.get('/api/projects');
    if (!Array.isArray(list)) list = [];
    if (pendingDeletes.size) list = list.filter((p) => !pendingDeletes.has(p.id));
    const changed = !state.projectsLoaded || JSON.stringify(list) !== JSON.stringify(state.projects);
    set({ projectsError: '' });
    if (changed) set({ projects: list, projectsLoaded: true });
  } catch (err) {
    set({ projectsError: err.message || NETWORK_ERROR, projectsLoaded: true });
  }
}

/** One project (Project), or throws ApiError (404: gone). */
export function getProject(id) {
  return api.get(`/api/projects/${enc(id)}`);
}

export async function createProject({ name, description = '', instructions = '' }) {
  const p = await api.post('/api/projects', { name, description, ...(instructions ? { instructions } : {}) });
  await loadProjects();
  return p;
}

/** PATCH a project and bring the list and the open page up to date. Returns the Project. */
export async function patchProject(id, patch) {
  const p = await api.patch(`/api/projects/${enc(id)}`, patch);
  if (state.project && state.project.id === id) set({ project: p });
  const s = state.projects.find((x) => x.id === id);
  if (s) {
    Object.assign(s, { name: p.name, description: p.description, starred: p.starred, updatedAt: p.updatedAt });
    notify('projects');
  }
  loadProjects();
  return p;
}

export function removeFile(projectId, fileId) {
  return api.del(`/api/projects/${enc(projectId)}/files/${enc(fileId)}`);
}

export function fileText(projectId, fileId, offset = 0, limit = 200000) {
  return api.get(`/api/projects/${enc(projectId)}/files/${enc(fileId)}/text?offset=${offset}&limit=${limit}`);
}

export function downloadUrl(projectId, fileId) {
  return `/api/projects/${enc(projectId)}/files/${enc(fileId)}/download`;
}

/** Move a chat into a project ('' takes it out). */
export async function moveChat(chatId, projectId) {
  const chat = await api.patch(`/api/chats/${enc(chatId)}`, { projectId: projectId || '' });
  const summary = state.chats.find((c) => c.id === chatId);
  for (const target of [summary, state.chat && state.chat.id === chatId ? state.chat : null]) {
    if (!target) continue;
    if (projectId) target.projectId = projectId;
    else delete target.projectId;
  }
  notify('chats', 'chat');
  loadProjects();
  return chat;
}

// ---- the upload queue -------------------------------------------------------------------------
//
// One file at a time for the whole page (the PC takes one at a time). Each entry is a row on its
// project's Files card from the moment it is chosen until the PC has it (then the file's own row
// takes over). Entries: {id, projectId, file, name, size, state: waiting | uploading | refused |
// interrupted, progress, error, xhr}.

export const uploads = [];
let uploadSeq = 0;
let running = null;
let onUploaded = () => {};

/** Who is told when a file reached the PC (the project page reloads the project). */
export function setUploadListener(fn) {
  onUploaded = typeof fn === 'function' ? fn : () => {};
}

export function uploadsOf(projectId) {
  return uploads.filter((u) => u.projectId === projectId);
}

/** Queue files for a project. Files that can't be sent are rows with their sentence at once. */
export function queueUploads(projectId, files) {
  for (const file of files) {
    const refusal = precheck(file);
    uploads.push({ id: `up${++uploadSeq}`, projectId, file, name: str(file.name) || 'file', size: num(file.size),
      state: refusal ? 'refused' : 'waiting', progress: 0, error: refusal, xhr: null, tries: 0 });
  }
  notify('uploads');
  pump();
}

/** Cancel x (a waiting or running upload) and Dismiss (a refused row): the row goes. */
export function dropUpload(id) {
  const i = uploads.findIndex((u) => u.id === id);
  if (i < 0) return;
  const [u] = uploads.splice(i, 1);
  if (u.xhr) {
    u.cancelled = true;
    u.xhr.abort();
  }
  notify('uploads');
  pump();
}

export function retryUpload(id) {
  const u = uploads.find((x) => x.id === id);
  if (!u || u.state !== 'interrupted') return;
  Object.assign(u, { state: 'waiting', progress: 0, error: '' });
  notify('uploads');
  pump();
}

/** A project is gone (deleted here or elsewhere): its queued files go too. */
export function dropUploadsOf(projectId) {
  for (const u of uploadsOf(projectId)) dropUpload(u.id);
}

function pump() {
  if (running) return;
  const next = uploads.find((u) => u.state === 'waiting' && !u.holdUntil);
  if (!next) return;
  running = next;
  sendOne(next).finally(() => {
    running = null;
    pump();
  });
}

function readBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const s = String(reader.result || '');
      resolve(s.slice(s.indexOf(',') + 1));
    };
    reader.onerror = () => reject(new Error('unreadable'));
    reader.readAsDataURL(file);
  });
}

/** XMLHttpRequest for this one request: fetch can't report upload progress. */
function post(u, body) {
  return new Promise((resolve) => {
    const xhr = new XMLHttpRequest();
    u.xhr = xhr;
    xhr.open('POST', `/api/projects/${enc(u.projectId)}/files`);
    xhr.withCredentials = true;
    xhr.setRequestHeader('Content-Type', 'application/json');
    xhr.setRequestHeader('Accept', 'application/json');
    xhr.upload.onprogress = (e) => {
      if (!e.lengthComputable) return;
      u.progress = e.loaded / e.total;
      notify('uploads');
    };
    const done = (status) => {
      u.xhr = null;
      let data = null;
      try { data = JSON.parse(xhr.responseText || 'null'); } catch { data = null; }
      resolve({ status, data });
    };
    xhr.onload = () => done(xhr.status);
    xhr.onerror = () => done(0);
    xhr.ontimeout = () => done(0);
    xhr.onabort = () => done(-1);
    xhr.send(body);
  });
}

async function sendOne(u) {
  u.state = 'uploading';
  u.progress = 0;
  notify('uploads');
  let data;
  try {
    data = await readBase64(u.file);
  } catch {
    Object.assign(u, { state: 'refused', error: 'The file couldn’t be read. Try adding it again.' });
    notify('uploads');
    return;
  }
  if (u.cancelled || !uploads.includes(u)) return;
  const res = await post(u, JSON.stringify({ name: u.name, data }));
  if (u.cancelled || res.status === -1) return;
  if (res.status === 201) {
    uploads.splice(uploads.indexOf(u), 1);
    notify('uploads');
    onUploaded(u.projectId, res.data);
    return;
  }
  if (res.status === 401) {
    Object.assign(u, { state: 'interrupted', error: '' });
    notify('uploads');
    api.get('/api/auth').catch(() => {}); // (lets the app notice it needs pairing again)
    return;
  }
  const out = uploadOutcome(res.status, res.data && typeof res.data.error === 'string' ? res.data.error : '');
  if (out.kind === 'retry' && u.tries < 30) {
    u.tries++;
    Object.assign(u, { state: 'waiting', progress: 0, holdUntil: 1 });
    notify('uploads');
    setTimeout(() => { delete u.holdUntil; pump(); }, 1500);
    return;
  }
  Object.assign(u, { state: out.kind === 'refused' ? 'refused' : 'interrupted', error: out.kind === 'refused' ? out.text : '' });
  if (res.status === 404) dropUploadsOfLater(u.projectId);
  notify('uploads');
}

function dropUploadsOfLater(projectId) {
  // The project is gone: what still waits for it can't be sent either.
  for (const x of uploadsOf(projectId)) {
    if (x.state === 'waiting') Object.assign(x, { state: 'refused', error: T.gone });
  }
}

export { ApiError };
