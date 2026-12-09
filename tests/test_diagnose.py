"""Tests for architect/diagnose.py ("Save a test report") and App.diagnose."""
from __future__ import annotations

import asyncio
import datetime as dt
import sys
from pathlib import Path
from typing import Any, Optional

import pytest

from architect import config
from architect import diagnose as d
from architect.schema import UserError
from architect.tools import defang

QWEN_TAGS = ("<|im_start|>", "<|im_end|>", "<tool_call>", "</tool_call>", "<tool_response>", "</tool_response>")


# ---------------------------------------------------------------------------
# Running checks and writing the file
# ---------------------------------------------------------------------------

async def test_each_check_runs_and_a_failure_stays_in_its_own_block():
    async def fine() -> list[str]:
        return ["Pass: all good."]

    async def cannot() -> list[str]:
        raise UserError("no model is loaded.")

    async def crash() -> list[str]:
        raise RuntimeError("boom with a secret path C:\\Users\\Alex")

    async def slow() -> list[str]:
        await asyncio.sleep(5)
        return ["never"]

    out = await d.run_checks([("A", fine), ("B", cannot), ("C", crash), ("D", slow), ("E", fine)], timeout=0.05)
    assert out == [("A", ["Pass: all good."]), ("B", ["Not run: no model is loaded."]),
                   ("C", ["Failed: RuntimeError. Details are in Architect's log."]),
                   ("D", ["Did not finish within 0 minutes."]), ("E", ["Pass: all good."])]


def test_render_is_plain_text_with_a_header_and_blocks():
    text = d.render([("Architect", "2.0.0"), ("Display scaling", "125 %")], [("Tool call", ["Pass: yes."])],
                    when=dt.datetime(2026, 12, 6, 9, 30))
    assert text.startswith("Architect test report\nMade 2026-12-06 09:30\n\nArchitect:       2.0.0\n")
    assert "Display scaling: 125 %" in text
    assert "\nTool call\n---------\nPass: yes.\n" in text
    assert "no chat text" in text


def test_report_path_never_overwrites(tmp_path):
    day = dt.date(2026, 12, 6)
    first = d.report_path(tmp_path, day)
    assert first.name == "Architect test report 2026-12-06.txt"
    d.save("one", first)
    second = d.report_path(tmp_path, day)
    assert second.name == "Architect test report 2026-12-06 (2).txt"
    assert first.read_text(encoding="utf-8").strip() == "one"


def test_the_desktop_is_found(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert d.desktop_folder({}, platform="linux") == tmp_path
    (tmp_path / "Desktop").mkdir()
    assert d.desktop_folder({}, platform="linux") == tmp_path / "Desktop"
    profile = tmp_path / "profile"
    (profile / "OneDrive" / "Desktop").mkdir(parents=True)
    monkeypatch.setattr(d, "_windows_desktop", lambda: None)
    assert d.desktop_folder({"USERPROFILE": str(profile)}, platform="win32") == profile / "OneDrive" / "Desktop"
    monkeypatch.setattr(d, "_windows_desktop", lambda: tmp_path / "Desktop")
    assert d.desktop_folder({"USERPROFILE": str(profile)}, platform="win32") == tmp_path / "Desktop"


# ---------------------------------------------------------------------------
# The forced tool call
# ---------------------------------------------------------------------------

def _completer(results: list[dict]):
    calls: list[dict] = []

    async def complete(model_id: str, messages: list[dict], on_delta: Any, *, extra: Optional[dict] = None) -> dict:
        calls.append({"model": model_id, "messages": messages, "extra": extra})
        return results[min(len(calls) - 1, len(results) - 1)]

    return complete, calls


def _call(name: str = d.TOOL_NAME, args: str = '{"colour": "green"}') -> dict:
    return {"toolCalls": [{"id": "c1", "name": name, "arguments": args}], "content": "", "finishReason": "tool_calls"}


async def test_tool_call_passes_and_asks_deterministically():
    complete, calls = _completer([_call()])
    lines = await d.tool_call_check(complete, "m", {"chat_template_kwargs": {"enable_thinking": False}})
    assert lines == ["Pass: the model called the test tool correctly."]
    extra = calls[0]["extra"]
    assert extra["tool_choice"] == {"type": "function", "function": {"name": d.TOOL_NAME}}
    assert (extra["temperature"], extra["top_k"], extra["seed"], extra["max_tokens"]) == (0, 1, 42, 128)
    assert extra["chat_template_kwargs"] == {"enable_thinking": False}
    assert calls[0]["messages"] == [{"role": "user", "content": d.TOOL_PROMPT}]


async def test_tool_call_gets_one_retry():
    complete, calls = _completer([{"content": "Green!", "toolCalls": []}, _call()])
    assert await d.tool_call_check(complete, "m") == ["Pass: the model called the test tool correctly (second try)."]
    assert len(calls) == 2


@pytest.mark.parametrize(("result", "why"), [
    ({"content": "Green", "toolCalls": []}, "answered with text"),
    ({**_call(), "toolCalls": [_call()["toolCalls"][0]] * 2}, "made 2 calls"),
    (_call(name="other"), "doesn't exist"),
    (_call(args="{colour: green"), "can't be read"),
    (_call(args='{"colour": "purple"}'), "isn't allowed"),
    (_call(args='["green"]'), "isn't allowed"),
])
async def test_tool_call_failures_are_named(result, why):
    complete, calls = _completer([result])
    lines = await d.tool_call_check(complete, "m")
    assert lines[0].startswith("Fail: ") and why in lines[0]
    assert len(calls) == d.MAX_TRIES


# ---------------------------------------------------------------------------
# The control-token check
# ---------------------------------------------------------------------------

def _tokenizer(tags):
    """A stand-in for llama.cpp's /tokenize: with parse_special, each tag is one token (-1);
    without, every character is a token."""
    async def tokenize(text: str, special: bool) -> list[int]:
        out: list[int] = []
        i = 0
        while i < len(text):
            hit = next((t for t in sorted(tags, key=len, reverse=True) if special and text.startswith(t, i)), None)
            if hit:
                out.append(-1)
                i += len(hit)
            else:
                out.append(ord(text[i]))
                i += 1
        return out

    return tokenize


async def test_control_tokens_pass_after_defang():
    lines = await d.control_token_check(_tokenizer(QWEN_TAGS), QWEN_TAGS)
    assert lines[0] == "Control tags in this model's template: 6."
    assert "read as control tokens (as expected)" in lines[1]
    assert lines[2].startswith("Pass:")
    sample = d.control_sample(QWEN_TAGS)
    assert all(t in sample for t in QWEN_TAGS) and all(t not in defang(sample, QWEN_TAGS) for t in QWEN_TAGS)


async def test_control_tokens_fail_when_a_tag_survives(monkeypatch):
    monkeypatch.setattr(d, "defang", lambda text, tags: text)  # (a protection that does nothing)
    lines = await d.control_token_check(_tokenizer(QWEN_TAGS), QWEN_TAGS)
    assert lines[-1].startswith("Fail:")


async def test_control_tokens_not_run_without_tags_or_tokenizer():
    with pytest.raises(UserError, match="no control tags"):
        await d.control_token_check(_tokenizer(()), ())

    async def none(text: str, special: bool) -> None:
        return None

    with pytest.raises(UserError, match="can't count tokens"):
        await d.control_token_check(none, QWEN_TAGS)


def test_search_lines():
    lines = d.search_lines([
        {"id": "ddg", "name": "DuckDuckGo", "ua": "browser", "status": 200, "results": 8},
        {"id": "ddg", "name": "DuckDuckGo", "ua": "honest", "status": 403, "blocked": True},
        {"id": "brave", "name": "Brave", "status": None},
        {"name": "SearXNG", "status": None, "error": "the address can't be reached"},
    ])
    assert lines == ["DuckDuckGo (as a browser): answered (8 results)", "DuckDuckGo (as Architect): blocked us",
                     "Brave: no answer", "SearXNG: failed: the address can't be reached"]
    assert d.search_lines([]) == ["No search service is set up."]


# ---------------------------------------------------------------------------
# App.diagnose
# ---------------------------------------------------------------------------

async def test_the_app_writes_a_report_to_the_desktop(tmp_path, monkeypatch):
    from architect.app import App

    app = App(config.Paths.at(tmp_path / "home"), headless=True, port=18484)
    desk = tmp_path / "Desktop"
    desk.mkdir()
    monkeypatch.setattr(d, "desktop_folder", lambda: desk)
    probed: list[Path] = []

    async def probe(save_dir: Path | None = None) -> list[dict]:
        probed.append(save_dir)
        return [{"id": "ddg", "name": "DuckDuckGo", "ua": "browser", "status": 200, "results": 5}]

    monkeypatch.setattr(app.toolkit.search, "probe", probe)

    async def check_pc() -> dict:  # (the real one moves the pointer: never in a test)
        return {"ok": True, "problems": [], "message": "This PC is ready for screen control.", "scaling": 125}

    monkeypatch.setattr(app.screen, "check_pc", check_pc)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(d, "save", lambda text, p: (p.write_text(text, encoding="utf-8"), p)[1])
    out = await app.diagnose()
    path = Path(out["path"])
    assert path.parent == desk and path.name.startswith("Architect test report ")
    assert out["message"] == f"Saved to your Desktop: {path.name}"
    text = path.read_text(encoding="utf-8")  # noqa: ASYNC240 - a test
    assert "Architect:" in text and "Model:" in text and "none loaded" in text
    assert "Not run: no model is loaded." in text
    assert "Display scaling: 125 %" in text and "This PC is ready for screen control." in text
    assert "DuckDuckGo (as a browser): answered (5 results)" in text
    assert probed == [path.with_suffix("")]
    assert app._diagnosing is False
    # A Desktop that refuses the file (Controlled folder access, a paused OneDrive): the report
    # goes to Architect's own folder, and the message says where.
    def refuse_desktop(text: str, p: Path) -> Path:
        if p.parent == desk:
            raise PermissionError(13, "Access is denied")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    monkeypatch.setattr(d, "save", refuse_desktop)
    out = await app.diagnose()
    spare = Path(out["path"])
    assert spare.parent == app.paths.data_dir / "reports" and spare.is_file()  # noqa: ASYNC240 - a test
    assert out["message"] == f"Your Desktop couldn't be written to, so the report is in {spare.parent}: {spare.name}"
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    assert d.can_write(tmp_path / "new" / "folder") and not d.can_write(blocker / "x")
    monkeypatch.setattr(d, "can_write", lambda folder: folder != desk)  # known before the checks run
    out = await app.diagnose()
    assert Path(out["path"]).parent == app.paths.data_dir / "reports"
    assert probed[-1] == Path(out["path"]).with_suffix("")  # the pages saved during the checks: there too
    # One at a time, and never while a reply is being written.
    monkeypatch.setattr(app.chat_manager, "busy", lambda: True)
    with pytest.raises(UserError) as refused:
        await app.diagnose()
    assert refused.value.status == 409
