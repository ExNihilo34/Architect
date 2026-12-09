"""The memory keeper (architect.memkeeper): the real memory and chat stores; the model is a function."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from architect import memkeeper as mk
from architect.chats import ChatStore
from architect.memory import APP, MemoryStore

PID = "a" * 16


class Keeper:
    def __init__(self, tmp_path: Path, answer: Any = "NONE") -> None:
        self.chats = ChatStore(tmp_path / "chats")
        self.memory = MemoryStore(tmp_path / "memory")
        self.answer = answer
        self.asked: list[dict] = []
        self.model = "qwen-test"
        self.enabled = True
        self.free = True
        self.changed: list[str] = []
        self.gate: asyncio.Event | None = None
        self.path = tmp_path / "memory" / "keeper.json"
        self.keeper = self.new()

    def new(self) -> mk.MemoryKeeper:
        self.keeper = mk.MemoryKeeper(
            self.memory, self.chats, self.path, complete=self.complete, model=lambda: self.model,
            enabled=lambda: self.enabled, free=lambda: self.free,
            project_name=lambda pid: "House" if pid == PID else None, changed=self.changed.append, delay=0.02)
        return self.keeper

    async def complete(self, model: str, messages: list[dict], extra: dict) -> str:
        self.asked.append({"model": model, "system": messages[0]["content"], "user": messages[1]["content"],
                           "extra": dict(extra)})
        if self.gate is not None:
            await self.gate.wait()
        answer = self.answer(messages) if callable(self.answer) else self.answer
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def chat(self, texts: list[Any], **kw: Any) -> str:
        chat = self.chats.create("Talk", **kw)
        self.say(chat["id"], texts)
        return chat["id"]

    def say(self, chat_id: str, texts: list[Any]) -> None:
        chat = self.chats.get(chat_id)
        for n, item in enumerate(texts):
            text, via = item if isinstance(item, tuple) else (item, "pc")
            base = len(chat["messages"])
            chat["messages"].append({"id": f"{base + 1:012x}", "role": "user", "content": text,
                                     "createdAt": "2026-12-06T10:00:00Z", "via": via})
            chat["messages"].append({"id": f"{base + 2:012x}", "role": "assistant", "content": f"Reply {n}",
                                     "createdAt": "2026-12-06T10:00:01Z"})
        self.chats.save(chat)

    async def run(self, chat_id: str, error: str = "") -> None:
        """A reply ended in this chat; wait until the keeper has nothing left to do."""
        self.keeper.reply_done(chat_id, {}, error)
        await self.idle()

    async def idle(self, timeout: float = 5.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while self.keeper._pending or self.keeper._pass is not None:
            assert asyncio.get_running_loop().time() < deadline, "the keeper did not finish"
            await asyncio.sleep(0.01)


@pytest.fixture
async def make(tmp_path: Path):
    made: list[Keeper] = []

    def build(answer: Any = "NONE") -> Keeper:
        k = Keeper(tmp_path, answer)
        k.keeper.start()
        made.append(k)
        return k

    yield build
    for k in made:
        await k.keeper.close()


async def test_it_learns_from_what_the_person_wrote(make: Any) -> None:
    k = make("REMEMBER About you: Is called Alex and lives in Lisbon.\n"
             "REMEMBER How to answer: Prefers short answers in plain words.\nNONE")
    chat = k.chat(["Hi, I'm Alex from Lisbon. Keep answers short and plain, please."])
    await k.run(chat)
    notes = {n["name"]: k.memory.read(APP, n["id"])["text"] for n in k.memory.notes(APP)}
    assert notes == {"About you": "- Is called Alex and lives in Lisbon.",
                     "How to answer": "- Prefers short answers in plain words."}
    asked = k.asked[0]
    assert asked["model"] == "qwen-test" and asked["extra"] == {"max_tokens": mk.ANSWER_TOKENS, "temperature": 0.2}
    assert "What is remembered now:\n(nothing yet)" in asked["user"]
    assert "1. Hi, I'm Alex from Lisbon." in asked["user"] and "Reply 0" not in asked["user"]  # never a reply
    assert "PROJECT" not in asked["system"] and "passwords" in asked["system"]
    recent = k.keeper.recent(APP)
    assert [(c["action"], c["subject"], c["fact"]) for c in recent] == [
        ("remember", "How to answer", "Prefers short answers in plain words."),
        ("remember", "About you", "Is called Alex and lives in Lisbon.")]
    assert recent[0]["chatId"] == chat and recent[0]["chatTitle"] == "Talk" and recent[0]["scope"] == APP
    assert APP in k.changed and k.keeper.learning is False

    # The next pass reads only what is new, is shown what is remembered, and changes its mind.
    k.answer = "FORGET About you: lives Lisbon\nREMEMBER About you: Lives in Porto now."
    k.say(chat, ["I moved to Porto last week, by the way."])
    await k.run(chat)
    asked = k.asked[1]
    assert "Is called Alex and lives in Lisbon." in asked["user"] and "Hi, I'm Alex" not in asked["user"].split("newest")[1]
    assert "1. I moved to Porto last week" in asked["user"]
    about = next(n for n in k.memory.notes(APP) if n["name"] == "About you")
    assert k.memory.read(APP, about["id"])["text"] == "- Lives in Porto now."
    assert [c["action"] for c in k.keeper.recent(APP)[:2]] == ["remember", "forget"]

    # Nothing new: the model is not asked again. The record survives a restart.
    await k.run(chat)
    assert len(k.asked) == 2
    await k.keeper.close()
    again = k.new()
    assert again.recent(APP)[0]["fact"] == "Lives in Porto now." and json.loads(k.path.read_text())["seen"][chat]
    again.start()
    await k.run(chat)
    assert len(k.asked) == 2


async def test_it_learns_from_a_thumbs_down(make: Any) -> None:
    """Architect 2.2: a rating of a reply is the person's own word on how to answer."""
    k = make("REMEMBER How to answer: Wants shorter answers.")
    chat = k.chat(["ok"])  # (too short to read by itself)
    await k.run(chat)
    assert k.asked == []
    k.keeper.feedback(chat, "a thumbs down (Too long): “shorter please”")
    await k.idle()
    asked = k.asked[0]
    assert "Feedback the user just gave on the assistant's replies:\n1. They gave a thumbs down (Too long): " \
           "“shorter please”." in asked["user"]
    assert "Reply 0" not in asked["user"] and "lasting preference" in asked["system"]
    note = next(n for n in k.memory.notes(APP) if n["name"] == "How to answer")
    assert k.memory.read(APP, note["id"])["text"] == "- Wants shorter answers."
    assert not k.keeper._feedback
    # Switched off: nothing is kept for later.
    k.enabled = False
    k.keeper.feedback(chat, "a thumbs down (Not true)")
    assert not k.keeper._feedback and len(k.asked) == 1


async def test_a_project_chat_feeds_the_projects_memory(make: Any) -> None:
    k = make("PROJECT Decisions: The kitchen gets oak worktops.\nREMEMBER Home: Is renovating a house.")
    chat = k.chat(["We decided on oak worktops for the kitchen."], project_id=PID)
    await k.run(chat)
    assert "PROJECT <subject>" in k.asked[0]["system"] and "“House”" in k.asked[0]["system"]
    assert "What is remembered about the project “House”:\n(nothing yet)" in k.asked[0]["user"]
    assert [n["name"] for n in k.memory.notes(PID)] == ["Decisions"]
    assert [n["name"] for n in k.memory.notes(APP)] == ["Home"]
    assert k.keeper.recent(PID)[0]["fact"] == "The kitchen gets oak worktops." and set(k.changed) >= {APP, PID}
    k.keeper.forget_scope(PID)
    assert k.keeper.recent(PID) == [] and k.keeper.recent(APP)
    # In a chat outside a project a PROJECT line is ignored.
    k.answer = "PROJECT Decisions: Something."
    plain = k.chat(["The bathroom gets blue tiles, we decided."])
    await k.run(plain)
    assert [n["name"] for n in k.memory.notes(PID)] == ["Decisions"] and len(k.memory.notes(APP)) == 1


async def test_what_is_never_read_or_kept(make: Any) -> None:
    k = make("REMEMBER Bank: The card PIN is 4321.\nREMEMBER Bank: Account 1234 5678 9012 3456.\n"
             "REMEMBER Work: Is a nurse.\nremember: likes tea a lot\n- REMEMBER Pets: Has a dog called Rex.\n"
             "Some chatter.\nREMEMBER X: ok\nNONE")
    chat = k.chat([("Report from the thread “X”: it has finished.", "architect:report"),
                   ("Go on with the next step.", "architect:go-on"), "I'm a nurse and I have a dog called Rex."])
    await k.run(chat)
    assert "Report from the thread" not in k.asked[0]["user"] and "Go on" not in k.asked[0]["user"]
    texts = " ".join(k.memory.read(APP, n["id"])["text"] for n in k.memory.notes(APP))
    assert "nurse" in texts and "Rex" in texts and "likes tea a lot" in texts
    assert "4321" not in texts and "1234" not in texts and "ok" not in texts.split()

    # Too little to be worth a question; a reply that failed; learning switched off.
    for texts_in, error, enabled in ((["ok"], "", True), (["A long enough message here."], "Stopped", True),
                                     (["A long enough message here."], "", False)):
        k.enabled = enabled
        before = len(k.asked)
        await k.run(k.chat(texts_in), error)
        assert len(k.asked) == before
    k.enabled = True
    # A chat that is gone, and an answer that is no answer.
    await k.run("f" * 16)
    k.answer = "I think nothing here is worth keeping."
    await k.run(k.chat(["Just a question about the weather today."]))
    assert all(c["action"] == "remember" for c in k.keeper.recent(APP)) and len(k.keeper.recent(APP)) == 3
    # The model failing never gets in anybody's way.
    k.answer = RuntimeError("llama.cpp went away")
    await k.run(k.chat(["Another message that is long enough."]))
    assert k.keeper.learning is False and not k.keeper._pending


async def test_it_waits_for_quiet_and_yields_to_a_reply(make: Any) -> None:
    k = make("REMEMBER Work: Is a nurse.")
    chat = k.chat(["I work as a nurse, mostly night shifts."])
    for busy in ("free", "model"):
        setattr(k, busy, False if busy == "free" else "")
        k.keeper.reply_done(chat, {}, "")
        await asyncio.sleep(0.15)
        assert k.asked == [] and chat in k.keeper._pending  # it never wakes or loads a model
        setattr(k, busy, True if busy == "free" else "qwen-test")
    # A reply starts while the model is being asked: the pass stops at once and is done again later.
    k.gate = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + 5
    while not k.asked:
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)
    assert k.keeper.learning is True
    k.keeper.reply_started("b" * 16)
    await asyncio.sleep(0.01)
    assert k.keeper.learning is False and chat in k.keeper._pending and k.memory.notes(APP) == []
    k.gate.set()
    await k.idle()
    assert len(k.asked) == 2 and [n["name"] for n in k.memory.notes(APP)] == ["Work"]
    k.keeper.chat_deleted(chat)
    assert chat not in k.keeper._state["seen"]


TIDY = (
    "- Works as a nurse on a hospital ward, mostly in the surgical wing.\n"
    "- Works in shifts that change every two weeks.\n"
    "- Likes the night shift best."
)


async def test_a_long_note_is_tidied(make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("architect.memory.TIDY_CHARS", 300)
    k = make()
    for n in range(12):
        k.memory.remember(APP, "Work", f"Fact number {n} about the hospital ward and its shifts.")

    def answer(messages: list[dict]) -> str:
        if messages[0]["content"] == mk.TIDY_PROMPT:
            assert messages[1]["content"].startswith("Work\n\n- Fact number 0")
            return TIDY + "\n- The card PIN is 4321."
        return "REMEMBER Work: Likes the night shift."

    k.answer = answer
    await k.run(k.chat(["I like the night shift best, honestly."]))
    work = next(n for n in k.memory.notes(APP) if n["name"] == "Work")
    assert k.memory.read(APP, work["id"])["text"] == TIDY
    assert k.keeper.recent(APP)[0]["action"] == "tidy" and k.asked[-1]["extra"]["max_tokens"] == mk.TIDY_TOKENS
    # An answer that throws nearly everything away, or is no shorter, leaves the note alone.
    for n in range(12):
        k.memory.remember(APP, "Home", f"Fact number {n} about the house and its many rooms.")
    before = k.memory.read(APP, "home")["text"]
    k.answer = lambda m: "- x" if m[0]["content"] == mk.TIDY_PROMPT else "REMEMBER Home: Has a garden."
    await k.run(k.chat(["We have a garden behind the house."]))
    assert k.memory.read(APP, "home")["text"] == before + "\n- Has a garden."


def test_parse_answer_and_new_messages() -> None:
    parse = mk.parse_answer
    assert parse("REMEMBER About you: Is Alex.", project=False) == [("remember", "About you", "Is Alex.")]
    assert parse("forget work: night shifts", project=False) == [("forget", "work", "night shifts")]
    assert parse("REMEMBER Is a nurse", project=False) == [("remember", "", "Is a nurse")]
    assert parse("* REMEMBER “Work”: <Is a nurse.>", project=False) == [("remember", "Work", "Is a nurse.")]
    assert parse("PROJECT A: Fact one.", project=True) == [("project", "A", "Fact one.")]
    assert parse("NONE", project=True) == [] and parse(None, project=True) == [] and parse("REMEMBER A: none", project=1) == []
    assert len(parse("\n".join(f"REMEMBER A: Fact {n}." for n in range(20)), project=False)) == mk.MAX_CHANGES
    assert parse("FORGET Bank: password", project=False) == [("forget", "Bank", "password")]  # forgetting is fine

    msgs = [{"id": str(n), "role": "user" if n % 2 == 0 else "assistant", "content": f"m{n}"} for n in range(20)]
    assert mk.new_messages(msgs, "17") == (["m18"], "19")
    assert mk.new_messages(msgs, "") == ([f"m{n}" for n in range(8, 20, 2)], "19")
    assert mk.new_messages(msgs, "gone")[0] == [f"m{n}" for n in range(8, 20, 2)]
    assert mk.new_messages([], "") == ([], "") and mk.new_messages(msgs, "19") == ([], "19")
    long = [{"id": "1", "role": "user", "content": "x" * 5000}]
    assert len(mk.new_messages(long, "")[0][0]) == mk.MAX_MESSAGE_CHARS
