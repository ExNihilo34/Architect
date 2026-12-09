"""Architect's voice (architect/speech.py): the text it reads aloud, the worker process, downloads.

The worker runs for real (``python -m architect --speak-worker``); with ARCHITECT_SPEAK_FAKE=1 it makes
a short tone per word instead of speech, so no voice model is needed. One test speaks with the
real Kokoro model when it is on this computer (ARCHITECT_TEST_KOKORO = the unpacked folder)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import tarfile
import wave
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from architect import llamasrv, schema, speech
from architect.schema import UserError


def wav_seconds(data: bytes) -> float:
    with wave.open(io.BytesIO(data)) as w:
        return w.getnframes() / w.getframerate()


# ---------------------------------------------------------------------------
# What is read aloud
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, said",
    [
        ("**Hello** there, _friend_.", "Hello there, friend."),
        ("# Title\n\nSome text.", "Title Some text."),
        ("- one\n- two\n1. three", "one two three"),
        ("Run this:\n```python\nprint(1)\n```\nDone.", "Run this: Done."),
        ("See [the guide](https://example.com/guide) now.", "See the guide now."),
        ("Go to https://example.com/x?y=1 today.", "Go to a link today."),
        ("Artifact: Shopping list\n\nHere it is.", "Here it is."),
        ("| a | b |\n|---|---|\n| 1 | 2 |", "a, b, 1, 2"),
        ("Great job 🎉!", "Great job!"),
        ("Salt & pepper", "Salt and pepper"),
        ("`code` word", "code word"),
        ("", ""),
    ],
)
def test_speakable(text, said):
    assert speech.speakable(text) == said


def test_wav_from_floats():
    data = speech.wav_from_floats([0.0, 1.0, -1.0, 2.0] * 6000, 24000)
    with wave.open(io.BytesIO(data)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()) == (1, 2, 24000, 24000)


def test_voices_and_settings_agree():
    assert speech.SPEAK_VOICES[0].id == "af_heart"  # warm and calm: the default
    assert set(schema.SPEAK_VOICE_IDS) == {v.id for v in speech.SPEAK_VOICES}
    assert set(schema.SPEAK_SPEEDS) == set(speech.SPEEDS)
    assert speech.voice_by_id("nobody").id == "af_heart"
    assert speech.SPEEDS["unhurried"] < speech.SPEEDS["natural"] < speech.SPEEDS["brisk"]
    for lang, (name, _label, mb) in speech.OTHER_VOICES.items():
        assert name.startswith(lang if lang != "no" else "no_") or name[:2] == lang
        assert speech.other_pack(lang).name == f"vits-piper-{name}" and mb > 0
    assert speech.other_pack("en") is None and speech.other_pack("zh") is None
    assert set(speech.SPOKEN_LANGUAGES) <= set(schema.VOICE_LANGUAGES)


# ---------------------------------------------------------------------------
# The worker
# ---------------------------------------------------------------------------


def fake_pack(root: Path, pack: speech.Pack) -> None:
    folder = root / pack.name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / pack.model).write_bytes(b"model")
    (folder / "tokens.txt").write_text("a 1\n")


def make_speech(tmp_path: Path, monkeypatch, *, settings: dict | None = None, installed: bool = True,
                fake: bool = True, **kw) -> tuple[speech.Speech, dict]:
    if fake:
        monkeypatch.setenv(speech.FAKE_ENV, "1")
    s = {"talk": True, "speakVoice": "af_heart", "speakSpeed": "unhurried", **(settings or {})}
    root = tmp_path / "speech"
    if installed:
        fake_pack(root, speech.KOKORO)
    sp = speech.Speech(root, tmp_path / "tmp", settings=lambda: s, hardware=lambda: {"cores": 4},
                       changed=lambda: None, log_sink=llamasrv.RingLog(100), **kw)
    sp.retry_delay = 0.01
    return sp, s


async def test_speaks_through_the_worker(tmp_path, monkeypatch):
    sp, _s = make_speech(tmp_path, monkeypatch)
    try:
        assert sp.status()["state"] == "ready" and not sp.running
        one = await sp.speak("One two three four.")
        assert one[:4] == b"RIFF" and sp.running
        assert 0.5 < wav_seconds(one) < 0.7  # four words, 0.15 s each
        assert sp.status()["running"] is True
        # Markdown is cleaned first: "**Hi**" is one word.
        assert 0.1 < wav_seconds(await sp.speak("**Hi**")) < 0.2
        # The worker refuses anyone without its token.
        async with aiohttp.ClientSession() as http:
            async with http.get(f"http://127.0.0.1:{sp._port}/health") as r:
                assert r.status == 404
            async with http.post(f"http://127.0.0.1:{sp._port}/speak", json={"text": "hi"}) as r:
                assert r.status == 404
    finally:
        await sp.close()
    assert not sp.running


async def test_requests_that_cannot_be_spoken(tmp_path, monkeypatch):
    sp, s = make_speech(tmp_path, monkeypatch)
    try:
        with pytest.raises(UserError) as e:
            await sp.speak("x" * (speech.MAX_TEXT + 1))
        assert e.value.status == 413
        with pytest.raises(UserError) as e:
            await sp.speak("Hallo", language="xx")
        assert e.value.status == 422
        s["talk"] = False
        with pytest.raises(UserError) as e:
            await sp.speak("Hello")
        assert e.value.status == 409 and "switched off" in e.value.message
    finally:
        await sp.close()


async def test_not_ready_without_the_download(tmp_path, monkeypatch):
    sp, _s = make_speech(tmp_path, monkeypatch, installed=False)
    try:
        st = sp.status()
        assert st["state"] == "missing" and st["downloadMB"] == speech.KOKORO.mb
        with pytest.raises(UserError) as e:
            await sp.speak("Hello")
        assert e.value.status == 409 and "download" in e.value.message
        await sp.warm()  # does nothing, raises nothing
        assert not sp.running
    finally:
        await sp.close()


async def test_crashed_worker_starts_again(tmp_path, monkeypatch):
    sp, _s = make_speech(tmp_path, monkeypatch)
    try:
        await sp.speak("Hello")
        sp._proc.kill()
        await sp._proc.wait()
        # The next sentence starts a new worker.
        assert wav_seconds(await sp.speak("Hello again")) > 0.2
    finally:
        await sp.close()


async def test_idle_worker_stops(tmp_path, monkeypatch):
    sp, _s = make_speech(tmp_path, monkeypatch)
    sp.idle_stop = 0.3
    try:
        await sp.speak("Hello")
        assert sp.running
        for _ in range(100):
            if not sp.running:
                break
            await asyncio.sleep(0.05)
        assert not sp.running
    finally:
        await sp.close()


def test_unavailable_without_the_engine(tmp_path, monkeypatch):
    monkeypatch.delenv(speech.FAKE_ENV, raising=False)
    monkeypatch.setattr(speech, "engine_available", lambda: False)
    sp = speech.Speech(tmp_path / "s", tmp_path / "t", settings=lambda: {}, hardware=lambda: {},
                       changed=lambda: None, log_sink=llamasrv.RingLog(10))
    st = sp.status()
    assert st["state"] == "unavailable" and st["enabled"] is True
    with pytest.raises(UserError):
        sp.install()


# ---------------------------------------------------------------------------
# Downloads
# ---------------------------------------------------------------------------


def pack_archive(name: str, model: str, *, extra: str = "") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:bz2") as tar:
        for member, data in ((f"{name}/{model}", b"onnx"), (f"{name}/tokens.txt", b"a 1\n"),
                             (f"{name}/espeak-ng-data/phontab", b"x"), *(((extra, b"bad"),) if extra else ())):
            info = tarfile.TarInfo(member)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.fixture
async def host():
    files: dict[str, bytes] = {}

    async def dl(request: web.Request) -> web.Response:
        data = files.get(request.match_info["name"])
        return web.Response(body=data) if data is not None else web.Response(status=404)

    app = web.Application()
    app.router.add_get("/{name}", dl)
    server = TestServer(app)
    await server.start_server()
    try:
        yield str(server.make_url("")).rstrip("/"), files
    finally:
        await server.close()


async def wait_install(sp: speech.Speech) -> dict:
    for _ in range(300):
        st = sp.status()
        if st["state"] != "installing":
            return st
        await asyncio.sleep(0.05)
    raise AssertionError("the download didn't finish")


async def test_download_then_speak(tmp_path, monkeypatch, host):
    base, files = host
    data = pack_archive("kokoro-multi-lang-v1_0", "model.onnx")
    files["kokoro-multi-lang-v1_0.tar.bz2"] = data
    monkeypatch.setattr(speech, "KOKORO", speech.Pack("kokoro-multi-lang-v1_0", "kokoro", 1,
                                                     hashlib.sha256(data).hexdigest()))
    sp, _s = make_speech(tmp_path, monkeypatch, installed=False, base_url=base,
                         session_factory=aiohttp.ClientSession)
    try:
        sp.install()
        assert sp.status()["state"] == "installing"
        assert (await wait_install(sp))["state"] == "ready"
        assert (tmp_path / "speech" / "kokoro-multi-lang-v1_0" / "espeak-ng-data" / "phontab").is_file()
        assert not list((tmp_path / "tmp").glob("*"))  # the archive is gone
        assert (await sp.speak("Hello there"))[:4] == b"RIFF"
        await sp.remove()
        assert sp.status()["state"] == "missing" and not sp.running
    finally:
        await sp.close()


async def test_a_new_language_downloads_its_voice(tmp_path, monkeypatch, host):
    base, files = host
    pack = speech.other_pack("es")
    data = pack_archive(pack.name, pack.model)
    files[f"{pack.name}.tar.bz2"] = data
    sp, _s = make_speech(tmp_path, monkeypatch, base_url=base, session_factory=aiohttp.ClientSession)
    try:
        assert "es" not in sp.status()["languages"]
        with pytest.raises(UserError) as e:
            await sp.speak("Hola, ¿qué tal?", language="es")
        assert e.value.status == 409 and "Spanish" in e.value.message
        assert (await wait_install(sp))["state"] == "ready"
        assert "es" in sp.status()["languages"]
        assert (await sp.speak("Hola, ¿qué tal?", language="es"))[:4] == b"RIFF"
    finally:
        await sp.close()


async def test_damaged_or_unsafe_downloads_are_refused(tmp_path, monkeypatch, host):
    base, files = host
    files["kokoro-multi-lang-v1_0.tar.bz2"] = pack_archive("kokoro-multi-lang-v1_0", "model.onnx")
    sp, _s = make_speech(tmp_path, monkeypatch, installed=False, base_url=base,
                         session_factory=aiohttp.ClientSession)
    try:
        sp.install()  # the real checksum: this archive doesn't match it
        st = await wait_install(sp)
        assert st["state"] == "failed" and "checksum" in st["message"]
    finally:
        await sp.close()
    bad = pack_archive("kokoro-multi-lang-v1_0", "model.onnx", extra="../escape.txt")
    files["kokoro-multi-lang-v1_0.tar.bz2"] = bad
    monkeypatch.setattr(speech, "KOKORO", speech.Pack("kokoro-multi-lang-v1_0", "kokoro", 1,
                                                     hashlib.sha256(bad).hexdigest()))
    sp, _s = make_speech(tmp_path / "2", monkeypatch, installed=False, base_url=base,
                         session_factory=aiohttp.ClientSession)
    try:
        sp.install()
        st = await wait_install(sp)
        assert st["state"] == "failed" and "unsafe" in st["message"]
        assert not (tmp_path / "2" / "escape.txt").exists()
    finally:
        await sp.close()


async def test_cancel_download(tmp_path, monkeypatch, host):
    base, files = host
    files["kokoro-multi-lang-v1_0.tar.bz2"] = b"x" * 10

    sp, _s = make_speech(tmp_path, monkeypatch, installed=False, base_url=base,
                         session_factory=aiohttp.ClientSession)
    try:
        sp.install()
        await sp.cancel_install()
        assert sp.status()["state"] == "missing"
    finally:
        await sp.close()


# ---------------------------------------------------------------------------
# The real voice (when the model is here)
# ---------------------------------------------------------------------------

KOKORO_DIR = os.environ.get("ARCHITECT_TEST_KOKORO", "/tmp/tts-dl/kokoro-multi-lang-v1_0")


@pytest.mark.skipif(not (Path(KOKORO_DIR) / "model.onnx").is_file(), reason="the Kokoro model isn't on this computer")
async def test_real_kokoro_voice(tmp_path, monkeypatch):
    pytest.importorskip("sherpa_onnx")
    monkeypatch.delenv(speech.FAKE_ENV, raising=False)
    root = Path(KOKORO_DIR).parent
    if Path(KOKORO_DIR).name != speech.KOKORO.name:
        pytest.skip("the folder must be named like the download")
    sp = speech.Speech(root, tmp_path / "tmp", settings=lambda: {"speakVoice": "af_heart"},
                       hardware=lambda: {"cores": 4}, changed=lambda: None, log_sink=llamasrv.RingLog(100))
    try:
        data = await sp.speak("Hello. I have been expecting you. Would you like a cookie?")
        with wave.open(io.BytesIO(data)) as w:
            assert w.getframerate() == 24000
            seconds = w.getnframes() / w.getframerate()
        assert 2.0 < seconds < 8.0
        brisk = await sp.speak("Hello. I have been expecting you. Would you like a cookie?", speed="brisk")
        assert wav_seconds(brisk) < seconds
        british = await sp.speak("Good evening.", voice="bf_emma")
        assert wav_seconds(british) > 0.4
    finally:
        await sp.close()
