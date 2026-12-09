"""A file somebody added to a project, turned into the plain text the model reads.

Kinds: PDF (through ``pypdf``), Word, PowerPoint and Excel files (``.docx``, ``.pptx``,
``.xlsx``), EPUB books, HTML pages, and anything that is plain text. Everything except PDF is
read with the standard library.

A file is outside content and may be built to hurt:

* **It is read in a child process.** ``extract_in_child`` starts ``Architect.exe --extract <source>
  <kind> <result.json>`` (``python -m architect --extract ...`` from source) hidden, at low
  priority, with a memory limit, and kills it when it takes too long. A hostile or broken file
  can then neither hang nor crash Architect, and a long read never slows the replies being
  written. ``main`` is that child; ``extract_file`` is what it runs.
* **Zip files** (Office files and EPUB are zip files) are read through a budget: at most
  ``MAX_ZIP_MEMBER`` bytes of one member and ``MAX_ZIP_TOTAL`` of one file, counted while
  unpacking. The size a zip file declares is never trusted.
* **XML** is read with an Expat parser that refuses a document type or an entity declaration
  wherever it stands in a part, so no entity can ever be defined (the "billion laughs" bomb).
  Looking for ``<!DOCTYPE`` in the first bytes would not do: comments can push it back, and a
  part may be written in UTF-16. Nothing is ever fetched from outside the file.
* **The text that is kept** stops at ``MAX_TEXT_CHARS``.

The text carries light marks that ``architect.textindex`` understands: ``[page 3]`` before each PDF
page, ``## Slide 2``, ``## Sheet: Costs``, and ``#`` headings for Word and HTML headings.

Making the text harmless against the model's control tokens is not done here: whoever puts it
into a prompt passes it through ``architect.tools.defang``. File contents are never logged.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import logging
import os
import posixpath
import re
import sys
import tempfile
import zipfile
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import unquote
from xml.parsers import expat

from architect import pagetext, procutil

__all__ = [
    "EXTRACT_MEMORY", "EXTRACT_SECONDS", "KINDS", "MAX_PDF_PAGES", "MAX_TEXT_CHARS", "Extracted", "child_command",
    "decode_text", "extract_file", "extract_in_child", "kind_of", "main", "refusal",
]

log = logging.getLogger(__name__)

# -- limits -------------------------------------------------------------------
MAX_ZIP_MEMBER = 30 * 1024 * 1024  # unpacked bytes read from one member of an Office or EPUB file
MAX_ZIP_TOTAL = 80 * 1024 * 1024  # unpacked bytes read from one file in all
MAX_TEXT_CHARS = 2_000_000  # characters of text kept per file
MAX_PDF_PAGES = 1000
MAX_SHEET_ROWS = 5000
MAX_SHEET_COLS = 50
MAX_SHARED_CHARS = 20_000_000  # characters of an Excel file's string table that are kept
SNIFF_BYTES = 8192  # how much of a file kind_of() looks at
EXTRACT_SECONDS = 120.0  # then the child is killed
EXTRACT_MEMORY = 1024 * 1024 * 1024  # bytes the child may use (Windows)
SCAN_PAGE_CHARS = 20  # a PDF page with less text than this counts as a picture of a page
SCAN_SHARE = 0.8  # more than this share of such pages: "no text found"

KINDS = ("pdf", "docx", "pptx", "xlsx", "epub", "html", "text")  # what extract_file can read

# -- sentences ----------------------------------------------------------------
MSG_KIND = "Architect can't read this kind of file. Try PDF, Word, PowerPoint, Excel, EPUB, text or HTML."
MSG_OLD_OFFICE = "Save it as .docx, .xlsx or .pptx first."
MSG_PICTURE = "Pictures can't be project files yet. You can attach a picture to a message."
MSG_SCAN = "No text found. This PDF is probably a scan, which Architect can't read yet."
MSG_NO_TEXT = "No text found in this file."
MSG_PROTECTED_PDF = "This PDF is protected. Open it and use Print → Save as PDF to make a copy Architect can read."
MSG_PASSWORD = "This file is protected with a password. Save a copy without the password first."
MSG_PROTECTED_BOOK = "This e-book is copy-protected, so Architect can't read it."
MSG_TOO_SLOW = "This file took too long to read."
MSG_VERY_LONG = "Only the first part of this file is used: it is very long."
MSG_DAMAGED = "Architect couldn't read this file. It may be damaged."
MSG_TOO_BIG_INSIDE = "This file is too large to read once it is unpacked. Split it into smaller files."
MSG_ODD_XML = "Architect didn't read this file: it contains something a normal document doesn't have."


class Extracted(NamedTuple):
    """What reading a file gave."""

    text: str  # what the model reads ("" unless status is "ready")
    pages: int  # pages, slides or sheets; 0 when the kind has none
    truncated: bool  # only the first part of the file is in ``text``
    status: str  # "ready" | "empty" (no text found) | "failed"
    note: str  # a plain sentence for the person; "" when there is nothing to say


class _Refused(Exception):
    """The file can't be read. ``note`` is the sentence for the person."""

    def __init__(self, note: str) -> None:
        super().__init__(note)
        self.note = note


class _Full(Exception):
    """Enough text: the rest of the file is left out."""


# ---------------------------------------------------------------------------
# Which kind of file
# ---------------------------------------------------------------------------

_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # old Office files, and new ones saved with a password
_ZIP_KINDS = {".docx": "docx", ".docm": "docx", ".dotx": "docx", ".pptx": "pptx", ".pptm": "pptx", ".ppsx": "pptx",
              ".xlsx": "xlsx", ".xlsm": "xlsx", ".epub": "epub"}
_OLD_OFFICE = frozenset({".doc", ".dot", ".xls", ".xlt", ".ppt", ".pps", ".pot", ".wps", ".wri"})
_PICTURES = frozenset({".png", ".jpg", ".jpeg", ".jpe", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif",
                       ".avif", ".ico", ".svg", ".psd", ".raw", ".cr2", ".nef", ".jxl"})
# Formats whose bytes look like text although nobody could read them as text.
_NOT_TEXT = frozenset({".rtf", ".ps", ".eps", ".odt", ".ods", ".odp", ".pages", ".numbers", ".key", ".mobi", ".azw",
                       ".azw3", ".djvu", ".xps"})
_HTML = frozenset({".html", ".htm", ".xhtml", ".xht"})
_HTML_START = re.compile(rb"\s*(?:<!--.{0,2000}?-->\s*)*<(?:!doctype\s+html|html[\s>])", re.IGNORECASE | re.DOTALL)


def _suffix(name: str) -> str:
    return os.path.splitext(name if isinstance(name, str) else "")[1].lower()


def _utf16_guess(head: bytes) -> str | None:
    """"utf-16-le" or "utf-16-be" when the zero bytes of ``head`` sit where the high bytes of
    Latin letters would, else None. Zero bytes are valid UTF-8, so this is asked first."""
    even, odd = head[0::2].count(0), head[1::2].count(0)
    half = max(1, len(head) // 2)
    if odd > 0.4 * half and even < 0.1 * half:
        return "utf-16-le"
    if even > 0.4 * half and odd < 0.1 * half:
        return "utf-16-be"
    return None


_BOMS = (codecs.BOM_UTF8, codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)


def _looks_like_text(head: bytes) -> bool:
    """False for binary data: zero bytes that are not the pattern of UTF-16, or more than 2 %
    control characters."""
    if not head or head.startswith(_BOMS):
        return True
    if b"\x00" in head:
        return _utf16_guess(head) is not None
    control = sum(1 for c in head if c < 32 and c not in (9, 10, 12, 13, 27))
    return control <= len(head) * 0.02


def _is_picture(head: bytes) -> bool:
    return (head.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"II*\x00", b"MM\x00*",
                             b"\x00\x00\x01\x00", b"8BPS"))
            or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")
            or (head[4:8] == b"ftyp" and head[8:12] in (b"heic", b"heix", b"hevc", b"mif1", b"msf1", b"avif", b"avis")))


def kind_of(name: str, head: bytes) -> str:
    """What a file is, from its name and its first bytes (give it the first ``SNIFF_BYTES``):
    ``"pdf"``, ``"docx"``, ``"pptx"``, ``"xlsx"``, ``"epub"``, ``"html"`` or ``"text"`` for what
    Architect can read; ``"picture"``, ``"oldoffice"`` or ``"unknown"`` for what it can't (see
    ``refusal``). Any file whose first bytes look like text counts as text, whatever its name."""
    suffix = _suffix(name)
    head = bytes(head[:SNIFF_BYTES]) if head else b""
    if b"%PDF-" in head[:1024]:
        return "pdf"
    if _is_picture(head) or suffix in _PICTURES:
        return "picture"
    if head.startswith(_OLE):
        # An Office file saved with a password has this wrapper too: say so when it is read.
        return _ZIP_KINDS[suffix] if suffix in _ZIP_KINDS and suffix != ".epub" else "oldoffice"
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        if suffix in _ZIP_KINDS:
            return _ZIP_KINDS[suffix]
        return "epub" if b"mimetypeapplication/epub+zip" in head[:100] else "unknown"
    if suffix in _OLD_OFFICE:
        return "oldoffice"
    if suffix == ".pdf" or suffix in _ZIP_KINDS:
        return "pdf" if suffix == ".pdf" else _ZIP_KINDS[suffix]  # (damaged: reading it will say so)
    if suffix in _NOT_TEXT or head.lstrip().startswith(b"{\\rtf"):
        return "unknown"
    if not _looks_like_text(head):
        return "unknown"
    if suffix in _HTML or _HTML_START.match(head.lstrip(codecs.BOM_UTF8)):
        return "html"
    return "text"


def refusal(kind: str) -> str:
    """The sentence for a kind Architect can't read; "" for one it can."""
    if kind in KINDS:
        return ""
    return {"picture": MSG_PICTURE, "oldoffice": MSG_OLD_OFFICE}.get(kind, MSG_KIND)


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------


def decode_text(data: bytes) -> str | None:
    """The text in ``data``, or None when it is binary (zero bytes that are not UTF-16, or
    more than 2 % control characters in the first 8 KB).

    Tried in this order: a byte-order mark; UTF-16 without a mark, told by where its zero bytes
    are; strict UTF-8; Windows-1252 (what older Windows programs wrote); Latin-1, which accepts
    every byte. Text in another old code page comes out with wrong letters."""
    if data.startswith(codecs.BOM_UTF8):
        return data[3:].decode("utf-8", errors="replace")
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)) and len(data) % 4 == 0:
        return data.decode("utf-32", errors="replace")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", errors="replace")
    head = data[:SNIFF_BYTES]
    if b"\x00" in head:
        guess = _utf16_guess(head)
        if guess is None:
            return None
        return data.decode(guess, errors="replace")
    if not _looks_like_text(head):
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp1252")
    except UnicodeDecodeError:  # the five bytes Windows-1252 leaves undefined
        return data.decode("latin-1")


_CONTROL = re.compile("[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f﻿￾￿]")


def _tidy(text: str) -> str:
    """Line ends made alike, control characters removed, no spaces at line ends, at most two
    blank lines in a row."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x0c", "\n")
    text = _CONTROL.sub("", text)
    text = re.sub(r"[ \t\xa0]+\n", "\n", text)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip("\n").rstrip()


class _Out:
    """Collects lines of text and stops the reading (``_Full``) once there is enough."""

    def __init__(self, limit: int = MAX_TEXT_CHARS) -> None:
        self.lines: list[str] = []
        self.size = 0
        self.limit = limit
        self.full = False

    def add(self, line: str) -> None:
        self.lines.append(line)
        self.size += len(line) + 1
        if self.size > self.limit + 2000:
            self.full = True
            raise _Full

    def text(self) -> str:
        return "\n".join(self.lines)


# ---------------------------------------------------------------------------
# Zip files and XML
# ---------------------------------------------------------------------------

_PIECE = 65536


class _Zip:
    """A zip file read with a budget, so that a zip bomb fills neither memory nor time."""

    def __init__(self, path: Path) -> None:
        try:
            self.zf = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError, ValueError, EOFError):
            with contextlib.suppress(OSError), open(path, "rb") as f:
                if f.read(8) == _OLE:
                    raise _Refused(MSG_PASSWORD) from None
            raise _Refused(MSG_DAMAGED) from None
        self.left = MAX_ZIP_TOTAL
        self.names = set(self.zf.namelist())

    def close(self) -> None:
        self.zf.close()

    def pieces(self, name: str) -> Any:
        """The unpacked bytes of one member, piece by piece, counted against the budget."""
        try:
            info = self.zf.getinfo(name)
        except KeyError:
            raise _Refused(MSG_DAMAGED) from None
        if info.flag_bits & 0x1:
            raise _Refused(MSG_PASSWORD)
        read = 0
        try:
            with self.zf.open(info) as member:
                while True:
                    piece = member.read(_PIECE)
                    if not piece:
                        break
                    read += len(piece)
                    self.left -= len(piece)
                    if read > MAX_ZIP_MEMBER or self.left < 0:  # (the declared size is not trusted)
                        raise _Refused(MSG_TOO_BIG_INSIDE)
                    yield piece
        except (zipfile.BadZipFile, EOFError, OSError, ValueError, NotImplementedError, RuntimeError) as exc:
            raise _Refused(MSG_DAMAGED) from exc

    def read(self, name: str) -> bytes:
        return b"".join(self.pieces(name))

    def parse(self, name: str, handler: Any) -> None:
        """Feed one XML member to ``handler`` (``start(tag, attrs)``, ``end(tag)``,
        ``data(text)``). ``_Full`` raised by the handler ends the reading quietly."""
        parser = _xml_parser(handler)
        try:
            for piece in self.pieces(name):
                parser.Parse(piece, False)
            parser.Parse(b"", True)
        except _Full:
            return
        except expat.ExpatError:
            raise _Refused(MSG_DAMAGED) from None


# Namespaces are told by what their address contains, so that files written to the "strict"
# variant of the format (other addresses, same names) read the same.
_NS_MARKS = (
    ("wordprocessingml", "w"), ("spreadsheetml", "s"), ("presentationml", "p"), ("drawingml", "a"),
    ("package/2006/relationships", "rel"), ("officeDocument", "r"), ("markup-compatibility", "mc"),
    ("idpf.org/2007/opf", "opf"), ("xmlns:container", "c"), ("xmlenc", "enc"),
)
_NAMES: dict[str, str] = {}


def _short(name: str) -> str:
    """``"<namespace address> p"`` as ``"w:p"`` (``"x:p"`` for a namespace Architect doesn't use)."""
    short = _NAMES.get(name)
    if short is None:
        address, _, local = name.rpartition(" ")
        prefix = next((p for mark, p in _NS_MARKS if mark in address), "x") if address else ""
        if prefix == "a" and not address.endswith("/main"):
            prefix = "x"  # charts, pictures and diagrams have drawing namespaces of their own
        short = f"{prefix}:{local}" if prefix else local
        if len(_NAMES) < 5000:
            _NAMES[name] = short
    return short


def _no_doctype(*_args: Any) -> None:
    raise _Refused(MSG_ODD_XML)


def _xml_parser(handler: Any) -> Any:
    parser = expat.ParserCreate(namespace_separator=" ")
    parser.buffer_text = True
    # No Office or EPUB part needs a document type; with none, no entity can be declared.
    parser.StartDoctypeDeclHandler = _no_doctype
    parser.EntityDeclHandler = _no_doctype
    parser.UnparsedEntityDeclHandler = _no_doctype
    parser.StartElementHandler = lambda name, attrs: handler.start(
        _short(name), {_short(k): v for k, v in attrs.items()} if attrs else attrs)
    parser.EndElementHandler = lambda name: handler.end(_short(name))
    parser.CharacterDataHandler = handler.data
    return parser


class _Handler:
    """A handler that leaves whole elements out: ``skip`` counts how deep inside one it is."""

    skipped: frozenset[str] = frozenset({"mc:Fallback"})  # the older copy of something newer programs draw

    def __init__(self) -> None:
        self.skip = 0

    def start(self, tag: str, attrs: dict[str, str]) -> None:
        if self.skip or tag in self.skipped or self.leave_out(tag, attrs):
            self.skip += 1
        else:
            self.open(tag, attrs)

    def end(self, tag: str) -> None:
        if self.skip:
            self.skip -= 1
        else:
            self.close(tag)

    def data(self, text: str) -> None:
        if not self.skip:
            self.chars(text)

    def leave_out(self, tag: str, attrs: dict[str, str]) -> bool:
        return False

    def open(self, tag: str, attrs: dict[str, str]) -> None: ...
    def close(self, tag: str) -> None: ...
    def chars(self, text: str) -> None: ...


class _Rels(_Handler):
    """A ``.rels`` part: relationship id -> (target, type)."""

    def __init__(self) -> None:
        super().__init__()
        self.found: dict[str, tuple[str, str]] = {}

    def open(self, tag: str, attrs: dict[str, str]) -> None:
        if tag == "rel:Relationship" and attrs.get("TargetMode") != "External":
            self.found[attrs.get("Id", "")] = (attrs.get("Target", ""), attrs.get("Type", ""))


def _rels(z: _Zip, part: str) -> dict[str, tuple[str, str]]:
    """The relationships of ``part`` ("ppt/slides/slide1.xml"), with targets as member names."""
    folder, _, base = part.rpartition("/")
    name = f"{folder}/_rels/{base}.rels" if folder else f"_rels/{base}.rels"
    if name not in z.names:
        return {}
    handler = _Rels()
    z.parse(name, handler)
    return {rid: (_member(folder, target), kind) for rid, (target, kind) in handler.found.items()}


def _member(folder: str, target: str) -> str:
    """The member a relationship target means, seen from ``folder``."""
    target = unquote(target.split("#", 1)[0])
    if target.startswith("/"):
        return posixpath.normpath(target).lstrip("/")
    return posixpath.normpath(posixpath.join(folder, target)).lstrip("/")


def _natural(name: str) -> list[Any]:
    return [int(piece) if piece.isdigit() else piece for piece in re.split(r"(\d+)", name)]


# ---------------------------------------------------------------------------
# Word
# ---------------------------------------------------------------------------

# Heading styles as Word names them in its files: "Heading1", and what its other languages
# leave of their names once the letters outside ASCII are dropped ("berschrift1", "Ttulo1").
_HEADING_STYLE = re.compile(r"(?:heading|berschrift|titre|ttulo|titolo|kop|rubrik|overskrift|otsikko|nagwek)\s*([1-6])$",
                            re.IGNORECASE)
_TITLE_STYLE = re.compile(r"(?:title|titel|titre|titolo|ttulo)$", re.IGNORECASE)


class _Word(_Handler):
    """``word/document.xml`` (and the footnotes): paragraphs as lines, headings as ``#``
    lines, table rows with a bar between the cells."""

    def __init__(self, out: _Out) -> None:
        super().__init__()
        self.out = out
        self.para: list[str] | None = None
        self.depth = 0  # paragraphs inside paragraphs (a text box)
        self.level = 0
        self.in_text = False
        self.tables = 0
        self.row: list[str] | None = None
        self.cell: list[str] | None = None

    def open(self, tag: str, attrs: dict[str, str]) -> None:
        if tag == "w:p":
            self.depth += 1
            if self.depth == 1:
                self.para, self.level = [], 0
            elif self.para is not None:
                self.para.append("\n")
        elif tag == "w:t":
            self.in_text = True
        elif self.para is not None and tag == "w:tab":
            self.para.append("\t")
        elif self.para is not None and tag in ("w:br", "w:cr"):
            self.para.append("\n")
        elif self.para is not None and tag == "w:noBreakHyphen":
            self.para.append("-")
        elif tag == "w:pStyle" and self.depth == 1:
            style = attrs.get("w:val", "")
            match = _HEADING_STYLE.search(style)
            self.level = int(match.group(1)) if match else (1 if _TITLE_STYLE.match(style) else 0)
        elif tag == "w:tbl":
            self.tables += 1
        elif tag == "w:tr" and self.tables == 1:
            self.row = []
        elif tag == "w:tc" and self.tables == 1 and self.row is not None:
            self.cell = []

    def close(self, tag: str) -> None:
        if tag == "w:t":
            self.in_text = False
        elif tag == "w:p":
            self.depth = max(0, self.depth - 1)
            if self.depth == 0 and self.para is not None:
                text, self.para = "".join(self.para), None
                if self.cell is not None:
                    if text.strip():
                        self.cell.append(" ".join(text.split()))
                elif self.level and text.strip():
                    self.out.add("#" * self.level + " " + " ".join(text.split()))
                else:
                    self.out.add(text)
        elif tag == "w:tc" and self.tables == 1 and self.cell is not None and self.row is not None:
            self.row.append(" ".join(self.cell).replace("|", "/"))
            self.cell = None
        elif tag == "w:tr" and self.tables == 1 and self.row is not None:
            row, self.row = self.row, None
            if any(row):
                self.out.add(" | ".join(row))
        elif tag == "w:tbl":
            self.tables = max(0, self.tables - 1)
            if self.tables == 0:
                self.out.add("")

    def chars(self, text: str) -> None:
        if self.in_text and self.para is not None:
            self.para.append(text)


def _docx(z: _Zip) -> tuple[str, int, bool]:
    out = _Out()
    if "word/document.xml" not in z.names:
        raise _Refused(MSG_DAMAGED)
    z.parse("word/document.xml", _Word(out))
    for extra in ("word/footnotes.xml", "word/endnotes.xml"):
        if extra in z.names and not out.full:
            notes = _Out(max(0, out.limit - out.size))
            z.parse(extra, _Word(notes))
            lines = [line.strip() for line in notes.lines if line.strip()]
            if lines:
                with contextlib.suppress(_Full):
                    for line in ["", "Notes:", *lines]:
                        out.add(line)
                out.full = out.full or notes.full
    return out.text(), 0, out.full


# ---------------------------------------------------------------------------
# PowerPoint
# ---------------------------------------------------------------------------

_NO_TEXT_BOXES = frozenset({"sldNum", "dt", "ftr", "hdr", "sldImg"})  # slide number, date, footer, header


class _Slide(_Handler):
    """One slide or one page of speaker notes: its paragraphs, table rows with bars."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self.para: list[str] | None = None
        self.in_text = False
        self.row: list[str] | None = None
        self.cell: list[str] | None = None
        self.shape_from: int | None = None
        self.drop_shape = False

    def leave_out(self, tag: str, attrs: dict[str, str]) -> bool:
        return tag == "a:fld" and attrs.get("type", "").startswith("slidenum")

    def open(self, tag: str, attrs: dict[str, str]) -> None:
        if tag == "a:p":
            self.para = []
        elif tag == "a:t":
            self.in_text = True
        elif tag == "a:br" and self.para is not None:
            self.para.append("\n")
        elif tag == "a:tr":
            self.row = []
        elif tag == "a:tc" and self.row is not None:
            self.cell = []
        elif tag == "p:sp":
            self.shape_from, self.drop_shape = len(self.lines), False
        elif tag == "p:ph" and attrs.get("type") in _NO_TEXT_BOXES:
            self.drop_shape = True

    def close(self, tag: str) -> None:
        if tag == "a:t":
            self.in_text = False
        elif tag == "a:p" and self.para is not None:
            text, self.para = "".join(self.para).strip(), None
            if text and self.cell is not None:
                self.cell.append(" ".join(text.split()))
            elif text:
                self.lines.append(text)
        elif tag == "a:tc" and self.cell is not None and self.row is not None:
            self.row.append(" ".join(self.cell).replace("|", "/"))
            self.cell = None
        elif tag == "a:tr" and self.row is not None:
            row, self.row = self.row, None
            if any(row):
                self.lines.append(" | ".join(row))
        elif tag == "p:sp" and self.shape_from is not None:
            if self.drop_shape:
                del self.lines[self.shape_from:]
            self.shape_from = None

    def chars(self, text: str) -> None:
        if self.in_text and self.para is not None:
            self.para.append(text)


class _SlideList(_Handler):
    def __init__(self) -> None:
        super().__init__()
        self.ids: list[str] = []

    def open(self, tag: str, attrs: dict[str, str]) -> None:
        if tag == "p:sldId" and attrs.get("r:id"):
            self.ids.append(attrs["r:id"])


def _pptx(z: _Zip) -> tuple[str, int, bool]:
    slides: list[str] = []
    if "ppt/presentation.xml" in z.names:
        order = _SlideList()
        z.parse("ppt/presentation.xml", order)
        rels = _rels(z, "ppt/presentation.xml")
        slides = [rels[rid][0] for rid in order.ids if rid in rels and rels[rid][0] in z.names]
    if not slides:  # no usable list: the slides by their numbers
        slides = sorted((n for n in z.names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)), key=_natural)
    if not slides:
        raise _Refused(MSG_DAMAGED)
    out = _Out()
    count = 0
    try:
        for number, name in enumerate(slides, 1):
            slide = _Slide()
            z.parse(name, slide)
            notes: list[str] = []
            for target, kind in _rels(z, name).values():
                if kind.endswith("/notesSlide") and target in z.names:
                    page = _Slide()
                    z.parse(target, page)
                    notes = page.lines
            count = number
            if number > 1:
                out.add("")
            out.add(f"## Slide {number}")
            for line in slide.lines:
                out.add(line)
            if notes:
                out.add("")
                out.add("Notes: " + "\n".join(notes))
    except _Full:
        pass
    return out.text(), count if out.full else len(slides), out.full


# ---------------------------------------------------------------------------
# Excel
# ---------------------------------------------------------------------------

_DATE_FORMATS = frozenset({*range(14, 23), *range(27, 37), *range(45, 48), *range(50, 59)})  # built into Excel
_FORMAT_NOISE = re.compile(r'"[^"]*"|\[[^\]]*\]|\\.|_.|\*.')


def _is_date_format(code: str) -> bool:
    """Does a number format show a date or a time? (Letters y, m, d, h, s outside quoted
    text, colours and conditions.)"""
    plain = _FORMAT_NOISE.sub("", code).lower()
    return plain != "general" and bool(re.search(r"[ymdhs]", plain))


class _Styles(_Handler):
    """``xl/styles.xml``: which cell styles show a number as a date."""

    def __init__(self) -> None:
        super().__init__()
        self.custom: dict[int, bool] = {}
        self.in_cells = False
        self.dates: list[bool] = []

    def open(self, tag: str, attrs: dict[str, str]) -> None:
        if tag == "s:numFmt":
            with contextlib.suppress(ValueError):
                self.custom[int(attrs.get("numFmtId", ""))] = _is_date_format(attrs.get("formatCode", ""))
        elif tag == "s:cellXfs":
            self.in_cells = True
        elif tag == "s:xf" and self.in_cells and len(self.dates) < 100_000:
            try:
                fmt = int(attrs.get("numFmtId", "0"))
            except ValueError:
                fmt = 0
            self.dates.append(self.custom.get(fmt, fmt in _DATE_FORMATS))

    def close(self, tag: str) -> None:
        if tag == "s:cellXfs":
            self.in_cells = False


class _Workbook(_Handler):
    def __init__(self) -> None:
        super().__init__()
        self.sheets: list[tuple[str, str]] = []  # (name, relationship id)
        self.from_1904 = False

    def open(self, tag: str, attrs: dict[str, str]) -> None:
        if tag == "s:sheet":
            self.sheets.append((attrs.get("name", ""), attrs.get("r:id", "")))
        elif tag == "s:workbookPr":
            self.from_1904 = attrs.get("date1904", "") in ("1", "true")


class _Shared(_Handler):
    """``xl/sharedStrings.xml``: the texts that cells point at by number."""

    skipped = frozenset({"mc:Fallback", "s:rPh"})  # (how a Japanese word is read aloud: not its text)

    def __init__(self) -> None:
        super().__init__()
        self.strings: list[str] = []
        self.size = 0
        self.item: list[str] | None = None
        self.in_text = False

    def open(self, tag: str, attrs: dict[str, str]) -> None:
        if tag == "s:si":
            self.item = []
        elif tag == "s:t":
            self.in_text = True

    def close(self, tag: str) -> None:
        if tag == "s:t":
            self.in_text = False
        elif tag == "s:si" and self.item is not None:
            text, self.item = "".join(self.item), None
            self.size += len(text)
            if self.size > MAX_SHARED_CHARS:
                raise _Full
            self.strings.append(text)

    def chars(self, text: str) -> None:
        if self.in_text and self.item is not None:
            self.item.append(text)


def _column(ref: str) -> int:
    """The column of a cell reference, from 0: "A1" -> 0, "AB12" -> 27; -1 when there is none."""
    n = 0
    for ch in ref:
        if "A" <= ch <= "Z":
            n = n * 26 + (ord(ch) - 64)
        elif "a" <= ch <= "z":
            n = n * 26 + (ord(ch) - 96)
        else:
            break
        if n > 20000:
            break
    return n - 1


def _serial_date(value: float, from_1904: bool) -> str | None:
    """An Excel day number as a date, a time, or both."""
    if not 0 <= value < 2_958_466:  # up to the year 9999
        return None
    seconds = round(value * 86400)
    days, rest = divmod(seconds, 86400)
    try:
        day = (datetime(1904, 1, 1) if from_1904 else datetime(1899, 12, 30)) + timedelta(days=days)
    except OverflowError:
        return None
    clock = f"{rest // 3600:02d}:{rest % 3600 // 60:02d}" + (f":{rest % 60:02d}" if rest % 60 else "")
    if rest == 0:
        return day.strftime("%Y-%m-%d")
    if days == 0:
        return clock
    return f"{day.strftime('%Y-%m-%d')} {clock}"


def _number(text: str) -> str:
    """A stored number as a person would write it (0.30000000000000004 -> 0.3)."""
    if len(text) < 15 or not any(ch in text for ch in ".eE"):
        return text
    try:
        return format(float(text), ".12g")
    except ValueError:
        return text


class _Sheet(_Handler):
    """One worksheet: its rows as lines with a bar between the cells."""

    def __init__(self, out: _Out, shared: list[str], dates: list[bool], from_1904: bool) -> None:
        super().__init__()
        self.out = out
        self.shared = shared
        self.dates = dates
        self.from_1904 = from_1904
        self.rows = 0
        self.cut_rows = False
        self.cut_cols = False
        self.cells: dict[int, str] | None = None
        self.cell: tuple[int, str, str] | None = None  # (column, type, style)
        self.value: list[str] | None = None
        self.inline: list[str] | None = None
        self.collect: list[str] | None = None

    def open(self, tag: str, attrs: dict[str, str]) -> None:
        if tag == "s:row":
            if self.rows >= MAX_SHEET_ROWS:
                self.cut_rows = True
                raise _Full
            self.cells = {}
        elif tag == "s:c" and self.cells is not None:
            column = _column(attrs.get("r", ""))
            if column < 0:
                column = max(self.cells, default=-1) + 1
            self.cell = (column, attrs.get("t", ""), attrs.get("s", ""))
            self.value = self.inline = None
        elif tag == "s:v" and self.cell is not None:
            self.value = self.collect = []
        elif tag == "s:t" and self.cell is not None:
            if self.inline is None:
                self.inline = []
            self.collect = self.inline

    def close(self, tag: str) -> None:
        if tag in ("s:v", "s:t"):
            self.collect = None
        elif tag == "s:c" and self.cell is not None and self.cells is not None:
            (column, kind, style), self.cell = self.cell, None
            text = self._text(kind, style)
            if text:
                if column >= MAX_SHEET_COLS:
                    self.cut_cols = True
                else:
                    self.cells[column] = " ".join(text.split()).replace("|", "/")
        elif tag == "s:row" and self.cells is not None:
            cells, self.cells = self.cells, None
            if cells:
                self.rows += 1
                self.out.add(" | ".join(cells.get(i, "") for i in range(max(cells) + 1)))

    def chars(self, text: str) -> None:
        if self.collect is not None:
            self.collect.append(text)

    def _text(self, kind: str, style: str) -> str:
        value = "".join(self.value) if self.value is not None else ""
        if kind == "s":
            try:
                return self.shared[int(value)]
            except (ValueError, IndexError):
                return ""
        if kind == "inlineStr" or (self.value is None and self.inline is not None):
            return "".join(self.inline or [])
        if kind == "b":
            return "TRUE" if value.strip() == "1" else "FALSE"
        if kind in ("str", "e", "d") or not value:
            return value
        try:
            if self.dates[int(style)]:
                return _serial_date(float(value), self.from_1904) or _number(value)
        except (ValueError, IndexError):
            pass
        return _number(value)


def _xlsx(z: _Zip) -> tuple[str, int, bool]:
    if "xl/workbook.xml" not in z.names:
        raise _Refused(MSG_DAMAGED)
    book = _Workbook()
    z.parse("xl/workbook.xml", book)
    rels = _rels(z, "xl/workbook.xml")
    styles = _Styles()
    shared = _Shared()
    for target, kind in rels.values():
        if kind.endswith("/styles") and target in z.names:
            z.parse(target, styles)
        elif kind.endswith("/sharedStrings") and target in z.names:
            z.parse(target, shared)
    out = _Out()
    truncated = False
    count = 0
    try:
        for name, rid in book.sheets:
            target = rels.get(rid, ("", ""))[0]
            if target not in z.names or not rels[rid][1].endswith("/worksheet"):
                continue  # a chart sheet, or a sheet that is not in the file
            count += 1
            if out.lines:
                out.add("")
            out.add("## Sheet: " + " ".join(name.split()))
            sheet = _Sheet(out, shared.strings, styles.dates, book.from_1904)
            z.parse(target, sheet)
            if out.full:
                break
            if sheet.cut_rows:
                truncated = True
                out.add(f"[Only the first {MAX_SHEET_ROWS:,} rows of this sheet are included.]")
            if sheet.cut_cols:
                truncated = True
                out.add(f"[Only the first {MAX_SHEET_COLS} columns of this sheet are included.]")
    except _Full:
        pass
    if not count:
        raise _Refused(MSG_DAMAGED)
    return out.text(), count, truncated or out.full


# ---------------------------------------------------------------------------
# HTML and EPUB
# ---------------------------------------------------------------------------


def _html(data: bytes) -> tuple[str, bool]:
    """(text, cut) of an HTML page, with its title as a heading when the text has none."""
    html = pagetext.decode_html(data, None)
    page = pagetext.extract(html)
    text = page.text
    if page.title and not text.lstrip().startswith("# "):
        text = f"# {page.title}\n\n{text}" if text else ""
    return text, len(html) > pagetext.MAX_HTML_CHARS


# What a book without copy protection may still scramble: its fonts, nothing else.
_FONT_ONLY = ("http://www.idpf.org/2008/embedding", "http://ns.adobe.com/pdf/enc#RC")


class _Encryption(_Handler):
    def __init__(self) -> None:
        super().__init__()
        self.protected = False

    def open(self, tag: str, attrs: dict[str, str]) -> None:
        if tag == "enc:EncryptionMethod" and attrs.get("Algorithm", "") not in _FONT_ONLY:
            self.protected = True


class _Container(_Handler):
    def __init__(self) -> None:
        super().__init__()
        self.package = ""

    def open(self, tag: str, attrs: dict[str, str]) -> None:
        if tag == "c:rootfile" and not self.package:
            self.package = attrs.get("full-path", "")


class _Package(_Handler):
    """The book's own list: which files it has, and in which order they are read."""

    def __init__(self) -> None:
        super().__init__()
        self.items: dict[str, str] = {}
        self.spine: list[str] = []

    def open(self, tag: str, attrs: dict[str, str]) -> None:
        if tag == "opf:item":
            kind = attrs.get("media-type", "")
            if kind.startswith(("application/xhtml", "text/html")) and len(self.items) < 20_000:
                self.items[attrs.get("id", "")] = attrs.get("href", "")
        elif tag == "opf:itemref" and len(self.spine) < 20_000:
            self.spine.append(attrs.get("idref", ""))


def _epub(z: _Zip) -> tuple[str, int, bool]:
    if "META-INF/rights.xml" in z.names:
        raise _Refused(MSG_PROTECTED_BOOK)
    if "META-INF/encryption.xml" in z.names:
        check = _Encryption()
        z.parse("META-INF/encryption.xml", check)
        if check.protected:
            raise _Refused(MSG_PROTECTED_BOOK)
    if "META-INF/container.xml" not in z.names:
        raise _Refused(MSG_DAMAGED)
    container = _Container()
    z.parse("META-INF/container.xml", container)
    package_name = _member("", container.package)
    if package_name not in z.names:
        raise _Refused(MSG_DAMAGED)
    package = _Package()
    z.parse(package_name, package)
    folder = package_name.rpartition("/")[0]
    out = _Out()
    truncated = False
    seen: set[str] = set()
    try:
        for ref in package.spine:
            href = package.items.get(ref)
            name = _member(folder, href) if href else ""
            if not name or name in seen or name not in z.names:
                continue
            seen.add(name)
            # (the chapter's <title> is usually the book's name again: not repeated as a heading)
            html = pagetext.decode_html(z.read(name), None)
            truncated = truncated or len(html) > pagetext.MAX_HTML_CHARS
            chapter = pagetext.extract(html).text
            if chapter.strip():
                if out.lines:
                    out.add("")
                out.add(chapter)
    except _Full:
        pass
    return out.text(), 0, truncated or out.full


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

_PROTECTED_ERRORS = ("DependencyError", "FileNotDecryptedError", "WrongPasswordError")


def _pdf(path: Path) -> tuple[str, int, bool, str]:
    """(text, pages, truncated, "" or "scan")."""
    logging.getLogger("pypdf").setLevel(logging.CRITICAL)  # it warns about every oddity of a file
    from pypdf import PdfReader

    try:
        # pypdf gives up with errors that are not all of its own family (the one for a
        # protection it has no code for is a plain Exception), so every error is caught.
        reader = PdfReader(str(path))
        if reader.is_encrypted and not reader.decrypt(""):
            raise _Refused(MSG_PROTECTED_PDF)
        total = len(reader.pages)
    except _Refused:
        raise
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ in _PROTECTED_ERRORS or _mentions_encrypt(path):
            raise _Refused(MSG_PROTECTED_PDF) from None
        raise _Refused(MSG_DAMAGED) from None
    out = _Out()
    read = blank = 0
    try:
        for number in range(1, min(total, MAX_PDF_PAGES) + 1):
            try:
                text = _tidy(reader.pages[number - 1].extract_text() or "")
            except Exception as exc:  # noqa: BLE001 - one broken page does not cost the file
                if type(exc).__name__ in _PROTECTED_ERRORS:
                    raise _Refused(MSG_PROTECTED_PDF) from None
                text = ""
            read += 1
            if len(text) < SCAN_PAGE_CHARS:
                blank += 1
            if text:
                if out.lines:
                    out.add("")
                out.add(f"[page {number}]")
                out.add(text)
    except _Full:
        pass
    scan = read > 0 and blank > read * SCAN_SHARE
    return ("" if scan else out.text()), total, out.full or total > MAX_PDF_PAGES, ("scan" if scan else "")


def _mentions_encrypt(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 4096))
            return b"/Encrypt" in f.read()
    except OSError:
        return False


# ---------------------------------------------------------------------------
# One file
# ---------------------------------------------------------------------------


def _failed(note: str) -> Extracted:
    return Extracted("", 0, False, "failed", note)


def _read(path: Path, kind: str) -> Extracted:
    empty_note = MSG_NO_TEXT
    if kind == "pdf":
        text, pages, truncated, scan = _pdf(path)
        if scan:
            empty_note = MSG_SCAN
    elif kind in ("docx", "pptx", "xlsx", "epub"):
        z = _Zip(path)
        try:
            text, pages, truncated = {"docx": _docx, "pptx": _pptx, "xlsx": _xlsx, "epub": _epub}[kind](z)
        finally:
            z.close()
    elif kind == "html":
        text, truncated = _html(path.read_bytes())
        pages = 0
    elif kind == "text":
        decoded = decode_text(path.read_bytes())
        if decoded is None:
            raise _Refused(MSG_KIND)
        text, pages, truncated = decoded, 0, False
    else:
        raise _Refused(refusal(kind) or MSG_KIND)
    if len(text) > MAX_TEXT_CHARS + 4000:
        text, truncated = text[:MAX_TEXT_CHARS + 4000], True
    text = _tidy(text)
    if len(text) > MAX_TEXT_CHARS:
        cut = text.rfind("\n", MAX_TEXT_CHARS - 2000, MAX_TEXT_CHARS)
        text, truncated = text[:cut if cut > 0 else MAX_TEXT_CHARS].rstrip(), True
    if not text.strip():
        return Extracted("", pages, False, "empty", empty_note)
    return Extracted(text, pages, truncated, "ready", MSG_VERY_LONG if truncated else "")


def extract_file(path: Path, kind: str) -> Extracted:
    """Read the file at ``path`` as ``kind`` (one of ``KINDS``). Never raises: a file that
    can't be read gives ``status`` "failed" and a sentence that says why; one without text
    gives "empty". Runs in the child process (see ``extract_in_child``): it may take long and
    use a lot of memory, so never call it on the event loop for a file from outside."""
    try:
        return _read(Path(path), kind)
    except _Refused as exc:
        return _failed(exc.note)
    except MemoryError:
        return _failed(MSG_TOO_BIG_INSIDE)
    except RecursionError:
        return _failed(MSG_DAMAGED)
    except Exception as exc:  # noqa: BLE001 - whatever a broken file makes a parser do
        log.debug("Reading a file failed (%s).", type(exc).__name__)  # never the contents
        return _failed(MSG_DAMAGED)


# ---------------------------------------------------------------------------
# The child process
# ---------------------------------------------------------------------------

FLAG = "--extract"


def main(argv: Sequence[str]) -> int:
    """The one-shot mode ``--extract <source> <kind> <result.json>``: read one file and write
    what ``extract_file`` gave as JSON (``text``, ``pages``, ``truncated``, ``status``,
    ``note``, plus ``expat``, the version of the XML parser in this build). Exit code 0 when
    the result was written, 2 for a wrong command line, 1 for anything else. Never raises and
    never shows a window: Architect starts it hidden, with a file that may be hostile."""
    try:
        args = list(argv)
        if args[:1] == [FLAG]:
            args = args[1:]
        if len(args) != 3:
            return 2
        source, kind, result = Path(args[0]), args[1], Path(args[2])
        if hasattr(os, "nice"):  # (on Windows Architect starts it at below-normal priority)
            with contextlib.suppress(OSError):
                os.nice(10)
        found = extract_file(source, kind)
        payload = json.dumps({**found._asdict(), "expat": expat.EXPAT_VERSION}, ensure_ascii=False)
        partial = result.with_name(result.name + ".part")
        partial.write_text(payload, encoding="utf-8", errors="replace")
        os.replace(partial, result)
        return 0
    except BaseException:  # noqa: BLE001 - also MemoryError and a stop from outside: just end
        return 1


def child_command() -> list[str]:
    """How this very program is started again in its ``--extract`` mode."""
    if getattr(sys, "frozen", False):
        return [sys.executable, FLAG]
    return [sys.executable, "-m", "architect", FLAG]


def _child_env() -> dict[str, str] | None:
    """From source, the child must find the ``architect`` package wherever Architect was started."""
    if getattr(sys, "frozen", False):
        return None
    env = dict(os.environ)
    root = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def _read_result(path: Path) -> Extracted:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _failed(MSG_DAMAGED)
    if not isinstance(raw, dict) or raw.get("status") not in ("ready", "empty", "failed"):
        return _failed(MSG_DAMAGED)
    text = raw.get("text") if isinstance(raw.get("text"), str) and raw["status"] == "ready" else ""
    pages = raw.get("pages")
    pages = pages if isinstance(pages, int) and not isinstance(pages, bool) and 0 <= pages < 10_000_000 else 0
    note = raw.get("note") if isinstance(raw.get("note"), str) else ""
    if raw["status"] == "ready" and not text.strip():
        return Extracted("", pages, False, "empty", note or MSG_NO_TEXT)
    return Extracted(text[:MAX_TEXT_CHARS + 4000], pages, raw.get("truncated") is True, raw["status"], note[:300])


def _remove(path: Path) -> None:
    for name in (path, path.with_name(path.name + ".part")):
        with contextlib.suppress(OSError):
            os.remove(name)


async def extract_in_child(source: Path, kind: str, *, timeout: float = EXTRACT_SECONDS,
                           command: Sequence[str] | None = None,
                           on_start: Callable[[int], None] | None = None) -> Extracted:
    """``extract_file(source, kind)`` in a process of its own, and its result.

    The child is this program in its ``--extract`` mode (``command`` replaces the program and
    its first arguments; ``<source> <kind> <result.json>`` are added). It is started hidden, at
    low priority, in a job that ends with Architect and limits its memory to ``EXTRACT_MEMORY``
    (on Windows), and it is killed after ``timeout`` seconds, which gives ``MSG_TOO_SLOW``. A
    child that crashes or writes nothing gives ``MSG_DAMAGED``. Cancelling the call kills the
    child. The result travels through a file next to ``source`` that is removed again.
    ``on_start`` is told the child's process id."""
    source = Path(source)
    try:
        handle, name = await asyncio.to_thread(tempfile.mkstemp, ".json", ".extract-", str(source.parent))
    except OSError:  # the folder is gone: the file was removed meanwhile
        return _failed(MSG_DAMAGED)
    os.close(handle)
    result = Path(name)
    args = [*(command if command is not None else child_command()), str(source), kind, str(result)]
    job: procutil.Job | None = None
    proc: asyncio.subprocess.Process | None = None
    try:
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL, env=_child_env() if command is None else None,
                **procutil.hidden_kwargs(low_priority=True))
        except OSError as exc:
            log.warning("Couldn't start the program that reads files (%s).", exc.strerror or type(exc).__name__)
            return _failed(MSG_DAMAGED)
        job = procutil.Job(kill_on_close=True, memory_limit=EXTRACT_MEMORY)
        try:
            job.assign(proc.pid)
        except Exception:  # noqa: BLE001 - it still runs; the time limit still holds
            log.warning("Couldn't put the program that reads files into its job object", exc_info=True)
        if on_start is not None:
            on_start(proc.pid)
        try:
            code = await asyncio.wait_for(procutil.wait_exit(proc), timeout)
        except asyncio.TimeoutError:
            return _failed(MSG_TOO_SLOW)
        if code != 0:
            return _failed(MSG_DAMAGED)
        return await asyncio.to_thread(_read_result, result)
    finally:
        if proc is not None and proc.returncode is None:  # too slow, or the call was cancelled
            _kill(proc, job)
            with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError, OSError):
                await asyncio.wait_for(procutil.wait_exit(proc), 5)
        if job is not None:
            job.close()
        _remove(result)


def _kill(proc: asyncio.subprocess.Process, job: procutil.Job | None) -> None:
    try:
        if job is not None:
            job.terminate()
    except Exception:  # noqa: BLE001
        log.debug("Ending the job of the program that reads files failed", exc_info=True)
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.kill()
