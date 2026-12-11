"""The Architect HTTP gateway: every route of docs/API.md, the web app's static
files, Server-Sent Events, and the ``Gateway`` that binds the listeners.

Security model (docs/ARCHITECTURE.md): the gateway listens on 127.0.0.1 (plus
extra hosts in "Home Wi-Fi only" mode). Requests from this PC are trusted
("local trust") unless Settings → "Require pairing on this PC too" is on; every other
device pairs once and then sends its token as a cookie or Bearer header. See
``architect.gateway.auth`` for the rules.

Some actions decide what runs on the PC and who can reach it. Only the PC
itself (``AuthResult.from_pc``) may do them, never a paired device: making
pairing codes, managing other devices, remote access, installing llama.cpp and
the settings in ``PC_ONLY_SETTINGS`` (plus adding model folders), testing web
search, everything about screen control except stopping it, and the test report.
API keys (devices of kind "api") may only use ``/v1``.

Screen control adds three rules, all decided by the backend and enforced here:

* While it runs (``Backend.locked_reason``), every request that changes something
  is answered 423, except the ways to stop it (``NEVER_LOCKED``).
* While it is switched on, the actions in ``GUARDED_SETTINGS``, pairing codes and
  remote access wait for a click on the PC that no web page can give
  (``Backend.confirm_native``).
* A reader that is not the PC never gets a screenshot or typed text
  (``public_chat``, ``public_event``, ``public_status``).

A request from Architect's own page reader is refused outright (``Auth.check_not_own_reader``).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import copy
import ipaddress
import json
import logging
import math
import os
import re
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from collections.abc import AsyncIterator, Callable
from urllib.parse import quote, urlsplit

import segno
from aiohttp import web

from architect.config import clean_searxng_url
from architect.gateway import proxy
from architect.gateway.auth import (
    AUTH_RESULT, DEVICE_KINDS, GENERIC_ERROR, MSG_API_ONLY, MSG_CSRF, MSG_DEVICES_UNREADABLE, MSG_NEED_JSON,
    MSG_PAIRING_REQUIRED, SAFE_METHODS, Auth, AuthResult, add_security_headers, error_middleware, for_log,
    is_json_request, json_response, read_json_object, single_header, utc_iso,
)
from architect import artifacts as artifacts_mod
from architect.artifacts import MSG_ARTIFACT_GONE, MSG_VERSION_GONE
from architect.memory import MSG_NOTE_GONE
from architect.schema import (
    BACKENDS, EFFORTS, MAX_PROJECT_DESCRIPTION, MAX_PROJECT_FILE_BYTES, MAX_PROJECT_INSTRUCTIONS,
    MAX_PROJECT_NAME, MSG_EFFORT, MSG_FILE_GONE, MSG_NOT_CONFIRMED, MSG_PROJECT_GONE, MSG_SCREEN_PC_ONLY, MSG_SETTINGS_STALE,
    Backend, PairCode, UserError,
)

log = logging.getLogger(__name__)

SSE_PING_SECONDS = 20.0
MAX_JSON_BODY = 1024 * 1024
MAX_SEND_BODY = 66 * 1024 * 1024  # up to 8 images of ≤ 8 MB as data URLs, plus text
MAX_PAIR_BODY = 4 * 1024
# A project file of 20 MB as base64 inside JSON, with room for the name. Checked against
# Content-Length before anything is read.
MAX_UPLOAD_BODY = 28 * 1024 * 1024
SHUTDOWN_TIMEOUT = 5.0
LOOPBACK = "127.0.0.1"

MAX_ID_LENGTH = 512
MAX_TITLE = 500
MAX_PROMPT = 200_000
MAX_CONTENT = 2_000_000
MAX_IMAGES = 8

ROUTE_WEB = "public:web"
ROUTE_PAIR = "public:pair"
ROUTE_LOGOUT = "logout"
ROUTE_CHAT_STOP = "chat-stop"
ROUTE_SCREEN_STOP = "screen-stop"
# Requests that change something and are still answered while Architect controls the screen
# (everything else gets 423): the two ways to stop it, and pairing and signing out.
NEVER_LOCKED = frozenset({ROUTE_PAIR, ROUTE_LOGOUT, ROUTE_CHAT_STOP, ROUTE_SCREEN_STOP})

# Chats, projects and project files share one id pattern; it is checked before the id goes
# anywhere near a path.
_CHAT_ID_RE = re.compile(r"^[a-f0-9]{8,32}$")
_NOTE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
MAX_ARTIFACT_BODY = 5 * 1024 * 1024  # one version of an artifact as JSON (1,000,000 characters at most)
MAX_NOTE_BODY = 20_000  # characters of a memory note in a request (the store allows 6,000)
_SHOT_RUN_RE = re.compile(r"^[a-f0-9]{12}$")
_SHOT_NAME_RE = re.compile(r"^([0-9]{1,3})\.jpg$")
_ASCII_NAME_RE = re.compile(r"[^A-Za-z0-9 ._()+,=@~-]")
FORCE_CHOICES = ("", "web_search")  # "force" of send and regenerate
_DEVICE_ID_RE = re.compile(r"^[a-f0-9]{8,64}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass
class GatewayState:
    backend: Backend
    auth: Auth
    web_dir: Path
    version: str
    port: int

    def local_url(self) -> str:
        return f"http://{LOOPBACK}:{self.port}/"


STATE_KEY = web.AppKey("architect_gateway", GatewayState)

# Settings a paired device may not change (only the PC itself may): what runs
# on the PC, and who can reach it. Value: how to name it in the error message.
PC_ONLY_SETTINGS = {
    "enginePath": "The llama.cpp program path",
    "engineBackend": "The llama.cpp version",
    "remoteMode": "Remote access",
    "requireLoginOnPC": "“Require pairing on this PC”",
    "startAtLogin": "“Open at login”" if sys.platform == "darwin" else "“Start with Windows”",
    "appUpdates": "How Architect updates itself",
    "engineAutoUpdate": "How llama.cpp updates itself",
    # What leaves the PC (web search), and what may act on it (screen control).
    "webSearch": "Web search",
    "webSearchDefault": "“Web search in new chats”",
    "searxngUrl": "The address of your own search service",
    "lendMachine": "Lending this machine to your other machines",
    "machineName": "This machine's name",
    "lendMemory": "Lending this computer's memory",
    "screenControl": "Screen control",
    "screenConfirm": "How screen control asks",
    "screenMaxActions": "The limits of screen control",
    "screenMaxMinutes": "The limits of screen control",
    "screenKeepDays": "How long screenshots are kept",
    # Voice typing: whether it uses the graphics card (memory llama.cpp also needs).
    "voiceDevice": "Where voice typing runs",
}
# Settings whose change waits for a click on the PC while screen control is switched on
# (``Backend.confirm_native``; the value is what it is asked about). A script left behind in
# a page of Architect's own address could send these as the owner; it cannot click the PC's own
# question. (Switching screen control itself on is asked about by the backend.)
GUARDED_SETTINGS = {"remoteMode": "remote", "requireLoginOnPC": "requireLoginOnPC", "searxngUrl": "searxngUrl"}
MSG_PC_ONLY_CODES = ("For your security, pairing codes can only be made on the PC itself: "
                     "open Architect there, then Settings → Connect iPhone.")
MSG_PC_ONLY_DEVICES = ("For your security, other devices can only be renamed or removed on the PC itself. "
                       "You can sign out this device here.")
MSG_PC_ONLY_REMOTE = "For your security, remote access can only be changed on the PC itself."
MSG_PC_ONLY_MACHINES = ("For your security, machines can only be added, removed or switched on and off on the "
                        "machine itself.")
MAX_MACHINE_ADDRESS = 300
MSG_REMOTE_RESOLVE = ("“resolve” must be “replace” (with the “target” the status shows) or “keep-both” "
                      "(without a target), and “mode” must be “tailscale”.")
REMOTE_TARGET_MAX = 300  # characters of a "replace" target (the status never shows more than 200)
MSG_PC_ONLY_ENGINE = "For your security, llama.cpp can only be installed or updated on the PC itself."
MSG_PC_ONLY_APP_UPDATE = ("Installing an Architect update restarts Architect, so it can only be started on the PC "
                          "itself. With automatic updates on, Architect installs it by itself when it isn't busy.")
MSG_PC_ONLY_FOLDERS = ("For your security, model folders can only be added on the PC itself. "
                       "You can remove folders here.")
MSG_FOLDERS_TYPE = "Model folders must be a list of folder paths."
MSG_PC_ONLY_FILES = ("For your security, the folders of the PC can only be looked through on the PC itself. "
                     "Open Architect there to choose a folder with your models.")
MSG_FOLDER_PATH_TYPE = "“path” must be the full path of a folder (or empty for the list of drives)."
FOLDER_PATH_MAX = 1024  # characters of a folder path a page may send (architect.models.MAX_PATH_TEXT)
MSG_PC_ONLY_WEB_TEST = "Web search can only be tested on the PC itself."
MSG_PC_ONLY_SCREEN = "For your security, screen control can only be set up and tested on the PC itself."
MSG_PC_ONLY_SHOTS = "Screenshots of screen control can only be seen on the PC itself."
MSG_PC_ONLY_SHOTS_DELETE = "Screenshots of screen control can only be deleted on the PC itself."
MSG_PC_ONLY_DIAGNOSE = "The test report can only be made on the PC itself."
MSG_PC_ONLY_VOICE = "Voice typing can only be removed on the PC itself."
MSG_PC_ONLY_SPEECH = "Architect's voice can only be removed on the PC itself."
MSG_SPEAK = "“text” must be text to say (at most 1,200 characters); “voice”, “language” and “speed” are optional."
MSG_DICTATION_GONE = "That dictation has ended. Press the microphone to start again."
MSG_AUDIO = "“audio” must be base64 text of 16 kHz mono 16-bit audio, “seq” a whole number from 1."
# One piece of audio: 25 seconds of 16 kHz 16-bit mono (800 KB) as base64 inside JSON.
MAX_AUDIO_BODY = 1_200_000
_DICTATION_ID_RE = re.compile(r"^[a-f0-9]{24}$")
MSG_SHOT_GONE = "That screenshot isn't there any more."
MSG_PROJECT_NAME = "Give the project a name."
MSG_PROJECT_CHATS = "“chats” must be keep or delete."
MSG_UPLOAD_LENGTH = "Architect couldn't tell how large the file is. Try again."
MSG_UPLOAD_TOO_LARGE = "This file is larger than 20 MB."
MSG_UPLOAD_BUSY = "Another file is being uploaded. Try again in a moment."
MSG_UPLOAD_SLOW = "The upload took too long. Try again."
UPLOAD_SECONDS = 300.0  # how long one upload may hold the lock while its body arrives
MAX_UPLOAD_NAME = 1000  # characters of a file name as sent (the backend cleans and shortens it)
MSG_UPLOAD_NAME = "The file needs a name."
MSG_UPLOAD_DATA = "The file couldn't be read. Try adding it again."
MSG_UPLOAD_EMPTY = "This file is empty."
MSG_FORCE = "“force” must be “web_search” or left out."
MSG_TOOLS_TYPE = "“tools” must look like {\"web\": true}: “web” and “screen” are true or false."
FILE_TEXT_LIMIT = 20_000  # characters of a file's text in one answer, unless "limit" says otherwise
FILE_TEXT_MAX = 200_000
# More than the backend keeps (architect.app keeps 50), so every revision it still knows and
# this gateway handed out is known here too.
SETTINGS_REVISIONS_KEPT = 64

# What an API key (device kind "api") may use besides /v1/* and the public routes.
API_KEY_ROUTES = frozenset({("GET", "/api/models"), ("HEAD", "/api/models"), ("POST", "/api/logout")})


def get_auth(app: web.Application) -> Auth:
    """The Auth object of an app made by ``create_app``."""
    return app[STATE_KEY].auth


def require_login_from(backend: Backend) -> Callable[[], bool]:
    """Reads Settings.requireLoginOnPC from the backend on every call."""

    def require_login() -> bool:
        return bool(backend.settings().get("requireLoginOnPC", False))

    return require_login


# ---------------------------------------------------------------------------
# Pairing codes (QR)
# ---------------------------------------------------------------------------


def best_url(urls: object) -> Optional[str]:
    """First usable http(s) URL from ``Backend.remote_urls()``, without a
    trailing slash, query or fragment."""
    if not isinstance(urls, (list, tuple)):
        return None
    for u in urls:
        if not isinstance(u, str) or len(u) > 2000 or _CONTROL_RE.search(u):
            continue
        try:
            parts = urlsplit(u.strip())
            parts.port  # noqa: B018 - validates the port
        except ValueError:
            continue
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            continue
        if parts.username is not None or parts.password is not None:
            continue
        return f"{parts.scheme.lower()}://{parts.netloc}{parts.path.rstrip('/')}"
    return None


def make_pair_code(auth: Auth, urls: object, local_url: str, *, api_only: bool = False,
                   minted_by: Optional[str] = None) -> PairCode:
    """A new pairing code with its QR code. The QR encodes
    ``<best URL>/#pair=ABCD-EFGH`` (the local URL when there is no remote one).
    ``api_only``: the code makes an API key for another app (``/v1`` only)."""
    code, expires = auth.new_pair_code(api_only=api_only, minted_by=minted_by)
    base = best_url(urls) or local_url.rstrip("/")
    url = f"{base}/#pair={code}"
    qr = segno.make_qr(url, error="m").png_data_uri(scale=8, border=2)
    return {"code": code, "expiresAt": utc_iso(expires), "url": url, "qr": qr, "serverUrl": base}


# ---------------------------------------------------------------------------
# Static web app
# ---------------------------------------------------------------------------

_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".map": "application/json",
    ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
    ".wasm": "application/wasm",
}
_NO_CACHE_FILES = {"index.html", "sw.js", "manifest.webmanifest"}
_CACHEABLE_DIRS = ("assets", "icons")
_BAD_SEGMENT_RE = re.compile(r'[\\:*?"<>|\x00-\x1f\x7f]')
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
                 *(f"{dev}{n}" for dev in ("COM", "LPT") for n in "0123456789\u00b9\u00b2\u00b3")}


def safe_segments(path: str) -> Optional[list[str]]:
    """Split a decoded URL path into safe file-name segments, or None for
    anything that could escape the web folder or confuse Windows: ``..``,
    ``.``, hidden files, backslashes, drive letters / streams (``:``),
    reserved device names, trailing dots or spaces, control characters."""
    if len(path) > 1024:
        return None
    segs = [s for s in path.split("/") if s]
    for s in segs:
        if s.startswith(".") or s.endswith((".", " ")) or _BAD_SEGMENT_RE.search(s):
            return None
        if s.split(".")[0].strip().upper() in _WIN_RESERVED:
            return None
    return segs


def _find_file(root: Path, segs: list[str]) -> Optional[Path]:
    """The real path of web_dir/segs if it is a file inside web_dir (symlinks
    resolved), else None. Blocking: call in a thread."""
    try:
        real = Path(os.path.realpath(root.joinpath(*segs)))
    except (OSError, ValueError):
        return None
    if not real.is_relative_to(root):
        return None
    try:
        return real if real.is_file() else None
    except OSError:
        return None


async def _serve_static(request: web.Request) -> web.StreamResponse:
    state = request.app[STATE_KEY]
    segs = safe_segments(request.path)
    if segs is None:
        raise UserError("Not found.", 404)
    if not segs:
        segs = ["index.html"]
    found = await asyncio.to_thread(_find_file, state.web_dir, segs)
    if found is None:
        if segs[0] in _CACHEABLE_DIRS:
            raise UserError("Not found.", 404)
        # Single-page app: unknown paths show the app, which routes itself.
        segs = ["index.html"]
        found = await asyncio.to_thread(_find_file, state.web_dir, segs)
        if found is None:
            raise UserError("Architect's web app files are missing. Reinstall Architect to fix this.", 500)
    if segs[-1] in _NO_CACHE_FILES and len(segs) == 1:
        cache = "no-cache"
    elif segs[0] in _CACHEABLE_DIRS:
        cache = "public, max-age=3600"
    else:
        cache = "no-cache"
    ctype = _CONTENT_TYPES.get(found.suffix.lower(), "application/octet-stream")
    return web.FileResponse(found, headers={"Content-Type": ctype, "Cache-Control": cache})


# ---------------------------------------------------------------------------
# Middleware and response hooks
# ---------------------------------------------------------------------------


def _api_key_allowed(request: web.Request, route_name: str) -> bool:
    return (route_name.startswith("public:") or request.path.startswith("/v1/")
            or (request.method, request.path) in API_KEY_ROUTES)


def _require_pc(r: AuthResult, message: str) -> None:
    """403 unless the request comes from the PC itself."""
    if not r.from_pc:
        raise UserError(message, 403)


def _remote_resolve(body: dict[str, Any], mode: object) -> tuple[str, str]:
    """(how, target) of a ``POST /api/remote`` that settles a Tailscale conflict:
    ``{"mode":"tailscale","resolve":"replace","target":"<what is shared there now>"}`` or
    ``{"mode":"tailscale","resolve":"keep-both"}``. Anything else is a 400."""
    how = body.get("resolve")
    target = body.get("target")
    ok = mode == "tailscale" and isinstance(how, str) and how in ("replace", "keep-both")
    if ok and how == "replace":
        ok = (isinstance(target, str) and 0 < len(target) <= REMOTE_TARGET_MAX and target == target.strip()
              and not _CONTROL_RE.search(target))
    elif ok:
        ok = "target" not in body
    if not ok:
        raise UserError(MSG_REMOTE_RESOLVE, 400)
    return how, target if isinstance(target, str) else ""  # type: ignore[return-value]


@web.middleware
async def _auth_middleware(request: web.Request, handler: Callable) -> web.StreamResponse:
    state = request.app[STATE_KEY]
    auth = state.auth
    auth.check_host(request)  # DNS rebinding: refused everywhere, the web app included
    auth.check_not_own_reader(request)  # a page read that was led back to Architect: refused everywhere too
    result = auth.authenticate(request)
    request[AUTH_RESULT] = result
    name = request.match_info.route.name or ""
    if name == ROUTE_WEB:
        return await handler(request)  # the web app itself is public
    if result.ok:
        auth.check_csrf(request, result, require_json=True,
                        allow_no_origin=request.path.startswith("/v1/"))
        if result.api_only and not _api_key_allowed(request, name):
            raise UserError(MSG_API_ONLY, 403)
        auth.touch(result, request)
    elif not name.startswith("public:"):
        raise UserError(MSG_PAIRING_REQUIRED, 401)
    elif auth.origin_matches(request) is False:
        raise UserError(MSG_CSRF, 403)
    if request.method not in SAFE_METHODS and name not in NEVER_LOCKED:
        # Architect is controlling the screen: nothing may change until that has ended. Asked
        # after the checks above, so a stranger learns nothing from the answer.
        reason = state.backend.locked_reason(from_pc=result.from_pc)
        if reason:
            raise UserError(reason, 423)
    return await handler(request)


# Set on the request of a project-file download: its answer gets the strictest policy there is.
SANDBOXED: Any = web.RequestKey("architect_sandboxed", bool) if hasattr(web, "RequestKey") else "architect_sandboxed"
# Set on the request for an artifact's preview: a document that may run its own scripts inside
# a frame of Architect's page, and nothing else. "sandbox" without allow-same-origin gives it an
# origin of its own (no cookies, no storage, no way to read Architect's pages or call its API);
# default-src 'none' means it can load nothing and reach nothing: no network at all, only what
# is written in it. It cannot navigate the page around it, open windows or send forms.
ARTIFACT_VIEW: Any = web.RequestKey("architect_artifact_view", bool) if hasattr(web, "RequestKey") \
    else "architect_artifact_view"
ARTIFACT_CSP = ("sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                "img-src data: blob:; media-src data: blob:; font-src data:; form-action 'none'; base-uri 'none'; "
                "frame-ancestors 'self'")


async def _on_prepare(request: web.Request, response: web.StreamResponse) -> None:
    add_security_headers(response, csp=True)
    if request.get(SANDBOXED):
        # A file somebody added to a project: never a page of Architect, whatever it contains.
        response.headers["Content-Security-Policy"] = "sandbox"
    if request.get(ARTIFACT_VIEW):
        response.headers["Content-Security-Policy"] = ARTIFACT_CSP
        response.headers["X-Frame-Options"] = "SAMEORIGIN"  # (Architect's own page frames it)
    path = request.path
    if path.startswith(("/api/", "/v1/")) or path in ("/api", "/v1"):
        response.headers.setdefault("Cache-Control", "no-store")


async def _on_cleanup(app: web.Application) -> None:
    await app[STATE_KEY].auth.close()


# ---------------------------------------------------------------------------
# Server-Sent Events
# ---------------------------------------------------------------------------

SSE_HEADERS = {"Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache",
               "X-Accel-Buffering": "no"}


# Kept out of SSE lines: some clients (Foundation's AsyncLineSequence in the 1.0.0 iPhone app)
# end a line at these characters, and json.dumps(ensure_ascii=False) writes them raw.
_LINE_BREAKS = {0x85: "\\u0085", 0x2028: "\\u2028", 0x2029: "\\u2029"}


def _json_bytes(value: Any) -> bytes:
    """``value`` as one line of JSON for an event stream."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).translate(_LINE_BREAKS).encode("utf-8")


async def _next(it: AsyncIterator[Any]) -> Any:
    return await it.__anext__()


async def _pump(request: web.Request, resp: web.StreamResponse, items: Any,
                encode: Callable[[Any], bytes], on_error: Optional[Callable[[str], bytes]] = None) -> None:
    """Copy ``items`` to an SSE response. Sends a ``: ping`` comment whenever
    nothing happened for SSE_PING_SECONDS, ends when the source ends, the
    client goes away or the client's device is revoked. Only asks the source
    for the next item after the previous one was written (backpressure)."""
    auth = request.app[STATE_KEY].auth
    result: AuthResult = request[AUTH_RESULT]
    it = items.__aiter__()
    pending: Optional[asyncio.Task] = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(_next(it))
            done, _ = await asyncio.wait({pending}, timeout=SSE_PING_SECONDS)
            if not auth.still_valid(result):
                break
            if not done:
                await resp.write(b": ping\n\n")
                continue
            task, pending = pending, None
            if task.cancelled():
                break
            try:
                data = encode(task.result())
            except StopAsyncIteration:
                break
            except UserError as exc:
                if on_error is not None:
                    await resp.write(on_error(exc.message))
                break
            except Exception:
                log.exception("Event stream failed for %s", for_log(request.path))
                if on_error is not None:
                    await resp.write(on_error(GENERIC_ERROR))
                break
            if data:
                await resp.write(data)
    except ConnectionError:
        pass  # the client went away
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.wait({pending}, timeout=5)
        aclose = getattr(it, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:  # pragma: no cover - defensive
                log.debug("Closing an event source failed", exc_info=True)


async def _sse_response(request: web.Request) -> web.StreamResponse:
    resp = web.StreamResponse(status=200, headers=SSE_HEADERS)
    await resp.prepare(request)
    return resp


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------


def _opt_str(body: dict[str, Any], key: str, max_len: int) -> Optional[str]:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise UserError(f"“{key}” must be text.", 400)
    if len(value) > max_len:
        raise UserError(f"“{key}” is too long.", 400)
    return value


def _check_id(value: object, what: str = "model") -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_ID_LENGTH or _CONTROL_RE.search(value):
        raise UserError(f"Choose a {what} first.", 400)
    return value.strip()


def _chat_id(request: web.Request) -> str:
    chat_id = request.match_info.get("id", "")
    if not _CHAT_ID_RE.match(chat_id):
        raise UserError("That chat doesn't exist (it may have been deleted).", 404)
    return chat_id


_MESSAGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MSG_MESSAGE_GONE = "That message isn't in this chat any more. It may have been changed on another device."


def _message_id(request: web.Request) -> str:
    message_id = request.match_info.get("message", "")
    if not _MESSAGE_ID_RE.match(message_id):
        raise UserError(MSG_MESSAGE_GONE, 404)
    return message_id


def _queued_id(request: web.Request) -> str:
    item_id = request.match_info.get("item", "")
    if not _CHAT_ID_RE.match(item_id):
        raise UserError("That message isn't waiting any more. It may have been sent or removed already.", 404)
    return item_id


def _message_body(body: dict[str, Any]) -> tuple[str, Optional[list[str]]]:
    """The text and pictures of a message (send, and a message for the queue)."""
    content = _opt_str(body, "content", MAX_CONTENT) or ""
    images = body.get("images")
    if images is not None:
        if not isinstance(images, list) or not all(isinstance(i, str) for i in images):
            raise UserError("“images” must be a list of pictures.", 400)
        if len(images) > MAX_IMAGES:
            raise UserError(f"You can attach up to {MAX_IMAGES} images to one message.", 400)
    if not content.strip() and not images:
        raise UserError("Type a message or attach an image first.", 400)
    return content, images or None


def _project_id(request: web.Request) -> str:
    project_id = request.match_info.get("id", "")
    if not _CHAT_ID_RE.match(project_id):
        raise UserError(MSG_PROJECT_GONE, 404)
    return project_id


def _file_id(request: web.Request) -> str:
    file_id = request.match_info.get("file", "")
    if not _CHAT_ID_RE.match(file_id):
        raise UserError(MSG_FILE_GONE, 404)
    return file_id


def _artifact_id(request: web.Request) -> str:
    artifact_id = request.match_info.get("id", "")
    if not _CHAT_ID_RE.match(artifact_id):
        raise UserError(MSG_ARTIFACT_GONE, 404)
    return artifact_id


def _version_number(request: web.Request) -> int:
    raw = request.match_info.get("n", "")
    if not raw.isascii() or not raw.isdigit() or len(raw) > 6 or int(raw) < 1:
        raise UserError(MSG_VERSION_GONE, 404)
    return int(raw)


def _memory_scope(request: web.Request) -> str:
    """"app" for /api/memory..., the project's id for /api/projects/{id}/memory..."""
    if "id" not in request.match_info:
        return "app"
    return _project_id(request)


def _note_id(request: web.Request) -> str:
    note = request.match_info.get("note", "")
    if not _NOTE_ID_RE.match(note):
        raise UserError(MSG_NOTE_GONE, 404)
    return note


def _caller(r: AuthResult) -> str:
    """Who is asking, as the backend records it: "pc" or the device's id."""
    return "pc" if r.from_pc else (r.device_id or "")


def _opt_bool(body: dict[str, Any], key: str) -> Optional[bool]:
    value = body.get(key)
    if value is not None and not isinstance(value, bool):
        raise UserError(f"“{key}” must be true or false.", 400)
    return value


def _chat_project(body: dict[str, Any]) -> Optional[str]:
    """``projectId`` of a chat request: None (absent: leave as it is), "" (no project) or an id."""
    value = body.get("projectId")
    if value is None:
        return None
    if not isinstance(value, str):
        raise UserError("“projectId” must be text.", 400)
    if value and not _CHAT_ID_RE.match(value):
        raise UserError(MSG_PROJECT_GONE, 404)
    return value


def _chat_tools(body: dict[str, Any], r: AuthResult, *, keep_empty: bool = False) -> Optional[dict[str, bool]]:
    """``tools`` of a chat request: the switches that were sent (``web``, ``screen``), or None
    when there are none (``keep_empty``: ``{}`` when an empty object was sent, which a new chat
    reads as "an app that knows about tools"). Only the PC itself may switch screen control on
    for a chat."""
    value = body.get("tools")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise UserError(MSG_TOOLS_TYPE, 400)
    out: dict[str, bool] = {}
    for key in ("web", "screen"):
        switch = value.get(key)
        if switch is None:
            continue
        if not isinstance(switch, bool):
            raise UserError(MSG_TOOLS_TYPE, 400)
        out[key] = switch
    if out.get("screen") and not r.from_pc:
        raise UserError(MSG_SCREEN_PC_ONLY, 403)
    return out if out or keep_empty else None


def _force(body: dict[str, Any]) -> str:
    value = body.get("force")
    if value is None:
        return ""
    if not isinstance(value, str) or value not in FORCE_CHOICES:
        raise UserError(MSG_FORCE, 400)
    return value


def _effort(body: dict[str, Any]) -> Optional[str]:
    """The thinking level of send, regenerate or a chat change: None when not given."""
    value = body.get("effort")
    if value is None:
        return None
    if not isinstance(value, str) or value not in EFFORTS:
        raise UserError(MSG_EFFORT, 400)
    return value


def _strict_int_query(request: web.Request, key: str, default: int, lo: int, hi: Optional[int] = None) -> int:
    """A whole number from the query, from ``lo`` to ``hi`` (400 otherwise; nothing is clamped)."""
    raw = request.query.get(key)
    if raw is None or raw == "":
        return default
    if not re.fullmatch(r"[0-9]{1,12}", raw) or int(raw) < lo or (hi is not None and int(raw) > hi):
        what = f"{lo} or more" if hi is None else f"a whole number from {lo} to {hi}"
        raise UserError(f"“{key}” must be {what}.", 400)
    return int(raw)


def download_headers(name: object) -> dict[str, str]:
    """The headers that make a browser save a project file and never show or run it, whatever
    the file is and whatever it is called.

    ``filename`` is plain ASCII (anything else becomes ``_``); ``filename*`` carries the real
    name, percent-encoded. Neither can hold a quote, a control character or a path separator."""
    text = name if isinstance(name, str) else ""
    text = _CONTROL_RE.sub("", text).replace("/", "_").replace("\\", "_").strip().strip(".").strip()[:200]
    if not text:
        text = "file"
    fallback = _ASCII_NAME_RE.sub("_", text)
    return {
        "Content-Type": "application/octet-stream",
        "Content-Disposition": f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(text, safe='', errors='replace')}",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox",
        "Cache-Control": "no-store",
    }


def _find_shot(path: object, chat_id: str, run_id: str) -> Optional[Path]:
    """The real path of a screenshot (links resolved) when it is a ``.jpg`` file right inside
    ``<chatId>/<runId>/``, else None. Whatever the backend answers, nothing else is ever served
    as a screenshot. Blocking: call in a thread."""
    try:
        real = Path(os.path.realpath(os.fspath(path)))  # type: ignore[arg-type]
        if real.suffix.lower() != ".jpg" or (real.parent.name, real.parent.parent.name) != (run_id, chat_id):
            return None
        return real if real.is_file() else None
    except (OSError, TypeError, ValueError):
        return None


def _find_download(path: object) -> Optional[Path]:
    """The path of a project file when it is a file, else None. Blocking: call in a thread."""
    try:
        real = Path(os.fspath(path))  # type: ignore[arg-type]
        return real if real.is_file() else None
    except (OSError, TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# What a reader that is not the PC gets
# ---------------------------------------------------------------------------
#
# Screenshots show whatever was on the PC's screen, and typed text can be something the model
# read there. Both stay on the PC, and so does a screen run's thinking (the model thinks about
# what it sees): every chat, stream event and status that goes to a paired device passes through
# the functions below. They copy what they change and return everything else as it is.


def typed_line(count: object) -> str:
    """What stands in for typed text."""
    n = count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else 0
    return f"Type ({n} characters)"


# How the bar words typed text (first value), and what is passed on instead.
_TYPED_PREFIXES = (("Type: ", "Type"), ("after typing: ", "after typing"))


def _public_text(holder: dict[str, Any], key: str, *, screen: bool = True) -> Any:
    """``holder[key]`` for a reader that is not the PC (``holder``: a Step or Status.screen).

    In this order: what ``holder["public"]`` gives for the key; "Type (n characters)" when
    ``holder["typed"]`` says that the text shows typed text; and, for anything about the
    screen, the same for a line that is worded like the bar words typed text."""
    value = holder.get(key)
    if not isinstance(value, str) or not value:
        return value
    public = holder.get("public")
    if isinstance(public, dict) and isinstance(public.get(key), str):
        return public[key]
    typed = holder.get("typed")
    if isinstance(typed, int) and not isinstance(typed, bool):
        return typed_line(typed)
    if not screen:
        return value
    # Lines that show typed text although nothing says so are never passed on as they are.
    lines = value.split("\n")
    for i, line in enumerate(lines):
        for prefix, shown in _TYPED_PREFIXES:
            if line.strip().startswith(prefix):
                lines[i] = f"{shown} ({len(line.strip()) - len(prefix)} characters)"
    return "\n".join(lines)


def _is_screen_step(step: Any) -> bool:
    return isinstance(step, dict) and (step.get("kind") == "screen" or step.get("tool") == "computer")


def _screen_reply(message: Any) -> bool:
    """A reply in which screen control acted (it has a screen step)."""
    steps = message.get("steps") if isinstance(message, dict) else None
    return isinstance(steps, list) and any(_is_screen_step(s) for s in steps)


def public_step(step: Any) -> Any:
    """A Step without its screenshot and without typed text."""
    if not isinstance(step, dict):
        return step
    out = {k: v for k, v in step.items() if k not in ("shot", "public")}
    screen = _is_screen_step(step)
    for key in ("detail", "ask"):
        if key in out:
            out[key] = _public_text(step, key, screen=screen)
    return out


def public_message(message: Any) -> Any:
    """A Message without screenshots and typed text; a screen run's reply also without its
    thinking."""
    if not isinstance(message, dict) or not isinstance(message.get("steps"), list):
        return message
    out = {**message, "steps": [public_step(s) for s in message["steps"]]}
    if _screen_reply(message) and out.get("reasoning"):
        out["reasoning"] = ""
    return out


def public_chat(chat: Any) -> Any:
    """A Chat as a paired device gets it: no screenshots, no typed text, and nothing about
    screen control among its switches."""
    if not isinstance(chat, dict):
        return chat
    out = dict(chat)
    if isinstance(out.get("messages"), list):
        out["messages"] = [public_message(m) for m in out["messages"]]
    if isinstance(out.get("tools"), dict):
        out["tools"] = {k: v for k, v in out["tools"].items() if not str(k).startswith("screen")}
    return out


def public_event(event: Any, screened: Optional[set[str]] = None) -> Any:
    """A stream event as a paired device gets it. ``screened``: the stream's own record of the
    replies in which screen control acted, so their thinking stops at the first screen step
    (what was thought before it had seen nothing of the screen)."""
    if not isinstance(event, dict):
        return event
    out = event
    mid = event.get("messageId")
    if screened is not None and isinstance(mid, str) and (
            _is_screen_step(event.get("step")) or _screen_reply(event.get("message"))):
        screened.add(mid)
    if "step" in event:
        out = {**out, "step": public_step(event["step"])}
    if "message" in event:
        out = {**out, "message": public_message(event["message"])}
    if event.get("type") == "delta" and screened and mid in screened and event.get("reasoning"):
        out = {**out, "reasoning": ""}
    return out


# Status.screen keys for the PC's own page only (its per-chat switch and its Settings lines).
_PC_ONLY_SCREEN_KEYS = ("public", "armed", "checkMessage", "test")


def public_status(status: Any) -> Any:
    """The Status as a paired device gets it: the question on the bar without typed text, and
    without the PC's own keys (the chats switched on, the Settings lines)."""
    if not isinstance(status, dict) or not isinstance(status.get("screen"), dict):
        return status
    screen = status["screen"]
    out = {k: v for k, v in screen.items() if k not in _PC_ONLY_SCREEN_KEYS}
    if "ask" in out:
        out["ask"] = _public_text(screen, "ask")
    return {**status, "screen": out}


def _device_id(request: web.Request) -> str:
    dev_id = request.query.get("id", "")
    if not _DEVICE_ID_RE.match(dev_id):
        raise UserError("That device isn't paired any more.", 404)
    return dev_id


def _int_query(request: web.Request, key: str, default: int, lo: int, hi: int) -> int:
    raw = request.query.get(key)
    if raw is None or raw == "":
        return default
    if not re.fullmatch(r"\d{1,9}", raw):
        raise UserError(f"“{key}” must be a whole number.", 400)
    return max(lo, min(hi, int(raw)))


def _number(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _folder_set(folders: object) -> set[str]:
    return {f.strip() for f in folders if isinstance(f, str)} if isinstance(folders, list) else set()


def _check_folders_not_added(new: object, current: object, loaded: object = None) -> None:
    """For paired devices: model folders may be removed but not added. A folder
    is something the PC opens and reads, and a network path (``\\\\host\\share``)
    would make Windows sign in to that host with the user's credentials. The
    check is purely by text: nothing is opened before it passes.

    ``loaded``: the folders as the device's page loaded them, when that was an
    older revision. Folders it still lists that were removed on the PC since
    then are not something it added: it gets "reload the page" (409)."""
    if not isinstance(new, list) or not all(isinstance(f, str) for f in new):
        raise UserError(MSG_FOLDERS_TYPE, 400)
    added = {f.strip() for f in new if f.strip()} - _folder_set(current)
    if not added:
        return
    if loaded is not None and added <= _folder_set(loaded):
        raise UserError(MSG_SETTINGS_STALE, 409)
    raise UserError(MSG_PC_ONLY_FOLDERS, 403)


class SettingsHistory:
    """The settings as they were at each recent revision this gateway handed out
    (GET and PUT /api/settings are the only ways a page gets them). A page sends
    its revision back with the whole Settings object, and the backend applies
    only the fields that differ from the settings at that revision; the checks
    for paired devices need those same settings."""

    def __init__(self, keep: int = SETTINGS_REVISIONS_KEPT):
        self._keep = keep
        self._snaps: OrderedDict[int, dict[str, Any]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._snaps)

    def note(self, settings: object) -> None:
        """Remember settings that are about to be handed out (with their "revision")."""
        if not isinstance(settings, dict):
            return
        rev = settings.get("revision")
        if not isinstance(rev, int) or isinstance(rev, bool) or rev in self._snaps:
            return
        self._snaps[rev] = {k: copy.deepcopy(v) for k, v in settings.items() if k != "revision"}
        while len(self._snaps) > self._keep:
            self._snaps.popitem(last=False)

    def at(self, revision: object) -> Optional[dict[str, Any]]:
        """The settings at that revision, or None if it is unknown (or not a revision)."""
        if not isinstance(revision, int) or isinstance(revision, bool):
            return None
        return self._snaps.get(revision)


_SETTING_RULES: dict[str, tuple[Callable[[Any], bool], str]] = {
    "contextSize": (lambda v: isinstance(v, int) and not isinstance(v, bool) and -1 <= v <= 10_000_000,
                    "a whole number (0 = Auto, -1 = maximum)"),
    "gpuLayers": (lambda v: isinstance(v, str) and re.fullmatch(r"|auto|all|\d{1,5}", v) is not None,
                  "Auto, All or a number"),
    "thinking": (lambda v: v in ("", "auto", "on", "off"), "Auto, On or Off"),
    "temperature": (lambda v: _number(v) and 0 <= v <= 10, "a number from 0 to 10"),
    "topP": (lambda v: _number(v) and 0 <= v <= 1, "a number from 0 to 1"),
    "topK": (lambda v: isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100_000,
             "a whole number from 0 to 100000"),
    "minP": (lambda v: _number(v) and 0 <= v <= 1, "a number from 0 to 1"),
    "presencePenalty": (lambda v: _number(v) and -10 <= v <= 10, "a number from -10 to 10"),
    "vision": (lambda v: isinstance(v, bool), "on or off"),
    "systemPrompt": (lambda v: isinstance(v, str) and len(v) <= MAX_PROMPT, "text"),
}


def clean_model_settings(value: object) -> dict[str, Any]:
    """Validate ModelSettings: known keys with the right types only; unknown
    keys and nulls (= "use the default") are dropped."""
    if not isinstance(value, dict):
        raise UserError("The model settings couldn't be read.", 400)
    out: dict[str, Any] = {}
    for key, v in value.items():
        rule = _SETTING_RULES.get(key)
        if rule is None or v is None:
            continue
        ok, what = rule
        if not ok(v):
            raise UserError(f"The setting “{key}” must be {what}.", 400)
        out[key] = v
    return out


# ---------------------------------------------------------------------------
# API handlers
# ---------------------------------------------------------------------------


def _ok(status: int = 200) -> web.Response:
    return json_response({"ok": True}, status=status)


class _Api:
    def __init__(self, state: GatewayState):
        self.state = state
        self.backend = state.backend
        self.auth = state.auth
        self.settings_history = SettingsHistory()
        self.upload_lock = asyncio.Lock()  # one project-file upload at a time for the whole PC

    async def _confirm(self, what: str) -> None:
        """The click on the PC that a guarded action waits for while screen control is switched
        on (the backend answers True at once while it is off). Call it last: after the caller's
        right and the request itself were checked, so nobody who may not do the thing, and no
        request that would fail anyway, ever puts a question on the PC's screen."""
        if not await self.backend.confirm_native(what):
            raise UserError(MSG_NOT_CONFIRMED, 403)

    # -- public ------------------------------------------------------------

    async def ping(self, request: web.Request) -> web.Response:
        return json_response({"app": "architect", "version": self.state.version})

    async def auth_info(self, request: web.Request) -> web.Response:
        r: AuthResult = request[AUTH_RESULT]
        device = self.auth.devices.public(r.device_id, r.device_id) if r.device_id else None
        return json_response({"authenticated": r.ok, "local": r.from_pc, "device": device,
                              "pairingRequired": not r.ok})

    async def pair(self, request: web.Request) -> web.Response:
        if not is_json_request(request):
            raise UserError(MSG_NEED_JSON, 415)
        body = await read_json_object(request, MAX_PAIR_BODY)
        kind = body.get("kind", "browser")
        if kind not in DEVICE_KINDS:
            raise UserError("“kind” must be browser, app or api.", 400)
        # A browser on this PC gets a token that only works from this PC: its cookie
        # for 127.0.0.1 is sent to every local port, whoever listens there.
        token, device = await self.auth.pair(body.get("code"), body.get("name"), kind,
                                             self.auth.client_ip(request),
                                             from_pc=request[AUTH_RESULT].from_pc)
        resp = json_response({"token": token, "device": device}, headers={"Cache-Control": "no-store"})
        if device.get("kind") == "browser":  # the native app and API keys send the token themselves
            self.auth.set_token_cookie(resp, request, token)
        return resp

    # -- session -----------------------------------------------------------

    async def logout(self, request: web.Request) -> web.Response:
        r: AuthResult = request[AUTH_RESULT]
        if r.device_id:
            await self.auth.devices.revoke(r.device_id)
        resp = _ok()
        self.auth.clear_token_cookie(resp, request)
        return resp

    async def devices(self, request: web.Request) -> web.Response:
        r: AuthResult = request[AUTH_RESULT]
        if self.auth.devices.read_only:  # the list stays empty until Architect restarts: say why
            raise UserError(MSG_DEVICES_UNREADABLE, 503)
        return json_response(self.auth.devices.list(r.device_id))

    async def rename_device(self, request: web.Request) -> web.Response:
        r: AuthResult = request[AUTH_RESULT]
        dev_id = _device_id(request)
        if dev_id != r.device_id:
            _require_pc(r, MSG_PC_ONLY_DEVICES)
        body = await read_json_object(request, MAX_JSON_BODY)
        name = _opt_str(body, "name", 1000)
        if name is None or not name.strip():
            raise UserError("Type a name for the device.", 400)
        device = await self.auth.devices.rename(dev_id, name)
        device["current"] = dev_id == r.device_id
        return json_response(device)

    async def delete_device(self, request: web.Request) -> web.Response:
        r: AuthResult = request[AUTH_RESULT]
        dev_id = _device_id(request)
        if dev_id != r.device_id:
            _require_pc(r, MSG_PC_ONLY_DEVICES)
        if not await self.auth.devices.revoke(dev_id):
            raise UserError("That device isn't paired any more.", 404)
        resp = _ok()
        if dev_id == r.device_id:
            self.auth.clear_token_cookie(resp, request)
        return resp

    async def pair_code(self, request: web.Request) -> web.Response:
        r: AuthResult = request[AUTH_RESULT]
        # A paired device making codes could keep pairing new devices for itself,
        # and they would stay after it is removed.
        _require_pc(r, MSG_PC_ONLY_CODES)
        body = await read_json_object(request, MAX_JSON_BODY)
        kind = body.get("kind", "browser")
        if kind not in DEVICE_KINDS:
            raise UserError("“kind” must be browser, app or api.", 400)
        await self._confirm("api-key" if kind == "api" else "pair-code")
        try:
            urls = await self.backend.remote_urls()
        except Exception:
            log.warning("Could not get remote URLs for a pairing code", exc_info=True)
            urls = []
        code = make_pair_code(self.auth, urls, self.state.local_url(), api_only=kind == "api",
                              minted_by=r.device_id)
        return json_response(code, headers={"Cache-Control": "no-store"})

    # -- status and events -------------------------------------------------

    async def status(self, request: web.Request) -> web.Response:
        status = self.backend.status()
        return json_response(status if request[AUTH_RESULT].from_pc else public_status(status))

    async def events(self, request: web.Request) -> web.StreamResponse:
        last = [b""]
        from_pc = request[AUTH_RESULT].from_pc

        def encode(status: Any) -> bytes:
            if not from_pc:
                status = public_status(status)
            data = b"event: status\ndata: " + _json_bytes(status) + b"\n\n"
            if data == last[0]:
                return b""  # nothing changed
            last[0] = data
            return data

        sub = self.backend.subscribe()  # before the first snapshot, so no change is missed
        untrack = proxy.track_stream(request)
        try:
            first = encode(self.backend.status())
            resp = await _sse_response(request)
            try:
                await resp.write(first)
            except ConnectionError:
                return resp
            await _pump(request, resp, sub, encode)
            return resp
        finally:
            untrack()
            try:
                sub.close()
            except Exception:  # pragma: no cover - defensive
                log.debug("Closing a status subscription failed", exc_info=True)

    async def hardware(self, request: web.Request) -> web.Response:
        return json_response(await self.backend.hardware())

    async def logs(self, request: web.Request) -> web.Response:
        source = request.query.get("source", "server")
        if source not in ("server", "app", "voice"):
            raise UserError("“source” must be server, app or voice.", 400)
        tail = _int_query(request, "tail", 500, 1, 10_000)
        text = await asyncio.to_thread(self.backend.logs, source, tail)
        return web.Response(text=text if isinstance(text, str) else "", content_type="text/plain",
                            charset="utf-8")

    # -- models ------------------------------------------------------------

    async def models(self, request: web.Request) -> web.Response:
        models = [m for m in await self.backend.models() if isinstance(m, dict)]
        current = next((m.get("id") for m in models if m.get("current")), None)
        if not current:
            current = (self.backend.status().get("model") or {}).get("id") or ""
        models.sort(key=lambda m: (m.get("id") != current, str(m.get("name") or m.get("id") or "").casefold()))
        return json_response({"current": current, "models": models})

    async def select_model(self, request: web.Request) -> web.Response:
        body = await read_json_object(request, MAX_JSON_BODY)
        await self.backend.select_model(_check_id(body.get("id")))
        return _ok(202)

    async def unload_model(self, request: web.Request) -> web.Response:
        await self.backend.unload_model()
        return _ok(202)

    async def model_settings(self, request: web.Request) -> web.Response:
        body = await read_json_object(request, MAX_JSON_BODY)
        model_id = _check_id(body.get("id"))
        settings = clean_model_settings(body.get("settings"))
        return json_response(await self.backend.set_model_settings(model_id, settings))  # type: ignore[arg-type]

    async def rescan(self, request: web.Request) -> web.Response:
        await self.backend.rescan_models()
        return _ok(202)

    # The three routes below read the PC's file system (folder and file names, nothing else):
    # they are for the PC itself only, like everything a paired device must not learn or change.
    async def find_models(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_FILES)
        return json_response(await self.backend.find_models())

    async def cancel_find_models(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_FILES)
        await self.backend.cancel_find_models()
        return _ok()

    async def list_folder(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_FILES)
        body = await read_json_object(request, MAX_JSON_BODY)
        path = body.get("path", "")
        if not isinstance(path, str) or len(path) > FOLDER_PATH_MAX or _CONTROL_RE.search(path):
            raise UserError(MSG_FOLDER_PATH_TYPE, 400)
        return json_response(await self.backend.list_folder(path))

    async def catalog(self, request: web.Request) -> web.Response:
        return json_response(await self.backend.catalog())

    async def download(self, request: web.Request) -> web.Response:
        body = await read_json_object(request, MAX_JSON_BODY)
        await self.backend.download_model(_check_id(body.get("id"), "model to download"))
        return _ok(202)

    async def cancel_download(self, request: web.Request) -> web.Response:
        body = await read_json_object(request, MAX_JSON_BODY)
        await self.backend.cancel_download(_check_id(body.get("id"), "download"))
        return _ok()

    async def delete_model(self, request: web.Request) -> web.Response:
        await self.backend.delete_model(_check_id(request.query.get("id"), "model to delete"))
        return _ok()

    # -- chats -------------------------------------------------------------

    async def chats(self, request: web.Request) -> web.Response:
        return json_response(await self.backend.chats())

    @staticmethod
    def _chat(request: web.Request, chat: Any, status: int = 200) -> web.Response:
        return json_response(chat if request[AUTH_RESULT].from_pc else public_chat(chat), status=status)

    async def create_chat(self, request: web.Request) -> web.Response:
        r: AuthResult = request[AUTH_RESULT]
        body = await read_json_object(request, MAX_JSON_BODY)
        title = _opt_str(body, "title", MAX_TITLE) or ""
        prompt = _opt_str(body, "systemPrompt", MAX_PROMPT) or ""
        project_id = _chat_project(body) or ""
        tools = _chat_tools(body, r, keep_empty=True)
        council = _opt_bool(body, "council") is True
        return self._chat(request, await self.backend.create_chat(
            title, prompt, project_id=project_id, tools=tools, from_pc=r.from_pc, by=_caller(r),
            **({"council": True} if council else {})))

    async def get_chat(self, request: web.Request) -> web.Response:
        return self._chat(request, await self.backend.get_chat(_chat_id(request)))

    async def update_chat(self, request: web.Request) -> web.Response:
        r: AuthResult = request[AUTH_RESULT]
        chat_id = _chat_id(request)
        body = await read_json_object(request, MAX_JSON_BODY)
        title = _opt_str(body, "title", MAX_TITLE)
        prompt = _opt_str(body, "systemPrompt", MAX_PROMPT)
        starred = _opt_bool(body, "starred")
        project_id = _chat_project(body)
        tools = _chat_tools(body, r)
        effort = _effort(body)
        council = _opt_bool(body, "council")
        return self._chat(request, await self.backend.update_chat(
            chat_id, title=title, system_prompt=prompt, starred=starred, project_id=project_id, tools=tools,
            from_pc=r.from_pc, by=_caller(r), effort=effort, **({"council": council} if council is not None else {})))

    async def delete_chat(self, request: web.Request) -> web.Response:
        await self.backend.delete_chat(_chat_id(request))
        return _ok()

    async def send(self, request: web.Request) -> web.Response:
        chat_id = _chat_id(request)
        body = await read_json_object(request, MAX_SEND_BODY)
        content, images = _message_body(body)
        force = _force(body)
        effort = _effort(body)
        spoken = body.get("spoken", False)
        if not isinstance(spoken, bool):
            raise UserError("“spoken” must be true or false.", 400)
        r: AuthResult = request[AUTH_RESULT]
        message, assistant_id = await self.backend.send_message(
            chat_id, content, images or None, from_pc=r.from_pc, via=_caller(r), force=force, effort=effort,
            **({"spoken": True} if spoken else {}))
        return json_response({"message": message, "assistantId": assistant_id})

    async def regenerate(self, request: web.Request) -> web.Response:
        chat_id = _chat_id(request)
        body = await read_json_object(request, MAX_JSON_BODY)  # optional: older apps send none, or {}
        force = _force(body)
        effort = _effort(body)
        message_id = body.get("messageId", "")
        if not isinstance(message_id, str) or (message_id and not _MESSAGE_ID_RE.match(message_id)):
            raise UserError(MSG_MESSAGE_GONE, 404)
        assistant_id = await self.backend.regenerate(chat_id, from_pc=request[AUTH_RESULT].from_pc, force=force,
                                                     effort=effort, **({"message_id": message_id} if message_id else {}))
        return json_response({"assistantId": assistant_id})

    # -- message actions (Architect 2.2): edit and send again, delete, versions, thumbs ----------

    async def edit_message(self, request: web.Request) -> web.Response:
        chat_id, message_id = _chat_id(request), _message_id(request)
        body = await read_json_object(request, MAX_SEND_BODY)
        content = body.get("content")
        if not isinstance(content, str):
            raise UserError("“content” must be text.", 400)
        force = _force(body)
        effort = _effort(body)
        r: AuthResult = request[AUTH_RESULT]
        message, assistant_id = await self.backend.edit_message(
            chat_id, message_id, content, from_pc=r.from_pc, via=_caller(r), force=force, effort=effort)
        return json_response({"message": message, "assistantId": assistant_id})

    async def delete_message(self, request: web.Request) -> web.Response:
        chat_id, message_id = _chat_id(request), _message_id(request)
        return self._chat(request, await self.backend.delete_message(chat_id, message_id))

    async def show_version(self, request: web.Request) -> web.Response:
        chat_id, message_id = _chat_id(request), _message_id(request)
        body = await read_json_object(request, MAX_JSON_BODY)
        version = body.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or not 0 <= version < 1000:
            raise UserError("“version” must be a whole number from 0.", 400)
        return self._chat(request, await self.backend.show_version(chat_id, message_id, version))

    async def react(self, request: web.Request) -> web.Response:
        chat_id, message_id = _chat_id(request), _message_id(request)
        body = await read_json_object(request, MAX_JSON_BODY)
        value = body.get("value")
        reasons = body.get("reasons", [])
        note = body.get("note", "")
        if value not in ("up", "down", "", None) or not isinstance(reasons, list) or len(reasons) > 20 \
                or not all(isinstance(x, str) for x in reasons) or not isinstance(note, str) or len(note) > 4000:
            raise UserError("“value” must be “up”, “down” or empty; “reasons” a list; “note” text.", 400)
        reaction = {"value": value, "reasons": reasons, "note": note} if value else None
        message = await self.backend.react(chat_id, message_id, reaction)
        return json_response({"message": public_message(message) if not request[AUTH_RESULT].from_pc else message})

    async def stop(self, request: web.Request) -> web.Response:
        await self.backend.stop_generation(_chat_id(request))
        return _ok()

    # -- the queue: messages typed while a reply is being written ---------------

    async def queue_message(self, request: web.Request) -> web.Response:
        chat_id = _chat_id(request)
        body = await read_json_object(request, MAX_SEND_BODY)
        content, images = _message_body(body)
        effort = _effort(body)
        r: AuthResult = request[AUTH_RESULT]
        queue, sent = await self.backend.queue_message(chat_id, content, images, from_pc=r.from_pc,
                                                       via=_caller(r), effort=effort)
        out: dict[str, Any] = {"queue": queue}
        if sent is not None:
            out["sent"] = {"message": sent[0], "assistantId": sent[1]}
        return json_response(out)

    async def edit_queued(self, request: web.Request) -> web.Response:
        chat_id, item_id = _chat_id(request), _queued_id(request)
        body = await read_json_object(request, MAX_JSON_BODY)
        content = body.get("content")
        if not isinstance(content, str):
            raise UserError("“content” must be text.", 400)
        if len(content) > MAX_CONTENT:
            raise UserError("This message is too long.", 400)
        r: AuthResult = request[AUTH_RESULT]
        queue = await self.backend.edit_queued(chat_id, item_id, content, from_pc=r.from_pc, by=_caller(r))
        return json_response({"queue": queue})

    async def remove_queued(self, request: web.Request) -> web.Response:
        queue = await self.backend.remove_queued(_chat_id(request), _queued_id(request))
        return json_response({"queue": queue})

    async def send_queued_now(self, request: web.Request) -> web.Response:
        chat_id, item_id = _chat_id(request), _queued_id(request)
        r: AuthResult = request[AUTH_RESULT]
        message, assistant_id = await self.backend.send_queued_now(chat_id, item_id, from_pc=r.from_pc,
                                                                   by=_caller(r))
        return json_response({"message": message, "assistantId": assistant_id})

    async def chat_stream(self, request: web.Request) -> web.StreamResponse:
        chat_id = _chat_id(request)
        await self.backend.get_chat(chat_id)  # a proper 404 before the stream starts

        from_pc = request[AUTH_RESULT].from_pc
        screened: set[str] = set()

        def encode(event: Any) -> bytes:
            return b"data: " + _json_bytes(event if from_pc else public_event(event, screened)) + b"\n\n"

        def on_error(message: str) -> bytes:
            return encode({"type": "error", "error": message})

        untrack = proxy.track_stream(request)
        try:
            resp = await _sse_response(request)
            await _pump(request, resp, self.backend.stream_chat(chat_id), encode, on_error)
            return resp
        finally:
            untrack()

    # -- settings, engine, remote -----------------------------------------

    async def get_settings(self, request: web.Request) -> web.Response:
        settings = self.backend.settings()
        self.settings_history.note(settings)
        return json_response(settings)

    async def put_settings(self, request: web.Request) -> web.Response:
        r: AuthResult = request[AUTH_RESULT]
        body = await read_json_object(request, MAX_JSON_BODY)
        if not r.from_pc:
            body = self._check_device_settings(body)
        for what in self._guarded_changes(body):
            await self._confirm(what)
        saved = await self.backend.update_settings(body)  # type: ignore[arg-type]
        self.settings_history.note(saved)
        return json_response(saved)

    def _check_device_settings(self, body: dict[str, Any]) -> dict[str, Any]:
        """What a paired device may not change (``PC_ONLY_SETTINGS``, adding model folders).
        Returns the body to hand to the backend.

        Pages send the whole Settings object back with the "revision" they loaded,
        and the backend applies only the fields that differ from the settings at
        that revision (all of them without a revision, or with the current one).
        So a value the page loaded and sent back unchanged is never refused, even
        when it was changed on the PC since. A PC-only field the page did change
        is refused unless it equals the current value (then nothing changes).

        A body without a revision is checked against the current settings and
        gets their revision. The settings can still change before the backend
        applies it (config.json, unreadable at startup, can be read again at any
        moment); the backend then applies only the fields that differ from what
        was checked here."""
        current: dict[str, Any] = dict(self.backend.settings())
        self.settings_history.note(current)
        rev = body.get("revision")
        if rev is None and current.get("revision") is not None:
            body = {**body, "revision": current["revision"]}
        loaded = current if rev is None or rev == current.get("revision") else self.settings_history.at(rev)
        if loaded is None:  # a revision this gateway never handed out, or long gone: the backend refuses it too
            raise UserError(MSG_SETTINGS_STALE, 409)

        def sent_changed(key: str) -> bool:
            return key in body and (key not in loaded or body[key] != loaded[key])

        for key, label in PC_ONLY_SETTINGS.items():
            if sent_changed(key) and body[key] != current.get(key):
                raise UserError(f"{label} can only be changed on the PC itself.", 403)
        if sent_changed("modelFolders"):
            _check_folders_not_added(body["modelFolders"], current.get("modelFolders"),
                                     None if loaded is current else loaded.get("modelFolders"))
        return body

    def _guarded_changes(self, body: dict[str, Any]) -> list[str]:
        """What ``Backend.confirm_native`` has to be asked before these settings are saved: one
        entry per setting of ``GUARDED_SETTINGS`` that the body really changes, to a value the
        backend can accept. (A value it will refuse needs no question.)

        "Really changes" is what the backend does with the body: it applies the fields that
        differ from the settings at the body's revision. With a revision this gateway doesn't
        know, every guarded value that differs from the current one is asked about."""
        if not any(key in body for key in GUARDED_SETTINGS):
            return []
        current: dict[str, Any] = dict(self.backend.settings())
        self.settings_history.note(current)
        rev = body.get("revision")
        loaded = current if rev is None or rev == current.get("revision") else self.settings_history.at(rev)
        if loaded is None:
            loaded = current  # a revision this gateway never handed out: nothing is taken on trust
        asked = []
        for key, what in GUARDED_SETTINGS.items():
            if key not in body or body[key] == loaded.get(key) or body[key] == current.get(key):
                continue
            value = body[key]
            if key == "remoteMode":
                valid = isinstance(value, str) and value in ("off", "tailscale", "lan")
            elif key == "searxngUrl":
                valid = clean_searxng_url(value) is not None
            else:
                valid = isinstance(value, bool)
            if valid:
                asked.append(what)
        return asked

    async def engine(self, request: web.Request) -> web.Response:
        return json_response(await self.backend.engine())

    async def install_engine(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_ENGINE)
        body = await read_json_object(request, MAX_JSON_BODY)
        choice = body.get("backend", "auto")
        if choice not in ("auto", *BACKENDS):
            raise UserError("Choose Recommended, CUDA, Vulkan, CPU, HIP or SYCL.", 400)
        await self.backend.install_engine(choice)
        return _ok(202)

    # -- Architect's own updates ----------------------------------------------

    async def app_update(self, request: web.Request) -> web.Response:
        return json_response(self.backend.app_update())

    async def check_app_update(self, request: web.Request) -> web.Response:
        return json_response(await self.backend.check_app_update())

    async def install_app_update(self, request: web.Request) -> web.Response:
        # Installing restarts Architect: only the person at the PC decides when (paired devices see
        # that an update is there, and automatic updates wait until Architect has nothing to do).
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_APP_UPDATE)
        await self.backend.install_app_update()
        return _ok(202)

    async def rollback_app_update(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_APP_UPDATE)
        version = await self.backend.rollback_app_update()
        return json_response({"ok": True, "version": version}, status=202)

    async def skip_app_update(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_APP_UPDATE)
        body = await read_json_object(request, MAX_JSON_BODY)
        version = body.get("version")
        if not isinstance(version, str) or len(version) > 20:
            raise UserError("Say which version to skip.", 400)
        return json_response(self.backend.skip_app_update(version))

    async def restart_server(self, request: web.Request) -> web.Response:
        await self.backend.restart_server()
        return _ok(202)

    async def remote(self, request: web.Request) -> web.Response:
        return json_response(await self.backend.remote_status())

    async def set_remote(self, request: web.Request) -> web.Response:
        body = await read_json_object(request, MAX_JSON_BODY)
        mode = body.get("mode")
        if mode not in ("off", "tailscale", "lan"):
            raise UserError("Choose Off, Tailscale or Home Wi-Fi only.", 400)
        if "resolve" in body or "target" in body:
            # Removing another program's Tailscale share, or sharing Architect on one more port:
            # only for the person at the PC, also when the mode itself stays as it is.
            _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_REMOTE)
            how, target = _remote_resolve(body, mode)
            await self._confirm("remote")
            return json_response(await self.backend.resolve_remote(how, target))
        if mode != self.backend.settings().get("remoteMode"):
            _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_REMOTE)
            await self._confirm("remote")
        return json_response(await self.backend.set_remote_mode(mode))

    # -- machines (architect.cluster) ---------------------------------------
    #
    # A paired device may look; only the PC itself may change anything (it decides what the
    # machine runs and who may use it), and only it sees the pairing code.

    async def machines(self, request: web.Request) -> web.Response:
        return json_response(self.backend.machines(from_pc=request[AUTH_RESULT].from_pc))

    async def search_machines(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_MACHINES)
        return json_response(await self.backend.search_machines(from_pc=True))

    async def add_machine(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_MACHINES)
        body = await read_json_object(request, MAX_JSON_BODY)
        address = _opt_str(body, "address", MAX_MACHINE_ADDRESS) or ""
        code = _opt_str(body, "code", 20) or ""
        if not address.strip():
            raise UserError("Type the other machine's address, or pick it from the list.", 400)
        return json_response(await self.backend.add_machine(address, code), status=201)

    async def update_machine(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_MACHINES)
        body = await read_json_object(request, MAX_JSON_BODY)
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise UserError("“enabled” must be true or false.", 400)
        return json_response(await self.backend.set_machine_enabled(request.match_info["id"], enabled))

    async def remove_machine(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_MACHINES)
        return json_response(await self.backend.remove_machine(request.match_info["id"]))

    async def machine_pairing(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_MACHINES)
        return json_response(await self.backend.open_machine_pairing())

    async def end_machine_pairing(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_MACHINES)
        return json_response(await self.backend.close_machine_pairing())

    async def forget_machine_user(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_MACHINES)
        return json_response(await self.backend.forget_machine_user(request.match_info["id"]))

    async def clear_machine_cache(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_MACHINES)
        return json_response(await self.backend.clear_machine_cache())

    # -- projects ----------------------------------------------------------
    #
    # Paired devices may do everything here (docs/API.md says why). Who did it is passed on:
    # a project that a device wrote to never takes part in screen control.

    async def projects(self, request: web.Request) -> web.Response:
        return json_response(await self.backend.projects())

    async def create_project(self, request: web.Request) -> web.Response:
        body = await read_json_object(request, MAX_JSON_BODY)
        name = _opt_str(body, "name", MAX_PROJECT_NAME) or ""
        if not name.strip():
            raise UserError(MSG_PROJECT_NAME, 400)
        description = _opt_str(body, "description", MAX_PROJECT_DESCRIPTION) or ""
        instructions = _opt_str(body, "instructions", MAX_PROJECT_INSTRUCTIONS) or ""
        project = await self.backend.create_project(name, description, instructions,
                                                    by=_caller(request[AUTH_RESULT]))
        return json_response(project, status=201)

    async def get_project(self, request: web.Request) -> web.Response:
        return json_response(await self.backend.get_project(_project_id(request)))

    async def update_project(self, request: web.Request) -> web.Response:
        project_id = _project_id(request)
        body = await read_json_object(request, MAX_JSON_BODY)
        name = _opt_str(body, "name", MAX_PROJECT_NAME)
        if name is not None and not name.strip():
            raise UserError(MSG_PROJECT_NAME, 400)
        description = _opt_str(body, "description", MAX_PROJECT_DESCRIPTION)
        instructions = _opt_str(body, "instructions", MAX_PROJECT_INSTRUCTIONS)
        starred = _opt_bool(body, "starred")
        return json_response(await self.backend.update_project(
            project_id, name=name, description=description, instructions=instructions, starred=starred,
            by=_caller(request[AUTH_RESULT])))

    async def delete_project(self, request: web.Request) -> web.Response:
        project_id = _project_id(request)
        chats = request.query.get("chats", "keep")
        if chats not in ("keep", "delete"):
            raise UserError(MSG_PROJECT_CHATS, 400)
        await self.backend.delete_project(project_id, delete_chats=chats == "delete",
                                          by=_caller(request[AUTH_RESULT]))
        return _ok()

    async def add_project_file(self, request: web.Request) -> web.Response:
        """In this order, so that a paired device can fill neither memory nor the disk: the
        announced size; the one upload lock; the backend's own limits; and only then the body."""
        length = request.content_length
        if length is None:
            raise UserError(MSG_UPLOAD_LENGTH, 411)
        if length > MAX_UPLOAD_BODY:
            raise UserError(MSG_UPLOAD_TOO_LARGE, 413)
        project_id = _project_id(request)
        if self.upload_lock.locked():
            raise UserError(MSG_UPLOAD_BUSY, 409)
        async with self.upload_lock:
            # base64 makes 4 characters of 3 bytes: the file is at most this large.
            self.backend.check_project_upload(project_id, min(MAX_PROJECT_FILE_BYTES, length * 3 // 4))
            try:
                body = await asyncio.wait_for(read_json_object(request, MAX_UPLOAD_BODY), UPLOAD_SECONDS)
            except asyncio.TimeoutError:
                raise UserError(MSG_UPLOAD_SLOW, 408) from None
            name, encoded = body.get("name"), body.get("data")
            if not isinstance(name, str) or not name.strip() or len(name) > MAX_UPLOAD_NAME:
                raise UserError(MSG_UPLOAD_NAME, 400)
            if not isinstance(encoded, str):
                raise UserError(MSG_UPLOAD_DATA, 400)
            del body
            try:
                data = await asyncio.to_thread(base64.b64decode, encoded, validate=True)
            except (binascii.Error, ValueError):
                raise UserError(MSG_UPLOAD_DATA, 400) from None
            del encoded
            if not data:
                raise UserError(MSG_UPLOAD_EMPTY, 400)
            if len(data) > MAX_PROJECT_FILE_BYTES:
                raise UserError(MSG_UPLOAD_TOO_LARGE, 413)
            added = await self.backend.add_project_file(project_id, name, data,
                                                        added_by=_caller(request[AUTH_RESULT]))
        return json_response(added, status=201)

    async def delete_project_file(self, request: web.Request) -> web.Response:
        await self.backend.delete_project_file(_project_id(request), _file_id(request),
                                               by=_caller(request[AUTH_RESULT]))
        return _ok()

    async def project_file_text(self, request: web.Request) -> web.Response:
        project_id, file_id = _project_id(request), _file_id(request)
        offset = _strict_int_query(request, "offset", 0, 0)
        limit = _strict_int_query(request, "limit", FILE_TEXT_LIMIT, 1, FILE_TEXT_MAX)
        return json_response(await self.backend.project_file_text(project_id, file_id, offset, limit))

    async def download_project_file(self, request: web.Request) -> web.StreamResponse:
        path, name = self.backend.project_file_path(_project_id(request), _file_id(request))
        found = await asyncio.to_thread(_find_download, path)
        if found is None:
            raise UserError(MSG_FILE_GONE, 404)
        request[SANDBOXED] = True
        return web.FileResponse(found, headers=download_headers(name))

    # -- threads: chats of a project that work by themselves -----------------

    async def project_chat(self, request: web.Request) -> web.Response:
        """The project's own chat (made when there is none yet)."""
        chat = await self.backend.project_chat(_project_id(request), by=_caller(request[AUTH_RESULT]))
        return self._chat(request, chat)

    async def start_thread(self, request: web.Request) -> web.Response:
        project_id = _project_id(request)
        body = await read_json_object(request, MAX_JSON_BODY)
        title = _opt_str(body, "title", 500) or ""
        task = _opt_str(body, "task", MAX_PROMPT) or ""
        if not task.strip():
            raise UserError("Say what the thread should do.", 400)
        chat = await self.backend.start_thread(project_id, title, task, by=_caller(request[AUTH_RESULT]))
        return self._chat(request, chat, status=201)

    async def thread_action(self, request: web.Request) -> web.Response:
        chat_id = _chat_id(request)
        body = await read_json_object(request, MAX_JSON_BODY)
        action = body.get("action")
        if action not in ("stop", "resume", "done", "answer"):
            raise UserError("“action” must be stop, resume, done or answer.", 400)
        answer = _opt_str(body, "answer", MAX_CONTENT) or ""
        chat = await self.backend.thread_action(chat_id, action, answer=answer, by=_caller(request[AUTH_RESULT]))
        return self._chat(request, chat)

    # -- artifacts ---------------------------------------------------------

    async def artifacts(self, request: web.Request) -> web.Response:
        chat_id, project_id = request.query.get("chat", ""), request.query.get("project", "")
        for value in (chat_id, project_id):
            if value and not _CHAT_ID_RE.match(value):
                raise UserError(MSG_ARTIFACT_GONE, 404)
        found = await self.backend.artifacts(chat_id=chat_id, project_id="" if chat_id else project_id)
        return json_response({"artifacts": found})

    async def get_artifact(self, request: web.Request) -> web.Response:
        return json_response(await self.backend.get_artifact(_artifact_id(request)))

    async def save_artifact(self, request: web.Request) -> web.Response:
        artifact_id = _artifact_id(request)
        body = await read_json_object(request, MAX_ARTIFACT_BODY)
        content = body.get("content")
        if not isinstance(content, str):
            raise UserError("“content” must be text.", 400)
        return json_response(await self.backend.save_artifact(artifact_id, content,
                                                              by=_caller(request[AUTH_RESULT])), status=201)

    async def rename_artifact(self, request: web.Request) -> web.Response:
        artifact_id = _artifact_id(request)
        body = await read_json_object(request, MAX_JSON_BODY)
        title = _opt_str(body, "title", 500)
        if title is None or not title.strip():
            raise UserError("Give the artifact a title.", 400)
        return json_response(await self.backend.rename_artifact(artifact_id, title))

    async def delete_artifact(self, request: web.Request) -> web.Response:
        await self.backend.delete_artifact(_artifact_id(request))
        return _ok()

    async def view_artifact(self, request: web.Request) -> web.Response:
        """The live preview of one version: a document for a frame of Architect's own page."""
        summary, version = await self.backend.artifact_version(_artifact_id(request), _version_number(request))
        document = artifacts_mod.view_document(summary.get("kind", ""), version.get("content", ""))
        if document is None:
            raise UserError("This kind of artifact has no live preview.", 404)
        request[ARTIFACT_VIEW] = True
        return web.Response(text=document, content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    async def download_artifact(self, request: web.Request) -> web.Response:
        summary, version = await self.backend.artifact_version(_artifact_id(request), _version_number(request))
        name = artifacts_mod.file_name(summary.get("title", ""), summary.get("language", ""), summary.get("kind", ""))
        request[SANDBOXED] = True
        return web.Response(body=version.get("content", "").encode("utf-8"), headers=download_headers(name))

    # -- memory ------------------------------------------------------------
    #
    # /api/memory is Architect's own memory; /api/projects/{id}/memory is a project's.

    async def memory(self, request: web.Request) -> web.Response:
        return json_response(await self.backend.memory(_memory_scope(request),
                                                       from_pc=request[AUTH_RESULT].from_pc))

    async def memory_note(self, request: web.Request) -> web.Response:
        return json_response(await self.backend.memory_note(_memory_scope(request), _note_id(request)))

    async def create_memory_note(self, request: web.Request) -> web.Response:
        scope = _memory_scope(request)
        body = await read_json_object(request, MAX_JSON_BODY)
        name = _opt_str(body, "name", 500)
        if name is None or not name.strip():
            raise UserError("Give the note a name.", 400)
        text = _opt_str(body, "text", MAX_NOTE_BODY) or ""
        return json_response(await self.backend.save_memory_note(scope, None, name=name, text=text), status=201)

    async def update_memory_note(self, request: web.Request) -> web.Response:
        scope, note = _memory_scope(request), _note_id(request)
        body = await read_json_object(request, MAX_JSON_BODY)
        name = _opt_str(body, "name", 500)
        text = _opt_str(body, "text", MAX_NOTE_BODY)
        return json_response(await self.backend.save_memory_note(scope, note, name=name, text=text))

    async def delete_memory_note(self, request: web.Request) -> web.Response:
        await self.backend.delete_memory_note(_memory_scope(request), _note_id(request))
        return _ok()

    async def clear_memory(self, request: web.Request) -> web.Response:
        await self.backend.clear_memory(_memory_scope(request))
        return _ok()

    async def export_memory(self, request: web.Request) -> web.Response:
        scope = _memory_scope(request)
        text = await self.backend.export_memory(scope)
        request[SANDBOXED] = True
        name = "Architect memory.md" if scope == "app" else "Project memory.md"
        return web.Response(body=text.encode("utf-8"), headers=download_headers(name))

    # -- web search --------------------------------------------------------

    async def web_status(self, request: web.Request) -> web.Response:
        return json_response(await self.backend.web_status())

    async def web_test(self, request: web.Request) -> web.Response:
        # A live query to every search service, with the PC's address: the owner's own decision.
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_WEB_TEST)
        return json_response(await self.backend.web_test())

    # -- voice typing (Architect 2.2) -----------------------------------------
    #
    # Every paired device may dictate and start the one-time download (a fixed program from
    # whisper.cpp's releases, checked against GitHub's checksum, like a model download). Where it
    # runs (voiceDevice) and removing it are for the PC only. A dictation belongs to the device
    # that started it.

    async def install_voice(self, request: web.Request) -> web.Response:
        await self.backend.install_voice()
        return _ok(202)

    async def cancel_voice_install(self, request: web.Request) -> web.Response:
        await self.backend.cancel_voice_install()
        return _ok()

    async def remove_voice(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_VOICE)
        await self.backend.remove_voice()
        return _ok()

    # -- voice conversations (Architect 2.2): Architect's voice -------------------
    #
    # Every paired device may hear Architect speak and start the one-time download (Kokoro, from
    # sherpa-onnx's releases, checked against a fixed checksum). Removing it is for the PC only.

    async def speak(self, request: web.Request) -> web.Response:
        body = await read_json_object(request, MAX_JSON_BODY)
        text = body.get("text")
        opts = {k: body.get(k, "") for k in ("voice", "language", "speed")}
        if (not isinstance(text, str) or not text.strip() or len(text) > 4000
                or not all(isinstance(v, str) and len(v) <= 40 for v in opts.values())):
            raise UserError(MSG_SPEAK, 400)
        wav = await self.backend.speak(text, **opts)
        return web.Response(body=wav, content_type="audio/wav", headers={"Cache-Control": "no-store"})

    async def warm_speech(self, request: web.Request) -> web.Response:
        await read_json_object(request, MAX_JSON_BODY)
        await self.backend.warm_speech()
        return _ok()

    async def install_speech(self, request: web.Request) -> web.Response:
        body = await read_json_object(request, MAX_JSON_BODY)
        language = body.get("language", "")
        if not isinstance(language, str) or len(language) > 10:
            raise UserError("“language” must be a language code such as “es”.", 400)
        await self.backend.install_speech(language)
        return _ok(202)

    async def cancel_speech_install(self, request: web.Request) -> web.Response:
        await self.backend.cancel_speech_install()
        return _ok()

    async def remove_speech(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_SPEECH)
        await self.backend.remove_speech()
        return _ok()

    @staticmethod
    def _owner(request: web.Request) -> str:
        r = request[AUTH_RESULT]
        return r.device_id or ("pc" if r.from_pc else "local")

    @staticmethod
    def _dictation_id(request: web.Request) -> str:
        did = request.match_info.get("id", "")
        if not _DICTATION_ID_RE.match(did):
            raise UserError(MSG_DICTATION_GONE, 404)
        return did

    async def dictation_open(self, request: web.Request) -> web.Response:
        await read_json_object(request, MAX_JSON_BODY)
        return json_response(await self.backend.dictation_open(self._owner(request)), status=201)

    async def dictation_audio(self, request: web.Request) -> web.Response:
        did = self._dictation_id(request)
        body = await read_json_object(request, MAX_AUDIO_BODY)
        seq, audio, final = body.get("seq"), body.get("audio", ""), body.get("final", False)
        if (isinstance(seq, bool) or not isinstance(seq, int) or not 1 <= seq <= 1_000_000
                or not isinstance(audio, str) or not isinstance(final, bool)):
            raise UserError(MSG_AUDIO, 400)
        try:
            pcm = base64.b64decode(audio, validate=True)
        except (binascii.Error, ValueError):
            raise UserError(MSG_AUDIO, 400) from None
        return json_response(await self.backend.dictation_audio(did, self._owner(request), seq, pcm, final=final))

    async def dictation_cancel(self, request: web.Request) -> web.Response:
        did = self._dictation_id(request)
        await self.backend.dictation_cancel(did, self._owner(request))
        return _ok()

    # -- screen control and the test report --------------------------------
    #
    # There is no route that approves an action: that exists only on the PC's own bar.

    async def stop_screen(self, request: web.Request) -> web.Response:
        await self.backend.stop_screen()  # anyone who may use Architect may stop it; never locked
        return _ok()

    async def screen_check(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_SCREEN)
        return json_response(await self.backend.screen_check())

    async def screen_test(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_SCREEN)
        return json_response(await self.backend.screen_test())

    async def delete_screenshots(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_SHOTS_DELETE)
        await self.backend.delete_screenshots()
        return _ok()

    async def screenshot(self, request: web.Request) -> web.StreamResponse:
        """A screenshot of a screen run: for a page of Architect on the PC and nobody else. A
        program on the PC that is handed the address (llama-server fetching a picture, a
        script) is "the PC" too, but it does not send ``Sec-Fetch-Site: same-origin``; and a
        page of another site cannot send it."""
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_SHOTS)
        if single_header(request, "Sec-Fetch-Site") != "same-origin":
            raise UserError(MSG_PC_ONLY_SHOTS, 403)
        chat_id = _chat_id(request)
        run_id = request.match_info.get("run", "")
        name = _SHOT_NAME_RE.match(request.match_info.get("name", ""))
        if not _SHOT_RUN_RE.match(run_id) or name is None:
            raise UserError(MSG_SHOT_GONE, 404)
        path = self.backend.screenshot_path(chat_id, run_id, int(name.group(1)))
        found = await asyncio.to_thread(_find_shot, path, chat_id, run_id)
        if found is None:
            raise UserError(MSG_SHOT_GONE, 404)
        return web.FileResponse(found, headers={"Content-Type": "image/jpeg", "Cache-Control": "no-store"})

    async def diagnose(self, request: web.Request) -> web.Response:
        _require_pc(request[AUTH_RESULT], MSG_PC_ONLY_DIAGNOSE)
        return json_response(await self.backend.diagnose())  # stays open while the checks run (minutes)

    async def not_found(self, request: web.Request) -> web.Response:
        raise UserError("Not found.", 404)


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_app(backend: Backend, *, port: int, devices_path: Path, web_dir: Path, version: str,
               auth: Optional[Auth] = None, clock: Callable[[], float] = time.time) -> web.Application:
    """The main gateway app: API, ``/v1`` proxy and the web app.

    ``auth`` lets the main and classic apps share one Auth (the Gateway does
    this); by default a new one is made from ``devices_path`` and ``clock``."""
    if auth is None:
        auth = Auth(Path(devices_path), require_login=require_login_from(backend), clock=clock)
    state = GatewayState(backend=backend, auth=auth, web_dir=Path(os.path.realpath(web_dir)),
                         version=version, port=int(port))
    app = web.Application(middlewares=[error_middleware, _auth_middleware], client_max_size=MAX_SEND_BODY)
    app[STATE_KEY] = state
    app[proxy.AUTH_KEY] = auth  # lets the /v1 proxy end streams of revoked devices
    proxy.setup_upstream(app)
    app.on_response_prepare.append(_on_prepare)
    app.on_cleanup.append(_on_cleanup)

    api = _Api(state)
    r = app.router
    r.add_get("/api/ping", api.ping, name="public:ping")
    r.add_get("/api/auth", api.auth_info, name="public:auth")
    r.add_post("/api/pair", api.pair, name=ROUTE_PAIR)

    r.add_post("/api/logout", api.logout, name=ROUTE_LOGOUT)
    r.add_get("/api/devices", api.devices)
    r.add_patch("/api/devices", api.rename_device)
    r.add_delete("/api/devices", api.delete_device)
    r.add_post("/api/devices/pair-code", api.pair_code)

    r.add_get("/api/status", api.status)
    r.add_get("/api/events", api.events, allow_head=False)
    r.add_get("/api/hardware", api.hardware)
    r.add_get("/api/logs", api.logs)

    r.add_get("/api/models", api.models)
    r.add_delete("/api/models", api.delete_model)
    r.add_post("/api/models/select", api.select_model)
    r.add_post("/api/models/unload", api.unload_model)
    r.add_post("/api/models/settings", api.model_settings)
    r.add_post("/api/models/rescan", api.rescan)
    r.add_post("/api/models/find", api.find_models)
    r.add_post("/api/models/find/cancel", api.cancel_find_models)
    r.add_post("/api/folders/list", api.list_folder)
    r.add_post("/api/models/download", api.download)
    r.add_post("/api/models/download/cancel", api.cancel_download)
    r.add_get("/api/catalog", api.catalog)

    r.add_get("/api/chats", api.chats)
    r.add_post("/api/chats", api.create_chat)
    r.add_get("/api/chats/{id}", api.get_chat)
    r.add_patch("/api/chats/{id}", api.update_chat)
    r.add_delete("/api/chats/{id}", api.delete_chat)
    r.add_post("/api/chats/{id}/send", api.send)
    r.add_post("/api/chats/{id}/regenerate", api.regenerate)
    r.add_post("/api/chats/{id}/messages/{message}/edit", api.edit_message)
    r.add_delete("/api/chats/{id}/messages/{message}", api.delete_message)
    r.add_post("/api/chats/{id}/messages/{message}/version", api.show_version)
    r.add_put("/api/chats/{id}/messages/{message}/reaction", api.react)
    r.add_post("/api/chats/{id}/stop", api.stop, name=ROUTE_CHAT_STOP)
    r.add_post("/api/chats/{id}/queue", api.queue_message)
    r.add_patch("/api/chats/{id}/queue/{item}", api.edit_queued)
    r.add_delete("/api/chats/{id}/queue/{item}", api.remove_queued)
    r.add_post("/api/chats/{id}/queue/{item}/send", api.send_queued_now)
    r.add_get("/api/chats/{id}/stream", api.chat_stream, allow_head=False)
    r.add_get("/api/chats/{id}/shots/{run}/{name}", api.screenshot, allow_head=False)

    r.add_get("/api/projects", api.projects)
    r.add_post("/api/projects", api.create_project)
    r.add_get("/api/projects/{id}", api.get_project)
    r.add_patch("/api/projects/{id}", api.update_project)
    r.add_delete("/api/projects/{id}", api.delete_project)
    r.add_post("/api/projects/{id}/files", api.add_project_file)
    r.add_delete("/api/projects/{id}/files/{file}", api.delete_project_file)
    r.add_get("/api/projects/{id}/files/{file}/text", api.project_file_text)
    r.add_get("/api/projects/{id}/files/{file}/download", api.download_project_file, allow_head=False)

    r.add_post("/api/projects/{id}/chat", api.project_chat)
    r.add_post("/api/projects/{id}/threads", api.start_thread)
    r.add_post("/api/chats/{id}/thread", api.thread_action)

    r.add_get("/api/artifacts", api.artifacts)
    r.add_get("/api/artifacts/{id}", api.get_artifact)
    r.add_patch("/api/artifacts/{id}", api.rename_artifact)
    r.add_delete("/api/artifacts/{id}", api.delete_artifact)
    r.add_post("/api/artifacts/{id}/versions", api.save_artifact)
    r.add_get("/api/artifacts/{id}/versions/{n}/view", api.view_artifact, allow_head=False)
    r.add_get("/api/artifacts/{id}/versions/{n}/download", api.download_artifact, allow_head=False)

    r.add_get("/api/memory", api.memory)
    r.add_delete("/api/memory", api.clear_memory)
    r.add_get("/api/memory/export", api.export_memory, allow_head=False)
    r.add_post("/api/memory/notes", api.create_memory_note)
    r.add_get("/api/memory/notes/{note}", api.memory_note)
    r.add_patch("/api/memory/notes/{note}", api.update_memory_note)
    r.add_delete("/api/memory/notes/{note}", api.delete_memory_note)
    r.add_get("/api/projects/{id}/memory", api.memory)
    r.add_delete("/api/projects/{id}/memory", api.clear_memory)
    r.add_get("/api/projects/{id}/memory/export", api.export_memory, allow_head=False)
    r.add_post("/api/projects/{id}/memory/notes", api.create_memory_note)
    r.add_get("/api/projects/{id}/memory/notes/{note}", api.memory_note)
    r.add_patch("/api/projects/{id}/memory/notes/{note}", api.update_memory_note)
    r.add_delete("/api/projects/{id}/memory/notes/{note}", api.delete_memory_note)

    r.add_get("/api/web/status", api.web_status)
    r.add_post("/api/web/test", api.web_test)

    r.add_post("/api/screen/stop", api.stop_screen, name=ROUTE_SCREEN_STOP)
    r.add_post("/api/screen/check", api.screen_check)
    r.add_post("/api/screen/test", api.screen_test)
    r.add_delete("/api/screen/shots", api.delete_screenshots)
    r.add_post("/api/diagnose", api.diagnose)

    r.add_get("/api/settings", api.get_settings)
    r.add_put("/api/settings", api.put_settings)
    r.add_post("/api/voice/install", api.install_voice)
    r.add_post("/api/voice/install/cancel", api.cancel_voice_install)
    r.add_delete("/api/voice", api.remove_voice)
    r.add_post("/api/dictation", api.dictation_open)
    r.add_post("/api/dictation/{id}/audio", api.dictation_audio)
    r.add_delete("/api/dictation/{id}", api.dictation_cancel)
    r.add_post("/api/speech", api.speak)
    r.add_post("/api/speech/warm", api.warm_speech)
    r.add_post("/api/speech/install", api.install_speech)
    r.add_post("/api/speech/install/cancel", api.cancel_speech_install)
    r.add_delete("/api/speech", api.remove_speech)
    r.add_get("/api/engine", api.engine)
    r.add_post("/api/engine/install", api.install_engine)
    r.add_post("/api/server/restart", api.restart_server)
    r.add_get("/api/app-update", api.app_update)
    r.add_post("/api/app-update/check", api.check_app_update)
    r.add_post("/api/app-update/install", api.install_app_update)
    r.add_post("/api/app-update/rollback", api.rollback_app_update)
    r.add_post("/api/app-update/skip", api.skip_app_update)
    r.add_get("/api/remote", api.remote)
    r.add_post("/api/remote", api.set_remote)
    r.add_get("/api/machines", api.machines)
    r.add_post("/api/machines", api.add_machine)
    r.add_post("/api/machines/search", api.search_machines)
    r.add_post("/api/machines/pairing", api.machine_pairing)
    r.add_delete("/api/machines/pairing", api.end_machine_pairing)
    r.add_delete("/api/machines/cache", api.clear_machine_cache)
    r.add_delete("/api/machines/users/{id}", api.forget_machine_user)
    r.add_patch("/api/machines/{id}", api.update_machine)
    r.add_delete("/api/machines/{id}", api.remove_machine)

    r.add_route("*", "/api", api.not_found)
    r.add_route("*", "/api/{tail:.*}", api.not_found)
    r.add_route("*", "/v1", api.not_found)
    r.add_route("*", "/v1/{tail:.*}", proxy.v1_handler(backend))
    r.add_get("/{tail:.*}", _serve_static, name=ROUTE_WEB)
    return app


# ---------------------------------------------------------------------------
# Gateway (listeners)
# ---------------------------------------------------------------------------


def _normalize_host(host: object) -> str:
    if not isinstance(host, str):
        raise ValueError(f"not an IP address: {host!r}")
    try:
        return str(ipaddress.ip_address(host.strip().strip("[]")))
    except ValueError:
        raise ValueError(f"not an IP address: {host!r}") from None


class Gateway:
    """Runs the main app on 127.0.0.1:``port`` (plus optional extra hosts) and
    the classic Llama Chat proxy on 127.0.0.1:``classic_port``."""

    def __init__(self, backend: Backend, *, port: int, classic_port: int, devices_path: Path, web_dir: Path,
                 version: str):
        self.backend = backend
        self.port = int(port)
        self.classic_port = int(classic_port)
        self.devices_path = Path(devices_path)
        self.web_dir = Path(web_dir)
        self.version = version
        self.auth = Auth(self.devices_path, require_login=require_login_from(backend))
        self.app: Optional[web.Application] = None
        self.classic_app: Optional[web.Application] = None
        self.classic_running = False
        self._runner: Optional[web.AppRunner] = None
        self._classic_runner: Optional[web.AppRunner] = None
        self._loopback_site: Optional[web.TCPSite] = None
        self._extra_sites: dict[str, web.TCPSite] = {}
        self._extra_hosts: list[str] = []
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        """Bind 127.0.0.1:port (raises OSError if it is taken) and the classic
        UI on 127.0.0.1:classic_port (if that port is taken, a warning is
        logged and only the classic UI is unavailable)."""
        async with self._lock:
            if self._runner is not None:
                return
            app = create_app(self.backend, port=self.port, devices_path=self.devices_path, web_dir=self.web_dir,
                             version=self.version, auth=self.auth)
            runner = web.AppRunner(app, handle_signals=False, shutdown_timeout=SHUTDOWN_TIMEOUT)
            await runner.setup()
            site = web.TCPSite(runner, LOOPBACK, self.port)
            try:
                await site.start()
            except OSError:
                await runner.cleanup()
                raise
            if self.port == 0:
                self.port = int(runner.addresses[0][1])
                app[STATE_KEY].port = self.port
            self.app, self._runner, self._loopback_site = app, runner, site
            await self._start_classic()
            if self._extra_hosts:
                try:
                    await self._apply_extra_hosts()
                except OSError as exc:
                    log.warning("The Home Wi-Fi listener is unavailable: %s", exc)
            log.info("Architect gateway listening on %s", self.local_url())

    async def _start_classic(self) -> None:
        classic = proxy.create_classic_app(self.backend, auth=self.auth)
        runner = web.AppRunner(classic, handle_signals=False, shutdown_timeout=SHUTDOWN_TIMEOUT)
        await runner.setup()
        try:
            await web.TCPSite(runner, LOOPBACK, self.classic_port).start()
        except OSError as exc:
            log.warning("Classic Llama Chat is unavailable: port %s is in use (%s)", self.classic_port, exc)
            await runner.cleanup()
            return
        if self.classic_port == 0:
            self.classic_port = int(runner.addresses[0][1])
        self.classic_app, self._classic_runner, self.classic_running = classic, runner, True

    async def set_extra_hosts(self, hosts: list[str]) -> None:
        """Extra listen addresses for the main app (e.g. ``["0.0.0.0"]`` in
        "Home Wi-Fi only" mode; ``[]`` to stop). Idempotent; may be called before
        start(). Raises ValueError for non-IP hosts and OSError if a host
        can't be bound (the loopback listener keeps working)."""
        wanted: list[str] = []
        for h in hosts:
            n = _normalize_host(h)
            if n != LOOPBACK and n not in wanted:
                wanted.append(n)
        async with self._lock:
            self._extra_hosts = wanted
            if self._runner is not None:
                await self._apply_extra_hosts()

    async def _bind(self, host: str) -> web.TCPSite:
        assert self._runner is not None
        site = web.TCPSite(self._runner, host, self.port)
        await site.start()
        return site

    async def _restore_loopback(self) -> None:
        if self._loopback_site is not None:
            return
        for attempt in range(10):
            try:
                self._loopback_site = await self._bind(LOOPBACK)
                return
            except OSError:
                if attempt == 9:
                    raise
                await asyncio.sleep(0.2)

    async def _apply_extra_hosts(self) -> None:
        wanted = set(self._extra_hosts)
        for host in list(self._extra_sites):
            if host not in wanted:
                await self._extra_sites.pop(host).stop()
                if host == "0.0.0.0":
                    await self._restore_loopback()
        for host in self._extra_hosts:
            if host in self._extra_sites:
                continue
            try:
                self._extra_sites[host] = await self._bind(host)
                continue
            except OSError as exc:
                error: OSError = exc
            if host == "0.0.0.0" and self._loopback_site is not None:
                # Some systems (Linux) won't let a wildcard listener share the
                # port with our loopback one; the wildcard one serves both.
                await self._loopback_site.stop()
                self._loopback_site = None
                try:
                    self._extra_sites[host] = await self._bind(host)
                    continue
                except OSError as exc:
                    error = exc
                    await self._restore_loopback()
            log.warning("Could not listen on %s:%s: %s", host, self.port, error)
            raise error

    async def stop(self) -> None:
        """Stop all listeners and save pending device changes. Idempotent."""
        async with self._lock:
            for runner in (self._classic_runner, self._runner):
                if runner is not None:
                    try:
                        await runner.cleanup()
                    except Exception:  # pragma: no cover - defensive
                        log.exception("Error while stopping the gateway")
            self._runner = self._classic_runner = None
            self._loopback_site = None
            self._extra_sites.clear()
            self.classic_running = False
            await self.auth.close()

    def local_url(self) -> str:
        """``http://127.0.0.1:<port>/``."""
        return f"http://{LOOPBACK}:{self.port}/"

    def classic_url(self) -> str:
        """``http://127.0.0.1:<classic_port>/`` (llama.cpp's own UI)."""
        return f"http://{LOOPBACK}:{self.classic_port}/"

    def new_pair_code(self, urls: list[str]) -> PairCode:
        """A new pairing code (for the tray / PC UI). ``urls`` = remote URLs,
        best first (``Backend.remote_urls()``)."""
        return make_pair_code(self.auth, urls, self.local_url())
