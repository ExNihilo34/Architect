"""A stand-in for the Windows side of screen control, for tests that run without a desktop.

* ``FakeScreen`` is a ``screen.ScreenBackend``: it serves drawn screenshots of the windows it was
  given, records every call, and lets a test script what happens: the answers on the bar
  (``answers``), the windows and the active one, a password box, a dead heartbeat, failed hook
  probes, a screen that changes under the click between the question and the action, "the
  person pressed Esc after input 2", a key or a pointer move by the person, a stop in the middle
  of a typing batch.
* ``FakeClock`` is the controller's clock and sleep: sleeping moves the clock on at once, so a
  60-second question or a two-minute pause takes no real time.
* ``controller`` builds a ``ScreenController`` around a fake, with a PC check and a passed
  pointing test already stored, and ``armed_chat`` a chat that may get the tool.

Nothing here touches a real screen, mouse or keyboard.
"""

from __future__ import annotations

import asyncio
import math
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from architect import screen
from architect.screen import BarView, Grab, ScreenController, ScreenError, WindowInfo

SIZE = (1920, 1080)
NOTEPAD = WindowInfo(hwnd=101, title="Untitled - Notepad", exe="notepad", cls="Notepad", rect=(320, 160, 1600, 900))
DESKTOP = WindowInfo(hwnd=1, title="", exe="explorer", cls="Progman", rect=(0, 0, *SIZE), desktop=True)
INPUTS = ("click", "type_text", "press", "scroll", "open_app")


class FakeClock:
    """A clock that only moves when somebody sleeps (or a test moves it)."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += max(0.0, float(seconds))
        await asyncio.sleep(0)


class FakeScreen:
    """A scriptable ``ScreenBackend``.

    ``answers``: what the person does with each question or pause on the bar, in order (when
    they run out, nobody answers). An entry is ``"allow"`` (F8, held long enough when the
    question is risky), ``"skip"`` (F9), ``"mouse"`` (the Allow button: the pointer goes to the
    bar first), ``"early"`` (F8 at once, before 0.4 s, and nothing else), ``"injected"`` (an
    F8 that a program sent), ``"repeat"`` (F8's auto-repeat only), ``"short"`` (F8 let go after
    half a second), ``None`` (no answer), or a callable ``(fake, view) -> one of those`` (it may
    change the fake first).

    ``calls`` keeps every call as ``(name, args)``; ``inputs`` only the input that was really
    sent (never while halted). ``esc_after``: the person presses Esc right after that many
    inputs. ``stop_in_batch``: Esc arrives while the typing batch with this number (from 1) is
    being sent. ``probes``: the hook probe's answers, in order (then True)."""

    def __init__(self, size: tuple[int, int] = SIZE, *, clock: Callable[[], float] | None = None,
                 windows: Sequence[WindowInfo] | None = None, answers: Sequence[Any] = ()) -> None:
        self.size = size
        self.clock = clock or (lambda: 0.0)
        self.windows_list: list[WindowInfo] = list(windows) if windows is not None else [NOTEPAD, DESKTOP]
        self.fg: WindowInfo = self.windows_list[0]
        self.answers: list[Any] = list(answers)
        self.calls: list[tuple[str, tuple]] = []
        self.inputs: list[tuple[str, tuple]] = []
        self.views: list[BarView] = []
        self.order: list[str] = []  # start, halt, finish and the inputs, in the order they happened
        self.problem_text = ""
        self.scaling = 100
        self.password = False
        self.desktop_is_ok = True
        self.heartbeat = 0.0
        self.probes: list[bool] = []
        self.esc_after: int | None = None
        self.stop_in_batch: int | None = None
        self.start_error = ""
        self.self_test_result: list[str] = []
        self.apps_map = {"Notepad": r"C:\Windows\System32\notepad.exe", "Paint": r"C:\Windows\System32\mspaint.exe",
                         "Command Prompt": r"C:\Windows\System32\cmd.exe"}
        self.names = ["my-pc"]
        self.typed = ""
        self.frame = 0  # changes the picture after every input, so "the screen changed"
        self.changes = True  # False: the screen never changes (loop detection)
        self.black = False  # the capture is all black (a protected window, the lock screen)
        self.repaint_at: tuple[int, int] | None = None  # the next capture differs around this point
        self.cursor_at = (size[0] // 2, size[1] // 2)
        self.halted = True
        self.started = False
        self.finished = 0
        self.batches = 0
        self.answered = 0  # the last question that got its answer
        self._callbacks: tuple[Callable[..., None], ...] | None = None
        self._lock = threading.Lock()

    # -- recording ---------------------------------------------------------------------------

    def _rec(self, name: str, *args: Any) -> None:
        with self._lock:
            self.calls.append((name, args))

    def names_called(self) -> list[str]:
        return [name for name, _ in self.calls]

    def _input(self, name: str, *args: Any) -> None:
        self._rec(name, *args)
        if self.halted:
            raise ScreenError("Screen control was stopped.")
        self.inputs.append((name, args))
        self.order.append(name)
        if self.changes:
            self.frame += 1
        if self.esc_after is not None and len(self.inputs) >= self.esc_after:
            self.esc_after = None
            self.press_esc()

    # -- what the person does ----------------------------------------------------------------

    def press_esc(self) -> None:
        if self._callbacks is not None:
            self.halted = True
            self._callbacks[0]("esc")

    def user_key(self) -> None:
        if self._callbacks is not None:
            self._callbacks[1]()

    def answer(self, key: str, down: bool, *, physical: bool = True, repeat: bool = False,
               at: float | None = None) -> None:
        if self._callbacks is not None:
            self._callbacks[2](key, down, physical, repeat, self.clock() if at is None else at)

    # -- ScreenBackend -----------------------------------------------------------------------

    def problem(self) -> str:
        self._rec("problem")
        return self.problem_text

    def display(self) -> tuple[int, int, int]:
        self._rec("display")
        return self.scaling, self.size[0], self.size[1]

    def init_worker(self) -> None:
        self._rec("init_worker")

    def start(self, on_stop: Callable[[str], None], on_user: Callable[[], None],
              on_answer: Callable[[str, bool, bool, bool, float], None]) -> None:
        self._rec("start")
        if self.start_error:
            raise ScreenError(self.start_error)
        self._callbacks = (on_stop, on_user, on_answer)
        self.halted = False
        self.started = True
        self.order.append("start")

    def halt(self) -> None:
        self._rec("halt")
        self.halted = True
        self.order.append("halt")

    def finish(self) -> None:
        self._rec("finish")
        self.halted = True
        self.started = False
        self.finished += 1
        self._callbacks = None
        self.order.append("finish")

    def heartbeat_age(self) -> float:
        return self.heartbeat if self.started else math.inf

    def probe_hook(self) -> bool:
        self._rec("probe_hook")
        return self.probes.pop(0) if self.probes else True

    def windows(self) -> list[WindowInfo]:
        self._rec("windows")
        return list(self.windows_list)

    def capture(self) -> Grab:
        self._rec("capture")
        return Grab(self.picture(), (0, 0, *self.size))

    def picture(self) -> Image.Image:
        """The screen as it is now: every window a plain colour by its handle, front to back."""
        if self.black:
            return Image.new("RGB", self.size, (0, 0, 0))
        img = Image.new("RGB", self.size, (40, 80, 100))
        draw = ImageDraw.Draw(img)
        for win in reversed(self.windows_list):
            if win.desktop:
                continue
            left, top, right, bottom = win.rect
            shade = (win.hwnd * 53) % 200 + 40
            draw.rectangle((left, top, right - 1, bottom - 1), fill=(240, shade, 255 - shade))
        # Something that changes with every input (enough for "the screen changed"): a band
        # along the bottom, dark and light in turn.
        shade = 30 if self.frame % 2 else 220
        draw.rectangle((0, self.size[1] - 180, self.size[0] - 1, self.size[1] - 1), fill=(shade, shade, shade))
        if self.repaint_at is not None:
            x, y = self.repaint_at
            draw.rectangle((x - 60, y - 60, x + 60, y + 60), fill=(255, 255, 0))
        return img

    def window_at(self, x: int, y: int) -> WindowInfo:
        self._rec("window_at", x, y)
        for win in self.windows_list:
            left, top, right, bottom = win.rect
            if left <= x < right and top <= y < bottom:
                return win
        return DESKTOP

    def foreground(self) -> WindowInfo:
        self._rec("foreground")
        return self.fg

    def focus_is_password(self) -> bool:
        self._rec("focus_is_password")
        return self.password

    def desktop_ok(self) -> bool:
        self._rec("desktop_ok")
        return self.desktop_is_ok

    def cursor(self) -> tuple[int, int]:
        self._rec("cursor")
        return self.cursor_at

    def set_cursor(self, x: int, y: int) -> None:
        self._rec("set_cursor", x, y)
        self.cursor_at = (x, y)

    def click(self, x: int, y: int, button: str, count: int) -> None:
        self._input("click", x, y, button, count)
        self.cursor_at = (x, y)

    def type_text(self, text: str, stop: threading.Event) -> None:
        self.batches += 1
        if self.stop_in_batch is not None and self.batches == self.stop_in_batch:
            self._input("type_text", text)
            self.typed += text
            self.press_esc()  # (the hook's Esc arrives while this batch is being sent)
            return
        if stop.is_set():
            self._rec("type_text", text)
            raise ScreenError("Screen control was stopped.")
        self._input("type_text", text)
        self.typed += text

    def press(self, keys: list[int]) -> None:
        self._input("press", tuple(keys))

    def scroll(self, x: int, y: int, notches: int) -> None:
        self._input("scroll", x, y, notches)
        self.cursor_at = (x, y)

    def apps(self) -> dict[str, str]:
        self._rec("apps")
        return dict(self.apps_map)

    def open_app(self, path: str) -> None:
        self._input("open_app", path)
        opened = WindowInfo(hwnd=500 + len(self.inputs), title="Untitled - Paint", exe="mspaint", cls="MSPaintApp",
                            rect=(200, 100, 1700, 950))
        self.windows_list.insert(0, opened)
        self.fg = opened

    def show(self, view: BarView) -> None:
        self._rec("show", view.phase)
        self.views.append(view)
        if view.phase in ("asking", "paused") and view.question != self.answered:
            self.answered = view.question
            entry = self.answers.pop(0) if self.answers else None
            if callable(entry):
                entry = entry(self, view)
            self._give(entry, view)

    def _give(self, entry: Any, view: BarView) -> None:
        now = self.clock()
        if entry is None:
            return
        risky = view.risky
        up_at = now + (1.6 if risky else 0.6)
        if entry == "allow":
            self.answer("allow", True, at=now + 0.5)
            self.answer("allow", False, at=up_at)
        elif entry == "skip":
            self.answer("skip", True, at=now + 0.5)
            self.answer("skip", False, at=now + 0.6)
        elif entry == "mouse":
            left, top, right, bottom = self.bar_rect()
            self.cursor_at = ((left + right) // 2, (top + bottom) // 2)
            self.answer("allow", True, at=now + 0.5)
            self.answer("allow", False, at=up_at)
        elif entry == "early":
            self.answer("allow", True, at=now + 0.1)
            self.answer("allow", False, at=now + 0.2)
        elif entry == "injected":
            self.answer("allow", True, physical=False, at=now + 0.5)
            self.answer("allow", False, physical=False, at=up_at)
        elif entry == "repeat":
            self.answer("allow", True, repeat=True, at=now + 0.5)
        elif entry == "short":
            self.answer("allow", True, at=now + 0.5)
            self.answer("allow", False, at=now + 1.0)
        else:
            raise ValueError(f"unknown answer {entry!r}")

    def bar_rect(self) -> tuple[int, int, int, int]:
        w, h = self.size
        return (w // 2 - 300, h - 100, w // 2 + 300, h - 60)

    def own_names(self) -> list[str]:
        self._rec("own_names")
        return list(self.names)

    def self_test(self) -> list[str]:
        self._rec("self_test")
        return list(self.self_test_result)


class FakeState:
    """``config.ToolState``'s screen part, in memory."""

    def __init__(self) -> None:
        self.check: dict = {}
        self.models: dict[str, dict] = {}

    def screen_check(self) -> dict:
        return dict(self.check)

    def set_screen_check(self, result: dict) -> None:
        self.check = dict(result)

    def screen_model(self, key: str) -> dict | None:
        return self.models.get(key)

    def set_screen_model(self, key: str, result: dict) -> None:
        self.models[key] = dict(result)


MODEL_KEY = "vision-model|1234|5678"


def controller(fake: FakeScreen | None, tmp_path: Path, *, settings: dict | None = None, checked: bool = True,
               model: str = "pass", coords: str = "grid", clock: FakeClock | None = None,
               names: Sequence[str] = ("my-pc.tail1234.ts.net", "100.101.102.103"),
               ports: Sequence[int] = (8686, 8687)) -> ScreenController:
    """A controller around ``fake`` with screen control switched on, "Check this PC" passed at
    the fake's display, and the pointing test of ``MODEL_KEY`` stored as ``model`` ("pass",
    "fail", or "" for none). ``ctl.clock`` is a ``FakeClock``; ``ctl.changes`` counts status
    changes."""
    clock = clock or FakeClock()
    if fake is not None:
        fake.clock = clock
    state = FakeState()
    if checked and fake is not None:
        state.check = {"ok": True, "problems": [], "scaling": fake.scaling, "width": fake.size[0],
                       "height": fake.size[1]}
    if model:
        state.models[MODEL_KEY] = {"verdict": model, "coords": coords, "hits": 9 if model == "pass" else 2}
    values = {"screenControl": True, "screenMaxActions": 15, "screenKeepDays": 1, **(settings or {})}
    changes: list[int] = []
    ctl = ScreenController(fake, settings=lambda: values, state=state, shots_dir=tmp_path / "screens",
                           on_change=lambda: changes.append(1), names=lambda: list(names), ports=lambda: list(ports),
                           clock=clock, sleep=clock.sleep)
    ctl.values = values  # type: ignore[attr-defined]
    ctl.changes = changes  # type: ignore[attr-defined]
    ctl.fake_state = state  # type: ignore[attr-defined]
    return ctl


def armed_chat(ctl: ScreenController, chat_id: str = "c0ffee00", **fields: Any) -> dict:
    """A chat whose newest message was sent from the PC, with screen control switched on."""
    chat = {"id": chat_id, "messages": [{"role": "user", "content": "Open Notepad and type hello.", "via": "pc"}]}
    chat.update(fields)
    ctl.arm(chat_id)
    return chat


GATE_OK = {"from_pc": True, "model_key": MODEL_KEY, "sees": True, "tools": True, "n_ctx": 32_768}


__all__ = ["DESKTOP", "GATE_OK", "INPUTS", "MODEL_KEY", "NOTEPAD", "SIZE", "FakeClock", "FakeScreen", "FakeState",
           "armed_chat", "controller", "screen"]
