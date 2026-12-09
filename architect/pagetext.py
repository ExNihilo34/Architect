"""A web page as readable text, with the standard library only.

``decode_html`` turns the bytes of a page into text; ``extract`` turns HTML into a title and the
text a person would read, with light structure small models read well (``# headings``,
``- list items``, ``| table | rows``). Link addresses are dropped: fewer tokens, and a page can
add no address of its choosing to what the model sees.

A page is outside text and may be built to waste time. A thread can't be stopped from outside,
so ``extract`` stops itself: the HTML is fed to the parser in pieces, and between two pieces it
checks a deadline and a cancel flag and raises. It never runs on the event loop
(``architect.tools.web.PageReader`` runs it in its own one-thread executor).

Pure: no network, no files, no imports from Architect. Making the text harmless against the
model's control tokens is not done here: whoever puts the text into a prompt passes it through
``architect.tools.defang`` / ``wrap_untrusted``.
"""

from __future__ import annotations

import codecs
import re
import time
from collections.abc import Callable
from html.parser import HTMLParser
from typing import NamedTuple

__all__ = ["MAX_HTML_CHARS", "ExtractCancelled", "Page", "clean_text", "decode_html", "extract"]

MAX_HTML_CHARS = 1_000_000  # only the first part of an oversized page is parsed
PIECE_CHARS = 65536  # how much the parser gets between two looks at the clock
JS_MIN_HTML = 5000  # "needs JavaScript": more HTML than this ...
JS_MAX_TEXT = 200  # ... and less text than this
MAX_TITLE = 200
_MAX_DEPTH = 256  # open tags that are tracked; a page nested deeper is hostile or broken


class Page(NamedTuple):
    title: str
    text: str
    needs_js: bool  # almost no text in a lot of HTML: the page builds itself with JavaScript


class ExtractCancelled(TimeoutError):
    """The caller's cancel flag was set while the page was being read."""


# ---------------------------------------------------------------------------
# Bytes to text
# ---------------------------------------------------------------------------

_META_CHARSET = re.compile(rb"""<meta[^>]{0,400}?charset\s*=\s*["']?\s*([A-Za-z0-9_.:-]{1,40})""", re.IGNORECASE)
# Labels that mean Windows-1252 in practice, as browsers read them.
_AS_CP1252 = {"iso-8859-1", "iso8859-1", "latin-1", "latin1", "l1", "ascii", "us-ascii", "windows-1252", "cp1252"}
# Codecs that are not a page's character set (they would turn the bytes into something else).
_NOT_CHARSETS = {"utf-7", "unicode-escape", "raw-unicode-escape", "idna", "punycode", "undefined", "mbcs", "oem",
                 "unicode-internal"}


def _codec(label: str | None) -> str | None:
    """The Python codec for a charset label, or None when the label is unusable or means UTF-8
    (which was tried already)."""
    if not label or not isinstance(label, str):
        return None
    name = label.strip().strip("\"'").lower().replace("_", "-")
    if not name or name in ("utf-8", "utf8"):
        return None
    if name in _AS_CP1252:
        return "cp1252"
    try:
        found = codecs.lookup(name)
    except (LookupError, ValueError):
        return None
    if not getattr(found, "_is_text_encoding", True) or found.name.replace("_", "-") in _NOT_CHARSETS:
        return None
    return found.name


def decode_html(body: bytes, charset: str | None) -> str:
    """The text of a page from its bytes. In this order: a byte-order mark; strict UTF-8 (bytes
    that are valid UTF-8 are UTF-8, whatever the labels say, which also repairs the common
    "labelled ISO-8859-1, really UTF-8" page); the charset of the Content-Type header; the
    page's own ``<meta charset>``; then Windows-1252, unless only a few bytes are bad (a page
    that was cut in the middle), which is read as UTF-8 with marks for the bad bytes."""
    if not body:
        return ""
    for bom, name in ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF32_LE, "utf-32-le"),
                      (codecs.BOM_UTF32_BE, "utf-32-be"), (codecs.BOM_UTF16_LE, "utf-16-le"),
                      (codecs.BOM_UTF16_BE, "utf-16-be")):
        if body.startswith(bom):
            return body[len(bom):].decode(name, "replace")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as exc:
        # Cut in the middle of its last character (the download stopped at the size limit): UTF-8
        # all the same, when the part before it shows that it is.
        if exc.end == len(body) and exc.start >= len(body) - 3 and not body[:exc.start].isascii():
            return body[:exc.start].decode("utf-8", "replace")
    meta = _META_CHARSET.search(body[:4096])
    for label in (charset, meta.group(1).decode("ascii", "replace") if meta else None):
        name = _codec(label)
        if name is None:
            continue
        try:
            return body.decode(name)
        except (UnicodeDecodeError, LookupError):
            continue
    text = body.decode("utf-8", "replace")
    if text.count("\ufffd") <= len(text) // 2000:
        return text
    return body.decode("cp1252", "replace")


# ---------------------------------------------------------------------------
# HTML to text
# ---------------------------------------------------------------------------

_VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source",
                   "track", "wbr"})
# Not part of what a person reads on the page: code, widgets, menus, forms.
_SKIP = frozenset({"script", "style", "noscript", "template", "svg", "canvas", "iframe", "object", "nav", "footer",
                   "aside", "form", "button", "select", "dialog", "menu", "textarea", "audio", "video"})
# What the second pass still skips (a page whose <nav> or <form> is never closed would
# otherwise lose everything after it).
_SKIP_LITTLE = frozenset({"script", "style", "noscript", "template", "svg"})
_HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
_BLOCK = frozenset({"p", "div", "section", "article", "main", "header", "ul", "ol", "table", "blockquote", "pre",
                    "dl", "dd", "dt", "tr", "li", "address", "fieldset", "figure", "figcaption", "details",
                    "summary", "caption", *_HEADINGS,
                    "title", "item", "entry", "channel", "description", "content", "subtitle"})  # feeds
_LINE = frozenset({"li", "tr", "dt", "dd"})  # blocks that follow each other without a blank line
# Two private characters stand in until the text is tidied (and are taken out of the page's own
# text): a space inside <pre>, so indentation is kept, and the line break around a list item or
# table row, so that "</li><li>" becomes one line break and not two.
_PRE_SPACE = "\ue000"
_SOFT_BREAK = "\ue001"
_PRIVATE = re.compile("[\ue000\ue001]")
# A start tag that ends an element nobody closed: tag -> (what it closes, where the search stops).
_IMPLIED_END = {
    "li": (frozenset({"li"}), frozenset({"ul", "ol", "menu"})),
    "dt": (frozenset({"dt", "dd"}), frozenset({"dl"})),
    "dd": (frozenset({"dt", "dd"}), frozenset({"dl"})),
    "tr": (frozenset({"tr", "td", "th"}), frozenset({"table"})),
    "td": (frozenset({"td", "th"}), frozenset({"tr", "table"})),
    "th": (frozenset({"td", "th"}), frozenset({"tr", "table"})),
    "option": (frozenset({"option"}), frozenset({"select", "datalist"})),
}
_P_ONLY = frozenset({"p"})
# What may stand inside <head>. Any other start tag means the head is over, closed or not.
_IN_HEAD = frozenset({"title", "meta", "link", "script", "style", "base", "noscript", "template", "head", "html"})
_HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.IGNORECASE)
_SPACES = re.compile(r"\s+")
# Zero-width, direction and Unicode "tag" characters (invisible carriers of hidden text), the
# byte-order mark, and control characters other than tab and line break.
_INVISIBLE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u061c\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff"
                        "\U000e0000-\U000e007f]")


class _Reader(HTMLParser):
    """Collects the readable text of a page. ``feed`` it pieces, then ``close``."""

    def __init__(self, skip: frozenset[str] = _SKIP) -> None:
        super().__init__(convert_charrefs=True)
        self.skip_tags = skip
        self.stack: list[tuple[str, bool, bool]] = []  # (tag, skipped, main)
        self.open: dict[str, int] = {}  # how many of each tag are on the stack
        self.skip = 0  # open elements that are skipped
        self.main = 0  # open <main> / <article> / role="main"
        self.pre = 0
        self.head = 0
        self.lost = 0  # open tags that were not tracked because the page nests absurdly deep
        self.title = ""
        self.in_title = False
        self.title_is_text = False  # a <title> inside the content (a feed's), not the page's own
        self.begun = False  # something other than head matter was seen
        self.og_title = ""
        self.all: list[str] = []
        self.core: list[str] = []

    # -- output ------------------------------------------------------------

    def _emit(self, text: str) -> None:
        self.all.append(text)
        if self.main:
            self.core.append(text)

    # -- the stack ---------------------------------------------------------

    def _pop_to(self, index: int) -> None:
        for tag, skipped, is_main in self.stack[index:]:
            self.open[tag] -= 1
            self.skip -= skipped
            self.main -= is_main
            self.pre -= tag == "pre"
            self.head -= tag == "head"
        del self.stack[index:]

    def _imply_end(self, tag: str) -> None:
        """Close what this start tag ends without saying so (<li> after <li>, a block after <p>)."""
        rule = _IMPLIED_END.get(tag)
        if rule is None and tag in _BLOCK:
            rule = (_P_ONLY, _BLOCK - _P_ONLY)
        if rule is None:
            return
        closes, stops = rule
        if not any(self.open.get(name) for name in closes):
            return
        for i in range(len(self.stack) - 1, max(-1, len(self.stack) - 33), -1):
            name = self.stack[i][0]
            if name in closes:
                self._pop_to(i)
                return
            if name in stops:
                return

    # -- parser events -----------------------------------------------------

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "meta":
            a = dict(attrs)
            if a.get("property") == "og:title" and not self.og_title:
                self.og_title = (a.get("content") or "").strip()
            return
        if tag not in _IN_HEAD:
            self.begun = True
        if tag in _VOID:
            if tag in ("br", "hr") and not self.skip and not self.head:
                self._emit("\n" if tag == "br" else "\n\n")
            return
        if self.head and tag not in _IN_HEAD:
            self._pop_to(next(i for i, entry in enumerate(self.stack) if entry[0] == "head"))
        self._imply_end(tag)
        a = dict(attrs)
        hidden = "hidden" in a or a.get("aria-hidden") == "true" or bool(_HIDDEN_STYLE.search(a.get("style") or ""))
        skipped = tag in self.skip_tags or hidden
        is_main = tag in ("main", "article") or a.get("role") == "main"
        if len(self.stack) >= _MAX_DEPTH:
            self.lost += 1
        else:
            self.stack.append((tag, skipped, is_main))
            self.open[tag] = self.open.get(tag, 0) + 1
            self.skip += skipped
            self.main += is_main
            self.pre += tag == "pre"
            self.head += tag == "head"
        if tag == "title" and not self.skip:
            self.in_title = True
            self.title_is_text = self.begun  # (a page may leave <head> out: its title is still no text)
        if self.skip or self.head or (tag == "title" and not self.title_is_text):
            return
        if tag in _BLOCK:
            self._emit(_SOFT_BREAK if tag in _LINE else "\n\n")
        if tag in _HEADINGS:
            self._emit("#" * _HEADINGS[tag] + " ")
        elif tag == "li":
            self._emit("- ")
        elif tag in ("td", "th"):
            self._emit(" | ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _VOID or tag == "meta":
            self.handle_starttag(tag, attrs)
        elif tag in _BLOCK and not self.skip and not self.head:  # <p/>: nothing opens
            self._emit("\n\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False
        if not self.open.get(tag):
            if self.lost and tag not in ("body", "html"):
                self.lost -= 1
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                self._pop_to(i)
                break
        if not self.skip and not self.head and tag in _BLOCK and not (tag == "title" and not self.title_is_text):
            self._emit(_SOFT_BREAK if tag in _LINE else "\n\n")

    def handle_data(self, data: str) -> None:
        if self.cdata_elem in ("script", "style"):  # code, however deep it is nested
            return
        if self.in_title and not self.skip:
            if not self.title:
                self.title = data.strip()
            if self.head or not self.title_is_text:
                return
        if self.skip or self.head:
            return
        data = _PRIVATE.sub("", data)
        if self.pre:
            self._emit(data.replace("\t", "    ").replace(" ", _PRE_SPACE))
        else:
            self._emit(_SPACES.sub(" ", data))

    def unknown_decl(self, data: str) -> None:  # <![CDATA[ ... ]]> in a feed
        if data.startswith("CDATA["):
            self.handle_data(data[6:])

    def handle_comment(self, data: str) -> None:  # (newer parsers hand CDATA over as a comment)
        if data.startswith("[CDATA[") and data.endswith("]]"):
            self.handle_data(data[7:-2])


def clean_text(text: str) -> str:
    """Text tidied for reading: no invisible or control characters, no trailing spaces, at most
    one blank line in a row."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    text = _INVISIBLE.sub("", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _tidy(parts: list[str]) -> str:
    text = re.sub("[ \t]*(?:" + _SOFT_BREAK + "[ \t]*)+", _SOFT_BREAK, "".join(parts))
    text = re.sub(_SOFT_BREAK + "(?=\n)|(?<=\n)" + _SOFT_BREAK, "", text).replace(_SOFT_BREAK, "\n")
    text = re.sub(r"[ \t]{2,}", " ", clean_text(text))
    text = re.sub(r"\n[ \t]+(?=\S)", "\n", text)
    text = re.sub(r"(?m)^(#{1,6}|-)[ \t]*$\n?", "", text)  # a heading or list item without words
    text = re.sub(_PRE_SPACE + r"+(?=\n|$)", "", text).replace(_PRE_SPACE, " ")
    return re.sub(r"\n{3,}", "\n\n", text).strip("\n").rstrip()


def _check(deadline: float | None, cancelled: Callable[[], bool] | None) -> None:
    if cancelled is not None and cancelled():
        raise ExtractCancelled("reading the page was cancelled")
    if deadline is not None and time.monotonic() > deadline:
        raise TimeoutError("the page took too long to read")


def _read(html: str, skip: frozenset[str], deadline: float | None,
          cancelled: Callable[[], bool] | None) -> tuple[str, str]:
    reader = _Reader(skip)
    try:
        for start in range(0, len(html), PIECE_CHARS):
            _check(deadline, cancelled)
            reader.feed(html[start:start + PIECE_CHARS])
        _check(deadline, cancelled)
        # What the parser still holds is something the page began and never finished. A tag,
        # comment or declaration left open at the end is dropped, as browsers and current
        # html.parser versions do. Python 3.12.10 (the last 3.12 with a Windows installer)
        # would instead read it as text, one "<" at a time, which takes minutes on a page
        # built of a million unfinished "<!": that close() can't be interrupted.
        if len(reader.rawdata) > 1 and reader.rawdata.startswith("<"):
            reader.rawdata = ""
        reader.close()
    except TimeoutError:
        raise
    except Exception:  # noqa: BLE001 - html.parser forgives a lot; never let a page break the tool
        pass
    _check(deadline, cancelled)
    whole, core = _tidy(reader.all), _tidy(reader.core)
    text = core if len(core) >= 500 and len(core) >= len(whole) * 0.25 else whole
    title = _SPACES.sub(" ", _INVISIBLE.sub("", reader.title or reader.og_title)).strip()
    return title[:MAX_TITLE].rstrip(), text


def extract(html: str, *, deadline: float | None = None,
            cancelled: Callable[[], bool] | None = None) -> Page:
    """The title and the readable text of an HTML page.

    Left out: scripts, styles, menus (``<nav>``, ``<footer>``, ``<aside>``), forms, hidden
    elements, comments, and every link address. The part inside ``<main>`` or ``<article>`` wins
    when it holds a fair share of the page. When that yields under 200 characters the page is
    read a second time with only scripts and styles left out (broken markup: an unclosed
    ``<nav>`` would hide everything after it). Only the first ``MAX_HTML_CHARS`` are parsed.

    ``deadline`` is a ``time.monotonic()`` value. When it has passed, ``TimeoutError`` is
    raised; when ``cancelled()`` turns true, ``ExtractCancelled`` (a ``TimeoutError``). Both are
    looked at between pieces of ``PIECE_CHARS``, so call this in a worker thread, never on the
    event loop."""
    if not isinstance(html, str):
        raise TypeError("extract() needs text; decode the bytes with decode_html() first")
    full = len(html)
    html = html[:MAX_HTML_CHARS]
    title, text = _read(html, _SKIP, deadline, cancelled)
    if len(text) < JS_MAX_TEXT:
        title2, text2 = _read(html, _SKIP_LITTLE, deadline, cancelled)
        if len(text2) > len(text):
            title, text = title or title2, text2
    return Page(title, text, needs_js=len(text) < JS_MAX_TEXT and full > JS_MIN_HTML)
