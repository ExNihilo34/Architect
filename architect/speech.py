"""Architect's speaking voice (Architect 2.2): text to speech on the PC, for voice conversations.

In a voice conversation the person talks (voice typing, architect.voice), Architect answers, and the
answer is read aloud sentence by sentence while it is still being written. The voice is made on
the PC; nothing goes to the internet.

* **The voices** are Kokoro (82 million parameters, one of the most natural voices that runs on an
  ordinary processor) for English and Chinese, and Piper voices for the other languages, both run
  with sherpa-onnx (a Python package inside Architect, no separate program). The models are
  downloaded once from sherpa-onnx's releases on GitHub into ``<data>/speech/``: Kokoro about
  334 MB, each other language 65 to 110 MB, fetched the first time it is needed.
* **A process of its own**: the voice is made in a child process (``Architect.exe --speak-worker
  <port>``), a small web server on 127.0.0.1 that answers ``POST /speak`` with a WAV file. A crash
  in the speech engine can't take Architect down with it, and making a sentence doesn't hold up the
  rest of Architect. It is started when a conversation begins and stopped after
  ``IDLE_STOP_SECONDS`` without use, which gives its memory back.
* **What is read aloud** is cleaned first (``speakable``): no Markdown marks, code, addresses or
  emoji, so the voice says what a person would say.
"""

from __future__ import annotations

import array
import asyncio
import contextlib
import io
import json
import logging
import os
import re
import secrets
import sys
import time
import unicodedata
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import aiohttp

from architect import engine as engine_mod
from architect import llamasrv, procutil
from architect.schema import Hardware, UserError
from architect.voice import Downloads

log = logging.getLogger(__name__)

_SOURCE_ROOT = str(Path(__file__).resolve().parent.parent)
WORKER_FLAG = "--speak-worker"
TOKEN_ENV = "ARCHITECT_SPEAK_TOKEN"
FAKE_ENV = "ARCHITECT_SPEAK_FAKE"  # tests: the worker makes a tone instead of speech (no sherpa-onnx needed)
RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models"

# -- the voices ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Pack:
    """One download: a folder of sherpa-onnx's TTS models."""

    name: str  # archive (without .tar.bz2) and folder name
    kind: str  # "kokoro" | "vits"
    mb: int
    sha256: str = ""
    model: str = "model.onnx"  # the .onnx file in it


KOKORO = Pack("kokoro-multi-lang-v1_0", "kokoro", 334,
              "60703707bc05ccd48d60e1eb723f38b07d6e474795a0b6a588d7220400e0f7a4")


@dataclass(frozen=True)
class SpeakVoice:
    id: str  # Settings.speakVoice
    name: str
    description: str
    sid: int  # speaker number in the Kokoro model
    accent: str  # "us" | "gb" (which pronunciation dictionary)
    gender: str  # "female" | "male"


# English voices (Kokoro v1.0 speaker numbers). The first is the default: a warm, calm, mature
# female voice, read a little unhurried (Settings.speakSpeed "unhurried").
SPEAK_VOICES: tuple[SpeakVoice, ...] = (
    SpeakVoice("af_heart", "Heart", "Warm and calm", 3, "us", "female"),
    SpeakVoice("bf_emma", "Emma", "Mature and measured, British", 21, "gb", "female"),
    SpeakVoice("af_nicole", "Nicole", "Soft and close", 6, "us", "female"),
    SpeakVoice("af_bella", "Bella", "Bright and lively", 2, "us", "female"),
    SpeakVoice("bf_isabella", "Isabella", "Gentle, British", 22, "gb", "female"),
    SpeakVoice("af_sarah", "Sarah", "Clear and friendly", 9, "us", "female"),
    SpeakVoice("am_michael", "Michael", "Steady and warm", 16, "us", "male"),
    SpeakVoice("bm_george", "George", "Mature, British", 26, "gb", "male"),
    SpeakVoice("am_fenrir", "Fenrir", "Deep and calm", 14, "us", "male"),
    SpeakVoice("bm_daniel", "Daniel", "Quiet and even, British", 24, "gb", "male"),
)
SPEAK_VOICE_IDS = tuple(v.id for v in SPEAK_VOICES)
SPEEDS = {"slow": 0.85, "unhurried": 0.92, "natural": 1.0, "brisk": 1.12}  # Settings.speakSpeed
SPEED_NAMES = {"slow": "Slow", "unhurried": "Unhurried", "natural": "Natural", "brisk": "Brisk"}
CHINESE_SID = 47  # zf_xiaoxiao

# Other languages: one Piper voice each (sherpa-onnx's vits-piper archives, checked to exist).
OTHER_VOICES: dict[str, tuple[str, str, int]] = {  # language -> (voice, name, about MB)
    "es": ("es_ES-davefx-medium", "Spanish", 65), "fr": ("fr_FR-siwis-medium", "French", 65),
    "de": ("de_DE-thorsten-high", "German", 111), "it": ("it_IT-paola-medium", "Italian", 65),
    "pt": ("pt_BR-faber-medium", "Portuguese", 65), "nl": ("nl_BE-nathalie-medium", "Dutch", 65),
    "sv": ("sv_SE-nst-medium", "Swedish", 65), "da": ("da_DK-talesyntese-medium", "Danish", 65),
    "no": ("no_NO-talesyntese-medium", "Norwegian", 65), "fi": ("fi_FI-harri-medium", "Finnish", 65),
    "pl": ("pl_PL-gosia-medium", "Polish", 65), "cs": ("cs_CZ-jirka-medium", "Czech", 65),
    "el": ("el_GR-rapunzelina-low", "Greek", 65), "tr": ("tr_TR-dfki-medium", "Turkish", 65),
    "ru": ("ru_RU-irina-medium", "Russian", 65), "uk": ("uk_UA-ukrainian_tts-medium", "Ukrainian", 77),
    "ar": ("ar_JO-kareem-medium", "Arabic", 65), "hi": ("hi_IN-pratham-medium", "Hindi", 65),
    "vi": ("vi_VN-vais1000-medium", "Vietnamese", 65), "id": ("id_ID-news_tts-medium", "Indonesian", 65),
    "ro": ("ro_RO-mihai-medium", "Romanian", 65), "hu": ("hu_HU-anna-medium", "Hungarian", 65),
}
SPOKEN_LANGUAGES = ("en", "zh", *OTHER_VOICES)  # what Architect can say aloud


def other_pack(language: str) -> Optional[Pack]:
    found = OTHER_VOICES.get(language)
    if not found:
        return None
    voice, _name, mb = found
    return Pack(f"vits-piper-{voice}", "vits", mb, "", f"{voice}.onnx")


def voice_by_id(vid: str) -> SpeakVoice:
    return next((v for v in SPEAK_VOICES if v.id == vid), SPEAK_VOICES[0])


# -- limits ---------------------------------------------------------------------------------------

MAX_TEXT = 1200  # characters in one request (the apps send a sentence or two)
IDLE_STOP_SECONDS = 600.0
START_TIMEOUT = 60.0
SPEAK_TIMEOUT = 90.0

MSG_OFF = "Voice conversations are switched off. Switch them on in Settings → Voice."
MSG_NOT_READY = "Architect's voice needs a one-time download first. Start it from Settings → Voice."
MSG_NO_LANGUAGE = "Architect has no voice for that language yet, so it answers in writing."
MSG_UNAVAILABLE = "Architect's voice isn't available on this computer (the speech engine is missing)."
MSG_CRASHED = "Architect's voice stopped unexpectedly. It starts again with the next sentence."


# ---------------------------------------------------------------------------
# What is read aloud
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"```.*?(?:```|$)", re.S)
_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_URL_RE = re.compile(r"https?://\S+|www\.\S+")
_MARKS_RE = re.compile(r"(\*\*|__|\*|_|~~|`)(?=\S)|(?<=\S)(\*\*|__|\*|_|~~|`)")
_LINE_START_RE = re.compile(r"^\s{0,3}(?:#{1,6}\s+|>\s?|[-*+]\s+|\d+[.)]\s+)", re.M)
_TABLE_RULE_RE = re.compile(r"^\s*\|?\s*:?-{2,}.*$", re.M)
_ARTIFACT_RE = re.compile(r"^\s*Artifact:\s*.*$", re.M | re.I)


def speakable(text: str) -> str:
    """``text`` (Markdown, as the model writes it) as a person would read it aloud."""
    t = text or ""
    t = _FENCE_RE.sub(" ", t)
    t = _ARTIFACT_RE.sub(" ", t)
    t = _LINK_RE.sub(lambda m: m.group(1), t)
    t = _URL_RE.sub("a link", t)
    t = _TABLE_RULE_RE.sub(" ", t)
    t = _LINE_START_RE.sub("", t)
    t = t.replace("|", ", ")
    t = _MARKS_RE.sub("", t)
    t = t.replace("&", " and ") if re.search(r"\s&\s", t) else t
    # Emoji and other pictures are not read out ("smiling face with...").
    t = "".join(ch for ch in t if not (unicodedata.category(ch) in ("So", "Cs") or 0x1F000 <= ord(ch) <= 0x1FAFF))
    t = re.sub(r"\s*\n\s*", " ", t)
    t = re.sub(r"\s{2,}", " ", t)
    t = re.sub(r"\s+([,.;:!?])", r"\1", t)
    t = re.sub(r"(,\s*){2,}", ", ", t)
    return t.strip(" ,")


def wav_from_floats(samples: Any, rate: int) -> bytes:
    """16-bit mono WAV of float samples in -1..1."""
    pcm = array.array("h", (max(-32768, min(32767, int(x * 32767))) for x in samples))
    if sys.byteorder != "little":
        pcm.byteswap()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(rate))
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


# ---------------------------------------------------------------------------
# The worker process
# ---------------------------------------------------------------------------


class _Engine:
    """sherpa-onnx's text to speech, one model at a time per kind (two kept loaded)."""

    def __init__(self, threads: int):
        self.threads = threads
        self.cache: dict[tuple, Any] = {}

    def _load(self, kind: str, folder: Path, model: str, accent: str) -> Any:
        key = (kind, str(folder), model, accent)
        tts = self.cache.get(key)
        if tts is not None:
            return tts
        import sherpa_onnx  # noqa: PLC0415 - only the worker loads it

        if kind == "kokoro":
            lexicons = {"us": "lexicon-us-en.txt", "gb": "lexicon-gb-en.txt",
                        "zh": "lexicon-us-en.txt,lexicon-zh.txt"}[accent]
            lex = ",".join(str(folder / name) for name in lexicons.split(","))
            fsts = ",".join(str(folder / f) for f in ("date-zh.fst", "phone-zh.fst", "number-zh.fst")
                            if (folder / f).is_file()) if accent == "zh" else ""
            model_cfg = sherpa_onnx.OfflineTtsModelConfig(
                kokoro=sherpa_onnx.OfflineTtsKokoroModelConfig(
                    model=str(folder / model), voices=str(folder / "voices.bin"), tokens=str(folder / "tokens.txt"),
                    lexicon=lex, data_dir=str(folder / "espeak-ng-data"), dict_dir=str(folder / "dict")),
                num_threads=self.threads, provider="cpu")
            cfg = sherpa_onnx.OfflineTtsConfig(model=model_cfg, rule_fsts=fsts, max_num_sentences=1)
        else:
            model_cfg = sherpa_onnx.OfflineTtsModelConfig(
                vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                    model=str(folder / model), tokens=str(folder / "tokens.txt"),
                    data_dir=str(folder / "espeak-ng-data")),
                num_threads=self.threads, provider="cpu")
            cfg = sherpa_onnx.OfflineTtsConfig(model=model_cfg, max_num_sentences=1)
        tts = sherpa_onnx.OfflineTts(cfg)
        same_kind = [k for k in self.cache if k[0] == kind]
        for k in same_kind:  # one model of each kind stays loaded
            self.cache.pop(k, None)
        self.cache[key] = tts
        return tts

    def speak(self, req: dict[str, Any]) -> bytes:
        folder = Path(str(req["folder"]))
        tts = self._load(str(req["kind"]), folder, str(req.get("model") or "model.onnx"),
                         str(req.get("accent") or "us"))
        text = str(req.get("text") or "")
        if not text.strip():
            return wav_from_floats([], tts.sample_rate)
        audio = tts.generate(text, sid=int(req.get("sid") or 0), speed=float(req.get("speed") or 1.0))
        return wav_from_floats(audio.samples, audio.sample_rate)


class _FakeEngine:
    """For tests: a short tone per word, so a test can count what was "said"."""

    def speak(self, req: dict[str, Any]) -> bytes:
        import math

        words = len(str(req.get("text") or "").split())
        rate = 24000
        out: list[float] = []
        for _ in range(words):
            out += [0.3 * math.sin(2 * math.pi * 440 * i / rate) for i in range(int(rate * 0.1))]
            out += [0.0] * int(rate * 0.05)
        return wav_from_floats(out, rate)


def run_worker(argv: list[str]) -> int:
    """``--speak-worker <port>``: serve ``POST /speak`` on 127.0.0.1:<port> until killed.
    Every request needs the header ``X-Architect-Token`` with ``$ARCHITECT_SPEAK_TOKEN``."""
    from http.server import BaseHTTPRequestHandler, HTTPServer

    port = int(argv[1]) if len(argv) > 1 else 0
    token = os.environ.get(TOKEN_ENV, "")
    threads = int(os.environ.get("ARCHITECT_SPEAK_THREADS", "4") or 4)
    engine: Any = _FakeEngine() if os.environ.get(FAKE_ENV) == "1" else _Engine(max(1, min(8, threads)))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a: Any) -> None:  # quiet
            pass

        def _reply(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _allowed(self) -> bool:
            return bool(token) and secrets.compare_digest(self.headers.get("X-Architect-Token", ""), token)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health" and self._allowed():
                self._reply(200, b'{"status":"ok"}', "application/json")
            else:
                self._reply(404, b"{}", "application/json")

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/speak" or not self._allowed():
                self._reply(404, b"{}", "application/json")
                return
            try:
                size = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(min(size, 64_000)).decode("utf-8"))
                body = engine.speak(req)
            except Exception as e:  # noqa: BLE001 - reported to Architect, the worker goes on
                self._reply(500, json.dumps({"error": f"{type(e).__name__}: {e}"[:500]}).encode(), "application/json")
                return
            self._reply(200, body, "audio/wav")

    server = HTTPServer(("127.0.0.1", port), Handler)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


def worker_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, WORKER_FLAG]
    return [sys.executable, "-m", "architect", WORKER_FLAG]


def engine_available() -> bool:
    """sherpa-onnx can be loaded in this program (it is inside Architect.exe; from source it must be
    installed)."""
    if os.environ.get(FAKE_ENV) == "1":
        return True
    import importlib.util

    try:
        return importlib.util.find_spec("sherpa_onnx") is not None
    except (ImportError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Speech: the downloads, the worker, requests
# ---------------------------------------------------------------------------


class Speech(Downloads):
    """Architect's voice for the whole app. ``settings()`` returns the current settings."""

    def __init__(self, root: Path, temp_dir: Path, *, settings: Callable[[], dict], hardware: Callable[[], Hardware],
                 changed: Callable[[], None], log_sink: Any,
                 session_factory: Optional[Callable[[], aiohttp.ClientSession]] = None,
                 base_url: str = RELEASES, command: Optional[list[str]] = None):
        self.root = Path(root)
        self.temp_dir = Path(temp_dir)
        self.settings = settings
        self.hardware = hardware
        self.changed = changed
        self.log = log_sink
        self.base_url = base_url.rstrip("/")
        self.command = list(command) if command else None
        self._session_factory = session_factory or (lambda: aiohttp.ClientSession(trust_env=True))
        self.retry_delay = 1.0
        self.download_retries = 4
        self.idle_stop = IDLE_STOP_SECONDS
        self._install: dict[str, Any] = {}
        self._install_task: Optional[asyncio.Task] = None
        self._installing: list[str] = []  # pack names being downloaded
        self._progress_at = 0.0
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._job: Optional[procutil.Job] = None
        self._port = 0
        self._token = ""
        self._lock = asyncio.Lock()
        self._speak_lock = asyncio.Lock()
        self._http: Optional[aiohttp.ClientSession] = None
        self._last_use = time.monotonic()
        self._idle_task: Optional[asyncio.Task] = None
        self._closed = False
        self._available = engine_available()

    # -- what is there ------------------------------------------------------------------------

    def _folder(self, pack: Pack) -> Path:
        return self.root / pack.name

    def has(self, pack: Pack) -> bool:
        return (self._folder(pack) / pack.model).is_file() and (self._folder(pack) / "tokens.txt").is_file()

    def _voice(self) -> SpeakVoice:
        return voice_by_id(str(self.settings().get("speakVoice") or ""))

    def _speed(self, name: str = "") -> float:
        return SPEEDS.get(name or str(self.settings().get("speakSpeed") or ""), SPEEDS["unhurried"])

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def status(self) -> dict[str, Any]:
        """Status.speech."""
        s = self.settings()
        v = self._voice()
        out: dict[str, Any] = {
            "enabled": s.get("talk") is not False, "voice": v.id, "speed": str(s.get("speakSpeed") or "unhurried"),
            "running": self.running,
            "voices": [{"id": x.id, "name": x.name, "description": x.description, "accent": x.accent,
                        "gender": x.gender} for x in SPEAK_VOICES],
            "languages": [lang for lang in SPOKEN_LANGUAGES if lang in ("en", "zh") or self.has(other_pack(lang))],
        }
        if not self._available:
            out.update(state="unavailable", message=MSG_UNAVAILABLE)
            return out
        if self._install_task is not None and not self._install_task.done():
            out.update(state="installing", progress=round(float(self._install.get("progress", 0.0)), 4),
                       message=str(self._install.get("message", "Getting Architect's voice ready…")))
            return out
        if not self.has(KOKORO):
            out.update(state="missing", downloadMB=KOKORO.mb)
            if self._install.get("error"):
                out.update(state="failed", message=str(self._install["error"]))
            return out
        out["state"] = "ready"
        if self._install.get("error"):
            out["message"] = str(self._install["error"])  # e.g. a language voice that didn't download
        return out

    # -- downloads ------------------------------------------------------------------------------

    def install(self, language: str = "") -> None:
        """Download Kokoro (if missing) and the voice for ``language`` (if it needs one)."""
        if self._closed:
            return
        if not self._available:
            raise UserError(MSG_UNAVAILABLE, 409)
        if self._install_task is not None and not self._install_task.done():
            return
        packs = [] if self.has(KOKORO) else [KOKORO]
        extra = other_pack(language)
        if extra is not None and not self.has(extra):
            packs.append(extra)
        if not packs:
            return
        self._installing = [p.name for p in packs]
        self._install = {"progress": 0.0, "message": "Getting Architect's voice ready…"}
        self._install_task = asyncio.ensure_future(self._run_install(packs))
        self.changed()

    async def cancel_install(self) -> None:
        task = self._install_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._install = {}
        self.changed()

    async def _run_install(self, packs: list[Pack]) -> None:
        try:
            await asyncio.to_thread(self._ensure_dirs)
            total = sum(p.mb for p in packs) * 1024 * 1024
            await asyncio.to_thread(self._check_space, total * 3)
            done = 0
            for p in packs:
                label = "Architect's voice" if p.kind == "kokoro" else "a voice for another language"
                archive = self.temp_dir / f"{p.name}.tar.bz2"
                await self._download(f"{self.base_url}/{p.name}.tar.bz2", archive, 0,
                                     f"sha256:{p.sha256}" if p.sha256 else "", label, done, total)
                done += p.mb * 1024 * 1024
                self._install = {"progress": min(1.0, done / total), "message": "Unpacking…"}
                self.changed()
                await asyncio.to_thread(self._unpack, archive, p)
            self._install = {}
        except asyncio.CancelledError:
            self._install = {}
            raise
        except UserError as e:
            self._install = {"error": e.message}
        except Exception:  # noqa: BLE001
            log.exception("downloading Architect's voice failed")
            self._install = {"error": "Getting Architect's voice ready failed. Details are in the log."}
        finally:
            self._installing = []
            self.changed()

    def _ensure_dirs(self) -> None:
        for d in (self.root, self.temp_dir):
            d.mkdir(parents=True, exist_ok=True)

    def _unpack(self, archive: Path, pack: Pack) -> None:
        final = self._folder(pack)
        partial = self.root / f"{pack.name}.partial"
        engine_mod._rmtree_quiet(partial)
        partial.mkdir(parents=True)
        try:
            try:
                engine_mod.extract_archive(archive, partial)
            except engine_mod._UnsafeArchive as e:
                raise UserError("The voice download contains files in unsafe places, so Architect did not use it.",
                                502) from e
            except Exception as e:  # noqa: BLE001 - damaged archive
                if isinstance(e, OSError):
                    raise UserError(f"Architect couldn't unpack the voice ({e.strerror or e}).", 507) from e
                raise UserError("The voice download was damaged. Please try again.", 502) from e
            engine_mod.flatten(partial)
            if not (partial / pack.model).is_file() or not (partial / "tokens.txt").is_file():
                raise UserError("The voice download is missing its model. Please try again later.", 502)
            engine_mod._activate(partial, final)
        finally:
            engine_mod._rmtree_quiet(partial)
            with contextlib.suppress(OSError):
                archive.unlink()

    async def remove(self) -> None:
        await self.cancel_install()
        await self._stop_worker()
        await asyncio.to_thread(engine_mod._rmtree_quiet, self.root)
        self._install = {}
        self.changed()

    # -- the worker -----------------------------------------------------------------------------

    def _http_session(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(trust_env=False)
        return self._http

    async def _ensure_worker(self) -> None:
        async with self._lock:
            if self.running:
                return
            await self._stop_worker_locked()
            self._port = llamasrv._any_free_port()
            self._token = secrets.token_hex(16)
            env = dict(os.environ)
            env[TOKEN_ENV] = self._token
            cores = int((self.hardware() or {}).get("cores") or 4)
            env["ARCHITECT_SPEAK_THREADS"] = str(max(2, min(6, cores - 2)))
            cmd = [*(self.command or worker_command()), str(self._port)]
            if self.command is None and not getattr(sys, "frozen", False):
                env["PYTHONPATH"] = _SOURCE_ROOT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
            self.log.write(f"[architect] Starting Architect's voice on port {self._port}")
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL, env=env, **procutil.hidden_kwargs())
            except OSError as e:
                raise UserError(f"Architect couldn't start its voice ({e.strerror or e}).", 503) from e
            self._job = procutil.Job(kill_on_close=True)
            with contextlib.suppress(Exception):
                self._job.assign(self._proc.pid)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + START_TIMEOUT
            while True:
                if not self.running:
                    code = self._proc.returncode if self._proc else None
                    self._proc = None
                    raise UserError(f"Architect's voice stopped while starting (exit code {code}).", 503)
                try:
                    async with self._http_session().get(
                            f"http://127.0.0.1:{self._port}/health", headers={"X-Architect-Token": self._token},
                            timeout=aiohttp.ClientTimeout(total=2)) as r:
                        if r.status == 200:
                            break
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                    pass
                if loop.time() > deadline:
                    await self._stop_worker_locked()
                    raise UserError("Architect's voice didn't start in time. Please try again.", 504)
                await asyncio.sleep(0.1)
            self.log.write("[architect] Architect's voice is ready")
            self.changed()
        self._schedule_idle_stop()

    async def _stop_worker(self) -> None:
        async with self._lock:
            await self._stop_worker_locked()

    async def _stop_worker_locked(self) -> None:
        proc, self._proc = self._proc, None
        job, self._job = self._job, None
        if job is not None:
            with contextlib.suppress(Exception):
                job.terminate()
            with contextlib.suppress(Exception):
                job.close()
        if proc is not None:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(procutil.wait_exit(proc), 10)
            self.log.write("[architect] Architect's voice stopped")
            self.changed()

    def _schedule_idle_stop(self) -> None:
        self._last_use = time.monotonic()
        if self._idle_task is None or self._idle_task.done():
            self._idle_task = asyncio.ensure_future(self._idle_loop())

    async def _idle_loop(self) -> None:
        while not self._closed:
            await asyncio.sleep(min(30.0, max(0.05, self.idle_stop / 4)))
            if not self.running:
                return
            if time.monotonic() - self._last_use >= self.idle_stop:
                await self._stop_worker()
                return

    def settings_changed(self) -> None:
        self.changed()

    # -- speaking -------------------------------------------------------------------------------

    def _plan(self, voice: str, language: str) -> dict[str, Any]:
        """What makes the voice for ``language`` ("" = English or the person's chosen voice)."""
        lang = (language or "").lower()[:2]
        v = voice_by_id(voice) if voice in SPEAK_VOICE_IDS else self._voice()
        if lang in ("", "en", "au") or lang not in SPOKEN_LANGUAGES:
            if lang and lang not in SPOKEN_LANGUAGES:
                raise UserError(MSG_NO_LANGUAGE, 422)
            return {"pack": KOKORO, "sid": v.sid, "accent": v.accent}
        if lang == "zh":
            return {"pack": KOKORO, "sid": CHINESE_SID, "accent": "zh"}
        pack = other_pack(lang)
        assert pack is not None
        return {"pack": pack, "sid": 0, "accent": ""}

    async def speak(self, text: str, *, voice: str = "", language: str = "", speed: str = "",
                    clean: bool = True) -> bytes:
        """A WAV file of ``text`` read aloud. ``voice``: one of SPEAK_VOICE_IDS (default: the
        setting); ``language``: the language of the text ("" = English); ``speed``: a key of
        SPEEDS (default: the setting)."""
        if self._closed:
            raise UserError(MSG_CRASHED, 503)
        if self.settings().get("talk") is False:
            raise UserError(MSG_OFF, 409)
        if not self._available:
            raise UserError(MSG_UNAVAILABLE, 409)
        said = speakable(text) if clean else (text or "").strip()
        if len(said) > MAX_TEXT:
            raise UserError(f"That is too much to say at once (at most {MAX_TEXT} characters).", 413)
        plan = self._plan(voice, language)
        pack: Pack = plan["pack"]
        if not self.has(pack):
            if pack is KOKORO:
                raise UserError(MSG_NOT_READY, 409)
            self.install(language)  # the first time a language is heard: fetch its voice
            raise UserError(f"Architect is getting a {OTHER_VOICES[language[:2]][1]} voice ready (about "
                            f"{pack.mb} MB). Until then it answers in writing.", 409)
        await self._ensure_worker()
        req = {"folder": str(self._folder(pack)), "kind": pack.kind, "model": pack.model, "sid": plan["sid"],
               "accent": plan["accent"], "speed": self._speed(speed), "text": said}
        async with self._speak_lock:
            self._last_use = time.monotonic()
            try:
                async with self._http_session().post(
                        f"http://127.0.0.1:{self._port}/speak", json=req, headers={"X-Architect-Token": self._token},
                        timeout=aiohttp.ClientTimeout(total=SPEAK_TIMEOUT)) as r:
                    body = await r.read()
                    if r.status != 200:
                        log.warning("Architect's voice failed: %s", body[:300])
                        raise UserError("Architect couldn't say that. Please try again.", 502)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                await self._stop_worker()
                raise UserError(MSG_CRASHED, 503) from e
            finally:
                self._last_use = time.monotonic()
        return body

    async def warm(self) -> None:
        """Start the worker and load the voice (a conversation is starting)."""
        if not self._available or not self.has(KOKORO) or self.settings().get("talk") is False:
            return
        with contextlib.suppress(UserError):
            await self.speak(".", clean=False)

    async def close(self) -> None:
        self._closed = True
        for t in (self._install_task, self._idle_task):
            if t is not None and not t.done():
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
        await self._stop_worker()
        if self._http is not None:
            with contextlib.suppress(Exception):
                await self._http.close()
