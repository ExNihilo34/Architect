"""In-memory fakes shared by the test suite.

* ``FakeBackend``: a complete ``architect.schema.Backend`` with fake models (one
  of them loading), chats with a streaming fake generation (asyncio), settings
  (with revisions, as architect.app keeps them), engine and remote state, and the
  toolkit of Architect 2.0: projects with files, web search status, and screen
  control as far as the gateway sees it. Devices are handled by the gateway
  itself.
* ``create_echo_app()``: a tiny aiohttp app that stands in for llama-server.
  It echoes every request as JSON and streams ``/v1/chat/completions`` when
  asked to; point ``FakeBackend.upstream_value`` at it.

Hooks for tests: ``backend.failures[name] = exc`` makes that method raise;
``backend.calls`` records every call (``called(name)``: the positional
arguments; ``said(name)``: the keyword arguments, such as ``from_pc``, ``by``,
``via`` and ``force``); ``backend.hold_generation()`` /
``backend.release_generation()`` pause and resume the fake reply.

Hooks of the toolkit: ``features`` (Status.features); ``screen`` (Status.screen);
``locked = True`` is a running screen run (``locked_reason`` then gives the two
sentences of HTTP 423); ``native_answer`` is what the person at the PC answers
to ``confirm_native``; ``files_dir`` and ``shots_dir`` are where project files
and screenshots are (a temporary folder is made when a file is added and none
was given); ``upload_room`` is how many bytes ``check_project_upload`` lets in.
"""

from __future__ import annotations

import asyncio
import copy
import json
import shutil
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from collections.abc import AsyncIterator

from aiohttp import web

from architect import chats as chats_mod
from architect.config import default_settings, normalize
from architect.schema import (
    FEATURES, MAX_PROJECT_FILES, MAX_PROJECTS, MSG_FILE_GONE, MSG_LOCKED_DEVICE, MSG_LOCKED_PC, MSG_PROJECT_GONE,
    MSG_SCREEN_SETTING_OFF, MSG_SETTINGS_STALE, MSG_WEB_OFF_IN_CHAT, NotFound, UserError,
)

FAKE_REPLY = "Hello from the **fake** model. It streams word by word."
# What the fake voice typing "hears": three words per second of loud audio, in this order.
FAKE_DICTATION = ("Remind me to water the plants tomorrow morning and then call the bakery about the cake for "
                  "Saturday because the party starts at noon and everyone is bringing something to share")


def _loud_seconds(pcm: bytes) -> float:
    """Seconds of 16-bit audio louder than a whisper (frames of 30 ms)."""
    import array
    import math
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    if sys.byteorder != "little":
        a.byteswap()
    loud = 0
    for i in range(0, len(a) - 479, 480):
        chunk = a[i:i + 480]
        if math.sqrt(sum(x * x for x in chunk) / 480) > 300:
            loud += 1
    return loud * 0.03
CURRENT_MODEL = "gemma-3-4b-it-Q4_K_M"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _models() -> list[dict[str, Any]]:
    return [
        {"id": CURRENT_MODEL, "name": "Gemma 3 4B", "quant": "Q4_K_M", "params": "4B", "arch": "gemma3",
         "sizeBytes": 2_500_000_000, "contextMax": 131072, "vision": True, "source": "folder",
         "path": "C:/Models/gemma-3-4b-it-Q4_K_M.gguf", "state": "loaded", "progress": 1.0, "current": True,
         "settings": {}, "fit": "gpu", "fitText": "Fits your GPU", "usable": True, "problem": "", "thinking": False},
        {"id": "qwen3-8b-Q4_K_M", "name": "Qwen3 8B", "quant": "Q4_K_M", "params": "8B", "arch": "qwen3",
         "sizeBytes": 5_000_000_000, "contextMax": 40960, "vision": False, "source": "folder",
         "path": "C:/Models/qwen3-8b-Q4_K_M.gguf", "state": "loading", "progress": 0.4, "current": False,
         "settings": {"thinking": "on"}, "fit": "gpu", "fitText": "Fits your GPU", "usable": True,
         "problem": "", "thinking": True},
        {"id": "unsloth/Apertus-8B-GGUF:Q4_K_M", "name": "Apertus 8B", "quant": "Q4_K_M", "params": "8B",
         "arch": "apertus", "sizeBytes": 5_100_000_000, "contextMax": 65536, "vision": False,
         "source": "cache", "path": "", "state": "unloaded", "progress": 0.0, "current": False, "settings": {},
         "fit": "partial", "fitText": "Runs, partly on CPU", "usable": True, "problem": ""},
    ]


class FakeSubscription:
    """Backend.subscribe() result: async-iterate to get Status dicts."""

    def __init__(self, backend: FakeBackend):
        self._backend = backend
        self._queue: asyncio.Queue[Optional[dict]] = asyncio.Queue(maxsize=64)
        self.closed = False

    def push(self, status: dict) -> None:
        if self.closed:
            return
        if self._queue.full():  # keep only the newest statuses
            self._queue.get_nowait()
        self._queue.put_nowait(status)

    def __aiter__(self) -> FakeSubscription:
        return self

    async def __anext__(self) -> dict:
        if self.closed:
            raise StopAsyncIteration
        item = await self._queue.get()
        if item is None or self.closed:
            raise StopAsyncIteration
        return item

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._backend.subscriptions.discard(self)
        try:
            self._queue.put_nowait(None)
        except asyncio.QueueFull:
            pass


def _given(**kwargs: Any) -> dict[str, Any]:
    """The keyword arguments that were given (not None), for the recorded calls: a test that
    doesn't use a newer argument sees the same record as before it existed."""
    return {k: v for k, v in kwargs.items() if v is not None}


def _set_effort(chat: dict[str, Any], effort: Optional[str]) -> None:
    """Chat.effort as the PC keeps it: "auto" is not stored; None leaves it as it is."""
    if effort is None:
        return
    if effort == "auto":
        chat.pop("effort", None)
    else:
        chat["effort"] = effort


class FakeBackend:
    """A complete in-memory implementation of architect.schema.Backend."""

    def __init__(self, *, upstream: Optional[tuple[str, str]] = None, remote_urls: Optional[list[str]] = None,
                 settings: Optional[dict[str, Any]] = None, word_delay: float = 0.005):
        self.upstream_value = upstream
        self.remote_urls_value: list[str] = list(remote_urls or ["http://127.0.0.1:8686"])
        cfg = normalize({"settings": {**default_settings(), "modelFolders": ["/tmp/models"], **(settings or {})}})
        self._settings: dict[str, Any] = cfg["settings"]
        # Settings revisions, as architect.app keeps them (tests may change _settings directly).
        self._settings_rev = 1000
        self._settings_snaps: dict[int, dict[str, Any]] = {1000: copy.deepcopy(self._settings)}
        self._models = _models()
        self._downloads: list[dict[str, Any]] = []
        self._remote: dict[str, Any] = {"mode": "off", "state": "off", "url": "", "message": "Remote access is off."}
        self._engine_state = "ready"
        self._chats: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._chat_subs: dict[str, set[asyncio.Queue]] = {}
        self._gate: Optional[asyncio.Event] = None
        self.subscriptions: set[FakeSubscription] = set()
        self.calls: list[tuple[str, tuple]] = []
        self.failures: dict[str, BaseException] = {}
        self.reply = FAKE_REPLY
        self.word_delay = word_delay
        self.quit_called = False
        self.logs_text = {"server": "llama-server started\nmodel loaded\n", "app": "Architect started\n"}
        self.call_kwargs: list[tuple[str, dict[str, Any]]] = []
        # The toolkit (see the module docstring for the hooks)
        self.features: list[str] = list(FEATURES)
        self.screen: dict[str, Any] = {
            "enabled": False, "available": "", "checked": False, "model": "", "active": False, "chatId": "",
            "action": 0, "maxActions": 15, "state": "", "phase": "", "seconds": 0, "ask": ""}
        self.locked = False
        self.native_answer = True
        self.armed: set[str] = set()  # chats with screen control switched on (never stored)
        self._projects: dict[str, dict[str, Any]] = {}
        self._files: dict[str, dict[str, dict[str, Any]]] = {}  # project id -> file id -> ProjectFile
        self._file_texts: dict[str, str] = {}  # file id -> the text "read" from it
        self.files_dir: Optional[Path] = None
        self.shots_dir: Optional[Path] = None
        self._scratch_dir: Optional[Path] = None
        self._artifact_store: Any = None
        self._memory_store: Any = None
        self.memory_recent: dict[str, list[dict[str, Any]]] = {}  # scope -> Memory.recent
        self._temp_dir: Optional[str] = None
        self.upload_room = 2 * 1024**3
        # Voice typing (Architect 2.2): Status.voice, and the dictations (id -> {owner, seconds, seq}).
        self.voice: dict[str, Any] = {"enabled": True, "state": "ready", "quality": "best", "model": "Best",
                                      "device": "gpu", "language": "auto", "running": False, "sessions": 0}
        self.dictations: dict[str, dict[str, Any]] = {}
        self.install_seconds = 0.6  # how long the fake download of voice typing takes
        # Voice conversations (Architect 2.2): Status.speech, and what Architect was asked to say.
        from architect import speech as _speech

        self.speech: dict[str, Any] = {
            "state": "ready", "running": False, "languages": ["en", "zh"],
            "voices": [{"id": v.id, "name": v.name, "description": v.description, "accent": v.accent,
                        "gender": v.gender} for v in _speech.SPEAK_VOICES]}
        self.spoken: list[dict[str, Any]] = []  # {"text", "voice", "language", "speed"} per /api/speech
        self.speak_seconds_per_word = 0.12
        # Machines (Architect 0.2, architect.cluster): what Settings → Machines shows.
        self.machine_code = "123456"  # the pairing code the fake "other machine" shows
        self.machines_view: dict[str, Any] = {
            "this": {"id": "a" * 32, "name": "Mock PC", "os": "windows",
                     "memory": {"bytes": 8 << 30, "kind": "gpu", "label": "Mock GPU", "ramBytes": 32 << 30},
                     "lendingError": "", "usedBy": [], "port": 8688, "addresses": ["192.168.1.10"],
                     "cacheBytes": 3 << 30, "canLendMemory": True, "lendMemory": False, "ramBytes": 32 << 30},
            "machines": [], "users": [], "found": [], "tag": "b12939", "models": [],
            "pairing": {"open": False}}
        self.web_providers: list[dict[str, Any]] = [
            {"id": "duckduckgo", "name": "DuckDuckGo", "state": "ok", "message": "DuckDuckGo: working", "until": ""},
            {"id": "mojeek", "name": "Mojeek", "state": "unknown", "message": "Mojeek: not tried yet", "until": ""}]

    # -- helpers -----------------------------------------------------------

    def _call(self, _name: str, /, *args: Any, **kwargs: Any) -> None:
        self.calls.append((_name, args))
        self.call_kwargs.append((_name, kwargs))
        exc = self.failures.get(_name)
        if exc is not None:
            raise exc

    def called(self, name: str) -> list[tuple]:
        return [args for n, args in self.calls if n == name]

    def said(self, name: str) -> list[dict[str, Any]]:
        """The keyword arguments of every call of that method."""
        return [kwargs for n, kwargs in self.call_kwargs if n == name]

    def _current(self) -> Optional[dict[str, Any]]:
        return next((m for m in self._models if m.get("current")), None)

    def publish(self) -> None:
        """Push the current status to every subscriber."""
        st = self.status_snapshot()
        for sub in list(self.subscriptions):
            sub.push(copy.deepcopy(st))

    def set_model_state(self, state: str, progress: float = 1.0) -> None:
        cur = self._current()
        if cur is not None:
            cur["state"], cur["progress"] = state, progress
        self.publish()

    def hold_generation(self) -> None:
        """Pause fake replies before their first word until release_generation()."""
        self._gate = asyncio.Event()

    def release_generation(self) -> None:
        if self._gate is not None:
            self._gate.set()

    # -- status ------------------------------------------------------------

    def status_snapshot(self) -> dict[str, Any]:
        cur = self._current() or {}
        return {
            "app": {"name": "Architect", "version": "1.0.0", "os": sys.platform},
            "engine": {"state": self._engine_state, "version": "b12939", "backend": "cpu", "path": "/fake/llama-server"},
            "server": {"state": "running" if self.upstream_value else "stopped", "message": ""},
            "model": {"id": cur.get("id", ""), "name": cur.get("name", ""), "state": cur.get("state", "unloaded"),
                      "progress": cur.get("progress", 0.0), "vision": bool(cur.get("vision"))},
            "downloads": copy.deepcopy(self._downloads),
            "remote": copy.deepcopy(self._remote),
            "hardware": {"text": "Mock CPU · 16 GB RAM"},
            "firstRun": False,
            "features": list(self.features),
            "screen": {**copy.deepcopy(self.screen), "enabled": bool(self._settings.get("screenControl")),
                       "active": self.locked or bool(self.screen.get("active"))},
            "voice": {**copy.deepcopy(self.voice), "enabled": self._settings.get("voice") is not False,
                      "sessions": len(self.dictations)},
            "machines": self._machines_summary(),
            "speech": {**copy.deepcopy(self.speech), "enabled": self._settings.get("talk") is not False,
                       "voice": self._settings.get("speakVoice") or "af_heart",
                       "speed": self._settings.get("speakSpeed") or "unhurried"},
        }

    def status(self) -> dict[str, Any]:
        self._call("status")
        return self.status_snapshot()

    def subscribe(self) -> FakeSubscription:
        self._call("subscribe")
        sub = FakeSubscription(self)
        self.subscriptions.add(sub)
        return sub

    async def hardware(self) -> dict[str, Any]:
        self._call("hardware")
        return {"os": sys.platform, "cpu": "Mock CPU", "cores": 8, "threads": 16, "ramBytes": 16 << 30,
                "ramFreeBytes": 8 << 30, "gpus": [], "recommendedBackend": "cpu", "detectedAt": _now()}

    # -- models ------------------------------------------------------------

    async def models(self) -> list[dict[str, Any]]:
        self._call("models")
        return copy.deepcopy(self._models)

    def _model(self, model_id: str) -> dict[str, Any]:
        for m in self._models:
            if m["id"] == model_id:
                return m
        raise NotFound("That model isn't installed.")

    async def select_model(self, model_id: str) -> None:
        self._call("select_model", model_id)
        target = self._model(model_id)
        for m in self._models:
            m["current"] = m is target
            if m is not target and m["state"] == "loaded":
                m["state"] = "unloaded"
        target["state"], target["progress"] = "loading", 0.0
        self.publish()

    async def unload_model(self) -> None:
        self._call("unload_model")
        cur = self._current()
        if cur is not None:
            cur["state"], cur["progress"] = "unloaded", 0.0
        self.publish()

    async def set_model_settings(self, model_id: str, settings: dict[str, Any]) -> dict[str, Any]:
        self._call("set_model_settings", model_id, settings)
        m = self._model(model_id)
        m["settings"] = dict(settings)
        return copy.deepcopy(m)

    async def rescan_models(self) -> None:
        self._call("rescan_models")

    async def find_models(self) -> dict[str, Any]:
        self._call("find_models")
        return {"folders": [{"path": "/home/me/AI", "name": "AI", "app": "", "models": 2,
                             "sizeBytes": 6_000_000_000, "names": ["Gemma 3 4B", "Qwen 3 8B"]}],
                "complete": True, "ollama": False}

    async def cancel_find_models(self) -> None:
        self._call("cancel_find_models")

    async def list_folder(self, path: str) -> dict[str, Any]:
        self._call("list_folder", path)
        return {"path": path, "name": path.rsplit("/", 1)[-1], "parent": None if not path else "",
                "folders": [{"name": "Models", "path": (path or "/home/me") + "/Models", "models": 2}],
                "models": 0, "truncated": False, "usable": bool(path), "error": ""}

    async def catalog(self) -> list[dict[str, Any]]:
        self._call("catalog")
        return [{"id": "ggml-org/gemma-3-4b-it-GGUF:Q4_K_M", "name": "Gemma 3 4B", "description": "Fast.",
                 "sizeBytes": 2_500_000_000, "params": "4B", "tags": ["fast", "vision"], "defaults": {},
                 "fit": "gpu", "fitText": "Runs great on your GPU",
                 "installed": any(m["id"] == "ggml-org/gemma-3-4b-it-GGUF:Q4_K_M" for m in self._models)}]

    async def download_model(self, model_id: str) -> None:
        self._call("download_model", model_id)
        self._downloads.append({"id": model_id, "name": model_id, "done": 0, "total": 1000, "state": "downloading"})
        self.publish()

    async def cancel_download(self, model_id: str) -> None:
        self._call("cancel_download", model_id)
        for d in self._downloads:
            if d["id"] == model_id:
                d["state"] = "cancelled"
        self.publish()

    async def delete_model(self, model_id: str) -> None:
        self._call("delete_model", model_id)
        m = self._model(model_id)
        if m.get("source") != "cache":
            raise UserError("Architect only deletes models it downloaded. Your own files are never touched.", 400)
        self._models.remove(m)

    # -- chats -------------------------------------------------------------

    def _chat(self, chat_id: str) -> dict[str, Any]:
        chat = self._chats.get(chat_id)
        if chat is None:
            raise NotFound("That chat doesn't exist (it may have been deleted).")
        return chat

    async def chats(self) -> list[dict[str, Any]]:
        self._call("chats")
        out = []
        for c in self._chats.values():
            last = next((m for m in reversed(c["messages"]) if m.get("content")), None)
            summary = {"id": c["id"], "title": c["title"], "updatedAt": c["updatedAt"],
                       "preview": (last or {}).get("content", "")[:80], "generating": c["id"] in self._tasks,
                       "messages": len(c["messages"]), "starred": c["starred"]}
            if c.get("projectId"):
                summary["projectId"] = c["projectId"]
            out.append(summary)
        out.sort(key=lambda s: s["updatedAt"], reverse=True)
        return out

    def _chat_out(self, chat: dict[str, Any]) -> dict[str, Any]:
        """The chat as the backend answers it: with ``tools.screen`` (kept in memory only), as
        the PC gets it. The gateway takes that out again for everyone else."""
        out = copy.deepcopy(chat)
        out["generating"] = chat["id"] in self._tasks
        out["tools"] = {**out.get("tools", {"web": False}), "screen": chat["id"] in self.armed}
        return chats_mod.light_chat(out)

    def _set_chat_extras(self, chat: dict[str, Any], project_id: Optional[str], tools: Optional[dict],
                         by: str) -> None:
        if project_id is not None:
            if project_id:
                self._project(project_id)
                chat["projectId"] = project_id
            else:
                chat.pop("projectId", None)
        if tools and "web" in tools:
            chat["tools"] = {"web": bool(tools["web"]), "webBy": by}
        if tools and "screen" in tools:
            if tools["screen"] and not self._settings.get("screenControl"):
                raise UserError(MSG_SCREEN_SETTING_OFF, 409)
            (self.armed.add if tools["screen"] else self.armed.discard)(chat["id"])

    async def create_chat(self, title: str = "", system_prompt: str = "", *, project_id: str = "",
                          tools: Optional[dict] = None, from_pc: bool = False, by: str = "",
                          council: bool = False) -> dict[str, Any]:
        self._call("create_chat", title, system_prompt, project_id=project_id, tools=tools, from_pc=from_pc, by=by,
                   **({"council": True} if council else {}))
        chat_id = uuid.uuid4().hex[:16]
        now = _now()
        chat = {"id": chat_id, "title": title, "systemPrompt": system_prompt, "createdAt": now,
                "updatedAt": now, "messages": [], "generating": False, "starred": False,
                "tools": {"web": isinstance(tools, dict) and bool(self._settings.get("webSearchDefault")),
                          "webBy": by}}
        if system_prompt:
            chat["systemPromptBy"] = by
        if council:
            chat["council"] = True
        self._set_chat_extras(chat, project_id or None, tools, by)
        self._chats[chat_id] = chat
        return self._chat_out(chat)

    async def get_chat(self, chat_id: str) -> dict[str, Any]:
        self._call("get_chat", chat_id)
        return self._chat_out(self._chat(chat_id))

    async def update_chat(self, chat_id: str, title: Optional[str] = None, system_prompt: Optional[str] = None,
                          starred: Optional[bool] = None, *, project_id: Optional[str] = None,
                          tools: Optional[dict] = None, from_pc: bool = False, by: str = "",
                          effort: Optional[str] = None, council: Optional[bool] = None) -> dict[str, Any]:
        self._call("update_chat", chat_id, title, system_prompt, starred, project_id=project_id, tools=tools,
                   from_pc=from_pc, by=by, **_given(effort=effort, council=council))
        chat = self._chat(chat_id)
        if council is not None:
            if council:
                chat["council"] = True
            else:
                chat.pop("council", None)
        self._set_chat_extras(chat, project_id, tools, by)
        _set_effort(chat, effort)
        if title is not None:
            chat["title"] = title
        if system_prompt is not None:
            chat["systemPrompt"] = system_prompt
            chat["systemPromptBy"] = by
        if starred is not None:
            chat["starred"] = starred
        chat["updatedAt"] = _now()
        return self._chat_out(chat)

    async def delete_chat(self, chat_id: str) -> None:
        self._call("delete_chat", chat_id)
        self._chat(chat_id)
        await self._cancel(chat_id)
        del self._chats[chat_id]

    def _check_force(self, chat: dict[str, Any], force: str) -> None:
        if force and not chat.get("tools", {}).get("web"):
            raise UserError(MSG_WEB_OFF_IN_CHAT, 409)

    async def send_message(self, chat_id: str, content: str, images: Optional[list[str]] = None, *,
                           from_pc: bool = False, via: str = "", force: str = "",
                           effort: Optional[str] = None, spoken: bool = False) -> tuple[dict[str, Any], str]:
        self._call("send_message", chat_id, content, images, from_pc=from_pc, via=via, force=force,
                   **_given(effort=effort), **({"spoken": True} if spoken else {}))
        chat = self._chat(chat_id)
        if chat_id in self._tasks:
            raise UserError("Architect is still writing a reply in this chat.", 409)
        if not content.strip() and not images:
            raise UserError("Type a message first.", 400)
        self._check_force(chat, force)
        user = {"id": uuid.uuid4().hex[:12], "role": "user", "content": content, "createdAt": _now()}
        if via:
            user["via"] = via
        if images:
            user["images"] = list(images)
        if spoken:
            user["spoken"] = True
        chat["messages"].append(user)
        if not chat["title"]:
            chat["title"] = content.strip().splitlines()[0][:60] if content.strip() else "Image"
        _set_effort(chat, effort)
        assistant_id = self._start_reply(chat)
        return copy.deepcopy(user), assistant_id

    async def regenerate(self, chat_id: str, *, from_pc: bool = False, force: str = "",
                         effort: Optional[str] = None, message_id: str = "") -> str:
        self._call("regenerate", chat_id, from_pc=from_pc, force=force, **_given(effort=effort),
                   **({"message_id": message_id} if message_id else {}))
        chat = self._chat(chat_id)
        if chat_id in self._tasks:
            raise UserError("Architect is still writing a reply in this chat.", 409)
        self._check_force(chat, force)
        _set_effort(chat, effort)
        msgs = chat["messages"]
        cut = len(msgs)
        while cut and msgs[cut - 1]["role"] == "assistant":
            cut -= 1
        if message_id:
            cut = self._message_at(chat, message_id, "assistant")
        versions = None
        if cut < len(msgs):
            if any((m.get("content") or "").strip() for m in msgs[cut:]):
                versions = chats_mod._versions_here(msgs, cut)
            elif chats_mod.has_versions(msgs[cut]):
                versions = [v for k, v in enumerate(msgs[cut]["alts"]) if k != msgs[cut]["alt"]]
        del msgs[cut:]
        return self._start_reply(chat, versions)

    def _message_at(self, chat: dict[str, Any], message_id: str, role: Optional[str] = None) -> int:
        for i, m in enumerate(chat["messages"]):
            if m.get("id") == message_id and (role is None or m.get("role") == role):
                return i
        raise NotFound(chats_mod.MESSAGE_NOT_FOUND)

    # message actions (the PC's own code for versions: architect.chats)

    async def edit_message(self, chat_id: str, message_id: str, content: str, *, from_pc: bool = False,
                           via: str = "", force: str = "", effort: Optional[str] = None) -> tuple[dict[str, Any], str]:
        self._call("edit_message", chat_id, message_id, content, from_pc=from_pc, via=via, force=force,
                   **_given(effort=effort))
        chat = self._chat(chat_id)
        if chat_id in self._tasks:
            raise UserError("Architect is still writing a reply in this chat.", 409)
        if chat.get("kind"):
            raise UserError(chats_mod.NOT_EDITABLE, 409)
        self._check_force(chat, force)
        msgs = chat["messages"]
        i = self._message_at(chat, message_id, "user")
        if not content.strip() and not msgs[i].get("images"):
            raise UserError("Type a message first.", 400)
        user = {"id": uuid.uuid4().hex[:12], "role": "user", "content": content, "createdAt": _now()}
        if msgs[i].get("images"):
            user["images"] = list(msgs[i]["images"])
        if via:
            user["via"] = via
        user = chats_mod._with_versions(user, [*chats_mod._versions_here(msgs, i), None])
        msgs[i:] = [user]
        _set_effort(chat, effort)
        assistant_id = self._start_reply(chat)
        return chats_mod.light_message(copy.deepcopy(user)), assistant_id

    async def delete_message(self, chat_id: str, message_id: str) -> dict[str, Any]:
        self._call("delete_message", chat_id, message_id)
        chat = self._chat(chat_id)
        if chat_id in self._tasks:
            raise UserError("Architect is still writing a reply in this chat.", 409)
        if chat.get("kind"):
            raise UserError(chats_mod.NOT_EDITABLE, 409)
        msgs = chat["messages"]
        i = self._message_at(chat, message_id)
        if chats_mod.has_versions(msgs[i]):
            versions = list(msgs[i]["alts"])
            shown = msgs[i]["alt"]
            del versions[shown]
            if len(versions) == 1:
                msgs[i:] = versions[0]
            else:
                chats_mod._show_version(msgs, i, versions, max(0, shown - 1))
        else:
            end = i + 1
            if msgs[i]["role"] == "user":
                while end < len(msgs) and msgs[end]["role"] == "assistant":
                    end += 1
            del msgs[i:end]
        chat["updatedAt"] = _now()
        return self._chat_out(chat)

    async def show_version(self, chat_id: str, message_id: str, version: int) -> dict[str, Any]:
        self._call("show_version", chat_id, message_id, version)
        chat = self._chat(chat_id)
        if chat_id in self._tasks:
            raise UserError("Architect is still writing a reply in this chat.", 409)
        msgs = chat["messages"]
        i = self._message_at(chat, message_id)
        if not chats_mod.has_versions(msgs[i]) or not 0 <= version < len(msgs[i]["alts"]):
            raise UserError("That version doesn't exist any more.", 404)
        if version != msgs[i]["alt"]:
            chats_mod._show_version(msgs, i, chats_mod._versions_here(msgs, i), version)
            chat["updatedAt"] = _now()
        return self._chat_out(chat)

    async def react(self, chat_id: str, message_id: str, reaction: Optional[dict]) -> dict[str, Any]:
        self._call("react", chat_id, message_id, reaction)
        chat = self._chat(chat_id)
        msg = chat["messages"][self._message_at(chat, message_id, "assistant")]
        if reaction is None:
            msg.pop("reaction", None)
        else:
            clean = chats_mod.clean_reaction(reaction)
            if clean is None:
                raise UserError("“value” must be “up” or “down”.", 400)
            msg["reaction"] = {**clean, "at": _now()}
        return chats_mod.light_message(copy.deepcopy(msg))

    def _start_reply(self, chat: dict[str, Any], versions: Optional[list] = None) -> str:
        cur = self._current() or {}
        msg = {"id": uuid.uuid4().hex[:12], "role": "assistant", "content": "", "reasoning": "",
               "modelId": cur.get("id", ""), "modelName": cur.get("name", ""), "createdAt": _now(),
               "pending": True}
        if versions:
            msg = chats_mod._with_versions(msg, [*versions, None])
        chat["messages"].append(msg)
        chat["updatedAt"] = _now()
        self._tasks[chat["id"]] = asyncio.ensure_future(self._generate(chat["id"], msg))
        return msg["id"]

    def _emit(self, chat_id: str, event: dict[str, Any]) -> None:
        for q in list(self._chat_subs.get(chat_id, ())):
            q.put_nowait(chats_mod.light_event(copy.deepcopy(event)))

    async def _generate(self, chat_id: str, msg: dict[str, Any]) -> None:
        try:
            if self._gate is not None:
                await self._gate.wait()
            msg["reasoning"] = "Thinking about it."
            self._emit(chat_id, {"type": "delta", "messageId": msg["id"], "content": "",
                                 "reasoning": "Thinking about it."})
            for i, word in enumerate(self.reply.split(" ")):
                await asyncio.sleep(self.word_delay)
                piece = word if i == 0 else " " + word
                msg["content"] += piece
                self._emit(chat_id, {"type": "delta", "messageId": msg["id"], "content": piece, "reasoning": ""})
            msg["pending"] = False
            msg["stats"] = {"completionTokens": len(self.reply.split()), "tokensPerSecond": 42.0}
            self._emit(chat_id, {"type": "done", "messageId": msg["id"], "message": copy.deepcopy(msg)})
        except asyncio.CancelledError:
            msg["pending"] = False
            msg["error"] = "Stopped"
            self._emit(chat_id, {"type": "error", "messageId": msg["id"], "error": "Stopped",
                                 "message": copy.deepcopy(msg)})
            raise
        finally:
            self._tasks.pop(chat_id, None)
            self._emit(chat_id, {"type": "_end"})

    async def _cancel(self, chat_id: str) -> None:
        task = self._tasks.get(chat_id)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def stop_generation(self, chat_id: str) -> None:
        self._call("stop_generation", chat_id)
        self._chat(chat_id)
        await self._cancel(chat_id)

    # the queue (a simple model of ChatManager's: no automatic send in the fake)

    async def queue_message(self, chat_id: str, content: str, images: Optional[list[str]] = None, *,
                            from_pc: bool = False, via: str = "", effort: Optional[str] = None
                            ) -> tuple[list[dict[str, Any]], Optional[tuple[dict[str, Any], str]]]:
        self._call("queue_message", chat_id, content, images, from_pc=from_pc, via=via, **_given(effort=effort))
        chat = self._chat(chat_id)
        queue = chat.setdefault("queue", [])
        if chat_id not in self._tasks and not queue:
            sent = await self.send_message(chat_id, content, images, from_pc=from_pc, via=via, effort=effort)
            return copy.deepcopy(queue), sent
        if len(queue) >= 10:
            raise UserError("You can line up to 10 messages.", 409)
        item: dict[str, Any] = {"id": uuid.uuid4().hex[:12], "content": content, "createdAt": _now()}
        if images:
            item["images"] = list(images)
        if via:
            item["via"] = via
        if effort is not None:
            item["effort"] = effort
        queue.append(item)
        return copy.deepcopy(queue), None

    def _queued(self, chat_id: str, item_id: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        queue = self._chat(chat_id).setdefault("queue", [])
        item = next((q for q in queue if q["id"] == item_id), None)
        if item is None:
            raise NotFound("That message isn't waiting any more.")
        return queue, item

    async def edit_queued(self, chat_id: str, item_id: str, content: str, *, from_pc: bool = False,
                          by: str = "") -> list[dict[str, Any]]:
        self._call("edit_queued", chat_id, item_id, content, from_pc=from_pc, by=by)
        queue, item = self._queued(chat_id, item_id)
        if not content.strip() and not item.get("images"):
            raise UserError("Type a message or attach an image first.", 400)
        item["content"] = content
        return copy.deepcopy(queue)

    async def remove_queued(self, chat_id: str, item_id: str) -> list[dict[str, Any]]:
        self._call("remove_queued", chat_id, item_id)
        chat = self._chat(chat_id)
        chat["queue"] = [q for q in chat.get("queue", []) if q["id"] != item_id]
        return copy.deepcopy(chat["queue"])

    async def send_queued_now(self, chat_id: str, item_id: str, *, from_pc: bool = False,
                              by: str = "") -> tuple[dict[str, Any], str]:
        self._call("send_queued_now", chat_id, item_id, from_pc=from_pc, by=by)
        queue, item = self._queued(chat_id, item_id)
        queue.remove(item)
        await self._cancel(chat_id)
        return await self.send_message(chat_id, item["content"], item.get("images"), from_pc=from_pc,
                                       via=item.get("via", "") if from_pc else by)

    async def stream_chat(self, chat_id: str) -> AsyncIterator[dict[str, Any]]:
        """snapshot (or idle), then deltas, then done/error. Ends afterwards."""
        self._call("stream_chat", chat_id)
        chat = self._chat(chat_id)
        if chat_id not in self._tasks:
            yield {"type": "idle"}
            return
        q: asyncio.Queue = asyncio.Queue()
        self._chat_subs.setdefault(chat_id, set()).add(q)
        try:
            pending = next(m for m in reversed(chat["messages"]) if m.get("pending"))
            yield {"type": "snapshot", "messageId": pending["id"],
                   "message": chats_mod.light_message(copy.deepcopy(pending))}
            while True:
                event = await q.get()
                if event["type"] == "_end":
                    return
                yield event
                if event["type"] in ("done", "error"):
                    return
        finally:
            subs = self._chat_subs.get(chat_id)
            if subs is not None:
                subs.discard(q)
                if not subs:
                    del self._chat_subs[chat_id]

    def chat_subscribers(self, chat_id: str) -> int:
        return len(self._chat_subs.get(chat_id, ()))

    def emit(self, chat_id: str, event: dict[str, Any]) -> None:
        """Send one more event (a ``step``, say) to everyone following that chat's reply."""
        self._emit(chat_id, event)

    # -- projects ----------------------------------------------------------

    def _project(self, project_id: str) -> dict[str, Any]:
        project = self._projects.get(project_id)
        if project is None:
            raise NotFound(MSG_PROJECT_GONE)
        return project

    def _file(self, project_id: str, file_id: str) -> dict[str, Any]:
        self._project(project_id)
        entry = self._files[project_id].get(file_id)
        if entry is None:
            raise NotFound(MSG_FILE_GONE)
        return entry

    def _summary(self, project: dict[str, Any]) -> dict[str, Any]:
        return {"id": project["id"], "name": project["name"], "description": project["description"],
                "starred": project["starred"], "updatedAt": project["updatedAt"],
                "files": len(self._files[project["id"]]),
                "chats": sum(1 for c in self._chats.values() if c.get("projectId") == project["id"])}

    def _project_out(self, project: dict[str, Any]) -> dict[str, Any]:
        files = sorted(self._files[project["id"]].values(), key=lambda f: f["addedAt"], reverse=True)
        cur = self._current() or {}
        return {**self._summary(project), "createdAt": project["createdAt"],
                "instructions": project["instructions"], "instructionsBy": project["instructionsBy"],
                "files": copy.deepcopy(files),
                "knowledge": {"mode": "full", "tokens": sum(f["textChars"] for f in files) // 4, "budget": 13107,
                              "contextSize": 32768, "exact": True, "modelId": cur.get("id", ""),
                              "modelName": cur.get("name", ""), "canSearch": True}}

    async def projects(self) -> list[dict[str, Any]]:
        self._call("projects")
        out = [self._summary(p) for p in self._projects.values()]
        out.sort(key=lambda s: s["updatedAt"], reverse=True)
        out.sort(key=lambda s: not s["starred"])
        return out

    async def create_project(self, name: str, description: str = "", instructions: str = "", *,
                             by: str = "pc") -> dict[str, Any]:
        self._call("create_project", name, description, instructions, by=by)
        if len(self._projects) >= MAX_PROJECTS:
            raise UserError(f"You can have up to {MAX_PROJECTS} projects.", 409)
        project_id = uuid.uuid4().hex[:16]
        now = _now()
        self._projects[project_id] = {"id": project_id, "name": name.strip(), "description": description,
                                      "instructions": instructions, "instructionsBy": by, "starred": False,
                                      "createdAt": now, "updatedAt": now}
        self._files[project_id] = {}
        return self._project_out(self._projects[project_id])

    async def get_project(self, project_id: str) -> dict[str, Any]:
        self._call("get_project", project_id)
        return self._project_out(self._project(project_id))

    async def update_project(self, project_id: str, *, name: Optional[str] = None,
                             description: Optional[str] = None, instructions: Optional[str] = None,
                             starred: Optional[bool] = None, by: str = "pc") -> dict[str, Any]:
        self._call("update_project", project_id, name=name, description=description, instructions=instructions,
                   starred=starred, by=by)
        project = self._project(project_id)
        if name is not None:
            project["name"] = name.strip()
        if description is not None:
            project["description"] = description
        if instructions is not None:
            project["instructions"], project["instructionsBy"] = instructions, by
        if starred is not None:
            project["starred"] = starred
        project["updatedAt"] = _now()
        return self._project_out(project)

    async def delete_project(self, project_id: str, *, delete_chats: bool = False, by: str = "pc") -> None:
        self._call("delete_project", project_id, delete_chats=delete_chats, by=by)
        self._project(project_id)
        for chat_id in [c["id"] for c in self._chats.values() if c.get("projectId") == project_id]:
            if delete_chats:
                await self._cancel(chat_id)
                del self._chats[chat_id]
            else:
                self._chats[chat_id].pop("projectId", None)
        for file_id in self._files.pop(project_id):
            self._file_texts.pop(file_id, None)
        del self._projects[project_id]

    def check_project_upload(self, project_id: str, size: int) -> None:
        self._call("check_project_upload", project_id, size)
        self._project(project_id)
        if len(self._files[project_id]) >= MAX_PROJECT_FILES:
            raise UserError(f"A project can hold up to {MAX_PROJECT_FILES} files. Remove one first.", 409)
        if size > self.upload_room:
            raise UserError("Your projects have reached 2 GB. Remove files you no longer need.", 507)

    def _files_root(self) -> Path:
        if self.files_dir is None:
            self._temp_dir = tempfile.mkdtemp(prefix="architect-fake-")
            self.files_dir = Path(self._temp_dir)
        return self.files_dir

    async def add_project_file(self, project_id: str, name: str, data: bytes, *, added_by: str) -> dict[str, Any]:
        self._call("add_project_file", project_id, name, data, added_by=added_by)
        project = self._project(project_id)
        name = name.strip()[:120]
        if any(f["name"] == name for f in self._files[project_id].values()):
            raise UserError(f"“{name}” is already in this project.", 409)
        file_id = uuid.uuid4().hex[:12]
        folder = self._files_root() / project_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / file_id).write_bytes(data)
        text = data.decode("utf-8", "replace")
        self._file_texts[file_id] = text
        kind = name.rsplit(".", 1)[-1].lower() if "." in name else "text"
        entry = {"id": file_id, "name": name, "kind": kind if kind in ("pdf", "docx", "pptx", "xlsx", "epub", "html")
                 else "text", "sizeBytes": len(data), "addedAt": _now(), "addedBy": added_by, "status": "ready",
                 "note": "", "textChars": len(text), "pages": 0, "truncated": False}
        self._files[project_id][file_id] = entry
        project["updatedAt"] = _now()
        return {**entry, "status": "processing"}  # as the real store answers: reading comes after

    async def delete_project_file(self, project_id: str, file_id: str, *, by: str = "pc") -> None:
        self._call("delete_project_file", project_id, file_id, by=by)
        self._file(project_id, file_id)
        del self._files[project_id][file_id]
        self._file_texts.pop(file_id, None)

    async def project_file_text(self, project_id: str, file_id: str, offset: int = 0,
                                limit: int = 20_000) -> dict[str, Any]:
        self._call("project_file_text", project_id, file_id, offset, limit)
        self._file(project_id, file_id)
        text = self._file_texts.get(file_id, "")
        return {"text": text[offset:offset + limit], "offset": offset, "total": len(text)}

    def project_file_path(self, project_id: str, file_id: str) -> tuple[Path, str]:
        self._call("project_file_path", project_id, file_id)
        entry = self._file(project_id, file_id)
        return self._files_root() / project_id / file_id, entry["name"]

    # -- artifacts, memory and threads (Architect 2.1) ------------------------
    #
    # Artifacts and memory are the PC's own stores in a scratch folder; threads are kept simply:
    # a thread is a chat with a record, and nothing runs it.

    def _scratch(self) -> Path:
        if self._scratch_dir is None:
            import tempfile

            self._scratch_dir = Path(tempfile.mkdtemp(prefix="architect-fake-"))
        return self._scratch_dir

    @property
    def artifact_store(self) -> Any:
        if self._artifact_store is None:
            from architect.artifacts import ArtifactStore

            self._artifact_store = ArtifactStore(self._scratch() / "artifacts")
        return self._artifact_store

    @property
    def memory_store(self) -> Any:
        if self._memory_store is None:
            from architect.memory import MemoryStore

            self._memory_store = MemoryStore(self._scratch() / "memory")
        return self._memory_store

    def _artifact_out(self, item: dict[str, Any]) -> dict[str, Any]:
        chat = self._chats.get(item["chatId"])
        if chat is not None:
            item["chatTitle"] = chat.get("title") or ""
            if chat.get("projectId") in self._projects:
                item["projectId"] = chat["projectId"]
        return item

    async def artifacts(self, *, chat_id: str = "", project_id: str = "") -> list[dict[str, Any]]:
        self._call("artifacts", chat_id=chat_id, project_id=project_id)
        if chat_id:
            ids: Optional[list[str]] = [chat_id]
        elif project_id:
            self._project(project_id)
            ids = [c["id"] for c in self._chats.values() if c.get("projectId") == project_id]
        else:
            ids = None
        return [self._artifact_out(a) for a in self.artifact_store.list(ids)]

    async def get_artifact(self, artifact_id: str) -> dict[str, Any]:
        self._call("get_artifact", artifact_id)
        out = self._artifact_out(self.artifact_store.summary(artifact_id))
        out["history"] = self.artifact_store.get(artifact_id)["versions"]
        return out

    async def artifact_version(self, artifact_id: str, n: Optional[int] = None) -> tuple[dict[str, Any], dict[str, Any]]:
        self._call("artifact_version", artifact_id, n)
        return self.artifact_store.version(artifact_id, n)

    async def save_artifact(self, artifact_id: str, content: str, *, by: str = "pc") -> dict[str, Any]:
        self._call("save_artifact", artifact_id, content, by=by)
        self.artifact_store.add_version(artifact_id, content, by=by)
        return await self.get_artifact(artifact_id)

    async def rename_artifact(self, artifact_id: str, title: str) -> dict[str, Any]:
        self._call("rename_artifact", artifact_id, title)
        self.artifact_store.rename(artifact_id, title)
        return await self.get_artifact(artifact_id)

    async def delete_artifact(self, artifact_id: str) -> None:
        self._call("delete_artifact", artifact_id)
        self.artifact_store.delete(artifact_id)

    def _memory_scope(self, scope: str) -> str:
        if scope != "app":
            self._project(scope)
        return scope

    async def memory(self, scope: str = "app", *, from_pc: bool = False) -> dict[str, Any]:
        self._call("memory", scope, from_pc=from_pc)
        scope = self._memory_scope(scope)
        out: dict[str, Any] = {"scope": scope, "enabled": self._settings.get("memory") is True,
                               "auto": self._settings.get("memoryAuto") is True,
                               "notes": self.memory_store.notes(scope),
                               "recent": copy.deepcopy(self.memory_recent.get(scope, []))}
        if from_pc:
            out["folder"] = str(self.memory_store.folder(scope))
        return out

    async def memory_note(self, scope: str, note: str) -> dict[str, Any]:
        self._call("memory_note", scope, note)
        return self.memory_store.read(self._memory_scope(scope), note)

    async def save_memory_note(self, scope: str, note: Optional[str], *, name: Optional[str] = None,
                               text: Optional[str] = None) -> dict[str, Any]:
        self._call("save_memory_note", scope, note, name=name, text=text)
        return self.memory_store.save(self._memory_scope(scope), note, name=name, text=text)

    async def delete_memory_note(self, scope: str, note: str) -> None:
        self._call("delete_memory_note", scope, note)
        self.memory_store.delete(self._memory_scope(scope), note)

    async def clear_memory(self, scope: str) -> None:
        self._call("clear_memory", scope)
        self.memory_store.clear(self._memory_scope(scope))

    async def export_memory(self, scope: str) -> str:
        self._call("export_memory", scope)
        return self.memory_store.export(self._memory_scope(scope))

    def _new_chat(self, title: str, project_id: str, **extra: Any) -> dict[str, Any]:
        chat_id = uuid.uuid4().hex[:16]
        now = _now()
        self._chats[chat_id] = {"id": chat_id, "title": title, "systemPrompt": "", "createdAt": now,
                                "updatedAt": now, "starred": False, "messages": [], "projectId": project_id, **extra}
        return self._chats[chat_id]

    async def project_chat(self, project_id: str, *, by: str = "pc") -> dict[str, Any]:
        self._call("project_chat", project_id, by=by)
        self._project(project_id)
        chat = next((c for c in self._chats.values()
                     if c.get("projectId") == project_id and c.get("kind") == "project-chat"), None)
        if chat is None:
            chat = self._new_chat("Project chat", project_id, kind="project-chat")
        return self._chat_out(chat)

    async def start_thread(self, project_id: str, title: str, task: str, *, by: str = "pc") -> dict[str, Any]:
        self._call("start_thread", project_id, title, task, by=by)
        self._project(project_id)
        if not task.strip():
            raise UserError("Say what the thread should do.", 400)
        chat = self._new_chat(title.strip() or task.strip()[:60], project_id, kind="thread",
                              thread={"state": "queued", "task": task.strip(), "createdAt": _now(), "startedBy": by})
        return self._chat_out(chat)

    async def thread_action(self, chat_id: str, action: str, *, answer: str = "", by: str = "pc") -> dict[str, Any]:
        self._call("thread_action", chat_id, action, answer=answer, by=by)
        chat = self._chat(chat_id)
        info = chat.get("thread")
        if chat.get("kind") != "thread" or not isinstance(info, dict):
            raise UserError("That chat is not a thread.", 409)
        if action == "answer":
            if info.get("state") != "waiting":
                raise UserError("This thread is not waiting for an answer.", 409)
            if not answer.strip():
                raise UserError("Type an answer first.", 400)
            info.pop("question", None)
            info.pop("options", None)
            info["state"] = "working"
        else:
            info["state"] = {"stop": "stopped", "resume": "queued", "done": "done"}[action]
        return self._chat_out(chat)

    # -- web search, screen control, the test report -----------------------

    async def web_status(self) -> dict[str, Any]:
        self._call("web_status")
        return {"enabled": bool(self._settings.get("webSearch")), "providers": copy.deepcopy(self.web_providers)}

    async def web_test(self) -> dict[str, Any]:
        self._call("web_test")
        return {"enabled": bool(self._settings.get("webSearch")), "providers": copy.deepcopy(self.web_providers),
                "offline": False}

    async def stop_screen(self) -> None:
        self._call("stop_screen")
        self.locked = False
        self.screen.update(active=False, state="", phase="", ask="")
        self.publish()

    async def screen_check(self) -> dict[str, Any]:
        self._call("screen_check")
        if self.locked:
            raise UserError("Architect is controlling the screen right now.", 409)
        self.screen["checked"] = True
        return {"ok": True, "problems": [], "message": "This PC is ready for screen control.", "scaling": 125,
                "at": _now()}

    async def screen_test(self) -> dict[str, Any]:
        self._call("screen_test")
        self.screen["model"] = "pass"
        return {"hits": 8, "total": 9, "coords": "grid", "habit": "", "secondsPerAnswer": 14.2,
                "tokensPerScreenshot": 920, "verdict": "pass", "message": "This model can point: 8 of 9."}

    def screenshot_path(self, chat_id: str, run_id: str, n: int) -> Path:
        self._call("screenshot_path", chat_id, run_id, n)
        if self.shots_dir is None:
            raise NotFound("That screenshot isn't there any more.")
        return self.shots_dir / chat_id / run_id / f"{n:03d}.jpg"

    async def delete_screenshots(self) -> None:
        self._call("delete_screenshots")
        if self.shots_dir is not None:
            shutil.rmtree(self.shots_dir, ignore_errors=True)

    async def diagnose(self) -> dict[str, Any]:
        self._call("diagnose")
        return {"path": "C:/Users/Alex/Desktop/Architect test report 2026-12-05.txt",
                "message": "Saved to your Desktop: Architect test report 2026-12-05.txt"}

    def locked_reason(self, *, from_pc: bool) -> str:
        if not self.locked:  # not recorded: the gateway asks for every request that changes something
            return ""
        self._call("locked_reason", from_pc=from_pc)
        return MSG_LOCKED_PC if from_pc else MSG_LOCKED_DEVICE

    async def confirm_native(self, what: str) -> bool:
        """Like architect.app: True at once while screen control is switched off; otherwise the
        answer of the person at the PC (``native_answer``). Every call is recorded."""
        self._call("confirm_native", what)
        if not self._settings.get("screenControl"):
            return True
        return self.native_answer

    # -- settings, engine, remote -----------------------------------------

    def _settings_revision(self) -> int:
        if self._settings_snaps.get(self._settings_rev) != self._settings:
            self._settings_rev += 1
            self._settings_snaps[self._settings_rev] = copy.deepcopy(self._settings)
        return self._settings_rev

    def _settings_out(self) -> dict[str, Any]:
        return {**copy.deepcopy(self._settings), "revision": self._settings_revision()}

    def settings(self) -> dict[str, Any]:
        self._call("settings")
        return self._settings_out()

    async def update_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Like architect.app: a PUT from an older revision applies only the fields that page
        changed; an unknown revision gets 409."""
        self._call("update_settings", settings)
        incoming = {k: v for k, v in settings.items() if k in self._settings}
        rev = settings.get("revision")
        if rev is not None and rev != self._settings_revision():
            base = self._settings_snaps.get(rev) if isinstance(rev, int) and not isinstance(rev, bool) else None
            if base is None:
                raise UserError(MSG_SETTINGS_STALE, 409)
            incoming = {k: v for k, v in incoming.items() if k not in base or v != base[k]}
        self._settings = normalize({"settings": {**self._settings, **incoming}})["settings"]
        return self._settings_out()

    async def engine(self) -> dict[str, Any]:
        self._call("engine")
        return {"status": {"state": self._engine_state, "version": "b12939", "backend": "cpu"}, "latest": "b12939",
                "backends": ["cpu"], "installed": ["b12939-cpu"], "devices": ["CPU: Mock CPU"], "vcRuntimeOk": True}

    async def install_engine(self, backend: str = "auto") -> None:
        self._call("install_engine", backend)
        self._engine_state = "installing"
        self.publish()

    def app_update(self) -> dict[str, Any]:
        self._call("app_update")
        return {"state": "available", "current": "2.1.1", "latest": "2.2.0", "notes": "## New", "canInstall": True}

    async def check_app_update(self) -> dict[str, Any]:
        self._call("check_app_update")
        return self.app_update()

    async def install_app_update(self) -> None:
        self._call("install_app_update")

    async def rollback_app_update(self) -> str:
        self._call("rollback_app_update")
        return "2.1.0"

    def skip_app_update(self, version: str) -> dict[str, Any]:
        self._call("skip_app_update", version)
        return self.app_update()

    async def restart_server(self) -> None:
        self._call("restart_server")

    # -- voice typing --------------------------------------------------------

    async def install_voice(self) -> None:
        self._call("install_voice")
        if self.voice.get("state") == "installing":
            return
        self.voice.update(state="installing", progress=0.0, message="Downloading whisper.cpp… 0 / 1227 MB")
        self.voice.pop("downloadMB", None)
        self.publish()

        async def finish() -> None:
            steps = 6
            for i in range(1, steps + 1):
                await asyncio.sleep(self.install_seconds / steps)
                if self.voice.get("state") != "installing":
                    return
                self.voice.update(progress=i / steps, message=f"Downloading the voice model… {i * 204} / 1227 MB")
                self.publish()
            self.voice.update(state="ready", message="")
            self.voice.pop("progress", None)
            self.publish()

        self._tasks["voice-install"] = asyncio.ensure_future(finish())

    async def cancel_voice_install(self) -> None:
        self._call("cancel_voice_install")
        if self.voice.get("state") == "installing":
            self.voice.update(state="missing", downloadMB=1227, message="")
            self.voice.pop("progress", None)
            self.publish()

    async def remove_voice(self) -> None:
        self._call("remove_voice")
        self.dictations.clear()
        self.voice.update(state="missing", downloadMB=1227, running=False)
        self.publish()

    async def dictation_open(self, owner: str) -> dict[str, Any]:
        self._call("dictation_open", owner)
        if self._settings.get("voice") is False:
            raise UserError("Voice typing is switched off. Switch it on in Settings → Voice.", 409)
        if self.voice.get("state") != "ready":
            raise UserError("Voice typing needs a one-time download first.", 409)
        did = uuid.uuid4().hex[:24]
        self.dictations[did] = {"owner": owner, "seconds": 0.0, "seq": 0, "loud": 0.0}
        self.voice["running"] = True
        self.publish()
        return {"id": did, "text": "", "partial": "", "seconds": 0.0, "language": ""}

    async def dictation_audio(self, dictation_id: str, owner: str, seq: int, pcm: bytes, *,
                              final: bool = False) -> dict[str, Any]:
        self._call("dictation_audio", dictation_id, owner, seq, len(pcm), final)
        d = self.dictations.get(dictation_id)
        if d is None or d["owner"] != owner:
            raise UserError("That dictation has ended. Press the microphone to start again.", 404)
        if seq == d["seq"] + 1:
            d["seq"] = seq
            d["seconds"] += len(pcm) / 32000
            d["loud"] += _loud_seconds(pcm)
        elif seq > d["seq"] + 1:
            raise UserError("A piece of the audio went missing on the way.", 409)
        words = FAKE_DICTATION.split()
        said = min(len(words), int(d["loud"] * 3 + (0.999 if d["loud"] > 0 else 0)))
        fixed = max(0, said - 4)
        out = {"id": dictation_id, "text": " ".join(words[:fixed]), "partial": " ".join(words[fixed:said]),
               "seconds": round(d["seconds"], 2), "language": "en"}
        if final:
            out = {**out, "text": " ".join(words[:said]), "partial": ""}
            self.dictations.pop(dictation_id, None)
            self.publish()
        return out

    async def dictation_cancel(self, dictation_id: str, owner: str) -> None:
        self._call("dictation_cancel", dictation_id, owner)
        d = self.dictations.get(dictation_id)
        if d is not None and d["owner"] == owner:
            self.dictations.pop(dictation_id, None)
            self.publish()

    # -- voice conversations: Architect's voice ---------------------------------

    async def install_speech(self, language: str = "") -> None:
        self._call("install_speech", language)
        if self.speech.get("state") == "installing":
            return
        self.speech.update(state="installing", progress=0.0, message="Downloading Architect's voice… 0 / 334 MB")
        self.speech.pop("downloadMB", None)
        self.publish()

        async def finish() -> None:
            steps = 4
            for i in range(1, steps + 1):
                await asyncio.sleep(self.install_seconds / steps)
                if self.speech.get("state") != "installing":
                    return
                self.speech.update(progress=i / steps, message=f"Downloading Architect's voice… {i * 83} / 334 MB")
                self.publish()
            self.speech.update(state="ready", message="")
            self.speech.pop("progress", None)
            self.publish()

        self._tasks["speech-install"] = asyncio.ensure_future(finish())

    async def cancel_speech_install(self) -> None:
        self._call("cancel_speech_install")
        if self.speech.get("state") == "installing":
            self.speech.update(state="missing", downloadMB=334, message="")
            self.speech.pop("progress", None)
            self.publish()

    async def remove_speech(self) -> None:
        self._call("remove_speech")
        self.speech.update(state="missing", downloadMB=334, running=False)
        self.publish()

    async def speak(self, text: str, *, voice: str = "", language: str = "", speed: str = "") -> bytes:
        self._call("speak", text)
        from architect import speech as _speech

        if self._settings.get("talk") is False:
            raise UserError(_speech.MSG_OFF, 409)
        if self.speech.get("state") != "ready":
            raise UserError(_speech.MSG_NOT_READY, 409)
        said = _speech.speakable(text)
        self.spoken.append({"text": said, "voice": voice, "language": language, "speed": speed})
        if not self.speech.get("running"):
            self.speech["running"] = True
            self.publish()
        return fake_wav(len(said.split()) * self.speak_seconds_per_word)

    async def warm_speech(self) -> None:
        self._call("warm_speech")
        if self.speech.get("state") == "ready" and not self.speech.get("running"):
            self.speech["running"] = True
            self.publish()

    async def remote_status(self) -> dict[str, Any]:
        self._call("remote_status")
        return copy.deepcopy(self._remote)

    async def set_remote_mode(self, mode: str) -> dict[str, Any]:
        self._call("set_remote_mode", mode)
        if mode == "tailscale":
            self._remote = {"mode": "tailscale", "state": "on", "url": "https://pc.tail1234.ts.net",
                            "message": "Ready."}
        elif mode == "lan":
            self._remote = {"mode": "lan", "state": "on", "url": "http://192.168.1.20:8686", "message": "Ready."}
        else:
            self._remote = {"mode": "off", "state": "off", "url": "", "message": "Remote access is off."}
        self.publish()
        return copy.deepcopy(self._remote)

    async def resolve_remote(self, how: str, target: str = "") -> dict[str, Any]:
        self._call("resolve_remote", how, target)
        url = "https://pc.tail1234.ts.net" + (":8443" if how == "keep-both" else "")
        self._remote = {"mode": "tailscale", "state": "on", "url": url, "message": "Ready."}
        self.publish()
        return copy.deepcopy(self._remote)

    async def remote_urls(self) -> list[str]:
        self._call("remote_urls")
        return list(self.remote_urls_value)

    # -- machines (architect.cluster) ------------------------------------------

    def _ready_machines(self) -> list[dict[str, Any]]:
        return [m for m in self.machines_view["machines"] if m["state"] in ("ready", "working")]

    def _machines_summary(self) -> dict[str, Any]:
        mv = self.machines_view
        return {"lending": self._settings.get("lendMachine") is True, "usedBy": list(mv["this"]["usedBy"]),
                "paired": len(mv["machines"]), "ready": len(self._ready_machines()),
                "lentBytes": sum(m["memory"]["bytes"] for m in self._ready_machines()),
                "pairing": bool(mv["pairing"].get("open"))}

    def _machines_out(self, from_pc: bool) -> dict[str, Any]:
        out = copy.deepcopy(self.machines_view)
        out["this"]["lending"] = self._settings.get("lendMachine") is True
        out["this"]["name"] = self._settings.get("machineName") or out["this"]["name"]
        lent = sum(m["memory"]["bytes"] for m in self._ready_machines())
        mine = out["this"]["memory"]["bytes"]
        out["pool"] = {"bytes": mine + lent, "thisBytes": mine, "lentBytes": lent,
                       "ready": len(self._ready_machines())}
        if not from_pc:
            out.pop("pairing", None)
            out["this"]["addresses"] = []
        return out

    def _machine(self, machine_id: str) -> dict[str, Any]:
        for m in self.machines_view["machines"]:
            if m["id"] == machine_id:
                return m
        raise UserError("That machine isn't paired any more.", 404)

    def add_fake_machine(self, name: str = "Mac mini", *, state: str = "ready", gb: int = 48,
                         address: str = "192.168.1.20") -> dict[str, Any]:
        """A paired machine, as if it had been added (for tests and the UI preview)."""
        m = {"id": uuid.uuid4().hex, "name": name, "os": "macos", "address": address, "enabled": True,
             "online": state != "offline", "state": state,
             "stateText": {"ready": "Ready", "offline": f"{name} doesn't answer.",
                           "working": "Working on a model for this machine."}.get(state, state.capitalize()),
             "rttMs": 1.4, "memory": {"bytes": gb << 30, "kind": "apple", "label": "Apple M5 Pro",
                                      "ramBytes": 64 << 30},
             "installing": None, "version": "0.2.0", "pairedAt": _now(), "lastSeen": 0.0}
        self.machines_view["machines"].append(m)
        self.publish()
        return m

    def machines(self, *, from_pc: bool) -> dict[str, Any]:
        self._call("machines", from_pc=from_pc)
        return self._machines_out(from_pc)

    async def search_machines(self, *, from_pc: bool) -> dict[str, Any]:
        self._call("search_machines", from_pc=from_pc)
        paired = {m["address"] for m in self.machines_view["machines"]}
        self.machines_view["found"] = [
            f for f in ({"id": "b" * 32, "name": "MacBook Air", "os": "macos", "address": "192.168.1.30",
                         "pairing": True},) if f["address"] not in paired]
        return self._machines_out(from_pc)

    async def add_machine(self, address: str, code: str) -> dict[str, Any]:
        self._call("add_machine", address, code)
        from architect import cluster as cluster_mod

        host, port = cluster_mod.parse_address(address)
        digits = cluster_mod.code_digits(code)
        if not digits:
            raise UserError("Type the six-digit code shown on the other machine.")
        if digits != self.machine_code:
            raise UserError("That code isn't right. Check the code shown on MacBook Air and try again.", 403)
        found = next((f for f in self.machines_view["found"] if f["address"] == host), None)
        self.add_fake_machine(found["name"] if found else "Mac mini", address=host)
        self.machines_view["found"] = [f for f in self.machines_view["found"] if f["address"] != host]
        return self._machines_out(True)

    async def remove_machine(self, machine_id: str) -> dict[str, Any]:
        self._call("remove_machine", machine_id)
        m = self._machine(machine_id)
        self.machines_view["machines"].remove(m)
        self.publish()
        return self._machines_out(True)

    async def set_machine_enabled(self, machine_id: str, enabled: bool) -> dict[str, Any]:
        self._call("set_machine_enabled", machine_id, enabled)
        m = self._machine(machine_id)
        m["enabled"] = bool(enabled)
        m["state"], m["stateText"] = ("ready", "Ready") if enabled else ("paused", "Not used: switched off here.")
        self.publish()
        return self._machines_out(True)

    async def open_machine_pairing(self) -> dict[str, Any]:
        self._call("open_machine_pairing")
        if self._settings.get("lendMachine") is not True:
            raise UserError("Switch on “Let my other machines use this one” first.", 409)
        self.machines_view["pairing"] = {"open": True, "code": f"{self.machine_code[:3]} {self.machine_code[3:]}",
                                         "secondsLeft": 600}
        self.publish()
        return self._machines_out(True)

    async def close_machine_pairing(self) -> dict[str, Any]:
        self._call("close_machine_pairing")
        self.machines_view["pairing"] = {"open": False}
        self.publish()
        return self._machines_out(True)

    async def forget_machine_user(self, machine_id: str) -> dict[str, Any]:
        self._call("forget_machine_user", machine_id)
        users = self.machines_view["users"]
        if not any(u["id"] == machine_id for u in users):
            raise NotFound("That machine can't use this one any more.")
        self.machines_view["users"] = [u for u in users if u["id"] != machine_id]
        self.publish()
        return self._machines_out(True)

    async def clear_machine_cache(self) -> dict[str, Any]:
        self._call("clear_machine_cache")
        if self.machines_view["this"]["usedBy"]:
            raise UserError("A machine is using this one right now. Try again when it is done.", 409)
        self.machines_view["this"]["cacheBytes"] = 0
        return self._machines_out(True)

    def logs(self, source: str, tail: int) -> str:
        self._call("logs", source, tail)
        lines = self.logs_text.get(source, "").splitlines()
        return "\n".join(lines[-tail:]) + ("\n" if lines else "")

    def upstream(self) -> Optional[tuple[str, str]]:
        self._call("upstream")
        return self.upstream_value

    def resolve_model_for_api(self, requested: str) -> str:
        self._call("resolve_model_for_api", requested)
        if any(m["id"] == requested for m in self._models):
            return requested
        cur = self._current()
        return cur["id"] if cur else ""

    def quit(self) -> None:
        self._call("quit")
        self.quit_called = True

    async def shutdown(self) -> None:
        """Cancel fake generations (call at the end of a test)."""
        for chat_id in list(self._tasks):
            await self._cancel(chat_id)
        for sub in list(self.subscriptions):
            sub.close()
        if self._temp_dir is not None:
            shutil.rmtree(self._temp_dir, ignore_errors=True)
            self._temp_dir = None


# ---------------------------------------------------------------------------
# Echo upstream (stands in for llama-server)
# ---------------------------------------------------------------------------

ECHO_REQUESTS = web.AppKey("echo_requests", list)
ECHO_GATE = web.AppKey("echo_gate", asyncio.Event)
ECHO_CLIENT_GONE = web.AppKey("echo_client_gone", asyncio.Event)
ECHO_STREAMS = web.AppKey("echo_streams", list)  # the streaming requests that are waiting at the gate


async def echo_hung_up(app: web.Application, timeout: float = 3.0) -> bool:
    """Whether the echo server's client (the proxy) closed every waiting stream within
    ``timeout``. Waiting for this before opening the gate keeps a test from racing the proxy's
    own hang-up (the socket closes a moment after the proxy's client has its last byte)."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while True:
        if all(r.transport is None or r.transport.is_closing() for r in app[ECHO_STREAMS]):
            return True
        if loop.time() >= end:
            return False
        await asyncio.sleep(0.01)


def create_echo_app() -> web.Application:
    """An aiohttp app that records each request in ``app[ECHO_REQUESTS]`` and
    answers with it as JSON. It also sends ``Set-Cookie`` and
    ``Access-Control-Allow-Origin`` so tests can check that proxies drop them.

    ``POST /v1/chat/completions`` with ``"stream": true`` sends one SSE chunk,
    then waits for ``app[ECHO_GATE]`` before the rest (to test prompt flushing).
    If its client (the proxy) has hung up by then, it sets
    ``app[ECHO_CLIENT_GONE]`` instead (llama-server would stop generating).
    ``app[ECHO_STREAMS]``: the requests waiting at the gate (``echo_hung_up`` reads them).
    """
    app = web.Application(client_max_size=128 * 1024 * 1024)
    app[ECHO_REQUESTS] = []
    app[ECHO_GATE] = asyncio.Event()
    app[ECHO_CLIENT_GONE] = asyncio.Event()
    app[ECHO_STREAMS] = []

    async def handle(request: web.Request) -> web.StreamResponse:
        body = await request.read()
        try:
            parsed = json.loads(body) if body else None
        except ValueError:
            parsed = None
        record = {"method": request.method, "path": request.path, "raw_path": request.raw_path,
                  "query": dict(request.query), "headers": {k: v for k, v in request.headers.items()},
                  "header_names": [k.lower() for k in request.headers],
                  "body": body.decode("utf-8", "replace"), "json": parsed}
        request.app[ECHO_REQUESTS].append(record)
        extra = {"Set-Cookie": "upstream=1; Path=/", "Access-Control-Allow-Origin": "*",
                 "Access-Control-Allow-Credentials": "true", "X-Upstream": "echo"}
        if request.path == "/v1/chat/completions" and isinstance(parsed, dict) and parsed.get("stream"):
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", **extra})
            await resp.prepare(request)
            chunk = {"choices": [{"index": 0, "delta": {"content": "Hel"}}], "model": parsed.get("model")}
            await resp.write(f"data: {json.dumps(chunk)}\n\n".encode())
            request.app[ECHO_STREAMS].append(request)
            try:
                await request.app[ECHO_GATE].wait()
            except asyncio.CancelledError:  # aiohttp ends the handler of a client that hung up
                request.app[ECHO_CLIENT_GONE].set()
                raise
            if request.transport is None or request.transport.is_closing():
                request.app[ECHO_CLIENT_GONE].set()
                return resp
            chunk = {"choices": [{"index": 0, "delta": {"content": "lo"}}], "model": parsed.get("model")}
            try:
                await resp.write(f"data: {json.dumps(chunk)}\n\n".encode())
                await resp.write(b"data: [DONE]\n\n")
                await resp.write_eof()
            except ConnectionError:
                request.app[ECHO_CLIENT_GONE].set()
            return resp
        if request.path == "/":
            return web.Response(text="<!doctype html><title>Llama Chat</title>", content_type="text/html",
                                headers=extra)
        return web.json_response(record, headers=extra)

    app.router.add_route("*", "/{tail:.*}", handle)
    return app


def fake_wav(seconds: float, rate: int = 24000) -> bytes:
    """A quiet 330 Hz tone as a 16-bit mono WAV: what the fake Architect "says"."""
    import io
    import math
    import struct
    import wave

    n = max(1, int(seconds * rate))
    frames = b"".join(struct.pack("<h", int(3000 * math.sin(2 * math.pi * 330 * i / rate))) for i in range(n))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)
    return buf.getvalue()
