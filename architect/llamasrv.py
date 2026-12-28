"""Run llama.cpp's ``llama-server`` in router mode and talk to it.

* ``write_preset`` / ``build_args``: the preset INI that lists the models and their options
  (``--models-preset``). llama.cpp reads values up to ``;`` or ``#``, so such values are refused.
* ``RingLog``: the server's recent output, kept in memory and mirrored to a rotating file.
* ``Supervisor``: starts the router (hidden window, own Job Object), waits for ``/health``,
  checks that the program listening on the port is the one it started (``listener_owner``)
  before any request carries the key, restarts it after a crash and stops it (unloading models
  first).
* ``RouterClient``: the router's model endpoints, its ``/models/sse`` event stream, streamed
  chat completions (with tool calls), and what a loaded model says about itself: ``props``,
  ``tokenize``, ``count_tokens``.
* ``ModelCaps`` / ``parse_caps``: what a model can do, read from its ``/props`` answer.
* ``effort_choices`` / ``effort_fields``: the thinking ("effort") levels a model offers and the
  request fields of each, for the picker in the message box.

See docs/dev/research/llamacpp-server.md for the router's endpoints and JSON shapes.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import logging
import math
import os
import re
import secrets
import shlex
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from architect import procutil
from architect.config import write_bytes_atomic
from architect.schema import EFFORTS, MessageStats, ModelSettings, UserError

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"

# ---------------------------------------------------------------------------
# Preset INI
# ---------------------------------------------------------------------------

# Characters llama.cpp's INI parser (common/preset.cpp) can't carry inside a value: ';' and '#'
# start a comment (even without a space before them) and line breaks end the line. Brackets
# are ordinary characters inside a value; only a section name can't hold them.
_INI_FORBIDDEN = {";": "';'", "#": "'#'", "\r": "a line break", "\n": "a line break"}
_INI_FORBIDDEN_NAME = {**_INI_FORBIDDEN, "[": "'['", "]": "']'"}
_INI_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]*\Z")
_PATH_HELP = "Rename the file or folder so the path has none of these characters: ; #"


@dataclass
class PresetEntry:
    """One ``[section]`` of the preset INI, i.e. one model the router can load."""

    id: str  # section name = router model id
    model: str = ""  # absolute path of the first shard; "" for cache models
    mmproj: str = ""
    args: dict[str, str] = field(default_factory=dict)  # long option names without dashes


def _ini_problem(text: str, forbidden: Mapping[str, str] = _INI_FORBIDDEN) -> str:
    """Describe the first character llama.cpp's INI parser can't hold, or ""."""
    for ch in text:
        if ch in forbidden:
            return forbidden[ch]
        if ord(ch) < 32 and ch != "\t" or ord(ch) == 127:
            return "a control character"
        if 0xD800 <= ord(ch) <= 0xDFFF:
            return "a character that isn't valid text"
    return ""


def _fmt_number(x: float) -> str:
    """Short decimal text for a float ("0.7", "1", "1e-05")."""
    return format(x, ".6g")


def _ini_value(value: Any, where: str, key: str) -> str:
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, int):
        text = str(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{where}: the setting '{key}' is not a valid number.")
        text = _fmt_number(value)
    elif isinstance(value, (str, os.PathLike)):
        text = os.fspath(value)
    else:
        raise ValueError(f"{where}: the setting '{key}' must be text, not {type(value).__name__}.")
    problem = _ini_problem(text)
    if problem:
        if key in ("model", "mmproj"):
            raise ValueError(f"{where}: its file path contains {problem}, which llama.cpp can't read "
                             f"from its model list. {_PATH_HELP}")
        raise ValueError(f"{where}: the setting '{key}' contains {problem}, which llama.cpp can't read "
                         "from its model list.")
    if text != text.strip(" \t"):
        raise ValueError(f"{where}: the setting '{key}' starts or ends with a space, which llama.cpp "
                         "would drop.")
    return text


def _kv_lines(where: str, args: Mapping[str, Any]) -> list[str]:
    lines = []
    for key, value in args.items():
        if not isinstance(key, str) or not _INI_KEY.match(key) or key == "version":
            raise ValueError(f"{where}: '{key}' is not a valid llama.cpp option name.")
        lines.append(f"{key} = {_ini_value(value, where, key)}")
    return lines


def _canonical_section(name: str) -> str:
    """llama.cpp rewrites the ':TAG' of a section name to its canonical quant ("q4_k_m" -> "Q4_K_M")."""
    if ":" not in name:
        return name
    head, _, tag = name.rpartition(":")
    m = re.search(r"[-.]([A-Z0-9_]+)$", tag, re.IGNORECASE)
    return f"{head}:{(m.group(1) if m else tag).upper()}"


def _check_entry_id(entry_id: Any) -> str:
    if not isinstance(entry_id, str) or not entry_id:
        raise ValueError("A model in the list has no name, so llama.cpp can't list it.")
    problem = _ini_problem(entry_id, _INI_FORBIDDEN_NAME)
    where = f"Model {ascii(entry_id)}" if problem else f"Model '{entry_id}'"
    if entry_id == "*":
        raise ValueError("'*' is reserved for llama.cpp's global settings and can't be a model name.")
    if problem:
        raise ValueError(f"{where}: its name contains {problem}, which llama.cpp can't read from its "
                         "model list. Rename the file so its name has none of these characters: ; # [ ]")
    if entry_id != entry_id.strip():
        raise ValueError(f"{where}: its name starts or ends with a space, which llama.cpp would drop.")
    return entry_id


def write_preset(path: str | os.PathLike, global_args: Mapping[str, Any], entries: list[PresetEntry]) -> None:
    """Write llama-server's ``--models-preset`` INI file atomically.

    Layout: ``version = 1``, a ``[*]`` section with ``global_args``, then one section per entry
    sorted by id (``model``, ``mmproj``, then ``args``). Raises ValueError naming the entry when
    an id, key or value can't be represented: llama.cpp treats ``;`` and ``#`` as comments, so
    values must not contain ``;``, ``#``, line breaks or other control characters (and section
    names no ``[ ]``); duplicate ids are refused too. The file
    is UTF-8 without a BOM and is not touched when a ValueError is raised.
    """
    lines = ["version = 1", "", "[*]"]
    lines += _kv_lines("Global llama.cpp settings", global_args or {})
    for e in entries:
        _check_entry_id(e.id)
    seen: dict[str, str] = {}
    for e in sorted(entries, key=lambda x: x.id):
        canon = _canonical_section(e.id)
        if canon in seen:
            raise ValueError(f"Model '{e.id}': two models in the list have the same name ('{seen[canon]}' and "
                             f"'{e.id}').")
        seen[canon] = e.id
        if canon != e.id:
            log.warning("llama.cpp will list the preset model %r as %r", e.id, canon)
        lines += ["", *_entry_lines(e)]
    data = "\n".join(lines) + "\n"
    write_bytes_atomic(path, data.encode("utf-8"))


def _entry_lines(e: PresetEntry) -> list[str]:
    """The ``[section]`` and its lines for one entry; ValueError naming the entry if it can't be
    written."""
    _check_entry_id(e.id)
    where = f"Model '{e.id}'"
    lines = [f"[{e.id}]"]
    args = dict(e.args or {})
    for key, value in (("model", e.model), ("mmproj", e.mmproj)):
        if value:
            if key in args:
                raise ValueError(f"{where}: '{key}' is given twice.")
            lines.append(f"{key} = {_ini_value(value, where, key)}")
    return lines + _kv_lines(where, args)


def check_preset_entry(entry: PresetEntry) -> None:
    """Raise ValueError (plain English, naming the model) if ``entry`` can't be written into the
    preset file, so a caller can leave out just that model instead of failing the whole file."""
    _entry_lines(entry)


def _as_int(value: Any) -> int | None:
    """An int from JSON-ish input (int, integral float, digit string); None otherwise."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value == int(value):
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
        return int(value)
    return None


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


_SAMPLING = (("temperature", "temp"), ("topP", "top-p"), ("topK", "top-k"), ("minP", "min-p"),
             ("presencePenalty", "presence-penalty"))
AUTO_CTX_GPU_MAX = 16384
MAX_GPU_LAYERS = 9999
INT_MAX = 2 ** 31 - 1  # llama.cpp reads integer options with std::stoi


def build_args(s: ModelSettings, backend: str, context_max: int, has_gpu: bool, auto_ctx: int) -> dict[str, str]:
    """Translate a model's settings into preset options (long flag names without dashes).

    Context (``contextSize``): Auto (0/None) on a GPU leaves ``c`` unset so ``--fit`` picks it, with
    ``fit-ctx`` = min(16384, context_max) as the floor; Auto without a GPU (or with the CPU build)
    sets ``c`` = ``auto_ctx``. -1 means the model's maximum (``c`` = "0"), > 0 is used as is.
    ``gpuLayers`` "all" or digits -> ``n-gpu-layers`` ("" and "auto" leave it to llama.cpp).
    ``thinking`` on/off -> ``reasoning``. Sampling knobs map to temp/top-p/top-k/min-p/
    presence-penalty. ``vision`` False -> ``no-mmproj`` = "true" (the caller also omits mmproj).
    Invalid values are ignored, so llama.cpp's defaults apply.
    """
    s = s or {}
    out: dict[str, str] = {}
    gpu = bool(has_gpu) and str(backend or "").strip().lower() != "cpu"
    cmax = _as_int(context_max) or 0
    cmax = cmax if cmax > 0 else 0

    ctx = _as_int(s.get("contextSize"))
    if ctx is None or ctx == 0 or ctx < -1:
        if gpu:
            out["fit-ctx"] = str(min(AUTO_CTX_GPU_MAX, cmax or AUTO_CTX_GPU_MAX))
        else:
            a = _as_int(auto_ctx) or 0
            out["c"] = str(a if a > 0 else min(8192, cmax or 8192))
    elif ctx == -1:
        out["c"] = "0"
    else:
        out["c"] = str(ctx)

    gl = s.get("gpuLayers")
    if isinstance(gl, int) and not isinstance(gl, bool) and gl >= 0:
        gl = str(gl)
    if isinstance(gl, str):
        gl = gl.strip().lower()
        if gl == "all":
            out["n-gpu-layers"] = "all"
        elif gl.isascii() and gl.isdigit() and len(gl) <= 9:
            # llama.cpp parses this with std::stoi; no model has more layers than this
            out["n-gpu-layers"] = str(min(int(gl), MAX_GPU_LAYERS))

    thinking = s.get("thinking")
    if isinstance(thinking, str) and thinking.strip().lower() in ("on", "off"):
        out["reasoning"] = thinking.strip().lower()

    for key, flag in _SAMPLING:
        num = _as_float(s.get(key))
        if num is None:
            continue
        out[flag] = str(int(num)) if key == "topK" else _fmt_number(num)

    if s.get("vision") is False:
        out["no-mmproj"] = "true"
    return out


# ---------------------------------------------------------------------------
# Server output log
# ---------------------------------------------------------------------------

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _clean_line(line: str) -> str:
    """One display line: drop colour codes, keep what a terminal would show after a '\\r'."""
    line = _ANSI.sub("", line.rstrip("\r"))
    if "\r" in line:
        parts = [p for p in line.split("\r") if p.strip()]
        line = parts[-1] if parts else ""
    return line


class RingLog:
    """Thread-safe buffer of the last ``lines`` lines, optionally mirrored to a file.

    The file rotates at ``max_bytes`` (5 MB) keeping ``backups`` (3) old files (``.1`` newest).
    File problems never raise: the mirror is switched off and a warning is logged.
    """

    MAX_BYTES = 5 * 1024 * 1024
    BACKUPS = 3
    MAX_LINE = 16 * 1024

    def __init__(self, lines: int = 2000, file_path: str | None = None):
        self._lines: deque[str] = deque(maxlen=max(1, int(lines)))
        self._lock = threading.Lock()
        self.file_path = os.fspath(file_path) if file_path else None
        self.max_bytes = self.MAX_BYTES
        self.backups = self.BACKUPS
        self._fh: Any = None
        self._size = 0
        self._file_failed = False

    def write(self, line: str) -> None:
        """Add a line (text with line breaks is split into several lines)."""
        text = line if isinstance(line, str) else str(line)
        parts = text.split("\n")
        if len(parts) > 1 and parts[-1] == "":
            parts.pop()
        with self._lock:
            for part in parts:
                part = _clean_line(part)
                if len(part) > self.MAX_LINE:
                    part = part[: self.MAX_LINE] + " [...]"
                self._lines.append(part)
                if self.file_path and not self._file_failed:
                    self._write_file(part)

    def tail(self, n: int = 500) -> str:
        """The last ``n`` lines joined with newlines ("" when n <= 0)."""
        try:
            n = int(n)
        except (TypeError, ValueError):
            n = 500
        if n <= 0:
            return ""
        with self._lock:
            count = len(self._lines)
            items = [self._lines[i] for i in range(max(0, count - n), count)]
        return "\n".join(items)

    def close(self) -> None:
        """Close the mirror file (it is reopened by the next write)."""
        with self._lock:
            self._close_file()

    # -- file mirror (called with the lock held) --

    def _close_file(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    def _open_file(self, truncate: bool = False) -> None:
        assert self.file_path
        os.makedirs(os.path.dirname(os.path.abspath(self.file_path)), exist_ok=True)
        self._fh = open(self.file_path, "wb" if truncate else "ab")  # noqa: SIM115 - kept open
        self._size = self._fh.seek(0, os.SEEK_END)

    def _rotate(self) -> None:
        assert self.file_path
        self._close_file()
        base = self.file_path
        try:
            if self.backups > 0:
                for i in range(self.backups - 1, 0, -1):
                    if os.path.exists(f"{base}.{i}"):
                        os.replace(f"{base}.{i}", f"{base}.{i + 1}")
                os.replace(base, f"{base}.1")
            self._open_file(truncate=True)
        except OSError:
            # e.g. another program has an old log open on Windows: start the file over instead.
            self._open_file(truncate=True)

    def _write_file(self, text: str) -> None:
        try:
            if self._fh is None:
                self._open_file()
            data = (text + "\n").encode("utf-8", "replace")
            if self._size and self._size + len(data) > self.max_bytes:
                self._rotate()
            self._fh.write(data)
            self._fh.flush()
            self._size += len(data)
        except OSError as e:
            self._file_failed = True
            self._close_file()
            log.warning("Can't write the llama.cpp log to %s: %s", self.file_path, e)


# ---------------------------------------------------------------------------
# Supervisor
# ---------------------------------------------------------------------------

# Environment variables that would turn the router into a single-model server or move its API,
# and Architect's own GitHub token (engine.GITHUB_TOKEN_ENV), which llama-server has no use for.
_ENV_DROP = frozenset({"LLAMA_ARG_MODEL", "LLAMA_ARG_MODEL_URL", "LLAMA_ARG_HF_REPO", "LLAMA_ARG_DOCKER_REPO",
                       "LLAMA_ARG_API_PREFIX", "ARCHITECT_GITHUB_TOKEN"})
_KEY_FORMAT = re.compile(r"[A-Za-z0-9_\-]{32,256}\Z")

MSG_STARTING = "Starting llama.cpp..."
MSG_RUNNING = "llama.cpp is running."
MSG_RESTARTING = "Restarting llama.cpp..."
MSG_CRASHED = "llama.cpp stopped unexpectedly. Restarting it..."
MSG_CRASH_LOOP = ("llama.cpp keeps stopping. Check the server log in Settings for the reason, then press "
                  "Restart. Updating or reinstalling llama.cpp in Settings may help.")

# (text in the log, plain-English hint) for common start-up failures.
_START_HINTS = (
    ("couldn't bind", "Another program is using the port Architect picked. Press Restart to try again."),
    ("address already in use", "Another program is using the port Architect picked. Press Restart to try again."),
    ("failed to parse server config", "llama.cpp couldn't read Architect's model list. Rescan your models, then "
                                      "press Restart."),
    ("not recognized in preset", "This llama.cpp build doesn't know a setting Architect uses. Update llama.cpp "
                                 "in Settings."),
    ("invalid argument", "This llama.cpp build doesn't know an option Architect uses. Update llama.cpp in Settings."),
)
# Windows NTSTATUS exit codes seen when a build can't run on this PC.
_EXIT_HINTS = {
    0xC0000135: "A file llama.cpp needs is missing (often the Microsoft Visual C++ runtime or a CUDA file). "
                "Reinstall llama.cpp in Settings.",
    0xC000001D: "This llama.cpp build doesn't run on this processor. Choose the CPU build in Settings.",
    0xC0000409: "llama.cpp crashed while starting. Updating it or choosing a different build in Settings may help.",
}


def _read_or_create_key(path: str) -> str:
    """The API key shared with llama-server: one url-safe line, created once (32 random bytes).

    A missing, unreadable or odd file (several keys, stray spaces) is replaced by a new key.
    """
    try:
        with open(path, encoding="utf-8", newline="") as f:
            text = f.read(4096)
        keys = [ln for ln in text.split("\n") if ln and not ln.startswith("#")]
        if len(keys) == 1 and _KEY_FORMAT.match(keys[0]):
            return keys[0]
        log.warning("The llama.cpp key file %s looks wrong; making a new key.", path)
    except FileNotFoundError:
        pass
    except (OSError, UnicodeDecodeError) as e:
        log.warning("Can't read the llama.cpp key file %s (%s); making a new key.", path, e)
    key = secrets.token_urlsafe(32)
    write_bytes_atomic(path, (key + "\n").encode("ascii"))
    if not IS_WINDOWS:
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
    return key


def _port_free(port: int) -> bool:
    """True if nothing listens on 127.0.0.1:port (probe bind, closed at once)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if IS_WINDOWS and exclusive is not None:
            s.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        elif not IS_WINDOWS:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # like llama-server's own bind
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _any_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _display_command(cmd: list[str]) -> str:
    return subprocess.list2cmdline(cmd) if IS_WINDOWS else shlex.join(cmd)


# ---------------------------------------------------------------------------
# Who listens on llama.cpp's port
# ---------------------------------------------------------------------------
#
# Every account and service on the PC can listen on a free loopback port, and Architect has to pick
# the port before llama-server binds it. A program that takes the port in between would answer
# /health (which needs no key) and then be sent Architect's key with the next request. So before any
# request carries the key, the socket listening on the port must belong to the llama-server
# Architect started:
#
# * Windows: GetExtendedTcpTable(TCP_TABLE_OWNER_PID_LISTENER) names the process of every
#   listener; each one on the port must be the router's process (or a process in its job).
# * Linux (development, tests): /proc/net/tcp names the listening socket, which must be open in
#   the router's process (or one of its session).
# * macOS: lsof names the processes listening there, which must be the router or in its process
#   group (llama-server runs in a session of its own).
# * Elsewhere (development only): no check.

LISTENER_OURS = "ours"  # the llama-server Architect started listens there (and nobody else)
LISTENER_OTHER = "other"  # another program listens there
LISTENER_NONE = "none"  # nobody listens there (yet, or any more)
LISTENER_UNKNOWN = "unknown"  # this system can't tell

MSG_PORT_TAKEN = "Another program is using the port Architect picked for llama.cpp. Press Restart to try again."

_AF_INET, _AF_INET6 = 2, 23  # Windows values
_TCP_TABLE_OWNER_PID_LISTENER = 3
_ERROR_INSUFFICIENT_BUFFER = 122
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
# MIB_TCPROW_OWNER_PID: dwState, dwLocalAddr, dwLocalPort, dwRemoteAddr, dwRemotePort, dwOwningPid.
# Addresses are in network byte order; a port is the first 2 bytes of its DWORD, big-endian.
_TCP_ROW4 = struct.Struct("<I4s2s2x4s2s2xI")  # 24 bytes
# MIB_TCP6ROW_OWNER_PID: ucLocalAddr[16], dwLocalScopeId, dwLocalPort, ucRemoteAddr[16],
# dwRemoteScopeId, dwRemotePort, dwState, dwOwningPid.
_TCP_ROW6 = struct.Struct("<16sI2s2x16sI2s2xII")  # 56 bytes
# Local addresses a connection to 127.0.0.1 can reach: loopback and "every address" (an IPv6
# socket can take IPv4 connections too, as ::ffff:a.b.c.d or through "::").
_LOOPBACK4 = (bytes([127, 0, 0, 1]), bytes(4))
_LOOPBACK6 = (bytes(16), bytes(10) + b"\xff\xff" + bytes([127, 0, 0, 1]), bytes(10) + b"\xff\xff" + bytes(4))

_listener_warned = False


def tcp_listener_pids(raw: bytes, ipv6: bool, port: int) -> list[int]:
    """The owning process ids of the listeners on ``port`` that a connection to 127.0.0.1 can
    reach, from a GetExtendedTcpTable(TCP_TABLE_OWNER_PID_LISTENER) buffer."""
    row = _TCP_ROW6 if ipv6 else _TCP_ROW4
    if len(raw) < 4:
        return []
    count = min(struct.unpack_from("<I", raw, 0)[0], (len(raw) - 4) // row.size)
    want = port.to_bytes(2, "big")
    out: list[int] = []
    for i in range(count):
        fields = row.unpack_from(raw, 4 + i * row.size)
        if ipv6:
            laddr, _lscope, lport, _raddr, _rscope, _rport, _state, pid = fields
        else:
            _state, laddr, lport, _raddr, _rport, pid = fields
        if lport == want and laddr in (_LOOPBACK6 if ipv6 else _LOOPBACK4):
            out.append(pid)
    return out


class _WinListeners:
    """The few Windows API functions the listener check needs (own DLL objects, so the
    prototypes set here don't affect other modules)."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self.ctypes, self.wintypes = ctypes, wintypes
        iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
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
        self.IsProcessInJob = kernel32.IsProcessInJob
        self.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
        self.IsProcessInJob.restype = wintypes.BOOL
        self.QueryFullProcessImageNameW = kernel32.QueryFullProcessImageNameW
        self.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                    ctypes.POINTER(wintypes.DWORD)]
        self.QueryFullProcessImageNameW.restype = wintypes.BOOL

    def listeners(self, family: int) -> bytes | None:
        """The raw TCP_TABLE_OWNER_PID_LISTENER table; None if it kept growing while it was
        read. Raises OSError for any other failure."""
        ctypes, wintypes = self.ctypes, self.wintypes
        size = wintypes.DWORD(0)
        ret = self.GetExtendedTcpTable(None, ctypes.byref(size), False, family, _TCP_TABLE_OWNER_PID_LISTENER, 0)
        for _ in range(5):
            if ret not in (0, _ERROR_INSUFFICIENT_BUFFER):
                raise OSError(f"GetExtendedTcpTable failed with error {ret}")
            size = wintypes.DWORD(size.value + 64 * _TCP_ROW6.size)  # room for new listeners
            buf = ctypes.create_string_buffer(size.value)
            ret = self.GetExtendedTcpTable(buf, ctypes.byref(size), False, family,
                                           _TCP_TABLE_OWNER_PID_LISTENER, 0)
            if ret == 0:
                return buf.raw
        return None

    def in_job(self, pid: int, job: Any) -> bool:
        """True if process ``pid`` is in the job object ``job`` (a handle). False when Windows
        won't let Architect look at the process (another account's), or it can't tell."""
        if not job:
            return False
        proc = self.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not proc:
            return False
        try:
            result = self.wintypes.BOOL(False)
            if not self.IsProcessInJob(proc, job, self.ctypes.byref(result)):
                return False
            return bool(result.value)
        finally:
            self.CloseHandle(proc)

    def image_path(self, pid: int) -> str:
        """The full path of process ``pid``'s program file; "" when Windows won't let Architect
        look at the process (another account's, a system process) or it has ended."""
        proc = self.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not proc:
            return ""
        try:
            size = self.wintypes.DWORD(32768)
            buf = self.ctypes.create_unicode_buffer(size.value)
            if not self.QueryFullProcessImageNameW(proc, 0, buf, self.ctypes.byref(size)):
                return ""
            return buf.value
        finally:
            self.CloseHandle(proc)


_win_listeners: _WinListeners | None = None


def _windows_listener_owner(port: int, pid: int, job: Any) -> str:
    global _win_listeners
    if _win_listeners is None:
        _win_listeners = _WinListeners()
    api = _win_listeners
    raw4 = api.listeners(_AF_INET)
    if raw4 is None:
        return LISTENER_NONE  # (the table kept changing: the caller looks again in a moment)
    owners = tcp_listener_pids(raw4, False, port)
    try:
        raw6 = api.listeners(_AF_INET6)
    except OSError:
        raw6 = b""  # e.g. no IPv6 on this PC: then nothing listens there either
    if raw6 is None:
        return LISTENER_NONE
    owners += tcp_listener_pids(raw6, True, port)
    if not owners:
        return LISTENER_NONE
    if all(owner == pid or api.in_job(owner, job) for owner in owners):
        return LISTENER_OURS
    return LISTENER_OTHER


def _proc_hex(packed: bytes) -> str:
    """An address as /proc/net/tcp{,6} prints it (32-bit words in host order)."""
    return "".join(f"{w:08X}" for w in struct.unpack(f"={len(packed) // 4}I", packed))


def _linux_session_pids(pid: int) -> list[int]:
    """The processes of the session ``pid`` leads (Architect starts llama-server in its own)."""
    out: list[int] = []
    try:
        names = os.listdir("/proc")
    except OSError:
        return out
    for name in names:
        if not name.isdigit() or int(name) == pid:
            continue
        try:
            with open(f"/proc/{name}/stat", encoding="ascii", errors="replace") as f:
                fields = f.read().rpartition(")")[2].split()  # state, ppid, pgrp, session, ...
        except OSError:
            continue
        if len(fields) > 3 and fields[3] == str(pid):
            out.append(int(name))
    return out


def _linux_sockets_of(pid: int) -> set[str] | None:
    """The inode numbers of the sockets process ``pid`` has open; None if Architect may not look."""
    out: set[str] = set()
    try:
        fds = os.listdir(f"/proc/{pid}/fd")
    except FileNotFoundError:
        return out  # it has exited
    except OSError:
        return None
    for fd in fds:
        try:
            link = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        if link.startswith("socket:[") and link.endswith("]"):
            out.add(link[8:-1])
    return out


def _linux_listener_owner(port: int, pid: int) -> str:
    tables = (("/proc/net/tcp", {_proc_hex(a) for a in _LOOPBACK4}),
              ("/proc/net/tcp6", {_proc_hex(a) for a in _LOOPBACK6}))
    found: list[tuple[str, str]] = []  # (socket inode, owner's user id)
    readable = False
    for path, addrs in tables:
        try:
            with open(path, encoding="ascii", errors="replace") as f:
                readable = True
                next(f, None)  # header
                for line in f:
                    parts = line.split()
                    if len(parts) < 10 or parts[3] != "0A":  # 0A: listening
                        continue
                    addr, _, hex_port = parts[1].rpartition(":")
                    try:
                        if int(hex_port, 16) != port:
                            continue
                    except ValueError:
                        continue
                    if addr.upper() in addrs:
                        found.append((parts[9], parts[7]))
        except OSError:
            continue
    if not readable:
        return LISTENER_UNKNOWN
    if not found:
        return LISTENER_NONE
    if any(uid != str(os.geteuid()) for _, uid in found):
        return LISTENER_OTHER
    wanted = {inode for inode, _ in found}
    mine = _linux_sockets_of(pid)
    if mine is None:
        return LISTENER_UNKNOWN
    if not wanted <= mine:
        for other in _linux_session_pids(pid):
            mine |= _linux_sockets_of(other) or set()
    return LISTENER_OURS if wanted <= mine else LISTENER_OTHER


def parse_lsof_listeners(text: str) -> list[tuple[int, int]]:
    """``lsof -nP -iTCP:<port> -sTCP:LISTEN -Fpg`` output -> [(pid, process group), ...]."""
    out: list[tuple[int, int]] = []
    pid = pgid = None
    for line in (text or "").splitlines():
        if line[:1] == "p" and line[1:].isdigit():
            if pid is not None:
                out.append((pid, pgid if pgid is not None else -1))
            pid, pgid = int(line[1:]), None
        elif line[:1] == "g" and line[1:].isdigit():
            pgid = int(line[1:])
    if pid is not None:
        out.append((pid, pgid if pgid is not None else -1))
    return out


def _mac_listener_owner(port: int, pid: int) -> str:
    try:
        res = procutil.run(["lsof", "-nP", f"-iTCP@127.0.0.1:{port}", "-sTCP:LISTEN", "-Fpg"], timeout=5)
    except (OSError, subprocess.SubprocessError):
        return LISTENER_UNKNOWN
    found = parse_lsof_listeners(res.stdout)
    if not found:
        return LISTENER_NONE if res.returncode in (0, 1) else LISTENER_UNKNOWN
    # llama-server is started in a session of its own: its process group id is its pid.
    return LISTENER_OURS if all(p == pid or g == pid for p, g in found) else LISTENER_OTHER


def listener_owner(port: int, pid: int, job: Any = None) -> str:
    """Who listens on 127.0.0.1:``port``: LISTENER_OURS when it is process ``pid`` (the
    llama-server Architect started; on Windows also a process in the job object ``job``),
    LISTENER_OTHER for any other program, LISTENER_NONE when nobody does, LISTENER_UNKNOWN
    where the system can't tell. Blocking (a few milliseconds): call it in a worker thread."""
    global _listener_warned
    try:
        if IS_WINDOWS:
            return _windows_listener_owner(port, pid, job)
        if sys.platform.startswith("linux"):
            return _linux_listener_owner(port, pid)
        if sys.platform == "darwin":
            return _mac_listener_owner(port, pid)
    except Exception:  # noqa: BLE001 - ctypes or API trouble: this system can't tell
        if not _listener_warned:
            _listener_warned = True
            log.warning("Architect can't check which program listens on llama.cpp's port", exc_info=True)
    return LISTENER_UNKNOWN


def program_file_name(path: object) -> str:
    """``C:\\Program Files\\Example\\example.exe`` -> ``example.exe`` (a Windows path, whatever
    system this runs on); "" for anything that isn't a plain, printable file name."""
    if not isinstance(path, str):
        return ""
    name = path.replace("/", "\\").rpartition("\\")[2].strip()
    if not name or len(name) > 80 or not name.isprintable():
        return ""
    return name


def program_on_port(api: Any, port: int) -> str:
    """The file name of the first program found listening on 127.0.0.1:``port``, from the
    listener tables and process paths ``api`` gives (a ``_WinListeners``, or a fake in tests).
    "" when nobody listens there or Windows won't name the program (a system service)."""
    pids: list[int] = []
    for family, ipv6 in ((_AF_INET, False), (_AF_INET6, True)):
        try:
            raw = api.listeners(family)
        except OSError:
            continue  # e.g. no IPv6 on this PC
        for pid in tcp_listener_pids(raw or b"", ipv6, port):
            if pid > 0 and pid not in pids:
                pids.append(pid)
    for pid in pids:
        name = program_file_name(api.image_path(pid))
        if name:
            return name
    return ""


def listening_program(port: int) -> str:
    """Which program listens on this PC's 127.0.0.1:``port``: its file name ("example.exe"),
    or "" when nobody does, Windows won't say, or this isn't Windows. Never raises.
    Blocking (a few milliseconds): call it in a worker thread."""
    global _win_listeners
    if not IS_WINDOWS or not (isinstance(port, int) and 0 < port < 65536):
        return ""
    try:
        if _win_listeners is None:
            _win_listeners = _WinListeners()
        return program_on_port(_win_listeners, port)
    except Exception:  # noqa: BLE001 - ctypes or API trouble: the name is a courtesy only
        log.debug("Architect can't tell which program listens on port %s", port, exc_info=True)
        return ""


class _PortTaken(UserError):
    """llama-server couldn't have its port: another program listens there."""

    def __init__(self, port: int, message: str):
        super().__init__(message, 503)
        self.port = port


class _Run:
    """One llama-server process and the tasks that watch it."""

    def __init__(self, proc: asyncio.subprocess.Process, job: procutil.Job, port: int):
        self.proc = proc
        self.job: procutil.Job | None = job
        self.port = port
        self.healthy = False  # reached /health == 200
        self.expected_exit = False  # Architect is stopping it
        self.exited = asyncio.Event()
        self.returncode: int | None = None
        self.recent: deque[str] = deque(maxlen=40)
        self.reader: asyncio.Task | None = None
        self.watcher: asyncio.Task | None = None

    def kill(self) -> None:
        """Kill the router and every model process it started (idempotent, never raises)."""
        job, self.job = self.job, None
        if job is not None:
            try:
                job.terminate()
            except Exception:  # noqa: BLE001 - fall back to killing the router itself
                log.debug("Job terminate failed", exc_info=True)
            with contextlib.suppress(Exception):
                job.close()
        if self.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                self.proc.kill()


class Supervisor:
    """Owns the llama-server router process.

    States (``state``, with a plain-English ``message``): stopped | starting | running |
    restarting | error. ``on_state(state, message)`` is called on every change, on the event
    loop. ``base_url``, ``api_key`` and ``client`` are set while a server runs (or is being
    restarted). Use from one asyncio event loop only.

    Test hook: a ``server_path`` ending in ``.py`` is run with the current Python interpreter
    (``tools/mockllama.py``).
    """

    PORT_RANGE = range(18080, 18100)
    PORT_ATTEMPTS = 3  # ports tried in one start when another program has the one Architect picked
    START_TIMEOUT = 60.0
    STOP_TIMEOUT = 10.0
    UNLOAD_TIMEOUT = 5.0
    RESTART_DELAYS = (1.0, 3.0, 10.0)
    CRASH_LIMIT = 3
    CRASH_WINDOW = 300.0

    def __init__(self, server_path: str, preset_path: str, key_path: str, *, port: int = 0,
                 models_max: int = 1, sleep_idle_seconds: int = 0, extra_args: list[str] | None = None,
                 env: dict[str, str] | None = None, log: RingLog | None = None,
                 on_state: Callable[[str, str], None] | None = None):
        self.server_path = os.fspath(server_path)
        self.preset_path = os.path.abspath(os.fspath(preset_path))
        self.key_path = os.path.abspath(os.fspath(key_path))
        self.port = int(port) if port else 0
        self.models_max = max(0, int(models_max))
        self.sleep_idle_seconds = max(0, min(INT_MAX, int(sleep_idle_seconds or 0)))
        self.extra_args = [str(a) for a in (extra_args or [])]
        self.env = dict(env or {})
        self.log = log if log is not None else RingLog()
        self.on_state = on_state

        self.state = "stopped"
        self.message = ""
        self.base_url: str | None = None
        self.api_key: str | None = None
        self.client: RouterClient | None = None

        self._run: _Run | None = None
        self._lock = asyncio.Lock()
        self._crashes: deque[float] = deque()
        self._recover_task: asyncio.Task | None = None
        self._stop_requested = False
        self._last_port: int | None = None

    # -- public API -----------------------------------------------------------

    @property
    def pid(self) -> int | None:
        """Process id of the running router, if any."""
        run = self._run
        return run.proc.pid if run is not None and run.proc.returncode is None else None

    async def start(self) -> None:
        """Start the router and wait until ``GET /health`` answers 200 (60 s at most).

        Does nothing if it is already running. Raises UserError (and enters state "error") if
        the server can't be started, exits while starting (the message includes its last log
        lines) or doesn't answer in time.
        """
        self._stop_requested = False
        self._cancel_recovery()
        async with self._lock:
            if self.state == "running" and self._run is not None and not self._run.exited.is_set():
                return
            self._crashes.clear()
            self._set_state("starting", MSG_STARTING)
            await self._launch_or_fail()

    async def stop(self) -> None:
        """Stop the router: unload loaded models (best effort), then end its Job and wait ≤ 10 s."""
        self._stop_requested = True
        self._cancel_recovery()
        run = self._run
        if run is not None and not run.healthy:
            run.expected_exit = True  # still starting: end it now so start() returns at once
            run.kill()
        async with self._lock:
            await self._shutdown(unload=True)
            await self._close_client()
            self._set_state("stopped", "")

    async def restart(self) -> None:
        """Stop (unloading models) and start again; clears the crash history."""
        self._stop_requested = False
        self._cancel_recovery()
        async with self._lock:
            self._crashes.clear()
            self._set_state("restarting", MSG_RESTARTING)
            await self._shutdown(unload=True)
            await self._launch_or_fail()

    # -- state ----------------------------------------------------------------

    def _set_state(self, state: str, message: str = "") -> None:
        if state == self.state and message == self.message:
            return
        self.state, self.message = state, message
        log.info("llama.cpp server: %s%s", state, f" ({message.splitlines()[0]})" if message else "")
        if self.on_state is not None:
            try:
                self.on_state(state, message)
            except Exception:
                log.exception("on_state callback failed")

    def _cancel_recovery(self) -> None:
        task = self._recover_task
        self._recover_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _close_client(self) -> None:
        client, self.client = self.client, None
        self.base_url = None
        self.api_key = None
        if client is not None:
            await client.close()

    async def _use_client(self, base_url: str, api_key: str) -> RouterClient:
        """Keep the client across restarts on the same port, so references to it stay valid."""
        client = self.client
        if client is None or client.base_url != base_url or client.api_key != api_key:
            if client is not None:
                await client.close()
            client = RouterClient(base_url, api_key)
            self.client = client
        self.base_url, self.api_key = base_url, api_key
        return client

    # -- starting -------------------------------------------------------------

    async def _launch_or_fail(self) -> None:
        """Start a process (lock held); on failure enter "error" and raise UserError."""
        try:
            await self._spawn_and_wait()
        except UserError as e:
            if not self._stop_requested:
                self._set_state("error", e.message)
            raise
        self._set_state("running", MSG_RUNNING)

    def _choose_port(self, avoid: frozenset[int] = frozenset()) -> int:
        """A port for the next start. ``avoid``: ports another program turned out to be using in
        this start; after two of those any free port is taken instead of the next one in line
        (a port nobody can guess in advance)."""
        if self.port:
            return self.port
        candidates = list(self.PORT_RANGE)
        if self._last_port is not None:
            candidates.insert(0, self._last_port)  # keep the same URL across restarts when possible
        if len(avoid) < 2:
            for p in candidates:
                if p not in avoid and _port_free(p):
                    return p
        return _any_free_port()

    def _command(self, port: int) -> list[str]:
        exe = self.server_path
        cmd = [sys.executable, "-u", exe] if exe.lower().endswith(".py") else [exe]
        cmd += ["--models-preset", self.preset_path, "--models-max", str(self.models_max),
                "--host", "127.0.0.1", "--port", str(port), "--api-key-file", self.key_path]
        if self.sleep_idle_seconds > 0:
            cmd += ["--sleep-idle-seconds", str(self.sleep_idle_seconds)]
        return cmd + self.extra_args

    def _environment(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k.upper() not in _ENV_DROP}
        env.update(self.env)
        return env

    def _prepare(self, avoid: frozenset[int] = frozenset()) -> tuple[str, int, list[str], str]:
        """Blocking checks before a start (run in a thread): (key, port, command, cwd)."""
        exe = self.server_path
        if not os.path.isfile(exe):
            raise UserError(f"Architect can't find llama.cpp at {exe}. Reinstall it in Settings.", 503)
        if not os.path.isfile(self.preset_path):
            raise UserError("Architect's model list for llama.cpp is missing. Rescan your models in Settings, "
                            "then press Restart.", 503)
        try:
            key = _read_or_create_key(self.key_path)
        except OSError as e:
            raise UserError(f"Architect couldn't save its llama.cpp key file ({e.strerror or e}). Check that "
                            "Architect's data folder is writable.", 503) from e
        port = self._choose_port(avoid)
        return key, port, self._command(port), os.path.dirname(os.path.abspath(exe))

    async def _spawn_and_wait(self) -> None:
        """Start llama-server and wait until it answers. When another program turns out to have
        the port Architect picked (it took it first, or two Architects picked the same one at the same
        moment), the start is tried again on another port."""
        avoid: set[int] = set()
        while True:
            try:
                await self._spawn_once(frozenset(avoid))
                return
            except _PortTaken as e:
                avoid.add(e.port)
                if self.port or len(avoid) >= self.PORT_ATTEMPTS or self._stop_requested:
                    raise
                self.log.write(f"[architect] Port {e.port} is in use by another program; trying another port")

    async def _spawn_once(self, avoid: frozenset[int]) -> None:
        key, port, cmd, cwd = await asyncio.to_thread(self._prepare, avoid)
        self.log.write(f"[architect] Starting llama.cpp: {_display_command(cmd)}")
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, cwd=cwd or None, env=self._environment(),
                **procutil.hidden_kwargs())
        except OSError as e:
            raise UserError(f"Architect couldn't start llama.cpp ({e.strerror or e}). Reinstall it in Settings.",
                            503) from e
        job = procutil.Job(kill_on_close=True)
        try:
            job.assign(proc.pid)
        except Exception:  # noqa: BLE001 - the process still runs; Run.kill falls back to proc.kill
            log.warning("Couldn't add llama.cpp to its job object", exc_info=True)
        run = _Run(proc, job, port)
        self._run = run
        self._last_port = port
        run.reader = asyncio.ensure_future(self._read_output(run))
        run.watcher = asyncio.ensure_future(self._watch(run))
        client = await self._use_client(f"http://127.0.0.1:{port}", key)
        # No request carries the key until the program listening on the port is known to be this
        # llama-server (see listener_owner).
        client.suspended = True
        try:
            await self._wait_healthy(run, client)
        except BaseException:
            await self._kill_run(run)
            raise
        client.suspended = False
        run.healthy = True
        self.log.write(f"[architect] llama.cpp is ready on port {port}")

    async def _wait_healthy(self, run: _Run, client: RouterClient) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.START_TIMEOUT
        while True:
            if self._stop_requested:
                raise UserError("llama.cpp was stopped before it finished starting.", 503)
            if run.exited.is_set():
                if not self.port and self._bind_failed(run):
                    raise _PortTaken(run.port, self._exit_message(run))
                raise UserError(self._exit_message(run), 503)
            if await client.health():
                # /health needs no key, so anyone can answer it: look who listens on the port.
                job = getattr(run.job, "_handle", None)
                owner = await asyncio.to_thread(listener_owner, run.port, run.proc.pid, job)
                if owner in (LISTENER_OURS, LISTENER_UNKNOWN):
                    return
                if owner == LISTENER_OTHER:
                    self.log.write(f"[architect] Another program answered on port {run.port}; "
                                   "llama.cpp can't use this port")
                    raise _PortTaken(run.port, MSG_PORT_TAKEN)
                # LISTENER_NONE: whoever answered has stopped listening. Keep waiting for llama-server.
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise UserError(f"llama.cpp didn't finish starting within {self.START_TIMEOUT:g} seconds. "
                                "Press Restart to try again; if it keeps happening, check the server log in "
                                "Settings.", 504)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(run.exited.wait(), min(0.1, remaining))

    @staticmethod
    def _bind_failed(run: _Run) -> bool:
        """llama-server exited because it couldn't listen on its port."""
        text = "\n".join(run.recent).lower()
        return "couldn't bind" in text or "address already in use" in text

    def _exit_message(self, run: _Run) -> str:
        code = run.returncode
        lines = [ln for ln in run.recent if ln.strip() and not ln.startswith("[architect]")][-12:]
        msg = f"llama.cpp stopped while starting (exit code {code})."
        hint = _EXIT_HINTS.get(code & 0xFFFFFFFF) if isinstance(code, int) else None
        if hint is None:
            joined = "\n".join(lines).lower()
            hint = next((h for needle, h in _START_HINTS if needle in joined), None)
        if hint:
            msg += " " + hint
        if lines:
            tail = "\n".join(lines)
            msg += "\n\nLast lines of its log:\n" + (tail if len(tail) <= 1500 else "..." + tail[-1500:])
        return msg

    # -- watching -------------------------------------------------------------

    async def _read_output(self, run: _Run) -> None:
        stream = run.proc.stdout
        if stream is None:
            return
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""
        try:
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                pending += decoder.decode(chunk)
                if "\n" in pending:
                    *lines, pending = pending.split("\n")
                    for line in lines:
                        self._output_line(run, line)
                if len(pending) > RingLog.MAX_LINE * 4:
                    self._output_line(run, pending)
                    pending = ""
            pending += decoder.decode(b"", final=True)
            if pending:
                self._output_line(run, pending)
        except (OSError, ValueError, asyncio.IncompleteReadError):
            log.debug("Reading llama.cpp output failed", exc_info=True)

    def _output_line(self, run: _Run, line: str) -> None:
        self.log.write(line)
        clean = _clean_line(line)
        if clean.strip():
            run.recent.append(clean[:2000])

    async def _watch(self, run: _Run) -> None:
        rc = await procutil.wait_exit(run.proc)  # not proc.wait(): see wait_exit
        if run is self._run and self.client is not None:
            self.client.suspended = True  # its port is free again: whoever takes it must not get the key
        if run.reader is not None:
            await asyncio.wait({run.reader}, timeout=2.0)  # let the last lines reach the log
        run.returncode = rc
        run.exited.set()
        if run.expected_exit:
            return
        self.log.write(f"[architect] llama.cpp exited with code {rc}")
        if run is not self._run or not run.healthy or self._stop_requested:
            return  # start-up failures are reported by start()
        run.kill()  # model processes it started would otherwise keep their memory
        self._run = None
        self._crashed()

    def _crashed(self) -> None:
        """Count a crash and schedule a restart, or give up after too many."""
        now = time.monotonic()
        self._crashes.append(now)
        while self._crashes and now - self._crashes[0] > self.CRASH_WINDOW:
            self._crashes.popleft()
        n = len(self._crashes)
        if n >= self.CRASH_LIMIT:
            self.log.write(f"[architect] llama.cpp stopped {n} times within {self.CRASH_WINDOW:g} s; not restarting")
            self._set_state("error", MSG_CRASH_LOOP)
            return
        delay = self.RESTART_DELAYS[min(n - 1, len(self.RESTART_DELAYS) - 1)]
        self._set_state("restarting", MSG_CRASHED)
        self._recover_task = asyncio.ensure_future(self._recover(delay))

    async def _recover(self, delay: float) -> None:
        await asyncio.sleep(delay)
        async with self._lock:
            if self._stop_requested or self.state != "restarting":
                return
            try:
                await self._spawn_and_wait()
            except UserError as e:
                self.log.write(f"[architect] Restart failed: {e.message.splitlines()[0]}")
                if not self._stop_requested:
                    self._crashed()
                return
            self._set_state("running", MSG_RUNNING)

    # -- stopping -------------------------------------------------------------

    async def _kill_run(self, run: _Run) -> None:
        run.expected_exit = True
        run.kill()
        try:
            await asyncio.wait_for(procutil.wait_exit(run.proc), self.STOP_TIMEOUT)
        except asyncio.TimeoutError:
            log.warning("llama.cpp (pid %s) did not exit within %.0f s", run.proc.pid, self.STOP_TIMEOUT)
        tasks = {t for t in (run.reader, run.watcher) if t is not None and not t.done()}
        if tasks:
            await asyncio.wait(tasks, timeout=3.0)
        if self._run is run:
            self._run = None

    async def _unload_all(self, client: RouterClient) -> None:
        models = await client.models()
        busy = [m.id for m in models if m.status in ("loaded", "loading", "sleeping")]
        for model_id in busy:
            await client.unload(model_id)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 3.0
        while busy and loop.time() < deadline:  # give model processes a moment to exit cleanly
            await asyncio.sleep(0.1)
            busy = [m.id for m in await client.models() if m.status in ("loaded", "loading", "sleeping")]

    async def _shutdown(self, unload: bool) -> None:
        run = self._run
        if run is None:
            return
        client = self.client
        if unload and run.healthy and not run.exited.is_set() and client is not None:
            try:
                await asyncio.wait_for(self._unload_all(client), self.UNLOAD_TIMEOUT)
            except (UserError, asyncio.TimeoutError, aiohttp.ClientError, OSError) as e:
                log.info("Unloading models before stopping llama.cpp failed: %s", e)
        self.log.write("[architect] Stopping llama.cpp")
        if client is not None:
            client.suspended = True
        await self._kill_run(run)


# ---------------------------------------------------------------------------
# Router client
# ---------------------------------------------------------------------------


@dataclass
class RouterModel:
    """One entry of the router's ``GET /models`` list."""

    id: str
    path: str = ""
    source: str = ""  # preset | cache | models_dir
    status: str = ""  # downloading|incomplete|downloaded|unloaded|loading|loaded|sleeping
    failed: bool = False
    exit_code: int | None = None
    load_progress: float = 0.0
    download: dict[str, tuple[int, int]] = field(default_factory=dict)  # url -> (done, total) bytes
    input_modalities: list[str] = field(default_factory=list)
    context_length: int = 0
    can_remove: bool = False


@dataclass
class RouterEvent:
    """One ``GET /models/sse`` event.

    ``event``: model_status (newer builds send it as "status_change"; both arrive as
    "model_status"), download_progress, download_finished, download_failed, model_remove,
    models_reload (model "*"), model_memory, or whatever else the router sends. A cancelled
    download arrives as download_failed with ``failed`` False.
    """

    model: str
    event: str
    status: str = ""
    progress: float = 0.0  # 0..1 (loading or downloading)
    download: dict[str, tuple[int, int]] = field(default_factory=dict)
    failed: bool = False
    exit_code: int | None = None
    raw: dict = field(default_factory=dict)


def _clamp01(x: float) -> float:
    return 0.0 if x < 0 else 1.0 if x > 1 else x


def _stage_progress(p: Any) -> float:
    """Overall 0..1 from llama.cpp's load progress {stages: [...], current: "...", value: 0..1}."""
    num = _as_float(p)
    if num is not None:
        return _clamp01(num)
    if not isinstance(p, dict):
        return 0.0
    value = _clamp01(_as_float(p.get("value")) or 0.0)
    stages = [s for s in p.get("stages") or [] if isinstance(s, str)] if isinstance(p.get("stages"), list) else []
    current = p.get("current")
    if stages and current in stages:
        return _clamp01((stages.index(current) + value) / len(stages))
    return value


def _parse_download(data: Any) -> dict[str, tuple[int, int]]:
    """{url: (done, total)} from {url: {done, total}} or {"progress": {url: {...}}}."""
    if not isinstance(data, dict):
        return {}
    src = data["progress"] if isinstance(data.get("progress"), dict) else data
    out: dict[str, tuple[int, int]] = {}
    for url, v in src.items():
        if isinstance(v, dict) and ("done" in v or "total" in v):
            out[str(url)] = (max(0, _as_int(v.get("done")) or 0), max(0, _as_int(v.get("total")) or 0))
    return out


def _download_fraction(download: dict[str, tuple[int, int]]) -> float:
    total = sum(t for _, t in download.values())
    done = sum(d for d, _ in download.values())
    return _clamp01(done / total) if total > 0 else 0.0


_PRESET_MODEL = re.compile(r"^(?:model|m)[ \t]*=[ \t]*([^;#\r\n]*?)[ \t]*(?:[;#].*)?$", re.MULTILINE)


def _model_path(args: Any, preset: Any) -> str:
    if isinstance(args, list):
        for i, a in enumerate(args):
            if not isinstance(a, str):
                continue
            if a in ("--model", "-m") and i + 1 < len(args) and isinstance(args[i + 1], str):
                return args[i + 1]
            if a.startswith("--model="):
                return a.split("=", 1)[1]
    if isinstance(preset, str):
        m = _PRESET_MODEL.search(preset)
        if m:
            return m.group(1)
    return ""


def parse_router_model(obj: Any) -> RouterModel | None:
    """A RouterModel from one ``/models`` entry; None if it has no usable id."""
    if not isinstance(obj, dict):
        return None
    model_id = obj.get("id")
    if not isinstance(model_id, str) or not model_id:
        return None
    st = obj.get("status")
    st_dict = st if isinstance(st, dict) else {}
    status = st if isinstance(st, str) else st_dict.get("value")
    status = status if isinstance(status, str) else ""
    arch = obj.get("architecture")
    mods = arch.get("input_modalities") if isinstance(arch, dict) else None
    ctx = _as_int(obj.get("context_length"))
    exit_code = _as_int(st_dict.get("exit_code"))
    return RouterModel(
        id=model_id,
        path=_model_path(st_dict.get("args"), st_dict.get("preset")),
        source=obj.get("source") if isinstance(obj.get("source"), str) else "",
        status=status,
        failed=st_dict.get("failed") is True,
        exit_code=exit_code,
        load_progress=1.0 if status == "loaded" else _stage_progress(st_dict.get("progress")),
        download=_parse_download(obj.get("progress")),
        input_modalities=[m for m in mods if isinstance(m, str)] if isinstance(mods, list) else [],
        context_length=ctx if ctx is not None and ctx > 0 else 0,
        can_remove=obj.get("can_remove") is True,
    )


_EVENT_ALIASES = {"status_change": "model_status"}


def parse_router_event(obj: Any) -> RouterEvent | None:
    """A RouterEvent from one ``/models/sse`` JSON object; None if it isn't one."""
    if not isinstance(obj, dict):
        return None
    name = obj.get("event")
    if not isinstance(name, str) or not name:
        return None
    event = _EVENT_ALIASES.get(name, name)
    model = obj.get("model") if isinstance(obj.get("model"), str) else ""
    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
    ev = RouterEvent(model=model, event=event, raw=obj)
    if event == "model_status":
        ev.status = data.get("status") if isinstance(data.get("status"), str) else ""
        ev.exit_code = _as_int(data.get("exit_code"))
        if ev.status == "loading":
            ev.progress = _stage_progress(data.get("progress"))
        elif ev.status == "loaded":
            ev.progress = 1.0
        ev.failed = data.get("failed") is True or (ev.status == "unloaded" and ev.exit_code not in (None, 0))
    elif event == "download_progress":
        ev.status = "downloading"
        ev.download = _parse_download(data)
        ev.progress = _download_fraction(ev.download)
    elif event == "download_finished":
        ev.status = "downloaded"
        ev.progress = 1.0
    elif event == "download_failed":
        ev.failed = data.get("stopped") is not True
    return ev


# ---------------------------------------------------------------------------
# What a loaded model can do (GET /props)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelCaps:
    """What a loaded model said about itself, read from ``GET /props`` (see parse_caps)."""

    tools: bool = False  # its chat template can take tool definitions and write tool calls
    system_role: bool = True  # its chat template has a system message
    n_ctx: int = 0  # the real context size in tokens (0: not known)
    effort_levels: tuple[str, ...] = ()  # trained thinking levels, lowest first ("low", "medium", ...)
    family: str = "other"  # "qwen" | "gemma" | "other": which chat format the template writes
    control_tags: tuple[str, ...] = ()  # every tag in the template text, for architect.tools.defang
    tools_first: bool = False  # the template writes the tool list before the system text
    tool_images: bool = False  # the template shows pictures that are inside a tool result
    thinking: bool | None = None  # the model can think before it answers (None: not known, no template text)

    def as_dict(self) -> dict[str, Any]:
        """Plain JSON (lists for the tuples), e.g. for config.ToolState.set_caps."""
        return {"tools": self.tools, "system_role": self.system_role, "n_ctx": self.n_ctx,
                "effort_levels": list(self.effort_levels), "family": self.family,
                "control_tags": list(self.control_tags), "tools_first": self.tools_first,
                "tool_images": self.tool_images, "thinking": self.thinking}

    @classmethod
    def from_dict(cls, raw: Any) -> ModelCaps:
        """The reverse of as_dict(); anything missing or of the wrong type gets its default."""
        raw = raw if isinstance(raw, dict) else {}

        def texts(value: Any) -> tuple[str, ...]:
            return tuple(v for v in value if isinstance(v, str)) if isinstance(value, (list, tuple)) else ()

        n_ctx = raw.get("n_ctx")
        family = raw.get("family")
        return cls(tools=raw.get("tools") is True, system_role=raw.get("system_role") is not False,
                   n_ctx=n_ctx if isinstance(n_ctx, int) and not isinstance(n_ctx, bool) and n_ctx > 0 else 0,
                   effort_levels=texts(raw.get("effort_levels")),
                   family=family if family in ("qwen", "gemma") else "other",
                   control_tags=texts(raw.get("control_tags")), tools_first=raw.get("tools_first") is True,
                   tool_images=raw.get("tool_images") is True,
                   thinking=raw["thinking"] if isinstance(raw.get("thinking"), bool) else None)


CONTROL_TAG_RE = re.compile(r"<[|/]?[A-Za-z_][A-Za-z0-9_:=-]{0,40}[|]?>")
MAX_CONTROL_TAGS = 200
# Where a chat template writes the tool definitions, and where the text of the system message.
_TEMPLATE_TOOLS_RE = re.compile(r"\bfor\s+\w+\s+in\s+tools\b|\btools\s*\|\s*tojson\b")
_TEMPLATE_SYSTEM_RE = re.compile(
    r"messages\[0\]\s*(?:\.\s*content|\[\s*['\"]content['\"]\s*\])|\bsystem_message\b|\bsystem_prompt\b")
# A chat template that can think: it reads one of the thinking variables, or writes a thinking
# block (the test llama.cpp's own web UI uses; /props has no "supports thinking" flag).
_TEMPLATE_THINKING_RE = re.compile(
    r"\benable_thinking\b|\breasoning_effort\b|\bthinking_budget\b|</?think>|</?thinking>|<\|think\|>"
    r"|<\|channel>thought|\[/?THINK\]|<\|(?:START|END)_THINKING\|>", re.IGNORECASE)


def parse_caps(props: Any) -> ModelCaps:
    """ModelCaps from the answer of ``GET /props?model=<id>``.

    * ``tools``: ``chat_template_caps.supports_tools`` and ``supports_tool_calls`` are both true.
      An answer without ``chat_template_caps`` (an older llama.cpp, or ``{}`` for a model that
      is not loaded) means False: llama.cpp would ignore ``tools`` without saying so.
    * ``n_ctx``: ``default_generation_settings.n_ctx`` (0 when missing).
    * ``effort_levels``: ``chat_template_caps.reasoning_effort_levels``.
    * ``family``: "qwen" when the template text contains ``<|im_start|>``, "gemma" when it
      contains ``<|turn>`` or ``<start_of_turn>``, else "other".
    * ``control_tags``: every tag in the template text (``<|im_end|>``, ``</tool_response>``,
      ``<turn|>``, ...), sorted, at most MAX_CONTROL_TAGS.
    * ``tools_first``: the template writes the tool list before the system message's text (newer
      Qwen templates), so switching a tool on or off changes the start of the prompt.
    * ``tool_images``: the template shows a picture inside a tool result (the Qwen family when
      the template writes ``<|vision_start|>``; Gemma keeps only the text of a tool result).
    * ``thinking``: the model can think before it answers: it has trained effort levels, or the
      template reads ``enable_thinking`` / ``reasoning_effort`` / ``thinking_budget`` or writes a
      thinking block (``<think>``, Gemma's ``<|channel>thought``, ...). None when the answer has
      no template text (an llama.cpp too old to send it, or a model that is not loaded)."""
    props = props if isinstance(props, dict) else {}
    caps = props.get("chat_template_caps")
    caps = caps if isinstance(caps, dict) else {}
    template = props.get("chat_template")
    template = template if isinstance(template, str) else ""
    settings = props.get("default_generation_settings")
    n_ctx = _as_int(settings.get("n_ctx")) if isinstance(settings, dict) else None
    levels = caps.get("reasoning_effort_levels")
    if "<|im_start|>" in template:
        family = "qwen"
    elif "<|turn>" in template or "<start_of_turn>" in template:
        family = "gemma"
    else:
        family = "other"
    tags = sorted(set(CONTROL_TAG_RE.findall(template)))[:MAX_CONTROL_TAGS]
    tools_at = _TEMPLATE_TOOLS_RE.search(template)
    system_at = _TEMPLATE_SYSTEM_RE.search(template)
    effort_levels = tuple(v for v in levels if isinstance(v, str) and v) if isinstance(levels, list) else ()
    if effort_levels or caps.get("supports_reasoning_effort") is True:
        thinking: bool | None = True
    elif template.strip():
        thinking = _TEMPLATE_THINKING_RE.search(template) is not None
    else:
        thinking = None
    return ModelCaps(
        tools=caps.get("supports_tools") is True and caps.get("supports_tool_calls") is True,
        system_role=caps.get("supports_system_role") is not False,
        n_ctx=n_ctx if n_ctx is not None and n_ctx > 0 else 0,
        effort_levels=effort_levels,
        family=family, control_tags=tuple(tags),
        tools_first=tools_at is not None and (system_at is None or tools_at.start() < system_at.start()),
        tool_images=family == "qwen" and "<|vision_start|>" in template,
        thinking=thinking)


# ---------------------------------------------------------------------------
# How much a model thinks ("effort"): the levels of the picker and their request fields
# ---------------------------------------------------------------------------

# Thinking budgets in tokens for models without trained levels, as llama.cpp's own web UI uses
# them, but never more than a share of the context in use (Architect's automatic context can be 8K).
EFFORT_BUDGETS = {"low": (512, 16), "medium": (2048, 8), "high": (8192, 4)}  # level -> (tokens, n_ctx divisor)
EFFORT_FALLBACK_CTX = 8192  # the context size assumed when it is not known
# Forced into the thinking block when its budget runs out, just before the end-of-thinking tag,
# so the model knows it should answer now instead of reasoning on in the answer.
EFFORT_BUDGET_MESSAGE = "\n\nThat is enough thinking. I will write my answer now.\n"
_NO_EFFORT_LEVELS = ("none", "off", "default")  # names in reasoning_effort_levels that are not a level


def _trained_levels(caps: ModelCaps) -> dict[str, str]:
    """Low / Medium / High mapped onto the template's own levels (lowest first): Low = the
    lowest, High = the highest, Medium = "medium" when the template has it, else the middle one;
    no Medium with only two levels, and only High with one."""
    levels = [v for v in caps.effort_levels if v.strip().lower() not in _NO_EFFORT_LEVELS]
    if not levels:
        return {}
    if len(levels) == 1:
        return {"high": levels[0]}
    out = {"low": levels[0], "high": levels[-1]}
    if len(levels) >= 3:
        out["medium"] = "medium" if "medium" in levels[1:-1] else levels[len(levels) // 2]
    return out


def effort_choices(caps: ModelCaps | None) -> list[str]:
    """The levels this model offers besides "auto", in picker order: ``["off", "low", "medium",
    "high"]`` for a model that can think (fewer for one with only two or one trained levels),
    ``[]`` for one that can't or when that is not known."""
    if caps is None or caps.thinking is not True:
        return []
    trained = _trained_levels(caps)
    if trained:
        return ["off", *(level for level in ("low", "medium", "high") if level in trained)]
    return ["off", "low", "medium", "high"]


def effort_budget(level: str, n_ctx: int) -> int:
    """The thinking budget in tokens of "low", "medium" or "high" at this context size."""
    tokens, divisor = EFFORT_BUDGETS[level]
    ctx = n_ctx if n_ctx > 0 else EFFORT_FALLBACK_CTX
    return max(64, min(tokens, ctx // divisor))


def effort_fields(level: str, caps: ModelCaps | None) -> dict[str, Any] | None:
    """The request fields for one reply at this thinking level (see docs/API.md, "Thinking").

    * None: the model has no thinking control (it can't think, or that isn't known yet); nothing
      is sent, and llama.cpp would ignore the fields anyway.
    * ``{}`` for "auto": the model's own setting (Settings → Models → Thinking) decides.
    * "off": ``chat_template_kwargs.enable_thinking`` false (never ``reasoning_effort: "none"``,
      which a preset's ``reasoning = on`` would override).
    * "low" / "medium" / "high": ``enable_thinking`` true (so a model set to Off still thinks) and,
      for a template with trained levels, its own level as ``reasoning_effort``; for any other
      model a ``thinking_budget_tokens`` cap (effort_budget) with EFFORT_BUDGET_MESSAGE. A level
      the model doesn't offer (Medium on a template with two levels) takes the next one up."""
    choices = effort_choices(caps)
    if not choices or caps is None:
        return None
    if level not in EFFORTS or level == "auto":
        return {}
    if level == "off":
        return {"chat_template_kwargs": {"enable_thinking": False}}
    if level not in choices:
        level = next((c for c in ("high", "medium", "low") if c in choices), "high")
    fields: dict[str, Any] = {"chat_template_kwargs": {"enable_thinking": True}}
    trained = _trained_levels(caps)
    if trained:
        fields["reasoning_effort"] = trained[level]
    else:
        fields["thinking_budget_tokens"] = effort_budget(level, caps.n_ctx)
        fields["reasoning_budget_message"] = EFFORT_BUDGET_MESSAGE
    return fields


EFFORT_FIELDS = ("reasoning_effort", "thinking_budget_tokens", "reasoning_budget_tokens", "reasoning_budget_message")
"""The request fields of a thinking level besides ``chat_template_kwargs`` (dropped when a
request switches thinking off for itself, see architect.tools.loop)."""


async def _iter_sse(chunks: AsyncIterator[bytes], max_event: int = 8 * 1024 * 1024) -> AsyncIterator[str]:
    """Yield the ``data`` of each Server-Sent Event (several data lines are joined with "\\n").

    Comment lines (``:`` pings) and other fields are skipped. Raises UserError if one line or
    event grows beyond ``max_event`` bytes.
    """
    buf = bytearray()
    data: list[str] = []
    size = 0

    def feed(line: bytes) -> str | None:
        nonlocal size
        if line.endswith(b"\r"):
            line = line[:-1]
        if not line:
            if not data:
                return None
            payload = "\n".join(data)
            data.clear()
            size = 0
            return payload
        if line.startswith(b":"):
            return None
        name, sep, value = line.partition(b":")
        if sep and value.startswith(b" "):
            value = value[1:]
        if name == b"data":
            size += len(value)
            if size > max_event:
                raise UserError("llama.cpp sent a message that is too large.", 502)
            data.append(value.decode("utf-8", "replace"))
        return None

    async for chunk in chunks:
        buf += chunk
        start = 0
        while True:
            nl = buf.find(b"\n", start)
            if nl < 0:
                break
            payload = feed(bytes(buf[start:nl]))
            start = nl + 1
            if payload is not None:
                yield payload
        del buf[:start]
        if len(buf) > max_event:
            raise UserError("llama.cpp sent a message that is too large.", 502)
    if buf:
        payload = feed(bytes(buf))
        if payload is not None:
            yield payload
    if data:
        yield "\n".join(data)


MSG_UNREACHABLE = ("Architect can't reach llama.cpp. It may still be starting, or it may have stopped. "
                   "Try again in a moment.")
MSG_LOST = "The connection to llama.cpp was lost while the reply was being written. Try again."
MSG_CONTEXT_FULL = ("This chat is longer than the model's context size. Start a new chat, or raise the context "
                    "size in the model's settings.")
MSG_NO_VISION = "This model can't read images. Pick a model with vision, or send text only."
MSG_LOAD_FAILED = ("llama.cpp couldn't load this model. Try a smaller context size in the model's settings, or "
                   "check the server log in Settings.")
MSG_MODEL_LIMIT = "llama.cpp is still unloading another model. Try again in a moment."


class ModelOutputError(UserError):
    """llama.cpp could not read what the model wrote (a tool call in a broken form): its final
    parse failed with "... does not match the expected ... format". The tool loop tries again."""


class ModelLimitReached(UserError):
    """llama.cpp refused to load a model because others are still running (see RouterClient.load)."""

    def __init__(self) -> None:
        super().__init__(MSG_MODEL_LIMIT, 503)


def _error_fields(err: Any) -> tuple[str, str]:
    """(message, type) from llama.cpp's {"error": {...}} payload (or a bare string)."""
    if isinstance(err, dict):
        msg = err.get("message")
        kind = err.get("type")
        return (msg.strip() if isinstance(msg, str) else ""), (kind if isinstance(kind, str) else "")
    if isinstance(err, str):
        return err.strip(), ""
    return "", ""


def _error_details(text: str) -> tuple[str, str]:
    try:
        obj = json.loads(text)
    except ValueError:
        return text.strip()[:500], ""
    if isinstance(obj, dict) and "error" in obj:
        return _error_fields(obj["error"])
    if isinstance(obj, dict) and isinstance(obj.get("message"), str):
        return obj["message"].strip(), ""
    return text.strip()[:500], ""


def _special_error(msg: str, kind: str) -> UserError | None:
    low = msg.lower()
    if kind == "exceed_context_size_error" or "exceeds the available context size" in low \
            or "exceed_context_size" in low:
        return UserError(MSG_CONTEXT_FULL, 400)
    if "image input is not supported" in low:
        return UserError(MSG_NO_VISION, 400)
    if re.search(r"model name=.* failed to load", msg):
        return UserError(MSG_LOAD_FAILED, 502)
    return None


def _http_error(status: int, msg: str, kind: str, action: str) -> UserError:
    if status in (401, 403):
        return UserError("llama.cpp refused Architect's key. Press Restart in Settings to fix it.", 502)
    special = _special_error(msg, kind)
    if special is not None:
        return special
    if status == 503:
        return UserError(f"llama.cpp is busy and couldn't {action} yet. Try again in a moment.", 503)
    detail = msg or f"error {status}"
    return UserError(f"llama.cpp couldn't {action}: {detail}", status if status in (400, 404, 409) else 502)


async def _read_limited(resp: aiohttp.ClientResponse, limit: int) -> str:
    chunks = bytearray()
    async for chunk in resp.content.iter_chunked(65536):
        chunks += chunk
        if len(chunks) > limit:
            raise UserError("llama.cpp sent an answer that is too large.", 502)
    return chunks.decode("utf-8", "replace")


class _ChatState:
    """Accumulates one streamed chat completion."""

    def __init__(self, t0: float):
        self.t0 = t0
        self.content: list[str] = []
        self.reasoning: list[str] = []
        self.finish = ""
        self.usage: dict = {}
        self.timings: dict = {}
        self.t_reasoning: float | None = None
        self.t_content: float | None = None
        self.calls: dict[int, dict[str, str]] = {}  # tool calls by their index in the stream

    def _feed_calls(self, calls: Any) -> None:
        """Collect ``delta.tool_calls``. llama.cpp sends the call's id and name whenever they are
        set or change, each time in full (a name can grow while it is being parsed), and the
        arguments in pieces: so id and name are replaced, arguments are appended."""
        if not isinstance(calls, list):
            return
        for pos, item in enumerate(calls):
            if not isinstance(item, dict):
                continue
            index = _as_int(item.get("index"))
            call = self.calls.setdefault(pos if index is None else index, {"id": "", "name": "", "arguments": ""})
            if isinstance(item.get("id"), str) and item["id"]:
                call["id"] = item["id"]
            fn = item.get("function")
            if not isinstance(fn, dict):
                continue
            if isinstance(fn.get("name"), str) and fn["name"]:
                call["name"] = fn["name"]
            args = fn.get("arguments")
            if isinstance(args, str):
                call["arguments"] += args
            elif isinstance(args, dict):  # (a server that sends the arguments as an object, whole)
                call["arguments"] = json.dumps(args, ensure_ascii=False)

    def feed(self, obj: dict, on_delta: Callable[[str, str], None], now: float) -> None:
        choices = obj.get("choices")
        if isinstance(choices, list):
            for ch in choices:
                if not isinstance(ch, dict) or (_as_int(ch.get("index")) or 0) != 0:
                    continue
                delta = ch.get("delta")
                if not isinstance(delta, dict):
                    delta = ch.get("message") if isinstance(ch.get("message"), dict) else {}
                self._feed_calls(delta.get("tool_calls"))
                c = delta.get("content")
                r = delta.get("reasoning_content")
                c = c if isinstance(c, str) else ""
                r = r if isinstance(r, str) else ""
                if r and self.t_reasoning is None:
                    self.t_reasoning = now
                if c and self.t_content is None:
                    self.t_content = now
                if c or r:
                    self.content.append(c)
                    self.reasoning.append(r)
                    on_delta(c, r)
                fr = ch.get("finish_reason")
                if isinstance(fr, str) and fr:
                    self.finish = fr
        if isinstance(obj.get("usage"), dict):
            self.usage = obj["usage"]
        if isinstance(obj.get("timings"), dict):
            self.timings = obj["timings"]

    def result(self, end: float) -> dict[str, Any]:
        stats: MessageStats = {}
        u, t = self.usage, self.timings
        prompt = _as_int(u.get("prompt_tokens"))
        if prompt is None and t:
            pn, cn = _as_int(t.get("prompt_n")), _as_int(t.get("cache_n"))
            prompt = None if pn is None else pn + (cn or 0)
        completion = _as_int(u.get("completion_tokens"))
        if completion is None:
            completion = _as_int(t.get("predicted_n"))
        if prompt is not None:
            stats["promptTokens"] = prompt
        if completion is not None:
            stats["completionTokens"] = completion
        tps = _as_float(t.get("predicted_per_second"))
        first = min((x for x in (self.t_reasoning, self.t_content) if x is not None), default=None)
        if tps is None and completion and first is not None and end > first:
            tps = completion / (end - first)
        if tps is not None:
            stats["tokensPerSecond"] = round(tps, 2)
        pms, gms = _as_float(t.get("prompt_ms")), _as_float(t.get("predicted_ms"))
        duration = (pms + gms) if pms is not None and gms is not None else (end - self.t0) * 1000.0
        stats["durationMs"] = max(0, int(round(duration)))
        if self.t_reasoning is not None:
            stats["thinkingMs"] = max(0, int(round(((self.t_content or end) - self.t_reasoning) * 1000.0)))
        calls = [{"id": c["id"], "name": c["name"], "arguments": c["arguments"] if c["arguments"].strip() else "{}"}
                 for _, c in sorted(self.calls.items())]
        return {"content": "".join(self.content), "reasoning": "".join(self.reasoning),
                "finishReason": self.finish, "stats": stats, "toolCalls": calls}


class RouterClient:
    """HTTP client for the llama-server router (``Authorization: Bearer <key>``).

    Every failure is raised as UserError with a plain-English message. Pass ``session`` to share
    an aiohttp session (it is not closed by ``close()``); otherwise one is created on first use.
    """

    REQUEST_TIMEOUT = 30.0
    MAX_BODY = 16 * 1024 * 1024

    def __init__(self, base_url: str, api_key: str, session: aiohttp.ClientSession | None = None):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._session = session
        self._own_session = session is None
        self._closed = False
        # True while no llama-server Architect knows to be its own listens at base_url (it is
        # starting, has crashed or is being stopped): every request but health() is refused, so
        # the key never goes to another program that took the port. Set by the Supervisor.
        self.suspended = False

    def _sess(self, keyless: bool = False) -> aiohttp.ClientSession:
        if self._closed or (self.suspended and not keyless):
            raise UserError(MSG_UNREACHABLE, 503)
        if self._session is None:
            self._session = aiohttp.ClientSession()
        if self._session.closed:
            raise UserError(MSG_UNREACHABLE, 503)
        return self._session

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    async def close(self) -> None:
        """Close the client's own session (a shared session is left open)."""
        self._closed = True
        session, self._session = self._session, None
        if session is not None and self._own_session and not session.closed:
            await session.close()

    async def _call(self, method: str, path: str, *, action: str, body: Any = None,
                    params: dict[str, str] | None = None, timeout: float | None = None,
                    ok_400: tuple[str, ...] = (), not_found: str = "") -> Any:
        try:
            async with self._sess().request(
                    method, self.base_url + path, json=body, params=params, headers=self._headers(),
                    timeout=aiohttp.ClientTimeout(total=timeout or self.REQUEST_TIMEOUT, sock_connect=10)) as resp:
                text = await _read_limited(resp, self.MAX_BODY)
                if resp.status >= 400:
                    msg, kind = _error_details(text)
                    if resp.status == 400 and any(s in msg.lower() for s in ok_400):
                        return None
                    if resp.status == 404 and not_found:
                        raise UserError(not_found, 404)
                    raise _http_error(resp.status, msg, kind, action)
                if not text.strip():
                    return {}
                try:
                    return json.loads(text)
                except ValueError:
                    raise UserError(f"llama.cpp sent an unexpected answer when asked to {action}.", 502) from None
        except asyncio.TimeoutError as e:
            raise UserError(f"llama.cpp took too long to {action}. Try again in a moment.", 504) from e
        except (aiohttp.ClientError, OSError) as e:
            raise UserError(MSG_UNREACHABLE, 503) from e

    async def health(self) -> bool:
        """True if ``GET /health`` answers 200 (something is listening; the request carries no
        key, and the answer doesn't prove that it is llama-server). Never raises."""
        try:
            async with self._sess(keyless=True).get(self.base_url + "/health",
                                        timeout=aiohttp.ClientTimeout(total=3, sock_connect=2)) as resp:
                await resp.read()
                return resp.status == 200
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError, UserError):
            return False

    async def models(self, reload: bool = False) -> list[RouterModel]:
        """``GET /models`` (``?reload=1`` rescans the presets and the download cache)."""
        data = await self._call("GET", "/models", params={"reload": "1"} if reload else None,
                                action="list the models", timeout=120.0 if reload else None)
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise UserError("llama.cpp sent an unexpected model list.", 502)
        return [m for m in (parse_router_model(it) for it in items) if m is not None]

    @staticmethod
    def _check_id(model_id: Any) -> str:
        if not isinstance(model_id, str) or not model_id.strip():
            raise UserError("No model was chosen.", 400)
        return model_id

    async def load(self, model_id: str) -> bool:
        """``POST /models/load``. Returns at once; progress arrives as events. True if the load
        was started, False if the model was running already (loading, loaded, asleep, or still
        on its way out after an unload).

        Raises ModelLimitReached when llama.cpp has no room for it right now: with ``--models-max``
        models running that it can't unload itself (they are loading, answering a request, or
        still exiting after an unload). That passes; unload them, wait and try again."""
        self._check_id(model_id)
        try:
            done = await self._call(
                "POST", "/models/load", body={"model": model_id}, action=f"load {model_id}",
                ok_400=("already running", "already loaded"),
                not_found=f"llama.cpp doesn't know the model '{model_id}'. Rescan your models and try again.")
        except UserError as e:
            if "model limit reached" in e.message.lower():
                raise ModelLimitReached() from e
            raise
        return done is not None

    async def unload(self, model_id: str) -> bool:
        """``POST /models/unload``. Returns at once: the model keeps its status until its process
        has exited, then an "unloaded" event arrives. True if llama.cpp is stopping it, False if
        it wasn't running."""
        self._check_id(model_id)
        done = await self._call("POST", "/models/unload", body={"model": model_id},
                                action=f"unload {model_id}", ok_400=("not running", "not loaded"))
        return done is not None

    async def download(self, model_id: str) -> None:
        """``POST /models {"model": id, "sidecars": ["mmproj"]}``: start a download from Hugging Face."""
        self._check_id(model_id)
        await self._call("POST", "/models", body={"model": model_id, "sidecars": ["mmproj"]},
                         action=f"download {model_id}", timeout=120.0)

    async def delete(self, model_id: str) -> None:
        """``DELETE /models?model=``: remove a downloaded model (or cancel its download)."""
        self._check_id(model_id)
        await self._call("DELETE", "/models", params={"model": model_id}, action=f"delete {model_id}",
                         timeout=120.0)

    async def events(self, on_open: Callable[[], None] | None = None) -> AsyncIterator[RouterEvent]:
        """Iterate ``GET /models/sse`` events. Ends quietly when the server disconnects; raises
        UserError if the stream can't be opened. ``on_open()`` is called once the stream is
        open (before the first event), e.g. to refresh state that changed while disconnected."""
        try:
            resp = await self._sess().get(
                self.base_url + "/models/sse", headers={**self._headers(), "Accept": "text/event-stream"},
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=None))
        except asyncio.TimeoutError as e:
            raise UserError(MSG_UNREACHABLE, 503) from e
        except (aiohttp.ClientError, OSError) as e:
            raise UserError(MSG_UNREACHABLE, 503) from e
        try:
            if resp.status != 200:
                msg, kind = _error_details(await _read_limited(resp, 65536))
                raise _http_error(resp.status, msg, kind, "send model updates")
            if on_open is not None:
                on_open()
            async with contextlib.aclosing(_iter_sse(resp.content.iter_any())) as stream:
                while True:
                    try:
                        payload = await stream.__anext__()
                    except StopAsyncIteration:
                        return
                    except (aiohttp.ClientError, OSError, asyncio.IncompleteReadError):
                        return  # disconnected
                    try:
                        obj = json.loads(payload)
                    except ValueError:
                        log.debug("Ignoring a malformed router event: %.200s", payload)
                        continue
                    ev = parse_router_event(obj)
                    if ev is not None:
                        yield ev
        finally:
            resp.close()

    async def props(self, model_id: str) -> dict:
        """``GET /props?model=<id>&autoload=false``: what the loaded model says about itself
        (``chat_template``, ``chat_template_caps``, ``default_generation_settings.n_ctx``, ...; see
        parse_caps). ``{}`` when the model is not loaded (the question never loads it) or when
        this llama.cpp has no such route. Raises UserError for every other failure."""
        self._check_id(model_id)
        try:
            data = await self._call("GET", "/props", params={"model": model_id, "autoload": "false"},
                                    action="read the model's details", ok_400=("not loaded", "not found"))
        except UserError as e:
            if e.status == 404:
                return {}
            raise
        return data if isinstance(data, dict) else {}

    async def tokenize(self, model_id: str, text: str, *, parse_special: bool = True) -> list[int] | None:
        """``POST /tokenize?autoload=false``: the token ids of ``text`` for that model, without
        the tokens a prompt starts with. ``parse_special``: read control strings such as
        ``<|im_end|>`` as the model's control tokens (what llama-server does with a chat prompt)
        or as ordinary text. None when it can't be answered (model not loaded, an llama.cpp
        without the route, llama.cpp not reachable): never raises."""
        if not isinstance(model_id, str) or not model_id or not isinstance(text, str):
            return None
        try:
            data = await self._call("POST", "/tokenize", params={"autoload": "false"}, action="count tokens",
                                    body={"model": model_id, "content": text, "add_special": False,
                                          "parse_special": bool(parse_special)})
        except UserError:
            return None
        tokens = data.get("tokens") if isinstance(data, dict) else None
        if not isinstance(tokens, list):
            return None
        out: list[int] = []
        for tok in tokens:
            if isinstance(tok, dict):  # the "with_pieces" form
                tok = tok.get("id")
            if isinstance(tok, bool) or not isinstance(tok, int):
                return None
            out.append(tok)
        return out

    async def count_tokens(self, model_id: str, body: dict) -> int | None:
        """``POST /v1/chat/completions/input_tokens``: how many prompt tokens a chat request with
        this ``body`` (``messages``, ``tools``, ...) would be. llama.cpp applies the model's real
        chat template and counts pictures without reading them in. None when it can't be answered
        (an llama.cpp from before June 2026 answers 404; model not loaded; any other failure):
        never raises."""
        if not isinstance(model_id, str) or not model_id or not isinstance(body, dict):
            return None
        try:
            data = await self._call("POST", "/v1/chat/completions/input_tokens", params={"autoload": "false"},
                                    body={**body, "model": model_id}, action="count tokens")
        except UserError:
            return None
        count = data.get("input_tokens") if isinstance(data, dict) else None
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return None
        return count

    async def chat_stream(self, model: str, messages: list[dict], *, options: dict | None = None,
                          on_delta: Callable[[str, str], None]) -> dict:
        """Stream ``POST /v1/chat/completions`` for ``model``.

        ``on_delta(content, reasoning)`` gets only the new text of each chunk. ``options`` are
        extra request fields (temperature, max_tokens, tools, tool_choice, ...). Returns
        ``{"content", "reasoning", "finishReason", "stats": MessageStats, "toolCalls"}``;
        ``toolCalls`` is a list of ``{"id", "name", "arguments"}`` in the order of the model's
        calls, with the arguments as the raw string the model wrote (``"{}"`` when it wrote
        none; cut off, and then not valid JSON, when ``finishReason`` is ``"length"``). Raises
        UserError for HTTP errors (with the server's message), errors sent mid-stream and lost
        connections, and its subclass ModelOutputError when llama.cpp could not read the
        model's output; exceptions from ``on_delta`` propagate unchanged. Cancelling the task
        closes the HTTP response at once, which makes llama.cpp stop generating.
        """
        if not isinstance(model, str) or not model:
            raise UserError("No model is selected. Pick a model first.", 400)
        if not isinstance(messages, list):
            raise TypeError("messages must be a list of OpenAI-style message dicts")
        body: dict[str, Any] = dict(options or {})
        stream_options = body.get("stream_options")
        stream_options = dict(stream_options) if isinstance(stream_options, dict) else {}
        stream_options["include_usage"] = True
        body.update(model=model, messages=messages, stream=True, stream_options=stream_options,
                    timings_per_token=False)
        loop = asyncio.get_running_loop()
        state = _ChatState(loop.time())
        try:
            resp = await self._sess().post(
                self.base_url + "/v1/chat/completions", json=body,
                headers={**self._headers(), "Accept": "text/event-stream"},
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=None))
        except asyncio.TimeoutError as e:
            raise UserError(MSG_UNREACHABLE, 503) from e
        except (aiohttp.ClientError, OSError) as e:
            raise UserError(MSG_UNREACHABLE, 503) from e
        done = False
        try:
            if resp.status != 200:
                msg, kind = _error_details(await _read_limited(resp, 256 * 1024))
                if _OUTPUT_MISMATCH in msg.lower():
                    raise _stream_error({"message": msg, "type": kind})
                raise _http_error(resp.status, msg, kind, "write a reply")
            if "text/event-stream" not in resp.headers.get("Content-Type", ""):
                # Not streamed (e.g. an older proxy): take the whole answer at once.
                try:
                    obj = json.loads(await _read_limited(resp, self.MAX_BODY))
                except ValueError:
                    raise UserError("llama.cpp sent an unexpected answer.", 502) from None
                if isinstance(obj, dict) and "error" in obj:
                    raise _stream_error(obj["error"])
                if isinstance(obj, dict):
                    state.feed(obj, on_delta, loop.time())
                done = True
            else:
                async with contextlib.aclosing(_iter_sse(resp.content.iter_any())) as stream:
                    while True:
                        try:
                            payload = await stream.__anext__()
                        except StopAsyncIteration:
                            break
                        except (aiohttp.ClientError, OSError, asyncio.IncompleteReadError) as e:
                            raise UserError(MSG_LOST, 502) from e
                        if payload.strip() == "[DONE]":
                            done = True
                            break
                        try:
                            obj = json.loads(payload)
                        except ValueError:
                            log.debug("Ignoring a malformed chat chunk: %.200s", payload)
                            continue
                        if not isinstance(obj, dict):
                            continue
                        if "error" in obj:
                            raise _stream_error(obj["error"])
                        state.feed(obj, on_delta, loop.time())
                if not done and not state.finish:
                    raise UserError(MSG_LOST, 502)
        finally:
            if done:
                resp.release()
            else:
                resp.close()  # abort: llama.cpp notices the closed socket and stops generating
        return state.result(loop.time())


_OUTPUT_MISMATCH = "does not match the expected"


def _stream_error(err: Any) -> UserError:
    msg, kind = _error_fields(err)
    special = _special_error(msg, kind)
    if special is not None:
        return special
    text = f"The model stopped with an error: {msg}" if msg else "The model stopped with an error."
    if _OUTPUT_MISMATCH in msg.lower():
        return ModelOutputError(text, 502)
    return UserError(text, 502)
