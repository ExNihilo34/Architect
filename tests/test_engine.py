"""Tests for architect.engine: release/asset selection, downloads with resume,
safe unpacking, install/rollback, installed builds, and llama-server probing.

A local aiohttp server fakes the GitHub releases API and serves zips built
here, each holding a fake ``llama-server`` shell script."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import re
import stat
import sys
import tarfile
import time
import zipfile
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from architect import engine
from architect.engine import (
    Asset, Installer, Release, backends_for, find_existing, list_devices, select_assets,
    server_binary_name, supports_router, vc_runtime_ok, version,
)
from architect.hardware import GiB
from architect.schema import UserError

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="fake llama-server is a shell script")

# ---------------------------------------------------------------------------
# Hardware fixtures
# ---------------------------------------------------------------------------


def nv(cc: str = "8.9", cuda: str = "13.0", name: str = "NVIDIA GeForce RTX 4070", vram: int = 12 * GiB) -> dict:
    return {"name": name, "vendor": "nvidia", "vramBytes": vram, "computeCap": cc, "cuda": cuda,
            "driver": "581.57", "integrated": False}


def hw(*gpus: dict, os_name: str = "win32") -> dict:
    return {"os": os_name, "cpu": "AMD Ryzen 7 5800X", "ramBytes": 32 * GiB, "gpus": list(gpus)}


AMD = {"name": "AMD Radeon RX 7900 XTX", "vendor": "amd", "vramBytes": 24 * GiB, "integrated": False}
ARC = {"name": "Intel(R) Arc(TM) A770 Graphics", "vendor": "intel", "vramBytes": 16 * GiB, "integrated": False}
UHD = {"name": "Intel(R) UHD Graphics 770", "vendor": "intel", "vramBytes": 128 * 1024 ** 2, "integrated": True}

B12939 = [
    "llama-b12939-bin-win-cpu-x64.zip", "llama-b12939-bin-win-cpu-arm64.zip",
    "llama-b12939-bin-win-cuda-12.4-x64.zip", "cudart-llama-bin-win-cuda-12.4-x64.zip",
    "llama-b12939-bin-win-cuda-13.5-x64.zip", "cudart-llama-bin-win-cuda-13.5-x64.zip",
    "llama-b12939-bin-win-cuda-13.5-arm64.zip", "cudart-llama-bin-win-cuda-13.5-arm64.zip",
    "llama-b12939-bin-win-vulkan-x64.zip", "llama-b12939-bin-win-vulkan-arm64.zip",
    "llama-b12939-bin-win-rocm-10.0-x64.zip", "llama-b12939-bin-win-sycl-x64.zip",
    "llama-b12939-bin-win-openvino-2026.4.1-x64.zip", "llama-b12939-bin-win-opencl-adreno-arm64.zip",
    "llama-b12939-bin-ubuntu-x64.zip", "llama-b12939-bin-ubuntu-x64.tar.gz",
    "llama-b12939-bin-ubuntu-vulkan-x64.tar.gz", "llama-b12939-bin-ubuntu-arm64.tar.gz",
    "llama-b12939-bin-macos-arm64.tar.gz", "llama-b12939-bin-macos-x64.tar.gz",
    "llama-b12939-xcframework.zip", "llama-b12939-ui.tar.gz",
]


def release(names: list[str], tag: str = "b12939") -> Release:
    return Release(tag, "2026-12-03T05:00:00Z",
                   [Asset(n, f"https://example.invalid/{n}", 1000 + i) for i, n in enumerate(names)])


def names(assets: list[Asset]) -> list[str]:
    return [a.name for a in assets]


# ---------------------------------------------------------------------------
# select_assets: every backend and CUDA/driver combination
# ---------------------------------------------------------------------------

C124 = ["llama-b12939-bin-win-cuda-12.4-x64.zip", "cudart-llama-bin-win-cuda-12.4-x64.zip"]
C135 = ["llama-b12939-bin-win-cuda-13.5-x64.zip", "cudart-llama-bin-win-cuda-13.5-x64.zip"]


@pytest.mark.parametrize("gpus,expected,why", [
    ([nv("8.9", "13.0")], C135, "RTX 40 + R580 driver: 13.5 has native sm_89 (minor-version compatibility)"),
    ([nv("12.0", "13.0", "NVIDIA GeForce RTX 5090")], C135, "RTX 50: 13.5 has native sm_120"),
    ([nv("8.6", "13.0", "NVIDIA GeForce RTX 3060 Laptop GPU")], C135, "RTX 30 + R580"),
    ([nv("7.5", "13.0", "NVIDIA GeForce RTX 2080")], C124, "Turing is PTX-only in 13.5: needs driver >= 13.5"),
    ([nv("7.5", "13.5", "NVIDIA GeForce RTX 2080")], C135, "driver new enough to JIT the PTX"),
    ([nv("7.5", "13.6", "NVIDIA GeForce RTX 2080")], C135, "newer driver"),
    ([nv("6.1", "13.0", "NVIDIA GeForce GTX 1080")], C124, "Pascal: CUDA 13 dropped it"),
    ([nv("6.1", "12.4", "NVIDIA GeForce GTX 1080")], C124, "exact match"),
    ([nv("8.6", "12.2")], C124, "Ampere on a 12.2 driver: minor-version compatibility (native sm_86)"),
    ([nv("8.9", "12.8")], C124, "driver below 13.0"),
    ([nv("12.0", "12.8", "NVIDIA GeForce RTX 5090")], C124, "driver below 13.0 (12.4 JITs compute_90)"),
    ([nv("", "")], C124, "unknown driver -> highest 12.x"),
    ([nv("", "13.0")], C124, "unknown compute capability -> no CUDA 13"),
    ([], C124, "no NVIDIA GPU detected at all"),
    ([nv("8.9", "13.0", "NVIDIA GeForce RTX 4090"), nv("6.1", "13.0", "NVIDIA GeForce GTX 1080")], C124,
     "the oldest GPU decides"),
])
def test_select_cuda(gpus, expected, why):
    assets, label = select_assets(release(B12939), "cuda", hw(*gpus), "win32", "AMD64")
    assert names(assets) == expected, why
    assert label == ("CUDA 13.5" if expected == C135 else "CUDA 12.4")


def test_select_cuda_highest_exact_match_wins():
    rel = release(["llama-b1-bin-win-cuda-12.4-x64.zip", "cudart-llama-bin-win-cuda-12.4-x64.zip",
                   "llama-b1-bin-win-cuda-13.4-x64.zip", "cudart-llama-bin-win-cuda-13.4-x64.zip",
                   "llama-b1-bin-win-cuda-13.5-x64.zip", "cudart-llama-bin-win-cuda-13.5-x64.zip"], "b1")
    assets, label = select_assets(rel, "cuda", hw(nv("7.5", "13.4")), "win32", "AMD64")
    assert label == "CUDA 13.4" and names(assets)[1] == "cudart-llama-bin-win-cuda-13.4-x64.zip"


def test_select_cuda_only_12x_in_release():
    rel = release(C124)
    assets, _ = select_assets(rel, "cuda", hw(nv("8.9", "13.0")), "win32", "AMD64")
    assert names(assets) == C124


@pytest.mark.parametrize("gpu", [nv("6.1", "12.2", "NVIDIA GeForce GTX 1080"), nv("8.6", "11.8")])
def test_select_cuda_driver_too_old(gpu):
    with pytest.raises(UserError, match="driver .* too old"):
        select_assets(release(B12939), "cuda", hw(gpu), "win32", "AMD64")


def test_select_cuda_arm64_and_missing_cudart():
    assets, label = select_assets(release(B12939), "cuda", hw(nv()), "win32", "ARM64")
    assert names(assets) == ["llama-b12939-bin-win-cuda-13.5-arm64.zip", "cudart-llama-bin-win-cuda-13.5-arm64.zip"]
    no_cudart = release([n for n in B12939 if not n.startswith("cudart-")])
    with pytest.raises(UserError, match="CUDA runtime"):
        select_assets(no_cudart, "cuda", hw(nv()), "win32", "AMD64")


@pytest.mark.parametrize("backend,machine,expected,label", [
    ("vulkan", "AMD64", "llama-b12939-bin-win-vulkan-x64.zip", "Vulkan"),
    ("vulkan", "ARM64", "llama-b12939-bin-win-vulkan-arm64.zip", "Vulkan"),
    ("cpu", "AMD64", "llama-b12939-bin-win-cpu-x64.zip", "CPU"),
    ("cpu", "ARM64", "llama-b12939-bin-win-cpu-arm64.zip", "CPU"),
    ("hip", "AMD64", "llama-b12939-bin-win-rocm-10.0-x64.zip", "AMD ROCm 10.0"),
    ("sycl", "AMD64", "llama-b12939-bin-win-sycl-x64.zip", "Intel SYCL"),
    ("Vulkan", "x86_64", "llama-b12939-bin-win-vulkan-x64.zip", "Vulkan"),
])
def test_select_other_backends(backend, machine, expected, label):
    assets, got_label = select_assets(release(B12939), backend, hw(), "win32", machine)
    assert names(assets) == [expected] and got_label == label


@pytest.mark.parametrize("gpus,expected", [
    ([nv("8.9", "13.0")], C135),
    ([AMD], ["llama-b12939-bin-win-vulkan-x64.zip"]),
    ([ARC, UHD], ["llama-b12939-bin-win-vulkan-x64.zip"]),
    ([UHD], ["llama-b12939-bin-win-cpu-x64.zip"]),
    ([], ["llama-b12939-bin-win-cpu-x64.zip"]),
    ([nv("6.1", "12.2", "NVIDIA GeForce GTX 1080")], ["llama-b12939-bin-win-vulkan-x64.zip"]),  # driver too old
])
def test_select_auto(gpus, expected):
    assets, _ = select_assets(release(B12939), "auto", hw(*gpus), "win32", "AMD64")
    assert names(assets) == expected


@pytest.mark.parametrize("backend,platform,machine,match", [
    ("hip", "win32", "ARM64", "no AMD ROCm build"),
    ("sycl", "win32", "ARM64", "no Intel SYCL build"),
    ("metal", "win32", "AMD64", "Unknown llama.cpp build type"),
    ("cpu", "freebsd13", "amd64", "operating system"),
    ("cpu", "win32", "i686", "kind of processor"),
    ("cuda", "linux", "x86_64", "no CUDA build"),
])
def test_select_errors(backend, platform, machine, match):
    with pytest.raises(UserError, match=match):
        select_assets(release(B12939), backend, hw(nv()), platform, machine)


def test_select_linux_and_macos():
    rel = release(B12939)
    assert names(select_assets(rel, "cpu", hw(), "linux", "x86_64")[0]) == ["llama-b12939-bin-ubuntu-x64.tar.gz"]
    assert names(select_assets(rel, "vulkan", hw(), "linux", "x86_64")[0]) == [
        "llama-b12939-bin-ubuntu-vulkan-x64.tar.gz"]
    assert names(select_assets(rel, "cpu", hw(), "linux", "aarch64")[0]) == ["llama-b12939-bin-ubuntu-arm64.tar.gz"]
    assets, _ = select_assets(rel, "auto", hw(nv(), os_name="linux"), "linux", "x86_64")
    assert names(assets) == ["llama-b12939-bin-ubuntu-vulkan-x64.tar.gz"]  # no Linux CUDA build: Vulkan
    assets, label = select_assets(rel, "auto", hw(os_name="darwin"), "darwin", "arm64")
    assert names(assets) == ["llama-b12939-bin-macos-arm64.tar.gz"] and label == "Metal"
    assert names(select_assets(rel, "cpu", hw(), "darwin", "x86_64")[0]) == ["llama-b12939-bin-macos-x64.tar.gz"]


def test_select_old_asset_names():
    rel = release(["llama-b5000-bin-win-cuda-cu12.4-x64.zip", "cudart-llama-bin-win-cu12.4-x64.zip",
                   "llama-b5000-bin-win-hip-radeon-x64.zip", "llama-b5000-bin-win-avx2-x64.zip",
                   "llama-b5000-bin-win-vulkan-x64.zip"], "b5000")
    assets, label = select_assets(rel, "cuda", hw(nv("8.9", "12.8")), "win32", "AMD64")
    assert names(assets) == ["llama-b5000-bin-win-cuda-cu12.4-x64.zip", "cudart-llama-bin-win-cu12.4-x64.zip"]
    assert label == "CUDA 12.4"
    assets, label = select_assets(rel, "hip", hw(AMD), "win32", "AMD64")
    assert names(assets) == ["llama-b5000-bin-win-hip-radeon-x64.zip"] and label == "AMD ROCm"
    with pytest.raises(UserError):
        select_assets(rel, "cpu", hw(), "win32", "AMD64")  # avx2-only builds are not offered


def test_backends_for():
    assert backends_for(hw(nv())) == ["cuda", "vulkan", "cpu"]
    assert backends_for(hw(AMD)) == ["vulkan", "hip", "cpu"]
    assert backends_for(hw(ARC)) == ["vulkan", "sycl", "cpu"]
    assert backends_for(hw(UHD)) == ["cpu", "vulkan"]
    assert backends_for(hw()) == ["cpu"]
    assert backends_for(hw(nv(), AMD)) == ["cuda", "vulkan", "hip", "cpu"]
    assert backends_for(hw(AMD, os_name="linux")) == ["vulkan", "cpu"]
    assert backends_for(hw(nv(), os_name="darwin")) == ["cpu"]
    assert backends_for({}) == (["cpu"])


# ---------------------------------------------------------------------------
# Picking the release
# ---------------------------------------------------------------------------


def api_release(tag, asset_names, draft=False, prerelease=True):
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease, "published_at": "2026-12-03T05:00:00Z",
            "assets": [{"name": n, "size": 10, "browser_download_url": f"https://example.invalid/{tag}/{n}",
                        "digest": "sha256:" + "0" * 64} for n in asset_names]}


def test_pick_release():
    data = [
        api_release("v1.1.0", ["nightly-tag.txt"], prerelease=False),
        api_release("b12941", ["llama-b12941-bin-ubuntu-x64.tar.gz"]),
        api_release("b12940", ["llama-b12940-bin-win-cpu-x64.zip"], draft=True),
        api_release("b12938", ["llama-b12938-bin-win-cpu-x64.zip"]),
        api_release("b12939", ["llama-b12939-bin-win-cpu-x64.zip", "llama-b12939-ui.tar.gz"]),
        {"tag_name": None}, "junk", {"tag_name": "b99999", "assets": "nope"},
    ]
    rel = engine.pick_release(data, "win32", "AMD64")
    assert rel.tag == "b12939" and rel.published_at == "2026-12-03T05:00:00Z"
    assert rel.assets[0] == Asset("llama-b12939-bin-win-cpu-x64.zip",
                                  "https://example.invalid/b12939/llama-b12939-bin-win-cpu-x64.zip", 10,
                                  "sha256:" + "0" * 64)
    assert engine.pick_release(data, "linux", "x86_64").tag == "b12941"
    with pytest.raises(UserError, match="couldn't find a llama.cpp download"):
        engine.pick_release(data, "win32", "ARM64")
    with pytest.raises(UserError, match="couldn't read"):
        engine.pick_release({"message": "nope"}, "win32", "AMD64")
    with pytest.raises(UserError):
        engine.pick_release([api_release("v1.1.0", ["nightly-tag.txt"])], "win32", "AMD64")


def test_pick_release_ignores_assets_still_uploading():
    # GitHub publishes a nightly first and uploads its files one by one for several minutes.
    data = [api_release("b12940", ["llama-b12940-bin-win-cpu-x64.zip", "llama-b12940-bin-win-cuda-12.4-x64.zip",
                                   "llama-b12940-bin-win-vulkan-x64.zip", "llama-b12940-bin-win-sycl-x64.zip"]),
            api_release("b12939", B12939)]
    data[0]["assets"][1]["state"] = "starter"  # being uploaded right now
    data[0]["assets"][2]["state"] = "open"
    data[0]["assets"][3]["size"] = 0
    for a in data[1]["assets"] + data[0]["assets"][:1]:
        a["state"] = "uploaded"
    rel = engine.pick_release(data, "win32", "AMD64")
    assert rel.tag == "b12940" and names(rel.assets) == ["llama-b12940-bin-win-cpu-x64.zip"]
    assert [r.tag for r in rel.older] == ["b12939"]
    # A release whose only Windows build is still uploading doesn't count at all.
    data[0]["assets"][0]["state"] = "starter"
    rel = engine.pick_release(data, "win32", "AMD64")
    assert rel.tag == "b12939" and rel.older == []


def _mid_upload() -> Release:
    """b12940 is being published: only the CUDA runtimes and the CPU zip are up so far."""
    rel = release(["cudart-llama-bin-win-cuda-12.4-x64.zip", "cudart-llama-bin-win-cuda-13.5-x64.zip",
                   "llama-b12940-bin-win-cpu-x64.zip"], "b12940")
    rel.older = [release(B12939), release([n.replace("b12939", "b12938") for n in B12939], "b12938")]
    return rel


@pytest.mark.parametrize("backend,gpus,tag,expected", [
    ("auto", [nv("8.9", "13.0")], "b12939", C135),  # not the CPU build of b12940
    ("cuda", [nv("8.9", "13.0")], "b12939", C135),  # not "b12940 has no CUDA build"
    ("auto", [AMD], "b12939", ["llama-b12939-bin-win-vulkan-x64.zip"]),
    ("auto", [], "b12940", ["llama-b12940-bin-win-cpu-x64.zip"]),  # the CPU build is complete
])
def test_plan_uses_an_older_release_while_the_newest_is_uploading(backend, gpus, tag, expected):
    first = engine._plan([_mid_upload(), *_mid_upload().older], backend, hw(*gpus), "win32", "AMD64")[0]
    assert first.rel.tag == tag and names(first.assets) == expected


def test_plan_gpu_fallbacks():
    rels = [release(B12939)]
    plan = engine._plan(rels, "auto", hw(nv("8.9", "13.0")), "win32", "AMD64")
    assert [c.label for c in plan] == ["CUDA 13.5", "CUDA 12.4", "Vulkan", "CPU"]
    assert names(plan[1].assets) == C124
    assert [c.label for c in engine._plan(rels, "cuda", hw(nv("8.9", "13.0")), "win32", "AMD64")] == [
        "CUDA 13.5", "CUDA 12.4"]  # chosen by hand: no other build types
    assert [c.label for c in engine._plan(rels, "auto", hw(nv("", "")), "win32", "AMD64")] == [
        "CUDA 12.4", "Vulkan", "CPU"]  # unknown driver: never CUDA 13
    assert [c.label for c in engine._plan(rels, "auto", hw(AMD), "win32", "AMD64")] == ["Vulkan", "CPU"]
    assert [c.label for c in engine._plan(rels, "hip", hw(AMD), "win32", "AMD64")] == ["AMD ROCm 10.0"]
    assert [c.label for c in engine._plan(rels, "auto", hw(), "win32", "AMD64")] == ["CPU"]


def test_github_errors():
    e = engine._github_error(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + 600)})
    assert e.status == 429 and "about 10 minutes" in e.message
    e = engine._github_error(429, {"Retry-After": "30"})
    assert e.status == 429 and "in a minute or two" in e.message
    assert "about an hour" in engine._github_error(429, {}).message
    assert "HTTP 403" in engine._github_error(403, {}).message
    assert "HTTP 404" in engine._github_error(404, {}).message
    assert "HTTP 500" in engine._github_error(500, {}).message


# ---------------------------------------------------------------------------
# Fake GitHub
# ---------------------------------------------------------------------------


def fake_server_script(build: str = "100", version_exit: int = 0, print_version: bool = True,
                       devices: str = "CPU: Test CPU (16384 MiB, 8192 MiB free)", router: bool = True) -> bytes:
    version_line = f'echo "version: {build} (test)"; ' if print_version else 'echo "error: something broke"; '
    help_line = "echo '  --models-preset PATH   presets INI'; " if router else ""
    return (
        "#!/bin/sh\n"
        'case "$1" in\n'
        f'  --version) echo "load_backend: loaded CPU backend"; {version_line}echo "built with cc"; exit {version_exit};;\n'
        f"  --list-devices) printf 'Available devices:\\n  {devices}\\n'; exit 0;;\n"
        f'  --help) echo "usage: llama-server [options]"; {help_line}exit 0;;\n'
        "esac\nexit 1\n"
    ).encode()


def make_zip(files: dict[str, bytes | tuple[bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            mode = 0o644
            if isinstance(content, tuple):
                content, mode = content
            info = zipfile.ZipInfo(name, date_time=(2026, 12, 3, 0, 0, 0))
            info.external_attr = (stat.S_IFREG | mode) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, content)
    return buf.getvalue()


def make_tar(entries: list[tuple[str, str, bytes | str, int]]) -> bytes:
    """entries: (kind 'file'|'dir'|'sym', name, data-or-link-target, mode)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for kind, name, data, mode in entries:
            ti = tarfile.TarInfo(name)
            ti.mode = mode
            ti.mtime = 1_700_000_000
            if kind == "dir":
                ti.type = tarfile.DIRTYPE
                tf.addfile(ti)
            elif kind == "sym":
                ti.type = tarfile.SYMTYPE
                ti.linkname = str(data)
                tf.addfile(ti)
            else:
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


PADDING = os.urandom(300_000)  # incompressible, so downloads are big enough to interrupt


RTX_CUDA = "CUDA0: NVIDIA GeForce RTX 4070 (12281 MiB, 11000 MiB free)"
RTX_VULKAN = "Vulkan0: NVIDIA GeForce RTX 4070 (12281 MiB, 11000 MiB free)"


def cpu_zip(build: str = "100", top: str = "", **script_kw) -> bytes:
    return make_zip({f"{top}llama-server": (fake_server_script(build, **script_kw), 0o755),
                     f"{top}libggml-base.so": b"\x7fELF fake library",
                     f"{top}padding.bin": PADDING})


class FakeGitHub:
    def __init__(self) -> None:
        self.base = ""
        self.files: dict[str, bytes] = {}
        self.releases: list[dict] = []
        self.requests: list[tuple[str, str | None]] = []
        self.download_auth: list[str | None] = []  # the Authorization header of each download
        self.api_calls: list[dict[str, str]] = []
        self.api_status = 200
        self.api_body: bytes | None = None
        self.api_headers: dict[str, str] = {}
        self.ignore_range: set[str] = set()
        self.cut_once: set[str] = set()
        self.status: dict[str, int] = {}

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/repos/{owner}/{repo}/releases", self.list_releases)
        app.router.add_get("/dl/{tag}/{name}", self.download)
        return app

    def add_release(self, tag: str, files: dict[str, bytes], *, sizes: dict[str, int] | None = None,
                    digests: dict[str, str] | None = None, states: dict[str, str] | None = None) -> None:
        assets = []
        for name, data in files.items():
            self.files[f"{tag}/{name}"] = data
            assets.append({"name": name, "size": (sizes or {}).get(name, len(data)),
                           "state": (states or {}).get(name, "uploaded"),
                           "browser_download_url": f"{self.base}/dl/{tag}/{name}",
                           "digest": (digests or {}).get(name, "sha256:" + hashlib.sha256(data).hexdigest())})
        self.releases.insert(0, {"tag_name": tag, "draft": False, "prerelease": True,
                                 "published_at": "2026-12-03T05:00:00Z", "assets": assets})

    async def list_releases(self, request: web.Request) -> web.StreamResponse:
        self.api_calls.append({"path": request.path_qs, **dict(request.headers)})
        if self.api_body is not None:
            return web.Response(body=self.api_body, content_type="application/json")
        if self.api_status != 200:
            return web.json_response({"message": "API rate limit exceeded"}, status=self.api_status,
                                     headers=self.api_headers)
        return web.json_response(self.releases)

    async def download(self, request: web.Request) -> web.StreamResponse:
        key = f"{request.match_info['tag']}/{request.match_info['name']}"
        rng = request.headers.get("Range")
        self.requests.append((request.match_info["name"], rng))
        self.download_auth.append(request.headers.get("Authorization"))
        if key in self.status:
            return web.Response(status=self.status[key])
        data = self.files.get(key)
        if data is None:
            return web.Response(status=404)
        start, status, headers = 0, 200, {}
        if rng and key not in self.ignore_range:
            m = re.fullmatch(r"bytes=(\d+)-", rng)
            assert m, rng
            start = int(m.group(1))
            if start >= len(data):
                return web.Response(status=416, headers={"Content-Range": f"bytes */{len(data)}"})
            status = 206
            headers["Content-Range"] = f"bytes {start}-{len(data) - 1}/{len(data)}"
        body = data[start:]
        resp = web.StreamResponse(status=status, headers=headers)
        resp.content_length = len(body)
        await resp.prepare(request)
        if key in self.cut_once:  # simulate a dropped connection half way
            self.cut_once.discard(key)
            await resp.write(body[: len(body) // 2])
            await asyncio.sleep(0.2)  # let the client store what it got, then drop the line
            request.transport.close()
            return resp
        await resp.write(body)
        await resp.write_eof()
        return resp


@pytest.fixture
async def gh():
    fake = FakeGitHub()
    server = TestServer(fake.app())
    await server.start_server()
    fake.base = str(server.make_url("")).rstrip("/")
    try:
        yield fake
    finally:
        await server.close()


def make_installer(tmp_path: Path, gh: FakeGitHub, platform: str = "linux", machine: str = "x86_64") -> Installer:
    inst = Installer(tmp_path / "engine", tmp_path / "tmp", session_factory=aiohttp.ClientSession,
                     api_base=gh.base, platform=platform, machine=machine)
    inst.retry_delay = 0
    return inst


class Progress:
    def __init__(self) -> None:
        self.calls: list[tuple[int, int, str]] = []

    def __call__(self, done: int, total: int, msg: str) -> None:
        self.calls.append((done, total, msg))


# ---------------------------------------------------------------------------
# latest()
# ---------------------------------------------------------------------------


async def test_latest_picks_newest_nightly_with_binaries(tmp_path, gh):
    gh.add_release("b100", {"llama-b100-bin-ubuntu-x64.zip": b"x"})
    gh.add_release("b101", {"llama-b101-bin-win-cpu-x64.zip": b"x"})  # no Linux build
    gh.releases.insert(0, {"tag_name": "v1.1.0", "assets": [{"name": "nightly-tag.txt", "size": 6,
                                                            "browser_download_url": gh.base + "/x"}]})
    rel = await make_installer(tmp_path, gh).latest()
    assert rel.tag == "b100" and rel.assets[0].url.endswith("/dl/b100/llama-b100-bin-ubuntu-x64.zip")
    call = gh.api_calls[0]
    assert call["path"] == "/repos/ggml-org/llama.cpp/releases?per_page=15"
    assert call["User-Agent"].startswith("Architect/") and call["Accept"] == "application/vnd.github+json"
    assert (await make_installer(tmp_path, gh, platform="win32", machine="AMD64").latest()).tag == "b101"
    # Automatic updates look further back (for a build that has been out for a day).
    await make_installer(tmp_path, gh).latest(40)
    assert gh.api_calls[-1]["path"] == "/repos/ggml-org/llama.cpp/releases?per_page=40"
    await make_installer(tmp_path, gh).latest(500)
    assert gh.api_calls[-1]["path"] == "/repos/ggml-org/llama.cpp/releases?per_page=100"  # GitHub's limit


def test_settled_release_is_the_newest_that_has_been_out_long_enough():
    t = engine.iso_seconds
    assert t("2026-12-10T08:15:00Z") == 1796890500.0
    assert t("") == t("yesterday") == t(None) == 0.0  # type: ignore[arg-type]
    newest = Release("b300", "2026-12-11T09:00:00Z", [])
    newest.older = [Release("b290", "2026-12-10T07:00:00Z", []), Release("b280", "2026-12-09T07:00:00Z", []),
                    Release("b270", "", [])]
    rel = engine.settled_release(newest, t("2026-12-11T08:00:00Z"))
    assert rel is not None and rel.tag == "b290" and [r.tag for r in rel.older] == ["b280", "b270"]
    assert engine.settled_release(newest, t("2026-12-12T00:00:00Z")).tag == "b300"  # type: ignore[union-attr]
    assert engine.settled_release(newest, t("2026-12-01T00:00:00Z")) is None  # all too new (b270 has no date)


async def test_latest_rate_limited(tmp_path, gh):
    gh.api_status = 403
    gh.api_headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + 1200)}
    with pytest.raises(UserError, match="limit") as ei:
        await make_installer(tmp_path, gh).latest()
    assert ei.value.status == 429 and "about 20 minutes" in ei.value.message
    gh.api_status, gh.api_headers = 429, {}
    with pytest.raises(UserError, match="limit"):
        await make_installer(tmp_path, gh).latest()
    gh.api_status = 502
    with pytest.raises(UserError, match="HTTP 502"):
        await make_installer(tmp_path, gh).latest()


async def test_latest_bad_json_and_no_builds(tmp_path, gh):
    gh.api_body = b"<html>not json"
    with pytest.raises(UserError, match="couldn't read"):
        await make_installer(tmp_path, gh).latest()
    gh.api_body = None
    with pytest.raises(UserError, match="couldn't find"):
        await make_installer(tmp_path, gh).latest()


async def test_latest_offline(tmp_path, unused_tcp_port):
    inst = Installer(tmp_path / "e", tmp_path / "t", session_factory=aiohttp.ClientSession,
                     api_base=f"http://127.0.0.1:{unused_tcp_port}", platform="linux", machine="x86_64")
    with pytest.raises(UserError, match="internet connection") as ei:
        await inst.latest()
    assert ei.value.status == 503


TOKEN = "ghp_test0123456789secret"


@posix_only
async def test_github_token_goes_only_to_the_releases_api(tmp_path, gh, monkeypatch):
    monkeypatch.setenv(engine.GITHUB_TOKEN_ENV, f"  {TOKEN}\n")
    gh.add_release("b100", {"llama-b100-bin-ubuntu-x64.zip": cpu_zip("100")})
    inst = make_installer(tmp_path, gh)
    rel = await inst.latest()
    assert gh.api_calls[0]["Authorization"] == f"Bearer {TOKEN}"
    await inst.install(rel, "cpu", hw())
    assert gh.download_auth == [None]  # downloads never carry it


@pytest.mark.parametrize("value", [None, "", "   "])
async def test_no_github_token_no_authorization_header(tmp_path, gh, monkeypatch, value):
    if value is None:
        monkeypatch.delenv(engine.GITHUB_TOKEN_ENV, raising=False)
    else:
        monkeypatch.setenv(engine.GITHUB_TOKEN_ENV, value)
    gh.add_release("b100", {"llama-b100-bin-ubuntu-x64.zip": b"x"})
    await make_installer(tmp_path, gh).latest()
    assert "Authorization" not in gh.api_calls[0]


class _LeakySession:
    """A session whose request fails with an aiohttp error whose repr() includes the request
    headers (as TooManyRedirects does)."""

    async def __aenter__(self) -> _LeakySession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def get(self, url: str, headers: dict[str, str], **kw: object) -> object:
        from multidict import CIMultiDict, CIMultiDictProxy
        from yarl import URL
        info = aiohttp.RequestInfo(URL(url), "GET", CIMultiDictProxy(CIMultiDict(headers)), URL(url))
        raise aiohttp.TooManyRedirects(info, ())


async def test_github_token_stays_out_of_errors_and_logs(tmp_path, gh, monkeypatch, caplog):
    caplog.set_level("DEBUG", logger="architect.engine")
    monkeypatch.setenv(engine.GITHUB_TOKEN_ENV, TOKEN)
    gh.api_status = 403
    gh.api_headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + 60)}
    with pytest.raises(UserError) as ei:
        await make_installer(tmp_path, gh).latest()
    assert TOKEN not in ei.value.message
    inst = Installer(tmp_path / "e", tmp_path / "t", session_factory=_LeakySession, api_base="http://127.0.0.1:9",
                     platform="linux", machine="x86_64")
    with pytest.raises(aiohttp.TooManyRedirects) as trap:
        _LeakySession().get("http://x/", {"Authorization": TOKEN})
    assert TOKEN in repr(trap.value)  # the trap works
    with pytest.raises(UserError, match="internet connection") as ei:
        await inst.latest()
    assert TOKEN not in ei.value.message and TOKEN not in str(ei.value.__cause__)
    assert "release check failed: TooManyRedirects" in caplog.text and TOKEN not in caplog.text


# ---------------------------------------------------------------------------
# install()
# ---------------------------------------------------------------------------


@posix_only
async def test_install_cpu_flattens_and_reports_progress(tmp_path, gh):
    gh.add_release("b100", {"llama-b100-bin-ubuntu-x64.zip": cpu_zip("100", top="llama-b100/")})
    inst = make_installer(tmp_path, gh)
    progress = Progress()
    result = await inst.install(await inst.latest(), "cpu", hw(), progress)
    assert result.tag == "b100" and result.backend == "cpu"
    assert result.dir == tmp_path / "engine" / "b100-cpu"
    assert result.server_path == result.dir / "llama-server"
    assert os.access(result.server_path, os.X_OK)
    assert (result.dir / "libggml-base.so").read_bytes() == b"\x7fELF fake library"
    assert sorted(p.name for p in (tmp_path / "engine").iterdir()) == ["b100-cpu"]
    assert list((tmp_path / "tmp").iterdir()) == []  # downloads cleaned up
    msgs = [m for _, _, m in progress.calls]
    assert any(re.fullmatch(r"Downloading llama\.cpp \(CPU build\) \d+ / \d+ MB", m) for m in msgs)
    assert "Unpacking llama.cpp…" in msgs and "Checking that llama.cpp starts…" in msgs
    assert progress.calls[-1] == (progress.calls[-1][1], progress.calls[-1][1], "llama.cpp b100 (CPU) is ready.")
    assert progress.calls[-1][1] == len(gh.files["b100/llama-b100-bin-ubuntu-x64.zip"])
    assert await version(result.server_path) == "b100"
    assert [i.dir for i in inst.list_installed()] == [result.dir]


@posix_only
async def test_install_cuda_merges_cudart(tmp_path, gh):
    main = make_zip({"llama-server.exe": (fake_server_script("12939", devices=RTX_CUDA), 0o755),
                     "ggml-cuda.dll": b"cuda", "llama.dll": b"llama"})
    cudart = make_zip({"cudart-dir/cudart64_13.dll": b"rt", "cudart-dir/cublas64_13.dll": b"blas"})
    gh.add_release("b12939", {"llama-b12939-bin-win-cuda-12.4-x64.zip": b"old toolkit",
                              "cudart-llama-bin-win-cuda-12.4-x64.zip": b"old runtime",
                              "llama-b12939-bin-win-cuda-13.5-x64.zip": main,
                              "cudart-llama-bin-win-cuda-13.5-x64.zip": cudart,
                              "llama-b12939-bin-win-cpu-x64.zip": b"cpu"})
    inst = make_installer(tmp_path, gh, platform="win32", machine="AMD64")
    result = await inst.install(await inst.latest(), "auto", hw(nv("8.9", "13.0")))
    assert result.backend == "cuda" and result.dir.name == "b12939-cuda"
    assert result.server_path == result.dir / "llama-server.exe"
    assert sorted(p.name for p in result.dir.iterdir()) == [
        "cublas64_13.dll", "cudart64_13.dll", "ggml-cuda.dll", "llama-server.exe", "llama.dll"]
    assert sorted(n for n, _ in gh.requests) == ["cudart-llama-bin-win-cuda-13.5-x64.zip",
                                                 "llama-b12939-bin-win-cuda-13.5-x64.zip"]


@posix_only
async def test_install_resumes_partial_download_with_range(tmp_path, gh):
    data = cpu_zip()
    gh.add_release("b100", {"llama-b100-bin-ubuntu-x64.zip": data})
    (tmp_path / "tmp").mkdir()
    (tmp_path / "tmp" / "llama-b100-bin-ubuntu-x64.zip.part").write_bytes(data[:1000])
    inst = make_installer(tmp_path, gh)
    result = await inst.install(await inst.latest(), "cpu", hw())
    assert gh.requests == [("llama-b100-bin-ubuntu-x64.zip", "bytes=1000-")]
    assert (result.dir / "padding.bin").read_bytes() == PADDING


@posix_only
async def test_install_restarts_when_server_ignores_range(tmp_path, gh):
    data = cpu_zip()
    gh.add_release("b100", {"llama-b100-bin-ubuntu-x64.zip": data})
    gh.ignore_range.add("b100/llama-b100-bin-ubuntu-x64.zip")
    (tmp_path / "tmp").mkdir()
    (tmp_path / "tmp" / "llama-b100-bin-ubuntu-x64.zip.part").write_bytes(b"junk" * 100)
    inst = make_installer(tmp_path, gh)
    result = await inst.install(await inst.latest(), "cpu", hw())
    assert gh.requests == [("llama-b100-bin-ubuntu-x64.zip", "bytes=400-")]
    assert (result.dir / "padding.bin").read_bytes() == PADDING


@posix_only
async def test_install_resumes_after_dropped_connection(tmp_path, gh):
    data = cpu_zip()
    gh.add_release("b100", {"llama-b100-bin-ubuntu-x64.zip": data})
    gh.cut_once.add("b100/llama-b100-bin-ubuntu-x64.zip")
    inst = make_installer(tmp_path, gh)
    result = await inst.install(await inst.latest(), "cpu", hw())
    assert len(gh.requests) == 2 and gh.requests[0][1] is None
    m = re.fullmatch(r"bytes=(\d+)-", gh.requests[1][1] or "")
    assert m and 0 < int(m.group(1)) < len(data)
    assert (result.dir / "padding.bin").read_bytes() == PADDING


@posix_only
async def test_install_existing_part_complete_skips_download(tmp_path, gh):
    data = cpu_zip()
    gh.add_release("b100", {"llama-b100-bin-ubuntu-x64.zip": data})
    (tmp_path / "tmp").mkdir()
    (tmp_path / "tmp" / "llama-b100-bin-ubuntu-x64.zip").write_bytes(data)
    inst = make_installer(tmp_path, gh)
    await inst.install(await inst.latest(), "cpu", hw())
    assert gh.requests == []


async def _install_b100(tmp_path, gh):
    gh.add_release("b100", {"llama-b100-bin-ubuntu-x64.zip": cpu_zip("100")})
    inst = make_installer(tmp_path, gh)
    old = await inst.install(await inst.latest(), "cpu", hw())
    return inst, old


def _engine_entries(tmp_path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "engine").iterdir())


@posix_only
async def test_failed_start_keeps_old_install(tmp_path, gh):
    inst, old = await _install_b100(tmp_path, gh)
    gh.add_release("b101", {"llama-b101-bin-ubuntu-x64.zip": cpu_zip("101", print_version=False, version_exit=1)})
    rel = await inst.latest()
    assert rel.tag == "b101"
    with pytest.raises(UserError, match="didn't start") as ei:
        await inst.install(rel, "cpu", hw())
    assert "previous llama.cpp is still installed" in ei.value.message
    assert "something broke" in ei.value.message
    assert _engine_entries(tmp_path) == ["b100-cpu"]
    assert [i.tag for i in inst.list_installed()] == ["b100"]
    assert await version(old.server_path) == "b100"
    assert (tmp_path / "tmp" / "llama-b101-bin-ubuntu-x64.zip").exists()  # kept for a quick retry


@posix_only
async def test_zip_slip_is_rejected(tmp_path, gh):
    inst, _ = await _install_b100(tmp_path, gh)
    evil = make_zip({"llama-server": (fake_server_script("101"), 0o755), "../../evil.txt": b"pwned"})
    gh.add_release("b101", {"llama-b101-bin-ubuntu-x64.zip": evil})
    with pytest.raises(UserError, match="unsafe"):
        await inst.install(await inst.latest(), "cpu", hw())
    assert not (tmp_path / "evil.txt").exists() and not (tmp_path / "engine" / "evil.txt").exists()
    assert _engine_entries(tmp_path) == ["b100-cpu"]
    assert not (tmp_path / "tmp" / "llama-b101-bin-ubuntu-x64.zip").exists()  # bad download deleted


@posix_only
async def test_damaged_zip_is_rejected(tmp_path, gh):
    inst, _ = await _install_b100(tmp_path, gh)
    gh.add_release("b101", {"llama-b101-bin-ubuntu-x64.zip": b"PK\x03\x04 definitely not a zip" * 10})
    with pytest.raises(UserError, match="damaged"):
        await inst.install(await inst.latest(), "cpu", hw())
    assert _engine_entries(tmp_path) == ["b100-cpu"]


@posix_only
async def test_zip_without_server_is_rejected(tmp_path, gh):
    inst, _ = await _install_b100(tmp_path, gh)
    gh.add_release("b101", {"llama-b101-bin-ubuntu-x64.zip": make_zip({"README.md": b"hi", "lib.so": b"x"})})
    with pytest.raises(UserError, match="doesn't contain llama-server"):
        await inst.install(await inst.latest(), "cpu", hw())
    assert _engine_entries(tmp_path) == ["b100-cpu"]


@posix_only
async def test_digest_mismatch(tmp_path, gh):
    inst, _ = await _install_b100(tmp_path, gh)
    gh.add_release("b101", {"llama-b101-bin-ubuntu-x64.zip": cpu_zip("101")},
                   digests={"llama-b101-bin-ubuntu-x64.zip": "sha256:" + "ab" * 32})
    with pytest.raises(UserError, match="checksum"):
        await inst.install(await inst.latest(), "cpu", hw())
    assert _engine_entries(tmp_path) == ["b100-cpu"]
    assert list((tmp_path / "tmp").iterdir()) == []


@posix_only
async def test_size_mismatch(tmp_path, gh):
    inst, _ = await _install_b100(tmp_path, gh)
    data = cpu_zip("101")
    gh.add_release("b101", {"llama-b101-bin-ubuntu-x64.zip": data},
                   sizes={"llama-b101-bin-ubuntu-x64.zip": len(data) - 10})
    with pytest.raises(UserError, match="bigger than expected"):
        await inst.install(await inst.latest(), "cpu", hw())
    gh.add_release("b102", {"llama-b102-bin-ubuntu-x64.zip": data},
                   sizes={"llama-b102-bin-ubuntu-x64.zip": len(data) + 10})
    with pytest.raises(UserError, match="stopping early"):
        await inst.install(await inst.latest(), "cpu", hw())
    assert _engine_entries(tmp_path) == ["b100-cpu"]


@posix_only
async def test_download_http_errors(tmp_path, gh):
    inst, _ = await _install_b100(tmp_path, gh)
    gh.add_release("b101", {"llama-b101-bin-ubuntu-x64.zip": cpu_zip("101")})
    gh.status["b101/llama-b101-bin-ubuntu-x64.zip"] = 404
    rel = await inst.latest()
    with pytest.raises(UserError, match="HTTP 404"):
        await inst.install(rel, "cpu", hw())
    gh.status["b101/llama-b101-bin-ubuntu-x64.zip"] = 503
    with pytest.raises(UserError, match="HTTP 503"):
        await inst.install(rel, "cpu", hw())
    assert _engine_entries(tmp_path) == ["b100-cpu"]


@posix_only
async def test_download_network_failure_keeps_part_file(tmp_path, gh, unused_tcp_port):
    data = cpu_zip()
    rel = Release("b100", "", [Asset("llama-b100-bin-ubuntu-x64.zip",
                                     f"http://127.0.0.1:{unused_tcp_port}/x.zip", len(data))])
    inst = make_installer(tmp_path, gh)
    inst.download_retries = 1
    with pytest.raises(UserError, match="interrupted"):
        await inst.install(rel, "cpu", hw())
    assert not (tmp_path / "engine" / "b100-cpu").exists()


@posix_only
async def test_local_file_errors_become_user_errors(tmp_path, gh, monkeypatch):
    gh.add_release("b100", {"llama-b100-bin-ubuntu-x64.zip": cpu_zip()})
    inst = make_installer(tmp_path, gh)
    rel = await inst.latest()

    def disk_full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(engine, "_rename_retry", disk_full)
    with pytest.raises(UserError, match="No space left on device") as ei:
        await inst.install(rel, "cpu", hw())
    assert ei.value.status == 507
    assert (tmp_path / "tmp" / "llama-b100-bin-ubuntu-x64.zip.part").exists()  # resumable later


@posix_only
async def test_already_installed_is_not_downloaded_again(tmp_path, gh):
    inst, old = await _install_b100(tmp_path, gh)
    gh.requests.clear()
    progress = Progress()
    again = await inst.install(await inst.latest(), "cpu", hw(), progress)
    assert again == old and gh.requests == []
    assert progress.calls == [(1, 1, "llama.cpp b100 (CPU) is already installed.")]


@posix_only
async def test_broken_existing_install_is_replaced(tmp_path, gh):
    inst, old = await _install_b100(tmp_path, gh)
    old.server_path.write_text("#!/bin/sh\nexit 3\n")
    result = await inst.install(await inst.latest(), "cpu", hw())
    assert await version(result.server_path) == "b100"
    assert _engine_entries(tmp_path) == ["b100-cpu"]


@posix_only
async def test_install_not_enough_disk_space(tmp_path, gh, monkeypatch):
    gh.add_release("b100", {"llama-b100-bin-ubuntu-x64.zip": cpu_zip()})
    inst = make_installer(tmp_path, gh)
    rel = await inst.latest()
    monkeypatch.setattr(engine.shutil, "disk_usage", lambda p: type("U", (), {"free": 1000})())
    with pytest.raises(UserError, match="enough free disk space"):
        await inst.install(rel, "cpu", hw())
    assert gh.requests == []


def win_build(build: str, devices: str, dll: str = "ggml-cuda.dll") -> bytes:
    return make_zip({"llama-server.exe": (fake_server_script(build, devices=devices), 0o755), dll: b"backend"})


def cudart(major: str) -> bytes:
    return make_zip({f"cudart64_{major}.dll": b"rt", f"cublas64_{major}.dll": b"blas"})


def nvidia_release(gh: FakeGitHub, tag: str = "b12939", cuda135: str = RTX_CUDA, cuda124: str = RTX_CUDA,
                   vulkan: str = RTX_VULKAN, states: dict[str, str] | None = None) -> None:
    n = tag[1:]
    gh.add_release(tag, {f"llama-{tag}-bin-win-cuda-12.4-x64.zip": win_build(n, cuda124),
                         "cudart-llama-bin-win-cuda-12.4-x64.zip": cudart("12"),
                         f"llama-{tag}-bin-win-cuda-13.5-x64.zip": win_build(n, cuda135),
                         "cudart-llama-bin-win-cuda-13.5-x64.zip": cudart("13"),
                         f"llama-{tag}-bin-win-cpu-x64.zip": win_build(n, "(none)", "ggml-cpu-x64.dll"),
                         f"llama-{tag}-bin-win-vulkan-x64.zip": win_build(n, vulkan, "ggml-vulkan.dll")},
                   states=states)


@posix_only
async def test_install_skips_a_release_that_is_still_uploading(tmp_path, gh):
    nvidia_release(gh, "b12939")
    # b12940 was just published: the CUDA zip is still uploading, Vulkan hasn't started.
    gh.add_release("b12940", {"cudart-llama-bin-win-cuda-12.4-x64.zip": cudart("12"),
                              "cudart-llama-bin-win-cuda-13.5-x64.zip": cudart("13"),
                              "llama-b12940-bin-win-cpu-x64.zip": win_build("12940", "(none)", "ggml-cpu-x64.dll"),
                              "llama-b12940-bin-win-cuda-12.4-x64.zip": b"half a zi"},
                   states={"llama-b12940-bin-win-cuda-12.4-x64.zip": "starter"})
    inst = make_installer(tmp_path, gh, platform="win32", machine="AMD64")
    rel = await inst.latest()
    assert rel.tag == "b12940"
    result = await inst.install(rel, "auto", hw(nv("8.9", "13.0")))
    assert (result.tag, result.backend, result.note) == ("b12939", "cuda", "")
    assert (result.dir / "cudart64_13.dll").is_file()
    assert all("b12940" not in n for n, _ in gh.requests)
    gh.requests.clear()
    assert (await inst.install(rel, "cuda", hw(nv("8.9", "13.0")))).tag == "b12939"  # already installed
    assert gh.requests == []


@posix_only
async def test_install_falls_back_when_the_gpu_build_sees_no_gpu(tmp_path, gh):
    nvidia_release(gh, cuda135="(none)")  # e.g. the driver is too old for CUDA 13.5
    inst = make_installer(tmp_path, gh, platform="win32", machine="AMD64")
    progress = Progress()
    result = await inst.install(await inst.latest(), "auto", hw(nv("8.9", "13.0")), progress)
    assert result.backend == "cuda" and (result.dir / "cudart64_12.dll").is_file()
    assert not (result.dir / "cudart64_13.dll").exists()
    assert "CUDA 12.4 build because the CUDA 13.5 build couldn't use your graphics card" in result.note
    msgs = [m for _, _, m in progress.calls]
    assert "Checking that llama.cpp can use your graphics card…" in msgs
    assert any(m.startswith("The CUDA 13.5 build of llama.cpp couldn't use your graphics card. Trying the "
                            "CUDA 12.4 build") for m in msgs)
    assert msgs[-1].startswith("llama.cpp b12939 (CUDA 12.4) is ready. Architect installed")
    assert _engine_entries(tmp_path) == ["b12939-cuda"]
    assert list((tmp_path / "tmp").iterdir()) == []


@posix_only
async def test_install_falls_back_to_vulkan_then_cpu(tmp_path, gh):
    nvidia_release(gh, cuda135="(none)", cuda124="(none)")
    inst = make_installer(tmp_path, gh, platform="win32", machine="AMD64")
    result = await inst.install(await inst.latest(), "auto", hw(nv("8.9", "13.0")))
    assert result.backend == "vulkan" and "Vulkan build because the CUDA 13.5 build" in result.note
    assert _engine_entries(tmp_path) == ["b12939-vulkan"]

    gh.releases.clear()
    nvidia_release(gh, "b12940", cuda135="(none)", cuda124="(none)", vulkan="(none)")
    result = await inst.install(await inst.latest(), "auto", hw(nv("8.9", "13.0")))
    assert result.backend == "cpu" and result.tag == "b12940"
    assert "installed the CPU build" in result.note and "much slower" in result.note


@posix_only
async def test_install_chosen_gpu_build_without_gpu_is_an_error(tmp_path, gh):
    nvidia_release(gh, cuda135="(none)", cuda124="(none)")
    inst = make_installer(tmp_path, gh, platform="win32", machine="AMD64")
    old = await inst.install(await inst.latest(), "cpu", hw(nv("8.9", "13.0")))
    with pytest.raises(UserError, match="couldn't use your graphics card") as ei:
        await inst.install(await inst.latest(), "cuda", hw(nv("8.9", "13.0")))
    assert "previous llama.cpp is still installed" in ei.value.message
    assert _engine_entries(tmp_path) == ["b12939-cpu"] and inst.list_installed()[0].dir == old.dir


@posix_only
async def test_install_replaces_an_existing_build_that_sees_no_gpu(tmp_path, gh):
    nvidia_release(gh)
    inst = make_installer(tmp_path, gh, platform="win32", machine="AMD64")
    first = await inst.install(await inst.latest(), "auto", hw(nv("8.9", "13.0")))
    assert (first.dir / "cudart64_13.dll").is_file()
    # Later the driver changed and this build no longer finds the graphics card.
    first.server_path.write_bytes(fake_server_script("12939", devices="(none)"))
    result = await inst.install(await inst.latest(), "auto", hw(nv("8.9", "13.0")))
    assert result.dir == first.dir and (result.dir / "cudart64_12.dll").is_file()
    assert "CUDA 12.4" in result.note
    assert _engine_entries(tmp_path) == ["b12939-cuda"]


@posix_only
async def test_install_accepts_a_gpu_build_when_devices_cant_be_listed(tmp_path, gh):
    script = fake_server_script("12939").replace(b"--list-devices)", b"--list-devices-unused)")
    gh.add_release("b12939", {"llama-b12939-bin-win-vulkan-x64.zip": make_zip({"llama-server.exe": (script, 0o755)})})
    inst = make_installer(tmp_path, gh, platform="win32", machine="AMD64")
    result = await inst.install(await inst.latest(), "vulkan", hw(AMD))
    assert result.backend == "vulkan" and result.note == ""


@posix_only
async def test_install_tar_gz_with_symlinks(tmp_path, gh):
    tar = make_tar([
        ("dir", "llama-b100", b"", 0o755),
        ("file", "llama-b100/llama-server", fake_server_script("100"), 0o755),
        ("file", "llama-b100/libllama.so.0.0.1", b"lib", 0o644),
        ("sym", "llama-b100/libllama.so", "libllama.so.0.0.1", 0o777),
    ])
    gh.add_release("b100", {"llama-b100-bin-ubuntu-x64.zip": b"zip should not be used",
                            "llama-b100-bin-ubuntu-x64.tar.gz": tar})
    inst = make_installer(tmp_path, gh)
    result = await inst.install(await inst.latest(), "cpu", hw())
    link = result.dir / "libllama.so"
    assert link.is_symlink() and link.read_bytes() == b"lib"
    assert [n for n, _ in gh.requests] == ["llama-b100-bin-ubuntu-x64.tar.gz"]


@posix_only
async def test_progress_callback_errors_do_not_break_install(tmp_path, gh):
    gh.add_release("b100", {"llama-b100-bin-ubuntu-x64.zip": cpu_zip()})
    inst = make_installer(tmp_path, gh)

    def bad_progress(done, total, msg):
        raise RuntimeError("UI went away")

    result = await inst.install(await inst.latest(), "cpu", hw(), bad_progress)
    assert result.tag == "b100"


# ---------------------------------------------------------------------------
# Unpacking helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_name", ["../evil.txt", "a/../../evil.txt", "/abs/evil.txt", "C:/evil.txt",
                                      "..\\evil.txt", "a\\..\\..\\evil.txt", "file.txt:stream"])
def test_extract_zip_rejects_unsafe_names(tmp_path, bad_name):
    archive = tmp_path / "a.zip"
    archive.write_bytes(make_zip({"ok.txt": b"ok", bad_name: b"bad"}))
    dest = tmp_path / "out"
    dest.mkdir()
    with pytest.raises(engine._UnsafeArchive):
        engine.extract_archive(archive, dest)
    assert not (tmp_path / "evil.txt").exists()


@posix_only
def test_extract_rejects_escaping_symlinks(tmp_path):
    for entries in (
        [("sym", "evil", "../../etc", 0o777)],
        [("sym", "evil", "/etc/passwd", 0o777)],
        [("dir", "a", b"", 0o755), ("sym", "a/up", "../..", 0o777)],
    ):
        archive = tmp_path / "a.tar.gz"
        archive.write_bytes(make_tar(entries))
        dest = tmp_path / "out"
        engine._rmtree_quiet(dest)
        dest.mkdir()
        with pytest.raises(engine._UnsafeArchive):
            engine.extract_archive(archive, dest)
    # A symlinked folder must not let later entries write outside.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        link = zipfile.ZipInfo("link")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(link, "..")
    archive = tmp_path / "b.zip"
    archive.write_bytes(buf.getvalue())
    with pytest.raises(engine._UnsafeArchive):
        engine.extract_archive(archive, dest)


def test_extract_zip_backslash_names_become_folders(tmp_path):
    archive = tmp_path / "a.zip"
    archive.write_bytes(make_zip({"sub\\inner.txt": b"x"}))
    dest = tmp_path / "out"
    dest.mkdir()
    engine.extract_archive(archive, dest)
    assert (dest / "sub" / "inner.txt").read_bytes() == b"x"


def test_flatten(tmp_path):
    d = tmp_path / "a"
    (d / "build" / "bin").mkdir(parents=True)
    (d / "build" / "bin" / "llama-server").write_text("x")
    (d / "build" / "bin" / "bin").write_text("same name as its folder")
    engine.flatten(d)
    assert sorted(p.name for p in d.iterdir()) == ["bin", "llama-server"] and (d / "bin").is_file()
    e = tmp_path / "b"
    (e / "top").mkdir(parents=True)
    (e / "top" / "x").write_text("x")
    (e / "LICENSE").write_text("l")
    engine.flatten(e)
    assert sorted(p.name for p in e.iterdir()) == ["LICENSE", "top"]
    f = tmp_path / "c"
    (f / "only" / "__MACOSX").mkdir(parents=True)
    (f / "__MACOSX").mkdir()
    (f / "only" / "file").write_text("x")
    engine.flatten(f)
    assert (f / "file").is_file()


# ---------------------------------------------------------------------------
# Installed builds
# ---------------------------------------------------------------------------


def _flaky_rename(monkeypatch) -> list[str]:
    """os.rename/os.replace fail once per file with a sharing violation, like a virus
    scanner that still has a freshly unpacked file open."""
    failed: list[str] = []
    real_replace, real_rename = os.replace, os.rename

    def wrap(real):
        def flaky(src, dst, *a, **kw):
            if str(src) not in failed:
                failed.append(str(src))
                raise PermissionError(13, "The process cannot access the file because it is being used")
            return real(src, dst, *a, **kw)
        return flaky

    monkeypatch.setattr(os, "replace", wrap(real_replace))
    monkeypatch.setattr(os, "rename", wrap(real_rename))
    monkeypatch.setattr(engine.time, "sleep", lambda s: None)
    return failed


def test_merge_and_flatten_retry_while_antivirus_holds_files(tmp_path, monkeypatch):
    src, dst = tmp_path / "extra", tmp_path / "partial"
    (src / "sub").mkdir(parents=True)
    dst.mkdir()
    (src / "cublasLt64_13.dll").write_bytes(b"big")
    (src / "sub" / "x.dll").write_bytes(b"x")
    d = tmp_path / "a"
    (d / "top").mkdir(parents=True)
    (d / "top" / "llama-server").write_text("x")
    failed = _flaky_rename(monkeypatch)
    engine._merge_into(src, dst)
    assert (dst / "cublasLt64_13.dll").read_bytes() == b"big" and (dst / "sub" / "x.dll").is_file()
    engine.flatten(d)
    assert (d / "llama-server").is_file() and len(failed) == 4


def _fake_install(engine_dir: Path, name: str, mtime: float, server: str = "llama-server") -> Path:
    d = engine_dir / name
    d.mkdir(parents=True)
    (d / server).write_text("x")
    os.utime(d, (mtime, mtime))
    return d


def test_list_installed_ordering(tmp_path):
    e = tmp_path / "engine"
    now = time.time()
    _fake_install(e, "b99-cuda", now - 50)
    _fake_install(e, "b1000-cpu", now - 400)
    _fake_install(e, "b1000-vulkan", now - 10)
    _fake_install(e, "b200-cpu", now)
    nested = e / "b300-hip"
    (nested / "build" / "bin").mkdir(parents=True)
    (nested / "build" / "bin" / "llama-server").write_text("x")
    (e / "b500-cpu").mkdir()  # no server: ignored
    _fake_install(e, "b600-metal", now)  # unknown backend: ignored
    _fake_install(e, "b700-cpu.partial", now)
    _fake_install(e, "notes", now)
    (e / "b800-cpu").write_text("a file, not a folder")
    inst = Installer(e, tmp_path / "tmp", platform="linux", machine="x86_64")
    got = inst.list_installed()
    assert [f"{i.tag}-{i.backend}" for i in got] == ["b1000-vulkan", "b1000-cpu", "b300-hip", "b200-cpu", "b99-cuda"]
    assert got[2].server_path == nested / "build" / "bin" / "llama-server"
    win = Installer(e, tmp_path / "tmp", platform="win32", machine="AMD64")
    assert win.list_installed() == []  # looks for llama-server.exe
    assert Installer(tmp_path / "missing", tmp_path / "tmp").list_installed() == []


def test_prune(tmp_path):
    e = tmp_path / "engine"
    now = time.time()
    b1 = _fake_install(e, "b1-cpu", now - 300)
    _fake_install(e, "b2-cpu", now - 200)
    _fake_install(e, "b3-cpu", now - 100)
    _fake_install(e, "b3-vulkan", now)
    _fake_install(e, "b4-cpu.partial", now)
    _fake_install(e, "b0-cpu.old-123", now)
    _fake_install(e, "b0-cpu.trash-456", now)
    _fake_install(e, "notes", now)
    inst = Installer(e, tmp_path / "tmp", platform="linux", machine="x86_64")
    inst.prune(2, protect=[b1])
    assert sorted(p.name for p in e.iterdir()) == ["b1-cpu", "b3-cpu", "b3-vulkan", "notes"]
    inst.prune(1, protect=[str(b1 / "llama-server")])
    assert sorted(p.name for p in e.iterdir()) == ["b1-cpu", "b3-vulkan", "notes"]
    inst.prune()
    assert sorted(p.name for p in e.iterdir()) == ["b1-cpu", "b3-vulkan", "notes"]
    inst.prune(0)
    assert sorted(p.name for p in e.iterdir()) == ["notes"]
    Installer(tmp_path / "missing", tmp_path / "tmp").prune()  # no folder: no error


def test_remove_one_build(tmp_path):
    e = tmp_path / "engine"
    now = time.time()
    _fake_install(e, "b1-cpu", now - 300)
    b2 = _fake_install(e, "b2-cpu", now - 200)
    _fake_install(e, "b2-vulkan", now - 100)
    inst = Installer(e, tmp_path / "tmp", platform="linux", machine="x86_64")
    inst.remove("b2", "cpu", protect=[b2])  # e.g. another machine uses it
    assert sorted(p.name for p in e.iterdir()) == ["b1-cpu", "b2-cpu", "b2-vulkan"]
    inst.remove("b2", "cpu")
    assert sorted(p.name for p in e.iterdir()) == ["b1-cpu", "b2-vulkan"]
    inst.remove("b9", "cpu")  # not installed: nothing happens
    assert sorted(p.name for p in e.iterdir()) == ["b1-cpu", "b2-vulkan"]


def test_prune_skips_leftovers_during_install(tmp_path):
    e = tmp_path / "engine"
    _fake_install(e, "b4-cpu.partial", time.time())
    inst = Installer(e, tmp_path / "tmp", platform="linux", machine="x86_64")
    inst._installing = True
    inst.prune()
    assert (e / "b4-cpu.partial").exists()


# ---------------------------------------------------------------------------
# Probing llama-server
# ---------------------------------------------------------------------------


def write_exe(path: Path, script: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script)
    path.chmod(0o755)
    return path


@posix_only
async def test_version_parsing(tmp_path):
    exe = write_exe(tmp_path / "a" / "llama-server", "#!/bin/sh\n"
                    "echo 'ggml_cuda_init: found 1 CUDA devices:'\n"
                    "echo '  Device 0: NVIDIA GeForce RTX 4070, compute capability 8.9'\n"
                    "echo 'version: 12939 (abc1234)'\necho 'built with MSVC 19.44 for x64'\n")
    assert await version(exe) == "b12939"
    assert engine.parse_version_output("version: b5000 (x)") == "b5000"
    assert engine.parse_version_output("version: 5000") == "b5000"
    assert engine.parse_version_output("no version here") == ""
    assert engine.parse_version_output("subversion: 12 (x)") == ""


@posix_only
async def test_version_parsing_of_current_builds(tmp_path):
    """llama.cpp now prints its own version number first and the build number in the brackets:
    the build number is the release tag, never the "1" of "1.1.1"."""
    exe = write_exe(tmp_path / "a" / "llama-server", "#!/bin/sh\n"
                    "echo 'load_backend: loaded CPU backend from /x/libggml-cpu.so'\n"
                    "echo 'version: 1.1.1-dev (build 12977, commit abc1234)'\n"
                    "echo 'built with MSVC 19.44 for x64'\n")
    assert await version(exe) == "b12977"
    parse = engine.parse_version_output
    assert parse("version: 1.1.1 (build 13001, commit 0123abc)") == "b13001"
    assert parse("version: 2.0.0-dev (build 7, commit unknown)\r\nbuilt with clang") == "b7"
    assert parse("version: 1.1.1-dev (abc1234)") == ""  # no build number: nothing to compare with the release
    assert parse("version: 1.1.1-dev\nbuild 12977") == ""


@posix_only
async def test_llama_server_checks_do_not_get_the_github_token(tmp_path, monkeypatch):
    monkeypatch.setenv(engine.GITHUB_TOKEN_ENV, TOKEN)
    monkeypatch.setenv("ARCHITECT_TEST_VAR", "kept")
    exe = write_exe(tmp_path / "a" / "llama-server", "#!/bin/sh\n"
                    'echo "token=${ARCHITECT_GITHUB_TOKEN:-none} other=${ARCHITECT_TEST_VAR:-none}"\n')
    code, out = await engine._run_server(exe, "--version")
    assert code == 0 and out.strip() == "token=none other=kept"


@posix_only
async def test_version_failures(tmp_path, monkeypatch):
    with pytest.raises(UserError, match="wasn't found"):
        await version(tmp_path / "nope" / "llama-server")
    broken = write_exe(tmp_path / "b" / "llama-server", "#!/bin/sh\n"
                       "echo 'error while loading shared libraries: libggml.so: cannot open shared object file'\n"
                       "exit 127\n")
    with pytest.raises(UserError, match="exit code 127") as ei:
        await version(broken)
    assert "libggml.so" in ei.value.message
    sigill = write_exe(tmp_path / "c" / "llama-server", "#!/bin/sh\nkill -ILL $$\n")
    with pytest.raises(UserError, match="doesn't support your processor"):
        await version(sigill)
    not_exec = tmp_path / "d" / "llama-server"
    not_exec.parent.mkdir()
    not_exec.write_text("#!/bin/sh\necho 'version: 1 (x)'\n")
    with pytest.raises(UserError, match="isn't allowed"):
        await version(not_exec)
    slow = write_exe(tmp_path / "e" / "llama-server", "#!/bin/sh\nexec sleep 30\n")
    monkeypatch.setattr(engine, "RUN_TIMEOUT", 0.3)
    with pytest.raises(UserError, match="too long"):
        await version(slow)


def test_start_failure_messages_windows(monkeypatch):
    monkeypatch.setattr(engine.sys, "platform", "win32")
    monkeypatch.setattr(engine, "vc_runtime_ok", lambda: False)
    msg = engine._start_failure_message(0xC0000135, "")
    assert "Visual C++" in msg and (engine.VC_REDIST_URL in msg or engine.VC_REDIST_URL_ARM64 in msg)
    monkeypatch.setattr(engine, "vc_runtime_ok", lambda: True)
    assert "file it needs is missing" in engine._start_failure_message(-1073741515, "")  # signed form
    assert "processor" in engine._start_failure_message(0xC000007B, "")
    assert "processor" in engine._start_failure_message(0xC000001D, "")


@posix_only
async def test_list_devices(tmp_path):
    cuda = write_exe(tmp_path / "a" / "llama-server", "#!/bin/sh\n"
                     "echo 'ggml_cuda_init: found 2 CUDA devices'\n"
                     "printf 'Available devices:\\n'\n"
                     "printf '  CUDA0: NVIDIA GeForce RTX 4070 (12281 MiB, 11000 MiB free)\\n'\n"
                     "printf '  Vulkan0: NVIDIA GeForce RTX 4070 (12281 MiB, 11000 MiB free)\\n'\n")
    assert await list_devices(cuda) == ["CUDA0: NVIDIA GeForce RTX 4070 (12281 MiB, 11000 MiB free)",
                                        "Vulkan0: NVIDIA GeForce RTX 4070 (12281 MiB, 11000 MiB free)"]
    none = write_exe(tmp_path / "b" / "llama-server", "#!/bin/sh\nprintf 'Available devices:\\n  (none)\\n'\n")
    assert await list_devices(none) == []
    assert await list_devices(tmp_path / "missing" / "llama-server") == []
    assert engine.parse_list_devices("garbage") == []
    assert engine.parse_list_devices("Available devices:\n  CPU: x (1 MiB, 1 MiB free)\nmain: exiting\n") == [
        "CPU: x (1 MiB, 1 MiB free)"]


@posix_only
async def test_probe_devices_tells_none_from_unknown(tmp_path):
    none = write_exe(tmp_path / "a" / "llama-server", "#!/bin/sh\n"
                     "echo 'ggml_backend_load_best: failed to load ggml-cuda.dll'\n"
                     "printf 'Available devices:\\n  (none)\\n'\n")
    assert await engine._probe_devices(none) == []
    assert await engine._sees_gpu(none, "cuda") is False
    assert await engine._sees_gpu(none, "cpu") is True
    unknown = write_exe(tmp_path / "b" / "llama-server", "#!/bin/sh\necho 'error: invalid argument'\nexit 1\n")
    assert await engine._probe_devices(unknown) is None
    assert await engine._sees_gpu(unknown, "cuda") is True
    assert await engine._probe_devices(tmp_path / "missing" / "llama-server") is None
    rocm = write_exe(tmp_path / "c" / "llama-server", "#!/bin/sh\n"
                     "printf 'Available devices:\\n  ROCm0: AMD Radeon RX 7900 XTX (24560 MiB, 24000 MiB free)\\n'\n")
    assert await engine._sees_gpu(rocm, "hip") is True
    assert await engine._sees_gpu(rocm, "vulkan") is False


@posix_only
async def test_supports_router(tmp_path):
    new = write_exe(tmp_path / "a" / "llama-server", fake_server_script().decode())
    old = write_exe(tmp_path / "b" / "llama-server", fake_server_script(router=False).decode())
    assert await supports_router(new) is True
    assert await supports_router(old) is False
    assert await supports_router(tmp_path / "missing") is False


@posix_only
def test_find_existing(tmp_path, monkeypatch):
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    on_path = write_exe(bin_dir / "llama-server", "#!/bin/sh\n")
    built = write_exe(home / "llama.cpp" / "build" / "bin" / "llama-server", "#!/bin/sh\n")
    (home / "llama.cpp" / "llama-server").write_text("not executable")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(bin_dir))
    found = find_existing()
    assert on_path in found and built in found
    assert home / "llama.cpp" / "llama-server" not in found
    monkeypatch.setenv("PATH", str(home / "llama.cpp" / "build" / "bin"))
    assert find_existing().count(built) == 1  # de-duplicated


def test_platform_helpers():
    if sys.platform == "win32":
        assert server_binary_name() == "llama-server.exe"
    else:
        assert server_binary_name() == "llama-server"
        assert vc_runtime_ok() is True
    assert engine.vc_redist_url("ARM64") == engine.VC_REDIST_URL_ARM64
    assert engine.vc_redist_url("AMD64") == engine.VC_REDIST_URL == "https://aka.ms/vc14/vc_redist.x64.exe"
