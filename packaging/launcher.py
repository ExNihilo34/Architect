"""PyInstaller entry point for Architect.exe (same as ``python -m architect``).

One extra mode, run by the uninstaller (installer.iss, [UninstallRun]):

    Architect.exe --cleanup-remote

removes the Tailscale Serve share that Architect's remote access set up
(``tailscale serve --bg`` outlives Architect, so after an uninstall nothing else
would ever switch it off). Exactly as when the user turns remote access off in
Architect, the share is removed only when it points at Architect's own port
(``http://127.0.0.1:<port from config.json>``); anything else shared through
Tailscale is left alone. It also forgets which version was installed (see
forget_install). It never starts Architect itself and always exits quickly.

Architect.exe is a windowed program: an exception that escaped from here would be
shown by PyInstaller as an "Unhandled exception in script" window with a Python
traceback. run() therefore reports any unexpected error the way Architect reports
its other fatal errors: in the log, and as one plain message box.
"""

from __future__ import annotations

import sys
from typing import Any, Optional

CLEANUP_REMOTE = "--cleanup-remote"
MSG_CRASHED = "Architect stopped because of an unexpected error. Details are in the log:\n{log}"


async def _cleanup_remote(ts: Any, paths: Any) -> int:
    from architect import remote
    from architect.config import normalize, read_json

    data = read_json(paths.config, {})
    port = normalize(data if isinstance(data, dict) else {})["port"]
    manager = remote.RemoteManager(ts if ts is not None else remote.Tailscale(), port,
                                   state_path=paths.remote_state)
    try:
        status = await manager.apply("off")  # removes the share only if it points at Architect
    finally:
        await manager.close()
    return 0 if status.get("state") == "off" else 1


def cleanup_remote(ts: Any = None, paths: Any = None) -> int:
    """Remove Architect's Tailscale Serve share, if there is one. 0 = nothing of Architect's is
    shared any more (or Tailscale isn't installed); 1 = it couldn't be checked or removed.
    Never raises: the uninstaller must go on either way."""
    import asyncio

    try:
        from architect.config import Paths

        return asyncio.run(_cleanup_remote(ts, paths if paths is not None else Paths.default()))
    except Exception:  # noqa: BLE001
        return 1


def forget_install(paths: Any = None) -> None:
    """Forget which version of Architect was installed (config.json's ``installedVersion``).

    The uninstaller removes Architect's "start with Windows" registration but keeps the data
    folder. Architect registers it again on the first start after an install, which it tells by
    this marker: left in place, installing the same version again would find nothing to do,
    and Architect would then show (and save) "Start with Windows" as off. The setting itself is
    not touched. A config.json that is missing, damaged or can't be read is left exactly as it
    is. Never raises."""
    try:
        import json
        import time

        from architect.config import ConfigStore, Paths

        paths = paths if paths is not None else Paths.default()
        data: Any = None
        for _ in range(5):
            try:
                data = json.loads(paths.config.read_text(encoding="utf-8"))
                break
            except (FileNotFoundError, ValueError):
                return  # no settings file, or a damaged one
            except OSError:
                time.sleep(0.2)  # another program (a virus scanner, a backup) has it open for a moment
        if not isinstance(data, dict) or not data.get("installedVersion"):
            return
        store = ConfigStore(paths.config)
        if not store.unreadable:
            store.update(lambda c: c.__setitem__("installedVersion", ""))
    except Exception:  # noqa: BLE001
        pass


def _report_crash() -> None:
    """Log the exception being handled and tell the user in plain words. Never raises."""
    try:
        import logging
        import os

        from architect.config import Paths

        log_path = Paths.default().logs_dir / "architect.log"
        root = logging.getLogger()
        target = os.path.normcase(os.path.abspath(log_path))
        if not any(isinstance(h, logging.FileHandler) and os.path.normcase(h.baseFilename) == target
                   for h in root.handlers):  # it happened before Architect set up its log
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                handler: logging.Handler = logging.FileHandler(log_path, encoding="utf-8")
                handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                                                       "%Y-%m-%d %H:%M:%S"))
                root.addHandler(handler)
            except OSError:
                pass
        logging.getLogger("architect").critical("Architect stopped because of an unexpected error", exc_info=True)
        from architect import winsys

        winsys.show_error("Architect", MSG_CRASHED.format(log=log_path))
    except Exception:  # noqa: BLE001
        pass


def _quiet_error_boxes() -> None:
    """No "System Error" boxes from Windows itself, for Architect.exe and the programs it starts
    (winsys.quiet_error_boxes; main() does it too, for ``python -m architect``). Never raises."""
    try:
        from architect import winsys

        winsys.quiet_error_boxes()
    except Exception:  # noqa: BLE001
        pass


def run(argv: Optional[list[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    _quiet_error_boxes()
    if CLEANUP_REMOTE in args:  # run hidden by the uninstaller: never a message box
        code = cleanup_remote()
        forget_install()
        return code
    try:
        from architect.main import main

        return main(argv)
    except Exception:  # noqa: BLE001 - never PyInstaller's traceback window
        _report_crash()
        return 1


if __name__ == "__main__":
    raise SystemExit(run())
