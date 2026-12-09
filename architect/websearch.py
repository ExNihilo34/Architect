"""Web search for the model: the search services, the order they are tried in, and manners.

Order: the owner's own SearXNG (only when an address is set), then DuckDuckGo's no-JavaScript
page, then Mojeek's page, then Wikipedia's API. None needs a key or an account.

Each service has four outcomes: results; really no results (its own "no results" marker);
blocked (it turned Architect away); failed (could not connect, timed out, an answer nobody could
read). Blocked and failed move on to the next service. A service that blocked is left alone for
30 minutes; a failed connection never starts such a rest, and when every service failed to
connect the answer is "this PC is offline". Architect never tries again in disguise.

Manners: 2 seconds between two requests to one service, 30 searches an hour for the whole PC,
the first page of results only, and the same question within 10 minutes is answered from memory.

**User-Agent.** The two search pages (DuckDuckGo, Mojeek) are made for browsers and, by every
account, turn other programs away, so they are asked with a browser's User-Agent string, as
comparable local apps do (``SEARCH_BROWSER_UA``; ``Search.probe`` shows from the owner's PC
whether the honest name would work too). Everything else (Wikipedia, SearXNG, every page that
is read) gets the honest name, which contains ``netguard.FETCH_UA_MARK``. Nothing else
identifies Architect to the outside, and nothing but the query leaves the PC.

Queries and addresses are never written to the log (logs can be read by paired devices).
Search results are outside text: whoever puts them into a prompt defangs and wraps them
(``architect.tools.web`` does).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, NamedTuple, Protocol
from urllib.parse import parse_qs, quote, urlsplit

import aiohttp
from yarl import URL

from architect import __version__, netguard
from architect.pagetext import decode_html

__all__ = [
    "BROWSER_UA", "HONEST_UA", "MSG_DDG_BLOCKED", "MSG_OFFLINE", "MSG_SEARCH_LIMIT", "MSG_SEARXNG_DOWN",
    "MSG_SEARXNG_LIMITER", "MSG_SEARXNG_NO_JSON", "MSG_UNAVAILABLE", "SEARCH_BROWSER_UA", "DuckDuckGo", "Hit",
    "Mojeek", "Provider", "Search", "SearchBlocked", "SearchFailed", "SearchOutcome", "SearchUnavailable",
    "SearXNG", "Wikipedia", "clean_query", "clock_time", "guarded_session", "parse_duckduckgo", "parse_mojeek",
    "parse_searxng", "parse_wikipedia",
]

log = logging.getLogger(__name__)

# The honest name: every page read, Wikipedia and SearXNG see this. The gateway refuses a request
# that carries it (netguard.FETCH_UA_MARK), so a tool request can never arrive as the owner.
HONEST_UA = (f"Mozilla/5.0 (compatible; {netguard.FETCH_UA_MARK}{'.'.join(__version__.split('.')[:2])}; "
             "+https://github.com/ExNihilo34/Architect)")
# What the two search pages are asked with while SEARCH_BROWSER_UA is true: the string of a
# current browser, nothing more (no cookies, no imitation of anything else). One constant to
# bring up to date at a release.
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:140.0) Gecko/20100101 Firefox/140.0"
# True: DuckDuckGo and Mojeek get BROWSER_UA. Set it to False when the search probe shows that
# they also answer the honest name.
SEARCH_BROWSER_UA = True

MAX_QUERY = 200  # characters sent to a search service
MAX_RESULTS = 5  # per search
MAX_TITLE = 100  # characters of Hit.title
MAX_SNIPPET = 300  # characters of Hit.snippet
PACE_SECONDS = 2.0  # between two requests to one service
REST_SECONDS = 30 * 60.0  # a service that blocked is left alone this long
HOURLY_SEARCHES = 30  # for the whole PC
CACHE_SECONDS = 10 * 60.0
CACHE_ENTRIES = 50
PROVIDER_TIMEOUT = 10.0  # seconds for one request to a service
TEST_QUERY = "weather"  # "Test search" and the probe: one fixed, harmless word

MSG_OFFLINE = "This PC doesn't seem to be connected to the internet."
MSG_UNAVAILABLE = "Web search isn't available right now. Try again in a while."
MSG_DDG_BLOCKED = ("Web search isn't available right now: DuckDuckGo is refusing automated searches from this PC "
                   "for a while.")
MSG_SEARCH_LIMIT = "That's a lot of searches. Web search is taking a short break until {time}."
MSG_SEARXNG_NO_JSON = ('Your SearXNG doesn\'t allow JSON. Add "json" under "search: formats:" in its settings.yml '
                       "and restart it.")
MSG_SEARXNG_LIMITER = ('Your SearXNG\'s limiter is blocking Architect. Set "server: limiter: false" for a private '
                       "instance.")
MSG_SEARXNG_DOWN = "Your SearXNG: nothing answers at that address. Is it running?"
MSG_SEARXNG_ODD = "Your SearXNG: that address doesn't answer like SearXNG. Check it in Settings → Tools."


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Hit:
    """One search result, as the service gave it (outside text: not yet safe for a prompt)."""

    title: str
    url: str
    snippet: str


class SearchBlocked(Exception):
    """The service refuses for now (a block page, a refusing status, a redirect elsewhere)."""


class SearchFailed(Exception):
    """Anything else: no connection, too slow, an answer nobody could read.

    ``connect``: no connection could be made at all (when that is true of every service, the
    PC is offline). ``sentence``: a plain sentence for the owner when there is something he can
    do about it (his SearXNG's settings)."""

    def __init__(self, message: str = "", *, connect: bool = False, sentence: str = "") -> None:
        super().__init__(message or sentence or "search failed")
        self.connect = connect
        self.sentence = sentence


class SearchUnavailable(Exception):
    """No service gave an answer. ``message`` is the sentence for the user and the model."""

    def __init__(self, message: str, *, offline: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.offline = offline


class SearchOutcome(NamedTuple):
    hits: list[Hit]  # at most ``count``, addresses checked; empty: the service really found nothing
    provider_id: str
    provider_name: str
    wikipedia_only: bool  # only Wikipedia answered: say so


class Provider(Protocol):
    id: str
    name: str

    async def search(self, query: str, *, count: int, lang: str) -> list[Hit]:
        """Results (an empty list when the service really found nothing). Raises
        ``SearchBlocked`` or ``SearchFailed``."""
        ...


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

_INVISIBLE = re.compile("[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\U000e0000-\U000e007f]")


def clean_query(text: object) -> str:
    """What is sent to a search service: one line of at most 200 characters.

    Leading words that start with ``!`` or ``\\`` are taken out: DuckDuckGo would answer those
    with a redirect to another site, which would then receive the query. A ``!`` in front of a
    later word is dropped for the same reason (the word stays)."""
    if isinstance(text, (list, tuple)):
        text = text[0] if text else ""
    if not isinstance(text, str):
        text = "" if text is None or isinstance(text, (dict, bool)) else str(text)
    words = _INVISIBLE.sub(" ", text).split()
    while words and words[0][0] in "!\\":
        words.pop(0)
    words = [w.lstrip("!") for w in words]
    return " ".join(w for w in words if w)[:MAX_QUERY].rstrip()


def _squash(text: object, limit: int) -> str:
    """Outside text on one line, without invisible characters, at most ``limit`` characters."""
    if not isinstance(text, str):
        return ""
    out = " ".join(_INVISIBLE.sub(" ", text).split())
    if len(out) > limit:
        out = out[:max(0, limit - 3)].rstrip() + "..."
    return out


def clock_time(when: datetime) -> str:
    """A time of day as the sentences say it: ``14:30``."""
    return when.strftime("%H:%M")


def guarded_session() -> aiohttp.ClientSession:
    """The session for everything on the public internet, with the honest User-Agent."""
    return netguard.make_session(user_agent=HONEST_UA)


def _plain_session() -> aiohttp.ClientSession:
    return netguard.make_plain_session(user_agent=HONEST_UA)


def _failure(exc: BaseException) -> Exception:
    """What a failed request means for the chain."""
    if isinstance(exc, netguard.PrivateAddress):
        # The service's name leads to a private address: a sign-in page of a hotel network, a
        # DNS filter. As good as not connected.
        return SearchFailed("no route to the service", connect=True)
    if isinstance(exc, netguard.BlockedAddress):
        return SearchBlocked("redirected away")  # to another site, or in circles
    if isinstance(exc, (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError)):
        return SearchFailed("could not connect", connect=True)
    if isinstance(exc, asyncio.TimeoutError):
        return SearchFailed("timed out")
    return SearchFailed(type(exc).__name__)


# ---------------------------------------------------------------------------
# Parsers (pure functions over what a service sent)
# ---------------------------------------------------------------------------


class _Capture(HTMLParser):
    """An HTML parser that can collect the text of one element at a time."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._tag = ""
        self._depth = 0
        self._parts: list[str] = []
        self._done: Callable[[str], None] | None = None
        self.words: list[str] = []  # a little of the page's plain text, for marker sentences
        self._seen = 0

    def capture(self, tag: str, done: Callable[[str], None]) -> None:
        """Collect the text from here to the end of this ``tag``, then call ``done`` with it."""
        if self._done is None:
            self._tag, self._depth, self._parts, self._done = tag, 1, [], done

    def start(self, tag: str, attrs: dict[str, str]) -> None:
        """A start tag (for subclasses)."""

    def end(self, tag: str) -> None:
        """An end tag (for subclasses)."""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._done is not None and tag == self._tag:
            self._depth += 1
        self.start(tag, {k: v or "" for k, v in attrs})

    def handle_endtag(self, tag: str) -> None:
        if self._done is not None and tag == self._tag:
            self._depth -= 1
            if self._depth <= 0:
                done, self._done = self._done, None
                done(" ".join("".join(self._parts).split()))
        self.end(tag)

    def handle_data(self, data: str) -> None:
        if self.cdata_elem in ("script", "style"):
            return
        if self._done is not None:
            self._parts.append(data)
        if self._seen < 20000:
            self._seen += len(data)
            self.words.append(data)

    def text(self) -> str:
        return " ".join("".join(self.words).split())


def _parse(parser: _Capture, html: str) -> None:
    try:
        parser.feed(html[:1_000_000])
        parser.close()
    except Exception:  # noqa: BLE001 - a page must never break the search
        pass


_DDG_BLOCK_MARKS = ("anomaly-modal", "challenge-form", "bots use duckduckgo too")
_DDG_NONE_MARKS = ("no-results", "result--no-result")
_DDG_NONE_TEXT = re.compile(r"\bno\s+results(?:\s+found)?\b", re.IGNORECASE)


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _is_ddg(host: str) -> bool:
    return host == "duckduckgo.com" or host.endswith(".duckduckgo.com")


def _ddg_target(href: str) -> str:
    """The address a DuckDuckGo result link leads to: the ``uddg`` parameter of its redirect
    link (``//duckduckgo.com/l/?uddg=...``), or the link itself when it is a plain one. "" for
    an advertisement (``duckduckgo.com/y.js``), a link of DuckDuckGo's own and anything else."""
    href = href.strip()
    if href.startswith("//"):
        href = "https:" + href
    try:
        parts = urlsplit(href)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if not parts.scheme and not host and parts.path.startswith("/l/"):
        host = "duckduckgo.com"  # a redirect link without the host
    if _is_ddg(host):
        href = parse_qs(parts.query).get("uddg", [""])[0].strip()
        if href.startswith("//"):
            href = "https:" + href
        host = _host(href)
    return href if href.startswith(("http://", "https://")) and host and not _is_ddg(host) else ""


class _DuckDuckGoPage(_Capture):
    def __init__(self) -> None:
        super().__init__()
        self.hits: list[list[str]] = []  # [title, address, snippet] found by the known classes
        self.links: list[tuple[str, str]] = []  # (address, text) of every other result link: the fallback
        self.blocked = False
        self.none = False

    def start(self, tag: str, attrs: dict[str, str]) -> None:
        names = attrs.get("class", "").split()
        marks = (attrs.get("class", "") + " " + attrs.get("id", "")).lower()
        if any(mark in marks for mark in _DDG_BLOCK_MARKS):
            self.blocked = True
        if any(mark in marks for mark in _DDG_NONE_MARKS):
            self.none = True
        if "result__snippet" in names:
            if self.hits and not self.hits[-1][2]:
                hit = self.hits[-1]
                self.capture(tag, lambda text: hit.__setitem__(2, text))
            return
        if tag != "a":
            return
        address = _ddg_target(attrs.get("href", ""))
        if not address:
            return
        if "result__a" in names:
            entry = ["", address, ""]
            self.hits.append(entry)
            self.capture("a", lambda text: entry.__setitem__(0, text))
        else:
            self.capture("a", lambda text: self.links.append((address, text)))


def _looks_like_address(text: str, address: str) -> bool:
    """True for the link text that only repeats the address (``example.org/blog/post``)."""
    shown = text.replace(" ", "").lower()
    return not shown or shown.startswith(("http:", "https:", "www.", _host(address).removeprefix("www.")))


def parse_duckduckgo(html: str) -> list[Hit] | None:
    """The results of DuckDuckGo's no-JavaScript page. ``None``: a block page, or a page that
    can't be read; ``[]``: the page says it found nothing.

    The known classes are tried first (``result__a`` for the title link, ``result__snippet``).
    When they yield nothing, the fallback needs no class names: every link that carries its
    target in a ``uddg`` parameter, without duplicates, advertisements and DuckDuckGo's own
    links. The first text of such a link that is not just the address is the title, the next
    one the snippet (which may be lost)."""
    page = _DuckDuckGoPage()
    _parse(page, html)
    if page.blocked or _DDG_BLOCK_MARKS[2] in page.text().lower():
        return None
    hits = [Hit(title, address, snippet) for title, address, snippet in page.hits]
    if not hits:
        found: dict[str, list[str]] = {}
        for address, text in page.links:
            words = found.setdefault(address, [])
            if not _looks_like_address(text, address) and text not in words:
                words.append(text)
        hits = [Hit(words[0] if words else "", address, words[1] if len(words) > 1 else "")
                for address, words in found.items()]
    if hits:
        return hits[:30]
    if page.none or _DDG_NONE_TEXT.search(page.text()):
        return []
    return None


def duckduckgo_blocked(html: str) -> bool:
    """True when the page is DuckDuckGo's "are you a robot" page."""
    low = html[:1_000_000].lower()
    return any(mark in low for mark in _DDG_BLOCK_MARKS)


_MOJEEK_NONE = re.compile(r"no pages found|no results found|did not match any|didn't match any", re.IGNORECASE)
_MOJEEK_BLOCK = re.compile(r"automated quer|unusual traffic|are you a robot|captcha", re.IGNORECASE)


class _MojeekPage(_Capture):
    def __init__(self) -> None:
        super().__init__()
        self.hits: list[list[str]] = []
        self.lists: list[bool] = []  # open <ul>s: is it a results list?
        self.h2 = 0

    def start(self, tag: str, attrs: dict[str, str]) -> None:
        names = attrs.get("class", "").split()
        if tag == "ul":
            self.lists.append(any("results" in name for name in names))
        elif tag == "h2":
            self.h2 += 1
        elif not any(self.lists):
            return
        elif tag == "a" and self.h2 and attrs.get("href", "").startswith(("http://", "https://")):
            entry = ["", attrs["href"].strip(), ""]
            self.hits.append(entry)
            self.capture("a", lambda text: entry.__setitem__(0, text))
        elif tag == "p" and "s" in names and self.hits and not self.hits[-1][2]:
            hit = self.hits[-1]
            self.capture("p", lambda text: hit.__setitem__(2, text))

    def end(self, tag: str) -> None:
        if tag == "ul" and self.lists:
            self.lists.pop()
        elif tag == "h2" and self.h2:
            self.h2 -= 1


def parse_mojeek(html: str) -> list[Hit] | None:
    """The results of Mojeek's page (``ul.results… > li``: the link in the ``h2``, the snippet in
    ``p.s``). ``None``: a block page, or a page that can't be read; ``[]``: it found nothing."""
    page = _MojeekPage()
    _parse(page, html)
    hits = [Hit(title, url, snippet) for title, url, snippet in page.hits]
    if hits:
        return hits[:30]
    text = page.text()
    if _MOJEEK_BLOCK.search(text):
        return None
    return [] if _MOJEEK_NONE.search(text) else None


def parse_searxng(obj: object) -> list[Hit]:
    """The results in a SearXNG JSON answer (``{"results": [{"url", "title", "content"}]}``)."""
    if not isinstance(obj, dict) or not isinstance(obj.get("results"), list):
        raise ValueError("not a SearXNG answer")
    hits = []
    for entry in obj["results"][:50]:
        if isinstance(entry, dict) and isinstance(entry.get("url"), str) and entry["url"]:
            title, content = entry.get("title"), entry.get("content")
            hits.append(Hit(title if isinstance(title, str) else "", entry["url"],
                            content if isinstance(content, str) else ""))
    return hits


_TAGS = re.compile(r"<[^>]{0,200}>")
_WIKI_LANG = re.compile(r"[a-z]{2,3}(?:-[a-z0-9]{1,12})?")


def wikipedia_lang(lang: object) -> str:
    """A language that is safe as the first label of a Wikipedia host name; ``en`` otherwise."""
    lang = lang.strip().lower().replace("_", "-") if isinstance(lang, str) else ""
    return lang if _WIKI_LANG.fullmatch(lang) else "en"


def parse_wikipedia(obj: object, lang: str) -> list[Hit]:
    """The results in a MediaWiki search answer (``{"query": {"search": [{"title", "snippet"}]}}``),
    with each page's address built from its title."""
    if not isinstance(obj, dict) or "error" in obj:
        raise ValueError("not a search answer")
    found = obj.get("query", {}).get("search") if isinstance(obj.get("query"), dict) else None
    if not isinstance(found, list):
        raise ValueError("not a search answer")
    host = f"{wikipedia_lang(lang)}.wikipedia.org"
    hits = []
    for entry in found[:50]:
        if isinstance(entry, dict) and isinstance(entry.get("title"), str) and entry["title"].strip():
            title = entry["title"].strip()
            snippet = entry.get("snippet") if isinstance(entry.get("snippet"), str) else ""
            address = f"https://{host}/wiki/" + quote(title.replace(" ", "_"), safe="/:@!$*,;()'~")
            hits.append(Hit(title, address, unescape(_TAGS.sub("", snippet))))
    return hits


# ---------------------------------------------------------------------------
# The services
# ---------------------------------------------------------------------------


def _search_ua() -> str:
    return BROWSER_UA if SEARCH_BROWSER_UA else HONEST_UA


class _Service:
    """What the services share: one request, one reading of the answer."""

    id = ""
    name = ""
    label = ""  # how Settings names it ("Your SearXNG"); the name when empty
    probe_uas: tuple[str, ...] = ("honest",)  # which User-Agent strings the probe tries
    suffix = ".html"  # of a page the probe saves

    def __init__(self, session: Callable[[], aiohttp.ClientSession]) -> None:
        self._session = session

    async def request(self, query: str, *, lang: str, user_agent: str | None = None) -> netguard.Fetched:
        raise NotImplementedError

    def read(self, got: netguard.Fetched, lang: str) -> list[Hit]:
        """The hits in an answer. Raises ``SearchBlocked`` or ``SearchFailed``."""
        raise NotImplementedError

    async def search(self, query: str, *, count: int, lang: str) -> list[Hit]:
        try:
            got = await self.request(query, lang=lang)
        except asyncio.CancelledError:
            raise
        except (SearchBlocked, SearchFailed):
            raise
        except (OSError, asyncio.TimeoutError, aiohttp.ClientError, ValueError) as exc:
            raise _failure(exc) from None
        return self.read(got, lang)


class DuckDuckGo(_Service):
    id = "duckduckgo"
    name = "DuckDuckGo"
    probe_uas = ("browser", "honest")

    def __init__(self, session: Callable[[], aiohttp.ClientSession],
                 url: str = "https://html.duckduckgo.com/html/") -> None:
        super().__init__(session)
        self.url = url

    async def request(self, query: str, *, lang: str, user_agent: str | None = None) -> netguard.Fetched:
        origin = str(URL(self.url).origin()) + "/"
        # The first page only: asking for a second one without its token gets an immediate block.
        return await netguard.fetch(
            self._session(), self.url, method="POST", data={"q": query, "b": "", "kl": "wt-wt"},
            headers={"User-Agent": user_agent or _search_ua(), "Referer": origin},
            same_host_only=True, timeout=PROVIDER_TIMEOUT, max_bytes=1_000_000)

    def read(self, got: netguard.Fetched, lang: str) -> list[Hit]:
        if got.status >= 500:
            raise SearchFailed(f"status {got.status}")
        if got.status != 200:
            raise SearchBlocked(f"status {got.status}")
        html = decode_html(got.body, got.charset)
        hits = parse_duckduckgo(html)
        if hits is None:
            if duckduckgo_blocked(html):
                raise SearchBlocked("block page")
            raise SearchFailed("the page could not be read")
        return hits


class Mojeek(_Service):
    id = "mojeek"
    name = "Mojeek"
    probe_uas = ("browser", "honest")

    def __init__(self, session: Callable[[], aiohttp.ClientSession],
                 url: str = "https://www.mojeek.com/search") -> None:
        super().__init__(session)
        self.url = url

    async def request(self, query: str, *, lang: str, user_agent: str | None = None) -> netguard.Fetched:
        return await netguard.fetch(
            self._session(), str(URL(self.url).with_query({"q": query})),
            headers={"User-Agent": user_agent or _search_ua()},
            same_host_only=True, timeout=PROVIDER_TIMEOUT, max_bytes=1_000_000)

    def read(self, got: netguard.Fetched, lang: str) -> list[Hit]:
        if got.status in (401, 403, 418, 429):
            raise SearchBlocked(f"status {got.status}")
        if got.status != 200:
            raise SearchFailed(f"status {got.status}")
        html = decode_html(got.body, got.charset)
        hits = parse_mojeek(html)
        if hits is None:
            if _MOJEEK_BLOCK.search(html[:200_000]):
                raise SearchBlocked("block page")
            raise SearchFailed("the page could not be read")
        return hits


class Wikipedia(_Service):
    id = "wikipedia"
    name = "Wikipedia"
    suffix = ".json"

    def __init__(self, session: Callable[[], aiohttp.ClientSession],
                 url: str = "https://{lang}.wikipedia.org/w/api.php") -> None:
        super().__init__(session)
        self.url = url

    async def request(self, query: str, *, lang: str, user_agent: str | None = None) -> netguard.Fetched:
        address = URL(self.url.format(lang=wikipedia_lang(lang))).with_query({
            "action": "query", "list": "search", "srsearch": query, "srlimit": str(MAX_RESULTS),
            "srprop": "snippet", "format": "json", "formatversion": "2"})
        return await netguard.fetch(
            self._session(), str(address), headers={"User-Agent": HONEST_UA, "Accept": "application/json"},
            same_host_only=True, timeout=PROVIDER_TIMEOUT, max_bytes=1_000_000)

    def read(self, got: netguard.Fetched, lang: str) -> list[Hit]:
        if got.status in (403, 429):
            raise SearchBlocked(f"status {got.status}")
        if got.status != 200:
            raise SearchFailed(f"status {got.status}")
        try:
            return parse_wikipedia(json.loads(got.body.decode("utf-8", "replace")), lang)
        except ValueError:
            raise SearchFailed("the answer could not be read") from None


class SearXNG(_Service):
    """The owner's own SearXNG. The one request that may go to this PC or the home network,
    which is why its address is a setting only the PC itself may change. It gets a plain
    session of its own, follows no redirect, reads JSON only and at most 1 MB; its results are
    outside text like all others."""

    id = "searxng"
    name = "SearXNG"
    label = "Your SearXNG"
    suffix = ".json"

    def __init__(self, session: Callable[[], aiohttp.ClientSession], address: Callable[[], str]) -> None:
        super().__init__(session)
        self._address = address

    def endpoint(self) -> URL:
        base = URL(self._address().strip())
        path = base.path.rstrip("/")
        return base.with_path(path if path.endswith("/search") else path + "/search")

    async def request(self, query: str, *, lang: str, user_agent: str | None = None) -> netguard.Fetched:
        try:
            address = self.endpoint()
            return await netguard.fetch_plain(
                self._session(), address, max_bytes=1_000_000, timeout=PROVIDER_TIMEOUT,
                params={"q": query, "format": "json", "pageno": "1", "safesearch": "0"},
                headers={"User-Agent": HONEST_UA, "Accept": "application/json"})
        except asyncio.CancelledError:
            raise
        except (OSError, asyncio.TimeoutError, aiohttp.ClientError, ValueError):
            raise SearchFailed("could not connect", sentence=MSG_SEARXNG_DOWN) from None

    def read(self, got: netguard.Fetched, lang: str) -> list[Hit]:
        if got.status == 403:
            raise SearchFailed("JSON is not allowed", sentence=MSG_SEARXNG_NO_JSON)
        if got.status == 429:
            raise SearchFailed("the limiter said no", sentence=MSG_SEARXNG_LIMITER)
        if got.status != 200 or got.content_type != "application/json" or got.cut:
            raise SearchFailed(f"status {got.status}", sentence=MSG_SEARXNG_ODD)
        try:
            return parse_searxng(json.loads(got.body.decode("utf-8", "replace")))
        except ValueError:
            raise SearchFailed("the answer could not be read", sentence=MSG_SEARXNG_ODD) from None


# ---------------------------------------------------------------------------
# The chain
# ---------------------------------------------------------------------------


@dataclass
class _Health:
    state: str = "unknown"  # "ok" | "resting" | "unknown" | "error"
    until: float = 0.0  # resting: on the clock of Search
    connect: bool = False  # error: no connection could be made
    sentence: str = ""  # error: a sentence of its own
    rested: bool = False  # it has rested before


class Search:
    """Searches the web through the chain of services. One object for the whole PC: it holds
    the pacing, the rests, the hourly limit and the memory of recent answers.

    ``session_factory`` makes the session for the public internet (``guarded_session`` by
    default; it must come from ``netguard.make_session``). ``searxng_url`` returns the setting
    ``searxngUrl`` ("" = none). ``clock`` is a monotonic clock. The rest is for tests:
    ``providers`` replaces DuckDuckGo, Mojeek and Wikipedia, ``sleep`` and ``now`` (the time of
    day) go with a fake clock."""

    def __init__(self, *, session_factory: Callable[[], aiohttp.ClientSession] | None = None,
                 searxng_url: Callable[[], str] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 plain_session_factory: Callable[[], aiohttp.ClientSession] | None = None,
                 providers: Sequence[Provider] | None = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 now: Callable[[], datetime] = datetime.now) -> None:
        self._session_factory = session_factory or guarded_session
        self._plain_factory = plain_session_factory or _plain_session
        self._searxng_url = searxng_url or (lambda: "")
        self._clock = clock
        self._sleep = sleep
        self._now = now
        self._session: aiohttp.ClientSession | None = None
        self._plain: aiohttp.ClientSession | None = None
        self._searxng = SearXNG(self._get_plain, self._searxng_url)
        self._searxng_seen = ""
        self._providers: list[Provider] = list(providers) if providers is not None else [
            DuckDuckGo(self._get_session), Mojeek(self._get_session), Wikipedia(self._get_session)]
        self._health: dict[str, _Health] = {}
        self._next_at: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._recent: deque[float] = deque()  # when the searches of the last hour were made
        self._cache: OrderedDict[tuple[str, str, int], tuple[float, SearchOutcome]] = OrderedDict()

    # -- sessions ----------------------------------------------------------

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = self._session_factory()
        return self._session

    def _get_plain(self) -> aiohttp.ClientSession:
        if self._plain is None or self._plain.closed:
            self._plain = self._plain_factory()
        return self._plain

    async def close(self) -> None:
        for session in (self._session, self._plain):
            if session is not None and not session.closed:
                await session.close()
        self._session = self._plain = None

    # -- the chain ---------------------------------------------------------

    def _chain(self) -> list[Provider]:
        address = (self._searxng_url() or "").strip()
        if address != self._searxng_seen:  # another address: what was known about the old one is void
            self._searxng_seen = address
            self._health.pop(self._searxng.id, None)
        return ([self._searxng] if address else []) + self._providers

    def _state(self, provider: Provider) -> _Health:
        return self._health.setdefault(provider.id, _Health())

    def _resting(self, provider: Provider) -> bool:
        health = self._state(provider)
        if health.state == "resting" and self._clock() >= health.until:
            self._health[provider.id] = _Health(rested=True)
            return False
        return health.state == "resting"

    async def _ask(self, provider: Provider, query: str, count: int, lang: str) -> list[Hit]:
        """One paced request to one service; its health is noted. Raises SearchBlocked / SearchFailed."""
        lock = self._locks.setdefault(provider.id, asyncio.Lock())
        async with lock:
            wait = self._next_at.get(provider.id, 0.0) - self._clock()
            if wait > 0:
                await self._sleep(wait)
            try:
                hits = await provider.search(query, count=count, lang=lang)
            except SearchBlocked:
                self._health[provider.id] = _Health("resting", until=self._clock() + REST_SECONDS, rested=True)
                log.info("Web search: %s turned Architect away; resting for %d minutes.", provider.id,
                         int(REST_SECONDS // 60))
                raise
            except SearchFailed as exc:
                self._health[provider.id] = _Health("error", connect=exc.connect, sentence=exc.sentence)
                log.info("Web search: %s did not answer (%s).", provider.id,
                         "no connection" if exc.connect else "failed")
                raise
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # a bug in a provider must not end the reply
                self._health[provider.id] = _Health("error")
                log.warning("Web search: %s failed unexpectedly (%s).", provider.id, type(exc).__name__)
                raise SearchFailed(type(exc).__name__) from None
            finally:
                self._next_at[provider.id] = self._clock() + PACE_SECONDS
            self._health[provider.id] = _Health("ok")
            return hits

    @staticmethod
    def _select(hits: Sequence[Hit], count: int) -> list[Hit]:
        """At most ``count`` hits with public addresses, one per site where possible."""
        good: list[tuple[str, Hit]] = []
        seen: set[str] = set()
        for hit in hits:
            if not isinstance(hit, Hit) or not isinstance(hit.url, str):
                continue
            try:
                address = netguard.check_url(hit.url.strip())
            except netguard.BlockedAddress:
                continue  # not public http or https: never shown, never opened
            url = str(address)
            if url in seen:
                continue
            seen.add(url)
            site = (address.raw_host or "").lower().removeprefix("www.")
            good.append((site, Hit(_squash(hit.title, MAX_TITLE) or site, url, _squash(hit.snippet, MAX_SNIPPET))))
        picked: list[int] = []
        sites: set[str] = set()
        for i, (site, _hit) in enumerate(good):
            if site not in sites and len(picked) < count:
                sites.add(site)
                picked.append(i)
        for i in range(len(good)):  # fewer sites than places: fill up in the service's order
            if len(picked) >= count:
                break
            if i not in picked:
                picked.append(i)
        return [good[i][1] for i in sorted(picked)]

    def _until(self, at: float) -> datetime:
        """The time of day at which the clock of this object reaches ``at`` (to the full minute)."""
        when = self._now() + timedelta(seconds=max(0.0, at - self._clock()))
        if when.second or when.microsecond:
            when = when.replace(second=0, microsecond=0) + timedelta(minutes=1)
        return when

    async def search(self, query: str, *, count: int = MAX_RESULTS, lang: str = "en") -> SearchOutcome:
        """Search the web. An outcome without hits means the service really found nothing.
        Raises ``SearchUnavailable`` (with the sentence to show) when no service answered, or
        when the PC has made its searches for this hour."""
        query = clean_query(query)
        if not query:
            return SearchOutcome([], "", "", False)
        count = max(1, min(int(count), MAX_RESULTS))
        now = self._clock()
        key = (" ".join(query.casefold().split()), lang, count)
        cached = self._cache.get(key)
        if cached is not None and now - cached[0] < CACHE_SECONDS:
            return cached[1]
        while self._recent and now - self._recent[0] >= 3600.0:
            self._recent.popleft()
        if len(self._recent) >= HOURLY_SEARCHES:
            raise SearchUnavailable(MSG_SEARCH_LIMIT.format(time=clock_time(self._until(self._recent[0] + 3600.0))))
        self._recent.append(now)
        tried: list[tuple[Provider, Exception | None]] = []  # None: resting, not asked
        for provider in self._chain():
            if self._resting(provider):
                tried.append((provider, None))
                continue
            try:
                hits = await self._ask(provider, query, count, lang)
            except (SearchBlocked, SearchFailed) as exc:
                tried.append((provider, exc))
                continue
            outcome = SearchOutcome(self._select(hits, count), provider.id, provider.name,
                                    wikipedia_only=provider.id == "wikipedia")
            self._cache[key] = (self._clock(), outcome)
            self._cache.move_to_end(key)
            while len(self._cache) > CACHE_ENTRIES:
                self._cache.popitem(last=False)
            return outcome
        raise self._unavailable(tried)

    @staticmethod
    def _unavailable(tried: Sequence[tuple[Provider, Exception | None]]) -> SearchUnavailable:
        """The one sentence for "no service answered"."""
        internet = [exc for provider, exc in tried if provider.id != SearXNG.id and exc is not None]
        if internet and all(isinstance(exc, SearchFailed) and exc.connect for exc in internet):
            return SearchUnavailable(MSG_OFFLINE, offline=True)
        for provider, exc in tried:  # the owner's own service says what to change: the most useful sentence
            if provider.id == SearXNG.id and isinstance(exc, SearchFailed) and exc.sentence in (
                    MSG_SEARXNG_NO_JSON, MSG_SEARXNG_LIMITER):
                return SearchUnavailable(exc.sentence)
        for provider, exc in tried:
            if provider.id == DuckDuckGo.id and (exc is None or isinstance(exc, SearchBlocked)):
                return SearchUnavailable(MSG_DDG_BLOCKED)
        return SearchUnavailable(MSG_UNAVAILABLE)

    # -- health, "Test search", the probe ----------------------------------

    def health(self) -> list[dict[str, Any]]:
        """One entry per service in the order they are tried (``schema.WebProvider``):
        ``{"id", "name", "state": "ok" | "resting" | "unknown" | "error", "message", "until"}``."""
        out = []
        for provider in self._chain():
            self._resting(provider)  # (a rest that is over ends here)
            health = self._state(provider)
            label = getattr(provider, "label", "") or provider.name
            until = ""
            if health.state == "ok":
                message = f"{label}: working"
            elif health.state == "resting":
                when = self._until(health.until)
                until = when.astimezone().isoformat(timespec="seconds")
                message = f"{label}: resting until {clock_time(when)} (it refused automated searches)"
            elif health.state == "error":
                message = health.sentence or (f"{label}: couldn't be reached" if health.connect
                                              else f"{label}: didn't work the last time")
            else:
                message = f"{label}: not tried again yet" if health.rested else f"{label}: not tried yet"
            out.append({"id": provider.id, "name": provider.name, "state": health.state, "message": message,
                        "until": until})
        return out

    def offline(self) -> bool:
        """True when every internet service that was last tried could not even be reached."""
        states = [self._state(p) for p in self._chain() if p.id != SearXNG.id]
        errors = [h for h in states if h.state == "error"]
        return bool(errors) and all(h.connect for h in errors) and not any(h.state == "ok" for h in states)

    async def test(self) -> list[dict[str, Any]]:
        """"Test search": one live query per service, then ``health()``. A service that is
        resting is not asked (that would only lengthen its rest). Not counted as searches."""
        async def one(provider: Provider) -> None:
            if not self._resting(provider):
                try:
                    await self._ask(provider, TEST_QUERY, 3, "en")
                except (SearchBlocked, SearchFailed):
                    pass

        await asyncio.gather(*(one(provider) for provider in self._chain()))
        return self.health()

    async def probe(self, save_dir: Path | None = None) -> list[dict[str, Any]]:
        """What each service answers to one fixed query, for the test report and for upkeep:
        the two search pages are asked with the browser's User-Agent string and with the honest
        one. One entry per request: ``{"id", "name", "ua": "browser" | "honest", "status",
        "results", "blocked", "error", "saved"}`` (``status`` None when nothing came back).
        With ``save_dir`` the raw answers are saved there (they hold nothing personal: the
        query is fixed and no cookie is sent). A resting service is not asked."""
        if save_dir is not None:
            await asyncio.to_thread(save_dir.mkdir, parents=True, exist_ok=True)
        out: list[dict[str, Any]] = []
        for provider in self._chain():
            if not isinstance(provider, _Service):
                continue
            for ua in provider.probe_uas:
                entry: dict[str, Any] = {"id": provider.id, "name": provider.name, "ua": ua, "status": None,
                                         "results": 0, "blocked": False, "error": "", "saved": ""}
                out.append(entry)
                if self._resting(provider):
                    entry["error"] = "resting"
                    continue
                lock = self._locks.setdefault(provider.id, asyncio.Lock())
                async with lock:
                    wait = self._next_at.get(provider.id, 0.0) - self._clock()
                    if wait > 0:
                        await self._sleep(wait)
                    try:
                        got = await provider.request(TEST_QUERY, lang="en",
                                                     user_agent=BROWSER_UA if ua == "browser" else HONEST_UA)
                    except asyncio.CancelledError:
                        raise
                    except SearchFailed as exc:
                        entry["error"] = str(exc)
                        continue
                    except (OSError, asyncio.TimeoutError, aiohttp.ClientError, ValueError) as exc:
                        failure = _failure(exc)
                        entry["blocked"] = isinstance(failure, SearchBlocked)
                        entry["error"] = str(failure)
                        continue
                    finally:
                        self._next_at[provider.id] = self._clock() + PACE_SECONDS
                entry["status"] = got.status
                try:
                    entry["results"] = len(provider.read(got, "en"))
                except SearchBlocked as exc:
                    entry["blocked"], entry["error"] = True, str(exc)
                    if ua == "browser" or len(provider.probe_uas) == 1:
                        # What a real search would have met: rest, as after a real search.
                        self._health[provider.id] = _Health("resting", until=self._clock() + REST_SECONDS,
                                                            rested=True)
                except SearchFailed as exc:
                    entry["error"] = str(exc)
                if save_dir is not None and got.body:
                    name = f"{provider.id}-{ua}{provider.suffix}"
                    await asyncio.to_thread((save_dir / name).write_bytes, got.body)
                    entry["saved"] = name
        return out
