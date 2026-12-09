"""Project threads: work a project does by itself (Architect 2.1).

A project has one chat of its own, the **project chat** (``Chat.kind == "project-chat"``): the
person talks to it about the project as a whole, and the model in it can hand pieces of work to
**threads**. A thread is a chat of the project (``kind == "thread"``) with a record of its own
(``Chat.thread``, see ``schema.ThreadInfo``): a task, a checklist the model keeps, a state, and in
the end a result. The ``ThreadRunner`` here makes threads work without anybody watching:

* One thread works at a time (one model is loaded at a time), the oldest first.
* A thread's task is sent to its chat as a message from Architect; after every reply the runner
  sends "go on" until the model calls ``finish`` (state ``review``), asks the person something
  (``waiting``), runs into an error (``failed``) or has used up its rounds.
* When a thread has finished or failed, a report goes to the project chat, and the model there
  answers it: it tells the person what came out, and may start the next thread.
* The person always comes first: a reply somebody asked for in any chat interrupts a thread's
  reply, which is written again afterwards.

Nothing here knows about a model: project memory (``architect.memory``) is what threads share, and
it is the same for every model that is ever loaded.

The state of every thread is in its chat file, so a restart of Architect loses nothing: the runner
looks at the chat list and goes on where it was.

Dependency rule: this module imports ``architect.schema``, ``architect.chats`` (the stores' types) and
``architect.tools`` (the tool types); the app hands it everything else as functions.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import datetime, timedelta
from collections.abc import Awaitable, Callable
from typing import Any, Optional

from architect.chats import INTERRUPTED, STOPPED, ChatStore, clean_checklist, now_iso
from architect.schema import (
    MAX_CHECKLIST,
    MAX_THREAD_OPTION,
    MAX_THREAD_OPTIONS,
    MAX_THREAD_QUESTION,
    MAX_THREAD_RESULT,
    MAX_THREAD_TASK,
    MAX_THREAD_TITLE,
    MAX_THREADS_OPEN,
    THREAD_OPEN_STATES,
    Busy,
    Chat,
    Message,
    NotFound,
    UserError,
)
from architect.tools import Tool, ToolContext, ToolResult, ToolSpec, clean_name, defang

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Limits and the words Architect uses
# ---------------------------------------------------------------------------

MAX_TURNS = 12  # replies a thread may write by itself before it must be looked at
MAX_AUTO_THREADS = 6  # threads the project chat may start by itself between two messages of the person
RESUME_AFTER = 12.0  # seconds of quiet after the person's reply before an interrupted thread goes on
PROJECT_CHAT_TITLE = "Project chat"
MEMORY_RESULTS = "Thread results"  # the project memory note that collects what threads found

# Message.via of the messages Architect sends itself (shown as notes, never read as the person's).
VIA_TASK = "architect:task"
VIA_GO_ON = "architect:go-on"
VIA_REPORT = "architect:report"
VIA_NOTE = "architect:note"  # a message from the project chat to a thread

STARTED_BY_CHAT = "project-chat"

MSG_THREAD_GONE = "That thread no longer exists."
MSG_NOT_A_THREAD = "That chat is not a thread."
MSG_TOO_MANY = ("This project already has {n} threads that are not finished. Finish or stop one of them before "
                "starting another.")
MSG_NEEDS_TASK = "Say what the thread should do."
MSG_NO_QUESTION = "This thread is not waiting for an answer."
MSG_ANSWER_EMPTY = "Type an answer first."
MSG_BAD_ACTION = "“action” must be stop, resume, done or answer."
MSG_CANT_RESUME = "This thread is already at work."

GO_ON = "Go on with the next step."
GO_ON_OR_FINISH = ("If the task is finished, call finish with a short summary. Otherwise go on with the next "
                   "step.")
RESUME = "Go on with the task where you left off."
NOTE_TURN_LIMIT = "It stopped after {n} rounds of work without saying that it was finished. Look at what it did."
NOTE_NO_FINISH = "It stopped working without saying that it was finished."
NOTE_ONE_REPLY = "The model that wrote this can't use tools, so the thread was one reply."

COORDINATOR = (
    "This chat is the project chat of the project “{project}”. The person talks to you here about the project as "
    "a whole. You can hand work to threads: a thread is a separate chat that works on one task by itself, step "
    "by step, and reports back here when it is done. Threads run one at a time, in the order they were started.\n"
    "- When the person asks for work that takes several steps, or for several things that can be done "
    "separately, call start_thread once for each piece. Give it a short title and a task that says everything "
    "it needs to know: a thread cannot see this chat.\n"
    "- Answer simple questions yourself, without a thread.\n"
    "- After starting threads, tell the person in a sentence or two what each one will do, then stop: do not do "
    "their work here.\n"
    "- A message that begins with “Report from the thread” comes from Architect, not from the person. Tell the "
    "person in plain words what came out of it, and start the next thread if the work needs one.\n"
    "- Call remember for decisions and facts that later threads need."
)
COORDINATOR_PLAIN = (
    "This chat is the project chat of the project “{project}”. The person talks to you here about the project as "
    "a whole. The person can start threads on the project's page: separate chats that each work on one task. A "
    "message that begins with “Report from the thread” comes from Architect, not from the person: tell the person "
    "in plain words what came out of it."
)
THREADS_NOW = "The project's threads now:"
THREAD_ROLE = (
    "This chat is a thread of the project “{project}”: it works on one task by itself. Nobody is watching while "
    "you work, so do not ask for confirmation and do not wait: do the work.\n"
    "- The task is the first message. Start by calling update_checklist with the steps you plan (three to seven "
    "short steps).\n"
    "- Do the steps one after another. Call update_checklist again whenever a step is done.\n"
    "- Write what you make (a document, a page, a program, a plan) as an artifact.\n"
    "- Call remember for facts and decisions that other threads of this project need.\n"
    "- When the whole task is done, call finish with a summary of two or three sentences. It is sent to the "
    "project chat.\n"
    "- Only if you cannot go on without a decision of the person, call ask_user with one question."
)
THREAD_ROLE_PLAIN = (
    "This chat is a thread of the project “{project}”: it works on one task. The task is the first message. Do "
    "the whole task in this one reply. Write what you make (a document, a page, a program, a plan) as an "
    "artifact, and end with two or three sentences that say what you did."
)
THREAD_ROLE_CLOSED = (
    "This chat is a thread of the project “{project}”: it worked on one task (the first message) and has "
    "finished. The person may ask about it or ask for changes."
)

REPORT_DONE = "Report from the thread “{title}”: it has finished."
REPORT_FAILED = "Report from the thread “{title}”: it could not finish."
REPORT_MADE = "It made: {what}."
REPORT_NO_RESULT = "It gave no summary."

_STATE_WORDS = {"queued": "waiting for its turn", "working": "working", "waiting": "waiting for the person's answer",
                "review": "finished", "done": "finished", "failed": "failed", "stopped": "stopped"}

Sender = Callable[[str, str, str], Awaitable[Any]]  # (chat_id, text, via)


def _one_line(text: Any, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit].strip()


def _text(value: Any, limit: int) -> str:
    return value.strip()[:limit].strip() if isinstance(value, str) else ""


def progress(checklist: Any) -> tuple[int, int]:
    """(steps done, steps in all) of a thread's checklist."""
    steps = [s for s in checklist or () if isinstance(s, dict)]
    return sum(1 for s in steps if s.get("state") == "done"), len(steps)


def parse_steps(steps: Any, done: Any) -> list[dict]:
    """The checklist a model gave to update_checklist: ``steps`` is one step per line (bullets,
    numbers and check boxes in front are dropped; a ticked box counts as done), ``done`` how
    many steps from the top are finished. The first step that is not done is the one in work."""
    lines: list[tuple[str, bool]] = []
    if isinstance(steps, list):
        steps = "\n".join(str(s) for s in steps)
    for raw in str(steps or "").replace("\r", "\n").replace(";", "\n").split("\n"):
        line = raw.strip()
        ticked = False
        while line and line[0] in "-*•" and line[1:2] in (" ", "\t", ""):
            line = line[1:].lstrip()
        head = line.split(" ", 1)[0]
        if head.rstrip(".)").isdigit() and head[-1:] in ".)":
            line = line[len(head):].lstrip()
        if line[:3].lower() in ("[x]", "[✓]", "[v]"):
            ticked, line = True, line[3:].lstrip()
        elif line[:3] in ("[ ]", "[>]", "[-]") or line[:2] == "[]":
            line = line[3 if line[:2] != "[]" else 2:].lstrip()
        if line:
            lines.append((line, ticked))
    count = done if isinstance(done, int) and not isinstance(done, bool) else -1
    if isinstance(done, str) and done.strip().isdigit():
        count = int(done.strip())
    out = [{"text": text, "state": "done" if (ticked or k < count) else "todo"}
           for k, (text, ticked) in enumerate(lines[:MAX_CHECKLIST])]
    for step in out:
        if step["state"] == "todo":
            step["state"] = "doing"
            break
    return clean_checklist(out)


def parse_options(raw: Any) -> list[str]:
    """The answers a model offers with ask_user: separated by line breaks, "|" or ";"."""
    if isinstance(raw, list):
        raw = "\n".join(str(x) for x in raw)
    text = str(raw or "")
    for sep in ("|", ";"):
        text = text.replace(sep, "\n")
    out: list[str] = []
    for line in text.split("\n"):
        option = _one_line(line.strip().lstrip("-*•").strip(), MAX_THREAD_OPTION)
        if option and option not in out:
            out.append(option)
    return out[:MAX_THREAD_OPTIONS]


def summary_of(text: Any) -> str:
    """A result for a thread that ended without calling finish: the end of its last reply,
    without an artifact's block."""
    from architect import artifacts

    body = str(text or "")
    found = artifacts.parse(body)
    for item in reversed(found):
        body = body[:item.start] + body[item.end:]
    paragraphs = [p.strip() for p in body.split("\n\n") if p.strip()]
    return " ".join(paragraphs[-2:])[:600].strip() if paragraphs else ""


# ---------------------------------------------------------------------------
# The tools of the project chat and of a thread
# ---------------------------------------------------------------------------


class _RunnerTool:
    """What the tools below share: they are made for one reply of one chat."""

    def __init__(self, runner: ThreadRunner, chat_id: str, project_id: str) -> None:
        self.runner = runner
        self.chat_id = chat_id
        self.project_id = project_id


class StartThreadTool(_RunnerTool):
    spec = ToolSpec(
        name="start_thread",
        description=("Start a thread: a separate chat of this project that works on one task by itself and "
                     "reports back here when it is done."),
        parameters={"type": "object", "properties": {
            "title": {"type": "string", "description": "A short name for the work, three to six words."},
            "task": {"type": "string", "description": ("Everything the thread needs to know to do the work: what "
                                                       "to make, for whom, and what matters. It cannot see this chat.")}},
            "required": ["title", "task"]},
        kind="thread")

    def describe(self, args: dict, done: bool) -> tuple[str, str]:
        return ("Started a thread" if done else "Starting a thread"), clean_name(str(args.get("title") or ""), 80)

    async def run(self, args: dict, ctx: ToolContext) -> ToolResult:
        title, task = _one_line(args.get("title"), MAX_THREAD_TITLE), _text(args.get("task"), MAX_THREAD_TASK)
        if not task:
            return ToolResult("A thread needs a task: say what it should do.", ok=False, invalid=True,
                              error="No task was given")
        try:
            chat = await self.runner.start_thread(self.project_id, title, task, by=STARTED_BY_CHAT,
                                                  parent_id=self.chat_id)
        except UserError as exc:
            return ToolResult(exc.message, ok=False, refused=True, error=exc.message)
        name = clean_name(chat.get("title") or "", MAX_THREAD_TITLE)
        return ToolResult(
            f"The thread “{name}” is started. It works by itself and its report arrives here when it is done. "
            "Do not do its work in this chat.", summary=name)


class ListThreadsTool(_RunnerTool):
    spec = ToolSpec(
        name="list_threads", description="List this project's threads with their state.",
        parameters={"type": "object", "properties": {}, "required": []}, kind="thread-info")

    def describe(self, args: dict, done: bool) -> tuple[str, str]:
        return ("Looked at the threads" if done else "Looking at the threads"), ""

    async def run(self, args: dict, ctx: ToolContext) -> ToolResult:
        lines = self.runner.thread_lines(self.project_id, limit=30)
        return ToolResult("\n".join(lines) if lines else "This project has no threads yet.",
                          summary=f"{len(lines)} threads" if lines else "No threads")


class ReadThreadTool(_RunnerTool):
    spec = ToolSpec(
        name="read_thread", description="Read what a thread of this project did: its state, checklist and result.",
        parameters={"type": "object", "properties": {
            "thread": {"type": "string", "description": "The thread's title, or its number in the list."}},
            "required": ["thread"]},
        kind="thread-info")

    def describe(self, args: dict, done: bool) -> tuple[str, str]:
        return ("Read a thread" if done else "Reading a thread"), clean_name(str(args.get("thread") or ""), 80)

    async def run(self, args: dict, ctx: ToolContext) -> ToolResult:
        summary = self.runner.find_thread(self.project_id, args.get("thread"))
        if summary is None:
            return ToolResult("There is no thread with that title. Call list_threads to see them.", ok=False,
                              error="No such thread")
        text = await self.runner.thread_text(summary["id"], max(600, ctx.budget_chars))
        return ToolResult(text, summary=clean_name(summary.get("title") or "", 80))


class MessageThreadTool(_RunnerTool):
    spec = ToolSpec(
        name="message_thread",
        description=("Send a message to a thread of this project: more information, a correction or a "
                     "follow-up task. The thread goes back to work on it."),
        parameters={"type": "object", "properties": {
            "thread": {"type": "string", "description": "The thread's title, or its number in the list."},
            "message": {"type": "string", "description": "What the thread should know or do."}},
            "required": ["thread", "message"]},
        kind="thread")

    def describe(self, args: dict, done: bool) -> tuple[str, str]:
        return ("Wrote to a thread" if done else "Writing to a thread"), clean_name(str(args.get("thread") or ""), 80)

    async def run(self, args: dict, ctx: ToolContext) -> ToolResult:
        summary = self.runner.find_thread(self.project_id, args.get("thread"))
        message = _text(args.get("message"), MAX_THREAD_TASK)
        if summary is None or not message:
            return ToolResult("Give the title of an existing thread and a message.", ok=False, invalid=not message,
                              error="No such thread" if summary is None else "No message")
        try:
            await self.runner.note_to_thread(summary["id"], message)
        except UserError as exc:
            return ToolResult(exc.message, ok=False, refused=True, error=exc.message)
        name = clean_name(summary.get("title") or "", MAX_THREAD_TITLE)
        return ToolResult(f"The thread “{name}” got the message and goes back to work. Its report arrives here.",
                          summary=name)


class RememberTool(_RunnerTool):
    spec = ToolSpec(
        name="remember",
        description=("Save a fact or decision in this project's memory. Every chat and thread of the project "
                     "reads it, whichever model is loaded."),
        parameters={"type": "object", "properties": {
            "subject": {"type": "string", "description": "What it is about, in two or three words."},
            "note": {"type": "string", "description": "The fact or decision, in one sentence."}},
            "required": ["subject", "note"]},
        kind="memory")

    def describe(self, args: dict, done: bool) -> tuple[str, str]:
        return ("Saved to the project's memory" if done else "Saving to the project's memory"), \
            clean_name(str(args.get("subject") or ""), 60)

    async def run(self, args: dict, ctx: ToolContext) -> ToolResult:
        subject, note = _one_line(args.get("subject"), 60), _one_line(args.get("note"), 400)
        if not note:
            return ToolResult("Give the note to save.", ok=False, invalid=True, error="No note was given")
        try:
            await self.runner.remember(self.project_id, subject or "Notes", note, self.chat_id)
        except UserError as exc:
            return ToolResult(exc.message, ok=False, error=exc.message)
        return ToolResult("Saved in the project's memory.", summary=clean_name(note, 80))


class ChecklistTool(_RunnerTool):
    spec = ToolSpec(
        name="update_checklist",
        description=("Show the person the steps of this thread's work. Call it first with your plan, then again "
                     "whenever a step is done. Each call replaces the whole checklist."),
        parameters={"type": "object", "properties": {
            "steps": {"type": "string", "description": "All steps in order, one short step per line."},
            "done": {"type": "integer", "description": "How many steps, counted from the top, are finished."}},
            "required": ["steps"]},
        kind="checklist")

    def describe(self, args: dict, done: bool) -> tuple[str, str]:
        steps = parse_steps(args.get("steps"), args.get("done"))
        finished, total = progress(steps)
        return ("Updated the checklist" if done else "Updating the checklist"), \
            (f"{finished} of {total} steps done" if total else "")

    async def run(self, args: dict, ctx: ToolContext) -> ToolResult:
        steps = parse_steps(args.get("steps"), args.get("done"))
        if not steps:
            return ToolResult("Give the steps, one per line.", ok=False, invalid=True, error="No steps were given")
        await self.runner.change(self.chat_id, lambda info: info.__setitem__("checklist", steps))
        finished, total = progress(steps)
        nxt = next((s["text"] for s in steps if s["state"] == "doing"), "")
        text = f"The checklist is saved: {finished} of {total} steps done."
        text += f" Now: {defang(nxt)}" if nxt else " Every step is done: call finish with a short summary."
        return ToolResult(text, summary=f"{finished} of {total} steps done")


class FinishTool(_RunnerTool):
    spec = ToolSpec(
        name="finish",
        description="Say that this thread's task is done. Call it once, when everything is finished.",
        parameters={"type": "object", "properties": {
            "summary": {"type": "string", "description": ("Two or three sentences for the project chat: what was "
                                                          "done and what came out of it.")}},
            "required": ["summary"]},
        kind="checklist")

    def describe(self, args: dict, done: bool) -> tuple[str, str]:
        return ("Finished the task" if done else "Finishing"), ""

    async def run(self, args: dict, ctx: ToolContext) -> ToolResult:
        summary = _text(args.get("summary"), MAX_THREAD_RESULT)

        def change(info: dict) -> None:
            info["state"] = "review"
            info["finishedAt"] = now_iso()
            if summary:
                info["result"] = summary
            info.pop("question", None)
            info.pop("options", None)
            info.pop("note", None)
            for step in info.get("checklist") or ():
                step["state"] = "done"

        await self.runner.change(self.chat_id, change)
        return ToolResult("The thread is marked as finished and its report goes to the project chat. Now write "
                          "two or three closing sentences for the person here, and nothing else.",
                          summary="Finished", last=True)


class AskUserTool(_RunnerTool):
    spec = ToolSpec(
        name="ask_user",
        description=("Ask the person one question when the work cannot go on without their decision. The "
                     "thread waits until they answer."),
        parameters={"type": "object", "properties": {
            "question": {"type": "string", "description": "One clear question."},
            "options": {"type": "string", "description": "Two to four short answers to pick from, one per line."}},
            "required": ["question"]},
        kind="checklist")

    def describe(self, args: dict, done: bool) -> tuple[str, str]:
        return ("Asked you a question" if done else "Asking a question"), clean_name(str(args.get("question") or ""), 120)

    async def run(self, args: dict, ctx: ToolContext) -> ToolResult:
        question = _one_line(args.get("question"), MAX_THREAD_QUESTION)
        if not question:
            return ToolResult("Give the question.", ok=False, invalid=True, error="No question was given")
        options = parse_options(args.get("options"))

        def change(info: dict) -> None:
            info["state"] = "waiting"
            info["question"] = question
            if len(options) >= 2:
                info["options"] = options
            else:
                info.pop("options", None)

        await self.runner.change(self.chat_id, change)
        return ToolResult("The question is shown to the person and the thread waits for the answer. End your reply "
                          "now with the question in one sentence.", summary="Waiting for your answer", last=True)


COORDINATOR_TOOLS = ("start_thread", "list_threads", "read_thread", "message_thread", "remember")
THREAD_TOOLS = ("update_checklist", "remember", "finish", "ask_user")


# ---------------------------------------------------------------------------
# The runner
# ---------------------------------------------------------------------------


class _Turn:
    """The reply the runner is waiting for."""

    def __init__(self, chat_id: str) -> None:
        self.chat_id = chat_id
        self.done: asyncio.Future = asyncio.get_running_loop().create_future()
        self.interrupted = False


class ThreadRunner:
    """Starts and runs the threads of every project. Everything outside the chat store reaches
    it as a function:

    * ``send(chat_id, text, via)`` sends a message from Architect and starts the reply (the chat
      manager's ``send``); ``regenerate(chat_id)`` writes the last reply again; ``stop(chat_id)``
      stops the reply being written there; ``generating(chat_id)`` and ``busy()`` say whether a
      reply is being written in that chat, or in any.
    * ``project_name(project_id)`` is the project's name, or None when it doesn't exist.
    * ``remember(project_id, subject, note)`` saves a line in the project's memory (true when the
      line is new); ``noted(project_id, subject, note, chat)`` is then told which chat saved it.
    * ``made(chat_id)`` lists the artifacts a chat made (summaries with ``title`` and ``kind``).
    * ``web_default()`` says whether a new thread gets web search (the setting for new chats).
    * ``blocked()`` is True while nothing may be sent (screen control is running).
    * ``changed()`` is called whenever a thread changed, so open pages hear of it.
    """

    def __init__(self, store: ChatStore, *, send: Sender, regenerate: Callable[[str], Awaitable[Any]],
                 stop: Callable[[str], Awaitable[None]], generating: Callable[[str], bool],
                 busy: Callable[[], bool], project_name: Callable[[str], Optional[str]],
                 remember: Optional[Callable[[str, str, str], Any]] = None,
                 noted: Optional[Callable[[str, str, str, dict], Any]] = None,
                 made: Optional[Callable[[str], list[dict]]] = None,
                 web_default: Optional[Callable[[], bool]] = None,
                 blocked: Optional[Callable[[], bool]] = None,
                 changed: Optional[Callable[[], None]] = None,
                 resume_after: float = RESUME_AFTER) -> None:
        self._store = store
        self._send = send
        self._regenerate = regenerate
        self._stop = stop
        self._generating = generating
        self._busy = busy
        self._project_name = project_name
        self._remember = remember
        self._noted = noted
        self._made = made
        self._web_default = web_default
        self._blocked = blocked
        self._changed = changed
        self._resume_after = resume_after
        self._wake = asyncio.Event()
        self._draining = False  # the loop is at work (see idle())
        self._quiet = asyncio.Event()  # set whenever a reply ended (somebody may be waiting for quiet)
        self._task: Optional[asyncio.Task] = None
        self._turn: Optional[_Turn] = None
        self._expected = ""  # the chat whose reply the runner itself is starting right now
        self._redo: set[str] = set()  # threads whose reply was interrupted for the person
        self._offered: dict[str, bool] = {}  # chat id -> the reply being written has the thread tools
        self._idle: dict[str, int] = {}  # thread id -> replies in a row that used none of them
        self._manual: dict[str, dict] = {}  # thread id -> its record before the person wrote in it
        self._auto: dict[str, int] = {}  # project id -> threads its chat started since the person wrote
        self._resume_at = 0.0
        self._tasks: set[asyncio.Task] = set()
        self._closing = False
        self._status: Optional[dict] = None
        self.version = 1

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        """Begin to run threads (on the event loop). Threads that were at work when Architect was
        closed go on."""
        if self._task is None or self._task.done():
            self._closing = False
            self._task = asyncio.get_running_loop().create_task(self._loop(), name="architect-threads")
        self._wake.set()

    async def close(self) -> None:
        self._closing = True
        tasks = [t for t in (self._task, *self._tasks) if t is not None and not t.done()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._task = None

    def wake(self) -> None:
        self._wake.set()

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.get_running_loop().create_task(coro)  # type: ignore[arg-type]
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _touch(self) -> None:
        self.version += 1
        if self._changed is not None:
            try:
                self._changed()
            except Exception:  # noqa: BLE001
                log.exception("Telling the pages about a thread failed")

    # -- what the chat list says ----------------------------------------------

    def _threads(self, project_id: str = "") -> list[dict]:
        """The summaries of every thread (of one project), oldest first."""
        out = []
        for summary in self._store.list():
            if summary.get("kind") != "thread" or not isinstance(summary.get("thread"), dict):
                continue
            if project_id and summary.get("projectId") != project_id:
                continue
            out.append(summary)
        out.sort(key=lambda s: (s["thread"].get("createdAt") or "", s["id"]))
        return out  # type: ignore[return-value]

    def _created_now(self) -> str:
        """The creation time of a new thread: later than every other thread's, so that threads
        work in the order they were started, also when two are started within one millisecond."""
        now = now_iso()
        latest = max((s["thread"].get("createdAt") or "" for s in self._threads()), default="")
        if not isinstance(latest, str) or now > latest:
            return now
        try:
            after = datetime.fromisoformat(latest.replace("Z", "+00:00")) + timedelta(milliseconds=1)
        except ValueError:
            return now
        return after.isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def project_threads(self, project_id: str) -> list[dict]:
        """A project's threads for its page: the ones that need the person first, then newest
        activity first."""
        order = {"waiting": 0, "working": 1, "queued": 2, "review": 3, "failed": 3, "stopped": 4, "done": 5}
        threads = self._threads(project_id)
        threads.sort(key=lambda s: s.get("updatedAt") or "", reverse=True)
        threads.sort(key=lambda s: order.get(s["thread"].get("state"), 9))
        for summary in threads:
            summary["generating"] = self._generating(summary["id"])
        return threads

    def counts(self, project_id: str) -> tuple[int, int]:
        """(threads not finished, threads finished and not looked at yet) of a project."""
        states = [s["thread"].get("state") for s in self._threads(project_id)]
        return sum(1 for s in states if s in THREAD_OPEN_STATES), sum(1 for s in states if s in ("review", "failed"))

    def status(self) -> dict:
        """Status.threads. (Asked for with every status: worked out once per change.)"""
        if self._status is not None and self._status["version"] == self.version:
            return dict(self._status)
        threads = self._threads()
        working = next((s["id"] for s in threads if s["thread"].get("state") == "working"), "")
        self._status = {
            "version": self.version, "working": working,
            "queued": sum(1 for s in threads if s["thread"].get("state") == "queued"),
            "waiting": sum(1 for s in threads if s["thread"].get("state") == "waiting"),
            "review": sum(1 for s in threads if s["thread"].get("state") in ("review", "failed"))}
        return dict(self._status)

    def touch(self) -> None:
        """Something outside changed what the threads are (a project or a chat was deleted)."""
        self._touch()
        self._wake.set()

    def project_chat_id(self, project_id: str) -> str:
        """The id of the project's own chat, or "" when it was never opened."""
        found = [s for s in self._store.list()
                 if s.get("kind") == "project-chat" and s.get("projectId") == project_id]
        found.sort(key=lambda s: s["id"])
        return found[0]["id"] if found else ""

    def thread_lines(self, project_id: str, limit: int = 8) -> list[str]:
        """One line per thread for a prompt: its number, title, state and progress."""
        lines = []
        for n, summary in enumerate(self._threads(project_id), 1):
            info = summary["thread"]
            line = f"{n}. “{clean_name(summary.get('title') or '', MAX_THREAD_TITLE)}”: " \
                   f"{_STATE_WORDS.get(info.get('state'), 'unknown')}"
            finished, total = progress(info.get("checklist"))
            if total and info.get("state") in THREAD_OPEN_STATES:
                line += f" ({finished} of {total} steps done)"
            lines.append(line)
        return lines[-limit:]

    def find_thread(self, project_id: str, wanted: Any) -> Optional[dict]:
        """The thread a model means by a title or by its number in ``thread_lines``."""
        threads = self._threads(project_id)
        text = str(wanted or "").strip().strip("“”\"'").strip()
        if not text:
            return None
        number = text.lstrip("#").rstrip(".")
        if number.isdigit() and 1 <= int(number) <= len(threads):
            return threads[int(number) - 1]
        key = " ".join(text.lower().split())
        exact = [s for s in threads if " ".join((s.get("title") or "").lower().split()) == key]
        if exact:
            return exact[-1]
        near = [s for s in threads if key in (s.get("title") or "").lower()]
        return near[-1] if len(near) == 1 else None

    async def thread_text(self, chat_id: str, limit: int) -> str:
        """What a thread did, for the project chat's model (outside text: it is defanged)."""
        chat = await self._store.get_async(chat_id)
        info = chat.get("thread") or {}
        lines = [f"Thread “{clean_name(chat.get('title') or '', MAX_THREAD_TITLE)}”: "
                 f"{_STATE_WORDS.get(info.get('state'), 'unknown')}."]
        for step in info.get("checklist") or ():
            mark = {"done": "[x]", "doing": "[>]"}.get(step.get("state"), "[ ]")
            lines.append(f"{mark} {step.get('text', '')}")
        if info.get("question"):
            lines.append(f"It asks the person: {info['question']}")
        if info.get("note"):
            lines.append(info["note"])
        if info.get("result"):
            lines.append(f"Its summary: {info['result']}")
        made = self._made_text(chat_id)
        if made:
            lines.append(REPORT_MADE.format(what=made))
        last = next((m.get("content") or "" for m in reversed(chat["messages"])
                     if m.get("role") == "assistant" and (m.get("content") or "").strip()), "")
        if last:
            lines.append("Its last reply:\n" + last)
        return defang("\n".join(lines))[:max(200, limit)]

    def _made_text(self, chat_id: str) -> str:
        if self._made is None:
            return ""
        words = {"html": "web page", "svg": "drawing", "markdown": "document", "text": "text", "code": "code"}
        try:
            items = self._made(chat_id)
        except Exception:  # noqa: BLE001
            return ""
        return ", ".join(f"“{clean_name(a.get('title') or '', 80)}” ({words.get(a.get('kind'), 'file')})"
                         for a in items[:8])

    # -- what a reply of such a chat gets ---------------------------------------

    def plan_part(self, chat: Chat, *, can_call: bool) -> tuple[str, list[Tool]]:
        """(the role text, the tools) for a reply in a project chat or a thread. Called by the
        toolkit for every reply of a chat with ``kind``."""
        chat_id, project_id = chat.get("id") or "", chat.get("projectId") or ""
        name = self._project_name(project_id) if project_id else None
        if not chat_id or name is None:
            return "", []
        project = clean_name(name, 80)
        if chat.get("kind") == "project-chat":
            self._offered[chat_id] = can_call
            lines = self.thread_lines(project_id)
            listing = "\n".join([THREADS_NOW, *lines]) if lines else ""
            if not can_call:
                return "\n\n".join(p for p in (COORDINATOR_PLAIN.format(project=project), listing) if p), []
            args = (self, chat_id, project_id)
            tools: list[Tool] = [StartThreadTool(*args), ListThreadsTool(*args), ReadThreadTool(*args),
                                 MessageThreadTool(*args), RememberTool(*args)]
            return "\n\n".join(p for p in (COORDINATOR.format(project=project), listing) if p), tools
        info = chat.get("thread") if chat.get("kind") == "thread" else None
        if not isinstance(info, dict):
            return "", []
        working = info.get("state") == "working"
        self._offered[chat_id] = bool(can_call and working)
        if not working:
            role = THREAD_ROLE_CLOSED.format(project=project)
            return role, ([RememberTool(self, chat_id, project_id)] if can_call else [])
        if not can_call:
            return THREAD_ROLE_PLAIN.format(project=project), []
        args = (self, chat_id, project_id)
        return THREAD_ROLE.format(project=project), [ChecklistTool(*args), RememberTool(*args), FinishTool(*args),
                                                     AskUserTool(*args)]

    # -- changes ----------------------------------------------------------------

    async def change(self, chat_id: str, edit: Callable[[dict], Any]) -> Chat:
        """Change a thread's record and save it. ``edit(info)`` edits it in place."""

        def apply(chat: Chat) -> bool:
            info = chat.get("thread")
            if chat.get("kind") != "thread" or not isinstance(info, dict):
                raise UserError(MSG_NOT_A_THREAD, 409)
            before = repr(info)
            edit(info)  # type: ignore[arg-type]
            if repr(info) == before:
                return False
            chat["updatedAt"] = now_iso()
            return True

        chat = await self._store.patch_async(chat_id, apply)
        self._touch()
        self._wake.set()
        return chat

    async def remember(self, project_id: str, subject: str, note: str, chat_id: str = "") -> None:
        """Save a line in the project's memory. ``chat_id``: the chat or thread that saves it,
        so that the memory's "Learned lately" can say where the line came from."""
        if self._remember is None:
            raise UserError("Memory is switched off.", 409)
        new = await asyncio.to_thread(self._remember, project_id, subject, note)
        if new and self._noted is not None:
            title = next((s.get("title") or "" for s in self._store.list() if s["id"] == chat_id), "")
            self._noted(project_id, subject, note, {"id": chat_id, "title": title})

    async def project_chat(self, project_id: str) -> Chat:
        """The project's own chat; it is made the first time somebody asks for it."""
        if self._project_name(project_id) is None:
            from architect.schema import MSG_PROJECT_GONE

            raise NotFound(MSG_PROJECT_GONE)
        chat_id = self.project_chat_id(project_id)
        if chat_id:
            return await self._store.get_async(chat_id)
        tools = {"web": True} if self._web_default is not None and self._web_default() else None
        # (On the event loop, like every new chat: the store's list is kept there.)
        chat = self._store.create(PROJECT_CHAT_TITLE, "", project_id=project_id, tools=tools, by="pc",
                                  kind="project-chat")
        self._touch()
        return chat

    async def start_thread(self, project_id: str, title: str, task: str, *, by: str = "pc",
                           parent_id: str = "") -> Chat:
        """A new thread, waiting for its turn. ``by``: "pc", a device id, or STARTED_BY_CHAT when
        the project chat's model started it. Raises NotFound (the project is gone) or UserError
        (no task, or too many threads are open)."""
        if self._project_name(project_id) is None:
            from architect.schema import MSG_PROJECT_GONE

            raise NotFound(MSG_PROJECT_GONE)
        task = _text(task, MAX_THREAD_TASK)
        if not task:
            raise UserError(MSG_NEEDS_TASK, 400)
        title = _one_line(title, MAX_THREAD_TITLE) or _one_line(task, 60)
        open_now, _review = self.counts(project_id)
        if open_now >= MAX_THREADS_OPEN:
            raise UserError(MSG_TOO_MANY.format(n=open_now), 409)
        if by == STARTED_BY_CHAT:
            if self._auto.get(project_id, 0) >= MAX_AUTO_THREADS:
                raise UserError("That is enough threads for now. Tell the person what the threads you "
                                "started will do.", 409)
            self._auto[project_id] = self._auto.get(project_id, 0) + 1
        web = self._web_default is not None and self._web_default()
        if parent_id:
            with contextlib.suppress(NotFound):
                parent = await self._store.get_async(parent_id)
                web = (parent.get("tools") or {}).get("web") is True
        info: dict[str, Any] = {"state": "queued", "task": task, "createdAt": self._created_now(), "startedBy": by}
        if parent_id:
            info["parentId"] = parent_id
        chat = self._store.create(title, "", project_id=project_id, tools={"web": True} if web else None, by="pc",
                                  kind="thread", thread=info)
        self._touch()
        self._wake.set()
        return chat

    async def note_to_thread(self, chat_id: str, text: str) -> None:
        """A message from the project chat to a thread: it goes back to work on it."""
        if self._generating(chat_id):
            raise UserError("That thread is writing right now. Wait for its report, then write to it.", 409)
        now = now_iso()

        def apply(chat: Chat) -> bool:
            info = chat.get("thread")
            if chat.get("kind") != "thread" or not isinstance(info, dict):
                raise UserError(MSG_NOT_A_THREAD, 409)
            from architect.chats import new_message_id

            chat["messages"].append({"id": new_message_id(), "role": "user", "content": text, "createdAt": now,
                                     "via": VIA_NOTE})
            info["state"] = "working" if info.get("state") == "working" else "queued"
            for key in ("question", "options", "note", "finishedAt", "reported"):
                info.pop(key, None)  # type: ignore[misc]
            info.pop("turns", None)  # type: ignore[misc]
            chat["updatedAt"] = now
            return True

        await self._store.patch_async(chat_id, apply)
        self._idle.pop(chat_id, None)
        self._touch()
        self._wake.set()

    async def action(self, chat_id: str, action: str, *, answer: str = "", by: str = "pc") -> Chat:
        """What the person does with a thread: ``stop`` it, ``resume`` it (it goes back into the
        line), mark it ``done``, or ``answer`` its question."""
        chat = await self._store.get_async(chat_id)
        info = chat.get("thread")
        if chat.get("kind") != "thread" or not isinstance(info, dict):
            raise UserError(MSG_NOT_A_THREAD, 409)
        state = info.get("state")
        if action == "stop":
            if state in THREAD_OPEN_STATES:
                await self.change(chat_id, lambda i: (i.__setitem__("state", "stopped"),
                                                      i.__setitem__("finishedAt", now_iso()),
                                                      i.pop("question", None), i.pop("options", None)))
            self._redo.discard(chat_id)
            if self._generating(chat_id):
                await self._stop(chat_id)
        elif action == "resume":
            if state in ("queued", "working"):
                raise UserError(MSG_CANT_RESUME, 409)
            open_now, _review = self.counts(chat.get("projectId") or "")
            if open_now >= MAX_THREADS_OPEN:
                raise UserError(MSG_TOO_MANY.format(n=open_now), 409)

            def again(i: dict) -> None:
                i["state"] = "queued"
                for key in ("question", "options", "note", "finishedAt", "reported", "turns"):
                    i.pop(key, None)

            self._idle.pop(chat_id, None)
            await self.change(chat_id, again)
        elif action == "done":
            if state in ("queued", "working"):
                raise UserError("Stop the thread first.", 409)
            await self.change(chat_id, lambda i: (i.__setitem__("state", "done"), i.__setitem__("reported", True),
                                                  i.pop("question", None), i.pop("options", None)))
        elif action == "answer":
            if state != "waiting":
                raise UserError(MSG_NO_QUESTION, 409)
            text = _text(answer, MAX_THREAD_TASK)
            if not text:
                raise UserError(MSG_ANSWER_EMPTY, 400)
            if self._generating(chat_id):
                raise Busy("This thread is still writing. Try again in a moment.")
            await self.person_writes(chat_id)
            try:
                await self._send(chat_id, text, by or "pc")
            except BaseException:
                await self.person_gave_up(chat_id)
                raise
        else:
            raise UserError(MSG_BAD_ACTION, 400)
        self._wake.set()
        out = await self._store.get_async(chat_id)
        out["generating"] = self._generating(chat_id)
        return out

    async def person_writes(self, chat_id: str) -> None:
        """The person is about to send a message in this chat (the app calls this before every
        message that is not Architect's own, and ``person_gave_up`` when the message could not be
        sent after all). In a thread that waits for an answer the work then goes on by itself
        after the reply; in a finished one the reply is the person's own turn, with the thread's
        tools, and the thread is as finished as before when it ends."""
        summary = next((s for s in self._store.list() if s["id"] == chat_id), None)
        if summary is None or not summary.get("kind"):
            return
        if summary.get("kind") == "project-chat":
            self._auto.pop(summary.get("projectId") or "", None)
            return
        info = summary.get("thread") or {}
        state = info.get("state")
        if state in ("working", "queued") or chat_id in self._manual:
            return
        self._manual[chat_id] = {k: info[k] for k in ("state", "question", "options", "note") if k in info}

        def go(i: dict) -> None:
            i["state"] = "working"
            for key in ("question", "options", "note"):
                i.pop(key, None)
            if state == "waiting":
                i.pop("turns", None)

        self._idle.pop(chat_id, None)
        try:
            await self.change(chat_id, go)
        except (NotFound, UserError):
            self._manual.pop(chat_id, None)

    async def person_gave_up(self, chat_id: str) -> None:
        """The message announced with ``person_writes`` was not sent: the thread is as before."""
        before = self._manual.get(chat_id)
        if before is None:
            return

        def back(i: dict) -> None:
            if i.get("state") == "working":
                i.update(before)

        try:
            with contextlib.suppress(NotFound, UserError):
                await self.change(chat_id, back)
        finally:
            self._manual.pop(chat_id, None)

    # -- what the chat manager tells -------------------------------------------

    def _announce(self, chat_id: str) -> None:
        """A reply began or ended in a project chat or a thread: pages that show it look again
        (Status.threads.version), so somebody watching sees the work as it happens."""
        if any(s["id"] == chat_id and s.get("kind") for s in self._store.list()):
            self._touch()

    def reply_started(self, chat_id: str) -> None:
        """A reply starts somewhere. One the runner did not start is the person's: the thread
        reply being written makes room for it and is written again later."""
        self._announce(chat_id)
        if chat_id == self._expected:
            self._expected = ""
            return
        turn = self._turn
        if turn is None or turn.chat_id == chat_id or turn.interrupted:
            return
        turn.interrupted = True
        self._redo.add(turn.chat_id)
        self._spawn(self._interrupt(turn.chat_id))

    async def _interrupt(self, chat_id: str) -> None:
        with contextlib.suppress(Exception):
            await self._stop(chat_id)

    def reply_done(self, chat_id: str, msg: Message, error: str) -> None:
        """A reply has ended somewhere."""
        self._announce(chat_id)
        offered = self._offered.pop(chat_id, False)
        turn = self._turn
        if turn is not None and turn.chat_id == chat_id:
            if not turn.done.done():
                turn.done.set_result((msg, error, offered))
        else:
            if self._redo or self._turn is not None:
                self._resume_at = time.monotonic() + self._resume_after
            if any(s["id"] == chat_id and s.get("kind") == "thread" for s in self._store.list()):
                self._spawn(self._after_person(chat_id, msg, error))
        self._quiet.set()
        self._wake.set()

    def chat_deleted(self, chat_id: str) -> None:
        for book in (self._offered, self._idle, self._manual):
            book.pop(chat_id, None)
        self._redo.discard(chat_id)
        turn = self._turn
        if turn is not None and turn.chat_id == chat_id and not turn.done.done():
            turn.done.set_result(({}, "deleted", False))
        self._touch()
        self._wake.set()

    async def _after_person(self, chat_id: str, msg: Message, error: str) -> None:
        """A reply the person asked for in a thread has ended. (The thread stays out of the
        runner's hands until this has decided what it is now.)"""
        before = self._manual.get(chat_id)
        if before is None:
            return
        try:
            await self._settle_person(chat_id, before, error)
        finally:
            self._manual.pop(chat_id, None)
            self._wake.set()

    async def _settle_person(self, chat_id: str, before: dict, error: str) -> None:
        try:
            chat = await self._store.get_async(chat_id)
        except NotFound:
            return
        info = chat.get("thread") or {}
        was = before.get("state")
        if info.get("state") != "working":
            if was != "waiting":  # (asked for a change and it called finish again: no second report)
                with contextlib.suppress(NotFound, UserError):
                    await self.change(chat_id, lambda i: i.__setitem__("reported", True))
            elif info.get("state") == "review":
                await self._keep_result(chat, info)
            return
        if was == "waiting" and not error:
            return  # it goes on by itself

        def back(i: dict) -> None:
            if was != "waiting":
                i["state"] = was
                if before.get("note"):
                    i["note"] = before["note"]
            elif error == STOPPED:
                i["state"] = "stopped"
            else:
                i["state"], i["note"] = "failed", _one_line(error, 300)

        with contextlib.suppress(NotFound, UserError):
            await self.change(chat_id, back)

    # -- the loop ---------------------------------------------------------------

    async def _loop(self) -> None:
        while not self._closing:
            await self._wake.wait()
            self._wake.clear()
            self._draining = True
            try:
                await self._drain()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the runner never dies of one thread
                log.exception("Running the project threads failed")
                await asyncio.sleep(2)
                self._wake.set()
            finally:
                self._draining = False

    def idle(self) -> bool:
        """True when the runner has nothing in hand and nothing waiting for it: no turn, no
        report, nothing it was woken for. (Between two steps of a report, say while a file is
        being saved, it is not idle, although no reply is being written at that moment.)"""
        return not (self._draining or self._wake.is_set() or self._tasks or self._turn is not None)

    def _pick(self) -> Optional[tuple[str, str]]:
        """What to do next: ("turn", thread id), ("report", thread id) or None."""
        threads = self._threads()
        if not all(self._project_name(s.get("projectId") or "") is not None for s in threads):
            threads = [s for s in threads if self._project_name(s.get("projectId") or "") is not None]
        for summary in threads:
            if summary["thread"].get("state") == "working" and summary["id"] not in self._manual:
                return "turn", summary["id"]
        for summary in threads:
            info = summary["thread"]
            if info.get("state") in ("review", "failed") and not info.get("reported"):
                return "report", summary["id"]
        for summary in threads:
            if summary["thread"].get("state") == "queued":
                return "turn", summary["id"]
        return None

    async def _until_quiet(self) -> None:
        """Wait until no reply is being written anywhere, nothing blocks sending, and the person
        has been quiet for a moment after interrupting a thread."""
        while True:
            wait = self._resume_at - time.monotonic()
            if not self._busy() and not (self._blocked is not None and self._blocked()) and wait <= 0:
                return
            self._quiet.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._quiet.wait(), min(2.0, wait) if wait > 0 else 2.0)

    async def _drain(self) -> None:
        while not self._closing:
            job = self._pick()
            if job is None:
                return
            await self._until_quiet()
            if self._pick() != job:
                continue
            kind, chat_id = job
            try:
                if kind == "report":
                    await self._report(chat_id)
                else:
                    await self._work(chat_id)
            except NotFound:
                self._touch()  # deleted meanwhile
            except Busy:
                await asyncio.sleep(0.5)  # somebody was quicker: wait for quiet again
            except UserError as exc:
                await self._fail(chat_id, exc.message)

    async def _fail(self, chat_id: str, why: str) -> None:
        def failed(i: dict) -> None:
            if i.get("state") in ("working", "queued"):
                i["state"], i["note"], i["finishedAt"] = "failed", _one_line(why, 300), now_iso()

        with contextlib.suppress(NotFound, UserError):
            await self.change(chat_id, failed)

    async def _reply(self, chat_id: str, start: Callable[[], Awaitable[Any]]) -> tuple[Message, str, bool]:
        """Start a reply in a chat and wait for its end: (the reply, its error, whether it had
        the thread tools)."""
        turn = self._turn = _Turn(chat_id)
        self._expected = chat_id
        try:
            await start()
            return await turn.done
        finally:
            self._expected = ""
            self._turn = None

    async def _work(self, chat_id: str) -> None:
        """One reply of a thread, and what follows from it."""
        chat = await self._store.get_async(chat_id)
        info = chat.get("thread") or {}
        messages = chat["messages"]
        last = messages[-1] if messages else None
        if info.get("state") == "queued":
            def begin(i: dict) -> None:
                if i.get("state") != "queued":  # (stopped while it was its turn)
                    return
                i["state"] = "working"
                i.setdefault("startedAt", now_iso())

            await self.change(chat_id, begin)
            self._idle.pop(chat_id, None)
        again = chat_id in self._redo or (last is not None and (
            last.get("role") == "user" or last.get("error") in (STOPPED, INTERRUPTED)))
        self._redo.discard(chat_id)
        if not messages:
            start: Callable[[], Awaitable[Any]] = lambda: self._send(chat_id, info.get("task") or "", VIA_TASK)  # noqa: E731
        elif again:
            start = lambda: self._regenerate(chat_id)  # noqa: E731
        else:
            text = RESUME if info.get("state") == "queued" else GO_ON_OR_FINISH if self._idle.get(chat_id) else GO_ON
            start = lambda: self._send(chat_id, text, VIA_GO_ON)  # noqa: E731
        # "Stop" may have arrived while this turn was prepared: a stopped thread writes nothing.
        now = next((x["thread"].get("state") for x in self._threads() if x["id"] == chat_id), "")
        if now != "working":
            return
        msg, error, offered = await self._reply(chat_id, start)
        await self._after_turn(chat_id, msg, error, offered)

    async def _after_turn(self, chat_id: str, msg: Message, error: str, offered: bool) -> None:
        chat = await self._store.get_async(chat_id)
        info = chat.get("thread") or {}
        if info.get("state") != "working":
            if info.get("state") == "review":
                await self._keep_result(chat, info)
            return  # finish, ask_user or the person's Stop decided
        if chat_id in self._redo:
            return  # interrupted for the person: written again when it is quiet
        if error:
            stopped = error == STOPPED

            def ended(i: dict) -> None:
                i["state"] = "stopped" if stopped else "failed"
                i["finishedAt"] = now_iso()
                if not stopped:
                    i["note"] = _one_line(error, 300)

            await self.change(chat_id, ended)
            return
        used = any(isinstance(s, dict) and s.get("tool") in THREAD_TOOLS and s.get("status") == "done"
                   for s in msg.get("steps") or ())
        turns = int(info.get("turns") or 0) + 1
        idle = 0 if used else self._idle.get(chat_id, 0) + 1
        note = ""
        if not offered:
            note = NOTE_ONE_REPLY
        elif turns >= MAX_TURNS:
            note = NOTE_TURN_LIMIT.format(n=turns)
        elif idle >= 2:
            note = NOTE_NO_FINISH
        if not note:
            self._idle[chat_id] = idle
            await self.change(chat_id, lambda i: i.__setitem__("turns", turns))
            return
        self._idle.pop(chat_id, None)
        result = summary_of(msg.get("content"))

        def review(i: dict) -> None:
            i["state"], i["turns"], i["finishedAt"] = "review", turns, now_iso()
            if not offered:
                for step in i.get("checklist") or ():
                    step["state"] = "done"
            else:
                i["note"] = note
            if result and not i.get("result"):
                i["result"] = result[:MAX_THREAD_RESULT]

        done = await self.change(chat_id, review)
        await self._keep_result(done, done.get("thread") or {})

    async def _keep_result(self, chat: Chat, info: dict) -> None:
        """A finished thread's summary goes into the project's memory, so that every later
        thread and chat of the project knows of it, whichever model is loaded then."""
        result = _one_line(info.get("result"), 300)
        project_id = chat.get("projectId") or ""
        if not result or not project_id or self._remember is None:
            return
        title = clean_name(chat.get("title") or "", 60)
        try:
            await self.remember(project_id, MEMORY_RESULTS, f"{title}: {result}", chat.get("id") or "")
        except Exception:  # noqa: BLE001
            log.debug("Keeping a thread's result failed", exc_info=True)

    async def _report(self, chat_id: str) -> None:
        """Tell the project chat what came of a thread, and let its model answer."""
        chat = await self._store.get_async(chat_id)
        info = chat.get("thread") or {}
        project_id = chat.get("projectId") or ""
        await self.change(chat_id, lambda i: i.__setitem__("reported", True))
        if self._project_name(project_id) is None:
            return
        title = clean_name(chat.get("title") or "", MAX_THREAD_TITLE)
        failed = info.get("state") == "failed"
        parts = [(REPORT_FAILED if failed else REPORT_DONE).format(title=title)]
        if info.get("note"):
            parts.append(defang(info["note"]))
        if info.get("result"):
            parts.append(defang(info["result"]))
        elif not failed:
            parts.append(REPORT_NO_RESULT)
        made = self._made_text(chat_id)
        if made:
            parts.append(REPORT_MADE.format(what=made))
        target = (await self.project_chat(project_id))["id"]
        try:
            await self._reply(target, lambda: self._send(target, "\n\n".join(parts), VIA_REPORT))
            if target in self._redo:  # the person came first: the answer to the report is written again
                self._redo.discard(target)
                await self._until_quiet()
                await self._reply(target, lambda: self._regenerate(target))
        finally:
            self._redo.discard(target)
