"""Voice typing (architect/voice.py): choices, audio helpers, the whisper.cpp download, and whole
dictations against tools/mockwhisper.py (a fake whisper-server that "hears" tone bursts as words)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import re
import sys
import tarfile
import wave
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from architect import llamasrv, voice
from architect.schema import UserError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import mockwhisper  # noqa: E402

MOCK = str(ROOT / "tools" / "mockwhisper.py")
NV = {"vendor": "nvidia", "name": "NVIDIA GeForce RTX 4060", "cuda": "12.8"}


def numbers(text: str) -> list[int]:
    """The words of a mock transcript as their numbers ("w3." -> 3)."""
    return [int(w.strip(".,")[1:]) for w in text.split()]


# ---------------------------------------------------------------------------
# Choices
# ---------------------------------------------------------------------------


def test_device_and_quality():
    assert voice.resolve_device("auto", {"gpus": [NV]}) == "gpu"
    assert voice.resolve_device("auto", {"gpus": [{"vendor": "amd"}]}) == "cpu"
    assert voice.resolve_device("auto", {"gpus": [{**NV, "integrated": True}]}) == "cpu"
    assert voice.resolve_device("cpu", {"gpus": [NV]}) == "cpu"
    assert voice.resolve_device("gpu", {}) == "gpu"
    assert voice.resolve_quality("auto", "gpu", {}) == "best"
    assert voice.resolve_quality("auto", "cpu", {"threads": 16}) == "balanced"
    assert voice.resolve_quality("auto", "cpu", {"cores": 4}) == "fast"
    assert voice.resolve_quality("fast", "gpu", {}) == "fast"


def test_model_for(monkeypatch):
    monkeypatch.delenv(voice.TEST_MODEL_ENV, raising=False)
    assert voice.model_for("fast", "en").name == "ggml-base.en-q8_0.bin"
    assert voice.model_for("fast", "auto").name == "ggml-base-q8_0.bin"
    assert voice.model_for("balanced", "de").name == "ggml-small-q8_0.bin"
    assert voice.model_for("best", "en").name == voice.model_for("best", "fr").name == "ggml-large-v3-turbo-q5_0.bin"
    monkeypatch.setenv(voice.TEST_MODEL_ENV, "1")
    assert voice.model_for("best", "auto") == voice.TEST_MODEL


def test_languages_match_the_schema():
    assert set(voice.LANGUAGE_CHOICES) == {"auto", *voice.LANGUAGES}


def asset(name: str, url_base: str = "https://example.invalid/dl") -> dict:
    return {"name": name, "size": 1000, "state": "uploaded", "browser_download_url": f"{url_base}/{name}"}


RELEASES = [
    {"tag_name": "b9000", "draft": True, "assets": [asset("whisper-bin-x64.zip")]},
    {"tag_name": "b8999", "assets": [asset("whisper-bin-x64.zip"), asset("whisper-blas-bin-x64.zip"),
                                     asset("whisper-bin-win-cuda-12.4.0-x64.zip"),
                                     asset("whisper-bin-win-cuda-11.8.0-x64.zip"),
                                     asset("whisper-bin-win-cuda-13.1.0-x64.zip"),
                                     asset("whisper-bin-win-cpu-arm64.zip"),
                                     asset("whisper-bin-ubuntu-x64.tar.gz")]},
    {"tag_name": "v1.9.5", "assets": [asset("whisper-bin-x64.zip")]},
]


def test_pick_build_windows():
    b = voice.pick_build(RELEASES, "cpu", {}, "win32", "AMD64")
    assert (b.tag, b.kind, b.asset.name) == ("b8999", "cpu", "whisper-blas-bin-x64.zip")
    b = voice.pick_build(RELEASES, "cuda", {"gpus": [NV]}, "win32", "AMD64")
    assert (b.asset.name, b.cuda) == ("whisper-bin-win-cuda-12.4.0-x64.zip", (12, 4, 0))
    # A driver for CUDA 13.2 takes the 13.1 build; one for 11.8 only the 11.8 build.
    b = voice.pick_build(RELEASES, "cuda", {"gpus": [{**NV, "cuda": "13.2"}]}, "win32", "AMD64")
    assert b.asset.name == "whisper-bin-win-cuda-13.1.0-x64.zip"
    b = voice.pick_build(RELEASES, "cuda", {"gpus": [{**NV, "cuda": "11.8"}]}, "win32", "AMD64")
    assert b.asset.name == "whisper-bin-win-cuda-11.8.0-x64.zip"
    # Unknown driver version: CUDA 12.
    b = voice.pick_build(RELEASES, "cuda", {"gpus": [{"vendor": "nvidia"}]}, "win32", "AMD64")
    assert b.asset.name == "whisper-bin-win-cuda-12.4.0-x64.zip"


def test_pick_build_other_computers():
    assert voice.pick_build(RELEASES, "cpu", {}, "win32", "ARM64").asset.name == "whisper-bin-win-cpu-arm64.zip"
    assert voice.pick_build(RELEASES, "cpu", {}, "linux", "x86_64").asset.name == "whisper-bin-ubuntu-x64.tar.gz"
    with pytest.raises(UserError) as e:
        voice.pick_build(RELEASES, "cpu", {}, "darwin", "arm64")
    assert e.value.status == 501
    with pytest.raises(UserError):
        voice.pick_build(RELEASES, "cuda", {"gpus": [NV]}, "linux", "x86_64")
    with pytest.raises(UserError, match="driver"):
        voice.pick_build(RELEASES, "cuda", {"gpus": [{**NV, "cuda": "10.2"}]}, "win32", "AMD64")
    with pytest.raises(UserError, match="couldn't read"):
        voice.pick_build({"message": "nope"}, "cpu", {}, "win32", "AMD64")
    with pytest.raises(UserError, match="no ready"):
        voice.pick_build([{"tag_name": "b1", "assets": []}], "cpu", {}, "win32", "AMD64")


def test_find_server(tmp_path):
    assert voice.find_server(tmp_path, "linux") is None
    (tmp_path / "Release").mkdir()
    (tmp_path / "Release" / "whisper-server.exe").write_bytes(b"x")
    assert voice.find_server(tmp_path, "win32") == tmp_path / "Release" / "whisper-server.exe"
    assert voice.server_name("linux") == "whisper-server"


# ---------------------------------------------------------------------------
# Audio and text helpers
# ---------------------------------------------------------------------------


def test_wav_bytes():
    pcm = mockwhisper.speech([1, 2])
    with wave.open(io.BytesIO(voice.wav_bytes(pcm + b"\x01"))) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 16000)
        assert w.readframes(w.getnframes()) == pcm


def test_find_cut_takes_the_longest_pause():
    thr = 100.0
    loud, quiet = [1000.0], [10.0]
    levels = loud * 50 + quiet * 10 + loud * 50 + quiet * 20 + loud * 50 + quiet * 5 + loud * 30
    cut = voice.find_cut(levels, thr, 0, len(levels) * voice.FRAME / voice.RATE)
    assert cut == 110 + 10  # the middle of the 20 quiet frames
    # A pause shorter than MIN_PAUSE_FRAMES is no pause.
    assert voice.find_cut(loud * 40 + quiet * 5 + loud * 40, thr, 0, 10) is None
    # Pauses before `earliest` don't count.
    assert voice.find_cut(levels, thr, 3.0, 10) is None or voice.find_cut(levels, thr, 3.0, 10) > 100


def test_clean_and_invented_text():
    assert voice.clean_text(" [BLANK_AUDIO]  Hello   (music) there ♪ ") == "Hello there"
    assert voice.drop_invented("Thank you.", 0.5) == ""
    assert voice.drop_invented("Thank you.", 3.0) == "Thank you."
    assert voice.drop_invented("Remind me", 0.2) == "Remind me"
    assert voice.join_text("One.", " two") == "One. two"
    assert voice.join_text("", "two") == "two"
    assert voice.join_text("one ", "") == "one"


def test_percentile_and_threshold():
    assert voice.percentile([], 0.5) == 0.0
    assert voice.percentile([5, 1, 3], 0.0) == 1
    assert voice.speech_threshold(0) == voice.MIN_SPEECH_LEVEL
    assert voice.speech_threshold(400) == 1000


# ---------------------------------------------------------------------------
# Dictation against mockwhisper
# ---------------------------------------------------------------------------


def make_voice(tmp_path: Path, *, settings: dict | None = None, hw: dict | None = None, extra: list[str] | None = None,
               model: bool = True) -> tuple[voice.Voice, dict, list]:
    s = {"voice": True, "voiceQuality": "fast", "voiceLanguage": "en", "voiceDevice": "cpu", **(settings or {})}
    root = tmp_path / "voice"
    if model:
        q = voice.resolve_quality(s["voiceQuality"], "cpu", hw or {})
        mf = voice.model_for(q, s["voiceLanguage"])
        (root / "models").mkdir(parents=True, exist_ok=True)
        (root / "models" / mf.name).write_bytes(b"model")
        if s["voiceDevice"] != "cpu":
            mf = voice.model_for(voice.resolve_quality(s["voiceQuality"], "gpu", hw or {}), s["voiceLanguage"])
            (root / "models" / mf.name).write_bytes(b"model")
    changes: list[int] = []
    v = voice.Voice(root, tmp_path / "tmp", settings=lambda: s, hardware=lambda: hw or {"cores": 8},
                    changed=lambda: changes.append(1), log_sink=llamasrv.RingLog(200),
                    server_command=[sys.executable, MOCK, *(extra or [])])
    return v, s, changes


async def dictate(v: voice.Voice, pcm: bytes, *, piece_s: float = 1.0, owner: str = "pc") -> tuple[dict, list[dict]]:
    d = v.open(owner)
    step = int(piece_s * voice.BYTES_PER_SECOND)
    seq, live = 0, []
    for i in range(0, len(pcm), step):
        seq += 1
        live.append(await v.add_audio(d["id"], owner, seq, pcm[i:i + step]))
    final = await v.add_audio(d["id"], owner, seq + 1, b"", final=True)
    return final, live


async def test_long_dictation_keeps_every_word_once(tmp_path):
    v, _s, _c = make_voice(tmp_path)
    try:
        assert v.status()["state"] == "ready"
        words = list(range(60))
        pcm = mockwhisper.speech(words, pauses={9: 0.6, 21: 0.7, 30: 0.5, 44: 0.6}, gap_s=0.15)
        assert len(pcm) / voice.BYTES_PER_SECOND > 2 * voice.CUT_AFTER
        final, live = await dictate(v, pcm)
        assert numbers(final["text"]) == words
        assert final["partial"] == ""
        # The text grew while "talking", and some was fixed before the end.
        assert any(r["partial"] for r in live)
        assert any(r["text"] for r in live)
        assert v.status()["sessions"] == 0
        assert v.status()["running"] is True
    finally:
        await v.close()
    assert v.status()["running"] is False


async def test_speech_without_pauses_is_cut_by_sentences(tmp_path):
    v, _s, _c = make_voice(tmp_path)
    try:
        words = list(range(70))
        pcm = mockwhisper.speech(words, gap_s=0.1)
        final, _live = await dictate(v, pcm, piece_s=2.0)
        assert numbers(final["text"]) == words
    finally:
        await v.close()


async def test_silence_is_never_written(tmp_path, monkeypatch):
    log = tmp_path / "requests.log"
    monkeypatch.setenv("MOCKWHISPER_LOG", str(log))
    v, _s, _c = make_voice(tmp_path)
    try:
        quiet = b"\x00\x00" * voice.RATE * 5
        final, live = await dictate(v, quiet)
        assert final["text"] == "" and all(r["text"] == "" and r["partial"] == "" for r in live)
        # Then a few words after the silence.
        final, _ = await dictate(v, quiet[: voice.BYTES_PER_SECOND * 2] + mockwhisper.speech([5, 6, 7]))
        assert numbers(final["text"]) == [5, 6, 7]
    finally:
        await v.close()


async def test_sessions_belong_to_their_device(tmp_path):
    v, _s, _c = make_voice(tmp_path)
    try:
        d = v.open("phone-1")
        with pytest.raises(UserError) as e:
            await v.add_audio(d["id"], "phone-2", 1, b"\x00\x00" * 100)
        assert e.value.status == 404
        v.cancel(d["id"], "phone-2")  # not theirs: nothing happens
        assert v.status()["sessions"] == 1
        pcm = mockwhisper.speech([1, 2, 3])
        await v.add_audio(d["id"], "phone-1", 1, pcm)
        # The same piece again (a retry after a lost answer) is not added twice.
        again = await v.add_audio(d["id"], "phone-1", 1, pcm)
        assert again["seconds"] == pytest.approx(len(pcm) / voice.BYTES_PER_SECOND, abs=0.01)
        with pytest.raises(UserError) as e:
            await v.add_audio(d["id"], "phone-1", 5, pcm)
        assert e.value.status == 409
        final = await v.add_audio(d["id"], "phone-1", 2, b"", final=True)
        assert numbers(final["text"]) == [1, 2, 3]
        with pytest.raises(UserError):
            await v.add_audio(d["id"], "phone-1", 3, b"")
        d2 = v.open("phone-1")
        v.cancel(d2["id"], "phone-1")
        assert v.status()["sessions"] == 0
    finally:
        await v.close()


async def test_limits(tmp_path, monkeypatch):
    v, s, _c = make_voice(tmp_path)
    try:
        ids = [v.open(f"d{i}")["id"] for i in range(voice.MAX_SESSIONS)]
        with pytest.raises(UserError) as e:
            v.open("one-more")
        assert e.value.status == 429
        for i, sid in enumerate(ids):
            v.cancel(sid, f"d{i}")
        d = v.open("pc")
        with pytest.raises(UserError) as e:
            await v.add_audio(d["id"], "pc", 1, b"\x00" * (voice.MAX_CHUNK_SECONDS * voice.BYTES_PER_SECOND + 2))
        assert e.value.status == 413
        monkeypatch.setattr(voice, "MAX_SESSION_SECONDS", 2)
        with pytest.raises(UserError, match="30 minutes"):
            await v.add_audio(d["id"], "pc", 1, b"\x00\x00" * voice.RATE * 3)
        s["voice"] = False
        with pytest.raises(UserError, match="switched off"):
            v.open("pc")
    finally:
        await v.close()


async def test_not_ready_without_a_model(tmp_path):
    v, _s, _c = make_voice(tmp_path, model=False)
    try:
        st = v.status()
        assert st["state"] == "missing" and st["downloadMB"] == voice.MODELS["fast"][0].mb
        with pytest.raises(UserError) as e:
            v.open("pc")
        assert e.value.status == 409
    finally:
        await v.close()


async def test_graphics_card_failure_falls_back_to_the_processor(tmp_path):
    v, _s, _c = make_voice(tmp_path, settings={"voiceDevice": "gpu"}, hw={"cores": 8, "gpus": [NV]},
                           extra=["--fail-gpu"])
    try:
        st = v.status()
        assert st["device"] == "gpu" and st["state"] == "ready"
        final, _ = await dictate(v, mockwhisper.speech([4, 5, 6, 7, 8]))
        assert numbers(final["text"]) == [4, 5, 6, 7, 8]
        st = v.status()
        assert st["device"] == "cpu" and "processor" in st["note"]
        assert "-ng" in " ".join(v._server.command())
        # Changing the settings tries the graphics card again next time.
        v.settings_changed()
        assert "note" not in v.status()
    finally:
        await v.close()


async def test_idle_program_stops(tmp_path):
    v, _s, _c = make_voice(tmp_path)
    v.idle_stop = 0.3
    try:
        await dictate(v, mockwhisper.speech([1, 2]))
        assert v.status()["running"]
        v._schedule_idle_stop()
        for _ in range(60):
            if not v.status()["running"]:
                break
            await asyncio.sleep(0.1)
        assert not v.status()["running"]
    finally:
        await v.close()


async def test_language_is_detected_and_kept(tmp_path):
    v, _s, _c = make_voice(tmp_path, settings={"voiceLanguage": "auto"})
    try:
        final, _ = await dictate(v, mockwhisper.speech(list(range(14))))
        assert final["language"] == "en"
    finally:
        await v.close()


# ---------------------------------------------------------------------------
# The download (a fake GitHub and Hugging Face)
# ---------------------------------------------------------------------------


def server_tar(script: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = script.encode()
        info = tarfile.TarInfo("build/bin/whisper-server")
        info.size, info.mode = len(data), 0o755
        tar.addfile(info, io.BytesIO(data))
        info = tarfile.TarInfo("build/bin/README.txt")
        info.size = 2
        tar.addfile(info, io.BytesIO(b"hi"))
    return buf.getvalue()


class FakeHosts:
    def __init__(self) -> None:
        self.base = ""
        self.files: dict[str, bytes] = {}
        self.etag: dict[str, str] = {}
        self.head_status = 200
        self.cut_once: set[str] = set()
        self.gets: list[tuple[str, str | None]] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/repos/{owner}/{repo}/releases", self.releases)
        app.router.add_route("*", "/hf/{name}", self.hf)
        app.router.add_get("/dl/{name}", self.dl)
        return app

    async def releases(self, request: web.Request) -> web.Response:
        assets = [{"name": n, "size": len(d), "state": "uploaded", "browser_download_url": f"{self.base}/dl/{n}",
                   "digest": "sha256:" + hashlib.sha256(d).hexdigest()} for n, d in self.files.items()
                  if n.startswith("whisper-")]
        return web.json_response([{"tag_name": "b4242", "assets": assets}])

    async def hf(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        data = self.files.get(name)
        if data is None:
            return web.Response(status=404)
        if request.method == "HEAD":
            # Hugging Face answers a HEAD of a large file with a redirect and these headers.
            return web.Response(status=self.head_status, headers={
                "X-Linked-Size": str(len(data)), "X-Linked-Etag": f'"{self.etag.get(name) or hashlib.sha256(data).hexdigest()}"'})
        return await self.send(request, name, data)

    async def dl(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        return await self.send(request, name, self.files[name])

    async def send(self, request: web.Request, name: str, data: bytes) -> web.StreamResponse:
        rng = request.headers.get("Range")
        self.gets.append((name, rng))
        start = 0
        status, headers = 200, {}
        if rng:
            start = int(re.fullmatch(r"bytes=(\d+)-", rng).group(1))
            status = 206
            headers["Content-Range"] = f"bytes {start}-{len(data) - 1}/{len(data)}"
        body = data[start:]
        resp = web.StreamResponse(status=status, headers=headers)
        resp.content_length = len(body)
        await resp.prepare(request)
        if name in self.cut_once:
            self.cut_once.discard(name)
            await resp.write(body[: len(body) // 2])
            await asyncio.sleep(0.2)
            request.transport.close()
            return resp
        await resp.write(body)
        await resp.write_eof()
        return resp


@pytest.fixture
async def hosts():
    fake = FakeHosts()
    server = TestServer(fake.app())
    await server.start_server()
    fake.base = str(server.make_url("")).rstrip("/")
    try:
        yield fake
    finally:
        await server.close()


def installer_voice(tmp_path: Path, hosts: FakeHosts, settings: dict | None = None) -> tuple[voice.Voice, dict]:
    s = {"voice": True, "voiceQuality": "fast", "voiceLanguage": "en", "voiceDevice": "cpu", **(settings or {})}
    v = voice.Voice(tmp_path / "voice", tmp_path / "tmp", settings=lambda: s, hardware=lambda: {"cores": 4},
                    changed=lambda: None, log_sink=llamasrv.RingLog(200), session_factory=aiohttp.ClientSession,
                    api_base=hosts.base, hf_base=f"{hosts.base}/hf", platform="linux", machine="x86_64")
    v.retry_delay = 0.01
    return v, s


async def wait_install(v: voice.Voice) -> dict:
    for _ in range(300):
        st = v.status()
        if st["state"] != "installing":
            return st
        await asyncio.sleep(0.05)
    raise AssertionError("install didn't finish")


@pytest.mark.skipif(sys.platform.startswith("win"), reason="the fake program is a shell script")
async def test_install_then_dictate(tmp_path, hosts):
    script = f"#!/bin/sh\nexec '{sys.executable}' '{MOCK}' \"$@\"\n"
    model = voice.MODELS["fast"][0].name
    hosts.files["whisper-bin-ubuntu-x64.tar.gz"] = server_tar(script)
    hosts.files[model] = b"m" * 300_000
    hosts.cut_once.add(model)  # the model download is interrupted once and resumes
    v, _s = installer_voice(tmp_path, hosts)
    try:
        st = v.status()
        assert st["state"] == "missing" and st["downloadMB"] == voice.CPU_BUILD_MB + voice.MODELS["fast"][0].mb
        v.install()
        v.install()  # a second press while it runs changes nothing
        st = await wait_install(v)
        assert st["state"] == "ready", st
        assert (tmp_path / "voice" / "models" / model).read_bytes() == hosts.files[model]
        assert [r for n, r in hosts.gets if n == model] == [None, "bytes=150000-"] or \
            any(r and r.startswith("bytes=") for n, r in hosts.gets if n == model)
        prog = v._program_for("cpu")
        assert prog is not None and prog[0].name == "whisper-server" and prog[1] == "cpu"
        assert not list((tmp_path / "tmp").glob("*.part"))
        final, _ = await dictate(v, mockwhisper.speech([3, 1, 4, 1, 5]))
        assert numbers(final["text"]) == [3, 1, 4, 1, 5]
        await v.remove()
        assert v.status()["state"] == "missing"
        assert not (tmp_path / "voice" / "models").exists()
    finally:
        await v.close()


async def test_install_rejects_a_damaged_model(tmp_path, hosts):
    model = voice.MODELS["fast"][0].name
    hosts.files["whisper-bin-ubuntu-x64.tar.gz"] = server_tar("#!/bin/sh\n")
    hosts.files[model] = b"m" * 1000
    hosts.etag[model] = "0" * 64
    v, _s = installer_voice(tmp_path, hosts)
    try:
        v.install()
        st = await wait_install(v)
        assert st["state"] == "failed" and "damaged" in st["message"]
        assert not (tmp_path / "voice" / "models" / model).exists()
    finally:
        await v.close()


async def test_install_without_a_build_for_this_computer(tmp_path, hosts):
    hosts.files["whisper-bin-x64.zip"] = b"zip"
    v, _s = installer_voice(tmp_path, hosts)
    try:
        v.install()
        st = await wait_install(v)
        assert st["state"] == "failed" and "GitHub lists no" in st["message"]
    finally:
        await v.close()


async def test_cancel_install(tmp_path, hosts):
    hosts.files["whisper-bin-ubuntu-x64.tar.gz"] = server_tar("#!/bin/sh\n")
    v, _s = installer_voice(tmp_path, hosts)
    try:
        v.install()
        await v.cancel_install()
        assert v.status()["state"] == "missing"
    finally:
        await v.close()


def test_unavailable_computers(tmp_path):
    s = {"voice": True, "voiceQuality": "auto", "voiceLanguage": "auto", "voiceDevice": "auto"}
    v = voice.Voice(tmp_path, tmp_path / "tmp", settings=lambda: s, hardware=lambda: {}, changed=lambda: None,
                    log_sink=llamasrv.RingLog(10), platform="darwin", machine="arm64")
    st = v.status()
    assert st["state"] == "unavailable" and "isn't available" in st["message"]
    with pytest.raises(UserError):
        v.install()
    # Graphics card chosen on a PC without NVIDIA.
    s["voiceDevice"] = "gpu"
    v = voice.Voice(tmp_path, tmp_path / "tmp", settings=lambda: s, hardware=lambda: {}, changed=lambda: None,
                    log_sink=llamasrv.RingLog(10), platform="win32", machine="AMD64")
    assert v.status()["message"] == voice.MSG_NO_NVIDIA
