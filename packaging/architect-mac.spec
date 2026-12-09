# PyInstaller spec for Architect.app (macOS, Apple silicon).
# Build from the repository root:  pyinstaller packaging/architect-mac.spec --noconfirm --clean
# Output: dist/Architect.app. CI then puts whisper-server (built with Metal) into
# Architect.app/Contents/Resources/whisper/, signs the app ad hoc and zips it with ditto.
import re
from pathlib import Path

from PyInstaller.utils.hooks import collect_dynamic_libs, collect_submodules

ROOT = Path(SPECPATH).parent  # noqa: F821 (SPECPATH is provided by PyInstaller)
VERSION = re.search(r'__version__\s*=\s*"([^"]+)"', (ROOT / "architect" / "__init__.py").read_text()).group(1)
ICNS = ROOT / "packaging" / "architect.icns"  # made by make_icons.py --icns (CI)

a = Analysis(  # noqa: F821
    [str(ROOT / "packaging" / "launcher.py")],
    pathex=[str(ROOT)],
    datas=[(str(ROOT / "architect" / "web"), "architect/web")],
    binaries=collect_dynamic_libs("sherpa_onnx"),
    hiddenimports=["pystray._darwin", "architect.main", "architect.app", "architect.gateway", "architect.remote",
                   "architect.extract", "architect.projects", "architect.tools.files", "architect.screen",
                   "architect.macscreen", "architect.macsys", "architect.speech",
                   *collect_submodules("sherpa_onnx"), *collect_submodules("pypdf"),
                   *collect_submodules("truststore")],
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
    argv_emulation=False,
    target_arch="arm64",
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="Architect", upx=False)  # noqa: F821
app = BUNDLE(  # noqa: F821
    coll,
    name="Architect.app",
    icon=str(ICNS) if ICNS.is_file() else None,
    bundle_identifier="com.exnihilo34.architect",
    version=VERSION,
    info_plist={
        "CFBundleName": "Architect",
        "CFBundleDisplayName": "Architect",
        "CFBundleShortVersionString": VERSION,
        "CFBundleVersion": VERSION,
        "LSMinimumSystemVersion": "13.0",
        # A menu bar app: an icon at the top of the screen, no Dock icon (like the Windows tray).
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
        "NSMicrophoneUsageDescription": "Architect listens only while you hold the microphone button, "
                                        "to turn your speech into text on this Mac.",
        "NSAppleEventsUsageDescription": "Architect shows its questions and messages in standard Mac dialogs.",
        "NSLocalNetworkUsageDescription": "Architect talks to your other computers running Architect, "
                                          "to share their memory for big AI models.",
    },
)
