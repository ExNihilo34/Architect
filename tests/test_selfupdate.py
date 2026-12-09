"""Architect updating itself (architect/selfupdate.py), against a stand-in for GitHub on this machine:
the check, the download with its three checks, starting Setup, what the next start finds, going
back, and the app's loop that installs an update once Architect has nothing to do."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from architect import selfupdate
from architect.schema import UserError

INSTALLER = b"MZ" + b"\x00setup" * 40_000  # ~280 KB: several chunks
OLD_INSTALLER = b"MZ-old" * 1000


def gh_release(version: str, *, base: str, data: bytes = INSTALLER, sums: str | None = None, draft: bool = False,
               prerelease: bool = False, digest: str | None = None, tag: str | None = None,
               installer: bool = True, platform: str = "win32") -> dict[str, Any]:
    name = selfupdate.installer_name(version, platform)
    sha = hashlib.sha256(data).hexdigest()
    assets = []
    if installer:
        assets.append({"name": name, "browser_download_url": f"{base}/dl/{version}/{name}", "size": len(data),
                       "digest": digest if digest is not None else f"sha256:{sha}"})
    assets.append({"name": f"Architect-v{version}-portable.zip", "browser_download_url": f"{base}/dl/zip",
                   "size": 10})
    if sums is not False:
        assets.append({"name": "SHA256SUMS.txt", "browser_download_url": f"{base}/dl/{version}/SHA256SUMS.txt",
                       "size": 100})
    return {"tag_name": tag or f"v{version}", "draft": draft, "prerelease": prerelease,
            "html_url": f"https://github.com/ExNihilo34/Architect/releases/tag/v{version}",
            "published_at": "2026-12-09T03:00:00Z", "body": f"## Architect {version}\n\n- New things",
            "assets": assets, "_data": data,
            "_sums": sums if sums is not None else f"{sha}  {name}\n{'0' * 64}  Architect-v{version}-portable.zip\n"}


class FakeGitHub:
    def __init__(self) -> None:
        self.releases: list[dict[str, Any]] = []
        self.list_calls: list[dict[str, str]] = []
        self.downloads: list[tuple[str, str]] = []  # (name, Range header)
        self.status = 200
        self.cut_after: int | None = None  # bytes: the first installer download stops there
        self.base = ""

    def app(self) -> web.Application:
        a = web.Application()
        a.router.add_get("/repos/ExNihilo34/Architect/releases", self.list)
        a.router.add_get("/repos/ExNihilo34/Architect/releases/tags/{tag}", self.by_tag)
        a.router.add_get("/dl/{version}/{name}", self.download)
        return a

    def public(self) -> list[dict[str, Any]]:
        return [{k: v for k, v in r.items() if not k.startswith("_")} for r in self.releases]

    async def list(self, request: web.Request) -> web.StreamResponse:
        self.list_calls.append(dict(request.headers))
        if self.status != 200:
            return web.Response(status=self.status)
        body = json.dumps(self.public())
        etag = '"' + hashlib.sha1(body.encode()).hexdigest() + '"'
        if request.headers.get("If-None-Match") == etag:
            return web.Response(status=304)
        return web.Response(text=body, content_type="application/json", headers={"ETag": etag})

    async def by_tag(self, request: web.Request) -> web.StreamResponse:
        for r, pub in zip(self.releases, self.public(), strict=True):
            if r["tag_name"] == request.match_info["tag"]:
                return web.json_response(pub)
        return web.Response(status=404)

    async def download(self, request: web.Request) -> web.StreamResponse:
        version, name = request.match_info["version"], request.match_info["name"]
        self.downloads.append((name, request.headers.get("Range", "")))
        rel = next((r for r in self.releases if r["tag_name"].lstrip("v") == version), None)
        if rel is None:
            return web.Response(status=404)
        if name == "SHA256SUMS.txt":
            return web.Response(text=rel["_sums"])
        data: bytes = rel["_data"]
        start = 0
        rng = request.headers.get("Range", "")
        if rng.startswith("bytes="):
            start = int(rng[6:].split("-")[0])
        resp = web.StreamResponse(status=206 if start else 200)
        resp.content_length = len(data) - start
        if start:
            resp.headers["Content-Range"] = f"bytes {start}-{len(data) - 1}/{len(data)}"
        await resp.prepare(request)
        body = data[start:]
        if self.cut_after is not None:
            cut, self.cut_after = self.cut_after, None
            await resp.write(body[:cut])
            await asyncio.sleep(0.3)  # (so the client has read what came before the drop)
            request.transport.close()  # the connection drops half way
            return resp
        await resp.write(body)
        await resp.write_eof()
        return resp


@pytest.fixture
async def github():
    gh = FakeGitHub()
    runner = web.AppRunner(gh.app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    gh.base = f"http://127.0.0.1:{runner.addresses[0][1]}"
    yield gh
    await runner.cleanup()


def make_updater(tmp_path: Path, gh: FakeGitHub, *, current: str = "2.1.1", can_install: bool = True,
                 launched: list | None = None, platform: str = "win32",
                 quit_app: Any = None) -> selfupdate.AppUpdater:
    """An updater for a Windows PC (the default) or a Mac (platform="darwin"), whatever runs the tests."""
    calls = launched if launched is not None else []

    def launcher(path: Path, log: Path, relaunch: str) -> None:
        calls.append((path, log, relaunch, path.read_bytes()))

    up = selfupdate.AppUpdater(tmp_path / "data", tmp_path / "data" / "logs", current=current, api_base=gh.base,
                               can_install=can_install, launcher=launcher, trusted_hosts=None, platform=platform,
                               quit_app=quit_app)
    up.retry_delay = 0.01
    return up


# ---------------------------------------------------------------------------
# Versions, releases, checksums
# ---------------------------------------------------------------------------


def test_versions_and_which_releases_count():
    assert selfupdate.parse_version("v2.1.0") == (2, 1, 0) == selfupdate.parse_version("2.1.0")
    for bad in ("Architect", "b12939", "v2.1", "2.1.0-beta", None, 2):
        assert selfupdate.parse_version(bad) is None
    assert (2, 10, 0) > (2, 9, 9)  # compared as numbers, not text
    base = "https://github.com"
    data = [gh_release("2.1.0", base=base), gh_release("2.10.0", base=base, draft=True),
            gh_release("2.3.0", base=base, prerelease=True), gh_release("9.9.9", base=base, tag="Architect"),
            gh_release("2.2.0", base=base), {"tag_name": "v3.0.0", "draft": False}]
    for d in data:
        d.pop("_data", None), d.pop("_sums", None)
    found = selfupdate.releases_from_github(data, "win32")
    assert [r.version for r in found] == ["3.0.0", "2.2.0", "2.1.0"]  # drafts, pre-releases, "Architect": out
    assert found[0].installer is None and found[1].installer.name == "Architect-Setup-v2.2.0.exe"
    assert found[1].sums.name == "SHA256SUMS.txt" and found[1].installer.digest.startswith("sha256:")
    with pytest.raises(ValueError):
        selfupdate.releases_from_github({"message": "Not Found"})
    rel = found[1]
    assert selfupdate.Release.from_json(rel.to_json()) == rel


def test_sha256sums_lines():
    a, b = "a" * 64, "B" * 64
    text = f"{a}  Architect-Setup-v2.2.0.exe\n{b} *Architect-v2.2.0-portable.zip\nnot a line\n{'c' * 10}  short\n"
    assert selfupdate.parse_sums(text) == {"Architect-Setup-v2.2.0.exe": a, "Architect-v2.2.0-portable.zip": b.lower()}


def test_only_github_hosts_are_trusted():
    t = selfupdate.TRUSTED_HOSTS
    assert selfupdate._host_ok("https://github.com/ExNihilo34/Architect/releases/download/v2.2.0/x.exe", t)
    assert selfupdate._host_ok("https://objects.githubusercontent.com/github-production-release-asset/x", t)
    assert selfupdate._host_ok("https://release-assets.githubusercontent.com/x", t)
    for bad in ("http://github.com/x", "https://github.com.evil.example/x", "https://evilgithub.com/x",
                "https://example.com/github.com", "file:///C:/x.exe"):
        assert not selfupdate._host_ok(bad, t), bad


# ---------------------------------------------------------------------------
# Check
# ---------------------------------------------------------------------------


async def test_check_finds_a_newer_version_and_remembers_it(tmp_path, github):
    github.releases = [gh_release("2.1.1", base=github.base), gh_release("2.2.0", base=github.base)]
    up = make_updater(tmp_path, github)
    assert up.status()["state"] == "current"
    rel = await up.check()
    assert rel is not None and rel.version == "2.2.0" and "New things" in rel.notes
    st = up.status()
    assert st["state"] == "available" and st["latest"] == "2.2.0" and st["current"] == "2.1.1" and st["checkedAt"]
    assert "notes" not in st  # the status goes out with every change: the notes only with GET
    info = up.info()
    assert info["notes"].startswith("## Architect 2.2.0") and info["url"].endswith("/v2.2.0")
    assert info["size"] == len(INSTALLER)
    # Remembered across a restart, and asked again with the ETag (GitHub answers 304 for free).
    again = make_updater(tmp_path, github)
    assert again.status()["latest"] == "2.2.0"
    assert (await again.check()).version == "2.2.0"
    assert github.list_calls[-1].get("If-None-Match")
    assert github.list_calls[0]["User-Agent"].startswith("Architect/")


async def test_check_ignores_older_and_equal_versions(tmp_path, github):
    github.releases = [gh_release("2.1.0", base=github.base), gh_release("2.1.1", base=github.base)]
    up = make_updater(tmp_path, github)
    assert await up.check() is None
    assert up.status()["state"] == "current" and "latest" not in up.status()
    # The running Architect is newer than every release (a build being tested): nothing either.
    assert await make_updater(tmp_path / "b", github, current="2.2.0").check() is None


async def test_a_failed_check_is_explained_and_keeps_what_was_known(tmp_path, github):
    github.releases = [gh_release("2.2.0", base=github.base)]
    up = make_updater(tmp_path, github)
    await up.check()
    github.status = 403
    rel = await up.check()
    assert rel is not None and rel.version == "2.2.0"
    assert up.status()["message"] == selfupdate.MSG_RATE_LIMIT and up.status()["state"] == "available"
    github.status = 200
    await up.check()
    assert "message" not in up.status()
    offline = selfupdate.AppUpdater(tmp_path / "c", tmp_path / "c", api_base="http://127.0.0.1:9", can_install=True,
                                    trusted_hosts=None)
    assert await offline.check() is None
    assert offline.status()["message"] == selfupdate.MSG_OFFLINE


async def test_running_from_source_only_tells(tmp_path, github):
    github.releases = [gh_release("2.2.0", base=github.base)]
    up = make_updater(tmp_path, github, can_install=False)
    await up.check()
    st = up.status()
    assert st["state"] == "available" and st["canInstall"] is False and st["message"] == selfupdate.MSG_SOURCE
    with pytest.raises(UserError) as e:
        await up.install()
    assert e.value.message == selfupdate.MSG_SOURCE


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------


async def test_download_checks_the_installer_and_resumes(tmp_path, github):
    github.releases = [gh_release("2.2.0", base=github.base)]
    github.cut_after = 100_000
    seen: list[str] = []
    up = make_updater(tmp_path, github)
    up._on_change = lambda: seen.append(up.status()["state"])
    await up.check()
    path = await up.download()
    assert path.read_bytes() == INSTALLER and path.name == "Architect-Setup-v2.2.0.exe"
    ranges = [r for n, r in github.downloads if n.endswith(".exe")]
    assert ranges[0] == "" and ranges[1] == "bytes=100000-"  # continued where it stopped
    assert "downloading" in seen and up.status()["state"] == "ready"
    assert not list(path.parent.glob("*.part"))
    # Already there and checked: not downloaded again.
    n = len(github.downloads)
    assert await up.download() == path and len(github.downloads) == n


@pytest.mark.parametrize("how", ["sums", "github-digest"])
async def test_a_damaged_download_is_deleted_and_never_run(tmp_path, github, how):
    if how == "sums":
        rel = gh_release("2.2.0", base=github.base, sums=f"{'0' * 64}  Architect-Setup-v2.2.0.exe\n")
    else:
        rel = gh_release("2.2.0", base=github.base, digest="sha256:" + "1" * 64)
    github.releases = [rel]
    launched: list = []
    up = make_updater(tmp_path, github, launched=launched)
    await up.check()
    with pytest.raises(UserError) as e:
        await up.install()
    assert e.value.message == selfupdate.MSG_DAMAGED and up.status()["message"] == selfupdate.MSG_DAMAGED
    assert launched == [] and not list((tmp_path / "data" / "updates").glob("*.exe"))
    assert up.status()["state"] == "available"


async def test_no_checksum_file_means_no_automatic_install(tmp_path, github):
    github.releases = [gh_release("2.2.0", base=github.base, sums=False)]
    up = make_updater(tmp_path, github)
    await up.check()
    with pytest.raises(UserError) as e:
        await up.download()
    assert e.value.message == selfupdate.MSG_NO_SUMS
    github.releases = [gh_release("2.2.0", base=github.base, installer=False)]
    up2 = make_updater(tmp_path / "b", github)
    await up2.check()
    with pytest.raises(UserError) as e:
        await up2.download()
    assert e.value.message == selfupdate.MSG_NO_INSTALLER


async def test_files_from_other_hosts_are_refused(tmp_path, github):
    github.releases = [gh_release("2.2.0", base=github.base)]
    up = make_updater(tmp_path, github)
    await up.check()
    up.trusted_hosts = selfupdate.TRUSTED_HOSTS  # the stand-in GitHub is on 127.0.0.1
    with pytest.raises(UserError):
        await up.download()
    assert not [n for n, _ in github.downloads]


# ---------------------------------------------------------------------------
# Install, the next start, going back
# ---------------------------------------------------------------------------


async def test_install_starts_setup_and_the_next_start_sees_the_result(tmp_path, github):
    github.releases = [gh_release("2.1.0", base=github.base, data=OLD_INSTALLER),
                       gh_release("2.2.0", base=github.base)]
    launched: list = []
    up = make_updater(tmp_path, github, launched=launched)
    await up.check()
    await up.install(relaunch="tray")
    path, log, relaunch, data = launched[0]
    assert data == INSTALLER and relaunch == "tray" and log.name == selfupdate.INSTALL_LOG
    assert up.status()["state"] == "installing"
    pending = json.loads((tmp_path / "data" / "update.json").read_text())["pending"]
    assert pending["from"] == "2.1.1" and pending["to"] == "2.2.0" and pending["kind"] == "update"

    # Setup did its work: the new Architect starts.
    new = make_updater(tmp_path, github, current="2.2.0")
    new.startup()
    st = new.status()
    assert st["state"] == "current" and st["updatedFrom"] == "2.1.1" and st["updateKind"] == "update"
    assert "message" not in st and not (tmp_path / "data" / "updates" / path.name).exists()


async def test_an_update_that_didnt_arrive_is_reported(tmp_path, github):
    github.releases = [gh_release("2.2.0", base=github.base)]
    up = make_updater(tmp_path, github)
    await up.check()
    await up.install()
    # The old Architect starts again right away (Setup may still be at work): no verdict yet.
    again = make_updater(tmp_path, github)
    again.startup()
    assert "message" not in again.status()
    # Much later, still the old version: Setup failed (and put the old files back).
    state = json.loads((tmp_path / "data" / "update.json").read_text())
    state["pending"]["at"] = time.time() - selfupdate.PENDING_GRACE_SECONDS - 1
    (tmp_path / "data" / "update.json").write_text(json.dumps(state))
    later = make_updater(tmp_path, github)
    later.startup()
    msg = later.status()["message"]
    assert "didn't finish" in msg and "2.1.1 is still installed" in msg and selfupdate.INSTALL_LOG in msg


async def test_a_file_changed_after_its_check_is_not_run(tmp_path, github):
    github.releases = [gh_release("2.2.0", base=github.base)]
    launched: list = []
    up = make_updater(tmp_path, github, launched=launched)
    await up.check()
    path = await up.download()
    path.write_bytes(b"MZ" + b"\x00" * (len(INSTALLER) - 2))  # same size, other content
    with pytest.raises(UserError):
        await up.install()
    assert launched == [] and not path.exists()


async def test_setup_that_cant_start_is_explained(tmp_path, github):
    github.releases = [gh_release("2.2.0", base=github.base)]
    up = make_updater(tmp_path, github)

    def broken(*_: Any) -> None:
        raise PermissionError(13, "Access is denied")
    up._launcher = broken
    await up.check()
    with pytest.raises(UserError) as e:
        await up.install()
    assert "Access is denied" in e.value.message and "pending" not in up._state
    assert up.status()["state"] == "ready"


async def test_going_back_installs_the_previous_version_and_skips_the_newer(tmp_path, github):
    github.releases = [gh_release("2.1.1", base=github.base, data=OLD_INSTALLER),
                       gh_release("2.2.0", base=github.base)]
    up = make_updater(tmp_path, github)
    await up.check()
    await up.install()
    launched: list = []
    new = make_updater(tmp_path, github, current="2.2.0", launched=launched)
    new.startup()
    assert await new.rollback() == "2.1.1"
    assert launched[0][3] == OLD_INSTALLER and launched[0][2] == "window"
    # Back on 2.1.1: 2.2.0 is still offered, but marked skipped (not installed automatically).
    old = make_updater(tmp_path, github, current="2.1.1")
    old.startup()
    await old.check()
    st = old.status()
    assert st["latest"] == "2.2.0" and st["skipped"] is True and st["updateKind"] == "rollback"
    old.unskip("2.2.0")
    assert "skipped" not in old.status()
    with pytest.raises(UserError):
        await make_updater(tmp_path / "fresh", github).rollback()  # never updated: nowhere to go back to


# ---------------------------------------------------------------------------
# The app: settings, the loop, status
# ---------------------------------------------------------------------------


@pytest.fixture
async def app_with_updates(tmp_path, github):
    from architect.app import App
    from architect.config import Paths

    from tests.test_llamasrv import free_port

    app = App(Paths.at(tmp_path / "home"), headless=True, port=free_port())
    app.loop = asyncio.get_running_loop()
    launched: list = []
    app.updater = make_updater(tmp_path / "home", github, launched=launched)
    app.updater._on_change = app._emit
    app.launched = launched
    yield app
    for t in list(app._tasks):
        t.cancel()
    if app._emit_handle is not None:
        app._emit_handle.cancel()


async def test_automatic_mode_installs_once_architect_has_been_quiet(app_with_updates, github):
    app = app_with_updates
    github.releases = [gh_release("2.2.0", base=github.base)]
    assert app.settings()["appUpdates"] == "auto"
    t0 = time.time()
    await app._app_update_round(t0)  # looks, downloads, starts counting the quiet time
    assert app.status()["appUpdate"]["state"] == "ready" and app.launched == []
    app.chat_manager._gens["c1"] = object()  # a reply is being written: start counting again
    await app._app_update_round(t0 + 60)
    assert app._app_update_quiet_since is None
    del app.chat_manager._gens["c1"]
    await app._app_update_round(t0 + 120)
    await app._app_update_round(t0 + 120 + 300)
    assert app.launched == []
    await app._app_update_round(t0 + 120 + 600)
    assert len(app.launched) == 1 and app.launched[0][2] == "tray"  # quietly, next to the clock
    assert app.status()["appUpdate"]["state"] == "installing"
    assert "appUpdate" in app.status()["features"]


async def test_ask_mode_downloads_but_never_installs_and_off_doesnt_look(app_with_updates, github):
    app = app_with_updates
    github.releases = [gh_release("2.2.0", base=github.base)]
    await app.update_settings({"appUpdates": "off"})
    await app._app_update_round(time.time())
    assert github.list_calls == [] and app.status()["appUpdate"]["mode"] == "off"
    await app.update_settings({"appUpdates": "ask"})
    t0 = time.time()
    for i in range(15):
        await app._app_update_round(t0 + i * 60)
    assert app.launched == [] and app.status()["appUpdate"]["state"] == "ready"  # one click away
    assert len(github.list_calls) == 1  # asked once; the next look is hours away
    with pytest.raises(UserError):
        await app.update_settings({"appUpdates": "sometimes"})
    await app.install_app_update()  # the owner clicks "Install and restart"
    assert app.launched[0][2] == "window"


async def test_a_skipped_version_waits_for_the_owner(app_with_updates, github):
    app = app_with_updates
    github.releases = [gh_release("2.2.0", base=github.base)]
    await app.check_app_update()
    app.skip_app_update("2.2.0")
    t0 = time.time()
    for i in range(15):
        await app._app_update_round(t0 + i * 60)
    assert app.launched == [] and app.app_update()["skipped"] is True
    await app.install_app_update()
    assert len(app.launched) == 1 and "skipped" not in app.app_update()


def test_only_an_installed_architect_exe_installs_updates(tmp_path, monkeypatch):
    exe = tmp_path / "Architect" / "Architect.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(selfupdate.sys, "platform", "win32")
    monkeypatch.setattr(selfupdate.sys, "executable", str(exe))
    monkeypatch.setattr(selfupdate.sys, "frozen", True, raising=False)
    assert not selfupdate.can_install_here() and selfupdate.is_portable()  # the portable zip
    (exe.parent / "unins000.exe").write_bytes(b"MZ")
    assert selfupdate.can_install_here() and not selfupdate.is_portable()  # put there by Setup
    monkeypatch.delattr(selfupdate.sys, "frozen")
    assert not selfupdate.can_install_here() and not selfupdate.is_portable()  # from source


async def test_a_failed_download_waits_before_trying_again(app_with_updates, github):
    app = app_with_updates
    github.releases = [gh_release("2.2.0", base=github.base, sums=f"{'0' * 64}  Architect-Setup-v2.2.0.exe\n")]
    t0 = time.time()
    await app._app_update_round(t0)
    tries = len([n for n, _ in github.downloads if n.endswith(".exe")])
    assert tries == 1 and app.status()["appUpdate"]["message"] == selfupdate.MSG_DAMAGED
    for i in range(1, 20):
        await app._app_update_round(t0 + i * 60)
    assert len([n for n, _ in github.downloads if n.endswith(".exe")]) == 1
    await app._app_update_round(t0 + 31 * 60)
    assert len([n for n, _ in github.downloads if n.endswith(".exe")]) == 2


async def test_an_install_that_failed_is_not_retried_by_itself_for_a_day(app_with_updates, github, tmp_path):
    app = app_with_updates
    github.releases = [gh_release("2.2.0", base=github.base)]
    t0 = time.time()
    for i in range(12):
        await app._app_update_round(t0 + i * 60)
    assert len(app.launched) == 1
    # Setup failed, put the old files back and started the old Architect again: its log has ended.
    restarted = make_updater(tmp_path / "home", github)
    (tmp_path / "home" / "data" / "logs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "home" / "data" / "logs" / selfupdate.INSTALL_LOG).write_text("... Rolling back changes.\nLog closed.\n")
    app.updater, app.launched = restarted, []
    restarted._launcher = lambda *a: app.launched.append(a)
    restarted.startup()
    st = app.status()["appUpdate"]
    assert "didn't finish" in st["message"] and restarted.failed_recently("2.2.0")
    for i in range(30):
        await app._app_update_round(t0 + 3600 + i * 60)
    assert app.launched == []  # not again by itself
    await app.install_app_update()  # but a click still installs it
    assert len(app.launched) == 1


async def test_while_setup_may_still_be_at_work_nothing_is_started(app_with_updates, github, tmp_path):
    app = app_with_updates
    github.releases = [gh_release("2.2.0", base=github.base)]
    await app.check_app_update()
    await app.updater.install()
    app.updater._activity = ""  # (as after a restart of the old Architect)
    n = len(app.launched)
    for i in range(15):
        await app._app_update_round(time.time() + i * 60)
    assert len(app.launched) == n and app.updater.pending


# ---------------------------------------------------------------------------
# The Mac: the zipped Architect.app, the helper that puts it in place, and where it can do that
# ---------------------------------------------------------------------------


def test_each_kind_of_computer_takes_its_own_file():
    assert selfupdate.installer_name("2.2.0", "win32") == "Architect-Setup-v2.2.0.exe"
    assert selfupdate.installer_name("2.2.0", "darwin") == "Architect-v2.2.0-macOS.zip"
    both = gh_release("2.2.0", base="https://github.com")
    both["assets"].append({"name": "Architect-v2.2.0-macOS.zip", "size": 5,
                           "browser_download_url": "https://github.com/dl/Architect-v2.2.0-macOS.zip"})
    both["assets"].append({"name": "Architect-v2.2.0-macOS.dmg", "size": 6,
                           "browser_download_url": "https://github.com/dl/Architect-v2.2.0-macOS.dmg"})
    assert selfupdate.release_from_github(both, "win32").installer.name == "Architect-Setup-v2.2.0.exe"
    assert selfupdate.release_from_github(both, "darwin").installer.name == "Architect-v2.2.0-macOS.zip"


async def test_a_mac_downloads_the_zipped_app_then_quits_for_the_helper(tmp_path, github, monkeypatch):
    monkeypatch.setattr(selfupdate, "MAC_QUIT_DELAY", 0.01)
    github.releases = [gh_release("2.2.0", base=github.base, platform="darwin")]
    launched: list = []
    quits: list = []
    up = make_updater(tmp_path, github, launched=launched, platform="darwin", quit_app=lambda: quits.append(1))
    await up.check()
    await up.install(relaunch="tray")
    path, log, relaunch, data = launched[0]
    assert path.name == "Architect-v2.2.0-macOS.zip" and data == INSTALLER and relaunch == "tray"
    assert log.name == selfupdate.INSTALL_LOG and up.pending
    assert quits == []  # not before the answer to "install" has gone out
    await asyncio.sleep(0.1)
    assert quits == [1] and up.status()["state"] == "installing"
    # Windows doesn't quit by itself: Setup closes Architect.
    win_quits: list = []
    github.releases = [gh_release("2.2.0", base=github.base)]
    win = make_updater(tmp_path / "pc", github, quit_app=lambda: win_quits.append(1))
    await win.check()
    await win.install()
    await asyncio.sleep(0.1)
    assert win_quits == []


async def test_a_release_without_the_mac_file_says_so(tmp_path, github):
    github.releases = [gh_release("2.2.0", base=github.base)]  # only the Windows files (still uploading)
    up = make_updater(tmp_path, github, platform="darwin")
    await up.check()
    with pytest.raises(UserError) as e:
        await up.download()
    assert e.value.message == selfupdate.MSG_NO_INSTALLER_MAC


async def test_a_private_project_is_explained(tmp_path, github):
    github.status = 404  # what GitHub answers anyone it doesn't show a private repository
    up = make_updater(tmp_path, github)
    assert await up.check() is None
    assert up.status()["message"] == selfupdate.MSG_NOT_PUBLISHED


def _app(folder: Path) -> Path:
    exe = folder / "Architect.app" / "Contents" / "MacOS" / "Architect"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    return exe


def test_where_a_mac_app_can_update_itself(tmp_path, monkeypatch):
    apps = tmp_path / "Applications"
    exe = _app(apps)
    assert selfupdate.mac_bundle(str(exe)) == apps / "Architect.app"
    assert selfupdate.mac_bundle_problem(str(exe)) == ""
    assert selfupdate.mac_bundle_problem(str(tmp_path / "python3")) == selfupdate.MSG_SOURCE_MAC
    moved = _app(tmp_path / "AppTranslocation" / "1A2B" / "d")  # a download macOS runs from a read-only copy
    assert selfupdate.mac_bundle_problem(str(moved)) == selfupdate.MSG_MAC_MOVE
    monkeypatch.setattr(selfupdate.os, "access", lambda path, mode: False)  # the disk image: read-only
    assert selfupdate.mac_bundle_problem(str(exe)) == selfupdate.MSG_MAC_MOVE
    assert selfupdate.mac_bundle_problem("/Applications/Architect.app/Contents/MacOS/Architect") == (
        selfupdate.MSG_MAC_ADMIN)  # Applications, for an account that isn't an administrator
    monkeypatch.undo()
    monkeypatch.setattr(selfupdate.sys, "executable", str(exe))
    monkeypatch.setattr(selfupdate.sys, "frozen", True, raising=False)
    assert selfupdate.install_problem("darwin") == "" and selfupdate.can_install_here("darwin")
    monkeypatch.delattr(selfupdate.sys, "frozen")
    assert selfupdate.install_problem("darwin") == selfupdate.MSG_SOURCE_MAC


def test_the_mac_helper_starts_in_a_session_of_its_own(tmp_path, monkeypatch):
    exe = _app(tmp_path / "Applications")
    started: list = []
    monkeypatch.setattr(selfupdate.sys, "executable", str(exe))
    monkeypatch.setattr(selfupdate.subprocess, "Popen", lambda args, **kw: started.append((args, kw)))
    z = tmp_path / "Architect-v2.2.0-macOS.zip"
    selfupdate.launch_mac_update(z, tmp_path / "update-install.log", "window")
    args, kw = started[0]
    assert args[:2] == ["/bin/sh", "-c"] and args[2] == selfupdate.MAC_HELPER
    assert args[3:] == ["architect-update", str(z), str(tmp_path / "Applications" / "Architect.app"),
                        str(selfupdate.os.getpid()), "window", str(tmp_path / "update-install.log")]
    assert kw["start_new_session"] is True and kw["stdin"] == selfupdate.subprocess.DEVNULL
    monkeypatch.setattr(selfupdate.sys, "executable", str(tmp_path / "python3"))
    with pytest.raises(OSError):
        selfupdate.launch_mac_update(z, tmp_path / "update-install.log", "window")


# The helper itself, run by /bin/sh as on a Mac, with stand-ins for the Mac-only programs: ditto
# (unpacks the zip), open (records how Architect was started again) and xattr.
FAKE_DITTO = """#!/usr/bin/env python3
import os, sys, zipfile
src, dst = sys.argv[3], sys.argv[4]
with zipfile.ZipFile(src) as z:
    for info in z.infolist():
        path = z.extract(info, dst)
        mode = (info.external_attr >> 16) & 0o777
        if mode:
            os.chmod(path, mode)
"""


def _helper(tmp_path: Path) -> tuple[str, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ditto, opener, xattr = bin_dir / "ditto", bin_dir / "open", bin_dir / "xattr"
    ditto.write_text(FAKE_DITTO)
    opener.write_text(f'#!/bin/sh\necho "$@" >> "{tmp_path / "opened.txt"}"\n')
    xattr.write_text("#!/bin/sh\nexit 0\n")
    for f in (ditto, opener, xattr):
        f.chmod(0o755)
    script = (selfupdate.MAC_HELPER.replace("/usr/bin/ditto", str(ditto)).replace("/usr/bin/open", str(opener))
              .replace("/usr/bin/xattr", str(xattr)))
    return script, tmp_path / "opened.txt"


def _zip_app(path: Path, version: str, with_app: bool = True) -> None:
    import zipfile

    with zipfile.ZipFile(path, "w") as z:
        if with_app:
            info = zipfile.ZipInfo("Architect.app/Contents/MacOS/Architect")
            info.external_attr = 0o100755 << 16
            z.writestr(info, f"#!/bin/sh\n# {version}\n")
            z.writestr("Architect.app/Contents/Info.plist", f"<plist>{version}</plist>")
        else:
            z.writestr("README.txt", "no app here")


def _gone_pid() -> int:
    import subprocess

    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


@pytest.mark.skipif(selfupdate.sys.platform == "win32", reason="the helper runs in a Mac's /bin/sh")
def test_the_mac_helper_puts_the_new_app_in_place_and_opens_it(tmp_path):
    import subprocess

    script, opened = _helper(tmp_path)
    apps = tmp_path / "Applications"
    _app(apps)
    (apps / "Architect.app" / "Contents" / "Info.plist").write_text("<plist>2.1.1</plist>")
    z = tmp_path / "Architect-v2.2.0-macOS.zip"
    _zip_app(z, "2.2.0")
    log = tmp_path / "update-install.log"
    app = apps / "Architect.app"
    r = subprocess.run(["/bin/sh", "-c", script, "architect-update", str(z), str(app), str(_gone_pid()), "tray",
                        str(log)], timeout=60)
    assert r.returncode == 0, log.read_text()
    assert (app / "Contents" / "Info.plist").read_text() == "<plist>2.2.0</plist>"
    assert (app / "Contents" / "MacOS" / "Architect").stat().st_mode & 0o111
    assert sorted(p.name for p in apps.iterdir()) == ["Architect.app"]  # nothing left behind
    assert opened.read_text().split() == [str(app), "--args", "--no-window"]
    assert log.read_text().rstrip().endswith("Log closed.") and "is in place" in log.read_text()


@pytest.mark.skipif(selfupdate.sys.platform == "win32", reason="the helper runs in a Mac's /bin/sh")
def test_the_mac_helper_leaves_the_old_app_when_the_update_is_unusable(tmp_path):
    import subprocess

    script, opened = _helper(tmp_path)
    apps = tmp_path / "Applications"
    _app(apps)
    (apps / "Architect.app" / "Contents" / "Info.plist").write_text("<plist>2.1.1</plist>")
    z = tmp_path / "Architect-v2.2.0-macOS.zip"
    _zip_app(z, "2.2.0", with_app=False)
    log = tmp_path / "update-install.log"
    app = apps / "Architect.app"
    r = subprocess.run(["/bin/sh", "-c", script, "architect-update", str(z), str(app), str(_gone_pid()),
                        "window", str(log)], timeout=60)
    assert r.returncode == 1
    assert (app / "Contents" / "Info.plist").read_text() == "<plist>2.1.1</plist>"  # untouched
    assert sorted(p.name for p in apps.iterdir()) == ["Architect.app"]
    assert opened.read_text().split() == [str(app)]  # the old Architect is started again
    assert "nothing was changed" in log.read_text() and log.read_text().rstrip().endswith("Log closed.")


@pytest.mark.skipif(selfupdate.sys.platform == "win32", reason="the helper runs in a Mac's /bin/sh")
def test_the_mac_helper_waits_until_architect_has_quit(tmp_path):
    import subprocess
    import threading

    script, opened = _helper(tmp_path)
    apps = tmp_path / "Applications"
    _app(apps)
    z = tmp_path / "Architect-v2.2.0-macOS.zip"
    _zip_app(z, "2.2.0")
    log = tmp_path / "update-install.log"
    running = subprocess.Popen(["sleep", "1.5"])  # Architect, quitting
    threading.Thread(target=running.wait, daemon=True).start()  # (reaped as it ends, as launchd would)
    t0 = time.monotonic()
    r = subprocess.run(["/bin/sh", "-c", script, "architect-update", str(z), str(apps / "Architect.app"),
                        str(running.pid), "window", str(log)], timeout=60)
    assert r.returncode == 0 and time.monotonic() - t0 >= 1.2
    assert (apps / "Architect.app" / "Contents" / "Info.plist").read_text() == "<plist>2.2.0</plist>"
