"""The thinking ("effort") control: Auto / Off / Low / Medium / High in the message box.

* llamasrv: whether a model can think (parse_caps), the levels it offers and the request fields
  of each level (effort_choices, effort_fields), budgets relative to the context size.
* tools/mockllama.py: thinking decided per request like llama.cpp, budgets, trained levels.
* chats: the chat's level is sticky, stamped on the reply and sent with every request of it (the
  tool loop's steps too); the "used all its room for thinking" error names a way out.
* app and gateway: the contract of docs/API.md ("Thinking").
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any, Optional

import pytest

from architect import llamasrv
from architect.chats import (
    MSG_EFFORT,
    THOUGHT_TOO_LONG,
    THOUGHT_TOO_LONG_AUTO,
    THOUGHT_TOO_LONG_LEVEL,
    THOUGHT_TOO_LONG_LOW,
    THOUGHT_TOO_LONG_OFF,
    ChatManager,
    ChatStore,
    _clean_chat,
)
from architect.llamasrv import (
    EFFORT_BUDGET_MESSAGE,
    ModelCaps,
    PresetEntry,
    effort_budget,
    effort_choices,
    effort_fields,
    parse_caps,
    write_preset,
)
from architect.schema import UserError
from tests.fakes import CURRENT_MODEL
from tests.test_app import local, loaded_in_architect_and_llama, make_app, reply_of, wait_for, watching  # noqa: F401
from tests.test_gateway import backend, client, clock, devices_path, make_client, web_dir  # noqa: F401
from tests.test_gateway import local as local_headers
from tests.test_llamasrv import collector, mock_router, mock_stats, mockllama  # noqa: F401
from tests.test_toolloop import Script, Tool, call, make_plan, said, stumble
from tests.test_toolloop import run as run_loop

BUDGET = ModelCaps(n_ctx=32768, thinking=True)
LEVELS = ModelCaps(n_ctx=32768, thinking=True, effort_levels=("low", "medium", "xhigh"))
NO_THINKING = ModelCaps(n_ctx=32768, thinking=False)


# ---------------------------------------------------------------------------
# llamasrv: can it think, which levels, which fields
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("template", "thinking"), [
    (mockllama.TEMPLATE_GEMMA, True), (mockllama.TEMPLATE_QWEN, True), (mockllama.TEMPLATE_QWEN_NEW, True),
    (mockllama.TEMPLATE_QWEN_LEVELS, True), (mockllama.TEMPLATE_PLAIN, False),
    ("{{ messages }}{% if enable_thinking %}x{% endif %}", True), ("[THINK]{{ x }}[/THINK]", True),
    ("<|START_THINKING|>", True), ("{{ bos_token }}{{ messages[0].content }}", False), ("", None), ("   ", None),
])
def test_thinking_is_read_from_the_template(template: str, thinking: Optional[bool]) -> None:
    assert parse_caps({"chat_template": template}).thinking is thinking


def test_trained_levels_mean_thinking_and_the_value_survives_a_round_trip() -> None:
    caps = parse_caps({"chat_template": "", "chat_template_caps": {"reasoning_effort_levels": ["low", "high"]}})
    assert caps.thinking is True and caps.effort_levels == ("low", "high")
    assert parse_caps({"chat_template_caps": {"supports_reasoning_effort": True}}).thinking is True
    for one in (BUDGET, LEVELS, NO_THINKING, ModelCaps()):
        assert ModelCaps.from_dict(json.loads(json.dumps(one.as_dict()))) == one
    assert ModelCaps.from_dict({"thinking": "yes"}).thinking is None


@pytest.mark.parametrize(("caps", "choices"), [
    (None, []), (ModelCaps(), []), (NO_THINKING, []),
    (BUDGET, ["off", "low", "medium", "high"]), (LEVELS, ["off", "low", "medium", "high"]),
    (ModelCaps(thinking=True, effort_levels=("low", "high")), ["off", "low", "high"]),
    (ModelCaps(thinking=True, effort_levels=("none", "low", "high", "off")), ["off", "low", "high"]),
    (ModelCaps(thinking=True, effort_levels=("on",)), ["off", "high"]),
    (ModelCaps(thinking=True, effort_levels=("none",)), ["off", "low", "medium", "high"]),
])
def test_the_levels_a_model_offers(caps: Optional[ModelCaps], choices: list[str]) -> None:
    assert effort_choices(caps) == choices


@pytest.mark.parametrize(("n_ctx", "budgets"), [
    (8192, (512, 1024, 2048)), (16384, (512, 2048, 4096)), (32768, (512, 2048, 8192)), (262144, (512, 2048, 8192)),
    (0, (512, 1024, 2048)), (4096, (256, 512, 1024)), (512, (64, 64, 128)),
])
def test_budgets_follow_the_context_size(n_ctx: int, budgets: tuple[int, int, int]) -> None:
    assert tuple(effort_budget(level, n_ctx) for level in ("low", "medium", "high")) == budgets
    caps = ModelCaps(n_ctx=n_ctx, thinking=True)
    for level, budget in zip(("low", "medium", "high"), budgets, strict=True):
        assert effort_fields(level, caps) == {
            "chat_template_kwargs": {"enable_thinking": True}, "thinking_budget_tokens": budget,
            "reasoning_budget_message": EFFORT_BUDGET_MESSAGE}


def test_fields_of_each_level() -> None:
    off = {"chat_template_kwargs": {"enable_thinking": False}}
    for caps in (BUDGET, LEVELS):
        assert effort_fields("auto", caps) == {} and effort_fields("off", caps) == off
        assert effort_fields("nonsense", caps) == {}
    # Trained levels: the template's own names, never a budget, never "none" for Off.
    assert effort_fields("low", LEVELS) == {"chat_template_kwargs": {"enable_thinking": True}, "reasoning_effort": "low"}
    assert effort_fields("medium", LEVELS)["reasoning_effort"] == "medium"
    assert effort_fields("high", LEVELS)["reasoning_effort"] == "xhigh"
    two = ModelCaps(thinking=True, effort_levels=("minimal", "max"))
    assert effort_fields("medium", two)["reasoning_effort"] == "max"  # (no Medium: the next one up)
    middle = ModelCaps(thinking=True, effort_levels=("a", "b", "c", "d"))
    assert effort_fields("medium", middle)["reasoning_effort"] == "c"
    # No thinking control: nothing at all, whatever the level.
    for caps in (None, ModelCaps(), NO_THINKING):
        assert all(effort_fields(level, caps) is None for level in ("auto", "off", "low", "high"))


# ---------------------------------------------------------------------------
# tools/mockllama.py: thinking as llama.cpp decides it
# ---------------------------------------------------------------------------


@pytest.fixture
async def thinking_router(tmp_path: Path, mock_router: Any) -> Any:  # noqa: F811
    write_preset(tmp_path / "presets.ini", {}, [
        PresetEntry("alpha", model=str(tmp_path / "alpha.gguf")),
        PresetEntry("qwen3.8-27b", model=str(tmp_path / "q.gguf")),
        PresetEntry("small-nothink", model=str(tmp_path / "n.gguf")),
    ])
    return await mock_router(models_max=3)


async def ask(m: Any, model: str, text: str, **options: Any) -> dict:
    _, on_delta = collector()
    return await asyncio.wait_for(m.client.chat_stream(model, [{"role": "user", "content": text}],
                                                       options=options, on_delta=on_delta), 10)


async def test_mock_reports_what_each_model_can_do(thinking_router: Any) -> None:
    m = thinking_router
    for mid in ("alpha", "qwen3.8-27b", "small-nothink"):
        await ask(m, mid, "hello")
    alpha, qwen, plain = [parse_caps(await m.client.props(mid)) for mid in ("alpha", "qwen3.8-27b", "small-nothink")]
    assert alpha.thinking is True and alpha.effort_levels == ()
    assert qwen.thinking is True and qwen.effort_levels == ("low", "medium", "xhigh")
    assert plain.thinking is False and effort_choices(plain) == []


async def test_mock_decides_thinking_like_llama_cpp(thinking_router: Any) -> None:
    m = thinking_router
    assert (await ask(m, "alpha", "hello"))["reasoning"] == ""  # nothing decides: the word "think" does
    assert (await ask(m, "alpha", "please think"))["reasoning"]
    on = {"chat_template_kwargs": {"enable_thinking": True}}
    off = {"chat_template_kwargs": {"enable_thinking": False}}
    assert (await ask(m, "alpha", "hello", **on))["reasoning"]
    assert (await ask(m, "alpha", "please think", **off))["reasoning"] == ""
    assert (await ask(m, "alpha", "please think", reasoning_effort="none"))["reasoning"] == ""
    assert (await ask(m, "small-nothink", "please think", **on))["reasoning"] == ""  # it can't
    with pytest.raises(UserError, match="enable_thinking"):
        await ask(m, "alpha", "hello", chat_template_kwargs={"enable_thinking": "false"})
    assert (await ask(m, "qwen3.8-27b", "hello", reasoning_effort="xhigh", **on))["reasoning"]
    with pytest.raises(UserError, match="not supported by the chat template"):
        await ask(m, "qwen3.8-27b", "hello", reasoning_effort="high", **on)
    m.router.models["alpha"].options["reasoning"] = "off"
    assert (await ask(m, "alpha", "please think"))["reasoning"] == ""
    assert (await ask(m, "alpha", "please think", **on))["reasoning"]  # the request wins over the preset


async def test_mock_budget_cuts_the_thinking_and_adds_the_message(thinking_router: Any) -> None:
    m = thinking_router
    long = await ask(m, "alpha", "mock:ponder about this")
    assert len(long["reasoning"].split()) >= mockllama.PONDER_TOKENS - 10
    cut = await ask(m, "alpha", "mock:ponder about this", thinking_budget_tokens=20,
                    reasoning_budget_message=EFFORT_BUDGET_MESSAGE)
    assert cut["reasoning"].endswith(EFFORT_BUDGET_MESSAGE) and len(cut["reasoning"].split()) < 40
    assert cut["content"]  # the answer still follows
    stats = await mock_stats(m)
    assert stats["budget_cuts"] == 1 and stats["last_request"]["thinking_budget_tokens"] == 20
    # A long thought that runs into max_tokens ends with "length" and no answer.
    stuck = await ask(m, "alpha", "mock:ponder", max_tokens=30)
    assert stuck["finishReason"] == "length" and stuck["reasoning"] and not stuck["content"]


# ---------------------------------------------------------------------------
# chats: the level of a chat and of each reply
# ---------------------------------------------------------------------------

MODEL = ("qwen3.6-35b", "Qwen 3.6 35B")


class Completer:
    """Records the extra request fields of every request; answers with ``result``."""

    def __init__(self, result: Optional[dict] = None):
        self.extras: list[Optional[dict]] = []
        self.result = result or {"content": "Hi.", "reasoning": "", "finishReason": "stop", "stats": {}}

    async def __call__(self, model_id: str, messages: list[dict], on_delta: Any, extra: Optional[dict] = None) -> dict:
        self.extras.append(copy.deepcopy(extra))
        await asyncio.sleep(0)
        if self.result.get("reasoning"):
            on_delta("", self.result["reasoning"])
        if self.result.get("content"):
            on_delta(self.result["content"], "")
        return copy.deepcopy(self.result)


def effort_of(caps: Optional[ModelCaps]) -> Any:
    async def effort(model_id: str, level: str) -> Optional[tuple[dict, list[str]]]:
        fields = effort_fields(level, caps)
        return None if fields is None else (fields, effort_choices(caps))
    return effort


async def _loaded() -> None:
    return None


@pytest.fixture
async def manager(tmp_path: Path) -> Any:
    made: list[ChatManager] = []

    def make(completer: Completer, caps: Optional[ModelCaps] = BUDGET, *, effort: Any = "default") -> ChatManager:
        store = ChatStore(tmp_path / f"chats{len(made)}")
        mgr = ChatManager(store, completer, lambda: MODEL, _loaded,
                          effort=effort_of(caps) if effort == "default" else effort)
        made.append(mgr)
        return mgr

    yield make
    for mgr in made:
        await mgr.shutdown()


async def finished(mgr: ChatManager, chat_id: str) -> dict:
    for _ in range(500):
        if not mgr.generating(chat_id):
            break
        await asyncio.sleep(0.01)
    return mgr._store.get(chat_id)


async def test_the_level_is_sticky_per_chat_and_goes_with_every_reply(manager: Any) -> None:
    done = Completer()
    mgr = manager(done)
    chat = mgr._store.create()
    await mgr.send(chat["id"], "Hello", effort="high")
    saved = await finished(mgr, chat["id"])
    assert saved["effort"] == "high" and saved["messages"][-1]["effort"] == "high"
    assert done.extras[-1] == effort_fields("high", BUDGET)
    # An older client sends no level: the chat's own is used.
    await mgr.send(chat["id"], "And again")
    saved = await finished(mgr, chat["id"])
    assert done.extras[-1] == effort_fields("high", BUDGET) and saved["messages"][-1]["effort"] == "high"
    # Regenerate with a level changes the chat's level too.
    await mgr.regenerate(chat["id"], effort="off")
    saved = await finished(mgr, chat["id"])
    assert done.extras[-1] == {"chat_template_kwargs": {"enable_thinking": False}} and saved["effort"] == "off"
    await mgr.regenerate(chat["id"])
    assert (await finished(mgr, chat["id"]))["messages"][-1]["effort"] == "off"
    # Auto: nothing is stored, and nothing extra is sent.
    await mgr.send(chat["id"], "Plain", effort="auto")
    saved = await finished(mgr, chat["id"])
    assert "effort" not in saved and "effort" not in saved["messages"][-1] and done.extras[-1] is None
    # The file holds it, and a reload reads it back.
    assert ChatStore(mgr._store.dir).get(chat["id"]).get("effort") is None


async def test_a_wrong_level_is_refused_before_anything_is_saved(manager: Any) -> None:
    mgr = manager(Completer())
    chat = mgr._store.create()
    for bad in ("max", "", 3, "HIGH"):
        with pytest.raises(UserError) as caught:
            await mgr.send(chat["id"], "Hello", effort=bad)  # type: ignore[arg-type]
        assert caught.value.message == MSG_EFFORT
        with pytest.raises(UserError):
            await mgr.regenerate(chat["id"], effort=bad)  # type: ignore[arg-type]
    assert mgr._store.get(chat["id"])["messages"] == []


async def test_a_model_without_thinking_gets_no_fields(manager: Any) -> None:
    for caps, effort in ((NO_THINKING, "default"), (BUDGET, None)):
        done = Completer()
        mgr = manager(done, caps, effort=effort)
        chat = mgr._store.create()
        await mgr.send(chat["id"], "Hello", effort="high")
        saved = await finished(mgr, chat["id"])
        assert done.extras == [None] and saved["effort"] == "high"  # (kept for a model that can)


async def test_a_failing_effort_lookup_leaves_the_model_to_decide(manager: Any) -> None:
    async def broken(model_id: str, level: str) -> Any:
        raise RuntimeError("boom")

    done = Completer()
    mgr = manager(done, effort=broken)
    chat = mgr._store.create()
    await mgr.send(chat["id"], "Hello", effort="low")
    saved = await finished(mgr, chat["id"])
    assert done.extras == [None] and saved["messages"][-1]["content"] == "Hi."


THOUGHT_ONLY = {"content": "", "reasoning": "Hmm. " * 20, "finishReason": "length", "stats": {}}


@pytest.mark.parametrize(("caps", "level", "error", "retry"), [
    (BUDGET, "auto", THOUGHT_TOO_LONG_AUTO, "low"),
    (BUDGET, "high", THOUGHT_TOO_LONG_LEVEL, "medium"),
    (BUDGET, "medium", THOUGHT_TOO_LONG_LEVEL, "low"),
    (BUDGET, "low", THOUGHT_TOO_LONG_LOW, "off"),
    (BUDGET, "off", THOUGHT_TOO_LONG_OFF, ""),
    (ModelCaps(thinking=True, effort_levels=("low", "high")), "high", THOUGHT_TOO_LONG_LEVEL, "low"),
    (NO_THINKING, "high", THOUGHT_TOO_LONG, ""),
    (None, "auto", THOUGHT_TOO_LONG, ""),
])
async def test_used_all_its_room_for_thinking_names_a_way_out(manager: Any, caps: Optional[ModelCaps], level: str,
                                                             error: str, retry: str) -> None:
    mgr = manager(Completer(THOUGHT_ONLY), caps)
    chat = mgr._store.create()
    await mgr.send(chat["id"], "Hello", effort=level)
    reply = (await finished(mgr, chat["id"]))["messages"][-1]
    assert reply["error"] == error and reply.get("retryEffort", "") == retry
    assert "Settings" not in error or caps in (None, NO_THINKING)


def test_stored_levels_are_checked_when_a_chat_is_read() -> None:
    raw = {"id": "c0ffee00", "effort": "medium", "messages": [
        {"role": "assistant", "content": "x", "effort": "high", "retryEffort": "low"},
        {"role": "assistant", "content": "y", "effort": "max", "retryEffort": 2}]}
    chat = _clean_chat(raw, "c0ffee00")
    assert chat["effort"] == "medium"
    assert (chat["messages"][0]["effort"], chat["messages"][0]["retryEffort"]) == ("high", "low")
    assert "effort" not in chat["messages"][1] and "retryEffort" not in chat["messages"][1]
    for bad in ("auto", "max", 1, None):
        assert "effort" not in _clean_chat({**raw, "effort": bad}, "c0ffee00")


async def test_the_store_changes_the_level_without_touching_the_order(tmp_path: Path) -> None:
    store = ChatStore(tmp_path / "chats")
    chat = store.create()
    updated = store.update(chat["id"], effort="low")
    assert updated["effort"] == "low" and updated["updatedAt"] == chat["updatedAt"]
    assert (await store.update_async(chat["id"], effort="auto")).get("effort") is None
    with pytest.raises(UserError):
        store.update(chat["id"], effort="xhigh")


# ---------------------------------------------------------------------------
# The tool loop: the same level on every step, and none when it switches thinking off
# ---------------------------------------------------------------------------


async def test_every_step_of_a_tool_run_gets_the_level_and_the_rescue_drops_it() -> None:
    fields = effort_fields("high", BUDGET)
    assert fields is not None
    plan = make_plan(Tool(), step_extra={"presence_penalty": 0, **fields})
    # A step that only thought until it ran out of room goes straight to the rescue (the same
    # request again would think just as long).
    script = Script(said(calls=[call("web_search", {"query": "a"})]), stumble("thinking-only"), said("Short answer."))
    result, _ = await run_loop(script, plan)
    assert result["content"] == "Short answer."
    extras = script.extras()
    assert len(extras) == 3
    for extra in extras[:2]:
        assert extra["thinking_budget_tokens"] == 8192 and extra["chat_template_kwargs"] == {"enable_thinking": True}
        assert extra["presence_penalty"] == 0
    last = extras[-1]  # the rescue: thinking off, and nothing a template could refuse with it
    assert last["chat_template_kwargs"] == {"enable_thinking": False}
    assert not any(key in last for key in llamasrv.EFFORT_FIELDS)


async def test_a_level_is_not_overridden_by_the_tool_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from architect.tools import loop as loop_mod

    monkeypatch.setattr(loop_mod, "TOOL_REASONING_BUDGET", 1024)
    fields = effort_fields("low", LEVELS)
    assert fields is not None
    script = Script(said("Done."))
    await run_loop(script, make_plan(Tool(), step_extra={"presence_penalty": 0, **fields}))
    assert script.extras()[0]["reasoning_effort"] == "low" and "reasoning_budget_tokens" not in script.extras()[0]


# ---------------------------------------------------------------------------
# The app against the mock: status, model list, request fields
# ---------------------------------------------------------------------------


async def test_the_app_offers_the_levels_of_the_loaded_model_and_sends_them(make_app: Any, tmp_path: Path) -> None:  # noqa: F811
    budget, levels, plain = "qwen3.6-local", "qwen3.8-local", "tiny-nothink"
    ns = await make_app(router=True, local_models=[local(mid, str(tmp_path / f"{mid}.gguf"))
                                                   for mid in (budget, levels, plain)])
    app, router = ns.app, ns.router
    assert "effort" in app.status()["features"]
    async with watching(app):
        # A budget model: four levels; the budget follows its context size.
        await app.select_model(budget)
        await loaded_in_architect_and_llama(ns, budget)
        model = await wait_for(lambda: "thinking" in app.status()["model"] and app.status()["model"], what="caps")
        assert model["thinking"] is True and model["effort"] == ["off", "low", "medium", "high"]
        chat = await app.create_chat()
        await app.send_message(chat["id"], "Hello", effort="high")
        assert (await reply_of(app, chat["id"]))["type"] == "done"
        sent = router.last_request
        assert sent["chat_template_kwargs"] == {"enable_thinking": True}
        assert sent["thinking_budget_tokens"] == effort_budget("high", router.models[budget].context_length)
        assert (await app.get_chat(chat["id"]))["effort"] == "high"
        assert (await app.update_chat(chat["id"], effort="off"))["effort"] == "off"
        await app.regenerate(chat["id"])
        await reply_of(app, chat["id"])
        assert router.last_request["chat_template_kwargs"] == {"enable_thinking": False}
        assert "thinking_budget_tokens" not in router.last_request

        # Trained levels: the template's own names.
        await app.select_model(levels)
        await loaded_in_architect_and_llama(ns, levels)
        await wait_for(lambda: app.status()["model"].get("thinking") is True, what="caps")
        await app.regenerate(chat["id"], effort="high")
        assert (await reply_of(app, chat["id"]))["type"] == "done"
        assert router.last_request["reasoning_effort"] == "xhigh"

        # A model that can't think: the reason is known, nothing is sent.
        await app.select_model(plain)
        await loaded_in_architect_and_llama(ns, plain)
        model = await wait_for(lambda: "thinking" in app.status()["model"] and app.status()["model"], what="caps")
        assert model["thinking"] is False and model["effort"] == []
        await app.send_message(chat["id"], "Hello again")
        assert (await reply_of(app, chat["id"]))["type"] == "done"
        assert not any(key in router.last_request for key in ("chat_template_kwargs", *llamasrv.EFFORT_FIELDS))

        # The model list remembers it, and so does the status once the model is unloaded.
        listed = {m["id"]: m.get("thinking") for m in await app.models()}
        assert listed[budget] is True and listed[levels] is True and listed[plain] is False
        await app.unload_model()
        await wait_for(lambda: "tools" not in app.status()["model"], what="unloaded")
        assert app.status()["model"]["thinking"] is False


async def test_a_budget_keeps_a_long_thought_from_eating_the_answer(make_app: Any, tmp_path: Path) -> None:  # noqa: F811
    mid = "qwen3.6-local"
    ns = await make_app(router=True, local_models=[local(mid, str(tmp_path / "q.gguf"))])
    app, router = ns.app, ns.router
    async with watching(app):
        await app.select_model(mid)
        await loaded_in_architect_and_llama(ns, mid)
        await wait_for(lambda: app.status()["model"].get("thinking") is True, what="caps")
        chat = await app.create_chat()
        await app.send_message(chat["id"], "mock:ponder this", effort="low")
        reply = (await reply_of(app, chat["id"]))["message"]
        assert reply["content"] and reply["reasoning"].endswith(EFFORT_BUDGET_MESSAGE)
        assert router.stats["budget_cuts"] == 1


# ---------------------------------------------------------------------------
# The gateway: the field on send, regenerate and a chat change
# ---------------------------------------------------------------------------


async def test_gateway_checks_and_passes_the_level(client: Any, backend: Any) -> None:  # noqa: F811
    headers = local_headers(client)
    chat = await (await client.post("/api/chats", json={}, headers=headers)).json()
    r = await client.post(f"/api/chats/{chat['id']}/send", json={"content": "Hi", "effort": "high"}, headers=headers)
    assert r.status == 200 and backend.said("send_message")[-1]["effort"] == "high"
    r = await client.post(f"/api/chats/{chat['id']}/send", json={"content": "Hi"}, headers=headers)
    assert r.status in (200, 409) and "effort" not in backend.said("send_message")[-1]
    for bad in ("max", 3, ""):
        r = await client.post(f"/api/chats/{chat['id']}/send", json={"content": "Hi", "effort": bad}, headers=headers)
        assert r.status == 400 and "effort" in (await r.json())["error"]
        r = await client.post(f"/api/chats/{chat['id']}/regenerate", json={"effort": bad}, headers=headers)
        assert r.status == 400
        r = await client.patch(f"/api/chats/{chat['id']}", json={"effort": bad}, headers=headers)
        assert r.status == 400
    await asyncio.sleep(0.3)  # (the fake reply ends)
    r = await client.post(f"/api/chats/{chat['id']}/regenerate", json={"effort": "low"}, headers=headers)
    assert r.status == 200 and backend.said("regenerate")[-1]["effort"] == "low"
    r = await client.patch(f"/api/chats/{chat['id']}", json={"effort": "medium"}, headers=headers)
    assert r.status == 200 and (await r.json())["effort"] == "medium"
    assert backend.said("update_chat")[-1]["effort"] == "medium"
    r = await client.patch(f"/api/chats/{chat['id']}", json={"effort": "auto"}, headers=headers)
    assert "effort" not in await r.json()
    models = await (await client.get("/api/models", headers=headers)).json()
    entries = models if isinstance(models, list) else models["models"]
    assert next(m for m in entries if m["id"] == CURRENT_MODEL)["thinking"] is False
