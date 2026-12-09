"""Screen control on Windows: ``WinScreen``, the ``screen.ScreenBackend`` that captures the screen,
reads windows and processes, sends input with ``SendInput``, and owns the keyboard hook, the bar
and the cross-hair. Plain ``ctypes``: no pywin32, no UI Automation.

Imports cleanly on every system (the Win32 functions are bound only on Windows), so the parts
that need no Windows run in the Linux tests: the structures (fixed-width types, so
``sizeof(INPUT) == 40`` holds on any 64-bit system), the input events (``unicode_inputs``,
``key_inputs``, ``move_input``, ``wheel_inputs``, ``absolute``) and the drawing of the bar
(``render_bar``, ``render_mark``).

Threads (see ``architect.screen``):

* **"screen-ui"** (started by ``start``): a Windows message loop that owns the bar, the
  cross-hair and a 100 ms timer. Drawing the bar can take a few hundred ms.
* **"screen-keys"** (started by ``start`` once the bar is up): a Windows message loop with the
  low-level keyboard hook and nothing else, so a key never waits for a drawing. The hook
  callback only sets flags and calls the three callbacks of ``start``; it never sends input,
  captures or sleeps (Windows removes a hook whose callback is slow, without telling anyone).
* The **worker** (``screen.ScreenSession``'s thread; ``init_worker`` makes it per-monitor DPI
  aware, so every coordinate is a physical pixel, as in the screenshot): everything else.

Every ``SendInput`` batch is preceded, on the calling thread, by a look at the stop flag and at
the ui thread's heartbeat (and that both threads still run); every event Architect sends carries ``ARCHITECT_TAG`` in ``dwExtraInfo``,
so the hook lets Architect's own keys pass and treats every other key as the person's.

Each prototype below is written out from the Win32 documentation (argument types and return
type); handles are pointer-sized (``c_void_p``), never the default ``int``.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import math
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFont

from architect import procutil, winsys
from architect.screen import (
    BAR_TITLE,
    BUILTIN_APPS,
    EXTENDED_KEYS,
    PROBLEM_BAR,
    PROBLEM_CAPTURE,
    PROBLEM_HOOK,
    PROBLEM_POINTER,
    PROBLEM_TYPING,
    VK_CONTROL,
    VK_ESCAPE,
    VK_F8,
    VK_F9,
    VK_F24,
    VK_MENU,
    VK_SHIFT,
    WHY_ADMIN,
    WHY_LOCKED,
    WHY_NOT_WINDOWS,
    BarView,
    Grab,
    Rect,
    ScreenError,
    WindowInfo,
    _font,
    find_apps,
)

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"

__all__ = ["INPUT", "KBDLLHOOKSTRUCT", "ARCHITECT_TAG", "WinScreen", "absolute", "key_inputs", "move_input",
           "render_bar", "render_mark", "unicode_inputs", "wheel_inputs"]

# ---------------------------------------------------------------------------
# Types: fixed width, so the layouts are the same on every system (ctypes.wintypes.DWORD is
# c_ulong, which is 8 bytes on Linux)
# ---------------------------------------------------------------------------

BYTE, WORD, DWORD = ctypes.c_uint8, ctypes.c_uint16, ctypes.c_uint32
LONG, INT, UINT, BOOL = ctypes.c_int32, ctypes.c_int32, ctypes.c_uint32, ctypes.c_int32
ULONG_PTR, UINT_PTR, LONG_PTR = ctypes.c_size_t, ctypes.c_size_t, ctypes.c_ssize_t
WPARAM, LPARAM, LRESULT = ctypes.c_size_t, ctypes.c_ssize_t, ctypes.c_ssize_t
HANDLE = HWND = HDC = HBITMAP = HHOOK = HINSTANCE = HMONITOR = HCURSOR = HICON = HBRUSH = HMENU = HGDIOBJ = \
    ctypes.c_void_p
HRESULT = LONG
COLORREF = DWORD
LPCWSTR = ctypes.c_wchar_p  # (function arguments and pointer fields only: wchar_t is 4 bytes on Linux)
ATOM = WORD

_FUNCTYPE: Any = ctypes.WINFUNCTYPE if IS_WINDOWS else ctypes.CFUNCTYPE  # type: ignore[attr-defined]
# LRESULT CALLBACK LowLevelKeyboardProc(int nCode, WPARAM wParam, LPARAM lParam)
HOOKPROC = _FUNCTYPE(LRESULT, INT, WPARAM, LPARAM)
# LRESULT CALLBACK WindowProc(HWND hwnd, UINT uMsg, WPARAM wParam, LPARAM lParam)
WNDPROC = _FUNCTYPE(LRESULT, HWND, UINT, WPARAM, LPARAM)
# BOOL CALLBACK EnumWindowsProc(HWND hwnd, LPARAM lParam)
WNDENUMPROC = _FUNCTYPE(BOOL, HWND, LPARAM)


class POINT(ctypes.Structure):
    _fields_ = [("x", LONG), ("y", LONG)]


class RECT(ctypes.Structure):
    _fields_ = [("left", LONG), ("top", LONG), ("right", LONG), ("bottom", LONG)]


class SIZE(ctypes.Structure):
    _fields_ = [("cx", LONG), ("cy", LONG)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", LONG), ("dy", LONG), ("mouseData", DWORD), ("dwFlags", DWORD), ("time", DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", WORD), ("wScan", WORD), ("dwFlags", DWORD), ("time", DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", DWORD), ("wParamL", WORD), ("wParamH", WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", DWORD), ("u", _INPUTUNION)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", DWORD), ("scanCode", DWORD), ("flags", DWORD), ("time", DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class MSG(ctypes.Structure):
    _fields_ = [("hwnd", HWND), ("message", UINT), ("wParam", WPARAM), ("lParam", LPARAM), ("time", DWORD),
                ("pt", POINT), ("lPrivate", DWORD)]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", UINT), ("style", UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", INT),
                ("cbWndExtra", INT), ("hInstance", HINSTANCE), ("hIcon", HICON), ("hCursor", HCURSOR),
                ("hbrBackground", HBRUSH), ("lpszMenuName", LPCWSTR), ("lpszClassName", LPCWSTR),
                ("hIconSm", HICON)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", DWORD), ("biWidth", LONG), ("biHeight", LONG), ("biPlanes", WORD),
                ("biBitCount", WORD), ("biCompression", DWORD), ("biSizeImage", DWORD),
                ("biXPelsPerMeter", LONG), ("biYPelsPerMeter", LONG), ("biClrUsed", DWORD),
                ("biClrImportant", DWORD)]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", DWORD * 1)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", BYTE), ("BlendFlags", BYTE), ("SourceConstantAlpha", BYTE), ("AlphaFormat", BYTE)]


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [("cbSize", DWORD), ("flags", DWORD), ("hwndActive", HWND), ("hwndFocus", HWND),
                ("hwndCapture", HWND), ("hwndMenuOwner", HWND), ("hwndMoveSize", HWND), ("hwndCaret", HWND),
                ("rcCaret", RECT)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", DWORD)]


class FLASHWINFO(ctypes.Structure):
    _fields_ = [("cbSize", UINT), ("hwnd", HWND), ("dwFlags", DWORD), ("uCount", UINT), ("dwTimeout", DWORD)]


class TOKEN_ELEVATION(ctypes.Structure):
    _fields_ = [("TokenIsElevated", DWORD)]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ARCHITECT_TAG = 0x4F52434C  # "ORCL" in dwExtraInfo: Architect's own input events

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
MOUSEEVENTF_MOVE, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0001, 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP, MOUSEEVENTF_WHEEL = 0x0008, 0x0010, 0x0800
MOUSEEVENTF_VIRTUALDESK, MOUSEEVENTF_ABSOLUTE = 0x4000, 0x8000
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x0001, 0x0002, 0x0004
WHEEL_DELTA = 120
MAPVK_VK_TO_VSC = 0

SM_CXSCREEN, SM_CYSCREEN = 0, 1
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79

WH_KEYBOARD_LL, HC_ACTION = 13, 0
WM_DESTROY, WM_CLOSE, WM_GETTEXT, WM_MOUSEACTIVATE, WM_TIMER = 0x0002, 0x0010, 0x000D, 0x0021, 0x0113
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0100, 0x0101, 0x0104, 0x0105
WM_LBUTTONDOWN, WM_LBUTTONUP, WM_CAPTURECHANGED = 0x0201, 0x0202, 0x0215
WM_USER, WM_APP = 0x0400, 0x8000
WM_APP_CALL = WM_APP + 1  # a thread message: run the queued calls on the ui thread
MA_NOACTIVATE = 3
PM_NOREMOVE = 0
LLKHF_INJECTED = 0x10

WS_POPUP, WS_CHILD, WS_VISIBLE, WS_BORDER = 0x80000000, 0x40000000, 0x10000000, 0x00800000
ES_AUTOHSCROLL, ES_PASSWORD = 0x0080, 0x0020
WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_EX_TOOLWINDOW = 0x00000008, 0x00000020, 0x00000080
WS_EX_LAYERED, WS_EX_NOACTIVATE = 0x00080000, 0x08000000
SW_HIDE, SW_SHOWNOACTIVATE, SW_SHOWMINNOACTIVE = 0, 4, 7
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0010
HWND_TOPMOST = -1
ULW_ALPHA, AC_SRC_OVER, AC_SRC_ALPHA = 0x2, 0x0, 0x1
DIB_RGB_COLORS, BI_RGB = 0, 0
WDA_EXCLUDEFROMCAPTURE = 0x00000011
GA_ROOT = 2
GWL_STYLE = -16
PROCESS_QUERY_LIMITED_INFORMATION, TOKEN_QUERY, TOKEN_ELEVATION_CLASS = 0x1000, 0x0008, 20
DESKTOP_READOBJECTS, UOI_NAME = 0x0001, 2
DWMWA_EXTENDED_FRAME_BOUNDS, DWMWA_CLOAKED = 9, 14
MONITOR_DEFAULTTOPRIMARY, MONITOR_DEFAULTTONEAREST = 1, 2
MDT_EFFECTIVE_DPI = 0
SPI_GETWORKAREA = 0x0030
FLASHW_TRAY, FLASHW_TIMERNOFG = 0x2, 0xC
IDC_ARROW = 32512
DPI_PER_MONITOR_V2, DPI_PER_MONITOR = -4, -3  # DPI_AWARENESS_CONTEXT values

TIMER_ID, TIMER_MS = 1, 100
CORNER = 5  # pixels: the pointer this close to a corner of its screen stops the run
UI_START_SECONDS = 3.0
MSG_BAR_STILL_CLOSING = "Architect's control bar from the last run is still closing. Try again in a moment."
PROBE_SECONDS = 0.2
BAR_GAP = 12  # logical pixels between the bar and the taskbar
_STOP_EXIT_SECONDS = 2.0

# ---------------------------------------------------------------------------
# Input events (pure)
# ---------------------------------------------------------------------------


def absolute(px: int, origin: int, size: int) -> int:
    """A physical pixel -> 0..65535 across the virtual desktop (MOUSEEVENTF_VIRTUALDESK)."""
    size = max(2, int(size))
    value = ((int(px) - int(origin)) * 65535 + (size - 1) // 2) // (size - 1)
    return max(0, min(65535, value))


def move_input(x: int, y: int, virtual: Rect) -> INPUT:
    """An absolute move of the pointer to the physical pixel (x, y); ``virtual``: the virtual
    desktop (left, top, width, height)."""
    vx, vy, vw, vh = virtual
    return INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(
        dx=absolute(x, vx, vw), dy=absolute(y, vy, vh), mouseData=0,
        dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, time=0, dwExtraInfo=ARCHITECT_TAG))


def button_inputs(button: str, count: int = 1) -> list[list[INPUT]]:
    """One batch (down, up) per click."""
    down, up = (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP) if button == "right" else \
        (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)
    return [[INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=flag, dwExtraInfo=ARCHITECT_TAG)) for flag in (down, up)]
            for _ in range(max(1, min(2, count)))]


def wheel_inputs(notches: int) -> list[INPUT]:
    """The wheel turned ``notches`` steps (positive: up, away from the person), one event a step."""
    step = (WHEEL_DELTA if notches > 0 else -WHEEL_DELTA) & 0xFFFFFFFF  # (mouseData is a DWORD)
    return [INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(mouseData=step, dwFlags=MOUSEEVENTF_WHEEL, dwExtraInfo=ARCHITECT_TAG))
            for _ in range(min(10, abs(int(notches))))]


def unicode_inputs(text: str) -> list[INPUT]:
    """Key events that type ``text`` whatever the keyboard layout: one down and one up per UTF-16
    unit (KEYEVENTF_UNICODE, wVk 0); a character outside the BMP is its two surrogates."""
    data = text.encode("utf-16-le")
    out = []
    for i in range(0, len(data), 2):
        unit = int.from_bytes(data[i:i + 2], "little")
        for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
            out.append(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=unit, dwFlags=flags, time=0,
                                                                  dwExtraInfo=ARCHITECT_TAG)))
    return out


def key_input(vk: int, *, up: bool, scan: int = 0, tag: int = ARCHITECT_TAG) -> INPUT:
    flags = (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_KEYS else 0) | (KEYEVENTF_KEYUP if up else 0)
    return INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, wScan=scan & 0xFF, dwFlags=flags, time=0,
                                                    dwExtraInfo=tag))


def key_inputs(keys: list[int], scan: Callable[[int], int] = lambda vk: 0) -> tuple[list[INPUT], list[INPUT]]:
    """(the key-downs in order, the key-ups in reverse order) of a shortcut."""
    downs = [key_input(vk, up=False, scan=scan(vk)) for vk in keys]
    ups = [key_input(vk, up=True, scan=scan(vk)) for vk in reversed(keys)]
    return downs, ups


# ---------------------------------------------------------------------------
# The bar and the cross-hair, drawn with Pillow (pure)
# ---------------------------------------------------------------------------

BAR_FILL = (27, 32, 28)  # #1b201c, --surface-raised
BAR_BORDER = (255, 255, 255, 36)  # rgba(255,255,255,0.14)
TEXT = (232, 236, 233)  # #e8ece9
TEXT_2 = (167, 176, 170)  # #a7b0aa
ACCENT = (61, 214, 140)  # #3dd68c
WARNING = (229, 180, 84)  # #e5b454
BUTTON_FILL = (255, 255, 255, 20)
BUTTON_TEXT_ON_ACCENT = (12, 26, 18)
_SS = 4  # supersampling of shapes
BAR_MAX_WIDTH = 720
BUTTON_LABELS = {"allow": "Allow", "skip": "Skip", "stop": "Stop", "continue": "Continue"}


def _px(value: float, scale: float) -> int:
    return int(round(value * scale))


def _shape(size: tuple[int, int], box: tuple[float, float, float, float], radius: float,
           fill: tuple[int, ...] | None = None, outline: tuple[int, ...] | None = None,
           width: float = 1.0) -> Image.Image:
    """An anti-aliased rounded rectangle on a transparent layer of ``size``."""
    big = Image.new("RGBA", (size[0] * _SS, size[1] * _SS), (0, 0, 0, 0))
    draw = ImageDraw.Draw(big)
    b = tuple(v * _SS for v in box)
    draw.rounded_rectangle((b[0], b[1], b[2] - 1, b[3] - 1), radius=radius * _SS, fill=fill, outline=outline,
                           width=max(1, int(round(width * _SS))))
    return big.resize(size, Image.Resampling.LANCZOS)


def _fit(text: str, font: Any, width: float) -> str:
    if font.getlength(text) <= width:
        return text
    while text and font.getlength(text + "…") > width:
        text = text[:-1]
    return text.rstrip() + "…"


def _wrap(text: str, font: Any, width: float, lines: int) -> list[str]:
    """``text`` in at most ``lines`` lines of ``width``; the last one cut with "…"."""
    words, out, line = text.split(" "), [], ""
    for word in words:
        trial = f"{line} {word}" if line else word
        if font.getlength(trial) <= width:
            line = trial
            continue
        if line:
            out.append(line)
        line = word
        while font.getlength(line) > width:  # a word longer than the line
            cut = len(line)
            while cut > 1 and font.getlength(line[:cut]) > width:
                cut -= 1
            out.append(line[:cut])
            line = line[cut:]
    if line:
        out.append(line)
    if len(out) > lines:
        out = out[:lines]
        out[-1] = _fit(out[-1] + " …", font, width) if font.getlength(out[-1] + " …") > width else out[-1] + " …"
    return out or [""]


def _counter(view: BarView, now: float | None) -> str:
    if view.since is None:
        return ""
    seconds = int(max(0.0, (time.monotonic() if now is None else now) - view.since))
    return f" {seconds} s" if seconds >= 1 else ""


def render_bar(view: BarView, *, scale: float = 1.0, now: float | None = None,
               fonts: Callable[[int, bool], Any] = _font,
               max_width: int | None = None) -> tuple[Image.Image, dict[str, tuple[int, int, int, int]]]:
    """The bar for ``view`` as an RGBA picture (transparent outside its rounded corners), with the
    places of its buttons. All sizes are logical pixels times ``scale`` (the monitor's scaling);
    ``max_width`` (physical pixels) keeps it inside a narrow screen."""
    s = max(0.5, float(scale))
    limit = _px(BAR_MAX_WIDTH, s)
    if max_width is not None:
        limit = max(_px(240, s), min(limit, int(max_width)))
    f13, f14, f15b = fonts(_px(13, s), False), fonts(_px(14, s), False), fonts(_px(15, s), True)
    f13b = fonts(_px(13, s), True)
    pad = _px(12, s)
    button_h = _px(28, s)
    action = f"Action {min(view.max_actions, view.action + 1)} of {view.max_actions}" if view.max_actions else ""

    def button_width(name: str) -> int:
        return int(math.ceil(f13b.getlength(BUTTON_LABELS[name]))) + _px(28, s)

    if view.phase in ("asking", "paused"):
        buttons = [b for b in view.buttons if b in BUTTON_LABELS]
        col_w = max([button_width(b) for b in buttons] + [_px(84, s)])
        preview = view.preview
        base_w = limit - 2 * pad - col_w - _px(16, s) - (_px(3, s) if view.risky else 0)
        if preview is not None and base_w - _px(214, s) < _px(200, s):
            preview = None  # a narrow screen: the words matter more than the picture
        pw = _px(200, s) if preview is not None else 0
        ph = _px(80, s) if preview is not None else 0
        text_w = base_w - (pw + _px(14, s) if pw else 0)
        line1 = view.where if view.phase == "asking" else " · ".join(p for p in (BAR_TITLE, action) if p)
        lines1 = [_fit(line1, f13, text_w)]
        lines2 = _wrap(view.what, f15b, text_w, 8)  # (a typed text of 200 characters fits)
        more = [_fit(m, f13, text_w) for m in view.more[:2]]
        keys = _wrap(view.keys, f13, text_w, 2) if view.keys else []
        lh13, lh15 = _px(18, s), _px(21, s)
        text_h = lh13 * (len(lines1) + len(more) + len(keys)) + lh15 * len(lines2) + _px(6, s)
        buttons_h = len(buttons) * button_h + max(0, len(buttons) - 1) * _px(6, s)
        content_h = max(text_h, ph, buttons_h)
        h = min(_px(280, s), max(_px(64, s), content_h + 2 * pad))
        used_text = max([f13.getlength(t) for t in lines1 + more + keys] + [f15b.getlength(t) for t in lines2])
        w = 2 * pad + (pw + _px(14, s) if pw else 0) + int(math.ceil(used_text)) + _px(20, s) + col_w + \
            (_px(3, s) if view.risky else 0)
        w = min(limit, max(_px(360, s), w))
    else:
        title = BAR_TITLE
        parts = [p for p in (view.status + _counter(view, now) if view.status else "", action, "Esc stops") if p]
        tail = "  ·  " + "  ·  ".join(parts) if parts else ""
        stop_w = button_width("stop")
        h = _px(40, s)
        ring = _px(14, s)
        avail = limit - pad - ring - _px(10, s) - _px(16, s) - stop_w - _px(6, s)
        title_w = f14.getlength(title)
        tail = _fit(tail, f13, max(0.0, avail - title_w)) if tail else ""
        w = pad + ring + _px(10, s) + int(math.ceil(title_w + f13.getlength(tail))) + _px(16, s) + stop_w + _px(6, s)
        w = min(limit, w)

    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    risky_edge = view.phase in ("asking", "paused") and view.risky
    if risky_edge:  # a warning-coloured left edge, 3 px, following the rounded corners
        img.alpha_composite(_shape((w, h), (0, 0, w, h), _px(12, s), fill=(*WARNING, 255)))
    img.alpha_composite(_shape((w, h), (_px(3, s) if risky_edge else 0, 0, w, h), _px(12, s),
                               fill=(*BAR_FILL, 255)))
    img.alpha_composite(_shape((w, h), (0, 0, w, h), _px(12, s), outline=BAR_BORDER, width=s))
    draw = ImageDraw.Draw(img)
    regions: dict[str, tuple[int, int, int, int]] = {}

    def button(name: str, box: tuple[int, int, int, int]) -> None:
        accent = name in ("allow", "continue")
        fill = (*(WARNING if view.risky and name == "allow" else ACCENT), 255) if accent else BUTTON_FILL
        img.alpha_composite(_shape((w, h), box, _px(8, s), fill=fill,
                                   outline=None if accent else BAR_BORDER, width=s))
        color = BUTTON_TEXT_ON_ACCENT if accent else TEXT
        draw.text(((box[0] + box[2]) / 2, (box[1] + box[3]) / 2), BUTTON_LABELS[name], fill=color, font=f13b,
                  anchor="mm")
        regions[name] = box

    if view.phase in ("asking", "paused"):
        x = pad
        if view.risky:
            x += _px(3, s)
        if preview is not None:
            top = (h - ph) // 2
            pic = preview.convert("RGBA").resize((pw, ph), Image.Resampling.NEAREST)
            mask = _shape((pw, ph), (0, 0, pw, ph), _px(6, s), fill=(255, 255, 255, 255)).getchannel("A")
            img.paste(pic, (x, top), mask)
            img.alpha_composite(_shape((w, h), (x, top, x + pw, top + ph), _px(6, s), outline=BAR_BORDER, width=s))
            x += pw + _px(14, s)
        y = (h - text_h) // 2 + _px(2, s)
        for t in lines1:
            draw.text((x, y), t, fill=TEXT_2, font=f13)
            y += lh13
        y += _px(2, s)
        for t in lines2:
            draw.text((x, y), t, fill=WARNING if view.risky else TEXT, font=f15b)
            y += lh15
        for t in more:
            draw.text((x, y), t, fill=TEXT_2, font=f13)
            y += lh13
        y += _px(4, s)
        for t in keys:
            draw.text((x, y), t, fill=TEXT_2, font=f13)
            y += lh13
        bx = w - pad - col_w
        by = (h - buttons_h) // 2
        for name in buttons:
            button(name, (bx, by, bx + col_w, by + button_h))
            by += button_h + _px(6, s)
        if view.risky and view.hold > 0:
            line_h = _px(3, s)
            fill_w = int(round((w - 2 * _px(12, s)) * max(0.0, min(1.0, view.hold))))
            draw.rectangle((_px(12, s), h - line_h - _px(2, s), _px(12, s) + fill_w, h - _px(3, s)), fill=WARNING)
    else:
        cy = h // 2
        x = pad
        r = ring / 2
        draw_ring = _shape((w, h), (x, cy - r, x + ring, cy + r), r, outline=(*ACCENT, 255), width=2 * s)
        img.alpha_composite(draw_ring)
        x += ring + _px(10, s)
        draw.text((x, cy), title, fill=TEXT, font=f14, anchor="lm")
        x += int(math.ceil(title_w))
        if tail:
            draw.text((x, cy), tail, fill=TEXT_2, font=f13, anchor="lm")
        stop_x = w - _px(6, s) - stop_w
        button("stop", (stop_x, (h - button_h) // 2, stop_x + stop_w, (h - button_h) // 2 + button_h))
    # Nothing outside the bar's rounded corners (the warning edge is drawn square).
    outline = _shape((w, h), (0, 0, w, h), _px(12, s), fill=(255, 255, 255, 255)).getchannel("A")
    img.putalpha(ImageChops.darker(img.getchannel("A"), outline))
    return img, regions


def render_mark(scale: float = 1.0) -> Image.Image:
    """The cross-hair on the screen: a 24 px ring and cross, 2 px, in the accent colour with a
    1 px dark outline, on a transparent square."""
    s = max(0.5, float(scale))
    size = _px(28, s)
    big = Image.new("RGBA", (size * _SS, size * _SS), (0, 0, 0, 0))
    draw = ImageDraw.Draw(big)
    c = size * _SS / 2
    r = _px(9, s) * _SS
    arm_in, arm_out = _px(5, s) * _SS, _px(12, s) * _SS
    for color, width in (((12, 16, 13, 230), _px(4, s) * _SS), ((*ACCENT, 255), _px(2, s) * _SS)):
        draw.ellipse((c - r, c - r, c + r, c + r), outline=color, width=width)
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            draw.line((c + dx * arm_in, c + dy * arm_in, c + dx * arm_out, c + dy * arm_out), fill=color, width=width)
    return big.resize((size, size), Image.Resampling.LANCZOS)


# ---------------------------------------------------------------------------
# Win32 bindings (Windows only)
# ---------------------------------------------------------------------------


class _Win32:
    """The functions WinScreen uses, with their prototypes. Made once, on Windows only."""

    def __init__(self) -> None:
        dll = ctypes.WinDLL  # type: ignore[attr-defined]
        self.user32 = u = dll("user32", use_last_error=True)
        self.kernel32 = k = dll("kernel32", use_last_error=True)
        self.advapi32 = a = dll("advapi32", use_last_error=True)
        self.gdi32 = g = dll("gdi32", use_last_error=True)
        self.dwmapi = d = dll("dwmapi")
        try:
            self.shcore = dll("shcore")
        except OSError:
            self.shcore = None
        p = ctypes.POINTER
        c_void_p = ctypes.c_void_p

        def fn(lib: Any, name: str, restype: Any, *argtypes: Any) -> None:
            try:
                f = getattr(lib, name)
            except AttributeError:
                log.debug("%s is not available on this Windows", name)
                return
            f.restype = restype
            f.argtypes = list(argtypes)

        # user32: DPI, metrics, input
        fn(u, "SetThreadDpiAwarenessContext", HANDLE, HANDLE)  # DPI_AWARENESS_CONTEXT (HANDLE) -> previous
        fn(u, "GetSystemMetrics", INT, INT)
        fn(u, "SendInput", UINT, UINT, p(INPUT), INT)  # UINT SendInput(UINT cInputs, LPINPUT pInputs, int cbSize)
        fn(u, "MapVirtualKeyW", UINT, UINT, UINT)
        fn(u, "GetCursorPos", BOOL, p(POINT))
        fn(u, "SetCursorPos", BOOL, INT, INT)
        # windows
        fn(u, "GetForegroundWindow", HWND)
        fn(u, "WindowFromPoint", HWND, POINT)  # (POINT by value)
        fn(u, "GetAncestor", HWND, HWND, UINT)
        fn(u, "GetWindowThreadProcessId", DWORD, HWND, p(DWORD))
        fn(u, "GetWindowTextLengthW", INT, HWND)
        fn(u, "GetWindowTextW", INT, HWND, ctypes.c_wchar_p, INT)
        fn(u, "GetClassNameW", INT, HWND, ctypes.c_wchar_p, INT)
        fn(u, "GetWindowRect", BOOL, HWND, p(RECT))
        fn(u, "IsWindowVisible", BOOL, HWND)
        fn(u, "IsIconic", BOOL, HWND)
        fn(u, "IsWindow", BOOL, HWND)
        fn(u, "EnumWindows", BOOL, WNDENUMPROC, LPARAM)
        fn(u, "FindWindowExW", HWND, HWND, HWND, LPCWSTR, LPCWSTR)
        fn(u, "GetGUIThreadInfo", BOOL, DWORD, p(GUITHREADINFO))
        fn(u, "GetWindowLongW", LONG, HWND, INT)
        fn(u, "GetShellWindow", HWND)
        fn(u, "ShowWindow", BOOL, HWND, INT)
        fn(u, "ShowWindowAsync", BOOL, HWND, INT)
        fn(u, "FlashWindowEx", BOOL, p(FLASHWINFO))
        fn(u, "SetWindowPos", BOOL, HWND, HWND, INT, INT, INT, INT, UINT)
        fn(u, "SetWindowDisplayAffinity", BOOL, HWND, DWORD)
        fn(u, "SystemParametersInfoW", BOOL, UINT, UINT, c_void_p, UINT)
        fn(u, "MonitorFromPoint", HMONITOR, POINT, DWORD)
        fn(u, "GetMonitorInfoW", BOOL, HMONITOR, p(MONITORINFO))
        # desktops
        fn(u, "OpenInputDesktop", HANDLE, DWORD, BOOL, DWORD)  # HDESK OpenInputDesktop(DWORD, BOOL, ACCESS_MASK)
        fn(u, "GetUserObjectInformationW", BOOL, HANDLE, INT, c_void_p, DWORD, p(DWORD))
        fn(u, "CloseDesktop", BOOL, HANDLE)
        # hook and message loop
        fn(u, "SetWindowsHookExW", HHOOK, INT, HOOKPROC, HINSTANCE, DWORD)
        fn(u, "UnhookWindowsHookEx", BOOL, HHOOK)
        fn(u, "CallNextHookEx", LRESULT, HHOOK, INT, WPARAM, LPARAM)
        fn(u, "GetMessageW", BOOL, p(MSG), HWND, UINT, UINT)
        fn(u, "PeekMessageW", BOOL, p(MSG), HWND, UINT, UINT, UINT)
        fn(u, "TranslateMessage", BOOL, p(MSG))
        fn(u, "DispatchMessageW", LRESULT, p(MSG))
        fn(u, "PostThreadMessageW", BOOL, DWORD, UINT, WPARAM, LPARAM)
        fn(u, "PostQuitMessage", None, INT)
        fn(u, "SendMessageW", LRESULT, HWND, UINT, WPARAM, LPARAM)
        # window classes and windows
        fn(u, "RegisterClassExW", ATOM, p(WNDCLASSEXW))
        fn(u, "UnregisterClassW", BOOL, LPCWSTR, HINSTANCE)
        fn(u, "CreateWindowExW", HWND, DWORD, LPCWSTR, LPCWSTR, DWORD, INT, INT, INT, INT, HWND, HMENU, HINSTANCE,
           c_void_p)
        fn(u, "DestroyWindow", BOOL, HWND)
        fn(u, "DefWindowProcW", LRESULT, HWND, UINT, WPARAM, LPARAM)
        fn(u, "UpdateWindow", BOOL, HWND)
        fn(u, "SetTimer", UINT_PTR, HWND, UINT_PTR, UINT, c_void_p)
        fn(u, "KillTimer", BOOL, HWND, UINT_PTR)
        fn(u, "SetCapture", HWND, HWND)
        fn(u, "ReleaseCapture", BOOL)
        fn(u, "LoadCursorW", HCURSOR, HINSTANCE, c_void_p)  # (MAKEINTRESOURCE: an integer as a pointer)
        fn(u, "UpdateLayeredWindow", BOOL, HWND, HDC, p(POINT), p(SIZE), HDC, p(POINT), COLORREF,
           p(BLENDFUNCTION), DWORD)
        fn(u, "GetDC", HDC, HWND)
        fn(u, "ReleaseDC", INT, HWND, HDC)
        # kernel32
        fn(k, "GetCurrentProcess", HANDLE)
        fn(k, "GetCurrentThreadId", DWORD)
        fn(k, "GetModuleHandleW", HINSTANCE, LPCWSTR)
        fn(k, "OpenProcess", HANDLE, DWORD, BOOL, DWORD)
        fn(k, "QueryFullProcessImageNameW", BOOL, HANDLE, DWORD, ctypes.c_wchar_p, p(DWORD))
        fn(k, "CloseHandle", BOOL, HANDLE)
        # advapi32
        fn(a, "OpenProcessToken", BOOL, HANDLE, DWORD, p(HANDLE))
        fn(a, "GetTokenInformation", BOOL, HANDLE, INT, c_void_p, DWORD, p(DWORD))
        # gdi32
        fn(g, "CreateCompatibleDC", HDC, HDC)
        fn(g, "DeleteDC", BOOL, HDC)
        fn(g, "CreateDIBSection", HBITMAP, HDC, p(BITMAPINFO), UINT, p(c_void_p), HANDLE, DWORD)
        fn(g, "SelectObject", HGDIOBJ, HDC, HGDIOBJ)
        fn(g, "DeleteObject", BOOL, HGDIOBJ)
        fn(g, "CreateSolidBrush", HBRUSH, COLORREF)
        # dwmapi: HRESULT DwmGetWindowAttribute(HWND, DWORD dwAttribute, PVOID pvAttribute, DWORD cbAttribute)
        fn(d, "DwmGetWindowAttribute", HRESULT, HWND, DWORD, c_void_p, DWORD)
        # shcore: HRESULT GetDpiForMonitor(HMONITOR, MONITOR_DPI_TYPE, UINT *dpiX, UINT *dpiY)
        if self.shcore is not None:
            fn(self.shcore, "GetDpiForMonitor", HRESULT, HMONITOR, INT, p(UINT), p(UINT))


_API: _Win32 | None = None


def _api() -> _Win32:
    global _API
    if _API is None:
        if not IS_WINDOWS:
            raise ScreenError("Screen control works only on Windows.")
        _API = _Win32()
    return _API


@contextlib.contextmanager
def _dpi_aware() -> Any:
    """This thread per-monitor DPI aware for a moment (physical pixels), then as before."""
    u = _api().user32
    old = None
    try:
        old = u.SetThreadDpiAwarenessContext(ctypes.c_void_p(DPI_PER_MONITOR_V2)) or \
            u.SetThreadDpiAwarenessContext(ctypes.c_void_p(DPI_PER_MONITOR))
    except AttributeError:  # (before Windows 10 1607)
        old = None
    try:
        yield
    finally:
        if old:
            with contextlib.suppress(AttributeError):
                u.SetThreadDpiAwarenessContext(ctypes.c_void_p(old))


def _base_name(path: str) -> str:
    base = path.replace("/", "\\").rsplit("\\", 1)[-1].lower()
    return base[:-4] if base.endswith(".exe") else base


# ---------------------------------------------------------------------------
# WinScreen
# ---------------------------------------------------------------------------


class WinScreen:
    """``screen.ScreenBackend`` for Windows."""

    def __init__(self) -> None:
        self._ui_thread: threading.Thread | None = None
        self._lingering: list[threading.Thread] = []  # a finished run's threads that hadn't ended yet
        self._ui_tid = 0
        # The keyboard hook lives on a thread of its own ("keys"), never the ui thread: drawing the
        # bar takes up to a few hundred ms, and Windows drops a low-level hook that answers slower
        # than that (the stop key would then do nothing).
        self._keys_thread: threading.Thread | None = None
        self._keys_tid = 0
        self._keys_ready = threading.Event()
        self._keys_calls: queue.SimpleQueue = queue.SimpleQueue()
        self._ready = threading.Event()
        self._error = ""
        self._calls: queue.SimpleQueue = queue.SimpleQueue()
        self._beat = 0.0
        self._halted = True
        self._running = False
        self._stop_sent = False
        self._on_stop: Callable[[str], None] = lambda reason: None
        self._on_user: Callable[[], None] = lambda: None
        self._on_answer: Callable[[str, bool, bool, bool, float], None] = lambda *a: None
        self._hook: Any = None
        self._hook_proc = HOOKPROC(self._hook_cb)  # (kept alive as long as this object)
        self._wnd_proc = WNDPROC(self._wnd_cb)
        self._probe_seen = threading.Event()
        self._held: set[int] = set()
        self._bar: Any = None
        self._mark: Any = None
        self._view = BarView()
        self._view_lock = threading.Lock()
        self._buttons: dict[str, tuple[int, int, int, int]] = {}
        self._pressed = ""
        self._bar_rect: Rect = (0, 0, 0, 0)
        self._shown_second = -1
        self._placed: tuple[int, int] | None = None
        self._excluded = True  # the bar is left out of captures by Windows (else it is hidden for each)
        self._minimised: list[int] = []
        self._scale = 1.0
        self._apps: dict[str, str] | None = None
        self._classes: list[str] = []
        self._test_windows: list[Any] = []

    # -- facts about the PC --------------------------------------------------------------

    def problem(self) -> str:
        if not IS_WINDOWS:
            return WHY_NOT_WINDOWS
        try:
            if self._own_elevated():
                return WHY_ADMIN
            if not self.desktop_ok():
                return WHY_LOCKED
        except Exception:  # noqa: BLE001
            log.exception("Checking the desktop failed")
            return WHY_LOCKED
        return ""

    def _own_elevated(self) -> bool:
        api = _api()
        return self._elevation(api.kernel32.GetCurrentProcess()) is not False

    def _elevation(self, process: Any) -> bool | None:
        """True / False, or None when the token can't be read."""
        api = _api()
        token = HANDLE()
        if not api.advapi32.OpenProcessToken(process, TOKEN_QUERY, ctypes.byref(token)):
            return None
        try:
            info = TOKEN_ELEVATION()
            size = DWORD()
            if not api.advapi32.GetTokenInformation(token, TOKEN_ELEVATION_CLASS, ctypes.byref(info),
                                                    ctypes.sizeof(info), ctypes.byref(size)):
                return None
            return bool(info.TokenIsElevated)
        finally:
            api.kernel32.CloseHandle(token)

    def display(self) -> tuple[int, int, int]:
        api = _api()
        with _dpi_aware():
            width = api.user32.GetSystemMetrics(SM_CXSCREEN)
            height = api.user32.GetSystemMetrics(SM_CYSCREEN)
            return self._scaling(), int(width), int(height)

    def _scaling(self) -> int:
        """The main screen's scaling in percent (100, 125, 150 ...)."""
        api = _api()
        if api.shcore is None:
            return 100
        try:
            monitor = api.user32.MonitorFromPoint(POINT(0, 0), MONITOR_DEFAULTTOPRIMARY)
            dpi_x, dpi_y = UINT(), UINT()
            if api.shcore.GetDpiForMonitor(monitor, MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) == 0:
                return int(round(dpi_x.value * 100 / 96))
        except (AttributeError, OSError):
            pass
        return 100

    def init_worker(self) -> None:
        """The worker thread works in physical pixels from now on."""
        u = _api().user32
        try:
            if not u.SetThreadDpiAwarenessContext(ctypes.c_void_p(DPI_PER_MONITOR_V2)):
                u.SetThreadDpiAwarenessContext(ctypes.c_void_p(DPI_PER_MONITOR))
        except AttributeError:
            log.warning("This Windows can't make a thread DPI aware: clicks may land off target")

    # -- start and finish -----------------------------------------------------------------

    def start(self, on_stop: Callable[[str], None], on_user: Callable[[], None],
              on_answer: Callable[[str, bool, bool, bool, float], None], *, minimise: bool = True) -> None:
        if self._ui_thread is not None:
            self.finish()
        for old in self._lingering:
            # Two bar threads would share one hook, one bar and one call queue: never.
            old.join(_STOP_EXIT_SECONDS)
            if old.is_alive():
                raise ScreenError(MSG_BAR_STILL_CLOSING)
        self._lingering = []
        self._on_stop, self._on_user, self._on_answer = on_stop, on_user, on_answer
        self._halted = False
        self._stop_sent = False
        self._placed = None
        self._held = set()
        with self._view_lock:
            self._view = BarView()
        self._ready.clear()
        self._keys_ready.clear()
        self._error = ""
        self._ui_thread = threading.Thread(target=self._ui_main, name="screen-ui", daemon=True)
        self._ui_thread.start()
        if self._ready.wait(UI_START_SECONDS) and not self._error:
            self._keys_thread = threading.Thread(target=self._keys_main, name="screen-keys", daemon=True)
            self._keys_thread.start()
            self._keys_ready.wait(UI_START_SECONDS)
        if not self._ready.is_set() or not self._keys_ready.is_set() or self._error:
            error = self._error or PROBLEM_HOOK
            self.finish()
            raise ScreenError(error[:1].upper() + error[1:] + ".")
        self._running = True
        self._beat = time.monotonic()
        if minimise:
            self._minimise_own()

    def halt(self) -> None:
        self._halted = True

    def finish(self) -> None:
        self._halted = True
        self._running = False
        if IS_WINDOWS:
            release = [key_input(vk, up=True) for vk in (VK_CONTROL, VK_MENU, VK_SHIFT)]
            release += [INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=f, dwExtraInfo=ARCHITECT_TAG))
                        for f in (MOUSEEVENTF_LEFTUP, MOUSEEVENTF_RIGHTUP)]
            with contextlib.suppress(Exception):
                self._send(release, guard=False)
        for thread, quit_it in ((self._keys_thread, lambda: self._on_keys(self._ui_quit, wait=False)),
                                (self._ui_thread, lambda: self._ui(self._ui_quit, wait=False))):
            if thread is None:
                continue
            with contextlib.suppress(Exception):
                quit_it()
            thread.join(_STOP_EXIT_SECONDS)
            if thread.is_alive():
                log.warning("The screen bar's %s thread did not end in time", thread.name)
                self._lingering.append(thread)
        self._keys_thread = None
        self._keys_tid = 0
        self._ui_thread = None
        self._ui_tid = 0
        self._bar_rect = (0, 0, 0, 0)
        self._flash_own()

    def heartbeat_age(self) -> float:
        if not self._running or any(t is None or not t.is_alive() for t in (self._ui_thread, self._keys_thread)):
            return math.inf
        return max(0.0, time.monotonic() - self._beat)

    def probe_hook(self) -> bool:
        if not self._running:
            return False
        self._probe_seen.clear()
        self._send([key_input(VK_F24, up=False), key_input(VK_F24, up=True)], guard=False)
        if self._probe_seen.wait(PROBE_SECONDS):
            return True
        with contextlib.suppress(Exception):
            self._on_keys(self._install_hook, timeout=1.0)  # (Windows may have removed it: once more)
        return False

    # -- the ui thread --------------------------------------------------------------------

    def _ui(self, fn: Callable[[], Any], *, wait: bool = True, timeout: float = 2.0) -> Any:
        """Run ``fn`` on the ui thread (it owns the windows)."""
        return self._post(self._ui_tid, self._calls, fn, wait=wait, timeout=timeout)

    def _on_keys(self, fn: Callable[[], Any], *, wait: bool = True, timeout: float = 2.0) -> Any:
        """Run ``fn`` on the keys thread (it owns the keyboard hook)."""
        return self._post(self._keys_tid, self._keys_calls, fn, wait=wait, timeout=timeout)

    def _post(self, tid: int, calls: queue.SimpleQueue, fn: Callable[[], Any], *, wait: bool,
              timeout: float) -> Any:
        item: list[Any] = [fn, threading.Event(), None, None]
        calls.put(item)
        if not tid or not _api().user32.PostThreadMessageW(tid, WM_APP_CALL, 0, 0):
            raise ScreenError("Architect's control bar isn't answering.")
        if not wait:
            return None
        if not item[1].wait(timeout):
            raise ScreenError("Architect's control bar isn't answering.")
        if item[3] is not None:
            raise item[3]
        return item[2]

    def _drain(self, calls: queue.SimpleQueue | None = None) -> None:
        calls = self._calls if calls is None else calls
        while True:
            try:
                item = calls.get_nowait()
            except queue.Empty:
                return
            try:
                item[2] = item[0]()
            except BaseException as exc:  # noqa: BLE001 - handed back to the caller
                item[3] = exc
            item[1].set()

    def _ui_main(self) -> None:
        api = _api()
        u, k = api.user32, api.kernel32
        msg = MSG()
        hinst = k.GetModuleHandleW(None)
        try:
            with contextlib.suppress(AttributeError):
                if not u.SetThreadDpiAwarenessContext(ctypes.c_void_p(DPI_PER_MONITOR_V2)):
                    u.SetThreadDpiAwarenessContext(ctypes.c_void_p(DPI_PER_MONITOR))
            u.PeekMessageW(ctypes.byref(msg), None, WM_USER, WM_USER, PM_NOREMOVE)  # (makes the message queue)
            self._ui_tid = k.GetCurrentThreadId()
            self._scale = self._scaling() / 100
            self._register("ArchitectScreenBar", hinst, None)
            ex = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_LAYERED
            self._bar = u.CreateWindowExW(ex, "ArchitectScreenBar", "Architect", WS_POPUP, 0, 0, 1, 1, None, None, hinst,
                                          None)
            self._mark = u.CreateWindowExW(ex | WS_EX_TRANSPARENT, "ArchitectScreenBar", "", WS_POPUP, 0, 0, 1, 1, None,
                                           None, hinst, None)
            if not self._bar or not self._mark:
                self._error = PROBLEM_BAR
                return
            for hwnd in (self._bar, self._mark):
                # Kept out of screenshots (Windows 10 2004 and later); else hidden for each capture.
                if not u.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE):
                    self._excluded = False
            if not u.SetTimer(self._bar, TIMER_ID, TIMER_MS, None):
                self._error = PROBLEM_BAR
                return
            self._beat = time.monotonic()
            self._ready.set()
            while True:
                got = u.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if got == 0 or got == -1:
                    break
                if not msg.hwnd and msg.message == WM_APP_CALL:
                    self._drain()
                    continue
                u.TranslateMessage(ctypes.byref(msg))
                u.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:  # noqa: BLE001
            log.warning("The screen bar's thread failed: %s", type(exc).__name__)
            self._error = self._error or PROBLEM_BAR
        finally:
            self._ui_cleanup(hinst)
            self._ready.set()
            self._drain()

    def _keys_main(self) -> None:
        """The keys thread: the keyboard hook (Esc, F8, F9 and the probe) and nothing else, so a
        key is always answered at once."""
        api = _api()
        u, k = api.user32, api.kernel32
        msg = MSG()
        try:
            u.PeekMessageW(ctypes.byref(msg), None, WM_USER, WM_USER, PM_NOREMOVE)  # (makes the message queue)
            self._keys_tid = k.GetCurrentThreadId()
            if not self._install_hook():
                self._error = self._error or PROBLEM_HOOK
                return
            self._keys_ready.set()
            while True:
                got = u.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if got == 0 or got == -1:
                    break
                if not msg.hwnd and msg.message == WM_APP_CALL:
                    self._drain(self._keys_calls)
                    continue
                u.TranslateMessage(ctypes.byref(msg))
                u.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:  # noqa: BLE001
            log.warning("The screen bar's keys thread failed: %s", type(exc).__name__)
            self._error = self._error or PROBLEM_HOOK
        finally:
            with contextlib.suppress(Exception):
                if self._hook:
                    u.UnhookWindowsHookEx(self._hook)
            self._hook = None
            self._keys_ready.set()
            self._drain(self._keys_calls)

    def _register(self, name: str, hinst: Any, brush: Any) -> None:
        u = _api().user32
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = 0
        wc.lpfnWndProc = self._wnd_proc
        wc.hInstance = hinst
        wc.hCursor = u.LoadCursorW(None, ctypes.c_void_p(IDC_ARROW))
        wc.hbrBackground = brush
        wc.lpszClassName = name
        if u.RegisterClassExW(ctypes.byref(wc)):
            self._classes.append(name)

    def _install_hook(self) -> bool:
        api = _api()
        if self._hook:
            api.user32.UnhookWindowsHookEx(self._hook)
            self._hook = None
        self._hook = api.user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._hook_proc,
                                                  api.kernel32.GetModuleHandleW(None), 0)
        return bool(self._hook)

    def _ui_quit(self) -> None:
        _api().user32.PostQuitMessage(0)

    def _ui_cleanup(self, hinst: Any) -> None:
        u = _api().user32
        with contextlib.suppress(Exception):
            if self._bar:
                u.KillTimer(self._bar, TIMER_ID)
            for hwnd in (*self._test_windows, self._mark, self._bar):
                if hwnd:
                    u.DestroyWindow(hwnd)
            self._test_windows = []
            self._bar = self._mark = None
            for name in self._classes:
                u.UnregisterClassW(name, hinst)
            self._classes = []

    def _hook_cb(self, code: int, wparam: int, lparam: int) -> int:
        """The keyboard hook (on the keys thread): flags only, no waiting."""
        try:
            if code == HC_ACTION and lparam:
                k = KBDLLHOOKSTRUCT.from_address(lparam)
                down = wparam in (WM_KEYDOWN, WM_SYSKEYDOWN)
                vk = int(k.vkCode)
                if k.dwExtraInfo == ARCHITECT_TAG:
                    if vk == VK_F24:  # the probe: seen, and nobody else gets it
                        if down:
                            self._probe_seen.set()
                        return 1
                else:
                    physical = not (k.flags & LLKHF_INJECTED)
                    if vk == VK_ESCAPE:  # any Esc that isn't Architect's own stops, and is swallowed
                        if down and not self._stop_sent:
                            self._stop_sent = True
                            self._halted = True
                            self._on_stop("esc")
                        return 1
                    if vk in (VK_F8, VK_F9):
                        repeat = down and vk in self._held
                        if down:
                            self._held.add(vk)
                        else:
                            self._held.discard(vk)
                        with self._view_lock:
                            asking = self._view.phase in ("asking", "paused")
                        if asking:
                            self._on_answer("allow" if vk == VK_F8 else "skip", down, physical, repeat,
                                            time.monotonic())
                            return 1
                    if down and self._running:
                        self._on_user()
        except Exception:  # noqa: BLE001 - a hook must never raise
            pass
        return _api().user32.CallNextHookEx(None, code, wparam, lparam)

    def _wnd_cb(self, hwnd: Any, msg: int, wparam: int, lparam: int) -> int:
        u = _api().user32
        try:
            if hwnd and hwnd in (self._bar, self._mark):
                if msg == WM_MOUSEACTIVATE:
                    return MA_NOACTIVATE  # the driven app keeps the focus
                if hwnd == self._bar:
                    if msg == WM_TIMER and wparam == TIMER_ID:
                        self._tick()
                        return 0
                    if msg in (WM_LBUTTONDOWN, WM_LBUTTONUP):
                        x = ctypes.c_int16(lparam & 0xFFFF).value
                        y = ctypes.c_int16((lparam >> 16) & 0xFFFF).value
                        self._press(x, y, msg == WM_LBUTTONDOWN)
                        return 0
                    if msg == WM_CAPTURECHANGED and self._pressed:
                        self._press(-1, -1, False)
                        return 0
        except Exception:  # noqa: BLE001 - a window procedure must never raise
            log.debug("The screen bar's window procedure failed", exc_info=True)
        return u.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _press(self, x: int, y: int, down: bool) -> None:
        """A mouse button on the bar."""
        u = _api().user32
        now = time.monotonic()
        if down:
            name = next((n for n, (x0, y0, x1, y1) in self._buttons.items()
                         if x0 <= x < x1 and y0 <= y < y1), "")
            if not name:
                return
            if name == "stop":
                if not self._stop_sent:
                    self._stop_sent = True
                    self._halted = True
                    self._on_stop("button")
                return
            self._pressed = name
            u.SetCapture(self._bar)
            self._on_answer("skip" if name == "skip" else "allow", True, True, False, now)
            return
        if self._pressed:
            name, self._pressed = self._pressed, ""
            u.ReleaseCapture()
            self._on_answer("skip" if name == "skip" else "allow", False, True, False, now)

    def _tick(self) -> None:
        """Every 100 ms on the ui thread: the heartbeat, the corners, top-most, the counter."""
        u = _api().user32
        self._beat = time.monotonic()
        pt = POINT()
        if self._running and not self._stop_sent and u.GetCursorPos(ctypes.byref(pt)):
            info = MONITORINFO()
            info.cbSize = ctypes.sizeof(MONITORINFO)
            monitor = u.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
            if monitor and u.GetMonitorInfoW(monitor, ctypes.byref(info)):
                r = info.rcMonitor
                near_x = pt.x <= r.left + CORNER or pt.x >= r.right - 1 - CORNER
                near_y = pt.y <= r.top + CORNER or pt.y >= r.bottom - 1 - CORNER
                placed = self._placed
                ours = placed is not None and abs(pt.x - placed[0]) <= 8 and abs(pt.y - placed[1]) <= 8
                if near_x and near_y and not ours:
                    self._stop_sent = True
                    self._halted = True
                    self._on_stop("corner")
        with self._view_lock:
            view = self._view
        if view.phase != "hidden":
            flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
            u.SetWindowPos(self._bar, ctypes.c_void_p(HWND_TOPMOST), 0, 0, 0, 0, flags)
            if view.mark is not None:
                u.SetWindowPos(self._mark, ctypes.c_void_p(HWND_TOPMOST), 0, 0, 0, 0, flags)
            if view.since is not None:
                second = int(time.monotonic() - view.since)
                if second != self._shown_second:
                    self._paint()

    # -- the bar ---------------------------------------------------------------------------

    def show(self, view: BarView) -> None:
        with self._view_lock:
            self._view = view
        if self._ui_thread is None or not self._ui_tid:
            return
        self._ui(self._paint, timeout=1.0)

    def bar_rect(self) -> Rect:
        return self._bar_rect

    def _paint(self) -> None:
        u = _api().user32
        with self._view_lock:
            view = self._view
        if not self._bar:
            return
        if view.phase == "hidden":
            u.ShowWindow(self._bar, SW_HIDE)
            u.ShowWindow(self._mark, SW_HIDE)
            self._bar_rect = (0, 0, 0, 0)
            return
        now = time.monotonic()
        self._shown_second = int(now - view.since) if view.since is not None else -1
        work = RECT()
        if not u.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(work), 0):
            work = RECT(0, 0, u.GetSystemMetrics(SM_CXSCREEN), u.GetSystemMetrics(SM_CYSCREEN))
        gap = _px(BAR_GAP, self._scale)
        image, buttons = render_bar(view, scale=self._scale, now=now, max_width=work.right - work.left - 2 * gap)
        x = work.left + (work.right - work.left - image.width) // 2
        y = work.top + gap if view.top else work.bottom - gap - image.height
        self._layered(self._bar, image, x, y)
        self._buttons = buttons
        self._bar_rect = (x, y, x + image.width, y + image.height)
        u.ShowWindow(self._bar, SW_SHOWNOACTIVATE)
        if view.mark is not None:
            mark = render_mark(self._scale)
            self._layered(self._mark, mark, view.mark[0] - mark.width // 2, view.mark[1] - mark.height // 2)
            u.ShowWindow(self._mark, SW_SHOWNOACTIVATE)
        else:
            u.ShowWindow(self._mark, SW_HIDE)

    def _layered(self, hwnd: Any, image: Image.Image, x: int, y: int) -> None:
        """Put an RGBA picture on a layered window (per-pixel alpha) at (x, y)."""
        api = _api()
        u, g = api.user32, api.gdi32
        w, h = image.size
        data = image.tobytes("raw", "BGRa")  # premultiplied BGRA, top row first
        screen_dc = u.GetDC(None)
        mem_dc = g.CreateCompatibleDC(screen_dc)
        info = BITMAPINFO()
        info.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        info.bmiHeader.biWidth = w
        info.bmiHeader.biHeight = -h  # (top-down)
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        info.bmiHeader.biCompression = BI_RGB
        bits = ctypes.c_void_p()
        bitmap = g.CreateDIBSection(screen_dc, ctypes.byref(info), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
        try:
            if not bitmap or not bits.value:
                raise ScreenError("The bar couldn't be drawn.")
            ctypes.memmove(bits.value, data, len(data))
            old = g.SelectObject(mem_dc, bitmap)
            blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
            ok = u.UpdateLayeredWindow(hwnd, screen_dc, ctypes.byref(POINT(x, y)), ctypes.byref(SIZE(w, h)), mem_dc,
                                       ctypes.byref(POINT(0, 0)), 0, ctypes.byref(blend), ULW_ALPHA)
            g.SelectObject(mem_dc, old)
            if not ok:
                raise ScreenError("The bar couldn't be drawn.")
        finally:
            if bitmap:
                g.DeleteObject(bitmap)
            g.DeleteDC(mem_dc)
            u.ReleaseDC(None, screen_dc)

    # -- Architect's own windows --------------------------------------------------------------

    def _top_windows(self) -> list[Any]:
        api = _api()
        found: list[Any] = []

        def each(hwnd: Any, _lparam: int) -> int:
            found.append(hwnd)
            return 1

        callback = WNDENUMPROC(each)
        api.user32.EnumWindows(callback, 0)
        return found

    def _minimise_own(self) -> None:
        """Architect's own windows (its pages in Edge or another browser) go to the taskbar."""
        u = _api().user32
        self._minimised = []
        for hwnd in self._top_windows():
            if hwnd in (self._bar, self._mark) or not u.IsWindowVisible(hwnd) or u.IsIconic(hwnd):
                continue
            if winsys.is_own_title(self._text(hwnd)):
                u.ShowWindowAsync(hwnd, SW_SHOWMINNOACTIVE)
                self._minimised.append(hwnd)

    def _flash_own(self) -> None:
        """At the end: Architect's taskbar button flashes; the window stays where it is."""
        if not IS_WINDOWS:
            return
        u = _api().user32
        for hwnd in self._minimised:
            with contextlib.suppress(Exception):
                if u.IsWindow(hwnd):
                    info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, FLASHW_TRAY | FLASHW_TIMERNOFG, 0, 0)
                    u.FlashWindowEx(ctypes.byref(info))
        self._minimised = []

    # -- windows and processes -------------------------------------------------------------

    def _text(self, hwnd: Any) -> str:
        u = _api().user32
        n = u.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(min(n, 1024) + 1)
        u.GetWindowTextW(hwnd, buf, len(buf))
        return buf.value

    def _class(self, hwnd: Any) -> str:
        buf = ctypes.create_unicode_buffer(257)
        _api().user32.GetClassNameW(hwnd, buf, len(buf))
        return buf.value

    def _process(self, pid: int, cache: dict[int, tuple[str, bool, bool]] | None = None) -> tuple[str, bool, bool]:
        """(program base name, elevated, inspected) of a process. A token that can't be read
        counts as elevated (the safe side)."""
        if cache is not None and pid in cache:
            return cache[pid]
        api = _api()
        out = ("", False, False)
        handle = api.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = DWORD(len(buf))
                exe = _base_name(buf.value) if api.kernel32.QueryFullProcessImageNameW(handle, 0, buf,
                                                                                      ctypes.byref(size)) else ""
                elevated = self._elevation(handle)
                out = (exe, elevated is not False, bool(exe))
            finally:
                api.kernel32.CloseHandle(handle)
        if cache is not None:
            cache[pid] = out
        return out

    def _rect(self, hwnd: Any) -> Rect:
        api = _api()
        r = RECT()
        failed = api.dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(r),
                                                  ctypes.sizeof(r)) != 0
        if failed and not api.user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return (0, 0, 0, 0)
        return (r.left, r.top, r.right, r.bottom)

    def _info(self, hwnd: Any, cache: dict[int, tuple[str, bool, bool]] | None = None) -> WindowInfo:
        api = _api()
        u = api.user32
        if not hwnd:
            return WindowInfo(0, inspected=False)
        root = u.GetAncestor(hwnd, GA_ROOT) or hwnd
        pid = DWORD()
        u.GetWindowThreadProcessId(root, ctypes.byref(pid))
        exe, elevated, inspected = self._process(pid.value, cache)
        cls = self._class(root)
        if exe == "applicationframehost":  # a Store app: the program is the one of its inner window
            core = u.FindWindowExW(root, None, "Windows.UI.Core.CoreWindow", None)
            if core:
                inner = DWORD()
                u.GetWindowThreadProcessId(core, ctypes.byref(inner))
                exe, elevated, inspected = self._process(inner.value, cache)
                pid = inner
            else:
                inspected = False
        shell = u.GetShellWindow()
        desktop = bool(shell and root == shell) or cls in ("Progman", "WorkerW")
        return WindowInfo(hwnd=int(root), title=self._text(root), exe=exe, cls=cls, rect=self._rect(root),
                          elevated=elevated, own=pid.value == os.getpid(), desktop=desktop, inspected=inspected)

    def _cloaked(self, hwnd: Any) -> bool:
        value = DWORD()
        if _api().dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value)) == 0:
            return value.value != 0
        return False

    def windows(self) -> list[WindowInfo]:
        u = _api().user32
        cache: dict[int, tuple[str, bool, bool]] = {}
        out: list[WindowInfo] = []
        ours = {self._bar, self._mark, *self._test_windows}
        for hwnd in self._top_windows():
            if hwnd in ours or not u.IsWindowVisible(hwnd) or u.IsIconic(hwnd) or self._cloaked(hwnd):
                continue
            info = self._info(hwnd, cache)
            left, top, right, bottom = info.rect
            if right - left <= 0 or bottom - top <= 0:
                continue
            out.append(info)
        return out

    def window_at(self, x: int, y: int) -> WindowInfo:
        return self._info(_api().user32.WindowFromPoint(POINT(int(x), int(y))))

    def foreground(self) -> WindowInfo:
        return self._info(_api().user32.GetForegroundWindow())

    def focus_is_password(self) -> bool:
        u = _api().user32
        foreground = u.GetForegroundWindow()
        if not foreground:
            return False
        thread = u.GetWindowThreadProcessId(foreground, None)
        info = GUITHREADINFO()
        info.cbSize = ctypes.sizeof(GUITHREADINFO)
        if not u.GetGUIThreadInfo(thread, ctypes.byref(info)) or not info.hwndFocus:
            return False
        style = u.GetWindowLongW(info.hwndFocus, GWL_STYLE)
        return bool(style & ES_PASSWORD) and "edit" in self._class(info.hwndFocus).lower()

    def desktop_ok(self) -> bool:
        api = _api()
        desk = api.user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
        if not desk:
            return False  # the lock screen or a permission prompt (the secure desktop)
        try:
            buf = ctypes.create_unicode_buffer(256)
            needed = DWORD()
            if not api.user32.GetUserObjectInformationW(desk, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
                return False
            return buf.value.lower() == "default"
        finally:
            api.user32.CloseDesktop(desk)

    # -- capture -------------------------------------------------------------------------

    def capture(self) -> Grab:
        from PIL import ImageGrab

        hidden = False
        if not self._excluded and self._ui_thread is not None:
            with contextlib.suppress(ScreenError):
                self._ui(self._hide_for_capture)
                hidden = True
        try:
            image = ImageGrab.grab()  # the main screen, physical pixels (Pillow sets the DPI context)
        except OSError as exc:
            raise ScreenError("The screen couldn't be captured.") from exc
        finally:
            if hidden:
                with contextlib.suppress(ScreenError):
                    self._ui(self._paint)
        image = image.convert("RGB")
        return Grab(image, (0, 0, image.width, image.height))

    def _hide_for_capture(self) -> None:
        u = _api().user32
        for hwnd in (self._bar, self._mark):
            if hwnd:
                u.ShowWindow(hwnd, SW_HIDE)
        time.sleep(0.03)  # (one composed frame)

    # -- input ---------------------------------------------------------------------------

    def _send(self, inputs: list[INPUT], *, guard: bool = True) -> None:
        if guard and (self._halted or self.heartbeat_age() > 0.3):
            raise ScreenError("Screen control was stopped.")
        if not inputs:
            return
        array = (INPUT * len(inputs))(*inputs)
        sent = _api().user32.SendInput(len(inputs), array, ctypes.sizeof(INPUT))
        if sent != len(inputs):
            raise ScreenError("Windows didn't accept Architect's input.")

    def _virtual(self) -> Rect:
        u = _api().user32
        return (u.GetSystemMetrics(SM_XVIRTUALSCREEN), u.GetSystemMetrics(SM_YVIRTUALSCREEN),
                u.GetSystemMetrics(SM_CXVIRTUALSCREEN), u.GetSystemMetrics(SM_CYVIRTUALSCREEN))

    def cursor(self) -> tuple[int, int]:
        pt = POINT()
        if not _api().user32.GetCursorPos(ctypes.byref(pt)):
            return (-1, -1)
        return (pt.x, pt.y)

    def set_cursor(self, x: int, y: int) -> None:
        self._placed = (int(x), int(y))
        _api().user32.SetCursorPos(int(x), int(y))

    def _move(self, x: int, y: int) -> None:
        """Move the pointer with an absolute move and check it arrived (within 2 px)."""
        self._placed = (int(x), int(y))
        self._send([move_input(x, y, self._virtual())])
        time.sleep(0.03)
        cx, cy = self.cursor()
        if abs(cx - x) > 2 or abs(cy - y) > 2:
            _api().user32.SetCursorPos(int(x), int(y))
            cx, cy = self.cursor()
            if abs(cx - x) > 2 or abs(cy - y) > 2:
                raise ScreenError("The mouse pointer didn't go where Architect sent it.")

    def click(self, x: int, y: int, button: str, count: int) -> None:
        self._move(x, y)
        time.sleep(0.05)
        batches = button_inputs(button, count)
        for i, batch in enumerate(batches):
            if i:
                time.sleep(0.06)
            self._send(batch)

    def type_text(self, text: str, stop: threading.Event) -> None:
        if stop.is_set():
            raise ScreenError("Screen control was stopped.")
        self._send(unicode_inputs(text))
        time.sleep(0.01)

    def press(self, keys: list[int]) -> None:
        scan = _api().user32.MapVirtualKeyW
        downs, ups = key_inputs(list(keys), lambda vk: scan(vk, MAPVK_VK_TO_VSC))
        try:
            self._send(downs + ups)
        except ScreenError:
            with contextlib.suppress(Exception):
                self._send(ups, guard=False)  # (nothing stays held)
            raise

    def scroll(self, x: int, y: int, notches: int) -> None:
        self._move(x, y)
        time.sleep(0.03)
        self._send(wheel_inputs(notches))

    # -- programs ------------------------------------------------------------------------

    def apps(self) -> dict[str, str]:
        if self._apps is None:
            windir = os.environ.get("WINDIR") or os.environ.get("SYSTEMROOT") or r"C:\Windows"
            builtin = {name: str(Path(windir) / rel) for name, rel in BUILTIN_APPS.items()}
            edge = winsys.find_edge()
            if edge:
                builtin["Edge"] = edge
                builtin["Microsoft Edge"] = edge
            dirs = [Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
                    for base in (os.environ.get("PROGRAMDATA", ""), os.environ.get("APPDATA", "")) if base]
            self._apps = find_apps(dirs, builtin)
        return dict(self._apps)

    def open_app(self, path: str) -> None:
        if not path.lower().endswith(".exe") or not os.path.isabs(path) or not os.path.isfile(path):
            raise ScreenError("That program couldn't be found.")
        if self._halted:
            raise ScreenError("Screen control was stopped.")
        try:
            # Not procutil.hidden_kwargs(): its start-up flag would hide the program's window, and
            # the program is the person's, not Architect's helper (no job, Windows' own error mode).
            subprocess.Popen([path], cwd=os.path.dirname(path), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                             creationflags=procutil.CREATE_NEW_PROCESS_GROUP | procutil.CREATE_DEFAULT_ERROR_MODE)
        except OSError as exc:  # also ERROR_ELEVATION_REQUIRED: Architect never starts a program as administrator
            raise ScreenError("That program couldn't be started.") from exc

    def own_names(self) -> list[str]:
        names = [socket.gethostname(), os.environ.get("COMPUTERNAME", "")]
        out: list[str] = []
        for name in names:
            if name and name.lower() not in (n.lower() for n in out):
                out.append(name)
        return out

    # -- "Check this PC" -----------------------------------------------------------------

    def self_test(self) -> list[str]:
        """Check, on the real desktop, what screen control needs (design 6.10): the pointer goes
        where it is sent, typing arrives in Architect's own test window, the screen can be captured
        (and the bar is left out of it), the hook sees Architect's probe key and a stop key, and the
        bar can be shown. Returns the problems found, in plain words (the first one is shown)."""
        why = self.problem()
        if why:
            return [why]
        return self.run_checks()

    def run_checks(self) -> list[str]:
        """The checks of ``self_test`` without the look at elevation and the desktop first
        (``tools/screen_probe.py`` runs them on an elevated CI runner)."""
        if not IS_WINDOWS:
            return [WHY_NOT_WINDOWS]
        stopped = threading.Event()
        try:
            self.start(lambda reason: stopped.set(), lambda: None, lambda *a: None, minimise=False)
        except ScreenError:
            return [self._error or PROBLEM_HOOK]
        problems: list[str] = []
        before = self.cursor()
        try:
            with _dpi_aware():
                problems += self._test_pointer()
                problems += self._test_typing()
                problems += self._test_capture()
                problems += self._test_bar()
                problems += self._test_hook(stopped)
        except Exception as exc:  # noqa: BLE001 - whatever broke, the check did not pass
            log.warning("Check this PC failed: %s", type(exc).__name__)
            problems.append(PROBLEM_HOOK)
        finally:
            with contextlib.suppress(Exception):
                self._ui(self._destroy_test_windows)
            with contextlib.suppress(Exception):
                if before != (-1, -1):
                    self.set_cursor(*before)
            self.finish()
        return problems

    def _test_pointer(self) -> list[str]:
        u = _api().user32
        w, h = u.GetSystemMetrics(SM_CXSCREEN), u.GetSystemMetrics(SM_CYSCREEN)
        for x, y in ((w // 2, h // 2), (1, 1), (w - 2, 1), (1, h - 2), (w - 2, h - 2)):
            self._placed = (x, y)
            self._send([move_input(x, y, self._virtual())], guard=False)
            time.sleep(0.05)
            cx, cy = self.cursor()
            if abs(cx - x) > 1 or abs(cy - y) > 1:
                return [PROBLEM_POINTER]
        return []

    def _test_typing(self) -> list[str]:
        edit = self._ui(self._make_typing_window)
        if not edit:
            return [PROBLEM_TYPING]
        x0, y0, x1, y1 = self._window_rect(edit)
        self.click((x0 + x1) // 2, (y0 + y1) // 2, "left", 1)
        time.sleep(0.25)
        sample = "Hello äö \U0001F600"
        self._send(unicode_inputs(sample), guard=False)
        time.sleep(0.3)
        buf = ctypes.create_unicode_buffer(64)
        _api().user32.SendMessageW(edit, WM_GETTEXT, len(buf), ctypes.addressof(buf))
        return [] if buf.value == sample else [PROBLEM_TYPING]

    def _window_rect(self, hwnd: Any) -> Rect:
        r = RECT()
        _api().user32.GetWindowRect(hwnd, ctypes.byref(r))
        return (r.left, r.top, r.right, r.bottom)

    def _test_capture(self) -> list[str]:
        made = self._ui(self._make_colour_windows)
        if not made:
            return [PROBLEM_CAPTURE]
        (plain, hidden) = made
        time.sleep(0.4)  # (a composed frame)
        image = self.capture().image
        px, py, pr, pb = self._window_rect(plain)
        hx, hy, hr, hb = self._window_rect(hidden)

        def colour(x: int, y: int) -> tuple[int, int, int]:
            if 0 <= x < image.width and 0 <= y < image.height:
                return image.getpixel((x, y))[:3]
            return (0, 0, 0)

        def near(c: tuple[int, int, int], want: tuple[int, int, int]) -> bool:
            return all(abs(a - b) <= 24 for a, b in zip(c, want, strict=True))

        if not near(colour(px + 20, (py + pb) // 2), (255, 0, 255)):
            return [PROBLEM_CAPTURE]
        # The second window asked Windows to be left out of captures: if it shows, the bar would
        # too, and it is hidden for each capture instead.
        if near(colour((hx + hr) // 2, (hy + hb) // 2), (0, 255, 255)):
            self._excluded = False
        return []

    def _test_bar(self) -> list[str]:
        self.show(BarView(phase="deciding", status="Checking this PC…", since=None))
        time.sleep(0.1)
        ok = bool(self._bar) and bool(_api().user32.IsWindowVisible(self._bar)) and self._bar_rect[2] > 0
        self.show(BarView())
        return [] if ok else [PROBLEM_BAR]

    def _test_hook(self, stopped: threading.Event) -> list[str]:
        if not self.probe_hook() and not self.probe_hook():
            return [PROBLEM_HOOK]
        # An Esc that isn't Architect's own (no tag) must stop, and be swallowed.
        self._send([key_input(VK_ESCAPE, up=False, tag=0), key_input(VK_ESCAPE, up=True, tag=0)], guard=False)
        return [] if stopped.wait(0.3) else [PROBLEM_HOOK]

    def _make_typing_window(self) -> Any:
        api = _api()
        u = api.user32
        hinst = api.kernel32.GetModuleHandleW(None)
        self._register("ArchitectScreenTest", hinst, api.gdi32.CreateSolidBrush(0x00FFFFFF))
        w, h = u.GetSystemMetrics(SM_CXSCREEN), u.GetSystemMetrics(SM_CYSCREEN)
        ex = WS_EX_TOPMOST | WS_EX_TOOLWINDOW
        frame = u.CreateWindowExW(ex, "ArchitectScreenTest", "Architect check", WS_POPUP | WS_BORDER, w // 2 - 180,
                                  h // 2 - 40, 360, 80, None, None, hinst, None)
        if not frame:
            return None
        self._test_windows.append(frame)
        edit = u.CreateWindowExW(0, "EDIT", "", WS_CHILD | WS_VISIBLE | WS_BORDER | ES_AUTOHSCROLL, 10, 24, 340, 30,
                                 frame, None, hinst, None)
        u.ShowWindow(frame, SW_SHOWNOACTIVATE)
        u.UpdateWindow(frame)
        return edit

    def _make_colour_windows(self) -> tuple[Any, Any] | None:
        api = _api()
        u = api.user32
        hinst = api.kernel32.GetModuleHandleW(None)
        self._register("ArchitectScreenMagenta", hinst, api.gdi32.CreateSolidBrush(0x00FF00FF))
        self._register("ArchitectScreenCyan", hinst, api.gdi32.CreateSolidBrush(0x00FFFF00))
        w, h = u.GetSystemMetrics(SM_CXSCREEN), u.GetSystemMetrics(SM_CYSCREEN)
        ex = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        plain = u.CreateWindowExW(ex, "ArchitectScreenMagenta", "", WS_POPUP, w // 2 - 150, h // 2 - 150, 300, 300,
                                  None, None, hinst, None)
        hidden = u.CreateWindowExW(ex, "ArchitectScreenCyan", "", WS_POPUP, w // 2 - 50, h // 2 - 50, 100, 100, None,
                                   None, hinst, None)
        if not plain or not hidden:
            return None
        self._test_windows += [plain, hidden]
        u.SetWindowDisplayAffinity(hidden, WDA_EXCLUDEFROMCAPTURE)
        for hwnd in (plain, hidden):
            u.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
            u.UpdateWindow(hwnd)
        return plain, hidden

    def _destroy_test_windows(self) -> None:
        u = _api().user32
        for hwnd in self._test_windows:
            u.DestroyWindow(hwnd)
        self._test_windows = []


def preview_font(size: int, bold: bool = False) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    """The bar's font (Segoe UI on Windows; a close sans-serif elsewhere)."""
    return _font(size, bold)
