// Unit tests for architect/web/assets/ui/steps.js: the work row's timeline, which source chips are
// shown, citation links and the live link rule (design 1.1).
//   node --test tests/web/*.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  stepsOf, sourcesOf, noticesOf, mergeStep, mergeSources, timeline, summaryText, summaryParts, activeLabel, workLabel,
  sourceName, sourceHref, chipPlan, citeParts, canonicalAddress, findAddresses, allowedAddresses, guardsLinks, linkAllowed,
  stepIcon, FAILED_PHRASE,
} from '../../architect/web/assets/ui/steps.js';

const search = (over = {}) => ({ id: 's1', kind: 'search', tool: 'web_search', status: 'done', title: 'Searched the web', detail: 'router mode', at: 0, ...over });
const page = (over = {}) => ({ id: 's2', kind: 'page', tool: 'read_page', status: 'done', title: 'Read a page', detail: 'example.org', at: 0, ...over });
const web = (n, over = {}) => ({ n, kind: 'web', title: `Page ${n}`, url: `https://example.org/${n}`, site: 'example.org', ...over });

test('timeline: the thinking is cut where each step began, in order', () => {
  const reasoning = 'I should search.\n\nThe first result looks good.\n\nThat is enough.';
  const a = reasoning.indexOf('The first');
  const b = reasoning.indexOf('That is');
  const items = timeline(reasoning, [search({ at: a }), page({ at: b })]);
  assert.deepEqual(items.map((i) => i.type), ['think', 'step', 'think', 'step', 'think']);
  assert.equal(items[0].text, 'I should search.\n\n');
  assert.equal(items[2].text, 'The first result looks good.\n\n');
  assert.equal(items[2].start, a);
  assert.equal(items[4].text, 'That is enough.');
});

test('timeline: a step before any thinking, steps at the same place, and offsets out of range', () => {
  assert.deepEqual(timeline('', [search()]).map((i) => i.type), ['step']);
  const two = timeline('abc', [search({ at: 3 }), page({ at: 3 })]);
  assert.deepEqual(two.map((i) => i.type), ['think', 'step', 'step']);
  // An offset past the end, a negative one, a missing one: nothing is lost or repeated.
  const odd = timeline('abc def', [search({ at: 99 }), page({ at: -4 })]);
  assert.equal(odd.filter((i) => i.type === 'think').map((i) => i.text).join(''), 'abc def');
  assert.deepEqual(timeline('only thinking', []), [{ type: 'think', text: 'only thinking', start: 0 }]);
  // Passages that are only white space are left out.
  assert.deepEqual(timeline('\n\n', [search({ at: 1 })]).map((i) => i.type), ['step']);
});

test('steps and sources of the wrong shape are left out', () => {
  assert.deepEqual(stepsOf({ steps: 's1,s2' }), []);
  assert.deepEqual(stepsOf({ steps: [null, 'x', { kind: 'search' }, search()] }).map((s) => s.id), ['s1']);
  assert.deepEqual(sourcesOf({ sources: [web(2), { n: '1', kind: 'web' }, { n: 3, kind: 'ftp' }, 7, web(1)] }).map((s) => s.n), [1, 2]);
  assert.deepEqual(noticesOf({ notices: 'not a list' }), []);
  assert.deepEqual(noticesOf({ notices: ['a', 3, ' ', 'b', 'c', 'd', 'e', 'f'] }), ['a', 'b', 'c', 'd', 'e']);
});

test('a step event replaces the step with its id; sources merge by number', () => {
  let steps = mergeStep([], search({ status: 'running', title: 'Searching the web', at: 12 }));
  steps = mergeStep(steps, page({ status: 'running' }));
  steps = mergeStep(steps, search({ status: 'done', at: undefined }));
  assert.deepEqual(steps.map((s) => `${s.id}:${s.status}`), ['s1:done', 's2:running']);
  assert.equal(steps[0].at, 12, 'a later event without "at" keeps the place');
  assert.deepEqual(mergeStep(steps, { title: 'no id' }), steps);
  const merged = mergeSources([web(1), web(2)], [web(2, { read: true }), web(3), 'junk']);
  assert.deepEqual(merged.map((s) => [s.n, !!s.read]), [[1, false], [2, true], [3, false]]);
});

test('the summary says what the PC says, and a failed search in its own words', () => {
  assert.equal(summaryText([search(), page()], 9400), 'Thought for 9 s · Searched the web · Read a page');
  assert.equal(summaryText([search(), search({ id: 's3' }), page(), page({ id: 's4' })], 0), 'Searched the web 2 times · Read 2 pages');
  assert.equal(summaryText([search({ status: 'error', error: 'offline' })], 300), `Thought for 1 s · ${FAILED_PHRASE}`);
  assert.equal(summaryText([search({ status: 'error' }), search({ id: 's2' })]), 'Searched the web');
  assert.equal(summaryText([{ id: 'f', kind: 'files', status: 'done' }]), 'Looked in the project files');
  const work = (tool, kind, over = {}) => ({ id: tool, kind, tool, status: 'done', ...over });
  assert.equal(summaryText([work('start_thread', 'thread'), work('start_thread', 'thread', { id: 'b' }),
    work('message_thread', 'thread'), work('remember', 'memory'), work('start_thread', 'thread', { id: 'c', status: 'refused' })]),
  'Started 2 threads · Wrote to a thread · Saved to memory');
  assert.equal(summaryText([work('update_checklist', 'checklist'), work('finish', 'checklist')], 2000),
    'Thought for 2 s · Updated the checklist · Finished the work');
  assert.equal(summaryText([work('ask_user', 'checklist')]), 'Asked you a question');
  assert.equal(stepIcon('thread'), 'thread');
  assert.equal(stepIcon('memory'), 'bookmark');
  assert.equal(stepIcon('checklist'), 'checklist');
  assert.deepEqual(summaryParts(`Thought for 3 s · ${FAILED_PHRASE}`), [
    { text: 'Thought for 3 s', failed: false }, { text: FAILED_PHRASE, failed: true }]);
});

test('the work row shows one live label at a time, then the summary', () => {
  const running = search({ status: 'running', title: 'Searching the web' });
  assert.deepEqual(workLabel({}, { live: true, steps: [running], writing: false }), { text: 'Searching the web…', live: true });
  assert.equal(activeLabel(page({ status: 'running', title: 'Reading example.org' })), 'Reading example.org…');
  assert.equal(activeLabel({ id: 'x', status: 'waiting', title: 'Click' }), 'Waiting for your answer on the bar…');
  assert.deepEqual(workLabel({}, { live: true, steps: [search()], writing: false }), { text: 'Thinking…', live: true });
  // Answer text after the last step: the row is quiet (the text itself is what is happening).
  assert.equal(workLabel({}, { live: true, steps: [search()], writing: true }).live, false);
  const done = workLabel({ stepsSummary: 'Thought for 2 s · Searched the web' }, { live: false, steps: [search()], writing: true });
  assert.deepEqual(done, { text: 'Thought for 2 s · Searched the web', live: false });
});

test('chips: read and cited sources, else the first three; the rest behind "+n"', () => {
  const all = [web(1), web(2, { cited: true }), web(3), web(4, { read: true }), web(5)];
  const plan = chipPlan(all);
  assert.deepEqual(plan.chips.map((s) => s.n), [2, 4]);
  assert.equal(plan.more, 3);
  const none = chipPlan([web(1), web(2), web(3), web(4)]);
  assert.deepEqual(none.chips.map((s) => s.n), [1, 2, 3]);
  assert.equal(none.more, 1);
  assert.deepEqual(chipPlan([]), { chips: [], more: 0 });
});

test('what a chip says and where it goes', () => {
  assert.equal(sourceName(web(1)), 'example.org');
  assert.equal(sourceName({ n: 1, kind: 'web', url: 'https://www.example.net/a' }), 'example.net');
  assert.equal(sourceName({ n: 3, kind: 'file', title: 'Offer roof.pdf', where: 'page 3' }), 'Offer roof.pdf, page 3');
  assert.equal(sourceHref(web(1)), 'https://example.org/1');
  assert.equal(sourceHref({ n: 1, kind: 'web', url: 'javascript:alert(1)' }), null);
  assert.equal(sourceHref({ n: 1, kind: 'web', url: 'data:text/html,hi' }), null);
  assert.equal(sourceHref({ n: 1, kind: 'file', url: 'https://example.org' }), null);
  assert.equal(stepIcon('search'), 'search');
  assert.equal(stepIcon('teleport'), 'tool');
});

test('citations: only numbers of sources that exist become links', () => {
  const known = new Set([1, 2]);
  assert.deepEqual(citeParts('See [2] and [9].', known), ['See ', { text: '[2]', ns: [2] }, ' and [9].']);
  assert.deepEqual(citeParts('Both [1, 7].', known), ['Both ', { text: '[1, 7]', ns: [1, null] }, '.']);
  assert.deepEqual(citeParts('[1][2]', known), [{ text: '[1]', ns: [1] }, { text: '[2]', ns: [2] }]);
  assert.deepEqual(citeParts('no sources [1]', new Set()), ['no sources [1]']);
  assert.deepEqual(citeParts('a list [x] and [1000]', known), ['a list [x] and [1000]']);
});

test('addresses are compared as the PC compares them (prompt.canonical_address)', () => {
  // The expected values are what architect/tools/prompt.py gives for the same input.
  assert.equal(canonicalAddress('HTTPS://Example.ORG/Path?Q=1#frag'), 'https://example.org/Path?Q=1');
  assert.equal(canonicalAddress('https://example.org'), 'https://example.org/');
  assert.equal(canonicalAddress('www.example.com/a'), 'https://www.example.com/a');
  assert.equal(canonicalAddress('mailto:Alex@Example.com?subject=Hi'), 'mailto:alex@example.com?subject=Hi');
  for (const bad of ['ftp://x.org/a', 'javascript:alert(1)', 'http://a.example.net:8080/x y', '']) assert.equal(canonicalAddress(bad), '', bad);
  const found = findAddresses('see https://example.org/a?b=1. and www.example.com, mail alex@example.com or docs.example.net/x');
  assert.deepEqual(new Set(found), new Set(['https://example.org/a?b=1', 'https://www.example.com/', 'mailto:alex@example.com',
    'http://www.example.com/', 'https://docs.example.net/x', 'http://docs.example.net/x']));
});

test('the live link rule: sources and typed addresses stay links, nothing else', () => {
  const chat = {
    messages: [
      { role: 'user', content: 'Compare with https://example.com/mine please' },
      { role: 'assistant', content: 'x', steps: [search()], sources: [web(1)] },
    ],
  };
  const allowed = allowedAddresses(chat, [web(2)]);
  assert.ok(linkAllowed('https://example.org/1', allowed));
  assert.ok(linkAllowed('https://EXAMPLE.org/2#part', allowed), 'a source of the reply being written');
  assert.ok(linkAllowed('https://example.com/mine', allowed), 'typed by the user');
  assert.ok(!linkAllowed('https://example.org/1?leak=chat-text', allowed), 'the query counts');
  assert.ok(!linkAllowed('https://tracker.example.net/c', allowed));
  assert.ok(!linkAllowed('javascript:alert(1)', allowed));
  assert.equal(guardsLinks(chat, {}), true);
  assert.equal(guardsLinks({ messages: [{ role: 'assistant', content: 'plain' }] }, { content: 'plain' }), false);
  assert.equal(guardsLinks({ projectId: 'abc12345', messages: [] }, {}), true);
});
