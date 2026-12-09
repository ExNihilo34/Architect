# PyInstaller spec for Architect.exe (one-folder, windowed).
# Build from the repository root:  pyinstaller packaging/architect.spec --noconfirm --clean
# Output: dist/Architect/Architect.exe (+ _internal/). The installer (installer.iss) packs that folder.
import re
from pathlib import Path

from PyInstaller.utils.hooks import collect_dynamic_libs, collect_submodules
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)

ROOT = Path(SPECPATH).parent  # noqa: F821 (SPECPATH is provided by PyInstaller)
VERSION = re.search(r'__version__\s*=\s*"([^"]+)"', (ROOT / "architect" / "__init__.py").read_text()).group(1)
nums = tuple(int(x) for x in re.findall(r"\d+", VERSION)[:3]) + (0,)
nums = (nums + (0, 0, 0, 0))[:4]

version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=nums, prodvers=nums, mask=0x3F, flags=0x0, OS=0x40004,
                      fileType=0x1, subtype=0x0, date=(0, 0)),
    kids=[
        StringFileInfo([StringTable("040904B0", [
            StringStruct("CompanyName", "ExNihilo34"),
            StringStruct("FileDescription", "Architect - your private AI"),
            StringStruct("FileVersion", VERSION),
            StringStruct("InternalName", "Architect"),
            StringStruct("LegalCopyright", "Copyright (c) 2026 ExNihilo34"),
            StringStruct("OriginalFilename", "Architect.exe"),
            StringStruct("ProductName", "Architect"),
            StringStruct("ProductVersion", VERSION),
        ])]),
        VarFileInfo([VarStruct("Translation", [1033, 1200])]),
    ],
)

a = Analysis(  # noqa: F821
    [str(ROOT / "packaging" / "launcher.py")],
    pathex=[str(ROOT)],
    datas=[(str(ROOT / "architect" / "web"), "architect/web")],
    binaries=collect_dynamic_libs("sherpa_onnx"),
    # launcher.py imports architect.main (and, for --cleanup-remote, architect.remote) inside functions;
    # architect.main imports architect.extract only for "Architect.exe --extract", which imports pypdf
    # only when a PDF is read (and pypdf picks some of its own modules at run time). truststore
    # (certificate checks for the web tools) is imported when the first web tool runs.
    # architect.speech (Architect's voice, "Architect.exe --speak-worker") imports sherpa_onnx, whose
    # compiled module and onnxruntime DLLs live in sherpa_onnx/lib.
    hiddenimports=["pystray._win32", "architect.main", "architect.app", "architect.gateway", "architect.remote",
                   "architect.extract", "architect.projects", "architect.tools.files", "architect.screen", "architect.winscreen",
                   "architect.speech", *collect_submodules("sherpa_onnx"),
                   *collect_submodules("pypdf"), *collect_submodules("truststore")],
    excludes=["tkinter", "unittest", "pydoc", "test", "lib2to3", "IPython", "numpy"],
    noarchive=False,
)
pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Architect",
    console=False,
    icon=str(ROOT / "packaging" / "architect.ico"),
    version=version_info,
    upx=False,  # UPX-packed files trigger more antivirus false positives
)
coll = COLLECT(exe, a.binaries, a.datas, name="Architect", upx=False)  # noqa: F821
