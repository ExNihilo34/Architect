"""The parts of Mac screen control that need no Mac: keys, programs, the backend choice."""

from __future__ import annotations

import pytest

from architect import macscreen, screen
from architect.screen import VK_CONTROL, VK_F12, VK_LWIN, VK_MENU, VK_RETURN, VK_SHIFT, ScreenError


def test_ctrl_is_command_alt_is_option():
    codes, flags = macscreen.mac_keys([VK_CONTROL, ord("C")])
    assert codes == [0x37, 0x08]
    assert flags == 1 << 20  # Command
    codes, flags = macscreen.mac_keys([VK_CONTROL, VK_MENU, VK_SHIFT, VK_LWIN, VK_RETURN])
    assert codes == [0x37, 0x3A, 0x38, 0x3B, 0x24]
    assert flags == (1 << 20) | (1 << 19) | (1 << 17) | (1 << 18)
    assert macscreen.mac_keys([VK_F12]) == ([0x6F], 0)


def test_a_key_the_mac_lacks_is_refused():
    with pytest.raises(ScreenError):
        macscreen.mac_keys([0x2C])  # Print Screen


def test_find_mac_apps_skips_blocked_and_non_apps(tmp_path):
    for name in ("Safari.app", "Terminal.app", "Notes.app", "readme.txt", "Keychain Access.app"):
        p = tmp_path / name
        if name.endswith(".app"):
            p.mkdir()
        else:
            p.write_text("")
    assert macscreen.find_mac_apps((tmp_path,)) == {"Notes": str(tmp_path / "Notes.app"),
                                                     "Safari": str(tmp_path / "Safari.app")}


def test_mac_admin_apps_are_blocked_for_screen_control():
    for name in ("terminal", "system settings", "keychain access", "activity monitor"):
        assert name in screen.BLOCKED


def test_the_mac_gets_the_mac_backend(monkeypatch):
    monkeypatch.setattr(screen.sys, "platform", "darwin")
    backend = screen.make_backend({})
    assert isinstance(backend, macscreen.MacScreen)


def test_open_app_refuses_anything_but_an_app_folder(tmp_path):
    s = macscreen.MacScreen()
    s._halted = False
    with pytest.raises(ScreenError):
        s.open_app(str(tmp_path / "x.txt"))
    term = tmp_path / "Terminal.app"
    term.mkdir()
    with pytest.raises(ScreenError):
        s.open_app(str(term))
