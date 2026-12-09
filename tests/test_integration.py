"""Whole-app integration test: the real App, gateway, supervisor and chat engine,
with tools/mockllama.py standing in for llama-server. Talks to Architect over HTTP
exactly like the web app does."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import sys
import time
from pathlib import Path

import aiohttp
import pytest

from architect.config import Paths

ROOT = Path(__file__).resolve().parent.parent
MOCK = ROOT / "tools" / "mockllama.py"
MOCK_CACHE_MODEL = "ggml-org/tiny-mock-GGUF:Q4_K_M"

pytestmark = pytest.mark.skipif(not MOCK.exists(), reason="tools/mockllama.py not present")


@pytest.fixture(autouse=True)
def _strict_mock(monkeypatch):
    """The mock refuses command-line flags and preset keys llama.cpp b12939 wouldn't take, so these
    tests also check what Architect passes to llama-server."""
    monkeypatch.setenv("MOCKLLAMA_STRICT", "1")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _wait(fn, timeout: float, what: str, interval: float = 0.1):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = await fn()
        if last:
            return last
        await asyncio.sleep(interval)
    raise AssertionError(f"timed out waiting for {what}; last={last!r}")


class Http:
    def __init__(self, session: aiohttp.ClientSession, port: int):
        self.s = session
        self.base = f"http://127.0.0.1:{port}"

    async def json(self, method: str, path: str, body=None, expect: int | None = None, headers=None):
        h = {"Origin": self.base}
        h.update(headers or {})
        if body is None and method != "GET":
            body = {}  # Architect requires a JSON content type on every change, even without data
        async with self.s.request(method, self.base + path, json=body, headers=h) as r:
            data = await r.json(content_type=None)
            if expect is not None:
                assert r.status == expect, (path, r.status, data)
            elif r.status >= 300:
                raise AssertionError(f"{method} {path} -> {r.status}: {data}")
            return data

    async def status(self):
        return await self.json("GET", "/api/status")


@pytest.fixture
async def architect_app(tmp_path):
    from architect.app import App

    port = _free_port()
    app = App(Paths.at(tmp_path / "home"), headless=True, port=port, server_path_override=str(MOCK))
    await app.start()
    try:
        yield app, port
    finally:
        await asyncio.wait_for(app.stop(), 30)


async def test_full_flow_select_chat_stream_and_passthrough(architect_app):
    app, port = architect_app
    async with aiohttp.ClientSession() as s:
        c = Http(s, port)
        assert (await c.json("GET", "/api/ping"))["app"] == "architect"
        auth = await c.json("GET", "/api/auth")
        assert auth["authenticated"] and auth["local"]

        await _wait(lambda: _server_running(c), 30, "the mock llama-server to run")
        models = await _wait(lambda: _models_with(c, MOCK_CACHE_MODEL), 15, "the mock cache model")
        assert any(m["id"] == MOCK_CACHE_MODEL for m in models)

        # Select -> loading -> loaded, and the choice is remembered.
        await c.json("POST", "/api/models/select", {"id": MOCK_CACHE_MODEL}, expect=202)
        st = await _wait(lambda: _model_state(c, "loaded"), 20, "the model to load")
        assert st["model"]["id"] == MOCK_CACHE_MODEL
        assert app.config.get()["lastModelId"] == MOCK_CACHE_MODEL

        # Chat: send, then follow the stream to the end.
        chat = await c.json("POST", "/api/chats", {"title": "", "systemPrompt": ""})
        sent = await c.json("POST", f"/api/chats/{chat['id']}/send", {"content": "Please think, then answer"})
        assistant_id = sent["assistantId"]
        events = []
        async with s.get(f"{c.base}/api/chats/{chat['id']}/stream", headers={"Accept": "text/event-stream"}) as r:
            assert r.status == 200
            assert r.headers["Content-Type"].startswith("text/event-stream")
            async for raw in r.content:
                line = raw.decode().strip()
                if not line.startswith("data:"):
                    continue
                ev = json.loads(line[5:])
                events.append(ev)
                if ev["type"] in ("done", "error"):
                    break
        types = [e["type"] for e in events]
        assert types[0] in ("snapshot", "idle", "delta"), types
        assert types[-1] == "done", events[-1]
        final = events[-1]["message"]
        assert final["id"] == assistant_id and final["content"].strip()
        assert final.get("reasoning"), "mock streams reasoning when the prompt contains 'think'"
        assert final.get("stats", {}).get("completionTokens", 0) > 0

        saved = await c.json("GET", f"/api/chats/{chat['id']}")
        assert [m["role"] for m in saved["messages"]][-2:] == ["user", "assistant"]
        assert not saved["messages"][-1].get("pending")
        summaries = await c.json("GET", "/api/chats")
        assert summaries[0]["id"] == chat["id"] and summaries[0]["title"]

        # OpenAI-compatible passthrough with an unknown model name -> current model.
        v1 = await c.json("GET", "/v1/models")
        assert v1["data"]
        comp = await c.json("POST", "/v1/chat/completions",
                            {"model": "gpt-whatever", "messages": [{"role": "user", "content": "hi"}]})
        assert comp["choices"][0]["message"]["content"]

        # A request that looks remote needs pairing.
        await c.json("GET", "/api/status", expect=401, headers={"X-Forwarded-For": "100.64.1.2"})

        # Unload frees the model.
        await c.json("POST", "/api/models/unload", expect=202)
        await _wait(lambda: _model_state(c, "unloaded"), 15, "the model to unload")


async def test_message_sent_while_model_loads_is_answered(architect_app):
    """The 60-second promise: you can type before the model is ready."""
    app, port = architect_app
    async with aiohttp.ClientSession() as s:
        c = Http(s, port)
        await _wait(lambda: _server_running(c), 30, "the mock llama-server to run")
        await _wait(lambda: _models_with(c, MOCK_CACHE_MODEL), 15, "the mock cache model")
        await c.json("POST", "/api/models/select", {"id": MOCK_CACHE_MODEL}, expect=202)
        chat = await c.json("POST", "/api/chats", {})
        await c.json("POST", f"/api/chats/{chat['id']}/send", {"content": "hello"})

        async def finished():
            ch = await c.json("GET", f"/api/chats/{chat['id']}")
            last = ch["messages"][-1]
            return last if last["role"] == "assistant" and not last.get("pending") else None

        last = await _wait(finished, 30, "the queued message to be answered", 0.2)
        assert last["content"].strip() and not last.get("error")


async def test_restart_reloads_last_model(tmp_path):
    from architect.app import App

    home = Paths.at(tmp_path / "home")
    port = _free_port()
    app = App(home, headless=True, port=port, server_path_override=str(MOCK))
    await app.start()
    try:
        async with aiohttp.ClientSession() as s:
            c = Http(s, port)
            await _wait(lambda: _server_running(c), 30, "server")
            await _wait(lambda: _models_with(c, MOCK_CACHE_MODEL), 15, "model list")
            await c.json("POST", "/api/models/select", {"id": MOCK_CACHE_MODEL}, expect=202)
            await _wait(lambda: _model_state(c, "loaded"), 20, "load")
    finally:
        await asyncio.wait_for(app.stop(), 30)

    port2 = _free_port()
    app2 = App(home, headless=True, port=port2, server_path_override=str(MOCK))
    t0 = time.monotonic()
    await app2.start()
    try:
        async with aiohttp.ClientSession() as s:
            c = Http(s, port2)
            st = await _wait(lambda: _model_state(c, "loaded"), 30, "the last model to load by itself")
            assert st["model"]["id"] == MOCK_CACHE_MODEL
            assert time.monotonic() - t0 < 30
    finally:
        await asyncio.wait_for(app2.stop(), 30)


async def test_load_settings_on_a_download_survive_a_restart_and_delete(architect_app):
    """A load-time setting on a downloaded model makes llama.cpp list it as a "preset" model from
    its next start on; Architect must still show it as a download and be able to delete it."""
    app, port = architect_app
    async with aiohttp.ClientSession() as s:
        c = Http(s, port)
        await _wait(lambda: _server_running(c), 30, "the mock llama-server to run")
        await _wait(lambda: _models_with(c, MOCK_CACHE_MODEL), 15, "the mock cache model")
        await c.json("POST", "/api/models/select", {"id": MOCK_CACHE_MODEL}, expect=202)
        await _wait(lambda: _model_state(c, "loaded"), 20, "the model to load")
        saved = await c.json("POST", "/api/models/settings",
                             {"id": MOCK_CACHE_MODEL, "settings": {"contextSize": 2048, "temperature": 0.5}})
        assert saved["settings"]["contextSize"] == 2048
        await c.json("POST", "/api/server/restart", expect=202)
        await _wait(lambda: _router_source(app, MOCK_CACHE_MODEL, "preset"), 30, "llama.cpp to restart")
        await _wait(lambda: _model_state(c, "loaded"), 20, "the model to load again")
        listed = {m["id"]: m for m in (await c.json("GET", "/api/models"))["models"]}
        assert listed[MOCK_CACHE_MODEL]["source"] == "cache"
        assert (await c.status())["firstRun"] is False

        await c.json("DELETE", f"/api/models?id={MOCK_CACHE_MODEL}")
        ids = {m["id"] for m in (await c.json("GET", "/api/models"))["models"]}
        assert MOCK_CACHE_MODEL not in ids
        assert MOCK_CACHE_MODEL not in app.config.get()["models"]


SECOND_MODEL = "acme/second-GGUF:Q4_K_M"


@pytest.fixture
def slow_unload(monkeypatch):
    """A model takes a while to leave memory, as with the real llama.cpp: until then it counts as
    the one running model and a load of another one is refused."""
    monkeypatch.setenv("MOCKLLAMA_UNLOAD_SECONDS", "1.5")


async def _first_loaded_second_downloaded(c: Http) -> None:
    await _wait(lambda: _server_running(c), 30, "the mock llama-server to run")
    await _wait(lambda: _models_with(c, MOCK_CACHE_MODEL), 15, "the mock cache model")
    await c.json("POST", "/api/models/select", {"id": MOCK_CACHE_MODEL}, expect=202)
    await _wait(lambda: _model_state(c, "loaded"), 20, "the first model to load")
    await c.json("POST", "/api/models/download", {"id": SECOND_MODEL}, expect=202)

    async def downloaded():
        listed = {m["id"]: m for m in (await c.json("GET", "/api/models"))["models"]}
        return listed.get(SECOND_MODEL, {}).get("state") == "unloaded"

    await _wait(downloaded, 30, "the second model to download")


async def test_switching_to_another_model_loads_it(slow_unload, architect_app):
    """Pick another model while one is loaded: the old one goes, the new one loads, and nothing
    is ever shown as failed (llama.cpp refuses a load that comes before the old model is gone)."""
    app, port = architect_app
    async with aiohttp.ClientSession() as s:
        c = Http(s, port)
        await _first_loaded_second_downloaded(c)
        await c.json("POST", "/api/models/select", {"id": SECOND_MODEL}, expect=202)
        seen = []
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            model = (await c.status())["model"]
            assert model["id"] == SECOND_MODEL
            seen.append(model["state"] + ("!" if "message" in model else ""))
            if model["state"] == "loaded":
                break
            await asyncio.sleep(0.05)
        assert seen[-1] == "loaded" and set(seen) == {"loading", "loaded"}, sorted(set(seen))
        listed = {m["id"]: m["state"] for m in (await c.json("GET", "/api/models"))["models"]}
        assert listed[MOCK_CACHE_MODEL] == "unloaded" and listed[SECOND_MODEL] == "loaded"
        assert "model limit reached" not in app.supervisor.log.tail(400), \
            "Architect asked for the load before the old model was gone"

        # And back again, with the same result.
        await c.json("POST", "/api/models/select", {"id": MOCK_CACHE_MODEL}, expect=202)
        st = await _wait(lambda: _model_state(c, "loaded"), 30, "the first model to load again")
        assert st["model"]["id"] == MOCK_CACHE_MODEL


async def test_message_sent_right_after_a_switch_is_answered_by_the_new_model(slow_unload, architect_app):
    app, port = architect_app
    async with aiohttp.ClientSession() as s:
        c = Http(s, port)
        await _first_loaded_second_downloaded(c)
        await c.json("POST", "/api/models/select", {"id": SECOND_MODEL}, expect=202)
        chat = await c.json("POST", "/api/chats", {})
        await c.json("POST", f"/api/chats/{chat['id']}/send", {"content": "hello"})

        async def finished():
            ch = await c.json("GET", f"/api/chats/{chat['id']}")
            last = ch["messages"][-1]
            return last if last["role"] == "assistant" and not last.get("pending") else None

        last = await _wait(finished, 40, "the message to be answered", 0.2)
        assert last["content"].strip() and not last.get("error"), last
        assert last["modelId"] == SECOND_MODEL
        st = await c.status()
        assert st["model"]["id"] == SECOND_MODEL and st["model"]["state"] == "loaded"


async def test_nothing_is_loaded_at_startup_when_that_is_switched_off(tmp_path):
    from architect.app import App

    home = Paths.at(tmp_path / "home")
    port = _free_port()
    app = App(home, headless=True, port=port, server_path_override=str(MOCK))
    await app.start()
    try:
        async with aiohttp.ClientSession() as s:
            c = Http(s, port)
            await _wait(lambda: _server_running(c), 30, "server")
            await _wait(lambda: _models_with(c, MOCK_CACHE_MODEL), 15, "model list")
            await c.json("POST", "/api/models/select", {"id": MOCK_CACHE_MODEL}, expect=202)
            await _wait(lambda: _model_state(c, "loaded"), 20, "load")
            settings = await c.json("GET", "/api/settings")
            assert settings["autoLoadLastModel"] is True
    finally:
        await asyncio.wait_for(app.stop(), 30)

    port2 = _free_port()
    app2 = App(home, headless=True, port=port2, server_path_override=str(MOCK))
    app2.config.update(lambda cfg: cfg["settings"].__setitem__("autoLoadLastModel", False))
    await app2.start()
    try:
        async with aiohttp.ClientSession() as s:
            c = Http(s, port2)
            await _wait(lambda: _server_running(c), 30, "server")
            await _wait(lambda: _models_with(c, MOCK_CACHE_MODEL), 15, "model list")
            await asyncio.sleep(2.0)  # (a load would have begun by now: see test_restart_reloads_last_model)
            st = await c.status()
            assert st["model"]["id"] == MOCK_CACHE_MODEL and st["model"]["state"] == "unloaded"
            assert "load: loading model" not in app2.supervisor.log.tail(400)
    finally:
        await asyncio.wait_for(app2.stop(), 30)


async def _router_source(app, mid: str, source: str):
    rm = app._router_models.get(mid)
    sup = app.supervisor
    return rm if rm is not None and rm.source == source and sup and sup.state == "running" else None


async def _server_running(c: Http):
    st = await c.status()
    return st if st["server"].get("state") == "running" else None


async def _models_with(c: Http, mid: str):
    data = await c.json("GET", "/api/models")
    return data["models"] if any(m["id"] == mid for m in data["models"]) else None


async def _model_state(c: Http, state: str):
    st = await c.status()
    return st if st["model"].get("state") == state else None



async def test_engine_says_where_the_classic_page_is(tmp_path):
    """GET /api/engine names the address of llama.cpp's own chat page (Settings → llama.cpp links
    to it), and says "" when Architect couldn't serve it because another program has the port."""
    from architect.app import App

    async def classic_url(home: Path, classic_port: int) -> tuple[str, int]:
        port = _free_port()
        app = App(Paths.at(home), headless=True, port=port, server_path_override=str(MOCK))
        app.config.update(lambda cfg: cfg.__setitem__("classicPort", classic_port))
        await app.start()
        try:
            async with aiohttp.ClientSession() as s:
                url = (await Http(s, port).json("GET", "/api/engine"))["classicUrl"]
                code = 0
                if url:
                    await _wait(lambda: _server_running(Http(s, port)), 30, "the mock llama-server to run")
                    async with s.get(url) as r:
                        code = r.status
                return url, code
        finally:
            await asyncio.wait_for(app.stop(), 30)

    free = _free_port()
    assert await classic_url(tmp_path / "a", free) == (f"http://127.0.0.1:{free}/", 200)

    with socket.socket() as taken:  # another program has the classic port
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        assert await classic_url(tmp_path / "b", taken.getsockname()[1]) == ("", 0)


@pytest.mark.skipif(sys.platform == "win32", reason="the helper process inherits the output pipe the POSIX way")
async def test_the_proxy_gets_no_key_from_the_moment_llama_cpp_is_gone(tmp_path):
    """llama-server's model processes can keep its output pipe open after it dies, and the
    supervisor reads that output to the end (for up to 2 s) before it reports the crash. The port
    is free for any program all that time, so /v1 and the classic page must not be handed the
    key for it."""
    from architect.app import App

    wrapper = tmp_path / "llama-with-helper.py"
    wrapper.write_text(
        "import runpy, subprocess, sys\n"
        "if not {'--version', '--list-devices', '--help'} & set(sys.argv):\n"
        "    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'])  # inherits stdout\n"
        f"sys.argv[0] = {str(MOCK)!r}\n"
        f"runpy.run_path({str(MOCK)!r}, run_name='__main__')\n", encoding="utf-8")
    app = App(Paths.at(tmp_path / "home"), headless=True, port=_free_port(), server_path_override=str(wrapper))
    await app.start()
    try:
        async def running():
            return app.supervisor is not None and app.supervisor.state == "running"
        await _wait(running, 30, "the mock llama-server to run")
        sup = app.supervisor
        assert app.upstream() == (sup.base_url, sup.api_key)
        os.kill(sup.pid, signal.SIGKILL)
        seen: list[tuple[str, bool, bool]] = []
        deadline = time.monotonic() + 10
        while sup.state == "running" and time.monotonic() < deadline:
            seen.append((sup.state, sup.client.suspended, app.upstream() is not None))
            await asyncio.sleep(0.005)
        assert sup.state != "running", "the crash was never noticed"
        assert [s for s in seen if s[1] and s[2]] == []  # never the key once the process is gone
        # ... and the window this test is about was really there:
        assert sum(1 for s in seen if s[1]) > 20, seen[-5:]
        assert app.upstream() is None
    finally:
        await asyncio.wait_for(app.stop(), 30)


# ---------------------------------------------------------------------------
# Tools in chats (the toolkit): the real App, the real tool loop and web tools, the mock as
# llama-server, and a fake search service (no test touches the internet)
# ---------------------------------------------------------------------------

TOOLS_MODEL = "acme/Qwen3.6-Mock-GGUF:Q4_K_M"  # a download: 8,192 tokens of context, can call tools
NOTOOLS_MODEL = "acme/notools-Mock-GGUF:Q4_K_M"  # its template can't call tools


async def _download_and_load(c: Http, mid: str) -> dict:
    await _wait(lambda: _server_running(c), 30, "the mock llama-server to run")
    await c.json("POST", "/api/models/download", {"id": mid}, expect=202)

    async def downloaded():
        listed = {m["id"]: m for m in (await c.json("GET", "/api/models"))["models"]}
        return listed.get(mid, {}).get("state") in ("unloaded", "loaded")

    await _wait(downloaded, 30, f"{mid} to download")
    await c.json("POST", "/api/models/select", {"id": mid}, expect=202)

    async def asked():
        st = await c.status()
        model = st["model"]
        return st if model.get("id") == mid and model.get("state") == "loaded" and "tools" in model else None

    return await _wait(asked, 30, f"{mid} to load and say what it can do")


async def _follow(c: Http, chat_id: str, timeout: float = 30.0) -> list[dict]:
    """The events of the reply being written, up to its one done or error."""
    events: list[dict] = []

    async def read() -> None:
        async with c.s.get(f"{c.base}/api/chats/{chat_id}/stream", headers={"Accept": "text/event-stream"}) as r:
            assert r.status == 200
            async for raw in r.content:
                line = raw.decode().strip()
                if line.startswith("data:"):
                    events.append(json.loads(line[5:]))
                    if events[-1]["type"] in ("done", "error"):
                        return

    await asyncio.wait_for(read(), timeout)
    return events


async def _ask(c: Http, chat_id: str, text: str, **body) -> dict:
    await c.json("POST", f"/api/chats/{chat_id}/send", {"content": text, **body})
    events = await _follow(c, chat_id)
    assert [e["type"] for e in events].count("done") == 1 and events[-1]["type"] == "done", events[-1]
    return {"events": events, "message": events[-1]["message"]}


async def _mock_stats(app) -> dict:
    sup = app.supervisor
    async with aiohttp.ClientSession() as s, s.get(sup.base_url + "/mock/stats",
                                                   headers={"Authorization": f"Bearer {sup.api_key}"}) as r:
        return await r.json()


async def test_a_chat_with_web_search_answers_with_a_search(architect_app, monkeypatch):
    from tests.fakes_tools import FakeSearch, hits

    monkeypatch.setenv("MOCKLLAMA_SPEED", "10")
    app, port = architect_app
    search = FakeSearch([hits(3)])
    app.toolkit.search = search
    async with aiohttp.ClientSession() as s:
        c = Http(s, port)
        st = await _download_and_load(c, TOOLS_MODEL)
        assert (st["model"]["tools"], st["model"]["contextSize"]) == (True, 8192)
        assert "tools" in st["features"]
        listed = {m["id"]: m for m in (await c.json("GET", "/api/models"))["models"]}
        assert listed[TOOLS_MODEL]["tools"] is True and "tools" not in listed[MOCK_CACHE_MODEL]
        assert app.toolstate.caps(TOOLS_MODEL)["n_ctx"] == 8192  # kept on disk for the model list

        # A chat made without "tools" follows webSearchDefault (off), and the switch can be turned on.
        chat = await c.json("POST", "/api/chats", {})
        assert chat.get("tools", {}).get("web") is not True
        chat = await c.json("PATCH", f"/api/chats/{chat['id']}", {"tools": {"web": True}})
        assert chat["tools"] == {"web": True, "webBy": "pc"}

        # The model calls web_search; the loop runs it and the answer comes back with its sources.
        got = await _ask(c, chat["id"], 'mock:tool web_search {"query": "llama.cpp router mode"}')
        final = got["message"]
        (step,) = final["steps"]
        assert (step["kind"], step["tool"], step["status"], step["title"]) == \
            ("search", "web_search", "done", "Searched the web")
        assert (step["detail"], step["result"]) == ("llama.cpp router mode", "3 results · DuckDuckGo")
        assert [src["n"] for src in final["sources"]] == [1, 2, 3]
        assert final["content"].startswith("The tool said:") and final["stats"]["steps"] == 2
        assert final["stepsSummary"].endswith("Searched the web") and not final.get("notices")
        kinds = [e["type"] for e in got["events"]]
        assert kinds.count("step") >= 2 and "error" not in kinds
        assert search.calls == [{"query": "llama.cpp router mode", "count": 5, "lang": "en"}]
        # What llama-server was sent: the tools, one call at a time, and no presence penalty.
        stats = await _mock_stats(app)
        last = stats["last_request"]
        assert [t["function"]["name"] for t in last["tools"]] == ["web_search", "read_page"]
        assert last["presence_penalty"] == 0 and last["parallel_tool_calls"] is False and last["max_tokens"] > 0
        assert last["messages"][0]["role"] == "system" and "Web search is on." in last["messages"][0]["content"]
        assert stats["tool_results_seen"] >= 1

        # "Search the web for this": the first step is a search, whatever the model wanted.
        got = await _ask(c, chat["id"], "Tell me something nice", force="web_search")
        (step,) = got["message"]["steps"]
        assert step["tool"] == "web_search" and step["status"] == "done"
        assert search.calls[-1]["query"] == "Tell me something nice"

        # Refused before anything is written when web search is off in the chat or in Settings.
        plain = await c.json("POST", "/api/chats", {})
        for chat_id, words in ((plain["id"], "Web search is off in this chat."),):
            refused = await c.json("POST", f"/api/chats/{chat_id}/send", {"content": "hi", "force": "web_search"},
                                   expect=409)
            assert refused["error"] == words
            assert (await c.json("GET", f"/api/chats/{chat_id}"))["messages"] == []
        await c.json("PUT", "/api/settings", {"webSearch": False})
        refused = await c.json("POST", f"/api/chats/{chat['id']}/send", {"content": "hi", "force": "web_search"},
                               expect=409)
        assert refused["error"] == "Web search is turned off in Settings → Tools."

        # The master switch off: no tools at all, and a plain reply.
        got = await _ask(c, chat["id"], 'mock:tool web_search {"query": "again"}')
        assert "steps" not in got["message"] and "tools" not in (await _mock_stats(app))["last_request"]
        assert len(search.calls) == 2

        # webSearchDefault on: a new chat from a 2.0 page or app (it sends "tools") starts with web
        # search on, as switched at the PC; one from the 1.0 iPhone app (no "tools") stays plain.
        await c.json("PUT", "/api/settings", {"webSearch": True, "webSearchDefault": True})
        made = await c.json("POST", "/api/chats", {"tools": {}})
        assert made["tools"] == {"web": True, "webBy": "pc"}
        assert (await c.json("POST", "/api/chats", {})).get("tools", {}).get("web") is not True
        assert (await c.json("POST", "/api/chats", {"tools": {"web": False}})).get("tools", {}).get("web") is False

        # At 8,192 tokens a long system prompt leaves too little room: the tools are dropped with
        # their notice, and the reply is still written.
        long_chat = await c.json("POST", "/api/chats", {"systemPrompt": "Be thorough and careful. " * 900,
                                                        "tools": {"web": True}})
        got = await _ask(c, long_chat["id"], 'mock:tool web_search {"query": "too long"}')
        assert got["message"]["notices"] == [
            "Web search was skipped: there isn't enough context size left in this chat. Start a new chat, or raise "
            f"it: Settings → Models → {st['model']['name']} → Context size."]
        assert "steps" not in got["message"] and got["message"]["content"].strip()
        assert "tools" not in (await _mock_stats(app))["last_request"] and len(search.calls) == 2


async def test_a_model_that_cant_use_tools_answers_with_a_notice(architect_app, monkeypatch):
    from tests.fakes_tools import FakeSearch

    monkeypatch.setenv("MOCKLLAMA_SPEED", "10")
    app, port = architect_app
    app.toolkit.search = search = FakeSearch()
    async with aiohttp.ClientSession() as s:
        c = Http(s, port)
        st = await _download_and_load(c, NOTOOLS_MODEL)
        assert st["model"]["tools"] is False
        chat = await c.json("POST", "/api/chats", {"tools": {"web": True}})
        refused = await c.json("POST", f"/api/chats/{chat['id']}/send", {"content": "hi", "force": "web_search"},
                               expect=409)
        assert refused["error"] == "This model can't use tools."
        got = await _ask(c, chat["id"], 'mock:tool web_search {"query": "anything"}')
        final = got["message"]
        assert final["notices"] == ["Web search was skipped: this model can't use tools."]
        assert "steps" not in final and final["content"].strip() and not final.get("error")
        assert "tools" not in (await _mock_stats(app))["last_request"] and search.calls == []


# ---------------------------------------------------------------------------
# Projects with the real App, the real program that reads files, and mockllama
# ---------------------------------------------------------------------------

ROOF_NOTES = "The roof offer is 12,400 euros. The tiles are red."
BIG_NOTES = ("\n\n".join(f"# Part {i}\n" + f"Notes about topic number {i}. " * 40 for i in range(60))
             + "\n\n# Insulation\n" + "The roof needs 20 cm of mineral wool insulation. It costs 4,200 euros. " * 25)


async def _add_file(c: Http, project_id: str, name: str, text: str) -> dict:
    import base64

    added = await c.json("POST", f"/api/projects/{project_id}/files",
                         {"name": name, "data": base64.b64encode(text.encode()).decode()}, expect=201)
    assert added["status"] == "processing"

    async def ready():
        project = await c.json("GET", f"/api/projects/{project_id}")
        found = next(f for f in project["files"] if f["id"] == added["id"])
        return project if found["status"] != "processing" else None

    project = await _wait(ready, 60, f"{name} to be read", interval=0.2)
    assert next(f for f in project["files"] if f["id"] == added["id"])["status"] == "ready"
    return project


def _user_turn(request: dict) -> str:
    """The text of the newest user message of a chat request."""
    content = next(m for m in reversed(request["messages"]) if m["role"] == "user")["content"]
    return content if isinstance(content, str) else "\n".join(p.get("text", "") for p in content)


async def test_a_project_in_each_mode(architect_app, monkeypatch):
    monkeypatch.setenv("MOCKLLAMA_SPEED", "10")
    app, port = architect_app
    async with aiohttp.ClientSession() as s:
        c = Http(s, port)
        st = await _download_and_load(c, TOOLS_MODEL)
        assert "projects" in st["features"]
        project = await c.json("POST", "/api/projects", {"name": "House", "instructions": "Answer briefly."},
                               expect=201)
        project_id = project["id"]
        assert project["instructionsBy"] == "pc" and project["files"] == []

        # Read in full: the files are in the system message.
        opened = await _add_file(c, project_id, "notes.txt", ROOF_NOTES)
        knowledge = opened["knowledge"]
        assert (knowledge["mode"], knowledge["contextSize"], knowledge["exact"], knowledge["canSearch"]) == \
            ("full", 8192, True, True)
        chat = await c.json("POST", "/api/chats", {"projectId": project_id})
        assert chat["projectId"] == project_id
        final = (await _ask(c, chat["id"], "What does the roof cost?"))["message"]
        last = (await _mock_stats(app))["last_request"]
        system = last["messages"][0]
        assert system["role"] == "system" and system["content"].startswith("# Project: House\n\nAnswer briefly.")
        assert '<file name="notes.txt">\n' + ROOF_NOTES + "\n</file>" in system["content"] and "tools" not in last
        assert [(x["n"], x["kind"], x["title"], x["read"]) for x in final["sources"]] == [(1, "file", "notes.txt", True)]

        # Too much to read at once, and a model that can call tools: the list, the passages and the tools.
        opened = await _add_file(c, project_id, "big.md", BIG_NOTES)
        assert (opened["knowledge"]["mode"], opened["knowledge"]["canSearch"]) == ("search", True)
        got = await _ask(c, chat["id"], 'mock:tool search_files {"query": "mineral wool insulation"}')
        final = got["message"]
        (step,) = final["steps"]
        assert (step["kind"], step["tool"], step["status"], step["title"]) == \
            ("files", "search_files", "done", "Searched the project files")
        assert step["detail"] == "mineral wool insulation" and step["result"] in ("1 passage", "2 passages",
                                                                                  "3 passages")
        assert final["content"].startswith("The tool said:") and not final.get("error")
        files = [x for x in final["sources"] if x["kind"] == "file"]
        assert files and all(x["read"] for x in files) and files[0]["n"] == 1 and files[0]["title"] == "big.md"
        assert [x["n"] for x in final["sources"]] == list(range(1, len(final["sources"]) + 1))
        last = (await _mock_stats(app))["last_request"]
        assert [t["function"]["name"] for t in last["tools"]] == ["search_files", "read_file"]
        assert "too many to read at once" in last["messages"][0]["content"]
        assert _user_turn(last).startswith("<<file content ") and "[1] big.md, Insulation" in _user_turn(last)

        # A model that can't call tools: the list and the passages, no tools.
        await _download_and_load(c, NOTOOLS_MODEL)
        opened = await c.json("GET", f"/api/projects/{project_id}")
        assert (opened["knowledge"]["mode"], opened["knowledge"]["canSearch"]) == ("auto", False)
        final = (await _ask(c, chat["id"], "How much is the mineral wool insulation?"))["message"]
        last = (await _mock_stats(app))["last_request"]
        assert "tools" not in last and "search_files" not in last["messages"][0]["content"]
        assert "[1] big.md, Insulation" in _user_turn(last)
        assert _user_turn(last).endswith("How much is the mineral wool insulation?")
        assert final["sources"] and all(x["kind"] == "file" and x["read"] for x in final["sources"])

        # Deleting: chats=keep leaves ordinary chats, chats=delete deletes them.
        listed = await c.json("GET", "/api/projects")
        assert [(p["id"], p["files"], p["chats"]) for p in listed] == [(project_id, 2, 1)]
        await c.json("DELETE", f"/api/projects/{project_id}?chats=keep")
        assert "projectId" not in await c.json("GET", f"/api/chats/{chat['id']}")
        await c.json("GET", f"/api/projects/{project_id}", expect=404)
        second = await c.json("POST", "/api/projects", {"name": "Garden"}, expect=201)
        doomed = await c.json("POST", "/api/chats", {"projectId": second["id"]})
        await c.json("DELETE", f"/api/projects/{second['id']}?chats=delete")
        await c.json("GET", f"/api/chats/{doomed['id']}", expect=404)
        assert await c.json("GET", "/api/projects") == []
        refused = await c.json("POST", "/api/chats", {"projectId": second["id"]}, expect=404)
        assert refused["error"] == "That project doesn't exist any more."

        # A chat whose project is gone behind its back is an ordinary chat.
        third = await c.json("POST", "/api/projects", {"name": "Car"}, expect=201)
        await _add_file(c, third["id"], "car.txt", "The car needs new tyres.")
        stale = await c.json("POST", "/api/chats", {"projectId": third["id"]})
        app.project_store.delete(third["id"])
        assert "projectId" not in await c.json("GET", f"/api/chats/{stale['id']}")
        final = (await _ask(c, stale["id"], "What does the car need?"))["message"]
        last = (await _mock_stats(app))["last_request"]
        assert "sources" not in final and all(m["role"] != "system" for m in last["messages"])


# -- Architect 2.1: artifacts, memory, the project chat and its threads --------------------------------


async def _thread_in(c: Http, project_id: str, title: str, states: tuple[str, ...]):
    detail = await c.json("GET", f"/api/projects/{project_id}")
    found = next((t for t in detail.get("threads", []) if t["title"] == title), None)
    return found if found and found["thread"]["state"] in states and not found.get("generating") else None


async def test_a_project_chat_starts_a_thread_that_works_by_itself_and_reports_back(architect_app, monkeypatch):
    monkeypatch.setenv("MOCKLLAMA_SPEED", "10")
    app, port = architect_app
    async with aiohttp.ClientSession() as s:
        c = Http(s, port)
        st = await _download_and_load(c, TOOLS_MODEL)
        assert {"artifacts", "memory", "threads"} <= set(st["features"])
        assert st["threads"]["working"] == "" and st["threads"]["queued"] == 0
        project = await c.json("POST", "/api/projects", {"name": "Roof"}, expect=201)
        pchat = await c.json("POST", f"/api/projects/{project['id']}/chat")
        assert pchat["kind"] == "project-chat" and pchat["projectId"] == project["id"]
        assert (await c.json("POST", f"/api/projects/{project['id']}/chat"))["id"] == pchat["id"]

        # The project chat is offered the coordinator's tools; it starts a thread with one of them.
        task = 'mock:tool finish {"summary": "Offer B is the cheapest by 400."}'
        got = await _ask(c, pchat["id"], "mock:tool start_thread " + json.dumps({"title": "Compare the offers", "task": task}))
        (step,) = got["message"]["steps"]
        assert (step["kind"], step["tool"], step["status"]) == ("thread", "start_thread", "done")
        assert step["title"] == "Started a thread" and step["detail"] == "Compare the offers"
        assert got["message"]["stepsSummary"].endswith("Started a thread")

        # The thread works by itself: its task is its first message, it calls finish, and is ready to review.
        thread = await _wait(lambda: _thread_in(c, project["id"], "Compare the offers", ("review",)), 40,
                             "the thread to finish its task")
        assert thread["kind"] == "thread" and thread["thread"]["result"] == "Offer B is the cheapest by 400."
        assert thread["thread"]["parentId"] == pchat["id"]
        full = await c.json("GET", f"/api/chats/{thread['id']}")
        assert full["messages"][0]["role"] == "user" and full["messages"][0]["via"] == "architect:task"
        assert task in full["messages"][0]["content"]
        steps = [x for m in full["messages"] for x in m.get("steps", [])]
        assert [(x["tool"], x["status"]) for x in steps] == [("finish", "done")]

        # It reports to the project chat, which answers the report by itself.
        async def reported():
            chat = await c.json("GET", f"/api/chats/{pchat['id']}")
            via = [m.get("via", "") for m in chat["messages"]]
            return chat if "architect:report" in via and chat["messages"][-1]["role"] == "assistant" \
                and not chat.get("generating") else None

        chat = await _wait(reported, 40, "the report and the project chat's answer to it")
        report = next(m for m in chat["messages"] if m.get("via") == "architect:report")
        assert "Compare the offers" in report["content"] and "Offer B is the cheapest by 400." in report["content"]
        st = await c.status()
        assert st["threads"]["review"] == 1 and st["threads"]["working"] == ""
        listed = {p["id"]: p for p in await c.json("GET", "/api/projects")}
        assert (listed[project["id"]]["threads"], listed[project["id"]]["review"]) == (0, 1)  # (at work, to look at)
        # Neither kind of chat is in the way among the person's own chats of the project.
        assert listed[project["id"]]["chats"] == 0

        # Marked as done, it no longer asks for the person.
        done = await c.json("POST", f"/api/chats/{thread['id']}/thread", {"action": "done"})
        assert done["thread"]["state"] == "done"
        assert (await c.status())["threads"]["review"] == 0

        # A thread started by hand, stopped before it gets anywhere, can be run again.
        mine = await c.json("POST", f"/api/projects/{project['id']}/threads",
                            {"title": "List the permits", "task": 'mock:tool finish {"summary": "Two permits."}'}, expect=201)
        assert mine["thread"]["startedBy"] == "pc" and mine["thread"]["state"] in ("queued", "working")
        stopped = await c.json("POST", f"/api/chats/{mine['id']}/thread", {"action": "stop"})
        # (On a slow machine the stand-in may have finished the task before "stop" arrived.)
        assert stopped["thread"]["state"] in ("stopped", "review")
        refused = await c.json("POST", f"/api/chats/{mine['id']}/thread", {"action": "answer", "answer": "x"}, expect=409)
        assert isinstance(refused["error"], str)
        again = await c.json("POST", f"/api/chats/{mine['id']}/thread", {"action": "resume"})
        assert again["thread"]["state"] in ("queued", "working", "review")
        await _wait(lambda: _thread_in(c, project["id"], "List the permits", ("review",)), 40, "the thread run again")

        # A plain chat has no thread to steer, and deleting the project takes its threads with it.
        plain = await c.json("POST", "/api/chats", {})
        await c.json("POST", f"/api/chats/{plain['id']}/thread", {"action": "stop"}, expect=409)
        await c.json("DELETE", f"/api/projects/{project['id']}?chats=delete")
        ids = {x["id"] for x in await c.json("GET", "/api/chats")}
        assert not ids & {pchat["id"], thread["id"], mine["id"]}
        assert (await c.status())["threads"]["queued"] == 0


async def test_memory_reaches_the_model_and_a_thread_saves_to_its_project(architect_app, monkeypatch):
    monkeypatch.setenv("MOCKLLAMA_SPEED", "10")
    app, port = architect_app
    async with aiohttp.ClientSession() as s:
        c = Http(s, port)
        await _download_and_load(c, TOOLS_MODEL)
        await c.json("PUT", "/api/settings", {"memory": True, "memoryAuto": False})
        note = await c.json("POST", "/api/memory/notes", {"name": "About you", "text": "- Alex keeps bees."}, expect=201)
        memory = await c.json("GET", "/api/memory")
        assert [n["id"] for n in memory["notes"]] == [note["id"]] and "memory" in memory["folder"]

        # Architect's own memory is part of what every chat is told.
        chat = await c.json("POST", "/api/chats", {})
        await _ask(c, chat["id"], "hello")
        system = (await _mock_stats(app))["last_request"]["messages"][0]
        assert system["role"] == "system" and "Alex keeps bees." in system["content"]

        # A thread saves to its project's memory, and another chat of the project reads it:
        # the memory is Architect's, not the model's.
        project = await c.json("POST", "/api/projects", {"name": "Garden"}, expect=201)
        task = 'mock:tool remember {"subject": "Decisions", "note": "The hives go behind the shed."}'
        await c.json("POST", f"/api/projects/{project['id']}/threads", {"title": "Place the hives", "task": task}, expect=201)

        async def saved():
            found = await c.json("GET", f"/api/projects/{project['id']}/memory")
            return found if any(n["name"] == "Decisions" for n in found["notes"]) else None

        found = await _wait(saved, 40, "the thread to save to the project's memory")
        # (A thread that has ended by then has also kept its result, in a note of its own.)
        assert {n["name"] for n in found["notes"]} <= {"Decisions", "Thread results"}
        decisions = next(n for n in found["notes"] if n["name"] == "Decisions")
        learned = next(x for x in found["recent"] if x["subject"] == "Decisions")
        assert (learned["fact"], learned["action"]) == ("The hives go behind the shed.", "remember")
        assert learned["chatTitle"] == "Place the hives", "a saved line says which thread it came from"
        text = (await c.json("GET", f"/api/projects/{project['id']}/memory/notes/{decisions['id']}"))["text"]
        assert "The hives go behind the shed." in text
        thread = (await c.json("GET", f"/api/projects/{project['id']}"))["threads"][0]
        # It is stopped, or has ended by itself already (the stand-in writes in a fraction of a
        # second): either way nothing of it is being written when the next chat asks.
        await c.json("POST", f"/api/chats/{thread['id']}/thread", {"action": "stop"})
        await _wait(lambda: _thread_in(c, project["id"], "Place the hives", ("stopped", "review")), 30,
                    "the thread to be at rest")

        inside = await c.json("POST", "/api/chats", {"projectId": project["id"]})
        await _ask(c, inside["id"], "hello")
        system = (await _mock_stats(app))["last_request"]["messages"][0]["content"]
        assert "The hives go behind the shed." in system and "Alex keeps bees." in system
        outside = await c.json("POST", "/api/chats", {})
        await _ask(c, outside["id"], "hello")
        system = (await _mock_stats(app))["last_request"]["messages"][0]["content"]
        assert "The hives go behind the shed." not in system, "a project's memory stays in the project"

        # Switched off, nothing of it is told to the model; the notes stay.
        await c.json("PUT", "/api/settings", {"memory": False})
        await _ask(c, outside["id"], "hello again")
        system = (await _mock_stats(app))["last_request"]["messages"][0]["content"]
        assert "Alex keeps bees." not in system
        assert (await c.json("GET", "/api/memory"))["notes"]


@pytest.mark.artifact_guide
async def test_an_artifact_in_a_reply_is_kept_with_its_versions(architect_app, monkeypatch):
    monkeypatch.setenv("MOCKLLAMA_SPEED", "10")
    app, port = architect_app
    async with aiohttp.ClientSession() as s:
        c = Http(s, port)
        await _download_and_load(c, TOOLS_MODEL)
        chat = await c.json("POST", "/api/chats", {})
        got = await _ask(c, chat["id"], "hello")
        system = (await _mock_stats(app))["last_request"]["messages"][0]["content"]
        assert "Artifact:" in system, "the model is told how to make an artifact"
        assert "artifacts" not in got["message"]

        # What the reply holds is kept as the PC keeps it (the stand-in can't write one by itself).
        message = got["message"]
        text = "Here it is.\n\nArtifact: Bee calendar\n```html\n<!doctype html><title>Bees</title><h1>March</h1>\n```\n"
        refs = app.artifact_store.seal(chat["id"], message["id"], text, model_name="mock")
        assert [(r["title"], r["kind"], r["version"]) for r in refs] == [("Bee calendar", "html", 1)]
        listed = (await c.json("GET", f"/api/artifacts?chat={chat['id']}"))["artifacts"]
        assert [(a["title"], a["chatId"]) for a in listed] == [("Bee calendar", chat["id"])]
        aid = listed[0]["id"]
        saved = await c.json("POST", f"/api/artifacts/{aid}/versions", {"content": "<h1>April</h1>"}, expect=201)
        assert [v["n"] for v in saved["history"]] == [1, 2] and saved["history"][1]["by"] == "pc"
        async with c.s.get(f"{c.base}/api/artifacts/{aid}/versions/2/view", headers={"Origin": c.base}) as r:
            assert r.status == 200 and "<h1>April</h1>" in await r.text()
            assert r.headers["Content-Security-Policy"].startswith("sandbox allow-scripts;")
        async with c.s.get(f"{c.base}/api/artifacts/{aid}/versions/1/download", headers={"Origin": c.base}) as r:
            assert r.status == 200 and "attachment" in r.headers["Content-Disposition"]
            assert "March" in await r.text()
        # Deleting the chat takes what it made with it.
        await c.json("DELETE", f"/api/chats/{chat['id']}")
        assert (await c.json("GET", "/api/artifacts"))["artifacts"] == []
        await c.json("GET", f"/api/artifacts/{aid}", expect=404)


async def test_voice_typing_through_the_whole_app(tmp_path, monkeypatch):
    """Architect 2.2: a dictation from the web app's point of view, with tools/mockwhisper.py in place
    of whisper.cpp (it "hears" tone bursts as the words w0, w1, ...). The model file is put in
    place by hand: the download itself is tested in tests/test_voice.py."""
    import base64

    sys.path.insert(0, str(ROOT / "tools"))
    import mockwhisper

    from architect import voice
    from architect.app import App

    monkeypatch.setenv("ARCHITECT_TEST_WHISPER", str(ROOT / "tools" / "mockwhisper.py"))
    monkeypatch.delenv(voice.TEST_MODEL_ENV, raising=False)
    paths = Paths.at(tmp_path / "home")
    port = _free_port()
    app = App(paths, headless=True, port=port, server_path_override=str(MOCK))
    await app.start()
    try:
        async with aiohttp.ClientSession() as s:
            c = Http(s, port)
            await c.json("PUT", "/api/settings", {"voiceDevice": "cpu", "voiceQuality": "fast", "voiceLanguage": "en"})
            st = await c.status()
            assert "voice" in st["features"] and st["voice"]["state"] == "missing"
            await c.json("POST", "/api/dictation", expect=409)
            (paths.voice_dir / "models").mkdir(parents=True, exist_ok=True)
            (paths.voice_dir / "models" / voice.model_for("fast", "en").name).write_bytes(b"model")
            assert (await c.status())["voice"]["state"] == "ready"

            words = list(range(30))
            pcm = mockwhisper.speech(words, pauses={12: 0.6}, gap_s=0.15)
            d = await c.json("POST", "/api/dictation", expect=201)
            seq, live = 0, []
            for i in range(0, len(pcm), 32000):
                seq += 1
                out = await c.json("POST", f"/api/dictation/{d['id']}/audio",
                                   {"seq": seq, "audio": base64.b64encode(pcm[i:i + 32000]).decode()})
                live.append(out["text"] + out["partial"])
            final = await c.json("POST", f"/api/dictation/{d['id']}/audio", {"seq": seq + 1, "audio": "", "final": True})
            assert [int(w.strip(".")[1:]) for w in final["text"].split()] == words
            assert any(live)
            st = await c.status()
            assert st["voice"]["running"] is True and st["voice"]["sessions"] == 0
            async with s.get(f"{c.base}/api/logs?source=voice") as r:
                assert "whisper.cpp is ready" in await r.text()
    finally:
        await asyncio.wait_for(app.stop(), 30)
    assert app.voice._server is None
