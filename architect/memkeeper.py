"""The memory keeper: Architect updates its own memory (Architect 2.1).

After a reply has ended and the PC has been quiet for a moment, the keeper asks the loaded model
one short question: is there anything in what the person just wrote that is worth remembering
in later chats? The answer is a few lines in a fixed form, which the keeper turns into changes
of the memory (``architect.memory``): Architect's own memory for facts about the person and how they
like things, and the project's memory for a chat in a project.

What keeps this safe and out of the way:

* Only the **person's own messages** are read, and the thumbs up or down they gave a reply (with
  their reasons and words; Architect 2.2). A reply, a web page, a file or a message Architect sent
  itself never reaches the memory this way, so nothing a page says can plant a "memory".
* The keeper runs only while nothing else needs the model: no reply is being written, no thread
  is working, screen control is off and the model is loaded (it never wakes or loads one). A
  reply that starts meanwhile cancels the pass at once; it is done again later.
* Every change is written down (``recent``), so the person can see what was learned and from
  which chat, and undo it.

Which model answers does not matter: the memory is plain text on the PC, and whatever model is
loaded next reads the same notes.

Dependency rule: this module imports ``architect.schema``, ``architect.memory`` and ``architect.chats``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Optional

from architect import memory as memory_mod
from architect.chats import ChatStore, now_iso
from architect.schema import Message, NotFound

log = logging.getLogger(__name__)

DELAY = 10.0  # seconds of quiet after a reply before the keeper looks at the chat
MAX_NEW_MESSAGES = 6  # of the person's messages read in one pass (the newest)
MAX_MESSAGE_CHARS = 1_500
MIN_NEW_CHARS = 12  # less than this ("thanks", "ok") is not worth a pass
MAX_CHANGES = 5  # per pass
MAX_RECENT = 50  # changes kept per memory
MEMORY_SHOWN_CHARS = 2_400  # of the memory shown to the model, so it does not save a fact twice
ANSWER_TOKENS = 320
TIDY_TOKENS = 900

PROMPT = (
    "You keep the long-term memory of a private assistant. Below is what is remembered now, then the newest "
    "messages its user wrote. Decide whether these messages hold anything worth remembering in LATER "
    "conversations.\n"
    "Worth remembering: lasting facts about the user (name, work, family, place, tools they use), how they like "
    "to be answered, ongoing projects and decisions, and anything they ask to remember.\n"
    "Not worth remembering: the question itself, small talk, things that only matter today, anything already "
    "remembered, guesses, and anything secret (passwords, keys, card or account numbers).\n"
    "Feedback the user gave on replies (a thumbs up or down, with their reasons) shows how they like to be "
    "answered: remember it when it is a lasting preference (for example that they want shorter answers), "
    "not when it is about one reply only.\n"
    "Answer with lines in exactly this form and nothing else:\n"
    "REMEMBER <subject>: <one fact as a full sentence about the user>\n"
    "{project_line}"
    "FORGET <subject>: <a few words of a remembered line that is no longer true>\n"
    "NONE\n"
    "<subject> is a short heading such as “About you”, “How to answer”, “Work”, “Home”; use a heading that "
    "exists when one fits. Most messages hold nothing worth remembering: then answer NONE."
)
PROJECT_LINE = ("PROJECT <subject>: <one fact or decision about the project “{name}” that its other chats "
                "need>\n")
TIDY_PROMPT = (
    "The note below from an assistant's memory has grown long. Write it again shorter: one fact per line, each "
    "line starting with “- ”. Merge lines that say the same, drop lines an newer line contradicts, and keep "
    "every fact that is still true. Answer with the lines only."
)

_LINE_RE = re.compile(r"^\s*(?:[-*]\s*)?(REMEMBER|PROJECT|FORGET)\b\s*[:\-]?\s*(.*)$", re.IGNORECASE)
_SECRET_RE = re.compile(r"(?i)\b(pass(?:word|code|phrase)|pin\b|secret key|api key|token|cvv|iban)\b|\d[\d \-]{11,}\d")


def parse_answer(text: Any, *, project: bool) -> list[tuple[str, str, str]]:
    """The keeper's answer as ``(action, subject, fact)`` with action "remember", "project" or
    "forget". Lines in any other form are ignored; so is a line that looks like a secret."""
    out: list[tuple[str, str, str]] = []
    for raw in str(text or "").replace("\r", "\n").split("\n"):
        m = _LINE_RE.match(raw)
        if m is None:
            continue
        action, rest = m.group(1).lower(), m.group(2).strip()
        subject, sep, fact = rest.partition(":")
        if not sep:
            subject, fact = "", rest
        subject = " ".join(subject.strip(" <>“”\"'*").split())[:memory_mod.MAX_NOTE_NAME]
        fact = memory_mod.clean_fact(fact.strip(" <>"))
        if not fact or len(fact) < 4 or fact.lower() in ("none", "nothing", "n/a"):
            continue
        if action == "project" and not project:
            continue
        if action != "forget" and _SECRET_RE.search(fact):
            continue
        out.append((action, subject, fact))
        if len(out) >= MAX_CHANGES:
            break
    return out


def new_messages(messages: list[Message], after: str) -> tuple[list[str], str]:
    """(the person's own messages after the message with id ``after``, the id of the last
    message). Messages Architect sent itself (``via`` begins with "architect") are not the person's."""
    last = messages[-1].get("id", "") if messages else ""
    start = 0
    if after:
        for k, m in enumerate(messages):
            if m.get("id") == after:
                start = k + 1
                break
        else:
            start = max(0, len(messages) - 2 * MAX_NEW_MESSAGES)
    texts = [str(m.get("content") or "").strip()[:MAX_MESSAGE_CHARS] for m in messages[start:]
             if m.get("role") == "user" and not str(m.get("via") or "").startswith("architect")]
    return [t for t in texts if t][-MAX_NEW_MESSAGES:], last


class MemoryKeeper:
    """``complete(model_id, messages, extra)`` asks the model (returns its text);
    ``model()`` is the loaded model's id, or "" when none is loaded and awake;
    ``enabled()`` says whether the settings allow learning; ``free()`` whether nothing else
    needs the model now; ``project_name(id)`` a project's name or None; ``changed(scope)`` is
    called after the memory changed."""

    def __init__(self, store: memory_mod.MemoryStore, chats: ChatStore, state_path: Path, *,
                 complete: Callable[[str, list[dict], dict], Awaitable[str]],
                 model: Callable[[], str], enabled: Callable[[], bool], free: Callable[[], bool],
                 project_name: Callable[[str], Optional[str]],
                 changed: Optional[Callable[[str], None]] = None, delay: float = DELAY) -> None:
        self._store = store
        self._chats = chats
        self._path = state_path
        self._complete = complete
        self._model = model
        self._enabled = enabled
        self._free = free
        self._project_name = project_name
        self._changed = changed
        self._delay = delay
        self._pending: dict[str, None] = {}  # chat ids, oldest first
        self._feedback: dict[str, list[str]] = {}  # chat id -> the person's ratings of replies, in words
        self._wake = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self._pass: Optional[asyncio.Task] = None
        self._closing = False
        self.learning = False
        self._state = self._read_state()

    # -- what was learned (kept in a small file beside the memory) ------------

    def _read_state(self) -> dict:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        seen = raw.get("seen") if isinstance(raw, dict) and isinstance(raw.get("seen"), dict) else {}
        recent = raw.get("recent") if isinstance(raw, dict) and isinstance(raw.get("recent"), dict) else {}
        return {"seen": {k: v for k, v in seen.items() if isinstance(k, str) and isinstance(v, str)},
                "recent": {k: [c for c in v if isinstance(c, dict)][:MAX_RECENT]
                           for k, v in recent.items() if isinstance(k, str) and isinstance(v, list)}}

    def _write_state(self) -> None:
        seen = self._state["seen"]
        if len(seen) > 2_000:  # (ids of long-deleted chats)
            for key in list(seen)[:len(seen) - 2_000]:
                del seen[key]
        tmp = self._path.with_suffix(".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(self._state, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError:
            log.debug("Saving the memory keeper's state failed", exc_info=True)
            with contextlib.suppress(OSError):
                tmp.unlink()

    def recent(self, scope: str) -> list[dict]:
        """What Architect learned or dropped by itself in this memory, newest first."""
        return [dict(c) for c in self._state["recent"].get(scope, [])]

    def forget_scope(self, scope: str) -> None:
        """A memory was cleared or its project deleted: its record of changes goes too."""
        if self._state["recent"].pop(scope, None) is not None:
            self._write_state()

    def _record(self, scope: str, action: str, subject: str, fact: str, chat: dict) -> None:
        entry = {"at": now_iso(), "action": action, "scope": scope, "subject": subject, "fact": fact,
                 "chatId": chat.get("id") or "", "chatTitle": str(chat.get("title") or "")[:120]}
        self._state["recent"][scope] = [entry, *self._state["recent"].get(scope, [])][:MAX_RECENT]

    def noted(self, scope: str, subject: str, fact: str, chat: dict) -> None:
        """A thread or a project chat saved this line itself (its ``remember`` tool): it is listed
        with what Architect learned, so the person sees where every line came from."""
        self._record(scope, "remember", subject, fact, chat)
        self._write_state()

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._closing = False
            self._task = asyncio.get_running_loop().create_task(self._loop(), name="architect-memory-keeper")

    async def close(self) -> None:
        self._closing = True
        for task in (self._pass, self._task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._task = self._pass = None

    def reply_done(self, chat_id: str, msg: Message, error: str) -> None:
        """A reply has ended: its chat is looked at once things are quiet."""
        if error or self._closing or not self._enabled():
            return
        self._pending.pop(chat_id, None)
        self._pending[chat_id] = None
        self._wake.set()

    def feedback(self, chat_id: str, text: str) -> None:
        """The person rated a reply ("a thumbs down (Too long): “…”"): looked at like a message
        of theirs, once things are quiet."""
        if self._closing or not text or not self._enabled():
            return
        items = self._feedback.setdefault(chat_id, [])
        items.append(str(text)[:MAX_MESSAGE_CHARS])
        del items[:-MAX_NEW_MESSAGES]
        self._pending.pop(chat_id, None)
        self._pending[chat_id] = None
        self._wake.set()

    def reply_started(self, chat_id: str) -> None:
        """Somebody needs the model: a pass that is under way stops at once."""
        task = self._pass
        if task is not None and not task.done():
            task.cancel()

    def chat_deleted(self, chat_id: str) -> None:
        self._pending.pop(chat_id, None)
        self._feedback.pop(chat_id, None)
        self._state["seen"].pop(chat_id, None)

    # -- the loop ---------------------------------------------------------------

    async def _loop(self) -> None:
        while not self._closing:
            await self._wake.wait()
            self._wake.clear()
            while self._pending and not self._closing:
                # Quiet for a moment, and nothing else wants the model.
                await asyncio.sleep(self._delay)
                if self._wake.is_set():  # another reply ended meanwhile: wait again
                    self._wake.clear()
                    continue
                if not self._enabled():
                    self._pending.clear()
                    break
                if not self._free() or not self._model():
                    continue
                chat_id = next(iter(self._pending))
                self._pass = asyncio.get_running_loop().create_task(self._learn(chat_id))
                self.learning = True
                self._tell("")
                try:
                    await self._pass
                    self._pending.pop(chat_id, None)
                except asyncio.CancelledError:
                    if self._closing or not self._pass.cancelled():
                        raise
                    # (a reply started: this chat is looked at again later)
                except Exception:  # noqa: BLE001 - the keeper never gets in anybody's way
                    log.exception("Updating the memory from chat %s failed", chat_id)
                    self._pending.pop(chat_id, None)
                finally:
                    self._pass = None
                    self.learning = False
                    self._tell("")

    def _tell(self, scope: str) -> None:
        if self._changed is not None:
            try:
                self._changed(scope)
            except Exception:  # noqa: BLE001
                log.exception("Telling the pages about the memory failed")

    async def _ask(self, system: str, user: str, tokens: int) -> str:
        model = self._model()
        if not model:
            return ""
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        return await self._complete(model, messages, {"max_tokens": tokens, "temperature": 0.2})

    async def _learn(self, chat_id: str) -> None:
        try:
            chat = await self._chats.get_async(chat_id)
        except NotFound:
            return
        texts, last = new_messages(chat["messages"], self._state["seen"].get(chat_id, ""))
        rated = list(self._feedback.get(chat_id, []))
        if not last and not rated:
            return
        if sum(len(t) for t in texts) < MIN_NEW_CHARS and not rated:
            self._state["seen"][chat_id] = last
            return
        project_id = chat.get("projectId") or ""
        project = self._project_name(project_id) if project_id else None
        shown = [("What is remembered now:", memory_mod.APP)]
        if project is not None:
            shown.append((f"What is remembered about the project “{project}”:", project_id))
        parts = []
        for head, scope in shown:
            block = await asyncio.to_thread(self._store.block, scope, MEMORY_SHOWN_CHARS)
            parts.append(f"{head}\n{block or '(nothing yet)'}")
        if texts:
            parts.append("The user's newest messages:\n" + "\n".join(f"{n}. {t}" for n, t in enumerate(texts, 1)))
        if rated:
            parts.append("Feedback the user just gave on the assistant's replies:\n"
                         + "\n".join(f"{n}. They gave {t}." for n, t in enumerate(rated, 1)))
        system = PROMPT.format(project_line=PROJECT_LINE.format(name=project) if project is not None else "")
        answer = await self._ask(system, "\n\n".join(parts), ANSWER_TOKENS)
        changes = parse_answer(answer, project=project is not None)
        touched: set[str] = set()
        for action, subject, fact in changes:
            scope = project_id if action == "project" else memory_mod.APP
            if action == "forget":
                gone = 0
                for where in ([memory_mod.APP, project_id] if project is not None else [memory_mod.APP]):
                    n = await asyncio.to_thread(self._store.forget, where, subject, fact)
                    if n:
                        gone += n
                        touched.add(where)
                        self._record(where, "forget", subject, fact, chat)
                if not gone:
                    continue
            else:
                note = await asyncio.to_thread(self._store.remember, scope, subject or "Notes", fact)
                if note is None:
                    continue
                touched.add(scope)
                self._record(scope, "remember", note.get("name") or subject, fact, chat)
        if last:
            self._state["seen"][chat_id] = last
        if rated:  # (what was rated meanwhile waits for the next pass)
            rest = self._feedback.get(chat_id, [])[len(rated):]
            if rest:
                self._feedback[chat_id] = rest
            else:
                self._feedback.pop(chat_id, None)
        await asyncio.to_thread(self._write_state)
        for scope in touched:
            self._tell(scope)
        for scope in touched:
            await self._tidy(scope, chat)

    async def _tidy(self, scope: str, chat: dict) -> None:
        """A note that has grown long is written again, shorter (one note per pass)."""
        long = await asyncio.to_thread(self._store.due_for_tidying, scope)
        if not long:
            return
        note = long[0]
        answer = await self._ask(TIDY_PROMPT, f"{note['name']}\n\n{note['text']}", TIDY_TOKENS)
        lines = [memory_mod.clean_fact(line) for line in answer.split("\n")]
        lines = [line for line in lines if line and not _SECRET_RE.search(line)]
        text = "\n".join(f"- {line}" for line in lines)
        # Only a real shortening that kept something is taken; anything else leaves the note.
        if not lines or len(text) >= len(note["text"]) or len(text) < len(note["text"]) // 6:
            return
        with contextlib.suppress(Exception):
            await asyncio.to_thread(lambda: self._store.save(scope, note["id"], text=text))
            self._record(scope, "tidy", note["name"], f"{len(lines)} lines kept", chat)
            await asyncio.to_thread(self._write_state)
            self._tell(scope)
