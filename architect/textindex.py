"""Cutting a text into passages and finding the passages that match a few words.

This is what lets a model work with project files that are too long to read at once:

* ``chunks`` cuts a text into passages of about 1,600 characters that overlap a little, and
  says where each one is ("page 3", "slide 2", "sheet Costs", the heading above it).
* ``Index`` ranks passages for a query with BM25, a plain keyword score. Words are lower-cased,
  accents are removed, English plurals and verb endings are folded together very lightly, and
  a term such as ``INV-1003`` is found whole and by its parts.
* ``parts`` cuts a text into the longer pieces that ``read_file`` hands out in order.

Honest limit: this is keyword search. A question that shares no word with the text, or that is
in another language than the text, finds nothing useful.

Pure: no files, no network, no imports from Architect. A text of five million characters is
indexed in a few seconds, so build an ``Index`` in a worker thread, never on the event loop.
"""

from __future__ import annotations

import bisect
import math
import re
import unicodedata
from collections import Counter
from typing import NamedTuple

__all__ = ["CHUNK_CHARS", "CHUNK_OVERLAP", "Chunk", "Index", "chunks", "parts", "places", "tokens"]

CHUNK_CHARS = 1600  # about 400 tokens of English prose
CHUNK_OVERLAP = 200
K1, B = 1.2, 0.75  # the usual BM25 constants
MAX_WHERE = 80  # characters of a heading that names a place


class Chunk(NamedTuple):
    text: str
    start: int  # where the passage begins in the text it was cut from
    where: str  # "page 3", "slide 2", "sheet Costs", the heading above it; "" when nothing says


# ---------------------------------------------------------------------------
# Places
# ---------------------------------------------------------------------------

# The marks architect.extract writes: "[page 3]" for a PDF, "## Slide 2" for a presentation and
# "## Sheet: Costs" for a workbook. A "#" heading names a place in every other kind of text.
_PLACE_RE = re.compile(
    r"^(?:\[page (\d{1,5})\]|## Slide (\d{1,5})|## Sheet: (\S[^\n]*)|#{1,6}[ \t]+(\S[^\n]*))[ \t]*$", re.MULTILINE)


def places(text: str, *, headings: bool = True) -> list[tuple[int, str]]:
    """Every place mark in ``text`` as (offset, name), in order. ``headings=False`` leaves
    ``#`` headings out: in program code and settings files a line that starts with ``#`` is a
    comment, not a heading."""
    out: list[tuple[int, str]] = []
    for match in _PLACE_RE.finditer(text):
        page, slide, sheet, heading = match.groups()
        if page:
            name = f"page {int(page)}"
        elif slide:
            name = f"slide {int(slide)}"
        elif sheet:
            name = "sheet " + " ".join(sheet.split())[:MAX_WHERE].rstrip()
        elif headings:
            name = " ".join(heading.rstrip("# \t").split())[:MAX_WHERE].rstrip()
            if not name:
                continue
        else:
            continue
        out.append((match.start(), name))
    return out


def _place_at(marks: list[tuple[int, str]], offsets: list[int], at: int, end: int) -> str:
    """The place that covers most of the text from ``at`` to ``end``; when no place is in force
    at ``at`` yet, the text before the first mark counts for that mark."""
    i = bisect.bisect_right(offsets, at)
    name = marks[i - 1][1] if i else ""
    since = at
    best, longest = "", -1
    while i < len(marks) and marks[i][0] < end:
        if name and marks[i][0] - since > longest:
            best, longest = name, marks[i][0] - since
        if not name:  # the text before the first mark: it belongs to the first place
            name = marks[i][1]
        else:
            name, since = marks[i][1], marks[i][0]
        i += 1
    if name and end - since > longest:
        best = name
    return best


# ---------------------------------------------------------------------------
# Cutting
# ---------------------------------------------------------------------------


def _cut(text: str, start: int, size: int, marks: tuple[str, ...]) -> int:
    """Where a piece of at most ``size`` characters that begins at ``start`` should end: after
    the last of ``marks`` (tried in order) in the second half of the window, else at the size."""
    end = start + size
    if end >= len(text):
        return len(text)
    for mark in marks:
        pos = text.rfind(mark, start + size // 2, end)
        if pos != -1:
            return pos + len(mark)
    return end


def chunks(text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP, *, headings: bool = True) -> list[Chunk]:
    """``text`` as passages of at most ``size`` characters. A passage ends at a blank line when
    there is one in its second half, else at a line break, a sentence end or a space; the next
    one begins ``overlap`` characters earlier, at a word. ``where`` names the place that covers
    most of each passage, not counting the words carried over from the passage before (see
    ``places``; ``headings`` is passed on)."""
    size = max(50, int(size))
    overlap = max(0, min(int(overlap), size // 2))
    marks = places(text, headings=headings)
    offsets = [offset for offset, _ in marks]
    out: list[Chunk] = []
    start, n = 0, len(text)
    while start < n:
        end = _cut(text, start, size, ("\n\n", "\n", ". ", " "))
        piece = text[start:end]
        if piece.strip():
            lead = len(piece) - len(piece.lstrip())
            # The words carried over from the passage before don't decide the place.
            probe = start if start == 0 else min(start + overlap, end - 1)
            out.append(Chunk(piece.strip(), start + lead, _place_at(marks, offsets, max(probe, start + lead), end)))
        if end >= n:
            break
        nxt = end - overlap
        if overlap:
            space = text.find(" ", nxt, end)  # begin the overlap at a word
            line = text.find("\n", nxt, end)
            cut = min((p for p in (space, line) if p != -1), default=-1)
            nxt = cut + 1 if cut != -1 else nxt
        start = max(nxt, start + 1)
    return out


def parts(text: str, size: int) -> list[tuple[int, int]]:
    """``text`` as pieces of at most ``size`` characters that follow each other without
    overlap, as (start, end) offsets: what ``read_file`` hands out as part 1, part 2 and so on.
    A piece ends at a blank line when there is one in its second half, else at a line break or
    a space. An empty text has one empty part."""
    size = max(200, int(size))
    out: list[tuple[int, int]] = []
    start, n = 0, len(text)
    while start < n and text[start].isspace():
        start += 1
    while start < n:
        end = _cut(text, start, size, ("\n\n", "\n", " "))
        stop = end
        while stop > start and text[stop - 1].isspace():
            stop -= 1
        if stop > start:
            out.append((start, stop))
        start = end
        while start < n and text[start].isspace():
            start += 1
    return out or [(0, 0)]


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------

_WORD = re.compile(r"[^\W_]+(?:[-'._/][^\W_]+)*", re.UNICODE)
_SPLIT = re.compile(r"[-'._/]")
_STOP = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "for", "if", "in", "into", "is", "it", "no", "not", "of",
    "on", "or", "such", "that", "the", "their", "then", "there", "these", "they", "this", "to", "was", "will", "with",
    "der", "die", "das", "und", "ist", "ein", "eine", "zu", "den", "von", "mit",
    "le", "la", "les", "de", "des", "et", "un", "une", "el", "los", "las", "y", "en", "que"})
_ES_AFTER = ("ss", "x", "ch", "sh", "z")  # "classes", "boxes", "churches": the plural adds "es"
_KEEP_DOUBLE = frozenset("lsz")


def _fold(text: str) -> str:
    """Lower case without accents, so "Café" matches "cafe" and "Über" matches "uber"."""
    text = text.casefold()
    if text.isascii():
        return text  # the usual case, and much faster
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def _stem(word: str) -> str:
    """A very light English stemmer, so that "invoices" finds "invoice", "priced" finds "price"
    and "running" finds "run". What comes out need not be a word; it only has to be the same
    for the forms of one word."""
    if len(word) < 4 or not word.isascii() or not word.isalpha():
        return word
    if word.endswith("ies") and len(word) > 4:
        word = word[:-3] + "y"
    elif word.endswith("es") and word[:-2].endswith(_ES_AFTER):
        word = word[:-2]
    elif word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]
    if len(word) <= 4:
        return word
    for ending in ("ing", "ed"):
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            word = word[:len(word) - len(ending)]
            if len(word) > 3 and word[-1] == word[-2] and word[-1] not in _KEEP_DOUBLE:
                word = word[:-1]  # "stopped" -> "stop"
            break
    if len(word) > 4 and word.endswith("e"):
        word = word[:-1]  # "price" and "pricing" meet at "pric"
    return word


def _unspaced(ch: str) -> bool:
    """A letter of a script that is written without spaces between words (Chinese, Japanese,
    Thai and their neighbours)."""
    code = ord(ch)
    return (0x3040 <= code <= 0x30FF or 0x3400 <= code <= 0x4DBF or 0x4E00 <= code <= 0x9FFF
            or 0xF900 <= code <= 0xFAFF or 0x0E00 <= code <= 0x0EFF or 0x20000 <= code <= 0x2FA1F)


def _pairs(word: str, out: list[str]) -> None:
    """A run without spaces can't be told into words here, so it is indexed as overlapping
    pairs of letters: a query that shares two letters in a row with the text finds it."""
    run: list[str] = []
    other: list[str] = []

    def flush_run() -> None:
        if len(run) == 1:
            out.append(run[0])
        out.extend(a + b for a, b in zip(run, run[1:], strict=False))
        run.clear()

    for ch in word:
        if _unspaced(ch):
            if other:
                out.append(_stem("".join(other)))
                other.clear()
            run.append(ch)
        else:
            flush_run()
            other.append(ch)
    flush_run()
    if other:
        out.append(_stem("".join(other)))


def tokens(text: str) -> list[str]:
    """The search terms of ``text``, in order and with repeats. The same function is used for
    the passages and for the query, which is all that matters about it."""
    out: list[str] = []
    for match in _WORD.finditer(_fold(text)):
        word = match.group()
        if word in _STOP:
            continue
        if not word.isascii() and any(_unspaced(ch) for ch in word):
            _pairs(word, out)
            continue
        out.append(_stem(word))
        if not word.isalnum():  # "INV-1003" is also found as "inv" and as "1003"
            out.extend(_stem(piece) for piece in _SPLIT.split(word)
                       if piece not in _STOP and (len(piece) > 1 or piece.isdigit()))
    return out


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------


class Index:
    """BM25 over passages (Okapi, with the score that never goes below zero). Built once from
    all passages of a project and then only read, so any thread may search it."""

    def __init__(self, docs: list[tuple[str, str]]):
        """``docs``: (title, text) per passage. The words of the title (the file name and the
        heading above the passage) count twice."""
        self.n = len(docs)
        self.postings: dict[str, list[tuple[int, int]]] = {}
        self.lengths: list[int] = []
        for i, (title, text) in enumerate(docs):
            terms = tokens(title) * 2 + tokens(text)
            self.lengths.append(len(terms))
            for term, count in Counter(terms).items():
                self.postings.setdefault(term, []).append((i, count))
        self.avg = (sum(self.lengths) / self.n) if self.n else 0.0

    def __len__(self) -> int:
        return self.n

    def search(self, query: str, k: int | None = 5) -> list[tuple[int, float]]:
        """The best ``k`` passages for ``query`` as (number of the passage, score), best first;
        every passage that shares a term with the query when ``k`` is None. Passages that share
        none are never returned."""
        scores: dict[int, float] = {}
        avg = self.avg or 1.0
        for term in set(tokens(query)):
            found = self.postings.get(term)
            if not found:
                continue
            idf = math.log(1 + (self.n - len(found) + 0.5) / (len(found) + 0.5))
            for i, count in found:
                norm = count + K1 * (1 - B + B * self.lengths[i] / avg)
                scores[i] = scores.get(i, 0.0) + idf * count * (K1 + 1) / norm
        ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        return ranked if k is None else ranked[:max(0, k)]
