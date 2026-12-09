"""Tests for architect.hardware: parsing, merging, recommendation, summary, cache, detect()."""

from __future__ import annotations

import json
import logging
import os
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from architect import hardware as hw_mod
from architect.hardware import (
    GiB, MiB, cuda_from_driver, gpu_from_class_values, load_cached, merge_gpus,
    parse_nvidia_cuda_version, parse_nvidia_smi_csv, recommend_backend, save_cache, summary,
)

# ---------------------------------------------------------------------------
# Fixtures: realistic tool output and registry values
# ---------------------------------------------------------------------------

SMI_RTX4070 = "NVIDIA GeForce RTX 4070, 12282, 11015, 581.57, 8.9\n"
SMI_3060_LAPTOP = "NVIDIA GeForce RTX 3060 Laptop GPU, 6144, 5871, 566.36, 8.6\r\n"
SMI_GTX1080 = "NVIDIA GeForce GTX 1080, 8192, 7466, 546.33, 6.1\n"
SMI_TWO_3090 = ("NVIDIA GeForce RTX 3090, 24576, 23800, 581.57, 8.6\n"
                "NVIDIA GeForce RTX 3090, 24576, 24100, 581.57, 8.6\n")

SMI_HEADER_580 = """\
Thu Dec  3 21:49:24 2026
+-----------------------------------------------------------------------------------------+
| NVIDIA-SMI 581.57                 Driver Version: 581.57         CUDA Version: 13.0     |
+-----------------------------------------+------------------------+----------------------+
| GPU  Name                  Driver-Model | Bus-Id          Disp.A | Volatile Uncorr. ECC |
|   0  NVIDIA GeForce RTX 4070      WDDM  |   00000000:01:00.0  On |                  N/A |
+-----------------------------------------+------------------------+----------------------+
"""
SMI_HEADER_546 = "| NVIDIA-SMI 546.33       Driver Version: 546.33       CUDA Version: 12.3     |\n"

REG_RTX4070 = {"key": "0000", "DriverDesc": "NVIDIA GeForce RTX 4070", "DriverVersion": "32.0.15.8157",
               "MatchingDeviceId": "pci\\ven_10de&dev_2786",
               "HardwareInformation.qwMemorySize": 12878610432,
               "HardwareInformation.MemorySize": b"\x00\x00\x00\x80"}
REG_RX7900XTX = {"key": "0000", "DriverDesc": "AMD Radeon RX 7900 XTX", "DriverVersion": "32.0.12033.1030",
                 "MatchingDeviceId": "PCI\\VEN_1002&DEV_744C&REV_C8",
                 "HardwareInformation.qwMemorySize": (25753026560).to_bytes(8, "little")}
REG_ARC_A770 = {"key": "0001", "DriverDesc": "Intel(R) Arc(TM) A770 Graphics", "DriverVersion": "32.0.101.6299",
                "MatchingDeviceId": "pci\\ven_8086&dev_56a0",
                "HardwareInformation.qwMemorySize": 16225419264}
REG_UHD770 = {"key": "0001", "DriverDesc": "Intel(R) UHD Graphics 770", "DriverVersion": "31.0.101.4502",
              "MatchingDeviceId": "pci\\ven_8086&dev_4680",
              "HardwareInformation.MemorySize": (128 * MiB).to_bytes(4, "little")}
REG_UHD_LAPTOP = {"key": "0000", "DriverDesc": "Intel(R) UHD Graphics", "MatchingDeviceId": "pci\\ven_8086&dev_9a60",
                  "HardwareInformation.qwMemorySize": 134217728}
REG_3060_LAPTOP = {"key": "0001", "DriverDesc": "NVIDIA GeForce RTX 3060 Laptop GPU",
                   "MatchingDeviceId": "pci\\ven_10de&dev_2520", "DriverVersion": "32.0.15.6636",
                   "HardwareInformation.qwMemorySize": 6442450944}
REG_BASIC = {"key": "0002", "DriverDesc": "Microsoft Basic Display Adapter", "MatchingDeviceId": "pci\\cc_0300"}
REG_PARSEC = {"key": "0003", "DriverDesc": "Parsec Virtual Display Adapter", "MatchingDeviceId": "root\\parsec\\vdd"}
REG_ROOT_DEVICE = {"key": "0004", "DriverDesc": "Some Indirect Display", "MatchingDeviceId": "root\\iddsample"}


def gpus_from(*regs: dict) -> list:
    return [g for g in (gpu_from_class_values(r) for r in regs) if g]


def hw_with(gpus: list, ram_gib: float = 32, cpu: str = "AMD Ryzen 7 5800X 8-Core Processor", os_name="win32"):
    hw = {"os": os_name, "cpu": cpu, "cores": 8, "threads": 16, "ramBytes": int(ram_gib * GiB),
          "ramFreeBytes": int(ram_gib * GiB / 2), "gpus": gpus}
    return hw


def rtx4070_hw():
    return hw_with(merge_gpus(gpus_from(REG_RTX4070), parse_nvidia_smi_csv(SMI_RTX4070), "13.0", True), 31.8)


def laptop_3060_hw():
    base = gpus_from(REG_UHD_LAPTOP, REG_3060_LAPTOP)
    return hw_with(merge_gpus(base, parse_nvidia_smi_csv(SMI_3060_LAPTOP), "12.7", True), 15.7,
                   cpu="11th Gen Intel(R) Core(TM) i7-11800H @ 2.30GHz")


# ---------------------------------------------------------------------------
# nvidia-smi parsing
# ---------------------------------------------------------------------------


def test_parse_smi_rtx4070():
    [g] = parse_nvidia_smi_csv(SMI_RTX4070)
    assert g == {"name": "NVIDIA GeForce RTX 4070", "vendor": "nvidia", "vramBytes": 12282 * MiB,
                 "freeBytes": 11015 * MiB, "driver": "581.57", "computeCap": "8.9", "integrated": False}


def test_parse_smi_laptop_and_crlf():
    [g] = parse_nvidia_smi_csv(SMI_3060_LAPTOP)
    assert g["name"] == "NVIDIA GeForce RTX 3060 Laptop GPU"
    assert g["vramBytes"] == 6 * GiB and g["computeCap"] == "8.6"


def test_parse_smi_multiple_gpus():
    gpus = parse_nvidia_smi_csv(SMI_TWO_3090 + SMI_GTX1080)
    assert [g["name"] for g in gpus] == ["NVIDIA GeForce RTX 3090"] * 2 + ["NVIDIA GeForce GTX 1080"]
    assert gpus[2]["computeCap"] == "6.1"


def test_parse_smi_old_driver_without_compute_cap():
    [g] = parse_nvidia_smi_csv("GeForce GTX 970, 4096, 3500, 472.12\n")
    assert g["computeCap"] == "" and g["driver"] == "472.12" and g["vramBytes"] == 4 * GiB


def test_parse_smi_not_available_values():
    [g] = parse_nvidia_smi_csv("NVIDIA GB10, [N/A], [N/A], 580.95.05, 12.1\n")
    assert g["vramBytes"] == 0 and g["freeBytes"] == 0 and g["computeCap"] == "12.1"
    assert g["integrated"] is False


def test_parse_smi_name_with_comma():
    [g] = parse_nvidia_smi_csv("NVIDIA RTX A2000, Laptop GPU, 4096, 4000, 552.12, 8.6\n")
    assert g["name"] == "NVIDIA RTX A2000, Laptop GPU" and g["computeCap"] == "8.6"
    [g] = parse_nvidia_smi_csv("Quadro K4000, rev2, 3072, 3000, 472.12\n")
    assert g["name"] == "Quadro K4000, rev2" and g["computeCap"] == "" and g["driver"] == "472.12"


@pytest.mark.parametrize("text", [
    "",
    "NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver. Make sure that the latest "
    "NVIDIA driver is installed and running.",
    "No devices were found",
    'Field "compute_cap" is not a valid field to query.',
    "a, b, c, d, e",
    "NVIDIA GeForce RTX 4070, lots, 11015, 581.57, 8.9",
    ", 12282, 11015, 581.57, 8.9",
])
def test_parse_smi_garbage(text):
    assert parse_nvidia_smi_csv(text) == []


@pytest.mark.parametrize("text,expected", [
    (SMI_HEADER_580, "13.0"),
    (SMI_HEADER_546, "12.3"),
    ("CUDA Driver Version: 13.1", "13.1"),
    ("cuda version : 12.8", "12.8"),
    ("NVIDIA-SMI has failed", ""),
    ("", ""),
])
def test_parse_cuda_version(text, expected):
    assert parse_nvidia_cuda_version(text) == expected


@pytest.mark.parametrize("driver,expected", [
    ("581.57", "13.0"), ("580.88", "13.0"), ("576.02", "12.9"), ("566.36", "12.6"),
    ("551.61", "12.4"), ("546.33", "12.3"), ("472.12", ""), ("", ""), ("garbage", ""),
    ("590.10", "13.1"), ("620.00", "13.4"),
])
def test_cuda_from_driver(driver, expected):
    assert cuda_from_driver(driver) == expected


@pytest.mark.parametrize("win,expected", [
    ("32.0.15.8157", "581.57"), ("32.0.15.6094", "560.94"), ("31.0.15.5161", "551.61"),
    ("30.0.14.7141", "471.41"), ("1.2.3", ""), ("", ""), ("a.b.c.d", ""),
])
def test_nvidia_driver_from_windows(win, expected):
    assert hw_mod.nvidia_driver_from_windows(win) == expected


# ---------------------------------------------------------------------------
# Registry values -> GPU
# ---------------------------------------------------------------------------


def test_registry_nvidia():
    g = gpu_from_class_values(REG_RTX4070)
    assert g["vendor"] == "nvidia" and g["vramBytes"] == 12878610432 and not g["integrated"]
    assert g["driver"] == "581.57"  # Windows file version converted to NVIDIA's numbering


def test_registry_amd_qword_as_binary():
    g = gpu_from_class_values(REG_RX7900XTX)
    assert g["vendor"] == "amd" and g["vramBytes"] == 25753026560 and not g["integrated"]
    assert g["driver"] == "32.0.12033.1030"


def test_registry_intel_arc_is_discrete():
    g = gpu_from_class_values(REG_ARC_A770)
    assert g["vendor"] == "intel" and not g["integrated"] and g["vramBytes"] > 15 * GiB


def test_registry_intel_uhd_memorysize_binary_is_integrated():
    g = gpu_from_class_values(REG_UHD770)
    assert g["vendor"] == "intel" and g["integrated"] and g["vramBytes"] == 128 * MiB


def test_registry_memorysize_in_megabytes():
    g = gpu_from_class_values({"DriverDesc": "AMD Radeon RX 580", "MatchingDeviceId": "pci\\ven_1002&dev_67df",
                               "HardwareInformation.MemorySize": 4096})
    assert g["vramBytes"] == 4 * GiB and not g["integrated"]


def test_registry_adapter_string_fallback_utf16():
    g = gpu_from_class_values({"HardwareInformation.AdapterString": "AMD Radeon(TM) Graphics\x00".encode("utf-16-le"),
                               "MatchingDeviceId": "pci\\ven_1002&dev_1638",
                               "HardwareInformation.qwMemorySize": 512 * MiB})
    assert g["name"] == "AMD Radeon(TM) Graphics" and g["vendor"] == "amd" and g["integrated"]


@pytest.mark.parametrize("vals", [REG_BASIC, REG_PARSEC, REG_ROOT_DEVICE, {"key": "0005"},
                                  {"DriverDesc": "Microsoft Remote Display Adapter"},
                                  {"DriverDesc": "DisplayLink USB Device", "MatchingDeviceId": "usb\\vid_17e9"}])
def test_registry_skips_virtual_adapters(vals):
    assert gpu_from_class_values(vals) is None


@pytest.mark.parametrize("name,vendor,vram,expected", [
    ("AMD Radeon(TM) Graphics", "amd", 2 * GiB, True),
    ("AMD Radeon 780M Graphics", "amd", 4 * GiB, True),
    ("AMD Radeon(TM) 8060S Graphics", "amd", 64 * GiB, True),
    ("AMD Radeon(TM) RX Vega 11 Graphics", "amd", 2 * GiB, True),
    ("AMD Radeon RX 6600M", "amd", 8 * GiB, False),
    ("AMD Radeon RX 7900 XTX", "amd", 24 * GiB, False),
    ("Intel(R) Iris(R) Xe Graphics", "intel", 128 * MiB, True),
    ("Intel(R) Arc(TM) Graphics", "intel", 2 * GiB, False),
    ("Intel(R) Arc(TM) B580 Graphics", "intel", 12 * GiB, False),
    ("NVIDIA GeForce GT 710", "nvidia", 512 * MiB, True),
    ("NVIDIA GeForce RTX 4090", "nvidia", 0, False),
    ("Qualcomm(R) Adreno(TM) X1-85 GPU", "other", 0, True),
])
def test_integrated_rules(name, vendor, vram, expected):
    assert hw_mod._is_integrated(name, vendor, vram) is expected


# ---------------------------------------------------------------------------
# Merging registry + nvidia-smi
# ---------------------------------------------------------------------------


def test_merge_by_name_takes_smi_details():
    [g] = merge_gpus(gpus_from(REG_RTX4070), parse_nvidia_smi_csv(SMI_RTX4070), "13.0", True)
    assert g["vramBytes"] == 12282 * MiB and g["freeBytes"] == 11015 * MiB
    assert g["driver"] == "581.57" and g["computeCap"] == "8.9" and g["cuda"] == "13.0"


def test_merge_orders_discrete_first_then_vram():
    hw = laptop_3060_hw()
    assert [g["name"] for g in hw["gpus"]] == ["NVIDIA GeForce RTX 3060 Laptop GPU", "Intel(R) UHD Graphics"]


def test_merge_drops_phantom_nvidia_when_smi_works():
    # Registry still remembers an old GTX 1080; nvidia-smi only sees the RTX 4070.
    base = gpus_from(REG_RTX4070) + [{"name": "NVIDIA GeForce GTX 1080", "vendor": "nvidia",
                                      "vramBytes": 8 * GiB, "integrated": False}]
    gpus = merge_gpus(base, parse_nvidia_smi_csv(SMI_RTX4070), "13.0", True)
    assert [g["name"] for g in gpus] == ["NVIDIA GeForce RTX 4070"]


def test_merge_keeps_registry_nvidia_when_smi_unavailable():
    gpus = merge_gpus(gpus_from(REG_RTX4070), [], "", False)
    assert len(gpus) == 1 and gpus[0]["vramBytes"] == 12878610432
    assert gpus[0]["cuda"] == "13.0"  # guessed from the registry driver version 581.57


def test_merge_no_devices_found_removes_registry_nvidia():
    gpus = merge_gpus(gpus_from(REG_RTX4070, REG_UHD770), [], "", True)
    assert [g["vendor"] for g in gpus] == ["intel"]


def test_merge_pairs_differently_named_cards_in_order():
    base = [{"name": "NVIDIA GeForce RTX 4070 SUPER (custom)", "vendor": "nvidia", "vramBytes": 4 * GiB}]
    [g] = merge_gpus(base, parse_nvidia_smi_csv(SMI_RTX4070), "13.0", True)
    assert g["name"] == "NVIDIA GeForce RTX 4070" and g["vramBytes"] == 12282 * MiB


def test_merge_smi_only_and_two_identical_cards():
    gpus = merge_gpus([], parse_nvidia_smi_csv(SMI_TWO_3090), "13.0", True)
    assert len(gpus) == 2 and all(g["cuda"] == "13.0" for g in gpus)
    base = [gpu_from_class_values({**REG_RTX4070, "DriverDesc": "NVIDIA GeForce RTX 3090"}) for _ in range(2)]
    gpus = merge_gpus(base, parse_nvidia_smi_csv(SMI_TWO_3090), "13.0", True)
    assert [g["freeBytes"] for g in gpus] == [23800 * MiB, 24100 * MiB]  # same VRAM, both kept, in order


# ---------------------------------------------------------------------------
# Recommendation and summary
# ---------------------------------------------------------------------------


def test_recommend_backend_fixtures():
    assert recommend_backend(rtx4070_hw()) == "cuda"
    assert recommend_backend(laptop_3060_hw()) == "cuda"
    gtx1080 = hw_with(merge_gpus([], parse_nvidia_smi_csv(SMI_GTX1080), "12.3", True))
    assert recommend_backend(gtx1080) == "cuda"
    assert recommend_backend(hw_with(gpus_from(REG_RX7900XTX))) == "vulkan"
    assert recommend_backend(hw_with(gpus_from(REG_ARC_A770, REG_UHD770))) == "vulkan"
    assert recommend_backend(hw_with(gpus_from(REG_UHD770), 16)) == "cpu"
    assert recommend_backend(hw_with([])) == "cpu"
    assert recommend_backend({}) == "cpu"


def test_recommend_backend_edge_cases():
    kepler = hw_with([{"name": "NVIDIA GeForce GTX 780", "vendor": "nvidia", "vramBytes": 3 * GiB,
                       "computeCap": "3.5"}])
    assert recommend_backend(kepler) == "vulkan"  # too old for llama.cpp's CUDA builds
    amd_apu = hw_with(gpus_from({"DriverDesc": "AMD Radeon 780M Graphics", "MatchingDeviceId": "pci\\ven_1002&dev_15bf",
                                 "HardwareInformation.qwMemorySize": 4 * GiB}))
    assert recommend_backend(amd_apu) == "vulkan"
    core_ultra = hw_with([{"name": "Intel(R) Arc(TM) Graphics", "vendor": "intel", "vramBytes": 128 * MiB,
                           "integrated": True}])
    assert recommend_backend(core_ultra) == "vulkan"
    mac = hw_with([{"name": "Apple M3 GPU", "vendor": "apple", "integrated": True}], os_name="darwin")
    assert recommend_backend(mac) == "cpu"
    assert recommend_backend({"gpus": "garbage"}) == "cpu"
    assert recommend_backend({"os": "linux", "gpus": [None, 3, {"vendor": "nvidia", "name": "x"}]}) == "cuda"


def test_summary_examples():
    assert summary(rtx4070_hw()) == "NVIDIA GeForce RTX 4070 (12 GB) · 32 GB RAM"
    assert summary(laptop_3060_hw()) == "NVIDIA GeForce RTX 3060 Laptop GPU (6 GB) · 16 GB RAM"
    gtx = hw_with(merge_gpus([], parse_nvidia_smi_csv(SMI_GTX1080), "12.3", True), 16)
    assert summary(gtx) == "NVIDIA GeForce GTX 1080 (8 GB) · 16 GB RAM"
    assert summary(hw_with(gpus_from(REG_RX7900XTX), 64)) == "AMD Radeon RX 7900 XTX (24 GB) · 64 GB RAM"
    assert summary(hw_with(gpus_from(REG_ARC_A770, REG_UHD770))) == "Intel Arc A770 Graphics (15 GB) · 32 GB RAM"
    assert summary(hw_with(gpus_from(REG_UHD770), 15.6)) == "Intel UHD Graphics 770 · 16 GB RAM"
    assert summary(hw_with([], 32)) == "AMD Ryzen 7 5800X (no graphics card) · 32 GB RAM"
    assert summary(hw_with([], 8, cpu="")) == "No graphics card · 8 GB RAM"


def test_summary_multi_gpu_and_odd_sizes():
    two = hw_with(merge_gpus([], parse_nvidia_smi_csv(SMI_TWO_3090), "13.0", True), 64)
    assert summary(two) == "2 × NVIDIA GeForce RTX 3090 (24 GB) · 64 GB RAM"
    mixed = hw_with([
        {"name": "NVIDIA GeForce RTX 4090", "vendor": "nvidia", "vramBytes": 24 * GiB},
        {"name": "NVIDIA GeForce GTX 970", "vendor": "nvidia", "vramBytes": int(3.5 * GiB)},
        {"name": "AMD Radeon RX 580", "vendor": "amd", "vramBytes": 8 * GiB},
    ], 7.8)
    assert summary(mixed) == "NVIDIA GeForce RTX 4090 (24 GB) + NVIDIA GeForce GTX 970 (3.5 GB) + 1 more · 8 GB RAM"
    assert summary({}) == "No graphics card"
    assert summary({"gpus": [{"name": "", "vendor": "other"}]}) == "Graphics card"


def test_format_bytes_and_clean_name():
    assert hw_mod.format_bytes(512 * MiB) == "512 MB"
    assert hw_mod.format_bytes(int(7.4 * GiB)) == "7.4 GB"
    assert hw_mod.format_bytes(int(11.99 * GiB)) == "12 GB"
    assert hw_mod.format_bytes(0) == "0 GB"
    assert hw_mod.clean_name("Intel(R) Core(TM) i7-8700 CPU @ 3.20GHz") == "Intel Core i7-8700"
    assert hw_mod.clean_name("AMD Ryzen 7 7840HS w/ Radeon 780M Graphics") == "AMD Ryzen 7 7840HS"
    assert hw_mod.clean_name("AMD Ryzen 9 7950X 16-Core Processor   ") == "AMD Ryzen 9 7950X"


# ---------------------------------------------------------------------------
# Linux / Windows helpers
# ---------------------------------------------------------------------------


MEMINFO = """MemTotal:       32768000 kB
MemFree:         1000000 kB
MemAvailable:   20000000 kB
Buffers:          100000 kB
"""

CPUINFO = """processor\t: 0
model name\t: AMD Ryzen 7 5800X 8-Core Processor
physical id\t: 0
core id\t\t: 0

processor\t: 1
model name\t: AMD Ryzen 7 5800X 8-Core Processor
physical id\t: 0
core id\t\t: 0

processor\t: 2
model name\t: AMD Ryzen 7 5800X 8-Core Processor
physical id\t: 0
core id\t\t: 1
"""


def test_parse_meminfo_and_cpuinfo():
    assert hw_mod.parse_meminfo(MEMINFO) == (32768000 * 1024, 20000000 * 1024)
    assert hw_mod.parse_meminfo("MemTotal: 1000 kB\nMemFree: 10 kB\n") == (1024000, 10240)
    assert hw_mod.parse_meminfo("") == (0, 0)
    assert hw_mod.parse_cpuinfo(CPUINFO) == ("AMD Ryzen 7 5800X 8-Core Processor", 2)
    assert hw_mod.parse_cpuinfo("Hardware : BCM2835\n") == ("BCM2835", 0)


def test_count_core_records():
    def rec(rel: int, size: int = 48) -> bytes:
        return rel.to_bytes(4, "little") + size.to_bytes(4, "little") + b"\0" * (size - 8)
    assert hw_mod.count_core_records(rec(0) * 6 + rec(2, 80) + rec(0) * 2) == 8
    assert hw_mod.count_core_records(b"") == 0
    assert hw_mod.count_core_records(rec(0)[:4]) == 0
    assert hw_mod.count_core_records((0).to_bytes(4, "little") + (0).to_bytes(4, "little")) == 0  # bad size


def _sysfs_card(root: Path, name: str, vendor: str, device: str, cls: str = "0x030000", vram: int | None = None):
    dev = root / "devices" / name
    dev.mkdir(parents=True)
    (dev / "vendor").write_text(vendor + "\n")
    (dev / "device").write_text(device + "\n")
    (dev / "class").write_text(cls + "\n")
    if vram is not None:
        (dev / "mem_info_vram_total").write_text(f"{vram}\n")
    card = root / "drm" / name
    card.mkdir(parents=True)
    (card / "device").symlink_to(dev)


def test_linux_drm_gpus(tmp_path):
    _sysfs_card(tmp_path, "card0", "0x8086", "0x4680")
    _sysfs_card(tmp_path, "card1", "0x1002", "0x744c", vram=24 * GiB)
    _sysfs_card(tmp_path, "card2", "0x1af4", "0x1050")  # virtio: ignored
    _sysfs_card(tmp_path, "card3", "0x10de", "0x2786", cls="0x040300")  # HDMI audio function: ignored
    (tmp_path / "drm" / "card1-DP-1").mkdir()
    gpus = hw_mod._linux_drm_gpus(tmp_path / "drm")
    assert [(g["vendor"], g["integrated"], g["vramBytes"]) for g in gpus] == [
        ("intel", True, 0), ("amd", False, 24 * GiB)]
    assert gpus[1]["name"] == "AMD graphics (0x744c)"
    assert hw_mod._linux_drm_gpus(tmp_path / "missing") == []


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def test_cache_round_trip(tmp_path):
    hw = rtx4070_hw()
    hw["recommendedBackend"] = "cuda"
    hw["detectedAt"] = "2026-12-04T05:00:00Z"
    p = tmp_path / "hardware.json"
    save_cache(p, hw)
    loaded = load_cached(p)
    assert loaded["gpus"][0]["name"] == "NVIDIA GeForce RTX 4070"
    assert loaded["ramBytes"] == hw["ramBytes"] and loaded["recommendedBackend"] == "cuda"
    assert summary(loaded) == summary(hw)


@pytest.mark.parametrize("content", ["", "not json", "[1,2]", "{}", '{"cpu": 5}'])
def test_cache_bad_files(tmp_path, content):
    p = tmp_path / "hardware.json"
    p.write_text(content)
    assert load_cached(p) is None
    assert load_cached(tmp_path / "missing.json") is None


def test_cache_sanitizes_types(tmp_path):
    p = tmp_path / "hardware.json"
    p.write_text(json.dumps({"cpu": "X", "ramBytes": "lots", "cores": True, "recommendedBackend": "warp",
                             "gpus": [None, {"name": "AMD Radeon RX 6800", "vendor": "ati", "vramBytes": 16 * GiB},
                                      {"vendor": "nvidia"}, "x"]}))
    hw = load_cached(p)
    assert hw["ramBytes"] == 0 and hw["cores"] == 0
    assert hw["gpus"] == [{"name": "AMD Radeon RX 6800", "vendor": "other", "vramBytes": 16 * GiB, "freeBytes": 0,
                           "driver": "", "cuda": "", "computeCap": "", "integrated": False}]
    assert hw["recommendedBackend"] == "cpu"


# ---------------------------------------------------------------------------
# detect()
# ---------------------------------------------------------------------------

FAKE_SMI = """#!/bin/sh
case "$1" in
  --query-gpu=name,memory.total,memory.free,driver_version,compute_cap)
    if [ -n "$OLD_DRIVER" ]; then echo 'Field "compute_cap" is not a valid field to query.'; exit 2; fi
    echo "NVIDIA GeForce RTX 4070, 12282, 11015, 581.57, 8.9"; exit 0;;
  --query-gpu=name,memory.total,memory.free,driver_version)
    echo "NVIDIA GeForce RTX 4070, 12282, 11015, 472.12"; exit 0;;
  "")
    printf '| NVIDIA-SMI 581.57    Driver Version: 581.57    CUDA Version: 13.0 |\\n'; exit 0;;
esac
exit 9
"""


# The same program for Windows, where a shell script can't run. (cmd splits %1 at commas and "=",
# so it looks at the whole command line instead.)
FAKE_SMI_CMD = """@echo off
setlocal
set "ARGS=%*"
if "%ARGS%"=="" goto header
echo %ARGS% | findstr /C:"compute_cap" >nul
if not errorlevel 1 goto current
echo %ARGS% | findstr /C:"driver_version" >nul
if not errorlevel 1 goto old
exit /b 9
:current
if defined OLD_DRIVER goto refused
echo NVIDIA GeForce RTX 4070, 12282, 11015, 581.57, 8.9
exit /b 0
:refused
echo Field "compute_cap" is not a valid field to query.
exit /b 2
:old
echo NVIDIA GeForce RTX 4070, 12282, 11015, 472.12
exit /b 0
:header
echo NVIDIA-SMI 581.57    Driver Version: 581.57    CUDA Version: 13.0
exit /b 0
"""

# (A loop inside cmd itself: a helper such as ping would outlive the kill and hold the output open.)
HANGING_SMI = "#!/bin/sh\nexec sleep 30\n"
HANGING_SMI_CMD = "@echo off\n:again\ngoto again\n"


def put_fake_smi(tmp_path, monkeypatch, script: str, script_cmd: str) -> Path:
    """Put a stand-in for nvidia-smi first on PATH and hide this machine's own graphics cards."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if sys.platform == "win32":
        exe = bin_dir / "nvidia-smi.cmd"
        exe.write_bytes(script_cmd.replace("\n", "\r\n").encode("ascii"))
        monkeypatch.setattr(hw_mod, "_win_display_adapters", lambda: [])
    else:
        exe = bin_dir / "nvidia-smi"
        exe.write_text(script)
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        monkeypatch.setattr(hw_mod, "_linux_drm_gpus", lambda root=None: [])
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    return exe


@pytest.fixture
def fake_smi(tmp_path, monkeypatch):
    return put_fake_smi(tmp_path, monkeypatch, FAKE_SMI, FAKE_SMI_CMD)


@pytest.mark.skipif(sys.platform == "win32", reason="exercises the Linux/macOS code path")
async def test_detect_on_this_machine():
    hw = await hw_mod.detect()
    assert hw["os"] == sys.platform
    assert hw["threads"] >= 1 and hw["cores"] >= 1
    assert hw["ramBytes"] > 0 and 0 < hw["ramFreeBytes"] <= hw["ramBytes"]
    assert isinstance(hw["gpus"], list)
    assert hw["recommendedBackend"] in ("cuda", "vulkan", "cpu")
    assert hw["detectedAt"].endswith("Z")
    assert isinstance(summary(hw), str) and summary(hw)


@pytest.mark.skipif(sys.platform == "darwin", reason="a Mac has no NVIDIA card or nvidia-smi, and adds its own Apple GPU")
async def test_detect_with_fake_nvidia_smi(fake_smi):
    assert os.path.normcase(hw_mod._find_nvidia_smi() or "") == os.path.normcase(str(fake_smi))
    hw = await hw_mod.detect()
    [g] = hw["gpus"]
    assert g["name"] == "NVIDIA GeForce RTX 4070" and g["cuda"] == "13.0" and g["computeCap"] == "8.9"
    assert g["vramBytes"] == 12282 * MiB
    assert hw["recommendedBackend"] == "cuda"


@pytest.mark.skipif(sys.platform == "darwin", reason="a Mac has no NVIDIA card or nvidia-smi, and adds its own Apple GPU")
async def test_detect_old_driver_retries_without_compute_cap(fake_smi, monkeypatch):
    monkeypatch.setenv("OLD_DRIVER", "1")
    hw = await hw_mod.detect()
    [g] = hw["gpus"]
    assert g["computeCap"] == "" and g["driver"] == "472.12" and g["cuda"] == "13.0"


@pytest.mark.skipif(sys.platform == "darwin", reason="a Mac has no NVIDIA card or nvidia-smi, and adds its own Apple GPU")
async def test_detect_survives_hanging_nvidia_smi(tmp_path, monkeypatch):
    put_fake_smi(tmp_path, monkeypatch, HANGING_SMI, HANGING_SMI_CMD)
    monkeypatch.setattr(hw_mod, "NVIDIA_SMI_TIMEOUT", 0.3 if sys.platform != "win32" else 1.0)
    t0 = time.monotonic()
    hw = await hw_mod.detect()
    assert time.monotonic() - t0 < 15
    assert hw["gpus"] == [] and hw["recommendedBackend"] == "cpu" and hw["ramBytes"] > 0


async def test_detect_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("registry exploded")

    async def smi_boom():
        raise OSError("no")

    monkeypatch.setattr(hw_mod, "_system_info", boom)
    monkeypatch.setattr(hw_mod, "_query_nvidia_smi", smi_boom)
    hw = await hw_mod.detect()
    assert hw["os"] == sys.platform and hw["gpus"] == [] and hw["recommendedBackend"] == "cpu"
    assert summary(hw) == "No graphics card"


@pytest.mark.skipif(sys.platform == "darwin", reason="a Mac has no NVIDIA card or nvidia-smi, and adds its own Apple GPU")
async def test_detect_combines_windows_style_results(monkeypatch):
    base = {"cpu": "AMD Ryzen 7 7800X3D 8-Core Processor", "cores": 8, "ramBytes": 32 * GiB, "ramFreeBytes": GiB,
            "gpus": gpus_from(REG_RTX4070, REG_BASIC)}
    monkeypatch.setattr(hw_mod, "_system_info", lambda: dict(base))

    async def smi():
        return parse_nvidia_smi_csv(SMI_RTX4070), "13.0", True

    monkeypatch.setattr(hw_mod, "_query_nvidia_smi", smi)
    hw = await hw_mod.detect()
    assert hw["cpu"] == base["cpu"] and hw["cores"] == 8
    assert summary(hw) == "NVIDIA GeForce RTX 4070 (12 GB) · 32 GB RAM"
    assert hw["recommendedBackend"] == "cuda"


def test_windows_system_info_skips_phantoms(monkeypatch):
    monkeypatch.setattr(hw_mod, "_win_memory", lambda: (32 * GiB, 16 * GiB))
    monkeypatch.setattr(hw_mod, "_win_cpu_name", lambda: "AMD Ryzen 7 5800X 8-Core Processor")
    monkeypatch.setattr(hw_mod, "_win_physical_cores", lambda: 8)
    monkeypatch.setattr(hw_mod, "_win_display_adapters",
                        lambda: [REG_RX7900XTX, {**REG_RTX4070, "key": "0001"}, REG_BASIC])
    monkeypatch.setattr(hw_mod, "_win_phantom_display_keys", lambda: {"0001"})
    info = hw_mod._system_info_windows()
    assert [g["name"] for g in info["gpus"]] == ["AMD Radeon RX 7900 XTX"]
    assert info["ramBytes"] == 32 * GiB and info["cores"] == 8


def test_windows_system_info_partial_failures(monkeypatch):
    def fail():
        raise OSError("access denied")

    for fn in ("_win_memory", "_win_cpu_name", "_win_physical_cores", "_win_display_adapters",
               "_win_phantom_display_keys"):
        monkeypatch.setattr(hw_mod, fn, fail)
    info = hw_mod._system_info_windows()
    assert info == {"cpu": "", "cores": 0, "ramBytes": 0, "ramFreeBytes": 0, "gpus": []}


class FakeRegistry:
    """A stand-in for the winreg module over a nested dict: a dict is a key, anything else a value."""

    HKEY_LOCAL_MACHINE = "HKLM"

    def __init__(self, tree: dict):
        self.tree = tree

    class _Key:
        def __init__(self, node: dict):
            self.node = node

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def OpenKey(self, parent, path):  # noqa: N802 - winreg's names
        node = self.tree if parent == self.HKEY_LOCAL_MACHINE else parent.node
        for part in path.split("\\"):
            node = node.get(part) if isinstance(node, dict) else None
            if not isinstance(node, dict):
                raise FileNotFoundError(2, "The system cannot find the file specified")
        return self._Key(node)

    def EnumKey(self, key, i):  # noqa: N802
        names = [k for k, v in key.node.items() if isinstance(v, dict)]
        if i >= len(names):
            raise OSError(259, "No more data is available")
        return names[i]

    def QueryValueEx(self, key, name):  # noqa: N802
        if name not in key.node or isinstance(key.node[name], dict):
            raise FileNotFoundError(2, "The system cannot find the file specified")
        return key.node[name], 1


def fake_windows_devices(monkeypatch, tree: dict, present: set[str]) -> None:
    """Make ``_win_phantom_display_keys`` read ``tree`` as HKLM; ``present`` are the device
    instance ids Windows finds in the machine now."""
    import ctypes

    class Locate:
        argtypes = restype = None

        def __call__(self, devinst, instance_id, flags):
            return 0 if instance_id in present else 0x0D  # CR_NO_SUCH_DEVNODE

    monkeypatch.setitem(sys.modules, "winreg", FakeRegistry(tree))
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: SimpleNamespace(CM_Locate_DevNodeW=Locate()),
                        raising=False)


def pci_tree(devices: dict) -> dict:
    node: dict = {}
    tree = node
    for part in hw_mod.PCI_ENUM_KEY.split("\\")[:-1]:
        node = node.setdefault(part, {})
    node["PCI"] = devices
    return tree


def test_a_graphics_card_that_was_taken_out_is_recognised(monkeypatch):
    guid = hw_mod.DISPLAY_CLASS_GUID
    devices = {
        "VEN_10DE&DEV_2786": {"3&1": {"ClassGUID": guid.upper(), "Driver": guid + "\\0001"}},
        "VEN_1002&DEV_744C": {"3&2": {"ClassGUID": guid, "Driver": guid + "\\0000"}},
        "VEN_8086&DEV_15F3": {"3&3": {"ClassGUID": "{4d36e972-e325-11ce-bfc1-08002be10318}",
                                      "Driver": "{4d36e972-e325-11ce-bfc1-08002be10318}\\0002"}},
        "VEN_8086&DEV_0000": {"3&4": {}},  # no values at all
    }
    fake_windows_devices(monkeypatch, pci_tree(devices), present={"PCI\\VEN_1002&DEV_744C\\3&2"})
    assert hw_mod._win_phantom_display_keys() == {"0001"}


def test_a_pc_without_a_pci_bus_has_no_removed_graphics_cards(monkeypatch, caplog):
    """Some virtual machines have no HKLM\\...\\Enum\\PCI key at all. That is not a failed read."""
    tree = pci_tree({})
    node = tree
    for part in hw_mod.PCI_ENUM_KEY.split("\\")[:-1]:
        node = node[part]
    del node["PCI"]
    fake_windows_devices(monkeypatch, tree, present=set())
    assert hw_mod._win_phantom_display_keys() == set()
    for fn, value in (("_win_memory", (16 * GiB, 8 * GiB)), ("_win_cpu_name", "CPU"),
                      ("_win_physical_cores", 4), ("_win_display_adapters", [REG_RX7900XTX])):
        monkeypatch.setattr(hw_mod, fn, lambda value=value: value)
    with caplog.at_level(logging.INFO, logger=hw_mod.log.name):
        info = hw_mod._system_info_windows()
    assert [g["name"] for g in info["gpus"]] == ["AMD Radeon RX 7900 XTX"]
    assert [r.getMessage() for r in caplog.records if "could not" in r.getMessage()] == []


# ---------------------------------------------------------------------------
# On Windows itself: what Architect reads from this PC (the rest of this file feeds
# the Windows code made-up values, which would also pass if a read always failed)
# ---------------------------------------------------------------------------

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="reads this Windows PC")


@windows_only
def test_windows_memory_is_read():
    total, free = hw_mod._win_memory()
    assert total >= GiB and 0 < free <= total


@windows_only
def test_windows_processor_is_read():
    assert hw_mod._win_cpu_name().strip()
    cores = hw_mod._win_physical_cores()
    assert 1 <= cores <= (os.cpu_count() or 1)


@windows_only
def test_windows_graphics_cards_are_read():
    adapters = hw_mod._win_display_adapters()
    assert isinstance(adapters, list)
    for vals in adapters:
        assert isinstance(vals, dict) and len(vals["key"]) == 4
        gpu = gpu_from_class_values(vals)  # (None for a virtual adapter)
        assert gpu is None or gpu["name"]
    phantoms = hw_mod._win_phantom_display_keys()
    assert isinstance(phantoms, set) and all(len(key) == 4 for key in phantoms)


@windows_only
async def test_detect_on_windows_reads_every_part(caplog):
    with caplog.at_level(logging.INFO, logger=hw_mod.log.name):
        hw = await hw_mod.detect()
    assert hw["os"] == "win32" and hw["cpu"]
    assert hw["cores"] >= 1 and hw["threads"] >= hw["cores"]
    assert hw["ramBytes"] >= GiB and 0 < hw["ramFreeBytes"] <= hw["ramBytes"]
    assert isinstance(hw["gpus"], list) and hw["recommendedBackend"] in ("cuda", "vulkan", "cpu")
    assert isinstance(summary(hw), str) and summary(hw)
    failed = [r.getMessage() for r in caplog.records if "could not" in r.getMessage()]
    assert failed == []
