"""Tests for architect.netguard: which addresses Architect's tools may open.

The gateway trusts a request from a program of the same Windows user on this PC, and Architect's
page reader is such a program: so these rules are what keeps a web page from sending the model
to Architect's own API, the home network or Tailscale. These tests must never be skipped."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from yarl import URL

from architect import netguard
from architect.netguard import BlockedAddress, check_url, is_public_address

PUBLIC = [
    "1.1.1.1", "8.8.8.8", "93.184.216.34", "151.101.1.69", "100.63.255.255", "100.128.0.0", "172.15.255.255",
    "172.32.0.1", "192.167.1.1", "192.169.1.1", "11.0.0.1", "126.255.255.255", "128.0.0.1", "169.253.1.1",
    "198.17.255.255", "198.20.0.1", "223.255.255.1", "[2606:4700:4700::1111]",
    "2606:4700:4700::1111", "2001:4860:4860::8888", "2a00:1450:4001:81b::200e", "::ffff:8.8.8.8",
    "::ffff:93.184.216.34",
]
NOT_PUBLIC = [
    # this PC
    "127.0.0.1", "127.0.0.2", "127.255.255.254", "0.0.0.0", "0.1.2.3", "::1", "::", "[::1]",
    # the home network
    "10.0.0.1", "10.255.255.255", "172.16.0.1", "172.31.255.255", "192.168.0.1", "192.168.178.20",
    "169.254.1.1", "169.254.169.254", "fe80::1", "fe80::1%eth0", "fd00::1", "fc00::1", "fec0::1",
    # Tailscale and carrier NAT
    "100.64.0.1", "100.101.102.103", "100.127.255.255", "fd7a:115c:a1e0::1",
    # IPv4 addresses dressed as IPv6
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:192.168.1.1", "::ffff:100.64.0.1", "::ffff:7f00:1",
    "::127.0.0.1", "64:ff9b::7f00:1", "64:ff9b::a00:1", "64:ff9b:1::7f00:1", "2002:7f00:1::1", "2002:c0a8:101::1",
    "2001::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2",
    # documentation, benchmarks, multicast, reserved, broadcast
    "192.0.2.1", "198.51.100.7", "203.0.113.9", "198.18.0.1", "198.19.255.255", "192.0.0.1", "192.88.99.1",
    "224.0.0.1", "239.255.255.250", "240.0.0.1", "255.255.255.255", "2001:db8::1", "ff02::1", "ff05::2", "100::1",
    # an address with a zone belongs to one network card of this PC
    "8.8.8.8%eth0", "2606:4700:4700::1111%1",
    # not addresses at all: an allow-list, so everything unknown is "not public"
    "", " ", "localhost", "example.com", "8.8.8", "8.8.8.8.8", "256.1.1.1", "08.8.8.8", "0x8.8.8.8", "8.8.8.8:80",
    "134744072", "0x08080808", "1.1.1.1/32", "::g", "１.１.１.１", "8.8.8.8\n", " 8.8.8.8", "8.8.8.8 ", "[8.8.8.8",
    "http://8.8.8.8", "::8.8.8.8", "::0808:0808",
]


@pytest.mark.parametrize("address", PUBLIC)
def test_public_addresses(address: str) -> None:
    assert is_public_address(address) is True


@pytest.mark.parametrize("address", NOT_PUBLIC)
def test_addresses_that_are_not_the_public_internet(address: str) -> None:
    assert is_public_address(address) is False


def test_only_text_can_be_an_address() -> None:
    import ipaddress

    for value in (None, 5, 134744072, b"8.8.8.8", ["8.8.8.8"], ipaddress.ip_address("8.8.8.8"), 8.8, True):
        assert is_public_address(value) is False  # type: ignore[arg-type]


def test_every_blocked_network_is_refused_at_both_ends() -> None:
    for net in netguard._BLOCKED:
        for ip in (net[0], net[-1]):
            assert is_public_address(str(ip)) is False, (net, ip)
            if net.version == 4:
                assert is_public_address(f"::ffff:{ip}") is False, (net, ip)


ALLOWED_URLS = [
    ("https://example.com", "https://example.com"),
    ("https://example.com/", "https://example.com/"),
    ("http://example.com/a/b?q=1&r=2", "http://example.com/a/b?q=1&r=2"),
    ("https://example.com:443/x", "https://example.com/x"),
    ("http://example.com:80/x", "http://example.com/x"),
    ("https://example.com:80/x", "https://example.com:80/x"),
    ("http://example.com:443/x", "http://example.com:443/x"),
    ("HTTPS://EXAMPLE.COM/Path", "https://example.com/Path"),
    ("https://example.com/page#section", "https://example.com/page"),
    ("https://example.com./x", "https://example.com./x"),
    ("https://sub.domain.example.co.uk/x", "https://sub.domain.example.co.uk/x"),
    ("https://my_host.example.org/", "https://my_host.example.org/"),
    ("https://xn--mnchen-3ya.de/", "https://xn--mnchen-3ya.de/"),
    ("https://münchen.de/straße", "https://xn--mnchen-3ya.de/stra%C3%9Fe"),
    ("https://93.184.216.34/x", "https://93.184.216.34/x"),
    ("http://[2606:4700:4700::1111]/x", "http://[2606:4700:4700::1111]/x"),
    ("https://1.example.com/", "https://1.example.com/"),
    ("https://example.com/a%20b?x=%26y", "https://example.com/a%20b?x=%26y"),
    ("http://example.com:/x:8686", "http://example.com/x:8686"),  # an empty port is the default one
    ("https://localhost.example.com/", "https://localhost.example.com/"),
    ("https://internal.example.com/", "https://internal.example.com/"),
    ("https://example.local.com/", "https://example.local.com/"),
    ("https://en.wikipedia.org/wiki/Llama.cpp", "https://en.wikipedia.org/wiki/Llama.cpp"),
]
BLOCKED_URLS = [
    # this PC, by every name
    "http://127.0.0.1/", "http://127.0.0.1:8686/api/chats", "http://localhost/", "http://localhost:8686/api/status",
    "http://LOCALHOST/", "http://localhost./", "http://a.localhost/", "http://[::1]/", "http://[::1]:8686/",
    "http://0.0.0.0/", "http://0/", "http://[::]/", "http://[::ffff:127.0.0.1]/", "http://[::ffff:7f00:1]/",
    "http://[64:ff9b::7f00:1]/", "http://127.0.0.1.nip.io.localhost/",
    # numbers in disguise (a browser, curl or Windows would read them as 127.0.0.1)
    "http://127.1/", "http://127.0.1/", "http://2130706433/", "http://0x7f000001/", "http://0x7f.1/",
    "http://0177.0.0.1/", "http://0x7f.0.0.1/", "http://017700000001/", "http://127.0.0.1./", "http://1.1.1.0x1/",
    "http://example.0x7f/", "http://a.b.c.123/", "http://１２７.０.０.１/", "http://127。0。0。1/",
    # the home network and Tailscale
    "http://192.168.1.1/", "http://10.0.0.5/admin", "http://172.16.0.1/", "http://169.254.169.254/latest/",
    "http://100.101.102.103/", "http://[fe80::1]/", "http://[fe80::1%25eth0]/", "http://[fd7a:115c:a1e0::1]/",
    "https://pc.tail1234.ts.net/", "https://my-pc.tail1234.ts.net:443/api/chats", "http://x.TS.NET/",
    "http://my-pc/", "http://nas/", "http://router/", "http://my-pc.local/", "http://printer.lan/",
    "http://nas.home.arpa/", "http://db.internal/", "http://server.INTERNAL./", "http://intranet/",
    # ports other than the two web ports (Architect's own are 8686 and 8687)
    "http://example.com:8686/", "https://example.com:8443/", "http://example.com:8080/", "http://example.com:22/",
    "http://example.com:0/", "http://example.com:65536/", "http://example.com:abc/",
    "http://93.184.216.34:8686/", "http://example.com:-80/",
    # a user name or password in the address
    "http://user@example.com/", "http://user:pw@example.com/", "http://@example.com/", "http://:@example.com/",
    "http://example.com@127.0.0.1/", "http://127.0.0.1@example.com/", "http://example.com%40127.0.0.1/",
    "http://a:b@[::1]/",
    # not http or https
    "ftp://example.com/", "file:///C:/Windows/win.ini", "file://example.com/x", "javascript:alert(1)",
    "data:text/html,hi", "gopher://example.com/", "ws://example.com/", "about:blank", "mailto:alex@example.com",
    "//example.com/x", "/api/chats", "example.com", "example.com/x", "www.example.com", "http:example.com",
    "http:/example.com", "http:///example.com", "http://", "https:///", "https://?x", "https://#x", "",
    # anything another program might read differently
    "http://exa mple.com/", " http://example.com/", "http://example.com/ ", "http://example.com/a b",
    "http://example.com/\n", "http://example.com/\r\nHost: 127.0.0.1", "http://example.com\t/",
    "http://example.com/\x00", "http://example.com\\@127.0.0.1/", "http:\\\\example.com\\", "http://example.com/a\\b",
    "http://127.0.0.1\\.example.com/", "http://example.com\x7f/", "http://exam\u200bple.com/",
    "http://example.com/\u2028x", "http://example..com/", "http://.example.com/", "http://-a.example.com/",
    "http://a-.example.com/", "http://exa$mple.com/", "http://exa%6dple.com/", "http://[example.com]/",
    "http://[127.0.0.1]/", "http://[::1/", "http://::1/", "http://exa[mple.com/", "http://" + "a" * 64 + ".com/",
    "http://" + ".".join(["a" * 60] * 5) + ".com/", "http://example.com/" + "a" * 2000,
]


@pytest.mark.parametrize("url, opened", ALLOWED_URLS)
def test_addresses_a_tool_may_open(url: str, opened: str) -> None:
    result = check_url(url)
    assert isinstance(result, URL) and str(result) == opened
    assert result.fragment == "" and result.user is None and result.password is None
    assert result.port in (80, 443) and result.scheme in ("http", "https")
    assert str(check_url(str(result))) == opened, "what is returned passes again, unchanged"


@pytest.mark.parametrize("url", BLOCKED_URLS, ids=[repr(u[:50]) for u in BLOCKED_URLS])
def test_addresses_no_tool_may_open(url: str) -> None:
    with pytest.raises(BlockedAddress) as refused:
        check_url(url)
    assert isinstance(refused.value, OSError) and str(refused.value)


def test_only_text_can_be_a_web_address() -> None:
    for value in (None, 5, b"https://example.com/", ["https://example.com/"], URL("https://example.com/"), True):
        with pytest.raises(BlockedAddress):
            check_url(value)  # type: ignore[arg-type]


def test_the_sentences_say_what_was_wrong() -> None:
    def why(url: str) -> str:
        with pytest.raises(BlockedAddress) as refused:
            check_url(url)
        return str(refused.value)

    assert why("ftp://example.com/") == "only http and https addresses are opened"
    assert why("http://user:pw@example.com/") == "addresses with a user name or password are not opened"
    assert why("http://example.com:8686/") == "only the standard web ports are opened"
    assert why("http://127.0.0.1/") == "127.0.0.1 is not a public internet address"
    assert why("http://my-pc/") == "my-pc is not a public internet name"
    assert why("http://pc.tail1234.ts.net/") == "pc.tail1234.ts.net is not a public internet name"
    assert why("http://exa mple.com/") == "not a web address"
    assert len(why("http://" + "a" * 60 + "." + "b" * 60 + "." + "c" * 60 + ".lan/")) < 140


def test_the_page_reader_names_itself() -> None:
    """Part of the honest User-Agent of every request the tools send; the gateway refuses a
    request that carries it (tests/test_gateway.py)."""
    assert netguard.FETCH_UA_MARK == "ArchitectLocalAI/"
    assert netguard.ALLOWED_PORTS == (80, 443)
    for name in ("FETCH_UA_MARK", "BlockedAddress", "check_url", "is_public_address"):
        assert name in netguard.__all__


def test_the_address_rules_need_nothing_but_yarl() -> None:
    """The gateway imports this module for the /v1 media rule: it must stay small."""
    tree = ast.parse(Path(netguard.__file__).read_text(encoding="utf-8"))
    top = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            top.add((node.module or "").split(".")[0])
    assert "architect" not in top


# ---------------------------------------------------------------------------
# Connections: the resolver, the session, fetch. A local test server stands in for the internet:
# the real address rules run on every hop, and a fake resolver sends made-up public names to it
# (aiohttp connects to exactly the address and port its resolver returns).
# ---------------------------------------------------------------------------

import asyncio  # noqa: E402 - the connection tests are a part of their own
import gzip  # noqa: E402
import socket  # noqa: E402
import time  # noqa: E402

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.abc import AbstractResolver  # noqa: E402

from architect.netguard import (  # noqa: E402
    Fetched, ForeignRedirect, PrivateAddress, PublicOnlyResolver, TooManyRedirects, fetch, fetch_plain,
    make_plain_session, make_session,
)
from tests.fakes_tools import FakeResolver, local_session  # noqa: E402

HONEST = "Mozilla/5.0 (compatible; ArchitectLocalAI/2.0; +https://example.com/architect)"


class Site:
    """The local test server and what reached it."""

    def __init__(self) -> None:
        self.port = 0
        self.seen: list[tuple[str, str, str]] = []  # (method, host header, path with query)
        self.headers: list[dict[str, str]] = []
        self.forms: list[dict[str, str]] = []

    def paths(self) -> list[str]:
        return [path for _method, _host, path in self.seen]

    def reached(self, path: str) -> bool:
        return any(p.split("?", 1)[0] == path for p in self.paths())


@pytest.fixture
async def site():
    s = Site()
    closing = asyncio.Event()  # set at the end, so that a handler that "hangs" does not hold the test up

    async def hang() -> None:
        try:
            await asyncio.wait_for(closing.wait(), 30)
        except asyncio.TimeoutError:
            pass

    @web.middleware
    async def note(request: web.Request, handler):
        s.seen.append((request.method, request.headers.get("Host", ""), request.path_qs))
        s.headers.append(dict(request.headers))
        if request.method == "POST":
            s.forms.append(dict(await request.post()))
        return await handler(request)

    async def hello(request: web.Request) -> web.Response:
        return web.Response(text="<html><title>Hello</title><p>Hello there</p></html>",
                            content_type="text/html", charset="utf-8")

    async def secret(request: web.Request) -> web.Response:
        return web.Response(text="OWNER SECRET")

    async def redir(request: web.Request) -> web.Response:
        return web.Response(status=int(request.query.get("code", "302")), headers={"Location": request.query["to"]})

    async def hop(request: web.Request) -> web.Response:
        left = int(request.match_info["left"])
        if left <= 0:
            return web.Response(text="arrived")
        return web.Response(status=302, headers={"Location": f"/hop/{left - 1}"})

    async def lost(request: web.Request) -> web.Response:
        return web.Response(status=302)

    async def big(request: web.Request) -> web.Response:
        packed = await asyncio.to_thread(gzip.compress, b"A" * 50_000_000, 1)
        return web.Response(body=packed, headers={"Content-Encoding": "gzip", "Content-Type": "text/html"})

    async def exact(request: web.Request) -> web.Response:
        return web.Response(body=b"B" * 1000, content_type="text/plain")

    async def slow(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/html"})
        await resp.prepare(request)
        await resp.write(b"<p>the first piece</p>")
        await hang()
        return resp

    async def never(request: web.Request) -> web.Response:
        await hang()
        return web.Response(text="late")

    async def status(request: web.Request) -> web.Response:
        return web.Response(status=int(request.match_info["code"]), text="the body of an error page")

    async def picture(request: web.Request) -> web.Response:
        return web.Response(body=b"\x89PNG" + b"\x00" * 5000, content_type="image/png")

    async def cookie(request: web.Request) -> web.Response:
        resp = web.Response(text="cookie" if "Cookie" in request.headers else "no cookie")
        resp.set_cookie("session", "abc123")
        return resp

    async def fat(request: web.Request) -> web.Response:
        return web.Response(text="fat headers", headers={"X-Policy": "p" * 20000})

    async def form(request: web.Request) -> web.Response:
        return web.Response(text=request.method)

    app = web.Application(middlewares=[note])
    app.router.add_get("/hello", hello)
    app.router.add_get("/secret", secret)
    app.router.add_route("*", "/redir", redir)
    app.router.add_get("/hop/{left}", hop)
    app.router.add_get("/lost", lost)
    app.router.add_get("/big", big)
    app.router.add_get("/exact", exact)
    app.router.add_get("/slow", slow)
    app.router.add_get("/never", never)
    app.router.add_get("/status/{code}", status)
    app.router.add_get("/picture", picture)
    app.router.add_get("/cookie", cookie)
    app.router.add_get("/fat", fat)
    app.router.add_route("*", "/form", form)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    tcp = web.TCPSite(runner, "127.0.0.1", 0)
    await tcp.start()
    s.port = runner.addresses[0][1]
    try:
        yield s
    finally:
        closing.set()
        await runner.cleanup()


async def _raw_server(answer: bytes) -> tuple[asyncio.AbstractServer, int]:
    """A server that sends exactly ``answer`` to every request (for answers aiohttp's own
    server would not write, such as one without a Content-Type)."""
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(answer)
            await writer.drain()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


# -- the resolver ---------------------------------------------------------------


async def test_a_name_with_only_public_addresses_resolves() -> None:
    resolver = PublicOnlyResolver(FakeResolver({"good.example": ["93.184.216.34", "2606:4700:4700::1111"]}))
    found = await resolver.resolve("good.example", 443)
    assert [entry["host"] for entry in found] == ["93.184.216.34", "2606:4700:4700::1111"]
    await resolver.close()


@pytest.mark.parametrize("addresses", [
    ["93.184.216.34", "127.0.0.1"],  # one public, one private: a rebinding server's answer
    ["127.0.0.1"], ["10.0.0.5"], ["192.168.1.1"], ["100.101.102.103"], ["169.254.169.254"], ["0.0.0.0"],
    ["::1"], ["fd7a:115c:a1e0::1"], ["::ffff:127.0.0.1"], ["64:ff9b::7f00:1"],
    ["8.8.8.8", "8.8.4.4", "fe80::1"],
    [],  # no address at all
    ["not an address"],
])
async def test_a_name_is_refused_when_any_of_its_addresses_is_not_public(addresses: list[str]) -> None:
    resolver = PublicOnlyResolver(FakeResolver({"rebind.example": addresses}))
    with pytest.raises(PrivateAddress) as refused:
        await resolver.resolve("rebind.example", 443)
    assert isinstance(refused.value, BlockedAddress) and "rebind.example" in str(refused.value)


async def test_a_name_that_does_not_exist_is_an_ordinary_failure() -> None:
    with pytest.raises(OSError) as failed:
        await PublicOnlyResolver(FakeResolver({})).resolve("nowhere.example", 443)
    assert not isinstance(failed.value, BlockedAddress)


async def test_the_refusals_keep_their_kinds() -> None:
    for kind in (PrivateAddress, ForeignRedirect, TooManyRedirects):
        assert issubclass(kind, BlockedAddress) and issubclass(kind, OSError)
    with pytest.raises(PrivateAddress):
        check_url("http://192.168.1.1/")
    with pytest.raises(PrivateAddress):
        check_url("http://my-pc.local/")
    for not_private in ("ftp://example.com/", "http://example.com:8686/", "http://user@example.com/"):
        with pytest.raises(BlockedAddress) as refused:
            check_url(not_private)
        assert not isinstance(refused.value, PrivateAddress)


# -- the session ------------------------------------------------------------------


async def test_the_session_keeps_nothing_and_uses_no_proxy() -> None:
    session = make_session(user_agent=HONEST)
    try:
        assert session.trust_env is False, "a system proxy would do the name lookup itself"
        assert isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
        assert isinstance(session.connector, aiohttp.TCPConnector)
        assert isinstance(session.connector._resolver, PublicOnlyResolver)
        assert session.headers["User-Agent"] == HONEST and netguard.FETCH_UA_MARK in session.headers["User-Agent"]
        assert set(session.headers) == {"User-Agent", "Accept-Language"}, "nothing else says who is asking"
        assert session.timeout.total == 20 and session.timeout.connect == 8 and session.timeout.sock_read == 10
    finally:
        await session.close()


def test_windows_checks_certificates_the_way_windows_does() -> None:
    """On Windows the tools ask Windows itself about a site's certificate (truststore), which
    also knows the root certificates Windows fetches only when first needed."""
    import ssl

    import truststore

    ctx = netguard.tls_context(windows=True)
    assert isinstance(ctx, truststore.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True  # still checked
    assert netguard.tls_context(windows=False) is True  # Python's own default checks elsewhere
    assert netguard.tls_context() is netguard.tls_context()  # made once


async def test_the_session_uses_the_certificate_checks() -> None:
    session = make_session(user_agent=HONEST)
    try:
        assert session.connector._ssl is netguard.tls_context()
    finally:
        await session.close()


async def test_the_plain_session_is_only_plain(site: Site) -> None:
    session = make_plain_session(user_agent=HONEST)
    try:
        assert session.trust_env is False and isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
        assert session.headers["User-Agent"] == HONEST
    finally:
        await session.close()


# -- fetch ------------------------------------------------------------------------


async def test_fetch_reads_a_page(site: Site) -> None:
    async with local_session(site.port) as session:
        got = await fetch(session, "http://public.example/hello#part")
    assert isinstance(got, Fetched)
    assert got == ("http://public.example/hello", 200, "text/html", "utf-8",
                   b"<html><title>Hello</title><p>Hello there</p></html>", False)
    assert site.seen == [("GET", "public.example", "/hello")]


async def test_no_marker_header_is_sent_and_the_name_is_honest(site: Site) -> None:
    async with local_session(site.port, user_agent=HONEST) as session:
        await fetch(session, "http://public.example/hello")
        await fetch(session, "http://public.example/form", method="POST", data={"q": "weather"})
    get, post = site.headers
    assert set(get) == {"Host", "User-Agent", "Accept", "Accept-Encoding", "Accept-Language"}
    assert get["User-Agent"] == HONEST and "ArchitectLocalAI/" in get["User-Agent"]
    assert set(post) - set(get) == {"Content-Type", "Content-Length"}
    for sent in site.headers:
        assert not any(name.lower().startswith("x-") or "architect" in name.lower() for name in sent)
        assert "Cookie" not in sent and "Referer" not in sent and "Authorization" not in sent


async def test_a_header_of_the_caller_goes_out_and_replaces_the_default(site: Site) -> None:
    async with local_session(site.port, user_agent=HONEST) as session:
        await fetch(session, "http://public.example/hello",
                    headers={"User-Agent": "Mozilla/5.0 (a browser)", "Referer": "http://public.example/"})
    assert site.headers[0]["User-Agent"] == "Mozilla/5.0 (a browser)"
    assert site.headers[0]["Referer"] == "http://public.example/"


async def test_cookies_are_never_sent_back(site: Site) -> None:
    async with local_session(site.port) as session:
        first = await fetch(session, "http://public.example/cookie")
        second = await fetch(session, "http://public.example/cookie")
    assert first.body == b"no cookie" and second.body == b"no cookie"


async def test_this_pc_is_never_reached_by_address(site: Site) -> None:
    """aiohttp never asks its resolver about an IP literal: the address check must stop these."""
    async with make_session(user_agent=HONEST) as session:
        for url in (f"http://127.0.0.1:{site.port}/secret", "http://127.0.0.1/secret", "http://[::1]/secret",
                    f"http://localhost:{site.port}/secret", "http://localhost/secret", "http://0.0.0.0/secret",
                    "http://[::ffff:127.0.0.1]/secret", "http://2130706433/secret", "http://127.1/secret",
                    "http://0x7f.0.0.1/secret", "http://my-pc/secret", "http://my-pc.local/secret",
                    "https://my-pc.tail1234.ts.net/secret", "file:///C:/Windows/win.ini", ""):
            with pytest.raises(BlockedAddress):
                await fetch(session, url)
    assert site.seen == []


async def test_a_public_name_that_leads_to_this_pc_is_refused(site: Site) -> None:
    """DNS rebinding: the name passes the address check, its addresses do not."""
    table = {"rebind.example": ["93.184.216.34", ("127.0.0.1", site.port)],
             "inside.example": [("127.0.0.1", site.port)], "tailnet.example": [("100.101.102.103", site.port)]}
    async with make_session(user_agent=HONEST, resolver=PublicOnlyResolver(FakeResolver(table))) as session:
        for name in table:
            with pytest.raises(PrivateAddress) as refused:
                await fetch(session, f"http://{name}/secret")
            assert name in str(refused.value)
        with pytest.raises(aiohttp.ClientConnectorError) as failed:  # a name that does not exist
            await fetch(session, "http://nowhere.example/secret")
        assert not isinstance(failed.value, BlockedAddress)
    assert site.seen == []


class _Mixed(AbstractResolver):
    """``public.example`` and ``other.example`` are "public sites" served by the test server;
    every other name goes through the real guard, with a fake DNS behind it."""

    def __init__(self, port: int) -> None:
        self.local = FakeResolver({"public.example": [("127.0.0.1", port)], "other.example": [("127.0.0.1", port)]})
        self.guarded = PublicOnlyResolver(FakeResolver({"rebind.example": ["93.184.216.34", ("127.0.0.1", port)]}))

    async def resolve(self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET):
        return await (self.local if host in self.local.table else self.guarded).resolve(host, port, family)

    async def close(self) -> None:
        pass


@pytest.mark.parametrize("target", [
    "http://127.0.0.1/secret", "http://127.0.0.1:{port}/secret", "http://localhost/secret",
    "http://localhost:{port}/secret", "http://[::1]/secret", "http://[::ffff:127.0.0.1]/secret",
    "http://192.168.1.1/secret", "http://100.101.102.103/secret", "http://my-pc/secret",
    "https://my-pc.tail1234.ts.net/secret", "http://rebind.example/secret", "http://public.example:{port}/secret",
    "file:///etc/passwd", "ftp://public.example/secret", "//127.0.0.1/secret", "http://user:pw@public.example/secret",
    "http://0x7f.1/secret", "http://2130706433/secret",
])
async def test_every_redirect_hop_is_checked(site: Site, target: str) -> None:
    target = target.replace("{port}", str(site.port))
    async with make_session(user_agent=HONEST, resolver=_Mixed(site.port)) as session:
        with pytest.raises(BlockedAddress):
            await fetch(session, "http://public.example/redir?to=" + target)
        with pytest.raises(BlockedAddress):  # ... also at the second hop
            await fetch(session, "http://public.example/redir?to=/redir%3Fto%3D" + target.replace("/", "%252F")
                        .replace(":", "%253A").replace("@", "%2540"))
    assert not site.reached("/secret")
    assert [path.split("?")[0] for path in site.paths()] == ["/redir"] * 3, "one hop, then two: all at the test site"


async def test_redirects_are_followed_by_hand(site: Site) -> None:
    async with make_session(user_agent=HONEST, resolver=_Mixed(site.port)) as session:
        got = await fetch(session, "http://public.example/redir?to=/hello")
        assert got.final_url == "http://public.example/hello" and got.status == 200
        got = await fetch(session, "http://public.example/redir?code=308&to=http://other.example/hello")
        assert got.final_url == "http://other.example/hello" and got.body.startswith(b"<html>")
        assert site.seen[-1][:2] == ("GET", "other.example")
        assert (await fetch(session, "http://public.example/hop/5")).body == b"arrived"
        with pytest.raises(TooManyRedirects):
            await fetch(session, "http://public.example/hop/6")
        assert (await fetch(session, "http://public.example/hop/2", max_redirects=2)).body == b"arrived"
        with pytest.raises(TooManyRedirects):
            await fetch(session, "http://public.example/hop/1", max_redirects=0)
        with pytest.raises(TooManyRedirects):
            await fetch(session, "http://public.example/lost")  # a redirect that names no target


async def test_same_host_only_refuses_a_redirect_to_another_site(site: Site) -> None:
    async with make_session(user_agent=HONEST, resolver=_Mixed(site.port)) as session:
        with pytest.raises(ForeignRedirect):
            await fetch(session, "http://public.example/redir?to=http://other.example/secret", same_host_only=True)
        assert not site.reached("/secret") and [host for _m, host, _p in site.seen] == ["public.example"]
        got = await fetch(session, "http://public.example/redir?to=/hello", same_host_only=True)
        assert got.status == 200 and got.final_url == "http://public.example/hello"
        got = await fetch(session, "http://public.example/redir?to=http://PUBLIC.example/hello", same_host_only=True)
        assert got.status == 200


async def test_a_form_is_posted_and_a_redirect_turns_it_into_a_get(site: Site) -> None:
    async with local_session(site.port) as session:
        got = await fetch(session, "http://public.example/form", method="post", data={"q": "llama.cpp", "b": ""})
        assert got.body == b"POST" and site.forms == [{"q": "llama.cpp", "b": ""}]
        got = await fetch(session, "http://public.example/redir?code=303&to=/form", method="POST", data={"q": "x"})
        assert got.body == b"GET", "after a 303 the next hop is a plain GET, as in a browser"
        got = await fetch(session, "http://public.example/redir?code=307&to=/form", method="POST", data={"q": "y"})
        assert got.body == b"POST" and site.forms[-1] == {"q": "y"}
        got = await fetch(session, "http://public.example/form", data={"q": "ignored for a GET"})
        assert got.body == b"GET"


async def test_the_body_is_cut_also_when_it_unpacks_to_far_more(site: Site) -> None:
    async with local_session(site.port) as session:
        started = time.monotonic()
        got = await fetch(session, "http://public.example/big", max_bytes=1_000_000)
        assert len(got.body) == 1_000_000 and got.cut is True and set(got.body) == {ord("A")}
        assert time.monotonic() - started < 15
        got = await fetch(session, "http://public.example/big")
        assert len(got.body) == 2_000_000 and got.cut is True, "2 MB unless the caller says otherwise"
        whole = await fetch(session, "http://public.example/exact", max_bytes=1000)
        assert len(whole.body) == 1000
        assert (await fetch(session, "http://public.example/exact", max_bytes=1001)).cut is False
        short = await fetch(session, "http://public.example/exact", max_bytes=999)
        assert len(short.body) == 999 and short.cut is True


async def test_a_slow_site_runs_into_the_time_limit(site: Site) -> None:
    async with local_session(site.port) as session:
        for path in ("/slow", "/never"):
            started = time.monotonic()
            with pytest.raises(asyncio.TimeoutError):
                await fetch(session, "http://public.example" + path, timeout=0.4)
            assert time.monotonic() - started < 5
        # The limit is for the whole fetch, every redirect included.
        started = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await fetch(session, "http://public.example/redir?to=/redir%3Fto%3D/never", timeout=0.4)
        assert time.monotonic() - started < 5


async def test_any_status_comes_back_and_is_final(site: Site) -> None:
    async with local_session(site.port) as session:
        for code in (401, 403, 404, 410, 429, 500, 503):
            got = await fetch(session, f"http://public.example/status/{code}")
            assert got.status == code and got.body == b"the body of an error page"
    assert len(site.seen) == 7, "no second try, with or without a disguise"


async def test_a_body_nobody_wants_is_not_read(site: Site) -> None:
    asked: list[tuple[int, str]] = []

    def want(status: int, content_type: str) -> bool:
        asked.append((status, content_type))
        return content_type != "image/png" and status == 200

    async with local_session(site.port) as session:
        picture = await fetch(session, "http://public.example/picture", want_body=want)
        assert picture.status == 200 and picture.content_type == "image/png" and picture.body == b""
        assert picture.cut is False
        page = await fetch(session, "http://public.example/hello", want_body=want)
        assert page.body.startswith(b"<html>")
        gone = await fetch(session, "http://public.example/status/404", want_body=want)
        assert gone.status == 404 and gone.body == b""
    assert asked == [(200, "image/png"), (200, "text/html"), (404, "text/plain")]


async def test_an_answer_without_a_content_type_says_so() -> None:
    server, port = await _raw_server(b"HTTP/1.1 200 OK\r\nContent-Length: 13\r\nConnection: close\r\n\r\nno type named")
    asked: list[tuple[int, str]] = []
    try:
        async with local_session(port) as session:
            got = await fetch(session, "http://public.example/x", want_body=lambda *a: asked.append(a) or True)
    finally:
        server.close()
        await server.wait_closed()
    assert got.content_type == "" and got.charset is None and got.body == b"no type named"
    assert asked == [(200, "")]


async def test_large_headers_are_accepted(site: Site) -> None:
    async with local_session(site.port) as session:
        assert (await fetch(session, "http://public.example/fat")).body == b"fat headers"


async def test_fetch_can_be_cancelled(site: Site) -> None:
    async with local_session(site.port) as session:
        task = asyncio.ensure_future(fetch(session, "http://public.example/never"))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


# -- the one exception: the owner's own SearXNG -------------------------------------


async def test_fetch_plain_reaches_this_pc_and_follows_nothing(site: Site) -> None:
    base = f"http://127.0.0.1:{site.port}"
    async with make_plain_session(user_agent=HONEST) as session:
        got = await fetch_plain(session, base + "/hello", params={"q": "a b", "format": "json"})
        assert got.status == 200 and got.content_type == "text/html" and got.body.startswith(b"<html>")
        assert site.seen[-1] == ("GET", f"127.0.0.1:{site.port}", "/hello?q=a+b&format=json")
        assert site.headers[-1]["User-Agent"] == HONEST and "Cookie" not in site.headers[-1]
        moved = await fetch_plain(session, base + "/redir?to=/secret")
        assert moved.status == 302 and moved.body == b"" and not site.reached("/secret")
        refused = await fetch_plain(session, base + "/status/403")
        assert refused.status == 403 and refused.body == b"", "only a good answer is read"
        cut = await fetch_plain(session, base + "/exact", max_bytes=10)
        assert cut.body == b"B" * 10 and cut.cut is True
        with pytest.raises(asyncio.TimeoutError):
            await fetch_plain(session, base + "/never", timeout=0.3)


def test_the_connection_part_is_public() -> None:
    for name in ("Fetched", "ForeignRedirect", "PrivateAddress", "PublicOnlyResolver", "TooManyRedirects", "fetch",
                 "fetch_plain", "make_plain_session", "make_session"):
        assert name in netguard.__all__ and hasattr(netguard, name)
    assert netguard.DEFAULT_MAX_BYTES == 2_000_000 and netguard.DEFAULT_TIMEOUT == 20.0
