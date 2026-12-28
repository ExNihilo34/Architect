"""Tests for architect.llamasrv, run against tools/mockllama.py (in-process and as a subprocess)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web

from architect import engine, llamasrv
from architect.llamasrv import (
    PresetEntry,
    RingLog,
    RouterClient,
    RouterEvent,
    Supervisor,
    build_args,
    check_preset_entry,
    parse_router_event,
    parse_router_model,
    write_preset,
)
from architect.schema import UserError

ROOT = Path(__file__).resolve().parents[1]
MOCK_PATH = ROOT / "tools" / "mockllama.py"
KEY = "test-key-0123456789abcdefghijklmnopqrstuv"


def _load_mock():
    spec = importlib.util.spec_from_file_location("mockllama", MOCK_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mockllama"] = mod
    spec.loader.exec_module(mod)
    return mod


mockllama = _load_mock()


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def eventually(pred, timeout: float = 3.0, interval: float = 0.02, what: str = "condition"):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        result = pred()
        if result:
            return result
        if loop.time() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(interval)


# Force-kill a child: Windows has no SIGKILL (os.kill there calls TerminateProcess for any signal).
KILL = getattr(signal, "SIGKILL", signal.SIGTERM)


def pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie still "exists"; check /proc where available.
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


def _pid_alive_windows(pid: int) -> bool:
    # Not os.kill(pid, 0): on Windows that terminates the process.
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    process_query_limited_information, still_active = 0x1000, 259
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return ctypes.get_last_error() == 5  # access denied: it exists
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def test_pid_alive_does_not_harm_a_running_process():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert pid_alive(proc.pid)
        assert pid_alive(proc.pid)  # checking twice must not have stopped it
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait(10)
    assert not pid_alive(proc.pid)


# ---------------------------------------------------------------------------
# write_preset
# ---------------------------------------------------------------------------


def test_write_preset_layout_and_llama_cpp_roundtrip(tmp_path):
    p = tmp_path / "presets.ini"
    win_path = r"C:\Users\Alex\Models\Zeta 7B (new)\zeta-7b-Q4_K_M.gguf"
    entries = [
        PresetEntry("zeta-7b", model=win_path, args={"c": "8192"}),
        PresetEntry("alpha-12b", model="/models/alpha/alpha-00001-of-00002.gguf",
                    mmproj="/models/alpha/mmproj-F16.gguf",
                    args={"fit-ctx": "16384", "reasoning": "off", "temp": "0.7"}),
        PresetEntry("unsloth/gemma-4-12b-it-GGUF:Q4_K_M", args={"no-mmproj": "true"}),
    ]
    write_preset(p, {"jinja": "true", "flash-attn": "auto"}, entries)
    raw = p.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in raw
    assert raw.decode("utf-8") == (
        "version = 1\n"
        "\n"
        "[*]\n"
        "jinja = true\n"
        "flash-attn = auto\n"
        "\n"
        "[alpha-12b]\n"
        "model = /models/alpha/alpha-00001-of-00002.gguf\n"
        "mmproj = /models/alpha/mmproj-F16.gguf\n"
        "fit-ctx = 16384\n"
        "reasoning = off\n"
        "temp = 0.7\n"
        "\n"
        "[unsloth/gemma-4-12b-it-GGUF:Q4_K_M]\n"
        "no-mmproj = true\n"
        "\n"
        "[zeta-7b]\n"
        f"model = {win_path}\n"
        "c = 8192\n"
    )
    parsed = mockllama.parse_ini(raw.decode("utf-8"))
    assert parsed["default"] == {"version": "1"}
    assert parsed["*"] == {"jinja": "true", "flash-attn": "auto"}
    assert parsed["zeta-7b"] == {"model": win_path, "c": "8192"}
    assert parsed["alpha-12b"]["mmproj"] == "/models/alpha/mmproj-F16.gguf"
    assert parsed["unsloth/gemma-4-12b-it-GGUF:Q4_K_M"] == {"no-mmproj": "true"}


def test_write_preset_converts_simple_types_and_unicode(tmp_path):
    p = tmp_path / "presets.ini"
    write_preset(p, {"models-autoload": True, "threads": 8, "temp": 0.75},
                 [PresetEntry("büro-model", model="/home/jürgen/Модели/a.gguf", args={"mlock": False})])
    parsed = mockllama.parse_ini(p.read_text(encoding="utf-8"))
    assert parsed["*"] == {"models-autoload": "true", "threads": "8", "temp": "0.75"}
    assert parsed["büro-model"] == {"model": "/home/jürgen/Модели/a.gguf", "mlock": "false"}


def test_write_preset_empty(tmp_path):
    p = tmp_path / "sub" / "presets.ini"
    write_preset(p, {}, [])
    assert p.read_text() == "version = 1\n\n[*]\n"


@pytest.mark.parametrize("bad", [";", "#", "[", "]", "\n", "\r", "\x00"])
def test_write_preset_rejects_unsafe_ids(tmp_path, bad):
    with pytest.raises(ValueError, match="name contains"):
        write_preset(tmp_path / "p.ini", {}, [PresetEntry(f"bad{bad}id", model="/m.gguf")])


@pytest.mark.parametrize("field_name,value", [
    ("model", "/models/a;b/x.gguf"),
    ("model", "C:\\Models\\#1\\x.gguf"),
    ("model", "/models/line\nbreak.gguf"),
    ("model", "/models/del\x7f.gguf"),
    ("mmproj", "/models/bad\udcff.gguf"),  # an undecodable file name
])
def test_write_preset_rejects_unsafe_paths_and_names_entry(tmp_path, field_name, value):
    entry = PresetEntry("good-id", **{field_name: value})
    with pytest.raises(ValueError, match=r"Model 'good-id'.*file path contains.*Rename"):
        write_preset(tmp_path / "p.ini", {}, [entry])
    with pytest.raises(ValueError, match=r"Model 'good-id'"):
        check_preset_entry(entry)
    assert not (tmp_path / "p.ini").exists()


@pytest.mark.parametrize("value", ["/models/[vision]/mmproj.gguf", "/models/a]b.gguf",
                                   "C:\\Users\\Jo\\Models\\Qwen3 [Q4_K_M]\\x.gguf"])
def test_write_preset_allows_brackets_in_paths(tmp_path, value):
    """llama.cpp's INI reader only treats [ ] as a section at the start of a line, so brackets
    inside a value are fine (they are common in downloaded folder names)."""
    p = tmp_path / "p.ini"
    write_preset(p, {}, [PresetEntry("good-id", model=value, mmproj=value)])
    text = p.read_text(encoding="utf-8")
    assert f"model = {value}\n" in text and f"mmproj = {value}\n" in text


@pytest.mark.parametrize("args,match", [
    ({"temp": "0.7 # hot"}, "setting 'temp' contains '#'"),
    ({"chat-template-kwargs": '{"a":1};'}, "contains ';'"),
    ({"c": " 4096"}, "starts or ends with a space"),
    ({"c": "4096\t"}, "starts or ends with a space"),
    ({"bad key": "1"}, "not a valid llama.cpp option name"),
    ({"-c": "1"}, "not a valid llama.cpp option name"),
    ({"version": "2"}, "not a valid llama.cpp option name"),
    ({"": "1"}, "not a valid llama.cpp option name"),
    ({"model": "/x.gguf"}, "given twice"),
    ({"c": ["4096"]}, "must be text"),
    ({"temp": float("nan")}, "not a valid number"),
])
def test_write_preset_rejects_bad_args(tmp_path, args, match):
    entry = PresetEntry("m1", model="/m.gguf", args=args)
    with pytest.raises(ValueError, match=match):
        write_preset(tmp_path / "p.ini", {}, [entry])


def test_write_preset_rejects_bad_global_args(tmp_path):
    with pytest.raises(ValueError, match="Global llama.cpp settings.*contains '#'"):
        write_preset(tmp_path / "p.ini", {"alias": "a#b"}, [])


@pytest.mark.parametrize("ids,match", [
    (["dup", "dup"], "same name"),
    (["org/repo:q4_k_m", "org/repo:Q4_K_M"], "same name"),
    (["*"], "reserved"),
    ([""], "no name"),
    ([" padded"], "starts or ends with a space"),
])
def test_write_preset_rejects_bad_entry_sets(tmp_path, ids, match):
    with pytest.raises(ValueError, match=match):
        write_preset(tmp_path / "p.ini", {}, [PresetEntry(i, model="/m.gguf") for i in ids])


def test_write_preset_keeps_old_file_on_error(tmp_path):
    p = tmp_path / "presets.ini"
    write_preset(p, {}, [PresetEntry("ok", model="/ok.gguf")])
    before = p.read_bytes()
    with pytest.raises(ValueError):
        write_preset(p, {}, [PresetEntry("ok", model="/ok.gguf"), PresetEntry("bad", model="/a;b.gguf")])
    assert p.read_bytes() == before
    assert [x.name for x in tmp_path.iterdir()] == ["presets.ini"]


# ---------------------------------------------------------------------------
# build_args
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("settings,backend,cmax,gpu,auto,expected", [
    # Context: Auto on GPU -> fit-ctx floor; Auto on CPU -> exact auto_ctx
    ({}, "cuda", 131072, True, 8192, {"fit-ctx": "16384"}),
    ({"contextSize": 0}, "vulkan", 8192, True, 8192, {"fit-ctx": "8192"}),
    ({"contextSize": None}, "cuda", 0, True, 8192, {"fit-ctx": "16384"}),
    ({}, "cpu", 131072, False, 8192, {"c": "8192"}),
    ({}, "cpu", 131072, True, 16384, {"c": "16384"}),  # CPU build on a PC that has a GPU
    ({}, "cuda", 131072, False, 8192, {"c": "8192"}),  # no usable GPU
    ({}, "cpu", 4096, False, 0, {"c": "4096"}),  # auto_ctx unknown -> min(8192, context_max)
    ({}, "cpu", 0, False, 0, {"c": "8192"}),
    ({"contextSize": -1}, "cuda", 131072, True, 8192, {"c": "0"}),
    ({"contextSize": -1}, "cpu", 131072, False, 8192, {"c": "0"}),
    ({"contextSize": 32768}, "cuda", 131072, True, 8192, {"c": "32768"}),
    ({"contextSize": 4096}, "cpu", 131072, False, 8192, {"c": "4096"}),
    ({"contextSize": -7}, "cuda", 0, True, 0, {"fit-ctx": "16384"}),
    ({"contextSize": "lots"}, "cpu", 0, False, 2048, {"c": "2048"}),
    ({"contextSize": True}, "cpu", 0, False, 2048, {"c": "2048"}),
    # GPU layers
    ({"contextSize": 4096, "gpuLayers": ""}, "cuda", 0, True, 0, {"c": "4096"}),
    ({"contextSize": 4096, "gpuLayers": "auto"}, "cuda", 0, True, 0, {"c": "4096"}),
    ({"contextSize": 4096, "gpuLayers": "AUTO"}, "cuda", 0, True, 0, {"c": "4096"}),
    ({"contextSize": 4096, "gpuLayers": "all"}, "cuda", 0, True, 0, {"c": "4096", "n-gpu-layers": "all"}),
    ({"contextSize": 4096, "gpuLayers": " All "}, "cuda", 0, True, 0, {"c": "4096", "n-gpu-layers": "all"}),
    ({"contextSize": 4096, "gpuLayers": "35"}, "cuda", 0, True, 0, {"c": "4096", "n-gpu-layers": "35"}),
    ({"contextSize": 4096, "gpuLayers": "007"}, "cuda", 0, True, 0, {"c": "4096", "n-gpu-layers": "7"}),
    ({"contextSize": 4096, "gpuLayers": 0}, "cuda", 0, True, 0, {"c": "4096", "n-gpu-layers": "0"}),
    ({"contextSize": 4096, "gpuLayers": "-1"}, "cuda", 0, True, 0, {"c": "4096"}),
    ({"contextSize": 4096, "gpuLayers": "many"}, "cuda", 0, True, 0, {"c": "4096"}),
    ({"contextSize": 4096, "gpuLayers": "٣"}, "cuda", 0, True, 0, {"c": "4096"}),  # non-ASCII digit
    ({"contextSize": 4096, "gpuLayers": True}, "cuda", 0, True, 0, {"c": "4096"}),
    # Thinking
    ({"contextSize": 4096, "thinking": "on"}, "cuda", 0, True, 0, {"c": "4096", "reasoning": "on"}),
    ({"contextSize": 4096, "thinking": "OFF"}, "cuda", 0, True, 0, {"c": "4096", "reasoning": "off"}),
    ({"contextSize": 4096, "thinking": "auto"}, "cuda", 0, True, 0, {"c": "4096"}),
    ({"contextSize": 4096, "thinking": ""}, "cuda", 0, True, 0, {"c": "4096"}),
    ({"contextSize": 4096, "thinking": True}, "cuda", 0, True, 0, {"c": "4096"}),
    # Sampling
    ({"contextSize": 4096, "temperature": 0.7, "topP": 0.95, "topK": 40, "minP": 0.05, "presencePenalty": 1.5},
     "cuda", 0, True, 0,
     {"c": "4096", "temp": "0.7", "top-p": "0.95", "top-k": "40", "min-p": "0.05", "presence-penalty": "1.5"}),
    ({"contextSize": 4096, "temperature": 0, "topK": 40.0}, "cuda", 0, True, 0,
     {"c": "4096", "temp": "0", "top-k": "40"}),
    ({"contextSize": 4096, "temperature": "hot", "topP": None, "minP": float("nan"), "presencePenalty": True},
     "cuda", 0, True, 0, {"c": "4096"}),
    # Vision
    ({"contextSize": 4096, "vision": False}, "cuda", 0, True, 0, {"c": "4096", "no-mmproj": "true"}),
    ({"contextSize": 4096, "vision": True}, "cuda", 0, True, 0, {"c": "4096"}),
    ({"contextSize": 4096, "vision": None}, "cuda", 0, True, 0, {"c": "4096"}),
])
def test_build_args(settings, backend, cmax, gpu, auto, expected):
    assert build_args(settings, backend, cmax, gpu, auto) == expected


def test_build_args_everything_and_none_settings():
    s = {"contextSize": 0, "gpuLayers": "all", "thinking": "on", "temperature": 1.0, "topP": 0.9, "topK": 20,
         "minP": 0.0, "presencePenalty": 0.0, "vision": False, "systemPrompt": "ignored"}
    assert build_args(s, "cuda", 262144, True, 8192) == {
        "fit-ctx": "16384", "n-gpu-layers": "all", "reasoning": "on", "temp": "1", "top-p": "0.9", "top-k": "20",
        "min-p": "0", "presence-penalty": "0", "no-mmproj": "true"}
    assert build_args(None, "cpu", 0, False, 16384) == {"c": "16384"}  # type: ignore[arg-type]


def test_build_args_output_is_valid_preset(tmp_path):
    args = build_args({"temperature": 1e-5, "gpuLayers": "all", "thinking": "off"}, "cuda", 32768, True, 8192)
    write_preset(tmp_path / "p.ini", {}, [PresetEntry("m", model="/m.gguf", args=args)])
    parsed = mockllama.parse_ini((tmp_path / "p.ini").read_text())
    assert parsed["m"]["temp"] == "1e-05"
    assert parsed["m"]["fit-ctx"] == "16384"


# ---------------------------------------------------------------------------
# RingLog
# ---------------------------------------------------------------------------


def test_ringlog_tail_and_line_handling():
    rl = RingLog(lines=3)
    for i in range(5):
        rl.write(f"line {i}")
    assert rl.tail() == "line 2\nline 3\nline 4"
    assert rl.tail(2) == "line 3\nline 4"
    assert rl.tail(0) == "" and rl.tail(-1) == ""
    rl.write("a\nb\n")
    assert rl.tail(3) == "line 4\na\nb"
    rl.write("\x1b[32mgreen\x1b[0m")
    rl.write("progress 10%\rprogress 50%\rprogress 100%\r\n")
    assert rl.tail(2) == "green\nprogress 100%"
    rl.write("x" * (RingLog.MAX_LINE + 10))
    assert rl.tail(1).endswith(" [...]") and len(rl.tail(1)) == RingLog.MAX_LINE + 6


def test_ringlog_file_rotation(tmp_path):
    path = tmp_path / "logs" / "server.log"
    rl = RingLog(lines=50, file_path=str(path))
    rl.max_bytes = 300
    for i in range(200):
        rl.write(f"line {i:04d} " + "x" * 20)
    rl.close()
    names = sorted(p.name for p in path.parent.iterdir())
    assert names == ["server.log", "server.log.1", "server.log.2", "server.log.3"]
    for p in path.parent.iterdir():
        assert p.stat().st_size <= 300
    current = path.read_text().splitlines()
    assert current[-1].startswith("line 0199")
    older = (path.parent / "server.log.1").read_text().splitlines()
    assert int(older[-1].split()[1]) + 1 == int(current[0].split()[1])  # continuous across files
    assert rl.tail(1).startswith("line 0199")


def test_ringlog_appends_to_existing_file_and_counts_its_size(tmp_path):
    path = tmp_path / "server.log"
    path.write_text("y" * 250 + "\n")
    rl = RingLog(file_path=str(path))
    rl.max_bytes = 300
    rl.write("z" * 100)
    rl.close()
    assert (tmp_path / "server.log.1").read_text().startswith("y")
    assert path.read_text() == "z" * 100 + "\n"


def test_ringlog_thread_safety(tmp_path):
    path = tmp_path / "server.log"
    rl = RingLog(lines=10000, file_path=str(path))
    errors = []

    def worker(n: int) -> None:
        try:
            for i in range(500):
                rl.write(f"t{n}-{i:03d}-" + "abcdefghij" * 3)
                if i % 50 == 0:
                    rl.tail(20)
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    rl.close()
    assert not errors
    lines = rl.tail(100000).split("\n")
    assert len(lines) == 4000
    file_lines = path.read_text().splitlines()
    assert sorted(file_lines) == sorted(lines)
    pattern = re.compile(r"t\d-\d{3}-(abcdefghij){3}\Z")
    assert all(pattern.match(x) for x in file_lines)


def test_ringlog_unwritable_file_does_not_raise(tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file")
    rl = RingLog(file_path=str(blocker / "server.log"))
    rl.write("still kept in memory")
    rl.write("and again")
    assert rl.tail() == "still kept in memory\nand again"


# ---------------------------------------------------------------------------
# Supervisor (tools/mockllama.py runs as the server binary)
# ---------------------------------------------------------------------------


@pytest.fixture
async def make_sup(tmp_path):
    created: list[Supervisor] = []

    def make(server_path: str | Path = MOCK_PATH, *, env: dict | None = None, preset: bool = True,
             **kw) -> tuple[Supervisor, list[tuple[str, str]]]:
        preset_path = tmp_path / "presets.ini"
        if preset and not preset_path.exists():
            write_preset(preset_path, {}, [PresetEntry("alpha", model=str(tmp_path / "alpha.gguf"))])
        states: list[tuple[str, str]] = []
        kw.setdefault("port", free_port())
        sup = Supervisor(str(server_path), str(preset_path), str(tmp_path / "internal.key"),
                         env={"MOCKLLAMA_SPEED": "25", **(env or {})}, log=RingLog(),
                         on_state=lambda s, m: states.append((s, m)), **kw)
        sup.RESTART_DELAYS = (0.05, 0.1, 0.2)
        created.append(sup)
        return sup, states

    yield make
    for sup in created:
        await sup.stop()


async def test_supervisor_start_health_stop(make_sup, tmp_path):
    sup, states = make_sup()
    assert sup.state == "stopped" and sup.base_url is None and sup.client is None
    await asyncio.wait_for(sup.start(), 5)
    assert sup.state == "running"
    assert [s for s, _ in states] == ["starting", "running"]
    assert sup.base_url == f"http://127.0.0.1:{sup.port}"
    key_file = tmp_path / "internal.key"
    assert key_file.read_text() == sup.api_key + "\n"
    assert len(sup.api_key) >= 43
    if sys.platform != "win32":  # Windows has no POSIX permission bits (the folder's ACL applies)
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert sup.client is not None and await sup.client.health()
    ids = [m.id for m in await sup.client.models()]
    assert "alpha" in ids and mockllama.CACHE_MODEL_ID in ids
    pid = sup.pid
    assert pid and pid_alive(pid)
    assert "server is listening" in sup.log.tail()
    assert "--models-preset" in sup.log.tail()

    await sup.start()  # already running: no-op
    assert sup.pid == pid

    await asyncio.wait_for(sup.stop(), 5)
    assert sup.state == "stopped" and sup.pid is None
    assert sup.base_url is None and sup.api_key is None and sup.client is None
    assert not pid_alive(pid)

    # the key is created once and reused
    old_key = key_file.read_text()
    await asyncio.wait_for(sup.start(), 5)
    assert key_file.read_text() == old_key
    await sup.stop()


async def test_supervisor_stop_unloads_models_first(make_sup):
    sup, _ = make_sup()
    await asyncio.wait_for(sup.start(), 5)
    client = sup.client
    await client.load("alpha")

    async def loaded():
        return any(m.id == "alpha" and m.status == "loaded" for m in await client.models())

    for _ in range(100):
        if await loaded():
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("alpha did not load")
    await asyncio.wait_for(sup.stop(), 5)
    tail = sup.log.tail()
    assert "unloading model 'alpha'" in tail
    assert tail.index("unloading model 'alpha'") < tail.index("[architect] Stopping llama.cpp")


async def test_supervisor_start_failure_reports_log_lines(make_sup, tmp_path):
    (tmp_path / "presets.ini").write_text("[broken\nmodel = x\n")
    sup, states = make_sup()
    with pytest.raises(UserError) as ei:
        await asyncio.wait_for(sup.start(), 5)
    msg = ei.value.message
    assert "llama.cpp stopped while starting (exit code 1)" in msg
    assert "failed to parse server config file" in msg
    assert "couldn't read Architect's model list" in msg  # plain-English hint
    assert sup.state == "error" and sup.message == msg
    assert [s for s, _ in states] == ["starting", "error"]
    assert sup.pid is None


async def test_supervisor_missing_binary_and_preset(make_sup, tmp_path):
    sup, _ = make_sup(server_path=tmp_path / "nope" / "llama-server.exe")
    with pytest.raises(UserError, match="can't find llama.cpp"):
        await sup.start()
    assert sup.state == "error"

    (tmp_path / "presets.ini").unlink()
    sup2, _ = make_sup(preset=False)
    with pytest.raises(UserError, match="model list for llama.cpp is missing"):
        await sup2.start()
    assert sup2.state == "error"


async def test_supervisor_start_timeout_kills_process(make_sup, tmp_path):
    sleeper = tmp_path / "sleeper.py"
    sleeper.write_text("import time\nprint('sleeping', flush=True)\ntime.sleep(30)\n")
    sup, _ = make_sup(server_path=sleeper)
    sup.START_TIMEOUT = 0.5
    with pytest.raises(UserError, match="didn't finish starting within 0.5 seconds"):
        await asyncio.wait_for(sup.start(), 5)
    assert sup.state == "error" and sup.pid is None
    assert "sleeping" in sup.log.tail()


async def test_supervisor_stop_during_start_returns_quickly(make_sup, tmp_path):
    sleeper = tmp_path / "sleeper.py"
    sleeper.write_text("import time\ntime.sleep(30)\n")
    sup, states = make_sup(server_path=sleeper)
    start = asyncio.create_task(sup.start())
    await eventually(lambda: sup.pid, what="process start")
    pid = sup.pid
    await asyncio.wait_for(sup.stop(), 3)
    with pytest.raises(UserError, match="stopped before it finished starting"):
        await asyncio.wait_for(start, 3)
    assert sup.state == "stopped"
    assert "error" not in [s for s, _ in states]
    assert not pid_alive(pid)


async def test_supervisor_restart(make_sup):
    sup, states = make_sup()
    await asyncio.wait_for(sup.start(), 5)
    pid1, client1 = sup.pid, sup.client
    await asyncio.wait_for(sup.restart(), 5)
    assert sup.state == "running"
    assert sup.pid and sup.pid != pid1 and not pid_alive(pid1)
    assert sup.client is client1  # same port + key: the client object is kept
    assert await sup.client.health()
    assert [s for s, _ in states] == ["starting", "running", "restarting", "running"]


async def test_supervisor_restart_when_stopped_starts(make_sup):
    sup, states = make_sup()
    await asyncio.wait_for(sup.restart(), 5)
    assert sup.state == "running" and sup.pid


async def test_supervisor_crash_is_detected_and_restarted(make_sup):
    sup, states = make_sup()
    await asyncio.wait_for(sup.start(), 5)
    pid1 = sup.pid
    os.kill(pid1, KILL)
    await eventually(lambda: ("restarting", llamasrv.MSG_CRASHED) in states, what="restarting state")
    await eventually(lambda: sup.state == "running" and sup.pid not in (None, pid1), timeout=4,
                     what="automatic restart")
    assert await sup.client.health()
    assert [s for s, _ in states] == ["starting", "running", "restarting", "running"]
    assert "exited with code" in sup.log.tail()


async def test_supervisor_crash_loop_ends_in_error(make_sup):
    sup, states = make_sup(env={"MOCKLLAMA_EXIT_AFTER": "0.45"})
    await asyncio.wait_for(sup.start(), 5)
    await eventually(lambda: sup.state == "error", timeout=4.5, what="error state")
    assert sup.message == llamasrv.MSG_CRASH_LOOP
    assert "keeps stopping" in sup.message
    names = [s for s, _ in states]
    # usually starting, running, (restarting, running) x2, error; a restart that crashes before its
    # first health check also counts as a crash, so only the invariants are checked
    assert names[:3] == ["starting", "running", "restarting"] and names[-1] == "error"
    assert names.count("error") == 1 and set(names) == {"starting", "running", "restarting", "error"}
    assert sup.log.tail().count("exited with code 3") == 3
    await asyncio.sleep(0.3)
    assert sup.state == "error" and sup.pid is None  # no more restarts

    # an explicit start clears the crash history
    sup.env.pop("MOCKLLAMA_EXIT_AFTER")
    await asyncio.wait_for(sup.start(), 5)
    assert sup.state == "running"


async def test_supervisor_port_zero_uses_range(make_sup):
    p1, p2 = free_port(), free_port()
    while p2 == p1:
        p2 = free_port()
    sup, _ = make_sup(port=0)
    sup.PORT_RANGE = [p1, p2]
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", p1))
        busy.listen()
        assert sup._choose_port() == p2
        await asyncio.wait_for(sup.start(), 5)
        assert sup.base_url == f"http://127.0.0.1:{p2}"
    await sup.stop()
    # the last port is preferred on the next start, so the URL stays the same
    sup.PORT_RANGE = [p1]
    assert sup._choose_port() == p2


def test_supervisor_port_fallback_when_range_is_full():
    sup = Supervisor("/x/llama-server", "/x/p.ini", "/x/k")
    socks = []
    try:
        ports = []
        for _ in range(2):
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            s.listen()
            socks.append(s)
            ports.append(s.getsockname()[1])
        sup.PORT_RANGE = ports
        chosen = sup._choose_port()
        assert chosen not in ports and 0 < chosen < 65536
    finally:
        for s in socks:
            s.close()
    sup2 = Supervisor("/x/llama-server", "/x/p.ini", "/x/k", port=12345)
    assert sup2._choose_port() == 12345


def test_supervisor_command_line_and_environment(tmp_path, monkeypatch):
    sup = Supervisor("/opt/llama/llama-server", "rel/presets.ini", str(tmp_path / "k"), models_max=2,
                     sleep_idle_seconds=600, extra_args=["--flash-attn", "auto"], env={"LLAMA_CACHE": "/c"})
    cmd = sup._command(18085)
    assert cmd == ["/opt/llama/llama-server", "--models-preset", os.path.abspath("rel/presets.ini"),
                   "--models-max", "2", "--host", "127.0.0.1", "--port", "18085",
                   "--api-key-file", str(tmp_path / "k"), "--sleep-idle-seconds", "600", "--flash-attn", "auto"]
    no_sleep = Supervisor("/opt/llama/llama-server", "p.ini", "k")._command(1)
    assert "--sleep-idle-seconds" not in no_sleep
    assert "--models-max" in no_sleep and no_sleep[no_sleep.index("--models-max") + 1] == "1"
    py = Supervisor(str(MOCK_PATH), "p.ini", "k")._command(1)
    assert py[:3] == [sys.executable, "-u", str(MOCK_PATH)]

    monkeypatch.setenv("LLAMA_ARG_MODEL", "/some/model.gguf")
    monkeypatch.setenv("LLAMA_ARG_HF_REPO", "x/y")
    monkeypatch.setenv("ARCHITECT_TEST_VAR", "kept")
    monkeypatch.setenv("ARCHITECT_GITHUB_TOKEN", "ghp_secret")  # Architect's own, for llama.cpp release checks
    env = sup._environment()
    assert "LLAMA_ARG_MODEL" not in env and "LLAMA_ARG_HF_REPO" not in env
    assert "ARCHITECT_GITHUB_TOKEN" not in env and "ghp_secret" not in env.values()
    assert env["ARCHITECT_TEST_VAR"] == "kept" and env["LLAMA_CACHE"] == "/c"
    assert engine.GITHUB_TOKEN_ENV in llamasrv._ENV_DROP  # the two modules name the same variable


def test_key_file_created_once_and_repaired(tmp_path):
    path = str(tmp_path / "internal.key")
    k1 = llamasrv._read_or_create_key(path)
    assert re.fullmatch(r"[A-Za-z0-9_\-]{43}", k1)
    assert llamasrv._read_or_create_key(path) == k1
    Path(path).write_text(f"# comment\n{k1}\n\n", newline="")  # LF only: CRLF counts as damaged (see below)
    assert llamasrv._read_or_create_key(path) == k1
    for bad in ("", "short\n", f"{k1}\n{k1}x\n", f"{k1} \n", f"{k1}\r\n"):
        Path(path).write_text(bad, newline="")
        k = llamasrv._read_or_create_key(path)
        assert k != k1 and Path(path).read_text() == k + "\n"
        k1 = k


# ---------------------------------------------------------------------------
# RouterClient against the in-process mock
# ---------------------------------------------------------------------------


@pytest.fixture
async def mock_router(tmp_path):
    started = []

    async def make(models_max: int = 1, key: str = KEY, **kw) -> SimpleNamespace:
        preset = tmp_path / "presets.ini"
        if not preset.exists():
            write_preset(preset, {}, [
                PresetEntry("alpha", model=str(tmp_path / "alpha.gguf")),
                PresetEntry("beta", model=str(tmp_path / "beta.gguf"), mmproj=str(tmp_path / "mmproj.gguf")),
            ])
        kw.setdefault("speed", 25.0)
        kw.setdefault("fail_load", set())
        kw.setdefault("fail_download", set())
        app = mockllama.create_app(str(preset), key, models_max, **kw)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        url = f"http://127.0.0.1:{port}"
        client = RouterClient(url, key)
        started.append((runner, client))
        return SimpleNamespace(router=app[mockllama.ROUTER_KEY], client=client, url=url, runner=runner, preset=preset)

    yield make
    for runner, client in started:
        await client.close()
        await runner.cleanup()


class EventLog:
    """Collects RouterClient.events() in the background."""

    def __init__(self, client: RouterClient):
        self.client = client
        self.events: list[RouterEvent] = []
        self.ended = False
        self.task: asyncio.Task | None = None

    async def start(self, router) -> EventLog:
        self.task = asyncio.create_task(self._run())
        await eventually(lambda: router.subscribers, what="SSE subscription")
        return self

    async def _run(self) -> None:
        async for ev in self.client.events():
            self.events.append(ev)
        self.ended = True

    async def wait_for(self, pred, timeout: float = 3.0, what: str = "event") -> RouterEvent:
        return await eventually(lambda: next((e for e in self.events if pred(e)), None), timeout, what=what)

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await self.task


async def test_client_health_and_auth(mock_router):
    m = await mock_router()
    assert await m.client.health()
    bad = RouterClient(m.url, "wrong-key")
    try:
        assert await bad.health()  # /health is public
        with pytest.raises(UserError, match="refused Architect's key"):
            await bad.models()
    finally:
        await bad.close()
    down = RouterClient(f"http://127.0.0.1:{free_port()}", KEY)
    try:
        assert not await down.health()
        with pytest.raises(UserError) as ei:
            await down.models()
        assert ei.value.message == llamasrv.MSG_UNREACHABLE and ei.value.status == 503
        with pytest.raises(UserError, match="can't reach"):
            async for _ in down.events():
                pass
    finally:
        await down.close()
    await m.client.close()
    assert not await m.client.health()
    with pytest.raises(UserError):
        await m.client.models()


async def test_client_with_shared_session(mock_router):
    m = await mock_router()
    async with aiohttp.ClientSession() as session:
        c = RouterClient(m.url + "/", KEY, session=session)
        assert c.base_url == m.url
        assert len(await c.models()) == 3
        await c.close()
        assert not session.closed  # a shared session stays open


async def test_client_models(mock_router, tmp_path):
    m = await mock_router()
    models = {x.id: x for x in await m.client.models()}
    assert set(models) == {"alpha", "beta", mockllama.CACHE_MODEL_ID}
    a = models["alpha"]
    assert a.path == str(tmp_path / "alpha.gguf")
    assert (a.source, a.status, a.failed, a.can_remove) == ("preset", "unloaded", False, False)
    assert a.input_modalities == ["text"] and a.context_length == 32768
    assert models["beta"].input_modalities == ["text", "image"]
    c = models[mockllama.CACHE_MODEL_ID]
    assert (c.source, c.can_remove, c.path) == ("cache", True, "")


async def test_client_load_unload_and_events(mock_router):
    m = await mock_router()
    ev = await EventLog(m.client).start(m.router)
    await m.client.load("beta")
    loaded = await ev.wait_for(lambda e: e.model == "beta" and e.status == "loaded", what="loaded")
    assert loaded.event == "model_status" and loaded.progress == 1.0 and loaded.raw["event"] == "status_change"
    progress = [e.progress for e in ev.events if e.model == "beta" and e.status == "loading"]
    assert progress[0] == 0.0 and progress[-1] == 1.0
    assert progress == sorted(progress) and any(0.4 < p < 0.6 for p in progress)  # two stages
    info = {x.id: x for x in await m.client.models()}["beta"]
    assert info.status == "loaded" and info.load_progress == 1.0
    await m.client.load("beta")  # already loaded: fine
    await m.client.unload("beta")
    unloaded = await ev.wait_for(lambda e: e.model == "beta" and e.status == "unloaded", what="unloaded")
    assert unloaded.exit_code == 0 and not unloaded.failed
    await eventually(lambda: m.router.models["beta"].status == "unloaded")
    await m.client.unload("beta")  # not running: fine
    await ev.stop()


async def test_client_load_errors(mock_router):
    m = await mock_router()
    with pytest.raises(UserError) as ei:
        await m.client.load("nope")
    assert ei.value.status == 404 and "doesn't know the model 'nope'" in ei.value.message
    with pytest.raises(UserError, match="No model was chosen"):
        await m.client.load("")
    with pytest.raises(UserError, match="couldn't unload nope"):
        await m.client.unload("nope")


async def test_client_lru_unload(mock_router):
    m = await mock_router(models_max=1)
    ev = await EventLog(m.client).start(m.router)
    await m.client.load("alpha")
    await ev.wait_for(lambda e: e.model == "alpha" and e.status == "loaded")
    await m.client.load("beta")
    await ev.wait_for(lambda e: e.model == "alpha" and e.status == "unloaded", what="LRU unload")
    await ev.wait_for(lambda e: e.model == "beta" and e.status == "loaded")
    await ev.stop()


async def test_client_failed_load(mock_router):
    m = await mock_router(fail_load={"alpha"})
    ev = await EventLog(m.client).start(m.router)
    await m.client.load("alpha")
    failed = await ev.wait_for(lambda e: e.model == "alpha" and e.status == "unloaded", what="failure")
    assert failed.failed and failed.exit_code == 1
    info = {x.id: x for x in await m.client.models()}["alpha"]
    assert info.failed and info.exit_code == 1 and info.status == "unloaded"
    await ev.stop()


async def test_client_download_and_delete(mock_router):
    m = await mock_router()
    ev = await EventLog(m.client).start(m.router)
    mid = "unsloth/gemma-4-12b-it-GGUF:Q4_K_M"
    await m.client.download(mid)
    assert m.router.models[mid].sidecars == ["mmproj"]
    await ev.wait_for(lambda e: e.model == mid and e.event == "download_finished", what="download_finished")
    prog = [e for e in ev.events if e.model == mid and e.event == "download_progress"]
    assert prog and prog[0].status == "downloading"
    assert prog[-1].progress == 1.0
    assert len(prog[-1].download) == 2  # model file + mmproj
    for url in prog[-1].download:  # each file's bytes only grow (overall % can dip when a new file starts)
        done = [e.download[url][0] for e in prog if url in e.download]
        assert done == sorted(done)
    assert all(total > 0 and done == total for done, total in prog[-1].download.values())
    models = {x.id: x for x in await m.client.models()}
    assert models[mid].source == "cache" and models[mid].status == "unloaded"
    assert "image" in models[mid].input_modalities

    await m.client.delete(mid)
    await ev.wait_for(lambda e: e.model == mid and e.event == "model_remove", what="model_remove")
    assert mid not in {x.id for x in await m.client.models()}

    with pytest.raises(UserError, match="couldn't download not a repo"):
        await m.client.download("not a repo")
    with pytest.raises(UserError, match="couldn't delete alpha.*not removable"):
        await m.client.delete("alpha")
    await ev.stop()


async def test_client_download_failure_and_cancel(mock_router):
    m = await mock_router(fail_download={"org/broken-GGUF:Q4_K_M"})
    ev = await EventLog(m.client).start(m.router)
    await m.client.download("org/broken-GGUF:Q4_K_M")
    failed = await ev.wait_for(lambda e: e.event == "download_failed", what="download_failed")
    assert failed.failed and failed.model == "org/broken-GGUF:Q4_K_M"

    m.router.speed = 1.0  # slow enough to cancel half-way
    await m.client.download("org/slow-GGUF:Q8_0")
    await ev.wait_for(lambda e: e.model == "org/slow-GGUF:Q8_0" and e.event == "download_progress")
    await m.client.delete("org/slow-GGUF:Q8_0")
    cancelled = await ev.wait_for(lambda e: e.model == "org/slow-GGUF:Q8_0" and e.event == "download_failed")
    assert not cancelled.failed
    await ev.wait_for(lambda e: e.model == "org/slow-GGUF:Q8_0" and e.event == "model_remove")
    await ev.stop()


async def test_client_reload_picks_up_new_presets(mock_router, tmp_path):
    m = await mock_router()
    ev = await EventLog(m.client).start(m.router)
    write_preset(m.preset, {}, [PresetEntry("alpha", model="/a.gguf"), PresetEntry("gamma", model="/g.gguf")])
    assert "gamma" not in {x.id for x in await m.client.models()}
    ids = {x.id for x in await m.client.models(reload=True)}
    assert ids == {"alpha", "gamma", mockllama.CACHE_MODEL_ID}
    reload_ev = await ev.wait_for(lambda e: e.event == "models_reload")
    assert reload_ev.model == "*"
    await ev.stop()


async def test_client_events_end_when_server_stops(mock_router):
    m = await mock_router()
    ev = await EventLog(m.client).start(m.router)
    await m.runner.cleanup()
    await eventually(lambda: ev.ended, timeout=3, what="end of the event stream")
    assert ev.task is not None and ev.task.exception() is None


async def test_client_events_older_event_name(mock_router):
    m = await mock_router(status_event="model_status")
    ev = await EventLog(m.client).start(m.router)
    await m.client.load("alpha")
    e = await ev.wait_for(lambda e: e.status == "loaded")
    assert e.event == "model_status" and e.raw["event"] == "model_status"
    await ev.stop()


# -- chat ---------------------------------------------------------------------


def collector():
    deltas: list[tuple[str, str]] = []
    return deltas, lambda c, r: deltas.append((c, r))


async def test_chat_stream_content_reasoning_and_stats(mock_router):
    m = await mock_router()
    deltas, on_delta = collector()
    result = await asyncio.wait_for(m.client.chat_stream(
        "alpha", [{"role": "system", "content": "Be brief."},
                  {"role": "user", "content": "Please think, then show a table"}], on_delta=on_delta), 5)
    assert m.router.models["alpha"].status == "loaded"  # autoloaded like the real router
    kinds = ["r" if r else "c" for c, r in deltas]
    assert kinds[0] == "r" and "c" in kinds
    assert kinds == sorted(kinds, key=lambda k: k == "c")  # all reasoning before any content
    assert all(bool(c) != bool(r) for c, r in deltas)
    assert result["content"] == "".join(c for c, _ in deltas)
    assert result["reasoning"] == "".join(r for _, r in deltas)
    assert result["reasoning"].startswith("The user wrote about")
    assert "| Model | Speed | Notes |" in result["content"] and result["content"].startswith("## ")
    assert result["finishReason"] == "stop"
    stats = result["stats"]
    assert stats["completionTokens"] == len(deltas)
    assert stats["promptTokens"] > 0
    assert stats["tokensPerSecond"] > 0 and stats["durationMs"] > 0
    assert 0 <= stats["thinkingMs"] <= stats["durationMs"] + 50
    assert set(stats) == {"promptTokens", "completionTokens", "tokensPerSecond", "durationMs", "thinkingMs"}


async def test_chat_stream_without_reasoning_and_with_options(mock_router):
    m = await mock_router()
    deltas, on_delta = collector()
    result = await m.client.chat_stream("alpha", [{"role": "user", "content": "Show me some code"}],
                                        options={"max_tokens": 5, "stream": False, "temperature": 0.2},
                                        on_delta=on_delta)
    assert result["reasoning"] == "" and "thinkingMs" not in result["stats"]
    assert result["finishReason"] == "length"
    assert result["stats"]["completionTokens"] == 5 == len(deltas)


async def test_chat_stream_errors(mock_router):
    m = await mock_router(fail_load={"beta"})
    _, on_delta = collector()
    with pytest.raises(UserError) as ei:
        await m.client.chat_stream("nope", [{"role": "user", "content": "hi"}], on_delta=on_delta)
    assert ei.value.status == 400 and "model 'nope' not found" in ei.value.message
    with pytest.raises(UserError) as ei:
        await m.client.chat_stream("beta", [{"role": "user", "content": "hi"}], on_delta=on_delta)
    assert ei.value.message == llamasrv.MSG_LOAD_FAILED and ei.value.status == 502
    image = [{"role": "user", "content": [{"type": "text", "text": "what is this?"},
                                          {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]}]
    with pytest.raises(UserError) as ei:
        await m.client.chat_stream("alpha", image, on_delta=on_delta)
    assert ei.value.message == llamasrv.MSG_NO_VISION
    with pytest.raises(UserError, match="No model is selected"):
        await m.client.chat_stream("", [], on_delta=on_delta)


async def test_chat_stream_mid_stream_error(mock_router):
    m = await mock_router()
    deltas, on_delta = collector()
    with pytest.raises(UserError) as ei:
        await m.client.chat_stream("alpha", [{"role": "user", "content": "mock:error please"}], on_delta=on_delta)
    assert ei.value.message == "The model stopped with an error: Mock failure: the model stopped while writing."
    assert len(deltas) == 3  # partial text arrived before the error


async def test_chat_stream_lost_connection(mock_router):
    m = await mock_router()
    deltas, on_delta = collector()
    with pytest.raises(UserError) as ei:
        await m.client.chat_stream("alpha", [{"role": "user", "content": "mock:drop"}], on_delta=on_delta)
    assert ei.value.message == llamasrv.MSG_LOST
    assert len(deltas) == 3


async def test_chat_stream_cancellation_closes_response(mock_router):
    m = await mock_router()
    m.router.speed = 2.0  # ~80 words/s, so the reply is still going when we cancel
    deltas, on_delta = collector()
    task = asyncio.create_task(m.client.chat_stream(
        "alpha", [{"role": "user", "content": "mock:long story"}], on_delta=on_delta))
    await eventually(lambda: len(deltas) >= 3, what="first deltas")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    await eventually(lambda: m.router.stats["chat_cancelled"] == 1, timeout=2, what="server-side cancel")
    assert m.router.stats["chat_completed"] == 0
    # the client still works afterwards
    m.router.speed = 25.0
    result = await m.client.chat_stream("alpha", [{"role": "user", "content": "hi"}], on_delta=lambda c, r: None)
    assert result["finishReason"] == "stop"


async def test_chat_stream_on_delta_exception_propagates(mock_router):
    m = await mock_router()

    def boom(c: str, r: str) -> None:
        raise RuntimeError("ui went away")

    with pytest.raises(RuntimeError, match="ui went away"):
        await m.client.chat_stream("alpha", [{"role": "user", "content": "mock:long"}], on_delta=boom)
    await eventually(lambda: m.router.stats["chat_cancelled"] == 1, timeout=2, what="server-side cancel")


async def test_chat_stream_unreachable():
    c = RouterClient(f"http://127.0.0.1:{free_port()}", KEY)
    try:
        with pytest.raises(UserError) as ei:
            await c.chat_stream("alpha", [{"role": "user", "content": "hi"}], on_delta=lambda a, b: None)
        assert ei.value.message == llamasrv.MSG_UNREACHABLE
    finally:
        await c.close()


async def test_chat_stream_against_scripted_server():
    """Edge cases the mock doesn't produce: CRLF, multi-line data, pings mid-stream, context errors,
    non-streamed answers, timings without usage."""
    chunks: dict[str, list[bytes]] = {
        "crlf": [b"data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"he\"}}]}\r\n\r\n",
                 b": ping\r\n\r\n",
                 b"data: {\"choices\":[{\"index\":0,\"delta\":{\"reas", b"oning_content\":\"x\",\"content\":\"llo\"}}]}\r\n",
                 b"\r\n",
                 b"data: {\"choices\":[{\"index\":1,\"delta\":{\"content\":\"IGNORED\"}}]}\n\n",
                 b"data: not json\n\n",
                 b"data: {\"choices\":[{\"index\":0,\"finish_reason\":\"stop\",\"delta\":{}}],"
                 b"\"timings\":{\"prompt_n\":3,\"cache_n\":7,\"predicted_n\":2,\"prompt_ms\":10.4,"
                 b"\"predicted_ms\":20.2,\"predicted_per_second\":99.012}}\n\n",
                 b"data: [DONE]\n\n"],
        "multiline": [b"data: {\"choices\":[{\"index\":0,\n", b"data: \"delta\":{\"content\":\"ok\"}}]}\n\n",
                      b"data: {\"choices\":[{\"index\":0,\"finish_reason\":\"length\",\"delta\":{}}]}\n\n"],
        "ctx": [b"data: {\"error\":{\"code\":400,\"type\":\"exceed_context_size_error\",\"message\":\"too long\"}}\n\n"],
    }

    async def handler(request: web.Request) -> web.StreamResponse:
        body = await request.json()
        assert body["stream"] is True and body["stream_options"] == {"include_usage": True, "x": 1}
        assert body["timings_per_token"] is False
        assert request.headers["Authorization"] == f"Bearer {KEY}"
        name = body["model"]
        if name == "plain":
            return web.json_response({"choices": [{"index": 0, "finish_reason": "stop",
                                                   "message": {"role": "assistant", "content": "whole"}}],
                                      "usage": {"prompt_tokens": 4, "completion_tokens": 1}})
        if name == "http-ctx":
            return web.json_response({"error": {"code": 400, "type": "exceed_context_size_error",
                                                "message": "request exceeds the available context size"}},
                                     status=400)
        if name == "http-500":
            return web.Response(status=500, text="plain failure")
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        for ch in chunks[name]:
            await resp.write(ch)
            await asyncio.sleep(0.005)
        return resp

    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    c = RouterClient(f"http://127.0.0.1:{runner.addresses[0][1]}", KEY)
    opts = {"stream_options": {"x": 1}}
    try:
        deltas, on_delta = collector()
        r = await c.chat_stream("crlf", [], options=opts, on_delta=on_delta)
        assert deltas == [("he", ""), ("llo", "x")]
        assert r["content"] == "hello" and r["reasoning"] == "x" and r["finishReason"] == "stop"
        assert r["stats"]["promptTokens"] == 10 and r["stats"]["completionTokens"] == 2
        assert r["stats"]["tokensPerSecond"] == 99.01 and r["stats"]["durationMs"] == 31

        deltas, on_delta = collector()
        r = await c.chat_stream("multiline", [], options=opts, on_delta=on_delta)
        assert r["content"] == "ok" and r["finishReason"] == "length"  # no [DONE] but finished

        with pytest.raises(UserError) as ei:
            await c.chat_stream("ctx", [], options=opts, on_delta=on_delta)
        assert ei.value.message == llamasrv.MSG_CONTEXT_FULL
        with pytest.raises(UserError) as ei:
            await c.chat_stream("http-ctx", [], options=opts, on_delta=on_delta)
        assert ei.value.message == llamasrv.MSG_CONTEXT_FULL and ei.value.status == 400
        with pytest.raises(UserError) as ei:
            await c.chat_stream("http-500", [], options=opts, on_delta=on_delta)
        assert ei.value.message == "llama.cpp couldn't write a reply: plain failure" and ei.value.status == 502

        deltas, on_delta = collector()
        r = await c.chat_stream("plain", [], options=opts, on_delta=on_delta)
        assert deltas == [("whole", "")] and r["content"] == "whole" and r["stats"]["promptTokens"] == 4
    finally:
        await c.close()
        await runner.cleanup()


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


async def _collect_sse(parts: list[bytes], **kw) -> list[str]:
    async def gen():
        for p in parts:
            yield p

    return [x async for x in llamasrv._iter_sse(gen(), **kw)]


async def test_iter_sse_framing():
    stream = b": ping\n\ndata: a\n\ndata:b\r\n\r\ndata: one\ndata: two\nevent: x\nid: 3\n\ndata: tail"
    for size in (1, 2, 5, 1000):
        parts = [stream[i:i + size] for i in range(0, len(stream), size)]
        assert await _collect_sse(parts) == ["a", "b", "one\ntwo", "tail"]
    assert await _collect_sse([b"data: \xc3", b"\xa9t\xc3\xa9\n\n"]) == ["été"]
    with pytest.raises(UserError, match="too large"):
        await _collect_sse([b"data: " + b"x" * 100], max_event=50)
    with pytest.raises(UserError, match="too large"):
        await _collect_sse([b"data: " + b"x" * 40 + b"\n", b"data: " + b"y" * 40 + b"\n"], max_event=50)


def test_parse_router_event_status():
    e = parse_router_event({"model": "a", "event": "status_change", "data": {
        "status": "loading", "progress": {"stages": ["text_model", "mmproj_model"], "current": "mmproj_model",
                                          "value": 0.5}}})
    assert (e.event, e.model, e.status, e.progress, e.failed) == ("model_status", "a", "loading", 0.75, False)
    e = parse_router_event({"model": "a", "event": "model_status", "data": {"status": "loading", "progress": 0.3}})
    assert e.progress == 0.3
    e = parse_router_event({"model": "a", "event": "model_status", "data": {
        "status": "loading", "progress": {"stages": ["text_model"], "current": "other", "value": 7}}})
    assert e.progress == 1.0
    e = parse_router_event({"model": "a", "event": "status_change", "data": {"status": "unloaded", "exit_code": 1}})
    assert e.failed and e.exit_code == 1
    e = parse_router_event({"model": "a", "event": "status_change", "data": {"status": "unloaded", "exit_code": 0}})
    assert not e.failed and e.exit_code == 0
    e = parse_router_event({"model": "a", "event": "status_change", "data": {"status": "loaded"}})
    assert e.progress == 1.0 and e.exit_code is None


def test_parse_router_event_downloads_and_misc():
    real = {"model": "m", "event": "download_progress", "data": {"progress": {
        "https://x/a.gguf": {"done": 50, "total": 100}, "https://x/mmproj.gguf": {"done": 0, "total": 100}}}}
    e = parse_router_event(real)
    assert e.download == {"https://x/a.gguf": (50, 100), "https://x/mmproj.gguf": (0, 100)}
    assert e.progress == 0.25 and e.status == "downloading"
    flat = {"model": "m", "event": "download_progress", "data": {"https://x/a.gguf": {"done": 10, "total": 0}}}
    e = parse_router_event(flat)
    assert e.download == {"https://x/a.gguf": (10, 0)} and e.progress == 0.0
    e = parse_router_event({"model": "m", "event": "download_progress", "data": {"u": {"done": "x", "total": -5}}})
    assert e.download == {"u": (0, 0)}
    assert parse_router_event({"model": "m", "event": "download_finished"}).progress == 1.0
    assert parse_router_event({"model": "m", "event": "download_failed"}).failed
    assert not parse_router_event({"model": "m", "event": "download_failed", "data": {"stopped": True}}).failed
    e = parse_router_event({"model": "*", "event": "models_reload"})
    assert (e.model, e.event, e.raw) == ("*", "models_reload", {"model": "*", "event": "models_reload"})
    e = parse_router_event({"model": "m", "event": "model_memory", "data": {"memory": {"gpu": 1}}})
    assert e.event == "model_memory" and e.status == ""
    for junk in (None, [], "x", {}, {"event": ""}, {"event": 3}):
        assert parse_router_event(junk) is None
    e = parse_router_event({"event": "model_status", "model": 5, "data": "bad"})
    assert e.model == "" and e.status == ""


def test_parse_router_model_shapes():
    real = {"id": "q", "aliases": [], "object": "model", "status": {
        "value": "unloaded", "failed": True, "exit_code": 3,
        "args": ["C:\\llama\\llama-server.exe", "--model", "C:\\M\\q.gguf", "--port", "1"]},
        "architecture": {"input_modalities": ["text", "image", 5], "output_modalities": ["text"]},
        "source": "preset", "can_remove": False, "context_length": 40960}
    m = parse_router_model(real)
    assert (m.id, m.path, m.status, m.failed, m.exit_code) == ("q", "C:\\M\\q.gguf", "unloaded", True, 3)
    assert m.input_modalities == ["text", "image"] and m.context_length == 40960 and not m.can_remove
    m = parse_router_model({"id": "p", "status": {"value": "loading", "args": [],
                                                  "preset": "[p]\nmodel = /m/p.gguf ; note\nc = 1\n",
                                                  "progress": {"stages": ["a", "b"], "current": "a", "value": 1}}})
    assert m.path == "/m/p.gguf" and m.load_progress == 0.5
    m = parse_router_model({"id": "d", "status": "downloading", "progress": {"u": {"done": 1, "total": 2}}})
    assert m.status == "downloading" and m.download == {"u": (1, 2)}
    m = parse_router_model({"id": "z", "status": {"args": ["--model=/z.gguf"]}, "context_length": "big",
                            "architecture": None, "can_remove": "yes"})
    assert m.path == "/z.gguf" and m.context_length == 0 and m.input_modalities == [] and not m.can_remove
    assert m.status == ""
    for junk in (None, "x", {}, {"id": ""}, {"id": 4}):
        assert parse_router_model(junk) is None


def test_http_error_mapping():
    e = llamasrv._http_error(401, "Invalid API Key", "authentication_error", "list the models")
    assert "refused Architect's key" in e.message and e.status == 502
    e = llamasrv._http_error(503, "Loading model", "unavailable_error", "list the models")
    assert e.status == 503 and "busy" in e.message
    e = llamasrv._http_error(400, "", "", "load x")
    assert e.message == "llama.cpp couldn't load x: error 400" and e.status == 400
    assert llamasrv._error_details('{"error":"bare"}') == ("bare", "")
    assert llamasrv._error_details('{"message":"m"}') == ("m", "")
    assert llamasrv._error_details("<html>oops</html>") == ("<html>oops</html>", "")


# ---------------------------------------------------------------------------
# The mock itself
# ---------------------------------------------------------------------------


def test_mock_cli_info_flags():
    run = [sys.executable, str(MOCK_PATH)]
    out = subprocess.run(run + ["--version"], capture_output=True, text=True, timeout=10)
    assert out.returncode == 0 and "version: 1.1.1-dev (build 12939, commit mock)" in out.stdout
    from architect import engine
    assert engine.parse_version_output(out.stdout) == "b12939"
    out = subprocess.run(run + ["--list-devices"], capture_output=True, text=True, timeout=10)
    assert out.stdout.startswith("Available devices:\n  CPU: Mock CPU (16384 MiB, 8192 MiB free)")
    out = subprocess.run(run + ["--help"], capture_output=True, text=True, timeout=10)
    assert out.returncode == 0 and "--models-preset" in out.stdout


def test_mock_ini_parser_matches_llama_cpp_grammar():
    text = ("version = 1\n; comment\n  # indented comment\n\n[*]\nc = 4096 ; trailing comment\n"
            "[ my-model ]  # comment after header\nmodel = C:\\a b\\x.gguf   \nempty =\ntemp=0.5#c\n"
            "[org/repo:ud-q4_k_xl]\r\nx = y\r\n")
    parsed = mockllama.parse_ini(text)
    assert parsed["default"] == {"version": "1"}
    assert parsed["*"] == {"c": "4096"}
    assert parsed["my-model "] == {"model": "C:\\a b\\x.gguf", "empty": "", "temp": "0.5"}
    assert mockllama.canonical_section("org/repo:ud-q4_k_xl") == "org/repo:Q4_K_XL"
    assert mockllama.canonical_section("org/repo:q8_0") == "org/repo:Q8_0"
    for bad in ("  [indented]\n", "[unclosed\n", "[]\n", "[x] junk\n", "1key = v\n", "key value\n", " key = v\n"):
        with pytest.raises(mockllama.PresetError):
            mockllama.parse_ini(bad)


async def test_mock_http_surface(mock_router):
    m = await mock_router()
    async with aiohttp.ClientSession() as s:
        async with s.get(m.url + "/models") as r:
            assert r.status == 401
            assert await r.json() == {"error": {"code": 401, "message": "Invalid API Key",
                                                "type": "authentication_error"}}
        async with s.get(m.url + "/") as r:
            assert r.status == 200 and "Llama Chat" in await r.text()
        async with s.get(m.url + "/v1/health") as r:
            assert (await r.json()) == {"status": "ok"}
        h = {"X-Api-Key": KEY}
        async with s.get(m.url + "/props", headers=h) as r:
            props = await r.json()
            assert props["role"] == "router" and props["model_path"] == "none"
        async with s.get(m.url + "/v1/models", headers=h) as r:
            assert len((await r.json())["data"]) == 3
        async with s.get(m.url + "/nope", headers=h) as r:
            assert r.status == 404 and (await r.json())["error"]["type"] == "not_found_error"
        body = {"model": "alpha", "messages": [{"role": "user", "content": "think about a list"}], "max_tokens": 8}
        async with s.post(m.url + "/v1/chat/completions", json=body, headers=h) as r:
            res = await r.json()
            msg = res["choices"][0]["message"]
            assert msg["reasoning_content"] and res["choices"][0]["finish_reason"] == "length"
            assert res["usage"]["completion_tokens"] == 8 and "timings" in res
        async with s.post(m.url + "/v1/chat/completions", data="{bad", headers=h) as r:
            assert r.status == 400 and "invalid JSON" in (await r.json())["error"]["message"]
        async with s.post(m.url + "/v1/chat/completions", json={"messages": []}, headers=h) as r:
            assert (await r.json())["error"]["message"] == "model name is missing from the request"
        async with s.get(m.url + "/props?model=alpha", headers=h) as r:
            assert (await r.json())["model_alias"] == "alpha"
        async with s.post(m.url + "/v1/completions", json={"model": "alpha", "prompt": "Once"}, headers=h) as r:
            assert (await r.json())["choices"][0]["text"].startswith("## Once")
        async with s.post(m.url + "/v1/completions", json={"model": "alpha", "prompt": "x", "stream": True,
                                                           "max_tokens": 3}, headers=h) as r:
            text = await r.text()
            assert text.endswith("data: [DONE]\n\n") and text.count("data: ") == 5
        async with s.post(m.url + "/models/load", json={"model": "alpha"}, headers=h) as r:
            assert r.status == 400 and (await r.json())["error"]["message"] == "model is already running"
        async with s.get(m.url + "/mock/stats", headers=h) as r:
            assert (await r.json())["chat_completed"] == 1


async def test_mock_create_app_missing_preset(tmp_path):
    with pytest.raises(mockllama.PresetError, match="does not exist"):
        mockllama.create_app(str(tmp_path / "missing.ini"), KEY, 1)
    app = mockllama.create_app(None, "", 0)  # no preset, no key: only the cache model, no auth
    assert list(app[mockllama.ROUTER_KEY].models) == [mockllama.CACHE_MODEL_ID] and app[mockllama.ROUTER_KEY].api_keys == []
    assert json.loads(json.dumps(app[mockllama.ROUTER_KEY].stats))["loads"] == 0


# ---------------------------------------------------------------------------
# Review fixes: numeric limits, the event stream's on_open, mock fidelity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("layers, expected", [
    ("99999999999", None), ("12345", "9999"), ("40", "40"), (40, "40"), ("all", "all"), ("٣", None),
])
def test_build_args_gpu_layers_fit_llama_cpp_int(layers, expected):
    """llama.cpp parses n-gpu-layers with std::stoi: a huge number would stop it from starting."""
    out = build_args({"gpuLayers": layers}, "cuda", 8192, True, 4096)
    assert out.get("n-gpu-layers") == expected


def test_supervisor_caps_sleep_idle_seconds(tmp_path):
    sup = Supervisor(str(MOCK_PATH), str(tmp_path / "p.ini"), str(tmp_path / "k"),
                     sleep_idle_seconds=10 ** 12)
    cmd = sup._command(1234)
    assert cmd[cmd.index("--sleep-idle-seconds") + 1] == str(llamasrv.INT_MAX)


async def test_events_on_open_runs_once_the_stream_is_open(mock_router):
    m = await mock_router()
    opened: list[int] = []
    got: list[RouterEvent] = []

    async def follow() -> None:
        async for ev in m.client.events(on_open=lambda: opened.append(len(got))):
            got.append(ev)

    task = asyncio.ensure_future(follow())
    await eventually(lambda: opened, what="on_open")
    await m.client.load("alpha")
    await eventually(lambda: any(e.status == "loaded" for e in got), what="events after on_open")
    task.cancel()
    assert opened == [0]


async def test_mock_unloading_a_loading_model_force_kills_it(mock_router):
    m = await mock_router(speed=2.0)  # slow enough to unload half-way
    ev = await EventLog(m.client).start(m.router)
    await m.client.load("alpha")
    await ev.wait_for(lambda e: e.model == "alpha" and e.status == "loading")
    await m.client.unload("alpha")
    killed = await ev.wait_for(lambda e: e.model == "alpha" and e.status == "unloaded", what="kill")
    assert killed.exit_code == mockllama.EXIT_FORCE_KILLED
    info = {x.id: x for x in await m.client.models()}["alpha"]
    assert info.failed and info.exit_code == mockllama.EXIT_FORCE_KILLED
    m.router.speed = 25.0
    await m.client.load("alpha")  # a new load clears the failure
    await ev.wait_for(lambda e: e.model == "alpha" and e.status == "loaded")
    info = {x.id: x for x in await m.client.models()}["alpha"]
    assert not info.failed and info.status == "loaded"
    await ev.stop()


async def test_mock_delete_of_an_unknown_model_fails(mock_router):
    m = await mock_router()
    with pytest.raises(UserError, match="not found"):  # like b12939 (a 500 from llama.cpp)
        await m.client.delete("org/never-GGUF:Q4_K_M")


async def test_mock_sources_are_fixed_until_restart(mock_router, tmp_path):
    cache = mockllama.CACHE_MODEL_ID
    m = await mock_router()
    # A section named like a downloaded model, added while running: options apply, source stays.
    write_preset(m.preset, {"c": "4096"}, [PresetEntry("alpha", model="/a.gguf"),
                                          PresetEntry(cache, args={"c": "2048"})])
    info = {x.id: x for x in await m.client.models(reload=True)}[cache]
    assert info.source == "cache" and info.can_remove and m.router.models[cache].options == {"c": "2048"}
    assert m.router.global_options == {"c": "4096"}  # [*] applies to every model
    # After a restart the section makes it a preset model, which DELETE refuses...
    restarted = await mock_router()
    info = {x.id: x for x in await restarted.client.models()}[cache]
    assert info.source == "preset" and not info.can_remove
    with pytest.raises(UserError, match="not removable"):
        await restarted.client.delete(cache)
    # ...and removing the section keeps it listed (still downloaded) until the next restart.
    write_preset(m.preset, {}, [PresetEntry("alpha", model="/a.gguf")])
    after = {x.id: x for x in await restarted.client.models(reload=True)}
    assert after[cache].source == "preset" and restarted.router.models[cache].options == {}
    fresh = await mock_router()
    assert {x.id: x for x in await fresh.client.models()}[cache].source == "cache"


async def test_mock_remembers_downloads_across_restarts(mock_router, tmp_path):
    cache_dir = str(tmp_path / "hf")
    m = await mock_router(cache_dir=cache_dir, fail_download={"org/broken-GGUF:Q4_K_M"})
    ev = await EventLog(m.client).start(m.router)
    await m.client.download("org/good-GGUF:Q4_K_M")
    await ev.wait_for(lambda e: e.model == "org/good-GGUF:Q4_K_M" and e.event == "download_finished")
    await m.client.download("org/broken-GGUF:Q4_K_M")
    await ev.wait_for(lambda e: e.event == "download_failed")
    await ev.stop()
    again = await mock_router(cache_dir=cache_dir)
    listed = {x.id: x for x in await again.client.models()}
    assert listed["org/good-GGUF:Q4_K_M"].status == "unloaded"
    assert listed["org/broken-GGUF:Q4_K_M"].status == "incomplete"
    await again.client.delete("org/broken-GGUF:Q4_K_M")  # cancelling drops the partial files
    third = await mock_router(cache_dir=cache_dir)
    assert "org/broken-GGUF:Q4_K_M" not in {x.id for x in await third.client.models()}


async def test_mock_puts_idle_models_to_sleep(mock_router):
    m = await mock_router(sleep_idle_seconds=0.3)
    ev = await EventLog(m.client).start(m.router)
    await m.client.load("alpha")
    await ev.wait_for(lambda e: e.model == "alpha" and e.status == "loaded")
    await ev.wait_for(lambda e: e.model == "alpha" and e.status == "sleeping", what="sleeping")
    _, on_delta = collector()
    result = await asyncio.wait_for(m.client.chat_stream("alpha", [{"role": "user", "content": "hi"}],
                                                         on_delta=on_delta), 5)
    assert result["content"] and m.router.models["alpha"].status in ("loaded", "sleeping")
    await ev.stop()


@pytest.mark.parametrize("args, ok", [
    (["--models-preset", "{preset}", "--port", "0", "--version"], True),
    (["--models-preset", "{preset}", "--ctx", "4096", "--version"], False),
    (["--models-preset", "{preset}", "--sleep-idle-seconds", "99999999999", "--version"], False),
])
def test_mock_strict_mode_refuses_unknown_flags(tmp_path, args, ok):
    preset = tmp_path / "p.ini"
    write_preset(preset, {}, [])
    env = dict(os.environ, MOCKLLAMA_STRICT="1")
    out = subprocess.run([sys.executable, str(MOCK_PATH), *[a.format(preset=preset) for a in args]],
                         capture_output=True, text=True, timeout=10, env=env)
    assert (out.returncode == 0) is ok, out.stderr
    if not ok:
        assert "invalid argument" in out.stderr


@pytest.mark.parametrize("args, problem", [
    ({"c": "4096", "n-gpu-layers": "all", "reasoning": "off", "temp": "0.7", "no-mmproj": "true"}, ""),
    ({"ctx": "4096"}, "unknown option 'ctx'"),
    ({"temperature": "0.7"}, "unknown option 'temperature'"),
    ({"n-gpu-layers": "99999999999"}, "invalid value"),
    ({"reasoning": "maybe"}, "invalid value"),
])
def test_mock_strict_mode_checks_preset_keys(tmp_path, args, problem):
    preset = tmp_path / "p.ini"
    write_preset(preset, {"fit-ctx": "16384"}, [PresetEntry("m1", model="/m.gguf", args=args)])
    if not problem:
        mockllama.create_app(str(preset), KEY, 1, strict=True)
        return
    with pytest.raises(mockllama.PresetError, match=problem):
        mockllama.create_app(str(preset), KEY, 1, strict=True)


def test_presets_architect_writes_pass_strict_mode(tmp_path):
    """Every key build_args can produce is one llama.cpp b12939 accepts."""
    s = {"contextSize": 8192, "gpuLayers": "all", "thinking": "on", "temperature": 0.6, "topP": 0.9,
         "topK": 40, "minP": 0.05, "presencePenalty": 1.1, "vision": False}
    entries = [PresetEntry("m1", model="/m.gguf", mmproj="/p.gguf", args=build_args(s, "cuda", 32768, True, 4096)),
               PresetEntry("m2", model="/n.gguf", args=build_args({}, "cpu", 32768, False, 4096)),
               PresetEntry("m3", model="/o.gguf", args=build_args({"contextSize": -1}, "cuda", 0, True, 0))]
    preset = tmp_path / "p.ini"
    write_preset(preset, {"fit-ctx": "16384"}, entries)
    mockllama.create_app(str(preset), KEY, 1, strict=True)


# ---------------------------------------------------------------------------
# One model at a time: unloading takes a while, and a load has to wait for it
# ---------------------------------------------------------------------------


async def test_unload_is_reported_only_when_the_model_is_gone(mock_router):
    """llama.cpp answers an unload at once but keeps the model "loaded" (and its place as the one
    running model) until its process has exited."""
    m = await mock_router(models_max=1, speed=1.0, unload_seconds=0.4)
    ev = await EventLog(m.client).start(m.router)
    m.router.start_load(m.router.models["alpha"])
    await ev.wait_for(lambda e: e.model == "alpha" and e.status == "loaded", timeout=5)
    assert await m.client.unload("alpha") is True
    assert {x.id: x for x in await m.client.models()}["alpha"].status == "loaded"  # still on its way out
    assert await m.client.unload("alpha") is True  # asking twice changes nothing
    # No room for another model yet, and the one on its way out can't be loaded either.
    with pytest.raises(llamasrv.ModelLimitReached) as ei:
        await m.client.load("beta")
    assert ei.value.status == 503 and ei.value.message == llamasrv.MSG_MODEL_LIMIT
    assert await m.client.load("alpha") is False
    assert m.router.models["beta"].status == "unloaded" and not m.router.models["beta"].failed
    gone = await ev.wait_for(lambda e: e.model == "alpha" and e.status == "unloaded", what="alpha gone")
    assert gone.exit_code == 0 and not gone.failed
    assert await m.client.unload("alpha") is False  # not running any more
    assert await m.client.load("beta") is True
    await ev.wait_for(lambda e: e.model == "beta" and e.status == "loaded", timeout=5)
    await ev.stop()


async def test_load_is_refused_while_another_model_is_loading_or_answering(mock_router):
    m = await mock_router(models_max=1, speed=1.0)
    assert await m.client.load("alpha") is True
    with pytest.raises(llamasrv.ModelLimitReached):  # a model that is still loading is never pushed out
        await m.client.load("beta")
    await eventually(lambda: m.router.models["alpha"].status == "loaded", timeout=5)
    m.router.models["alpha"].busy = 1  # it is answering a request
    with pytest.raises(llamasrv.ModelLimitReached):
        await m.client.load("beta")
    m.router.models["alpha"].busy = 0
    # An idle model is unloaded by llama.cpp itself; the load answers once it is gone.
    assert await m.client.load("beta") is True
    assert m.router.models["alpha"].status == "unloaded" and m.router.models["beta"].status == "loading"


async def test_unloading_a_model_that_is_loading_kills_it(mock_router):
    m = await mock_router(models_max=1, speed=1.0)
    ev = await EventLog(m.client).start(m.router)
    await m.client.load("alpha")
    await ev.wait_for(lambda e: e.model == "alpha" and e.status == "loading" and e.progress > 0, timeout=5)
    assert await m.client.unload("alpha") is True
    killed = await ev.wait_for(lambda e: e.model == "alpha" and e.status == "unloaded", what="killed")
    assert killed.failed and killed.exit_code == mockllama.EXIT_FORCE_KILLED
    assert not any(e.model == "alpha" and e.status == "loaded" for e in ev.events)
    info = {x.id: x for x in await m.client.models()}["alpha"]
    assert info.status == "unloaded" and info.failed  # until it is loaded again
    await ev.stop()


async def test_reload_unloads_a_running_model_whose_options_changed(mock_router, tmp_path):
    m = await mock_router(models_max=1)
    m.router.start_load(m.router.models["alpha"])
    await eventually(lambda: m.router.models["alpha"].status == "loaded")
    write_preset(m.preset, {}, [PresetEntry("alpha", model=str(tmp_path / "alpha.gguf"), args={"c": "2048"}),
                               PresetEntry("beta", model=str(tmp_path / "beta.gguf"))])
    after = {x.id: x for x in await m.client.models(reload=True)}
    assert after["alpha"].status == "unloaded" and not after["alpha"].failed  # the answer waited for it
    m.router.start_load(m.router.models["alpha"])
    await eventually(lambda: m.router.models["alpha"].status == "loaded")
    assert {x.id: x for x in await m.client.models(reload=True)}["alpha"].status == "loaded"  # nothing changed


# ---------------------------------------------------------------------------
# The key only goes to the llama-server Architect started
# ---------------------------------------------------------------------------


class Squatter:
    """Another program on the PC that listens on a loopback port and answers every request with
    200, the way a program after Architect's llama.cpp key would."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []  # (path, Authorization header)
        self.port = 0
        self._runner: web.AppRunner | None = None

    async def start(self, port: int = 0) -> Squatter:
        async def handle(request: web.Request) -> web.Response:
            self.requests.append((request.path, request.headers.get("Authorization", "")))
            return web.json_response({"status": "ok", "data": [], "object": "list"})

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", port)
        await site.start()
        self.port = self._runner.addresses[0][1]
        return self

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    @property
    def keys_seen(self) -> list[str]:
        return [auth for _, auth in self.requests if auth]


needs_listener_check = pytest.mark.skipif(
    not (sys.platform == "win32" or sys.platform.startswith("linux")),
    reason="Architect can tell who listens on a port only on Windows and Linux")


@needs_listener_check
async def test_another_program_on_the_port_never_gets_the_key(make_sup, monkeypatch):
    """A program that takes llama.cpp's port between Architect picking it and llama-server binding
    it answers /health. It must not be taken for llama-server: no request with the key goes to
    it, and llama.cpp is started on another port."""
    squatter = await Squatter().start()
    try:
        sup, states = make_sup(port=0)
        spare = free_port()
        sup.PORT_RANGE = [squatter.port, spare]
        real_free = llamasrv._port_free
        # The race: when Architect looked, the port was still free.
        monkeypatch.setattr(llamasrv, "_port_free", lambda p: True if p == squatter.port else real_free(p))
        await asyncio.wait_for(sup.start(), 10)
        assert sup.state == "running" and sup.base_url == f"http://127.0.0.1:{spare}"
        assert [m.id for m in await sup.client.models()]  # the real one answers, with the key
        assert squatter.keys_seen == []
        assert {path for path, _ in squatter.requests} <= {"/health"}
        assert "in use by another program" in sup.log.tail()
    finally:
        await squatter.stop()


@needs_listener_check
async def test_a_fixed_port_another_program_holds_is_an_error_not_a_leak(make_sup):
    squatter = await Squatter().start()
    try:
        sup, states = make_sup(port=squatter.port)
        with pytest.raises(UserError) as ei:
            await asyncio.wait_for(sup.start(), 10)
        assert "Another program is using the port" in ei.value.message
        assert sup.state == "error" and sup.pid is None
        assert sup.client is not None and sup.client.suspended
        with pytest.raises(UserError):  # nothing is sent, however the App tries
            await sup.client.models()
        async def events() -> None:
            async for _ in sup.client.events():
                pass
        with pytest.raises(UserError):
            await events()
        assert squatter.keys_seen == []
    finally:
        await squatter.stop()


@needs_listener_check
async def test_the_port_of_a_crashed_llama_cpp_is_not_sent_the_key(make_sup):
    """After a crash the port is free for anyone until llama.cpp is back: requests Architect makes
    meanwhile (its model list is read every few seconds) must not carry the key there."""
    sup, states = make_sup()
    sup.RESTART_DELAYS = (1.5, 1.5, 1.5)
    await asyncio.wait_for(sup.start(), 5)
    client, port = sup.client, sup.port
    assert not client.suspended and await client.models()
    os.kill(sup.pid, KILL)
    await eventually(lambda: sup.state == "restarting", what="crash noticed")
    squatter = Squatter()
    try:
        await squatter.start(port)
        assert await client.health()  # (asked without the key)
        with pytest.raises(UserError) as ei:
            await client.models()
        assert ei.value.message == llamasrv.MSG_UNREACHABLE and squatter.keys_seen == []
    finally:
        await squatter.stop()
    await eventually(lambda: sup.state == "running", timeout=8, what="automatic restart")
    assert sup.client is client and not client.suspended and await client.models()
    await sup.stop()
    assert client.suspended


async def test_a_port_lost_to_another_architect_is_tried_again_on_the_next_one(make_sup, monkeypatch):
    """Two Architects (or two test runs) can pick the same free port at the same moment: the one
    whose llama-server can't bind it moves on to the next port instead of giving up."""
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))  # bound but not listening: nothing answers, llama-server can't bind
        busy = taken.getsockname()[1]
        spare = free_port()
        sup, states = make_sup(port=0)
        sup.PORT_RANGE = [busy, spare]
        real_free = llamasrv._port_free
        monkeypatch.setattr(llamasrv, "_port_free", lambda p: True if p == busy else real_free(p))
        await asyncio.wait_for(sup.start(), 15)
        assert sup.state == "running" and sup.base_url == f"http://127.0.0.1:{spare}"
        assert [s for s, _ in states] == ["starting", "running"]
        assert f"Port {busy} is in use by another program" in sup.log.tail()
        await sup.stop()
        # With a port the caller chose there is nothing else to try.
        fixed, _ = make_sup(port=busy)
        with pytest.raises(UserError, match="Another program is using the port"):
            await asyncio.wait_for(fixed.start(), 15)


def test_ports_another_program_took_are_avoided():
    sup = Supervisor("/x/llama-server", "/x/p.ini", "/x/k")
    p1, p2, p3 = free_port(), free_port(), free_port()
    sup.PORT_RANGE = [p1, p2, p3]
    assert sup._choose_port() == p1
    assert sup._choose_port(frozenset({p1})) == p2
    sup._last_port = p1
    assert sup._choose_port(frozenset({p1})) == p2
    # After two lost ports, one nobody can guess in advance.
    assert sup._choose_port(frozenset({p1, p2})) not in (p1, p2)


def _tcp_table(rows: list[bytes]) -> bytes:
    return struct.pack("<I", len(rows)) + b"".join(rows)


def test_windows_listener_table_is_read_correctly():
    def row4(addr: bytes, port: int, pid: int) -> bytes:  # MIB_TCPROW_OWNER_PID (state 2 = listening)
        return struct.pack("<I4s2s2x4s2s2xI", 2, addr, port.to_bytes(2, "big"), bytes(4), bytes(2), pid)

    def row6(addr: bytes, port: int, pid: int) -> bytes:  # MIB_TCP6ROW_OWNER_PID
        return struct.pack("<16sI2s2x16sI2s2xII", addr, 0, port.to_bytes(2, "big"), bytes(16), 0, bytes(2), 2, pid)

    lo, any4, lan = bytes([127, 0, 0, 1]), bytes(4), bytes([192, 168, 1, 20])
    raw4 = _tcp_table([row4(lo, 18080, 111), row4(any4, 18080, 222), row4(lan, 18080, 333), row4(lo, 18081, 444),
                       row4(lo, 0x8050, 555)])  # 0x8050: 18080's bytes the other way round
    assert llamasrv.tcp_listener_pids(raw4, False, 18080) == [111, 222]
    assert llamasrv.tcp_listener_pids(raw4, False, 18081) == [444]
    assert llamasrv.tcp_listener_pids(raw4, False, 9) == []
    any6 = bytes(16)
    mapped = bytes(10) + b"\xff\xff" + lo
    lo6 = bytes(15) + b"\x01"
    raw6 = _tcp_table([row6(any6, 18080, 666), row6(mapped, 18080, 777), row6(lo6, 18080, 888)])
    assert llamasrv.tcp_listener_pids(raw6, True, 18080) == [666, 777]  # ::1 can't take a 127.0.0.1 connection
    assert llamasrv.tcp_listener_pids(b"", False, 18080) == []
    assert llamasrv.tcp_listener_pids(raw4[:30], False, 18080) == [111]  # a cut-off table: only whole rows
    assert llamasrv._TCP_ROW4.size == 24 and llamasrv._TCP_ROW6.size == 56


def test_program_on_port_names_the_listener():
    """Which program holds a local port (shown when it is in the way of remote access)."""
    def row4(port: int, pid: int) -> bytes:
        return struct.pack("<I4s2s2x4s2s2xI", 2, bytes([127, 0, 0, 1]), port.to_bytes(2, "big"), bytes(4), bytes(2), pid)

    def row6(port: int, pid: int) -> bytes:
        return struct.pack("<16sI2s2x16sI2s2xII", bytes(16), 0, port.to_bytes(2, "big"), bytes(16), 0, bytes(2), 2, pid)

    class Api:
        def __init__(self, paths, v4=(), v6=(), no_v6=False):
            self.paths, self.v4, self.v6, self.no_v6, self.asked = paths, list(v4), list(v6), no_v6, []

        def listeners(self, family):
            if family == llamasrv._AF_INET6 and self.no_v6:
                raise OSError("no IPv6 on this PC")
            return _tcp_table(self.v6 if family == llamasrv._AF_INET6 else self.v4)

        def image_path(self, pid):
            self.asked.append(pid)
            return self.paths.get(pid, "")

    paths = {111: "C:\\Program Files\\Example App\\example.exe", 222: "C:\\Tools\\other.exe"}
    api = Api(paths, v4=[row4(8765, 111), row4(9000, 222)], v6=[row6(8765, 111)])
    assert llamasrv.program_on_port(api, 8765) == "example.exe" and api.asked == [111]  # asked once per process
    assert llamasrv.program_on_port(api, 9000) == "other.exe"
    assert llamasrv.program_on_port(api, 1234) == ""  # nobody listens there
    # A system service Windows won't name (pid 4), then one it will; pid 0 is never asked about.
    api = Api(paths, v4=[row4(8765, 0), row4(8765, 4)], v6=[row6(8765, 222)])
    assert llamasrv.program_on_port(api, 8765) == "other.exe" and api.asked == [4, 222]
    assert llamasrv.program_on_port(Api({}, v4=[row4(8765, 4)]), 8765) == ""
    assert llamasrv.program_on_port(Api(paths, v4=[row4(8765, 111)], no_v6=True), 8765) == "example.exe"

    class Growing(Api):  # the table kept changing while it was read
        def listeners(self, family):
            return None

    assert llamasrv.program_on_port(Growing(paths), 8765) == ""


@pytest.mark.parametrize("path,name", [
    ("C:\\Program Files\\Example App\\example.exe", "example.exe"), ("D:/tools/thing.exe", "thing.exe"),
    ("example.exe", "example.exe"), ("\\\\server\\share\\app.exe", "app.exe"), ("C:\\dir\\", ""), ("", ""),
    (None, ""), (b"x.exe", ""), ("C:\\x\\bad\nname.exe", ""), ("C:\\x\\" + "n" * 200 + ".exe", ""),
])
def test_program_file_name(path, name):
    assert llamasrv.program_file_name(path) == name


def test_listening_program_never_raises(monkeypatch):
    with socket.socket() as mine:
        mine.bind(("127.0.0.1", 0))
        mine.listen()
        name = llamasrv.listening_program(mine.getsockname()[1])
    if sys.platform == "win32":  # this very process listens there
        assert name.lower() == os.path.basename(sys.executable).lower() or name.lower().startswith("python")
    else:
        assert name == ""
    for bad in (0, -1, 70000, "8765", None):
        assert llamasrv.listening_program(bad) == ""

    class Broken:
        def listeners(self, family):
            raise RuntimeError("boom")

    monkeypatch.setattr(llamasrv, "IS_WINDOWS", True)
    monkeypatch.setattr(llamasrv, "_win_listeners", Broken())
    assert llamasrv.listening_program(8765) == ""


@needs_listener_check
def test_listener_owner_tells_own_child_from_other_programs():
    code = ("import socket, sys, time\ns = socket.socket()\ns.bind(('127.0.0.1', 0))\ns.listen()\n"
            "print(s.getsockname()[1], flush=True)\ntime.sleep(60)\n")
    # (Not a virtual environment's python.exe: on Windows that one starts the real one as its child.)
    python = getattr(sys, "_base_executable", None) or sys.executable
    child = subprocess.Popen([python, "-c", code], stdout=subprocess.PIPE, text=True)
    other = subprocess.Popen([python, "-c", "import time; time.sleep(60)"])
    try:
        port = int(child.stdout.readline())
        assert llamasrv.listener_owner(port, child.pid) == llamasrv.LISTENER_OURS
        assert llamasrv.listener_owner(port, other.pid) == llamasrv.LISTENER_OTHER
        assert llamasrv.listener_owner(port, os.getpid()) == llamasrv.LISTENER_OTHER
        assert llamasrv.listener_owner(free_port(), child.pid) == llamasrv.LISTENER_NONE
        with socket.socket() as mine:  # this process listens: "ours" only for this process
            mine.bind(("127.0.0.1", 0))
            mine.listen()
            assert llamasrv.listener_owner(mine.getsockname()[1], os.getpid()) == llamasrv.LISTENER_OURS
            assert llamasrv.listener_owner(mine.getsockname()[1], child.pid) == llamasrv.LISTENER_OTHER
    finally:
        for p in (child, other):
            p.kill()
            p.wait(10)
        child.stdout.close()


# ---------------------------------------------------------------------------
# llama-server ends when Architect does (Windows job object)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are a Windows feature")
def test_a_job_with_kill_on_close_takes_its_processes_along_when_its_owner_dies(tmp_path):
    """What keeps llama-server from holding the graphics memory after Architect crashed or was
    killed: the job handle closes with Architect's process, and Windows ends everything in the job."""
    helper = tmp_path / "owner.py"
    helper.write_text(
        "import subprocess, sys, time\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from architect import procutil\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], **procutil.hidden_kwargs())\n"
        "job = procutil.Job(kill_on_close=True)\n"
        "job.assign(child.pid)\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(120)\n", encoding="utf-8")
    owner = subprocess.Popen([sys.executable, str(helper)], stdout=subprocess.PIPE, text=True)
    child_pid = 0
    try:
        child_pid = int(owner.stdout.readline())
        assert pid_alive(child_pid)
        owner.kill()  # no clean-up code runs in the owner
        owner.wait(10)
        deadline = time.monotonic() + 10
        while pid_alive(child_pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not pid_alive(child_pid), "the child outlived the process that owned its job"
    finally:
        if owner.poll() is None:
            owner.kill()
            owner.wait(10)
        owner.stdout.close()
        if child_pid and pid_alive(child_pid):
            subprocess.run(["taskkill", "/PID", str(child_pid), "/T", "/F"], capture_output=True, check=False)


# ---------------------------------------------------------------------------
# Tool calls, model details and token counts (2.0)
# ---------------------------------------------------------------------------

TIME_TOOL = {"type": "function", "function": {
    "name": "get_time", "description": "Tell the time in a place.",
    "parameters": {"type": "object", "properties": {"place": {"type": "string"}}, "required": ["place"]}}}
TOOLS = [TIME_TOOL]


def fed(*deltas: dict, finish: str = "tool_calls") -> dict:
    """What _ChatState makes of these ``delta`` objects, sent one chunk each."""
    state = llamasrv._ChatState(0.0)
    seen: list[tuple[str, str]] = []
    for delta in deltas:
        state.feed({"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                   lambda c, r: seen.append((c, r)), 0.5)
    state.feed({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}, lambda c, r: seen.append((c, r)), 1.0)
    result = state.result(1.0)
    result["deltas"] = seen
    return result


def piece(index: int = 0, *, id: str | None = None, name: str | None = None, arguments: object = None) -> dict:
    fn: dict = {}
    if name is not None:
        fn["name"] = name
    if arguments is not None:
        fn["arguments"] = arguments
    item: dict = {"index": index, "function": fn}
    if id is not None:
        item.update(id=id, type="function")
    return {"tool_calls": [item]}


def test_tool_call_arguments_are_appended_and_id_and_name_replaced():
    result = fed(piece(id="call_1", name="get", arguments=""),
                 piece(id="call_1", name="get_time", arguments='{"pla'),  # the name again, in full
                 piece(arguments='ce": "Par'), piece(arguments='is"}'))
    assert result["toolCalls"] == [{"id": "call_1", "name": "get_time", "arguments": '{"place": "Paris"}'}]
    assert result["finishReason"] == "tool_calls"
    assert result["content"] == "" and result["deltas"] == []  # a call is never shown as text


def test_tool_call_without_arguments_gets_an_empty_object():
    assert fed(piece(id="c", name="get_time"))["toolCalls"] == [{"id": "c", "name": "get_time", "arguments": "{}"}]
    assert fed(piece(id="c", name="get_time", arguments="  "))["toolCalls"][0]["arguments"] == "{}"
    # (a server that sends the arguments whole, as an object)
    whole = fed(piece(id="c", name="get_time", arguments={"place": "Oslo"}))["toolCalls"][0]
    assert json.loads(whole["arguments"]) == {"place": "Oslo"}


def test_tool_calls_are_kept_apart_by_index_and_in_order():
    result = fed(piece(1, id="b", name="second", arguments='{"n":'), piece(0, id="a", name="first", arguments="{"),
                 piece(1, arguments=" 2}"), piece(0, arguments="}"))
    assert result["toolCalls"] == [{"id": "a", "name": "first", "arguments": "{}"},
                                   {"id": "b", "name": "second", "arguments": '{"n": 2}'}]
    # Two calls in one chunk, and an entry without an index: its place in the list counts.
    both = fed({"tool_calls": [{"id": "a", "function": {"name": "first", "arguments": "{}"}},
                               {"id": "b", "function": {"name": "second", "arguments": "{}"}}]})
    assert [c["name"] for c in both["toolCalls"]] == ["first", "second"]


def test_text_and_thinking_next_to_a_call_are_kept():
    result = fed({"reasoning_content": "Let me see. "}, {"content": "One moment."},
                 piece(id="c", name="get_time", arguments="{}"))
    assert result["content"] == "One moment." and result["reasoning"] == "Let me see. "
    assert result["deltas"] == [("", "Let me see. "), ("One moment.", "")]
    assert result["toolCalls"] == [{"id": "c", "name": "get_time", "arguments": "{}"}]
    assert result["stats"]["thinkingMs"] == 0


def test_cut_off_call_keeps_its_finish_reason_and_broken_arguments():
    result = fed(piece(id="c", name="get_time", arguments='{"place": "Par'), finish="length")
    assert result["finishReason"] == "length"
    assert result["toolCalls"] == [{"id": "c", "name": "get_time", "arguments": '{"place": "Par'}]


def test_damaged_tool_call_chunks_are_ignored():
    result = fed({"tool_calls": "nonsense"}, {"tool_calls": [None, 7, {"index": 0, "function": "x"}]},
                 {"tool_calls": [{"index": 0, "id": 5, "function": {"name": 3, "arguments": 4}}]}, finish="stop")
    assert result["toolCalls"] == [{"id": "", "name": "", "arguments": "{}"}]
    assert fed({"content": "Hello"}, finish="stop")["toolCalls"] == []


async def ask(m, text: str, model: str = "alpha", *, messages: list | None = None, **options) -> dict:
    """One streamed completion that offers TOOLS; the deltas are returned with the result."""
    deltas, on_delta = collector()
    options.setdefault("tools", TOOLS)
    result = await asyncio.wait_for(m.client.chat_stream(
        model, messages or [{"role": "user", "content": text}], options=options, on_delta=on_delta), 10)
    result["deltas"] = deltas
    return result


async def mock_stats(m) -> dict:
    async with aiohttp.ClientSession() as s, s.get(m.url + "/mock/stats",
                                                   headers={"Authorization": f"Bearer {KEY}"}) as r:
        assert r.status == 200
        return await r.json()


async def test_tool_call_round_trip_through_the_mock(mock_router):
    m = await mock_router()
    first = await ask(m, 'mock:tool get_time {"place": "Paris"}')
    assert first["finishReason"] == "tool_calls" and first["content"] == "" and first["deltas"] == []
    (made,) = first["toolCalls"]
    assert made["name"] == "get_time" and json.loads(made["arguments"]) == {"place": "Paris"}
    assert made["id"].startswith("call_")
    assert first["stats"]["promptTokens"] > 0 and first["stats"]["completionTokens"] > 0
    messages = [
        {"role": "user", "content": 'mock:tool get_time {"place": "Paris"}'},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": made["id"], "type": "function", "function": {"name": "get_time", "arguments": made["arguments"]}}]},
        {"role": "tool", "tool_call_id": made["id"], "name": "get_time", "content": "It is 14:05 in Paris."},
    ]
    second = await ask(m, "", messages=messages)
    assert second["toolCalls"] == [] and second["finishReason"] == "stop"
    assert second["content"] == "The tool said: It is 14:05 in Paris."
    assert second["content"] == "".join(c for c, _ in second["deltas"])
    stats = await mock_stats(m)
    assert stats["tool_calls_emitted"] == 1 and stats["tool_results_seen"] == 1 and stats["requests_with_tools"] == 2
    assert stats["last_request"]["messages"] == messages and stats["last_request"]["tools"] == TOOLS
    assert stats["last_request"]["stream"] is True


async def test_tool_call_shapes_from_the_mock(mock_router):
    m = await mock_router()
    growing = await ask(m, 'mock:toolbad growing get_time {"place": "Rome"}')
    assert [(c["name"], json.loads(c["arguments"])) for c in growing["toolCalls"]] == [("get_time", {"place": "Rome"})]
    two = await ask(m, 'mock:tool2 get_time {"place": "Rome"}', parallel_tool_calls=False)
    assert [c["name"] for c in two["toolCalls"]] == ["get_time", "get_time"]  # the flag is only a wish
    assert two["toolCalls"][0]["id"] != two["toolCalls"][1]["id"]
    assert all(json.loads(c["arguments"]) == {"place": "Rome"} for c in two["toolCalls"])
    text = await ask(m, 'mock:tooltext get_time {"place": "Rome"}')
    assert text["content"] == "Let me look that up." and len(text["toolCalls"]) == 1
    think = await ask(m, 'mock:toolthink get_time {"place": "Rome"}')
    assert think["reasoning"].startswith("The user wants") and think["content"] == ""
    assert len(think["toolCalls"]) == 1 and "thinkingMs" in think["stats"]
    quiet = await ask(m, 'mock:toolthink get_time {"place": "Rome"}', chat_template_kwargs={"enable_thinking": False})
    assert quiet["reasoning"] == "" and len(quiet["toolCalls"]) == 1
    unknown = await ask(m, "mock:toolbad unknown")
    assert unknown["toolCalls"][0]["name"] == "no_such_tool"
    broken = await ask(m, "mock:toolbad json get_time")
    with pytest.raises(ValueError):
        json.loads(broken["toolCalls"][0]["arguments"])
    assert broken["finishReason"] == "tool_calls"
    assert (await ask(m, "mock:toolbad missing get_time"))["toolCalls"][0]["arguments"] == "{}"
    raw = await ask(m, 'mock:toolraw get_time {"place": "Rome"}')
    assert raw["toolCalls"] == [] and raw["content"].startswith("<tool_call>")  # the caller must hide this


async def test_cut_off_tool_calls_from_the_mock(mock_router):
    m = await mock_router()
    cut = await ask(m, "mock:toolbad length get_time")
    assert cut["finishReason"] == "length" and cut["toolCalls"][0]["name"] == "get_time"
    with pytest.raises(ValueError):
        json.loads(cut["toolCalls"][0]["arguments"])
    # max_tokens ends a call in the middle the same way.
    short = await ask(m, 'mock:tool get_time {"place": "a town with quite a long name in the north"}', max_tokens=2)
    assert short["finishReason"] == "length" and short["stats"]["completionTokens"] == 2
    with pytest.raises(ValueError):
        json.loads(short["toolCalls"][0]["arguments"])
    forever = await ask(m, "mock:toolthinkforever", max_tokens=12)
    assert forever["finishReason"] == "length" and forever["content"] == "" and forever["toolCalls"] == []
    assert forever["reasoning"] and forever["stats"]["completionTokens"] == 12
    stopped = await ask(m, "mock:toolthinkforever", max_tokens=2048, chat_template_kwargs={"enable_thinking": False})
    assert stopped["reasoning"] == "" and stopped["finishReason"] == "stop" and stopped["content"]


async def test_output_the_server_could_not_read_is_its_own_error(mock_router):
    m = await mock_router()
    with pytest.raises(llamasrv.ModelOutputError) as ei:
        await ask(m, "mock:toolbad parse-error get_time")
    assert isinstance(ei.value, UserError) and ei.value.status == 502
    assert ei.value.message.startswith("The model stopped with an error:")
    assert "does not match the expected" in ei.value.message
    with pytest.raises(llamasrv.ModelOutputError):  # the same answer when the reply is not streamed
        await ask(m, "mock:toolbad parse-error get_time", stream=False)
    with pytest.raises(UserError) as ei:  # every other error in the stream stays a plain UserError
        await ask(m, "mock:error please write a few words about the weather today")
    assert not isinstance(ei.value, llamasrv.ModelOutputError)


async def test_tool_choice_reaches_the_mock(mock_router):
    m = await mock_router()
    none = await ask(m, 'mock:tool get_time {"place": "Rome"}', tool_choice="none")
    assert none["toolCalls"] == [] and none["content"]
    named = await ask(m, "What time is it in Lima?", tool_choice={"type": "function", "function": {"name": "get_time"}})
    (made,) = named["toolCalls"]
    assert made["name"] == "get_time" and json.loads(made["arguments"]) == {"place": "What time is it in Lima?"}
    required = await ask(m, 'mock:tool get_time {"place": "Lima"}', tool_choice="required")
    assert json.loads(required["toolCalls"][0]["arguments"]) == {"place": "Lima"}
    plain = await ask(m, "Just say hello.")
    assert plain["toolCalls"] == [] and plain["content"]


async def test_model_without_tool_support_ignores_tools(mock_router, tmp_path):
    preset = tmp_path / "presets.ini"
    write_preset(preset, {}, [PresetEntry("alpha", model=str(tmp_path / "alpha.gguf")),
                              PresetEntry("plain-notools", model=str(tmp_path / "plain.gguf"))])
    m = await mock_router(models_max=2)
    result = await ask(m, 'mock:tool get_time {"place": "Rome"}', model="plain-notools")
    assert result["toolCalls"] == [] and result["content"]
    caps = llamasrv.parse_caps(await m.client.props("plain-notools"))
    assert caps.tools is False and caps.n_ctx > 0


async def raw_chat(m, body: dict) -> tuple[int, str]:
    async with aiohttp.ClientSession() as s, s.post(m.url + "/v1/chat/completions", json=body,
                                                    headers={"Authorization": f"Bearer {KEY}"}) as r:
        data = await r.json()
        return r.status, data["error"]["message"] if isinstance(data, dict) and "error" in data else ""


CALL_MSG = {"role": "assistant", "content": "", "tool_calls": [
    {"id": "c1", "type": "function", "function": {"name": "get_time", "arguments": "{}"}}]}
RESULT_MSG = {"role": "tool", "tool_call_id": "c1", "content": "noon"}
USER_MSG = {"role": "user", "content": "hi"}


@pytest.mark.parametrize("body, status, text", [
    ({"messages": [USER_MSG, {"role": "tool", "tool_call_id": "c1"}]}, 400, "must contain 'content'"),
    ({"messages": [{"role": "user"}]}, 400, "must contain 'content'"),
    ({"messages": [USER_MSG, {"role": "assistant"}, USER_MSG]}, 400, "'content' or 'tool_calls'"),
    ({"messages": [USER_MSG], "tools": TOOLS, "response_format": {"type": "json_object"}}, 400, "response_format"),
    ({"messages": [USER_MSG], "tools": TOOLS, "json_schema": {"type": "object"}}, 400, "json_schema"),
    ({"messages": [USER_MSG], "tools": TOOLS, "grammar": 'root ::= "a"'}, 400, "grammar"),
    ({"messages": [USER_MSG], "tools": [{"type": "retrieval"}]}, 400, "Unsupported tool type"),
    ({"messages": [USER_MSG], "tools": "get_time"}, 400, "array"),
    ({"messages": [USER_MSG], "tools": TOOLS, "tool_choice": {"type": "function", "function": {"name": "other"}}},
     400, "tool_choice"),
    ({"messages": [USER_MSG], "tools": TOOLS, "tool_choice": "sometimes"}, 400, "tool_choice"),
    ({"messages": [USER_MSG, CALL_MSG]}, 400, "Cannot continue an assistant message"),
    ({"messages": [USER_MSG, {"role": "assistant", "content": "a"}, {"role": "assistant", "content": "b"}]},
     400, "2 or more assistant messages"),
    ({"messages": [USER_MSG, {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "get_time", "arguments": '{"place": "Par'}}]},
        RESULT_MSG]}, 500, "arguments as JSON"),
    ({"messages": [USER_MSG, {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "get_time"}}]}, RESULT_MSG]}, 400, "name or arguments"),
    ({"messages": [USER_MSG, CALL_MSG, {"role": "tool", "tool_call_id": "c1", "content": [
        {"type": "text", "text": "a picture"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]}]}, 400, "image input"),
])
async def test_mock_refuses_what_llama_server_refuses(mock_router, body, status, text):
    m = await mock_router()
    got, message = await raw_chat(m, {"model": "alpha", **body})
    assert got == status and text in message
    stats = await mock_stats(m)
    assert stats["chat_started"] == 0 and stats["tool_calls_emitted"] == 0


async def test_mock_accepts_what_llama_server_accepts(mock_router):
    m = await mock_router()
    # Tools next to a format are fine once the choice is "none"; arguments may be an object.
    ok = await ask(m, "hello", tool_choice="none", response_format={"type": "json_object"})
    assert ok["content"]
    as_object = dict(CALL_MSG, tool_calls=[{"id": "c1", "type": "function",
                                            "function": {"name": "get_time", "arguments": {"place": "Rome"}}}])
    again = await ask(m, "", messages=[USER_MSG, as_object, RESULT_MSG])
    assert again["content"] == "The tool said: noon"
    # A last assistant message without calls is continued (and counted).
    await ask(m, "", messages=[USER_MSG, {"role": "assistant", "content": "Well,"}])
    assert (await mock_stats(m))["prefills"] == 1
    # The client turns a refusal into a UserError with the server's words.
    with pytest.raises(UserError) as ei:
        await ask(m, "", messages=[USER_MSG, CALL_MSG])
    assert ei.value.status == 400 and "Cannot continue an assistant message" in ei.value.message


async def test_second_system_message_is_refused_by_the_newer_qwen_template(mock_router):
    m = await mock_router()
    messages = [{"role": "system", "content": "Be brief."}, USER_MSG, {"role": "system", "content": "Be kind."}]
    assert (await raw_chat(m, {"model": "alpha", "messages": messages}))[0] == 200  # the older template takes it
    m.router.models["alpha"].template = "qwen-new"
    status, message = await raw_chat(m, {"model": "alpha", "messages": messages})
    assert status == 500 and "System message must be at the beginning" in message
    assert (await raw_chat(m, {"model": "alpha", "messages": messages[:2]}))[0] == 200


async def test_picture_in_a_tool_result_needs_a_vision_model_and_is_shortened_in_stats(mock_router):
    m = await mock_router(models_max=2)
    picture = "data:image/png;base64," + "A" * 400
    messages = [USER_MSG, CALL_MSG, {"role": "tool", "tool_call_id": "c1", "content": [
        {"type": "text", "text": "Here is the screen."}, {"type": "image_url", "image_url": {"url": picture}}]}]
    with pytest.raises(UserError) as ei:
        await ask(m, "", messages=messages)
    assert ei.value.message == llamasrv.MSG_NO_VISION
    seen = await ask(m, "", model="beta", messages=messages)  # beta has an mmproj
    assert seen["content"].startswith("The tool said: Here is the screen.")
    assert seen["stats"]["promptTokens"] > mockllama.PICTURE_TOKENS
    url = (await mock_stats(m))["last_request"]["messages"][2]["content"][1]["image_url"]["url"]
    assert len(url) < 100 and url.startswith("data:image/png;base64,AAAA") and f"({len(picture)} characters)" in url


async def test_props_of_loaded_unloaded_and_unknown_models(mock_router):
    m = await mock_router()
    assert await m.client.props("alpha") == {}  # not loaded: the question never loads it
    assert m.router.models["alpha"].status == "unloaded"
    assert await m.client.props("no-such-model") == {}
    with pytest.raises(UserError):
        await m.client.props("")
    await m.client.load("alpha")
    await eventually(lambda: m.router.models["alpha"].status == "loaded", what="alpha loaded")
    props = await m.client.props("alpha")
    assert props["chat_template_caps"]["supports_tools"] is True and "<|im_start|>" in props["chat_template"]
    caps = llamasrv.parse_caps(props)
    assert caps.tools and caps.system_role and caps.n_ctx == m.router.models["alpha"].context_length
    assert caps.family == "qwen" and "<|im_end|>" in caps.control_tags


async def test_a_question_never_brings_back_a_model_on_its_way_out(mock_router):
    """Architect asks what a model can do as soon as it is loaded. When the user has switched
    away meanwhile, that question (autoload=false) may reach llama.cpp while the model is
    stopping: it must not be loaded again once it is gone."""
    m = await mock_router(unload_seconds=25.0)  # (on its way out for 1 s)
    await m.client.load("alpha")
    await eventually(lambda: m.router.models["alpha"].status == "loaded", what="alpha loaded")
    assert await m.client.unload("alpha")
    assert m.router.models["alpha"].stopping and m.router.models["alpha"].status == "loaded"
    assert await m.client.props("alpha") == {}
    assert await m.client.tokenize("alpha", "hello") is None
    await eventually(lambda: m.router.models["alpha"].status == "unloaded", what="alpha gone")
    await asyncio.sleep(0.2)  # (a load would have begun by now)
    assert m.router.models["alpha"].status == "unloaded" and m.router.stats["loads"] == 1


async def test_props_does_not_wake_a_sleeping_model(mock_router):
    m = await mock_router()
    await m.client.load("alpha")
    await eventually(lambda: m.router.models["alpha"].status == "loaded", what="alpha loaded")
    async with aiohttp.ClientSession() as s:
        headers = {"Authorization": f"Bearer {KEY}"}
        async with s.post(m.url + "/mock/sleep", json={"model": "beta"}, headers=headers) as r:
            assert r.status == 400  # only a loaded model can go to sleep
        async with s.post(m.url + "/mock/sleep", json={"model": "alpha"}, headers=headers) as r:
            assert r.status == 200
    assert m.router.models["alpha"].status == "sleeping"
    props = await m.client.props("alpha")
    assert props["is_sleeping"] is True and llamasrv.parse_caps(props).tools
    assert m.router.models["alpha"].status == "sleeping" and (await mock_stats(m))["wakes"] == 0
    assert await m.client.tokenize("alpha", "hello there") is not None  # this one needs the model: it wakes
    assert m.router.models["alpha"].status == "loaded" and (await mock_stats(m))["wakes"] == 1


def test_parse_caps_reads_the_three_template_shapes():
    def props(template: str, **caps) -> dict:
        return {"chat_template": template, "default_generation_settings": {"n_ctx": 16384},
                "chat_template_caps": {"supports_tools": True, "supports_tool_calls": True, **caps}}

    old = llamasrv.parse_caps(props(mockllama.TEMPLATE_QWEN))
    new = llamasrv.parse_caps(props(mockllama.TEMPLATE_QWEN_NEW))
    gemma = llamasrv.parse_caps(props(mockllama.TEMPLATE_GEMMA))
    assert (old.family, new.family, gemma.family) == ("qwen", "qwen", "gemma")
    assert (old.tools_first, new.tools_first, gemma.tools_first) == (False, True, False)
    assert gemma.tool_images is False and new.tool_images is True
    assert old.n_ctx == new.n_ctx == gemma.n_ctx == 16384 and old.tools and gemma.tools
    assert {"<|im_start|>", "<|im_end|>", "<tool_call>", "</tool_call>"} <= set(new.control_tags)
    assert "<|im_start|>" not in gemma.control_tags and any("turn" in tag for tag in gemma.control_tags)
    assert list(new.control_tags) == sorted(set(new.control_tags))
    for caps in (old, new, gemma):
        assert llamasrv.ModelCaps.from_dict(json.loads(json.dumps(caps.as_dict()))) == caps


def test_parse_caps_is_careful_with_missing_and_damaged_answers():
    none = llamasrv.ModelCaps()
    assert llamasrv.parse_caps({}) == none == llamasrv.parse_caps(None) == llamasrv.parse_caps("x")
    assert none.tools is False and none.system_role is True and none.n_ctx == 0 and none.family == "other"
    # An older llama.cpp has no chat_template_caps: it would ignore tools without saying so.
    assert llamasrv.parse_caps({"chat_template": mockllama.TEMPLATE_QWEN}).tools is False
    half = {"chat_template_caps": {"supports_tools": True, "supports_tool_calls": False}}
    assert llamasrv.parse_caps(half).tools is False
    odd = llamasrv.parse_caps({
        "chat_template": 7, "default_generation_settings": {"n_ctx": -5},
        "chat_template_caps": {"supports_tools": "yes", "supports_tool_calls": 1, "supports_system_role": False,
                               "reasoning_effort_levels": ["low", 3, "", "high"]}})
    assert odd.tools is False and odd.system_role is False and odd.n_ctx == 0
    assert odd.effort_levels == ("low", "high") and odd.control_tags == () and odd.family == "other"
    many = llamasrv.parse_caps({"chat_template": " ".join(f"<|tag_{i}|>" for i in range(500))})
    assert len(many.control_tags) == llamasrv.MAX_CONTROL_TAGS
    back = llamasrv.ModelCaps.from_dict({"tools": 1, "n_ctx": True, "family": "llama", "effort_levels": "low",
                                         "control_tags": ["<a>", 5], "tool_images": True})
    assert back == llamasrv.ModelCaps(control_tags=("<a>",), tool_images=True)
    assert llamasrv.ModelCaps.from_dict(None) == none


def test_control_tag_pattern():
    text = "a <|im_end|> b </tool_response> c <turn|> d <|turn> e <start_of_turn> f < 3 > g <b>bold</b> <1> h<=>i"
    assert llamasrv.CONTROL_TAG_RE.findall(text) == [
        "<|im_end|>", "</tool_response>", "<turn|>", "<|turn>", "<start_of_turn>", "<b>", "</b>"]


async def test_tokenize_counts_control_strings_both_ways(mock_router):
    m = await mock_router()
    assert await m.client.tokenize("alpha", "hello") is None  # not loaded: no answer, and no load
    assert m.router.models["alpha"].status == "unloaded"
    await m.client.load("alpha")
    await eventually(lambda: m.router.models["alpha"].status == "loaded", what="alpha loaded")
    plain = await m.client.tokenize("alpha", "twelve chars")
    assert plain is not None and len(plain) == 3 and all(isinstance(t, int) for t in plain)
    text = "Before <|im_end|> after"
    special = await m.client.tokenize("alpha", text)
    literal = await m.client.tokenize("alpha", text, parse_special=False)
    assert special is not None and literal is not None and special != literal
    assert len([t for t in special if t < 1000]) == 1 and all(t >= 1000 for t in literal)
    same = "No tags in here at all."
    assert await m.client.tokenize("alpha", same) == await m.client.tokenize("alpha", same, parse_special=False)
    m.router.models["alpha"].special_tokens = ["<<SYS>>"]
    assert await m.client.tokenize("alpha", "<<SYS>>") != await m.client.tokenize("alpha", "<<SYS>>",
                                                                                  parse_special=False)
    assert await m.client.tokenize("alpha", "") == []
    assert await m.client.tokenize("no-such-model", "hello") is None
    assert await m.client.tokenize("", "hello") is None and await m.client.tokenize("alpha", None) is None
    assert (await mock_stats(m))["tokenize_calls"] == 8
    down = RouterClient(f"http://127.0.0.1:{free_port()}", KEY)
    try:
        assert await down.tokenize("alpha", "hello") is None
        assert await down.count_tokens("alpha", {"messages": [USER_MSG]}) is None
    finally:
        await down.close()


async def test_count_tokens_and_an_older_server_without_it(mock_router):
    m = await mock_router(models_max=2)
    body = {"messages": [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "x" * 400}]}
    assert await m.client.count_tokens("alpha", body) is None  # not loaded
    assert m.router.models["alpha"].status == "unloaded"
    await m.client.load("alpha")
    await m.client.load("beta")
    await eventually(lambda: all(m.router.models[i].status == "loaded" for i in ("alpha", "beta")), what="loaded")
    count = await m.client.count_tokens("alpha", body)
    assert isinstance(count, int) and 100 < count < 130
    with_tools = await m.client.count_tokens("alpha", {**body, "tools": TOOLS})
    assert with_tools is not None and with_tools > count
    picture = [{"role": "user", "content": [{"type": "text", "text": "x" * 400}, {
        "type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]}]
    assert await m.client.count_tokens("alpha", {"messages": picture}) is None  # alpha can't see pictures
    seen = await m.client.count_tokens("beta", {"messages": picture})
    assert seen is not None and seen >= mockllama.PICTURE_TOKENS + 100
    # The count is what the completion reports as its prompt.
    reply = await ask(m, "", messages=body["messages"], tools=None)
    assert reply["stats"]["promptTokens"] == count
    assert await m.client.count_tokens("alpha", "not a body") is None
    assert await m.client.count_tokens("alpha", {"messages": []}) is None
    assert (await mock_stats(m))["count_calls"] == 3
    async with aiohttp.ClientSession() as s, s.post(m.url + "/mock/no-count", json={},
                                                    headers={"Authorization": f"Bearer {KEY}"}) as r:
        assert r.status == 200
    assert await m.client.count_tokens("alpha", body) is None  # an llama.cpp without the route
    async with aiohttp.ClientSession() as s, s.post(m.url + "/mock/no-count", json={"on": False},
                                                    headers={"Authorization": f"Bearer {KEY}"}) as r:
        assert r.status == 200
    assert await m.client.count_tokens("alpha", body) == count


async def test_context_size_is_enforced_when_asked(mock_router):
    m = await mock_router()
    m.router.enforce_context = True  # (MOCKLLAMA_ENFORCE_CONTEXT=1 for a mock started as a program)
    m.router.models["alpha"].context_length = 200
    with pytest.raises(UserError) as ei:
        await ask(m, "word " * 400, tools=None)
    assert ei.value.message == llamasrv.MSG_CONTEXT_FULL and ei.value.status == 400
    assert (await ask(m, "hello", tools=None))["content"]


async def test_tool_loop_runs_against_the_mock(mock_router):
    """The real loop, the real client and the mock's request checks together."""
    from architect.tools import RunPlan, ToolContext, ToolResult, ToolSpec
    from architect.tools.loop import run_loop

    m = await mock_router()

    class TimeTool:
        spec = ToolSpec(name="get_time", description=TIME_TOOL["function"]["description"],
                        parameters=TIME_TOOL["function"]["parameters"], kind="other")

        def __init__(self) -> None:
            self.calls: list[dict] = []

        def describe(self, args: dict, done: bool) -> tuple[str, str]:
            return ("Checked the time" if done else "Checking the time"), str(args.get("place", ""))

        async def run(self, args: dict, ctx: ToolContext) -> ToolResult:
            self.calls.append(args)
            return ToolResult(text=f"It is 14:0{len(self.calls)} in {args['place']}.")

    class Sink:
        def __init__(self) -> None:
            self.text = ""
            self.steps: dict[str, dict] = {}
            self.notices: list[str] = []

        def on_delta(self, content: str, reasoning: str) -> None:
            self.text += content

        def step(self, step: dict, sources=()) -> None:
            self.steps[step["id"]] = dict(step)

        def notice(self, text: str) -> None:
            self.notices.append(text)

    async def complete(model_id, messages, on_delta, *, extra=None):
        return await m.client.chat_stream(model_id, messages, options=extra, on_delta=on_delta)

    async def before_step() -> bool:
        return False

    async def go(text: str, **plan_kw) -> tuple[dict, Sink, TimeTool]:
        sink, tool = Sink(), TimeTool()
        plan = RunPlan(tools=[tool], n_ctx=32768, budget_ctx=32768, reserve=2048, tool_tokens=8000,
                       step_extra={"presence_penalty": 0}, **plan_kw)

        def make_context(budget_chars: int, more_room: bool) -> ToolContext:
            return ToolContext(chat_id="c0ffee00", message_id="m1", run_id="0123456789ab", from_pc=True,
                               model_id="alpha", n_ctx=plan.n_ctx, budget_chars=budget_chars, more_room=more_room,
                               user_texts=[text], reply_sources=[], earlier_sources=[], next_n=lambda: 1,
                               update_step=lambda **_: None)

        result = await asyncio.wait_for(run_loop(
            complete=complete, model_id="alpha", history=[{"role": "user", "content": text}], plan=plan,
            sink=sink, make_context=make_context, before_step=before_step), 30)
        return result, sink, tool

    result, sink, tool = await go('mock:tool get_time {"place": "Paris"}')
    assert result["content"] == "The tool said: It is 14:01 in Paris." == sink.text
    assert tool.calls == [{"place": "Paris"}] and result["toolCalls"] == [] and result["stats"]["steps"] == 2
    assert [(s["status"], s["title"]) for s in sink.steps.values()] == [("done", "Checked the time")]
    assert sink.notices == []
    last = (await mock_stats(m))["last_request"]
    assert last["presence_penalty"] == 0 and last["parallel_tool_calls"] is False and last["max_tokens"] > 0
    assert last["tools"] == TOOLS and [msg["role"] for msg in last["messages"]] == ["user", "assistant", "tool"]

    result, sink, tool = await go('mock:toolloop get_time {"place": "town {n}"}', max_rounds=3)
    assert [a["place"] for a in tool.calls] == ["town 1", "town 2", "town 3"]  # then the loop says: answer now
    assert result["content"].startswith("The tool said:") and len(sink.notices) == 1

    result, sink, tool = await go('mock:tool2 get_time {"place": "Oslo"}')
    assert tool.calls == [{"place": "Oslo"}]  # one call per turn: the second one is dropped
    assert result["content"] == "The tool said: It is 14:01 in Oslo."

    result, sink, tool = await go('mock:tooltext get_time {"place": "Oslo"}')
    assert result["content"] == "Let me look that up.\n\nThe tool said: It is 14:01 in Oslo." == sink.text

    result, sink, tool = await go("mock:toolbad unknown")
    assert tool.calls == [] and [s["status"] for s in sink.steps.values()] == ["error"]
    assert result["content"].startswith("The tool said:")  # the model was told, and answered in words

    result, sink, tool = await go("mock:toolbad parse-error get_time")  # twice unreadable: then plain text
    assert tool.calls == [] and result["content"] and len(sink.notices) == 1

    result, sink, tool = await go('mock:toolraw get_time {"place": "Oslo"}')
    assert "<tool_call>" not in sink.text and "<tool_call>" not in result["content"]  # never shown raw
    assert tool.calls == [] and result["content"] == sink.text != "" and len(sink.notices) == 1

    stats = await mock_stats(m)
    assert stats["chat_errors"] == 2 and stats["tool_results_seen"] >= 6
