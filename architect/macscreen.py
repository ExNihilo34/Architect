"""Screen control on macOS: ``MacScreen``, the ``screen.ScreenBackend`` for a Mac.

The same rules as on Windows (``architect.screen`` decides everything; this file only does what
it is told), with the Mac's own tools, through PyObjC:

* **Pictures**: ``screencapture -x`` of the main display, in physical (Retina) pixels. The bar and
  the cross-hair ask macOS to be left out of captures (``NSWindowSharingNone``) and are also
  hidden for the moment of each capture, as on Windows when that request isn't honoured.
* **Windows**: ``CGWindowListCopyWindowInfo`` (front to back, normal windows only). The owner's
  name, lower case, is the "program" that the block lists check.
* **Input**: ``CGEvent`` mouse, keyboard and scroll events, posted to the HID event tap. Every event
  Architect sends carries ``ARCHITECT_TAG`` in ``kCGEventSourceUserData``.
* **Stop key**: a ``CGEventTap`` on a thread of its own ("screen-keys") with its own run loop. Esc
  that isn't Architect's own stops the run and is swallowed; F8 / F9 answer a question; any other
  key the person presses pauses the run. macOS switches off a tap that answers slowly; the tap is
  switched on again at once.
* **The bar and the cross-hair**: borderless, non-activating panels at the status-bar level,
  created and drawn on the main thread (the menu bar icon's AppKit run loop) through
  ``AppHelper.callAfter``. The picture is ``winscreen.render_bar``'s, the same as on Windows.
* **Heartbeat**: a "screen-ui" thread ticks every 100 ms; the beat counts only when the main thread
  answered, so a stuck main thread stops all input, as a stuck ui thread does on Windows.

Coordinates: everything ``screen`` sees is in physical pixels of the main display (top-left
origin), like the screenshot. Quartz events use points, AppKit uses points from the bottom left;
``_scale`` converts.

Screen control needs two permissions that only the person can give, in System Settings → Privacy
& Security: **Accessibility** (to send input and watch the stop key) and **Screen Recording** (to
see the screen). ``problem()`` names the missing one.

Imports on every system; nothing Mac-only is loaded until ``MacScreen`` is used on a Mac.
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import plistlib
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import Image

from architect.screen import (
    PROBLEM_BAR,
    PROBLEM_CAPTURE,
    PROBLEM_HOOK,
    PROBLEM_POINTER,
    PROBLEM_TYPING,
    VK_BACK,
    VK_CONTROL,
    VK_DELETE,
    VK_DOWN,
    VK_END,
    VK_ESCAPE,
    VK_F1,
    VK_HOME,
    VK_LEFT,
    VK_LWIN,
    VK_MENU,
    VK_NEXT,
    VK_PRIOR,
    VK_RETURN,
    VK_RIGHT,
    VK_SHIFT,
    VK_SPACE,
    VK_TAB,
    VK_UP,
    WHY_LOCKED,
    BarView,
    Grab,
    Rect,
    ScreenError,
    WindowInfo,
)

log = logging.getLogger(__name__)

IS_MAC = sys.platform == "darwin"

ARCHITECT_TAG = 0x4F52434C  # the same marker as on Windows, in kCGEventSourceUserData
WHY_ACCESSIBILITY = ("Architect needs the Accessibility permission (System Settings → Privacy & Security → "
                     "Accessibility)")
WHY_SCREEN_RECORDING = ("Architect needs the Screen Recording permission (System Settings → Privacy & Security → "
                        "Screen Recording)")
WHY_NO_MENU_BAR = "screen control needs Architect's menu bar icon (it doesn't run without a desktop)"

CORNER = 5  # physical pixels: the pointer this close to a corner of the main display stops the run
TICK = 0.1
UI_START_SECONDS = 3.0
PROBE_SECONDS = 0.2
BAR_GAP = 12  # points between the bar and the bottom of the screen (above the Dock)

# Windows virtual-key codes (what ``screen`` speaks) -> Mac virtual key codes (Carbon kVK_*).
# The Windows "Ctrl" is the Mac's Command key (Ctrl+C copies on Windows, Command+C on a Mac),
# "Alt" is Option, and the Windows key is the Mac's Control key.
MAC_KEYS: dict[int, int] = {
    VK_RETURN: 0x24, VK_TAB: 0x30, VK_SPACE: 0x31, VK_BACK: 0x33, VK_ESCAPE: 0x35, VK_DELETE: 0x75,
    VK_LEFT: 0x7B, VK_RIGHT: 0x7C, VK_DOWN: 0x7D, VK_UP: 0x7E,
    VK_HOME: 0x73, VK_END: 0x77, VK_PRIOR: 0x74, VK_NEXT: 0x79,
    VK_CONTROL: 0x37, VK_MENU: 0x3A, VK_SHIFT: 0x38, VK_LWIN: 0x3B,
}
_F_KEYS = (0x7A, 0x78, 0x63, 0x76, 0x60, 0x61, 0x62, 0x64, 0x65, 0x6D, 0x67, 0x6F)  # F1 .. F12
for _i, _code in enumerate(_F_KEYS):
    MAC_KEYS[VK_F1 + _i] = _code
_LETTERS = {  # A..Z and 0..9 on an ANSI keyboard
    "A": 0x00, "S": 0x01, "D": 0x02, "F": 0x03, "H": 0x04, "G": 0x05, "Z": 0x06, "X": 0x07, "C": 0x08, "V": 0x09,
    "B": 0x0B, "Q": 0x0C, "W": 0x0D, "E": 0x0E, "R": 0x0F, "Y": 0x10, "T": 0x11, "1": 0x12, "2": 0x13, "3": 0x14,
    "4": 0x15, "6": 0x16, "5": 0x17, "9": 0x19, "7": 0x1A, "8": 0x1C, "0": 0x1D, "O": 0x1F, "U": 0x20, "I": 0x22,
    "P": 0x23, "L": 0x25, "J": 0x26, "K": 0x28, "N": 0x2D, "M": 0x2E,
}
for _ch, _code in _LETTERS.items():
    MAC_KEYS[ord(_ch)] = _code
MAC_ESC, MAC_F8, MAC_F9, MAC_PROBE = 0x35, 0x64, 0x65, 0x5A  # the probe: F20, which no Mac keyboard has
_MODIFIER_FLAGS = {VK_CONTROL: 1 << 20, VK_MENU: 1 << 19, VK_SHIFT: 1 << 17, VK_LWIN: 1 << 18}  # Cmd Opt Shift Ctrl

# Programs a Mac person would never want an AI to drive (owner names, lower case), on top of
# screen.BLOCKED: they are added to the Windows lists by ``screen`` on a Mac.
MAC_BLOCKED = ("terminal", "iterm2", "warp", "ghostty", "kitty", "alacritty", "wezterm", "hyper", "tabby",
               "keychain access", "passwords", "1password", "bitwarden", "system settings", "system preferences",
               "securityagent", "loginwindow", "screensaverengine", "activity monitor", "script editor",
               "automator", "shortcuts", "installer", "disk utility", "migration assistant", "boot camp assistant",
               "screen sharing", "tailscale", "teamviewer", "anydesk", "rustdesk", "console", "directory utility")
MAC_APP_DIRS = (Path("/Applications"), Path("/System/Applications"), Path("/System/Applications/Utilities"),
                Path.home() / "Applications")


def mac_keys(keys: list[int]) -> tuple[list[int], int]:
    """(Mac key codes in press order, modifier flags held for the last key). Raises ScreenError
    for a key the Mac has no code for."""
    codes: list[int] = []
    flags = 0
    for vk in keys:
        code = MAC_KEYS.get(vk)
        if code is None:
            raise ScreenError("That key doesn't exist on a Mac keyboard.")
        codes.append(code)
        flags |= _MODIFIER_FLAGS.get(vk, 0)
    return codes, flags


def find_mac_apps(dirs: tuple[Path, ...] = MAC_APP_DIRS, max_apps: int = 2000) -> dict[str, str]:
    """Display name -> ``.app`` folder, for the programs ``open_app`` may start (not the blocked ones)."""
    out: dict[str, str] = {}
    for root in dirs:
        try:
            entries = sorted(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if len(out) >= max_apps:
                return out
            if entry.suffix != ".app" or not entry.is_dir():
                continue
            name = entry.stem
            if name.lower() in MAC_BLOCKED or name in out:
                continue
            out[name] = str(entry)
    return out


def bundle_executable_name(app: Path) -> str:
    try:
        info = plistlib.loads((app / "Contents" / "Info.plist").read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        return app.stem
    return str(info.get("CFBundleExecutable") or app.stem)


class MacScreen:
    """``screen.ScreenBackend`` for macOS."""

    def __init__(self) -> None:
        self._Q: Any = None  # Quartz
        self._CF: Any = None  # CoreFoundation
        self._AK: Any = None  # AppKit
        self._helper: Any = None  # PyObjCTools.AppHelper
        self._scale = 2.0
        self._points: tuple[float, float] = (0.0, 0.0)  # main display, points
        self._running = False
        self._halted = True
        self._stop_sent = False
        self._beat = 0.0
        self._ui_thread: threading.Thread | None = None
        self._keys_thread: threading.Thread | None = None
        self._keys_loop: Any = None
        self._tap: Any = None
        self._tap_ready = threading.Event()
        self._probe_seen = threading.Event()
        self._held: set[int] = set()
        self._on_stop: Callable[[str], None] = lambda reason: None
        self._on_user: Callable[[], None] = lambda: None
        self._on_answer: Callable[[str, bool, bool, bool, float], None] = lambda *a: None
        self._view = BarView()
        self._view_lock = threading.Lock()
        self._bar: Any = None
        self._bar_view: Any = None
        self._mark: Any = None
        self._buttons: dict[str, tuple[int, int, int, int]] = {}
        self._pressed = ""
        self._bar_rect: Rect = (0, 0, 0, 0)
        self._shown_second = -1
        self._placed: tuple[int, int] | None = None
        self._apps: dict[str, str] | None = None
        self._test_windows: list[Any] = []

    # -- PyObjC ----------------------------------------------------------------------------

    def _load(self) -> None:
        if self._Q is not None:
            return
        import AppKit
        import CoreFoundation
        import Quartz
        from PyObjCTools import AppHelper

        self._Q, self._CF, self._AK, self._helper = Quartz, CoreFoundation, AppKit, AppHelper
        self._read_display()

    def _read_display(self) -> None:
        Q = self._Q
        main = Q.CGMainDisplayID()
        bounds = Q.CGDisplayBounds(main)
        self._points = (float(bounds.size.width), float(bounds.size.height))
        mode = Q.CGDisplayCopyDisplayMode(main)
        pixels = float(Q.CGDisplayModeGetPixelWidth(mode)) if mode is not None else self._points[0]
        self._scale = max(1.0, pixels / self._points[0]) if self._points[0] else 1.0

    def _pt(self, x: float, y: float) -> Any:
        return self._Q.CGPointMake(x / self._scale, y / self._scale)

    def _px_rect(self, b: Any) -> Rect:
        s = self._scale
        x, y = float(b.get("X", 0)), float(b.get("Y", 0))
        w, h = float(b.get("Width", 0)), float(b.get("Height", 0))
        return (round(x * s), round(y * s), round((x + w) * s), round((y + h) * s))

    def _main(self, fn: Callable[[], Any], *, wait: bool = True, timeout: float = 2.0) -> Any:
        """Run ``fn`` on the main (AppKit) thread; wait for its result unless ``wait`` is False."""
        if threading.current_thread() is threading.main_thread():
            return fn()
        done = threading.Event()
        box: list[Any] = [None, None]

        def call() -> None:
            try:
                box[0] = fn()
            except BaseException as exc:  # noqa: BLE001 - handed to the caller
                box[1] = exc
            finally:
                done.set()

        self._helper.callAfter(call)
        if not wait:
            return None
        if not done.wait(timeout):
            raise ScreenError("Architect's control bar didn't answer.")
        if box[1] is not None:
            raise ScreenError("Architect's control bar failed.") from box[1]
        return box[0]

    def _app_running(self) -> bool:
        try:
            app = self._AK.NSApp  # None when nothing made the shared application (no menu bar icon)
            app = app() if callable(app) else app
            return app is not None and bool(app.isRunning())
        except Exception:  # noqa: BLE001
            return False

    # -- facts about the Mac ---------------------------------------------------------------

    def problem(self) -> str:
        if not IS_MAC:
            return "screen control works only on Windows and macOS"
        try:
            self._load()
            from ApplicationServices import AXIsProcessTrusted

            if not AXIsProcessTrusted():
                return WHY_ACCESSIBILITY
            if hasattr(self._Q, "CGPreflightScreenCaptureAccess") and not self._Q.CGPreflightScreenCaptureAccess():
                return WHY_SCREEN_RECORDING
            if not self.desktop_ok():
                return WHY_LOCKED
            if not self._app_running():
                return WHY_NO_MENU_BAR
        except Exception:  # noqa: BLE001
            log.exception("Checking the Mac's desktop failed")
            return WHY_LOCKED
        return ""

    def display(self) -> tuple[int, int, int]:
        self._load()
        self._read_display()
        return int(round(self._scale * 100)), int(round(self._points[0] * self._scale)), \
            int(round(self._points[1] * self._scale))

    def init_worker(self) -> None:
        self._load()

    # -- start and finish -----------------------------------------------------------------

    def start(self, on_stop: Callable[[str], None], on_user: Callable[[], None],
              on_answer: Callable[[str, bool, bool, bool, float], None], *, minimise: bool = True) -> None:
        self._load()
        if self._ui_thread is not None:
            self.finish()
        if not self._app_running():
            raise ScreenError(WHY_NO_MENU_BAR[:1].upper() + WHY_NO_MENU_BAR[1:] + ".")
        self._on_stop, self._on_user, self._on_answer = on_stop, on_user, on_answer
        self._halted = False
        self._stop_sent = False
        self._placed = None
        self._held = set()
        with self._view_lock:
            self._view = BarView()
        try:
            self._main(self._make_panels, timeout=UI_START_SECONDS)
        except ScreenError as exc:
            self.finish()
            raise ScreenError(PROBLEM_BAR[:1].upper() + PROBLEM_BAR[1:] + ".") from exc
        self._tap_ready.clear()
        self._keys_thread = threading.Thread(target=self._keys_main, name="screen-keys", daemon=True)
        self._keys_thread.start()
        if not self._tap_ready.wait(UI_START_SECONDS) or self._tap is None:
            self.finish()
            raise ScreenError(PROBLEM_HOOK[:1].upper() + PROBLEM_HOOK[1:] + ".")
        self._running = True
        self._beat = time.monotonic()
        self._ui_thread = threading.Thread(target=self._ui_main, name="screen-ui", daemon=True)
        self._ui_thread.start()
        if minimise:
            self._hide_own()

    def halt(self) -> None:
        self._halted = True

    def finish(self) -> None:
        self._halted = True
        was_running, self._running = self._running, False
        if self._Q is not None and was_running:
            with contextlib.suppress(Exception):
                for vk in (VK_CONTROL, VK_MENU, VK_SHIFT, VK_LWIN):
                    self._post_key(MAC_KEYS[vk], False, 0)
                for kind in (self._Q.kCGEventLeftMouseUp, self._Q.kCGEventRightMouseUp):
                    self._post_mouse(kind, self.cursor(), 0, 1)
        loop, self._keys_loop = self._keys_loop, None
        if loop is not None:
            with contextlib.suppress(Exception):
                self._CF.CFRunLoopStop(loop)
        for thread in (self._keys_thread, self._ui_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(2.0)
        self._keys_thread = None
        self._ui_thread = None
        self._tap = None
        if self._bar is not None:
            with contextlib.suppress(Exception):
                self._main(self._close_panels, timeout=1.0)
        self._bar_rect = (0, 0, 0, 0)

    def heartbeat_age(self) -> float:
        if not self._running or any(t is None or not t.is_alive() for t in (self._ui_thread, self._keys_thread)):
            return math.inf
        return max(0.0, time.monotonic() - self._beat)

    def probe_hook(self) -> bool:
        if not self._running:
            return False
        self._probe_seen.clear()
        self._post_key(MAC_PROBE, True, 0)
        self._post_key(MAC_PROBE, False, 0)
        return self._probe_seen.wait(PROBE_SECONDS)

    # -- the ui thread: heartbeat, corners, counter ------------------------------------------

    def _ui_main(self) -> None:
        while self._running:
            try:
                self._main(self._tick, timeout=0.5)
            except ScreenError:
                pass  # no beat: input stops until the main thread answers again
            time.sleep(TICK)

    def _tick(self) -> None:
        """On the main thread, every 100 ms."""
        self._beat = time.monotonic()
        if self._running and not self._stop_sent:
            x, y = self.cursor()
            w, h = self._points[0] * self._scale, self._points[1] * self._scale
            near_x = x <= CORNER or x >= w - 1 - CORNER
            near_y = y <= CORNER or y >= h - 1 - CORNER
            placed = self._placed
            ours = placed is not None and abs(x - placed[0]) <= 8 and abs(y - placed[1]) <= 8
            if near_x and near_y and not ours:
                self._stop("corner")
        with self._view_lock:
            view = self._view
        if view.phase != "hidden" and view.since is not None:
            second = int(time.monotonic() - view.since)
            if second != self._shown_second:
                self._paint()

    def _stop(self, reason: str) -> None:
        if not self._stop_sent:
            self._stop_sent = True
            self._halted = True
            self._on_stop(reason)

    # -- the keys thread: the event tap ------------------------------------------------------

    def _keys_main(self) -> None:
        Q = self._Q
        mask = (Q.CGEventMaskBit(Q.kCGEventKeyDown) | Q.CGEventMaskBit(Q.kCGEventKeyUp))
        try:
            tap = Q.CGEventTapCreate(Q.kCGSessionEventTap, Q.kCGHeadInsertEventTap, Q.kCGEventTapOptionDefault,
                                     mask, self._tap_cb, None)
        except Exception:  # noqa: BLE001
            log.exception("The stop key's event tap couldn't be made")
            tap = None
        if tap is None:
            self._tap_ready.set()
            return
        self._tap = tap
        CF = self._CF
        source = CF.CFMachPortCreateRunLoopSource(None, tap, 0)
        loop = CF.CFRunLoopGetCurrent()
        CF.CFRunLoopAddSource(loop, source, CF.kCFRunLoopCommonModes)
        Q.CGEventTapEnable(tap, True)
        self._keys_loop = loop
        self._tap_ready.set()
        CF.CFRunLoopRun()
        with contextlib.suppress(Exception):
            Q.CGEventTapEnable(tap, False)

    def _tap_cb(self, proxy: Any, kind: int, event: Any, refcon: Any) -> Any:
        """Flags only, no waiting (macOS switches off a slow tap)."""
        Q = self._Q
        try:
            if kind in (Q.kCGEventTapDisabledByTimeout, Q.kCGEventTapDisabledByUserInput):
                if self._tap is not None:
                    Q.CGEventTapEnable(self._tap, True)
                return event
            code = int(Q.CGEventGetIntegerValueField(event, Q.kCGKeyboardEventKeycode))
            ours = int(Q.CGEventGetIntegerValueField(event, Q.kCGEventSourceUserData)) == ARCHITECT_TAG
            down = kind == Q.kCGEventKeyDown
            if ours:
                if code == MAC_PROBE:
                    if down:
                        self._probe_seen.set()
                    return None
                return event
            if code == MAC_ESC:
                if down:
                    self._stop("esc")
                return None
            if code in (MAC_F8, MAC_F9):
                repeat = down and code in self._held
                if down:
                    self._held.add(code)
                else:
                    self._held.discard(code)
                with self._view_lock:
                    asking = self._view.phase in ("asking", "paused")
                if asking:
                    self._on_answer("allow" if code == MAC_F8 else "skip", down, True, repeat, time.monotonic())
                    return None
            if down and self._running:
                self._on_user()
        except Exception:  # noqa: BLE001 - a tap must never raise
            pass
        return event

    # -- the bar (main thread) ----------------------------------------------------------------

    def _make_panels(self) -> None:
        AK = self._AK
        if self._bar is not None:
            return
        style = AK.NSWindowStyleMaskBorderless | AK.NSWindowStyleMaskNonactivatingPanel
        rect = AK.NSMakeRect(0, 0, 10, 10)
        for name in ("bar", "mark"):
            panel = AK.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                rect, style, AK.NSBackingStoreBuffered, False)
            panel.setLevel_(AK.NSStatusWindowLevel + 1)
            panel.setOpaque_(False)
            panel.setBackgroundColor_(AK.NSColor.clearColor())
            panel.setHasShadow_(False)
            panel.setHidesOnDeactivate_(False)
            panel.setCollectionBehavior_(AK.NSWindowCollectionBehaviorCanJoinAllSpaces
                                         | AK.NSWindowCollectionBehaviorStationary)
            with contextlib.suppress(Exception):
                panel.setSharingType_(AK.NSWindowSharingNone)  # left out of screen captures
            view = _bar_view_class()(self) if name == "bar" else AK.NSImageView.alloc().initWithFrame_(rect)
            view.setImageScaling_(AK.NSImageScaleAxesIndependently)
            panel.setContentView_(view)
            if name == "bar":
                self._bar, self._bar_view = panel, view
            else:
                panel.setIgnoresMouseEvents_(True)
                self._mark = panel

    def _close_panels(self) -> None:
        for panel in (self._bar, self._mark):
            if panel is not None:
                panel.orderOut_(None)
                panel.close()
        self._bar = self._bar_view = self._mark = None
        for w in self._test_windows:
            with contextlib.suppress(Exception):
                w.orderOut_(None)
                w.close()
        self._test_windows = []

    def _nsimage(self, image: Image.Image) -> Any:
        import io

        buf = io.BytesIO()
        image.save(buf, "PNG")
        data = self._AK.NSData.dataWithBytes_length_(buf.getvalue(), len(buf.getvalue()))
        ns = self._AK.NSImage.alloc().initWithData_(data)
        ns.setSize_((image.width / self._scale, image.height / self._scale))
        return ns

    def _place(self, panel: Any, image: Image.Image, x_px: float, y_px: float) -> None:
        """Put ``image`` (physical pixels) on ``panel`` with its top-left at (x_px, y_px)."""
        AK = self._AK
        w, h = image.width / self._scale, image.height / self._scale
        x = x_px / self._scale
        y = self._points[1] - y_px / self._scale - h  # AppKit counts from the bottom
        panel.setFrame_display_(AK.NSMakeRect(x, y, w, h), True)
        panel.contentView().setImage_(self._nsimage(image))
        panel.orderFrontRegardless()

    def show(self, view: BarView) -> None:
        with self._view_lock:
            self._view = view
        if self._bar is None:
            return
        self._main(self._paint, timeout=1.0)

    def bar_rect(self) -> Rect:
        return self._bar_rect

    def _paint(self) -> None:
        from architect.winscreen import render_bar, render_mark

        with self._view_lock:
            view = self._view
        if self._bar is None:
            return
        if view.phase == "hidden":
            self._bar.orderOut_(None)
            self._mark.orderOut_(None)
            self._bar_rect = (0, 0, 0, 0)
            return
        now = time.monotonic()
        self._shown_second = int(now - view.since) if view.since is not None else -1
        screen = self._AK.NSScreen.mainScreen()
        visible = screen.visibleFrame() if screen is not None else None
        full_w, full_h = self._points[0] * self._scale, self._points[1] * self._scale
        gap = BAR_GAP * self._scale
        image, buttons = render_bar(view, scale=self._scale, now=now, max_width=int(full_w - 2 * gap))
        x = (full_w - image.width) / 2
        if visible is not None:
            top_px = (self._points[1] - (visible.origin.y + visible.size.height)) * self._scale  # below the menu bar
            bottom_px = (self._points[1] - visible.origin.y) * self._scale  # above the Dock
        else:
            top_px, bottom_px = 0.0, full_h
        y = top_px + gap if view.top else bottom_px - gap - image.height
        self._place(self._bar, image, x, y)
        self._buttons = buttons
        self._bar_rect = (int(x), int(y), int(x) + image.width, int(y) + image.height)
        if view.mark is not None:
            mark = render_mark(self._scale)
            self._place(self._mark, mark, view.mark[0] - mark.width / 2, view.mark[1] - mark.height / 2)
        else:
            self._mark.orderOut_(None)

    def _bar_mouse(self, x_pt: float, y_pt_from_bottom: float, height_pt: float, down: bool) -> None:
        """A mouse button on the bar (main thread), at a point in the bar view."""
        x = int(x_pt * self._scale)
        y = int((height_pt - y_pt_from_bottom) * self._scale)
        now = time.monotonic()
        if down:
            name = next((n for n, (x0, y0, x1, y1) in self._buttons.items() if x0 <= x < x1 and y0 <= y < y1), "")
            if not name:
                return
            if name == "stop":
                self._stop("button")
                return
            self._pressed = name
            self._on_answer("skip" if name == "skip" else "allow", True, True, False, now)
            return
        if self._pressed:
            name, self._pressed = self._pressed, ""
            self._on_answer("skip" if name == "skip" else "allow", False, True, False, now)

    def _hide_own(self) -> None:
        """Hide Architect's own chat window (a browser app window) so it isn't in the way."""
        # The chat window belongs to the browser, not to Architect: nothing to hide here. The
        # rules in ``screen`` never act on it (its title marks it as Architect's own).

    # -- windows -------------------------------------------------------------------------------

    def _window_list(self) -> list[dict[str, Any]]:
        Q = self._Q
        opts = Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements
        return list(Q.CGWindowListCopyWindowInfo(opts, Q.kCGNullWindowID) or [])

    def _info(self, d: dict[str, Any]) -> WindowInfo:
        from architect import winsys

        owner = str(d.get("kCGWindowOwnerName") or "")
        title = str(d.get("kCGWindowName") or "")
        pid = int(d.get("kCGWindowOwnerPID") or 0)
        own_panel = self._bar is not None and int(d.get("kCGWindowNumber") or 0) in self._own_numbers()
        return WindowInfo(hwnd=int(d.get("kCGWindowNumber") or 0), title=title, exe=owner.lower(), cls="",
                          rect=self._px_rect(d.get("kCGWindowBounds") or {}), elevated=False,
                          own=pid == os.getpid() or own_panel or winsys.is_own_title(title),
                          desktop=False, inspected=bool(owner))

    def _own_numbers(self) -> set[int]:
        out = set()
        for p in (self._bar, self._mark, *self._test_windows):
            with contextlib.suppress(Exception):
                if p is not None:
                    out.add(int(p.windowNumber()))
        return out

    def windows(self) -> list[WindowInfo]:
        self._load()
        own = self._own_numbers()
        out = []
        for d in self._window_list():
            if int(d.get("kCGWindowLayer") or 0) != 0 or int(d.get("kCGWindowNumber") or 0) in own:
                continue
            if float(d.get("kCGWindowAlpha", 1.0) or 0.0) <= 0.0:
                continue
            out.append(self._info(d))
        return out

    def window_at(self, x: int, y: int) -> WindowInfo:
        for w in self.windows():
            left, top, right, bottom = w.rect
            if left <= x < right and top <= y < bottom:
                return w
        return WindowInfo(hwnd=0, desktop=True)

    def foreground(self) -> WindowInfo:
        self._load()
        app = self._AK.NSWorkspace.sharedWorkspace().frontmostApplication()
        pid = int(app.processIdentifier()) if app is not None else -1
        for d in self._window_list():
            if int(d.get("kCGWindowOwnerPID") or 0) == pid and int(d.get("kCGWindowLayer") or 0) == 0:
                return self._info(d)
        return WindowInfo(hwnd=0, desktop=True)

    def focus_is_password(self) -> bool:
        try:
            from ApplicationServices import (
                AXUIElementCopyAttributeValue,
                AXUIElementCreateSystemWide,
                kAXErrorSuccess,
            )

            system = AXUIElementCreateSystemWide()
            err, focused = AXUIElementCopyAttributeValue(system, "AXFocusedUIElement", None)
            if err != kAXErrorSuccess or focused is None:
                return False
            err, subrole = AXUIElementCopyAttributeValue(focused, "AXSubrole", None)
            return err == kAXErrorSuccess and str(subrole) == "AXSecureTextField"
        except Exception:  # noqa: BLE001 - can't tell: treat it as a password field (safe side)
            return True

    def desktop_ok(self) -> bool:
        try:
            self._load()
            session = self._Q.CGSessionCopyCurrentDictionary() or {}
            if session.get("CGSSessionScreenIsLocked"):
                return False
            return bool(session.get("kCGSSessionOnConsoleKey", True))
        except Exception:  # noqa: BLE001
            return False

    # -- pictures -----------------------------------------------------------------------------

    def capture(self) -> Grab:
        self._load()
        hidden = False
        if self._bar is not None:
            with contextlib.suppress(ScreenError):
                self._main(self._hide_for_capture)
                hidden = True
        fd, path = tempfile.mkstemp(prefix="architect-shot-", suffix=".png")
        os.close(fd)
        try:
            res = subprocess.run(["screencapture", "-x", "-m", "-t", "png", path], capture_output=True,
                                 timeout=15, stdin=subprocess.DEVNULL, check=False)
            if res.returncode != 0:
                raise ScreenError("The screen couldn't be captured.")
            with Image.open(path) as img:
                image = img.convert("RGB")
        except (OSError, subprocess.SubprocessError) as exc:
            raise ScreenError("The screen couldn't be captured.") from exc
        finally:
            with contextlib.suppress(OSError):
                os.unlink(path)
            if hidden:
                with contextlib.suppress(ScreenError):
                    self._main(self._paint)
        return Grab(image, (0, 0, image.width, image.height))

    def _hide_for_capture(self) -> None:
        for p in (self._bar, self._mark):
            if p is not None:
                p.orderOut_(None)
        time.sleep(0.03)

    # -- input --------------------------------------------------------------------------------

    def _guard(self, guard: bool) -> None:
        if guard and (self._halted or self.heartbeat_age() > 0.3):
            raise ScreenError("Screen control was stopped.")

    def _tag(self, event: Any) -> Any:
        self._Q.CGEventSetIntegerValueField(event, self._Q.kCGEventSourceUserData, ARCHITECT_TAG)
        return event

    def _post(self, event: Any) -> None:
        if event is None:
            raise ScreenError("macOS didn't accept Architect's input.")
        self._Q.CGEventPost(self._Q.kCGHIDEventTap, self._tag(event))

    def _post_key(self, code: int, down: bool, flags: int) -> None:
        ev = self._Q.CGEventCreateKeyboardEvent(None, code, down)
        if flags and ev is not None:
            self._Q.CGEventSetFlags(ev, flags)
        self._post(ev)

    def _post_mouse(self, kind: int, at: tuple[int, int], button: int, clicks: int) -> None:
        Q = self._Q
        ev = Q.CGEventCreateMouseEvent(None, kind, self._pt(*at), button)
        if ev is not None and clicks > 1:
            Q.CGEventSetIntegerValueField(ev, Q.kCGMouseEventClickState, clicks)
        self._post(ev)

    def cursor(self) -> tuple[int, int]:
        try:
            ev = self._Q.CGEventCreate(None)
            loc = self._Q.CGEventGetLocation(ev)
            return (int(round(loc.x * self._scale)), int(round(loc.y * self._scale)))
        except Exception:  # noqa: BLE001
            return (-1, -1)

    def set_cursor(self, x: int, y: int) -> None:
        self._placed = (int(x), int(y))
        self._Q.CGWarpMouseCursorPosition(self._pt(x, y))

    def _move(self, x: int, y: int, *, guard: bool = True) -> None:
        self._guard(guard)
        self._placed = (int(x), int(y))
        self._post_mouse(self._Q.kCGEventMouseMoved, (x, y), 0, 1)
        time.sleep(0.03)
        cx, cy = self.cursor()
        tolerance = max(2, int(self._scale) + 1)  # a point is several pixels on a Retina screen
        if abs(cx - x) > tolerance or abs(cy - y) > tolerance:
            self.set_cursor(x, y)
            cx, cy = self.cursor()
            if abs(cx - x) > tolerance or abs(cy - y) > tolerance:
                raise ScreenError("The mouse pointer didn't go where Architect sent it.")

    def click(self, x: int, y: int, button: str, count: int) -> None:
        Q = self._Q
        self._move(x, y)
        time.sleep(0.05)
        if button == "right":
            down, up, btn = Q.kCGEventRightMouseDown, Q.kCGEventRightMouseUp, Q.kCGMouseButtonRight
        else:
            down, up, btn = Q.kCGEventLeftMouseDown, Q.kCGEventLeftMouseUp, Q.kCGMouseButtonLeft
        for i in range(max(1, min(2, count))):
            if i:
                time.sleep(0.06)
            self._guard(True)
            self._post_mouse(down, (x, y), btn, i + 1)
            self._post_mouse(up, (x, y), btn, i + 1)

    def type_text(self, text: str, stop: threading.Event, *, guard: bool = True) -> None:
        if stop.is_set():
            raise ScreenError("Screen control was stopped.")
        Q = self._Q
        for ch in text:
            self._guard(guard)
            for down in (True, False):
                ev = Q.CGEventCreateKeyboardEvent(None, 0, down)
                if ev is None:
                    raise ScreenError("macOS didn't accept Architect's input.")
                Q.CGEventKeyboardSetUnicodeString(ev, len(ch.encode("utf-16-le")) // 2, ch)
                self._post(ev)
            time.sleep(0.004)
        time.sleep(0.01)

    def press(self, keys: list[int]) -> None:
        codes, flags = mac_keys(list(keys))
        modifiers = [c for vk, c in zip(keys, codes, strict=True) if vk in _MODIFIER_FLAGS]
        try:
            self._guard(True)
            held = 0
            for vk, code in zip(keys, codes, strict=True):
                if vk in _MODIFIER_FLAGS:
                    held |= _MODIFIER_FLAGS[vk]
                self._post_key(code, True, held)
            for code in reversed(codes):
                if code in modifiers:
                    continue
                self._post_key(code, False, flags)
        finally:
            for code in reversed(modifiers):
                with contextlib.suppress(Exception):
                    self._post_key(code, False, 0)

    def scroll(self, x: int, y: int, notches: int) -> None:
        Q = self._Q
        self._move(x, y)
        time.sleep(0.03)
        self._guard(True)
        ev = Q.CGEventCreateScrollWheelEvent(None, Q.kCGScrollEventUnitLine, 1, int(notches) * 3)
        self._post(ev)

    # -- programs --------------------------------------------------------------------------------

    def apps(self) -> dict[str, str]:
        if self._apps is None:
            self._apps = find_mac_apps()
        return dict(self._apps)

    def open_app(self, path: str) -> None:
        p = Path(path)
        if p.suffix != ".app" or not p.is_absolute() or not p.is_dir():
            raise ScreenError("That program couldn't be found.")
        if p.stem.lower() in MAC_BLOCKED:
            raise ScreenError("That program couldn't be found.")
        if self._halted:
            raise ScreenError("Screen control was stopped.")
        try:
            subprocess.Popen(["open", "-a", str(p)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)
        except OSError as exc:
            raise ScreenError("That program couldn't be started.") from exc

    def own_names(self) -> list[str]:
        names = [socket.gethostname(), socket.gethostname().removesuffix(".local")]
        try:
            res = subprocess.run(["scutil", "--get", "ComputerName"], capture_output=True, text=True, timeout=5,
                                 stdin=subprocess.DEVNULL, check=False)
            names.append(res.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            pass
        out: list[str] = []
        for name in names:
            if name and name.lower() not in (n.lower() for n in out):
                out.append(name)
        return out

    # -- "Check this Mac" -----------------------------------------------------------------------

    def self_test(self) -> list[str]:
        why = self.problem()
        if why:
            return [why]
        return self.run_checks()

    def run_checks(self) -> list[str]:
        stopped = threading.Event()
        try:
            self.start(lambda reason: stopped.set(), lambda: None, lambda *a: None, minimise=False)
        except ScreenError as exc:
            return [str(exc).rstrip(".").lower() or PROBLEM_HOOK]
        problems: list[str] = []
        before = self.cursor()
        try:
            problems += self._test_pointer()
            problems += self._test_capture()
            problems += self._test_typing()
            problems += self._test_bar()
            problems += self._test_hook(stopped)
        except Exception as exc:  # noqa: BLE001 - whatever broke, the check did not pass
            log.warning("Check this Mac failed: %s", type(exc).__name__, exc_info=True)
            problems.append(PROBLEM_HOOK)
        finally:
            with contextlib.suppress(Exception):
                if before != (-1, -1):
                    self.set_cursor(*before)
            self.finish()
        return problems

    def _test_pointer(self) -> list[str]:
        w, h = int(self._points[0] * self._scale), int(self._points[1] * self._scale)
        for x, y in ((w // 2, h // 2), (w // 3, h // 3), (2 * w // 3, 2 * h // 3)):
            try:
                self._move(x, y, guard=False)
            except ScreenError:
                return [PROBLEM_POINTER]
        return []

    def _test_window(self, color: tuple[float, float, float], size: float, editable: bool) -> Any:
        AK = self._AK
        w, h = self._points
        rect = AK.NSMakeRect(w / 2 - size / 2, h / 2 - size / 2, size, size if not editable else 60)
        style = AK.NSWindowStyleMaskBorderless
        win = AK.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(rect, style,
                                                                                AK.NSBackingStoreBuffered, False)
        win.setLevel_(AK.NSStatusWindowLevel)
        win.setBackgroundColor_(AK.NSColor.colorWithCalibratedRed_green_blue_alpha_(*color, 1.0))
        win.setReleasedWhenClosed_(False)
        field = None
        if editable:
            field = AK.NSTextField.alloc().initWithFrame_(AK.NSMakeRect(10, 15, size - 20, 30))
            win.contentView().addSubview_(field)
        win.orderFrontRegardless()
        if editable:
            AK.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            win.makeKeyAndOrderFront_(None)
            win.makeFirstResponder_(field)
        self._test_windows.append(win)
        return (win, field)

    def _test_capture(self) -> list[str]:
        try:
            self._main(lambda: self._test_window((1.0, 0.0, 1.0), 300, False))
        except ScreenError:
            return [PROBLEM_CAPTURE]
        time.sleep(0.4)
        try:
            image = self.capture().image
        except ScreenError:
            return [PROBLEM_CAPTURE]
        finally:
            with contextlib.suppress(ScreenError):
                self._main(self._close_test_windows)
        cx, cy = image.width // 2, image.height // 2
        r, g, b = image.getpixel((cx, cy))[:3]
        return [] if r > 200 and g < 80 and b > 200 else [PROBLEM_CAPTURE]

    def _test_typing(self) -> list[str]:
        try:
            win, field = self._main(lambda: self._test_window((1.0, 1.0, 1.0), 360, True))
        except ScreenError:
            return [PROBLEM_TYPING]
        try:
            time.sleep(0.3)
            sample = "Hello äö"
            self.type_text(sample, threading.Event(), guard=False)
            time.sleep(0.3)
            got = self._main(lambda: str(field.stringValue()))
            return [] if got == sample else [PROBLEM_TYPING]
        finally:
            with contextlib.suppress(ScreenError):
                self._main(self._close_test_windows)

    def _close_test_windows(self) -> None:
        for w in self._test_windows:
            with contextlib.suppress(Exception):
                w.orderOut_(None)
                w.close()
        self._test_windows = []

    def _test_bar(self) -> list[str]:
        self.show(BarView(phase="deciding", status="Checking this Mac…", since=None))
        time.sleep(0.1)
        ok = self._bar is not None and bool(self._main(lambda: bool(self._bar.isVisible()))) and self._bar_rect[2] > 0
        self.show(BarView())
        return [] if ok else [PROBLEM_BAR]

    def _test_hook(self, stopped: threading.Event) -> list[str]:
        if not self.probe_hook() and not self.probe_hook():
            return [PROBLEM_HOOK]
        # An Esc that isn't Architect's own (no tag) must stop the run.
        Q = self._Q
        for down in (True, False):
            ev = Q.CGEventCreateKeyboardEvent(None, MAC_ESC, down)
            Q.CGEventPost(Q.kCGHIDEventTap, ev)
        return [] if stopped.wait(0.5) else [PROBLEM_HOOK]


_BAR_VIEW_CLASS: Any = None


def _bar_view_class() -> Any:
    """An NSImageView that reports mouse presses to its MacScreen (made once, on first use)."""
    global _BAR_VIEW_CLASS
    if _BAR_VIEW_CLASS is not None:
        return _BAR_VIEW_CLASS
    import AppKit
    import objc

    class ArchitectBarView(AppKit.NSImageView):  # type: ignore[misc]
        def initWithOwner_(self, owner: Any) -> Any:
            self = objc.super(ArchitectBarView, self).initWithFrame_(AppKit.NSMakeRect(0, 0, 10, 10))
            if self is None:
                return None
            self._owner = owner
            return self

        def acceptsFirstMouse_(self, event: Any) -> bool:
            return True

        def mouseDown_(self, event: Any) -> None:
            p = self.convertPoint_fromView_(event.locationInWindow(), None)
            self._owner._bar_mouse(p.x, p.y, self.bounds().size.height, True)

        def mouseUp_(self, event: Any) -> None:
            p = self.convertPoint_fromView_(event.locationInWindow(), None)
            self._owner._bar_mouse(p.x, p.y, self.bounds().size.height, False)

    def make(owner: Any) -> Any:
        return ArchitectBarView.alloc().initWithOwner_(owner)

    _BAR_VIEW_CLASS = make
    return make
