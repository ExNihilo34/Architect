"""Tests for architect.winscreen that need no desktop: the ctypes structures (fixed-width types, so
the 64-bit Windows layout holds on any 64-bit system), the input events, and the drawing of the
bar and the cross-hair. On Windows a few read-only calls check the prototypes for real."""

from __future__ import annotations

import ctypes
import math
import struct
import sys
import threading

import pytest
from PIL import Image

from architect import screen, winscreen
from architect.screen import BarView
from architect.winscreen import (
    INPUT,
    KBDLLHOOKSTRUCT,
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_MOVE,
    MOUSEEVENTF_RIGHTDOWN,
    MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_VIRTUALDESK,
    MOUSEEVENTF_WHEEL,
    ARCHITECT_TAG,
    absolute,
    button_inputs,
    key_inputs,
    move_input,
    render_bar,
    render_mark,
    unicode_inputs,
    wheel_inputs,
)

POINTER_64 = struct.calcsize("P") == 8

# ---------------------------------------------------------------------------
# Structures: sizes and offsets as Windows (x64) has them
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not POINTER_64, reason="the sizes are those of 64-bit Windows")
@pytest.mark.parametrize("name, size", [
    ("INPUT", 40), ("MOUSEINPUT", 32), ("KEYBDINPUT", 24), ("HARDWAREINPUT", 8), ("KBDLLHOOKSTRUCT", 24),
    ("MSG", 48), ("WNDCLASSEXW", 80), ("BITMAPINFOHEADER", 40), ("BITMAPINFO", 44), ("BLENDFUNCTION", 4),
    ("GUITHREADINFO", 72), ("MONITORINFO", 40), ("FLASHWINFO", 32), ("POINT", 8), ("RECT", 16), ("SIZE", 8),
    ("TOKEN_ELEVATION", 4),
])
def test_structure_sizes(name, size):
    assert ctypes.sizeof(getattr(winscreen, name)) == size


@pytest.mark.skipif(not POINTER_64, reason="the offsets are those of 64-bit Windows")
def test_structure_offsets():
    assert winscreen.INPUT.u.offset == 8  # the union after the DWORD type, 8-aligned
    assert winscreen.MOUSEINPUT.dwExtraInfo.offset == 24
    assert winscreen.KEYBDINPUT.dwExtraInfo.offset == 16
    assert winscreen.KBDLLHOOKSTRUCT.dwExtraInfo.offset == 16
    assert winscreen.MSG.pt.offset == 36 and winscreen.MSG.lPrivate.offset == 44
    assert winscreen.WNDCLASSEXW.lpfnWndProc.offset == 8 and winscreen.WNDCLASSEXW.hIconSm.offset == 72
    assert winscreen.GUITHREADINFO.hwndFocus.offset == 16 and winscreen.GUITHREADINFO.rcCaret.offset == 56


def test_the_fixed_width_types():
    for t, size in ((winscreen.WORD, 2), (winscreen.DWORD, 4), (winscreen.LONG, 4), (winscreen.UINT, 4),
                    (winscreen.BOOL, 4), (winscreen.ULONG_PTR, struct.calcsize("P")),
                    (winscreen.HWND, struct.calcsize("P"))):
        assert ctypes.sizeof(t) == size


def test_a_hook_struct_from_raw_bytes():
    raw = struct.pack("<IIII", 0x77, 0x42, 0x10, 1234) + struct.pack("<Q" if POINTER_64 else "<I", ARCHITECT_TAG)
    buf = ctypes.create_string_buffer(raw, ctypes.sizeof(KBDLLHOOKSTRUCT))
    k = KBDLLHOOKSTRUCT.from_buffer(buf)
    assert (k.vkCode, k.scanCode, k.flags, k.time, k.dwExtraInfo) == (0x77, 0x42, 0x10, 1234, ARCHITECT_TAG)
    assert k.flags & winscreen.LLKHF_INJECTED


# ---------------------------------------------------------------------------
# Input events
# ---------------------------------------------------------------------------


def units(events: list[INPUT]) -> list[tuple[int, int]]:
    return [(e.ki.wScan, e.ki.dwFlags) for e in events]


def test_unicode_inputs_one_down_and_up_per_utf16_unit():
    events = unicode_inputs("Hä")
    assert all(e.type == winscreen.INPUT_KEYBOARD and e.ki.wVk == 0 and e.ki.dwExtraInfo == ARCHITECT_TAG
               for e in events)
    assert units(events) == [(ord("H"), KEYEVENTF_UNICODE), (ord("H"), KEYEVENTF_UNICODE | KEYEVENTF_KEYUP),
                             (0xE4, KEYEVENTF_UNICODE), (0xE4, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)]


def test_unicode_inputs_send_a_surrogate_pair_for_an_emoji():
    events = unicode_inputs("\U0001F600")  # U+1F600 = D83D DE00
    assert [scan for scan, flags in units(events) if not flags & KEYEVENTF_KEYUP] == [0xD83D, 0xDE00]
    assert len(events) == 4
    assert unicode_inputs("") == []
    assert len(unicode_inputs("東京")) == 4


def test_key_inputs_modifiers_first_and_released_in_reverse():
    downs, ups = key_inputs([0x11, 0x10, 0x53], scan=lambda vk: vk + 0x100)
    assert [e.ki.wVk for e in downs] == [0x11, 0x10, 0x53]
    assert [e.ki.wVk for e in ups] == [0x53, 0x10, 0x11]
    assert all(not e.ki.dwFlags & KEYEVENTF_KEYUP for e in downs)
    assert all(e.ki.dwFlags & KEYEVENTF_KEYUP for e in ups)
    assert downs[0].ki.wScan == 0x11  # (the scan code is one byte: 0x111 & 0xFF)
    assert all(e.ki.dwExtraInfo == ARCHITECT_TAG for e in downs + ups)


@pytest.mark.parametrize("vk, extended", [
    (0x25, True), (0x26, True), (0x27, True), (0x28, True), (0x2E, True), (0x24, True), (0x23, True),
    (0x21, True), (0x22, True), (0x2D, True), (0x0D, False), (0x41, False), (0x11, False), (0x70, False),
])
def test_extended_keys(vk, extended):
    downs, ups = key_inputs([vk])
    assert bool(downs[0].ki.dwFlags & KEYEVENTF_EXTENDEDKEY) is extended
    assert bool(ups[0].ki.dwFlags & KEYEVENTF_EXTENDEDKEY) is extended


def test_an_untagged_key_for_the_stop_check():
    assert winscreen.key_input(0x1B, up=False, tag=0).ki.dwExtraInfo == 0


@pytest.mark.parametrize("px, origin, size, want", [
    (0, 0, 1920, 0), (1919, 0, 1920, 65535), (960, 0, 1920, 32785), (-1920, -1920, 3840, 0),
    (1919, -1920, 3840, 65535), (5000, 0, 1920, 65535), (-5, 0, 1920, 0), (0, 0, 1, 0),
])
def test_absolute(px, origin, size, want):
    assert absolute(px, origin, size) == want


def test_absolute_round_trips_every_pixel_of_a_screen():
    # Windows maps 0..65535 back to a pixel as value * (size - 1) / 65535, rounded: every pixel
    # must come back as itself.
    for size in (1366, 1920, 2560, 3840):
        for px in range(0, size, 7):
            value = absolute(px, 0, size)
            assert round(value * (size - 1) / 65535) == px


def test_move_input():
    e = move_input(960, 540, (0, 0, 1920, 1080))
    assert e.type == winscreen.INPUT_MOUSE
    assert e.mi.dwFlags == MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
    assert (e.mi.dx, e.mi.dy) == (absolute(960, 0, 1920), absolute(540, 0, 1080))
    assert e.mi.dwExtraInfo == ARCHITECT_TAG
    # A second monitor on the left: the virtual desktop starts at -1920.
    left = move_input(0, 0, (-1920, 0, 3840, 1080))
    assert left.mi.dx == absolute(0, -1920, 3840) > 32000


def test_button_inputs():
    (one,) = button_inputs("left", 1)
    assert [e.mi.dwFlags for e in one] == [MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP]
    assert len(button_inputs("left", 2)) == 2
    (right,) = button_inputs("right", 1)
    assert [e.mi.dwFlags for e in right] == [MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP]
    assert len(button_inputs("left", 9)) == 2 and len(button_inputs("left", 0)) == 1


def test_wheel_inputs():
    up = wheel_inputs(3)
    assert len(up) == 3 and all(e.mi.dwFlags == MOUSEEVENTF_WHEEL and e.mi.mouseData == 120 for e in up)
    down = wheel_inputs(-2)
    assert len(down) == 2 and all(ctypes.c_int32(e.mi.mouseData).value == -120 for e in down)
    assert len(wheel_inputs(50)) == 10 and wheel_inputs(0) == []


def test_an_input_array_is_contiguous():
    events = unicode_inputs("ab")
    array = (INPUT * len(events))(*events)
    assert ctypes.sizeof(array) == len(events) * ctypes.sizeof(INPUT)


# ---------------------------------------------------------------------------
# The bar and the cross-hair
# ---------------------------------------------------------------------------

PREVIEW = Image.new("RGB", (200, 80), (240, 240, 240))
VIEWS = {
    "deciding": BarView(phase="deciding", status=screen.STATUS_DECIDING, since=100.0, action=2, max_actions=15),
    "looking": BarView(phase="looking", status=screen.STATUS_LOOKING, action=0, max_actions=15),
    "asking": BarView(phase="asking", where="Notepad · Untitled - Notepad", what="Click here",
                      keys=screen.KEYS_ASK, preview=PREVIEW, mark=(960, 540), buttons=("allow", "skip", "stop"),
                      action=3, max_actions=15, question=1),
    "typing": BarView(phase="asking", where="Notepad · Untitled - Notepad", what="Type: " + "Dear Alex, " * 20,
                      keys=screen.KEYS_ASK, buttons=("allow", "skip", "stop"), question=2),
    "risky": BarView(phase="asking", where="Notepad · Untitled - Notepad", what="Press Enter",
                     more=("after typing: hello",), keys=screen.KEYS_ASK_RISKY, risky=True, hold=0.4,
                     buttons=("allow", "skip", "stop"), question=3),
    "paused": BarView(phase="paused", what=screen.PAUSE_WINDOWS, keys=screen.KEYS_PAUSED,
                      buttons=("continue", "stop"), action=4, max_actions=15, question=4),
}


@pytest.mark.parametrize("name", list(VIEWS))
@pytest.mark.parametrize("scale", [1.0, 1.5])
def test_render_bar(name, scale):
    view = VIEWS[name]
    image, buttons = render_bar(view, scale=scale, now=103.4)
    assert image.mode == "RGBA"
    assert image.width <= round(winscreen.BAR_MAX_WIDTH * scale)
    assert image.getpixel((0, 0))[3] < 128  # rounded corners: transparent outside
    assert image.getpixel((image.width // 2, image.height // 2))[3] == 255
    expected = set(view.buttons) if view.phase in ("asking", "paused") else {"stop"}
    assert set(buttons) == expected
    for left, top, right, bottom in buttons.values():
        assert 0 <= left < right <= image.width and 0 <= top < bottom <= image.height
    boxes = list(buttons.values())
    for i, a in enumerate(boxes):  # buttons never overlap
        for b in boxes[i + 1:]:
            assert a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1]


def test_the_risky_bar_uses_the_warning_colour():
    image, buttons = render_bar(VIEWS["risky"], now=0)
    left, top, right, bottom = buttons["allow"]
    pixel = image.getpixel(((left + right) // 2, top + 3))[:3]
    assert pixel == winscreen.WARNING
    plain, plain_buttons = render_bar(VIEWS["asking"], now=0)
    left, top, right, bottom = plain_buttons["allow"]
    assert plain.getpixel(((left + right) // 2, top + 3))[:3] == winscreen.ACCENT


def test_the_counter_counts_seconds():
    assert winscreen._counter(VIEWS["deciding"], 103.4) == " 3 s"
    assert winscreen._counter(VIEWS["deciding"], 100.5) == ""
    assert winscreen._counter(VIEWS["looking"], 200.0) == ""


def test_wrapping_and_cutting():
    font = screen._font(14)
    lines = winscreen._wrap("word " * 200, font, 300, 3)
    assert len(lines) == 3 and lines[-1].endswith("…")
    assert all(font.getlength(line) <= 300 for line in lines)
    assert winscreen._wrap("x" * 500, font, 200, 2)[0]
    assert winscreen._fit("short", font, 300) == "short"
    assert winscreen._fit("long " * 100, font, 100).endswith("…")


def test_render_mark():
    mark = render_mark(1.0)
    assert mark.size == (28, 28) and mark.mode == "RGBA"
    assert mark.getpixel((0, 0))[3] == 0
    assert render_mark(2.0).size == (56, 56)


def test_bgra_premultiplied_for_the_layered_window():
    img = Image.new("RGBA", (1, 1), (200, 100, 50, 128))
    b, g, r, a = img.tobytes("raw", "BGRa")
    assert a == 128 and (r, g, b) == (100, 50, 25)  # premultiplied by alpha


# ---------------------------------------------------------------------------
# WinScreen away from Windows, and for real on Windows
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="the Linux and macOS path")
def test_winscreen_elsewhere():
    ws = winscreen.WinScreen()
    assert ws.problem() == screen.WHY_NOT_WINDOWS
    assert ws.run_checks() == [screen.WHY_NOT_WINDOWS]
    assert ws.heartbeat_age() == math.inf
    assert ws.bar_rect() == (0, 0, 0, 0)
    ws.halt()
    ws.finish()  # nothing started: nothing to undo
    with pytest.raises(screen.ScreenError):
        winscreen._api()


def test_a_new_run_never_starts_a_second_bar_thread(monkeypatch):
    """The last run's bar thread didn't end in time: the next run waits for it, and is refused
    (rather than run two hooks and two bars on one set of state) if it still hasn't ended."""
    monkeypatch.setattr(winscreen, "_STOP_EXIT_SECONDS", 0.01)
    monkeypatch.setattr(winscreen, "UI_START_SECONDS", 0.05)
    ws = winscreen.WinScreen()
    release = threading.Event()
    stuck = threading.Thread(target=release.wait, daemon=True)
    stuck.start()
    ws._lingering = [stuck]
    started: list[str] = []
    monkeypatch.setattr(ws, "_ui_main", lambda: started.append("ui"))
    with pytest.raises(screen.ScreenError) as refused:
        ws.start(lambda why: None, lambda: None, lambda *a: None)
    assert str(refused.value) == winscreen.MSG_BAR_STILL_CLOSING and started == [] and ws._ui_thread is None
    release.set()
    stuck.join(1)
    with pytest.raises(screen.ScreenError):  # (the fake ui thread ends at once: "couldn't show")
        ws.start(lambda why: None, lambda: None, lambda *a: None)
    assert started == ["ui"] and ws._lingering == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_the_prototypes_bind_on_windows():
    api = winscreen._api()
    for lib, names in ((api.user32, ("SendInput", "SetWindowsHookExW", "CallNextHookEx", "UpdateLayeredWindow",
                                     "GetGUIThreadInfo", "CreateWindowExW", "GetMessageW")),
                       (api.kernel32, ("QueryFullProcessImageNameW", "OpenProcess")),
                       (api.advapi32, ("GetTokenInformation",)), (api.gdi32, ("CreateDIBSection",)),
                       (api.dwmapi, ("DwmGetWindowAttribute",))):
        for name in names:
            fn = getattr(lib, name)
            assert fn.argtypes is not None and fn.restype is not None, name


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_read_only_calls_on_windows():
    ws = winscreen.WinScreen()
    scaling, width, height = ws.display()
    assert scaling >= 100 and width > 0 and height > 0
    assert isinstance(ws.desktop_ok(), bool)
    assert isinstance(ws.windows(), list)
    x, y = ws.cursor()
    assert isinstance(x, int) and isinstance(y, int)
    fg = ws.foreground()
    assert isinstance(fg, screen.WindowInfo)
    assert ws.own_names()


def test_a_narrow_screen_keeps_the_bar_inside_and_drops_the_picture():
    image, buttons = render_bar(VIEWS["asking"], max_width=366, now=0)
    assert image.width <= 366 and set(buttons) == {"allow", "skip", "stop"}
    wide, _ = render_bar(VIEWS["asking"], now=0)
    assert wide.width > 366
    status, _ = render_bar(VIEWS["deciding"], max_width=300, now=103.4)
    assert status.width <= 300


def test_a_typed_text_of_200_characters_is_shown_whole():
    font = screen._font(15, True)
    view = BarView(phase="asking", where="Notepad · Untitled - Notepad", what="Type: " + "Dear Alex, " * 18 + "ab",
                   keys=screen.KEYS_ASK, buttons=("allow", "skip", "stop"), question=1)
    lines = winscreen._wrap(view.what, font, 500, 8)
    assert not lines[-1].endswith("…")
    image, _ = render_bar(view, now=0)
    assert image.height > 120
