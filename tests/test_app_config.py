"""Tests for architect/config.py: reading config.json safely, value limits, the data folder."""

from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path

import pytest

from architect import config
from architect.config import MAX_IDLE_UNLOAD_MINUTES, ConfigStore, normalize


def _write(path: Path, cfg: dict) -> None:
    path.write_text(json.dumps(cfg), encoding="utf-8")


def _flaky_reads(monkeypatch: pytest.MonkeyPatch, target: Path, failures: int) -> list[int]:
    """config.json can't be read ``failures`` times (another program has it open)."""
    real = Path.read_text
    count = [0]

    def read_text(self: Path, *a, **kw):  # type: ignore[no-untyped-def]
        if self == target and count[0] < failures:
            count[0] += 1
            raise PermissionError(13, "The process cannot access the file")
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", read_text)
    return count


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ConfigStore, "READ_RETRY_SECONDS", 0.0)


def test_a_briefly_locked_config_is_read_after_retrying(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "config.json"
    _write(path, {"settings": {"userName": "Jo", "digitalRain": False}, "lastModelId": "m1"})
    _flaky_reads(monkeypatch, path, 3)
    store = ConfigStore(path)
    assert not store.unreadable
    cfg = store.get()
    assert cfg["settings"]["userName"] == "Jo" and cfg["lastModelId"] == "m1"


def test_an_unreadable_config_is_never_replaced_by_defaults(tmp_path: Path,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "config.json"
    _write(path, {"settings": {"userName": "Jo"}, "lastModelId": "m1"})
    before = path.read_bytes()
    count = _flaky_reads(monkeypatch, path, 10 ** 6)
    store = ConfigStore(path)
    assert store.unreadable and store.get()["settings"]["userName"] == ""
    store.update(lambda c: c.__setitem__("lastModelId", "other"))
    assert path.read_bytes() == before  # the user's settings are still on disk
    assert not list(tmp_path.glob("config.json.broken-*"))
    # The file can be read again: the next change starts from it, not from the defaults.
    count[0] = 10 ** 6  # no more failures
    cfg = store.update(lambda c: c["settings"].__setitem__("digitalRain", False))
    assert not store.unreadable
    assert cfg["settings"]["userName"] == "Jo" and cfg["lastModelId"] == "m1"
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["settings"]["userName"] == "Jo" and on_disk["settings"]["digitalRain"] is False


def test_refresh_switches_to_the_file_once_it_can_be_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                          caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "config.json"
    _write(path, {"settings": {"userName": "Jo", "requireLoginOnPC": True}})
    count = _flaky_reads(monkeypatch, path, 10 ** 6)
    with caplog.at_level("INFO", logger="architect.config"):
        store = ConfigStore(path)
        reads = count[0]
        for _ in range(3):
            assert store.refresh() is False  # still locked: one quick try each time, no waiting
        assert count[0] == reads + 3
        assert store.get()["settings"]["requireLoginOnPC"] is False  # the stand-in defaults
        count[0] = 10 ** 6  # the other program lets go of the file
        assert store.refresh() is True
    assert not store.unreadable
    s = store.get()["settings"]
    assert s["userName"] == "Jo" and s["requireLoginOnPC"] is True
    # Logged once when it couldn't be read and once when it could again, not at every try.
    assert [r.levelname for r in caplog.records] == ["ERROR", "INFO"]
    path.unlink()
    assert store.refresh() is True and store.get()["settings"]["userName"] == "Jo"  # read: not read again


def test_a_config_that_disappears_while_it_couldnt_be_read_is_started_afresh(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "config.json"
    _write(path, {"settings": {"userName": "Jo"}})
    count = _flaky_reads(monkeypatch, path, 10 ** 6)
    store = ConfigStore(path)
    assert store.unreadable
    path.unlink()
    count[0] = 10 ** 6
    assert store.refresh() is True  # no file is not an unreadable file: changes are saved again
    store.update(lambda c: c["settings"].__setitem__("userName", "Sam"))
    assert json.loads(path.read_text(encoding="utf-8"))["settings"]["userName"] == "Sam"


def test_folders_saved_with_variables_by_an_older_architect_are_still_scanned(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Architect 1.0 stored folders as typed and filled in the variables at every scan; the scan now
    uses stored folders as they are, so they are filled in once, when config.json is read."""
    from architect import models
    from tests.test_models import mk

    mk(tmp_path / "Somewhere" / "Models" / "tiny.gguf")
    monkeypatch.setenv("ARCHITECT_TEST_SOMEWHERE", str(tmp_path / "Somewhere"))
    monkeypatch.setenv("HOME", str(tmp_path / "Somewhere"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "Somewhere"))
    var = "%ARCHITECT_TEST_SOMEWHERE%" if sys.platform == "win32" else "$ARCHITECT_TEST_SOMEWHERE"
    full = str(tmp_path / "Somewhere" / "Models")
    sep = os.sep
    path = tmp_path / "config.json"
    _write(path, {"settings": {"modelFolders": [f"{var}{sep}Models", "${ARCHITECT_TEST_SOMEWHERE}" + f"{sep}Models",
                                                f"~{sep}Models", full, "D:\\AI", "$NOT_A_VARIABLE_ANYWHERE/x"]}})
    store = ConfigStore(path)
    folders = store.get()["settings"]["modelFolders"]
    # Filled in (the same folder listed several ways is kept once); anything else is left as it is.
    assert folders == [full, "D:\\AI", "$NOT_A_VARIABLE_ANYWHERE/x"]
    assert json.loads(path.read_text(encoding="utf-8"))["settings"]["modelFolders"] == folders  # saved
    found = models.scan_sync(folders, [])
    assert [m.path for m in found] == [str(tmp_path / "Somewhere" / "Models" / "tiny.gguf")]
    # Changes made later (adding folders checks and fills them in itself) are kept as they are.
    store.update(lambda c: c["settings"].__setitem__("modelFolders", [f"{var}{sep}Other"]))
    assert store.get()["settings"]["modelFolders"] == [f"{var}{sep}Other"]


def test_a_damaged_config_is_set_aside(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text("{not json", encoding="utf-8")
    store = ConfigStore(path)
    assert not store.unreadable and store.get()["settings"]["userName"] == ""
    assert len(list(tmp_path.glob("config.json.broken-*"))) == 1


@pytest.mark.parametrize("raw", [
    {"settings": None}, {"settings": []}, {"settings": "dark"}, {"engine": None}, {"engine": "b9000"},
    {"engine": ["b9000"]}, {"models": {"m": 5, "n": "default", "ok": {"topK": 40}}}, {"models": []},
    {"engine": {"lastUpdateCheck": "2026-01-01T00:00:00Z", "latest": 9000, "tag": None, "note": ["x"]}},
    {"engine": {"lastUpdateCheck": True}}, {"engine": {"lastUpdateCheck": float("nan")}},
    {"engine": {"autoNextTry": "tomorrow", "choice": 3, "autoFailed": None}}, {"engine": {"autoNextTry": float("inf")}},
    {"lastModelId": 7, "downloaded": {"a": 1}, "port": "8686", "installedVersion": 1, "version": "one"},
])
def test_a_config_with_values_of_the_wrong_kind_still_opens(tmp_path: Path, raw: dict) -> None:
    """A hand-edited file that is valid JSON but holds the wrong kind of value somewhere must not
    stop Architect from starting: such a value is replaced by its default, the rest is kept."""
    path = tmp_path / "config.json"
    _write(path, {**raw, "classicPort": 9001})
    store = ConfigStore(path)
    cfg = store.get()
    defaults = config.default_config()
    assert not store.unreadable and cfg["classicPort"] == 9001
    assert not list(tmp_path.glob("config.json.broken-*"))  # nothing was damaged: the file stays
    assert isinstance(cfg["settings"], dict) and set(cfg["settings"]) >= set(defaults["settings"])
    assert isinstance(cfg["lastModelId"], str) and isinstance(cfg["downloaded"], list)
    assert isinstance(cfg["installedVersion"], str) and isinstance(cfg["version"], int)
    assert all(isinstance(v, dict) for v in cfg["models"].values())
    if isinstance(raw.get("models"), dict):
        assert cfg["models"] == {"ok": {"topK": 40}}
    engine = cfg["engine"]
    assert set(engine) >= set(defaults["engine"])
    assert all(isinstance(engine[k], str) for k, v in defaults["engine"].items() if isinstance(v, str))
    # (what App._update_check_loop and the status do with them)
    assert math.isfinite(float(engine["lastUpdateCheck"])) and not isinstance(engine["lastUpdateCheck"], bool)
    assert math.isfinite(float(engine["autoNextTry"])) and not isinstance(engine["autoNextTry"], bool)
    # The cleaned config is what was written back, and it reads the same the next time.
    assert ConfigStore(path).get() == cfg


def test_good_engine_values_are_kept() -> None:
    engine = {"tag": "b9000", "backend": "cuda", "serverPath": "C:/x/llama-server.exe", "latest": "b9001",
              "lastUpdateCheck": 1700000000, "note": "why", "installedAt": "2026-01-01T00:00:00Z",
              "choice": "vulkan", "autoNextTry": 1700086400.5, "autoFailed": "b8999"}
    assert normalize({"engine": dict(engine)})["engine"] == engine


def test_a_config_architect_cannot_make_sense_of_is_set_aside(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever goes wrong while the file's contents are tidied up, Architect still opens (with the
    defaults) and keeps the file for inspection, as it does for a file that isn't JSON."""
    path = tmp_path / "config.json"
    _write(path, {"settings": {"userName": "Jo"}})
    real = config.normalize
    calls = []

    def flaky(cfg: dict) -> dict:
        calls.append(1)
        if len(calls) == 1:
            raise AttributeError("'NoneType' object has no attribute 'get'")
        return real(cfg)

    monkeypatch.setattr(config, "normalize", flaky)
    store = ConfigStore(path)
    assert not store.unreadable and store.get()["settings"]["userName"] == ""
    assert len(list(tmp_path.glob("config.json.broken-*"))) == 1
    assert json.loads(path.read_text(encoding="utf-8"))["settings"]["userName"] == ""


@pytest.mark.parametrize("value, expected", [
    (10 ** 12, MAX_IDLE_UNLOAD_MINUTES), (-5, 0), (30, 30), (12.7, 12), (math.inf, 0), (math.nan, 0),
    ("30", 0), (True, 0),
])
def test_idle_unload_minutes_is_kept_in_range(value: object, expected: int) -> None:
    assert normalize({"settings": {"idleUnloadMinutes": value}})["settings"]["idleUnloadMinutes"] == expected


def test_downloaded_list_is_cleaned() -> None:
    assert normalize({"downloaded": ["a/b:Q4", "a/b:Q4", 3, "", "c/d:Q8"]})["downloaded"] == ["a/b:Q4", "c/d:Q8"]
    assert normalize({"downloaded": "a/b:Q4"})["downloaded"] == []


def test_new_data_folder_variable_wins_over_the_old_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(config.ENV_HOME, str(tmp_path / "new"))
    monkeypatch.setenv(config.LEGACY_ENV_HOME, str(tmp_path / "old"))
    assert config.Paths.default().data_dir == tmp_path / "new"
    monkeypatch.delenv(config.ENV_HOME)
    assert config.Paths.default().data_dir == tmp_path / "old"  # not created yet: still honoured


def test_a_legacy_data_folder_with_every_file_architect_writes_is_still_architects(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each file Architect keeps in its data folder (remote.json included, written once Tailscale
    has been used) must not make an old ARCHITECT_HOME folder look like someone else's."""
    old = tmp_path / "old"
    paths = config.Paths.at(old)
    paths.ensure()
    for f in (paths.config, paths.devices, paths.preset, paths.key, paths.hardware,
              paths.models_cache, paths.remote_state):
        f.write_text(json.dumps({"settings": {}}) if f == paths.config else "{}", encoding="utf-8")
    assert paths.remote_state.name == "remote.json"
    monkeypatch.delenv(config.ENV_HOME, raising=False)
    monkeypatch.setenv(config.LEGACY_ENV_HOME, str(old))
    assert config.custom_home() == str(old)
    (old / "sqlnet.ora").write_text("", encoding="utf-8")  # an Architect Database file is not ours
    assert config.custom_home() == ""


# ---------------------------------------------------------------------------
# Architect 2.0: the settings of web search and screen control, toolstate.json, and the App's stubs
# ---------------------------------------------------------------------------

TOOL_DEFAULTS = {"webSearch": True, "webSearchDefault": False, "searxngUrl": "", "screenControl": False,
                 "screenConfirm": "each", "screenMaxActions": 15, "screenMaxMinutes": 10, "screenKeepDays": 1}


def test_the_new_settings_have_their_defaults() -> None:
    settings = config.default_settings()
    assert {key: settings[key] for key in TOOL_DEFAULTS} == TOOL_DEFAULTS
    # A config written by Architect 1.0.x has none of them: it opens with the defaults.
    old = {key: value for key, value in settings.items() if key not in TOOL_DEFAULTS}
    opened = normalize({"settings": old})["settings"]
    assert {key: opened[key] for key in TOOL_DEFAULTS} == TOOL_DEFAULTS
    assert config.INT_RANGES == {"screenMaxActions": (5, 30), "screenMaxMinutes": (2, 30)}
    assert config.SCREEN_KEEP_DAYS == (0, 1, 7) and config.CHOICES["screenConfirm"] == ("each",)


def test_the_background_animation_has_a_strength_and_old_configs_get_quiet() -> None:
    settings = config.default_settings()
    assert settings["digitalRain"] is True and settings["rainStrength"] == "quiet"
    assert config.CHOICES["rainStrength"] == ("quiet", "full")
    # A config written by Architect 2.0 has no strength: the animation stays as quiet as it was.
    old = {key: value for key, value in settings.items() if key != "rainStrength"}
    assert normalize({"settings": old})["settings"]["rainStrength"] == "quiet"
    assert normalize({"settings": {**settings, "rainStrength": "full"}})["settings"]["rainStrength"] == "full"
    for bad in ("storm", "", None, True, 2, ["full"]):
        assert normalize({"settings": {**settings, "rainStrength": bad}})["settings"]["rainStrength"] == "quiet"


def test_voice_conversation_settings_have_calm_defaults() -> None:
    settings = config.default_settings()
    assert (settings["talk"], settings["speakVoice"], settings["speakSpeed"]) == (True, "af_heart", "unhurried")
    assert (settings["talkMode"], settings["talkInterrupt"]) == ("hands-free", True)
    assert config.CHOICES["speakSpeed"] == ("slow", "unhurried", "natural", "brisk")
    assert config.CHOICES["talkMode"] == ("hands-free", "push") and "af_heart" in config.CHOICES["speakVoice"]
    # An older config has none of them; a wrong value falls back to the default.
    old = {k: v for k, v in settings.items() if k not in ("talk", "speakVoice", "speakSpeed", "talkMode")}
    opened = normalize({"settings": {**old, "speakVoice": "someone", "talkInterrupt": "no"}})["settings"]
    assert (opened["talk"], opened["speakVoice"], opened["speakSpeed"], opened["talkMode"]) == (
        True, "af_heart", "unhurried", "hands-free")
    assert opened["talkInterrupt"] is True


@pytest.mark.parametrize("key, value, expected", [
    ("webSearch", "yes", True), ("webSearch", 0, True), ("webSearch", False, False),
    ("webSearchDefault", 1, False), ("webSearchDefault", None, False), ("webSearchDefault", True, True),
    ("screenControl", "true", False), ("screenControl", 1, False), ("screenControl", True, True),
    ("screenConfirm", "never", "each"), ("screenConfirm", "", "each"), ("screenConfirm", None, "each"),
    ("screenConfirm", True, "each"), ("screenConfirm", "each", "each"),
    ("screenMaxActions", 4, 5), ("screenMaxActions", 31, 30), ("screenMaxActions", -3, 5),
    ("screenMaxActions", 10**9, 30), ("screenMaxActions", 20, 20), ("screenMaxActions", 20.7, 20),
    ("screenMaxActions", "20", 15), ("screenMaxActions", True, 15), ("screenMaxActions", None, 15),
    ("screenMaxActions", math.inf, 15), ("screenMaxActions", math.nan, 15),
    ("screenMaxMinutes", 1, 2), ("screenMaxMinutes", 31, 30), ("screenMaxMinutes", 5, 5),
    ("screenMaxMinutes", [5], 10),
    ("screenKeepDays", 0, 0), ("screenKeepDays", 1, 1), ("screenKeepDays", 7, 7), ("screenKeepDays", 2, 1),
    ("screenKeepDays", 30, 1), ("screenKeepDays", -1, 1), ("screenKeepDays", "7", 1), ("screenKeepDays", True, 1),
    ("searxngUrl", "http://192.168.1.5:8080", "http://192.168.1.5:8080"),
    ("searxngUrl", "  https://search.example.com/  ", "https://search.example.com/"),
    ("searxngUrl", "ftp://192.168.1.5", ""), ("searxngUrl", "http://user:pw@192.168.1.5", ""),
    ("searxngUrl", 5, ""), ("searxngUrl", None, ""), ("searxngUrl", "search me", ""),
])
def test_new_settings_of_the_wrong_kind_fall_back(key: str, value: object, expected: object) -> None:
    got = normalize({"settings": {key: value}})["settings"][key]
    assert got == expected and type(got) is type(expected)


def test_the_address_of_an_own_search_service() -> None:
    clean = config.clean_searxng_url
    for good in ("http://127.0.0.1:8888", "http://localhost:8080/", "http://192.168.1.5:8080/searxng",
                 "https://search.example.com", "HTTP://NAS:8888/", "http://[::1]:8888/", "https://my-pc.tail1234.ts.net",
                 "http://nas/search?categories=general"):
        assert clean(good) == good  # this PC and the home network are allowed here, on purpose
    assert clean("") == "" and clean("   ") == "" and clean(" http://nas:8888 \n") == "http://nas:8888"
    for bad in ("nas:8888", "192.168.1.5", "//nas/", "ftp://nas/", "file:///C:/x", "javascript:alert(1)",
                "http://", "http:///x", "http://user@nas/", "http://user:pw@nas/", "http://:pw@nas/",
                "http://nas/#fragment", "http://na s/", "http://nas/\nx", "http://nas\\x", "http://nas:port/",
                "http://nas:99999/", "http://nas/" + "a" * 300, "http://nas/\x00", None, 5, ["http://nas/"], True):
        assert clean(bad) is None, bad
    assert clean("http://nas/" + "a" * (config.MAX_SEARXNG_URL - len("http://nas/"))) is not None


def test_the_data_folder_has_room_for_projects_screenshots_and_tool_state(tmp_path: Path) -> None:
    paths = config.Paths.at(tmp_path / "home")
    assert (paths.projects_dir, paths.screens_dir, paths.toolstate_file) == (
        tmp_path / "home" / "projects", tmp_path / "home" / "screens", tmp_path / "home" / "toolstate.json")
    paths.ensure()
    assert paths.projects_dir.is_dir() and paths.screens_dir.is_dir() and not paths.toolstate_file.exists()
    # They are Architect's own: an old ARCHITECT_HOME folder that holds them is still Architect's.
    assert {"projects", "screens", "toolstate.json"} <= config._OWN_NAMES


def test_tool_state_is_kept_between_starts(tmp_path: Path) -> None:
    path = tmp_path / "toolstate.json"
    state = config.ToolState(path)
    assert state.get() == {"caps": {}, "screenCheck": {}, "screenModels": {}}
    assert state.caps("gemma") is None and state.screen_check() == {} and state.screen_model("gemma|1|2") is None
    assert not path.exists(), "nothing is written before something is known"
    state.set_caps("gemma", {"tools": True, "n_ctx": 16384, "family": "gemma"})
    state.set_caps("qwen", {"tools": False})
    state.set_screen_check({"ok": True, "scaling": 125, "at": "2026-12-05T10:00:00.000Z"})
    state.set_screen_model("gemma|1024|1700000000", {"verdict": "pass", "hits": 8, "coords": "grid"})
    again = config.ToolState(path)
    assert again.caps("gemma") == {"tools": True, "n_ctx": 16384, "family": "gemma"}
    assert again.caps("qwen") == {"tools": False} and again.caps("other") is None
    assert again.screen_check()["scaling"] == 125
    assert again.screen_model("gemma|1024|1700000000")["verdict"] == "pass"
    assert json.loads(path.read_text(encoding="utf-8"))["caps"]["qwen"] == {"tools": False}
    # What is handed out is a copy.
    again.caps("gemma")["tools"] = False
    again.get()["caps"].clear()
    assert again.caps("gemma")["tools"] is True
    # Forgetting.
    again.set_caps("qwen", None)
    again.set_screen_check(None)
    again.set_screen_model("gemma|1024|1700000000", None)
    final = config.ToolState(path)
    assert final.get() == {"caps": {"gemma": {"tools": True, "n_ctx": 16384, "family": "gemma"}},
                           "screenCheck": {}, "screenModels": {}}
    assert final.update(lambda s: s["caps"].__setitem__("x", {"tools": True}))["caps"]["x"] == {"tools": True}


@pytest.mark.parametrize("raw", [
    "", "not json", "[1, 2]", "null", '"text"', '{"caps": [], "screenCheck": 5, "screenModels": "x"}',
    '{"caps": {"a": 5, "b": null, "c": {"tools": true}}}',
])
def test_a_damaged_tool_state_counts_as_empty(tmp_path: Path, raw: str) -> None:
    path = tmp_path / "toolstate.json"
    path.write_text(raw, encoding="utf-8")
    state = config.ToolState(path)
    got = state.get()
    assert got["screenCheck"] == {} and got["screenModels"] == {}
    assert got["caps"] in ({}, {"c": {"tools": True}})
    state.set_caps("m", {"tools": True})  # and it can be written again
    assert config.ToolState(path).caps("m") == {"tools": True}


def test_tool_state_keeps_what_it_does_not_know_and_forgets_the_oldest_models(tmp_path: Path,
                                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "toolstate.json"
    path.write_text(json.dumps({"caps": {"old": {"tools": True}}, "fromTheFuture": {"x": 1}}), encoding="utf-8")
    monkeypatch.setattr(config.ToolState, "MAX_ENTRIES", 3)
    state = config.ToolState(path)
    for name in ("a", "b", "c"):
        state.set_caps(name, {"tools": False})
    state.set_caps("a", {"tools": True})  # changed: counts as the newest
    state.set_caps("d", {"tools": True})
    assert list(state.get()["caps"]) == ["c", "a", "d"]
    assert json.loads(path.read_text(encoding="utf-8"))["fromTheFuture"] == {"x": 1}


def test_tool_state_survives_a_disk_that_cannot_be_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                           caplog: pytest.LogCaptureFixture) -> None:
    state = config.ToolState(tmp_path / "toolstate.json")

    def full(path: object, value: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(config, "write_json_atomic", full)
    with caplog.at_level("WARNING"):
        state.set_caps("m", {"tools": True})
    assert state.caps("m") == {"tools": True}, "kept in memory"
    assert "toolstate.json" in caplog.text
    monkeypatch.undo()
    state.set_caps("n", {"tools": False})
    assert config.ToolState(tmp_path / "toolstate.json").caps("m") == {"tools": True}


def _app(tmp_path: Path):
    from architect.app import App

    return App(config.Paths.at(tmp_path / "home"), headless=True, port=18484)


async def test_the_app_accepts_the_new_settings(tmp_path: Path) -> None:
    from architect.schema import MSG_NOT_YET, UserError

    app = _app(tmp_path)
    loaded = app.settings()
    assert {key: loaded[key] for key in TOOL_DEFAULTS} == TOOL_DEFAULTS
    saved = await app.update_settings({
        "webSearch": False, "webSearchDefault": True, "searxngUrl": " http://192.168.1.5:8080 ",
        "screenConfirm": "each", "screenMaxActions": 20, "screenMaxMinutes": 5.0, "screenKeepDays": 7,
        "screenControl": False})
    assert {key: saved[key] for key in TOOL_DEFAULTS} == {
        "webSearch": False, "webSearchDefault": True, "searxngUrl": "http://192.168.1.5:8080",
        "screenControl": False, "screenConfirm": "each", "screenMaxActions": 20, "screenMaxMinutes": 5,
        "screenKeepDays": 7}
    assert type(saved["screenMaxMinutes"]) is int
    assert ConfigStore(app.paths.config).get()["settings"]["searxngUrl"] == "http://192.168.1.5:8080"
    assert (await app.update_settings({"searxngUrl": "", "screenKeepDays": 0}))["screenKeepDays"] == 0
    # A page that sends everything back unchanged changes nothing and is not refused.
    assert await app.update_settings(dict(app.settings())) == app.settings()

    wrong = {
        "webSearch": ["yes", 1, None], "webSearchDefault": ["on", 0], "screenControl": ["on", 1, None],
        "searxngUrl": ["ftp://nas/", "nas:8888", "http://user:pw@nas/", 5, None, "http://nas/" + "a" * 300],
        "screenConfirm": ["never", "risky", "", None, True, 1],
        "screenMaxActions": [4, 31, 0, -1, 15.5, "15", True, None, math.inf, math.nan],
        "screenMaxMinutes": [1, 31, 2.5, "10", False, None],
        "screenKeepDays": [2, 3, 30, -1, "7", True, None, 0.5],
    }
    before = app.settings()
    for key, values in wrong.items():
        for value in values:
            with pytest.raises(UserError) as refused:
                await app.update_settings({key: value})
            assert refused.value.status == 400, (key, value)
            assert refused.value.message.endswith("."), (key, value)
    assert app.settings() == before, "a refused change changes nothing"
    with pytest.raises(UserError, match=r"^Architect 2\.0 asks before every action\.$"):
        await app.update_settings({"screenConfirm": "never"})
    with pytest.raises(UserError, match="Actions per screen run must be a whole number from 5 to 30"):
        await app.update_settings({"screenMaxActions": 31})
    with pytest.raises(UserError, match="Minutes per screen run must be a whole number from 2 to 30"):
        await app.update_settings({"screenMaxMinutes": 1})
    with pytest.raises(UserError, match="0 days .*, 1 day or 7 days"):
        await app.update_settings({"screenKeepDays": 2})
    with pytest.raises(UserError, match="must start with http:// or https://"):
        await app.update_settings({"searxngUrl": "nas:8888"})
    # Screen control can't be switched on before "Check this PC" has passed; off is what it is.
    with pytest.raises(UserError) as refused:
        await app.update_settings({"screenControl": True})
    assert (refused.value.message, refused.value.status) == ("Check this PC first.", 409)
    assert MSG_NOT_YET == "This isn't available yet."
    assert app.settings()["screenControl"] is False
    assert (await app.update_settings({**app.settings(), "userName": "Neo"}))["userName"] == "Neo"


async def test_the_toolkit_is_wired_in(tmp_path: Path) -> None:
    """What the App answers now that the parts are there: only the parts that are there are
    listed in Status.features, one test report at a time, and what always works already works."""
    from architect.schema import MSG_WEB_OFF_IN_CHAT, Backend, NotFound, UserError

    app = _app(tmp_path)
    assert app.status()["features"][:3] == ["tools", "projects", "screen"]
    assert app.toolkit is not None and app.project_store is not None and app.screen is not None
    screen = app.screen
    store = app.project_store
    assert isinstance(app.toolstate, config.ToolState) and app.toolstate.path == app.paths.toolstate_file
    # Status.features lists a part as soon as it is there.
    toolkit, app.toolkit = app.toolkit, None
    app.project_store, app.screen = object(), None
    assert app._features()[:1] == ["projects"]
    app.toolkit, app.screen = object(), screen
    assert app._features()[:3] == ["tools", "projects", "screen"]
    app.toolkit, app.project_store = toolkit, store

    pid, fid = "abcdef1234567890", "abcdef123456"
    app._diagnosing = True  # (the report itself: tests/test_diagnose.py)
    with pytest.raises(UserError) as refused:
        await app.diagnose()
    assert refused.value.status == 409 and "already being made" in refused.value.message
    app._diagnosing = False
    with pytest.raises(NotFound, match="That screenshot isn't there any more."):
        app.screenshot_path(pid, "abcdefabcdef", 1)
    # Projects are wired in: a project that isn't there is simply not found.
    assert await app.projects() == []
    for call in (lambda: app.get_project(pid), lambda: app.update_project(pid, name="Roof 2", by="pc"),
                 lambda: app.delete_project(pid, delete_chats=True),
                 lambda: app.add_project_file(pid, "a.txt", b"x", added_by="pc"),
                 lambda: app.delete_project_file(pid, fid, by="pc"), lambda: app.project_file_text(pid, fid, 0, 100)):
        with pytest.raises(NotFound):
            await call()
    for call in (lambda: app.check_project_upload(pid, 100), lambda: app.project_file_path(pid, fid)):
        with pytest.raises(NotFound):
            call()
    # No screen run: nothing is locked, guarded actions pass (screen control is off), and stopping
    # always works.
    assert app.locked_reason(from_pc=True) == "" and app.locked_reason(from_pc=False) == ""
    assert await app.confirm_native("pair-code") is True and await app.confirm_native("searxngUrl") is True
    assert await app.stop_screen() is None

    # Chats take the new arguments. "No project" and "off" are what every chat has; a project
    # must exist, and screen control is switched on only when it can be.
    chat = await app.create_chat("T", "", project_id="", tools=None, from_pc=True, by="pc")
    chat = await app.update_chat(chat["id"], title="T2", project_id="", tools={"web": False, "screen": False},
                                 from_pc=False, by="abcdef12")
    assert chat["title"] == "T2"
    assert (await app.update_chat(chat["id"], starred=True, project_id=None, tools={}))["starred"] is True
    for kwargs, refusal in (({"project_id": pid}, NotFound), ({"tools": {"screen": True}}, UserError)):
        with pytest.raises(refusal):
            await app.create_chat("T", "", **kwargs)
        with pytest.raises(refusal):
            await app.update_chat(chat["id"], **kwargs)
    for call in (lambda: app.send_message(chat["id"], "hi", None, from_pc=True, via="pc", force="web_search"),
                 lambda: app.regenerate(chat["id"], from_pc=True, force="web_search")):
        with pytest.raises(UserError) as off:
            await call()
        assert (off.value.message, off.value.status) == (MSG_WEB_OFF_IN_CHAT, 409)
    assert len((await app.get_chat(chat["id"]))["messages"]) == 0

    # The App has every method the gateway may call (schema.Backend), with the same arguments.
    import inspect

    for name, member in vars(Backend).items():
        if name.startswith("_") or not callable(member):
            continue
        mine = getattr(app, name, None)
        assert callable(mine), name
        wanted = inspect.signature(member)
        got = inspect.signature(getattr(type(app), name))
        assert [(p.name, p.kind) for p in got.parameters.values()] == [
            (p.name, p.kind) for p in wanted.parameters.values()], name
        assert inspect.iscoroutinefunction(member) == inspect.iscoroutinefunction(getattr(type(app), name)), name


def test_the_fake_backend_matches_the_backend_contract() -> None:
    """tests/fakes.py is what the gateway is tested against: it must have the real shapes."""
    import inspect

    from architect.schema import Backend
    from tests.fakes import FakeBackend

    for name, member in vars(Backend).items():
        if name.startswith("_") or not callable(member):
            continue
        fake = getattr(FakeBackend, name, None)
        assert callable(fake), name
        wanted, got = inspect.signature(member), inspect.signature(fake)
        assert [(p.name, p.kind) for p in got.parameters.values()] == [
            (p.name, p.kind) for p in wanted.parameters.values()], name
        if name != "stream_chat":  # (an async generator in the fake)
            assert inspect.iscoroutinefunction(member) == inspect.iscoroutinefunction(fake), name
