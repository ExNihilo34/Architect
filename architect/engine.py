"""Find, download, install and update llama.cpp builds (llama-server).

Builds come from the GitHub releases of ggml-org/llama.cpp (see
docs/dev/research/llamacpp-windows-releases.md):

* Only the nightly ``bNNNN`` releases carry binaries. ``/releases/latest``
  points at a ``vX.Y.Z`` release with no zips, so we read the releases list
  and take the newest ``bNNNN`` entry that has a build for this OS.
* GitHub publishes a nightly *before* its files are uploaded (one by one, for
  several minutes). So only fully uploaded assets count, and when the newest
  release lacks the chosen build, an older release that has it is used
  (``Release.older``) instead of quietly switching to another build type.
* Windows assets: ``llama-{tag}-bin-win-{cpu|vulkan|cuda-X.Y|rocm-X.Y|sycl}-{x64|arm64}.zip``.
  CUDA builds need the matching ``cudart-llama-bin-win-cuda-X.Y-{arch}.zip``
  (no build number in its name!) unpacked into the same folder.
* Zips are flat today; a single top-level folder is flattened anyway.

Installed builds live in ``engine_dir/<tag>-<backend>/``. An install is
unpacked into ``<tag>-<backend>.partial/``, checked with ``--version`` (and, for
graphics card builds, ``--list-devices``) and only then renamed into place, so
a failed install never touches the old one. A GPU build that can't see the
graphics card (driver too old, missing runtime) falls back to the next build
(CUDA 13.x -> 12.x -> Vulkan -> CPU) when the build type is automatic.
"""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import logging
import math
import os
import platform as _platform
import re
import shutil
import stat
import sys
import tarfile
import time
import zipfile
import zlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Optional

import aiohttp

from architect import __version__, procutil
from architect import hardware as hardware_mod
from architect.schema import BACKENDS, Hardware, UserError

log = logging.getLogger(__name__)

VC_REDIST_URL = "https://aka.ms/vc14/vc_redist.x64.exe"
VC_REDIST_URL_ARM64 = "https://aka.ms/vc14/vc_redist.arm64.exe"
USER_AGENT = f"Architect/{__version__}"
# A GitHub token for the releases lookup only (CI machines share GitHub's anonymous rate limit).
# Sent to the GitHub API, never with downloads; never logged or shown.
GITHUB_TOKEN_ENV = "ARCHITECT_GITHUB_TOKEN"

API_TIMEOUT = 30.0  # seconds for the releases list
RUN_TIMEOUT = 30.0  # seconds for `llama-server --version` and friends
DOWNLOAD_CHUNK = 256 * 1024
MAX_ARCHIVE_ENTRIES = 20_000
MAX_ARCHIVE_BYTES = 16 * 1024 ** 3  # refuse "zip bombs"
MiB = 1024 ** 2

_BACKEND_NAMES = {"cuda": "CUDA", "vulkan": "Vulkan", "cpu": "CPU", "hip": "AMD ROCm", "sycl": "Intel SYCL"}
# Names of the devices each graphics card build adds to `llama-server --list-devices` ("CUDA0: ...").
# ggml's HIP backend calls its devices "ROCm<n>". Builds not listed here (cpu) aren't checked.
_GPU_DEVICE_NAMES = {"cuda": ("CUDA",), "vulkan": ("Vulkan",), "hip": ("ROCm", "HIP"), "sycl": ("SYCL",)}
_DLL_ERRORS = (0xC0000135, 0xC0000139)  # STATUS_DLL_NOT_FOUND, STATUS_ENTRYPOINT_NOT_FOUND
_BAD_IMAGE = 0xC000007B  # STATUS_INVALID_IMAGE_FORMAT (wrong architecture or damaged file)
_ILLEGAL_INSTRUCTION = 0xC000001D

_ASSET_RE = re.compile(
    r"^llama-(?P<tag>b\d+)-bin-(?P<os>win|ubuntu|macos)(?:-(?P<variant>[a-z0-9.+-]+?))?"
    r"-(?P<arch>x64|arm64)\.(?P<ext>zip|tar\.gz)$")
_CUDART_RE = re.compile(r"^cudart-llama-bin-win-(?:cuda-)?(?:cu)?(?P<ver>\d+\.\d+)-(?P<arch>x64|arm64)\.zip$")
_TAG_RE = re.compile(r"^b(\d+)$")
_INSTALL_DIR_RE = re.compile(r"^(b(\d+))-(" + "|".join(BACKENDS) + r")$")
_LEFTOVER_RE = re.compile(r"^b\d+-[a-z]+\.(?:partial(?:-extra)?|old-\d+|trash-\d+)$")
_DOWNLOAD_FILE_RE = re.compile(r"^(?:llama-b\d+-bin-.+|cudart-llama-bin-.+)\.(?:zip|tar\.gz)(?:\.part)?$")

ProgressFn = Callable[[int, int, str], None]


@dataclass
class Asset:
    name: str
    url: str
    size: int
    digest: str = ""  # "sha256:<hex>" when GitHub provides it (verified after download)


@dataclass
class Release:
    tag: str
    published_at: str
    assets: list[Asset]
    # Older nightlies from the same list, newest first. install() uses the newest one that has
    # the chosen build when this release doesn't (yet): its files may still be uploading.
    older: list[Release] = field(default_factory=list, repr=False, compare=False)


@dataclass
class Installed:
    tag: str
    backend: str
    dir: Path
    server_path: Path
    # Plain English, set when Architect had to install another build than planned (e.g. Vulkan
    # because the CUDA build couldn't use the graphics card). Worth showing to the user.
    note: str = field(default="", compare=False)


# ---------------------------------------------------------------------------
# Installer
# ---------------------------------------------------------------------------


class Installer:
    """Downloads and installs llama.cpp builds into ``engine_dir``.

    ``session_factory()`` must return a *new* ``aiohttp.ClientSession``; the
    installer closes it when done. ``platform``/``machine`` default to this
    computer and exist so tests can pretend to be another one.
    """

    def __init__(self, engine_dir: Path, temp_dir: Path,
                 session_factory: Optional[Callable[[], aiohttp.ClientSession]] = None,
                 api_base: str = "https://api.github.com", repo: str = "ggml-org/llama.cpp",
                 platform: str = sys.platform, machine: str = _platform.machine()):
        self.engine_dir = Path(engine_dir)
        self.temp_dir = Path(temp_dir)
        self.api_base = api_base.rstrip("/")
        self.repo = repo
        self.platform = platform
        self.machine = machine
        self.retry_delay = 1.0  # seconds before the first download retry (doubles each time)
        self.download_retries = 4
        self._session_factory = session_factory or _default_session
        self._lock = asyncio.Lock()
        self._installing = False

    # -- releases ----------------------------------------------------------

    async def latest(self, count: int = 15) -> Release:
        """The newest ``bNNNN`` release that has a build for this computer (the
        other recent ones in its ``older`` list, for install() to fall back on).
        ``count``: how many of the newest releases to look at (1 to 100).

        Raises UserError for network problems, GitHub rate limits and when
        no suitable release is found."""
        _require_supported(self.platform, self.machine)
        url = f"{self.api_base}/repos/{self.repo}/releases?per_page={max(1, min(100, int(count)))}"
        headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        token = os.environ.get(GITHUB_TOKEN_ENV, "").strip()
        if token:
            # (aiohttp drops it if GitHub redirects to another host.)
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with self._session_factory() as session, session.get(
                    url, headers=headers, timeout=aiohttp.ClientTimeout(total=API_TIMEOUT)) as resp:
                if resp.status != 200:
                    raise _github_error(resp.status, resp.headers)
                data = await resp.json(content_type=None)
        except UserError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            # str(), not repr(): the repr of some aiohttp errors includes the request headers.
            detail = f"{type(e).__name__}: {e}"
            log.info("release check failed: %s", detail.replace(token, "***") if token else detail)
            raise UserError("Architect couldn't reach GitHub to look for llama.cpp. Check your internet "
                            "connection and try again.", 503) from e
        except ValueError as e:
            raise UserError("GitHub sent an answer Architect couldn't read. Please try again later.", 502) from e
        return pick_release(data, self.platform, self.machine)

    async def release(self, tag: str) -> Release:
        """The release ``tag`` ("b8492"), for installing exactly that build: a machine that lends
        itself to another runs the other machine's llama.cpp build (their RPC protocol must match).

        Raises UserError for network problems, an unknown tag and a release without a build for
        this computer."""
        _require_supported(self.platform, self.machine)
        if not isinstance(tag, str) or not _TAG_RE.match(tag):
            raise UserError(f"“{tag}” isn't a llama.cpp build name.", 400)
        url = f"{self.api_base}/repos/{self.repo}/releases/tags/{tag}"
        headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        token = os.environ.get(GITHUB_TOKEN_ENV, "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with self._session_factory() as session, session.get(
                    url, headers=headers, timeout=aiohttp.ClientTimeout(total=API_TIMEOUT)) as resp:
                if resp.status == 404:
                    raise UserError(f"llama.cpp {tag} isn't on GitHub any more.", 404)
                if resp.status != 200:
                    raise _github_error(resp.status, resp.headers)
                data = await resp.json(content_type=None)
        except UserError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            detail = f"{type(e).__name__}: {e}"
            log.info("release lookup failed: %s", detail.replace(token, "***") if token else detail)
            raise UserError("Architect couldn't reach GitHub to get llama.cpp. Check your internet "
                            "connection and try again.", 503) from e
        except ValueError as e:
            raise UserError("GitHub sent an answer Architect couldn't read. Please try again later.", 502) from e
        rel = pick_release([data] if isinstance(data, dict) else data, self.platform, self.machine)
        if rel.tag != tag:
            raise UserError(f"llama.cpp {tag} has no build for this computer.", 404)
        return rel

    # -- install -------------------------------------------------------------

    async def install(self, rel: Release, backend: str, hw: Hardware,
                      progress: Optional[ProgressFn] = None) -> Installed:
        """Download and install ``rel`` for ``backend`` ("auto" picks one from ``hw``).

        If ``rel`` doesn't have that build (yet), the newest of ``rel.older`` that
        has it is installed. A graphics card build that can't see the graphics card
        is replaced by the next one (CUDA 13.x -> 12.x -> Vulkan -> CPU) for "auto",
        explained in ``Installed.note``; a build type chosen by hand raises UserError.

        ``progress(done_bytes, total_bytes, message)`` is called on the event
        loop thread. Downloads resume after interruptions (also across calls).
        On failure the previous install stays untouched and UserError explains why.
        """
        async with self._lock:
            self._installing = True
            try:
                return await self._install(rel, backend, hw or {}, _Reporter(progress))
            finally:
                self._installing = False

    async def _install(self, rel: Release, backend: str, hw: Hardware, report: _Reporter) -> Installed:
        plan = _plan([rel, *rel.older], backend, hw, self.platform, self.machine)
        if plan[0].rel.tag != rel.tag:
            log.warning("llama.cpp %s has no complete %s build (still uploading?); installing %s instead",
                        rel.tag, plan[0].label, plan[0].rel.tag)
        failed: list[_Choice] = []
        replaced: set[Path] = set()  # install folders holding a build that couldn't use the graphics card
        for choice in plan:
            if failed:
                report.final(f"The {failed[-1].label} build of llama.cpp couldn't use your graphics card. "
                             f"Trying the {choice.label} build…")
            note = _fallback_note(failed[0], choice) if failed else ""
            try:
                inst = await self._install_choice(choice, report, reuse=self._final(choice) not in replaced,
                                                  note=note)
            except _NoGpu:
                log.warning("llama.cpp %s (%s) lists no %s device on this PC", choice.rel.tag, choice.label,
                            choice.backend)
                failed.append(choice)
                replaced.add(self._final(choice))
                continue
            if failed:
                log.warning("installed llama.cpp %s (%s) instead of %s", choice.rel.tag, choice.label,
                            failed[0].label)
            return inst
        # Every build tried runs without the graphics card. Automatic normally ends with the CPU
        # build, so this is (almost) only reached when the build type was chosen by hand.
        kept = " Your previous llama.cpp is still installed." if await asyncio.to_thread(self.list_installed) else ""
        name = _BACKEND_NAMES.get(failed[0].backend, failed[0].backend)
        raise UserError(f"llama.cpp's {name} build starts, but it couldn't use your graphics card on this PC, so "
                        "AI models would run on the processor only (much slower). Update your graphics driver "
                        f"and try again, or choose a different engine type in Settings.{kept}", 502)

    def _final(self, choice: _Choice) -> Path:
        return self.engine_dir / f"{choice.rel.tag}-{choice.backend}"

    async def _install_choice(self, choice: _Choice, report: _Reporter, reuse: bool = True,
                              note: str = "") -> Installed:
        """Install one build. Raises _NoGpu (leaving everything as it was) when a graphics
        card build runs but lists no device of its kind; ``reuse=False`` replaces an
        existing install of the same tag and backend even if it starts. ``note`` ends up
        in Installed.note and the last progress message."""
        rel, backend, assets, label = choice.rel, choice.backend, choice.assets, choice.label
        server_name = _server_name(self.platform)
        final = self._final(choice)
        total = sum(max(0, a.size) for a in assets)
        try:
            await asyncio.to_thread(self._ensure_dirs)
            existing = await asyncio.to_thread(_find_server, final, server_name) if reuse else None
            if existing is not None:
                try:
                    await version(existing)
                except UserError:
                    log.warning("existing install %s does not start; reinstalling", final)
                else:
                    if not await _sees_gpu(existing, backend):
                        raise _NoGpu()
                    report(1, 1, f"llama.cpp {rel.tag} ({label}) is already installed." + (f" {note}" if note else ""),
                           force=True)
                    return Installed(rel.tag, backend, final, existing, note)

            await asyncio.to_thread(self._check_disk_space, assets, total)
            name = _BACKEND_NAMES.get(backend, backend)
            files: list[Path] = []
            async with self._session_factory() as session:
                done_before = 0
                for a in assets:
                    files.append(await self._download(session, a, name, done_before, total, report))
                    done_before += max(0, a.size)
            for a, f in zip(assets, files, strict=True):
                await asyncio.to_thread(_verify_digest, f, a)
        except OSError as e:  # local files only: network errors became UserError in _download
            raise UserError(f"Architect couldn't save the llama.cpp download ({e.strerror or e}). Make sure your "
                            "disk has free space and that your antivirus isn't blocking Architect, then try again.",
                            507) from e

        partial = self.engine_dir / f"{rel.tag}-{backend}.partial"
        extra = self.engine_dir / f"{rel.tag}-{backend}.partial-extra"
        had_old = bool(await asyncio.to_thread(self.list_installed))
        success = False
        try:
            report.final("Unpacking llama.cpp…", total)
            try:
                server = await asyncio.to_thread(_unpack, files, partial, extra, server_name)
            except _UnsafeArchive as e:
                await asyncio.to_thread(_remove_files, files)
                raise UserError("The llama.cpp download contains files in unsafe places, so Architect did not "
                                "install it. Please try again later.", 502) from e
            except (zipfile.BadZipFile, tarfile.TarError, EOFError, zlib.error, _BadBuild) as e:
                await asyncio.to_thread(_remove_files, files)
                detail = str(e) if isinstance(e, _BadBuild) else "The download was damaged."
                raise UserError(f"{detail} Please try installing llama.cpp again.", 502) from e
            except OSError as e:
                raise UserError(f"Architect couldn't unpack llama.cpp ({e.strerror or e}). Make sure your "
                                "disk has free space and that your antivirus isn't blocking Architect, then try "
                                "again.", 507) from e

            report.final("Checking that llama.cpp starts…", total)
            try:
                found = await version(server)
            except UserError as e:
                kept = " Your previous llama.cpp is still installed." if had_old else ""
                raise UserError(f"The new llama.cpp build didn't start on this PC.{kept} {e.message}",
                                e.status) from e
            if found != rel.tag:
                log.warning("llama.cpp %s reports version %s", rel.tag, found)
            if backend in _GPU_DEVICE_NAMES:
                report.final("Checking that llama.cpp can use your graphics card…", total)
                if not await _sees_gpu(server, backend):
                    await asyncio.to_thread(_remove_files, files)  # no use retrying this build
                    raise _NoGpu()
            try:
                await asyncio.to_thread(_activate, partial, final)
            except OSError as e:
                raise UserError("Architect couldn't replace the llama.cpp files because they are in use. "
                                "Quit Architect completely, start it again and retry.", 409) from e
            success = True
        finally:
            if not success:
                await asyncio.to_thread(_rmtree_quiet, partial)
                await asyncio.to_thread(_rmtree_quiet, extra)
        await asyncio.to_thread(self._remove_downloads)
        report.final(f"llama.cpp {rel.tag} ({label}) is ready." + (f" {note}" if note else ""), total)
        return Installed(rel.tag, backend, final, final / server.relative_to(partial), note)

    def _ensure_dirs(self) -> None:
        self.engine_dir.mkdir(parents=True, exist_ok=True)
        self.temp_dir.mkdir(parents=True, exist_ok=True)

    def _check_disk_space(self, assets: list[Asset], total: int) -> None:
        remaining = 0
        for a in assets:
            done = self.temp_dir / a.name
            part = self.temp_dir / (a.name + ".part")
            have = _size(done) if done.exists() else _size(part)
            remaining += max(0, a.size - have)
        need = remaining + total  # downloads + unpacked files (at least as big as the zips)
        try:
            free = shutil.disk_usage(self.temp_dir).free
        except OSError:
            return
        if free < need:
            raise UserError(f"There isn't enough free disk space to install llama.cpp. It needs about "
                            f"{_mb(need)} MB but only {_mb(free)} MB are free. Free up some space and "
                            "try again.", 507)

    async def _download(self, session: aiohttp.ClientSession, asset: Asset, backend_name: str,
                        done_before: int, total: int, report: _Reporter) -> Path:
        """Download one asset into temp_dir with resume (HTTP Range into <name>.part)."""
        final = self.temp_dir / asset.name
        part = self.temp_dir / (asset.name + ".part")
        if asset.size > 0 and final.is_file() and _size(final) == asset.size:
            return final

        def show(have: int, force: bool = False) -> None:
            done = done_before + have
            if total > 0:
                msg = f"Downloading llama.cpp ({backend_name} build) {_mb(done)} / {_mb(total)} MB"
            else:
                msg = f"Downloading llama.cpp ({backend_name} build) {_mb(done)} MB"
            report(done, total, msg, force=force)

        failures = 0
        while True:
            have = _size(part) if part.exists() else 0
            if asset.size > 0 and have > asset.size:
                await asyncio.to_thread(_unlink_quiet, part)
                have = 0
            if asset.size > 0 and have == asset.size:
                break
            show(have, force=True)
            headers = {"User-Agent": USER_AGENT, "Accept": "application/octet-stream"}
            if have:
                headers["Range"] = f"bytes={have}-"
            try:
                complete = await self._fetch(session, asset, part, have, headers, show)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                failures += 1
                log.info("download of %s interrupted (%d): %r", asset.name, failures, e)
                if failures > self.download_retries:
                    raise UserError("The llama.cpp download keeps getting interrupted. Check your internet "
                                    "connection and try again; Architect will continue where it stopped.",
                                    503) from e
                await asyncio.sleep(min(self.retry_delay * (2 ** (failures - 1)), 15.0))
                continue
            if complete:
                break
            failures += 1
            if failures > self.download_retries:
                raise UserError("The llama.cpp download keeps stopping early. Please try again later.", 502)
            await asyncio.sleep(min(self.retry_delay * (2 ** (failures - 1)), 15.0))
        if asset.size > 0 and _size(part) != asset.size:
            raise UserError("The llama.cpp download has the wrong size. Please try again.", 502)
        await asyncio.to_thread(_rename_retry, part, final)
        show(asset.size if asset.size > 0 else _size(final), force=True)
        return final

    async def _fetch(self, session: aiohttp.ClientSession, asset: Asset, part: Path, have: int,
                     headers: dict[str, str], show: Callable[..., None]) -> bool:
        """One HTTP attempt. Returns True when the file is complete."""
        timeout = aiohttp.ClientTimeout(total=None, connect=30, sock_connect=30, sock_read=60)
        async with session.get(asset.url, headers=headers, timeout=timeout) as resp:
            if resp.status == 416:
                # Nothing left to send: complete if the server's size matches what we have.
                m = re.search(r"/(\d+)\s*$", resp.headers.get("Content-Range", ""))
                if m and int(m.group(1)) == have and (asset.size <= 0 or asset.size == have):
                    return True
                await asyncio.to_thread(_unlink_quiet, part)
                return False
            if resp.status == 206 and have:
                m = re.match(r"^\s*bytes\s+(\d+)-", resp.headers.get("Content-Range", ""))
                if not m or int(m.group(1)) != have:
                    await asyncio.to_thread(_unlink_quiet, part)  # unexpected range: start over
                    return False
                mode = "ab"
            elif resp.status == 200:
                mode, have = "wb", 0  # server ignored the Range header
            else:
                raise _download_error(resp.status, resp.headers)
            expected = asset.size if asset.size > 0 else (
                have + resp.content_length if resp.content_length is not None else -1)
            try:
                f = await asyncio.to_thread(open, part, mode)
            except OSError as e:
                raise UserError(f"Architect couldn't save the llama.cpp download ({e.strerror or e}).", 507) from e
            try:
                async for chunk in resp.content.iter_chunked(DOWNLOAD_CHUNK):
                    try:
                        await asyncio.to_thread(f.write, chunk)
                    except OSError as e:
                        raise UserError(f"Architect couldn't save the llama.cpp download ({e.strerror or e}). "
                                        "Make sure your disk has free space.", 507) from e
                    have += len(chunk)
                    if expected >= 0 and have > expected:
                        raise UserError("The llama.cpp download is bigger than expected, so Architect stopped "
                                        "it. Please try again later.", 502)
                    show(have)
            finally:
                await asyncio.to_thread(f.close)
            return expected < 0 or have == expected

    def _remove_downloads(self) -> None:
        try:
            entries = list(self.temp_dir.iterdir())
        except OSError:
            return
        for p in entries:
            if _DOWNLOAD_FILE_RE.match(p.name) and p.is_file():
                _unlink_quiet(p)

    # -- installed builds ----------------------------------------------------

    def list_installed(self) -> list[Installed]:
        """Installed builds, newest first (by build number, then install time).
        Folders without a llama-server are ignored. Fast; no programs are run."""
        server_name = _server_name(self.platform)
        found: list[tuple[int, float, Installed]] = []
        try:
            entries = list(self.engine_dir.iterdir())
        except OSError:
            return []
        for d in entries:
            m = _INSTALL_DIR_RE.match(d.name)
            if not m or not d.is_dir():
                continue
            server = _find_server(d, server_name)
            if server is None:
                continue
            try:
                mtime = d.stat().st_mtime
            except OSError:
                mtime = 0.0
            found.append((int(m.group(2)), mtime, Installed(m.group(1), m.group(3), d, server)))
        found.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [t[2] for t in found]

    def remove(self, tag: str, backend: str, *, protect: Iterable[os.PathLike | str] = ()) -> None:
        """Delete the installed build ``tag`` of type ``backend`` (e.g. one that didn't start after an
        automatic update), unless it is in ``protect`` (folders or server paths) or in use. Blocking:
        call it with ``asyncio.to_thread``."""
        protected: set[Path] = set()
        for p in protect:
            try:
                protected.add(Path(p).resolve())
            except OSError:
                continue
        for inst in self.list_installed():
            if inst.tag != tag or inst.backend != backend:
                continue
            try:
                if inst.dir.resolve() in protected or inst.server_path.resolve() in protected:
                    continue
            except OSError:
                continue
            _remove_tree(inst.dir)

    def prune(self, keep: int = 2, *, protect: Iterable[os.PathLike | str] = ()) -> None:
        """Delete all but the ``keep`` newest builds, plus leftovers of failed
        installs. Builds in ``protect`` (folders or server paths) and builds in
        use (Windows refuses to move them) are kept. Blocking: call it with
        ``asyncio.to_thread``."""
        keep = max(0, int(keep))
        protected: set[Path] = set()
        for p in protect:
            try:
                protected.add(Path(p).resolve())
            except OSError:
                continue
        for inst in self.list_installed()[keep:]:
            try:
                if inst.dir.resolve() in protected or inst.server_path.resolve() in protected:
                    continue
            except OSError:
                continue
            _remove_tree(inst.dir)
        if self._installing:
            return  # an install is using its .partial folders right now
        try:
            entries = list(self.engine_dir.iterdir())
        except OSError:
            return
        for d in entries:
            if _LEFTOVER_RE.match(d.name) and d.is_dir():
                _rmtree_quiet(d)


# ---------------------------------------------------------------------------
# Choosing a release and its assets
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Build:
    asset: Asset
    os: str
    arch: str
    backend: str
    ver: Optional[tuple[int, ...]]
    ext: str


@dataclass
class _Choice:
    """One build to install: which release, backend, files and label ("CUDA 13.5")."""

    rel: Release
    backend: str
    assets: list[Asset]
    label: str


class _NoGpu(Exception):
    """A graphics card build started but `--list-devices` shows no device of its kind."""


def pick_release(data: Any, platform: str, machine: str) -> Release:
    """From a GitHub releases list, the newest ``bNNNN`` release (not a draft)
    with at least one llama.cpp build for this OS and processor. The other such
    releases go into its ``older`` list, newest first. Assets that aren't fully
    uploaded yet are left out."""
    os_key, arch = _require_supported(platform, machine)
    if not isinstance(data, list):
        raise UserError("GitHub sent an answer Architect couldn't read. Please try again later.", 502)
    found: dict[int, Release] = {}
    for item in data:
        if not isinstance(item, dict) or item.get("draft"):
            continue
        tag = item.get("tag_name")
        m = _TAG_RE.match(tag) if isinstance(tag, str) else None
        if not m:
            continue
        assets = _parse_assets(item.get("assets"))
        if not any(b.os == os_key and b.arch == arch for b in map(_parse_build, assets) if b):
            continue
        found.setdefault(int(m.group(1)), Release(tag, str(item.get("published_at") or ""), assets))
    if not found:
        raise UserError("Architect couldn't find a llama.cpp download for this computer in the latest releases. "
                        "Please try again later.", 502)
    newest_first = [found[n] for n in sorted(found, reverse=True)]
    best = newest_first[0]
    best.older = newest_first[1:]
    return best


def settled_release(rel: Release, before: float) -> Optional[Release]:
    """Of ``rel`` and its ``older`` list (newest first, as latest() returns them), the newest release
    published at or before ``before`` (seconds since 1970), with the releases older than it as its
    ``older`` list; None if there is none. Automatic updates install a build that has been out for a
    while: a nightly with a problem is usually followed by a fixed one within hours."""
    chain = [rel, *rel.older]
    for i, r in enumerate(chain):
        t = iso_seconds(r.published_at)
        if t and t <= before:
            return Release(r.tag, r.published_at, r.assets, older=chain[i + 1:])
    return None


def iso_seconds(text: str) -> float:
    """"2026-12-10T08:15:00Z" (GitHub's times, and the installedAt Architect saves) -> seconds since
    1970; 0.0 for anything else."""
    if not isinstance(text, str):
        return 0.0
    try:
        return float(calendar.timegm(time.strptime(text.strip(), "%Y-%m-%dT%H:%M:%SZ")))
    except (ValueError, OverflowError):
        return 0.0


def select_assets(rel: Release, backend: str, hw: Hardware, platform: str, machine: str) -> tuple[list[Asset], str]:
    """The files to download for ``backend`` ("auto" allowed) and a short
    description of the build, e.g. ``([llama-…-cuda-13.5-x64.zip, cudart-…-13.5-x64.zip], "CUDA 13.5")``.
    Raises UserError when this release has no suitable build."""
    _, assets, label = _select(rel, backend, hw or {}, platform, machine)
    return assets, label


def backends_for(hw: Hardware) -> list[str]:
    """Backends worth offering for this hardware, best first (the recommended one first)."""
    hw = hw or {}
    return _backend_candidates(hw, str(hw.get("os") or sys.platform))


def _backend_candidates(hw: Hardware, platform: str) -> list[str]:
    os_key = _os_key(platform)
    if os_key == "macos":
        return ["cpu"]  # the standard macOS build includes Metal
    hw2: Hardware = dict(hw)  # type: ignore[assignment]
    hw2["os"] = platform
    out = [hardware_mod.recommend_backend(hw2)]
    gpus = [g for g in (hw.get("gpus") or []) if isinstance(g, dict)]
    vendors = {g.get("vendor") for g in gpus}
    if "nvidia" in vendors:
        out += ["cuda", "vulkan"]
    if "amd" in vendors:
        out += ["vulkan"] + (["hip"] if os_key == "win" else [])
    if "intel" in vendors:
        out.append("vulkan")
        if os_key == "win" and any(g.get("vendor") == "intel" and (
                "arc" in str(g.get("name") or "").lower() or not g.get("integrated")) for g in gpus):
            out.append("sycl")
    out.append("cpu")
    return list(dict.fromkeys(out))


def _select(rel: Release, backend: str, hw: Hardware, platform: str, machine: str) -> tuple[str, list[Asset], str]:
    c = _plan([rel], backend, hw, platform, machine)[0]
    return c.backend, c.assets, c.label


def _plan(releases: list[Release], backend: str, hw: Hardware, platform: str, machine: str) -> list[_Choice]:
    """What to install, best first: the build for ``backend`` ("auto" picks one from
    ``hw``), then the builds to fall back to if it can't use the graphics card.

    ``releases`` are newest first. A build missing from the newest release (its files
    may still be uploading) comes from the newest one that has it: a missing file
    never turns "auto" into a slower build type. "auto" only moves on to the next
    build type when no release has a usable build of it (e.g. the driver is too old)."""
    backend = (backend or "auto").strip().lower()
    auto = backend == "auto"
    if not auto and backend not in BACKENDS:
        raise UserError(f"Unknown llama.cpp build type “{backend}”. Choose one of: {', '.join(BACKENDS)}.")
    first: Optional[_Choice] = None
    first_error: Optional[UserError] = None
    for cand in _backend_candidates(hw, platform) if auto else [backend]:
        first, error = _newest_with(releases, cand, hw, platform, machine)
        if first is not None:
            break
        log.info("%s build not usable: %s", cand, error.message if error else "")
        first_error = first_error or error
    if first is None:
        raise first_error or UserError("No llama.cpp build fits this computer.")
    plan = [first]
    if first.backend == "cuda":
        plan += _older_cuda(first, hw, platform, machine)
    if auto and first.backend in _GPU_DEVICE_NAMES:
        for fallback in ("vulkan", "cpu"):
            if fallback != first.backend:
                c, _ = _newest_with(releases, fallback, hw, platform, machine)
                if c is not None:
                    plan.append(c)
    return plan


def _newest_with(releases: list[Release], backend: str, hw: Hardware, platform: str,
                 machine: str) -> tuple[Optional[_Choice], Optional[UserError]]:
    """The build for ``backend`` from the newest release that has a usable one, else
    (None, the error for the newest release)."""
    first_error: Optional[UserError] = None
    for rel in releases:
        try:
            return _Choice(rel, *_select_concrete(rel, backend, hw, platform, machine)), None
        except UserError as e:
            first_error = first_error or e
    return None, first_error


def _older_cuda(chosen: _Choice, hw: Hardware, platform: str, machine: str) -> list[_Choice]:
    """The other CUDA builds of ``chosen.rel`` the driver can run, newest first
    (e.g. CUDA 12.4 after 13.5), as fallbacks."""
    os_key, arch = _require_supported(platform, machine)
    builds = _builds(chosen.rel, "cuda", os_key, arch)
    current = next((b for b in builds if b.asset is chosen.assets[0]), None)
    if current is None or not current.ver:
        return []
    rest = [b for b in builds if b.ver and b.ver[:2] < current.ver[:2]]
    out: list[_Choice] = []
    while rest:
        try:
            b = choose_cuda_build(rest, hw)
        except UserError:
            break
        if not b.ver:
            break
        try:
            out.append(_Choice(chosen.rel, *_cuda_assets(chosen.rel, b, os_key, arch)))
        except UserError:
            pass  # no CUDA runtime zip for this one
        rest = [x for x in rest if x.ver and x.ver[:2] < b.ver[:2]]
    return out


def _fallback_note(planned: _Choice, installed: _Choice) -> str:
    if installed.backend == "cpu":
        return ("llama.cpp couldn't use your graphics card on this PC, so Architect installed the CPU build: AI models "
                "run on the processor, which is much slower. Updating your graphics driver and then reinstalling "
                "llama.cpp in Settings may fix this.")
    return (f"Architect installed llama.cpp's {installed.label} build because the {planned.label} build couldn't use "
            "your graphics card on this PC. Updating your graphics driver and then reinstalling llama.cpp in "
            "Settings may let Architect use it.")


def _builds(rel: Release, backend: str, os_key: str, arch: str) -> list[_Build]:
    """The builds of ``rel`` for this backend, OS and processor, best first."""
    builds = [b for b in map(_parse_build, rel.assets)
              if b and b.os == os_key and b.arch == arch and b.backend == backend]
    # Prefer .tar.gz off Windows (keeps symlinks and permissions), .zip on Windows.
    pref = "zip" if os_key == "win" else "tar.gz"
    builds.sort(key=lambda b: (b.ver or (), b.ext == pref), reverse=True)
    return builds


def _select_concrete(rel: Release, backend: str, hw: Hardware, platform: str,
                     machine: str) -> tuple[str, list[Asset], str]:
    os_key, arch = _require_supported(platform, machine)
    name = _BACKEND_NAMES.get(backend, backend)
    builds = _builds(rel, backend, os_key, arch)
    if not builds:
        raise UserError(f"llama.cpp {rel.tag} has no {name} build for this computer. "
                        "Choose a different engine type in Settings.")
    if backend == "cuda":
        return _cuda_assets(rel, choose_cuda_build(builds, hw), os_key, arch)
    chosen = builds[0]
    if backend == "hip":
        label = f"AMD ROCm {_ver_text(chosen.ver)}".strip()
    elif backend == "cpu" and os_key == "macos":
        label = "Metal"
    else:
        label = name
    return backend, [chosen.asset], label


def _cuda_assets(rel: Release, chosen: _Build, os_key: str, arch: str) -> tuple[str, list[Asset], str]:
    label = f"CUDA {_ver_text(chosen.ver)}".strip()
    assets = [chosen.asset]
    if os_key == "win":
        cudart = _find_cudart(rel.assets, chosen.ver, arch)
        if cudart is None:
            raise UserError(f"llama.cpp {rel.tag} is missing the CUDA runtime files for its {label} build. "
                            "Choose the Vulkan engine in Settings, or try again after the next update.")
        assets.append(cudart)
    return "cuda", assets, label


def choose_cuda_build(builds: list[_Build], hw: Hardware) -> _Build:
    """Pick the CUDA build for the NVIDIA driver and GPUs in ``hw``.

    * Unknown driver -> the highest 12.x build.
    * CUDA 13 builds need every NVIDIA GPU at compute capability 7.5+ (known).
    * A build is usable if its CUDA version is <= the driver's, or - CUDA
      minor-version compatibility - has the same major version AND contains
      native code for every GPU (PTX-only GPUs need a driver at least as new
      as the build's toolkit to JIT-compile it).
    * The highest usable build wins; none -> UserError (driver too old).
    """
    versioned = sorted((b for b in builds if b.ver), key=lambda b: b.ver or (), reverse=True)
    if not versioned:
        return builds[0]
    nv = [g for g in (hw.get("gpus") or []) if isinstance(g, dict) and g.get("vendor") == "nvidia"]
    driver = max((v for v in (_ver_tuple(g.get("cuda")) for g in nv) if v), default=None)
    ccs = [_ver_tuple(g.get("computeCap")) for g in nv]
    if driver is None:
        older = [b for b in versioned if b.ver and b.ver[0] < 13]
        twelve = [b for b in older if b.ver and b.ver[0] == 12]
        return (twelve or older or versioned[-1:])[0]

    def usable(ver: tuple[int, ...]) -> bool:
        if ver[0] >= 13 and (not ccs or any(cc is None or cc < (7, 5) for cc in ccs)):
            return False
        if ver[:2] <= driver[:2]:
            return True
        return (ver[0] == driver[0] and bool(ccs)
                and all(cc is not None and _has_native_code(ver, cc) for cc in ccs))

    for b in versioned:
        if b.ver and usable(b.ver):
            return b
    raise UserError(f"Your NVIDIA driver (CUDA {_ver_text(driver)}) is too old for llama.cpp's CUDA builds. "
                    "Update the NVIDIA driver (nvidia.com/drivers or the NVIDIA app) and try again, "
                    "or choose the Vulkan engine in Settings.")


def _has_native_code(build: tuple[int, ...], cc: tuple[int, ...]) -> bool:
    """Whether llama.cpp's CUDA build has real (SASS) code for this GPU, per
    ggml-cuda's default architectures: 86-real always, 89-real from 11.8,
    120a-real from 12.8, 103-real and 121a-real from 12.9."""
    cc2 = tuple(cc[:2])
    if cc2[0] == 8 and cc2[1] >= 6:  # sm_86 code runs on 8.6, 8.7 and 8.9
        return True
    if build[:2] >= (12, 8) and cc2 == (12, 0):
        return True
    return build[:2] >= (12, 9) and (cc2 == (12, 1) or (cc2[0] == 10 and cc2[1] >= 3))


def _parse_assets(raw: Any) -> list[Asset]:
    """The usable assets of a GitHub release. Files still being uploaded (``state``
    other than "uploaded", e.g. "starter"/"open") or empty ones are left out."""
    out: list[Asset] = []
    if not isinstance(raw, list):
        return out
    for a in raw:
        if not isinstance(a, dict):
            continue
        name, url = a.get("name"), a.get("browser_download_url")
        if not isinstance(name, str) or not isinstance(url, str) or not url.startswith(("https://", "http://")):
            continue
        if "state" in a and a.get("state") != "uploaded":
            continue
        if a.get("size") == 0:
            continue
        size = a.get("size")
        size = size if isinstance(size, int) and not isinstance(size, bool) and size > 0 else 0
        digest = a.get("digest") if isinstance(a.get("digest"), str) else ""
        out.append(Asset(name, url, size, digest))
    return out


def _parse_build(asset: Asset) -> Optional[_Build]:
    m = _ASSET_RE.match(asset.name)
    if not m:
        return None
    variant = _variant(m.group("variant"))
    if variant is None:
        return None
    backend, ver = variant
    return _Build(asset, m.group("os"), m.group("arch"), backend, ver, m.group("ext"))


def _variant(variant: Optional[str]) -> Optional[tuple[str, Optional[tuple[int, ...]]]]:
    v = (variant or "cpu").lower()
    if v in ("cpu", "vulkan", "sycl"):
        return v, None
    m = re.fullmatch(r"cuda-(?:cu)?(\d+(?:\.\d+)+)", v)
    if m:
        return "cuda", _ver_tuple(m.group(1))
    m = re.fullmatch(r"(?:rocm|hip)-(\d+(?:\.\d+)+)", v)
    if m:
        return "hip", _ver_tuple(m.group(1))
    if v in ("hip", "rocm", "hip-radeon"):
        return "hip", None
    return None  # openvino, opencl-adreno, old avx2/noavx builds, ...


def _find_cudart(assets: list[Asset], ver: Optional[tuple[int, ...]], arch: str) -> Optional[Asset]:
    for a in assets:
        m = _CUDART_RE.match(a.name)
        if m and m.group("arch") == arch and (ver is None or _ver_tuple(m.group("ver")) == tuple(ver[:2])):
            return a
    return None


def _ver_tuple(s: Any) -> Optional[tuple[int, ...]]:
    m = re.fullmatch(r"(\d+(?:\.\d+)*)", str(s or "").strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def _ver_text(v: Optional[tuple[int, ...]]) -> str:
    return ".".join(str(x) for x in v) if v else ""


def _os_key(platform: str) -> Optional[str]:
    p = (platform or "").lower()
    if p.startswith("win"):
        return "win"
    if p.startswith("linux"):
        return "ubuntu"
    if p == "darwin":
        return "macos"
    return None


def _arch_key(machine: str) -> Optional[str]:
    m = (machine or "").lower()
    if m in ("amd64", "x86_64", "x64", "em64t", "intel64"):
        return "x64"
    if m in ("arm64", "aarch64", "armv8", "armv8l", "arm64e"):
        return "arm64"
    return None


def _require_supported(platform: str, machine: str) -> tuple[str, str]:
    os_key, arch = _os_key(platform), _arch_key(machine)
    if os_key is None:
        raise UserError("Architect can't install llama.cpp automatically on this operating system. "
                        "Install it yourself and choose “Custom” in Settings.")
    if arch is None:
        raise UserError(f"Architect can't install llama.cpp automatically on this kind of processor ({machine}). "
                        "Install it yourself and choose “Custom” in Settings.")
    return os_key, arch


def _github_error(status: int, headers: Mapping[str, str]) -> UserError:
    h = {str(k).lower(): str(v) for k, v in headers.items()}
    if status == 429 or (status == 403 and (h.get("x-ratelimit-remaining") == "0" or "retry-after" in h)):
        wait: Optional[float] = None
        if h.get("retry-after", "").isdigit():
            wait = float(h["retry-after"])
        elif h.get("x-ratelimit-reset", "").isdigit():
            wait = max(0.0, float(h["x-ratelimit-reset"]) - time.time())
        return UserError("GitHub limits how often a computer can look for llama.cpp downloads, and that limit "
                         f"was reached. Please try again {_human_wait(wait)}.", 429)
    if status == 403:
        return UserError("GitHub refused to list llama.cpp's downloads (HTTP 403). If you use a VPN or a work "
                         "network, try another connection.", 502)
    if status == 404:
        return UserError("Architect couldn't find llama.cpp's downloads on GitHub (HTTP 404). Please try again "
                         "later, or update Architect.", 502)
    return UserError(f"GitHub had a problem answering (HTTP {status}). Please try again in a few minutes.", 502)


def _download_error(status: int, headers: Mapping[str, str]) -> UserError:
    if status in (403, 429):
        return _github_error(status, headers)
    if status == 404:
        return UserError("The llama.cpp download link doesn't work any more (HTTP 404). Check for a newer "
                         "version and try again.", 502)
    return UserError(f"The llama.cpp download failed (HTTP {status}). Please try again in a few minutes.", 502)


def _human_wait(seconds: Optional[float]) -> str:
    if seconds is None:
        return "in about an hour"
    if seconds <= 90:
        return "in a minute or two"
    minutes = math.ceil(seconds / 60)
    if minutes < 60:
        return f"in about {minutes} minutes"
    return "in about an hour"


# ---------------------------------------------------------------------------
# Unpacking (runs in worker threads)
# ---------------------------------------------------------------------------


class _UnsafeArchive(Exception):
    """An archive member would land outside the target folder."""


class _BadBuild(Exception):
    """The archive unpacked fine but doesn't look like a llama.cpp build."""


def _unpack(files: list[Path], partial: Path, extra: Path, server_name: str) -> Path:
    """Unpack the main archive into ``partial`` (flattened), merge the others
    (the CUDA runtime) next to llama-server, return llama-server's path."""
    _rmtree_quiet(partial)
    _rmtree_quiet(extra)
    partial.mkdir(parents=True)
    extract_archive(files[0], partial)
    flatten(partial)
    server = _find_server(partial, server_name)
    if server is None:
        raise _BadBuild(f"The downloaded llama.cpp package doesn't contain {server_name}.")
    for f in files[1:]:
        extra.mkdir(parents=True)
        extract_archive(f, extra)
        flatten(extra)
        _merge_into(extra, server.parent)
        _rmtree_quiet(extra)
    if os.name != "nt":
        mode = server.stat().st_mode
        server.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH | stat.S_IRUSR)
    return server


def extract_archive(archive: Path, dest: Path) -> None:
    """Extract a .zip or .tar.gz into ``dest``, refusing anything that would
    land outside it (absolute paths, "..", drive letters, escaping links)."""
    if archive.name.lower().endswith(".zip"):
        _extract_zip(archive, dest)
    else:
        _extract_tar(archive, dest)


def _safe_relpath(name: str) -> Optional[PurePosixPath]:
    n = name.replace("\\", "/")
    if n.startswith("/") or re.match(r"^[A-Za-z]:", n):
        raise _UnsafeArchive(name)
    parts = [p for p in n.split("/") if p not in ("", ".")]
    if any(p == ".." or ":" in p for p in parts):
        raise _UnsafeArchive(name)
    return PurePosixPath(*parts) if parts else None


def _within(root: Path, target: Path) -> bool:
    try:
        target.relative_to(root)
        return True
    except ValueError:
        return False


def _extract_zip(archive: Path, dest: Path) -> None:
    root = dest.resolve()
    with zipfile.ZipFile(archive) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ARCHIVE_ENTRIES or sum(i.file_size for i in infos) > MAX_ARCHIVE_BYTES:
            raise _UnsafeArchive("archive too large")
        for info in infos:
            rel = _safe_relpath(info.filename)
            if rel is None:
                continue
            target = root.joinpath(*rel.parts)
            if not _within(root, target.resolve()):
                raise _UnsafeArchive(info.filename)
            mode = (info.external_attr >> 16) & 0xFFFF
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if stat.S_ISLNK(mode):
                link = zf.read(info).decode("utf-8", errors="replace")
                _safe_link(root, target, link)
                if os.name != "nt":
                    if target.is_symlink() or target.exists():
                        target.unlink()
                    os.symlink(link, target)
                continue
            if target.is_symlink():
                target.unlink()
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            if os.name != "nt" and mode & 0o111:
                target.chmod(0o755)


def _safe_link(root: Path, target: Path, link: str) -> None:
    if not link or link.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", link):
        raise _UnsafeArchive(f"{target.name} -> {link}")
    resolved = (target.parent / link.replace("\\", "/")).resolve()
    if not _within(root, resolved):
        raise _UnsafeArchive(f"{target.name} -> {link}")


def _extract_tar(archive: Path, dest: Path) -> None:
    root = dest.resolve()
    with tarfile.open(archive, "r:*") as tf:
        members = tf.getmembers()
        if len(members) > MAX_ARCHIVE_ENTRIES or sum(m.size for m in members) > MAX_ARCHIVE_BYTES:
            raise _UnsafeArchive("archive too large")
        safe: list[tarfile.TarInfo] = []
        for m in members:
            rel = _safe_relpath(m.name)
            if rel is None:
                continue
            target = root.joinpath(*rel.parts)
            if m.issym():
                _safe_link(root, target, m.linkname)
            elif m.islnk():
                link_rel = _safe_relpath(m.linkname)
                if link_rel is None:
                    raise _UnsafeArchive(m.name)
            elif not (m.isfile() or m.isdir()):
                continue  # devices, fifos: never needed
            safe.append(m)
        if hasattr(tarfile, "data_filter"):
            try:
                tf.extractall(root, members=safe, filter="data")
            except tarfile.FilterError as e:
                raise _UnsafeArchive(str(e)) from e
        else:  # Python < 3.10.12: the checks above are our filter
            tf.extractall(root, members=safe)


def flatten(dest: Path, max_levels: int = 3) -> None:
    """If ``dest`` holds a single folder (and nothing else), move that folder's
    contents up. Repeats for nested single folders (e.g. ``build/bin``)."""
    for _ in range(max_levels):
        entries = [e for e in dest.iterdir() if e.name != "__MACOSX"]
        if len(entries) != 1 or not entries[0].is_dir() or entries[0].is_symlink():
            return
        for e in dest.iterdir():
            if e.name == "__MACOSX":
                _rmtree_quiet(e)
        inner = dest / f".flatten-{os.getpid()}-{time.monotonic_ns()}"
        _rename_retry(entries[0], inner)
        for child in inner.iterdir():
            _rename_retry(child, dest / child.name)
        inner.rmdir()


def _merge_into(src: Path, dst: Path) -> None:
    for child in src.iterdir():
        target = dst / child.name
        if child.is_dir() and not child.is_symlink() and target.is_dir() and not target.is_symlink():
            _merge_into(child, target)
            continue
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        elif target.exists() or target.is_symlink():
            target.unlink()
        # Just unpacked: an antivirus scanner may still hold it (cublasLt64_13.dll is ~500 MB).
        _rename_retry(child, target, attempts=20)


def _verify_digest(path: Path, asset: Asset) -> None:
    algo, _, expected = (asset.digest or "").partition(":")
    if algo.lower() != "sha256" or not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
        return
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    if h.hexdigest().lower() != expected.lower():
        _unlink_quiet(path)
        raise UserError("The llama.cpp download was damaged on the way (its checksum didn't match). "
                        "Please try again.", 502)


def _activate(partial: Path, final: Path) -> None:
    """Swap ``partial`` into ``final``; an existing ``final`` is moved away first
    and restored if the swap fails."""
    old: Optional[Path] = None
    if final.exists():
        old = final.with_name(f"{final.name}.old-{time.time_ns()}")
        _rename_retry(final, old)
    try:
        _rename_retry(partial, final)
    except OSError:
        if old is not None:
            try:
                _rename_retry(old, final)
            except OSError:
                log.error("could not restore %s from %s", final, old)
        raise
    if old is not None:
        _rmtree_quiet(old)


def _rename_retry(src: Path, dst: Path, attempts: int = 10) -> None:
    """os.replace, retried briefly: on Windows antivirus scanners hold new files open."""
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.05 * (i + 1))


def _remove_tree(path: Path) -> None:
    """Delete a build folder. Rename first: on Windows that fails while the
    build is running, so a build in use is never half-deleted."""
    trash = path.with_name(f"{path.name}.trash-{time.time_ns()}")
    try:
        os.rename(path, trash)
    except OSError as e:
        log.info("not removing %s (in use?): %r", path, e)
        return
    _rmtree_quiet(trash)


def _rmtree_quiet(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        _unlink_quiet(path)
    elif path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        log.info("could not delete %s: %r", path, e)


def _remove_files(files: Iterable[Path]) -> None:
    for f in files:
        _unlink_quiet(f)


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _mb(n: int) -> int:
    return int(round(n / MiB))


class _Reporter:
    """Calls the progress callback at most ~4 times a second (plus forced
    updates) and never lets a broken callback break the install."""

    def __init__(self, fn: Optional[ProgressFn]):
        self.fn = fn
        self._last = 0.0
        self._total = 0

    def __call__(self, done: int, total: int, message: str, force: bool = False) -> None:
        self._total = total or self._total
        now = time.monotonic()
        if self.fn is None or (not force and now - self._last < 0.25):
            return
        self._last = now
        try:
            self.fn(done, total, message)
        except Exception:  # noqa: BLE001
            log.warning("progress callback failed", exc_info=True)

    def final(self, message: str, total: Optional[int] = None) -> None:
        t = self._total if total is None else total
        self(t, t, message, force=True)


def _default_session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(trust_env=True)


# ---------------------------------------------------------------------------
# Running llama-server
# ---------------------------------------------------------------------------


def server_binary_name() -> str:
    """"llama-server.exe" on Windows, "llama-server" elsewhere."""
    return _server_name(sys.platform)


def _server_name(platform: str) -> str:
    return "llama-server.exe" if (platform or "").startswith("win") else "llama-server"


def _find_server(folder: Path, name: str, max_depth: int = 3) -> Optional[Path]:
    """llama-server in ``folder`` itself, else the shallowest match a few levels down."""
    direct = folder / name
    if direct.is_file():
        return direct
    if not folder.is_dir():
        return None
    base_depth = len(folder.parts)
    best: Optional[Path] = None
    for dirpath, dirnames, filenames in os.walk(folder):
        depth = len(Path(dirpath).parts) - base_depth
        if depth >= max_depth:
            dirnames[:] = []
        dirnames.sort()
        if name in filenames:
            cand = Path(dirpath) / name
            if best is None or len(cand.parts) < len(best.parts):
                best = cand
    return best


def find_existing() -> list[Path]:
    """llama-server binaries already on this PC: PATH, winget's package folder,
    C:\\llama.cpp and ~\\llama.cpp (plus their usual build sub-folders).
    Blocking (file system checks): call it with ``asyncio.to_thread``."""
    name = server_binary_name()
    cands: list[Path] = []
    for n in (name, "llama-server"):
        found = shutil.which(n)
        if found:
            cands.append(Path(found))
    roots: list[Path] = [Path.home() / "llama.cpp"]
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            winget = Path(local) / "Microsoft" / "WinGet"
            cands.append(winget / "Links" / name)
            try:
                roots += sorted((winget / "Packages").glob("ggml.llamacpp_*"))
            except OSError:
                pass
        drive = os.environ.get("SYSTEMDRIVE") or "C:"
        roots += [Path(drive + "\\") / "llama.cpp",
                  Path(os.environ.get("PROGRAMFILES") or r"C:\Program Files") / "llama.cpp"]
    else:
        roots += [Path("/usr/local/bin"), Path("/opt/homebrew/bin")]
    for r in roots:
        for sub in ("", "bin", "build/bin", "build/bin/Release"):
            cands.append(r / sub / name if sub else r / name)
    out: list[Path] = []
    seen: set[str] = set()
    for c in cands:
        try:
            if not c.is_file():
                continue
            if os.name != "nt" and not os.access(c, os.X_OK):
                continue
            key = os.path.normcase(str(c.resolve()))
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out


def vc_runtime_ok() -> bool:
    """Windows: whether the Microsoft Visual C++ runtime llama.cpp needs is
    installed (vcruntime140.dll, vcruntime140_1.dll, msvcp140.dll in System32).
    Always True elsewhere."""
    if sys.platform != "win32":
        return True
    system32 = Path(os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or r"C:\Windows") / "System32"
    return all((system32 / dll).is_file() for dll in ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll"))


def vc_redist_url(machine: str = _platform.machine()) -> str:
    """The Visual C++ runtime installer for this processor."""
    return VC_REDIST_URL_ARM64 if _arch_key(machine) == "arm64" else VC_REDIST_URL


async def version(server_path: Path) -> str:
    """The build tag of a llama-server ("version: 1.1.1-dev (build 12977, commit abc)" -> "b12977";
    older builds: "version: 12939 (abc)" -> "b12939").
    Raises UserError (plain English) when it can't be started or answered oddly."""
    code, out = await _run_server(server_path, "--version")
    found = parse_version_output(out)
    if found:
        return found
    raise UserError(_start_failure_message(code, out))


async def list_devices(server_path: Path) -> list[str]:
    """The devices llama.cpp can use (``--list-devices``), e.g.
    ["CUDA0: NVIDIA GeForce RTX 4070 (12281 MiB, 11000 MiB free)"]; [] for
    "(none)" or when llama-server can't be run."""
    try:
        _, out = await _run_server(server_path, "--list-devices")
    except UserError as e:
        log.info("llama-server --list-devices failed: %s", e.message)
        return []
    return parse_list_devices(out)


async def _probe_devices(server_path: Path) -> Optional[list[str]]:
    """``--list-devices`` as a list ([] when llama.cpp says "(none)"), or None when
    the answer can't be told (didn't run, timed out, unexpected output)."""
    try:
        _, out = await _run_server(server_path, "--list-devices")
    except UserError as e:
        log.info("llama-server --list-devices failed: %s", e.message)
        return None
    devices = parse_list_devices(out)
    if devices:
        return devices
    lines = (out or "").splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip().lower().startswith("available devices")), None)
    if start is not None and any(line.strip().lower() == "(none)" for line in lines[start + 1:]):
        return []
    log.info("unexpected llama-server --list-devices output: %s", (out or "")[-300:])
    return None


async def _sees_gpu(server_path: Path, backend: str) -> bool:
    """False when a graphics card build demonstrably runs without its graphics card
    (e.g. ggml-cuda.dll failed to load, so llama.cpp silently uses the CPU). True for
    other builds and when it can't be told."""
    names = _GPU_DEVICE_NAMES.get(backend)
    if not names:
        return True
    devices = await _probe_devices(server_path)
    if devices is None:
        return True
    pattern = re.compile(r"^(?:" + "|".join(map(re.escape, names)) + r")\d*\s*:", re.IGNORECASE)
    ok = any(pattern.match(d) for d in devices)
    log.info("llama.cpp %s build devices: %s", backend, devices or "(none)")
    return ok


async def supports_router(server_path: Path) -> bool:
    """Whether this llama-server has router mode (``--help`` mentions --models-preset)."""
    try:
        _, out = await _run_server(server_path, "--help")
    except UserError as e:
        log.info("llama-server --help failed: %s", e.message)
        return False
    return "--models-preset" in out


def parse_version_output(text: str) -> str:
    """The build tag ("b12977") from ``llama-server --version``; "" if there is none.

    Current builds print ``version: 1.1.1-dev (build 12977, commit abc1234)`` (the first number
    is llama.cpp's own version, not the build), older ones ``version: 12939 (abc1234)``."""
    text = text or ""
    m = re.search(r"^\s*version:[^\n(]*\(build\s+(\d+)\b", text, re.MULTILINE | re.IGNORECASE)
    if m is None:
        m = re.search(r"^\s*version:\s*b?(\d+)\s*(?:\(|$)", text, re.MULTILINE | re.IGNORECASE)
    return f"b{m.group(1)}" if m else ""


def parse_list_devices(text: str) -> list[str]:
    lines = (text or "").splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip().lower().startswith("available devices")), None)
    if start is None:
        return []
    out: list[str] = []
    for line in lines[start + 1:]:
        s = line.strip()
        if not s:
            if out:
                break
            continue
        if s.lower() == "(none)":
            break
        if not re.match(r"^\s+\S+:\s+\S", line):
            break
        out.append(s)
    return out


async def _run_server(server_path: Path, *args: str, timeout: Optional[float] = None) -> tuple[int, str]:
    p = Path(server_path)
    timeout = RUN_TIMEOUT if timeout is None else timeout
    if not await asyncio.to_thread(p.is_file):
        raise UserError(f"llama-server wasn't found at {p}. Reinstall llama.cpp from Settings.", 404)
    env = {k: v for k, v in os.environ.items() if k.upper() != GITHUB_TOKEN_ENV}  # (it's not llama.cpp's)
    try:
        return await procutil.run_async([str(p), *args], timeout=timeout, cwd=str(p.parent), env=env)
    except asyncio.TimeoutError as e:
        raise UserError("llama.cpp took too long to answer. Your antivirus may be scanning it; wait a "
                        "minute and try again.", 504) from e
    except PermissionError as e:
        raise UserError(f"Architect isn't allowed to run {p.name}. Check that your antivirus hasn't blocked "
                        "it, then try again.", 403) from e
    except OSError as e:
        if getattr(e, "winerror", None) == 225:  # ERROR_VIRUS_INFECTED: blocked by the antivirus
            raise UserError("Your antivirus blocked llama.cpp. Allow llama-server in your antivirus "
                            "settings, then try again.", 403) from e
        raise UserError(f"llama.cpp couldn't be started ({e.strerror or e}). Reinstall it from Settings.",
                        500) from e


def _start_failure_message(code: int, output: str) -> str:
    status = code & 0xFFFFFFFF
    if sys.platform == "win32" and status in _DLL_ERRORS:
        if not vc_runtime_ok():
            return ("llama.cpp needs the Microsoft Visual C++ Redistributable, which isn't installed on this "
                    f"PC. Download it from {vc_redist_url()}, install it, then try again.")
        return ("llama.cpp couldn't start because a file it needs is missing. Reinstall llama.cpp from "
                "Settings, or update your graphics driver.")
    if sys.platform == "win32" and status == _BAD_IMAGE:
        return "This llama.cpp build doesn't fit this PC's processor or is damaged. Reinstall it from Settings."
    if status == _ILLEGAL_INSTRUCTION or code == -4:  # Windows status / Linux SIGILL
        return "This llama.cpp build doesn't support your processor. Choose the CPU engine in Settings."
    lines = [ln.strip() for ln in (output or "").splitlines() if ln.strip()]
    errors = [ln for ln in lines if re.search(r"error|fail|cannot|can't|not found|exception", ln, re.IGNORECASE)]
    last = (errors or lines or [""])[-1]
    detail = f" It said: “{last[:200]}”" if last else ""
    return f"llama.cpp didn't start properly (exit code {code}).{detail}"
