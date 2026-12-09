import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from architect.config import ENV_HOME, LEGACY_ENV_HOME  # noqa: E402 - needs the sys.path entry above

os.environ.setdefault(ENV_HOME, str(ROOT / ".pytest-architect-home"))
# The old name is also Architect Database's own variable: one set on a developer's PC must not
# change which folder the tests use. tests/test_main.py covers the legacy rule itself.
os.environ.pop(LEGACY_ENV_HOME, None)

import pytest  # noqa: E402

from architect import artifacts as _artifacts  # noqa: E402

ARTIFACT_GUIDE = _artifacts.GUIDE  # the real text, for the tests that are about it


@pytest.fixture(autouse=True)
def _plain_system_message(request, monkeypatch):
    """Since Architect 2.1 every reply's system message tells the model how to make an artifact.
    The tests written before that describe requests without it, and most tests are not about
    it, so the text is empty unless a test asks for it with ``@pytest.mark.artifact_guide``."""
    if request.node.get_closest_marker("artifact_guide") is None:
        monkeypatch.setattr(_artifacts, "GUIDE", "")


@pytest.fixture(autouse=True)
def _not_a_mac_unless_asked(monkeypatch):
    """winsys takes its macOS branches when ``IS_MAC`` is True. The tests that are about the Mac
    set it themselves (tests/test_macsys.py); every other test describes Windows or the plain
    fallback, the same on a Mac as on Linux, and must never put up a real Mac dialog or write a
    real LaunchAgent."""
    from architect import winsys

    monkeypatch.setattr(winsys, "IS_MAC", False)
