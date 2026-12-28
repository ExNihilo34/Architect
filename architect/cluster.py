"""Machines: other computers that lend this one their memory, so bigger models fit (Architect 0.2).

Every machine runs Architect. A machine that *lends* itself (Settings → Machines → "Let my other
machines use this one") answers on the home network:

* UDP ``CLUSTER_PORT`` (8688): a "who is there?" broadcast (``ASK``) gets its id, name and system,
  so another machine can list it.
* TCP ``CLUSTER_PORT``: the machines API (``/cluster/...``, JSON). ``hello`` and ``pair`` are
  open; every other request is signed with the key the two machines agreed on when they paired
  (``sign_request``), and so is every answer.
* TCP ``CLUSTER_PORT + 1`` (8689): llama.cpp's RPC protocol, after a handshake in which both
  ends prove they hold that key (``tunnel_*``). Behind it llama.cpp's ``rpc-server`` listens on
  127.0.0.1 only: it has no password of its own and must never be reachable from the network.

The machine you chat on *uses* the others. For each paired machine it keeps a relay on
127.0.0.1:<port>; llama-server is started with ``--rpc 127.0.0.1:<port>,...`` for a model that
runs across the machines, and the relay does the handshake and then passes the bytes through.
Only programs of this machine's own user may use a relay (``local_program_is_ours``): whatever
comes through reaches the other machine's rpc-server, which has no password and has had flaws
that one crafted request could use (CVE-2026-155920, in llama.cpp b12658 to at least b13656).
A lending machine serves one machine at a time ("busy" otherwise), with the llama.cpp build of
that machine (the RPC protocol changes between builds): it installs that build by itself.

Pairing: the lending machine shows a six-digit code for 10 minutes (``PairingWindow``). The two
machines run SPAKE2 (a password-authenticated key exchange, in RFC 3526 group 14) with that code,
so someone listening learns nothing, and even a machine that places itself in the middle can only
test one guess of the code per attempt; the machine where the code was typed proves it knows the
code first, and five wrong codes close the window. See docs/dev/MACHINES.md.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import struct
import sys
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import aiohttp
from aiohttp import web

from architect import procutil
from architect.config import write_bytes_atomic
from architect.schema import Hardware, UserError

log = logging.getLogger(__name__)

PROTOCOL = 1
CLUSTER_PORT = 8688  # TCP: the machines API; UDP: answers to "who is there?"
TUNNEL_OFFSET = 1  # the RPC tunnel listens on CLUSTER_PORT + 1
ASK = {"architect": PROTOCOL, "ask": True}
PAIR_SECONDS = 600  # how long a pairing code works
PAIR_FAILURES = 5  # wrong codes before the window closes
POLL_SECONDS = 5.0  # how often the machine you chat on asks the others how they are
POLL_TIMEOUT = 4.0
SIGN_WINDOW = 300  # seconds a signed request is good for (machines' clocks may differ a little)
TUNNEL_HANDSHAKE_SECONDS = 60.0  # the lending machine may first have to start rpc-server
RPC_START_SECONDS = 30.0
RPC_IDLE_SECONDS = 600.0  # rpc-server is stopped when no machine used it for this long
MAX_FRAME = 64 * 1024
MAX_BODY = 256 * 1024
RELAY_CHUNK = 256 * 1024
TUNNEL_BUFFER = 4 * RELAY_CHUNK
NAME_MAX = 60

MSG_NOT_LENDING = ("{name} doesn't lend itself yet. On {name}, open Settings → Machines and switch on "
                   "“Let my other machines use this one”.")
MSG_NO_CODE = ("{name} isn't showing a pairing code. On {name}, open Settings → Machines and press "
               "“Show pairing code”, then type that code here.")
MSG_WRONG_CODE = "That code isn't right. Check the code shown on {name} and try again."
MSG_WINDOW_CLOSED = ("Too many wrong codes. On {name}, press “Show pairing code” again for a new code.")
MSG_UNREACHABLE = ("Architect couldn't reach {address}. Check that the other machine is on, runs Architect "
                   "and is on the same network.")
MSG_NOT_ARCHITECT = "Something answered at {address}, but it isn't Architect."
MSG_SELF = "That is this machine. Type the address of another machine."
MSG_BAD_ADDRESS = "Type the other machine's address, for example 192.168.1.20 or mac-mini.local."
MSG_OLD_PROTOCOL = ("{name} runs another version of Architect that can't pair with this one. Update Architect "
                    "on both machines.")

# RFC 3526, group 14 (2048-bit MODP), used for SPAKE2 (pairing with a short code); tests/test_cluster.py
# checks it against the RFC's formula.
DH_P = int(
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74"
    "020BBEA63B139B22514A08798E3404DDEF9519B3CD3A431B302B0A6DF25F1437"
    "4FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
    "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF05"
    "98DA48361C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB"
    "9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
    "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF695581718"
    "3995497CEA956AE515D2261898FA051015728E5A8AACAA68FFFFFFFFFFFFFFFF", 16)
DH_G = 2  # (p is 7 mod 8: 2 generates the subgroup of prime order Q)
DH_Q = (DH_P - 1) // 2
DH_BYTES = 256

_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX_RE = re.compile(r"^[0-9a-f]+$")
RPC_SERVER_NAMES = ("ggml-rpc-server", "llama-rpc-server", "rpc-server")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def os_key(platform: str = sys.platform) -> str:
    if platform.startswith("win"):
        return "windows"
    if platform == "darwin":
        return "macos"
    return "linux"


def default_name() -> str:
    """This computer's own name: the Mac's Computer Name, Windows' computer name, the host name."""
    if sys.platform == "darwin":
        with contextlib.suppress(Exception):
            res = procutil.run(["scutil", "--get", "ComputerName"], timeout=5)
            if res.returncode == 0 and res.stdout.strip():
                return clean_name(res.stdout)
    if sys.platform == "win32" and os.environ.get("COMPUTERNAME"):
        return clean_name(os.environ["COMPUTERNAME"])
    host = socket.gethostname().split(".")[0]
    return clean_name(host) or "This computer"


def clean_name(value: Any) -> str:
    """A machine name as shown: one line, no control characters, at most NAME_MAX characters."""
    if not isinstance(value, str):
        return ""
    text = "".join(ch if ch.isprintable() else " " if ch.isspace() else "" for ch in value)
    return " ".join(text.split())[:NAME_MAX]


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: Any) -> bytes:
    if not isinstance(text, str):
        return b""
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return b""


def _is_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID_RE.match(value))


def new_id() -> str:
    return secrets.token_hex(16)


def code_digits(code: Any) -> str:
    """The six digits of a typed code ("482 913", "482-913" and "482913" are the same); "" if none."""
    if not isinstance(code, str):
        return ""
    digits = "".join(ch for ch in code if ch.isdigit())
    return digits if len(digits) == 6 and digits.isascii() else ""


def format_code(code: str) -> str:
    return f"{code[:3]} {code[3:]}"


def parse_address(text: Any, default_port: int = CLUSTER_PORT) -> tuple[str, int]:
    """(host, port) from what someone typed: "192.168.1.20", "mac-mini.local:8688", "[fe80::1]:8688",
    "http://192.168.1.20:8688/". Raises UserError when it can't be an address."""
    if not isinstance(text, str):
        raise UserError(MSG_BAD_ADDRESS)
    t = text.strip()
    t = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", t).split("/", 1)[0].strip()
    if not t or len(t) > 255 or any(ch.isspace() for ch in t) or "@" in t:
        raise UserError(MSG_BAD_ADDRESS)
    host, port = t, default_port
    if t.startswith("["):
        end = t.find("]")
        if end < 0:
            raise UserError(MSG_BAD_ADDRESS)
        host, rest = t[1:end], t[end + 1:]
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                raise UserError(MSG_BAD_ADDRESS)
            port = int(rest[1:])
    elif t.count(":") == 1:
        host, _, p = t.partition(":")
        if not p.isdigit():
            raise UserError(MSG_BAD_ADDRESS)
        port = int(p)
    if not (0 < port < 65536):
        raise UserError(MSG_BAD_ADDRESS)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9-]{0,62})(\.[A-Za-z0-9]([A-Za-z0-9-]{0,62}))*\.?", host):
            raise UserError(MSG_BAD_ADDRESS) from None
    return host, port


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


# ---------------------------------------------------------------------------
# Keys: Diffie-Hellman, HKDF, proofs, signed requests
# ---------------------------------------------------------------------------


def _hash_to_group(label: bytes) -> int:
    """A group element nobody knows the discrete logarithm of (squared: in the order-Q subgroup)."""
    h = int.from_bytes(hashlib.shake_256(b"architect-spake2-v1|" + label).digest(DH_BYTES + 32), "big") % DH_P
    return pow(h, 2, DH_P)


SPAKE_M = _hash_to_group(b"M")  # masks the half of the machine where the code is typed
SPAKE_N = _hash_to_group(b"N")  # masks the half of the lending machine


def in_group(value: Any) -> bool:
    """A usable element of the order-Q subgroup (not 0, 1 or p-1)."""
    return isinstance(value, int) and 1 < value < DH_P - 1 and pow(value, DH_Q, DH_P) == 1


def code_scalar(code: str) -> int:
    """The pairing code as a number for SPAKE2."""
    return int.from_bytes(hkdf(code.encode("ascii"), b"architect-pair-code", b"w", 64), "big") % DH_Q


def spake_half(w: int, mask: int) -> tuple[int, int]:
    """(private, public) for SPAKE2: public = g^x * mask^w. Without the code, the public half says
    nothing about it, and a machine in the middle can test one guess per attempt, not all of them."""
    x = secrets.randbelow(DH_Q - 2) + 2
    return x, pow(DH_G, x, DH_P) * pow(mask, w, DH_P) % DH_P


def spake_shared(x: int, w: int, theirs: int, their_mask: int) -> bytes:
    """The value both machines end up with (g^xy) when they used the same code."""
    if not in_group(theirs):
        raise ValueError("bad public value")
    unmasked = theirs * pow(pow(their_mask, w, DH_P), -1, DH_P) % DH_P
    shared = pow(unmasked, x, DH_P)
    if shared in (0, 1, DH_P - 1):
        raise ValueError("bad shared value")
    return shared.to_bytes(DH_BYTES, "big")


def int_to_hex(value: int) -> str:
    return format(value, "x")


def hex_to_int(text: Any) -> int:
    if not isinstance(text, str) or not text or len(text) > 2 * DH_BYTES or not _HEX_RE.match(text):
        return 0
    return int(text, 16)


def hkdf(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    """HKDF-SHA256 (RFC 5869)."""
    prk = hmac.new(salt or bytes(32), ikm, hashlib.sha256).digest()
    out, block, counter = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


def pair_transcript(user_id: str, helper_id: str, a_hex: str, b_hex: str) -> bytes:
    return f"architect-pair-v{PROTOCOL}|{user_id}|{helper_id}|{a_hex}|{b_hex}".encode("ascii")


def pair_keys(shared: bytes, w: int, transcript: bytes) -> tuple[bytes, bytes]:
    """(key for the two proofs, the key the machines keep) from the SPAKE2 value and the code."""
    okm = hkdf(shared, w.to_bytes(DH_BYTES, "big"), transcript, 64)
    return okm[:32], okm[32:]


def proof(key: bytes, label: str, data: bytes) -> str:
    return hmac.new(key, label.encode("ascii") + b"|" + data, hashlib.sha256).hexdigest()


def proof_ok(key: bytes, label: str, data: bytes, given: Any) -> bool:
    return isinstance(given, str) and hmac.compare_digest(proof(key, label, data), given)


def body_hash(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def sign_request(secret: bytes, method: str, path: str, stamp: str, nonce: str, body: bytes) -> str:
    data = f"{method.upper()}|{path}|{stamp}|{nonce}|{body_hash(body)}".encode("ascii")
    return proof(secret, "request", data)


def sign_reply(secret: bytes, nonce: str, body: bytes) -> str:
    return proof(secret, "reply", f"{nonce}|{body_hash(body)}".encode("ascii"))


class NonceCache:
    """Nonces seen in the last ``SIGN_WINDOW`` x 2 seconds, so a signed request can't be sent twice."""

    def __init__(self, limit: int = 4096):
        self._seen: OrderedDict[str, float] = OrderedDict()
        self.limit = limit

    def fresh(self, nonce: str, now: float) -> bool:
        horizon = now - 2 * SIGN_WINDOW
        while self._seen and (next(iter(self._seen.values())) < horizon or len(self._seen) > self.limit):
            self._seen.popitem(last=False)
        if nonce in self._seen:
            return False
        self._seen[nonce] = now
        return True


# ---------------------------------------------------------------------------
# The paired machines (machines.json)
# ---------------------------------------------------------------------------


@dataclass
class Helper:
    """A machine this one may use (it lends itself to this one)."""

    id: str
    name: str
    address: str
    port: int
    secret: bytes
    os: str = ""
    paired_at: str = ""
    enabled: bool = True

    def as_json(self) -> dict[str, Any]:
        return {"name": self.name, "address": self.address, "port": self.port, "secret": _b64(self.secret),
                "os": self.os, "pairedAt": self.paired_at, "enabled": self.enabled}


@dataclass
class User:
    """A machine that may use this one."""

    id: str
    name: str
    secret: bytes
    os: str = ""
    paired_at: str = ""

    def as_json(self) -> dict[str, Any]:
        return {"name": self.name, "secret": _b64(self.secret), "os": self.os, "pairedAt": self.paired_at}


class Store:
    """``machines.json``: this machine's id and the keys of the machines it paired with.

    Holds secrets: never sent to a page. A file that can't be read is set aside (``.broken``) and
    Architect starts without paired machines rather than not at all."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.id = ""
        self.helpers: dict[str, Helper] = {}
        self.users: dict[str, User] = {}

    def load(self) -> None:
        raw: Any = None
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = None
        except (OSError, ValueError) as e:
            log.warning("machines.json can't be read (%s); starting without paired machines", e)
            with contextlib.suppress(OSError):
                os.replace(self.path, self.path.with_suffix(".json.broken"))
        data = raw if isinstance(raw, dict) else {}
        self.id = data.get("id") if _is_id(data.get("id")) else new_id()
        self.helpers, self.users = {}, {}
        for hid, h in (data.get("helpers") or {}).items() if isinstance(data.get("helpers"), dict) else ():
            secret = _unb64(h.get("secret")) if isinstance(h, dict) else b""
            if not _is_id(hid) or len(secret) != 32 or not isinstance(h.get("address"), str):
                continue
            port = h.get("port") if isinstance(h.get("port"), int) and 0 < h.get("port") < 65536 else CLUSTER_PORT
            self.helpers[hid] = Helper(id=hid, name=clean_name(h.get("name")) or "Machine", address=h["address"],
                                       port=port, secret=secret, os=str(h.get("os") or ""),
                                       paired_at=str(h.get("pairedAt") or ""), enabled=h.get("enabled") is not False)
        for uid, u in (data.get("users") or {}).items() if isinstance(data.get("users"), dict) else ():
            secret = _unb64(u.get("secret")) if isinstance(u, dict) else b""
            if not _is_id(uid) or len(secret) != 32:
                continue
            self.users[uid] = User(id=uid, name=clean_name(u.get("name")) or "Machine", secret=secret,
                                   os=str(u.get("os") or ""), paired_at=str(u.get("pairedAt") or ""))
        if not isinstance(raw, dict) or raw.get("id") != self.id:
            self.save()

    def save(self) -> None:
        data = {"version": 1, "id": self.id,
                "helpers": {k: v.as_json() for k, v in sorted(self.helpers.items())},
                "users": {k: v.as_json() for k, v in sorted(self.users.items())}}
        write_bytes_atomic(self.path, (json.dumps(data, indent=2) + "\n").encode("utf-8"))
        if sys.platform != "win32":
            with contextlib.suppress(OSError):
                os.chmod(self.path, 0o600)


# ---------------------------------------------------------------------------
# Pairing (on the lending machine)
# ---------------------------------------------------------------------------


class PairError(UserError):
    """A pairing attempt that failed; ``left`` = wrong codes still allowed (None: not about the code)."""

    def __init__(self, message: str, status: int = 403, left: Optional[int] = None):
        super().__init__(message, status)
        self.left = left


@dataclass
class PairingWindow:
    """The pairing code a lending machine shows, and its Diffie-Hellman half, for PAIR_SECONDS."""

    code: str = ""
    session: str = ""
    private: int = 0
    public: int = 0
    until: float = 0.0
    failures: int = 0
    clock: Callable[[], float] = field(default=time.monotonic, repr=False)

    def open(self) -> str:
        """A new code (and SPAKE2 half). Takes a few milliseconds: may run in a thread."""
        code = f"{secrets.randbelow(10 ** 6):06d}"
        private, public = spake_half(code_scalar(code), SPAKE_N)
        self.code, self.session, self.private, self.public = code, secrets.token_hex(8), private, public
        self.until = self.clock() + PAIR_SECONDS
        self.failures = 0
        return self.code

    def close(self) -> None:
        self.code, self.session, self.private, self.public, self.until, self.failures = "", "", 0, 0, 0.0, 0

    def active(self) -> bool:
        if self.code and self.clock() >= self.until:
            self.close()
        return bool(self.code)

    def seconds_left(self) -> int:
        return max(0, int(self.until - self.clock())) if self.active() else 0

    def offer(self) -> Optional[dict[str, str]]:
        """What hello shows while the window is open: the session and this machine's SPAKE2 half."""
        if not self.active():
            return None
        return {"session": self.session, "B": int_to_hex(self.public)}

    def accept(self, *, session: Any, a_hex: Any, given: Any, user_id: str, my_id: str,
               my_name: str) -> tuple[bytes, str]:
        """Check a pairing attempt. Returns (the key to keep, this machine's proof) or raises PairError."""
        if not self.active() or session != self.session:
            raise PairError(MSG_NO_CODE.format(name=my_name), 409)
        a = hex_to_int(a_hex)
        w = code_scalar(self.code)
        try:
            shared = spake_shared(self.private, w, a, SPAKE_M)
        except ValueError:
            raise PairError("The other machine sent something Architect can't use. Try again.", 400) from None
        transcript = pair_transcript(user_id, my_id, int_to_hex(a), int_to_hex(self.public))
        confirm, secret = pair_keys(shared, w, transcript)
        if not proof_ok(confirm, "user", transcript, given):
            self.failures += 1
            left = PAIR_FAILURES - self.failures
            if left <= 0:
                self.close()
                raise PairError(MSG_WINDOW_CLOSED.format(name=my_name), 403, 0)
            raise PairError(MSG_WRONG_CODE.format(name=my_name), 403, left)
        mine = proof(confirm, "helper", transcript)
        self.close()
        return secret, mine


# ---------------------------------------------------------------------------
# Finding machines on the home network
# ---------------------------------------------------------------------------


def broadcast_addresses(ipv4s: list[str]) -> list[str]:
    """Where a "who is there?" goes: the limited broadcast plus each network's own broadcast
    address (/24 is assumed for private addresses, /16 for link-local ones such as a
    Thunderbolt cable between two Macs)."""
    out = ["255.255.255.255"]
    for text in ipv4s:
        try:
            ip = ipaddress.IPv4Address(text)
        except ValueError:
            continue
        if ip.is_loopback or ip.is_multicast or ip.is_unspecified:
            continue
        prefix = 16 if ip.is_link_local else 24
        net = ipaddress.IPv4Network(f"{ip}/{prefix}", strict=False)
        out.append(str(net.broadcast_address))
    return list(dict.fromkeys(out))


def parse_answer(data: bytes, source: str) -> Optional[dict[str, Any]]:
    """A lending machine's answer to ASK as listed: id, name, os, version, address, port."""
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(obj, dict) or obj.get("architect") != PROTOCOL or not _is_id(obj.get("id")):
        return None
    port = obj.get("port")
    if not isinstance(port, int) or not 0 < port < 65536:
        return None
    return {"id": obj["id"], "name": clean_name(obj.get("name")) or "Machine", "os": str(obj.get("os") or "")[:16],
            "version": str(obj.get("version") or "")[:32], "address": source, "port": port,
            "pairing": obj.get("pairing") is True}


class _Responder(asyncio.DatagramProtocol):
    def __init__(self, answer: Callable[[], dict[str, Any]]):
        self.answer = answer
        self.transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        if len(data) > 512 or self.transport is None:
            return
        try:
            obj = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return
        if not isinstance(obj, dict) or obj.get("architect") != PROTOCOL or obj.get("ask") is not True:
            return
        with contextlib.suppress(OSError):
            self.transport.sendto(json.dumps(self.answer()).encode("utf-8"), addr)


class _Collector(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.found: dict[str, dict[str, Any]] = {}

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        answer = parse_answer(data, addr[0])
        if answer is not None:
            self.found.setdefault(answer["id"], answer)

    def error_received(self, exc: Exception) -> None:  # e.g. ICMP "port unreachable"
        log.debug("machine search: %s", exc)


async def discover(port: int = CLUSTER_PORT, *, seconds: float = 1.5,
                   addresses: Optional[list[str]] = None) -> list[dict[str, Any]]:
    """Ask the home network who lends itself; the answers that came within ``seconds``."""
    loop = asyncio.get_running_loop()
    if addresses is None:
        addresses = broadcast_addresses(await asyncio.to_thread(local_ipv4s))
    try:
        transport, proto = await loop.create_datagram_endpoint(
            _Collector, local_addr=("0.0.0.0", 0), allow_broadcast=True)
    except OSError as e:
        log.info("machine search: no UDP socket (%s)", e)
        return []
    try:
        data = json.dumps(ASK).encode("utf-8")
        for _ in range(2):  # (a broadcast can get lost on Wi-Fi)
            for addr in addresses:
                with contextlib.suppress(OSError):
                    transport.sendto(data, (addr, port))
            await asyncio.sleep(seconds / 2)
    finally:
        transport.close()
    return sorted(proto.found.values(), key=lambda a: (a["name"].lower(), a["id"]))


def local_ipv4s() -> list[str]:
    """This machine's IPv4 addresses on its networks (not 127.x). May block briefly."""
    from architect import remote  # (remote imports a lot; only needed here)
    with contextlib.suppress(Exception):
        return remote.all_ipv4s()
    return []


def shown_addresses() -> list[str]:
    """The addresses to type on another machine: home network ones first. May block briefly."""
    from architect import remote
    with contextlib.suppress(Exception):
        lan = remote.lan_addresses()
        rest = [ip for ip in remote.all_ipv4s() if ip not in lan and not ip.startswith("169.254.")]
        return (lan + rest)[:4]
    return []


# ---------------------------------------------------------------------------
# Signed HTTP between machines
# ---------------------------------------------------------------------------


class PeerError(Exception):
    """A request to another machine failed; ``message`` is for people."""

    def __init__(self, message: str, *, status: int = 0, code: str = ""):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


async def _read_json(resp: aiohttp.ClientResponse) -> tuple[bytes, Any]:
    body = await resp.content.read(MAX_BODY + 1)
    if len(body) > MAX_BODY:
        raise PeerError("The other machine sent too much.")
    try:
        return body, json.loads(body.decode("utf-8")) if body else {}
    except (UnicodeDecodeError, ValueError):
        return body, None


async def signed_call(session: aiohttp.ClientSession, helper: Helper, my_id: str, path: str,
                      payload: Optional[dict[str, Any]] = None, *, timeout: float = POLL_TIMEOUT) -> dict[str, Any]:
    """POST ``payload`` to ``helper``'s machines API, signed; its signed JSON answer. Raises PeerError."""
    body = json.dumps(payload or {}, separators=(",", ":")).encode("utf-8")
    stamp, nonce = str(int(time.time())), secrets.token_hex(12)
    headers = {"Content-Type": "application/json", "X-Architect-Id": my_id, "X-Architect-Time": stamp,
               "X-Architect-Nonce": nonce,
               "X-Architect-Proof": sign_request(helper.secret, "POST", path, stamp, nonce, body)}
    url = f"http://{_url_host(helper.address)}:{helper.port}{path}"
    try:
        async with session.post(url, data=body, headers=headers,
                                timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
            raw, obj = await _read_json(resp)
            if resp.status != 200:
                msg = obj.get("error") if isinstance(obj, dict) and isinstance(obj.get("error"), str) else ""
                raise PeerError(msg or f"{helper.name} answered {resp.status}.", status=resp.status,
                                code=str(obj.get("code") or "") if isinstance(obj, dict) else "")
            if not hmac.compare_digest(resp.headers.get("X-Architect-Proof", ""),
                                       sign_reply(helper.secret, nonce, raw)):
                raise PeerError(f"The answer from {helper.address} wasn't signed by {helper.name}.", code="unsigned")
            if not isinstance(obj, dict):
                raise PeerError(f"{helper.name} sent an answer Architect can't read.")
            return obj
    except PeerError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        raise PeerError(f"{helper.name} doesn't answer.", code="offline") from e


# ---------------------------------------------------------------------------
# The RPC tunnel: framing and handshake
# ---------------------------------------------------------------------------

TUNNEL_MAGIC = b"ARCT\x01"


async def read_frame(reader: asyncio.StreamReader) -> dict[str, Any]:
    head = await reader.readexactly(4)
    (size,) = struct.unpack(">I", head)
    if size > MAX_FRAME:
        raise ValueError("frame too large")
    obj = json.loads((await reader.readexactly(size)).decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("frame is not an object")
    return obj


def frame(obj: dict[str, Any]) -> bytes:
    data = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    return struct.pack(">I", len(data)) + data


def _nodelay(writer: asyncio.StreamWriter) -> None:
    sock = writer.get_extra_info("socket")
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


def _xor(data: bytes, pad: bytes) -> bytes:
    return (int.from_bytes(data, "little") ^ int.from_bytes(pad[:len(data)], "little")).to_bytes(len(data), "little")


SEAL_HEAD = 4 + 32  # chunk length, HMAC-SHA256


class Sealer:
    """One direction of a tunnel after its handshake: every chunk is encrypted (a SHAKE-256 key
    stream) and signed (HMAC-SHA256) with keys only these two machines have, and numbered, so
    nothing can be read, changed, added, dropped or replayed on the way unnoticed. (Only Python's
    own hashlib/hmac: no extra library.)"""

    def __init__(self, enc_key: bytes, mac_key: bytes):
        self.enc_key, self.mac_key, self.seq = enc_key, mac_key, 0

    def _pad(self, n: int) -> bytes:
        return hashlib.shake_256(self.enc_key + self.seq.to_bytes(8, "big")).digest(n)

    def _tag(self, ct: bytes) -> bytes:
        msg = self.seq.to_bytes(8, "big") + len(ct).to_bytes(4, "big") + ct
        return hmac.new(self.mac_key, msg, hashlib.sha256).digest()

    def seal(self, data: bytes) -> bytes:
        ct = _xor(data, self._pad(len(data)))
        out = struct.pack(">I", len(ct)) + self._tag(ct) + ct
        self.seq += 1
        return out

    async def read(self, reader: asyncio.StreamReader) -> bytes:
        """The next chunk, opened; b"" at the end. Raises ValueError if anything was changed."""
        try:
            head = await reader.readexactly(SEAL_HEAD)
        except asyncio.IncompleteReadError as e:
            if not e.partial:
                return b""
            raise ValueError("cut short") from e
        (n,) = struct.unpack(">I", head[:4])
        if not 0 < n <= RELAY_CHUNK:
            raise ValueError("bad chunk size")
        try:
            ct = await reader.readexactly(n)
        except asyncio.IncompleteReadError as e:
            raise ValueError("cut short") from e
        if not hmac.compare_digest(head[4:], self._tag(ct)):
            raise ValueError("chunk not signed")
        data = _xor(ct, self._pad(n))
        self.seq += 1
        return data


def tunnel_sealers(secret: bytes, data: bytes) -> tuple[Sealer, Sealer]:
    """(user → lending machine, lending machine → user) for one tunnel; ``data`` holds both
    machines' fresh nonces, so every tunnel has its own keys."""
    k = hkdf(secret, b"architect-tunnel-v1", data, 128)
    return Sealer(k[0:32], k[32:64]), Sealer(k[64:96], k[96:128])


def _end(writer: asyncio.StreamWriter) -> None:
    with contextlib.suppress(Exception):
        if writer.can_write_eof():
            writer.write_eof()


async def _seal_pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, sealer: Sealer) -> bool:
    try:
        while True:
            data = await reader.read(RELAY_CHUNK)
            if not data:
                break
            writer.write(sealer.seal(data))
            await writer.drain()
    except (ConnectionError, OSError, asyncio.IncompleteReadError):
        pass
    _end(writer)
    return True


async def _open_pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, opener: Sealer) -> bool:
    """False if the other machine's data was tampered with (then everything is closed at once)."""
    try:
        while True:
            data = await opener.read(reader)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except ValueError as e:
        log.warning("RPC tunnel: data from the other machine was changed on the way (%s); closed", e)
        return False
    except (ConnectionError, OSError, asyncio.IncompleteReadError):
        pass
    _end(writer)
    return True


async def relay(plain: tuple[asyncio.StreamReader, asyncio.StreamWriter],
                sealed: tuple[asyncio.StreamReader, asyncio.StreamWriter], send: Sealer, recv: Sealer) -> None:
    """Pass bytes both ways, sealing what goes to the other machine and checking what comes from
    it, until either side is done; then close both."""
    try:
        tasks = [asyncio.ensure_future(_seal_pipe(plain[0], sealed[1], send)),
                 asyncio.ensure_future(_open_pipe(sealed[0], plain[1], recv))]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        # One direction ended: give the other a moment to deliver what is in flight (not after tampering).
        if pending and all(t.result() for t in done):
            _, pending = await asyncio.wait(pending, timeout=5.0)
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.wait(pending, timeout=1.0)
    finally:
        for w in (plain[1], sealed[1]):
            w.close()
        for w in (plain[1], sealed[1]):
            with contextlib.suppress(Exception):
                await asyncio.wait_for(w.wait_closed(), 2.0)


async def tunnel_open(helper: Helper, my_id: str, tag: str, *, timeout: float = TUNNEL_HANDSHAKE_SECONDS
                      ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, Sealer, Sealer]:
    """Connect to ``helper``'s RPC tunnel and prove who we are: (reader, writer, sealer for what we
    send, sealer for what we get). Raises PeerError (``code``: offline, busy, installing, off,
    unknown, unsigned, rpc)."""
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(helper.address, helper.port + TUNNEL_OFFSET, limit=TUNNEL_BUFFER), 8.0)
    except (OSError, asyncio.TimeoutError) as e:
        raise PeerError(f"{helper.name} doesn't answer.", code="offline") from e
    _nodelay(writer)
    try:
        mine = secrets.token_hex(16)
        writer.write(TUNNEL_MAGIC + frame({"id": my_id, "nonce": mine, "tag": tag}))
        await writer.drain()
        first = await asyncio.wait_for(read_frame(reader), 10.0)
        if first.get("error"):
            raise PeerError(str(first.get("error")), code=str(first.get("code") or ""))
        theirs = first.get("nonce")
        if not isinstance(theirs, str) or not _HEX_RE.match(theirs) or first.get("id") != helper.id:
            raise PeerError(f"Something else answered at {helper.address}.", code="unsigned")
        data = f"{mine}|{theirs}|{helper.id}|{my_id}".encode("ascii")
        writer.write(frame({"proof": proof(helper.secret, "tunnel-user", data)}))
        await writer.drain()
        second = await asyncio.wait_for(read_frame(reader), timeout)
        if second.get("error"):
            raise PeerError(str(second.get("error")), code=str(second.get("code") or ""))
        if not proof_ok(helper.secret, "tunnel-helper", data, second.get("proof")):
            raise PeerError(f"Something else answered at {helper.address}.", code="unsigned")
        send, recv = tunnel_sealers(helper.secret, data)
        return reader, writer, send, recv
    except PeerError:
        writer.close()
        raise
    except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.TimeoutError) as e:
        writer.close()
        raise PeerError(f"{helper.name} closed the connection.", code="offline") from e


# ---------------------------------------------------------------------------
# rpc-server (on the lending machine)
# ---------------------------------------------------------------------------


def find_rpc_server(folder: Path) -> Optional[Path]:
    """llama.cpp's RPC server program in a build folder (its name changed over the years)."""
    ext = ".exe" if sys.platform == "win32" else ""
    for name in RPC_SERVER_NAMES:
        p = Path(folder) / f"{name}{ext}"
        if p.is_file():
            return p
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def _port_open(port: int) -> bool:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 1.0)
    except (OSError, asyncio.TimeoutError):
        return False
    w.close()
    with contextlib.suppress(Exception):
        await w.wait_closed()
    return True


class RpcServer:
    """One llama.cpp ``rpc-server`` on 127.0.0.1, started when a machine needs it."""

    def __init__(self, cache_dir: Path, log_path: Optional[Path] = None):
        self.cache_dir = Path(cache_dir)
        self.log_path = log_path
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.job: Optional[procutil.Job] = None
        self.port = 0
        self.program: Optional[Path] = None
        self.devices: list[str] = []
        self.tail: list[str] = []
        self._lock = asyncio.Lock()
        self._reader: Optional[asyncio.Task] = None

    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def ensure(self, program: Path, devices: Optional[list[str]] = None) -> int:
        """Start ``program`` (or keep it running) and return its port once it accepts connections.
        ``devices``: what it offers (e.g. ["CUDA0", "CPU"]); none: its own choice (every graphics
        card, or the processor when there is none)."""
        devices = list(devices or [])
        async with self._lock:
            if self.running() and self.program == program and self.devices == devices:
                return self.port
            await self._stop_locked()
            # (A build that doesn't know an option gets the next, plainer command line.)
            tries = ([["--device", ",".join(devices), "-c"]] if devices else []) + [["-c"], []]
            for extra in tries:
                port = await self._start(program, extra)
                if port:
                    self.devices = devices
                    return port
            raise UserError("llama.cpp's helper program (rpc-server) didn't start: "
                            + (" ".join(self.tail[-3:]) or "no output"), 503)

    async def _start(self, program: Path, extra: list[str]) -> int:
        port = _free_port()
        env = dict(os.environ)
        env["LLAMA_CACHE"] = str(self.cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        cmd = [str(program), "-H", "127.0.0.1", "-p", str(port), *extra]  # (never on the network itself)
        log.info("starting %s", " ".join(cmd))
        self.tail = []
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, cwd=str(program.parent), env=env, **procutil.hidden_kwargs())
        except OSError as e:
            raise UserError(f"Architect couldn't start llama.cpp's helper program ({e.strerror or e}).", 503) from e
        job = procutil.Job(kill_on_close=True)
        with contextlib.suppress(Exception):
            job.assign(proc.pid)
        self.proc, self.job, self.port, self.program = proc, job, port, program
        self._reader = asyncio.ensure_future(self._read(proc))
        deadline = time.monotonic() + RPC_START_SECONDS
        while time.monotonic() < deadline:
            if proc.returncode is not None:
                break
            if await _port_open(port):
                return port
            await asyncio.sleep(0.2)
        await self._stop_locked()
        return 0

    async def _read(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        out = None
        if self.log_path is not None:
            with contextlib.suppress(OSError):
                out = await asyncio.to_thread(_open_log, self.log_path)
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                self.tail = (self.tail + [text])[-20:]
                if out is not None:
                    out.write(text + "\n")
                    out.flush()
        except (OSError, ValueError):
            pass
        finally:
            if out is not None:
                out.close()

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        proc, job = self.proc, self.job
        self.proc, self.job, self.port, self.program = None, None, 0, None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(Exception):
                if job is not None:
                    job.terminate()
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(procutil.wait_exit(proc), 5.0)
        if job is not None:
            with contextlib.suppress(Exception):
                job.close()
        if self._reader is not None:
            self._reader.cancel()
            self._reader = None


def _open_log(path: Path) -> Any:
    path.parent.mkdir(parents=True, exist_ok=True)
    return open(path, "a", encoding="utf-8")  # noqa: SIM115 - closed by RpcServer._read


def folder_bytes(folder: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(folder):
        for f in files:
            with contextlib.suppress(OSError):
                total += os.path.getsize(os.path.join(root, f))
    return total


# ---------------------------------------------------------------------------
# What a machine can lend
# ---------------------------------------------------------------------------


def model_memory(hw: Hardware, *, with_ram: bool = False) -> dict[str, Any]:
    """The memory llama.cpp can put a model in on a machine, as rpc-server offers it by default:
    the graphics cards (an Apple chip's share of the unified memory), or 70% of the RAM when there
    is no graphics card; ``with_ram``: graphics cards plus 70% of the RAM (Settings.lendMemory).
    ``bytes``, ``kind`` ("gpu" | "gpu+ram" | "apple" | "cpu") and a ``label``."""
    hw = hw if isinstance(hw, dict) else {}
    gpus = [g for g in (hw.get("gpus") or []) if isinstance(g, dict)]
    apple = [g for g in gpus if g.get("vendor") == "apple"]
    if apple:
        total = sum(int(g.get("vramBytes") or 0) for g in apple)
        return {"bytes": total, "kind": "apple", "label": str(apple[0].get("name") or "Apple GPU")}
    cards = [g for g in gpus if not g.get("integrated") and int(g.get("vramBytes") or 0) > 0]
    if cards:
        total = sum(int(g.get("vramBytes") or 0) for g in cards)
        names = sorted({str(g.get("name") or "graphics card") for g in cards})
        if with_ram:
            ram = int(hw.get("ramBytes") or 0)
            return {"bytes": total + int(ram * 0.7), "kind": "gpu+ram", "label": " + ".join(names) + " + memory"}
        return {"bytes": total, "kind": "gpu", "label": " + ".join(names)}
    ram = int(hw.get("ramBytes") or 0)
    return {"bytes": int(ram * 0.7), "kind": "cpu", "label": "processor and memory"}


# ---------------------------------------------------------------------------
# The machine you chat on: one link per paired machine
# ---------------------------------------------------------------------------


async def local_program_is_ours(writer: asyncio.StreamWriter) -> bool:
    """May the program that connected to a relay use it? Only a program of this machine's own
    user (llama-server, which Architect starts) may: the relay leads to another machine's
    rpc-server. The same check as the web app's local trust (architect/gateway/auth.py); where the
    system can't tell, loopback alone decides there too."""
    from architect.gateway import auth  # (here, not at the top: the gateway is the bigger module)

    try:
        same = await asyncio.to_thread(auth.connection_is_same_user, writer.transport)
    except Exception:  # noqa: BLE001 - as auth itself does when the system won't say
        log.warning("Architect can't check which user a program connecting to a relay runs as", exc_info=True)
        same = None
    return same is not False


class HelperLink:
    """Follows one paired machine: asks how it is every POLL_SECONDS and keeps the relay that
    llama-server reaches it through."""

    def __init__(self, cluster: Cluster, helper: Helper):
        self.cluster = cluster
        self.helper = helper
        self.relay_port = 0
        self.online = False
        self.info: dict[str, Any] = {}
        self.error = ""
        self.error_code = ""
        self.rtt_ms: Optional[float] = None
        self.last_seen = 0.0
        self.tunnels = 0  # open connections through the relay
        self.tunnel_error = ""
        self._server: Optional[asyncio.base_events.Server] = None
        self._poller: Optional[asyncio.Task] = None
        self._wake = asyncio.Event()
        self._poll_lock = asyncio.Lock()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._relay, "127.0.0.1", 0, limit=TUNNEL_BUFFER)
        self.relay_port = int(self._server.sockets[0].getsockname()[1])
        self._poller = asyncio.ensure_future(self._poll_loop())

    async def stop(self) -> None:
        if self._poller is not None:
            self._poller.cancel()
            with contextlib.suppress(BaseException):
                await self._poller
            self._poller = None
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 2.0)
            self._server = None

    def poke(self) -> None:
        self._wake.set()

    def ready(self, tag: str) -> bool:
        """Can llama-server use this machine now, with llama.cpp build ``tag``?"""
        eng = self.info.get("engine") if isinstance(self.info.get("engine"), dict) else {}
        busy = self.info.get("busy")
        return (self.online and self.helper.enabled and self.info.get("lend") is True and bool(tag)
                and eng.get("readyTag") == tag and not busy)

    async def _poll_loop(self) -> None:
        while True:
            await self.poll()
            self._wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self.cluster.poll_seconds)

    async def poll(self) -> None:
        """Ask the machine how it is (one question at a time: answers must not overtake each other)."""
        async with self._poll_lock:
            await self._poll_once()

    async def _poll_once(self) -> None:
        before = (self.online, self.ready(self.cluster.tag()), self.helper.address)
        t0 = time.monotonic()
        try:
            info = await signed_call(self.cluster.session(), self.helper, self.cluster.store.id, "/cluster/status",
                                     {"tag": self.cluster.tag(), "name": self.cluster.name()})
        except PeerError as e:
            if e.code == "offline":
                found = await self.cluster.find_again(self.helper)
                if found:
                    return await self._poll_once()
            elif e.status == 401:  # the other machine forgot this one
                e.message = (f"{self.helper.name} no longer knows this machine. Remove it here and add it "
                             "again.")
            self.online = False
            self.error, self.error_code = e.message, e.code or str(e.status or "")
        else:
            self.online = True
            self.error, self.error_code = "", ""
            self.rtt_ms = round((time.monotonic() - t0) * 1000, 1)
            self.last_seen = time.time()
            self.info = info
            name = clean_name(info.get("name"))
            if name and name != self.helper.name:
                self.helper.name = name
                self.cluster.save()
        after = (self.online, self.ready(self.cluster.tag()), self.helper.address)
        if after != before:
            self.cluster.changed()
        self.cluster.notify()

    async def _relay(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        _nodelay(writer)
        if not await local_program_is_ours(writer):
            log.warning("RPC relay to %s: a program of another user or a service on this machine connected; "
                        "it may not reach that machine", self.helper.name)
            writer.close()
            return
        try:
            r, w, send, recv = await tunnel_open(self.helper, self.cluster.store.id, self.cluster.tag())
        except PeerError as e:
            self.tunnel_error = e.message
            log.warning("RPC tunnel to %s: %s", self.helper.name, e.message)
            writer.close()
            self.cluster.notify()
            return
        self.tunnel_error = ""
        self.tunnels += 1
        self.cluster.notify()
        try:
            await relay((reader, writer), (r, w), send, recv)
        finally:
            self.tunnels -= 1
            self.cluster.notify()

    def view(self, tag: str) -> dict[str, Any]:
        info = self.info
        mem = info.get("memory") if isinstance(info.get("memory"), dict) else {}
        eng = info.get("engine") if isinstance(info.get("engine"), dict) else {}
        busy = info.get("busy") if isinstance(info.get("busy"), dict) else None
        if not self.online:
            state, text = "offline", self.error or f"{self.helper.name} doesn't answer."
        elif not self.helper.enabled:
            state, text = "paused", "Not used: switched off here."
        elif info.get("lend") is not True:
            state, text = "off", f"Lending is switched off on {self.helper.name}."
        elif busy:
            state, text = "busy", f"Busy: {clean_name(busy.get('name')) or 'another machine'} is using it."
        elif not tag:
            state, text = "waiting", "Install llama.cpp on this machine first (Settings → llama.cpp)."
        elif eng.get("readyTag") != tag:
            inst = eng.get("installing") if isinstance(eng.get("installing"), dict) else None
            if inst:
                state, text = "installing", f"Getting llama.cpp {tag} to match this machine…"
            else:
                state = "problem"
                text = str(eng.get("problem") or f"It doesn't have llama.cpp {tag} yet.")
        elif self.tunnels:
            state, text = "working", "Working on a model for this machine."
        else:
            state, text = "ready", "Ready"
        if self.tunnel_error and state in ("ready", "working"):
            state, text = "problem", self.tunnel_error
        inst = eng.get("installing") if isinstance(eng.get("installing"), dict) else None
        return {
            "id": self.helper.id, "name": self.helper.name, "os": self.helper.os or str(info.get("os") or ""),
            "address": self.helper.address, "enabled": self.helper.enabled, "online": self.online,
            "state": state, "stateText": text, "rttMs": self.rtt_ms,
            "memory": {"bytes": int(mem.get("bytes") or 0), "kind": str(mem.get("kind") or ""),
                       "label": str(mem.get("label") or ""), "ramBytes": int(mem.get("ramBytes") or 0)},
            "installing": {"tag": str(inst.get("tag") or ""), "progress": float(inst.get("progress") or 0.0)}
            if inst else None,
            "version": str(info.get("version") or ""), "pairedAt": self.helper.paired_at,
            "lastSeen": self.last_seen,
        }


# ---------------------------------------------------------------------------
# The whole thing
# ---------------------------------------------------------------------------


@dataclass
class EngineHooks:
    """What the cluster needs from the rest of Architect (App)."""

    tag: Callable[[], str]  # the llama.cpp build this machine runs ("" when unknown)
    backend: Callable[[], str]
    rpc_folder: Callable[[str], Optional[Path]]  # a build folder with rpc-server for that tag, or None
    want_build: Callable[[str], None]  # start getting that build (in the background)
    installing: Callable[[], Optional[dict[str, Any]]]  # {"tag", "progress"} while getting one
    problem: Callable[[str], str] = lambda tag: ""  # why that build can't be had ("" if none)


class Cluster:
    """This machine's side of the machines feature: lending (``LendService`` parts) and using
    (``HelperLink`` per paired machine). ``on_change`` is called when the set of machines a model
    can use changes; ``on_status`` whenever something shown on the Machines page changed."""

    def __init__(self, store_path: Path, *, data_dir: Path, version: str, hardware: Callable[[], Hardware],
                 engine: EngineHooks, settings: Callable[[], dict[str, Any]],
                 on_change: Callable[[], None] = lambda: None, on_status: Callable[[], None] = lambda: None,
                 port: int = CLUSTER_PORT, host: str = "0.0.0.0", discover_port: Optional[int] = None):
        self.store = Store(store_path)
        self.data_dir = Path(data_dir)
        self.version = version
        self.hardware = hardware
        self.engine = engine
        self.settings = settings
        self.on_change = on_change
        self.on_status = on_status
        self.port = port
        self.host = host
        self.discover_port = discover_port if discover_port is not None else port
        self.poll_seconds = POLL_SECONDS
        self.window = PairingWindow()
        self.links: dict[str, HelperLink] = {}
        self.found: dict[str, dict[str, Any]] = {}
        self.rpc = RpcServer(self.data_dir / "rpc-cache", self.data_dir / "logs" / "rpc-server.log")
        self.nonces = NonceCache()
        self.lending_error = ""
        self._session: Optional[aiohttp.ClientSession] = None
        self._runner: Optional[web.AppRunner] = None
        self._tunnel_server: Optional[asyncio.base_events.Server] = None
        self._udp: Optional[asyncio.DatagramTransport] = None
        self._active: dict[str, int] = {}  # user id -> open tunnels
        self._writers: dict[str, set[asyncio.StreamWriter]] = {}
        self._idle: Optional[asyncio.TimerHandle] = None
        self._pair_lock = asyncio.Lock()
        self._last_pair = 0.0
        self._started = False
        self._finding: dict[str, float] = {}
        self._addresses: list[str] = []
        self.user_tags: dict[str, str] = {}  # the llama.cpp build each machine that uses this one runs
        self._cache_size = 0
        self._cache_measured = -1e9
        self._cache_task: Optional[asyncio.Future] = None

    # -- lifecycle -------------------------------------------------------------

    async def start(self) -> None:
        await asyncio.to_thread(self.store.load)
        self._started = True
        for h in self.store.helpers.values():
            await self._add_link(h)
        await self.apply_settings()

    async def stop(self) -> None:
        self._started = False
        for link in list(self.links.values()):
            await link.stop()
        self.links.clear()
        await self._stop_lending()
        if self._session is not None:
            await self._session.close()
            self._session = None

    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(trust_env=False)
        return self._session

    def save(self) -> None:
        try:
            self.store.save()
        except OSError as e:
            log.warning("could not save machines.json: %s", e)

    def tag(self) -> str:
        return self.engine.tag() or ""

    def name(self) -> str:
        return clean_name(self.settings().get("machineName")) or default_name()

    def lending(self) -> bool:
        return self.settings().get("lendMachine") is True

    def rpc_devices(self) -> list[str]:
        """What rpc-server offers here when its default isn't right: with Settings.lendMemory and
        NVIDIA cards (CUDA), the cards *and* the processor with the computer's memory; [] = its
        default (every graphics card, or the processor when there is none)."""
        n = self.nvidia_cards()
        if self.settings().get("lendMemory") is not True or not n:
            return []
        return [*(f"CUDA{i}" for i in range(n)), "CPU"]

    def nvidia_cards(self) -> int:
        """NVIDIA cards llama.cpp runs on here (CUDA): only then can the memory be lent as well."""
        if self.engine.backend() != "cuda":
            return 0
        gpus = [g for g in (self.hardware() or {}).get("gpus") or [] if isinstance(g, dict)]
        return sum(1 for g in gpus if g.get("vendor") == "nvidia" and not g.get("integrated"))

    def lent_memory(self) -> dict[str, Any]:
        """What this machine offers a model, as the others are told."""
        hw = self.hardware() or {}
        mem = model_memory(hw, with_ram=bool(self.rpc_devices()))
        mem["ramBytes"] = int(hw.get("ramBytes") or 0)
        return mem

    def changed(self) -> None:
        with contextlib.suppress(Exception):
            self.on_change()

    def notify(self) -> None:
        with contextlib.suppress(Exception):
            self.on_status()

    async def apply_settings(self) -> None:
        """Start or stop lending after the setting changed (also at start)."""
        if not self._started:
            return
        if self.lending() and self._runner is None:
            await self._start_lending()
        elif not self.lending() and self._runner is not None:
            await self._stop_lending()
        self.notify()

    # -- lending ---------------------------------------------------------------

    async def _start_lending(self) -> None:
        self.lending_error = ""
        app = web.Application(client_max_size=MAX_BODY)
        app.router.add_get("/cluster/hello", self._h_hello)
        app.router.add_post("/cluster/pair", self._h_pair)
        app.router.add_post("/cluster/status", self._h_status)
        app.router.add_post("/cluster/forget", self._h_forget)
        runner = web.AppRunner(app, handle_signals=False, access_log=None)
        await runner.setup()
        try:
            site = web.TCPSite(runner, self.host, self.port)
            await site.start()
            if self.port == 0:
                self.port = int(runner.addresses[0][1])
            self._tunnel_server = await asyncio.start_server(self._h_tunnel, self.host, self.port + TUNNEL_OFFSET,
                                                             limit=TUNNEL_BUFFER)
        except OSError as e:
            await runner.cleanup()
            if self._tunnel_server is not None:
                self._tunnel_server.close()
                self._tunnel_server = None
            self.lending_error = (f"Architect couldn't open port {self.port} or {self.port + TUNNEL_OFFSET} "
                                  f"({e.strerror or e}). Is another program using it?")
            log.warning("lending: %s", self.lending_error)
            return
        self._runner = runner
        try:
            loop = asyncio.get_running_loop()
            self._udp, _ = await loop.create_datagram_endpoint(
                lambda: _Responder(self._answer), local_addr=(self.host, self.discover_port), allow_broadcast=True)
        except OSError as e:
            # (Pairing by address still works; only the list of machines found stays empty.)
            log.warning("lending: no answers to searches (UDP %s: %s)", self.discover_port, e)
        log.info("lending this machine on port %s", self.port)

    async def _stop_lending(self) -> None:
        self.window.close()
        if self._udp is not None:
            self._udp.close()
            self._udp = None
        if self._tunnel_server is not None:
            self._tunnel_server.close()
            for writers in self._writers.values():
                for w in list(writers):
                    w.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._tunnel_server.wait_closed(), 3.0)
            self._tunnel_server = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        await self.rpc.stop()

    def _answer(self) -> dict[str, Any]:
        return {"architect": PROTOCOL, "id": self.store.id, "name": self.name(), "os": os_key(),
                "version": self.version, "port": self.port, "pairing": self.window.active()}

    async def open_pairing(self) -> dict[str, Any]:
        if not self.lending() or self._runner is None:
            raise UserError("Switch on “Let my other machines use this one” first.", 409)
        await asyncio.to_thread(self.window.open)
        self.notify()
        return self.pairing_view()

    def close_pairing(self) -> None:
        self.window.close()
        self.notify()

    def pairing_view(self) -> dict[str, Any]:
        if not self.window.active():
            return {"open": False}
        return {"open": True, "code": format_code(self.window.code), "secondsLeft": self.window.seconds_left()}

    async def _h_hello(self, request: web.Request) -> web.Response:
        out = self._answer()
        out["lend"] = self.lending()
        offer = self.window.offer()
        if offer:
            out["offer"] = offer
        return web.json_response(out)

    async def _h_pair(self, request: web.Request) -> web.Response:
        async with self._pair_lock:
            # One attempt per second at most: guessing codes stays hopeless.
            wait = self._last_pair + 1.0 - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_pair = time.monotonic()
            try:
                obj = await request.json()
            except (ValueError, UnicodeDecodeError):
                return web.json_response({"error": "Not JSON."}, status=400)
            if not isinstance(obj, dict) or not _is_id(obj.get("id")) or obj.get("id") == self.store.id:
                return web.json_response({"error": "Not a machine Architect knows how to pair with."}, status=400)
            if obj.get("protocol") != PROTOCOL:
                return web.json_response({"error": MSG_OLD_PROTOCOL.format(name=self.name()), "code": "protocol"},
                                         status=409)
            try:
                # (a few big-number powers: off the event loop)
                secret, mine = await asyncio.to_thread(
                    self.window.accept, session=obj.get("session"), a_hex=obj.get("A"), given=obj.get("proof"),
                    user_id=obj["id"], my_id=self.store.id, my_name=self.name())
            except PairError as e:
                self.notify()
                return web.json_response({"error": e.message, "left": e.left}, status=e.status)
            uid = obj["id"]
            self.store.users[uid] = User(id=uid, name=clean_name(obj.get("name")) or "Machine", secret=secret,
                                         os=str(obj.get("os") or "")[:16], paired_at=utc_now())
            self.save()
            log.info("paired: %s may now use this machine", self.store.users[uid].name)
            self.notify()
            return web.json_response({"id": self.store.id, "name": self.name(), "os": os_key(), "proof": mine})

    async def _verify(self, request: web.Request) -> tuple[Optional[User], bytes, str]:
        """(the machine that signed it, the body, its nonce); (None, ...) if the signature fails."""
        body = await request.read()
        uid = request.headers.get("X-Architect-Id", "")
        stamp = request.headers.get("X-Architect-Time", "")
        nonce = request.headers.get("X-Architect-Nonce", "")
        given = request.headers.get("X-Architect-Proof", "")
        user = self.store.users.get(uid)
        if user is None or not stamp.isdigit() or not nonce or len(nonce) > 64 or not _HEX_RE.match(nonce):
            return None, body, nonce
        now = time.time()
        if abs(now - int(stamp)) > SIGN_WINDOW:
            return None, body, nonce
        if not hmac.compare_digest(sign_request(user.secret, request.method, request.path, stamp, nonce, body),
                                   given):
            return None, body, nonce
        if not self.nonces.fresh(f"{uid}:{nonce}", now):
            return None, body, nonce
        return user, body, nonce

    def _signed(self, user: User, nonce: str, obj: dict[str, Any], status: int = 200) -> web.Response:
        body = json.dumps(obj).encode("utf-8")
        return web.Response(body=body, status=status, content_type="application/json",
                            headers={"X-Architect-Proof": sign_reply(user.secret, nonce, body)})

    async def _h_status(self, request: web.Request) -> web.Response:
        user, body, nonce = await self._verify(request)
        if user is None:
            return web.json_response({"error": "This machine doesn't know you.", "code": "unknown"}, status=401)
        try:
            obj = json.loads(body.decode("utf-8")) if body else {}
        except (UnicodeDecodeError, ValueError):
            obj = {}
        obj = obj if isinstance(obj, dict) else {}
        name = clean_name(obj.get("name"))
        if name and name != user.name:
            user.name = name
            self.save()
            self.notify()
        tag = obj.get("tag") if isinstance(obj.get("tag"), str) and re.fullmatch(r"b\d{1,7}", obj["tag"]) else ""
        if tag:
            self.user_tags[user.id] = tag
        ready = ""
        problem = ""
        if tag:
            folder = self.engine.rpc_folder(tag)
            if folder is not None and find_rpc_server(folder) is not None:
                ready = tag
            elif folder is not None:
                problem = (f"llama.cpp {tag} on {self.name()} has no RPC helper program (rpc-server). "
                           "Update llama.cpp on both machines.")
            elif self.lending():
                problem = self.engine.problem(tag)
                if not problem:
                    self.engine.want_build(tag)
        mem = self.lent_memory()
        busy_id = next((uid for uid, n in self._active.items() if n > 0 and uid != user.id), "")
        busy = {"id": busy_id, "name": self.store.users[busy_id].name} if busy_id in self.store.users else None
        out = {"id": self.store.id, "name": self.name(), "os": os_key(), "version": self.version,
               "lend": self.lending(), "memory": mem, "busy": busy,
               "engine": {"tag": self.engine.tag(), "backend": self.engine.backend(), "readyTag": ready,
                          "installing": self.engine.installing(), "problem": problem}}
        return self._signed(user, nonce, out)

    async def _h_forget(self, request: web.Request) -> web.Response:
        user, _body, nonce = await self._verify(request)
        if user is None:
            return web.json_response({"error": "This machine doesn't know you.", "code": "unknown"}, status=401)
        reply = self._signed(user, nonce, {"ok": True})
        await self.remove_user(user.id)
        return reply

    async def remove_user(self, user_id: str) -> None:
        user = self.store.users.pop(user_id, None)
        if user is None:
            return
        self.save()
        for w in list(self._writers.get(user_id, ())):
            w.close()
        self.notify()

    async def _h_tunnel(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        _nodelay(writer)
        uid = ""
        try:
            magic = await asyncio.wait_for(reader.readexactly(len(TUNNEL_MAGIC)), 10.0)
            if magic != TUNNEL_MAGIC:
                writer.close()
                return
            hello = await asyncio.wait_for(read_frame(reader), 10.0)
            uid = hello.get("id") if isinstance(hello.get("id"), str) else ""
            theirs = hello.get("nonce")
            tag = hello.get("tag") if isinstance(hello.get("tag"), str) else ""
            user = self.store.users.get(uid)
            if user is None or not isinstance(theirs, str) or not _HEX_RE.match(theirs) or len(theirs) > 64:
                writer.write(frame({"error": "This machine doesn't know you.", "code": "unknown"}))
                await writer.drain()
                writer.close()
                return
            mine = secrets.token_hex(16)
            writer.write(frame({"nonce": mine, "id": self.store.id}))
            await writer.drain()
            data = f"{theirs}|{mine}|{self.store.id}|{uid}".encode("ascii")
            second = await asyncio.wait_for(read_frame(reader), 10.0)
            if not proof_ok(user.secret, "tunnel-user", data, second.get("proof")):
                writer.write(frame({"error": "This machine doesn't know you.", "code": "unknown"}))
                await writer.drain()
                writer.close()
                return
            refusal = self._tunnel_refusal(uid, tag)
            if refusal:
                writer.write(frame(refusal))
                await writer.drain()
                writer.close()
                return
            self._tunnel_opened(uid, writer)
            try:
                folder = self.engine.rpc_folder(tag)
                program = find_rpc_server(folder) if folder is not None else None
                if program is None:
                    writer.write(frame({"error": f"{self.name()} doesn't have llama.cpp {tag} ready yet.",
                                        "code": "installing"}))
                    await writer.drain()
                    writer.close()
                    return
                try:
                    port = await self.rpc.ensure(program, self.rpc_devices())
                    target = await asyncio.wait_for(
                        asyncio.open_connection("127.0.0.1", port, limit=TUNNEL_BUFFER), 10.0)
                except (UserError, OSError, asyncio.TimeoutError) as e:
                    msg = e.message if isinstance(e, UserError) else f"llama.cpp's helper program didn't answer ({e})."
                    writer.write(frame({"error": msg, "code": "rpc"}))
                    await writer.drain()
                    writer.close()
                    return
                _nodelay(target[1])
                writer.write(frame({"ok": True, "proof": proof(user.secret, "tunnel-helper", data)}))
                await writer.drain()
                from_user, to_user = tunnel_sealers(user.secret, data)
                await relay(target, (reader, writer), to_user, from_user)
            finally:
                self._tunnel_closed(uid, writer)
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.TimeoutError):
            writer.close()

    def _tunnel_refusal(self, uid: str, tag: str) -> Optional[dict[str, Any]]:
        if not self.lending():
            return {"error": f"Lending is switched off on {self.name()}.", "code": "off"}
        other = next((u for u, n in self._active.items() if n > 0 and u != uid), "")
        if other:
            who = self.store.users[other].name if other in self.store.users else "another machine"
            return {"error": f"{self.name()} is busy: {who} is using it.", "code": "busy"}
        if not re.fullmatch(r"b\d{1,7}", tag or ""):
            return {"error": "Install llama.cpp with Architect on this machine first.", "code": "installing"}
        return None

    def _tunnel_opened(self, uid: str, writer: asyncio.StreamWriter) -> None:
        self._active[uid] = self._active.get(uid, 0) + 1
        self._writers.setdefault(uid, set()).add(writer)
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        self.notify()

    def _tunnel_closed(self, uid: str, writer: asyncio.StreamWriter) -> None:
        self._active[uid] = max(0, self._active.get(uid, 0) - 1)
        if not self._active[uid]:
            del self._active[uid]
        self._writers.get(uid, set()).discard(writer)
        self._cache_measured = -1e9  # (it may have grown)
        if not any(self._active.values()):
            loop = asyncio.get_running_loop()
            if self._idle is not None:
                self._idle.cancel()
            self._idle = loop.call_later(RPC_IDLE_SECONDS, lambda: asyncio.ensure_future(self.rpc.stop()))
        self.notify()

    def cache_bytes(self) -> int:
        """The size of rpc-server's model cache here, as last measured (measured again in the
        background when that was more than a minute ago: it can hold thousands of files)."""
        if time.monotonic() - self._cache_measured > 60.0 and self._cache_task is None:
            self._cache_task = asyncio.ensure_future(self._measure_cache())
        return self._cache_size

    async def _measure_cache(self) -> None:
        try:
            cache = self.data_dir / "rpc-cache"
            size = await asyncio.to_thread(lambda: folder_bytes(cache) if cache.is_dir() else 0)
            self._cache_measured = time.monotonic()
            if size != self._cache_size:
                self._cache_size = size
                self.notify()
        finally:
            self._cache_task = None

    def used_by(self) -> list[str]:
        return [self.store.users[u].name for u, n in self._active.items() if n > 0 and u in self.store.users]

    async def clear_cache(self) -> None:
        """Delete the model parts other machines left here (they are sent again when needed)."""
        if any(self._active.values()):
            raise UserError("A machine is using this one right now. Try again when it is done.", 409)
        import shutil
        await self.rpc.stop()  # (rpc-server may hold files open, which Windows can't delete)
        await asyncio.to_thread(shutil.rmtree, self.data_dir / "rpc-cache", True)
        self._cache_size, self._cache_measured = 0, time.monotonic()
        self.notify()

    # -- using -------------------------------------------------------------------

    async def _add_link(self, helper: Helper) -> HelperLink:
        link = HelperLink(self, helper)
        await link.start()
        self.links[helper.id] = link
        return link

    async def hello(self, host: str, port: int) -> dict[str, Any]:
        address = f"{host}:{port}" if port != CLUSTER_PORT else host
        try:
            async with self.session().get(f"http://{_url_host(host)}:{port}/cluster/hello",
                                          timeout=aiohttp.ClientTimeout(total=6)) as resp:
                _raw, obj = await _read_json(resp)
                if resp.status != 200 or not isinstance(obj, dict):
                    raise UserError(MSG_NOT_ARCHITECT.format(address=address), 502)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, PeerError) as e:
            raise UserError(MSG_UNREACHABLE.format(address=address), 502) from e
        if obj.get("architect") != PROTOCOL or not _is_id(obj.get("id")):
            if isinstance(obj.get("architect"), int):
                raise UserError(MSG_OLD_PROTOCOL.format(name=clean_name(obj.get("name")) or address), 409)
            raise UserError(MSG_NOT_ARCHITECT.format(address=address), 502)
        return obj

    async def add(self, address: str, code: str) -> dict[str, Any]:
        """Pair with the lending machine at ``address`` using the code it shows."""
        host, port = parse_address(address)
        digits = code_digits(code)
        if not digits:
            raise UserError("Type the six-digit code shown on the other machine.")
        hello = await self.hello(host, port)
        name = clean_name(hello.get("name")) or host
        if hello["id"] == self.store.id:
            raise UserError(MSG_SELF)
        if hello.get("lend") is not True:
            raise UserError(MSG_NOT_LENDING.format(name=name), 409)
        offer = hello.get("offer") if isinstance(hello.get("offer"), dict) else None
        b = hex_to_int(offer.get("B")) if offer else 0
        if not offer or not in_group(b):
            raise UserError(MSG_NO_CODE.format(name=name), 409)
        w = code_scalar(digits)
        priv, pub = await asyncio.to_thread(spake_half, w, SPAKE_M)
        shared = await asyncio.to_thread(spake_shared, priv, w, b, SPAKE_N)
        a_hex, b_hex = int_to_hex(pub), int_to_hex(b)
        transcript = pair_transcript(self.store.id, hello["id"], a_hex, b_hex)
        confirm, secret = pair_keys(shared, w, transcript)
        payload = {"protocol": PROTOCOL, "id": self.store.id, "name": self.name(), "os": os_key(),
                   "version": self.version, "session": offer.get("session"), "A": a_hex,
                   "proof": proof(confirm, "user", transcript)}
        try:
            async with self.session().post(f"http://{_url_host(host)}:{port}/cluster/pair", json=payload,
                                           timeout=aiohttp.ClientTimeout(total=15)) as resp:
                _raw, obj = await _read_json(resp)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, PeerError) as e:
            raise UserError(MSG_UNREACHABLE.format(address=address), 502) from e
        if resp.status != 200 or not isinstance(obj, dict):
            msg = obj.get("error") if isinstance(obj, dict) and isinstance(obj.get("error"), str) else ""
            raise UserError(msg or f"{name} refused ({resp.status}).", 403 if resp.status == 403 else 409)
        if not proof_ok(confirm, "helper", transcript, obj.get("proof")):
            raise UserError(f"The answer didn't come from {name}. Try again on your home network.", 502)
        hid = hello["id"]
        old = self.links.pop(hid, None)
        if old is not None:
            await old.stop()
        helper = Helper(id=hid, name=clean_name(obj.get("name")) or name, address=host, port=port, secret=secret,
                        os=str(obj.get("os") or hello.get("os") or "")[:16], paired_at=utc_now())
        self.store.helpers[hid] = helper
        self.save()
        self.found.pop(hid, None)
        link = await self._add_link(helper)
        await link.poll()
        self.changed()
        self.notify()
        return link.view(self.tag())

    async def remove(self, machine_id: str) -> None:
        """Stop using a machine (and ask it to forget this one)."""
        helper = self.store.helpers.pop(machine_id, None)
        if helper is None:
            raise UserError("That machine isn't paired any more.", 404)
        self.save()
        link = self.links.pop(machine_id, None)
        if link is not None:
            await link.stop()
        with contextlib.suppress(PeerError):
            await signed_call(self.session(), helper, self.store.id, "/cluster/forget", {}, timeout=3.0)
        self.changed()
        self.notify()

    async def set_enabled(self, machine_id: str, enabled: bool) -> None:
        helper = self.store.helpers.get(machine_id)
        if helper is None:
            raise UserError("That machine isn't paired any more.", 404)
        helper.enabled = bool(enabled)
        self.save()
        self.changed()
        self.notify()

    async def search(self) -> list[dict[str, Any]]:
        """Look for lending machines on the network (the Machines page's list)."""
        found = await discover(self.discover_port)
        self.found = {a["id"]: a for a in found if a["id"] != self.store.id}
        for a in found:
            link = self.links.get(a["id"])
            if link is not None and (link.helper.address != a["address"] or link.helper.port != a["port"]):
                link.helper.address, link.helper.port = a["address"], a["port"]
                self.save()
                link.poke()
        self.notify()
        return self.found_view()

    async def find_again(self, helper: Helper) -> bool:
        """A paired machine that doesn't answer may have a new address: look for it (at most every
        30 s). True if it was found somewhere else."""
        now = time.monotonic()
        if now - self._finding.get(helper.id, 0.0) < 30.0:
            return False
        self._finding[helper.id] = now
        for a in await discover(self.discover_port, seconds=1.0):
            if a["id"] == helper.id and (a["address"], a["port"]) != (helper.address, helper.port):
                log.info("%s moved to %s", helper.name, a["address"])
                helper.address, helper.port = a["address"], a["port"]
                self.save()
                return True
        return False

    def found_view(self) -> list[dict[str, Any]]:
        return [{"id": a["id"], "name": a["name"], "os": a["os"], "address": a["address"] if a["port"] == CLUSTER_PORT
                 else f"{a['address']}:{a['port']}", "pairing": a["pairing"]}
                for a in self.found.values() if a["id"] not in self.store.helpers]

    # -- what models can use -------------------------------------------------------

    def endpoints(self) -> list[str]:
        """``--rpc`` value parts for the machines a model can use now (sorted by id: stable)."""
        tag = self.tag()
        return [f"127.0.0.1:{link.relay_port}" for _hid, link in sorted(self.links.items()) if link.ready(tag)]

    def lent_bytes(self) -> int:
        """Memory the usable machines lend (what they report), for "does it fit?"."""
        tag = self.tag()
        total = 0
        for link in self.links.values():
            if link.ready(tag):
                mem = link.info.get("memory") if isinstance(link.info.get("memory"), dict) else {}
                total += int(mem.get("bytes") or 0)
        return total

    def summary(self) -> dict[str, Any]:
        """For the status every page gets: counts and the pooled memory."""
        tag = self.tag()
        ready = [link for link in self.links.values() if link.ready(tag)]
        return {"lending": self.lending(), "usedBy": self.used_by(), "paired": len(self.links),
                "ready": len(ready), "lentBytes": self.lent_bytes(), "pairing": self.window.active()}

    def view(self, *, from_pc: bool) -> dict[str, Any]:
        """Everything the Machines page shows. The pairing code only on the machine itself."""
        tag = self.tag()
        mine = self.lent_memory()
        # (For a model run from here this machine counts its graphics memory: what it lends may
        # include its RAM, which a model run here uses anyway once the graphics memory is full.)
        own = int(model_memory(self.hardware() or {})["bytes"])
        machines = [link.view(tag) for link in sorted(self.links.values(), key=lambda x: x.helper.name.lower())]
        users = [{"id": u.id, "name": u.name, "os": u.os, "pairedAt": u.paired_at,
                  "active": self._active.get(u.id, 0) > 0}
                 for u in sorted(self.store.users.values(), key=lambda x: x.name.lower())]
        out = {
            "this": {"id": self.store.id, "name": self.name(), "os": os_key(), "memory": mine,
                     "lending": self.lending(), "lendingError": self.lending_error, "usedBy": self.used_by(),
                     "port": self.port, "addresses": [],
                     "cacheBytes": self.cache_bytes(), "canLendMemory": self.nvidia_cards() > 0,
                     "lendMemory": bool(self.rpc_devices()),
                     "ramBytes": int((self.hardware() or {}).get("ramBytes") or 0)},
            "machines": machines,
            "users": users,
            "found": self.found_view(),
            "pool": {"bytes": own + self.lent_bytes(), "thisBytes": own,
                     "lentBytes": self.lent_bytes(), "ready": sum(1 for m in machines if m["state"] in
                                                                   ("ready", "working"))},
            "tag": tag,
        }
        if from_pc:
            out["pairing"] = self.pairing_view()
            out["this"]["addresses"] = list(self._addresses)
        return out

    async def refresh_addresses(self) -> None:
        self._addresses = await asyncio.to_thread(shown_addresses)
