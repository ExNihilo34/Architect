"""Tests for architect/gguf.py. Also home of the tiny GGUF writer the model-scan tests use."""

from __future__ import annotations

import io
import struct
from pathlib import Path
from typing import Any

import pytest

from architect import gguf
from architect.gguf import GGUFMeta, read_meta

# ---------------------------------------------------------------------------
# A tiny GGUF writer (test fixture)
# ---------------------------------------------------------------------------

U8, I8, U16, I16, U32, I32, F32, BOOL, STR, ARR, U64, I64, F64 = range(13)
_FMT = {U8: "B", I8: "b", U16: "H", I16: "h", U32: "I", I32: "i", F32: "f", BOOL: "?",
        U64: "Q", I64: "q", F64: "d"}

KV = tuple[str, int, Any]


def gguf_str(s: str | bytes, endian: str = "<") -> bytes:
    b = s.encode("utf-8") if isinstance(s, str) else s
    return struct.pack(endian + "Q", len(b)) + b


def encode_value(vtype: int, value: Any, endian: str = "<") -> bytes:
    if vtype == STR:
        return gguf_str(value, endian)
    if vtype == ARR:
        etype, items = value
        out = struct.pack(endian + "IQ", etype, len(items))
        return out + b"".join(encode_value(etype, v, endian) for v in items)
    return struct.pack(endian + _FMT[vtype], value)


def build_gguf(kvs: list[KV], *, version: int = 3, tensor_count: int = 1, magic: bytes = b"GGUF",
               endian: str = "<", kv_count: int | None = None, tail: bytes = b"\0" * 64) -> bytes:
    """GGUF header + KV section (+ some filler standing in for tensor info/data)."""
    out = bytearray(magic)
    out += struct.pack(endian + "IQQ", version, tensor_count, len(kvs) if kv_count is None else kv_count)
    for key, vtype, value in kvs:
        out += gguf_str(key, endian) + struct.pack(endian + "I", vtype) + encode_value(vtype, value, endian)
    return bytes(out) + tail


def write_gguf(path: Path, kvs: list[KV], *, pad_to: int = 0, **kw: Any) -> Path:
    data = build_gguf(kvs, **kw)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if pad_to > len(data):
        with open(path, "r+b") as f:
            f.truncate(pad_to)  # sparse where the file system allows it
    return path


def model_kvs(arch: str = "llama", *, name: str = "", basename: str = "", size_label: str = "",
              finetune: str = "", type_: str = "model", file_type: int | None = 15, context: int = 8192,
              experts: int = 0, blocks: int = 32, chat_template: str | None = "{{ messages }}",
              vocab: int = 16, extra: list[KV] | None = None) -> list[KV]:
    """KV pairs that look like a real converted model."""
    kvs: list[KV] = [("general.architecture", STR, arch)]
    if type_:
        kvs.append(("general.type", STR, type_))
    for key, value in (("general.name", name), ("general.basename", basename),
                       ("general.size_label", size_label), ("general.finetune", finetune)):
        if value:
            kvs.append((key, STR, value))
    if file_type is not None:
        kvs.append(("general.file_type", U32, file_type))
    kvs += [
        (f"{arch}.context_length", U32, context),
        (f"{arch}.block_count", U32, blocks),
        ("tokenizer.ggml.model", STR, "gpt2"),
        ("tokenizer.ggml.tokens", ARR, (STR, [f"tok{i}" for i in range(vocab)])),
        ("tokenizer.ggml.token_type", ARR, (I32, [1] * vocab)),
        ("tokenizer.ggml.scores", ARR, (F32, [0.0] * vocab)),
    ]
    if experts:
        kvs += [(f"{arch}.expert_count", U32, experts), (f"{arch}.expert_used_count", U32, 8)]
    if chat_template is not None:
        kvs.append(("tokenizer.chat_template", STR, chat_template))
    return kvs + (extra or [])


def projector_kvs(*, name: str = "", file_type: int = 1, clip_arch: bool = True) -> list[KV]:
    kvs: list[KV] = [("general.architecture", STR, "clip" if clip_arch else "gemma4")]
    if clip_arch:
        kvs.append(("general.type", STR, "mmproj"))
    if name:
        kvs.append(("general.name", STR, name))
    kvs += [("general.file_type", U32, file_type), ("clip.has_vision_encoder", BOOL, True),
            ("clip.projector_type", STR, "gemma4")]
    return kvs


# ---------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------


def test_reads_model_metadata(tmp_path: Path) -> None:
    p = write_gguf(tmp_path / "m.gguf", model_kvs(
        "gemma4", name="Gemma 4 12b It", basename="gemma-4", size_label="12B", finetune="it",
        file_type=15, context=262144, blocks=48), tensor_count=771)
    m = read_meta(p)
    assert m == GGUFMeta(arch="gemma4", name="Gemma 4 12b It", basename="gemma-4", size_label="12B",
                         finetune="it", type="model", file_type=15, context_length=262144,
                         expert_count=0, block_count=48, has_chat_template=True, is_projector=False,
                         version=3, tensor_count=771)


def test_accepts_str_and_pathlike(tmp_path: Path) -> None:
    p = write_gguf(tmp_path / "m.gguf", model_kvs())
    assert read_meta(str(p)).arch == read_meta(p).arch == "llama"


def test_version_2_is_supported(tmp_path: Path) -> None:
    m = read_meta(write_gguf(tmp_path / "v2.gguf", model_kvs("qwen2", context=32768), version=2))
    assert (m.version, m.arch, m.context_length) == (2, "qwen2", 32768)


def test_moe_expert_count(tmp_path: Path) -> None:
    m = read_meta(write_gguf(tmp_path / "moe.gguf", model_kvs("qwen3moe", experts=128, size_label="35B-A3B")))
    assert m.expert_count == 128
    assert m.size_label == "35B-A3B"


def test_keys_in_any_order(tmp_path: Path) -> None:
    kvs = [("qwen3.context_length", U64, 40960), ("qwen3.expert_count", U32, 0),
           ("tokenizer.ggml.tokens", ARR, (STR, ["a", "b"])), ("general.architecture", STR, "qwen3")]
    m = read_meta(write_gguf(tmp_path / "o.gguf", kvs))
    assert (m.arch, m.context_length, m.expert_count) == ("qwen3", 40960, 0)


def test_other_architectures_keys_are_ignored(tmp_path: Path) -> None:
    kvs = [("general.architecture", STR, "llama"), ("qwen3.context_length", U32, 99)]
    assert read_meta(write_gguf(tmp_path / "x.gguf", kvs)).context_length == 0


def test_missing_optional_keys_use_defaults(tmp_path: Path) -> None:
    m = read_meta(write_gguf(tmp_path / "bare.gguf", [], tensor_count=0))
    assert m == GGUFMeta(version=3, tensor_count=0)


@pytest.mark.parametrize("kvs, expected", [
    ([], False),
    ([("tokenizer.chat_template", STR, "")], False),
    ([("tokenizer.chat_template", STR, "{% for m in messages %}{% endfor %}")], True),
    ([("tokenizer.chat_template.tool_use", STR, "{{ tools }}")], True),
    ([("tokenizer.chat_templates", ARR, (STR, ["tool_use"]))], False),
    ([("tokenizer.chat_template", U32, 5)], False),  # wrong type: skipped safely
])
def test_chat_template_presence(tmp_path: Path, kvs: list[KV], expected: bool) -> None:
    kvs = [("general.architecture", STR, "llama")] + kvs + [("llama.context_length", U32, 4096)]
    m = read_meta(write_gguf(tmp_path / "t.gguf", kvs))
    assert m.has_chat_template is expected
    assert m.context_length == 4096  # parsing continued past the template


def test_large_chat_template_is_skipped_but_counts(tmp_path: Path) -> None:
    big = "x" * (gguf.MAX_STRING + 10)
    kvs = [("general.architecture", STR, "llama"), ("tokenizer.chat_template", STR, big),
           ("llama.context_length", U32, 2048)]
    m = read_meta(write_gguf(tmp_path / "t.gguf", kvs))
    assert m.has_chat_template and m.context_length == 2048


@pytest.mark.parametrize("kvs", [
    [("general.architecture", STR, "clip"), ("general.type", STR, "mmproj")],
    [("general.architecture", STR, "clip")],
    [("general.architecture", STR, "gemma4"), ("general.type", STR, "mmproj")],
    [("general.architecture", STR, "gemma4"), ("clip.has_vision_encoder", BOOL, True)],
    [("clip.vision.image_size", U32, 896)],
])
def test_projector_detection(tmp_path: Path, kvs: list[KV]) -> None:
    assert read_meta(write_gguf(tmp_path / "p.gguf", kvs)).is_projector is True


def test_model_is_not_projector(tmp_path: Path) -> None:
    assert read_meta(write_gguf(tmp_path / "m.gguf", model_kvs())).is_projector is False


def test_every_value_type_is_skipped_correctly(tmp_path: Path) -> None:
    # Values of every type under keys we don't keep; the kept keys that follow
    # each one prove the reader advanced by exactly the right number of bytes.
    samples: list[tuple[int, Any]] = [
        (U8, 255), (I8, -5), (U16, 65535), (I16, -300), (U32, 2 ** 32 - 1), (I32, -70000), (F32, 1.5),
        (BOOL, True), (STR, "héllo"), (U64, 2 ** 64 - 1), (I64, -(2 ** 40)), (F64, 3.25),
        (ARR, (U8, [1, 2, 3])), (ARR, (STR, ["a", "bb", ""])), (ARR, (F64, [1.0, 2.0])),
        (ARR, (BOOL, [])),
    ]
    kvs: list[KV] = [("general.architecture", STR, "llama")]
    for i, (t, v) in enumerate(samples):
        kvs.append((f"custom.k{i}", t, v))
        kvs.append((f"general.marker{i}", U32, i))
    kvs.append(("llama.context_length", U32, 1234))
    m = read_meta(write_gguf(tmp_path / "all.gguf", kvs))
    assert m.context_length == 1234


@pytest.mark.parametrize("vtype, value, expected", [
    (U8, 7, 7), (I8, 7, 7), (U16, 7, 7), (I16, 7, 7), (U32, 7, 7), (I32, 7, 7), (U64, 7, 7), (I64, 7, 7),
    (I32, -5, 0),  # negative context: clamped
    (F32, 7.0, 0), (F64, 7.0, 0), (BOOL, True, 0), (STR, "7", 0),  # wrong types: ignored
])
def test_integer_types_for_context(tmp_path: Path, vtype: int, value: Any, expected: int) -> None:
    kvs = [("general.architecture", STR, "llama"), ("llama.context_length", vtype, value)]
    assert read_meta(write_gguf(tmp_path / "c.gguf", kvs)).context_length == expected


def test_wrong_types_for_strings_and_file_type(tmp_path: Path) -> None:
    kvs = [("general.architecture", U32, 3), ("general.name", U32, 1), ("general.file_type", STR, "Q4")]
    m = read_meta(write_gguf(tmp_path / "w.gguf", kvs))
    assert (m.arch, m.name, m.file_type) == ("", "", -1)


def test_control_characters_are_removed(tmp_path: Path) -> None:
    kvs = [("general.architecture", STR, "llama"), ("general.name", STR, "  Bad\x00Name\n\x1b ")]
    assert read_meta(write_gguf(tmp_path / "c.gguf", kvs)).name == "BadName"


def test_invalid_utf8_is_replaced(tmp_path: Path) -> None:
    kvs = [("general.architecture", STR, "llama"), ("general.name", STR, b"Caf\xe9")]
    assert read_meta(write_gguf(tmp_path / "u.gguf", kvs)).name == "Caf�"


def test_overlong_string_value_is_skipped(tmp_path: Path) -> None:
    kvs = [("general.architecture", STR, "llama"), ("general.name", STR, "n" * (gguf.MAX_STRING + 1)),
           ("llama.context_length", U32, 512)]
    m = read_meta(write_gguf(tmp_path / "l.gguf", kvs))
    assert m.name == "" and m.context_length == 512


def test_string_larger_than_read_chunk(tmp_path: Path) -> None:
    long_text = "N" * (gguf._CHUNK * 2 + 17)  # skipped, across several reads
    name = "M" * gguf.MAX_STRING  # the longest kept string
    kvs = [("general.architecture", STR, "llama"), ("general.description", STR, long_text),
           ("general.name", STR, name), ("llama.context_length", U32, 777)]
    m = read_meta(write_gguf(tmp_path / "big.gguf", kvs))
    assert (m.name, m.context_length) == (name, 777)


def test_only_the_values_architect_uses_are_decoded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A file with thousands of long general.* texts (licenses, descriptions, URLs) must not
    make the scan hold all of them in memory: only the name/type strings are decoded."""
    decoded: list[int] = []
    real = gguf._Reader.read

    def spy(self: Any, n: int) -> bytes:
        decoded.append(n)
        return real(self, n)

    monkeypatch.setattr(gguf._Reader, "read", spy)
    big = "x" * gguf.MAX_STRING
    extra: list[KV] = [(f"general.custom_{i}", STR, big) for i in range(300)]
    extra += [("general.license", STR, big), ("general.description", STR, big),
              ("general.quantization_version", U32, 2), ("general.tags", ARR, (STR, ["a", "b"]))]
    kvs = model_kvs("llama", name="Kept", extra=extra)
    m = read_meta(write_gguf(tmp_path / "many.gguf", kvs))
    assert m.name == "Kept" and m.context_length == 8192
    # Keys are read (they are short); no 4 KB value was.
    assert max(decoded) < gguf.MAX_STRING


def test_large_vocabulary_crossing_chunks(tmp_path: Path) -> None:
    tokens = [f"token-{i:06d}" for i in range(60_000)]  # ~1.2 MB of strings
    kvs = model_kvs("llama", extra=[("tokenizer.ggml.merges", ARR, (STR, tokens)),
                                    ("general.name", STR, "After Vocab")])
    m = read_meta(write_gguf(tmp_path / "v.gguf", kvs))
    assert m.name == "After Vocab" and m.context_length == 8192


class _TrickleFile(io.RawIOBase):
    """A file object that returns at most 5 bytes per read (like a slow pipe)."""

    def __init__(self, data: bytes):
        self._b = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def read(self, n: int = -1) -> bytes:
        return self._b.read(min(5, n) if n >= 0 else 5)

    def seek(self, pos: int, whence: int = 0) -> int:
        return self._b.seek(pos, whence)


def test_short_reads_are_handled() -> None:
    data = build_gguf(model_kvs("llama", name="Trickle", vocab=50))
    m = gguf._parse(gguf._Reader(_TrickleFile(data), len(data)))
    assert (m.name, m.context_length) == ("Trickle", 8192)


# ---------------------------------------------------------------------------
# Bad files
# ---------------------------------------------------------------------------


def _bad(tmp_path: Path, data: bytes) -> str:
    p = tmp_path / "bad.gguf"
    p.write_bytes(data)
    with pytest.raises(ValueError) as e:
        read_meta(p)
    return str(e.value)


def test_empty_file(tmp_path: Path) -> None:
    assert "too small" in _bad(tmp_path, b"")


def test_tiny_non_gguf(tmp_path: Path) -> None:
    assert "not a GGUF" in _bad(tmp_path, b"PK\x03\x04hello")


def test_wrong_magic(tmp_path: Path) -> None:
    assert "not a GGUF" in _bad(tmp_path, build_gguf(model_kvs(), magic=b"GGML"))


def test_html_error_page_saved_as_gguf(tmp_path: Path) -> None:
    assert "not a GGUF" in _bad(tmp_path, b"<!DOCTYPE html><html><body>Not Found</body></html>")


@pytest.mark.parametrize("version, words", [(1, "version 1"), (4, "unsupported"), (0, "unsupported")])
def test_unsupported_versions(tmp_path: Path, version: int, words: str) -> None:
    assert words in _bad(tmp_path, build_gguf(model_kvs(), version=version))


def test_big_endian(tmp_path: Path) -> None:
    assert "big-endian" in _bad(tmp_path, build_gguf(model_kvs(), endian=">"))


@pytest.mark.parametrize("cut", [8, 20, 30, 60, 200])
def test_truncated_anywhere(tmp_path: Path, cut: int) -> None:
    data = build_gguf(model_kvs(vocab=20), tail=b"")
    msg = _bad(tmp_path, data[:cut])
    assert "cut short" in msg or "too small" in msg


def test_string_length_past_end(tmp_path: Path) -> None:
    data = build_gguf([("general.architecture", STR, "llama")], tail=b"")
    # Rewrite the value's length to something enormous.
    bad = data.replace(struct.pack("<Q", 5) + b"llama", struct.pack("<Q", 2 ** 40) + b"llama")
    assert "cut short" in _bad(tmp_path, bad)


def test_array_count_past_end(tmp_path: Path) -> None:
    kvs = [("general.architecture", STR, "llama"), ("x.arr", ARR, (U32, [1, 2, 3]))]
    data = build_gguf(kvs, tail=b"")
    bad = data.replace(struct.pack("<IQ", U32, 3), struct.pack("<IQ", U32, 2 ** 50))
    assert "longer than the file" in _bad(tmp_path, bad)


def test_string_array_count_past_end(tmp_path: Path) -> None:
    kvs = [("x.arr", ARR, (STR, ["a"]))]
    data = build_gguf(kvs, tail=b"")
    bad = data.replace(struct.pack("<IQ", STR, 1), struct.pack("<IQ", STR, 2 ** 40))
    assert "longer than the file" in _bad(tmp_path, bad)


def test_nested_array_count_past_end(tmp_path: Path) -> None:
    kvs = [("x.arr", ARR, (ARR, [(U8, [1])]))]
    data = build_gguf(kvs, tail=b"")
    bad = data.replace(struct.pack("<IQ", ARR, 1), struct.pack("<IQ", ARR, 2 ** 40))
    assert "lists inside lists" in _bad(tmp_path, bad)


def test_arrays_of_arrays_are_refused_at_once(tmp_path: Path) -> None:
    """llama.cpp can't load such a file; walking millions of tiny inner arrays one Python step
    at a time would block the scan for minutes."""
    inner = struct.pack("<IQ", U8, 0)
    data = (build_gguf([], kv_count=1, tail=b"") + gguf_str("x.arr") + struct.pack("<I", ARR)
            + struct.pack("<IQ", ARR, 2_000_000) + inner * 2_000_000)
    assert "lists inside lists" in _bad(tmp_path, data)


def test_absurd_string_array_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gguf, "MAX_ARRAY_STRINGS", 10)
    kvs = [("general.architecture", STR, "llama"), ("x.arr", ARR, (STR, ["a"] * 11))]
    assert "far too long" in _bad(tmp_path, build_gguf(kvs))
    kvs = [("general.architecture", STR, "llama"), ("x.arr", ARR, (STR, ["a"] * 10))]
    assert read_meta(write_gguf(tmp_path / "ok.gguf", kvs)).arch == "llama"


def test_too_many_kv(tmp_path: Path) -> None:
    assert "too many" in _bad(tmp_path, build_gguf([], kv_count=gguf.MAX_KV + 1))


def test_kv_count_larger_than_entries(tmp_path: Path) -> None:
    assert "cut short" in _bad(tmp_path, build_gguf([("general.name", STR, "x")], kv_count=5, tail=b""))


def test_unknown_value_type(tmp_path: Path) -> None:
    data = build_gguf([], kv_count=1, tail=b"") + gguf_str("general.x") + struct.pack("<I", 13) + b"\0" * 16
    assert "unknown value type" in _bad(tmp_path, data)


def test_unknown_array_element_type(tmp_path: Path) -> None:
    data = (build_gguf([], kv_count=1, tail=b"") + gguf_str("x.arr") + struct.pack("<I", ARR)
            + struct.pack("<IQ", 99, 1) + b"\0" * 16)
    assert "unknown array type" in _bad(tmp_path, data)


@pytest.mark.parametrize("length", [0, gguf.MAX_KEY + 1])
def test_bad_key_length(tmp_path: Path, length: int) -> None:
    data = build_gguf([], kv_count=1, tail=b"") + struct.pack("<Q", length) + b"k" * 32
    assert "bad key length" in _bad(tmp_path, data)


def test_arrays_nested_too_deeply(tmp_path: Path) -> None:
    value: Any = (U8, [1])
    for _ in range(gguf.MAX_ARRAY_DEPTH + 1):
        value = (ARR, [value])
    assert "lists inside lists" in _bad(tmp_path, build_gguf([("x.deep", ARR, value)]))


def test_missing_file_raises_oserror(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        read_meta(tmp_path / "nope.gguf")


def test_directory_raises_oserror(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        read_meta(tmp_path)


# ---------------------------------------------------------------------------
# Real files from llama.cpp (vocab-only GGUFs; read-only)
# ---------------------------------------------------------------------------

LLAMA_MODELS = Path("/tmp/claude-0/dl/lcpp/llama.cpp/models")


@pytest.mark.parametrize("file, arch, context, template", [
    ("ggml-vocab-gemma-4.gguf", "gemma4", 262144, True),
    ("ggml-vocab-llama-bpe.gguf", "llama", 8192, False),
    ("ggml-vocab-qwen2.gguf", "qwen2", 32768, True),
    ("ggml-vocab-command-r.gguf", "command-r", 131072, True),
])
def test_real_vocab_files(file: str, arch: str, context: int, template: bool) -> None:
    path = LLAMA_MODELS / file
    if not path.is_file():
        pytest.skip(f"{path} not available")
    m = read_meta(path)
    assert (m.arch, m.context_length, m.has_chat_template) == (arch, context, template)
    assert m.version == 3 and m.tensor_count == 0 and not m.is_projector
    assert m.block_count > 0


def test_real_v2_vocab_file() -> None:
    path = LLAMA_MODELS / "ggml-vocab-aquila.gguf"
    if not path.is_file():
        pytest.skip(f"{path} not available")
    m = read_meta(path)
    assert (m.version, m.arch) == (2, "llama")
