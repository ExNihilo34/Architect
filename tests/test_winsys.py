"""Tests for architect.winsys. Windows paths run against fake winreg/ctypes objects;
the non-Windows fallbacks run for real."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from pathlib import Path

import pytest

from architect import procutil, winsys
from architect.config import ENV_HOME
from architect.schema import UserError

ROOT = Path(__file__).resolve().parents[1]
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeKey:
    def __init__(self, reg: FakeWinreg, hive: int, path: str, access: int):
        self.reg, self.hive, self.path, self.access = reg, hive, path, access

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.reg.closed += 1
        return False


class FakeWinreg:
    HKEY_CURRENT_USER = 0x80000001
    HKEY_LOCAL_MACHINE = 0x80000002
    KEY_QUERY_VALUE = 0x0001
    KEY_SET_VALUE = 0x0002
    KEY_READ = 0x20019
    REG_SZ = 1
    REG_EXPAND_SZ = 2
    REG_BINARY = 3
    REG_DWORD = 4

    def __init__(self) -> None:
        self.keys: set[tuple[int, str]] = set()
        self.values: dict[tuple[int, str, str], tuple[object, int]] = {}
        self.calls: list[tuple] = []
        self.closed = 0
        self.fail_writes: OSError | None = None

    def _k(self, hive: int, path: str) -> tuple[int, str]:
        return hive, path.lower()

    def put(self, hive: int, path: str, name: str, value: object, kind: int) -> None:
        self.keys.add(self._k(hive, path))
        self.values[(*self._k(hive, path), name)] = (value, kind)

    def CreateKeyEx(self, hive, path, reserved=0, access=0x20006):
        self.calls.append(("CreateKeyEx", hive, path, reserved, access))
        if self.fail_writes:
            raise self.fail_writes
        self.keys.add(self._k(hive, path))
        return FakeKey(self, hive, path, access)

    def OpenKey(self, hive, path, reserved=0, access=0x20019):
        self.calls.append(("OpenKey", hive, path, reserved, access))
        if self._k(hive, path) not in self.keys:
            raise FileNotFoundError(2, "The system cannot find the file specified")
        return FakeKey(self, hive, path, access)

    def SetValueEx(self, key, name, reserved, kind, value):
        assert key.access & self.KEY_SET_VALUE, "key not opened for writing"
        self.calls.append(("SetValueEx", key.hive, key.path, name, reserved, kind, value))
        self.values[(*self._k(key.hive, key.path), name)] = (value, kind)

    def QueryValueEx(self, key, name):
        assert key.access & self.KEY_QUERY_VALUE, "key not opened for reading"
        try:
            return self.values[(*self._k(key.hive, key.path), name)]
        except KeyError:
            raise FileNotFoundError(2, "The system cannot find the file specified") from None

    def DeleteValue(self, key, name):
        assert key.access & self.KEY_SET_VALUE, "key not opened for writing"
        self.calls.append(("DeleteValue", key.hive, key.path, name))
        if self.fail_writes:
            raise self.fail_writes
        try:
            del self.values[(*self._k(key.hive, key.path), name)]
        except KeyError:
            raise FileNotFoundError(2, "The system cannot find the file specified") from None


class FakeKernel32:
    def __init__(self, handle: int = 0x1234, last_error: int = 0) -> None:
        self.handle = handle
        self.last_error = last_error
        self.created: list[tuple] = []
        self.closed: list[int] = []

    def CreateMutexW(self, attrs, initial_owner, name):
        self.created.append((attrs, initial_owner, name))
        return self.handle

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return 1


class FakeUser32:
    def __init__(self, fail: bool = False) -> None:
        self.boxes: list[tuple] = []
        self.fail = fail

    def MessageBoxW(self, hwnd, text, caption, flags):
        if self.fail:
            raise OSError("no desktop")
        self.boxes.append((hwnd, text, caption, flags))
        return 1


@pytest.fixture
def fake_reg(monkeypatch) -> FakeWinreg:
    reg = FakeWinreg()
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "winreg", reg)
    return reg


@pytest.fixture
def not_windows(monkeypatch):
    monkeypatch.setattr(winsys, "IS_WINDOWS", False)
    monkeypatch.setattr(winsys, "winreg", None)


@pytest.fixture
def fresh_instances(monkeypatch):
    held: dict = {}
    monkeypatch.setattr(winsys, "_INSTANCE", held)
    yield held
    for value in held.values():
        if isinstance(value, int) and not winsys.IS_WINDOWS and sys.platform != "win32":
            try:
                os.close(value)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Start at login
# ---------------------------------------------------------------------------

CMD = r'"C:\Users\Alex\AppData\Local\Programs\Architect\Architect.exe" --autostart'


def test_enable_writes_the_run_value(fake_reg):
    winsys.set_start_at_login(True, CMD)
    assert ("CreateKeyEx", FakeWinreg.HKEY_CURRENT_USER, RUN_KEY, 0, FakeWinreg.KEY_SET_VALUE) in fake_reg.calls
    assert ("SetValueEx", FakeWinreg.HKEY_CURRENT_USER, RUN_KEY, "Architect", 0, FakeWinreg.REG_SZ, CMD) in fake_reg.calls
    assert fake_reg.values[(FakeWinreg.HKEY_CURRENT_USER, RUN_KEY.lower(), "Architect")] == (CMD, FakeWinreg.REG_SZ)
    assert winsys.start_at_login_enabled() is True
    assert fake_reg.closed >= 2  # keys are closed again


def test_disable_deletes_the_run_value(fake_reg):
    winsys.set_start_at_login(True, CMD)
    winsys.set_start_at_login(False, "")
    assert ("DeleteValue", FakeWinreg.HKEY_CURRENT_USER, RUN_KEY, "Architect") in fake_reg.calls
    assert winsys.start_at_login_enabled() is False
    winsys.set_start_at_login(False, "")  # already off: no error


def test_disable_when_key_missing_is_fine(fake_reg):
    winsys.set_start_at_login(False, "")
    assert winsys.start_at_login_enabled() is False


def test_task_manager_disabled_switch_is_respected_and_cleared(fake_reg):
    hk = FakeWinreg.HKEY_CURRENT_USER
    fake_reg.put(hk, RUN_KEY, "Architect", CMD, FakeWinreg.REG_SZ)
    fake_reg.put(hk, APPROVED_KEY, "Architect", b"\x03" + b"\x00" * 11, FakeWinreg.REG_BINARY)
    assert winsys.start_at_login_enabled() is False
    winsys.set_start_at_login(True, CMD)
    assert ("DeleteValue", hk, APPROVED_KEY, "Architect") in fake_reg.calls
    assert winsys.start_at_login_enabled() is True


def test_task_manager_enabled_switch_is_left_alone(fake_reg):
    hk = FakeWinreg.HKEY_CURRENT_USER
    fake_reg.put(hk, APPROVED_KEY, "Architect", b"\x02" + b"\x00" * 11, FakeWinreg.REG_BINARY)
    winsys.set_start_at_login(True, CMD)
    assert not any(c[0] == "DeleteValue" for c in fake_reg.calls)
    assert winsys.start_at_login_enabled() is True


@pytest.mark.parametrize("value,kind", [(1, FakeWinreg.REG_DWORD), ("", FakeWinreg.REG_SZ),
                                        ("   ", FakeWinreg.REG_SZ), (b"x", FakeWinreg.REG_BINARY)])
def test_odd_run_values_count_as_off(fake_reg, value, kind):
    fake_reg.put(FakeWinreg.HKEY_CURRENT_USER, RUN_KEY, "Architect", value, kind)
    assert winsys.start_at_login_enabled() is False


def test_registry_errors_become_plain_english(fake_reg):
    fake_reg.fail_writes = PermissionError(5, "Access is denied")
    with pytest.raises(UserError) as ei:
        winsys.set_start_at_login(True, CMD)
    assert "start with Windows" in ei.value.message
    fake_reg.fail_writes = None
    fake_reg.put(FakeWinreg.HKEY_CURRENT_USER, RUN_KEY, "Architect", CMD, FakeWinreg.REG_SZ)
    fake_reg.fail_writes = PermissionError(5, "Access is denied")
    with pytest.raises(UserError):
        winsys.set_start_at_login(False, "")


@pytest.mark.parametrize("bad", ["", "   ", "a\nb", "a\rb", "a\x00b", None, 42])
def test_bad_commands_are_rejected_before_touching_the_registry(fake_reg, bad):
    with pytest.raises(ValueError):
        winsys.set_start_at_login(True, bad)
    assert not fake_reg.calls


PORTABLE = r'"C:\Users\Alex\Downloads\Architect-v1.0.0-portable\Architect.exe" --autostart'


def test_refresh_repoints_a_run_value_left_by_another_copy(fake_reg):
    # The portable zip ran once (and registered itself), then the same version was installed:
    # the Run value must follow the installed Architect.exe, or Architect won't start once the
    # Downloads folder is deleted while the setting still shows as on.
    hk = FakeWinreg.HKEY_CURRENT_USER
    fake_reg.put(hk, RUN_KEY, "Architect", PORTABLE, FakeWinreg.REG_SZ)
    assert winsys.refresh_start_at_login(CMD) is True
    assert fake_reg.values[(hk, RUN_KEY.lower(), "Architect")] == (CMD, FakeWinreg.REG_SZ)
    fake_reg.calls.clear()
    assert winsys.refresh_start_at_login(CMD.upper().replace('"', "")) is True  # same program: no write
    assert not any(c[0] == "SetValueEx" for c in fake_reg.calls)


def test_refresh_leaves_start_at_login_off(fake_reg):
    hk = FakeWinreg.HKEY_CURRENT_USER
    assert winsys.refresh_start_at_login(CMD) is False  # not registered
    fake_reg.put(hk, RUN_KEY, "Architect", PORTABLE, FakeWinreg.REG_SZ)
    fake_reg.put(hk, APPROVED_KEY, "Architect", b"\x03" + b"\x00" * 11, FakeWinreg.REG_BINARY)
    assert winsys.refresh_start_at_login(CMD) is False  # switched off in Task Manager: respected
    assert fake_reg.values[(hk, RUN_KEY.lower(), "Architect")] == (PORTABLE, FakeWinreg.REG_SZ)
    assert not any(c[0] in ("SetValueEx", "DeleteValue") for c in fake_reg.calls)


def test_refresh_survives_registry_errors(fake_reg):
    fake_reg.put(FakeWinreg.HKEY_CURRENT_USER, RUN_KEY, "Architect", PORTABLE, FakeWinreg.REG_SZ)
    fake_reg.fail_writes = PermissionError(5, "Access is denied")
    assert winsys.refresh_start_at_login(CMD) is True


def test_refresh_elsewhere_and_bad_commands(not_windows):
    assert winsys.refresh_start_at_login(CMD) is False
    with pytest.raises(ValueError):
        winsys.refresh_start_at_login("")


@pytest.mark.parametrize("a,b,same", [
    (CMD, CMD, True),
    (CMD, CMD.lower(), True),
    (CMD, r"C:\Users\Alex\AppData\Local\Programs\Architect\Architect.exe   --autostart", True),
    (CMD, r'"C:\Users\Alex\AppData\Local\Programs\Architect\.\Architect.exe" --autostart', True),
    (CMD, PORTABLE, False),
    (CMD, r'"C:\Users\Alex\AppData\Local\Programs\Architect\Architect.exe"', False),
    (CMD, '""', False),
])
def test_same_command(a, b, same):
    assert winsys.same_command(a, b) is same


def test_start_at_login_is_a_noop_elsewhere(not_windows):
    winsys.set_start_at_login(True, CMD)
    winsys.set_start_at_login(False, "")
    assert winsys.start_at_login_enabled() is False


# ---------------------------------------------------------------------------
# app_command / is_frozen
# ---------------------------------------------------------------------------


def test_app_command_frozen(monkeypatch):
    exe = r"C:\Users\Alex\AppData\Local\Programs\Architect\Architect.exe"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", exe)
    assert winsys.is_frozen() is True
    assert winsys.app_command() == f'"{exe}" --autostart'
    assert winsys.app_command(autostart=False) == f'"{exe}"'


def test_app_command_from_source_prefers_pythonw(monkeypatch, tmp_path):
    monkeypatch.delattr(sys, "frozen", raising=False)
    python = tmp_path / "Scripts" / "python.exe"
    python.parent.mkdir()
    python.write_text("")
    monkeypatch.setattr(sys, "executable", str(python))
    assert winsys.is_frozen() is False
    assert winsys.app_command() == f'"{python}" -m architect --autostart'
    (python.parent / "pythonw.exe").write_text("")
    assert winsys.app_command() == f'"{python.parent / "pythonw.exe"}" -m architect --autostart'
    assert winsys.app_command(False) == f'"{python.parent / "pythonw.exe"}" -m architect'


def test_quote_handles_awkward_paths():
    assert winsys._quote(r"C:\Program Files\Architect\Architect.exe") == r'"C:\Program Files\Architect\Architect.exe"'
    assert winsys._quote("C:\\odd dir\\") == subprocess.list2cmdline(["C:\\odd dir\\"])
    assert winsys._quote('a"b') == subprocess.list2cmdline(['a"b'])


# ---------------------------------------------------------------------------
# open_ui
# ---------------------------------------------------------------------------


class FakePopen:
    launched: list[tuple] = []
    fail: OSError | None = None

    def __init__(self, args, **kwargs):
        if FakePopen.fail:
            raise FakePopen.fail
        FakePopen.launched.append((args, kwargs))

    def poll(self):
        return None


@pytest.fixture
def browser(monkeypatch):
    opened: list[tuple] = []
    monkeypatch.setattr(winsys.webbrowser, "open", lambda url, new=0: opened.append((url, new)) or True)
    FakePopen.launched = []
    FakePopen.fail = None
    monkeypatch.setattr(winsys.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(winsys, "_CHILDREN", [])
    return opened


URL = "http://127.0.0.1:8686/"


def test_open_ui_uses_an_edge_app_window(monkeypatch, browser):
    edge = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "find_edge", lambda: edge)
    winsys.open_ui(URL + "#/settings")
    assert not browser
    (args, kwargs), = FakePopen.launched
    # The app window's address carries w=app (before the route), so the page knows what it is.
    assert args == [edge, f"--app={URL}?w=app#/settings", "--new-window"]
    assert not any(a.startswith("--user-data-dir") for a in args)  # default profile
    assert kwargs["creationflags"] & procutil.CREATE_NO_WINDOW
    # Edge may become the user's own browser process: it doesn't get Architect's error mode.
    assert kwargs["creationflags"] & procutil.CREATE_DEFAULT_ERROR_MODE == 0x04000000
    assert "startupinfo" not in kwargs  # SW_HIDE would hide Edge's window
    assert kwargs["stdin"] == subprocess.DEVNULL


def test_open_ui_falls_back_to_the_browser(monkeypatch, browser):
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "find_edge", lambda: None)
    winsys.open_ui(URL)
    assert browser == [(URL, 2)]


def test_open_ui_falls_back_when_edge_fails_to_start(monkeypatch, browser):
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "find_edge", lambda: r"C:\Edge\msedge.exe")
    FakePopen.fail = PermissionError(5, "Access is denied")
    winsys.open_ui(URL)
    assert browser == [(URL, 2)]


def test_open_ui_as_browser_never_starts_edge(monkeypatch, browser):
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "find_edge", lambda: pytest.fail("must not look for Edge"))
    winsys.open_ui(URL, as_app=False)
    assert browser == [(URL, 2)] and not FakePopen.launched


def test_open_ui_elsewhere_uses_the_default_browser(not_windows, browser):
    winsys.open_ui("https://pc.tail1234.ts.net/")
    assert browser == [("https://pc.tail1234.ts.net/", 2)] and not FakePopen.launched


def test_open_ui_survives_browser_errors(not_windows, monkeypatch):
    def boom(url, new=0):
        raise RuntimeError("no browser")

    monkeypatch.setattr(winsys.webbrowser, "open", boom)
    winsys.open_ui(URL)  # logged, not raised


@pytest.mark.parametrize("bad", ["", "file:///C:/Windows/win.ini", "javascript:alert(1)", "http://",
                                 "http://a b/", "--app=http://x", "http://x/\n--flag", "ftp://x/", None, 5,
                                 "http://" + "a" * 5000])
def test_open_ui_rejects_non_http_urls(browser, bad):
    with pytest.raises(ValueError):
        winsys.open_ui(bad)
    assert not browser and not FakePopen.launched


def test_edge_candidates_order():
    env = {"ProgramFiles(x86)": r"C:\Program Files (x86)", "ProgramFiles": r"C:\Program Files",
           "LOCALAPPDATA": r"C:\Users\Alex\AppData\Local"}
    assert winsys._edge_candidates(env) == [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Users\Alex\AppData\Local\Microsoft\Edge\Application\msedge.exe",
    ]
    assert winsys._edge_candidates({}) == []
    same = {"ProgramFiles(x86)": r"C:\PF", "ProgramFiles": r"c:\pf"}
    assert len(winsys._edge_candidates(same)) == 1


def test_find_edge_checks_folders_then_app_paths(monkeypatch, tmp_path, fake_reg):
    local = tmp_path / "local"
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "pf86"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "pf"))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    # The candidate paths are Windows-style; map them onto tmp_path for this Linux run.
    monkeypatch.setattr(winsys, "_edge_candidates",
                        lambda env: [str(Path(env[v]) / "msedge.exe") for v in ("ProgramFiles(x86)", "ProgramFiles",
                                                                                "LOCALAPPDATA")])
    assert winsys.find_edge() is None
    reg_edge = tmp_path / "registered" / "msedge.exe"
    reg_edge.parent.mkdir()
    reg_edge.write_text("")
    fake_reg.put(FakeWinreg.HKEY_LOCAL_MACHINE, winsys.APP_PATHS_KEY, "", f'"{reg_edge}"', FakeWinreg.REG_SZ)
    assert winsys.find_edge() == str(reg_edge)
    local.mkdir()
    (local / "msedge.exe").write_text("")
    assert winsys.find_edge() == str(local / "msedge.exe")


def test_find_edge_elsewhere_is_none(not_windows):
    assert winsys.find_edge() is None


# ---------------------------------------------------------------------------
# single_instance
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["", "a/b", "Local\\x", "..\\x", "a b", "x" * 201, None])
def test_single_instance_rejects_bad_names(fresh_instances, bad):
    with pytest.raises(ValueError):
        winsys.single_instance(bad)


def test_single_instance_windows_first(monkeypatch, fresh_instances):
    k32 = FakeKernel32(handle=0x1234, last_error=0)
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "_kernel32", k32)
    monkeypatch.setattr(winsys, "_get_last_error", lambda: k32.last_error)
    assert winsys.single_instance() is True
    assert k32.created == [(None, False, "Local\\ArchitectLocalAI")]
    assert fresh_instances["ArchitectLocalAI"] == 0x1234 and not k32.closed
    assert winsys.single_instance() is True  # already ours: no second mutex
    assert len(k32.created) == 1


def test_single_instance_windows_second(monkeypatch, fresh_instances):
    k32 = FakeKernel32(handle=0x99, last_error=winsys.ERROR_ALREADY_EXISTS)
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "_kernel32", k32)
    monkeypatch.setattr(winsys, "_get_last_error", lambda: k32.last_error)
    assert winsys.single_instance("ArchitectLocalAI-0123456789") is False
    assert k32.created[0][2] == "Local\\ArchitectLocalAI-0123456789"
    assert k32.closed == [0x99] and not fresh_instances


def test_single_instance_windows_failure_lets_architect_start(monkeypatch, fresh_instances):
    k32 = FakeKernel32(handle=0, last_error=5)
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "_kernel32", k32)
    monkeypatch.setattr(winsys, "_get_last_error", lambda: k32.last_error)
    assert winsys.single_instance() is True
    assert not fresh_instances


def _probe(home: Path, name: str) -> str:
    code = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {str(ROOT)!r})
        from architect import winsys
        print(winsys.single_instance({name!r}))
    """)
    env = dict(os.environ, **{ENV_HOME: str(home)})
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


@pytest.mark.skipif(sys.platform == "win32", reason="lock-file fallback is for Linux/macOS")
def test_single_instance_lock_file_for_real(monkeypatch, tmp_path, fresh_instances):
    monkeypatch.setattr(winsys, "IS_WINDOWS", False)
    home = tmp_path / "home"
    monkeypatch.setenv(ENV_HOME, str(home))
    assert winsys.single_instance("ArchitectTest") is True
    lock = home / "ArchitectTest.lock"
    assert lock.exists() and lock.read_text().strip() == str(os.getpid())
    assert winsys.single_instance("ArchitectTest") is True  # same process, already held
    assert _probe(home, "ArchitectTest") == "False"  # a second Architect
    assert _probe(home, "OtherName") == "True"
    os.close(fresh_instances.pop("ArchitectTest"))  # we exit...
    assert _probe(home, "ArchitectTest") == "True"  # ...and the next one may start


@pytest.mark.skipif(sys.platform == "win32", reason="lock-file fallback is for Linux/macOS")
def test_single_instance_lock_problems_fail_open(monkeypatch, tmp_path, fresh_instances):
    monkeypatch.setattr(winsys, "IS_WINDOWS", False)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    monkeypatch.setenv(ENV_HOME, str(blocker))  # data dir can't be created
    assert winsys.single_instance("ArchitectTest") is True


# ---------------------------------------------------------------------------
# show_error
# ---------------------------------------------------------------------------


def test_show_error_uses_a_message_box_on_windows(monkeypatch):
    u32 = FakeUser32()
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "_user32", u32)
    winsys.show_error("Architect", "Port 8686 is in use.\x00")
    (hwnd, text, caption, flags), = u32.boxes
    assert hwnd is None and text == "Port 8686 is in use." and caption == "Architect"
    assert flags & winsys.MB_ICONERROR


def test_show_error_falls_back_to_stderr(monkeypatch, capsys):
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "_user32", FakeUser32(fail=True))
    winsys.show_error("Architect", "Something broke")
    assert "Architect: Something broke" in capsys.readouterr().err


def test_show_error_elsewhere_prints(not_windows, capsys):
    winsys.show_error("Architect", "Something broke")
    assert capsys.readouterr().err == "Architect: Something broke\n"


def test_show_error_without_stderr(not_windows, monkeypatch):
    monkeypatch.setattr(sys, "stderr", None)  # pythonw.exe has no console
    winsys.show_error("Architect", "nobody sees this")


def test_show_info_uses_an_information_box_on_windows(monkeypatch):
    u32 = FakeUser32()
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "_user32", u32)
    winsys.show_info("Connect a device", "Enter this code:\n\nABCD-EFGH\x00")
    (hwnd, text, caption, flags), = u32.boxes
    assert hwnd is None and text == "Enter this code:\n\nABCD-EFGH" and caption == "Connect a device"
    assert flags & 0xF0 == winsys.MB_ICONINFORMATION  # MB_ICONMASK: the "i" icon, not the error one
    assert flags & winsys.MB_TOPMOST and flags & winsys.MB_SETFOREGROUND


def test_show_info_elsewhere_prints_but_never_logs(not_windows, capsys, caplog):
    caplog.set_level("DEBUG")
    winsys.show_info("Connect a device", "ABCD-EFGH")
    assert capsys.readouterr().err == "Connect a device: ABCD-EFGH\n"
    assert "ABCD-EFGH" not in caplog.text  # the log can be read by paired devices


def test_show_info_falls_back_to_stderr(monkeypatch, capsys):
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "_user32", FakeUser32(fail=True))
    winsys.show_info("Connect a device", "ABCD-EFGH")
    assert "Connect a device: ABCD-EFGH" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Asking a running Architect to quit, error boxes, keeping the PC awake
# ---------------------------------------------------------------------------


class FakeSystem:
    """The named mutexes and events of one Windows session, and its power requests: a
    stand-in for kernel32 that several "processes" (threads here) can share."""

    def __init__(self) -> None:
        self.mutexes: set[str] = set()
        self.events: dict[str, threading.Event] = {}
        self.handles: dict[int, object] = {}
        self.closed: list[int] = []
        self.error_modes: list[int] = []
        self.error_mode = 0
        self.power: list[tuple] = []
        self.reasons: list[tuple] = []
        self.power_create_result: int | None = None  # None: a fresh handle
        self.power_set_result = 1
        self.ac_line = 1
        self.power_status_ok = 1
        self._next = 0x100

    def _handle(self, obj: object) -> int:
        self._next += 4
        self.handles[self._next] = obj
        return self._next

    def CloseHandle(self, handle):
        self.closed.append(handle)
        self.handles.pop(handle, None)
        return 1

    def OpenMutexW(self, access, inherit, name):
        assert access == 0x00100000 and inherit is False
        return self._handle(("mutex", name)) if name in self.mutexes else None

    def CreateEventW(self, attrs, manual_reset, initial, name):
        assert attrs is None and manual_reset is True and initial is False
        return self._handle(self.events.setdefault(name, threading.Event()))

    def OpenEventW(self, access, inherit, name):
        assert access == 0x0002 and inherit is False
        return self._handle(self.events[name]) if name in self.events else None

    def SetEvent(self, handle):
        self.handles[handle].set()
        return 1

    def WaitForSingleObject(self, handle, milliseconds):
        assert milliseconds == 0xFFFFFFFF
        return 0 if self.handles[handle].wait(10) else 0x102

    def SetErrorMode(self, mode):
        self.error_modes.append(mode)
        previous, self.error_mode = self.error_mode, mode
        return previous

    def PowerCreateRequest(self, context):
        ctx = context._obj
        self.reasons.append((ctx.Version, ctx.Flags, ctx.Reason.SimpleReasonString))
        return self._handle("power") if self.power_create_result is None else self.power_create_result

    def PowerSetRequest(self, handle, kind):
        self.power.append(("set", handle, kind))
        return self.power_set_result

    def PowerClearRequest(self, handle, kind):
        self.power.append(("clear", handle, kind))
        return 1

    def GetSystemPowerStatus(self, status):
        status._obj.ACLineStatus = self.ac_line
        return self.power_status_ok


@pytest.fixture
def fake_system(monkeypatch, fresh_instances) -> FakeSystem:
    system = FakeSystem()
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "_kernel32", system)
    return system


def _wait_until(condition, seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > end:
            return False
        time.sleep(0.01)
    return True


def test_a_quit_request_reaches_the_running_architect_and_waits_until_it_has_gone(fake_system, fresh_instances):
    fake_system.mutexes.add("Local\\ArchitectLocalAI")  # the running Architect's single-instance mutex
    asked: list[str] = []

    def quit_architect():  # what "Quit Architect" does; the mutex goes when the process has ended
        asked.append(threading.current_thread().name)
        time.sleep(0.2)
        fake_system.mutexes.discard("Local\\ArchitectLocalAI")

    assert winsys.on_quit_request("ArchitectLocalAI", quit_architect) is True
    assert list(fake_system.events) == ["Local\\ArchitectLocalAI-quit"]
    assert "ArchitectLocalAI-quit" in fresh_instances  # the event stays open for the life of the process
    time.sleep(0.05)
    assert asked == [] and winsys.instance_running() is True
    started = time.monotonic()
    assert winsys.request_quit("ArchitectLocalAI", timeout=5) is True  # from another process: Architect.exe --quit
    assert asked == ["architect-quit-request"]  # on a thread of its own, never the caller's
    assert 0.15 < time.monotonic() - started < 3  # waited until it had gone, no longer
    assert winsys.instance_running() is False
    assert not fake_system.handles.keys() - {fresh_instances["ArchitectLocalAI-quit"]}  # no handle left open


def test_request_quit_gives_up_when_architect_does_not_go(fake_system):
    fake_system.mutexes.add("Local\\ArchitectLocalAI")
    asked = threading.Event()
    winsys.on_quit_request("ArchitectLocalAI", asked.set)
    started = time.monotonic()
    assert winsys.request_quit(timeout=0.3) is False
    assert asked.wait(5) and 0.25 < time.monotonic() - started < 3


def test_request_quit_without_a_running_architect_or_a_listening_one(fake_system):
    assert winsys.request_quit(timeout=5) is True  # nothing runs: nothing to wait for
    # Architect 1.0.0 holds the mutex but doesn't listen: it can't be asked, and that is said at once.
    fake_system.mutexes.add("Local\\ArchitectLocalAI")
    started = time.monotonic()
    assert winsys.request_quit(timeout=5) is False
    assert time.monotonic() - started < 1
    # Each Architect (data folder) has its own name.
    assert winsys.request_quit("ArchitectLocalAI-0123456789", timeout=5) is True


def test_a_failing_quit_callback_is_logged_not_raised(fake_system, caplog):
    winsys.on_quit_request("ArchitectLocalAI", lambda: 1 / 0)
    winsys.request_quit(timeout=0.1)
    assert _wait_until(lambda: "could not act on a request to quit" in caplog.text)


@pytest.mark.parametrize("bad", ["", "a/b", "Local\\x", None])
def test_quit_requests_reject_bad_names(fake_system, bad):
    for fn in (lambda: winsys.on_quit_request(bad, lambda: None), lambda: winsys.request_quit(bad),
               lambda: winsys.instance_running(bad)):
        with pytest.raises(ValueError):
            fn()
    assert not fake_system.events


def test_quit_requests_do_nothing_elsewhere(not_windows):
    assert winsys.on_quit_request("ArchitectLocalAI", lambda: pytest.fail("called")) is False
    assert winsys.instance_running() is False
    assert winsys.request_quit(timeout=5) is False


def test_quit_request_survives_api_errors(monkeypatch, fresh_instances):
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "_kernel32", object())  # every call raises AttributeError
    assert winsys.on_quit_request("ArchitectLocalAI", lambda: None) is False
    assert winsys.instance_running() is False
    assert winsys.request_quit(timeout=0.1) is True  # nothing can be seen running


@pytest.mark.skipif(sys.platform != "win32", reason="the real Windows API")
def test_quit_request_for_real_on_windows(fresh_instances):
    name = f"ArchitectTest-{uuid.uuid4().hex[:12]}"
    assert winsys.instance_running(name) is False
    assert winsys.request_quit(name, timeout=1) is True  # none running
    assert winsys.single_instance(name) is True
    assert winsys.instance_running(name) is True
    asked = threading.Event()
    assert winsys.on_quit_request(name, asked.set) is True
    # This process is the "running Architect" and doesn't end: the request arrives, the wait times out.
    assert winsys.request_quit(name, timeout=0.5) is False
    assert asked.wait(5)


def test_quiet_error_boxes_sets_the_error_mode_children_inherit(fake_system):
    winsys.quiet_error_boxes()
    assert fake_system.error_modes == [0x8003]  # FAILCRITICALERRORS | NOGPFAULTERRORBOX | NOOPENFILEERRORBOX


def test_quiet_error_boxes_keeps_flags_that_were_already_set(fake_system):
    fake_system.error_mode = 0x0004 | 0x0001
    winsys.quiet_error_boxes()
    assert fake_system.error_mode == 0x8007


def test_quiet_error_boxes_elsewhere_and_on_errors(not_windows, monkeypatch):
    winsys.quiet_error_boxes()  # nothing to call
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "_kernel32", object())
    winsys.quiet_error_boxes()  # logged, never raised


@pytest.mark.skipif(sys.platform != "win32", reason="the real Windows API")
def test_quiet_error_boxes_for_real_on_windows():
    before = winsys._kernel32.SetErrorMode(0)
    try:
        winsys.quiet_error_boxes()
        assert winsys._kernel32.SetErrorMode(0) & winsys.ERROR_MODE == winsys.ERROR_MODE
    finally:
        winsys._kernel32.SetErrorMode(before)


def test_keep_awake_holds_one_power_request_while_on(fake_system, caplog):
    caplog.set_level("INFO")
    awake = winsys.KeepAwake("Architect is answering")
    assert awake.active is False and not fake_system.power  # nothing is asked of Windows until needed
    assert awake.set(True) is True and awake.active is True
    (handle,) = [h for h, obj in fake_system.handles.items() if obj == "power"]
    assert fake_system.reasons == [(0, 0x1, "Architect is answering")]  # shown by `powercfg /requests`
    assert fake_system.power == [("set", handle, 1)]  # PowerRequestSystemRequired: the screen may turn off
    assert awake.set(True) is True and len(fake_system.power) == 1  # already on: nothing to do
    assert awake.set(False) is False and awake.active is False
    assert fake_system.power[-1] == ("clear", handle, 1)
    assert awake.set(False) is False and len(fake_system.power) == 2
    assert awake.set(True) is True
    assert len(fake_system.reasons) == 1 and fake_system.power[-1] == ("set", handle, 1)  # same request again
    awake.close()
    assert awake.active is False and fake_system.power[-1] == ("clear", handle, 1)
    assert handle in fake_system.closed and not fake_system.handles
    assert "keeping this PC awake" in caplog.text and "no longer keeping this PC awake" in caplog.text


@pytest.mark.parametrize("refusal", ["create-null", "create-invalid", "set"])
def test_keep_awake_copes_when_windows_refuses(fake_system, refusal, caplog):
    if refusal == "set":
        fake_system.power_set_result = 0
    else:
        fake_system.power_create_result = 0 if refusal == "create-null" else winsys._INVALID_HANDLE
    awake = winsys.KeepAwake()
    assert awake.set(True) is False and awake.active is False
    assert "refused to keep this PC awake" in caplog.text
    calls = len(fake_system.reasons) + len(fake_system.power)
    assert awake.set(True) is False  # asked every few seconds: not tried (or logged) again
    assert len(fake_system.reasons) + len(fake_system.power) == calls
    assert awake.set(False) is False
    awake.close()  # never raises


def test_keep_awake_survives_api_errors_and_does_nothing_elsewhere(monkeypatch, not_windows):
    awake = winsys.KeepAwake()
    assert awake.set(True) is False and awake.active is False
    awake.close()
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "_kernel32", object())
    assert awake.set(True) is False
    awake.close()


@pytest.mark.skipif(sys.platform != "win32", reason="the real Windows API")
def test_keep_awake_for_real_on_windows():
    awake = winsys.KeepAwake("Architect test")
    try:
        assert awake.set(True) is awake.active  # a server or VM may refuse: it must not raise
        assert awake.set(False) is False
    finally:
        awake.close()
    assert awake.active is False
    assert winsys.on_battery() in (True, False)


def test_on_battery(fake_system, monkeypatch):
    assert winsys.on_battery() is False  # plugged in
    fake_system.ac_line = 0
    assert winsys.on_battery() is True
    fake_system.ac_line = 255  # Windows doesn't know: treated as plugged in
    assert winsys.on_battery() is False
    fake_system.ac_line, fake_system.power_status_ok = 0, 0  # the call failed
    assert winsys.on_battery() is False
    monkeypatch.setattr(winsys, "_kernel32", object())
    assert winsys.on_battery() is False


def test_on_battery_elsewhere(not_windows):
    assert winsys.on_battery() is False


# ---------------------------------------------------------------------------
# Taskbar colour
# ---------------------------------------------------------------------------

PERSONALIZE = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"


@pytest.mark.parametrize("value, kind, light", [
    (1, FakeWinreg.REG_DWORD, True),
    (0, FakeWinreg.REG_DWORD, False),
    (2, FakeWinreg.REG_DWORD, False),
    ("1", FakeWinreg.REG_SZ, False),
    (b"\x01\x00\x00\x00", FakeWinreg.REG_BINARY, False),
    (True, FakeWinreg.REG_DWORD, False),
])
def test_taskbar_is_light_reads_system_uses_light_theme(fake_reg, value, kind, light):
    fake_reg.put(FakeWinreg.HKEY_CURRENT_USER, PERSONALIZE, "SystemUsesLightTheme", value, kind)
    assert winsys.taskbar_is_light() is light
    assert ("OpenKey", FakeWinreg.HKEY_CURRENT_USER, PERSONALIZE, 0, FakeWinreg.KEY_QUERY_VALUE) in fake_reg.calls


def test_taskbar_is_dark_when_the_value_or_key_is_missing(fake_reg):
    assert winsys.taskbar_is_light() is False  # no key (older Windows)
    fake_reg.put(FakeWinreg.HKEY_CURRENT_USER, PERSONALIZE, "AppsUseLightTheme", 1, FakeWinreg.REG_DWORD)
    assert winsys.taskbar_is_light() is False  # light apps, dark taskbar


def test_taskbar_is_dark_on_any_registry_error(fake_reg, monkeypatch):
    fake_reg.put(FakeWinreg.HKEY_CURRENT_USER, PERSONALIZE, "SystemUsesLightTheme", 1, FakeWinreg.REG_DWORD)
    assert winsys.taskbar_is_light() is True

    def broken(*a, **k):
        raise RuntimeError("registry is having a bad day")

    monkeypatch.setattr(fake_reg, "QueryValueEx", broken)
    assert winsys.taskbar_is_light() is False
    monkeypatch.setattr(fake_reg, "OpenKey", lambda *a, **k: (_ for _ in ()).throw(PermissionError(5, "denied")))
    assert winsys.taskbar_is_light() is False


def test_taskbar_is_dark_elsewhere(not_windows):
    assert winsys.taskbar_is_light() is False


# ---------------------------------------------------------------------------
# app_window_url
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url, want", [
    ("http://127.0.0.1:8686/", "http://127.0.0.1:8686/?w=app"),
    ("http://127.0.0.1:8686", "http://127.0.0.1:8686/?w=app"),
    ("http://127.0.0.1:8686/#/chat/abc", "http://127.0.0.1:8686/?w=app#/chat/abc"),
    ("http://127.0.0.1:8686/?x=1#/settings", "http://127.0.0.1:8686/?x=1&w=app#/settings"),
    ("http://127.0.0.1:8686/?w=other&x=1", "http://127.0.0.1:8686/?x=1&w=app"),
    ("http://127.0.0.1:8686/?w=app", "http://127.0.0.1:8686/?w=app"),
])
def test_app_window_url_marks_the_query_before_the_route(url, want):
    assert winsys.app_window_url(url) == want


def test_open_ui_in_the_browser_keeps_the_address_as_given(monkeypatch, browser):
    monkeypatch.setattr(winsys, "IS_WINDOWS", True)
    monkeypatch.setattr(winsys, "find_edge", lambda: None)
    winsys.open_ui(URL + "#/settings")
    assert browser == [(URL + "#/settings", 2)]


# ---------------------------------------------------------------------------
# ask_yes_no: the native question
# ---------------------------------------------------------------------------


class FakeUser32Box:
    def __init__(self, answer=winsys.IDYES, wait: threading.Event | None = None, fail: Exception | None = None):
        self.answer, self.wait, self.fail = answer, wait, fail
        self.calls: list[tuple] = []
        self.entered = threading.Event()

    def MessageBoxTimeoutW(self, hwnd, text, caption, flags, lang, ms):  # noqa: N802 - the Win32 name
        self.calls.append((hwnd, text, caption, flags, lang, ms))
        self.entered.set()
        if self.wait is not None:
            self.wait.wait(5)
        if self.fail is not None:
            raise self.fail
        return self.answer


@pytest.fixture
def box(monkeypatch):
    def make(**kwargs):
        fake = FakeUser32Box(**kwargs)
        monkeypatch.setattr(winsys, "IS_WINDOWS", True)
        monkeypatch.setattr(winsys, "_user32", fake)
        return fake
    return make


def test_ask_yes_no_is_true_only_for_yes(box):
    fake = box(answer=winsys.IDYES)
    assert winsys.ask_yes_no("Architect", "Allow this?") is True
    (hwnd, text, caption, flags, lang, ms), = fake.calls
    assert (hwnd, text, caption, lang, ms) == (None, "Allow this?", "Architect", 0, 60_000)
    # Yes/No, No is the default button, on top of everything.
    assert flags & winsys.MB_YESNO and flags & winsys.MB_DEFBUTTON2 and flags & winsys.MB_TOPMOST
    for answer in (7, 0, winsys.MB_TIMEDOUT):  # IDNO, a failed box, the time ran out
        box(answer=answer)
        assert winsys.ask_yes_no("Architect", "Allow this?") is False


def test_ask_yes_no_times_out_as_no_and_clamps_the_time(box):
    fake = box(answer=winsys.MB_TIMEDOUT)
    assert winsys.ask_yes_no("Architect", "Allow?", timeout=0.01) is False
    assert winsys.ask_yes_no("Architect", "Allow?", timeout=10**9) is False
    assert [c[5] for c in fake.calls] == [1000, 24 * 3600 * 1000]


def test_ask_yes_no_strips_nul_characters(box):
    fake = box()
    winsys.ask_yes_no("Archi\x00tect", "A\x00B")
    assert fake.calls[0][1:3] == ("AB", "Architect")


def test_ask_yes_no_errors_are_a_no(box, caplog):
    box(fail=OSError("no desktop"))
    assert winsys.ask_yes_no("Architect", "Allow?") is False
    assert not winsys.question_open()


def test_ask_yes_no_elsewhere_is_a_no(not_windows):
    assert winsys.ask_yes_no("Architect", "Allow?") is False
    assert not winsys.question_open()


def test_ask_yes_no_one_at_a_time(box):
    release = threading.Event()
    fake = box(wait=release)
    answers: list[bool] = []
    first = threading.Thread(target=lambda: answers.append(winsys.ask_yes_no("Architect", "First?")))
    first.start()
    assert fake.entered.wait(5)
    try:
        assert winsys.question_open()
        with pytest.raises(winsys.QuestionOpen) as info:
            winsys.ask_yes_no("Architect", "Second?")
        assert info.value.status == 409
        assert str(info.value) == winsys.MSG_QUESTION_OPEN
    finally:
        release.set()
        first.join(5)
    assert answers == [True]
    assert len(fake.calls) == 1  # the second question was never shown
    assert not winsys.question_open()
    assert winsys.ask_yes_no("Architect", "Third?") is True  # free again


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_message_box_timeout_has_its_prototype_on_windows():
    fn = winsys._user32.MessageBoxTimeoutW
    assert fn.restype is not None and len(fn.argtypes) == 6


# ---------------------------------------------------------------------------
# Architect's own window titles (rule 8 of screen control)
# ---------------------------------------------------------------------------


def test_the_title_format_matches_app_js():
    """app.js sets "{title} – Architect" or "Architect": the rule's constants must say the same."""
    source = (ROOT / "architect" / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    import re

    m = re.search(r"document\.title\s*=\s*title\s*\?\s*`\$\{title\}(.*?)`\s*:\s*'(.*?)'", source)
    assert m, "app.js no longer sets document.title the way winsys expects"
    assert m.group(1) == winsys.OWN_TITLE_SEPARATOR + winsys.OWN_TITLE
    assert m.group(2) == winsys.OWN_TITLE
    # And what the page sets is recognised.
    assert winsys.is_own_title("Chat about cats" + m.group(1))
    assert winsys.is_own_title(m.group(2))


@pytest.mark.parametrize("title", [
    "Architect", "architect", "  Architect  ", "Architect - Microsoft Edge", "Architect - Microsoft\u200bEdge",
    "Chat about cats \u2013 Architect", "Chat about cats \u2013 Architect - Microsoft Edge",
    "Chat about cats - Architect", "Chat about cats \u2014 Architect - Personal - Google Chrome",
    "Chat about cats \u2013 Architect | Firefox",
    "127.0.0.1:8686/#/settings - Microsoft Edge", "localhost:8687", "http://[::1]:8686/",
    "LOCALHOST:8686 and more", "DevTools - 127.0.0.1:8686/", "devtools",
])
def test_own_titles(title):
    assert winsys.is_own_title(title)


@pytest.mark.parametrize("title", [
    "", "Untitled - Notepad", "Architects of Delphi - Wikipedia", "Architect Database - Microsoft Edge",
    "localhost:86861", "127.0.0.1:9000", "Settings", "My Architect notes.txt - Notepad",
])
def test_not_own_titles(title):
    assert not winsys.is_own_title(title)


def test_own_titles_take_extra_ports():
    assert not winsys.is_own_title("127.0.0.1:9000")
    assert winsys.is_own_title("127.0.0.1:9000", ports=[9000])
    assert winsys.is_own_title("localhost:8686", ports=[9000])  # the fixed ones always count
    assert not winsys.is_own_title("127.0.0.1:9000", ports=[True, -1, 70000, "9000"])  # junk is ignored
    assert not winsys.is_own_title(None)  # type: ignore[arg-type]

