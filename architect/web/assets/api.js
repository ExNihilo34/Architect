// HTTP + Server-Sent-Events helpers for the Architect API (docs/API.md).
// Every request goes through fetch with same-origin credentials, so the pairing cookie works the
// same for JSON calls and for streams. Errors become ApiError with a plain-English message.

export const NETWORK_ERROR = "Can't reach Architect on your PC. Check that Architect is running and that this device is online.";

export class ApiError extends Error {
  constructor(message, status = 0, data = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.data = data;
  }
}

const unauthorizedHandlers = new Set();
/** Called whenever the server says this device needs pairing (401). */
export function onUnauthorized(fn) {
  unauthorizedHandlers.add(fn);
  return () => unauthorizedHandlers.delete(fn);
}
function fireUnauthorized() {
  for (const fn of unauthorizedHandlers) fn();
}

function friendlyStatus(status) {
  if (status === 401) return 'This device needs to be connected to your PC again.';
  if (status === 404) return "That couldn't be found. It may have been deleted.";
  if (status === 409) return 'Architect is busy with that right now. Try again in a moment.';
  if (status === 413) return 'That is too large to send.';
  if (status === 429) return 'Too many tries. Wait a few minutes, then try again.';
  if (status === 503) return 'Architect is starting up. Try again in a moment.';
  if (status >= 500) return 'Something went wrong inside Architect. Details are in Settings → Logs.';
  return 'Something went wrong. Please try again.';
}

async function request(method, path, body, { signal, binary = false } = {}) {
  const accept = binary ? 'audio/wav, application/json' : 'application/json';
  const opts = { method, credentials: 'same-origin', cache: 'no-store', headers: { Accept: accept }, signal };
  if (method !== 'GET') {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body ?? {});
  }
  let res;
  try {
    res = await fetch(path, opts);
  } catch (err) {
    if (err && err.name === 'AbortError') throw err;
    throw new ApiError(NETWORK_ERROR, 0);
  }
  const type = res.headers.get('Content-Type') || '';
  if (binary && res.ok) {
    try {
      return await res.arrayBuffer();
    } catch (err) {
      if (err && err.name === 'AbortError') throw err;
      throw new ApiError(NETWORK_ERROR, 0);
    }
  }
  let data = null;
  try {
    data = type.includes('application/json') ? await res.json() : await res.text();
  } catch {
    data = null;
  }
  if (!res.ok) {
    if (res.status === 401 && path !== '/api/pair') fireUnauthorized();
    const serverMsg = data && typeof data === 'object' && typeof data.error === 'string' ? data.error : '';
    const msg = serverMsg && serverMsg !== 'pairing required' ? serverMsg : friendlyStatus(res.status);
    throw new ApiError(msg, res.status, data);
  }
  return data;
}

export const api = {
  get: (path, opts) => request('GET', path, undefined, opts),
  post: (path, body, opts) => request('POST', path, body, opts),
  put: (path, body, opts) => request('PUT', path, body, opts),
  patch: (path, body, opts) => request('PATCH', path, body, opts),
  del: (path, opts) => request('DELETE', path, undefined, opts),
  /** POST JSON and get the answer's bytes (an ArrayBuffer), e.g. Architect's voice from /api/speech. */
  audio: (path, body, opts) => request('POST', path, body, { ...opts, binary: true }),
};

/**
 * Read a Server-Sent-Events stream with fetch (cookies and auth work like any request).
 * Resolves when the server ends the stream; rejects on network errors (not on abort).
 * onEvent(eventName, parsedData) is called for each complete event; onActivity() for every
 * chunk (including ": ping" comments) so callers can run a watchdog.
 */
export async function readSSE(path, { signal, onEvent, onOpen, onActivity } = {}) {
  let res;
  try {
    res = await fetch(path, { credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'text/event-stream' }, signal });
  } catch (err) {
    if (err && err.name === 'AbortError') return;
    throw new ApiError(NETWORK_ERROR, 0);
  }
  if (!res.ok) {
    if (res.status === 401) fireUnauthorized();
    let msg = friendlyStatus(res.status);
    try {
      const data = await res.json();
      if (data && typeof data.error === 'string' && data.error !== 'pairing required') msg = data.error;
    } catch { /* not JSON */ }
    throw new ApiError(msg, res.status);
  }
  onOpen?.();
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  let eventName = 'message';
  let dataLines = [];
  const dispatch = () => {
    if (!dataLines.length) return;
    const raw = dataLines.join('\n');
    dataLines = [];
    const name = eventName;
    eventName = 'message';
    let data;
    try {
      data = JSON.parse(raw);
    } catch {
      return;
    }
    onEvent?.(name, data);
  };
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      onActivity?.();
      buf += decoder.decode(value, { stream: true });
      let nl;
      while ((nl = buf.indexOf('\n')) >= 0) {
        let line = buf.slice(0, nl);
        buf = buf.slice(nl + 1);
        if (line.endsWith('\r')) line = line.slice(0, -1);
        if (line === '') { dispatch(); continue; }
        if (line[0] === ':') continue;
        const idx = line.indexOf(':');
        const field = idx < 0 ? line : line.slice(0, idx);
        let val = idx < 0 ? '' : line.slice(idx + 1);
        if (val[0] === ' ') val = val.slice(1);
        if (field === 'event') eventName = val;
        else if (field === 'data') dataLines.push(val);
      }
    }
    dispatch();
  } catch (err) {
    if (err && err.name === 'AbortError') return;
    if (signal && signal.aborted) return;
    throw new ApiError(NETWORK_ERROR, 0);
  } finally {
    try { reader.releaseLock(); } catch { /* already released */ }
  }
}

/**
 * Keep GET /api/events open: calls onStatus(status) for each status event and
 * onConnection('ok' | 'reconnecting' | 'offline') when the connection changes. Reconnects with
 * backoff; a watchdog restarts the stream when nothing (not even a ping) arrived for 50 s.
 */
export function connectEvents({ onStatus, onConnection }) {
  let stopped = false;
  let ctrl = null;
  let timer = null;
  let watchdog = null;
  let attempt = 0;
  let running = false;

  const kick = () => {
    clearTimeout(watchdog);
    watchdog = setTimeout(() => ctrl?.abort(), 50000);
  };

  async function run() {
    if (stopped || running) return;
    running = true;
    clearTimeout(timer);
    ctrl = new AbortController();
    let opened = false;
    try {
      await readSSE('/api/events', {
        signal: ctrl.signal,
        onOpen: () => { opened = true; attempt = 0; kick(); onConnection('ok'); },
        onActivity: kick,
        onEvent: (name, data) => { if (name === 'status') onStatus(data); },
      });
    } catch (err) {
      if (err && err.status === 401) { running = false; return; }
    } finally {
      clearTimeout(watchdog);
      running = false;
    }
    if (stopped) return;
    if (!opened) attempt++;
    else attempt = 1;
    onConnection(attempt > 3 ? 'offline' : 'reconnecting');
    const base = Math.min(15000, 1000 * 2 ** Math.min(attempt - 1, 4));
    timer = setTimeout(run, base * (0.8 + Math.random() * 0.4));
  }

  run();
  return {
    stop() { stopped = true; clearTimeout(timer); clearTimeout(watchdog); ctrl?.abort(); },
    /** Reconnect at once (e.g. when the app returns to the foreground). */
    retryNow() { if (!running && !stopped) { clearTimeout(timer); run(); } },
    get connected() { return running && attempt === 0; },
  };
}
