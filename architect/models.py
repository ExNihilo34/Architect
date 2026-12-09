"""Models: find GGUF files on disk, name them, and judge what fits this PC.

* ``scan()`` walks the model folders from Settings (in a worker thread),
  groups split files, pairs image projectors (mmproj) with their model and
  flags files llama-server could not use.
* ``friendly_name()`` / ``friendly_from_router_id()`` turn file names, GGUF
  metadata and Hugging Face ids into names like "Gemma 4 12B".
* ``CATALOG`` is the curated list of downloads; ``catalog_for()`` adds a
  plain-English fit verdict for this PC (``fit_verdict()``).
* ``auto_context()`` picks a context size when llama.cpp runs on the CPU.
* ``find_model_folders()`` looks for folders with models that Architect doesn't read
  yet (other apps' folders, the user's folders, every fixed drive), and
  ``list_folder()`` lists sub-folders for the folder dialog. Both are bounded
  in time and only for the PC itself.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
import re
import ntpath
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from architect.config import read_json, write_bytes_atomic
from architect.gguf import GGUFMeta, read_meta
from architect.schema import CatalogEntry, Hardware, UserError

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"
GiB = 1024 ** 3

MAX_DEPTH = 4  # folder levels below each model folder
MAX_DIRS = 20_000  # safety net for huge trees (e.g. a whole drive added as a model folder)
MAX_GGUF_FILES = 5_000
CACHE_VERSION = 1

# llama-server's INI parser (common/preset.cpp) ends a value at ';' or '#' (comments) and at a
# line break. Brackets are ordinary characters inside a value. Other control characters (DEL
# included) are refused by Architect's preset writer too (llamasrv._ini_problem).
_BAD_INI_CHARS = (";", "#", "\n", "\r")
_DRAFT_PREFIXES = ("mtp-", "dflash-", "dspark-", "eagle3-")  # speculative-decoding sidecars
_SKIP_DIR_NAMES = frozenset({"node_modules", "$recycle.bin", "system volume information"})

# Windows file attributes (st_file_attributes)
_FILE_ATTRIBUTE_HIDDEN = 0x2
_FILE_ATTRIBUTE_OFFLINE = 0x1000
_FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
_FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
_CLOUD_ONLY = _FILE_ATTRIBUTE_OFFLINE | _FILE_ATTRIBUTE_RECALL_ON_OPEN | _FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS

_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SPLIT_RE = re.compile(r"^(?P<prefix>.+)-(?P<idx>\d{5})-of-(?P<cnt>\d{5})\.gguf$", re.IGNORECASE)
_SPLIT_SUFFIX_RE = re.compile(r"-\d{5}-of-\d{5}$", re.IGNORECASE)

# Quantization tokens in file names, e.g. Q4_K_M, UD-Q4_K_XL, IQ3_XXS, Q8_0, BF16, MXFP4_MOE.
_QUANT_RE = re.compile(
    r"(?<![A-Za-z0-9])(?P<ud>UD[-_])?(?P<q>"
    r"IQ[1-4]_(?:XXS|XS|NL|S|M)"
    r"|Q[1-8]_K(?:_(?:XXL|XL|XS|S|M|L))?"
    r"|Q[1-8]_[01](?:_[48]_[48])?"
    r"|TQ[12]_0"
    r"|MXFP4(?:_MOE)?"
    r"|NVFP4"
    r"|F8_E4M3"
    r"|BF16|FP16|F16|FP32|F32"
    r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_PRECISION_RE = re.compile(r"(?<![a-z0-9])(bf16|fp16|f16|q8_0|fp32|f32)(?![a-z0-9])")

# Parameter-count tokens: 12B, 0.6B, 270M, 8x7B, A3B (active), E4B (effective).
_SIZE_RE = re.compile(r"^\d+(?:\.\d+)?[BMT]$", re.IGNORECASE)
_MOE_SIZE_RE = re.compile(r"^\d+x\d+(?:\.\d+)?[BMT]$", re.IGNORECASE)
_ACTIVE_RE = re.compile(r"^A\d+(?:\.\d+)?[BM]$", re.IGNORECASE)
_EFFECTIVE_RE = re.compile(r"^E\d+(?:\.\d+)?[BM]$", re.IGNORECASE)
_NAME_VERSION_RE = re.compile(r"^([A-Za-z]{3,})(\d+(?:\.\d+)*)$")  # Qwen3.6 -> Qwen 3.6
_HEX_RE = re.compile(r"^[0-9a-f]{12,}$", re.IGNORECASE)
_WORD_SPLIT_RE = re.compile(r"[\s_\-]+|(?<!\d)\.|\.(?!\d)")

_ACRONYMS = {
    "gpt": "GPT", "oss": "OSS", "glm": "GLM", "moe": "MoE", "vl": "VL", "hf": "HF", "llm": "LLM",
    "ai": "AI", "lm": "LM", "ud": "UD", "mtp": "MTP", "qat": "QAT", "sft": "SFT", "dpo": "DPO",
}
_GENERIC_TAIL = frozenset({"it", "instruct", "chat", "gguf", "hf", "i1", "imat", "imatrix"})
_GENERIC_FINETUNE = frozenset({"it", "instruct", "chat", "hf"})
_JUNK_LABELS = frozenset({
    "model", "models", "hf", "workspace", "merged", "output", "out", "tmp", "temp", "llm", "gguf",
    "unknown", "converted", "none", "null", "untitled", "checkpoint", "pytorch_model",
})

_FTYPE_NAMES: dict[int, str] = {
    0: "F32", 1: "F16", 2: "Q4_0", 3: "Q4_1", 4: "Q4_1_F16", 7: "Q8_0", 8: "Q5_0", 9: "Q5_1",
    10: "Q2_K", 11: "Q3_K_S", 12: "Q3_K_M", 13: "Q3_K_L", 14: "Q4_K_S", 15: "Q4_K_M",
    16: "Q5_K_S", 17: "Q5_K_M", 18: "Q6_K", 19: "IQ2_XXS", 20: "IQ2_XS", 21: "Q2_K_S",
    22: "IQ3_XS", 23: "IQ3_XXS", 24: "IQ1_S", 25: "IQ4_NL", 26: "IQ3_S", 27: "IQ3_M",
    28: "IQ2_S", 29: "IQ2_M", 30: "IQ4_XS", 31: "IQ1_M", 32: "BF16", 33: "Q4_0_4_4",
    34: "Q4_0_4_8", 35: "Q4_0_8_8", 36: "TQ1_0", 37: "TQ2_0", 38: "MXFP4", 39: "NVFP4",
    40: "Q1_0", 41: "Q2_0", 42: "F8_E4M3",
}
_FTYPE_GUESSED = 1024


@dataclass
class LocalModel:
    """A model file (or split set) found in one of the user's folders."""

    id: str  # slug of the file name without .gguf / -0000N-of-0000M; unique; only [A-Za-z0-9._-]
    name: str  # "Gemma 4 12B"
    path: str  # first shard
    shards: list[str]  # other shards in order
    mmproj: str  # projector path or ""
    size_bytes: int  # all shards
    quant: str
    params: str
    arch: str
    context_max: int
    moe: bool
    mtime: float
    usable: bool = True
    problem: str = ""


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


def quant_name(file_type: int) -> str:
    """llama_ftype (GGUF ``general.file_type``) -> "Q4_K_M", "Q8_0", "F16", "BF16", "MXFP4", ...

    Returns "" for unknown values (and for -1, "not set")."""
    if isinstance(file_type, bool) or not isinstance(file_type, int) or file_type < 0:
        return ""
    return _FTYPE_NAMES.get(file_type & ~_FTYPE_GUESSED, "")


def quant_from_filename(name: str) -> str:
    """The quantization named in a file name, upper-cased: "Q4_K_M", "UD-Q4_K_XL",
    "IQ3_XXS", "Q8_0", "F16", "BF16", "MXFP4", "Q4_0" ... or "" if none.
    FP16/FP32 are reported as F16/F32. The last match wins."""
    m = _last_quant_match(_basename(name))
    return _quant_text(m) if m else ""


def _last_quant_match(text: str) -> Optional[re.Match[str]]:
    last = None
    for m in _QUANT_RE.finditer(text):
        last = m
    return last


def _quant_text(m: re.Match[str]) -> str:
    q = m.group("q").upper()
    q = {"FP16": "F16", "FP32": "F32"}.get(q, q)
    return ("UD-" + q) if m.group("ud") else q


def _strip_quant(text: str) -> str:
    m = _last_quant_match(text)
    if not m:
        return text
    return (text[:m.start()] + text[m.end():]).strip(" -_.")


def _basename(path: str) -> str:
    """Last path component for both Windows and POSIX separators."""
    return re.split(r"[\\/]", str(path or ""))[-1]


def _model_stem(file_name: str) -> str:
    """File name without folder, ``.gguf`` and the split suffix."""
    base = _basename(file_name)
    if base.lower().endswith(".gguf"):
        base = base[:-5]
    return _SPLIT_SUFFIX_RE.sub("", base)


def _clean(text: str) -> str:
    return "".join(ch for ch in (text or "") if ch >= " " and ch != "\x7f").strip()


def _is_size(tok: str) -> bool:
    return bool(_SIZE_RE.match(tok) or _MOE_SIZE_RE.match(tok))


def _pretty_token(tok: str) -> str:
    low = tok.lower()
    if low in _ACRONYMS:
        return _ACRONYMS[low]
    if _MOE_SIZE_RE.match(tok):
        return low[:-1] + low[-1].upper()  # 8x7b -> 8x7B
    if _SIZE_RE.match(tok) or _ACTIVE_RE.match(tok) or _EFFECTIVE_RE.match(tok):
        return tok.upper()
    m = _NAME_VERSION_RE.match(tok)
    if m:
        return f"{_pretty_token(m.group(1))} {m.group(2)}"
    if tok.islower():
        return tok[:1].upper() + tok[1:]
    return tok


def _words(text: str) -> list[str]:
    """Split a label into display words, e.g. "gemma-4-12b-it" -> ["Gemma", "4", "12B", "It"],
    "Qwen3.6-35B-A3B" -> ["Qwen 3.6", "35B-A3B"]."""
    # Split on spaces, '-', '_' and on dots that are not inside a version number
    # ("Instruct.i1" splits, "3.1" and "Qwen3.6" don't).
    toks = [t for t in _WORD_SPLIT_RE.split(_strip_quant(_clean(text))) if t and t.strip(".")]
    out: list[str] = []
    for tok in toks:
        tok = tok.strip(".")
        pretty = _pretty_token(tok)
        if out and _ACTIVE_RE.match(tok) and _is_size(out[-1]):
            out[-1] = f"{out[-1]}-{pretty}"  # 35B A3B -> 35B-A3B
        else:
            out.append(pretty)
    return out


def _drop_generic_tail(words: list[str]) -> list[str]:
    out = list(words)
    while len(out) > 1 and out[-1].lower() in _GENERIC_TAIL:
        out.pop()
    return out


def _usable_label(text: str) -> bool:
    t = _clean(text)
    if not t or len(t) > 80 or any(c in t for c in "/\\:"):
        return False
    if _HEX_RE.match(t) or t.lower() in _JUNK_LABELS:
        return False
    return any(c.isalpha() for c in t)


def _contains_words(words: list[str], extra: list[str]) -> bool:
    have = " ".join(words).lower().replace("-", " ").split()
    want = " ".join(extra).lower().replace("-", " ").split()
    return all(w in have for w in want)


def _pretty_size_label(label: str) -> str:
    """"35b-a3b" -> "35B-A3B", "12B" -> "12B"; "" unless every part is a size token."""
    text = _clean(label)
    if not text or len(text) > 24:
        return ""
    parts = [p for p in re.split(r"[\s_\-]+", text) if p]
    ok = all(_is_size(p) or _ACTIVE_RE.match(p) or _EFFECTIVE_RE.match(p) for p in parts)
    return "-".join(_pretty_token(p) for p in parts) if parts and ok else ""


def friendly_name(meta: GGUFMeta | None, file_name: str) -> str:
    """A short display name, e.g. "Gemma 4 12B", from GGUF metadata (basename +
    size label + finetune, or general.name) with the file name as fallback.
    Junk metadata (paths, commit hashes, "models") is ignored and generic
    suffixes like "It"/"Instruct" are dropped."""
    meta = meta if isinstance(meta, GGUFMeta) else GGUFMeta()
    words: list[str] = []
    label = _pretty_size_label(meta.size_label)
    size = [label] if label else []
    if _usable_label(meta.basename):
        words = _words(meta.basename)
        if size and not _contains_words(words, size):
            words += size
        if _usable_label(meta.finetune):
            ft = [w for w in _words(meta.finetune) if w.lower() not in _GENERIC_FINETUNE]
            if ft and not _contains_words(words, ft):
                words += ft
    elif _usable_label(meta.name):
        words = _words(meta.name)
        if size and not _contains_words(words, size):
            words += size
    if not words:
        words = _words(_model_stem(file_name))
    words = _drop_generic_tail(words)
    name = " ".join(words).strip()[:80].strip()
    return name or _model_stem(file_name)[:80] or "Model"


def friendly_from_router_id(model_id: str) -> tuple[str, str]:
    """Name and quant for a router model id.

    "unsloth/gemma-4-12b-it-GGUF:Q4_K_M" -> ("Gemma 4 12B It", "Q4_K_M"). Ids
    without a ":QUANT" tag (e.g. Architect's own folder ids such as
    "gemma-4-12b-it-Q4_K_M") take the quant from the name."""
    mid = _clean(str(model_id or ""))
    repo, sep, tag = mid.rpartition(":")
    if not sep or "/" in tag:
        repo, tag = mid, ""
    tail = repo.rsplit("/", 1)[-1]
    if tail.lower().endswith(".gguf"):
        tail = tail[:-5]
    tail = re.sub(r"[-_.]gguf$", "", tail, flags=re.IGNORECASE)
    quant = tag.strip().upper() if tag.strip() else quant_from_filename(tail)
    words = _words(_SPLIT_SUFFIX_RE.sub("", tail))
    name = " ".join(words).strip()[:80].strip()
    return (name or tail or mid or "Model"), quant


def _params_from(meta: GGUFMeta, stem: str) -> str:
    label = _pretty_size_label(meta.size_label)
    if label:
        return label
    for word in _words(stem):
        for part in word.split(" "):
            head = part.split("-")[0]
            if _is_size(head) or _EFFECTIVE_RE.match(head):
                return part
    return ""


def _slug(stem: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-.")
    return s[:100].strip("-.") or "model"


# ---------------------------------------------------------------------------
# Scan
# ---------------------------------------------------------------------------


@dataclass
class _File:
    path: str
    name: str
    size: int
    mtime: float
    attrs: int = 0


@dataclass
class _Candidate:
    first: _File
    others: list[_File] = field(default_factory=list)
    meta: Optional[GGUFMeta] = None
    problems: list[str] = field(default_factory=list)
    mmproj: str = ""


_CLOUD_PROBLEM = ("This file is in OneDrive (or another cloud folder) but isn't downloaded to this PC. "
                  "In File Explorer, right-click it and choose \"Always keep on this device\", then rescan.")


# (path, size, mtime) -> metadata, or None for a file that couldn't be read (so a damaged or
# hostile file is parsed once per change, not on every rescan).
_meta_cache: OrderedDict[tuple[str, int, float], Optional[GGUFMeta]] = OrderedDict()
_meta_lock = threading.Lock()
_META_CACHE_MAX = 1024


def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(p)))


def _is_within(path: str, parent: str) -> bool:
    if path == parent:
        return True
    parent = parent.rstrip("\\/")
    return path.startswith(parent + os.sep) or (os.altsep is not None and path.startswith(parent + os.altsep))


def _dir_key(path: str) -> Any:
    try:
        st = os.stat(path)
        if st.st_ino:
            return (st.st_dev, st.st_ino)
    except OSError:
        pass
    return _norm(os.path.realpath(path))


def _file_attrs(st: os.stat_result) -> int:
    return int(getattr(st, "st_file_attributes", 0) or 0)


def _is_cloud_only(attrs: int) -> bool:
    """True for OneDrive/Dropbox "online-only" placeholders: reading them would
    start a multi-gigabyte download."""
    return bool(attrs & _CLOUD_ONLY)


def _skip_dir(entry: os.DirEntry, skip: set[str]) -> bool:
    name = entry.name
    if name.startswith(".") or name.lower() in _SKIP_DIR_NAMES:
        return True
    if IS_WINDOWS:
        try:
            if _file_attrs(entry.stat(follow_symlinks=False)) & _FILE_ATTRIBUTE_HIDDEN:
                return True
        except OSError:
            return True
    return _norm(entry.path) in skip


def clean_folder(text: str) -> str:
    """A folder or file path as typed or pasted: surrounding spaces and the quotes Windows
    Explorer's "Copy as path" adds are removed (a '"' can't be part of a Windows path)."""
    if not isinstance(text, str):
        return ""
    out = text.strip()
    while len(out) >= 2 and out[0] == out[-1] and out[0] in "\"'":
        out = out[1:-1].strip()
    return out.strip('"').strip()


def expand_folder(text: str) -> str:
    """A folder the user just typed on the PC, ready to store: cleaned like clean_folder(),
    with environment variables (``%USERPROFILE%\\Models``) and ``~`` filled in. Only for new
    entries: stored folders are used as they are (the scan never expands variables)."""
    out = clean_folder(text)
    if not out or "\x00" in out:
        return out
    return os.path.expanduser(os.path.expandvars(out))


def _walk(folders: list[str], skip_dirs: list[str]) -> list[tuple[str, list[_File]]]:
    """Collect .gguf files per folder (folders in discovery order, files sorted)."""
    skip = {_norm(os.path.expanduser(d)) for d in skip_dirs if isinstance(d, str) and d.strip()}
    by_dir: dict[str, list[_File]] = {}
    order: list[str] = []
    seen_dirs: set[Any] = set()
    seen_files: set[str] = set()
    n_dirs = 0
    for root in folders:
        root = clean_folder(root) if isinstance(root, str) else ""
        if not root or "\x00" in root:
            continue
        # Environment variables are not expanded here: a stored folder is used as it is (see
        # expand_folder() for what the user types in; folders Architect 1.0 saved with variables are
        # filled in when config.json is read). A relative path would depend on the folder Architect
        # happened to start in, so it is skipped.
        root = os.path.expanduser(root)
        if not os.path.isabs(root):
            log.info("model scan: skipping %s (not a full folder path)", root)
            continue
        root = os.path.abspath(root)
        if not os.path.isdir(root):
            log.info("model scan: the folder %s doesn't exist (or can't be opened)", root)
            continue
        nroot = _norm(root)
        if any(_is_within(nroot, s) for s in skip):
            log.info("model scan: skipping %s (it is inside llama.cpp's download cache)", root)
            continue
        stack: list[tuple[str, int]] = [(root, 0)]
        while stack:
            d, depth = stack.pop()
            key = _dir_key(d)
            if key in seen_dirs:
                continue
            seen_dirs.add(key)
            n_dirs += 1
            if n_dirs > MAX_DIRS:
                log.warning("model scan: stopped after %d folders; add a more specific model folder", MAX_DIRS)
                return [(k, by_dir[k]) for k in order]
            try:
                with os.scandir(d) as it:
                    entries = sorted(it, key=lambda e: e.name.lower())
            except OSError as e:
                log.debug("model scan: cannot list %s: %s", d, e)
                continue
            subdirs: list[str] = []
            for entry in entries:
                try:
                    if entry.is_dir():
                        if depth < MAX_DEPTH and not _skip_dir(entry, skip):
                            subdirs.append(entry.path)
                        continue
                    name = entry.name
                    if not name.lower().endswith(".gguf") or name.startswith(".") or not entry.is_file():
                        continue
                    np = _norm(entry.path)
                    if np in seen_files:
                        continue
                    st = entry.stat()
                except OSError:
                    continue
                if len(seen_files) >= MAX_GGUF_FILES:
                    log.warning("model scan: stopped after %d GGUF files", MAX_GGUF_FILES)
                    return [(k, by_dir[k]) for k in order]
                seen_files.add(np)
                if d not in by_dir:
                    by_dir[d] = []
                    order.append(d)
                by_dir[d].append(_File(entry.path, name, int(st.st_size), float(st.st_mtime), _file_attrs(st)))
            stack.extend((p, depth + 1) for p in reversed(subdirs))
    return [(k, by_dir[k]) for k in order]


def _meta_for(f: _File) -> Optional[GGUFMeta]:
    """Read (or reuse) a file's metadata; None if it can't be read. Failures are remembered too
    (until the file changes), and no error from one file can stop the scan."""
    key = (_norm(f.path), f.size, f.mtime)
    with _meta_lock:
        if key in _meta_cache:
            _meta_cache.move_to_end(key)
            return _meta_cache[key]
    meta: Optional[GGUFMeta]
    try:
        meta = read_meta(f.path)
    except (OSError, ValueError) as e:
        log.info("model scan: skipping %s: %s", f.path, e)
        meta = None
        if isinstance(e, OSError) and not isinstance(e, (FileNotFoundError, IsADirectoryError)):
            return None  # possibly temporary (file in use): try again next time
    except MemoryError:
        log.warning("model scan: skipping %s: it needs too much memory to read", f.path)
        meta = None
    except Exception:  # noqa: BLE001 - one odd file must not break the whole scan
        log.exception("model scan: skipping %s", f.path)
        meta = None
    with _meta_lock:
        _meta_cache[key] = meta
        while len(_meta_cache) > _META_CACHE_MAX:
            _meta_cache.popitem(last=False)
    return meta


def _bad_chars(path: str) -> list[str]:
    """The characters of ``path`` that Architect can't write into llama-server's preset file."""
    out = [c for c in _BAD_INI_CHARS if c in path]
    for ch in path:
        o = ord(ch)
        if (o < 32 and ch not in "\t\r\n") or o == 127:
            out.append("\x00")  # stands for "a control character"
            break
    for ch in path:
        if 0xD800 <= ord(ch) <= 0xDFFF:
            out.append("\ud800")  # stands for "a character that isn't valid text"
            break
    return out


def _describe_chars(chars: list[str]) -> str:
    names = []
    for c in chars:
        if c in "\r\n":
            label = "a line break"
        elif c == "\x00":
            label = "a control character"
        elif c == "\ud800":
            label = "a character Windows can't show as text"
        else:
            label = f"'{c}'"
        if label not in names:
            names.append(label)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def path_problem(path: str) -> str:
    """Plain-English problem for a path llama-server's preset file can't hold, or "".

    Refused: ';' and '#' (llama.cpp reads them as the start of a comment), line breaks, other
    control characters and text that can't be written as UTF-8 (e.g. a broken file name)."""
    bad = _bad_chars(path)
    if not bad:
        return ""
    cut = max(path.rfind("/"), path.rfind("\\"))
    folder, name = path[:cut + 1], path[cut + 1:]
    if _bad_chars(name) and not _bad_chars(folder):
        return (f"The file name contains {_describe_chars(_bad_chars(name))}, which llama.cpp can't read. "
                "Rename the file, then rescan.")
    return (f"The folder name contains {_describe_chars(_bad_chars(folder))}, which llama.cpp can't read. "
            "Rename the folder (or move the model to another folder), then rescan.")


def _projector_rank(f: _File, meta: Optional[GGUFMeta]) -> int:
    m = _PRECISION_RE.search(f.name.lower())
    tok = m.group(1) if m else ""
    if tok in ("f16", "fp16"):
        return 0
    if tok == "bf16":
        return 1
    if tok == "q8_0":
        return 2
    if not tok and meta is not None:
        return {1: 0, 32: 1, 7: 2}.get(meta.file_type, 3)
    return 3


def _alnum(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def _file_family(stem: str) -> str:
    return _alnum(_strip_quant(stem))


def _meta_family(meta: Optional[GGUFMeta]) -> str:
    if meta is None:
        return ""
    if _usable_label(meta.basename):
        return _alnum(meta.basename + meta.size_label)
    return _alnum(meta.name) if _usable_label(meta.name) else ""


def _projector_family(f: _File) -> str:
    stem = _model_stem(f.name).lower().replace("mmproj", " ")
    stem = _PRECISION_RE.sub(" ", stem)
    stem = re.sub(r"(?<![a-z0-9])model(?![a-z0-9])", " ", stem)
    return _file_family(stem)


def _pair_projectors(cands: list[_Candidate], projectors: list[tuple[_File, GGUFMeta]]) -> None:
    usable = [(f, m) for f, m in projectors if not path_problem(f.path)]
    if not cands or not usable:
        return
    file_fams = {_file_family(_model_stem(c.first.name)) for c in cands}
    meta_fams = {_meta_family(c.meta) for c in cands}
    one_family = len(cands) == 1 or len(file_fams) == 1 or (len(meta_fams) == 1 and "" not in meta_fams)
    for c in cands:
        fam = _file_family(_model_stem(c.first.name))
        mfam = _meta_family(c.meta)
        scored: list[tuple[int, int, str, str]] = []  # (-match strength, rank, name, path)
        for f, m in usable:
            strength = 0
            pfam = _projector_family(f)
            if len(pfam) >= 4 and pfam in fam:
                strength = len(pfam)
            pmeta = _meta_family(m)
            if len(mfam) >= 4 and pmeta == mfam:
                strength = max(strength, 1000)
            if strength or one_family:
                scored.append((-strength, _projector_rank(f, m), f.name.lower(), f.path))
        if scored:
            c.mmproj = min(scored)[3]


def _candidates_in_dir(files: list[_File]) -> list[_Candidate]:
    singles: list[_Candidate] = []
    projectors: list[tuple[_File, GGUFMeta]] = []
    splits: dict[tuple[str, int], dict[int, _File]] = {}
    for f in files:
        low = f.name.lower()
        if low.startswith(_DRAFT_PREFIXES):
            continue  # draft / multi-token-prediction sidecars, not chat models
        sm = _SPLIT_RE.match(f.name)
        if "mmproj" in low:
            if sm or _is_cloud_only(f.attrs):
                continue
            meta = _meta_for(f)
            if meta is not None:
                projectors.append((f, meta))
            continue
        if sm:
            idx, cnt = int(sm.group("idx")), int(sm.group("cnt"))
            if 1 <= idx <= cnt:
                splits.setdefault((sm.group("prefix").lower(), cnt), {})[idx] = f
            continue
        if _is_cloud_only(f.attrs):
            singles.append(_Candidate(f, problems=[_CLOUD_PROBLEM]))
            continue
        meta = _meta_for(f)
        if meta is None:
            continue
        if meta.is_projector:
            projectors.append((f, meta))
            continue
        if meta.type in ("adapter", "imatrix") or meta.tensor_count == 0:
            continue  # LoRA adapters, importance matrices, vocabulary-only files
        singles.append(_Candidate(f, meta=meta))

    for (_prefix, cnt), parts in splits.items():
        first = parts.get(1)
        if first is None:
            log.info("model scan: split model without its first part ignored: %s", next(iter(parts.values())).path)
            continue
        others = [parts[i] for i in sorted(parts) if i != 1]
        cand = _Candidate(first, others)
        if any(_is_cloud_only(p.attrs) for p in parts.values()):
            cand.problems.append(_CLOUD_PROBLEM)
        else:
            meta = _meta_for(first)
            if meta is None:
                continue
            if meta.is_projector or meta.type in ("adapter", "imatrix"):
                continue
            cand.meta = meta
        if len(parts) < cnt:
            cand.problems.append(
                f"This model is split into {cnt} files but only {len(parts)} are in the folder. "
                "Download the missing parts into the same folder, then rescan.")
        singles.append(cand)

    _pair_projectors([c for c in singles if c.meta is not None], projectors)  # not cloud-only ones
    return singles


def _to_model(c: _Candidate) -> LocalModel:
    meta = c.meta or GGUFMeta()
    stem = _model_stem(c.first.name)
    quant = quant_from_filename(c.first.name) or quant_name(meta.file_type)
    problems = list(c.problems)
    for p in [c.first.path] + [o.path for o in c.others]:
        prob = path_problem(p)
        if prob:
            problems.insert(0, prob)
            break
    return LocalModel(
        id=_slug(stem),
        name=friendly_name(meta, c.first.name),
        path=c.first.path,
        shards=[o.path for o in c.others],
        mmproj=c.mmproj,
        size_bytes=c.first.size + sum(o.size for o in c.others),
        quant=quant,
        params=_params_from(meta, stem),
        arch=meta.arch,
        context_max=meta.context_length,
        moe=meta.expert_count > 0,
        mtime=c.first.mtime,
        usable=not problems,
        problem=problems[0] if problems else "",
    )


def _assign_ids(models: list[LocalModel]) -> None:
    """Make ids unique (case-insensitively). The first file keeps the plain
    slug; later duplicates get a short hash of their path, which stays the
    same between scans."""
    used: set[str] = set()
    for m in models:
        mid = m.id
        if mid.lower() in used:
            digest = hashlib.sha1(_norm(m.path).encode("utf-8", "replace")).hexdigest()
            mid = f"{m.id[:90]}-{digest[:6]}"
            n = 2
            while mid.lower() in used:
                mid = f"{m.id[:90]}-{digest[:6]}-{n}"
                n += 1
        m.id = mid
        used.add(mid.lower())


def scan_sync(folders: list[str], skip_dirs: list[str]) -> list[LocalModel]:
    """Blocking version of ``scan()``."""
    models: list[LocalModel] = []
    for _d, files in _walk(list(folders or []), list(skip_dirs or [])):
        for cand in _candidates_in_dir(files):
            try:
                models.append(_to_model(cand))
            except Exception:  # noqa: BLE001 - one odd file must not break the whole scan
                log.exception("model scan: could not describe %s", cand.first.path)
    _assign_ids(models)
    models.sort(key=lambda m: (m.name.lower(), m.quant, m.id.lower()))
    return models


async def scan(folders: list[str], skip_dirs: list[str]) -> list[LocalModel]:
    """Find GGUF models in ``folders`` (runs in a worker thread).

    Walks up to 4 folder levels deep, skipping hidden folders, ``node_modules``,
    ``$RECYCLE.BIN``, ``System Volume Information`` and ``skip_dirs`` (pass the
    Hugging Face cache: the router lists those models itself). Split models are
    grouped (``path`` = part 1, ``shards`` = the rest); image projectors in the
    same folder are paired (F16 preferred, then BF16, then Q8_0); projector,
    draft (``mtp-``, ``dflash-``, ``dspark-``, ``eagle3-``), adapter and
    vocabulary-only files are not listed; unreadable files are skipped. Paths
    llama-server can't use are listed with ``usable=False`` and a ``problem``.
    Sorted by name."""
    return await asyncio.to_thread(scan_sync, list(folders or []), list(skip_dirs or []))


# ---------------------------------------------------------------------------
# Scan cache
# ---------------------------------------------------------------------------


def save_scan_cache(path: str | os.PathLike, models: list[LocalModel]) -> None:
    """Write the scan result atomically (``models-cache.json``). ASCII JSON, so even a file
    name that isn't valid text (possible on NTFS and Linux) can be stored."""
    data = json.dumps({"version": CACHE_VERSION, "models": [asdict(m) for m in models]}, indent=2,
                      ensure_ascii=True) + "\n"
    write_bytes_atomic(path, data.encode("ascii"))


def recheck_models(models: list[LocalModel]) -> list[LocalModel]:
    """Cheap re-check of cached scan results before llama.cpp reads them (blocking: run it in a
    thread): a model whose file is gone or is now an online-only OneDrive/Dropbox placeholder
    (reading it would start a download of the whole file) is marked unusable; such a projector
    is dropped. Returns new objects; the list order is kept."""
    out: list[LocalModel] = []
    for m in models:
        m = copy.copy(m)
        if m.usable:
            for p in [m.path, *m.shards]:
                try:
                    st = os.stat(p)
                except OSError:
                    m.usable, m.problem = False, ("The model file isn't there any more. Rescan your model "
                                                  "folders.")
                    break
                if _is_cloud_only(_file_attrs(st)):
                    m.usable, m.problem = False, _CLOUD_PROBLEM
                    break
        if m.mmproj:
            try:
                if _is_cloud_only(_file_attrs(os.stat(m.mmproj))):
                    m.mmproj = ""
            except OSError:
                m.mmproj = ""
        out.append(m)
    return out


def _model_from_dict(d: Any) -> Optional[LocalModel]:
    if not isinstance(d, dict):
        return None

    def s(key: str) -> str:
        v = d.get(key, "")
        return v if isinstance(v, str) else ""

    def i(key: str) -> int:
        v = d.get(key, 0)
        return max(0, v) if isinstance(v, int) and not isinstance(v, bool) else 0

    mid, path = s("id"), s("path")
    if not _ID_RE.match(mid) or not path:
        return None
    shards = d.get("shards", [])
    if not isinstance(shards, list) or not all(isinstance(x, str) and x for x in shards):
        return None
    mtime = d.get("mtime", 0.0)
    m = LocalModel(
        id=mid, name=s("name") or friendly_name(None, _basename(path)), path=path, shards=list(shards),
        mmproj=s("mmproj"), size_bytes=i("size_bytes"), quant=s("quant"), params=s("params"),
        arch=s("arch"), context_max=i("context_max"), moe=d.get("moe") is True,
        mtime=float(mtime) if isinstance(mtime, (int, float)) and not isinstance(mtime, bool) else 0.0,
        usable=d.get("usable", True) is not False, problem=s("problem"),
    )
    if m.mmproj and path_problem(m.mmproj):
        m.mmproj = ""
    prob = next((p for p in (path_problem(x) for x in [m.path, *m.shards]) if p), "")
    if prob:
        m.usable, m.problem = False, prob
    if not m.usable and not m.problem:
        m.problem = "Architect can't use this model. Rescan your model folders."
    return m


def load_scan_cache(path: str | os.PathLike) -> list[LocalModel]:
    """Read the last scan result; [] if the file is missing or damaged.
    Bad entries are dropped and paths are re-checked for characters
    llama-server can't read."""
    data = read_json(path, None)
    if not isinstance(data, dict) or data.get("version") != CACHE_VERSION or not isinstance(data.get("models"), list):
        return []
    out: list[LocalModel] = []
    seen: set[str] = set()
    for item in data["models"]:
        m = _model_from_dict(item)
        if m is None or m.id.lower() in seen:
            continue
        seen.add(m.id.lower())
        out.append(m)
    return out


# ---------------------------------------------------------------------------
# Hugging Face cache
# ---------------------------------------------------------------------------


def hf_cache_files(model_id: str, cache_dir: Optional[str] = None) -> list[str]:
    """The GGUF files of a downloaded model "user/repo:TAG" in llama.cpp's Hugging Face cache
    (``<cache>/models--user--repo/snapshots/*/``): the model file(s) whose name ends with TAG
    (llama.cpp's rule: the last "-" or "."-separated part, any case; all parts of a split
    model) followed by the image projector, if one was downloaded. [] if nothing is found.
    Blocking (a few stat calls)."""
    key = _router_key(model_id) if isinstance(model_id, str) else None
    if key is None:
        return []
    repo = model_id.rpartition(":")[0].strip()
    user, _, name = repo.partition("/")
    root = os.path.join(cache_dir or hf_cache_dir(), f"models--{user}--{name}", "snapshots")
    tag = key[1]
    try:
        snaps = sorted((e for e in os.scandir(root) if e.is_dir()), key=lambda e: e.stat().st_mtime,
                       reverse=True)
    except OSError:
        return []
    for snap in snaps:
        models: list[str] = []
        projectors: list[str] = []
        try:
            for dirpath, _dirs, files in os.walk(snap.path):
                for fn in sorted(files):
                    if not fn.lower().endswith(".gguf"):
                        continue
                    full = os.path.join(dirpath, fn)
                    if "mmproj" in fn.lower():
                        projectors.append(full)
                        continue
                    stem = _SPLIT_SUFFIX_RE.sub("", fn[:-5])
                    if re.split(r"[-.]", stem)[-1].upper() == tag:
                        models.append(full)
        except OSError:
            continue
        if models:
            return models + projectors[:1]
    return []


def hf_cache_size(model_id: str, cache_dir: Optional[str] = None) -> int:
    """Bytes on disk of a downloaded model (see hf_cache_files); 0 if unknown."""
    total = 0
    for f in hf_cache_files(model_id, cache_dir):
        try:
            total += os.path.getsize(f)
        except OSError:
            pass
    return total


def hf_cache_dir() -> str:
    """Where llama.cpp keeps downloaded models (same order as llama.cpp's
    hf-cache.cpp): LLAMA_CACHE, HF_HUB_CACHE, HUGGINGFACE_HUB_CACHE,
    HF_HOME/hub, XDG_CACHE_HOME/huggingface/hub, then ~/.cache/huggingface/hub
    (USERPROFILE on Windows)."""
    env = os.environ
    for var, sub in (("LLAMA_CACHE", ()), ("HF_HUB_CACHE", ()), ("HUGGINGFACE_HUB_CACHE", ()),
                     ("HF_HOME", ("hub",)), ("XDG_CACHE_HOME", ("huggingface", "hub"))):
        value = env.get(var)
        if value:
            return os.path.join(value, *sub)
    home = env.get("USERPROFILE" if IS_WINDOWS else "HOME") or os.path.expanduser("~")
    return os.path.join(home, ".cache", "huggingface", "hub")


# ---------------------------------------------------------------------------
# Finding models that are already on this PC
# ---------------------------------------------------------------------------
#
# The model folders in Settings start as three guesses (config.default_model_folders). An owner
# whose models are somewhere else gets two helpers. Both are for the PC itself only (the gateway
# refuses them for paired devices):
#
# * find_model_folders(): a bounded look through the places other local-AI apps keep GGUF files,
#   the user's own folders and the top levels of every fixed drive. It reports folders, never
#   single files, and adds nothing by itself: the owner chooses, the folder goes into the
#   model-folder setting, and the normal scan() reads it.
# * list_folder(): the sub-folders of one folder, by name, for the folder dialog.
#
# Both read folder listings and, for the search, the header of .gguf files (gguf.read_meta, exactly
# as the scan does); nothing else is opened and nothing is ever written. Each call works on a
# thread of its own: a listing can hang for as long as the system likes (a disk that went to
# sleep, a mapped network drive that is gone), so the caller stops waiting after a fixed time and
# such a thread ends by itself whenever the system answers.
#
# Where other apps keep models (their documentation, December 2026):
#   LM Studio      <home>/models/<publisher>/<repo>/*.gguf. <home> is ~/.lmstudio, in older
#                  versions ~/.cache/lm-studio, or the folder named in ~/.lmstudio-home-pointer.
#   Jan            <data>/llamacpp/models/<org>/<repo>/model.gguf (older: <data>/models and
#                  ~/jan/models). <data> is %APPDATA%\Jan\data, ~/Library/Application
#                  Support/Jan/data or $XDG_DATA_HOME/Jan/data.
#   GPT4All        %LOCALAPPDATA%\nomic.ai\GPT4All, ~/Library/Application Support/nomic.ai/GPT4All,
#                  ~/.local/share/nomic.ai/GPT4All (*.gguf in one folder).
#   AnythingLLM    <storage>/models; <storage> is %APPDATA%\anythingllm-desktop\storage,
#                  ~/Library/Application Support/anythingllm-desktop/storage or
#                  ~/.config/anythingllm-desktop/storage.
#   text-generation-webui ("textgen"), KoboldCpp
#                  wherever they were unpacked (user_data/models, models, or next to the
#                  program): found by the sweep, which goes deeper below folders with names like
#                  these (_modelish).
#   Hugging Face   the hub cache (models--user--repo/snapshots/<commit>/*.gguf). The one llama.cpp
#                  downloads into (hf_cache_dir(), Architect's own downloads included) is never
#                  offered: the router lists those models itself. Another hub cache (only when
#                  LLAMA_CACHE or HF_HUB_CACHE points llama.cpp elsewhere) can be added like any
#                  folder: the scan reads the snapshot files, which llama.cpp loads by path.
#   llama.cpp      its old cache (%LOCALAPPDATA%\llama.cpp) is not offered: llama-server moves
#                  those files into the hub cache when it starts.
#   Ollama, Msty   keep models as "blobs" without the .gguf ending, some in formats llama.cpp
#                  can't load. Not offered; the search only reports that such models exist
#                  ("ollama"), so the page can say why they aren't listed.

FIND_SECONDS = 12.0  # time one search may take
FIND_GRACE_SECONDS = 3.0  # how much longer the caller waits for a search stuck inside the system
FIND_MAX_DIRS = 12_000  # folders one search opens
FIND_ROOT_DIRS = 3_000  # ... and below one starting point (an app's folder, Documents, a drive)
FIND_MAX_FILES = 3_000  # .gguf files one search notes
FIND_MAX_ENTRIES = 5_000  # entries read from one folder
FIND_MAX_READS = 300  # .gguf headers one search reads; models past that are named after their files
FIND_MAX_FOLDERS = 12  # folders one search reports
FIND_NAMES = 3  # model names given for each folder
FIND_USER_DEPTH = 4  # folder levels below Desktop, Documents and Downloads
FIND_HOME_DEPTH = 3  # ... below the user's own folder
FIND_DRIVE_DEPTH = 3  # ... below the top of a drive
FIND_NAMED_DEPTH = 4  # ... below a folder named like a place for models ("AI", "LLM", "Models")
FIND_MAX_LEVEL = 9  # ... and never further down than this from a starting point

LIST_SECONDS = 4.0  # time one folder listing may take
LIST_PEEK_SECONDS = 1.5  # ... of which this much for counting the models in its sub-folders
LIST_MAX_FOLDERS = 400  # sub-folders one listing gives
LIST_PEEK_DEPTH = MAX_DEPTH - 1  # a sub-folder is looked into as far as the scan would go
LIST_PEEK_DIRS = 40  # folders opened below one sub-folder
MAX_PATH_TEXT = 1024  # characters of a path a page may send
FILE_THREADS = 8  # searches and listings waiting for the system at one time

DRIVE_FIXED, DRIVE_REMOVABLE, DRIVE_NETWORK = "fixed", "removable", "network"

_FILE_ATTRIBUTE_SYSTEM = 0x4
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_REPARSE_NAME_SURROGATE = 0x20000000  # reparse tags of links: symbolic links, junctions, mount points
_USER_SHELL_FOLDERS = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
_DOWNLOADS_VALUE = "{374DE290-123F-4565-9164-39C4925E467B}"
# Windows errors that mean "the drive or the other computer isn't there right now".
_WINERR_AWAY = frozenset({21, 53, 55, 59, 64, 67, 1167, 1231, 1232})

# Never opened by the search, at any level: other systems' and programs' own folders.
_FIND_SKIP_NAMES = _SKIP_DIR_NAMES | frozenset({
    "__pycache__", "site-packages", "appdata", "application data", "windows.old", "lost+found",
})
# ... and at the top of a drive: Windows, programs, other users' files.
_DRIVE_SKIP_NAMES = frozenset({
    "windows", "program files", "program files (x86)", "programdata", "users", "documents and settings",
    "recovery", "perflogs", "msocache", "config.msi", "boot", "efi", "drivers", "intel", "amd", "nvidia",
    "onedrivetemp", "inetpub", "swsetup",
})
# ... and at the top of the user's folder (macOS keeps every program's data in ~/Library).
_HOME_SKIP_NAMES = frozenset({"library", "applications"})
# Folder names (letters and digits only) that say "models are kept here": the folder to add is
# "D:\AI\Models" rather than "D:\AI\Models\publisher\repo-GGUF" ...
_COLLECTION_NAMES = frozenset({
    "ai", "aistuff", "aimodels", "llm", "llms", "llmmodels", "model", "models", "mymodels", "gguf", "ggufs",
    "ggufmodels", "languagemodels", "chatmodels", "localai", "localllm", "localllms", "localmodels", "ml",
    "lmstudio", "lmstudiomodels", "llama", "llamacpp", "kobold", "koboldcpp", "textgen", "textgenwebui",
    "textgenerationwebui", "oobabooga", "gpt4all", "huggingface", "hf", "jan",
})
# ... and words in a folder name that make the search go deeper below it.
_MODELISH_PARTS = ("gguf", "llm", "lmstudio", "kobold", "textgen", "oobabooga", "llamacpp", "localai",
                   "gpt4all", "huggingface", "languagemodel", "aimodel")

MSG_FOLDER_PATH = "Type the full path of a folder, for example D:\\AI\\Models."
MSG_FOLDER_GONE = "That folder doesn't exist. Check the path, or pick a folder from the list."
MSG_FOLDER_IS_FILE = "That is a file. Choose the folder it is in."
MSG_FOLDER_DENIED = "This folder is protected, so Architect can't open it."
MSG_FOLDER_AWAY = ("This folder can't be reached right now. If it is on another drive, check that the drive "
                   "is connected.")
MSG_FOLDER_SLOW = ("This folder took too long to answer. If it is on a network drive, check that the drive "
                   "is connected.")
MSG_FOLDER_NETWORK = ("Architect doesn't show what is inside folders on other computers. If your models are "
                      "in this one, you can still use it.")
MSG_FILES_BUSY = "Architect is still waiting for another folder to answer. Try again in a moment."

_file_threads = threading.BoundedSemaphore(FILE_THREADS)


async def _on_own_thread(fn: Any, *args: Any, timeout: float) -> Any:
    """Run blocking ``fn(*args)`` on a thread of its own and wait at most ``timeout`` seconds for
    it (asyncio.TimeoutError after that). The thread is a daemon and is simply left behind when
    the system doesn't answer, so a dead drive can neither use up the shared worker threads nor
    keep Architect from quitting. At most FILE_THREADS run at a time (UserError 503 beyond that)."""
    slots = _file_threads
    if not slots.acquire(blocking=False):
        raise UserError(MSG_FILES_BUSY, 503)
    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()

    def deliver(result: Any, error: Optional[BaseException]) -> None:
        if future.done():
            return  # the caller stopped waiting
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)

    def work() -> None:
        result: Any = None
        error: Optional[BaseException] = None
        try:
            result = fn(*args)
        except BaseException as e:  # noqa: BLE001 - handed to the caller
            error = e
        finally:
            slots.release()
        try:
            loop.call_soon_threadsafe(deliver, result, error)
        except RuntimeError:
            pass  # the event loop is closed: Architect is quitting

    try:
        threading.Thread(target=work, name="architect-files", daemon=True).start()
    except BaseException:
        slots.release()
        raise
    return await asyncio.wait_for(future, timeout)


# -- what the system knows: drives, the user's folders, other apps -------------------------------


def _home_dir() -> str:
    return os.path.expanduser("~")


def _drive_kind(root: str) -> str:
    """What kind of drive ``root`` ("D:\\") is: DRIVE_FIXED, DRIVE_REMOVABLE, DRIVE_NETWORK, or ""
    for anything else (no such drive, a CD drive). Asks Windows for the drive's type only: the
    drive itself is not opened, so a network drive that is gone doesn't make this wait."""
    if not IS_WINDOWS:
        return DRIVE_FIXED
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetDriveTypeW.restype = wintypes.UINT
        kind = int(kernel32.GetDriveTypeW(root))
    except (OSError, AttributeError, ValueError):
        return ""
    # 2 removable, 3 fixed, 4 network, 6 RAM disk (0 unknown, 1 no such drive, 5 CD-ROM)
    return {2: DRIVE_REMOVABLE, 3: DRIVE_FIXED, 4: DRIVE_NETWORK, 6: DRIVE_FIXED}.get(kind, "")


def _drives() -> list[tuple[str, str]]:
    """This PC's drives as (root, kind), e.g. [("C:\\", "fixed"), ("E:\\", "removable")]. Windows
    only: elsewhere there are no drive letters and the list is empty."""
    if not IS_WINDOWS:
        return []
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.GetLogicalDrives.argtypes = []
        kernel32.GetLogicalDrives.restype = wintypes.DWORD
        mask = int(kernel32.GetLogicalDrives())
    except (OSError, AttributeError, ValueError):
        return []
    out: list[tuple[str, str]] = []
    for i in range(26):
        if mask & (1 << i):
            root = f"{chr(ord('A') + i)}:\\"
            kind = _drive_kind(root)
            if kind:
                out.append((root, kind))
    return out


def _is_network_path(path: str) -> bool:
    """True for ``\\\\computer\\share`` paths (and Windows device paths such as ``\\\\?\\``)."""
    return IS_WINDOWS and path.replace("/", "\\").startswith("\\\\")


def _path_kind(path: str) -> str:
    """The kind of drive a full path is on (see _drive_kind); always DRIVE_FIXED off Windows."""
    if not IS_WINDOWS:
        return DRIVE_FIXED
    if _is_network_path(path):
        return DRIVE_NETWORK
    drive = os.path.splitdrive(path)[0]
    return _drive_kind(drive + "\\") if re.fullmatch(r"[A-Za-z]:", drive) else ""


def _user_places() -> list[tuple[str, str]]:
    """The user's Desktop, Documents and Downloads folders as (label, path). On Windows these
    are asked from the registry, because they are often moved (into OneDrive, to another drive);
    the usual folders below the user's own folder stand in for anything that can't be read."""
    home = _home_dir()
    places = {name: os.path.join(home, name) for name in ("Desktop", "Documents", "Downloads")}
    if IS_WINDOWS:
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _USER_SHELL_FOLDERS) as key:
                for label, value in (("Desktop", "Desktop"), ("Documents", "Personal"),
                                     ("Downloads", _DOWNLOADS_VALUE)):
                    try:
                        raw, _kind = winreg.QueryValueEx(key, value)
                    except OSError:
                        continue
                    path = os.path.expandvars(raw.strip()) if isinstance(raw, str) else ""
                    if path and "%" not in path and os.path.isabs(path):
                        places[label] = os.path.normpath(path)
        except (OSError, ImportError):
            pass
    return list(places.items())


def _read_small(path: str, limit: int = 256 * 1024) -> str:
    """The text of a small settings file of another app; "" if it is missing, big or not text."""
    try:
        if os.path.getsize(path) > limit:
            return ""
        with open(path, "rb") as f:
            return f.read(limit).decode("utf-8", "replace")
    except OSError:
        return ""


def _lmstudio_model_dirs(home: str) -> list[str]:
    """LM Studio's model folders: ``models`` in each folder it may call home, plus the folder
    its settings name when the owner moved the models (``downloadsFolder`` in settings.json; a
    file without that key is simply no help)."""
    homes: list[str] = []
    pointed = _read_small(os.path.join(home, ".lmstudio-home-pointer"), 4096).strip()
    if pointed and "\x00" not in pointed and os.path.isabs(pointed):
        homes.append(pointed)
    homes += [os.path.join(home, ".lmstudio"), os.path.join(home, ".cache", "lm-studio")]
    out: list[str] = []
    for lm_home in homes:
        text = _read_small(os.path.join(lm_home, "settings.json"))
        if text:
            try:
                moved = json.loads(text).get("downloadsFolder")
            except (ValueError, AttributeError):
                moved = None
            if isinstance(moved, str) and moved.strip() and "\x00" not in moved and os.path.isabs(moved.strip()):
                out.append(moved.strip())
        out.append(os.path.join(lm_home, "models"))
    return out


def _app_model_dirs(home: Optional[str] = None, env: Optional[Any] = None,
                    platform: str = sys.platform) -> list[tuple[str, str]]:
    """Where other local-AI apps keep GGUF files, as (app name, folder), most likely first.
    Folders that don't exist are listed too (the search skips them). See the notes above."""
    env = os.environ if env is None else env
    home = home or _home_dir()
    j = os.path.join
    out: list[tuple[str, str]] = [("LM Studio", d) for d in _lmstudio_model_dirs(home)]
    if platform == "win32":
        roaming = env.get("APPDATA") or j(home, "AppData", "Roaming")
        local = env.get("LOCALAPPDATA") or j(home, "AppData", "Local")
        jan = [j(roaming, "Jan", "data")]
        gpt4all = j(local, "nomic.ai", "GPT4All")
        anything = j(roaming, "anythingllm-desktop", "storage", "models")
    elif platform == "darwin":
        support = j(home, "Library", "Application Support")
        jan = [j(support, "Jan", "data")]
        gpt4all = j(support, "nomic.ai", "GPT4All")
        anything = j(support, "anythingllm-desktop", "storage", "models")
    else:
        data = env.get("XDG_DATA_HOME") or j(home, ".local", "share")
        config = env.get("XDG_CONFIG_HOME") or j(home, ".config")
        jan = [j(data, "Jan", "data"), j(config, "Jan", "data")]
        gpt4all = j(data, "nomic.ai", "GPT4All")
        anything = j(config, "anythingllm-desktop", "storage", "models")
    for data_dir in [*jan, j(home, "jan")]:
        out.append(("Jan", j(data_dir, "llamacpp", "models")))
        out.append(("Jan", j(data_dir, "models")))
    out.append(("GPT4All", gpt4all))
    out.append(("AnythingLLM", anything))
    hubs = [j(home, ".cache", "huggingface", "hub")]
    for var, sub in (("HF_HUB_CACHE", ()), ("HUGGINGFACE_HUB_CACHE", ()), ("HF_HOME", ("hub",)),
                     ("XDG_CACHE_HOME", ("huggingface", "hub"))):
        if env.get(var):
            hubs.append(j(env[var], *sub))
    out += [("Hugging Face downloads", hub) for hub in hubs]
    seen: set[str] = set()
    unique: list[tuple[str, str]] = []
    for label, d in out:
        if _norm(d) not in seen:
            seen.add(_norm(d))
            unique.append((label, d))
    return unique


def _ollama_models_present(home: Optional[str] = None, env: Optional[Any] = None,
                           platform: str = sys.platform) -> bool:
    """True when Ollama (or Msty, which stores models the same way) has models on this PC.
    They are files without the .gguf ending that Architect doesn't offer; see the notes above."""
    env = os.environ if env is None else env
    home = home or _home_dir()
    j = os.path.join
    dirs = [env.get("OLLAMA_MODELS") or "", j(home, ".ollama", "models")]
    if platform == "win32":
        dirs.append(j(env.get("APPDATA") or j(home, "AppData", "Roaming"), "Msty", "models"))
    elif platform == "darwin":
        dirs.append(j(home, "Library", "Application Support", "Msty", "models"))
    else:
        dirs += ["/usr/share/ollama/.ollama/models", j(env.get("XDG_CONFIG_HOME") or j(home, ".config"), "Msty",
                                                        "models")]
    for d in dirs:
        if not d or not os.path.isabs(d) or _is_network_path(d):
            continue
        try:
            with os.scandir(os.path.join(d, "blobs")) as it:
                if next(it, None) is not None:
                    return True
        except OSError:
            continue
    return False


def _collection(name: str) -> bool:
    """Is this a name people give to the folder where they keep their models ("AI", "LLM",
    "Models", "Local AI", "text-generation-webui", "koboldcpp")?"""
    return re.sub(r"[^a-z0-9]+", "", name.lower()) in _COLLECTION_NAMES


def _modelish(name: str) -> bool:
    """Does this folder name suggest models below it (a collection name, or one that mentions
    GGUF, LLM or a local-AI app: "My LLMs", "gemma-GGUF", "koboldcpp-1.9")?"""
    key = re.sub(r"[^a-z0-9]+", "", name.lower())
    return key in _COLLECTION_NAMES or any(part in key for part in _MODELISH_PARTS)


# -- reading folders ---------------------------------------------------------------------------


def _entry_attrs(entry: os.DirEntry) -> int:
    """The Windows attributes of a folder entry (of the entry itself, not of what a link points
    to); 0 on other systems and -1 when they can't be read."""
    if not IS_WINDOWS:
        return 0
    try:
        return _file_attrs(entry.stat(follow_symlinks=False))
    except OSError:
        return -1


def _is_link(entry: os.DirEntry) -> bool:
    """True for a symbolic link and, on Windows, for a junction or a drive mounted in a folder:
    anything that stands for a folder somewhere else. (OneDrive's folders are reparse points too,
    but not links: they are real folders.)"""
    try:
        if entry.is_symlink():
            return True
        if IS_WINDOWS:
            st = entry.stat(follow_symlinks=False)
            if _file_attrs(st) & _FILE_ATTRIBUTE_REPARSE_POINT:
                return bool(int(getattr(st, "st_reparse_tag", 0) or 0) & _REPARSE_NAME_SURROGATE)
    except OSError:
        return True
    return False


def _hidden_or_system(entry: os.DirEntry) -> bool:
    attrs = _entry_attrs(entry)
    return attrs < 0 or bool(attrs & (_FILE_ATTRIBUTE_HIDDEN | _FILE_ATTRIBUTE_SYSTEM))


def _local_gguf(entry: os.DirEntry) -> Optional[_File]:
    """The entry as a model file if it is a .gguf file that is really on this PC (not an
    online-only OneDrive or Dropbox placeholder), else None. Follows a link to a file (the
    Hugging Face cache is made of them) but opens nothing."""
    name = entry.name
    if not name.lower().endswith(".gguf") or name.startswith("."):
        return None
    try:
        if not entry.is_file():
            return None
        st = entry.stat()
    except OSError:
        return None
    attrs = _file_attrs(st)
    if _is_cloud_only(attrs):
        return None
    return _File(entry.path, name, int(st.st_size), float(st.st_mtime), attrs)


def _name_key(name: str) -> Optional[tuple[str, int]]:
    """What model a .gguf file name belongs to, judged by the name alone: None for projector
    and draft files (they come with a model), one key for all parts of a split model."""
    low = name.lower()
    if low.startswith(_DRAFT_PREFIXES) or "mmproj" in low:
        return None
    sm = _SPLIT_RE.match(name)
    return (sm.group("prefix").lower(), int(sm.group("cnt"))) if sm else (low, 0)


def _count_model_names(names: list[str]) -> int:
    """How many models a folder's .gguf file names stand for (see _name_key)."""
    return len({key for key in map(_name_key, names) if key is not None})


def _models_by_name(files: list[_File]) -> list[tuple[str, int]]:
    """(name, bytes) of the models in one folder without opening a file."""
    found: dict[tuple[str, int], tuple[str, int]] = {}
    for f in files:
        key = _name_key(f.name)
        if key is None:
            continue
        name, size = found.get(key, ("", 0))
        found[key] = (name or friendly_name(None, f.name), size + f.size)
    return list(found.values())


@dataclass
class _Start:
    """A place the search starts from."""

    path: str
    label: str = ""  # the app whose folder this is ("LM Studio"), or ""
    broad: bool = False  # a folder that holds much else (Documents, a drive): see _group
    dirs: list[tuple[str, list[_File]]] = field(default_factory=list)  # folders with model files below it


@dataclass
class _Node:
    path: str
    name: str
    level: int
    files: Optional[list[_File]] = None
    children: dict[str, _Node] = field(default_factory=dict)
    deepest: int = 0  # the lowest level with model files at or below this folder


def _group(start: _Start) -> list[tuple[str, list[tuple[str, list[_File]]]]]:
    """Turn the folders with model files below one starting point into the folders worth adding,
    each with the (folder, files) it would bring in.

    An app's folder is offered as it is. Elsewhere the folder to add is the one a person would
    name: a folder with model files right in it; else the folder that holds several folders with
    models ("D:\\AI" for "D:\\AI\\chat" and "D:\\AI\\code"); else, above a single one, the
    nearest folder named like a place for models ("D:\\LLM" for
    "D:\\LLM\\publisher\\repo-GGUF\\x.gguf"; see _collection). A starting point itself (Documents, a whole drive) is
    only offered when model files lie right in it. No folder is offered whose models the scan
    would not reach (MAX_DEPTH levels)."""
    root = _Node(start.path, _basename(start.path.rstrip("\\/")) or start.path, 0)
    for d, files in start.dirs:
        rel = os.path.relpath(d, start.path)
        node = root
        if rel != os.curdir:
            for part in rel.split(os.sep):
                child = node.children.get(part)
                if child is None:
                    child = node.children[part] = _Node(os.path.join(node.path, part), part, node.level + 1)
                node = child
        node.files = files

    def measure(node: _Node) -> int:
        node.deepest = max([node.level if node.files is not None else -1, *map(measure, node.children.values())])
        return node.deepest

    measure(root)

    def reach(node: _Node, other: _Node) -> bool:
        return other.deepest - node.level <= MAX_DEPTH

    def resolve(node: _Node, top: bool) -> list[tuple[_Node, bool]]:
        """The folders to offer at or below ``node`` as (folder, settled); a settled one is not
        replaced by a folder further up that merely has a fitting name."""
        below = [e for name in sorted(node.children, key=str.lower) for e in resolve(node.children[name], False)]
        far = [e for e in below if not reach(node, e[0])]
        if node.files is not None:
            return [(node, top or _collection(node.name)), *far]
        if top and not start.broad:  # an app's folder, as far as the scan reaches into it
            return [(node, True), *far] if len(far) < len(below) else below
        if top or far:
            return below
        if len(below) > 1 or (below and not below[0][1] and _collection(node.name)):
            return [(node, True)]
        return below

    def members(node: _Node, base: int) -> list[tuple[str, list[_File]]]:
        out = [(node.path, node.files)] if node.files is not None else []
        if node.level - base < MAX_DEPTH:
            for name in sorted(node.children, key=str.lower):
                out += members(node.children[name], base)
        return out

    return [(node.path, members(node, node.level)) for node, _settled in resolve(root, True)]


class _Finder:
    """One search for folders with models (see find_model_folders)."""

    def __init__(self, known: list[str], skip_dirs: list[str], cancel: Optional[threading.Event] = None,
                 seconds: float = FIND_SECONDS, *, max_dirs: int = FIND_MAX_DIRS, max_files: int = FIND_MAX_FILES):
        self._known_text = list(known or ())
        self._skip_text = list(skip_dirs or ())
        self.known: set[str] = set()  # model folders Architect reads already (filled in by run())
        self.skip: set[str] = set()  # never offered (llama.cpp's download cache, Architect's own data)
        self.cancel = cancel if cancel is not None else threading.Event()
        self.started = time.monotonic()
        self.seconds = max(0.0, float(seconds))
        # The look-around gets most of the time; reading what was found gets the rest.
        self.walk_until = self.started + self.seconds * 0.75
        self.max_dirs = max_dirs
        self.max_files = max_files
        self.starts: list[_Start] = []
        self.seen: set[str] = set()
        self.opened = 0  # folders opened
        self.n_files = 0
        self.reads = 0
        self.complete = True  # False once anything was left out for lack of time or room
        self.stopped = False
        self.ollama = False
        self._lock = threading.Lock()

    # -- looking around --

    @staticmethod
    def _norms(paths: list[Any]) -> set[str]:
        """Folders from settings as the search compares them: as written and, for a folder on a
        fixed drive, also where it really is (it may be a link). Blocking."""
        out: set[str] = set()
        for p in paths:
            p = os.path.expanduser(clean_folder(p))
            if not p or "\x00" in p or not os.path.isabs(p):
                continue
            out.add(_norm(p))
            if _path_kind(p) == DRIVE_FIXED:
                try:
                    out.add(_norm(os.path.realpath(p)))
                except (OSError, ValueError):
                    pass
        return out

    def _out_of_time(self) -> bool:
        if self.stopped:
            return True
        if self.cancel.is_set() or time.monotonic() >= self.walk_until or self.opened >= self.max_dirs \
                or self.n_files >= self.max_files:
            self.stopped = True
            self.complete = False
        return self.stopped

    def _start_dir(self, path: str) -> str:
        """The real folder to start from, or "" for one the search leaves alone: a path that isn't
        full, a folder on another computer or on a drive that can be unplugged, one that doesn't
        exist. A starting point may be a link (owners move LM Studio's models to another drive
        and leave a link behind): the folder it leads to is what gets offered."""
        if not isinstance(path, str) or not path or "\x00" in path or not os.path.isabs(path):
            return ""
        if _path_kind(path) != DRIVE_FIXED:
            return ""
        try:
            real = os.path.realpath(path)
            if _path_kind(real) != DRIVE_FIXED or not os.path.isdir(real):
                return ""
        except (OSError, ValueError):
            return ""
        return real

    def _covered(self, nd: str) -> bool:
        """Is this folder read by the scan already (in or below a model folder, within its reach)?"""
        for k in self.known:
            if nd == k:
                return True
            if _is_within(nd, k) and nd[len(k.rstrip("\\/")):].count(os.sep) <= MAX_DEPTH:
                return True
        return False

    def _skip_dir(self, entry: os.DirEntry, top_names: frozenset[str]) -> bool:
        name = entry.name
        low = name.lower()
        if name.startswith((".", "$")) or low in _FIND_SKIP_NAMES or low in top_names:
            return True
        return _is_link(entry) or _hidden_or_system(entry)

    def walk(self, path: str, depth: int, *, label: str = "", broad: bool = False,
             top_skip: frozenset[str] = frozenset()) -> None:
        """Note the folders with model files in ``path`` and up to ``depth`` levels below it
        (deeper below folders named like a place for models). Links are not followed, and
        hidden, system and program folders are not opened."""
        if self._out_of_time():
            return
        root = self._start_dir(path)
        if not root or _norm(root) in self.seen:
            return
        start = _Start(root, label, broad)
        self.starts.append(start)
        budget = self.opened + FIND_ROOT_DIRS
        stack: list[tuple[str, int, int]] = [(root, depth, 0)]
        while stack:
            d, left, level = stack.pop()
            nd = _norm(d)
            if nd in self.seen or nd in self.known or any(_is_within(nd, s) for s in self.skip):
                continue
            if self._out_of_time():
                return
            if self.opened >= budget:
                self.complete = False
                return
            self.seen.add(nd)
            self.opened += 1
            try:
                with os.scandir(d) as it:
                    entries = []
                    for entry in it:
                        entries.append(entry)
                        if len(entries) >= FIND_MAX_ENTRIES:
                            self.complete = False
                            break
            except OSError:
                continue  # can't be opened (protected, gone meanwhile): nothing to offer there
            entries.sort(key=lambda e: e.name.lower())
            files: list[_File] = []
            subdirs: list[tuple[str, int]] = []
            for entry in entries:
                if entry.name.lower().endswith(".gguf"):
                    f = _local_gguf(entry)
                    if f is not None:
                        files.append(f)
                    continue
                named = _modelish(entry.name)
                if (left <= 0 and not named) or level + 1 > FIND_MAX_LEVEL:
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if self._skip_dir(entry, top_skip if level == 0 else frozenset()):
                    continue
                subdirs.append((entry.path, max(left - 1, FIND_NAMED_DEPTH) if named else left - 1))
            if files and not self._covered(nd):
                with self._lock:
                    start.dirs.append((d, files))
                self.n_files += len(files)
            stack.extend((p, child_left, level + 1) for p, child_left in reversed(subdirs))

    def run(self) -> None:
        self.known = self._norms(self._known_text)
        self.skip = self._norms(self._skip_text)
        home = _home_dir()
        for label, d in _app_model_dirs():
            self.walk(d, MAX_DEPTH, label=label)
        for _label, d in _user_places():
            self.walk(d, FIND_USER_DEPTH, broad=True)
        self.walk(home, FIND_HOME_DEPTH, broad=True, top_skip=_HOME_SKIP_NAMES)
        for root, kind in _drives():
            if kind == DRIVE_FIXED:
                self.walk(root, FIND_DRIVE_DEPTH, broad=True, top_skip=_DRIVE_SKIP_NAMES)
        if not self.cancel.is_set():
            try:
                self.ollama = _ollama_models_present()
            except Exception:  # noqa: BLE001 - only a hint for the page
                log.debug("model search: could not check for Ollama's models", exc_info=True)

    # -- what was found --

    def _models(self, dirs: list[tuple[str, list[_File]]], read: bool) -> list[tuple[str, int]]:
        """(name, bytes) of the models in these folders, counted as the scan lists them: a split
        model once, projector, draft and adapter files not at all, and only models llama.cpp can
        load. Without ``read`` (or out of time) they are judged by their file names."""
        out: list[tuple[str, int]] = []
        for _d, files in dirs:
            in_time = time.monotonic() < self.started + self.seconds and not self.cancel.is_set()
            if not (read and in_time and self.reads + len(files) <= FIND_MAX_READS):
                out += _models_by_name([f for f in files if not path_problem(f.path)])
                continue
            self.reads += len(files)
            for cand in _candidates_in_dir(files):
                try:
                    m = _to_model(cand)
                except Exception:  # noqa: BLE001 - one odd file must not break the search
                    log.exception("model search: could not describe %s", cand.first.path)
                    continue
                if m.usable:
                    out.append((m.name, m.size_bytes))
        return out

    def result(self, *, read: bool = True) -> dict[str, Any]:
        """The folders worth adding, apps' folders first, then those with the most models."""
        with self._lock:
            starts = [_Start(s.path, s.label, s.broad, list(s.dirs)) for s in self.starts]
        folders: list[dict[str, Any]] = []
        for order, start in enumerate(starts):
            if not start.dirs:
                continue
            for path, dirs in _group(start):
                models = sorted(self._models(dirs, read), key=lambda m: m[0].lower())
                if not models:
                    continue
                folders.append({
                    "path": path, "name": start.label or _basename(path.rstrip("\\/")) or path,
                    "app": start.label, "models": len(models), "sizeBytes": sum(size for _n, size in models),
                    "names": [name for name, _s in models[:FIND_NAMES]],
                    "_order": (0, order, 0) if start.label else (1, -len(models), order),
                })
        folders.sort(key=lambda f: (f["_order"], f["path"].lower()))
        if len(folders) > FIND_MAX_FOLDERS:
            folders = folders[:FIND_MAX_FOLDERS]
            self.complete = False
        for f in folders:
            del f["_order"]
        return {"folders": folders, "complete": self.complete and not self.cancel.is_set(),
                "ollama": self.ollama}

    def search(self) -> dict[str, Any]:
        self.run()
        out = self.result()
        log.info("model search: %d folder(s) with models, %d folders opened in %.1f s%s", len(out["folders"]),
                 self.opened, time.monotonic() - self.started, "" if out["complete"] else " (not everything)")
        return out


def find_model_folders_sync(known: list[str], skip_dirs: list[str], *, cancel: Optional[threading.Event] = None,
                            seconds: float = FIND_SECONDS) -> dict[str, Any]:
    """Blocking version of ``find_model_folders()``."""
    return _Finder(known, skip_dirs, cancel, seconds).search()


async def find_model_folders(known: list[str], skip_dirs: list[str], *,
                             cancel: Optional[threading.Event] = None,
                             seconds: float = FIND_SECONDS) -> dict[str, Any]:
    """Look for folders with GGUF models that Architect doesn't read yet.

    ``known``: the model folders from Settings (what the scan reaches from them is left out).
    ``skip_dirs``: folders never offered, with everything in them (llama.cpp's download cache,
    whose models the router lists itself, and Architect's own data folder). ``cancel``: set it to
    end the search early.

    Looks, in this order, in the folders of other local-AI apps, in Desktop, Documents and
    Downloads, in the user's own folder and in the top levels of every fixed drive (not network
    or removable drives). Bounded in time (``seconds``), in folders opened and in files noted;
    never follows links or junctions; skips hidden, system and program folders, the recycle bin
    and online-only cloud files.

    Returns ``{"folders": [{"path", "name", "app", "models", "sizeBytes", "names"}], "complete",
    "ollama"}``: at most FIND_MAX_FOLDERS folders, apps' folders first; ``complete`` is False when
    time or room ran out before everything was looked at; ``ollama`` is True when Ollama-style
    models (which Architect can't use) are on this PC. Never raises for what it finds on disk."""
    finder = _Finder(known, skip_dirs, cancel, seconds)
    try:
        return await _on_own_thread(finder.search, timeout=finder.seconds + FIND_GRACE_SECONDS)
    except asyncio.TimeoutError:
        # The system is not answering (a disk that sleeps): give what was found so far, judged
        # by file names, and let the thread end by itself.
        finder.cancel.set()
        log.warning("model search: stopped waiting after %.0f s", finder.seconds + FIND_GRACE_SECONDS)
        out = finder.result(read=False)
        out["complete"] = False
        return out
    except asyncio.CancelledError:
        finder.cancel.set()
        raise


# -- the folder dialog ---------------------------------------------------------------------------


def browse_path(text: object) -> str:
    """A folder path a page sent, checked and tidied; "" stands for the list of drives and
    places. Raises UserError (400) for anything that isn't the full path of a folder on this
    PC's own drives or of a shared folder: relative paths, control characters, Windows device
    paths (``\\\\?\\``, ``\\\\.\\``) and file streams (``name:stream``). Only text is looked at."""
    if not isinstance(text, str):
        raise UserError(MSG_FOLDER_PATH)
    path = clean_folder(text)
    if not path:
        return ""
    if len(path) > MAX_PATH_TEXT or any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise UserError(MSG_FOLDER_PATH)
    if path == "~" or path.startswith(("~/", "~\\")):
        path = os.path.expanduser(path)
    if IS_WINDOWS:
        path = path.replace("/", "\\")
        if path.startswith("\\\\"):
            if path.startswith(("\\\\?\\", "\\\\.\\")) or ":" in path or not path.strip("\\"):
                raise UserError(MSG_FOLDER_PATH)
            return "\\\\" + ntpath.normpath(path).lstrip("\\")
        if re.fullmatch(r"[A-Za-z]:", path):
            path += "\\"
        if not re.match(r"[A-Za-z]:\\", path) or ":" in path[2:]:
            raise UserError(MSG_FOLDER_PATH)
        return ntpath.normpath(path)
    if not path.startswith("/"):
        raise UserError(MSG_FOLDER_PATH)
    return os.path.normpath("/" + path.lstrip("/"))


def _open_problem(e: OSError) -> str:
    if getattr(e, "winerror", None) in _WINERR_AWAY:
        return MSG_FOLDER_AWAY
    if isinstance(e, FileNotFoundError):
        return MSG_FOLDER_GONE
    if isinstance(e, NotADirectoryError):
        return MSG_FOLDER_IS_FILE
    if isinstance(e, PermissionError):
        return MSG_FOLDER_DENIED
    return MSG_FOLDER_AWAY


def _listing(path: str, **more: Any) -> dict[str, Any]:
    parent = os.path.dirname(path)
    out: dict[str, Any] = {
        "path": path, "name": _basename(path.rstrip("\\/")) or path,
        "parent": "" if not path or parent == path or _is_network_path(path) else parent,
        "folders": [], "models": 0, "truncated": False, "usable": False, "error": "",
    }
    out.update(more)
    return out


def _peek_models(path: str, until: float) -> int:
    """How many models lie in a folder and the levels below it that the scan would read, judged
    by file names. A quick look: at most LIST_PEEK_DIRS folders, and it stops at ``until``."""
    count = 0
    opened = 0
    stack = [(path, 0)]
    while stack and opened < LIST_PEEK_DIRS and time.monotonic() < until:
        d, level = stack.pop()
        opened += 1
        names: list[str] = []
        try:
            with os.scandir(d) as it:
                for n, entry in enumerate(it):
                    if n >= FIND_MAX_ENTRIES:
                        break
                    if entry.name.lower().endswith(".gguf"):
                        if _local_gguf(entry) is not None:
                            names.append(entry.name)
                        continue
                    if level >= LIST_PEEK_DEPTH or entry.name.startswith((".", "$")) \
                            or entry.name.lower() in _FIND_SKIP_NAMES:
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False) and not _is_link(entry) \
                                and not _hidden_or_system(entry):
                            stack.append((entry.path, level + 1))
                    except OSError:
                        continue
        except OSError:
            continue
        count += _count_model_names(names)
    return count


def _list_places() -> dict[str, Any]:
    """The top of the folder dialog: the user's folders and this PC's drives."""
    folders: list[dict[str, Any]] = []
    seen: set[str] = set()
    for label, path in [*_user_places(), ("Your user folder", _home_dir())]:
        if not path or not os.path.isabs(path) or _is_network_path(path) or _norm(path) in seen:
            continue
        seen.add(_norm(path))
        if os.path.isdir(path):
            folders.append({"name": label, "path": path, "kind": "place"})
    drives = _drives()
    if not IS_WINDOWS:
        drives = [(os.sep, DRIVE_FIXED)]
    for root, kind in drives:
        letter = root.rstrip("\\/")
        name = {DRIVE_REMOVABLE: f"Removable drive ({letter})", DRIVE_NETWORK: f"Network drive ({letter})"}.get(
            kind, f"Local disk ({letter})") if letter else "This computer"
        folders.append({"name": name, "path": root, "kind": "drive"})
    return {"path": "", "name": "This PC", "parent": None, "folders": folders, "models": 0, "truncated": False,
            "usable": False, "error": ""}


def list_folder_sync(path: str, *, seconds: float = LIST_SECONDS) -> dict[str, Any]:
    """Blocking version of ``list_folder()``; ``path`` has been through ``browse_path()``."""
    if not path:
        return _list_places()
    if _is_network_path(path):
        return _listing(path, usable=True, error=MSG_FOLDER_NETWORK)
    started = time.monotonic()
    try:
        with os.scandir(path) as it:
            entries = []
            for entry in it:
                entries.append(entry)
                if len(entries) >= FIND_MAX_ENTRIES:
                    break
    except OSError as e:
        return _listing(path, error=_open_problem(e))
    entries.sort(key=lambda e: e.name.casefold())
    names: list[str] = []
    subs: list[os.DirEntry] = []
    for entry in entries:
        if entry.name.lower().endswith(".gguf"):
            if _local_gguf(entry) is not None:
                names.append(entry.name)
            continue
        if entry.name.startswith((".", "$")):
            continue
        try:
            if not entry.is_dir() or _hidden_or_system(entry):
                continue
        except OSError:
            continue
        subs.append(entry)
    total = _count_model_names(names)
    peek_until = min(started + seconds, time.monotonic() + LIST_PEEK_SECONDS)
    folders: list[dict[str, Any]] = []
    for entry in subs[:LIST_MAX_FOLDERS]:
        item: dict[str, Any] = {"name": entry.name, "path": entry.path}
        if time.monotonic() < peek_until and not _is_link(entry):
            item["models"] = _peek_models(entry.path, peek_until)
            total += item["models"]
        folders.append(item)
    return _listing(path, folders=folders, models=total, truncated=len(subs) > LIST_MAX_FOLDERS, usable=True)


async def list_folder(path: object) -> dict[str, Any]:
    """The sub-folders of a folder, for the folder dialog. ``path`` is what the page sent
    (checked by ``browse_path()``: UserError 400 for anything but a full path); "" lists the
    user's folders and this PC's drives.

    Returns ``{"path", "name", "parent", "folders": [{"name", "path", "models"?, "kind"?}],
    "models", "truncated", "usable", "error"}``. Names only: no file is listed or opened.
    ``models`` counts the models in a folder and the levels below it that the scan would read,
    by file name (left out when there was no time to look); hidden and system folders are not
    listed. ``parent`` is "" for a drive (the list of places is above it) and None for that
    list. A folder that can't be opened (gone, protected, a drive that doesn't answer within
    LIST_SECONDS) comes back with ``error`` in plain English instead of raising; ``usable`` says
    whether it can be added as a model folder all the same. Folders on other computers
    (``\\\\computer\\share``) are never opened here."""
    checked = browse_path(path)
    try:
        return await _on_own_thread(list_folder_sync, checked, timeout=LIST_SECONDS + 1.0)
    except asyncio.TimeoutError:
        log.info("folder listing: no answer within %.0f s", LIST_SECONDS + 1.0)
        return _listing(checked, error=MSG_FOLDER_SLOW)


# ---------------------------------------------------------------------------
# Fit and context
# ---------------------------------------------------------------------------

FIT_TEXT = {
    "gpu": "Runs great on your GPU",
    "partial": "Runs, partly on CPU (slower)",
    "partial-moe": "Runs, partly on CPU (still quick)",
    "cpu": "Runs on your CPU",
    "cpu-slow": "Runs on your CPU, but slowly",
    "cpu-moe": "Runs on your CPU, fairly quick",
    "too-big": "Too big for this PC",
    # With machines that lend their memory (architect.cluster):
    "pool": "Runs across your machines",
    "pool-partial": "Runs across your machines, partly on the CPU (slower)",
    "too-big-pool": "Too big even for all your machines together",
}
_CPU_QUICK_LIMIT = 5 * GiB  # dense models up to this size are still pleasant on a CPU


def _num(v: Any) -> int:
    """A positive whole number from JSON-ish input; 0 for anything else."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v <= 0:  # v != v: NaN
        return 0
    return int(min(v, 1 << 62))


def _best_gpu_vram(hw: Hardware) -> int:
    """The memory of the best graphics card; on a Mac with Apple silicon, the share of the unified
    memory its GPU can use (hardware.detect reports it as the GPU's memory)."""
    gpus = hw.get("gpus")
    if not isinstance(gpus, list):
        return 0
    best = 0
    for g in gpus:
        if isinstance(g, dict) and (not g.get("integrated") or g.get("vendor") == "apple"):
            best = max(best, _num(g.get("vramBytes")))
    return best


def _is_mac(hw: Hardware) -> bool:
    gpus = hw.get("gpus") if isinstance(hw, dict) else None
    return isinstance(gpus, list) and any(isinstance(g, dict) and g.get("vendor") == "apple" for g in gpus)


def needed_bytes(size_bytes: int) -> int:
    """Memory a model needs to run: about its size x 1.15 + 1 GiB (context and buffers)."""
    return int(size_bytes * 1.15) + GiB


def fit_verdict(size_bytes: int, moe: bool, hw: Hardware, lent_bytes: int = 0) -> tuple[str, str]:
    """Will a model of ``size_bytes`` run well on this machine (with the memory the user's other
    machines lend it, ``lent_bytes``)?

    Returns (fit, text): "gpu" if the best graphics card's memory holds it (on a Mac: the GPU's
    share of the unified memory); "pool" if this machine's GPU (or 70% of its RAM without one)
    plus the lent memory does, "pool-partial" if that plus 70% of RAM does; "partial" if GPU
    memory + 70% of RAM does (MoE models get a friendlier text because their experts run fine
    on the CPU); "cpu" when there is no usable GPU but RAM is enough; "too-big" otherwise;
    "unknown" (empty text) when the size or the hardware is unknown."""
    if not _num(size_bytes) or not isinstance(hw, dict) or not hw:
        return "unknown", ""
    need = needed_bytes(size_bytes)
    vram = _best_gpu_vram(hw)
    ram = _num(hw.get("ramBytes"))
    lent = _num(lent_bytes)
    mac = _is_mac(hw)
    if vram and vram >= need:
        return "gpu", FIT_TEXT["gpu"]
    if not ram and not lent:
        return "unknown", ""
    # On a Mac the CPU uses the same memory as the GPU: only what the GPU's share leaves over.
    spill = max(0.0, 0.85 * ram - vram) if mac else 0.7 * ram
    if lent:
        own = vram if vram else 0.7 * ram
        if own + lent >= need:
            return "pool", FIT_TEXT["pool"]
        if vram and vram + lent + spill >= need:
            return "pool-partial", FIT_TEXT["pool-partial"]
    too_big = FIT_TEXT["too-big-pool"] if lent else FIT_TEXT["too-big"].replace("PC", "Mac" if mac else "PC")
    if not ram:
        return "too-big", too_big
    if vram:
        if vram + spill >= need:
            return "partial", FIT_TEXT["partial-moe" if moe else "partial"]
        return "too-big", too_big
    if 0.7 * ram >= need:
        if moe:
            return "cpu", FIT_TEXT["cpu-moe"]
        return "cpu", FIT_TEXT["cpu" if size_bytes <= _CPU_QUICK_LIMIT else "cpu-slow"]
    return "too-big", too_big


_BIG_RAM = 28 * GiB  # PCs sold as "32 GB" report a little less (reserved / shared graphics memory)


def auto_context(context_max: int, hw: Hardware) -> int:
    """Context size for "Auto" when llama.cpp runs on the CPU: 8192 tokens, or
    16384 with 32 GB of RAM or more; never above the model's maximum
    (``context_max`` 0 = unknown). With a GPU, llama.cpp's --fit picks the
    context instead, so this value is only used for CPU runs."""
    ram = _num(hw.get("ramBytes")) if isinstance(hw, dict) else 0
    ctx = 16384 if ram >= _BIG_RAM else 8192
    cmax = _num(context_max)
    return min(ctx, cmax) if cmax else ctx


# ---------------------------------------------------------------------------
# Catalog (see docs/dev/research/models-windows.md; checked 2026-12-04)
# ---------------------------------------------------------------------------
# Ids use a single-token tag (":Q4_K_M", never ":UD-Q4_K_M"): llama-server lists
# cached downloads as "<repo>:<last token of the file name>", so these ids stay
# the same before and after the download. ":Q4_K_M" also selects Unsloth's
# "UD-Q4_K_M" file in repos that only have that one. Sizes = model file + the
# image projector that is downloaded with it.

CATALOG: list[CatalogEntry] = [
    {
        "id": "unsloth/gemma-4-12b-it-GGUF:Q4_K_M",
        "name": "Gemma 4 12B",
        "description": "Fast everyday model from Google, great for chat and writing. Can look at pictures.",
        "sizeBytes": 7_121_861_440 + 175_115_840,
        "params": "12B",
        "tags": ["fast", "vision"],
        "defaults": {"temperature": 1.0, "topP": 0.95, "topK": 64},
    },
    {
        "id": "unsloth/Qwen3.8-27B-GGUF:Q4_K_M",
        "name": "Qwen 3.8 27B",
        "description": "Smart and thorough. Best for hard questions, coding and long documents. "
                       "Can look at pictures. Quick only with a 24 GB graphics card.",
        "sizeBytes": 16_564_259_744 + 931_146_432,
        "params": "27B",
        "tags": ["smart", "coding", "vision"],
        "defaults": {"temperature": 1.0, "topP": 0.95, "topK": 20, "minP": 0.0, "presencePenalty": 0.0},
    },
    {
        "id": "unsloth/Qwen3.6-35B-A3B-GGUF:Q4_K_M",
        "name": "Qwen 3.6 35B-A3B",
        "description": "Very capable and still quick: it uses only a small part of itself for each word, "
                       "so it runs well even when it doesn't fit on the graphics card. Can look at pictures.",
        "sizeBytes": 22_100_000_000 + 903_000_000,
        "params": "35B-A3B",
        "tags": ["smart", "coding", "vision", "moe"],
        "defaults": {"temperature": 1.0, "topP": 0.95, "topK": 20, "minP": 0.0, "presencePenalty": 1.5},
    },
    {
        "id": "unsloth/gemma-4-E4B-it-GGUF:Q4_K_M",
        "name": "Gemma 4 E4B",
        "description": "Small, quick model from Google for laptops and older PCs. "
                       "Good for chat and writing. Can look at pictures.",
        "sizeBytes": 4_977_171_584 + 990_372_672,
        "params": "E4B",
        "tags": ["small", "fast", "vision"],
        "defaults": {"temperature": 1.0, "topP": 0.95, "topK": 64},
    },
    {
        "id": "unsloth/Qwen3.5-4B-GGUF:Q4_K_M",
        "name": "Qwen 3.5 4B",
        "description": "The smallest pick: quick answers on almost any PC, even without a graphics card. "
                       "Can look at pictures.",
        "sizeBytes": 2_740_937_888 + 672_423_616,
        "params": "4B",
        "tags": ["small", "fast", "vision"],
        "defaults": {"temperature": 0.7, "topP": 0.8, "topK": 20, "minP": 0.0, "presencePenalty": 1.5},
    },
    # Large models (Architect 0.2): for a Mac with a lot of memory, or several machines together
    # (Settings → Machines). Sizes from the Hugging Face file lists, checked 2026-12-09.
    {
        "id": "unsloth/gpt-oss-120b-GGUF:F16",
        "name": "GPT-OSS 120B",
        "description": "OpenAI's large open model: strong at reasoning and coding, and quick for its size. "
                       "Needs about 65 GB: a big Mac, or your machines together.",
        "sizeBytes": 65_400_000_000,
        "params": "120B-A5B",
        "tags": ["smart", "coding", "moe", "large"],
        "defaults": {"temperature": 1.0, "topP": 1.0, "topK": 0},
    },
    {
        "id": "unsloth/Qwen3.5-122B-A10B-GGUF:Q4_K_M",
        "name": "Qwen 3.5 122B-A10B",
        "description": "Excellent at hard questions, coding and long documents, and can look at pictures. "
                       "About 77 GB: needs several machines together (Settings → Machines).",
        "sizeBytes": 76_500_000_000 + 909_000_000,
        "params": "122B-A10B",
        "tags": ["smart", "coding", "vision", "moe", "large"],
        "defaults": {"temperature": 1.0, "topP": 0.95, "topK": 20, "minP": 0.0, "presencePenalty": 1.5},
    },
    {
        "id": "unsloth/Qwen3.5-397B-A17B-GGUF:Q4_K_M",
        "name": "Qwen 3.5 397B-A17B",
        "description": "One of the strongest open models. About 245 GB: for several machines with a lot of "
                       "memory together.",
        "sizeBytes": 244_000_000_000,
        "params": "397B-A17B",
        "tags": ["smart", "coding", "moe", "large"],
        "defaults": {"temperature": 1.0, "topP": 0.95, "topK": 20, "minP": 0.0, "presencePenalty": 1.5},
    },
]

# Local file names (without .gguf) of the catalog downloads, so a copy the
# user already keeps in a model folder counts as installed.
_CATALOG_FILES: dict[str, str] = {
    "unsloth/gemma-4-12b-it-GGUF:Q4_K_M": "gemma-4-12b-it-Q4_K_M",
    "unsloth/Qwen3.8-27B-GGUF:Q4_K_M": "Qwen3.8-27B-UD-Q4_K_M",
    "unsloth/Qwen3.6-35B-A3B-GGUF:Q4_K_M": "Qwen3.6-35B-A3B-UD-Q4_K_M",
    "unsloth/gemma-4-E4B-it-GGUF:Q4_K_M": "gemma-4-E4B-it-Q4_K_M",
    "unsloth/Qwen3.5-4B-GGUF:Q4_K_M": "Qwen3.5-4B-Q4_K_M",
    "unsloth/gpt-oss-120b-GGUF:F16": "gpt-oss-120b-F16",
    "unsloth/Qwen3.5-122B-A10B-GGUF:Q4_K_M": "Qwen3.5-122B-A10B-Q4_K_M",
    "unsloth/Qwen3.5-397B-A17B-GGUF:Q4_K_M": "Qwen3.5-397B-A17B-Q4_K_M",
}


def _router_key(model_id: str) -> Optional[tuple[str, str]]:
    """("user/repo" lower-cased, tag as llama-server lists it) for "user/repo:TAG".
    The router names cached files by the last "-"/"."-separated token, so
    "UD-Q4_K_XL" and "Q4_K_XL" are the same download."""
    repo, sep, tag = model_id.rpartition(":")
    if not sep or "/" not in repo or not tag:
        return None
    return repo.strip().lower(), re.split(r"[-.]", tag.strip())[-1].upper()


def catalog_entry(model_id: str) -> Optional[CatalogEntry]:
    """The CATALOG entry for a downloaded model id (same repo and quant), or None."""
    key = _router_key(model_id) if isinstance(model_id, str) else None
    if key is None:
        return None
    for entry in CATALOG:
        if _router_key(entry["id"]) == key:
            return entry
    return None


def catalog_defaults(model_id: str) -> dict[str, Any]:
    """The recommended settings (temperature, topK, ...) of a catalog model; {} for others."""
    entry = catalog_entry(model_id)
    return dict(entry.get("defaults") or {}) if entry else {}


def _is_installed(entry_id: str, installed: set[str]) -> bool:
    key = _router_key(entry_id)
    local = _slug(_CATALOG_FILES.get(entry_id, "")).lower() if entry_id in _CATALOG_FILES else ""
    for mid in installed:
        if not isinstance(mid, str) or not mid:
            continue
        if ":" in mid:
            if key is not None and _router_key(mid) == key:
                return True
        elif local and mid.lower() == local:
            return True
    return False


def catalog_for(hw: Hardware, installed_ids: set[str], lent_bytes: int = 0) -> list[CatalogEntry]:
    """The catalog (curated order) with ``fit``/``fitText`` for this machine (with the memory
    its paired machines lend it, ``lent_bytes``) and
    ``installed`` set when a model with the same repo and quant is already
    downloaded (router id) or the same file is in a model folder (folder id).
    Returns copies; ``CATALOG`` itself is never changed."""
    installed = {m for m in (installed_ids or ()) if isinstance(m, str)}
    hw = hw if isinstance(hw, dict) else {}
    out: list[CatalogEntry] = []
    for entry in CATALOG:
        e: CatalogEntry = copy.deepcopy(entry)
        fit, text = fit_verdict(e.get("sizeBytes", 0), "moe" in e.get("tags", []), hw, lent_bytes)
        e["fit"] = fit  # type: ignore[typeddict-item]
        e["fitText"] = text
        e["installed"] = _is_installed(e["id"], installed)
        out.append(e)
    return out
