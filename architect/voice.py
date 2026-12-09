"""Voice typing (Architect 2.2): speech to text on the PC, with whisper.cpp.

The person speaks into the message box (the web app on the PC or a phone, or the iPhone app). The
device records 16 kHz mono audio and sends it to the PC about once a second; Architect writes down
what was said and sends the text back while the person is still talking. Nothing leaves the PC.

* **The recognizer** is whisper.cpp's ``whisper-server``, downloaded once from the GitHub releases
  of ggml-org/whisper.cpp (Windows: the CUDA build on an NVIDIA graphics card, else the CPU build
  with OpenBLAS), with a Whisper model from huggingface.co/ggerganov/whisper.cpp. Both live in
  ``<data>/voice/`` and belong to no chat model. Architect starts the program when someone begins to
  speak and stops it after ``IDLE_STOP_SECONDS`` without use, so its graphics memory is free again
  for llama.cpp. A graphics card build that can't start on the card (too little free memory) is
  started again on the processor.
* **Long speech**: Whisper reads at most 30 seconds at a time, so a dictation is written down in
  pieces. Every pass transcribes the part not yet fixed (the "tail"); once the tail is longer than
  ``CUT_AFTER`` seconds, the audio up to a pause (found by loudness, see ``find_cut``) is written
  down once more as final text and fixed, and only the rest stays open. The text fixed so far is
  given to Whisper as a prompt, so punctuation and spelling carry on.
* **Silence** is never sent to Whisper (it tends to invent "Thank you." for silence), and the
  usual invented phrases and noise tags are removed from what it writes (``clean_text``).

``Voice`` holds all of it: the install, the program, and the dictation sessions of every device.
"""

from __future__ import annotations

import array
import asyncio
import contextlib
import hashlib
import io
import json
import logging
import math
import os
import platform as _platform
import re
import secrets
import shutil
import sys
import time
import wave
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import aiohttp

from architect import __version__, procutil
from architect import engine as engine_mod
from architect import llamasrv
from architect.schema import VOICE_DEVICES, VOICE_LANGUAGES, VOICE_QUALITIES, Hardware, UserError

log = logging.getLogger(__name__)

USER_AGENT = f"Architect/{__version__}"
RATE = 16_000  # samples per second (what Whisper reads)
BYTES_PER_SECOND = RATE * 2  # 16-bit mono

# -- what can be chosen ------------------------------------------------------------------------

QUALITIES = VOICE_QUALITIES  # Settings.voiceQuality
DEVICES = VOICE_DEVICES  # Settings.voiceDevice
QUALITY_NAMES = {"fast": "Fast", "balanced": "Balanced", "best": "Best"}
# Settings.voiceLanguage: "auto" (Whisper detects it) or one of these ISO 639-1 codes.
LANGUAGES = {
    "en": "English", "es": "Spanish", "fr": "French", "de": "German", "it": "Italian", "pt": "Portuguese",
    "nl": "Dutch", "sv": "Swedish", "da": "Danish", "no": "Norwegian", "fi": "Finnish", "pl": "Polish",
    "cs": "Czech", "el": "Greek", "tr": "Turkish", "ru": "Russian", "uk": "Ukrainian", "ar": "Arabic",
    "he": "Hebrew", "hi": "Hindi", "ja": "Japanese", "ko": "Korean", "zh": "Chinese", "vi": "Vietnamese",
    "th": "Thai", "id": "Indonesian", "ms": "Malay", "tl": "Tagalog", "ro": "Romanian", "hu": "Hungarian",
}
LANGUAGE_CHOICES = VOICE_LANGUAGES
assert set(LANGUAGE_CHOICES) == {"auto", *LANGUAGES}


@dataclass(frozen=True)
class ModelFile:
    name: str  # file name on Hugging Face
    mb: int  # about this many megabytes (shown before the download; the real size comes from the server)


# Quality -> (English-only model, any-language model). The English-only ones are a little better
# at English for their size; "best" (large-v3-turbo) is one model for every language.
MODELS: dict[str, tuple[ModelFile, ModelFile]] = {
    "fast": (ModelFile("ggml-base.en-q8_0.bin", 82), ModelFile("ggml-base-q8_0.bin", 82)),
    "balanced": (ModelFile("ggml-small.en-q8_0.bin", 264), ModelFile("ggml-small-q8_0.bin", 264)),
    "best": (ModelFile("ggml-large-v3-turbo-q5_0.bin", 574), ModelFile("ggml-large-v3-turbo-q5_0.bin", 574)),
}
# Tests and the real-engine check may ask for the tiny model (never offered in Settings).
TEST_MODEL = ModelFile("ggml-tiny.en-q5_1.bin", 32)
TEST_MODEL_ENV = "ARCHITECT_VOICE_TINY"
# A whisper-server program to use instead of downloading one (development, tests).
SERVER_ENV = "ARCHITECT_WHISPER_SERVER"

GITHUB_API = "https://api.github.com"
WHISPER_REPO = "ggml-org/whisper.cpp"
HF_BASE = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main"
CUDA_BUILD_MB = 653  # about this big (the CUDA build carries NVIDIA's libraries)
CPU_BUILD_MB = 21

# -- how dictation behaves ---------------------------------------------------------------------

CUT_AFTER = 12.0  # seconds of open audio after which a pause is looked for, to fix the text before it
FORCE_CUT = 24.0  # ... and after which the text is fixed even without a pause (Whisper reads 30 s)
KEEP_OPEN = 1.5  # seconds at the end that are never cut off (the person may still be in a word)
FRAME = 480  # samples per loudness frame (30 ms)
MIN_PAUSE_FRAMES = 8  # a pause to cut at lasts at least 240 ms
MIN_SPEECH_FRAMES = 6  # less loud audio than 180 ms is not sent to Whisper at all
MIN_SPEECH_LEVEL = 180.0  # RMS of 16-bit samples below which a frame is never speech
PROMPT_CHARS = 220  # characters of the fixed text given to Whisper as its prompt
LOCK_LANGUAGE_AFTER = 4.0  # seconds of speech after which a detected language is kept for the session
MAX_SESSION_SECONDS = 30 * 60  # one dictation can be 30 minutes long
MAX_CHUNK_SECONDS = 25  # audio in one request
MAX_SESSIONS = 4  # dictations open at once (all devices)
SESSION_IDLE_SECONDS = 120.0  # a dictation without audio for this long is dropped
IDLE_STOP_SECONDS = 600.0  # whisper-server stops after 10 minutes without dictation
START_TIMEOUT = 120.0  # seconds for whisper-server to load its model
INFERENCE_TIMEOUT = 120.0
PASS_WAIT = 25.0  # a request with audio waits at most this long for the text
DOWNLOAD_CHUNK = 256 * 1024

MSG_OFF = "Voice typing is switched off. Switch it on in Settings → Voice."
MSG_NOT_READY = "Voice typing needs a one-time download first. Start it from the microphone button or Settings → Voice."
MSG_SESSION_GONE = "That dictation has ended. Press the microphone to start again."
MSG_TOO_MANY = "Too many dictations are open at once. Finish one on another device first."
MSG_TOO_LONG = "A dictation can be at most 30 minutes long. Press ✓ to keep what you said, then start a new one."
MSG_UNAVAILABLE = ("Voice typing isn't available for this computer yet: whisper.cpp has no ready-made program "
                   "for it.")
MSG_NO_NVIDIA = "Voice typing can only use NVIDIA graphics cards. Choose Processor or Automatic in Settings → Voice."
MSG_CRASHED = "Voice typing stopped unexpectedly. Press the microphone to try again."


# ---------------------------------------------------------------------------
# Choices
# ---------------------------------------------------------------------------


def has_nvidia(hw: Hardware) -> bool:
    return any(isinstance(g, dict) and g.get("vendor") == "nvidia" and not g.get("integrated")
               for g in (hw or {}).get("gpus") or [])


def resolve_device(setting: str, hw: Hardware) -> str:
    """"gpu" or "cpu" for Settings.voiceDevice on this hardware."""
    if setting == "cpu":
        return "cpu"
    if setting == "gpu":
        return "gpu"
    if any(isinstance(g, dict) and g.get("vendor") == "apple" for g in (hw or {}).get("gpus") or []):
        return "gpu"  # Apple silicon: whisper.cpp's Metal build
    return "gpu" if has_nvidia(hw) else "cpu"


def mac_bundled_server(executable: str = sys.executable) -> Optional[Path]:
    """whisper-server on a Mac: the one inside Architect.app (``Contents/Resources/whisper``,
    built by CI with Metal), else one from Homebrew (``brew install whisper-cpp``)."""
    exe = Path(executable)
    for parent in exe.parents:
        if parent.suffix == ".app":
            p = parent / "Contents" / "Resources" / "whisper" / "whisper-server"
            if p.is_file():
                return p
            break
    for p in (Path("/opt/homebrew/bin/whisper-server"), Path("/usr/local/bin/whisper-server")):
        if p.is_file() and os.access(p, os.X_OK):
            return p
    return None


def resolve_quality(setting: str, device: str, hw: Hardware) -> str:
    """The quality "auto" stands for: the best model on a graphics card; on the processor a
    model that keeps up while the person talks."""
    if setting in MODELS:
        return setting
    if device == "gpu":
        return "best"
    threads = int((hw or {}).get("threads") or (hw or {}).get("cores") or 0)
    return "balanced" if threads >= 8 else "fast"


def model_for(quality: str, language: str) -> ModelFile:
    if os.environ.get(TEST_MODEL_ENV, "").strip() == "1":
        return TEST_MODEL
    english, anything = MODELS[quality]
    return english if language == "en" else anything


# ---------------------------------------------------------------------------
# whisper.cpp releases
# ---------------------------------------------------------------------------

_CUDA_ASSET_RE = re.compile(r"^whisper-(?:bin-win-cuda|cublas)-(\d+(?:\.\d+)*)-(?:bin-)?x64\.zip$")


@dataclass
class Build:
    tag: str
    kind: str  # "cuda" | "cpu"
    asset: engine_mod.Asset
    cuda: tuple[int, ...] = ()


def _os_arch(platform: str, machine: str) -> tuple[str, str]:
    os_key = "win" if platform.startswith("win") else "linux" if platform.startswith("linux") else ""
    m = (machine or "").lower()
    arch = "arm64" if m in ("arm64", "aarch64") else "x64" if m in ("amd64", "x86_64", "x64") else ""
    return os_key, arch


def _ver(text: str) -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in text.split("."))
    except ValueError:
        return ()


def _cuda_ok(build: tuple[int, ...], driver: str) -> bool:
    """The driver runs programs built with this CUDA version (same major, not newer)."""
    have = _ver(driver or "")
    if not have:
        return build[:1] == (12,)  # unknown driver: CUDA 12 runs on drivers of the last years
    return build[:1] == have[:1] and build[:2] <= have[:2] or build[:1] < have[:1] and build[:1] >= (12,)


def pick_build(data: Any, kind: str, hw: Hardware, platform: str = sys.platform,
               machine: str = _platform.machine()) -> Build:
    """The newest release of whisper.cpp with a complete build of ``kind`` ("cuda" or "cpu")
    for this computer. Raises UserError when there is none."""
    os_key, arch = _os_arch(platform, machine)
    if not os_key or not arch:
        raise UserError(MSG_UNAVAILABLE, 501)
    if kind == "cuda" and (os_key != "win" or arch != "x64"):
        raise UserError(MSG_UNAVAILABLE, 501)
    driver = ""
    for g in (hw or {}).get("gpus") or []:
        if isinstance(g, dict) and g.get("vendor") == "nvidia" and g.get("cuda"):
            driver = str(g["cuda"])
            break
    if not isinstance(data, list):
        raise UserError("GitHub sent an answer Architect couldn't read. Please try again later.", 502)
    for rel in data:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        tag = rel.get("tag_name")
        if not isinstance(tag, str) or not tag:
            continue
        assets = engine_mod._parse_assets(rel.get("assets"))
        by_name = {a.name: a for a in assets}
        if kind == "cuda":
            found: list[tuple[tuple[int, ...], engine_mod.Asset]] = []
            for a in assets:
                m = _CUDA_ASSET_RE.match(a.name)
                if m and _cuda_ok(_ver(m.group(1)), driver):
                    found.append((_ver(m.group(1)), a))
            if found:
                found.sort(key=lambda x: x[0], reverse=True)
                return Build(tag, "cuda", found[0][1], found[0][0])
            continue
        names = {("win", "x64"): ("whisper-blas-bin-x64.zip", "whisper-bin-x64.zip"),
                 ("win", "arm64"): ("whisper-bin-win-cpu-arm64.zip",),
                 ("linux", "x64"): ("whisper-bin-ubuntu-x64.tar.gz",),
                 ("linux", "arm64"): ("whisper-bin-ubuntu-arm64.tar.gz",)}[(os_key, arch)]
        for n in names:
            if n in by_name:
                return Build(tag, "cpu", by_name[n])
    if kind == "cuda":
        raise UserError("whisper.cpp has no graphics card build that works with your NVIDIA driver. Update the "
                        "driver, or choose Processor in Settings → Voice.", 502)
    raise UserError("GitHub lists no ready whisper.cpp download for this PC right now. Please try again later.", 502)


def server_name(platform: str = sys.platform) -> str:
    return "whisper-server.exe" if platform.startswith("win") else "whisper-server"


def find_server(folder: Path, platform: str = sys.platform) -> Optional[Path]:
    name = server_name(platform)
    direct = folder / name
    if direct.is_file():
        return direct
    for p in sorted(folder.rglob(name)):
        if p.is_file():
            return p
    return None


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------


def wav_bytes(pcm: bytes) -> bytes:
    """16 kHz mono 16-bit PCM wrapped in a WAV file."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm[: len(pcm) - len(pcm) % 2])
    return buf.getvalue()


def _samples(pcm: bytes) -> array.array:
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    if sys.byteorder != "little":
        a.byteswap()
    return a


def frame_levels(pcm: bytes) -> list[float]:
    """Loudness (RMS) of every 30 ms frame."""
    s = _samples(pcm)
    out: list[float] = []
    for i in range(0, len(s) - FRAME + 1, FRAME):
        chunk = s[i:i + FRAME]
        out.append(math.sqrt(sum(x * x for x in chunk) / FRAME))
    return out


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    v = sorted(values)
    return v[min(len(v) - 1, max(0, int(round(p * (len(v) - 1)))))]


def speech_threshold(floor: float) -> float:
    return max(MIN_SPEECH_LEVEL, floor * 2.5)


def find_cut(levels: list[float], threshold: float, earliest: float, latest: float) -> Optional[int]:
    """Frame index in the middle of the longest pause (``MIN_PAUSE_FRAMES`` quiet frames or more)
    between ``earliest`` and ``latest`` seconds; the later of two equally long pauses. None when
    there is no pause."""
    lo = max(0, int(earliest * RATE / FRAME))
    hi = min(len(levels), int(latest * RATE / FRAME))
    best: Optional[tuple[int, int]] = None  # (length, middle)
    run_start = -1
    for i in range(lo, hi + 1):
        quiet = i < hi and levels[i] < threshold
        if quiet and run_start < 0:
            run_start = i
        elif not quiet and run_start >= 0:
            length = i - run_start
            if length >= MIN_PAUSE_FRAMES and (best is None or length >= best[0]):
                best = (length, run_start + length // 2)
            run_start = -1
    return best[1] if best else None


# Things Whisper writes for silence, music or noise. Removed when they are all a piece says.
_NOISE_TAG_RE = re.compile(r"\[[^\]]{0,40}\]|\((?:[^)]{0,30})\)|\*[^*]{0,30}\*|♪+|♫+")
_INVENTED = {
    "thank you.", "thank you", "thanks for watching!", "thanks for watching.", "thank you for watching.",
    "thank you for watching!", "you", "bye.", "bye!", "please subscribe.", "subtitles by the amara.org community",
    ".", "...", "okay.", "so",
}


def clean_text(text: str) -> str:
    """Whisper's text without noise tags ([BLANK_AUDIO], (music), ♪) and extra spaces."""
    t = _NOISE_TAG_RE.sub(" ", text or "")
    t = re.sub(r"\s+", " ", t).strip()
    return t


def drop_invented(text: str, loud_seconds: float) -> str:
    """A piece that is nothing but one of Whisper's favourite inventions is dropped when there was
    little speech in it (under 1.2 s of loud audio)."""
    if loud_seconds < 1.2 and text.strip().lower() in _INVENTED:
        return ""
    return text


def join_text(a: str, b: str) -> str:
    a, b = a.rstrip(), b.strip()
    if not a:
        return b
    if not b:
        return a
    return f"{a} {b}"


# ---------------------------------------------------------------------------
# whisper-server
# ---------------------------------------------------------------------------


class WhisperServer:
    """One whisper-server process on 127.0.0.1 with one model loaded."""

    def __init__(self, program: Path, model: Path, *, gpu: bool, threads: int, log_sink: Any, work_dir: Path,
                 prefix: Optional[list[str]] = None):
        self.program = program
        self.prefix = list(prefix) if prefix else [str(program)]
        self.model = model
        self.gpu = gpu
        self.threads = threads
        self.log = log_sink
        self.work_dir = work_dir
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.job: Optional[procutil.Job] = None
        self.port = 0
        self.recent: list[str] = []
        self._reader: Optional[asyncio.Task] = None
        self._session: Optional[aiohttp.ClientSession] = None

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def command(self) -> list[str]:
        public = self.work_dir / "public"
        public.mkdir(parents=True, exist_ok=True)
        cmd = [*self.prefix, "-m", str(self.model), "--host", "127.0.0.1", "--port", str(self.port),
               "-t", str(self.threads), "--public", str(public)]
        if not self.gpu:
            cmd.append("-ng")
        return cmd

    async def start(self) -> None:
        self.port = llamasrv._any_free_port()
        cmd = await asyncio.to_thread(self.command)
        self.log.write(f"[architect] Starting whisper.cpp: {' '.join(cmd)}")
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, cwd=str(self.work_dir), **procutil.hidden_kwargs())
        except OSError as e:
            raise UserError(f"Architect couldn't start voice typing ({e.strerror or e}). Download it again in "
                            "Settings → Voice.", 503) from e
        self.job = procutil.Job(kill_on_close=True)
        try:
            self.job.assign(self.proc.pid)
        except Exception:  # noqa: BLE001 - kill() falls back to proc.kill
            log.warning("Couldn't add whisper.cpp to its job object", exc_info=True)
        self._reader = asyncio.ensure_future(self._read_output())
        try:
            await self._wait_healthy()
        except BaseException:
            await self.stop()
            raise

    async def _read_output(self) -> None:
        stream = self.proc.stdout if self.proc else None
        if stream is None:
            return
        try:
            while True:
                line = await stream.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").rstrip()
                self.log.write(text)
                if text.strip():
                    self.recent.append(text[:500])
                    del self.recent[:-30]
        except (OSError, ValueError, asyncio.IncompleteReadError):
            log.debug("Reading whisper.cpp output failed", exc_info=True)

    def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # trust_env=False: requests to 127.0.0.1 must never go through a proxy.
            self._session = aiohttp.ClientSession(trust_env=False)
        return self._session

    async def _wait_healthy(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + START_TIMEOUT
        url = f"http://127.0.0.1:{self.port}/health"
        while True:
            if not self.alive:
                raise UserError(self.exit_message(), 503)
            try:
                async with self._sess().get(url, timeout=aiohttp.ClientTimeout(total=2)) as resp:
                    if resp.status == 200:
                        job = getattr(self.job, "_handle", None)
                        owner = await asyncio.to_thread(llamasrv.listener_owner, self.port, self.proc.pid, job)
                        if owner in (llamasrv.LISTENER_OURS, llamasrv.LISTENER_UNKNOWN):
                            self.log.write(f"[architect] whisper.cpp is ready on port {self.port}")
                            return
                        if owner == llamasrv.LISTENER_OTHER:
                            raise UserError("Another program is using the port Architect picked for voice typing. "
                                            "Please try again.", 503)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                pass
            if loop.time() > deadline:
                raise UserError("Voice typing didn't finish starting in time. Please try again.", 504)
            await asyncio.sleep(0.1)

    def exit_message(self) -> str:
        text = "\n".join(self.recent).lower()
        if "out of memory" in text or "failed to allocate" in text or "cudamalloc" in text:
            return "There wasn't enough graphics memory for voice typing."
        if "failed to load model" in text or "failed to initialize whisper context" in text:
            return "The voice model file is damaged. Remove voice typing in Settings → Voice and download it again."
        code = self.proc.returncode if self.proc else None
        return f"Voice typing stopped while starting (exit code {code})."

    async def inference(self, wav: bytes, *, language: str, prompt: str) -> dict[str, Any]:
        form = aiohttp.FormData()
        form.add_field("file", wav, filename="audio.wav", content_type="audio/wav")
        fields = {"response_format": "verbose_json", "temperature": "0.0", "temperature_inc": "0.2",
                  "language": language or "auto", "suppress_nst": "true"}
        if prompt:
            fields["prompt"] = prompt
        for k, v in fields.items():
            form.add_field(k, v)
        url = f"http://127.0.0.1:{self.port}/inference"
        try:
            async with self._sess().post(url, data=form,
                                         timeout=aiohttp.ClientTimeout(total=INFERENCE_TIMEOUT)) as resp:
                body = await resp.read()
                if resp.status != 200:
                    log.info("whisper.cpp answered %s: %s", resp.status, body[:300])
                    raise UserError("Voice typing couldn't read that audio. Please try again.", 502)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise UserError(MSG_CRASHED, 503) from e
        try:
            data = json.loads(body.decode("utf-8", "replace"))
        except ValueError as e:
            raise UserError("Voice typing sent an answer Architect couldn't read.", 502) from e
        if not isinstance(data, dict):
            raise UserError("Voice typing sent an answer Architect couldn't read.", 502)
        if "error" in data and "text" not in data:
            log.info("whisper.cpp error: %s", str(data.get("error"))[:300])
            raise UserError("Voice typing couldn't read that audio. Please try again.", 502)
        return data

    async def stop(self) -> None:
        job, self.job = self.job, None
        if job is not None:
            with contextlib.suppress(Exception):
                job.terminate()
            with contextlib.suppress(Exception):
                job.close()
        if self.proc is not None and self.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                self.proc.kill()
        if self.proc is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(procutil.wait_exit(self.proc), 10)
        if self._reader is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._reader, 3)
        if self._session is not None:
            with contextlib.suppress(Exception):
                await self._session.close()
            self._session = None


# ---------------------------------------------------------------------------
# One dictation
# ---------------------------------------------------------------------------


@dataclass
class Dictation:
    id: str
    owner: str
    language: str  # "auto" or a code; becomes the detected code once known
    audio: bytearray = field(default_factory=bytearray)
    fixed_at: int = 0  # bytes of audio[] whose text is fixed (in .fixed)
    fixed: str = ""
    partial: str = ""
    seq: int = 0  # the last audio piece received
    done_bytes: int = -1  # len(audio) at the last pass
    floor: float = 0.0  # background loudness of this microphone (0 = not known yet)
    speech_seconds: float = 0.0
    detected: str = ""
    last_seen: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    ended: bool = False

    @property
    def seconds(self) -> float:
        return len(self.audio) / BYTES_PER_SECOND

    def out(self) -> dict[str, Any]:
        return {"id": self.id, "text": self.fixed, "partial": self.partial, "seconds": round(self.seconds, 2),
                "language": self.detected or (self.language if self.language != "auto" else "")}


# ---------------------------------------------------------------------------
# Voice: install, program, dictations
# ---------------------------------------------------------------------------


class Downloads:
    """Resumable downloads with progress, for voice typing and the speaking voice (architect.speech).
    Needs ``root``, ``changed``, ``_session_factory``, ``retry_delay``, ``download_retries``,
    ``_install`` and ``_progress_at``."""

    root: Path
    changed: Callable[[], None]
    _session_factory: Callable[[], aiohttp.ClientSession]
    retry_delay: float
    download_retries: int
    _install: dict[str, Any]
    _progress_at: float

    def _progress(self, done: int, total: int, message: str) -> None:
        self._install = {"progress": min(1.0, done / total) if total > 0 else 0.0, "message": message}
        now = time.monotonic()
        if now - self._progress_at > 0.25:
            self._progress_at = now
            self.changed()

    def _check_space(self, need: int) -> None:
        try:
            free = shutil.disk_usage(self.root).free
        except OSError:
            return
        if need and free < need + 200 * 1024 * 1024:
            raise UserError(f"There isn't enough free disk space for voice typing. It needs about "
                            f"{need // (1024 * 1024) + 200} MB but only {free // (1024 * 1024)} MB are free.", 507)

    async def _download(self, url: str, dest: Path, size: int, digest: str, label: str,
                        done_before: int, total: int) -> Path:
        """Download ``url`` into ``dest`` (resuming ``dest``.part), checking size and sha256."""
        part = dest.with_name(dest.name + ".part")
        failures = 0

        def show(have: int) -> None:
            mb = (done_before + have) // (1024 * 1024)
            whole = f" / {total // (1024 * 1024)} MB" if total else " MB"
            self._progress(done_before + have, total, f"Downloading {label}… {mb}{whole}")

        async with self._session_factory() as session:
            while True:
                have = part.stat().st_size if part.exists() else 0
                if size and have > size:
                    await asyncio.to_thread(part.unlink)
                    have = 0
                if size and have == size:
                    break
                headers = {"User-Agent": USER_AGENT}
                if have:
                    headers["Range"] = f"bytes={have}-"
                try:
                    complete = await self._fetch(session, url, part, have, size, headers, show)
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    complete = False
                    log.info("voice download interrupted: %r", e)
                if complete:
                    break
                failures += 1
                if failures > self.download_retries:
                    raise UserError(f"The download of {label} keeps getting interrupted. Check your internet "
                                    "connection and try again; Architect continues where it stopped.", 503)
                await asyncio.sleep(min(self.retry_delay * (2 ** (failures - 1)), 15.0))
        if size and part.stat().st_size != size:
            raise UserError(f"The download of {label} has the wrong size. Please try again.", 502)
        algo, _, want = digest.partition(":")
        if algo == "sha256" and want:
            got = await asyncio.to_thread(_sha256, part)
            if got != want.lower():
                await asyncio.to_thread(part.unlink)
                raise UserError(f"The download of {label} was damaged on the way (its checksum didn't match). "
                                "Please try again.", 502)
        await asyncio.to_thread(os.replace, part, dest)
        return dest

    async def _fetch(self, session: aiohttp.ClientSession, url: str, part: Path, have: int, size: int,
                     headers: dict[str, str], show: Callable[[int], None]) -> bool:
        timeout = aiohttp.ClientTimeout(total=None, connect=30, sock_connect=30, sock_read=60)
        async with session.get(url, headers=headers, timeout=timeout) as resp:
            if resp.status == 416:
                return bool(size) and have == size
            if resp.status == 206 and have:
                mode = "ab"
            elif resp.status == 200:
                mode, have = "wb", 0
            else:
                raise UserError(f"The download failed (HTTP {resp.status}). Please try again later.", 502)
            expected = size or ((have + resp.content_length) if resp.content_length is not None else -1)
            f = await asyncio.to_thread(open, part, mode)
            try:
                async for chunk in resp.content.iter_chunked(DOWNLOAD_CHUNK):
                    await asyncio.to_thread(f.write, chunk)
                    have += len(chunk)
                    if expected >= 0 and have > expected:
                        raise UserError("The download is bigger than expected, so Architect stopped it.", 502)
                    show(have)
            except OSError as e:
                raise UserError(f"Architect couldn't save the download ({e.strerror or e}). Make sure your disk "
                                "has free space.", 507) from e
            finally:
                await asyncio.to_thread(f.close)
            return expected < 0 or have == expected


class Voice(Downloads):
    """Voice typing for the whole app. ``settings()`` returns the current settings, ``hardware()``
    the detected hardware; ``changed()`` is called whenever ``status()`` changes."""

    def __init__(self, root: Path, temp_dir: Path, *, settings: Callable[[], dict], hardware: Callable[[], Hardware],
                 changed: Callable[[], None], log_sink: Any,
                 session_factory: Optional[Callable[[], aiohttp.ClientSession]] = None,
                 api_base: str = GITHUB_API, hf_base: str = HF_BASE,
                 platform: str = sys.platform, machine: str = _platform.machine(),
                 server_command: Optional[list[str]] = None):
        self.root = Path(root)
        # Tests: run this command (e.g. [python, tools/mockwhisper.py]) instead of a downloaded program.
        self.server_command = list(server_command) if server_command else None
        self.engine_dir = self.root / "engine"
        self.models_dir = self.root / "models"
        self.temp_dir = Path(temp_dir)
        self.settings = settings
        self.hardware = hardware
        self.changed = changed
        self.log = log_sink
        self.api_base = api_base.rstrip("/")
        self.hf_base = hf_base.rstrip("/")
        self.platform = platform
        self.machine = machine
        self._session_factory = session_factory or (lambda: aiohttp.ClientSession(trust_env=True))
        self.retry_delay = 1.0
        self.download_retries = 4
        self.idle_stop = IDLE_STOP_SECONDS
        self._install_task: Optional[asyncio.Task] = None
        self._install: dict[str, Any] = {}  # {"progress", "message"} while installing; {"error"} after a failure
        self._server: Optional[WhisperServer] = None
        self._server_key: tuple = ()
        self._server_lock = asyncio.Lock()
        self._infer_lock = asyncio.Lock()
        self._cpu_only = False  # the graphics card build couldn't start on the card: run it on the processor
        self._sessions: dict[str, Dictation] = {}
        self._last_use = time.monotonic()
        self._idle_task: Optional[asyncio.Task] = None
        self._warm_task: Optional[asyncio.Task] = None
        self._closed = False
        self._progress_at = 0.0
        self._builds: Optional[list[tuple[str, str, Path]]] = None  # installed_builds(), until something changes

    # -- what is wanted and what is there ---------------------------------------------------------

    def _plan(self) -> dict[str, Any]:
        s = self.settings()
        hw = self.hardware() or {}
        device = resolve_device(str(s.get("voiceDevice") or "auto"), hw)
        quality = resolve_quality(str(s.get("voiceQuality") or "auto"), device, hw)
        language = str(s.get("voiceLanguage") or "auto")
        return {"device": device, "quality": quality, "language": language, "model": model_for(quality, language)}

    def _override(self) -> Optional[Path]:
        p = os.environ.get(SERVER_ENV, "").strip()
        return Path(p) if p else None

    def installed_builds(self) -> list[tuple[str, str, Path]]:
        """(tag, kind, program) of the whisper.cpp builds on disk, newest first."""
        if self._builds is None:
            self._builds = self._scan_builds()
        return list(self._builds)

    def _scan_builds(self) -> list[tuple[str, str, Path]]:
        out: list[tuple[int, str, str, Path]] = []
        try:
            entries = list(self.engine_dir.iterdir())
        except OSError:
            return []
        for d in entries:
            m = re.fullmatch(r"(.+)-(cuda|cpu)", d.name)
            if not m or not d.is_dir():
                continue
            prog = find_server(d, self.platform)
            if prog is None:
                continue
            num = int(re.sub(r"\D", "", m.group(1)) or 0)
            out.append((num, m.group(1), m.group(2), prog))
        out.sort(key=lambda x: x[0], reverse=True)
        return [(tag, kind, prog) for _n, tag, kind, prog in out]

    def _program_for(self, device: str) -> Optional[tuple[Path, str]]:
        """(program, kind) to use for ``device``; None when it still has to be downloaded. A CUDA
        build also runs on the processor."""
        if self.server_command:
            return Path(self.server_command[-1]), "custom"
        o = self._override()
        if o is not None:
            return (o, "custom") if o.is_file() else None
        if self.platform == "darwin":
            mac = mac_bundled_server()
            return (mac, "metal") if mac is not None else None
        builds = self.installed_builds()
        if device == "gpu":
            for _tag, kind, prog in builds:
                if kind == "cuda":
                    return prog, kind
            return None
        for _tag, kind, prog in builds:
            if kind == "cpu":
                return prog, kind
        for _tag, kind, prog in builds:
            return prog, kind
        return None

    def _model_path(self, mf: ModelFile) -> Path:
        return self.models_dir / mf.name

    def _available(self) -> str:
        """"" or why voice typing can't be installed on this computer."""
        if self._override() is not None or self.server_command:
            return ""
        if self.platform == "darwin":
            return "" if mac_bundled_server() is not None else MSG_UNAVAILABLE
        os_key, arch = _os_arch(self.platform, self.machine)
        if not os_key or not arch:
            return MSG_UNAVAILABLE
        return ""

    def status(self) -> dict[str, Any]:
        """Status.voice."""
        s = self.settings()
        plan = self._plan()
        device, mf = plan["device"], plan["model"]
        out: dict[str, Any] = {
            "enabled": s.get("voice") is not False, "quality": plan["quality"], "device": device,
            "language": plan["language"], "model": QUALITY_NAMES.get(plan["quality"], plan["quality"]),
            "running": bool(self._server and self._server.alive),
            "sessions": len(self._sessions),
        }
        if self._server and self._server.alive:
            out["device"] = "gpu" if self._server.gpu else "cpu"
        if self._cpu_only and device == "gpu":
            out["note"] = "Your graphics card had no room for voice typing, so it runs on the processor (slower)."
        why = self._available()
        if device == "gpu" and not has_nvidia(self.hardware() or {}) and self._override() is None \
                and not self.server_command:
            why = why or MSG_NO_NVIDIA
        if why:
            out.update(state="unavailable", message=why)
            return out
        if self._install_task is not None and not self._install_task.done():
            out.update(state="installing", progress=round(float(self._install.get("progress", 0.0)), 4),
                       message=str(self._install.get("message", "Getting voice typing ready…")))
            return out
        need = 0
        if self._program_for(device) is None:
            need += CUDA_BUILD_MB if device == "gpu" else CPU_BUILD_MB
        if not self._model_path(mf).is_file():
            need += mf.mb
        if need:
            out.update(state="missing", downloadMB=need)
            if self._install.get("error"):
                out.update(state="failed", message=str(self._install["error"]))
            return out
        out["state"] = "ready"
        return out

    # -- install ----------------------------------------------------------------------------------

    def install(self) -> None:
        """Download what the current settings need (in the background; see status())."""
        if self._closed:
            return
        if self._install_task is not None and not self._install_task.done():
            return
        st = self.status()
        if st.get("state") == "unavailable":
            raise UserError(str(st.get("message") or MSG_UNAVAILABLE), 409)
        if st.get("enabled") is False:
            raise UserError(MSG_OFF, 409)
        self._install = {"progress": 0.0, "message": "Getting voice typing ready…"}
        self._install_task = asyncio.ensure_future(self._run_install())
        self.changed()

    async def cancel_install(self) -> None:
        task = self._install_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._install = {}
        self.changed()

    async def _run_install(self) -> None:
        plan = self._plan()
        try:
            await self._install_parts(plan)
            self._install = {}
        except asyncio.CancelledError:
            self._install = {}
            raise
        except UserError as e:
            self._install = {"error": e.message}
        except Exception:  # noqa: BLE001
            log.exception("installing voice typing failed")
            self._install = {"error": "Getting voice typing ready failed. Details are in the log."}
        finally:
            self.changed()

    async def _install_parts(self, plan: dict[str, Any]) -> None:
        device, mf = plan["device"], plan["model"]
        await asyncio.to_thread(self._ensure_dirs)
        need_build = self._program_for(device) is None
        build: Optional[Build] = None
        if need_build:
            self._install = {"progress": 0.0, "message": "Looking for the newest whisper.cpp…"}
            self.changed()
            build = await self._latest("cuda" if device == "gpu" else "cpu")
        model_path = self._model_path(mf)
        model_size, model_digest = 0, ""
        if not model_path.is_file():
            model_size, model_digest = await self._model_info(mf)
        model_bytes = 0 if model_path.is_file() else (model_size or mf.mb * 1024 * 1024)
        total = (build.asset.size if build else 0) + model_bytes
        await asyncio.to_thread(self._check_space, total + (build.asset.size if build else 0))
        done = 0
        if build is not None:
            label = "whisper.cpp (graphics card build)" if build.kind == "cuda" else "whisper.cpp"
            part = await self._download(build.asset.url, self.temp_dir / build.asset.name, build.asset.size,
                                        build.asset.digest, label, done, total)
            done += build.asset.size
            self._install = {"progress": done / total if total else 0.0, "message": "Unpacking whisper.cpp…"}
            self.changed()
            try:
                await asyncio.to_thread(self._unpack, part, build)
            finally:
                self._builds = None
        if not model_path.is_file():
            digest = f"sha256:{model_digest}" if model_digest else ""
            await self._download(f"{self.hf_base}/{mf.name}", model_path, model_size, digest, "the voice model",
                                 done, total)
        self._install = {"progress": 1.0, "message": "Voice typing is ready."}

    def _ensure_dirs(self) -> None:
        for d in (self.engine_dir, self.models_dir, self.temp_dir):
            d.mkdir(parents=True, exist_ok=True)

    async def _latest(self, kind: str) -> Build:
        url = f"{self.api_base}/repos/{WHISPER_REPO}/releases?per_page=15"
        headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        token = os.environ.get(engine_mod.GITHUB_TOKEN_ENV, "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with self._session_factory() as session, session.get(
                    url, headers=headers, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status != 200:
                    err = engine_mod._github_error(resp.status, resp.headers)
                    raise UserError(err.message.replace("llama.cpp", "whisper.cpp"), err.status)
                data = await resp.json(content_type=None)
        except UserError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise UserError("Architect couldn't reach GitHub to download voice typing. Check your internet "
                            "connection and try again.", 503) from e
        except ValueError as e:
            raise UserError("GitHub sent an answer Architect couldn't read. Please try again later.", 502) from e
        return pick_build(data, kind, self.hardware() or {}, self.platform, self.machine)

    async def _model_info(self, mf: ModelFile) -> tuple[int, str]:
        """(size in bytes, sha256) of a model file on Hugging Face, from the headers of its address
        (0 and "" when they aren't given)."""
        url = f"{self.hf_base}/{mf.name}"
        try:
            async with self._session_factory() as session, session.head(
                    url, headers={"User-Agent": USER_AGENT}, allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status >= 400:
                    raise UserError(f"The voice model couldn't be found for download (HTTP {resp.status}). "
                                    "Please try again later.", 502)
                size = resp.headers.get("X-Linked-Size") or ""
                etag = (resp.headers.get("X-Linked-Etag") or "").strip().strip('"').removeprefix("W/").strip('"')
                if not size and resp.status == 200:
                    size = resp.headers.get("Content-Length") or ""
        except UserError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise UserError("Architect couldn't reach Hugging Face to download the voice model. Check your internet "
                            "connection and try again.", 503) from e
        digest = etag.lower() if re.fullmatch(r"[0-9a-fA-F]{64}", etag) else ""
        return (int(size) if size.isdigit() else 0), digest

    def _unpack(self, archive: Path, build: Build) -> None:
        final = self.engine_dir / f"{build.tag}-{build.kind}"
        partial = self.engine_dir / f"{build.tag}-{build.kind}.partial"
        engine_mod._rmtree_quiet(partial)
        partial.mkdir(parents=True)
        try:
            try:
                engine_mod.extract_archive(archive, partial)
            except engine_mod._UnsafeArchive as e:
                raise UserError("The whisper.cpp download contains files in unsafe places, so Architect did not "
                                "install it.", 502) from e
            except Exception as e:  # noqa: BLE001 - damaged zip/tar
                if isinstance(e, OSError):
                    raise UserError(f"Architect couldn't unpack whisper.cpp ({e.strerror or e}).", 507) from e
                raise UserError("The whisper.cpp download was damaged. Please try again.", 502) from e
            engine_mod.flatten(partial)
            prog = find_server(partial, self.platform)
            if prog is None:
                raise UserError("The whisper.cpp download has no whisper-server program. Please try again later.",
                                502)
            if not self.platform.startswith("win"):
                prog.chmod(prog.stat().st_mode | 0o755)
            engine_mod._activate(partial, final)
        finally:
            engine_mod._rmtree_quiet(partial)
            with contextlib.suppress(OSError):
                archive.unlink()
        # Older builds of the same kind go.
        for tag, kind, _prog in self._scan_builds():
            if kind == build.kind and tag != build.tag:
                engine_mod._rmtree_quiet(self.engine_dir / f"{tag}-{kind}")

    async def remove(self) -> None:
        """Remove the programs and models (Settings → Voice → Remove)."""
        await self.cancel_install()
        await self._stop_server()
        self._sessions.clear()

        def wipe() -> None:
            engine_mod._rmtree_quiet(self.engine_dir)
            engine_mod._rmtree_quiet(self.models_dir)

        await asyncio.to_thread(wipe)
        self._builds = None
        self._install = {}
        self.changed()

    # -- the program ------------------------------------------------------------------------------

    async def _ensure_server(self) -> WhisperServer:
        async with self._server_lock:
            plan = self._plan()
            device, mf = plan["device"], plan["model"]
            found = self._program_for(device)
            model = self._model_path(mf)
            if found is None or not model.is_file():
                raise UserError(MSG_NOT_READY, 409)
            program, kind = found
            gpu = device == "gpu" and kind in ("cuda", "metal", "custom") and not self._cpu_only
            key = (str(program), str(model), gpu)
            if self._server is not None and self._server.alive and self._server_key == key:
                return self._server
            await self._stop_server_locked()
            hw = self.hardware() or {}
            threads = int(hw.get("cores") or 4)
            threads = 4 if gpu else max(2, min(8, threads))
            prefix = self.server_command
            server = WhisperServer(program, model, gpu=gpu, threads=threads, log_sink=self.log, work_dir=self.root,
                                   prefix=prefix)
            self._server = server
            self.changed()
            try:
                await server.start()
            except UserError as e:
                self._server = None
                if not gpu:
                    self.changed()
                    raise
                log.warning("whisper.cpp couldn't start on the graphics card (%s); using the processor", e.message)
                self._cpu_only = True
                server = WhisperServer(program, model, gpu=False, threads=max(2, min(8, int(hw.get("cores") or 4))),
                                       log_sink=self.log, work_dir=self.root, prefix=prefix)
                self._server = server
                try:
                    await server.start()
                except UserError:
                    self._server = None
                    self.changed()
                    raise
                key = (str(program), str(model), gpu)
            self._server_key = key
            self._schedule_idle_stop()
            self.changed()
            return server

    async def _stop_server(self) -> None:
        async with self._server_lock:
            await self._stop_server_locked()

    async def _stop_server_locked(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            await server.stop()
            self.log.write("[architect] whisper.cpp stopped")
            self.changed()

    def _schedule_idle_stop(self) -> None:
        self._last_use = time.monotonic()
        if self._idle_task is None or self._idle_task.done():
            self._idle_task = asyncio.ensure_future(self._idle_loop())

    async def _idle_loop(self) -> None:
        while not self._closed:
            await asyncio.sleep(min(30.0, max(0.05, self.idle_stop / 4)))
            if self._server is None:
                return
            self._drop_stale_sessions()
            if not self._sessions and time.monotonic() - self._last_use >= self.idle_stop:
                await self._stop_server()
                return

    def settings_changed(self) -> None:
        """Settings → Voice changed: a running program with another model stops (the next
        dictation starts the right one)."""
        self._cpu_only = False
        if self._server is not None and not self._sessions:
            asyncio.ensure_future(self._stop_server())
        self.changed()

    # -- dictation sessions ------------------------------------------------------------------------

    def _drop_stale_sessions(self) -> None:
        now = time.monotonic()
        for sid in [k for k, d in self._sessions.items() if now - d.last_seen > SESSION_IDLE_SECONDS]:
            self._sessions.pop(sid, None)

    def open(self, owner: str) -> dict[str, Any]:
        """Start a dictation for ``owner`` (the device, or "pc"); returns Dictation.out()."""
        if self._closed:
            raise UserError(MSG_CRASHED, 503)
        st = self.status()
        if not st.get("enabled"):
            raise UserError(MSG_OFF, 409)
        if st.get("state") != "ready":
            raise UserError(str(st.get("message") or MSG_NOT_READY), 409)
        self._drop_stale_sessions()
        if len(self._sessions) >= MAX_SESSIONS:
            raise UserError(MSG_TOO_MANY, 429)
        lang = str(self.settings().get("voiceLanguage") or "auto")
        sid = secrets.token_hex(12)
        d = Dictation(sid, owner, lang if lang in LANGUAGE_CHOICES else "auto")
        self._sessions[sid] = d
        self._last_use = time.monotonic()
        # Load the model while the person starts to speak.
        if self._warm_task is None or self._warm_task.done():
            self._warm_task = asyncio.ensure_future(self._warm())
        self.changed()
        return d.out()

    async def _warm(self) -> None:
        try:
            await self._ensure_server()
        except UserError as e:
            log.info("voice typing couldn't start: %s", e.message)
        except Exception:  # noqa: BLE001
            log.exception("starting voice typing failed")

    def _session(self, sid: str, owner: str) -> Dictation:
        d = self._sessions.get(sid)
        if d is None or d.owner != owner or d.ended:
            raise UserError(MSG_SESSION_GONE, 404)
        return d

    async def add_audio(self, sid: str, owner: str, seq: int, pcm: bytes, *, final: bool = False) -> dict[str, Any]:
        """Add a piece of audio (16 kHz mono 16-bit little-endian) and return the text so far.
        ``seq`` counts the pieces from 1; a piece sent again (same seq) is not added twice. With
        ``final`` the dictation ends and the whole text is fixed."""
        d = self._session(sid, owner)
        d.last_seen = time.monotonic()
        self._last_use = d.last_seen
        if len(pcm) > MAX_CHUNK_SECONDS * BYTES_PER_SECOND:
            raise UserError("That piece of audio is too long.", 413)
        if seq == d.seq + 1:
            if d.seconds + len(pcm) / BYTES_PER_SECOND > MAX_SESSION_SECONDS:
                raise UserError(MSG_TOO_LONG, 413)
            d.audio += pcm[: len(pcm) - len(pcm) % 2]
            d.seq = seq
        elif seq > d.seq + 1:
            raise UserError("A piece of the audio went missing on the way. Press ✓ to keep the text so far.", 409)
        async with d.lock:
            if d.ended:
                return d.out()
            try:
                if final:
                    await asyncio.wait_for(self._finish(d), INFERENCE_TIMEOUT + START_TIMEOUT)
                elif len(d.audio) != d.done_bytes:
                    await asyncio.wait_for(self._pass(d), PASS_WAIT + START_TIMEOUT)
            except asyncio.TimeoutError:
                if final:
                    raise UserError("Voice typing took too long to finish. Please try again.", 504) from None
            finally:
                self._last_use = time.monotonic()
            out = d.out()
            if final:
                d.ended = True
                self._sessions.pop(d.id, None)
                self.changed()
            return out

    def cancel(self, sid: str, owner: str) -> None:
        d = self._sessions.get(sid)
        if d is not None and d.owner == owner:
            d.ended = True
            self._sessions.pop(sid, None)
            self.changed()

    async def _transcribe(self, d: Dictation, pcm: bytes) -> tuple[str, dict[str, Any]]:
        server = await self._ensure_server()
        prompt = d.fixed[-PROMPT_CHARS:]
        if prompt and len(prompt) == PROMPT_CHARS:
            prompt = prompt.split(" ", 1)[-1]  # start at a word
        language = d.detected or d.language
        async with self._infer_lock:
            try:
                data = await server.inference(wav_bytes(pcm), language=language, prompt=prompt)
            except UserError:
                if not server.alive:
                    await self._stop_server()
                raise
        self._last_use = time.monotonic()
        return _text_of(data), data

    def _levels(self, d: Dictation, pcm: bytes) -> tuple[list[float], float]:
        levels = frame_levels(pcm)
        if len(levels) >= 30:
            low = percentile(levels, 0.15)
            d.floor = low if d.floor <= 0 else min(d.floor, max(low, 1.0))
        return levels, speech_threshold(d.floor)

    async def _pass(self, d: Dictation) -> None:
        """Transcribe the open part; fix the text up to a pause once it is long."""
        d.done_bytes = len(d.audio)
        tail = bytes(d.audio[d.fixed_at:])
        levels, thr = await asyncio.to_thread(self._levels, d, tail)
        loud = sum(1 for v in levels if v >= thr)
        seconds = len(tail) / BYTES_PER_SECOND
        if loud < MIN_SPEECH_FRAMES:
            d.partial = ""
            if seconds > 3.0:  # skip the silence so far (keep half a second of it)
                keep = int(0.5 * RATE) * 2
                d.fixed_at = max(d.fixed_at, len(d.audio) - keep)
            return
        if seconds >= CUT_AFTER:
            cut = find_cut(levels, thr, 4.0, seconds - KEEP_OPEN)
            if cut is None and seconds >= FORCE_CUT:
                cut = find_cut(levels, thr * 1.6, 2.0, seconds - KEEP_OPEN)
            if cut is not None:
                cut_bytes = cut * FRAME * 2
                await self._fix(d, tail[:cut_bytes], levels[:cut], thr)
                d.fixed_at += cut_bytes
                tail = tail[cut_bytes:]
                levels = levels[cut:]
            elif seconds >= FORCE_CUT:
                await self._fix_by_segments(d, tail, levels, thr)
                tail = bytes(d.audio[d.fixed_at:d.done_bytes])
                levels = frame_levels(tail)
        if sum(1 for v in levels if v >= thr) < MIN_SPEECH_FRAMES:
            d.partial = ""
            return
        text, data = await self._transcribe(d, tail)
        self._note_language(d, data, len(tail))
        loud_s = sum(1 for v in levels if v >= thr) * FRAME / RATE
        d.partial = drop_invented(text, loud_s)

    async def _fix(self, d: Dictation, pcm: bytes, levels: list[float], thr: float) -> None:
        loud_frames = sum(1 for v in levels if v >= thr)
        if loud_frames < MIN_SPEECH_FRAMES:
            return
        text, data = await self._transcribe(d, pcm)
        self._note_language(d, data, len(pcm))
        d.fixed = join_text(d.fixed, drop_invented(text, loud_frames * FRAME / RATE))

    async def _fix_by_segments(self, d: Dictation, tail: bytes, levels: list[float], thr: float) -> None:
        """No pause in a long stretch: fix Whisper's own sentences except the last one."""
        text, data = await self._transcribe(d, tail)
        segs = [s for s in data.get("segments") or [] if isinstance(s, dict)]
        keep: list[str] = []
        end = 0.0
        limit = len(tail) / BYTES_PER_SECOND - KEEP_OPEN
        for s in segs[:-1]:
            try:
                s_end = float(s.get("end"))
            except (TypeError, ValueError):
                break
            if s_end > limit:
                break
            keep.append(clean_text(str(s.get("text") or "")))
            end = s_end
        if not keep:  # one long sentence without a pause: fix all of it
            d.fixed = join_text(d.fixed, text)
            d.fixed_at += len(tail)
            return
        d.fixed = join_text(d.fixed, " ".join(k for k in keep if k))
        d.fixed_at += int(end * RATE) * 2

    async def _finish(self, d: Dictation) -> None:
        tail = bytes(d.audio[d.fixed_at:])
        levels, thr = await asyncio.to_thread(self._levels, d, tail)
        d.partial = ""
        loud = sum(1 for v in levels if v >= thr)
        if loud >= MIN_SPEECH_FRAMES:
            # Long tails are first cut at pauses like during the dictation.
            while len(tail) / BYTES_PER_SECOND > FORCE_CUT:
                cut = find_cut(levels, thr, 4.0, len(tail) / BYTES_PER_SECOND - KEEP_OPEN)
                if cut is None:
                    break
                await self._fix(d, tail[: cut * FRAME * 2], levels[:cut], thr)
                tail, levels = tail[cut * FRAME * 2:], levels[cut:]
            await self._fix(d, tail, levels, thr)
        d.fixed_at = len(d.audio)
        d.done_bytes = len(d.audio)

    def _note_language(self, d: Dictation, data: dict[str, Any], nbytes: int) -> None:
        if d.language != "auto" or d.detected:
            return
        d.speech_seconds += nbytes / BYTES_PER_SECOND
        code = _language_code(data)
        if code and d.speech_seconds >= LOCK_LANGUAGE_AFTER:
            d.detected = code

    # -- end --------------------------------------------------------------------------------------

    async def close(self) -> None:
        self._closed = True
        for t in (self._install_task, self._idle_task, self._warm_task):
            if t is not None and not t.done():
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
        self._sessions.clear()
        await self._stop_server()


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _text_of(data: dict[str, Any]) -> str:
    segs = data.get("segments")
    if isinstance(segs, list) and segs:
        parts = []
        for s in segs:
            if not isinstance(s, dict):
                continue
            t = clean_text(str(s.get("text") or ""))
            try:
                nsp = float(s.get("no_speech_prob") or 0.0)
            except (TypeError, ValueError):
                nsp = 0.0
            if t and not (nsp > 0.8 and t.lower() in _INVENTED):
                parts.append(t)
        return clean_text(" ".join(parts))
    return clean_text(str(data.get("text") or ""))


_LANGUAGE_NAMES = {name.lower(): code for code, name in LANGUAGES.items()}


def _language_code(data: dict[str, Any]) -> str:
    for key in ("detected_language", "language"):
        v = data.get(key)
        if isinstance(v, str) and v:
            v = v.strip().lower()
            if v in LANGUAGES:
                return v
            if v in _LANGUAGE_NAMES:
                return _LANGUAGE_NAMES[v]
    return ""


def pcm_from_base64(text: Any) -> bytes:
    import base64
    import binascii
    if not isinstance(text, str):
        raise UserError("“audio” must be base64 text.", 400)
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as e:
        raise UserError("“audio” must be base64 text.", 400) from e

