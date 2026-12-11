"""Architect's core: wires every module together and implements schema.Backend.

Threading model: everything here runs on one asyncio event loop. The tray icon
(architect.tray) runs on the main thread and calls back through ``call_soon``.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import datetime
import json
import logging
import math
import os
import platform
import re
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from architect import APP_NAME, __version__
from architect import artifacts as artifacts_mod
from architect import chats as chats_mod
from architect import cluster as cluster_mod
from architect import council as council_mod
from architect import diagnose as diagnose_mod
from architect import engine as engine_mod
from architect import hardware as hardware_mod
from architect import llamasrv
from architect import memkeeper as memkeeper_mod
from architect import memory as memory_mod
from architect import models as models_mod
from architect import projects as projects_mod
from architect import remote as remote_mod
from architect import screen as screen_mod
from architect import selfupdate
from architect import threads as threads_mod
from architect import toolkit as toolkit_mod
from architect import speech as speech_mod
from architect import voice as voice_mod
from architect import websearch
from architect.config import (
    CHOICES, INT_RANGES, MAX_IDLE_UNLOAD_MINUTES, MAX_SEARXNG_URL, SCREEN_KEEP_DAYS, ConfigStore, Paths, ToolState,
    clean_searxng_url, default_settings,
)
from architect.schema import (
    MSG_LOCKED_DEVICE,
    MSG_LOCKED_PC,
    MSG_PROJECT_GONE,
    MSG_SETTINGS_STALE,
    CatalogEntry,
    Chat,
    ChatSummary,
    EngineInfo,
    Hardware,
    Message,
    Model,
    ModelSettings,
    NotFound,
    Project,
    ProjectFile,
    ProjectSummary,
    RemoteStatus,
    ScreenCheck,
    ScreenTest,
    Settings,
    Status,
    StreamEvent,
    UserError,
    WebStatus,
)
from architect.tools import clean_name
from architect.tools.web import PageReader

log = logging.getLogger(__name__)

# How long a chat waits for its model to finish loading before giving up.
LOAD_WAIT_SECONDS = 15 * 60
# How often a waiting chat starts loading its model again when it was unloaded meanwhile (a crash,
# llama.cpp restarting, another program asking for another model).
LOAD_KICKS = 3
UPDATE_CHECK_INTERVAL = 24 * 3600
# Architect's own updates (architect.selfupdate): the first look a little after start, then every few
# hours; with "Install updates automatically", a downloaded update is installed once Architect has
# had nothing to do for APP_UPDATE_QUIET_SECONDS (no reply, thread, download or screen run).
APP_UPDATE_FIRST_CHECK = 90.0
APP_UPDATE_INTERVAL = 6 * 3600
APP_UPDATE_TICK = 60.0
APP_UPDATE_QUIET_SECONDS = 10 * 60
APP_UPDATE_RETRY_SECONDS = 30 * 60
# llama.cpp's automatic updates (the setting engineAutoUpdate, with checkUpdates): once the installed
# build is ENGINE_UPDATE_EVERY old and the daily check knows a newer one, the newest build that has
# been out for ENGINE_SETTLE_SECONDS (of the ENGINE_RELEASES_LOOKED_AT newest) is installed after
# Architect has been quiet for APP_UPDATE_QUIET_SECONDS. One try a day at most (an hour later when
# Architect got busy while it downloaded); a build that doesn't start is replaced by the one from
# before and isn't tried again, and the next try waits ENGINE_UPDATE_EVERY.
ENGINE_UPDATE_EVERY = 7 * 24 * 3600
ENGINE_SETTLE_SECONDS = 24 * 3600
ENGINE_UPDATE_RETRY_SECONDS = 24 * 3600
ENGINE_BUSY_RETRY_SECONDS = 3600
ENGINE_RELEASES_LOOKED_AT = 40
# An unload Architect asked for is remembered until llama.cpp reports the model as gone, at most this
# long (after that Architect shows whatever llama.cpp reports about the model).
ARCHITECT_UNLOAD_GRACE = 60.0
# How long a model switch waits for the models it asked llama.cpp to unload to be gone (llama.cpp
# gives a model's process 10 seconds to exit before it kills it), and how long a switch goes on
# in all while llama.cpp has no room for the new model yet.
UNLOAD_WAIT_SECONDS = 20.0
SWITCH_WAIT_SECONDS = 45.0
# States in which llama.cpp has a process running for a model.
_RUNNING = ("loaded", "loading", "sleeping")
# How long stop() waits for cancelled background tasks to end (each time it waits).
STOP_TASKS_SECONDS = 5.0

MSG_DOWNLOAD_INTERRUPTED = ("The download stopped because llama.cpp restarted. Download it again to continue "
                            "where it stopped.")
MSG_DOWNLOAD_UNFINISHED = ("This download didn't finish. Download it again to continue where it stopped, or "
                           "cancel it to delete the partial files.")
MSG_SETTINGS_UNREADABLE = ("Architect can't open its settings file right now (another program may be using it), "
                           "so it can't save changes. Try again in a moment.")
MSG_ENGINE_RESTARTING = "llama.cpp is restarting. Try again in a moment."
_LOG_TAIL_MARK = "\n\nLast lines of its log:"

_SETTINGS_KEYS = set(default_settings().keys())
_SETTING_LABELS = {
    "openAs": "Open chats in", "remoteMode": "Remote access", "engineBackend": "The llama.cpp version",
    "startAtLogin": "Open at login" if sys.platform == "darwin" else "Start with Windows",
    "openChatOnStartup": "Open chat at startup",
    "autoLoadLastModel": "Load the last model at startup", "requireLoginOnPC": "Require pairing on this PC too",
    "checkUpdates": "Check for updates", "engineAutoUpdate": "Install llama.cpp updates by itself",
    "appUpdates": "Architect updates", "digitalRain": "Background animation", "rainStrength": "Background animation", "sendWithEnter": "Send with Enter",
    "keepAwake": "Keep this PC awake", "artifacts": "Artifacts", "memory": "Memory",
    "memoryAuto": "Updating the memory",
    "voice": "Voice typing", "voiceQuality": "Voice typing quality", "voiceLanguage": "The language you speak",
    "voiceDevice": "Where voice typing runs",
    "talk": "Voice conversations", "speakVoice": "Architect's voice", "speakSpeed": "How fast Architect speaks",
    "talkMode": "How you take turns", "talkInterrupt": "Interrupt by talking",
    "webSearch": "Web search", "webSearchDefault": "Web search in new chats",
    "searxngUrl": "The address of your own search service", "screenControl": "Screen control",
    "screenMaxActions": "Actions per screen run", "screenMaxMinutes": "Minutes per screen run",
    "screenKeepDays": "How long screenshots are kept",
    "lendMachine": "Let my other machines use this one", "machineName": "This machine's name",
    "lendMemory": "Lend this computer's memory too",
    "councilModels": "The council",
}
MSG_SCREEN_CONFIRM = "Architect 2.0 asks before every action."
MSG_SEARXNG_URL = (f"The address of your own search service must start with http:// or https:// and have no "
                   f"user name or password (at most {MAX_SEARXNG_URL} characters).")
MSG_SCREEN_KEEP_DAYS = "Screenshots can be kept for 0 days (deleted after each run), 1 day or 7 days."
# Why screen control was switched off for a chat (design 1.4): a device that is not the PC wrote
# to the chat or to its project. {device} is the device's name.
MSG_DISARMED_BY_DEVICE = "Switched off: this chat was changed from {device}."
ANOTHER_DEVICE = "another device"
# Screen control (design 1.4, 3.5, 3.6): the native questions and the answers around them.
SCREEN_QUESTION_TITLE = "Architect: screen control"
SCREEN_QUESTION = ("Allow Architect to control the mouse and keyboard of this PC?\n\n"
                   "The model will be able to click and type in your programs, only in chats where you switch it "
                   "on. It asks before every action. It can make mistakes, so watch while it works. Press Esc at "
                   "any time to stop it.")
CONFIRM_TITLE = "Architect: please confirm"
CONFIRM_QUESTIONS = {
    "pair-code": "Make a pairing code for a new device?", "api-key": "Make a new API key?",
    "remote": "Change remote access?", "requireLoginOnPC": 'Change "Require pairing on this PC"?',
    "searxngUrl": "Change the SearXNG address?",
}
CONFIRM_WHY = "You are seeing this because screen control is switched on."
MSG_SCREEN_STAYS_OFF = "Screen control stays off."
MSG_CHECK_PC_FIRST = "Check this PC first."
MSG_SHOT_GONE = "That screenshot isn't there any more."
MSG_TEST_NEEDS_MODEL = "Load a model first. Then test it."
MSG_TEST_NEEDS_VISION = "This model can't see pictures, so it can't be tested for screen control."
MSG_TEST_NEEDS_TOOLS = "This model can't use tools, so it can't be tested for screen control."
SCREEN_TICK_SECONDS = 60.0  # how often switched-on chats are checked for their 30 minutes
SCREEN_PURGE_SECONDS = 24 * 3600.0  # screenshots past their keep-days are removed once a day
_MODEL_SETTINGS_KEYS = {
    "contextSize", "gpuLayers", "thinking", "temperature", "topP", "topK", "minP",
    "presencePenalty", "vision", "systemPrompt", "placement",
}
PLACEMENTS = ("auto", "local", "pool")
RPC_RETRY_SECONDS = 600.0  # a llama.cpp build a lending machine couldn't get is tried again after this


async def _test_pointer(model_id: str, messages: list[dict], on_delta: Any, *, extra: Optional[dict] = None) -> dict:
    """The model of "Test this model" with ARCHITECT_TEST_SCREEN=fake: it points at the middle of the
    button it was asked for, so the browser smoke test can switch screen control on."""
    text = ""
    for part in (messages[-1].get("content") if messages else None) or []:
        if isinstance(part, dict) and part.get("type") == "text":
            text = str(part.get("text") or "")
    found = re.search(r"labelled (\d+)", text)
    rect = dict(screen_mod.POINTING_BUTTONS).get(int(found.group(1))) if found else None
    if rect is None:
        return {"content": "", "stats": {"promptTokens": 40}}
    w, h = screen_mod.PICTURE_SIZE
    x = (rect[0] + rect[2]) * 500 // w
    y = (rect[1] + rect[3]) * 500 // h
    call = {"id": "call_test", "name": "computer", "arguments": json.dumps({"action": "left_click", "x": x, "y": y})}
    return {"content": "", "toolCalls": [call], "stats": {"promptTokens": 940}}


class _Subscription:
    """Async iterator of Status snapshots; only the newest one is kept."""

    def __init__(self, app: App):
        self._app = app
        self._queue: asyncio.Queue[Status] = asyncio.Queue(maxsize=1)
        self._closed = False
        self.push(app.status())

    def push(self, status: Status) -> None:
        if self._closed:
            return
        if self._queue.full():
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self._queue.put_nowait(status)

    def __aiter__(self) -> AsyncIterator[Status]:
        return self._gen()

    async def _gen(self) -> AsyncIterator[Status]:
        while not self._closed:
            yield await self._queue.get()

    def close(self) -> None:
        self._closed = True
        self._app._subs.discard(self)


class App:
    """The running Architect instance. Create it, ``await start()``, and
    ``await stop()`` on exit."""

    def __init__(self, paths: Optional[Paths] = None, *, headless: bool = False,
                 port: Optional[int] = None, server_path_override: Optional[str] = None,
                 tray: Any = None):
        self.paths = paths or Paths.default()
        self.paths.ensure()
        self.config = ConfigStore(self.paths.config)
        if port:
            self.config.update(lambda c: c.__setitem__("port", port))
        self.headless = headless
        self.tray = tray
        self._server_path_override = server_path_override
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.quit_event = asyncio.Event()
        self.server_log = llamasrv.RingLog(2000, str(self.paths.logs_dir / "llama-server.log"))
        self.app_log = llamasrv.RingLog(2000, None)
        self.voice_log = llamasrv.RingLog(1000, str(self.paths.logs_dir / "whisper-server.log"))

        # State shown in Status
        self._hw: Hardware = hardware_mod.load_cached(self.paths.hardware) or {}
        self._local: list[models_mod.LocalModel] = models_mod.load_scan_cache(self.paths.models_cache)
        self._router_models: dict[str, llamasrv.RouterModel] = {}
        self._engine_status: dict[str, Any] = {"state": "missing"}
        self._server_status: dict[str, Any] = {"state": "stopped"}
        self._model_status: dict[str, Any] = {}
        self._downloads: dict[str, dict[str, Any]] = {}
        self._remote_status: RemoteStatus = {"mode": "off", "state": "off"}
        self._subs: set[_Subscription] = set()
        self._emit_handle: Optional[asyncio.TimerHandle] = None
        self._model_changed = asyncio.Event()

        self.installer = engine_mod.Installer(self.paths.engine_dir, self.paths.temp_dir)
        # Architect's own updates, from its GitHub releases (see architect/selfupdate.py).
        # On a Mac it quits Architect once the update helper runs (on Windows, Setup closes it).
        self.updater = selfupdate.AppUpdater(self.paths.data_dir, self.paths.logs_dir, on_change=self._emit,
                                             quit_app=self.quit)
        self._app_update_quiet_since: Optional[float] = None
        self._app_update_retry_at = 0.0
        self._engine_update_quiet_since: Optional[float] = None  # llama.cpp's own automatic updates
        self.supervisor: Optional[llamasrv.Supervisor] = None
        self._supervisor_lock = asyncio.Lock()
        self._install_task: Optional[asyncio.Task] = None
        self._tasks: list[asyncio.Task] = []
        self._stopping = False  # stop() has begun
        self._events_task: Optional[asyncio.Task] = None
        self._presets_sig = ""
        self._presets_lock = threading.Lock()
        self._devices_cache: Optional[tuple[str, float, list[str]]] = None
        self._engine_present = False  # a llama-server program exists (whatever the install state)
        self._custom_engine_missing = ""  # the custom llama-server path, when it no longer exists
        self._pending_load = False  # load lastModelId as soon as llama.cpp runs
        self._booting = False  # the first start of llama.cpp hasn't begun yet
        self._reload_after_recovery = ""  # the model that was in use when llama.cpp crashed
        # How Architect's own unloads are followed (see _ask_unload and _apply_architect_view):
        self._architect_unloads: dict[str, float] = {}  # model id -> when Architect asked to unload it (until it is gone)
        self._dismissed: dict[str, float] = {}  # model id -> when a model Architect unloaded was seen to be gone
        self._load_sent: dict[str, float] = {}  # model id -> when llama.cpp last accepted Architect's load of it
        self._load_lock = asyncio.Lock()  # one model switch at a time (see _load)
        # The council (architect.council): while its members answer, llama.cpp is theirs.
        self.gate = council_mod.ModelGate()
        self._council_target = ""  # the member a council is loading or using ("" = none)
        self._loading_target = ""  # the model a switch is bringing up; shown as loading meanwhile
        self._unload_gen = 0  # counts the user's "Unload" presses
        self._download_sent: dict[str, float] = {}  # model id -> when the router accepted the download
        self._sse_connected = False
        self._poll_wake = asyncio.Event()
        self._rescan_lock = asyncio.Lock()
        self._find_task: Optional[asyncio.Task] = None  # the search for models already on this PC
        self._find_cancel = threading.Event()
        self._remote_applying = 0
        self._remote_listen_error = ""  # home network mode: the gateway couldn't listen on 0.0.0.0
        self._sizes: dict[str, tuple[float, int]] = {}  # downloaded model id -> (checked at, bytes)
        # Settings revisions: GET /api/settings includes "revision"; a PUT that carries an older one
        # applies only the fields that client changed (see update_settings).
        self._settings_rev = int(time.time() * 1000)
        self._settings_snaps: OrderedDict[int, dict] = OrderedDict()
        self._settings_snaps[self._settings_rev] = copy.deepcopy(self.config.get()["settings"])

        self.chat_store = chats_mod.ChatStore(self.paths.chats_dir)
        # The toolkit of Architect 2.0. What Architect found out by itself (never settings):
        self.toolstate = ToolState(self.paths.toolstate_file)
        # What each loaded model can do (GET /props), and the last known value per model on disk.
        self.caps = toolkit_mod.CapsCache(self._router_client, self.toolstate, on_change=self._emit)
        self._seen_states: dict[str, str] = {}  # model id -> its status at the last _emit (see _track_models)
        self.testing = toolkit_mod.in_test_mode()  # ARCHITECT_TEST_TOOLS: read once, here
        if self.testing:
            search, pages = toolkit_mod.canned_web()
        else:
            search = websearch.Search(searxng_url=lambda: str(self.config.get()["settings"].get("searxngUrl") or ""))
            pages = PageReader()
        # Each part is None until its package wires it in. Status.features lists what is there
        # (see _features), and until then the Backend methods of a part answer NotYet.
        # Projects: folders under projects/, files read one at a time in a child process.
        self.project_store: Any = projects_mod.ProjectStore(self.paths.projects_dir, tokenize=self._count_tokens)
        # Architect 2.1: what replies made (artifacts) and what Architect remembers (memory). Both are
        # plain files on the PC and belong to no model.
        self.artifact_store = artifacts_mod.ArtifactStore(self.paths.artifacts_dir)
        self.memory_store = memory_mod.MemoryStore(self.paths.memory_dir)
        self._memory_rev = 0  # Status.memory.version: changes when Architect's own memory changes
        # Screen control: one controller for the whole PC. Its backend is Windows' own (WinScreen),
        # a drawn stand-in when ARCHITECT_TEST_SCREEN=fake (never in the installed program), or None
        # elsewhere: then screen control simply isn't available, but its banner and Stop are.
        backend = screen_mod.make_backend()
        self.screen_testing = isinstance(backend, screen_mod.TestScreen)
        self._diagnosing = False  # "Save a test report" is running
        self.screen: Any = screen_mod.ScreenController(
            backend, settings=lambda: self.config.get()["settings"], state=self.toolstate,
            shots_dir=self.paths.screens_dir, on_change=self._emit, names=self._screen_names,
            ports=self._screen_ports)
        self._armed_seen: set[str] = set()  # chats switched on here (Status.screen.armed reads them)
        self._owed: dict[str, str] = {}  # chat id -> the notice owed to the reply of a device's message
        self.toolkit: Any = toolkit_mod.Toolkit(  # tools in chats, web search, project knowledge
            settings=lambda: self.config.get()["settings"], caps=self.caps.get, fetch_caps=self.caps.current,
            sees_pictures=self._model_vision, router=self._router_client, search=search, pages=pages,
            projects=self.project_store,
            test_tools=toolkit_mod.make_test_tools() if self.testing else (), caps_reported=self.caps.reported,
            model_name=self._model_name, device_name=self._device_name, screen=self.screen,
            screen_key=self._screen_key, screen_stop=self._screen_stop, sampling_changed=self._sampling_changed,
            screen_owed=self._screen_owed, memory=self.memory_store)
        self.chat_manager = chats_mod.ChatManager(
            self.chat_store, self._complete, self._current_model, self._ensure_loaded,
            sees_pictures=self._model_vision, tools=self.toolkit, control_tags=self._control_tags,
            load_epoch=lambda: self.caps.epoch, effort=self._effort, sender=self._send_queued,
            blocked=lambda: bool(self.screen.active_chat()),
            sealer=self._seal_reply, on_start=self._reply_started, on_done=self._reply_done,
            on_feedback=lambda chat_id, text: self.keeper.feedback(chat_id, text),
            council=council_mod.Council(members=self._council_members, load=self._council_load,
                                        session=self._council_session, plan=self._council_plan,
                                        sits_out=self._council_sits_out))
        # Architect 2.1: project threads (chats of a project that work by themselves, one at a
        # time) and the keeper that updates the memory after a reply, when the PC is quiet.
        self.threads = threads_mod.ThreadRunner(
            self.chat_store, send=self._architect_send,
            regenerate=lambda chat_id: self.chat_manager.regenerate(chat_id, via="architect"),
            stop=self.chat_manager.stop, generating=self.chat_manager.generating, busy=self.chat_manager.busy,
            project_name=self._project_name, remember=self._project_remember,
            noted=lambda scope, subject, note, chat: self.keeper.noted(scope, subject, note, chat),
            made=lambda chat_id: self.artifact_store.list([chat_id]),
            web_default=lambda: self.config.get()["settings"].get("webSearch") is True
            and self.config.get()["settings"].get("webSearchDefault") is True,
            blocked=lambda: bool(self.screen.active_chat()) or self._diagnosing, changed=self._emit)
        self.toolkit.threads = self.threads
        self.keeper = memkeeper_mod.MemoryKeeper(
            self.memory_store, self.chat_store, self.paths.memory_dir / "keeper.json",
            complete=self._keeper_complete, model=self._keeper_model,
            enabled=lambda: self.config.get()["settings"].get("memory") is True
            and self.config.get()["settings"].get("memoryAuto") is True,
            free=self._keeper_free, project_name=self._project_name, changed=self._memory_changed)
        # Architect 2.2: voice typing (whisper.cpp, started when someone dictates). ARCHITECT_TEST_WHISPER names
        # tools/mockwhisper.py for the tests (run with this Python).
        mock = os.environ.get("ARCHITECT_TEST_WHISPER", "").strip()
        self.voice = voice_mod.Voice(
            self.paths.voice_dir, self.paths.temp_dir, settings=lambda: self.config.get()["settings"],
            hardware=lambda: self._hw, changed=self._emit, log_sink=self.voice_log,
            server_command=[sys.executable, mock] if mock else None)
        # Architect 2.2: Architect's own voice for voice conversations (Kokoro through sherpa-onnx, in a
        # helper process started when Architect first speaks). Its lines go to the voice log too.
        self.speech = speech_mod.Speech(
            self.paths.speech_dir, self.paths.temp_dir, settings=lambda: self.config.get()["settings"],
            hardware=lambda: self._hw, changed=self._emit, log_sink=self.voice_log)
        cfg = self.config.get()
        # remote.json remembers the port last shared through Tailscale, so that share is still
        # recognised as Architect's own after the port changes (--port).
        self.remote = remote_mod.RemoteManager(remote_mod.Tailscale(), cfg["port"],
                                               state_path=self.paths.remote_state)
        # Machines (Architect 0.2): the user's other machines lend this one their memory, or this
        # one lends its memory to them. See architect/cluster.py.
        self._rpc_task: Optional[asyncio.Task] = None
        self._rpc_installing: Optional[dict[str, Any]] = None  # {"tag", "progress"} while getting a build
        self._rpc_failed: dict[str, tuple[float, str]] = {}  # tag -> (when, why) for builds that failed
        self._pool_sig = ""  # the --rpc values in presets.ini when it was last written
        self._pooled: set[str] = set()  # models presets.ini lets use the other machines
        self.cluster = cluster_mod.Cluster(
            self.paths.data_dir / "machines.json", data_dir=self.paths.data_dir, version=__version__,
            hardware=lambda: self._hw,
            engine=cluster_mod.EngineHooks(tag=self._engine_tag, backend=self._engine_backend,
                                           rpc_folder=self._rpc_folder, want_build=self._want_rpc_build,
                                           installing=lambda: dict(self._rpc_installing)
                                           if self._rpc_installing else None,
                                           problem=self._rpc_problem),
            settings=lambda: self.config.get()["settings"], on_change=self._pool_changed, on_status=self._emit)
        self.gateway = None  # created in start()

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        from architect.gateway import Gateway

        self.loop = asyncio.get_running_loop()
        cfg = self.config.get()
        web_dir = Path(__file__).with_name("web")
        self.gateway = Gateway(self, port=cfg["port"], classic_port=cfg["classicPort"],
                               devices_path=self.paths.devices, web_dir=web_dir, version=__version__)
        await self.gateway.start()  # first: the window can open right away
        log.info("Architect %s listening on %s", __version__, self.gateway.local_url())

        self._sync_start_at_login()
        self._refresh_engine_status()
        self._spawn(self._detect_hardware())
        self._booting = self._engine_present
        self._spawn(self._boot_server())
        self._spawn(self._rescan_loop_once())
        # Also when "off": removes a Tailscale share a crash may have left behind.
        self._spawn(self._apply_remote(cfg["settings"]["remoteMode"], quiet=True))
        self._spawn(self._remote_watch_loop())
        self._spawn(self._update_check_loop())
        try:
            self.updater.startup()  # did an update that was being installed arrive?
        except Exception:  # noqa: BLE001
            log.exception("reading the update state failed")
        if not os.environ.get(selfupdate.DISABLE_ENV):  # (also llama.cpp's automatic updates)
            self._spawn(self._app_update_loop())
            self._spawn(self._engine_update_loop())
        try:
            await self.project_store.start()  # files left waiting at the last exit are read now
        except Exception:  # noqa: BLE001 - Projects still open; reading starts with the next upload
            log.exception("starting to read project files failed")
        self._spawn(self._screen_loop())  # screenshots past their days go now and once a day
        self.threads.start()  # threads that were at work when Architect was closed go on
        self.keeper.start()
        try:
            await self.cluster.start()
        except Exception:  # noqa: BLE001 - everything else works without the other machines
            log.exception("starting the machines feature failed")
        self._spawn(self.cluster.refresh_addresses())
        self._emit()

    async def stop(self) -> None:
        self._stopping = True  # from now on _spawn() starts no new work
        self._find_cancel.set()  # a search for models ends its thread at the next folder
        self.screen.stop("quit")  # first: no more input, before anything else is taken down
        await self._cancel_background(STOP_TASKS_SECONDS)
        for part in (self.threads, self.keeper):  # before the chats: nothing new is sent
            try:
                await asyncio.wait_for(part.close(), 5)
            except Exception:  # noqa: BLE001
                log.exception("stopping a background helper failed")
        try:
            await asyncio.wait_for(self.chat_manager.shutdown(), 5)
        except Exception:  # noqa: BLE001
            log.exception("saving chats on exit failed")
        try:  # a file being read is read again at the next start
            await asyncio.wait_for(self.project_store.shutdown(), 5)
        except Exception:  # noqa: BLE001
            log.exception("stopping the reading of project files failed")
        try:
            await asyncio.wait_for(self.voice.close(), 15)
        except Exception:  # noqa: BLE001
            log.exception("stopping voice typing failed")
        try:
            await asyncio.wait_for(self.speech.close(), 15)
        except Exception:  # noqa: BLE001
            log.exception("stopping Architect's voice failed")
        stopped = await self._stop_supervisor(None)
        self.caps.forget_all()  # (ends a question to llama.cpp that may still be under way)
        if self.toolkit is not None:
            try:
                await asyncio.wait_for(self.toolkit.close(), 5)
            except Exception:  # noqa: BLE001
                log.debug("closing the web search connections failed", exc_info=True)
        try:
            await asyncio.wait_for(self.remote.close(), 5)
        except Exception:  # noqa: BLE001
            log.debug("closing remote access helper failed", exc_info=True)
        if self.gateway:
            await self.gateway.stop()
        # Anything started meanwhile (a request that was still coming in, the tray icon) was
        # cancelled by _spawn(): wait for it too, and stop a llama.cpp a request had already
        # begun to start again.
        await self._cancel_background(STOP_TASKS_SECONDS)
        await self._stop_supervisor(stopped)
        try:
            await asyncio.wait_for(self.cluster.stop(), 10)
        except Exception:  # noqa: BLE001
            log.exception("stopping the machines feature failed")
        if self._emit_handle is not None:
            self._emit_handle.cancel()
            self._emit_handle = None

    async def _stop_supervisor(self, already: Optional[llamasrv.Supervisor]) -> Optional[llamasrv.Supervisor]:
        """Stop llama-server unless ``already`` is the one running; returns the one stopped."""
        sup = self.supervisor
        if sup is None or sup is already:
            return already
        try:
            await asyncio.wait_for(sup.stop(), 15)
        except Exception:  # noqa: BLE001
            log.exception("stopping llama-server failed")
        return sup

    async def _cancel_background(self, timeout: float) -> None:
        """Cancel the background tasks and wait, at most ``timeout`` seconds, until they have
        ended (including tasks they start while ending)."""
        deadline = time.monotonic() + timeout
        while True:
            tasks = [t for t in (*self._tasks, self._events_task) if t is not None and not t.done()]
            self._events_task = None
            if not tasks:
                return
            for t in tasks:
                t.cancel()
            left = deadline - time.monotonic()
            pending = set(tasks)
            if left > 0:
                _done, pending = await asyncio.wait(tasks, timeout=left)
            if pending:
                log.warning("%d background task(s) didn't stop in time", len(pending))
                return

    def quit(self) -> None:
        """Ask Architect to stop. Safe from any thread and at any time, also after it has stopped."""
        loop = self.loop
        if loop is None:
            self.quit_event.set()
            return
        if loop.is_closed():
            return  # already stopped
        try:
            loop.call_soon_threadsafe(self.quit_event.set)
        except RuntimeError:  # the loop closed in this instant
            pass

    def call_soon(self, fn: Callable[..., Any], *args: Any) -> None:
        """Run fn on the event loop from any thread (used by the tray)."""
        if self.loop is None:
            return

        def runner() -> None:
            res = fn(*args)
            if asyncio.iscoroutine(res):
                self._spawn(res)

        self.loop.call_soon_threadsafe(runner)

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._tasks.append(task)
        task.add_done_callback(self._task_done)
        if self._stopping:
            task.cancel()  # Architect is quitting: the task ends before it starts
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        try:
            self._tasks.remove(task)
        except ValueError:
            pass
        if not task.cancelled() and task.exception() is not None:
            exc = task.exception()
            log.error("background task failed: %r", exc, exc_info=exc)

    # ------------------------------------------------------------------
    # status
    # ------------------------------------------------------------------

    def _has_models(self, cfg: dict) -> bool:
        """Lasting facts only (not whether llama.cpp is running right now): models in the folders,
        a model picked before, or models Architect downloaded."""
        if self._local or cfg["lastModelId"] or cfg.get("downloaded"):
            return True
        return any(_is_download_id(mid) and rm.status not in ("downloading", "incomplete")
                   for mid, rm in self._router_models.items())

    def status(self) -> Status:
        cfg = self.config.get()
        engine_ready = self._engine_present or self._engine_status.get("state") == "ready"
        has_models = self._has_models(cfg)
        return {
            "app": {"name": APP_NAME, "version": __version__, "os": sys.platform},
            "engine": dict(self._engine_status),
            "server": dict(self._server_status),
            "model": self._current_model_status(cfg),
            "downloads": [dict(d) for d in self._downloads.values()],
            "remote": dict(self._remote_status),
            "hardware": {"text": hardware_mod.summary(self._hw) if self._hw else "Checking your PC…"},
            "firstRun": not (engine_ready and has_models),
            "features": self._features(),
            "screen": self._screen_status(cfg),
            "memory": {"version": self._memory_rev, "learning": self.keeper.learning},
            "threads": self.threads.status(),
            "voice": self.voice.status(),
            "speech": self.speech.status(),
            "appUpdate": self.updater.status(cfg["settings"].get("appUpdates", "auto")),
            "machines": self.cluster.summary(),
        }

    def _features(self) -> list[str]:
        """Status.features: the parts of the toolkit this Architect really has. Clients show
        Projects, the tools menu and the screen-control banner only for a name listed here."""
        parts = (("tools", self.toolkit), ("projects", self.project_store), ("screen", self.screen))
        return [name for name, part in parts if part is not None] + ["effort", "queue", "artifacts", "memory", "threads",
                                                                              "appUpdate", "voice", "talk", "messages",
                                                                              "machines", "council"]

    # -- screen control: the parts the status and the toolkit read --------------------------

    def _screen_status(self, cfg: dict) -> dict:
        """Status.screen as the PC sees it (the gateway takes typed text out for other readers),
        with ``armed``: the chats switched on for screen control right now; ``checkMessage``: the
        sentence of the last "Check this PC"; ``test``: the loaded model's "Test this model"
        sentence and seconds per step (absent when it wasn't tested)."""
        mid = cfg["lastModelId"]
        key = self._screen_key(mid) if mid else ""
        out = self.screen.state(for_pc=True, model_key=key)
        armed = sorted(cid for cid in self._armed_seen if self.screen.armed(cid))
        self._armed_seen.intersection_update(armed)
        out["armed"] = armed
        try:
            check = self.toolstate.screen_check() or {}
            result = self.screen.model_result(key) if key else None
        except Exception:  # noqa: BLE001 - only what Settings shows under its buttons
            check, result = {}, None
        out["checkMessage"] = check.get("message") if isinstance(check.get("message"), str) else ""
        if isinstance(result, dict):
            seconds = result.get("secondsPerAnswer")
            out["test"] = {"message": result.get("message") if isinstance(result.get("message"), str) else "",
                           "secondsPerStep": round(seconds) if isinstance(seconds, (int, float)) else 0}
        return out

    def _screen_key(self, mid: str) -> str:
        """The key a model's pointing test is kept under: its id and its projector file."""
        projector = next((m.mmproj for m in self._local if m.id == mid and m.mmproj), None)
        return screen_mod.model_key(mid, projector)

    def _screen_names(self) -> list[str]:
        """This PC's names on Tailscale (rule 13: never typed by screen control)."""
        url = self._remote_status.get("url") or ""
        try:
            host = urlsplit(str(url)).hostname or ""
        except ValueError:
            host = ""
        return [n for n in dict.fromkeys((host, host.split(".")[0])) if n and n not in ("127.0.0.1", "localhost")]

    def _screen_ports(self) -> list[int]:
        """Architect's own ports (rule 8: a window showing one of them is Architect's)."""
        cfg = self.config.get()
        ports = [cfg.get("port"), cfg.get("classicPort"), getattr(self.gateway, "port", None)]
        return sorted({p for p in ports if isinstance(p, int) and not isinstance(p, bool) and p > 0})

    def _screen_stop(self, chat_id: str, notice: str) -> None:
        """The person stopped a screen run on the PC (Esc, a corner, the bar, the tray): the
        reply stops like any stopped reply, with the run's notice."""
        self.chat_manager.stop_soon(chat_id, notice)

    def _screen_owed(self, chat_id: str) -> str:
        return self._owed.pop(chat_id, "")

    def _owe_notice(self, chat_id: str) -> None:
        """A message from another device goes to a chat switched on for screen control: its
        reply says that screen control was skipped (the chat is switched off by the write)."""
        if self.screen.armed(chat_id):
            self._owed[chat_id] = screen_mod.SKIPPED_NOTICE.format(reason=screen_mod.SKIP_NOT_PC)

    def _sampling_changed(self, mid: str) -> bool:
        own = self.config.get()["models"].get(mid, {})
        return any(key in own for key in ("temperature", "topP", "topK"))

    def _arm(self, chat_id: str) -> None:
        self.screen.arm(chat_id)
        self._armed_seen.add(chat_id)

    async def _screen_loop(self) -> None:
        """Screenshots past their keep-days go at start and once a day; a chat whose 30 minutes
        are over is shown as switched off."""
        purged = -math.inf
        while True:
            if time.monotonic() - purged >= SCREEN_PURGE_SECONDS:
                purged = time.monotonic()
                try:
                    await asyncio.to_thread(self.screen.purge)
                except Exception:  # noqa: BLE001 - tried again tomorrow
                    log.exception("removing old screenshots failed")
            before = set(self._armed_seen)
            if before and {cid for cid in before if self.screen.armed(cid)} != before:
                self._emit()
            await asyncio.sleep(SCREEN_TICK_SECONDS)

    def subscribe(self) -> _Subscription:
        sub = _Subscription(self)
        self._subs.add(sub)
        return sub

    def _emit(self) -> None:
        """Push a fresh status to subscribers (coalesced to at most every 100 ms)."""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None and (self.loop is None or running is self.loop):
            self._track_models()  # (every change of a model's state comes through here)
        if self.loop is None:
            return
        if self._emit_handle is not None:
            return

        def fire() -> None:
            self._emit_handle = None
            st = self.status()
            for sub in list(self._subs):
                sub.push(st)
            self._update_tray(st)

        if running is self.loop:
            self._emit_handle = self.loop.call_later(0.1, fire)
        else:
            self.loop.call_soon_threadsafe(self._emit)

    def _track_models(self) -> None:
        """Follow the models' states for the capability cache: a model that has just become
        "loaded" (also after sleeping: --fit may give it another context size) is asked again
        what it can do, and one that is no longer loaded or sleeping is forgotten."""
        now = {mid: rm.status for mid, rm in self._router_models.items()}
        seen = self._seen_states
        for mid, status in now.items():
            before = seen.get(mid)
            if status == "loaded" and before != "loaded":
                self.caps.loaded(mid)
            elif status not in ("loaded", "sleeping") and before in ("loaded", "sleeping"):
                self.caps.dropped(mid)
        for mid, before in seen.items():
            if mid not in now and before in ("loaded", "sleeping"):
                self.caps.dropped(mid)
        self._seen_states = now

    def _control_tags(self, model_id: str) -> tuple[str, ...]:
        caps = self.caps.get(model_id)
        return caps.control_tags if caps is not None else ()

    async def _count_tokens(self, model_id: str, text: str) -> Optional[int]:
        """How many tokens ``text`` is for that model (project files and instructions), through
        llama.cpp's ``/tokenize``. Only for a model whose process runs: None for any other
        (asking would load it). The callers ask only while the model is awake or a reply runs,
        because a count would wake a sleeping model (design 5.3)."""
        rm = self._router_models.get(model_id)
        client = self._router_client()
        if client is None or rm is None or rm.status not in ("loaded", "sleeping"):
            return None
        tokens = await client.tokenize(model_id, text, parse_special=False)
        return len(tokens) if tokens is not None else None

    def _device_name(self, device_id: str) -> str:
        """The name a paired device was given ("" when not known)."""
        auth = getattr(self.gateway, "auth", None)
        devices = getattr(auth, "devices", None)
        if devices is None or not device_id:
            return ""
        try:
            device = devices.public(device_id)
        except Exception:  # noqa: BLE001
            return ""
        return str(device.get("name") or "") if device else ""

    def _update_tray(self, st: Status) -> None:
        if not self.tray:
            return
        try:
            m = st["model"]
            text = f"{APP_NAME}"
            if m.get("name"):
                state = {"loaded": "ready", "loading": f"loading {int(100 * m.get('progress', 0))}%"}.get(
                    m.get("state", ""), m.get("state", ""))
                text += f" · {m['name']} ({state})" if state else f" · {m['name']}"
            self.tray.set_status(text[:120])
            current = self.config.get()["lastModelId"]
            items = [(mid, name, mid == current) for mid, name in self._model_names()]
            self.tray.set_models(items)
            if hasattr(self.tray, "set_screen_active"):  # the active icon and "Stop screen control"
                self.tray.set_screen_active(bool((st.get("screen") or {}).get("active")))
        except Exception:  # noqa: BLE001
            log.exception("tray update failed")

    def _current_model(self) -> tuple[str, str]:
        mid = self.config.get()["lastModelId"]
        return mid, self._model_name(mid) if mid else ""

    def _current_model_status(self, cfg: dict) -> dict:
        mid = cfg["lastModelId"]
        if not mid:
            return {}
        out = {"id": mid, "name": self._model_name(mid)}
        rm = self._router_models.get(mid)
        state = "unloaded"
        if rm:
            state = _router_state(rm)
            if state == "loading":
                out["progress"] = round(rm.load_progress, 3)
            if rm.failed:
                out["message"] = (
                    "The model stopped while loading. It may need more memory than your PC has free, "
                    "or the file may be damaged. Try a smaller model or see Settings → Logs.")
        out["state"] = state
        out["vision"] = self._model_vision(mid)
        caps = self.caps.get(mid) if state in ("loaded", "sleeping") else None
        if caps is not None:
            out["tools"] = caps.tools
            if caps.n_ctx > 0:
                out["contextSize"] = caps.n_ctx
        thinking = self._known_thinking(mid)
        if thinking is not None:  # (the picker in the message box; from the last load when not loaded now)
            out["thinking"] = thinking.thinking is True
            out["effort"] = llamasrv.effort_choices(thinking)
        return out

    def _known_thinking(self, model_id: str) -> Optional[llamasrv.ModelCaps]:
        """What the model said about itself while it is loaded, else the last time it was loaded;
        None when that is not known (never loaded, or no template text to tell)."""
        caps = self.caps.get(model_id)
        if caps is None:
            saved = self.toolstate.caps(model_id)
            caps = llamasrv.ModelCaps.from_dict(saved) if isinstance(saved, dict) else None
        return caps if caps is not None and caps.thinking is not None else None

    async def _effort(self, model_id: str, level: str) -> Optional[tuple[dict, list[str]]]:
        """ChatManager's ``effort``: the request fields of a reply at this thinking level and the
        levels the model offers, or None when it has no thinking control (llamasrv.effort_fields).
        Asked of the model itself when it is loaded and not known yet."""
        caps = self.caps.get(model_id)
        if caps is None:
            with contextlib.suppress(Exception):
                caps = await asyncio.wait_for(self.caps.current(model_id), 5)
        fields = llamasrv.effort_fields(level, caps)
        if fields is None:
            return None
        return fields, llamasrv.effort_choices(caps)

    # ------------------------------------------------------------------
    # hardware + engine
    # ------------------------------------------------------------------

    async def hardware(self) -> Hardware:
        if not self._hw:
            await self._detect_hardware()
        return dict(self._hw)  # type: ignore[return-value]

    async def _detect_hardware(self) -> None:
        try:
            hw = await hardware_mod.detect()
        except Exception:  # noqa: BLE001
            log.exception("hardware detection failed")
            return
        self._hw = hw
        try:
            hardware_mod.save_cache(self.paths.hardware, hw)
        except OSError:
            pass
        self._emit()
        # The CPU "Auto" context depends on the RAM size. Apply a change now unless a model is in
        # use (llama.cpp reloads a running model whose settings changed); the next model list
        # reload or restart picks it up otherwise.
        changed = await asyncio.to_thread(self._write_presets)
        sup = self.supervisor
        busy = any(rm.status in ("loading", "loaded", "sleeping") for rm in self._router_models.values())
        if changed and not busy and sup and sup.state == "running" and sup.client:
            await self._refresh_router_models(reload=True)

    def _server_path(self) -> Optional[str]:
        if self._server_path_override:
            return self._server_path_override
        cfg = self.config.get()
        s = cfg["settings"]
        self._custom_engine_missing = ""
        if s["engineBackend"] == "custom" and s.get("enginePath"):
            custom = models_mod.clean_folder(s["enginePath"])
            if os.path.isfile(custom):
                return custom
            # The program the user chose is gone: fall back to Architect's own llama.cpp, if any.
            self._custom_engine_missing = custom
        p = cfg["engine"].get("serverPath")
        if p and os.path.isfile(p):
            return p
        installed = self.installer.list_installed()
        if installed:
            inst = installed[0]
            # (A note about the build that was there before doesn't describe this one.)
            self.config.update(lambda c: c["engine"].update(
                tag=inst.tag, backend=inst.backend, serverPath=str(inst.server_path), note=""))
            return str(inst.server_path)
        return None

    def _refresh_engine_status(self) -> None:
        path = self._server_path()
        self._engine_present = path is not None
        if self._engine_status.get("state") == "installing":
            self._emit()
            return
        cfg = self.config.get()
        if not path:
            msg = "llama.cpp (the engine that runs AI models) isn't installed yet."
            if self._custom_engine_missing:
                msg = (f"The llama-server program you chose ({self._custom_engine_missing}) isn't there any "
                       "more. Choose it again in Settings → llama.cpp, or install llama.cpp.")
            self._engine_status = {"state": "missing", "message": msg}
        else:
            st: dict[str, Any] = {"state": "ready", "path": path,
                                  "version": cfg["engine"].get("tag", ""),
                                  "backend": cfg["engine"].get("backend", "")}
            if self._server_path_override:
                st["backend"] = "custom"
            if self._custom_engine_missing:
                st["message"] = (f"The llama-server program you chose ({self._custom_engine_missing}) isn't there "
                                 "any more, so Architect uses its own llama.cpp.")
            # Why the install used another build than planned (e.g. Vulkan because the CUDA build
            # couldn't use the graphics card): only about Architect's own llama.cpp, not one chosen by hand.
            note = cfg["engine"].get("note")
            if note and isinstance(note, str) and "message" not in st and path == cfg["engine"].get("serverPath"):
                st["message"] = note
            latest = cfg["engine"].get("latest", "")
            if latest and st["version"] and _tag_num(latest) > _tag_num(st["version"]):
                st["updateAvailable"] = latest
            self._engine_status = st
        self._emit()

    # -- voice typing (Architect 2.2) ------------------------------------------------------------

    async def install_voice(self) -> None:
        self.voice.install()

    async def cancel_voice_install(self) -> None:
        await self.voice.cancel_install()

    async def remove_voice(self) -> None:
        await self.voice.remove()

    async def dictation_open(self, owner: str) -> dict:
        return self.voice.open(owner)

    async def dictation_audio(self, dictation_id: str, owner: str, seq: int, pcm: bytes, *,
                              final: bool = False) -> dict:
        return await self.voice.add_audio(dictation_id, owner, seq, pcm, final=final)

    async def dictation_cancel(self, dictation_id: str, owner: str) -> None:
        self.voice.cancel(dictation_id, owner)

    # -- voice conversations (Architect 2.2): Architect's voice ------------------------------------

    async def install_speech(self, language: str = "") -> None:
        self.speech.install(language)

    async def cancel_speech_install(self) -> None:
        await self.speech.cancel_install()

    async def remove_speech(self) -> None:
        await self.speech.remove()

    async def speak(self, text: str, *, voice: str = "", language: str = "", speed: str = "") -> bytes:
        return await self.speech.speak(text, voice=voice, language=language, speed=speed)

    async def warm_speech(self) -> None:
        await self.speech.warm()

    async def engine(self) -> EngineInfo:
        cfg = self.config.get()
        path = self._server_path()
        devices: list[str] = []
        if path:
            cached = self._devices_cache
            if cached and cached[0] == path and time.monotonic() - cached[1] < 600:
                devices = cached[2]
            else:
                try:
                    devices = await engine_mod.list_devices(Path(path))
                except Exception:  # noqa: BLE001
                    devices = []
                self._devices_cache = (path, time.monotonic(), devices)
        return {
            "status": dict(self._engine_status),
            "latest": cfg["engine"].get("latest", ""),
            "backends": engine_mod.backends_for(self._hw) if self._hw else ["cpu"],
            "installed": [f"{i.tag}-{i.backend}" for i in self.installer.list_installed()],
            "devices": devices,
            "vcRuntimeOk": engine_mod.vc_runtime_ok(),
            "classicUrl": self.gateway.classic_url() if self.gateway and self.gateway.classic_running else "",
        }

    async def install_engine(self, backend: str = "auto") -> None:
        if self._install_task and not self._install_task.done():
            raise UserError("llama.cpp is already being installed. Please wait for it to finish.", 409)
        backend = (backend or "auto").lower()
        if backend not in ("auto", "cuda", "vulkan", "cpu", "hip", "sycl"):
            raise UserError("Unknown llama.cpp build type.")
        self._engine_status = {"state": "installing", "progress": 0.0,
                               "message": "Looking for the newest llama.cpp…"}
        self._emit()
        self._install_task = self._spawn(self._install(backend))

    async def _install(self, backend: str, rel: Optional[engine_mod.Release] = None, *, auto: bool = False) -> None:
        """Install llama.cpp ``rel`` (None: the newest) as build type ``backend``, then start it.

        ``auto``: an automatic update (_engine_update_round). The model in use is loaded again only if
        one was loaded (and doesn't use other machines, which first get the same build), a problem
        is only logged, and a build that doesn't start is replaced by the one from before."""
        before = dict(self.config.get()["engine"])
        mid = self.config.get()["lastModelId"]
        in_use = any(rm.status in ("loading", "loaded", "sleeping") for rm in self._router_models.values())
        load_again = (in_use and mid not in self._pooled) if auto else True
        try:
            if not self._hw:
                await self._detect_hardware()
            if rel is None:
                rel = await self.installer.latest()
            got = rel

            def progress(done: int, total: int, msg: str) -> None:
                self._engine_status = {"state": "installing",
                                       "progress": (done / total) if total else 0.0, "message": msg}
                self._emit()

            inst = await self.installer.install(rel, backend, self._hw, progress)
            if auto and _tag_num(inst.tag) <= _tag_num(str(before.get("tag") or "")):
                # (The chosen release had no build of this type, and the older ones aren't newer.)
                log.info("no newer llama.cpp build of this type than %s yet", before.get("tag"))
                self._engine_status = {}
                self._refresh_engine_status()
                return
            if auto and not self._nothing_going_on():
                # Architect got busy while it downloaded: switch (which restarts llama.cpp) another time.
                # The build stays in its folder, so the next try doesn't download it again.
                log.info("llama.cpp %s is ready; Architect switches to it when it has nothing to do", inst.tag)
                self._engine_next_try(ENGINE_BUSY_RETRY_SECONDS)
                self._engine_status = {}
                self._refresh_engine_status()
                return

            def save(c: dict) -> None:
                e = c["engine"]
                # note: why another build than planned was installed ("" clears an older one).
                e.update(tag=inst.tag, backend=inst.backend, serverPath=str(inst.server_path),
                         installedAt=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), note=inst.note,
                         autoFailed="", autoNextTry=0.0)
                if _tag_num(got.tag) > _tag_num(e.get("latest", "")):
                    e["latest"] = got.tag  # (an automatic update may install a build a day older than the newest)
                if not auto:
                    e["choice"] = backend
                s = c["settings"]
                if s["engineBackend"] == "custom" and not os.path.isfile(models_mod.clean_folder(s["enginePath"])):
                    s["engineBackend"] = "auto"  # the program chosen earlier is gone: use the new install

            self.config.update(save)
            self._engine_status = {}  # let refresh recompute details
            self._refresh_engine_status()
            keep = [*self._rpc_folders(), *([before["serverPath"]] if auto and before.get("serverPath") else [])]
            try:
                await asyncio.to_thread(self.installer.prune, 2, protect=keep)
            except Exception:  # noqa: BLE001
                log.warning("could not remove old llama.cpp builds", exc_info=True)
            await self._restart_server(load_last=load_again)
            if auto and not self._stopping:
                if self._server_running():
                    log.info("llama.cpp %s was installed by itself and runs", inst.tag)
                else:
                    await self._engine_go_back(before, inst, load_last=load_again)
        except UserError as e:
            if auto:
                log.info("the automatic llama.cpp update didn't finish: %s", e.message)
                self._engine_status = {}
                self._refresh_engine_status()
            else:
                self._install_failed(e.message)
        except Exception:  # noqa: BLE001
            log.exception("llama.cpp install failed")
            if auto:
                self._engine_status = {}
                self._refresh_engine_status()
            else:
                self._install_failed("Installing llama.cpp failed. Check your internet connection and try again. "
                                     "Details are in Settings → Logs.")

    def _server_running(self) -> bool:
        sup = self.supervisor
        return sup is not None and sup.state == "running"

    async def _engine_go_back(self, before: dict[str, Any], failed: engine_mod.Installed, *, load_last: bool) -> None:
        """An automatic update installed a llama.cpp that doesn't start on this computer: use the build
        from before again, don't install this one automatically again, and wait a week to try a newer one."""
        prev = str(before.get("serverPath") or "")
        if not prev or not await asyncio.to_thread(os.path.isfile, prev):
            log.warning("llama.cpp %s didn't start after an automatic update, and the build from before is gone",
                        failed.tag)
            self.config.update(lambda c: c["engine"].update(autoFailed=failed.tag))
            self._engine_next_try(ENGINE_UPDATE_EVERY)
            return
        old = str(before.get("tag") or "")
        log.warning("llama.cpp %s didn't start after an automatic update: going back to %s", failed.tag, old)
        note = (f"Architect updated llama.cpp to {failed.tag} by itself, but it didn't start on this computer, so "
                f"Architect went back to {old or 'the build from before'}. It tries a newer one in a week.")
        self.config.update(lambda c: c["engine"].update(
            tag=old, backend=str(before.get("backend") or ""), serverPath=prev,
            installedAt=str(before.get("installedAt") or ""), note=note, autoFailed=failed.tag))
        self._engine_next_try(ENGINE_UPDATE_EVERY)
        self._engine_status = {}
        self._refresh_engine_status()
        await self._restart_server(load_last=load_last)
        try:
            await asyncio.to_thread(self.installer.remove, failed.tag, failed.backend,
                                    protect=[*self._rpc_folders(), prev])
        except Exception:  # noqa: BLE001
            log.warning("could not remove llama.cpp %s", failed.tag, exc_info=True)

    def _install_failed(self, message: str) -> None:
        """After a failed install or update: an older llama.cpp that is still there keeps
        working (state "ready", with the problem in ``message``); otherwise state "error"."""
        self._engine_status = {}
        self._refresh_engine_status()
        if self._engine_status.get("state") == "ready":
            self._engine_status["message"] = f"{message} The llama.cpp that was already installed keeps working."
        else:
            self._engine_status = {"state": "error", "message": message}
        self._emit()

    async def _update_check_loop(self) -> None:
        while True:
            cfg = self.config.get()
            due = time.time() - float(cfg["engine"].get("lastUpdateCheck") or 0) > UPDATE_CHECK_INTERVAL
            if cfg["settings"]["checkUpdates"] and due and self._engine_status.get("state") == "ready" \
                    and not self._server_path_override:
                try:
                    rel = await self.installer.latest()
                    tag = rel.tag
                    self.config.update(lambda c, tag=tag: c["engine"].update(latest=tag, lastUpdateCheck=time.time()))
                    self._refresh_engine_status()
                except Exception:  # noqa: BLE001
                    log.info("update check failed", exc_info=True)
            await asyncio.sleep(3600)

    async def _engine_update_loop(self) -> None:
        await asyncio.sleep(APP_UPDATE_FIRST_CHECK)
        while True:
            try:
                await self._engine_update_round()
            except Exception:  # noqa: BLE001 - one bad round must not end the updates for good
                log.exception("the llama.cpp update round failed")
            await asyncio.sleep(APP_UPDATE_TICK)

    def _engine_update_due(self, now: float) -> bool:
        """Is it time for llama.cpp to update itself (once Architect is quiet)? See ENGINE_UPDATE_EVERY.
        Only a llama.cpp Architect installed updates itself, not one chosen by hand."""
        cfg = self.config.get()
        s, e = cfg["settings"], cfg["engine"]
        if not (s["checkUpdates"] and s["engineAutoUpdate"]) or s["engineBackend"] == "custom":
            return False
        if self._server_path_override or self._engine_status.get("state") != "ready":
            return False
        if self._install_task is not None and not self._install_task.done():
            return False
        if not e["tag"] or not e["serverPath"] or self._server_path() != e["serverPath"]:
            return False
        if _tag_num(e["latest"]) <= _tag_num(e["tag"]):
            return False  # the daily check knows nothing newer
        if now - engine_mod.iso_seconds(e["installedAt"]) < ENGINE_UPDATE_EVERY:
            return False
        # (A next try more than a week away means the clock was changed: don't wait for it.)
        return not 0 < float(e["autoNextTry"]) - now <= ENGINE_UPDATE_EVERY

    def _engine_next_try(self, seconds: float) -> None:
        when = time.time() + seconds
        self.config.update(lambda c: c["engine"].update(autoNextTry=when))

    async def _engine_update_round(self, now: Optional[float] = None) -> None:
        """One minute of llama.cpp's automatic updates: when it is time (_engine_update_due) and
        Architect has been quiet for APP_UPDATE_QUIET_SECONDS, install the newest build that has been
        out for ENGINE_SETTLE_SECONDS, as the build type last chosen by hand (or the recommended one)."""
        now = time.time() if now is None else now
        if not self._engine_update_due(now) or not self._quiet_for_update() or self.updater.installing:
            self._engine_update_quiet_since = None
            return
        if self._engine_update_quiet_since is None:
            self._engine_update_quiet_since = now
            return
        if now - self._engine_update_quiet_since < APP_UPDATE_QUIET_SECONDS:
            return
        self._engine_update_quiet_since = None
        self._engine_next_try(ENGINE_UPDATE_RETRY_SECONDS)
        try:
            newest = await self.installer.latest(ENGINE_RELEASES_LOOKED_AT)
        except UserError as e:
            log.info("no automatic llama.cpp update: %s", e.message)
            return
        e = self.config.get()["engine"]
        rel = engine_mod.settled_release(newest, now - ENGINE_SETTLE_SECONDS)
        if rel is None or _tag_num(rel.tag) <= _tag_num(e["tag"]) or rel.tag == e["autoFailed"]:
            return  # nothing newer has been out for a day (the next try is tomorrow)
        if (self._install_task is not None and not self._install_task.done()) or not self._quiet_for_update():
            return
        backend = e["choice"] if e["choice"] in ("cuda", "vulkan", "cpu", "hip", "sycl") else "auto"
        log.info("updating llama.cpp from %s to %s by itself (Architect has been quiet)", e["tag"], rel.tag)
        self._engine_status = {"state": "installing", "progress": 0.0, "message": f"Updating llama.cpp to {rel.tag}…"}
        self._emit()
        self._install_task = self._spawn(self._install(backend, rel, auto=True))

    # ------------------------------------------------------------------
    # Architect's own updates
    # ------------------------------------------------------------------

    def _app_update_mode(self) -> str:
        return self.config.get()["settings"].get("appUpdates", "auto")

    def _quiet_for_update(self) -> bool:
        """Nothing is going on that an update (which restarts Architect) would cut short."""
        return self._nothing_going_on() and self._engine_status.get("state") != "installing"

    def _nothing_going_on(self) -> bool:
        """No reply, thread, screen run or model download is under way."""
        if self.chat_manager.busy() or not self.threads.idle() or self.screen.locked():
            return False
        return not any(d.get("state") == "downloading" for d in self._downloads.values())

    async def _app_update_loop(self) -> None:
        await asyncio.sleep(APP_UPDATE_FIRST_CHECK)
        while True:
            try:
                await self._app_update_round()
            except Exception:  # noqa: BLE001 - one bad round must not end the updates for good
                log.exception("the update round failed")
            await asyncio.sleep(APP_UPDATE_TICK)

    async def _app_update_round(self, now: Optional[float] = None) -> None:
        """One minute of the updates loop: look for a new version when it is time, download it
        (modes "auto" and "ask"), and in mode "auto" install it once Architect has been quiet for a
        while. A download that failed is tried again after APP_UPDATE_RETRY_SECONDS; a version
        whose install didn't finish isn't installed automatically again for a day (a click on
        Install still does)."""
        now = time.time() if now is None else now
        mode = self._app_update_mode()
        if mode == "off":
            self._app_update_quiet_since = None
            return
        if self.updater.pending:
            # Architect started again while Setup was (perhaps) still at work: once it is known how
            # that ended, go on (a failed version then waits a day, see failed_recently).
            self.updater.startup()
            if self.updater.pending:
                return
        if now - self.updater.last_check >= APP_UPDATE_INTERVAL or now < self.updater.last_check:
            await self.updater.check()
        rel = self.updater.latest
        if rel is None or not self.updater.can_install or rel.version in self.updater.skipped:
            self._app_update_quiet_since = None
            return
        if self.updater.ready_file(rel) is None:
            if now < self._app_update_retry_at:
                return
            try:
                await self.updater.download(rel)
            except UserError:
                self._app_update_retry_at = now + APP_UPDATE_RETRY_SECONDS  # (the reason is in the status)
                return
        if mode != "auto" or self.updater.failed_recently(rel.version, now) or not self._quiet_for_update():
            self._app_update_quiet_since = None
            return
        if self._app_update_quiet_since is None:
            self._app_update_quiet_since = now
            return
        if now - self._app_update_quiet_since < APP_UPDATE_QUIET_SECONDS:
            return
        log.info("installing Architect %s automatically (Architect has been quiet)", rel.version)
        try:
            await self.updater.install(relaunch="tray")
        except UserError:
            self._app_update_quiet_since = None
            self._app_update_retry_at = now + APP_UPDATE_RETRY_SECONDS

    def app_update(self) -> dict[str, Any]:
        """GET /api/app-update."""
        return self.updater.info(self._app_update_mode())

    async def check_app_update(self) -> dict[str, Any]:
        """POST /api/app-update/check: look for a new version now."""
        await self.updater.check()
        return self.app_update()

    async def install_app_update(self) -> None:
        """POST /api/app-update/install: download (if needed) and install the new version now.
        Returns once Setup has started; Setup then closes Architect and starts the new one."""
        rel = self.updater.latest
        if rel is not None and rel.version in self.updater.skipped:
            self.updater.unskip(rel.version)  # installing it by hand undoes "skip"
        self._app_update_quiet_since = None
        await self.updater.install(relaunch="window")

    async def rollback_app_update(self) -> str:
        """POST /api/app-update/rollback: go back to the version Architect was updated from."""
        self._app_update_quiet_since = None
        return await self.updater.rollback(relaunch="window")

    def skip_app_update(self, version: str) -> dict[str, Any]:
        """POST /api/app-update/skip: don't install this version automatically."""
        self.updater.skip(version)
        return self.app_update()

    # ------------------------------------------------------------------
    # llama-server
    # ------------------------------------------------------------------

    async def _boot_server(self) -> None:
        try:
            if not self._server_path():
                return
            # The cached scan may be days old: a model file that was deleted or turned into an
            # online-only OneDrive placeholder must not reach llama.cpp (it reads every listed file).
            try:
                self._local = await asyncio.to_thread(models_mod.recheck_models, self._local)
            except Exception:  # noqa: BLE001
                log.exception("checking the cached model list failed")
            await self._restart_server(load_last=self.config.get()["settings"]["autoLoadLastModel"])
        finally:
            self._booting = False

    async def restart_server(self) -> None:
        if not self._server_path():
            raise UserError("Install llama.cpp first (Settings → llama.cpp).")
        self._spawn(self._restart_server(load_last=True))

    async def _restart_server(self, load_last: bool) -> None:
        mid = ""
        async with self._supervisor_lock:
            self._booting = False  # (a model picked from now on is loaded by this start: _pending_load)
            if self._stopping:
                return  # Architect is quitting: don't start llama.cpp again
            path = self._server_path()
            if not path:
                return
            if self.supervisor:
                await self.supervisor.stop()
                self.supervisor = None
            if self._events_task:
                self._events_task.cancel()
                self._events_task = None
            self._router_models = {}
            self._forget_model_requests()
            self._interrupt_downloads()
            await asyncio.to_thread(self._write_presets)
            cfg = self.config.get()
            idle = cfg["settings"]["idleUnloadMinutes"] * 60
            self.supervisor = llamasrv.Supervisor(
                path, str(self.paths.preset), str(self.paths.key), models_max=1,
                sleep_idle_seconds=idle, log=self.server_log, on_state=self._on_server_state)
            try:
                await self.supervisor.start()
            except UserError as e:
                self._server_status = {"state": "error", "message": _brief(e.message)}
                self._emit()
                return
            except Exception:  # noqa: BLE001
                log.exception("llama-server failed to start")
                self._server_status = {"state": "error",
                                       "message": "llama.cpp didn't start. Details are in Settings → Logs."}
                self._emit()
                return
            self._events_task = asyncio.ensure_future(self._router_watch())
            await self._refresh_router_models()
            if load_last or self._pending_load:
                self._pending_load = False
                mid = self.config.get()["lastModelId"]
        # (Outside the lock: a model switch can take a while and must not hold up a restart.)
        if mid and mid in self._router_models:
            await self._load(mid)

    def _forget_model_requests(self) -> None:
        """llama.cpp stopped: what Architect asked of the models of that run no longer applies."""
        self._architect_unloads.clear()
        self._dismissed.clear()
        self._load_sent.clear()

    def _on_server_state(self, state: str, message: str) -> None:
        prev = self._server_status.get("state")
        message = _brief(message)
        self._server_status = {"state": state, "message": message} if message else {"state": state}
        if state in ("stopped", "error", "restarting"):
            if state == "restarting":
                # llama.cpp crashed: load the model in use again once it is back.
                mid = self.config.get()["lastModelId"]
                rm = self._router_models.get(mid)
                if mid and ((rm is not None and rm.status in ("loading", "loaded", "sleeping")) or self._pending_load):
                    self._reload_after_recovery = mid
            for rm in self._router_models.values():
                if rm.status in ("loading", "loaded", "sleeping"):
                    rm.status = "unloaded"
            self._forget_model_requests()
            self._interrupt_downloads()
            self._model_changed.set()
        if state == "running" and prev == "restarting":
            self._spawn(self._after_recovery())
        self._emit()

    async def _after_recovery(self) -> None:
        """llama.cpp is running again after a crash: reload the model that was in use."""
        await self._refresh_router_models()
        mid = self._reload_after_recovery
        self._reload_after_recovery = ""
        if self._pending_load:
            self._pending_load = False
            mid = self.config.get()["lastModelId"]
        if mid and mid == self.config.get()["lastModelId"] and mid in self._router_models:
            await self._load(mid)

    def _interrupt_downloads(self) -> None:
        """llama.cpp stopped: its downloads stopped with it, without telling anyone."""
        changed = False
        for d in self._downloads.values():
            if d.get("state") == "downloading":
                d.update(state="failed", error=MSG_DOWNLOAD_INTERRUPTED)
                changed = True
        self._download_sent.clear()
        if changed:
            self._emit()

    def _global_preset_args(self, backend: str, has_gpu: bool) -> dict[str, str]:
        """The "Auto" context for every model without its own setting, downloaded ones included
        (llama.cpp applies [*] to them without turning them into preset models): with a GPU,
        --fit picks the context but keeps at least 16384 tokens; on the CPU a fixed size that
        suits the RAM. Without this llama.cpp would use the model's full trained context."""
        if has_gpu:
            return {"fit-ctx": str(llamasrv.AUTO_CTX_GPU_MAX)}
        return {"c": str(models_mod.auto_context(0, self._hw))}

    def _write_presets(self) -> bool:
        """Write presets.ini from the scanned models + per-model settings.
        Returns True if the file content changed."""
        with self._presets_lock:
            return self._write_presets_locked()

    def _write_presets_locked(self) -> bool:
        cfg = self.config.get()
        backend = cfg["engine"].get("backend") or "cpu"
        has_gpu = backend not in ("cpu", "")
        entries: list[llamasrv.PresetEntry] = []
        seen: set[str] = set()
        # The user's other machines (architect.cluster): a model that doesn't fit here well uses
        # them through --rpc (or one the user put there, or kept here, by hand).
        rpc = ",".join(self.cluster.endpoints())
        lent = self.cluster.lent_bytes()
        pooled: set[str] = set()

        def pool(mid: str, s: ModelSettings, size: int, moe: bool, args: dict[str, str]) -> dict[str, str]:
            if rpc and self._use_pool(s, size, moe, lent):
                pooled.add(mid)
                return {**args, "rpc": rpc}
            return args

        def add(entry: llamasrv.PresetEntry) -> bool:
            try:
                llamasrv.check_preset_entry(entry)
            except ValueError as e:
                log.warning("leaving a model out of llama.cpp's model list: %s", e)
                return False
            entries.append(entry)
            return True

        for m in self._local:
            if not m.usable:
                continue
            s: ModelSettings = cfg["models"].get(m.id, {})
            args = llamasrv.build_args(s, backend, m.context_max, has_gpu,
                                       models_mod.auto_context(m.context_max, self._hw))
            args = pool(m.id, s, m.size_bytes, m.moe, args)
            mmproj = m.mmproj if (m.mmproj and s.get("vision", True)) else ""
            # (llama.cpp finds the other shards of a split model itself from the first one's name.)
            if add(llamasrv.PresetEntry(id=m.id, model=m.path, mmproj=mmproj, args=args)):
                seen.add(m.id)
            elif mmproj and add(llamasrv.PresetEntry(id=m.id, model=m.path, args=args)):
                m.mmproj = ""  # only the projector's path was the problem
                seen.add(m.id)
            else:  # one bad path must not keep every other model out of the list
                m.usable = False
                m.problem = ("llama.cpp can't read this model's file path. Rename the file or folder so the path "
                             "has no ; or # and no unusual characters, then rescan.")
        downloads = [mid for mid in dict.fromkeys([*cfg["models"], *cfg.get("downloaded", []),
                                                   *self._router_models])
                     if mid not in seen and _is_download_id(mid)]
        for mid in downloads:
            s = cfg["models"].get(mid, {})
            # A downloaded model gets a section only for settings that must be set when it loads.
            # Such a section makes llama.cpp list it as a "preset" model from its next start on
            # (delete_model copes with that); sampling settings are sent with each request instead.
            args = _cache_load_args(s, backend, has_gpu, models_mod.auto_context(0, self._hw))
            if rpc:
                cat = models_mod.catalog_entry(mid)
                hit = self._sizes.get(mid)
                size = hit[1] if hit else int(cat.get("sizeBytes", 0)) if cat else 0
                moe = "a3b" in mid.lower() or "moe" in mid.lower() or bool(cat and "moe" in cat.get("tags", []))
                args = pool(mid, s, size, moe, args)
            if args:
                add(llamasrv.PresetEntry(id=mid, args=args))
        global_args = self._global_preset_args(backend, has_gpu)
        sig = repr((sorted(global_args.items()), [(e.id, e.model, e.mmproj, sorted(e.args.items()))
                                                  for e in entries]))
        self._pooled = {e.id for e in entries if e.id in pooled}
        try:
            llamasrv.write_preset(str(self.paths.preset), global_args, entries)
        except ValueError as e:
            log.error("could not write presets: %s", e)
            return False
        changed = sig != self._presets_sig
        self._presets_sig = sig
        return changed

    async def _router_watch(self) -> None:
        """Follow /models/sse; poll /models all along (often while the stream is down)."""
        poller = self._spawn(self._poll_router())  # (tracked, so stop() also waits for it)
        try:
            backoff = 1.0
            while True:
                sup = self.supervisor
                client = sup.client if sup else None
                if client is None:
                    await asyncio.sleep(1)
                    continue
                try:
                    async for ev in client.events(on_open=self._on_sse_open):
                        backoff = 1.0
                        await self._on_router_event(ev)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    log.debug("router events disconnected", exc_info=True)
                finally:
                    if self._sse_connected:
                        self._sse_connected = False
                        self._poll_wake.set()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 10)
        finally:
            poller.cancel()

    def _on_sse_open(self) -> None:
        self._sse_connected = True
        # Changes made while the stream was down only show up in the model list.
        self._spawn(self._refresh_router_models())

    async def _poll_router(self) -> None:
        while True:
            busy = any(rm.status in ("loading", "downloading") for rm in self._router_models.values()) \
                or any(d.get("state") == "downloading" for d in self._downloads.values())
            interval = 2 if busy or not self._sse_connected else 15
            self._poll_wake.clear()
            try:
                await asyncio.wait_for(self._poll_wake.wait(), interval)
            except asyncio.TimeoutError:
                pass
            await self._refresh_router_models()

    async def _refresh_router_models(self, reload: bool = False) -> bool:
        """Read llama.cpp's model list again. True if it could be read."""
        sup = self.supervisor
        if not sup or not sup.client:
            return False
        asked = time.monotonic()
        try:
            rms = await sup.client.models(reload=reload)
        except Exception:  # noqa: BLE001
            log.debug("listing router models failed", exc_info=True)
            return False
        if sup is not self.supervisor:
            return False  # llama.cpp was restarted meanwhile: this list is the old one's
        now = time.monotonic()
        for mid, t in list(self._architect_unloads.items()):
            if now - t > ARCHITECT_UNLOAD_GRACE:
                del self._architect_unloads[mid]
        listed = {rm.id for rm in rms}
        for marks in (self._architect_unloads, self._dismissed, self._load_sent):
            for mid in [m for m in marks if m not in listed]:
                del marks[mid]
        previous = self._router_models
        for rm in rms:
            self._apply_architect_view(rm, asked, previous.get(rm.id))
        self._router_models = {rm.id: rm for rm in rms}
        self._reconcile_downloads(asked)
        self._remember_downloads()
        self._model_changed.set()
        self._emit()
        return True

    def _apply_architect_view(self, rm: llamasrv.RouterModel, asked: float,
                           previous: Optional[llamasrv.RouterModel]) -> None:
        """Adjust one entry of llama.cpp's model list (requested at ``asked``) for what Architect
        itself asked of that model:

        * A model Architect asked to unload is still "loaded" or "loading" for llama.cpp until its
          process has exited. Architect shows it as unloaded from the moment it asked, and notes
          when llama.cpp says it is gone.
        * A model that is gone because Architect unloaded it carries the exit code of its process
          until it is loaded again (llama.cpp kills a model that is still loading, which looks
          like a crash). That is not a failure, however much later it is looked at.
        * The model a switch is bringing up is shown as loading while the others are on their
          way out, and an answer older than its load can't take it back to unloaded.
        * The list carries no load progress (only the event stream does): a model that is still
          loading keeps the progress it had."""
        mid = rm.id
        running = rm.status in _RUNNING
        asked_to_stop = self._architect_unloads.get(mid)
        if asked_to_stop is not None:
            if not running and asked >= asked_to_stop:
                del self._architect_unloads[mid]
                self._dismissed[mid] = time.monotonic()
        elif running and asked > self._dismissed.get(mid, math.inf):
            del self._dismissed[mid]  # someone loaded it again: a failure from now on is a real one
        if mid in self._architect_unloads or mid in self._dismissed:
            if running:
                rm.status = "unloaded"
            rm.load_progress = 0.0
            rm.failed, rm.exit_code = False, None
        if rm.status == "unloaded" and (mid == self._loading_target or asked < self._load_sent.get(mid, 0.0)):
            rm.status = "loading"
            rm.failed, rm.exit_code = False, None
        if rm.status == "loading" and not rm.load_progress and previous is not None \
                and previous.status == "loading":
            rm.load_progress = previous.load_progress

    def _reconcile_downloads(self, asked: float) -> None:
        """Status.downloads vs. the router's list: a download the router no longer runs (llama.cpp
        restarted, or an event was missed) is marked finished or stopped; an unfinished download
        from an earlier session is shown so it can be continued or cancelled."""
        for mid, d in self._downloads.items():
            if d.get("state") != "downloading":
                continue
            sent = self._download_sent.get(mid)
            if sent is None or sent >= asked:
                continue  # the router may not have known about it yet when it answered
            rm = self._router_models.get(mid)
            if rm is not None and rm.status == "downloading":
                continue
            if rm is not None and rm.status != "incomplete":
                d.update(state="done", done=d.get("total") or d.get("done", 0))
                d.pop("error", None)
                self._spawn(self._forget_download_later(mid))
            else:
                d.update(state="failed", error=MSG_DOWNLOAD_INTERRUPTED)
            self._download_sent.pop(mid, None)
        for mid, rm in self._router_models.items():
            if rm.status == "incomplete" and mid not in self._downloads:
                done = sum(p[0] for p in rm.download.values())
                total = sum(p[1] for p in rm.download.values())
                self._downloads[mid] = {"id": mid, "name": self._model_name(mid), "done": done, "total": total,
                                        "state": "failed", "error": MSG_DOWNLOAD_UNFINISHED}

    def _remember_downloads(self) -> None:
        """Keep config "downloaded" in step with the router's list (it lists every download)."""
        listed = {mid for mid, rm in self._router_models.items()
                  if _is_download_id(mid) and rm.status not in ("downloading", "incomplete")}
        known = self.config.get()["downloaded"]
        keep = [mid for mid in known if mid in listed]
        keep += sorted(listed - set(keep))
        if keep != known:
            self.config.update(lambda c: c.__setitem__("downloaded", keep))

    async def _on_router_event(self, ev: llamasrv.RouterEvent) -> None:
        if ev.event in ("models_reload", "model_remove", "download_finished"):
            if ev.event == "download_finished" and ev.model in self._downloads:
                d = self._downloads[ev.model]
                d.update(state="done", done=d.get("total", 0))
                d.pop("error", None)
                self._download_sent.pop(ev.model, None)
                self._spawn(self._forget_download_later(ev.model))
            await self._refresh_router_models()
            return
        if ev.event == "download_failed":
            d = self._downloads.setdefault(ev.model, {"id": ev.model, "name": self._model_name(ev.model)})
            stopped = bool(ev.raw.get("data", {}).get("stopped")) if isinstance(ev.raw.get("data"), dict) else False
            d.update(state="cancelled" if stopped else "failed",
                     error="" if stopped else "The download failed. Check your internet connection and try again.")
            self._download_sent.pop(ev.model, None)
            self._spawn(self._forget_download_later(ev.model))
            self._emit()
            return
        if ev.event == "download_progress":
            done = sum(p[0] for p in ev.download.values())
            total = sum(p[1] for p in ev.download.values())
            d = self._downloads.setdefault(ev.model, {"id": ev.model, "name": self._model_name(ev.model)})
            d.update(done=done, total=total, state="downloading")
            d.pop("error", None)
            self._emit()
            return
        if ev.event in ("model_status", "status_change"):
            rm = self._router_models.get(ev.model)
            if rm is None:
                await self._refresh_router_models()
                rm = self._router_models.get(ev.model)
                if rm is None:
                    return
            if ev.model in self._architect_unloads:
                # Architect asked llama.cpp to unload this model (see _apply_architect_view).
                if ev.status != "unloaded":
                    return  # late news from a process that is on its way out
                del self._architect_unloads[ev.model]
                self._dismissed[ev.model] = time.monotonic()
            elif ev.model in self._dismissed:
                if ev.status == "loaded":
                    del self._dismissed[ev.model]
                elif ev.status == "loading":
                    # A new load (through the API), or late news of the one Architect stopped: the
                    # model list tells which.
                    self._poll_wake.set()
            if ev.status:
                rm.status = ev.status
            if ev.status == "loading":
                rm.failed = False
                if ev.progress:
                    rm.load_progress = ev.progress
            elif ev.status == "loaded":
                rm.load_progress = 1.0
                self._poll_wake.set()  # (what the model can do, e.g. read pictures, is known for sure now)
            elif ev.status == "unloaded":
                rm.load_progress = 0.0
                crashed = ev.failed or (ev.exit_code not in (None, 0))
                if crashed and ev.model not in self._dismissed:
                    rm.failed = True
                    rm.exit_code = ev.exit_code
                if ev.model == self._loading_target:
                    rm.status = "loading"  # a switch is about to load it
                    rm.failed, rm.exit_code = False, None
            self._model_changed.set()
            self._emit()

    async def _forget_download_later(self, mid: str) -> None:
        await asyncio.sleep(8)
        d = self._downloads.get(mid)
        rm = self._router_models.get(mid)
        if rm is not None and rm.status == "incomplete" and d and d.get("state") == "failed":
            return  # partial files are still there: keep offering to continue or cancel
        if d and d.get("state") != "downloading":
            self._downloads.pop(mid, None)
            self._emit()

    # ------------------------------------------------------------------
    # models
    # ------------------------------------------------------------------

    def _model_names(self) -> list[tuple[str, str]]:
        out: dict[str, str] = {}
        for m in self._local:
            if m.usable:
                out[m.id] = m.name
        for mid, rm in self._router_models.items():
            if mid not in out and rm.status not in ("downloading", "incomplete"):
                out[mid] = self._model_name(mid)
        return sorted(out.items(), key=lambda kv: kv[1].lower())

    def _model_name(self, mid: str) -> str:
        for m in self._local:
            if m.id == mid:
                return m.name
        name, quant = models_mod.friendly_from_router_id(mid)
        return f"{name} {quant}".strip() if quant and ":" in mid else name

    def _model_vision(self, mid: str) -> bool:
        cfg = self.config.get()
        if cfg["models"].get(mid, {}).get("vision") is False:
            return False
        rm = self._router_models.get(mid)
        if rm and "image" in (rm.input_modalities or []):
            return True
        return any(m.id == mid and bool(m.mmproj) for m in self._local)

    async def models(self) -> list[Model]:
        cfg = self.config.get()
        current = cfg["lastModelId"]
        lent = self.cluster.lent_bytes()
        out: dict[str, Model] = {}
        for m in self._local:
            fit, fit_text = (models_mod.fit_verdict(m.size_bytes, m.moe, self._hw, lent) if self._hw
                             else ("unknown", ""))
            out[m.id] = {
                "id": m.id, "name": m.name, "quant": m.quant, "params": m.params, "arch": m.arch,
                "sizeBytes": m.size_bytes, "contextMax": m.context_max, "vision": bool(m.mmproj),
                "source": "folder", "path": m.path, "state": "unloaded", "current": m.id == current,
                "settings": cfg["models"].get(m.id, {}), "fit": fit, "fitText": fit_text,
                "usable": m.usable, "problem": m.problem,
            }
        for mid, rm in list(self._router_models.items()):
            if rm.status in ("downloading", "incomplete"):
                continue
            entry = out.get(mid)
            if entry is None:
                name, quant = models_mod.friendly_from_router_id(mid)
                size = _file_size(rm.path) or await self._download_size(mid)
                cat = models_mod.catalog_entry(mid)
                moe = "a3b" in mid.lower() or "moe" in mid.lower() or bool(cat and "moe" in cat.get("tags", []))
                fit, fit_text = (models_mod.fit_verdict(size, moe, self._hw, lent) if (self._hw and size)
                                 else ("unknown", ""))
                # Downloads are "cache" models whatever the router's source says: a preset section
                # with the same name (a setting that applies when the model loads) makes llama.cpp
                # call it "preset", but it is still Architect's download.
                entry = {
                    "id": mid, "name": name, "quant": quant, "sizeBytes": size, "source": "cache",
                    "path": rm.path, "current": mid == current, "settings": cfg["models"].get(mid, {}),
                    "fit": fit, "fitText": fit_text, "usable": True,
                    "contextMax": rm.context_length,
                }
                if cat and cat.get("params"):
                    entry["params"] = cat["params"]
                out[mid] = entry
            entry["state"] = _router_state(rm)  # type: ignore[typeddict-item]
            if entry["state"] == "loading":
                entry["progress"] = round(rm.load_progress, 3)
            entry["vision"] = self._model_vision(mid)
            if rm.context_length and not entry.get("contextMax"):
                entry["contextMax"] = rm.context_length
        for mid, entry in out.items():
            entry["pooled"] = mid in self._pooled  # type: ignore[typeddict-unknown-key]
            tools = self.caps.known_tools(mid)
            if tools is not None:
                entry["tools"] = tools
            thinking = self._known_thinking(mid)
            if thinking is not None:
                entry["thinking"] = thinking.thinking is True
        items = list(out.values())
        items.sort(key=lambda m: (not m.get("current"), m.get("name", "").lower()))
        return items

    async def _download_size(self, mid: str) -> int:
        """Size of a downloaded model: its files in llama.cpp's cache (the router lists
        downloads by repo, not by file), else the catalog's size; 0 if unknown."""
        hit = self._sizes.get(mid)
        if hit is not None and time.monotonic() - hit[0] < 60:
            return hit[1]
        try:
            size = await asyncio.to_thread(models_mod.hf_cache_size, mid)
        except Exception:  # noqa: BLE001
            log.debug("sizing %s failed", mid, exc_info=True)
            size = 0
        if not size:
            cat = models_mod.catalog_entry(mid)
            size = int(cat.get("sizeBytes", 0)) if cat else 0
        self._sizes[mid] = (time.monotonic(), size)
        return size

    async def _known_model(self, mid: str) -> bool:
        if any(m.id == mid and m.usable for m in self._local):
            return True
        if mid in self._router_models:
            return True
        sup = self.supervisor
        if not sup or sup.state != "running" or not sup.client:
            # llama.cpp is (re)starting and can't list its downloads yet: trust what Architect knows.
            cfg = self.config.get()
            return _is_download_id(mid) and (mid in cfg["downloaded"] or mid == cfg["lastModelId"])
        await self._refresh_router_models()
        return mid in self._router_models

    async def select_model(self, model_id: str) -> None:
        model_id = (model_id or "").strip()
        if not model_id or not await self._known_model(model_id):
            raise NotFound("That model isn't on this PC any more. Try Rescan in Settings → Models.")
        self.config.update(lambda c: c.__setitem__("lastModelId", model_id))
        self._emit()
        if not self._server_path():
            raise UserError("Install llama.cpp first (Settings → llama.cpp).", 409)
        sup = self.supervisor
        state = sup.state if sup else "stopped"
        if state != "running":
            # Loaded as soon as llama.cpp runs. Start it only if nothing is starting it already.
            self._pending_load = True
            if state not in ("starting", "restarting") and not self._supervisor_lock.locked() \
                    and not self._booting:
                self._spawn(self._restart_server(load_last=True))
            return
        if model_id not in self._router_models:
            # A model folder changed since the server started: rewrite presets and reload the list.
            await asyncio.to_thread(self._write_presets)
            await self._refresh_router_models(reload=True)
        self._begin_load(model_id)

    def _router_client(self) -> Optional[llamasrv.RouterClient]:
        sup = self.supervisor
        return sup.client if sup is not None else None

    async def _ask_unload(self, client: llamasrv.RouterClient, mid: str) -> None:
        """Ask llama.cpp to unload a model. It answers at once, but the model stays "loaded" (and
        keeps its memory and its place as the one running model) until its process has exited.
        Architect shows it as unloaded right away and remembers the request until llama.cpp reports
        the model as gone (see _apply_architect_view and _wait_unloaded)."""
        self._architect_unloads[mid] = time.monotonic()
        try:
            stopping = await client.unload(mid)
        except Exception:  # noqa: BLE001
            log.info("unload of %s failed", mid, exc_info=True)
            self._architect_unloads.pop(mid, None)
            return
        if not stopping:
            self._architect_unloads.pop(mid, None)  # it wasn't running
        rm = self._router_models.get(mid)
        if rm is not None and rm.status in _RUNNING:
            rm.status = "unloaded"
            rm.load_progress = 0.0
        self._model_changed.set()
        self._emit()

    async def _wait_unloaded(self, deadline: float) -> bool:
        """Wait until every model Architect asked llama.cpp to unload is gone (the event stream
        says so; the model list is read too, in case the stream is down). False if some are
        still there at ``deadline``."""
        interval = 0.05
        while self._architect_unloads and time.monotonic() < deadline:
            self._model_changed.clear()
            try:
                await asyncio.wait_for(self._model_changed.wait(), interval)
            except asyncio.TimeoutError:
                await self._refresh_router_models()
                interval = min(interval * 2, 1.0)
        return not self._architect_unloads

    def _begin_load(self, model_id: str) -> None:
        """Load ``model_id`` in the background. It is shown as loading from this moment on, also
        while its switch waits for an earlier one to finish."""
        rm = self._router_models.get(model_id)
        if rm is not None and rm.status == "unloaded":
            self._loading_target = model_id
            rm.status = "loading"
            rm.failed, rm.exit_code = False, None
            rm.load_progress = 0.0
            self._model_changed.set()
            self._emit()
        self._spawn(self._load(model_id, self._unload_gen))

    async def _load(self, model_id: str, gen: Optional[int] = None) -> None:
        """Make ``model_id`` the loaded model: unload the others, wait until they are gone, then
        load it. llama.cpp runs one model at a time and refuses a load ("model limit reached")
        while another model is still loading, answering or on its way out, so the order matters.

        One switch runs at a time. When its turn comes, a switch does nothing unless its model
        is still the selected one, and it stops when the user picks another model or presses
        Unload meanwhile; picking B and then A again therefore ends with A loaded."""
        if gen is None:
            gen = self._unload_gen

        def wanted() -> bool:
            return (not self._stopping and gen == self._unload_gen
                    and (self.config.get()["lastModelId"] == model_id or self._council_target == model_id))

        async with self._load_lock:
            rm = self._router_models.get(model_id)
            if not wanted() or self._router_client() is None:
                if self.config.get()["lastModelId"] == model_id and self._router_client() is not None:
                    return  # (Unload was pressed, or a newer request for this model is waiting its turn)
                if self._loading_target == model_id:
                    self._loading_target = ""
                if rm is not None and rm.status == "loading" and not await self._refresh_router_models():
                    rm.status = "unloaded"
                    self._model_changed.set()
                    self._emit()
                return
            others = any(mid != model_id and r.status in _RUNNING for mid, r in self._router_models.items())
            started = rm is not None and (rm.status in ("loaded", "sleeping")
                                          or (rm.status == "loading" and self._loading_target != model_id))
            if started and not others and not self._architect_unloads:
                return  # it is the running model already (llama.cpp wakes a sleeping one by itself)
            self._loading_target = model_id
            if rm is not None:
                if rm.status != "loading":
                    rm.load_progress = 0.0
                rm.status = "loading"
                rm.failed, rm.exit_code = False, None
            self._model_changed.set()
            self._emit()
            accepted, error = False, None
            try:
                accepted, error = await self._switch_to(model_id, wanted, gen)
            finally:
                if self._loading_target == model_id:
                    self._loading_target = ""
            rm = self._router_models.get(model_id)
            if error is not None:
                log.warning("load failed: %s", error.message)
                if rm is not None:
                    rm.status = "unloaded"
                    # (503: llama.cpp is restarting or busy. The model itself isn't the problem.)
                    rm.failed = error.status != 503
                self._model_changed.set()
                self._emit()
            elif not accepted and not await self._refresh_router_models():
                # (Given up, or the model was running already: show what llama.cpp reports. Here it
                # couldn't be asked.)
                rm = self._router_models.get(model_id)
                if rm is not None and rm.status == "loading":
                    rm.status = "unloaded"
                self._model_changed.set()
                self._emit()

    async def _switch_to(self, model_id: str, wanted: Callable[[], bool],
                         gen: int) -> tuple[bool, Optional[UserError]]:
        """The work of _load: (llama.cpp accepted the load, the error if it refused for good)."""
        deadline = time.monotonic() + SWITCH_WAIT_SECONDS
        delay = 0.2
        while True:
            client = self._router_client()
            if client is None or not wanted():
                return False, None
            for mid, rm in list(self._router_models.items()):
                if mid != model_id and rm.status in _RUNNING:
                    await self._ask_unload(client, mid)
            gone = await self._wait_unloaded(min(deadline, time.monotonic() + UNLOAD_WAIT_SECONDS))
            client = self._router_client()
            if client is None or not wanted():
                return False, None
            if not gone:
                if time.monotonic() < deadline:
                    continue
                log.warning("loading %s: the models before it didn't unload in time", model_id)
                return False, None
            self._dismissed.pop(model_id, None)  # from here on, a failure of this model is a real one
            # The other machines may have come or gone since presets.ini was written (it is not
            # rewritten while a model runs: llama.cpp would unload it). Nothing runs now.
            if await asyncio.to_thread(self._write_presets):
                await self._refresh_router_models(reload=True)
            try:
                started = await client.load(model_id)
            except llamasrv.ModelLimitReached:
                # A model Architect didn't know about is running (e.g. loaded through the API), or
                # one is still on its way out: look again, unload, and try again.
                if time.monotonic() >= deadline:
                    log.warning("loading %s: llama.cpp had no room for it in time", model_id)
                    return False, None
                await asyncio.sleep(delay)
                delay = min(delay * 2, 2.0)
                await self._refresh_router_models()
                continue
            except UserError as e:
                return False, e
            if not started:
                return False, None  # running already
            self._load_sent[model_id] = time.monotonic()
            if gen != self._unload_gen:
                await self._ask_unload(client, model_id)  # Unload was pressed while llama.cpp took the load
            return True, None

    async def unload_model(self) -> None:
        self._unload_gen += 1  # (also stops a model switch that is under way, see _load)
        self._loading_target = ""
        client = self._router_client()
        if client is None:
            return
        for mid, rm in list(self._router_models.items()):
            if rm.status in _RUNNING:
                await self._ask_unload(client, mid)
        await self._refresh_router_models()

    async def _ensure_loaded(self) -> None:
        """Called by the chat manager before generating: wait until the selected model (read
        again on every pass, since the user may pick another one meanwhile) is ready. While a
        council's members answer in another chat, it waits for them first."""
        await self.gate.wait_free()
        await self._ensure_model("")

    async def _ensure_model(self, fixed: str) -> None:
        """Wait until a model is loaded and ready: ``fixed`` (a council member), or "" for the
        selected one."""
        if not fixed and not self.config.get()["lastModelId"]:
            raise UserError("No model is selected yet. Pick one with the model button next to Send.")
        if not self._server_path():
            raise UserError("llama.cpp isn't installed yet. Open Settings → llama.cpp to install it.")
        deadline = time.monotonic() + LOAD_WAIT_SECONDS
        kicks: dict[str, int] = {}  # model id -> loads started for this message
        kicked_at: dict[str, int] = {}  # model id -> self._unload_gen when it was last started
        while time.monotonic() < deadline:
            mid = fixed or self.config.get()["lastModelId"]
            if not mid:
                raise UserError("No model is selected yet. Pick one with the model button next to Send.")
            sup = self.supervisor
            if sup and sup.state == "error":
                raise UserError(_brief(sup.message)
                                or "llama.cpp has stopped. Try Settings → llama.cpp → Restart.")
            rm = self._router_models.get(mid)
            if rm and rm.status in ("loaded", "sleeping"):
                return  # (the router wakes a sleeping model on the request)
            n = kicks.get(mid, 0)
            if rm and rm.failed and n and rm.status not in ("loading", "loaded"):
                raise UserError(f"{self._model_name(mid)} couldn't be loaded. It may need more memory than "
                                "your PC has free. Try a smaller model, or see Settings → Logs.")
            if sup and sup.state == "running" and sup.client and (rm is None or rm.status != "loading"):
                if rm is None:
                    await self._refresh_router_models(reload=True)
                    rm = self._router_models.get(mid)
                    if rm is None:
                        raise UserError(f"{self._model_name(mid)} can't be found any more." if fixed else
                                        "The selected model can't be found any more. Pick another model.")
                if rm.status not in ("loading", "loaded", "sleeping"):
                    if n and kicked_at.get(mid) != self._unload_gen:
                        raise UserError("The model was unloaded before it finished loading. Send your message "
                                        "again to load it.")
                    if n >= LOAD_KICKS:
                        raise UserError(f"{self._model_name(mid)} stopped loading several times. Try again, or "
                                        "see Settings → Logs.")
                    kicks[mid] = n + 1
                    kicked_at[mid] = self._unload_gen
                    await self._load(mid)
                    continue
            self._model_changed.clear()
            try:
                await asyncio.wait_for(self._model_changed.wait(), 2.0)
            except asyncio.TimeoutError:
                await self._refresh_router_models()
        raise UserError("The model is taking too long to load. Try again, or pick a smaller model.")

    def _request_options(self, model_id: str) -> dict[str, Any]:
        """Sampling settings sent with each chat request: the catalog's recommended values for a
        downloaded catalog model, overridden by the user's own settings for the model. (Folder
        models also have them in their preset; downloaded models don't, see _write_presets.)"""
        s: dict[str, Any] = models_mod.catalog_defaults(model_id) if _is_download_id(model_id) else {}
        s.update(self.config.get()["models"].get(model_id, {}))
        out: dict[str, Any] = {}
        for key, field in (("temperature", "temperature"), ("topP", "top_p"), ("topK", "top_k"),
                           ("minP", "min_p"), ("presencePenalty", "presence_penalty")):
            v = s.get(key)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                continue
            out[field] = int(v) if key == "topK" else float(v)
        return out

    async def _complete(self, model_id: str, messages: list[dict],
                        on_delta: Callable[[str, str], None], *, extra: Optional[dict] = None) -> dict:
        """One chat request. ``extra`` (fields of a step of the tool loop: tools, tool_choice,
        max_tokens, presence_penalty, ...) goes over the model's sampling settings."""
        async with self.gate.request(model_id):  # (while a council swaps models, other requests wait)
            sup = self.supervisor
            if not sup or not sup.client:
                raise UserError("llama.cpp isn't running. Try Settings → llama.cpp → Restart.")
            options = self._request_options(model_id)
            if extra:
                options.update(extra)
            return await sup.client.chat_stream(model_id, messages, options=options, on_delta=on_delta)

    # -- the council (architect.council) ----------------------------------------------------

    def _council_members(self, chat: Any, chair_id: str) -> list[tuple[str, str]]:
        """The members of a council reply: the setting councilModels, in its order, without the
        chosen model and without models that are gone or can't be used."""
        wanted = council_mod.clean_members(self.config.get()["settings"].get("councilModels"))
        names = dict(self._model_names())
        return [(mid, names[mid]) for mid in wanted if mid != chair_id and mid in names]

    def _council_sits_out(self, chat: Any) -> str:
        chat_id = chat.get("id") if isinstance(chat, dict) else ""
        if isinstance(chat_id, str) and chat_id and (self.screen.armed(chat_id) or self.screen.active_chat() == chat_id):
            return council_mod.NOTICE_SCREEN
        return ""

    @contextlib.asynccontextmanager
    async def _council_session(self, chat_id: str) -> AsyncIterator[None]:
        async with self.gate.council(chat_id):
            try:
                yield
            finally:
                self._council_target = ""

    async def _council_load(self, model_id: str) -> None:
        """Make a council member the running model and wait until it is ready."""
        self.gate.member = model_id
        self._council_target = model_id
        await self._ensure_model(model_id)

    async def _council_plan(self, chat: Any, model_id: str) -> Any:
        return await self.toolkit.council_plan(chat, model_id=model_id)

    async def set_model_settings(self, model_id: str, settings: ModelSettings) -> Model:
        if not isinstance(settings, dict):
            raise UserError("Settings must be an object.")
        clean = _clean_model_settings(settings)
        if not await self._known_model(model_id):
            raise NotFound("That model isn't on this PC any more.")
        self.config.update(lambda c: c["models"].__setitem__(model_id, clean))
        changed = await asyncio.to_thread(self._write_presets)
        if changed and self._router_client() is not None:
            was_loaded = self._router_models.get(model_id)
            was = was_loaded.status if was_loaded else ""
            if was in _RUNNING:
                # llama.cpp unloads a running model whose settings changed when it reads the model
                # list again, and answers once the model is gone: that is Architect's doing, not a crash.
                self._architect_unloads[model_id] = time.monotonic()
            await self._refresh_router_models(reload=True)
            if self._architect_unloads.pop(model_id, None) is not None:
                # It is still running (these settings need no reload): show what llama.cpp reports.
                await self._refresh_router_models()
            if was in ("loaded", "loading") and model_id == self.config.get()["lastModelId"]:
                self._begin_load(model_id)
        for m in await self.models():
            if m["id"] == model_id:
                return m
        raise NotFound()

    async def rescan_models(self) -> None:
        self._spawn(self._rescan(force_reload=True))

    async def find_models(self) -> dict[str, Any]:
        # One search at a time: a second page asking meanwhile gets the same answer. The search
        # is bounded in time by models.find_model_folders() and outlives a caller that went away.
        while True:
            task = self._find_task
            if task is None or task.done():
                break
            if not self._find_cancel.is_set():
                return await asyncio.shield(task)
            await asyncio.wait([task])  # a cancelled search is ending: start afresh after it
        self._find_cancel = threading.Event()
        cfg = self.config.get()
        task = self._find_task = self._spawn(models_mod.find_model_folders(
            list(cfg["settings"]["modelFolders"]),
            # Never offered: llama.cpp's download cache (the router lists those models itself)
            # and Architect's own data folder.
            [models_mod.hf_cache_dir(), str(self.paths.data_dir)],
            cancel=self._find_cancel))
        return await asyncio.shield(task)

    async def cancel_find_models(self) -> None:
        self._find_cancel.set()

    async def list_folder(self, path: str) -> dict[str, Any]:
        return await models_mod.list_folder(path)

    async def _rescan_loop_once(self) -> None:
        await asyncio.sleep(0.5)
        await self._rescan(force_reload=False)

    async def _rescan(self, force_reload: bool) -> None:
        # One scan at a time, each with the folder list current when it starts: an older, slower
        # scan can't overwrite the result of a newer one.
        async with self._rescan_lock:
            cfg = self.config.get()
            folders = cfg["settings"]["modelFolders"]
            try:
                found = await models_mod.scan(folders, [models_mod.hf_cache_dir()])
            except Exception:  # noqa: BLE001
                log.exception("model scan failed")
                return
            self._local = found
            try:
                models_mod.save_scan_cache(self.paths.models_cache, found)
            except (OSError, ValueError):
                log.warning("could not save the model list", exc_info=True)
            changed = await asyncio.to_thread(self._write_presets)
            if (changed or force_reload) and self.supervisor and self.supervisor.client:
                await self._refresh_router_models(reload=True)
            self._emit()

    # ------------------------------------------------------------------
    # machines (architect.cluster)
    # ------------------------------------------------------------------

    def _use_pool(self, s: ModelSettings, size: int, moe: bool, lent: int) -> bool:
        """Does a model run across the other machines? "pool" and "local" say so; "auto" (the
        default) uses them when it wouldn't run well on this machine alone. An MoE model that
        fits here with its experts on the CPU stays here: that is quick, the network is not."""
        placement = (s or {}).get("placement") or "auto"
        if placement in ("local", "pool"):
            return placement == "pool"
        if not size or not self._hw or not lent:
            return False
        here, _ = models_mod.fit_verdict(size, moe, self._hw)
        return not (here == "gpu" or (moe and here in ("partial", "cpu")))

    def _pool_changed(self) -> None:
        """The machines a model can use changed: write presets.ini again now, unless a model is
        running (llama.cpp would unload one whose section changed); then it is done right before
        the next load (_switch_to)."""
        if not self._stopping:
            self._spawn(self._apply_pool())

    async def _apply_pool(self) -> None:
        if any(rm.status in _RUNNING for rm in self._router_models.values()):
            self._emit()
            return
        if await asyncio.to_thread(self._write_presets) and self._router_client() is not None:
            await self._refresh_router_models(reload=True)
        self._emit()

    def _engine_tag(self) -> str:
        """The llama.cpp build this machine runs ("b8492"), "" for a program chosen by hand."""
        cfg = self.config.get()
        if cfg["settings"].get("engineBackend") == "custom":
            return ""
        tag = str(cfg["engine"].get("tag") or "")
        return tag if re.fullmatch(r"b\d+", tag) else ""

    def _engine_backend(self) -> str:
        return str(self.config.get()["engine"].get("backend") or "")

    def _rpc_folder(self, tag: str) -> Optional[Path]:
        """A folder of llama.cpp build ``tag`` here (one with rpc-server first, then this machine's
        own build type), or None."""
        try:
            builds = [i for i in self.installer.list_installed() if i.tag == tag]
        except OSError:
            return None
        backend = self._engine_backend()
        builds.sort(key=lambda i: (cluster_mod.find_rpc_server(i.dir) is None, i.backend != backend))
        return builds[0].dir if builds else None

    def _rpc_folders(self) -> list[Path]:
        """Builds the machines that use this one need (prune must keep them)."""
        out = []
        for tag in set(self.cluster.user_tags.values()):
            folder = self._rpc_folder(tag)
            if folder is not None:
                out.append(folder)
        return out

    def _rpc_problem(self, tag: str) -> str:
        failed = self._rpc_failed.get(tag)
        if failed and time.monotonic() - failed[0] < RPC_RETRY_SECONDS:
            return failed[1]
        return ""

    def _want_rpc_build(self, tag: str) -> None:
        """A machine that uses this one runs llama.cpp ``tag``: get the same build (in the
        background; this machine's own llama.cpp stays as it is)."""
        if self._stopping or (self._rpc_task is not None and not self._rpc_task.done()):
            return
        if self._install_task is not None and not self._install_task.done():
            return  # (this machine is installing its own llama.cpp: asked again in a few seconds)
        if self._rpc_problem(tag):
            return
        self._rpc_task = self._spawn(self._get_rpc_build(tag))

    async def _get_rpc_build(self, tag: str) -> None:
        self._rpc_installing = {"tag": tag, "progress": 0.0}
        self._emit()
        try:
            if not self._hw:
                await self._detect_hardware()
            rel = await self.installer.release(tag)

            def progress(done: int, total: int, _msg: str) -> None:
                self._rpc_installing = {"tag": tag, "progress": round(done / total, 3) if total else 0.0}
                self._emit()

            inst = await self.installer.install(rel, self._engine_backend() or "auto", self._hw, progress)
            if cluster_mod.find_rpc_server(inst.dir) is None:
                self._rpc_failed[tag] = (time.monotonic(), f"llama.cpp {tag} for this computer has no RPC helper "
                                                           "program (rpc-server).")
            log.info("llama.cpp %s is ready for the machines that use this one", tag)
        except UserError as e:
            self._rpc_failed[tag] = (time.monotonic(), e.message)
            log.warning("getting llama.cpp %s for another machine failed: %s", tag, e.message)
        except Exception:  # noqa: BLE001
            log.exception("getting llama.cpp %s for another machine failed", tag)
            self._rpc_failed[tag] = (time.monotonic(), "Getting llama.cpp failed. Details are in Settings → Logs.")
        finally:
            self._rpc_installing = None
            self._emit()

    def machines(self, *, from_pc: bool) -> dict[str, Any]:
        out = self.cluster.view(from_pc=from_pc)
        out["models"] = sorted(self._pooled)
        return out

    async def search_machines(self, *, from_pc: bool) -> dict[str, Any]:
        await asyncio.gather(self.cluster.search(), self.cluster.refresh_addresses())
        return self.machines(from_pc=from_pc)

    async def add_machine(self, address: str, code: str) -> dict[str, Any]:
        await self.cluster.add(address, code)
        return self.machines(from_pc=True)

    async def remove_machine(self, machine_id: str) -> dict[str, Any]:
        await self.cluster.remove(machine_id)
        return self.machines(from_pc=True)

    async def set_machine_enabled(self, machine_id: str, enabled: bool) -> dict[str, Any]:
        await self.cluster.set_enabled(machine_id, enabled)
        return self.machines(from_pc=True)

    async def open_machine_pairing(self) -> dict[str, Any]:
        await self.cluster.refresh_addresses()
        await self.cluster.open_pairing()
        return self.machines(from_pc=True)

    async def close_machine_pairing(self) -> dict[str, Any]:
        self.cluster.close_pairing()
        return self.machines(from_pc=True)

    async def forget_machine_user(self, machine_id: str) -> dict[str, Any]:
        if machine_id not in self.cluster.store.users:
            raise NotFound("That machine can't use this one any more.")
        await self.cluster.remove_user(machine_id)
        return self.machines(from_pc=True)

    async def clear_machine_cache(self) -> dict[str, Any]:
        await self.cluster.clear_cache()
        return self.machines(from_pc=True)

    async def catalog(self) -> list[CatalogEntry]:
        installed = {m["id"] for m in await self.models()}
        return models_mod.catalog_for(self._hw, installed, self.cluster.lent_bytes())

    async def download_model(self, model_id: str) -> None:
        model_id = (model_id or "").strip()
        if not _valid_hf_id(model_id):
            raise UserError('Use the form "user/repo:QUANT", for example unsloth/gemma-4-12b-it-GGUF:Q4_K_M.')
        sup = self.supervisor
        if not sup or not sup.client or sup.state != "running":
            raise UserError("llama.cpp needs to be running to download models. Install it first.", 409)
        current = self._downloads.get(model_id)
        if current and current.get("state") == "downloading":
            return  # already on its way (e.g. a double click)
        self._downloads[model_id] = {"id": model_id, "name": self._model_name(model_id), "done": 0,
                                     "total": 0, "state": "downloading"}
        self._emit()
        try:
            await sup.client.download(model_id)
        except UserError as e:
            self._downloads[model_id].update(state="failed", error=e.message)
            self._spawn(self._forget_download_later(model_id))
            self._emit()
            raise
        self._download_sent[model_id] = time.monotonic()

    async def cancel_download(self, model_id: str) -> None:
        sup = self.supervisor
        if not sup or not sup.client:
            return
        try:
            await sup.client.delete(model_id)  # drops partial files and stops the download
        except UserError:
            rm = self._router_models.get(model_id)
            if rm is not None and rm.status in ("downloading", "incomplete"):
                raise
            # llama.cpp doesn't know this download any more (it restarted): nothing left to stop.
            log.info("cancelling the download of %s: llama.cpp no longer has it", model_id, exc_info=True)
        finally:
            d = self._downloads.get(model_id)
            self._download_sent.pop(model_id, None)
            if d:
                d.update(state="cancelled")
                d.pop("error", None)
                self._spawn(self._forget_download_later(model_id))
            self._emit()

    async def delete_model(self, model_id: str) -> None:
        model_id = (model_id or "").strip()
        if not _is_download_id(model_id):
            raise UserError("Architect only deletes models it downloaded. Delete your own files in File Explorer.")
        sup = self.supervisor
        if not sup or not sup.client or sup.state != "running":
            raise UserError("llama.cpp isn't running.", 409)
        rm = self._router_models.get(model_id)
        if rm is None:
            await self._refresh_router_models()
            rm = self._router_models.get(model_id)
            if rm is None:
                raise NotFound("That model isn't on this PC any more.")
        if rm.status == "downloading":
            raise UserError("This model is still downloading. Cancel the download instead.", 409)
        running = rm.status in _RUNNING or model_id in self._architect_unloads
        # Its settings are forgotten first, so no preset section brings it back as a model without
        # files (llama.cpp also refuses to delete a model that has a section). They are kept here
        # and put back if the model can't be deleted after all.
        cfg = self.config.get()
        settings = cfg["models"].get(model_id)
        place = cfg["downloaded"].index(model_id) if model_id in cfg["downloaded"] else -1
        selected = cfg["lastModelId"] == model_id

        def forget(c: dict) -> None:
            c["models"].pop(model_id, None)
            c["downloaded"] = [x for x in c["downloaded"] if x != model_id]
            if c["lastModelId"] == model_id:
                c["lastModelId"] = ""

        def put_back(c: dict) -> None:
            if settings is not None:
                c["models"].setdefault(model_id, settings)
            if place >= 0 and model_id not in c["downloaded"]:
                c["downloaded"].insert(min(place, len(c["downloaded"])), model_id)
            if selected and not c["lastModelId"]:
                c["lastModelId"] = model_id

        self.config.update(forget)
        try:
            await self._delete_download(sup, model_id, running, rm.source)
        except BaseException as e:
            # Unless llama.cpp's list shows that the model is gone after all, it is still there,
            # and so are its settings.
            if await self._refresh_router_models() and model_id not in self._router_models:
                if isinstance(e, Exception):
                    log.info("deleting %s ended with an error, but the model is gone: %s", model_id, e)
                    self._sizes.pop(model_id, None)
                    self._forget_model_counts(model_id)
                    return
                raise
            self.config.update(put_back)
            try:
                if await asyncio.to_thread(self._write_presets):
                    await self._refresh_router_models(reload=True)
            except Exception:  # noqa: BLE001
                log.exception("restoring the settings of %s failed", model_id)
            self._emit()
            if isinstance(e, UserError) or not isinstance(e, Exception):
                raise
            log.exception("deleting %s failed", model_id)
            raise UserError("Architect couldn't delete this model. Try again in a moment.", 503) from e
        self._sizes.pop(model_id, None)
        self._forget_model_counts(model_id)
        await self._refresh_router_models(reload=True)

    def _forget_model_counts(self, model_id: str) -> None:
        """A deleted model's token counts are dropped from every project (design 5.3)."""
        try:
            self.project_store.forget_model(model_id)
        except Exception:  # noqa: BLE001 - only stale counts stay behind
            log.exception("forgetting the token counts of %s failed", model_id)

    async def _delete_download(self, sup: Any, model_id: str, running: bool, source: str) -> None:
        """The steps of delete_model that talk to llama.cpp. Raises UserError (503) when llama.cpp
        restarts in the middle: its client is looked up again after every wait."""

        def client() -> llamasrv.RouterClient:
            current = self.supervisor
            if current is None or current is not sup or current.client is None or current.state != "running":
                raise UserError(MSG_ENGINE_RESTARTING, 503)
            return current.client

        if running:
            await self._ask_unload(client(), model_id)
            await self._wait_unloaded(time.monotonic() + UNLOAD_WAIT_SECONDS)
        changed = await asyncio.to_thread(self._write_presets)
        if source not in ("cache", ""):
            # llama.cpp started while the model had a preset section, so it lists it as a preset
            # model and refuses to delete it. Without the section, a restart lists it as a download.
            client()
            await self._restart_server(load_last=True)
            sup = self.supervisor
            if not sup or not sup.client or sup.state != "running":
                raise UserError("llama.cpp didn't restart, so the model couldn't be deleted. Try again.", 503)
            if model_id not in self._router_models:
                return  # its files were already gone
        elif changed:
            client()
            await self._refresh_router_models(reload=True)
        await client().delete(model_id)

    def resolve_model_for_api(self, requested: str) -> str:
        requested = (requested or "").strip()
        if requested and (requested in self._router_models or any(m.id == requested for m in self._local)):
            return requested
        return self.config.get()["lastModelId"] or requested

    def upstream(self) -> Optional[tuple[str, str]]:
        """Where the gateway may forward a request together with llama.cpp's key. None unless the
        llama-server Architect started is known to be the one listening there: ``state`` alone is
        not enough, because it still says "running" for a moment after the process has gone
        (the supervisor reads the last of its output first) and the port is already free."""
        sup = self.supervisor
        if not sup or sup.state != "running" or not sup.base_url or not sup.api_key:
            return None
        if sup.client is None or sup.client.suspended:
            return None
        return sup.base_url, sup.api_key

    # ------------------------------------------------------------------
    # chats
    # ------------------------------------------------------------------

    async def chats(self) -> list[ChatSummary]:
        out = self.chat_store.list()
        for c in out:
            c["generating"] = self.chat_manager.generating(c["id"])
            self._hide_gone_project(c)
        return out

    def _project_gone(self, project_id: Any) -> bool:
        """A chat's projectId whose project doesn't exist (any more): it counts as none."""
        return bool(project_id) and not self.project_store.exists(project_id)

    def _hide_gone_project(self, chat: Any) -> Any:
        if isinstance(chat, dict) and self._project_gone(chat.get("projectId")):
            chat.pop("projectId", None)
        return chat

    def _check_chat_extras(self, project_id: Optional[str], tools: Optional[dict]) -> Optional[dict]:
        """A chat can be put only into a project that exists (404 otherwise; "" takes it out of
        its project). Returns the switches the chat store keeps (``{"web": bool}``) or None when
        web search isn't among them. (Screen control is never stored: see _screen_switch.)"""
        if project_id and not self.project_store.exists(project_id):
            raise NotFound(MSG_PROJECT_GONE)
        if not isinstance(tools, dict) or not isinstance(tools.get("web"), bool):
            return None
        return {"web": tools["web"]}

    def _device_wrote(self, chat_ids: Any, who: str) -> None:
        """A caller that is not the PC (``who``: a device id, or "" when not known) changed these
        chats or their project: screen control is switched off for each of them that has it
        switched on (design 3.5), and the PC's row says which device it was. "pc" changes
        nothing. Never raises: the write itself has already happened."""
        screen = self.screen
        if who == "pc" or screen is None:
            return
        device = clean_name(self._device_name(who) or "", 60) or ANOTHER_DEVICE
        changed = False
        for chat_id in list(chat_ids or ()):
            try:
                if screen.armed(chat_id):
                    screen.disarm(chat_id, MSG_DISARMED_BY_DEVICE.format(device=device))
                    changed = True
            except Exception:  # noqa: BLE001
                log.exception("switching screen control off for a chat failed")
        if changed:
            self._emit()

    def _screen_problem(self, chat: Any, *, from_pc: bool) -> None:
        """Screen control may be switched on for this chat now, or UserError with the line of
        design 1.4 (403 from another device, 409 otherwise). The page itself says when it is
        not Architect's app window: the PC can't tell one window of its own from another."""
        problem = self.toolkit.screen_problem(chat if isinstance(chat, dict) else {}, self.config.get()["lastModelId"],
                                              from_pc=from_pc)
        if problem:
            raise UserError(problem, 403 if problem == screen_mod.ARM_PC_ONLY else 409)

    def _screen_switch(self, chat_id: str, on: bool) -> None:
        if on:
            self._arm(chat_id)
        else:
            self.screen.disarm(chat_id)
            self._armed_seen.discard(chat_id)
            self._emit()

    def _with_screen(self, chat: Any) -> Any:
        """Chat.tools as the PC sees it: ``screen`` while the chat is switched on for screen
        control, ``screenWhy`` when it was switched off from elsewhere (never stored; the
        gateway leaves both out for other devices)."""
        if not isinstance(chat, dict) or not isinstance(chat.get("id"), str):
            return chat
        on = self.screen.armed(chat["id"])
        why = "" if on else self.screen.why_off(chat["id"])
        if on or why:
            tools = dict(chat.get("tools") or {})
            tools.pop("screen", None)
            tools.pop("screenWhy", None)
            if on:
                tools["screen"] = True
            else:
                tools["screenWhy"] = why
            chat["tools"] = tools
        return chat

    async def create_chat(self, title: str = "", system_prompt: str = "", *, project_id: str = "",
                          tools: Optional[dict] = None, from_pc: bool = False, by: str = "",
                          council: bool = False) -> Chat:
        """A new chat. With a ``tools`` object that has no web switch it gets the setting
        webSearchDefault, as switched on at the PC (that setting can only be changed there).
        Without ``tools`` at all (an app from before 2.0, which can't show or switch web search)
        web search stays off."""
        switches = self._check_chat_extras(project_id, tools)
        screen = tools.get("screen") if isinstance(tools, dict) else None
        if screen is True:
            self._screen_problem({}, from_pc=from_pc)
        if not system_prompt:
            mid = self.config.get()["lastModelId"]
            system_prompt = self.config.get()["models"].get(mid, {}).get("systemPrompt", "") if mid else ""
        chat = self.chat_store.create(title or "", system_prompt or "", project_id=project_id or "",
                                      tools=switches, by=by, council=council is True)
        if switches is None and isinstance(tools, dict) and self.config.get()["settings"].get("webSearchDefault") is True:
            chat = await self.chat_store.update_async(chat["id"], tools={"web": True}, by="pc")
        if screen is True:
            self._screen_switch(chat["id"], True)
        return self._with_screen(chat)

    async def get_chat(self, chat_id: str) -> Chat:
        chat = await self.chat_store.get_async(chat_id)
        chat["generating"] = self.chat_manager.generating(chat_id)
        return chats_mod.light_chat(self._with_screen(self._hide_gone_project(chat)))

    async def update_chat(self, chat_id: str, title: Optional[str] = None,
                          system_prompt: Optional[str] = None, starred: Optional[bool] = None, *,
                          project_id: Optional[str] = None, tools: Optional[dict] = None,
                          from_pc: bool = False, by: str = "", effort: Optional[str] = None,
                          council: Optional[bool] = None) -> Chat:
        """Change a chat; ``None`` leaves a field as it is (``effort``: its thinking level). A
        projectId whose project is gone is cleared with this save. A change of the system prompt, the project or the web switch
        from a device switches screen control off for the chat."""
        switches = self._check_chat_extras(project_id, tools)
        screen = tools.get("screen") if isinstance(tools, dict) else None
        if screen is True:
            self._screen_problem(await self.chat_store.get_async(chat_id), from_pc=from_pc)
        chat = await self.chat_store.update_async(chat_id, title=title, system_prompt=system_prompt,
                                                  starred=starred, project_id=project_id, tools=switches, by=by,
                                                  effort=effort, council=council)
        if not from_pc and (system_prompt is not None or project_id is not None or tools is not None):
            self._device_wrote([chat_id], by)
        if isinstance(screen, bool) and (from_pc or not screen):
            self._screen_switch(chat_id, screen)
        if project_id is None and self._project_gone(chat.get("projectId")):
            chat = await self.chat_store.update_async(chat_id, project_id="")
        return chats_mod.light_chat(self._with_screen(self._hide_gone_project(chat)))

    async def delete_chat(self, chat_id: str) -> None:
        if self.screen.active_chat() == chat_id:
            self.screen.stop("chat")
        if self.chat_manager.generating(chat_id):
            await self.chat_manager.stop(chat_id)
        self.chat_store.delete(chat_id)
        self._screen_switch(chat_id, False)
        await asyncio.to_thread(self.screen.delete_chat, chat_id)  # its screenshots go with it
        await asyncio.to_thread(self.artifact_store.delete_for_chat, chat_id)  # ... and what it made
        self.threads.chat_deleted(chat_id)
        self.keeper.chat_deleted(chat_id)

    async def _check_force(self, chat_id: str, force: str) -> None:
        """A reply that must start with a web search ("Search the web for this") is refused with
        409 and a plain reason before anything is written when it can't."""
        if not force:
            return
        chat = await self.chat_store.get_async(chat_id)
        problem = self.toolkit.force_problem(chat, self.config.get()["lastModelId"], force)
        if problem:
            raise UserError(problem, 409)

    async def send_message(self, chat_id: str, content: str, images: Optional[list[str]] = None, *,
                           from_pc: bool = False, via: str = "", force: str = "",
                           effort: Optional[str] = None, spoken: bool = False) -> tuple[Message, str]:
        await self._check_force(chat_id, force)
        if images and not self._model_vision(self.config.get()["lastModelId"]):
            raise UserError("The current model can't look at pictures. Pick a model marked 'vision'.")
        if not from_pc:
            self._owe_notice(chat_id)
        await self.threads.person_writes(chat_id)  # (a thread that waited for an answer goes on)
        try:
            sent = await self.chat_manager.send(chat_id, content, images or [], from_pc=from_pc, via=via,
                                                force=force, effort=effort, spoken=spoken)
        except BaseException:
            await self.threads.person_gave_up(chat_id)
            raise
        if not from_pc:
            self._device_wrote([chat_id], via)
        return sent

    async def regenerate(self, chat_id: str, *, from_pc: bool = False, force: str = "",
                         effort: Optional[str] = None, message_id: str = "") -> str:
        await self._check_force(chat_id, force)
        if not from_pc:
            self._owe_notice(chat_id)
        started = await self.chat_manager.regenerate(chat_id, from_pc=from_pc, force=force, effort=effort,
                                                     message_id=message_id)
        if not from_pc:
            self._device_wrote([chat_id], "")
        return started

    # message actions (Architect 2.2): edit and send again, delete, versions, thumbs up or down

    async def edit_message(self, chat_id: str, message_id: str, content: str, *, from_pc: bool = False,
                           via: str = "", force: str = "", effort: Optional[str] = None) -> tuple[Message, str]:
        await self._check_force(chat_id, force)
        if not from_pc:
            self._owe_notice(chat_id)
        await self.threads.person_writes(chat_id)
        sent = await self.chat_manager.edit_message(chat_id, message_id, content, from_pc=from_pc, via=via,
                                                    force=force, effort=effort)
        if not from_pc:
            self._device_wrote([chat_id], via)
        return sent

    async def delete_message(self, chat_id: str, message_id: str) -> Chat:
        chat = await self.chat_manager.delete_message(chat_id, message_id)
        return self._with_screen(self._hide_gone_project(chat))

    async def show_version(self, chat_id: str, message_id: str, version: int) -> Chat:
        chat = await self.chat_manager.show_version(chat_id, message_id, version)
        return self._with_screen(self._hide_gone_project(chat))

    async def react(self, chat_id: str, message_id: str, reaction: Optional[dict]) -> Message:
        return await self.chat_manager.react(chat_id, message_id, reaction)

    # the queue: messages typed while a reply is being written (architect.chats, queue_add)

    async def queue_message(self, chat_id: str, content: str, images: Optional[list[str]] = None, *,
                            from_pc: bool = False, via: str = "", effort: Optional[str] = None
                            ) -> tuple[list, Optional[tuple[Message, str]]]:
        if images and not self._model_vision(self.config.get()["lastModelId"]):
            raise UserError("The current model can't look at pictures. Pick a model marked 'vision'.")
        result = await self.chat_manager.queue_add(chat_id, content, images or [], via=via, effort=effort)
        if not from_pc:
            self._device_wrote([chat_id], via)
        return result

    async def edit_queued(self, chat_id: str, item_id: str, content: str, *, from_pc: bool = False,
                          by: str = "") -> list:
        queue = await self.chat_manager.queue_edit(chat_id, item_id, content, via="pc" if from_pc else by)
        if not from_pc:
            self._device_wrote([chat_id], by)
        return queue

    async def remove_queued(self, chat_id: str, item_id: str) -> list:
        return await self.chat_manager.queue_remove(chat_id, item_id)

    async def send_queued_now(self, chat_id: str, item_id: str, *, from_pc: bool = False,
                              by: str = "") -> tuple[Message, str]:
        # Pressed at the PC: the message goes out as the one who typed it (its "via"). Pressed on
        # another device: as sent from that device (so a message typed at the PC can't start
        # screen control from a phone).
        return await self.chat_manager.queue_send_now(chat_id, item_id, stop=self.stop_generation,
                                                      via=None if from_pc else by)

    async def _send_queued(self, chat_id: str, item: dict) -> tuple[Message, str]:
        """How a waiting message is sent (automatically, or with "Send now"): as if it had just
        been sent by whoever typed it, with every check of a send."""
        via = item.get("via") if isinstance(item.get("via"), str) else ""
        return await self.send_message(chat_id, item.get("content") or "", item.get("images") or None,
                                       from_pc=via == "pc", via=via, effort=item.get("effort"))

    async def stop_generation(self, chat_id: str) -> None:
        if self.screen.active_chat() == chat_id:
            self.screen.stop("chat")  # (the run's notice goes on the reply, then it stops)
        await self.chat_manager.stop(chat_id)

    def stream_chat(self, chat_id: str) -> AsyncIterator[StreamEvent]:
        return self.chat_manager.stream(chat_id)

    # ------------------------------------------------------------------
    # the toolkit: projects, web search, screen control, the test report
    # ------------------------------------------------------------------
    #
    # The test report is a stub: it answers "This isn't available yet." (NotYet, HTTP 501) until
    # the package that owns it fills it in. Projects, web search and screen control are wired in.
    #
    # Projects (architect.projects): the store's quick methods take a lock and write small files, so
    # those that write run in a worker thread; reading text, searching and counting are async or
    # threaded in the store and the toolkit. Writes by a device switch screen control off for the
    # project's chats (_device_wrote).

    def _plain_chats(self) -> list[ChatSummary]:
        """The chats people started themselves: a project counts these, not its own chat and
        its threads."""
        return [c for c in self.chat_store.list() if not c.get("kind")]

    async def projects(self) -> list[ProjectSummary]:
        out = self.project_store.list(self._plain_chats())
        for summary in out:
            summary["threads"], summary["review"] = self.threads.counts(summary["id"])
        return out

    async def _project_out(self, project_id: str) -> Project:
        """The project as GET /api/projects/{id} shows it, with ``knowledge``, its own chat, its
        threads, and how much it has made and remembers."""
        project = self.project_store.get(project_id, self._plain_chats())
        project["knowledge"] = await self._knowledge(project_id)  # type: ignore[typeddict-item]
        project["chatId"] = self.threads.project_chat_id(project_id)
        project["threads"] = self.threads.project_threads(project_id)  # type: ignore[typeddict-item]
        ids = self.chat_store.ids_in_project(project_id)
        project["artifacts"] = len(await asyncio.to_thread(self.artifact_store.list, ids)) if ids else 0
        project["memoryNotes"] = len(await asyncio.to_thread(self.memory_store.notes, project_id))
        return project

    def _project_name(self, project_id: str) -> Optional[str]:
        """A project's name, or None when it doesn't exist."""
        try:
            return self.project_store.name_of(project_id) if project_id else None
        except (NotFound, UserError):
            return None

    # -- threads -------------------------------------------------------------

    async def _architect_send(self, chat_id: str, text: str, via: str) -> Any:
        """A message the thread runner sends: Architect's own (the task, "go on", a report), or the
        person's answer to a thread's question (``via`` is then "pc" or a device id)."""
        return await self.chat_manager.send(chat_id, text, [], from_pc=via == "pc", via=via)

    def _project_remember(self, project_id: str, subject: str, note: str) -> bool:
        """A thread or the project chat saves a line in the project's memory (in a worker thread).
        True when the line is new."""
        if self.config.get()["settings"].get("memory") is not True:
            raise UserError("Memory is switched off in Settings.", 409)
        if self.memory_store.remember(project_id, subject, note) is None:
            return False
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self._memory_changed, project_id)
        return True

    async def project_chat(self, project_id: str, *, by: str = "pc") -> Chat:
        chat = await self.threads.project_chat(project_id)
        chat["generating"] = self.chat_manager.generating(chat["id"])
        return chats_mod.light_chat(self._with_screen(chat))

    async def start_thread(self, project_id: str, title: str, task: str, *, by: str = "pc") -> Chat:
        return await self.threads.start_thread(project_id, title, task, by=by or "pc")

    async def thread_action(self, chat_id: str, action: str, *, answer: str = "", by: str = "pc") -> Chat:
        if action == "answer" and by != "pc":
            self._owe_notice(chat_id)
        chat = await self.threads.action(chat_id, action, answer=answer, by=by or "pc")
        return chats_mod.light_chat(self._with_screen(self._hide_gone_project(chat)))

    async def _knowledge(self, project_id: str) -> dict:
        """Project.knowledge: how the project's files reach the selected model, worked out as for
        a new chat in this project (the model's own system prompt; web search as new chats get
        it). Token counts are asked of llama.cpp only while the model is loaded and awake.

        * ``tokens`` and ``exact`` always; ``modelId`` and ``modelName`` when a model is selected.
        * ``mode``, ``budget`` and ``canSearch`` when that model's context size is known: now, or
          from the last time it was loaded.
        * ``contextSize`` only while the model is loaded (or asleep): without it the page says
          that a model has to be loaded to see how much of this it can read."""
        mid = self.config.get()["lastModelId"]
        rm = self._router_models.get(mid) if mid else None
        state = _router_state(rm) if rm is not None else "unloaded"
        caps = self.caps.get(mid) if mid and state in ("loaded", "sleeping") else None
        if caps is None and mid and state == "loaded":
            with contextlib.suppress(Exception):
                caps = await asyncio.wait_for(self.caps.current(mid), 5)
        live = caps is not None and caps.n_ctx > 0
        if not live and mid:
            last = self.toolstate.caps(mid)
            caps = llamasrv.ModelCaps.from_dict(last) if isinstance(last, dict) else None
        known = caps is not None and caps.n_ctx > 0
        n_ctx = caps.n_ctx if caps is not None and known else toolkit_mod.ASSUMED_CTX
        can_search = bool(caps is not None and caps.tools)
        settings = self.config.get()["settings"]
        web_on = can_search and settings.get("webSearch") is True and settings.get("webSearchDefault") is True
        prompt = self.config.get()["models"].get(mid, {}).get("systemPrompt", "") if mid else ""
        found, _budget_ctx = await self.toolkit.project_knowledge(
            project_id, model_id=mid, n_ctx=n_ctx, can_search=can_search, web_on=web_on,
            system_prompt=prompt if isinstance(prompt, str) else "",
            count_exact=live and state == "loaded", tags=caps.control_tags if live and caps is not None else ())
        out = found.as_dict()
        if not mid:
            return {"tokens": out["tokens"], "exact": out["exact"]}
        out.update(modelId=mid, modelName=self._model_name(mid), canSearch=can_search)
        if not known:
            for key in ("mode", "budget", "canSearch"):
                out.pop(key, None)
        if live and caps is not None:
            out["contextSize"] = caps.n_ctx
        return out

    async def create_project(self, name: str, description: str = "", instructions: str = "", *,
                             by: str = "pc") -> Project:
        made = await asyncio.to_thread(self.project_store.create, name, description, instructions, by=by or "pc")
        return await self._project_out(made["id"])

    async def get_project(self, project_id: str) -> Project:
        return await self._project_out(project_id)

    async def update_project(self, project_id: str, *, name: Optional[str] = None,
                             description: Optional[str] = None, instructions: Optional[str] = None,
                             starred: Optional[bool] = None, by: str = "pc") -> Project:
        """Change what is given (None: leave it). Instructions record who changed them
        (``instructionsBy``); a change of anything but the star from a device switches screen
        control off for the project's chats."""
        await asyncio.to_thread(self.project_store.update, project_id, name=name, description=description,
                                instructions=instructions, starred=starred, by=by or "pc")
        if name is not None or description is not None or instructions is not None:
            self._device_wrote(self.chat_store.ids_in_project(project_id), by)
        return await self._project_out(project_id)

    async def delete_project(self, project_id: str, *, delete_chats: bool = False, by: str = "pc") -> None:
        """Delete a project. Its chats first (design 5.7), so a crash in between leaves nothing
        that points nowhere: ``delete_chats`` deletes them (a reply being written in one is
        stopped), otherwise they become ordinary chats (a reply being written in one finishes
        with what it has). Then the project's folder with its files."""
        if not self.project_store.exists(project_id):
            raise NotFound(MSG_PROJECT_GONE)
        chat_ids = self.chat_store.ids_in_project(project_id)
        self._device_wrote(chat_ids, by)
        if delete_chats:
            for chat_id in chat_ids:
                with contextlib.suppress(NotFound):
                    await self.delete_chat(chat_id)
        else:
            await self.chat_store.set_project_async(chat_ids, "")
        await asyncio.to_thread(self.project_store.delete, project_id)
        with contextlib.suppress(UserError):
            await asyncio.to_thread(self.memory_store.clear, project_id)  # its memory goes with it
        self.keeper.forget_scope(project_id)
        self.threads.touch()  # (its threads are ordinary chats now, or gone)

    def check_project_upload(self, project_id: str, size: int) -> None:
        self.project_store.check_upload(project_id, size)

    async def add_project_file(self, project_id: str, name: str, data: bytes, *, added_by: str) -> ProjectFile:
        added = await self.project_store.add_file(project_id, name, data, added_by=added_by or "pc")
        self._device_wrote(self.chat_store.ids_in_project(project_id), added_by)
        return added

    async def delete_project_file(self, project_id: str, file_id: str, *, by: str = "pc") -> None:
        await asyncio.to_thread(self.project_store.delete_file, project_id, file_id)
        self._device_wrote(self.chat_store.ids_in_project(project_id), by)

    async def project_file_text(self, project_id: str, file_id: str, offset: int = 0,
                                limit: int = 20_000) -> dict:
        return await asyncio.to_thread(self.project_store.file_text, project_id, file_id, offset, limit)

    def project_file_path(self, project_id: str, file_id: str) -> tuple[Path, str]:
        return self.project_store.file_path(project_id, file_id)

    # ------------------------------------------------------------------
    # replies: what hangs on one (Architect 2.1)
    # ------------------------------------------------------------------

    async def _seal_reply(self, chat: Chat, msg: Message) -> None:
        """Called when a reply has ended, before it is saved: the artifacts in its text are
        kept (``architect.artifacts``) and the reply notes which version each one is."""
        msg.pop("artifacts", None)  # type: ignore[misc]
        text = msg.get("content")
        if self.config.get()["settings"].get("artifacts") is not True or not isinstance(text, str):
            return
        if "artifact" not in text.lower():
            return  # (nearly every reply: no need to leave the event loop)
        refs = await asyncio.to_thread(
            self.artifact_store.seal, chat["id"], msg.get("id") or "", text,
            model_name=msg.get("modelName") or "", ended_well=not msg.get("error"))
        if refs:
            msg["artifacts"] = refs  # type: ignore[typeddict-unknown-key]

    def _reply_started(self, chat_id: str) -> None:
        """A reply starts in some chat (the person's, or a thread's): the memory keeper lets go
        of the model, and a thread's reply makes room for one the person asked for."""
        self.keeper.reply_started(chat_id)
        self.threads.reply_started(chat_id)

    def _reply_done(self, chat_id: str, msg: Message, error: str) -> None:
        """A reply has ended and its last event went out."""
        self.threads.reply_done(chat_id, msg, error)
        self.keeper.reply_done(chat_id, msg, error)

    # -- the memory keeper's view of the PC ------------------------------------

    def _keeper_model(self) -> str:
        """The model the keeper may ask: the selected one while it is loaded and awake."""
        mid = self.config.get()["lastModelId"]
        rm = self._router_models.get(mid) if mid else None
        return mid if rm is not None and _router_state(rm) == "loaded" else ""

    def _keeper_free(self) -> bool:
        """Nothing else needs the model: no reply, no thread at work or in line, no screen run."""
        threads = self.threads.status()
        return not (self.chat_manager.busy() or self.screen.active_chat() or self._diagnosing
                    or threads["working"] or threads["queued"] or self._stopping)

    async def _keeper_complete(self, model_id: str, messages: list[dict], extra: dict) -> str:
        fields = dict(extra)
        with contextlib.suppress(Exception):
            off = await self._effort(model_id, "off")  # (no thinking: the answer is a few lines)
            if off is not None:
                fields.update(off[0])
        result = await self._complete(model_id, messages, lambda _c, _r: None, extra=fields)
        return str(result.get("content") or "")

    # ------------------------------------------------------------------
    # artifacts
    # ------------------------------------------------------------------

    async def artifacts(self, *, chat_id: str = "", project_id: str = "") -> list[dict]:
        chats = {c["id"]: c for c in self.chat_store.list()}
        if chat_id:
            ids: Optional[list[str]] = [chat_id]
        elif project_id:
            if not self.project_store.exists(project_id):
                raise NotFound(MSG_PROJECT_GONE)
            ids = self.chat_store.ids_in_project(project_id)
        else:
            ids = None
        found = await asyncio.to_thread(self.artifact_store.list, ids)
        return [self._artifact_out(item, chats) for item in found]

    def _artifact_out(self, item: dict, chats: Optional[dict] = None) -> dict:
        """A summary with the title and project of the chat it was made in."""
        if chats is None:
            chats = {c["id"]: c for c in self.chat_store.list()}
        chat = chats.get(item["chatId"])
        if chat is not None:
            item["chatTitle"] = chat.get("title") or ""
            if chat.get("projectId") and not self._project_gone(chat["projectId"]):
                item["projectId"] = chat["projectId"]
        return item

    async def get_artifact(self, artifact_id: str) -> dict:
        full = await asyncio.to_thread(self.artifact_store.get, artifact_id)
        out = self._artifact_out(self.artifact_store.summary(artifact_id))
        out["history"] = full["versions"]
        return out

    async def artifact_version(self, artifact_id: str, n: Optional[int] = None) -> tuple[dict, dict]:
        return await asyncio.to_thread(self.artifact_store.version, artifact_id, n)

    async def save_artifact(self, artifact_id: str, content: str, *, by: str = "pc") -> dict:
        await asyncio.to_thread(self.artifact_store.add_version, artifact_id, content, by=by or "pc")
        return await self.get_artifact(artifact_id)

    async def rename_artifact(self, artifact_id: str, title: str) -> dict:
        await asyncio.to_thread(self.artifact_store.rename, artifact_id, title)
        return await self.get_artifact(artifact_id)

    async def delete_artifact(self, artifact_id: str) -> None:
        await asyncio.to_thread(self.artifact_store.delete, artifact_id)

    # ------------------------------------------------------------------
    # memory
    # ------------------------------------------------------------------

    def _memory_scope(self, scope: str) -> str:
        """"app", or the id of a project that exists (NotFound otherwise)."""
        if scope == memory_mod.APP:
            return scope
        if not isinstance(scope, str) or not self.project_store.exists(scope):
            raise NotFound(MSG_PROJECT_GONE)
        return scope

    def _memory_changed(self, scope: str) -> None:
        """Open pages hear that a memory changed (Status.memory.version)."""
        self._memory_rev += 1
        self._emit()

    async def memory(self, scope: str = "app", *, from_pc: bool = False) -> dict:
        scope = self._memory_scope(scope)
        settings = self.config.get()["settings"]
        out: dict[str, Any] = {
            "scope": scope, "enabled": settings.get("memory") is True, "auto": settings.get("memoryAuto") is True,
            "notes": await asyncio.to_thread(self.memory_store.notes, scope),
            "recent": self._memory_recent(scope),
        }
        if from_pc:
            out["folder"] = str(self.memory_store.folder(scope))
        return out

    def _memory_recent(self, scope: str) -> list[dict]:
        return self.keeper.recent(scope)

    async def memory_note(self, scope: str, note: str) -> dict:
        return await asyncio.to_thread(self.memory_store.read, self._memory_scope(scope), note)

    async def save_memory_note(self, scope: str, note: Optional[str], *, name: Optional[str] = None,
                               text: Optional[str] = None) -> dict:
        scope = self._memory_scope(scope)
        saved = await asyncio.to_thread(lambda: self.memory_store.save(scope, note, name=name, text=text))
        self._memory_changed(scope)
        return saved

    async def delete_memory_note(self, scope: str, note: str) -> None:
        scope = self._memory_scope(scope)
        await asyncio.to_thread(self.memory_store.delete, scope, note)
        self._memory_changed(scope)

    async def clear_memory(self, scope: str) -> None:
        scope = self._memory_scope(scope)
        await asyncio.to_thread(self.memory_store.clear, scope)
        self.keeper.forget_scope(scope)
        self._memory_changed(scope)

    async def export_memory(self, scope: str) -> str:
        return await asyncio.to_thread(self.memory_store.export, self._memory_scope(scope))

    async def web_status(self) -> WebStatus:
        return {"enabled": self.config.get()["settings"].get("webSearch") is True,
                "providers": self.toolkit.search.health()}

    async def web_test(self) -> WebStatus:
        providers = await self.toolkit.search.test()
        return {"enabled": self.config.get()["settings"].get("webSearch") is True, "providers": providers,
                "offline": bool(self.toolkit.search.offline())}

    async def stop_screen(self) -> None:
        """Stop a screen run (anyone who may use Architect may stop it). Nothing happens when none
        runs."""
        self.screen.stop("chat")

    async def screen_check(self) -> ScreenCheck:
        """"Check this PC" (design 6.10): a few seconds on the real desktop."""
        return await self.screen.check_pc()  # type: ignore[return-value]

    async def screen_test(self) -> ScreenTest:
        """"Test this model" (design 6.10) with the loaded model: nine questions about a picture,
        nothing is clicked. 409 when no model is loaded, or it can't see or can't use tools."""
        mid = self.config.get()["lastModelId"]
        rm = self._router_models.get(mid) if mid else None
        if not mid or rm is None or _router_state(rm) not in ("loaded", "sleeping"):
            raise UserError(MSG_TEST_NEEDS_MODEL, 409)
        if not self._model_vision(mid):
            raise UserError(MSG_TEST_NEEDS_VISION, 409)
        caps = await self.caps.current(mid)
        if caps is None or not caps.tools:
            raise UserError(MSG_TEST_NEEDS_TOOLS, 409)
        complete = _test_pointer if self.screen_testing else self._complete
        result = await self.screen.pointing_test(complete, mid, self._screen_key(mid))
        return {k: v for k, v in result.items() if k != "scores"}  # type: ignore[return-value]

    def screenshot_path(self, chat_id: str, run_id: str, n: int) -> Path:
        path = self.screen.shot_path(chat_id, run_id, n)
        if path is None:
            raise NotFound(MSG_SHOT_GONE)
        return path

    async def delete_screenshots(self) -> None:
        """"Delete screenshots now": every stored screenshot (the running run's stay)."""
        await asyncio.to_thread(self.screen.purge, everything=True)

    async def diagnose(self) -> dict:
        """"Save a test report" (architect.diagnose): the checks only this PC can answer, written to
        the Desktop. Takes minutes; 409 while a reply is being written, a screen run is active
        or a report is already being made."""
        if self._diagnosing:
            raise UserError("A test report is already being made. Wait for it to finish.", 409)
        if self.chat_manager.busy():
            raise UserError("Architect is writing a reply right now. Wait for it to finish, then try again.", 409)
        if self.screen.active_chat():
            raise UserError(MSG_LOCKED_PC, 409)
        self._diagnosing = True
        try:
            # The Desktop, unless it can't be written to: then Architect's own folder, so minutes of
            # checks are never lost to a refused save at the end.
            spare = self.paths.data_dir / "reports"
            folder = await asyncio.to_thread(diagnose_mod.desktop_folder)
            on_desktop = await asyncio.to_thread(diagnose_mod.can_write, folder)
            today = datetime.date.today()
            path = await asyncio.to_thread(diagnose_mod.report_path, folder if on_desktop else spare, today)
            facts, checks = await self._report_parts(path.with_suffix(""))
            sections = await diagnose_mod.run_checks(checks)
            text = diagnose_mod.render(facts(), sections)
            try:
                await asyncio.to_thread(diagnose_mod.save, text, path)
            except OSError:
                if not on_desktop:
                    raise
                on_desktop = False
                path = await asyncio.to_thread(diagnose_mod.report_path, spare, today)
                await asyncio.to_thread(diagnose_mod.save, text, path)
        finally:
            self._diagnosing = False
        log.info("Test report saved: %s", path.name)
        if on_desktop:
            return {"path": str(path), "message": f"Saved to your Desktop: {path.name}"}
        return {"path": str(path),
                "message": f"Your Desktop couldn't be written to, so the report is in {path.parent}: {path.name}"}

    async def _report_parts(self, pages_dir: Path) -> tuple[Any, list]:
        """The header facts (a function: read after the checks, so the display scaling of "Check
        this PC" is in it) and the checks of the test report."""
        found: dict[str, Any] = {}
        mid = self.config.get()["lastModelId"]
        st = self.status()
        model = st.get("model") or {}
        loaded = bool(mid) and model.get("state") in ("loaded", "sleeping")
        caps = await self.caps.current(mid) if loaded else None

        def facts() -> list[tuple[str, str]]:
            eng = st.get("engine") or {}
            settings = self.config.get()["settings"]
            out = [("Architect", __version__), ("Windows" if sys.platform == "win32" else "System", platform.platform()),
                   ("llama.cpp", " · ".join(x for x in (eng.get("version"), eng.get("backend")) if x) or "not installed"),
                   ("This PC", (st.get("hardware") or {}).get("text") or "not known")]
            if found.get("scaling"):
                out.append(("Display scaling", f"{found['scaling']} %"))
            if loaded:
                out += [("Model", model.get("name") or mid),
                        ("Context size", f"{caps.n_ctx:,} tokens" if caps and caps.n_ctx else "not known"),
                        ("Uses tools", "yes" if caps and caps.tools else "no"),
                        ("Thinks", "yes" if caps and caps.thinking else "no" if caps and caps.thinking is False else "not known"),
                        ("Sees pictures", "yes" if self._model_vision(mid) else "no")]
            else:
                out.append(("Model", "none loaded (the model checks were skipped)"))
            out += [("Web search", "on" if settings.get("webSearch") is True else "off"),
                    ("Screen control", "on" if settings.get("screenControl") is True else "off")]
            return out

        def need_model() -> None:
            if not loaded:
                raise UserError("no model is loaded. Load one, then save the report again.")

        async def pc_check() -> list[str]:
            if sys.platform not in ("win32", "darwin") and not self.screen_testing:
                raise UserError("screen control works on Windows and macOS only.")
            result = await self.screen.check_pc()
            found["scaling"] = result.get("scaling") or 0
            return [result.get("message") or ("Pass" if result.get("ok") else "Fail"),
                    *[f"- {p}" for p in result.get("problems") or []][1:]]

        async def model_test() -> list[str]:
            need_model()
            if sys.platform not in ("win32", "darwin") and not self.screen_testing:
                raise UserError("screen control works on Windows and macOS only.")
            result = await self.screen_test()
            return [str(result.get("message") or ""),
                    f"Hits: {result.get('hits', 0)} of {result.get('total', 0)} · "
                    f"about {round(float(result.get('secondsPerAnswer') or 0))} seconds per answer"]

        async def tool_call() -> list[str]:
            need_model()
            if caps is None or not caps.tools:
                raise UserError("this model can't use tools.")
            off = llamasrv.effort_fields("off", caps)  # (a quick, deterministic answer)
            return await diagnose_mod.tool_call_check(self._complete, mid, off if isinstance(off, dict) else None)

        async def control_tokens() -> list[str]:
            need_model()
            client = self._router_client()
            if client is None:
                raise UserError("llama.cpp isn't running.")

            async def tokenize(text: str, special: bool) -> Optional[list[int]]:
                return await client.tokenize(mid, text, parse_special=special)

            return await diagnose_mod.control_token_check(tokenize, caps.control_tags if caps else ())

        async def search() -> list[str]:
            entries = await self.toolkit.search.probe(pages_dir)
            return diagnose_mod.search_lines(entries)

        checks = [("Check this PC (screen control)", pc_check), ("Test this model (screen control)", model_test),
                  ("Tool call", tool_call), ("Control tokens", control_tokens), ("Web search", search)]
        return facts, checks

    def locked_reason(self, *, from_pc: bool) -> str:
        """Empty normally; while Architect controls the screen, the sentence a caller gets with 423
        (schema.MSG_LOCKED_PC or MSG_LOCKED_DEVICE)."""
        if not self.screen.locked():
            return ""
        return MSG_LOCKED_PC if from_pc else MSG_LOCKED_DEVICE

    async def confirm_native(self, what: str) -> bool:
        """The question on the PC itself before a guarded action (schema.NATIVE_CONFIRMATIONS),
        while screen control is switched on in Settings: True only for Yes. True at once while
        it is off. No, no answer in 60 seconds, or another question already open: False."""
        if self.config.get()["settings"].get("screenControl") is not True:
            return True
        question = CONFIRM_QUESTIONS.get(what, "Go ahead?")
        try:
            return await self._ask_native(CONFIRM_TITLE, f"{question}\n\n{CONFIRM_WHY}")
        except UserError:  # another question is open
            return False

    async def _ask_native(self, title: str, message: str) -> bool:
        """A native Yes/No question on the PC (winsys.ask_yes_no, in a thread of its own). Raises
        UserError 409 while another one is open. ARCHITECT_TEST_SCREEN=fake answers Yes."""
        if self.screen_testing:
            return True
        from architect import winsys

        return await asyncio.to_thread(winsys.ask_yes_no, title, message)

    # ------------------------------------------------------------------
    # settings
    # ------------------------------------------------------------------

    SETTINGS_REVISIONS_KEPT = 50

    def settings(self) -> Settings:
        """The settings plus "revision", which a client sends back with a whole Settings object so
        that only the fields it changed are applied (see update_settings).

        If config.json couldn't be read at startup, it is read again first: once it can be, its
        settings (with a new revision) are shown instead of the stand-in defaults, and a page that
        loaded the defaults has only the fields it changed applied. The gateway's checks for
        paired devices start here too, so they compare against the real settings."""
        self.config.refresh()
        return {**self.config.get()["settings"], "revision": self._settings_revision()}  # type: ignore[typeddict-item]

    def _settings_revision(self) -> int:
        """The revision of the current settings, a new one whenever they changed (from any page,
        the tray icon or Architect itself)."""
        current = self.config.get()["settings"]
        if self._settings_snaps.get(self._settings_rev) != current:
            self._settings_rev = max(self._settings_rev + 1, int(time.time() * 1000))
            self._settings_snaps[self._settings_rev] = copy.deepcopy(current)
            while len(self._settings_snaps) > self.SETTINGS_REVISIONS_KEPT:
                self._settings_snaps.popitem(last=False)
        return self._settings_rev

    async def update_settings(self, settings: Settings) -> Settings:
        if not isinstance(settings, dict):
            raise UserError("Settings must be an object.")
        if not self.config.refresh():
            # Architect is running on stand-in defaults: a change made now would be made against them,
            # and lost (or written over the user's real settings) once the file can be read.
            raise UserError(MSG_SETTINGS_UNREADABLE, 503)
        old = copy.deepcopy(self.config.get()["settings"])
        incoming = {k: v for k, v in settings.items() if k in _SETTINGS_KEYS}
        rev = settings.get("revision")
        if rev is not None:
            current_rev = self._settings_revision()
            if rev != current_rev:
                base = self._settings_snaps.get(rev) if isinstance(rev, int) and not isinstance(rev, bool) else None
                if base is None:
                    raise UserError(MSG_SETTINGS_STALE, 409)
                # The page loaded older settings: apply only what it changed, so it doesn't undo
                # changes made meanwhile somewhere else.
                incoming = {k: v for k, v in incoming.items() if k not in base or v != base[k]}
        incoming = await self._check_settings(incoming, old)
        new = self.config.update(lambda c: c["settings"].update(incoming))["settings"]

        if new["startAtLogin"] != old["startAtLogin"]:
            self._apply_start_at_login(new["startAtLogin"])
        if new["remoteMode"] != old["remoteMode"]:
            await self._apply_remote(new["remoteMode"])
        if new["modelFolders"] != old["modelFolders"]:
            self._spawn(self._rescan(force_reload=True))
        if old.get("screenControl") is True and new.get("screenControl") is not True:
            self.screen.switched_off()  # a run stops and every chat is switched off
            self._armed_seen.clear()
        if new.get("screenKeepDays") != old.get("screenKeepDays"):
            self._spawn(asyncio.to_thread(self.screen.purge))
        if any(new.get(k) != old.get(k) for k in ("voice", "voiceQuality", "voiceLanguage", "voiceDevice")):
            self.voice.settings_changed()
        if any(new.get(k) != old.get(k) for k in ("talk", "speakVoice", "speakSpeed")):
            self.speech.settings_changed()
        if any(new.get(k) != old.get(k) for k in ("lendMachine", "machineName", "lendMemory")):
            await self.cluster.apply_settings()
            for link in self.cluster.links.values():
                link.poke()  # (the other machines learn the new name with the next question)
        if (new["idleUnloadMinutes"] != old["idleUnloadMinutes"]
                or (new["engineBackend"] == "custom") != (old["engineBackend"] == "custom")
                or new.get("enginePath") != old.get("enginePath")):
            self._refresh_engine_status()
            if self._server_path():
                self._spawn(self._restart_server(load_last=True))
        self._emit()
        return self.settings()

    async def _check_settings(self, incoming: dict[str, Any], old: dict[str, Any]) -> dict[str, Any]:
        """Validate the fields of a settings change, raising UserError (400) for a wrong one
        instead of quietly putting the default back. Returns the cleaned fields."""
        defaults = default_settings()
        out: dict[str, Any] = {}
        for key, v in incoming.items():
            default = defaults[key]
            if key == "screenConfirm":
                if v != "each":
                    raise UserError(MSG_SCREEN_CONFIRM)
            elif key == "screenControl":
                if not isinstance(v, bool):
                    raise UserError(f"{_SETTING_LABELS[key]} must be on or off (true or false).")
                if v and not old.get(key) and not await self._screen_yes():
                    raise UserError(MSG_SCREEN_STAYS_OFF, 403)
            elif key in INT_RANGES:
                lo, hi = INT_RANGES[key]
                if (isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                        or v != int(v) or not lo <= v <= hi):
                    raise UserError(f"{_SETTING_LABELS[key]} must be a whole number from {lo} to {hi}.")
                v = int(v)
            elif key == "screenKeepDays":
                if isinstance(v, bool) or not isinstance(v, (int, float)) or v not in SCREEN_KEEP_DAYS:
                    raise UserError(MSG_SCREEN_KEEP_DAYS)
                v = int(v)
            elif key == "searxngUrl":
                v = clean_searxng_url(v)
                if v is None:
                    raise UserError(MSG_SEARXNG_URL)
            elif key in CHOICES:
                if v not in CHOICES[key]:
                    raise UserError(f"{_SETTING_LABELS.get(key, key)} must be one of: "
                                    f"{', '.join(CHOICES[key])}.")
            elif isinstance(default, bool):
                if not isinstance(v, bool):
                    raise UserError(f"{_SETTING_LABELS.get(key, key)} must be on or off (true or false).")
            elif key == "idleUnloadMinutes":
                if (isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                        or v != int(v) or not 0 <= v <= MAX_IDLE_UNLOAD_MINUTES):
                    raise UserError(f"Unload after idle must be a whole number of minutes from 0 (never) to "
                                    f"{MAX_IDLE_UNLOAD_MINUTES} (a week).")
                v = int(v)
            elif key == "modelFolders":
                if not isinstance(v, list) or not all(isinstance(f, str) for f in v):
                    raise UserError("Model folders must be a list of folder paths.")
                # Variables like %USERPROFILE% are filled in once, in a folder being added (only the PC
                # can add folders, see gateway); folders already in the list are kept as they are.
                stored = set(old.get("modelFolders") or [])
                folders: list[str] = []
                for f in v:
                    f = models_mod.clean_folder(f)
                    f = f if f in stored else models_mod.expand_folder(f)
                    if f and f not in folders:
                        folders.append(f)
                v = folders[:20]
            elif key == "userName":
                if not isinstance(v, str):
                    raise UserError("Your name must be text.")
                v = v[:40]
            elif key == "machineName":
                if not isinstance(v, str):
                    raise UserError("This machine's name must be text.")
                v = cluster_mod.clean_name(v)
            elif key == "councilModels":
                try:
                    v = council_mod.check_members(v)
                except ValueError as e:
                    raise UserError(str(e)) from None
            elif key == "enginePath":
                if not isinstance(v, str):
                    raise UserError("The llama.cpp program path must be text.")
                v = models_mod.clean_folder(v)
                if v and v != old.get("enginePath") and not await asyncio.to_thread(os.path.isfile, v):
                    raise UserError("That llama-server file doesn't exist.")
            elif type(v) is not type(default):
                raise UserError(f"{_SETTING_LABELS.get(key, key)} has the wrong type.")
            out[key] = v
        return out

    async def _screen_yes(self) -> bool:
        """Switching screen control on (design 1.4): "Check this PC" must have passed (409), and
        the person at the PC must say Yes to the native question (409 while another question
        is open)."""
        if not self.screen.pc_checked():
            raise UserError(MSG_CHECK_PC_FIRST, 409)
        return await self._ask_native(SCREEN_QUESTION_TITLE, SCREEN_QUESTION)

    def _sync_start_at_login(self) -> None:
        """Show the real "start with Windows" state (the user can also switch it
        off in Task Manager → Startup apps, which Architect must respect). When it is on but
        starts another copy of Architect (e.g. one that was moved or deleted), it is pointed
        at the command this copy registers. On a Mac: the LaunchAgent, which the person can
        also remove in System Settings → General → Login Items."""
        if sys.platform in ("win32", "darwin"):
            from architect import winsys
            try:
                if winsys.is_frozen():
                    real = winsys.refresh_start_at_login(winsys.app_command(autostart=True))
                    if real != self.config.get()["settings"]["startAtLogin"]:
                        self.config.update(lambda c: c["settings"].__setitem__("startAtLogin", real))
            except Exception:  # noqa: BLE001
                log.debug("could not read the start-with-Windows state", exc_info=True)
        if self.tray:
            self.tray.set_start_at_login(bool(self.config.get()["settings"]["startAtLogin"]))

    def _apply_start_at_login(self, enabled: bool) -> None:
        if sys.platform not in ("win32", "darwin"):
            return
        from architect import winsys
        try:
            winsys.set_start_at_login(enabled, winsys.app_command(autostart=True))
        except (OSError, UserError):
            log.exception("could not change start-at-login")
        if self.tray:
            self.tray.set_start_at_login(enabled)

    # ------------------------------------------------------------------
    # remote access
    # ------------------------------------------------------------------

    # How often remote access is checked again: often while it is turning on or has a problem,
    # rarely while it works (Tailscale can log out, the PC's address can change).
    REMOTE_CHECK_SECONDS = 15.0
    REMOTE_ON_CHECK_SECONDS = 300.0

    async def remote_status(self) -> RemoteStatus:
        st = await self.remote.status()
        self._set_remote_status(st)
        return dict(self._remote_status)  # type: ignore[return-value]

    def _set_remote_status(self, st: RemoteStatus) -> None:
        """Keep a fresh remote-access status and tell the windows and the tray when it changed."""
        if self._remote_applying:
            return  # _apply_remote reports the outcome itself
        st = dict(st)  # type: ignore[assignment]
        if self._remote_listen_error and st.get("mode") == "lan" and st.get("state") == "on":
            st = {"mode": "lan", "state": "error", "message": self._remote_listen_error}  # type: ignore[assignment]
        if st != self._remote_status:
            self._remote_status = st
            self._emit()

    async def _remote_watch_loop(self) -> None:
        while True:
            state = self._remote_status.get("state")
            await asyncio.sleep(self.REMOTE_ON_CHECK_SECONDS if state in ("on", "off")
                                else self.REMOTE_CHECK_SECONDS)
            if self.remote.mode == "off" or self._remote_applying:
                continue
            try:
                await self.remote_status()
            except Exception:  # noqa: BLE001
                log.info("checking remote access failed", exc_info=True)

    async def set_remote_mode(self, mode: str) -> RemoteStatus:
        if mode not in ("off", "tailscale", "lan"):
            raise UserError("Remote access must be off, tailscale or lan.")
        self.config.update(lambda c: c["settings"].__setitem__("remoteMode", mode))
        return await self._apply_remote(mode)

    async def resolve_remote(self, how: str, target: str = "") -> RemoteStatus:
        """Settle "something else is already shared on the Tailscale address" the way the
        person at the PC chose: "replace" (remove the share named by ``target``, put Architect
        there) or "keep-both" (Architect gets its own port). Turns Tailscale mode on."""
        if how not in remote_mod.RESOLVES:
            raise UserError(remote_mod.MSG_RESOLVE)
        self.config.update(lambda c: c["settings"].__setitem__("remoteMode", "tailscale"))
        return await self._apply_remote("tailscale", resolve=(how, target))

    async def _apply_remote(self, mode: str, quiet: bool = False,
                            resolve: Optional[tuple[str, str]] = None) -> RemoteStatus:
        self._remote_applying += 1
        failure: Optional[UserError] = None
        try:
            if not (quiet and mode == "off"):
                self._remote_status = {"mode": mode, "state": "starting"}  # type: ignore[typeddict-item]
                self._emit()
            try:
                st = await (self.remote.resolve(*resolve) if resolve else self.remote.apply(mode))
            except Exception as e:  # noqa: BLE001
                if resolve is not None and isinstance(e, UserError):
                    # Tailscale refused to remove the other share: say so, the choice is still open.
                    failure = e
                    st = await self.remote.status()
                else:
                    log.exception("remote access change failed")
                    st = {"mode": mode, "state": "error",
                          "message": "Architect couldn't change remote access. Details are in Settings → Logs."}
            self._remote_status = st
            self._remote_listen_error = ""
            if self.gateway:
                try:
                    await self.gateway.set_extra_hosts(self.remote.bind_addrs())
                except (OSError, ValueError):
                    log.exception("could not listen on the home network")
                    self._remote_listen_error = (
                        f"Architect couldn't listen on your home network. Another program may be using port "
                        f"{self.config.get()['port']}, or Windows blocked it. Details are in Settings → Logs.")
                    self._remote_status = {"mode": mode, "state": "error", "message": self._remote_listen_error}
        finally:
            self._remote_applying -= 1
        self._emit()
        if failure is not None:
            raise failure
        return dict(self._remote_status)  # type: ignore[return-value]

    async def remote_urls(self) -> list[str]:
        try:
            urls = await self.remote.urls()
        except Exception:  # noqa: BLE001
            return [self.gateway.local_url().rstrip("/")] if self.gateway else []
        try:
            self._set_remote_status(await self.remote.status())  # (urls() just checked it)
        except Exception:  # noqa: BLE001
            log.debug("remote status after urls failed", exc_info=True)
        return urls

    # ------------------------------------------------------------------
    # misc
    # ------------------------------------------------------------------

    def logs(self, source: str, tail: int) -> str:
        tail = max(1, min(int(tail or 500), 5000))
        if source == "server":
            return self.server_log.tail(tail)
        if source == "voice":
            return self.voice_log.tail(tail)
        return self.app_log.tail(tail)


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------


def _brief(message: str) -> str:
    """A llama.cpp status message without the raw log lines the supervisor appends to it (people
    see those in Settings → Logs, not in a status line or a chat)."""
    if not message:
        return ""
    head, sep, _ = message.partition(_LOG_TAIL_MARK)
    head = head.strip()
    if sep:
        head += " Details are in Settings → Logs."
    return head


def _is_download_id(mid: str) -> bool:
    """A model llama.cpp downloaded ("user/repo:QUANT"), as opposed to a model found in a folder
    (whose ids never contain "/"). llama.cpp may list either kind as a "preset" model."""
    return isinstance(mid, str) and "/" in mid


_SAMPLING_KEYS = ("temperature", "topP", "topK", "minP", "presencePenalty")


def _cache_load_args(s: ModelSettings, backend: str, has_gpu: bool, auto_ctx: int) -> dict[str, str]:
    """The settings of a downloaded model that llama.cpp needs when it loads the model: a context
    size the user chose, GPU layers, thinking and "vision off". An "Auto" context comes from the
    [*] section and sampling settings are sent with each request, so a model with only those
    gets no section of its own."""
    load = {k: v for k, v in (s or {}).items() if k not in _SAMPLING_KEYS}
    args = llamasrv.build_args(load, backend, 0, has_gpu, auto_ctx)  # type: ignore[arg-type]
    auto = llamasrv.build_args({}, backend, 0, has_gpu, auto_ctx)
    ctx_only = llamasrv.build_args({"contextSize": load.get("contextSize")},  # type: ignore[typeddict-item]
                                   backend, 0, has_gpu, auto_ctx)
    if ctx_only == auto:
        for key in auto:
            args.pop(key, None)
    return args


def _router_state(rm: llamasrv.RouterModel) -> str:
    if rm.status in ("loaded", "loading", "sleeping", "downloading"):
        return rm.status
    if rm.failed:
        return "failed"
    return "unloaded"


def _file_size(path: str) -> int:
    try:
        return os.path.getsize(path) if path else 0
    except OSError:
        return 0


def _tag_num(tag: str) -> int:
    try:
        return int(tag.lstrip("bB"))
    except ValueError:
        return 0


def _valid_hf_id(mid: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9][\w.-]*/[\w.-]+(:[\w.-]+)?", mid)) and len(mid) <= 200


def _clean_model_settings(s: dict) -> ModelSettings:
    out: dict[str, Any] = {}
    for k, v in s.items():
        if k not in _MODEL_SETTINGS_KEYS or v is None or v == "":
            continue
        if k == "contextSize":
            v = int(v)
            if v < -1 or v > 4_194_304:
                raise UserError("Context size is out of range.")
        elif k == "gpuLayers":
            if isinstance(v, bool) or not isinstance(v, (str, int)):
                raise UserError('GPU layers must be "auto", "all" or a number.')
            v = str(v).strip().lower()
            if v not in ("auto", "all") and not (v.isascii() and v.isdigit()):
                raise UserError('GPU layers must be "auto", "all" or a number.')
            if v not in ("auto", "all"):
                if len(v) > 9 or int(v) > llamasrv.MAX_GPU_LAYERS:
                    raise UserError(f"GPU layers must be {llamasrv.MAX_GPU_LAYERS} or less. "
                                    'Choose "all" to put the whole model on the GPU.')
                v = str(int(v))
        elif k == "thinking":
            v = str(v).lower()
            if v not in ("auto", "on", "off"):
                raise UserError('Thinking must be "auto", "on" or "off".')
        elif k in ("temperature", "topP", "minP", "presencePenalty"):
            v = float(v)
            if not (-2.0 <= v <= 5.0):
                raise UserError(f"{k} is out of range.")
        elif k == "topK":
            v = int(v)
            if not (0 <= v <= 1000):
                raise UserError("Top-K is out of range.")
        elif k == "vision":
            v = bool(v)
        elif k == "systemPrompt":
            v = str(v)[:20000]
        elif k == "placement":
            v = str(v).lower()
            if v not in PLACEMENTS:
                raise UserError('Where the model runs must be "auto", "local" or "pool".')
            if v == "auto":
                continue  # (the default)
        out[k] = v
    return out  # type: ignore[return-value]
