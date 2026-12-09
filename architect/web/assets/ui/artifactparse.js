// Artifacts in a reply's text: the same parser as architect/artifacts.py (both are tested against
// tests/fixtures/artifact_cases.json). No DOM in here.
//
// A model makes an artifact by writing a line that says only "Artifact: <title>" and then, at
// once or after one empty line, one fenced code block:
//
//     Artifact: Packing list
//     ```markdown
//     # Packing list
//     ```
//
// Writing it again under the same title in the same chat makes a new version.

export const MAX_TITLE = 120;
const MAX_LANGUAGE = 24;

const TITLE_RE = /^[ \t]{0,3}(?:\*\*|__|#{1,6}[ \t]+)?artifact[ \t]*:[ \t]*(\S.*?)?[ \t]*$/i;
const FENCE_RE = /^ {0,3}(`{3,}|~{3,})[ \t]*([^\s`]*)[^`]*$/;
const BLANK_RE = /^[ \t]*$/;

const KINDS = {
  html: 'html', htm: 'html', xhtml: 'html',
  svg: 'svg',
  markdown: 'markdown', md: 'markdown', mdx: 'markdown',
  '': 'text', text: 'text', txt: 'text', plain: 'text', plaintext: 'text',
};

const EXTENSIONS = {
  html: 'html', htm: 'html', xhtml: 'html', svg: 'svg', markdown: 'md', md: 'md', mdx: 'mdx',
  python: 'py', py: 'py', javascript: 'js', js: 'js', jsx: 'jsx', typescript: 'ts', ts: 'ts',
  tsx: 'tsx', json: 'json', css: 'css', scss: 'scss', bash: 'sh', sh: 'sh', shell: 'sh',
  zsh: 'sh', powershell: 'ps1', ps1: 'ps1', pwsh: 'ps1', batch: 'bat', bat: 'bat', cmd: 'bat',
  c: 'c', cpp: 'cpp', 'c++': 'cpp', csharp: 'cs', cs: 'cs', java: 'java', kotlin: 'kt',
  swift: 'swift', go: 'go', rust: 'rs', rs: 'rs', ruby: 'rb', rb: 'rb', php: 'php', sql: 'sql',
  yaml: 'yaml', yml: 'yaml', toml: 'toml', ini: 'ini', csv: 'csv', tsv: 'tsv', xml: 'xml',
  latex: 'tex', tex: 'tex', r: 'r', lua: 'lua', perl: 'pl', dart: 'dart', mermaid: 'mmd',
  dockerfile: 'Dockerfile', makefile: 'Makefile', diff: 'diff',
};

const LANGUAGE_NAMES = {
  html: 'HTML', htm: 'HTML', xhtml: 'HTML', svg: 'SVG', markdown: 'Markdown', md: 'Markdown', mdx: 'MDX',
  python: 'Python', py: 'Python', javascript: 'JavaScript', js: 'JavaScript', jsx: 'JSX', typescript: 'TypeScript',
  ts: 'TypeScript', tsx: 'TSX', json: 'JSON', css: 'CSS', scss: 'SCSS', bash: 'Shell', sh: 'Shell', shell: 'Shell',
  zsh: 'Shell', powershell: 'PowerShell', ps1: 'PowerShell', pwsh: 'PowerShell', batch: 'Batch', bat: 'Batch',
  cmd: 'Batch', c: 'C', cpp: 'C++', 'c++': 'C++', csharp: 'C#', cs: 'C#', java: 'Java', kotlin: 'Kotlin',
  swift: 'Swift', go: 'Go', rust: 'Rust', rs: 'Rust', ruby: 'Ruby', rb: 'Ruby', php: 'PHP', sql: 'SQL',
  yaml: 'YAML', yml: 'YAML', toml: 'TOML', ini: 'INI', csv: 'CSV', tsv: 'TSV', xml: 'XML', latex: 'LaTeX',
  tex: 'LaTeX', r: 'R', lua: 'Lua', perl: 'Perl', dart: 'Dart', mermaid: 'Mermaid', dockerfile: 'Dockerfile',
  makefile: 'Makefile', diff: 'Diff',
};

/** The title as it is kept: one line, nothing around it, at most MAX_TITLE characters. */
export function cleanTitle(raw) {
  let text = String(raw ?? '').replace(/\s+/g, ' ').trim();
  text = text.replace(/^[*`"“”' \t]+|[*`"“”' \t]+$/g, '');
  if (text.length > 4 && text.startsWith('__') && text.endsWith('__')) text = text.slice(2, -2).trim();
  text = text.replace(/\p{C}/gu, '');
  return Array.from(text).slice(0, MAX_TITLE).join('').trim() || 'Untitled';
}

/** What makes two titles the same artifact. */
export function titleKey(title) {
  return String(title ?? '').normalize('NFKC').replace(/\s+/g, ' ').trim().toLowerCase();
}

function fence(line) {
  const m = FENCE_RE.exec(line);
  if (!m) return null;
  return { char: m[1][0], length: m[1].length, language: m[2].toLowerCase().slice(0, MAX_LANGUAGE) };
}

function closes(line, char, length) {
  const stripped = line.replace(/^[ \t]+|[ \t]+$/g, '');
  const indent = line.length - line.replace(/^ +/, '').length;
  if (indent > 3 || stripped.length < length) return false;
  for (const c of stripped) if (c !== char) return false;
  return true;
}

/** { title, at } when an artifact starts at line i (at: the index of its fence line), else null. */
export function titleAt(lines, i) {
  const m = TITLE_RE.exec(lines[i]);
  if (!m) return null;
  let j = i + 1;
  if (j < lines.length && BLANK_RE.test(lines[j])) j += 1;
  if (j >= lines.length || !fence(lines[j])) return null;
  return { title: cleanTitle(m[1] || ''), at: j };
}

/** { last, closed }: the last line of the fenced block that opens at fenceLine. */
export function blockEnd(lines, fenceLine) {
  const { char, length, language } = fence(lines[fenceLine]);
  const nested = KINDS[language] === 'markdown';
  let inner = null;
  for (let k = fenceLine + 1; k < lines.length; k++) {
    const line = lines[k];
    if (inner) {
      if (closes(line, inner.char, inner.length)) inner = null;
      continue;
    }
    if (closes(line, char, length)) return { last: k, closed: true };
    if (nested) {
      const other = fence(line);
      if (other && other.language) inner = other;
    }
  }
  return { last: lines.length - 1, closed: false };
}

/** The language of the fence at this line ('' when it has none). */
export function fenceLanguage(line) {
  return fence(line)?.language || '';
}

/**
 * The artifacts in a reply's text, in order: [{ title, language, content, start, end, closed }].
 * start/end are offsets into the text with its line ends as "\n". A title line inside an ordinary
 * code block is not one; the last block may be unclosed (the reply is still being written).
 */
export function parseArtifacts(text) {
  if (typeof text !== 'string' || !/artifact/i.test(text)) return [];
  const src = text.replace(/\r\n?/g, '\n');
  const lines = src.split('\n');
  const offsets = [0];
  for (const line of lines) offsets.push(offsets[offsets.length - 1] + line.length + 1);
  const found = [];
  let i = 0;
  while (i < lines.length) {
    const head = titleAt(lines, i);
    if (head) {
      const { last, closed } = blockEnd(lines, head.at);
      const body = closed ? lines.slice(head.at + 1, last) : lines.slice(head.at + 1, last + 1);
      found.push({
        title: head.title, language: fenceLanguage(lines[head.at]), content: body.join('\n'),
        start: offsets[i], end: offsets[last] + lines[last].length, closed,
      });
      i = last + 1;
      continue;
    }
    if (fence(lines[i])) {
      i = blockEnd(lines, i).last + 1;
      continue;
    }
    i += 1;
  }
  return found;
}

/** 'html' | 'svg' | 'markdown' | 'text' | 'code': how an artifact is shown. */
export function kindOf(language, content = '') {
  const lang = String(language || '').trim().toLowerCase();
  const kind = KINDS[lang];
  if (kind === 'html' || kind === 'svg' || kind === 'markdown') return kind;
  const head = String(content || '').slice(0, 400).trimStart().toLowerCase();
  if (['', 'text', 'txt', 'plain', 'plaintext', 'xml'].includes(lang)) {
    if (head.startsWith('<!doctype html') || head.startsWith('<html')) return 'html';
    if (head.startsWith('<svg') || (head.startsWith('<?xml') && head.includes('<svg'))) return 'svg';
  }
  return kind || 'code';
}

/** The file ending of a downloaded artifact (without the dot). */
export function extensionOf(language, kind = '') {
  if (kind === 'html' || kind === 'svg') return kind;
  if (kind === 'markdown') return 'md';
  return EXTENSIONS[String(language || '').trim().toLowerCase()] || 'txt';
}

/** A safe file name for a download. */
export function fileName(title, language, kind = '') {
  const ext = extensionOf(language, kind);
  let base = Array.from(cleanTitle(title)).map((ch) => ('<>:"/\\|?*'.includes(ch) || ch.codePointAt(0) < 32 ? '-' : ch)).join('');
  base = base.replace(/\s+/g, ' ').replace(/^[ .]+|[ .]+$/g, '');
  base = Array.from(base).slice(0, 80).join('').replace(/^[ .]+|[ .]+$/g, '') || 'artifact';
  if (/^(con|prn|aux|nul|com[1-9]|lpt[1-9])$/i.test(base)) base = `${base}-artifact`;
  if (/^[A-Z]/.test(ext)) return base.toLowerCase() === ext.toLowerCase() ? base : `${base}.${ext}`;
  return base.toLowerCase().endsWith(`.${ext.toLowerCase()}`) ? base : `${base}.${ext}`;
}

/** What the card says under the title: "HTML · 120 lines". */
export function describeArtifact({ kind, language, content = '', lines = null }) {
  const lang = String(language || '').toLowerCase();
  const name = LANGUAGE_NAMES[lang] || (kind === 'html' ? 'HTML' : kind === 'svg' ? 'SVG' : kind === 'markdown' ? 'Markdown'
    : kind === 'text' || !lang ? 'Text' : lang);
  const n = lines ?? (content ? content.split('\n').length : 0);
  return n ? `${name} · ${n === 1 ? '1 line' : `${n.toLocaleString('en-US')} lines`}` : name;
}

/** What kind of thing it is, in a word, for the card's icon: 'page' | 'image' | 'doc' | 'code'. */
export function artifactIcon(kind) {
  return kind === 'html' ? 'page' : kind === 'svg' ? 'image' : kind === 'markdown' || kind === 'text' ? 'doc' : 'code';
}
