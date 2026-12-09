"""Tests for architect.remote.

The tailscale CLI is faked by a small Python script (written to tmp_path) whose
behaviour is driven by environment variables; it keeps the serve config in a
JSON file so enable/disable/status interact like the real thing (any HTTPS port,
`--set-path`, TCP forwards, shares of a `tailscale serve` window), and logs every
invocation so tests can check exactly which commands ran (never `funnel`).
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import time
import types
from pathlib import Path

import pytest

from architect import remote
from architect.remote import (
    RemoteManager,
    ServeConflict,
    ServeInfo,
    Tailscale,
    TSStatus,
    conflict_summary,
    explain_cli_error,
    find_login_url,
    is_lan_ipv4,
    is_local_target,
    local_address,
    order_lan_addresses,
    parse_json_output,
    parse_serve_ports,
    parse_serve_status,
    parse_status,
    tailnet_url,
)
from architect.schema import UserError

REAL_IS_LISTENING = remote._is_listening  # (the "probe" fixture replaces both for every test)
REAL_LISTENING_PROGRAM = remote._listening_program

PORT = 8686
DNS = "architect-pc.tail1234.ts.net"
TS_URL = f"https://{DNS}"
TS_URL_8443 = f"https://{DNS}:8443"
OFF = ["serve", "--https=443", "--set-path=/", "off"]  # removes "/" on 443 and nothing else
OTHER = "http://127.0.0.1:8765"  # another program's share
CONSENT_URL = "https://login.tailscale.com/f/serve?node=nX7abc123CNTRL"
LOCAL = f"http://127.0.0.1:{PORT}"

FAKE_TS = r'''
import json, os, sys, time

args = sys.argv[1:]
env = os.environ.get
if env("FAKE_TS_LOG"):
    with open(env("FAKE_TS_LOG"), "a", encoding="utf-8") as f:
        f.write(json.dumps(args) + "\n")
if env("FAKE_TS_PIDFILE"):
    with open(env("FAKE_TS_PIDFILE"), "a", encoding="utf-8") as f:
        f.write(f"{os.getpid()} {' '.join(args)}\n")

state = env("FAKE_TS_STATE", "running")
https = env("FAKE_TS_HTTPS", "1") == "1"
dns = env("FAKE_TS_DNS", "architect-pc.tail1234.ts.net.")
serve_file = env("FAKE_TS_SERVE_FILE")
slow = float(env("FAKE_TS_SLOW", "0"))
if slow:
    time.sleep(slow)


def load():
    if serve_file and os.path.exists(serve_file):
        with open(serve_file, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save(cfg):
    with open(serve_file, "w", encoding="utf-8") as f:
        json.dump(cfg, f)


def flag(name, default=None):
    for a in args:
        if a.startswith("--" + name + "="):
            return a.split("=", 1)[1]
    return default


def fail(text):
    sys.stderr.write("error: " + text + "\n\ntry `tailscale serve --help` for usage info\n")
    sys.exit(1)


def in_a_window(cfg, port):  # shared by a `tailscale serve` without --bg that still runs
    return any(port in (fg.get("TCP") or {}) for fg in (cfg.get("Foreground") or {}).values())


def apply_serve(target, port="443"):
    # Like the real CLI: sets the "/" handler of this port (whatever was there), keeps other
    # paths, and switches Funnel off for the port.
    host = dns.rstrip(".") + ":" + port
    cfg = load()
    if in_a_window(cfg, port):
        fail("foreground listener already exists for port " + port)
    if (cfg.get("TCP", {}).get(port) or {}).get("TCPForward"):
        fail("failed apply web serve: cannot serve web; already serving TCP")
    cfg.setdefault("TCP", {})[port] = {"HTTPS": True}
    cfg.setdefault("Web", {}).setdefault(host, {"Handlers": {}})["Handlers"]["/"] = {"Proxy": target}
    cfg.get("AllowFunnel", {}).pop(host, None)
    if not cfg.get("AllowFunnel"):
        cfg.pop("AllowFunnel", None)
    save(cfg)


def remove_serve():
    cfg = load()
    port = flag("tcp")
    if port is not None:
        if not (cfg.get("TCP", {}).get(port) or {}).get("TCPForward"):
            fail("failed to remove TCP serve: serve config does not exist")
        del cfg["TCP"][port]
        if not cfg["TCP"]:
            del cfg["TCP"]
        save(cfg)
        return
    port = flag("https", "443")
    host = dns.rstrip(".") + ":" + port
    if (cfg.get("TCP", {}).get(port) or {}).get("TCPForward"):
        fail("failed to remove web serve: cannot remove web handler; currently serving TCP")
    handlers = (cfg.get("Web", {}).get(host) or {}).get("Handlers") or {}
    path = flag("set-path")
    if not handlers or (path is not None and path not in handlers):
        fail("failed to remove web serve: handler does not exist")
    for mount in ([path] if path is not None else list(handlers)):  # no --set-path: every path goes
        del handlers[mount]
    if not handlers:
        del cfg["Web"][host]
        cfg.get("TCP", {}).pop(port, None)
        cfg.get("AllowFunnel", {}).pop(host, None)
    for key in ("Web", "TCP", "AllowFunnel"):
        if not cfg.get(key):
            cfg.pop(key, None)
    save(cfg)


if args == ["status", "--json"]:
    if state == "down":
        sys.stderr.write("failed to connect to local tailscaled; it doesn't appear to be running\n")
        sys.exit(1)
    if state == "hang":
        time.sleep(60)
    if state == "garbage":
        print("this is not json")
        sys.exit(0)
    backend = {"running": "Running", "needslogin": "NeedsLogin", "needslogin-nourl": "NeedsLogin",
               "stopped": "Stopped", "starting": "Starting", "machineauth": "NeedsMachineAuth"}[state]
    up = backend == "Running"
    data = {
        "Version": "1.90.1-t1234",
        "BackendState": backend,
        "AuthURL": "https://login.tailscale.com/a/1a2b3c4d" if state == "needslogin" else "",
        "TailscaleIPs": ["100.101.102.103", "fd7a:115c:a1e0::1"] if up else None,
        "Self": {"DNSName": dns if up else "", "HostName": "architect-pc",
                 "TailscaleIPs": ["fd7a:115c:a1e0::1", "100.101.102.103"] if up else None, "Online": up},
        "Health": [],
        "MagicDNSSuffix": "tail1234.ts.net",
        "CurrentTailnet": {"Name": "owner@example.com", "MagicDNSSuffix": "tail1234.ts.net",
                           "MagicDNSEnabled": True} if up else None,
        "CertDomains": [dns.rstrip(".")] if https and up else None,
        "Peer": {},
        "User": {},
    }
    if env("FAKE_TS_WARN"):
        print('Warning: client version "1.90.1" != tailscaled server version "1.88.0"')
    print(json.dumps(data, indent=2))
    sys.exit(0)

if args == ["serve", "status", "--json"]:
    if env("FAKE_TS_SERVE_STATUS_FAIL"):
        sys.stderr.write("Access denied: serve config read denied\n")
        sys.exit(1)
    raw = env("FAKE_TS_SERVE_STATUS")
    if raw is not None:
        print(raw)
    else:
        print(json.dumps(load(), indent=2))
    sys.exit(0)

if args[:1] == ["funnel"]:
    sys.stderr.write("funnel must never be called\n")
    sys.exit(99)

if args[:1] == ["serve"]:
    if args[-1] == "off":
        if env("FAKE_TS_OFF_FAIL"):
            sys.stderr.write("Access denied: serve config denied\n")
            sys.exit(1)
        remove_serve()
        sys.exit(0)
    target = args[-1]
    port = flag("https", "443")
    mode = env("FAKE_TS_SERVE", "ok")
    if mode in ("consent", "consent-stderr"):
        out = sys.stderr if mode == "consent-stderr" else sys.stdout
        out.write("Serve is not enabled on your tailnet.\nTo enable, visit:\n\n"
                  "         https://login.tailscale.com/f/serve?node=nX7abc123CNTRL\n\n")
        out.flush()
        approve = env("FAKE_TS_APPROVE_AFTER")
        if approve:
            time.sleep(float(approve))
            apply_serve(target, port)
            print("Success.")
            sys.exit(0)
        time.sleep(120)
        sys.exit(1)
    if mode == "consent-split":  # the URL arrives in two writes
        sys.stdout.write("Serve is not enabled on your tailnet.\nTo enable, visit:\n\n  https://login.tailscale.com/f/se")
        sys.stdout.flush()
        time.sleep(0.6)
        sys.stdout.write("rve?node=nX7abc123CNTRL\n")
        sys.stdout.flush()
        time.sleep(120)
        sys.exit(1)
    if mode == "consent-noeol":  # URL as the very last bytes, then exit
        sys.stdout.write("To enable, visit: https://login.tailscale.com/f/serve?node=nEOF")
        sys.exit(1)
    if mode == "consent-exit":
        print("Serve is not enabled on your tailnet.\nTo enable, visit:\n\n"
              "         https://login.tailscale.com/f/serve?node=nEXIT1.\n")
        sys.exit(1)
    if mode == "hang":
        time.sleep(120)
        sys.exit(1)
    if mode == "fail":
        sys.stderr.write("error: something went wrong: 500 Internal Server Error\n")
        sys.exit(1)
    if mode == "old":
        sys.stderr.write("flag provided but not defined: -yes\n")
        sys.exit(2)
    apply_serve(target, port)
    name = dns.rstrip(".") + ("" if port == "443" else ":" + port)
    print(f"Available within your tailnet:\n\nhttps://{name}/\n|-- proxy {target}\n\n"
          "Serve started and will continue running in the background.\n"
          f"To disable the proxy, run: tailscale serve --https={port} off")
    sys.exit(0)

sys.stderr.write("unknown command\n")
sys.exit(2)
'''

ENV_KEYS = ("FAKE_TS_STATE", "FAKE_TS_HTTPS", "FAKE_TS_DNS", "FAKE_TS_SERVE", "FAKE_TS_SLOW",
            "FAKE_TS_WARN", "FAKE_TS_SERVE_STATUS", "FAKE_TS_SERVE_STATUS_FAIL", "FAKE_TS_OFF_FAIL",
            "FAKE_TS_APPROVE_AFTER")


class ScriptTailscale(Tailscale):
    """Runs the fake CLI through the current Python (works on Windows CI too)."""

    def _command(self, exe, args):
        return [sys.executable, exe, *args]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(remote, "_clock", c)
    return c


@pytest.fixture(autouse=True)
def probe(monkeypatch):
    """No test knocks on real local ports: what "listens" where another share points, and which
    program it is, is set here (nothing and nobody by default)."""
    p = types.SimpleNamespace(listening=False, program="", asked=[])

    async def is_listening(host: str, port: int) -> bool:
        p.asked.append((host, port))
        if isinstance(p.listening, BaseException):
            raise p.listening
        return p.listening

    async def listening_program(port: int) -> str:
        if isinstance(p.program, BaseException):
            raise p.program
        return p.program

    monkeypatch.setattr(remote, "_is_listening", is_listening)
    monkeypatch.setattr(remote, "_listening_program", listening_program)
    return p


@pytest.fixture
async def fake(tmp_path, monkeypatch):
    script = tmp_path / "fake_tailscale.py"
    script.write_text(FAKE_TS, encoding="utf-8")
    log = tmp_path / "calls.log"
    pids = tmp_path / "pids.txt"
    serve_file = tmp_path / "serve.json"
    for k in ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("FAKE_TS_LOG", str(log))
    monkeypatch.setenv("FAKE_TS_PIDFILE", str(pids))
    monkeypatch.setenv("FAKE_TS_SERVE_FILE", str(serve_file))
    monkeypatch.setattr(remote, "SERVE_TIMEOUT", 6.0)
    monkeypatch.setattr(remote, "CONSENT_GRACE", 0.3)
    ts = ScriptTailscale(str(script))

    def calls() -> list[list[str]]:
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    def serve_cfg() -> dict:
        return json.loads(serve_file.read_text()) if serve_file.exists() else {}

    def set_serve(cfg: dict) -> None:
        serve_file.write_text(json.dumps(cfg))

    def pid_of(fragment: str) -> int:
        for line in reversed(pids.read_text().splitlines()):
            pid, _, cmd = line.partition(" ")
            if fragment in cmd:
                return int(pid)
        raise AssertionError(f"no process ran {fragment!r}")

    f = types.SimpleNamespace(ts=ts, script=script, calls=calls, serve_cfg=serve_cfg, set_serve=set_serve,
                              pid_of=pid_of, env=monkeypatch.setenv)
    yield f
    await ts.cancel_pending()
    assert not any(c[:1] == ["funnel"] for c in calls()), "tailscale funnel must never be called"


def serve_cmds(calls) -> list[list[str]]:
    return [c for c in calls if c[:1] == ["serve"] and c[1:2] != ["status"]]


def ours_config(target: str = LOCAL, funnel: bool = False, port: int = 443) -> dict:
    cfg = {"TCP": {str(port): {"HTTPS": True}},
           "Web": {f"{DNS}:{port}": {"Handlers": {"/": {"Proxy": target}}}}}
    if funnel:
        cfg["AllowFunnel"] = {f"{DNS}:{port}": True}
    return cfg


def merged(*configs: dict) -> dict:
    """Several serve configs (different ports) as one."""
    out: dict = {}
    for cfg in configs:
        for key, value in cfg.items():
            out.setdefault(key, {}).update(value)
    return out


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def wait_until(cond, timeout: float = 8.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not reached in time")


# ---------------------------------------------------------------------------
# Parsing (pure)
# ---------------------------------------------------------------------------

STATUS_RUNNING = {
    "BackendState": "Running",
    "AuthURL": "",
    "TailscaleIPs": ["fd7a:115c:a1e0::1", "100.101.102.103"],
    "Self": {"DNSName": "Architect-PC.tail1234.ts.net.", "HostName": "Architect-PC",
             "TailscaleIPs": ["fd7a:115c:a1e0::1", "100.101.102.103"], "Online": True},
    "CurrentTailnet": {"Name": "owner@example.com", "MagicDNSSuffix": "tail1234.ts.net", "MagicDNSEnabled": True},
    "CertDomains": ["architect-pc.tail1234.ts.net"],
}


def test_parse_status_running():
    st = parse_status(STATUS_RUNNING)
    assert st == TSStatus(installed=True, running=True, logged_in=True, backend_state="Running",
                          dns_name="architect-pc.tail1234.ts.net", ipv4="100.101.102.103", https_available=True,
                          auth_url="", tailnet="owner@example.com")


def test_parse_status_needs_login_and_bad_values():
    st = parse_status({"BackendState": "NeedsLogin", "AuthURL": "https://login.tailscale.com/a/xyz",
                       "Self": {"DNSName": ""}, "CertDomains": None, "CurrentTailnet": None,
                       "MagicDNSSuffix": "tail9.ts.net."})
    assert (st.running, st.logged_in, st.auth_url, st.https_available) == (False, False,
                                                                           "https://login.tailscale.com/a/xyz", False)
    assert st.tailnet == "tail9.ts.net"
    assert parse_status({"BackendState": "NeedsLogin", "AuthURL": "javascript:alert(1)"}).auth_url == ""
    assert parse_status({"BackendState": "NeedsLogin", "AuthURL": "https://x y"}).auth_url == ""
    for junk in (None, [], "Running", 5):
        assert parse_status(junk) == TSStatus(installed=True)
    odd = parse_status({"BackendState": 7, "Self": ["x"], "CertDomains": "yes", "TailscaleIPs": "1.2.3.4",
                        "CurrentTailnet": "x"})
    assert (odd.backend_state, odd.dns_name, odd.https_available, odd.ipv4, odd.tailnet) == ("", "", False, "", "")
    assert parse_status({"BackendState": "Running", "CertDomains": ["", "  "]}).https_available is False
    assert parse_status({"BackendState": "Stopped"}).logged_in is True


@pytest.mark.parametrize("name", ["evil.com/../x", "a b.ts.net", "-bad.ts.net", "nodot", "x" * 300 + ".ts.net",
                                  "pc.ts.net\nX-Header: 1", "https://pc.ts.net"])
def test_parse_status_rejects_strange_dns_names(name):
    assert parse_status({"BackendState": "Running", "Self": {"DNSName": name}}).dns_name == ""


def test_parse_serve_status_variants():
    assert parse_serve_status(None) == ServeInfo()
    assert parse_serve_status({}) == ServeInfo()
    ours = parse_serve_status(ours_config())
    assert ours == ServeInfo(proxy=LOCAL) and ours.conflict(PORT) == ""
    other = parse_serve_status(ours_config("http://127.0.0.1:3000"))
    assert other.proxy == "http://127.0.0.1:3000" and other.target == "http://127.0.0.1:3000"
    assert other.foreign(PORT) and not other.foreign(3000) and other.replaceable
    assert "http://127.0.0.1:3000" in other.conflict(PORT) and "Tailscale address" in other.conflict(PORT)
    assert other.off_args() == OFF
    assert parse_serve_status(ours_config(funnel=True)).funnel is True
    tcp = parse_serve_status({"TCP": {"443": {"TCPForward": "127.0.0.1:22"}}})
    assert "direct connection to 127.0.0.1:22" in tcp.conflict(PORT)
    assert (tcp.what, tcp.target, tcp.via, tcp.replaceable) == ("tcp", "127.0.0.1:22", "tcp", True)
    assert tcp.off_args() == ["serve", "--tcp=443", "off"]
    folder = parse_serve_status({"Web": {f"{DNS}:443": {"Handlers": {"/": {"Path": "C:\\share"}}}}})
    assert folder.proxy is None and "folder" in folder.conflict(PORT)
    assert (folder.what, folder.target, folder.replaceable) == ("folder", "C:\\share", True)
    text = parse_serve_status({"Web": {f"{DNS}:443": {"Handlers": {"/": {"Text": "hi"}}}}})
    assert "text" in text.conflict(PORT) and text.target == "a text page" and text.off_args() == OFF
    link = parse_serve_status({"Web": {f"{DNS}:443": {"Handlers": {"/": {"Redirect": "https://example.com/"}}}}})
    assert (link.what, link.target, link.replaceable) == ("redirect", "https://example.com/", True)
    plain = parse_serve_status({"TCP": {"443": {"HTTP": True}},
                                "Web": {f"{DNS}:443": {"Handlers": {"/": {"Proxy": LOCAL}}}}})
    assert plain.foreign(PORT) and plain.what == "http" and not plain.replaceable  # no HTTPS there: not Architect's
    two = parse_serve_status({"Web": {f"{DNS}:443": {"Handlers": {"/": {"Proxy": LOCAL}}},
                                      "old-name.tail1234.ts.net:443": {"Handlers": {"/": {"Proxy": OTHER}}}}})
    assert two.foreign(PORT) and two.what == "mixed" and not two.replaceable and OTHER in two.conflict(PORT)
    other_path = parse_serve_status({"Web": {f"{DNS}:443": {"Handlers": {"/grafana": {"Proxy": "http://127.0.0.1:3000"}}}}})
    assert other_path == ServeInfo()  # Architect can take "/" next to it
    other_port = {"TCP": {"8443": {"HTTPS": True}},
                  "Web": {f"{DNS}:8443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3000"}}}}}
    assert parse_serve_status(other_port) == ServeInfo()
    assert parse_serve_status(other_port, 8443) == ServeInfo(proxy="http://127.0.0.1:3000")
    junk = parse_serve_status({"TCP": "x", "Web": {"a:443": "x", 5: {}, f"{DNS}:443": {"Handlers": []}},
                               "AllowFunnel": ["x"]})
    assert junk == ServeInfo()


@pytest.mark.parametrize("target,ok", [
    ("http://127.0.0.1:8686", True), ("http://localhost:8686/", True), ("127.0.0.1:8686", True),
    ("8686", True), ("http://[::1]:8686", True), ("https://127.0.0.1:8686", False),
    ("http://127.0.0.1:8687", False), ("http://10.0.0.1:8686", False), ("http://127.0.0.1:8686/sub", False),
    ("http://127.0.0.1:99999", False), ("http://127.0.0.1:8686?x=1", False), ("", False), (None, False),
    ("unix:/tmp/sock", False), ("http://127.0.0.1", False),
])
def test_is_local_target(target, ok):
    assert is_local_target(target, PORT) is ok


def test_find_login_url():
    text = f"Serve is not enabled on your tailnet.\nTo enable, visit:\n\n         {CONSENT_URL}\n"
    assert find_login_url(text) == CONSENT_URL
    assert find_login_url(f"visit {CONSENT_URL}.") == CONSENT_URL
    assert find_login_url(f"(see {CONSENT_URL})") == CONSENT_URL
    assert find_login_url("To authenticate, visit:\n\thttps://login.tailscale.com/a/abc123\n") == \
        "https://login.tailscale.com/a/abc123"
    assert find_login_url("https://login.tailscale.com.evil.example/f/serve") == ""
    assert find_login_url("http://login.tailscale.com/f/serve") == ""
    assert find_login_url("nothing here") == ""
    assert find_login_url("https://login.tailscale.com/" + "a" * 3000) == ""
    assert find_login_url("") == ""


def test_parse_json_output():
    assert parse_json_output('{"a": 1}') == {"a": 1}
    assert parse_json_output('Warning: version mismatch\n{"a": {"b": 2}}\n') == {"a": {"b": 2}}
    assert parse_json_output("Warning {not json} more\n{\"ok\": true}") == {"ok": True}
    assert parse_json_output("not json at all") is None
    assert parse_json_output("") is None
    assert parse_json_output("null") is None


@pytest.mark.parametrize("output,expect", [
    ("Tailscale already in use by DESKTOP\\bob, pid 1234", "another Windows account"),
    ("failed to connect to local tailscaled; it doesn't appear to be running", "isn't running"),
    ("Access denied: serve config denied", "access denied"),
    ("flag provided but not defined: -yes", "too old"),
    ("backend state: NeedsLogin", "not signed in"),
    ("Tailscale is stopped.", "switched off"),
    ("error: something odd\nsecond line", "something odd"),
    ("", "Make sure Tailscale is running"),
])
def test_explain_cli_error(output, expect):
    assert expect in explain_cli_error(output, "turn on access")


def test_explain_cli_error_cuts_long_lines():
    msg = explain_cli_error("x" * 1000, "do it")
    assert len(msg) < 260 and msg.endswith("…")


# ---------------------------------------------------------------------------
# Finding the CLI
# ---------------------------------------------------------------------------


def test_candidate_paths_per_platform():
    env = {"ProgramW6432": r"C:\Program Files", "ProgramFiles": r"C:\Program Files (x86)",
           "ProgramFiles(x86)": r"C:\Program Files (x86)"}
    assert remote._candidate_paths("win32", env) == [
        r"C:\Program Files\Tailscale\tailscale.exe", r"C:\Program Files (x86)\Tailscale\tailscale.exe"]
    assert remote._candidate_paths("win32", {}) == [r"C:\Program Files\Tailscale\tailscale.exe"]
    assert remote._candidate_paths("darwin", {})[0] == "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
    assert "/usr/bin/tailscale" in remote._candidate_paths("linux", {})


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable bits")
def test_find_tailscale_on_path(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "tailscale"
    exe.write_text("#!/bin/sh\n")
    monkeypatch.setattr(remote, "_candidate_paths", lambda platform, env: [])
    monkeypatch.setenv("PATH", os.pathsep.join(["relative/dir", "", str(bindir)]))
    assert remote.find_tailscale() is None  # not executable yet
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    assert remote.find_tailscale() == str(exe)


def test_find_tailscale_ignores_relative_path_entries(tmp_path, monkeypatch):
    name = "tailscale.exe" if sys.platform == "win32" else "tailscale"
    planted = tmp_path / name
    planted.write_text("")
    planted.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", "sub"]))
    monkeypatch.setattr(remote, "_candidate_paths", lambda platform, env: [])
    assert remote.find_tailscale() is None


def test_find_tailscale_known_location(tmp_path, monkeypatch):
    known = tmp_path / "Tailscale" / ("tailscale.exe" if sys.platform == "win32" else "tailscale")
    known.parent.mkdir()
    known.write_text("")
    known.chmod(0o755)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(remote, "_candidate_paths", lambda platform, env: [str(tmp_path / "nope"), str(known)])
    assert remote.find_tailscale() == str(known)


# ---------------------------------------------------------------------------
# Home network addresses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ip,ok", [
    ("192.168.1.20", True), ("10.0.0.5", True), ("172.16.0.1", True), ("172.31.255.254", True),
    ("172.32.0.1", False), ("172.15.0.1", False), ("100.101.102.103", False), ("100.64.0.1", False),
    ("127.0.0.1", False), ("169.254.10.10", False), ("8.8.8.8", False), ("::1", False),
    ("fd7a:115c:a1e0::1", False), ("garbage", False), ("", False), (None, False), (" 10.1.2.3 ", True),
])
def test_is_lan_ipv4(ip, ok):
    assert is_lan_ipv4(ip) is ok


def test_order_lan_addresses():
    others = ["127.0.0.1", "100.101.102.103", "172.20.1.1", "10.0.0.5", "169.254.1.2", "8.8.8.8",
              "192.168.1.20", "192.168.0.7", "garbage", "::1", "192.168.1.20", "172.32.0.1", None]
    assert order_lan_addresses(None, others) == ["192.168.0.7", "192.168.1.20", "10.0.0.5", "172.20.1.1"]
    # The default-route address comes first, wherever it is.
    assert order_lan_addresses("10.0.0.5", others)[0] == "10.0.0.5"
    assert order_lan_addresses("10.0.0.5", others).count("10.0.0.5") == 1
    assert order_lan_addresses("100.101.102.103", ["100.101.102.103"]) == []
    assert order_lan_addresses(None, []) == []


def test_lan_addresses_uses_the_interface_list(monkeypatch):
    monkeypatch.setattr(remote, "_raw_ipv4s",
                        lambda: ("172.20.0.9", ["127.0.1.1", "100.64.1.1", "192.168.1.20", "172.20.0.9"]))
    assert remote.lan_addresses() == ["172.20.0.9", "192.168.1.20"]
    monkeypatch.setattr(remote, "_raw_ipv4s", lambda: (None, ["127.0.0.1"]))
    assert remote.lan_addresses() == []


def test_lan_addresses_real_smoke():
    addrs = remote.lan_addresses()
    assert isinstance(addrs, list) and all(is_lan_ipv4(a) for a in addrs)


# ---------------------------------------------------------------------------
# Tailscale CLI wrapper (fake CLI)
# ---------------------------------------------------------------------------


async def test_status_not_installed(tmp_path, monkeypatch):
    assert await Tailscale(str(tmp_path / "missing" / "tailscale")).status() == TSStatus()
    monkeypatch.setattr(remote, "find_tailscale", lambda: None)
    ts = Tailscale()
    assert await ts.status() == TSStatus()
    assert await ts.serve_target() is None
    with pytest.raises(UserError) as ei:
        await ts.enable_serve(PORT)
    assert "install Tailscale" in ei.value.message
    await ts.disable_serve()  # nothing to do


async def test_status_finds_tailscale_installed_later(monkeypatch, fake):
    found: list[str | None] = [None]
    monkeypatch.setattr(remote, "find_tailscale", lambda: found[0])

    class Late(ScriptTailscale):
        pass

    ts = Late()
    assert (await ts.status()).installed is False
    found[0] = str(fake.script)
    st = await ts.status()
    assert st.installed and st.running and st.dns_name == DNS


async def test_status_states(fake):
    st = await fake.ts.status()
    assert (st.installed, st.running, st.logged_in, st.backend_state) == (True, True, True, "Running")
    assert (st.dns_name, st.ipv4, st.https_available, st.tailnet) == (DNS, "100.101.102.103", True, "owner@example.com")
    fake.env("FAKE_TS_STATE", "needslogin")
    st = await fake.ts.status()
    assert (st.running, st.logged_in, st.auth_url) == (False, False, "https://login.tailscale.com/a/1a2b3c4d")
    fake.env("FAKE_TS_STATE", "down")
    st = await fake.ts.status()
    assert st.installed and st.backend_state == "" and "isn't running" in st.error
    fake.env("FAKE_TS_STATE", "garbage")
    st = await fake.ts.status()
    assert st.installed and st.backend_state == ""
    fake.env("FAKE_TS_STATE", "running")
    fake.env("FAKE_TS_WARN", "1")
    assert (await fake.ts.status()).running is True
    fake.env("FAKE_TS_HTTPS", "0")
    assert (await fake.ts.status()).https_available is False


async def test_status_timeout_kills_the_cli(fake, monkeypatch):
    monkeypatch.setattr(remote, "STATUS_TIMEOUT", 0.8)
    fake.env("FAKE_TS_STATE", "hang")
    started = time.monotonic()
    st = await fake.ts.status()
    assert time.monotonic() - started < 5
    assert st.installed and st.backend_state == "" and "didn't respond" in st.error
    if sys.platform != "win32":
        assert not pid_alive(fake.pid_of("status --json"))


@pytest.mark.skipif(sys.platform == "win32", reason="runs the script directly via its #! line")
async def test_real_command_line_with_shebang(fake):
    exe = fake.script.with_name("tailscale")
    exe.write_text(f"#!{sys.executable}\n" + FAKE_TS, encoding="utf-8")
    exe.chmod(0o755)
    ts = Tailscale(str(exe))
    assert (await ts.status()).dns_name == DNS
    assert await ts.enable_serve(PORT) == (TS_URL, "")
    assert await ts.serve_target() == LOCAL


async def test_enable_serve_success(fake):
    assert await fake.ts.serve_target() is None
    assert await fake.ts.enable_serve(PORT) == (TS_URL, "")
    assert serve_cmds(fake.calls()) == [["serve", "--bg", "--yes", "--https=443", LOCAL]]
    assert await fake.ts.serve_target() == LOCAL
    # Already ours: nothing is changed.
    assert await fake.ts.enable_serve(PORT) == (TS_URL, "")
    assert len(serve_cmds(fake.calls())) == 1


async def test_enable_serve_never_overwrites_another_target(fake):
    fake.set_serve(ours_config("http://127.0.0.1:3000"))
    with pytest.raises(ServeConflict) as ei:
        await fake.ts.enable_serve(PORT)
    assert ei.value.status == 409 and "http://127.0.0.1:3000" in ei.value.message
    assert serve_cmds(fake.calls()) == []
    assert fake.serve_cfg() == ours_config("http://127.0.0.1:3000")


async def test_enable_serve_makes_a_funnelled_share_private_again(fake):
    fake.set_serve(ours_config(funnel=True))
    assert await fake.ts.enable_serve(PORT) == (TS_URL, "")
    assert len(serve_cmds(fake.calls())) == 1
    assert "AllowFunnel" not in fake.serve_cfg()


async def test_enable_serve_consent_url_while_cli_blocks(fake):
    fake.env("FAKE_TS_SERVE", "consent")
    started = time.monotonic()
    assert await fake.ts.enable_serve(PORT) == ("", CONSENT_URL)
    assert time.monotonic() - started < remote.SERVE_TIMEOUT - 1  # did not wait for the full timeout
    pending = fake.ts._pending
    assert pending is not None and not pending.done()
    await fake.ts.cancel_pending()
    assert pending.done() and fake.ts._pending is None
    if sys.platform != "win32":
        assert not pid_alive(fake.pid_of("serve --bg"))
    assert await fake.ts.serve_target() is None


async def test_blocked_consent_cli_is_killed_at_the_deadline(fake, monkeypatch):
    monkeypatch.setattr(remote, "SERVE_TIMEOUT", 1.5)
    fake.env("FAKE_TS_SERVE", "consent")
    assert await fake.ts.enable_serve(PORT) == ("", CONSENT_URL)
    pending = fake.ts._pending
    await asyncio.wait_for(asyncio.shield(pending), 6)
    if sys.platform != "win32":
        assert not pid_alive(fake.pid_of("serve --bg"))


async def test_consent_url_on_stderr_and_cli_that_exits(fake):
    fake.env("FAKE_TS_SERVE", "consent-stderr")
    assert await fake.ts.enable_serve(PORT) == ("", CONSENT_URL)
    await fake.ts.cancel_pending()
    fake.env("FAKE_TS_SERVE", "consent-exit")
    assert await fake.ts.enable_serve(PORT) == ("", "https://login.tailscale.com/f/serve?node=nEXIT1")
    assert fake.ts._pending is None


async def test_consent_url_split_across_reads_is_not_truncated(fake):
    fake.env("FAKE_TS_SERVE", "consent-split")
    assert await fake.ts.enable_serve(PORT) == ("", CONSENT_URL)
    fake.env("FAKE_TS_SERVE", "consent-noeol")
    assert await fake.ts.enable_serve(PORT) == ("", "https://login.tailscale.com/f/serve?node=nEOF")


async def test_consent_given_while_cli_waits_finishes_the_setup(fake):
    fake.env("FAKE_TS_SERVE", "consent")
    fake.env("FAKE_TS_APPROVE_AFTER", "0.8")
    assert await fake.ts.enable_serve(PORT) == ("", CONSENT_URL)
    await asyncio.wait_for(asyncio.shield(fake.ts._pending), 6)
    assert await fake.ts.serve_target() == LOCAL


async def test_enable_serve_timeout_without_output(fake, monkeypatch):
    monkeypatch.setattr(remote, "SERVE_TIMEOUT", 1.0)
    fake.env("FAKE_TS_SERVE", "hang")
    started = time.monotonic()
    with pytest.raises(UserError) as ei:
        await fake.ts.enable_serve(PORT)
    assert time.monotonic() - started < 5
    assert ei.value.message == remote.MSG_SERVE_TIMEOUT
    assert fake.ts._pending is None
    if sys.platform != "win32":
        assert not pid_alive(fake.pid_of("serve --bg"))


@pytest.mark.parametrize("mode,expect", [("fail", "500 Internal Server Error"), ("old", "too old")])
async def test_enable_serve_failures(fake, mode, expect):
    fake.env("FAKE_TS_SERVE", mode)
    with pytest.raises(UserError) as ei:
        await fake.ts.enable_serve(PORT)
    assert expect in ei.value.message
    assert not isinstance(ei.value, ServeConflict)


async def test_enable_serve_validates_the_port(fake):
    for bad in (0, 70000, -1, True, "8686", None):
        with pytest.raises(ValueError):
            await fake.ts.enable_serve(bad)
    assert fake.calls() == []


async def test_serve_status_read_errors(fake):
    fake.env("FAKE_TS_SERVE_STATUS_FAIL", "1")
    with pytest.raises(UserError) as ei:
        await fake.ts.serve_target()
    assert "access denied" in ei.value.message
    fake.env("FAKE_TS_SERVE_STATUS_FAIL", "")
    fake.env("FAKE_TS_SERVE_STATUS", "No serve config")
    assert await fake.ts.serve_target() is None
    fake.env("FAKE_TS_SERVE_STATUS", "null")
    assert await fake.ts.serve_target() is None
    fake.env("FAKE_TS_SERVE_STATUS", "<<<garbage>>>")
    with pytest.raises(UserError):
        await fake.ts.serve_target()


async def test_disable_serve(fake):
    await fake.ts.enable_serve(PORT)
    await fake.ts.disable_serve()
    assert OFF in fake.calls()
    assert await fake.ts.serve_target() is None
    await fake.ts.disable_serve()  # nothing left: still fine
    fake.env("FAKE_TS_OFF_FAIL", "1")
    with pytest.raises(UserError):
        await fake.ts.disable_serve()


# ---------------------------------------------------------------------------
# RemoteManager (fake CLI)
# ---------------------------------------------------------------------------


async def test_manager_starts_off(fake):
    m = RemoteManager(fake.ts, PORT)
    st = await m.status()
    assert (st["mode"], st["state"]) == ("off", "off")
    assert await m.urls() == [LOCAL]
    assert m.bind_addrs() == []
    assert fake.calls() == []


async def test_manager_rejects_bad_input(fake):
    with pytest.raises(ValueError):
        RemoteManager(fake.ts, 0)
    m = RemoteManager(fake.ts, PORT)
    for bad in ("funnel", "", "TAILSCALE", None):
        with pytest.raises(UserError):
            await m.apply(bad)
    assert m.mode == "off" and fake.calls() == []


async def test_tailscale_on(fake, clock):
    m = RemoteManager(fake.ts, PORT)
    st = await m.apply("tailscale")
    assert st == {"mode": "tailscale", "state": "on", "url": TS_URL, "actionUrl": "",
                  "message": remote.MSG_TS_ON.format(url=TS_URL)}
    assert await m.urls() == [TS_URL, LOCAL]
    assert m.bind_addrs() == []
    assert serve_cmds(fake.calls()) == [["serve", "--bg", "--yes", "--https=443", LOCAL]]


async def test_tailscale_not_installed(tmp_path, clock):
    m = RemoteManager(Tailscale(str(tmp_path / "missing.exe")), PORT)
    st = await m.apply("tailscale")
    assert st["state"] == "needs-install"
    assert st["actionUrl"] in (remote.DOWNLOAD_URL_WINDOWS, remote.DOWNLOAD_URL)
    assert "install Tailscale" in st["message"]
    assert await m.urls() == [LOCAL]


@pytest.mark.parametrize("state,expect_state,expect_action,expect_text", [
    ("needslogin", "needs-login", "https://login.tailscale.com/a/1a2b3c4d", "sign in"),
    ("needslogin-nourl", "needs-login", "", "Open Tailscale and sign in"),
    ("machineauth", "needs-login", remote.ADMIN_MACHINES_URL, "approved"),
    ("stopped", "needs-login", "", "Connect"),
    ("starting", "starting", "", "starting"),
    ("down", "error", "", "isn't running"),
])
async def test_tailscale_not_ready_states(fake, clock, state, expect_state, expect_action, expect_text):
    fake.env("FAKE_TS_STATE", state)
    m = RemoteManager(fake.ts, PORT)
    st = await m.apply("tailscale")
    assert st["state"] == expect_state
    assert st["actionUrl"] == expect_action
    assert expect_text in st["message"]
    assert serve_cmds(fake.calls()) == []
    assert await m.urls() == [LOCAL]


async def test_needs_https_then_consent_then_on(fake, clock):
    fake.env("FAKE_TS_SERVE", "consent")
    m = RemoteManager(fake.ts, PORT)
    st = await m.apply("tailscale")
    assert (st["state"], st["actionUrl"], st["url"]) == ("needs-https", CONSENT_URL, "")
    assert st["message"] == remote.MSG_CONSENT
    assert await m.urls() == [LOCAL]

    # Within the cache window nothing is re-run.
    n = len(fake.calls())
    assert (await m.status())["state"] == "needs-https"
    assert len(fake.calls()) == n

    # Cache expired, but the consent CLI is still waiting: don't start another one.
    clock.advance(remote.CACHE_SECONDS + 1)
    assert (await m.status())["state"] == "needs-https"
    assert len(serve_cmds(fake.calls())) == 1

    # The user approved in the browser; next attempt succeeds.
    await fake.ts.cancel_pending()
    fake.env("FAKE_TS_SERVE", "ok")
    clock.advance(remote.ENABLE_RETRY_SECONDS)
    st = await m.status()
    assert (st["state"], st["url"]) == ("on", TS_URL)
    assert len(serve_cmds(fake.calls())) == 2
    assert await m.urls() == [TS_URL, LOCAL]


async def test_approval_while_cli_waits_is_picked_up(fake, clock):
    fake.env("FAKE_TS_SERVE", "consent")
    fake.env("FAKE_TS_APPROVE_AFTER", "0.8")
    m = RemoteManager(fake.ts, PORT)
    assert (await m.apply("tailscale"))["state"] == "needs-https"
    await asyncio.wait_for(asyncio.shield(fake.ts._pending), 6)
    clock.advance(remote.CACHE_SECONDS + 1)  # within the retry gap: only checks, finds it ours
    st = await m.status()
    assert (st["state"], st["url"]) == ("on", TS_URL)
    assert len(serve_cmds(fake.calls())) == 1


async def test_https_not_enabled_and_serve_fails(fake, clock):
    fake.env("FAKE_TS_HTTPS", "0")
    fake.env("FAKE_TS_SERVE", "fail")
    st = await RemoteManager(fake.ts, PORT).apply("tailscale")
    assert (st["state"], st["actionUrl"]) == ("needs-https", remote.ADMIN_DNS_URL)
    fake.env("FAKE_TS_HTTPS", "1")
    st = await RemoteManager(fake.ts, PORT).apply("tailscale")
    assert st["state"] == "error" and "500 Internal Server Error" in st["message"]


async def test_ours_but_https_turned_off(fake, clock):
    fake.set_serve(ours_config())
    fake.env("FAKE_TS_HTTPS", "0")
    st = await RemoteManager(fake.ts, PORT).apply("tailscale")
    assert (st["state"], st["actionUrl"]) == ("needs-https", remote.ADMIN_DNS_URL)
    assert serve_cmds(fake.calls()) == []


async def test_conflict_is_reported_not_overwritten(fake, clock):
    fake.set_serve(ours_config("http://127.0.0.1:3000"))
    m = RemoteManager(fake.ts, PORT)
    st = await m.apply("tailscale")
    assert st["state"] == "error" and "http://127.0.0.1:3000" in st["message"]
    assert serve_cmds(fake.calls()) == []
    st = await m.apply("off")  # turning off leaves it alone too
    assert st["state"] == "off"
    assert serve_cmds(fake.calls()) == []
    assert fake.serve_cfg() == ours_config("http://127.0.0.1:3000")


async def test_old_share_from_before_a_port_change_is_still_ours(fake, clock, tmp_path):
    state = tmp_path / "remote.json"
    old = RemoteManager(fake.ts, PORT, state_path=state)
    assert (await old.apply("tailscale"))["state"] == "on"
    assert json.loads(state.read_text()) == {"servedPort": PORT}

    # Architect restarted with --port 9000; the share for 8686 (serve --bg) is still there.
    m = RemoteManager(fake.ts, 9000, state_path=state)
    st = await m.apply("off")
    assert st == {"mode": "off", "state": "off", "url": "", "actionUrl": "", "message": remote.MSG_OFF}
    assert parse_serve_status(fake.serve_cfg()).proxy is None  # removed, not left on the tailnet
    assert json.loads(state.read_text()) == {"servedPort": None}

    # Without that memory a share for 8686 belongs to someone else again: left alone.
    fake.set_serve(ours_config())
    st = await RemoteManager(fake.ts, 9000, state_path=state).apply("tailscale")
    assert st["state"] == "error" and LOCAL in st["message"]
    assert fake.serve_cfg() == ours_config()


async def test_old_share_is_replaced_when_tailscale_is_turned_on(fake, clock, tmp_path):
    state = tmp_path / "remote.json"
    state.write_text(json.dumps({"servedPort": PORT}))
    fake.set_serve(ours_config())
    m = RemoteManager(fake.ts, 9000, state_path=state)
    st = await m.apply("tailscale")
    assert (st["state"], st["url"]) == ("on", TS_URL)
    assert serve_cmds(fake.calls()) == [OFF, ["serve", "--bg", "--yes", "--https=443", "http://127.0.0.1:9000"]]
    assert parse_serve_status(fake.serve_cfg()).proxy == "http://127.0.0.1:9000"
    assert json.loads(state.read_text()) == {"servedPort": 9000}
    assert await m.urls() == [TS_URL, "http://127.0.0.1:9000"]


def test_served_port_state_file_problems(tmp_path):
    for content in ("not json", "[1]", '{"servedPort": "8686"}', '{"servedPort": 70000}'):
        (tmp_path / "remote.json").write_text(content)
        assert RemoteManager(StubTailscale(), 9000, state_path=tmp_path / "remote.json")._old_ports() == ()
    assert ServeInfo(proxy=LOCAL).conflict(9000, (PORT,)) == ""
    assert LOCAL in ServeInfo(proxy=LOCAL).conflict(9000)


async def test_status_is_cached_for_ten_seconds(fake, clock):
    m = RemoteManager(fake.ts, PORT)
    await m.apply("tailscale")
    n = len(fake.calls())
    for _ in range(3):
        assert (await m.status())["state"] == "on"
        clock.advance(3)
    assert len(fake.calls()) == n
    clock.advance(2)  # 11 s after the check
    assert (await m.status())["state"] == "on"
    assert len(fake.calls()) > n
    assert len(serve_cmds(fake.calls())) == 1  # still ours: not re-run


async def test_serve_removed_behind_our_back_is_restored(fake, clock):
    m = RemoteManager(fake.ts, PORT)
    await m.apply("tailscale")
    fake.set_serve({})
    clock.advance(remote.CACHE_SECONDS + 1)
    st = await m.status()  # too soon after the last attempt to run `serve` again
    assert st["state"] == "starting"
    clock.advance(remote.ENABLE_RETRY_SECONDS)
    assert (await m.status())["state"] == "on"
    assert len(serve_cmds(fake.calls())) == 2


async def test_off_removes_only_our_serve(fake, clock):
    m = RemoteManager(fake.ts, PORT)
    await m.apply("tailscale")
    st = await m.apply("off")
    assert st == {"mode": "off", "state": "off", "url": "", "actionUrl": "", "message": remote.MSG_OFF}
    assert OFF in fake.calls()
    assert parse_serve_status(fake.serve_cfg()).proxy is None
    assert await m.urls() == [LOCAL] and m.bind_addrs() == []
    n = len(fake.calls())
    clock.advance(60)
    assert (await m.status())["state"] == "off"
    assert len(fake.calls()) == n  # nothing left to clean up: no more CLI calls


async def test_off_stops_a_waiting_consent_cli(fake, clock):
    fake.env("FAKE_TS_SERVE", "consent")
    m = RemoteManager(fake.ts, PORT)
    await m.apply("tailscale")
    pending = fake.ts._pending
    assert pending is not None and not pending.done()
    await m.apply("off")
    assert pending.done()
    if sys.platform != "win32":
        assert not pid_alive(fake.pid_of("serve --bg"))


async def test_close_stops_a_waiting_consent_cli(fake, clock):
    fake.env("FAKE_TS_SERVE", "consent")
    m = RemoteManager(fake.ts, PORT)
    await m.apply("tailscale")
    pending = fake.ts._pending
    await m.close()
    assert pending.done() and m.mode == "tailscale"
    if sys.platform != "win32":
        assert not pid_alive(fake.pid_of("serve --bg"))


async def test_off_cleanup_failure_is_reported_and_retried(fake, clock):
    fake.set_serve(ours_config())
    fake.env("FAKE_TS_OFF_FAIL", "1")
    m = RemoteManager(fake.ts, PORT)
    st = await m.apply("off")
    assert st["state"] == "error" and "couldn't switch off" in st["message"]
    fake.env("FAKE_TS_OFF_FAIL", "")
    clock.advance(remote.CACHE_SECONDS + 1)
    assert (await m.status())["state"] == "off"
    assert parse_serve_status(fake.serve_cfg()).proxy is None


async def test_off_with_tailscale_down_retries_quietly(fake, clock):
    fake.set_serve(ours_config())
    fake.env("FAKE_TS_STATE", "down")
    m = RemoteManager(fake.ts, PORT)
    assert (await m.apply("off"))["state"] == "off"
    fake.env("FAKE_TS_STATE", "running")
    clock.advance(remote.CACHE_SECONDS + 1)
    assert (await m.status())["state"] == "off"
    assert parse_serve_status(fake.serve_cfg()).proxy is None


async def test_off_without_tailscale_installed(tmp_path, clock):
    m = RemoteManager(Tailscale(str(tmp_path / "missing")), PORT)
    assert (await m.apply("off"))["state"] == "off"


async def test_lan_mode(fake, clock, monkeypatch):
    addrs = ["192.168.1.20", "10.0.0.5"]
    monkeypatch.setattr(remote, "lan_addresses", lambda: list(addrs))
    m = RemoteManager(fake.ts, PORT)
    await m.apply("tailscale")
    st = await m.apply("lan")
    assert (st["mode"], st["state"], st["url"]) == ("lan", "on", "http://192.168.1.20:8686")
    assert "http://192.168.1.20:8686" in st["message"]
    assert m.bind_addrs() == ["0.0.0.0"]
    assert await m.urls() == ["http://192.168.1.20:8686", "http://10.0.0.5:8686", LOCAL]
    assert parse_serve_status(fake.serve_cfg()).proxy is None  # Tailscale sharing switched off

    addrs[:] = []
    clock.advance(remote.CACHE_SECONDS + 1)
    st = await m.status()
    assert (st["state"], st["url"]) == ("error", "")
    assert m.bind_addrs() == ["0.0.0.0"]  # keep listening: the network may come back
    assert await m.urls() == [LOCAL]
    addrs[:] = ["192.168.50.2"]
    clock.advance(remote.CACHE_SECONDS + 1)
    assert (await m.status())["url"] == "http://192.168.50.2:8686"

    st = await m.apply("off")
    assert m.bind_addrs() == [] and st["state"] == "off" and await m.urls() == [LOCAL]


# ---------------------------------------------------------------------------
# RemoteManager (stub Tailscale): concurrency and odd failures
# ---------------------------------------------------------------------------


class StubTailscale:
    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.gate.set()
        self.raise_in_status: BaseException | None = None
        self.serve: str | None = None
        self.status_calls = 0

    async def status(self) -> TSStatus:
        self.status_calls += 1
        await self.gate.wait()
        if self.raise_in_status:
            raise self.raise_in_status
        return parse_status(STATUS_RUNNING)

    async def serve_ports(self) -> dict[int, ServeInfo]:
        return {443: ServeInfo(proxy=self.serve)} if self.serve else {}

    async def enable_serve(self, port: int, https_port: int = 443) -> tuple[str, str]:
        self.serve = f"http://127.0.0.1:{port}"
        return TS_URL, ""

    async def disable_serve(self, https_port: int = 443) -> None:
        self.serve = None

    async def cancel_pending(self) -> None:
        pass


async def test_status_during_apply_reports_starting(clock):
    stub = StubTailscale()
    stub.gate.clear()
    m = RemoteManager(stub, PORT)  # type: ignore[arg-type]
    task = asyncio.ensure_future(m.apply("tailscale"))
    await asyncio.sleep(0.05)
    st = await asyncio.wait_for(m.status(), 1)  # must not wait for apply()
    assert (st["mode"], st["state"]) == ("tailscale", "starting")
    assert m.bind_addrs() == []
    stub.gate.set()
    assert (await task)["state"] == "on"


async def test_concurrent_status_calls_check_once(clock):
    stub = StubTailscale()
    m = RemoteManager(stub, PORT)  # type: ignore[arg-type]
    await m.apply("tailscale")
    clock.advance(remote.CACHE_SECONDS + 1)
    before = stub.status_calls
    results = await asyncio.gather(*(m.status() for _ in range(10)))
    assert all(r["state"] == "on" for r in results)
    assert stub.status_calls == before + 1


async def test_unexpected_errors_become_a_plain_error_state(clock):
    stub = StubTailscale()
    stub.raise_in_status = RuntimeError("boom")
    st = await RemoteManager(stub, PORT).apply("tailscale")  # type: ignore[arg-type]
    assert (st["state"], st["message"]) == ("error", remote.MSG_CHECK_FAILED)
    stub.raise_in_status = UserError("Plain words.")
    st = await RemoteManager(stub, PORT).apply("tailscale")  # type: ignore[arg-type]
    assert (st["state"], st["message"]) == ("error", "Plain words.")


async def test_cancelled_apply_releases_the_lock(clock):
    stub = StubTailscale()
    stub.gate.clear()
    m = RemoteManager(stub, PORT)  # type: ignore[arg-type]
    task = asyncio.ensure_future(m.apply("tailscale"))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    stub.gate.set()
    assert (await asyncio.wait_for(m.apply("tailscale"), 2))["state"] == "on"


def test_bind_addrs_follow_the_mode():
    m = RemoteManager(Tailscale("/nonexistent"), PORT)
    assert m.bind_addrs() == []
    m._mode = "lan"
    assert m.bind_addrs() == ["0.0.0.0"]
    m._mode = "tailscale"
    assert m.bind_addrs() == []


def test_module_never_mentions_funnel_commands():
    src = Path(remote.__file__).read_text(encoding="utf-8")
    assert '"funnel"' not in src and "'funnel'" not in src


# ---------------------------------------------------------------------------
# Something else is already shared: parsing
# ---------------------------------------------------------------------------

GRAFANA = {"Proxy": "http://127.0.0.1:3000"}


def with_path(cfg: dict, port: int = 443, path: str = "/grafana") -> dict:
    """The config with one more path shared on that port (by something else)."""
    cfg = json.loads(json.dumps(cfg))
    cfg.setdefault("TCP", {})[str(port)] = {"HTTPS": True}
    cfg.setdefault("Web", {}).setdefault(f"{DNS}:{port}", {"Handlers": {}})["Handlers"][path] = dict(GRAFANA)
    return cfg


def window_config(target: str = OTHER, port: int = 443) -> dict:
    """What `tailscale serve <target>` without --bg shares while its window is open."""
    return {"Foreground": {"session-1": ours_config(target, port=port)}}


def test_parse_serve_ports_reads_every_port():
    cfg = merged(ours_config(OTHER), ours_config(LOCAL, port=8443), ours_config("http://127.0.0.1:3000", funnel=True, port=10000),
                 {"TCP": {"22": {"TCPForward": "127.0.0.1:22"}, "8080": {"HTTP": True}}})
    ports = parse_serve_ports(cfg)
    assert sorted(ports) == [22, 443, 8080, 8443, 10000]
    assert ports[443] == ServeInfo(proxy=OTHER) and ports[8443] == ServeInfo(proxy=LOCAL)
    assert ports[10000] == ServeInfo(proxy="http://127.0.0.1:3000", funnel=True)
    assert ports[22].via == "tcp" and ports[8080].what == "http"
    assert ports[8443].off_args(8443) == ["serve", "--https=8443", "--set-path=/", "off"]
    assert parse_serve_status(cfg, 8443) == ServeInfo(proxy=LOCAL) and parse_serve_status(cfg, 9999) == ServeInfo()
    # Funnel on one port says nothing about the others.
    assert not ports[443].funnel and not ports[8443].funnel
    # Strange keys and values are skipped, never an error.
    junk = {"TCP": {"x": {"TCPForward": "a"}, "70000": {"TCPForward": "a"}, "443": "x", 8443: {"TCPForward": "b:1"}},
            "Web": {"no-port": {"Handlers": {"/": GRAFANA}}, f"{DNS}:0": {"Handlers": {"/": GRAFANA}},
                    f"{DNS}:99999": {"Handlers": {"/": GRAFANA}}, f"{DNS}:8443x": {"Handlers": {"/": GRAFANA}}},
            "AllowFunnel": {f"{DNS}:443": False, "443": True, f"{DNS}:x": True}, "Foreground": ["x"]}
    assert parse_serve_ports(junk) == {8443: ServeInfo(other="a direct connection to b:1", what="tcp", detail="b:1", via="tcp")}
    assert parse_serve_ports([]) == {} and parse_serve_ports({"Foreground": {"s": "x"}}) == {}


def test_parse_serve_ports_sees_what_an_open_window_shares():
    ports = parse_serve_ports(window_config())
    assert ports == {443: ServeInfo(proxy=OTHER, foreground=True)}
    assert ports[443].foreign(PORT) and not ports[443].replaceable  # only its own window can end it
    # A window that shares only another path still holds the whole port.
    only_path = {"Foreground": {"s": {"TCP": {"443": {"HTTPS": True}},
                                      "Web": {f"{DNS}:443": {"Handlers": {"/docs": GRAFANA}}}}}}
    info = parse_serve_status(only_path)
    assert info.foreground and info.foreign(PORT) and not info.replaceable
    # The saved share and a window's share on another port don't mix.
    both = parse_serve_ports(merged(ours_config(), window_config(port=8443)))
    assert both[443] == ServeInfo(proxy=LOCAL) and both[8443].foreground


@pytest.mark.parametrize("target,expect", [
    ("http://127.0.0.1:8765", ("127.0.0.1", 8765)), ("http://localhost:3000/", ("localhost", 3000)),
    ("8765", ("127.0.0.1", 8765)), ("127.0.0.1:8765", ("127.0.0.1", 8765)), ("http://[::1]:8765", ("::1", 8765)),
    ("https+insecure://localhost:9443", ("localhost", 9443)), ("http://127.0.0.1", ("127.0.0.1", 80)),
    ("https://localhost", ("localhost", 443)), ("tcp://127.0.0.1:22", ("127.0.0.1", 22)),
    ("https://example.com", None), ("http://192.168.1.5:80", None), ("http://100.101.102.103:8765", None),
    ("unix:/var/run/app.sock", None), ("ftp://127.0.0.1:21", None), ("http://127.0.0.1:99999", None),
    ("0", None), ("tcp://127.0.0.1", None), ("", None), (None, None), ("http://127.0.0.1:87\n65", None),
])
def test_local_address(target, expect):
    assert local_address(target) == expect


def test_tailnet_url():
    assert tailnet_url(DNS) == TS_URL and tailnet_url(DNS, 443) == TS_URL
    assert tailnet_url(DNS, 8443) == TS_URL_8443


def test_conflict_summary_says_what_is_in_the_way():
    info = ServeInfo(proxy=OTHER)
    leftover = conflict_summary(info, False)
    assert OTHER in leftover and "nothing is running there any more" in leftover and "leftover" in leftover
    running = conflict_summary(info, True, "example.exe")
    assert "(example.exe)" in running and "running right now at " + OTHER in running
    assert "()" not in conflict_summary(info, True) and "running right now" in conflict_summary(info, True)
    assert "already set up for another program at " + OTHER in conflict_summary(info)  # couldn't tell
    away = conflict_summary(ServeInfo(proxy="https://example.com"), None)
    assert "another address (https://example.com)" in away and "running" not in away
    folder = conflict_summary(parse_serve_status({"Web": {f"{DNS}:443": {"Handlers": {"/": {"Path": "C:\\share"}}}}}))
    assert "something else (a shared folder)" in folder
    window = conflict_summary(ServeInfo(proxy=OTHER, foreground=True), True, "example.exe")
    assert "right now" in window and "free again when that program closes" in window
    assert "port 8443" in conflict_summary(info, False, https_port=8443) and "port" not in leftover
    for text in (leftover, running, away, folder, window):
        assert text[0].isupper() and text.endswith(".") and "tailscale serve" not in text  # no terminal talk
    # A program name is shown as it is, cut short, without line breaks.
    assert "a b" in conflict_summary(info, True, "a\nb") and len(conflict_summary(info, True, "x" * 500)) < 300


# ---------------------------------------------------------------------------
# Something else is already shared: the CLI wrapper
# ---------------------------------------------------------------------------


async def test_enable_and_disable_serve_on_another_port(fake):
    fake.set_serve(with_path(ours_config(OTHER)))
    assert await fake.ts.enable_serve(PORT, 8443) == (TS_URL_8443, "")
    assert serve_cmds(fake.calls()) == [["serve", "--bg", "--yes", "--https=8443", LOCAL]]
    cfg = fake.serve_cfg()
    assert parse_serve_ports(cfg) == {443: ServeInfo(proxy=OTHER), 8443: ServeInfo(proxy=LOCAL)}
    assert await fake.ts.enable_serve(PORT, 8443) == (TS_URL_8443, "")  # already ours: nothing runs
    assert len(serve_cmds(fake.calls())) == 1
    with pytest.raises(ServeConflict):  # 443 is still the other program's
        await fake.ts.enable_serve(PORT)
    await fake.ts.disable_serve(8443)
    assert serve_cmds(fake.calls())[-1] == ["serve", "--https=8443", "--set-path=/", "off"]
    assert fake.serve_cfg() == with_path(ours_config(OTHER))  # 443 and its other path: untouched
    for bad in (0, 70000, "8443", True):
        with pytest.raises(ValueError):
            await fake.ts.enable_serve(PORT, bad)
        with pytest.raises(ValueError):
            await fake.ts.disable_serve(bad)


async def test_disable_serve_leaves_other_paths_of_the_port_alone(fake):
    fake.set_serve(with_path(ours_config()))
    await fake.ts.disable_serve()
    assert fake.serve_cfg() == with_path({})  # "/grafana" on 443 is still shared


async def test_remove_share_only_when_it_is_still_that_target(fake):
    start = with_path(merged(ours_config(OTHER), ours_config("http://127.0.0.1:3000", port=8443)))
    fake.set_serve(start)
    for wrong in ("http://127.0.0.1:9999", "", LOCAL, OTHER + "/"):
        assert await fake.ts.remove_share(443, wrong) is False
    assert await fake.ts.remove_share(10000, OTHER) is False  # nothing there
    assert serve_cmds(fake.calls()) == [] and fake.serve_cfg() == start
    assert await fake.ts.remove_share(443, OTHER) is True
    assert serve_cmds(fake.calls()) == [OFF]
    # Only "/" on 443 went: the other path and the other port are as they were.
    assert fake.serve_cfg() == with_path(ours_config("http://127.0.0.1:3000", port=8443))
    assert await fake.ts.remove_share(443, OTHER) is False  # gone: nothing more to do
    assert len(serve_cmds(fake.calls())) == 1


async def test_remove_share_kinds(fake):
    fake.set_serve({"TCP": {"443": {"TCPForward": "127.0.0.1:22"}}})
    assert await fake.ts.remove_share(443, "127.0.0.1:22") is True
    assert serve_cmds(fake.calls()) == [["serve", "--tcp=443", "off"]] and fake.serve_cfg() == {}
    # What a still-open `tailscale serve` window shares can't be removed from outside: not tried.
    fake.set_serve(window_config())
    assert await fake.ts.remove_share(443, OTHER) is False
    assert len(serve_cmds(fake.calls())) == 1 and fake.serve_cfg() == window_config()
    fake.set_serve(ours_config(OTHER))
    fake.env("FAKE_TS_OFF_FAIL", "1")
    with pytest.raises(UserError) as ei:
        await fake.ts.remove_share(443, OTHER)
    assert "access denied" in ei.value.message.lower() and fake.serve_cfg() == ours_config(OTHER)


# ---------------------------------------------------------------------------
# Something else is already shared: what the status says
# ---------------------------------------------------------------------------


async def test_conflict_status_for_a_leftover(fake, clock, probe):
    fake.set_serve(ours_config(OTHER))
    st = await RemoteManager(fake.ts, PORT).apply("tailscale")
    assert (st["mode"], st["state"], st["url"], st["actionUrl"]) == ("tailscale", "error", "", "")
    c = st["conflict"]
    assert c == {"target": OTHER, "listening": False, "program": "", "summary": conflict_summary(ServeInfo(proxy=OTHER), False),
                 "address": TS_URL, "canReplace": True, "keepBothUrl": TS_URL_8443,
                 "command": "tailscale serve --https=443 --set-path=/ off"}
    assert st["message"] == f"{c['summary']} {remote.MSG_CONFLICT_NEXT}"
    assert "leftover" in st["message"] and "Settings → Remote access" in st["message"]
    assert probe.asked == [("127.0.0.1", 8765)]
    assert serve_cmds(fake.calls()) == [] and fake.serve_cfg() == ours_config(OTHER)  # only looked


async def test_conflict_status_for_a_running_program(fake, clock, probe):
    fake.set_serve(ours_config(OTHER))
    probe.listening, probe.program = True, "example.exe"
    c = (await RemoteManager(fake.ts, PORT).apply("tailscale"))["conflict"]
    assert (c["listening"], c["program"]) == (True, "example.exe")
    assert "(example.exe)" in c["summary"] and "running right now" in c["summary"]
    probe.program = ""  # Windows wouldn't say which program
    c = (await RemoteManager(fake.ts, PORT).apply("tailscale"))["conflict"]
    assert (c["listening"], c["program"]) == (True, "") and "Another program on this PC is using" in c["summary"]


@pytest.mark.parametrize("cfg,target,replace,command", [
    (ours_config("https://example.com"), "https://example.com", True, "tailscale serve --https=443 --set-path=/ off"),
    ({"Web": {f"{DNS}:443": {"Handlers": {"/": {"Path": "C:\\share"}}}}}, "C:\\share", True,
     "tailscale serve --https=443 --set-path=/ off"),
    ({"TCP": {"443": {"TCPForward": "db.example.com:5432"}}}, "db.example.com:5432", True, "tailscale serve --tcp=443 off"),
    (window_config("https://example.com"), "https://example.com", False, ""),
])
async def test_conflict_status_for_other_kinds(fake, clock, probe, cfg, target, replace, command):
    fake.set_serve(cfg)
    st = await RemoteManager(fake.ts, PORT).apply("tailscale")
    c = st["conflict"]
    assert st["state"] == "error" and (c["target"], c["listening"], c["program"]) == (target, None, "")
    assert (c["canReplace"], c["command"], c["keepBothUrl"]) == (replace, command, TS_URL_8443)
    assert probe.asked == []  # not a program on this PC: nothing to knock on


async def test_a_tcp_forward_to_this_pc_is_probed_too(fake, clock, probe):
    fake.set_serve({"TCP": {"443": {"TCPForward": "127.0.0.1:5900"}}})
    probe.listening = True
    c = (await RemoteManager(fake.ts, PORT).apply("tailscale"))["conflict"]
    assert probe.asked == [("127.0.0.1", 5900)] and c["listening"] is True


async def test_probe_trouble_never_fails_the_status(fake, clock, probe):
    fake.set_serve(ours_config(OTHER))
    probe.listening = RuntimeError("boom")
    st = await RemoteManager(fake.ts, PORT).apply("tailscale")
    assert st["state"] == "error" and (st["conflict"]["listening"], st["conflict"]["program"]) == (None, "")
    assert "already set up for another program" in st["message"]
    probe.listening, probe.program = True, OSError("no")
    st = await RemoteManager(fake.ts, PORT).apply("tailscale")
    assert st["conflict"]["listening"] is None and st["conflict"]["target"] == OTHER


async def test_is_listening_is_quick_and_never_raises(monkeypatch):
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        assert await REAL_IS_LISTENING("127.0.0.1", port) is True
    finally:
        server.close()
        await server.wait_closed()
    monkeypatch.setattr(remote, "PROBE_TIMEOUT", 3.0)  # (Windows takes ~2 s to refuse a closed local port)
    assert await REAL_IS_LISTENING("127.0.0.1", port) is False  # closed again
    assert await REAL_IS_LISTENING("no such host.invalid", 80) is False

    async def never(*a, **kw):
        await asyncio.sleep(60)

    monkeypatch.setattr(remote, "PROBE_TIMEOUT", 0.2)
    monkeypatch.setattr(asyncio, "open_connection", never)
    t0 = time.monotonic()
    assert await REAL_IS_LISTENING("127.0.0.1", port) is False  # no answer in time: nothing there
    assert time.monotonic() - t0 < 2


async def test_listening_program_is_windows_only_and_has_a_deadline(monkeypatch):
    from architect import llamasrv

    asked: list[int] = []

    def slow(port: int) -> str:
        asked.append(port)
        time.sleep(0.6)
        return "slow.exe"

    monkeypatch.setattr(llamasrv, "listening_program", slow)
    monkeypatch.setattr(remote.sys, "platform", "linux")
    assert await REAL_LISTENING_PROGRAM(8765) == "" and asked == []
    monkeypatch.setattr(remote.sys, "platform", "win32")
    monkeypatch.setattr(remote, "PROGRAM_TIMEOUT", 0.1)
    t0 = time.monotonic()
    assert await REAL_LISTENING_PROGRAM(8765) == ""  # gave up waiting; the status goes on without a name
    assert time.monotonic() - t0 < 0.5 and asked == [8765]
    monkeypatch.setattr(remote, "PROGRAM_TIMEOUT", 5.0)
    monkeypatch.setattr(llamasrv, "listening_program", lambda port: "example.exe")
    assert await REAL_LISTENING_PROGRAM(8765) == "example.exe"
    monkeypatch.setattr(llamasrv, "listening_program", lambda port: None)
    assert await REAL_LISTENING_PROGRAM(8765) == ""
    await asyncio.sleep(0.6)  # let the slow worker thread finish before the loop closes


# ---------------------------------------------------------------------------
# "Replace": the owner gives the address to Architect
# ---------------------------------------------------------------------------


async def test_replace_removes_the_other_share_and_shares_architect(fake, clock, tmp_path):
    state = tmp_path / "remote.json"
    start = with_path(merged(ours_config(OTHER), ours_config("http://127.0.0.1:3000", port=8443)))
    fake.set_serve(start)
    m = RemoteManager(fake.ts, PORT, state_path=state)
    st = await m.apply("tailscale")
    assert st["conflict"]["target"] == OTHER and serve_cmds(fake.calls()) == []
    st = await m.resolve("replace", st["conflict"]["target"])
    assert st == {"mode": "tailscale", "state": "on", "url": TS_URL, "actionUrl": "",
                  "message": remote.MSG_TS_ON.format(url=TS_URL)}
    assert serve_cmds(fake.calls()) == [OFF, ["serve", "--bg", "--yes", "--https=443", LOCAL]]
    # Only "/" on 443 changed hands: the other path and the other port are as they were.
    assert fake.serve_cfg() == with_path(merged(ours_config(), ours_config("http://127.0.0.1:3000", port=8443)))
    assert await m.urls() == [TS_URL, LOCAL]
    assert json.loads(state.read_text()) == {"servedPort": PORT}  # still the usual address: no port to remember


async def test_replace_does_nothing_when_something_else_is_there_by_now(fake, clock):
    fake.set_serve(ours_config(OTHER))
    m = RemoteManager(fake.ts, PORT)
    shown = (await m.apply("tailscale"))["conflict"]["target"]
    fake.set_serve(ours_config("http://127.0.0.1:9999"))  # changed behind the page's back
    st = await m.resolve("replace", shown)
    assert st["state"] == "error" and st["conflict"]["target"] == "http://127.0.0.1:9999"  # the fresh status
    assert serve_cmds(fake.calls()) == [] and fake.serve_cfg() == ours_config("http://127.0.0.1:9999")
    for wrong in ("", "http://127.0.0.1:99", "tailscale"):
        assert (await m.resolve("replace", wrong))["state"] == "error"
    assert serve_cmds(fake.calls()) == []


async def test_replace_with_nothing_in_the_way_just_turns_tailscale_on(fake, clock):
    m = RemoteManager(fake.ts, PORT)
    st = await m.resolve("replace", OTHER)  # it was removed by hand meanwhile
    assert (st["state"], st["url"]) == ("on", TS_URL) and "conflict" not in st
    assert serve_cmds(fake.calls()) == [["serve", "--bg", "--yes", "--https=443", LOCAL]]
    assert m.mode == "tailscale"
    st = await m.resolve("replace", LOCAL)  # Architect's own share is never "replaced"
    assert st["state"] == "on" and len(serve_cmds(fake.calls())) == 1


async def test_replace_a_direct_connection(fake, clock):
    fake.set_serve({"TCP": {"443": {"TCPForward": "127.0.0.1:22"}, "22": {"TCPForward": "127.0.0.1:22"}}})
    m = RemoteManager(fake.ts, PORT)
    st = await m.resolve("replace", (await m.apply("tailscale"))["conflict"]["target"])
    assert st["state"] == "on"
    assert serve_cmds(fake.calls()) == [["serve", "--tcp=443", "off"], ["serve", "--bg", "--yes", "--https=443", LOCAL]]
    assert fake.serve_cfg()["TCP"] == {"22": {"TCPForward": "127.0.0.1:22"}, "443": {"HTTPS": True}}


async def test_replace_never_touches_an_open_windows_share(fake, clock):
    fake.set_serve(window_config())
    m = RemoteManager(fake.ts, PORT)
    st = await m.apply("tailscale")
    assert st["conflict"]["canReplace"] is False and st["conflict"]["command"] == ""
    assert "free again when that program closes" in st["message"]
    st = await m.resolve("replace", st["conflict"]["target"])
    assert st["state"] == "error" and st["conflict"]["canReplace"] is False
    assert serve_cmds(fake.calls()) == [] and fake.serve_cfg() == window_config()


async def test_replace_makes_a_public_share_private(fake, clock):
    """The other share had Funnel on (public internet): Architect's never has."""
    fake.set_serve(ours_config(OTHER, funnel=True))
    m = RemoteManager(fake.ts, PORT)
    st = await m.resolve("replace", (await m.apply("tailscale"))["conflict"]["target"])
    assert st["state"] == "on" and "AllowFunnel" not in fake.serve_cfg()
    assert parse_serve_status(fake.serve_cfg()) == ServeInfo(proxy=LOCAL)


async def test_never_on_while_funnel_is_on_for_architects_port(fake, clock):
    for port in (443, 8443):
        fake.set_serve(merged(ours_config(OTHER), ours_config(funnel=True, port=port)) if port != 443
                       else ours_config(funnel=True))
        m = RemoteManager(fake.ts, PORT)
        m._https_port = port
        fake.env("FAKE_TS_SERVE", "fail")  # `tailscale serve` can't make it private right now
        st = await m.apply("tailscale")
        assert st["state"] == "error" and st["url"] == "" and await m.urls() == [LOCAL]
        fake.env("FAKE_TS_SERVE", "ok")
        st = await m.apply("tailscale")
        assert (st["state"], st["url"]) == ("on", tailnet_url(DNS, port))
        assert "AllowFunnel" not in fake.serve_cfg()


async def test_replace_that_tailscale_refuses_keeps_the_choice_open(fake, clock):
    fake.set_serve(ours_config(OTHER))
    m = RemoteManager(fake.ts, PORT)
    shown = (await m.apply("tailscale"))["conflict"]["target"]
    fake.env("FAKE_TS_OFF_FAIL", "1")
    with pytest.raises(UserError) as ei:
        await m.resolve("replace", shown)
    assert "remove the other share" in ei.value.message
    st = await m.status()
    assert st["state"] == "error" and st["conflict"]["target"] == OTHER
    assert fake.serve_cfg() == ours_config(OTHER) and not m._lock.locked()


async def test_resolve_rejects_unknown_choices(fake, clock):
    m = RemoteManager(fake.ts, PORT)
    for bad in ("", "off", "REPLACE", "keep both", None, "funnel"):
        with pytest.raises(UserError):
            await m.resolve(bad, OTHER)
    assert m.mode == "off" and fake.calls() == []


async def test_resolve_while_tailscale_is_not_ready_says_what_it_needs(fake, clock):
    fake.env("FAKE_TS_STATE", "needslogin")
    m = RemoteManager(fake.ts, PORT)
    for how in ("replace", "keep-both"):
        st = await m.resolve(how, OTHER)
        assert st["state"] == "needs-login" and "conflict" not in st
    assert serve_cmds(fake.calls()) == [] and m._https_port == 443


# ---------------------------------------------------------------------------
# "Keep both": Architect on its own port
# ---------------------------------------------------------------------------


async def test_keep_both_shares_architect_on_8443_and_remembers_it(fake, clock, tmp_path):
    state = tmp_path / "remote.json"
    fake.set_serve(with_path(ours_config(OTHER)))
    m = RemoteManager(fake.ts, PORT, state_path=state)
    assert (await m.apply("tailscale"))["conflict"]["keepBothUrl"] == TS_URL_8443
    st = await m.resolve("keep-both")
    assert st == {"mode": "tailscale", "state": "on", "url": TS_URL_8443, "actionUrl": "",
                  "message": remote.MSG_TS_ON.format(url=TS_URL_8443)}
    assert serve_cmds(fake.calls()) == [["serve", "--bg", "--yes", "--https=8443", LOCAL]]
    assert fake.serve_cfg() == merged(with_path(ours_config(OTHER)), ours_config(port=8443))  # 443: untouched
    assert await m.urls() == [TS_URL_8443, LOCAL]
    assert json.loads(state.read_text()) == {"servedPort": PORT, "httpsPort": 8443}

    # After a restart: the same address, nothing to choose, nothing run again.
    again = RemoteManager(fake.ts, PORT, state_path=state)
    st = await again.apply("tailscale")
    assert (st["state"], st["url"]) == ("on", TS_URL_8443) and "conflict" not in st
    assert len(serve_cmds(fake.calls())) == 1
    clock.advance(remote.CACHE_SECONDS + 1)
    assert (await again.status())["url"] == TS_URL_8443


async def test_a_conflict_that_went_away_by_itself_is_not_shown_any_longer(fake, clock, probe):
    """The other share is removed by hand while Architect may not run `tailscale serve` again yet
    (it tried a moment ago): the status no longer offers choices for something that is gone."""
    fake.env("FAKE_TS_SERVE", "fail")
    m = RemoteManager(fake.ts, PORT)
    assert (await m.apply("tailscale"))["state"] == "error"  # tried, and Tailscale refused
    fake.set_serve(ours_config(OTHER))
    clock.advance(remote.CACHE_SECONDS + 1)
    assert (await m.status())["conflict"]["target"] == OTHER
    fake.set_serve({})
    fake.env("FAKE_TS_SERVE", "ok")
    clock.advance(remote.CACHE_SECONDS + 1)
    st = await m.status()
    assert st["state"] == "starting" and "conflict" not in st
    assert len(serve_cmds(fake.calls())) == 1  # not tried again yet
    clock.advance(remote.ENABLE_RETRY_SECONDS)
    st = await m.status()
    assert (st["state"], st["url"]) == ("on", TS_URL) and "conflict" not in st


async def test_keep_both_takes_the_next_free_port(fake, clock, tmp_path, probe):
    state = tmp_path / "remote.json"
    taken = merged(ours_config(OTHER), ours_config("http://127.0.0.1:3000", port=8443))
    fake.set_serve(taken)
    m = RemoteManager(fake.ts, PORT, state_path=state)
    assert (await m.apply("tailscale"))["conflict"]["keepBothUrl"] == f"https://{DNS}:10000"
    st = await m.resolve("keep-both")
    assert (st["state"], st["url"]) == ("on", f"https://{DNS}:10000")
    assert serve_cmds(fake.calls()) == [["serve", "--bg", "--yes", "--https=10000", LOCAL]]
    assert json.loads(state.read_text()) == {"servedPort": PORT, "httpsPort": 10000}
    assert fake.serve_cfg() == merged(taken, ours_config(port=10000))


@pytest.mark.parametrize("on_8443", [
    ours_config("http://127.0.0.1:3000", port=8443),  # another program's share
    window_config(port=8443),  # an open `tailscale serve` window
    {"TCP": {"8443": {"TCPForward": "127.0.0.1:22"}}},
    {"TCP": {"8443": {"HTTPS": True}}, "Web": {f"{DNS}:8443": {"Handlers": {"/x": GRAFANA}}},
     "AllowFunnel": {f"{DNS}:8443": True}},  # only another path, but public: sharing there would change that
])
async def test_keep_both_is_not_offered_when_every_port_is_taken(fake, clock, tmp_path, on_8443):
    state = tmp_path / "remote.json"
    full = merged(ours_config(OTHER), on_8443, ours_config("http://127.0.0.1:4000", port=10000))
    fake.set_serve(full)
    m = RemoteManager(fake.ts, PORT, state_path=state)
    st = await m.apply("tailscale")
    assert st["conflict"]["keepBothUrl"] == "" and st["conflict"]["canReplace"] is True
    st = await m.resolve("keep-both")  # asked anyway: nothing happens
    assert st["state"] == "error" and st["conflict"]["keepBothUrl"] == ""
    assert serve_cmds(fake.calls()) == [] and fake.serve_cfg() == full
    assert not state.exists() and m._https_port == 443


async def test_another_programs_funnel_on_443_is_left_alone(fake, clock, tmp_path):
    """Only another path (``/hook``) is shared on 443, but through Funnel (public): sharing "/"
    there would switch that Funnel off, so Architect asks, and "Keep both" goes to 8443."""
    public = {"TCP": {"443": {"HTTPS": True}}, "Web": {f"{DNS}:443": {"Handlers": {"/hook": GRAFANA}}},
              "AllowFunnel": {f"{DNS}:443": True}}
    fake.set_serve(public)
    m = RemoteManager(fake.ts, PORT, state_path=tmp_path / "remote.json")
    st = await m.apply("tailscale")
    assert st["state"] == "error" and st["conflict"]["keepBothUrl"] == TS_URL_8443
    assert "Funnel" in st["message"] or "Funnel" in st["conflict"].get("message", "")
    assert serve_cmds(fake.calls()) == [] and fake.serve_cfg() == public
    st = await m.resolve("keep-both")
    assert (st["state"], st["url"]) == ("on", TS_URL_8443)
    assert fake.serve_cfg() == merged(public, ours_config(port=8443))
    assert fake.serve_cfg()["AllowFunnel"] == {f"{DNS}:443": True}  # still public, as its owner set it


async def test_keep_both_reuses_a_port_that_already_shares_architect(fake, clock):
    """E.g. remote.json was lost: the share on 8443 that points at Architect is Architect's."""
    fake.set_serve(merged(ours_config(OTHER), ours_config(port=8443)))
    m = RemoteManager(fake.ts, PORT)
    assert (await m.apply("tailscale"))["conflict"]["keepBothUrl"] == TS_URL_8443
    st = await m.resolve("keep-both")
    assert (st["state"], st["url"]) == ("on", TS_URL_8443) and serve_cmds(fake.calls()) == []


async def test_keep_both_never_picks_the_gateways_own_port(fake, clock):
    """Tailscale passes the Host on (``pc.ts.net:8443``); on a gateway that itself listens on
    8443 that looks like DNS rebinding and is refused."""
    fake.set_serve(ours_config(OTHER))
    m = RemoteManager(fake.ts, 8443)
    assert (await m.apply("tailscale"))["conflict"]["keepBothUrl"] == f"https://{DNS}:10000"
    st = await m.resolve("keep-both")
    assert st["url"] == f"https://{DNS}:10000"
    assert serve_cmds(fake.calls()) == [["serve", "--bg", "--yes", "--https=10000", "http://127.0.0.1:8443"]]


async def test_off_and_home_wifi_remove_only_architects_share_on_its_port(fake, clock, tmp_path, monkeypatch):
    monkeypatch.setattr(remote, "_raw_ipv4s", lambda: ("192.168.1.20", ["192.168.1.20"]))
    state = tmp_path / "remote.json"
    others = with_path(with_path(ours_config(OTHER)), port=8443)
    for mode in ("off", "lan"):
        fake.set_serve(others)
        m = RemoteManager(fake.ts, PORT, state_path=state)
        await m.apply("tailscale")
        assert (await m.resolve("keep-both"))["url"] == TS_URL_8443
        n = len(serve_cmds(fake.calls()))
        st = await m.apply(mode)
        assert st["state"] == ("off" if mode == "off" else "on") and "conflict" not in st
        assert serve_cmds(fake.calls())[n:] == [["serve", "--https=8443", "--set-path=/", "off"]]
        assert fake.serve_cfg() == others  # the other share, and the other paths on both ports
        # The choice outlives Off: turning Tailscale on again gives the same address, unasked.
        assert json.loads(state.read_text()) == {"servedPort": None, "httpsPort": 8443}
        st = await RemoteManager(fake.ts, PORT, state_path=state).apply("tailscale")
        assert (st["state"], st["url"]) == ("on", TS_URL_8443)
        await RemoteManager(fake.ts, PORT, state_path=state).apply("off")
        state.unlink()


async def test_off_finds_architects_share_on_another_port_without_the_state_file(fake, clock):
    fake.set_serve(merged(ours_config(OTHER), ours_config(port=10000), ours_config("http://127.0.0.1:3000", port=8443)))
    st = await RemoteManager(fake.ts, PORT).apply("off")
    assert st["state"] == "off"
    assert serve_cmds(fake.calls()) == [["serve", "--https=10000", "--set-path=/", "off"]]
    assert fake.serve_cfg() == merged(ours_config(OTHER), ours_config("http://127.0.0.1:3000", port=8443))


async def test_old_share_on_the_kept_port_is_replaced_after_a_port_change(fake, clock, tmp_path):
    state = tmp_path / "remote.json"
    state.write_text(json.dumps({"servedPort": PORT, "httpsPort": 8443}))
    fake.set_serve(merged(ours_config(OTHER), ours_config(port=8443)))
    m = RemoteManager(fake.ts, 9000, state_path=state)  # Architect restarted with --port 9000
    st = await m.apply("tailscale")
    assert (st["state"], st["url"]) == ("on", TS_URL_8443)
    assert serve_cmds(fake.calls()) == [["serve", "--https=8443", "--set-path=/", "off"],
                                        ["serve", "--bg", "--yes", "--https=8443", "http://127.0.0.1:9000"]]
    assert json.loads(state.read_text()) == {"servedPort": 9000, "httpsPort": 8443}
    assert parse_serve_status(fake.serve_cfg()) == ServeInfo(proxy=OTHER)


async def test_conflict_on_the_kept_port_offers_the_way_back(fake, clock, tmp_path, probe):
    """Architect was on 8443; meanwhile 443 became free and something else took 8443."""
    state = tmp_path / "remote.json"
    state.write_text(json.dumps({"servedPort": PORT, "httpsPort": 8443}))
    fake.set_serve(ours_config("http://127.0.0.1:3000", port=8443))
    m = RemoteManager(fake.ts, PORT, state_path=state)
    st = await m.apply("tailscale")
    c = st["conflict"]
    assert (c["address"], c["keepBothUrl"], c["command"]) == (TS_URL_8443, TS_URL,
                                                             "tailscale serve --https=8443 --set-path=/ off")
    assert "port 8443" in c["summary"]
    st = await m.resolve("keep-both")
    assert (st["state"], st["url"]) == ("on", TS_URL)
    assert json.loads(state.read_text()) == {"servedPort": PORT}
    assert fake.serve_cfg() == merged(ours_config("http://127.0.0.1:3000", port=8443), ours_config())


def test_https_port_state_file_problems(tmp_path):
    path = tmp_path / "remote.json"
    for value in ("8443", 443.5, 0, 70000, 3000, True, None, [8443], -8443):
        path.write_text(json.dumps({"servedPort": PORT, "httpsPort": value}))
        m = RemoteManager(StubTailscale(), PORT, state_path=path)
        assert (m._https_port, m._served_port) == (443, PORT)
    path.write_text(json.dumps({"httpsPort": 10000}))
    assert RemoteManager(StubTailscale(), PORT, state_path=path)._https_port == 10000
    assert RemoteManager(StubTailscale(), 10000, state_path=path)._https_port == 443  # the gateway's own port: never


async def test_keep_both_survives_consent_and_retries_on_the_same_port(fake, clock, tmp_path):
    state = tmp_path / "remote.json"
    fake.set_serve(ours_config(OTHER))
    fake.env("FAKE_TS_SERVE", "consent-exit")
    m = RemoteManager(fake.ts, PORT, state_path=state)
    st = await m.resolve("keep-both")
    assert st["state"] == "needs-https" and st["actionUrl"].startswith("https://login.tailscale.com/")
    assert json.loads(state.read_text()) == {"servedPort": None, "httpsPort": 8443}
    fake.env("FAKE_TS_SERVE", "ok")
    clock.advance(remote.ENABLE_RETRY_SECONDS + remote.CACHE_SECONDS)
    st = await m.status()
    assert (st["state"], st["url"]) == ("on", TS_URL_8443)
    assert parse_serve_status(fake.serve_cfg()) == ServeInfo(proxy=OTHER)
