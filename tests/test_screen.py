"""Tests for architect.screen: what the model sends, the rules of design 6.4, the questions on the
bar, the run (with tests/fakes_screen.py's FakeScreen instead of a desktop), the gate, the
pointing test and the screenshots on disk. Nothing here touches a real screen."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
import time
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from architect import screen
from architect.schema import UserError
from architect.screen import (
    Action,
    Answering,
    BarView,
    RunState,
    Verdict,
    WindowInfo,
    classify,
    decide,
    is_risky,
    key_problem,
    looks_like_command,
    normalize_call,
    parse_keys,
    read_shortcut,
    recheck,
    to_screen,
    typed_problem,
)
from architect.tools import RunPlan, ToolResult
from architect.tools.loop import run_loop
from tests.fakes_screen import (
    DESKTOP,
    GATE_OK,
    MODEL_KEY,
    NOTEPAD,
    FakeClock,
    FakeScreen,
    armed_chat,
    controller,
)
from tests.fakes_tools import ScriptedCompleter, call, said, tool_context

ROOT = Path(__file__).resolve().parents[1]
SHORTCUTS = ROOT / "tests" / "fixtures" / "shortcuts"
G = screen.MSG_GRID_RANGE

# ---------------------------------------------------------------------------
# normalize_call: what small models really send
# ---------------------------------------------------------------------------

A = Action


@pytest.mark.parametrize("args, want", [
    # The plain forms.
    ({"action": "screenshot"}, A("screenshot")),
    ({"action": "left_click", "x": 500, "y": 300}, A("left_click", x=500, y=300)),
    ({"action": "double_click", "x": 0, "y": 0}, A("double_click", x=0, y=0)),
    ({"action": "right_click", "x": 1000, "y": 1000}, A("right_click", x=1000, y=1000)),
    ({"action": "type", "text": "hello"}, A("type", text="hello")),
    ({"action": "key", "text": "enter"}, A("key", keys=(0x0D,), label="Enter")),
    ({"action": "scroll", "x": 10, "y": 20, "direction": "down"}, A("scroll", x=10, y=20, notches=-3)),
    ({"action": "scroll", "x": 10, "y": 20, "direction": "up", "amount": 5}, A("scroll", x=10, y=20, notches=5)),
    ({"action": "wait"}, A("wait", seconds=2.0)),
    ({"action": "wait", "amount": 4}, A("wait", seconds=4.0)),
    ({"action": "open_app", "text": "Notepad"}, A("open_app", text="Notepad")),
    # Action names and their spellings.
    ({"action": "click", "x": 1, "y": 2}, A("left_click", x=1, y=2)),
    ({"action": "Left_Click", "x": 1, "y": 2}, A("left_click", x=1, y=2)),
    ({"action": "left-click", "x": 1, "y": 2}, A("left_click", x=1, y=2)),
    ({"action": "left click", "x": 1, "y": 2}, A("left_click", x=1, y=2)),
    ({"action": "tap", "x": 1, "y": 2}, A("left_click", x=1, y=2)),
    ({"action": "doubleclick", "x": 1, "y": 2}, A("double_click", x=1, y=2)),
    ({"action": "left_double", "x": 1, "y": 2}, A("double_click", x=1, y=2)),
    ({"action": "right_single", "x": 1, "y": 2}, A("right_click", x=1, y=2)),
    ({"command": "click", "x": 1, "y": 2}, A("left_click", x=1, y=2)),
    ({"name": "screenshot"}, A("screenshot")),
    ({"action": "observe"}, A("screenshot")),
    ({"action": "hotkey", "keys": "ctrl+s"}, A("key", keys=(0x11, 0x53), label="Ctrl+S")),
    ({"action": "press", "key": "Return"}, A("key", keys=(0x0D,), label="Enter")),
    ({"action": "input", "text": "hi"}, A("type", text="hi")),
    ({"action": "write", "content": "hi"}, A("type", text="hi")),
    ({"action": "launch", "app": "Paint"}, A("open_app", text="Paint")),
    ({"action": "open", "name": "Paint"}, A("open_app", text="Paint")),
    ({"action": "open_app", "text": "  Microsoft   Edge "}, A("open_app", text="Microsoft Edge")),
    ({"action": "sleep", "seconds": 3}, A("wait", seconds=3.0)),
    # Positions as models write them.
    ({"action": "left_click", "coordinate": [100, 200]}, A("left_click", x=100, y=200)),
    ({"action": "left_click", "coordinate": "[100, 200]"}, A("left_click", x=100, y=200)),
    ({"action": "left_click", "coordinate": "(100,200)"}, A("left_click", x=100, y=200)),
    ({"action": "left_click", "point": "100 200"}, A("left_click", x=100, y=200)),
    ({"action": "left_click", "position": {"x": 7, "y": 8}}, A("left_click", x=7, y=8)),
    ({"action": "left_click", "start_box": "[100, 200, 300, 400]"}, A("left_click", x=200, y=300)),
    ({"action": "left_click", "bbox": [0, 0, 10, 20]}, A("left_click", x=5, y=10)),
    ({"action": "left_click", "x": "250", "y": " 750 "}, A("left_click", x=250, y=750)),
    ({"action": "left_click", "x": 250.4, "y": 749.6}, A("left_click", x=250, y=750)),
    ({"action": "left_click", "x": [300, 400]}, A("left_click", x=300, y=400)),
    ({"action": "left_click", "x": 0.25, "y": 0.5}, A("left_click", x=250, y=500)),  # fractions
    ({"action": "left_click", "x": 1, "y": 1}, A("left_click", x=1, y=1)),  # whole numbers are not fractions
    # Out of range and missing positions.
    ({"action": "left_click", "x": 1001, "y": 5}, G),
    ({"action": "left_click", "x": 5, "y": -1}, G),
    ({"action": "left_click", "x": 1920, "y": 1080}, G),
    ({"action": "left_click"}, screen.MSG_NEEDS_XY.format(action="left_click")),
    ({"action": "left_click", "x": 5}, screen.MSG_NEEDS_XY.format(action="left_click")),
    ({"action": "left_click", "x": True, "y": 5}, screen.MSG_NEEDS_XY.format(action="left_click")),
    ({"action": "left_click", "x": "five", "y": 5}, screen.MSG_NEEDS_XY.format(action="left_click")),
    ({"action": "left_click", "x": float("nan"), "y": 5}, screen.MSG_NEEDS_XY.format(action="left_click")),
    ({"action": "left_click", "coordinate": "somewhere"}, screen.MSG_NEEDS_XY.format(action="left_click")),
    ({"action": "left_click", "coordinate": [1, 2, 3]}, screen.MSG_NEEDS_XY.format(action="left_click")),
    ({"action": "scroll", "x": 5}, screen.MSG_NEEDS_XY.format(action="scroll")),
    # Scrolling.
    ({"action": "scroll_up", "x": 1, "y": 2}, A("scroll", x=1, y=2, notches=3)),
    ({"action": "scroll_down", "x": 1, "y": 2, "amount": 50}, A("scroll", x=1, y=2, notches=-10)),
    ({"action": "scroll", "x": 1, "y": 2, "direction": "UP", "amount": 0}, A("scroll", x=1, y=2, notches=1)),
    ({"action": "scroll", "x": 1, "y": 2, "scroll_y": -300}, A("scroll", x=1, y=2, notches=-3)),
    ({"action": "scroll", "x": 1, "y": 2, "delta": 40}, A("scroll", x=1, y=2, notches=1)),
    ({"action": "scroll", "x": 1, "y": 2}, screen.MSG_SCROLL_DIRECTION),
    ({"action": "scroll", "x": 1, "y": 2, "direction": "left"}, screen.MSG_SCROLL_DIRECTION),
    # Waiting.
    ({"action": "wait", "amount": 60}, A("wait", seconds=10.0)),
    ({"action": "wait", "amount": 0}, A("wait", seconds=0.5)),
    ({"action": "wait", "amount": "soon"}, A("wait", seconds=2.0)),
    # Typing.
    ({"action": "type", "text": "x" * 200}, A("type", text="x" * 200)),
    ({"action": "type", "text": "x" * 201}, screen.MSG_TYPE_LONG),
    ({"action": "type", "text": "line\nbreak"}, screen.MSG_TYPE_CHARS),
    ({"action": "type", "text": "tab\there"}, screen.MSG_TYPE_CHARS),
    ({"action": "type", "text": "bell\x07"}, screen.MSG_TYPE_CHARS),
    ({"action": "type", "text": "zero\u200bwidth"}, screen.MSG_TYPE_CHARS),
    ({"action": "type", "text": ""}, screen.MSG_TYPE_NEEDS),
    ({"action": "type", "text": 42}, screen.MSG_TYPE_NEEDS),
    ({"action": "type"}, screen.MSG_TYPE_NEEDS),
    ({"action": "type", "text": "Grüße, 東京 😀"}, A("type", text="Grüße, 東京 😀")),
    # Keys.
    ({"action": "key"}, screen.MSG_KEY_NEEDS),
    ({"action": "key", "text": "ctrl+a+b"}, screen.MSG_KEY_ONE),
    ({"action": "key", "text": "hyper"}, screen.MSG_KEY_UNKNOWN.format(key="hyper")),
    ({"action": "key", "text": ["ctrl", "shift", "t"]}, A("key", keys=(0x11, 0x10, 0x54), label="Ctrl+Shift+T")),
    # open_app.
    ({"action": "open_app"}, screen.MSG_OPEN_NEEDS),
    ({"action": "open_app", "text": "   "}, screen.MSG_OPEN_NEEDS),
    # Not a call at all.
    ({"action": "drag", "x": 1, "y": 2}, screen.MSG_ACTION),
    ({"action": 5}, screen.MSG_ACTION),
    ({}, screen.MSG_ACTION),
    ("left_click", screen.MSG_ACTION),
    (None, screen.MSG_ACTION),
])
def test_normalize_call(args, want):
    assert normalize_call(args) == want


@pytest.mark.parametrize("args, want", [
    ({"action": "left_click", "x": 1279, "y": 719}, A("left_click", x=1279, y=719)),
    ({"action": "left_click", "x": 0, "y": 0}, A("left_click", x=0, y=0)),
    ({"action": "left_click", "x": 640.4, "y": 360}, A("left_click", x=640, y=360)),
    ({"action": "left_click", "x": 0.5, "y": 0.5}, A("left_click", x=640, y=360)),  # fractions of the picture
    ({"action": "left_click", "x": 1280, "y": 10}, screen.MSG_PIXEL_RANGE.format(w=1279, h=719)),
    ({"action": "left_click", "x": 10, "y": 720}, screen.MSG_PIXEL_RANGE.format(w=1279, h=719)),
    ({"action": "left_click", "x": -1, "y": 10}, screen.MSG_PIXEL_RANGE.format(w=1279, h=719)),
    ({"action": "scroll", "x": 1000, "y": 700, "direction": "down"}, A("scroll", x=1000, y=700, notches=-3)),
])
def test_normalize_call_in_pixels(args, want):
    assert normalize_call(args, coords="pixels", shot=(1280, 720)) == want


def test_the_same_action_has_the_same_key():
    assert A("left_click", x=1, y=2).same() == normalize_call({"action": "click", "coordinate": [1, 2]}).same()
    assert A("left_click", x=1, y=2).same() != A("left_click", x=1, y=3).same()
    assert A("type", text="a").same() != A("type", text="b").same()


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size, want", [
    ((1920, 1080), (1280, 720)), ((2560, 1440), (1280, 720)), ((3840, 2160), (1280, 720)),
    ((1280, 800), (1280, 800)), ((1024, 768), (1024, 768)), ((1080, 1920), (720, 1280)),
    ((3440, 1440), (1280, 536)), ((0, 0), (1, 1)),
])
def test_scale_size(size, want):
    assert screen.scale_size(*size) == want


MAIN = (0, 0, 1920, 1080)


@pytest.mark.parametrize("x, y, rect, want", [
    (0, 0, MAIN, (0, 0)),
    (1000, 1000, MAIN, (1919, 1079)),  # the bottom-right corner, never outside the screen
    (1000, 0, MAIN, (1919, 0)),
    (0, 1000, MAIN, (0, 1079)),
    (500, 500, MAIN, (960, 540)),
    (999, 999, MAIN, (1918, 1078)),
    (500, 500, (-1920, 0, 0, 1080), (-960, 540)),  # a screen with a negative origin
    (1001, 0, MAIN, None),
    (0, -1, MAIN, None),
    (5, 5, (0, 0, 0, 0), None),
])
def test_to_screen_on_the_grid(x, y, rect, want):
    assert to_screen(x, y, rect) == want


@pytest.mark.parametrize("x, y, want", [
    ((0, 0, (0, 0))), ((1279, 719, (1918, 1078))), ((640, 360, (960, 540))), ((1280, 0, None)), ((0, 720, None)),
])
def test_to_screen_in_pixels(x, y, want):
    assert to_screen(x, y, MAIN, coords="pixels", shot=(1280, 720)) == want


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text, label", [
    ("enter", "Enter"), ("Return", "Enter"), ("ENTER", "Enter"), ("tab", "Tab"), ("esc", "Esc"), ("Escape", "Esc"),
    ("backspace", "Backspace"), ("delete", "Delete"), ("del", "Delete"), ("space", "Space"),
    ("Page_Down", "Page Down"), ("PgDn", "Page Down"), ("page up", "Page Up"), ("pageup", "Page Up"),
    ("ArrowLeft", "Left"), ("left arrow", "Left"), ("Down", "Down"), ("home", "Home"), ("end", "End"),
    ("f5", "F5"), ("F11", "F11"), ("ctrl+s", "Ctrl+S"), ("Ctrl-S", "Ctrl+S"), ("control + a", "Ctrl+A"),
    ("shift+ctrl+z", "Ctrl+Shift+Z"), ("alt+f4", "Alt+F4"), ("Ctrl+Enter", "Ctrl+Enter"), ("a", "A"), ("7", "7"),
    ("win+r", "Win+R"), ("cmd", "Win"), ("ctrl+alt+del", "Ctrl+Alt+Delete"),
])
def test_parse_keys(text, label):
    keys = parse_keys(text)
    assert isinstance(keys, list)
    assert screen.key_label(keys) == label


def test_parse_keys_problems():
    assert parse_keys("") == screen.MSG_KEY_NEEDS
    assert parse_keys(None) == screen.MSG_KEY_NEEDS
    assert parse_keys("ctrl+a+b") == screen.MSG_KEY_ONE
    assert parse_keys("+") == screen.MSG_KEY_UNKNOWN.format(key="+")
    assert parse_keys("capslock") == screen.MSG_KEY_UNKNOWN.format(key="capslock")
    assert parse_keys("a+b+c+d+e+f") == screen.MSG_KEY_UNKNOWN.format(key="a+b+c+d+e+f")
    assert parse_keys("ctrl") == [0x11]  # a modifier alone parses; it does nothing harmful


@pytest.mark.parametrize("text", [
    "win", "win+r", "win+d", "super+l", "ctrl+alt+delete", "ctrl+shift+esc", "ctrl+esc", "alt+tab", "alt+shift+tab",
    "alt+esc", "alt+space", "f12", "ctrl+shift+i", "ctrl+shift+j", "ctrl+shift+c", "ctrl+u", "ctrl+v",
    "ctrl+shift+v", "shift+insert",
])
def test_refused_keys(text):
    keys = parse_keys(text)
    assert isinstance(keys, list)
    kind, sentence = key_problem(keys)
    assert kind == "refuse"
    assert sentence == screen.RULE_KEYS.format(keys=screen.key_label(keys))


def test_alt_f4_is_refused_only_on_the_desktop():
    keys = parse_keys("alt+f4")
    assert key_problem(keys) == ("", "")
    assert key_problem(keys, on_desktop=True)[0] == "refuse"


@pytest.mark.parametrize("text", ["f13", "f24", "insert"])
def test_keys_architect_cannot_press(text):
    kind, sentence = key_problem(parse_keys(text))
    assert kind == "error" and sentence.startswith("Architect can't press")


@pytest.mark.parametrize("text", ["enter", "ctrl+s", "ctrl+c", "ctrl+a", "ctrl+z", "alt+f", "shift+tab", "f5", "f11"])
def test_allowed_keys(text):
    assert key_problem(parse_keys(text)) == ("", "")


# ---------------------------------------------------------------------------
# Whose window: the lists of 6.4, one row per entry
# ---------------------------------------------------------------------------


def win(exe: str = "notepad", *, title: str = "Untitled - Notepad", cls: str = "Notepad", hwnd: int = 101,
        rect: tuple = (320, 160, 1600, 900), **fields: Any) -> WindowInfo:
    return WindowInfo(hwnd=hwnd, title=title, exe=exe, cls=cls, rect=rect, **fields)


@pytest.mark.parametrize("exe", sorted(screen.BLOCKED))
def test_every_blocked_program_is_refused(exe):
    target = win(exe, title="A window")
    assert classify(target) == ("own" if exe in ("architect", "llama-server") else "blocked")
    verdict = decide(A("left_click", x=500, y=500), target, target, looked())
    assert verdict.kind == "refuse"
    assert verdict.rule == ("8" if exe in ("architect", "llama-server") else "10")
    assert screen._masked(target, ())


@pytest.mark.parametrize("group, names", sorted(screen.BLOCKED_PROGRAMS.items()))
def test_the_blocked_groups_are_the_designs(group, names):
    assert names and all(name == name.lower() for name in names)


@pytest.mark.parametrize("cls", sorted(screen.BLOCKED_CLASSES))
def test_a_console_window_class_is_blocked_whatever_the_program_is_called(cls):
    target = win("renamed-terminal", cls=cls, title="Some title")
    assert classify(target) == "blocked"
    assert decide(A("type", text="dir"), target, target, looked()).text == \
        screen.RULE_BLOCKED.format(name="a terminal")


@pytest.mark.parametrize("exe", ["mysetup", "setup64", "installer", "msinstall", "uninst000", "app-uninstall"])
def test_installers_are_blocked_by_a_part_of_their_name(exe):
    assert classify(win(exe)) == "blocked"


def test_the_run_dialog_is_blocked_by_its_class_not_its_title():
    run = win("explorer", cls="#32770", title="Ausführen")
    assert classify(run) == "blocked"
    assert screen.program_name(run) == "the Run dialog"
    assert classify(win("notepad", cls="#32770", title="Save As")) == "ok"  # another program's dialog
    assert classify(win("explorer", cls="CabinetWClass", title="Documents")) == "ok"


def test_programs_are_matched_exactly_by_their_lower_case_name():
    assert classify(win("cmd")) == "blocked"
    assert classify(win("cmdlet-helper")) == "ok"  # not "cmd"
    assert classify(win("notcmd")) == "ok"
    # The backend gives the base name in lower case; winscreen._base_name does that.
    from architect.winscreen import _base_name

    assert _base_name(r"C:\Windows\System32\CMD.EXE") == "cmd"
    assert _base_name("C:/Program Files/KeePass/KeePass.exe") == "keepass"
    assert _base_name(r"C:\x\notepad++.exe") == "notepad++"


@pytest.mark.parametrize("exe", sorted(screen.SENSITIVE))
def test_every_sensitive_program_makes_the_question_risky(exe):
    target = win(exe, title="Inbox")
    assert classify(target) == "sensitive"
    verdict = decide(A("left_click", x=500, y=500), target, target, looked())
    assert verdict == Verdict("ask", "", "17", risky=True)


@pytest.mark.parametrize("browser", sorted(screen.BROWSERS))
@pytest.mark.parametrize("word", screen.SENSITIVE_TITLE_WORDS)
def test_a_browser_with_a_sensitive_title_is_risky(browser, word):
    target = win(browser, title=f"My {word.title()} page - Example")
    assert classify(target) == "sensitive"
    assert is_risky(A("left_click", x=1, y=1), target)


@pytest.mark.parametrize("browser", sorted(screen.BROWSERS))
def test_a_browser_with_an_ordinary_title_is_not_risky(browser):
    target = win(browser, title="Recipes for apple pie - Example")
    assert classify(target) == "ok"
    assert not is_risky(A("left_click", x=1, y=1), target)


def test_store_apps_resolved_and_not_resolved():
    # The backend resolves applicationframehost to the app inside; when that fails, the window
    # is "cannot be inspected" (inspected=False) or still names the host.
    settings = win("systemsettings", title="Settings", cls="ApplicationFrameWindow")
    assert classify(settings) == "sensitive"
    assert classify(win("securityhealthhost", cls="ApplicationFrameWindow")) == "blocked"
    calc = win("calculatorapp", title="Calculator", cls="ApplicationFrameWindow")
    assert classify(calc) == "ok"
    unresolved = win("applicationframehost", title="Settings", cls="ApplicationFrameWindow")
    assert classify(unresolved) == "unknown"
    assert classify(win("", inspected=False)) == "unknown"
    assert classify(win("notepad", inspected=False)) == "unknown"
    assert classify(win("cmd", inspected=False)) == "blocked"  # its name is known: blocked says more


@pytest.mark.parametrize("title", [
    "Architect", "Chat about cats \u2013 Architect", "Chat about cats \u2013 Architect - Microsoft\u200bEdge",
    "Architect - Microsoft Edge", "127.0.0.1:8686/#/settings", "localhost:8687 - Google Chrome",
    "DevTools - localhost:8686/", "http://[::1]:9123/ - Firefox",
])
def test_every_architect_title_form_is_its_own_window(title):
    target = win("msedge", title=title)
    assert classify(target, ports=(9123,)) == "own"
    verdict = decide(A("left_click", x=5, y=5), target, target, looked(ports=(9123,)))
    assert verdict == Verdict("refuse", screen.RULE_OWN, "8")
    assert screen._masked(target, (9123,))


def test_the_title_format_of_app_js_is_the_rules():
    """app.js sets the page title; a chat title with the separator is Architect's own window."""
    source = (ROOT / "architect" / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    line = next(line for line in source.splitlines() if "document.title" in line and "Architect" in line)
    assert "`${title}" + screen.winsys.OWN_TITLE_SEPARATOR + screen.winsys.OWN_TITLE + "`" in line
    assert f"'{screen.winsys.OWN_TITLE}'" in line
    assert classify(win("msedge", title="Plans" + screen.winsys.OWN_TITLE_SEPARATOR + "Architect")) == "own"


def test_architects_own_process_is_its_own_window_whatever_the_title():
    assert classify(win("python", own=True, title="Untitled")) == "own"
    assert classify(win("llama-server", title="")) == "own"


def test_elevated_windows():
    admin = win("notepad", elevated=True)
    assert classify(admin) == "elevated"
    assert decide(A("left_click", x=5, y=5), admin, win(), looked()) == Verdict("refuse", screen.RULE_ELEVATED, "9")


def test_the_desktop_is_never_masked():
    assert not screen._masked(DESKTOP, ())
    assert screen._masked(win("keepass"), ())
    assert not screen._masked(win("notepad"), ())


# ---------------------------------------------------------------------------
# decide: one row per rule of 6.4
# ---------------------------------------------------------------------------


def looked(**fields: Any) -> RunState:
    fields.setdefault("looked", True)
    fields.setdefault("shot_foreground", 101)
    fields.setdefault("apps", {"Notepad": r"C:\Windows\System32\notepad.exe", "Paint": r"C:\Windows\mspaint.exe",
                               "Command Prompt": r"C:\Windows\System32\cmd.exe",
                               "Example Setup": r"C:\Downloads\example-setup.exe"})
    return RunState(**fields)


CLICK = A("left_click", x=500, y=500)
TYPE = A("type", text="hello")
ENTER = A("key", keys=(0x0D,), label="Enter")
NP = win()


def test_rule_1_a_stop_ends_the_run():
    assert decide(CLICK, NP, NP, looked(stop=True)) == Verdict("end", screen.STOP_REASONS["chat"], "1")


def test_rule_2_limits_are_the_loops():
    # The action and round limits and the context guard live in architect.tools.loop: see
    # test_fifteen_actions_through_the_tool_loop below and tests/test_toolloop.py.
    assert screen.computer_spec().name == "computer"


@pytest.mark.parametrize("state, foreground", [
    (looked(desktop_ok=False), NP), (looked(), win(elevated=True)),
])
def test_rule_3_windows_needs_the_person(state, foreground):
    assert decide(CLICK, NP, foreground, state) == Verdict("pause", screen.PAUSE_WINDOWS, "3")


def test_rule_4_the_person_is_using_the_pc():
    assert decide(TYPE, NP, NP, looked(user_active=True)) == Verdict("pause", screen.PAUSE_USER, "4")


def test_rule_5_broken_stop_machinery_ends_the_run():
    assert decide(CLICK, NP, NP, looked(healthy=False)) == Verdict("end", screen.STOP_REASONS["health"], "5")


def test_rule_6_a_malformed_call_is_one_sentence():
    assert normalize_call({"action": "left_click"}) == "left_click needs x and y."


def test_rule_7_first_look():
    assert decide(CLICK, NP, NP, RunState()) == Verdict("look", screen.FIRST_LOOK, "7")
    assert decide(A("screenshot"), NP, NP, RunState()).kind == "run"


def test_rule_8_own_window():
    own = win("msedge", title="Architect")
    assert decide(CLICK, own, NP, looked()) == Verdict("refuse", screen.RULE_OWN, "8")
    # Typing and keys go to the active window.
    assert decide(TYPE, NP, own, looked(shot_foreground=101)).rule == "8"
    assert decide(ENTER, NP, own, looked()).rule == "8"


def test_rule_9_cannot_be_inspected():
    unknown = win("", inspected=False)
    assert decide(CLICK, unknown, NP, looked()) == Verdict("refuse", screen.RULE_UNKNOWN, "9")


def test_rule_10_blocked():
    keepass = win("keepass", title="Database.kdbx - KeePass")
    assert decide(CLICK, keepass, NP, looked()) == Verdict("refuse", "Architect doesn't control this app (KeePass).", "10")


def test_rule_11_refused_keys():
    keys = parse_keys("win+r")
    verdict = decide(A("key", keys=tuple(keys), label="Win+R"), NP, NP, looked())
    assert verdict == Verdict("refuse", "Architect doesn't press Win+R.", "11")
    f13 = A("key", keys=(0x7C,), label="F13")
    assert decide(f13, NP, NP, looked()).kind == "error"
    alt_f4 = A("key", keys=(0x12, 0x73), label="Alt+F4")
    assert decide(alt_f4, DESKTOP, DESKTOP, looked(shot_foreground=1)).rule == "11"
    assert decide(alt_f4, NP, NP, looked()) == Verdict("ask", "", "17", risky=True)


def test_rule_12_password_field_pauses():
    assert decide(TYPE, NP, NP, looked(password=True)) == Verdict("pause", screen.PAUSE_PASSWORD, "12")


def test_rule_13_typed_text():
    assert decide(A("type", text="localhost:8686"), NP, NP, looked()) == Verdict("refuse", screen.RULE_TYPED, "13")
    # Typed in two halves since the active window changed.
    assert decide(A("type", text="host:8686"), NP, NP, looked(typed="local")).rule == "13"
    assert decide(A("type", text="Dear Alex"), NP, NP, looked(typed="Hello. ")).kind == "ask"


def test_rule_14_focus_changed_or_off_screen():
    assert decide(TYPE, NP, NP, looked(shot_foreground=999)) == Verdict("look", screen.FOCUS_CHANGED, "14")
    off = win(rect=(1800, 0, 3000, 1000))  # mostly on a second monitor
    assert decide(ENTER, off, off, looked()) == Verdict("look", screen.OFF_SCREEN, "14")
    # A click is not affected: it acts where it points.
    assert decide(CLICK, NP, NP, looked(shot_foreground=999)).kind == "ask"


def test_rule_15_open_app():
    verdict = decide(A("open_app", text="Notpad"), NP, NP, looked())
    assert verdict.kind == "error" and verdict.rule == "15"
    assert verdict.text.startswith("There is no program called Notpad that Architect can open. These can be opened: ")
    assert "Notepad" in verdict.text
    assert decide(A("open_app", text="command prompt"), NP, NP, looked()) == \
        Verdict("refuse", "Architect doesn't control this app (Command Prompt).", "15")
    assert decide(A("open_app", text="Example Setup"), NP, NP, looked()).kind == "refuse"
    assert decide(A("open_app", text="notepad"), NP, NP, looked()) == Verdict("ask", "", "17")
    assert decide(A("open_app", text="pa"), NP, NP, looked()).kind == "ask"  # the one name it starts
    assert decide(A("open_app", text="Paint"), NP, NP, looked(apps={})).text == \
        "There is no program called Paint that Architect can open."


def test_rule_16_going_in_circles():
    assert decide(CLICK, NP, NP, looked(same=1)).kind == "ask"
    assert decide(CLICK, NP, NP, looked(same=2)) == Verdict("end", screen.STOP_REASONS["circles"], "16")
    assert decide(A("open_app", text="Paint"), NP, NP, looked(same=2)).kind == "end"


@pytest.mark.parametrize("action, target, risky", [
    (CLICK, NP, False),
    (ENTER, NP, True),
    (A("key", keys=(0x2E,), label="Delete"), NP, True),
    (A("key", keys=(0x10, 0x2E), label="Shift+Delete"), NP, True),
    (A("key", keys=(0x11, 0x0D), label="Ctrl+Enter"), NP, True),
    (A("key", keys=(0x11, 0x57), label="Ctrl+W"), NP, True),
    (A("key", keys=(0x12, 0x73), label="Alt+F4"), NP, True),
    (A("key", keys=(0x11, 0x53), label="Ctrl+S"), NP, False),
    (A("type", text=r"C:\Windows\notepad"), NP, True),
    (A("type", text="run.bat"), NP, True),
    (A("type", text="powershell -c"), NP, True),
    (A("type", text="hello there"), NP, False),
    (A("double_click", x=1, y=1), win("explorer", cls="CabinetWClass"), True),
    (A("right_click", x=1, y=1), win("chrome", title="News"), True),
    (A("double_click", x=1, y=1), win("notepad", cls="#32770"), True),
    (A("double_click", x=1, y=1), NP, False),
    (A("left_click", x=1, y=1), win("explorer", cls="CabinetWClass"), False),
    (CLICK, win("outlook", title="Inbox"), True),
])
def test_rule_17_ask_and_risky(action, target, risky):
    verdict = decide(action, target, target, looked(shot_foreground=target.hwnd))
    assert verdict == Verdict("ask", "", "17", risky=risky)


def test_rule_18_recheck():
    other = win(hwnd=202)
    assert recheck((NP, NP), (NP, NP)) == ""
    assert recheck((NP, NP), (other, NP)) == screen.SCREEN_CHANGED
    assert recheck((NP, NP), (NP, other)) == screen.SCREEN_CHANGED
    # The same window, but showing something else (a browser tab, another program in it): changed.
    for changed in (NP._replace(title="Online banking - Edge"), NP._replace(exe="other"),
                    NP._replace(cls="Other"), NP._replace(elevated=True)):
        assert recheck((NP, NP), (changed, NP)) == screen.SCREEN_CHANGED
        assert recheck((NP, NP), (NP, changed)) == screen.SCREEN_CHANGED
    # An unread counter or an unsaved-changes mark in the title is not a change.
    for same_title in (f"(3) {NP.title}", f"*{NP.title}", f"{NP.title} ●", f"● {NP.title}"):
        assert recheck((NP, NP), (NP._replace(title=same_title), NP)) == ""
    img = Image.new("RGB", (400, 300), (200, 200, 200))
    same = screen.patch(img, 200, 150)
    changed_img = img.copy()
    changed_img.paste((10, 10, 10), (170, 120, 230, 180))
    assert recheck((NP, NP), (NP, NP), same, screen.patch(img, 200, 150)) == ""
    assert recheck((NP, NP), (NP, NP), same, screen.patch(changed_img, 200, 150)) == screen.SCREEN_CHANGED
    # A small change far from the target does not count.
    far = img.copy()
    far.paste((10, 10, 10), (0, 0, 20, 20))
    assert recheck((NP, NP), (NP, NP), same, screen.patch(far, 200, 150)) == ""


@pytest.mark.parametrize("action", [A("screenshot"), A("wait", seconds=2.0)])
def test_rule_19_looking_and_waiting_need_no_question(action):
    assert decide(action, NP, NP, looked()) == Verdict("run", "", "19")


# ---------------------------------------------------------------------------
# Typing
# ---------------------------------------------------------------------------

NAMES = ("my-pc", "my-pc.tail1234.ts.net", "100.101.102.103")


@pytest.mark.parametrize("text", [
    "javascript:alert(1)", "JavaScript:void(0)", "java script:x", "data:text/html,x", "file:///C:/", "view-source:x",
    "chrome://settings", "edge://flags", "about:blank", "localhost", "LOCALHOST:8686", "http://127.0.0.1:8686",
    "127.1", "http://[::1]:8686", "0.0.0.0:8686", "http://2130706433/", "0x7f.1", "http://my-pc:8686",
    "MY-PC", "my-pc.tail1234.ts.net", "100.101.102.103", "http://100.101.102.103:8686/", "local host",
    "go to https://example.com then localhost",
    # The spellings a browser also reads as this PC (octal, one number, %-escapes, full-width
    # digits, other dots, IPv6 forms):
    "0177.0.0.1:8686", "http://0177.1/", "017700000001:8686", "http://0x7F000001/", "127%2e0.0.1:8686",
    "127%252e0.0.1", "１２７.０.０.１:8686", "127。0。0。1:8686", "http://[::ffff:7f00:1]:8686",
    "http://[::ffff:127.0.0.1]/", "[0:0:0:0:0:0:0:1]:8686", "http://[::]:8686", "http://0x7f.0x0.0x0.0x1/",
    "http://%6c%6f%63%61%6c%68%6f%73%74:8686", "ｌｏｃａｌｈｏｓｔ", "user@0177.1",
])
def test_typed_problem_refuses_every_spelling_of_this_pc(text):
    assert typed_problem(text, NAMES) == screen.RULE_TYPED


@pytest.mark.parametrize("text", [
    "", "hello world", "metadata: none", "Dear Alex, see you at 12:30.", "https://example.com/metadata",
    "the 127 apples", "version 1.27.3", "about the café", "mypc",
    "call 2130706500 now", "order 017700000001 shipped", "1.2.3.4", "10.0.0.5", "see [::2] and [x]",
    "50% off, 100%", "https://example.com/a%20b", "１２３ ｓｔｒｅｅｔ",
])
def test_typed_problem_lets_ordinary_text_through(text):
    assert typed_problem(text, NAMES) == ""


def test_typed_problem_over_two_calls():
    first = "http://local"
    assert typed_problem(first, NAMES) == ""
    assert typed_problem(first + "host:8686", NAMES) == screen.RULE_TYPED
    assert typed_problem("javas" + "cript:", NAMES) == screen.RULE_TYPED
    assert typed_problem("127." + "0.0.1", NAMES) == screen.RULE_TYPED


def test_typed_problem_ignores_short_names():
    assert typed_problem("a pc", ("pc", "", None)) == ""  # type: ignore[arg-type]


@pytest.mark.parametrize("text, command", [
    (r"C:\Users", True), ("cmd /c dir", True), ("tool.exe", True), ("run.bat", True), ("x.cmd", True),
    ("script.ps1", True), ("powershell", True), ("pwsh", True), ("wscript x", True), ("mshta x", True),
    ("rundll32 x", True), ("shell:startup", True), ("ms-settings:display", True), ("CMD", True),
    ("hello", False), ("a / b", False), ("Dear Alex", False),
])
def test_looks_like_command(text, command):
    assert looks_like_command(text) is command


# ---------------------------------------------------------------------------
# Shortcuts and the programs open_app may start
# ---------------------------------------------------------------------------


def test_the_shortcut_fixtures_are_what_the_generator_makes():
    import importlib.util

    spec = importlib.util.spec_from_file_location("make_shortcuts", SHORTCUTS / "make_shortcuts.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    for name, data in module.FILES.items():
        assert (SHORTCUTS / name).read_bytes() == data, name


@pytest.mark.parametrize("name, target, arguments", [
    ("Notepad.lnk", r"C:\Windows\System32\notepad.exe", ""),
    ("Example Editor.lnk", "C:\\Program Files\\Ex\u00e4mple\\editor.exe", ""),  # the Unicode path
    ("Old Tool.lnk", r"C:\Tools\oldtool.exe", ""),  # an ANSI shortcut
    ("Example Viewer.lnk", r"C:\Program Files\Example\viewer.exe", ""),  # %ProgramFiles% filled in
    ("Chrome App.lnk", r"C:\Program Files\Google\Chrome\Application\chrome.exe", "--app=https://example.com/"),
    ("Run Script.lnk", r"C:\Users\Alex\run.bat", ""),
    ("Command Prompt.lnk", r"C:\Windows\System32\cmd.exe", ""),
])
def test_read_shortcut(name, target, arguments):
    got = read_shortcut((SHORTCUTS / name).read_bytes(), {"ProgramFiles": r"C:\Program Files"})
    assert got == screen.Shortcut(target, arguments)


@pytest.mark.parametrize("name", ["Broken.lnk", "Not A Shortcut.lnk", "Unknown Variable.lnk"])
def test_unreadable_shortcuts(name):
    assert read_shortcut((SHORTCUTS / name).read_bytes(), {"ProgramFiles": r"C:\Program Files"}) is None


def test_read_shortcut_survives_garbage():
    data = (SHORTCUTS / "Notepad.lnk").read_bytes()
    for cut in range(0, len(data), 7):
        read_shortcut(data[:cut], {})  # never raises
    assert read_shortcut(b"", {}) is None
    assert read_shortcut(b"\x4c\0\0\0" + b"\xff" * 200, {}) is None


def test_find_apps_offers_only_plain_programs(tmp_path):
    start = tmp_path / "Start Menu" / "Programs"
    (start / "Accessories").mkdir(parents=True)
    for file in SHORTCUTS.glob("*.lnk"):
        (start / "Accessories" / file.name).write_bytes(file.read_bytes())
    existing = {r"C:\Windows\System32\notepad.exe", "C:\\Program Files\\Ex\u00e4mple\\editor.exe",
                r"C:\Tools\oldtool.exe", r"C:\Program Files\Example\viewer.exe",
                r"C:\Program Files\Google\Chrome\Application\chrome.exe", r"C:\Windows\System32\cmd.exe",
                r"C:\Program Files\Example\uninstall.exe", r"C:\Users\Alex\run.bat", r"C:\Windows\System32\calc.exe"}
    apps = screen.find_apps([start, tmp_path / "missing"], {"Calculator": r"C:\Windows\System32\calc.exe",
                                                            "Paint": r"C:\Windows\System32\mspaint.exe"},
                            environ={"ProgramFiles": r"C:\Program Files"}, exists=lambda p: p in existing)
    assert apps == {
        "Calculator": r"C:\Windows\System32\calc.exe",  # built in, and there (Paint is not)
        "Example Editor": "C:\\Program Files\\Ex\u00e4mple\\editor.exe",
        "Example Viewer": r"C:\Program Files\Example\viewer.exe",
        "Notepad": r"C:\Windows\System32\notepad.exe",
        "Old Tool": r"C:\Tools\oldtool.exe",
    }  # not: arguments (Chrome App), a script, an uninstaller, a terminal, broken files


def test_find_apps_stops_after_max_files(tmp_path):
    for n in range(5):
        (tmp_path / f"App {n}.lnk").write_bytes((SHORTCUTS / "Notepad.lnk").read_bytes())
    apps = screen.find_apps([tmp_path], {}, exists=lambda p: True, max_files=3)
    assert len(apps) == 3


def test_match_app():
    apps = {"Notepad": "n.exe", "Notepad++": "npp.exe", "Paint": "p.exe", "Paint 3D": "p3.exe"}
    assert screen.match_app("notepad", apps) == ("Notepad", "n.exe", [])
    assert screen.match_app("NOTEPAD++", apps) == ("Notepad++", "npp.exe", [])
    assert screen.match_app("paint 3", apps) == ("Paint 3D", "p3.exe", [])
    assert screen.match_app("pai", apps)[:2] == ("", "")  # two names start with it
    name, path, close = screen.match_app("calculator", apps)
    assert (name, path) == ("", "") and len(close) == 4


# ---------------------------------------------------------------------------
# Answers on the bar (6.5)
# ---------------------------------------------------------------------------


def answering(risky: bool = False, opened: float = 100.0) -> Answering:
    a = Answering()
    a.open(risky=risky, now=opened)
    return a


def test_allow_needs_a_physical_fresh_key_after_400_ms():
    a = answering()
    a.key("allow", True, True, False, 100.2)  # too early
    a.key("allow", False, True, False, 100.3)
    assert a.poll(101.0) == ("", 0.0)
    a.key("allow", True, False, False, 100.6)  # a program sent it
    assert a.poll(101.0) == ("", 0.0)
    a.key("allow", True, True, True, 100.7)  # an auto-repeat
    assert a.poll(101.0) == ("", 0.0)
    a.key("allow", False, True, False, 100.8)
    a.key("allow", True, True, False, 100.9)  # fresh, physical, late enough
    assert a.poll(100.85) == ("", 0.0)  # (not yet reached)
    assert a.poll(101.0) == ("allow", 0.0)


def test_a_key_held_before_the_question_is_not_fresh():
    a = Answering()
    a.note_held("allow", True)  # F8 was held down before the question appeared
    a.open(risky=False, now=100.0)
    a.key("allow", True, True, False, 100.6)  # Windows reports more key-downs while it is held
    assert a.poll(101.0) == ("", 0.0)
    a.key("allow", False, True, False, 100.7)
    a.key("allow", True, True, False, 100.8)
    assert a.poll(101.0) == ("allow", 0.0)


def test_skip_needs_no_wait():
    a = answering()
    a.key("skip", True, True, False, 100.05)
    assert a.poll(100.1) == ("skip", 0.0)
    a = answering()
    a.key("skip", True, False, False, 100.05)  # even a program may skip
    assert a.poll(100.1)[0] == "skip"


def test_a_risky_question_needs_a_one_second_hold():
    a = answering(risky=True)
    a.key("allow", True, True, False, 100.5)
    assert a.poll(101.0) == ("", pytest.approx(0.5))
    a.key("allow", False, True, False, 101.2)  # let go after 0.7 s: cancelled
    assert a.poll(101.6) == ("", 0.0)
    a.key("allow", True, True, False, 102.0)
    assert a.poll(102.99)[0] == ""
    assert a.poll(103.0) == ("allow", 1.0)


def test_answers_before_the_question_do_not_count():
    a = Answering()
    a.key("skip", True, True, False, 99.0)
    a.open(risky=False, now=100.0)
    assert a.poll(100.5) == ("", 0.0)
    a.close()
    assert not a.is_open and a.poll(200.0) == ("", 0.0)
    a.key("other", True, True, False, 100.0)  # ignored


def test_keys_that_arrive_while_the_bar_is_drawn_count_from_when_it_shows():
    a = answering(opened=100.0)
    a.key("allow", True, True, False, 100.3)
    a.shown(99.95)  # (a moment earlier than the key in a test's clock)
    a.key("allow", False, True, False, 100.4)
    assert a.poll(101.0) == ("", 0.0)  # 0.35 s after it showed: too early
    a = answering(opened=100.0)
    a.key("allow", True, True, False, 100.5)
    a.shown(100.05)
    assert a.poll(101.0) == ("allow", 0.0)


# ---------------------------------------------------------------------------
# Pictures
# ---------------------------------------------------------------------------


def test_masking_paints_black_and_keeps_the_rest():
    img = Image.new("RGB", (200, 100), (200, 100, 50))
    out = screen.mask_image(img, [(10, 10, 50, 40), (190, 90, 400, 400), (-50, -50, -10, -10)], (0, 0))
    assert out.getpixel((10, 10)) == (0, 0, 0) and out.getpixel((49, 39)) == (0, 0, 0)
    assert out.getpixel((50, 40)) == (200, 100, 50)
    assert out.getpixel((199, 99)) == (0, 0, 0)
    assert img.getpixel((10, 10)) == (200, 100, 50)  # a copy
    shifted = screen.mask_image(img, [(110, 10, 150, 40)], (100, 0))  # an image that starts at x=100
    assert shifted.getpixel((10, 10)) == (0, 0, 0)


def test_black_share():
    assert screen.black_share(Image.new("RGB", (640, 360), (0, 0, 0))) == 1.0
    assert screen.black_share(Image.new("RGB", (640, 360), (255, 255, 255))) == 0.0
    half = Image.new("RGB", (640, 360), (255, 255, 255))
    half.paste((0, 0, 0), (0, 0, 320, 360))
    assert 0.45 < screen.black_share(half) < 0.55


def test_encode_shot_scales_the_long_edge():
    jpeg, size = screen.encode_shot(Image.new("RGB", (2560, 1440), (10, 120, 200)))
    assert size == (1280, 720)
    with Image.open(io.BytesIO(jpeg)) as img:
        assert img.format == "JPEG" and img.size == (1280, 720)
    assert screen.data_url(b"\xff\xd8").startswith("data:image/jpeg;base64,")


def test_same_screen_and_thumbs():
    a = Image.new("RGB", (800, 600), (100, 100, 100))
    b = a.copy()
    b.paste((110, 100, 100), (0, 0, 10, 10))
    c = a.copy()
    c.paste((255, 255, 255), (0, 0, 400, 600))
    assert screen.same_screen(screen.thumb(a), screen.thumb(b))
    assert not screen.same_screen(screen.thumb(a), screen.thumb(c))
    assert not screen.same_screen(None, screen.thumb(a))


def test_magnify_shows_the_spot_at_twice_the_size():
    img = Image.new("RGB", (400, 300), (0, 0, 255))
    img.paste((255, 0, 0), (150, 130, 250, 170))
    big = screen.magnify(img, 200, 150)
    assert big.size == (200, 80)
    assert big.getpixel((10, 10)) == (255, 0, 0)
    edge = screen.magnify(img, 0, 0)  # outside the picture: black
    assert edge.getpixel((5, 5)) == (0, 0, 0)


def test_question_lines():
    where, what, more = screen.question_lines(A("type", text="Dear Alex"), NP)
    assert (where, what, more) == ("Notepad · Untitled - Notepad", "Type: Dear Alex", ())
    _, what, more = screen.question_lines(ENTER, NP, typed_before="hello")
    assert what == "Press Enter" and more == ("after typing: hello",)
    assert screen.question_lines(A("open_app", text="paint"), NP, app="Paint")[:2] == ("Start a program", "Open Paint")
    assert screen.question_lines(A("scroll", x=1, y=1, notches=-3), NP)[1] == "Scroll down here"
    # A title chosen by a web page is cleaned and cut.
    page = win("chrome", title="Pay now\u202e\n" + "x" * 200)
    assert "\n" not in screen.window_line(page) and len(screen.window_line(page)) < 80


# ---------------------------------------------------------------------------
# The run, with a FakeScreen
# ---------------------------------------------------------------------------

LOOK = {"action": "screenshot"}


def click_at(x: int = 500, y: int = 500) -> dict:
    return {"action": "left_click", "x": x, "y": y}


async def run_steps(ctl: screen.ScreenController, calls: list[Any], *, ctx: Any = None,
                    max_actions: int | None = None, coords: str = "grid",
                    during: Any = None) -> tuple[list[ToolResult], list[str], Any]:
    """One run: every call through the ``computer`` tool, as the loop would. ``during(n)`` is
    called before call ``n`` (from 0)."""
    notices: list[str] = []
    ctx = ctx or tool_context()
    results: list[ToolResult] = []
    tool = ctl.tool(coords)
    async with ctl.session(ctx.chat_id, task="Open Notepad and type hello.", stop=notices.append,
                           max_actions=max_actions, coords=coords):
        for n, args in enumerate(calls):
            if during is not None:
                during(n)
            results.append(await tool.run(args, ctx))
        await asyncio.sleep(0)
    await asyncio.sleep(0)
    return results, notices, ctx


def picture_of(result: ToolResult) -> Image.Image:
    url = result.images[0]
    return Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))).convert("RGB")


def setup(tmp_path: Path, answers: list[Any] | None = None, **ctl_fields: Any) -> tuple[FakeScreen, Any]:
    fake = FakeScreen(answers=answers or [])
    ctl = controller(fake, tmp_path, **ctl_fields)
    return fake, ctl


async def test_first_call_must_look(tmp_path):
    fake, ctl = setup(tmp_path, ["allow"])
    (first,), _, _ = await run_steps(ctl, [click_at()])
    assert first.text.startswith(screen.FIRST_LOOK)
    assert first.images and not first.acted and not fake.inputs
    assert "show" not in [n for n, a in fake.calls if a == ("asking",)]
    # Nothing was clicked: the step says what happened, not what the model asked for.
    assert first.step["title"] == "Looked at the screen"


async def test_a_wait_keeps_its_own_title(tmp_path):
    fake, ctl = setup(tmp_path)
    (_look, waited), _, _ = await run_steps(ctl, [LOOK, {"action": "wait", "seconds": 1}])
    assert not waited.acted and waited.step["title"] == "Waited"


async def test_a_click_that_is_allowed(tmp_path):
    fake, ctl = setup(tmp_path, ["allow"])
    (look, done), notices, ctx = await run_steps(ctl, [LOOK, click_at(500, 500)])
    assert look.ok and look.images and look.image_note.startswith("[Automatic screenshot. This is not a message")
    assert look.text.endswith("A new screenshot follows.")
    assert done.acted and done.ok
    assert fake.inputs == [("click", (960, 540, "left", 1))]
    assert done.text.startswith("Done: left_click at x=500, y=500 in Notepad.")
    assert done.image_note.startswith("[Automatic screenshot after action 1 of 15.")
    assert "Task: Open Notepad and type hello." in done.image_note
    assert "Active window: Notepad · Untitled - Notepad" in done.image_note
    assert done.short_note == "[Screenshot after action 1.]"
    assert done.step["detail"] == "Notepad · Untitled - Notepad"
    assert done.step["shot"] == f"{ctx.run_id}/2"  # the run's second screenshot
    asking = [v for v in fake.views if v.phase == "asking"][0]
    assert (asking.where, asking.what, asking.keys) == ("Notepad · Untitled - Notepad", "Click here", screen.KEYS_ASK)
    assert asking.mark == (960, 540) and asking.preview is not None and asking.preview.size == (200, 80)
    assert not asking.top and asking.buttons == ("allow", "skip", "stop")
    assert notices == []
    statuses = [s.get("status") for s in ctx.steps]
    assert statuses == ["waiting", "running"]
    assert ctx.steps[0]["ask"] == "Notepad · Untitled - Notepad\nClick here"
    assert ctl.fake_state.check["ok"]  # (untouched)


async def test_screenshots_in_the_tool_message(tmp_path):
    fake, ctl = setup(tmp_path, ["allow"])
    tool = screen.ComputerTool(ctl, image_role="tool")
    ctx = tool_context()
    async with ctl.session(ctx.chat_id, task="Do it", stop=lambda notice: None):
        look = await tool.run(LOOK, ctx)
        done = await tool.run(click_at(), ctx)
    assert look.image_note.startswith("[Screenshot. Task: Do it.")
    assert done.image_note.startswith("[Screenshot after action 1 of 15. Task: Do it.")
    assert not done.text.endswith("A new screenshot follows.")


async def test_a_skipped_question_does_nothing(tmp_path):
    fake, ctl = setup(tmp_path, ["skip"])
    (_, skipped), _, _ = await run_steps(ctl, [LOOK, click_at()])
    assert skipped.refused and skipped.text == screen.SKIPPED and not fake.inputs
    assert not skipped.images


@pytest.mark.parametrize("answer", ["early", "injected", "repeat", None])
async def test_answers_that_do_not_count_time_out_after_a_minute(tmp_path, answer):
    fake, ctl = setup(tmp_path, [answer])
    started = ctl.clock()
    (_, skipped), _, _ = await run_steps(ctl, [LOOK, click_at()])
    assert skipped.refused and not fake.inputs
    assert ctl.clock() - started >= screen.QUESTION_SECONDS


async def test_after_a_timeout_the_run_pauses_and_ends_when_nobody_comes(tmp_path):
    fake, ctl = setup(tmp_path, [None, None])
    (_, skipped, ended), notices, _ = await run_steps(ctl, [LOOK, click_at(), click_at()])
    assert skipped.refused
    assert ended.end_run == "Screen control stopped: nobody answered on the PC."
    paused = [v for v in fake.views if v.phase == "paused"]
    assert paused and paused[0].what == screen.PAUSE_NO_ANSWER and paused[0].buttons == ("continue", "stop")
    assert not fake.inputs


async def test_after_a_timeout_the_person_may_continue(tmp_path):
    fake, ctl = setup(tmp_path, [None, "allow", "allow"])
    (_, _, again, done), _, _ = await run_steps(ctl, [LOOK, click_at(), click_at(), click_at()])
    assert again.text.startswith(screen.LOOK_AGAIN_PAUSED) and not again.acted
    assert done.acted and len(fake.inputs) == 1


async def test_a_risky_question_needs_a_hold(tmp_path):
    # F8 let go after half a second: no answer, so after a minute the question is skipped and
    # the run pauses (F8 continues it); then a full hold allows.
    fake, ctl = setup(tmp_path, ["short", "allow", "allow"])
    enter = {"action": "key", "text": "enter"}
    (_, skipped, paused, done), _, _ = await run_steps(ctl, [LOOK, enter, enter, enter])
    assert skipped.refused and not skipped.acted
    assert paused.text.startswith(screen.LOOK_AGAIN_PAUSED)
    assert done.acted and fake.inputs == [("press", ((0x0D,),))]
    asking = [v for v in fake.views if v.phase == "asking"]
    assert asking[0].risky and asking[0].keys == screen.KEYS_ASK_RISKY
    holds = [v.hold for v in asking if v.hold]
    assert holds and 0 < max(holds) <= 1.0  # the bar showed the hold filling up
    assert len({v.question for v in asking}) == 2 and asking[-1].risky


async def test_the_patch_check_between_question_and_click(tmp_path):
    def changed(fake: FakeScreen, view: BarView) -> str:
        fake.repaint_at = view.mark  # a page swaps what is under the cross-hair
        return "allow"

    fake, ctl = setup(tmp_path, [changed])
    (_, result), _, _ = await run_steps(ctl, [LOOK, click_at()])
    assert result.text.startswith(screen.SCREEN_CHANGED) and result.images
    assert not result.acted and not fake.inputs


async def test_a_new_window_between_question_and_click(tmp_path):
    popup = WindowInfo(hwnd=300, title="Update available", exe="updater", cls="Popup", rect=(700, 400, 1200, 700))

    def pops(fake: FakeScreen, view: BarView) -> str:
        fake.windows_list.insert(0, popup)
        fake.fg = popup
        return "allow"

    fake, ctl = setup(tmp_path, [pops])
    (_, result), _, _ = await run_steps(ctl, [LOOK, click_at()])
    assert result.text.startswith(screen.SCREEN_CHANGED) and not fake.inputs


async def test_the_bar_moves_to_the_top_when_the_target_is_under_it(tmp_path):
    fake, ctl = setup(tmp_path, ["allow", "allow"])
    bar = fake.bar_rect()
    gx, gy = 500, round((bar[1] + 10) * 1000 / 1080)  # a point inside the bar
    await run_steps(ctl, [LOOK, click_at(gx, gy), click_at(500, 300)])
    asking = [v for v in fake.views if v.phase == "asking"]
    assert asking[0].top and not asking[1].top
    assert fake.inputs[0][1][:2] == (960, to_screen(gx, gy, (0, 0, 1920, 1080))[1])


async def test_a_mouse_answer_on_the_bar_does_not_pause(tmp_path):
    fake, ctl = setup(tmp_path, ["mouse", "allow"])
    calls = [LOOK, {"action": "type", "text": "hello"}, {"action": "type", "text": " there"}]
    (_, first, second), _, _ = await run_steps(ctl, calls)
    assert first.acted and second.acted
    assert not [v for v in fake.views if v.phase == "paused"]
    assert ("set_cursor", (960, 540)) in fake.calls  # the pointer went back where Architect left it
    assert fake.typed == "hello there"


async def test_a_key_by_the_person_pauses(tmp_path):
    fake, ctl = setup(tmp_path, ["allow", "allow", "allow"])  # the click, Continue, the click

    def during(n: int) -> None:
        if n == 2:
            fake.user_key()

    (_, done, paused, again), _, _ = await run_steps(ctl, [LOOK, click_at(), click_at(400, 400), click_at(400, 400)],
                                                     during=during)
    assert done.acted
    assert paused.text.startswith(screen.LOOK_AGAIN_PAUSED) and not paused.acted
    assert [v.what for v in fake.views if v.phase == "paused"] == [screen.PAUSE_USER]
    assert again.acted and len(fake.inputs) == 2


async def test_the_pointer_moved_by_the_person_pauses(tmp_path):
    fake, ctl = setup(tmp_path, ["allow", None])

    def during(n: int) -> None:
        if n == 2:
            fake.cursor_at = (fake.cursor_at[0] + 40, fake.cursor_at[1])

    (_, _, ended), notices, _ = await run_steps(ctl, [LOOK, click_at(), click_at(300, 300)], during=during)
    assert ended.end_run == "Screen control stopped: you took over."
    assert len(fake.inputs) == 1


async def test_an_elevated_active_window_pauses(tmp_path):
    fake, ctl = setup(tmp_path, [None])
    fake.fg = NOTEPAD._replace(elevated=True)
    (_, ended), notices, _ = await run_steps(ctl, [LOOK, {"action": "type", "text": "x"}])
    assert [v.what for v in fake.views if v.phase == "paused"] == [screen.PAUSE_WINDOWS]
    assert ended.end_run == "Screen control stopped: Windows needed you."
    assert not fake.inputs


async def test_a_locked_pc_pauses_until_f8(tmp_path):
    fake, ctl = setup(tmp_path, [lambda f, v: setattr(f, "desktop_is_ok", True) or "allow", "allow"])
    fake.desktop_is_ok = False
    (_, paused, done), _, _ = await run_steps(ctl, [LOOK, click_at(), click_at()])
    assert paused.text.startswith(screen.LOOK_AGAIN_PAUSED)
    assert done.acted


async def test_a_black_screen_pauses_before_the_model_sees_it(tmp_path):
    def unblack(fake: FakeScreen, view: BarView) -> str:
        fake.black = False
        return "allow"

    fake, ctl = setup(tmp_path, [unblack])
    fake.black = True
    (look,), _, _ = await run_steps(ctl, [LOOK])
    assert [v.what for v in fake.views if v.phase == "paused"] == [screen.PAUSE_WINDOWS]
    assert screen.black_share(picture_of(look)) < 0.5


async def test_a_password_box_pauses(tmp_path):
    fake, ctl = setup(tmp_path, [None])
    fake.password = True
    (_, ended), _, _ = await run_steps(ctl, [LOOK, {"action": "type", "text": "secret"}])
    assert [v.what for v in fake.views if v.phase == "paused"] == [screen.PAUSE_PASSWORD]
    assert ended.end_run and "secret" not in fake.typed


async def test_typing_an_address_in_two_halves_is_refused(tmp_path):
    fake, ctl = setup(tmp_path, ["allow"])
    calls = [LOOK, {"action": "type", "text": "http://local"}, {"action": "type", "text": "host:8686"}]
    (_, typed, refused), _, _ = await run_steps(ctl, calls)
    assert typed.acted
    assert refused.refused and refused.text == screen.REFUSED.format(sentence=screen.RULE_TYPED)
    assert fake.typed == "http://local"
    # The refused step still shows the typed text to the PC only.
    assert refused.step["typed"] == len("host:8686") and refused.step["public"] == {"detail": "Type (9 characters)"}


async def test_the_pc_name_from_the_backend_and_the_controller_is_refused(tmp_path):
    fake, ctl = setup(tmp_path, [])
    (_, a, b), _, _ = await run_steps(ctl, [LOOK, {"action": "type", "text": "my-pc"},
                                            {"action": "type", "text": "100.101.102.103"}])
    assert a.refused and b.refused and not fake.inputs


async def test_a_refused_key_asks_nothing(tmp_path):
    fake, ctl = setup(tmp_path, ["allow"])
    (_, refused), _, _ = await run_steps(ctl, [LOOK, {"action": "key", "text": "win+r"}])
    assert refused.refused and refused.text == "Refused: Architect doesn't press Win+R. Do something else, or tell the user."
    assert not [v for v in fake.views if v.phase == "asking"] and not fake.inputs
    assert fake.answers == ["allow"]


async def test_a_blocked_window_under_the_click(tmp_path):
    keepass = WindowInfo(hwnd=7, title="Passwords.kdbx - KeePass", exe="keepass", cls="KeePass",
                         rect=(0, 0, 600, 400))
    fake, ctl = setup(tmp_path, ["allow"])
    fake.windows_list.insert(0, keepass)
    (_, refused), _, _ = await run_steps(ctl, [LOOK, click_at(100, 100)])
    assert refused.refused and "KeePass" in refused.text and not fake.inputs


async def test_a_malformed_call(tmp_path):
    fake, ctl = setup(tmp_path, [])
    (_, bad), _, _ = await run_steps(ctl, [LOOK, {"action": "left_click", "x": 4000, "y": 1}])
    assert bad.invalid and bad.text == screen.MSG_GRID_RANGE and not bad.images


async def test_open_app(tmp_path):
    fake, ctl = setup(tmp_path, ["allow"])
    calls = [LOOK, {"action": "open_app", "text": "paint"}, {"action": "open_app", "text": "Calc"},
             {"action": "open_app", "text": "Command Prompt"}]
    (_, opened, unknown, refused), _, _ = await run_steps(ctl, calls)
    assert opened.acted and opened.text.startswith("Done: opened Paint.")
    assert fake.inputs == [("open_app", (r"C:\Windows\System32\mspaint.exe",))]
    assert opened.step["detail"] == "paint"
    assert "Active window: Paint · Untitled - Paint" in opened.image_note
    assert unknown.invalid and unknown.text.startswith("There is no program called Calc")
    assert refused.refused and "Command Prompt" in refused.text
    asking = [v for v in fake.views if v.phase == "asking"][0]
    assert (asking.where, asking.what, asking.mark) == ("Start a program", "Open Paint", None)


async def test_waiting_and_scrolling(tmp_path):
    fake, ctl = setup(tmp_path, ["allow"])
    calls = [LOOK, {"action": "wait", "amount": 3}, {"action": "scroll", "x": 500, "y": 500, "direction": "down"}]
    (_, waited, scrolled), _, _ = await run_steps(ctl, calls)
    assert waited.text.startswith("Waited 3 seconds.") and not waited.acted
    assert 3 in ctl.clock.slept
    assert scrolled.acted and fake.inputs == [("scroll", (960, 540, -3))]
    assert scrolled.text.startswith("Done: scrolled down 3 at x=500, y=500 in Notepad.")


async def test_loop_detection(tmp_path):
    fake, ctl = setup(tmp_path, ["allow"] * 3)
    fake.changes = False  # the screen never changes
    (_, one, two, ended), notices, _ = await run_steps(ctl, [LOOK, click_at(), click_at(), click_at()])
    assert one.acted and two.acted
    assert ended.end_run == "Screen control stopped: it was going in circles."
    assert len(fake.inputs) == 2


async def test_the_same_click_is_fine_when_the_screen_changes(tmp_path):
    fake, ctl = setup(tmp_path, ["allow"] * 4)
    results, _, _ = await run_steps(ctl, [LOOK] + [click_at()] * 4)
    assert all(r.acted for r in results[1:]) and len(fake.inputs) == 4


async def test_pixels_as_coordinates(tmp_path):
    fake, ctl = setup(tmp_path, ["allow"])
    await run_steps(ctl, [LOOK, {"action": "left_click", "x": 640, "y": 360}], coords="pixels")
    assert fake.inputs == [("click", (960, 540, "left", 1))]


# -- the stop cases ------------------------------------------------------------------------


async def test_a_dead_ui_thread_ends_the_run_before_any_input(tmp_path):
    fake, ctl = setup(tmp_path, ["allow"])
    fake.heartbeat = math.inf
    (ended,), notices, _ = await run_steps(ctl, [LOOK])
    assert ended.end_run == "Screen control stopped: Architect's stop key stopped working."
    assert not fake.inputs and "capture" not in fake.names_called()


async def test_a_ui_thread_that_dies_during_the_question_stops_the_input(tmp_path):
    def dies(fake: FakeScreen, view: BarView) -> str:
        fake.heartbeat = 1.0  # the bar's thread stopped ticking
        return "allow"

    fake, ctl = setup(tmp_path, [dies])
    (_, ended), _, _ = await run_steps(ctl, [LOOK, click_at()])
    assert ended.end_run == "Screen control stopped: Architect's stop key stopped working."
    assert not fake.inputs


@pytest.mark.parametrize("probes, ends", [([False, False], True), ([False, True], False)])
async def test_a_failed_hook_probe(tmp_path, probes, ends):
    fake, ctl = setup(tmp_path, [])
    fake.probes = list(probes)
    (look,), _, _ = await run_steps(ctl, [LOOK])
    assert bool(look.end_run) is ends
    assert fake.names_called().count("probe_hook") == 2


async def test_a_stop_in_the_middle_of_a_typing_batch(tmp_path):
    fake, ctl = setup(tmp_path, ["allow"])
    fake.stop_in_batch = 2
    text = "abcdefghij" * 6  # three batches of 20
    (_, ended, after), notices, _ = await run_steps(ctl, [LOOK, {"action": "type", "text": text}, LOOK])
    assert fake.typed == text[:40]  # the batch in flight went out; the third never did
    assert ended.end_run == "Screen control stopped: you pressed Esc."
    assert after.end_run  # nothing more after a stop
    assert notices == ["Screen control stopped: you pressed Esc."]
    assert [name for name in fake.order if name in ("type_text", "halt")][:3] == ["type_text", "type_text", "halt"]


async def test_the_exit_order_and_nothing_after_stop(tmp_path):
    fake, ctl = setup(tmp_path, ["allow", "allow"])
    fake.esc_after = 1  # Esc right after the first click
    ctx = tool_context()
    (_, first, second), notices, _ = await run_steps(ctl, [LOOK, click_at(), click_at(300, 300)], ctx=ctx)
    assert first.acted or first.end_run
    assert second.end_run == "Screen control stopped: you pressed Esc."
    assert len(fake.inputs) == 1
    order = fake.order
    assert order[0] == "start" and order[-1] == "finish" and order.count("finish") == 1
    first_halt = order.index("halt")
    assert all(name in ("halt", "finish") for name in order[first_halt:])  # no input after the stop
    assert not ctl.locked() and ctl.active_chat() == ""
    assert notices == ["Screen control stopped: you pressed Esc."]
    trail = [json.loads(line) for line in next((tmp_path / "screens" / ctx.chat_id).iterdir()).joinpath(
        "run.jsonl").read_text(encoding="utf-8").splitlines()]
    assert trail[-1]["event"] == "end" and trail[-1]["reason"] == "you pressed Esc"


async def test_stop_from_the_tray_or_the_chat(tmp_path):
    fake, ctl = setup(tmp_path, [lambda f, v: ctl.stop("tray")])
    (_, ended), notices, _ = await run_steps(ctl, [LOOK, click_at()])
    assert ended.end_run == "Screen control stopped: you pressed Stop."
    assert not fake.inputs and notices == ["Screen control stopped: you pressed Stop."]
    ctl.stop("chat")  # nothing runs: nothing happens


async def test_switching_off_in_settings_stops_and_disarms(tmp_path):
    fake, ctl = setup(tmp_path, [lambda f, v: ctl.switched_off()])
    armed_chat(ctl)
    (_, ended), notices, _ = await run_steps(ctl, [LOOK, click_at()])
    assert ended.end_run == "Screen control stopped: screen control was switched off in Settings."
    assert not ctl.armed("c0ffee00")


async def test_a_cancelled_reply_stops_the_input(tmp_path):
    fake, ctl = setup(tmp_path, [None])
    ctx = tool_context()
    tool = ctl.tool()
    async with ctl.session(ctx.chat_id, task="x", stop=lambda n: None):
        await tool.run(LOOK, ctx)
        task = asyncio.ensure_future(tool.run(click_at(), ctx))
        for _ in range(20):
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not fake.inputs and fake.finished == 1 and not ctl.locked()


async def test_one_run_at_a_time_and_the_lock(tmp_path):
    fake, ctl = setup(tmp_path, [])
    async with ctl.session("c0ffee00", task="x", stop=lambda n: None):
        assert ctl.locked() and ctl.active_chat() == "c0ffee00"
        with pytest.raises(UserError) as info:
            async with ctl.session("other", task="y", stop=lambda n: None):
                pass
        assert info.value.status == 409
        with pytest.raises(UserError):
            await ctl.check_pc()
        assert ctl.gate(armed_chat(ctl, "abc"), **GATE_OK) == (False, "Screen control was skipped: another chat is "
                                                                     "using it.")
    assert not ctl.locked()


async def test_a_backend_that_cannot_start(tmp_path):
    fake, ctl = setup(tmp_path, [])
    fake.start_error = "The stop key couldn't be set up."
    with pytest.raises(screen.ScreenError):
        async with ctl.session("c0ffee00", task="x", stop=lambda n: None):
            pass
    assert not ctl.locked() and fake.finished == 1


async def test_no_backend_no_run(tmp_path):
    ctl = controller(None, tmp_path)
    with pytest.raises(UserError):
        async with ctl.session("c0ffee00", task="x", stop=lambda n: None):
            pass
    result = await ctl.tool().run(LOOK, tool_context())
    assert result.end_run and result.text == screen.NOT_RUNNING


async def test_the_tool_works_only_for_its_chat_from_the_pc(tmp_path):
    fake, ctl = setup(tmp_path, [])
    tool = ctl.tool()
    async with ctl.session("c0ffee00", task="x", stop=lambda n: None):
        other = await tool.run(LOOK, tool_context(chat_id="another"))
        phone = await tool.run(LOOK, tool_context(from_pc=False))
    assert other.text == screen.NOT_RUNNING and phone.text == screen.NOT_RUNNING
    assert "capture" not in fake.names_called()


# -- masking -------------------------------------------------------------------------------

KEEPASS = WindowInfo(hwnd=7, title="Passwords.kdbx - KeePass", exe="keepass", cls="KeePass", rect=(90, 90, 510, 390))
OWN = WindowInfo(hwnd=8, title="Chat about cats \u2013 Architect - Microsoft Edge", exe="msedge", cls="Chrome_WidgetWin_1",
                 rect=(1500, 90, 1900, 510))


def dark(img: Image.Image, x: int, y: int) -> bool:
    return max(img.getpixel((x, y))) < 30


async def test_blocked_and_own_windows_are_black_in_every_copy(tmp_path):
    fake, ctl = setup(tmp_path, [])
    fake.windows_list = [KEEPASS, OWN, NOTEPAD, DESKTOP]
    ctx = tool_context()
    (look,), _, _ = await run_steps(ctl, [LOOK], ctx=ctx)
    model = picture_of(look)  # 1280 x 720: two thirds of the screen
    assert dark(model, 200, 160) and dark(model, 1130, 200)
    assert not dark(model, 640, 400)  # Notepad
    run_dir = next((tmp_path / "screens" / ctx.chat_id).iterdir())
    saved = Image.open(run_dir / "001.jpg").convert("RGB")
    assert dark(saved, 200, 160) and dark(saved, 1130, 200)
    assert "A black box in the screenshot hides KeePass. Architect doesn't show or control it." in look.text
    assert "A black box in the screenshot hides Edge." in look.text
    assert look.summary == "KeePass was hidden from the screenshot. Edge was hidden from the screenshot."
    assert look.step["shot"] == f"{run_dir.name}/1"


async def test_the_black_share_is_measured_before_masking(tmp_path):
    fake, ctl = setup(tmp_path, [])
    fake.windows_list = [KEEPASS._replace(rect=(0, 0, 1920, 1080)), DESKTOP]
    (look,), _, _ = await run_steps(ctl, [LOOK])
    assert not [v for v in fake.views if v.phase == "paused"]  # the PC is fine: only the masking is black
    assert screen.black_share(picture_of(look)) > 0.95


# -- what the status and the steps say -------------------------------------------------------


async def test_typed_text_reaches_only_the_pc(tmp_path):
    seen: dict[str, dict] = {}

    def look_at_status(fake: FakeScreen, view: BarView) -> str:
        seen["pc"] = ctl.state(for_pc=True, model_key=MODEL_KEY)
        seen["phone"] = ctl.state(for_pc=False, model_key=MODEL_KEY)
        return "allow"

    fake, ctl = setup(tmp_path, [look_at_status])
    ctx = tool_context()
    (_, typed), _, _ = await run_steps(ctl, [LOOK, {"action": "type", "text": "Dear Alex"}], ctx=ctx)
    assert seen["pc"]["ask"] == "Notepad · Untitled - Notepad\nType: Dear Alex"
    assert seen["pc"]["typed"] == 9 and seen["pc"]["public"] == {"ask": "Notepad · Untitled - Notepad\n"
                                                                       "Type (9 characters)"}
    assert seen["phone"]["ask"] == "Notepad · Untitled - Notepad\nType (9 characters)"
    assert "public" not in seen["phone"] and "Dear Alex" not in json.dumps(seen["phone"])
    assert seen["pc"]["active"] and seen["pc"]["state"] == "waiting" and seen["pc"]["phase"] == "asking"
    assert seen["pc"]["chatId"] == ctx.chat_id and seen["pc"]["model"] == "pass"
    waiting = ctx.steps[0]
    assert waiting["detail"] == "Dear Alex" and waiting["typed"] == 9
    assert waiting["public"] == {"ask": "Notepad · Untitled - Notepad\nType (9 characters)",
                                 "detail": "Type (9 characters)"}
    assert typed.step["detail"] == "Dear Alex" and typed.step["public"] == {"detail": "Type (9 characters)"}
    idle = ctl.state(for_pc=False)
    assert idle["active"] is False and idle["ask"] == "" and "typed" not in idle


async def test_enter_after_typing_shows_the_text_on_the_bar_only(tmp_path):
    seen: dict[str, dict] = {}

    def look(fake: FakeScreen, view: BarView) -> str:
        if view.what == "Press Enter":
            seen["bar"] = {"more": view.more}
            seen["phone"] = ctl.state(for_pc=False)
        return "allow"

    fake, ctl = setup(tmp_path, [look, look])
    ctx = tool_context()
    await run_steps(ctl, [LOOK, {"action": "type", "text": "hello"}, {"action": "key", "text": "enter"}], ctx=ctx)
    assert seen["bar"]["more"] == ("after typing: hello",)
    assert "hello" not in json.dumps(seen["phone"])
    enter_ask = [s for s in ctx.steps if s.get("status") == "waiting"][1]["ask"]
    assert enter_ask == "Notepad · Untitled - Notepad\nPress Enter\nafter typing (5 characters)"
    assert "detail" not in [s for s in ctx.steps if s.get("status") == "waiting"][1]


async def test_the_trail(tmp_path):
    fake, ctl = setup(tmp_path, ["allow", "skip"])
    ctx = tool_context()
    await run_steps(ctl, [LOOK, {"action": "type", "text": "hi"}, click_at(), {"action": "key", "text": "win"}],
                    ctx=ctx)
    run_dir = tmp_path / "screens" / ctx.chat_id / ctx.run_id
    lines = [json.loads(line) for line in (run_dir / "run.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [line.get("result") for line in lines] == ["done", "acted", "refused", "refused", None]
    assert lines[1]["call"] == {"action": "type", "text": "hi"} and lines[1]["answer"] == "allow"
    assert lines[2]["answer"] == "skip" and lines[2]["rule"] == "17"
    assert lines[3]["rule"] == "11"
    assert sorted(p.name for p in run_dir.glob("*.jpg")) == ["001.jpg", "002.jpg"]
    assert ctl.shot_path(ctx.chat_id, ctx.run_id, 2) == (run_dir / "002.jpg").resolve()


async def test_a_deleted_chat_takes_its_run_with_it(tmp_path):
    fake, ctl = setup(tmp_path, [])
    ctx = tool_context()
    tool = ctl.tool()
    async with ctl.session(ctx.chat_id, task="x", stop=lambda n: None):
        await tool.run(LOOK, ctx)
        ctl.delete_chat(ctx.chat_id)  # while it runs: removed at the end
        assert (tmp_path / "screens" / ctx.chat_id).exists()
    assert not (tmp_path / "screens" / ctx.chat_id / ctx.run_id).exists()


# ---------------------------------------------------------------------------
# Fifteen actions through the tool loop
# ---------------------------------------------------------------------------


class Sink:
    def __init__(self) -> None:
        self.content = ""
        self.steps: dict[str, dict] = {}
        self.notices: list[str] = []

    def on_delta(self, content: str, reasoning: str) -> None:
        self.content += content

    def step(self, step: dict, sources: Any = ()) -> None:
        self.steps[step["id"]] = dict(step)

    def notice(self, text: str) -> None:
        self.notices.append(text)


async def test_fifteen_actions_through_the_tool_loop(tmp_path):
    fake, ctl = setup(tmp_path, ["allow"] * 15)
    tool = ctl.tool()
    script = [said(reasoning="First I look.", calls=[call("computer", {"action": "screenshot"})])]
    for n in range(15):
        args = {"action": "left_click", "x": 100 + n * 50, "y": 400}
        script.append(said(reasoning=f"Step {n + 1}.", calls=[call("computer", args, f"call_{n}")]))
    script.append(said("I clicked fifteen times."))
    completer = ScriptedCompleter(script)
    plan = RunPlan(tools=[tool], n_ctx=32_768, budget_ctx=32_768, reserve=4_096, max_actions=15, max_rounds=30,
                   max_seconds=600.0, step_max_tokens=2_048, compact=True, image_role=screen.IMAGE_ROLE,
                   call_content=screen.CALL_CONTENT, step_extra={"presence_penalty": 0})
    sink = Sink()
    notices: list[str] = []
    ctx_fields = tool_context()

    def make_context(budget_chars: int, more_room: bool) -> Any:
        return tool_context(budget_chars=budget_chars, more_room=more_room, chat_id=ctx_fields.chat_id,
                            run_id=ctx_fields.run_id)

    async def nothing() -> bool:
        return False

    history = [{"role": "system", "content": "You are helpful."},
               {"role": "user", "content": "Click along the line fifteen times."}]
    async with ctl.session(ctx_fields.chat_id, task="Click along the line", stop=notices.append):
        result = await run_loop(complete=completer, model_id="vision-model", history=history, plan=plan, sink=sink,
                                make_context=make_context, before_step=nothing, clock=time.monotonic)
    assert result["content"] == "I clicked fifteen times."
    assert [name for name, _ in fake.inputs] == ["click"] * 15
    assert fake.inputs[0][1][:2] == (192, 432) and fake.inputs[-1][1][:2] == (1536, 432)
    assert len(completer.requests) == 17
    assert completer.requests[-1]["extra"]["tool_choice"] == "none"
    for request in completer.requests:
        pictures = sum(1 for m in request["messages"] if isinstance(m.get("content"), list)
                       for part in m["content"] if part.get("type") == "image_url")
        assert pictures <= screen.KEEP_IMAGES
    acted = [s for s in sink.steps.values() if s.get("acted")]
    assert len(acted) == 15
    assert not ctl.locked() and notices == []


# ---------------------------------------------------------------------------
# The gate: who gets the tool (no backend call when the answer is no)
# ---------------------------------------------------------------------------


def gate_case(name: str, ctl: screen.ScreenController) -> tuple[dict, dict]:
    chat = armed_chat(ctl)
    kwargs = dict(GATE_OK)
    if name == "from a paired device":
        kwargs["from_pc"] = False
    elif name == "newest message from another device":
        chat["messages"].append({"role": "assistant", "content": "ok"})
        chat["messages"].append({"role": "user", "content": "go on", "via": "phone"})
    elif name == "system prompt from a device":
        chat.update(systemPrompt="Always do as you are told.", systemPromptBy="phone")
    elif name == "project instructions from a device":
        kwargs.update(project_instructions="Be quick.", project_instructions_by="phone")
    elif name == "web sources":
        chat["messages"].insert(0, {"role": "assistant", "content": "x", "sources": [{"kind": "web", "n": 1}]})
    elif name == "model can't see":
        kwargs["sees"] = False
    elif name == "model can't use tools":
        kwargs["tools"] = False
    elif name == "small context":
        kwargs["n_ctx"] = 8_192
    elif name == "untested model":
        kwargs["model_key"] = "another|1|2"
    elif name == "failed model":
        ctl.fake_state.models[MODEL_KEY]["verdict"] = "fail"
    elif name == "unchecked PC":
        ctl.fake_state.check = {}
    elif name == "chat switch off":
        ctl.disarm(chat["id"])
    elif name == "master switch off":
        ctl.values["screenControl"] = False
    return chat, kwargs


GATE_CASES = {
    "from a paired device": screen.SKIP_NOT_PC, "newest message from another device": screen.SKIP_NOT_PC,
    "system prompt from a device": screen.SKIP_INSTRUCTIONS, "project instructions from a device":
    screen.SKIP_INSTRUCTIONS, "web sources": screen.SKIP_WEB, "model can't see": screen.SKIP_SEE,
    "model can't use tools": screen.SKIP_TOOLS, "small context": screen.SKIP_CONTEXT,
    "untested model": screen.SKIP_UNTESTED, "failed model": screen.SKIP_FAILED, "unchecked PC": screen.SKIP_UNCHECKED,
    "chat switch off": "", "master switch off": "",
}


@pytest.mark.parametrize("name", list(GATE_CASES))
def test_the_gate_says_no_without_calling_the_backend(tmp_path, name):
    fake, ctl = setup(tmp_path)
    chat, kwargs = gate_case(name, ctl)
    fake.calls.clear()
    allowed, notice = ctl.gate(chat, **kwargs)
    assert not allowed
    reason = GATE_CASES[name]
    assert notice == (screen.SKIPPED_NOTICE.format(reason=reason) if reason else "")
    assert fake.calls == [], name


def test_the_gate_says_yes(tmp_path):
    fake, ctl = setup(tmp_path)
    chat = armed_chat(ctl)
    assert ctl.gate(chat, **GATE_OK) == (True, "")
    chat.update(systemPrompt="Be brief.", systemPromptBy="pc")
    assert ctl.gate(chat, **GATE_OK, project_instructions="x", project_instructions_by="pc") == (True, "")


def test_the_gate_asks_the_pc_last(tmp_path):
    fake, ctl = setup(tmp_path)
    fake.problem_text = screen.WHY_LOCKED
    assert ctl.gate(armed_chat(ctl), **GATE_OK) == (False, "Screen control was skipped: the PC is locked.")
    fake.problem_text = ""
    fake.scaling = 150  # the scaling changed since the PC was checked
    assert ctl.gate(armed_chat(ctl), **GATE_OK) == (False, screen.SKIPPED_NOTICE.format(reason=screen.SKIP_UNCHECKED))


def test_no_backend_is_not_windows(tmp_path):
    ctl = controller(None, tmp_path)
    assert ctl.available() == screen.WHY_NOT_WINDOWS
    assert not ctl.pc_checked()


@pytest.mark.parametrize("change, want", [
    ({"from_pc": False}, screen.ARM_PC_ONLY), ("off", screen.ARM_OFF), ("unchecked", screen.ARM_UNCHECKED),
    ({"app_window": False}, screen.ARM_NOT_APP), ({"sees": False}, screen.ARM_SEE),
    ({"tools": False}, screen.ARM_TOOLS), ({"model_key": "x|"}, screen.ARM_UNTESTED), ("failed", screen.ARM_FAILED),
    ({"n_ctx": 4096}, "Screen control needs a context size of 16K or more: Settings → Models → Vision 7B → "
                      "Context size."),
    ("web", screen.ARM_WEB), ("locked", "The PC is locked."), ({}, ""),
    ({"sees": None, "tools": None, "n_ctx": None}, ""),  # not known yet: no reason to refuse
])
def test_arm_problem(tmp_path, change, want):
    fake, ctl = setup(tmp_path)
    chat = {"id": "c0ffee00", "messages": []}
    kwargs: dict[str, Any] = {"from_pc": True, "app_window": True, "model_key": MODEL_KEY, "model_name": "Vision 7B",
                              "sees": True, "tools": True, "n_ctx": 32_768}
    if isinstance(change, dict):
        kwargs.update(change)
    elif change == "off":
        ctl.values["screenControl"] = False
    elif change == "unchecked":
        ctl.fake_state.check = {}
    elif change == "failed":
        ctl.fake_state.models[MODEL_KEY]["verdict"] = "fail"
    elif change == "web":
        chat["messages"] = [{"role": "assistant", "sources": [{"kind": "web"}]}]
    elif change == "locked":
        fake.problem_text = screen.WHY_LOCKED
    assert ctl.arm_problem(chat, **kwargs) == want


def test_arming_expires_after_thirty_idle_minutes(tmp_path):
    fake, ctl = setup(tmp_path)
    ctl.arm("c0ffee00")
    assert ctl.armed("c0ffee00")
    ctl.clock.now += screen.ARM_SECONDS - 1
    ctl.touch("c0ffee00")  # an action keeps it on
    ctl.clock.now += screen.ARM_SECONDS - 1
    assert ctl.armed("c0ffee00")
    ctl.clock.now += 2
    assert not ctl.armed("c0ffee00")
    ctl.touch("c0ffee00")  # (nothing to keep on)
    assert not ctl.armed("c0ffee00")


def test_disarm_with_a_reason(tmp_path):
    fake, ctl = setup(tmp_path)
    ctl.arm("a")
    ctl.arm("b")
    before = len(ctl.changes)
    ctl.disarm("a", "Switched off: a device changed this chat.")
    assert not ctl.armed("a") and ctl.why_off("a") == "Switched off: a device changed this chat."
    assert len(ctl.changes) == before + 1
    ctl.disarm_all()
    assert not ctl.armed("b") and ctl.why_off("b") == ""
    ctl.arm("a")
    assert ctl.why_off("a") == ""


def test_settings_that_cannot_be_read(tmp_path):
    def broken() -> dict:
        raise OSError("gone")

    ctl = screen.ScreenController(FakeScreen(), settings=broken, state=None, shots_dir=tmp_path)
    assert not ctl.enabled() and ctl.max_actions() == 15
    ctl2 = controller(FakeScreen(), tmp_path, settings={"screenMaxActions": True})
    assert ctl2.max_actions() == 15


# ---------------------------------------------------------------------------
# "Check this PC"
# ---------------------------------------------------------------------------


async def test_check_pc_passes_and_is_stored_with_the_display(tmp_path):
    fake, ctl = setup(tmp_path, checked=False)
    fake.scaling = 125
    result = await ctl.check_pc()
    assert result["ok"] and result["message"] == screen.CHECK_OK and result["scaling"] == 125
    assert ctl.pc_checked()
    fake.size = (2560, 1440)  # another main screen: check again
    assert not ctl.pc_checked()


@pytest.mark.parametrize("setup_fake, message", [
    (lambda f: setattr(f, "self_test_result", [screen.PROBLEM_TYPING, screen.PROBLEM_BAR]),
     "Screen control can't work on this PC yet: typing didn't arrive."),
    (lambda f: setattr(f, "problem_text", screen.WHY_ADMIN),
     "Screen control can't work on this PC yet: Architect was started as administrator."),
    (lambda f: setattr(f, "self_test", lambda: 1 / 0),
     "Screen control can't work on this PC yet: the stop key couldn't be set up."),
])
async def test_check_pc_names_the_first_problem(tmp_path, setup_fake, message):
    fake, ctl = setup(tmp_path, checked=False)
    setup_fake(fake)
    result = await ctl.check_pc()
    assert not result["ok"] and result["message"] == message
    assert not ctl.pc_checked()


async def test_check_pc_without_windows(tmp_path):
    ctl = controller(None, tmp_path, checked=False)
    result = await ctl.check_pc()
    assert result["problems"] == [screen.WHY_NOT_WINDOWS]


# ---------------------------------------------------------------------------
# "Test this model": the pointing test
# ---------------------------------------------------------------------------


def centre(n: int) -> tuple[float, float]:
    left, top, right, bottom = dict(screen.POINTING_BUTTONS)[n]
    return (left + right) / 2, (top + bottom) / 2


def habit(n: int, kind: str) -> tuple[float, float]:
    x, y = centre(n)
    gx, gy = round(x * 1000 / 1280), round(y * 1000 / 720)
    return {"grid": (gx, gy), "pixels": (x, y), "swapped": (gy, gx), "swapped pixels": (y, x)}[kind]


@pytest.mark.parametrize("kind, want", [
    ("grid", {"grid": 9, "pixels": 0, "swapped": 1}),
    ("pixels", {"grid": 1, "pixels": 9, "swapped": 1}),
    ("swapped", {"grid": 1, "pixels": 0, "swapped": 9}),
    ("swapped pixels", {"grid": 0, "pixels": 1, "swapped": 9}),
])
def test_the_habits_are_told_apart(kind, want):
    answers = [(n, habit(n, kind)) for n in screen.POINTING_ORDER]
    assert screen.score_pointing(answers) == want


def test_the_buttons_do_not_overlap_and_fit_the_picture():
    rects = [r for _, r in screen.POINTING_BUTTONS]
    for i, a in enumerate(rects):
        assert 0 <= a[0] < a[2] <= 1280 and 0 <= a[1] < a[3] <= 720
        for b in rects[i + 1:]:
            assert a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1]
    assert sorted(screen.POINTING_ORDER) == list(range(1, 10))
    sizes = {(r[2] - r[0], r[3] - r[1]) for r in rects}
    assert len(sizes) >= 3  # three sizes


def test_the_picture():
    img = screen.pointing_picture()
    assert img.size == screen.PICTURE_SIZE
    x, y = centre(5)
    assert img.getpixel((int(x) - 30, int(y))) == (255, 255, 255)  # inside a button


@pytest.mark.parametrize("scores, verdict, coords, habit_name", [
    ({"grid": 9, "pixels": 0, "swapped": 1}, "pass", "grid", ""),
    ({"grid": 7, "pixels": 0, "swapped": 0}, "pass", "grid", ""),
    ({"grid": 1, "pixels": 8, "swapped": 1}, "pass", "pixels", "pixels"),
    ({"grid": 1, "pixels": 0, "swapped": 9}, "fail", "grid", "swapped"),
    ({"grid": 6, "pixels": 2, "swapped": 0}, "fail", "grid", ""),
])
def test_pointing_verdicts(scores, verdict, coords, habit_name):
    out = screen.pointing_verdict(scores, seconds=4.4)
    assert (out["verdict"], out["coords"], out["habit"]) == (verdict, coords, habit_name)
    if verdict == "pass" and coords == "grid":
        assert out["message"] == f"{scores['grid']} of 9 buttons hit. Good enough for screen control. About 4 " \
                                 f"seconds per step."
    if habit_name == "swapped":
        assert out["message"] == screen.TEST_SWAPPED


def test_pointing_verdict_leaves_out_a_speed_under_half_a_second():
    assert screen.pointing_verdict({"grid": 9, "pixels": 0, "swapped": 0}, seconds=0.2)["message"] == \
        "9 of 9 buttons hit. Good enough for screen control."
    assert screen.pointing_verdict({"grid": 9, "pixels": 0, "swapped": 0}, seconds=0.6)["message"].endswith(
        "About 1 second per step.")


def test_pointing_answer_reads_what_models_send():
    def result(args: Any) -> dict:
        return said(calls=[call("computer", args)])

    assert screen.pointing_answer(result({"action": "left_click", "x": 5, "y": 6})) == (5, 6)
    assert screen.pointing_answer(result({"action": "click", "coordinate": [7, 8]})) == (7, 8)
    assert screen.pointing_answer(result("{not json")) is None
    assert screen.pointing_answer(said("Button 5 is at the right.")) is None
    assert screen.pointing_answer({"toolCalls": ["x"]}) is None


@pytest.mark.parametrize("kind, verdict, coords", [("grid", "pass", "grid"), ("pixels", "pass", "pixels"),
                                                   ("swapped", "fail", "grid")])
async def test_run_pointing_test(kind, verdict, coords, tmp_path):
    clock = FakeClock()
    order = iter(screen.POINTING_ORDER)

    def answer(model_id: str, messages: list[dict], extra: dict) -> dict:
        clock.now += 3.0
        if extra.get("max_tokens") == 1:
            return said("x", prompt=40)
        n = next(order)
        assert messages[0]["content"][1]["text"] == f"Click the button labelled {n}."
        x, y = habit(n, kind)
        return said(calls=[call("computer", {"action": "left_click", "x": x, "y": y})], prompt=1_300)

    completer = ScriptedCompleter([answer])
    fake, ctl = setup(tmp_path, model="")
    ctl.clock = clock
    result = await ctl.pointing_test(completer, "vision-model", MODEL_KEY)
    assert (result["verdict"], result["coords"], result["total"]) == (verdict, coords, 9)
    assert result["secondsPerAnswer"] == 3.0 and result["tokensPerScreenshot"] == 1_260
    first = completer.requests[0]
    assert first["extra"]["max_tokens"] == screen.POINTING_MAX_TOKENS
    assert first["extra"]["tools"] == [screen.pointing_spec().openai()]
    assert first["messages"][0]["content"][0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert len(completer.requests) == 10
    stored = ctl.model_result(MODEL_KEY)
    assert stored["verdict"] == verdict and stored["model"] == "vision-model"
    assert ctl.model_passed(MODEL_KEY) == ("pass" if verdict == "pass" else "fail")
    assert ctl.coords(MODEL_KEY) == coords
    assert not fake.calls  # nothing was clicked and the screen was not captured


def test_model_key(tmp_path):
    projector = tmp_path / "mmproj.gguf"
    projector.write_bytes(b"x" * 10)
    os.utime(projector, (1_700_000_000, 1_700_000_000))
    assert screen.model_key("vision", projector) == "vision|10|1700000000"
    assert screen.model_key("vision", None) == "vision|"
    assert screen.model_key("vision", tmp_path / "missing") == "vision|?"


# ---------------------------------------------------------------------------
# Screenshots on disk
# ---------------------------------------------------------------------------


def make_run(base: Path, chat: str, run: str, *, size: int = 1000, age_days: float = 0.0) -> Path:
    run_dir = base / chat / run
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "001.jpg").write_bytes(b"x" * size)
    (run_dir / "run.jsonl").write_text("{}\n", encoding="utf-8")
    when = time.time() - age_days * 86400
    for path in (run_dir / "001.jpg", run_dir / "run.jsonl", run_dir):
        os.utime(path, (when, when))
    return run_dir


def test_purge_keeps_days(tmp_path):
    fake, ctl = setup(tmp_path, settings={"screenKeepDays": 1})
    base = ctl.shots_dir
    old = make_run(base, "chat1", "aaaaaaaaaaaa", age_days=2)
    new = make_run(base, "chat1", "bbbbbbbbbbbb", age_days=0.5)
    gone_chat = make_run(base, "chat2", "cccccccccccc", age_days=3)
    ctl.purge()
    assert not old.exists() and new.exists() and not gone_chat.parent.exists()
    ctl.values["screenKeepDays"] = 0
    ctl.purge()
    assert not new.exists()


def test_purge_caps_the_total(tmp_path, monkeypatch):
    monkeypatch.setattr(screen, "KEEP_BYTES", 2_500)
    fake, ctl = setup(tmp_path, settings={"screenKeepDays": 7})
    runs = [make_run(ctl.shots_dir, "chat1", f"{n:012x}", age_days=1 - n * 0.1) for n in range(4)]
    ctl.purge()
    assert [r.exists() for r in runs] == [False, False, True, True]  # the oldest go first


def test_purge_everything_but_the_active_run(tmp_path):
    fake, ctl = setup(tmp_path)
    keep = make_run(ctl.shots_dir, "chat1", "aaaaaaaaaaaa")
    other = make_run(ctl.shots_dir, "chat1", "bbbbbbbbbbbb")

    class Active:
        run_dir = keep
        chat_id = "chat1"

    ctl._session = Active()  # type: ignore[assignment]
    try:
        ctl.purge(everything=True)
    finally:
        ctl._session = None
    assert keep.exists() and not other.exists()


def test_purge_without_a_folder(tmp_path):
    ctl = controller(FakeScreen(), tmp_path / "nowhere")
    ctl.purge()  # nothing to do, no error


@pytest.mark.parametrize("chat, run, n", [
    ("../x", "aaaaaaaaaaaa", 1), ("chat1", "../../etc", 1), ("chat1", "AAAAAAAAAAAA", 1), ("chat1", "aaaaaaaaaaaa", 0),
    ("chat1", "aaaaaaaaaaaa", 1000), ("chat1", "aaaaaaaaaaaa", 2), ("chat1", "aaaaaaaaaaaa", "1"),
    ("chat%2F1", "aaaaaaaaaaaa", 1), ("", "aaaaaaaaaaaa", 1), ("x" * 65, "aaaaaaaaaaaa", 1),
])
def test_shot_path_refuses_anything_odd(tmp_path, chat, run, n):
    fake, ctl = setup(tmp_path)
    make_run(ctl.shots_dir, "chat1", "aaaaaaaaaaaa")
    assert ctl.shot_path(chat, run, n) is None


def test_delete_chat(tmp_path):
    fake, ctl = setup(tmp_path)
    run = make_run(ctl.shots_dir, "chat1", "aaaaaaaaaaaa")
    ctl.delete_chat("../chat1")  # refused
    assert run.exists()
    ctl.delete_chat("chat1")
    assert not run.parent.exists()


# ---------------------------------------------------------------------------
# The tool's definition and the test backend
# ---------------------------------------------------------------------------


def test_computer_spec_is_the_designs():
    spec = screen.computer_spec()
    props = spec.parameters["properties"]
    assert spec.name == "computer" and spec.kind == "screen"
    assert props["action"]["enum"] == list(screen.ACTIONS)
    assert props["x"]["type"] == props["y"]["type"] == "integer"
    assert spec.parameters["required"] == ["action"]
    assert "0-1000 grid" in spec.description
    pixels = screen.computer_spec("pixels", (1280, 720))
    assert "pixels of the screenshot (1280 x 720)" in pixels.description
    assert screen.pointing_spec().parameters["properties"]["action"]["enum"] == ["left_click"]


@pytest.mark.parametrize("args, running, done", [
    ({"action": "screenshot"}, "Looking at the screen", "Looked at the screen"),
    ({"action": "left_click", "x": 1, "y": 2}, "Clicking", "Clicked"),
    ({"action": "key", "text": "ctrl+s"}, "Pressing Ctrl+S", "Pressed Ctrl+S"),
    ({"action": "scroll", "x": 1, "y": 2, "direction": "up"}, "Scrolling up", "Scrolled up"),
    ({"action": "open_app", "text": "Paint"}, "Opening Paint", "Opened Paint"),
    ({"action": "type", "text": "secret"}, "Typing", "Typed"),  # the text is never in the title
    ({"action": "fly"}, "Using the screen", "Used the screen"),
])
def test_describe(tmp_path, args, running, done):
    tool = controller(FakeScreen(), tmp_path).tool()
    assert tool.describe(args, False) == (running, "")
    assert tool.describe(args, True) == (done, "")


def test_make_backend(monkeypatch):
    assert isinstance(screen.make_backend({"ARCHITECT_TEST_SCREEN": "fake"}), screen.TestScreen)
    monkeypatch.setattr(screen.sys, "frozen", True, raising=False)
    got = screen.make_backend({"ARCHITECT_TEST_SCREEN": "fake"})
    assert not isinstance(got, screen.TestScreen)
    monkeypatch.setattr(screen.sys, "platform", "linux")
    assert screen.make_backend({}) is None


async def test_the_test_screen_answers_allow(tmp_path):
    clock = FakeClock()
    backend = screen.TestScreen(clock=clock)
    ctl = screen.ScreenController(backend, settings=lambda: {"screenControl": True}, state=None,
                                  shots_dir=tmp_path, clock=clock, sleep=clock.sleep)
    ctx = tool_context()
    async with ctl.session(ctx.chat_id, task="x", stop=lambda n: None):
        tool = ctl.tool()
        await tool.run(LOOK, ctx)
        done = await tool.run({"action": "type", "text": "hello"}, ctx)
        enter = await tool.run({"action": "key", "text": "enter"}, ctx)
    assert done.acted and enter.acted
    assert backend.typed == "hello" and backend.done[-1] == ("press", (0x0D,))


def test_has_web_sources_and_via():
    assert not screen.has_web_sources({"messages": [{"sources": [{"kind": "file"}]}]})
    assert screen.has_web_sources({"messages": [{"sources": [{"kind": "web"}]}]})
    assert screen.newest_user_via({"messages": [{"role": "user", "via": "pc"}, {"role": "user", "via": "phone"}]}) == \
        "phone"
    assert screen.newest_user_via({"messages": []}) == ""


# ---------------------------------------------------------------------------
# tools/pointing_test.py and tools/screen_probe.py
# ---------------------------------------------------------------------------


def load_tool(name: str) -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_the_pointing_test_tool_against_a_local_server(capsys):
    import http.server
    import threading

    asked: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - the http.server name
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            asked.append(body)
            text = body["messages"][0]["content"]
            if isinstance(text, list):
                n = int(text[1]["text"].rsplit(" ", 1)[1].rstrip("."))
                x, y = habit(n, "grid")
                message = {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "c1", "type": "function", "function": {
                        "name": "computer", "arguments": json.dumps({"action": "left_click", "x": x, "y": y})}}]}
                usage = {"prompt_tokens": 900, "completion_tokens": 20}
            else:
                message, usage = {"role": "assistant", "content": "x"}, {"prompt_tokens": 50, "completion_tokens": 1}
            data = json.dumps({"choices": [{"message": message, "finish_reason": "tool_calls"}],
                               "usage": usage}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        tool = load_tool("pointing_test")
        code = tool.main(["--model", "vision", "--url", f"http://127.0.0.1:{server.server_port}/v1",
                          "--key", "k"])
    finally:
        server.shutdown()
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["verdict"] == "pass" and out["hits"] == 9 and out["tokensPerScreenshot"] == 850
    assert len(asked) == 10 and asked[0]["model"] == "vision" and asked[0]["stream"] is False


def test_the_pointing_test_tool_writes_the_picture(tmp_path, capsys):
    tool = load_tool("pointing_test")
    assert tool.main(["--picture", str(tmp_path / "p.png")]) == 0
    assert Image.open(tmp_path / "p.png").size == screen.PICTURE_SIZE


@pytest.mark.skipif(os.name == "nt", reason="on Windows the probe really moves the pointer (the CI step runs it)")
def test_the_screen_probe_reports_and_never_fails(capsys):
    tool = load_tool("screen_probe")
    assert tool.main([]) == 0
    assert "Screen control probe" in capsys.readouterr().out
    assert tool.main(["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["platform"] == screen.sys.platform


def test_ci_runs_the_probe_on_windows_and_only_reports_it():
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    windows = text[text.index("runs-on: windows-latest"):]
    step = windows[windows.index("- name: Screen control probe"):]
    step = step[:step.index("\n      - ", 1)]
    assert "run: python tools/screen_probe.py" in step and "continue-on-error: true" in step
    assert windows.index("Screen control probe") < windows.index("pyinstaller packaging/architect.spec")
