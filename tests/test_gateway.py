"""Tests for architect.gateway: auth, pairing, CSRF, API routes, SSE, static files,
the /v1 and classic proxies, and the Gateway listeners."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ctypes
import hashlib
import io
import ipaddress
import json
import logging
import os
import re
import socket
import struct
import sys
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from multidict import CIMultiDict

from architect.gateway import Auth, Gateway, create_app, create_classic_app, get_auth
from architect.gateway import auth as auth_mod
from architect.gateway import proxy as proxy_mod
from architect.gateway import server as server_mod
from architect.gateway.auth import (
    CODE_ALPHABET, COOKIE_NAME, DeviceStore, PairingCodes, RateLimiter, normalize_code, normalize_origin,
)
from architect.schema import Busy, NotFound, UserError
from tests.fakes import (
    CURRENT_MODEL, ECHO_CLIENT_GONE, ECHO_GATE, ECHO_REQUESTS, FAKE_REPLY, FakeBackend, create_echo_app, echo_hung_up,
)

TS_HOST = "pc.tail1234.ts.net"
TS_ORIGIN = f"https://{TS_HOST}"
CODE_RE = re.compile(r"^[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$")
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
INTERNAL_KEY = "internal-key-123"


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def web_dir(tmp_path):
    d = tmp_path / "web"
    (d / "assets").mkdir(parents=True)
    (d / "icons").mkdir()
    (d / "index.html").write_text("<!doctype html><title>Architect</title>INDEX-PAGE", encoding="utf-8")
    (d / "sw.js").write_text("self.addEventListener('fetch', () => {});", encoding="utf-8")
    (d / "manifest.webmanifest").write_text('{"name":"Architect"}', encoding="utf-8")
    (d / "assets" / "app.js").write_text("export const x = 1;", encoding="utf-8")
    (d / "assets" / "app.css").write_text("body{}", encoding="utf-8")
    (d / "icons" / "icon-192.png").write_bytes(PNG_1PX)
    (d / ".env").write_text("DOTFILE-SECRET", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("TOP-SECRET", encoding="utf-8")
    return d


@pytest.fixture
async def backend():
    b = FakeBackend()
    yield b
    await b.shutdown()


@pytest.fixture
def devices_path(tmp_path):
    return tmp_path / "data" / "devices.json"


@pytest.fixture
async def make_client(backend, web_dir, devices_path, clock):
    clients: list[TestClient] = []

    async def make(app=None) -> TestClient:
        if app is None:
            app = create_app(backend, port=8686, devices_path=devices_path, web_dir=web_dir, version="1.0.0",
                             clock=clock)
        c = TestClient(TestServer(app), cookie_jar=aiohttp.DummyCookieJar())
        await c.start_server()
        clients.append(c)
        return c

    yield make
    for c in clients:
        await c.close()


@pytest.fixture
async def client(make_client):
    return await make_client()


@pytest.fixture
async def echo(backend):
    server = TestServer(create_echo_app())
    await server.start_server()
    backend.upstream_value = (f"http://127.0.0.1:{server.port}", INTERNAL_KEY)
    yield server
    server.app[ECHO_GATE].set()
    await server.close()


def origin(c: TestClient) -> str:
    return f"http://127.0.0.1:{c.port}"


def local(c: TestClient, **extra: str) -> dict[str, str]:
    """Headers for a same-origin request from the PC's own browser."""
    return {"Origin": origin(c), **extra}


def remote(ip: str = "100.101.102.103", **extra: str) -> dict[str, str]:
    """Headers as tailscale serve forwards them from another device."""
    return {"Host": TS_HOST, "X-Forwarded-For": ip, "X-Forwarded-Host": TS_HOST, "X-Forwarded-Proto": "https",
            "Tailscale-User-Login": "owner@example.com", **extra}


def bearer(token: str, **extra: str) -> dict[str, str]:
    return remote(Authorization=f"Bearer {token}", **extra)


def cookie(token: str, **extra: str) -> dict[str, str]:
    return remote(Cookie=f"{COOKIE_NAME}={token}", **extra)


async def new_code(c: TestClient) -> str:
    r = await c.post("/api/devices/pair-code", json={}, headers=local(c))
    assert r.status == 200, await r.text()
    return (await r.json())["code"]


async def pair(c: TestClient, code: str, *, ip: str = "100.101.102.103", kind: str = "app",
               name: str = "Alex's iPhone", headers: dict | None = None) -> aiohttp.ClientResponse:
    return await c.post("/api/pair", json={"code": code, "name": name, "kind": kind},
                        headers=headers if headers is not None else remote(ip))


async def paired(c: TestClient, **kw) -> tuple[str, dict]:
    r = await pair(c, await new_code(c), **kw)
    assert r.status == 200, await r.text()
    body = await r.json()
    return body["token"], body["device"]


def token_cookie(resp: aiohttp.ClientResponse) -> str:
    for value in resp.headers.getall("Set-Cookie", []):
        if value.startswith(f"{COOKIE_NAME}="):
            return value
    raise AssertionError("no architect_token cookie set")


def cookie_attrs(value: str) -> dict[str, str]:
    out = {}
    for part in value.split(";")[1:]:
        k, _, v = part.strip().partition("=")
        out[k.lower()] = v
    return out


class SSE:
    """Reads Server-Sent Event blocks from an aiohttp client response."""

    def __init__(self, resp: aiohttp.ClientResponse):
        self.resp = resp
        self.buf = b""

    async def block(self, timeout: float = 3.0) -> str | None:
        async def read() -> str | None:
            while b"\n\n" not in self.buf:
                chunk = await self.resp.content.readany()
                if not chunk:
                    return None
                self.buf += chunk
            blk, self.buf = self.buf.split(b"\n\n", 1)
            return blk.decode("utf-8")

        return await asyncio.wait_for(read(), timeout)

    async def event(self, timeout: float = 3.0) -> str | None:
        while True:
            blk = await self.block(timeout)
            if blk is None or not blk.startswith(":"):
                return blk

    @staticmethod
    def data(blk: str) -> dict:
        lines = [ln[len("data: "):] for ln in blk.split("\n") if ln.startswith("data: ")]
        return json.loads("\n".join(lines))


async def raw_request(port: int, target: str, *, method: str = "GET", headers: dict | None = None) -> tuple[int, bytes]:
    """Send a request line exactly as given (clients would normalize ../ away)."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    lines = [f"{method} {target} HTTP/1.1", f"Host: 127.0.0.1:{port}", "Connection: close"]
    lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
    await writer.drain()
    data = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    status = int(data.split(b" ", 2)[1]) if data else 0
    return status, data


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ---------------------------------------------------------------------------
# Local trust
# ---------------------------------------------------------------------------


async def test_local_browser_is_trusted(client):
    r = await client.get("/api/auth")
    assert await r.json() == {"authenticated": True, "local": True, "device": None, "pairingRequired": False}
    r = await client.get("/api/status")
    assert r.status == 200
    assert (await r.json())["model"]["id"] == CURRENT_MODEL


@pytest.mark.parametrize("header,value", [
    ("X-Forwarded-For", "100.64.0.7"),
    ("X-Forwarded-Host", "127.0.0.1"),
    ("X-Forwarded-Proto", "https"),
    ("Forwarded", "for=100.64.0.7;proto=https"),
    ("Tailscale-User-Login", "someone@example.com"),
    ("X-Real-IP", "100.64.0.7"),
])
async def test_proxy_headers_disable_local_trust(client, header, value):
    r = await client.get("/api/status", headers={header: value})
    assert r.status == 401
    assert await r.json() == {"error": "pairing required"}
    r = await client.get("/api/auth", headers={header: value})
    body = await r.json()
    assert body["authenticated"] is False and body["local"] is False and body["pairingRequired"] is True


@pytest.mark.parametrize("host,status", [
    (TS_HOST, 401),
    (f"{TS_HOST}:443", 401),
    ("localhost.evil.com", 401),
    ("127.0.0.1", 401),
    ("localhost", 401),
    ("127.0.0.1:{other}", 401),
    # Our own port under another name: a web page that pointed its domain at
    # 127.0.0.1 (DNS rebinding). Refused on every route, not just "pair first".
    ("localhost.evil.com:{port}", 403),
    ("evil.com:{port}", 403),
    ("127.0.0.1.nip.io:{port}", 403),
    ("192.168.1.20:{port}", 403),
])
async def test_untrusted_host_headers(client, host, status):
    host = host.format(port=client.port, other=client.port + 1)
    r = await client.get("/api/status", headers={"Host": host})
    assert r.status == status


@pytest.mark.parametrize("host", ["localhost:{port}", "LOCALHOST:{port}", "[::1]:{port}", "127.0.0.1:{port}"])
async def test_trusted_host_headers(client, host):
    r = await client.get("/api/status", headers={"Host": host.format(port=client.port)})
    assert r.status == 200


class _Transport:
    def __init__(self, peer, sock):
        self._info = {"peername": peer, "sockname": sock}

    def get_extra_info(self, name, default=None):
        return self._info.get(name, default)

    def is_closing(self):
        return False


def mocked(remote_ip, host, *, port=8686, extra=None, headers=None):
    h = CIMultiDict()
    if host is not None:
        h.add("Host", host)
    for k, v in (extra or {}).items():
        h.add(k, v)
    for k, v in headers or []:
        h.add(k, v)
    peer = (remote_ip, 50000, 0, 0) if remote_ip and ":" in remote_ip else (remote_ip, 50000)
    return make_mocked_request("GET", "/api/status", headers=h, transport=_Transport(peer, ("127.0.0.1", port)))


@pytest.mark.parametrize("remote_ip,host,expected", [
    ("127.0.0.1", "127.0.0.1:8686", True),
    ("127.0.0.1", "localhost:8686", True),
    ("::1", "[::1]:8686", True),
    ("::1", "localhost:8686", True),
    ("::ffff:127.0.0.1", "127.0.0.1:8686", True),
    ("127.0.0.1", "127.0.0.1:8687", False),
    ("127.0.0.1", "[::1]", False),
    ("127.0.0.1", None, False),
    ("127.0.0.1", "localhost.evil.com:8686", False),
    ("127.0.0.1", "localhost:8686.evil.com", False),
    ("127.0.0.1", TS_HOST, False),
    ("192.168.1.5", "127.0.0.1:8686", False),
    ("100.64.0.9", "localhost:8686", False),
    ("::ffff:192.168.1.5", "127.0.0.1:8686", False),
    ("fe80::1%eth0", "[::1]:8686", False),
    ("not-an-ip", "127.0.0.1:8686", False),
])
def test_is_local_request(remote_ip, host, expected, monkeypatch):
    assert Auth.looks_local(mocked(remote_ip, host)) is expected
    # The full check also asks who opened the connection (here: always Architect's own user).
    monkeypatch.setattr(auth_mod, "_same_user_peer", lambda *ends: True)
    assert Auth.is_local_request(mocked(remote_ip, host)) is expected


def test_is_local_request_rejects_duplicate_host_and_proxy_headers():
    assert Auth.looks_local(mocked("127.0.0.1", None, headers=[("Host", "127.0.0.1:8686"),
                                                               ("Host", "evil.com")])) is False
    for name in auth_mod.PROXY_HEADERS:
        assert Auth.looks_local(mocked("127.0.0.1", "127.0.0.1:8686", extra={name: "x"})) is False


def test_client_ip_trusts_forwarded_for_only_from_tailscale_serve():
    ts = {"X-Forwarded-Host": TS_HOST, "X-Forwarded-Proto": "https"}
    assert Auth.client_ip(mocked("127.0.0.1", TS_HOST, extra={"X-Forwarded-For": "6.6.6.6, 100.64.0.9", **ts})) \
        == "100.64.0.9"
    assert Auth.client_ip(mocked("192.168.1.5", "x", extra={"X-Forwarded-For": "6.6.6.6", **ts})) == "192.168.1.5"
    assert Auth.client_ip(mocked("127.0.0.1", "x", extra={"X-Forwarded-For": "garbage", **ts})) == "127.0.0.1"
    assert Auth.client_ip(mocked("::ffff:10.0.0.2", "x")) == "10.0.0.2"
    # tailscale serve always adds X-Forwarded-Host and -Proto. Without them the
    # address is just a claim (any local program could rotate it to dodge the
    # per-address pairing limit), so the real peer address counts.
    assert Auth.client_ip(mocked("127.0.0.1", TS_HOST, extra={"X-Forwarded-For": "100.64.0.9"})) == "127.0.0.1"
    assert Auth.client_ip(mocked("127.0.0.1", TS_HOST, extra={"X-Forwarded-For": "100.64.0.9",
                                                              "X-Forwarded-Host": TS_HOST})) == "127.0.0.1"


async def test_require_login_on_pc_disables_local_trust(client, backend):
    backend._settings["requireLoginOnPC"] = True
    r = await client.get("/api/status")
    assert r.status == 401
    r = await client.get("/api/auth")
    assert await r.json() == {"authenticated": False, "local": True, "device": None, "pairingRequired": True}
    # The PC's browser can still pair (code shown by the tray, for example) and then works by cookie.
    code, _ = get_auth(client.server.app).new_pair_code()
    r = await client.post("/api/pair", json={"code": code, "name": "PC", "kind": "browser"}, headers=local(client))
    assert r.status == 200
    tok = (await r.json())["token"]
    r = await client.get("/api/status", headers={"Cookie": f"{COOKIE_NAME}={tok}"})
    assert r.status == 200


async def test_unreadable_setting_fails_closed(client, backend):
    backend.failures["settings"] = RuntimeError("config broken")
    r = await client.get("/api/status")
    assert r.status == 401


async def test_other_os_users_on_this_pc_are_not_trusted(client, backend, monkeypatch):
    """Loopback is shared by every account and service on Windows. A program of
    another user must not count as "this PC": it could pick the program Architect
    runs (enginePath), read every chat or make pairing codes for itself."""
    seen = []

    def other_user(*ends):
        seen.append(ends)
        return False

    monkeypatch.setattr(auth_mod, "_same_user_peer", other_user)
    r = await client.get("/api/auth")
    assert await r.json() == {"authenticated": False, "local": False, "device": None, "pairingRequired": True}
    assert (await client.get("/api/chats")).status == 401
    assert (await client.get("/api/logs")).status == 401
    r = await client.put("/api/settings", json={"engineBackend": "custom", "enginePath": "C:/Users/Public/x.exe"},
                         headers=local(client))
    assert r.status == 401
    assert (await client.post("/api/devices/pair-code", json={}, headers=local(client))).status == 401
    assert not backend.called("update_settings")
    # The lookup was about this very connection: the client's end and our port.
    client_ip, _client_port, server_ip, server_port = seen[0]
    assert str(client_ip) == "127.0.0.1" and str(server_ip) == "127.0.0.1" and server_port == client.port


async def test_owner_check_runs_once_per_connection(client, monkeypatch):
    calls = []
    monkeypatch.setattr(auth_mod, "_same_user_peer", lambda *ends: calls.append(ends) or True)
    for _ in range(5):
        assert (await client.get("/api/status")).status == 200
    assert 1 <= len(calls) <= 2  # keep-alive requests reuse the verdict of their connection


async def test_system_that_cannot_tell_falls_back_to_loopback(client, monkeypatch):
    monkeypatch.setattr(auth_mod, "_same_user_peer", lambda *ends: None)
    assert (await client.get("/api/status")).status == 200


@contextlib.contextmanager
def as_another_user(monkeypatch):
    """Inside the block, every connection looks as if another account on this PC opened it."""
    with monkeypatch.context() as m:
        m.setattr(auth_mod, "_same_user_peer", lambda *ends: False)
        auth_mod._owner_cache.clear()  # the verdict is remembered per connection
        try:
            yield
        finally:
            auth_mod._owner_cache.clear()


DEVICE_KEYS = {"id", "name", "kind", "createdAt", "lastSeen", "lastIp", "current"}
PRIVATE_PATHS = ("/api/chats", "/api/settings", "/api/devices", "/api/logs", "/api/status")


def stored_devices(devices_path) -> dict[str, dict]:
    return {d["id"]: d for d in json.loads(devices_path.read_text(encoding="utf-8"))["devices"]}


async def test_token_of_a_browser_on_this_pc_only_works_from_this_pc(client, backend, devices_path, monkeypatch,
                                                                     caplog):
    """Browsers send a cookie for 127.0.0.1 to every port. With "Require pairing on
    this PC" on, a web server that another account runs on this PC can therefore
    read the cookie of the PC's own browser. That token must be worthless to it:
    as a Bearer token or a cookie, from that account or from any other device."""
    backend._settings["requireLoginOnPC"] = True
    auth = get_auth(client.server.app)
    code, _ = auth.new_pair_code()  # shown by the tray
    r = await client.post("/api/pair", json={"code": code, "name": "PC", "kind": "browser"}, headers=local(client))
    assert r.status == 200
    body = await r.json()
    tok, dev = body["token"], body["device"]
    assert set(dev) == DEVICE_KEYS  # what the API shows of a device is unchanged
    assert token_cookie(r).split(";")[0] == f"{COOKIE_NAME}={tok}"
    pc_cookie, pc_bearer = {"Cookie": f"{COOKIE_NAME}={tok}"}, {"Authorization": f"Bearer {tok}"}

    # The PC's own browser (and the owner's own programs) are signed in.
    for h in (pc_cookie, pc_bearer):
        for path in PRIVATE_PATHS:
            assert (await client.get(path, headers=h)).status == 200, (h, path)

    # The same token from another device, through tailscale serve: no sign-in at all.
    auth_mod._owner_log_times.clear()
    with caplog.at_level(logging.WARNING, logger="architect.gateway.auth"):
        for h in (bearer(tok), cookie(tok)):
            for path in PRIVATE_PATHS:
                assert (await client.get(path, headers=h)).status == 401, (h, path)
    assert caplog.text.count("Architect refused it") == 1  # said once, not once per request
    assert tok not in caplog.text
    r = await client.get("/api/auth", headers=bearer(tok))
    assert await r.json() == {"authenticated": False, "local": False, "device": None, "pairingRequired": True}
    r = await client.post("/api/logout", headers=bearer(tok))
    assert r.status == 401 and dev["id"] in auth.devices  # nor can it sign the browser out
    # Anything that went through a proxy isn't this PC.
    for name in ("X-Forwarded-For", "Via", "Tailscale-User-Login"):
        assert (await client.get("/api/chats", headers={**pc_bearer, name: "x"})).status == 401, name
    assert (await client.get("/api/chats", headers={**pc_cookie, "Host": TS_HOST})).status == 401

    # Another account on this PC (where the token would have been collected): the same.
    with as_another_user(monkeypatch):
        for h in (pc_cookie, pc_bearer):
            for path in PRIVATE_PATHS:
                assert (await client.get(path, headers=h)).status == 401, (h, path)
        r = await client.get("/api/auth", headers=pc_bearer)
        assert await r.json() == {"authenticated": False, "local": False, "device": None, "pairingRequired": True}
        assert not auth.still_valid(auth_mod.AuthResult("bearer", dev["id"], False))

    # The owner's browser was never affected, and the rule survives a restart.
    assert (await client.get("/api/chats", headers=pc_cookie)).status == 200
    assert stored_devices(devices_path)[dev["id"]]["localOnly"] is True
    again = Auth(devices_path)
    assert again.devices.find_by_token(tok) == dev["id"] and again.devices.local_only(dev["id"])


async def test_tokens_of_other_devices_and_accounts_work_as_before(client, devices_path, monkeypatch):
    auth = get_auth(client.server.app)
    # A phone's browser, the iPhone app and an API key, paired through tailscale serve.
    tokens = {kind: await paired(client, kind=kind) for kind in ("browser", "app", "api")}
    for kind, (tok, dev) in tokens.items():
        assert not auth.devices.local_only(dev["id"]), kind
        assert (await client.get("/api/models", headers=bearer(tok))).status == 200, kind
        assert (await client.get("/api/models", headers=cookie(tok, Origin=TS_ORIGIN))).status == 200, kind
        assert (await client.get("/api/models", headers={"Authorization": f"Bearer {tok}"})).status == 200, kind
        assert not auth.devices.local_only(dev["id"]), kind  # using it never ties it to the PC
    # A program on this PC that pairs as an app or makes an API key keeps a token it can use anywhere.
    for kind in ("app", "api"):
        code, _ = auth.new_pair_code(api_only=kind == "api")
        r = await client.post("/api/pair", json={"code": code, "kind": kind}, headers=local(client))
        tok = (await r.json())["token"]
        assert (await client.get("/api/models", headers=bearer(tok))).status == 200, kind
    # Another account on this PC that the owner gave a code: its browser isn't "this PC",
    # so its token isn't tied to it (it could never use it otherwise).
    code, _ = auth.new_pair_code()
    with as_another_user(monkeypatch):
        r = await client.post("/api/pair", json={"code": code, "name": "Sam", "kind": "browser"},
                              headers=local(client))
        assert r.status == 200
        tok = (await r.json())["token"]
        sam = {"Cookie": f"{COOKIE_NAME}={tok}"}
        assert (await client.get("/api/chats", headers=sam)).status == 200
        assert (await client.get("/api/chats", headers=sam)).status == 200
    assert all("localOnly" not in d for d in stored_devices(devices_path).values())


async def test_browser_paired_on_this_pc_before_the_rule_is_tied_to_it_on_next_use(client, backend, devices_path,
                                                                                   monkeypatch):
    """Architect 1.0.0 paired the PC's browser without ``localOnly``. Its cookie can
    only arrive from the PC out of a browser on the PC, so the first time it does,
    the token is tied to the PC; a copy someone collected stops working."""
    monkeypatch.setattr(server_mod, "SSE_PING_SECONDS", 0.05)
    backend._settings["requireLoginOnPC"] = True
    auth = get_auth(client.server.app)
    tok, dev = await auth.devices.add("PC", "browser", "127.0.0.1")  # as 1.0.0 stored it
    assert "localOnly" not in stored_devices(devices_path)[dev["id"]]
    pc_cookie, pc_bearer = {"Cookie": f"{COOKIE_NAME}={tok}"}, {"Authorization": f"Bearer {tok}"}
    # A Bearer token says nothing about where it is kept: nothing changes.
    assert (await client.get("/api/chats", headers=pc_bearer)).status == 200
    assert (await client.get("/api/chats", headers=bearer(tok))).status == 200
    events = await client.get("/api/events", headers=bearer(tok))  # a collected copy, in use
    sse = SSE(events)
    assert (await sse.block()).startswith("event: status")
    # The browser on the PC comes back.
    assert (await client.get("/api/chats", headers=pc_cookie)).status == 200
    assert auth.devices.local_only(dev["id"])
    for h in (bearer(tok), cookie(tok)):
        assert (await client.get("/api/chats", headers=h)).status == 401
    for _ in range(50):  # and its open stream ends
        if await sse.block() is None:
            break
    else:
        raise AssertionError("stream did not end")
    for h in (pc_cookie, pc_bearer):
        assert (await client.get("/api/chats", headers=h)).status == 200
    await auth.devices.flush()
    assert stored_devices(devices_path)[dev["id"]]["localOnly"] is True


def test_device_store_reads_local_only_strictly(tmp_path, clock):
    path = tmp_path / "devices.json"
    entries = [{"id": f"{i:016x}", "name": "PC", "kind": "browser", "tokenHash": f"{i:064x}", **extra}
               for i, extra in enumerate([{"localOnly": True}, {}, {"localOnly": "yes"}, {"localOnly": 1}])]
    path.write_text(json.dumps({"version": 1, "devices": entries}), encoding="utf-8")
    store = DeviceStore(path, clock=clock)
    assert [store.local_only(e["id"]) for e in entries] == [True, False, False, False]
    assert not store.local_only("f" * 16) and not store.local_only(None)
    assert all(set(d) == DEVICE_KEYS for d in store.list())


def _connected_pair():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    cli = socket.create_connection(srv.getsockname())
    conn, _ = srv.accept()
    return srv, cli, conn


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc/net/tcp")
def test_linux_owner_check_reads_the_socket_owner(monkeypatch):
    srv, cli, conn = _connected_pair()
    try:
        c_ip, c_port = cli.getsockname()
        s_ip, s_port = srv.getsockname()
        ends = (ipaddress.ip_address(c_ip), c_port, ipaddress.ip_address(s_ip), s_port)
        assert auth_mod._same_user_peer(*ends) is True
        assert auth_mod._same_user_peer(ends[0], c_port, ends[2], s_port + 1 if s_port < 65535 else 1) is False
        uid = os.geteuid()
        monkeypatch.setattr(os, "geteuid", lambda: uid + 1)  # as if Architect ran as someone else
        assert auth_mod._same_user_peer(*ends) is False
    finally:
        for s in (conn, cli, srv):
            s.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows API")
def test_windows_owner_check_finds_our_own_connection():
    srv, cli, conn = _connected_pair()
    try:
        c_ip, c_port = cli.getsockname()
        s_ip, s_port = srv.getsockname()
        ends = (ipaddress.ip_address(c_ip), c_port, ipaddress.ip_address(s_ip), s_port)
        assert auth_mod._same_user_peer(*ends) is True
        assert auth_mod._same_user_peer(ends[0], c_port, ends[2], s_port + 1 if s_port < 65535 else 1) is False
        assert auth_mod._Win().own_sid  # the token query itself works
    finally:
        for s in (conn, cli, srv):
            s.close()


def _win_port(port: int) -> int:
    """A port as GetExtendedTcpTable stores it: network byte order in a little-endian DWORD."""
    return int.from_bytes(port.to_bytes(2, "big") + b"\0\0", "little")


def test_tcp_table_parser_matches_the_documented_layout():
    lo = b"\x7f\x00\x00\x01"
    addr = int.from_bytes(lo, "little")  # in_addr kept in network byte order
    # MIB_TCPTABLE_OWNER_PID: dwNumEntries, then rows of 6 DWORDs
    # (dwState, dwLocalAddr, dwLocalPort, dwRemoteAddr, dwRemotePort, dwOwningPid).
    rows = [(2, addr, _win_port(8686), addr, _win_port(50123), 111),   # Architect's end
            (5, addr, _win_port(50123), addr, _win_port(8686), 222)]   # the client's end
    raw = struct.pack("<I", len(rows)) + b"".join(struct.pack("<6I", *r) for r in rows)
    assert auth_mod._ROW4.size == 24 and auth_mod._ROW6.size == 56
    find = auth_mod.find_pid_in_tcp_table
    assert find(raw, False, lo, 50123, lo, 8686) == 222
    assert find(raw, False, lo, 8686, lo, 50123) == 111
    assert find(raw, False, lo, 50124, lo, 8686) is None
    assert find(raw[:-10], False, lo, 50123, lo, 8686) is None  # a short buffer is never over-read
    assert find(b"", False, lo, 50123, lo, 8686) is None
    # MIB_TCP6TABLE_OWNER_PID rows: ucLocalAddr[16], dwLocalScopeId, dwLocalPort, ucRemoteAddr[16],
    # dwRemoteScopeId, dwRemotePort, dwState, dwOwningPid.
    v6 = ipaddress.IPv6Address("::1").packed
    row6 = v6 + struct.pack("<II", 0, _win_port(50123)) + v6 + struct.pack("<IIII", 0, _win_port(8686), 5, 333)
    raw6 = struct.pack("<I", 1) + row6
    assert find(raw6, True, v6, 50123, v6, 8686) == 333
    assert find(raw6, True, v6, 8686, v6, 50123) is None


# macOS's net.inet.tcp.pcblist_n, as xnu lays it out (bsd/netinet/in_pcblist.c, get_pcblist_n):
# struct xinpgen, then per socket xinpcb_n, xsocket_n, 2 x xsockbuf_n, xsockstat_n, xtcpcb_n
# (each padded to 8 bytes), then struct xinpgen again. The records are built from their xnu
# declarations, which sit inside "#pragma pack(4)" (netinet/in_pcb.h, sys/socketvar.h).
LO4, LO6 = ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1")


class _In6Addr(ctypes.Union):
    """struct in6_addr, or struct in_addr_4in6 (12 bytes of padding, then the IPv4 address)."""
    _fields_ = [("s6_addr", ctypes.c_uint8 * 16), ("s6_addr32", ctypes.c_uint32 * 4)]


def _xnu_struct(fields: list[tuple[str, Any]], pack: int | None) -> Any:
    attrs: dict[str, Any] = {"_fields_": fields}
    if pack:
        attrs.update(_pack_=pack, _layout_="ms")  # (#pragma pack(n): fields aligned to n at most)
    return type("XnuStruct", (ctypes.Structure,), attrs)


def _xinpcb_n_type(pack: int | None = 4) -> Any:
    """struct xinpcb_n."""
    depend6 = _xnu_struct([("inp6_hlim", ctypes.c_uint8), ("inp6_cksum", ctypes.c_int),
                           ("inp6_ifindex", ctypes.c_ushort), ("inp6_hops", ctypes.c_short)], pack)
    return _xnu_struct([
        ("xi_len", ctypes.c_uint32), ("xi_kind", ctypes.c_uint32), ("xi_inpp", ctypes.c_uint64),
        ("inp_fport", ctypes.c_ushort), ("inp_lport", ctypes.c_ushort), ("inp_ppcb", ctypes.c_uint64),
        ("inp_gencnt", ctypes.c_uint64), ("inp_flags", ctypes.c_int), ("inp_flow", ctypes.c_uint32),
        ("inp_vflag", ctypes.c_uint8), ("inp_ip_ttl", ctypes.c_uint8), ("inp_ip_p", ctypes.c_uint8),
        ("inp_dependfaddr", _In6Addr), ("inp_dependladdr", _In6Addr),
        ("inp4_ip_tos", ctypes.c_uint8),  # (struct inp_depend4)
        ("inp_depend6", depend6), ("inp_flowhash", ctypes.c_uint32), ("inp_flags2", ctypes.c_uint32)], pack)


def _xsocket_n_type(pack: int | None = 4, so_options: Any = ctypes.c_uint32) -> Any:
    """struct xsocket_n (so_options was a short in old xnu, such as macOS 10.7's)."""
    return _xnu_struct([
        ("xso_len", ctypes.c_uint32), ("xso_kind", ctypes.c_uint32), ("xso_so", ctypes.c_uint64),
        ("so_type", ctypes.c_short), ("so_options", so_options), ("so_linger", ctypes.c_short),
        ("so_state", ctypes.c_short), ("so_pcb", ctypes.c_uint64), ("xso_protocol", ctypes.c_int),
        ("xso_family", ctypes.c_int), ("so_qlen", ctypes.c_short), ("so_incqlen", ctypes.c_short),
        ("so_qlimit", ctypes.c_short), ("so_timeo", ctypes.c_short), ("so_error", ctypes.c_ushort),
        ("so_pgid", ctypes.c_int), ("so_oobmark", ctypes.c_uint32), ("so_uid", ctypes.c_uint32),
        ("so_last_pid", ctypes.c_int), ("so_e_pid", ctypes.c_int), ("so_gencnt", ctypes.c_uint64),
        ("so_flags", ctypes.c_uint32), ("so_flags1", ctypes.c_uint32), ("so_usecount", ctypes.c_int32),
        ("so_retaincnt", ctypes.c_int32), ("xso_filter_flags", ctypes.c_uint32)], pack)


def _record(rec: Any) -> bytes:
    raw = bytes(rec)
    return raw + bytes(-len(raw) % 8)


def _xinpgen(count: int) -> bytes:
    return struct.pack("=IIQQ", 24, count, 7, 9)


def _xinpcb_n(local: Any, lport: int, foreign: Any, fport: int, pack: int | None = 4) -> bytes:
    def addr(a: Any) -> Any:
        return _In6Addr(s6_addr=(ctypes.c_uint8 * 16)(*(bytes(12) + a.packed if a.version == 4 else a.packed)))
    t = _xinpcb_n_type(pack)
    return _record(t(xi_len=ctypes.sizeof(t), xi_kind=0x010, xi_inpp=0xFFFF0001, inp_fport=socket.htons(fport),
                     inp_lport=socket.htons(lport), inp_ppcb=0xFFFF0002, inp_gencnt=3,
                     inp_vflag=0x1 if local.version == 4 else 0x2, inp_ip_ttl=64, inp_ip_p=6,
                     inp_dependfaddr=addr(foreign), inp_dependladdr=addr(local)))


def _xsocket_n(uid: int, protocol: int = 6, family: int = 2, pack: int | None = 4,
               so_options: Any = ctypes.c_uint32) -> bytes:
    t = _xsocket_n_type(pack, so_options)
    return _record(t(xso_len=ctypes.sizeof(t), xso_kind=0x001, xso_so=0xFFFF0003, so_type=1, so_state=2,
                     so_pcb=0xFFFF0004, xso_protocol=protocol, xso_family=family, so_uid=uid,
                     so_last_pid=4321, so_e_pid=4321, so_gencnt=5, so_usecount=1))


def _item(local: Any, lport: int, foreign: Any, fport: int, uid: int, pack: int | None = 4, **sock: Any) -> bytes:
    sock.setdefault("family", 2 if local.version == 4 else 30)
    xsockbuf_n = struct.pack("=IIIIIIihh", 32, 0x002, 0, 0, 0, 0, 0, 0, 0)
    xsockstat_n = struct.pack("=II", 136, 0x008) + bytes(128)
    xtcpcb_n = struct.pack("=II", 236, 0x020) + bytes(228) + bytes(4)  # (padded to 240)
    return (_xinpcb_n(local, lport, foreign, fport, pack) + _xsocket_n(uid, pack=pack, **sock) + xsockbuf_n
            + xsockbuf_n.replace(struct.pack("=I", 0x002), struct.pack("=I", 0x004), 1) + xsockstat_n + xtcpcb_n)


def _pcblist(*items: bytes) -> bytes:
    return _xinpgen(len(items)) + b"".join(items) + _xinpgen(len(items))


def _m16(a: Any) -> bytes:
    return a.packed if a.version == 6 else ipaddress.IPv6Address(f"::ffff:{a}").packed


def test_mac_tcp_list_parser_reads_the_fields_where_xnu_puts_them():
    inpcb, sock = _xinpcb_n_type(), _xsocket_n_type()
    assert (ctypes.sizeof(inpcb), ctypes.sizeof(sock)) == (104, 104)
    assert (inpcb.inp_fport.offset, inpcb.inp_lport.offset, inpcb.inp_vflag.offset, inpcb.inp_dependfaddr.offset,
            inpcb.inp_dependladdr.offset + 16) == (auth_mod._XINPCB_PORTS, auth_mod._XINPCB_PORTS + 2,
                                                  auth_mod._XINPCB_VFLAG, auth_mod._XINPCB_FADDR,
                                                  auth_mod._XINPCB_MIN)
    assert inpcb.inp_dependladdr.offset == auth_mod._XINPCB_LADDR
    assert (sock.xso_protocol.offset, sock.xso_family.offset, sock.so_uid.offset, sock.so_uid.offset + 4) == (
        auth_mod._XSOCKET_PROTOCOL, auth_mod._XSOCKET_FAMILY, auth_mod._XSOCKET_UID, auth_mod._XSOCKET_MIN)


def test_mac_tcp_list_parser_matches_the_kernel_layout():
    me = os.geteuid() if hasattr(os, "geteuid") else 501
    raw = _pcblist(_item(LO4, 8686, LO4, 0, me),  # Architect's listener
                   _item(LO4, 50123, LO4, 8686, me),  # a browser's end
                   _item(LO4, 8686, LO4, 50123, me),  # Architect's end
                   _item(LO6, 50200, LO6, 8686, 502),  # another user's program, over IPv6
                   _item(LO4, 50300, LO4, 8686, 503, protocol=17))  # not a TCP socket record
    item = 104 + 104 + 32 + 32 + 136 + 240
    assert len(_item(LO4, 1, LO4, 2, 3)) == item
    assert auth_mod.parse_darwin_pcblist(raw) == [
        (_m16(LO4), 8686, _m16(LO4), 0, me), (_m16(LO4), 50123, _m16(LO4), 8686, me),
        (_m16(LO4), 8686, _m16(LO4), 50123, me), (_m16(LO6), 50200, _m16(LO6), 8686, 502)]
    # A record that doesn't fit the buffer ends the list; nothing is read past the end.
    assert auth_mod.parse_darwin_pcblist(raw[:24 + item + 100]) == [(_m16(LO4), 8686, _m16(LO4), 0, me)]
    assert auth_mod.parse_darwin_pcblist(b"") == [] and auth_mod.parse_darwin_pcblist(bytes(64)) == []


def test_mac_owner_check_needs_its_own_end_of_the_connection_in_the_list(monkeypatch):
    me = 501
    monkeypatch.setattr(os, "geteuid", lambda: me, raising=False)

    def check(*items: bytes, client: Any = LO4, cport: int = 50123, server: Any = LO4) -> Any:
        return auth_mod._macos_same_user(client, cport, server, 8686, read=lambda: _pcblist(*items))

    ours = _item(LO4, 8686, LO4, 50123, me)
    assert check(_item(LO4, 50123, LO4, 8686, me), ours) is True
    assert check(_item(LO4, 50123, LO4, 8686, 502), ours) is False  # another user's program
    assert check(ours) is False  # its end isn't listed (gone, or hidden from this user)
    # Without Architect's own end where it must be, this macOS lists connections differently:
    # it can't tell (and the loopback rule decides, as before), never "a stranger".
    assert check(_item(LO4, 50123, LO4, 8686, me)) is None
    assert check(_item(LO4, 50123, LO4, 8686, me), _item(LO4, 8686, LO4, 50123, 0)) is None
    v6ours = _item(LO6, 8686, LO6, 50123, me)
    assert check(_item(LO6, 50123, LO6, 8686, me), v6ours, client=LO6, server=LO6) is True
    assert check(_item(LO6, 50123, LO6, 8686, 0), v6ours, client=LO6, server=LO6) is False

    def broken() -> bytes:
        raise OSError(1, "Operation not permitted")

    assert auth_mod._macos_same_user(LO4, 50123, LO4, 8686, read=broken) is None


def test_mac_owner_check_cant_tell_when_macos_lays_its_list_out_otherwise(monkeypatch):
    # Natural alignment (what Architect 0.2.2's first try assumed: on a real Mac it found
    # nothing), or old xnu's short so_options: Architect's own end isn't found as its own, so it
    # can't tell and the loopback rule decides, as before. Never "a stranger", never "you".
    me = 501
    monkeypatch.setattr(os, "geteuid", lambda: me, raising=False)
    for layout in ({"pack": None}, {"pack": 4, "so_options": ctypes.c_short}):
        for uid in (me, 502):
            raw = _pcblist(_item(LO4, 50123, LO4, 8686, uid, **layout), _item(LO4, 8686, LO4, 50123, me, **layout))
            assert auth_mod._macos_same_user(LO4, 50123, LO4, 8686, read=lambda raw=raw: raw) is None, layout


def _pcblist_dump(raw: bytes, *ports: int) -> str:
    """For a failing test on a Mac: how the kernel's list begins, and the records of the
    sockets on ``ports``, so their layout can be read off."""
    lines = [f"{len(raw)} bytes"]
    off, n, after = (struct.unpack_from("=I", raw)[0] if len(raw) >= 4 else len(raw)), 0, 0
    marks = {struct.pack(">HH", a, b) for a in ports for b in ports}
    while off + 8 <= len(raw) and n < 5000:
        length, kind = struct.unpack_from("=II", raw, off)
        rec = raw[off:off + max(length, 8)]
        if kind == 0x010 and rec[16:20] in marks:
            after = 2
        if n < 7 or after:
            lines.append(f"@{off} len {length} kind {kind:#x}: {rec[:112].hex()}")
            after = max(after - 1, 0)
        if length < 8:
            break
        off, n = off + ((length + 7) & ~7), n + 1
    return "\n".join(lines[:40])


@pytest.mark.skipif(sys.platform != "darwin", reason="reads macOS's list of TCP connections")
def test_macos_owner_check_finds_our_own_connection(monkeypatch):
    srv, cli, conn = _connected_pair()
    try:
        c_ip, c_port = cli.getsockname()
        s_ip, s_port = srv.getsockname()
        ends = (ipaddress.ip_address(c_ip), c_port, ipaddress.ip_address(s_ip), s_port)
        raw = auth_mod._darwin_tcp_pcblist()
        listed = auth_mod.parse_darwin_pcblist(raw)
        c16, s16 = _m16(ends[0]), _m16(ends[2])
        why = _pcblist_dump(raw, c_port, s_port)
        assert (c16, c_port, s16, s_port, os.geteuid()) in listed, why  # the client's end
        assert (s16, s_port, c16, c_port, os.geteuid()) in listed, why  # the server's end
        assert auth_mod._same_user_peer(*ends) is True
        # Under another uid, Architect's own end no longer looks like Architect's: it can't tell.
        uid = os.geteuid()
        monkeypatch.setattr(os, "geteuid", lambda: uid + 1)
        assert auth_mod._same_user_peer(*ends) is None
    finally:
        for s in (conn, cli, srv):
            s.close()


def test_a_transport_without_addresses_is_not_trusted():
    assert auth_mod.connection_is_same_user(None) is False


# ---------------------------------------------------------------------------
# Pairing
# ---------------------------------------------------------------------------


def test_code_format_and_entropy(clock):
    assert len(set(CODE_ALPHABET)) == 32 and auth_mod.CODE_LENGTH == 8  # 8 x 5 bits = 40 bits
    codes = PairingCodes(clock, max_active=1000)
    seen = set()
    for _ in range(200):
        code, expires = codes.new()
        assert CODE_RE.match(code)
        assert expires == clock() + 600
        seen.add(code)
    assert len(seen) == 200


@pytest.mark.parametrize("text", ["abcd-efgh", "ABCDEFGH", " abcd efgh ", "AbCd\u2013eFgH", "ab cd-ef gh"])
def test_normalize_code_variants(text):
    assert normalize_code(text) == "ABCDEFGH"


@pytest.mark.parametrize("text", ["", "ABCD-EFG", "ABCD-EFGHJ", "ABCD-EFG1", "ABCD-EFGO", None, 12345678,
                                  ["ABCDEFGH"], "A" * 100])
def test_normalize_code_rejects(text):
    assert normalize_code(text) == ""


def test_pairing_codes_bounded_and_expire(clock):
    codes = PairingCodes(clock)
    made = [codes.new()[0] for _ in range(20)]
    assert len(codes) == auth_mod.MAX_ACTIVE_CODES
    assert codes.redeem(made[-1]) and not codes.redeem(made[0])
    clock.advance(601)
    assert len(codes) == 0
    assert not codes.redeem(made[-1])


async def test_pair_happy_path_case_and_dash_insensitive(client, devices_path):
    code = await new_code(client)
    r = await pair(client, code.lower().replace("-", " "))
    assert r.status == 200
    assert r.headers["Cache-Control"] == "no-store"
    body = await r.json()
    token, device = body["token"], body["device"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)  # 32 random bytes
    assert device["kind"] == "app" and device["name"] == "Alex's iPhone" and device["current"] is True
    assert device["lastIp"] == "100.101.102.103"
    # Only the SHA-256 of the token is stored.
    text = devices_path.read_text(encoding="utf-8")
    assert token not in text
    stored = json.loads(text)["devices"]
    assert stored[0]["tokenHash"] == hashlib.sha256(token.encode()).hexdigest()
    # The token is never shown again.
    r = await client.get("/api/devices")
    listing = await r.text()
    assert token not in listing and "tokenHash" not in listing
    r = await client.get("/api/auth", headers=bearer(token))
    auth = await r.json()
    assert auth["authenticated"] and not auth["local"] and auth["device"]["id"] == device["id"]
    assert "tokenHash" not in auth["device"]


async def test_pair_code_expires(client, clock):
    code = await new_code(client)
    clock.advance(599)
    assert (await pair(client, code)).status == 200
    code = await new_code(client)
    clock.advance(601)
    r = await pair(client, code)
    assert r.status == 400
    assert "didn't work" in (await r.json())["error"]


async def test_pair_code_redeemable_three_times(client):
    code = await new_code(client)
    for _ in range(3):
        assert (await pair(client, code)).status == 200
    assert (await pair(client, code)).status == 400


async def test_pair_rate_limit_per_ip(client, clock):
    for _ in range(10):
        assert (await pair(client, "ZZZZ-ZZZZ", ip="100.64.0.66")).status == 400
    good = await new_code(client)
    r = await pair(client, good, ip="100.64.0.66")
    assert r.status == 429
    assert int(r.headers["Retry-After"]) > 0
    assert "Too many" in (await r.json())["error"]
    # Another device is not affected, and the limit ends after the window.
    assert (await pair(client, good, ip="100.64.0.77")).status == 200
    clock.advance(601)
    assert (await pair(client, await new_code(client), ip="100.64.0.66")).status == 200


async def test_pair_rate_limit_global(client):
    """Many wrong codes from many addresses cancel the open codes (so guessing
    can't go on against them) but never lock pairing: a new code works."""
    auth = get_auth(client.server.app)
    old = await new_code(client)
    for i in range(auth_mod.FAIL_LIMIT_TOTAL):
        with pytest.raises(UserError) as info:
            await auth.pair("ZZZZ-ZZZZ", "x", "app", f"100.64.{i // 9}.{i % 9}")
        assert info.value.status == 400  # never 429 for an address with few failures
    assert (await pair(client, old, ip="100.70.0.1")).status == 400  # cancelled
    r = await pair(client, await new_code(client), ip="100.70.0.2")
    assert r.status == 200
    # ...and it keeps working: the count starts again.
    for i in range(20):
        await pair(client, "ZZZZ-ZZZZ", ip=f"100.71.{i}.1")
    assert (await pair(client, await new_code(client), ip="100.70.0.3")).status == 200


async def test_pair_malformed_codes_count_as_failures(client):
    for bad in (None, 5, "", "x" * 60, ["A"]):
        r = await client.post("/api/pair", json={"code": bad, "kind": "app"}, headers=remote("100.64.0.88"))
        assert r.status == 400
    assert get_auth(client.server.app).ip_failures.retry_after("100.64.0.88") == 0  # 5 < 10
    assert len(get_auth(client.server.app).ip_failures) == 1


async def test_pair_uses_constant_time_compare(client, monkeypatch):
    calls = []
    real = auth_mod.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(auth_mod, "compare_digest", spy)
    code = await new_code(client)
    await new_code(client)
    assert (await pair(client, code)).status == 200
    raw = code.replace("-", "").encode()
    assert (raw, raw) in calls
    assert sum(1 for a, b in calls if b == raw) >= 2  # compared against every live code


@pytest.mark.parametrize("body,status", [
    ({"code": "ABCD-EFGH", "kind": "admin"}, 400),
    ({"code": "ABCD-EFGH", "kind": None}, 400),
])
async def test_pair_rejects_bad_kind(client, body, status):
    r = await client.post("/api/pair", json=body, headers=remote())
    assert r.status == status


async def test_pair_requires_json_and_same_origin(client):
    code = await new_code(client)
    r = await client.post("/api/pair", data=json.dumps({"code": code}), headers=remote(**{"Content-Type": "text/plain"}))
    assert r.status == 415
    r = await client.post("/api/pair", data=f"code={code}",
                          headers=remote(**{"Content-Type": "application/x-www-form-urlencoded"}))
    assert r.status == 415
    r = await client.post("/api/pair", json={"code": code}, headers=remote(Origin="https://evil.example"))
    assert r.status == 403
    r = await client.post("/api/pair", data="x" * 5000, headers=remote(**{"Content-Type": "application/json"}))
    assert r.status == 413
    r = await client.post("/api/pair", json={"code": code, "name": "x"}, headers=remote(Origin=TS_ORIGIN))
    assert r.status == 200


async def test_pair_cleans_device_name(client):
    _, dev = await paired(client, name="  Alex's\x07   iPhone\u202e " + "x" * 200)
    assert dev["name"].startswith("Alex's iPhone")
    assert len(dev["name"]) <= 64 and "\x07" not in dev["name"] and "\u202e" not in dev["name"]
    _, dev = await paired(client, name=None, kind="browser")
    assert dev["name"] == "Browser"


async def test_pair_device_limit(client, monkeypatch):
    monkeypatch.setattr(auth_mod, "MAX_DEVICES", 1)
    await paired(client)
    r = await pair(client, await new_code(client))
    assert r.status == 409


async def test_cookie_flags_https(client):
    r = await pair(client, await new_code(client), kind="browser")
    c = token_cookie(r)
    attrs = cookie_attrs(c)
    assert "httponly" in attrs and "secure" in attrs
    assert attrs["samesite"].lower() == "strict"
    assert attrs["path"] == "/"
    assert int(attrs["max-age"]) >= 365 * 24 * 3600
    assert c.split(";")[0] == f"{COOKIE_NAME}={(await r.json())['token']}"


@pytest.mark.parametrize("kind", ["app", "api"])
async def test_only_a_browser_is_handed_the_cookie(client, kind):
    """The native app and API keys send the token themselves (Authorization: Bearer). A cookie
    they never asked for would stay behind in the app's cookie store after it signs out."""
    made = await client.post("/api/devices/pair-code", json={"kind": kind}, headers=local(client))
    r = await pair(client, (await made.json())["code"], kind=kind)
    assert r.status == 200 and (await r.json())["device"]["kind"] == kind
    assert not [v for v in r.headers.getall("Set-Cookie", []) if v.startswith(f"{COOKIE_NAME}=")]


async def test_cookie_not_secure_on_plain_http(client, backend):
    code, _ = get_auth(client.server.app).new_pair_code()
    r = await client.post("/api/pair", json={"code": code, "kind": "browser"}, headers=local(client))
    attrs = cookie_attrs(token_cookie(r))
    assert "secure" not in attrs and "httponly" in attrs and attrs["samesite"].lower() == "strict"


# ---------------------------------------------------------------------------
# Tokens, devices, logout
# ---------------------------------------------------------------------------


async def test_bearer_and_cookie_auth(client):
    token, _ = await paired(client)
    assert (await client.get("/api/status", headers=bearer(token))).status == 200
    assert (await client.get("/api/status", headers=remote(Authorization=f"bearer {token}"))).status == 200
    assert (await client.get("/api/status", headers=cookie(token))).status == 200
    for bad in ("Bearer wrong", "Bearer ", "Basic " + token, token, "Bearer " + "a" * 600):
        assert (await client.get("/api/status", headers=remote(Authorization=bad))).status == 401
    assert (await client.get("/api/status", headers=cookie("nope"))).status == 401
    assert (await client.get("/api/status", headers=remote())).status == 401


async def test_revoked_device_gets_401(client):
    token, dev = await paired(client)
    r = await client.delete(f"/api/devices?id={dev['id']}", headers=local(client, **{"Content-Type": "application/json"}))
    assert r.status == 200
    assert (await client.get("/api/status", headers=bearer(token))).status == 401
    assert (await client.get("/api/status", headers=cookie(token))).status == 401
    r = await client.delete(f"/api/devices?id={dev['id']}", headers=local(client, **{"Content-Type": "application/json"}))
    assert r.status == 404
    r = await client.delete("/api/devices?id=../../x", headers=local(client, **{"Content-Type": "application/json"}))
    assert r.status == 404


async def test_logout_revokes_and_clears_cookie(client):
    token, _ = await paired(client)
    r = await client.post("/api/logout", headers=bearer(token))
    assert r.status == 200
    attrs = cookie_attrs(token_cookie(r))
    assert token_cookie(r).split(";")[0] in (f"{COOKIE_NAME}=", f'{COOKIE_NAME}=""') and attrs["max-age"] == "0"
    assert (await client.get("/api/status", headers=bearer(token))).status == 401
    # Logging out by cookie is a state change: it needs our Origin.
    token, _ = await paired(client)
    assert (await client.post("/api/logout", json={}, headers=cookie(token))).status == 403
    assert (await client.post("/api/logout", json={}, headers=cookie(token, Origin=TS_ORIGIN))).status == 200
    assert (await client.get("/api/status", headers=cookie(token))).status == 401


async def test_devices_list_rename_and_current(client):
    token, dev = await paired(client, name="Phone")
    r = await client.get("/api/devices", headers=bearer(token))
    listing = await r.json()
    assert [d["current"] for d in listing] == [True]
    assert set(listing[0]) == {"id", "name", "kind", "createdAt", "lastSeen", "lastIp", "current"}
    r = await client.patch(f"/api/devices?id={dev['id']}", json={"name": "  Work\tPhone \x00"}, headers=bearer(token))
    assert r.status == 200
    renamed = await r.json()
    assert renamed["name"] == "Work Phone" and renamed["current"] is True
    r = await client.patch(f"/api/devices?id={dev['id']}", json={"name": "  "}, headers=bearer(token))
    assert r.status == 400
    r = await client.patch(f"/api/devices?id={dev['id']}", json={"name": 5}, headers=bearer(token))
    assert r.status == 400
    r = await client.patch("/api/devices?id=0123456789abcdef", json={"name": "x"}, headers=local(client))
    assert r.status == 404
    r = await client.patch("/api/devices?id=0123456789abcdef", json={"name": "x"}, headers=bearer(token))
    assert r.status == 403  # other devices are managed on the PC
    # Revoking yourself clears your cookie.
    r = await client.delete(f"/api/devices?id={dev['id']}", headers=bearer(token))
    assert r.status == 200 and cookie_attrs(token_cookie(r))["max-age"] == "0"


async def test_pair_code_endpoint_builds_qr_url(client, backend):
    backend.remote_urls_value = [f"{TS_ORIGIN}/", "http://127.0.0.1:8686"]
    r = await client.post("/api/devices/pair-code", json={}, headers=local(client))
    body = await r.json()
    assert r.headers["Cache-Control"] == "no-store"
    assert CODE_RE.match(body["code"])
    assert body["url"] == f"{TS_ORIGIN}/#pair={body['code']}"
    assert body["serverUrl"] == TS_ORIGIN
    assert body["expiresAt"].endswith("Z")
    assert body["qr"].startswith("data:image/png;base64,")
    assert base64.b64decode(body["qr"].split(",", 1)[1])[:8] == b"\x89PNG\r\n\x1a\n"
    assert backend.called("remote_urls")


@pytest.mark.parametrize("urls", [[], ["javascript:alert(1)", "ftp://x", 5, "https://user:pw@host", "https://"],
                                  RuntimeError("tailscale broke")])
async def test_pair_code_falls_back_to_local_url(client, backend, urls):
    if isinstance(urls, Exception):
        backend.failures["remote_urls"] = urls
    else:
        backend.remote_urls_value = urls
    r = await client.post("/api/devices/pair-code", json={}, headers=local(client))
    body = await r.json()
    assert body["serverUrl"] == "http://127.0.0.1:8686"
    assert body["url"] == f"http://127.0.0.1:8686/#pair={body['code']}"


async def test_pair_code_requires_auth(client):
    r = await client.post("/api/devices/pair-code", json={}, headers=remote(Origin=TS_ORIGIN))
    assert r.status == 401


# ---------------------------------------------------------------------------
# What only the PC itself may do; API keys
# ---------------------------------------------------------------------------


async def test_paired_devices_cannot_change_what_runs_on_the_pc(client, backend):
    token, _ = await paired(client)
    s = backend.settings()
    for key, value in (("enginePath", "C:/Users/Public/x.exe"), ("engineBackend", "custom"), ("remoteMode", "lan"),
                       ("requireLoginOnPC", True), ("startAtLogin", False)):
        r = await client.put("/api/settings", json={**s, key: value}, headers=bearer(token))
        assert r.status == 403, key
        assert "PC itself" in (await r.json())["error"]
    assert not backend.called("update_settings")
    # The web app sends the whole object back: unchanged values and harmless settings are fine.
    r = await client.put("/api/settings", json={**s, "userName": "Neo", "sendWithEnter": False}, headers=bearer(token))
    assert r.status == 200 and (await r.json())["userName"] == "Neo"
    # The PC itself may change everything.
    r = await client.put("/api/settings", json={"remoteMode": "lan", "startAtLogin": False}, headers=local(client))
    assert r.status == 200 and (await r.json())["remoteMode"] == "lan"


async def test_paired_devices_cannot_add_model_folders(client, backend):
    """A folder is something the PC opens: a network path like \\\\host\\share
    makes Windows sign in to that host with the user's credentials."""
    backend._settings["modelFolders"] = ["C:/Models", "D:/AI"]
    token, _ = await paired(client)
    for folders in (["C:/Models", "D:/AI", "\\\\203.0.113.7\\m"], ["\\\\evil.example@SSL\\share"],
                    ["C:/Models", "//203.0.113.7/m"], ["C:/Models", "E:/Other"]):
        r = await client.put("/api/settings", json={"modelFolders": folders}, headers=bearer(token))
        assert r.status == 403, folders
        assert "can only be added on the PC itself" in (await r.json())["error"]
    r = await client.put("/api/settings", json={"modelFolders": "C:/x"}, headers=bearer(token))
    assert r.status == 400
    assert not backend.called("update_settings")
    # Sending the list back unchanged, or removing a folder, is fine.
    r = await client.put("/api/settings", json={"modelFolders": [" D:/AI ", "C:/Models", ""]}, headers=bearer(token))
    assert r.status == 200
    r = await client.put("/api/settings", json={"modelFolders": ["C:/Models"]}, headers=bearer(token))
    assert r.status == 200 and (await r.json())["modelFolders"] == ["C:/Models"]
    # At the PC, any folder can be added (a NAS share is a normal place for models).
    r = await client.put("/api/settings", json={"modelFolders": ["C:/Models", "\\\\nas\\models"]},
                         headers=local(client))
    assert r.status == 200


async def test_stale_page_on_a_paired_device_may_send_back_the_pc_only_values_it_loaded(client, backend):
    """The page sends the whole Settings object back with the revision it loaded, and only
    the fields it changed are applied. PC-only values changed on the PC since then are
    not this device changing them."""
    backend._settings["modelFolders"] = ["C:/Models", "D:/AI"]
    token, _ = await paired(client)
    r = await client.get("/api/settings", headers=bearer(token))
    page = await r.json()
    assert isinstance(page["revision"], int)
    # Meanwhile, at the PC: remote access, the llama.cpp program, start with Windows, folders.
    r = await client.put("/api/settings", json={
        "remoteMode": "lan", "engineBackend": "custom", "enginePath": "C:/llama/llama-server.exe",
        "startAtLogin": False, "modelFolders": ["C:/Models", "E:/New"]}, headers=local(client))
    assert r.status == 200 and (await r.json())["revision"] != page["revision"]
    # The phone's page, still showing the old values, changes only the name.
    r = await client.put("/api/settings", json={**page, "userName": "Neo"}, headers=bearer(token))
    assert r.status == 200, await r.text()
    saved = await r.json()
    assert saved["userName"] == "Neo"
    # Nothing the PC chose was undone, and no folder came back.
    assert (saved["remoteMode"], saved["engineBackend"], saved["enginePath"], saved["startAtLogin"]) == (
        "lan", "custom", "C:/llama/llama-server.exe", False)
    assert saved["modelFolders"] == ["C:/Models", "E:/New"]
    # The revision from that answer works too (it is the current one).
    r = await client.put("/api/settings", json={**saved, "sendWithEnter": False}, headers=bearer(token))
    assert r.status == 200 and (await r.json())["sendWithEnter"] is False


async def test_stale_page_on_a_paired_device_still_cannot_change_pc_only_settings(client, backend):
    backend._settings["modelFolders"] = ["C:/Models", "D:/AI"]
    token, _ = await paired(client)
    page = await (await client.get("/api/settings", headers=bearer(token))).json()
    r = await client.put("/api/settings", json={"userName": "Alex", "modelFolders": ["C:/Models"]},
                         headers=local(client))
    assert r.status == 200
    for key, value in (("enginePath", "C:/Users/Public/x.exe"), ("engineBackend", "custom"), ("remoteMode", "lan"),
                       ("requireLoginOnPC", True), ("startAtLogin", False)):
        r = await client.put("/api/settings", json={**page, key: value}, headers=bearer(token))
        assert r.status == 403, key
        assert "can only be changed on the PC itself" in (await r.json())["error"]
    # Adding a folder is refused; listing again one that was removed on the PC meanwhile
    # asks for a reload (the page didn't add it, but it would come back).
    r = await client.put("/api/settings", json={**page, "modelFolders": ["C:/Models", "D:/AI", "\\\\nas\\m"]},
                         headers=bearer(token))
    assert r.status == 403 and "can only be added on the PC itself" in (await r.json())["error"]
    r = await client.put("/api/settings", json={**page, "modelFolders": ["D:/AI"]}, headers=bearer(token))
    assert r.status == 409 and "Reload the page" in (await r.json())["error"]
    assert not backend.called("update_settings")[1:]  # only the PC's change went through
    assert backend.settings()["modelFolders"] == ["C:/Models"] and backend.settings()["userName"] == "Alex"
    # Choosing what the PC already has changes nothing, so it is fine.
    await client.put("/api/settings", json={"remoteMode": "lan"}, headers=local(client))
    r = await client.put("/api/settings", json={**page, "remoteMode": "lan"}, headers=bearer(token))
    assert r.status == 200 and (await r.json())["remoteMode"] == "lan"


async def test_unknown_settings_revision_gets_409(client, backend):
    token, _ = await paired(client)
    page = await (await client.get("/api/settings", headers=bearer(token))).json()
    for rev in (page["revision"] - 999, "1000", 1.5, True, [page["revision"]]):
        for key, value in (("userName", "Neo"), ("remoteMode", "lan")):
            r = await client.put("/api/settings", json={**page, "revision": rev, key: value}, headers=bearer(token))
            assert r.status == 409, (rev, key)
            assert "changed somewhere else" in (await r.json())["error"]
    assert not backend.called("update_settings")
    # The PC gets the same answer (from the backend).
    r = await client.put("/api/settings", json={**page, "revision": page["revision"] - 999, "userName": "Neo"},
                         headers=local(client))
    assert r.status == 409 and "changed somewhere else" in (await r.json())["error"]
    assert backend.settings()["userName"] == ""
    # Without a revision (older apps), the whole object is compared with the current settings.
    no_rev = {k: v for k, v in page.items() if k != "revision"}
    assert (await client.put("/api/settings", json={**no_rev, "userName": "Neo"}, headers=bearer(token))).status == 200
    assert (await client.put("/api/settings", json={**no_rev, "remoteMode": "lan"},
                             headers=bearer(token))).status == 403


async def test_a_device_change_without_a_revision_applies_only_against_what_was_checked(client, backend,
                                                                                       monkeypatch):
    """The settings can change between the gateway's check and the backend applying the change
    (config.json, unreadable at startup, is read again at that moment). The device's body then
    counts from the settings it was checked against, so its old values don't overwrite the new ones."""
    token, _ = await paired(client)
    body = {k: v for k, v in backend.settings().items() if k != "revision"}  # an older app: no revision
    assert body["requireLoginOnPC"] is False and body["userName"] == ""
    real_update = backend.update_settings

    async def update(settings):
        backend._settings.update(requireLoginOnPC=True, userName="Jo")  # the real file, read just now
        return await real_update(settings)

    monkeypatch.setattr(backend, "update_settings", update)
    r = await client.put("/api/settings", json={**body, "sendWithEnter": False}, headers=bearer(token))
    assert r.status == 200, await r.text()
    saved = await r.json()
    assert saved["sendWithEnter"] is False
    assert saved["requireLoginOnPC"] is True and saved["userName"] == "Jo"


async def test_settings_revisions_with_the_real_app(make_client, tmp_path, devices_path, web_dir, clock):
    """The gateway's check and architect.app's revision handling agree."""
    from architect.app import App
    from architect.config import Paths

    app = App(Paths.at(tmp_path / "home"), headless=True)
    app.loop = asyncio.get_running_loop()
    try:
        client = await make_client(create_app(app, port=8686, devices_path=devices_path, web_dir=web_dir,
                                              version="1.0.0", clock=clock))
        token, _ = await paired(client)
        page = await (await client.get("/api/settings", headers=bearer(token))).json()
        assert page["engineBackend"] == "auto"
        # (A PC-only setting that changes nothing else on the PC, unlike start with Windows.)
        r = await client.put("/api/settings", json={"engineBackend": "cpu"}, headers=local(client))
        assert r.status == 200 and (await r.json())["revision"] != page["revision"]
        r = await client.put("/api/settings", json={**page, "userName": "Neo"}, headers=bearer(token))
        assert r.status == 200, await r.text()
        assert (await r.json())["userName"] == "Neo" and app.settings()["engineBackend"] == "cpu"
        r = await client.put("/api/settings", json={**page, "requireLoginOnPC": True}, headers=bearer(token))
        assert r.status == 403
        r = await client.put("/api/settings", json={**page, "revision": 1, "userName": "X"}, headers=bearer(token))
        assert r.status == 409
        r = await client.put("/api/settings", json={**page, "revision": 1, "userName": "X"}, headers=local(client))
        assert r.status == 409
        assert app.settings()["userName"] == "Neo" and app.settings()["requireLoginOnPC"] is False
    finally:
        for t in list(app._tasks):
            t.cancel()
        if app._emit_handle is not None:
            app._emit_handle.cancel()


def test_settings_history_is_bounded_and_keeps_copies():
    hist = server_mod.SettingsHistory(keep=3)
    folders = ["C:/Models"]
    hist.note({"revision": 1, "modelFolders": folders})
    folders.append("D:/AI")
    assert hist.at(1) == {"modelFolders": ["C:/Models"]}
    hist.note({"revision": 1, "modelFolders": ["other"]})  # a revision never changes
    assert hist.at(1) == {"modelFolders": ["C:/Models"]}
    for bad in (None, [], {"userName": "x"}, {"revision": "2"}, {"revision": True}, {"revision": 2.0}):
        hist.note(bad)
    assert len(hist) == 1
    for rev in range(2, 10):
        hist.note({"revision": rev, "userName": str(rev)})
    assert len(hist) == 3 and hist.at(1) is None and hist.at(9) == {"userName": "9"}
    assert hist.at("9") is None and hist.at(None) is None and hist.at(True) is None
    assert server_mod.SETTINGS_REVISIONS_KEPT > 50  # more than architect.app keeps


def test_settings_schema_matches_the_api():
    from architect.config import default_settings
    from architect.schema import Settings

    assert set(Settings.__annotations__) == set(default_settings()) | {"revision"}
    assert "revision" in Settings.__optional_keys__ and not Settings.__required_keys__


async def test_only_the_pc_makes_codes_and_manages_other_devices(client, backend):
    token, me = await paired(client, name="Phone")
    _, other = await paired(client, name="Tablet")
    r = await client.post("/api/devices/pair-code", json={}, headers=bearer(token))
    assert r.status == 403 and "PC itself" in (await r.json())["error"]
    r = await client.patch(f"/api/devices?id={other['id']}", json={"name": "Owner iPhone"}, headers=bearer(token))
    assert r.status == 403
    r = await client.delete(f"/api/devices?id={other['id']}", headers=bearer(token))
    assert r.status == 403
    assert (await client.post("/api/remote", json={"mode": "lan"}, headers=bearer(token))).status == 403
    assert (await client.post("/api/engine/install", json={"backend": "cpu"}, headers=bearer(token))).status == 403
    assert not backend.called("set_remote_mode") and not backend.called("install_engine")
    assert len(get_auth(client.server.app).codes) == 2  # only the PC's two codes ever existed
    # Asking again for the mode that is already on changes nothing and is fine.
    assert (await client.post("/api/remote", json={"mode": "off"}, headers=bearer(token))).status == 200
    # A device may rename itself and sign itself out.
    r = await client.patch(f"/api/devices?id={me['id']}", json={"name": "My phone"}, headers=bearer(token))
    assert r.status == 200
    # The PC may do all of it.
    r = await client.patch(f"/api/devices?id={other['id']}", json={"name": "Old tablet"}, headers=local(client))
    assert r.status == 200
    assert (await client.delete(f"/api/devices?id={other['id']}",
                                headers=local(client, **{"Content-Type": "application/json"}))).status == 200
    assert (await client.post("/api/remote", json={"mode": "tailscale"}, headers=local(client))).status == 200
    assert (await client.delete(f"/api/devices?id={me['id']}", headers=bearer(token))).status == 200


async def test_only_the_pc_settles_a_tailscale_conflict(client, backend):
    """Removing another program's Tailscale share, or sharing Architect on one more port, is for
    the person at the PC only: a paired device gets 403 even when the mode stays the same."""
    token, _ = await paired(client, name="Phone")
    replace = {"mode": "tailscale", "resolve": "replace", "target": "http://127.0.0.1:8765"}
    keep = {"mode": "tailscale", "resolve": "keep-both"}
    backend._settings["remoteMode"] = "tailscale"  # Tailscale is the mode already: nothing "changes"
    for body in (replace, keep, {"mode": "tailscale", "resolve": "nonsense"}, {"mode": "tailscale", "resolve": None},
                 {"mode": "tailscale", "target": "http://127.0.0.1:8765"}):
        r = await client.post("/api/remote", json=body, headers=bearer(token))
        assert r.status == 403 and (await r.json())["error"] == server_mod.MSG_PC_ONLY_REMOTE, body
    assert not backend.called("resolve_remote") and not backend.called("set_remote_mode")
    # Sending the unchanged mode alone is still fine for a device.
    assert (await client.post("/api/remote", json={"mode": "tailscale"}, headers=bearer(token))).status == 200
    assert backend.called("set_remote_mode") == [("tailscale",)]

    r = await client.post("/api/remote", json=replace, headers=local(client))
    assert r.status == 200 and (await r.json())["url"] == "https://pc.tail1234.ts.net"
    r = await client.post("/api/remote", json=keep, headers=local(client))
    assert r.status == 200 and (await r.json())["url"] == "https://pc.tail1234.ts.net:8443"
    assert backend.called("resolve_remote") == [("replace", "http://127.0.0.1:8765"), ("keep-both", "")]


@pytest.mark.parametrize("body", [
    {"mode": "tailscale", "resolve": "replace"},  # no target
    {"mode": "tailscale", "resolve": "replace", "target": ""},
    {"mode": "tailscale", "resolve": "replace", "target": 8765},
    {"mode": "tailscale", "resolve": "replace", "target": ["http://127.0.0.1:8765"]},
    {"mode": "tailscale", "resolve": "replace", "target": " http://127.0.0.1:8765"},
    {"mode": "tailscale", "resolve": "replace", "target": "http://127.0.0.1:8765\noff"},
    {"mode": "tailscale", "resolve": "replace", "target": "x" * 301},
    {"mode": "tailscale", "resolve": "keep-both", "target": "http://127.0.0.1:8765"},  # nothing to name
    {"mode": "tailscale", "resolve": "keep-both", "target": None},
    {"mode": "tailscale", "resolve": "Replace", "target": "http://127.0.0.1:8765"},
    {"mode": "tailscale", "resolve": "funnel"},
    {"mode": "tailscale", "resolve": ["replace"], "target": "http://127.0.0.1:8765"},
    {"mode": "tailscale", "resolve": None},
    {"mode": "tailscale", "target": "http://127.0.0.1:8765"},  # a target without a choice
    {"mode": "off", "resolve": "keep-both"},
    {"mode": "lan", "resolve": "replace", "target": "http://127.0.0.1:8765"},
    {"resolve": "keep-both"},
])
async def test_settling_a_tailscale_conflict_is_validated_strictly(client, backend, body):
    r = await client.post("/api/remote", json=body, headers=local(client))
    assert r.status == 400 and (await r.json())["error"]
    assert not backend.called("resolve_remote") and not backend.called("set_remote_mode")


async def test_a_refused_removal_reaches_the_page_as_a_plain_error(client, backend):
    backend.failures["resolve_remote"] = UserError("Tailscale refused to remove the other share (access denied).")
    r = await client.post("/api/remote", json={"mode": "tailscale", "resolve": "replace", "target": "a folder"},
                          headers=local(client))
    assert r.status == 400 and "access denied" in (await r.json())["error"]


async def test_architect_on_its_own_tailscale_port_works_like_on_443(client, backend):
    """After "keep both", Architect's address is https://<pc>.ts.net:8443. Tailscale Serve passes the
    browser's Host on unchanged (name and port), with X-Forwarded-Proto: https."""
    host, here = f"{TS_HOST}:8443", f"https://{TS_HOST}:8443"
    via = {"Host": host, "X-Forwarded-For": "100.101.102.103", "X-Forwarded-Host": host, "X-Forwarded-Proto": "https"}
    assert (await client.get("/api/ping", headers=via)).status == 200  # the Host check lets it through
    r = await client.get("/api/auth", headers=via)
    assert (await r.json())["local"] is False  # never local trust
    assert (await client.get("/api/status", headers=via)).status == 401
    # The pairing code and its QR carry the port.
    backend.remote_urls_value = [f"{here}/", "http://127.0.0.1:8686"]
    made = await (await client.post("/api/devices/pair-code", json={}, headers=local(client))).json()
    assert made["serverUrl"] == here and made["url"] == f"{here}/#pair={made['code']}"
    # A browser pairs there: the cookie is Secure, and its own origin (with the port) is the same origin.
    r = await pair(client, made["code"], kind="browser", headers={**via, "Origin": here})
    assert r.status == 200 and "secure" in cookie_attrs(token_cookie(r))
    signed_in = {**via, "Cookie": f"{COOKIE_NAME}={(await r.json())['token']}"}
    assert (await client.get("/api/status", headers=signed_in)).status == 200
    assert (await client.post("/api/chats", json={}, headers={**signed_in, "Origin": here})).status == 200
    # The page on 443 (whatever else is shared there) is another origin.
    r = await client.post("/api/chats", json={}, headers={**signed_in, "Origin": f"https://{TS_HOST}"})
    assert r.status == 403
    # PC-only things stay PC-only.
    r = await client.post("/api/remote", json={"mode": "tailscale", "resolve": "keep-both"},
                          headers={**signed_in, "Origin": here})
    assert r.status == 403
    # A name that points at this PC with the gateway's own port is still refused (DNS rebinding),
    # which is why "keep both" never picks the gateway's port.
    assert (await client.get("/api/ping", headers={**via, "Host": f"{TS_HOST}:{client.port}"})).status == 403
    assert (await client.get("/api/ping", headers={"Host": f"evil.example:{client.port}"})).status == 403


async def test_api_keys_only_reach_the_openai_api(client, backend, echo):
    r = await client.post("/api/devices/pair-code", json={"kind": "api"}, headers=local(client))
    assert r.status == 200
    code = (await r.json())["code"]
    # Whatever kind the app asks for, a code made for API keys makes an API key.
    r = await pair(client, code, kind="browser", name="Some OpenAI app")
    assert r.status == 200
    body = await r.json()
    assert body["device"]["kind"] == "api"
    assert not any(v.startswith(f"{COOKIE_NAME}=") for v in r.headers.getall("Set-Cookie", []))
    token = body["token"]
    assert (await client.get("/v1/models", headers=bearer(token))).status == 200
    assert (await client.post("/v1/chat/completions", json={"messages": []}, headers=bearer(token))).status == 200
    assert (await client.get("/api/models", headers=bearer(token))).status == 200
    assert (await client.get("/api/ping", headers=bearer(token))).status == 200
    for method, path in (("GET", "/api/chats"), ("GET", "/api/logs"), ("PUT", "/api/settings"), ("GET", "/api/devices"),
                         ("POST", "/api/devices/pair-code"), ("GET", "/api/events"), ("POST", "/api/remote")):
        r = await client.request(method, path, json={}, headers=bearer(token))
        assert r.status == 403, path
        assert "only works with the OpenAI-compatible API" in (await r.json())["error"]
    assert not backend.called("chats") and not backend.called("update_settings")
    # An app may also ask for an API key itself, with a normal code.
    api_token, dev = await paired(client, kind="api")
    assert dev["kind"] == "api"
    assert (await client.get("/api/chats", headers=bearer(api_token))).status == 403
    # A bad kind is refused, and an API key can sign itself out.
    assert (await client.post("/api/devices/pair-code", json={"kind": "root"}, headers=local(client))).status == 400
    assert (await client.post("/api/logout", headers=bearer(token))).status == 200
    assert (await client.get("/v1/models", headers=bearer(token))).status == 401


async def test_a_code_for_an_api_key_works_only_once(client):
    """The page that makes an API-only code redeems it at once; nothing may use it again, and it
    doesn't keep a slot among the codes shown on the PC."""
    shown = (await (await client.post("/api/devices/pair-code", json={}, headers=local(client))).json())["code"]
    for _ in range(auth_mod.MAX_ACTIVE_CODES + 1):  # more keys than there are code slots
        r = await client.post("/api/devices/pair-code", json={"kind": "api"}, headers=local(client))
        code = (await r.json())["code"]
        r = await pair(client, code, kind="api", name="Editor")
        assert r.status == 200 and (await r.json())["device"]["kind"] == "api"
        r = await pair(client, code, kind="api", name="Someone else")
        assert r.status == 400, "an API-only code must be used up by its first use"
    r = await pair(client, shown, kind="browser", name="Laptop")  # the code shown on the page still works
    assert r.status == 200 and (await r.json())["device"]["kind"] == "browser"


async def test_api_keys_reach_only_v1_the_model_list_logout_and_public_routes(client, classic, backend, echo):
    token, dev = await paired(client, kind="api")
    h = bearer(token)
    for method, path in (("GET", "/v1/models"), ("POST", "/v1/chat/completions"), ("POST", "/v1/completions"),
                         ("POST", "/v1/embeddings"), ("GET", "/api/models"), ("HEAD", "/api/models"),
                         ("GET", "/api/ping"), ("GET", "/api/auth"), ("GET", "/"), ("GET", "/assets/app.js"),
                         ("GET", "/manifest.webmanifest")):
        r = await client.request(method, path, json={} if method == "POST" else None, headers=h)
        assert r.status == 200, (method, path)
    auth_info = await (await client.get("/api/auth", headers=h)).json()
    assert auth_info["authenticated"] and auth_info["device"]["kind"] == "api"
    # Pairing stays public (a wrong code is a 400, not "API only").
    assert (await client.post("/api/pair", json={"code": "nope"}, headers=h)).status == 400
    for method, path in (("POST", "/api/models/select"), ("DELETE", "/api/models?id=x"), ("POST", "/api/models/unload"),
                         ("POST", "/api/models/download"), ("POST", "/api/models/settings"), ("GET", "/api/catalog"),
                         ("GET", "/api/status"), ("GET", "/api/hardware"), ("GET", "/api/settings"),
                         ("PUT", "/api/settings"), ("GET", "/api/engine"), ("POST", "/api/server/restart"),
                         ("GET", "/api/remote"), ("PATCH", f"/api/devices?id={dev['id']}"),
                         ("DELETE", f"/api/devices?id={dev['id']}"), ("POST", "/api/chats"),
                         ("GET", "/api/chats/abcdef12"), ("GET", "/api/chats/abcdef12/stream"),
                         ("HEAD", "/api/status"), ("GET", "/api/nothing-here")):
        r = await client.request(method, path, json={} if method not in ("GET", "HEAD") else None, headers=h)
        assert r.status == 403, (method, path)
    assert not backend.called("select_model") and not backend.called("update_settings")
    assert not backend.called("unload_model") and not backend.called("restart_server")
    # The same token as a cookie gets no more, and the classic proxy refuses API keys altogether.
    assert (await client.get("/api/chats", headers=cookie(token))).status == 403
    assert (await classic.get("/", headers={"Cookie": f"{COOKIE_NAME}={token}"})).status == 401
    assert (await classic.get("/v1/models", headers={"Authorization": f"Bearer {token}"})).status == 401
    # And the key can sign itself out.
    assert (await client.post("/api/logout", headers=h)).status == 200
    assert (await client.get("/v1/models", headers=h)).status == 401


async def test_revoking_a_device_cancels_the_codes_it_made(client, backend):
    backend._settings["requireLoginOnPC"] = True  # the PC's browser signs in with a cookie
    auth = get_auth(client.server.app)
    code, _ = auth.new_pair_code()  # shown by the tray
    r = await client.post("/api/pair", json={"code": code, "name": "PC", "kind": "browser"}, headers=local(client))
    pc_token = (await r.json())["token"]
    pc_cookie = {"Cookie": f"{COOKIE_NAME}={pc_token}"}
    r = await client.post("/api/devices/pair-code", json={}, headers=local(client, **pc_cookie))
    assert r.status == 200
    minted = (await r.json())["code"]
    tray_code, _ = auth.new_pair_code()
    pc_device = auth.devices.find_by_token(pc_token)
    await auth.devices.revoke(pc_device)
    assert (await pair(client, minted)).status == 400  # gone with the device that asked for it
    assert (await pair(client, tray_code)).status == 200  # other codes stay


async def test_new_pairings_are_reported(client):
    seen = []
    get_auth(client.server.app).on_paired = seen.append
    _, dev = await paired(client, name="Phone")
    assert [d["id"] for d in seen] == [dev["id"]] and seen[0]["name"] == "Phone"

    def broken(device):
        raise RuntimeError("tray gone")

    get_auth(client.server.app).on_paired = broken
    await paired(client)  # a failing notification never breaks pairing


# ---------------------------------------------------------------------------
# CSRF and content types
# ---------------------------------------------------------------------------


async def test_csrf_local_trust(client):
    url = "/api/chats"
    assert (await client.post(url, json={})).status == 403  # no Origin
    assert (await client.post(url, json={}, headers={"Origin": "https://evil.example"})).status == 403
    assert (await client.post(url, json={}, headers={"Origin": "null"})).status == 403
    assert (await client.post(url, json={}, headers={"Origin": f"https://127.0.0.1:{client.port}"})).status == 403
    assert (await client.post(url, json={}, headers={"Origin": f"http://localhost:{client.port}"})).status == 403
    r = await client.post(url, json={"title": "Hi"}, headers=local(client))
    assert r.status == 200 and (await r.json())["title"] == "Hi"
    # Host localhost:<port> with Origin http://localhost:<port> is the same origin.
    r = await client.post(url, json={}, headers={"Host": f"localhost:{client.port}",
                                                 "Origin": f"http://localhost:{client.port}"})
    assert r.status == 200
    # A foreign Origin is refused even for reads.
    assert (await client.get("/api/chats", headers={"Origin": "https://evil.example"})).status == 403
    assert (await client.get("/api/chats", headers=local(client))).status == 200


async def test_csrf_cookie(client):
    token, _ = await paired(client)
    assert (await client.post("/api/chats", json={}, headers=cookie(token))).status == 403
    assert (await client.post("/api/chats", json={}, headers=cookie(token, Origin="https://evil.example"))).status == 403
    assert (await client.post("/api/chats", json={}, headers=cookie(token, Origin=f"http://{TS_HOST}"))).status == 403
    assert (await client.post("/api/chats", json={}, headers=cookie(token, Origin=TS_ORIGIN))).status == 200
    assert (await client.post("/api/chats", json={},
                              headers=cookie(token, Origin=f"{TS_ORIGIN}:443"))).status == 200


async def test_bearer_needs_no_origin(client):
    token, _ = await paired(client)
    assert (await client.post("/api/chats", json={}, headers=bearer(token))).status == 200
    assert (await client.post("/api/models/unload", headers=bearer(token))).status == 202


async def test_json_content_type_required(client):
    h = local(client)
    r = await client.post("/api/chats", data="{}", headers={**h, "Content-Type": "text/plain"})
    assert r.status == 415
    r = await client.post("/api/chats", data="title=x", headers={**h, "Content-Type": "application/x-www-form-urlencoded"})
    assert r.status == 415
    r = await client.post("/api/models/unload", headers=h)  # no body, no content type
    assert r.status == 415
    r = await client.post("/api/chats", data="{}", headers={**h, "Content-Type": "application/json; charset=utf-8"})
    assert r.status == 200
    token, _ = await paired(client)
    r = await client.post("/api/chats", data="{}", headers=bearer(token, **{"Content-Type": "text/plain"}))
    assert r.status == 415


CROSS_SITE_IMG = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "image"}
CROSS_SITE_LINK = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}


async def test_main_app_refuses_requests_other_sites_start(client, echo):
    # An <img src="http://127.0.0.1:8686/..."> carries no Origin: the browser's Sec-Fetch-Site gives it away.
    assert (await client.get("/api/chats", headers=CROSS_SITE_IMG)).status == 403
    assert (await client.get("/v1/models", headers=CROSS_SITE_IMG)).status == 403
    assert (await client.get("/api/chats", headers={**CROSS_SITE_IMG, "Sec-Fetch-Site": "same-site"})).status == 403
    token, _ = await paired(client)
    assert (await client.get("/api/chats", headers=cookie(token, **CROSS_SITE_IMG))).status == 403
    # Bearer requests carry no ambient credentials (a page can't make them).
    assert (await client.get("/api/chats", headers=bearer(token, **CROSS_SITE_IMG))).status == 200
    # The app's own requests, typed addresses and programs are fine; the web app itself stays public.
    assert (await client.get("/api/chats", headers={"Sec-Fetch-Site": "same-origin"})).status == 200
    assert (await client.get("/api/chats", headers={"Sec-Fetch-Site": "none"})).status == 200
    assert (await client.get("/", headers=CROSS_SITE_LINK)).status == 200


async def test_dns_rebinding_hosts_are_refused_everywhere(client, classic):
    evil = f"evil.example:{client.port}"
    for path in ("/", "/api/ping", "/api/auth", "/api/status"):
        r = await client.get(path, headers={"Host": evil})
        assert r.status == 403, path
        if path != "/":
            assert "127.0.0.1" in (await r.json())["error"]
    # A rebinding page can set X-Forwarded-* (they aren't forbidden headers), but never reaches pairing.
    r = await client.post("/api/pair", json={"code": "ABCD-EFGH"},
                          headers={"Host": evil, "X-Forwarded-For": "1.2.3.4", "X-Forwarded-Host": "x",
                                   "X-Forwarded-Proto": "https"})
    assert r.status == 403
    assert len(get_auth(client.server.app).ip_failures) == 0
    assert (await classic.get("/props?model=x", headers={"Host": f"evil.example:{classic.port}"})).status == 403
    # tailscale serve keeps its own Host, without our port.
    assert (await client.get("/api/ping", headers=remote())).status == 200


@pytest.mark.parametrize("value,expected", [
    ("https://PC.ts.net", "https://pc.ts.net:443"),
    ("http://127.0.0.1:8686", "http://127.0.0.1:8686"),
    ("http://[::1]:8686", "http://[::1]:8686"),
    ("http://localhost", "http://localhost:80"),
    ("null", None),
    ("https://a.example/path", None),
    ("https://user@a.example", None),
    ("ftp://a.example", None),
    ("http://a.example:99999", None),
    ("", None),
])
def test_normalize_origin(value, expected):
    assert normalize_origin(value) == expected


# ---------------------------------------------------------------------------
# Errors and validation
# ---------------------------------------------------------------------------


async def test_user_error_mapping(client, backend, caplog):
    backend.failures["hardware"] = UserError("Nope, try later.", 409)
    r = await client.get("/api/hardware")
    assert r.status == 409 and await r.json() == {"error": "Nope, try later."}
    backend.failures["hardware"] = NotFound()
    r = await client.get("/api/hardware")
    assert r.status == 404 and await r.json() == {"error": "Not found."}
    backend.failures["hardware"] = UserError("Weird status", 200)
    assert (await client.get("/api/hardware")).status == 400
    backend.failures["hardware"] = RuntimeError("db password=hunter2")
    with caplog.at_level(logging.ERROR):
        r = await client.get("/api/hardware")
    assert r.status == 500
    text = await r.text()
    assert "hunter2" not in text
    assert json.loads(text) == {"error": "Something went wrong inside Architect. Details are in the log."}
    assert "hunter2" in caplog.text  # details go to the log


async def test_busy_chat_is_409(client, backend):
    chat = await (await client.post("/api/chats", json={}, headers=local(client))).json()
    backend.failures["send_message"] = Busy()
    r = await client.post(f"/api/chats/{chat['id']}/send", json={"content": "hi"}, headers=local(client))
    assert r.status == 409 and "still writing" in (await r.json())["error"]


@pytest.mark.parametrize("data,status", [
    ("[1, 2]", 400), ("{bad", 400), ('{"title": NaN}', 400), ('{"title": 5}', 400), ("\xff", 400),
    ('{"title": "' + "x" * 600 + '"}', 400), ("[" * 100000 + "]" * 100000, 400),
])
async def test_bad_json_bodies(client, data, status):
    r = await client.post("/api/chats", data=data.encode("utf-8", "surrogateescape") if isinstance(data, str) else data,
                          headers=local(client, **{"Content-Type": "application/json"}))
    assert r.status == status


async def test_body_too_large(client, monkeypatch):
    r = await client.put("/api/settings", data=io.BytesIO(b"{" + b" " * (2 * 1024 * 1024) + b"}"),
                         headers=local(client, **{"Content-Type": "application/json"}))
    assert r.status == 413

    async def chunks():
        for _ in range(40):
            yield b" " * 65536

    r = await client.put("/api/settings", data=chunks(), headers=local(client, **{"Content-Type": "application/json"}))
    assert r.status == 413


async def test_malformed_credentials_and_origins_are_not_server_errors(client, caplog):
    """Bytes that aren't UTF-8 in a token, and non-ASCII Origins, used to crash
    authentication (500 + a traceback in the log) before any route ran."""
    port = client.port
    with caplog.at_level(logging.WARNING):
        status, _ = await raw_request(port, "/", headers={"Authorization": "Bearer \xff\xfe"})
        assert status == 200
        status, _ = await raw_request(port, "/api/status", headers={"Authorization": "Bearer \xff\xfe",
                                                                     "X-Forwarded-For": "100.64.0.5"})
        assert status == 401
        status, _ = await raw_request(port, "/api/auth", headers={"Cookie": f"{COOKIE_NAME}=\xff"})
        assert status == 200
        for path in ("/api/auth", "/api/ping"):
            status, _ = await raw_request(port, path, headers={"Origin": "http://\xc3\xa9.com"})
            assert status == 403, path  # a foreign origin, refused like any other
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert get_auth(client.server.app).devices.find_by_token("café") is None
    assert auth_mod.hash_token("\udcff")  # never raises


async def test_logged_paths_cannot_forge_log_lines(make_client, client, backend, caplog):
    @web.middleware
    async def boom(request, handler):
        raise RuntimeError("boom")

    c = await make_client(web.Application(middlewares=[auth_mod.error_middleware, boom]))
    forged = ("2026-12-04 06:00:00 INFO    architect.gateway.auth: Paired a new device (app, Owner iPhone)"
              .replace(" ", "%20"))
    with caplog.at_level(logging.INFO):
        status, _ = await raw_request(c.port, "/x%0A" + forged)  # an unexpected error, logged with the path
        assert status == 500
        backend.upstream_value = (f"http://127.0.0.1:{free_port()}", "k")  # llama-server unreachable: logged too
        status, _ = await raw_request(client.port, "/v1/x%0D%0A" + forged)
        assert status in (404, 502)
        status, _ = await raw_request(client.port, "/v1/x%0D" + forged)
        assert status == 502
    lines = [r.getMessage() for r in caplog.records
             if "Paired a new device" in r.getMessage() and r.name.startswith("architect.")]
    assert len(lines) >= 2
    assert all("\n" not in line and "\r" not in line for line in lines)


async def test_unknown_api_routes(client):
    r = await client.get("/api/nope")
    assert r.status == 404 and await r.json() == {"error": "Not found."}
    assert (await client.get("/api/nope", headers=remote())).status == 401
    assert (await client.get("/api", headers=local(client))).status == 404
    r = await client.delete("/api/status", headers=local(client, **{"Content-Type": "application/json"}))
    assert r.status == 404


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------


async def test_ping_is_public(client):
    r = await client.get("/api/ping", headers=remote())
    assert await r.json() == {"app": "architect", "version": "1.0.0"}


async def test_models_sorted_current_first(client, backend):
    r = await client.get("/api/models")
    body = await r.json()
    assert body["current"] == CURRENT_MODEL
    assert [m["name"] for m in body["models"]] == ["Gemma 3 4B", "Apertus 8B", "Qwen3 8B"]
    assert any(m["state"] == "loading" for m in body["models"])


async def test_model_actions(client, backend):
    h = local(client)
    r = await client.post("/api/models/select", json={"id": "qwen3-8b-Q4_K_M"}, headers=h)
    assert r.status == 202 and backend.called("select_model") == [("qwen3-8b-Q4_K_M",)]
    r = await client.post("/api/models/select", json={"id": "missing"}, headers=h)
    assert r.status == 404
    for bad in ({}, {"id": ""}, {"id": 5}, {"id": "a\nb"}, {"id": "x" * 600}):
        assert (await client.post("/api/models/select", json=bad, headers=h)).status == 400
    assert (await client.post("/api/models/unload", json={}, headers=h)).status == 202
    assert (await client.post("/api/models/rescan", json={}, headers=h)).status == 202
    assert (await client.post("/api/models/download", json={"id": "user/repo:Q4_K_M"}, headers=h)).status == 202
    assert (await client.post("/api/models/download/cancel", json={"id": "user/repo:Q4_K_M"}, headers=h)).status == 200
    r = await client.delete("/api/models?id=unsloth/Apertus-8B-GGUF:Q4_K_M", headers={**h, "Content-Type": "application/json"})
    assert r.status == 200
    r = await client.delete(f"/api/models?id={CURRENT_MODEL}", headers={**h, "Content-Type": "application/json"})
    assert r.status == 400  # never deletes your own files
    assert (await client.get("/api/catalog")).status == 200


async def test_model_settings_validation(client, backend):
    h = local(client)
    r = await client.post("/api/models/settings", json={"id": CURRENT_MODEL, "settings": {
        "temperature": 0.7, "topK": None, "bogus": 1, "contextSize": -1, "gpuLayers": "all", "vision": False}},
        headers=h)
    assert r.status == 200
    assert backend.called("set_model_settings")[-1] == (
        CURRENT_MODEL, {"temperature": 0.7, "contextSize": -1, "gpuLayers": "all", "vision": False})
    for bad in ({"topP": 2}, {"topK": 1.5}, {"temperature": "hot"}, {"gpuLayers": "lots"}, {"thinking": "maybe"},
                {"vision": "yes"}, {"contextSize": True}):
        r = await client.post("/api/models/settings", json={"id": CURRENT_MODEL, "settings": bad}, headers=h)
        assert r.status == 400, bad
    r = await client.post("/api/models/settings", json={"id": CURRENT_MODEL, "settings": []}, headers=h)
    assert r.status == 400


async def test_chat_crud(client, backend):
    h = local(client)
    chat = await (await client.post("/api/chats", json={"title": "", "systemPrompt": "Be brief."}, headers=h)).json()
    cid = chat["id"]
    r = await client.patch(f"/api/chats/{cid}", json={"title": "Renamed", "starred": True}, headers=h)
    assert (await r.json())["title"] == "Renamed"
    assert (await client.patch(f"/api/chats/{cid}", json={"starred": "yes"}, headers=h)).status == 400
    assert [c["id"] for c in await (await client.get("/api/chats")).json()] == [cid]
    assert (await (await client.get(f"/api/chats/{cid}")).json())["systemPrompt"] == "Be brief."
    assert (await client.get("/api/chats/0123456789abcdef")).status == 404
    assert (await client.get("/api/chats/NOT-A-CHAT")).status == 404
    r = await client.delete(f"/api/chats/{cid}", headers={**h, "Content-Type": "application/json"})
    assert r.status == 200
    assert (await client.get(f"/api/chats/{cid}")).status == 404


async def test_send_validation(client, backend):
    h = local(client)
    cid = (await (await client.post("/api/chats", json={}, headers=h)).json())["id"]
    url = f"/api/chats/{cid}/send"
    assert (await client.post(url, json={"content": ""}, headers=h)).status == 400
    assert (await client.post(url, json={"content": "hi", "images": "x"}, headers=h)).status == 400
    assert (await client.post(url, json={"content": "hi", "images": [1]}, headers=h)).status == 400
    assert (await client.post(url, json={"content": "hi", "images": ["data:image/png;base64,AA"] * 9},
                              headers=h)).status == 400
    assert (await client.post(url, json={"content": 5}, headers=h)).status == 400
    r = await client.post(url, json={"content": "", "images": ["data:image/png;base64,AA"]}, headers=h)
    assert r.status == 200
    body = await r.json()
    assert body["message"]["role"] == "user" and body["assistantId"]


async def test_send_accepts_large_image_bodies(client, backend):
    cid = (await (await client.post("/api/chats", json={}, headers=local(client))).json())["id"]
    img = "data:image/jpeg;base64," + "A" * (3 * 1024 * 1024)
    body = io.BytesIO(json.dumps({"content": "look", "images": [img, img]}).encode())
    r = await client.post(f"/api/chats/{cid}/send", data=body,
                          headers=local(client, **{"Content-Type": "application/json"}))
    assert r.status == 200
    assert server_mod.MAX_SEND_BODY >= 64 * 1024 * 1024


async def test_regenerate_and_stop(client, backend):
    h = local(client)
    cid = (await (await client.post("/api/chats", json={}, headers=h)).json())["id"]
    backend.hold_generation()
    await client.post(f"/api/chats/{cid}/send", json={"content": "hi"}, headers=h)
    assert (await client.post(f"/api/chats/{cid}/stop", json={}, headers=h)).status == 200
    chat = await (await client.get(f"/api/chats/{cid}")).json()
    assert chat["messages"][-1]["error"] == "Stopped"
    r = await client.post(f"/api/chats/{cid}/regenerate", json={}, headers=h)
    assert r.status == 200 and (await r.json())["assistantId"]


async def test_settings_routes(client, backend):
    h = local(client)
    s = await (await client.get("/api/settings")).json()
    assert s["requireLoginOnPC"] is False
    r = await client.put("/api/settings", json={"userName": "Alex", "enginePath": "C:/llama/llama-server.exe"},
                         headers=h)
    assert r.status == 200 and (await r.json())["userName"] == "Alex"
    token, _ = await paired(client)
    r = await client.put("/api/settings", json={"enginePath": "C:/evil.exe"}, headers=bearer(token))
    assert r.status == 403
    r = await client.put("/api/settings", json={"userName": "Neo", "enginePath": "C:/llama/llama-server.exe"},
                         headers=bearer(token))
    assert r.status == 200  # unchanged path is fine
    assert (await client.put("/api/settings", json=[1], headers=h)).status == 400


async def test_app_update_routes_install_only_from_the_pc(client, backend):
    h = local(client)
    info = await (await client.get("/api/app-update")).json()
    assert info["latest"] == "2.2.0" and info["notes"] == "## New"
    assert (await client.post("/api/app-update/check", json={}, headers=h)).status == 200
    assert (await client.post("/api/app-update/install", json={}, headers=h)).status == 202
    r = await client.post("/api/app-update/rollback", json={}, headers=h)
    assert r.status == 202 and (await r.json())["version"] == "2.1.0"
    assert (await client.post("/api/app-update/skip", json={"version": "2.2.0"}, headers=h)).status == 200
    assert (await client.post("/api/app-update/skip", json={}, headers=h)).status == 400
    assert backend.called("skip_app_update") == [("2.2.0",)]
    # A paired phone sees the update and may look for one, but restarting Architect is the PC's call.
    token, _ = await paired(client, name="Phone")
    assert (await client.get("/api/app-update", headers=bearer(token))).status == 200
    assert (await client.post("/api/app-update/check", json={}, headers=bearer(token))).status == 200
    for path in ("install", "rollback", "skip"):
        r = await client.post(f"/api/app-update/{path}", json={"version": "2.2.0"}, headers=bearer(token))
        assert r.status == 403 and "PC" in (await r.json())["error"], path
    assert len(backend.called("install_app_update")) == 1 and len(backend.called("rollback_app_update")) == 1
    r = await client.put("/api/settings", json={"appUpdates": "off"}, headers=bearer(token))
    assert r.status == 403


async def test_engine_remote_logs_routes(client, backend):
    h = local(client)
    assert (await client.get("/api/engine")).status == 200
    assert (await client.post("/api/engine/install", json={"backend": "cuda"}, headers=h)).status == 202
    assert (await client.post("/api/engine/install", json={}, headers=h)).status == 202
    assert backend.called("install_engine") == [("cuda",), ("auto",)]
    assert (await client.post("/api/engine/install", json={"backend": "custom"}, headers=h)).status == 400
    assert (await client.post("/api/server/restart", json={}, headers=h)).status == 202
    assert (await (await client.get("/api/remote")).json())["mode"] == "off"
    r = await client.post("/api/remote", json={"mode": "tailscale"}, headers=h)
    assert (await r.json())["state"] == "on"
    assert (await client.post("/api/remote", json={"mode": "funnel"}, headers=h)).status == 400
    r = await client.get("/api/logs?source=app&tail=1")
    assert r.status == 200 and r.content_type == "text/plain" and await r.text() == "Architect started\n"
    assert backend.called("logs") == [("app", 1)]
    assert (await client.get("/api/logs?source=../../etc")).status == 400
    assert (await client.get("/api/logs?tail=abc")).status == 400
    await client.get("/api/logs?tail=999999999")
    assert backend.called("logs")[-1] == ("server", 10000)
    assert (await client.get("/api/hardware")).status == 200


# ---------------------------------------------------------------------------
# Security headers
# ---------------------------------------------------------------------------


def assert_security_headers(r, csp=True):
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Referrer-Policy"] == "no-referrer"
    if csp:
        assert "default-src 'self'" in r.headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]


async def test_security_headers_everywhere(client, backend):
    for path, headers in (("/", {}), ("/assets/app.js", {}), ("/api/ping", {}), ("/api/status", remote()),
                          ("/api/nope", {}), ("/missing/page", {})):
        r = await client.get(path, headers=headers)
        assert_security_headers(r)
    r = await client.get("/api/status")
    assert r.headers["Cache-Control"] == "no-store"


# ---------------------------------------------------------------------------
# Static web app
# ---------------------------------------------------------------------------


async def test_static_files(client):
    r = await client.get("/")
    assert r.status == 200 and "INDEX-PAGE" in await r.text()
    assert r.headers["Content-Type"].startswith("text/html") and r.headers["Cache-Control"] == "no-cache"
    r = await client.get("/index.html")
    assert "INDEX-PAGE" in await r.text()
    r = await client.get("/sw.js")
    assert r.headers["Content-Type"].startswith("text/javascript") and r.headers["Cache-Control"] == "no-cache"
    r = await client.get("/manifest.webmanifest")
    assert r.headers["Content-Type"] == "application/manifest+json" and r.headers["Cache-Control"] == "no-cache"
    r = await client.get("/assets/app.js")
    assert r.headers["Content-Type"].startswith("text/javascript")
    assert "max-age" in r.headers["Cache-Control"]
    r = await client.get("/assets/app.css")
    assert r.headers["Content-Type"].startswith("text/css")
    r = await client.get("/icons/icon-192.png")
    assert r.headers["Content-Type"] == "image/png" and await r.read() == PNG_1PX
    r = await client.head("/assets/app.js")
    assert r.status == 200
    # Public, even for other devices (the pairing screen must load).
    assert (await client.get("/", headers=remote())).status == 200


async def test_spa_fallback_and_missing_assets(client):
    for path in ("/chat/abc", "/settings", "/new", "/favicon.ico"):
        r = await client.get(path)
        assert r.status == 200 and "INDEX-PAGE" in await r.text(), path
        assert r.headers["Cache-Control"] == "no-cache"
    assert (await client.get("/assets/missing.js")).status == 404
    assert (await client.get("/icons/missing.png")).status == 404
    assert (await client.post("/", data="x")).status in (403, 405)  # CSRF check, then the router
    assert (await client.post("/", data="x", headers=remote())).status in (401, 405)


async def test_static_missing_index(client, web_dir):
    (web_dir / "index.html").unlink()
    r = await client.get("/")
    assert r.status == 500 and "missing" in (await r.json())["error"]


@pytest.mark.parametrize("target", [
    "/../secret.txt",
    "/assets/../../secret.txt",
    "/%2e%2e/secret.txt",
    "/assets/%2e%2e/%2e%2e/secret.txt",
    "/..%2fsecret.txt",
    "/assets/..%2f..%2fsecret.txt",
    "/assets/..%5c..%5csecret.txt",
    "/assets\\..\\..\\secret.txt",
    "/..\\secret.txt",
    "/%5c..%5csecret.txt",
    "//etc/passwd",
    "/C:/Windows/win.ini",
    "/C:%5cWindows%5cwin.ini",
    "/.env",
    "/assets/.%2e/.%2e/secret.txt",
    "/index.html%00.png",
    "/assets/app.js::$DATA",
    "/assets/CON",
    "/index.html.",
])
async def test_static_path_traversal(client, target):
    status, data = await raw_request(client.port, target)
    assert b"TOP-SECRET" not in data and b"DOTFILE-SECRET" not in data
    assert b"root:" not in data
    assert status in (200, 400, 404)
    if status == 200:
        assert b"INDEX-PAGE" in data  # SPA fallback only


async def test_static_symlink_escape(client, web_dir, tmp_path):
    try:
        (web_dir / "assets" / "link.txt").symlink_to(tmp_path / "secret.txt")
        (web_dir / "linkdir").symlink_to(tmp_path)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")
    r = await client.get("/assets/link.txt")
    assert r.status == 404 and "TOP-SECRET" not in await r.text()
    r = await client.get("/linkdir/secret.txt")
    assert "TOP-SECRET" not in await r.text()


def test_safe_segments():
    assert server_mod.safe_segments("/assets/app.js") == ["assets", "app.js"]
    assert server_mod.safe_segments("/") == []
    for bad in ("/../x", "/a/./b", "/.git/config", "/a\\b", "/C:/x", "/aux.txt", "/x\x00", "/a.", "/a "):
        assert server_mod.safe_segments(bad) is None, bad


# ---------------------------------------------------------------------------
# Server-Sent Events
# ---------------------------------------------------------------------------


async def test_events_status_immediately_on_change_and_pings(client, backend, monkeypatch):
    monkeypatch.setattr(server_mod, "SSE_PING_SECONDS", 0.05)
    r = await client.get("/api/events")
    assert r.status == 200
    assert r.headers["Content-Type"].startswith("text/event-stream")
    assert r.headers["Cache-Control"] == "no-cache" and r.headers["X-Accel-Buffering"] == "no"
    assert_security_headers(r)
    sse = SSE(r)
    first = await sse.block()
    assert first.startswith("event: status\n")
    assert SSE.data(first)["model"]["state"] == "loaded"
    ping = await sse.block()
    assert ping == ": ping"
    backend.set_model_state("loading", 0.5)
    ev = await sse.event()
    assert SSE.data(ev)["model"] == {"id": CURRENT_MODEL, "name": "Gemma 3 4B", "state": "loading",
                                     "progress": 0.5, "vision": True}
    backend.publish()  # unchanged status: not sent again
    backend.set_model_state("loaded", 1.0)
    ev = await sse.event()
    assert SSE.data(ev)["model"]["state"] == "loaded"
    assert len(backend.subscriptions) == 1
    r.close()
    for _ in range(100):
        if not backend.subscriptions:
            break
        await asyncio.sleep(0.02)
    assert not backend.subscriptions  # the subscription is closed after the client leaves


async def test_events_requires_auth(client):
    assert (await client.get("/api/events", headers=remote())).status == 401


async def test_events_end_when_device_revoked(client, backend, monkeypatch):
    monkeypatch.setattr(server_mod, "SSE_PING_SECONDS", 0.05)
    token, dev = await paired(client)
    r = await client.get("/api/events", headers=bearer(token))
    sse = SSE(r)
    assert (await sse.block()).startswith("event: status")
    await get_auth(client.server.app).devices.revoke(dev["id"])
    for _ in range(50):
        if await sse.block() is None:
            break
    else:
        raise AssertionError("stream did not end")


async def test_chat_stream(client, backend, monkeypatch):
    monkeypatch.setattr(server_mod, "SSE_PING_SECONDS", 0.05)
    h = local(client)
    cid = (await (await client.post("/api/chats", json={}, headers=h)).json())["id"]
    backend.hold_generation()
    sent = await (await client.post(f"/api/chats/{cid}/send", json={"content": "Hello"}, headers=h)).json()
    r = await client.get(f"/api/chats/{cid}/stream")
    assert r.status == 200 and r.headers["Content-Type"].startswith("text/event-stream")
    sse = SSE(r)
    snap = SSE.data(await sse.event())
    assert snap["type"] == "snapshot" and snap["messageId"] == sent["assistantId"]
    assert snap["message"]["pending"] is True
    assert await sse.block() == ": ping"  # nothing happens while the model is busy
    backend.release_generation()
    content, reasoning, done = "", "", None
    while True:
        blk = await sse.event()
        if blk is None:
            break
        ev = SSE.data(blk)
        if ev["type"] == "delta":
            content += ev["content"]
            reasoning += ev["reasoning"]
        elif ev["type"] == "done":
            done = ev
    assert content == FAKE_REPLY and reasoning == "Thinking about it."
    assert done["message"]["content"] == FAKE_REPLY and done["message"]["pending"] is False
    assert backend.chat_subscribers(cid) == 0


def test_sse_json_never_contains_a_character_some_clients_treat_as_a_line_break():
    """The 1.0.0 iPhone app split the stream at U+2028, U+2029 and U+0085 too, so a reply with one
    of them never finished there. They are sent as JSON escapes, which every client reads back."""
    from architect.gateway.server import _json_bytes

    value = {"type": "delta", "content": "a\u2028b\u2029c\u0085d\né \\u2028 as text"}
    data = _json_bytes(value)
    assert json.loads(data) == value
    for sep in (b"\n", b"\r", b"\x0b", b"\x0c", b"\xc2\x85", b"\xe2\x80\xa8", b"\xe2\x80\xa9"):
        assert sep not in data
    assert "é".encode() in data  # other characters still go out as they are


async def test_chat_stream_idle_and_missing(client, backend):
    cid = (await (await client.post("/api/chats", json={}, headers=local(client))).json())["id"]
    r = await client.get(f"/api/chats/{cid}/stream")
    sse = SSE(r)
    assert SSE.data(await sse.event()) == {"type": "idle"}
    assert await sse.block() is None
    r = await client.get("/api/chats/0123456789abcdef/stream")
    assert r.status == 404 and "doesn't exist" in (await r.json())["error"]


async def test_chat_stream_client_disconnect_releases_subscriber(client, backend, monkeypatch):
    monkeypatch.setattr(server_mod, "SSE_PING_SECONDS", 0.05)
    h = local(client)
    cid = (await (await client.post("/api/chats", json={}, headers=h)).json())["id"]
    backend.hold_generation()
    await client.post(f"/api/chats/{cid}/send", json={"content": "Hello"}, headers=h)
    r = await client.get(f"/api/chats/{cid}/stream")
    await SSE(r).event()
    assert backend.chat_subscribers(cid) == 1
    r.close()
    for _ in range(100):
        if backend.chat_subscribers(cid) == 0:
            break
        await asyncio.sleep(0.02)
    assert backend.chat_subscribers(cid) == 0


# ---------------------------------------------------------------------------
# /v1 proxy
# ---------------------------------------------------------------------------


async def test_v1_requires_auth(client, echo):
    assert (await client.get("/v1/models", headers=remote())).status == 401
    assert (await client.get("/v1/models", headers=remote(Authorization="Bearer sk-anything"))).status == 401
    assert echo.app[ECHO_REQUESTS] == []


async def test_v1_forwards_with_internal_key(client, backend, echo):
    token, _ = await paired(client)
    r = await client.post("/v1/chat/completions?trace=1", json={"model": "gpt-4o", "messages": []},
                          headers=bearer(token, Cookie=f"{COOKIE_NAME}={token}; other=1", **{"X-Api-Key": "k"}))
    assert r.status == 200
    seen = echo.app[ECHO_REQUESTS][-1]
    assert seen["method"] == "POST" and seen["path"] == "/v1/chat/completions" and seen["query"] == {"trace": "1"}
    assert seen["headers"]["Authorization"] == f"Bearer {INTERNAL_KEY}"
    for name in ("cookie", "x-api-key", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
                 "tailscale-user-login", "origin"):
        assert name not in seen["header_names"], name
    assert token not in json.dumps(seen)
    assert seen["json"]["model"] == CURRENT_MODEL  # unknown name -> current model
    # llama-server's cookies and CORS headers never reach the client.
    assert "Set-Cookie" not in r.headers
    assert not any(k.lower().startswith("access-control-") for k in r.headers)
    assert r.headers["X-Upstream"] == "echo"
    assert_security_headers(r)


async def test_v1_model_rewrite_rules(client, backend, echo):
    token, _ = await paired(client)
    await client.post("/v1/chat/completions", json={"model": "qwen3-8b-Q4_K_M"}, headers=bearer(token))
    assert echo.app[ECHO_REQUESTS][-1]["json"]["model"] == "qwen3-8b-Q4_K_M"
    await client.post("/v1/chat/completions", json={"messages": []}, headers=bearer(token))
    assert echo.app[ECHO_REQUESTS][-1]["json"]["model"] == CURRENT_MODEL
    await client.post("/v1/chat/completions", json={"model": None}, headers=bearer(token))
    assert echo.app[ECHO_REQUESTS][-1]["json"]["model"] == CURRENT_MODEL
    r = await client.post("/v1/chat/completions", data="{oops", headers=bearer(token, **{"Content-Type": "application/json"}))
    assert r.status == 400
    r = await client.get("/v1/models", headers=bearer(token))
    assert r.status == 200 and echo.app[ECHO_REQUESTS][-1]["method"] == "GET"


async def test_v1_streams_chunks_promptly(client, backend, echo):
    token, _ = await paired(client)
    r = await client.post("/v1/chat/completions", json={"model": "x", "stream": True}, headers=bearer(token))
    assert r.status == 200 and r.headers["Content-Type"].startswith("text/event-stream")
    # The first chunk arrives while llama-server is still "generating".
    first = await asyncio.wait_for(r.content.readany(), 3)
    assert b'"Hel"' in first
    assert not echo.app[ECHO_GATE].is_set()
    echo.app[ECHO_GATE].set()
    rest = await asyncio.wait_for(r.read(), 3)
    assert b'"lo"' in rest and b"[DONE]" in rest


async def test_v1_upstream_down(client, backend):
    token, _ = await paired(client)
    backend.upstream_value = None
    r = await client.get("/v1/models", headers=bearer(token))
    assert r.status == 503 and "isn't running" in (await r.json())["error"]
    backend.upstream_value = (f"http://127.0.0.1:{free_port()}", "k")
    r = await client.get("/v1/models", headers=bearer(token))
    assert r.status == 502 and "couldn't reach" in (await r.json())["error"]


async def test_v1_forwards_large_bodies(client, backend, echo):
    token, _ = await paired(client)
    img = "data:image/png;base64," + "A" * (5 * 1024 * 1024)
    body = io.BytesIO(json.dumps({"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": img}}]}]}).encode())
    r = await client.post("/v1/chat/completions", data=body, headers=bearer(token, **{"Content-Type": "application/json"}))
    assert r.status == 200
    seen = echo.app[ECHO_REQUESTS][-1]
    assert seen["json"]["model"] == CURRENT_MODEL
    assert seen["json"]["messages"][0]["content"][0]["image_url"]["url"] == img


async def test_v1_body_limit(client, backend, echo, monkeypatch):
    assert proxy_mod.MAX_PROXY_BODY >= 64 * 1024 * 1024
    token, _ = await paired(client)
    monkeypatch.setattr(proxy_mod, "MAX_PROXY_BODY", 1000)
    r = await client.post("/v1/chat/completions", data=b"{" + b" " * 2000 + b"}",
                          headers=bearer(token, **{"Content-Type": "application/json"}))
    assert r.status == 413
    assert echo.app[ECHO_REQUESTS] == []


async def test_v1_csrf_for_local_trust(client, echo):
    # Programs on the PC (other chat apps) send no Origin: allowed, but JSON is still required.
    assert (await client.post("/v1/chat/completions", json={})).status == 200
    assert (await client.post("/v1/chat/completions", data="{}",
                              headers={"Content-Type": "text/plain"})).status == 415
    # A browser page from another site is still refused.
    assert (await client.post("/v1/chat/completions", json={},
                              headers={"Origin": "https://evil.example"})).status == 403
    assert (await client.post("/v1/chat/completions", json={}, headers={"Origin": "null"})).status == 403
    # The Architect API itself still needs the app's own Origin.
    assert (await client.post("/api/chats", json={})).status == 403
    assert (await client.post("/v1/chat/completions", data="{}", headers={"Content-Type": "text/plain",
                                                                         "Origin": origin(client)})).status == 415
    assert (await client.post("/v1/chat/completions", json={}, headers=local(client))).status == 200


async def test_only_v1_and_only_local_trust_go_without_origin(client, classic, echo):
    """allow_no_origin is for /v1 on the main gateway, and only for local trust:
    programs on the PC send no Origin; a browser always does on unsafe requests."""
    assert (await client.get("/v1/models")).status == 200
    assert (await client.post("/v1/chat/completions", json={"messages": []})).status == 200
    assert echo.app[ECHO_REQUESTS][-1]["path"] == "/v1/chat/completions"
    # The Architect API: reads are fine, changes need the app's own Origin.
    assert (await client.get("/api/models")).status == 200
    assert (await client.post("/api/models/unload", json={})).status == 403
    assert (await client.put("/api/settings", json={})).status == 403
    # A paired browser's cookie needs its Origin, on /v1 too (a Bearer token doesn't).
    token, _ = await paired(client, kind="browser")
    assert (await client.post("/v1/chat/completions", json={}, headers=cookie(token))).status == 403
    assert (await client.post("/v1/chat/completions", json={}, headers=cookie(token, Origin=TS_ORIGIN))).status == 200
    assert (await client.post("/v1/chat/completions", json={}, headers=bearer(token))).status == 200
    # The classic proxy works for local trust without Origin (its UI and reads), but
    # changes there need the classic page's own Origin, /v1 included.
    assert (await classic.get("/")).status == 200
    assert (await classic.get("/v1/models")).status == 200
    assert (await classic.post("/v1/chat/completions", json={})).status == 403
    r = await classic.post("/v1/chat/completions", json={}, headers={"Origin": origin(classic)})
    assert r.status == 200


@pytest.mark.parametrize("target", ["/v1/%2e%2e/models/unload", "/v1/..%2fmodels", "/v1/a%5c..%5cb",
                                    "/v1/%252e%252e/models"])
async def test_v1_rejects_dot_segments(client, echo, target):
    token, _ = await paired(client)
    status, _ = await raw_request(client.port, target, headers={"Authorization": f"Bearer {token}",
                                                                "Host": TS_HOST, "X-Forwarded-For": "100.64.0.5"})
    assert status in (400, 404)
    assert all(not r["path"].startswith("/models") for r in echo.app[ECHO_REQUESTS])


async def test_v1_bare_path_is_404(client, echo):
    assert (await client.get("/v1")).status == 404


# ---------------------------------------------------------------------------
# Classic Llama Chat proxy
# ---------------------------------------------------------------------------


@pytest.fixture
async def classic(make_client, client, backend, echo):
    app = create_classic_app(backend, auth=get_auth(client.server.app))
    return await make_client(app)


async def test_classic_proxies_everything_with_key(classic, echo):
    r = await classic.get("/")
    assert r.status == 200 and "Llama Chat" in await r.text()
    seen = echo.app[ECHO_REQUESTS][-1]
    assert seen["path"] == "/" and seen["headers"]["Authorization"] == f"Bearer {INTERNAL_KEY}"
    r = await classic.get("/v1/models", headers={"Authorization": "Bearer client-key"})
    assert echo.app[ECHO_REQUESTS][-1]["headers"]["Authorization"] == f"Bearer {INTERNAL_KEY}"
    r = await classic.get("/models?reload=1")
    assert echo.app[ECHO_REQUESTS][-1]["query"] == {"reload": "1"}
    assert_security_headers(r, csp=False)
    assert "Content-Security-Policy" not in r.headers
    assert "Set-Cookie" not in r.headers and "Access-Control-Allow-Origin" not in r.headers


async def test_classic_requires_local_trust_or_cookie(classic, client, backend, echo):
    assert (await classic.get("/", headers=remote())).status == 401
    assert (await classic.get("/", headers={"Host": "localhost.evil.com"})).status == 401
    token, _ = await paired(client)
    assert (await classic.get("/", headers=bearer(token))).status == 401  # Bearer isn't enough here
    assert (await classic.get("/", headers=cookie(token))).status == 200
    backend._settings["requireLoginOnPC"] = True
    assert (await classic.get("/")).status == 401
    assert (await classic.get("/", headers={"Cookie": f"{COOKIE_NAME}={token}"})).status == 200


async def test_classic_csrf(classic, echo):
    assert (await classic.post("/models/load", json={"model": "x"})).status == 403
    assert (await classic.post("/models/load", json={"model": "x"},
                               headers={"Origin": "https://evil.example"})).status == 403
    r = await classic.post("/models/load", json={"model": "x"}, headers={"Origin": origin(classic)})
    assert r.status == 200
    seen = echo.app[ECHO_REQUESTS][-1]
    assert seen["method"] == "POST" and seen["path"] == "/models/load" and seen["json"] == {"model": "x"}


async def test_classic_upstream_down(classic, backend):
    backend.upstream_value = None
    r = await classic.get("/")
    assert r.status == 503


async def test_classic_refuses_requests_other_sites_start(classic, echo):
    """In router mode GET /props?model=X (also /slots, /metrics) loads model X,
    so an <img> on any web page could swap the user's model."""
    target = "/props?model=unsloth/Qwen3.6-35B-A3B-GGUF:Q4_K_M&autoload=true"
    for headers in (CROSS_SITE_IMG,
                    {**CROSS_SITE_IMG, "Sec-Fetch-Site": "same-site"},  # e.g. a page on 127.0.0.1:8686
                    {**CROSS_SITE_LINK, "Sec-Fetch-Dest": "iframe"},
                    CROSS_SITE_LINK):  # a link straight to a router URL
        r = await classic.get(target, headers=headers)
        assert r.status == 403, headers
    assert (await classic.get("/?model=x", headers=CROSS_SITE_LINK)).status == 403
    assert echo.app[ECHO_REQUESTS] == []  # nothing reached llama-server
    # A link from elsewhere to the UI, the UI's own requests, typed addresses and programs work.
    assert (await classic.get("/", headers=CROSS_SITE_LINK)).status == 200
    same_origin = {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}
    assert (await classic.get(target, headers=same_origin)).status == 200
    assert (await classic.get(target, headers={"Sec-Fetch-Site": "none"})).status == 200
    assert (await classic.get(target)).status == 200


async def _stream_first_chunk(resp: aiohttp.ClientResponse) -> None:
    assert resp.status == 200, await resp.text()
    assert b'"Hel"' in await asyncio.wait_for(resp.content.readany(), 3)


async def _rest_after_cutoff(resp: aiohttp.ClientResponse, echo) -> bytes:
    """What the client still gets after losing access; then lets llama-server go on."""
    rest = b""
    with contextlib.suppress(aiohttp.ClientError):
        rest = await asyncio.wait_for(resp.content.read(), 3)
    assert await echo_hung_up(echo.app), "the proxy did not hang up on llama-server"
    echo.app[ECHO_GATE].set()
    # The proxy hung up on llama-server, which is how it stops generating.
    await asyncio.wait_for(echo.app[ECHO_CLIENT_GONE].wait(), 3)
    return rest


async def test_v1_stream_ends_when_the_device_is_removed(client, echo, monkeypatch):
    monkeypatch.setattr(proxy_mod, "AUTH_RECHECK_SECONDS", 0.05)
    token, dev = await paired(client)
    r = await client.post("/v1/chat/completions", json={"stream": True}, headers=bearer(token))
    await _stream_first_chunk(r)
    await get_auth(client.server.app).devices.revoke(dev["id"])
    rest = await _rest_after_cutoff(r, echo)
    assert b'"lo"' not in rest and b"[DONE]" not in rest


async def test_v1_stream_ends_when_login_becomes_required_on_the_pc(client, backend, echo, monkeypatch):
    monkeypatch.setattr(proxy_mod, "AUTH_RECHECK_SECONDS", 0.05)
    r = await client.post("/v1/chat/completions", json={"stream": True})  # a program on the PC
    await _stream_first_chunk(r)
    backend._settings["requireLoginOnPC"] = True
    rest = await _rest_after_cutoff(r, echo)
    assert b'"lo"' not in rest


async def test_classic_stream_ends_when_the_device_is_removed(classic, client, echo, monkeypatch):
    monkeypatch.setattr(proxy_mod, "AUTH_RECHECK_SECONDS", 0.05)
    token, dev = await paired(client)
    r = await classic.post("/v1/chat/completions", json={"stream": True},
                           headers={"Cookie": f"{COOKIE_NAME}={token}", "Origin": origin(classic)})
    await _stream_first_chunk(r)
    await get_auth(client.server.app).devices.revoke(dev["id"])
    rest = await _rest_after_cutoff(r, echo)
    assert b'"lo"' not in rest


async def test_v1_stream_still_completes_normally(client, echo, monkeypatch):
    monkeypatch.setattr(proxy_mod, "AUTH_RECHECK_SECONDS", 0.05)
    token, _ = await paired(client)
    r = await client.post("/v1/chat/completions", json={"stream": True}, headers=bearer(token))
    await _stream_first_chunk(r)
    await asyncio.sleep(0.2)  # several quiet re-checks while llama-server "thinks"
    echo.app[ECHO_GATE].set()
    rest = await asyncio.wait_for(r.read(), 3)
    assert b'"lo"' in rest and b"[DONE]" in rest
    assert not echo.app[ECHO_CLIENT_GONE].is_set()


# ---------------------------------------------------------------------------
# DeviceStore, rate limiter and memory bounds
# ---------------------------------------------------------------------------


async def test_device_store_persists_and_reloads(tmp_path, clock):
    path = tmp_path / "devices.json"
    store = DeviceStore(path, clock=clock)
    token, dev = await store.add("Phone", "app", "100.64.0.1")
    assert token not in path.read_text()
    again = DeviceStore(path, clock=clock)
    assert again.find_by_token(token) == dev["id"]
    assert again.find_by_token(token + "x") is None
    assert again.find_by_token(None) is None and again.find_by_token("") is None
    assert again.find_by_token("a" * 10_000) is None
    assert await again.revoke(dev["id"]) and not await again.revoke(dev["id"])
    assert DeviceStore(path, clock=clock).find_by_token(token) is None


async def test_device_store_broken_file_fails_closed(tmp_path, clock):
    path = tmp_path / "devices.json"
    path.write_text("{not json", encoding="utf-8")
    store = DeviceStore(path, clock=clock)
    assert len(store) == 0
    assert list(tmp_path.glob("devices.json.broken-*"))
    good = {"id": "0123456789abcdef", "name": "Ok", "kind": "app", "tokenHash": "a" * 64}
    path.write_text(json.dumps({"version": 1, "devices": [
        good, {"id": "../../x", "tokenHash": "b" * 64}, {"id": "abcdef0123456789", "tokenHash": "short"},
        "junk", {**good, "id": "fedcba9876543210"},  # duplicate hash ignored
    ]}), encoding="utf-8")
    store = DeviceStore(path, clock=clock)
    assert [d["id"] for d in store.list()] == ["0123456789abcdef"]


async def test_device_store_save_failure_rolls_back(tmp_path, clock, monkeypatch):
    store = DeviceStore(tmp_path / "devices.json", clock=clock)

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(auth_mod, "write_json_atomic", boom)
    with pytest.raises(UserError) as info:
        await store.add("Phone", "app", "1.2.3.4")
    assert info.value.status == 500 and len(store) == 0


def lock_file(monkeypatch, path, failures: float = float("inf")) -> list[int]:
    """Make reading ``path`` fail with PermissionError (as when a virus scanner or
    OneDrive has it open) the first ``failures`` times. Returns the read count."""
    reads = [0]
    real = type(path).read_text

    def read_text(self, *a, **k):
        if self == path:
            reads[0] += 1
            if reads[0] <= failures:
                raise PermissionError(13, "The process cannot access the file because it is being used "
                                          "by another process", str(path))
        return real(self, *a, **k)

    monkeypatch.setattr(type(path), "read_text", read_text)
    return reads


def new_store_with_sleeps(monkeypatch, path, clock) -> tuple[DeviceStore, list[float]]:
    sleeps: list[float] = []
    with monkeypatch.context() as m:
        m.setattr(auth_mod.time, "sleep", sleeps.append)
        store = DeviceStore(path, clock=clock)
    return store, sleeps


async def test_device_store_retries_a_file_that_is_briefly_locked(tmp_path, clock, monkeypatch):
    path = tmp_path / "devices.json"
    token, dev = await DeviceStore(path, clock=clock).add("Phone", "app", "100.64.0.1")
    reads = lock_file(monkeypatch, path, failures=2)
    store, sleeps = new_store_with_sleeps(monkeypatch, path, clock)
    assert reads[0] == 3 and sleeps == [0.05, 0.1]  # short, growing waits
    assert not store.read_only and store.find_by_token(token) == dev["id"]
    assert not list(tmp_path.glob("devices.json.broken-*"))
    _, other = await store.add("Tablet", "app", "100.64.0.2")  # and it saves normally
    assert {d["id"] for d in json.loads(path.read_bytes())["devices"]} == {dev["id"], other["id"]}


async def test_device_store_that_cant_read_its_file_never_writes_over_it(tmp_path, clock, monkeypatch, caplog):
    path = tmp_path / "devices.json"
    token, dev = await DeviceStore(path, clock=clock).add("Phone", "app", "100.64.0.1")
    before, mtime = path.read_bytes(), path.stat().st_mtime_ns
    reads = lock_file(monkeypatch, path)
    writes = []
    monkeypatch.setattr(auth_mod, "write_json_atomic", lambda *a: writes.append(a))
    with caplog.at_level(logging.WARNING, logger="architect.gateway.auth"):
        store, sleeps = new_store_with_sleeps(monkeypatch, path, clock)
    assert reads[0] == DeviceStore.READ_ATTEMPTS == 5 and sleeps == [0.05, 0.1, 0.2, 0.4]
    assert store.read_only and len(store) == 0 and store.find_by_token(token) is None  # fails closed
    assert "could not be opened" in caplog.text and "left as it is" in caplog.text
    # Changes are refused with a clear message, and nothing is written.
    with pytest.raises(UserError) as info:
        await store.add("Tablet", "app", "100.64.0.2")
    assert info.value.status == 503 and info.value.message == auth_mod.MSG_DEVICES_READ_ONLY
    assert "Restart Architect" in info.value.message
    assert len(store) == 0
    # Every device looks unknown while the list can't be read: renaming or removing one says why
    # (503), not "That device isn't paired any more" (404).
    for change in (lambda: store.revoke(dev["id"]), lambda: store.rename(dev["id"], "x")):
        with pytest.raises(UserError) as info:
            await change()
        assert info.value.status == 503 and info.value.message == auth_mod.MSG_DEVICES_READ_ONLY
    store._dirty = True
    await store.flush()
    with pytest.raises(UserError):
        await store._save()
    assert writes == []
    # The file is exactly as it was, and nothing was set aside.
    assert path.read_bytes() == before and path.stat().st_mtime_ns == mtime
    assert sorted(p.name for p in tmp_path.iterdir()) == ["devices.json"]
    # Once it can be read again (next start), every device is still paired.
    monkeypatch.undo()
    assert DeviceStore(path, clock=clock).find_by_token(token) == dev["id"]


@pytest.mark.parametrize("content", [b"{not json", b"\xff\xfe\x00garbage", b"[]", b'{"devices": {}}',
                                     b"[" * 100_000])
async def test_device_store_damaged_file_is_set_aside(tmp_path, clock, content):
    path = tmp_path / "devices.json"
    path.write_bytes(content)
    store = DeviceStore(path, clock=clock)
    assert not store.read_only and len(store) == 0
    assert [p.read_bytes() for p in tmp_path.glob("devices.json.broken-*")] == [content]
    await store.add("Phone", "app", "100.64.0.1")  # pairing works again at once
    assert len(json.loads(path.read_bytes())["devices"]) == 1


async def test_pairing_is_refused_clearly_while_the_device_list_cant_be_read(make_client, devices_path,
                                                                            monkeypatch):
    devices_path.parent.mkdir(parents=True)
    devices_path.write_text(json.dumps({"version": 1, "devices": [
        {"id": "0123456789abcdef", "name": "Phone", "kind": "app", "tokenHash": hashlib.sha256(b"tok").hexdigest()},
    ]}), encoding="utf-8")
    before = devices_path.read_bytes()
    lock_file(monkeypatch, devices_path)
    monkeypatch.setattr(DeviceStore, "READ_RETRY_SECONDS", 0.0)
    client = await make_client()
    auth = get_auth(client.server.app)
    assert auth.devices.read_only
    # The PC itself still works; the paired phone can't sign in for now.
    assert (await client.get("/api/status")).status == 200
    assert (await client.get("/api/status", headers=bearer("tok"))).status == 401
    # Making a code says why it can't work.
    r = await client.post("/api/devices/pair-code", json={}, headers=local(client))
    assert r.status == 503 and (await r.json())["error"] == auth_mod.MSG_DEVICES_READ_ONLY
    assert len(auth.codes) == 0
    # A code shown earlier isn't used up by a pairing that can't be saved.
    auth.codes._codes.append(auth_mod._Code("ABCDEFGH", auth.clock() + 600))
    r = await pair(client, "ABCD-EFGH")
    assert r.status == 503 and (await r.json())["error"] == auth_mod.MSG_DEVICES_READ_ONLY
    assert auth.codes._codes[0].uses == 0
    # The PC's list of devices says it can't be read (not an empty list), and renaming or removing
    # a device says why it can't be done (not "isn't paired any more").
    r = await client.get("/api/devices", headers=local(client))
    assert r.status == 503 and (await r.json())["error"] == auth_mod.MSG_DEVICES_UNREADABLE
    assert "Restart Architect" in auth_mod.MSG_DEVICES_UNREADABLE
    r = await client.patch("/api/devices?id=0123456789abcdef", json={"name": "x"}, headers=local(client))
    assert r.status == 503 and (await r.json())["error"] == auth_mod.MSG_DEVICES_READ_ONLY
    r = await client.delete("/api/devices?id=0123456789abcdef", headers=local(client, **{"Content-Type": "application/json"}))
    assert r.status == 503 and (await r.json())["error"] == auth_mod.MSG_DEVICES_READ_ONLY
    assert devices_path.read_bytes() == before


async def test_last_seen_is_throttled(tmp_path, clock, monkeypatch):
    store = DeviceStore(tmp_path / "devices.json", clock=clock)
    _, dev = await store.add("Phone", "app", "100.64.0.1")
    writes = []
    real = auth_mod.write_json_atomic
    monkeypatch.setattr(auth_mod, "write_json_atomic", lambda p, v: (writes.append(v), real(p, v)))
    due = 0
    for _ in range(3000):  # 3000 requests over 50 minutes
        clock.advance(1)
        if store.touch(dev["id"], "100.64.0.1"):
            due += 1
            await store.flush()
    assert 5 <= len(writes) <= 11 and due == len(writes)
    assert len(store._touched) == 1
    assert store.public(dev["id"])["lastSeen"]
    assert not store.touch("0000000000000000", "1.1.1.1")


async def test_gateway_touch_flushes_in_background(client, clock, devices_path, monkeypatch):
    token, dev = await paired(client)
    clock.advance(auth_mod.SAVE_INTERVAL_SECONDS + 1)
    assert (await client.get("/api/status", headers=bearer(token, **{"X-Forwarded-For": "100.64.5.5"}))).status == 200
    for _ in range(50):
        stored = json.loads(devices_path.read_text())["devices"][0]
        if stored["lastIp"] == "100.64.5.5":
            break
        await asyncio.sleep(0.02)
    assert stored["lastIp"] == "100.64.5.5"


def test_rate_limiter_window_and_bounds(clock):
    rl = RateLimiter(3, 60, clock, max_keys=100)
    for _ in range(3):
        assert rl.retry_after("a") == 0
        rl.hit("a")
    assert rl.retry_after("a") == pytest.approx(60)
    clock.advance(30)
    assert rl.retry_after("a") == pytest.approx(30)
    clock.advance(31)
    assert rl.retry_after("a") == 0
    for i in range(10_000):
        rl.hit(f"ip-{i}")
    assert len(rl) <= 100
    assert all(len(dq) <= 3 for dq in rl._hits.values())
    with pytest.raises(ValueError):
        RateLimiter(0, 1, clock)


async def test_failed_pairing_memory_is_bounded(clock, tmp_path):
    auth = Auth(tmp_path / "d.json", clock=clock)
    for i in range(5000):
        with pytest.raises(UserError):
            await auth.pair("ZZZZ-ZZZZ", "x", "app", f"10.{i // 65536}.{(i // 256) % 256}.{i % 256}")
        if i % 100 == 99:
            clock.advance(601)
    assert len(auth.ip_failures) <= auth_mod.RATE_LIMIT_MAX_KEYS
    assert len(auth.all_failures) <= 1


# ---------------------------------------------------------------------------
# Gateway listeners
# ---------------------------------------------------------------------------


async def test_gateway_start_stop_and_pair_code(backend, web_dir, tmp_path, echo):
    gw = Gateway(backend, port=0, classic_port=0, devices_path=tmp_path / "devices.json", web_dir=web_dir,
                 version="1.0.0")
    await gw.start()
    try:
        assert gw.local_url() == f"http://127.0.0.1:{gw.port}/" and gw.port != 0
        async with aiohttp.ClientSession() as s:
            async with s.get(gw.local_url() + "api/ping") as r:
                assert await r.json() == {"app": "architect", "version": "1.0.0"}
            async with s.get(gw.local_url() + "api/status") as r:
                assert r.status == 200  # local trust on the real listener
            assert gw.classic_running
            async with s.get(gw.classic_url()) as r:
                assert r.status == 200 and "Llama Chat" in await r.text()
        code = gw.new_pair_code(["https://pc.tail1234.ts.net"])
        assert code["url"] == f"https://pc.tail1234.ts.net/#pair={code['code']}"
        assert gw.new_pair_code([])["serverUrl"] == f"http://127.0.0.1:{gw.port}"
        await gw.start()  # idempotent
    finally:
        await gw.stop()
        await gw.stop()
    with pytest.raises(aiohttp.ClientConnectionError):
        async with aiohttp.ClientSession() as s, s.get(gw.local_url() + "api/ping"):
            pass


async def test_gateway_port_taken(backend, web_dir, tmp_path):
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen()
    try:
        gw = Gateway(backend, port=blocker.getsockname()[1], classic_port=0, devices_path=tmp_path / "d.json",
                     web_dir=web_dir, version="1.0.0")
        with pytest.raises(OSError):
            await gw.start()
        gw2 = Gateway(backend, port=0, classic_port=blocker.getsockname()[1], devices_path=tmp_path / "d.json",
                      web_dir=web_dir, version="1.0.0")
        await gw2.start()  # only the classic UI is unavailable
        assert not gw2.classic_running
        await gw2.stop()
    finally:
        blocker.close()


async def test_gateway_extra_hosts(backend, web_dir, tmp_path):
    gw = Gateway(backend, port=0, classic_port=0, devices_path=tmp_path / "d.json", web_dir=web_dir,
                 version="1.0.0")
    with pytest.raises(ValueError):
        await gw.set_extra_hosts(["example.com"])
    await gw.start()
    try:
        async def ping() -> int:
            async with aiohttp.ClientSession() as s, s.get(gw.local_url() + "api/ping") as r:
                return r.status

        await gw.set_extra_hosts(["0.0.0.0"])
        await gw.set_extra_hosts(["0.0.0.0", "0.0.0.0", "127.0.0.1"])  # idempotent
        assert list(gw._extra_sites) == ["0.0.0.0"]
        assert await ping() == 200
        await gw.set_extra_hosts([])
        assert gw._extra_sites == {} and gw._loopback_site is not None
        assert await ping() == 200
    finally:
        await gw.stop()


async def test_gateway_extra_hosts_before_start(backend, web_dir, tmp_path):
    gw = Gateway(backend, port=0, classic_port=0, devices_path=tmp_path / "d.json", web_dir=web_dir,
                 version="1.0.0")
    await gw.set_extra_hosts(["0.0.0.0"])
    await gw.start()
    try:
        assert "0.0.0.0" in gw._extra_sites
    finally:
        await gw.stop()


async def test_ipv6_loopback_listener_is_trusted(backend, web_dir, devices_path, clock):
    app = create_app(backend, port=8686, devices_path=devices_path, web_dir=web_dir, version="1.0.0", clock=clock)
    server = TestServer(app, host="::1")
    try:
        await server.start_server()
    except OSError:
        pytest.skip("IPv6 loopback not available")
    try:
        async with aiohttp.ClientSession() as s:
            url = f"http://[::1]:{server.port}/api/status"
            async with s.get(url) as r:
                assert r.status == 200
            async with s.get(url, headers={"Host": f"localhost:{server.port}"}) as r:
                assert r.status == 200
            async with s.get(url, headers={"X-Forwarded-For": "100.64.0.1"}) as r:
                assert r.status == 401
            async with s.get(url, headers={"Host": f"[::1]:{server.port + 1}"}) as r:
                assert r.status == 401
    finally:
        await server.close()


async def test_gateway_stops_promptly_with_open_streams(backend, web_dir, tmp_path, echo):
    gw = Gateway(backend, port=0, classic_port=0, devices_path=tmp_path / "d.json", web_dir=web_dir,
                 version="1.0.0")
    await gw.start()
    session = aiohttp.ClientSession()
    try:
        events = await session.get(gw.local_url() + "api/events")
        assert (await SSE(events).block()).startswith("event: status")
        stream = await session.post(gw.local_url() + "v1/chat/completions", json={"stream": True},
                                    headers={"Origin": gw.local_url().rstrip("/")})
        assert b"Hel" in await asyncio.wait_for(stream.content.readany(), 3)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await asyncio.wait_for(gw.stop(), 10)
        assert loop.time() - started < 3
        assert not backend.subscriptions
    finally:
        await session.close()


async def test_gateway_stop_saves_last_seen(backend, web_dir, tmp_path):
    path = tmp_path / "d.json"
    gw = Gateway(backend, port=0, classic_port=0, devices_path=path, web_dir=web_dir, version="1.0.0")
    token, dev = await gw.auth.devices.add("Phone", "app", "100.64.0.1")
    await gw.start()
    try:
        async with aiohttp.ClientSession() as s, s.get(gw.local_url() + "api/status", headers=bearer(
                token, **{"Host": TS_HOST, "X-Forwarded-For": "100.64.0.42"})) as r:
            assert r.status == 200
    finally:
        await gw.stop()
    assert json.loads(path.read_text())["devices"][0]["lastIp"] == "100.64.0.42"


def test_safe_segments_windows_names():
    for bad in ("/COM¹.txt", "/assets/lpt1", "/nul.js", "/aux", "/conin$"):
        assert server_mod.safe_segments(bad) is None, bad
    assert server_mod.safe_segments("/assets/console.js") == ["assets", "console.js"]


async def test_gateway_extra_host_bind_failure_raises_oserror(backend, web_dir, tmp_path):
    gw = Gateway(backend, port=0, classic_port=0, devices_path=tmp_path / "d.json", web_dir=web_dir,
                 version="1.0.0")
    await gw.start()
    try:
        with pytest.raises(OSError):
            await gw.set_extra_hosts(["192.0.2.1"])  # TEST-NET address: not on this machine
        await gw.set_extra_hosts([])
        async with aiohttp.ClientSession() as s, s.get(gw.local_url() + "api/ping") as r:
            assert r.status == 200
    finally:
        await gw.stop()


# ---------------------------------------------------------------------------
# Architect 2.0: tools in chats, projects, web search, screen control
# ---------------------------------------------------------------------------

JSON_TYPE = {"Content-Type": "application/json"}
OWN_READER_UA = "Mozilla/5.0 (compatible; ArchitectLocalAI/2.0; a local AI assistant reading this page for its user)"
NEW_PC_ONLY = (("webSearch", False), ("webSearchDefault", True), ("searxngUrl", "http://192.168.1.5:8080"),
               ("screenControl", True), ("screenConfirm", "auto"), ("screenMaxActions", 20),
               ("screenMaxMinutes", 5), ("screenKeepDays", 7), ("engineAutoUpdate", False))
# Every route that Architect 2.0 adds: (method, path with {p}, {f} and {c} for a project, file and chat id).
NEW_ROUTES = (
    ("GET", "/api/projects"), ("POST", "/api/projects"), ("GET", "/api/projects/{p}"), ("PATCH", "/api/projects/{p}"),
    ("DELETE", "/api/projects/{p}"), ("POST", "/api/projects/{p}/files"), ("DELETE", "/api/projects/{p}/files/{f}"),
    ("GET", "/api/projects/{p}/files/{f}/text"), ("GET", "/api/projects/{p}/files/{f}/download"),
    ("GET", "/api/web/status"), ("POST", "/api/web/test"), ("POST", "/api/screen/stop"),
    ("POST", "/api/screen/check"), ("POST", "/api/screen/test"), ("DELETE", "/api/screen/shots"),
    ("POST", "/api/diagnose"), ("GET", "/api/chats/{c}/shots/abcdefabcdef/1.jpg"),
)


def reached(backend: FakeBackend) -> list[str]:
    """The backend methods called so far, without the one the gateway asks on every request
    ("is pairing required on this PC?")."""
    return [name for name, _ in backend.calls if name != "settings"]


def pc(c: TestClient, **extra: str) -> dict[str, str]:
    """Headers of a request from Architect's own page on the PC that changes something."""
    return local(c, **JSON_TYPE, **extra)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


async def new_project(c: TestClient, headers: dict | None = None, **body) -> dict:
    r = await c.post("/api/projects", json={"name": "Roof", **body}, headers=headers or local(c))
    assert r.status == 201, await r.text()
    return await r.json()


async def new_file(c: TestClient, project_id: str, name: str = "notes.txt", data: bytes = b"Hello roof.",
                   headers: dict | None = None) -> dict:
    r = await c.post(f"/api/projects/{project_id}/files", json={"name": name, "data": b64(data)},
                     headers=headers or local(c))
    assert r.status == 201, await r.text()
    return await r.json()


async def new_chat(c: TestClient, headers: dict | None = None, **body) -> dict:
    r = await c.post("/api/chats", json=body, headers=headers or local(c))
    assert r.status == 200, await r.text()
    return await r.json()


class RawRequest:
    """One HTTP request on a plain socket, so a test decides when (and whether) the body is sent."""

    def __init__(self, c: TestClient, method: str, path: str, *, length: int | None, headers: dict | None = None):
        self.port = c.port
        lines = [f"{method} {path} HTTP/1.1", f"Host: 127.0.0.1:{c.port}", f"Origin: http://127.0.0.1:{c.port}",
                 "Content-Type: application/json", "Connection: close"]
        if length is not None:
            lines.append(f"Content-Length: {length}")
        lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
        self.head = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None

    async def start(self, body: bytes = b"") -> RawRequest:
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", self.port)
        self.writer.write(self.head + body)
        await self.writer.drain()
        return self

    async def send(self, body: bytes) -> None:
        self.writer.write(body)
        await self.writer.drain()

    async def answer(self, timeout: float = 5.0) -> tuple[int, dict]:
        """(status, JSON body) as soon as the server has answered (it need not have read the body)."""
        async def read() -> tuple[bytes, bytes]:
            head = await self.reader.readuntil(b"\r\n\r\n")
            length = re.search(rb"(?i)\r\ncontent-length: *([0-9]+)", head)
            return head, await self.reader.readexactly(int(length.group(1))) if length else b""

        try:
            head, body = await asyncio.wait_for(read(), timeout)
        finally:
            self.writer.close()
        return int(head.split(b" ", 2)[1]), json.loads(body) if body.strip().startswith(b"{") else {}


def test_the_page_and_the_gateway_agree_on_pc_only_settings():
    """access.js hides what the gateway would refuse: the two lists are one list."""
    text = (server_mod.Path(__file__).resolve().parents[1] / "architect/web/assets/ui/access.js").read_text("utf-8")
    listed = re.search(r"PC_ONLY_SETTINGS = Object\.freeze\(\[(.*?)\]\)", text, re.S)
    assert listed is not None
    assert sorted(re.findall(r"'([A-Za-z]+)'", listed.group(1))) == sorted(server_mod.PC_ONLY_SETTINGS)
    for key, _ in NEW_PC_ONLY:
        assert key in server_mod.PC_ONLY_SETTINGS
    assert set(server_mod.GUARDED_SETTINGS) <= set(server_mod.PC_ONLY_SETTINGS)


async def test_paired_devices_cannot_change_web_search_or_screen_control(client, backend):
    token, _ = await paired(client)
    page = await (await client.get("/api/settings", headers=bearer(token))).json()
    asked = len(backend.called("confirm_native"))
    for key, value in NEW_PC_ONLY:
        assert page[key] != value, key
        r = await client.put("/api/settings", json={**page, key: value}, headers=bearer(token))
        assert r.status == 403, key
        assert (await r.json())["error"] == f"{server_mod.PC_ONLY_SETTINGS[key]} can only be changed on the PC itself."
        r = await client.put("/api/settings", json={key: value}, headers=bearer(token))  # no revision: the same
        assert r.status == 403, key
    assert not backend.called("update_settings") and len(backend.called("confirm_native")) == asked
    # Sending every one of them back as it was loaded is not changing them.
    r = await client.put("/api/settings", json={**page, "userName": "Neo"}, headers=bearer(token))
    assert r.status == 200 and (await r.json())["userName"] == "Neo"
    for key, _ in NEW_PC_ONLY:
        r = await client.put("/api/settings", json={key: page[key]}, headers=bearer(token))
        assert r.status == 200, key
    # Changed on the PC meanwhile: the phone's old page still sends its old values back, harmlessly.
    r = await client.put("/api/settings", json={"webSearchDefault": True, "screenMaxActions": 25,
                                                "searxngUrl": "http://192.168.1.5:8080"}, headers=local(client))
    assert r.status == 200
    r = await client.put("/api/settings", json={**page, "userName": "Trinity"}, headers=bearer(token))
    saved = await r.json()
    assert r.status == 200 and saved["userName"] == "Trinity"
    assert (saved["webSearchDefault"], saved["screenMaxActions"], saved["searxngUrl"]) == (
        True, 25, "http://192.168.1.5:8080")


async def test_status_lists_what_this_architect_can_do(client, backend):
    st = await (await client.get("/api/status", headers=local(client))).json()
    assert st["features"] == ["tools", "projects", "screen", "effort", "queue", "artifacts", "memory", "threads",
                              "appUpdate", "voice", "talk", "messages", "machines", "council"]
    assert st["screen"]["enabled"] is False and st["screen"]["active"] is False
    backend.features = []
    assert (await (await client.get("/api/status", headers=local(client))).json())["features"] == []


# -- chats: the new keys, and who asked ----------------------------------------


async def test_chat_requests_carry_the_project_the_switches_and_who_asked(client, backend):
    token, dev = await paired(client)
    project = await new_project(client)
    chat = await new_chat(client, projectId=project["id"], tools={"web": True}, title="T")
    assert chat["projectId"] == project["id"] and chat["tools"]["web"] is True and chat["tools"]["webBy"] == "pc"
    assert backend.called("create_chat")[-1] == ("T", "")  # the old arguments, unchanged
    assert backend.said("create_chat")[-1] == {"project_id": project["id"], "tools": {"web": True},
                                               "from_pc": True, "by": "pc"}
    # A paired device: the same, under its own id.
    theirs = await new_chat(client, headers=bearer(token), systemPrompt="Be brief.")
    assert backend.said("create_chat")[-1] == {"project_id": "", "tools": None, "from_pc": False, "by": dev["id"]}
    assert theirs["systemPromptBy"] == dev["id"] and theirs["tools"] == {"web": False, "webBy": dev["id"]}
    # An old client's PATCH {title} changes nothing else.
    r = await client.patch(f"/api/chats/{chat['id']}", json={"title": "New"}, headers=bearer(token))
    assert r.status == 200 and (await r.json())["projectId"] == project["id"]
    assert backend.called("update_chat")[-1] == (chat["id"], "New", None, None)
    assert backend.said("update_chat")[-1] == {"project_id": None, "tools": None, "from_pc": False, "by": dev["id"]}
    # "" takes the chat out of its project; only the switches that were sent change.
    r = await client.patch(f"/api/chats/{chat['id']}", json={"projectId": "", "tools": {"web": False}},
                           headers=bearer(token))
    body = await r.json()
    assert r.status == 200 and "projectId" not in body and body["tools"] == {"web": False, "webBy": dev["id"]}
    assert backend.said("update_chat")[-1] == {"project_id": "", "tools": {"web": False}, "from_pc": False,
                                               "by": dev["id"]}
    r = await client.patch(f"/api/chats/{chat['id']}", json={"tools": {}}, headers=local(client))
    assert r.status == 200 and backend.said("update_chat")[-1]["tools"] is None
    # The list says which project a chat is in.
    r = await client.patch(f"/api/chats/{chat['id']}", json={"projectId": project["id"]}, headers=local(client))
    listed = {c["id"]: c for c in await (await client.get("/api/chats", headers=bearer(token))).json()}
    assert listed[chat["id"]]["projectId"] == project["id"] and "projectId" not in listed[theirs["id"]]


async def test_chat_requests_with_wrong_new_keys(client, backend):
    token, _ = await paired(client)
    chat = await new_chat(client)
    calls = reached(backend)
    for body, status in (({"projectId": 5}, 400), ({"projectId": ["a"]}, 400), ({"projectId": "../../x"}, 404),
                         ({"projectId": "ABCDEF12"}, 404), ({"projectId": "a" * 33}, 404),
                         ({"tools": "web"}, 400), ({"tools": ["web"]}, 400), ({"tools": {"web": "yes"}}, 400),
                         ({"tools": {"web": 1}}, 400), ({"tools": {"screen": "on"}}, 400)):
        for r in (await client.post("/api/chats", json=body, headers=local(client)),
                  await client.patch(f"/api/chats/{chat['id']}", json=body, headers=bearer(token))):
            assert r.status == status, body
            if status == 404:
                assert (await r.json())["error"] == "That project doesn't exist any more."
    assert reached(backend) == calls, "nothing reached the backend"
    # A project that is gone (the backend says so).
    r = await client.post("/api/chats", json={"projectId": "abcdef1234567890"}, headers=local(client))
    assert r.status == 404 and (await r.json())["error"] == "That project doesn't exist any more."
    r = await client.patch(f"/api/chats/{chat['id']}", json={"starred": "yes"}, headers=local(client))
    assert r.status == 400


async def test_only_the_pc_switches_screen_control_on_for_a_chat(client, backend):
    token, _ = await paired(client)
    chat = await new_chat(client)
    calls = reached(backend)
    for r in (await client.post("/api/chats", json={"tools": {"screen": True}}, headers=bearer(token)),
              await client.patch(f"/api/chats/{chat['id']}", json={"tools": {"screen": True, "web": True}},
                                 headers=bearer(token))):
        assert r.status == 403
        assert (await r.json())["error"] == "Screen control can only be switched on at the PC itself."
    assert reached(backend) == calls
    # Switching it off is always allowed.
    r = await client.patch(f"/api/chats/{chat['id']}", json={"tools": {"screen": False}}, headers=bearer(token))
    assert r.status == 200
    # At the PC the backend decides (here: the setting is off).
    r = await client.patch(f"/api/chats/{chat['id']}", json={"tools": {"screen": True}}, headers=local(client))
    assert r.status == 409 and (await r.json())["error"] == "Turn on screen control first: Settings → Tools."
    backend._settings["screenControl"] = True
    r = await client.patch(f"/api/chats/{chat['id']}", json={"tools": {"screen": True}}, headers=local(client))
    assert r.status == 200 and (await r.json())["tools"]["screen"] is True
    assert backend.said("update_chat")[-1] == {"project_id": None, "tools": {"screen": True}, "from_pc": True,
                                               "by": "pc"}


async def test_send_and_regenerate_pass_on_force_and_who_sent_it(client, backend):
    token, dev = await paired(client)
    chat = await new_chat(client, tools={"web": True})
    path = f"/api/chats/{chat['id']}"
    r = await client.post(f"{path}/send", json={"content": "What's new?", "force": "web_search"}, headers=local(client))
    assert r.status == 200, await r.text()
    assert (await r.json())["message"]["via"] == "pc"
    assert backend.called("send_message")[-1] == (chat["id"], "What's new?", None)
    assert backend.said("send_message")[-1] == {"from_pc": True, "via": "pc", "force": "web_search"}
    await client.post(f"{path}/stop", json={}, headers=local(client))
    r = await client.post(f"{path}/send", json={"content": "And now?"}, headers=bearer(token))
    assert r.status == 200 and (await r.json())["message"]["via"] == dev["id"]
    assert backend.said("send_message")[-1] == {"from_pc": False, "via": dev["id"], "force": ""}
    await client.post(f"{path}/stop", json={}, headers=bearer(token))
    # Regenerate: the body stays optional (older apps send none, or {}).
    for kwargs, said in (({}, {"from_pc": False, "force": ""}), ({"json": {}}, {"from_pc": False, "force": ""}),
                         ({"json": {"force": "web_search"}}, {"from_pc": False, "force": "web_search"}),
                         ({"json": {"force": ""}}, {"from_pc": False, "force": ""})):
        r = await client.post(f"{path}/regenerate", headers=bearer(token), **kwargs)
        assert r.status == 200, (kwargs, await r.text())
        assert backend.said("regenerate")[-1] == said
        await client.post(f"{path}/stop", json={}, headers=bearer(token))
    r = await client.post(f"{path}/regenerate", json={"force": "web_search"}, headers=local(client))
    assert r.status == 200 and backend.said("regenerate")[-1] == {"from_pc": True, "force": "web_search"}
    await client.post(f"{path}/stop", json={}, headers=local(client))
    # Any other value is a mistake of the client.
    sends, regens = len(backend.called("send_message")), len(backend.called("regenerate"))
    for force in ("read_page", "computer", "WEB_SEARCH", 1, True, ["web_search"]):
        r = await client.post(f"{path}/send", json={"content": "x", "force": force}, headers=local(client))
        assert r.status == 400, force
        r = await client.post(f"{path}/regenerate", json={"force": force}, headers=local(client))
        assert r.status == 400, force
    assert (len(backend.called("send_message")), len(backend.called("regenerate"))) == (sends, regens)
    # A forced search in a chat without web search: the backend's plain sentence.
    plain = await new_chat(client)
    r = await client.post(f"/api/chats/{plain['id']}/send", json={"content": "x", "force": "web_search"},
                          headers=local(client))
    assert r.status == 409 and (await r.json())["error"] == "Web search is off in this chat."


# -- what a reader that is not the PC gets ----------------------------------------

SECRET = "hunter2 was on the screen"
TYPE_STEP = {"id": "s2", "kind": "screen", "tool": "computer", "status": "done", "title": "Typed text",
             "detail": f"Type: {SECRET}", "shot": "abcdefabcdef/2", "typed": len(SECRET), "ms": 40, "at": 3}
ASK_STEP = {"id": "s3", "kind": "screen", "tool": "computer", "status": "waiting", "title": "Asking",
            "detail": "Notepad · Untitled", "ask": f"Press Enter\nafter typing: {SECRET}", "shot": "abcdefabcdef/3",
            "typed": len(SECRET), "public": {"detail": "Notepad · Untitled", "ask": "Press Enter"}}
BARE_STEP = {"id": "s4", "kind": "screen", "tool": "computer", "status": "waiting", "title": "Asking",
             "detail": f"Type: {SECRET}", "ask": f"Press Enter\nafter typing: {SECRET}"}  # no marker at all
CLICK_STEP = {"id": "s1", "kind": "screen", "tool": "computer", "status": "done", "title": "Clicked",
              "detail": "Notepad · File", "shot": "abcdefabcdef/1", "x": 5}
SEARCH_STEP = {"id": "s5", "kind": "search", "tool": "web_search", "status": "done", "title": "Searched the web",
               "detail": "Type: A personality", "result": "5 results"}
ALL_STEPS = [CLICK_STEP, TYPE_STEP, ASK_STEP, BARE_STEP, SEARCH_STEP]


def assert_public_steps(steps: list[dict]) -> None:
    """What a paired device may see of ALL_STEPS."""
    assert SECRET not in json.dumps(steps) and "abcdefabcdef" not in json.dumps(steps)
    by_id = {s["id"]: s for s in steps}
    assert by_id["s1"] == {k: v for k, v in CLICK_STEP.items() if k != "shot"}  # unknown keys are kept
    assert by_id["s2"]["detail"] == f"Type ({len(SECRET)} characters)" and by_id["s2"]["typed"] == len(SECRET)
    assert (by_id["s3"]["detail"], by_id["s3"]["ask"]) == ("Notepad · Untitled", "Press Enter")
    assert "public" not in by_id["s3"]
    assert by_id["s4"]["detail"] == f"Type ({len(SECRET)} characters)"
    assert by_id["s4"]["ask"] == f"Press Enter\nafter typing ({len(SECRET)} characters)"
    assert by_id["s5"] == SEARCH_STEP  # a search for "Type: ..." is not typed text


def test_public_views_copy_and_leave_the_rest_alone():
    message = {"id": "m1", "role": "assistant", "content": "Done.", "steps": copy_of(ALL_STEPS)}
    chat = {"id": "c1", "messages": [{"id": "m0", "role": "user", "content": "hi"}, message],
            "tools": {"web": True, "webBy": "pc", "screen": True, "screenWhy": "x"}}
    before = json.dumps(chat)
    public = server_mod.public_chat(chat)
    assert json.dumps(chat) == before, "the backend's object is not changed"
    assert public["tools"] == {"web": True, "webBy": "pc"}
    assert public["messages"][0] is chat["messages"][0]
    assert_public_steps(public["messages"][1]["steps"])
    assert_public_steps(server_mod.public_event({"type": "done", "messageId": "m1", "message": message})["message"]["steps"])
    assert server_mod.public_event({"type": "step", "messageId": "m1", "step": TYPE_STEP,
                                    "sources": [{"n": 1}]}) == {
        "type": "step", "messageId": "m1", "sources": [{"n": 1}],
        "step": {**{k: v for k, v in TYPE_STEP.items() if k != "shot"}, "detail": f"Type ({len(SECRET)} characters)"}}
    delta = {"type": "delta", "messageId": "m1", "content": "x"}
    assert server_mod.public_event(delta) is delta
    # A screen run's thinking stays on the PC (the model thinks about what it sees).
    thought = {**message, "reasoning": f"I can see {SECRET}"}
    assert server_mod.public_message(thought)["reasoning"] == "" and thought["reasoning"]
    plain_reply = {"id": "m2", "role": "assistant", "content": "x", "reasoning": "fine", "steps": [SEARCH_STEP]}
    assert server_mod.public_message(plain_reply)["reasoning"] == "fine"
    screened: set[str] = set()
    early = {"type": "delta", "messageId": "m1", "content": "", "reasoning": "Let me look first."}
    assert server_mod.public_event(early, screened) is early  # nothing seen yet
    server_mod.public_event({"type": "step", "messageId": "m1", "step": CLICK_STEP}, screened)
    late = {"type": "delta", "messageId": "m1", "content": "", "reasoning": f"I can see {SECRET}"}
    assert server_mod.public_event(late, screened) == {**late, "reasoning": ""} and late["reasoning"]
    other = {"type": "delta", "messageId": "m9", "content": "", "reasoning": "another reply"}
    assert server_mod.public_event(other, screened) is other
    fresh: set[str] = set()  # a stream opened in the middle of a run: the snapshot says so
    server_mod.public_event({"type": "snapshot", "messageId": "m1", "message": thought}, fresh)
    assert server_mod.public_event(late, fresh)["reasoning"] == ""
    # Odd shapes pass through; they are the backend's to clean.
    for odd in (None, "x", [], {"messages": "x"}, {"messages": [None, {"steps": "x"}, {"steps": [None, 3]}]}):
        assert server_mod.public_chat(odd) == odd
    assert server_mod.public_status({"app": {}}) == {"app": {}}
    # The PC's own keys (the chats switched on, the Settings lines) stay on the PC.
    pc = {"screen": {"enabled": True, "active": False, "armed": ["c1"], "checkMessage": "This PC is ready.",
                     "test": {"message": "9 of 9 buttons hit.", "secondsPerStep": 4}}}
    assert server_mod.public_status(pc) == {"screen": {"enabled": True, "active": False}}
    assert server_mod.typed_line(5) == "Type (5 characters)" and server_mod.typed_line("x") == "Type (0 characters)"


def copy_of(value):
    return json.loads(json.dumps(value))


async def test_screenshots_and_typed_text_stay_on_the_pc_in_chats_and_events(client, backend):
    token, _ = await paired(client)
    backend._settings["screenControl"] = True
    backend.hold_generation()
    chat = await new_chat(client, tools={"screen": True})
    r = await client.post(f"/api/chats/{chat['id']}/send", json={"content": "Open Notepad"}, headers=local(client))
    assistant_id = (await r.json())["assistantId"]
    backend._chats[chat["id"]]["messages"][-1]["steps"] = copy_of(ALL_STEPS[:1])
    readers = {}
    for who, headers in (("pc", local(client)), ("device", bearer(token))):
        resp = await client.get(f"/api/chats/{chat['id']}/stream", headers=headers)
        readers[who] = (resp, SSE(resp))
    try:
        snaps = {who: SSE.data(await sse.event()) for who, (_, sse) in readers.items()}
        assert snaps["pc"]["message"]["steps"] == [CLICK_STEP]
        assert snaps["device"]["message"]["steps"] == [{k: v for k, v in CLICK_STEP.items() if k != "shot"}]
        backend._chats[chat["id"]]["messages"][-1]["steps"] = copy_of(ALL_STEPS)
        for step in ALL_STEPS[1:]:
            backend.emit(chat["id"], {"type": "step", "messageId": assistant_id, "step": copy_of(step)})
        events = {who: [SSE.data(await sse.event()) for _ in ALL_STEPS[1:]] for who, (_, sse) in readers.items()}
        assert [e["step"] for e in events["pc"]] == ALL_STEPS[1:]
        assert all(e["type"] == "step" and e["messageId"] == assistant_id for e in events["device"])
        assert_public_steps([snaps["device"]["message"]["steps"][0], *(e["step"] for e in events["device"])])
        backend.release_generation()
        done = {}
        for who, (_, sse) in readers.items():
            while who not in done:
                event = SSE.data(await sse.event())
                if event["type"] == "done":
                    done[who] = event
        assert done["pc"]["message"]["steps"] == ALL_STEPS
        assert_public_steps(done["device"]["message"]["steps"])
    finally:
        for resp, _ in readers.values():
            resp.close()
    # The chat itself, as each reads it afterwards (GET, and the answers to PATCH and POST).
    on_pc = await (await client.get(f"/api/chats/{chat['id']}", headers=local(client))).json()
    assert on_pc["messages"][-1]["steps"] == ALL_STEPS and on_pc["tools"]["screen"] is True
    for r in (await client.get(f"/api/chats/{chat['id']}", headers=bearer(token)),
              await client.patch(f"/api/chats/{chat['id']}", json={"starred": True}, headers=bearer(token))):
        seen = await r.json()
        assert r.status == 200 and SECRET not in json.dumps(seen)
        assert_public_steps(seen["messages"][-1]["steps"])
        assert "screen" not in seen["tools"] and seen["tools"]["web"] is False
    fresh = await new_chat(client, headers=bearer(token))
    assert "screen" not in fresh["tools"]


async def test_the_question_on_the_bar_reaches_other_devices_without_typed_text(client, backend):
    token, _ = await paired(client)
    backend.screen.update(active=True, chatId="abcdef1234567890", action=3, state="waiting", phase="asking",
                          ask=f"Type: {SECRET}", typed=len(SECRET))
    on_pc = await (await client.get("/api/status", headers=local(client))).json()
    assert on_pc["screen"]["ask"] == f"Type: {SECRET}"
    seen = await (await client.get("/api/status", headers=bearer(token))).json()
    assert seen["screen"]["ask"] == f"Type ({len(SECRET)} characters)"
    assert (seen["screen"]["state"], seen["screen"]["action"], seen["screen"]["active"]) == ("waiting", 3, True)
    # The event stream: the first status and every later one.
    resp = await client.get("/api/events", headers=bearer(token))
    try:
        sse = SSE(resp)
        first = SSE.data(await sse.event())
        assert first["screen"]["ask"] == f"Type ({len(SECRET)} characters)"
        backend.screen.update(ask=f"Press Enter\nafter typing: {SECRET}", public={"ask": "Press Enter"})
        backend.publish()
        later = SSE.data(await sse.event())
        assert later["screen"]["ask"] == "Press Enter" and "public" not in later["screen"]
        backend.screen.pop("public")
        backend.screen.pop("typed")
        backend.publish()
        bare = SSE.data(await sse.event())
        assert bare["screen"]["ask"] == f"Press Enter\nafter typing ({len(SECRET)} characters)"
    finally:
        resp.close()
    resp = await client.get("/api/events", headers=local(client))
    try:
        assert SECRET in SSE.data(await SSE(resp).event())["screen"]["ask"]
    finally:
        resp.close()


# -- 423 while Architect controls the screen --------------------------------------------


async def test_nothing_changes_while_architect_controls_the_screen(client, classic, backend, echo):
    from architect.schema import MSG_LOCKED_DEVICE, MSG_LOCKED_PC

    token, dev = await paired(client)
    chat = await new_chat(client)
    project = await new_project(client)
    backend.locked = True
    calls = reached(backend)
    unsafe = [("POST", "/api/chats"), ("PATCH", f"/api/chats/{chat['id']}"), ("DELETE", f"/api/chats/{chat['id']}"),
              ("POST", f"/api/chats/{chat['id']}/send"), ("POST", f"/api/chats/{chat['id']}/regenerate"),
              ("PUT", "/api/settings"), ("POST", "/api/models/select"), ("POST", "/api/models/unload"),
              ("POST", "/api/models/settings"), ("POST", "/api/models/download"), ("DELETE", "/api/models?id=x"),
              ("POST", "/api/devices/pair-code"), ("PATCH", f"/api/devices?id={dev['id']}"),
              ("DELETE", f"/api/devices?id={dev['id']}"), ("POST", "/api/remote"), ("POST", "/api/engine/install"),
              ("POST", "/api/server/restart"), ("POST", "/api/projects"), ("PATCH", f"/api/projects/{project['id']}"),
              ("DELETE", f"/api/projects/{project['id']}"), ("POST", f"/api/projects/{project['id']}/files"),
              ("POST", "/api/web/test"), ("POST", "/api/screen/check"), ("POST", "/api/screen/test"),
              ("DELETE", "/api/screen/shots"), ("POST", "/api/diagnose"), ("POST", "/api/nothing-here"),
              ("POST", "/v1/chat/completions"), ("POST", "/v1/embeddings"), ("DELETE", "/v1/anything")]
    for method, path in unsafe:
        for headers, sentence in ((pc(client), MSG_LOCKED_PC), (bearer(token, **JSON_TYPE), MSG_LOCKED_DEVICE)):
            r = await client.request(method, path, data=b'{"content": "x", "model": "m"}', headers=headers)
            assert r.status == 423, (method, path)
            assert (await r.json())["error"] == sentence
    assert MSG_LOCKED_PC == "Architect is controlling the screen right now. Stop it first (press Esc), then try again."
    assert MSG_LOCKED_DEVICE == ("Architect is controlling the PC right now. Stop it (here, or with Esc on the PC), "
                                 "then try again.")
    assert set(reached(backend)[len(calls):]) == {"locked_reason"}, "nothing else reached the backend"
    assert not echo.app[ECHO_REQUESTS]
    # Reading goes on, for everyone.
    for path in ("/api/status", "/api/chats", f"/api/chats/{chat['id']}", "/api/settings", "/api/projects",
                 "/api/web/status", "/v1/models", "/"):
        for headers in (local(client), bearer(token)):
            assert (await client.get(path, headers=headers)).status == 200, path
    resp = await client.get("/api/events", headers=bearer(token))
    assert resp.status == 200
    resp.close()
    # A stranger learns nothing, and a key for /v1 is told the same as everyone.
    assert (await client.post("/api/chats", json={}, headers=remote())).status == 401
    api_token, _ = await paired_while_locked(client, backend)
    r = await client.post("/v1/chat/completions", json={"model": "m"}, headers=bearer(api_token))
    assert r.status == 423 and (await r.json())["error"] == MSG_LOCKED_DEVICE
    assert (await client.post("/api/chats", json={}, headers=bearer(api_token))).status == 403
    # The classic page talks to llama-server with Architect's own key: every request there, reads too.
    for method, path in (("GET", "/"), ("GET", "/v1/models"), ("GET", "/props?model=x"), ("HEAD", "/"),
                         ("POST", "/v1/chat/completions"), ("POST", "/models/load"), ("DELETE", "/slots/0")):
        r = await classic.request(method, path, headers={"Origin": origin(classic), **JSON_TYPE},
                                  data=None if method in ("GET", "HEAD") else b"{}")
        assert r.status == 423, (method, path)
        if method != "HEAD":
            assert (await r.json())["error"] == MSG_LOCKED_PC
    assert (await classic.get("/", headers={"Authorization": f"Bearer {api_token}"})).status == 401
    assert not echo.app[ECHO_REQUESTS] or all(q["path"] in ("/v1/models",) for q in echo.app[ECHO_REQUESTS])
    # The four that always answer: stopping a reply, pairing, signing out, and stopping the run.
    r = await client.post(f"/api/chats/{chat['id']}/stop", json={}, headers=bearer(token))
    assert r.status == 200 and backend.called("stop_generation")
    r = await client.post("/api/pair", json={"code": "WRONG-CODE"}, headers=remote("100.99.99.99"))
    assert r.status == 400  # an ordinary wrong code, not 423
    other, _ = await paired_while_locked(client, backend, kind="app")
    assert (await client.post("/api/logout", json={}, headers=bearer(other))).status == 200
    assert (await client.get("/api/status", headers=bearer(other))).status == 401
    r = await client.post("/api/screen/stop", json={}, headers=bearer(token))
    assert r.status == 200 and await r.json() == {"ok": True} and backend.called("stop_screen")
    # ... which ends it.
    assert (await client.post("/api/chats", json={}, headers=bearer(token))).status == 200
    assert (await classic.get("/")).status == 200


async def paired_while_locked(c: TestClient, backend: FakeBackend, kind: str = "api") -> tuple[str, dict]:
    """A code can't be made during a run (423), but one made before still pairs."""
    backend.locked = False
    r = await c.post("/api/devices/pair-code", json={"kind": kind}, headers=local(c))
    code = (await r.json())["code"]
    backend.locked = True
    r = await pair(c, code, kind=kind, name="Editor", ip="100.77.77.77")
    assert r.status == 200, await r.text()
    body = await r.json()
    return body["token"], body["device"]


# -- the click on the PC that guarded actions wait for ---------------------------


async def test_guarded_actions_wait_for_a_yes_on_the_pc(client, backend):
    backend._settings["screenControl"] = True
    backend.native_answer = False
    codes = get_auth(client.server.app).codes
    settings = backend.settings()

    async def refused(r: aiohttp.ClientResponse, what: str) -> None:
        assert r.status == 403, await r.text()
        assert (await r.json())["error"] == "Not confirmed on the PC."
        assert backend.called("confirm_native")[-1] == (what,)

    await refused(await client.post("/api/devices/pair-code", json={}, headers=local(client)), "pair-code")
    await refused(await client.post("/api/devices/pair-code", json={"kind": "app"}, headers=local(client)), "pair-code")
    await refused(await client.post("/api/devices/pair-code", json={"kind": "api"}, headers=local(client)), "api-key")
    assert len(codes) == 0, "no code was made"
    await refused(await client.post("/api/remote", json={"mode": "lan"}, headers=local(client)), "remote")
    await refused(await client.post("/api/remote", json={"mode": "tailscale", "resolve": "keep-both"},
                                    headers=local(client)), "remote")
    await refused(await client.post("/api/remote", json={"mode": "tailscale", "resolve": "replace",
                                                         "target": "http://127.0.0.1:3000"},
                                    headers=local(client)), "remote")
    assert not backend.called("set_remote_mode") and not backend.called("resolve_remote")
    for key, value, what in (("remoteMode", "lan", "remote"), ("requireLoginOnPC", True, "requireLoginOnPC"),
                             ("searxngUrl", "http://192.168.1.5:8080", "searxngUrl")):
        await refused(await client.put("/api/settings", json={**settings, key: value}, headers=local(client)), what)
        await refused(await client.put("/api/settings", json={key: value}, headers=local(client)), what)
    assert not backend.called("update_settings")
    asked = len(backend.called("confirm_native"))

    # With a Yes, each is carried out (and one request asks once per guarded thing it changes).
    backend.native_answer = True
    assert (await client.post("/api/devices/pair-code", json={}, headers=local(client))).status == 200
    assert len(codes) == 1
    r = await client.put("/api/settings", json={**settings, "searxngUrl": "http://192.168.1.5:8080",
                                                "requireLoginOnPC": False, "userName": "Neo"}, headers=local(client))
    assert r.status == 200 and (await r.json())["searxngUrl"] == "http://192.168.1.5:8080"
    assert backend.called("confirm_native")[asked:] == [("pair-code",), ("searxngUrl",)]
    r = await client.post("/api/remote", json={"mode": "lan"}, headers=local(client))
    assert r.status == 200 and backend.called("confirm_native")[-1] == ("remote",)


async def test_no_question_for_what_is_not_allowed_wrong_or_unchanged(client, backend):
    token, _ = await paired(client)
    backend._settings["screenControl"] = True
    backend.native_answer = False
    asked_before = len(backend.called("confirm_native"))
    settings = backend.settings()
    # A caller that may not do the thing never causes a question.
    for r in (await client.post("/api/devices/pair-code", json={}, headers=bearer(token)),
              await client.post("/api/remote", json={"mode": "lan"}, headers=bearer(token)),
              await client.post("/api/remote", json={"mode": "tailscale", "resolve": "keep-both"},
                                headers=bearer(token)),
              await client.put("/api/settings", json={"searxngUrl": "http://192.168.1.5"}, headers=bearer(token)),
              await client.put("/api/settings", json={"requireLoginOnPC": True}, headers=bearer(token)),
              await client.put("/api/settings", json={"remoteMode": "lan"}, headers=bearer(token))):
        assert r.status == 403 and "PC itself" in (await r.json())["error"]
    assert (await client.post("/api/devices/pair-code", json={}, headers=remote())).status == 401
    # Nor does a request that is wrong anyway.
    assert (await client.post("/api/devices/pair-code", json={"kind": "robot"}, headers=local(client))).status == 400
    assert (await client.post("/api/remote", json={"mode": "everywhere"}, headers=local(client))).status == 400
    assert (await client.post("/api/remote", json={"mode": "lan", "resolve": "replace"},
                              headers=local(client))).status == 400
    for bad in ("ftp://192.168.1.5", "http://user:pw@192.168.1.5", "search me", 5, "http://" + "a" * 300 + ".example"):
        r = await client.put("/api/settings", json={"searxngUrl": bad}, headers=local(client))
        assert r.status == 200 and (await r.json())["searxngUrl"] == "", bad  # the fake backend drops it
    await client.put("/api/settings", json={"requireLoginOnPC": "yes", "remoteMode": "moon"}, headers=local(client))
    # Nor one that changes nothing guarded: the same values sent back, other settings, the same mode.
    r = await client.put("/api/settings", json={**settings, "userName": "Neo", "webSearch": False},
                         headers=local(client))
    assert r.status == 200 and (await r.json())["webSearch"] is False
    r = await client.put("/api/settings", json={"searxngUrl": "", "remoteMode": "off", "requireLoginOnPC": False},
                         headers=local(client))
    assert r.status == 200
    assert (await client.post("/api/remote", json={"mode": "off"}, headers=local(client))).status == 200
    assert (await client.post("/api/remote", json={"mode": "off"}, headers=bearer(token))).status == 200
    assert len(backend.called("confirm_native")) == asked_before
    # A page that loaded older settings sends them all back: what it did not change is not asked about.
    r = await client.put("/api/settings", json={**settings, "userName": "Trinity"}, headers=local(client))
    assert r.status == 200 and len(backend.called("confirm_native")) == asked_before
    # A revision the gateway never handed out is not taken on trust: the question comes first.
    r = await client.put("/api/settings", json={"revision": 5, "searxngUrl": "http://192.168.1.5"},
                         headers=local(client))
    assert r.status == 403 and backend.called("confirm_native")[-1] == ("searxngUrl",)
    backend.native_answer = True
    r = await client.put("/api/settings", json={"revision": 5, "searxngUrl": "http://192.168.1.5"},
                         headers=local(client))
    assert r.status == 409  # ... and then the backend's own "reload the page"


async def test_guarded_actions_pass_at_once_while_screen_control_is_off(client, backend):
    backend.native_answer = False  # nobody is asked: the backend answers True by itself
    assert (await client.post("/api/devices/pair-code", json={}, headers=local(client))).status == 200
    assert (await client.post("/api/remote", json={"mode": "lan"}, headers=local(client))).status == 200
    r = await client.put("/api/settings", json={"searxngUrl": "http://192.168.1.5:8080"}, headers=local(client))
    assert r.status == 200 and (await r.json())["searxngUrl"] == "http://192.168.1.5:8080"


# -- projects ---------------------------------------------------------------------------


async def test_projects_from_the_pc_and_from_a_paired_device(client, backend, tmp_path):
    backend.files_dir = tmp_path / "project-files"
    token, dev = await paired(client)
    for headers, who in ((local(client), "pc"), (bearer(token), dev["id"])):
        project = await new_project(client, headers, description="Quotes", instructions="Answer in German.")
        pid = project["id"]
        assert (project["name"], project["instructionsBy"], project["files"]) == ("Roof", who, [])
        assert backend.called("create_project")[-1] == ("Roof", "Quotes", "Answer in German.")
        assert backend.said("create_project")[-1] == {"by": who}
        listed = await (await client.get("/api/projects", headers=headers)).json()
        assert listed[0]["id"] == pid and listed[0]["files"] == 0 and listed[0]["chats"] == 0
        r = await client.patch(f"/api/projects/{pid}", json={"name": "Roof 2", "starred": True}, headers=headers)
        assert r.status == 200 and (await r.json())["starred"] is True
        assert backend.said("update_project")[-1] == {"name": "Roof 2", "description": None, "instructions": None,
                                                      "starred": True, "by": who}
        added = await new_file(client, pid, "Offer roof.txt", b"The roof costs 12,000.", headers)
        assert (added["name"], added["addedBy"], added["status"]) == ("Offer roof.txt", who, "processing")
        assert backend.called("add_project_file")[-1] == (pid, "Offer roof.txt", b"The roof costs 12,000.")
        assert backend.said("add_project_file")[-1] == {"added_by": who}
        assert backend.called("check_project_upload")[-1][0] == pid
        opened = await (await client.get(f"/api/projects/{pid}", headers=headers)).json()
        assert [f["id"] for f in opened["files"]] == [added["id"]] and opened["knowledge"]["mode"] == "full"
        files = f"/api/projects/{pid}/files/{added['id']}"
        text = await (await client.get(f"{files}/text", headers=headers)).json()
        assert text == {"text": "The roof costs 12,000.", "offset": 0, "total": 22}
        assert backend.called("project_file_text")[-1] == (pid, added["id"], 0, 20_000)
        r = await client.get(f"{files}/download", headers=headers)
        assert r.status == 200 and await r.read() == b"The roof costs 12,000."
        r = await client.delete(files, headers={**headers, **JSON_TYPE})
        assert r.status == 200 and await r.json() == {"ok": True}
        assert backend.said("delete_project_file")[-1] == {"by": who}
        assert (await client.get(f"{files}/text", headers=headers)).status == 404
        chat = await new_chat(client, headers, projectId=pid)
        r = await client.delete(f"/api/projects/{pid}?chats=delete", headers={**headers, **JSON_TYPE})
        assert r.status == 200 and await r.json() == {"ok": True}
        assert backend.said("delete_project")[-1] == {"delete_chats": True, "by": who}
        assert (await client.get(f"/api/chats/{chat['id']}", headers=headers)).status == 404
        r = await client.get(f"/api/projects/{pid}", headers=headers)
        assert r.status == 404 and (await r.json())["error"] == "That project doesn't exist any more."
    # The default keeps the chats.
    project = await new_project(client)
    chat = await new_chat(client, projectId=project["id"])
    for query in ("", "?chats=keep"):
        if query:
            project = await new_project(client)
        r = await client.delete(f"/api/projects/{project['id']}{query}", headers=pc(client))
        assert r.status == 200 and backend.said("delete_project")[-1] == {"delete_chats": False, "by": "pc"}
    assert "projectId" not in await (await client.get(f"/api/chats/{chat['id']}", headers=local(client))).json()


async def test_project_requests_are_checked_before_the_backend_sees_them(client, backend):
    project = await new_project(client)
    pid = project["id"]
    added = await new_file(client, pid)
    calls = reached(backend)
    for body in ({}, {"name": ""}, {"name": "   "}, {"name": 5}, {"name": "x" * 201},
                 {"name": "Roof", "description": "x" * 2001}, {"name": "Roof", "instructions": 5},
                 {"name": "Roof", "instructions": "x" * 200_001}):
        r = await client.post("/api/projects", json=body, headers=local(client))
        assert r.status == 400, body
    r = await client.post("/api/projects", json={"name": " "}, headers=local(client))
    assert (await r.json())["error"] == "Give the project a name."
    for body in ({"name": " "}, {"name": 5}, {"starred": "yes"}, {"description": ["x"]}, {"name": "x" * 201}):
        assert (await client.patch(f"/api/projects/{pid}", json=body, headers=local(client))).status == 400, body
    assert (await client.delete(f"/api/projects/{pid}?chats=maybe", headers=pc(client))).status == 400
    # Ids are checked with the chat-id pattern before they go anywhere.
    for bad in ("ABCDEF12", "abc", "a" * 33, "..%2F..%2Fconfig", "abcdef12.json", "abcdef12%00"):
        for method, path in (("GET", f"/api/projects/{bad}"), ("PATCH", f"/api/projects/{bad}"),
                             ("DELETE", f"/api/projects/{bad}"), ("POST", f"/api/projects/{bad}/files"),
                             ("GET", f"/api/projects/{bad}/files/{added['id']}/text"),
                             ("GET", f"/api/projects/{bad}/files/{added['id']}/download"),
                             ("DELETE", f"/api/projects/{bad}/files/{added['id']}")):
            r = await raw_path(client, method, path, data=b'{"name": "x", "data": "eA=="}', headers=pc(client))
            assert r.status == 404, (method, path)
            assert (await r.json())["error"] == "That project doesn't exist any more."
        for method, path in (("GET", f"/api/projects/{pid}/files/{bad}/text"),
                             ("GET", f"/api/projects/{pid}/files/{bad}/download"),
                             ("DELETE", f"/api/projects/{pid}/files/{bad}")):
            r = await raw_path(client, method, path, headers=pc(client))
            assert r.status == 404, (method, path)
            assert (await r.json())["error"] == "That file isn't in the project any more."
    # The bounds of a text request: nothing is clamped.
    text = f"/api/projects/{pid}/files/{added['id']}/text"
    for query in ("offset=-1", "offset=x", "offset=1.5", "offset=9999999999999", "limit=0", "limit=200001",
                  "limit=-5", "limit=many", "limit=1e3"):
        assert (await client.get(f"{text}?{query}", headers=local(client))).status == 400, query
    assert reached(backend) == calls, "nothing reached the backend"
    for query, args in (("", (0, 20_000)), ("offset=6&limit=4", (6, 4)), ("limit=200000", (0, 200_000)),
                        ("offset=5000", (5000, 20_000)), ("offset=&limit=", (0, 20_000))):
        r = await client.get(f"{text}?{query}", headers=local(client))
        assert r.status == 200 and backend.called("project_file_text")[-1] == (pid, added["id"], *args)
    r = await client.get(f"{text}?offset=6&limit=4", headers=local(client))
    assert await r.json() == {"text": "roof", "offset": 6, "total": 11}
    # A project or file the backend no longer has.
    assert (await client.get("/api/projects/abcdef1234567890", headers=local(client))).status == 404
    r = await client.get(f"/api/projects/{pid}/files/abcdef123456/download", headers=local(client))
    assert r.status == 404 and (await r.json())["error"] == "That file isn't in the project any more."
    backend.failures["create_project"] = UserError("You can have up to 200 projects.", 409)
    r = await client.post("/api/projects", json={"name": "One more"}, headers=local(client))
    assert r.status == 409 and (await r.json())["error"] == "You can have up to 200 projects."


async def raw_path(c: TestClient, method: str, path: str, **kwargs) -> aiohttp.ClientResponse:
    """A request whose path is sent exactly as written (no ``..`` or ``%2F`` tidied away)."""
    from yarl import URL

    return await c.session.request(method, URL(f"http://127.0.0.1:{c.port}{path}", encoded=True), **kwargs)


async def test_a_download_is_always_a_download(client, backend, tmp_path):
    backend.files_dir = tmp_path / "project-files"
    token, _ = await paired(client)
    project = await new_project(client)
    page = b"<!doctype html><script>fetch('/api/chats')</script>"
    added = await new_file(client, project["id"], "page.html", page)
    path = f"/api/projects/{project['id']}/files/{added['id']}/download"
    for name, fallback, star in (
            ("page.html", "page.html", "page.html"),
            ('evil"; filename="x.exe\r\nSet-Cookie: a=1', "evil__ filename=_x.exeSet-Cookie_ a=1",
             "evil%22%3B%20filename%3D%22x.exeSet-Cookie%3A%20a%3D1"),
            ("..\\..\\Dach/Angebot für Müller.pdf", "_.._Dach_Angebot f_r M_ller.pdf",
             "_.._Dach_Angebot%20f%C3%BCr%20M%C3%BCller.pdf"),
            ("報告書.html", "___.html", "%E5%A0%B1%E5%91%8A%E6%9B%B8.html"),
            ("", "file", "file"), (None, "file", "file"), ("\x00\x1f", "file", "file"), ("...", "file", "file")):
        backend._files[project["id"]][added["id"]]["name"] = name
        for headers in (local(client), bearer(token)):
            r = await client.get(path, headers=headers)
            assert r.status == 200 and await r.read() == page, name
            assert r.headers["Content-Type"] == "application/octet-stream"
            assert r.headers["Content-Disposition"] == f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{star}"
            assert r.headers["Content-Security-Policy"] == "sandbox"
            assert r.headers["X-Content-Type-Options"] == "nosniff"
            assert r.headers["Cache-Control"] == "no-store" and "Set-Cookie" not in r.headers
    for name in ('a"b', "a\\b", "a/b", "a\rb\nc", "a;b", "ü"):
        disposition = server_mod.download_headers(name)["Content-Disposition"]
        inner = disposition[len('attachment; filename="'):disposition.index('"; filename*=')]
        assert not re.search(r'["\\/\r\n;]|[^ -~]', inner), name
        assert re.fullmatch(r"[A-Za-z0-9._~%-]+", disposition.split("filename*=UTF-8''")[1]), name
    # Every other answer keeps Architect's own policy.
    r = await client.get("/api/projects", headers=local(client))
    assert r.headers["Content-Security-Policy"].startswith("default-src 'self'")
    # The file is gone from the disk: a plain 404, not an error page.
    (backend.files_dir / project["id"] / added["id"]).unlink()
    r = await client.get(path, headers=local(client))
    assert r.status == 404 and (await r.json())["error"] == "That file isn't in the project any more."
    assert r.headers["Content-Security-Policy"].startswith("default-src 'self'")


async def test_upload_checks_come_before_the_body(client, backend, tmp_path, monkeypatch):
    backend.files_dir = tmp_path / "project-files"
    token, _ = await paired(client)
    project = await new_project(client)
    path = f"/api/projects/{project['id']}/files"
    body = json.dumps({"name": "notes.txt", "data": b64(b"x" * 3000)}).encode()

    # 1. The announced size. No Content-Length: 411.
    async def pieces():
        yield body

    r = await client.post(path, data=pieces(), headers=pc(client))
    assert r.status == 411 and (await r.json())["error"] == "Architect couldn't tell how large the file is. Try again."
    # Over 28 MiB: 413 from the header alone (not one byte of the body is sent here).
    assert server_mod.MAX_UPLOAD_BODY == 28 * 1024 * 1024
    for length in (server_mod.MAX_UPLOAD_BODY + 1, 10**12):
        req = await RawRequest(client, "POST", path, length=length).start()
        status, answer = await req.answer()
        assert status == 413 and answer["error"] == "This file is larger than 20 MB."
    assert not backend.called("check_project_upload")

    # 2. One upload at a time for the whole PC, and the lock is taken before the body is read:
    # the first upload has sent its headers only, and the second is already turned away.
    first = await RawRequest(client, "POST", path, length=len(body)).start(body[:10])
    for _ in range(200):
        if backend.called("check_project_upload"):
            break
        await asyncio.sleep(0.01)
    assert backend.called("check_project_upload") == [(project["id"], len(body) * 3 // 4)]
    other = await new_project(client, name="Other")
    for headers in (local(client), bearer(token)):
        r = await client.post(f"/api/projects/{other['id']}/files", json={"name": "b.txt", "data": b64(b"y")},
                              headers=headers)
        assert r.status == 409
        assert (await r.json())["error"] == "Another file is being uploaded. Try again in a moment."
    assert len(backend.called("check_project_upload")) == 1 and not backend.called("add_project_file")
    await first.send(body[10:])
    status, answer = await first.answer()
    assert status == 201 and answer["name"] == "notes.txt" and answer["sizeBytes"] == 3000
    await new_file(client, other["id"], "b.txt", b"y", bearer(token))  # the lock is free again

    # 3. The backend's own limits, still before the body: no room (507), a full project (409), gone (404).
    backend.upload_room = 100
    req = await RawRequest(client, "POST", path, length=len(body)).start()
    status, answer = await req.answer()
    assert status == 507 and "2 GB" in answer["error"]
    backend.upload_room = 2 * 1024**3
    backend.failures["check_project_upload"] = UserError("A project can hold up to 50 files. Remove one first.", 409)
    req = await RawRequest(client, "POST", path, length=len(body)).start()
    assert (await req.answer())[0] == 409
    del backend.failures["check_project_upload"]
    req = await RawRequest(client, "POST", "/api/projects/abcdef1234567890/files", length=len(body)).start()
    status, answer = await req.answer()
    assert status == 404 and answer["error"] == "That project doesn't exist any more."
    assert len(backend.called("add_project_file")) == 2
    # A file can be at most 20 MB, however large the body says it is.
    checks = len(backend.called("check_project_upload"))
    req = await RawRequest(client, "POST", path, length=server_mod.MAX_UPLOAD_BODY).start()
    for _ in range(200):
        if len(backend.called("check_project_upload")) > checks:
            break
        await asyncio.sleep(0.01)
    assert backend.called("check_project_upload")[-1] == (project["id"], 20 * 1024 * 1024)
    req.writer.close()  # the upload is given up: the lock must come free
    for _ in range(200):
        r = await client.post(path, json={"name": "c.txt", "data": b64(b"z")}, headers=local(client))
        if r.status != 409:
            break
        await asyncio.sleep(0.01)
    assert r.status == 201

    # 4. Only then the body itself.
    adds = len(backend.called("add_project_file"))
    for bad in ({}, {"name": "a.txt"}, {"data": "eA=="}, {"name": "", "data": "eA=="}, {"name": 5, "data": "eA=="},
                {"name": "  ", "data": "eA=="}, {"name": "x" * 1001, "data": "eA=="}, {"name": "a.txt", "data": 5},
                {"name": "a.txt", "data": "not base64!"}, {"name": "a.txt", "data": "eA"},
                {"name": "a.txt", "data": "data:text/plain;base64,eA=="}, {"name": "a.txt", "data": ""}):
        r = await client.post(path, json=bad, headers=local(client))
        assert r.status == 400, bad
    r = await client.post(path, data=b"[1, 2]", headers=pc(client))
    assert r.status == 400
    r = await client.post(path, data=b'{"name": "a.txt", "data": "eA=="}', headers=local(client))
    assert r.status == 415  # not sent as JSON
    monkeypatch.setattr(server_mod, "MAX_PROJECT_FILE_BYTES", 1000)
    r = await client.post(path, json={"name": "big.txt", "data": b64(b"x" * 1001)}, headers=local(client))
    assert r.status == 413 and (await r.json())["error"] == "This file is larger than 20 MB."
    r = await client.post(path, json={"name": "fits.txt", "data": b64(b"x" * 1000)}, headers=local(client))
    assert r.status == 201
    assert len(backend.called("add_project_file")) == adds + 1
    # A body that stops arriving does not hold the lock for ever.
    monkeypatch.setattr(server_mod, "UPLOAD_SECONDS", 0.05)
    req = await RawRequest(client, "POST", path, length=len(body)).start(body[:10])
    status, answer = await req.answer()
    assert status == 408 and answer["error"] == "The upload took too long. Try again."
    assert (await client.post(path, json={"name": "d.txt", "data": b64(b"z")}, headers=local(client))).status == 201


# -- web search ----------------------------------------------------------------------------


async def test_web_status_is_for_everyone_and_the_test_for_the_pc(client, backend):
    token, _ = await paired(client)
    for headers in (local(client), bearer(token)):
        r = await client.get("/api/web/status", headers=headers)
        body = await r.json()
        assert r.status == 200 and body["enabled"] is True and body["providers"][0]["id"] == "duckduckgo"
        assert "offline" not in body
    r = await client.post("/api/web/test", json={}, headers=local(client))
    assert r.status == 200 and (await r.json())["offline"] is False
    r = await client.post("/api/web/test", json={}, headers=bearer(token))
    assert r.status == 403 and (await r.json())["error"] == "Web search can only be tested on the PC itself."
    assert len(backend.called("web_test")) == 1


# -- screen control and the test report -------------------------------------------------------


async def test_screen_routes_are_for_the_pc_except_stop(client, backend, tmp_path):
    token, _ = await paired(client)
    backend.shots_dir = tmp_path / "screens"
    pc_only = (("POST", "/api/screen/check", "screen_check"), ("POST", "/api/screen/test", "screen_test"),
               ("DELETE", "/api/screen/shots", "delete_screenshots"), ("POST", "/api/diagnose", "diagnose"))
    for method, path, name in pc_only:
        r = await client.request(method, path, data=b"{}", headers=bearer(token, **JSON_TYPE))
        assert r.status == 403 and "PC itself" in (await r.json())["error"], path
        assert not backend.called(name)
        r = await client.request(method, path, data=b"{}", headers=pc(client))
        assert r.status == 200, path
        assert len(backend.called(name)) == 1
    r = await client.post("/api/screen/check", json={}, headers=local(client))
    assert set(await r.json()) == {"ok", "problems", "message", "scaling", "at"}
    r = await client.post("/api/screen/test", json={}, headers=local(client))
    assert (await r.json())["verdict"] == "pass"
    r = await client.post("/api/diagnose", json={}, headers=local(client))
    assert (await r.json())["message"].startswith("Saved to your Desktop: ")
    assert await (await client.delete("/api/screen/shots", headers=pc(client))).json() == {"ok": True}
    # Anyone who may use Architect may stop it, also when nothing runs.
    for headers in (local(client), bearer(token)):
        r = await client.post("/api/screen/stop", json={}, headers=headers)
        assert r.status == 200 and await r.json() == {"ok": True}
    assert len(backend.called("stop_screen")) == 2
    # There is no route that approves an action.
    for path in ("/api/screen/approve", "/api/screen/allow", "/api/screen/confirm", "/api/screen/answer",
                 "/api/screen"):
        assert (await client.post(path, json={"allow": True}, headers=local(client))).status == 404, path


async def test_screenshots_are_served_to_architects_own_page_on_the_pc_only(client, backend, tmp_path, echo):
    token, _ = await paired(client)
    chat = await new_chat(client)
    cid, run = chat["id"], "abcdefabcdef"
    backend.shots_dir = tmp_path / "screens"
    folder = backend.shots_dir / cid / run
    folder.mkdir(parents=True)
    (folder / "001.jpg").write_bytes(b"\xff\xd8JPEG-ONE")
    (folder / "run.jsonl").write_text('{"typed": "secret"}', encoding="utf-8")
    (backend.shots_dir / "elsewhere.jpg").write_bytes(b"\xff\xd8OTHER")
    path = f"/api/chats/{cid}/shots/{run}/1.jpg"
    page = local(client, **{"Sec-Fetch-Site": "same-origin"})
    r = await client.get(path, headers=page)
    assert r.status == 200 and await r.read() == b"\xff\xd8JPEG-ONE"
    assert r.headers["Content-Type"] == "image/jpeg" and r.headers["Cache-Control"] == "no-store"
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert backend.called("screenshot_path") == [(cid, run, 1)]
    for same in ("01.jpg", "001.jpg"):
        assert (await client.get(f"/api/chats/{cid}/shots/{run}/{same}", headers=page)).status == 200
    # A program on the PC that is handed the address (llama-server fetching a picture) sends no such
    # header; a page of another site can't send it.
    for headers in (local(client), {}, local(client, **{"Sec-Fetch-Site": "none"}),
                    local(client, **{"Sec-Fetch-Site": "same-site"}), {"Sec-Fetch-Site": "cross-site"},
                    local(client, **{"Sec-Fetch-Site": "Same-Origin, same-origin"}),
                    bearer(token, **{"Sec-Fetch-Site": "same-origin"}),
                    cookie(token, **{"Sec-Fetch-Site": "same-origin"})):
        r = await client.get(path, headers=headers)
        assert r.status == 403, headers
    r = await client.get(path, headers=bearer(token, **{"Sec-Fetch-Site": "same-origin"}))
    assert (await r.json())["error"] == "Screenshots of screen control can only be seen on the PC itself."
    assert (await client.get(path, headers=remote())).status == 401
    assert len(backend.called("screenshot_path")) == 3
    # Only that shape of address ever reaches the backend.
    asked = len(backend.called("screenshot_path"))
    for bad in (f"/api/chats/{cid}/shots/{run}/1.png", f"/api/chats/{cid}/shots/{run}/1234.jpg",
                f"/api/chats/{cid}/shots/{run}/run.jsonl", f"/api/chats/{cid}/shots/{run}/.jpg",
                f"/api/chats/{cid}/shots/{run}/1.jpg.exe", f"/api/chats/{cid}/shots/{run}/-1.jpg",
                f"/api/chats/{cid}/shots/{run}/1.JPG", f"/api/chats/{cid}/shots/{run.upper()}/1.jpg",
                f"/api/chats/{cid}/shots/{run}0/1.jpg", f"/api/chats/{cid}/shots/{run[:-1]}/1.jpg",
                f"/api/chats/{cid}/shots/{'a' * 5000}/1.jpg", f"/api/chats/{cid}/shots/{run}/{'1' * 5000}.jpg",
                f"/api/chats/{cid}/shots/..%2F..%2F{run}/1.jpg", f"/api/chats/{cid}/shots/{run}/..%2Felsewhere.jpg",
                f"/api/chats/{cid}/shots/{run}/%2e%2e%2f1.jpg", f"/api/chats/{cid}/shots/%2e%2e/elsewhere.jpg",
                f"/api/chats/{cid}/shots/../elsewhere.jpg", f"/api/chats/{cid}/shots/{run}/../../elsewhere.jpg",
                f"/api/chats/{cid}/shots/{run}/1.jpg/", f"/api/chats/{cid}/shots/{run}/1.jpg%00",
                f"/api/chats/{cid}/shots/{run}", f"/api/chats/ABC/shots/{run}/1.jpg",
                f"/api/chats/..%2F{cid}/shots/{run}/1.jpg"):
        r = await raw_path(client, "GET", bad, headers=page)
        assert r.status in (404, 400), bad
        assert b"JPEG" not in await r.read() and b"OTHER" not in await r.read(), bad
    assert len(backend.called("screenshot_path")) == asked
    # A screenshot that isn't there, and a backend that points somewhere else, whatever the reason.
    r = await client.get(f"/api/chats/{cid}/shots/{run}/2.jpg", headers=page)
    assert r.status == 404 and (await r.json())["error"] == "That screenshot isn't there any more."
    assert (await client.get(f"/api/chats/{cid}/shots/abcdefabcde0/1.jpg", headers=page)).status == 404
    for elsewhere in (backend.shots_dir / "elsewhere.jpg", folder / "run.jsonl", folder,
                      backend.shots_dir / cid / "fedcbafedcba" / "001.jpg", None, 5):
        backend.screenshot_path = lambda *a, _p=elsewhere: _p
        assert (await client.get(path, headers=page)).status == 404, elsewhere
    try:
        (folder / "009.jpg").symlink_to(backend.shots_dir / "elsewhere.jpg")
    except (OSError, NotImplementedError):
        pass  # no symlinks here (Windows without the privilege)
    else:
        backend.screenshot_path = lambda *a: folder / "009.jpg"
        assert (await client.get(f"/api/chats/{cid}/shots/{run}/9.jpg", headers=page)).status == 404
    del backend.screenshot_path
    # No HEAD, no other method.
    assert (await client.head(path, headers=page)).status in (404, 405)
    assert (await client.delete(path, headers=pc(client, **{"Sec-Fetch-Site": "same-origin"}))).status in (404, 405)


# -- auth classes of every new route ---------------------------------------------------------


async def test_every_new_route_refuses_api_keys_and_strangers(client, backend, tmp_path):
    backend.files_dir = tmp_path / "project-files"
    backend.shots_dir = tmp_path / "screens"
    project = await new_project(client)
    added = await new_file(client, project["id"])
    chat = await new_chat(client)
    api_token, _ = await paired(client, kind="api")
    calls = reached(backend)
    for method, template in NEW_ROUTES:
        path = template.format(p=project["id"], f=added["id"], c=chat["id"])
        body = None if method == "GET" else b'{"name": "x", "data": "eA=="}'
        r = await client.request(method, path, data=body, headers=bearer(api_token, **JSON_TYPE))
        assert r.status == 403, (method, path)
        assert (await r.json())["error"] == auth_mod.MSG_API_ONLY
        r = await client.request(method, path, data=body, headers=cookie(api_token, **JSON_TYPE))
        assert r.status == 403, (method, path)
        r = await client.request(method, path, data=body, headers=remote(**JSON_TYPE))
        assert r.status == 401, (method, path)
        # Another site in the PC's browser: refused like every request of that kind.
        r = await client.request(method, path, data=body, headers={"Origin": "https://evil.example", **JSON_TYPE})
        assert r.status == 403, (method, path)
    assert reached(backend) == calls, "nothing reached the backend"
    routes = {(route.method, route.resource.canonical) for route in client.server.app.router.routes()
              if route.resource is not None}
    for method, template in NEW_ROUTES:
        canonical = (template.replace("{p}", "{id}").replace("{c}", "{id}").replace("{f}", "{file}")
                     .replace("abcdefabcdef/1.jpg", "{run}/{name}"))
        assert (method, canonical) in routes, (method, canonical)


async def test_every_new_route_answers_the_pc_and_a_paired_device(client, backend, tmp_path):
    """One request per new route for the PC and for a paired device: what each may do."""
    backend.files_dir = tmp_path / "project-files"
    backend.shots_dir = tmp_path / "screens"
    token, _ = await paired(client)
    pc_only = {"/api/web/test", "/api/screen/check", "/api/screen/test", "/api/screen/shots", "/api/diagnose",
               "/api/chats/{c}/shots/abcdefabcdef/1.jpg"}
    created = {"/api/projects", "/api/projects/{p}/files"}
    for who, headers in (("pc", pc(client, **{"Sec-Fetch-Site": "same-origin"})), ("device", bearer(token, **JSON_TYPE))):
        for method, template in NEW_ROUTES:
            project = await new_project(client)
            added = await new_file(client, project["id"])
            chat = await new_chat(client)
            shot = backend.shots_dir / chat["id"] / "abcdefabcdef"
            shot.mkdir(parents=True)
            (shot / "001.jpg").write_bytes(b"\xff\xd8")
            path = template.format(p=project["id"], f=added["id"], c=chat["id"])
            body = None if method == "GET" else b'{"name": "x.txt", "data": "eA=="}'
            r = await client.request(method, path, data=body, headers=headers)
            if who == "device" and template in pc_only:
                assert r.status == 403 and "PC itself" in (await r.json())["error"], (method, path)
            else:
                assert r.status == (201 if method == "POST" and template in created else 200), (who, method, path)


# -- /v1: media addresses ----------------------------------------------------------------------


def chat_with(part: dict) -> dict:
    return {"model": "m", "messages": [{"role": "user", "content": [{"type": "text", "text": "Look"}, part]}]}


async def test_v1_refuses_media_addresses_on_this_pc_or_the_home_network(client, backend, echo):
    token, _ = await paired(client, kind="api")
    files = ("data:image/png;base64," + b64(PNG_1PX), "DATA:image/png;base64,AAAA")
    links = ("https://example.com/cat.png", "http://example.org/a/b.jpg?x=1", "https://93.184.216.34/cat.png",
             "https://sub.example.co.uk:443/x.webp")
    for url in files + links:
        for part in ({"type": "image_url", "image_url": {"url": url}}, {"type": "image_url", "image_url": url}):
            # A program on the PC may send public links; another device or an API key only files:
            # llama-server looks a name up again and follows redirects, so a public-looking link
            # (192.168.1.20.nip.io, or a redirect) could still lead it into the home network.
            r = await client.post("/v1/chat/completions", json=chat_with(part), headers=JSON_TYPE)
            assert r.status == 200, url
            r = await client.post("/v1/chat/completions", json=chat_with(part), headers=bearer(token))
            if url in files:
                assert r.status == 200, url
            else:
                assert r.status == 400 and (await r.json())["error"] == proxy_mod.MSG_MEDIA_LINK, url
    forwarded = len(echo.app[ECHO_REQUESTS])
    assert forwarded == 2 * len(files + links) + 2 * len(files)
    refused = ("http://127.0.0.1:8686/api/chats", "http://localhost:8686/api/settings", "http://127.1/x.png",
               "http://[::1]:8686/x.png", "http://0.0.0.0/x.png", "http://2130706433/x.png", "http://0x7f.1/x.png",
               "http://192.168.1.1/cam.jpg", "http://10.0.0.5/x.png", "http://172.16.3.4/x.png",
               "http://169.254.169.254/latest/meta-data", "http://100.101.102.103/x.png",
               "http://[::ffff:127.0.0.1]/x.png", "http://[fd7a:115c:a1e0::1]/x.png", "http://[fe80::1]/x.png",
               "http://my-pc/x.png", "http://nas/x.png", "http://my-pc.local/x.png", "http://router.lan/x.png",
               "http://printer.home.arpa/x.png", "https://pc.tail1234.ts.net/api/chats", "http://example.com:8686/x",
               "http://user:pw@example.com/x.png", "file:///C:/Users/Alex/secret.png", "ftp://example.com/x.png",
               "//example.com/x.png", "/api/chats", "example.com/x.png", "http://exa mple.com/x.png", "")
    for url in refused:
        for part in ({"type": "image_url", "image_url": {"url": url}}, {"type": "image_url", "image_url": url},
                     {"type": "audio_url", "audio_url": {"url": url}}, {"type": "video_url", "video_url": {"url": url}},
                     {"type": "input_image", "image_url": url}, {"type": "image", "url": url}):
            r = await client.post("/v1/chat/completions", json=chat_with(part), headers=JSON_TYPE)
            assert r.status == 400, (url, part)
            assert (await r.json())["error"] == ("Architect doesn't fetch media from this PC or your home network. "
                                                 "Send the file itself (a data: address).")
            r = await client.post("/v1/chat/completions", json=chat_with(part), headers=bearer(token))
            assert r.status == 400, (url, part)
    # The same from the PC itself (another program using the API), on other /v1 routes, and when the
    # body is not announced as JSON: llama-server would read it all the same.
    part = {"type": "image_url", "image_url": {"url": "http://127.0.0.1:8686/api/chats"}}
    for path, headers in (("/v1/chat/completions", JSON_TYPE), ("/v1/responses", bearer(token, **JSON_TYPE)),
                          ("/v1/messages", bearer(token, **JSON_TYPE)),
                          ("/v1/chat/completions", bearer(token, **{"Content-Type": "text/plain"}))):
        r = await client.post(path, data=json.dumps(chat_with(part)).encode(), headers=headers)
        assert r.status == 400, (path, headers)
    # A name that stands twice in one object: whichever llama-server would read, both are checked.
    hidden = ('{"model": "m", "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": '
              '{"url": "http://127.0.0.1:8686/api/chats", "url": "https://example.com/cat.png"}}]}]}',
              '{"model": "m", "messages": [{"role": "user", "content": [{"type": "image_url", '
              '"image_url": "http://192.168.1.1/x", "image_url": {"url": "https://example.com/cat.png"}}]}]}',
              '{"messages": [{"content": [{"type": "image", "url": "http://nas/x", "url": "https://example.com/c.png"}]}]}',
              '{"messages": [{"content": [{"type": "text", "type": "image", "url": "http://nas/x"}]}]}',
              '\ufeff{"messages": [{"content": [{"type": "image_url", "image_url": {"url": "http://127.0.0.1/"}}]}]}')
    for body in hidden:
        for content_type in ("application/json", "text/plain", "application/octet-stream"):
            r = await client.post("/v1/chat/completions", data=body.encode("utf-8"),
                                  headers=bearer(token, **{"Content-Type": content_type}))
            assert r.status == 400, (body, content_type)
            assert (await r.json())["error"] == proxy_mod.MSG_MEDIA_LINK
        r = await client.post("/v1/chat/completions", data=body.encode("utf-8"), headers=JSON_TYPE)  # (the PC)
        assert r.status == 400 and "home network" in (await r.json())["error"], body
    # A body that starts like JSON but can't be checked (nested deeper than Python's parser goes, or
    # broken) is refused, whatever its type says: llama-server's own parser might read it.
    deep = ('{"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": '
            '"http://127.0.0.1:8686/x"}}]}], "x": ' + "[" * 100_000 + "]" * 100_000 + "}")
    for body in (deep, '  {"messages": [', "\ufeff[1, 2"):
        for content_type in ("text/plain", "application/octet-stream"):
            r = await client.post("/v1/chat/completions", data=body.encode("utf-8"),
                                  headers=bearer(token, **{"Content-Type": content_type}))
            assert r.status == 400, (body[:40], content_type)
    assert len(echo.app[ECHO_REQUESTS]) == forwarded, "nothing refused was passed on to llama-server"
    # A body that is not JSON at all goes through as before.
    r = await client.post("/v1/audio/transcriptions", data=b"\x00\xffRIFF binary http://127.0.0.1/",
                          headers=bearer(token, **{"Content-Type": "application/octet-stream"}))
    assert r.status == 200 and len(echo.app[ECHO_REQUESTS]) == forwarded + 1
    forwarded += 1
    # Ordinary requests are untouched: text, tool definitions that mention addresses, other "url" keys.
    plain = {"model": "m", "messages": [{"role": "user", "content": "see http://127.0.0.1:8686/ and http://nas/"}],
             "tools": [{"type": "function", "function": {"name": "open", "parameters": {
                 "type": "object", "properties": {"url": {"type": "string", "default": "http://localhost"}}}}}]}
    r = await client.post("/v1/chat/completions", json=plain, headers=bearer(token))
    assert r.status == 200 and echo.app[ECHO_REQUESTS][-1]["json"]["messages"] == plain["messages"]
    assert proxy_mod.media_addresses(plain) == []
    assert proxy_mod.media_addresses({"a": [{"type": "IMAGE_URL", "url": "x"}, {"image_url": {"url": "y"}},
                                            {"Audio_URL": "z"}, {"type": ["image"], "url": "no"},
                                            {"type": "text", "url": "no"}, {"video_url": 5}]}) == ["z", "y", "x"]


# -- Architect's own page reader -------------------------------------------------------------------


async def test_architects_own_page_reader_is_refused_everywhere(client, classic, backend, echo):
    """The tools fetch pages as a program of the owner's Windows user, which the gateway trusts.
    If a page read were ever led to Architect's own ports, it must arrive as a stranger."""
    from architect import netguard

    assert netguard.FETCH_UA_MARK == "ArchitectLocalAI/" and netguard.FETCH_UA_MARK in OWN_READER_UA
    token, _ = await paired(client)
    calls = reached(backend)
    for ua in (OWN_READER_UA, "ArchitectLocalAI/2.0", "x architectlocalai/9", "curl/8 ARCHITECTLOCALAI/1"):
        for method, path in (("GET", "/api/status"), ("GET", "/api/chats"), ("GET", "/api/settings"),
                             ("GET", "/api/ping"), ("GET", "/api/auth"), ("GET", "/"), ("GET", "/assets/app.js"),
                             ("GET", "/v1/models"), ("POST", "/api/chats"), ("POST", "/v1/chat/completions"),
                             ("POST", "/api/pair"), ("PUT", "/api/settings")):
            for headers in (local(client), bearer(token)):
                r = await client.request(method, path, data=None if method == "GET" else b"{}",
                                         headers={**headers, **JSON_TYPE, "User-Agent": ua})
                assert r.status == 403, (ua, method, path)
                assert (await r.json())["error"] == "Architect's page reader can't open Architect itself."
        for method, path in (("GET", "/"), ("GET", "/v1/models"), ("GET", "/props?model=x"),
                             ("POST", "/v1/chat/completions")):
            r = await classic.request(method, path, data=None if method == "GET" else b"{}",
                                      headers={"Origin": origin(classic), **JSON_TYPE, "User-Agent": ua})
            assert r.status == 403, (ua, method, path)
    assert reached(backend) == calls and not echo.app[ECHO_REQUESTS]
    # Sent twice, the mark still counts; other programs are not affected.
    request = make_mocked_request("GET", "/api/status", headers=CIMultiDict(
        [("Host", "127.0.0.1:8686"), ("User-Agent", "Mozilla/5.0"), ("User-Agent", "ArchitectLocalAI/2.0")]))
    assert Auth.from_own_reader(request)
    for ua in ("Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Architect/2.0 CFNetwork", "ArchitectLocal AI", ""):
        r = await client.get("/api/status", headers={**local(client), "User-Agent": ua})
        assert r.status == 200, ua


# ---------------------------------------------------------------------------
# Architect 2.1: artifacts, memory, the project chat and threads
# ---------------------------------------------------------------------------

# Every route that Architect 2.1 adds: {p} a project, {c} a chat, {a} an artifact, {n} a note.
ROUTES_21 = (
    ("GET", "/api/artifacts"), ("GET", "/api/artifacts/{a}"), ("PATCH", "/api/artifacts/{a}"),
    ("POST", "/api/artifacts/{a}/versions"), ("GET", "/api/artifacts/{a}/versions/1/view"),
    ("GET", "/api/artifacts/{a}/versions/1/download"), ("DELETE", "/api/artifacts/{a}"),
    ("GET", "/api/memory"), ("GET", "/api/memory/export"), ("POST", "/api/memory/notes"),
    ("GET", "/api/memory/notes/{n}"), ("PATCH", "/api/memory/notes/{n}"), ("DELETE", "/api/memory/notes/{n}"),
    ("DELETE", "/api/memory"),
    ("GET", "/api/projects/{p}/memory"), ("GET", "/api/projects/{p}/memory/export"),
    ("POST", "/api/projects/{p}/memory/notes"), ("GET", "/api/projects/{p}/memory/notes/{n}"),
    ("PATCH", "/api/projects/{p}/memory/notes/{n}"), ("DELETE", "/api/projects/{p}/memory/notes/{n}"),
    ("DELETE", "/api/projects/{p}/memory"),
    ("POST", "/api/projects/{p}/chat"), ("POST", "/api/projects/{p}/threads"), ("POST", "/api/chats/{c}/thread"),
)
ARTIFACT_PAGE = "<!doctype html>\n<html><head><title>Roof</title></head><body><h1>Roof offers</h1></body></html>"
ROUTE_21_BODIES = {
    "/api/artifacts/{a}": {"title": "Roof offers, compared"},
    "/api/artifacts/{a}/versions": {"content": "<p>Edited by hand.</p>"},
    "/api/memory/notes": {"name": "Garden", "text": "- The apple tree is pruned in March."},
    "/api/memory/notes/{n}": {"text": "- Changed."},
    "/api/projects/{p}/memory/notes": {"name": "Garden", "text": "- The apple tree is pruned in March."},
    "/api/projects/{p}/memory/notes/{n}": {"text": "- Changed."},
    "/api/projects/{p}/chat": {},
    "/api/projects/{p}/threads": {"title": "Compare the offers", "task": "Compare the three roof offers."},
    "/api/chats/{c}/thread": {"action": "stop"},
}


def new_artifact(backend: FakeBackend, chat_id: str, title: str = "Roof offers", language: str = "html",
                 content: str = ARTIFACT_PAGE) -> dict:
    """An artifact kept the way a finished reply leaves one."""
    refs = backend.artifact_store.seal(chat_id, "m1", f"Here it is.\n\nArtifact: {title}\n```{language}\n{content}\n```\n")
    assert len(refs) == 1, refs
    return refs[0]


async def stage_21(client: TestClient, backend: FakeBackend) -> dict[str, str]:
    """A project with a thread, an artifact of that thread, and one note in each memory."""
    project = await new_project(client)
    thread = await backend.start_thread(project["id"], "Compare the offers", "Compare the three roof offers.")
    artifact = new_artifact(backend, thread["id"])
    note = backend.memory_store.save("app", None, name="Household", text="- Alex lives in a wooden house.")
    backend.memory_store.save(project["id"], None, name="Household", text="- The roof is from 1987.")
    backend.calls.clear()
    return {"p": project["id"], "c": thread["id"], "a": artifact["id"], "n": note["id"]}


def body_21(method: str, template: str) -> bytes | None:
    if method in ("GET", "DELETE"):
        return None
    return json.dumps(ROUTE_21_BODIES[template]).encode()


async def test_every_2_1_route_refuses_api_keys_and_strangers(client, backend):
    api_token, _ = await paired(client, kind="api")
    ids = await stage_21(client, backend)
    for method, template in ROUTES_21:
        path, body = template.format(**ids), body_21(method, template)
        r = await client.request(method, path, data=body, headers=bearer(api_token, **JSON_TYPE))
        assert r.status == 403, (method, path)
        assert (await r.json())["error"] == auth_mod.MSG_API_ONLY
        r = await client.request(method, path, data=body, headers=cookie(api_token, **JSON_TYPE))
        assert r.status == 403, (method, path)
        r = await client.request(method, path, data=body, headers=remote(**JSON_TYPE))
        assert r.status == 401, (method, path)
        r = await client.request(method, path, data=body, headers={"Origin": "https://evil.example", **JSON_TYPE})
        assert r.status == 403, (method, path)
    assert reached(backend) == [], "nothing reached the backend"
    routes = {(route.method, route.resource.canonical) for route in client.server.app.router.routes()
              if route.resource is not None}
    for method, template in ROUTES_21:
        canonical = (template.replace("{p}", "{id}").replace("{c}", "{id}").replace("{a}", "{id}")
                     .replace("{n}", "{note}").replace("/versions/1/", "/versions/{n}/"))
        assert (method, canonical) in routes, (method, canonical)


async def test_every_2_1_route_answers_the_pc_and_a_paired_device(client, backend):
    """Nothing of 2.1 is for the PC only: a paired phone reads and changes all of it."""
    token, _ = await paired(client)
    created = {"/api/artifacts/{a}/versions", "/api/memory/notes", "/api/projects/{p}/memory/notes",
               "/api/projects/{p}/threads"}
    for who, headers in (("pc", pc(client, **{"Sec-Fetch-Site": "same-origin"})), ("device", bearer(token, **JSON_TYPE))):
        for method, template in ROUTES_21:
            ids = await stage_21(client, backend)
            if method == "POST" and template.endswith("/notes"):
                backend.memory_store.clear("app")
                backend.memory_store.clear(ids["p"])
            r = await client.request(method, template.format(**ids), data=body_21(method, template), headers=headers)
            assert r.status == (201 if method == "POST" and template in created else 200), \
                (who, method, template, await r.text())
            assert len(reached(backend)) >= 1, (who, method, template)
            backend.memory_store.clear("app")


async def test_artifacts_are_listed_read_changed_and_deleted(client, backend):
    project = await new_project(client)
    chat = await new_chat(client, projectId=project["id"])
    other = await new_chat(client)
    ref = new_artifact(backend, chat["id"])
    new_artifact(backend, other["id"], title="Shopping list", language="markdown", content="- Nails")

    r = await client.get("/api/artifacts", headers=local(client))
    assert r.status == 200
    assert sorted(a["title"] for a in (await r.json())["artifacts"]) == ["Roof offers", "Shopping list"]
    r = await client.get(f"/api/artifacts?chat={chat['id']}", headers=local(client))
    listed = (await r.json())["artifacts"]
    assert [(a["id"], a["title"], a["kind"], a["chatId"]) for a in listed] == [(ref["id"], "Roof offers", "html", chat["id"])]
    assert "content" not in listed[0], "a list carries no contents"
    r = await client.get(f"/api/artifacts?project={project['id']}", headers=local(client))
    assert [a["id"] for a in (await r.json())["artifacts"]] == [ref["id"]]
    # With both, the chat decides.
    r = await client.get(f"/api/artifacts?chat={other['id']}&project={project['id']}", headers=local(client))
    assert [a["title"] for a in (await r.json())["artifacts"]] == ["Shopping list"]
    assert backend.call_kwargs[-1] == ("artifacts", {"chat_id": other["id"], "project_id": ""})

    r = await client.get(f"/api/artifacts/{ref['id']}", headers=local(client))
    assert r.status == 200
    got = await r.json()
    assert got["title"] == "Roof offers" and [v["n"] for v in got["history"]] == [1]
    assert got["history"][0]["content"] == ARTIFACT_PAGE

    token, device = await paired(client)
    r = await client.post(f"/api/artifacts/{ref['id']}/versions", json={"content": "<p>By hand.</p>"}, headers=bearer(token))
    assert r.status == 201, await r.text()
    got = await r.json()
    assert [v["n"] for v in got["history"]] == [1, 2]
    assert got["history"][1]["by"] == device["id"], "an edit names the device it came from"
    r = await client.post(f"/api/artifacts/{ref['id']}/versions", json={"content": "<p>On the PC.</p>"}, headers=pc(client))
    assert (await r.json())["history"][-1]["by"] == "pc"

    r = await client.patch(f"/api/artifacts/{ref['id']}", json={"title": "Roof offers, compared"}, headers=pc(client))
    assert r.status == 200 and (await r.json())["title"] == "Roof offers, compared"

    r = await client.delete(f"/api/artifacts/{ref['id']}", headers=pc(client))
    assert r.status == 200 and (await r.json()) == {"ok": True}
    r = await client.get(f"/api/artifacts/{ref['id']}", headers=local(client))
    assert r.status == 404


async def test_artifact_requests_are_checked_before_the_backend(client, backend):
    chat = await new_chat(client)
    ref = new_artifact(backend, chat["id"])
    backend.calls.clear()
    base = f"/api/artifacts/{ref['id']}"
    for method, path, body, status in (
        ("GET", "/api/artifacts/NOT-AN-ID", None, 404),
        ("GET", "/api/artifacts/..%2F..%2Fsecrets", None, 404),
        ("DELETE", "/api/artifacts/abc", None, 404),
        ("GET", "/api/artifacts?chat=../../x", None, 404),
        ("GET", "/api/artifacts?project=Roof", None, 404),
        ("GET", f"{base}/versions/0/view", None, 404),
        ("GET", f"{base}/versions/-1/download", None, 404),
        ("GET", f"{base}/versions/one/view", None, 404),
        ("GET", f"{base}/versions/1234567/view", None, 404),
        ("GET", f"{base}/versions/%D9%A1/view", None, 404),  # a digit, but not an ASCII one
        ("POST", f"{base}/versions", {"content": 5}, 400),
        ("POST", f"{base}/versions", {}, 400),
        ("POST", f"{base}/versions", ["<p>x</p>"], 400),
        ("PATCH", base, {"title": "   "}, 400),
        ("PATCH", base, {}, 400),
        ("PATCH", base, {"title": 7}, 400),
        ("PATCH", base, {"title": "x" * 501}, 400),
    ):
        r = await client.request(method, path, data=None if body is None else json.dumps(body).encode(),
                                 headers=pc(client))
        assert r.status == status, (method, path, body, await r.text())
        assert isinstance((await r.json())["error"], str)
    assert reached(backend) == [], "a request that is wrong on its face never reaches the backend"
    # What the store itself refuses comes back as the person's own mistake, in words.
    r = await client.post(f"{base}/versions", json={"content": "   "}, headers=pc(client))
    assert r.status == 400 and (await r.json())["error"] == "An artifact can't be empty."
    r = await client.get(f"{base}/versions/9/view", headers=local(client))
    assert r.status == 404
    r = await client.get("/api/artifacts/0123456789abcdef", headers=local(client))
    assert r.status == 404
    # A version too large for a request is cut off by the gateway.
    r = await client.post(f"{base}/versions", data=b'{"content": "' + b"x" * (server_mod.MAX_ARTIFACT_BODY + 10) + b'"}',
                          headers=pc(client))
    assert r.status == 413


async def test_an_artifact_preview_is_a_page_that_can_reach_nothing(client, backend):
    chat = await new_chat(client)
    ref = new_artifact(backend, chat["id"], content="<html><head></head><body><script>document.title = 1</script></body></html>")
    token, _ = await paired(client)
    for headers in (local(client), bearer(token)):
        r = await client.get(f"/api/artifacts/{ref['id']}/versions/1/view", headers=headers)
        assert r.status == 200
        assert r.headers["Content-Type"] == "text/html; charset=utf-8"
        assert r.headers["Content-Security-Policy"] == server_mod.ARTIFACT_CSP
        policy = [part.strip() for part in server_mod.ARTIFACT_CSP.split(";")]
        assert policy[0] == "sandbox allow-scripts", "scripts run, but with an origin of their own"
        assert "allow-same-origin" not in server_mod.ARTIFACT_CSP and "default-src 'none'" in policy
        assert "connect-src" not in server_mod.ARTIFACT_CSP and "frame-ancestors 'self'" in policy
        assert r.headers["X-Frame-Options"] == "SAMEORIGIN"
        assert r.headers["X-Content-Type-Options"] == "nosniff"
        assert r.headers["Cache-Control"] == "no-store"
        text = await r.text()
        assert "<script>document.title = 1</script>" in text
    # A drawing is shown in a page of its own; text has no live preview.
    svg = new_artifact(backend, chat["id"], title="Logo", language="svg", content='<svg xmlns="http://www.w3.org/2000/svg"><circle r="4"/></svg>')
    r = await client.get(f"/api/artifacts/{svg['id']}/versions/1/view", headers=local(client))
    assert r.status == 200 and "<circle" in await r.text()
    assert r.headers["Content-Security-Policy"] == server_mod.ARTIFACT_CSP
    code = new_artifact(backend, chat["id"], title="Sum", language="python", content="print(1 + 1)")
    r = await client.get(f"/api/artifacts/{code['id']}/versions/1/view", headers=local(client))
    assert r.status == 404 and (await r.json())["error"] == "This kind of artifact has no live preview."
    assert r.headers["Content-Security-Policy"] != server_mod.ARTIFACT_CSP
    # HEAD is not offered: a preview is fetched whole or not at all.
    r = await client.head(f"/api/artifacts/{ref['id']}/versions/1/view", headers=local(client))
    assert r.status in (404, 405)


async def test_an_artifact_download_is_saved_and_never_shown(client, backend):
    chat = await new_chat(client)
    ref = new_artifact(backend, chat["id"], title='Roof: "offers" <2026>/../x')
    r = await client.get(f"/api/artifacts/{ref['id']}/versions/1/download", headers=local(client))
    assert r.status == 200
    assert await r.read() == ARTIFACT_PAGE.encode()
    assert r.headers["Content-Type"] == "application/octet-stream"
    assert r.headers["Content-Security-Policy"] == "sandbox"
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    disposition = r.headers["Content-Disposition"]
    assert disposition.startswith('attachment; filename="') and ".html" in disposition
    name = disposition.split('filename="')[1].split('"')[0]
    assert not set(name) & set('<>:"/\\|?*'), name
    code = new_artifact(backend, chat["id"], title="Sum", language="python", content="print(1 + 1)")
    r = await client.get(f"/api/artifacts/{code['id']}/versions/1/download", headers=local(client))
    assert 'filename="Sum.py"' in r.headers["Content-Disposition"] and await r.text() == "print(1 + 1)"


async def test_memory_is_read_and_edited_for_the_app_and_for_a_project(client, backend):
    project = await new_project(client)
    token, _ = await paired(client)
    for scope, base in (("app", "/api/memory"), (project["id"], f"/api/projects/{project['id']}/memory")):
        r = await client.get(base, headers=local(client))
        assert r.status == 200, await r.text()
        got = await r.json()
        assert got["scope"] == scope and got["notes"] == [] and got["recent"] == []
        assert Path(got["folder"]).name, "the PC is told where the notes are kept"
        r = await client.get(base, headers=bearer(token))
        assert "folder" not in await r.json(), "another device is never told a folder of the PC"
        assert backend.calls[-1] == ("memory", (scope,)) and backend.call_kwargs[-1] == ("memory", {"from_pc": False})

        r = await client.post(f"{base}/notes", json={"name": "Household", "text": "- Alex has two cats."}, headers=pc(client))
        assert r.status == 201, await r.text()
        note = await r.json()
        assert note["name"] == "Household" and "two cats" in note["text"]
        r = await client.post(f"{base}/notes", json={"name": "household"}, headers=pc(client))
        assert r.status == 409, "one note per subject"

        r = await client.get(f"{base}/notes/{note['id']}", headers=bearer(token))
        assert r.status == 200 and (await r.json())["text"] == note["text"]
        r = await client.patch(f"{base}/notes/{note['id']}", json={"text": "- Alex has three cats."}, headers=bearer(token, **JSON_TYPE))
        assert r.status == 200 and "three cats" in (await r.json())["text"]
        assert (await r.json())["name"] == "Household", "what is not sent stays as it is"
        r = await client.patch(f"{base}/notes/{note['id']}", json={"name": "Home"}, headers=pc(client))
        assert r.status == 200 and (await r.json())["name"] == "Home" and "three cats" in (await r.json())["text"]

        r = await client.get(base, headers=local(client))
        assert [(n["id"], n["name"]) for n in (await r.json())["notes"]] == [(note["id"], "Home")]
        r = await client.get(f"{base}/export", headers=local(client))
        assert r.status == 200 and "three cats" in await r.text()
        assert r.headers["Content-Type"] == "application/octet-stream"
        assert r.headers["Content-Security-Policy"] == "sandbox"
        wanted = "Architect memory.md" if scope == "app" else "Project memory.md"
        assert f'filename="{wanted.replace(" ", "_")}"' in r.headers["Content-Disposition"] \
            or f'filename="{wanted}"' in r.headers["Content-Disposition"]

        r = await client.delete(f"{base}/notes/{note['id']}", headers=pc(client))
        assert r.status == 200
        r = await client.get(f"{base}/notes/{note['id']}", headers=local(client))
        assert r.status == 404
        await client.post(f"{base}/notes", json={"name": "A", "text": "- one"}, headers=pc(client))
        await client.post(f"{base}/notes", json={"name": "B", "text": "- two"}, headers=pc(client))
        r = await client.delete(base, headers=pc(client))
        assert r.status == 200
        assert (await (await client.get(base, headers=local(client))).json())["notes"] == []


async def test_the_two_memories_are_kept_apart(client, backend):
    first, second = await new_project(client), await new_project(client, name="Garden")
    await client.post("/api/memory/notes", json={"name": "Me", "text": "- app"}, headers=pc(client))
    await client.post(f"/api/projects/{first['id']}/memory/notes", json={"name": "Me", "text": "- first"}, headers=pc(client))
    texts = {}
    for key, base in (("app", "/api/memory"), ("first", f"/api/projects/{first['id']}/memory"),
                      ("second", f"/api/projects/{second['id']}/memory")):
        texts[key] = await (await client.get(f"{base}/export", headers=local(client))).text()
    assert "- app" in texts["app"] and "- first" not in texts["app"]
    assert "- first" in texts["first"] and "- app" not in texts["first"]
    assert "- first" not in texts["second"] and "- app" not in texts["second"]
    await client.delete(f"/api/projects/{first['id']}/memory", headers=pc(client))
    assert "- app" in await (await client.get("/api/memory/export", headers=local(client))).text()


async def test_memory_requests_are_checked_before_the_backend(client, backend):
    project = await new_project(client)
    backend.calls.clear()
    for method, path, body, status in (
        ("GET", "/api/memory/notes/..%2Fsecrets", None, 404),
        ("GET", "/api/memory/notes/UPPER", None, 404),
        ("GET", "/api/memory/notes/-dash", None, 404),
        ("GET", "/api/memory/notes/" + "a" * 49, None, 404),
        ("DELETE", "/api/memory/notes/a.md", None, 404),
        ("PATCH", "/api/memory/notes/a_b", {"text": "x"}, 404),
        ("GET", "/api/projects/NOPE/memory", None, 404),
        ("DELETE", "/api/projects/..%2F../memory", None, 404),
        ("POST", "/api/projects/NOPE/memory/notes", {"name": "x"}, 404),
        ("POST", "/api/memory/notes", {}, 400),
        ("POST", "/api/memory/notes", {"name": "  "}, 400),
        ("POST", "/api/memory/notes", {"name": 5}, 400),
        ("POST", "/api/memory/notes", {"name": "x" * 501}, 400),
        ("POST", "/api/memory/notes", {"name": "ok", "text": 5}, 400),
        ("POST", "/api/memory/notes", {"name": "ok", "text": "x" * (server_mod.MAX_NOTE_BODY + 1)}, 400),
        ("POST", f"/api/projects/{project['id']}/memory/notes", ["name"], 400),
        ("PATCH", "/api/memory/notes/household", {"text": ["x"]}, 400),
    ):
        r = await client.request(method, path, data=None if body is None else json.dumps(body).encode(),
                                 headers=pc(client))
        assert r.status == status, (method, path, body, await r.text())
    assert reached(backend) == []
    # A project or a note that does not exist is the backend's to say.
    r = await client.get("/api/projects/0123456789abcdef/memory", headers=local(client))
    assert r.status == 404
    r = await client.get("/api/memory/notes/household", headers=local(client))
    assert r.status == 404
    r = await client.patch("/api/memory/notes/household", json={"text": "x"}, headers=pc(client))
    assert r.status == 404


async def test_the_project_chat_is_made_once_and_threads_are_started_and_steered(client, backend):
    project = await new_project(client)
    token, device = await paired(client)
    r = await client.post(f"/api/projects/{project['id']}/chat", json={}, headers=pc(client))
    assert r.status == 200, await r.text()
    chat = await r.json()
    assert chat["kind"] == "project-chat" and chat["projectId"] == project["id"]
    r = await client.post(f"/api/projects/{project['id']}/chat", json={}, headers=bearer(token, **JSON_TYPE))
    assert (await r.json())["id"] == chat["id"], "a project has one chat of its own"
    assert backend.calls[-1] == ("project_chat", (project["id"],))
    assert backend.call_kwargs[-1] == ("project_chat", {"by": device["id"]})

    r = await client.post(f"/api/projects/{project['id']}/threads",
                          json={"title": "Compare the offers", "task": "Compare the three roof offers."},
                          headers=bearer(token, **JSON_TYPE))
    assert r.status == 201, await r.text()
    thread = await r.json()
    assert thread["kind"] == "thread" and thread["title"] == "Compare the offers"
    assert thread["thread"]["state"] == "queued" and thread["thread"]["task"] == "Compare the three roof offers."
    assert thread["thread"]["startedBy"] == device["id"]
    r = await client.post(f"/api/projects/{project['id']}/threads", json={"task": "List the permits."}, headers=pc(client))
    assert r.status == 201 and (await r.json())["thread"]["startedBy"] == "pc"
    assert (await r.json())["title"] == "List the permits."

    base = f"/api/chats/{thread['id']}/thread"
    r = await client.post(base, json={"action": "stop"}, headers=pc(client))
    assert r.status == 200 and (await r.json())["thread"]["state"] == "stopped"
    r = await client.post(base, json={"action": "resume"}, headers=bearer(token, **JSON_TYPE))
    assert (await r.json())["thread"]["state"] == "queued"
    r = await client.post(base, json={"action": "answer", "answer": "The cheaper one."}, headers=pc(client))
    assert r.status == 409 and (await r.json())["error"] == "This thread is not waiting for an answer."
    backend._chats[thread["id"]]["thread"].update(state="waiting", question="Which offer?", options=["A", "B"])
    r = await client.post(base, json={"action": "answer", "answer": " "}, headers=pc(client))
    assert r.status == 400
    r = await client.post(base, json={"action": "answer", "answer": "The cheaper one."}, headers=pc(client))
    assert r.status == 200, await r.text()
    assert (await r.json())["thread"]["state"] == "working" and "question" not in (await r.json())["thread"]
    assert backend.calls[-1] == ("thread_action", (thread["id"], "answer"))
    assert backend.call_kwargs[-1] == ("thread_action", {"answer": "The cheaper one.", "by": "pc"})
    r = await client.post(base, json={"action": "done"}, headers=pc(client))
    assert (await r.json())["thread"]["state"] == "done"
    # A plain chat is not a thread.
    plain = await new_chat(client)
    r = await client.post(f"/api/chats/{plain['id']}/thread", json={"action": "stop"}, headers=pc(client))
    assert r.status == 409 and (await r.json())["error"] == "That chat is not a thread."


async def test_thread_requests_are_checked_before_the_backend(client, backend):
    project = await new_project(client)
    thread = await backend.start_thread(project["id"], "", "Compare the offers.")
    backend.calls.clear()
    threads, action = f"/api/projects/{project['id']}/threads", f"/api/chats/{thread['id']}/thread"
    for method, path, body, status in (
        ("POST", "/api/projects/NOPE/chat", {}, 404),
        ("POST", "/api/projects/NOPE/threads", {"task": "x"}, 404),
        ("POST", threads, {}, 400),
        ("POST", threads, {"task": "   "}, 400),
        ("POST", threads, {"task": 5}, 400),
        ("POST", threads, {"task": "x", "title": ["y"]}, 400),
        ("POST", threads, {"task": "x", "title": "y" * 501}, 400),
        ("POST", threads, ["x"], 400),
        ("POST", "/api/chats/NOPE/thread", {"action": "stop"}, 404),
        ("POST", action, {}, 400),
        ("POST", action, {"action": "delete"}, 400),
        ("POST", action, {"action": ["stop"]}, 400),
        ("POST", action, {"action": "answer", "answer": 5}, 400),
    ):
        r = await client.request(method, path, data=json.dumps(body).encode(), headers=pc(client))
        assert r.status == status, (method, path, body, await r.text())
    assert reached(backend) == []
    r = await client.post(threads, json={"task": "x"}, headers=pc(client))
    assert r.status == 201
    r = await client.post("/api/projects/0123456789abcdef/threads", json={"task": "x"}, headers=pc(client))
    assert r.status == 404
    r = await client.post("/api/chats/0123456789abcdef/thread", json={"action": "stop"}, headers=pc(client))
    assert r.status == 404
    # Changing something from another site's page in the PC's browser is refused like everything else.
    r = await client.post(threads, json={"task": "x"}, headers={"Origin": "https://evil.example", **JSON_TYPE})
    assert r.status == 403


# -- voice typing (2.2) -------------------------------------------------------------------------


def _loud_pcm(seconds: float) -> bytes:
    import math
    import struct
    n = int(16000 * seconds)
    return b"".join(struct.pack("<h", int(8000 * math.sin(i / 8))) for i in range(n))


async def test_dictation_routes(client, backend):
    import base64
    token, device = await paired(client)
    st = await (await client.get("/api/status", headers=bearer(token))).json()
    assert "voice" in st["features"] and st["voice"]["state"] == "ready"
    r = await client.post("/api/dictation", json={}, headers=bearer(token))
    assert r.status == 201
    did = (await r.json())["id"]
    assert backend.called("dictation_open")[0][0] == device["id"]
    audio = base64.b64encode(_loud_pcm(1.0)).decode()
    r = await client.post(f"/api/dictation/{did}/audio", json={"seq": 1, "audio": audio}, headers=bearer(token))
    body = await r.json()
    assert r.status == 200 and set(body) == {"id", "text", "partial", "seconds", "language"}
    assert body["seconds"] == 1.0 and (body["text"] or body["partial"])
    # Another device (here: the PC's own page) can't add to it or end it.
    r = await client.post(f"/api/dictation/{did}/audio", json={"seq": 2, "audio": audio}, headers=pc(client))
    assert r.status == 404
    r = await client.delete(f"/api/dictation/{did}", headers=pc(client))
    assert r.status == 200 and did in backend.dictations
    # Bad pieces.
    for bad in ({"seq": 0, "audio": audio}, {"seq": True, "audio": audio}, {"seq": 2, "audio": "!!"},
                {"seq": 2, "audio": 5}, {"seq": 2, "audio": audio, "final": "yes"}, {"audio": audio}):
        r = await client.post(f"/api/dictation/{did}/audio", json=bad, headers=bearer(token))
        assert r.status == 400, bad
    for bad_id in ("nothex", "A" * 24, "0" * 23):
        r = await client.post(f"/api/dictation/{bad_id}/audio", json={"seq": 2, "audio": ""}, headers=bearer(token))
        assert r.status == 404, bad_id
    # Audio must be JSON like every other change (the CSRF rule).
    r = await client.post(f"/api/dictation/{did}/audio", data=_loud_pcm(0.1),
                          headers=bearer(token, **{"Content-Type": "audio/wav"}))
    assert r.status == 415
    r = await client.post(f"/api/dictation/{did}/audio", json={"seq": 2, "audio": audio, "final": True},
                          headers=bearer(token))
    final = await r.json()
    assert final["partial"] == "" and final["text"] and did not in backend.dictations
    r = await client.post("/api/dictation", json={}, headers=bearer(token))
    did2 = (await r.json())["id"]
    r = await client.delete(f"/api/dictation/{did2}", headers=bearer(token))
    assert r.status == 200 and did2 not in backend.dictations


async def test_dictation_body_limit(client):
    token, _ = await paired(client)
    did = (await (await client.post("/api/dictation", json={}, headers=bearer(token))).json())["id"]
    huge = "A" * 1_300_000
    r = await client.post(f"/api/dictation/{did}/audio", json={"seq": 1, "audio": huge}, headers=bearer(token))
    assert r.status == 413


async def test_voice_install_and_remove(client, backend):
    token, _ = await paired(client)
    backend.voice.update(state="missing", downloadMB=1227)
    r = await client.post("/api/dictation", json={}, headers=bearer(token))
    assert r.status == 409
    # Anyone who may use Architect may start the download (the microphone button offers it).
    r = await client.post("/api/voice/install", json={}, headers=bearer(token))
    assert r.status == 202 and len(backend.called("install_voice")) == 1
    r = await client.post("/api/voice/install/cancel", json={}, headers=bearer(token))
    assert r.status == 200
    # Removing it is for the PC only.
    r = await client.delete("/api/voice", headers=bearer(token, **JSON_TYPE), data=b"{}")
    assert r.status == 403 and not backend.called("remove_voice")
    r = await client.delete("/api/voice", headers=pc(client), data=b"{}")
    assert r.status == 200 and len(backend.called("remove_voice")) == 1


async def test_voice_device_is_a_pc_only_setting(client):
    token, _ = await paired(client)
    r = await client.put("/api/settings", json={"voiceDevice": "cpu"}, headers=bearer(token))
    assert r.status == 403
    r = await client.put("/api/settings", json={"voiceQuality": "fast", "voiceLanguage": "de"}, headers=bearer(token))
    assert r.status == 200
    r = await client.put("/api/settings", json={"voiceDevice": "cpu"}, headers=pc(client))
    assert r.status == 200 and (await r.json())["voiceDevice"] == "cpu"


# -- Architect 2.2: voice conversations (Architect's voice) and message actions ----------------------


async def test_speech_routes(client, backend):
    token, _ = await paired(client)
    st = await (await client.get("/api/status", headers=bearer(token))).json()
    assert "talk" in st["features"] and st["speech"]["state"] == "ready" and st["speech"]["voice"] == "af_heart"
    assert [v["id"] for v in st["speech"]["voices"]][0] == "af_heart"
    r = await client.post("/api/speech", json={"text": "**Hello** there, friend."}, headers=bearer(token))
    body = await r.read()
    assert r.status == 200 and r.headers["Content-Type"] == "audio/wav" and body[:4] == b"RIFF"
    assert r.headers["Cache-Control"] == "no-store"
    assert backend.spoken[-1] == {"text": "Hello there, friend.", "voice": "", "language": "", "speed": ""}
    r = await client.post("/api/speech", json={"text": "Hola", "language": "es", "voice": "bf_emma", "speed": "brisk"},
                          headers=bearer(token))
    assert r.status == 200 and backend.spoken[-1]["language"] == "es"
    for bad in ({}, {"text": ""}, {"text": "  "}, {"text": 5}, {"text": "x" * 4001}, {"text": "hi", "voice": 3},
                {"text": "hi", "speed": "x" * 41}):
        r = await client.post("/api/speech", json=bad, headers=bearer(token))
        assert r.status == 400, bad
    r = await client.post("/api/speech/warm", json={}, headers=bearer(token))
    assert r.status == 200 and backend.called("warm_speech")
    # Switched off: 409 with the sentence.
    r = await client.put("/api/settings", json={"talk": False}, headers=bearer(token))
    assert r.status == 200
    r = await client.post("/api/speech", json={"text": "Hello"}, headers=bearer(token))
    assert r.status == 409 and "switched off" in (await r.json())["error"]


async def test_speech_install_and_remove(client, backend):
    token, _ = await paired(client)
    backend.speech.update(state="missing", downloadMB=334)
    r = await client.post("/api/speech", json={"text": "Hello"}, headers=bearer(token))
    assert r.status == 409
    r = await client.post("/api/speech/install", json={"language": "es"}, headers=bearer(token))
    assert r.status == 202 and backend.called("install_speech")[0] == ("es",)
    r = await client.post("/api/speech/install", json={"language": 5}, headers=bearer(token))
    assert r.status == 400
    r = await client.post("/api/speech/install/cancel", json={}, headers=bearer(token))
    assert r.status == 200 and backend.called("cancel_speech_install")
    r = await client.delete("/api/speech", headers=bearer(token, **JSON_TYPE), data=b"{}")
    assert r.status == 403 and not backend.called("remove_speech")
    r = await client.delete("/api/speech", headers=pc(client), data=b"{}")
    assert r.status == 200 and backend.called("remove_speech")


async def test_voice_conversation_settings(client):
    token, _ = await paired(client)
    r = await client.put("/api/settings", json={"speakVoice": "bf_emma", "speakSpeed": "brisk", "talkMode": "push",
                                                "talkInterrupt": False}, headers=bearer(token))
    saved = await r.json()
    assert r.status == 200 and (saved["speakVoice"], saved["speakSpeed"], saved["talkMode"]) == ("bf_emma", "brisk", "push")
    assert saved["talkInterrupt"] is False  # (every device may change these: none is PC-only)


async def test_a_spoken_message_is_marked(client, backend):
    chat = await new_chat(client)
    r = await client.post(f"/api/chats/{chat['id']}/send", json={"content": "hi", "spoken": True}, headers=local(client))
    assert r.status == 200 and (await r.json())["message"]["spoken"] is True
    assert backend.call_kwargs[-1][1]["spoken"] is True if backend.call_kwargs[-1][0] == "send_message" else True
    r = await client.post(f"/api/chats/{chat['id']}/send", json={"content": "hi", "spoken": "yes"}, headers=local(client))
    assert r.status == 400


async def _answered(client, backend, chat_id: str) -> None:
    for _ in range(400):
        c = await (await client.get(f"/api/chats/{chat_id}", headers=local(client))).json()
        if not c["generating"]:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the reply didn't finish")


async def test_message_actions(client, backend):
    backend.word_delay = 0
    token, _ = await paired(client)
    chat = await new_chat(client)
    cid = chat["id"]
    await client.post(f"/api/chats/{cid}/send", json={"content": "One"}, headers=bearer(token))
    await _answered(client, backend, cid)
    c = await (await client.get(f"/api/chats/{cid}", headers=bearer(token))).json()
    user, reply = c["messages"]
    # Retry: the reply before stays as version 0.
    r = await client.post(f"/api/chats/{cid}/regenerate", json={"messageId": reply["id"]}, headers=bearer(token))
    assert r.status == 200 and backend.called("regenerate")[-1] == (cid,)
    await _answered(client, backend, cid)
    c = await (await client.get(f"/api/chats/{cid}", headers=bearer(token))).json()
    new_reply = c["messages"][1]
    assert (new_reply["versionCount"], new_reply["version"]) == (2, 1) and "alts" not in new_reply
    r = await client.post(f"/api/chats/{cid}/messages/{new_reply['id']}/version", json={"version": 0},
                          headers=bearer(token))
    assert r.status == 200 and (await r.json())["messages"][1]["id"] == reply["id"]
    for bad in ({"version": "0"}, {"version": True}, {"version": -1}, {}):
        r = await client.post(f"/api/chats/{cid}/messages/{reply['id']}/version", json=bad, headers=bearer(token))
        assert r.status == 400, bad
    # Edit: sends again.
    r = await client.post(f"/api/chats/{cid}/messages/{user['id']}/edit", json={"content": "One, again"},
                          headers=bearer(token))
    body = await r.json()
    assert r.status == 200 and body["message"]["content"] == "One, again" and body["assistantId"]
    assert body["message"]["versionCount"] == 2
    await _answered(client, backend, cid)
    r = await client.post(f"/api/chats/{cid}/messages/{user['id']}/edit", json={"content": 5}, headers=bearer(token))
    assert r.status == 400
    # Thumbs.
    c = await (await client.get(f"/api/chats/{cid}", headers=bearer(token))).json()
    rid = c["messages"][1]["id"]
    r = await client.put(f"/api/chats/{cid}/messages/{rid}/reaction",
                         json={"value": "down", "reasons": ["Too long"], "note": "shorter"}, headers=bearer(token))
    out = await r.json()
    assert r.status == 200 and out["message"]["reaction"]["reasons"] == ["Too long"]
    for bad in ({"value": "meh"}, {"value": "up", "reasons": "x"}, {"value": "up", "note": 3}):
        r = await client.put(f"/api/chats/{cid}/messages/{rid}/reaction", json=bad, headers=bearer(token))
        assert r.status == 400, bad
    r = await client.put(f"/api/chats/{cid}/messages/{rid}/reaction", json={"value": ""}, headers=bearer(token))
    assert r.status == 200 and "reaction" not in (await r.json())["message"]
    # Delete: the person's message goes with its reply.
    r = await client.delete(f"/api/chats/{cid}/messages/{c['messages'][0]['id']}",
                            headers=bearer(token, **JSON_TYPE), data=b"{}")
    out = await r.json()
    assert r.status == 200 and [m["content"] for m in out["messages"]][:1] == ["One"]  # (the version before)
    assert len(out["messages"]) == 2 and "versionCount" not in out["messages"][0]
    for path in (f"/api/chats/{cid}/messages/bad%20id", f"/api/chats/{cid}/messages/{'x' * 65}"):
        r = await client.delete(path, headers=bearer(token, **JSON_TYPE), data=b"{}")
        assert r.status == 404, path


# -- machines (Architect 0.2, architect.cluster) ----------------------------------------


def json_local(c: TestClient) -> dict[str, str]:
    return local(c, **{"Content-Type": "application/json"})


async def test_machines_are_changed_only_on_the_pc_and_only_it_sees_the_pairing_code(client, backend):
    """A paired phone may look at Settings → Machines, but adding, removing, switching machines on
    and off, showing a pairing code and deleting the cache are for the person at the machine; the
    code itself and this machine's addresses never leave it."""
    backend._settings["lendMachine"] = True
    token, _ = await paired(client, name="Phone")
    r = await client.post("/api/machines/pairing", headers=json_local(client))
    assert r.status == 200 and (await r.json())["pairing"] == {"open": True, "code": "123 456", "secondsLeft": 600}
    mine = await (await client.get("/api/machines", headers=local(client))).json()
    assert mine["pairing"]["code"] == "123 456" and mine["this"]["addresses"] == ["192.168.1.10"]
    theirs = await (await client.get("/api/machines", headers=bearer(token))).json()
    assert "pairing" not in theirs and theirs["this"]["addresses"] == []
    assert "123" not in json.dumps(theirs)

    m = backend.add_fake_machine()
    phone = bearer(token, **{"Content-Type": "application/json"})
    for method, path, body in (("POST", "/api/machines", {"address": "192.168.1.30", "code": "123456"}),
                               ("POST", "/api/machines/search", {}),
                               ("POST", "/api/machines/pairing", {}),
                               ("DELETE", "/api/machines/pairing", None),
                               ("DELETE", "/api/machines/cache", None),
                               ("DELETE", f"/api/machines/users/{'c' * 32}", None),
                               ("PATCH", f"/api/machines/{m['id']}", {"enabled": False}),
                               ("DELETE", f"/api/machines/{m['id']}", None)):
        r = await client.request(method, path, json=body, headers=phone)
        assert r.status == 403, (method, path)
        assert (await r.json())["error"] == server_mod.MSG_PC_ONLY_MACHINES
    for name in ("add_machine", "search_machines", "remove_machine", "set_machine_enabled", "close_machine_pairing",
                 "forget_machine_user", "clear_machine_cache"):
        assert not backend.called(name), name


async def test_adding_a_machine_needs_its_address_and_the_right_code(client, backend):
    r = await client.post("/api/machines", json={"code": "123456"}, headers=local(client))
    assert r.status == 400 and "address" in (await r.json())["error"]
    r = await client.post("/api/machines", json={"address": "192.168.1.30", "code": "111111"}, headers=local(client))
    assert r.status == 403 and "code isn't right" in (await r.json())["error"]
    r = await client.post("/api/machines", json={"address": "not an address!", "code": "123456"},
                          headers=local(client))
    assert r.status == 400 and "address" in (await r.json())["error"]
    r = await client.post("/api/machines", json={"address": "192.168.1.30", "code": "123 456"}, headers=local(client))
    assert r.status == 201
    view = await r.json()
    assert [m["name"] for m in view["machines"]] == ["Mac mini"]
    assert view["pool"]["bytes"] == (8 << 30) + (48 << 30)
    status = await (await client.get("/api/status", headers=local(client))).json()
    assert status["machines"]["paired"] == 1 and status["machines"]["ready"] == 1

    mid = view["machines"][0]["id"]
    r = await client.patch(f"/api/machines/{mid}", json={"enabled": "no"}, headers=local(client))
    assert r.status == 400
    r = await client.patch(f"/api/machines/{mid}", json={"enabled": False}, headers=local(client))
    assert r.status == 200 and (await r.json())["machines"][0]["state"] == "paused"
    r = await client.delete(f"/api/machines/{mid}", headers=json_local(client))
    assert r.status == 200 and (await r.json())["machines"] == []
    r = await client.delete(f"/api/machines/{mid}", headers=json_local(client))
    assert r.status == 404
    r = await client.delete(f"/api/machines/users/{'c' * 32}", headers=json_local(client))
    assert r.status == 404
