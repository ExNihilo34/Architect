"""Message actions (Architect 2.2): edit and send again, Retry anywhere, versions, delete, thumbs up
or down (architect/chats.py). Like Claude: what was there before an edit or a retry stays as another
version, and arrows switch between versions."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import pytest

from architect import chats
from architect.chats import ChatManager, ChatStore, build_history
from architect.schema import MAX_VERSIONS, Busy, NotFound, UserError

MODEL = ("gemma-3-4b-it-Q4_K_M", "Gemma 3 4B")


class Answers:
    """Answers "Answer 1", "Answer 2", ...; remembers every request. ``fail_next`` makes the next
    reply fail; ``gate`` (when set) holds replies until it is set."""

    def __init__(self) -> None:
        self.n = 0
        self.requests: list[list[dict]] = []
        self.fail_next = False
        self.gate: asyncio.Event | None = None

    async def __call__(self, model_id: str, messages: list[dict], on_delta: Any) -> dict:
        self.requests.append(copy.deepcopy(messages))
        if self.gate is not None:
            await self.gate.wait()
        if self.fail_next:
            self.fail_next = False
            raise ConnectionError("lost")
        self.n += 1
        text = f"Answer {self.n}"
        on_delta(text, "")
        return {"content": text, "reasoning": "", "finishReason": "stop", "stats": {}}


async def _loaded() -> None:
    return None


@pytest.fixture
async def setup(tmp_path: Path):
    store = ChatStore(tmp_path / "chats")
    answers = Answers()
    feedback: list[tuple[str, str]] = []
    mgr = ChatManager(store, answers, lambda: MODEL, _loaded, on_feedback=lambda c, t: feedback.append((c, t)))
    try:
        yield store, mgr, answers, feedback
    finally:
        await mgr.shutdown()


async def done(mgr: ChatManager, chat_id: str) -> None:
    async def run() -> None:
        async for _ in mgr.stream(chat_id):
            pass

    await asyncio.wait_for(run(), 5)
    for _ in range(200):
        if not mgr.generating(chat_id):
            return
        await asyncio.sleep(0.005)


def said(store: ChatStore, chat_id: str) -> list[str]:
    return [m["content"] for m in store.get(chat_id)["messages"]]


def shown(store: ChatStore, chat_id: str) -> list[dict]:
    return chats.light_chat(store.get(chat_id))["messages"]


async def talk(store: ChatStore, mgr: ChatManager, *questions: str) -> str:
    chat = store.create("")
    for q in questions:
        await mgr.send(chat["id"], q)
        await done(mgr, chat["id"])
    return chat["id"]


# ---------------------------------------------------------------------------
# Retry keeps the reply before as another version
# ---------------------------------------------------------------------------


async def test_retry_keeps_versions_and_arrows_switch(setup, tmp_path):
    store, mgr, _answers, _fb = setup
    cid = await talk(store, mgr, "Hi")
    await mgr.regenerate(cid)
    await done(mgr, cid)
    assert said(store, cid) == ["Hi", "Answer 2"]
    reply = shown(store, cid)[1]
    assert (reply["versionCount"], reply["version"]) == (2, 1) and "alts" not in reply
    out = await mgr.show_version(cid, reply["id"], 0)
    assert [m["content"] for m in out["messages"]] == ["Hi", "Answer 1"]
    assert out["messages"][1]["version"] == 0 and "alts" not in out["messages"][1]
    # The versions survive a restart of Architect.
    again = ChatStore(tmp_path / "chats")
    assert [m["content"] for m in again.get(cid)["messages"]] == ["Hi", "Answer 1"]
    first = again.get(cid)["messages"][1]
    await mgr.show_version(cid, first["id"], 1)
    assert said(store, cid) == ["Hi", "Answer 2"]
    with pytest.raises(UserError):
        await mgr.show_version(cid, first["id"], 5)


async def test_a_failed_reply_is_not_kept(setup):
    store, mgr, answers, _fb = setup
    cid = await talk(store, mgr, "Hi")
    answers.fail_next = True
    await mgr.regenerate(cid)
    await done(mgr, cid)
    assert shown(store, cid)[1]["versionCount"] == 2 and store.get(cid)["messages"][1].get("error")
    await mgr.regenerate(cid)  # the failed one goes, "Answer 1" stays
    await done(mgr, cid)
    reply = shown(store, cid)[1]
    assert reply["content"] == "Answer 2" and (reply["versionCount"], reply["version"]) == (2, 1)
    await mgr.show_version(cid, reply["id"], 0)
    assert said(store, cid) == ["Hi", "Answer 1"]


async def test_retry_an_older_reply_branches_there(setup):
    store, mgr, answers, _fb = setup
    cid = await talk(store, mgr, "One", "Two")
    first_reply = store.get(cid)["messages"][1]
    await mgr.regenerate(cid, message_id=first_reply["id"])
    await done(mgr, cid)
    assert said(store, cid) == ["One", "Answer 3"]
    assert answers.requests[-1][-1]["content"] == "One"  # only what came before the reply
    head = shown(store, cid)[1]
    await mgr.show_version(cid, head["id"], 0)
    assert said(store, cid) == ["One", "Answer 1", "Two", "Answer 2"]


# ---------------------------------------------------------------------------
# Edit and send again
# ---------------------------------------------------------------------------


async def test_edit_sends_again_and_keeps_the_conversation_before(setup):
    store, mgr, answers, _fb = setup
    cid = await talk(store, mgr, "One", "Two")
    first = store.get(cid)["messages"][0]
    message, reply_id = await mgr.edit_message(cid, first["id"], "One, better", via="pc")
    await done(mgr, cid)
    assert message["content"] == "One, better" and (message["versionCount"], message["version"]) == (2, 1)
    assert "alts" not in message
    assert said(store, cid) == ["One, better", "Answer 3"]
    assert store.get(cid)["messages"][1]["id"] == reply_id
    assert [m["content"] for m in answers.requests[-1] if m["role"] != "system"] == ["One, better"]
    await mgr.show_version(cid, message["id"], 0)
    assert said(store, cid) == ["One", "Answer 1", "Two", "Answer 2"]
    # Editing an edited message adds a third version.
    again = store.get(cid)["messages"][0]
    second, _ = await mgr.edit_message(cid, again["id"], "One, third time")
    await done(mgr, cid)
    assert (second["versionCount"], second["version"]) == (3, 2)


async def test_edit_keeps_pictures_and_checks_the_text(setup):
    store, mgr, _answers, _fb = setup
    cid = await talk(store, mgr, "Hi")
    first = store.get(cid)["messages"][0]
    with pytest.raises(UserError):
        await mgr.edit_message(cid, first["id"], "   ")
    with pytest.raises(NotFound):
        await mgr.edit_message(cid, store.get(cid)["messages"][1]["id"], "not mine")  # a reply
    with pytest.raises(NotFound):
        await mgr.edit_message(cid, "nope", "x")


async def test_no_edit_while_a_reply_is_written(setup):
    store, mgr, answers, _fb = setup
    cid = await talk(store, mgr, "Hi")
    answers.gate = asyncio.Event()
    await mgr.send(cid, "More")
    first = store.get(cid)["messages"][0]
    with pytest.raises(Busy):
        await mgr.edit_message(cid, first["id"], "Hello")
    with pytest.raises(Busy):
        await mgr.delete_message(cid, first["id"])
    answers.gate.set()
    await done(mgr, cid)


async def test_versions_are_capped(setup):
    store, mgr, _answers, _fb = setup
    cid = await talk(store, mgr, "Hi")
    for _ in range(MAX_VERSIONS + 2):
        await mgr.regenerate(cid)
        await done(mgr, cid)
    reply = shown(store, cid)[1]
    assert reply["versionCount"] == MAX_VERSIONS and reply["version"] == MAX_VERSIONS - 1
    assert reply["content"] == f"Answer {MAX_VERSIONS + 3}"


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


async def test_delete_messages(setup):
    store, mgr, _answers, _fb = setup
    cid = await talk(store, mgr, "One", "Two", "Three")
    msgs = store.get(cid)["messages"]
    out = await mgr.delete_message(cid, msgs[2]["id"])  # "Two" goes with its reply
    assert [m["content"] for m in out["messages"]] == ["One", "Answer 1", "Three", "Answer 3"]
    out = await mgr.delete_message(cid, msgs[5]["id"])  # a reply alone
    assert [m["content"] for m in out["messages"]] == ["One", "Answer 1", "Three"]
    assert said(store, cid) == ["One", "Answer 1", "Three"]
    with pytest.raises(NotFound):
        await mgr.delete_message(cid, msgs[5]["id"])


async def test_delete_at_a_version_shows_the_one_before(setup):
    store, mgr, _answers, _fb = setup
    cid = await talk(store, mgr, "Hi")
    for _ in range(2):
        await mgr.regenerate(cid)
        await done(mgr, cid)
    reply = shown(store, cid)[1]
    assert (reply["versionCount"], reply["content"]) == (3, "Answer 3")
    out = await mgr.delete_message(cid, reply["id"])
    assert out["messages"][1]["content"] == "Answer 2"
    assert (out["messages"][1]["versionCount"], out["messages"][1]["version"]) == (2, 1)
    out = await mgr.delete_message(cid, out["messages"][1]["id"])
    assert out["messages"][1]["content"] == "Answer 1" and "versionCount" not in out["messages"][1]


async def test_project_chats_and_threads_stay_as_they_were(setup):
    store, mgr, _answers, _fb = setup
    chat = store.create("", project_id="a1b2c3d4e5f6a7b8", kind="project-chat")  # (the project chat)
    assert store.get(chat["id"])["kind"] == "project-chat"
    await mgr.send(chat["id"], "Hi")
    await done(mgr, chat["id"])
    first = store.get(chat["id"])["messages"][0]
    with pytest.raises(UserError) as e:
        await mgr.delete_message(chat["id"], first["id"])
    assert e.value.status == 409
    with pytest.raises(UserError):
        await mgr.edit_message(chat["id"], first["id"], "Hello")


# ---------------------------------------------------------------------------
# Thumbs up or down: Architect learns from it
# ---------------------------------------------------------------------------


async def test_a_thumbs_down_reaches_the_next_reply_and_the_memory(setup):
    store, mgr, answers, feedback = setup
    cid = await talk(store, mgr, "Explain tides")
    reply = store.get(cid)["messages"][1]
    out = await mgr.react(cid, reply["id"], {"value": "down", "reasons": ["Too long", "Made up"],
                                             "note": "  shorter   please "})
    assert out["reaction"]["value"] == "down" and out["reaction"]["reasons"] == ["Too long"]
    assert out["reaction"]["note"] == "shorter please" and out["reaction"]["at"]
    assert feedback == [(cid, "a thumbs down (Too long): “shorter please”")]
    assert json.loads((store.dir / f"{cid}.json").read_text())["messages"][1]["reaction"]["value"] == "down"
    # The next message carries it, in the request only.
    await mgr.send(cid, "And the moon?")
    await done(mgr, cid)
    sent = [m for m in answers.requests[-1] if m["role"] == "user"]
    assert sent[-1]["content"].startswith("(About your reply above, I gave a thumbs down (Too long): "
                                          "“shorter please”.)\n\nAnd the moon?")
    assert said(store, cid)[2] == "And the moon?"


async def test_retry_after_a_thumbs_down_is_told_what_was_wrong(setup):
    store, mgr, answers, _fb = setup
    cid = await talk(store, mgr, "Explain tides")
    reply = store.get(cid)["messages"][1]
    await mgr.react(cid, reply["id"], {"value": "down", "reasons": ["Not true"]})
    await mgr.regenerate(cid)
    await done(mgr, cid)
    system = answers.requests[-1][0]
    assert system["role"] == "system" and "a thumbs down (Not true)" in system["content"]
    assert "retryNote" not in shown(store, cid)[1]
    # A retry without a thumbs down isn't told anything.
    await mgr.regenerate(cid)
    await done(mgr, cid)
    assert all(m["role"] != "system" for m in answers.requests[-1])


async def test_thumbs_up_and_taking_it_back(setup):
    store, mgr, _answers, feedback = setup
    cid = await talk(store, mgr, "Hi")
    reply = store.get(cid)["messages"][1]
    out = await mgr.react(cid, reply["id"], {"value": "up"})
    assert out["reaction"]["value"] == "up" and feedback == []  # nothing to learn from a bare thumbs up
    await mgr.react(cid, reply["id"], {"value": "up", "note": "Loved the example"})
    assert feedback == [(cid, "a thumbs up: “Loved the example”")]
    out = await mgr.react(cid, reply["id"], None)
    assert "reaction" not in out and "reaction" not in store.get(cid)["messages"][1]
    with pytest.raises(UserError):
        await mgr.react(cid, reply["id"], {"value": "meh"})
    with pytest.raises(NotFound):
        await mgr.react(cid, store.get(cid)["messages"][0]["id"], {"value": "up"})  # not a reply


# ---------------------------------------------------------------------------
# Stored shapes
# ---------------------------------------------------------------------------


def test_damaged_versions_are_dropped_and_kept_ones_cleaned():
    good = {"id": "a1", "role": "assistant", "content": "B", "alt": 1,
            "alts": [[{"id": "a0", "role": "assistant", "content": "A"}, {"role": "bad"}], None]}
    clean = chats._clean_message(good)
    assert clean["alt"] == 1 and clean["alts"][0] == [{"id": "a0", "role": "assistant", "content": "A"}]
    for alts, alt in (([None], 0), ([[], None], 1), ([["x"], None], 0), ("no", 0), ([[{"role": "user"}], None], True)):
        msg = chats._clean_message({"id": "a1", "role": "assistant", "content": "B", "alts": alts, "alt": alt})
        assert "alts" not in msg and "alt" not in msg, (alts, alt)
    assert "reaction" not in chats._clean_message({"role": "assistant", "content": "x", "reaction": {"value": "x"}})
    assert "reaction" not in chats._clean_message({"role": "user", "content": "x", "reaction": {"value": "up"}})


def test_light_message_hides_what_is_only_for_architect():
    msg = {"id": "a", "role": "assistant", "content": "x", "alts": [[{"role": "assistant", "content": "y"}], None],
           "alt": 1, "retryNote": "a thumbs down"}
    light = chats.light_message(msg)
    assert light == {"id": "a", "role": "assistant", "content": "x", "versionCount": 2, "version": 1}
    plain = {"id": "b", "role": "user", "content": "hi"}
    assert chats.light_message(plain) is plain


def test_spoken_messages_get_short_spoken_replies():
    chat = {"systemPrompt": "Be kind.", "messages": [{"role": "user", "content": "Hi", "spoken": True}]}
    history = build_history(chat)
    assert history[0]["role"] == "system" and history[0]["content"].startswith("Be kind.\n\n")
    assert chats.SPOKEN_GUIDE in history[0]["content"]
    typed = build_history({"systemPrompt": "", "messages": [{"role": "user", "content": "Hi"}]})
    assert typed == [{"role": "user", "content": "Hi"}]
    assert chats._clean_message({"role": "user", "content": "x", "spoken": True})["spoken"] is True
    assert "spoken" not in chats._clean_message({"role": "user", "content": "x", "spoken": "yes"})
