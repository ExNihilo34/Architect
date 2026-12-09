// Architect's own updates: what Settings → About and the one-time notices say (ui/updates.js).
// Run with: node --test tests/web/

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { UPDATE_MODES, updateLine, updateNotice, updateKey, pageOutdated } from '../../architect/web/assets/ui/updates.js';

const NOW = Date.parse('2026-12-09T12:00:00Z');

test('the three ways Architect can update itself match the setting', () => {
  assert.deepEqual(UPDATE_MODES.map((m) => m.value), ['auto', 'ask', 'off']);
  assert.ok(UPDATE_MODES.every((m) => m.label && m.desc));
});

test('the line under the version says what is going on', () => {
  assert.equal(updateLine({ state: 'current', checkedAt: '2026-12-09T11:55:00Z' }, NOW).text,
    'You have the newest version. Last checked 5 min ago.');
  assert.equal(updateLine({ state: 'checking' }, NOW).text, 'Looking for a new version…');
  assert.equal(updateLine({ state: 'downloading', latest: '2.2.0' }, NOW).text, 'Downloading Architect 2.2.0…');
  assert.match(updateLine({ state: 'installing', latest: '2.2.0' }, NOW).text, /opens again by itself/);
  assert.match(updateLine({ state: 'ready', latest: '2.2.0', mode: 'auto', canInstall: true }, NOW).text,
    /installs itself the next time Architect isn’t busy/);
  assert.equal(updateLine({ state: 'ready', latest: '2.2.0', mode: 'ask', canInstall: true }, NOW).text,
    'Architect 2.2.0 is downloaded, checked and ready to install.');
  assert.match(updateLine({ state: 'available', latest: '2.2.0', skipped: true }, NOW).text, /went back from 2.2.0/);
  const err = updateLine({ state: 'current', message: 'Architect couldn’t reach GitHub.' }, NOW);
  assert.deepEqual(err, { text: 'Architect couldn’t reach GitHub.', kind: 'err' });
  assert.match(updateLine({ state: 'current', updatedFrom: '2.2.0', updateKind: 'rollback' }, NOW).text, /^Went back from 2.2.0/);
});

test('notices: once after an update, and for a version waiting for the owner', () => {
  const seen = new Set();
  const was = (k) => seen.has(k);
  const updated = { state: 'current', current: '2.2.0', updatedFrom: '2.1.1', updatedAt: '2026-12-09T03:00:00Z', updateKind: 'update' };
  const n = updateNotice(updated, was, NOW);
  assert.equal(n.text, 'Architect was updated to 2.2.0.');
  seen.add(n.key);
  assert.equal(updateNotice(updated, was, NOW), null);
  assert.equal(updateNotice({ ...updated, current: '2.3.0' }, was, Date.parse('2026-12-20T00:00:00Z')), null); // long ago
  assert.equal(updateNotice({ ...updated, updateKind: 'rollback' }, () => false, NOW), null);
  // Automatic mode installs by itself: nothing to say. Asking mode: say it once.
  const auto = { state: 'ready', latest: '2.3.0', mode: 'auto', canInstall: true };
  assert.equal(updateNotice(auto, () => false, NOW), null);
  const ask = updateNotice({ ...auto, mode: 'ask' }, () => false, NOW);
  assert.equal(ask.text, 'Architect 2.3.0 is available.');
  assert.equal(updateNotice({ ...auto, mode: 'ask', skipped: true }, () => false, NOW), null);
  assert.equal(updateNotice({ ...auto, canInstall: false }, () => false, NOW).key, 'available:2.3.0');
});

test('progress alone does not redraw the section', () => {
  assert.equal(updateKey({ state: 'downloading', progress: 0.1 }), updateKey({ state: 'downloading', progress: 0.9 }));
  assert.notEqual(updateKey({ state: 'downloading' }), updateKey({ state: 'ready' }));
});

test('a page that runs older code than the PC loads again', () => {
  assert.equal(pageOutdated('2.1.1', { app: { version: '2.1.1' } }), false);
  assert.equal(pageOutdated('2.1.1', { app: { version: '2.2.0' } }), true);
  assert.equal(pageOutdated('', { app: { version: '2.2.0' } }), false);
  assert.equal(pageOutdated('2.1.1', null), false);
});
