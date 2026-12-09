"""Tests for architect.tray: menu description, pystray conversion, icon image,
thread safety, and run()/stop() without a desktop."""

from __future__ import annotations

import io
import random
import struct
import sys
import threading
import time
import types
from pathlib import Path

import pytest
from PIL import Image

from architect import tray as tray_mod
from architect.tray import (
    MAX_MENU_MODELS,
    MAX_TOOLTIP,
    MenuEntry,
    Tray,
    TrayCallbacks,
    build_menu,
    default_icon_image,
    load_icon_image,
    normalize_models,
    to_pystray,
)

EXPECTED_TOP = ["Open Architect", "Model", "Unload model (free GPU)", "-", "Connect iPhone…",
                "Open classic Llama Chat", "Settings…", "-", tray_mod.TEXT_START_AT_LOGIN, "Quit Architect"]


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self._lock = threading.Lock()

    def cb(self, name: str):
        def f(*args):
            with self._lock:
                self.calls.append((name, *args))
        return f


@pytest.fixture
def rec() -> Recorder:
    return Recorder()


@pytest.fixture
def callbacks(rec: Recorder) -> TrayCallbacks:
    return TrayCallbacks(
        on_open=rec.cb("open"), on_pair=rec.cb("pair"), on_classic=rec.cb("classic"),
        on_settings=rec.cb("settings"), on_unload=rec.cb("unload"), on_quit=rec.cb("quit"),
        on_select_model=rec.cb("select"), on_toggle_start_at_login=rec.cb("toggle"))


def texts(entries) -> list[str]:
    return ["-" if e.separator else e.text for e in entries]


def wait_for(cond, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not reached in time")


# ---------------------------------------------------------------------------
# Fake pystray (records what Tray asks for; mimics pystray's run/stop rules)
# ---------------------------------------------------------------------------


class FakeMenuItem:
    def __init__(self, text, action, checked=None, radio=False, default=False, visible=True, enabled=True):
        self.text = text
        self.action = action
        self.checked_fn = checked
        self.radio = radio
        self.default = default
        self.enabled = enabled

    @property
    def checked(self):
        return None if self.checked_fn is None else self.checked_fn(self)

    @property
    def submenu(self):
        return self.action if isinstance(self.action, FakeMenu) else None


class FakeMenu:
    SEPARATOR = object()

    def __init__(self, *items):
        self._items = items

    @property
    def items(self):
        if len(self._items) == 1 and callable(self._items[0]) and not isinstance(self._items[0], FakeMenuItem):
            return tuple(self._items[0]())
        return self._items


class FakeIcon:
    instances: list[FakeIcon] = []

    def __init__(self, name, icon=None, title=None, menu=None):
        self.name = name
        self.icon = icon
        self.title = title
        self.menu = menu
        self.visible = False
        self.running = False
        self.native_updates = 0
        self.snapshots: list[tuple] = []
        self._stopped = threading.Event()
        FakeIcon.instances.append(self)

    def _update_menu(self):  # the "native" rebuild pystray backends implement
        self.native_updates += 1
        self.snapshots.append(tuple(self.menu.items))

    def update_menu(self):
        self._update_menu()

    def run(self, setup=None):
        self.running = True
        t = threading.Thread(target=setup, args=(self,))
        t.start()
        self._stopped.wait(20)
        self.running = False
        t.join(5)

    def stop(self):
        if self.running:  # like pystray: stop() before the loop runs does nothing
            self._stopped.set()


def fake_pystray_module(icon_cls=FakeIcon):
    return types.SimpleNamespace(Icon=icon_cls, Menu=FakeMenu, MenuItem=FakeMenuItem)


@pytest.fixture
def fake_pystray(monkeypatch):
    FakeIcon.instances.clear()
    mod = fake_pystray_module()
    monkeypatch.setattr(tray_mod, "_load_pystray", lambda: mod)
    return mod


@pytest.fixture
def real_pystray(monkeypatch):
    """The real pystray package with its 'dummy' backend (no display needed)."""
    for name in [n for n in sys.modules if n == "pystray" or n.startswith("pystray.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setenv("PYSTRAY_BACKEND", "dummy")
    try:
        import pystray
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"pystray not importable: {e}")
    yield pystray
    for name in [n for n in sys.modules if n == "pystray" or n.startswith("pystray.")]:
        del sys.modules[name]


def start_run(tray: Tray) -> threading.Thread:
    th = threading.Thread(target=tray.run, daemon=True)
    th.start()
    return th


# ---------------------------------------------------------------------------
# build_menu (pure)
# ---------------------------------------------------------------------------


def test_menu_layout_matches_spec(callbacks):
    entries = build_menu([("a", "Alpha", False), ("b", "Beta", True)], True, callbacks)
    assert texts(entries) == EXPECTED_TOP
    assert entries[0].default is True
    assert [e.text for e in entries if e.default] == ["Open Architect"]
    model = entries[1]
    assert model.submenu is not None and model.action is None
    assert [(e.text, e.checked, e.radio) for e in model.submenu] == [("Alpha", False, True), ("Beta", True, True)]
    sal = entries[8]
    assert sal.checked is True and sal.radio is False
    for e in entries:
        if not e.separator and e.text not in ("Model", tray_mod.TEXT_START_AT_LOGIN):
            assert e.checked is None


def test_menu_actions_call_the_right_callbacks(callbacks, rec):
    entries = build_menu([("org/model:Q4_K_M", "Gemma 4 12B", False)], False, callbacks)
    by_text = {e.text: e for e in entries if not e.separator}
    for text in ("Open Architect", "Unload model (free GPU)", "Connect iPhone…", "Open classic Llama Chat",
                 "Settings…", tray_mod.TEXT_START_AT_LOGIN, "Quit Architect"):
        by_text[text].action()
    by_text["Model"].submenu[0].action()
    assert rec.calls == [("open",), ("unload",), ("pair",), ("classic",), ("settings",), ("toggle", True),
                         ("quit",), ("select", "org/model:Q4_K_M")]


@pytest.mark.parametrize("enabled", [True, False])
def test_start_with_windows_toggle_sends_the_new_value(callbacks, rec, enabled):
    entries = build_menu([], enabled, callbacks)
    item = next(e for e in entries if e.text == tray_mod.TEXT_START_AT_LOGIN)
    assert item.checked is enabled
    item.action()
    assert rec.calls == [("toggle", not enabled)]


def test_no_models_shows_disabled_placeholder(callbacks):
    entries = build_menu([], False, callbacks)
    sub = entries[1].submenu
    assert len(sub) == 1
    assert sub[0].text == "No models yet" and sub[0].enabled is False and sub[0].action is None
    assert sub[0].checked is None


def test_long_model_list_is_capped_with_a_way_into_the_app(callbacks, rec):
    models = [(f"m{i}", f"Model {i}", i == 40) for i in range(45)]
    sub = build_menu(models, False, callbacks)[1].submenu
    radios = [e for e in sub if e.radio]
    assert len(radios) == MAX_MENU_MODELS
    assert sub[-2].separator and sub[-1].text == "More models in Architect…"
    sub[-1].action()
    assert rec.calls == [("open",)]


def test_normalize_models_is_defensive():
    raw = [
        ("a", "Alpha", True),
        ("a", "Duplicate", False),  # duplicate id
        ("b", "", True),  # empty name -> id; second current ignored
        ("c", "Line\nbreak\tand\x00nul", 0),
        ("", "No id", False),
        (None, "Bad id", False),
        ("d", None, False),
        ("too", "short"),
        "not a tuple",
        ("e", "x" * 200, False),
    ]
    out = normalize_models(raw)
    assert [m[0] for m in out] == ["a", "b", "c", "d", "e"]
    assert out[0] == ("a", "Alpha", True)
    assert out[1] == ("b", "b", False)
    assert out[2][1] == "Line break and nul"
    assert out[3] == ("d", "d", False)
    assert len(out[4][1]) == 60 and out[4][1].endswith("…")
    assert normalize_models(None) == ()
    assert normalize_models("abc") == ()


# ---------------------------------------------------------------------------
# to_pystray
# ---------------------------------------------------------------------------


def test_to_pystray_with_fake_module(callbacks, rec):
    mod = fake_pystray_module()
    entries = build_menu([("a", "Tom & Jerry", True)], True, callbacks)
    items = to_pystray(entries, mod, escape_ampersands=True)
    assert [i is FakeMenu.SEPARATOR for i in items] == [e.separator for e in entries]
    assert items[0].text == "Open Architect" and items[0].default is True
    sub = items[1].submenu
    assert isinstance(sub, FakeMenu)
    radio = sub.items[0]
    assert radio.text == "Tom && Jerry" and radio.radio is True and radio.checked is True
    assert items[8].checked is True
    # pystray inspects the action's argument count: it must take exactly (icon, item).
    assert items[0].action.__code__.co_argcount == 2
    items[0].action(object(), items[0])
    radio.action(object(), radio)
    assert rec.calls == [("open",), ("select", "a")]
    plain = to_pystray(entries, mod, escape_ampersands=False)
    assert plain[1].submenu.items[0].text == "Tom & Jerry"


def test_to_pystray_swallows_callback_errors(caplog):
    def boom():
        raise RuntimeError("bad callback")

    item = to_pystray([MenuEntry("Explode", boom)], fake_pystray_module())[0]
    item.action(None, item)  # must not raise
    assert "Explode" in caplog.text


def test_to_pystray_with_real_pystray(real_pystray, callbacks, rec):
    entries = build_menu([("a", "Alpha", False), ("b", "Beta", True)], False, callbacks)
    menu = real_pystray.Menu(*to_pystray(entries, real_pystray, escape_ampersands=False))
    visible = list(menu)
    assert ["-" if i is real_pystray.Menu.SEPARATOR else i.text for i in visible] == EXPECTED_TOP
    sub = visible[1].submenu
    assert [(i.text, i.checked, i.radio) for i in sub] == [("Alpha", False, True), ("Beta", True, True)]
    assert visible[8].checked is False
    assert visible[0].default is True
    menu(None)  # what a left click does: run the default item
    visible[8](None)
    list(sub)[0](None)
    assert rec.calls == [("open",), ("toggle", True), ("select", "a")]
    empty_menu = real_pystray.Menu(*to_pystray(build_menu([], False, callbacks), real_pystray))
    placeholder = list(list(empty_menu)[1].submenu)[0]
    assert placeholder.text == "No models yet" and placeholder.enabled is False


def test_dynamic_menu_with_real_pystray(real_pystray, callbacks, tmp_path, monkeypatch):
    t = Tray(tmp_path / "missing.png", callbacks)
    t._pystray = real_pystray
    menu = real_pystray.Menu(t._menu_items)
    assert list(menu)[1].submenu is not None
    t.set_models([("x", "Xeno", True)])
    assert [i.text for i in list(menu)[1].submenu] == ["Xeno"]


# ---------------------------------------------------------------------------
# Icon image
# ---------------------------------------------------------------------------


def test_default_icon_is_a_green_ring_on_black():
    img = default_icon_image(64)
    assert img.size == (64, 64) and img.mode == "RGBA"
    assert img.getpixel((32, 32)) == (0, 0, 0, 255)  # centre: black
    assert img.getpixel((1, 1)) == (0, 0, 0, 255)  # corner: black
    ring = img.getpixel((32, 12))  # top of the ring
    assert ring[1] > 200 and ring[0] < 60


def _ico_frames(path: Path) -> dict[int, Image.Image]:
    """The images in an .ico file by size, read from its directory (not through Pillow's
    ICO reader, which picks one size)."""
    data = path.read_bytes()
    reserved, kind, count = struct.unpack_from("<HHH", data, 0)
    assert (reserved, kind) == (0, 1)
    frames = {}
    for i in range(count):
        width, height, _colors, _res, _planes, bits, size, offset = struct.unpack_from("<BBBBHHII", data, 6 + 16 * i)
        img = Image.open(io.BytesIO(data[offset:offset + size])).convert("RGBA")
        assert img.size == (width or 256, height or 256) and bits == 32
        frames[img.size[0]] = img
    return frames


def test_app_icon_keeps_a_crisp_glyph_in_its_smallest_frames():
    """At 16 and 24 px (Explorer lists, the installer's title bar, the installed-apps list) the
    falling-glyph stroke is one whole pixel column of the accent colour, not a smear over two."""
    accent = (61, 214, 140, 255)  # --accent #3dd68c
    frames = _ico_frames(Path(__file__).resolve().parents[1] / "packaging" / "architect.ico")
    assert sorted(frames) == [16, 24, 32, 48, 64, 128, 256]
    for size, column, rows in ((16, 10, range(1, 6)), (24, 14, range(2, 9))):
        img = frames[size]
        assert [img.getpixel((column, y)) for y in rows] == [accent] * len(rows)
        top, end = rows[0], rows[-1] + 1
        for x in (column - 1, column + 1):  # nothing beside it above the ring: just the dark tile
            assert max(img.getpixel((x, top))[:3]) < 40, (size, x, img.getpixel((x, top)))
        assert max(img.getpixel((column, top - 1))[:3]) < 40  # a clean start...
        tail = img.getpixel((column, end))
        assert 90 < tail[1] < 140 and tail[3] == 255  # ...one softer pixel at the end, not a long fade
        assert max(img.getpixel((column, end + 1))[:3]) < 40
        # The stroke sits right of the ring's centre: that is what keeps it from being a power symbol.
        assert column > size / 2 + 1


def test_load_icon_from_png_and_ico(tmp_path):
    png = tmp_path / "tray.png"
    Image.new("RGBA", (32, 32), (10, 20, 30, 255)).save(png)
    img = load_icon_image(png)
    assert img.size == (32, 32) and img.getpixel((0, 0)) == (10, 20, 30, 255)
    ico = tmp_path / "tray.ico"
    Image.new("RGBA", (48, 48), (200, 0, 0, 255)).save(ico, sizes=[(16, 16), (48, 48)])
    img = load_icon_image(ico)
    assert img.mode == "RGBA" and img.size == (48, 48)


def test_load_icon_falls_back_when_missing_or_broken(tmp_path):
    assert load_icon_image(tmp_path / "nope.png").size == (64, 64)
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"\x89PNG\r\n\x1a\nnot really a png")
    assert load_icon_image(bad).getpixel((32, 32)) == (0, 0, 0, 255)
    assert load_icon_image(tmp_path).size == (64, 64)  # a folder


def test_load_icon_shrinks_huge_images(tmp_path):
    big = tmp_path / "big.png"
    Image.new("RGBA", (1024, 512), (0, 255, 0, 255)).save(big)
    assert max(load_icon_image(big).size) == 256


# ---------------------------------------------------------------------------
# Tray: run/stop
# ---------------------------------------------------------------------------


def test_stop_before_run_returns_at_once(callbacks, tmp_path, monkeypatch):
    monkeypatch.setattr(tray_mod, "_load_pystray", lambda: pytest.fail("must not load pystray"))
    t = Tray(tmp_path / "x.png", callbacks)
    t.stop()
    started = time.monotonic()
    t.run()
    assert time.monotonic() - started < 1


@pytest.mark.skipif(sys.platform in ("win32", "darwin"), reason="needs a Linux-style desktop check")
def test_headless_run_blocks_until_stop_without_pystray(callbacks, tmp_path, monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert tray_mod._load_pystray() is None
    t = Tray(tmp_path / "x.png", callbacks)
    t.set_status("Architect")
    t.set_models([("a", "A", True)])  # no icon yet: must not fail
    th = start_run(t)
    time.sleep(0.2)
    assert th.is_alive()
    assert t._icon is None
    t.stop()
    th.join(5)
    assert not th.is_alive()


def test_run_falls_back_to_waiting_when_icon_creation_fails(callbacks, tmp_path, monkeypatch):
    class Broken(FakeIcon):
        def __init__(self, *a, **k):
            raise RuntimeError("no tray here")

    monkeypatch.setattr(tray_mod, "_load_pystray", lambda: fake_pystray_module(Broken))
    t = Tray(tmp_path / "x.png", callbacks)
    th = start_run(t)
    time.sleep(0.2)
    assert th.is_alive()
    t.stop()
    th.join(5)
    assert not th.is_alive()


def test_run_shows_icon_with_menu_tooltip_and_updates(fake_pystray, callbacks, tmp_path, rec):
    t = Tray(tmp_path / "missing.png", callbacks)
    t.set_status("Architect · Gemma 4 12B (ready)")
    t.set_models([("a", "Alpha", True)])
    t.set_start_at_login(True)
    th = start_run(t)
    wait_for(lambda: FakeIcon.instances and FakeIcon.instances[-1].visible)
    icon = FakeIcon.instances[-1]
    assert icon.title == "Architect · Gemma 4 12B (ready)"
    assert isinstance(icon.icon, Image.Image) and icon.icon.size == (64, 64)
    items = icon.menu.items
    assert [("-" if i is FakeMenu.SEPARATOR else i.text) for i in items] == EXPECTED_TOP
    assert items[8].checked is True

    before = icon.native_updates
    t.set_models([("a", "Alpha", False), ("b", "Beta", True)])
    assert icon.native_updates == before + 1
    sub = icon.menu.items[1].submenu.items
    assert [(i.text, i.checked) for i in sub] == [("Alpha", False), ("Beta", True)]
    t.set_models([("a", "Alpha", False), ("b", "Beta", True)])  # unchanged: no rebuild
    assert icon.native_updates == before + 1
    t.set_start_at_login(False)
    assert icon.menu.items[8].checked is False
    t.set_status("x" * 300)
    assert len(icon.title) == MAX_TOOLTIP and icon.title.endswith("…")

    # Left click = default item; clicking a model updates the tick at once (optimistic).
    default = next(i for i in icon.menu.items if getattr(i, "default", False))
    default.action(icon, default)
    alpha = icon.menu.items[1].submenu.items[0]
    alpha.action(icon, alpha)
    assert [(i.text, i.checked) for i in icon.menu.items[1].submenu.items] == [("Alpha", True), ("Beta", False)]
    sal = icon.menu.items[8]
    sal.action(icon, sal)
    assert icon.menu.items[8].checked is True
    assert rec.calls == [("open",), ("select", "a"), ("toggle", True)]

    t.stop()
    th.join(5)
    assert not th.is_alive()
    assert t._icon is None


def test_stop_racing_with_icon_start_still_returns(callbacks, tmp_path, monkeypatch):
    holder: dict = {}

    class RacyIcon(FakeIcon):
        def run(self, setup=None):
            holder["tray"].stop()  # arrives before the loop runs: FakeIcon.stop() ignores it
            super().run(setup)

    monkeypatch.setattr(tray_mod, "_load_pystray", lambda: fake_pystray_module(RacyIcon))
    t = Tray(tmp_path / "x.png", callbacks)
    holder["tray"] = t
    th = start_run(t)
    th.join(5)
    assert not th.is_alive()


def test_stop_right_after_icon_creation(callbacks, tmp_path, monkeypatch):
    holder: dict = {}

    class StopOnCreate(FakeIcon):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            holder["tray"].stop()

        def run(self, setup=None):  # pragma: no cover - must not be reached
            raise AssertionError("run() after stop()")

    monkeypatch.setattr(tray_mod, "_load_pystray", lambda: fake_pystray_module(StopOnCreate))
    t = Tray(tmp_path / "x.png", callbacks)
    holder["tray"] = t
    th = start_run(t)
    th.join(5)
    assert not th.is_alive()


def test_callback_exceptions_do_not_reach_pystray(fake_pystray, tmp_path):
    def boom(*_):
        raise RuntimeError("app is gone")

    cb = TrayCallbacks(on_open=boom, on_pair=boom, on_classic=boom, on_settings=boom, on_unload=boom,
                       on_quit=boom, on_select_model=boom, on_toggle_start_at_login=boom)
    t = Tray(tmp_path / "x.png", cb)
    t.set_models([("a", "A", False)])
    th = start_run(t)
    wait_for(lambda: FakeIcon.instances and FakeIcon.instances[-1].visible)
    icon = FakeIcon.instances[-1]
    for item in icon.menu.items:
        if item is FakeMenu.SEPARATOR:
            continue
        if item.submenu is not None:
            for sub in item.submenu.items:
                sub.action(icon, sub)
        else:
            item.action(icon, item)
    t.stop()
    th.join(5)
    assert not th.is_alive()


# ---------------------------------------------------------------------------
# Thread safety
# ---------------------------------------------------------------------------


def test_setters_are_thread_safe_while_the_menu_is_rebuilt(fake_pystray, callbacks, tmp_path):
    t = Tray(tmp_path / "x.png", callbacks)
    th = start_run(t)
    wait_for(lambda: FakeIcon.instances and FakeIcon.instances[-1].visible)
    icon = FakeIcon.instances[-1]
    errors: list[BaseException] = []
    stop = threading.Event()

    def writer(seed: int) -> None:
        rnd = random.Random(seed)
        try:
            for i in range(200):
                n = rnd.randint(0, 6)
                cur = rnd.randint(0, max(0, n - 1))
                t.set_models([(f"m{k}", f"Model {k}", k == cur) for k in range(n)])
                t.set_status(f"Architect {seed}-{i}")
                t.set_start_at_login(bool(i % 2))
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    def pystray_thread() -> None:  # what pystray does on its own thread
        try:
            while not stop.is_set():
                icon.update_menu()
                for item in icon.menu.items:
                    if item is not FakeMenu.SEPARATOR and item.submenu is not None:
                        list(item.submenu.items)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    reader = threading.Thread(target=pystray_thread)
    reader.start()
    writers = [threading.Thread(target=writer, args=(s,)) for s in range(8)]
    for w in writers:
        w.start()
    for w in writers:
        w.join(30)
    stop.set()
    reader.join(10)
    assert not errors

    for snap in icon.snapshots:  # every menu pystray saw was internally consistent
        sub = snap[1].submenu.items
        assert sum(1 for i in sub if i.checked) <= 1
        assert len(snap) == len(EXPECTED_TOP)

    final = [("x", "Final", True), ("y", "Other", False)]
    t.set_models(final)
    t.set_status("done")
    t.set_start_at_login(True)
    sub = icon.menu.items[1].submenu.items
    assert [(i.text, i.checked) for i in sub] == [("Final", True), ("Other", False)]
    assert icon.title == "done"
    assert icon.menu.items[8].checked is True
    assert t.menu_entries()[1].submenu[0].text == "Final"
    t.stop()
    th.join(5)
    assert not th.is_alive()


def test_tooltip_cleaning():
    assert tray_mod._clean_tooltip("") == "Architect"
    assert tray_mod._clean_tooltip("  a\x00b  ") == "ab"
    long = tray_mod._clean_tooltip("y" * 500)
    assert len(long) == MAX_TOOLTIP and long.endswith("…")


# ---------------------------------------------------------------------------
# Light / dark taskbar icon
# ---------------------------------------------------------------------------

DARK_PX = (61, 214, 140, 255)
LIGHT_PX = (26, 143, 90, 255)


@pytest.fixture
def icon_files(tmp_path):
    dark, light = tmp_path / "tray.png", tmp_path / "tray-light.png"
    Image.new("RGBA", (32, 32), DARK_PX).save(dark)
    Image.new("RGBA", (32, 32), LIGHT_PX).save(light)
    return dark, light


class Probe:
    """Stands in for winsys.taskbar_is_light (the registry read)."""

    def __init__(self, light: bool = False) -> None:
        self.light = light
        self.calls = 0

    def __call__(self) -> bool:
        self.calls += 1
        if isinstance(self.light, BaseException):
            raise self.light
        return self.light


def shown(icon) -> tuple:
    return icon.icon.getpixel((0, 0))


def start_themed(callbacks, icon_files, probe) -> tuple[Tray, threading.Thread, FakeIcon]:
    dark, light = icon_files
    t = Tray(dark, callbacks, light_icon_path=light, light_taskbar=probe)
    th = start_run(t)
    wait_for(lambda: FakeIcon.instances and FakeIcon.instances[-1].visible)
    return t, th, FakeIcon.instances[-1]


def stop_tray(t: Tray, th: threading.Thread) -> None:
    t.stop()
    th.join(5)
    assert not th.is_alive()


@pytest.mark.parametrize("light, pixel", [(False, DARK_PX), (True, LIGHT_PX)])
def test_icon_matches_the_taskbar_at_start(fake_pystray, callbacks, icon_files, light, pixel):
    t, th, icon = start_themed(callbacks, icon_files, Probe(light))
    assert shown(icon) == pixel
    stop_tray(t, th)


def test_icon_follows_a_taskbar_colour_change(fake_pystray, callbacks, icon_files):
    probe = Probe(False)
    t, th, icon = start_themed(callbacks, icon_files, probe)
    assert shown(icon) == DARK_PX
    assert t.update_theme() is False  # unchanged: the icon is left alone
    probe.light = True
    assert t.update_theme() is True
    assert shown(icon) == LIGHT_PX
    assert t.update_theme() is False
    probe.light = False
    assert t.update_theme() is True
    assert shown(icon) == DARK_PX
    stop_tray(t, th)


def test_taskbar_colour_is_checked_again_in_the_background(fake_pystray, callbacks, icon_files, monkeypatch):
    monkeypatch.setattr(tray_mod, "THEME_CHECK_SECONDS", 0.02)
    probe = Probe(False)
    t, th, icon = start_themed(callbacks, icon_files, probe)
    probe.light = True
    wait_for(lambda: shown(icon) == LIGHT_PX)
    probe.light = False
    wait_for(lambda: shown(icon) == DARK_PX)
    stop_tray(t, th)
    calls = probe.calls
    time.sleep(0.1)
    assert probe.calls == calls  # the watcher ends with the tray
    assert not [x for x in threading.enumerate() if x.name == "architect-tray-theme"]


def test_a_broken_probe_means_a_dark_taskbar(fake_pystray, callbacks, icon_files):
    probe = Probe(OSError("registry unavailable"))
    t, th, icon = start_themed(callbacks, icon_files, probe)
    assert shown(icon) == DARK_PX
    assert t.update_theme() is False and probe.calls >= 2
    stop_tray(t, th)


def test_missing_light_image_falls_back_to_the_normal_one(fake_pystray, callbacks, icon_files, tmp_path):
    dark, _ = icon_files
    t = Tray(dark, callbacks, light_icon_path=tmp_path / "gone.png", light_taskbar=Probe(True))
    th = start_run(t)
    wait_for(lambda: FakeIcon.instances and FakeIcon.instances[-1].visible)
    assert shown(FakeIcon.instances[-1]) == DARK_PX  # not the drawn fallback ring
    stop_tray(t, th)


def test_without_a_light_image_the_taskbar_is_never_checked(fake_pystray, callbacks, icon_files, monkeypatch):
    monkeypatch.setattr(tray_mod, "THEME_CHECK_SECONDS", 0.01)
    dark, _ = icon_files
    probe = Probe(True)
    t = Tray(dark, callbacks, light_taskbar=probe)
    th = start_run(t)
    wait_for(lambda: FakeIcon.instances and FakeIcon.instances[-1].visible)
    time.sleep(0.05)
    assert shown(FakeIcon.instances[-1]) == DARK_PX and probe.calls == 0
    assert t.update_theme() is False
    stop_tray(t, th)


def test_update_theme_before_the_icon_shows_does_nothing(callbacks, icon_files):
    dark, light = icon_files
    probe = Probe(True)
    t = Tray(dark, callbacks, light_icon_path=light, light_taskbar=probe)
    assert t.update_theme() is False


def test_icon_swap_errors_do_not_escape_and_are_retried(fake_pystray, callbacks, icon_files, monkeypatch):
    class Stubborn(FakeIcon):
        fail = True

        def __setattr__(self, name, value):
            if name == "icon" and getattr(self, "visible", False) and Stubborn.fail:
                raise RuntimeError("Shell_NotifyIcon failed")
            super().__setattr__(name, value)

    monkeypatch.setattr(tray_mod, "_load_pystray", lambda: fake_pystray_module(Stubborn))
    probe = Probe(False)
    t, th, icon = start_themed(callbacks, icon_files, probe)
    probe.light = True
    assert t.update_theme() is False  # logged, not raised
    assert shown(icon) == DARK_PX
    Stubborn.fail = False
    assert t.update_theme() is True  # the next check tries again
    assert shown(icon) == LIGHT_PX
    stop_tray(t, th)


def test_two_theme_checks_at_once_leave_the_right_image_showing(callbacks, icon_files):
    """Thread A sees a light taskbar; thread B, a moment later, a dark one. However the two
    interleave, the image showing must be the one recorded, so the next check can correct it."""
    dark, light = icon_files
    a_waiting, b_done = threading.Event(), threading.Event()

    class SlowLock:
        """_update_lock, with thread A held back just before it takes it (as a busy scheduler might)."""

        def __init__(self):
            self._lock = threading.RLock()

        def __enter__(self):
            if threading.current_thread().name == "A":
                a_waiting.set()
                b_done.wait(2)
            self._lock.acquire()

        def __exit__(self, *exc):
            self._lock.release()
            if threading.current_thread().name == "B":
                b_done.set()

    def probe() -> bool:
        name = threading.current_thread().name
        if name == "B":
            a_waiting.wait(2)  # B looks at the taskbar after A did
        return name == "A"  # light for A; dark for B and for later checks

    class Icon:
        pass

    t = Tray(dark, callbacks, light_icon_path=light, light_taskbar=probe)
    t._load_images()
    icon = Icon()
    icon.icon = t._images[False]
    t._icon = icon
    t._update_lock = SlowLock()
    threads = [threading.Thread(target=t.update_theme, name=n) for n in ("A", "B")]
    for th in threads:
        th.start()
    for th in threads:
        th.join(5)
    assert (icon.icon is t._images[True]) == t._light  # what shows is what is recorded
    t.update_theme()  # the taskbar is dark now
    assert icon.icon is t._images[False] and t._light is False


def test_light_icon_with_real_pystray(real_pystray, callbacks, icon_files):
    # The dummy backend can't run(); check that the swap works on pystray's own Icon class.
    dark, light = icon_files
    probe = Probe(True)
    t = Tray(dark, callbacks, light_icon_path=light, light_taskbar=probe)
    t._load_images()
    icon = real_pystray.Icon("architect", t._images[False], "Architect")
    t._icon = icon
    assert t.update_theme() is True
    assert icon.icon.getpixel((0, 0)) == LIGHT_PX
    probe.light = False
    assert t.update_theme() is True
    assert icon.icon.getpixel((0, 0)) == DARK_PX


# ---------------------------------------------------------------------------
# Screen control: "Stop screen control", the dot and the tooltip while a run goes on
# ---------------------------------------------------------------------------


def test_stop_screen_control_is_first_only_while_a_run_goes_on(callbacks, rec):
    stopped: list[bool] = []
    callbacks.on_stop_screen = lambda: stopped.append(True)
    assert texts(build_menu([], False, callbacks)) == EXPECTED_TOP
    entries = build_menu([], False, callbacks, screen_active=True)
    assert texts(entries) == [tray_mod.TEXT_STOP_SCREEN, "-", *EXPECTED_TOP]
    assert tray_mod.TEXT_STOP_SCREEN == "Stop screen control"
    entries[0].action()
    assert stopped == [True] and rec.calls == []
    assert [e.text for e in entries if e.default] == ["Open Architect"]  # a left click still opens Architect
    assert tray_mod.TrayCallbacks(**{k: v for k, v in vars(callbacks).items() if k != "on_stop_screen"}
                                  ).on_stop_screen() is None  # (callers that don't know it)


def test_the_active_icon_has_a_warning_dot_in_the_middle():
    base = tray_mod.default_icon_image(64)
    dotted = tray_mod.active_icon_image(base)
    assert dotted.size == base.size and dotted is not base
    assert dotted.getpixel((32, 32)) == tray_mod.WARNING
    assert dotted.getpixel((0, 0)) == base.convert("RGBA").getpixel((0, 0))
    assert base.convert("RGBA").getpixel((32, 32)) != tray_mod.WARNING


def test_a_run_changes_the_icon_the_tooltip_and_the_menu(fake_pystray, callbacks, tmp_path):
    t = Tray(tmp_path / "missing.png", callbacks)
    t.set_status("Architect · Gemma 4 12B (ready)")
    th = start_run(t)
    try:
        wait_for(lambda: FakeIcon.instances and FakeIcon.instances[-1].visible)
        icon = FakeIcon.instances[-1]
        normal = icon.icon
        t.set_screen_active(True)
        assert icon.title == tray_mod.TOOLTIP_SCREEN == "Architect is controlling this PC. Esc stops."
        assert icon.icon is not normal and icon.icon.getpixel((32, 32)) == tray_mod.WARNING
        assert [("-" if i is FakeMenu.SEPARATOR else i.text) for i in icon.menu.items][:2] == [
            "Stop screen control", "-"]
        t.set_status("Architect · Qwen (ready)")  # the status changes underneath: the run's tooltip stays
        assert icon.title == tray_mod.TOOLTIP_SCREEN
        t.set_screen_active(False)
        assert icon.title == "Architect · Qwen (ready)" and icon.icon.getpixel((32, 32)) != tray_mod.WARNING
        assert [("-" if i is FakeMenu.SEPARATOR else i.text) for i in icon.menu.items] == EXPECTED_TOP
    finally:
        t.stop()
        th.join(5)
