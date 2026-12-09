"""The tray icon (notification area) with Architect's menu, built on pystray.

The menu is described by ``build_menu`` (pure data, easy to test) and turned
into pystray objects by ``to_pystray``. ``Tray`` owns the icon: ``run()``
blocks the main thread until ``stop()``; the ``set_*`` methods may be called
from any thread. Menu callbacks run on pystray's thread; the app marshals them
onto its event loop.

pystray is imported only inside ``run()``: on Linux without a display,
importing it fails, and Architect then runs without a tray icon.

The icon has a second image for light taskbars (``light_icon_path``). Which one
shows is decided at start and re-checked every ``THEME_CHECK_SECONDS`` through
the ``light_taskbar`` probe (``winsys.taskbar_is_light`` in the app).

While screen control runs (``set_screen_active``), the icon gets a filled centre
dot in the warning colour, the tooltip says so, and "Stop screen control" is the
first menu item.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw

from architect import APP_NAME

log = logging.getLogger(__name__)

MAX_MENU_MODELS = 30  # longer lists end with "More models in Architect…"
MAX_TOOLTIP = 127  # Windows notification-area tooltips hold 127 characters
MAX_ITEM_TEXT = 60
THEME_CHECK_SECONDS = 60.0  # how often the taskbar colour is checked again (a registry read)

TEXT_OPEN = "Open Architect"
TEXT_MODEL = "Model"
TEXT_NO_MODELS = "No models yet"
TEXT_MORE_MODELS = "More models in Architect…"
TEXT_UNLOAD = "Unload model (free GPU)"
TEXT_PAIR = "Connect iPhone…"
TEXT_CLASSIC = "Open classic Llama Chat"
TEXT_SETTINGS = "Settings…"
# A Mac calls it "Open at Login" (System Settings → General → Login Items).
TEXT_START_AT_LOGIN = "Open at Login" if sys.platform == "darwin" else "Start with Windows"
TEXT_QUIT = "Quit Architect"
TEXT_STOP_SCREEN = "Stop screen control"
TOOLTIP_SCREEN = "Architect is controlling this PC. Esc stops."

GREEN = (0, 255, 65, 255)  # phosphor green
BLACK = (0, 0, 0, 255)
WARNING = (229, 180, 84, 255)  # #e5b454, the warning colour (the dot while screen control runs)

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")


@dataclass
class TrayCallbacks:
    """What the menu items do. Called on pystray's thread; must not block for long."""

    on_open: Callable[[], None]
    on_pair: Callable[[], None]
    on_classic: Callable[[], None]
    on_settings: Callable[[], None]
    on_unload: Callable[[], None]
    on_quit: Callable[[], None]
    on_select_model: Callable[[str], None]
    on_toggle_start_at_login: Callable[[bool], None]
    on_stop_screen: Callable[[], None] = lambda: None  # "Stop screen control" (any thread may stop it)


@dataclass(frozen=True)
class MenuEntry:
    """One menu line, independent of pystray. ``checked`` None = not a check item."""

    text: str = ""
    action: Optional[Callable[[], None]] = None
    checked: Optional[bool] = None
    radio: bool = False
    default: bool = False
    enabled: bool = True
    submenu: Optional[tuple[MenuEntry, ...]] = None
    separator: bool = False


SEPARATOR = MenuEntry(separator=True)


# ---------------------------------------------------------------------------
# Pure menu description
# ---------------------------------------------------------------------------


def _clean_text(value: Any, limit: int = MAX_ITEM_TEXT) -> str:
    text = _CONTROL_RE.sub(" ", str(value)).strip()
    text = re.sub(r"\s{2,}", " ", text)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def normalize_models(models: Any) -> tuple[tuple[str, str, bool], ...]:
    """Clean a ``[(id, name, current), ...]`` list: drops malformed or duplicate
    entries, uses the id when the name is empty, keeps at most one current."""
    out: list[tuple[str, str, bool]] = []
    seen: set[str] = set()
    have_current = False
    if not isinstance(models, (list, tuple)):
        return ()
    for item in models:
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            continue
        mid, name, current = item
        if not isinstance(mid, str) or not mid.strip() or mid in seen:
            continue
        seen.add(mid)
        label = _clean_text(name) if isinstance(name, str) else ""
        is_current = bool(current) and not have_current
        have_current = have_current or is_current
        out.append((mid, label or _clean_text(mid), is_current))
    return tuple(out)


def build_menu(models: Sequence[tuple[str, str, bool]], start_at_login: bool,
               callbacks: TrayCallbacks, *, screen_active: bool = False) -> list[MenuEntry]:
    """The tray menu as plain data, top to bottom:

    (Stop screen control · — , while screen control runs) · Open Architect (default: left
    click) · Model ▸ (radio items, current checked; "No models yet" when empty) · Unload
    model (free GPU) · — · Connect iPhone… · Open classic Llama Chat · Settings… · — ·
    Start with Windows (checkbox) · Quit Architect
    """
    cb = callbacks
    clean = normalize_models(list(models))
    sub: list[MenuEntry] = []
    for mid, name, current in clean[:MAX_MENU_MODELS]:
        sub.append(MenuEntry(name, _bind(cb.on_select_model, mid), checked=current, radio=True))
    if len(clean) > MAX_MENU_MODELS:
        sub.append(SEPARATOR)
        sub.append(MenuEntry(TEXT_MORE_MODELS, cb.on_open))
    if not sub:
        sub.append(MenuEntry(TEXT_NO_MODELS, None, enabled=False))
    enabled = bool(start_at_login)
    stop = [MenuEntry(TEXT_STOP_SCREEN, cb.on_stop_screen), SEPARATOR] if screen_active else []
    return [
        *stop,
        MenuEntry(TEXT_OPEN, cb.on_open, default=True),
        MenuEntry(TEXT_MODEL, submenu=tuple(sub)),
        MenuEntry(TEXT_UNLOAD, cb.on_unload),
        SEPARATOR,
        MenuEntry(TEXT_PAIR, cb.on_pair),
        MenuEntry(TEXT_CLASSIC, cb.on_classic),
        MenuEntry(TEXT_SETTINGS, cb.on_settings),
        SEPARATOR,
        MenuEntry(TEXT_START_AT_LOGIN, _bind(cb.on_toggle_start_at_login, not enabled), checked=enabled),
        MenuEntry(TEXT_QUIT, cb.on_quit),
    ]


def _bind(fn: Callable[[Any], None], value: Any) -> Callable[[], None]:
    def call() -> None:
        fn(value)
    return call


# ---------------------------------------------------------------------------
# pystray conversion
# ---------------------------------------------------------------------------


def _safe_action(fn: Callable[[], None], text: str) -> Callable[[Any, Any], None]:
    # Exactly two parameters: pystray inspects the argument count.
    def action(icon: Any, item: Any) -> None:
        try:
            fn()
        except Exception:  # noqa: BLE001 - never let a callback kill the tray thread
            log.exception("tray menu action %r failed", text)
    return action


def _const(value: Any) -> Callable[[Any], Any]:
    def get(item: Any) -> Any:
        return value
    return get


def to_pystray(entries: Sequence[MenuEntry], pystray: Any, *, escape_ampersands: Optional[bool] = None) -> list[Any]:
    """Convert menu entries to pystray MenuItems (``pystray.Menu.SEPARATOR`` for
    separators). On Windows "&" is doubled so it isn't read as a keyboard shortcut."""
    if escape_ampersands is None:
        escape_ampersands = sys.platform == "win32"
    out: list[Any] = []
    for e in entries:
        if e.separator:
            out.append(pystray.Menu.SEPARATOR)
            continue
        text = e.text.replace("&", "&&") if escape_ampersands else e.text
        if e.submenu is not None:
            sub = pystray.Menu(*to_pystray(e.submenu, pystray, escape_ampersands=escape_ampersands))
            out.append(pystray.MenuItem(text, sub, enabled=e.enabled))
            continue
        action = _safe_action(e.action, e.text) if e.action is not None else None
        checked = _const(e.checked) if e.checked is not None else None
        out.append(pystray.MenuItem(text, action, checked=checked, radio=e.radio, default=e.default,
                                    enabled=e.enabled and e.action is not None))
    return out


# ---------------------------------------------------------------------------
# Icon image
# ---------------------------------------------------------------------------


def default_icon_image(size: int = 64) -> Image.Image:
    """Architect's fallback icon: a green "O" ring on black."""
    size = max(16, min(int(size), 512))
    img = Image.new("RGBA", (size, size), BLACK)
    draw = ImageDraw.Draw(img)
    inset = round(size * 0.14)
    width = max(2, round(size * 0.14))
    draw.ellipse((inset, inset, size - 1 - inset, size - 1 - inset), outline=GREEN, width=width)
    return img


def active_icon_image(base: Image.Image) -> Image.Image:
    """The icon while screen control runs: the same image with a filled centre dot in the
    warning colour (design 1.5)."""
    img = base.convert("RGBA").copy()
    w, h = img.size
    r = max(2, round(min(w, h) * 0.2))
    cx, cy = w / 2, h / 2
    draw = ImageDraw.Draw(img)
    draw.ellipse((cx - r - 1, cy - r - 1, cx + r + 1, cy + r + 1), fill=BLACK)
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=WARNING)
    return img


def _open_icon(path: Any) -> Optional[Image.Image]:
    """The image in a PNG/ICO file (largest size, at most 256 px), or None."""
    try:
        with Image.open(path) as im:
            im.load()
            img = im.convert("RGBA")
        if max(img.size) > 256:
            img.thumbnail((256, 256))
        return img
    except Exception as e:  # noqa: BLE001 - OSError, Pillow errors, decompression bombs
        log.info("tray icon %s not usable (%s)", path, e)
        return None


def load_icon_image(path: Any) -> Image.Image:
    """The tray image from a PNG/ICO file (largest size), or default_icon_image()
    if the file is missing or unreadable."""
    img = _open_icon(path)
    if img is None:
        log.info("drawing the default tray icon")
        return default_icon_image()
    return img


# ---------------------------------------------------------------------------
# Tray
# ---------------------------------------------------------------------------


def _clean_tooltip(text: Any) -> str:
    t = str(text).replace("\x00", "").strip()
    if not t:
        return APP_NAME
    return t if len(t) <= MAX_TOOLTIP else t[: MAX_TOOLTIP - 1] + "…"


def _tray_possible() -> bool:
    if sys.platform in ("win32", "darwin"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _load_pystray() -> Any:
    """The pystray module, or None when no tray can be shown (e.g. headless Linux)."""
    if not _tray_possible():
        log.info("no desktop session: running without a tray icon")
        return None
    try:
        import pystray
    except Exception as e:  # noqa: BLE001 - Xlib raises its own errors on import
        log.warning("tray icon unavailable: %s", e)
        return None
    return pystray


class Tray:
    """Architect's notification-area icon and menu.

    ``light_icon_path``: the image for a light taskbar; ``light_taskbar``: a quick
    probe that says whether the taskbar is light right now (called on the tray's
    threads; errors count as dark). Without them the icon never changes."""

    def __init__(self, icon_path: Path, callbacks: TrayCallbacks, *,
                 light_icon_path: Optional[Path] = None,
                 light_taskbar: Optional[Callable[[], bool]] = None):
        self._icon_path = Path(icon_path)
        self._light_icon_path = Path(light_icon_path) if light_icon_path is not None else None
        self._light_taskbar = light_taskbar
        self._user_cb = callbacks
        # _state_lock guards the fields below and is never held while calling pystray.
        self._state_lock = threading.Lock()
        # _update_lock serialises native menu/title updates (pystray rebuilds menus in place).
        self._update_lock = threading.RLock()
        self._models: tuple[tuple[str, str, bool], ...] = ()
        self._tooltip = APP_NAME
        self._start_at_login = False
        self._screen_active = False
        self._version = 0
        self._items_cache: Optional[tuple[int, tuple[Any, ...]]] = None
        self._icon: Any = None
        self._pystray: Any = None
        self._images: dict[bool, Image.Image] = {}  # light taskbar? -> image
        self._active_images: dict[bool, Image.Image] = {}  # the same while screen control runs
        self._light = False  # the image showing is the light-taskbar one
        self._stop = threading.Event()
        self._menu_cb = TrayCallbacks(
            on_open=callbacks.on_open, on_pair=callbacks.on_pair, on_classic=callbacks.on_classic,
            on_settings=callbacks.on_settings, on_unload=callbacks.on_unload, on_quit=callbacks.on_quit,
            on_select_model=self._select_model, on_toggle_start_at_login=self._toggle_start_at_login,
            on_stop_screen=callbacks.on_stop_screen)

    # -- public API ----------------------------------------------------------

    def run(self) -> None:
        """Show the icon and block (call on the main thread) until stop().
        Without a desktop (or if the tray fails) it just waits for stop()."""
        if self._stop.is_set():
            return
        pystray = _load_pystray()
        icon = None
        if pystray is not None:
            try:
                self._load_images()
                light = self._taskbar_light()
                with self._state_lock:
                    self._pystray = pystray
                    self._light = light
                    image = self._image_for(light)
                    title = self._title()
                icon = pystray.Icon("architect", image, title, menu=pystray.Menu(self._menu_items))
                self._serialize_menu_updates(icon)
            except Exception:  # noqa: BLE001
                log.exception("could not create the tray icon")
                icon = None
        if icon is not None:
            with self._state_lock:
                self._icon = icon
            if self._themed():
                threading.Thread(target=self._watch_theme, name="architect-tray-theme", daemon=True).start()
            try:
                if not self._stop.is_set():
                    icon.run(setup=self._setup)
            except Exception:  # noqa: BLE001
                log.exception("the tray icon stopped unexpectedly")
            finally:
                with self._state_lock:
                    self._icon = None
        self._stop.wait()

    def stop(self) -> None:
        """Make run() return. Safe from any thread, before or during run()."""
        self._stop.set()
        with self._state_lock:
            icon = self._icon
        if icon is not None:
            try:
                icon.stop()
            except Exception:  # noqa: BLE001
                log.debug("tray stop failed", exc_info=True)

    def set_status(self, tooltip: str) -> None:
        """Set the icon's tooltip (cut to 127 characters)."""
        text = _clean_tooltip(tooltip)
        with self._state_lock:
            if text == self._tooltip:
                return
            self._tooltip = text
            icon = self._icon
            title = self._title()
        if icon is not None:
            with self._update_lock:
                try:
                    icon.title = title
                except Exception:  # noqa: BLE001
                    log.debug("tray tooltip update failed", exc_info=True)

    def set_screen_active(self, active: bool) -> None:
        """Screen control started or ended: the icon with its dot, the tooltip, and "Stop screen
        control" at the top of the menu."""
        active = bool(active)
        with self._state_lock:
            if active == self._screen_active:
                return
            self._screen_active = active
            self._version += 1
            icon = self._icon
            image = self._image_for(self._light) if self._images else None
            title = self._title()
        if icon is not None:
            with self._update_lock:
                try:
                    if image is not None:
                        icon.icon = image
                    icon.title = title
                except Exception:  # noqa: BLE001
                    log.debug("tray icon update failed", exc_info=True)
        self._refresh_menu()

    def set_models(self, models: list[tuple[str, str, bool]]) -> None:
        """Replace the Model submenu: ``[(id, name, current), ...]``."""
        clean = normalize_models(models)
        with self._state_lock:
            if clean == self._models:
                return
            self._models = clean
            self._version += 1
        self._refresh_menu()

    def set_start_at_login(self, enabled: bool) -> None:
        """Tick or untick "Start with Windows"."""
        with self._state_lock:
            if bool(enabled) == self._start_at_login:
                return
            self._start_at_login = bool(enabled)
            self._version += 1
        self._refresh_menu()

    def update_theme(self) -> bool:
        """Show the image that suits the taskbar colour now (light or dark).
        True if the icon changed. Does nothing before the icon exists.
        Safe from any thread; run() also calls it every THEME_CHECK_SECONDS."""
        if not self._themed():
            return False
        # The check and the swap happen as one step (under _update_lock, then _state_lock, the
        # order the menu updates use too): two calls can't cross and leave the image showing
        # different from the one recorded, which no later check would correct.
        with self._update_lock:
            light = self._taskbar_light()
            with self._state_lock:
                icon = self._icon
                image = self._image_for(light) if light in self._images else None
                if icon is None or image is None or light == self._light:
                    return False
            try:
                icon.icon = image
            except Exception:  # noqa: BLE001 - not recorded: the next check tries again
                log.debug("tray icon image update failed", exc_info=True)
                return False
            with self._state_lock:
                self._light = light
        log.info("taskbar is now %s: switched the tray icon", "light" if light else "dark")
        return True

    # -- internals -------------------------------------------------------------

    def _image_for(self, light: bool) -> Image.Image:
        """The image to show (under _state_lock): for the taskbar colour, with the dot while
        screen control runs."""
        return (self._active_images if self._screen_active else self._images)[light]

    def _title(self) -> str:
        """The tooltip to show (under _state_lock)."""
        return TOOLTIP_SCREEN if self._screen_active else self._tooltip

    def _themed(self) -> bool:
        return self._light_icon_path is not None and self._light_taskbar is not None

    def _taskbar_light(self) -> bool:
        if not self._themed():
            return False
        try:
            return bool(self._light_taskbar())  # type: ignore[misc]
        except Exception:  # noqa: BLE001 - a broken probe means "dark", the usual taskbar
            log.debug("could not tell the taskbar colour", exc_info=True)
            return False

    def _load_images(self) -> None:
        """Read both images once; a missing light image falls back to the normal one."""
        dark = load_icon_image(self._icon_path)
        light = _open_icon(self._light_icon_path) if self._themed() else None
        images = {False: dark, True: light if light is not None else dark}
        active = {key: active_icon_image(img) for key, img in images.items()}
        with self._state_lock:
            self._images = images
            self._active_images = active

    def _watch_theme(self) -> None:
        while not self._stop.wait(THEME_CHECK_SECONDS):
            try:
                self.update_theme()
            except Exception:  # noqa: BLE001 - keep watching
                log.debug("tray theme check failed", exc_info=True)

    def menu_entries(self) -> list[MenuEntry]:
        """The current menu as plain data (for tests and debugging)."""
        with self._state_lock:
            models, sal, active = self._models, self._start_at_login, self._screen_active
        return build_menu(models, sal, self._menu_cb, screen_active=active)

    def _menu_items(self) -> tuple[Any, ...]:
        """pystray's dynamic menu source: rebuilt only after a change."""
        with self._state_lock:
            cache = self._items_cache
            if cache is not None and cache[0] == self._version:
                return cache[1]
            version = self._version
            entries = build_menu(self._models, self._start_at_login, self._menu_cb,
                                 screen_active=self._screen_active)
            items = tuple(to_pystray(entries, self._pystray))
            self._items_cache = (version, items)
            return items

    def _refresh_menu(self) -> None:
        with self._state_lock:
            icon = self._icon
        if icon is None:
            return
        with self._update_lock:
            try:
                icon.update_menu()
            except Exception:  # noqa: BLE001
                log.debug("tray menu update failed", exc_info=True)

    def _serialize_menu_updates(self, icon: Any) -> None:
        """pystray also rebuilds the menu on its own thread after each click; make
        those rebuilds and ours take turns."""
        native = getattr(icon, "_update_menu", None)
        if native is None:
            return
        lock = self._update_lock

        def update_menu() -> None:
            with lock:
                native()
        try:
            icon._update_menu = update_menu
        except Exception:  # noqa: BLE001
            log.debug("could not wrap the tray menu update", exc_info=True)

    def _setup(self, icon: Any) -> None:
        try:
            icon.visible = True
        except Exception:  # noqa: BLE001
            log.exception("could not show the tray icon")
        if self._stop.is_set():  # stop() came before the icon was running
            icon.stop()

    def _select_model(self, model_id: str) -> None:
        with self._state_lock:
            self._models = tuple((mid, name, mid == model_id) for mid, name, _ in self._models)
            self._version += 1
        self._refresh_menu()
        self._user_cb.on_select_model(model_id)

    def _toggle_start_at_login(self, enabled: bool) -> None:
        with self._state_lock:
            self._start_at_login = bool(enabled)
            self._version += 1
        self._refresh_menu()
        self._user_cb.on_toggle_start_at_login(bool(enabled))
