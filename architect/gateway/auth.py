"""Who may use the Architect gateway, and the request policy both gateway apps share.

* ``DeviceStore``: paired devices in ``devices.json``. Only the SHA-256 of each
  device token is ever stored; the token itself is shown once, at pairing.
  Devices of kind ``"api"`` are API keys for other apps: they may only use the
  OpenAI-compatible ``/v1`` API (see ``AuthResult.api_only``).
* ``PairingCodes``: short-lived ``ABCD-EFGH`` codes (40 random bits, 10 minutes,
  at most 3 redemptions each). A code can be made for API keys only.
* ``RateLimiter``: sliding-window counters with bounded memory (failed pairing
  attempts: 10 per IP per 10 minutes; when 300 attempts fail overall, the open
  codes are cancelled instead of blocking everyone).
* ``Auth``: ties it together: local trust ("this PC"), cookie and Bearer
  authentication, CSRF checks, cookies.
* A browser paired on this PC itself gets a token that only works from this PC
  (``localOnly`` in devices.json): browsers send a cookie for 127.0.0.1 to every
  port, so another account's local web server could otherwise collect and reuse it.
* Local trust needs more than a loopback address: the program on the other end
  of the connection must run as the same OS user as Architect (``peer_is_owner``).
  On Windows, loopback is shared by every user and service on the machine.
* HTTP helpers used by ``server.py`` and ``proxy.py``: JSON errors, the error
  middleware, security headers and size-limited body reading.

See docs/ARCHITECTURE.md, "Security model".
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import struct
import sys
import time
import unicodedata
import weakref
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from hmac import compare_digest
from pathlib import Path
from typing import Any, Optional
from collections.abc import Callable, Collection
from urllib.parse import urlsplit

from aiohttp import web

from architect.config import write_json_atomic
from architect.netguard import FETCH_UA_MARK
from architect.schema import Device, UserError

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

COOKIE_NAME = "architect_token"
COOKIE_MAX_AGE = 400 * 24 * 3600  # browsers cap cookie lifetimes at 400 days

# 32 symbols (5 bits each) without the look-alikes I, O, 0 and 1.
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 8  # 8 x 5 bits = 40 bits
CODE_TTL_SECONDS = 600.0
CODE_MAX_USES = 3  # Safari + Home Screen app + native app
MAX_ACTIVE_CODES = 4  # older unexpired codes are dropped when a 5th is made

FAIL_WINDOW_SECONDS = 600.0
FAIL_LIMIT_PER_IP = 10
# Failures from everyone together. Reaching it cancels the open codes (so guessing
# can't go on against them) but never blocks pairing: a fresh code from the PC
# still works. With 40-bit codes and at most 4 open ones, 300 guesses succeed with
# a probability of about 1e-9.
FAIL_LIMIT_TOTAL = 300
RATE_LIMIT_MAX_KEYS = 4096

MAX_DEVICES = 100
TOUCH_INTERVAL_SECONDS = 60.0  # how often lastSeen/lastIp is refreshed in memory
SAVE_INTERVAL_SECONDS = 300.0  # how often a lastSeen-only change is written to disk
MAX_TOKEN_LENGTH = 512
MAX_DEVICE_NAME = 64
LARGE_JSON = 256 * 1024  # parse bodies above this size off the event loop
DEVICE_KINDS = ("browser", "app", "api")

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Any of these means the request went through a proxy (tailscale serve adds
# X-Forwarded-For/-Host/-Proto and the Tailscale-User-* identity headers), so it
# must never count as "this PC".
PROXY_HEADERS = (
    "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Forwarded-Port",
    "X-Forwarded-Server", "X-Real-IP", "Forwarded", "Via",
    "Tailscale-User-Login", "Tailscale-User-Name", "Tailscale-User-Profile-Pic",
    "Tailscale-Funnel-Request", "Tailscale-Headers-Info",
)

MSG_PAIRING_REQUIRED = "pairing required"
MSG_BAD_CODE = ("That code didn't work. It may be mistyped or expired. "
                "Make a new one on your PC in Architect → Settings → Connect iPhone.")
MSG_RATE_LIMITED = ("Too many wrong codes were tried. Wait a few minutes, then try again "
                    "with a new code from Architect on your PC.")
MSG_TOO_MANY_DEVICES = ("Too many devices are paired with Architect. Remove ones you no longer use in "
                        "Settings → Connect iPhone, then try again.")
MSG_CSRF = ("This request was blocked because it didn't come from the Architect app. "
            "Reload the page and try again.")
MSG_NEED_JSON = "Architect only accepts JSON here. Reload the page and try again."
MSG_BAD_JSON = "The request couldn't be read (it isn't valid JSON)."
MSG_NOT_OBJECT = "The request couldn't be read (expected a JSON object)."
MSG_TOO_LARGE = "That request is too large. If you attached images, try fewer or smaller ones."
MSG_SAVE_FAILED = ("Architect couldn't save its list of paired devices. Check that there is free disk "
                   "space, then try again.")
MSG_DEVICES_READ_ONLY = ("Architect couldn't open its list of paired devices, so it can't save changes to it "
                         "right now. Restart Architect and try again.")
MSG_DEVICES_UNREADABLE = ("Architect couldn't open its list of paired devices, so it can't show them right now. "
                          "Restart Architect and try again.")
MSG_API_ONLY = ("This key only works with the OpenAI-compatible API (/v1). To use the Architect app on this "
                "device, pair it with a new code from your PC.")
MSG_OWN_READER = "Architect's page reader can't open Architect itself."
GENERIC_ERROR = "Something went wrong inside Architect. Details are in the log."

CSP = ("default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
       "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
}

_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_DEVICE_ID_RE = re.compile(r"^[0-9a-f]{8,64}$")
_HOST_RE = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9.\-]{0,253})|\[[0-9A-Fa-f:.]{2,45}\])(?::[0-9]{1,5})?$")
_CODE_SEPARATORS = re.compile(r"[\s\-‐-―−_]+")
LOCAL_HOST_NAMES = ("127.0.0.1", "localhost", "[::1]")


def utc_iso(ts: float) -> str:
    """Unix time -> ISO 8601 UTC string such as ``2026-12-04T05:49:24Z``."""
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def for_log(value: object, limit: int = 300) -> str:
    """Client-supplied text made safe for one log line: quoted and escaped (no
    newlines or control characters can forge extra lines), and shortened."""
    text = value if isinstance(value, str) else str(value)
    if len(text) > limit:
        text = text[:limit] + "…"
    return repr(text)


class RateLimited(UserError):
    """429 with a Retry-After header (seconds)."""

    def __init__(self, retry_after: float, message: str = MSG_RATE_LIMITED):
        super().__init__(message, 429)
        self.headers = {"Retry-After": str(max(1, math.ceil(retry_after)))}


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------


class RateLimiter:
    """Counts events per key inside a sliding time window.

    Memory is bounded: each key keeps at most ``limit`` timestamps, and at most
    ``max_keys`` keys are tracked (expired keys are purged first, then the
    least recently used ones are dropped).
    """

    def __init__(self, limit: int, window: float, clock: Callable[[], float] = time.time,
                 max_keys: int = RATE_LIMIT_MAX_KEYS):
        if limit < 1 or window <= 0 or max_keys < 1:
            raise ValueError("limit, window and max_keys must be positive")
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self._clock = clock
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._hits)

    def _fresh(self, key: str, now: float) -> Optional[deque[float]]:
        dq = self._hits.get(key)
        if dq is None:
            return None
        while dq and dq[0] <= now - self.window:
            dq.popleft()
        if not dq:
            del self._hits[key]
            return None
        return dq

    def retry_after(self, key: str) -> float:
        """Seconds until ``key`` may try again (0 when it is not limited)."""
        now = self._clock()
        dq = self._fresh(key, now)
        if dq is None or len(dq) < self.limit:
            return 0.0
        return max(0.0, dq[0] + self.window - now)

    def count(self, key: str) -> int:
        """Events recorded for ``key`` inside the window (at most ``limit``)."""
        dq = self._fresh(key, self._clock())
        return 0 if dq is None else len(dq)

    def reset(self, key: str) -> None:
        """Forget every event of ``key``."""
        self._hits.pop(key, None)

    def hit(self, key: str) -> None:
        """Record one event for ``key``."""
        now = self._clock()
        dq = self._fresh(key, now)
        if dq is None:
            dq = deque(maxlen=self.limit)
            self._hits[key] = dq
        dq.append(now)
        self._hits.move_to_end(key)
        if len(self._hits) > self.max_keys:
            self._purge(now)

    def _purge(self, now: float) -> None:
        for k in list(self._hits):
            self._fresh(k, now)
        while len(self._hits) > self.max_keys:
            self._hits.popitem(last=False)


# ---------------------------------------------------------------------------
# Pairing codes
# ---------------------------------------------------------------------------


def normalize_code(text: object) -> str:
    """User input -> the 8 code symbols, or "" if it can't be a code.

    Case-insensitive; dashes and spaces are optional."""
    if not isinstance(text, str) or len(text) > 64:
        return ""
    t = _CODE_SEPARATORS.sub("", text).upper()
    if len(t) != CODE_LENGTH or any(c not in CODE_ALPHABET for c in t):
        return ""
    return t


def format_code(raw: str) -> str:
    """``ABCDEFGH`` -> ``ABCD-EFGH``."""
    return f"{raw[:4]}-{raw[4:]}"


@dataclass
class _Code:
    value: str  # normalized, 8 symbols
    expires: float
    uses: int = 0
    api_only: bool = False  # pairs API keys (kind "api") only, whatever the client asks for
    minted_by: Optional[str] = None  # device that asked for the code (None: the PC's local trust)


class PairingCodes:
    """The pairing codes currently shown on the PC."""

    def __init__(self, clock: Callable[[], float] = time.time, *, ttl: float = CODE_TTL_SECONDS,
                 max_uses: int = CODE_MAX_USES, max_active: int = MAX_ACTIVE_CODES):
        self._clock = clock
        self.ttl = ttl
        self.max_uses = max_uses
        self.max_active = max_active
        self._codes: list[_Code] = []

    def __len__(self) -> int:
        self._prune()
        return len(self._codes)

    def _prune(self) -> None:
        now = self._clock()
        self._codes = [c for c in self._codes if c.expires > now and c.uses < self.max_uses]

    def new(self, *, api_only: bool = False, minted_by: Optional[str] = None) -> tuple[str, float]:
        """Make a fresh code. Returns (``"ABCD-EFGH"``, expiry as Unix time).
        ``api_only`` codes pair API keys only; ``minted_by`` is the device that
        asked for it (its codes are dropped when that device is revoked)."""
        self._prune()
        while True:
            raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
            if all(c.value != raw for c in self._codes):
                break
        code = _Code(raw, self._clock() + self.ttl, api_only=api_only, minted_by=minted_by)
        self._codes.append(code)
        del self._codes[:-self.max_active]
        return format_code(raw), code.expires

    def redeem(self, text: object) -> Optional[_Code]:
        """Use one redemption of the code typed by the user. Constant-time compare
        against every live code. Returns the code (truthy), or None when nothing
        matches. A code made for API keys works once: the page that made it
        redeems it straight away, so nothing else may use it after that."""
        self._prune()
        wanted = normalize_code(text)
        if not wanted:
            return None
        wanted_b = wanted.encode("ascii")
        match: Optional[_Code] = None
        for c in self._codes:  # no early exit: timing doesn't reveal which code matched
            if compare_digest(c.value.encode("ascii"), wanted_b):
                match = c
        if match is None:
            return None
        match.uses += 1
        if match.api_only:
            match.uses = self.max_uses
        self._prune()
        return match

    def clear(self) -> int:
        """Cancel every open code. Returns how many there were."""
        self._prune()
        n = len(self._codes)
        self._codes = []
        return n

    def drop_minted_by(self, device_id: str) -> None:
        """Cancel the open codes that ``device_id`` asked for."""
        self._codes = [c for c in self._codes if c.minted_by is None or c.minted_by != device_id]


# ---------------------------------------------------------------------------
# Paired devices
# ---------------------------------------------------------------------------


def hash_token(token: str) -> str:
    """SHA-256 hex digest of a device token (what devices.json stores). Never
    raises, even for header text that wasn't valid UTF-8 (lone surrogates)."""
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()


def clean_device_name(name: object, kind: str = "browser") -> str:
    """A printable, single-line device name of at most 64 characters."""
    default = {"app": "iPhone app", "api": "API client"}.get(kind, "Browser")
    if not isinstance(name, str):
        return default
    out = "".join(" " if ch.isspace() else ch for ch in name
                  if ch.isspace() or not unicodedata.category(ch).startswith("C"))
    out = " ".join(out.split())[:MAX_DEVICE_NAME].strip()
    return out or default


class DeviceStore:
    """Paired devices, persisted in devices.json as
    ``{"version": 1, "devices": [{id, name, kind, createdAt, lastSeen, lastIp, tokenHash}]}``.
    A device may also carry ``"localOnly": true``: its token belongs to a browser
    on this PC and is accepted only from this PC (see ``Auth.authenticate``).

    Lookups and changes happen in memory on the event loop; file writes run in a
    worker thread. A damaged file (not JSON, or not the expected shape) is set
    aside and every device must pair again (fail closed).

    A file that exists but can't be opened (a virus scanner or OneDrive has it
    locked, a permission problem) is not damage: the read is retried a few
    times, and if it still fails the store stays empty and read-only until
    Architect restarts. Paired devices can't sign in meanwhile (fail closed), but
    the file is never renamed, deleted or written over, and changes are refused
    with ``MSG_DEVICES_READ_ONLY``."""

    READ_ATTEMPTS = 5
    READ_RETRY_SECONDS = 0.05  # doubled after each failed try: 0.75 s of waiting at most

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self._clock = clock
        self._devices: dict[str, dict[str, Any]] = {}
        self._by_hash: dict[str, str] = {}
        self._touched: dict[str, float] = {}
        self._dirty = False
        self._last_save = clock()
        self._save_lock = asyncio.Lock()
        # True when devices.json exists but couldn't be read: nothing may be written over it.
        self.read_only = False
        # Called with the device id right after a device is revoked (Auth uses it
        # to cancel the pairing codes that device asked for).
        self.on_revoke: list[Callable[[str], None]] = []
        self._load()

    # -- loading -----------------------------------------------------------

    def _read_text(self) -> Optional[str]:
        """The file's text, or None when there is no file. An OSError (the file is
        locked or can't be opened right now) is retried with a short backoff and
        raised if it lasts. A UnicodeDecodeError (damage) is raised at once."""
        delay = self.READ_RETRY_SECONDS
        for attempt in range(1, self.READ_ATTEMPTS + 1):
            try:
                return self.path.read_text(encoding="utf-8")
            except FileNotFoundError:
                return None
            except OSError:
                if attempt >= self.READ_ATTEMPTS:
                    raise
                time.sleep(delay)
                delay *= 2
        return None  # pragma: no cover - the loop always returns or raises

    def _load(self) -> None:
        try:
            text = self._read_text()
            if text is None:
                return
            raw = json.loads(text)
            if not isinstance(raw, dict) or not isinstance(raw.get("devices", []), list):
                raise ValueError("devices.json has an unexpected shape")
        except OSError as exc:
            self.read_only = True
            log.warning("devices.json could not be opened (%s). Until Architect restarts, paired devices can't "
                        "sign in and no device can be paired; the file is left as it is.", exc)
            return
        except (ValueError, RecursionError) as exc:  # json.JSONDecodeError and UnicodeDecodeError are ValueErrors
            log.warning("devices.json is damaged (%s); all devices must pair again", exc)
            try:
                self.path.rename(self.path.with_name(f"{self.path.name}.broken-{int(time.time())}"))
            except OSError:
                pass
            return
        for entry in raw.get("devices", []):
            dev = self._valid_entry(entry)
            if dev is None:
                log.warning("Skipping an invalid entry in devices.json")
                continue
            if dev["id"] in self._devices or dev["tokenHash"] in self._by_hash:
                continue
            self._devices[dev["id"]] = dev
            self._by_hash[dev["tokenHash"]] = dev["id"]

    @staticmethod
    def _valid_entry(entry: Any) -> Optional[dict[str, Any]]:
        if not isinstance(entry, dict):
            return None
        dev_id, token_hash = entry.get("id"), entry.get("tokenHash")
        if not isinstance(dev_id, str) or not _DEVICE_ID_RE.match(dev_id):
            return None
        if not isinstance(token_hash, str) or not _HEX_RE.match(token_hash):
            return None
        kind = entry.get("kind") if entry.get("kind") in DEVICE_KINDS else "browser"

        def s(key: str) -> str:
            v = entry.get(key)
            return v[:64] if isinstance(v, str) else ""

        dev = {"id": dev_id, "name": clean_device_name(entry.get("name"), kind), "kind": kind,
               "createdAt": s("createdAt"), "lastSeen": s("lastSeen"), "lastIp": s("lastIp"),
               "tokenHash": token_hash}
        if entry.get("localOnly") is True:
            dev["localOnly"] = True
        return dev

    # -- queries -----------------------------------------------------------

    def __len__(self) -> int:
        return len(self._devices)

    def __contains__(self, device_id: object) -> bool:
        return isinstance(device_id, str) and device_id in self._devices

    def public(self, device_id: str, current_id: Optional[str] = None) -> Optional[Device]:
        """The device as the API shows it (never includes the token hash)."""
        d = self._devices.get(device_id)
        if d is None:
            return None
        return {"id": d["id"], "name": d["name"], "kind": d["kind"], "createdAt": d["createdAt"],
                "lastSeen": d["lastSeen"], "lastIp": d["lastIp"], "current": d["id"] == current_id}

    def list(self, current_id: Optional[str] = None) -> list[Device]:
        """All devices, most recently seen first."""
        out = [self.public(i, current_id) for i in self._devices]
        out.sort(key=lambda d: (d.get("lastSeen") or d.get("createdAt") or ""), reverse=True)
        return out  # type: ignore[return-value]

    def kind(self, device_id: Optional[str]) -> Optional[str]:
        """The device's kind (browser, app or api), or None if it isn't paired."""
        dev = self._devices.get(device_id) if isinstance(device_id, str) else None
        return None if dev is None else dev["kind"]

    def local_only(self, device_id: Optional[str]) -> bool:
        """True when the device's token may only be used from this PC."""
        dev = self._devices.get(device_id) if isinstance(device_id, str) else None
        return dev is not None and dev.get("localOnly") is True

    def find_by_token(self, token: object) -> Optional[str]:
        """Device id for a token, or None. Accepts any input safely (tokens are
        always ASCII; anything else, such as undecodable header bytes, is no token)."""
        if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LENGTH or not token.isascii():
            return None
        h = hash_token(token)
        dev_id = self._by_hash.get(h)
        if dev_id is None:
            return None
        dev = self._devices.get(dev_id)
        if dev is None or not compare_digest(dev["tokenHash"], h):
            return None
        return dev_id

    # -- changes -----------------------------------------------------------

    async def add(self, name: str, kind: str, ip: str, *, local_only: bool = False) -> tuple[str, Device]:
        """Create a device. Returns (token, device). The token is returned only
        here; afterwards only its hash exists. ``local_only``: the token will
        only be accepted from this PC."""
        if kind not in DEVICE_KINDS:
            raise UserError("Unknown device kind.", 400)
        self.check_writable()
        token = secrets.token_urlsafe(32)
        dev_id = secrets.token_hex(8)
        while dev_id in self._devices:
            dev_id = secrets.token_hex(8)
        now = utc_iso(self._clock())
        dev = {"id": dev_id, "name": clean_device_name(name, kind), "kind": kind, "createdAt": now,
               "lastSeen": now, "lastIp": ip[:64], "tokenHash": hash_token(token)}
        if local_only:
            dev["localOnly"] = True
        self._devices[dev_id] = dev
        self._by_hash[dev["tokenHash"]] = dev_id
        self._touched[dev_id] = self._clock()
        try:
            await self._save()
        except OSError as exc:
            self._remove(dev_id)
            log.error("Could not save devices.json: %s", exc)
            raise UserError(MSG_SAVE_FAILED, 500) from exc
        return token, self.public(dev_id, dev_id)  # type: ignore[return-value]

    async def rename(self, device_id: str, name: str) -> Device:
        """Rename a device; raises a 404 UserError for unknown ids (a 503 one first while the
        list couldn't be read: every device looks unknown then)."""
        self.check_writable()
        dev = self._devices.get(device_id)
        if dev is None:
            raise UserError("That device isn't paired any more.", 404)
        dev["name"] = clean_device_name(name, dev["kind"])
        try:
            await self._save()
        except OSError as exc:
            raise UserError(MSG_SAVE_FAILED, 500) from exc
        return self.public(device_id)  # type: ignore[return-value]

    async def revoke(self, device_id: str) -> bool:
        """Forget a device (its token stops working at once). False if unknown. Raises a 503
        UserError while the list couldn't be read (every device looks unknown then)."""
        self.check_writable()
        if device_id not in self._devices:
            return False
        self._remove(device_id)
        for hook in list(self.on_revoke):
            try:
                hook(device_id)
            except Exception:  # pragma: no cover - defensive
                log.exception("A revoke hook failed")
        try:
            await self._save()
        except OSError as exc:
            # Already revoked in memory; it would come back after a restart.
            raise UserError(MSG_SAVE_FAILED, 500) from exc
        return True

    def check_writable(self) -> None:
        """Raise a 503 UserError when devices.json couldn't be read at startup:
        writing now would replace it with this (empty) list."""
        if self.read_only:
            raise UserError(MSG_DEVICES_READ_ONLY, 503)

    def _remove(self, device_id: str) -> None:
        dev = self._devices.pop(device_id, None)
        if dev is not None:
            self._by_hash.pop(dev["tokenHash"], None)
        self._touched.pop(device_id, None)

    def keep_on_this_pc(self, device_id: str) -> None:
        """From now on, accept this device's token only from this PC. Takes effect
        at once; written to disk with the next save."""
        dev = self._devices.get(device_id)
        if dev is not None and dev.get("localOnly") is not True:
            dev["localOnly"] = True
            self._dirty = True

    def touch(self, device_id: str, ip: str) -> bool:
        """Note that a device was just seen. In-memory updates are throttled to
        once a minute (or an IP change); returns True when a save is due."""
        dev = self._devices.get(device_id)
        if dev is None:
            return False
        now = self._clock()
        ip = ip[:64]
        if now - self._touched.get(device_id, -math.inf) >= TOUCH_INTERVAL_SECONDS or dev["lastIp"] != ip:
            self._touched[device_id] = now
            dev["lastSeen"] = utc_iso(now)
            dev["lastIp"] = ip
            self._dirty = True
        return self._dirty and now - self._last_save >= SAVE_INTERVAL_SECONDS

    async def flush(self) -> None:
        """Write pending lastSeen changes, if any."""
        if self._dirty and not self.read_only:
            await self._save()

    async def _save(self) -> None:
        self.check_writable()  # never write over a file that couldn't be read
        async with self._save_lock:
            snapshot = {"version": 1, "devices": [dict(d) for d in self._devices.values()]}
            self._dirty = False
            self._last_save = self._clock()
            try:
                await asyncio.to_thread(write_json_atomic, self.path, snapshot)
            except OSError:
                self._dirty = True
                raise


# ---------------------------------------------------------------------------
# Request inspection helpers
# ---------------------------------------------------------------------------


def _ip(text: object) -> Optional[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    if not isinstance(text, str) or not text or len(text) > 64:
        return None
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def is_loopback(text: object) -> bool:
    """True for 127.0.0.0/8, ::1 and IPv4-mapped loopback addresses."""
    addr = _ip(text)
    return addr is not None and addr.is_loopback


def arrival_port(request: web.BaseRequest) -> Optional[int]:
    """The local port the connection arrived on."""
    transport = request.transport
    if transport is None:
        return None
    sock = transport.get_extra_info("sockname")
    if isinstance(sock, (tuple, list)) and len(sock) >= 2 and isinstance(sock[1], int):
        return sock[1]
    return None


def single_header(request: web.BaseRequest, name: str) -> Optional[str]:
    """The header's value if it appears exactly once, else None."""
    values = request.headers.getall(name, [])
    return values[0] if len(values) == 1 else None


def is_https(request: web.BaseRequest) -> bool:
    """TLS on this connection, or a proxy (tailscale serve) said the client used HTTPS."""
    if request.secure:
        return True
    proto = request.headers.get("X-Forwarded-Proto", "")
    return proto.split(",")[0].strip().lower() == "https"


def normalize_origin(text: object) -> Optional[str]:
    """``scheme://host:port`` with an explicit port, lowercase; None if invalid."""
    if not isinstance(text, str) or not text or len(text) > 300:
        return None
    try:
        u = urlsplit(text)
        port = u.port
    except ValueError:
        return None
    scheme = u.scheme.lower()
    if scheme not in ("http", "https") or not u.hostname or u.username is not None or u.password is not None:
        return None
    if u.path not in ("", "/") or u.query or u.fragment:
        return None
    host = u.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    if port is None:
        port = 443 if scheme == "https" else 80
    return f"{scheme}://{host}:{port}"


def request_origin(request: web.BaseRequest) -> Optional[str]:
    """The origin a browser would use for this request (scheme + Host)."""
    host = single_header(request, "Host")
    if not host or not _HOST_RE.match(host):
        return None
    return normalize_origin(f"{'https' if is_https(request) else 'http'}://{host}")


def content_type(request: web.BaseRequest) -> str:
    return request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()


def is_json_request(request: web.BaseRequest) -> bool:
    return content_type(request) == "application/json"


def is_cross_site(request: web.BaseRequest, ui_paths: Collection[str] = ()) -> bool:
    """True when a browser says this request was started by another site
    (``Sec-Fetch-Site: cross-site`` or ``same-site``; other ports of 127.0.0.1
    count as same-site). The one exception is a top-level GET navigation to one
    of ``ui_paths`` (a link to the app). Requests without the header (programs,
    older browsers), same-origin and user-typed (``none``) requests pass."""
    site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if site not in ("cross-site", "same-site"):
        return False
    mode = (request.headers.get("Sec-Fetch-Mode") or "").strip().lower()
    dest = (request.headers.get("Sec-Fetch-Dest") or "document").strip().lower()
    top_level_link = (request.method in ("GET", "HEAD") and mode == "navigate" and dest == "document"
                      and request.path in ui_paths and not request.query_string)
    return not top_level_link


def _split_host(host: str) -> tuple[str, Optional[int]]:
    """``"name:8686"`` -> (``"name"``, 8686); ``"[::1]:80"`` -> (``"[::1]"``, 80)."""
    name, port = host, None
    if host.startswith("["):
        end = host.find("]")
        if end != -1 and host[end + 1:end + 2] == ":":
            name, port_text = host[:end + 1], host[end + 2:]
            port = int(port_text) if port_text.isdigit() and port_text.isascii() else None
    elif host.count(":") == 1:
        name, port_text = host.split(":")
        port = int(port_text) if port_text.isdigit() and port_text.isascii() else None
    return name.lower(), port


# ---------------------------------------------------------------------------
# Who is at the other end of a loopback connection
# ---------------------------------------------------------------------------
#
# Loopback is shared by every account and service on the machine (on Windows:
# every logon session too), so "the request came from 127.0.0.1" doesn't mean it
# came from the person who runs Architect. Local trust also needs the program at the
# other end of the TCP connection to run as Architect's own OS user:
#
# * Windows: GetExtendedTcpTable maps the client's (address, port) to its process
#   id; that process's token user SID must equal ours. A process Architect may not
#   open (another user's) is not trusted.
# * Linux: /proc/net/tcp{,6} lists the owner uid of each socket.
# * macOS: the kernel's list of TCP sockets (sysctl net.inet.tcp.pcblist_n, as
#   netstat reads it) names the owner uid of each socket. Our own end of the
#   connection must be in it under our uid, or this macOS lays the list out in a way
#   Architect doesn't know: then it can't tell.
# * Elsewhere (development only): no check; loopback alone decides.
#
# The verdict is cached per connection (keep-alive requests ask only once). The machines
# relay (architect/cluster.py) asks the same question (connection_is_same_user).

_owner_cache: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_owner_log_times: dict[str, float] = {}
_BUSY = -1  # the connection table kept changing while we read it

_AF_INET, _AF_INET6 = 2, 23  # Windows values
_TCP_TABLE_OWNER_PID_CONNECTIONS = 4
_ERROR_INSUFFICIENT_BUFFER = 122
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1  # TOKEN_INFORMATION_CLASS.TokenUser
# MIB_TCPROW_OWNER_PID: dwState, dwLocalAddr, dwLocalPort, dwRemoteAddr, dwRemotePort, dwOwningPid.
# Addresses are in network byte order; a port is the first 2 bytes of its DWORD, big-endian.
_ROW4 = struct.Struct("<I4s2s2x4s2s2xI")  # 24 bytes
# MIB_TCP6ROW_OWNER_PID: ucLocalAddr[16], dwLocalScopeId, dwLocalPort, ucRemoteAddr[16],
# dwRemoteScopeId, dwRemotePort, dwState, dwOwningPid.
_ROW6 = struct.Struct("<16sI2s2x16sI2s2xII")  # 56 bytes


def _log_throttled(key: str, level: int, msg: str, *args: Any, exc_info: bool = False) -> None:
    """Log at most once a minute per ``key`` (a busy attacker can't flood the log)."""
    now = time.monotonic()
    if now - _owner_log_times.get(key, -math.inf) >= 60:
        _owner_log_times[key] = now
        log.log(level, msg, *args, exc_info=exc_info)


def _endpoints(request: web.BaseRequest) -> Optional[tuple[Any, int, Any, int]]:
    """(client address, client port, our address, our port) of the connection."""
    return _transport_endpoints(request.transport)


def _transport_endpoints(transport: Any) -> Optional[tuple[Any, int, Any, int]]:
    if transport is None:
        return None
    peer = transport.get_extra_info("peername")
    sock = transport.get_extra_info("sockname")
    if not (isinstance(peer, (tuple, list)) and len(peer) >= 2 and isinstance(sock, (tuple, list))
            and len(sock) >= 2 and isinstance(peer[1], int) and isinstance(sock[1], int)):
        return None
    peer_ip, our_ip = _ip(str(peer[0]).split("%")[0]), _ip(str(sock[0]).split("%")[0])
    if peer_ip is None or our_ip is None:
        return None
    return peer_ip, peer[1], our_ip, sock[1]


def _mapped(addr: Any) -> ipaddress.IPv6Address:
    return ipaddress.IPv6Address(f"::ffff:{addr}")


def find_pid_in_tcp_table(raw: bytes, ipv6: bool, client: bytes, client_port: int, server: bytes,
                          server_port: int) -> Optional[int]:
    """The owning process id of the connection whose local end is ``client``:
    ``client_port`` and remote end ``server``:``server_port``, from a
    GetExtendedTcpTable(TCP_TABLE_OWNER_PID_*) buffer; None if it isn't there."""
    row = _ROW6 if ipv6 else _ROW4
    if len(raw) < 4:
        return None
    count = min(struct.unpack_from("<I", raw, 0)[0], (len(raw) - 4) // row.size)
    cport, sport = client_port.to_bytes(2, "big"), server_port.to_bytes(2, "big")
    for i in range(count):
        fields = row.unpack_from(raw, 4 + i * row.size)
        if ipv6:
            laddr, _lscope, lport, raddr, _rscope, rport, _state, pid = fields
        else:
            _state, laddr, lport, raddr, rport, pid = fields
        if laddr == client and lport == cport and raddr == server and rport == sport:
            return pid
    return None


class _Win:
    """The few Windows API functions the owner check needs (own DLL objects, so
    the prototypes set here don't affect other modules)."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self.ctypes, self.wintypes = ctypes, wintypes
        iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        self.GetExtendedTcpTable = iphlpapi.GetExtendedTcpTable
        self.GetExtendedTcpTable.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
                                             wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
        self.GetExtendedTcpTable.restype = wintypes.DWORD
        self.OpenProcess = kernel32.OpenProcess
        self.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.OpenProcess.restype = wintypes.HANDLE
        self.CloseHandle = kernel32.CloseHandle
        self.CloseHandle.argtypes = [wintypes.HANDLE]
        self.CloseHandle.restype = wintypes.BOOL
        self.GetCurrentProcess = kernel32.GetCurrentProcess
        self.GetCurrentProcess.argtypes = []
        self.GetCurrentProcess.restype = wintypes.HANDLE
        self.OpenProcessToken = advapi32.OpenProcessToken
        self.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        self.OpenProcessToken.restype = wintypes.BOOL
        self.GetTokenInformation = advapi32.GetTokenInformation
        self.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                             ctypes.POINTER(wintypes.DWORD)]
        self.GetTokenInformation.restype = wintypes.BOOL
        self.IsValidSid = advapi32.IsValidSid
        self.IsValidSid.argtypes = [ctypes.c_void_p]
        self.IsValidSid.restype = wintypes.BOOL
        self.GetLengthSid = advapi32.GetLengthSid
        self.GetLengthSid.argtypes = [ctypes.c_void_p]
        self.GetLengthSid.restype = wintypes.DWORD
        self.own_sid = self.process_sid(None)
        if self.own_sid is None:
            raise OSError("could not read Architect's own user SID")

    def tcp_table(self, family: int) -> Optional[bytes]:
        """Raw TCP_TABLE_OWNER_PID_CONNECTIONS table; None if it kept growing.
        Raises OSError for any other failure."""
        ctypes, wintypes = self.ctypes, self.wintypes
        size = wintypes.DWORD(0)
        ret = self.GetExtendedTcpTable(None, ctypes.byref(size), False, family,
                                       _TCP_TABLE_OWNER_PID_CONNECTIONS, 0)
        for _ in range(5):
            if ret not in (0, _ERROR_INSUFFICIENT_BUFFER):
                raise OSError(f"GetExtendedTcpTable failed with error {ret}")
            size = wintypes.DWORD(size.value + 64 * _ROW6.size)  # room for new connections
            buf = ctypes.create_string_buffer(size.value)
            ret = self.GetExtendedTcpTable(buf, ctypes.byref(size), False, family,
                                           _TCP_TABLE_OWNER_PID_CONNECTIONS, 0)
            if ret == 0:
                return buf.raw
        return None

    def process_sid(self, pid: Optional[int]) -> Optional[bytes]:
        """The user SID (bytes) of a process (None: this one); None if it can't
        be read, e.g. the process belongs to another user."""
        ctypes, wintypes = self.ctypes, self.wintypes
        if pid is None:
            proc, own = self.GetCurrentProcess(), True
        else:
            proc, own = self.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid), False
            if not proc:
                return None
        try:
            token = wintypes.HANDLE()
            if not self.OpenProcessToken(proc, _TOKEN_QUERY, ctypes.byref(token)):
                return None
            try:
                needed = wintypes.DWORD(0)
                self.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
                if not needed.value or needed.value > 65536:
                    return None
                buf = ctypes.create_string_buffer(needed.value)
                if not self.GetTokenInformation(token, _TOKEN_USER, buf, needed, ctypes.byref(needed)):
                    return None
                psid = ctypes.c_void_p.from_buffer(buf).value  # TOKEN_USER.User.Sid
                if not psid or not self.IsValidSid(psid):
                    return None
                return ctypes.string_at(psid, self.GetLengthSid(psid))
            finally:
                self.CloseHandle(token)
        finally:
            if not own:
                self.CloseHandle(proc)


_win_api: Optional[_Win] = None


def _windows_same_user(client: Any, client_port: int, server: Any, server_port: int) -> Optional[bool]:
    global _win_api
    if client.version == 4:
        # An IPv4 client normally shows up in the IPv4 table; a dual-stack (IPv6)
        # socket talking IPv4 shows up in the IPv6 one with mapped addresses.
        lookups = [(_AF_INET, False, client, server), (_AF_INET6, True, _mapped(client), _mapped(server))]
    else:
        lookups = [(_AF_INET6, True, client, server)]
    try:
        if _win_api is None:
            _win_api = _Win()
        api = _win_api
        pid: Optional[int] = None
        for i, (family, ipv6, c, s) in enumerate(lookups):
            try:
                raw = api.tcp_table(family)
            except OSError:
                if i == 0:
                    raise  # the main table is unreadable: this system can't tell
                break  # e.g. no IPv6 stack: the connection simply isn't there
            if raw is None:
                pid = _BUSY
                continue
            found = find_pid_in_tcp_table(raw, ipv6, c.packed, client_port, s.packed, server_port)
            if found is not None:
                pid = found
                break
        if pid is None or pid == _BUSY or pid <= 0:
            return False
        if pid == os.getpid():
            return True
        theirs = api.process_sid(pid)  # None when Windows won't let us look (another user's process)
        return theirs is not None and theirs == api.own_sid
    except Exception:  # noqa: BLE001 - ctypes or API trouble: fall back to the loopback rule, loudly
        _log_throttled("win-api", logging.WARNING,
                       "Architect can't check which Windows user a local connection belongs to", exc_info=True)
        return None


def _proc_hex(addr: Any) -> str:
    """An address as /proc/net/tcp{,6} prints it (32-bit words in host order)."""
    packed = addr.packed
    return "".join(f"{w:08X}" for w in struct.unpack(f"={len(packed) // 4}I", packed))


def _linux_same_user(client: Any, client_port: int, server: Any, server_port: int) -> Optional[bool]:
    if client.version == 4:
        lookups = [("/proc/net/tcp", client, server), ("/proc/net/tcp6", _mapped(client), _mapped(server))]
    else:
        lookups = [("/proc/net/tcp6", client, server)]
    readable = False
    for path, c, s in lookups:
        want_local = f"{_proc_hex(c)}:{client_port:04X}"
        want_remote = f"{_proc_hex(s)}:{server_port:04X}"
        try:
            with open(path, encoding="ascii", errors="replace") as f:
                readable = True
                next(f, None)  # header
                for line in f:
                    parts = line.split()
                    if len(parts) > 7 and parts[1] == want_local and parts[2] == want_remote:
                        return parts[7].isdigit() and int(parts[7]) == os.geteuid()
        except OSError:
            continue
    if not readable:
        _log_throttled("proc", logging.WARNING, "Architect can't read /proc/net/tcp to check local connections")
        return None
    return False


# macOS: struct xinpgen, then one item per socket (struct xinpcb_n, xsocket_n, two xsockbuf_n,
# xsockstat_n, xtcpcb_n), then struct xinpgen again (xnu bsd/netinet/in_pcblist.c,
# get_pcblist_n). Every record starts with its length and kind and is padded to 8 bytes. xnu
# declares the records inside "#pragma pack(4)" (netinet/in_pcb.h, sys/socketvar.h), so their
# 8-byte fields sit at 4-byte boundaries; the offsets below follow from that.
_XSO_SOCKET, _XSO_INPCB = 0x001, 0x010
_INP_IPV4, _INP_IPV6 = 0x1, 0x2
_MAC_AF_INET, _MAC_AF_INET6 = 2, 30
_IPPROTO_TCP = 6
# xinpcb_n: inp_fport and inp_lport (network byte order) at 16, inp_vflag at 44, the foreign and
# local addresses (16 bytes each, an IPv4 one in the last 4) at 48 and 64.
_XINPCB_PORTS, _XINPCB_VFLAG, _XINPCB_FADDR, _XINPCB_LADDR, _XINPCB_MIN = 16, 44, 48, 64, 80
# xsocket_n: xso_protocol at 36, xso_family at 40, so_uid at 64.
_XSOCKET_PROTOCOL, _XSOCKET_FAMILY, _XSOCKET_UID, _XSOCKET_MIN = 36, 40, 64, 68


def parse_darwin_pcblist(raw: bytes) -> list[tuple[bytes, int, bytes, int, int]]:
    """Every socket of a ``net.inet.tcp.pcblist_n`` buffer as (local address, local port,
    foreign address, foreign port, owner uid). Addresses are 16 bytes, an IPv4 one written as
    ::ffff:a.b.c.d. A socket whose socket record doesn't say TCP over IPv4 or IPv6 is left out
    (so is everything after a record that doesn't fit the buffer)."""
    out: list[tuple[bytes, int, bytes, int, int]] = []
    if len(raw) < 8:
        return out
    off = struct.unpack_from("=I", raw, 0)[0]  # xinpgen.xig_len
    if not 16 <= off <= 64:
        return out
    pcb: Optional[tuple[bytes, int, bytes, int]] = None
    while off + 8 <= len(raw):
        length, kind = struct.unpack_from("=II", raw, off)
        if length < 8 or off + length > len(raw):
            break
        if kind == _XSO_INPCB and length >= _XINPCB_MIN:
            fport, lport = struct.unpack_from(">HH", raw, off + _XINPCB_PORTS)
            vflag = raw[off + _XINPCB_VFLAG]
            faddr = raw[off + _XINPCB_FADDR:off + _XINPCB_FADDR + 16]
            laddr = raw[off + _XINPCB_LADDR:off + _XINPCB_LADDR + 16]
            if vflag & _INP_IPV4:
                faddr, laddr = bytes(10) + b"\xff\xff" + faddr[12:], bytes(10) + b"\xff\xff" + laddr[12:]
            pcb = (laddr, lport, faddr, fport) if vflag & (_INP_IPV4 | _INP_IPV6) else None
        elif kind == _XSO_SOCKET and length >= _XSOCKET_MIN and pcb is not None:
            protocol, family = struct.unpack_from("=ii", raw, off + _XSOCKET_PROTOCOL)
            uid = struct.unpack_from("=I", raw, off + _XSOCKET_UID)[0]
            if protocol == _IPPROTO_TCP and family in (_MAC_AF_INET, _MAC_AF_INET6):
                out.append((*pcb, uid))
            pcb = None
        off += (length + 7) & ~7
    return out


def _darwin_tcp_pcblist() -> bytes:
    """The kernel's ``net.inet.tcp.pcblist_n`` (what netstat reads); OSError if it won't say."""
    import ctypes
    import ctypes.util

    libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.dylib", use_errno=True)
    fn = libc.sysctlbyname
    fn.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p,
                   ctypes.c_size_t]
    fn.restype = ctypes.c_int
    name = b"net.inet.tcp.pcblist_n"
    for _attempt in range(4):
        size = ctypes.c_size_t(0)
        if fn(name, None, ctypes.byref(size), None, 0) != 0:
            raise OSError(ctypes.get_errno(), "sysctl net.inet.tcp.pcblist_n failed")
        size.value += 64 * 1024  # (connections may come and go in between)
        buf = ctypes.create_string_buffer(size.value)
        if fn(name, buf, ctypes.byref(size), None, 0) == 0:
            return buf.raw[:size.value]
        if ctypes.get_errno() != 12:  # ENOMEM: the list grew past the room left; ask again
            raise OSError(ctypes.get_errno(), "sysctl net.inet.tcp.pcblist_n failed")
    raise OSError(12, "the list of TCP connections kept growing")


def _as16(addr: Any) -> bytes:
    return addr.packed if addr.version == 6 else _mapped(addr).packed


def _macos_same_user(client: Any, client_port: int, server: Any, server_port: int,
                     read: Callable[[], bytes] = _darwin_tcp_pcblist) -> Optional[bool]:
    try:
        raw = read()
    except Exception:  # noqa: BLE001 - ctypes or sysctl trouble: fall back to the loopback rule, loudly
        _log_throttled("mac-api", logging.WARNING,
                       "Architect can't check which macOS user a local connection belongs to", exc_info=True)
        return None
    c, s = _as16(client), _as16(server)
    ours = theirs = None
    for laddr, lport, faddr, fport, uid in parse_darwin_pcblist(raw):
        if (laddr, lport, faddr, fport) == (s, server_port, c, client_port):
            ours = uid
        elif (laddr, lport, faddr, fport) == (c, client_port, s, server_port):
            theirs = uid
    me = os.geteuid()
    if ours != me:  # our own end must be there, as ours: else this list isn't what we think it is
        _log_throttled("mac-layout", logging.WARNING,
                       "Architect can't read this macOS's list of connections; local connections aren't "
                       "checked for their user")
        return None
    return theirs == me  # (missing: closed already, or a socket macOS doesn't show this user)


def _same_user_peer(client: Any, client_port: int, server: Any, server_port: int) -> Optional[bool]:
    """True/False: the client end of this TCP connection belongs to a program of
    Architect's own OS user or not. None: this system can't tell."""
    if sys.platform == "win32":
        return _windows_same_user(client, client_port, server, server_port)
    if sys.platform.startswith("linux"):
        return _linux_same_user(client, client_port, server, server_port)
    if sys.platform == "darwin":
        return _macos_same_user(client, client_port, server, server_port)
    return None


def connection_is_same_user(transport: Any) -> Optional[bool]:
    """``_same_user_peer`` for the connection of an asyncio ``transport``: True when the program
    at the other end runs as Architect's own OS user, False when it doesn't (or the transport
    has no addresses), None where this system can't tell. Blocking (reads the system's list of
    connections): call it in a worker thread."""
    ends = _transport_endpoints(transport)
    return False if ends is None else _same_user_peer(*ends)


def peer_is_owner(request: web.BaseRequest) -> bool:
    """True when the program at the other end of this (loopback) connection runs
    as the same OS user as Architect. Where the system can't tell, loopback alone
    decides (and a warning is logged once a minute)."""
    transport = request.transport
    if transport is None:
        return False
    try:
        cached = _owner_cache.get(transport)
    except TypeError:  # not weak-referenceable: no caching
        cached = None
    if cached is not None:
        return cached
    ends = _endpoints(request)
    if ends is None:
        verdict = False
    else:
        same = _same_user_peer(*ends)
        verdict = True if same is None else same
        if same is False:
            _log_throttled("other-user", logging.INFO,
                           "A program of another user or a service on this PC connected to Architect; "
                           "it isn't trusted as this PC and must pair first.")
    try:
        _owner_cache[transport] = verdict
    except TypeError:
        pass
    return verdict


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AuthResult:
    """How a request is authenticated.

    kind: "local" (this PC, trusted), "cookie", "bearer", or None.
    from_pc: the request comes from this PC per the local-trust rules (same
    OS user as Architect, loopback, local Host, no proxy headers), whether or not
    local trust is switched on.
    api_only: the device is an API key (kind "api"): only ``/v1`` may be used."""

    kind: Optional[str]
    device_id: Optional[str]
    from_pc: bool
    api_only: bool = False

    @property
    def ok(self) -> bool:
        return self.kind is not None


# Where the middlewares keep the AuthResult of a request.
AUTH_RESULT: Any = web.RequestKey("architect_auth", AuthResult) if hasattr(web, "RequestKey") else "architect_auth"


class Auth:
    """Authentication and pairing for the gateway (shared by the main and the
    classic app)."""

    def __init__(self, devices_path: Path, *, require_login: Optional[Callable[[], bool]] = None,
                 clock: Callable[[], float] = time.time):
        self.clock = clock
        self.devices = DeviceStore(devices_path, clock=clock)
        self.codes = PairingCodes(clock)
        self.devices.on_revoke.append(self.codes.drop_minted_by)
        self.ip_failures = RateLimiter(FAIL_LIMIT_PER_IP, FAIL_WINDOW_SECONDS, clock, RATE_LIMIT_MAX_KEYS)
        self.all_failures = RateLimiter(FAIL_LIMIT_TOTAL, FAIL_WINDOW_SECONDS, clock, 1)
        self._require_login = require_login or (lambda: False)
        self._tasks: set[asyncio.Task] = set()
        # Called (on the event loop) with the new Device after every successful
        # pairing, e.g. so the tray can tell the person at the PC.
        self.on_paired: Optional[Callable[[Device], None]] = None

    # -- local trust -------------------------------------------------------

    def login_required_on_pc(self) -> bool:
        """Settings → "Require pairing on this PC too". Fails closed if unreadable."""
        try:
            return bool(self._require_login())
        except Exception:
            log.exception("Could not read the requireLoginOnPC setting; not trusting this PC")
            return True

    @staticmethod
    def looks_local(request: web.BaseRequest) -> bool:
        """The address rules of local trust: a loopback peer, a Host of
        ``127.0.0.1:<port>``, ``localhost:<port>`` or ``[::1]:<port>`` (the
        port the connection arrived on), and no proxy/forwarding headers at all."""
        if not is_loopback(request.remote):
            return False
        if any(name in request.headers for name in PROXY_HEADERS):
            return False
        host = single_header(request, "Host")
        port = arrival_port(request)
        if host is None or port is None:
            return False
        return host.lower() in (f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}")

    @staticmethod
    def is_local_request(request: web.BaseRequest) -> bool:
        """True only when ``looks_local`` holds and the program that opened the
        connection runs as the same OS user as Architect (``peer_is_owner``):
        other accounts and services on the PC share loopback but aren't "this PC"."""
        return Auth.looks_local(request) and peer_is_owner(request)

    @staticmethod
    def check_host(request: web.BaseRequest) -> None:
        """Refuse (403) a loopback connection whose Host names our own port under
        another name, e.g. ``evil.example:8686``: a web page that pointed its
        own domain at 127.0.0.1 (DNS rebinding). tailscale serve keeps its
        ``.ts.net`` Host without our port, so it is never affected."""
        if not is_loopback(request.remote):
            return
        host = single_header(request, "Host")
        port = arrival_port(request)
        if host is None or port is None:
            return
        name, host_port = _split_host(host)
        if host_port == port and name not in LOCAL_HOST_NAMES:
            raise UserError(f"That address isn't allowed. On this PC, open Architect at "
                            f"http://127.0.0.1:{port}/ instead.", 403)

    @staticmethod
    def from_own_reader(request: web.BaseRequest) -> bool:
        """True when the request names itself as Architect's own page reader (its User-Agent holds
        ``ArchitectLocalAI/``, as every request of the web tools does). The reader runs on this PC
        as the owner, so a page read that reached Architect's own ports would otherwise be trusted
        like the owner's browser."""
        return any(FETCH_UA_MARK.lower() in value.lower() for value in request.headers.getall("User-Agent", []))

    @staticmethod
    def check_not_own_reader(request: web.BaseRequest) -> None:
        """Refuse (403) Architect's own page reader on every route. The network guard
        (architect.netguard) already keeps it away from this PC; this is the second lock."""
        if Auth.from_own_reader(request):
            raise UserError(MSG_OWN_READER, 403)

    @staticmethod
    def client_ip(request: web.BaseRequest) -> str:
        """The client's IP for rate limits and the devices list. Behind
        tailscale serve (a loopback peer with X-Forwarded-Host and
        X-Forwarded-Proto, which it always sets) it is the last X-Forwarded-For
        entry, which the proxy itself appended; otherwise the peer address."""
        remote = request.remote or ""
        if is_loopback(remote) and "X-Forwarded-Host" in request.headers \
                and "X-Forwarded-Proto" in request.headers:
            xff = request.headers.getall("X-Forwarded-For", [])
            if xff:
                addr = _ip(xff[-1].split(",")[-1].strip())
                if addr is not None:
                    return str(addr)
        addr = _ip(remote)
        return str(addr) if addr is not None else (remote[:64] or "unknown")

    # -- authentication ----------------------------------------------------

    @staticmethod
    def bearer_token(request: web.BaseRequest) -> Optional[str]:
        value = request.headers.get("Authorization")
        if not value:
            return None
        scheme, _, token = value.strip().partition(" ")
        if scheme.lower() != "bearer":
            return None
        token = token.strip()
        return token or None

    def _device_for(self, token: object, from_pc: bool) -> Optional[str]:
        """The device a token belongs to, or None. The token of a browser on
        this PC (``localOnly``) is no token at all from anywhere else."""
        dev = self.devices.find_by_token(token)
        if dev is not None and not from_pc and self.devices.local_only(dev):
            _log_throttled("local-only", logging.WARNING,
                           "The sign-in of a browser on this PC was used from another device or by another "
                           "user of this PC. Architect refused it. If that wasn't you, remove that browser "
                           "in Settings → Connect iPhone and pair it again.")
            return None
        return dev

    def authenticate(self, request: web.BaseRequest) -> AuthResult:
        """Bearer token, then the ``architect_token`` cookie, then local trust.
        Never raises: malformed credentials count as no credentials.

        A browser sends its cookie for 127.0.0.1 to every port on this PC, so a
        web server run by another account here can read the cookie of the PC's
        own browser. That token is therefore tied to this PC (``localOnly``):
        as a cookie or as a Bearer token it only counts when ``from_pc`` holds,
        which a remote device or another account can't achieve. A browser
        paired on this PC before that rule existed is tied to the PC the first
        time its cookie arrives from the PC (a cookie that does was stored for
        127.0.0.1 or localhost, so it lives in a browser here)."""
        if self.from_own_reader(request):
            return AuthResult(None, None, False)  # never local, never signed in (see check_not_own_reader)
        try:
            from_pc = self.is_local_request(request)
        except Exception:  # pragma: no cover - defensive: fail closed
            log.exception("Checking whether a request came from this PC failed")
            from_pc = False
        token = self.bearer_token(request)
        if token is not None:
            dev = self._device_for(token, from_pc)
            if dev is not None:
                return AuthResult("bearer", dev, from_pc, self.devices.kind(dev) == "api")
        try:
            cookie = request.cookies.get(COOKIE_NAME)
        except Exception:  # a cookie header aiohttp can't parse is no cookie
            cookie = None
        if cookie:
            dev = self._device_for(cookie, from_pc)
            if dev is not None:
                if from_pc and self.devices.kind(dev) == "browser":
                    self.devices.keep_on_this_pc(dev)
                return AuthResult("cookie", dev, from_pc, self.devices.kind(dev) == "api")
        if from_pc and not self.login_required_on_pc():
            return AuthResult("local", None, True)
        return AuthResult(None, None, from_pc)

    def still_valid(self, result: AuthResult) -> bool:
        """For long-lived streams: is the device still paired / local trust still on?"""
        if result.kind == "local":
            return not self.login_required_on_pc()
        if result.device_id is not None:
            if not result.from_pc and self.devices.local_only(result.device_id):
                return False  # tied to this PC since the stream began
            return result.device_id in self.devices
        return False

    # -- CSRF --------------------------------------------------------------

    @staticmethod
    def origin_matches(request: web.BaseRequest) -> Optional[bool]:
        """None when there is no Origin header; else whether it equals the
        request's own origin."""
        origins = request.headers.getall("Origin", [])
        if not origins:
            return None
        if len(origins) != 1:
            return False
        mine = request_origin(request)
        theirs = normalize_origin(origins[0])
        if mine is None or theirs is None or not mine.isascii() or not theirs.isascii():
            return False  # (compare_digest refuses non-ASCII text)
        return compare_digest(mine, theirs)

    def check_csrf(self, request: web.BaseRequest, result: AuthResult, *, require_json: bool = True,
                   allow_no_origin: bool = False, ui_paths: Collection[str] = ()) -> None:
        """Requests authenticated by a cookie or local trust: a foreign Origin is
        always refused, and so is anything a browser marks as started by another
        site (``Sec-Fetch-Site``; even a GET such as an ``<img>``, except a
        top-level link to one of ``ui_paths``). Unsafe methods must carry our
        own Origin and (when ``require_json``) a JSON content type. Bearer
        requests are not CSRF-able and pass.

        ``allow_no_origin`` (used for ``/v1/*`` from this PC): programs on the
        PC, such as other chat apps using the OpenAI API, send no Origin.
        Browsers always send one on unsafe requests, and the JSON content type
        (which a cross-site page can't send without a CORS preflight that
        Architect never approves) is still required, so this stays CSRF-safe."""
        if result.kind not in ("cookie", "local"):
            return
        if is_cross_site(request, ui_paths):
            raise UserError(MSG_CSRF, 403)
        same = self.origin_matches(request)
        unsafe = request.method not in SAFE_METHODS
        missing_ok = allow_no_origin and result.kind == "local"
        if same is False or (same is None and unsafe and not missing_ok):
            raise UserError(MSG_CSRF, 403)
        if unsafe and require_json and not is_json_request(request):
            raise UserError(MSG_NEED_JSON, 415)

    # -- pairing -----------------------------------------------------------

    def new_pair_code(self, *, api_only: bool = False, minted_by: Optional[str] = None) -> tuple[str, float]:
        """(``"ABCD-EFGH"``, expiry Unix time). ``api_only``: the code pairs an
        API key (kind "api", ``/v1`` only). ``minted_by``: the device asking
        (its codes are cancelled if it is revoked). Raises a 503 UserError
        while the device list is read-only (the code couldn't be used)."""
        self.devices.check_writable()
        return self.codes.new(api_only=api_only, minted_by=minted_by)

    def check_pair_rate(self, ip: str) -> None:
        """Raise 429 when this IP failed too often. (Failures from everyone
        together never block pairing: they cancel the open codes instead.)"""
        wait = self.ip_failures.retry_after(ip)
        if wait > 0:
            raise RateLimited(wait)

    def _pair_failed(self, ip: str) -> None:
        self.ip_failures.hit(ip)
        if self.ip_failures.count(ip) == 1:
            log.info("Wrong pairing code from %s", ip)
        self.all_failures.hit("*")
        if self.all_failures.retry_after("*") > 0:
            # Someone is guessing from many addresses: end the guessing against
            # the open codes. The next code made on the PC works normally.
            cancelled = self.codes.clear()
            self.all_failures.reset("*")
            log.warning("%d wrong pairing codes were tried within %d minutes; Architect cancelled %d open "
                        "pairing code(s). Make a new code on the PC to pair a device.",
                        FAIL_LIMIT_TOTAL, round(FAIL_WINDOW_SECONDS / 60), cancelled)

    async def pair(self, code: object, name: object, kind: str, ip: str, *,
                   from_pc: bool = False) -> tuple[str, Device]:
        """Redeem a pairing code and create a device. Returns (token, device).
        A code made for API keys always makes an ``"api"`` device, whatever
        ``kind`` the client asked for. ``from_pc``: the request came from this
        PC (``AuthResult.from_pc``); a browser paired that way gets a token that
        only works from this PC (see ``authenticate``). Raises 429 when
        rate-limited, 400 for a wrong/expired code, 503 while the device list
        is read-only (before the code is used up)."""
        self.check_pair_rate(ip)
        if kind not in DEVICE_KINDS:
            raise UserError("Unknown device kind.", 400)
        self.devices.check_writable()
        if len(self.devices) >= MAX_DEVICES:
            raise UserError(MSG_TOO_MANY_DEVICES, 409)
        match = self.codes.redeem(code)
        if match is None:
            self._pair_failed(ip)
            raise UserError(MSG_BAD_CODE, 400)
        if match.api_only:
            kind = "api"
        token, device = await self.devices.add(clean_device_name(name, kind), kind, ip,
                                               local_only=from_pc and kind == "browser")
        log.info("Paired a new device (%s, %s) from %s", device["kind"], for_log(device["name"]), ip)
        if self.on_paired is not None:
            try:
                self.on_paired(dict(device))  # type: ignore[arg-type]
            except Exception:
                log.exception("The new-device notification failed")
        return token, device

    # -- cookies -----------------------------------------------------------

    @staticmethod
    def set_token_cookie(response: web.StreamResponse, request: web.BaseRequest, token: str) -> None:
        response.set_cookie(COOKIE_NAME, token, max_age=COOKIE_MAX_AGE, path="/", httponly=True,
                            samesite="Strict", secure=is_https(request) or None)

    @staticmethod
    def clear_token_cookie(response: web.StreamResponse, request: web.BaseRequest) -> None:
        response.set_cookie(COOKIE_NAME, "", max_age=0, expires="Thu, 01 Jan 1970 00:00:00 GMT", path="/",
                            httponly=True, samesite="Strict", secure=is_https(request) or None)

    # -- lastSeen ----------------------------------------------------------

    def touch(self, result: AuthResult, request: web.BaseRequest) -> None:
        """Record lastSeen/lastIp for device-authenticated requests (throttled;
        disk writes at most every few minutes, in the background)."""
        if result.device_id is None:
            return
        if self.devices.touch(result.device_id, self.client_ip(request)):
            self._spawn(self.devices.flush())

    def _spawn(self, coro: Any) -> None:
        if len(self._tasks) >= 4:  # a flush is already queued; it will save the latest state
            coro.close()
            return
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.warning("Could not save devices.json: %s", task.exception())

    async def close(self) -> None:
        """Finish background writes and save pending lastSeen changes."""
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        try:
            await self.devices.flush()
        except OSError as exc:
            log.warning("Could not save devices.json: %s", exc)


# ---------------------------------------------------------------------------
# HTTP helpers shared by server.py and proxy.py
# ---------------------------------------------------------------------------


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def json_response(data: Any, status: int = 200, headers: Optional[dict[str, str]] = None) -> web.Response:
    """JSON response (UTF-8, compact)."""
    return web.json_response(data, status=status, headers=headers, dumps=_dumps)


def json_error(status: int, message: str, headers: Optional[dict[str, str]] = None) -> web.Response:
    """``{"error": message}`` with the given status."""
    return json_response({"error": message}, status=status, headers=headers)


_HTTP_MESSAGES = {
    400: "That request couldn't be understood.",
    401: MSG_PAIRING_REQUIRED,
    403: "That isn't allowed.",
    404: "Not found.",
    405: "That action isn't supported here.",
    408: "The request took too long.",
    413: MSG_TOO_LARGE,
    415: MSG_NEED_JSON,
    429: MSG_RATE_LIMITED,
}


@web.middleware
async def error_middleware(request: web.Request, handler: Callable) -> web.StreamResponse:
    """Map errors to ``{"error": "..."}`` JSON: UserError -> its status and
    message; aiohttp HTTP errors -> a plain message; anything else -> 500 with
    a generic message (the details go to the log only)."""
    try:
        return await handler(request)
    except web.HTTPException as exc:
        if exc.status < 400:
            raise
        keep = {k: v for k, v in exc.headers.items() if k.lower() in ("allow", "retry-after")}
        return json_error(exc.status, _HTTP_MESSAGES.get(exc.status, exc.reason or "Request failed."), keep)
    except UserError as exc:
        status = exc.status if isinstance(exc.status, int) and 400 <= exc.status <= 599 else 400
        return json_error(status, str(exc.message or GENERIC_ERROR), getattr(exc, "headers", None))
    except asyncio.CancelledError:
        raise
    except ConnectionError:
        raise  # the client went away; nothing to send
    except Exception:
        log.exception("Unexpected error handling %s %s", for_log(request.method, 20), for_log(request.path))
        return json_error(500, GENERIC_ERROR)


def add_security_headers(response: web.StreamResponse, *, csp: bool = True) -> None:
    """Strict CSP (optional), no framing, no sniffing, no referrers."""
    for name, value in SECURITY_HEADERS.items():
        response.headers[name] = value
    if csp:
        response.headers["Content-Security-Policy"] = CSP
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["Server"] = "Architect"


async def read_body(request: web.BaseRequest, limit: int) -> bytes:
    """Read the request body, refusing (413) anything over ``limit`` bytes
    without buffering more than that."""
    length = request.content_length
    if length is not None and length > limit:
        raise UserError(MSG_TOO_LARGE, 413)
    data = bytearray()
    while True:
        chunk = await request.content.readany()
        if not chunk:
            break
        data += chunk
        if len(data) > limit:
            raise UserError(MSG_TOO_LARGE, 413)
    return bytes(data)


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not allowed")


def parse_json(data: bytes) -> Any:
    """Strict JSON (no NaN/Infinity). Raises a 400 UserError on bad input."""
    try:
        return json.loads(data.decode("utf-8-sig"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise UserError(MSG_BAD_JSON, 400) from exc


async def read_json_object(request: web.BaseRequest, limit: int) -> dict[str, Any]:
    """Body as a JSON object; an empty body is ``{}``. A non-empty body must be
    sent as application/json (415 otherwise)."""
    data = await read_body(request, limit)
    if not data.strip():
        return {}
    if not is_json_request(request):
        raise UserError(MSG_NEED_JSON, 415)
    # Big bodies (images) are parsed in a worker thread to keep the event loop responsive.
    value = await asyncio.to_thread(parse_json, data) if len(data) > LARGE_JSON else parse_json(data)
    if not isinstance(value, dict):
        raise UserError(MSG_NOT_OBJECT, 400)
    return value
