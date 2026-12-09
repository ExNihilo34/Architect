from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import errno
import http.server
import importlib.util
import json
import logging
import sys
import socket
import threading
import time
import types
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import pytest

from architect import main as m
from architect import winsys
from architect.config import ENV_HOME, ConfigStore, Paths
from architect.gateway import Gateway
from architect.schema import UserError
from tests.fakes import FakeBackend


def test_parse_args_defaults_and_flags():
    a = m.parse_args([])
    assert not a.headless and not a.autostart and a.port == 0
    a = m.parse_args(["--autostart", "--headless", "--no-window", "--port", "9100", "--home", "x"])
    assert a.autostart and a.headless and a.no_window and a.port == 9100 and a.home == "x"
    with pytest.raises(SystemExit):
        m.parse_args(["--port", "70000"])


def test_instance_name_default_vs_custom_home(tmp_path, monkeypatch):
    assert m._instance_name(Paths.at(tmp_path)) == "ArchitectLocalAI"
    name_a = m._instance_name(Paths.at(tmp_path / "a"), custom_home=True)
    name_b = m._instance_name(Paths.at(tmp_path / "b"), custom_home=True)
    assert name_a.startswith("ArchitectLocalAI-") and name_a != name_b
    # --home pointing at the standard folder is the normal install: the installer must find it.
    assert m._instance_name(Paths.standard(), custom_home=True) == "ArchitectLocalAI"


def test_architect_database_home_is_not_used_as_data_folder(tmp_path, monkeypatch):
    """Architect Database / Instant Client set ARCHITECT_HOME to their own program folder."""
    from architect import config

    db_home = tmp_path / "dbhome_1"
    (db_home / "bin").mkdir(parents=True)
    (db_home / "network" / "admin").mkdir(parents=True)
    monkeypatch.delenv(ENV_HOME, raising=False)
    monkeypatch.setenv(config.LEGACY_ENV_HOME, str(db_home))
    assert config.custom_home() == ""
    assert Paths.default().data_dir == Paths.standard().data_dir
    # A data folder made by an older Architect through ARCHITECT_HOME still works...
    ours = tmp_path / "ours"
    (ours / "chats").mkdir(parents=True)
    (ours / "config.json").write_text(json.dumps({"settings": {}}), encoding="utf-8")
    (ours / "ArchitectLocalAI.lock").write_text("1", encoding="utf-8")
    monkeypatch.setenv(config.LEGACY_ENV_HOME, str(ours))
    assert config.custom_home() == str(ours)
    # ...but a foreign config.json is not Architect's.
    (ours / "config.json").write_text("[1, 2]", encoding="utf-8")
    assert config.custom_home() == ""
    # The new variable always wins.
    monkeypatch.setenv(ENV_HOME, str(db_home))
    assert config.custom_home() == str(db_home)


def test_local_url_reads_config_without_store(tmp_path):
    p = Paths.at(tmp_path)
    assert m._local_url(p) == ("http://127.0.0.1:8686/", True)
    p.config.write_text(json.dumps({"port": 9001, "settings": {"openAs": "browser"}}), encoding="utf-8")
    assert m._local_url(p) == ("http://127.0.0.1:9001/", False)
    assert m._local_url(p, 9002)[0] == "http://127.0.0.1:9002/"


def test_first_launch_setup_waits_while_the_config_cant_be_read(tmp_path, monkeypatch):
    """Right after Windows starts, a virus scanner or OneDrive may hold config.json: "Start with
    Windows" must not be registered from the stand-in defaults (on) when the user turned it off."""
    from pathlib import Path

    from architect.config import ConfigStore

    p = Paths.at(tmp_path)
    p.ensure()
    p.config.write_text(json.dumps({"settings": {"startAtLogin": False}}), encoding="utf-8")
    before = p.config.read_bytes()
    locked = [True]
    real = Path.read_text

    def read_text(self, *a, **kw):
        if self == p.config and locked[0]:
            raise PermissionError(13, "The process cannot access the file")
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(ConfigStore, "READ_RETRY_SECONDS", 0.0)
    registered: list[bool] = []
    monkeypatch.setattr(winsys, "is_frozen", lambda: True)
    monkeypatch.setattr(winsys, "app_command", lambda autostart=False: "Architect.exe --autostart")
    monkeypatch.setattr(winsys, "set_start_at_login", lambda enabled, command: registered.append(enabled))
    monkeypatch.setattr(m.sys, "platform", "win32")
    m._first_launch_setup(p)
    assert registered == [] and p.config.read_bytes() == before  # left for the next start
    locked[0] = False
    m._first_launch_setup(p)
    assert registered == [False]
    assert json.loads(p.config.read_bytes())["installedVersion"] == m.__version__


class _Ring:
    def __init__(self):
        self.lines: list[str] = []

    def write(self, line: str) -> None:
        self.lines.append(line)


def test_ring_handler_buffers_until_attached():
    h = m._RingHandler()
    h.setFormatter(logging.Formatter("%(message)s"))
    logger = logging.getLogger("architect.test.ring")
    logger.addHandler(h)
    logger.setLevel(logging.INFO)
    try:
        logger.info("early")
        ring = _Ring()
        h.attach(ring)
        logger.info("late")
    finally:
        logger.removeHandler(h)
    assert ring.lines == ["early", "late"]


def test_setup_logging_writes_file(tmp_path):
    p = Paths.at(tmp_path)
    p.ensure()
    root = logging.getLogger()
    old = list(root.handlers), root.level
    try:
        m.setup_logging(p, verbose=False)
        logging.getLogger("architect.test").info("hello file")
        for h in root.handlers:
            h.flush()
        assert "hello file" in (p.logs_dir / "architect.log").read_text(encoding="utf-8")
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
            h.close()
        for h in old[0]:
            root.addHandler(h)
        root.setLevel(old[1])


# ---------------------------------------------------------------------------
# Tray "Connect iPhone…"
# ---------------------------------------------------------------------------

def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def test_pair_code_message_uses_the_real_expiry():
    now = 1_800_000_000.0
    text = m.pair_code_message({"code": "ABCD-EFGH", "expiresAt": _iso(now + 600)}, now)
    assert text == ("Enter this code in the Architect app on your iPhone, or on the sign-in page:\n\n"
                    "ABCD-EFGH\n\nThe code works for 10 minutes.")
    assert m.pair_code_message({"code": "X", "expiresAt": _iso(now + 290)}, now).endswith("works for 5 minutes.")
    assert m.pair_code_message({"code": "X", "expiresAt": _iso(now + 20)}, now).endswith("works for 1 minute.")
    assert m.pair_code_message({"code": "X", "expiresAt": _iso(now - 20)}, now).endswith("works for 1 minute.")
    for odd in ("", "soon", None, 5, "2026-12-04T05:49:24"):  # no time zone: can't tell
        assert m.pair_code_message({"code": "X", "expiresAt": odd}, now).endswith("works for a few minutes.")


def test_pair_code_message_with_server_address():
    now = 1_800_000_000.0
    text = m.pair_code_message({"code": "ABCD-EFGH", "expiresAt": _iso(now + 600)}, now,
                               server_url="https://pc.tail1234.ts.net")
    assert "ABCD-EFGH\n\nServer address for the iPhone app:\nhttps://pc.tail1234.ts.net\n\n" in text


class _LoopThread:
    """An event loop running in its own thread, like Architect's."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="test-loop", daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


class _FakeApp:
    """What Runner.pair uses of architect.app.App, with a real Gateway."""

    def __init__(self, loop, gateway, settings, remote=None):
        self.loop = loop
        self.gateway = gateway
        self._settings = settings
        self.remote = remote or {"mode": "off", "state": "off", "url": ""}
        self.config = types.SimpleNamespace(get=lambda: {"settings": dict(self._settings), "port": 8686})
        self.status_threads: list[str] = []

    def status(self):
        self.status_threads.append(threading.current_thread().name)
        return {"remote": dict(self.remote)}


@pytest.fixture
def pair_env(tmp_path, monkeypatch):
    lt = _LoopThread()
    backend = FakeBackend(settings={"requireLoginOnPC": True})
    gw = Gateway(backend, port=8686, classic_port=8687, devices_path=tmp_path / "devices.json",
                 web_dir=tmp_path, version="1.0.0")
    made_on: list[str] = []
    real_new = gw.new_pair_code

    def new_pair_code(urls):
        made_on.append(threading.current_thread().name)
        return real_new(urls)

    monkeypatch.setattr(gw, "new_pair_code", new_pair_code)
    app = _FakeApp(lt.loop, gw, {"requireLoginOnPC": True, "openAs": "app"})
    runner = m.Runner(argparse.Namespace(), Paths.at(tmp_path), m._RingHandler())
    runner.app = app
    shown: list[tuple] = []
    monkeypatch.setattr(winsys, "show_info", lambda title, text: shown.append(("info", title, text)))
    monkeypatch.setattr(winsys, "show_error", lambda title, text: shown.append(("error", title, text)))
    monkeypatch.setattr(winsys, "open_ui", lambda url, as_app=True: shown.append(("open", url, as_app)))
    env = types.SimpleNamespace(runner=runner, app=app, gateway=gw, shown=shown, made_on=made_on, loop=lt)
    yield env
    lt.close()


def test_pair_opens_the_settings_page_normally(pair_env):
    pair_env.app._settings["requireLoginOnPC"] = False
    pair_env.runner.pair()
    assert pair_env.shown == [("open", "http://127.0.0.1:8686/#/settings/iphone", True)]
    assert pair_env.made_on == []


def test_pair_with_login_required_shows_a_code_made_on_the_loop(pair_env, caplog):
    caplog.set_level(logging.DEBUG)
    started = time.time()
    pair_env.runner.pair()
    (kind, title, text), = pair_env.shown
    assert kind == "info" and title == "Connect a device"
    assert pair_env.made_on == ["test-loop"] and pair_env.app.status_threads == ["test-loop"]
    code = text.split("\n")[2]
    assert text.startswith("Enter this code in the Architect app on your iPhone, or on the sign-in page:\n\n")
    assert text.endswith("\n\nThe code works for 10 minutes.") and "Server address" not in text
    assert time.time() - started < 5
    # It is a real, live code of this gateway...
    assert pair_env.gateway.auth.codes.redeem(code)
    # ...and it never goes to the log, which paired devices can read.
    assert code not in caplog.text and "made a pairing code from the tray" in caplog.text


def test_pair_code_names_the_remote_address_when_remote_access_is_on(pair_env):
    pair_env.app.remote = {"mode": "tailscale", "state": "on", "url": "https://pc.tail1234.ts.net"}
    pair_env.runner.pair()
    (_, _, text), = pair_env.shown
    assert "Server address for the iPhone app:\nhttps://pc.tail1234.ts.net\n" in text
    pair_env.shown.clear()
    # Not when it's off, or the address isn't one an iPhone could use.
    for remote in ({"mode": "tailscale", "state": "starting", "url": "https://pc.tail1234.ts.net"},
                   {"mode": "lan", "state": "on", "url": "ftp://nope"}):
        pair_env.app.remote = remote
        pair_env.runner.pair()
        (_, _, text), = pair_env.shown
        assert "Server address" not in text and "127.0.0.1" not in text
        pair_env.shown.clear()


def test_pair_shows_plain_errors(pair_env, monkeypatch):
    def refuse(urls):
        raise UserError("Architect couldn't open its list of paired devices. Restart Architect and try again.", 503)

    monkeypatch.setattr(pair_env.gateway, "new_pair_code", refuse)
    pair_env.runner.pair()
    assert pair_env.shown == [("error", "Architect",
                               "Architect couldn't open its list of paired devices. Restart Architect and try again.")]
    pair_env.shown.clear()

    monkeypatch.setattr(pair_env.gateway, "new_pair_code", lambda urls: 1 / 0)
    pair_env.runner.pair()
    assert pair_env.shown == [("error", "Architect", m.MSG_PAIR_FAILED)]


def _run_coroutine_threadsafe_before_3_12(coro, loop):
    """Like Python 3.10/3.11: cancelling the returned future doesn't stop a coroutine that
    hasn't started yet."""
    cf: concurrent.futures.Future = concurrent.futures.Future()

    async def run():
        try:
            result = await coro
        except BaseException as exc:  # noqa: BLE001
            if not cf.done():
                cf.set_exception(exc)
        else:
            if not cf.done():
                cf.set_result(result)

    loop.call_soon_threadsafe(lambda: loop.create_task(run()))
    return cf


@pytest.mark.parametrize("old_python", [False, True])
def test_pair_gives_up_when_the_loop_does_not_answer(pair_env, monkeypatch, old_python):
    monkeypatch.setattr(m, "PAIR_CODE_TIMEOUT", 0.2)
    if old_python:
        monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", _run_coroutine_threadsafe_before_3_12)
    gate = threading.Event()
    pair_env.loop.loop.call_soon_threadsafe(gate.wait, 5)  # the loop is stuck for a moment
    started = time.monotonic()
    pair_env.runner.pair()
    gate.set()
    assert time.monotonic() - started < 3
    assert pair_env.shown == [("error", "Architect", m.MSG_PAIR_FAILED)]
    time.sleep(0.1)
    assert pair_env.made_on == []  # cancelled: no stray code once the loop is free


def test_pair_without_a_running_loop(pair_env, recwarn):
    pair_env.app.loop = None
    pair_env.runner.pair()
    assert pair_env.shown == [("error", "Architect", m.MSG_PAIR_FAILED)]
    pair_env.shown.clear()
    closed = asyncio.new_event_loop()
    closed.close()
    pair_env.app.loop = closed  # Architect is quitting
    pair_env.runner.pair()
    assert pair_env.shown == [("error", "Architect", m.MSG_PAIR_FAILED)]
    assert not [w for w in recwarn if "never awaited" in str(w.message)]
    pair_env.shown.clear()
    pair_env.runner.app = None  # not started yet: nothing to do
    pair_env.runner.pair()
    assert pair_env.shown == []


def test_one_pairing_box_at_a_time(pair_env, monkeypatch):
    release = threading.Event()
    opened: list[str] = []

    def box(title, text):
        opened.append(text)
        release.wait(5)  # MessageBox waits until it is closed

    monkeypatch.setattr(winsys, "show_info", box)
    first = threading.Thread(target=pair_env.runner.pair)
    first.start()
    end = time.monotonic() + 5
    while not opened and time.monotonic() < end:
        time.sleep(0.01)
    pair_env.runner.pair()  # a second click while the box is open: no second code
    assert len(opened) == 1 and len(pair_env.made_on) == 1
    release.set()
    first.join(5)
    pair_env.runner.pair()  # after it was closed: a fresh code
    assert len(opened) == 2 and len(pair_env.made_on) == 2


def test_make_tray_wires_pairing_and_the_light_icon(monkeypatch):
    from architect import tray as tray_mod

    made: dict = {}

    class FakeTray:
        def __init__(self, icon_path, callbacks, **kwargs):
            made.update(icon=icon_path, callbacks=callbacks, **kwargs)

    monkeypatch.setattr(tray_mod, "Tray", FakeTray)
    runner = types.SimpleNamespace(paired=threading.Event())
    runner.pair = runner.paired.set
    t = m._make_tray([runner])
    assert isinstance(t, FakeTray)
    assert made["icon"].name == "tray.png" and made["icon"].is_file()
    assert made["light_icon_path"].name == "tray-light.png" and made["light_icon_path"].is_file()
    assert made["light_taskbar"] is winsys.taskbar_is_light
    made["callbacks"].on_pair()  # on pystray's thread: hands off at once
    assert runner.paired.wait(5)


# ---------------------------------------------------------------------------
# main(): the start every owner runs (tray, app thread, window, single instance, quitting)
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[1]


def _wait_until(condition, seconds: float = 10.0) -> bool:
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > end:
            return False
        time.sleep(0.01)
    return True


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _FakeTray:
    """Like architect.tray.Tray with pystray: run() blocks the main thread until stop().
    ``script(tray)`` plays the owner: it runs on a thread of its own, like pystray's."""

    script = None

    def __init__(self, icon_path, callbacks, **kwargs):
        self.callbacks = callbacks
        self.stopped = threading.Event()
        self.ran = False
        self.failures: list[BaseException] = []
        self.start_at_login: list[bool] = []

    def run(self):
        self.ran = True
        script = type(self).script
        if script is not None:
            threading.Thread(target=self._play, args=(script,), name="fake-tray-menu", daemon=True).start()
        if not self.stopped.wait(60):
            raise AssertionError("the tray was never stopped")

    def _play(self, script):
        try:
            script(self)
        except BaseException as exc:  # noqa: BLE001 - reported by the test
            self.failures.append(exc)
            self.stopped.set()

    def stop(self):
        self.stopped.set()

    def set_status(self, tooltip):
        pass

    def set_models(self, models):
        pass

    def set_start_at_login(self, enabled):
        self.start_at_login.append(enabled)


class _StartApp:
    """Stands in for architect.app.App inside main(): starts at once, keeps the real settings
    file, and records what it is asked to do and on which thread."""

    start_error: Optional[BaseException] = None
    gate: Optional[threading.Event] = None  # when set: creating the app waits for it
    remote = {"mode": "off", "state": "off"}

    def __init__(self, paths, *, headless=False, port=None, server_path_override=None, tray=None):
        if type(self).gate is not None:
            assert type(self).gate.wait(10)
        self.paths, self.headless, self.tray = paths, headless, tray
        self.config = ConfigStore(paths.config)
        if port:
            self.config.update(lambda c: c.__setitem__("port", port))
        self.app_log = _Ring()
        self.loop = None
        self.quit_event = asyncio.Event()
        self.gateway = None
        self.calls: list[tuple] = []
        self.started = self.stopped = False

    async def start(self):
        self.loop = asyncio.get_running_loop()
        if type(self).start_error is not None:
            raise type(self).start_error
        port = self.config.get()["port"]
        self.gateway = types.SimpleNamespace(local_url=lambda: f"http://127.0.0.1:{port}/")
        self.started = True

    async def stop(self):
        self.stopped = True

    def quit(self):  # as App.quit: raises RuntimeError once the loop has closed
        if self.loop:
            self.loop.call_soon_threadsafe(self.quit_event.set)
        else:
            self.quit_event.set()

    def call_soon(self, fn, *args):
        self.loop.call_soon_threadsafe(fn, *args)

    def status(self):
        return {"remote": dict(type(self).remote)}

    def _record(self, name, *args):
        self.calls.append((name, *args, threading.current_thread().name))

    def select_model(self, model_id):
        self._record("select_model", model_id)

    def unload_model(self):
        self._record("unload_model")

    def update_settings(self, patch):
        self._record("update_settings", patch)


class _FakeKeepAwake:
    made: list = []

    def __init__(self, reason=""):
        self.reason, self.states, self.closed = reason, [], False
        type(self).made.append(self)

    def set(self, on):
        self.states.append(on)
        return on

    def close(self):
        self.closed = True


@pytest.fixture
def start_env(tmp_path, monkeypatch):
    """Everything main() touches outside Architect's own code: the data folder, the log set-up,
    winsys (single instance, windows, message boxes, power) and the tray icon."""
    from architect import tray as tray_mod

    home = tmp_path / "home"
    monkeypatch.setenv(ENV_HOME, str(home))
    root = logging.getLogger()
    saved = list(root.handlers), root.level, logging.getLogger("aiohttp.access").level
    env = types.SimpleNamespace(
        home=home, paths=Paths.at(home), first=True, instances=[], opened=[], errors=[], quiet=[],
        quit_listeners=[], quit_requests=[], quit_result=True, trays=[], runners=[], apps=[], failures=[])

    def single_instance(name="ArchitectLocalAI"):
        env.instances.append(name)
        return env.first

    def request_quit(name="ArchitectLocalAI", timeout=0.0):
        env.quit_requests.append(name)
        return env.quit_result

    monkeypatch.setattr(winsys, "single_instance", single_instance)
    monkeypatch.setattr(winsys, "open_ui", lambda url, as_app=True: env.opened.append((url, as_app)))
    monkeypatch.setattr(winsys, "show_error", lambda title, text: env.errors.append((title, text)))
    monkeypatch.setattr(winsys, "quiet_error_boxes", lambda: env.quiet.append(len(env.runners)))
    monkeypatch.setattr(winsys, "on_quit_request", lambda name, cb: env.quit_listeners.append((name, cb)) or True)
    monkeypatch.setattr(winsys, "request_quit", request_quit)
    monkeypatch.setattr(winsys, "on_battery", lambda: False)
    _FakeKeepAwake.made = []
    monkeypatch.setattr(winsys, "KeepAwake", _FakeKeepAwake)
    monkeypatch.setattr(m, "KEEP_AWAKE_CHECK_SECONDS", 0.02)
    monkeypatch.setattr(m, "PROBE_TIMEOUT", 0.3)

    class Tray(_FakeTray):
        script = None

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            env.trays.append(self)

    class Runner(m.Runner):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            env.runners.append(self)

    class App(_StartApp):
        start_error = None
        gate = None
        remote = {"mode": "off", "state": "off"}

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            env.apps.append(self)

    monkeypatch.setattr(tray_mod, "Tray", Tray)
    monkeypatch.setattr(m, "Runner", Runner)
    env.Tray, env.App = Tray, App

    def fake_app():
        import architect.app

        monkeypatch.setattr(architect.app, "App", App)

    def settings(**values):
        env.paths.ensure()
        env.paths.config.write_text(json.dumps({"settings": values}), encoding="utf-8")

    def log_text():
        for h in logging.getLogger().handlers:
            h.flush()
        return (env.paths.logs_dir / "architect.log").read_text(encoding="utf-8")

    def app_ready(tray=None):
        """Wait (as the owner would) until Architect has started; returns the app."""
        assert _wait_until(lambda: env.runners and env.runners[0].ready.is_set())
        assert env.runners[0].error is None, env.runners[0].error
        return env.runners[0].app

    def in_background(action):
        """Run ``action`` beside main() (which blocks the test). Whatever goes wrong there is
        reported when the test ends, and Architect is told to quit so that main() returns."""
        def run():
            try:
                action()
            except BaseException as exc:  # noqa: BLE001
                env.failures.append(exc)
                _wait_until(lambda: env.runners, 5)
                for runner in env.runners:
                    runner.quit()

        threading.Thread(target=run, name="test-background", daemon=True).start()

    env.fake_app, env.settings, env.log_text, env.app_ready = fake_app, settings, log_text, app_ready
    env.in_background = in_background
    yield env
    for h in list(root.handlers):
        root.removeHandler(h)
        h.close()
    for h in saved[0]:
        root.addHandler(h)
    root.setLevel(saved[1])
    logging.getLogger("aiohttp.access").setLevel(saved[2])
    for tray in env.trays:
        assert not tray.failures, tray.failures
    assert not env.failures, env.failures


def _quit_when_ready(env):
    def script(tray):
        env.app_ready()
        tray.callbacks.on_quit()
    return script


def test_quit_architect_from_the_tray_ends_cleanly_with_the_real_app(start_env):
    """"Quit Architect" used to end in "RuntimeError: Event loop is closed", which the windowed
    Architect.exe showed as a crash window: main() asked the app to quit again after its event
    loop had closed."""
    env = start_env
    port = _free_port()
    env.Tray.script = _quit_when_ready(env)
    assert m.main(["--port", str(port), "--no-window"]) == 0
    assert env.errors == [] and env.opened == []
    (runner,), (tray,) = env.runners, env.trays
    assert tray.ran and tray.stopped.is_set()
    assert runner.error is None and not runner.thread.is_alive()
    assert runner.app.loop.is_closed()
    runner.quit()  # once more, as late as can be: still nothing to report
    text = env.log_text()
    assert f"listening on http://127.0.0.1:{port}" in text and "Architect is shutting down" in text
    assert "Traceback" not in text
    assert env.quiet == [0]  # Windows' own error boxes were switched off before anything started
    assert tray.start_at_login  # the real app ticked (or unticked) "Start with Windows"


def test_port_taken_by_another_program_is_explained_once_with_the_real_app(start_env):
    """A start that fails after the app object exists used to end in the same RuntimeError, so
    the prepared message was never shown."""
    env = start_env
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen(1)  # some other program: it never answers
        port = other.getsockname()[1]
        assert m.main(["--port", str(port), "--no-window"]) == 1
    (title, text), = env.errors
    assert title == "Architect"
    assert text == m.MSG_PORT_BUSY.format(port=port, log=env.paths.logs_dir / "architect.log")
    assert f"(port {port})" in text and "--port" not in text and "restart the PC" in text
    assert env.opened == [] and env.trays[0].stopped.is_set()
    assert isinstance(env.runners[0].error, m.StartupError)
    assert "Architect stopped because of an error" in env.log_text()  # the cause is in the log it names


class _PingHandler(http.server.BaseHTTPRequestHandler):
    body = b"{}"

    def do_GET(self):
        body = type(self).body if self.path == "/api/ping" else b"not found"
        self.send_response(200 if self.path == "/api/ping" else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _Server(http.server.HTTPServer):
    allow_reuse_address = False


@pytest.fixture
def ping_server():
    """A program on a loopback port that answers GET /api/ping with ``body``."""
    servers = []

    def start(body: bytes) -> int:
        handler = type("Handler", (_PingHandler,), {"body": body})
        server = _Server(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server.server_address[1]

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def test_port_taken_by_another_architect_names_the_other_windows_account(start_env, ping_server):
    """Two Windows accounts signed in on one PC: the second Architect passes the single-instance
    check (it is per account) and then finds the first one on its port."""
    env = start_env
    env.fake_app()
    port = ping_server(json.dumps({"app": "architect", "version": "1.0.0"}).encode())
    env.App.start_error = OSError(errno.EADDRINUSE, f"error while attempting to bind on address "
                                                     f"('127.0.0.1', {port}): address already in use")
    assert m.main(["--port", str(port), "--autostart"]) == 1
    assert env.errors == [("Architect", m.MSG_OTHER_ARCHITECT)]
    assert "another Windows account" in m.MSG_OTHER_ARCHITECT and "Quit Architect" in m.MSG_OTHER_ARCHITECT
    assert "port" not in m.MSG_OTHER_ARCHITECT


def test_architect_answers_tells_an_architect_from_anything_else(ping_server, monkeypatch):
    monkeypatch.setattr(m, "PROBE_TIMEOUT", 0.3)
    assert asyncio.run(m._architect_answers(ping_server(b'{"app": "architect", "version": "9.9.9"}'))) is True
    assert asyncio.run(m._architect_answers(ping_server(b'{"app": "something else"}'))) is False
    assert asyncio.run(m._architect_answers(ping_server(b"[1, 2]"))) is False
    assert asyncio.run(m._architect_answers(ping_server(b"<html>hello</html>"))) is False
    assert asyncio.run(m._architect_answers(_free_port())) is False  # nothing listens
    with socket.socket() as silent:
        silent.bind(("127.0.0.1", 0))
        silent.listen(1)
        started = time.monotonic()
        assert asyncio.run(m._architect_answers(silent.getsockname()[1])) is False
        assert time.monotonic() - started < 3


def _bind_error(code: int, text: str) -> OSError:
    # What asyncio raises when the gateway can't listen: OSError(errno, "error while attempting to bind ...").
    return OSError(code, f"error while attempting to bind on address ('127.0.0.1', 8686): {text}")


def test_start_failure_message_only_blames_the_port_when_it_is_the_port(tmp_path, monkeypatch):
    log_path = tmp_path / "architect.log"
    probed: list[int] = []

    async def nobody(port):
        probed.append(port)
        return False

    monkeypatch.setattr(m, "_architect_answers", nobody)

    def text(exc: OSError) -> str:
        return asyncio.run(m.start_failure_message(exc, 8686, log_path))

    busy = m.MSG_PORT_BUSY.format(port=8686, log=log_path)
    assert text(_bind_error(errno.EADDRINUSE, "address already in use")) == busy
    assert text(_bind_error(10048, "only one usage of each socket address is normally permitted")) == busy  # Windows
    windows = OSError(errno.EADDRINUSE, "in use")
    windows.winerror = 10048  # type: ignore[attr-defined]
    assert text(windows) == busy
    assert probed == [8686, 8686, 8686]
    # Windows refused the port (it reserves ranges for Hyper-V and WSL): another program isn't the cause.
    refused = m.MSG_PORT_REFUSED.format(port=8686, log=log_path)
    assert text(_bind_error(errno.EACCES, "an attempt was made to access a socket in a way forbidden")) == refused
    assert text(_bind_error(10013, "forbidden by its access permissions")) == refused
    assert "another program" not in refused and "--port" not in refused and str(log_path) in refused
    # Anything else is reported as what it is, with the file it is about.
    denied = text(PermissionError(errno.EACCES, "Permission denied", str(tmp_path / "devices.json")))
    assert denied == m.MSG_START_FAILED.format(reason=f"Permission denied: {tmp_path / 'devices.json'}", log=log_path)
    full = text(OSError(errno.ENOSPC, "No space left on device"))
    assert full.startswith("Architect couldn't start.\n\nNo space left on device\n\n") and "port" not in full
    assert text(OSError("odd")).startswith("Architect couldn't start.\n\nodd\n\n")
    assert probed == [8686, 8686, 8686]  # only a port that is in use is asked who holds it


def test_another_start_failure_is_not_blamed_on_the_port(start_env):
    env = start_env
    env.fake_app()
    env.App.start_error = OSError(errno.ENOSPC, "No space left on device")
    assert m.main([]) == 1
    (_, text), = env.errors
    assert text == m.MSG_START_FAILED.format(reason="No space left on device", log=env.paths.logs_dir / "architect.log")
    assert env.opened == []


def test_an_unexpected_error_at_start_is_reported_in_plain_words(start_env):
    env = start_env
    env.fake_app()
    env.App.start_error = RuntimeError("boom")
    assert m.main([]) == 1
    assert env.errors == [("Architect", m.MSG_CRASHED.format(log=env.paths.logs_dir / "architect.log"))]
    text = env.log_text()
    assert "RuntimeError: boom" in text and "Event loop is closed" not in text
    assert env.trays[0].stopped.is_set() and env.opened == []


@pytest.mark.parametrize("argv, settings, opens", [
    ([], {}, True),  # started by the owner: the chat window opens
    ([], {"openChatOnStartup": False}, True),  # that setting is only about sign-in
    (["--no-window"], {}, False),
    (["--autostart"], {}, True),  # at sign-in the window opens by default: ready to type
    (["--autostart"], {"openChatOnStartup": True, "openAs": "browser"}, True),
    (["--autostart"], {"openChatOnStartup": False}, False),
    (["--autostart", "--no-window"], {}, False),
])
def test_the_chat_window_opens_at_start_when_it_should(start_env, argv, settings, opens):
    env = start_env
    env.fake_app()
    env.settings(**settings)
    env.Tray.script = _quit_when_ready(env)
    assert m.main(argv) == 0
    as_app = settings.get("openAs", "app") == "app"
    assert env.opened == ([("http://127.0.0.1:8686/", as_app)] if opens else [])
    (app,) = env.apps
    assert app.started and app.stopped and app.tray is env.trays[0] and not app.headless
    assert env.instances == [m._instance_name(env.paths, custom_home=True)] and env.errors == []


def test_the_app_thread_is_started_and_the_tray_runs_on_the_main_thread(start_env):
    env = start_env
    env.fake_app()
    seen: dict = {}

    def script(tray):
        app = env.app_ready()
        seen["loop_thread"] = env.runners[0].thread.name
        seen["app_alive"] = env.runners[0].thread.is_alive() and app.started and not app.stopped
        tray.callbacks.on_quit()

    main_thread = threading.current_thread()
    run = env.Tray.run

    def tray_run(self):
        seen["tray_thread"] = threading.current_thread()
        run(self)

    env.Tray.run = tray_run
    env.Tray.script = script
    assert m.main(["--no-window"]) == 0
    assert seen == {"loop_thread": "architect-loop", "app_alive": True, "tray_thread": main_thread}
    assert not env.runners[0].thread.is_alive()


@pytest.mark.parametrize("argv, opens", [([], True), (["--autostart"], False), (["--headless"], False)])
def test_a_second_architect_opens_the_running_one_and_exits(start_env, argv, opens):
    env = start_env
    env.fake_app()
    env.first = False  # an Architect is already running
    env.paths.ensure()
    env.paths.config.write_text(json.dumps({"port": 9001, "settings": {"openAs": "browser"}}), encoding="utf-8")
    assert m.main(argv) == 0
    assert env.opened == ([("http://127.0.0.1:9001/", False)] if opens else [])
    assert env.trays == [] and env.runners == [] and env.apps == [] and env.errors == []
    assert env.quit_listeners == []  # the running one listens, not this one
    assert "another Architect is already running" in env.log_text()


def test_every_tray_menu_action_reaches_the_app(start_env):
    env = start_env
    env.fake_app()
    env.settings(openAs="browser")

    def script(tray):
        app = env.app_ready()
        cb = tray.callbacks
        cb.on_select_model("user/model:Q4_K_M")
        cb.on_unload()
        cb.on_toggle_start_at_login(False)
        cb.on_toggle_start_at_login(1)
        assert _wait_until(lambda: len(app.calls) == 4)
        cb.on_open()
        assert _wait_until(lambda: len(env.opened) == 1)
        cb.on_settings()
        assert _wait_until(lambda: len(env.opened) == 2)
        cb.on_classic()
        assert _wait_until(lambda: len(env.opened) == 3)
        cb.on_pair()
        assert _wait_until(lambda: len(env.opened) == 4)
        assert not app.stopped and not tray.stopped.is_set()
        cb.on_quit()

    env.Tray.script = script
    assert m.main(["--no-window"]) == 0
    (app,) = env.apps
    # On the app's event loop, never on the tray's thread.
    assert app.calls == [("select_model", "user/model:Q4_K_M", "architect-loop"), ("unload_model", "architect-loop"),
                         ("update_settings", {"startAtLogin": False}, "architect-loop"),
                         ("update_settings", {"startAtLogin": True}, "architect-loop")]
    assert env.opened == [("http://127.0.0.1:8686/", False), ("http://127.0.0.1:8686/#/settings/general", False),
                          ("http://127.0.0.1:8687/", False), ("http://127.0.0.1:8686/#/settings/iphone", False)]
    assert app.stopped


def test_quit_chosen_while_architect_is_still_starting_stops_it_as_soon_as_it_has(start_env):
    env = start_env
    env.fake_app()
    env.App.gate = threading.Event()  # the app can't be created yet

    def script(tray):
        assert _wait_until(lambda: env.runners and env.runners[0].thread is not None)
        assert env.runners[0].app is None
        tray.callbacks.on_quit()
        time.sleep(0.2)  # main() is past tray.run() and waits for the app thread
        env.App.gate.set()

    env.Tray.script = script
    started = time.monotonic()
    assert m.main([]) == 0
    assert time.monotonic() - started < 10  # not the 20 seconds main() is prepared to wait
    (app,) = env.apps
    assert app.started and app.stopped  # shut down properly, not left running until the process ends
    assert env.opened == [] and env.errors == []  # and no chat window for an Architect that is quitting


def test_tray_actions_after_the_app_has_stopped_do_nothing(start_env):
    env = start_env
    env.fake_app()
    env.Tray.script = _quit_when_ready(env)
    assert m.main(["--no-window"]) == 0
    (app,), (tray,) = env.apps, env.trays
    assert app.loop.is_closed()
    calls = list(app.calls)
    for action in (tray.callbacks.on_unload, lambda: tray.callbacks.on_select_model("x"),
                   lambda: tray.callbacks.on_toggle_start_at_login(True), tray.callbacks.on_quit):
        action()  # pystray may still deliver a click made while Architect was quitting: never an error
    assert app.calls == calls


def test_a_quit_request_stops_architect_like_quit_does(start_env):
    """Architect.exe --quit (Setup runs it before replacing files) reaches the running Architect."""
    env = start_env
    env.fake_app()

    def script(tray):
        env.app_ready()
        (name, ask), = env.quit_listeners
        assert name == m._instance_name(env.paths, custom_home=True)
        ask()  # winsys calls this on its own thread when the request arrives

    env.Tray.script = script
    assert m.main(["--no-window"]) == 0
    assert env.apps[0].stopped and env.errors == []


@pytest.mark.parametrize("gone, code", [(True, 0), (False, 1)])
def test_quit_flag_asks_the_running_architect_and_starts_nothing(start_env, gone, code):
    env = start_env
    env.fake_app()
    env.quit_result = gone
    assert m.main(["--quit"]) == code
    assert env.quit_requests == [m._instance_name(env.paths, custom_home=True)]
    assert env.instances == [] and env.trays == [] and env.apps == [] and env.opened == [] and env.errors == []
    assert not env.home.exists()  # it doesn't even create the data folder or touch the log


@pytest.mark.parametrize("from_argv", [False, True])
def test_extract_flag_reads_one_file_and_starts_nothing_else(start_env, monkeypatch, tmp_path, from_argv):
    """``Architect.exe --extract <source> <kind> <result>``: the child that reads a project file.
    No data folder, no log, no single-instance check, no tray, no window."""
    env = start_env
    env.fake_app()
    source = tmp_path / "notes.md"
    source.write_text("# Notes\n\nThe roof needs wool.", encoding="utf-8")
    result = tmp_path / "result.json"
    args = ["--extract", str(source), "text", str(result)]
    if from_argv:
        monkeypatch.setattr(sys, "argv", ["Architect.exe", *args])
    assert m.main(None if from_argv else args) == 0
    data = json.loads(result.read_text(encoding="utf-8"))
    assert data["status"] == "ready" and data["text"] == "# Notes\n\nThe roof needs wool."
    assert env.instances == [] and env.trays == [] and env.apps == [] and env.opened == [] and env.errors == []
    assert not env.home.exists()
    assert m.main(["--extract", "only-a-source"]) == 2


def test_headless_runs_without_a_tray_until_asked_to_quit(start_env):
    env = start_env
    env.fake_app()

    def ask_to_quit():
        env.app_ready()
        (name, ask), = env.quit_listeners  # Architect.exe --quit works without a tray icon too
        assert name == m._instance_name(env.paths, custom_home=True)
        ask()

    env.in_background(ask_to_quit)
    assert m.main(["--headless"]) == 0
    (app,) = env.apps
    assert app.headless and app.tray is None and app.started and app.stopped
    assert env.trays == [] and env.opened == [] and env.errors == []


def test_headless_start_failure_is_reported(start_env):
    env = start_env
    env.fake_app()
    env.App.start_error = _bind_error(errno.EADDRINUSE, "address already in use")
    assert m.main(["--headless", "--port", str(_free_port())]) == 1
    (_, text), = env.errors
    assert text.startswith("Architect couldn't start because another program on this PC is already using")


def test_without_a_tray_architect_runs_until_the_app_quits(start_env, monkeypatch):
    env = start_env
    env.fake_app()
    monkeypatch.setattr(m, "_make_tray", lambda runner_ref: None)  # e.g. no desktop session

    def ask_to_quit():
        env.app_ready()
        time.sleep(0.1)
        env.runners[0].quit()

    env.in_background(ask_to_quit)
    assert m.main([]) == 0
    assert env.apps[0].stopped and env.opened == [("http://127.0.0.1:8686/", True)]


def test_data_folder_that_cannot_be_created_is_reported(start_env, monkeypatch):
    env = start_env
    env.home.parent.joinpath("home").write_text("a file where the folder should be", encoding="utf-8")
    assert m.main([]) == 1
    (_, text), = env.errors
    assert text.startswith(f"Architect can't create its data folder:\n{env.paths.data_dir}")
    assert env.instances == [] and env.trays == []


# ---------------------------------------------------------------------------
# Keeping the PC awake
# ---------------------------------------------------------------------------


def _awake_app(settings=None, remote=None, busy=None):
    app = types.SimpleNamespace(
        config=types.SimpleNamespace(get=lambda: {"settings": dict(settings or {})}),
        status=lambda: {"remote": dict(remote or {"mode": "off", "state": "off"})},
        chat_manager=types.SimpleNamespace())
    if busy is not None:
        app.chat_manager.busy = lambda: busy
    return app


def test_wants_awake_while_other_devices_can_reach_architect():
    on = {"mode": "tailscale", "state": "on", "url": "https://pc.tail1234.ts.net"}
    remote_on = {"remoteMode": "tailscale"}
    assert m.wants_awake(_awake_app(remote_on, on)) is True
    assert m.wants_awake(_awake_app({"remoteMode": "lan"}, {"mode": "lan", "state": "on"})) is True
    assert m.wants_awake(_awake_app({"remoteMode": "tailscale", "keepAwake": True}, on)) is True
    # Not when nobody could connect anyway...
    assert m.wants_awake(_awake_app({"remoteMode": "off"}, {"mode": "off", "state": "off"})) is False
    assert m.wants_awake(_awake_app({}, on)) is False
    for state in ("starting", "needs-install", "needs-login", "needs-https", "error", "off"):
        assert m.wants_awake(_awake_app(remote_on, {"mode": "tailscale", "state": state})) is False
    # ...the owner switched it off, or the PC runs on battery.
    assert m.wants_awake(_awake_app({"remoteMode": "tailscale", "keepAwake": False}, on)) is False
    assert m.wants_awake(_awake_app(remote_on, on), on_battery=True) is False


def test_wants_awake_while_a_reply_is_being_written():
    assert m.wants_awake(_awake_app(busy=True)) is True
    assert m.wants_awake(_awake_app(busy=True), on_battery=True) is True
    assert m.wants_awake(_awake_app({"keepAwake": False}, busy=True)) is True  # the setting is about remote access
    assert m.wants_awake(_awake_app(busy=False)) is False
    assert m.wants_awake(_awake_app()) is False  # a chat manager that can't tell


def test_architect_keeps_the_pc_awake_while_remote_access_is_on_and_lets_go_on_quit(start_env, monkeypatch):
    env = start_env
    env.fake_app()
    env.settings(remoteMode="tailscale")
    env.App.remote = {"mode": "tailscale", "state": "starting"}
    battery = [False]
    monkeypatch.setattr(winsys, "on_battery", lambda: battery[0])

    def script(tray):
        env.app_ready()
        assert _wait_until(lambda: _FakeKeepAwake.made and _FakeKeepAwake.made[0].states)
        awake = _FakeKeepAwake.made[0]
        assert awake.states[-1] is False  # remote access isn't up yet
        env.App.remote = {"mode": "tailscale", "state": "on"}
        assert _wait_until(lambda: awake.states[-1] is True)
        battery[0] = True  # unplugged: Windows may sleep again
        assert _wait_until(lambda: awake.states[-1] is False)
        battery[0] = False
        assert _wait_until(lambda: awake.states[-1] is True)
        assert not awake.closed
        tray.callbacks.on_quit()

    env.Tray.script = script
    assert m.main(["--no-window"]) == 0
    (awake,) = _FakeKeepAwake.made
    assert awake.closed and awake.reason == m.KEEP_AWAKE_REASON


# ---------------------------------------------------------------------------
# Architect.exe's entry point (packaging/launcher.py)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def launcher():
    spec = importlib.util.spec_from_file_location("architect_launcher_under_test", ROOT / "packaging" / "launcher.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_launcher_never_lets_an_exception_reach_pyinstallers_crash_window(launcher, start_env, monkeypatch):
    env = start_env

    def crash(argv=None):
        raise RuntimeError("Event loop is closed")

    monkeypatch.setattr(m, "main", crash)
    assert launcher.run([]) == 1
    log_path = env.paths.logs_dir / "architect.log"
    assert env.errors == [("Architect", f"Architect stopped because of an unexpected error. Details are in the log:\n{log_path}")]
    assert launcher.MSG_CRASHED == m.MSG_CRASHED
    assert "RuntimeError: Event loop is closed" in env.log_text()  # also when Architect hadn't set its log up yet
    assert env.quiet  # and Windows' own error boxes are off from the very start
    # Leaving on purpose is not a crash: `--version`, a bad option.
    monkeypatch.setattr(m, "main", lambda argv=None: (_ for _ in ()).throw(SystemExit(2)))
    with pytest.raises(SystemExit):
        launcher.run(["--no-such-option"])
    assert len(env.errors) == 1
    monkeypatch.setattr(m, "main", lambda argv=None: 0)
    assert launcher.run(["--no-window"]) == 0


def test_uninstalling_and_installing_the_same_version_keeps_start_with_windows(launcher, start_env, monkeypatch):
    """The uninstaller removes the "start with Windows" registration and keeps the data folder.
    Architect registers it again on the first start after an install, which it tells by
    config.json's installedVersion: the uninstaller's Architect.exe --cleanup-remote clears it."""
    env = start_env
    registered: list[bool] = []
    monkeypatch.setattr(winsys, "is_frozen", lambda: True)
    monkeypatch.setattr(winsys, "app_command", lambda autostart=False: "Architect.exe --autostart")
    monkeypatch.setattr(winsys, "set_start_at_login", lambda enabled, command: registered.append(enabled))
    monkeypatch.setattr(m.sys, "platform", "win32")
    monkeypatch.setattr(launcher, "cleanup_remote", lambda: 0)
    env.paths.ensure()

    m._first_launch_setup(env.paths)  # first start after installing
    assert registered == [True]
    m._first_launch_setup(env.paths)  # later starts leave the registration alone
    assert registered == [True]
    env.paths.config.write_text(json.dumps(dict(json.loads(env.paths.config.read_text(encoding="utf-8")),
                                                lastModelId="user/model:Q4")), encoding="utf-8")

    assert launcher.run(["--cleanup-remote"]) == 0  # uninstall (its [Registry] entry removes the Run value)
    kept = json.loads(env.paths.config.read_text(encoding="utf-8"))
    assert kept["installedVersion"] == "" and kept["lastModelId"] == "user/model:Q4"
    assert kept["settings"]["startAtLogin"] is True

    m._first_launch_setup(env.paths)  # the same version installed again
    assert registered == [True, True]
    assert json.loads(env.paths.config.read_text(encoding="utf-8"))["installedVersion"] == m.__version__


def test_forget_install_respects_the_setting_and_never_raises(launcher, tmp_path, monkeypatch):
    registered: list[bool] = []
    monkeypatch.setattr(winsys, "is_frozen", lambda: True)
    monkeypatch.setattr(winsys, "app_command", lambda autostart=False: "Architect.exe --autostart")
    monkeypatch.setattr(winsys, "set_start_at_login", lambda enabled, command: registered.append(enabled))
    monkeypatch.setattr(m.sys, "platform", "win32")
    p = Paths.at(tmp_path / "home")
    launcher.forget_install(p)  # no data folder at all: nothing is created
    assert not p.data_dir.exists()
    p.ensure()
    launcher.forget_install(p)
    assert not p.config.exists()
    # The owner had switched "Start with Windows" off: reinstalling keeps it off.
    p.config.write_text(json.dumps({"installedVersion": m.__version__, "settings": {"startAtLogin": False}}),
                        encoding="utf-8")
    launcher.forget_install(p)
    m._first_launch_setup(p)
    assert registered == [False]
    # A file another program holds open for a moment is waited for...
    p.config.write_text(json.dumps({"installedVersion": m.__version__}), encoding="utf-8")
    real, busy = Path.read_text, [2]

    def read_text(self, *a, **kw):
        if self == p.config and busy[0] > 0:
            busy[0] -= 1
            raise PermissionError(13, "The process cannot access the file")
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    launcher.forget_install(p)
    assert json.loads(p.config.read_text(encoding="utf-8"))["installedVersion"] == ""
    # ...and a damaged one is left exactly as it is.
    p.config.write_text("{not json", encoding="utf-8")
    launcher.forget_install(p)
    assert p.config.read_text(encoding="utf-8") == "{not json"
    assert [f.name for f in p.data_dir.iterdir() if f.name.startswith("config.json")] == ["config.json"]
    monkeypatch.setattr(Paths, "default", staticmethod(lambda: 1 / 0))
    launcher.forget_install()


def _iss(section: str) -> str:
    import re

    text = (ROOT / "packaging" / "installer.iss").read_text(encoding="utf-8")
    found = re.search(rf"^\[{section}\]\n(.*?)(?=^\[|\Z)", text, re.M | re.S)
    assert found, section
    return found.group(1)


def _iss_lines(section: str) -> list[str]:
    return [ln.strip() for ln in _iss(section).splitlines() if ln.strip() and not ln.lstrip().startswith(";")]


def test_setup_closes_a_running_architect_itself():
    """Architect starts with Windows and lives next to the clock: it is running whenever a newer
    Setup or the uninstaller is started. Neither may stop at Inno Setup's "Architect is currently
    running. Please close all instances of it now" box (AppMutex), which comes before anything
    in the script can act."""
    assert not any(ln.lower().startswith("appmutex") for ln in _iss_lines("Setup"))
    code = _iss("Code")
    # Setup looks for the very mutex a normally installed Architect holds...
    assert "ArchitectMutex = 'Local\\ArchitectLocalAI';" in code
    assert m._instance_name(Paths.standard()) == "ArchitectLocalAI"
    # ...and before it replaces files asks Architect to quit, then makes sure.
    prepare = code[code.index("function PrepareToInstall("):]
    assert "StopArchitect();" in prepare
    stop = code[code.index("procedure StopArchitect();"):code.index("function PrepareToInstall(")]
    ask, kill = stop.index("'--quit'"), stop.index("taskkill.exe")
    assert stop.index("if not ArchitectRunning() then") < ask < kill and "/IM Architect.exe /F" in stop
    assert m.parse_args(["--quit"]).quit is True and m.parse_args([]).quit is False
    # The uninstaller does the same, before it removes Architect's Tailscale share and its files.
    runs = _iss_lines("UninstallRun")
    order = [next(i for i, ln in enumerate(runs) if mark in ln)
             for mark in ('Parameters: "--quit"', "taskkill.exe", 'Parameters: "--cleanup-remote"')]
    assert order == sorted(order) == [0, 1, 2]
    for ln in runs:
        assert "runhidden" in ln and "waituntilterminated" in ln and "RunOnceId:" in ln
    assert "skipifdoesntexist" in runs[0] and r'Filename: "{app}\Architect.exe"' in runs[0]


@pytest.mark.skipif(sys.platform == "win32", reason="the helper inherits the output pipe the POSIX way")
async def test_wait_exit_returns_when_the_process_ends_not_when_its_pipe_closes():
    """Before Python 3.13, asyncio's proc.wait() also waits for every program that inherited the
    output pipe. A crashed llama-server must be noticed at once even if a model process lives on."""
    import asyncio
    import signal
    import time

    from architect import procutil

    child = ("import subprocess, sys, time; "
             "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)']); time.sleep(60)")
    proc = await asyncio.create_subprocess_exec(sys.executable, "-c", child, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    await asyncio.sleep(0.5)  # let it start its helper
    started = time.monotonic()
    proc.send_signal(signal.SIGKILL)
    assert await asyncio.wait_for(procutil.wait_exit(proc), 3) == -signal.SIGKILL
    assert time.monotonic() - started < 2


# ---------------------------------------------------------------------------
# Screen control: the display stays on during a run, and the tray can stop it
# ---------------------------------------------------------------------------


class _Screen:
    def __init__(self, locked: bool = False, broken: bool = False) -> None:
        self.is_locked, self.broken, self.stopped = locked, broken, []

    def locked(self) -> bool:
        if self.broken:
            raise RuntimeError("boom")
        return self.is_locked

    def stop(self, reason: str) -> None:
        if self.broken:
            raise RuntimeError("boom")
        self.stopped.append(reason)


def test_the_display_stays_on_only_while_screen_control_runs():
    assert m.wants_display(types.SimpleNamespace(screen=_Screen(locked=True))) is True
    assert m.wants_display(types.SimpleNamespace(screen=_Screen(locked=False))) is False
    assert m.wants_display(types.SimpleNamespace(screen=_Screen(broken=True))) is False
    assert m.wants_display(types.SimpleNamespace()) is False  # (an app from before screen control)


def test_keep_display_on_asks_windows_and_does_nothing_elsewhere(monkeypatch):
    calls: list[int] = []
    kernel32 = types.SimpleNamespace(SetThreadExecutionState=lambda flags: calls.append(flags) or 1)
    monkeypatch.setattr(m.sys, "platform", "linux")
    assert m.keep_display_on(True) is False and calls == []
    monkeypatch.setattr(m.sys, "platform", "win32")
    import ctypes

    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(kernel32=kernel32), raising=False)
    assert m.keep_display_on(True) is True and m.keep_display_on(False) is True
    assert calls == [m.ES_CONTINUOUS | m.ES_DISPLAY_REQUIRED | m.ES_SYSTEM_REQUIRED, m.ES_CONTINUOUS]


def test_stop_screen_control_from_the_tray(caplog):
    screen = _Screen(locked=True)
    m.stop_screen(types.SimpleNamespace(screen=screen))
    assert screen.stopped == ["tray"]
    m.stop_screen(types.SimpleNamespace(screen=_Screen(broken=True)))  # logged, never raised
    assert "stopping screen control from the tray failed" in caplog.text
    m.stop_screen(None)


def test_make_tray_wires_stop_screen_control(monkeypatch):
    from architect import tray as tray_mod

    made: dict = {}

    class FakeTray:
        def __init__(self, icon_path, callbacks, **kwargs):
            made.update(callbacks=callbacks)

    monkeypatch.setattr(tray_mod, "Tray", FakeTray)
    screen = _Screen(locked=True)
    runner = types.SimpleNamespace(app=types.SimpleNamespace(screen=screen))
    m._make_tray([runner])
    made["callbacks"].on_stop_screen()
    assert screen.stopped == ["tray"]


def test_the_built_app_bundles_screen_control():
    spec = (ROOT / "packaging" / "architect.spec").read_text(encoding="utf-8")
    hidden = spec.split("hiddenimports=[", 1)[1].split("]", 1)[0]
    assert '"architect.screen"' in hidden and '"architect.winscreen"' in hidden
