# PyInstaller spec for Oracle.exe (one-folder, windowed).
# Build from the repository root:  pyinstaller packaging/oracle.spec --noconfirm --clean
# Output: dist/Oracle/Oracle.exe (+ _internal/). The installer (installer.iss) packs that folder.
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
VERSION = re.search(r'__version__\s*=\s*"([^"]+)"', (ROOT / "oracle" / "__init__.py").read_text()).group(1)
nums = tuple(int(x) for x in re.findall(r"\d+", VERSION)[:3]) + (0,)
nums = (nums + (0, 0, 0, 0))[:4]

version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=nums, prodvers=nums, mask=0x3F, flags=0x0, OS=0x40004,
                      fileType=0x1, subtype=0x0, date=(0, 0)),
    kids=[
        StringFileInfo([StringTable("040904B0", [
            StringStruct("CompanyName", "ExNihilo34"),
            StringStruct("FileDescription", "Oracle - your private AI"),
            StringStruct("FileVersion", VERSION),
            StringStruct("InternalName", "Oracle"),
            StringStruct("LegalCopyright", "Copyright (c) 2026 ExNihilo34"),
            StringStruct("OriginalFilename", "Oracle.exe"),
            StringStruct("ProductName", "Oracle"),
            StringStruct("ProductVersion", VERSION),
        ])]),
        VarFileInfo([VarStruct("Translation", [1033, 1200])]),
    ],
)

a = Analysis(  # noqa: F821
    [str(ROOT / "packaging" / "launcher.py")],
    pathex=[str(ROOT)],
    datas=[(str(ROOT / "oracle" / "web"), "oracle/web")],
    binaries=collect_dynamic_libs("sherpa_onnx"),
    # launcher.py imports oracle.main (and, for --cleanup-remote, oracle.remote) inside functions;
    # oracle.main imports oracle.extract only for "Oracle.exe --extract", which imports pypdf
    # only when a PDF is read (and pypdf picks some of its own modules at run time). truststore
    # (certificate checks for the web tools) is imported when the first web tool runs.
    # oracle.speech (Oracle's voice, "Oracle.exe --speak-worker") imports sherpa_onnx, whose
    # compiled module and onnxruntime DLLs live in sherpa_onnx/lib.
    hiddenimports=["pystray._win32", "oracle.main", "oracle.app", "oracle.gateway", "oracle.remote",
                   "oracle.extract", "oracle.projects", "oracle.tools.files", "oracle.screen", "oracle.winscreen",
                   "oracle.speech", *collect_submodules("sherpa_onnx"),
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
    name="Oracle",
    console=False,
    icon=str(ROOT / "packaging" / "oracle.ico"),
    version=version_info,
    upx=False,  # UPX-packed files trigger more antivirus false positives
)
coll = COLLECT(exe, a.binaries, a.datas, name="Oracle", upx=False)  # noqa: F821
