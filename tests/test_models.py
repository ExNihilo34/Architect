"""Tests for architect/models.py: names, folder scan, scan cache, fit verdicts, catalog."""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from architect import models
from architect.gguf import GGUFMeta
from architect.models import (
    CATALOG,
    GiB,
    LocalModel,
    auto_context,
    catalog_for,
    fit_verdict,
    friendly_from_router_id,
    friendly_name,
    hf_cache_dir,
    load_scan_cache,
    quant_from_filename,
    quant_name,
    save_scan_cache,
    scan,
)
from architect.schema import ModelSettings
from tests.test_gguf import ARR, STR, U32, model_kvs, projector_kvs, write_gguf


@pytest.fixture(autouse=True)
def _fresh_meta_cache() -> None:
    models._meta_cache.clear()


def mk(path: Path, **kw: Any) -> Path:
    """Write a small model GGUF; ``pad_to`` / ``tensor_count`` go to the writer."""
    writer = {k: kw.pop(k) for k in ("pad_to", "tensor_count") if k in kw}
    return write_gguf(path, model_kvs(**kw), **writer)


def mkproj(path: Path, **kw: Any) -> Path:
    return write_gguf(path, projector_kvs(**kw))


# ---------------------------------------------------------------------------
# Quant names
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ftype, name", [
    (0, "F32"), (1, "F16"), (2, "Q4_0"), (3, "Q4_1"), (7, "Q8_0"), (8, "Q5_0"), (9, "Q5_1"), (10, "Q2_K"),
    (11, "Q3_K_S"), (12, "Q3_K_M"), (13, "Q3_K_L"), (14, "Q4_K_S"), (15, "Q4_K_M"), (16, "Q5_K_S"),
    (17, "Q5_K_M"), (18, "Q6_K"), (19, "IQ2_XXS"), (20, "IQ2_XS"), (21, "Q2_K_S"), (22, "IQ3_XS"),
    (23, "IQ3_XXS"), (24, "IQ1_S"), (25, "IQ4_NL"), (26, "IQ3_S"), (27, "IQ3_M"), (28, "IQ2_S"),
    (29, "IQ2_M"), (30, "IQ4_XS"), (31, "IQ1_M"), (32, "BF16"), (36, "TQ1_0"), (37, "TQ2_0"),
    (38, "MXFP4"), (39, "NVFP4"), (40, "Q1_0"), (41, "Q2_0"), (42, "F8_E4M3"),
    (1024 + 15, "Q4_K_M"),  # LLAMA_FTYPE_GUESSED flag
    (-1, ""), (5, ""), (999, ""),
])
def test_quant_name(ftype: int, name: str) -> None:
    assert quant_name(ftype) == name


@pytest.mark.parametrize("bad", [None, "15", 15.0, True])
def test_quant_name_bad_input(bad: Any) -> None:
    assert quant_name(bad) == ""


@pytest.mark.parametrize("file, quant", [
    ("gemma-4-12b-it-Q4_K_M.gguf", "Q4_K_M"),
    ("gemma-4-12b-it-q4_k_m.gguf", "Q4_K_M"),
    ("Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf", "UD-Q4_K_XL"),
    ("Qwen3.8-27B-UD-Q4_K_M.gguf", "UD-Q4_K_M"),
    ("Qwen3-8B-UD-IQ3_XXS.gguf", "UD-IQ3_XXS"),
    ("model.IQ3_XXS.gguf", "IQ3_XXS"),
    ("Meta-Llama-3.1-8B-Instruct.i1-IQ4_XS.gguf", "IQ4_XS"),
    ("phi-4-Q8_0.gguf", "Q8_0"),
    ("model-f16.gguf", "F16"),
    ("model-fp16.gguf", "F16"),
    ("model-BF16.gguf", "BF16"),
    ("gpt-oss-20b-mxfp4.gguf", "MXFP4"),
    ("Qwen3.6-35B-A3B-MXFP4_MOE.gguf", "MXFP4_MOE"),
    ("tinyllama-Q4_0.gguf", "Q4_0"),
    ("old-Q4_0_4_4.gguf", "Q4_0_4_4"),
    ("x-Q6_K.gguf", "Q6_K"),
    ("x-Q2_K_S.gguf", "Q2_K_S"),
    ("x-TQ1_0.gguf", "TQ1_0"),
    ("Qwen3.6-35B-A3B-BF16-00001-of-00002.gguf", "BF16"),
    ("C:\\Models\\Q8_0\\gemma-Q4_K_M.gguf", "Q4_K_M"),  # folder names don't count
    ("model_Q5_K_M.gguf", "Q5_K_M"),
    ("plain-model.gguf", ""),
    ("XQ4_K_M.gguf", ""),  # not a whole token
    ("", ""),
])
def test_quant_from_filename(file: str, quant: str) -> None:
    assert quant_from_filename(file) == quant


# ---------------------------------------------------------------------------
# Friendly names
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("meta, file, name", [
    (GGUFMeta(basename="gemma-4", size_label="12B", finetune="it"), "x.gguf", "Gemma 4 12B"),
    (GGUFMeta(basename="Gemma-4-12B-It", size_label="12B"), "x.gguf", "Gemma 4 12B"),
    (GGUFMeta(basename="Qwen3.6", size_label="35B-A3B", finetune="Instruct"), "x.gguf", "Qwen 3.6 35B-A3B"),
    (GGUFMeta(basename="Qwen3", size_label="30B-A3B", finetune="Coder-Instruct"), "x.gguf", "Qwen 3 30B-A3B Coder"),
    (GGUFMeta(basename="gpt-oss", size_label="20B"), "x.gguf", "GPT OSS 20B"),
    (GGUFMeta(basename="Mixtral", size_label="8x7B"), "x.gguf", "Mixtral 8x7B"),
    (GGUFMeta(name="Gemma 4 12b It"), "x.gguf", "Gemma 4 12B"),
    (GGUFMeta(name="Llama 3.1 8B Instruct", size_label="8B"), "x.gguf", "Llama 3.1 8B"),
    (GGUFMeta(name="Phi3"), "x.gguf", "Phi 3"),
    # junk metadata falls back to the file name
    (GGUFMeta(name="D:\\Diverses\\models"), "aquila-7b-Q4_0.gguf", "Aquila 7B"),
    (GGUFMeta(name="47b6801b24d15ff9bcd8c96dfaea0be9ed3a0301", finetune="47b6801b24d15ff9bcd8c96dfaea0be9ed3a0301"),
     "gemma-4-26b-a4b-it-Q4_K_M.gguf", "Gemma 4 26B-A4B"),
    (GGUFMeta(name="models"), "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf", "Qwen 3.6 35B-A3B"),
    (GGUFMeta(basename="model", name="Workspace"), "phi-4-Q8_0.gguf", "Phi 4"),
    (GGUFMeta(), "Meta-Llama-3.1-8B-Instruct.i1-IQ4_XS.gguf", "Meta Llama 3.1 8B"),
    (GGUFMeta(), "Qwen3.6-35B-A3B-BF16-00001-of-00002.gguf", "Qwen 3.6 35B-A3B"),
    (GGUFMeta(), "gemma-4-E4B-it-Q4_K_M.gguf", "Gemma 4 E4B"),
    (None, "C:\\Models\\gemma-4-12b-it-Q4_K_M.gguf", "Gemma 4 12B"),
    (GGUFMeta(), "Q4_K_M.gguf", "Q4_K_M"),  # nothing left but the quant: keep something
    (GGUFMeta(), "it.gguf", "It"),
])
def test_friendly_name(meta: GGUFMeta | None, file: str, name: str) -> None:
    assert friendly_name(meta, file) == name


def test_friendly_name_is_short() -> None:
    assert len(friendly_name(GGUFMeta(), "a-" * 200 + "b.gguf")) <= 80


def test_friendly_name_ignores_bad_size_label() -> None:
    assert friendly_name(GGUFMeta(basename="Gemma-4", size_label="abc def"), "x.gguf") == "Gemma 4"


@pytest.mark.parametrize("mid, expected", [
    ("unsloth/gemma-4-12b-it-GGUF:Q4_K_M", ("Gemma 4 12B It", "Q4_K_M")),
    ("unsloth/Qwen3.6-35B-A3B-GGUF:UD-Q4_K_XL", ("Qwen 3.6 35B-A3B", "UD-Q4_K_XL")),
    ("unsloth/Qwen3.8-27B-GGUF:q4_k_m", ("Qwen 3.8 27B", "Q4_K_M")),
    ("ggml-org/tiny-mock-GGUF:Q4_K_M", ("Tiny Mock", "Q4_K_M")),
    ("bartowski/google_gemma-4-12b-it-GGUF:Q6_K", ("Google Gemma 4 12B It", "Q6_K")),
    ("someone/Qwen3-8B-Q4_K_M-GGUF:Q4_K_M", ("Qwen 3 8B", "Q4_K_M")),
    ("openai/gpt-oss-20b-GGUF", ("GPT OSS 20B", "")),
    ("gemma-4-12b-it-Q4_K_M", ("Gemma 4 12B It", "Q4_K_M")),  # a folder model id
    ("Qwen3.6-35B-A3B-BF16", ("Qwen 3.6 35B-A3B", "BF16")),
    ("", ("Model", "")),
])
def test_friendly_from_router_id(mid: str, expected: tuple[str, str]) -> None:
    assert friendly_from_router_id(mid) == expected


# ---------------------------------------------------------------------------
# hf_cache_dir
# ---------------------------------------------------------------------------

_HF_VARS = ("LLAMA_CACHE", "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME", "XDG_CACHE_HOME")


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    for v in _HF_VARS:
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    return monkeypatch


@pytest.mark.parametrize("var, value, expected", [
    ("LLAMA_CACHE", "/c/llama", "/c/llama"),
    ("HF_HUB_CACHE", "/c/hub", "/c/hub"),
    ("HUGGINGFACE_HUB_CACHE", "/c/hfhub", "/c/hfhub"),
    ("HF_HOME", "/c/hf", os.path.join("/c/hf", "hub")),
    ("XDG_CACHE_HOME", "/c/xdg", os.path.join("/c/xdg", "huggingface", "hub")),
])
def test_hf_cache_dir_env(clean_env: pytest.MonkeyPatch, var: str, value: str, expected: str) -> None:
    clean_env.setenv(var, value)
    assert hf_cache_dir() == expected


def test_hf_cache_dir_precedence(clean_env: pytest.MonkeyPatch) -> None:
    for i, v in enumerate(_HF_VARS):
        clean_env.setenv(v, f"/p{i}")
    assert hf_cache_dir() == "/p0"
    clean_env.setenv("LLAMA_CACHE", "")  # empty counts as unset, like llama.cpp
    assert hf_cache_dir() == "/p1"


def test_hf_cache_dir_default(clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert hf_cache_dir() == os.path.join(str(tmp_path / "home"), ".cache", "huggingface", "hub")


# ---------------------------------------------------------------------------
# Scan
# ---------------------------------------------------------------------------


async def test_scan_single_model(tmp_path: Path) -> None:
    p = mk(tmp_path / "Models" / "gemma-4-12b-it-Q4_K_M.gguf", arch="gemma4", basename="gemma-4",
           size_label="12B", finetune="it", context=262144, pad_to=5000)
    [m] = await scan([str(tmp_path / "Models")], [])
    assert m == LocalModel(
        id="gemma-4-12b-it-Q4_K_M", name="Gemma 4 12B", path=str(p), shards=[], mmproj="", size_bytes=5000,
        quant="Q4_K_M", params="12B", arch="gemma4", context_max=262144, moe=False, mtime=p.stat().st_mtime,
        usable=True, problem="")


async def test_scan_quant_falls_back_to_file_type(tmp_path: Path) -> None:
    mk(tmp_path / "my-model.gguf", file_type=7)
    [m] = await scan([str(tmp_path)], [])
    assert m.quant == "Q8_0"


async def test_scan_params_from_file_name(tmp_path: Path) -> None:
    mk(tmp_path / "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf", arch="qwen3moe", experts=128)
    [m] = await scan([str(tmp_path)], [])
    assert (m.params, m.moe, m.quant, m.name) == ("35B-A3B", True, "UD-Q4_K_XL", "Qwen 3.6 35B-A3B")


async def test_scan_runs_in_a_worker_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[int] = []
    monkeypatch.setattr(models, "scan_sync", lambda f, s: seen.append(threading.get_ident()) or [])
    assert await scan([str(tmp_path)], []) == []
    assert seen and seen[0] != threading.get_ident()


async def test_scan_depth_limit(tmp_path: Path) -> None:
    deep = tmp_path / "a" / "b" / "c" / "d"
    mk(deep / "four.gguf")
    mk(deep / "e" / "five.gguf")
    ids = [m.id for m in await scan([str(tmp_path)], [])]
    assert ids == ["four"]


async def test_scan_skips_special_folders(tmp_path: Path) -> None:
    mk(tmp_path / "ok" / "good.gguf")
    for d in (".hidden", "node_modules", "$RECYCLE.BIN", "System Volume Information", "hf-cache"):
        mk(tmp_path / d / f"bad-{len(d)}.gguf")
    ids = [m.id for m in await scan([str(tmp_path)], [str(tmp_path / "hf-cache")])]
    assert ids == ["good"]


async def test_scan_skips_root_inside_skip_dir(tmp_path: Path) -> None:
    cache = tmp_path / "hub"
    mk(cache / "models--a--b" / "snapshots" / "x" / "m.gguf")
    assert await scan([str(cache), str(cache / "models--a--b")], [str(cache)]) == []


async def test_scan_hidden_root_is_scanned(tmp_path: Path) -> None:
    root = tmp_path / ".lmstudio" / "models"
    mk(root / "lmstudio-community" / "gemma-GGUF" / "gemma-Q4_K_M.gguf")
    assert [m.id for m in await scan([str(root)], [])] == ["gemma-Q4_K_M"]


async def test_scan_bad_folders_do_not_crash(tmp_path: Path) -> None:
    f = tmp_path / "file.txt"
    f.write_text("x")
    assert await scan([str(tmp_path / "missing"), str(f), "", "  ", None, 5, "a\x00b"], [None, ""]) == []  # type: ignore[list-item]
    assert await scan([], []) == []


async def test_scan_same_folder_twice_no_duplicates(tmp_path: Path) -> None:
    mk(tmp_path / "sub" / "m.gguf")
    found = await scan([str(tmp_path), str(tmp_path / "sub"), str(tmp_path)], [])
    assert [m.id for m in found] == ["m"]


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
async def test_scan_survives_symlink_loop(tmp_path: Path) -> None:
    mk(tmp_path / "a" / "m.gguf")
    os.symlink(tmp_path, tmp_path / "a" / "loop")
    assert [m.id for m in await scan([str(tmp_path)], [])] == ["m"]


async def test_scan_ignores_non_gguf_and_dotfiles(tmp_path: Path) -> None:
    mk(tmp_path / "m.gguf")
    mk(tmp_path / "._m.gguf")  # macOS resource fork
    (tmp_path / "m.gguf.part").write_bytes(b"GGUF")
    (tmp_path / "notes.txt").write_text("hi")
    assert [m.id for m in await scan([str(tmp_path)], [])] == ["m"]


async def test_scan_uppercase_extension(tmp_path: Path) -> None:
    mk(tmp_path / "Loud.GGUF")
    assert [m.id for m in await scan([str(tmp_path)], [])] == ["Loud"]


async def test_scan_skips_unreadable_and_special_files(tmp_path: Path) -> None:
    mk(tmp_path / "good.gguf")
    (tmp_path / "garbage.gguf").write_bytes(b"this is not a model at all, sorry" * 3)
    (tmp_path / "empty.gguf").write_bytes(b"")
    (tmp_path / "trunc.gguf").write_bytes((tmp_path / "good.gguf").read_bytes()[:40])
    mk(tmp_path / "vocab-only.gguf", tensor_count=0)
    mk(tmp_path / "lora.gguf", type_="adapter")
    mk(tmp_path / "imatrix.gguf", type_="imatrix")
    for prefix in ("mtp-", "dflash-", "dspark-", "eagle3-"):
        mk(tmp_path / f"{prefix}gemma.gguf")
    assert [m.id for m in await scan([str(tmp_path)], [])] == ["good"]


async def test_scan_split_model(tmp_path: Path) -> None:
    d = tmp_path / "BF16"
    p1 = mk(d / "Qwen3.6-35B-A3B-BF16-00001-of-00003.gguf", arch="qwen3moe", experts=128, file_type=32,
            pad_to=1000)
    p3 = write_gguf(d / "Qwen3.6-35B-A3B-BF16-00003-of-00003.gguf", [("split.no", U32, 2)], pad_to=3000)
    p2 = write_gguf(d / "Qwen3.6-35B-A3B-BF16-00002-of-00003.gguf", [("split.no", U32, 1)], pad_to=2000)
    [m] = await scan([str(tmp_path)], [])
    assert m.id == "Qwen3.6-35B-A3B-BF16"
    assert m.path == str(p1) and m.shards == [str(p2), str(p3)]
    assert m.size_bytes == 6000 and m.usable and m.moe and m.quant == "BF16"


async def test_scan_split_with_metadata_only_first_part(tmp_path: Path) -> None:
    mk(tmp_path / "big-00001-of-00002.gguf", tensor_count=0)
    write_gguf(tmp_path / "big-00002-of-00002.gguf", [("split.no", U32, 1)])
    [m] = await scan([str(tmp_path)], [])
    assert m.id == "big" and len(m.shards) == 1


async def test_scan_split_missing_part(tmp_path: Path) -> None:
    mk(tmp_path / "big-00001-of-00003.gguf")
    write_gguf(tmp_path / "big-00003-of-00003.gguf", [("split.no", U32, 2)])
    [m] = await scan([str(tmp_path)], [])
    assert not m.usable
    assert "3 files but only 2" in m.problem


async def test_scan_split_without_first_part_is_ignored(tmp_path: Path) -> None:
    write_gguf(tmp_path / "big-00002-of-00002.gguf", [("split.no", U32, 1)])
    assert await scan([str(tmp_path)], []) == []


async def test_scan_projector_pairing_prefers_f16(tmp_path: Path) -> None:
    d = tmp_path / "gemma"
    mk(d / "gemma-4-12b-it-Q4_K_M.gguf")
    for name in ("mmproj-F32.gguf", "mmproj-Q8_0.gguf", "mmproj-BF16.gguf", "mmproj-F16.gguf"):
        mkproj(d / name)
    mk(tmp_path / "other" / "solo.gguf")
    mkproj(tmp_path / "elsewhere" / "mmproj-F16.gguf")
    found = {m.id: m for m in await scan([str(tmp_path)], [])}
    assert set(found) == {"gemma-4-12b-it-Q4_K_M", "solo"}  # projectors are not models
    assert found["gemma-4-12b-it-Q4_K_M"].mmproj == str(d / "mmproj-F16.gguf")
    assert found["solo"].mmproj == ""  # projectors in other folders don't count


@pytest.mark.parametrize("names, expected", [
    (["mmproj-Q8_0.gguf", "mmproj-BF16.gguf"], "mmproj-BF16.gguf"),
    (["mmproj-Q8_0.gguf", "mmproj-F32.gguf"], "mmproj-Q8_0.gguf"),
    (["mmproj-model-f16.gguf"], "mmproj-model-f16.gguf"),
])
async def test_scan_projector_preference_order(tmp_path: Path, names: list[str], expected: str) -> None:
    mk(tmp_path / "m.gguf")
    for n in names:
        mkproj(tmp_path / n)
    [m] = await scan([str(tmp_path)], [])
    assert m.mmproj == str(tmp_path / expected)


async def test_scan_projector_detected_by_metadata(tmp_path: Path) -> None:
    mk(tmp_path / "llava-7b-Q4_K_M.gguf")
    write_gguf(tmp_path / "vision-encoder-f16.gguf", projector_kvs(clip_arch=False))
    [m] = await scan([str(tmp_path)], [])
    assert m.id == "llava-7b-Q4_K_M" and m.mmproj == str(tmp_path / "vision-encoder-f16.gguf")


async def test_scan_projector_rank_from_file_type(tmp_path: Path) -> None:
    mk(tmp_path / "m.gguf")
    mkproj(tmp_path / "mmproj-a.gguf", file_type=7)  # Q8_0
    mkproj(tmp_path / "mmproj-b.gguf", file_type=1)  # F16
    [m] = await scan([str(tmp_path)], [])
    assert m.mmproj.endswith("mmproj-b.gguf")


async def test_scan_projectors_matched_by_name_in_shared_folder(tmp_path: Path) -> None:
    mk(tmp_path / "Qwen3.8-27B-Q4_K_M.gguf", basename="Qwen3.8", size_label="27B")
    mk(tmp_path / "gemma-4-12b-it-Q4_K_M.gguf", basename="gemma-4", size_label="12B")
    mkproj(tmp_path / "mmproj-Qwen3.8-27B-f16.gguf")
    mkproj(tmp_path / "gemma-4-12b-it-mmproj-bf16.gguf")
    found = {m.id: m.mmproj for m in await scan([str(tmp_path)], [])}
    assert found == {
        "Qwen3.8-27B-Q4_K_M": str(tmp_path / "mmproj-Qwen3.8-27B-f16.gguf"),
        "gemma-4-12b-it-Q4_K_M": str(tmp_path / "gemma-4-12b-it-mmproj-bf16.gguf"),
    }


async def test_scan_projectors_matched_by_metadata(tmp_path: Path) -> None:
    mk(tmp_path / "a-Q4_K_M.gguf", name="Gemma 4 12B It")
    mk(tmp_path / "b-Q4_K_M.gguf", name="Qwen 3.8 27B")
    mkproj(tmp_path / "mmproj-F16.gguf", name="Qwen 3.8 27B")
    found = {m.id: m.mmproj for m in await scan([str(tmp_path)], [])}
    assert found == {"a-Q4_K_M": "", "b-Q4_K_M": str(tmp_path / "mmproj-F16.gguf")}


async def test_scan_generic_projector_not_guessed_for_mixed_folder(tmp_path: Path) -> None:
    mk(tmp_path / "gemma-4-12b-it-Q4_K_M.gguf")
    mk(tmp_path / "Qwen3.8-27B-Q4_K_M.gguf")
    mkproj(tmp_path / "mmproj-F16.gguf")
    assert all(m.mmproj == "" for m in await scan([str(tmp_path)], []))


async def test_scan_generic_projector_shared_by_quants_of_one_model(tmp_path: Path) -> None:
    mk(tmp_path / "gemma-4-12b-it-Q4_K_M.gguf")
    mk(tmp_path / "gemma-4-12b-it-Q8_0.gguf")
    mkproj(tmp_path / "mmproj-F16.gguf")
    found = await scan([str(tmp_path)], [])
    assert len(found) == 2 and all(m.mmproj == str(tmp_path / "mmproj-F16.gguf") for m in found)


@pytest.mark.skipif(sys.platform == "win32", reason="these characters are not allowed in Windows file names")
async def test_scan_projector_with_bad_characters_is_ignored(tmp_path: Path) -> None:
    mk(tmp_path / "m.gguf")
    mkproj(tmp_path / "mmproj-F16;x.gguf")
    mkproj(tmp_path / "mmproj-Q8_0.gguf")
    [m] = await scan([str(tmp_path)], [])
    assert m.mmproj == str(tmp_path / "mmproj-Q8_0.gguf") and m.usable


@pytest.mark.parametrize("folder, file, words", [
    ("My;Models", "m.gguf", "folder name contains ';'"),
    ("C# stuff", "m.gguf", "folder name contains '#'"),
    ("ok", "model#2.gguf", "file name contains '#'"),
    ("ok", "a;b#1.gguf", "file name contains ';' and '#'"),
    ("ok", "del\x7f.gguf", "file name contains a control character"),
])
async def test_scan_marks_paths_llama_cpp_cannot_read(tmp_path: Path, folder: str, file: str, words: str) -> None:
    mk(tmp_path / folder / file)
    [m] = await scan([str(tmp_path)], [])
    assert not m.usable
    assert words in m.problem and "llama.cpp can't read" in m.problem


@pytest.mark.parametrize("path, words", [
    ("C:\\Users\\Alex\\Models\\gemma.gguf", ""),
    ("C:\\Users\\Alex\\My;Models\\gemma.gguf", "The folder name contains ';'"),
    ("C:\\Users\\Alex\\Models\\gemma#1.gguf", "The file name contains '#'"),
    ("/home/j/a[1]/b#.gguf", "The file name contains '#'"),
    ("/home/j/[GGUF] Qwen3/qwen3-[Q4_K_M].gguf", ""),  # brackets are fine in values
    ("/home/j/a;b/c#.gguf", "The folder name contains ';'"),
    ("/home/j/odd\x7fname.gguf", "The file name contains a control character"),
    ("/home/j/odd\x1bname.gguf", "The file name contains a control character"),
    ("/home/j/caf\udce9/m.gguf", "The folder name contains a character Windows can't show as text"),
    ("/home/j/odd\nname.gguf", "The file name contains a line break"),
    ("/home/j/odd\r\nname.gguf", "The file name contains a line break"),
])
def test_path_problem(path: str, words: str) -> None:
    problem = models.path_problem(path)
    if not words:
        assert problem == ""
    else:
        assert problem.startswith(words) and problem.endswith("then rescan.")


async def test_scan_unique_stable_ids(tmp_path: Path) -> None:
    a = mk(tmp_path / "A" / "same-Q4_K_M.gguf")
    b = mk(tmp_path / "B" / "same-Q4_K_M.gguf")
    c = mk(tmp_path / "C" / "SAME-Q4_K_M.gguf")
    first = {m.path: m.id for m in await scan([str(tmp_path)], [])}
    assert first[str(a)] == "same-Q4_K_M"
    assert len({i.lower() for i in first.values()}) == 3
    assert all(models._ID_RE.match(i) for i in first.values())
    models._meta_cache.clear()
    again = {m.path: m.id for m in await scan([str(tmp_path)], [])}
    assert again == first
    assert first[str(b)].startswith("same-Q4_K_M-") and first[str(c)].startswith("SAME-Q4_K_M-")


async def test_scan_id_slug(tmp_path: Path) -> None:
    mk(tmp_path / "My Model (v2) +extra.gguf")
    mk(tmp_path / "日本語.gguf")
    ids = sorted(m.id for m in await scan([str(tmp_path)], []))
    assert ids == ["My-Model-v2-extra", "model"]


async def test_scan_sorted_by_name(tmp_path: Path) -> None:
    for n in ("zeta-1B", "Alpha-2B", "mid-3B"):
        mk(tmp_path / f"{n}.gguf")
    assert [m.name for m in await scan([str(tmp_path)], [])] == ["Alpha 2B", "Mid 3B", "Zeta 1B"]


async def test_scan_cloud_only_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cloud = mk(tmp_path / "gemma-4-12b-it-Q4_K_M.gguf")
    mk(tmp_path / "local-Q8_0.gguf")
    mkproj(tmp_path / "mmproj-F16.gguf")
    # Mark the "cloud" file by an unusual modification time: a directory listing on Windows
    # reports st_ino as 0, so the inode can't identify it there.
    cloud_mtime = 1_000_000_000
    os.utime(cloud, (cloud_mtime, cloud_mtime))
    real_attrs = models._file_attrs
    monkeypatch.setattr(models, "_file_attrs", lambda st: (
        models._FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS if int(st.st_mtime) == cloud_mtime else real_attrs(st)))
    real_read = models.read_meta

    def guarded_read(path: Any) -> GGUFMeta:
        assert Path(path) != cloud, "a cloud-only file must not be opened"
        return real_read(path)

    monkeypatch.setattr(models, "read_meta", guarded_read)
    found = {m.id: m for m in await scan([str(tmp_path)], [])}
    m = found["gemma-4-12b-it-Q4_K_M"]
    assert not m.usable and "OneDrive" in m.problem and m.name == "Gemma 4 12B" and m.mmproj == ""
    assert found["local-Q8_0"].usable


async def test_scan_reuses_metadata_until_file_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = mk(tmp_path / "m.gguf", context=4096)
    calls: list[str] = []
    real_read = models.read_meta
    monkeypatch.setattr(models, "read_meta", lambda path: calls.append(str(path)) or real_read(path))
    await scan([str(tmp_path)], [])
    await scan([str(tmp_path)], [])
    assert len(calls) == 1
    mk(p, context=8192)
    os.utime(p, (p.stat().st_atime, p.stat().st_mtime + 10))
    [m] = await scan([str(tmp_path)], [])
    assert len(calls) == 2 and m.context_max == 8192


async def test_scan_one_bad_candidate_does_not_break_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mk(tmp_path / "a.gguf")
    mk(tmp_path / "b.gguf")
    real = models._to_model

    def flaky(c: Any) -> LocalModel:
        if c.first.name == "a.gguf":
            raise RuntimeError("boom")
        return real(c)

    monkeypatch.setattr(models, "_to_model", flaky)
    assert [m.id for m in await scan([str(tmp_path)], [])] == ["b"]


async def test_scan_expands_user_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    mk(tmp_path / "Models" / "m.gguf")
    assert [m.id for m in await scan(["~/Models"], [])] == ["m"]


# ---------------------------------------------------------------------------
# Scan cache
# ---------------------------------------------------------------------------


def _lm(**kw: Any) -> LocalModel:
    base: dict[str, Any] = dict(id="m", name="M", path="/x/m.gguf", shards=[], mmproj="", size_bytes=1,
                                quant="Q4_K_M", params="1B", arch="llama", context_max=4096, moe=False, mtime=1.5)
    base.update(kw)
    return LocalModel(**base)


def test_scan_cache_round_trip(tmp_path: Path) -> None:
    items = [_lm(), _lm(id="b", shards=["/x/b-2.gguf"], mmproj="/x/mmproj.gguf", moe=True,
                        usable=False, problem="Something")]
    path = tmp_path / "models-cache.json"
    save_scan_cache(path, items)
    assert load_scan_cache(path) == items
    assert json.loads(path.read_text("utf-8"))["version"] == models.CACHE_VERSION


@pytest.mark.parametrize("content", [None, "", "{not json", "[]", '{"version": 99, "models": []}',
                                     '{"version": 1, "models": {}}'])
def test_scan_cache_missing_or_broken(tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "c.json"
    if content is not None:
        path.write_text(content, "utf-8")
    assert load_scan_cache(path) == []


def test_scan_cache_drops_bad_entries(tmp_path: Path) -> None:
    good = {"id": "ok", "path": "/x/ok.gguf"}
    entries = [
        good, dict(good),  # duplicate id
        "nope", {"id": "bad id!", "path": "/x"}, {"id": "nopath"}, {"id": "s", "path": "/x", "shards": [1]},
        {"id": "types", "path": "/x/t.gguf", "size_bytes": "big", "moe": "yes", "context_max": -5,
         "mtime": "now", "name": 7},
    ]
    (tmp_path / "c.json").write_text(json.dumps({"version": 1, "models": entries}), "utf-8")
    out = load_scan_cache(tmp_path / "c.json")
    assert [m.id for m in out] == ["ok", "types"]
    t = out[1]
    assert (t.size_bytes, t.moe, t.context_max, t.mtime, t.name, t.usable) == (0, False, 0, 0.0, "T", True)


def test_scan_cache_rechecks_paths(tmp_path: Path) -> None:
    save_scan_cache(tmp_path / "c.json", [_lm(path="/bad;dir/m.gguf"), _lm(id="p", mmproj="/x/mm#proj.gguf"),
                                          _lm(id="u", usable=False, problem="")])
    bad, proj, unusable = load_scan_cache(tmp_path / "c.json")
    assert not bad.usable and "';'" in bad.problem
    assert proj.mmproj == "" and proj.usable
    assert not unusable.usable and unusable.problem


# ---------------------------------------------------------------------------
# Hardware profiles for fit / context / catalog
# ---------------------------------------------------------------------------


def gpu_hw(vram_gib: float, ram_gib: float, **gpu: Any) -> dict[str, Any]:
    g = {"name": "NVIDIA GeForce RTX", "vendor": "nvidia", "vramBytes": int(vram_gib * GiB), "integrated": False}
    g.update(gpu)
    return {"os": "win32", "ramBytes": int(ram_gib * GiB), "gpus": [g]}


def cpu_hw(ram_gib: float) -> dict[str, Any]:
    return {"os": "win32", "ramBytes": int(ram_gib * GiB), "gpus": []}


GPU8 = gpu_hw(8, 32)
GPU12 = gpu_hw(12, 32)
GPU24 = gpu_hw(24, 64)
CPU16 = cpu_hw(16)
CPU64 = cpu_hw(64)

CAT = {e["id"]: e for e in CATALOG}
GEMMA12 = "unsloth/gemma-4-12b-it-GGUF:Q4_K_M"
QWEN27 = "unsloth/Qwen3.8-27B-GGUF:Q4_K_M"
QWEN35 = "unsloth/Qwen3.6-35B-A3B-GGUF:Q4_K_M"
GEMMA_E4B = "unsloth/gemma-4-E4B-it-GGUF:Q4_K_M"
QWEN4 = "unsloth/Qwen3.5-4B-GGUF:Q4_K_M"
GPT_OSS = "unsloth/gpt-oss-120b-GGUF:F16"
QWEN122 = "unsloth/Qwen3.5-122B-A10B-GGUF:Q4_K_M"
QWEN397 = "unsloth/Qwen3.5-397B-A17B-GGUF:Q4_K_M"
LARGE = (GPT_OSS, QWEN122, QWEN397)


# ---------------------------------------------------------------------------
# fit_verdict
# ---------------------------------------------------------------------------


def test_needed_bytes_formula() -> None:
    assert models.needed_bytes(10 * GiB) == int(10 * GiB * 1.15) + GiB


@pytest.mark.parametrize("hw, model, fit", [
    # 8 GB GPU + 32 GB RAM
    (GPU8, QWEN4, "gpu"), (GPU8, GEMMA_E4B, "gpu"), (GPU8, GEMMA12, "partial"), (GPU8, QWEN27, "partial"),
    (GPU8, QWEN35, "partial"),
    # 12 GB GPU + 32 GB RAM: the user's Gemma 4 12B fits entirely
    (GPU12, GEMMA12, "gpu"), (GPU12, QWEN27, "partial"), (GPU12, QWEN35, "partial"),
    # 24 GB GPU + 64 GB RAM
    (GPU24, QWEN27, "gpu"), (GPU24, GEMMA12, "gpu"), (GPU24, QWEN35, "partial"),
    # CPU only
    (CPU16, QWEN4, "cpu"), (CPU16, GEMMA_E4B, "cpu"), (CPU16, GEMMA12, "cpu"), (CPU16, QWEN27, "too-big"),
    (CPU16, QWEN35, "too-big"),
    (CPU64, QWEN27, "cpu"), (CPU64, QWEN35, "cpu"), (CPU64, GEMMA12, "cpu"),
])
def test_fit_for_catalog_models(hw: dict[str, Any], model: str, fit: str) -> None:
    e = CAT[model]
    got, text = fit_verdict(e["sizeBytes"], "moe" in e["tags"], hw)
    assert got == fit and text


def test_fit_texts() -> None:
    assert fit_verdict(2 * GiB, False, GPU12) == ("gpu", "Runs great on your GPU")
    assert fit_verdict(100 * GiB, False, GPU12) == ("too-big", "Too big for this PC")
    assert fit_verdict(100 * GiB, False, CPU16) == ("too-big", "Too big for this PC")


def test_fit_moe_vs_dense() -> None:
    size = 20 * GiB  # needs ~24 GiB
    dense = fit_verdict(size, False, GPU12)
    moe = fit_verdict(size, True, GPU12)
    assert dense[0] == moe[0] == "partial"
    assert "slower" in dense[1] and "quick" in moe[1]
    cpu_dense, cpu_moe = fit_verdict(size, False, CPU64), fit_verdict(size, True, CPU64)
    assert cpu_dense[0] == cpu_moe[0] == "cpu"
    assert "slowly" in cpu_dense[1] and "quick" in cpu_moe[1]


def test_fit_small_dense_on_cpu_is_not_called_slow() -> None:
    assert fit_verdict(3 * GiB, False, CPU16) == ("cpu", "Runs on your CPU")


def test_fit_boundaries() -> None:
    hw = gpu_hw(12, 16)
    size = int((12 * GiB - GiB) / 1.15)  # exactly fills the GPU
    assert fit_verdict(size, False, hw)[0] == "gpu"
    assert fit_verdict(size + 100, False, hw)[0] == "partial"
    # GPU + 70 % of RAM
    limit = 12 * GiB + 0.7 * 16 * GiB
    assert fit_verdict(int((limit - GiB) / 1.15) - 10, False, hw)[0] == "partial"
    assert fit_verdict(int((limit - GiB) / 1.15) + 10, False, hw)[0] == "too-big"


def test_fit_uses_best_discrete_gpu_only() -> None:
    hw = {"ramBytes": 16 * GiB, "gpus": [
        {"name": "Intel UHD", "vendor": "intel", "vramBytes": 32 * GiB, "integrated": True},
        {"name": "RTX 3060", "vendor": "nvidia", "vramBytes": 12 * GiB},
        {"name": "GTX 1050", "vendor": "nvidia", "vramBytes": 2 * GiB},
        "garbage", {"vramBytes": "lots"},
    ]}
    assert fit_verdict(8 * GiB, False, hw)[0] == "gpu"
    assert fit_verdict(14 * GiB, False, hw)[0] == "partial"


def test_fit_integrated_gpu_counts_as_cpu() -> None:
    hw = {"ramBytes": 16 * GiB, "gpus": [{"name": "Radeon Graphics", "vendor": "amd", "vramBytes": 2 * GiB,
                                          "integrated": True}]}
    assert fit_verdict(4 * GiB, False, hw)[0] == "cpu"


@pytest.mark.parametrize("size, moe, hw", [
    (0, False, GPU12), (-5, False, GPU12), (None, False, GPU12), ("7GB", False, GPU12), (True, False, GPU12),
    (5 * GiB, False, {}), (5 * GiB, False, None), (5 * GiB, False, "hw"),
    (5 * GiB, False, {"gpus": []}),  # RAM unknown, no GPU
    (20 * GiB, False, {"gpus": [{"vramBytes": 8 * GiB}]}),  # doesn't fit the GPU, RAM unknown
])
def test_fit_unknown(size: Any, moe: bool, hw: Any) -> None:
    assert fit_verdict(size, moe, hw) == ("unknown", "")


def test_fit_with_ram_unknown_but_fits_gpu() -> None:
    assert fit_verdict(4 * GiB, False, {"gpus": [{"vramBytes": 8 * GiB}]})[0] == "gpu"


# ---------------------------------------------------------------------------
# auto_context
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cmax, hw, expected", [
    (262144, CPU16, 8192),
    (262144, CPU64, 16384),
    (262144, cpu_hw(31.8), 16384),  # a "32 GB" PC reports a little less
    (262144, cpu_hw(24), 8192),
    (4096, CPU64, 4096),  # never above the model's maximum
    (0, CPU64, 16384),  # unknown maximum
    (0, CPU16, 8192),
    (131072, {}, 8192),
    (131072, None, 8192),
    (-1, CPU16, 8192),
    (131072, GPU24, 16384),  # RAM-based even with a GPU (only used for CPU runs)
])
def test_auto_context(cmax: int, hw: Any, expected: int) -> None:
    assert auto_context(cmax, hw) == expected


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------

_SETTINGS_KEYS = set(ModelSettings.__annotations__)


def test_catalog_entries_are_well_formed() -> None:
    ids = [e["id"] for e in CATALOG]
    assert len(ids) == len(set(ids)) == 8
    for e in CATALOG:
        repo, _, tag = e["id"].rpartition(":")
        assert repo.count("/") == 1 and tag and "-" not in tag, e["id"]  # single-token tag
        assert e["name"] and e["description"].endswith(".") and len(e["description"]) < 200
        assert e["sizeBytes"] > 1_000_000_000 and e["params"] and e["tags"]
        assert set(e["defaults"]) <= _SETTINGS_KEYS
        assert "fit" not in e and "installed" not in e
        assert e["id"] in models._CATALOG_FILES


def test_catalog_has_the_planned_models() -> None:
    assert {GEMMA12, QWEN27, QWEN35, GEMMA_E4B, QWEN4, *LARGE} == set(CAT)
    assert all("large" in CAT[m]["tags"] and "moe" in CAT[m]["tags"] for m in LARGE)
    assert "moe" in CAT[QWEN35]["tags"] and "moe" not in CAT[QWEN27]["tags"]
    assert sum("small" in e["tags"] for e in CATALOG) == 2
    assert CAT[GEMMA12]["name"] == "Gemma 4 12B"
    assert CAT[QWEN27]["defaults"]["topK"] == 20 and CAT[GEMMA12]["defaults"]["topK"] == 64


def test_catalog_names_match_router_names() -> None:
    for e in CATALOG:
        name, quant = friendly_from_router_id(e["id"])
        assert quant == ("F16" if e["id"] == GPT_OSS else "Q4_K_M")
        assert name.lower().startswith(e["name"].split(" ")[0].lower().replace("-", " "))


@pytest.mark.parametrize("hw, expected", [
    (GPU8, {GEMMA12: "partial", QWEN27: "partial", QWEN35: "partial", GEMMA_E4B: "gpu", QWEN4: "gpu"}),
    (GPU12, {GEMMA12: "gpu", QWEN27: "partial", QWEN35: "partial", GEMMA_E4B: "gpu", QWEN4: "gpu"}),
    (GPU24, {GEMMA12: "gpu", QWEN27: "gpu", QWEN35: "partial", GEMMA_E4B: "gpu", QWEN4: "gpu"}),
    (CPU16, {GEMMA12: "cpu", QWEN27: "too-big", QWEN35: "too-big", GEMMA_E4B: "cpu", QWEN4: "cpu"}),
    (CPU64, {GEMMA12: "cpu", QWEN27: "cpu", QWEN35: "cpu", GEMMA_E4B: "cpu", QWEN4: "cpu"}),
    ({}, dict.fromkeys(CAT, "unknown")),
])
def test_catalog_for_hardware(hw: dict[str, Any], expected: dict[str, str]) -> None:
    out = catalog_for(hw, set())
    assert [e["id"] for e in out] == [e["id"] for e in CATALOG]  # curated order kept
    assert {e["id"]: e["fit"] for e in out if e["id"] not in LARGE} == {
        k: v for k, v in expected.items() if k not in LARGE}
    assert all(e["fit"] in ("too-big", "unknown") for e in out if e["id"] in LARGE)  # (on one such PC)
    assert all(e["installed"] is False for e in out)
    assert all(bool(e["fitText"]) == (e["fit"] != "unknown") for e in out)


def test_catalog_moe_text_on_24gb() -> None:
    e = {x["id"]: x for x in catalog_for(GPU24, set())}[QWEN35]
    assert e["fit"] == "partial" and "quick" in e["fitText"]


@pytest.mark.parametrize("installed, which", [
    ({GEMMA12}, {GEMMA12}),
    ({"UNSLOTH/Gemma-4-12B-it-gguf:q4_k_m"}, {GEMMA12}),  # case-insensitive repo and tag
    ({"unsloth/Qwen3.8-27B-GGUF:UD-Q4_K_M"}, {QWEN27}),  # router lists the last token of the file name
    ({"unsloth/gemma-4-12b-it-GGUF:Q8_0"}, set()),  # other quant
    ({"bartowski/gemma-4-12b-it-GGUF:Q4_K_M"}, set()),  # other repo
    ({"gemma-4-12b-it-Q4_K_M"}, {GEMMA12}),  # the same file in a model folder
    ({"Qwen3.6-35B-A3B-UD-Q4_K_M", "qwen3.5-4b-q4_k_m"}, {QWEN35, QWEN4}),
    ({"gemma-4-12b-it-Q4_K_M-1a2b3c"}, set()),
    ({None, 5, ""}, set()),  # type: ignore[arg-type]
])
def test_catalog_installed(installed: set[str], which: set[str]) -> None:
    out = catalog_for(GPU12, installed)
    assert {e["id"] for e in out if e["installed"]} == which


def test_catalog_for_returns_copies() -> None:
    before = json.dumps(CATALOG, sort_keys=True)
    out = catalog_for(GPU12, set())
    out[0]["tags"].append("changed")
    out[0]["defaults"]["temperature"] = 9.0
    out[0]["name"] = "changed"
    assert json.dumps(CATALOG, sort_keys=True) == before


def test_catalog_for_bad_inputs() -> None:
    out = catalog_for(None, None)  # type: ignore[arg-type]
    assert len(out) == len(CATALOG) and all(e["fit"] == "unknown" for e in out)


# ---------------------------------------------------------------------------
# End to end: a realistic Downloads + LM Studio layout
# ---------------------------------------------------------------------------


async def test_realistic_layout(tmp_path: Path) -> None:
    home = tmp_path / "home"
    lms = home / ".lmstudio" / "models" / "lmstudio-community" / "gemma-4-12B-it-GGUF"
    mk(lms / "gemma-4-12B-it-Q4_K_M.gguf", arch="gemma4", basename="gemma-4", size_label="12B", finetune="it",
       context=262144, pad_to=4096)
    mkproj(lms / "mmproj-gemma-4-12B-it-F16.gguf")
    dl = home / "Downloads"
    mk(dl / "Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf", arch="qwen3moe", experts=128, basename="Qwen3.6",
       size_label="35B-A3B", context=262144)
    mk(dl / "mtp-gemma-4-12b-it.gguf")
    write_gguf(dl / "imatrix_unsloth.gguf", [("general.type", STR, "imatrix"),
                                             ("imatrix.datasets", ARR, (STR, ["calibration"]))])
    hub = home / ".cache" / "huggingface" / "hub"
    mk(hub / "models--unsloth--x" / "snapshots" / "abc" / "x-Q4_K_M.gguf")
    found = await scan([str(home / ".lmstudio" / "models"), str(dl), str(home / "Models")], [str(hub)])
    assert [(m.name, m.quant, m.moe, bool(m.mmproj)) for m in found] == [
        ("Gemma 4 12B", "Q4_K_M", False, True),
        ("Qwen 3.6 35B-A3B", "UD-Q4_K_XL", True, False),
    ]
    gemma = found[0]
    fit, _ = fit_verdict(gemma.size_bytes, gemma.moe, GPU12)
    assert fit == "gpu"
    assert auto_context(gemma.context_max, CPU16) == 8192
    # LM Studio's copy is the same model and quant as the catalog's Gemma 4 12B download.
    installed = {m.id for m in found}
    assert {e["id"] for e in catalog_for(GPU12, installed) if e["installed"]} == {GEMMA12}


# ---------------------------------------------------------------------------
# Review fixes: unreadable files, quoted folders, cached scans, downloaded sizes, catalog defaults
# ---------------------------------------------------------------------------


async def test_damaged_files_are_read_once_and_memory_errors_skip_one_file(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    real = models.read_meta

    def read(path: str) -> GGUFMeta:
        calls.append(os.path.basename(path))
        if path.endswith("huge.gguf"):
            raise MemoryError()
        return real(path)

    monkeypatch.setattr(models, "read_meta", read)
    mk(tmp_path / "good.gguf")
    (tmp_path / "broken.gguf").write_bytes(b"GGUF" + b"\xff" * 64)
    mk(tmp_path / "huge.gguf")
    first = await scan([str(tmp_path)], [])
    assert [m.id for m in first if m.usable] == ["good"]
    await scan([str(tmp_path)], [])
    # Damaged and too-big files are remembered as unreadable until they change.
    assert calls.count("broken.gguf") == 1 and calls.count("huge.gguf") == 1


def test_scan_cache_keeps_undecodable_file_names(tmp_path: Path) -> None:
    odd = LocalModel(id="odd", name="Odd", path="/m/caf\udce9.gguf", shards=[], mmproj="", size_bytes=1,
                     quant="", params="", arch="llama", context_max=0, moe=False, mtime=1.0)
    ok = LocalModel(id="ok", name="Ok", path="/m/ok.gguf", shards=[], mmproj="", size_bytes=1,
                    quant="", params="", arch="llama", context_max=0, moe=False, mtime=1.0)
    p = tmp_path / "models-cache.json"
    save_scan_cache(p, [odd, ok])  # used to raise UnicodeEncodeError
    back = {m.id: m for m in load_scan_cache(p)}
    assert back["odd"].path == odd.path and not back["odd"].usable
    assert "can't show as text" in back["odd"].problem
    assert back["ok"].usable


@pytest.mark.parametrize("typed, clean", [
    ('"C:\\Users\\Jo\\Models"', "C:\\Users\\Jo\\Models"),
    ("  'D:\\AI'  ", "D:\\AI"),
    ('"C:\\x\\"', "C:\\x\\"),
    ("/plain/path", "/plain/path"),
    ('""', ""),
])
def test_clean_folder_strips_copy_as_path_quotes(typed: str, clean: str) -> None:
    assert models.clean_folder(typed) == clean


async def test_scan_accepts_a_quoted_folder(tmp_path: Path) -> None:
    mk(tmp_path / "My Models" / "m.gguf")
    found = await scan([f'"{tmp_path / "My Models"}"'], [])
    assert [m.id for m in found] == ["m"]


async def test_scan_does_not_expand_variables_in_stored_folders(tmp_path: Path,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    mk(tmp_path / "Elsewhere" / "m.gguf")
    monkeypatch.setenv("ARCHITECT_TEST_SOMEWHERE", str(tmp_path / "Elsewhere"))
    monkeypatch.chdir(tmp_path)
    stored = ["${ARCHITECT_TEST_SOMEWHERE}", "$ARCHITECT_TEST_SOMEWHERE"]
    if sys.platform == "win32":
        stored.append("%ARCHITECT_TEST_SOMEWHERE%")
    for folder in stored:
        assert await scan([folder], []) == [], folder
    # A relative folder isn't read from wherever Architect happened to start.
    assert await scan(["Elsewhere"], []) == []
    assert [m.id for m in await scan([str(tmp_path / "Elsewhere")], [])] == ["m"]


def test_expand_folder_fills_in_what_the_user_typed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARCHITECT_TEST_SOMEWHERE", str(tmp_path / "Elsewhere"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    sep = os.sep
    assert models.expand_folder(f'"${{ARCHITECT_TEST_SOMEWHERE}}{sep}Models"') == str(tmp_path / "Elsewhere" / "Models")
    assert models.expand_folder(f"~{sep}Models") == str(tmp_path / "home" / "Models")
    assert models.expand_folder("  ") == ""
    assert models.expand_folder("D:\\AI") == "D:\\AI"
    if sys.platform == "win32":
        assert models.expand_folder("%ARCHITECT_TEST_SOMEWHERE%\\Models") == str(tmp_path / "Elsewhere" / "Models")


def test_recheck_marks_missing_and_cloud_only_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    present = mk(tmp_path / "here.gguf")
    proj = mkproj(tmp_path / "mmproj-here.gguf")
    cloud = mk(tmp_path / "cloud.gguf")

    def lm(mid: str, path: Path, mmproj: str = "") -> LocalModel:
        return LocalModel(id=mid, name=mid, path=str(path), shards=[], mmproj=mmproj, size_bytes=1, quant="",
                          params="", arch="llama", context_max=0, moe=False, mtime=1.0)

    cached = [lm("here", present, str(proj)), lm("gone", tmp_path / "gone.gguf"), lm("cloud", cloud),
              lm("lost-proj", present, str(tmp_path / "mmproj-gone.gguf"))]
    monkeypatch.setattr(models, "_file_attrs", lambda st: models._CLOUD_ONLY if st.st_size == cloud.stat().st_size
                        and st.st_ino == cloud.stat().st_ino else 0)
    out = {m.id: m for m in models.recheck_models(cached)}
    assert out["here"].usable and out["here"].mmproj == str(proj)
    assert not out["gone"].usable and "isn't there any more" in out["gone"].problem
    assert not out["cloud"].usable and "OneDrive" in out["cloud"].problem
    assert out["lost-proj"].usable and out["lost-proj"].mmproj == ""
    assert cached[1].usable  # the input is not changed


def test_hf_cache_size_counts_the_quant_and_its_projector(tmp_path: Path) -> None:
    snap = tmp_path / "models--unsloth--gemma-4-12b-it-GGUF" / "snapshots" / "abc123"
    snap.mkdir(parents=True)
    (snap / "gemma-4-12b-it-UD-Q4_K_M.gguf").write_bytes(b"x" * 100)
    (snap / "gemma-4-12b-it-Q8_0.gguf").write_bytes(b"x" * 999)  # another quant: not counted
    (snap / "mmproj-F16.gguf").write_bytes(b"x" * 10)
    assert models.hf_cache_size("unsloth/gemma-4-12b-it-GGUF:Q4_K_M", str(tmp_path)) == 110
    assert models.hf_cache_size("unsloth/gemma-4-12b-it-GGUF:q8_0", str(tmp_path)) == 1009
    assert models.hf_cache_size("unsloth/other-GGUF:Q4_K_M", str(tmp_path)) == 0
    assert models.hf_cache_size("not-a-download", str(tmp_path)) == 0


def test_catalog_entry_and_defaults_match_router_ids() -> None:
    entry = next(e for e in CATALOG if e.get("defaults"))
    repo, _, tag = entry["id"].rpartition(":")
    assert models.catalog_entry(f"{repo.lower()}:{tag.lower()}") is entry
    assert models.catalog_defaults(entry["id"]) == entry["defaults"]
    assert models.catalog_defaults("someone/unknown-GGUF:Q4_K_M") == {}
    assert models.catalog_entry("local-file") is None


def test_large_models_run_across_the_machines_that_lend_memory() -> None:
    """Jake's machines: a Mac mini (64 GB, ~48 GB for its GPU) uses a MacBook Air (16 GB for its
    GPU) and a PC's graphics card (8 GB)."""
    mini = {"os": "darwin", "ramBytes": 64 << 30,
            "gpus": [{"vendor": "apple", "name": "Apple M5 Pro", "vramBytes": 48 << 30, "integrated": True}]}
    alone = {e["id"]: e["fit"] for e in catalog_for(mini, set())}
    together = {e["id"]: e for e in catalog_for(mini, set(), (16 + 8) << 30)}
    assert alone[GPT_OSS] in ("partial", "too-big") and together[GPT_OSS]["fit"] == "pool"
    assert together[GPT_OSS]["fitText"] == "Runs across your machines"
    assert together[QWEN397]["fit"] == "too-big" and together[QWEN397]["fitText"] == \
        "Too big even for all your machines together"
    assert together[GEMMA12]["fit"] == "gpu"  # what fits here stays here
    # Qwen 3.5 122B (~77 GB) needs more than the three graphics chips hold...
    assert together[QWEN122]["fit"] == "too-big"
    # ...but fits once the PC lends its memory too (70% of 32 GB next to its graphics card).
    with_pc_ram = {e["id"]: e["fit"] for e in catalog_for(mini, set(), int((16 + 8 + 0.7 * 32) * GiB))}
    assert with_pc_ram[QWEN122] == "pool" and with_pc_ram[QWEN397] == "too-big"
