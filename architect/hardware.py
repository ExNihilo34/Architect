"""Detect the PC's processor, memory and graphics cards, and suggest the
llama.cpp build that suits them.

Everything here is best effort: ``detect()`` never raises, and returns
whatever it could find (missing pieces keep their empty defaults).

Where the information comes from:

* Windows: RAM from ``GlobalMemoryStatusEx``; the CPU name from the registry;
  graphics cards from the display adapter class key in the registry (all
  vendors); exact NVIDIA details (VRAM, free VRAM, driver, compute capability,
  highest CUDA version the driver supports) from ``nvidia-smi``.
* Linux: ``/proc/meminfo``, ``/proc/cpuinfo``, ``/sys/class/drm`` and
  ``nvidia-smi`` when present.
* macOS: ``sysctl``.

The Windows-only code lives in small ``_win_*`` functions that import
``ctypes`` / ``winreg`` lazily, so this module imports cleanly everywhere.
The parsing is done by pure functions that the tests exercise on any OS.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import logging
import os
import platform
import re
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional, TypeVar

from architect import procutil
from architect.config import read_json, write_json_atomic
from architect.schema import GPU, Hardware

log = logging.getLogger(__name__)

MiB = 1024 ** 2
GiB = 1024 ** 3

NVIDIA_SMI_TIMEOUT = 5.0
_SMI_QUERY = "name,memory.total,memory.free,driver_version,compute_cap"
_SMI_QUERY_OLD = "name,memory.total,memory.free,driver_version"  # drivers without compute_cap (< R510)

# Windows registry locations (HKEY_LOCAL_MACHINE).
DISPLAY_CLASS_GUID = "{4d36e968-e325-11ce-bfc1-08002be10318}"
DISPLAY_CLASS_KEY = "SYSTEM\\CurrentControlSet\\Control\\Class\\" + DISPLAY_CLASS_GUID
PCI_ENUM_KEY = "SYSTEM\\CurrentControlSet\\Enum\\PCI"
CPU_KEY = "HARDWARE\\DESCRIPTION\\System\\CentralProcessor\\0"
_CLASS_VALUES = (
    "DriverDesc",
    "DriverVersion",
    "MatchingDeviceId",
    "HardwareInformation.qwMemorySize",
    "HardwareInformation.MemorySize",
    "HardwareInformation.AdapterString",
)

# Display adapters that are not real GPUs (remote desktop, streaming, VMs, USB docks).
_VIRTUAL_MARKERS = (
    "microsoft basic display", "microsoft basic render", "microsoft remote display",
    "microsoft hyper-v", "remote desktop", "parsec", "virtual display", "virtual monitor",
    "virtual adapter", "vmware", "virtualbox", "displaylink", "spacedesk", "citrix",
    "iddsample", "idd sample", "luminon", "splashtop", "teamviewer", "anydesk",
    "meta virtual", "oculus virtual", "usbmmidd",
)

_PCI_VENDORS = {"10de": "nvidia", "1002": "amd", "8086": "intel", "106b": "apple"}
_VENDOR_LABELS = {"nvidia": "NVIDIA", "amd": "AMD", "intel": "Intel", "apple": "Apple", "other": ""}

# AMD integrated graphics: "AMD Radeon(TM) Graphics", "Radeon 780M Graphics",
# "Radeon 8060S", "Radeon Vega 8 Graphics", "Radeon RX Vega 11 Graphics", "Radeon R7 Graphics".
_AMD_IGPU_RE = re.compile(
    r"radeon(?:\(tm\)|™)?\s+(?:graphics|vega\s*\d+|\d{3,4}[ms]\b)"
    r"|vega\s*\d+\s+graphics"
    r"|radeon(?:\(tm\)|™)?\s+r\d\s+graphics")

# Highest CUDA version each NVIDIA driver supports (Windows driver numbers, which
# are slightly higher than the Linux ones for the same CUDA release, so this
# errs on the safe side). Only used when nvidia-smi's header doesn't say.
_DRIVER_CUDA: tuple[tuple[tuple[int, int], str], ...] = (
    ((615, 0), "13.4"), ((610, 0), "13.3"), ((595, 0), "13.2"), ((590, 0), "13.1"),
    ((580, 0), "13.0"), ((576, 2), "12.9"), ((571, 96), "12.8"), ((560, 76), "12.6"),
    ((555, 85), "12.5"), ((551, 61), "12.4"), ((545, 84), "12.3"), ((536, 25), "12.2"),
    ((531, 14), "12.1"), ((527, 41), "12.0"), ((522, 6), "11.8"),
)

_T = TypeVar("_T")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def detect() -> Hardware:
    """Detect CPU, RAM and GPUs. Never raises; partial information is fine.

    Slow work (registry, files, helper programs) runs off the event loop;
    nvidia-smi gets at most ``NVIDIA_SMI_TIMEOUT`` seconds per call.
    """
    hw: Hardware = {
        "os": sys.platform, "cpu": "", "cores": 0, "threads": 0, "ramBytes": 0,
        "ramFreeBytes": 0, "gpus": [], "recommendedBackend": "cpu", "detectedAt": _now_iso(),
    }
    base: dict[str, Any] = {}
    smi_gpus: list[GPU] = []
    cuda = ""
    smi_ok = False
    results = await asyncio.gather(asyncio.to_thread(_system_info), _query_nvidia_smi(),
                                   return_exceptions=True)
    for r in results:
        if isinstance(r, asyncio.CancelledError):
            raise r
    sys_result, smi_result = results
    if isinstance(sys_result, BaseException):
        log.warning("system information could not be read: %r", sys_result)
    else:
        base = sys_result
    if isinstance(smi_result, BaseException):
        log.warning("nvidia-smi could not be used: %r", smi_result)
    else:
        smi_gpus, cuda, smi_ok = smi_result
    try:
        for key in ("cpu", "cores", "threads", "ramBytes", "ramFreeBytes"):
            if base.get(key):
                hw[key] = base[key]  # type: ignore[literal-required]
        hw["gpus"] = merge_gpus(base.get("gpus") or [], smi_gpus, cuda, smi_ok)
        hw["recommendedBackend"] = recommend_backend(hw)
    except Exception:  # noqa: BLE001 - detect() must never fail
        log.exception("hardware detection: could not combine the results")
    return hw


def recommend_backend(hw: Hardware) -> str:
    """The llama.cpp build to install by default.

    "cuda" for NVIDIA cards (compute capability 5.0+ or unknown), "vulkan" for
    AMD graphics, Intel Arc / discrete Intel and NVIDIA cards too old for CUDA,
    otherwise "cpu". A plain Intel integrated GPU (UHD / Iris Xe) gets "cpu": it
    shares the same memory and is rarely faster than the processor. On macOS the
    standard build (offered as "cpu") already uses Metal.
    """
    if (hw.get("os") or sys.platform) == "darwin":
        return "cpu"
    gpus = _gpu_list(hw)
    if any(_cuda_capable(g) for g in gpus):
        return "cuda"
    if any(_vulkan_worthy(g) for g in gpus):
        return "vulkan"
    return "cpu"


def summary(hw: Hardware) -> str:
    """One line for the status card, e.g. "NVIDIA GeForce RTX 4070 (12 GB) · 32 GB RAM"."""
    gpus = _gpu_list(hw)
    discrete = [g for g in gpus if not g.get("integrated")]
    shown = discrete or gpus[:1]
    parts: list[str] = []
    if shown:
        groups: list[tuple[str, int, bool, int]] = []  # (name, vram, integrated, count)
        for g in shown:
            name = clean_name(str(g.get("name") or "")) or "Graphics card"
            vram = _as_int(g.get("vramBytes"))
            integrated = bool(g.get("integrated"))
            for i, (n, v, ig, c) in enumerate(groups):
                if n == name and v == vram and ig == integrated:
                    groups[i] = (n, v, ig, c + 1)
                    break
            else:
                groups.append((name, vram, integrated, 1))
        items = []
        for name, vram, integrated, count in groups[:2]:
            text = name if integrated or vram <= 0 else f"{name} ({format_bytes(vram)})"
            items.append(f"{count} × {text}" if count > 1 else text)
        text = " + ".join(items)
        if len(groups) > 2:
            text += f" + {len(groups) - 2} more"
        parts.append(text)
    else:
        cpu = clean_name(str(hw.get("cpu") or ""))
        parts.append(f"{cpu} (no graphics card)" if cpu else "No graphics card")
    ram = _as_int(hw.get("ramBytes"))
    if ram > 0:
        parts.append(f"{format_bytes(ram)} RAM")
    return " · ".join(parts)


def parse_nvidia_smi_csv(text: str) -> list[GPU]:
    """Parse ``nvidia-smi --query-gpu=name,memory.total,memory.free,driver_version,compute_cap
    --format=csv,noheader,nounits`` (memory in MiB). Also accepts the 4-column form
    without compute_cap. Lines that are not GPU rows (error messages) are skipped."""
    gpus: list[GPU] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if line.count(",") < 3:
            continue
        # The last column tells the layout apart: a compute capability ("8.9")
        # with 5 columns, a driver version ("472.12") with 4 (old drivers).
        # rsplit keeps commas inside GPU names.
        last = line.rsplit(",", 1)[1].strip()
        if re.fullmatch(r"\d{1,2}\.\d{1,2}", last) or _is_smi_na(last):
            parts = [p.strip() for p in line.rsplit(",", 4)]
            gpu = _smi_row(*parts) if len(parts) == 5 else None
        else:
            name, total_raw, free_raw, driver_raw = (p.strip() for p in line.rsplit(",", 3))
            gpu = _smi_row(name, total_raw, free_raw, driver_raw, "")
        if gpu is not None:
            gpus.append(gpu)
    return gpus


def _smi_row(name: str, total_raw: str, free_raw: str, driver_raw: str, cc_raw: str) -> Optional[GPU]:
    if cc_raw and not (re.fullmatch(r"\d{1,2}\.\d{1,2}", cc_raw) or _is_smi_na(cc_raw)):
        return None
    total = _smi_number(total_raw)
    free = _smi_number(free_raw)
    if not name or total is None or free is None:
        return None
    if not (re.fullmatch(r"\d+(?:\.\d+)*", driver_raw) or _is_smi_na(driver_raw)):
        return None
    vram = int(total * MiB)
    return {
        "name": name, "vendor": "nvidia", "vramBytes": vram, "freeBytes": int(free * MiB),
        "driver": "" if _is_smi_na(driver_raw) else driver_raw,
        "computeCap": "" if _is_smi_na(cc_raw) else cc_raw,
        "integrated": _is_integrated(name, "nvidia", vram),
    }


def parse_nvidia_cuda_version(text: str) -> str:
    """"CUDA Version: 13.0" in plain ``nvidia-smi`` output -> "13.0" ("" if absent)."""
    m = re.search(r"CUDA\s+(?:Driver\s+)?Version\s*:\s*(\d+\.\d+)", text or "", re.IGNORECASE)
    return m.group(1) if m else ""


def load_cached(path: os.PathLike | str) -> Optional[Hardware]:
    """Read hardware.json written by save_cache(). None if missing or unusable."""
    data = read_json(path, None)
    if not isinstance(data, dict):
        return None
    hw = sanitize(data)
    if not (hw.get("cpu") or hw.get("ramBytes") or hw.get("gpus")):
        return None
    return hw


def save_cache(path: os.PathLike | str, hw: Hardware) -> None:
    """Write hardware.json atomically (raises OSError if the disk refuses)."""
    write_json_atomic(path, dict(hw))


# ---------------------------------------------------------------------------
# Helpers shared with other modules (engine.py) and the tests
# ---------------------------------------------------------------------------


def sanitize(data: dict[str, Any]) -> Hardware:
    """Coerce a loaded/foreign dict into a well-typed Hardware dict."""
    hw: Hardware = {
        "os": _as_str(data.get("os")),
        "cpu": _as_str(data.get("cpu")),
        "cores": _as_int(data.get("cores")),
        "threads": _as_int(data.get("threads")),
        "ramBytes": _as_int(data.get("ramBytes")),
        "ramFreeBytes": _as_int(data.get("ramFreeBytes")),
        "gpus": [],
        "detectedAt": _as_str(data.get("detectedAt")),
    }
    gpus = data.get("gpus")
    if isinstance(gpus, list):
        for g in gpus:
            if not isinstance(g, dict) or not _as_str(g.get("name")):
                continue
            vendor = g.get("vendor") if g.get("vendor") in ("nvidia", "amd", "intel", "apple", "other") else "other"
            hw["gpus"].append({
                "name": _as_str(g.get("name")), "vendor": vendor,
                "vramBytes": _as_int(g.get("vramBytes")), "freeBytes": _as_int(g.get("freeBytes")),
                "driver": _as_str(g.get("driver")), "cuda": _as_str(g.get("cuda")),
                "computeCap": _as_str(g.get("computeCap")), "integrated": g.get("integrated") is True,
            })
    rec = data.get("recommendedBackend")
    hw["recommendedBackend"] = rec if rec in ("cuda", "vulkan", "cpu", "hip", "sycl") else recommend_backend(hw)
    return hw


def merge_gpus(base: list[GPU], smi: list[GPU], cuda: str, smi_ok: bool) -> list[GPU]:
    """Combine GPUs from the registry/sysfs (``base``) with nvidia-smi rows.

    NVIDIA rows are matched by name (then in order) and take nvidia-smi's exact
    numbers. When nvidia-smi ran fine, NVIDIA entries it doesn't know about are
    dropped: they are cards Windows remembers but that are no longer installed.
    Result: discrete GPUs first, then by VRAM (largest first).
    """
    out: list[GPU] = [dict(g) for g in base if g.get("vendor") != "nvidia"]  # type: ignore[misc]
    base_nv: list[GPU] = [dict(g) for g in base if g.get("vendor") == "nvidia"]  # type: ignore[misc]
    used: set[int] = set()
    merged: list[GPU] = []
    pending: list[GPU] = []
    for s in smi:
        key = _name_key(str(s.get("name") or ""))
        idx = next((i for i, b in enumerate(base_nv)
                    if i not in used and _name_key(str(b.get("name") or "")) == key), None)
        if idx is None:
            pending.append(s)
            continue
        used.add(idx)
        merged.append(_merge_one(base_nv[idx], s))
    for s in pending:  # names differ slightly: pair the rest in order
        idx = next((i for i in range(len(base_nv)) if i not in used), None)
        if idx is None:
            merged.append(dict(s))  # type: ignore[arg-type]
        else:
            used.add(idx)
            merged.append(_merge_one(base_nv[idx], s))
    if not smi_ok:
        merged.extend(g for i, g in enumerate(base_nv) if i not in used)
    for g in merged:
        if cuda:
            g["cuda"] = cuda
        elif not g.get("cuda"):
            guess = cuda_from_driver(str(g.get("driver") or ""))
            if guess:
                g["cuda"] = guess
    out.extend(merged)
    out.sort(key=lambda g: (bool(g.get("integrated")), -_as_int(g.get("vramBytes"))))
    return out


def cuda_from_driver(driver: str) -> str:
    """Best guess of the highest CUDA version an NVIDIA driver supports ("" if unknown)."""
    m = re.match(r"^(\d+)\.(\d+)", driver or "")
    if not m:
        return ""
    ver = (int(m.group(1)), int(m.group(2)))
    for min_ver, cuda in _DRIVER_CUDA:
        if ver >= min_ver:
            return cuda
    return ""


def gpu_from_class_values(vals: dict[str, Any]) -> Optional[GPU]:
    """Turn the values of one display-class registry subkey into a GPU, or None
    for virtual / remote-desktop adapters."""
    name = _reg_str(vals.get("DriverDesc")) or _reg_str(vals.get("HardwareInformation.AdapterString"))
    name = " ".join(name.split())
    if not name or is_virtual_adapter(name):
        return None
    dev_id = _reg_str(vals.get("MatchingDeviceId")).lower()
    if dev_id.startswith(("root\\", "swd\\", "usb\\")):
        return None  # software or USB display adapters, not GPUs
    vendor = _vendor_from_device_id(dev_id) or vendor_from_name(name)
    vram = _reg_int(vals.get("HardwareInformation.qwMemorySize"))
    if vram <= 0:
        vram = _reg_int(vals.get("HardwareInformation.MemorySize"))
        if 0 < vram < 65536:  # a few drivers store megabytes instead of bytes
            vram *= MiB
    driver = _reg_str(vals.get("DriverVersion"))
    if vendor == "nvidia":
        driver = nvidia_driver_from_windows(driver) or driver
    return {
        "name": name, "vendor": vendor, "vramBytes": vram, "freeBytes": 0,
        "driver": driver, "integrated": _is_integrated(name, vendor, vram),
    }


def nvidia_driver_from_windows(version: str) -> str:
    """Windows file version of an NVIDIA driver -> NVIDIA's own number:
    "32.0.15.6094" -> "560.94" (the last five digits of the last two fields)."""
    parts = (version or "").strip().split(".")
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        return ""
    digits = (parts[2] + parts[3].zfill(4))[-5:]
    if len(digits) < 5:
        return ""
    return f"{int(digits[:3])}.{digits[3:]}"


def is_virtual_adapter(name: str) -> bool:
    n = name.lower()
    return any(m in n for m in _VIRTUAL_MARKERS)


def vendor_from_name(name: str) -> str:
    n = name.lower()
    if any(w in n for w in ("nvidia", "geforce", "quadro", "tesla")):
        return "nvidia"
    if any(w in n for w in ("amd", "radeon", "ati ")):
        return "amd"
    if "intel" in n:
        return "intel"
    if n.startswith("apple"):
        return "apple"
    return "other"


def clean_name(name: str) -> str:
    """Friendlier product names: drop (R)/(TM), clock speeds and core counts.

    "Intel(R) Core(TM) i7-8700 CPU @ 3.20GHz" -> "Intel Core i7-8700";
    "AMD Ryzen 7 5800X 8-Core Processor" -> "AMD Ryzen 7 5800X".
    """
    n = re.sub(r"\((?:R|TM|C)\)|®|™", "", name or "", flags=re.IGNORECASE)
    n = re.sub(r"\s+w/\s.*$", "", n)
    n = re.sub(r"\s+(?:CPU\s+)?@\s*[\d.]+\s*[GM]Hz\s*$", "", n, flags=re.IGNORECASE)
    n = re.sub(r"\s+\d+-Core\s+Processor\s*$", "", n, flags=re.IGNORECASE)
    n = re.sub(r"\s+CPU\s*$", "", n)
    return " ".join(n.split())


def format_bytes(n: int) -> str:
    """Sizes as people say them: 12 GB, 7.5 GB, 512 MB."""
    if n <= 0:
        return "0 GB"
    gib = n / GiB
    if gib < 1:
        return f"{max(1, round(n / MiB))} MB"
    r = round(gib)
    if gib >= 10 or abs(gib - r) <= 0.3:
        return f"{r} GB"
    return f"{gib:.1f} GB"


def parse_meminfo(text: str) -> tuple[int, int]:
    """(total, available) bytes from /proc/meminfo."""
    vals: dict[str, int] = {}
    for line in (text or "").splitlines():
        m = re.match(r"^(\w+):\s+(\d+)\s*kB", line)
        if m:
            vals[m.group(1)] = int(m.group(2)) * 1024
    total = vals.get("MemTotal", 0)
    avail = vals.get("MemAvailable", vals.get("MemFree", 0))
    return total, avail


def parse_cpuinfo(text: str) -> tuple[str, int]:
    """(model name, physical cores; 0 if unknown) from /proc/cpuinfo."""
    name = ""
    cores: set[tuple[str, str]] = set()
    phys = core = None
    for line in (text or "").splitlines() + [""]:
        if not line.strip():
            if core is not None:
                cores.add((phys or "0", core))
            phys = core = None
            continue
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key in ("model name", "hardware", "cpu model") and not name and value:
            name = value
        elif key == "physical id":
            phys = value
        elif key == "core id":
            core = value
    return " ".join(name.split()), len(cores)


def count_core_records(data: bytes) -> int:
    """Count RelationProcessorCore records in a GetLogicalProcessorInformationEx
    buffer (each record starts with DWORD Relationship, DWORD Size)."""
    count = 0
    offset = 0
    while offset + 8 <= len(data):
        relationship = int.from_bytes(data[offset:offset + 4], "little")
        size = int.from_bytes(data[offset + 4:offset + 8], "little")
        if size < 8:
            break
        if relationship == 0:  # RelationProcessorCore
            count += 1
        offset += size
    return count


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _as_str(v: Any) -> str:
    return v.strip() if isinstance(v, str) else ""


def _as_int(v: Any) -> int:
    if isinstance(v, bool):
        return 0
    if isinstance(v, (int, float)):
        return max(0, int(v))
    return 0


def _gpu_list(hw: Hardware) -> list[GPU]:
    gpus = hw.get("gpus") if isinstance(hw, dict) else None
    return [g for g in gpus if isinstance(g, dict)] if isinstance(gpus, list) else []


def _cc_tuple(cc: Any) -> Optional[tuple[int, int]]:
    m = re.fullmatch(r"(\d+)\.(\d+)", str(cc or "").strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


def _cuda_capable(g: GPU) -> bool:
    if g.get("vendor") != "nvidia":
        return False
    cc = _cc_tuple(g.get("computeCap"))
    return cc is None or cc >= (5, 0)  # llama.cpp's CUDA builds start at Maxwell


def _vulkan_worthy(g: GPU) -> bool:
    vendor = g.get("vendor")
    if vendor in ("amd", "nvidia"):
        return True
    if vendor == "intel":
        return "arc" in str(g.get("name") or "").lower() or not g.get("integrated")
    return False


def _is_integrated(name: str, vendor: str, vram: int) -> bool:
    n = name.lower()
    if 0 < vram < GiB:
        return True
    if vendor == "intel":
        return not any(w in n for w in ("arc", "data center gpu", "xe max"))
    if vendor == "amd":
        return bool(_AMD_IGPU_RE.search(n))
    if vendor == "apple":
        return True
    return any(w in n for w in ("adreno", "mali", "powervr"))


def _smi_number(s: str) -> Optional[float]:
    if _is_smi_na(s):
        return 0.0
    try:
        v = float(s)
    except ValueError:
        return None
    return v if v >= 0 else None


def _is_smi_na(s: str) -> bool:
    return s.strip().strip("[]").lower() in ("n/a", "not supported", "unknown error", "insufficient permissions")


def _name_key(name: str) -> str:
    n = re.sub(r"\((?:r|tm)\)|nvidia", "", name.lower())
    return re.sub(r"[^a-z0-9]", "", n)


def _merge_one(base: GPU, s: GPU) -> GPU:
    g: GPU = dict(base)  # type: ignore[assignment]
    g["name"] = s.get("name") or base.get("name", "")
    if _as_int(s.get("vramBytes")) > 0:
        g["vramBytes"] = _as_int(s.get("vramBytes"))
    g["freeBytes"] = _as_int(s.get("freeBytes"))
    if s.get("driver"):
        g["driver"] = s["driver"]
    if s.get("computeCap"):
        g["computeCap"] = s["computeCap"]
    g["vendor"] = "nvidia"
    g["integrated"] = _is_integrated(str(g["name"]), "nvidia", _as_int(g.get("vramBytes")))
    return g


def _reg_str(v: Any) -> str:
    if isinstance(v, str):
        return v.replace("\x00", "").strip()
    if isinstance(v, (bytes, bytearray)):  # REG_BINARY strings are UTF-16LE
        try:
            return bytes(v).decode("utf-16-le", errors="ignore").replace("\x00", "").strip()
        except Exception:  # noqa: BLE001
            return ""
    if isinstance(v, list) and v:
        return _reg_str(v[0])
    return ""


def _reg_int(v: Any) -> int:
    if isinstance(v, bool):
        return 0
    if isinstance(v, int):
        return max(0, v)
    if isinstance(v, (bytes, bytearray)) and v:
        return int.from_bytes(bytes(v[:8]), "little")
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return 0


def _vendor_from_device_id(dev_id: str) -> str:
    m = re.search(r"ven_([0-9a-f]{4})", dev_id.lower())
    return _PCI_VENDORS.get(m.group(1), "") if m else ""


def _try(what: str, fn: Callable[[], _T], default: _T) -> _T:
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - partial information is fine
        log.info("hardware: could not read %s: %r", what, e)
        return default


def _system_info() -> dict[str, Any]:
    """CPU, RAM and the GPUs the OS knows about (runs in a worker thread)."""
    threads = os.cpu_count() or 0
    if sys.platform == "win32":
        info = _system_info_windows()
    elif sys.platform == "darwin":
        info = _system_info_macos()
    else:
        info = _system_info_linux()
    info["threads"] = threads
    if not info.get("cores"):
        info["cores"] = threads
    if not info.get("cpu"):
        info["cpu"] = platform.processor() or ""
    return info


def _system_info_windows() -> dict[str, Any]:
    total, avail = _try("memory", _win_memory, (0, 0))
    adapters = _try("display adapters", _win_display_adapters, [])
    phantoms = _try("unplugged adapters", _win_phantom_display_keys, set())
    gpus = []
    for vals in adapters:
        if vals.get("key") in phantoms:
            continue
        g = gpu_from_class_values(vals)
        if g:
            gpus.append(g)
    return {
        "cpu": _try("processor name", _win_cpu_name, ""),
        "cores": _try("processor cores", _win_physical_cores, 0),
        "ramBytes": total, "ramFreeBytes": avail, "gpus": gpus,
    }


def _system_info_linux() -> dict[str, Any]:
    total, avail = _try("memory", lambda: parse_meminfo(Path("/proc/meminfo").read_text()), (0, 0))
    name, cores = _try("processor", lambda: parse_cpuinfo(Path("/proc/cpuinfo").read_text()), ("", 0))
    return {"cpu": name, "cores": cores, "ramBytes": total, "ramFreeBytes": avail,
            "gpus": _try("graphics cards", _linux_drm_gpus, [])}


def _system_info_macos() -> dict[str, Any]:
    def sysctl(key: str) -> str:
        res = procutil.run(["sysctl", "-n", key], timeout=5)
        return res.stdout.strip() if res.returncode == 0 else ""

    cpu = _try("processor", lambda: sysctl("machdep.cpu.brand_string"), "")
    ram = _try("memory", lambda: int(sysctl("hw.memsize") or 0), 0)
    cores = _try("processor cores", lambda: int(sysctl("hw.physicalcpu") or 0), 0)
    gpus: list[GPU] = []
    if platform.machine().lower() == "arm64":
        # Apple silicon: the GPU shares memory with the CPU; Metal can use about 3/4 of it.
        gpus.append({"name": f"{cpu or 'Apple silicon'} GPU", "vendor": "apple",
                     "vramBytes": ram * 3 // 4, "freeBytes": 0, "integrated": True})
    free = _try("free memory", lambda: parse_vm_stat(procutil.run(["vm_stat"], timeout=5).stdout), 0)
    return {"cpu": cpu, "cores": cores, "ramBytes": ram, "ramFreeBytes": free, "gpus": gpus}


def parse_vm_stat(text: str) -> int:
    """Bytes macOS could hand out now (free + inactive + speculative + purgeable pages) from
    ``vm_stat``'s output; 0 when it can't be read."""
    m = re.search(r"page size of (\d+) bytes", text or "")
    if not m:
        return 0
    page = int(m.group(1))
    total = 0
    for key in ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable"):
        v = re.search(rf"^{key}:\s+(\d+)\.?\s*$", text, re.M)
        if v:
            total += int(v.group(1))
    return total * page


def _read_sysfs(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        return ""


def _linux_drm_gpus(root: Path = Path("/sys/class/drm")) -> list[GPU]:
    """GPUs from sysfs. Names are generic ("AMD graphics (0x744c)") since
    sysfs has only PCI ids; nvidia-smi adds the real name for NVIDIA cards."""
    gpus: list[GPU] = []
    seen: set[str] = set()
    try:
        cards = sorted((p for p in root.iterdir() if re.fullmatch(r"card\d+", p.name)),
                       key=lambda p: int(p.name[4:]))
    except OSError:
        return []
    for card in cards:
        dev = card / "device"
        vendor = _PCI_VENDORS.get(_read_sysfs(dev / "vendor").lower().removeprefix("0x"))
        if not vendor:
            continue
        cls = _read_sysfs(dev / "class").lower()
        if cls and not cls.startswith("0x03"):  # PCI class 03 = display controller
            continue
        try:
            ident = str(dev.resolve())
        except OSError:
            ident = str(dev)
        if ident in seen:
            continue
        seen.add(ident)
        device_id = _read_sysfs(dev / "device") or "unknown"
        vram = _reg_int(_read_sysfs(dev / "mem_info_vram_total"))  # amdgpu only
        name = f"{_VENDOR_LABELS[vendor]} graphics ({device_id})"
        integrated = vendor == "intel" or (vendor == "amd" and 0 < vram < GiB)
        gpus.append({"name": name, "vendor": vendor, "vramBytes": vram, "freeBytes": 0,
                     "integrated": integrated})
    return gpus


# --- NVIDIA ---------------------------------------------------------------


def _find_nvidia_smi() -> Optional[str]:
    found = shutil.which("nvidia-smi")
    if found:
        return found
    if sys.platform != "win32":
        return None
    candidates = [
        Path(os.environ.get("SYSTEMROOT") or r"C:\Windows") / "System32" / "nvidia-smi.exe",
        Path(os.environ.get("PROGRAMW6432") or r"C:\Program Files") / "NVIDIA Corporation" / "NVSMI" / "nvidia-smi.exe",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


async def _query_nvidia_smi() -> tuple[list[GPU], str, bool]:
    """(GPUs, highest CUDA version of the driver, nvidia-smi worked)."""
    exe = await asyncio.to_thread(_find_nvidia_smi)
    if not exe:
        return [], "", False

    async def run(args: list[str]) -> tuple[int, str]:
        try:
            return await procutil.run_async([exe, *args], timeout=NVIDIA_SMI_TIMEOUT)
        except (OSError, asyncio.TimeoutError) as e:
            log.info("nvidia-smi %s failed: %r", " ".join(args[:1]), e)
            return -1, ""

    async def query() -> tuple[list[GPU], bool]:
        code, out = await run([f"--query-gpu={_SMI_QUERY}", "--format=csv,noheader,nounits"])
        if code != 0 and ("compute_cap" in out or "valid field" in out.lower()):
            code, out = await run([f"--query-gpu={_SMI_QUERY_OLD}", "--format=csv,noheader,nounits"])
        gpus = parse_nvidia_smi_csv(out) if code == 0 else []
        ok = bool(gpus) or "no devices were found" in out.lower()
        return gpus, ok

    async def header() -> str:
        code, out = await run([])
        return parse_nvidia_cuda_version(out)

    (gpus, ok), cuda = await asyncio.gather(query(), header())
    return gpus, cuda, ok


# --- Windows (registry + kernel32/cfgmgr32 through ctypes) -----------------


def _win_memory() -> tuple[int, int]:
    """(total, available) physical memory via GlobalMemoryStatusEx."""
    import ctypes
    from ctypes import wintypes

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = k32.GlobalMemoryStatusEx
    fn.argtypes = [ctypes.POINTER(MEMORYSTATUSEX)]
    fn.restype = wintypes.BOOL
    st = MEMORYSTATUSEX()
    st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if not fn(ctypes.byref(st)):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(st.ullTotalPhys), int(st.ullAvailPhys)


def _win_cpu_name() -> str:
    import winreg

    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, CPU_KEY) as k:
        value, _ = winreg.QueryValueEx(k, "ProcessorNameString")
    return " ".join(_reg_str(value).split())


def _win_physical_cores() -> int:
    """Physical core count via GetLogicalProcessorInformationEx(RelationProcessorCore)."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = k32.GetLogicalProcessorInformationEx
    fn.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
    fn.restype = wintypes.BOOL
    relation_processor_core = 0
    length = wintypes.DWORD(0)
    fn(relation_processor_core, None, ctypes.byref(length))  # fails, but reports the size needed
    if length.value == 0:
        return 0
    buf = ctypes.create_string_buffer(length.value)
    if not fn(relation_processor_core, buf, ctypes.byref(length)):
        return 0
    return count_core_records(buf.raw[: length.value])


def _win_display_adapters() -> list[dict[str, Any]]:
    """Raw values of each HKLM\\...\\Class\\{display GUID}\\NNNN subkey."""
    import winreg

    out: list[dict[str, Any]] = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, DISPLAY_CLASS_KEY) as cls:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(cls, i)
            except OSError:
                break
            i += 1
            if not re.fullmatch(r"\d{4}", sub):  # skips "Properties" (ACL-protected) and friends
                continue
            try:
                with winreg.OpenKey(cls, sub) as k:
                    vals: dict[str, Any] = {"key": sub}
                    for name in _CLASS_VALUES:
                        try:
                            vals[name] = winreg.QueryValueEx(k, name)[0]
                        except OSError:
                            pass
                    out.append(vals)
            except OSError:
                continue
    return out


def _win_phantom_display_keys() -> set[str]:
    """Class subkey names ("0001") of PCI display adapters that Windows
    remembers but that are not in the machine now (e.g. a replaced card)."""
    import ctypes
    import winreg
    from ctypes import wintypes

    cfgmgr = ctypes.WinDLL("cfgmgr32")
    locate = cfgmgr.CM_Locate_DevNodeW
    locate.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.LPCWSTR, wintypes.ULONG]
    locate.restype = wintypes.DWORD  # CONFIGRET
    cm_locate_devnode_normal = 0x0
    cr_no_such_devnode = 0x0D

    phantoms: set[str] = set()
    prefix = DISPLAY_CLASS_GUID.lower() + "\\"
    try:
        pci = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, PCI_ENUM_KEY)
    except FileNotFoundError:
        return phantoms  # a PC without a PCI bus (some virtual machines): no card to remember
    with pci:
        for dev in _win_subkeys(pci):
            try:
                dk = winreg.OpenKey(pci, dev)
            except OSError:
                continue
            with dk:
                for inst in _win_subkeys(dk):
                    try:
                        with winreg.OpenKey(dk, inst) as ik:
                            cls_guid = _reg_str(winreg.QueryValueEx(ik, "ClassGUID")[0]).lower()
                            driver = _reg_str(winreg.QueryValueEx(ik, "Driver")[0]).lower()
                    except OSError:
                        continue
                    if cls_guid != DISPLAY_CLASS_GUID or not driver.startswith(prefix):
                        continue
                    devinst = wintypes.DWORD(0)
                    rc = locate(ctypes.byref(devinst), f"PCI\\{dev}\\{inst}", cm_locate_devnode_normal)
                    if rc == cr_no_such_devnode:
                        phantoms.add(driver[len(prefix):])
    return phantoms


def _win_subkeys(key: Any) -> list[str]:
    import winreg

    names: list[str] = []
    i = 0
    while True:
        try:
            names.append(winreg.EnumKey(key, i))
        except OSError:
            return names
        i += 1
