"""Read the metadata at the start of a GGUF model file.

Only the header and the key/value section are read; tensor data is never
touched, so this is fast even for 40 GB files. Big arrays (the tokenizer's
vocabulary and merges) are skipped without being decoded.

GGUF layout (little-endian, versions 2 and 3)::

    "GGUF"  uint32 version  uint64 tensor_count  uint64 kv_count
    kv_count times:  gguf_string key, uint32 value_type, value

    gguf_string = uint64 length + UTF-8 bytes
    value types: 0 uint8, 1 int8, 2 uint16, 3 int16, 4 uint32, 5 int32,
                 6 float32, 7 bool, 8 string, 9 array (uint32 element type,
                 uint64 count, elements), 10 uint64, 11 int64, 12 float64

Dependency rule: standard library only.
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from typing import Any, BinaryIO

MAGIC = b"GGUF"
SUPPORTED_VERSIONS = (2, 3)
MAX_STRING = 4096  # longest string value we keep (names and labels are short); longer ones are skipped
MAX_KEY = 1 << 16  # GGUF keys are short ASCII paths; anything longer means a broken file
MAX_KV = 100_000  # real models have a few dozen
MAX_ARRAY_DEPTH = 1  # llama.cpp's own reader refuses arrays of arrays (ggml/src/gguf.cpp)
MAX_ARRAY_STRINGS = 4_000_000  # real vocabularies and merge lists have well under 1M entries

T_UINT8, T_INT8, T_UINT16, T_INT16, T_UINT32, T_INT32, T_FLOAT32, T_BOOL = range(8)
T_STRING, T_ARRAY, T_UINT64, T_INT64, T_FLOAT64 = 8, 9, 10, 11, 12

_SCALARS: dict[int, struct.Struct] = {
    T_UINT8: struct.Struct("<B"),
    T_INT8: struct.Struct("<b"),
    T_UINT16: struct.Struct("<H"),
    T_INT16: struct.Struct("<h"),
    T_UINT32: struct.Struct("<I"),
    T_INT32: struct.Struct("<i"),
    T_FLOAT32: struct.Struct("<f"),
    T_BOOL: struct.Struct("<B"),
    T_UINT64: struct.Struct("<Q"),
    T_INT64: struct.Struct("<q"),
    T_FLOAT64: struct.Struct("<d"),
}
_U32 = _SCALARS[T_UINT32]
_U64 = _SCALARS[T_UINT64]
_CHUNK = 256 * 1024

# Keys whose values we keep. Everything else is skipped without being decoded.
_KEEP_STRINGS = frozenset({"general.architecture", "general.name", "general.basename", "general.size_label",
                           "general.finetune", "general.type"})
_KEEP_INTS = frozenset({"general.file_type"})
_KEEP_SUFFIXES = (".context_length", ".expert_count", ".block_count")  # integers only
_INT_TYPES = frozenset({0, 1, 2, 3, 4, 5, 10, 11})
_CHAT_TEMPLATE = "tokenizer.chat_template"


@dataclass
class GGUFMeta:
    """What Architect needs to know about a GGUF file."""

    arch: str = ""  # general.architecture, e.g. "gemma4", "qwen3moe", "clip"
    name: str = ""  # general.name
    basename: str = ""  # general.basename
    size_label: str = ""  # general.size_label, e.g. "12B", "35B-A3B"
    finetune: str = ""  # general.finetune, e.g. "it", "Instruct"
    type: str = ""  # general.type ("model", "mmproj", "adapter", "imatrix", ...)
    file_type: int = -1  # general.file_type (llama_ftype)
    context_length: int = 0  # <arch>.context_length
    expert_count: int = 0  # <arch>.expert_count (MoE if > 0)
    block_count: int = 0  # <arch>.block_count
    has_chat_template: bool = False
    is_projector: bool = False  # arch == "clip" or type == "mmproj" or clip.* keys present
    # Additions beyond the module contract (defaults keep it compatible):
    version: int = 0  # GGUF format version (2 or 3)
    tensor_count: int = 0  # 0 for vocab-only files and for metadata-only first split shards


class _Reader:
    """A small forward-only buffered reader that knows the file size, so a
    corrupt length can never make us read (or allocate) past the end."""

    def __init__(self, f: BinaryIO, size: int):
        self.f = f
        self.size = size
        self.buf = b""
        self.pos = 0  # position inside buf
        self.base = 0  # file offset of buf[0]

    def tell(self) -> int:
        return self.base + self.pos

    def remaining(self) -> int:
        return self.size - self.tell()

    def _fill(self, n: int) -> None:
        if len(self.buf) - self.pos >= n:
            return
        if n > self.remaining():
            raise ValueError("The file is cut short (an unfinished download?).")
        parts = [self.buf[self.pos:]]
        have = len(parts[0])
        self.base += self.pos
        self.pos = 0
        want = max(n - have, _CHUNK)
        while have < n:
            chunk = self.f.read(want)
            if not chunk:
                break
            parts.append(chunk)
            have += len(chunk)
            want = max(n - have, _CHUNK)
        self.buf = b"".join(parts)
        if len(self.buf) < n:
            raise ValueError("The file is cut short (an unfinished download?).")

    def read(self, n: int) -> bytes:
        self._fill(n)
        out = self.buf[self.pos:self.pos + n]
        self.pos += n
        return out

    def unpack(self, st: struct.Struct) -> Any:
        self._fill(st.size)
        (v,) = st.unpack_from(self.buf, self.pos)
        self.pos += st.size
        return v

    def skip(self, n: int) -> None:
        if n < 0 or n > self.remaining():
            raise ValueError("The file is cut short or damaged (a length points past its end).")
        if n <= len(self.buf) - self.pos:
            self.pos += n
            return
        target = self.tell() + n
        self.f.seek(target)
        self.buf = b""
        self.pos = 0
        self.base = target

    def skip_strings(self, count: int) -> None:
        """Skip ``count`` gguf strings (the hot loop for vocabulary arrays)."""
        if count * 8 > self.remaining():
            raise ValueError("The file is cut short or damaged (an array is longer than the file).")
        if count > MAX_ARRAY_STRINGS:
            raise ValueError("The file's metadata is damaged (a list of texts is far too long).")
        unpack = _U64.unpack_from
        buf, pos = self.buf, self.pos
        blen = len(buf)
        for _ in range(count):
            if blen - pos < 8:
                self.pos = pos
                self._fill(8)
                buf, pos = self.buf, self.pos
                blen = len(buf)
            (ln,) = unpack(buf, pos)
            pos += 8
            if ln <= blen - pos:
                pos += ln
            else:
                self.pos = pos
                self.skip(ln)
                buf, pos = self.buf, self.pos
                blen = len(buf)
        self.pos = pos


def _read_key(r: _Reader) -> str:
    n = r.unpack(_U64)
    if n == 0 or n > MAX_KEY:
        raise ValueError("The file's metadata is damaged (bad key length).")
    return r.read(n).decode("utf-8", errors="replace")


def _read_string(r: _Reader, keep: bool) -> tuple[int, str | None]:
    """Return (length, text). The text is None when skipped or too long."""
    n = r.unpack(_U64)
    if keep and n <= MAX_STRING:
        return n, r.read(n).decode("utf-8", errors="replace")
    r.skip(n)
    return n, None


def _skip_array(r: _Reader, depth: int) -> None:
    if depth > MAX_ARRAY_DEPTH:
        raise ValueError("The file's metadata is damaged (arrays nested too deeply).")
    etype = r.unpack(_U32)
    count = r.unpack(_U64)
    if etype == T_STRING:
        r.skip_strings(count)
    elif etype == T_ARRAY:
        # llama.cpp refuses arrays of arrays, so walking them (one Python step per 12 bytes) is
        # never worth it.
        raise ValueError("The file's metadata is damaged (it has lists inside lists, which llama.cpp "
                         "can't read).")
    elif etype in _SCALARS:
        total = count * _SCALARS[etype].size
        if total > r.remaining():
            raise ValueError("The file is cut short or damaged (an array is longer than the file).")
        r.skip(total)
    else:
        raise ValueError(f"The file's metadata is damaged (unknown array type {etype}).")


def _read_value(r: _Reader, vtype: int, keep: bool) -> Any:
    """Read (keep=True) or skip one value. Arrays are always skipped."""
    if vtype == T_STRING:
        return _read_string(r, keep)[1]
    if vtype == T_ARRAY:
        _skip_array(r, 1)
        return None
    st = _SCALARS.get(vtype)
    if st is None:
        raise ValueError(f"The file's metadata is damaged (unknown value type {vtype}).")
    if not keep:
        r.skip(st.size)
        return None
    v = r.unpack(st)
    return v != 0 if vtype == T_BOOL else v


def _keep(key: str, vtype: int) -> bool:
    """Only the few values Architect uses are decoded (and kept): short strings for the name and
    type keys, integers for the file type and the ``<arch>.*`` sizes."""
    if vtype == T_STRING:
        return key in _KEEP_STRINGS
    if vtype in _INT_TYPES:
        return key in _KEEP_INTS or key.endswith(_KEEP_SUFFIXES)
    return False


def _as_str(v: Any) -> str:
    if not isinstance(v, str):
        return ""
    # Metadata is shown in the UI: drop NULs and other control characters.
    return "".join(ch for ch in v if ch >= " " and ch != "\x7f").strip()


def _as_int(v: Any, default: int = 0) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        return default
    return v


def _parse(r: _Reader) -> GGUFMeta:
    magic = r.read(4)
    if magic != MAGIC:
        raise ValueError("This is not a GGUF model file.")
    raw_version = r.read(4)
    version = struct.unpack("<I", raw_version)[0]
    if version not in SUPPORTED_VERSIONS:
        if struct.unpack(">I", raw_version)[0] in SUPPORTED_VERSIONS:
            raise ValueError("This GGUF file is in big-endian format, which this PC can't use.")
        if version == 1:
            raise ValueError("This GGUF file uses format version 1, which is too old for llama.cpp.")
        raise ValueError(f"This GGUF file uses an unsupported format version ({version}).")
    tensor_count = r.unpack(_U64)
    kv_count = r.unpack(_U64)
    if kv_count > MAX_KV:
        raise ValueError("The file's metadata is damaged (too many entries).")

    kv: dict[str, Any] = {}
    has_template = False
    clip_keys = False
    for _ in range(kv_count):
        key = _read_key(r)
        vtype = r.unpack(_U32)
        if key == _CHAT_TEMPLATE or key.startswith(_CHAT_TEMPLATE + "."):
            if vtype == T_STRING:
                length, _text = _read_string(r, keep=False)
                has_template = has_template or length > 0
            else:
                _read_value(r, vtype, keep=False)
            continue
        if key.startswith("clip."):
            clip_keys = True
        value = _read_value(r, vtype, keep=_keep(key, vtype))
        if value is not None:
            kv[key] = value

    arch = _as_str(kv.get("general.architecture"))
    gtype = _as_str(kv.get("general.type")).lower()
    meta = GGUFMeta(
        arch=arch,
        name=_as_str(kv.get("general.name")),
        basename=_as_str(kv.get("general.basename")),
        size_label=_as_str(kv.get("general.size_label")),
        finetune=_as_str(kv.get("general.finetune")),
        type=gtype,
        file_type=_as_int(kv.get("general.file_type"), -1),
        has_chat_template=has_template,
        version=version,
        tensor_count=tensor_count,
    )
    if arch:
        meta.context_length = max(0, _as_int(kv.get(f"{arch}.context_length")))
        meta.expert_count = max(0, _as_int(kv.get(f"{arch}.expert_count")))
        meta.block_count = max(0, _as_int(kv.get(f"{arch}.block_count")))
    meta.is_projector = arch.lower() == "clip" or gtype == "mmproj" or clip_keys
    return meta


def read_meta(path: str | os.PathLike) -> GGUFMeta:
    """Read the header and key/value metadata of a GGUF file.

    Supports GGUF versions 2 and 3 (little-endian). Arrays are skipped (arrays
    of arrays and lists of more than 4 million texts are treated as damage, like
    llama.cpp does); only the name/type strings (up to 4 KB each) and a few
    integers are decoded; more than 100,000 entries is treated as damage. Raises ``ValueError`` (with a plain-English message) for
    files that are not GGUF, are truncated or damaged, and ``OSError`` when the
    file cannot be opened or read.

    Blocking: call it from a worker thread (``asyncio.to_thread``).
    """
    with open(path, "rb", buffering=0) as f:
        size = os.fstat(f.fileno()).st_size
        if size < 24:
            if size >= 4 and f.read(4) != MAGIC:
                raise ValueError("This is not a GGUF model file.")
            raise ValueError("The file is too small to be a GGUF model (an unfinished download?).")
        f.seek(0)
        return _parse(_Reader(f, size))
