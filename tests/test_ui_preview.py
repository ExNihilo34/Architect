"""tools/ui_preview.py (the fake API the web smoke test runs against) answers the new flows the
way the real gateway does: settings revisions, PC-only settings for paired devices, and API-only
pairing codes that work once."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from architect.gateway import server as server_mod
from architect.schema import MSG_SETTINGS_STALE


def _load() -> Any:
    name = "architect_ui_preview"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parents[1] / "tools" / "ui_preview.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


preview = _load()


async def _client(**kw: Any) -> TestClient:
    fake = preview.Fake(first_run=False, unauth=False, **kw)
    client = TestClient(TestServer(preview.create_app(fake)))
    await client.start_server()
    return client


@pytest.fixture
async def pc():
    client = await _client()
    yield client
    await client.close()


@pytest.fixture
async def device():
    """A paired device (the preview's --remote), already paired with the fixed code."""
    client = await _client(remote=True)
    r = await client.post("/api/pair", json={"code": preview.PAIR_FIXED, "name": "iPhone", "kind": "browser"})
    assert r.status == 200
    yield client
    await client.close()


def test_the_preview_uses_the_gateways_words():
    assert preview.MSG_SETTINGS_STALE == MSG_SETTINGS_STALE
    # The preview is a Windows PC; the gateway names "start at login" after the computer it runs on.
    words = dict(server_mod.PC_ONLY_SETTINGS)
    if sys.platform == "darwin":
        assert words["startAtLogin"] == "“Open at login”"
        words["startAtLogin"] = "“Start with Windows”"
    assert words == preview.PC_ONLY_SETTINGS
    for name in ("MSG_PC_ONLY_CODES", "MSG_PC_ONLY_DEVICES", "MSG_PC_ONLY_REMOTE", "MSG_PC_ONLY_ENGINE",
                 "MSG_PC_ONLY_FOLDERS", "MSG_REMOTE_RESOLVE", "MSG_PC_ONLY_MACHINES"):
        assert getattr(preview, name) == getattr(server_mod, name), name


async def test_a_tailscale_conflict_looks_and_settles_like_the_real_one(pc, monkeypatch):
    """The settings card is built from RemoteStatus.conflict: the preview hands out the same fields,
    in the real words, and settles it the way architect.remote does."""
    from architect import remote
    from architect.schema import RemoteConflict

    monkeypatch.setattr(preview, "RESOLVE_SECONDS", 0.0)
    for kind in preview.REMOTE_CONFLICTS:
        st = await (await pc.post(f"/__preview/remote-conflict?kind={kind}")).json()
        assert (st["mode"], st["state"], st["url"]) == ("tailscale", "error", ""), kind
        c = st["conflict"]
        assert set(c) == set(RemoteConflict.__annotations__), kind
        assert st["message"] == f"{c['summary']} {remote.MSG_CONFLICT_NEXT}" and c["target"], kind
        assert (await (await pc.get("/api/status")).json())["remote"] == st
    assert (await pc.post("/__preview/remote-conflict?kind=nonsense")).status == 400

    # "Replace" names what the page showed; anything else leaves things as they are.
    st = await (await pc.post("/__preview/remote-conflict?kind=leftover")).json()
    target = st["conflict"]["target"]
    r = await pc.post("/api/remote", json={"mode": "tailscale", "resolve": "replace", "target": "http://127.0.0.1:1"})
    assert (await r.json())["conflict"]["target"] == target
    r = await pc.post("/api/remote", json={"mode": "tailscale", "resolve": "replace", "target": target})
    assert await r.json() == {"mode": "tailscale", "state": "on", "url": preview.TS_ADDRESS, "message": preview.MSG_TS_ON}
    # "Keep both": Architect's address gets a port, and pairing codes carry it.
    await pc.post("/__preview/remote-conflict?kind=running")
    r = await pc.post("/api/remote", json={"mode": "tailscale", "resolve": "keep-both"})
    assert (await r.json())["url"] == f"{preview.TS_ADDRESS}:8443"
    code = await (await pc.post("/api/devices/pair-code", json={})).json()
    assert code["serverUrl"] == f"{preview.TS_ADDRESS}:8443" and code["url"].startswith(f"{preview.TS_ADDRESS}:8443/#pair=")
    # No port left, a window's share, a refusal, a change behind the page's back.
    await pc.post("/__preview/remote-conflict?kind=full")
    r = await pc.post("/api/remote", json={"mode": "tailscale", "resolve": "keep-both"})
    assert (await r.json())["state"] == "error"
    st = await (await pc.post("/__preview/remote-conflict?kind=window")).json()
    assert st["conflict"]["canReplace"] is False and st["conflict"]["command"] == ""
    r = await pc.post("/api/remote", json={"mode": "tailscale", "resolve": "replace", "target": st["conflict"]["target"]})
    assert (await r.json())["state"] == "error"
    st = await (await pc.post("/__preview/remote-conflict?kind=refuse")).json()
    r = await pc.post("/api/remote", json={"mode": "tailscale", "resolve": "replace", "target": st["conflict"]["target"]})
    assert r.status == 400 and "refused" in (await r.json())["error"]
    assert (await (await pc.get("/api/remote")).json())["conflict"]["target"] == st["conflict"]["target"]
    st = await (await pc.post("/__preview/remote-conflict?kind=changed")).json()
    r = await pc.post("/api/remote", json={"mode": "tailscale", "resolve": "replace", "target": st["conflict"]["target"]})
    assert (await r.json())["conflict"]["target"] == "http://127.0.0.1:9999"
    for bad in ({"mode": "tailscale", "resolve": "replace"}, {"mode": "off", "resolve": "keep-both"},
                {"mode": "tailscale", "resolve": "keep-both", "target": "x"}, {"mode": "tailscale", "target": "x"}):
        r = await pc.post("/api/remote", json=bad)
        assert r.status == 400 and (await r.json())["error"] == preview.MSG_REMOTE_RESOLVE, bad


async def test_a_paired_device_cannot_settle_a_tailscale_conflict(device):
    await device.post("/__preview/remote-conflict?kind=leftover")
    for body in ({"mode": "tailscale", "resolve": "keep-both"},
                 {"mode": "tailscale", "resolve": "replace", "target": "http://127.0.0.1:8765"},
                 {"mode": "tailscale", "resolve": "nonsense"}):
        r = await device.post("/api/remote", json=body)
        assert r.status == 403 and (await r.json())["error"] == preview.MSG_PC_ONLY_REMOTE
    assert (await (await device.get("/api/remote")).json())["state"] == "error"


async def test_settings_from_an_older_page_keep_changes_made_since(pc):
    page = await (await pc.get("/api/settings")).json()
    assert isinstance(page["revision"], int)
    # Changed somewhere else meanwhile (another tab, the tray icon).
    r = await pc.put("/api/settings", json={"userName": "Sam"})
    newer = await r.json()
    assert newer["userName"] == "Sam" and newer["revision"] != page["revision"]
    # The old page sends its whole object back with one change: only that change is applied.
    r = await pc.put("/api/settings", json={**page, "digitalRain": False})
    assert r.status == 200
    saved = await r.json()
    assert saved["userName"] == "Sam" and saved["digitalRain"] is False
    # A revision it never handed out is refused.
    r = await pc.put("/api/settings", json={**page, "revision": 10**9})
    assert r.status == 409 and (await r.json())["error"] == MSG_SETTINGS_STALE


async def test_a_paired_device_may_send_pc_only_settings_back_unchanged(device):
    page = await (await device.get("/api/settings")).json()
    r = await device.put("/api/settings", json={**page, "sendWithEnter": False})
    assert r.status == 200
    r = await device.put("/api/settings", json={**page, "startAtLogin": not page["startAtLogin"]})
    assert r.status == 403 and "Start with Windows" in (await r.json())["error"]
    r = await device.put("/api/settings", json={**page, "modelFolders": [*page["modelFolders"], "D:\\Other"]})
    assert r.status == 403 and (await r.json())["error"] == preview.MSG_PC_ONLY_FOLDERS
    r = await device.put("/api/settings", json={**page, "modelFolders": page["modelFolders"][1:]})
    assert r.status == 200  # removing a folder is fine


async def test_a_code_for_an_api_key_works_once_and_sets_no_cookie(pc):
    code = (await (await pc.post("/api/devices/pair-code", json={"kind": "api"})).json())["code"]
    r = await pc.post("/api/pair", json={"code": code, "name": "Editor", "kind": "browser"})
    assert r.status == 200
    body = await r.json()
    assert body["device"]["kind"] == "api" and body["token"]
    assert "architect_token" not in r.cookies
    r = await pc.post("/api/pair", json={"code": code, "name": "Someone else", "kind": "api"})
    assert r.status == 400


async def test_pages_get_the_gateways_security_headers(pc):
    """What the real Content-Security-Policy would block must be blocked in the preview too, or the
    browser smoke test passes for a page that breaks behind the real gateway."""
    from architect.gateway import auth

    for path in ("/", "/assets/app.js", "/api/status", "/sw.js"):
        r = await pc.get(path)
        assert r.status == 200, path
        assert r.headers["Content-Security-Policy"] == auth.CSP, path
        assert r.headers["Cross-Origin-Opener-Policy"] == "same-origin", path
        for name, value in auth.SECURITY_HEADERS.items():
            assert r.headers[name] == value, (path, name)


async def test_the_page_follows_the_gateways_policy():
    """No inline scripts or handlers in the page: the policy the preview now sends forbids them."""
    html = (preview.WEB_DIR / "index.html").read_text(encoding="utf-8")
    import re

    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html), "inline <script> in index.html"
    assert not re.search(r"\son[a-z]+\s*=", html), "inline event handler in index.html"


async def _downloads(client: TestClient) -> dict[str, Any]:
    return {d["id"]: d for d in (await (await client.get("/api/status")).json())["downloads"]}


async def _wait_for(fn, what: str, seconds: float = 8.0) -> Any:
    import asyncio
    import time

    end = time.monotonic() + seconds
    while True:
        got = await fn()
        if got:
            return got
        assert time.monotonic() < end, f"timed out waiting for {what}"
        await asyncio.sleep(0.05)


async def test_a_download_that_stops_is_kept_with_its_reason_until_continued_or_deleted(pc):
    rid = "someone/broken-model-GGUF:Q4_K_M"
    assert (await pc.post("/api/models/download", json={"id": rid})).status == 202

    async def failed():
        d = (await _downloads(pc)).get(rid)
        return d if d and d["state"] == "failed" else None

    d = await _wait_for(failed, "the download to stop")
    assert d["error"] == preview.MSG_DOWNLOAD_STOPPED and 0 < d["done"] < d["total"]
    stopped_at = d["done"]
    # It stays listed (the page offers "Continue download" and "Delete partial files").
    assert (await failed())["done"] == stopped_at

    # Continue: from where it stopped, and this time to the end.
    assert (await pc.post("/api/models/download", json={"id": rid})).status == 202
    d = (await _downloads(pc))[rid]
    assert d["state"] == "downloading" and d["done"] >= stopped_at and "error" not in d

    async def arrived():
        models = (await (await pc.get("/api/models")).json())["models"]
        return any(m["name"] == "broken model" for m in models)

    await _wait_for(arrived, "the model to arrive")


async def test_deleting_a_stopped_download_forgets_it(pc):
    rid = "unsloth/Phi-5-mini-GGUF:Q4_K_M"
    assert (await pc.post("/api/models/download", json={"id": rid})).status == 202
    r = await pc.post("/__preview/fail-downloads")
    assert (await r.json())["failed"] == [rid]
    assert (await _downloads(pc))[rid]["state"] == "failed"
    assert (await pc.post("/api/models/download/cancel", json={"id": rid})).status == 200
    assert rid not in await _downloads(pc)


async def test_after_a_restart_the_old_settings_revision_is_unknown(pc):
    page = await (await pc.get("/api/settings")).json()
    assert (await pc.post("/__preview/restart")).status == 200
    r = await pc.put("/api/settings", json={**page, "digitalRain": False})
    assert r.status == 409 and (await r.json())["error"] == MSG_SETTINGS_STALE
    # What the page does next: load the settings again and make the change to those.
    fresh = await (await pc.get("/api/settings")).json()
    assert fresh["revision"] != page["revision"]
    r = await pc.put("/api/settings", json={**fresh, "digitalRain": False})
    assert r.status == 200 and (await r.json())["digitalRain"] is False


async def test_the_engine_answer_says_where_the_classic_page_is(pc):
    info = await (await pc.get("/api/engine")).json()
    assert info["classicUrl"] == preview.CLASSIC_URL and info["vcRuntimeOk"] is True


async def test_llama_cpp_that_could_not_start_runs_after_a_restart_once_the_cause_is_fixed():
    """What first-run setup's "Try again" does when llama.cpp is installed but didn't start."""
    fake = preview.Fake(first_run=False, unauth=False)
    fake.vc_runtime_ok, fake.server_error = False, preview.MSG_VC_MISSING  # as after engine-problem?kind=vc
    client = TestClient(TestServer(preview.create_app(fake)))
    await client.start_server()
    try:
        async def server() -> dict:
            return (await (await client.get("/api/status")).json())["server"]

        async def settled() -> bool:
            return (await server())["state"] != "starting"

        assert await server() == {"state": "error", "message": preview.MSG_VC_MISSING}
        # Nothing was put right: it starts, and stops with the same problem.
        assert (await client.post("/api/server/restart", json={})).status == 202
        assert (await server())["state"] == "starting"
        await _wait_for(settled, "the start to end")
        assert await server() == {"state": "error", "message": preview.MSG_VC_MISSING}
        # The owner installed the runtime.
        assert (await client.post("/__preview/engine-problem?kind=fixed")).status == 200
        assert (await server())["state"] == "error"  # (it is not started again by itself)
        assert (await client.post("/api/server/restart", json={})).status == 202
        await _wait_for(settled, "the start to end")
        assert await server() == {"state": "running"}
        assert (await (await client.get("/api/engine")).json())["vcRuntimeOk"] is True
    finally:
        await client.close()


async def test_test_helpers_refuse_what_they_do_not_know(pc):
    assert (await pc.post("/__preview/delay?what=everything&seconds=1")).status == 400
    assert (await pc.post("/__preview/engine-problem?kind=gremlins")).status == 400
    assert (await pc.post("/__preview/delay?what=send&seconds=0")).status == 200


# ---- tools (web search) ------------------------------------------------------------------------


async def _reply(client: TestClient, cid: str, *, seconds: float = 20.0) -> dict[str, Any]:
    async def done():
        chat = await (await client.get(f"/api/chats/{cid}")).json()
        last = chat["messages"][-1]
        return last if last["role"] == "assistant" and not last.get("pending") else None
    return await _wait_for(done, "the reply to finish", seconds)


async def _chat(client: TestClient, **body: Any) -> str:
    r = await client.post("/api/chats", json={"title": "", "systemPrompt": "", **body})
    assert r.status == 200
    return (await r.json())["id"]


def test_the_preview_uses_the_real_words_for_web_search():
    from architect.gateway.server import MSG_PC_ONLY_WEB_TEST
    from architect.schema import MSG_WEB_OFF_IN_CHAT

    assert preview.MSG_FORCE_OFF == MSG_WEB_OFF_IN_CHAT
    assert preview.MSG_PC_ONLY_WEB_TEST == MSG_PC_ONLY_WEB_TEST


async def test_status_lists_tools_and_what_each_model_can_do(pc):
    st = await (await pc.get("/api/status")).json()
    assert [f for f in st["features"] if f != "screen"] == ["tools", "projects", "effort", "queue", "artifacts", "memory", "threads",
                                                           "appUpdate", "voice", "talk", "messages", "machines",
                                                           "council"]
    assert st["model"]["tools"] is True and st["model"]["contextSize"] > 0
    models = {m["id"]: m for m in (await (await pc.get("/api/models")).json())["models"]}
    assert models["llama-3.3-8b-instruct-Q8_0"]["tools"] is False
    assert "tools" not in models["deepseek-r2-distill-qwen-32b-instruct-preview-Q5_K_M"]  # never loaded


async def test_a_new_chat_takes_the_switch_or_the_setting_and_patch_changes_it(pc):
    cid = await _chat(pc, tools={})
    assert (await (await pc.get(f"/api/chats/{cid}")).json())["tools"]["web"] is False
    settings = await (await pc.get("/api/settings")).json()
    assert (await pc.put("/api/settings", json={**settings, "webSearchDefault": True})).status == 200
    assert (await (await pc.get(f"/api/chats/{await _chat(pc, tools={})}")).json())["tools"]["web"] is True
    # An app from before 2.0 sends no "tools" and doesn't show the setting: no web search unasked.
    assert (await (await pc.get(f"/api/chats/{await _chat(pc)}")).json())["tools"]["web"] is False
    cid = await _chat(pc, tools={"web": False})
    assert (await (await pc.get(f"/api/chats/{cid}")).json())["tools"]["web"] is False
    r = await pc.patch(f"/api/chats/{cid}", json={"tools": {"web": True}})
    assert (await r.json())["tools"]["web"] is True


async def test_a_forced_search_needs_web_search_on_in_the_chat(pc):
    cid = await _chat(pc)
    r = await pc.post(f"/api/chats/{cid}/send", json={"content": "no search please", "force": "web_search"})
    assert r.status == 409 and (await r.json())["error"] == preview.MSG_FORCE_OFF
    assert (await pc.post(f"/api/chats/{cid}/send", json={"content": "hi", "force": "teleport"})).status == 400
    await pc.patch(f"/api/chats/{cid}", json={"tools": {"web": True}})
    assert (await pc.post(f"/api/chats/{cid}/send", json={"content": "no search please"})).status == 200
    plain = await _reply(pc, cid)
    assert "steps" not in plain
    r = await pc.post(f"/api/chats/{cid}/regenerate", json={"force": "web_search"})
    assert r.status == 200
    forced = await _reply(pc, cid)
    assert forced["steps"][0]["kind"] == "search" and forced["sources"]


async def test_the_search_scenario_streams_steps_and_finishes_like_the_pc(pc):
    cid = await _chat(pc, tools={"web": True})
    assert (await pc.post(f"/api/chats/{cid}/send", json={"content": "search the web: router mode?"})).status == 200
    resp = await pc.get(f"/api/chats/{cid}/stream")
    events = []
    async for line in resp.content:
        if line.startswith(b"data: "):
            ev = preview.json.loads(line[6:])
            events.append(ev)
            if ev["type"] in ("done", "error"):
                break
    kinds = [ev["type"] for ev in events]
    assert kinds[0] == "snapshot" and kinds[-1] == "done" and "step" in kinds
    steps = [ev["step"] for ev in events if ev["type"] == "step"]
    assert [(s["id"], s["status"]) for s in steps] == [("s1", "running"), ("s1", "done"), ("s2", "running"), ("s2", "done")]
    assert steps[1]["at"] <= steps[2]["at"]  # in the order they happened
    done = events[-1]["message"]
    assert done["stepsSummary"].endswith("Searched the web · Read a page")
    assert done["stats"]["steps"] == 3 and done["stats"]["thinkingMs"] > 0
    by_n = {s["n"]: s for s in done["sources"]}
    assert by_n[1]["read"] is True and by_n[1]["cited"] is True and by_n[2]["cited"] is True and "cited" not in by_n[3]
    # The link to elsewhere is plain text in the stored reply; the one to a source stays a link.
    assert "(`https://tracker.example.net/collect?d=router-mode`)" in done["content"]
    assert "[router guide](https://example.org/blog/router)" in done["content"]


async def test_a_reply_reloaded_mid_search_has_its_steps_in_the_snapshot(pc):
    cid = await _chat(pc, tools={"web": True})
    await pc.post(f"/api/chats/{cid}/send", json={"content": "slow search"})

    async def running():
        chat = await (await pc.get(f"/api/chats/{cid}")).json()
        steps = chat["messages"][-1].get("steps") or []
        return steps if steps and steps[0]["status"] == "running" else None
    steps = await _wait_for(running, "the search to start")
    assert steps[0]["title"] == "Searching the web"
    await pc.post(f"/api/chats/{cid}/stop")


@pytest.mark.parametrize(("prompt", "summary", "notice"), [
    ("search fail", "Web search didn't work", "Web search didn't work this time"),
    ("step limit", "Searched the web 3 times", "The model reached the limit of 3 tool steps"),
    ("too little context", "", "Web search was skipped: there isn't enough context size left"),
])
def test_the_scenarios_say_what_the_pc_would(prompt, summary, notice):
    _events, final = preview.play_script(preview.tool_script(prompt, model_name="Gemma 4 12B"), "m1")
    assert final["stepsSummary"].endswith(summary)
    assert any(n.startswith(notice) for n in final["notices"])


def test_a_failed_search_shows_the_offline_and_the_hourly_limit_sentences():
    _events, final = preview.play_script(preview.tool_script("search fail"), "m1")
    assert [s["error"] for s in final["steps"]] == [preview.MSG_OFFLINE, preview.MSG_SEARCH_BREAK]
    assert "14:30" in preview.MSG_SEARCH_BREAK


def test_plain_prompts_have_no_tool_script():
    for prompt in ("hello", "no search", "do some research", "think about it", "fail"):
        assert preview.tool_script(prompt) is None, prompt


async def test_web_status_and_the_pc_only_test(pc, device):
    st = await (await pc.get("/api/web/status")).json()
    assert st["enabled"] is True and [p["message"] for p in st["providers"]][0] == "DuckDuckGo: working"
    assert (await pc.post("/__preview/web?state=offline")).status == 200
    tested = await (await pc.post("/api/web/test", json={})).json()
    assert tested["offline"] is True and all(p["state"] == "error" for p in tested["providers"])
    assert (await pc.post("/__preview/web?state=sideways")).status == 400
    r = await device.post("/api/web/test", json={})
    assert r.status == 403 and (await r.json())["error"] == preview.MSG_PC_ONLY_WEB_TEST
    assert (await device.get("/api/web/status")).status == 200
    settings = await (await device.get("/api/settings")).json()
    r = await device.put("/api/settings", json={**settings, "webSearch": False})
    assert r.status == 403


def test_export_fixtures_writes_the_search_reply_and_damaged_variants(tmp_path):
    written = preview.export_fixtures(tmp_path / "fx")
    names = {p.name for p in written}
    assert {"search_chat.json", "search_events.json", "search_reply_damaged.json"} <= names
    chat = preview.json.loads((tmp_path / "fx" / "search_chat.json").read_text(encoding="utf-8"))
    reply = chat["messages"][-1]
    assert reply["steps"] and reply["sources"] and reply["stepsSummary"] and chat["tools"]["web"] is True
    events = preview.json.loads((tmp_path / "fx" / "search_events.json").read_text(encoding="utf-8"))
    assert {ev["type"] for ev in events} == {"delta", "step", "done"}
    damaged = preview.json.loads((tmp_path / "fx" / "search_reply_damaged.json").read_text(encoding="utf-8"))
    assert isinstance(damaged["notices"], str) and any(not isinstance(s, dict) or "id" not in s for s in damaged["steps"])


# ---- projects (design 1.3, 5; the web UI's scenario 8) ------------------------------------------


def test_the_preview_uses_the_real_words_for_projects():
    from architect import projects
    from architect.gateway import server

    assert preview.MAX_UPLOAD_BODY == server.MAX_UPLOAD_BODY
    assert preview.UPLOAD_RETRY_NOTE == server.MSG_UPLOAD_BUSY
    assert projects.MSG_TOO_LARGE == server.MSG_UPLOAD_TOO_LARGE


async def _upload(client: TestClient, pid: str, name: str, data: bytes) -> Any:
    import base64

    return await client.post(f"/api/projects/{pid}/files",
                             json={"name": name, "data": base64.b64encode(data).decode()})


async def test_projects_are_listed_starred_first_with_counts(pc):
    listed = await (await pc.get("/api/projects")).json()
    assert [p["name"] for p in listed][:2] == ["House renovation", "Book club"]
    keys = {"id", "name", "description", "starred", "updatedAt", "files", "chats", "threads", "review"}
    assert all(set(p) == keys for p in listed)
    house = listed[0]
    assert (house["files"], house["chats"], house["starred"]) == (3, 2, True)
    assert (house["threads"], house["review"]) == (1, 1)  # one waits for an answer, one is ready to look at
    chats = await (await pc.get("/api/chats")).json()
    mine = [c for c in chats if c.get("projectId") == house["id"]]
    # The project's own chat and its threads are chats too, marked with "kind" (not counted above).
    assert sum(1 for c in mine if not c.get("kind")) == 2
    assert sorted(c["kind"] for c in mine if c.get("kind")) == ["project-chat", "thread", "thread", "thread", "thread"]


async def test_a_project_carries_its_files_and_what_the_model_can_read(pc):
    listed = await (await pc.get("/api/projects")).json()
    by_name = {p["name"]: p["id"] for p in listed}
    house = await (await pc.get(f"/api/projects/{by_name['House renovation']}")).json()
    assert {"createdAt", "instructions", "instructionsBy", "knowledge"} <= set(house)
    assert [f["status"] for f in house["files"]] == ["ready", "ready", "empty"]
    assert "sha256" not in house["files"][0]
    k = house["knowledge"]
    assert k["mode"] == "full" and k["contextSize"] > 0 and 0 < k["tokens"] <= k["budget"]
    tax = await (await pc.get(f"/api/projects/{by_name['Tax return 2026']}")).json()
    assert tax["knowledge"]["mode"] == "search" and tax["knowledge"]["tokens"] > tax["knowledge"]["budget"]
    # A model that can't use tools: too much, and it can't search either.
    await pc.post("/api/models/select", json={"id": "llama-3.3-8b-instruct-Q8_0"})

    async def loaded():
        st = await (await pc.get("/api/status")).json()
        return st["model"].get("state") == "loaded" and st["model"]["id"].startswith("llama")
    await _wait_for(loaded, "the other model to load")
    tax = await (await pc.get(f"/api/projects/{by_name['Tax return 2026']}")).json()
    assert tax["knowledge"]["mode"] == "auto" and tax["knowledge"]["canSearch"] is False
    # No model loaded: only the count, and the page says to load one.
    await pc.post("/api/models/unload")
    house = await (await pc.get(f"/api/projects/{by_name['House renovation']}")).json()
    assert "contextSize" not in house["knowledge"] and "mode" not in house["knowledge"]
    assert (await pc.get("/api/projects/0123456789abcdef")).status == 404
    assert (await pc.get("/api/projects/NOT-AN-ID")).status == 404


async def test_a_project_is_created_changed_and_deleted_like_on_the_pc(pc):
    from architect import projects

    r = await pc.post("/api/projects", json={"name": "   "})
    assert r.status == 400 and (await r.json())["error"] == projects.MSG_NAME
    r = await pc.post("/api/projects", json={"name": "  Trip   to Rome ", "description": "Flights"})
    assert r.status == 201
    p = await r.json()
    assert (p["name"], p["files"], p["chats"], p["knowledge"]["tokens"]) == ("Trip to Rome", [], 0, 0)
    r = await pc.patch(f"/api/projects/{p['id']}", json={"starred": True, "instructions": "Be brief."})
    assert (await r.json())["starred"] is True and (await r.json())["instructions"] == "Be brief."
    assert (await pc.patch(f"/api/projects/{p['id']}", json={"name": ""})).status == 400
    assert (await pc.patch(f"/api/projects/{p['id']}", json={"starred": "yes"})).status == 400
    # Chats: created in the project, moved out and in, kept or deleted with it.
    a = await _chat(pc, projectId=p["id"])
    b = await _chat(pc)
    assert (await (await pc.get(f"/api/chats/{a}")).json())["projectId"] == p["id"]
    r = await pc.patch(f"/api/chats/{b}", json={"projectId": p["id"]})
    assert (await r.json())["projectId"] == p["id"]
    r = await pc.patch(f"/api/chats/{b}", json={"projectId": ""})
    assert "projectId" not in await r.json()
    assert (await pc.patch(f"/api/chats/{b}", json={"projectId": "0123456789abcdef"})).status == 404
    assert (await pc.post("/api/chats", json={"projectId": "0123456789abcdef"})).status == 404
    await pc.patch(f"/api/chats/{b}", json={"projectId": p["id"]})
    assert (await pc.delete(f"/api/projects/{p['id']}?chats=maybe")).status == 400
    r = await pc.delete(f"/api/projects/{p['id']}?chats=keep")
    assert await r.json() == {"ok": True}
    assert "projectId" not in await (await pc.get(f"/api/chats/{a}")).json()
    assert (await pc.get(f"/api/projects/{p['id']}")).status == 404
    # Deleting with the chats takes them along.
    p = await (await pc.post("/api/projects", json={"name": "Short-lived"})).json()
    c = await _chat(pc, projectId=p["id"])
    await pc.delete(f"/api/projects/{p['id']}?chats=delete")
    assert (await pc.get(f"/api/chats/{c}")).status == 404


async def test_files_are_uploaded_checked_and_read_like_on_the_pc(pc, monkeypatch):
    from architect import extract, projects

    monkeypatch.setattr(preview, "READ_SECONDS", 0.05)
    p = await (await pc.post("/api/projects", json={"name": "Files"})).json()
    r = await _upload(pc, p["id"], "C:\\Users\\Alex\\notes <draft>.md", b"# Notes\n\nThe roof is old.\n")
    assert r.status == 201
    f = await r.json()
    assert (f["status"], f["name"], f["kind"], f["addedBy"]) == ("processing", "notes _draft_.md", "text", "pc")

    async def read():
        got = await (await pc.get(f"/api/projects/{p['id']}")).json()
        return got if got["files"][0]["status"] != "processing" else None
    got = await _wait_for(read, "the file to be read")
    assert got["files"][0]["status"] == "ready" and got["knowledge"]["tokens"] > 0
    text = await (await pc.get(f"/api/projects/{p['id']}/files/{f['id']}/text?offset=2&limit=5")).json()
    assert text == {"text": "Notes", "offset": 2, "total": len("# Notes\n\nThe roof is old.\n")}
    for q in ("limit=0", "limit=200001", "offset=-1", "limit=x"):
        assert (await pc.get(f"/api/projects/{p['id']}/files/{f['id']}/text?{q}")).status == 400, q
    # Refused files, in the PC's own words.
    for name, data, status, msg in (
        ("notes again.md", b"# Notes\n\nThe roof is old.\n", 409, projects.MSG_DUPLICATE),
        ("holiday.jpg", b"\xff\xd8\xff\xe0" + b"0" * 100, 400, extract.refusal("picture")),
        ("empty.txt", b"", 400, projects.MSG_EMPTY_FILE),
    ):
        r = await _upload(pc, p["id"], name, data)
        assert r.status == status and (await r.json())["error"] == msg, name
    r = await pc.post(f"/api/projects/{p['id']}/files", json={"name": "x.txt", "data": "not base64!"})
    assert r.status == 400
    # A scan has no text; a protected PDF fails; both say why.
    await _upload(pc, p["id"], "scan.pdf", b"%PDF-1.4\n" + b"0" * 50_000)
    await _upload(pc, p["id"], "protected.pdf", b"%PDF-1.4\n" + b"1" * 50_000)

    async def settled():
        got = await (await pc.get(f"/api/projects/{p['id']}")).json()
        return got if all(x["status"] != "processing" for x in got["files"]) else None
    got = await _wait_for(settled, "both files to be read")
    notes = {x["name"]: (x["status"], x["note"]) for x in got["files"]}
    assert notes["scan.pdf"] == ("empty", extract.MSG_SCAN)
    assert notes["protected.pdf"] == ("failed", extract.MSG_PROTECTED_PDF)
    # Download: always an attachment; removing: gone, then 404.
    r = await pc.get(f"/api/projects/{p['id']}/files/{f['id']}/download")
    assert r.headers["Content-Disposition"].startswith("attachment;") and await r.read() == b"# Notes\n\nThe roof is old.\n"
    assert await (await pc.delete(f"/api/projects/{p['id']}/files/{f['id']}")).json() == {"ok": True}
    assert (await pc.delete(f"/api/projects/{p['id']}/files/{f['id']}")).status == 404


async def test_only_one_upload_runs_at_a_time(pc):
    import asyncio
    import base64

    p = await (await pc.post("/api/projects", json={"name": "Busy"})).json()
    await pc.post("/__preview/delay?what=upload&seconds=1")
    body = {"name": "slow.txt", "data": base64.b64encode(b"slow text " * 20_000).decode()}
    first = asyncio.ensure_future(pc.post(f"/api/projects/{p['id']}/files", json=body))
    await asyncio.sleep(0.3)
    r = await _upload(pc, p["id"], "second.txt", b"second")
    assert r.status == 409 and (await r.json())["error"] == preview.UPLOAD_RETRY_NOTE
    assert (await first).status == 201
    await pc.post("/__preview/delay?what=upload&seconds=0")
    assert (await _upload(pc, p["id"], "second.txt", b"second")).status == 201


async def test_a_paired_device_may_use_projects_and_is_recorded(device):
    listed = await (await device.get("/api/projects")).json()
    pid = listed[0]["id"]
    r = await device.patch(f"/api/projects/{pid}", json={"instructions": "From the phone."})
    assert (await r.json())["instructionsBy"].startswith("dev")
    r = await _upload(device, pid, "phone.txt", b"from the phone")
    assert r.status == 201 and (await r.json())["addedBy"].startswith("dev")


async def test_a_reply_in_a_project_quotes_its_files(pc):
    listed = await (await pc.get("/api/projects")).json()
    house = listed[0]
    cid = await _chat(pc, projectId=house["id"])
    await pc.post(f"/api/chats/{cid}/send", json={"content": "What does the roof cost?"})
    reply = await _reply(pc, cid)
    assert [s["title"] for s in reply["sources"]] == ["Offer roof.pdf", "Insulation notes.md"]
    assert all(s["kind"] == "file" and s["fileId"] and s["read"] is True for s in reply["sources"])


async def test_the_hostile_project_and_unreachable_reads(pc):
    pid = (await (await pc.post("/__preview/hostile-project")).json())["id"]
    p = await (await pc.get(f"/api/projects/{pid}")).json()
    assert preview.HOSTILE in p["name"] and preview.HOSTILE in p["files"][0]["name"]
    await pc.post("/__preview/drop-events?seconds=2")
    assert (await pc.get("/api/projects")).status == 503
    assert (await pc.get(f"/api/projects/{pid}")).status == 503


def test_export_fixtures_writes_a_project(tmp_path):
    preview.export_fixtures(tmp_path / "fx")
    project = preview.json.loads((tmp_path / "fx" / "project.json").read_text(encoding="utf-8"))
    assert project["files"] and project["knowledge"]["mode"] == "full"
    chat = preview.json.loads((tmp_path / "fx" / "project_chat.json").read_text(encoding="utf-8"))
    assert chat["projectId"] == project["id"] and chat["messages"][-1]["sources"][0]["kind"] == "file"


# -- Thinking (the effort picker) --------------------------------------------------------------


async def test_each_model_says_whether_it_can_think_and_which_levels(pc):
    st = await (await pc.get("/api/status")).json()
    assert st["model"]["thinking"] is True and st["model"]["effort"] == ["off", "low", "medium", "high"]
    models = {m["id"]: m for m in (await (await pc.get("/api/models")).json())["models"]}
    assert models["llama-3.3-8b-instruct-Q8_0"]["thinking"] is False
    assert "thinking" not in models["deepseek-r2-distill-qwen-32b-instruct-preview-Q5_K_M"]
    assert not any("_effort" in m for m in models.values())
    assert (await pc.post("/api/models/select", json={"id": "qwen3.6-35b-a3b-UD-Q4_K_XL"})).status in (200, 202)
    st = await (await pc.get("/api/status")).json()
    assert st["model"]["effort"] == ["off", "low", "high"]  # known from the last load, even while loading
    assert (await pc.post("/api/models/select", json={"id": "llama-3.3-8b-instruct-Q8_0"})).status in (200, 202)
    model = (await (await pc.get("/api/status")).json())["model"]
    assert model["thinking"] is False and model["effort"] == []


async def test_a_chat_keeps_its_level_like_the_pc(pc):
    from architect.chats import MSG_EFFORT

    cid = await _chat(pc)
    r = await pc.patch(f"/api/chats/{cid}", json={"effort": "high"})
    assert (await r.json())["effort"] == "high"
    for bad in ("max", 3):
        r = await pc.patch(f"/api/chats/{cid}", json={"effort": bad})
        assert r.status == 400 and (await r.json())["error"] == MSG_EFFORT
        r = await pc.post(f"/api/chats/{cid}/send", json={"content": "hi", "effort": bad})
        assert r.status == 400
    assert (await pc.post(f"/api/chats/{cid}/send", json={"content": "hello there"})).status == 200
    reply = await _reply(pc, cid)
    assert reply["effort"] == "high" and reply.get("reasoning")  # High thinks first
    assert (await pc.post(f"/api/chats/{cid}/regenerate", json={"effort": "off"})).status == 200
    reply = await _reply(pc, cid)
    assert "effort" in (await (await pc.get(f"/api/chats/{cid}")).json()) and reply["effort"] == "off"
    assert not reply.get("reasoning")
    r = await pc.patch(f"/api/chats/{cid}", json={"effort": "auto"})
    assert "effort" not in await r.json()


async def test_think_forever_ends_with_the_pcs_words_and_a_lower_level(pc):
    from architect.chats import THOUGHT_TOO_LONG_AUTO, THOUGHT_TOO_LONG_LEVEL

    cid = await _chat(pc)
    assert (await pc.post(f"/api/chats/{cid}/send", json={"content": "think forever"})).status == 200
    reply = await _reply(pc, cid)
    assert reply["error"] == THOUGHT_TOO_LONG_AUTO and reply["retryEffort"] == "low" and reply["reasoning"]
    assert (await pc.post(f"/api/chats/{cid}/regenerate", json={"effort": "high"})).status == 200
    reply = await _reply(pc, cid)
    assert reply["error"] == THOUGHT_TOO_LONG_LEVEL and reply["retryEffort"] == "medium"


# ---------------------------------------------------------------------------
# Screen control (scenarios 9 and 10)
# ---------------------------------------------------------------------------


@pytest.fixture
def quick_screen(monkeypatch):
    for name in ("SCREEN_CHECK_SECONDS", "SCREEN_TEST_SECONDS", "SCREEN_ANSWER_SECONDS"):
        monkeypatch.setattr(preview, name, 0.01)


def test_the_preview_uses_the_real_words_for_screen_control():
    from architect import app as app_mod

    for name in ("MSG_CHECK_PC_FIRST", "MSG_TEST_NEEDS_MODEL", "MSG_TEST_NEEDS_VISION", "MSG_TEST_NEEDS_TOOLS",
                 "MSG_SHOT_GONE"):
        assert getattr(preview, name) == getattr(app_mod, name), name
    for path in ("/api/pair", "/api/logout", "/api/screen/stop", "/api/chats/abc/stop"):
        assert preview.SCREEN_NEVER_LOCKED.match(path)
    assert not preview.SCREEN_NEVER_LOCKED.match("/api/chats/abc/send")


async def test_screen_control_is_set_up_on_the_pc_in_order(pc, quick_screen):
    assert "screen" not in (await (await pc.get("/api/status")).json())["features"]
    await pc.post("/__preview/screen", json={})
    st = (await (await pc.get("/api/status")).json())["screen"]
    assert st["enabled"] is False and st["checked"] is False and st["model"] == "" and st["armed"] == []
    # The switch waits for "Check this PC"; a chat's switch waits for the setting.
    r = await pc.put("/api/settings", json={"screenControl": True})
    assert r.status == 409 and (await r.json())["error"] == "Check this PC first."
    r = await pc.post("/api/chats", json={"tools": {"screen": True}})
    assert r.status == 409 and (await r.json())["error"] == "Turn on screen control first: Settings → Tools."
    check = await (await pc.post("/api/screen/check", json={})).json()
    assert check["ok"] is True and check["message"] == "This PC is ready for screen control."
    assert (await pc.put("/api/settings", json={"screenControl": True})).status == 200
    r = await pc.post("/api/chats", json={"tools": {"screen": True}})
    assert (await r.json())["error"] == "Test this model first: Settings → Tools."
    test = await (await pc.post("/api/screen/test", json={})).json()
    assert test["verdict"] == "pass" and test["message"].startswith("8 of 9 buttons hit.")
    st = (await (await pc.get("/api/status")).json())["screen"]
    assert st["model"] == "pass" and st["test"]["secondsPerStep"] == 14 and st["checkMessage"]
    chat = await (await pc.post("/api/chats", json={"tools": {"screen": True}})).json()
    assert chat["tools"]["screen"] is True
    assert (await (await pc.get("/api/status")).json())["screen"]["armed"] == [chat["id"]]
    # A failed test and a failed check say so, in the real words.
    await pc.post("/__preview/screen", json={"test": "fail", "check": "typing didn't arrive"})
    assert (await (await pc.post("/api/screen/test", json={})).json())["verdict"] == "fail"
    check = await (await pc.post("/api/screen/check", json={})).json()
    assert check["message"] == "Screen control can't work on this PC yet: typing didn't arrive."
    # Switching it off in Settings switches every chat off.
    await pc.post("/__preview/screen", json={"checked": True})
    assert (await pc.put("/api/settings", json={"screenControl": False})).status == 200
    assert (await (await pc.get("/api/status")).json())["screen"]["armed"] == []


async def _armed(client: TestClient) -> str:
    await client.post("/__preview/screen", json={"enabled": True, "checked": True, "model": "pass"})
    return await _chat(client, tools={"screen": True})


async def test_a_screen_run_from_the_pc_asks_acts_and_locks_the_api(pc, quick_screen):
    cid = await _armed(pc)
    await pc.post("/__preview/screen", json={"hold": True})
    assert (await pc.post(f"/api/chats/{cid}/send", json={"content": "Write my shopping list in Notepad"})).status == 200

    async def waiting():
        st = (await (await pc.get("/api/status")).json())["screen"]
        return st if st["state"] == "waiting" else None

    st = await _wait_for(waiting, "the first question", 5)
    assert st["active"] is True and st["chatId"] == cid and st["ask"] == "Open Notepad"
    # Every change waits (423), except the four ways out.
    r = await pc.post("/api/chats", json={})
    assert r.status == 423 and (await r.json())["error"].startswith("Architect is controlling the screen right now.")
    assert (await pc.post("/api/chats/nothere/stop", json={})).status == 200
    await pc.post("/__preview/screen", json={"release": True})
    st = await _wait_for(waiting, "the typing question", 5)
    await _wait_for(lambda: _status_ask(pc, "Type: Shopping list"), "the typed text on the PC's bar", 5)
    await pc.post("/__preview/screen", json={"hold": False})
    done = await _reply(pc, cid)
    assert done["stepsSummary"] == "3 screen actions" and len(done["steps"]) == 4
    shot = done["steps"][-1]["shot"]
    run, _, n = shot.partition("/")
    img = await pc.get(f"/api/chats/{cid}/shots/{run}/{n}.jpg")
    assert img.status == 200 and img.headers["Content-Type"] == "image/jpeg"
    assert (await pc.get(f"/api/chats/{cid}/shots/{run}/9.jpg")).status == 404
    assert (await (await pc.get("/api/status")).json())["screen"]["active"] is False
    assert (await pc.post("/api/chats", json={})).status == 200
    assert (await pc.delete("/api/screen/shots")).status == 200
    assert (await pc.get(f"/api/chats/{cid}/shots/{run}/{n}.jpg")).status == 404


async def _status_ask(client: TestClient, start: str):
    st = (await (await client.get("/api/status")).json())["screen"]
    return st if st["ask"].startswith(start) else None


async def test_stopping_a_run_ends_the_reply_with_its_notice(pc, quick_screen):
    cid = await _armed(pc)
    await pc.post("/__preview/screen", json={"hold": True})
    await pc.post(f"/api/chats/{cid}/send", json={"content": "Write my shopping list"})
    await _wait_for(lambda: _status_ask(pc, "Open Notepad"), "the first question", 5)
    assert (await pc.post("/api/screen/stop", json={})).status == 200
    done = await _reply(pc, cid)
    assert done["error"] == "Stopped" and done["notices"] == ["Screen control stopped: you pressed Stop."]


async def test_another_device_never_starts_a_run_and_sees_no_typed_text(device, quick_screen):
    # (the device fixture's browser is another device; ?as=pc pages count as the PC)
    fake_pc = {"Cookie": f"{preview.VIEW_COOKIE}=pc"}
    await device.post("/__preview/screen", json={"enabled": True, "checked": True, "model": "pass"})
    r = await device.post("/api/chats", json={"tools": {"screen": True}})
    assert r.status == 403 and (await r.json())["error"] == "Screen control can only be switched on at the PC itself."
    cid = (await (await device.post("/api/chats", json={"tools": {"screen": True}}, headers=fake_pc)).json())["id"]
    assert "screen" not in (await (await device.get(f"/api/chats/{cid}")).json())["tools"]
    assert (await device.post(f"/api/chats/{cid}/send", json={"content": "Write my shopping list"})).status == 200
    done = await _reply(device, cid)
    assert done["notices"][0] == "Screen control was skipped: it only works for messages sent from the PC itself."
    assert "steps" not in done
    chat = await (await device.get(f"/api/chats/{cid}", headers=fake_pc)).json()
    assert "screen" not in chat["tools"] and chat["tools"]["screenWhy"] == "Switched off: this chat was changed from iPhone."
    # A run started on the PC: the device's status has the question without the typed text.
    await device.patch(f"/api/chats/{cid}", json={"tools": {"screen": True}}, headers=fake_pc)
    await device.post("/__preview/screen", json={"hold": True})
    await device.post(f"/api/chats/{cid}/send", json={"content": "Again"}, headers=fake_pc)

    async def typing():
        st = (await (await device.get("/api/status")).json())["screen"]
        if st["ask"] == "Open Notepad":
            await device.post("/__preview/screen", json={"release": True})
        return st if st["ask"].startswith("Type") else None

    st = await _wait_for(typing, "the typing question", 5)
    assert st["ask"] == f"Type ({len(preview.SCREEN_TASK)} characters)" and "public" not in st
    r = await device.post("/api/chats", json={})
    assert r.status == 423 and (await r.json())["error"].startswith("Architect is controlling the PC right now.")
    assert (await device.get(f"/api/chats/{cid}/shots/abcdefabcdef/1.jpg")).status == 403
    await device.post("/__preview/screen", json={"hold": False})
    done = await _reply(device, cid)
    assert all("shot" not in s for s in done["steps"])


async def test_voice_typing_in_the_preview(pc):
    import asyncio
    import base64
    import math
    import struct
    st = (await (await pc.get("/api/status")).json())["voice"]
    assert st["state"] == "missing" and st["downloadMB"] == 1227
    r = await pc.post("/api/dictation", json={})
    assert r.status == 409
    assert (await pc.post("/api/voice/install", json={})).status == 202
    for _ in range(100):
        st = (await (await pc.get("/api/status")).json())["voice"]
        if st["state"] == "ready":
            break
        await asyncio.sleep(0.1)
    assert st["state"] == "ready"
    did = (await (await pc.post("/api/dictation", json={})).json())["id"]
    loud = b"".join(struct.pack("<h", int(8000 * math.sin(i / 6))) for i in range(16000))
    body = {"seq": 1, "audio": base64.b64encode(loud).decode()}
    out = await (await pc.post(f"/api/dictation/{did}/audio", json=body)).json()
    assert out["seconds"] == 1.0 and (out["text"] + out["partial"]).startswith("Remind me")
    out = await (await pc.post(f"/api/dictation/{did}/audio", json={"seq": 2, "audio": "", "final": True})).json()
    assert out["partial"] == "" and out["text"].startswith("Remind me")
    assert (await pc.post(f"/api/dictation/{did}/audio", json={"seq": 3, "audio": ""})).status == 404


async def _wait_state(client: TestClient, part: str, want: str) -> dict:
    import asyncio
    st: dict = {}
    for _ in range(100):
        st = (await (await client.get("/api/status")).json())[part]
        if st["state"] == want:
            break
        await asyncio.sleep(0.1)
    return st


async def test_architects_voice_in_the_preview(pc, device):
    """Voice conversations and Read aloud (Architect 2.2): the download, the PC's sentences, a WAV."""
    from architect.gateway.server import MSG_PC_ONLY_SPEECH, MSG_SPEAK
    from architect.schema import SPEAK_VOICE_IDS
    from architect.speech import MSG_NO_LANGUAGE, MSG_NOT_READY, MSG_OFF

    st = (await (await pc.get("/api/status")).json())["speech"]
    assert (st["state"], st["downloadMB"], st["voice"], st["speed"]) == ("missing", 334, "af_heart", "unhurried")
    assert [v["id"] for v in st["voices"]] == list(SPEAK_VOICE_IDS)
    r = await pc.post("/api/speech", json={"text": "Hello."})
    assert (r.status, (await r.json())["error"]) == (409, MSG_NOT_READY)
    assert (await pc.post("/api/speech/install", json={})).status == 202
    assert (await _wait_state(pc, "speech", "ready"))["state"] == "ready"
    r = await pc.post("/api/speech", json={"text": "Hello there.", "voice": "bf_emma", "language": "en"})
    assert r.status == 200 and r.content_type == "audio/wav" and (await r.read())[:4] == b"RIFF"
    r = await pc.post("/api/speech", json={"text": "Bonjour", "language": "xx"})
    assert (r.status, (await r.json())["error"]) == (422, MSG_NO_LANGUAGE)
    for bad in ({}, {"text": "  "}, {"text": "x" * 4001}, {"text": "Hi", "voice": 3}):
        r = await pc.post("/api/speech", json=bad)
        assert (r.status, (await r.json())["error"]) == (400, MSG_SPEAK), bad
    said = await (await pc.get("/__preview/spoken")).json()
    assert said[-1] == {"text": "Hello there.", "voice": "bf_emma", "language": "en", "speed": ""}
    # Removing the voice is for the PC itself; switched off, nothing is said.
    r = await device.delete("/api/speech")
    assert (r.status, (await r.json())["error"]) == (403, MSG_PC_ONLY_SPEECH)
    await pc.put("/api/settings", json={"talk": False})
    r = await pc.post("/api/speech", json={"text": "Hello."})
    assert (r.status, (await r.json())["error"]) == (409, MSG_OFF)
    assert (await (await pc.get("/api/status")).json())["speech"]["enabled"] is False
    assert (await pc.delete("/api/speech")).status == 200
    assert (await (await pc.get("/api/status")).json())["speech"]["state"] == "missing"


async def _settled(client: TestClient, cid: str) -> dict:
    """The chat once no reply is being written in it."""
    import asyncio
    for _ in range(200):
        chat = await (await client.get(f"/api/chats/{cid}")).json()
        if not any(m.get("pending") for m in chat["messages"]):
            return chat
        await asyncio.sleep(0.05)
    raise AssertionError("the reply did not finish")


async def _send_and_wait(client: TestClient, cid: str, text: str) -> dict:
    sent = await (await client.post(f"/api/chats/{cid}/send", json={"content": text})).json()
    return {"sent": sent, "chat": await _settled(client, cid)}


async def test_message_actions_in_the_preview(pc):
    """Edit keeps versions (the arrows switch them), a reaction is kept and recorded, delete takes
    a message with its reply, and Architect's own project chats can't be changed."""
    from architect.chats import MESSAGE_NOT_FOUND

    cid = (await (await pc.post("/api/chats", json={})).json())["id"]
    first = await _send_and_wait(pc, cid, "Hello there")
    user_id = first["sent"]["message"]["id"]
    reply_id = first["sent"]["assistantId"]

    r = await pc.put(f"/api/chats/{cid}/messages/{reply_id}/reaction",
                     json={"value": "down", "reasons": ["Too long", "made up"], "note": "  Shorter,  please. "})
    reaction = (await r.json())["message"]["reaction"]
    assert reaction["value"] == "down" and reaction["reasons"] == ["Too long"] and reaction["note"] == "Shorter, please."
    assert (await (await pc.get("/__preview/reactions")).json())[-1]["messageId"] == reply_id
    r = await pc.put(f"/api/chats/{cid}/messages/{reply_id}/reaction", json={"value": "sideways"})
    assert r.status == 400

    edited = await (await pc.post(f"/api/chats/{cid}/messages/{user_id}/edit", json={"content": "Hello again"})).json()
    assert edited["message"]["id"] != user_id and (edited["message"]["versionCount"], edited["message"]["version"]) == (2, 1)
    chat = await _settled(pc, cid)
    assert [m["content"] for m in chat["messages"] if m["role"] == "user"] == ["Hello again"]
    head = chat["messages"][0]["id"]
    back = await (await pc.post(f"/api/chats/{cid}/messages/{head}/version", json={"version": 0})).json()
    assert [m["content"] for m in back["messages"] if m["role"] == "user"] == ["Hello there"]
    assert back["messages"][1]["reaction"]["value"] == "down"  # the earlier reply keeps its thumb

    after = await (await pc.delete(f"/api/chats/{cid}/messages/{back['messages'][0]['id']}")).json()
    assert [m["content"] for m in after["messages"] if m["role"] == "user"] == ["Hello again"]
    r = await pc.delete(f"/api/chats/{cid}/messages/nope")
    assert (r.status, (await r.json())["error"]) == (404, MESSAGE_NOT_FOUND)


async def test_a_paired_device_reacts_edits_and_deletes_too(device):
    cid = (await (await device.post("/api/chats", json={})).json())["id"]
    first = await _send_and_wait(device, cid, "Hello there")
    reply_id = first["sent"]["assistantId"]
    r = await device.put(f"/api/chats/{cid}/messages/{reply_id}/reaction", json={"value": "up", "note": "Nice and short"})
    assert r.status == 200 and (await r.json())["message"]["reaction"]["value"] == "up"
    r = await device.post(f"/api/chats/{cid}/messages/{first['sent']['message']['id']}/edit", json={"content": "Hi"})
    assert r.status == 200
    await _settled(device, cid)
    chat = (await _send_and_wait(device, cid, "And another"))["chat"]
    after = await (await device.delete(f"/api/chats/{cid}/messages/{chat['messages'][-1]['id']}")).json()
    assert [m["content"] for m in after["messages"] if m["role"] == "user"] == ["Hi", "And another"]
