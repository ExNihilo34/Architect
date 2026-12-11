"""Architect updates itself from its GitHub releases.

How it works (the whole path, end to end):

1. **Check.** ``AppUpdater.check()`` asks GitHub for Architect's recent releases
   (``GET /repos/ExNihilo34/Architect/releases``) and picks the newest finished one
   (no drafts, no pre-releases) whose tag is a version like ``v2.2.0``. Anything
   older than or equal to the running version is ignored. The answer is cached
   with GitHub's ETag, so a check that finds nothing new doesn't count against
   GitHub's hourly limit for anonymous programs.
2. **Download.** ``download()`` fetches that release's ``SHA256SUMS.txt`` and the
   file that updates this kind of computer (``installer_name``): on Windows
   ``Architect-Setup-v<version>.exe``, on a Mac ``Architect-v<version>-macOS.zip``
   (the zipped Architect.app), into ``<data>/updates/`` (resuming after an
   interruption), then checks it three ways: its size is the size GitHub lists,
   its SHA-256 is the one in SHA256SUMS.txt, and, when GitHub lists a digest for
   the file (it computes one itself as files are uploaded), that one too. A file
   that fails any check is deleted and never used.
3. **Install.** ``install()`` checks the file once more, then:

   * **Windows:** starts Setup with ``/VERYSILENT``. Setup closes Architect itself
     (installer.iss, StopArchitect), replaces the program files, and starts Architect
     again (``/RELAUNCH=``). Chats, settings and models live in
     ``%LOCALAPPDATA%\\Architect`` and are never touched. If Setup fails, Inno Setup
     puts the old files back and installer.iss starts the old Architect again.
   * **Mac:** starts a small helper (``MAC_HELPER``, run by /bin/sh in a session of
     its own) and quits. The helper waits until Architect has quit, unpacks the zip
     next to Architect.app, moves the old app aside, puts the new one in its place
     (the old one goes back if that fails) and opens Architect again. Chats, settings
     and models live in ``~/Library/Application Support/Architect`` and are never
     touched. Its log (update-install.log) ends like Setup's, with "Log closed.".
4. **After.** The new Architect reads ``update.json`` at start: the update either
   arrived (``updatedFrom`` is kept, so Settings can offer to go back) or it
   didn't (the reason is shown). ``rollback()`` installs the version it came
   from the same way, and that version is then not installed automatically
   again (it is "skipped"), until a newer one comes out.

Only the installed Architect.exe on Windows and Architect.app on a Mac (where it can change
its own files: in Applications, not on the disk image) install updates (``install_problem``);
run from source or as the portable copy, Architect only says that a new version exists.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

import aiohttp

from architect import __version__
from architect.schema import UserError

log = logging.getLogger(__name__)

REPO = "ExNihilo34/Architect"
API_BASE = "https://api.github.com"
USER_AGENT = f"Architect/{__version__} (self-update)"
# Set to anything to switch the automatic checks off (the CI's end-to-end runs of a new build).
DISABLE_ENV = "ARCHITECT_NO_SELF_UPDATE"
GITHUB_TOKEN_ENV = "ARCHITECT_GITHUB_TOKEN"  # as for llama.cpp's releases (architect.engine): API calls only
STATE_FILE = "update.json"
DOWNLOAD_DIR = "updates"
INSTALL_LOG = "update-install.log"
SUMS_NAME = "SHA256SUMS.txt"
API_TIMEOUT = 30.0
DOWNLOAD_CHUNK = 256 * 1024
MAX_SUMS_BYTES = 64 * 1024
MAX_NOTES_CHARS = 20_000
MAX_INSTALLER_BYTES = 1024 ** 3  # a real installer is ~60 MB; refuse anything absurd
DOWNLOAD_RETRIES = 4
# An update Setup was started for but that hadn't arrived after this long is reported as failed
# (sooner when Setup's log says it has finished).
PENDING_GRACE_SECONDS = 15 * 60
# A version whose install didn't finish isn't installed automatically again for this long.
FAILED_PAUSE_SECONDS = 24 * 3600
# Hosts a release's files may come from (GitHub redirects downloads to its file hosts).
TRUSTED_HOSTS = ("github.com", "githubusercontent.com")

# Windows process creation flags for Setup: its own process, no console, not ended with Architect.
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

_VERSION_RE = re.compile(r"^v?(\d{1,4})\.(\d{1,4})\.(\d{1,4})$")
_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")

MSG_OFFLINE = "Architect couldn't reach GitHub to look for updates. It will try again later."
MSG_RATE_LIMIT = "GitHub asked Architect to wait before looking for updates again. It will try again later."
MSG_BAD_ANSWER = "GitHub sent an answer Architect couldn't read. It will try again later."
MSG_DAMAGED = ("The update download was damaged on the way (its checksum didn't match), so it was deleted "
               "and not installed. Architect will download it again.")
MSG_NO_INSTALLER = "This release has no Windows installer yet (its files may still be uploading)."
MSG_NO_SUMS = "This release has no checksum file, so Architect won't install it by itself."
MSG_SOURCE = ("This Architect runs from its source code, so it can't install updates itself. Update it with "
              "git pull, or install Architect with its installer.")
MSG_PORTABLE = ("This is the portable copy of Architect, which can't install updates itself. Download the new "
                "portable zip from GitHub, or install Architect with its installer to get updates automatically.")
MSG_BUSY = "An update is already being downloaded or installed."
MSG_NOTHING = "There's no update to install."
MSG_NO_PREVIOUS = "Architect doesn't know which version to go back to."
MSG_START_FAILED = "Architect couldn't start the installer: {reason}"
MSG_NOT_PUBLISHED = ("GitHub didn't show Architect's releases (the project on GitHub may be private), so "
                     "Architect can't look for updates by itself.")
MSG_NO_INSTALLER_MAC = "This release has no Mac version yet (its files may still be uploading)."
MSG_SOURCE_MAC = ("This Architect runs from its source code, so it can't install updates itself. Update it with "
                  "git pull, or install Architect.app from its disk image (.dmg).")
MSG_MAC_MOVE = ("Architect can't change its own files where it is now, so it can't update itself. Quit Architect, "
                "drag Architect.app into your Applications folder in Finder, and open it from there.")
MSG_MAC_ADMIN = ("Your Mac account can't change apps in the Applications folder (that takes an administrator "
                 "account), so Architect can't update itself. Download new versions from GitHub.")
# On a Mac, Architect quits by itself this long after starting the helper (time for its answer to
# reach the window that asked); on Windows, Setup closes it.
MAC_QUIT_DELAY = 1.0

ProgressFn = Callable[[int, int], None]


# ---------------------------------------------------------------------------
# Versions and releases
# ---------------------------------------------------------------------------


def parse_version(text: Any) -> Optional[tuple[int, int, int]]:
    """``"v2.1.0"`` or ``"2.1.0"`` → ``(2, 1, 0)``; None for anything else (``"Architect"``, ``"b123"``)."""
    if not isinstance(text, str):
        return None
    m = _VERSION_RE.match(text.strip())
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def version_text(v: tuple[int, int, int]) -> str:
    return ".".join(str(n) for n in v)


@dataclass
class Asset:
    name: str
    url: str
    size: int
    digest: str = ""  # "sha256:<hex>" when GitHub lists one


@dataclass
class Release:
    version: str  # "2.2.0"
    tag: str  # "v2.2.0"
    notes: str  # the release notes (Markdown), shortened to MAX_NOTES_CHARS
    url: str  # the release's page on GitHub
    published_at: str
    installer: Optional[Asset]
    sums: Optional[Asset]

    def to_json(self) -> dict[str, Any]:
        def a(x: Optional[Asset]) -> Optional[dict[str, Any]]:
            return None if x is None else {"name": x.name, "url": x.url, "size": x.size, "digest": x.digest}
        return {"version": self.version, "tag": self.tag, "notes": self.notes, "url": self.url,
                "publishedAt": self.published_at, "installer": a(self.installer), "sums": a(self.sums)}

    @classmethod
    def from_json(cls, d: Any) -> Optional[Release]:
        if not isinstance(d, dict) or parse_version(d.get("version")) is None:
            return None

        def a(x: Any) -> Optional[Asset]:
            if not isinstance(x, dict) or not isinstance(x.get("name"), str) or not isinstance(x.get("url"), str):
                return None
            size = x.get("size")
            return Asset(x["name"], x["url"], size if isinstance(size, int) and not isinstance(size, bool) else 0,
                         x.get("digest") if isinstance(x.get("digest"), str) else "")
        return cls(version=d["version"], tag=str(d.get("tag") or f"v{d['version']}"), notes=str(d.get("notes") or ""),
                   url=str(d.get("url") or ""), published_at=str(d.get("publishedAt") or ""),
                   installer=a(d.get("installer")), sums=a(d.get("sums")))


def installer_name(version: str, platform: str = "") -> str:
    """The release file that updates this kind of computer: Setup on Windows, the zipped
    Architect.app on a Mac (``platform`` as sys.platform; default: this computer's)."""
    if (platform or sys.platform) == "darwin":
        return f"Architect-v{version}-macOS.zip"
    return f"Architect-Setup-v{version}.exe"


def _asset(raw: Any) -> Optional[Asset]:
    if not isinstance(raw, dict):
        return None
    name, url, size = raw.get("name"), raw.get("browser_download_url"), raw.get("size")
    if not isinstance(name, str) or not isinstance(url, str):
        return None
    digest = raw.get("digest") if isinstance(raw.get("digest"), str) else ""
    return Asset(name, url, size if isinstance(size, int) and not isinstance(size, bool) and size > 0 else 0, digest)


def release_from_github(raw: Any, platform: str = "") -> Optional[Release]:
    """One entry of GitHub's releases list as a Release (its installer: the file for ``platform``);
    None for drafts, pre-releases and releases whose tag isn't a version (such as a stray release
    tagged "Architect")."""
    if not isinstance(raw, dict) or raw.get("draft") or raw.get("prerelease"):
        return None
    v = parse_version(raw.get("tag_name"))
    if v is None:
        return None
    version = version_text(v)
    assets = [a for a in (_asset(x) for x in raw.get("assets") or []) if a is not None]
    by_name = {a.name: a for a in assets}
    notes = raw.get("body") if isinstance(raw.get("body"), str) else ""
    if len(notes) > MAX_NOTES_CHARS:
        notes = notes[:MAX_NOTES_CHARS].rstrip() + "\n\n…"
    return Release(version=version, tag=str(raw.get("tag_name")), notes=notes,
                   url=raw.get("html_url") if isinstance(raw.get("html_url"), str) else "",
                   published_at=raw.get("published_at") if isinstance(raw.get("published_at"), str) else "",
                   installer=by_name.get(installer_name(version, platform)), sums=by_name.get(SUMS_NAME))


def releases_from_github(data: Any, platform: str = "") -> list[Release]:
    """Every usable release in GitHub's answer, newest version first."""
    if not isinstance(data, list):
        raise ValueError("not a list")
    out = [r for r in (release_from_github(x, platform) for x in data) if r is not None]
    out.sort(key=lambda r: parse_version(r.version) or (0, 0, 0), reverse=True)
    return out


def parse_sums(text: str) -> dict[str, str]:
    """SHA256SUMS.txt (``sha256sum`` output: ``<hex>  <name>`` or ``<hex> *<name>``) → name → hex."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or not _HEX64.match(parts[0]):
            continue
        name = parts[1].strip().lstrip("*")
        if name:
            out[name] = parts[0].lower()
    return out


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _host_ok(url: str, trusted: Optional[tuple[str, ...]]) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if trusted is None:  # tests: a local server
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(host == t or host.endswith("." + t) for t in trusted)


def _default_session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(trust_env=True)


def can_install_here(platform: str = "") -> bool:
    """This Architect can install its updates (see install_problem)."""
    return install_problem(platform) == ""


def install_problem(platform: str = "") -> str:
    """"" when this Architect can install its updates, else why not, in plain words.

    Windows: the installed Architect.exe can. Architect run from source can't, and neither can the
    portable copy (Setup would install a second Architect beside it): Inno Setup puts its
    uninstaller next to the programs it installs, the portable zip has none.
    Mac: Architect.app can, where it may replace its own files (mac_bundle_problem)."""
    plat = platform or sys.platform
    frozen = bool(getattr(sys, "frozen", False))
    if plat == "darwin":
        return mac_bundle_problem(sys.executable) if frozen else MSG_SOURCE_MAC
    if plat != "win32" or not frozen:
        return MSG_SOURCE
    try:
        installed = any(Path(sys.executable).parent.glob("unins*.exe"))
    except OSError:
        installed = False
    return "" if installed else MSG_PORTABLE


def is_portable() -> bool:
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False)) and not can_install_here()


def mac_bundle(executable: str) -> Optional[Path]:
    """``/Applications/Architect.app`` for ``.../Architect.app/Contents/MacOS/Architect``, else None."""
    for parent in Path(executable).parents:
        if parent.suffix == ".app":
            return parent
    return None


def mac_bundle_problem(executable: str) -> str:
    """"" when the Architect.app around ``executable`` can be replaced by its next version, else why
    not. It can't while it runs from the disk image (read-only), from where macOS runs a freshly
    downloaded app that wasn't moved yet (App Translocation: a read-only copy), or from a folder this
    account may not change (Applications, for an account that isn't an administrator)."""
    bundle = mac_bundle(executable)
    if bundle is None:
        return MSG_SOURCE_MAC
    translocated = "AppTranslocation" in bundle.parts
    if not translocated and os.access(bundle.parent, os.W_OK) and os.access(bundle, os.W_OK):
        return ""
    if not translocated and bundle.parent.as_posix() == "/Applications":
        return MSG_MAC_ADMIN
    return MSG_MAC_MOVE


def launch_installer(path: Path, log_path: Path, relaunch: str) -> None:
    """Start Setup on its own (it outlives Architect, which it closes). ``relaunch``: "window" (start
    Architect and open its window afterwards) or "tray" (start Architect quietly, next to the clock)."""
    args = [str(path), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-", "/NOCANCEL",
            f"/LOG={log_path}", f"/RELAUNCH={relaunch}"]
    kw: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                          "stderr": subprocess.DEVNULL, "close_fds": True, "cwd": str(path.parent)}
    if sys.platform != "win32":
        subprocess.Popen(args, start_new_session=True, **kw)  # (only reached in tests)
        return
    flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen(args, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **kw)
    except OSError:
        # Started inside a job that doesn't allow leaving it: start Setup inside it.
        subprocess.Popen(args, creationflags=flags, **kw)


# The Mac's update helper, run as ``/bin/sh -c MAC_HELPER architect-update <zip> <app> <pid>
# <relaunch> <log>`` in a session of its own (it outlives Architect). Every step is logged; the
# log ends with "Log closed." (as Setup's does), which tells the next Architect that it is over.
MAC_HELPER = r"""
zip="$1"; app="$2"; pid="$3"; relaunch="$4"; log="$5"
exec >>"$log" 2>&1
say() { printf '%s %s\n' "$(/bin/date '+%Y-%m-%d %H:%M:%S')" "$*"; }
start_app() {
  if [ "$relaunch" = "tray" ]; then /usr/bin/open "$app" --args --no-window; else /usr/bin/open "$app"; fi
}
fail() { say "$1"; start_app; echo "Log closed."; exit 1; }
say "Updating $app from $zip once Architect (process $pid) has quit."
n=0
while /bin/kill -0 "$pid" 2>/dev/null; do
  n=$((n + 1))
  if [ "$n" -ge 1200 ]; then say "Architect didn't quit within 2 minutes; nothing was changed."; echo "Log closed."; exit 1; fi
  /bin/sleep 0.1
done
work="$(/usr/bin/dirname "$app")/.Architect-update.$$"
/bin/rm -rf "$work"
/bin/mkdir "$work" || fail "Couldn't make a folder next to Architect.app; nothing was changed."
/usr/bin/ditto -x -k "$zip" "$work" || { /bin/rm -rf "$work"; fail "Couldn't unpack the update; nothing was changed."; }
new="$work/Architect.app"
if [ ! -x "$new/Contents/MacOS/Architect" ]; then
  /bin/rm -rf "$work"; fail "The update has no Architect.app in it; nothing was changed."
fi
/usr/bin/xattr -dr com.apple.quarantine "$new" 2>/dev/null
/bin/mv "$app" "$work/Architect-old.app" || { /bin/rm -rf "$work"; fail "macOS didn't let Architect move its old version aside (System Settings → Privacy & Security → App Management); nothing was changed."; }
if /bin/mv "$new" "$app"; then
  /bin/rm -rf "$work"
  say "The new Architect.app is in place."
  start_app
  echo "Log closed."
  exit 0
fi
/bin/mv "$work/Architect-old.app" "$app"
/bin/rm -rf "$work"
fail "Couldn't put the new Architect.app in place; the old one is back."
"""


def launch_mac_update(path: Path, log_path: Path, relaunch: str) -> None:
    """Start the Mac's update helper (MAC_HELPER) for the checked zip at ``path``. Architect must quit
    afterwards (AppUpdater does that): the helper waits for it."""
    bundle = mac_bundle(sys.executable)
    if bundle is None:
        raise OSError(2, "Architect.app wasn't found")
    args = ["/bin/sh", "-c", MAC_HELPER, "architect-update", str(path), str(bundle), str(os.getpid()),
            relaunch, str(log_path)]
    subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, cwd=str(path.parent), start_new_session=True)


# ---------------------------------------------------------------------------
# The updater
# ---------------------------------------------------------------------------


class AppUpdater:
    """Finds, downloads, checks and installs new versions of Architect. One per running Architect.

    ``on_change()`` is called (on the event loop) whenever ``status()`` changes. ``launcher``
    starts Setup on Windows, the update helper on a Mac (tests replace it). ``quit_app`` stops
    Architect: on a Mac it is called once the helper runs (on Windows, Setup closes Architect).
    ``platform`` (as sys.platform; default: this computer's) picks the release file and the way.
    """

    def __init__(self, data_dir: Path, logs_dir: Path, *, current: str = __version__, repo: str = REPO,
                 api_base: str = API_BASE, session_factory: Optional[Callable[[], aiohttp.ClientSession]] = None,
                 can_install: Optional[bool] = None, on_change: Callable[[], None] = lambda: None,
                 launcher: Optional[Callable[[Path, Path, str], None]] = None,
                 trusted_hosts: Optional[tuple[str, ...]] = TRUSTED_HOSTS, platform: str = "",
                 quit_app: Optional[Callable[[], None]] = None):
        self.data_dir = Path(data_dir)
        self.logs_dir = Path(logs_dir)
        self.state_path = self.data_dir / STATE_FILE
        self.dir = self.data_dir / DOWNLOAD_DIR
        self.current = current
        self.repo = repo
        self.api_base = api_base.rstrip("/")
        self.platform = platform or sys.platform
        self.can_install = can_install_here(self.platform) if can_install is None else can_install
        self.trusted_hosts = trusted_hosts
        self.retry_delay = 2.0
        self._session_factory = session_factory or _default_session
        self._on_change = on_change
        self._launcher = launcher or (launch_mac_update if self.platform == "darwin" else launch_installer)
        self._quit_app = quit_app
        self._lock = asyncio.Lock()  # one download or install at a time
        self._check_lock = asyncio.Lock()
        self._state: dict[str, Any] = self._load()
        # What's going on right now (not saved): "" | "checking" | "downloading" | "installing"
        self._activity = ""
        self._progress = (0, 0)
        self._message = ""  # the last problem, in plain English ("" = none)

    # -- saved state ------------------------------------------------------

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return data if isinstance(data, dict) else {}

    def _save(self) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state, indent=1), encoding="utf-8")
            os.replace(tmp, self.state_path)
        except OSError:
            log.warning("could not save the update state", exc_info=True)

    def _changed(self) -> None:
        try:
            self._on_change()
        except Exception:  # noqa: BLE001
            log.exception("update status listener failed")

    @property
    def latest(self) -> Optional[Release]:
        """The newest release found by the last check that is newer than this Architect (or None)."""
        rel = Release.from_json(self._state.get("latest"))
        if rel is None or not self._newer(rel.version):
            return None
        return rel

    def _newer(self, version: str) -> bool:
        a, b = parse_version(version), parse_version(self.current)
        return a is not None and b is not None and a > b

    @property
    def skipped(self) -> list[str]:
        s = self._state.get("skipped")
        return [x for x in s if isinstance(x, str)] if isinstance(s, list) else []

    @property
    def last_check(self) -> float:
        t = self._state.get("lastCheck")
        return float(t) if isinstance(t, (int, float)) and not isinstance(t, bool) else 0.0

    @property
    def pending(self) -> bool:
        """Setup was started for an update whose result isn't known yet."""
        return isinstance(self._state.get("pending"), dict)

    @property
    def installing(self) -> bool:
        """An update of Architect is being installed (Architect is about to restart), or was started
        and its result isn't known yet: llama.cpp's own automatic update waits."""
        return self._activity == "installing" or self.pending

    # -- start ------------------------------------------------------------

    def startup(self) -> None:
        """Called as Architect starts (and again while the answer isn't known): did an update Setup
        was started for arrive?"""
        pending = self._state.get("pending")
        if not isinstance(pending, dict):
            return
        to, frm = pending.get("to"), pending.get("from")
        kind = pending.get("kind") or "update"
        if to == self.current:
            log.info("Architect was %s from %s to %s", "taken back" if kind == "rollback" else "updated", frm, to)
            self._state["updatedFrom"] = frm if isinstance(frm, str) else ""
            self._state["updatedAt"] = time.time()
            self._state["updateKind"] = kind
            self._state.pop("lastError", None)
            self._clean_downloads(keep=None)
        else:
            at = pending.get("at")
            if (isinstance(at, (int, float)) and time.time() - at < PENDING_GRACE_SECONDS and frm == self.current
                    and not self._setup_finished(at)):
                # Setup may still be at work (this is the old Architect, started again too early): wait.
                return
            log.warning("the %s to %s didn't finish (running %s); see %s", kind, to, self.current,
                        self.logs_dir / INSTALL_LOG)
            self._state["failed"] = {"version": to, "at": time.time()}
            self._state["lastError"] = (f"The update to Architect {to} didn't finish, so Architect {self.current} is "
                                        f"still installed. Details are in Settings → Logs "
                                        f"({INSTALL_LOG}).")
        self._state.pop("pending", None)
        self._save()
        self._changed()

    def _setup_finished(self, since: float) -> bool:
        """Setup's log, written since ``since``, says that Setup has ended (Inno Setup's last line)."""
        log_path = self.logs_dir / INSTALL_LOG
        try:
            if log_path.stat().st_mtime < since - 5:
                return False
            with open(log_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 4096))
                return b"Log closed." in f.read()
        except OSError:
            return False

    def failed_recently(self, version: str, now: Optional[float] = None) -> bool:
        """The install of ``version`` didn't finish less than a day ago (don't retry it by itself)."""
        f = self._state.get("failed")
        if not isinstance(f, dict) or f.get("version") != version or not isinstance(f.get("at"), (int, float)):
            return False
        return (time.time() if now is None else now) - f["at"] < FAILED_PAUSE_SECONDS

    # -- status -----------------------------------------------------------

    def status(self, mode: str = "auto") -> dict[str, Any]:
        """Status.appUpdate: small enough to go with every status update (no release notes)."""
        rel = self.latest
        st: dict[str, Any] = {"current": self.current, "canInstall": self.can_install, "mode": mode}
        if self._activity == "checking":
            st["state"] = "checking"
        elif self._activity == "downloading":
            done, total = self._progress
            st.update(state="downloading", progress=(done / total) if total else 0.0)
        elif self._activity == "installing":
            st["state"] = "installing"
        elif rel is not None:
            st["state"] = "ready" if self.ready_file(rel) is not None else "available"
        else:
            st["state"] = "current"
        if rel is not None:
            st["latest"] = rel.version
            if rel.version in self.skipped:
                st["skipped"] = True
        if self.last_check:
            st["checkedAt"] = _iso(self.last_check)
        message = self._message or self._state.get("lastError") or ""
        if not self.can_install and rel is not None and not message:
            message = install_problem(self.platform) or MSG_SOURCE
        if message:
            st["message"] = message
        frm = self._state.get("updatedFrom")
        if isinstance(frm, str) and parse_version(frm):
            st["updatedFrom"] = frm
            if isinstance(self._state.get("updatedAt"), (int, float)):
                st["updatedAt"] = _iso(float(self._state["updatedAt"]))
            st["updateKind"] = self._state.get("updateKind") or "update"
        return st

    def info(self, mode: str = "auto") -> dict[str, Any]:
        """GET /api/app-update: the status plus the new version's notes and page."""
        out = self.status(mode)
        rel = self.latest
        if rel is not None:
            out.update(notes=rel.notes, url=rel.url, publishedAt=rel.published_at,
                       size=rel.installer.size if rel.installer else 0)
        out["releasesUrl"] = f"https://github.com/{self.repo}/releases"
        return out

    # -- check ------------------------------------------------------------

    async def check(self) -> Optional[Release]:
        """Ask GitHub for the newest release. Returns it when it is newer than this Architect.
        Problems are kept in the status (and logged), never raised: a check runs unattended."""
        async with self._check_lock:
            self._activity = self._activity or "checking"
            self._changed()
            try:
                rel = await self._ask_github()
                self._message = ""
                return rel
            except UserError as e:
                self._message = e.message
                return self.latest
            finally:
                if self._activity == "checking":
                    self._activity = ""
                self._changed()

    async def _ask_github(self) -> Optional[Release]:
        url = f"{self.api_base}/repos/{self.repo}/releases?per_page=20"
        headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        token = os.environ.get(GITHUB_TOKEN_ENV, "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"  # (CI machines share GitHub's anonymous limit)
        etag = self._state.get("etag")
        if isinstance(etag, str) and etag and isinstance(self._state.get("latestSeen"), dict):
            headers["If-None-Match"] = etag
        try:
            async with self._session_factory() as session, session.get(
                    url, headers=headers, timeout=aiohttp.ClientTimeout(total=API_TIMEOUT)) as resp:
                if resp.status == 304:
                    data = None
                elif resp.status == 200:
                    data = await resp.json(content_type=None)
                    etag = resp.headers.get("ETag", "")
                elif resp.status in (403, 429):
                    raise UserError(MSG_RATE_LIMIT, 503)
                elif resp.status == 404:  # what GitHub answers anyone it doesn't show a private project
                    raise UserError(MSG_NOT_PUBLISHED, 503)
                else:
                    log.info("update check: GitHub answered %s", resp.status)
                    raise UserError(MSG_OFFLINE, 503)
        except UserError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            log.info("update check failed: %s: %s", type(e).__name__, e)
            raise UserError(MSG_OFFLINE, 503) from e
        except ValueError as e:
            raise UserError(MSG_BAD_ANSWER, 502) from e
        if data is None:
            newest = Release.from_json(self._state.get("latestSeen"))
        else:
            try:
                found = releases_from_github(data, self.platform)
            except ValueError as e:
                raise UserError(MSG_BAD_ANSWER, 502) from e
            newest = found[0] if found else None
            self._state["etag"] = etag if isinstance(etag, str) else ""
            self._state["latestSeen"] = newest.to_json() if newest else None
        self._state["lastCheck"] = time.time()
        if newest is not None and self._newer(newest.version):
            if Release.from_json(self._state.get("latest")) != newest:
                log.info("Architect %s is available (running %s)", newest.version, self.current)
            self._state["latest"] = newest.to_json()
        else:
            self._state.pop("latest", None)
            self._clean_downloads(keep=None)
        self._save()
        return self.latest

    async def find_release(self, version: str) -> Release:
        """The release of one version (for going back), straight from GitHub."""
        url = f"{self.api_base}/repos/{self.repo}/releases/tags/v{version}"
        headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        try:
            async with self._session_factory() as session, session.get(
                    url, headers=headers, timeout=aiohttp.ClientTimeout(total=API_TIMEOUT)) as resp:
                if resp.status == 404:
                    raise UserError(f"GitHub has no release of Architect {version} any more.", 404)
                if resp.status in (403, 429):
                    raise UserError(MSG_RATE_LIMIT, 503)
                if resp.status != 200:
                    raise UserError(MSG_OFFLINE, 503)
                data = await resp.json(content_type=None)
        except UserError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise UserError(MSG_OFFLINE, 503) from e
        except ValueError as e:
            raise UserError(MSG_BAD_ANSWER, 502) from e
        rel = release_from_github(data, self.platform)
        if rel is None or rel.version != version:
            raise UserError(f"GitHub has no usable release of Architect {version}.", 404)
        return rel

    # -- download ---------------------------------------------------------

    def ready_file(self, rel: Release) -> Optional[Path]:
        """The downloaded, checked installer of ``rel``, if it is there."""
        if rel.installer is None:
            return None
        ok = self._state.get("verified")
        path = self.dir / rel.installer.name
        if not isinstance(ok, dict) or ok.get("name") != rel.installer.name or not path.is_file():
            return None
        try:
            if path.stat().st_size != ok.get("size"):
                return None
        except OSError:
            return None
        return path

    async def download(self, rel: Optional[Release] = None) -> Path:
        """Download and check the installer of ``rel`` (default: the newest version). Returns
        its path. Raises UserError (the problem is in the status too)."""
        rel = rel or self.latest
        if rel is None:
            raise UserError(MSG_NOTHING, 409)
        if self._lock.locked():
            raise UserError(MSG_BUSY, 409)
        async with self._lock:
            return await self._download_locked(rel)

    async def _download_locked(self, rel: Release) -> Path:
        ready = self.ready_file(rel)
        if ready is not None:
            return ready
        if rel.installer is None:
            self._message = MSG_NO_INSTALLER_MAC if self.platform == "darwin" else MSG_NO_INSTALLER
            self._changed()
            raise UserError(self._message, 409)
        if rel.sums is None:
            self._message = MSG_NO_SUMS
            self._changed()
            raise UserError(MSG_NO_SUMS, 409)
        for a in (rel.installer, rel.sums):
            if not _host_ok(a.url, self.trusted_hosts):
                raise UserError("The release lists a file Architect won't download (it isn't on GitHub).", 502)
        if rel.installer.size > MAX_INSTALLER_BYTES:
            raise UserError("The installer of this release is far too large; Architect won't download it.", 502)
        self._activity, self._progress, self._message = "downloading", (0, rel.installer.size), ""
        self._changed()
        try:
            await asyncio.to_thread(self.dir.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread(self._clean_downloads, rel.installer.name)
            async with self._session_factory() as session:
                sums_text = await self._get_small(session, rel.sums)
                expected = parse_sums(sums_text).get(rel.installer.name)
                if not expected:
                    raise UserError(MSG_NO_SUMS, 409)
                path = await self._fetch_file(session, rel.installer)
            actual = await asyncio.to_thread(sha256_file, path)
            gh_algo, _, gh_hex = rel.installer.digest.partition(":")
            if actual != expected or (gh_algo.lower() == "sha256" and _HEX64.match(gh_hex)
                                      and actual != gh_hex.lower()):
                log.warning("update %s: checksum mismatch (got %s, expected %s, GitHub %s)",
                            rel.installer.name, actual, expected, rel.installer.digest or "-")
                await asyncio.to_thread(_unlink, path)
                raise UserError(MSG_DAMAGED, 502)
            self._state["verified"] = {"name": rel.installer.name, "size": path.stat().st_size, "sha256": actual,
                                       "version": rel.version}
            self._save()
            log.info("update %s downloaded and checked (sha256 %s)", rel.installer.name, actual)
            return path
        except UserError as e:
            self._message = e.message
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            log.info("update download failed: %s: %s", type(e).__name__, e)
            self._message = ("The update download didn't finish. Architect will continue where it stopped "
                             "next time.")
            raise UserError(self._message, 503) from e
        finally:
            self._activity = ""
            self._changed()

    async def _get_small(self, session: aiohttp.ClientSession, asset: Asset) -> str:
        async with session.get(asset.url, headers={"User-Agent": USER_AGENT, "Accept": "application/octet-stream"},
                               timeout=aiohttp.ClientTimeout(total=API_TIMEOUT)) as resp:
            if resp.status != 200 or not _host_ok(str(resp.url), self.trusted_hosts):
                raise UserError(MSG_OFFLINE, 503)
            data = await resp.content.read(MAX_SUMS_BYTES + 1)
        if len(data) > MAX_SUMS_BYTES:
            raise UserError(MSG_NO_SUMS, 502)
        return data.decode("utf-8", "replace")

    async def _fetch_file(self, session: aiohttp.ClientSession, asset: Asset) -> Path:
        """Download with resume (HTTP Range into <name>.part); retries interruptions."""
        final = self.dir / asset.name
        part = self.dir / (asset.name + ".part")
        failures = 0
        while True:
            have = part.stat().st_size if part.exists() else 0
            if asset.size and have > asset.size:
                _unlink(part)
                have = 0
            if asset.size and have == asset.size:
                break
            headers = {"User-Agent": USER_AGENT, "Accept": "application/octet-stream"}
            if have:
                headers["Range"] = f"bytes={have}-"
            try:
                timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=60)
                async with session.get(asset.url, headers=headers, timeout=timeout) as resp:
                    if not _host_ok(str(resp.url), self.trusted_hosts):
                        raise UserError("The download was sent somewhere Architect doesn't trust.", 502)
                    if resp.status == 416:
                        _unlink(part)
                        failures += 1
                        if failures > DOWNLOAD_RETRIES:
                            raise UserError(MSG_OFFLINE, 503)
                        continue
                    if resp.status == 206 and have:
                        mode = "ab"
                    elif resp.status == 200:
                        mode, have = "wb", 0
                    else:
                        raise aiohttp.ClientResponseError(resp.request_info, (), status=resp.status)
                    total = asset.size or (have + (resp.content_length or 0))
                    try:
                        f = await asyncio.to_thread(open, part, mode)
                    except OSError as e:
                        raise UserError(f"Architect couldn't save the update ({e.strerror or e}). Make sure your "
                                        "disk has free space.", 507) from e
                    try:
                        async for chunk in resp.content.iter_any():
                            try:
                                await asyncio.to_thread(f.write, chunk)
                            except OSError as e:
                                raise UserError(f"Architect couldn't save the update ({e.strerror or e}). Make "
                                                "sure your disk has free space.", 507) from e
                            have += len(chunk)
                            if have > MAX_INSTALLER_BYTES or (asset.size and have > asset.size):
                                raise UserError("The update download is bigger than GitHub said; Architect "
                                                "stopped it and will try again later.", 502)
                            self._progress = (have, total)
                            self._changed()
                    finally:
                        await asyncio.to_thread(f.close)
                if not asset.size or have >= asset.size:
                    break
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                failures += 1
                log.info("update download interrupted (%d): %s: %s", failures, type(e).__name__, e)
                if failures > DOWNLOAD_RETRIES:
                    raise
                await asyncio.sleep(min(self.retry_delay * (2 ** (failures - 1)), 30.0))
        if asset.size and part.stat().st_size != asset.size:
            _unlink(part)
            raise UserError("The update download has the wrong size. Architect will try again.", 502)
        os.replace(part, final)
        return final

    def _clean_downloads(self, keep: Optional[str]) -> None:
        """Delete downloaded installers (all but ``keep`` and its partial download)."""
        try:
            entries = list(self.dir.iterdir()) if self.dir.is_dir() else []
        except OSError:
            return
        for p in entries:
            if keep and p.name in (keep, keep + ".part"):
                continue
            _unlink(p)
        if keep is None or (isinstance(self._state.get("verified"), dict)
                            and self._state["verified"].get("name") != keep):
            self._state.pop("verified", None)

    # -- install ----------------------------------------------------------

    async def install(self, *, relaunch: str = "window") -> None:
        """Download (if needed), check and start Setup for the newest version. Setup then closes
        Architect, updates it and starts it again."""
        rel = self.latest
        if rel is None:
            raise UserError(MSG_NOTHING, 409)
        await self._install(rel, kind="update", relaunch=relaunch)

    async def rollback(self, *, relaunch: str = "window") -> str:
        """Install the version this Architect was updated from. Returns that version."""
        frm = self._state.get("updatedFrom")
        if not isinstance(frm, str) or parse_version(frm) is None or frm == self.current:
            raise UserError(MSG_NO_PREVIOUS, 409)
        rel = await self.find_release(frm)
        # Don't let the automatic updates put the version that is being left straight back.
        skipped = [v for v in self.skipped if v != self.current] + [self.current]
        self._state["skipped"] = skipped[-10:]
        self._save()
        await self._install(rel, kind="rollback", relaunch=relaunch)
        return frm

    def skip(self, version: str) -> None:
        if parse_version(version) is None:
            raise UserError("That isn't a version of Architect.")
        if version not in self.skipped:
            self._state["skipped"] = (self.skipped + [version])[-10:]
            self._save()
        self._changed()

    def unskip(self, version: str) -> None:
        self._state["skipped"] = [v for v in self.skipped if v != version]
        self._save()
        self._changed()

    async def _install(self, rel: Release, *, kind: str, relaunch: str) -> None:
        if not self.can_install:
            raise UserError(install_problem(self.platform) or MSG_SOURCE, 409)
        if relaunch not in ("window", "tray"):
            relaunch = "window"
        if self._lock.locked():
            raise UserError(MSG_BUSY, 409)
        async with self._lock:
            path = await self._download_locked(rel)
            self._activity = "installing"
            self._changed()
            try:
                # The file may have changed since it was checked (it sits in a folder the user can
                # write to): check it once more, right before it runs.
                expected = (self._state.get("verified") or {}).get("sha256")
                if not expected or await asyncio.to_thread(sha256_file, path) != expected:
                    await asyncio.to_thread(_unlink, path)
                    self._state.pop("verified", None)
                    raise UserError(MSG_DAMAGED, 502)
                self._state["pending"] = {"from": self.current, "to": rel.version, "at": time.time(), "kind": kind}
                self._state.pop("lastError", None)
                self._save()
                log.info("starting Setup for Architect %s (%s, then %s)", rel.version, kind, relaunch)
                try:
                    await asyncio.to_thread(self.logs_dir.mkdir, parents=True, exist_ok=True)
                    await asyncio.to_thread(self._launcher, path, self.logs_dir / INSTALL_LOG, relaunch)
                except OSError as e:
                    self._state.pop("pending", None)
                    self._save()
                    raise UserError(MSG_START_FAILED.format(reason=e.strerror or e), 500) from e
            except UserError as e:
                self._activity = ""
                self._message = e.message
                self._changed()
                raise
            if self.platform == "darwin" and self._quit_app is not None:
                # The helper waits for Architect to quit: quit, once this answer has gone out.
                asyncio.get_running_loop().call_later(MAC_QUIT_DELAY, self._quit_app)
            # Stays "installing" until Setup (Windows) or the helper (Mac) has replaced Architect.


def _unlink(p: Path) -> None:
    try:
        p.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        log.debug("could not delete %s", p, exc_info=True)


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
