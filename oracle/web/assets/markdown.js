// Safe markdown renderer for model replies.
//
// Safety model: the input is never passed through as HTML. Every piece of source text is escaped
// when it is emitted (text nodes, code, attribute values), so raw HTML, entities and event
// attributes in the input always render as visible, inert text. Links are only produced for
// http:, https: and mailto: URLs, always with target=_blank rel="noopener noreferrer".
//
// Supported (GitHub-flavoured): ATX headings (+ "===" setext), paragraphs with soft line breaks
// shown as line breaks, bold, italic, strikethrough (~~), inline code, fenced code blocks (``` and
// ~~~, language label, copy button, light highlighting), block quotes, ordered / unordered / task
// lists (nested), tables with alignment, horizontal rules, links, autolinks (<...>, bare URLs and
// www.), and math ($...$, $$...$$, \(...\), \[...\]) shown as monospace code. Unclosed fences
// (while a reply is still streaming) run to the end of the text.
//
// Artifacts (option artifacts: true, top level only): a line "Artifact: <title>" followed by a
// fenced block (ui/artifactparse.js) is drawn as one card, <div class="md-artifact">, instead of a
// paragraph and a code block. The card holds the title and a line about the content, never the
// content itself: the page opens that in the panel beside the chat (ui/artifacts.js).
//
// A reply that is still being written is drawn with renderMarkdownBlocks(src, { open: true }):
// * "open" means the text may go on. What was opened at its very end and not closed yet is drawn as
//   it will most likely end up, so its raw syntax never shows: "**bol" is bold, "`co" is code,
//   "[link te" is link-coloured text. The finished text is always drawn without "open".
// * The result comes block by block, with the number of leading blocks that no later text can
//   change. The page keeps those and draws only the growing end again (ui/chat.js).

import { icon } from './icons.js';
import { titleAt, blockEnd, fenceLanguage, kindOf, describeArtifact, artifactIcon } from './ui/artifactparse.js';

const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
export function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ESC[c]);
}

/** Returns a safe absolute URL (http, https, mailto) or null. */
export function safeUrl(raw) {
  // eslint-disable-next-line no-control-regex
  let url = String(raw).trim().replace(/[\u0000-\u001f\u007f]/g, '');
  if (/\s/.test(url)) return null;
  if (/^www\./i.test(url)) url = 'https://' + url;
  if (!/^(https?:\/\/[^/\\\s]|mailto:[^\s@]+@)/i.test(url)) return null;
  return url;
}

const PUNCT_RE = /[!-/:-@[-`{-~\p{P}\p{S}]/u;
const ASCII_PUNCT_RE = /[!-/:-@[-`{-~]/;
const isWS = (c) => c === undefined || c === '' || /\s/.test(c);
const isPunct = (c) => c !== undefined && c !== '' && PUNCT_RE.test(c);

// ---------------------------------------------------------------------------------------------
// Inline
// ---------------------------------------------------------------------------------------------

function linkHtml(href, inner, title) {
  return `<a href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer"` +
    (title ? ` title="${escapeHtml(title)}"` : '') + `>${inner}</a>`;
}

function mathHtml(tex) {
  return `<code class="md-math">${escapeHtml(tex.trim())}</code>`;
}

function findCodeSpanEnd(s, start, run) {
  let j = start;
  while (j < s.length) {
    const k = s.indexOf('`', j);
    if (k < 0) return -1;
    let r = 1;
    while (s[k + r] === '`') r++;
    if (r === run) return k;
    j = k + r;
  }
  return -1;
}

function parseLink(s, i) {
  // s[i] === '['. Returns {text, url, title, end} or null.
  let depth = 0;
  let j = i;
  for (; j < s.length; j++) {
    const ch = s[j];
    if (ch === '\\') { j++; continue; }
    if (ch === '`') {
      let run = 1;
      while (s[j + run] === '`') run++;
      const close = findCodeSpanEnd(s, j + run, run);
      j = close >= 0 ? close + run - 1 : j + run - 1;
      continue;
    }
    if (ch === '[') depth++;
    else if (ch === ']') {
      depth--;
      if (depth === 0) break;
    }
  }
  if (j >= s.length || s[j + 1] !== '(') return null;
  const text = s.slice(i + 1, j);
  let k = j + 2;
  while (s[k] === ' ') k++;
  let url = '';
  if (s[k] === '<') {
    const e = s.indexOf('>', k);
    if (e < 0 || s.slice(k, e).includes('\n')) return null;
    url = s.slice(k + 1, e);
    k = e + 1;
  } else {
    const st = k;
    let par = 0;
    while (k < s.length) {
      const ch = s[k];
      if (ch === '\\' && k + 1 < s.length) { k += 2; continue; }
      if (/\s/.test(ch)) break;
      if (ch === '(') par++;
      else if (ch === ')') {
        if (par === 0) break;
        par--;
      }
      k++;
    }
    url = s.slice(st, k);
  }
  while (s[k] === ' ') k++;
  let title = '';
  if (s[k] === '"' || s[k] === "'" || (s[k] === '(' && url)) {
    const closeCh = s[k] === '(' ? ')' : s[k];
    const e = s.indexOf(closeCh, k + 1);
    if (e < 0) return null;
    title = s.slice(k + 1, e);
    k = e + 1;
    while (s[k] === ' ') k++;
  }
  if (s[k] !== ')') return null;
  return { text, url: url.replace(/\\([!-/:-@[-`{-~])/g, '$1'), title, end: k + 1 };
}

/**
 * While the text is still being written: s[i] === '[' did not parse as a link. Returns the link
 * text when it may still become one ("[text", "[text]" at the very end, "[text](https://exa"),
 * otherwise null.
 */
function pendingLinkText(s, i) {
  let depth = 0;
  let j = i;
  for (; j < s.length; j++) {
    const ch = s[j];
    if (ch === '\\') { j++; continue; }
    if (ch === '\n') return null;
    if (ch === '[') depth++;
    else if (ch === ']') {
      depth--;
      if (depth === 0) break;
    }
  }
  if (j >= s.length) return s.slice(i + 1);
  const rest = s.slice(j + 1);
  if (rest === '' || (rest[0] === '(' && rest.length <= 2000 && !rest.includes('\n'))) return s.slice(i + 1, j);
  return null;
}

const BARE_URL_RE = /(?:https?:\/\/|www\.)[^\s<>]+/iy;
const ANGLE_LINK_RE = /<((?:https?:\/\/|mailto:)[^\s<>]+)>/iy;
const ANGLE_EMAIL_RE = /<([A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)>/y;
const BR_TAG_RE = /<br\s*\/?>/iy;

function trimUrl(url) {
  for (;;) {
    const last = url[url.length - 1];
    if (/[?!.,:;*_~'"]/.test(last)) { url = url.slice(0, -1); continue; }
    if (last === ')' || last === ']') {
      const open = last === ')' ? '(' : '[';
      const opens = url.split(open).length - 1;
      const closes = url.split(last).length - 1;
      if (closes > opens) { url = url.slice(0, -1); continue; }
    }
    return url;
  }
}

function renderInline(src, ctx = {}) {
  const s = src;
  const nodes = [];
  let buf = '';
  const flush = () => {
    if (buf) nodes.push({ t: 'text', v: buf });
    buf = '';
  };
  const html = (v) => {
    flush();
    nodes.push({ t: 'html', v });
  };
  let i = 0;
  while (i < s.length) {
    const c = s[i];
    if (c === '\\') {
      const n = s[i + 1];
      if (n === '\n') { html('<br>'); i += 2; continue; }
      if (n === '(' || n === '[') {
        const close = n === '(' ? '\\)' : '\\]';
        const end = s.indexOf(close, i + 2);
        if (end > i + 2) { html(mathHtml(s.slice(i + 2, end))); i = end + 2; continue; }
      }
      if (n !== undefined && ASCII_PUNCT_RE.test(n)) { buf += n; i += 2; continue; }
      buf += c;
      i++;
      continue;
    }
    if (c === '`') {
      let run = 1;
      while (s[i + run] === '`') run++;
      const end = findCodeSpanEnd(s, i + run, run);
      if (end >= 0) {
        let code = s.slice(i + run, end).replace(/\n/g, ' ');
        if (code.length > 2 && code[0] === ' ' && code[code.length - 1] === ' ' && code.trim()) code = code.slice(1, -1);
        html(`<code>${escapeHtml(code)}</code>`);
        i = end + run;
        continue;
      }
      if (ctx.open && i + run < s.length) {
        // Still being written: the code runs to the end of what is there.
        html(`<code>${escapeHtml(s.slice(i + run).replace(/\n/g, ' '))}</code>`);
        i = s.length;
        continue;
      }
      buf += s.slice(i, i + run);
      i += run;
      continue;
    }
    if (c === '$') {
      if (s[i + 1] === '$') {
        const end = s.indexOf('$$', i + 2);
        if (end > i + 2) { html(mathHtml(s.slice(i + 2, end))); i = end + 2; continue; }
        buf += '$$';
        i += 2;
        continue;
      }
      const nx = s[i + 1];
      if (nx && !isWS(nx) && nx !== '$') {
        let k = i + 2;
        let end = -1;
        while ((k = s.indexOf('$', k)) >= 0) {
          if (k - i > 400 || s.slice(i, k).includes('\n')) break;
          if (!isWS(s[k - 1]) && s[k - 1] !== '\\' && !/\d/.test(s[k + 1] || '')) { end = k; break; }
          k++;
        }
        if (end > 0) { html(mathHtml(s.slice(i + 1, end))); i = end + 1; continue; }
      }
      buf += c;
      i++;
      continue;
    }
    if (c === '<') {
      let m;
      BR_TAG_RE.lastIndex = i;
      if ((m = BR_TAG_RE.exec(s))) { html('<br>'); i += m[0].length; continue; }
      if (!ctx.noLinks) {
        ANGLE_LINK_RE.lastIndex = i;
        if ((m = ANGLE_LINK_RE.exec(s))) {
          const href = safeUrl(m[1]);
          if (href) { html(linkHtml(href, escapeHtml(m[1]))); i += m[0].length; continue; }
        }
        ANGLE_EMAIL_RE.lastIndex = i;
        if ((m = ANGLE_EMAIL_RE.exec(s))) {
          html(linkHtml('mailto:' + m[1], escapeHtml(m[1])));
          i += m[0].length;
          continue;
        }
      }
      buf += c;
      i++;
      continue;
    }
    if ((c === '[' || (c === '!' && s[i + 1] === '[')) && !ctx.noLinks) {
      const img = c === '!';
      const l = parseLink(s, img ? i + 1 : i);
      if (l) {
        const href = safeUrl(l.url);
        const inner = img ? escapeHtml(l.text || l.url) : renderInline(l.text, { noLinks: true });
        html(href ? linkHtml(href, inner, l.title) : inner);
        i = l.end;
        continue;
      }
      const pending = ctx.open ? pendingLinkText(s, img ? i + 1 : i) : null;
      if (pending !== null) {
        // Still being written: the text of a link whose address hasn't arrived yet (no href).
        html(`<a>${img ? escapeHtml(pending) : renderInline(pending, { noLinks: true, open: true })}</a>`);
        i = s.length;
        continue;
      }
      buf += c;
      i++;
      continue;
    }
    if (c === '*' || c === '_' || c === '~') {
      let run = 1;
      while (s[i + run] === c) run++;
      const before = i > 0 ? s[i - 1] : undefined;
      const after = s[i + run];
      const lf = !isWS(after) && (!isPunct(after) || isWS(before) || isPunct(before));
      const rf = !isWS(before) && (!isPunct(before) || isWS(after) || isPunct(after));
      let open;
      let close;
      if (c === '*') {
        open = lf;
        close = rf;
      } else if (c === '_') {
        open = lf && (!rf || isPunct(before));
        close = rf && (!lf || isPunct(after));
      } else {
        if (run !== 2) { buf += s.slice(i, i + run); i += run; continue; }
        open = lf;
        close = rf;
      }
      flush();
      nodes.push({ t: 'delim', ch: c, n: run, orig: run, open, close, inWord: !isWS(before) && !isPunct(before), openTags: [], closeTags: [] });
      i += run;
      continue;
    }
    if (!ctx.noLinks && (c === 'h' || c === 'H' || c === 'w' || c === 'W')) {
      const prev = i > 0 ? s[i - 1] : undefined;
      if (isWS(prev) || '*_~(\'"'.includes(prev)) {
        BARE_URL_RE.lastIndex = i;
        const m = BARE_URL_RE.exec(s);
        if (m) {
          const url = trimUrl(m[0]);
          const okWww = !/^www\./i.test(url) || /^www\.[^.\s]+\.[^\s]/i.test(url);
          const href = okWww ? safeUrl(url) : null;
          if (href && url.length > 8) {
            html(linkHtml(href, escapeHtml(url)));
            i += url.length;
            continue;
          }
        }
      }
    }
    if (c === '\n') {
      buf = buf.replace(/[ \t]+$/, '');
      html('<br>');
      i++;
      while (s[i] === ' ' || s[i] === '\t') i++;
      continue;
    }
    buf += c;
    i++;
  }
  flush();
  const tail = processEmphasis(nodes, !!ctx.open);
  let out = '';
  for (const n of nodes) {
    if (n.t === 'text') out += escapeHtml(n.v);
    else if (n.t === 'html') out += n.v;
    else out += n.closeTags.join('') + escapeHtml(n.ch.repeat(n.n)) + n.openTags.join('');
  }
  return out + tail;
}

/** Pairs up the emphasis markers. Returns the closing tags to put at the end of the text ('' unless open). */
function processEmphasis(nodes, open = false) {
  const stack = [];
  for (const d of nodes) {
    if (d.t !== 'delim') continue;
    if (d.close) {
      let matched = true;
      while (d.n > 0 && matched) {
        matched = false;
        for (let k = stack.length - 1; k >= 0; k--) {
          const o = stack[k];
          if (o.ch !== d.ch || o.n === 0) continue;
          if (d.ch !== '~' && (o.close || d.open) && (o.orig + d.orig) % 3 === 0 &&
              !(o.orig % 3 === 0 && d.orig % 3 === 0)) continue;
          const use = d.ch === '~' ? 2 : (o.n >= 2 && d.n >= 2 ? 2 : 1);
          const tag = d.ch === '~' ? 'del' : use === 2 ? 'strong' : 'em';
          o.openTags.unshift(`<${tag}>`);
          d.closeTags.push(`</${tag}>`);
          o.n -= use;
          d.n -= use;
          stack.splice(k + 1);
          if (o.n === 0) stack.splice(k, 1);
          matched = true;
          break;
        }
      }
      if (d.n > 0 && d.open) stack.push(d);
    } else if (d.open) {
      stack.push(d);
    }
  }
  if (!open) return '';
  // Still being written: an opening marker whose partner hasn't arrived yet is taken to run to the
  // end, so "**bol" is bold already. A single * or _ in the middle of a word ("2*3") stays as it is.
  let tail = '';
  for (const o of stack) {
    if (o.n < 1 || o.n > 3 || (o.n === 1 && o.inWord) || (o.ch === '~' && o.n !== 2)) continue;
    const tags = o.ch === '~' ? ['del'] : o.n === 1 ? ['em'] : o.n === 2 ? ['strong'] : ['em', 'strong'];
    o.openTags.unshift(...tags.map((t) => `<${t}>`));
    tail = tags.map((t) => `</${t}>`).reverse().join('') + tail;
    o.n = 0;
  }
  return tail;
}

// ---------------------------------------------------------------------------------------------
// Syntax highlighting (light, optional): keywords, strings, numbers, comments.
// ---------------------------------------------------------------------------------------------

const JS_KW = 'break case catch class const continue debugger default delete do else export extends finally for from function if import in instanceof let new of return static super switch this throw try typeof var void while with yield async await get set null undefined true false';
const C_KW = 'auto bool break case catch char class const continue default delete do double else enum extern false float for goto if inline int long namespace new nullptr private protected public return short signed sizeof static struct switch template this throw true try typedef typename union unsigned using virtual void volatile while include define';
const LANGS = {
  js: { kw: JS_KW, line: '//', block: ['/*', '*/'], q: '"\'`' },
  ts: { kw: JS_KW + ' interface type enum implements private public protected readonly declare namespace abstract as any number string boolean unknown never keyof', line: '//', block: ['/*', '*/'], q: '"\'`' },
  python: { kw: 'False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda nonlocal not or pass raise return try while with yield self', line: '#', q: '"\'', triple: true },
  bash: { kw: 'if then else elif fi for while until do done case esac in function return local export echo cd exit set unset source sudo', line: '#', q: '"\'' },
  powershell: { kw: 'if else elseif foreach for while do switch function return param begin process end try catch finally throw write-host', line: '#', q: '"\'', ci: true },
  c: { kw: C_KW, line: '//', block: ['/*', '*/'], q: '"\'' },
  cs: { kw: C_KW + ' abstract as base decimal event explicit implicit in interface internal is lock object operator out override params readonly ref sealed string var async await foreach get set', line: '//', block: ['/*', '*/'], q: '"\'' },
  java: { kw: C_KW + ' abstract boolean byte extends final finally implements import instanceof interface native package super synchronized throws transient var record', line: '//', block: ['/*', '*/'], q: '"\'' },
  go: { kw: 'break case chan const continue default defer else fallthrough for func go goto if import interface map package range return select struct switch type var nil true false', line: '//', block: ['/*', '*/'], q: '"\'`' },
  rust: { kw: 'as async await break const continue crate dyn else enum extern false fn for if impl in let loop match mod move mut pub ref return self Self static struct super trait true type unsafe use where while Some None Ok Err', line: '//', block: ['/*', '*/'], q: '"' },
  swift: { kw: 'actor any as async await break case catch class continue default defer do else enum extension false for func guard if import in init inout internal is let nil private protocol public return self Self static struct switch throw throws true try var where while', line: '//', block: ['/*', '*/'], q: '"' },
  kotlin: { kw: 'as break class continue do else false for fun if in interface is null object package return super this throw true try typealias val var when while', line: '//', block: ['/*', '*/'], q: '"\'' },
  php: { kw: 'abstract and array as break case catch class clone const continue declare default do echo else elseif empty extends final for foreach function global if implements include interface isset list namespace new or private protected public require return static switch throw trait try use var while null true false', line: '//', block: ['/*', '*/'], q: '"\'' },
  ruby: { kw: 'alias and begin break case class def defined do else elsif end ensure false for if in module next nil not or redo rescue retry return self super then true undef unless until when while yield', line: '#', q: '"\'' },
  sql: { kw: 'select from where insert into values update set delete create table drop alter add join left right inner outer on group by order having limit offset as and or not null is in like distinct union all primary key foreign references index view case when then else end count sum avg min max', line: '--', block: ['/*', '*/'], q: '\'"', ci: true },
  json: { kw: 'true false null', q: '"' },
  yaml: { kw: 'true false null yes no on off', line: '#', q: '"\'' },
  css: { kw: '', block: ['/*', '*/'], q: '"\'' },
  html: { kw: '', block: ['<!--', '-->'], q: '"\'' },
  ini: { kw: 'true false', line: ';', q: '"' },
};
const ALIASES = {
  javascript: 'js', jsx: 'js', mjs: 'js', cjs: 'js', node: 'js', typescript: 'ts', tsx: 'ts',
  py: 'python', python3: 'python', sh: 'bash', shell: 'bash', zsh: 'bash', console: 'bash',
  shellscript: 'bash', ps1: 'powershell', pwsh: 'powershell', ps: 'powershell', cpp: 'c',
  'c++': 'c', cc: 'c', h: 'c', hpp: 'c', csharp: 'cs', 'c#': 'cs', rs: 'rust', kt: 'kotlin',
  rb: 'ruby', yml: 'yaml', xml: 'html', svg: 'html', vue: 'html', scss: 'css', less: 'css',
  toml: 'ini', golang: 'go', jsonc: 'json', mysql: 'sql', postgresql: 'sql', sqlite: 'sql',
};
const kwCache = new Map();

export function highlight(code, lang) {
  const key = String(lang || '').toLowerCase();
  const name = LANGS[key] ? key : ALIASES[key];
  const L = name && LANGS[name];
  if (!L) return escapeHtml(code);
  let kws = kwCache.get(name);
  if (!kws) {
    kws = new Set(L.kw.split(/\s+/).filter(Boolean).map((w) => (L.ci ? w.toLowerCase() : w)));
    kwCache.set(name, kws);
  }
  let out = '';
  let plain = '';
  const emit = (cls, text) => {
    if (plain) { out += escapeHtml(plain); plain = ''; }
    out += `<span class="tk-${cls}">${escapeHtml(text)}</span>`;
  };
  const n = code.length;
  let i = 0;
  while (i < n) {
    const c = code[i];
    if (L.block && code.startsWith(L.block[0], i)) {
      const e = code.indexOf(L.block[1], i + L.block[0].length);
      const end = e < 0 ? n : e + L.block[1].length;
      emit('c', code.slice(i, end));
      i = end;
      continue;
    }
    if (L.line && code.startsWith(L.line, i) && (L.line !== '#' || i === 0 || /\s/.test(code[i - 1]))) {
      let e = code.indexOf('\n', i);
      if (e < 0) e = n;
      emit('c', code.slice(i, e));
      i = e;
      continue;
    }
    if (L.q.includes(c)) {
      let end;
      if (L.triple && code.startsWith(c.repeat(3), i)) {
        const e = code.indexOf(c.repeat(3), i + 3);
        end = e < 0 ? n : e + 3;
      } else {
        let k = i + 1;
        while (k < n && code[k] !== c && (code[k] !== '\n' || c === '`')) k += code[k] === '\\' ? 2 : 1;
        end = Math.min(n, k + 1);
      }
      emit('s', code.slice(i, end));
      i = end;
      continue;
    }
    if (/[0-9]/.test(c) && !/[\w$]/.test(code[i - 1] || '')) {
      const m = /^(?:0[xX][0-9a-fA-F_]+|\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?)/.exec(code.slice(i, i + 40));
      emit('n', m[0]);
      i += m[0].length;
      continue;
    }
    if (/[A-Za-z_$]/.test(c) && !/[\w$]/.test(code[i - 1] || '')) {
      const w = /^[A-Za-z_$][\w$]*/.exec(code.slice(i, i + 64))[0];
      if (kws.has(L.ci ? w.toLowerCase() : w)) emit('k', w);
      else plain += w;
      i += w.length;
      continue;
    }
    plain += c;
    i++;
  }
  if (plain) out += escapeHtml(plain);
  return out;
}

// ---------------------------------------------------------------------------------------------
// Blocks
// ---------------------------------------------------------------------------------------------

const FENCE_RE = /^( {0,3})(`{3,}|~{3,})(.*)$/;
const HEADING_RE = /^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$/;
const HR_RE = /^ {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$/;
const QUOTE_RE = /^ {0,3}>/;
const LIST_RE = /^([ \t]*)([-*+]|\d{1,9}[.)])([ \t]+|$)/;
const TABLE_DELIM_RE = /^ {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$/;
const MATH_OPEN_RE = /^ {0,3}(\$\$|\\\[)[ \t]*$/;
const SETEXT_H1_RE = /^ {0,3}=+[ \t]*$/;

const isBlank = (l) => /^[ \t]*$/.test(l);

function indentWidth(line) {
  let col = 0;
  for (const ch of line) {
    if (ch === ' ') col++;
    else if (ch === '\t') col += 4 - (col % 4);
    else break;
  }
  return col;
}

function stripIndent(line, n) {
  let col = 0;
  let i = 0;
  while (i < line.length && col < n) {
    const ch = line[i];
    if (ch === ' ') col++;
    else if (ch === '\t') {
      const w = 4 - (col % 4);
      if (col + w > n) return ' '.repeat(col + w - n) + line.slice(i + 1);
      col += w;
    } else break;
    i++;
  }
  return line.slice(i);
}

function fenceOpen(line) {
  const m = FENCE_RE.exec(line);
  if (!m) return null;
  if (m[2][0] === '`' && m[3].includes('`')) return null;
  return { indent: m[1].length, ch: m[2][0], len: m[2].length, lang: m[3].trim().split(/\s+/)[0] || '' };
}

function splitRow(line) {
  let s = line.trim();
  if (s.startsWith('|')) s = s.slice(1);
  if (s.endsWith('|') && !s.endsWith('\\|')) s = s.slice(0, -1);
  const cells = [];
  let cur = '';
  for (let i = 0; i < s.length; i++) {
    const c = s[i];
    if (c === '\\' && s[i + 1] === '|') { cur += '|'; i++; continue; }
    if (c === '`') {
      let run = 1;
      while (s[i + run] === '`') run++;
      const end = findCodeSpanEnd(s, i + run, run);
      if (end >= 0) { cur += s.slice(i, end + run); i = end + run - 1; continue; }
    }
    if (c === '|') { cells.push(cur.trim()); cur = ''; continue; }
    cur += c;
  }
  cells.push(cur.trim());
  return cells;
}

function isTableStart(line, next) {
  if (next === undefined || !line.includes('|') || !TABLE_DELIM_RE.test(next)) return false;
  if (!next.includes('|') && !line.trim().startsWith('|')) return false;
  return splitRow(line).length === splitRow(next).length;
}

function startsBlock(line, next) {
  return !!(fenceOpen(line) || HEADING_RE.test(line) || HR_RE.test(line) || QUOTE_RE.test(line) ||
    (LIST_RE.test(line) && !isBlank(line.replace(LIST_RE, ''))) || MATH_OPEN_RE.test(line) ||
    isTableStart(line, next));
}

const ARTIFACT_ICONS = { page: 'globe', image: 'image', doc: 'fileText', code: 'code' };
let artifactsOn = false; // set for the length of one render call (renderMarkdown is synchronous)

/** The card of one artifact. writing: its block is not closed yet (the reply is being written). */
function artifactCardHtml(title, lang, body, writing) {
  const content = body.join('\n');
  const kind = kindOf(lang, content);
  const about = describeArtifact({ kind, language: lang, content });
  const meta = writing ? `Writing… ${about}` : about;
  return `<div class="md-artifact" data-art-title="${escapeHtml(title)}" data-art-lang="${escapeHtml(lang)}" data-art-kind="${kind}"` +
    `${writing ? ' data-art-writing="1"' : ''}>` +
    `<button type="button" class="art-card" aria-label="Open the artifact ${escapeHtml(title)}">` +
    `<span class="art-card-icon">${icon(ARTIFACT_ICONS[artifactIcon(kind)], 18)}</span>` +
    `<span class="art-card-text"><span class="art-card-title">${escapeHtml(title)}</span>` +
    `<span class="art-card-meta">${escapeHtml(meta)}</span></span>` +
    `<span class="art-card-open">Open</span></button></div>`;
}

function codeBlockHtml(code, lang) {
  const label = lang ? escapeHtml(lang.toLowerCase()) : 'text';
  return `<div class="md-code"><div class="md-code-head"><span class="md-code-lang">${label}</span>` +
    `<button type="button" class="md-code-copy" aria-label="Copy code">${icon('copy', 14)}<span>Copy</span></button></div>` +
    `<pre><code>${highlight(code, lang)}</code></pre></div>`;
}

// Quotes and lists nest by calling renderBlocks again. Real text goes a few levels deep; a line of
// thousands of ">" (a model stuck in a loop, or someone trying it) would nest until the browser
// gives up. Past this depth the markers are shown as the plain text they are.
const MAX_NESTING = 16;

/**
 * open: the text may go on after the last line (see the top of this file); only the block that
 * holds the last line is drawn "open". starts: when given, it is filled with the line each block
 * starts at and the blocks are returned as an array instead of joined.
 */
function renderBlocks(lines, tight = false, depth = 0, open = false, starts = null) {
  const nest = depth < MAX_NESTING;
  const out = [];
  let i = 0;
  const n = lines.length;
  // The text may go on after line last - 1: the last line, or the one before a line break at the
  // very end (after a blank line the paragraph is over, and nothing is open any more).
  const last = open && lines[n - 1] === '' ? n - 1 : n;
  if (open && (last < 1 || isBlank(lines[last - 1]))) open = false;
  while (i < n) {
    const line = lines[i];
    if (isBlank(line)) { i++; continue; }
    if (starts) starts.push(i);

    if (artifactsOn && depth === 0 && !tight) {
      const head = titleAt(lines, i);
      if (head) {
        const { last: end, closed } = blockEnd(lines, head.at);
        const body = closed ? lines.slice(head.at + 1, end) : lines.slice(head.at + 1, end + 1);
        out.push(artifactCardHtml(head.title, fenceLanguage(lines[head.at]), body, !closed));
        i = end + 1;
        continue;
      }
    }

    const f = fenceOpen(line);
    if (f) {
      const body = [];
      i++;
      while (i < n) {
        const l = lines[i];
        const close = new RegExp(`^ {0,3}${f.ch === '`' ? '`' : '~'}{${f.len},}[ \\t]*$`);
        if (close.test(l)) { i++; break; }
        body.push(stripIndent(l, f.indent));
        i++;
      }
      out.push(codeBlockHtml(body.join('\n'), f.lang));
      continue;
    }

    const mo = MATH_OPEN_RE.exec(line);
    if (mo) {
      const closer = mo[1] === '$$' ? /^[ \t]*\$\$[ \t]*$/ : /^[ \t]*\\\][ \t]*$/;
      const body = [];
      i++;
      while (i < n && !closer.test(lines[i])) body.push(lines[i++]);
      i++;
      out.push(`<pre class="md-math-block"><code>${escapeHtml(body.join('\n').trim())}</code></pre>`);
      continue;
    }

    let m = HEADING_RE.exec(line);
    if (m) {
      const level = m[1].length;
      out.push(`<h${level}>${renderInline((m[2] || '').trim(), { open: open && i === last - 1 })}</h${level}>`);
      i++;
      continue;
    }

    if (HR_RE.test(line)) {
      out.push('<hr>');
      i++;
      continue;
    }

    if (nest && QUOTE_RE.test(line)) {
      const body = [];
      while (i < n) {
        const l = lines[i];
        if (QUOTE_RE.test(l)) body.push(l.replace(/^ {0,3}> ?/, ''));
        else if (!isBlank(l) && body.length && !isBlank(body[body.length - 1]) && !startsBlock(l, lines[i + 1])) body.push(l);
        else break;
        i++;
      }
      out.push(`<blockquote>${renderBlocks(body, false, depth + 1, open && i >= last)}</blockquote>`);
      continue;
    }

    m = LIST_RE.exec(line);
    if (nest && m && !HR_RE.test(line)) {
      const res = parseList(lines, i, depth, open && last);
      if (res.end > i) {
        out.push(res.html);
        i = res.end;
        continue;
      }
    }

    if (isTableStart(line, lines[i + 1])) {
      const head = splitRow(line);
      const aligns = splitRow(lines[i + 1]).map((c) => {
        const l = c.startsWith(':');
        const r = c.endsWith(':');
        return l && r ? 'c' : r ? 'r' : l ? 'l' : '';
      });
      i += 2;
      const rows = [];
      while (i < n && !isBlank(lines[i]) && lines[i].includes('|') && !fenceOpen(lines[i]) && !QUOTE_RE.test(lines[i])) {
        rows.push(splitRow(lines[i]));
        i++;
      }
      const cell = (tag, txt, k) => `<${tag}${aligns[k] ? ` class="al-${aligns[k]}"` : ''}>${renderInline(txt || '')}</${tag}>`;
      let t = '<div class="md-table"><table><thead><tr>' + head.map((c, k) => cell('th', c, k)).join('') + '</tr></thead>';
      if (rows.length) {
        t += '<tbody>' + rows.map((r) => '<tr>' + head.map((_, k) => cell('td', r[k], k)).join('') + '</tr>').join('') + '</tbody>';
      }
      out.push(t + '</table></div>');
      continue;
    }

    // Paragraph
    const para = [line.trim()];
    i++;
    let heading = false;
    while (i < n) {
      const l = lines[i];
      if (isBlank(l)) break;
      if (SETEXT_H1_RE.test(l)) { heading = true; i++; break; }
      if (startsBlock(l, lines[i + 1])) break;
      if (artifactsOn && depth === 0 && !tight && titleAt(lines, i)) break;
      para.push(l.trim());
      i++;
    }
    const inner = renderInline(para.join('\n'), { open: open && i >= last && !heading });
    if (heading) out.push(`<h1>${inner}</h1>`);
    else out.push(tight ? inner : `<p>${inner}</p>`);
  }
  if (starts) return out;
  return tight ? joinTight(out) : out.join('');
}

function joinTight(parts) {
  // In tight list items, consecutive bare paragraphs are separated by a line break.
  let html = '';
  let prevInline = false;
  for (const p of parts) {
    const isInline = !/^<(?:div|pre|h\d|hr|blockquote|ul|ol|p)\b/.test(p);
    if (isInline && prevInline) html += '<br>';
    html += p;
    prevInline = isInline;
  }
  return html;
}

function parseList(lines, start, depth, openAt = 0) {
  const n = lines.length;
  const first = LIST_RE.exec(lines[start]);
  const ordered = /\d/.test(first[2]);
  const baseIndent = indentWidth(first[1]);
  const startNum = ordered ? parseInt(first[2], 10) : 1;
  const items = [];
  let i = start;
  let loose = false;
  while (i < n) {
    const m = LIST_RE.exec(lines[i]);
    if (!m || /\d/.test(m[2]) !== ordered || indentWidth(m[1]) > baseIndent + 3 || HR_RE.test(lines[i])) break;
    const markerIndent = indentWidth(m[1]);
    const spacing = m[3].length;
    const contentIndent = markerIndent + m[2].length + (spacing >= 1 && spacing <= 4 ? spacing : 1);
    const body = [(spacing > 4 ? ' '.repeat(spacing - 1) : '') + lines[i].slice(m[0].length)];
    i++;
    let blankRun = 0;
    let sawBlankInside = false;
    while (i < n) {
      const l = lines[i];
      if (isBlank(l)) { blankRun++; body.push(''); i++; continue; }
      const w = indentWidth(l);
      const lm = LIST_RE.exec(l);
      if (w >= contentIndent) {
        if (blankRun) sawBlankInside = true;
        blankRun = 0;
        body.push(stripIndent(l, contentIndent));
        i++;
        continue;
      }
      if (lm && indentWidth(lm[1]) > markerIndent && !HR_RE.test(l)) {
        // A nested item indented less than the content column (common in model output).
        if (blankRun) sawBlankInside = true;
        blankRun = 0;
        body.push(stripIndent(l, Math.min(w, contentIndent)));
        i++;
        continue;
      }
      if (blankRun) break;
      if (lm || startsBlock(l, lines[i + 1])) break;
      body.push(l.trim());
      i++;
    }
    while (body.length && isBlank(body[body.length - 1])) body.pop();
    if (sawBlankInside && body.some((b, k) => k > 0 && isBlank(b) && body[k + 1] !== undefined && !LIST_RE.test(body[k + 1]))) loose = true;
    const next = i < n ? LIST_RE.exec(lines[i]) : null;
    if (blankRun && next && /\d/.test(next[2]) === ordered && indentWidth(next[1]) <= baseIndent + 3) loose = true;
    items.push(body);
    if (blankRun && !(next && /\d/.test(next[2]) === ordered)) break;
  }
  const tag = ordered ? 'ol' : 'ul';
  let html = `<${tag}${ordered && startNum !== 1 ? ` start="${startNum}"` : ''}>`;
  items.forEach((body, k) => {
    const more = !!openAt && i >= openAt && k === items.length - 1; // the item the text is still being added to
    const task = /^\[([ xX])\](?:[ \t]+|$)/.exec(body[0]);
    if (task) {
      body[0] = body[0].slice(task[0].length);
      const done = task[1] !== ' ';
      html += `<li class="md-task"><span class="md-check${done ? ' is-done' : ''}" role="img" aria-label="${done ? 'Done' : 'Not done'}">${done ? icon('check', 12) : ''}</span><div class="md-task-body">${renderBlocks(body, !loose, depth + 1, more)}</div></li>`;
    } else {
      html += `<li>${renderBlocks(body, !loose, depth + 1, more)}</li>`;
    }
  });
  return { html: html + `</${tag}>`, end: i };
}

/** The text as the renderer reads it: line ends as "\n", no NUL characters. */
export function normalizeMarkdown(text) {
  const src = String(text ?? '');
  // eslint-disable-next-line no-control-regex
  return /[\r\u0000]/.test(src) ? src.replace(/\r\n?/g, '\n').replace(/\u0000/g, '�') : src;
}

/** Render markdown text to an HTML string that is safe to assign to innerHTML. */
export function renderMarkdown(text, { artifacts = false } = {}) {
  artifactsOn = !!artifacts;
  try {
    return renderBlocks(normalizeMarkdown(text).split('\n'));
  } finally {
    artifactsOn = false;
  }
}

/**
 * renderMarkdown block by block, for a reply that is still being written. src must be normalised
 * (normalizeMarkdown). Returns { blocks: [{ html, start }], settled }: the blocks' HTML in order
 * (joined, it is exactly renderMarkdown(src) unless open is set), each with the offset in src it
 * starts at, and how many leading blocks are settled: whatever is added to the end of src later,
 * their HTML stays the same and the next block still starts where it does now. So a caller can
 * keep the settled blocks and from then on pass only src from the first unsettled block's start.
 *
 * Why that holds: the block parser goes through the lines once, and where a block ends depends
 * only on its own lines, the line after them and the one after that (a table shows in its second
 * line). The last line may still grow; every line before it is final. So a block is settled as
 * soon as the next block has started and both that block's first line and the line after it are
 * final.
 */
export function renderMarkdownBlocks(src, { open = false, artifacts = false } = {}) {
  const lines = src.split('\n');
  const starts = [];
  let htmls;
  artifactsOn = !!artifacts;
  try {
    htmls = renderBlocks(lines, false, 0, open, starts);
  } finally {
    artifactsOn = false;
  }
  const offsets = [0];
  for (let k = 0; k < lines.length; k++) offsets.push(offsets[k] + lines[k].length + 1);
  let settled = 0;
  while (settled + 1 < starts.length && starts[settled + 1] <= lines.length - 3) settled++;
  return { blocks: htmls.map((html, k) => ({ html, start: offsets[starts[k]] })), settled };
}
