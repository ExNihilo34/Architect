"""Remote access: Tailscale Serve (private HTTPS on your tailnet) or the home network.

Two ways to reach Architect from other devices:

* **Tailscale** (recommended): ``tailscale serve`` publishes the gateway
  (``http://127.0.0.1:<port>``) as ``https://<pc>.<tailnet>.ts.net`` to your own
  tailnet only. Architect never calls ``tailscale funnel`` (public internet).
  When that address already shares something else, Architect leaves it alone and
  says what is there; the owner then chooses, on the PC: give the address to
  Architect ("replace"), or keep both, with Architect on its own HTTPS port
  (``https://<pc>.<tailnet>.ts.net:8443``).
* **Home Wi-Fi only** ("lan"): the gateway also listens on 0.0.0.0 so devices on
  the same Wi-Fi can open ``http://<lan-ip>:<port>``.

Every device other than the PC itself still has to be paired (see the
gateway). See docs/dev/research/tailscale.md for the CLI details used here.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import ntpath
import os
import re
import subprocess
import socket
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from architect import procutil
from architect.config import read_json, write_json_atomic
from architect.schema import RemoteConflict, RemoteStatus, UserError

log = logging.getLogger(__name__)

MODES = ("off", "tailscale", "lan")
RESOLVES = ("replace", "keep-both")  # RemoteManager.resolve(): what to do about a conflict

# The HTTPS port of the PC's tailnet address that Architect shares itself on. 443 gives the plain
# https://<pc>.<tailnet>.ts.net. When something else is there and the owner chose "keep both",
# Architect uses the next free one of ALT_HTTPS_PORTS (the address then ends in ":8443").
# `tailscale serve --https=<port>` takes any port; 8443 and 10000 are the two other HTTPS
# ports Tailscale's own documentation names (for Funnel), so they are the least surprising.
HTTPS_PORT = 443
ALT_HTTPS_PORTS = (8443, 10000)
SERVE_PORTS = (HTTPS_PORT, *ALT_HTTPS_PORTS)

# Timeouts and intervals (seconds). Module-level so tests can shorten them.
STATUS_TIMEOUT = 10.0  # `tailscale status --json`
COMMAND_TIMEOUT = 15.0  # `tailscale serve status --json`, `serve ... off`
SERVE_TIMEOUT = 25.0  # `tailscale serve --bg ...` (may wait for web consent)
CONSENT_GRACE = 1.5  # after a consent URL appears, how long to wait for the CLI to exit
CACHE_SECONDS = 10.0  # RemoteManager.status() cache
PROBE_TIMEOUT = 1.0  # does a program answer where the other share points? (one TCP connect)
PROGRAM_TIMEOUT = 2.0  # which program listens there (Windows)
ENABLE_RETRY_SECONDS = 30.0  # min. gap between automatic `tailscale serve` attempts

_MAX_OUTPUT = 64 * 1024  # bytes of CLI output kept for parsing

DOWNLOAD_URL_WINDOWS = "https://tailscale.com/download/windows"
DOWNLOAD_URL = "https://tailscale.com/download"
ADMIN_DNS_URL = "https://login.tailscale.com/admin/dns"
ADMIN_MACHINES_URL = "https://login.tailscale.com/admin/machines"

_LOGIN_URL_RE = re.compile(r"https://login\.tailscale\.com/[^\s\"'<>`]+")
_TS_NET_URL_RE = re.compile(r"https://([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.ts\.net)(?![A-Za-z0-9.-])")
_DNS_RE = re.compile(
    r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")

# User-facing messages (plain English).
MSG_OFF = "Only this PC can use Architect right now."
MSG_INSTALL = ("To use Architect on your iPhone, install Tailscale (free) on this PC and on your iPhone, "
               "and sign in to both with the same account. Then come back here.")
MSG_NOT_RUNNING = "Tailscale is installed but isn't running. Open Tailscale from the Start menu, then try again."
MSG_LOGIN = "Tailscale is installed but not signed in. Open Tailscale on this PC and sign in, then come back here."
MSG_MACHINE_AUTH = ("Tailscale is waiting for this PC to be approved in your Tailscale admin console. "
                    "Approve it there, then come back here.")
MSG_STOPPED = "Tailscale is switched off on this PC. Open Tailscale and click Connect, then come back here."
MSG_TS_STARTING = "Tailscale is starting…"
MSG_TURNING_ON = "Turning on access through Tailscale…"
MSG_CONSENT = ("Tailscale needs your OK (one time) to give this PC a secure web address. Open the link, "
               "click Enable, then come back here. Architect finishes the setup by itself.")
MSG_HTTPS_OFF = ("Turn on MagicDNS and HTTPS Certificates in the Tailscale admin console (DNS page), "
                 "then come back here.")
MSG_TS_TIMEOUT = "Tailscale didn't respond in time. Make sure Tailscale is running, then try again."
MSG_SERVE_TIMEOUT = ("Tailscale didn't finish turning on access within 25 seconds. "
                     "Make sure Tailscale is running and signed in, then try again.")
MSG_TS_ON = "Your devices on Tailscale can open Architect at {url}. Pair each device once with a code."
MSG_LAN_ON = ("Devices on the same Wi-Fi or network as this PC can open Architect at {url}. Pair each device once "
              "with a code. If Windows asks about network access, click Allow. This mode isn't encrypted, "
              "so use it only on a network you trust.")
MSG_NO_LAN = ("This PC doesn't seem to be connected to a home network right now. Connect it to your router "
              "(Wi-Fi or cable); Architect will pick it up by itself.")
MSG_CHECK_FAILED = "Architect couldn't check remote access. Details are in the log."
# What a status with a conflict adds after the explanation, for places that show no buttons
# (the iPhone app, a web page from before the buttons existed).
MSG_CONFLICT_NEXT = ("Architect won't replace it without asking. On the PC, open Settings → Remote access "
                     "to choose what to do.")
MSG_RESOLVE = "Choose “replace” or “keep-both”."


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


@dataclass
class TSStatus:
    """What ``tailscale status --json`` says about this PC."""

    installed: bool = False
    running: bool = False  # BackendState == "Running"
    logged_in: bool = False
    backend_state: str = ""  # "" when tailscaled could not be reached
    dns_name: str = ""  # no trailing dot, e.g. "pc.tail1234.ts.net"
    ipv4: str = ""
    https_available: bool = False  # CertDomains is non-empty (HTTPS certificates enabled)
    auth_url: str = ""
    tailnet: str = ""
    error: str = ""  # plain English, when the CLI failed (extra; not in MODULES.md)


@dataclass
class ServeInfo:
    """What Tailscale Serve does with ``/`` on one port of this PC's tailnet address
    (``tailscale serve status --json``). All defaults: nothing is shared there."""

    proxy: Optional[str] = None  # Proxy target of the "/" handler
    other: str = ""  # "/" is used for something that isn't one proxy (described in English)
    funnel: bool = False  # AllowFunnel is on for some host:<port> (public internet!)
    what: str = ""  # with ``other``: folder | text | redirect | tcp | http | mixed
    detail: str = ""  # with ``other``: the folder, the address a connection is passed on to, …
    via: str = "https"  # how the port is served: https | http | tcp (decides the `off` command)
    foreground: bool = False  # shared by a `tailscale serve` without --bg that is still running

    @property
    def used(self) -> bool:
        """Something is shared at "/" on this port."""
        return bool(self.proxy or self.other)

    def foreign(self, port: int, own_ports: Sequence[int] = ()) -> bool:
        """True when what is shared here isn't Architect's gateway (``http://127.0.0.1:<port>``).
        ``own_ports``: other gateway ports Architect itself shared earlier (before a port change)."""
        if self.other:
            return True
        own = bool(self.proxy) and any(is_local_target(self.proxy, p) for p in (port, *own_ports))
        if self.funnel and not own:
            # Another program publishes something on this port through Funnel (on a path other
            # than "/"): sharing "/" here would switch its Funnel off. Never Architect's to change.
            return True
        return bool(self.proxy) and not own

    @property
    def target(self) -> str:
        """What is shared here, as the owner is shown it (and as "replace" names it):
        ``http://127.0.0.1:8765``, a folder, the address a connection is passed on to."""
        return _clip(self.proxy or self.detail or self.other or "", 200)

    @property
    def replaceable(self) -> bool:
        """Can `tailscale serve ... off` take it away? Not a share that lives only as long as
        its own `tailscale serve` window, and not the rare shapes Architect doesn't untangle."""
        return self.used and not self.foreground and self.what in ("", "folder", "text", "redirect", "tcp")

    def off_args(self, https_port: int = HTTPS_PORT) -> list[str]:
        """The `tailscale` arguments that remove this share and nothing else: only the "/"
        handler of this port (other paths on the port, and other ports, stay)."""
        if self.via == "tcp":
            return ["serve", f"--tcp={https_port}", "off"]
        return ["serve", f"--{'http' if self.via == 'http' else 'https'}={https_port}", "--set-path=/", "off"]

    def conflict(self, port: int, own_ports: Sequence[int] = (), https_port: int = HTTPS_PORT) -> str:
        """Plain-English reason Architect must not take this port over, or "" if it may."""
        return conflict_summary(self, https_port=https_port) if self.foreign(port, own_ports) else ""


class ServeConflict(UserError):
    """Tailscale Serve already shares something else there; Architect leaves it alone."""

    def __init__(self, message: str):
        super().__init__(message, 409)


class _NotInstalled(Exception):
    pass


class _Timeout(Exception):
    pass


# ---------------------------------------------------------------------------
# Pure helpers (parsing)
# ---------------------------------------------------------------------------


def _s(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _clip(text: str, limit: int = 200) -> str:
    text = _CONTROL_RE.sub(" ", text).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _valid_port(port: Any) -> bool:
    return isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535


def _check_port(port: Any) -> None:
    if not _valid_port(port):
        raise ValueError(f"invalid port: {port!r}")


def clean_dns_name(name: Any) -> str:
    """``"PC.tail1234.ts.net."`` -> ``"pc.tail1234.ts.net"``; "" if it isn't a valid DNS name."""
    n = _s(name).rstrip(".").lower()
    return n if _DNS_RE.match(n) else ""


def _first_ipv4(values: Any) -> str:
    if not isinstance(values, list):
        return ""
    for v in values:
        if not isinstance(v, str):
            continue
        try:
            ip = ipaddress.ip_address(v.strip())
        except ValueError:
            continue
        if ip.version == 4:
            return str(ip)
    return ""


def _is_https_url(url: str) -> bool:
    try:
        u = urlsplit(url)
    except ValueError:
        return False
    return u.scheme == "https" and bool(u.netloc) and not _CONTROL_RE.search(url) and " " not in url


def parse_status(data: Any) -> TSStatus:
    """Turn the ``tailscale status --json`` object into a TSStatus (installed=True).

    Keys are Go field names (BackendState, AuthURL, TailscaleIPs, CertDomains,
    Self{DNSName, TailscaleIPs}, CurrentTailnet{Name, MagicDNSSuffix}). Anything
    missing or of the wrong type is treated as absent.
    """
    st = TSStatus(installed=True)
    if not isinstance(data, dict):
        return st
    bs = _s(data.get("BackendState"))
    st.backend_state = bs
    st.running = bs == "Running"
    st.logged_in = bs in ("Running", "Starting", "Stopped", "NeedsMachineAuth")
    auth = _s(data.get("AuthURL"))
    st.auth_url = auth if _is_https_url(auth) and len(auth) <= 2048 else ""
    me = data.get("Self")
    if not isinstance(me, dict):
        me = {}
    st.dns_name = clean_dns_name(me.get("DNSName"))
    st.ipv4 = _first_ipv4(me.get("TailscaleIPs")) or _first_ipv4(data.get("TailscaleIPs"))
    certs = data.get("CertDomains")
    st.https_available = isinstance(certs, list) and any(_s(c) for c in certs)
    tn = data.get("CurrentTailnet")
    if isinstance(tn, dict):
        st.tailnet = _s(tn.get("Name")) or _s(tn.get("MagicDNSSuffix"))
    if not st.tailnet:
        st.tailnet = _s(data.get("MagicDNSSuffix")).rstrip(".")
    return st


def is_local_target(target: Any, port: int) -> bool:
    """True if a serve proxy target is Architect's gateway: http://127.0.0.1:<port> (or localhost)."""
    t = _s(target)
    if not t:
        return False
    if t.isdigit():
        return int(t) == port
    if "://" not in t:
        t = "http://" + t
    try:
        u = urlsplit(t)
        p = u.port
    except ValueError:
        return False
    return (u.scheme == "http" and (u.hostname or "") in ("127.0.0.1", "localhost", "::1")
            and p == port and u.path in ("", "/") and not u.query)


def _port_of(key: Any) -> Optional[int]:
    """The port of a serve config key: ``"443"`` or ``"pc.tailnet.ts.net:443"``."""
    text = key if isinstance(key, str) else str(key) if isinstance(key, int) and not isinstance(key, bool) else ""
    digits = text.rpartition(":")[2]
    if not (digits.isascii() and digits.isdigit() and len(digits) <= 5):
        return None
    port = int(digits)
    return port if _valid_port(port) else None


def _other(info: ServeInfo, what: str, text: str, detail: str = "") -> None:
    if not info.other:
        info.other, info.what, info.detail = text, what, _clip(detail, 200)


def _scan_serve(conf: Any, out: dict[int, ServeInfo], foreground: bool) -> None:
    """Add what one serve config (the saved one, or one `tailscale serve` window's) shares."""
    if not isinstance(conf, dict):
        return
    seen: set[int] = set()

    def at(port: int) -> ServeInfo:
        seen.add(port)
        return out.setdefault(port, ServeInfo())

    tcp = conf.get("TCP")
    if isinstance(tcp, dict):
        for key, h in tcp.items():
            port = _port_of(key)
            if port is None or not isinstance(h, dict):
                continue
            forward = _s(h.get("TCPForward"))
            if forward:
                info = at(port)
                info.via = "tcp"
                _other(info, "tcp", f"a direct connection to {_clip(forward, 120)}", forward)
            elif h.get("HTTP") and not h.get("HTTPS"):
                info = at(port)
                info.via = "http"
                _other(info, "http", "a web page without HTTPS")
    web = conf.get("Web")
    if isinstance(web, dict):
        for host_port, site in web.items():
            port = _port_of(host_port) if isinstance(host_port, str) and ":" in host_port else None
            if port is None or not isinstance(site, dict):
                continue
            handlers = site.get("Handlers")
            root = handlers.get("/") if isinstance(handlers, dict) else None
            if not isinstance(root, dict):
                continue
            proxy = _s(root.get("Proxy"))
            if proxy:
                info = at(port)
                if info.proxy is None and not info.other:
                    info.proxy = proxy
                elif info.proxy != proxy:  # two names of this PC, two targets
                    _other(info, "mixed", f"it points to {_clip(proxy, 120)}")
            elif root.get("Path"):
                _other(at(port), "folder", "a shared folder", _s(root.get("Path")))
            elif root.get("Text"):
                _other(at(port), "text", "a text page")
            elif root.get("Redirect"):
                _other(at(port), "redirect", "a link to another address", _s(root.get("Redirect")))
    funnel = conf.get("AllowFunnel")
    if isinstance(funnel, dict):
        for key, on in funnel.items():
            port = _port_of(key) if isinstance(key, str) and ":" in key else None
            if port is not None and on:
                out.setdefault(port, ServeInfo()).funnel = True
    if foreground:
        # A window's share holds its whole port: nothing else can be added there while it runs.
        for key in tcp if isinstance(tcp, dict) else ():
            port = _port_of(key)
            if port is not None and not at(port).used:
                _other(out[port], "mixed", "other pages on this address")
        for port in seen:
            out[port].foreground = True


def parse_serve_ports(data: Any) -> dict[int, ServeInfo]:
    """What each port of this PC's tailnet address shares at ``/``, from
    ``tailscale serve status --json`` (ports with nothing there may be missing).

    Shape: ``{"TCP":{"443":{"HTTPS":true}},"Web":{"host:443":{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8686"}}}},
    "AllowFunnel":{"host:443":true},"Foreground":{"<session>":{"TCP":…,"Web":…}}}``. ``Foreground``
    holds what `tailscale serve` commands without ``--bg`` share for as long as they run. Other
    paths than ``/`` are ignored (Architect shares ``/`` next to them)."""
    out: dict[int, ServeInfo] = {}
    if not isinstance(data, dict):
        return out
    _scan_serve(data, out, False)
    sessions = data.get("Foreground")
    if isinstance(sessions, dict):
        for conf in sessions.values():
            _scan_serve(conf, out, True)
    return out


def parse_serve_status(data: Any, https_port: int = HTTPS_PORT) -> ServeInfo:
    """What (if anything) uses one port (443 unless said otherwise); see parse_serve_ports."""
    return parse_serve_ports(data).get(https_port) or ServeInfo()


def tailnet_url(dns_name: str, https_port: int = HTTPS_PORT) -> str:
    """``https://pc.tailnet.ts.net``, with ``:8443`` when it isn't the usual HTTPS port."""
    return f"https://{dns_name}" if https_port == HTTPS_PORT else f"https://{dns_name}:{https_port}"


_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def local_address(target: Any) -> Optional[tuple[str, int]]:
    """(host, port) when a share points at a program on this PC (``http://127.0.0.1:8765``,
    ``localhost:3000``, ``8765``), else None (another computer, a socket file, not an address)."""
    t = _s(target)
    if not t or _CONTROL_RE.search(t) or t.lower().startswith("unix:"):
        return None
    if t.isascii() and t.isdigit():
        return ("127.0.0.1", int(t)) if _valid_port(int(t)) else None
    if "://" not in t:
        t = "http://" + t
    try:
        u = urlsplit(t)
        port = u.port
    except ValueError:
        return None
    scheme = u.scheme.lower()
    if scheme not in ("http", "https", "https+insecure", "tcp") or (u.hostname or "") not in _LOCAL_HOSTS:
        return None
    if port is None:
        port = {"http": 80, "tcp": None}.get(scheme, 443)
    return (u.hostname or "", port) if port is not None and _valid_port(port) else None


def conflict_summary(info: ServeInfo, listening: Optional[bool] = None, program: str = "",
                     https_port: int = HTTPS_PORT) -> str:
    """One or two plain sentences on what already uses the tailnet address Architect wants.
    ``listening``: does a program answer where it points (None: not on this PC, or unknown);
    ``program``: that program's file name, when known."""
    address = "this PC's Tailscale address"
    if https_port != HTTPS_PORT:
        address += f" with port {https_port}"
    target = info.target
    if info.foreground:
        where = f" (it shows {target})" if info.proxy else f" ({info.other})" if info.other else ""
        return (f"Another program on this PC is using {address} right now{where}. "
                "The address is free again when that program closes.")
    if info.proxy and not info.other and local_address(info.proxy):
        if listening is False:
            return (f"{address[0].upper()}{address[1:]} is still set up for another program at {target}, "
                    "but nothing is running there any more. It is probably a leftover.")
        if listening:
            name = f" ({_clip(program, 60)})" if program else ""
            return (f"Another program on this PC{name} is using {address}. "
                    f"It is running right now at {target}.")
        return f"{address[0].upper()}{address[1:]} is already set up for another program at {target}."
    if info.proxy and not info.other:
        return f"{address[0].upper()}{address[1:]} is already set up to show another address ({target})."
    if info.funnel and not info.used:
        return (f"Another program shares part of {address} on the public internet (Tailscale Funnel). "
                "Architect leaves that alone.")
    return f"{address[0].upper()}{address[1:]} is already used for something else ({info.other})."


def find_login_url(text: str) -> str:
    """First ``https://login.tailscale.com/...`` URL in CLI output, or ""."""
    m = _LOGIN_URL_RE.search(text or "")
    if not m:
        return ""
    url = m.group(0).rstrip(".,;:!?)]}")
    return url if len(url) <= 2048 else ""


def parse_json_output(text: str) -> Any:
    """Parse CLI JSON output, tolerating a warning line printed before it. None if no JSON."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    start = text.find("{")
    for _ in range(5):
        if start < 0:
            break
        try:
            return decoder.raw_decode(text, start)[0]
        except ValueError:
            start = text.find("{", start + 1)
    return None


def explain_cli_error(output: str, doing: str = "do that") -> str:
    """A plain-English message for a failed tailscale command."""
    low = (output or "").lower()
    if "already in use by" in low:
        return ("Tailscale on this PC is signed in under another Windows account. Use Tailscale from this "
                "account (or sign in to Windows as that user), then try again.")
    if ("doesn't appear to be running" in low or "failed to connect to local tailscale" in low
            or "is tailscaled running" in low or ("no such file or directory" in low and "tailscaled" in low)):
        return MSG_NOT_RUNNING
    if ("access denied" in low or "permission denied" in low or "must be root" in low
            or "sudo tailscale" in low):
        if sys.platform == "win32":
            return f"Tailscale refused to {doing} (access denied). Try again from your own Windows account."
        return (f"Tailscale refused to {doing} (access denied). Run 'sudo tailscale set --operator=$USER' "
                "once, then try again.")
    if "flag provided but not defined" in low or "unknown flag" in low:
        return "Your Tailscale is too old for Architect. Update Tailscale, then try again."
    if "needslogin" in low or "not logged in" in low or "logged out" in low:
        return MSG_LOGIN
    if "tailscale is stopped" in low:
        return MSG_STOPPED
    for line in (output or "").splitlines():
        line = _clip(line)
        if line:
            return f"Tailscale couldn't {doing}: {line}"
    return f"Tailscale couldn't {doing}. Make sure Tailscale is running and signed in, then try again."


# ---------------------------------------------------------------------------
# Finding the CLI
# ---------------------------------------------------------------------------


def _candidate_paths(platform: str, env: Mapping[str, str]) -> list[str]:
    """Well-known install locations of the tailscale CLI for a platform."""
    if platform == "win32":
        out: list[str] = []
        for var in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
            base = (env.get(var) or "").strip().strip('"')
            if base:
                out.append(ntpath.join(base, "Tailscale", "tailscale.exe"))
        out.append(r"C:\Program Files\Tailscale\tailscale.exe")
        seen: set[str] = set()
        unique = []
        for p in out:
            if p.lower() not in seen:
                seen.add(p.lower())
                unique.append(p)
        return unique
    if platform == "darwin":
        return ["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "/usr/local/bin/tailscale",
                "/opt/homebrew/bin/tailscale"]
    return ["/usr/bin/tailscale", "/usr/local/bin/tailscale", "/usr/sbin/tailscale"]


def _is_executable(path: str) -> bool:
    try:
        return os.path.isfile(path) and (sys.platform == "win32" or os.access(path, os.X_OK))
    except (OSError, ValueError):
        return False


def _search_path(name: str, path_env: str) -> Optional[str]:
    """Like shutil.which, but only absolute PATH entries (never the current folder)."""
    for d in path_env.split(os.pathsep):
        d = d.strip().strip('"')
        if not d or not os.path.isabs(d):
            continue
        p = os.path.join(d, name)
        if _is_executable(p):
            return p
    return None


def find_tailscale() -> Optional[str]:
    """Path of the tailscale CLI: PATH first, then the usual install folders
    (``C:\\Program Files\\Tailscale\\tailscale.exe``, ``/usr/bin/tailscale``,
    ``/Applications/Tailscale.app/Contents/MacOS/Tailscale``). None if not installed."""
    name = "tailscale.exe" if sys.platform == "win32" else "tailscale"
    found = _search_path(name, os.environ.get("PATH", ""))
    if found:
        return found
    for p in _candidate_paths(sys.platform, os.environ):
        if _is_executable(p):
            return p
    return None


# ---------------------------------------------------------------------------
# Tailscale CLI wrapper
# ---------------------------------------------------------------------------


def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()


async def _kill_and_reap(proc: asyncio.subprocess.Process) -> None:
    _kill(proc)
    with contextlib.suppress(asyncio.TimeoutError, ProcessLookupError, OSError):
        await asyncio.wait_for(proc.wait(), 5)


class Tailscale:
    """Async wrapper around the tailscale CLI. Never calls ``tailscale funnel``."""

    def __init__(self, exe: Optional[str] = None):
        """``exe``: path of the CLI; None finds it (and finds it again later if
        Tailscale gets installed while Architect runs)."""
        self._fixed = exe
        self._found: Optional[str] = None
        # A `tailscale serve` still waiting for web consent, and its process.
        self._pending: Optional[asyncio.Task] = None
        self._pending_proc: Optional[asyncio.subprocess.Process] = None

    # -- process helpers ---------------------------------------------------

    async def _exe(self) -> Optional[str]:
        if self._fixed:
            return self._fixed
        if not (self._found and _is_executable(self._found)):
            self._found = await asyncio.to_thread(find_tailscale)
        return self._found

    def _command(self, exe: str, args: Sequence[str]) -> list[str]:
        """The argv to run (tests override this to run a fake CLI script)."""
        return [exe, *args]

    async def _spawn(self, args: Sequence[str], *, merge: bool) -> asyncio.subprocess.Process:
        exe = await self._exe()
        if not exe:
            raise _NotInstalled()
        try:
            proc = await asyncio.create_subprocess_exec(
                *self._command(exe, args), stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT if merge else asyncio.subprocess.PIPE, **procutil.hidden_kwargs())
        except FileNotFoundError:
            self._found = None
            raise _NotInstalled() from None
        except OSError as e:
            log.warning("could not start the tailscale CLI: %s", e)
            raise UserError("Architect couldn't start Tailscale's command-line tool. Reinstall Tailscale, "
                            "then try again.") from e
        try:
            procutil.app_job().assign(proc.pid)
        except Exception:  # noqa: BLE001 - the job is a safety net only
            log.debug("could not add tailscale to the app job", exc_info=True)
        return proc

    async def _run(self, args: Sequence[str], timeout: float) -> tuple[int, str, str]:
        """Run to completion: (exit code, stdout, stderr). Raises _NotInstalled / _Timeout."""
        proc = await self._spawn(args, merge=False)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            await _kill_and_reap(proc)
            raise _Timeout() from None
        except BaseException:
            _kill(proc)
            raise
        return (proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"))

    # -- public API --------------------------------------------------------

    async def status(self) -> TSStatus:
        """`tailscale status --json`, parsed. Never raises for CLI problems:
        not installed -> installed=False; daemon unreachable -> backend_state=""."""
        try:
            code, out, err = await self._run(["status", "--json"], STATUS_TIMEOUT)
        except _NotInstalled:
            return TSStatus()
        except _Timeout:
            return TSStatus(installed=True, error=MSG_TS_TIMEOUT)
        data = parse_json_output(out)
        if not isinstance(data, dict):
            log.info("tailscale status failed (exit %s): %s", code, _clip(err or out, 300))
            return TSStatus(installed=True, error=explain_cli_error(err + "\n" + out, "report its status"))
        return parse_status(data)

    async def serve_ports(self) -> dict[int, ServeInfo]:
        """What Tailscale Serve shares at "/" on each port of this PC's tailnet address
        ({} if nothing or not installed). Raises UserError if the serve config can't be read."""
        try:
            code, out, err = await self._run(["serve", "status", "--json"], COMMAND_TIMEOUT)
        except _NotInstalled:
            return {}
        except _Timeout:
            raise UserError(MSG_TS_TIMEOUT) from None
        if code != 0:
            raise UserError(explain_cli_error(err + "\n" + out, "read its sharing settings"))
        text = out.strip()
        if not text or text in ("null", "{}") or "no serve config" in text.lower():
            return {}
        data = parse_json_output(text)
        if not isinstance(data, dict):
            log.warning("unexpected `tailscale serve status --json` output: %s", _clip(text, 300))
            raise UserError("Architect couldn't read Tailscale's sharing settings. Update Tailscale, then try again.")
        return parse_serve_ports(data)

    async def serve_info(self, https_port: int = HTTPS_PORT) -> ServeInfo:
        """What uses one port in Tailscale Serve, 443 unless said otherwise (empty ServeInfo
        if nothing or not installed). Raises UserError if the serve config can't be read."""
        return (await self.serve_ports()).get(https_port) or ServeInfo()

    async def serve_target(self) -> Optional[str]:
        """Proxy target of Tailscale Serve on :443 (``"http://127.0.0.1:8686"``), or None."""
        return (await self.serve_info()).proxy

    async def enable_serve(self, port: int, https_port: int = HTTPS_PORT) -> tuple[str, str]:
        """Share ``http://127.0.0.1:<port>`` on the tailnet over HTTPS.

        Runs ``tailscale serve --bg --yes --https=<https_port> http://127.0.0.1:<port>``
        (25 s timeout; ``https_port`` is 443 unless the owner chose to keep another
        share there). `tailscale serve` also makes the port private again if Funnel
        was on for it. Returns ``(url, "")`` on success, or ``("", action_url)``
        when Tailscale printed a ``https://login.tailscale.com/...`` link the user
        must open first (e.g. the one-time "enable Serve/HTTPS" consent page). In
        that case the CLI may keep waiting for consent: it is left running in the
        background until the 25 s deadline and then killed. Raises ServeConflict
        if that port is already used by something else (never overwritten) and
        UserError for other failures.
        """
        _check_port(port)
        _check_port(https_port)
        await self.cancel_pending()
        info = await self.serve_info(https_port)
        conflict = info.conflict(port, https_port=https_port)
        if conflict:
            raise ServeConflict(conflict)
        if info.proxy and is_local_target(info.proxy, port) and not info.funnel:
            return await self._https_url("", https_port), ""

        try:
            proc = await self._spawn(["serve", "--bg", "--yes", f"--https={https_port}",
                                      f"http://127.0.0.1:{port}"], merge=True)
        except _NotInstalled:
            raise UserError(MSG_INSTALL) from None
        assert proc.stdout is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SERVE_TIMEOUT
        stop_at = deadline
        buf = bytearray()
        action = ""
        eof = False
        handed_off = False
        killed = False
        try:
            while True:
                remaining = stop_at - loop.time()
                if remaining <= 0:
                    break
                try:
                    chunk = await asyncio.wait_for(proc.stdout.read(4096), remaining)
                except asyncio.TimeoutError:
                    break
                if not chunk:
                    eof = True
                    break
                room = _MAX_OUTPUT - len(buf)
                if room > 0:
                    buf += chunk[:room]
                if not action:
                    # Only complete lines: a chunk may end in the middle of the URL.
                    action = find_login_url(buf[: buf.rfind(b"\n") + 1].decode("utf-8", "replace"))
                    if action:
                        stop_at = min(deadline, loop.time() + CONSENT_GRACE)
            if eof and not action:  # the output is complete now
                action = find_login_url(buf.decode("utf-8", "replace"))
            if eof:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(proc.wait(), max(0.5, deadline - loop.time()))
            if proc.returncode is None and action and loop.time() < deadline:
                # Waiting for the user to approve in the browser: let it finish (or time out) on its own.
                self._pending = asyncio.ensure_future(self._finish_later(proc, deadline))
                self._pending_proc = proc
                handed_off = True
        finally:
            if not handed_off and proc.returncode is None:
                killed = True
                await _kill_and_reap(proc)
        text = buf.decode("utf-8", "replace")
        if action:
            log.info("Tailscale needs a one-time approval in the browser before Serve can be used")
            return "", action
        if killed:
            raise UserError(MSG_SERVE_TIMEOUT)
        if proc.returncode != 0:
            log.warning("tailscale serve failed (exit %s): %s", proc.returncode, _clip(text, 400))
            raise UserError(explain_cli_error(text, "turn on access for your devices"))
        log.info("Tailscale Serve now shares Architect on port %s", https_port)
        return await self._https_url(text, https_port), ""

    async def disable_serve(self, https_port: int = HTTPS_PORT) -> None:
        """``tailscale serve --https=<https_port> --set-path=/ off``: removes the "/" share of
        that port and nothing else (with ``--set-path`` left out, the CLI removes every path
        shared on the port). Callers must check serve_info() first (RemoteManager only turns
        off what points at Architect)."""
        _check_port(https_port)
        await self._off(ServeInfo().off_args(https_port), "switch off access for your devices")

    async def remove_share(self, https_port: int, target: str) -> bool:
        """Remove what another program shares at "/" on ``https_port``, because the owner
        pressed "replace" for exactly ``target`` (ServeInfo.target, as they were shown it).
        The serve config is read again first: if something else is there by now (or nothing,
        or a share only its own program can end), nothing is touched and False is returned.
        Other ports and other paths are never touched. Raises UserError if Tailscale refuses."""
        _check_port(https_port)
        info = await self.serve_info(https_port)
        if not info.used or not info.replaceable or not target or info.target != target:
            return False
        await self._off(info.off_args(https_port), "remove the other share")
        log.info("removed another Tailscale Serve share on port %s (%s), as the owner asked",
                 https_port, _clip(info.target, 120))
        return True

    async def _off(self, args: Sequence[str], doing: str) -> None:
        if "off" not in args[-1:]:  # never anything but a removal
            raise ValueError("not an off command")
        await self.cancel_pending()
        try:
            code, out, err = await self._run(args, COMMAND_TIMEOUT)
        except _NotInstalled:
            return
        except _Timeout:
            raise UserError(MSG_TS_TIMEOUT) from None
        if code != 0:
            text = err + "\n" + out
            low = text.lower()
            if "does not exist" in low or "not found" in low or "no serve config" in low:
                return  # already off
            raise UserError(explain_cli_error(text, doing))

    async def cancel_pending(self) -> None:
        """Stop a `tailscale serve` that is still waiting for web consent (extra; not in MODULES.md)."""
        task, self._pending = self._pending, None
        proc, self._pending_proc = self._pending_proc, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=10)
        # A task cancelled before it ever ran skips its own clean-up: kill the CLI here too.
        if proc is not None and proc.returncode is None:
            await _kill_and_reap(proc)

    # -- internals ---------------------------------------------------------

    async def _finish_later(self, proc: asyncio.subprocess.Process, deadline: float) -> None:
        loop = asyncio.get_running_loop()
        assert proc.stdout is not None
        try:
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    chunk = await asyncio.wait_for(proc.stdout.read(4096), remaining)
                except asyncio.TimeoutError:
                    break
                if not chunk:
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(proc.wait(), max(0.1, deadline - loop.time()))
                    break
        finally:
            if proc.returncode is None:
                await _kill_and_reap(proc)
                log.info("stopped waiting for Tailscale approval")
            else:
                log.info("tailscale serve finished after approval (exit %s)", proc.returncode)

    async def _https_url(self, output: str, https_port: int = HTTPS_PORT) -> str:
        st = await self.status()
        if st.dns_name:
            return tailnet_url(st.dns_name, https_port)
        m = _TS_NET_URL_RE.search(output or "")
        if m:
            name = clean_dns_name(m.group(1))
            if name:
                return tailnet_url(name, https_port)
        return ""


# ---------------------------------------------------------------------------
# Home network addresses
# ---------------------------------------------------------------------------

_LAN_NETS = (ipaddress.ip_network("192.168.0.0/16"), ipaddress.ip_network("10.0.0.0/8"),
             ipaddress.ip_network("172.16.0.0/12"))
_CGNAT = ipaddress.ip_network("100.64.0.0/10")  # Tailscale's own addresses


def is_lan_ipv4(ip: Any) -> bool:
    """True for private IPv4 addresses (10/8, 172.16/12, 192.168/16); never 100.64/10."""
    try:
        a = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return False
    return a.version == 4 and a not in _CGNAT and any(a in n for n in _LAN_NETS)


def _lan_rank(ip: str) -> tuple[int, int]:
    a = ipaddress.ip_address(ip)
    for i, n in enumerate(_LAN_NETS):
        if a in n:
            return i, int(a)
    return len(_LAN_NETS), int(a)


def order_lan_addresses(primary: Optional[str], others: Sequence[Any]) -> list[str]:
    """Filter to private IPv4s and order them: the default-route address first,
    then 192.168.x, 10.x, 172.16-31.x."""
    out: list[str] = []
    if primary and is_lan_ipv4(primary):
        out.append(str(ipaddress.ip_address(primary.strip())))
    rest = {str(ipaddress.ip_address(str(a).strip())) for a in others if is_lan_ipv4(a)}
    rest.difference_update(out)
    out.extend(sorted(rest, key=_lan_rank))
    return out


def _primary_ipv4() -> Optional[str]:
    """Source address the OS would use for the default route (no packet is sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))  # TEST-NET-1: never routed anywhere real
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def _linux_ipv4s() -> list[str]:
    import fcntl
    import struct

    out: list[str] = []
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for _, name in socket.if_nameindex():
            try:
                res = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", name.encode()[:15]))  # SIOCGIFADDR
                out.append(socket.inet_ntoa(res[20:24]))
            except OSError:
                continue
    except OSError:
        pass
    finally:
        s.close()
    return out


def parse_ifconfig_ipv4s(text: str) -> list[str]:
    """The IPv4 addresses in macOS's ``ifconfig`` output ("inet 192.168.1.20 netmask ...")."""
    return re.findall(r"^\s+inet (\d{1,3}(?:\.\d{1,3}){3})\b", text or "", re.M)


def _mac_ipv4s() -> list[str]:
    try:
        res = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL,
                             check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_ifconfig_ipv4s(res.stdout)


def _raw_ipv4s() -> tuple[Optional[str], list[str]]:
    """(default-route address, every IPv4 found on this PC) - unfiltered."""
    found: list[str] = []
    if sys.platform == "darwin":
        # A Mac's own name can take many seconds to look up (it goes out to the network as
        # "name.local"): read the network interfaces instead.
        found.extend(_mac_ipv4s())
        return _primary_ipv4(), found
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_DGRAM):
            found.append(str(info[4][0]))
    except (OSError, UnicodeError):
        pass
    if sys.platform.startswith("linux"):
        found.extend(_linux_ipv4s())
    return _primary_ipv4(), found


def all_ipv4s() -> list[str]:
    """Every IPv4 address of this machine except 127.x (link-local ones included, such as a
    Thunderbolt cable between two Macs), the default-route one first. May block briefly."""
    primary, others = _raw_ipv4s()
    out = [ip for ip in ([primary] if primary else []) + others if ip and not ip.startswith("127.")]
    return list(dict.fromkeys(out))


def lan_addresses() -> list[str]:
    """Private IPv4 addresses of this PC (10/8, 172.16/12, 192.168/16), excluding
    Tailscale's 100.64/10, best first. May block briefly (name lookup): call it
    with asyncio.to_thread from the event loop."""
    primary, others = _raw_ipv4s()
    return order_lan_addresses(primary, others)


# ---------------------------------------------------------------------------
# RemoteManager
# ---------------------------------------------------------------------------

_clock = time.monotonic  # patched by tests


def _remote(mode: str, state: str, message: str, url: str = "", action_url: str = "") -> RemoteStatus:
    return {"mode": mode, "state": state, "url": url, "message": message, "actionUrl": action_url}  # type: ignore[typeddict-item]


def _download_url() -> str:
    return DOWNLOAD_URL_WINDOWS if sys.platform == "win32" else DOWNLOAD_URL


async def _is_listening(host: str, port: int) -> bool:
    """Does a program on this PC answer at host:port? One TCP connect, PROBE_TIMEOUT at most
    (Windows takes about two seconds to refuse a closed local port: no answer in time means
    nothing is there). Never raises for network trouble."""
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), PROBE_TIMEOUT)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    with contextlib.suppress(OSError, asyncio.TimeoutError):
        await asyncio.wait_for(writer.wait_closed(), PROBE_TIMEOUT)
    return True


async def _listening_program(port: int) -> str:
    """File name of the program listening on this PC's ``port`` ("example.exe"). Windows only;
    "" elsewhere, when Windows won't say, or when it takes longer than PROGRAM_TIMEOUT."""
    if sys.platform != "win32":
        return ""
    from architect import llamasrv  # (not needed by the uninstaller's --cleanup-remote)

    try:
        name = await asyncio.wait_for(asyncio.to_thread(llamasrv.listening_program, port), PROGRAM_TIMEOUT)
    except asyncio.TimeoutError:
        return ""
    return _clip(name, 60) if isinstance(name, str) else ""


class RemoteManager:
    """Owns the remote-access mode: off | tailscale | lan (see schema.RemoteStatus).

    States: off, needs-install, needs-login, needs-https, starting, on, error.
    Architect only ever removes a Tailscale Serve share that points at its own
    gateway, and never replaces one that points elsewhere by itself. When the
    tailnet address is taken by something else, the status is ``error`` with a
    ``conflict`` (schema.RemoteConflict) that says what is there, and the owner
    chooses with resolve(): "replace" removes exactly the share they were shown
    and puts Architect there; "keep-both" leaves it and shares Architect on the next
    free port of ALT_HTTPS_PORTS (``https://<pc>.<tailnet>.ts.net:8443``).

    ``state_path`` (optional, e.g. ``<data folder>/remote.json``) remembers two things:

    * ``servedPort``: the gateway port Architect last shared. The share outlives Architect
      (``serve --bg``), so after the port changes (``--port``) the old share
      ``http://127.0.0.1:<old port>`` is still recognised as Architect's own: it is removed
      when remote access is turned off and replaced when Tailscale is turned on, instead
      of being reported as "something else".
    * ``httpsPort`` (only when it isn't 443): the port chosen by "keep-both", so the
      address stays the same after a restart, and after Off and On again.
    """

    def __init__(self, ts: Tailscale, port: int, *, state_path: Optional[os.PathLike | str] = None):
        _check_port(port)
        self._ts = ts
        self._port = port
        self._state_path = Path(state_path) if state_path else None
        self._served_port, self._https_port = self._load_state()
        self._mode = "off"
        self._status: RemoteStatus = _remote("off", "off", MSG_OFF)
        self._checked = float("-inf")
        self._lock = asyncio.Lock()
        self._lan: list[str] = []
        self._last_enable = float("-inf")
        self._cleanup_needed = False

    @property
    def mode(self) -> str:
        """The mode last passed to apply()."""
        return self._mode

    async def apply(self, mode: str) -> RemoteStatus:
        """Switch to ``mode`` ("off", "tailscale" or "lan") and return the resulting status.
        Raises UserError for an unknown mode."""
        if mode not in MODES:
            raise UserError("Remote access must be Off, Tailscale or Home Wi-Fi only.")
        async with self._lock:
            self._mode = mode
            if mode == "tailscale":
                self._status = _remote(mode, "starting", MSG_TURNING_ON)
            else:
                self._cleanup_needed = True
                self._lan = []
            await self._evaluate(force=True)
            return dict(self._status)  # type: ignore[return-value]

    async def resolve(self, how: str, target: str = "") -> RemoteStatus:
        """Settle a conflict the way the owner chose (only ever call this for the person at
        the PC), switch to Tailscale and return the resulting status.

        ``"replace"``: remove what the tailnet address shares now and put Architect there.
        ``target`` names what the owner was shown (``conflict["target"]``); the serve config
        is read again first, and if something else is there by now nothing is removed.
        ``"keep-both"``: leave it alone and share Architect on the next free HTTPS port; the
        choice is remembered. Either way, with nothing in the way (any more) this is the
        same as ``apply("tailscale")``. Raises UserError for an unknown choice, and when
        Tailscale refuses to remove the other share (the status is checked again first)."""
        if how not in RESOLVES:
            raise UserError(MSG_RESOLVE)
        async with self._lock:
            self._mode = "tailscale"
            self._lan = []
            self._status = _remote("tailscale", "starting", MSG_TURNING_ON)
            try:
                await self._resolve(how, target)
            except UserError:
                await self._evaluate(force=False)
                raise
            await self._evaluate(force=True)
            return dict(self._status)  # type: ignore[return-value]

    async def status(self) -> RemoteStatus:
        """Current status, re-checked at most every 10 s. While apply() runs this
        returns the in-progress status at once."""
        if self._lock.locked() or self._fresh():
            return dict(self._status)  # type: ignore[return-value]
        async with self._lock:
            if not self._fresh():
                await self._evaluate(force=False)
            return dict(self._status)  # type: ignore[return-value]

    async def urls(self) -> list[str]:
        """Addresses of Architect, best first: https://<pc>.ts.net (Tailscale on; with ``:8443``
        after "keep-both"), http://<lan-ip>:<port> (home network mode), http://127.0.0.1:<port>."""
        st = await self.status()
        out: list[str] = []
        if self._mode == "tailscale" and st.get("state") == "on" and st.get("url"):
            out.append(st["url"])
        if self._mode == "lan":
            out.extend(f"http://{a}:{self._port}" for a in self._lan)
        out.append(f"http://127.0.0.1:{self._port}")
        return out

    def bind_addrs(self) -> list[str]:
        """Extra addresses the gateway should listen on: ["0.0.0.0"] in home network mode, else []."""
        return ["0.0.0.0"] if self._mode == "lan" else []

    async def close(self) -> None:
        """Stop a `tailscale serve` still waiting for consent (call at shutdown;
        extra, not in MODULES.md). Leaves the configured mode as it is."""
        await self._ts.cancel_pending()

    # -- internals ---------------------------------------------------------

    def _fresh(self) -> bool:
        return _clock() - self._checked < CACHE_SECONDS

    # What is remembered between runs: the gateway port Architect last shared through Tailscale
    # Serve, and the HTTPS port of the tailnet address it shares on (443 unless "keep-both").

    def _load_state(self) -> tuple[Optional[int], int]:
        if self._state_path is None:
            return None, HTTPS_PORT
        data = read_json(self._state_path, {})
        if not isinstance(data, dict):
            return None, HTTPS_PORT
        served, https = data.get("servedPort"), data.get("httpsPort")
        return (served if _valid_port(served) else None,
                https if _valid_port(https) and https in SERVE_PORTS and https != self._port else HTTPS_PORT)

    async def _set_served_port(self, port: Optional[int]) -> None:
        if port != self._served_port:
            self._served_port = port
            await self._save_state()

    async def _set_https_port(self, port: int) -> None:
        if port != self._https_port:
            self._https_port = port
            await self._save_state()

    async def _save_state(self) -> None:
        if self._state_path is None:
            return
        state: dict[str, Any] = {"servedPort": self._served_port}
        if self._https_port != HTTPS_PORT:
            state["httpsPort"] = self._https_port
        try:
            await asyncio.to_thread(write_json_atomic, self._state_path, state)
        except OSError as e:
            log.warning("could not save the remote access state: %s", e)

    def _old_ports(self) -> tuple[int, ...]:
        """Gateway ports other than the current one whose Tailscale share is Architect's."""
        p = self._served_port
        return (p,) if p is not None and p != self._port else ()

    def _is_ours(self, target: Any) -> bool:
        return any(is_local_target(target, p) for p in (self._port, *self._old_ports()))

    def _keep_both_port(self, ports: Mapping[int, ServeInfo]) -> Optional[int]:
        """The HTTPS port "keep-both" would move Architect to: the first one other than the
        current one that is free (or already Architect's own). None when all are taken.
        Never the gateway's own port: the gateway refuses a ``Host`` that names its port
        under another name (DNS rebinding), and that is what Tailscale would send."""
        for port in SERVE_PORTS:
            if port in (self._https_port, self._port):
                continue
            info = ports.get(port)
            if info is None or (not info.used and not info.funnel):
                return port
            if info.proxy and not info.other and not info.foreground and self._is_ours(info.proxy):
                return port
        return None

    async def _resolve(self, how: str, target: str) -> None:
        st = await self._ts.status()
        if not (st.running and st.dns_name):
            return  # the status says what Tailscale needs first
        port = self._https_port
        ports = await self._ts.serve_ports()
        info = ports.get(port) or ServeInfo()
        if not info.foreign(self._port, self._old_ports()):
            return  # nothing is in the way (any more)
        if how == "replace":
            if info.replaceable and info.target == target:
                await self._ts.remove_share(port, target)  # (reads once more, right before removing)
        else:
            keep = self._keep_both_port(ports)
            if keep is not None:
                log.info("Architect keeps the other Tailscale share and uses port %s itself", keep)
                await self._set_https_port(keep)

    async def _probe(self, info: ServeInfo) -> tuple[Optional[bool], str]:
        """(does a program answer where the share points, that program's name). (None, "")
        when it doesn't point at this PC, or the check itself went wrong."""
        if info.proxy and not info.other:
            addr = local_address(info.proxy)
        else:
            addr = local_address(f"tcp://{info.detail}") if info.what == "tcp" and "://" not in info.detail else None
        if addr is None:
            return None, ""
        try:
            listening = bool(await _is_listening(*addr))
            program = await _listening_program(addr[1]) if listening else ""
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a courtesy: never let it fail the status
            log.debug("could not look at %s", info.target, exc_info=True)
            return None, ""
        return listening, program if isinstance(program, str) else ""

    async def _conflict_status(self, dns_name: str, ports: Mapping[int, ServeInfo], info: ServeInfo) -> RemoteStatus:
        """The status for "something else is shared where Architect wants to be"."""
        port = self._https_port
        listening, program = await self._probe(info)
        summary = conflict_summary(info, listening, program, port)
        keep = self._keep_both_port(ports)
        conflict: RemoteConflict = {
            "target": info.target,
            "listening": listening,
            "program": program,
            "summary": summary,
            "address": tailnet_url(dns_name, port),
            "canReplace": info.replaceable,
            "keepBothUrl": tailnet_url(dns_name, keep) if keep is not None else "",
            "command": "tailscale " + " ".join(info.off_args(port)) if info.replaceable else "",
        }
        st = _remote("tailscale", "error", f"{summary} {MSG_CONFLICT_NEXT}")
        st["conflict"] = conflict
        return st

    async def _evaluate(self, force: bool) -> None:
        mode = self._mode
        try:
            if mode == "tailscale":
                st = await self._evaluate_tailscale(force)
            else:
                problem = await self._cleanup() if self._cleanup_needed else None
                if mode == "lan":
                    st = await self._evaluate_lan()
                    if problem:
                        st["message"] = f"{st['message']} {problem}"
                else:
                    st = _remote("off", "error", problem) if problem else _remote("off", "off", MSG_OFF)
        except UserError as e:
            st = _remote(mode, "error", e.message)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("remote access check failed")
            st = _remote(mode, "error", MSG_CHECK_FAILED)
        self._status = st
        self._checked = _clock()

    async def _cleanup(self) -> Optional[str]:
        """Remove Architect's own Tailscale Serve share (only what points at Architect: on 443,
        or on the port "keep-both" chose). Returns a plain-English problem, or None."""
        await self._ts.cancel_pending()
        st = await self._ts.status()
        if not st.installed:
            self._cleanup_needed = False
            return None
        if not st.backend_state:
            return None  # tailscaled not reachable right now; try again on the next check
        try:
            ports = await self._ts.serve_ports()
            for port in sorted({*SERVE_PORTS, self._https_port}):
                info = ports.get(port)
                if info is not None and info.proxy and self._is_ours(info.proxy):
                    await self._ts.disable_serve(port)
                    log.info("turned off Tailscale Serve for Architect (port %s, %s)", port, info.proxy)
        except UserError as e:
            return f"Architect couldn't switch off access through Tailscale: {e.message}"
        self._cleanup_needed = False
        await self._set_served_port(None)  # nothing of Architect's is shared any more
        return None

    async def _evaluate_lan(self) -> RemoteStatus:
        addrs = await asyncio.to_thread(lan_addresses)
        self._lan = addrs
        if not addrs:
            return _remote("lan", "error", MSG_NO_LAN)
        url = f"http://{addrs[0]}:{self._port}"
        return _remote("lan", "on", MSG_LAN_ON.format(url=url), url=url)

    async def _evaluate_tailscale(self, force: bool) -> RemoteStatus:
        m = "tailscale"
        st = await self._ts.status()
        if not st.installed:
            return _remote(m, "needs-install", MSG_INSTALL, action_url=_download_url())
        bs = st.backend_state
        if not bs:
            return _remote(m, "error", st.error or MSG_NOT_RUNNING)
        if bs == "NeedsLogin":
            if st.auth_url:
                return _remote(m, "needs-login", MSG_LOGIN, action_url=st.auth_url)
            return _remote(m, "needs-login", "Open Tailscale and sign in, then come back here.")
        if bs == "NeedsMachineAuth":
            return _remote(m, "needs-login", MSG_MACHINE_AUTH, action_url=ADMIN_MACHINES_URL)
        if bs == "Stopped":
            return _remote(m, "needs-login", MSG_STOPPED)
        if not st.running:
            return _remote(m, "starting", MSG_TS_STARTING)
        if not st.dns_name:
            return _remote(m, "needs-https", MSG_HTTPS_OFF, action_url=ADMIN_DNS_URL)

        port = self._https_port
        url = tailnet_url(st.dns_name, port)
        ports = await self._ts.serve_ports()
        info = ports.get(port) or ServeInfo()
        if info.foreign(self._port, self._old_ports()):
            return await self._conflict_status(st.dns_name, ports, info)
        # Never "on" while Funnel (public internet) is on for the port: `tailscale serve`
        # below makes it private again first.
        if info.proxy and is_local_target(info.proxy, self._port) and not info.funnel:
            await self._set_served_port(self._port)
            if st.https_available:
                return _remote(m, "on", MSG_TS_ON.format(url=url), url=url)
            return _remote(m, "needs-https", MSG_HTTPS_OFF, action_url=ADMIN_DNS_URL)
        # Architect's own share from before a port change: replace it (below).
        stale = bool(info.proxy) and not is_local_target(info.proxy, self._port)

        # Not shared (yet, or any more): run `tailscale serve`, but not too often unless asked.
        if not force and _clock() - self._last_enable < ENABLE_RETRY_SECONDS:
            prev = self._status
            # (not a conflict that has gone meanwhile: its choices would have nothing to settle)
            if prev.get("mode") == m and prev.get("state") != "on" and "conflict" not in prev:
                return dict(prev)  # type: ignore[return-value]
            return _remote(m, "starting", MSG_TURNING_ON)
        self._last_enable = _clock()
        try:
            if stale:
                await self._ts.disable_serve(port)
                log.info("removed Architect's old Tailscale Serve share (%s)", info.proxy)
            _, action = await self._ts.enable_serve(self._port, port)
        except ServeConflict as e:  # it appeared a moment ago: the next check says what it is
            return _remote(m, "error", f"{e.message} {MSG_CONFLICT_NEXT}")
        except UserError as e:
            if not st.https_available:
                return _remote(m, "needs-https", MSG_HTTPS_OFF, action_url=ADMIN_DNS_URL)
            return _remote(m, "error", e.message)
        if action:
            return _remote(m, "needs-https", MSG_CONSENT, action_url=action)
        await self._set_served_port(self._port)
        return _remote(m, "on", MSG_TS_ON.format(url=url), url=url)
