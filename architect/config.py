"""Architect's folders and its config.json file."""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from collections.abc import Callable
from urllib.parse import urlsplit

from architect import APP_ID
from architect import council as council_mod
from architect.schema import SPEAK_SPEEDS, SPEAK_VOICE_IDS, TALK_MODES, VOICE_DEVICES, VOICE_LANGUAGES, VOICE_QUALITIES

log = logging.getLogger(__name__)

DEFAULT_PORT = 8686  # gateway: web app + API on 127.0.0.1
DEFAULT_CLASSIC_PORT = 8687  # loopback-only proxy for llama.cpp's own "Llama Chat" UI
ENV_HOME = "ARCHITECT_LOCALAI_HOME"  # overrides the data folder (tests, portable use)
# The old name. It is also the standard variable of Architect Database / Instant Client, so it is
# honoured only when it can't be a database home (see _legacy_home).
LEGACY_ENV_HOME = "ARCHITECT_HOME"
MAX_IDLE_UNLOAD_MINUTES = 7 * 24 * 60  # a week; llama.cpp reads --sleep-idle-seconds as a 32-bit int
MAX_SEARXNG_URL = 300  # characters of the setting searxngUrl
# Whole-number settings with a range: key -> (lowest, highest).
INT_RANGES = {"screenMaxActions": (5, 30), "screenMaxMinutes": (2, 30)}
SCREEN_KEEP_DAYS = (0, 1, 7)  # the values of the setting screenKeepDays


@dataclass(frozen=True)
class Paths:
    data_dir: Path
    config: Path  # config.json
    devices: Path  # devices.json (paired devices, token hashes only)
    preset: Path  # presets.ini written for llama-server
    key: Path  # internal.key: API key shared only with llama-server
    hardware: Path  # hardware.json cache
    models_cache: Path  # models-cache.json (last folder scan)
    remote_state: Path  # remote.json (the port last shared through Tailscale)
    chats_dir: Path
    logs_dir: Path
    engine_dir: Path  # llama.cpp builds: engine/<tag>-<backend>/
    temp_dir: Path  # partial downloads
    projects_dir: Path  # projects/<projectId>/: project.json, files/, text/
    screens_dir: Path  # screens/<chatId>/<runId>/: what screen control saw and did
    toolstate_file: Path  # toolstate.json: what Architect's own checks found out (see ToolState)
    artifacts_dir: Path  # artifacts/<artifactId>.json: what replies made, with every version
    memory_dir: Path  # memory/app/ and memory/projects/<projectId>/: notes, one .md file per subject
    voice_dir: Path  # voice/engine/<tag>-<cuda|cpu>/ (whisper.cpp) and voice/models/ (Whisper models)
    speech_dir: Path  # speech/<voice pack>/ (Architect's voice: Kokoro and voices for other languages)

    @classmethod
    def at(cls, root: os.PathLike | str) -> Paths:
        r = Path(root)
        return cls(
            data_dir=r,
            config=r / "config.json",
            devices=r / "devices.json",
            preset=r / "presets.ini",
            key=r / "internal.key",
            hardware=r / "hardware.json",
            models_cache=r / "models-cache.json",
            remote_state=r / "remote.json",
            chats_dir=r / "chats",
            logs_dir=r / "logs",
            engine_dir=r / "engine",
            temp_dir=r / "tmp",
            projects_dir=r / "projects",
            screens_dir=r / "screens",
            toolstate_file=r / "toolstate.json",
            artifacts_dir=r / "artifacts",
            memory_dir=r / "memory",
            voice_dir=r / "voice",
            speech_dir=r / "speech",
        )

    @classmethod
    def default(cls) -> Paths:
        """%LOCALAPPDATA%\\Architect on Windows; ~/.config/architect (or the OS
        equivalent) elsewhere; ARCHITECT_LOCALAI_HOME overrides both.

        The old variable ARCHITECT_HOME is still honoured, but only for a folder that doesn't
        exist yet or holds nothing but Architect's own files: Architect Database and Instant Client
        set ARCHITECT_HOME to their own program folder."""
        env = custom_home()
        if env:
            return cls.at(env)
        return cls.standard()

    @classmethod
    def standard(cls) -> Paths:
        """The per-user data folder, ignoring the environment overrides."""
        if sys.platform == "win32":
            base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
            return cls.at(Path(base) / "Architect")
        if sys.platform == "darwin":
            return cls.at(Path.home() / "Library" / "Application Support" / "Architect")
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
        return cls.at(Path(base) / APP_ID)

    def ensure(self) -> None:
        for d in (self.data_dir, self.chats_dir, self.logs_dir, self.engine_dir, self.temp_dir,
                  self.projects_dir, self.screens_dir, self.artifacts_dir, self.memory_dir):
            d.mkdir(parents=True, exist_ok=True)


_OWN_NAMES = frozenset(Path(f).name for f in Paths.at("x").__dict__.values()) - {"x"}
_OWN_SUFFIXES = (".lock", ".broken", ".tmp")


def _legacy_home(value: str) -> str:
    """``value`` if the old ARCHITECT_HOME variable can be used as Architect's data folder, else "":
    the folder doesn't exist yet, or holds nothing but Architect's own files (and a config.json in it
    is Architect's)."""
    p = Path(value).expanduser()
    try:
        if not p.exists() or not p.is_dir():
            return value  # not created yet (or not a folder: Paths.ensure() reports that)
        cfg = p / "config.json"
        if cfg.is_file():
            data = read_json(cfg, None)
            if not (isinstance(data, dict) and isinstance(data.get("settings"), dict)):
                return ""
        with os.scandir(p) as it:
            names = [e.name for e in it]
        ours = all(n in _OWN_NAMES or n.lower().endswith(_OWN_SUFFIXES) for n in names)
        return value if ours else ""
    except OSError:
        return ""


def custom_home() -> str:
    """The data folder named by the environment (ARCHITECT_LOCALAI_HOME, or a usable legacy
    ARCHITECT_HOME), or "" for the standard per-user folder."""
    env = os.environ.get(ENV_HOME, "").strip()
    if env:
        return env
    legacy = os.environ.get(LEGACY_ENV_HOME, "").strip()
    return _legacy_home(legacy) if legacy else ""


def default_model_folders() -> list[str]:
    home = Path.home()
    return [str(home / "Models"), str(home / ".lmstudio" / "models"), str(home / "Downloads")]


def default_settings() -> dict[str, Any]:
    return {
        "userName": "",
        "startAtLogin": True,
        "openChatOnStartup": True,
        "openAs": "app",
        "autoLoadLastModel": True,
        "modelFolders": default_model_folders(),
        "remoteMode": "off",
        "keepAwake": True,
        "requireLoginOnPC": False,
        "idleUnloadMinutes": 0,
        "engineBackend": "auto",
        "enginePath": "",
        "checkUpdates": True,  # look for a newer llama.cpp once a day
        # ... and install it by itself: at most once a week, a build that has been out for a day,
        # while Architect has nothing to do; one that doesn't start is replaced by the one before.
        "engineAutoUpdate": True,
        # Architect's own updates from its GitHub releases: "auto" (download, and install when Architect
        # has nothing to do), "ask" (download, install when asked) or "off" (don't look).
        "appUpdates": "auto",
        "digitalRain": True,  # the background animation (falling glyphs) is shown at all
        "rainStrength": "quiet",  # how strong: "quiet" (barely there) or "full"
        "sendWithEnter": True,
        "artifacts": True,  # models are told how to make artifacts, and replies' artifacts are kept
        "memory": True,  # Architect's memory is read before every reply
        "memoryAuto": True,  # ... and Architect updates it by itself after replies
        # Voice typing (Architect 2.2): the microphone in the message box.
        "voice": True,
        "voiceQuality": "auto",  # auto | fast | balanced | best
        "voiceLanguage": "auto",  # auto (detected) or a language code (schema.VOICE_LANGUAGES)
        "voiceDevice": "auto",  # auto | gpu | cpu; only the PC can change it
        # Voice conversations (Architect 2.2): talk with Architect, which answers aloud.
        "talk": True,
        "speakVoice": "af_heart",  # schema.SPEAK_VOICE_IDS; af_heart = warm and calm
        "speakSpeed": "unhurried",  # slow | unhurried | natural | brisk
        "talkMode": "hands-free",  # hands-free (a pause ends your turn) | push (hold to talk)
        "talkInterrupt": True,  # talking while Architect speaks stops it
        # Tools. Only the PC itself may change these (architect.gateway.server.PC_ONLY_SETTINGS).
        "webSearch": True,  # the master switch: off = no chat can search the web
        "webSearchDefault": False,  # new chats start with web search switched on
        "searxngUrl": "",  # the owner's own SearXNG (searched first); may be on this PC or the home network
        "screenControl": False,  # the master switch of screen control
        "screenConfirm": "each",  # when screen control asks: before every action (the only mode so far)
        "screenMaxActions": 15,
        "screenMaxMinutes": 10,
        "screenKeepDays": 1,  # how long screenshots of screen runs are kept: 0 (until the run ends), 1 or 7
        # Machines (Architect 0.2): this machine lends its memory to the user's other machines that
        # paired with it (architect.cluster), and the name they see it under ("" = the computer's name).
        "lendMachine": False,
        "machineName": "",
        "lendMemory": False,
        # The council (Architect 0.2, architect.council): models that answer before the chosen one
        # in chats with the council switched on. Any device may change it.
        "councilModels": [],
    }


def default_config() -> dict[str, Any]:
    return {
        "version": 1,
        "settings": default_settings(),
        "lastModelId": "",
        "models": {},  # model id -> ModelSettings
        "engine": {  # which llama.cpp build is installed
            "tag": "",
            "backend": "",
            "serverPath": "",
            "installedAt": "",
            "lastUpdateCheck": 0.0,
            "latest": "",
            "note": "",  # why another build than planned was installed (shown in the status)
            "choice": "",  # the build type last asked for by hand ("auto", "cuda", ...): automatic updates keep it
            "autoNextTry": 0.0,  # no automatic update is tried before this time (seconds since 1970)
            "autoFailed": "",  # a build an automatic update installed that didn't start (not tried again)
        },
        "port": DEFAULT_PORT,
        "classicPort": DEFAULT_CLASSIC_PORT,
        "installedVersion": "",
        "downloaded": [],  # ids of models Architect downloaded into llama.cpp's cache ("user/repo:QUANT")
    }


CHOICES = _CHOICES = {
    "openAs": ("app", "browser"),
    "remoteMode": ("off", "tailscale", "lan"),
    "engineBackend": ("auto", "cuda", "vulkan", "cpu", "hip", "sycl", "custom"),
    "screenConfirm": ("each",),
    "rainStrength": ("quiet", "full"),
    "voiceQuality": VOICE_QUALITIES,
    "voiceLanguage": VOICE_LANGUAGES,
    "voiceDevice": VOICE_DEVICES,
    "speakVoice": SPEAK_VOICE_IDS,
    "speakSpeed": SPEAK_SPEEDS,
    "talkMode": TALK_MODES,
    "appUpdates": ("auto", "ask", "off"),
}


def clean_searxng_url(value: object) -> str | None:
    """The setting searxngUrl as it is stored, or None when it can't be one: "" (none), or an
    http(s) address with a host, without a user name or password, at most MAX_SEARXNG_URL
    characters. It may point at this PC or the home network on purpose."""
    if not isinstance(value, str):
        return None
    url = value.strip()
    if not url:
        return ""
    if len(url) > MAX_SEARXNG_URL or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch == "\\"
                                         for ch in url):
        return None
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - validates the port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None or parts.fragment:
        return None
    return url


def normalize(cfg: dict[str, Any]) -> dict[str, Any]:
    """Fill in anything missing or invalid, so older or hand-edited files work."""
    out = default_config()
    for k, v in cfg.items():
        if k not in out:
            continue
        if k in ("settings", "engine"):
            if isinstance(v, dict):  # (anything else: the defaults stay)
                out[k].update(v)
        else:
            out[k] = v
    s = out["settings"]
    d = default_settings()
    for key, choices in _CHOICES.items():
        if s.get(key) not in choices:
            s[key] = d[key]
    for key, default in d.items():
        if type(s.get(key)) is not type(default):
            # bools must stay bools, lists lists, etc.
            if isinstance(default, int) and not isinstance(default, bool) and isinstance(s.get(key), (int, float)) \
                    and not isinstance(s.get(key), bool) and math.isfinite(s[key]):
                s[key] = int(s[key])
            else:
                s[key] = default
    s["idleUnloadMinutes"] = max(0, min(MAX_IDLE_UNLOAD_MINUTES, s["idleUnloadMinutes"]))
    for key, (lo, hi) in INT_RANGES.items():
        s[key] = max(lo, min(hi, s[key]))
    if s["screenKeepDays"] not in SCREEN_KEEP_DAYS:
        s["screenKeepDays"] = d["screenKeepDays"]
    s["searxngUrl"] = clean_searxng_url(s["searxngUrl"]) or ""
    s["modelFolders"] = [str(f) for f in s["modelFolders"] if isinstance(f, str) and f.strip()]
    s["councilModels"] = council_mod.clean_members(s["councilModels"])
    # Per-model settings: an object of objects (an entry of any other kind is dropped).
    models = out["models"] if isinstance(out["models"], dict) else {}
    out["models"] = {mid: ms for mid, ms in models.items() if isinstance(mid, str) and isinstance(ms, dict)}
    e = out["engine"]
    for key, default in default_config()["engine"].items():
        if isinstance(default, str):
            if not isinstance(e.get(key), str):
                e[key] = default
        elif isinstance(e.get(key), bool) or not isinstance(e.get(key), (int, float)) or not math.isfinite(e[key]):
            e[key] = default  # lastUpdateCheck: a time in seconds
    for key in ("version", "installedVersion"):
        default = default_config()[key]
        if type(out[key]) is not type(default):
            out[key] = default
    dl = out.get("downloaded")
    out["downloaded"] = list(dict.fromkeys(x for x in dl if isinstance(x, str) and x)) if isinstance(dl, list) else []
    for key, default in (("port", DEFAULT_PORT), ("classicPort", DEFAULT_CLASSIC_PORT)):
        p = out.get(key)
        if not isinstance(p, int) or isinstance(p, bool) or not (1 <= p <= 65535):
            out[key] = default
    if out["classicPort"] == out["port"]:
        out["classicPort"] = out["port"] + 1
    if not isinstance(out["lastModelId"], str):
        out["lastModelId"] = ""
    return out


def _fill_in_folder_variables(cfg: dict[str, Any]) -> None:
    """Architect 1.0 stored model folders as typed (``%USERPROFILE%\\AI``, ``~/Models``) and filled
    in the variables at every scan. The scan now uses stored folders as they are, so they are
    filled in here, as the file is read (a folder listed twice that way is kept once)."""
    s = cfg["settings"]
    out: list[str] = []
    for f in s["modelFolders"]:
        if "%" in f or "$" in f or f.startswith("~"):
            f = os.path.expanduser(os.path.expandvars(f))
        if f not in out:
            out.append(f)
    s["modelFolders"] = out


class ConfigStore:
    """Thread-safe owner of config.json. get() returns a deep copy; update()
    applies a function to a copy and saves it atomically.

    Only a damaged file (not JSON, not an object, or contents Architect can't make sense of) is set
    aside and replaced by the defaults. A value of the wrong kind in an otherwise good file is
    replaced by its default (see normalize). When
    the file exists but can't be read (on Windows usually another program holding it open for a
    moment), the read is retried; if it still fails, Architect runs on the defaults in memory
    (``unreadable`` is True) and never writes them over the file, so nothing the user set up is
    lost. refresh() and every update() try to read the file again first; once it can be read, its
    settings replace the stand-in defaults."""

    READ_ATTEMPTS = 8
    READ_RETRY_SECONDS = 0.15

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.unreadable = False  # True while config.json exists but can't be read
        self._cfg = self._load()
        if not self.unreadable:
            write_json_atomic(self.path, self._cfg)

    def _read_raw(self, attempts: int) -> Any:
        """The parsed file. Raises FileNotFoundError, ValueError (damaged) or OSError (unreadable
        after ``attempts`` tries)."""
        last: OSError | None = None
        for attempt in range(attempts):
            try:
                text = self.path.read_text(encoding="utf-8")
            except FileNotFoundError:
                raise
            except OSError as e:  # e.g. PermissionError: a scanner or backup tool has it open
                last = e
                if attempt + 1 < attempts:
                    time.sleep(self.READ_RETRY_SECONDS)
                continue
            raw = json.loads(text)  # ValueError (UnicodeDecodeError is one too) = damaged
            if not isinstance(raw, dict):
                raise ValueError("config is not an object")
            return raw
        assert last is not None
        raise last

    def _load(self, attempts: int = 0, *, again: bool = False) -> dict[str, Any]:
        """The file's config (defaults when there is none or it is damaged). Sets ``unreadable``.
        ``again``: a retry while it couldn't be read, which is logged only when it works."""
        try:
            raw = self._read_raw(attempts or self.READ_ATTEMPTS)
        except FileNotFoundError:
            self.unreadable = False
            return default_config()
        except ValueError:
            return self._set_aside()
        except OSError as e:
            if not again:
                log.error("Can't read %s (%s); using default settings until it can be read.", self.path, e)
            self.unreadable = True
            return default_config()
        try:
            cfg = normalize(raw)
            _fill_in_folder_variables(cfg)
        except Exception:  # noqa: BLE001 - a file Architect can't make sense of must never stop it from starting
            log.exception("%s has contents Architect can't use; starting with default settings.", self.path)
            return self._set_aside()
        if again:
            log.info("%s can be read again; using the settings in it.", self.path)
        self.unreadable = False
        return cfg

    def _set_aside(self) -> dict[str, Any]:
        """Keep a damaged file for inspection (config.json.broken-<time>) and start fresh, so
        Architect always opens."""
        try:
            self.path.rename(self.path.with_name(f"{self.path.name}.broken-{int(time.time())}"))
        except OSError:
            pass
        self.unreadable = False
        return default_config()

    def _reload_if_unreadable(self) -> None:
        """With self._lock held: read a file that couldn't be read before, once and without
        waiting (callers run on the event loop), and use it from now on if that works."""
        if self.unreadable:
            loaded = self._load(attempts=1, again=True)
            if not self.unreadable:
                self._cfg = loaded

    def refresh(self) -> bool:
        """Switch to the file's settings if it couldn't be read so far and now can be. True when
        the config in memory is the file's (always, unless it still can't be read). Call it before
        settings are shown or changed, so the stand-in defaults are never taken for the user's."""
        if not self.unreadable:
            return True
        with self._lock:
            self._reload_if_unreadable()
            return not self.unreadable

    def get(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._cfg)

    def update(self, fn: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        with self._lock:
            self._reload_if_unreadable()
            nxt = copy.deepcopy(self._cfg)
            fn(nxt)
            nxt = normalize(nxt)
            if not self.unreadable:
                write_json_atomic(self.path, nxt)
            self._cfg = nxt
            return copy.deepcopy(nxt)


class ToolState:
    """toolstate.json: what Architect's own checks found out about this PC and its models. It is
    state, not settings: no route writes it directly, and losing it only means that a check runs
    again.

    * ``caps``: model id -> the capabilities seen the last time that model was loaded (a dict;
      ``{"tools": bool, ...}``), for the model list.
    * ``screenCheck``: the result of "Check this PC" (with the display scaling and the time).
    * ``screenModels``: key (model id plus the projector file's size and date) -> the result of
      "Test this model".

    Thread-safe. Values are plain JSON; get() and the readers return copies. A file that is
    missing or damaged counts as empty; keys this version doesn't know are kept. When the file
    can't be written (disk full), the change is kept in memory and logged."""

    KEYS = ("caps", "screenCheck", "screenModels")
    MAX_ENTRIES = 500  # models remembered in caps and in screenModels (the oldest are dropped)

    def __init__(self, path: os.PathLike | str):
        self.path = Path(path)
        self._lock = threading.Lock()
        raw = read_json(self.path, None)
        self._state: dict[str, Any] = self._clean(raw if isinstance(raw, dict) else {})

    @classmethod
    def _clean(cls, raw: dict[str, Any]) -> dict[str, Any]:
        out = dict(raw)
        for key in cls.KEYS:
            if not isinstance(out.get(key), dict):
                out[key] = {}
        for key in ("caps", "screenModels"):
            entries = {k: v for k, v in out[key].items() if isinstance(k, str) and isinstance(v, dict)}
            out[key] = dict(list(entries.items())[-cls.MAX_ENTRIES:])
        return out

    def get(self) -> dict[str, Any]:
        """Everything, as a copy: {"caps": {...}, "screenCheck": {...}, "screenModels": {...}}."""
        with self._lock:
            return copy.deepcopy(self._state)

    def update(self, fn: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        """Apply ``fn`` to a copy of everything and save it atomically. Returns a copy."""
        with self._lock:
            nxt = copy.deepcopy(self._state)
            fn(nxt)
            nxt = self._clean(nxt)
            if nxt != self._state:
                self._state = nxt
                try:
                    write_json_atomic(self.path, nxt)
                except OSError as e:
                    log.warning("Can't save %s (%s); it will be written again at the next change.",
                                self.path.name, e)
            return copy.deepcopy(nxt)

    def _entry(self, group: str, key: str) -> dict[str, Any] | None:
        with self._lock:
            value = self._state[group].get(key)
            return copy.deepcopy(value) if isinstance(value, dict) else None

    def _set_entry(self, group: str, key: str, value: dict[str, Any] | None) -> None:
        def change(state: dict[str, Any]) -> None:
            state[group].pop(key, None)  # (a changed entry counts as the newest)
            if value is not None:
                state[group][key] = dict(value)

        self.update(change)

    def caps(self, model_id: str) -> dict[str, Any] | None:
        """The last known capabilities of that model, or None when it was never loaded."""
        return self._entry("caps", model_id)

    def set_caps(self, model_id: str, caps: dict[str, Any] | None) -> None:
        """Remember (or, with None, forget) what a model can do."""
        self._set_entry("caps", model_id, caps)

    def screen_check(self) -> dict[str, Any]:
        """The stored result of "Check this PC" ({} when it never ran)."""
        with self._lock:
            return copy.deepcopy(self._state["screenCheck"])

    def set_screen_check(self, result: dict[str, Any] | None) -> None:
        self.update(lambda state: state.__setitem__("screenCheck", dict(result or {})))

    def screen_model(self, key: str) -> dict[str, Any] | None:
        """The stored pointing-test result under that key, or None."""
        return self._entry("screenModels", key)

    def set_screen_model(self, key: str, result: dict[str, Any] | None) -> None:
        self._set_entry("screenModels", key, result)


def write_json_atomic(path: os.PathLike | str, value: Any) -> None:
    data = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
    write_bytes_atomic(path, data.encode("utf-8"))


def write_bytes_atomic(path: os.PathLike | str, data: bytes) -> None:
    """Write via a temp file in the same folder + rename, so a crash never
    leaves a half-written file. Retries the rename briefly on Windows, where
    antivirus scanners can hold files open for a moment."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.tmp-", dir=str(p.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(10):
            try:
                os.replace(tmp, p)
                break
            except PermissionError:
                if sys.platform != "win32" or attempt == 9:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def read_json(path: os.PathLike | str, default: Any = None) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return default
