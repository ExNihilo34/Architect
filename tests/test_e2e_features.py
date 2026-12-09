"""tools/e2e_real.py step 5 (check_features: the 2.0 features with the real model) against the real
App and the real gateway on a loopback port, with tools/mockllama.py as llama.cpp. The real run
on CI uses a real llama.cpp build and a tiny model; this checks the script itself (the routes,
the shapes it reads, the order of a queue) so that a mistake in it is found here, not there.
The checks use blocking urllib like the real run, so they run in a thread while the event loop
serves the gateway."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from aiohttp import web

from architect import diagnose as diagnose_mod
from architect.gateway import create_app
from tests.test_app import loaded_in_architect_and_llama, local, make_app, read_as_text, watching  # noqa: F401
from tests.test_e2e_real import WEB_DIR, e2e
from tests.test_llamasrv import free_port

MID = "qwen3.6-local"


async def served(make_app, tmp_path: Path, monkeypatch) -> tuple[Any, int, list]:  # noqa: F811
    """A real App in toolkit test mode with mockllama, behind the real gateway on a free port."""
    monkeypatch.setenv(e2e.TEST_TOOLS_ENV, "1")
    ns = await make_app(router=True, speed=3.0, local_models=[local(MID, str(tmp_path / "q.gguf"))])
    app = ns.app
    assert app.testing is True
    app.project_store._extract = read_as_text  # (tests/test_extract.py covers the reader)
    desk = tmp_path / "Desktop"
    desk.mkdir()
    monkeypatch.setattr(diagnose_mod, "desktop_folder", lambda: desk)

    async def probe(save_dir: Path | None = None) -> list[dict]:  # no connection leaves the PC
        return [{"id": "ddg", "name": "DuckDuckGo", "ua": "browser", "status": 200, "results": 5}]

    monkeypatch.setattr(app.toolkit.search, "probe", probe)
    app.threads.start()  # (as App.start() does: threads work by themselves)
    port = free_port()
    runner = web.AppRunner(create_app(app, port=port, devices_path=tmp_path / "devices.json", web_dir=WEB_DIR,
                                      version="2.0.0"), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return ns, port, [runner]


async def test_the_feature_checks_pass_against_architect(make_app, tmp_path: Path, monkeypatch) -> None:  # noqa: F811
    ns, port, runners = await served(make_app, tmp_path, monkeypatch)
    app = ns.app
    steps: list[tuple[str, dict]] = []
    # The mock echoes the start of a question in its heading: asking about "red" stands in for a
    # model that read the file.
    monkeypatch.setattr(e2e, "PROJECT_QUESTION", "Are the roof tiles red?")
    # A reply long enough to still be running when "Send now" is pressed, also on a slow runner.
    monkeypatch.setattr(e2e, "LONG_PROMPT", e2e.LONG_PROMPT + " mock:long")
    try:
        async with watching(app):
            await app.select_model(MID)
            await loaded_in_architect_and_llama(ns, MID)
            await asyncio.to_thread(e2e.check_features, e2e.Client(port), lambda name, **info: steps.append((name, info)),
                                    model_id=e2e.TINY_MODELS[0], source=True)
    finally:
        await app.threads.close()
        for r in runners:
            await r.cleanup()
    names = [name for name, _ in steps]
    assert names == ["2.0 features listed", "test report", "tool loop", "thinking level", "project", "queue",
                     "2.1 memory, artifacts and threads"], steps
    info = dict(steps)
    assert info["2.0 features listed"]["tools"] is True and info["2.0 features listed"]["contextSize"] > 0
    assert info["test report"]["results"]["Tool call"].startswith("Pass")
    assert info["tool loop"]["reply"].startswith("The tool said:") and e2e.TEST_CODE in info["tool loop"]["reply"]
    assert info["thinking level"]["reasoningChars"] > 0
    assert not list((tmp_path / "Desktop").iterdir())  # the report was deleted again


async def test_a_model_without_tools_skips_the_tool_checks_unless_it_is_the_expected_one(
        make_app, tmp_path: Path, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv(e2e.TEST_TOOLS_ENV, "1")
    mid = "qwen3.6-notools"
    ns = await make_app(router=True, speed=3.0, local_models=[local(mid, str(tmp_path / "q.gguf"))])
    app = ns.app
    port = free_port()
    runner = web.AppRunner(create_app(app, port=port, devices_path=tmp_path / "devices.json", web_dir=WEB_DIR,
                                      version="2.0.0"), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    try:
        async with watching(app):
            await app.select_model(mid)
            await loaded_in_architect_and_llama(ns, mid)
            c = e2e.Client(port)
            facts = await asyncio.to_thread(e2e.check_model_facts, c)
            assert facts["tools"] is False and facts["contextSize"] > 0
            try:
                await asyncio.to_thread(e2e.check_features, c, lambda name, **info: None,
                                        model_id=e2e.TINY_MODELS[0], source=True)
            except e2e.Fail as exc:
                assert "should use tools" in str(exc)
            else:
                raise AssertionError("the expected test model must use tools")
    finally:
        await runner.cleanup()


def test_a_report_is_read_block_by_block() -> None:
    text = diagnose_mod.render([("Architect", "2.0.0")], [
        ("Tool call", ["Pass: the model called the test tool correctly."]),
        ("Control tokens", ["Control tags in this model's template: 6.", "Pass: after protection."]),
        ("Web search", [])])
    blocks = e2e.parse_report(text.replace("\n", "\r\n"))
    assert blocks == {"Tool call": ["Pass: the model called the test tool correctly."],
                      "Control tokens": ["Control tags in this model's template: 6.", "Pass: after protection."],
                      "Web search": ["This report holds no chat text, no file names and no addresses other than "
                                     "fixed test ones."]}
