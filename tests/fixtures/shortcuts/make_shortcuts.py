"""Writes the Windows shortcut files (``.lnk``, [MS-SHLLINK]) that tests/test_screen.py reads
with ``architect.screen.read_shortcut``. Run it from anywhere to make them again:

    python tests/fixtures/shortcuts/make_shortcuts.py

The files are made here, byte for byte the same every time (the test checks that), so that they
need no Windows to be made and no real program behind them.
"""

from __future__ import annotations

import struct
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLSID = bytes.fromhex("0114020000000000c000000000000046")
HAS_IDLIST, HAS_LINKINFO, HAS_NAME, HAS_RELPATH, HAS_WORKDIR, HAS_ARGS, HAS_ICON, IS_UNICODE = (
    0x1, 0x2, 0x4, 0x8, 0x10, 0x20, 0x40, 0x80)
HAS_EXP_STRING = 0x200


def header(flags: int) -> bytes:
    # HeaderSize, LinkCLSID, LinkFlags, FileAttributes (normal), three FILETIMEs, FileSize,
    # IconIndex, ShowCommand (SW_SHOWNORMAL), HotKey, three reserved fields.
    return struct.pack("<I16sII3QIiIHHII", 0x4C, CLSID, flags, 0x80, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0)


def idlist() -> bytes:
    # One empty item list: IDListSize 2, then the TerminalID.
    return struct.pack("<HH", 2, 0)


def linkinfo(path: str, *, unicode_path: bool) -> bytes:
    """LinkInfo with a VolumeID and LocalBasePath (and the Unicode copies when asked)."""
    head = 0x24 if unicode_path else 0x1C
    volume = struct.pack("<IIII", 0x11, 3, 0x1234ABCD, 0x10) + b"\0"  # fixed drive, empty label
    ansi = path.encode("cp1252", "replace") + b"\0"
    suffix = b"\0"
    volume_at = head
    base_at = volume_at + len(volume)
    suffix_at = base_at + len(ansi)
    body = volume + ansi + suffix
    extra = b""
    if unicode_path:
        base_w_at = suffix_at + len(suffix)
        wide = path.encode("utf-16-le") + b"\0\0"
        suffix_w_at = base_w_at + len(wide)
        body += wide + b"\0\0"
        extra = struct.pack("<II", base_w_at, suffix_w_at)
    size = head + len(body)
    return struct.pack("<7I", size, head, 0x1, volume_at, base_at, 0, suffix_at) + extra + body


def string(text: str, *, wide: bool) -> bytes:
    data = text.encode("utf-16-le") if wide else text.encode("cp1252")
    return struct.pack("<H", len(text)) + data


def env_block(target: str) -> bytes:
    ansi = target.encode("cp1252").ljust(260, b"\0")
    wide = target.encode("utf-16-le").ljust(520, b"\0")
    return struct.pack("<II", 0x314, 0xA0000001) + ansi + wide


def shortcut(*, target: str = "", args: str = "", name: str = "", workdir: str = "", wide: bool = True,
             unicode_path: bool = False, env_target: str = "") -> bytes:
    flags = HAS_IDLIST | (IS_UNICODE if wide else 0)
    if target:
        flags |= HAS_LINKINFO
    if name:
        flags |= HAS_NAME
    if workdir:
        flags |= HAS_WORKDIR
    if args:
        flags |= HAS_ARGS
    if env_target:
        flags |= HAS_EXP_STRING
    out = header(flags) + idlist()
    if target:
        out += linkinfo(target, unicode_path=unicode_path)
    for flag, text in ((HAS_NAME, name), (HAS_WORKDIR, workdir), (HAS_ARGS, args)):
        if flags & flag:
            out += string(text, wide=wide)
    if env_target:
        out += env_block(env_target)
    return out + b"\0\0\0\0"  # TerminalBlock


FILES: dict[str, bytes] = {
    "Notepad.lnk": shortcut(target=r"C:\Windows\System32\notepad.exe", name="Writes plain text",
                            workdir=r"C:\Windows\System32"),
    "Example Editor.lnk": shortcut(target="C:\\Program Files\\Ex\u00e4mple\\editor.exe", unicode_path=True),
    "Old Tool.lnk": shortcut(target=r"C:\Tools\oldtool.exe", name="An ANSI shortcut", wide=False),
    "Example Viewer.lnk": shortcut(env_target=r"%ProgramFiles%\Example\viewer.exe"),
    "Unknown Variable.lnk": shortcut(env_target=r"%NOT_SET_ANYWHERE%\thing.exe"),
    "Chrome App.lnk": shortcut(target=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                               args="--app=https://example.com/"),
    "Run Script.lnk": shortcut(target=r"C:\Users\Alex\run.bat"),
    "Uninstall Example.lnk": shortcut(target=r"C:\Program Files\Example\uninstall.exe"),
    "Command Prompt.lnk": shortcut(target=r"C:\Windows\System32\cmd.exe"),
    "Broken.lnk": shortcut(target=r"C:\Windows\System32\notepad.exe")[:60],
    "Not A Shortcut.lnk": b"This is a text file with the wrong name.\r\n" * 3,
}


def main() -> None:
    for name, data in FILES.items():
        (HERE / name).write_bytes(data)
    print(f"Wrote {len(FILES)} shortcut files to {HERE}")


if __name__ == "__main__":
    main()
