"""Memory: what Architect remembers from one conversation to the next.

Two kinds, kept the same way:

* **Architect's memory** (scope ``"app"``): about the person and how they like things done. It is
  read before every reply in every chat, whatever model is loaded.
* **A project's memory** (scope = the project's id): what the project's chats and threads found
  out and decided. Every chat and thread of that project reads it, whatever model is loaded.

A memory is a folder of notes, one Markdown file per subject (``<id>.md``, with a ``name`` and a
one-line ``description`` in its front matter and one fact per line), and an index, ``MEMORY.md``,
that lists them. Architect writes the index again after every change, so the folder can be read
with any editor. Nothing here belongs to a model: the notes are plain text on the PC.

Architect updates its memory by itself (``architect.memkeeper``) and the person can read, change and
delete every note (Settings → Memory, a project's Memory tab).

Dependency rule: this module imports only the standard library, ``architect.schema`` and
``architect.config``.
"""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import threading
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from architect.schema import NotFound, UserError

log = logging.getLogger(__name__)

__all__ = [
    "APP", "MAX_FACT_CHARS", "MAX_NOTES", "MAX_NOTE_CHARS", "MAX_NOTE_NAME", "MemoryStore", "MSG_NOTE_GONE",
    "clean_fact", "note_id",
]

APP = "app"  # the scope of Architect's own memory
MAX_NOTES = 100  # per memory
MAX_NOTE_NAME = 60  # characters
MAX_NOTE_DESCRIPTION = 160
MAX_NOTE_CHARS = 6_000  # one note's text
MAX_FACT_CHARS = 400  # one remembered line
TIDY_CHARS = 3_000  # a note longer than this is due for tidying (architect.memkeeper)
INDEX_NAME = "MEMORY.md"

MSG_NOTE_GONE = "That note isn't in the memory any more."
MSG_MEMORY_FULL = f"The memory holds {MAX_NOTES} notes, which is the most it can. Delete one first."
MSG_NOTE_NAME = "Give the note a name."
MSG_NOTE_LONG = f"A note can be {MAX_NOTE_CHARS:,} characters at most."
MSG_SAVE_FAILED = "Architect couldn't save its memory. Is the disk full?"

_SCOPE_RE = re.compile(r"app|[a-f0-9]{8,32}")
_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")
_SPACE_RE = re.compile(r"\s+")
_WORD_RE = re.compile(r"[^\W_]{3,}", re.UNICODE)
_BULLET_RE = re.compile(r"^[ \t]*(?:[-*•]|\d{1,3}[.)])[ \t]+")
_FRONT_RE = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.DOTALL)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _one_line(text: Any, limit: int) -> str:
    if not isinstance(text, str):
        return ""
    text = "".join(ch for ch in text if ch in "\n\t " or unicodedata.category(ch)[0] != "C")
    return _SPACE_RE.sub(" ", text).strip()[:limit].strip()


def clean_fact(text: Any) -> str:
    """One remembered line: on one line, without a bullet in front, at most MAX_FACT_CHARS."""
    line = _one_line(text, MAX_FACT_CHARS * 2)
    line = _BULLET_RE.sub("", line).strip()
    return line[:MAX_FACT_CHARS].strip()


def note_id(name: str) -> str:
    """The file name (without ``.md``) a note with this name gets: its letters and digits in
    lower case with hyphens between the words. A name without any (another script) gives
    "note"."""
    plain = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:40].strip("-")
    return slug or "note"


def _key(text: str) -> str:
    """What makes two facts the same: letter case, spacing and the full stop at the end don't."""
    return re.sub(r"[\s.!;,:]+$", "", _SPACE_RE.sub(" ", unicodedata.normalize("NFKC", text)).strip()).casefold()


def _words(text: str) -> set[str]:
    return {w.casefold() for w in _WORD_RE.findall(text or "")}


def _parse(raw: str, note: str) -> dict:
    """A note file's text as ``{id, name, description, updatedAt, text}``. A file without front
    matter (written by hand) is all text and takes its name from the file."""
    raw = raw.replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿")
    fields: dict[str, str] = {}
    body = raw
    m = _FRONT_RE.match(raw)
    if m is not None:
        body = raw[m.end():]
        for line in m.group(1).split("\n"):
            key, sep, value = line.partition(":")
            if sep and key.strip().lower() in ("name", "description", "updated"):
                fields[key.strip().lower()] = value.strip()
    name = _one_line(fields.get("name"), MAX_NOTE_NAME) or note.replace("-", " ").capitalize()
    return {"id": note, "name": name, "description": _one_line(fields.get("description"), MAX_NOTE_DESCRIPTION),
            "updatedAt": _one_line(fields.get("updated"), 40), "text": body.strip("\n")[:MAX_NOTE_CHARS]}


def _render(note: dict) -> str:
    return (f"---\nname: {note['name']}\ndescription: {note['description']}\nupdated: {note['updatedAt']}\n---\n"
            f"{note['text'].strip()}\n")


def _describe(text: str) -> str:
    """A description for a note that has none: its first line, shortened."""
    for line in text.split("\n"):
        line = clean_fact(line)
        if line:
            return line[:MAX_NOTE_DESCRIPTION - 1].rstrip() + ("…" if len(line) >= MAX_NOTE_DESCRIPTION else "")
    return ""


def _view(note: dict, *, text: bool) -> dict:
    out = {"id": note["id"], "name": note["name"], "description": note["description"] or _describe(note["text"]),
           "updatedAt": note["updatedAt"], "chars": len(note["text"]),
           "facts": sum(1 for line in note["text"].split("\n") if line.strip())}
    if text:
        out["text"] = note["text"]
    return out


class MemoryStore:
    """Every memory under ``root``: ``root/app/`` and ``root/projects/<projectId>/``.

    Safe to call from worker threads (one lock). Notes are small and few, so a memory is read
    from its folder when it is asked for and nothing is cached: a note changed with an editor
    is seen at once."""

    def __init__(self, root: Path):
        self._root = Path(root)
        self._lock = threading.RLock()
        self._versions: dict[str, int] = {}

    # -- files ---------------------------------------------------------------------------------

    def folder(self, scope: str) -> Path:
        """Where a memory's notes are (it may not exist yet)."""
        if not isinstance(scope, str) or _SCOPE_RE.fullmatch(scope) is None:
            raise NotFound("That memory doesn't exist.")
        return self._root / "app" if scope == APP else self._root / "projects" / scope

    def version(self, scope: str) -> int:
        """A number that changes with every change Architect makes to this memory."""
        return self._versions.get(scope, 0)

    def _load(self, scope: str) -> list[dict]:
        folder = self.folder(scope)
        notes: list[dict] = []
        try:
            paths = sorted(p for p in folder.iterdir() if p.suffix == ".md" and p.name != INDEX_NAME)
        except OSError:
            return notes
        for path in paths:
            if _ID_RE.fullmatch(path.stem) is None:
                continue
            try:
                raw = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            note = _parse(raw, path.stem)
            if not note["updatedAt"]:
                try:
                    stamp = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
                    note["updatedAt"] = stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")
                except OSError:
                    note["updatedAt"] = ""
            notes.append(note)
            if len(notes) >= MAX_NOTES:
                break
        return notes

    def _write(self, scope: str, note: dict) -> None:
        folder = self.folder(scope)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{note['id']}.md"
            tmp = folder / f".{note['id']}.tmp"
            tmp.write_text(_render(note), encoding="utf-8", newline="\n")
            os.replace(tmp, path)
        except OSError as exc:
            log.warning("Saving a memory note failed: %s", exc.strerror or type(exc).__name__)
            raise UserError(MSG_SAVE_FAILED, 507) from exc

    def _changed(self, scope: str) -> None:
        """After any change: the index file is written again."""
        self._versions[scope] = self._versions.get(scope, 0) + 1
        folder = self.folder(scope)
        notes = self._load(scope)
        title = "Architect's memory" if scope == APP else "Project memory"
        lines = [f"# {title}", "",
                 "Architect keeps these notes by itself and reads them before it answers. One file per subject;",
                 "this list is written again after every change. You can edit or delete any of them.", ""]
        for note in sorted(notes, key=lambda n: n["name"].casefold()):
            about = note["description"] or _describe(note["text"])
            lines.append(f"- [{note['name']}]({note['id']}.md)" + (f": {about}" if about else ""))
        if not notes:
            lines.append("(Nothing yet.)")
        try:
            if notes or folder.exists():
                folder.mkdir(parents=True, exist_ok=True)
                (folder / INDEX_NAME).write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        except OSError as exc:
            log.debug("Writing a memory index failed: %s", exc.strerror or type(exc).__name__)

    # -- reading -------------------------------------------------------------------------------

    def notes(self, scope: str) -> list[dict]:
        """The notes without their text, by name."""
        with self._lock:
            return [_view(n, text=False) for n in sorted(self._load(scope), key=lambda n: n["name"].casefold())]

    def read(self, scope: str, note: str) -> dict:
        with self._lock:
            return _view(self._find(scope, note), text=True)

    def _find(self, scope: str, note: str) -> dict:
        if isinstance(note, str) and _ID_RE.fullmatch(note) is not None:
            for found in self._load(scope):
                if found["id"] == note:
                    return found
        raise NotFound(MSG_NOTE_GONE)

    def _by_name(self, notes: list[dict], name: str, *, loose: bool = False) -> dict | None:
        """The note with this name (letter case aside). ``loose``: or the one whose file name
        this name would get, so "Preferences" and "preferences!" from a model are one subject."""
        key = _one_line(name, MAX_NOTE_NAME).casefold()
        for note in notes:
            if note["name"].casefold() == key:
                return note
        slug = note_id(name)
        if loose and slug != "note":
            for note in notes:
                if note["id"] == slug or note_id(note["name"]) == slug:
                    return note
        return None

    def export(self, scope: str) -> str:
        """The whole memory as one Markdown text (what "the memory file" shows)."""
        with self._lock:
            notes = sorted(self._load(scope), key=lambda n: n["name"].casefold())
        title = "Architect's memory" if scope == APP else "Project memory"
        if not notes:
            return f"# {title}\n\n(Nothing yet.)\n"
        parts = [f"# {title}"]
        for note in notes:
            parts.append(f"## {note['name']}\n\n{note['text'].strip()}")
        return "\n\n".join(parts) + "\n"

    def block(self, scope: str, budget_chars: int, query: str = "") -> str:
        """The notes as they are put in front of a model, at most about ``budget_chars``: all of
        them when they fit, otherwise the list of subjects and the notes that share the most
        words with ``query`` (the person's newest messages). Empty when there is nothing."""
        with self._lock:
            notes = [n for n in self._load(scope) if n["text"].strip()]
        if not notes or budget_chars <= 0:
            return ""
        notes.sort(key=lambda n: n["name"].casefold())

        def section(note: dict, limit: int | None = None) -> str:
            text = note["text"].strip()
            if limit is not None and len(text) > limit:
                text = text[:limit].rsplit("\n", 1)[0].rstrip() + "\n(…the rest of this note is left out)"
            return f"## {note['name']}\n{text}"

        whole = "\n\n".join(section(n) for n in notes)
        if len(whole) <= budget_chars:
            return whole
        wanted = _words(query)
        scored = []
        for note in notes:
            words = _words(note["name"] + " " + note["text"])
            score = len(wanted & words) / math.sqrt(len(words) + 1) if wanted else 0.0
            scored.append((score, note["updatedAt"], note))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        listing = "Subjects: " + "; ".join(n["name"] for n in notes)
        out, used = [], len(listing) + 2
        for _score, _when, note in scored:
            room = budget_chars - used
            if room < 200:
                break
            part = section(note, room)
            out.append((note["name"].casefold(), part))
            used += len(part) + 2
        out.sort()
        return "\n\n".join([listing, *(part for _name, part in out)])

    # -- writing -------------------------------------------------------------------------------

    def save(self, scope: str, note: str | None, *, name: str | None = None, text: str | None = None,
             description: str | None = None) -> dict:
        """Create a note (``note`` None) or change one; None leaves a field as it is. This is
        what the person's own edits use."""
        with self._lock:
            notes = self._load(scope)
            if note is None:
                clean = _one_line(name, MAX_NOTE_NAME)
                if not clean:
                    raise UserError(MSG_NOTE_NAME, 400)
                if self._by_name(notes, clean) is not None:
                    raise UserError("A note with that name already exists.", 409)
                if len(notes) >= MAX_NOTES:
                    raise UserError(MSG_MEMORY_FULL, 409)
                current = {"id": self._free_id(notes, clean), "name": clean, "description": "", "updatedAt": "",
                           "text": ""}
            else:
                current = self._find(scope, note)
                if name is not None:
                    clean = _one_line(name, MAX_NOTE_NAME)
                    if not clean:
                        raise UserError(MSG_NOTE_NAME, 400)
                    other = self._by_name([n for n in notes if n["id"] != current["id"]], clean)
                    if other is not None:
                        raise UserError("A note with that name already exists.", 409)
                    current["name"] = clean
            if text is not None:
                if not isinstance(text, str):
                    raise UserError(MSG_NOTE_LONG, 400)
                body = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
                if len(body) > MAX_NOTE_CHARS:
                    raise UserError(MSG_NOTE_LONG, 413)
                current["text"] = body
            if description is not None:
                current["description"] = _one_line(description, MAX_NOTE_DESCRIPTION)
            current["updatedAt"] = now_iso()
            self._write(scope, current)
            self._changed(scope)
            return _view(current, text=True)

    @staticmethod
    def _free_id(notes: list[dict], name: str) -> str:
        taken = {n["id"] for n in notes}
        base = note_id(name)
        if base not in taken:
            return base
        for i in range(2, MAX_NOTES + 2):
            candidate = f"{base[:44]}-{i}"
            if candidate not in taken:
                return candidate
        raise UserError(MSG_MEMORY_FULL, 409)

    def delete(self, scope: str, note: str) -> None:
        with self._lock:
            found = self._find(scope, note)
            try:
                (self.folder(scope) / f"{found['id']}.md").unlink(missing_ok=True)
            except OSError as exc:
                raise UserError(MSG_SAVE_FAILED, 507) from exc
            self._changed(scope)

    def clear(self, scope: str) -> None:
        """Forget everything in one memory (the folder goes)."""
        with self._lock:
            folder = self.folder(scope)
            try:
                if folder.exists():
                    shutil.rmtree(folder)
            except OSError as exc:
                log.warning("Clearing a memory failed: %s", exc.strerror or type(exc).__name__)
                raise UserError(MSG_SAVE_FAILED, 507) from exc
            self._versions[scope] = self._versions.get(scope, 0) + 1

    def remember(self, scope: str, subject: str, fact: str) -> dict | None:
        """Add one line to the note about ``subject`` (made when there is none). A line the note
        already has is not added twice. Returns the note, or None when nothing was added
        (an empty fact, the same fact again, or the memory is full)."""
        line = clean_fact(fact)
        name = _one_line(subject, MAX_NOTE_NAME) or "Notes"
        if not line:
            return None
        with self._lock:
            notes = self._load(scope)
            note = self._by_name(notes, name, loose=True)
            if note is None:
                if len(notes) >= MAX_NOTES:
                    return None
                note = {"id": self._free_id(notes, name), "name": name, "description": "", "updatedAt": "", "text": ""}
            have = {_key(clean_fact(existing)) for existing in note["text"].split("\n") if existing.strip()}
            if _key(line) in have:
                return None
            text = (note["text"].rstrip("\n") + "\n" if note["text"].strip() else "") + f"- {line}"
            while len(text) > MAX_NOTE_CHARS and "\n" in text:  # the oldest lines make room
                text = text.split("\n", 1)[1]
            note["text"] = text
            note["updatedAt"] = now_iso()
            try:
                self._write(scope, note)
            except UserError:
                return None
            self._changed(scope)
            return _view(note, text=True)

    def forget(self, scope: str, subject: str, words: str) -> int:
        """Remove the lines of the note about ``subject`` (every note when it is empty) that
        hold all of ``words``. Returns how many lines went. A note left empty is deleted."""
        wanted = _words(words)
        if not wanted:
            return 0
        gone = 0
        with self._lock:
            notes = self._load(scope)
            name = _one_line(subject, MAX_NOTE_NAME)
            one = self._by_name(notes, name, loose=True) if name else None
            for note in ([one] if one is not None else notes):
                kept = [line for line in note["text"].split("\n") if not line.strip() or not wanted <= _words(line)]
                removed = note["text"].count("\n") + 1 - len(kept) if note["text"] else 0
                if not removed:
                    continue
                gone += removed
                note["text"] = "\n".join(kept).strip("\n")
                try:
                    if note["text"].strip():
                        note["updatedAt"] = now_iso()
                        self._write(scope, note)
                    else:
                        (self.folder(scope) / f"{note['id']}.md").unlink(missing_ok=True)
                except (OSError, UserError):
                    continue
            if gone:
                self._changed(scope)
        return gone

    def due_for_tidying(self, scope: str) -> list[dict]:
        """The notes that have grown past TIDY_CHARS (with their text), longest first."""
        with self._lock:
            long = [n for n in self._load(scope) if len(n["text"]) > TIDY_CHARS]
        return [_view(n, text=True) for n in sorted(long, key=lambda n: len(n["text"]), reverse=True)]
