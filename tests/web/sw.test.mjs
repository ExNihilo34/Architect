// Tests for architect/web/sw.js: the app shell it keeps for offline starts.
//   node --test tests/web/*.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { dirname, join, relative, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const WEB = join(dirname(fileURLToPath(import.meta.url)), '..', '..', 'architect', 'web');
const SW = readFileSync(join(WEB, 'sw.js'), 'utf8');

function shellList() {
  const m = SW.match(/const SHELL = \[([\s\S]*?)\];/);
  assert.ok(m, 'sw.js has no SHELL list');
  return [...m[1].matchAll(/'([^']+)'/g)].map((x) => x[1]);
}

function filesUnder(dir) {
  return readdirSync(dir).flatMap((name) => {
    const p = join(dir, name);
    return statSync(p).isDirectory() ? filesUnder(p) : [p];
  });
}

test('every script and style sheet of the app is kept for offline starts', () => {
  // A module left out isn't there offline, so the import fails and the app never starts: the
  // page stays on its loading skeleton with no message.
  const shell = new Set(shellList());
  const assets = filesUnder(join(WEB, 'assets'))
    .filter((p) => /\.(js|css)$/.test(p))
    .map((p) => `/${relative(WEB, p).split(sep).join('/')}`);
  assert.ok(assets.includes('/assets/ui/access.js') && assets.includes('/assets/app.js'));
  const missing = assets.filter((a) => !shell.has(a));
  assert.deepEqual(missing, [], `add these to SHELL in architect/web/sw.js (and bump CACHE): ${missing.join(', ')}`);
});

test('every file in the shell exists, so installing the cache never fails', () => {
  // cache.addAll() is all or nothing: one missing file and nothing is kept at all.
  const shell = shellList();
  assert.equal(new Set(shell).size, shell.length, 'a file is listed twice');
  for (const path of shell) {
    const file = path === '/' ? 'index.html' : path.slice(1);
    assert.ok(statSync(join(WEB, ...file.split('/')), { throwIfNoEntry: false })?.isFile(), `${path} doesn't exist`);
  }
});

// ---- What the service worker does: one version at a time -----------------------------------
// sw.js runs here in a small stand-in for a service worker's world: caches, fetch and the events.
// "The PC" answers every file with the version it has now; the copy in the cache can be older.


const ORIGIN = 'https://pc.example';

class FakeRequest {
  constructor(input, init = {}) {
    this.url = typeof input === 'string' ? new URL(input, ORIGIN).href : input.url;
    this.mode = init.mode || (typeof input === 'string' ? 'cors' : input.mode);
    this.cache = init.cache || (typeof input === 'string' ? 'default' : input.cache);
    this.method = 'GET';
  }
}

const pathOf = (r) => new URL(typeof r === 'string' ? r : r.url, ORIGIN).pathname;
const file = (version, path) => ({ ok: true, status: 200, type: 'basic', body: `${version} ${path}`, clone() { return this; } });

/**
 * Load sw.js. pc(path, request) answers a request to the PC: a response, a promise of one, or a
 * thrown error (the PC can't be reached). Timers fire at once: "slow" means slower than any
 * timeout sw.js could set.
 */
function serviceWorker(pc) {
  const listeners = {};
  const stores = new Map();
  const seen = [];
  let skipped = false;
  const store = (name) => {
    if (!stores.has(name)) stores.set(name, new Map());
    return stores.get(name);
  };
  const network = async (request, init = {}) => {
    const req = new FakeRequest(request, init);
    seen.push({ path: pathOf(req), cache: req.cache });
    return pc(pathOf(req), req);
  };
  const caches = {
    async open(name) {
      const m = store(name);
      return {
        async addAll(requests) {
          const got = [];
          for (const r of requests) {
            const res = await network(r);
            if (!res.ok) throw new TypeError(`${pathOf(r)}: ${res.status}`);
            got.push([pathOf(r), res]);
          }
          for (const [k, v] of got) m.set(k, v);
        },
        async put(key, res) { m.set(pathOf(key), res); },
        async match(key) { return m.get(pathOf(key)); },
      };
    },
    async match(key, { cacheName } = {}) {
      const names = cacheName ? [cacheName] : [...stores.keys()];
      for (const n of names) { const hit = stores.get(n)?.get(pathOf(key)); if (hit) return hit; }
      return undefined;
    },
    async keys() { return [...stores.keys()]; },
    async delete(name) { return stores.delete(name); },
  };
  const self = {
    location: { origin: ORIGIN },
    addEventListener: (type, fn) => { listeners[type] = fn; },
    skipWaiting: async () => { skipped = true; },
    clients: { claim: async () => {} },
  };
  vm.runInNewContext(SW, {
    self, caches, fetch: network, Request: FakeRequest, URL,
    setTimeout: (fn) => setTimeout(fn, 0), clearTimeout,
  });
  const cacheName = SW.match(/const CACHE = '([^']+)'/)[1];
  return {
    cacheName, stores, seen, store,
    get skipped() { return skipped; },
    async install() {
      let done;
      listeners.install({ waitUntil: (p) => { done = p; } });
      return done;
    },
    async activate() {
      let done;
      listeners.activate({ waitUntil: (p) => { done = p; } });
      return done;
    },
    /** Open the app (clientId: the page that results) and load the given files into it. */
    async open(clientId, files) {
      let res;
      listeners.fetch({ request: new FakeRequest('/', { mode: 'navigate' }), clientId: '', resultingClientId: clientId, respondWith: (p) => { res = p; } });
      const page = (await res).body;
      const got = [];
      for (const path of files) {
        let r;
        listeners.fetch({ request: new FakeRequest(path, { mode: 'cors' }), clientId, resultingClientId: '', respondWith: (p) => { r = p; } });
        got.push((await r).body);
      }
      return { page, files: got };
    },
  };
}

const slow = (value) => new Promise((resolve) => setTimeout(() => resolve(value), 20));

test('a new version is copied whole from the PC itself before it takes over', async () => {
  const sw = serviceWorker((path) => file('v2', path));
  sw.store('architect-shell-old').set('/assets/app.js', file('v1', '/assets/app.js'));
  await sw.install();
  const copy = sw.stores.get(sw.cacheName);
  assert.deepEqual([...copy.keys()].sort(), [...shellList()].sort());
  assert.ok([...copy.values()].every((r) => r.body.startsWith('v2 ')));
  // Not from the browser's HTTP cache, which can hold the version before for an hour.
  assert.ok(sw.seen.every((r) => r.cache === 'reload'), 'a file of the new copy may come from the HTTP cache');
  assert.ok(sw.skipped);
  await sw.activate();
  assert.deepEqual([...sw.stores.keys()], [sw.cacheName], 'the copy of the version before is still there');
});

test('a new version that cannot be copied whole does not take over', async () => {
  const sw = serviceWorker((path) => {
    if (path === '/assets/ui/queue.js') throw new TypeError('Failed to fetch');
    return file('v2', path);
  });
  sw.store('architect-shell-old').set('/assets/app.js', file('v1', '/assets/app.js'));
  await assert.rejects(sw.install());
  assert.equal(sw.skipped, false, 'it took over without a whole copy');
  assert.deepEqual([...sw.stores.keys()], ['architect-shell-old'], 'half a copy was kept, or the old one was removed');
});

test('a page that opens from the copy takes every file from the copy, even when the PC has a newer version', async () => {
  let version = 'v1';
  let navigationSlow = false;
  const sw = serviceWorker((path) => {
    const res = file(version, path);
    return path === '/' && navigationSlow ? slow(res) : res;
  });
  await sw.install();
  await sw.activate();
  // The PC was updated and is slow to answer this time: the app opens from the copy.
  version = 'v2';
  navigationSlow = true;
  const { page, files } = await sw.open('page-1', ['/assets/app.js', '/assets/ui/chat.js', '/assets/app.css']);
  assert.equal(page, 'v1 /');
  assert.deepEqual(files, ['v1 /assets/app.js', 'v1 /assets/ui/chat.js', 'v1 /assets/app.css']);
});

test('a page that opens from the PC takes every file from the PC, waiting for a slow one', async () => {
  let version = 'v1';
  const sw = serviceWorker((path) => {
    const res = file(version, path);
    return path === '/assets/ui/chat.js' ? slow(res) : res;
  });
  await sw.install();
  await sw.activate();
  version = 'v2';
  sw.seen.length = 0;
  const { page, files } = await sw.open('page-2', ['/assets/app.js', '/assets/ui/chat.js']);
  assert.equal(page, 'v2 /');
  assert.deepEqual(files, ['v2 /assets/app.js', 'v2 /assets/ui/chat.js'], 'an old file was mixed in');
  // The browser asks the PC rather than using a file it kept in its HTTP cache.
  assert.ok(sw.seen.filter((r) => r.path !== '/').every((r) => r.cache === 'no-cache'));
  // And the copy stays as it was installed: it is never written file by file.
  assert.equal(sw.stores.get(sw.cacheName).get('/assets/app.js').body, 'v1 /assets/app.js');
});

test('a page whose PC goes away takes what it can from the copy', async () => {
  let up = true;
  const sw = serviceWorker((path) => {
    if (!up) throw new TypeError('Failed to fetch');
    return file('v1', path);
  });
  await sw.install();
  await sw.activate();
  up = false;
  const { page, files } = await sw.open('page-3', ['/assets/app.js']);
  assert.equal(page, 'v1 /');
  assert.deepEqual(files, ['v1 /assets/app.js']);
});
