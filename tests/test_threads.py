"""Project threads (architect.threads): the real chat store, chat engine, tool loop and runner; only
the model is a stand-in that answers by simple rules. No test needs a model or the network."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any
from collections.abc import Callable

import pytest

from architect import threads as th
from architect.chats import INTERRUPTED, STOPPED, ChatManager, ChatStore
from architect.schema import MAX_THREADS_OPEN, Busy, NotFound, UserError
from architect.tools import RunPlan
from architect.tools import loop as loop_mod
from tests.fakes_tools import call, said

MODEL = ("qwen-test", "Qwen Test")
PID = "a" * 16
OTHER = "b" * 16


class Brain:
    """The model: ``think(view)`` returns a result (``said``), an exception to raise, or a
    coroutine for one. ``view`` says where the request comes from and what it ends with."""

    def __init__(self, think: Callable[[dict], Any]) -> None:
        self.think = think
        self.requests: list[dict] = []
        self.active = 0
        self.most = 0
        self.delay = 0.0

    async def __call__(self, model_id: str, messages: list[dict], on_delta: Any, extra: dict | None = None) -> dict:
        self.active += 1
        self.most = max(self.most, self.active)
        try:
            system = messages[0]["content"] if messages and messages[0]["role"] == "system" else ""
            last = messages[-1]
            view = {
                "system": system, "last": last, "role": last["role"], "text": last.get("content") or "",
                "tools": [t["function"]["name"] for t in (extra or {}).get("tools", [])],
                "coordinator": "project chat of the project" in system,
                "thread": "is a thread of the project" in system,
                "users": [m["content"] for m in messages if m["role"] == "user"],
                "results": [m["content"] for m in messages if m["role"] == "tool"],
                "choice": (extra or {}).get("tool_choice"),
            }
            self.requests.append(copy.deepcopy(view))
            if self.delay:
                await asyncio.sleep(self.delay)
            result = self.think(view)
            if asyncio.iscoroutine(result):
                result = await result
            if isinstance(result, BaseException):
                raise result
            if result.get("content"):
                on_delta(result["content"], "")
            return result
        finally:
            self.active -= 1


class Provider:
    """What the toolkit does for a project's own chats: the role text and the role's tools."""

    def __init__(self) -> None:
        self.runner: Any = None
        self.can_call = True

    async def plan(self, chat: Any, *, from_pc: bool, model_id: str, force: str = "") -> RunPlan:
        role, tools = self.runner.plan_part(chat, can_call=self.can_call) if chat.get("kind") else ("", [])
        return RunPlan(tools=list(tools), house_text=role, n_ctx=32_768, budget_ctx=32_768, reserve=4_096,
                       tool_tokens=8_000 if tools else 0, per_tool=dict(loop_mod.PER_TOOL))


class World:
    def __init__(self, tmp_path: Path, think: Callable[[dict], Any], *, resume_after: float = 0.05) -> None:
        self.store = ChatStore(tmp_path / "chats")
        self.brain = Brain(think)
        self.provider = Provider()
        self.remembered: list[tuple[str, str, str]] = []
        self.projects = {PID: "House", OTHER: "Garden"}
        self.changes = 0
        self.resume_after = resume_after
        self.manager = ChatManager(
            self.store, self.brain, lambda: MODEL, self._loaded, tools=self.provider,
            on_start=lambda cid: self.runner.reply_started(cid),
            on_done=lambda cid, msg, error: self.runner.reply_done(cid, msg, error))
        self.runner = self.new_runner()

    @staticmethod
    async def _loaded() -> None:
        return None

    def new_runner(self) -> th.ThreadRunner:
        runner = th.ThreadRunner(
            self.store,
            send=lambda cid, text, via: self.manager.send(cid, text, from_pc=via == "pc", via=via),
            regenerate=lambda cid: self.manager.regenerate(cid), stop=self.manager.stop,
            generating=self.manager.generating, busy=self.manager.busy,
            project_name=lambda pid: self.projects.get(pid),
            remember=lambda pid, subject, note: self.remembered.append((pid, subject, note)),
            made=lambda cid: [{"title": "Kitchen plan", "kind": "markdown"}] if cid in self.made else [],
            changed=self._changed, resume_after=self.resume_after)
        self.made: set[str] = set()
        self.runner = self.provider.runner = runner
        return runner

    def _changed(self) -> None:
        self.changes += 1

    async def person(self, chat_id: str, text: str) -> None:
        """The person sends a message, as the app does it."""
        await self.runner.person_writes(chat_id)
        try:
            await self.manager.send(chat_id, text, from_pc=True, via="pc")
        except BaseException:
            await self.runner.person_gave_up(chat_id)
            raise

    def thread(self, chat_id: str) -> dict:
        return self.store.get(chat_id)["thread"]

    def state(self, chat_id: str) -> str:
        return self.thread(chat_id)["state"]

    async def until(self, check: Callable[[], Any], timeout: float = 10.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not check():
            assert asyncio.get_running_loop().time() < deadline, "timed out waiting"
            await asyncio.sleep(0.01)

    async def settle(self) -> None:
        """Wait until nothing is being written and the runner has nothing left to do."""
        def quiet() -> bool:
            return not self.manager.busy() and self.runner.idle() and self.runner._pick() is None

        await self.until(quiet)
        await asyncio.sleep(0.03)
        if not quiet():
            await self.settle()

    async def close(self) -> None:
        await self.runner.close()
        await self.manager.shutdown()


@pytest.fixture
async def world(tmp_path: Path):
    made: list[World] = []

    def make(think: Callable[[dict], Any], **kw: Any) -> World:
        w = World(tmp_path, think, **kw)
        made.append(w)
        w.runner.start()
        return w

    yield make
    for w in made:
        await w.close()


def worker(view: dict) -> dict:
    """A thread's model that works properly: plan, make something, tick off, finish."""
    if view["choice"] == "none" or "marked as finished" in view["text"]:
        return said("All done: the plan is written.")
    if view["role"] == "user" and view["text"] == th.GO_ON:
        return said(calls=[call("finish", {"summary": "Wrote the plan with three steps."})])
    if view["role"] == "user":
        return said(calls=[call("update_checklist", {"steps": "Measure\nDraw\nWrite it up", "done": 0})])
    if view["role"] == "tool" and "0 of 3" in view["text"]:
        return said(calls=[call("remember", {"subject": "Decisions", "note": "The worktop is oak."})])
    if view["role"] == "tool" and "Saved in the project's memory" in view["text"]:
        return said(calls=[call("update_checklist", {"steps": "Measure\nDraw\nWrite it up", "done": 2})])
    return said("Artifact: Kitchen plan\n```markdown\n# Plan\n```\n\nThe plan is drafted.")


def coordinator(view: dict, titles: tuple[str, ...] = ("Kitchen plan", "Bathroom plan")) -> dict:
    """A project chat's model: one thread per title, then a sentence; reports get a sentence."""
    if view["text"].startswith("Report from the thread"):
        return said("The thread is done and its plan is ready.")
    started = sum(1 for r in view["results"] if "is started" in r)
    if view["role"] in ("user", "tool") and started < len(titles) and "start_thread" in view["tools"] \
            and view["choice"] != "none":
        return said(calls=[call("start_thread", {"title": titles[started], "task": f"Write the {titles[started]}."})])
    return said("I started the threads.")


def both(view: dict) -> dict:
    return coordinator(view) if view["coordinator"] else worker(view)


# ---------------------------------------------------------------------------
# The whole way: the project chat starts threads, they work, their reports come back
# ---------------------------------------------------------------------------


async def test_the_project_chat_starts_threads_that_work_and_report(world: Any) -> None:
    w = world(both)
    chat = await w.runner.project_chat(PID)
    assert chat["kind"] == "project-chat" and chat["projectId"] == PID and chat["title"] == th.PROJECT_CHAT_TITLE
    assert (await w.runner.project_chat(PID))["id"] == chat["id"]  # one per project
    with pytest.raises(NotFound):
        await w.runner.project_chat("c" * 16)

    await w.person(chat["id"], "Plan the kitchen and the bathroom.")
    await w.settle()

    threads = w.runner.project_threads(PID)
    assert sorted(t["title"] for t in threads) == ["Bathroom plan", "Kitchen plan"]
    for t in threads:
        info = w.thread(t["id"])
        assert info["state"] == "review" and info["reported"] is True and info["startedBy"] == "project-chat"
        assert info["parentId"] == chat["id"] and info["result"] == "Wrote the plan with three steps."
        assert [s["state"] for s in info["checklist"]] == ["done", "done", "done"]
        assert info["startedAt"] and info["finishedAt"] and "note" not in info
        messages = w.store.get(t["id"])["messages"]
        assert [m.get("via") for m in messages if m["role"] == "user"] == [th.VIA_TASK, th.VIA_GO_ON]
        assert messages[0]["content"] == f"Write the {t['title']}."
        tools = [s["tool"] for m in messages for s in m.get("steps") or ()]
        assert tools == ["update_checklist", "remember", "update_checklist", "finish"]
        assert messages[-1]["content"] == "All done: the plan is written." and "error" not in messages[-1]
    assert w.brain.most == 1  # one model: never two replies at the same time

    # The project chat: the person, the answer, then one report and one answer per thread.
    messages = w.store.get(chat["id"])["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant"] * 3
    assert [m.get("via") for m in messages[::2]] == ["pc", th.VIA_REPORT, th.VIA_REPORT]
    assert messages[2]["content"].startswith("Report from the thread “Kitchen plan”: it has finished.")
    assert "Wrote the plan with three steps." in messages[2]["content"]
    assert messages[4]["content"].startswith("Report from the thread “Bathroom plan”")
    assert [s["tool"] for s in messages[1]["steps"]] == ["start_thread", "start_thread"]
    assert [s["kind"] for s in messages[1]["steps"]] == ["thread", "thread"]

    # What every later thread and chat of the project reads, whichever model is loaded then.
    assert (PID, "Decisions", "The worktop is oak.") in w.remembered
    assert (PID, th.MEMORY_RESULTS, "Kitchen plan: Wrote the plan with three steps.") in w.remembered
    assert w.runner.counts(PID) == (0, 2) and w.runner.counts(OTHER) == (0, 0)
    status = w.runner.status()
    assert (status["working"], status["queued"], status["waiting"], status["review"]) == ("", 0, 0, 2)
    assert status["version"] == w.runner.version > 1 and w.changes > 5

    # The model of the project chat is told what its threads are doing.
    # (The request that answers this question is looked at, not "the last one": this stand-in
    # model starts threads again when asked anything, and those may be at work by now.)
    await w.person(chat["id"], "How is it going?")
    await w.settle()
    asked = next(r for r in w.brain.requests if r["coordinator"] and r["role"] == "user" and "How is it going?" in r["text"])
    system = asked["system"]
    assert th.THREADS_NOW in system and "1. “Kitchen plan”: finished" in system and "2. “Bathroom plan”: finished" in system
    assert asked["tools"] == list(th.COORDINATOR_TOOLS)


async def test_a_thread_started_by_hand_and_its_role(world: Any) -> None:
    w = world(worker)
    chat = await w.runner.start_thread(PID, "  Kitchen   plan ", "Write the kitchen plan.", by="pc")
    assert chat["kind"] == "thread" and chat["title"] == "Kitchen plan" and chat["thread"]["state"] == "queued"
    assert chat["thread"]["task"] == "Write the kitchen plan." and "parentId" not in chat["thread"]
    w.made.add(chat["id"])
    await w.settle()
    first = w.brain.requests[0]
    assert first["thread"] and "House" in first["system"] and first["tools"] == list(th.THREAD_TOOLS)
    assert first["text"] == "Write the kitchen plan."
    assert w.state(chat["id"]) == "review"
    # The report goes to the project's chat, which is made for it.
    project_chat = w.store.get(w.runner.project_chat_id(PID))
    report = project_chat["messages"][0]["content"]
    assert "It made: “Kitchen plan” (document)." in report and project_chat["messages"][1]["role"] == "assistant"
    # A thread without a title is named after its task; one without a task is refused.
    named = await w.runner.start_thread(PID, "", "Compare three kinds of insulation for the attic and say which is best")
    assert named["title"] == "Compare three kinds of insulation for the attic and say whic"
    for task in ("", "   "):
        with pytest.raises(UserError) as bad:
            await w.runner.start_thread(PID, "X", task)
        assert bad.value.status == 400
    with pytest.raises(NotFound):
        await w.runner.start_thread("c" * 16, "X", "Do it.")
    await w.settle()


# ---------------------------------------------------------------------------
# Questions, answers and the person's own turns
# ---------------------------------------------------------------------------


def asker(view: dict) -> dict:
    if view["choice"] == "none":
        return said("Closing words.")
    if view["role"] == "tool":
        return said("Closing words.")
    if any("Oak" in u for u in view["users"]):
        return said(calls=[call("finish", {"summary": "Chose oak."})])
    return said(calls=[call("ask_user", {"question": "Which wood for the worktop?", "options": "Oak | Beech|Oak"})])


async def test_a_thread_asks_and_goes_on_after_the_answer(world: Any) -> None:
    w = world(lambda v: coordinator(v, ()) if v["coordinator"] else asker(v))
    chat = await w.runner.start_thread(PID, "Worktop", "Pick the wood.")
    await w.settle()
    info = w.thread(chat["id"])
    assert info["state"] == "waiting" and info["question"] == "Which wood for the worktop?"
    assert info["options"] == ["Oak", "Beech"]
    assert w.runner.status()["waiting"] == 1 and not w.runner.project_chat_id(PID)  # no report for a question
    summary = next(t for t in w.runner.project_threads(PID) if t["id"] == chat["id"])
    assert summary["thread"]["question"] and "task" not in summary["thread"]

    for action, answer, status in (("answer", "  ", 400), ("nonsense", "", 400)):
        with pytest.raises(UserError) as bad:
            await w.runner.action(chat["id"], action, answer=answer)
        assert bad.value.status == status
    out = await w.runner.action(chat["id"], "answer", answer="Oak", by="pc")
    assert out["thread"]["state"] == "working" and "question" not in out["thread"] and out["generating"] is True
    await w.settle()
    info = w.thread(chat["id"])
    assert info["state"] == "review" and info["result"] == "Chose oak." and info["reported"] is True
    answers = [m for m in w.store.get(chat["id"])["messages"] if m["role"] == "user"]
    assert [m.get("via") for m in answers] == [th.VIA_TASK, "pc"] and answers[1]["content"] == "Oak"
    with pytest.raises(UserError) as late:
        await w.runner.action(chat["id"], "answer", answer="Beech")
    assert late.value.message == th.MSG_NO_QUESTION and late.value.status == 409


async def test_typing_the_answer_in_the_thread_works_like_the_button(world: Any) -> None:
    w = world(lambda v: coordinator(v, ()) if v["coordinator"] else asker(v))
    chat = await w.runner.start_thread(PID, "Worktop", "Pick the wood.")
    await w.settle()
    assert w.state(chat["id"]) == "waiting"
    await w.person(chat["id"], "Oak, please.")
    await w.settle()
    assert w.state(chat["id"]) == "review" and w.thread(chat["id"])["result"] == "Chose oak."


async def test_a_message_in_a_finished_thread_is_the_persons_own_turn(world: Any) -> None:
    w = world(lambda v: coordinator(v, ()) if v["coordinator"] else worker(v))
    chat = await w.runner.start_thread(PID, "Kitchen plan", "Write the kitchen plan.")
    await w.settle()
    assert w.state(chat["id"]) == "review"
    reports = len(w.store.get(w.runner.project_chat_id(PID))["messages"])
    w.brain.think = lambda v: said("Line three sets the budget.")
    await w.person(chat["id"], "What does line three mean?")
    await w.until(lambda: w.manager.generating(chat["id"]))
    assert w.state(chat["id"]) == "working"  # (while it answers, it has the thread's tools)
    await w.settle()
    info = w.thread(chat["id"])
    assert info["state"] == "review" and info["reported"] is True and "turns" in info
    assert w.brain.requests[-1]["tools"] == list(th.THREAD_TOOLS)
    assert w.store.get(chat["id"])["messages"][-1]["content"] == "Line three sets the budget."
    assert len(w.store.get(w.runner.project_chat_id(PID))["messages"]) == reports  # no second report
    # A message that could not be sent leaves the thread as it was.
    await w.runner.person_writes(chat["id"])
    assert w.state(chat["id"]) == "working"
    await w.runner.person_gave_up(chat["id"])
    assert w.state(chat["id"]) == "review"
    await w.settle()
    assert len(w.store.get(chat["id"])["messages"]) == 6


# ---------------------------------------------------------------------------
# Models that do not play along
# ---------------------------------------------------------------------------


async def test_a_model_without_tools_writes_one_reply(world: Any) -> None:
    w = world(lambda v: said("Here is the plan.\n\nArtifact: Plan\n```markdown\n# Plan\n```\n\nI wrote a short plan."))
    w.provider.can_call = False
    chat = await w.runner.start_thread(PID, "Plan", "Write a plan.")
    await w.settle()
    info = w.thread(chat["id"])
    assert info["state"] == "review" and info["result"] == "Here is the plan. I wrote a short plan."
    assert "note" not in info and info["turns"] == 1
    first = w.brain.requests[0]
    assert first["tools"] == [] and "Do the whole task in this one reply" in first["system"]
    # Its project chat cannot start threads, and is told so in other words.
    assert "start_thread" not in w.brain.requests[-1]["system"] and w.brain.requests[-1]["coordinator"]
    assert len(w.store.get(chat["id"])["messages"]) == 2


async def test_a_thread_that_never_says_it_is_finished_ends_anyway(world: Any) -> None:
    w = world(lambda v: coordinator(v, ()) if v["coordinator"] else said("I am thinking about it."))
    chat = await w.runner.start_thread(PID, "Loop", "Do something.")
    await w.settle()
    info = w.thread(chat["id"])
    assert info["state"] == "review" and info["note"] == th.NOTE_NO_FINISH and info["turns"] == 2
    users = [m["content"] for m in w.store.get(chat["id"])["messages"] if m["role"] == "user"]
    assert users == ["Do something.", th.GO_ON_OR_FINISH]
    assert info["result"] == "I am thinking about it."


async def test_the_round_limit(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(th, "MAX_TURNS", 3)

    def busy(view: dict) -> dict:
        if view["coordinator"]:
            return coordinator(view, ())
        if view["role"] == "tool":
            return said("One more step done.")
        return said(calls=[call("update_checklist", {"steps": "a\nb\nc", "done": len(view["users"]) - 1})])

    w = world(busy)
    chat = await w.runner.start_thread(PID, "Long", "Do a lot.")
    await w.settle()
    info = w.thread(chat["id"])
    assert info["state"] == "review" and info["turns"] == 3 and info["note"] == th.NOTE_TURN_LIMIT.format(n=3)
    assert "It stopped after 3 rounds" in w.store.get(w.runner.project_chat_id(PID))["messages"][0]["content"]


async def test_a_reply_that_fails_ends_the_thread_and_is_reported(world: Any) -> None:
    w = world(lambda v: coordinator(v, ()) if v["coordinator"] else UserError("The model stopped unexpectedly."))
    chat = await w.runner.start_thread(PID, "Broken", "Do it.")
    await w.settle()
    info = w.thread(chat["id"])
    assert info["state"] == "failed" and info["note"] == "The model stopped unexpectedly." and info["reported"]
    report = w.store.get(w.runner.project_chat_id(PID))["messages"][0]["content"]
    assert report.startswith("Report from the thread “Broken”: it could not finish.")
    assert "The model stopped unexpectedly." in report
    assert w.runner.counts(PID) == (0, 1)


# ---------------------------------------------------------------------------
# The person comes first; stop, resume, done
# ---------------------------------------------------------------------------


async def test_the_persons_reply_interrupts_a_thread_which_is_written_again(world: Any) -> None:
    gate = asyncio.Event()
    waits = 0

    async def slow(view: dict) -> dict:
        nonlocal waits
        if view["coordinator"]:
            return coordinator(view, ())
        if not view["thread"]:
            return said("Two.")
        if not gate.is_set():
            waits += 1
            await gate.wait()
        return worker(view)

    w = world(slow, resume_after=0.05)
    other = w.store.create("Sums")
    chat = await w.runner.start_thread(PID, "Kitchen plan", "Write the kitchen plan.")
    await w.until(lambda: waits == 1)
    assert w.state(chat["id"]) == "working" and w.runner.status()["working"] == chat["id"]

    await w.person(other["id"], "What is one and one?")
    await w.until(lambda: not w.manager.generating(other["id"]) and len(w.store.get(other["id"])["messages"]) == 2)
    assert w.store.get(other["id"])["messages"][1]["content"] == "Two."
    gate.set()
    await w.settle()
    assert w.state(chat["id"]) == "review"
    messages = w.store.get(chat["id"])["messages"]
    assert not any(m.get("error") for m in messages)  # the interrupted reply is gone, not left "Stopped"
    assert [m.get("via") for m in messages if m["role"] == "user"] == [th.VIA_TASK, th.VIA_GO_ON]
    assert not w.runner._redo


async def test_stop_resume_and_done(world: Any) -> None:
    gate = asyncio.Event()

    async def held(view: dict) -> dict:
        if view["coordinator"]:
            return coordinator(view, ())
        await gate.wait()
        return worker(view)

    w = world(held)
    first = await w.runner.start_thread(PID, "One", "First task.")
    second = await w.runner.start_thread(PID, "Two", "Second task.")
    await w.until(lambda: w.manager.generating(first["id"]))
    assert (w.state(first["id"]), w.state(second["id"])) == ("working", "queued")
    for action in ("resume", "done"):
        with pytest.raises(UserError) as bad:
            await w.runner.action(first["id"], action)
        assert bad.value.status == 409

    out = await w.runner.action(second["id"], "stop")  # one that waits for its turn
    assert out["thread"]["state"] == "stopped"
    out = await w.runner.action(first["id"], "stop")  # the one at work: its reply ends
    assert out["thread"]["state"] == "stopped" and not w.manager.generating(first["id"])
    assert w.store.get(first["id"])["messages"][-1]["error"] == STOPPED
    await w.settle()
    assert not w.runner.project_chat_id(PID)  # a thread the person stopped sends no report

    gate.set()
    out = await w.runner.action(first["id"], "resume")
    assert out["thread"]["state"] in ("queued", "working")  # (its turn may have come at once)
    await w.settle()
    assert w.state(first["id"]) == "review" and w.state(second["id"]) == "stopped"
    assert not any(m.get("error") for m in w.store.get(first["id"])["messages"])
    out = await w.runner.action(first["id"], "done")
    assert out["thread"]["state"] == "done" and w.runner.counts(PID) == (0, 0)

    plain = w.store.create("An ordinary chat")
    with pytest.raises(UserError) as bad:
        await w.runner.action(plain["id"], "stop")
    assert bad.value.message == th.MSG_NOT_A_THREAD
    with pytest.raises(NotFound):
        await w.runner.action("d" * 16, "stop")


async def test_stop_pressed_just_as_a_thread_starts_wins(world: Any) -> None:
    """The runner has picked the thread and is about to write: Stop still stops it, nothing is written."""
    w = world(worker)
    # Stopped between "it is this thread's turn" and its first word.
    chat = await w.runner.start_thread(PID, "Plan the kitchen", "Write a plan.")
    real_change = w.runner.change
    hit = {"n": 0}

    async def change(chat_id: str, edit: Any) -> Any:
        out = await real_change(chat_id, edit)
        if chat_id == chat["id"] and out["thread"]["state"] == "working" and not hit["n"]:
            hit["n"] += 1
            await w.runner.action(chat_id, "stop")
        return out

    w.runner.change = change  # type: ignore[method-assign]
    await w.until(lambda: hit["n"] == 1)
    await w.settle()
    assert w.state(chat["id"]) == "stopped"
    assert w.store.get(chat["id"])["messages"] == [], "a stopped thread wrote anyway"
    # Stopped before its turn came at all: it is never begun.
    w.runner.change = real_change  # type: ignore[method-assign]
    second = await w.runner.start_thread(PID, "Plan the bath", "Write a plan.")
    await w.runner.action(second["id"], "stop")
    await w.settle()
    assert w.state(second["id"]) == "stopped" and w.store.get(second["id"])["messages"] == []
    # Run again, both work as usual.
    await w.runner.action(chat["id"], "resume")
    await w.settle()
    assert w.state(chat["id"]) == "review"


async def test_threads_work_in_the_order_they_were_started(world: Any) -> None:
    """Also when several are started within the same millisecond (as a project chat does)."""
    w = world(worker)
    await w.runner.close()  # nothing works yet: only the order is looked at
    started = [await w.runner.start_thread(PID, f"Thread {n}", "A task.") for n in range(1, 9)]
    stamps = [w.thread(c["id"])["createdAt"] for c in started]
    assert stamps == sorted(stamps) and len(set(stamps)) == len(stamps), stamps
    assert [s["id"] for s in w.runner._threads()] == [c["id"] for c in started]
    assert w.runner._pick() == ("turn", started[0]["id"])


async def test_stop_pressed_in_the_chat_stops_the_thread(world: Any) -> None:
    gate = asyncio.Event()

    async def held(view: dict) -> dict:
        await gate.wait()
        return said("Late.")

    w = world(held)
    chat = await w.runner.start_thread(PID, "One", "First task.")
    await w.until(lambda: w.manager.generating(chat["id"]))
    await w.manager.stop(chat["id"])  # the chat's own Stop button
    await w.settle()
    assert w.state(chat["id"]) == "stopped" and "note" not in w.thread(chat["id"])


async def test_limits_on_open_threads(world: Any) -> None:
    gate = asyncio.Event()

    async def held(view: dict) -> dict:
        await gate.wait()
        return said("x")

    w = world(held)
    made = [await w.runner.start_thread(PID, f"T{n}", "Task.") for n in range(MAX_THREADS_OPEN)]
    with pytest.raises(UserError) as full:
        await w.runner.start_thread(PID, "One too many", "Task.")
    assert full.value.status == 409 and str(MAX_THREADS_OPEN) in full.value.message
    assert (await w.runner.start_thread(OTHER, "Elsewhere", "Task."))["projectId"] == OTHER  # per project
    # The project chat may start only so many by itself between two messages of the person.
    for chat in made:
        await w.runner.action(chat["id"], "stop")
    w.runner._auto[PID] = th.MAX_AUTO_THREADS
    with pytest.raises(UserError):
        await w.runner.start_thread(PID, "More", "Task.", by=th.STARTED_BY_CHAT)
    chat = await w.runner.project_chat(PID)
    await w.runner.person_writes(chat["id"])
    assert (await w.runner.start_thread(PID, "More", "Task.", by=th.STARTED_BY_CHAT))["thread"]["startedBy"] == "project-chat"
    for t in w.runner.project_threads(PID) + w.runner.project_threads(OTHER):
        await w.runner.action(t["id"], "stop")
    gate.set()
    await w.settle()


async def test_threads_go_on_after_a_restart(world: Any, tmp_path: Path) -> None:
    w = world(lambda v: coordinator(v, ()) if v["coordinator"] else worker(v))
    await w.runner.close()  # Architect is "closed": nothing runs
    chat = await w.runner.start_thread(PID, "Kitchen plan", "Write the kitchen plan.")
    # As after a crash in the middle of its first reply: at work, the reply cut off.
    path = tmp_path / "chats" / f"{chat['id']}.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["thread"]["state"] = "working"
    record["messages"] = [
        {"id": "1" * 16, "role": "user", "content": "Write the kitchen plan.", "createdAt": "2026-12-06T10:00:00Z",
         "via": th.VIA_TASK},
        {"id": "2" * 16, "role": "assistant", "content": "I star", "createdAt": "2026-12-06T10:00:01Z",
         "error": INTERRUPTED}]
    path.write_text(json.dumps(record), encoding="utf-8")
    w2 = World(tmp_path, lambda v: coordinator(v, ()) if v["coordinator"] else worker(v))
    try:
        w2.runner.start()
        await w2.settle()
        assert w2.state(chat["id"]) == "review"
        messages = w2.store.get(chat["id"])["messages"]
        assert not any(m.get("error") for m in messages) and messages[0]["content"] == "Write the kitchen plan."
    finally:
        await w2.close()


# ---------------------------------------------------------------------------
# The project chat's other tools
# ---------------------------------------------------------------------------


async def test_the_project_chat_reads_and_writes_to_threads(world: Any) -> None:
    def brain(view: dict) -> dict:
        if not view["coordinator"]:
            if any("in metres" in u for u in view["users"]) and view["role"] == "user":
                return said(calls=[call("finish", {"summary": "Now in metres."})])
            return worker(view)
        if view["text"].startswith("Report from"):
            return said("Noted.")
        if view["role"] == "tool":
            return said("Done.")
        if "list" in view["text"]:
            return said(calls=[call("list_threads", {})])
        if "read" in view["text"]:
            return said(calls=[call("read_thread", {"thread": "kitchen"})])
        if "tell" in view["text"]:
            return said(calls=[call("message_thread", {"thread": "1", "message": "Give the sizes in metres."})])
        if "note" in view["text"]:
            return said(calls=[call("remember", {"subject": "Budget", "note": "At most 18,000."})])
        return said(calls=[call("read_thread", {"thread": "No such thread"})])

    w = world(brain)
    thread = await w.runner.start_thread(PID, "Kitchen plan", "Write the kitchen plan.")
    await w.settle()
    chat = await w.runner.project_chat(PID)

    async def ask(text: str) -> dict:
        await w.person(chat["id"], text)
        await w.settle()
        return w.store.get(chat["id"])["messages"][-1]

    reply = await ask("list them")
    assert reply["steps"][0]["title"] == "Looked at the threads" and reply["steps"][0]["result"] == "1 threads"
    assert "1. “Kitchen plan”: finished" in next(r["results"][0] for r in reversed(w.brain.requests) if r["results"])
    reply = await ask("read it")
    text = next(r["results"][0] for r in reversed(w.brain.requests) if r["results"])
    assert text.startswith("Thread “Kitchen plan”: finished.") and "[x] Measure" in text
    assert "Its summary: Wrote the plan with three steps." in text and "All done: the plan is written." in text
    reply = await ask("something else")
    assert reply["steps"][0]["status"] == "error"
    reply = await ask("note it")
    assert (PID, "Budget", "At most 18,000.") in w.remembered and reply["steps"][0]["kind"] == "memory"

    await ask("tell it")
    await w.settle()
    info = w.thread(thread["id"])
    assert info["state"] == "review" and info["result"] == "Now in metres." and info["reported"] is True
    notes = [m for m in w.store.get(thread["id"])["messages"] if m.get("via") == th.VIA_NOTE]
    assert [m["content"] for m in notes] == ["Give the sizes in metres."]
    reports = [m["content"] for m in w.store.get(chat["id"])["messages"] if m.get("via") == th.VIA_REPORT]
    assert len(reports) == 2 and "Now in metres." in reports[1]


# ---------------------------------------------------------------------------
# Small parts
# ---------------------------------------------------------------------------


def test_parse_steps() -> None:
    steps = th.parse_steps("1. Measure the room\n- [x] Draw it\n* Write it up\n\n", 1)
    assert steps == [{"text": "Measure the room", "state": "done"}, {"text": "Draw it", "state": "done"},
                     {"text": "Write it up", "state": "doing"}]
    assert [s["state"] for s in th.parse_steps("a; b; c", "2")] == ["done", "done", "doing"]
    assert [s["state"] for s in th.parse_steps(["a", "b"], None)] == ["doing", "todo"]
    assert [s["state"] for s in th.parse_steps("a\nb", 5)] == ["done", "done"]
    assert th.parse_steps("", 0) == [] and th.parse_steps(None, None) == [] and th.parse_steps("  \n- \n", 1) == []
    assert len(th.parse_steps("\n".join(f"step {n}" for n in range(40)), 0)) == 12
    assert th.parse_steps("[ ] one\n[] two\n[>] three", True) == [
        {"text": "one", "state": "doing"}, {"text": "two", "state": "todo"}, {"text": "three", "state": "todo"}]
    assert th.progress(steps) == (2, 3) and th.progress(None) == (0, 0)


def test_parse_options_and_summary() -> None:
    assert th.parse_options("Oak | Beech; Pine\n- Oak") == ["Oak", "Beech", "Pine"]
    assert th.parse_options(["a", "b", "c", "d", "e"]) == ["a", "b", "c", "d"] and th.parse_options(None) == []
    text = "First.\n\nArtifact: Plan\n```markdown\n# Plan\n\nBody\n```\n\nSecond.\n\nThird."
    assert th.summary_of(text) == "Second. Third." and th.summary_of("") == "" and th.summary_of(None) == ""
    assert len(th.summary_of("word " * 500)) <= 600


async def test_finding_a_thread_by_title_or_number(world: Any) -> None:
    gate = asyncio.Event()

    async def held(view: dict) -> dict:
        await gate.wait()
        return said("x")

    w = world(held)
    a = await w.runner.start_thread(PID, "Kitchen plan", "A")
    b = await w.runner.start_thread(PID, "Bathroom plan", "B")
    find = lambda wanted: (w.runner.find_thread(PID, wanted) or {}).get("id")  # noqa: E731
    assert find("1") == a["id"] and find("#2") == b["id"] and find("“bathroom  PLAN”") == b["id"]
    assert find("kitchen") == a["id"] and find("plan") is None and find("") is None and find("9") is None
    assert find(None) is None and w.runner.find_thread(OTHER, "1") is None
    lines = w.runner.thread_lines(PID)
    assert lines[1] == "2. “Bathroom plan”: waiting for its turn" and lines[0].startswith("1. “Kitchen plan”: ")
    for chat in (a, b):
        await w.runner.action(chat["id"], "stop")
    gate.set()
    await w.settle()


async def test_a_chat_that_leaves_its_project_is_an_ordinary_chat(world: Any) -> None:
    gate = asyncio.Event()

    async def held(view: dict) -> dict:
        await gate.wait()
        return said("x")

    w = world(held)
    chat = await w.runner.start_thread(PID, "Kitchen plan", "A")
    await w.runner.action(chat["id"], "stop")
    moved = w.store.update(chat["id"], project_id="")
    assert "kind" not in moved and "thread" not in moved and "projectId" not in moved
    assert "kind" not in next(s for s in w.store.list() if s["id"] == chat["id"])
    w.runner.touch()
    assert w.runner.project_threads(PID) == [] and w.runner.plan_part(moved, can_call=True) == ("", [])
    # A thread whose project is gone is left alone by the runner.
    gone = await w.runner.start_thread(OTHER, "Garden", "B")
    del w.projects[OTHER]
    w.runner.touch()
    assert w.runner._pick() is None and w.runner.plan_part(w.store.get(gone["id"]), can_call=True) == ("", [])
    gate.set()
    with pytest.raises(Busy):
        raise Busy("x")
