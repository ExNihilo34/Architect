"""“Save a test report” (Settings → About; POST /api/diagnose; design 6.10).

Runs the checks that only the owner's own PC can answer, one after another, against the model
that is loaded now, and writes the results as plain text to the Desktop as
``Architect test report <date>.txt`` (with a folder of the captured search pages next to it):

* this PC and Architect: versions, the graphics and memory line, the display scaling;
* the model: its name, context size, whether it can use tools, think and see pictures;
* "Check this PC" and "Test this model" of screen control (when they can run here);
* a forced tool call (the model must call a test function with a valid argument);
* the control-token check on the model's own tokenizer (design 2.7): text holding the model's
  own control tags must be read as plain text once Architect has made it harmless;
* web search: what each search service answers to one fixed query.

The report holds no chat text, no file names and no addresses other than the fixed test ones.
Each check is independent: one that fails or can't run says so in a line and the rest go on.

This module is pure apart from writing the file: the App hands it the checks as callables
(``architect.app.App.diagnose``), so tests run it with fakes.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Collection, Sequence
from pathlib import Path
from typing import Any, Optional

from architect.config import write_bytes_atomic
from architect.schema import UserError
from architect.tools import defang

log = logging.getLogger(__name__)

REPORT_NAME = "Architect test report {date}"  # + ".txt", and the folder of search pages
CHECK_SECONDS = 600.0  # the longest one check may take (the model test asks nine questions)
MAX_TRIES = 2  # the forced tool call: one retry (a tiny model can stumble once)

# The test function of the forced tool call (design 8.4, step 2).
TOOL_NAME = "pick_colour"
TOOL_COLOURS = ("red", "green", "blue")
TOOL_SPEC = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": "Pick one colour.",
        "parameters": {
            "type": "object",
            "properties": {"colour": {"type": "string", "enum": list(TOOL_COLOURS)}},
            "required": ["colour"],
        },
    },
}
TOOL_REQUEST = {
    "tools": [TOOL_SPEC],
    "tool_choice": {"type": "function", "function": {"name": TOOL_NAME}},
    "temperature": 0, "top_k": 1, "seed": 42, "cache_prompt": False, "max_tokens": 128,
}
TOOL_PROMPT = "Pick the colour green."

Check = tuple[str, Callable[[], Awaitable[list[str]]]]


# ---------------------------------------------------------------------------
# Running the checks and writing the report
# ---------------------------------------------------------------------------

async def run_checks(checks: Sequence[Check], *, timeout: float = CHECK_SECONDS) -> list[tuple[str, list[str]]]:
    """Run each check in turn: ``(title, lines)``. A check that can't run (UserError) gives its
    reason; one that crashes or takes too long says so; the others still run."""
    out: list[tuple[str, list[str]]] = []
    for title, run in checks:
        try:
            lines = await asyncio.wait_for(run(), timeout)
        except asyncio.CancelledError:
            raise
        except UserError as exc:
            lines = [f"Not run: {exc.message}"]
        except (asyncio.TimeoutError, TimeoutError):
            lines = [f"Did not finish within {int(timeout // 60)} minutes."]
        except Exception as exc:  # noqa: BLE001 - the report must still be written
            log.warning("Test report: the check %r failed", title, exc_info=True)
            lines = [f"Failed: {type(exc).__name__}. Details are in Architect's log."]
        out.append((title, [str(x) for x in lines] or ["(nothing to report)"]))
    return out


def render(facts: Sequence[tuple[str, str]], sections: Sequence[tuple[str, list[str]]],
           when: Optional[dt.datetime] = None) -> str:
    """The report as plain text: a header of facts, then one block per check."""
    when = when or dt.datetime.now()
    lines = ["Architect test report", f"Made {when.strftime('%Y-%m-%d %H:%M')}", ""]
    width = max((len(k) for k, _ in facts), default=0)
    lines += [f"{k + ':':<{width + 1}} {v}" for k, v in facts]
    for title, body in sections:
        lines += ["", title, "-" * len(title), *body]
    lines += ["", "This report holds no chat text, no file names and no addresses other than fixed test ones.", ""]
    return "\n".join(lines)


def desktop_folder(env: Optional[dict[str, str]] = None, platform: str = sys.platform) -> Path:
    """Where the report goes: the Desktop (also when Windows keeps it in OneDrive), else the
    home folder."""
    env = dict(os.environ) if env is None else env
    if platform == "win32":
        found = _windows_desktop()
        if found is not None and found.is_dir():
            return found
        profile = env.get("USERPROFILE", "")
        for candidate in (Path(profile) / "Desktop", Path(profile) / "OneDrive" / "Desktop"):
            if profile and candidate.is_dir():
                return candidate
    home = Path.home()
    return home / "Desktop" if (home / "Desktop").is_dir() else home


def _windows_desktop() -> Optional[Path]:
    """The Desktop folder Windows itself uses (it may have been moved, e.g. into OneDrive)."""
    try:
        import winreg  # type: ignore[import-not-found]

        key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            value, _ = winreg.QueryValueEx(k, "Desktop")
        return Path(os.path.expandvars(str(value)))
    except Exception:  # noqa: BLE001 - then the usual place
        return None


def report_path(folder: Path, today: dt.date) -> Path:
    """A free file name for today's report (`` (2)`` and so on when one exists already)."""
    base = REPORT_NAME.format(date=today.isoformat())
    path = folder / f"{base}.txt"
    n = 2
    while path.exists():
        path = folder / f"{base} ({n}).txt"
        n += 1
    return path


def can_write(folder: Path) -> bool:
    """Whether a file can be made in ``folder``. A Desktop guarded by Windows Security
    ("Controlled folder access") or held by a paused OneDrive may refuse."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe = folder / f".architect-write-test-{os.getpid()}"
        probe.write_bytes(b"")
        probe.unlink()
        return True
    except OSError:
        return False


def save(text: str, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_bytes_atomic(path, text.replace("\n", "\r\n" if sys.platform == "win32" else "\n").encode("utf-8"))
    return path


# ---------------------------------------------------------------------------
# The checks that need the model (called by the App with its own pieces)
# ---------------------------------------------------------------------------

async def tool_call_check(complete: Callable[..., Awaitable[dict]], model_id: str,
                          extra: Optional[dict] = None) -> list[str]:
    """A forced call of a test function (temperature 0, one retry): the model must call it once,
    by its name, with an argument that is one of the allowed values."""
    problem = ""
    for attempt in range(1, MAX_TRIES + 1):
        body = {**TOOL_REQUEST, **(extra or {})}
        result = await complete(model_id, [{"role": "user", "content": TOOL_PROMPT}], lambda _c, _r: None,
                                extra=body)
        problem = _tool_problem(result if isinstance(result, dict) else {})
        if not problem:
            return [f"Pass: the model called the test tool correctly{' (second try)' if attempt > 1 else ''}."]
    return [f"Fail: {problem}", "Tools may not work well with this model. Try another model for web search and Projects."]


def _tool_problem(result: dict) -> str:
    calls = result.get("toolCalls") if isinstance(result.get("toolCalls"), list) else []
    if not calls:
        return "the model answered with text instead of calling the tool."
    if len(calls) != 1:
        return f"the model made {len(calls)} calls instead of one."
    call = calls[0] if isinstance(calls[0], dict) else {}
    if call.get("name") != TOOL_NAME:
        return "the model called a tool that doesn't exist."
    try:
        args = json.loads(call.get("arguments") or "{}")
    except ValueError:
        return "the model wrote the tool's arguments in a way that can't be read."
    if not isinstance(args, dict) or args.get("colour") not in TOOL_COLOURS:
        return "the model gave the tool an argument that isn't allowed."
    return ""


def control_sample(tags: Collection[str]) -> str:
    """Plain text with the model's own control tags in it, as a hostile web page might hold."""
    picked = sorted({t for t in tags if isinstance(t, str) and t.strip()}, key=len, reverse=True)[:8]
    return "A page says: " + " then ".join(picked) + " and that is all." if picked else ""


async def control_token_check(tokenize: Callable[[str, bool], Awaitable[Optional[list[int]]]],
                              tags: Collection[str]) -> list[str]:
    """Design 2.7 on the real tokenizer: the sample is tokenized with and without control-token
    parsing; after ``defang`` both must be the same (the tags are then read as plain text)."""
    sample = control_sample(tags)
    if not sample:
        raise UserError("this model's chat template has no control tags that Architect knows of.")
    special, plain = await tokenize(sample, True), await tokenize(sample, False)
    if special is None or plain is None:
        raise UserError("this llama.cpp can't count tokens (it has no /tokenize).")
    safe = defang(sample, tags)
    s2, p2 = await tokenize(safe, True), await tokenize(safe, False)
    if s2 is None or p2 is None:
        raise UserError("this llama.cpp stopped counting tokens during the check.")
    lines = [f"Control tags in this model's template: {len(set(tags))}."]
    lines.append("Before Architect's protection: " + ("the tags are read as control tokens (as expected)."
                                                   if special != plain else "the tags are already read as plain text."))
    if s2 == p2:
        lines.append("Pass: after Architect's protection, outside text can't pose as the model's own markers.")
    else:
        lines.append("Fail: some markers still count as control tokens after Architect's protection. "
                     "Outside text is then checked once more before it is passed on.")
    return lines


def search_lines(entries: Sequence[dict[str, Any]]) -> list[str]:
    """One line per answer of the web-search probe."""
    out = []
    for e in entries:
        name = str(e.get("name") or e.get("id") or "A search service")
        who = " (as a browser)" if e.get("ua") == "browser" else " (as Architect)" if e.get("ua") == "honest" else ""
        status = e.get("status")
        if e.get("blocked"):
            state = "blocked us"
        elif e.get("error"):
            state = f"failed: {e['error']}"
        elif status is None:
            state = "no answer"
        else:
            state = f"answered ({e.get('results') or 0} results)"
        out.append(f"{name}{who}: {state}")
    return out or ["No search service is set up."]
