// Unit tests for architect/web/assets/ui/artifactparse.js: the same cases as the PC's own parser
// (tests/fixtures/artifact_cases.json, also read by tests/test_artifacts.py).   node --test tests/web/
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {
  parseArtifacts, kindOf, cleanTitle, titleKey, fileName, extensionOf, describeArtifact, artifactIcon, MAX_TITLE,
} from '../../architect/web/assets/ui/artifactparse.js';

const cases = JSON.parse(fs.readFileSync(new URL('../fixtures/artifact_cases.json', import.meta.url), 'utf8'));

for (const c of cases) {
  test(`parse: ${c.name}`, () => {
    const got = parseArtifacts(c.text).map((f) => ({
      title: f.title, language: f.language, content: f.content, closed: f.closed, kind: kindOf(f.language, f.content),
    }));
    assert.deepEqual(got, c.found);
  });
}

test('start and end point at the whole block in the text', () => {
  const text = 'Before.\r\n\r\nArtifact: A\r\n```html\r\n<p>x</p>\r\n```\r\nAfter.';
  const [f] = parseArtifacts(text);
  const src = text.replace(/\r\n/g, '\n');
  assert.equal(src.slice(f.start, f.end), 'Artifact: A\n```html\n<p>x</p>\n```');
  assert.equal(src.slice(0, f.start), 'Before.\n\n');
  assert.equal(src.slice(f.end), '\nAfter.');
});

test('text without the word costs nothing and odd input is no artifact', () => {
  assert.deepEqual(parseArtifacts('```html\n<p></p>\n```'), []);
  assert.deepEqual(parseArtifacts(''), []);
  assert.deepEqual(parseArtifacts(null), []);
  assert.deepEqual(parseArtifacts(42), []);
});

test('titles', () => {
  assert.equal(cleanTitle('  **My   plan** '), 'My plan');
  assert.equal(cleanTitle('`snake_game.py`'), 'snake_game.py');
  assert.equal(cleanTitle('__Bold__'), 'Bold');
  assert.equal(cleanTitle(''), 'Untitled');
  assert.equal(cleanTitle('x'.repeat(300)).length, MAX_TITLE);
  assert.equal(cleanTitle('a​b\u0007c'), 'abc');
  assert.equal(titleKey('  Landing   PAGE '), titleKey('landing page'));
  assert.notEqual(titleKey('Landing page'), titleKey('Landing page 2'));
});

test('file names and endings', () => {
  assert.equal(fileName('Snake: the game?', 'python'), 'Snake- the game-.py');
  assert.equal(fileName('con', 'html', 'html'), 'con-artifact.html');
  assert.equal(fileName('Dockerfile', 'dockerfile'), 'Dockerfile');
  assert.equal(fileName('notes.md', 'md', 'markdown'), 'notes.md');
  assert.equal(fileName('', ''), 'Untitled.txt');
  assert.equal(extensionOf('xml', 'svg'), 'svg');
  assert.equal(extensionOf('klingon'), 'txt');
});

test('what a card says', () => {
  assert.equal(describeArtifact({ kind: 'html', language: 'html', content: 'a\nb' }), 'HTML · 2 lines');
  assert.equal(describeArtifact({ kind: 'code', language: 'python', content: 'x' }), 'Python · 1 line');
  assert.equal(describeArtifact({ kind: 'text', language: '', lines: 1200 }), 'Text · 1,200 lines');
  assert.equal(describeArtifact({ kind: 'code', language: 'zig', content: '' }), 'zig');
  assert.equal(artifactIcon('html'), 'page');
  assert.equal(artifactIcon('svg'), 'image');
  assert.equal(artifactIcon('markdown'), 'doc');
  assert.equal(artifactIcon('code'), 'code');
});
