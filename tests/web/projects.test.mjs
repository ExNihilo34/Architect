// Unit tests for architect/web/assets/ui/projectops.js (the words and pure helpers of the Projects
// pages and the upload queue's states).   node --test tests/web/
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  T, projectsSupported, projectName, plural, metaLine, filterProjects, fmtSize, kindLabel, estTokens, capacity,
  instructionsWarning, instructionsPreview, fileLine, plainPreview, nameFromFile, isPicture, precheck, uploadOutcome,
  uploadText, stillReading, chatsOf, starredProjects, moveTargets, MAX_FILE_BYTES, UPLOAD_BUSY,
} from '../../architect/web/assets/ui/projectops.js';

const projects = [
  { id: 'a1', name: 'House renovation', description: 'Offers for the new roof', starred: true, files: 3, chats: 2 },
  { id: 'b2', name: 'Tax return 2026', description: 'Receipts and bank statements', starred: false, files: 7, chats: 1 },
  { id: 'c3', name: '  ', description: '', starred: true, files: 0, chats: 0 },
];

test('projects are only offered when the PC lists the feature', () => {
  assert.equal(projectsSupported({ features: ['tools', 'projects'] }), true);
  assert.equal(projectsSupported({ features: ['tools'] }), false); // an Architect without projects
  assert.equal(projectsSupported({}), false);
  assert.equal(projectsSupported(null), false);
  assert.equal(projectsSupported({ features: 'projects' }), false);
});

test('names, counts and the meta line of a card', () => {
  assert.equal(projectName(projects[0]), 'House renovation');
  assert.equal(projectName(projects[2]), 'Project');
  assert.equal(projectName({ name: 42 }), 'Project');
  assert.equal(plural(1, 'file'), '1 file');
  assert.equal(plural(0, 'chat'), '0 chats');
  assert.equal(metaLine(projects[0], '3 days ago'), '3 files · 2 chats · 3 days ago');
  assert.equal(metaLine({ files: [{}, {}], chats: 1 }), '2 files · 1 chat');
  assert.equal(metaLine({ files: 'x', chats: null }, ''), '0 files · 0 chats');
});

test('search finds a project by its name or its description, in any case', () => {
  assert.deepEqual(filterProjects(projects, 'TAX').map((p) => p.id), ['b2']);
  assert.deepEqual(filterProjects(projects, 'roof').map((p) => p.id), ['a1']);
  assert.deepEqual(filterProjects(projects, '  ').map((p) => p.id), ['a1', 'b2', 'c3']);
  assert.deepEqual(filterProjects(projects, 'zebra'), []);
  assert.deepEqual(filterProjects(null, 'x'), []);
  assert.equal(T.noMatch('zebra'), 'No projects match "zebra".');
});

test('sizes and kinds of files', () => {
  assert.equal(fmtSize(384), '384 B');
  assert.equal(fmtSize(482113), '471 KB');
  assert.equal(fmtSize(3912448), '3.7 MB');
  assert.equal(fmtSize(undefined), '0 B');
  assert.equal(kindLabel('pdf'), 'PDF');
  assert.equal(kindLabel('docx'), 'Word');
  assert.equal(kindLabel('text'), 'Text');
  assert.equal(kindLabel('<img>'), 'File');
});

test('estTokens counts like architect.tools.est_tokens', () => {
  assert.equal(estTokens(''), 0);
  assert.equal(estTokens('abc'), 1);
  assert.equal(estTokens('abcd'), 2); // rounded up
  assert.equal(estTokens('äöü'), 2); // 3 / 1.5
  assert.equal(estTokens('x'.repeat(3000)), 1000);
  assert.equal(estTokens(null), 0);
});

test('the capacity line in each of its states', () => {
  const ready = [{ status: 'ready' }];
  assert.equal(capacity({ tokens: 10 }, []), null); // no file the model can read yet
  assert.equal(capacity({ tokens: 10 }, [{ status: 'processing' }]), null);
  const none = capacity({ tokens: 3120, exact: false }, ready);
  assert.equal(none.text, 'Load a model to see how much of this it can read.');
  assert.equal(none.bar, false);
  const full = capacity({ mode: 'full', tokens: 1000, budget: 6553, contextSize: 16384, modelName: 'Gemma 4 12B' }, ready);
  assert.equal(full.text, "Read in full with every message · 6 % of Gemma 4 12B's context size");
  assert.equal(full.warn, false);
  assert.ok(Math.abs(full.fill - 1000 / 6553) < 1e-9);
  const tiny = capacity({ mode: 'full', tokens: 3, budget: 6553, contextSize: 16384, modelName: 'M' }, ready);
  assert.match(tiny.text, /· 1 % of M's/); // never "0 %" while something is read
  const search = capacity({ mode: 'search', tokens: 90000, budget: 6553, contextSize: 16384 }, ready);
  assert.equal(search.text, 'Too much to read at once. Architect picks the best passages for each message, and the model can search the files.');
  assert.equal(search.warn, true);
  assert.equal(search.fill, 1);
  const auto = capacity({ mode: 'auto', tokens: 90000, budget: 6553, contextSize: 16384 }, ready);
  assert.equal(auto.text, "Too much to read at once. Architect picks the best passages for each message. This model can't search the files itself, so answers may miss things.");
  // A model whose context size isn't known (not loaded): the "no model" line, whatever mode says.
  assert.equal(capacity({ mode: 'full', tokens: 10, budget: 100 }, ready).text, T.noModel);
});

test('the instructions warning and preview', () => {
  assert.equal(instructionsWarning('short', 16384), '');
  assert.equal(instructionsWarning('x'.repeat(30000), 0), ''); // no model loaded
  assert.equal(instructionsWarning('x'.repeat(6000), 16384), "These instructions use 2,000 of this model's context size of 16,384 tokens.");
  assert.equal(instructionsPreview('  one\n\n two \nthree\nfour\nfive'), 'one\ntwo\nthree\nfour');
  assert.equal(instructionsPreview(''), '');
  assert.equal(instructionsPreview('y'.repeat(400)).length, 280);
  assert.ok(instructionsPreview('y'.repeat(400)).endsWith('…'));
});

test('a file row says what it is, or why it has no text', () => {
  assert.deepEqual(fileLine({ status: 'ready', kind: 'pdf', sizeBytes: 482113, note: '', addedBy: 'pc' }),
    { text: 'PDF · 471 KB', warn: false, by: '', note: '' });
  assert.equal(fileLine({ status: 'processing' }).text, 'Reading…');
  const scan = fileLine({ status: 'empty', note: "No text found. This PDF is probably a scan, which Architect can't read yet." });
  assert.equal(scan.warn, true);
  assert.match(scan.text, /probably a scan/);
  assert.equal(fileLine({ status: 'failed', note: '' }).text, 'No text found in this file.');
  const devices = new Map([['dev1', "Alex's iPhone"]]);
  assert.equal(fileLine({ status: 'ready', kind: 'text', sizeBytes: 10, addedBy: 'dev1' }, devices).by, "added from Alex's iPhone");
  assert.equal(fileLine({ status: 'ready', kind: 'text', sizeBytes: 10, addedBy: 'dev9' }, devices).by, '');
  assert.equal(fileLine(null).text, '');
});

test('chat previews lose the marks of Markdown and citations', () => {
  assert.equal(plainPreview('The offer comes to **EUR 14,200 plus VAT** [1]. Ask the `roofer` [2].'), 'The offer comes to EUR 14,200 plus VAT. Ask the roofer.');
  assert.equal(plainPreview('# Title\n> quote'), 'Title quote');
  assert.equal(plainPreview(undefined), '');
});

test('a project made from a dropped file is named after it', () => {
  assert.equal(nameFromFile('Offer roof.pdf'), 'Offer roof');
  assert.equal(nameFromFile('C:\\Users\\Alex\\Quarterly_report.final.docx'), 'Quarterly report.final');
  assert.equal(nameFromFile('.pdf'), 'New project');
  assert.equal(nameFromFile('x'.repeat(300)).length, 200);
});

test('pictures go into the message, other files into a project', () => {
  assert.equal(isPicture({ type: 'image/png', name: 'a.png' }), true);
  assert.equal(isPicture({ type: '', name: 'IMG_0001.HEIC' }), true);
  assert.equal(isPicture({ type: 'application/pdf', name: 'a.pdf' }), false);
  assert.equal(isPicture({ type: '', name: 'notes.txt' }), false);
});

test('files that can\'t be sent are refused before they are', () => {
  assert.equal(precheck({ size: 0 }), 'This file is empty.');
  assert.equal(precheck({ size: MAX_FILE_BYTES + 1 }), 'This file is larger than 20 MB.');
  assert.equal(precheck({ size: MAX_FILE_BYTES }), '');
});

test('what a failed upload means', () => {
  assert.deepEqual(uploadOutcome(0, ''), { kind: 'interrupted', text: 'Upload interrupted.' });
  assert.equal(uploadOutcome(409, UPLOAD_BUSY).kind, 'retry'); // another device is uploading
  assert.deepEqual(uploadOutcome(409, 'This file is already in the project.'), { kind: 'refused', text: 'This file is already in the project.' });
  assert.equal(uploadOutcome(400, "Pictures can't be project files yet. You can attach a picture to a message.").kind, 'refused');
  assert.equal(uploadOutcome(408, 'The upload took too long. Try again.').kind, 'interrupted');
  assert.ok(uploadOutcome(500, '').text.length > 0);
});

test('the words of an upload row', () => {
  assert.equal(uploadText({ state: 'waiting' }), 'Waiting…');
  assert.equal(uploadText({ state: 'uploading', progress: 0.404 }), 'Uploading… 40 %');
  assert.equal(uploadText({ state: 'uploading', progress: 7 }), 'Uploading… 100 %');
  assert.equal(uploadText({ state: 'interrupted' }), 'Upload interrupted.');
  assert.equal(uploadText({ state: 'refused', error: 'This file is empty.' }), 'This file is empty.');
  assert.equal(uploadText(null), '');
});

test('lists: files being read, a project\'s chats, starred projects, where a chat can move', () => {
  assert.equal(stillReading({ files: [{ status: 'ready' }, { status: 'processing' }] }), true);
  assert.equal(stillReading({ files: [{ status: 'ready' }] }), false);
  assert.equal(stillReading(null), false);
  const chats = [{ id: 'x', projectId: 'a1' }, { id: 'y' }, { id: 'z', projectId: 'a1' }, null];
  assert.deepEqual(chatsOf(chats, 'a1').map((c) => c.id), ['x', 'z']);
  assert.deepEqual(starredProjects(projects).map((p) => p.id), ['a1', 'c3']);
  const many = Array.from({ length: 8 }, (_, i) => ({ id: `p${i}`, name: `P${i}`, starred: true }));
  assert.equal(starredProjects(many).length, 5); // at most five in the sidebar
  assert.deepEqual(moveTargets(projects, 'house', 'a1'), [{ id: 'a1', name: 'House renovation', current: true }]);
  assert.deepEqual(moveTargets([], ''), []); // the dialog then has only "New project…" and "No project"
});
