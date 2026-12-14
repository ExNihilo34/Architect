"""tools/e2e_real.py's gateway checks (the web app in step 1, steps 5-7) against the real gateway
on real loopback sockets, serving a copy of the real web app, with FakeBackend and
tools/mockllama.py behind /v1. The checks use blocking urllib like
the real run, so the servers run on an event loop in a thread of their own. Local trust is real
here too (the same-user check reads /proc/net/tcp on Linux)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from architect.gateway import create_app
from tests.fakes import FakeBackend
from tests.test_cluster import RECORDING_RPC_SERVER
from tests.test_llamasrv import KEY, free_port, mockllama


def _load_e2e() -> Any:
    """tools/e2e_real.py (not a package), shared with tests/test_packaging.py when it loaded it."""
    name = "architect_e2e_real"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parents[1] / "tools" / "e2e_real.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


e2e = _load_e2e()
WEB_DIR = Path(__file__).resolve().parents[1] / "architect" / "web"


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    """(port, backend) of a gateway running in a background thread."""
    monkeypatch.setenv("MOCKLLAMA_SPEED", "50")
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    state: dict[str, Any] = {}

    async def start() -> None:
        mock_port, port = free_port(), free_port()
        runners = [web.AppRunner(mockllama.create_app(None, KEY, 4))]
        await runners[0].setup()
        await web.TCPSite(runners[0], "127.0.0.1", mock_port).start()
        backend = FakeBackend(upstream=(f"http://127.0.0.1:{mock_port}", KEY))
        backend.resolve_model_for_api = lambda requested: mockllama.CACHE_MODEL_ID  # type: ignore[method-assign]
        web_dir = tmp_path / "web"  # a copy, so a test can take files away
        shutil.copytree(WEB_DIR, web_dir)
        runners.append(web.AppRunner(create_app(backend, port=port, devices_path=tmp_path / "devices.json",
                                                web_dir=web_dir, version="1.0.0")))
        await runners[1].setup()
        await web.TCPSite(runners[1], "127.0.0.1", port).start()
        state.update(port=port, backend=backend, runners=runners)

    def run() -> None:
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(start())
        finally:
            ready.set()
        loop.run_forever()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(10) and "port" in state
    yield state["port"], state["backend"]

    async def stop() -> None:
        for runner in reversed(state["runners"]):
            await runner.cleanup()
        await state["backend"].shutdown()

    asyncio.run_coroutine_threadsafe(stop(), loop).result(10)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()


def test_programs_on_this_pc_use_v1_without_origin_or_key(gateway):
    port, _ = gateway
    e2e.check_openai(e2e.Client(port, origin=False), max_tokens=4)


def test_browser_style_requests_work(gateway):
    port, _ = gateway
    c = e2e.Client(port)
    assert c.ok("GET", "/api/status")
    assert e2e.chat_once(c, "hello")["reply"]


def test_remote_looking_requests_and_foreign_hosts_are_refused(gateway):
    port, _ = gateway
    c = e2e.Client(port)
    e2e.check_remote_refused(c, port)
    code, _ = c.req("GET", "/api/status", headers={"Host": f"evil.example:{port}"})
    assert code == 403  # DNS rebinding protection (older gateways answered 401)


def test_api_key_works_for_v1_only_and_stops_when_signed_out(gateway):
    port, _ = gateway
    c = e2e.Client(port)
    device = e2e.check_api_key(c, port, max_tokens=4)
    assert device["kind"] == "api" and device["name"] == "e2e API key"
    assert all(d["id"] != device["id"] for d in c.ok("GET", "/api/devices"))


def test_expect_names_what_was_allowed():
    with pytest.raises(e2e.Fail, match="got 403 instead of 401$"):
        e2e._expect(403, (401,), "a forwarded (remote) request")
    e2e._expect(403, (401, 403), "a request with a foreign Host header")


# ---------------------------------------------------------------------------
# Step 1: the web app itself is served (a built Architect.exe without its web folder answers the API)
# ---------------------------------------------------------------------------


def test_web_app_check_fetches_the_page_and_everything_it_loads(gateway, monkeypatch):
    port, _ = gateway
    c = e2e.Client(port)
    fetched: list[str] = []
    raw = c.raw
    monkeypatch.setattr(c, "raw", lambda path, timeout=30: fetched.append(path) or raw(path, timeout))
    assert e2e.check_web_app(c) == {"files": len(fetched) - 1}  # the page itself isn't counted
    assert fetched[0] == "/"
    # The page's own files, the modules its script imports (also from a subfolder and back up),
    # the manifest's icons and the service worker.
    assert {"/assets/app.js", "/assets/app.css", "/assets/api.js", "/assets/ui/chat.js", "/assets/ui/dom.js",
            "/assets/markdown.js", "/manifest.webmanifest", "/icons/icon-192.png", "/icons/favicon.svg",
            "/sw.js"} <= set(fetched)
    # Every script of the web app is reached: nothing the app needs goes unchecked.
    scripts = {"/" + f.relative_to(WEB_DIR).as_posix() for f in (WEB_DIR / "assets").rglob("*.js")}
    assert scripts <= set(fetched), sorted(scripts - set(fetched))
    assert len(fetched) == len(set(fetched))


@pytest.mark.parametrize("gone,named", [
    ("assets", "/assets/app.css"),  # the first file the page asks for
    ("assets/ui/chat.js", "/assets/ui/chat.js"),  # a module another script imports
    ("manifest.webmanifest", "/manifest.webmanifest"),  # answered with the page (200), wrong kind
    ("icons/icon-512.png", "/icons/icon-512.png"),  # only named in the manifest
    ("sw.js", "/sw.js"),
])
def test_web_app_check_fails_when_a_file_is_missing(gateway, tmp_path, gone, named):
    port, _ = gateway
    target = tmp_path / "web" / gone
    shutil.rmtree(target) if target.is_dir() else target.unlink()
    with pytest.raises(e2e.Fail, match=f"the web app's file {named} -> "):
        e2e.check_web_app(e2e.Client(port))


def test_web_app_check_fails_without_the_web_folder(gateway, tmp_path):
    port, _ = gateway
    shutil.rmtree(tmp_path / "web")
    assert e2e.Client(port).ok("GET", "/api/ping")  # the API still answers...
    with pytest.raises(e2e.Fail, match="the web app's page: GET / -> 500"):
        e2e.check_web_app(e2e.Client(port))  # ...which is why the page is checked too


def test_web_app_check_fails_for_a_page_without_scripts(gateway, tmp_path):
    port, _ = gateway
    (tmp_path / "web" / "index.html").write_text("<!doctype html><title>Architect</title>", encoding="utf-8")
    with pytest.raises(e2e.Fail, match="doesn't load any script"):
        e2e.check_web_app(e2e.Client(port))


# ---------------------------------------------------------------------------
# Step 2: what Architect found out about the PC; steps 8 and after: nothing left running
# ---------------------------------------------------------------------------


class _Answers:
    """A stand-in for Client that answers GET /api/hardware."""

    def __init__(self, hardware: Any):
        self.hardware = hardware

    def ok(self, method: str, path: str, body: Any = None, timeout: float = 30) -> Any:
        assert (method, path) == ("GET", "/api/hardware")
        return self.hardware


def test_hardware_check_passes_for_a_real_answer():
    hw = {"cpu": " AMD Ryzen 7 7800X3D ", "ramBytes": 32 * 2**30, "recommendedBackend": "cuda"}
    assert e2e.check_hardware(_Answers(hw)) == {"cpu": "AMD Ryzen 7 7800X3D", "ramGB": 32.0, "backend": "cuda"}


@pytest.mark.parametrize("hardware,said", [
    ({"cpu": "Some CPU", "ramBytes": 0}, "reports no memory"),
    ({"cpu": "Some CPU"}, "reports no memory"),
    ({"cpu": "Some CPU", "ramBytes": True}, "reports no memory"),
    ({"cpu": "", "ramBytes": 2**30}, "reports no processor name"),
    ({"cpu": "   ", "ramBytes": 2**30}, "reports no processor name"),
    ({"ramBytes": 2**30}, "reports no processor name"),
])
def test_hardware_check_fails_when_detection_found_nothing(hardware, said):
    with pytest.raises(e2e.Fail, match=said):
        e2e.check_hardware(_Answers(hardware))


def test_engine_stopped_check_passes_when_nothing_from_the_data_folder_runs(tmp_path):
    home = tmp_path / "home"
    (home / "engine").mkdir(parents=True)
    elsewhere = tmp_path / "other" / "llama-server"
    programs = lambda: [(11, str(elsewhere)), (12, str(tmp_path / "home-2" / "llama-server"))]  # noqa: E731
    e2e.check_engine_stopped(home, timeout=0.2, programs=programs)


def test_engine_stopped_check_waits_for_programs_to_end(tmp_path):
    home = tmp_path / "home"
    (home / "engine").mkdir(parents=True)
    seen: list[int] = []

    def programs() -> list[tuple[int, str]]:
        seen.append(1)
        return [(21, str(home / "engine" / "llama-server"))] if len(seen) < 2 else []

    e2e.check_engine_stopped(home, timeout=10, programs=programs)
    assert len(seen) == 2


def test_engine_stopped_check_names_what_is_left(tmp_path):
    home = tmp_path / "home"
    (home / "engine" / "b1-cpu").mkdir(parents=True)
    programs = lambda: [(31, str(home / "engine" / "b1-cpu" / "llama-server.exe")), (32, "/usr/bin/python3")]  # noqa: E731
    with pytest.raises(e2e.Fail, match=r"still running after 0 s: llama-server\.exe \(process 31\)$"):
        e2e.check_engine_stopped(home, timeout=0.3, programs=programs)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_running_programs_finds_a_program_started_from_the_data_folder(tmp_path):
    import subprocess

    home = tmp_path / "home"
    (home / "engine").mkdir(parents=True)
    exe = home / "engine" / "llama-server"
    # A copy of the shell, waiting for input that never comes. Not "sleep": on newer Ubuntu that
    # is one program for all of coreutils, which refuses to run under another name.
    shutil.copy2("/bin/sh", exe)
    p = subprocess.Popen([str(exe), "-c", "read line"], stdin=subprocess.PIPE)
    try:
        assert (p.pid, str(exe)) in [(pid, path) for pid, path in e2e.running_programs() if pid == p.pid]
        with pytest.raises(e2e.Fail, match=rf"llama-server \(process {p.pid}\)"):
            e2e.check_engine_stopped(home, timeout=0.3)
    finally:
        p.kill()
        p.wait(10)
        p.stdin.close()
    e2e.check_engine_stopped(home, timeout=10)


def test_running_programs_reads_the_windows_and_ps_listings():
    class Done:
        def __init__(self, code: int, out: str, err: str = ""):
            self.returncode, self.stdout, self.stderr = code, out, err

    win = "4\tC:\\Windows\\System32\\ntoskrnl.exe\r\n812\tC:\\Users\\A B\\AppData\\Local\\Temp\\architect-e2e-x\\engine\\llama-server.exe\r\n\r\n"
    got = e2e.running_programs("win32", run=lambda cmd, **kw: Done(0, win))
    assert got == [(4, "C:\\Windows\\System32\\ntoskrnl.exe"),
                   (812, "C:\\Users\\A B\\AppData\\Local\\Temp\\architect-e2e-x\\engine\\llama-server.exe")]
    ps = "    1 /sbin/launchd\n  733 /Users/a/Library/Application Support/x/llama-server\n"
    assert e2e.running_programs("darwin", run=lambda cmd, **kw: Done(0, ps)) == [
        (1, "/sbin/launchd"), (733, "/Users/a/Library/Application Support/x/llama-server")]
    with pytest.raises(e2e.Fail, match="could not list the running programs"):
        e2e.running_programs("win32", run=lambda cmd, **kw: Done(1, "", "Access denied"))


# ---------------------------------------------------------------------------
# check_rpc_server: the real rpc-server on the Windows runner, a stand-in here
# ---------------------------------------------------------------------------


def _installed_build(home: Path, *, rpc_server: bool = True) -> Path:
    """A llama.cpp build in Architect's data folder, as engine.Installer.list_installed() finds it,
    with tests/test_cluster.py's recording stand-in for rpc-server."""
    folder = home / "engine" / "b9000-cpu"
    folder.mkdir(parents=True)
    (folder / ("llama-server.exe" if sys.platform == "win32" else "llama-server")).write_text("", encoding="utf-8")
    if rpc_server:
        program = folder / "rpc-server"
        program.write_text(f"#!{sys.executable}\n{RECORDING_RPC_SERVER}", encoding="utf-8")
        program.chmod(0o755)
    return folder


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in rpc-server is a Python script")
def test_rpc_server_check_starts_it_as_architect_does(tmp_path, monkeypatch):
    _installed_build(tmp_path)
    log = tmp_path / "args.jsonl"
    monkeypatch.setenv("RPC_ARGS_LOG", str(log))
    monkeypatch.setenv("RPC_KNOWS_DEVICE", "1")
    got = e2e.check_rpc_server(tmp_path)
    assert got["program"] == "rpc-server" and got["build"] == "b9000-cpu"
    assert got["started"] == ["--device CPU -c", "-c"]  # "lend the memory too", then its own choice
    runs = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert len(runs) == 2 and all(run[:2] == ["-H", "127.0.0.1"] for run in runs)  # (never on the network)


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in rpc-server is a Python script")
def test_rpc_server_check_fails_when_a_build_no_longer_takes_an_option(tmp_path, monkeypatch):
    """Architect itself falls back to a plainer command line; the check names the lost option."""
    _installed_build(tmp_path)
    monkeypatch.setenv("RPC_ARGS_LOG", str(tmp_path / "args.jsonl"))
    monkeypatch.setenv("RPC_KNOWS_DEVICE", "0")
    with pytest.raises(e2e.Fail, match=r"didn't take --device CPU -c: it only started with -c \(refused: "
                                       r"--device CPU -c: "):
        e2e.check_rpc_server(tmp_path)


def test_rpc_server_check_fails_for_a_build_without_it(tmp_path):
    _installed_build(tmp_path, rpc_server=False)
    with pytest.raises(e2e.Fail, match="has no rpc-server: b9000-cpu"):
        e2e.check_rpc_server(tmp_path)
    with pytest.raises(e2e.Fail, match="has no rpc-server: no build installed"):
        e2e.check_rpc_server(tmp_path / "elsewhere")


# ---------------------------------------------------------------------------
# send_now: "Send now" stops the reply in progress (check_queue)
# ---------------------------------------------------------------------------


class _QueueClient:
    """Stands in for e2e_real.Client in send_now(): Architect's chats as far as "Send now" goes.
    ``long_reply``: how the long reply has ended when "Send now" comes ("Stopped" by it, or
    "through" by itself just before, or another error)."""

    def __init__(self, long_reply: str):
        self.long_reply = long_reply
        self.chats: dict[str, list[dict]] = {}

    def ok(self, method: str, path: str, body: Any = None, timeout: float = 30.0) -> dict:
        if (method, path) == ("POST", "/api/chats"):
            self.chats[f"c{len(self.chats)}"] = []
            return {"id": f"c{len(self.chats) - 1}"}
        chat_id, *rest = path.removeprefix("/api/chats/").split("/")
        msgs = self.chats[chat_id]
        if rest == ["send"]:
            msgs += [{"role": "user", "content": body["content"]},
                     {"role": "assistant", "id": f"a{len(msgs)}", "content": "1\n2\n3", "pending": True}]
            return {}
        if rest == ["queue"]:
            return {"queue": [{"id": "q1", "content": body["content"]}]}
        if rest == ["queue", "q1", "send"]:
            msgs[-1]["pending"] = False
            if self.long_reply != "through":
                msgs[-1]["error"] = self.long_reply
            msgs += [{"role": "user", "content": "Say yes."}, {"role": "assistant", "id": "yes", "content": "Yes."}]
            return {"assistantId": "yes"}
        assert (method, rest) == ("GET", []), path
        return {"messages": msgs}

    def stream(self, path: str, timeout: float = 0) -> Any:
        yield {"type": "done"}


def test_send_now_stops_the_reply_in_progress():
    c = _QueueClient("Stopped")
    chat_id = e2e.new_chat(c)
    assert e2e.send_now(c, chat_id, 0)["content"] == "Yes."
    assert e2e.send_now(c, chat_id, 4)["content"] == "Yes."  # (after a chat's first messages)


def test_send_now_after_the_reply_was_through_by_itself_is_told_apart():
    """Nothing was left to stop: check_queue then tries once more in a new chat."""
    c = _QueueClient("through")
    assert e2e.send_now(c, e2e.new_chat(c), 0) is None


def test_send_now_fails_when_the_reply_in_progress_ended_otherwise():
    c = _QueueClient("The model stopped answering.")
    with pytest.raises(e2e.Fail, match="Send now didn't stop the reply in progress"):
        e2e.send_now(c, e2e.new_chat(c), 0)
