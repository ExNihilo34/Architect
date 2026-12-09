"""What screen control finds on this Windows desktop (design 8.5), for the Windows CI job and
for a developer's PC. It REPORTS and never fails: the exit code is 0 whatever it finds (except
for a crash of the probe itself), so a hosted runner without a usable desktop does not break
the build.

    python tools/screen_probe.py [--json]

Prints:

1. the input desktop's name, the main screen's size and scaling under the per-monitor DPI
   context, the virtual desktop, the pointer, whether this process runs as administrator, and
   what ``ScreenController.available()`` says (an elevated runner: "Architect was started as
   administrator");
2. a capture: its size and its share of black pixels;
3. the checks of "Check this PC" (``WinScreen.run_checks``), run even on an elevated runner:
   the pointer to five points, typing into a test window of Architect's own, a window of a known
   colour found in a capture and one with the capture exclusion absent, the hook seeing
   Architect's tagged probe key and an untagged Esc, the bar shown.

It moves the mouse pointer and types into its own window for a few seconds: don't use the PC
while it runs.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from architect import screen  # noqa: E402


def _desktop_name() -> str:
    from architect import winscreen

    api = winscreen._api()
    desk = api.user32.OpenInputDesktop(0, False, winscreen.DESKTOP_READOBJECTS)
    if not desk:
        return "(none: locked, or a secure desktop)"
    try:
        buf = ctypes.create_unicode_buffer(256)
        needed = winscreen.DWORD()
        if not api.user32.GetUserObjectInformationW(desk, winscreen.UOI_NAME, buf, ctypes.sizeof(buf),
                                                    ctypes.byref(needed)):
            return "(unreadable)"
        return buf.value
    finally:
        api.user32.CloseDesktop(desk)


def probe() -> dict[str, Any]:
    report: dict[str, Any] = {"platform": sys.platform}
    if sys.platform != "win32":
        report["note"] = "Not Windows: screen control is not available here, nothing to probe."
        return report
    from architect import winscreen

    ws = winscreen.WinScreen()
    ws.init_worker()
    controller = screen.ScreenController(ws, settings=lambda: {}, state=None, shots_dir=Path("."))
    report["desktop"] = _desktop_name()
    scaling, width, height = ws.display()
    report["screen"] = {"width": width, "height": height, "scaling": scaling, "virtual": list(ws._virtual())}
    report["pointer"] = list(ws.cursor())
    report["elevated"] = ws._own_elevated()
    report["available"] = controller.available() or "yes"
    try:
        grab = ws.capture()
        report["capture"] = {"width": grab.image.width, "height": grab.image.height,
                             "blackShare": round(screen.black_share(grab.image), 3)}
    except screen.ScreenError as exc:
        report["capture"] = {"error": str(exc)}
    report["foreground"] = ws.foreground()._asdict()
    report["windows"] = len(ws.windows())
    started = time.monotonic()
    problems = ws.run_checks()
    report["checks"] = {"problems": problems, "passed": not problems, "seconds": round(time.monotonic() - started, 1),
                        "captureExclusion": ws._excluded}
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report what screen control finds on this desktop.")
    parser.add_argument("--json", action="store_true", help="print only the JSON report")
    args = parser.parse_args(argv)
    try:
        report = probe()
    except Exception:  # noqa: BLE001 - a report, never a failure
        report = {"error": traceback.format_exc()}
    if args.json:
        print(json.dumps(report, default=str))
        return 0
    print("Screen control probe")
    print("====================")
    for key, value in report.items():
        print(f"{key}: {json.dumps(value, default=str)}")
    checks = report.get("checks") or {}
    if checks:
        print("Check this PC: " + ("passed" if checks.get("passed") else "problems: " + "; ".join(checks["problems"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
