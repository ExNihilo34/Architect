// Unit tests for architect/web/assets/markdown.js. Run: node --test tests/web/markdown.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { renderMarkdown as md, safeUrl, escapeHtml, highlight } from '../../architect/web/assets/markdown.js';

// Strip tags so we can assert on visible text.
const text = (html) => html.replace(/<[^>]*>/g, '');

// The output must never contain a real tag or attribute coming from the input. Because all text
// is escaped, every "<" in the output starts a tag the renderer produced itself: check each one
// against an allowlist of tags and attributes.
const TAGS = new Set(['p', 'br', 'strong', 'em', 'del', 'code', 'pre', 'a', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
  'ul', 'ol', 'li', 'blockquote', 'hr', 'table', 'thead', 'tbody', 'tr', 'th', 'td', 'div', 'span', 'button',
  'svg', 'path', 'circle', 'rect']);
const ATTRS = new Set(['class', 'href', 'target', 'rel', 'title', 'start', 'type', 'aria-label', 'aria-hidden', 'role',
  'width', 'height', 'viewbox', 'fill', 'stroke', 'stroke-width', 'stroke-linecap', 'stroke-linejoin', 'focusable',
  'd', 'cx', 'cy', 'r', 'x', 'y', 'rx']);
function assertInert(html) {
  for (const m of html.matchAll(/<\/?([a-zA-Z][\w-]*)([^>]*)>/g)) {
    const tag = m[1].toLowerCase();
    assert.ok(TAGS.has(tag), `unexpected tag <${tag}> in ${html}`);
    for (const a of m[2].matchAll(/([^\s=]+)(?:="([^"]*)")?/g)) {
      const name = a[1].toLowerCase();
      if (name === '/') continue;
      assert.ok(ATTRS.has(name), `unexpected attribute ${name} in ${m[0]}`);
      if (name === 'href') assert.match(a[2], /^(https?:\/\/|mailto:)/i, `unsafe href ${a[2]}`);
    }
  }
  // No unescaped quote can break out of an attribute: every tag must parse cleanly.
  assert.doesNotMatch(html, /<[a-zA-Z][^>]*<[a-zA-Z]/, 'tag inside tag');
}

test('escapes raw HTML and script tags', () => {
  const h = md('Hello <script>alert(1)</script> <b>bold</b>');
  assertInert(h);
  assert.match(h, /&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
  assert.match(h, /&lt;b&gt;bold&lt;\/b&gt;/);
});

test('onerror attributes stay inert text', () => {
  const h = md('<img src=x onerror="alert(1)">\n\n<a href="javascript:alert(1)" onclick=alert(1)>x</a>');
  assertInert(h);
  assert.match(text(h), /onerror/); // visible as text
  assert.doesNotMatch(h, /<img/);
  assert.doesNotMatch(h, /<a href="javascript/);
});

test('javascript:, data: and vbscript: links are not linked', () => {
  for (const url of ['javascript:alert(1)', 'JAVASCRIPT:alert(1)', ' javascript:alert(1)', 'java\tscript:alert(1)',
    'data:text/html;base64,PHNjcmlwdD4=', 'vbscript:msgbox(1)', '//evil.example/x', '/relative/path',
    'jav&#x61;script:alert(1)', 'javascript&colon;alert(1)']) {
    const h = md(`[click](${url})`);
    assertInert(h);
    assert.doesNotMatch(h, /<a /, `should not link ${url}`);
    assert.match(text(h), /click/);
  }
  assert.equal(safeUrl('javascript:alert(1)'), null);
  assert.equal(safeUrl('https://example.com'), 'https://example.com');
  assert.equal(safeUrl('mailto:a@b.co'), 'mailto:a@b.co');
  assert.equal(safeUrl('www.example.com'), 'https://www.example.com');
});

test('link attributes are escaped and safe', () => {
  const h = md('[x](https://example.com/"onmouseover="alert(1) "t\'itle")');
  assertInert(h);
  const h2 = md('[x](https://example.com/?a=1&b="2")');
  assertInert(h2);
  assert.match(h2, /href="https:\/\/example\.com\/\?a=1&amp;b=&quot;2&quot;"/);
  assert.match(md('[site](https://example.com)'), /<a href="https:\/\/example\.com" target="_blank" rel="noopener noreferrer">site<\/a>/);
});

test('image text and link titles are escaped', () => {
  // An image is shown as a link with its text; that text is plain text, never markup.
  const img = md('![<img src=x onerror=alert(1)> "q" & more](https://example.com/x.png)');
  assertInert(img);
  assert.match(img, /<a href="https:\/\/example\.com\/x\.png"[^>]*>&lt;img src=x onerror=alert\(1\)&gt; &quot;q&quot; &amp; more<\/a>/);
  // Without a usable address only the text is left, still escaped.
  const bare = md('![<b>x</b>](javascript:alert(1))');
  assertInert(bare);
  assert.match(bare, /&lt;b&gt;x&lt;\/b&gt;/);
  assert.doesNotMatch(bare, /<a /);
  // A title can hold the other kind of quote and angle brackets: all of it stays inside title="".
  const single = md(`[x](https://example.com 'say "hi" onmouseover="alert(1)" <b>')`);
  assertInert(single);
  assert.match(single, / title="say &quot;hi&quot; onmouseover=&quot;alert\(1\)&quot; &lt;b&gt;">x<\/a>/);
  const paren = md('[x](https://example.com (a "b" > c))');
  assertInert(paren);
  assert.match(paren, / title="a &quot;b&quot; &gt; c">x<\/a>/);
  const imgTitle = md(`![pic](https://example.com/p.png '"><script>alert(1)</script>')`);
  assertInert(imgTitle);
  assert.match(imgTitle, / title="&quot;&gt;&lt;script&gt;alert\(1\)&lt;\/script&gt;">pic<\/a>/);
});

test('very deep nesting is cut off instead of failing', () => {
  // Each ">" or list marker is one more level; thousands of them used to end in "Maximum call
  // stack size exceeded", which left the whole conversation unable to open.
  const count = (html, tag) => (html.match(new RegExp(`<${tag}>`, 'g')) || []).length;
  const quote = md('>'.repeat(8000) + ' deep');
  assertInert(quote);
  assert.equal(count(quote, 'blockquote'), 16);
  assert.match(text(quote), /(&gt;){100,} deep/); // the rest is shown as it was typed
  const dashes = md('- '.repeat(6000) + 'x');
  assertInert(dashes);
  assert.equal(count(dashes, 'ul'), 16);
  const mixed = md('> - '.repeat(3000) + 'x');
  assertInert(mixed);
  assert.equal(count(mixed, 'blockquote') + count(mixed, 'ul'), 16);
  const stairs = md(Array.from({ length: 200 }, (_, i) => `${' '.repeat(i * 2)}- level ${i}`).join('\n'));
  assertInert(stairs);
  assert.equal(count(stairs, 'ul'), 16);
  assert.match(text(stairs), /level 199/); // nothing is dropped
  // Ordinary depth is untouched.
  assert.equal(count(md('> a\n> > b\n> > > c\n> > > > d'), 'blockquote'), 4);
});

test('HTML entities are shown literally, not decoded into markup', () => {
  const h = md('&lt;script&gt;alert(1)&lt;/script&gt; &#60;img src=x onerror=alert(1)&#62; &amp;');
  assertInert(h);
  assert.match(h, /&amp;lt;script&amp;gt;/);
  assert.equal(text(h).includes('<script>'), false);
});

test('code spans and blocks escape their content', () => {
  const h = md('Use `<script>alert(1)</script>` here\n\n```html\n<img src=x onerror=alert(1)>\n<script>x()</script>\n```');
  assertInert(h);
  assert.match(h, /<code>&lt;script&gt;alert\(1\)&lt;\/script&gt;<\/code>/);
  assert.match(text(h), /&lt;img src=x onerror=alert\(1\)&gt;/);
});

test('nested and mismatched backticks', () => {
  assert.match(md('``code with ` inside``'), /<code>code with ` inside<\/code>/);
  assert.match(md('` `` `'), /<code>``<\/code>/);
  const h = md('unclosed `tick and <b>x</b>');
  assertInert(h);
  assert.match(h, /unclosed `tick/);
  const h2 = md('````\n```\ninner fence\n```\n````');
  assert.equal((h2.match(/class="md-code"/g) || []).length, 1);
  assert.match(h2, /```\ninner fence\n```/);
});

test('headings, paragraphs, emphasis, strikethrough', () => {
  assert.match(md('# Title'), /<h1>Title<\/h1>/);
  assert.match(md('### Small'), /<h3>Small<\/h3>/);
  assert.match(md('#hashtag'), /<p>#hashtag<\/p>/);
  assert.match(md('Setext\n==='), /<h1>Setext<\/h1>/);
  assert.match(md('**bold** and *it* and _it2_ and ~~gone~~'),
    /<strong>bold<\/strong> and <em>it<\/em> and <em>it2<\/em> and <del>gone<\/del>/);
  assert.match(md('***both***'), /<em><strong>both<\/strong><\/em>/);
  assert.match(md('snake_case_name stays'), /snake_case_name stays/);
  assert.match(md('2 * 3 * 4'), /2 \* 3 \* 4/);
  assert.match(md('**bold with `code` inside**'), /<strong>bold with <code>code<\/code> inside<\/strong>/);
  assert.match(md('\\*not italic\\*'), /\*not italic\*/);
  assert.match(md('line one\nline two'), /<p>line one<br>line two<\/p>/);
  assert.match(md('~5 minutes to ~10 minutes'), /~5 minutes to ~10 minutes/);
});

test('fenced code blocks: language label, copy button, highlighting, unclosed fence', () => {
  const h = md('```python\ndef f(x):\n    return "hi" # note\n```');
  assert.match(h, /class="md-code-lang">python</);
  assert.match(h, /class="md-code-copy"/);
  assert.match(h, /<span class="tk-k">def<\/span>/);
  assert.match(h, /<span class="tk-s">&quot;hi&quot;<\/span>/);
  assert.match(h, /<span class="tk-c"># note<\/span>/);
  const streaming = md('Intro\n\n```js\nconst a = 1;');
  assert.match(streaming, /<span class="tk-k">const<\/span> a = <span class="tk-n">1<\/span>;/);
  assert.match(md('~~~\nplain\n~~~'), /md-code-lang">text</);
  assert.equal(highlight('<b>', 'unknown-lang'), '&lt;b&gt;');
});

test('block quotes (nested)', () => {
  const h = md('> quoted **text**\n> > nested');
  assert.match(h, /^<blockquote><p>quoted <strong>text<\/strong><\/p><blockquote><p>nested<\/p><\/blockquote><\/blockquote>$/);
});

test('lists: unordered, ordered with start, nested, task, loose', () => {
  assert.equal(md('- a\n- b'), '<ul><li>a</li><li>b</li></ul>');
  assert.equal(md('3. c\n4. d'), '<ol start="3"><li>c</li><li>d</li></ol>');
  assert.equal(md('1. one\n   - sub\n   - sub2\n2. two'), '<ol><li>one<ul><li>sub</li><li>sub2</li></ul></li><li>two</li></ol>');
  assert.equal(md('1. one\n  - sub\n2. two'), '<ol><li>one<ul><li>sub</li></ul></li><li>two</li></ol>');
  assert.equal(md('- a\n  - b\n    - c'), '<ul><li>a<ul><li>b<ul><li>c</li></ul></li></ul></li></ul>');
  const t = md('- [x] done\n- [ ] todo');
  assert.match(t, /<li class="md-task"><span class="md-check is-done" role="img" aria-label="Done">/);
  assert.match(t, /aria-label="Not done"><\/span><div class="md-task-body">todo<\/div>/);
  assert.equal(md('- a\n\n- b'), '<ul><li><p>a</p></li><li><p>b</p></li></ul>');
  assert.equal(md('Para\n- item'), '<p>Para</p><ul><li>item</li></ul>');
  assert.equal(md('* * *'), '<hr>');
  assert.match(md('- item\n\n```\ncode\n```'), /<\/ul><div class="md-code">/);
  assert.match(md('1. step\n\n   ```bash\n   ls\n   ```\n2. next'), /<ol><li><p>step<\/p><div class="md-code">.*ls.*<\/div><\/li><li><p>next<\/p><\/li><\/ol>/s);
});

test('tables with alignment and inline content', () => {
  const h = md('| Name | Size | Fit |\n|:-----|-----:|:---:|\n| **Gemma** | 7.3 GB | `gpu` |\n| Qwen \\| MoE | 20 GB |');
  assert.match(h, /^<div class="md-table"><table><thead><tr><th class="al-l">Name<\/th><th class="al-r">Size<\/th><th class="al-c">Fit<\/th><\/tr><\/thead>/);
  assert.match(h, /<td class="al-l"><strong>Gemma<\/strong><\/td>/);
  assert.match(h, /<td class="al-c"><code>gpu<\/code><\/td>/);
  assert.match(h, /<td class="al-l">Qwen \| MoE<\/td><td class="al-r">20 GB<\/td><td class="al-c"><\/td>/);
  assert.match(md('a | b\n--|--\n1 | 2'), /<table>/);
  assert.doesNotMatch(md('a | b\nnot a delimiter'), /<table>/);
});

test('horizontal rules and links', () => {
  assert.equal(md('---'), '<hr>');
  assert.equal(md('a\n\n___\n\nb'), '<p>a</p><hr><p>b</p>');
  assert.match(md('See https://example.com/path?q=1.'), /<a href="https:\/\/example\.com\/path\?q=1" [^>]*>https:\/\/example\.com\/path\?q=1<\/a>\./);
  assert.match(md('(see www.example.com)'), /\(see <a href="https:\/\/www\.example\.com"[^>]*>www\.example\.com<\/a>\)/);
  assert.match(md('<https://example.com>'), /<a href="https:\/\/example\.com"/);
  assert.match(md('<me@example.com>'), /<a href="mailto:me@example\.com"/);
  assert.match(md('[docs](https://example.com/a_(b)_c "Title")'), /href="https:\/\/example\.com\/a_\(b\)_c" target="_blank" rel="noopener noreferrer" title="Title"/);
  assert.match(md('![alt text](https://example.com/x.png)'), /<a href="https:\/\/example\.com\/x\.png"[^>]*>alt text<\/a>/);
  assert.doesNotMatch(md('![x](https://example.com/x.png)'), /<img/);
});

test('math renders as monospace code', () => {
  assert.match(md('Energy $E = mc^2$ here'), /<code class="md-math">E = mc\^2<\/code>/);
  assert.match(md('$$\n\\int_0^1 x\\,dx\n$$'), /<pre class="md-math-block"><code>\\int_0\^1 x\\,dx<\/code><\/pre>/);
  assert.match(md('inline \\(a+b\\) ok'), /<code class="md-math">a\+b<\/code>/);
  assert.match(md('It costs $5 and $10 today'), /It costs \$5 and \$10 today/);
  assert.match(md('$<script>alert(1)</script>$'), /<code class="md-math">&lt;script&gt;/);
});

test('br tags in model output become line breaks, other tags stay text', () => {
  assert.match(md('| a |\n|---|\n| x<br>y |'), /<td>x<br>y<\/td>/);
  assert.match(md('a <br/> b <div>c</div>'), /a <br> b &lt;div&gt;c&lt;\/div&gt;/);
});

test('fuzz: random hostile input never produces live markup', () => {
  const pieces = ['<', '>', '"', "'", '`', '``', '[', ']', '(', ')', '*', '_', '~~', '|', '\n', '\n\n', '- ', '1. ',
    '> ', '# ', 'javascript:', 'onerror=', '<script>', '<img src=x onerror=alert(1)>', '&lt;', '$', '\\', 'https://x.co',
    'www.', '```', ':', ' ', 'a', 'b', '![', '](https://x.co "', '](https://x.co \'', '" onmouseover="', "' onclick='",
    '](<https://x.co>', '")', "')"];
  let seed = 42;
  const rnd = () => (seed = (seed * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff;
  for (let k = 0; k < 1500; k++) {
    let s = '';
    const len = 5 + Math.floor(rnd() * 40);
    for (let j = 0; j < len; j++) s += pieces[Math.floor(rnd() * pieces.length)];
    const h = md(s);
    assertInert(h);
    assert.doesNotMatch(h, /<a href="(?!https?:\/\/|mailto:)/);
  }
});

test('escapeHtml', () => {
  assert.equal(escapeHtml(`<a href="x">'&'</a>`), '&lt;a href=&quot;x&quot;&gt;&#39;&amp;&#39;&lt;/a&gt;');
});

test('large input renders quickly', () => {
  const block = '## Heading\n\nSome **bold** text with `code` and a [link](https://example.com).\n\n- item one\n- item two\n\n```js\nconst x = 1;\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n';
  const big = block.repeat(200);
  const t0 = performance.now();
  md(big);
  assert.ok(performance.now() - t0 < 500, 'renders 200 sections in < 500 ms');
});
