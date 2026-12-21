"""Tests for the release tooling: packaging/launcher.py (Architect.exe's entry point and its
``--cleanup-remote`` uninstall mode), packaging/installer.iss, packaging/architect.spec, the
workflows in .github/workflows, the pinned dependency versions, the places that state Architect's
version, and tools/e2e_real.py (GitHub API rate limits in CI, the check that llama.cpp has a
download for every graphics card, the check of the model catalog against Hugging Face, the
installer check)."""

from __future__ import annotations

import importlib.util
import inspect
import io
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import architect
from architect import config, engine, remote, schema, selfupdate, winsys
from architect.config import Paths
from tests.test_engine import B12939, release

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


launcher = _load("architect_launcher", ROOT / "packaging" / "launcher.py")
e2e = _load("architect_e2e_real", ROOT / "tools" / "e2e_real.py")


# ---------------------------------------------------------------------------
# CI: authenticated GitHub API calls in both end-to-end runs
# ---------------------------------------------------------------------------


def _workflow_steps(text: str) -> list[str]:
    """The text of each step (``      - ...`` up to the next step) of every job."""
    steps: list[str] = []
    for line in text.splitlines():
        if re.match(r"^ {6}- ", line):
            steps.append(line + "\n")
        elif steps and (line.startswith("       ") or not line.strip() or line.lstrip().startswith("#")):
            steps[-1] += line + "\n"
        elif steps and not line.startswith("       "):
            steps.append("")  # left the steps list (next job / top-level key)
    return [s for s in steps if s]


def test_ci_end_to_end_runs_authenticate_to_github():
    steps = [s for s in _workflow_steps((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
             if re.search(r"^ {8}run: .*tools/e2e_real\.py", s, re.M)]  # (a comment may name it too)
    # From source, the graphics card builds, the built Architect.exe, the installer: in that order.
    # Then the model catalog, which asks Hugging Face, not GitHub.
    marks = ["e2e_real.py --backend cpu", "e2e_real.py --check-builds", "e2e_real.py --exe dist/Architect/Architect.exe",
             "e2e_real.py --installer", "e2e_real.py --check-catalog"]
    assert len(steps) == len(marks) and all(mark in s for mark, s in zip(marks, steps, strict=True))
    assert "ARCHITECT_GITHUB_TOKEN" not in steps.pop()
    for s in steps:
        assert re.search(r"^ {8}env:\n(?: {10}.*\n)*? {10}ARCHITECT_GITHUB_TOKEN: \$\{\{ secrets\.GITHUB_TOKEN \}\}$",
                         s, re.M), s


class FakeClient:
    """Stands in for e2e_real.Client: each install POST takes the next engine outcome."""

    def __init__(self, outcomes: list[dict]):
        self.outcomes = list(outcomes)
        self.installs = 0
        self.engine: dict = {"state": "missing"}

    def ok(self, method: str, path: str, body: Any = None, timeout: float = 30) -> Any:
        if method == "POST":
            assert path == "/api/engine/install"
            self.installs += 1
            self.engine = self.outcomes.pop(0)
            return {"ok": True}
        assert (method, path) == ("GET", "/api/status")
        return {"engine": dict(self.engine), "server": {}}


def _rate_limit_message() -> str:
    """The message Architect really shows when GitHub's API limit is used up."""
    err = engine._github_error(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(time.time()) + 300)})
    return err.message


READY = {"state": "ready", "version": "b12939", "backend": "cpu"}


def test_e2e_install_waits_for_github_rate_limit_and_retries_once():
    c = FakeClient([{"state": "error", "message": _rate_limit_message()}, READY])
    slept: list[float] = []
    st = e2e.install_engine(c, "cpu", rate_limit_wait=lambda: 120.0, sleep=slept.append)
    assert st["engine"]["state"] == "ready"
    assert c.installs == 2
    assert slept and 120 <= slept[0] <= 130


def test_e2e_install_retries_only_once():
    msg = _rate_limit_message()
    c = FakeClient([{"state": "error", "message": msg}, {"state": "error", "message": msg}, READY])
    with pytest.raises(e2e.Fail, match="engine install failed"):
        e2e.install_engine(c, "cpu", rate_limit_wait=lambda: 1.0, sleep=lambda s: None)
    assert c.installs == 2


def test_e2e_install_does_not_retry_other_failures():
    c = FakeClient([{"state": "error", "message": "Architect couldn't reach GitHub to look for llama.cpp."}, READY])
    waited: list[bool] = []
    with pytest.raises(e2e.Fail, match="couldn't reach GitHub"):
        e2e.install_engine(c, "cpu", rate_limit_wait=lambda: waited.append(True) or 1.0, sleep=lambda s: None)
    assert c.installs == 1 and not waited


def test_e2e_install_gives_up_when_the_limit_resets_too_late():
    c = FakeClient([{"state": "error", "message": _rate_limit_message()}, READY])
    with pytest.raises(e2e.Fail, match="limit resets in 50 min"):
        e2e.install_engine(c, "cpu", rate_limit_wait=lambda: 50 * 60.0, sleep=lambda s: pytest.fail("slept"))
    assert c.installs == 1


class _Resp(io.BytesIO):
    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def _opener(limits: dict[str, dict]):
    """Fake urlopen for GET /rate_limit: limits keyed by "token" / "anon" (missing = network error)."""
    seen: list[tuple[str, str]] = []

    def opener(req, timeout=None):
        auth = req.get_header("Authorization") or ""
        seen.append((req.full_url, auth))
        core = limits.get("token" if auth else "anon")
        if core is None:
            raise OSError("network down")
        return _Resp(json.dumps({"resources": {"core": core}}).encode())

    opener.seen = seen  # type: ignore[attr-defined]
    return opener


def test_github_rate_limit_wait():
    now = lambda: 1000.0  # noqa: E731
    used_up = {"limit": 60, "remaining": 0, "reset": 1300}
    fine = {"limit": 1000, "remaining": 990, "reset": 4600}
    op = _opener({"token": fine, "anon": used_up})
    assert e2e.github_rate_limit_wait("tok", opener=op, now=now) == 300.0
    assert op.seen == [("https://api.github.com/rate_limit", "Bearer tok"), ("https://api.github.com/rate_limit", "")]
    assert e2e.github_rate_limit_wait("", opener=_opener({"anon": fine}), now=now) is None
    assert e2e.github_rate_limit_wait("", opener=_opener({}), now=now) is None  # can't tell: no wait
    assert e2e.github_rate_limit_wait("t", opener=_opener({"token": used_up, "anon": used_up}), now=now) == 300.0


# ---------------------------------------------------------------------------
# Uninstall: remove Architect's Tailscale Serve share
# ---------------------------------------------------------------------------


def _iss_section(name: str) -> list[str]:
    text = (ROOT / "packaging" / "installer.iss").read_text(encoding="utf-8")
    m = re.search(rf"^\[{re.escape(name)}\]\n(.*?)(?=^\[|\Z)", text, re.M | re.S)
    assert m, name
    return [ln for ln in m.group(1).splitlines() if ln.strip() and not ln.lstrip().startswith(";")]


def _iss_entry(line: str) -> dict[str, str]:
    out = {}
    for part in line.split(";"):
        k, _, v = part.strip().partition(":")
        out[k.strip()] = v.strip().strip('"')
    return out


def test_uninstaller_removes_architects_tailscale_share_after_stopping_architect():
    entries = [_iss_entry(ln) for ln in _iss_section("UninstallRun")]
    kill = next(i for i, e in enumerate(entries) if e["Filename"].endswith("taskkill.exe"))
    cleanup = next(i for i, e in enumerate(entries) if e.get("Parameters") == launcher.CLEANUP_REMOTE)
    assert kill < cleanup  # a running Architect can't share itself again afterwards
    e = entries[cleanup]
    assert e["Filename"] == r"{app}\Architect.exe"
    flags = e["Flags"].split()
    assert "runhidden" in flags and "waituntilterminated" in flags
    assert e.get("RunOnceId")
    # Never a blanket `tailscale serve ... off`: it could remove something else the user shares.
    assert not any("tailscale" in x["Filename"].lower() for x in entries)


FAKE_TS = r'''
import json, os, sys
args = sys.argv[1:]
d = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(d, "calls.log"), "a", encoding="utf-8") as f:
    f.write(json.dumps(args) + "\n")
serve = os.path.join(d, "serve.json")
if args == ["status", "--json"]:
    print(json.dumps({"BackendState": "Running", "Self": {"DNSName": "pc.tail1234.ts.net.",
                      "TailscaleIPs": ["100.101.102.103"]}, "CertDomains": ["pc.tail1234.ts.net"]}))
elif args == ["serve", "status", "--json"]:
    print(open(serve, encoding="utf-8").read() if os.path.exists(serve) else "{}")
elif args == ["serve", "--https=443", "--set-path=/", "off"]:  # "/" on 443, nothing else
    if os.path.exists(serve):
        os.remove(serve)
else:
    sys.stderr.write("unexpected command\n")
    sys.exit(2)
'''


class ScriptTailscale(remote.Tailscale):
    def _command(self, exe: str, args):  # run the fake CLI with this Python
        return [sys.executable, exe, *args]


def _setup(tmp_path: Path, port: Any, target: str | None) -> tuple[Paths, ScriptTailscale, Path]:
    home = tmp_path / "home"
    home.mkdir()
    paths = Paths.at(home)
    if port is not None:
        paths.config.write_text(json.dumps({"port": port}), encoding="utf-8")
    ts_dir = tmp_path / "ts"
    ts_dir.mkdir()
    script = ts_dir / "tailscale.py"
    script.write_text(FAKE_TS, encoding="utf-8")
    if target:
        (ts_dir / "serve.json").write_text(json.dumps({
            "TCP": {"443": {"HTTPS": True}},
            "Web": {"pc.tail1234.ts.net:443": {"Handlers": {"/": {"Proxy": target}}}}}), encoding="utf-8")
    return paths, ScriptTailscale(str(script)), ts_dir


OFF = ["serve", "--https=443", "--set-path=/", "off"]


def _calls(ts_dir: Path) -> list[list[str]]:
    log = ts_dir / "calls.log"
    return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def test_cleanup_remote_removes_the_share_for_architects_configured_port(tmp_path):
    paths, ts, ts_dir = _setup(tmp_path, 9123, "http://127.0.0.1:9123")
    assert launcher.cleanup_remote(ts, paths) == 0
    assert OFF in _calls(ts_dir)
    assert not (ts_dir / "serve.json").exists()
    assert not any("funnel" in c for c in _calls(ts_dir))


def test_cleanup_remote_uses_the_default_port_without_a_config(tmp_path):
    paths, ts, ts_dir = _setup(tmp_path, None, "http://127.0.0.1:8686")
    assert launcher.cleanup_remote(ts, paths) == 0
    assert OFF in _calls(ts_dir)


@pytest.mark.parametrize("target", ["http://127.0.0.1:8686", "http://127.0.0.1:3000", "https://example.com"])
def test_cleanup_remote_leaves_other_shares_alone(tmp_path, target):
    paths, ts, ts_dir = _setup(tmp_path, 9123, target)  # Architect used port 9123, not 8686
    assert launcher.cleanup_remote(ts, paths) == 0
    assert OFF not in _calls(ts_dir)
    assert (ts_dir / "serve.json").exists()


def test_cleanup_remote_without_tailscale_or_a_share(tmp_path):
    paths, ts, ts_dir = _setup(tmp_path, 8686, None)
    assert launcher.cleanup_remote(ts, paths) == 0
    assert OFF not in _calls(ts_dir)
    missing = ScriptTailscale(str(tmp_path / "no-such-dir" / "tailscale.py"))
    missing._command = lambda exe, args: [str(tmp_path / "no-such-dir" / "tailscale"), *args]  # type: ignore[method-assign]
    assert launcher.cleanup_remote(missing, paths) == 0


def test_cleanup_remote_never_raises(tmp_path):
    class Broken(remote.Tailscale):
        async def status(self):
            raise RuntimeError("boom")

    paths, _, _ = _setup(tmp_path, 8686, None)
    assert launcher.cleanup_remote(Broken("x"), paths) == 1


def test_launcher_cleanup_flag_does_not_start_architect(monkeypatch):
    import architect.main

    monkeypatch.setattr(architect.main, "main", lambda argv=None: pytest.fail("Architect started"))
    monkeypatch.setattr(launcher, "cleanup_remote", lambda: 7)
    assert launcher.run(["--cleanup-remote"]) == 7

    started: list[Any] = []
    monkeypatch.setattr(architect.main, "main", lambda argv=None: started.append(argv) or 0)
    assert launcher.run(["--no-window"]) == 0
    assert started == [["--no-window"]]


# ---------------------------------------------------------------------------
# CI: web tests, the smoke test's Python, permissions; e2e passes the GitHub token on
# ---------------------------------------------------------------------------


def _ci_text() -> str:
    return (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")


def _ci_jobs(text: str) -> dict[str, str]:
    body = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([A-Za-z0-9_-]+):\n", body, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def _job_permissions(job: str) -> dict[str, str]:
    m = re.search(r"^ {4}permissions:\n((?: {6}\S+: \S+\n)+)", job, re.M)
    return dict(re.findall(r"^ {6}(\S+): (\S+)$", m.group(1), re.M)) if m else {}


def test_ci_runs_the_web_unit_tests_by_file():
    steps = [s for s in _workflow_steps(_ci_text()) if "node --test" in s]
    assert steps
    for s in steps:
        assert "node --test tests/web/*.test.mjs" in s  # Node 22 refuses a folder
        assert "shell: bash" in s  # bash expands the glob


def test_ci_smoke_test_uses_the_python_that_has_the_requirements():
    text = _ci_text()
    assert re.search(r"^ {6}- uses: actions/setup-python@\S+\n {8}id: py$", text, re.M)
    smokes = [s for s in _workflow_steps(text) if "node tests/web/smoke.mjs" in s]
    assert len(smokes) == 2
    for smoke in smokes:  # the "real" part of the smoke test starts architect.app.App
        assert "ARCHITECT_PYTHON: ${{ steps.py.outputs.python-path }}" in smoke


def test_ci_runs_the_whole_smoke_test_in_chromium_and_the_phone_part_in_webkit():
    whole, phone = [s for s in _workflow_steps(_ci_text()) if "node tests/web/smoke.mjs" in s]
    # The pass that decides: everything, in Chromium, before WebKit is installed.
    assert "playwright install --with-deps chromium\n" in whole and "webkit" not in whole
    assert "ARCHITECT_SMOKE_ONLY" not in whole and "continue-on-error" not in whole
    # Safari's engine for the phone part.
    assert "playwright install --with-deps webkit\n" in phone and "ARCHITECT_SMOKE_ONLY: phone\n" in phone
    assert "ARCHITECT_SHOTS: ${{ runner.temp }}/architect-shots/webkit\n" in phone  # smoke.mjs clears its folder
    assert "continue-on-error: true\n" in phone  # until it has passed on GitHub once


def test_ci_permissions_are_read_only_except_for_the_release():
    text = _ci_text()
    assert re.search(r"^permissions:\n  contents: read\n", text, re.M)
    jobs = _ci_jobs(text)
    assert set(jobs) >= {"linux", "windows", "release"}
    for name, job in jobs.items():
        if name == "release":
            assert _job_permissions(job) == {"contents": "write"}
        else:
            assert _job_permissions(job) in ({}, {"contents": "read"}), name


def test_e2e_passes_the_github_token_on_to_architect(monkeypatch, tmp_path):
    assert e2e.TOKEN_ENV == engine.GITHUB_TOKEN_ENV
    off = {e2e.SELF_UPDATE_OFF_ENV: "1"}  # the Architect being checked never updates itself meanwhile
    assert e2e.SELF_UPDATE_OFF_ENV == selfupdate.DISABLE_ENV and e2e.TOKEN_ENV == selfupdate.GITHUB_TOKEN_ENV
    assert e2e.architect_env({"PATH": "/bin", e2e.TOKEN_ENV: "  ghp_x\n"}) == {"PATH": "/bin", e2e.TOKEN_ENV: "ghp_x", **off}
    assert e2e.architect_env({"PATH": "/bin", e2e.TOKEN_ENV: "  "}) == {"PATH": "/bin", **off}
    assert e2e.architect_env({"PATH": "/bin"}) == {"PATH": "/bin", **off}

    started: dict[str, Any] = {}
    monkeypatch.setenv(e2e.TOKEN_ENV, "ghp_y")
    monkeypatch.setattr(e2e.subprocess, "Popen", lambda cmd, **kw: started.update(kw, cmd=cmd) or object())
    e2e.start_architect(None, tmp_path, 1234)
    started["stdout"].close()
    assert started["env"][e2e.TOKEN_ENV] == "ghp_y"
    assert started["cmd"][-5:] == ["--home", str(tmp_path), "--port", "1234", "--verbose"]
    # The voice check (2.2) downloads Whisper's tiny model.
    from architect import voice
    assert started["env"][e2e.VOICE_TINY_ENV] == "1" and e2e.VOICE_TINY_ENV == voice.TEST_MODEL_ENV


# ---------------------------------------------------------------------------
# llama.cpp has a download for every kind of graphics card (tools/e2e_real.py --check-builds)
# ---------------------------------------------------------------------------


def _without(*gone: str) -> list[str]:
    assert set(gone) <= set(B12939)
    return [n for n in B12939 if n not in gone]


def test_builds_check_finds_a_complete_download_for_every_pc():
    builds = {b["pc"]: b for b in e2e.plan_builds(release(B12939))}
    assert len(builds) == len(e2e.BUILD_CASES)
    new = builds["a recent NVIDIA card"]
    assert new["build"] == "b12939 CUDA 13.5"
    assert new["files"] == ["llama-b12939-bin-win-cuda-13.5-x64.zip", "cudart-llama-bin-win-cuda-13.5-x64.zip"]
    assert new["fallbacks"] == ["b12939 CUDA 12.4", "b12939 Vulkan", "b12939 CPU"]
    assert builds["an older NVIDIA card with a CUDA 12 driver"]["files"] == [
        "llama-b12939-bin-win-cuda-12.4-x64.zip", "cudart-llama-bin-win-cuda-12.4-x64.zip"]
    assert builds["an AMD card"]["files"] == ["llama-b12939-bin-win-vulkan-x64.zip"]
    assert builds["an Intel Arc card"]["files"] == ["llama-b12939-bin-win-vulkan-x64.zip"]
    assert builds["Intel graphics built into the processor"]["files"] == ["llama-b12939-bin-win-cpu-x64.zip"]
    assert builds["no graphics card"]["files"] == ["llama-b12939-bin-win-cpu-x64.zip"]
    assert builds["an AMD card, AMD ROCm chosen by hand"]["files"] == ["llama-b12939-bin-win-rocm-10.0-x64.zip"]
    assert builds["an Intel Arc card, Intel SYCL chosen by hand"]["files"] == ["llama-b12939-bin-win-sycl-x64.zip"]


def test_builds_check_covers_every_engine_type_architect_offers():
    chosen = {expected for _, _, _, expected, _ in e2e.BUILD_CASES}
    assert chosen == set(schema.BACKENDS)
    # ...as a Windows PC, whatever system runs the check.
    assert (e2e.BUILDS_PLATFORM, e2e.BUILDS_MACHINE) == ("win32", "AMD64")


@pytest.mark.parametrize("gone,named", [
    (["llama-b12939-bin-win-vulkan-x64.zip"], "an AMD card (auto): Architect would install the AMD ROCm 10.0 build"),
    (["llama-b12939-bin-win-vulkan-x64.zip"], "a recent NVIDIA card (auto): no Vulkan build to fall back on"),
    (["cudart-llama-bin-win-cuda-13.5-x64.zip", "cudart-llama-bin-win-cuda-12.4-x64.zip"],
     "an older NVIDIA card with a CUDA 12 driver (auto): Architect would install the Vulkan build, not the CUDA"),
    (["llama-b12939-bin-win-cuda-13.5-x64.zip", "llama-b12939-bin-win-cuda-12.4-x64.zip"],
     "a recent NVIDIA card (auto): Architect would install the Vulkan build, not the CUDA"),
    (["llama-b12939-bin-win-rocm-10.0-x64.zip"], "AMD ROCm chosen by hand (hip): llama.cpp b12939 has no AMD ROCm"),
    (["llama-b12939-bin-win-sycl-x64.zip"], "Intel SYCL chosen by hand (sycl): llama.cpp b12939 has no Intel SYCL"),
    (["llama-b12939-bin-win-cpu-x64.zip"], "no graphics card (auto): llama.cpp b12939 has no CPU build"),
])
def test_builds_check_names_the_pc_left_without_a_download(gone, named):
    with pytest.raises(e2e.Fail) as err:
        e2e.plan_builds(release(_without(*gone)))
    assert str(err.value).startswith("llama.cpp b12939: Architect finds no complete download for: ")
    assert named in str(err.value)


def test_builds_check_fails_when_llama_cpp_renames_its_downloads():
    renamed = [n.replace("-bin-win-", "-windows-") for n in B12939]
    with pytest.raises(e2e.Fail, match="a recent NVIDIA card"):
        e2e.plan_builds(release(renamed))


def test_builds_check_rejects_files_that_are_not_fully_listed():
    rel = release(B12939)
    next(a for a in rel.assets if a.name == "llama-b12939-bin-win-vulkan-x64.zip").url = ""
    with pytest.raises(e2e.Fail, match=r"an AMD card \(auto\): incomplete files in the release list: "
                                       r"llama-b12939-bin-win-vulkan-x64.zip"):
        e2e.plan_builds(rel)


def test_builds_check_uses_an_older_release_while_the_newest_is_still_uploading():
    """As Architect does (engine._plan): a nightly whose files are still being uploaded is no failure."""
    newest = release(["llama-b12940-bin-win-cpu-x64.zip"], tag="b12940")
    newest.older = [release(B12939)]
    builds = {b["pc"]: b["build"] for b in e2e.plan_builds(newest)}
    assert builds["a recent NVIDIA card"] == "b12939 CUDA 13.5"
    assert builds["no graphics card"] == "b12940 CPU"


def test_builds_check_asks_as_architect_does_and_waits_once_for_the_rate_limit(monkeypatch):
    limited = engine._github_error(403, {"x-ratelimit-remaining": "0",
                                        "x-ratelimit-reset": str(int(time.time()) + 300)})
    answers: list[Any] = [limited, release(B12939)]
    slept: list[float] = []

    def latest() -> Any:
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    out = e2e.check_builds(latest=latest, rate_limit_wait=lambda: 90.0, sleep=slept.append)
    assert out["release"] == "b12939" and len(out["builds"]) == len(e2e.BUILD_CASES)
    assert slept and 90 <= slept[0] <= 100 and not answers

    answers[:] = [limited, limited]
    with pytest.raises(e2e.Fail, match="couldn't read llama.cpp's releases"):
        e2e.check_builds(latest=latest, rate_limit_wait=lambda: 1.0, sleep=lambda s: None)
    answers[:] = [schema.UserError("Architect couldn't reach GitHub to look for llama.cpp.", 503)]
    with pytest.raises(e2e.Fail, match="couldn't reach GitHub"):
        e2e.check_builds(latest=latest, rate_limit_wait=lambda: pytest.fail("waited"), sleep=lambda s: None)

    # Without a stand-in it asks through Architect's own Installer, as a Windows PC.
    asked: list[tuple[str, str]] = []

    async def fake_latest(self: Any) -> Any:
        asked.append((self.platform, self.machine))
        return release(B12939)

    monkeypatch.setattr(engine.Installer, "latest", fake_latest)
    assert e2e.check_builds()["release"] == "b12939"
    assert asked == [("win32", "AMD64")]


# ---------------------------------------------------------------------------
# The model catalog is still on Hugging Face (tools/e2e_real.py --check-catalog)
# ---------------------------------------------------------------------------

GB = 1_000_000_000
MODEL = {"id": "someone/Model-GGUF:Q4_K_M", "name": "Model", "sizeBytes": 20 * GB + 900_000_000}


def test_catalog_check_finds_the_model_file_as_hugging_face_lists_it():
    files = {"Model-UD-Q4_K_M.gguf": 20 * GB, "Model-UD-Q4_K_XL.gguf": 21 * GB, "Model-Q8_0.gguf": 36 * GB,
             "BF16/Model-BF16-00001-of-00002.gguf": 49 * GB, "BF16/Model-BF16-00002-of-00002.gguf": 20 * GB,
             "mmproj-BF16.gguf": 900_000_000, "mmproj-F32.gguf": 1_800_000_000,
             "imatrix_unsloth.gguf_file": 10_000, "README.md": 3_000}
    assert e2e.check_catalog_entry(MODEL, "Model-UD-Q4_K_M", files) == {"model": "Model", "pieces": 1, "GB": 20.0}
    # Without the picture projector, as a model that can't look at pictures counts it.
    assert e2e.check_catalog_entry({**MODEL, "sizeBytes": 20 * GB}, "Model-UD-Q4_K_M", files)["GB"] == 20.0


def test_catalog_check_adds_up_a_model_split_into_pieces_and_allows_a_same_size_twin():
    """Big models come in pieces in a folder; Unsloth sometimes also keeps an identical "UD-" copy
    of the same quant, which is harmless whichever of the two llama.cpp fetches."""
    sizes = [10_943_552, 15 * GB, 5 * GB - 10_943_552]
    files = {f"{folder}/Model-{folder}-{i:05d}-of-00003.gguf": n
             for folder in ("Q4_K_M", "UD-Q4_K_M") for i, n in enumerate(sizes, 1)}
    assert e2e.check_catalog_entry(MODEL, "Model-Q4_K_M", files) == {"model": "Model", "pieces": 3, "GB": 20.0}


def test_catalog_check_fails_when_the_quant_could_fetch_another_model():
    """The ":Q4_K_M" of a catalog id must not also match a small extra file, such as the MTP
    heads some repositories now carry: llama.cpp could download that instead of the model."""
    files = {"Model-UD-Q4_K_M.gguf": 20 * GB, "MTP/Model-MTP-Q4_K_M.gguf": 240_000_000,
             "MTP/mtp-Model-Q8_0.gguf": 400_000_000, "mmproj-F16.gguf": 900_000_000}
    with pytest.raises(e2e.Fail, match=r"Model: in someone/Model-GGUF, “:Q4_K_M” could also mean "
                                       r"Model-MTP-Q4_K_M \(0\.2 GB\)$"):
        e2e.check_catalog_entry(MODEL, "Model-UD-Q4_K_M", files)
    # An MTP head of another quant doesn't matter.
    del files["MTP/Model-MTP-Q4_K_M.gguf"]
    assert e2e.check_catalog_entry(MODEL, "Model-UD-Q4_K_M", files)["pieces"] == 1


def test_catalog_check_fails_when_the_file_is_gone_or_its_size_changed():
    with pytest.raises(e2e.Fail, match=r"^Model: someone/Model-GGUF no longer has Model-UD-Q4_K_M\.gguf$"):
        e2e.check_catalog_entry(MODEL, "Model-UD-Q4_K_M", {"Model-Q4_K_M.gguf": 20 * GB, "mmproj-F16.gguf": 1})
    with pytest.raises(e2e.Fail, match=r"^Model: Model-UD-Q4_K_M is 25\.0 GB on Hugging Face, the catalog says "
                                       r"20\.9 GB$"):
        e2e.check_catalog_entry(MODEL, "Model-UD-Q4_K_M", {"Model-UD-Q4_K_M.gguf": 25 * GB,
                                                           "mmproj-F16.gguf": 900_000_000})
    # (a re-upload that changes the size a little is fine)
    assert e2e.check_catalog_entry(MODEL, "Model-UD-Q4_K_M", {"Model-UD-Q4_K_M.gguf": 21 * GB})["GB"] == 21.0


class _Page:
    """One page of a Hugging Face file list, as urllib.request.urlopen returns it."""

    def __init__(self, items: list[dict], link: str = "") -> None:
        self.body = json.dumps(items).encode()
        self.headers = {"Link": link} if link else {}

    def read(self) -> bytes:
        return self.body

    def __enter__(self) -> _Page:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_hugging_face_file_list_is_read_page_after_page():
    asked: list[tuple[str, Any, Any]] = []
    next_url = "https://huggingface.co/api/models/someone/Model-GGUF/tree/main?recursive=true&cursor=abc"
    pages = [
        _Page([{"type": "directory", "path": "BF16", "size": 0},
               {"type": "file", "path": "BF16/Model-BF16-00001-of-00002.gguf", "size": 135,
                "lfs": {"size": 49 * GB}},
               {"type": "file", "path": "README.md", "size": 3_000}],
              link=f'<{next_url}>; rel="next"'),
        _Page([{"type": "file", "path": "BF16/Model-BF16-00002-of-00002.gguf", "size": 135,
                "lfs": {"size": 20 * GB}}, "not a file entry"]),
    ]

    def opener(req: Any, timeout: float) -> _Page:
        asked.append((req.full_url, req.get_header("User-agent"), timeout))
        return pages.pop(0)

    assert e2e.hf_files("someone/Model-GGUF", opener=opener) == {
        "BF16/Model-BF16-00001-of-00002.gguf": 49 * GB, "README.md": 3_000,
        "BF16/Model-BF16-00002-of-00002.gguf": 20 * GB}
    assert [url for url, _ua, _t in asked] == [
        "https://huggingface.co/api/models/someone/Model-GGUF/tree/main?recursive=true", next_url]
    assert all(ua == "Architect-e2e" and t == 30 for _url, ua, t in asked)
    assert not pages


def _catalog_as_listed() -> dict[str, dict[str, int]]:
    """Each catalog repository with just the file its catalog entry expects."""
    models = e2e._architect_models()
    return {e["id"].rpartition(":")[0]: {models._CATALOG_FILES[e["id"]] + ".gguf": e["sizeBytes"]}
            for e in models.CATALOG}


def test_catalog_check_goes_through_every_model_and_asks_hugging_face_again_once():
    from architect import models

    listed = _catalog_as_listed()
    assert len(listed) == len(models.CATALOG) == len(models._CATALOG_FILES)
    failed_once: set[str] = set()
    slept: list[float] = []

    def files(repo: str) -> dict[str, int]:
        if repo not in failed_once:
            failed_once.add(repo)
            raise OSError("timed out")
        return listed[repo]

    out = e2e.check_catalog(files=files, sleep=slept.append)
    assert [m["model"] for m in out["models"]] == [e["name"] for e in models.CATALOG]
    assert slept == [5] * len(models.CATALOG)


def test_catalog_check_names_every_model_that_doesnt_match():
    from architect import models

    first, second, third = (e["id"].rpartition(":")[0] for e in models.CATALOG[:3])
    listed = _catalog_as_listed()
    listed[first] = {}
    listed[second] = {**listed[second], "MTP/Model-MTP-Q4_K_M.gguf": 240_000_000}

    def files(repo: str) -> dict[str, int]:
        if repo == third:
            raise ValueError("not JSON")
        return listed[repo]

    with pytest.raises(e2e.Fail) as err:
        e2e.check_catalog(files=files, sleep=lambda s: None)
    msg = str(err.value)
    assert msg.startswith("The model catalog doesn't match Hugging Face: ")
    names = [e["name"] for e in models.CATALOG[:3]]
    assert f"{names[0]}: {first} no longer has" in msg
    assert f"{names[1]}: in {second}, “:Q4_K_M” could also mean Model-MTP-Q4_K_M (0.2 GB)" in msg
    assert f"{names[2]}: Hugging Face didn't list {third} (not JSON)" in msg
    assert msg.count("; ") == 2


def test_catalog_check_runs_from_the_command_line(monkeypatch, capsys):
    monkeypatch.setattr(e2e, "hf_files", lambda repo: _catalog_as_listed()[repo])
    monkeypatch.setattr(sys, "argv", ["e2e_real.py", "--check-catalog"])
    assert e2e.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and len(out["models"]) == len(e2e._architect_models().CATALOG)


# ---------------------------------------------------------------------------
# The installer check (tools/e2e_real.py --installer) and what it relies on
# ---------------------------------------------------------------------------


def _iss_setup(key: str) -> str:
    line = next(ln for ln in _iss_section("Setup") if ln.split("=", 1)[0].strip() == key)
    return line.split("=", 1)[1].strip()


def test_installer_and_architect_agree_on_the_start_with_windows_entry():
    entries = [_iss_entry(ln) for ln in _iss_section("Registry")]
    run = [e for e in entries if e["ValueName"] == winsys.RUN_VALUE]
    assert len(run) == 1, "the uninstaller must remove the Run value Architect writes"
    assert run[0]["Root"] == "HKCU" and run[0]["Subkey"] == winsys.RUN_KEY
    assert "uninsdeletevalue" in run[0]["Flags"].split()
    assert (e2e.RUN_KEY, e2e.RUN_VALUE) == (winsys.RUN_KEY, winsys.RUN_VALUE)


def test_installer_looks_for_the_mutex_a_running_architect_holds():
    name = inspect.signature(winsys.single_instance).parameters["name"].default
    code = (ROOT / "packaging" / "installer.iss").read_text(encoding="utf-8")
    assert f"'Local\\{name}'" in code
    # A custom data folder gets its own name; the normal install must use the default one.
    assert inspect.signature(winsys.instance_running).parameters["name"].default == name


def test_installer_check_knows_where_setup_puts_things():
    assert _iss_setup("DefaultDirName") == "{localappdata}\\" + "\\".join(e2e.INSTALL_DIR)
    assert _iss_setup("PrivilegesRequired") == "lowest"  # no administrator prompt: it can run silently
    shortcuts = [_iss_entry(ln) for ln in _iss_section("Icons")]
    assert shortcuts[0]["Name"] == "{userprograms}\\" + e2e.START_MENU_SHORTCUT[-1].removesuffix(".lnk")
    assert e2e.DEFAULT_PORT == config.DEFAULT_PORT
    assert Paths.standard().data_dir.name.lower() in {e2e.DATA_DIR[-1].lower(), architect.APP_ID}
    # Installing over an older copy first removes its modules, so none of them lingers.
    assert [_iss_entry(ln)["Name"] for ln in _iss_section("InstallDelete")] == ["{app}\\_internal"]
    assert _iss_entry(_iss_section("Files")[0])["DestDir"] == "{app}"
    # "Open Architect now" must not run after a silent install: the check would wait for it forever.
    # The only entries that do run then are Architect's own self-update restarts, which run only when
    # Architect started Setup with /RELAUNCH= (architect/selfupdate.py); the check doesn't pass it.
    run = [_iss_entry(ln) for ln in _iss_section("Run")]
    assert all("skipifsilent" in e["Flags"].split() or e.get("Check", "").startswith("RelaunchWanted(")
               for e in run)
    assert e2e.setup_command(Path("Setup.exe"), Path("out") / "install.log") == [
        "Setup.exe", "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", f"/LOG={Path('out') / 'install.log'}"]


@pytest.mark.skipif(sys.platform == "win32", reason="on Windows the check really installs Architect")
def test_installer_check_refuses_to_run_off_windows(tmp_path):
    out = e2e.check_installer(str(tmp_path / "Architect-Setup-v1.2.3.exe"), str(tmp_path / "logs"))
    assert out["ok"] is False and "only works on Windows" in out["error"]
    assert not (tmp_path / "logs").exists()


class FakeWindows:
    """A stand-in for the Windows PC the installer check runs on: Setup and the uninstaller put
    and remove files, a started Architect answers on its port and registers "start with Windows".
    ``broken`` names one thing that goes wrong, to see that the check notices."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str = ""):
        self.broken = broken
        self.local, self.roaming = tmp_path / "Local", tmp_path / "Roaming"
        self.app = self.local / "Programs" / "Architect"
        self.data = self.local / "Architect"
        self.shortcut = self.roaming.joinpath(*e2e.START_MENU_SHORTCUT)
        self.setup = tmp_path / "Architect-Setup-v1.2.3.exe"
        self.setup.write_bytes(b"MZ")
        self.run_value: str | None = None
        self.procs: list[FakeWindows.Proc] = []
        self.events: list[str] = []
        monkeypatch.setenv("LOCALAPPDATA", str(self.local))
        monkeypatch.setenv("APPDATA", str(self.roaming))
        monkeypatch.setattr(e2e.subprocess, "run", self.run)
        monkeypatch.setattr(e2e.subprocess, "Popen", self.popen)
        monkeypatch.setattr(e2e, "run_value", lambda: self.run_value)
        monkeypatch.setattr(e2e, "_answers", lambda port: port == config.DEFAULT_PORT and self.running())
        monkeypatch.setattr(e2e, "start_architect", lambda exe, home, port: self.popen([exe, "--home", str(home)]))
        monkeypatch.setattr(e2e, "Client", lambda port: self)
        monkeypatch.setattr(e2e, "check_web_app", lambda c: {"files": 29})
        # A clock that moves only when the check waits, so a wait that never ends ends at once.
        clock = [1000.0]
        monkeypatch.setattr(e2e.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
        monkeypatch.setattr(e2e.time, "monotonic", lambda: clock[0])

    class Proc:
        def __init__(self) -> None:
            self.code: int | None = None

        def poll(self) -> int | None:
            return self.code

        def wait(self, timeout: float | None = None) -> int:
            if self.code is None:
                raise subprocess.TimeoutExpired("Architect.exe", timeout or 0)
            return self.code

        def terminate(self) -> None:
            self.code = 1

        kill = terminate

    def running(self) -> bool:
        return any(p.code is None for p in self.procs)

    def ok(self, method: str, path: str) -> dict:  # the Client of the quick check
        return {"app": "architect", "version": "1.2.3"}

    def popen(self, cmd: list[str], **kw: Any) -> FakeWindows.Proc:
        assert Path(cmd[0]) == self.app / "Architect.exe" and (self.app / "Architect.exe").exists()
        self.events.append("start" if "--home" not in cmd else "start in a separate data folder")
        if "--home" not in cmd:  # the normal data folder: first launch registers start with Windows
            self.data.mkdir(parents=True, exist_ok=True)
            if self.broken != "no run value":
                self.run_value = f'"{self.app / "Architect.exe"}" --autostart'
        self.procs.append(self.Proc())
        return self.procs[-1]

    def run(self, cmd: list[str], timeout: float | None = None) -> Any:
        if Path(cmd[0]) == self.app / "Architect.exe" and cmd[1:] == ["--quit"]:
            self.events.append("quit")
            self.stop_all()
            return subprocess.CompletedProcess(cmd, 0)
        assert cmd[1:4] == ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"] and cmd[4].startswith("/LOG=")
        if Path(cmd[0]) == self.setup:
            self.events.append("setup" + (" over a running Architect" if self.running() else ""))
            if self.broken != "setup leaves Architect running":
                self.stop_all()
            for f in ("Architect.exe", "unins000.exe", "_internal/architect/web/index.html"):
                (self.app / f).parent.mkdir(parents=True, exist_ok=True)
                (self.app / f).write_bytes(b"x")
            self.shortcut.parent.mkdir(parents=True, exist_ok=True)
            self.shortcut.write_bytes(b"x")
            if "/RELAUNCH=tray" in cmd and self.broken != "no relaunch":  # installer.iss [Run]
                self.events.append("setup starts Architect again")
                self.procs.append(self.Proc())
            return subprocess.CompletedProcess(cmd, 3 if self.broken == "setup fails" else 0)
        assert Path(cmd[0]) == self.app / "unins000.exe"
        self.events.append("uninstall" + (" while Architect runs" if self.running() else ""))
        self.stop_all()
        for f in self.app.rglob("*"):
            if f.is_file():
                f.unlink()
        if self.broken != "shortcut left":
            self.shortcut.unlink()
        if self.broken != "run value left":
            self.run_value = None
        if self.broken == "data removed":
            self.data.rmdir()
        return subprocess.CompletedProcess(cmd, 0)

    def stop_all(self) -> None:
        for p in self.procs:
            p.code = 0 if p.code is None else p.code


def test_installer_check_installs_upgrades_over_a_running_architect_and_uninstalls(tmp_path, monkeypatch):
    pc = FakeWindows(tmp_path, monkeypatch)
    out = e2e.check_installer(str(pc.setup), str(tmp_path / "logs"), platform="win32")
    assert out.get("error") is None and out["ok"] is True
    assert pc.events == ["setup", "start in a separate data folder", "start", "setup over a running Architect",
                         "start", "setup over a running Architect", "setup starts Architect again", "quit",
                         "start", "uninstall while Architect runs"]
    assert [s["step"] for s in out["steps"]] == [
        "installed", "installed copy serves the web app", "start with Windows registered",
        "installed over a running Architect", "self-update restarted Architect", "uninstalled"]
    assert out["steps"][1] == {"step": "installed copy serves the web app", "files": 29, "version": "1.2.3"}
    assert not pc.running() and pc.data.is_dir()


@pytest.mark.parametrize("broken,error", [
    ("setup fails", "Setup ended with exit code 3 (see install.log)"),
    ("no run value", "\"start with Windows\" isn't registered for the installed Architect"),
    ("setup leaves Architect running", "the running Architect was not closed"),
    ("no relaunch", "waiting for Setup to start Architect again after a self-update"),
    ("shortcut left", "the uninstaller left behind: the Start menu shortcut"),
    ("run value left", "the uninstaller left behind: the start-with-Windows entry"),
    ("data removed", "chats and settings must be kept"),
])
def test_installer_check_notices_what_goes_wrong(tmp_path, monkeypatch, broken, error):
    pc = FakeWindows(tmp_path, monkeypatch, broken)
    out = e2e.check_installer(str(pc.setup), str(tmp_path / "logs"), platform="win32")
    assert out["ok"] is False and error in out["error"]
    assert not pc.running()  # whatever happened, no Architect is left running


def test_installer_check_refuses_a_pc_that_already_has_architect(tmp_path, monkeypatch):
    pc = FakeWindows(tmp_path, monkeypatch)
    (pc.app).mkdir(parents=True)
    (pc.app / "Architect.exe").write_bytes(b"x")
    out = e2e.check_installer(str(pc.setup), str(tmp_path / "logs"), platform="win32")
    assert out["ok"] is False and "already installed or running" in out["error"]
    assert pc.events == [] and (pc.app / "Architect.exe").exists()  # nothing was run, nothing removed


def test_built_app_bundles_the_web_app_and_the_modules_the_launcher_imports_late():
    spec = (ROOT / "packaging" / "architect.spec").read_text(encoding="utf-8")
    assert re.search(r'datas=\[\(str\(ROOT / "architect" / "web"\), "architect/web"\)\]', spec)
    hidden = re.search(r"hiddenimports=\[(.*?)\]", spec, re.S)
    assert hidden and {"architect.main", "architect.app", "architect.gateway", "architect.remote"} <= set(
        re.findall(r'"([^"]+)"', hidden.group(1)))
    # The folder the spec bundles is the one Architect serves, and it is complete.
    web = ROOT / "architect" / "web"
    assert all((web / f).is_file() for f in ("index.html", "manifest.webmanifest", "sw.js", "assets/app.js"))
    # The version shown by Windows comes from architect/__init__.py, not from a second copy.
    assert 'ROOT / "architect" / "__init__.py"' in spec


def test_ci_runs_the_installer_between_building_and_publishing_it():
    windows = _ci_jobs(_ci_text())["windows"]
    order = [windows.index(mark) for mark in (
        "pyinstaller packaging/architect.spec",
        "tools/e2e_real.py --exe dist/Architect/Architect.exe",
        "packaging\\installer.iss",
        'tools/e2e_real.py --installer "dist/Architect-Setup-v${{ steps.ver.outputs.version }}.exe"',
        "Compress-Archive",
        "name: Architect-v${{ steps.ver.outputs.version }}-windows")]
    assert order == sorted(order)


# ---------------------------------------------------------------------------
# CI: when it runs, the tag check, the release job, the iPhone app
# ---------------------------------------------------------------------------


def _ios_text() -> str:
    return (ROOT / ".github" / "workflows" / "ios.yml").read_text(encoding="utf-8")


def _triggers(text: str) -> str:
    """The workflow's ``on:`` block."""
    m = re.search(r"^on:\n((?:(?: .*)?\n)+)", text, re.M)
    assert m
    return m.group(1)


def _run_script(step: str) -> str:
    """The shell script of a step written as ``run: |``."""
    m = re.search(r"^ {8}run: \|\n((?:(?: {10}.*)?\n)+)", step, re.M)
    assert m, step
    return "".join(ln[10:] if ln.strip() else "\n" for ln in m.group(1).splitlines(keepends=True))


def test_windows_and_mac_builds_run_only_for_releases_tags_and_by_hand():
    """The Windows and Mac jobs are slow (and a private copy of the repository pays double for
    Windows minutes and ten times for macOS minutes): no daily schedule, and the two jobs run only
    when a release is built or someone asks."""
    text = _ci_text()
    assert "schedule:" not in _triggers(text)
    jobs = _ci_jobs(text)
    want = ("    if: needs.linux.outputs.publish == 'true' || github.event_name == 'workflow_dispatch' "
            "|| github.ref_type == 'tag'")
    for name in ("windows", "mac"):
        assert want in jobs[name].splitlines(), name
    assert "tools/e2e_real.py --check-builds" in jobs["windows"]
    assert not re.search(r"^    if: ", jobs["linux"], re.M)


def test_a_manual_run_checks_the_model_catalog_against_hugging_face():
    """The weekly checks (manual runs) find a catalog model that Hugging Face renamed, removed or
    resized, or whose ":QUANT" could fetch another file; a release never waits on Hugging Face."""
    steps = _workflow_steps(_ci_jobs(_ci_text())["windows"])
    [step] = [s for s in steps if re.search(r"^ {8}run: python tools/e2e_real\.py --check-catalog$", s, re.M)]
    assert "        if: github.event_name == 'workflow_dispatch'\n" in step
    assert "continue-on-error" not in step
    assert steps.index(step) == len(steps) - 2  # the last step before "The Python tests passed"


def test_a_manual_run_builds_after_failed_python_tests_but_does_not_end_green():
    """A manual run goes on to the test build when a Python test fails (continue-on-error), and
    its last step fails the job then: a run that looks green must have passed its tests (failed
    tests inside a green job once went unnoticed for days)."""
    jobs = _ci_jobs(_ci_text())
    for name in ("windows", "mac"):
        steps = _workflow_steps(jobs[name])
        tests = [s for s in steps if re.match(r" {6}- name: Python tests ", s)]
        assert len(tests) == 1, name
        assert "        id: tests\n" in tests[0], name
        assert "        continue-on-error: ${{ github.event_name == 'workflow_dispatch' }}\n" in tests[0], name
        assert steps[-1].startswith("      - name: The Python tests passed\n"), name
        assert "        if: steps.tests.outcome == 'failure'\n" in steps[-1], name
        assert re.search(r"^ {10}exit 1$", steps[-1], re.M), name


def _tag_check() -> str:
    steps = _workflow_steps(_ci_jobs(_ci_text())["linux"])
    assert "actions/checkout@" in steps[0]
    step = steps[1]  # before anything is installed or built
    assert "- name: The tag matches the version\n" in step
    assert re.search(r"^ {8}if: github\.ref_type == 'tag'$", step, re.M)
    return step


def test_ci_checks_the_tag_first_on_every_tag_and_hand_made_release():
    _tag_check()
    triggers = _triggers(_ci_text())
    assert re.search(r'^  push:\n    branches: \[main\]\n    tags: \["v\*"\]$', triggers, re.M)
    assert re.search(r"^  release:\n    types: \[published\]$", triggers, re.M)  # any tag name


@pytest.mark.skipif(sys.platform == "win32", reason="runs the workflow's bash script")
@pytest.mark.parametrize("tag,ok", [
    ("v{version}", True),
    ("{version}", False),  # a release made by hand without the "v": it would get no files
    ("v{version}.1", False),  # a tag pushed without raising the version in architect/__init__.py
    ("v0.0.1", False),
    ("release-{version}", False),
])
def test_ci_tag_check_fails_unless_the_tag_is_v_plus_the_version(tag, ok):
    tag = tag.format(version=architect.__version__)
    done = subprocess.run(["bash", "-euo", "pipefail", "-c", _run_script(_tag_check())], cwd=ROOT,
                          env={"PATH": "/usr/bin:/bin", "GITHUB_REF_NAME": tag}, capture_output=True, text=True,
                          timeout=30)
    assert (done.returncode == 0) is ok, done.stdout + done.stderr
    if not ok:
        assert done.stdout.startswith(f'::error::The tag is "{tag}", but architect/__init__.py says version '
                                      f'"{architect.__version__}". A release must be tagged "v{architect.__version__}".')


def test_release_job_waits_for_windows_the_mac_and_the_iphone_app_and_keeps_its_token_to_itself():
    jobs = _ci_jobs(_ci_text())
    release_job = jobs["release"]
    assert re.search(r"^    needs: \[linux, windows, mac, ios\]$", release_job, re.M)
    assert re.search(r"^    timeout-minutes: \d+$", release_job, re.M)
    # A run publishes for a version tag, or for a push to main whose version has no release yet.
    assert re.search(r"^    if: needs\.linux\.outputs\.publish == 'true'$", release_job, re.M)
    # The iPhone app is built for every run that publishes, by the workflow that runs for ios/ changes.
    assert re.search(r"^    needs: linux$", jobs["ios"], re.M)
    assert re.search(r"^    if: needs\.linux\.outputs\.publish == 'true'$", jobs["ios"], re.M)
    assert re.search(r"^    uses: \./\.github/workflows/ios\.yml$", jobs["ios"], re.M)
    assert re.search(r"^  workflow_call:$", _triggers(_ios_text()), re.M)
    # A push to main creates the tag on the tested commit and never replaces a published release.
    assert '--target "$GITHUB_SHA"' in release_job and 'if [ "$GITHUB_REF_TYPE" != "tag" ]; then' in release_job
    # The release build of the iPhone app and ios.yml's own run for the same push must not cancel
    # each other (github.workflow is the caller's name inside a called workflow).
    assert re.search(r"^  group: ios-\$\{\{ github\.workflow \}\}-\$\{\{ github\.ref \}\}$", _ios_text(), re.M)


def _plan_step() -> str:
    steps = _workflow_steps(_ci_jobs(_ci_text())["linux"])
    step = next(s for s in steps if "- name: Decide whether this run publishes a release\n" in s)
    assert steps.index(step) == 2  # right after the tag check, before anything is installed
    return step


@pytest.mark.skipif(sys.platform == "win32", reason="runs the workflow's bash script")
@pytest.mark.parametrize("ref_type,event,ref,gh,publish", [
    ("tag", "push", "refs/tags/v{version}", "exists", "true"),      # a version tag always publishes
    ("branch", "push", "refs/heads/main", "missing", "true"),       # the version was raised on main
    ("branch", "push", "refs/heads/main", "exists", "false"),       # an ordinary push to main
    ("branch", "schedule", "refs/heads/main", "missing", "false"),  # the daily run never publishes
    ("branch", "workflow_dispatch", "refs/heads/main", "missing", "false"),
    ("branch", "pull_request", "refs/pull/7/merge", "missing", "false"),
    ("branch", "push", "refs/heads/main", "broken", None),          # GitHub unreachable: stop, don't guess
])
def test_ci_publishes_a_new_version_from_main_exactly_once(tmp_path, ref_type, event, ref, gh, publish):
    fake = tmp_path / "bin" / "gh"
    fake.parent.mkdir()
    fake.write_text({"exists": "#!/bin/sh\necho '{}'\n",
                     "missing": "#!/bin/sh\necho 'gh: Not Found (HTTP 404)' >&2\nexit 1\n",
                     "broken": "#!/bin/sh\necho 'gh: Server Error (HTTP 502)' >&2\nexit 1\n"}[gh], encoding="utf-8")
    fake.chmod(0o755)
    out = tmp_path / "out"
    ref = ref.format(version=architect.__version__)
    env = {"PATH": f"{fake.parent}:/usr/bin:/bin", "GITHUB_REF_TYPE": ref_type, "GITHUB_EVENT_NAME": event,
           "GITHUB_REF": ref, "GITHUB_REF_NAME": ref.rsplit("/", 1)[-1], "GH_REPO": "someone/Architect",
           "GITHUB_OUTPUT": str(out)}
    done = subprocess.run(["bash", "-euo", "pipefail", "-c", _run_script(_plan_step())], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=30)
    if publish is None:
        assert done.returncode != 0 and "::error::" in done.stdout and not out.exists()
        return
    assert done.returncode == 0, done.stdout + done.stderr
    assert out.read_text(encoding="utf-8") == f"tag=v{architect.__version__}\npublish={publish}\n"


@pytest.mark.parametrize("text", [_ci_text(), _ios_text()], ids=["ci.yml", "ios.yml"])
def test_no_checkout_leaves_the_jobs_token_in_git_settings(text):
    checkouts = [s for s in _workflow_steps(text) if "actions/checkout@" in s]
    assert checkouts
    for s in checkouts:
        assert re.search(r"^ {8}with:\n(?: {10}.*\n)*? {10}persist-credentials: false$", s, re.M), s
    for job in re.split(r"^  [A-Za-z0-9_-]+:\n", text.split("\njobs:\n", 1)[1], flags=re.M)[1:]:
        if "    steps:\n" in job:
            assert re.search(r"^    timeout-minutes: \d+$", job, re.M), job[:200]


def test_iphone_app_is_built_when_ios_changes_and_only_the_committed_project_counts():
    text = _ios_text()
    triggers = _triggers(text)
    for event in ("push:\n    branches: [main]", "pull_request:"):
        assert re.search(rf'^  {re.escape(event)}\n    paths:\n      - "ios/\*\*"$', triggers, re.M), event
    assert not re.search(r"^    tags:", triggers, re.M)  # tags come through ci.yml (workflow_call)
    steps = _workflow_steps(text)
    last = steps[-1]
    assert re.search(r"^ {8}if: always\(\) && steps\.handwritten\.outcome != 'success'$", last, re.M)
    assert "exit 1" in last
    # The XcodeGen build only helps to tell a broken project file from broken code.
    assert "steps.xcodegen.outcome" not in last
    generated = next(s for s in steps if "xcodegen generate" in s)
    assert "continue-on-error: true" in generated


# ---------------------------------------------------------------------------
# Pinned versions: what a release is built from
# ---------------------------------------------------------------------------

_PIN_RE = re.compile(r"^([A-Za-z0-9._-]+)==(\d+(?:\.\d+)*)$")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirements(name: str) -> list[str]:
    lines = [ln.split("#", 1)[0].strip() for ln in (ROOT / name).read_text(encoding="utf-8").splitlines()]
    return [ln for ln in lines if ln]


def _locked() -> dict[str, tuple[int, ...]]:
    pins: dict[str, tuple[int, ...]] = {}
    for ln in _requirements("requirements-lock.txt"):
        m = _PIN_RE.match(ln)
        assert m, f"requirements-lock.txt: {ln!r} is not an exact pin (name==1.2.3)"
        assert _norm(m.group(1)) not in pins, ln
        pins[_norm(m.group(1))] = tuple(int(x) for x in m.group(2).split("."))
    return pins


def test_every_requirement_has_an_exact_version_in_the_lock_file():
    pins = _locked()
    wanted = [r for f in ("requirements.txt", "requirements-dev.txt") for r in _requirements(f) if not r.startswith("-")]
    assert len(wanted) >= 8
    for req in wanted:
        m = re.fullmatch(r'([A-Za-z0-9._-]+)>=(\d+(?:\.\d+)*)(?:; sys_platform == "darwin")?', req)
        assert m, f"{req!r}: expected name>=oldest version"
        name, oldest = _norm(m.group(1)), tuple(int(x) for x in m.group(2).split("."))
        assert name in pins, f"{m.group(1)} is not pinned in requirements-lock.txt"
        assert pins[name] >= oldest, req
    # What ends up inside Architect.exe besides the direct requirements, and what builds it on Windows.
    assert {"aiosignal", "frozenlist", "multidict", "yarl", "six", "pyinstaller-hooks-contrib", "pefile",
            "pywin32-ctypes"} <= set(pins)


def test_pdf_reading_is_pinned_and_bundled():
    """Project files: pypdf is the one new dependency, pinned like the others, and the modules
    Architect.exe --extract loads late are in the built program."""
    assert "pypdf" in _locked() and any(r.startswith("pypdf>=") for r in _requirements("requirements.txt"))
    spec = (ROOT / "packaging" / "architect.spec").read_text(encoding="utf-8")
    hidden = re.search(r"hiddenimports=\[(.*?)\],\n", spec, re.S)
    assert hidden and {"architect.extract", "architect.projects", "architect.tools.files"} <= set(
        re.findall(r'"([^"]+)"', hidden.group(1)))
    assert '*collect_submodules("pypdf")' in hidden.group(1)
    assert re.search(r"from PyInstaller\.utils\.hooks import .*\bcollect_submodules\b", spec)


def test_pyproject_and_requirements_name_the_same_dependencies():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    import tomllib

    deps = tomllib.loads(pyproject)["project"]["dependencies"]
    assert [d.replace(" ", "") for d in deps] == [r.replace(" ", "") for r in _requirements("requirements.txt")]
    assert _requirements("requirements-dev.txt")[0] == "-r requirements.txt"


def test_ci_installs_only_pinned_versions():
    text = _ci_text()
    installs = re.findall(r"^.*\bpip install\b.*$", text, re.M)
    assert len(installs) == 3  # the Linux tests, the Windows and the Mac release builds
    for line in installs:
        assert line.strip().endswith("pip install -r requirements-dev.txt -c requirements-lock.txt"), line
    assert text.count("requirements-lock.txt\n      ") >= 2  # part of each pip cache key
    assert re.search(r"npm install --no-save --no-package-lock playwright@\d+\.\d+\.\d+$", text, re.M)
    assert re.search(r"choco install innosetup --version=\d+\.\d+\.\d+ ", text)


def test_dependabot_watches_the_pinned_python_packages_and_the_actions():
    text = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    assert re.search(r"^version: 2$", text, re.M)
    watched = re.findall(r'^  - package-ecosystem: (\S+)\n    directory: "/"\n    schedule:\n      interval: (\S+)$',
                         text, re.M)
    assert watched == [("pip", "monthly"), ("github-actions", "monthly")]  # monthly: little noise for a one-person project
    assert (ROOT / "requirements-lock.txt").is_file()  # the pins the pip entry is there for


# ---------------------------------------------------------------------------
# One version number, everywhere
# ---------------------------------------------------------------------------

_FILE_NAME_RE = re.compile(r"Architect-(?:Setup-)?v(\d+\.\d+\.\d+)(?:-portable\.zip|\.exe)")


def _stated_versions() -> dict[str, list[str]]:
    """Every place outside architect/__init__.py that states Architect's version."""
    def read(rel: str) -> str:
        return (ROOT / rel).read_text(encoding="utf-8")

    def found(rel: str, pattern: str) -> list[str]:
        return re.findall(pattern, read(rel), re.M)

    out = {
        "pyproject.toml": found("pyproject.toml", r'^version = "([^"]+)"$'),
        "packaging/installer.iss": found("packaging/installer.iss", r'^\s*#define AppVersion "([^"]+)"$'),
        "ios/project.yml": found("ios/project.yml", r'^\s*MARKETING_VERSION: "([^"]+)"$'),
        "ios/Architect.xcodeproj/project.pbxproj": found("ios/Architect.xcodeproj/project.pbxproj",
                                                      r"^\s*MARKETING_VERSION = ([^;]+);$"),
        "tools/ui_preview.py": found("tools/ui_preview.py", r'^VERSION = "([^"]+)"$'),
        "docs/RELEASE_NOTES.md (heading)": re.findall(r"\A# Architect v(\S+)\n", read("docs/RELEASE_NOTES.md")),
    }
    for doc in ("README.md", "docs/SETUP.md", "docs/RELEASE_NOTES.md", "ios/README.md"):
        out[f"{doc} (file names)"] = _FILE_NAME_RE.findall(read(doc))
    return out


def test_every_place_that_states_the_version_agrees():
    stated = _stated_versions()
    for where in ("pyproject.toml", "packaging/installer.iss", "ios/project.yml", "tools/ui_preview.py",
                  "docs/RELEASE_NOTES.md (heading)"):
        assert stated[where] == [architect.__version__], where
    assert stated["ios/Architect.xcodeproj/project.pbxproj"] == [architect.__version__] * 2  # Debug and Release
    # The release notes name the two files of this release. A guide that names a numbered file
    # must name this release's (better: none, so it can't go stale).
    assert set(stated["docs/RELEASE_NOTES.md (file names)"]) == {architect.__version__}
    assert len(stated["docs/RELEASE_NOTES.md (file names)"]) >= 2
    for where, versions in stated.items():
        assert set(versions) <= {architect.__version__}, where


def test_ci_names_the_release_files_after_the_app_version():
    text = _ci_text()
    assert 'python -c "import architect; print(architect.__version__)"' in text
    assert '"/DAppVersion=${{ steps.ver.outputs.version }}" packaging\\installer.iss' in text
    assert _iss_setup("OutputBaseFilename") == "Architect-Setup-v{#AppVersion}"
    assert "dist/Architect-Setup-v${{ steps.ver.outputs.version }}.exe" in text
    assert "dist/Architect-v${{ steps.ver.outputs.version }}-portable.zip" in text


def test_architects_voice_is_pinned_and_bundled():
    """Architect's voice (architect.speech) runs sherpa-onnx in "Architect.exe --speak-worker": the
    package, its compiled module and onnxruntime's DLLs must be inside Architect.exe, and the
    version must stay on 1.13.x (2.0.x has no espeak frontend, so the voices can't speak)."""
    from architect import main as main_mod
    from architect import speech

    pins = _locked()
    assert pins.get("sherpa-onnx", (0,))[:2] == (1, 13) and pins.get("sherpa-onnx-core") == pins["sherpa-onnx"]
    assert any(r.startswith("sherpa-onnx>=") for r in _requirements("requirements.txt"))
    spec = (ROOT / "packaging" / "architect.spec").read_text(encoding="utf-8")
    assert '"architect.speech"' in spec and 'collect_submodules("sherpa_onnx")' in spec
    assert 'binaries=collect_dynamic_libs("sherpa_onnx")' in spec
    assert re.search(r"from PyInstaller\.utils\.hooks import .*\bcollect_dynamic_libs\b", spec)
    assert '"numpy"' in spec  # still left out: Architect's voice doesn't need it
    assert main_mod.SPEAK_FLAG == speech.WORKER_FLAG
