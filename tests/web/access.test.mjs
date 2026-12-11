// Unit tests for architect/web/assets/ui/access.js (what the PC and paired devices may do).
//   node --test tests/web/
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  PC_ONLY_SETTINGS, PC_ONLY_NOTE, onPC, canManageDevice, reachableFromOtherDevices, apiBaseUrls, setupDoneElsewhere,
  remoteConflictView, REMOTE_CONFLICT_TITLE, REMOTE_CONFLICT_PC_NOTE,
} from '../../architect/web/assets/ui/access.js';

test('onPC: only an answer that says local is the PC', () => {
  assert.equal(onPC({ authenticated: true, local: true }), true);
  assert.equal(onPC({ authenticated: true, local: false, device: { id: 'a' } }), false);
  // Unknown counts as another device, so PC-only controls stay hidden.
  assert.equal(onPC(null), false);
  assert.equal(onPC(undefined), false);
  assert.equal(onPC({ authenticated: true }), false);
  assert.equal(onPC({ local: 'true' }), false);
});

test('canManageDevice: the PC manages every device, a paired device only itself', () => {
  const pc = { authenticated: true, local: true };
  const phone = { authenticated: true, local: false, device: { id: 'me' } };
  const me = { id: 'me', current: true };
  const other = { id: 'other', current: false };
  assert.equal(canManageDevice(pc, me), true);
  assert.equal(canManageDevice(pc, other), true);
  assert.equal(canManageDevice(pc, { id: 'key', kind: 'api' }), true);
  assert.equal(canManageDevice(phone, me), true);
  assert.equal(canManageDevice(phone, other), false);
  assert.equal(canManageDevice(phone, { id: 'x' }), false);
  assert.equal(canManageDevice(phone, null), false);
});

test('PC-only settings match the gateway', () => {
  assert.deepEqual([...PC_ONLY_SETTINGS].sort(), [
    'appUpdates', 'engineAutoUpdate', 'engineBackend', 'enginePath', 'lendMachine', 'lendMemory', 'machineName', 'remoteMode', 'requireLoginOnPC', 'screenConfirm', 'screenControl', 'screenKeepDays',
    'screenMaxActions', 'screenMaxMinutes', 'searxngUrl', 'startAtLogin', 'voiceDevice', 'webSearch', 'webSearchDefault',
  ]);
  assert.ok(Object.isFrozen(PC_ONLY_SETTINGS));
  assert.equal(PC_ONLY_NOTE, 'You can change this on the PC running Architect.');
});

test('reachableFromOtherDevices: loopback and non-http addresses are PC-only', () => {
  assert.equal(reachableFromOtherDevices('https://my-pc.tail1234.ts.net'), true);
  assert.equal(reachableFromOtherDevices('http://192.168.1.20:8686'), true);
  assert.equal(reachableFromOtherDevices('http://127.0.0.1:8686'), false);
  assert.equal(reachableFromOtherDevices('http://localhost:8686/'), false);
  assert.equal(reachableFromOtherDevices('http://[::1]:8686/'), false);
  assert.equal(reachableFromOtherDevices('ftp://my-pc'), false);
  assert.equal(reachableFromOtherDevices('not a url'), false);
  assert.equal(reachableFromOtherDevices(''), false);
});

test('apiBaseUrls: this PC, plus the remote address only while remote access is on', () => {
  const origin = 'http://127.0.0.1:8686';
  assert.deepEqual(apiBaseUrls(origin, { mode: 'off', state: 'off' }), [
    { id: 'pc', label: 'On this PC', url: 'http://127.0.0.1:8686/v1' },
  ]);
  assert.deepEqual(apiBaseUrls(origin, { mode: 'tailscale', state: 'on', url: 'https://my-pc.tail1234.ts.net' }), [
    { id: 'pc', label: 'On this PC', url: 'http://127.0.0.1:8686/v1' },
    { id: 'remote', label: 'From your other devices', url: 'https://my-pc.tail1234.ts.net/v1' },
  ]);
  assert.deepEqual(apiBaseUrls(origin, { mode: 'lan', state: 'on', url: 'http://192.168.1.20:8686/' }).map((u) => [u.label, u.url]), [
    ['On this PC', 'http://127.0.0.1:8686/v1'],
    ['From your home network', 'http://192.168.1.20:8686/v1'],
  ]);
  // Not yet working, or an address only the PC can open: no second line.
  assert.equal(apiBaseUrls(origin, { mode: 'tailscale', state: 'needs-login', url: 'https://my-pc.tail1234.ts.net' }).length, 1);
  assert.equal(apiBaseUrls(origin, { mode: 'lan', state: 'on', url: 'http://localhost:8686' }).length, 1);
  assert.equal(apiBaseUrls(origin, { mode: 'lan', state: 'on', url: 'javascript:alert(1)' }).length, 1);
  assert.equal(apiBaseUrls(origin, null).length, 1);
  assert.equal(apiBaseUrls(origin, undefined).length, 1);
  // A trailing slash or path is kept tidy.
  assert.equal(apiBaseUrls('http://localhost:8686/', null)[0].url, 'http://localhost:8686/v1');
  assert.equal(apiBaseUrls('null', null).length, 0);
});

test('setupDoneElsewhere: close setup only when the server says it is done and this page did not do it', () => {
  assert.equal(setupDoneElsewhere({ firstRun: false }), true);
  assert.equal(setupDoneElsewhere({ firstRun: false }, { ownAction: false }), true);
  assert.equal(setupDoneElsewhere({ firstRun: false }, { ownAction: true }), false);
  assert.equal(setupDoneElsewhere({ firstRun: true }), false);
  assert.equal(setupDoneElsewhere({}), false); // no answer yet is not "done"
  assert.equal(setupDoneElsewhere(null), false);
});

// What the gateway says when something else is shared on the PC's Tailscale address (docs/API.md).
const conflictStatus = (conflict = {}) => ({
  mode: 'tailscale', state: 'error', url: '',
  message: 'Another program on this PC (example-notes.exe) is using this PC\'s Tailscale address. It is running right now at http://127.0.0.1:8765. Architect won\'t replace it without asking.',
  conflict: {
    target: 'http://127.0.0.1:8765', listening: true, program: 'example-notes.exe',
    summary: 'Another program on this PC (example-notes.exe) is using this PC\'s Tailscale address. It is running right now at http://127.0.0.1:8765.',
    address: 'https://pc.tail1234.ts.net', canReplace: true, keepBothUrl: 'https://pc.tail1234.ts.net:8443',
    command: 'tailscale serve --https=443 --set-path=/ off', ...conflict,
  },
});
const thePC = { authenticated: true, local: true };
const aPhone = { authenticated: true, local: false, device: { id: 'a' } };

test('remoteConflictView: on the PC, two choices that say what they do and what to send', () => {
  const view = remoteConflictView(conflictStatus(), thePC);
  assert.equal(view.title, REMOTE_CONFLICT_TITLE);
  assert.match(view.summary, /example-notes\.exe/);
  assert.doesNotMatch(view.summary, /without asking/); // the card's own buttons say the rest
  assert.equal(view.pcNote, '');
  assert.deepEqual(view.choices.map((c) => [c.id, c.button, c.primary]), [['replace', 'Replace', false], ['keep-both', 'Keep both', true]]);
  const [replace, keep] = view.choices;
  assert.deepEqual(replace.body, { mode: 'tailscale', resolve: 'replace', target: 'http://127.0.0.1:8765' });
  assert.deepEqual(keep.body, { mode: 'tailscale', resolve: 'keep-both' });
  assert.match(replace.desc, /Architect will be at https:\/\/pc\.tail1234\.ts\.net\.$/);
  assert.match(keep.desc, /Architect will be at https:\/\/pc\.tail1234\.ts\.net:8443\.$/);
  // The terminal command is small print, and it is the one the PC gave.
  assert.deepEqual(view.notes, [{ text: 'Or remove it yourself: in a terminal, run', command: 'tailscale serve --https=443 --set-path=/ off', after: 'then choose Tailscale again.' }]);
});

test('remoteConflictView: replacing is the main choice unless the other program is running', () => {
  const primary = (conflict) => remoteConflictView(conflictStatus(conflict), thePC).choices.find((c) => c.primary).id;
  assert.equal(primary({ listening: true }), 'keep-both');
  assert.equal(primary({ listening: false }), 'replace');
  assert.equal(primary({ listening: null }), 'replace');
  assert.equal(primary({ listening: true, keepBothUrl: '' }), 'replace'); // the only choice left
  assert.equal(primary({ listening: false, canReplace: false }), 'keep-both');
  assert.match(remoteConflictView(conflictStatus({ listening: false }), thePC).choices[0].desc, /^Removes the leftover\./);
  for (const conflict of [{}, { listening: false }, { canReplace: false }, { keepBothUrl: '' }]) {
    const { choices } = remoteConflictView(conflictStatus(conflict), thePC);
    assert.equal(choices.filter((c) => c.primary).length, 1);
  }
});

test('remoteConflictView: a choice the PC does not offer has no button', () => {
  // No other address is free: say so instead of a button.
  let view = remoteConflictView(conflictStatus({ keepBothUrl: '' }), thePC);
  assert.deepEqual(view.choices.map((c) => c.id), ['replace']);
  assert.match(view.notes[0].text, /^Keeping both isn’t possible/);
  // A program that holds the address in its own window can't be replaced from here.
  view = remoteConflictView(conflictStatus({ canReplace: false, command: '' }), thePC);
  assert.deepEqual(view.choices.map((c) => c.id), ['keep-both']);
  assert.deepEqual(view.notes, []);
  // Replacing needs the target the request names.
  view = remoteConflictView(conflictStatus({ target: '' }), thePC);
  assert.deepEqual(view.choices.map((c) => c.id), ['keep-both']);
  view = remoteConflictView(conflictStatus({ canReplace: 'yes', keepBothUrl: 8443 }), thePC);
  assert.deepEqual(view.choices, []);
});

test('remoteConflictView: a paired device gets the explanation and where to settle it, no buttons', () => {
  for (const auth of [aPhone, null, undefined, {}]) {
    const view = remoteConflictView(conflictStatus(), auth);
    assert.match(view.summary, /example-notes\.exe/);
    assert.deepEqual(view.choices, []);
    assert.deepEqual(view.notes, []); // no terminal command for a phone
    assert.equal(view.pcNote, REMOTE_CONFLICT_PC_NOTE);
  }
});

test('remoteConflictView: nothing without a conflict, and an older PC\'s words still show', () => {
  assert.equal(remoteConflictView({ mode: 'tailscale', state: 'on', url: 'https://pc.tail1234.ts.net' }, thePC), null);
  assert.equal(remoteConflictView({ mode: 'tailscale', state: 'error', message: 'Tailscale is not answering.' }, thePC), null);
  assert.equal(remoteConflictView({ mode: 'tailscale', state: 'error', conflict: 'yes' }, thePC), null);
  // A conflict left in a status that is on again, or in another mode, is not shown.
  assert.equal(remoteConflictView({ ...conflictStatus(), state: 'on' }, thePC), null);
  assert.equal(remoteConflictView({ ...conflictStatus(), mode: 'lan' }, thePC), null);
  assert.equal(remoteConflictView(null, thePC), null);
  assert.equal(remoteConflictView(undefined, thePC), null);
  // Without a summary the message is the explanation.
  assert.match(remoteConflictView(conflictStatus({ summary: '' }), thePC).summary, /without asking\.$/);
});
