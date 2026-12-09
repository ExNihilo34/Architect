"""Artifacts: things a reply made that stand on their own (a page, a document, a program, a
drawing), kept with their versions so they can be looked at beside the chat, downloaded, and
found again in a project's library.

How a model makes one (it needs no tool calling, so every model can, and a client that knows
nothing about artifacts simply shows a titled code block)::

    Artifact: Packing list
    ```markdown
    # Packing list
    ...
    ```

A line that says only ``Artifact: <title>``, then, with at most one empty line in between, one
fenced code block. Writing an artifact again under the same title in the same chat makes a new
version of it. ``parse`` finds them in a reply's text; the web app has the same parser
(``web/assets/ui/artifactparse.js``) and both are tested against
``tests/data/artifact_cases.json``.

Nothing in an artifact is ever trusted: its text is the model's. The gateway serves the preview
of one as a sandboxed document that may run its own scripts but can load nothing and reach
nothing (``architect.gateway.server``).

Dependency rule: this module imports only the standard library, ``architect.schema`` and
``architect.config`` (for the atomic write).
"""

from __future__ import annotations

import logging
import re
import secrets
import threading
import unicodedata
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

from architect.config import read_json, write_json_atomic
from architect.schema import NotFound, UserError

log = logging.getLogger(__name__)

__all__ = [
    "ArtifactStore", "Found", "GUIDE", "MAX_ARTIFACT_CHARS", "MAX_PER_MESSAGE", "MAX_TITLE", "MAX_VERSIONS",
    "MSG_ARTIFACT_GONE", "MSG_VERSION_GONE", "extension", "file_name", "kind_of", "parse", "shorten_old",
    "title_key", "view_document",
]

MAX_TITLE = 120  # characters of an artifact's title
MAX_ARTIFACT_CHARS = 1_000_000  # one version; a longer one is kept in the chat only
MAX_VERSIONS = 40  # per artifact; then the oldest go
MAX_PER_MESSAGE = 12  # artifacts one reply can make
MAX_LANGUAGE = 24

MSG_ARTIFACT_GONE = "That artifact doesn't exist any more."
MSG_VERSION_GONE = "That version of the artifact doesn't exist any more."
MSG_SAVE_FAILED = "Architect couldn't save the artifact. Is the disk full?"

# What a model is told (see architect.toolkit: it goes into the system message of every reply while
# Settings.artifacts is on). Short on purpose: it is paid for in every request.
GUIDE = (
    "Artifacts. When the user asks for something that stands on its own and is worth keeping (a document, "
    "a web page, an app, a program or script, a drawing, a plan), write it as an artifact: a line that says only "
    "\"Artifact: \" and a short title, then the whole thing in ONE fenced code block with its language "
    "(html, svg, markdown, python and so on). Architect shows it in a panel beside the chat, with a live preview "
    "for html and svg. A web page or app is one self-contained html file with its CSS and JavaScript inside; "
    "it cannot load anything from the internet. To change an artifact, write it again in full under the same "
    "title: Architect keeps every version. Say a sentence or two about it outside the block and do not repeat "
    "its content there. Short snippets, explanations and ordinary answers stay in the chat as usual."
)

_ID_RE = re.compile(r"[a-f0-9]{8,32}")
_TITLE_RE = re.compile(r"^[ \t]{0,3}(?:\*\*|__|#{1,6}[ \t]+)?artifact[ \t]*:[ \t]*(\S.*?)?[ \t]*$", re.IGNORECASE)
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*([^\s`]*)[^`]*$")
_BLANK_RE = re.compile(r"^[ \t]*$")
_SPACE_RE = re.compile(r"\s+")
_TITLE_EDGE = "*`\"“”' \t"  # what may stand around a title and is not part of it

_KINDS = {
    "html": "html", "htm": "html", "xhtml": "html",
    "svg": "svg",
    "markdown": "markdown", "md": "markdown", "mdx": "markdown",
    "": "text", "text": "text", "txt": "text", "plain": "text", "plaintext": "text",
}
_EXTENSIONS = {
    "html": "html", "htm": "html", "xhtml": "html", "svg": "svg", "markdown": "md", "md": "md", "mdx": "mdx",
    "python": "py", "py": "py", "javascript": "js", "js": "js", "jsx": "jsx", "typescript": "ts", "ts": "ts",
    "tsx": "tsx", "json": "json", "css": "css", "scss": "scss", "bash": "sh", "sh": "sh", "shell": "sh",
    "zsh": "sh", "powershell": "ps1", "ps1": "ps1", "pwsh": "ps1", "batch": "bat", "bat": "bat", "cmd": "bat",
    "c": "c", "cpp": "cpp", "c++": "cpp", "csharp": "cs", "cs": "cs", "java": "java", "kotlin": "kt",
    "swift": "swift", "go": "go", "rust": "rs", "rs": "rs", "ruby": "rb", "rb": "rb", "php": "php", "sql": "sql",
    "yaml": "yaml", "yml": "yaml", "toml": "toml", "ini": "ini", "csv": "csv", "tsv": "tsv", "xml": "xml",
    "latex": "tex", "tex": "tex", "r": "r", "lua": "lua", "perl": "pl", "dart": "dart", "mermaid": "mmd",
    "dockerfile": "Dockerfile", "makefile": "Makefile", "diff": "diff",
}
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


class Found(NamedTuple):
    """One artifact in a reply's text. ``start`` and ``end`` are offsets into the text ``parse``
    was given (with line ends as ``\\n``): the title line up to and including the closing fence
    line, without the line break after it. ``closed``: the block has its closing fence."""

    title: str
    language: str
    content: str
    start: int
    end: int
    closed: bool


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def clean_title(raw: str) -> str:
    """The title as it is kept: on one line, without the emphasis marks, quotes or backticks
    around it, at most MAX_TITLE characters. Empty: "Untitled"."""
    text = _SPACE_RE.sub(" ", raw or "").strip()
    text = text.strip(_TITLE_EDGE)
    if len(text) > 4 and text.startswith("__") and text.endswith("__"):
        text = text[2:-2].strip()
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C")
    return text[:MAX_TITLE].strip() or "Untitled"


def title_key(title: str) -> str:
    """What makes two titles the same artifact: letter case, accents' form and spacing don't."""
    return _SPACE_RE.sub(" ", unicodedata.normalize("NFKC", title or "")).strip().casefold()


def _fence(line: str) -> tuple[str, int, str] | None:
    """(fence character, its length, the language) when ``line`` opens a fenced block."""
    m = _FENCE_RE.match(line)
    if m is None:
        return None
    run = m.group(1)
    return run[0], len(run), m.group(2).lower()[:MAX_LANGUAGE]


def _closes(line: str, char: str, length: int) -> bool:
    stripped = line.strip(" \t")
    indent = len(line) - len(line.lstrip(" "))
    return indent <= 3 and len(stripped) >= length and stripped == char * len(stripped)


def title_at(lines: Sequence[str], i: int) -> tuple[str, int] | None:
    """(title, index of the fence line) when an artifact starts at line ``i``: the title line,
    then the opening fence at once or after one empty line."""
    m = _TITLE_RE.match(lines[i])
    if m is None:
        return None
    j = i + 1
    if j < len(lines) and _BLANK_RE.match(lines[j]):
        j += 1
    if j >= len(lines) or _fence(lines[j]) is None:
        return None
    return clean_title(m.group(1) or ""), j


def block_end(lines: Sequence[str], fence_line: int) -> tuple[int, bool]:
    """(index of the last line of the fenced block that opens at ``fence_line``, whether it is
    closed). A Markdown document may hold code blocks of its own: inside one, a fence with a
    language opens an inner block and the next bare fence closes that one, not the document."""
    opened = _fence(lines[fence_line])
    assert opened is not None
    char, length, language = opened
    nested = _KINDS.get(language) == "markdown"
    inner: tuple[str, int] | None = None
    for k in range(fence_line + 1, len(lines)):
        line = lines[k]
        if inner is not None:
            if _closes(line, inner[0], inner[1]):
                inner = None
            continue
        if _closes(line, char, length):
            return k, True
        if nested:
            other = _fence(line)
            if other is not None and other[2]:
                inner = (other[0], other[1])
    return len(lines) - 1, False


def parse(text: str) -> list[Found]:
    """The artifacts in a reply's text, in order. A title line inside an ordinary code block is
    not one. The last block may be unclosed (the reply is still being written, or was cut)."""
    if not isinstance(text, str) or "rtifact" not in text and "RTIFACT" not in text:
        return []
    src = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = src.split("\n")
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line) + 1)
    found: list[Found] = []
    i = 0
    while i < len(lines):
        head = title_at(lines, i)
        if head is not None:
            title, at = head
            last, closed = block_end(lines, at)
            opened = _fence(lines[at])
            assert opened is not None
            body = lines[at + 1:last] if closed else lines[at + 1:last + 1]
            found.append(Found(title, opened[2], "\n".join(body), offsets[i], offsets[last] + len(lines[last]), closed))
            i = last + 1
            continue
        if _fence(lines[i]) is not None:  # an ordinary code block: nothing in it counts
            last, _closed = block_end(lines, i)
            i = last + 1
            continue
        i += 1
    return found


def kind_of(language: str, content: str = "") -> str:
    """"html" | "svg" | "markdown" | "text" | "code": how an artifact is shown. A block without
    a telling language is looked at: a page that starts like one is one."""
    lang = (language or "").strip().lower()
    kind = _KINDS.get(lang)
    if kind in ("html", "svg", "markdown"):
        return kind
    head = (content or "")[:400].lstrip().lower()
    if lang in ("", "text", "txt", "plain", "plaintext", "xml"):
        if head.startswith(("<!doctype html", "<html")):
            return "html"
        if head.startswith("<svg") or (head.startswith("<?xml") and "<svg" in head):
            return "svg"
    return kind or "code"


def extension(language: str, kind: str = "") -> str:
    """The file ending a downloaded artifact gets (without the dot)."""
    lang = (language or "").strip().lower()
    if kind in ("html", "svg"):
        return kind
    if kind == "markdown":
        return "md"
    return _EXTENSIONS.get(lang, "txt")


def file_name(title: str, language: str, kind: str = "") -> str:
    """A safe file name for a download: the title with what a file system can't take replaced."""
    ext = extension(language, kind)
    base = "".join("-" if ch in '<>:"/\\|?*' or ord(ch) < 32 else ch for ch in clean_title(title))
    base = _SPACE_RE.sub(" ", base).strip(" .")[:80].strip(" .") or "artifact"
    if base.casefold() in _RESERVED:
        base = f"{base}-artifact"
    if "." not in ext and ext[:1].isupper():  # Dockerfile, Makefile
        return base if base.casefold() == ext.casefold() else f"{base}.{ext}"
    return base if base.casefold().endswith("." + ext.casefold()) else f"{base}.{ext}"


def shorten_old(text: str, newer: Iterable[str]) -> str:
    """``text`` (an earlier reply) with every artifact whose title key is in ``newer`` replaced
    by one line: the chat holds a newer version further down, so the model need not read the old
    one again. Everything else stays as it is."""
    keys = set(newer)
    if not keys:
        return text
    found = [f for f in parse(text) if f.closed and title_key(f.title) in keys]
    if not found:
        return text
    src = text.replace("\r\n", "\n").replace("\r", "\n")
    out, at = [], 0
    for f in found:
        out.append(src[at:f.start])
        out.append(f"[An earlier version of the artifact \"{f.title}\" was here. The newest version is further down.]")
        at = f.end
    out.append(src[at:])
    return "".join(out)


# ---------------------------------------------------------------------------
# The preview
# ---------------------------------------------------------------------------

# A sandboxed document has no storage of its own, and a page that touches localStorage would
# stop with an error at its first line. This stands in: the same calls, kept in memory while the
# preview is open. It goes into every previewed page before the page's own scripts.
STORAGE_SHIM = (
    "<script>(function(){function S(){var d={};return{getItem:function(k){k=String(k);"
    "return Object.prototype.hasOwnProperty.call(d,k)?d[k]:null},setItem:function(k,v){d[String(k)]=String(v)},"
    "removeItem:function(k){delete d[String(k)]},clear:function(){d={}},key:function(i){"
    "return Object.keys(d)[i]||null},get length(){return Object.keys(d).length}}}"
    "['localStorage','sessionStorage'].forEach(function(n){try{window[n].getItem('x')}catch(e){"
    "try{Object.defineProperty(window,n,{value:S(),configurable:true})}catch(_){}}})})();</script>"
)
_HEAD_RE = re.compile(r"<head(?:\s[^>]*)?>", re.IGNORECASE)
_HTML_RE = re.compile(r"<html(?:\s[^>]*)?>", re.IGNORECASE)
_DOCTYPE_RE = re.compile(r"<!doctype[^>]*>", re.IGNORECASE)
_SVG_PAGE = (
    "<!doctype html><html><head><meta charset=\"utf-8\"><style>html,body{{margin:0;height:100%}}"
    "body{{display:flex;align-items:center;justify-content:center;background:#fff}}"
    "svg{{max-width:100%;max-height:100vh;height:auto}}</style></head><body>{svg}</body></html>"
)


def view_document(kind: str, content: str) -> str | None:
    """The HTML document that shows an artifact live, or None for a kind that has no live
    preview (those are drawn by the app itself, as text). The gateway serves it with a policy
    that lets it run its own scripts and nothing else."""
    if kind == "html":
        for pattern in (_HEAD_RE, _HTML_RE, _DOCTYPE_RE):
            m = pattern.search(content[:4000])
            if m is not None:
                return content[:m.end()] + STORAGE_SHIM + content[m.end():]
        return STORAGE_SHIM + content
    if kind == "svg":
        start = content.find("<svg")
        if start < 0:
            start = content.lower().find("<svg")
        return _SVG_PAGE.format(svg=content[start:] if start >= 0 else content)
    return None


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and _ID_RE.fullmatch(value) is not None


def _str(value: Any, limit: int, default: str = "") -> str:
    return value[:limit] if isinstance(value, str) else default


def _clean_version(raw: Any) -> dict | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("content"), str):
        return None
    n = raw.get("n")
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        return None
    out = {"n": n, "content": raw["content"][:MAX_ARTIFACT_CHARS], "createdAt": _str(raw.get("createdAt"), 40)}
    for key, limit in (("messageId", 40), ("modelName", 200), ("by", 64)):
        if isinstance(raw.get(key), str) and raw[key]:
            out[key] = raw[key][:limit]
    return out


def _clean_artifact(raw: Any, artifact_id: str) -> dict | None:
    if not isinstance(raw, dict) or not _valid_id(raw.get("chatId")):
        return None
    versions = [v for v in (_clean_version(x) for x in raw.get("versions") or ()) if v is not None]
    versions.sort(key=lambda v: v["n"])
    seen: set[int] = set()
    versions = [v for v in versions if not (v["n"] in seen or seen.add(v["n"]))]
    if not versions:
        return None
    language = _str(raw.get("language"), MAX_LANGUAGE).lower()
    return {
        "id": artifact_id, "chatId": raw["chatId"], "title": clean_title(_str(raw.get("title"), MAX_TITLE * 2)),
        "language": language, "kind": kind_of(language, versions[-1]["content"]),
        "createdAt": _str(raw.get("createdAt"), 40) or versions[0]["createdAt"],
        "updatedAt": _str(raw.get("updatedAt"), 40) or versions[-1]["createdAt"],
        "versions": versions[-MAX_VERSIONS:],
    }


def _summary(artifact: dict) -> dict:
    """An artifact without the text of its versions."""
    latest = artifact["versions"][-1]
    return {
        "id": artifact["id"], "chatId": artifact["chatId"], "title": artifact["title"],
        "kind": artifact["kind"], "language": artifact["language"],
        "createdAt": artifact["createdAt"], "updatedAt": artifact["updatedAt"],
        "version": latest["n"], "versions": len(artifact["versions"]), "chars": len(latest["content"]),
        "lines": latest["content"].count("\n") + 1 if latest["content"] else 0,
    }


class ArtifactStore:
    """Every artifact, one JSON file each under ``root`` (``<id>.json``), with all its versions.

    What is kept in memory is the list without the texts; a text is read from its file when it
    is asked for. Safe to call from worker threads (one lock)."""

    def __init__(self, root: Path):
        self._root = Path(root)
        self._lock = threading.RLock()
        self._index: dict[str, dict] = {}  # id -> summary
        self._by_chat: dict[str, dict[str, str]] = {}  # chat id -> {title key: artifact id}
        self._load_all()

    # -- files ---------------------------------------------------------------------------------

    def _path(self, artifact_id: str) -> Path:
        return self._root / f"{artifact_id}.json"

    def _load_all(self) -> None:
        try:
            self._root.mkdir(parents=True, exist_ok=True)
            names = sorted(p for p in self._root.iterdir() if p.suffix == ".json")
        except OSError as exc:
            log.warning("Reading the artifacts folder failed: %s", exc.strerror or type(exc).__name__)
            return
        for path in names:
            if not _valid_id(path.stem):
                continue
            artifact = self._read(path.stem)
            if artifact is not None:
                self._remember(artifact)

    def _read(self, artifact_id: str) -> dict | None:
        try:
            raw = read_json(self._path(artifact_id))
        except (OSError, ValueError):
            return None
        return _clean_artifact(raw, artifact_id)

    def _remember(self, artifact: dict) -> None:
        self._index[artifact["id"]] = _summary(artifact)
        self._by_chat.setdefault(artifact["chatId"], {})[title_key(artifact["title"])] = artifact["id"]

    def _forget(self, artifact_id: str) -> None:
        summary = self._index.pop(artifact_id, None)
        if summary is None:
            return
        titles = self._by_chat.get(summary["chatId"])
        if titles is not None:
            for key in [k for k, v in titles.items() if v == artifact_id]:
                del titles[key]
            if not titles:
                del self._by_chat[summary["chatId"]]

    def _save(self, artifact: dict) -> None:
        try:
            self._root.mkdir(parents=True, exist_ok=True)
            write_json_atomic(self._path(artifact["id"]), artifact)
        except OSError as exc:
            log.warning("Saving an artifact failed: %s", exc.strerror or type(exc).__name__)
            raise UserError(MSG_SAVE_FAILED, 507) from exc

    # -- reading -------------------------------------------------------------------------------

    def list(self, chat_ids: Iterable[str] | None = None) -> list[dict]:
        """Summaries, newest change first. ``chat_ids``: only the artifacts of those chats."""
        with self._lock:
            if chat_ids is None:
                found = list(self._index.values())
            else:
                wanted = set(chat_ids)
                found = [s for s in self._index.values() if s["chatId"] in wanted]
            return [dict(s) for s in sorted(found, key=lambda s: (s["updatedAt"], s["id"]), reverse=True)]

    def summary(self, artifact_id: str) -> dict:
        with self._lock:
            found = self._index.get(artifact_id) if _valid_id(artifact_id) else None
            if found is None:
                raise NotFound(MSG_ARTIFACT_GONE)
            return dict(found)

    def get(self, artifact_id: str) -> dict:
        """The artifact with every version and its text."""
        with self._lock:
            if not _valid_id(artifact_id) or artifact_id not in self._index:
                raise NotFound(MSG_ARTIFACT_GONE)
            artifact = self._read(artifact_id)
            if artifact is None:
                raise NotFound(MSG_ARTIFACT_GONE)
            return artifact

    def version(self, artifact_id: str, n: int | None = None) -> tuple[dict, dict]:
        """(the artifact's summary, one version with its text); ``n`` None: the newest."""
        artifact = self.get(artifact_id)
        versions = artifact["versions"]
        if n is None:
            return _summary(artifact), versions[-1]
        for version in versions:
            if version["n"] == n:
                return _summary(artifact), version
        raise NotFound(MSG_VERSION_GONE)

    def titles(self, chat_id: str) -> dict[str, str]:
        """{title key: artifact id} of a chat."""
        with self._lock:
            return dict(self._by_chat.get(chat_id) or {})

    # -- writing -------------------------------------------------------------------------------

    def record(self, chat_id: str, message_id: str, found: Sequence[Found], *, model_name: str = "",
               by: str = "") -> list[dict]:
        """Keep the artifacts of one reply. Each becomes version 1 of a new artifact, or the next
        version of the chat's artifact with the same title; text that is the same as the newest
        version makes no new one. Returns one reference per artifact, in the reply's order:
        ``{id, version, title, kind, language}``. One that can't be kept (too long, the disk is
        full) is left out: the reply's text still has it."""
        refs: list[dict] = []
        if not _valid_id(chat_id):
            return refs
        with self._lock:
            for item in list(found)[:MAX_PER_MESSAGE]:
                if not item.content.strip() or len(item.content) > MAX_ARTIFACT_CHARS:
                    continue
                try:
                    refs.append(self._record_one(chat_id, message_id, item, model_name, by))
                except UserError:
                    continue
        return refs

    def seal(self, chat_id: str, message_id: str, text: str, *, model_name: str = "",
             ended_well: bool = True) -> list[dict]:
        """Keep the artifacts in the text of a reply that has ended. Returns their references,
        each with ``at``: its place among the artifacts of the text (``parse``). Half an artifact
        of a reply that was stopped or failed stays in the text only."""
        refs: list[dict] = []
        for at, item in enumerate(parse(text)):
            if not item.closed and not ended_well:
                continue
            for ref in self.record(chat_id, message_id, [item], model_name=model_name):
                refs.append({**ref, "at": at})
        return refs

    def _record_one(self, chat_id: str, message_id: str, item: Found, model_name: str, by: str) -> dict:
        now = now_iso()
        title = clean_title(item.title)
        key = title_key(title)
        artifact_id = (self._by_chat.get(chat_id) or {}).get(key)
        artifact = self._read(artifact_id) if artifact_id else None
        if artifact is None:
            artifact = {"id": secrets.token_hex(8), "chatId": chat_id, "title": title, "language": item.language,
                        "kind": kind_of(item.language, item.content), "createdAt": now, "updatedAt": now,
                        "versions": []}
        versions = artifact["versions"]
        if versions and versions[-1]["content"] == item.content:
            latest = versions[-1]
        else:
            latest = {"n": versions[-1]["n"] + 1 if versions else 1, "content": item.content, "createdAt": now}
            for field, value in (("messageId", message_id), ("modelName", model_name), ("by", by)):
                if value:
                    latest[field] = value[:200]
            versions.append(latest)
            del versions[:-MAX_VERSIONS]
            if item.language:
                artifact["language"] = item.language
            artifact["kind"] = kind_of(artifact["language"], item.content)
            artifact["title"] = title
            artifact["updatedAt"] = now
            self._save(artifact)
            self._remember(artifact)
        return {"id": artifact["id"], "version": latest["n"], "title": artifact["title"],
                "kind": artifact["kind"], "language": artifact["language"]}

    def add_version(self, artifact_id: str, content: str, *, by: str = "pc") -> dict:
        """A version the person wrote themselves (edited in the panel). Returns the summary."""
        if not isinstance(content, str) or not content.strip():
            raise UserError("An artifact can't be empty.", 400)
        if len(content) > MAX_ARTIFACT_CHARS:
            raise UserError("That is too long for an artifact.", 413)
        with self._lock:
            artifact = self.get(artifact_id)
            versions = artifact["versions"]
            if versions[-1]["content"] != content:
                now = now_iso()
                versions.append({"n": versions[-1]["n"] + 1, "content": content, "createdAt": now, "by": by[:64] or "pc"})
                del versions[:-MAX_VERSIONS]
                artifact["kind"] = kind_of(artifact["language"], content)
                artifact["updatedAt"] = now
                self._save(artifact)
                self._remember(artifact)
            return _summary(artifact)

    def rename(self, artifact_id: str, title: str) -> dict:
        with self._lock:
            artifact = self.get(artifact_id)
            new = clean_title(title if isinstance(title, str) else "")
            taken = (self._by_chat.get(artifact["chatId"]) or {}).get(title_key(new))
            if taken and taken != artifact_id:
                raise UserError("Another artifact in this chat already has that title.", 409)
            artifact["title"] = new
            artifact["updatedAt"] = now_iso()
            self._save(artifact)
            self._forget(artifact_id)
            self._remember(artifact)
            return _summary(artifact)

    def delete(self, artifact_id: str) -> None:
        with self._lock:
            if not _valid_id(artifact_id) or artifact_id not in self._index:
                raise NotFound(MSG_ARTIFACT_GONE)
            self._forget(artifact_id)
            try:
                self._path(artifact_id).unlink(missing_ok=True)
            except OSError as exc:
                log.warning("Deleting an artifact failed: %s", exc.strerror or type(exc).__name__)

    def delete_for_chat(self, chat_id: str) -> None:
        """The chat was deleted: its artifacts go with it."""
        with self._lock:
            for artifact_id in list((self._by_chat.get(chat_id) or {}).values()):
                try:
                    self.delete(artifact_id)
                except NotFound:
                    pass
