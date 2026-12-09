"""Start helper programs (llama-server, nvidia-smi, tailscale, powershell) so
that on Windows no console window flashes up, and children can be killed
together with everything they started.

Windows uses Job Objects:
* ``app_job()`` is one job for the whole app with KILL_ON_JOB_CLOSE, so every
  child dies when Architect exits, even after a crash.
* ``Job()`` gives a group you can kill on demand (used for the llama-server
  router: killing the job also kills the model processes it started). A job can
  also cap the memory of each of its processes (the program that reads project
  files: ``architect.extract``).
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from typing import Any, Optional
from collections.abc import Sequence

IS_WINDOWS = sys.platform == "win32"

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
# For a program that isn't Architect's helper (the Edge window): don't pass on Architect's error mode.
# Helpers do inherit it (winsys.quiet_error_boxes), so a llama-server that can't find a DLL
# exits at once with a status Architect can explain, instead of waiting behind a Windows error box.
CREATE_DEFAULT_ERROR_MODE = 0x04000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x0100
# No "working in the background" pointer while a hidden helper starts (Windows shows one for up
# to a few seconds otherwise, which looks like the PC is busy, and shows in screen control's shots).
STARTF_FORCEOFFFEEDBACK = 0x00000080


def hidden_kwargs(*, low_priority: bool = False) -> dict[str, Any]:
    """Keyword arguments for subprocess/asyncio that hide console windows.

    ``low_priority``: on Windows the child starts at below-normal priority, so a long piece of
    work in it never slows what the PC does in front of the user. (Elsewhere a child that wants
    this lowers its own priority, with ``os.nice``.)"""
    if IS_WINDOWS:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW | STARTF_FORCEOFFFEEDBACK
        si.wShowWindow = 0  # SW_HIDE
        flags = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        if low_priority:
            flags |= BELOW_NORMAL_PRIORITY_CLASS
        return {"creationflags": flags, "startupinfo": si}
    return {"start_new_session": True}


def run(args: Sequence[str], timeout: float = 15.0, **kw: Any) -> subprocess.CompletedProcess:
    """Run a short helper and capture its output as text. Never raises for a
    non-zero exit; raises FileNotFoundError / subprocess.TimeoutExpired."""
    opts: dict[str, Any] = dict(capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=timeout, stdin=subprocess.DEVNULL)
    opts.update(hidden_kwargs())
    opts.update(kw)
    return subprocess.run(list(args), **opts)


async def run_async(args: Sequence[str], timeout: float = 15.0,
                    env: Optional[dict[str, str]] = None, cwd: Optional[str] = None) -> tuple[int, str]:
    """Async version of run(): returns (exit_code, combined_output). On
    timeout the process is killed and asyncio.TimeoutError is raised."""
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, env=env, cwd=cwd, **hidden_kwargs())
    app_job().assign(proc.pid)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await wait_exit(proc)
        raise
    return proc.returncode or 0, out.decode("utf-8", errors="replace")


async def wait_exit(proc: asyncio.subprocess.Process, poll: float = 0.05) -> int:
    """Like ``proc.wait()``, but returns as soon as the process itself has ended.

    Before Python 3.13, asyncio's ``wait()`` also waits until every pipe of the process is
    closed, so a child of the process that inherited its output pipe (llama-server's model
    processes, for example) holds it back for as long as that child lives. ``returncode`` is
    set the moment the process ends on every version, so that is what is watched here."""
    waiter = asyncio.ensure_future(proc.wait())
    try:
        while True:
            if proc.returncode is not None:
                return proc.returncode
            done, _ = await asyncio.wait({waiter}, timeout=poll)
            if done:
                return waiter.result()
    finally:
        if not waiter.done():
            waiter.cancel()


# ---------------------------------------------------------------------------
# Job objects
# ---------------------------------------------------------------------------

if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _BASIC_LIMIT(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BASIC_LIMIT),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _JobObjectExtendedLimitInformation = 9
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001

    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]


def job_limit_flags(kill_on_close: bool, memory_limit: Optional[int]) -> int:
    """The LimitFlags of a Windows job object with these settings (0: no limits to set)."""
    flags = 0
    if kill_on_close:
        flags |= JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if memory_limit:
        flags |= JOB_OBJECT_LIMIT_PROCESS_MEMORY
    return flags


class Job:
    """A group of processes that can be killed together. On non-Windows
    systems it falls back to killing each process group we were given.

    ``memory_limit`` (bytes, Windows only): no process in the job may commit more memory than
    this; an allocation beyond it fails inside that process (Python raises MemoryError)."""

    def __init__(self, kill_on_close: bool = True, memory_limit: Optional[int] = None):
        self._handle = None
        self._pids: list[int] = []
        self.memory_limit = memory_limit if memory_limit and memory_limit > 0 else None
        if IS_WINDOWS:
            h = _k32.CreateJobObjectW(None, None)
            if h:
                flags = job_limit_flags(kill_on_close, self.memory_limit)
                if flags:
                    info = _EXTENDED_LIMIT()
                    info.BasicLimitInformation.LimitFlags = flags
                    if self.memory_limit:
                        info.ProcessMemoryLimit = self.memory_limit
                    _k32.SetInformationJobObject(h, _JobObjectExtendedLimitInformation,
                                                 ctypes.byref(info), ctypes.sizeof(info))
                self._handle = h

    def assign(self, pid: int) -> None:
        self._pids.append(pid)
        if IS_WINDOWS and self._handle:
            ph = _k32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
            if ph:
                _k32.AssignProcessToJobObject(self._handle, ph)
                _k32.CloseHandle(ph)

    def terminate(self) -> None:
        """Kill every process in the job (and, on Windows, their children)."""
        if IS_WINDOWS and self._handle:
            _k32.TerminateJobObject(self._handle, 1)
            return
        import signal
        for pid in self._pids:
            try:
                if IS_WINDOWS:
                    # No job handle (creation failed or already closed): kill the tree.
                    run(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=10)
                else:
                    os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError, subprocess.SubprocessError):
                pass

    def close(self) -> None:
        if IS_WINDOWS and self._handle:
            _k32.CloseHandle(self._handle)
            self._handle = None


_APP_JOB: Optional[Job] = None


def app_job() -> Job:
    """The app-wide kill-on-close job (created on first use)."""
    global _APP_JOB
    if _APP_JOB is None:
        _APP_JOB = Job(kill_on_close=True)
    return _APP_JOB
