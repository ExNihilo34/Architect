"""Finding models that are already on the PC: the search (models.find_model_folders), the
folder listing behind the folder dialog (models.list_folder), their place in the app and the
PC-only gateway routes."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from architect import models
from architect.gateway import server as server_mod
from architect.gguf import GGUFMeta
from architect.schema import UserError
from tests.test_app import make_app  # noqa: F401 - fixture
from tests.test_gateway import (  # noqa: F401 - fixtures
    backend, bearer, client, clock, devices_path, local, make_client, paired, remote, web_dir,
)
from tests.test_gguf import U32, write_gguf
from tests.test_models import mk, mkproj
from tests.test_ui_preview import device, preview  # noqa: F401 - fixture
from tests.test_ui_preview import pc as preview_pc  # noqa: F401 - fixture


@pytest.fixture(autouse=True)
def _fresh_meta_cache() -> None:
    models._meta_cache.clear()


class PC:
    """A pretend PC in a temp folder: a user's folder, one more drive and no other apps' models
    than the test puts there."""

    def __init__(self, root: Path):
        self.root = root
        self.real_apps = models._app_model_dirs
        self.real_ollama = models._ollama_models_present
        self.home = root / "home"
        self.drive = root / "drive-d"
        self.usb = root / "drive-e"
        for d in (self.home / "Desktop", self.home / "Documents", self.home / "Downloads", self.drive, self.usb):
            d.mkdir(parents=True)
        self.drives: list[tuple[str, str]] = [(str(self.drive), models.DRIVE_FIXED)]

    def app_dir(self, label: str, nth: int = 0) -> Path:
        """The folder models.py expects an app's models in, on the system the tests run on."""
        return Path([d for name, d in self.real_apps(str(self.home), {}, sys.platform) if name == label][nth])

    def find(self, known: list[str] | None = None, skip: list[str] | None = None, **kw: Any) -> dict[str, Any]:
        return models.find_model_folders_sync(known or [], skip or [], **kw)

    def found(self, **kw: Any) -> dict[str, dict[str, Any]]:
        return {f["path"]: f for f in self.find(**kw)["folders"]}


@pytest.fixture
def pc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PC:
    # The search reports where a folder really is: start from the real temp folder (a short
    # 8.3 name on Windows, /private on macOS).
    box = PC(Path(os.path.realpath(tmp_path)) / "pc")
    home = str(box.home)
    monkeypatch.setattr(models, "_home_dir", lambda: home)
    monkeypatch.setattr(models, "_user_places", lambda: [
        (name, os.path.join(home, name)) for name in ("Desktop", "Documents", "Downloads")])
    monkeypatch.setattr(models, "_drives", lambda: list(box.drives))
    monkeypatch.setattr(models, "_app_model_dirs", lambda: box.real_apps(home, {}, sys.platform))
    monkeypatch.setattr(models, "_ollama_models_present", lambda: False)
    return box


def s(p: Path) -> str:
    return str(p)


# ---------------------------------------------------------------------------
# The search: where it looks
# ---------------------------------------------------------------------------


def test_models_of_other_apps_are_found_in_their_folders(pc: PC) -> None:
    lm = pc.home / ".lmstudio" / "models"
    mk(lm / "lmstudio-community" / "gemma-3-4b-it-GGUF" / "gemma-3-4b-it-Q4_K_M.gguf")
    mk(lm / "unsloth" / "Qwen3-8B-GGUF" / "Qwen3-8B-Q4_K_M.gguf")
    old_lm = pc.home / ".cache" / "lm-studio" / "models"
    mk(old_lm / "TheBloke" / "phi-2-GGUF" / "phi-2.Q4_K_M.gguf")
    jan = pc.app_dir("Jan")
    mk(jan / "unsloth" / "Llama-3.2-3B" / "model.gguf")
    gpt4all = pc.app_dir("GPT4All")
    mk(gpt4all / "mistral-7b-instruct-Q4_0.gguf")
    anything = pc.app_dir("AnythingLLM")
    mk(anything / "downloaded" / "tiny-Q4_K_M.gguf")

    out = pc.find()
    assert out["complete"] is True and out["ollama"] is False
    by_path = {f["path"]: f for f in out["folders"]}
    assert set(by_path) == {s(lm), s(old_lm), s(jan), s(gpt4all), s(anything)}
    assert [f["app"] for f in out["folders"]] == ["LM Studio", "LM Studio", "Jan", "GPT4All", "AnythingLLM"]
    assert by_path[s(lm)]["models"] == 2 and by_path[s(lm)]["name"] == "LM Studio"
    assert by_path[s(lm)]["sizeBytes"] == sum(p.stat().st_size for p in lm.rglob("*.gguf"))
    assert len(by_path[s(lm)]["names"]) == 2 and all(isinstance(n, str) and n for n in by_path[s(lm)]["names"])
    assert by_path[s(gpt4all)]["models"] == 1


def test_lm_studio_models_moved_elsewhere_are_found(pc: PC) -> None:
    moved_home = pc.drive / "LMS"
    mk(moved_home / "models" / "pub" / "repo-GGUF" / "a-Q4_K_M.gguf")
    (pc.home / ".lmstudio-home-pointer").write_text(str(moved_home) + "\n", encoding="utf-8")
    other = pc.drive / "Big" / "LM models"
    mk(other / "pub" / "repo-GGUF" / "b-Q4_K_M.gguf")
    (pc.home / ".lmstudio").mkdir()
    (pc.home / ".lmstudio" / "settings.json").write_text(json.dumps({"downloadsFolder": str(other)}),
                                                         encoding="utf-8")
    found = pc.found()
    assert set(found) == {s(moved_home / "models"), s(other)}
    assert {f["app"] for f in found.values()} == {"LM Studio"}


def test_odd_lm_studio_files_are_no_problem(pc: PC) -> None:
    (pc.home / ".lmstudio-home-pointer").write_bytes(b"\x00\xff relative\\path")
    (pc.home / ".lmstudio").mkdir()
    (pc.home / ".lmstudio" / "settings.json").write_text("[1, 2", encoding="utf-8")
    mk(pc.home / ".lmstudio" / "models" / "p" / "r" / "a-Q4_K_M.gguf")
    assert set(pc.found()) == {s(pc.home / ".lmstudio" / "models")}


@pytest.mark.parametrize("platform, env, expected", [
    ("win32", {"APPDATA": "R", "LOCALAPPDATA": "L"}, {
        "Jan": [("R", "Jan", "data", "llamacpp", "models"), ("R", "Jan", "data", "models")],
        "GPT4All": [("L", "nomic.ai", "GPT4All")],
        "AnythingLLM": [("R", "anythingllm-desktop", "storage", "models")]}),
    ("win32", {}, {
        "Jan": [("H", "AppData", "Roaming", "Jan", "data", "llamacpp", "models")],
        "GPT4All": [("H", "AppData", "Local", "nomic.ai", "GPT4All")]}),
    ("darwin", {}, {
        "Jan": [("H", "Library", "Application Support", "Jan", "data", "llamacpp", "models")],
        "GPT4All": [("H", "Library", "Application Support", "nomic.ai", "GPT4All")],
        "AnythingLLM": [("H", "Library", "Application Support", "anythingllm-desktop", "storage", "models")]}),
    ("linux", {"XDG_DATA_HOME": "X"}, {
        "Jan": [("X", "Jan", "data", "llamacpp", "models")],
        "GPT4All": [("X", "nomic.ai", "GPT4All")],
        "AnythingLLM": [("H", ".config", "anythingllm-desktop", "storage", "models")]}),
])
def test_where_other_apps_keep_their_models(platform: str, env: dict, expected: dict) -> None:
    dirs = models._app_model_dirs("H", env, platform)
    for label, paths in expected.items():
        have = [d for name, d in dirs if name == label]
        for parts in paths:
            assert os.path.join(*parts) in have, (label, have)
    labels = [name for name, _d in dirs]
    assert labels[0] == "LM Studio" and "Hugging Face downloads" in labels
    assert (("LM Studio", os.path.join("H", ".lmstudio", "models")) in dirs
            and ("LM Studio", os.path.join("H", ".cache", "lm-studio", "models")) in dirs
            and ("Jan", os.path.join("H", "jan", "models")) in dirs)
    assert len({models._norm(d) for _n, d in dirs}) == len(dirs)  # no folder twice
    assert not any("ollama" in d.lower() or "msty" in d.lower() for _n, d in dirs)


def test_the_download_cache_of_llama_cpp_is_never_offered(pc: PC) -> None:
    hub = pc.home / ".cache" / "huggingface" / "hub"
    mk(hub / "models--ggml-org--gemma-3-4b-it-GGUF" / "snapshots" / "abc123" / "gemma-3-4b-it-Q4_K_M.gguf")
    data = pc.home / "ArchitectData"
    mk(data / "tmp" / "half-Q4_K_M.gguf")
    mk(pc.home / "Documents" / "mine-Q4_K_M.gguf")
    # Another hub cache than llama.cpp's own is a folder like any other ...
    assert set(pc.found()) == {s(hub), s(data / "tmp"), s(pc.home / "Documents")}
    assert pc.found()[s(hub)]["app"] == "Hugging Face downloads"
    # ... but the one llama.cpp downloads into, and Architect's own data, never are.
    assert set(pc.found(skip=[s(hub), s(data)])) == {s(pc.home / "Documents")}


def test_the_folder_to_add_is_the_one_a_person_would_name(pc: PC) -> None:
    docs = pc.home / "Documents"
    # Several folders with models below one folder: that folder.
    mk(docs / "AI" / "Models" / "pubA" / "repoA-GGUF" / "a-Q4_K_M.gguf")
    mk(docs / "AI" / "Models" / "pubB" / "repoB-GGUF" / "b-Q4_K_M.gguf")
    # Model files right in a place: the place itself.
    mk(pc.home / "Desktop" / "c-Q4_K_M.gguf")
    # One folder far down: the nearest folder above it with a name for models ...
    mk(pc.drive / "LLM" / "publisher" / "repo-GGUF" / "d-Q4_K_M.gguf")
    # ... or, without one, the folder itself.
    mk(pc.drive / "Games" / "G1" / "data" / "e-Q4_K_M.gguf")
    # A folder in the user's own folder with a typical name.
    mk(pc.home / "Local AI" / "f-Q4_K_M.gguf")
    out = pc.find()
    found = {f["path"]: f for f in out["folders"]}
    assert set(found) == {s(docs / "AI" / "Models"), s(pc.home / "Desktop"), s(pc.drive / "LLM"),
                          s(pc.drive / "Games" / "G1" / "data"), s(pc.home / "Local AI")}
    assert found[s(docs / "AI" / "Models")]["models"] == 2 and found[s(docs / "AI" / "Models")]["name"] == "Models"
    assert all(f["app"] == "" for f in out["folders"])
    assert out["folders"][0]["path"] == s(docs / "AI" / "Models")  # the most models first
    assert out["complete"] is True


def test_what_is_offered_is_within_reach_of_the_scan(pc: PC) -> None:
    """Whatever the search offers, adding it as a model folder makes the scan list exactly that
    many models."""
    mk(pc.home / "Documents" / "AI" / "a" / "b" / "one-Q4_K_M.gguf")
    mk(pc.home / "Documents" / "AI" / "two-Q4_K_M.gguf")
    mk(pc.drive / "text-generation-webui" / "user_data" / "models" / "three-Q4_K_M.gguf")
    mk(pc.drive / "koboldcpp" / "four-Q4_K_M.gguf")
    out = pc.find()
    assert len(out["folders"]) == 3
    for f in out["folders"]:
        scanned = models.scan_sync([f["path"]], [])
        assert len([m for m in scanned if m.usable]) == f["models"], f["path"]


def test_folders_architect_reads_already_are_left_out(pc: PC) -> None:
    mk(pc.home / "Downloads" / "a-Q4_K_M.gguf")
    mk(pc.home / "Downloads" / "sub" / "b-Q4_K_M.gguf")
    mk(pc.home / "Documents" / "AI" / "c-Q4_K_M.gguf")
    assert set(pc.found(known=[s(pc.home / "Downloads")])) == {s(pc.home / "Documents" / "AI")}
    # Written the way people type it: with ~, quotes and a slash at the end.
    assert pc.found(known=['"' + s(pc.home / "Downloads") + os.sep + '"', s(pc.home / "Documents")]) == {}
    assert pc.found(known=[None, 5, "", "relative/folder", s(pc.home / "Documents" / "AI")]).keys() == {  # type: ignore[list-item]
        s(pc.home / "Downloads")}


def test_only_fixed_drives_are_swept(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    mk(pc.drive / "Models" / "a-Q4_K_M.gguf")
    mk(pc.usb / "Models" / "b-Q4_K_M.gguf")
    pc.drives = [(s(pc.drive), models.DRIVE_FIXED), (s(pc.usb), models.DRIVE_REMOVABLE),
                 (s(pc.root / "gone"), models.DRIVE_FIXED), ("relative", models.DRIVE_FIXED),
                 (s(pc.root / "net"), models.DRIVE_NETWORK)]
    assert set(pc.found()) == {s(pc.drive / "Models")}
    # A folder on another computer is never opened, wherever its path came from.
    monkeypatch.setattr(models, "_path_kind", lambda p: models.DRIVE_NETWORK)
    assert pc.found() == {}


# ---------------------------------------------------------------------------
# The search: what it leaves alone
# ---------------------------------------------------------------------------


def test_system_and_program_folders_are_not_opened(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("Windows", "Program Files", "Program Files (x86)", "ProgramData", "Users", "$Recycle.Bin",
                 "System Volume Information", "Recovery", "Windows.old", ".hidden"):
        mk(pc.drive / name / "Models" / "x-Q4_K_M.gguf")
    for name in ("AppData", "Library", ".config", "node_modules", "Application Data"):
        mk(pc.home / name / "Models" / "x-Q4_K_M.gguf")
    mk(pc.home / "Documents" / "site-packages" / "x-Q4_K_M.gguf")
    mk(pc.drive / "Work" / "y-Q4_K_M.gguf")
    opened: list[str] = []
    real_scandir = os.scandir

    def scandir(path: Any) -> Any:
        opened.append(os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    assert set(pc.found()) == {s(pc.drive / "Work")}
    for path in opened:
        rel = os.path.relpath(path, pc.root)
        assert not any(part in rel.split(os.sep) for part in (
            "Windows", "Program Files", "Users", "$Recycle.Bin", "AppData", "Library", ".config", "node_modules",
            "site-packages")), rel


def test_a_name_like_windows_only_counts_at_the_top_of_a_drive(pc: PC) -> None:
    mk(pc.drive / "Stuff" / "Windows" / "a-Q4_K_M.gguf")
    mk(pc.home / "Documents" / "Users" / "b-Q4_K_M.gguf")
    assert set(pc.found()) == {s(pc.drive / "Stuff" / "Windows"), s(pc.home / "Documents" / "Users")}


def test_hidden_and_system_folders_are_not_opened(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    mk(pc.drive / "Hidden" / "a-Q4_K_M.gguf")
    mk(pc.drive / "System" / "b-Q4_K_M.gguf")
    mk(pc.drive / "Unreadable" / "c-Q4_K_M.gguf")
    mk(pc.drive / "Plain" / "d-Q4_K_M.gguf")
    attrs = {"Hidden": models._FILE_ATTRIBUTE_HIDDEN, "System": models._FILE_ATTRIBUTE_SYSTEM, "Unreadable": -1}
    monkeypatch.setattr(models, "_entry_attrs", lambda entry: attrs.get(entry.name, 0))
    assert set(pc.found()) == {s(pc.drive / "Plain")}


def _symlink(target: Path, link: Path, *, is_dir: bool) -> None:
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except (OSError, NotImplementedError):
        pytest.skip("this system doesn't let the tests make links")


def test_links_to_folders_are_not_followed(pc: PC) -> None:
    elsewhere = pc.root / "elsewhere"
    mk(elsewhere / "Models" / "a-Q4_K_M.gguf")
    _symlink(elsewhere, pc.home / "Documents" / "Shortcut", is_dir=True)
    _symlink(pc.home, pc.home / "Documents" / "Loop", is_dir=True)
    mk(pc.home / "Documents" / "Real" / "b-Q4_K_M.gguf")
    assert set(pc.found()) == {s(pc.home / "Documents" / "Real")}


def test_a_junction_counts_as_a_link(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    mk(pc.drive / "Junction" / "a-Q4_K_M.gguf")
    mk(pc.drive / "OneDrive" / "b-Q4_K_M.gguf")
    monkeypatch.setattr(models, "IS_WINDOWS", True)
    reparse = models._FILE_ATTRIBUTE_REPARSE_POINT

    class Entry:
        """A folder entry as Windows lists a reparse point."""

        def __init__(self, name: str, tag: int):
            self.name, self.tag = name, tag

        def is_symlink(self) -> bool:
            return False

        def stat(self, follow_symlinks: bool = True) -> Any:
            return type("St", (), {"st_file_attributes": reparse, "st_reparse_tag": self.tag})()

    assert models._is_link(Entry("Junction", 0xA0000003))  # IO_REPARSE_TAG_MOUNT_POINT
    assert models._is_link(Entry("Symlink", 0xA000000C))  # IO_REPARSE_TAG_SYMLINK
    assert not models._is_link(Entry("OneDrive", 0x9000001A))  # a cloud folder: a real folder

    class Broken(Entry):
        def stat(self, follow_symlinks: bool = True) -> Any:
            raise PermissionError("no")

    assert models._is_link(Broken("x", 0))  # can't tell: leave it alone


def test_a_moved_app_folder_is_offered_where_it_really_is(pc: PC) -> None:
    real = pc.drive / "LM Studio models"
    mk(real / "pub" / "repo-GGUF" / "a-Q4_K_M.gguf")
    (pc.home / ".lmstudio").mkdir()
    _symlink(real, pc.home / ".lmstudio" / "models", is_dir=True)
    found = pc.found()
    assert set(found) == {s(real)} and found[s(real)]["app"] == "LM Studio"
    # ... and it is one Architect reads already when either path is in the settings.
    assert pc.found(known=[s(pc.home / ".lmstudio" / "models")]) == {}


def test_files_behind_links_are_counted_but_never_read_twice(pc: PC) -> None:
    """The Hugging Face cache is made of links to files: they count as the files they are."""
    hub = pc.home / ".cache" / "huggingface" / "hub" / "models--u--r"
    blob = mk(hub / "blobs" / "0123abcd")
    (hub / "snapshots" / "c1").mkdir(parents=True)
    _symlink(blob, hub / "snapshots" / "c1" / "tiny-Q4_K_M.gguf", is_dir=False)
    found = pc.found()
    assert len(found) == 1 and next(iter(found.values()))["models"] == 1


def test_split_models_and_projectors_count_as_the_scan_counts_them(pc: PC) -> None:
    d = pc.home / "Documents" / "Models"
    mk(d / "big-00001-of-00002.gguf", tensor_count=0)
    write_gguf(d / "big-00002-of-00002.gguf", [("split.no", U32, 1)], pad_to=4000)
    mk(d / "vision-Q4_K_M.gguf")
    mkproj(d / "mmproj-vision-F16.gguf")
    mk(d / "lonely-00002-of-00003.gguf")  # a part without its first part is no model
    (d / "notes.txt").write_text("hello", encoding="utf-8")
    (d / "broken-Q4_K_M.gguf").write_bytes(b"not a model at all")
    f = pc.found()[s(d)]
    scanned = [m for m in models.scan_sync([s(d)], []) if m.usable]
    assert f["models"] == len(scanned) == 2
    assert f["sizeBytes"] == sum(m.size_bytes for m in scanned)
    assert f["names"] == sorted((m.name for m in scanned), key=str.lower)
    # A folder with nothing llama.cpp can load is not worth offering.
    lone = pc.home / "Desktop"
    mkproj(lone / "mmproj-F16.gguf")
    (lone / "broken.gguf").write_bytes(b"GGUF")
    assert set(pc.found()) == {s(d)}


def test_only_a_few_names_are_given(pc: PC) -> None:
    d = pc.home / "Documents" / "Models"
    for i in range(6):
        mk(d / f"model-{i}-Q4_K_M.gguf", name=f"Model {i}")
    f = pc.found()[s(d)]
    assert f["models"] == 6 and len(f["names"]) == models.FIND_NAMES


def test_online_only_cloud_files_are_neither_counted_nor_opened(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    cloud_only = pc.home / "Documents" / "OneDrive models"
    mixed = pc.home / "Documents" / "Mixed"
    cloud_files = [mk(cloud_only / "a-Q4_K_M.gguf"), mk(mixed / "b-Q4_K_M.gguf")]
    mk(mixed / "here-Q4_K_M.gguf")
    cloud_mtime = 1_000_000_000
    for p in cloud_files:
        os.utime(p, (cloud_mtime, cloud_mtime))
    real_attrs = models._file_attrs
    monkeypatch.setattr(models, "_file_attrs", lambda st: (
        models._FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS if int(st.st_mtime) == cloud_mtime else real_attrs(st)))
    real_read = models.read_meta

    def guarded_read(path: Any) -> GGUFMeta:
        assert Path(path) not in cloud_files, "a cloud-only file must not be opened"
        return real_read(path)

    monkeypatch.setattr(models, "read_meta", guarded_read)
    found = pc.found()
    assert set(found) == {s(mixed)} and found[s(mixed)]["models"] == 1
    # The folder dialog doesn't count them either.
    listing = models.list_folder_sync(s(pc.home / "Documents"))
    assert {f["name"]: f["models"] for f in listing["folders"]} == {"Mixed": 1, "OneDrive models": 0}


def test_nothing_but_folder_listings_and_model_headers_is_read(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    d = pc.home / "Documents" / "Models"
    model = mk(d / "a-Q4_K_M.gguf", pad_to=200_000)
    (d / "secret.txt").write_text("private", encoding="utf-8")
    (pc.home / "Documents" / "diary.txt").write_text("private", encoding="utf-8")
    opened: list[str] = []
    real_open = open

    def spy_open(file: Any, *a: Any, **kw: Any) -> Any:
        opened.append(os.fspath(file) if not isinstance(file, int) else str(file))
        return real_open(file, *a, **kw)

    monkeypatch.setattr("builtins.open", spy_open)
    assert set(pc.found()) == {s(d)}
    monkeypatch.undo()
    assert set(opened) == {s(model)}
    assert model.stat().st_size >= 200_000  # ... of which only the header was needed


def test_folders_that_cannot_be_opened_are_passed_over(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    mk(pc.home / "Documents" / "Locked" / "a-Q4_K_M.gguf")
    mk(pc.home / "Documents" / "Open" / "b-Q4_K_M.gguf")
    mk(pc.drive / "Gone" / "c-Q4_K_M.gguf")
    real_scandir = os.scandir

    def scandir(path: Any) -> Any:
        name = os.path.basename(os.fspath(path))
        if name == "Locked":
            raise PermissionError(13, "Access is denied")
        if name == "Gone":
            raise FileNotFoundError(2, "The system cannot find the path specified")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    out = pc.find()
    assert [f["path"] for f in out["folders"]] == [s(pc.home / "Documents" / "Open")] and out["complete"] is True


def test_a_file_that_cannot_be_described_does_not_break_the_search(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    mk(pc.home / "Documents" / "A" / "odd-Q4_K_M.gguf")
    mk(pc.home / "Documents" / "B" / "fine-Q4_K_M.gguf")
    real = models._to_model

    def to_model(cand: Any) -> Any:
        if "odd" in cand.first.name:
            raise RuntimeError("boom")
        return real(cand)

    monkeypatch.setattr(models, "_to_model", to_model)
    assert set(pc.found()) == {s(pc.home / "Documents" / "B")}


# ---------------------------------------------------------------------------
# The search: its limits
# ---------------------------------------------------------------------------


def test_the_search_only_goes_so_deep(pc: PC) -> None:
    docs = pc.home / "Documents"
    ok = docs.joinpath(*"abcd"[:models.FIND_USER_DEPTH])
    mk(ok / "in-reach-Q4_K_M.gguf")
    mk(docs.joinpath(*"vwxyz"[:models.FIND_USER_DEPTH + 1]) / "too-deep-Q4_K_M.gguf")
    drive_ok = pc.drive.joinpath(*"abc"[:models.FIND_DRIVE_DEPTH])
    mk(drive_ok / "in-reach-Q4_K_M.gguf")
    mk(pc.drive.joinpath(*"wxyz"[:models.FIND_DRIVE_DEPTH + 1]) / "too-deep-Q4_K_M.gguf")
    # Below a folder whose name says "models are here" the search goes further down.
    named = pc.drive / "p" / "q" / "r" / "My LLMs" / "pub" / "repo"
    mk(named / "deep-Q4_K_M.gguf")
    out = pc.find()
    assert {f["path"] for f in out["folders"]} == {s(ok), s(drive_ok), s(named)}
    assert out["complete"] is True  # depth is a rule, not something that ran out


def test_no_time_means_an_incomplete_answer_not_an_error(pc: PC) -> None:
    mk(pc.home / "Documents" / "Models" / "a-Q4_K_M.gguf")
    assert pc.find(seconds=0) == {"folders": [], "complete": False, "ollama": False}


def test_the_search_stops_when_time_runs_out(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    for i in range(30):
        mk(pc.home / "Documents" / f"d{i:02}" / "Models" / "a-Q4_K_M.gguf")
    now = [1000.0]
    real_scandir = os.scandir

    def scandir(path: Any) -> Any:
        now[0] += 1.0  # every folder takes a second
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(models.time, "monotonic", lambda: now[0])
    out = pc.find(seconds=12)
    assert out["complete"] is False and 1 <= len(out["folders"]) < 12
    assert now[0] - 1000.0 <= 12  # ... within the time it was given


def test_the_search_opens_only_so_many_folders(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    for i in range(12):
        mk(pc.home / "Documents" / "Kept" / f"d{i:02}" / "a-Q4_K_M.gguf")
        mk(pc.drive / "Kept" / f"e{i:02}" / "a-Q4_K_M.gguf")
    assert {f["path"] for f in pc.find()["folders"]} == {s(pc.home / "Documents" / "Kept"), s(pc.drive / "Kept")}
    opened: list[str] = []
    real_scandir = os.scandir

    def scandir(path: Any) -> Any:
        opened.append(os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    finder = models._Finder([], [], max_dirs=5)
    out = finder.search()
    assert out["complete"] is False and len(opened) <= 5 + 1
    # One starting point can't use up the whole search either.
    opened.clear()
    monkeypatch.setattr(models, "FIND_ROOT_DIRS", 4)
    out = models._Finder([], []).search()
    assert out["complete"] is False
    assert len([p for p in opened if p.startswith(s(pc.home / "Documents"))]) <= 4
    assert any(p.startswith(s(pc.drive)) for p in opened)


def test_the_search_notes_only_so_many_files_and_folders(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    for i in range(6):
        for n in range(3):
            mk(pc.drive / f"Area{i}" / f"m{n}-Q4_K_M.gguf", name=f"Model {i}{n}")
    out = models._Finder([], [], max_files=7).search()
    assert out["complete"] is False and 1 <= len(out["folders"]) <= 3
    monkeypatch.setattr(models, "FIND_MAX_FOLDERS", 2)
    out = pc.find()
    assert len(out["folders"]) == 2 and out["complete"] is False
    monkeypatch.setattr(models, "FIND_MAX_ENTRIES", 2)
    out = pc.find()
    assert out["complete"] is False


def test_past_the_read_limit_models_are_named_after_their_files(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    d = pc.home / "Documents" / "Models"
    mk(d / "gemma-3-4b-it-Q4_K_M.gguf", name="Something Else")
    mk(d / "big-00001-of-00002.gguf")
    write_gguf(d / "big-00002-of-00002.gguf", [("split.no", U32, 1)])
    mkproj(d / "mmproj-F16.gguf")
    monkeypatch.setattr(models, "FIND_MAX_READS", 0)
    monkeypatch.setattr(models, "read_meta", lambda path: pytest.fail("no file may be read"))
    f = pc.found()[s(d)]
    assert f["models"] == 2 and f["sizeBytes"] == sum(
        p.stat().st_size for p in d.glob("*.gguf") if "mmproj" not in p.name)
    assert "Gemma 3 4B" in " ".join(f["names"])


def test_a_cancelled_search_ends_at_once(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    for i in range(10):
        mk(pc.home / "Documents" / f"d{i}" / "Models" / "a-Q4_K_M.gguf")
    cancel = threading.Event()
    cancel.set()
    assert pc.find(cancel=cancel) == {"folders": [], "complete": False, "ollama": False}
    # Cancelled half-way: what was found so far comes back, marked incomplete.
    cancel = threading.Event()
    opened = [0]
    real_scandir = os.scandir

    def scandir(path: Any) -> Any:
        opened[0] += 1
        if opened[0] == 6:
            cancel.set()
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    out = pc.find(cancel=cancel)
    assert out["complete"] is False and opened[0] <= 7


async def test_a_search_stuck_in_the_system_still_answers(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    mk(pc.home / "Documents" / "Models" / "a-Q4_K_M.gguf")
    mk(pc.drive / "Sleepy" / "b-Q4_K_M.gguf")
    release = threading.Event()
    real_scandir = os.scandir

    def scandir(path: Any) -> Any:
        if os.path.basename(os.fspath(path)) == "Sleepy":
            release.wait(10)  # a disk that doesn't answer
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(models, "FIND_GRACE_SECONDS", 0.2)
    monkeypatch.setattr(models, "read_meta", lambda path: pytest.fail("no time left to read files"))
    started = time.monotonic()
    try:
        out = await models.find_model_folders([], [], seconds=0.6)
    finally:
        release.set()
    assert time.monotonic() - started < 5
    assert out["complete"] is False
    assert [f["path"] for f in out["folders"]] == [s(pc.home / "Documents" / "Models")]
    assert out["folders"][0]["models"] == 1


async def test_only_so_many_file_jobs_wait_for_the_system(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(models, "_file_threads", threading.BoundedSemaphore(1))
    release = threading.Event()
    first = asyncio.ensure_future(models._on_own_thread(release.wait, 5, timeout=5))
    await asyncio.sleep(0.05)
    with pytest.raises(UserError) as e:
        await models._on_own_thread(lambda: 1, timeout=1)
    assert e.value.status == 503 and e.value.message == models.MSG_FILES_BUSY
    release.set()
    assert await first is True
    assert await models._on_own_thread(lambda: 7, timeout=1) == 7  # the place is free again
    with pytest.raises(ZeroDivisionError):
        await models._on_own_thread(lambda: 1 / 0, timeout=1)
    assert await models._on_own_thread(lambda: 8, timeout=1) == 8


def test_ollama_models_are_noticed_but_not_offered(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    blobs = pc.home / ".ollama" / "models" / "blobs"
    blobs.mkdir(parents=True)
    present = pc.real_ollama
    assert present(s(pc.home), {}, "win32") is False  # an empty store
    (blobs / "sha256-0123").write_bytes(b"GGUF" + b"\0" * 64)
    assert present(s(pc.home), {}, "win32") is True
    assert present(s(pc.root / "nobody"), {}, "win32") is False
    assert present(s(pc.root / "nobody"), {"OLLAMA_MODELS": s(pc.home / ".ollama" / "models")}, "win32") is True
    assert present(s(pc.root / "nobody"), {"OLLAMA_MODELS": "relative"}, "win32") is False
    assert present(s(pc.home), {}, "darwin") is True
    # Ollama's files are no .gguf files: the search itself offers nothing there.
    assert pc.find()["folders"] == []
    monkeypatch.setattr(models, "_ollama_models_present", lambda: True)
    assert pc.find() == {"folders": [], "complete": True, "ollama": True}
    monkeypatch.setattr(models, "_ollama_models_present", lambda: 1 / 0)
    assert pc.find() == {"folders": [], "complete": True, "ollama": False}


def test_the_real_pc_can_be_asked_without_trouble() -> None:
    """The functions that ask the system itself (no fakes): they answer on every platform."""
    assert os.path.isabs(models._home_dir())
    places = models._user_places()
    assert [label for label, _p in places] == ["Desktop", "Documents", "Downloads"]
    assert all(os.path.isabs(p) for _l, p in places)
    drives = models._drives()
    if sys.platform == "win32":
        assert drives and all(len(root) == 3 and root[1:] == ":\\" for root, _k in drives)
        assert models._drive_kind(os.path.splitdrive(models._home_dir())[0] + "\\") == models.DRIVE_FIXED
        assert models._drive_kind("1:\\") == ""
        assert models._path_kind("\\\\server\\share\\x") == models.DRIVE_NETWORK
    else:
        assert drives == [] and models._path_kind("/anything") == models.DRIVE_FIXED
    assert isinstance(models._ollama_models_present(), bool)
    assert models._app_model_dirs()


# ---------------------------------------------------------------------------
# The folder dialog: which paths it takes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [None, 5, 1.5, True, ["C:\\Models"], {"path": "x"}, b"C:\\Models"])
def test_a_path_must_be_text(bad: Any) -> None:
    with pytest.raises(UserError) as e:
        models.browse_path(bad)
    assert e.value.status == 400 and e.value.message == models.MSG_FOLDER_PATH


@pytest.mark.parametrize("text, path", [
    ("", ""), ("   ", ""), ('""', ""),
    ("C:\\AI\\Models", "C:\\AI\\Models"),
    ("c:/AI/Models/", "c:\\AI\\Models"),
    ('"D:\\My Models"', "D:\\My Models"),
    ("  D:\\AI  ", "D:\\AI"),
    ("C:", "C:\\"), ("C:\\", "C:\\"), ("C:/", "C:\\"),
    ("C:\\AI\\..\\Models\\.\\x", "C:\\Models\\x"),
    ("C:\\..\\..\\Windows", "C:\\Windows"),
    ("\\\\nas\\share\\models", "\\\\nas\\share\\models"),
    ("//nas/share/models/", "\\\\nas\\share\\models"),
    ("C:\\Модели\\模型", "C:\\Модели\\模型"),
])
def test_windows_paths_are_tidied(monkeypatch: pytest.MonkeyPatch, text: str, path: str) -> None:
    monkeypatch.setattr(models, "IS_WINDOWS", True)
    assert models.browse_path(text) == path


@pytest.mark.parametrize("text", [
    "Models", "AI\\Models", ".\\Models", "..\\..\\Windows", "\\Windows", "/etc", "C:Models", "C",
    "\\\\?\\C:\\Windows", "\\\\.\\PhysicalDrive0", "\\\\?\\UNC\\nas\\share", "//./pipe/x", "//?/C:/x", "\\\\", "\\\\\\",
    "C:\\Models\\file.gguf:stream", "C:\\Models:$DATA", "\\\\nas\\share\\x:y", "CON:", "C:\\a\x00b", "C:\\a\nb",
    "C:\\a\x7fb", "C:\\" + "a" * 1100, "file:///C:/Models", "http://example.com/x", "%USERPROFILE%\\Models",
    "$HOME/models",
])
def test_windows_paths_that_are_refused(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr(models, "IS_WINDOWS", True)
    with pytest.raises(UserError) as e:
        models.browse_path(text)
    assert e.value.status == 400 and e.value.message == models.MSG_FOLDER_PATH


def test_paths_on_other_systems(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(models, "IS_WINDOWS", False)
    posix = os.sep == "/"
    if posix:
        assert models.browse_path("/home/me/models/") == "/home/me/models"
        assert models.browse_path("/a/b/../../../etc/./x") == "/etc/x"
        assert models.browse_path("//server/share") == "/server/share"
        assert models.browse_path("/") == "/"
    for bad in ("models", "./models", "../x", "C:\\Models", "/a\x00b", "/a\tb", "/" + "a" * 1100):
        with pytest.raises(UserError):
            models.browse_path(bad)


def test_a_tilde_is_the_users_own_folder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert models.browse_path("~") == models.browse_path(str(tmp_path))
    assert models.browse_path("~/Models") == models.browse_path(str(tmp_path / "Models"))
    with pytest.raises(UserError):
        models.browse_path("~someone/Models")


# ---------------------------------------------------------------------------
# The folder dialog: what a listing says
# ---------------------------------------------------------------------------


def test_the_top_of_the_dialog_lists_places_and_drives(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    (pc.home / "Downloads").rmdir()  # a place that doesn't exist is left out
    out = models.list_folder_sync("")
    assert out["path"] == "" and out["parent"] is None and out["usable"] is False and out["error"] == ""
    places = [f for f in out["folders"] if f["kind"] == "place"]
    assert [(f["name"], f["path"]) for f in places] == [
        ("Desktop", s(pc.home / "Desktop")), ("Documents", s(pc.home / "Documents")),
        ("Your user folder", s(pc.home))]
    drives = [f for f in out["folders"] if f["kind"] == "drive"]
    if sys.platform != "win32":
        assert [(f["name"], f["path"]) for f in drives] == [("This computer", os.sep)]
    # As Windows shows them.
    monkeypatch.setattr(models, "IS_WINDOWS", True)
    monkeypatch.setattr(models, "_drives", lambda: [("C:\\", models.DRIVE_FIXED), ("E:\\", models.DRIVE_REMOVABLE),
                                                    ("Z:\\", models.DRIVE_NETWORK)])
    monkeypatch.setattr(models, "_user_places", lambda: [
        ("Desktop", s(pc.home / "Desktop")), ("Documents", "\\\\nas\\home\\Documents"), ("Downloads", "relative")])
    out = models.list_folder_sync("")
    assert [(f["name"], f["path"], f["kind"]) for f in out["folders"]] == [
        ("Desktop", s(pc.home / "Desktop"), "place"), ("Your user folder", s(pc.home), "place"),
        ("Local disk (C:)", "C:\\", "drive"), ("Removable drive (E:)", "E:\\", "drive"),
        ("Network drive (Z:)", "Z:\\", "drive")]
    assert all("models" not in f for f in out["folders"])  # no drive is opened for this list


def test_a_listing_gives_sub_folders_by_name_and_marks_those_with_models(pc: PC) -> None:
    d = pc.drive / "AI"
    mk(d / "Chat" / "a-Q4_K_M.gguf")
    mk(d / "Chat" / "big-00001-of-00002.gguf")
    write_gguf(d / "Chat" / "big-00002-of-00002.gguf", [("split.no", U32, 1)])
    mkproj(d / "Chat" / "mmproj-a-F16.gguf")
    mk(d / "nested" / "one" / "two" / "b-Q4_K_M.gguf")
    (d / "Empty").mkdir()
    (d / ".git").mkdir()
    (d / "$RECYCLE.BIN").mkdir()
    (d / "notes.txt").write_text("private", encoding="utf-8")
    mk(d / "top-Q4_K_M.gguf")
    out = models.list_folder_sync(s(d))
    assert out["path"] == s(d) and out["name"] == "AI" and out["parent"] == s(pc.drive)
    assert out["usable"] is True and out["error"] == "" and out["truncated"] is False
    assert out["folders"] == [
        {"name": "Chat", "path": s(d / "Chat"), "models": 2},
        {"name": "Empty", "path": s(d / "Empty"), "models": 0},
        {"name": "nested", "path": s(d / "nested"), "models": 1},
    ]
    assert out["models"] == 4  # with the one right in the folder
    # Nothing but names: no file names, sizes or dates.
    assert set(out) == {"path", "name", "parent", "folders", "models", "truncated", "usable", "error"}
    assert "notes.txt" not in str(out) and "gguf" not in str(out)
    # The count is what adding the folder would bring in.
    assert out["models"] == len([m for m in models.scan_sync([s(d)], []) if m.usable])


def test_a_listing_counts_no_deeper_than_the_scan_reads(pc: PC) -> None:
    d = pc.drive / "Deep"
    inside = d.joinpath(*"abcd"[:models.MAX_DEPTH])
    mk(inside / "in-reach-Q4_K_M.gguf")
    mk(inside / "more" / "too-deep-Q4_K_M.gguf")
    out = models.list_folder_sync(s(d))
    assert out["models"] == 1 == len(models.scan_sync([s(d)], []))


def test_a_listing_reads_no_file(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    mk(pc.drive / "AI" / "a-Q4_K_M.gguf")
    monkeypatch.setattr("builtins.open", lambda *a, **kw: pytest.fail("the folder dialog must not open files"))
    monkeypatch.setattr(models, "read_meta", lambda path: pytest.fail("the folder dialog must not read models"))
    out = models.list_folder_sync(s(pc.drive))
    monkeypatch.undo()
    assert out["folders"] == [{"name": "AI", "path": s(pc.drive / "AI"), "models": 1}]


def test_hidden_and_system_folders_are_not_listed(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("Hidden", "System", "Plain"):
        mk(pc.drive / name / "a-Q4_K_M.gguf")
        mk(pc.drive / "Plain" / name / "a-Q4_K_M.gguf")
    attrs = {"Hidden": models._FILE_ATTRIBUTE_HIDDEN, "System": models._FILE_ATTRIBUTE_SYSTEM}
    monkeypatch.setattr(models, "_entry_attrs", lambda entry: attrs.get(entry.name, 0))
    out = models.list_folder_sync(s(pc.drive))
    assert out["folders"] == [{"name": "Plain", "path": s(pc.drive / "Plain"), "models": 2}]


def test_a_linked_folder_is_listed_but_not_looked_into(pc: PC) -> None:
    elsewhere = pc.root / "elsewhere"
    mk(elsewhere / "a-Q4_K_M.gguf")
    _symlink(elsewhere, pc.drive / "Link", is_dir=True)
    mk(pc.drive / "Sub" / "b-Q4_K_M.gguf")
    _symlink(elsewhere, pc.drive / "Sub" / "Inner link", is_dir=True)
    out = models.list_folder_sync(s(pc.drive))
    assert out["folders"] == [{"name": "Link", "path": s(pc.drive / "Link")},
                              {"name": "Sub", "path": s(pc.drive / "Sub"), "models": 1}]


def test_long_listings_are_cut(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("c", "A", "b", "D"):
        (pc.drive / name).mkdir()
    monkeypatch.setattr(models, "LIST_MAX_FOLDERS", 3)
    out = models.list_folder_sync(s(pc.drive))
    assert [f["name"] for f in out["folders"]] == ["A", "b", "c"] and out["truncated"] is True


def test_counting_stops_when_time_is_up(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("a", "b", "c"):
        mk(pc.drive / name / "x-Q4_K_M.gguf")
    monkeypatch.setattr(models, "LIST_PEEK_SECONDS", 0.0)
    out = models.list_folder_sync(s(pc.drive))
    assert out["folders"] == [{"name": n, "path": s(pc.drive / n)} for n in ("a", "b", "c")]
    assert out["usable"] is True and out["error"] == ""


def test_folders_that_cannot_be_listed_say_why(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    file = pc.drive / "model.gguf"
    file.write_bytes(b"GGUF")
    gone = models.list_folder_sync(s(pc.drive / "nope"))
    assert gone["error"] == models.MSG_FOLDER_GONE and gone["usable"] is False and gone["folders"] == []
    assert gone["path"] == s(pc.drive / "nope") and gone["parent"] == s(pc.drive)
    assert models.list_folder_sync(s(file))["error"] == models.MSG_FOLDER_IS_FILE

    def failing(error: OSError) -> None:
        def scandir(path: Any) -> Any:
            raise error
        monkeypatch.setattr(os, "scandir", scandir)

    failing(PermissionError(13, "Access is denied"))
    assert models.list_folder_sync(s(pc.drive))["error"] == models.MSG_FOLDER_DENIED
    failing(OSError(5, "Input/output error"))
    assert models.list_folder_sync(s(pc.drive))["error"] == models.MSG_FOLDER_AWAY
    not_ready = PermissionError(13, "The device is not ready")
    not_ready.winerror = 21  # type: ignore[attr-defined]
    failing(not_ready)
    assert models.list_folder_sync(s(pc.drive))["error"] == models.MSG_FOLDER_AWAY
    for text in (models.MSG_FOLDER_GONE, models.MSG_FOLDER_IS_FILE, models.MSG_FOLDER_DENIED,
                 models.MSG_FOLDER_AWAY, models.MSG_FOLDER_SLOW, models.MSG_FOLDER_NETWORK, models.MSG_FOLDER_PATH,
                 models.MSG_FILES_BUSY):
        assert "Errno" not in text and "scandir" not in text and text.endswith(".")


def test_a_sub_folder_that_cannot_be_opened_is_still_listed(pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    (pc.drive / "Locked").mkdir()
    mk(pc.drive / "Open" / "a-Q4_K_M.gguf")
    real_scandir = os.scandir

    def scandir(path: Any) -> Any:
        if os.path.basename(os.fspath(path)) == "Locked":
            raise PermissionError(13, "Access is denied")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    out = models.list_folder_sync(s(pc.drive))
    assert out["folders"] == [{"name": "Locked", "path": s(pc.drive / "Locked"), "models": 0},
                              {"name": "Open", "path": s(pc.drive / "Open"), "models": 1}]


def test_folders_on_other_computers_are_never_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(models, "IS_WINDOWS", True)
    monkeypatch.setattr(os, "scandir", lambda path: pytest.fail("a network path must not be opened"))
    out = models.list_folder_sync("\\\\nas\\share\\models")
    assert out == {"path": "\\\\nas\\share\\models", "name": "models", "parent": "", "folders": [], "models": 0,
                   "truncated": False, "usable": True, "error": models.MSG_FOLDER_NETWORK}


async def test_listing_checks_the_path_and_gives_up_on_a_drive_that_does_not_answer(
        pc: PC, monkeypatch: pytest.MonkeyPatch) -> None:
    mk(pc.drive / "AI" / "a-Q4_K_M.gguf")
    out = await models.list_folder(s(pc.drive) + os.sep + "AI" + os.sep + ".." + os.sep)
    assert out["path"] == s(pc.drive) and [f["name"] for f in out["folders"]] == ["AI"]
    assert (await models.list_folder(""))["parent"] is None
    for bad in ("relative", None, 7, "a\x00b"):
        with pytest.raises(UserError) as e:
            await models.list_folder(bad)
        assert e.value.status == 400
    release = threading.Event()
    monkeypatch.setattr(models, "list_folder_sync", lambda path: release.wait(10))
    monkeypatch.setattr(models, "LIST_SECONDS", -0.8)  # the caller waits 0.2 s
    started = time.monotonic()
    try:
        out = await models.list_folder(s(pc.drive))
    finally:
        release.set()
    assert time.monotonic() - started < 5
    assert out["error"] == models.MSG_FOLDER_SLOW and out["usable"] is False and out["path"] == s(pc.drive)


# ---------------------------------------------------------------------------
# In the app
# ---------------------------------------------------------------------------


async def test_the_app_searches_once_at_a_time_and_skips_what_it_reads(make_app, monkeypatch, tmp_path) -> None:  # noqa: F811
    app = (await make_app()).app
    app.config.update(lambda c: c["settings"].__setitem__("modelFolders", ["C:\\Models", "D:\\AI"]))
    calls: list[tuple[list[str], list[str], threading.Event]] = []
    gate = asyncio.Event()

    async def find(known: list[str], skip: list[str], *, cancel: threading.Event) -> dict[str, Any]:
        calls.append((known, skip, cancel))
        await gate.wait()
        return {"folders": [{"path": "E:\\LLM"}], "complete": not cancel.is_set(), "ollama": False}

    monkeypatch.setattr(models, "find_model_folders", find)
    first = asyncio.ensure_future(app.find_models())
    second = asyncio.ensure_future(app.find_models())
    await asyncio.sleep(0.05)
    assert len(calls) == 1
    known, skip, cancel = calls[0]
    assert known == ["C:\\Models", "D:\\AI"]
    assert skip == [models.hf_cache_dir(), str(app.paths.data_dir)]
    gate.set()
    assert await first == await second == {"folders": [{"path": "E:\\LLM"}], "complete": True, "ollama": False}
    # Asking again later looks again.
    await app.find_models()
    assert len(calls) == 2

    # Cancelling ends the search that is running; one asked for after that starts afresh.
    gate.clear()
    running = asyncio.ensure_future(app.find_models())
    await asyncio.sleep(0.05)
    await app.cancel_find_models()
    assert calls[2][2].is_set()
    again = asyncio.ensure_future(app.find_models())
    await asyncio.sleep(0.05)
    assert len(calls) == 3  # still waiting for the cancelled one to end
    gate.set()
    assert (await running)["complete"] is False
    assert (await again)["complete"] is True and len(calls) == 4 and not calls[3][2].is_set()

    # A caller that goes away doesn't end the search for the others.
    gate.clear()
    leaving = asyncio.ensure_future(app.find_models())
    staying = asyncio.ensure_future(app.find_models())
    await asyncio.sleep(0.05)
    leaving.cancel()
    gate.set()
    assert (await staying)["complete"] is True
    await app.cancel_find_models()  # nothing running: harmless


async def test_the_app_lists_folders_through_the_checked_path(make_app, tmp_path) -> None:  # noqa: F811
    app = (await make_app()).app
    (tmp_path / "Models").mkdir()
    out = await app.list_folder(str(tmp_path))
    assert "Models" in [f["name"] for f in out["folders"]]
    with pytest.raises(UserError):
        await app.list_folder("not/a/full/path")


# ---------------------------------------------------------------------------
# The gateway: for the PC itself only
# ---------------------------------------------------------------------------

FILE_ROUTES = [("/api/models/find", {}, "find_models"), ("/api/models/find/cancel", {}, "cancel_find_models"),
               ("/api/folders/list", {"path": ""}, "list_folder")]


async def test_the_pc_can_search_and_list(client, backend) -> None:  # noqa: F811
    r = await client.post("/api/models/find", json={}, headers=local(client))
    assert r.status == 200
    body = await r.json()
    assert body["complete"] is True and body["ollama"] is False
    assert set(body["folders"][0]) == {"path", "name", "app", "models", "sizeBytes", "names"}
    r = await client.post("/api/models/find/cancel", json={}, headers=local(client))
    assert r.status == 200 and await r.json() == {"ok": True}
    r = await client.post("/api/folders/list", json={"path": "/home/me"}, headers=local(client))
    assert r.status == 200 and (await r.json())["folders"][0]["name"] == "Models"
    r = await client.post("/api/folders/list", json={}, headers=local(client))  # no path: the list of places
    assert r.status == 200 and (await r.json())["parent"] is None
    assert backend.called("find_models") == [()] and backend.called("cancel_find_models") == [()]
    assert backend.called("list_folder") == [("/home/me",), ("",)]
    assert r.headers.get("Cache-Control", "").startswith("no-store") or "no-cache" in r.headers.get("Cache-Control", "")


async def test_paired_devices_cannot_look_at_the_pcs_folders(client, backend) -> None:  # noqa: F811
    token, _ = await paired(client, name="Phone")
    browser, _ = await paired(client, name="Laptop", kind="browser")
    for path, body, call in FILE_ROUTES:
        for headers in (bearer(token), bearer(browser), remote(Cookie=f"architect_token={browser}",
                                                                 Origin="https://pc.tail1234.ts.net")):
            r = await client.post(path, json=body, headers=headers)
            assert r.status == 403, (path, await r.text())
            assert (await r.json())["error"] == server_mod.MSG_PC_ONLY_FILES
        # ... whatever they send along.
        r = await client.post(path, json={"path": "C:\\Users"}, headers=bearer(token))
        assert r.status == 403
        assert not backend.called(call)
        # A device that isn't paired gets nothing at all.
        r = await client.post(path, json=body, headers=remote())
        assert r.status == 401 and not backend.called(call)
    assert "PC itself" in server_mod.MSG_PC_ONLY_FILES and "security" in server_mod.MSG_PC_ONLY_FILES


async def test_another_web_site_cannot_use_the_file_routes(client, backend) -> None:  # noqa: F811
    for path, body, call in FILE_ROUTES:
        # A page of another site open in the PC's browser (CSRF) ...
        r = await client.post(path, json=body, headers={"Origin": "https://evil.example"})
        assert r.status == 403, path
        # ... a form post, which a browser sends without asking first ...
        r = await client.post(path, data="path=", headers=local(client, **{
            "Content-Type": "application/x-www-form-urlencoded"}))
        assert r.status in (400, 403, 415), path
        r = await client.post(path, data='{"path": ""}', headers=local(client, **{"Content-Type": "text/plain"}))
        assert r.status in (400, 403, 415), path
        # ... or a name that points at this PC (DNS rebinding).
        r = await client.post(path, json=body, headers={"Host": f"evil.example:{client.port}",
                                                        "Origin": f"http://evil.example:{client.port}"})
        assert r.status == 403, path
        # They change nothing, but they are not for GET either.
        assert (await client.get(path, headers=local(client))).status in (404, 405)
        assert not backend.called(call)


@pytest.mark.parametrize("path", [5, None, ["C:\\"], {"a": 1}, True, "C:\\a\x00b", "C:\\a\nb", "/a\x7f", "x" * 1025])
async def test_the_folder_route_checks_what_it_is_sent(client, backend, path: Any) -> None:  # noqa: F811
    r = await client.post("/api/folders/list", json={"path": path}, headers=local(client))
    assert r.status == 400 and (await r.json())["error"] == server_mod.MSG_FOLDER_PATH_TYPE
    assert not backend.called("list_folder")


async def test_the_folder_route_passes_on_plain_errors(client, backend) -> None:  # noqa: F811
    r = await client.post("/api/folders/list", data="[1, 2]", headers=local(client, **{
        "Content-Type": "application/json"}))
    assert r.status == 400
    r = await client.post("/api/folders/list", data="{not json", headers=local(client, **{
        "Content-Type": "application/json"}))
    assert r.status == 400
    backend.failures["list_folder"] = UserError(models.MSG_FOLDER_PATH)
    r = await client.post("/api/folders/list", json={"path": "relative\\path"}, headers=local(client))
    assert r.status == 400 and (await r.json())["error"] == models.MSG_FOLDER_PATH
    backend.failures["find_models"] = UserError(models.MSG_FILES_BUSY, 503)
    r = await client.post("/api/models/find", json={}, headers=local(client))
    assert r.status == 503 and (await r.json())["error"] == models.MSG_FILES_BUSY
    # Odd but harmless paths reach the backend as they are (it checks them: models.browse_path).
    del backend.failures["list_folder"]
    for odd in ("..\\..\\Windows", "C:\\Users\\..\\..", "\\\\?\\C:\\", "~", "C:/models/", "ünïcödé/模型", " "):
        r = await client.post("/api/folders/list", json={"path": odd}, headers=local(client))
        assert r.status == 200, odd
        assert backend.called("list_folder")[-1] == (odd,)


async def test_api_keys_are_not_for_the_file_routes(client, backend) -> None:  # noqa: F811
    token, dev = await paired(client, name="Script", kind="api")
    assert dev["kind"] == "api"
    for path, body, call in FILE_ROUTES:
        r = await client.post(path, json=body, headers=bearer(token))
        assert r.status == 403, path
        assert not backend.called(call)


# ---------------------------------------------------------------------------
# tools/ui_preview.py answers the same way (the web smoke test runs against it)
# ---------------------------------------------------------------------------


def test_the_preview_uses_the_same_words() -> None:
    assert preview.MSG_PC_ONLY_FILES == server_mod.MSG_PC_ONLY_FILES
    for name in ("MSG_FOLDER_PATH", "MSG_FOLDER_GONE", "MSG_FOLDER_DENIED", "MSG_FOLDER_AWAY", "MSG_FOLDER_NETWORK",
                 "MSG_FILES_BUSY"):
        assert getattr(preview, name) == getattr(models, name), name


async def test_the_preview_finds_folders_and_reads_the_one_that_is_added(preview_pc) -> None:  # noqa: F811
    c = preview_pc
    assert (await c.post("/__preview/find?kind=found&seconds=0")).status == 200
    out = await (await c.post("/api/models/find", json={})).json()
    assert out["complete"] is True and out["ollama"] is False
    assert [f["app"] for f in out["folders"]] == ["LM Studio", ""]
    for f in out["folders"]:
        assert set(f) == {"path", "name", "app", "models", "sizeBytes", "names"}
        assert f["models"] == len(f["names"]) >= 2 and f["sizeBytes"] > 0
    # Adding a folder goes through the settings; its models are in the list a moment later.
    before = {m["id"] for m in (await (await c.get("/api/models")).json())["models"]}
    settings = await (await c.get("/api/settings")).json()
    settings["modelFolders"].append("E:\\LLM")
    assert (await c.put("/api/settings", json=settings)).status == 200
    for _ in range(40):
        after = {m["id"] for m in (await (await c.get("/api/models")).json())["models"]}
        if after != before:
            break
        await asyncio.sleep(0.05)
    assert after - before == {"mistral-small-4-24b-Q4_K_M"}
    # What Architect reads already is not offered again.
    settings = await (await c.get("/api/settings")).json()
    settings["modelFolders"].append("D:\\AI\\Models")
    await c.put("/api/settings", json=settings)
    out = await (await c.post("/api/models/find", json={})).json()
    assert [f["path"] for f in out["folders"]] == ["D:\\LM Studio\\models"]
    # The other endings a page must cope with.
    for kind, want in (("none", (0, True, False)), ("ollama", (0, True, True)), ("partial", (1, False, False))):
        await c.post(f"/__preview/find?kind={kind}&seconds=0")
        out = await (await c.post("/api/models/find", json={})).json()
        assert (len(out["folders"]), out["complete"], out["ollama"]) == want, kind
    await c.post("/__preview/find?kind=busy")
    r = await c.post("/api/models/find", json={})
    assert r.status == 503 and (await r.json())["error"] == models.MSG_FILES_BUSY
    assert (await c.post("/__preview/find?kind=sideways")).status == 400
    assert (await c.post("/__preview/find?kind=none&seconds=soon")).status == 400
    # A search that takes long ends when it is cancelled.
    await c.post("/__preview/find?kind=found&seconds=30")
    search = asyncio.ensure_future(c.post("/api/models/find", json={}))
    await asyncio.sleep(0.1)
    assert await (await c.post("/api/models/find/cancel", json={})).json() == {"ok": True}
    out = await (await asyncio.wait_for(search, 5)).json()
    assert out == {"folders": [], "complete": False, "ollama": False}


async def test_the_preview_lists_folders_like_the_real_thing(preview_pc) -> None:  # noqa: F811
    c = preview_pc

    async def ls(path: Any) -> dict[str, Any]:
        r = await c.post("/api/folders/list", json={"path": path})
        return {**(await r.json()), "_status": r.status}

    keys = {"path", "name", "parent", "folders", "models", "truncated", "usable", "error", "_status"}
    top = await ls("")
    assert set(top) == keys and top["parent"] is None and top["usable"] is False and top["path"] == ""
    assert [f["kind"] for f in top["folders"]] == ["place"] * 4 + ["drive"] * 4
    d = await ls("d:")
    assert set(d) == keys and d["path"] == "D:\\" and d["parent"] == "" and d["usable"] is True
    assert {f["name"]: f["models"] for f in d["folders"]}["AI"] == 3
    assert all(set(f) == {"name", "path", "models"} for f in d["folders"])
    ai = await ls("D:/AI/Models/")
    assert ai["path"] == "D:\\AI\\Models" and ai["parent"] == "D:\\AI" and ai["models"] == 3
    assert (await ls("D:\\AI"))["parent"] == "D:\\"
    assert (await ls("D:\\Private")) | {"folders": []} == {
        "path": "D:\\Private", "name": "Private", "parent": "D:\\", "folders": [], "models": 0, "truncated": False,
        "usable": False, "error": models.MSG_FOLDER_DENIED, "_status": 200}
    assert (await ls("Z:\\"))["error"] == models.MSG_FOLDER_AWAY
    assert (await ls("D:\\Nowhere"))["error"] == models.MSG_FOLDER_GONE
    nas = await ls("\\\\nas\\models")
    assert nas["usable"] is True and nas["error"] == models.MSG_FOLDER_NETWORK and nas["folders"] == []
    for bad in ("Models", "..\\x", "D:\\AI\\..\\..", "\\\\?\\C:\\", "C:\\a:b"):
        out = await ls(bad)
        assert out["_status"] == 400 and out["error"] == models.MSG_FOLDER_PATH, bad
    for bad in (5, None, ["C:\\"], "C:\\a\nb", "x" * 1025):
        out = await ls(bad)
        assert out["_status"] == 400 and out["error"] == server_mod.MSG_FOLDER_PATH_TYPE, bad
    assert not any(f["name"].startswith(".") for f in (await ls("C:\\Users\\Alex"))["folders"])


async def test_the_preview_keeps_paired_devices_out_of_the_pcs_folders(device) -> None:  # noqa: F811
    for path, body, _call in FILE_ROUTES:
        r = await device.post(path, json=body)
        assert r.status == 403 and (await r.json())["error"] == server_mod.MSG_PC_ONLY_FILES, path
