"""The network guard: which addresses Architect's tools may open on the model's behalf.

Why it matters more here than usual: the gateway trusts a request from a program of the same
Windows user on this PC, and Architect's own page reader is such a program. A page read that
reached ``http://127.0.0.1:8686/api/...`` would arrive as the owner. So the tools may only talk
to the public internet: never this PC, the home network or Tailscale.

This file holds the pure address rules (``is_public_address``, ``check_url``); the gateway uses
them too, for picture addresses in ``/v1`` requests. The resolver, the session and ``fetch``
(the only code that opens web connections for tools) build on them:

* ``check_url`` vets the address itself, and every redirect target, before anything is sent.
* ``PublicOnlyResolver`` vets the addresses a name resolves to. aiohttp connects to exactly the
  addresses its resolver returned, so a DNS server that answers "public" first and "127.0.0.1"
  a moment later (rebinding) gets no second answer. aiohttp never asks its resolver about an
  IP literal, which is why both layers exist.
* ``make_session`` builds the one kind of session tools may use: no cookies, no system proxy
  (a proxy would do the name lookup itself and the checks would see nothing), short timeouts.
* ``fetch`` follows redirects by hand, one checked hop at a time, and cuts the body at a size.

One exception, on purpose: the owner's own SearXNG may live on this PC or the home network, so
it is asked through ``make_plain_session`` / ``fetch_plain``, which check nothing and follow no
redirect. Its address is a setting only the PC itself may change.
"""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import re
import socket
import ssl
import sys
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple
from urllib.parse import urljoin

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import DefaultResolver
from yarl import URL

__all__ = [
    "FETCH_UA_MARK", "BlockedAddress", "Fetched", "ForeignRedirect", "PrivateAddress", "PublicOnlyResolver",
    "TooManyRedirects", "check_url", "fetch", "fetch_plain", "is_public_address", "make_plain_session",
    "make_session",
]

# Part of the honest User-Agent of every request the tools send ("ArchitectLocalAI/2.0 ..."). The
# gateway refuses a request that carries it: if a page read ever reached Architect's own ports, it
# would arrive as a stranger, not as the owner.
FETCH_UA_MARK = "ArchitectLocalAI/"

MAX_URL_LENGTH = 2000
ALLOWED_PORTS = (80, 443)

# Everything that is not the public internet. ``is_global`` covers most of it already; the list
# says it plainly and adds what ``is_global`` lets through or what embeds an IPv4 address.
_BLOCKED = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10",  # this network; private; Tailscale and carrier NAT
    "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24",
    "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
    "::/96", "::ffff:0:0/96",  # unspecified, loopback and "IPv4-compatible" (::127.0.0.1); IPv4-mapped
    "64:ff9b::/96", "64:ff9b:1::/48",  # NAT64
    "100::/64", "2001::/23", "2001:db8::/32", "2002::/16",  # discard; Teredo and friends; documentation; 6to4
    "fc00::/7", "fe80::/10", "fec0::/10", "ff00::/8",  # private; link-local; site-local; multicast
)]
# Names that never belong to the public internet, whatever they resolve to. (*.ts.net names are
# Tailscale's: on a PC with Tailscale they lead to its own devices.)
_PRIVATE_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".ts.net")
_LABEL_RE = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
_NUMBER_RE = re.compile(r"[0-9]+|0x[0-9a-f]*")
_SCHEME_RE = re.compile(r"(https?)://", re.IGNORECASE)


class BlockedAddress(OSError):
    """The address is not on the public internet (this PC, the home network, Tailscale...), or
    it is not an address Architect opens at all."""


class PrivateAddress(BlockedAddress):
    """The address is, or leads to, this PC, the home network or Tailscale: an IP address that
    is not public, a name that is not on the public internet, or a public-looking name that
    resolves to such an address."""


class ForeignRedirect(BlockedAddress):
    """The answer was a redirect to another host, and the caller asked to stay on one host."""


class TooManyRedirects(BlockedAddress):
    """More redirects than allowed, or a redirect that names no target."""


def is_public_address(text: str) -> bool:
    """True for an IP address (as text, exactly: ``8.8.8.8``, ``2606:4700::1111`` or the same in
    square brackets) on the public internet. False for everything else, names included: an
    allow-list, so an address kind nobody thought of is not public."""
    if not isinstance(text, str):
        return False
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    try:
        ip = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return False
    if "%" in text:
        return False  # an address with a zone belongs to one network card of this PC
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if any(ip in net for net in _BLOCKED if net.version == ip.version):
        return False
    return ip.is_global


def check_url(url: str) -> URL:
    """The address as a ``yarl.URL`` (without its fragment) when a tool may open it; raises
    ``BlockedAddress`` otherwise. Open the URL this returns, not the text that was checked.

    Allowed: ``http`` and ``https``, ports 80 and 443, no user name or password, and a host
    that is either a public IP address or a name with a dot that doesn't end in ``.localhost``,
    ``.local``, ``.internal``, ``.lan``, ``.home.arpa`` or ``.ts.net``. Anything a browser or
    another program might read differently than Architect does is refused: spaces, control
    characters and backslashes anywhere, and hosts that are numbers in disguise (``127.1``,
    ``0x7f.1``, ``2130706433``). A host that is not public raises ``PrivateAddress`` (a
    ``BlockedAddress``), so a caller can tell "your home network" from "not a web address".

    A name that passes can still point at a private address. Whoever connects must check the
    addresses it resolves to as well (``PublicOnlyResolver``)."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH:
        raise BlockedAddress("not a web address")
    if any(ch.isspace() or ord(ch) < 0x21 or ord(ch) == 0x7F or ch == "\\" for ch in url):
        raise BlockedAddress("not a web address")
    scheme = _SCHEME_RE.match(url)
    if not scheme:
        raise BlockedAddress("only http and https addresses are opened")
    if "@" in re.split(r"[/?#]", url[scheme.end():], maxsplit=1)[0]:
        raise BlockedAddress("addresses with a user name or password are not opened")
    try:
        u = URL(url)
        port = u.port
    except (ValueError, TypeError) as exc:
        raise BlockedAddress("not a web address") from exc
    if u.scheme not in ("http", "https") or not u.host or not u.raw_host:
        raise BlockedAddress("only http and https addresses are opened")
    if u.user is not None or u.password is not None:
        raise BlockedAddress("addresses with a user name or password are not opened")
    if port not in ALLOWED_PORTS:
        raise BlockedAddress("only the standard web ports are opened")
    host = u.host
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        literal = True
    except ValueError:
        literal = False
    if literal:
        # aiohttp never asks its resolver about an IP literal, so it is checked here.
        if not is_public_address(host):
            raise PrivateAddress(f"{host} is not a public internet address")
        return u.with_fragment(None)
    name = u.raw_host.lower().rstrip(".")  # the ASCII form (international names as xn--)
    labels = name.split(".")
    if len(name) > 253 or len(labels) < 2 or not all(_LABEL_RE.fullmatch(label) for label in labels):
        raise PrivateAddress(f"{name[:80]} is not a public internet name")
    if _NUMBER_RE.fullmatch(labels[-1]):
        raise PrivateAddress(f"{name[:80]} is not a public internet name")  # 127.1, 0x7f.1, 0177.0.0.1
    if ("." + name).endswith(_PRIVATE_SUFFIXES):
        raise PrivateAddress(f"{name[:80]} is not a public internet name")
    return u.with_fragment(None)


# ---------------------------------------------------------------------------
# Connections: the resolver, the session, fetch
# ---------------------------------------------------------------------------

DEFAULT_MAX_BYTES = 2_000_000  # of a body, after decompression
DEFAULT_TIMEOUT = 20.0  # seconds for one fetch, every redirect included
_REDIRECTS = (301, 302, 303, 307, 308)
_ACCEPT = "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5"


class Fetched(NamedTuple):
    """What ``fetch`` brings back."""

    final_url: str  # after redirects, as it was opened
    status: int
    content_type: str  # lower case, without parameters ("text/html"); "" when the server named none
    charset: str | None  # from the Content-Type header
    body: bytes  # decompressed, at most ``max_bytes``; empty when ``want_body`` said no
    cut: bool  # the body was longer than ``max_bytes``


class PublicOnlyResolver(AbstractResolver):
    """Resolves a name, then refuses it when ANY of its addresses is not public.

    aiohttp connects to exactly the addresses returned here, so there is no second lookup that
    a rebinding DNS server could answer differently, and the session's short DNS cache holds
    only answers that passed."""

    def __init__(self, inner: AbstractResolver | None = None) -> None:
        self._inner = inner  # (the default one needs a running event loop: made on first use)

    async def resolve(self, host: str, port: int = 0,
                      family: socket.AddressFamily = socket.AF_INET) -> list[Any]:
        if self._inner is None:
            self._inner = DefaultResolver()
        found = await self._inner.resolve(host, port, family)
        if not found or any(not is_public_address(entry.get("host", "")) for entry in found):
            raise PrivateAddress(f"{host[:80]} is not a public internet address")
        return found

    async def close(self) -> None:
        if self._inner is not None:
            await self._inner.close()


def _timeouts(total: float) -> aiohttp.ClientTimeout:
    return aiohttp.ClientTimeout(total=total, connect=min(8.0, total), sock_read=min(10.0, total))


@functools.cache
def tls_context(windows: bool = sys.platform == "win32") -> ssl.SSLContext | bool:
    """How tools check a site's security certificate. On Windows, the way Windows itself does
    (``truststore``): Windows fetches some root certificates only when a program first needs
    them, so Python's own copy of the list can call a site untrusted that every browser opens.
    Elsewhere (and if truststore is missing): Python's default checks (``True``)."""
    if not windows:
        return True
    try:
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:  # noqa: BLE001 - never worse than the default
        return True


def make_session(*, user_agent: str, resolver: AbstractResolver | None = None) -> aiohttp.ClientSession:
    """The session Architect's tools use for the public internet. Needs a running event loop.

    Names go through ``PublicOnlyResolver``. No cookie is kept, no system proxy is used, and
    nothing but the User-Agent says who is asking. ``resolver`` exists for tests, which map a
    made-up name to a local test server; production code passes none."""
    connector = aiohttp.TCPConnector(resolver=resolver or PublicOnlyResolver(), limit=8, limit_per_host=2,
                                     ssl=tls_context())
    return aiohttp.ClientSession(
        connector=connector,
        trust_env=False,  # never through a system proxy
        cookie_jar=aiohttp.DummyCookieJar(),  # nothing is remembered between requests
        timeout=_timeouts(DEFAULT_TIMEOUT),
        headers={"User-Agent": user_agent, "Accept-Language": "en-US,en;q=0.8"},
        max_line_size=16384, max_field_size=32768,  # sites with large cookie or policy headers
    )


def make_plain_session(*, user_agent: str) -> aiohttp.ClientSession:
    """A session WITHOUT the address rules, for one purpose: the owner's own SearXNG, which may
    live on this PC or the home network. Use it with ``fetch_plain`` only, and only for an
    address that came from the PC-only setting."""
    return aiohttp.ClientSession(
        trust_env=False, cookie_jar=aiohttp.DummyCookieJar(), timeout=_timeouts(10.0),
        headers={"User-Agent": user_agent}, max_line_size=16384, max_field_size=32768,
    )


def _blocked_cause(exc: BaseException) -> BlockedAddress | None:
    """The resolver's refusal inside aiohttp's "could not connect" error, if that is what it is."""
    for inner in (getattr(exc, "os_error", None), exc.__cause__, exc.__context__):
        if isinstance(inner, BlockedAddress):
            return inner
    return None


async def _read_body(resp: aiohttp.ClientResponse, max_bytes: int) -> tuple[bytes, bool]:
    """The (decompressed) body up to ``max_bytes``. Reading stops there, so a small download
    that unpacks to gigabytes costs neither memory nor time."""
    body = bytearray()
    async for chunk in resp.content.iter_chunked(65536):
        body += chunk
        if len(body) >= max_bytes:
            cut = len(body) > max_bytes or not resp.content.at_eof()
            del body[max_bytes:]
            return bytes(body), cut
    return bytes(body), False


def _fetched(url: URL | str, resp: aiohttp.ClientResponse, body: bytes, cut: bool) -> Fetched:
    named = "Content-Type" in resp.headers
    try:
        content_type = resp.content_type.lower() if named else ""
        charset = resp.charset if named else None
    except (ValueError, LookupError):  # a Content-Type header nobody can read
        content_type, charset = "", None
    return Fetched(str(url), resp.status, content_type, charset, body, cut)


async def fetch(session: aiohttp.ClientSession, url: str, *, max_bytes: int = DEFAULT_MAX_BYTES,
                max_redirects: int = 5, same_host_only: bool = False, method: str = "GET",
                data: Mapping[str, str] | None = None, headers: Mapping[str, str] | None = None,
                timeout: float = DEFAULT_TIMEOUT,
                want_body: Callable[[int, str], bool] | None = None) -> Fetched:
    """Open ``url`` for a tool. ``session`` must come from ``make_session``.

    Every hop goes through ``check_url`` first: the address itself and each redirect target (at
    most ``max_redirects``; with ``same_host_only`` a redirect to another host is refused with
    ``ForeignRedirect``). The body is read up to ``max_bytes`` after decompression.
    ``want_body(status, content_type)`` may answer False to leave the body unread (a picture, a
    video). ``data`` is sent as a form with ``method="POST"``; after a 301, 302 or 303 the next
    hop is a plain GET, as in a browser. Any status is returned, not raised: 401, 403 and 429
    are final for the caller too (no retry, no disguise).

    Raises ``BlockedAddress`` (``PrivateAddress`` when the address is or resolves to this PC,
    the home network or Tailscale; ``ForeignRedirect``; ``TooManyRedirects``),
    ``asyncio.TimeoutError`` when ``timeout`` seconds are over, and aiohttp's ``ClientError``
    for everything else that can go wrong on the way."""
    return await asyncio.wait_for(
        _fetch(session, url, max_bytes=max_bytes, max_redirects=max_redirects, same_host_only=same_host_only,
               method=method.upper(), data=data, headers=headers, want_body=want_body), timeout)


async def _fetch(session: aiohttp.ClientSession, url: str, *, max_bytes: int, max_redirects: int,
                 same_host_only: bool, method: str, data: Mapping[str, str] | None,
                 headers: Mapping[str, str] | None, want_body: Callable[[int, str], bool] | None) -> Fetched:
    form = dict(data) if data is not None and method != "GET" else None
    send = {"Accept": _ACCEPT, **(headers or {})}
    first_host = ""
    for hop in range(max_redirects + 1):
        target = check_url(url)
        if hop == 0:
            first_host = (target.raw_host or "").lower()
        elif same_host_only and (target.raw_host or "").lower() != first_host:
            raise ForeignRedirect("the answer was a redirect to another site")
        try:
            async with session.request(method, target, data=form, headers=send, allow_redirects=False) as resp:
                if resp.status in _REDIRECTS:
                    location = resp.headers.get("Location", "")
                    if not location:
                        raise TooManyRedirects("a redirect without a target")
                    url = urljoin(str(target), location)
                    if resp.status in (301, 302, 303) and method != "GET":
                        method, form = "GET", None
                    continue
                named = "Content-Type" in resp.headers
                wanted = want_body is None or want_body(resp.status, resp.content_type.lower() if named else "")
                body, cut = await _read_body(resp, max_bytes) if wanted else (b"", False)
                return _fetched(target, resp, body, cut)
        except aiohttp.ClientConnectorError as exc:
            blocked = _blocked_cause(exc)
            if blocked is not None:
                raise blocked from None
            raise
    raise TooManyRedirects("too many redirects")


async def fetch_plain(session: aiohttp.ClientSession, url: str | URL, *,
                      params: Mapping[str, str] | None = None, max_bytes: int = 1_000_000,
                      timeout: float = 10.0, headers: Mapping[str, str] | None = None) -> Fetched:
    """One GET without the address rules and without following a redirect (a 3xx comes back as
    it is). Only for the owner's own SearXNG address; see ``make_plain_session``."""
    async def get() -> Fetched:
        async with session.get(url, params=params, headers=headers, allow_redirects=False) as resp:
            if resp.status != 200:
                return _fetched(resp.url, resp, b"", False)
            body, cut = await _read_body(resp, max_bytes)
            return _fetched(resp.url, resp, body, cut)

    return await asyncio.wait_for(get(), timeout)
