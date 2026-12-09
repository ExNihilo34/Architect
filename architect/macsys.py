"""macOS integration: the Mac side of what ``winsys`` does on Windows.

* Start at login: a LaunchAgent (``~/Library/LaunchAgents/<LABEL>.plist``).
* The chat window: a chromeless Chrome / Edge / Brave / Chromium app window, else the default
  browser (``open``).
* Asking a running Architect to quit: a ``<name>.quit`` file next to the single-instance lock
  file, which the running copy watches.
* Keeping the Mac awake: ``caffeinate -i -w <our pid>`` (idle sleep only, like Windows'
  "system required" request; a closed lid or Apple menu → Sleep still win).
* On battery: ``pmset -g batt``. Light menu bar: ``defaults read -g AppleInterfaceStyle``.
* Message boxes and Yes/No questions: ``osascript`` (text passed as arguments, never as code).

Everything imports on every system; the functions are only called on macOS (``IS_MAC``). Tests
pretend to be a Mac by passing ``home=`` / ``run=`` or by monkeypatching ``IS_MAC``.
"""

from __future__ import annotations

import logging
import os
import plistlib
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

IS_MAC = sys.platform == "darwin"

LABEL = "com.exnihilo34.architect"
QUIT_POLL_SECONDS = 0.5

# Chromium browsers that can open a page as an app window (no tabs, no address bar), best first.
APP_BROWSERS = (
    "Google Chrome.app/Contents/MacOS/Google Chrome",
    "Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "Brave Browser.app/Contents/MacOS/Brave Browser",
    "Chromium.app/Contents/MacOS/Chromium",
    "Vivaldi.app/Contents/MacOS/Vivaldi",
)

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def _run(args: Sequence[str], timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(args), capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL, check=False)


# ---------------------------------------------------------------------------
# Start at login (LaunchAgent)
# ---------------------------------------------------------------------------


def agent_path(home: Optional[Path] = None) -> Path:
    return (home or Path.home()) / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def agent_plist(command: str) -> bytes:
    """The LaunchAgent for ``command`` (a shell-quoted command line, see winsys.app_command)."""
    args = shlex.split(command)
    if not args:
        raise ValueError("start-at-login command must not be empty")
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": args,
        "RunAtLoad": True,
        "KeepAlive": False,
        "ProcessType": "Interactive",
        "LimitLoadToSessionType": "Aqua",  # only in a logged-in desktop session
    })


def set_start_at_login(enabled: bool, command: str, home: Optional[Path] = None) -> None:
    path = agent_path(home)
    if enabled:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".plist.tmp")
        tmp.write_bytes(agent_plist(command))
        os.replace(tmp, path)
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def agent_command(home: Optional[Path] = None) -> Optional[str]:
    """The command line the LaunchAgent starts, or None when there is no (readable) agent."""
    try:
        data = plistlib.loads(agent_path(home).read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None
    args = data.get("ProgramArguments") if isinstance(data, dict) else None
    if not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args):
        return None
    if data.get("Disabled") is True:
        return None
    return shlex.join(args)


def same_command(a: str, b: str) -> bool:
    try:
        pa, pb = shlex.split(a), shlex.split(b)
    except ValueError:
        return False
    if not pa or not pb:
        return False
    return os.path.normpath(pa[0]) == os.path.normpath(pb[0]) and pa[1:] == pb[1:]


def app_bundle(executable: str) -> Optional[str]:
    """``/Applications/Architect.app`` for ``.../Architect.app/Contents/MacOS/Architect``, else None."""
    p = Path(executable)
    for parent in p.parents:
        if parent.suffix == ".app":
            return str(parent)
    return None


# ---------------------------------------------------------------------------
# The chat window
# ---------------------------------------------------------------------------


def find_app_browser(roots: Optional[Sequence[Path]] = None) -> Optional[str]:
    roots = roots or (Path("/Applications"), Path.home() / "Applications")
    for rel in APP_BROWSERS:
        for root in roots:
            p = root / rel
            if p.is_file() and os.access(p, os.X_OK):
                return str(p)
    return None


def open_app_window(browser: str, url: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen([browser, f"--app={url}", "--new-window"], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                            start_new_session=True)


def open_default(url: str) -> bool:
    try:
        return _run(["open", url]).returncode == 0
    except (OSError, subprocess.SubprocessError):
        log.exception("could not open the default browser")
        return False


# ---------------------------------------------------------------------------
# Asking a running Architect to quit
# ---------------------------------------------------------------------------


def quit_file(lock_path: Path) -> Path:
    return lock_path.with_suffix(".quit")


def watch_quit_file(path: Path, callback: Callable[[], None],
                    poll: float = QUIT_POLL_SECONDS) -> threading.Thread:
    """Call ``callback`` once, on a thread of its own, when ``path`` appears (it is then removed)."""
    try:
        path.unlink()  # an old request from before this copy started doesn't count
    except OSError:
        pass

    def loop() -> None:
        while True:
            if path.exists():
                try:
                    path.unlink()
                except OSError:
                    pass
                log.info("asked to quit (architect --quit, or an update)")
                try:
                    callback()
                except Exception:  # noqa: BLE001
                    log.exception("could not act on a request to quit")
                return
            time.sleep(poll)

    t = threading.Thread(target=loop, name="architect-quit-request", daemon=True)
    t.start()
    return t


def lock_held(lock_path: Path) -> bool:
    """True while another process holds the single-instance lock on ``lock_path``."""
    import errno
    import fcntl

    try:
        fd = os.open(lock_path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        return e.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Keeping the Mac awake, power, appearance
# ---------------------------------------------------------------------------


class Caffeinate:
    """``caffeinate -i -w <pid>``: holds an idle-sleep assertion until stopped or until this
    process ends (``-w``), so a crash never leaves the Mac unable to sleep."""

    def __init__(self, *flags: str) -> None:
        self._flags = list(flags or ("-i",))
        self._proc: Optional[subprocess.Popen[bytes]] = None

    def start(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        try:
            self._proc = subprocess.Popen(["caffeinate", *self._flags, "-w", str(os.getpid())],
                                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL, close_fds=True)
        except OSError:
            log.warning("could not start caffeinate", exc_info=True)
            self._proc = None
            return False
        return True

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


def parse_on_battery(pmset_output: str) -> bool:
    first = (pmset_output or "").splitlines()[:1]
    return bool(first) and "'Battery Power'" in first[0]


def on_battery(run: Runner = _run) -> bool:
    try:
        return parse_on_battery(run(["pmset", "-g", "batt"]).stdout)
    except (OSError, subprocess.SubprocessError):
        return False


def menu_bar_is_light(run: Runner = _run) -> bool:
    """True in Light appearance (``AppleInterfaceStyle`` is missing), False in Dark."""
    try:
        out = run(["defaults", "read", "-g", "AppleInterfaceStyle"])
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode != 0 or "dark" not in (out.stdout or "").lower()


# ---------------------------------------------------------------------------
# Message boxes and questions (osascript; the text goes in as arguments, never as code)
# ---------------------------------------------------------------------------

_ALERT = ("on run argv", "display alert (item 1 of argv) message (item 2 of argv) as {kind}", "end run")
_QUESTION = (
    "on run argv",
    "set r to display dialog (item 2 of argv) with title (item 1 of argv) buttons {\"No\", \"Yes\"} "
    "default button \"No\" cancel button \"No\" with icon caution giving up after (item 3 of argv as integer)",
    "if gave up of r then return \"timeout\"",
    "return button returned of r",
    "end run",
)


def _osascript(lines: Sequence[str], args: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    cmd: list[str] = ["osascript"]
    for line in lines:
        cmd += ["-e", line]
    return _run(cmd + [str(a) for a in args], timeout=timeout)


def alert(title: str, message: str, critical: bool) -> bool:
    lines = tuple(s.format(kind="critical" if critical else "informational") for s in _ALERT)
    try:
        return _osascript(lines, [title, message], timeout=24 * 3600).returncode == 0
    except (OSError, subprocess.SubprocessError):
        log.exception("could not show a message box")
        return False


def ask_yes_no(title: str, message: str, timeout: float) -> bool:
    seconds = int(max(1.0, min(float(timeout), 24 * 3600.0)))
    try:
        out = _osascript(_QUESTION, [title, message, str(seconds)], timeout=seconds + 15)
    except (OSError, subprocess.SubprocessError):
        log.exception("could not show a question")
        return False
    answer = (out.stdout or "").strip()
    if answer == "timeout":
        log.info("A question on the Mac was not answered in time")
    return out.returncode == 0 and answer == "Yes"

