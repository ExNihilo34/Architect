// Architect service worker: keeps a copy of the app shell so the app opens instantly and still shows
// its "Reconnecting…" state when the PC can't be reached. Never caches /api or /v1.
//
// One version at a time: the file names carry no version, and a page that mixed files of two
// versions (a new app.js with an old module) would never start. So
//  * a new version is copied whole, straight from the PC, before it takes over (install); if a
//    file can't be fetched the install fails and the version before stays, with its whole copy;
//  * the copy is only ever written there, never file by file while pages load;
//  * each page takes all its files from one place: the page that opened from the PC gets every
//    file from the PC (waiting for a slow one rather than mixing in the older copy), the page
//    that opened from the copy (the PC was away or slow) gets every file from the copy.
const CACHE = 'architect-shell-v22';
// Every file under /assets must be listed (tests/web/sw.test.mjs checks): a module missing here
// isn't there offline, and then the app can't start at all.
const SHELL = [
  '/',
  '/assets/app.css',
  '/assets/app.js',
  '/assets/api.js',
  '/assets/markdown.js',
  '/assets/rain.js',
  '/assets/icons.js',
  '/assets/ui/dom.js',
  '/assets/ui/store.js',
  '/assets/ui/overlay.js',
  '/assets/ui/toasts.js',
  '/assets/ui/updates.js',
  '/assets/ui/sidebar.js',
  '/assets/ui/chat.js',
  '/assets/ui/typewriter.js',
  '/assets/ui/steps.js',
  '/assets/ui/toolsmenu.js',
  '/assets/ui/screenstate.js',
  '/assets/ui/screenbar.js',
  '/assets/ui/effort.js',
  '/assets/ui/artifactparse.js',
  '/assets/ui/artifacts.js',
  '/assets/ui/threadstate.js',
  '/assets/ui/threads.js',
  '/assets/ui/machinestate.js',
  '/assets/ui/council.js',
  '/assets/ui/councilstate.js',
  '/assets/ui/memorystate.js',
  '/assets/ui/memory.js',
  '/assets/ui/queue.js',
  '/assets/ui/queuestate.js',
  '/assets/ui/effortpicker.js',
  '/assets/ui/chatops.js',
  '/assets/ui/composer.js',
  '/assets/ui/voicestate.js',
  '/assets/ui/dictation.js',
  '/assets/ui/micworklet.js',
  '/assets/ui/talkstate.js',
  '/assets/ui/speaker.js',
  '/assets/ui/talk.js',
  '/assets/ui/msgstate.js',
  '/assets/ui/modelpicker.js',
  '/assets/ui/settings.js',
  '/assets/ui/pairing.js',
  '/assets/ui/paircode.js',
  '/assets/ui/onboarding.js',
  '/assets/ui/access.js',
  '/assets/ui/apikey.js',
  '/assets/ui/downloads.js',
  '/assets/ui/folderpicker.js',
  '/assets/ui/projectops.js',
  '/assets/ui/projects.js',
  '/manifest.webmanifest',
  '/icons/favicon.svg',
  '/icons/icon-192.png',
  '/icons/apple-touch-icon.png',
];
const NETWORK_TIMEOUT_MS = 3000;

self.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE);
    try {
      // ('reload': from the PC itself, not from the browser's HTTP cache, which may still hold
      // files of the version before for an hour.)
      await cache.addAll(SHELL.map((path) => new Request(path, { cache: 'reload' })));
    } catch (err) {
      await caches.delete(CACHE);
      throw err; // the version before stays; the browser tries again on a later start
    }
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

function isShellRequest(url, request) {
  if (url.origin !== self.location.origin) return false;
  if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/v1/')) return false;
  return request.mode === 'navigate' || url.pathname.startsWith('/assets/') ||
    url.pathname.startsWith('/icons/') || url.pathname === '/manifest.webmanifest';
}

// Where each open page came from: client id -> 'network' or 'cache' (the last few pages).
const opened = new Map();
function remember(clientId, from) {
  if (!clientId) return;
  opened.set(clientId, from);
  while (opened.size > 32) opened.delete(opened.keys().next().value);
}

const fromCopy = (key) => caches.match(key, { cacheName: CACHE });

function withTimeout(promise, ms) {
  let timer;
  return Promise.race([
    promise,
    new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('timeout')), ms); }),
  ]).finally(() => clearTimeout(timer));
}

// Opening the app: from the PC (so an update arrives at once), or from the copy when the PC
// doesn't answer within 3 s. The page's files then come from the same place.
async function openPage(event) {
  try {
    const response = await withTimeout(fetch(event.request), NETWORK_TIMEOUT_MS);
    remember(event.resultingClientId, 'network');
    return response;
  } catch (err) {
    const cached = await fromCopy('/');
    if (!cached) throw err;
    remember(event.resultingClientId, 'cache');
    return cached;
  }
}

// A file of a page. From the copy for a page that opened from the copy (the PC only for a file
// the copy lacks). Otherwise from the PC ('no-cache': the browser checks with the PC instead of
// using an old file it kept), and the copy only when the PC can't be reached at all.
async function pageFile(request, key, from) {
  if (from === 'cache') {
    const cached = await fromCopy(key);
    if (cached) return cached;
    return fetch(request);
  }
  try {
    return await fetch(request, { cache: 'no-cache' });
  } catch (err) {
    const cached = await fromCopy(key);
    if (cached) return cached;
    throw err;
  }
}

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (!isShellRequest(url, request)) return;
  if (request.mode === 'navigate') event.respondWith(openPage(event));
  else event.respondWith(pageFile(request, url.pathname, opened.get(event.clientId)));
});
