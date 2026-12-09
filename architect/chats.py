"""Chats: history files on the PC plus background reply generation.

``ChatStore`` keeps one JSON file per chat (``chats/<id>.json``, written
atomically) and an in-memory list of chat summaries. When it loads, any reply
that was still being written when Architect stopped (crash, power cut) is marked
``error: "Interrupted"``.

``ChatManager`` writes replies in asyncio Tasks that are *not* tied to an HTTP
request, so a reply keeps being written on the PC even if the phone that asked
for it disconnects. Any number of ``stream()`` subscribers can attach, detach
and re-attach at any time: each gets a ``snapshot`` of the reply so far, then
``delta`` events, then ``done`` or ``error``, and always ends up with the true
message. A subscriber that can't keep up never slows the reply down: its
backlog is dropped and replaced by a fresh snapshot.

A reply can use tools (web search, project files, the screen). What a reply
gets is decided by a ``ToolProvider`` (``architect.toolkit``), the steps are run by
``architect.tools.loop.run_loop``, and this module keeps what the user sees of
them on the one assistant message: ``steps``, ``sources``, ``notices`` and
``stepsSummary``. There is still exactly one assistant message per reply and
one ``done`` or ``error`` event; a ``step`` event is sent whenever a step
starts or changes.

Threading: use both classes from the event-loop thread only. Saves made while a
reply is being written run in worker threads; a per-chat sequence number makes
sure an older snapshot of a chat never overwrites a newer one on disk.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import copy
import itertools
import json
import logging
import re
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from architect import artifacts as artifacts_mod
from architect import council as council_mod
from architect.config import write_bytes_atomic
from architect.schema import (
    ARTIFACT_KINDS,
    CHAT_KINDS,
    EFFORTS,
    FEEDBACK_REASONS,
    MAX_CHECK_TEXT,
    MAX_FEEDBACK_NOTE,
    MAX_CHECKLIST,
    MAX_NOTICE_CHARS,
    MAX_NOTICES,
    MAX_QUEUE,
    MAX_SOURCE_QUOTE,
    MAX_SOURCE_TITLE,
    MAX_SOURCES,
    MAX_STEP_DETAIL,
    MAX_STEPS,
    MAX_STEPS_SUMMARY,
    MAX_THREAD_OPTION,
    MAX_THREAD_OPTIONS,
    MAX_THREAD_QUESTION,
    MAX_THREAD_RESULT,
    MAX_THREAD_TASK,
    MAX_VERSIONS,
    MSG_EFFORT,
    MSG_PROJECT_GONE,
    Busy,
    Chat,
    ChatSummary,
    Message,
    NotFound,
    QueuedMessage,
    StreamEvent,
    THREAD_STATES,
    ThreadInfo,
    UserError,
)
from architect.tools import RunPlan, Source, Step, ToolContext, ToolProvider, defang
from architect.tools import prompt as texts
from architect.tools.loop import run_loop

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Tunables (module-level so tests can monkeypatch them)
# ---------------------------------------------------------------------------

SAVE_INTERVAL = 2.0  # seconds between saves of a reply that is being written
SUBSCRIBER_QUEUE_SIZE = 256  # events buffered per stream before it gets a fresh snapshot instead
MAX_HISTORY_CHARS = 400_000  # oldest turns are left out of the request beyond this much text
MAX_IMAGES = 8
MAX_IMAGE_BYTES = 8 * 1024 * 1024  # per data: URL
MAX_CONTENT = 2_000_000
MAX_TITLE = 500
MAX_SYSTEM_PROMPT = 200_000
TITLE_CHARS = 60
PREVIEW_CHARS = 120
QUEUE_RETRY_SECONDS = 1.0  # how often waiting messages check whether screen control has ended
STALE_TEMP_SECONDS = 600  # leftover temp files from interrupted saves older than this are removed

# Plain-English texts shown to the user
STOPPED = "Stopped"
INTERRUPTED = "Interrupted"
CHAT_NOT_FOUND = "That chat doesn't exist any more. It may have been deleted."
CHAT_DELETED = "This chat was deleted."
MESSAGE_NOT_FOUND = "That message isn't in this chat any more. It may have been changed on another device."
NOT_EDITABLE = ("Messages in a project chat or a thread stay as they were: they are the record of what "
                "Architect did there, so they can't be edited or deleted.")
EMPTY_REPLY = "The model didn't write anything. Try again, or pick another model."
# Small thinking models can think in circles until the context is full, then stop without an answer.
THOUGHT_TOO_LONG = ("The model used all its room for thinking and never got to an answer. Try again, or turn "
                    "off Thinking for this model in Settings → Models.")
# The same, for a model whose thinking can be chosen in the message box (Chat.effort): by the level
# the reply was written with. The reply's "retryEffort" names the level its Retry button offers.
_ROOM = "The model used all its room for thinking and never got to an answer."
THOUGHT_TOO_LONG_AUTO = f"{_ROOM} Try again with Thinking set to Low or Medium."
THOUGHT_TOO_LONG_LEVEL = f"{_ROOM} Try again with less thinking, or start a new chat."
THOUGHT_TOO_LONG_LOW = f"{_ROOM} Try again with Thinking turned off, or start a new chat."
THOUGHT_TOO_LONG_OFF = f"{_ROOM} Try again, or pick another model."
NO_ANSWER_AFTER_THINKING = "The model finished thinking but didn't write an answer. Try again, or pick another model."
NO_MODEL = "No model is selected yet. Pick one with the model button next to Send."
NOTHING_TO_ANSWER = "There's no message to answer yet. Send a message first."
QUEUE_FULL = f"You can line up to {MAX_QUEUE} messages. Wait for one to go out, or remove one."
QUEUED_GONE = "That message isn't waiting any more. It may have been sent or removed already."
QUEUE_DROPPED = ("The {n} waiting messages were removed because they couldn't be answered either. "
                 "Fix the problem above, then send them again.")
QUEUE_DROPPED_ONE = ("The waiting message was removed because it couldn't be answered either. "
                     "Fix the problem above, then send it again.")
TIMEOUT_ERROR = "The model took too long to answer. Try again in a moment."
CONNECTION_ERROR = "Architect lost the connection to llama.cpp while writing this reply. Try again in a moment."
GENERIC_ERROR = "Something went wrong while writing this reply. Details are in Architect's log."
CLOSING = "Architect is shutting down, so it can't write a reply right now."
MODEL_CHANGED = "The model was changed while this reply was being written. Send your message again."
CALL_UNREADABLE = ("The model tried to use a tool but wrote the request in a way Architect couldn't read. "
                   "Try again.")
CONTEXT_FULL_IN_STEP = ("The chat reached the model's context size before the answer was finished. Start a new "
                        "chat, or raise the context size: Settings → Models → {model} → Context size.")

MAX_COUNTS = 4  # exact token counts asked of llama.cpp while one request is being sized (fit_history)
MAX_VIA = 64  # characters of Message.via, Chat.systemPromptBy and Chat.tools.webBy
MAX_STEP_TEXT = 300  # characters of the other texts of a stored step
MAX_SOURCE_URL = 2048

Completer = Callable[..., Awaitable[dict]]
"""``(model_id, openai_messages, on_delta, *, extra=None) -> result`` like
``RouterClient.chat_stream``: ``on_delta(content, reasoning)`` gets new text only; the result is
``{"content", "reasoning", "finishReason", "stats", "toolCalls"}``. ``extra`` holds request
fields for this one request (``tools``, ``tool_choice``, ``max_tokens``, ...), which win over
the model's own settings. It is passed **only when it is not empty**, so a completer that takes
three arguments serves every reply without tools."""

_ID_RE = re.compile(r"[a-f0-9]{8,32}")
_ROLES = ("user", "assistant", "system")
_CHAT_KEYS = ("id", "title", "systemPrompt", "createdAt", "updatedAt", "starred", "messages", "generating",
              "projectId", "tools", "systemPromptBy", "effort", "queue", "kind", "thread", "council")
_MESSAGE_KEYS = ("id", "role", "content", "images", "reasoning", "modelId", "modelName", "createdAt",
                 "stats", "pending", "error", "truncated", "via", "steps", "sources", "notices", "stepsSummary",
                 "effort", "retryEffort", "artifacts", "spoken", "alts", "alt", "reaction", "retryNote",
                 "council")
# Kept on the stored message only: the other versions of a place in the chat (``alts``: one entry
# per version, each the whole rest of the chat from that message on, with None for the one shown
# (index ``alt``)), and what a retried reply is told about the one before (``retryNote``).
_STORED_ONLY = ("alts", "alt", "retryNote")
MAX_VERSION_DEPTH = 12  # versions inside versions inside versions...
_EDIT_KEYS = ("title", "systemPrompt", "starred", "projectId", "tools", "systemPromptBy", "effort", "kind",
              "thread", "council")
_STORED_EFFORTS = tuple(e for e in EFFORTS if e != "auto")  # "auto" is never stored: absent means it
_DATA_URL_RE = re.compile(r"data:image/(png|jpeg|jpg|webp|gif);base64,", re.IGNORECASE)
_TITLE_MARKUP_RE = re.compile(r"^(?:#{1,6}\s+|>\s*)+")
_SURROGATE_RE = re.compile("[\ud800-\udfff]")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def now_iso() -> str:
    """The current time as ISO 8601 UTC with milliseconds and a ``Z``."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def valid_id(value: Any) -> bool:
    """True if ``value`` is a safe chat id (``^[a-f0-9]{8,32}$``): never a path."""
    return isinstance(value, str) and _ID_RE.fullmatch(value) is not None


def new_chat_id() -> str:
    """A fresh random chat id (16 hex characters)."""
    return uuid.uuid4().hex[:16]


def new_message_id() -> str:
    """A fresh random message id (12 hex characters)."""
    return uuid.uuid4().hex[:12]


def _require_id(chat_id: Any) -> str:
    if not valid_id(chat_id):
        raise NotFound(CHAT_NOT_FOUND)
    return chat_id


def _message_index(chat: Chat, message_id: Any, role: Optional[str] = None) -> int:
    """Where the message is in the chat (NotFound when it isn't there, or isn't of ``role``)."""
    if isinstance(message_id, str) and message_id:
        for i, m in enumerate(chat["messages"]):
            if m.get("id") == message_id:
                if role is not None and m.get("role") != role:
                    break
                return i
    raise NotFound(MESSAGE_NOT_FOUND)


def _require_editable(chat: Chat) -> None:
    if chat.get("kind") in CHAT_KINDS:
        raise UserError(NOT_EDITABLE, 409)


def _later(stamp: str) -> str:
    """A time one millisecond after ``stamp`` (a change other devices should notice that
    shouldn't move the chat up the list)."""
    try:
        t = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return now_iso()
    from datetime import timedelta

    return (t + timedelta(milliseconds=1)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _clean_text(text: str) -> str:
    """Replace lone surrogates (which can't be saved as UTF-8) with U+FFFD."""
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return _SURROGATE_RE.sub("�", text)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _reason(exc: OSError) -> str:
    return exc.strerror or exc.__class__.__name__


def _disk_error(action: str, exc: OSError) -> UserError:
    return UserError(f"Architect couldn't {action} ({_reason(exc)}). Check that the disk isn't full, "
                     "then try again.", 500)


def make_title(text: str, limit: int = TITLE_CHARS) -> str:
    """A chat title from a message: its first line of real text, at most
    ``limit`` characters, cut at a word boundary (with "…") when longer.
    Markdown heading/quote markers and code fences are skipped. "" if no text."""
    line = ""
    for raw in (text or "").splitlines():
        candidate = raw.strip()
        if not candidate or candidate.startswith(("```", "~~~")):
            continue
        candidate = _one_line(_TITLE_MARKUP_RE.sub("", candidate))
        if candidate:
            line = candidate
            break
    if len(line) <= limit:
        return line
    space = line.rfind(" ", 0, limit)  # index ≤ limit - 1, so there is room for "…"
    head = line[:space] if space >= limit // 3 else line[:limit - 1]
    head = head.rstrip(" ,.;:!?-–—")
    return (head or line[:limit - 1]) + "…"


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------


def _sniff_image(head: bytes) -> str:
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return ""


def validate_images(images: Any) -> list[str]:
    """Check pictures attached to a message and return them as canonical
    ``data:image/<type>;base64,...`` URLs.

    At most ``MAX_IMAGES``; each must be a base64 data URL of a PNG, JPEG or GIF
    picture of at most ``MAX_IMAGE_BYTES``. The real type is read from the
    picture itself (an iPhone HEIC photo labelled as JPEG is refused). WebP is
    refused with its own message: llama.cpp can only read it with ffmpeg
    installed, which a normal PC doesn't have (Architect's own apps convert such
    pictures before sending them). Decodes every picture to validate it, so
    call it in a worker thread for big inputs. Raises UserError with a
    plain-English reason."""
    if images is None:
        return []
    if not isinstance(images, (list, tuple)):
        raise UserError("Pictures must be sent as a list.")
    if len(images) > MAX_IMAGES:
        raise UserError(f"You can attach up to {MAX_IMAGES} images to one message.")
    out: list[str] = []
    for n, url in enumerate(images, 1):
        label = "The image" if len(images) == 1 else f"Image {n}"
        if not isinstance(url, str):
            raise UserError(f"{label} couldn't be read. Try attaching it again.")
        if len(url) > MAX_IMAGE_BYTES:
            mb = MAX_IMAGE_BYTES // (1024 * 1024)
            raise UserError(f"{label} is too large (the limit is {mb} MB). Try a smaller picture.")
        m = _DATA_URL_RE.match(url)
        if not m:
            raise UserError(f"{label} isn't a PNG, JPEG or GIF picture. "
                            "Try a different picture or a screenshot.")
        payload = url[m.end():]
        try:
            head = base64.b64decode(payload[:16], validate=True)
            base64.b64decode(payload, validate=True)
        except ValueError:  # binascii.Error, or non-ASCII text
            raise UserError(f"{label} couldn't be read. Try attaching it again.") from None
        kind = _sniff_image(head)
        if kind == "webp":
            raise UserError(f"{label} is a WebP picture, which the model can't read. "
                            "Save it as PNG or JPEG and attach it again.")
        if not kind:
            raise UserError(f"{label} isn't a PNG, JPEG or GIF picture. "
                            "Try a different picture or a screenshot.")
        prefix = f"data:image/{kind};base64,"
        out.append(url if url.startswith(prefix) else prefix + payload)
    return out


# ---------------------------------------------------------------------------
# Chat records
# ---------------------------------------------------------------------------


def _cut(value: Any, limit: int) -> Optional[str]:
    return value[:limit] if isinstance(value, str) else None


def _count(value: Any) -> Optional[int]:
    """``value`` as a count (a whole number that is not negative), or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value < 0:
        return None
    return int(value) if value < 2 ** 53 else None


def _clean_steps(raw: Any) -> Optional[list[Step]]:
    """A tidy copy of Message.steps (None: not a list). A step without an id or with a second
    use of an id is left out, texts are cut, numbers that are none are dropped; keys this
    version does not know are kept."""
    if not isinstance(raw, list):
        return None
    out: list[Step] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        sid = item.get("id")
        if not isinstance(sid, str) or not 0 < len(sid) <= 16 or sid in seen:
            continue
        if len(out) >= MAX_STEPS:
            break
        seen.add(sid)
        step: dict[str, Any] = {"id": sid}
        for key, value in item.items():
            if key == "id":
                continue
            if key in ("kind", "tool", "status", "title", "detail", "result", "error", "ask"):
                text = _cut(value, MAX_STEP_DETAIL if key == "detail" else MAX_STEP_TEXT)
                if text is not None:
                    step[key] = text
            elif key in ("ms", "at", "typed"):
                number = _count(value)
                if number is not None:
                    step[key] = number
            else:
                step[key] = copy.deepcopy(value)
        out.append(step)  # type: ignore[arg-type]
    return out


def _clean_sources(raw: Any) -> Optional[list[Source]]:
    """A tidy copy of Message.sources (None: not a list). A source needs a number of its own
    (1 or more) that no earlier source of the message has."""
    if not isinstance(raw, list):
        return None
    out: list[Source] = []
    seen: set[int] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        n = _count(item.get("n"))
        if n is None or n < 1 or n > 9999 or n in seen:
            continue
        if len(out) >= MAX_SOURCES:
            break
        seen.add(n)
        source: dict[str, Any] = {"n": n}
        for key, value in item.items():
            if key == "n":
                continue
            if key in ("kind", "title", "url", "site", "fileId", "where", "quote"):
                limit = {"title": MAX_SOURCE_TITLE, "quote": MAX_SOURCE_QUOTE, "url": MAX_SOURCE_URL}.get(key, 300)
                text = _cut(value, limit)
                if text is not None:
                    source[key] = text
            elif key in ("read", "cited"):
                if value is True:
                    source[key] = True
                elif value is False and key == "read":
                    source[key] = False
            else:
                source[key] = copy.deepcopy(value)
        out.append(source)  # type: ignore[arg-type]
    return out


def _clean_notices(raw: Any) -> Optional[list[str]]:
    if not isinstance(raw, list):
        return None
    out: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip() and item[:MAX_NOTICE_CHARS] not in out:
            out.append(item[:MAX_NOTICE_CHARS])
    return out[:MAX_NOTICES]


def _clean_artifact_refs(raw: Any) -> Optional[list[dict]]:
    """Message.artifacts as it is stored; entries of the wrong shape are dropped."""
    if not isinstance(raw, list):
        return None
    out: list[dict] = []
    for item in raw[:artifacts_mod.MAX_PER_MESSAGE]:
        if not isinstance(item, dict) or not valid_id(item.get("id")):
            continue
        version = item.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            continue
        kind = item.get("kind") if item.get("kind") in ARTIFACT_KINDS else "code"
        at = item.get("at")
        out.append({"at": at if isinstance(at, int) and not isinstance(at, bool) and 0 <= at < 1000 else len(out),
                    "id": item["id"], "version": version,
                    "title": _cut(item.get("title"), artifacts_mod.MAX_TITLE) or "",
                    "kind": kind, "language": _cut(item.get("language"), artifacts_mod.MAX_LANGUAGE) or ""})
    return out


_STEP_STATES = ("todo", "doing", "done")


def clean_checklist(raw: Any) -> list[dict]:
    """A thread's checklist as it is stored: at most MAX_CHECKLIST steps with a text; at most
    one step is "doing" (the first that says so)."""
    out: list[dict] = []
    doing = False
    if not isinstance(raw, list):
        return out
    for item in raw:
        if len(out) >= MAX_CHECKLIST:
            break
        if isinstance(item, str):
            item = {"text": item}
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        text = _one_line(item["text"])[:MAX_CHECK_TEXT].strip()
        if not text:
            continue
        state = item.get("state") if item.get("state") in _STEP_STATES else "todo"
        if state == "doing":
            state = "todo" if doing else "doing"
            doing = True
        out.append({"text": text, "state": state})
    return out


def clean_thread(raw: Any) -> Optional[ThreadInfo]:
    """Chat.thread as it is stored, or None when it is unusable."""
    if not isinstance(raw, dict) or raw.get("state") not in THREAD_STATES:
        return None
    info: dict[str, Any] = {"state": raw["state"]}
    for key, limit in (("task", MAX_THREAD_TASK), ("result", MAX_THREAD_RESULT), ("question", MAX_THREAD_QUESTION),
                       ("note", MAX_NOTICE_CHARS), ("startedBy", MAX_VIA), ("createdAt", 40), ("startedAt", 40),
                       ("finishedAt", 40)):
        if isinstance(raw.get(key), str) and raw[key]:
            info[key] = raw[key][:limit]
    if valid_id(raw.get("parentId")):
        info["parentId"] = raw["parentId"]
    checklist = clean_checklist(raw.get("checklist"))
    if checklist:
        info["checklist"] = checklist
    options = [_one_line(o)[:MAX_THREAD_OPTION] for o in raw.get("options") or () if isinstance(o, str) and o.strip()] \
        if isinstance(raw.get("options"), list) else []
    if options and info.get("question"):
        info["options"] = options[:MAX_THREAD_OPTIONS]
    turns = raw.get("turns")
    if isinstance(turns, int) and not isinstance(turns, bool) and turns > 0:
        info["turns"] = min(turns, 10_000)
    if raw.get("reported") is True:
        info["reported"] = True
    return info  # type: ignore[return-value]


def _clean_tools(raw: Any) -> Optional[dict]:
    """A tidy copy of Chat.tools (None: not an object). ``screen`` is never kept: screen
    control lives in memory only, so nothing on disk can switch it on."""
    if not isinstance(raw, dict):
        return None
    tools: dict[str, Any] = {"web": raw.get("web") is True}
    by = _cut(raw.get("webBy"), MAX_VIA)
    if by:
        tools["webBy"] = by
    for key, value in raw.items():
        if key not in ("web", "webBy") and not (isinstance(key, str) and key.startswith("screen")):
            tools[key] = copy.deepcopy(value)
    return tools


def _check_council(value: Any) -> None:
    if value is not None and not isinstance(value, bool):
        raise UserError("“council” must be true or false.")


def check_effort(value: Any) -> str:
    """A thinking level from a client: one of EFFORTS, else UserError (400)."""
    if not isinstance(value, str) or value not in EFFORTS:
        raise UserError(MSG_EFFORT)
    return value


def chat_effort(chat: Chat) -> str:
    """The chat's thinking level ("auto" when it has none)."""
    value = chat.get("effort")
    return value if value in _STORED_EFFORTS else "auto"


def _set_effort(record: dict, effort: str) -> None:
    if effort in _STORED_EFFORTS:
        record["effort"] = effort
    else:
        record.pop("effort", None)


def _merge_fields(base: dict, fields: dict) -> dict:
    """Request fields ``fields`` over ``base``; ``chat_template_kwargs`` are merged, not replaced."""
    out = {**base, **fields}
    a, b = base.get("chat_template_kwargs"), fields.get("chat_template_kwargs")
    if isinstance(a, dict) and isinstance(b, dict):
        out["chat_template_kwargs"] = {**a, **b}
    return out


def _clean_message(raw: Any, _depth: int = 0) -> Optional[Message]:
    """A tidy copy of a stored message, or None if it is unusable. A ``steps``, ``sources``,
    ``notices``, ``stepsSummary`` or ``via`` value of the wrong shape is dropped; the message
    itself stays. Its other versions (``alts``) are cleaned the same way."""
    if not isinstance(raw, dict) or raw.get("role") not in _ROLES:
        return None
    mid = raw.get("id")
    msg: dict[str, Any] = {
        "id": mid if isinstance(mid, str) and 0 < len(mid) <= 64 else new_message_id(),
        "role": raw["role"],
        "content": raw["content"] if isinstance(raw.get("content"), str) else "",
    }
    images = raw.get("images")
    if isinstance(images, list):
        kept = [i for i in images if isinstance(i, str)]
        if kept:
            msg["images"] = kept
    for key in ("reasoning", "modelId", "modelName", "createdAt"):
        if isinstance(raw.get(key), str):
            msg[key] = raw[key]
    if isinstance(raw.get("stats"), dict):
        msg["stats"] = copy.deepcopy(raw["stats"])
    if raw.get("pending") is True:
        msg["pending"] = True
    if isinstance(raw.get("error"), str) and raw["error"]:
        msg["error"] = raw["error"]
    if raw.get("truncated") is True:
        msg["truncated"] = True
    if isinstance(raw.get("via"), str) and raw["via"]:
        msg["via"] = raw["via"][:MAX_VIA]
    for key, clean in (("steps", _clean_steps), ("sources", _clean_sources), ("notices", _clean_notices)):
        items = clean(raw[key]) if key in raw else None
        if items:
            msg[key] = items
    if isinstance(raw.get("stepsSummary"), str) and raw["stepsSummary"]:
        msg["stepsSummary"] = raw["stepsSummary"][:MAX_STEPS_SUMMARY]
    for key in ("effort", "retryEffort"):
        if raw.get(key) in _STORED_EFFORTS:
            msg[key] = raw[key]
    if raw.get("spoken") is True and raw["role"] == "user":
        msg["spoken"] = True
    if raw["role"] == "assistant":
        reaction = clean_reaction(raw.get("reaction"))
        if reaction is not None:
            msg["reaction"] = reaction
        if isinstance(raw.get("retryNote"), str) and raw["retryNote"].strip():
            msg["retryNote"] = raw["retryNote"][:MAX_FEEDBACK_NOTE + 300]
        answers = council_mod.clean_answers(raw.get("council"))
        if answers:
            msg["council"] = answers
    versions = _clean_versions(raw.get("alts"), raw.get("alt"), _depth)
    if versions is not None:
        msg["alts"], msg["alt"] = versions
    refs = _clean_artifact_refs(raw.get("artifacts"))
    if refs:
        msg["artifacts"] = refs
    for key, value in raw.items():  # keep fields from newer versions
        if key not in _MESSAGE_KEYS:
            msg[key] = copy.deepcopy(value)
    return msg  # type: ignore[return-value]


def clean_reaction(raw: Any) -> Optional[dict]:
    """A stored or sent Reaction, or None when it isn't one."""
    if not isinstance(raw, dict) or raw.get("value") not in ("up", "down"):
        return None
    out: dict[str, Any] = {"value": raw["value"]}
    if raw["value"] == "down" and isinstance(raw.get("reasons"), list):
        reasons = [r for r in FEEDBACK_REASONS if r in raw["reasons"]]
        if reasons:
            out["reasons"] = reasons
    note = raw.get("note")
    if isinstance(note, str) and note.strip():
        out["note"] = " ".join(note.split())[:MAX_FEEDBACK_NOTE]
    if isinstance(raw.get("at"), str) and raw["at"]:
        out["at"] = raw["at"][:40]
    return out


def _clean_versions(alts: Any, alt: Any, depth: int) -> Optional[tuple[list, int]]:
    """(alts, alt) as stored: two or more versions, exactly one of them None (the one shown)."""
    if (depth >= MAX_VERSION_DEPTH or not isinstance(alts, list) or isinstance(alt, bool)
            or not isinstance(alt, int) or not 0 <= alt < len(alts) or alts[alt] is not None):
        return None
    out: list = []
    shown = -1
    for k, tail in enumerate(alts):
        if k == alt:
            shown = len(out)
            out.append(None)
            continue
        if not isinstance(tail, list):
            continue
        kept = [m for m in (_clean_message(x, depth + 1) for x in tail) if m is not None]
        if kept:
            out.append(kept)
    if len(out) < 2:
        return None
    while len(out) > MAX_VERSIONS:  # (the oldest go first)
        drop = 0 if shown != 0 else 1
        del out[drop]
        if drop < shown:
            shown -= 1
    return out, shown


def has_versions(message: Any) -> bool:
    """The message is where the chat has other versions (it stores ``alts``)."""
    return (isinstance(message, dict) and isinstance(message.get("alts"), list) and len(message["alts"]) >= 2
            and isinstance(message.get("alt"), int) and not isinstance(message.get("alt"), bool)
            and 0 <= message["alt"] < len(message["alts"]))


def light_message(message: Any) -> Any:
    """A Message as clients get it: ``versionCount`` and ``version`` in place of the stored
    versions (which can be large), and nothing that is only for Architect itself."""
    if not isinstance(message, dict) or not any(k in message for k in _STORED_ONLY):
        return message
    out = {k: v for k, v in message.items() if k not in _STORED_ONLY}
    if has_versions(message):
        out["versionCount"] = len(message["alts"])
        out["version"] = message["alt"]
    return out


def light_chat(chat: Any) -> Any:
    """A Chat as clients get it (``light_message`` for every message)."""
    if not isinstance(chat, dict) or not isinstance(chat.get("messages"), list):
        return chat
    return {**chat, "messages": [light_message(m) for m in chat["messages"]]}


def light_event(event: Any) -> Any:
    if isinstance(event, dict) and isinstance(event.get("message"), dict):
        return {**event, "message": light_message(event["message"])}
    return event


def _versions_here(msgs: list, i: int) -> list:
    """Every version at ``msgs[i]`` as the whole rest of the chat from there, the one shown
    included in its place. The messages themselves are not changed (the first one is copied
    without its versions)."""
    head = msgs[i]
    tail = [{k: v for k, v in head.items() if k not in ("alts", "alt")}, *msgs[i + 1:]]
    if not has_versions(head):
        return [tail]
    out = list(head["alts"])
    out[head["alt"]] = tail
    return out


def _with_versions(head: dict, versions: list) -> dict:
    """``head`` carrying ``versions`` (one of them None: ``head``'s own place), oldest first and
    at most MAX_VERSIONS of them. A copy; one version alone is no versions."""
    out = {k: v for k, v in head.items() if k not in ("alts", "alt")}
    versions = list(versions)
    shown = versions.index(None)
    while len(versions) > MAX_VERSIONS:
        drop = 0 if shown != 0 else 1
        del versions[drop]
        if drop < shown:
            shown -= 1
    if len(versions) >= 2:
        out["alts"], out["alt"] = versions, shown
    return out


def _show_version(msgs: list, i: int, versions: list, k: int) -> None:
    """``msgs[i:]`` becomes version ``k`` of ``versions`` (whole tails); the rest are kept on its
    first message."""
    tail = versions[k]
    rest = list(versions)
    rest[k] = None
    msgs[i:] = [_with_versions(tail[0], rest), *tail[1:]]


def reaction_text(reaction: Any) -> str:
    """A Reaction in words: "a thumbs down (Too long): “keep it short”"."""
    r = clean_reaction(reaction)
    if r is None:
        return ""
    text = "a thumbs up" if r["value"] == "up" else "a thumbs down"
    if r.get("reasons"):
        text += f" ({', '.join(r['reasons'])})"
    if r.get("note"):
        text += f": “{r['note']}”"
    return text


def _clean_queue(raw: Any) -> list[QueuedMessage]:
    """The stored waiting messages of a chat; entries of the wrong shape are dropped."""
    out: list[QueuedMessage] = []
    if not isinstance(raw, list):
        return out
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict) or len(out) >= MAX_QUEUE:
            continue
        qid, content = item.get("id"), item.get("content")
        if not valid_id(qid) or qid in seen or not isinstance(content, str):
            continue
        raw_images = item.get("images")
        images = [i for i in raw_images if isinstance(i, str)] if isinstance(raw_images, list) else []
        if not content.strip() and not images:
            continue
        clean: QueuedMessage = {"id": qid, "content": content}
        if images:
            clean["images"] = images
        if isinstance(item.get("via"), str) and item["via"]:
            clean["via"] = item["via"][:MAX_VIA]
        clean["createdAt"] = item["createdAt"] if isinstance(item.get("createdAt"), str) else now_iso()
        if item.get("effort") in EFFORTS:
            clean["effort"] = item["effort"]
        seen.add(qid)
        out.append(clean)
    return out


def chat_queue(chat: Chat) -> list[QueuedMessage]:
    """A copy of the chat's waiting messages (oldest first)."""
    return copy.deepcopy(list(chat.get("queue") or []))


def _clean_chat(raw: Any, chat_id: str) -> Chat:
    """A tidy deep copy of a stored chat (without the transient "generating")."""
    if not isinstance(raw, dict):
        raise ValueError("a chat file must hold a JSON object")
    created = raw.get("createdAt") if isinstance(raw.get("createdAt"), str) and raw.get("createdAt") else now_iso()
    msgs = raw.get("messages") if isinstance(raw.get("messages"), list) else []
    chat: dict[str, Any] = {
        "id": chat_id,
        "title": raw["title"] if isinstance(raw.get("title"), str) else "",
        "systemPrompt": raw["systemPrompt"] if isinstance(raw.get("systemPrompt"), str) else "",
        "createdAt": created,
        "updatedAt": raw["updatedAt"] if isinstance(raw.get("updatedAt"), str) and raw.get("updatedAt") else created,
        "starred": raw.get("starred") is True,
        "messages": [m for m in (_clean_message(x) for x in msgs) if m is not None],
    }
    if valid_id(raw.get("projectId")):
        chat["projectId"] = raw["projectId"]
    tools = _clean_tools(raw.get("tools"))
    if tools is not None:
        chat["tools"] = tools
    if isinstance(raw.get("systemPromptBy"), str) and raw["systemPromptBy"]:
        chat["systemPromptBy"] = raw["systemPromptBy"][:MAX_VIA]
    if raw.get("effort") in _STORED_EFFORTS:
        chat["effort"] = raw["effort"]
    if raw.get("council") is True:
        chat["council"] = True
    queue = _clean_queue(raw.get("queue"))
    if queue:
        chat["queue"] = queue
    if raw.get("kind") in CHAT_KINDS and chat.get("projectId"):
        chat["kind"] = raw["kind"]
        thread = clean_thread(raw.get("thread")) if raw["kind"] == "thread" else None
        if thread is not None:
            chat["thread"] = thread
        elif raw["kind"] == "thread":
            del chat["kind"]  # a thread without its record is an ordinary chat of the project
    for key, value in raw.items():
        if key not in _CHAT_KEYS:
            chat[key] = copy.deepcopy(value)
    return chat  # type: ignore[return-value]


def _has_outside_text(chat: Chat) -> bool:
    """True when a reply in this chat may have had outside text in its context: the chat is in
    a project, or one of its replies has sources or used a tool."""
    if chat.get("projectId"):
        return True
    return any(isinstance(m, dict) and (m.get("sources") or m.get("steps")) for m in chat.get("messages") or ())


def _allowed_addresses(chat: Chat) -> set[str]:
    """What a reply in this chat may link to: the addresses of all web sources of the chat and
    every address in a message the user typed."""
    allowed: set[str] = set()
    for msg in chat.get("messages") or ():
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "user" and isinstance(msg.get("content"), str):
            allowed.update(texts.find_addresses(msg["content"]))
        for source in msg.get("sources") or ():
            if isinstance(source, dict) and isinstance(source.get("url"), str):
                allowed.add(source["url"])
    return allowed


def _seal_reply(chat: Chat, msg: Message, outside: bool) -> None:
    """What a reply needs before it is final, whether it ended well, with an error or in a
    crash. In this order:

    * ``outside`` (the reply had tools, or outside text in its context): tool-call markup the
      model wrote as plain text is taken out, and every link the reply was not entitled to
      becomes plain text (``architect.tools.prompt.guard_links``).
    * ``cited`` is set on each source whose ``[n]`` stands in the text outside code.
    * ``stepsSummary`` is written for a reply that has steps, and an answer whose web searches
      all failed gets the notice that says so (``architect.tools.prompt.step_notices``).
    * Steps that were still running or waiting become ``stopped``."""
    content = msg.get("content") if isinstance(msg.get("content"), str) else ""
    if outside and content:
        content = texts.strip_call_markup(content)
        content = texts.guard_links(content, _allowed_addresses(chat))
        msg["content"] = content
    sources = msg.get("sources")
    if isinstance(sources, list) and sources:
        cited = texts.cited_numbers(content)
        for source in sources:
            if isinstance(source, dict):
                if source.get("n") in cited:
                    source["cited"] = True
                else:
                    source.pop("cited", None)
    steps = msg.get("steps")
    if isinstance(steps, list) and steps:
        stats = msg.get("stats") if isinstance(msg.get("stats"), dict) else {}
        summary = texts.steps_summary(steps, stats.get("thinkingMs") or 0)
        if summary:
            msg["stepsSummary"] = summary
        if content.strip() and not msg.get("error"):  # (an answer that had to do without its search)
            notices = msg.get("notices") if isinstance(msg.get("notices"), list) else []
            for text in texts.step_notices(steps):
                if text not in notices and len(notices) < MAX_NOTICES:
                    notices.append(text)
            if notices:
                msg["notices"] = notices
        for step in steps:
            if isinstance(step, dict) and step.get("status") in ("running", "waiting"):
                step["status"] = "stopped"
                step.pop("ask", None)


def _recover_pending(chat: Chat) -> bool:
    """Mark replies left half-written by a crash as interrupted, and finish what the reply
    would have got at its end (see _seal_reply). True if any changed."""
    changed = False
    for msg in chat["messages"]:
        if msg.get("pending"):
            msg.pop("pending", None)
            if not msg.get("error"):
                msg["error"] = INTERRUPTED
            _seal_reply(chat, msg, _has_outside_text(chat))
            changed = True
    return changed


def _summary(chat: Chat) -> ChatSummary:
    preview = ""
    for msg in reversed(chat["messages"]):
        text = msg.get("content") or ""
        if text.strip():
            preview = _one_line(text)[:PREVIEW_CHARS]
            break
    summary: ChatSummary = {"id": chat["id"], "title": chat["title"], "updatedAt": chat["updatedAt"],
                            "preview": preview, "generating": False, "messages": len(chat["messages"]),
                            "starred": bool(chat.get("starred"))}
    if chat.get("projectId"):
        summary["projectId"] = chat["projectId"]
    if chat.get("kind") in CHAT_KINDS:
        summary["kind"] = chat["kind"]
        thread = chat.get("thread")
        if chat["kind"] == "thread" and isinstance(thread, dict):
            # (the list needs what a thread's row shows, not the whole task)
            summary["thread"] = {k: copy.deepcopy(v) for k, v in thread.items() if k != "task"}  # type: ignore[typeddict-item]
    return summary


def _encode(record: Chat) -> bytes:
    try:
        return json.dumps(record, ensure_ascii=False, indent=1).encode("utf-8")
    except UnicodeEncodeError:  # lone surrogates: escape them instead of failing the save
        return json.dumps(record, ensure_ascii=True, indent=1).encode("ascii")


def _unlink(path: Path) -> None:
    for attempt in range(5):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:  # Windows: an antivirus scanner may hold the file for a moment
            if sys.platform != "win32" or attempt == 4:
                raise
            time.sleep(0.03 * (attempt + 1))


# ---------------------------------------------------------------------------
# History sent to the model
# ---------------------------------------------------------------------------


def _picture_note(count: int) -> str:
    return "[picture]" if count == 1 else f"[{count} pictures]"


# Added to the system message when the newest user message was said aloud (a voice conversation):
# the reply will be read out by Architect's voice, so it should sound like talking, not a document.
SPOKEN_GUIDE = (
    "The person is talking with you by voice, and your reply will be read aloud. Answer the way "
    "you would speak: warm, natural sentences, usually two to four of them, and say more only "
    "when they ask for detail. Don't use headings, lists, tables, links or emoji. If the answer "
    "truly needs code, say what it does in a sentence first: code is shown in the chat but not read "
    "aloud.")


# Added to the system message of a reply written again after the person gave the one before a
# thumbs down (Retry): what they said about it.
RETRY_GUIDE = ("You are answering the newest message again. The person gave your earlier answer to it "
               "{feedback}. Write a better answer that fixes that.")


def _system_text(chat: Chat, system_extra: str = "") -> str:
    """The one system message of a request: the chat's own system prompt, then ``system_extra``."""
    system = chat.get("systemPrompt") if isinstance(chat.get("systemPrompt"), str) else ""
    system = system if system.strip() else ""
    extra = system_extra if isinstance(system_extra, str) and system_extra.strip() else ""
    return f"{system}\n\n{extra}" if system and extra else system or extra


def _old_artifacts_shortened(messages: Sequence[Any]) -> dict[int, str]:
    """``{id(message): text}`` for the earlier replies that hold an artifact a later reply wrote
    again: in the request, the old version is one line that says so (``architect.artifacts``), so a
    document that is improved five times is not read five times."""
    out: dict[int, str] = {}
    newer: set[str] = set()
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("pending") or msg.get("role") != "assistant":
            continue
        text = msg.get("content")
        if not isinstance(text, str) or "rtifact" not in text and "RTIFACT" not in text:
            continue
        found = [f for f in artifacts_mod.parse(text) if f.closed]
        if not found:
            continue
        if newer:
            short = artifacts_mod.shorten_old(text, newer)
            if short != text:
                out[id(msg)] = short
        newer.update(artifacts_mod.title_key(f.title) for f in found)
    return out


def build_history(chat: Chat, upto: Optional[int] = None, max_chars: Optional[int] = None, *,
                  old_pictures: bool = True, system_extra: str = "", user_prefix: str = "",
                  tags: Collection[str] = (), can_read_pages: bool = False) -> list[dict]:
    """The OpenAI ``messages`` for a reply to ``chat["messages"][:upto]``.

    * The chat's system prompt first (none if it is empty). ``system_extra`` (the project
      block and the tools section) is appended to it after a blank line, or is the system
      message when the chat has no prompt: there is never a second system message.
    * ``user_prefix`` (passages from project files) is put in front of the text of the newest
      user message, in the request only.
    * An earlier reply that has ``sources`` or ``steps`` may echo text from a page or a file,
      so it goes through ``defang`` (``tags``: the control tags of the answering model's own
      template). One with web sources gets one more last line that lists them and says that
      the page text is gone (``architect.tools.prompt.sources_line``; ``can_read_pages``: the
      reply being written has the ``read_page`` tool). What the tools returned is never sent
      again.
    * An artifact in an earlier reply that a later reply wrote again (the same title) is
      replaced by one line that says so; the newest version of every artifact stays whole.
    * Pending replies and assistant messages without text (e.g. failed or
      stopped before writing anything) are left out; a reply stopped part-way
      keeps its partial text.
    * Pictures become ``[{"type": "text"}, {"type": "image_url"}]`` parts.
      With ``old_pictures=False`` (the answering model can't read pictures)
      only the newest user message keeps its pictures; in every earlier
      message a short note ("[picture]") stands in their place, so a chat that
      once had a picture in it still works with a text-only model.
    * Consecutive messages of the same role are merged (chat templates of many
      models require user/assistant turns to alternate).
    * When the text exceeds ``max_chars`` (default ``MAX_HISTORY_CHARS``), the
      oldest turns are left out; the system prompt and the last user message
      are always kept. The whole system message counts inside ``max_chars``.
    """
    limit = MAX_HISTORY_CHARS if max_chars is None else max_chars
    messages = chat.get("messages") or []
    answering = messages[upto] if upto is not None and 0 <= upto < len(messages) else None
    if upto is not None:
        messages = messages[:upto]
    newest_user = next((m for m in reversed(messages) if isinstance(m, dict) and not m.get("pending")
                        and m.get("role") == "user"), None)
    shorter = _old_artifacts_shortened(messages)
    turns: list[tuple[str, list[str], list[str]]] = []
    feedback = ""  # the person's thumbs up or down on the reply before: told with their next message
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("pending"):
            continue
        role = msg.get("role")
        text = msg.get("content") if isinstance(msg.get("content"), str) else ""
        text = shorter.get(id(msg), text)
        has_text = bool(text.strip())
        images: list[str] = []
        if role == "user" and feedback and (has_text or msg.get("images")):
            text = f"{feedback}\n\n{text}" if has_text else feedback
            has_text, feedback = True, ""
        if role == "user":
            images = [u for u in (msg.get("images") or []) if isinstance(u, str)]
            if not has_text and not images:
                continue
            if images and not old_pictures and msg is not newest_user:
                note = _picture_note(len(images))
                text = f"{text}\n\n{note}" if has_text else note
                has_text, images = True, []
            if msg is newest_user and isinstance(user_prefix, str) and user_prefix.strip():
                text = f"{user_prefix}\n\n{text}" if has_text else user_prefix
                has_text = True
        elif role == "assistant":
            said = reaction_text(msg.get("reaction"))
            feedback = f"(About your reply above, I gave {said}.)" if said else ""
            if not has_text:
                continue
            if msg.get("sources") or msg.get("steps"):
                text = defang(text, tags)
                line = texts.sources_line(msg.get("sources") or [], can_read=can_read_pages) \
                    if isinstance(msg.get("sources"), list) else ""
                if line:
                    text = f"{text.rstrip()}\n\n{line}"
        else:
            continue
        if turns and turns[-1][0] == role:
            if has_text:
                turns[-1][1].append(text)
            turns[-1][2].extend(images)
        else:
            turns.append((role, [text] if has_text else [], images))
    while turns and turns[0][0] != "user":
        turns.pop(0)

    system = _system_text(chat, system_extra)
    if newest_user is not None and newest_user.get("spoken") is True:
        system = f"{system}\n\n{SPOKEN_GUIDE}" if system else SPOKEN_GUIDE
    retry_note = answering.get("retryNote") if isinstance(answering, dict) else None
    if isinstance(retry_note, str) and retry_note.strip():
        note = RETRY_GUIDE.format(feedback=retry_note.strip())
        system = f"{system}\n\n{note}" if system else note
    sizes = [sum(len(t) for t in parts) for _, parts, _ in turns]
    total = len(system) + sum(sizes)
    users = [i for i, t in enumerate(turns) if t[0] == "user"]
    last_user = users[-1] if users else len(turns)
    start = 0
    while total > limit and start < last_user:
        end = start + 1
        while end < len(turns) and turns[end][0] != "user":
            end += 1
        total -= sum(sizes[start:end])
        start = end
    turns = turns[start:]

    out: list[dict] = []
    if system:
        out.append({"role": "system", "content": system})
    for role, pieces, images in turns:
        text = "\n\n".join(pieces)
        if role == "user" and images:
            parts: list[dict] = [{"type": "text", "text": text}] if text else []
            parts.extend({"type": "image_url", "image_url": {"url": u}} for u in images)
            out.append({"role": "user", "content": parts})
        else:
            out.append({"role": role, "content": text})
    return out


def _without_old_pictures(history: list[dict]) -> Optional[list[dict]]:
    """``history`` with the pictures of every message but the last one replaced by the
    "[picture]" note, or None when there are none."""
    out = list(history)
    changed = False
    for i, message in enumerate(history[:-1]):
        parts = message.get("content")
        if message.get("role") != "user" or not isinstance(parts, list):
            continue
        pictures = sum(1 for p in parts if isinstance(p, dict) and p.get("type") == "image_url")
        if not pictures:
            continue
        text = "\n\n".join(p["text"] for p in parts if isinstance(p, dict) and p.get("type") == "text"
                           and isinstance(p.get("text"), str) and p["text"])
        note = _picture_note(pictures)
        out[i] = {"role": "user", "content": f"{text}\n\n{note}" if text else note}
        changed = True
    return out if changed else None


def _without_oldest_turns(history: list[dict], tokens: float) -> Optional[list[dict]]:
    """``history`` without its oldest turn (a user message and what follows it up to the next
    user message), and without further turns until about ``tokens`` estimated tokens are gone.
    The system message and the newest user message always stay. None: nothing left to drop."""
    start = 1 if history and history[0].get("role") == "system" else 0
    users = [i for i in range(start, len(history)) if history[i].get("role") == "user"]
    if len(users) < 2:
        return None
    cut, gone = start, 0
    for nxt in users[1:]:
        gone += texts.est_messages_tokens(history[cut:nxt])
        cut = nxt
        if gone >= tokens:
            break
    return history[:start] + history[cut:]


async def fit_history(chat: Chat, upto: Optional[int], plan: RunPlan, *, old_pictures: bool = True,
                      tags: Collection[str] = ()) -> list[dict]:
    """The request for one reply, sized for the model's context (see ``build_history`` for what
    is in it; ``plan.system_text``, ``plan.house_text`` and ``plan.user_prefix`` are put in).

    ``plan.history_tokens`` None (the context size is not known): the oldest turns are left out
    beyond ``MAX_HISTORY_CHARS``, nothing else. Otherwise:

    1. The history is built with room for ``plan.history_tokens`` of earlier conversation, at
       three characters a token.
    2. The request is counted by llama.cpp itself (``plan.count``: its own template, pictures
       included) and may be ``plan.budget_ctx - plan.reserve - plan.tool_tokens`` tokens.
    3. While it is larger: first the pictures of earlier messages become the "[picture]" note,
       then the oldest turns are dropped (as many as the overshoot needs), and it is counted
       again. After ``MAX_COUNTS`` counts the rest is trimmed by proportion, without asking.
    4. Without a count (an older llama.cpp, or no ``plan.count``): the same with an estimate,
       every picture at ``architect.tools.prompt.PICTURE_TOKENS``.

    The newest user message is never dropped: when it alone is too long, llama.cpp's own
    "context full" answer is what the user gets."""
    specs = [tool.spec for tool in plan.tools]
    extra = "\n\n".join(part for part in (plan.system_text, plan.house_text) if isinstance(part, str) and part.strip())
    build = {"old_pictures": old_pictures, "system_extra": extra, "user_prefix": plan.user_prefix,
             "tags": tags, "can_read_pages": any(spec.name == "read_page" for spec in specs)}
    if plan.history_tokens is None:
        return build_history(chat, upto, **build)  # type: ignore[arg-type]
    plain = build_history(chat, upto, 0, **build)  # type: ignore[arg-type]  # (only what is always kept)
    fixed = sum(len(p) if isinstance(p, str) else sum(len(x.get("text", "")) for x in p if isinstance(x, dict))
                for p in (m.get("content") for m in plain))
    history = build_history(chat, upto, max(0, plan.history_tokens) * 3 + fixed,
                            **build)  # type: ignore[arg-type]
    limit = plan.budget_ctx - plan.reserve - plan.tool_tokens
    tools = [spec.openai() for spec in specs]
    counts = 0
    scale = 1.0  # real tokens per estimated token, from the last count

    async def measure(messages: list[dict]) -> int:
        nonlocal counts, scale
        estimate = texts.est_messages_tokens(messages) + texts.est_tools_tokens(specs)
        if plan.count is None or counts >= MAX_COUNTS:
            return int(estimate * scale + 0.999)
        counts += 1
        body: dict[str, Any] = {"messages": messages}
        if tools:
            body["tools"] = tools
        try:
            exact = await plan.count(body)
        except Exception as exc:  # noqa: BLE001 - the estimate stands in
            log.debug("Counting a request failed: %s", exc.__class__.__name__)
            exact = None
        if isinstance(exact, bool) or not isinstance(exact, int) or exact <= 0:
            counts = MAX_COUNTS  # this llama.cpp can't count: don't ask again for this reply
            return estimate
        scale = exact / estimate if estimate else 1.0
        return exact

    total = await measure(history)
    if total > limit:
        shorter = _without_old_pictures(history)
        if shorter is not None:
            history = shorter
            total = await measure(history)
    while total > limit:
        over = (total - limit) / (scale or 1.0)
        shorter = _without_oldest_turns(history, over if counts < MAX_COUNTS or plan.count is None else over * 1.1)
        if shorter is None:
            break
        history = shorter
        total = await measure(history)
    return history


# ---------------------------------------------------------------------------
# ChatStore
# ---------------------------------------------------------------------------


class _Live:
    """A chat held in memory while a reply is being written (or while its
    latest state hasn't reached the disk yet)."""

    __slots__ = ("chat", "refs")

    def __init__(self, chat: Chat):
        self.chat = chat
        self.refs = 0


class ChatStore:
    """Chats on disk: ``<dir>/<id>.json``, one file per chat.

    Public methods are synchronous and meant for the event-loop thread. The
    list of chats is kept in memory; a chat itself is read from its file when
    asked for (or served from memory while a reply is being written into it).
    """

    def __init__(self, dir: Path):
        self.dir = Path(dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._summaries: dict[str, ChatSummary] = {}
        self._live: dict[str, _Live] = {}
        self._generating: set[str] = set()
        self._deleted: set[str] = set()
        self._seq = itertools.count(1)
        self._latest: dict[str, int] = {}  # newest snapshot taken, per chat
        self._written: dict[str, int] = {}  # newest snapshot on disk, per chat (updated by worker threads)
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._delete_hooks: list[Callable[[str], None]] = []
        self._load_all()

    # -- public API ----------------------------------------------------------

    def list(self) -> list[ChatSummary]:
        """Summaries of all chats, most recently active first."""
        out: list[ChatSummary] = []
        for s in self._summaries.values():
            item = dict(s)
            item["generating"] = s["id"] in self._generating
            out.append(item)  # type: ignore[arg-type]
        out.sort(key=lambda s: (s.get("updatedAt", ""), s.get("id", "")), reverse=True)
        return out

    def get(self, chat_id: str) -> Chat:
        """A copy of the chat, including a reply in progress (``pending: True``).
        Raises NotFound."""
        _require_id(chat_id)
        if chat_id in self._deleted:
            raise NotFound(CHAT_NOT_FOUND)
        live = self._live.get(chat_id)
        chat = copy.deepcopy(live.chat) if live is not None else self._read(chat_id)
        chat["generating"] = chat_id in self._generating
        return chat

    async def get_async(self, chat_id: str) -> Chat:
        """Like get(), but a chat that isn't in memory is read and parsed in a worker thread, so
        a big chat (pictures are stored inline) doesn't stall the event loop."""
        _require_id(chat_id)
        if chat_id in self._deleted:
            raise NotFound(CHAT_NOT_FOUND)
        live = self._live.get(chat_id)
        if live is not None:
            chat = copy.deepcopy(live.chat)
        else:
            chat = await self._read_async(chat_id)
            live = self._live.get(chat_id)  # a send may have started while we were reading
            if live is not None:
                chat = copy.deepcopy(live.chat)
        if chat_id in self._deleted:
            raise NotFound(CHAT_NOT_FOUND)
        chat["generating"] = chat_id in self._generating
        return chat

    def create(self, title: str = "", system_prompt: str = "", *, project_id: str = "",
               tools: Optional[dict] = None, by: str = "", kind: str = "",
               thread: Optional[dict] = None, council: bool = False) -> Chat:
        """Create and save a new empty chat. ``project_id``: the project it belongs to ("" for
        none). ``tools``: its switches (``{"web": bool}``; only web search is stored). ``by``
        says who creates it ("pc" or a device id) and is recorded as ``systemPromptBy`` when
        there is a system prompt and as ``tools.webBy`` when there is a web switch."""
        title = self._check_title(title)
        system_prompt = self._check_prompt(system_prompt)
        _, _, _, project_id, web, by = self._check_edit(None, None, None, project_id or "", tools, by)
        while True:
            chat_id = new_chat_id()
            if chat_id not in self._summaries and chat_id not in self._deleted and not self._path(chat_id).exists():
                break
        now = now_iso()
        chat: Chat = {"id": chat_id, "title": title, "systemPrompt": system_prompt, "createdAt": now,
                      "updatedAt": now, "starred": False, "messages": []}
        if project_id:
            chat["projectId"] = project_id
        if web is not None:
            chat["tools"] = {"web": web, "webBy": by} if by else {"web": web}
        if system_prompt and by:
            chat["systemPromptBy"] = by
        if council is True:
            chat["council"] = True
        if kind in CHAT_KINDS and project_id:  # (Architect's own chats of a project: architect.threads)
            info = clean_thread(thread) if kind == "thread" else None
            if kind != "thread" or info is not None:
                chat["kind"] = kind
            if info is not None:
                chat["thread"] = info
        try:
            self.save(chat)
        except OSError as exc:
            self._summaries.pop(chat_id, None)
            raise _disk_error("save the new chat", exc) from exc
        result = copy.deepcopy(chat)
        result["generating"] = False
        return result

    def update(self, chat_id: str, title: Optional[str] = None, system_prompt: Optional[str] = None,
               starred: Optional[bool] = None, *, project_id: Optional[str] = None,
               tools: Optional[dict] = None, by: str = "", effort: Optional[str] = None,
               council: Optional[bool] = None) -> Chat:
        """Change the title, system prompt, star, project and/or switches; ``None`` leaves a
        field as it is (``project_id=""`` takes the chat out of its project; ``tools`` is
        ``{"web": bool}``). ``by`` says who makes the change ("pc" or a device id): a system
        prompt that really changes records it as ``systemPromptBy``, a web switch that really
        changes as ``tools.webBy``. ``effort``: the chat's thinking level (one of EFFORTS;
        "auto" removes it). ``council``: replies come from the council. Doesn't change ``updatedAt`` (that tracks conversation
        activity, which orders the chat list). Works while a reply is being
        written. Raises NotFound / UserError."""
        _require_id(chat_id)
        edit = self._check_edit(title, system_prompt, starred, project_id, tools, by)
        effort = check_effort(effort) if effort is not None else None
        _check_council(council)
        if chat_id in self._deleted:
            raise NotFound(CHAT_NOT_FOUND)
        live = self._live.get(chat_id)
        chat = live.chat if live is not None else self._read(chat_id)
        before = self._edit(chat, *edit, effort=effort, council=council)
        if before is not None:
            try:
                self.save(chat)
            except OSError as exc:
                self._restore(chat, before)
                self._refresh_summary(chat)
                raise _disk_error("save this chat", exc) from exc
        result = copy.deepcopy(chat) if live is not None else chat  # a chat read from disk is already ours
        result["generating"] = chat_id in self._generating
        return result

    async def update_async(self, chat_id: str, title: Optional[str] = None, system_prompt: Optional[str] = None,
                           starred: Optional[bool] = None, *, project_id: Optional[str] = None,
                           tools: Optional[dict] = None, by: str = "", effort: Optional[str] = None,
                           council: Optional[bool] = None) -> Chat:
        """Like update(), but reading and writing the chat's file happen in a worker thread.
        The chat is held in memory meanwhile, so a send or reply sees the same object."""
        _require_id(chat_id)
        edit = self._check_edit(title, system_prompt, starred, project_id, tools, by)
        effort = check_effort(effort) if effort is not None else None
        _check_council(council)
        chat = await self._attach_async(chat_id)
        try:
            before = self._edit(chat, *edit, effort=effort, council=council)
            if before is not None:
                try:
                    await self._save_checked_async(chat)
                except OSError as exc:
                    self._restore(chat, before)
                    self._refresh_summary(chat)
                    raise _disk_error("save this chat", exc) from exc
            result = copy.deepcopy(chat)
            result["generating"] = chat_id in self._generating
            return result
        finally:
            self._detach(chat_id)

    async def patch_async(self, chat_id: str, change: Callable[[Chat], bool]) -> Chat:
        """Change a chat in place and save it: ``change(chat)`` edits the chat (the one a reply
        being written sees too) and returns False when it changed nothing. It must not touch a
        reply that is being written. Returns a copy of the chat. This is how Architect's own parts
        (threads, reports) write to a chat; what a person may change goes through update().
        Raises NotFound, or UserError when the disk is full (the change is then undone)."""
        _require_id(chat_id)
        chat = await self._attach_async(chat_id)
        try:
            before = copy.deepcopy({k: v for k, v in chat.items() if k != "messages"})
            count = len(chat["messages"])
            if change(chat):
                try:
                    await self._save_checked_async(chat)
                except OSError as exc:
                    del chat["messages"][count:]
                    for key in [k for k in chat if k != "messages"]:
                        del chat[key]  # type: ignore[misc]
                    chat.update(before)  # type: ignore[typeddict-item]
                    self._refresh_summary(chat)
                    raise _disk_error("save this chat", exc) from exc
            result = copy.deepcopy(chat)
            result["generating"] = chat_id in self._generating
            return result
        finally:
            self._detach(chat_id)

    def ids_in_project(self, project_id: str) -> list[str]:
        """The ids of the chats that belong to this project (from the chat list in memory)."""
        if not valid_id(project_id):
            return []
        return sorted(cid for cid, summary in self._summaries.items() if summary.get("projectId") == project_id)

    def set_project(self, chat_ids: Iterable[str], project_id: str) -> list[str]:
        """Put these chats into a project, or take them out of theirs (``project_id=""``).
        Chats that are gone are skipped. Returns the ids of the chats that are now set as
        asked. Raises NotFound for a ``project_id`` that can't be one. Reads and writes chat
        files: see set_project_async for many chats."""
        self._check_edit(None, None, None, project_id, None, "")
        done: list[str] = []
        for chat_id in list(chat_ids):
            try:
                self.update(chat_id, project_id=project_id)
            except NotFound:
                continue
            done.append(chat_id)
        return done

    async def set_project_async(self, chat_ids: Iterable[str], project_id: str) -> list[str]:
        """set_project() with the file access in worker threads."""
        self._check_edit(None, None, None, project_id, None, "")
        done: list[str] = []
        for chat_id in list(chat_ids):
            try:
                await self.update_async(chat_id, project_id=project_id)
            except NotFound:
                continue
            done.append(chat_id)
        return done

    def delete(self, chat_id: str) -> None:
        """Delete the chat's file. A reply still being written into it is
        stopped (see ChatManager). Raises NotFound."""
        _require_id(chat_id)
        path = self._path(chat_id)
        if chat_id in self._deleted or not (chat_id in self._summaries or chat_id in self._live or path.exists()):
            raise NotFound(CHAT_NOT_FOUND)
        with self._io_lock(chat_id):
            self._deleted.add(chat_id)  # from now on no save of this chat reaches the disk
            try:
                _unlink(path)
            except OSError as exc:
                self._deleted.discard(chat_id)
                raise UserError(f"Architect couldn't delete this chat ({_reason(exc)}). Try again in a moment.",
                                500) from exc
        self._summaries.pop(chat_id, None)
        self._maybe_drop(chat_id)
        for hook in list(self._delete_hooks):
            try:
                hook(chat_id)
            except Exception:  # noqa: BLE001 - a hook must not break deleting
                log.exception("A chat delete hook failed")

    def save(self, chat: Chat) -> None:
        """Write ``chat`` to ``<dir>/<id>.json`` atomically (blocking) and update
        the chat list. A chat deleted meanwhile is not re-created. Raises Busy
        if a reply is being written into that chat and ``chat`` is a different
        copy (it would overwrite the reply); OSError if the disk write fails."""
        chat_id = _require_id(chat.get("id") if isinstance(chat, dict) else None)
        live = self._live.get(chat_id)
        if live is not None and live.chat is not chat:
            raise Busy()
        previous = self._latest.get(chat_id, 0)
        snap = self._prepare(chat)
        if snap is None:
            return
        try:
            self._write(chat_id, *snap)
        except BaseException:
            # The caller learns about the failure (and usually undoes its change),
            # so this snapshot doesn't count as "newer than the disk".
            if self._latest.get(chat_id) == snap[0]:
                self._latest[chat_id] = previous
            raise
        self._maybe_drop(chat_id)

    # -- internal API for ChatManager ---------------------------------------

    async def _save_async(self, chat: Chat) -> None:
        """Like save(), but the JSON encoding and the disk write run in a
        worker thread. The snapshot is taken now, on the caller's thread."""
        chat_id = _require_id(chat.get("id"))
        snap = self._prepare(chat)
        if snap is None:
            return
        await asyncio.to_thread(self._write, chat_id, *snap)
        self._maybe_drop(chat_id)

    async def _save_checked_async(self, chat: Chat) -> None:
        """save() with the encoding and the disk write in a worker thread (same rules: Busy for
        a stale copy of a chat being written into; OSError if the write fails)."""
        chat_id = _require_id(chat.get("id") if isinstance(chat, dict) else None)
        live = self._live.get(chat_id)
        if live is not None and live.chat is not chat:
            raise Busy()
        previous = self._latest.get(chat_id, 0)
        snap = self._prepare(chat)
        if snap is None:
            return
        try:
            await asyncio.to_thread(self._write, chat_id, *snap)
        except BaseException:
            if self._latest.get(chat_id) == snap[0]:
                self._latest[chat_id] = previous
            raise
        self._maybe_drop(chat_id)

    async def _attach_async(self, chat_id: str) -> Chat:
        """Like _attach(), but a chat that isn't in memory is read in a worker thread."""
        _require_id(chat_id)
        if chat_id in self._deleted:
            raise NotFound(CHAT_NOT_FOUND)
        if chat_id not in self._live:
            chat = await self._read_async(chat_id)
            if chat_id in self._deleted:
                raise NotFound(CHAT_NOT_FOUND)
            if chat_id not in self._live:  # nobody attached it while we were reading
                self._live[chat_id] = _Live(chat)
        live = self._live[chat_id]
        live.refs += 1
        return live.chat

    def _attach(self, chat_id: str) -> Chat:
        """The chat's in-memory object, kept in memory until _detach()."""
        _require_id(chat_id)
        if chat_id in self._deleted:
            raise NotFound(CHAT_NOT_FOUND)
        live = self._live.get(chat_id)
        if live is None:
            live = self._live[chat_id] = _Live(self._read(chat_id))
        live.refs += 1
        return live.chat

    def _detach(self, chat_id: str) -> None:
        live = self._live.get(chat_id)
        if live is not None:
            live.refs = max(0, live.refs - 1)
        self._maybe_drop(chat_id)

    def _set_generating(self, chat_id: str, on: bool) -> None:
        if on:
            self._generating.add(chat_id)
        else:
            self._generating.discard(chat_id)

    def _is_deleted(self, chat_id: str) -> bool:
        return chat_id in self._deleted

    def _exists(self, chat_id: str) -> bool:
        return valid_id(chat_id) and chat_id not in self._deleted and (
            chat_id in self._summaries or chat_id in self._live or self._path(chat_id).exists())

    def _add_delete_hook(self, hook: Callable[[str], None]) -> None:
        self._delete_hooks.append(hook)

    def _refresh_summary(self, chat: Chat) -> None:
        """Re-derive a chat's summary (after rolling back a change that failed to save)."""
        if chat["id"] not in self._deleted:
            self._summaries[chat["id"]] = _summary(chat)

    # -- internals -----------------------------------------------------------

    def _path(self, chat_id: str) -> Path:
        return self.dir / f"{_require_id(chat_id)}.json"

    def _io_lock(self, chat_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._locks.get(chat_id)
            if lock is None:
                lock = self._locks[chat_id] = threading.Lock()
            return lock

    @staticmethod
    def _check_title(title: Any) -> str:
        if not isinstance(title, str):
            raise UserError("The chat title must be text.")
        title = _clean_text(_one_line(title))
        if len(title) > MAX_TITLE:
            raise UserError(f"The chat title is too long (the limit is {MAX_TITLE} characters).")
        return title

    @classmethod
    def _check_edit(cls, title: Any, system_prompt: Any, starred: Any, project_id: Any, tools: Any,
                    by: Any) -> tuple[Optional[str], Optional[str], Optional[bool], Optional[str], Optional[bool], str]:
        """Check the fields of a create or an update (None: not given). Returns them tidy:
        (title, system prompt, starred, project id, web switch, by)."""
        if title is not None:
            title = cls._check_title(title)
        if system_prompt is not None:
            system_prompt = cls._check_prompt(system_prompt)
        if starred is not None and not isinstance(starred, bool):
            raise UserError("“starred” must be true or false.")
        if project_id is not None and project_id != "" and not valid_id(project_id):
            raise NotFound(MSG_PROJECT_GONE)
        web: Optional[bool] = None
        if tools is not None:
            if not isinstance(tools, dict):
                raise UserError("“tools” must be an object.")
            if tools.get("web") is not None:
                if not isinstance(tools["web"], bool):
                    raise UserError("“tools.web” must be true or false.")
                web = tools["web"]
        return title, system_prompt, starred, project_id, web, (by[:MAX_VIA] if isinstance(by, str) else "")

    @staticmethod
    def _edit(chat: Chat, title: Optional[str], system_prompt: Optional[str], starred: Optional[bool],
              project_id: Optional[str], web: Optional[bool], by: str, *,
              effort: Optional[str] = None, council: Optional[bool] = None) -> Optional[dict]:
        """Apply checked changes to ``chat``. Returns what it held before (for _restore) when
        something changed, else None."""
        before = {key: copy.deepcopy(chat[key]) for key in _EDIT_KEYS if key in chat}  # type: ignore[literal-required]
        if title is not None:
            chat["title"] = title
        if system_prompt is not None and system_prompt != chat.get("systemPrompt"):
            chat["systemPrompt"] = system_prompt
            if by:
                chat["systemPromptBy"] = by
            else:  # changed, and nobody says by whom: "not known"
                chat.pop("systemPromptBy", None)  # type: ignore[misc]
        if starred is not None:
            chat["starred"] = starred
        if project_id is not None:
            if project_id != (chat.get("projectId") or ""):
                # A project's own chat or thread that leaves its project is an ordinary chat.
                chat.pop("kind", None)  # type: ignore[misc]
                chat.pop("thread", None)  # type: ignore[misc]
            if project_id:
                chat["projectId"] = project_id
            else:
                chat.pop("projectId", None)  # type: ignore[misc]
        if web is not None:
            switches = chat.get("tools") if isinstance(chat.get("tools"), dict) else None
            if (switches is not None and switches.get("web") is True) != web:
                switches = dict(switches or {})
                switches["web"] = web
                if by:
                    switches["webBy"] = by
                else:
                    switches.pop("webBy", None)
                chat["tools"] = switches  # type: ignore[typeddict-item]
        if effort is not None:
            _set_effort(chat, effort)  # type: ignore[arg-type]
        if council is True:
            chat["council"] = True
        elif council is False:
            chat.pop("council", None)  # type: ignore[misc]
        after = {key: chat[key] for key in _EDIT_KEYS if key in chat}  # type: ignore[literal-required]
        return before if after != before else None

    @staticmethod
    def _restore(chat: Chat, before: dict) -> None:
        for key in _EDIT_KEYS:
            if key in before:
                chat[key] = before[key]  # type: ignore[literal-required]
            else:
                chat.pop(key, None)  # type: ignore[misc]

    @staticmethod
    def _check_prompt(prompt: Any) -> str:
        if not isinstance(prompt, str):
            raise UserError("The system prompt must be text.")
        if len(prompt) > MAX_SYSTEM_PROMPT:
            raise UserError(f"The system prompt is too long (the limit is {MAX_SYSTEM_PROMPT:,} characters).")
        return _clean_text(prompt)

    def _load_file(self, chat_id: str) -> Chat:
        """Read and parse a chat file (any thread; changes no state). Raises NotFound/UserError."""
        path = self._path(chat_id)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise NotFound(CHAT_NOT_FOUND) from None
        except OSError as exc:
            raise UserError(f"Architect couldn't open this chat ({_reason(exc)}). Try again in a moment.", 500) from exc
        try:
            return _clean_chat(json.loads(text), chat_id)
        except ValueError:
            log.warning("Chat file %s is damaged", path)
            raise UserError("This chat's file on the PC is damaged, so it can't be opened.", 500) from None

    def _read(self, chat_id: str) -> Chat:
        try:
            chat = self._load_file(chat_id)
        except NotFound:
            self._summaries.pop(chat_id, None)
            raise
        self._summaries[chat_id] = _summary(chat)
        return chat

    async def _read_async(self, chat_id: str) -> Chat:
        """_read() with the file access and JSON parsing in a worker thread."""
        try:
            chat = await asyncio.to_thread(self._load_file, chat_id)
        except NotFound:
            if chat_id not in self._live:
                self._summaries.pop(chat_id, None)
            raise
        if chat_id not in self._deleted and chat_id not in self._live:
            self._summaries[chat_id] = _summary(chat)
        return chat

    def _prepare(self, chat: Chat) -> Optional[tuple[int, Chat]]:
        """Snapshot a chat for writing: (sequence number, clean copy), and
        refresh its summary. None if the chat was deleted."""
        chat_id = chat["id"]
        if chat_id in self._deleted:
            log.debug("Not saving chat %s: it was deleted", chat_id)
            return None
        record = _clean_chat(chat, chat_id)
        seq = next(self._seq)
        self._latest[chat_id] = seq
        self._summaries[chat_id] = _summary(record)
        return seq, record

    def _write(self, chat_id: str, seq: int, record: Chat) -> None:
        """Write a snapshot unless a newer one is already on disk (any thread)."""
        data = _encode(record)
        with self._io_lock(chat_id):
            if chat_id in self._deleted or seq <= self._written.get(chat_id, 0):
                return
            write_bytes_atomic(self._path(chat_id), data)
            self._written[chat_id] = seq

    def _maybe_drop(self, chat_id: str) -> None:
        """Forget the in-memory copy once nobody uses it and the disk is current."""
        live = self._live.get(chat_id)
        if live is None or live.refs > 0:
            return
        if chat_id in self._deleted or self._written.get(chat_id, 0) >= self._latest.get(chat_id, 0):
            del self._live[chat_id]

    def _load_all(self) -> None:
        """Build the chat list and recover replies interrupted by a crash."""
        try:
            entries = sorted(self.dir.iterdir())
        except OSError as exc:
            log.error("Can't read the chats folder %s: %s", self.dir, exc)
            return
        now = time.time()
        for path in entries:
            name = path.name
            if name.startswith(".") and ".json.tmp-" in name:
                try:  # a save interrupted by a crash; the real file is intact
                    if now - path.stat().st_mtime > STALE_TEMP_SECONDS:
                        path.unlink()
                except OSError:
                    pass
                continue
            if path.suffix != ".json" or not valid_id(path.stem):
                continue
            try:
                chat = _clean_chat(json.loads(path.read_text(encoding="utf-8")), path.stem)
            except (OSError, ValueError) as exc:
                log.warning("Skipping chat file %s: %s", path, exc)
                continue
            if _recover_pending(chat):
                log.info("Marked an interrupted reply in chat %s", path.stem)
                try:
                    snap = self._prepare(chat)
                    if snap is not None:
                        self._write(path.stem, *snap)
                except OSError as exc:
                    log.warning("Couldn't save recovered chat %s: %s", path, exc)
            self._summaries[path.stem] = _summary(chat)


# ---------------------------------------------------------------------------
# ChatManager
# ---------------------------------------------------------------------------


_RESYNC: Any = object()  # queue marker: "your deltas were dropped, send a fresh snapshot"


class _Subscriber:
    """One stream() reader: a bounded queue. If it fills up, the backlog is
    dropped and replaced by a single resync marker, and further deltas are
    skipped until the reader takes the marker (and gets a fresh snapshot)."""

    __slots__ = ("queue", "resync")

    def __init__(self, size: int):
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=max(1, int(size)))
        self.resync = False

    def _clear(self) -> None:
        while True:
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    def push(self, event: StreamEvent) -> None:
        if self.resync:
            return
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            self._clear()
            self.queue.put_nowait(_RESYNC)
            self.resync = True

    def push_final(self, event: StreamEvent) -> None:
        # done/error carry the whole message, so they can replace any backlog
        if self.resync or self.queue.full():
            self._clear()
            self.resync = False
        self.queue.put_nowait(event)


class _Generation:
    """A reply being written into one chat. It is also the ``StepSink`` of the tool loop:
    ``on_delta``, ``step`` and ``notice`` write to the one message and tell the readers."""

    def __init__(self, chat: Chat, message: Message, *, from_pc: bool = False, force: str = "",
                 effort: str = "auto"):
        self.chat_id: str = chat["id"]
        self.chat = chat
        self.message = message
        self.from_pc = from_pc  # the reply was asked for at the PC itself
        self.force = force  # "" or the tool the first step must call
        self.effort = effort  # the thinking level of this reply (EFFORTS)
        self.choices: Optional[list[str]] = None  # the levels the model offers; None: no thinking control
        self.no_model = False  # the reply failed because no model could be loaded (waiting messages go)
        self.run_id = uuid.uuid4().hex[:12]  # new for every reply (names its screenshots)
        self.outside = False  # the reply has tools, or outside text in its context (see _seal_reply)
        self._last_n = 0  # the highest source number handed out in this reply
        self.subscribers: set[_Subscriber] = set()
        self.task: Optional[asyncio.Task] = None
        self.saver: Optional[asyncio.Task] = None
        self.stop_reason = ""  # "" | "stopped" | "shutdown" | "deleted"
        self.started = False  # the reply task has begun to run (only then can it be cancelled, see end())
        self.finishing = False
        self.dirty = False
        self.t_start = time.monotonic()
        self.t_reasoning: Optional[float] = None
        self.t_content: Optional[float] = None
        self._council_sent = 0.0  # when a council member's answer last went to the readers

    def end(self, reason: str) -> None:
        """Ask the reply to end now (``reason``: "stopped", "shutdown" or "deleted"; the first
        one given wins). It always ends through ChatManager._finish, which saves the reply and
        frees the chat.

        A task that is cancelled before it ran its first step never enters its coroutine, so a
        reply that hasn't begun yet is not cancelled: it sees the reason as soon as it starts."""
        self.stop_reason = self.stop_reason or reason
        if self.task is not None and self.started:
            self.task.cancel()

    def on_delta(self, content: Any, reasoning: Any) -> None:
        """Completer callback: add new text and tell every subscriber. Never
        raises and never waits, so a slow reader can't slow the reply down."""
        if self.finishing:
            return
        c = content if isinstance(content, str) else ""
        r = reasoning if isinstance(reasoning, str) else ""
        if not c and not r:
            return
        now = time.monotonic()
        msg = self.message
        if r:
            msg["reasoning"] = msg.get("reasoning", "") + r
            if self.t_reasoning is None:
                self.t_reasoning = now
        if c:
            msg["content"] = msg.get("content", "") + c
            if self.t_content is None:
                self.t_content = now
        self.dirty = True
        event: StreamEvent = {"type": "delta", "messageId": msg["id"], "content": c, "reasoning": r}
        for sub in list(self.subscribers):
            sub.push(event)

    def step(self, step: Step, sources: Sequence[Source] = ()) -> None:
        """Insert a step, or replace the one with the same id, and tell every subscriber
        (a ``step`` event). ``sources`` are new sources of the reply, or changed ones (same
        ``n``). A new step is given ``at``: where in the thinking text it began."""
        if self.finishing or not isinstance(step, dict) or not isinstance(step.get("id"), str):
            return
        msg = self.message
        steps = msg.setdefault("steps", [])
        item: Step = copy.deepcopy(dict(step))  # type: ignore[assignment]
        for i, old in enumerate(steps):
            if old.get("id") == item["id"]:
                item["at"] = old.get("at", 0)
                steps[i] = item
                break
        else:
            if len(steps) >= MAX_STEPS:
                return
            item["at"] = len(msg.get("reasoning") or "")
            steps.append(item)
        changed = self.add_sources(sources)
        self.dirty = True
        for sub in list(self.subscribers):
            event: StreamEvent = {"type": "step", "messageId": msg["id"], "step": copy.deepcopy(item)}
            if changed:
                event["sources"] = copy.deepcopy(changed)
            sub.push(event)

    def add_sources(self, sources: Iterable[Source]) -> list[Source]:
        """Add sources to the reply; one whose number the reply already has replaces the old
        entry. Returns copies of those that were added or replaced."""
        changed: list[Source] = []
        if self.finishing:
            return changed
        have = self.message.get("sources") or []
        for source in sources or ():
            n = source.get("n") if isinstance(source, dict) else None
            if isinstance(n, bool) or not isinstance(n, int) or n < 1:
                continue
            item: Source = copy.deepcopy(dict(source))  # type: ignore[assignment]
            at = next((i for i, old in enumerate(have) if old.get("n") == n), None)
            if at is not None:
                have[at] = item
            elif len(have) < MAX_SOURCES:
                have.append(item)
            else:
                continue
            self._last_n = max(self._last_n, n)
            changed.append(copy.deepcopy(item))
        if changed:
            self.message["sources"] = have
            self.dirty = True
        return changed

    def council(self, at: Optional[int] = None) -> None:
        """Tell the readers about the council (``Message.council``): all of it, or (``at``) how
        that member's answer is growing, at most every ``council.EVENT_SECONDS``."""
        if self.finishing:
            return
        answers = self.message.get("council")
        if not isinstance(answers, list):
            return
        self.dirty = True
        now = time.monotonic()
        if at is not None:
            if now - self._council_sent < council_mod.EVENT_SECONDS or not 0 <= at < len(answers):
                return
            event: StreamEvent = {"type": "council", "messageId": self.message["id"], "at": at,
                                  "answer": copy.deepcopy(answers[at])}
        else:
            event = {"type": "council", "messageId": self.message["id"], "council": copy.deepcopy(answers)}
        self._council_sent = now
        for sub in list(self.subscribers):
            sub.push(event)

    def next_n(self) -> int:
        """The next free source number of this reply (numbers start at 1 in every reply)."""
        self._last_n += 1
        return self._last_n

    def notice(self, text: str) -> None:
        """Add a quiet line that is shown under the reply (at most MAX_NOTICES, each once)."""
        if self.finishing or not isinstance(text, str) or not text.strip():
            return
        text = _one_line(text)[:MAX_NOTICE_CHARS]
        notices = self.message.setdefault("notices", [])
        if text not in notices and len(notices) < MAX_NOTICES:
            notices.append(text)
            self.dirty = True


def _snapshot(message: Message, chat: Optional[Chat] = None) -> StreamEvent:
    event: StreamEvent = {"type": "snapshot", "messageId": message["id"],
                          "message": light_message(copy.deepcopy(message))}
    if chat is not None and chat.get("queue"):
        event["queue"] = chat_queue(chat)  # (absent: nothing waits)
    return event


# The waiting message that is being sent right now (chat id, message id), set by the code that
# hands it over (_send_next, queue_send_now) for the send() it awaits, which may go through the
# app: send() then takes it out of the queue in the same save that adds it to the chat, so a
# message is never lost between the two, and only that send() may start while it is handed over.
_HANDING: contextvars.ContextVar[Optional[tuple[str, str]]] = contextvars.ContextVar("architect_handing", default=None)


class ChatManager:
    """Sends messages and writes replies in the background.

    Each reply is written by its own asyncio Task, independent of whoever asked
    for it; ``stream()`` lets any number of readers follow it. Call
    ``shutdown()`` before the event loop ends so partial replies are saved.
    """

    def __init__(self, store: ChatStore, complete: Completer,
                 current_model: Callable[[], tuple[str, str]],
                 ensure_loaded: Callable[[], Awaitable[None]], *,
                 sees_pictures: Optional[Callable[[str], bool]] = None,
                 tools: Optional[ToolProvider] = None,
                 control_tags: Optional[Callable[[str], Collection[str]]] = None,
                 load_epoch: Optional[Callable[[], int]] = None,
                 effort: Optional[Callable[[str, str], Awaitable[Optional[tuple[dict, list[str]]]]]] = None,
                 sender: Optional[Callable[[str, QueuedMessage], Awaitable[tuple[Message, str]]]] = None,
                 blocked: Optional[Callable[[], bool]] = None,
                 sealer: Optional[Callable[[Chat, Message], Awaitable[None]]] = None,
                 on_start: Optional[Callable[[str], None]] = None,
                 on_done: Optional[Callable[[str, Message, str], None]] = None,
                 on_feedback: Optional[Callable[[str, str], None]] = None,
                 council: Optional[council_mod.Council] = None):
        """``sees_pictures(model_id)``: whether that model can read pictures (None: every model
        can). A model that can't is sent the pictures of the newest message only (so the user
        hears that it can't read them); pictures from earlier in the chat are left out.

        ``tools``: decides for every reply which tools and which extra prompt text it gets
        (None: none, replies are written exactly as without this parameter).
        ``control_tags(model_id)``: the control tags of that model's chat template
        (``ModelCaps.control_tags``), used to make earlier replies that quote outside text
        harmless before they are sent again. ``load_epoch()``: a number that changes every
        time the current model becomes "loaded" (also when it wakes up), so a reply with
        several steps notices that its model was loaded again in between (its context size may
        have changed). Without it, only a reload the reply had to wait for is noticed.

        ``effort(model_id, level)``: how a reply at that thinking level is asked for: ``(request
        fields, the levels the model offers)``, or None when the model has no thinking control
        (it can't think, or that isn't known). The fields go with every request of the reply,
        the steps of a tool run included. None: nothing is sent for any level.

        The queue (messages typed while a reply is being written, see queue_add()):
        ``sender(chat_id, item)`` sends a waiting message the way the app sends one (its checks
        included) and returns what send() returns; None: send(). ``blocked()``: True while
        waiting messages must not go out by themselves (screen control is running, so every
        send would be refused); they then go out as soon as it is False again.

        What other parts hang on a reply (Architect 2.1): ``sealer(chat, message)`` is awaited when
        a reply has ended, before it is saved, and may add to the message (the artifacts in its
        text are kept there); ``on_start(chat_id)`` is called when a reply starts and
        ``on_done(chat_id, message, error)`` after its last event went out (``message`` is a
        copy; ``error`` is "" for a reply that ended well). Neither may raise or take long.

        ``council`` (Architect 0.2): what a reply in a chat with the council switched on needs
        from the app (``architect.council.Council``); None: such chats get ordinary replies."""
        self._store = store
        self._complete = complete
        self._current_model = current_model
        self._ensure_loaded = ensure_loaded
        self._sees_pictures = sees_pictures
        self._tools = tools
        self._control_tags = control_tags
        self._load_epoch = load_epoch
        self._effort = effort
        self._sender = sender
        self._blocked = blocked
        self._sealer = sealer
        self._on_start = on_start
        self._on_done = on_done
        self._on_feedback = on_feedback  # (chat_id, "a thumbs down (Too long)"): the person rated a reply
        self._council = council
        self._gens: dict[str, _Generation] = {}
        self._sending_now: set[str] = set()  # chats whose "Send now" is under way (no automatic send)
        self._handing: set[str] = set()  # chats whose waiting message is being sent (see _HANDING)
        self._waiters: dict[str, asyncio.Task] = {}  # chats whose next waiting message waits for blocked()
        self._starting: set[str] = set()  # chats whose send/regenerate is saving before its reply starts
        self._start_done: dict[str, asyncio.Event] = {}  # set when that send/regenerate has returned or failed
        self._saves: set[asyncio.Task] = set()
        self._closing = False
        store._add_delete_hook(self._on_chat_deleted)

    # -- public API ----------------------------------------------------------

    async def send(self, chat_id: str, content: str, images: Optional[list[str]] = None, *,
                   from_pc: bool = False, via: str = "", force: str = "",
                   effort: Optional[str] = None, spoken: bool = False) -> tuple[Message, str]:
        """Add a user message and start writing the reply in the background.

        ``from_pc``: the message was sent at the PC itself. ``via`` says where from ("pc" or a
        device id) and is stored on the user message. ``force``: "" or the name of the tool
        the reply's first step must call. All three are for the tool provider. ``effort``: the
        thinking level (EFFORTS); it becomes the chat's level. None: the chat's own level.
        ``spoken``: said aloud in a voice conversation; stored on the message, and the reply is
        asked to be short and easy to listen to (``SPOKEN_GUIDE``).

        Returns ``(user_message, assistant_message_id)`` once both are saved.
        Raises NotFound, Busy (a reply is already being written in this chat)
        or UserError (empty message, bad pictures, disk full, shutting down)."""
        self._check_open()
        _require_id(chat_id)
        self._check_free(chat_id)
        if effort is not None:
            effort = check_effort(effort)
        content, clean_images = await self._check_message(content, images)

        self._check_open()
        self._check_free(chat_id)
        # Reading a big chat from disk and saving it run in worker threads; the chat is marked
        # as starting meanwhile, so two concurrent sends can't both pass the Busy check.
        self._begin_start(chat_id)
        try:
            chat = await self._store._attach_async(chat_id)
            try:
                self._check_open()
                now = now_iso()
                user: Message = {"id": new_message_id(), "role": "user", "content": content, "createdAt": now}
                if clean_images:
                    user["images"] = clean_images
                if isinstance(via, str) and via:
                    user["via"] = via[:MAX_VIA]
                if spoken is True:
                    user["spoken"] = True
                level = chat_effort(chat) if effort is None else effort
                pending = self._new_reply(now, level)
                before = (chat["title"], chat["updatedAt"], len(chat["messages"]))
                old_effort = chat.get("effort")
                _set_effort(chat, level)  # type: ignore[arg-type]
                chat["messages"].extend([user, pending])
                if not chat["title"].strip():
                    first = next((m.get("content", "") for m in chat["messages"]
                                  if m.get("role") == "user" and (m.get("content") or "").strip()), "")
                    chat["title"] = make_title(first) or ("Image" if clean_images else "")
                chat["updatedAt"] = now
                handing = _HANDING.get()
                old_queue = chat.get("queue")
                if handing is not None and handing[0] == chat_id and old_queue:
                    rest = [q for q in old_queue if q.get("id") != handing[1]]
                    if rest:
                        chat["queue"] = rest
                    else:
                        chat.pop("queue", None)
                try:
                    await self._save_or_rollback_async(chat, before)
                except BaseException:
                    _set_effort(chat, old_effort or "auto")  # type: ignore[arg-type]
                    if old_queue is not None:
                        chat["queue"] = old_queue
                    raise
                await self._start_after_save(chat, pending, from_pc=from_pc, force=force, effort=level)
            except BaseException:
                self._store._detach(chat_id)
                raise
        finally:
            self._end_start(chat_id)
        return copy.deepcopy(user), pending["id"]

    def _begin_start(self, chat_id: str) -> None:
        self._starting.add(chat_id)
        self._start_done[chat_id] = asyncio.Event()

    def _end_start(self, chat_id: str) -> None:
        self._starting.discard(chat_id)
        done = self._start_done.pop(chat_id, None)
        if done is not None:
            done.set()  # wakes a stop() that waited for the reply to start

    async def regenerate(self, chat_id: str, *, from_pc: bool = False, via: str = "", force: str = "",
                         effort: Optional[str] = None, message_id: str = "") -> str:
        """Write a reply again. Returns the new reply's id.

        Without ``message_id``: the last reply. With it: that reply, wherever it is (Claude's
        "Retry" on an older reply). The reply written before, and everything after it, is kept
        as another version (the arrows under the reply switch back), unless it has no text (a
        failed reply simply goes). When the person gave it a thumbs down, the new reply is told
        what they said (``RETRY_GUIDE``).
        ``from_pc``, ``force`` and ``effort`` as in send() (so "try again with less thinking" is
        one request). ``via`` is accepted for symmetry and changes nothing: the user message
        keeps the ``via`` it was sent with.
        Raises NotFound, Busy or UserError (nothing to answer)."""
        self._check_open()
        _require_id(chat_id)
        if effort is not None:
            effort = check_effort(effort)
        self._check_free(chat_id)
        self._begin_start(chat_id)
        try:
            chat = await self._store._attach_async(chat_id)
            try:
                self._check_open()
                msgs = chat["messages"]
                before = (chat["title"], chat["updatedAt"], len(msgs))
                cut = len(msgs)
                while cut and msgs[cut - 1].get("role") == "assistant":
                    cut -= 1
                if message_id:
                    at = _message_index(chat, message_id, role="assistant")
                    if at < cut:  # (an older reply: the chat branches there)
                        _require_editable(chat)
                    cut = at
                if not any(m.get("role") == "user" for m in msgs[:cut]):
                    raise UserError(NOTHING_TO_ANSWER)
                removed = msgs[cut:]
                versions: Optional[list] = None
                note = ""
                if removed:
                    if any((m.get("content") or "").strip() for m in removed):
                        versions = _versions_here(msgs, cut)
                    elif has_versions(removed[0]):  # (a failed reply goes; its earlier versions stay)
                        head = removed[0]
                        versions = [v for k, v in enumerate(head["alts"]) if k != head["alt"]]
                    first = removed[0]
                    if first.get("role") == "assistant" and (first.get("reaction") or {}).get("value") == "down":
                        note = reaction_text(first["reaction"])
                now = now_iso()
                level = chat_effort(chat) if effort is None else effort
                pending = self._new_reply(now, level)
                if versions:
                    pending = _with_versions(pending, [*versions, None])  # type: ignore[assignment]
                if note:
                    pending["retryNote"] = note  # type: ignore[typeddict-unknown-key]
                msgs[cut:] = [pending]
                chat["updatedAt"] = now
                old_effort = chat.get("effort")
                _set_effort(chat, level)  # type: ignore[arg-type]
                try:
                    await self._save_or_rollback_async(chat, (before[0], before[1], cut))
                except BaseException:
                    msgs[cut:] = removed
                    _set_effort(chat, old_effort or "auto")  # type: ignore[arg-type]
                    self._store._refresh_summary(chat)
                    raise
                await self._start_after_save(chat, pending, from_pc=from_pc, force=force, effort=level)
            except BaseException:
                self._store._detach(chat_id)
                raise
        finally:
            self._end_start(chat_id)
        return pending["id"]

    # -- message actions (Architect 2.2): edit, delete, versions, reactions ---------------------
    #
    # As in Claude: editing a message of yours sends it again and Architect answers it again; what
    # was there before (the old message, its reply and everything after) stays as another
    # version, and arrows under the message switch between versions. Retry does the same for a
    # reply. Deleting a message of yours takes Architect's reply to it too. Architect's own chats of a
    # project (the project chat and its threads) can't be edited or have messages deleted: they
    # are a record of what Architect did. A thumbs up or down can be given everywhere.

    async def edit_message(self, chat_id: str, message_id: str, content: str, *, from_pc: bool = False,
                           via: str = "", force: str = "", effort: Optional[str] = None) -> tuple[Message, str]:
        """Change one of the person's messages and answer it again. Returns ``(the new message,
        the new reply's id)`` like send(). The message keeps its pictures."""
        self._check_open()
        _require_id(chat_id)
        if effort is not None:
            effort = check_effort(effort)
        self._check_free(chat_id)
        if not isinstance(content, str):
            raise UserError("The message must be text.")
        if len(content) > MAX_CONTENT:
            raise UserError(f"This message is too long (the limit is {MAX_CONTENT:,} characters). "
                            "Try sending it in parts.")
        content = _clean_text(content)
        self._begin_start(chat_id)
        try:
            chat = await self._store._attach_async(chat_id)
            try:
                self._check_open()
                _require_editable(chat)
                msgs = chat["messages"]
                i = _message_index(chat, message_id, role="user")
                old = msgs[i]
                if not content.strip() and not old.get("images"):
                    raise UserError("Type a message first.", 400)
                before = (chat["title"], chat["updatedAt"], len(msgs))
                removed = msgs[i:]
                now = now_iso()
                user: Message = {"id": new_message_id(), "role": "user", "content": content, "createdAt": now}
                if old.get("images"):
                    user["images"] = list(old["images"])
                if isinstance(via, str) and via:
                    user["via"] = via[:MAX_VIA]
                user = _with_versions(user, [*_versions_here(msgs, i), None])  # type: ignore[assignment]
                level = chat_effort(chat) if effort is None else effort
                pending = self._new_reply(now, level)
                msgs[i:] = [user, pending]
                chat["updatedAt"] = now
                old_effort = chat.get("effort")
                _set_effort(chat, level)  # type: ignore[arg-type]
                try:
                    await self._save_or_rollback_async(chat, (before[0], before[1], i))
                except BaseException:
                    msgs[i:] = removed
                    _set_effort(chat, old_effort or "auto")  # type: ignore[arg-type]
                    self._store._refresh_summary(chat)
                    raise
                await self._start_after_save(chat, pending, from_pc=from_pc, force=force, effort=level)
            except BaseException:
                self._store._detach(chat_id)
                raise
        finally:
            self._end_start(chat_id)
        return light_message(copy.deepcopy(user)), pending["id"]

    async def delete_message(self, chat_id: str, message_id: str) -> Chat:
        """Delete a message: one of the person's goes with Architect's reply to it. Where the
        message has other versions, only the one shown goes, and the version before it is shown
        again. Returns the chat (``light_chat``)."""
        def change(chat: Chat) -> bool:
            _require_editable(chat)
            msgs = chat["messages"]
            i = _message_index(chat, message_id)
            if has_versions(msgs[i]):
                head = msgs[i]
                versions = list(head["alts"])
                shown = head["alt"]
                del versions[shown]
                k = max(0, shown - 1)
                if len(versions) == 1:
                    msgs[i:] = versions[0]
                else:
                    _show_version(msgs, i, versions, k)
                return True
            end = i + 1
            if msgs[i].get("role") == "user":
                while end < len(msgs) and msgs[end].get("role") == "assistant":
                    end += 1
            del msgs[i:end]
            return True

        return await self._change_messages(chat_id, change, touch=True)

    async def show_version(self, chat_id: str, message_id: str, version: int) -> Chat:
        """Show version ``version`` (from 0) of the place in the chat where ``message_id`` is."""
        def change(chat: Chat) -> bool:
            _require_editable(chat)
            msgs = chat["messages"]
            i = _message_index(chat, message_id)
            head = msgs[i]
            if not has_versions(head) or isinstance(version, bool) or not isinstance(version, int) \
                    or not 0 <= version < len(head["alts"]):
                raise UserError("That version doesn't exist any more.", 404)
            if version == head["alt"]:
                return False
            _show_version(msgs, i, _versions_here(msgs, i), version)
            return True

        return await self._change_messages(chat_id, change, touch=False)

    async def react(self, chat_id: str, message_id: str, reaction: Optional[dict]) -> Message:
        """Give a reply a thumbs up or down (``reaction``: value "up" or "down", with reasons and a
        note), or take it back (None). Returns the reply. ``on_feedback(chat_id, text)`` is told
        about a new one."""
        _require_id(chat_id)
        clean = clean_reaction(reaction) if reaction is not None else None
        if reaction is not None and clean is None:
            raise UserError("“value” must be “up” or “down”.", 400)
        chat = await self._store._attach_async(chat_id)
        try:
            i = _message_index(chat, message_id, role="assistant")
            msg = chat["messages"][i]
            if msg.get("pending"):
                raise UserError("Wait until Architect has finished this reply.", 409)
            old = msg.get("reaction")
            if clean is None:
                msg.pop("reaction", None)
            else:
                clean["at"] = now_iso()
                msg["reaction"] = clean  # type: ignore[typeddict-unknown-key]
            try:
                await self._store._save_checked_async(chat)
            except OSError as exc:
                if old is None:
                    msg.pop("reaction", None)
                else:
                    msg["reaction"] = old  # type: ignore[typeddict-unknown-key]
                raise _disk_error("save this chat", exc) from exc
            result = light_message(copy.deepcopy(msg))
        finally:
            self._store._detach(chat_id)
        if clean is not None and self._on_feedback is not None:
            said = reaction_text(clean)
            if clean["value"] == "down" or clean.get("note"):
                try:
                    self._on_feedback(chat_id, said)
                except Exception:  # noqa: BLE001
                    log.exception("on_feedback failed for chat %s", chat_id)
        return result

    async def _change_messages(self, chat_id: str, change: Callable[[Chat], bool], *, touch: bool) -> Chat:
        """Change the messages of a chat with no reply being written, and save. ``touch``: the
        chat moves up the list (its ``updatedAt`` changes) — for a change of what was said."""
        self._check_open()
        _require_id(chat_id)
        self._check_free(chat_id)
        self._begin_start(chat_id)
        try:
            chat = await self._store._attach_async(chat_id)
            try:
                old = list(chat["messages"])
                old_updated = chat["updatedAt"]
                if change(chat):
                    chat["updatedAt"] = now_iso() if touch else _later(old_updated)
                    try:
                        await self._store._save_checked_async(chat)
                    except OSError as exc:
                        chat["messages"][:] = old
                        chat["updatedAt"] = old_updated
                        self._store._refresh_summary(chat)
                        raise _disk_error("save this chat", exc) from exc
                result = copy.deepcopy(chat)
            finally:
                self._store._detach(chat_id)
        finally:
            self._end_start(chat_id)
        result["generating"] = False
        return light_chat(result)

    async def stop(self, chat_id: str) -> None:
        """Stop the reply being written in this chat, keeping what was written
        (``error: "Stopped"``), and wait until it is saved. Does nothing if no
        reply is being written. Raises NotFound for an unknown chat.

        A send or retry that is still saving its messages (the reply hasn't started yet) is
        waited for, and its reply is stopped as soon as it starts: a Stop pressed right after
        Send must not be lost."""
        _require_id(chat_id)
        starting = self._start_done.get(chat_id)
        if starting is not None:
            await starting.wait()
        gen = self._gens.get(chat_id)
        if gen is None:
            if not self._store._exists(chat_id):
                raise NotFound(CHAT_NOT_FOUND)
            return
        gen.end("stopped")
        if gen.task is not None:
            await asyncio.wait({gen.task})  # not `await task`: that would pass our own cancellation on

    def stream(self, chat_id: str) -> AsyncIterator[StreamEvent]:
        """Follow a chat's reply: ``snapshot`` (or ``idle`` with the last reply
        when nothing is being written), then ``delta``s, then ``done`` or
        ``error``; then the iterator ends. Safe to abandon and re-open at any
        time. Raises NotFound (when iterated) for an unknown chat."""
        return self._stream(chat_id)

    def stop_soon(self, chat_id: str, notice: str = "") -> None:
        """Stop the reply being written in this chat without waiting for it (on the event loop;
        screen control stopped on the PC). ``notice`` is added under the reply first. Nothing
        happens when no reply is being written."""
        gen = self._gens.get(chat_id)
        if gen is None or gen.finishing:
            return
        gen.notice(notice)
        gen.end("stopped")

    def generating(self, chat_id: str) -> bool:
        """True while a reply is being written in this chat."""
        return chat_id in self._gens

    def busy(self) -> bool:
        """True while a reply is being written in any chat."""
        return bool(self._gens)

    async def shutdown(self) -> None:
        """Stop every reply in progress, keeping and saving the partial text
        (``error: "Interrupted"``), and wait for all saves. New sends fail."""
        self._closing = True
        for waiter in list(self._waiters.values()):
            waiter.cancel()
        gens = list(self._gens.values())
        for gen in gens:
            gen.end("shutdown")
        tasks = {g.task for g in gens if g.task is not None}
        if tasks:
            await asyncio.wait(tasks)
        saves = set(self._saves)
        if saves:
            await asyncio.wait(saves)

    # -- the queue: messages typed while a reply is being written -----------------
    #
    # A chat's waiting messages are stored in the chat (``queue``), so they survive a reload and
    # every device sees them. The oldest one is sent by itself when a reply finishes well; after
    # Stop, an error, or a restart they wait for "Send now" (or the next reply that finishes
    # well). An error that would also stop the next message (no model, the model can't load)
    # removes them, with a notice under the reply. Every change is told to the readers of the
    # chat's stream as a ``queue`` event; snapshot, idle, done and error carry the queue too.

    async def queue_add(self, chat_id: str, content: str, images: Optional[list[str]] = None, *,
                        via: str = "", effort: Optional[str] = None
                        ) -> tuple[list[QueuedMessage], Optional[tuple[Message, str]]]:
        """Line up a message. Returns ``(queue, None)``; or, when no reply is being written and
        nothing else waits (the reply ended just before the message arrived), the message is
        sent at once instead: ``(queue, (user_message, assistant_message_id))``.
        Raises NotFound or UserError (empty, too long, bad pictures, the queue is full, disk)."""
        self._check_open()
        _require_id(chat_id)
        content, clean_images = await self._check_message(content, images)
        if effort is not None:
            effort = check_effort(effort)
        item: QueuedMessage = {"id": new_message_id(), "content": content, "createdAt": now_iso()}
        if clean_images:
            item["images"] = clean_images
        if isinstance(via, str) and via:
            item["via"] = via[:MAX_VIA]
        if effort is not None:
            item["effort"] = effort
        chat = await self._store._attach_async(chat_id)
        try:
            queue = list(chat.get("queue") or [])
            idle = not ({chat_id} & (self._gens.keys() | self._starting | self._sending_now | self._handing))
            if not (idle and not queue):
                if len(queue) >= MAX_QUEUE:
                    raise UserError(QUEUE_FULL, 409)
                await self._save_queue(chat, [*queue, item])
                return chat_queue(chat), None
        finally:
            self._store._detach(chat_id)
        try:
            sent = await self._send_item(chat_id, item)
        except Busy:  # a reply started meanwhile: then the message waits after all
            return await self.queue_add(chat_id, content, clean_images, via=via, effort=effort)
        return chat_queue(await self._store.get_async(chat_id)), sent

    async def queue_edit(self, chat_id: str, item_id: str, content: str, *,
                         via: Optional[str] = None) -> list[QueuedMessage]:
        """Change the text of a waiting message. ``via``: who changed it ("pc" or a device id);
        the message then goes out as theirs (so text written on a phone never gets the PC's
        rights, whoever typed the first version). Raises NotFound (chat or message gone: the
        message may have been sent meanwhile) or UserError."""
        _require_id(chat_id)
        chat = await self._store._attach_async(chat_id)
        try:
            queue = copy.deepcopy(list(chat.get("queue") or []))
            item = next((q for q in queue if q.get("id") == item_id), None)
            if item is None:
                raise NotFound(QUEUED_GONE)
            text, _ = await self._check_message(content, item.get("images"), check_images=False)
            item["content"] = text
            if via is not None:
                if isinstance(via, str) and via:
                    item["via"] = via[:MAX_VIA]
                else:
                    item.pop("via", None)
            await self._save_queue(chat, queue)
            return chat_queue(chat)
        finally:
            self._store._detach(chat_id)

    async def queue_remove(self, chat_id: str, item_id: str) -> list[QueuedMessage]:
        """Remove a waiting message (removing one that is gone already is not an error)."""
        _require_id(chat_id)
        chat = await self._store._attach_async(chat_id)
        try:
            queue = [q for q in chat.get("queue") or [] if q.get("id") != item_id]
            if len(queue) != len(chat.get("queue") or []):
                await self._save_queue(chat, queue)
            return chat_queue(chat)
        finally:
            self._store._detach(chat_id)

    async def queue_send_now(self, chat_id: str, item_id: str, *,
                             stop: Optional[Callable[[str], Awaitable[None]]] = None,
                             via: Optional[str] = None) -> tuple[Message, str]:
        """"Send now": stop the reply being written (keeping what was written, like Stop; ``stop``
        is the app's own Stop, which also ends a screen run), then send this waiting message at
        once. The rest of the queue goes on as usual after its reply. If the message can't be
        sent it goes back to its place and the error is raised. ``via``: who pressed it, when
        the message is to go out as sent from there (None: as sent by whoever typed it)."""
        _require_id(chat_id)
        if chat_id in self._sending_now or chat_id in self._handing:
            raise Busy()
        self._sending_now.add(chat_id)  # (the reply that is stopped must not send the next one)
        try:
            item = await self._queue_peek(chat_id, item_id)
            if chat_id in self._gens or chat_id in self._starting:
                await (stop or self.stop)(chat_id)
            out = copy.deepcopy(item)
            if via is not None:
                out["via"] = via[:MAX_VIA] if isinstance(via, str) else ""
            return await self._hand_over(chat_id, out)
        finally:
            self._sending_now.discard(chat_id)

    async def _check_message(self, content: Any, images: Any, *, check_images: bool = True
                             ) -> tuple[str, list[str]]:
        """send()'s checks of a message: its cleaned text and pictures, or UserError."""
        if not isinstance(content, str):
            raise UserError("The message must be text.")
        if len(content) > MAX_CONTENT:
            raise UserError(f"This message is too long (the limit is {MAX_CONTENT:,} characters). "
                            "Try sending it in parts.")
        content = _clean_text(content)
        if check_images:
            clean_images = await asyncio.to_thread(validate_images, images) if images else []
        else:
            clean_images = list(images or [])
        if not content.strip() and not clean_images:
            raise UserError("Type a message or attach an image first.")
        return content, clean_images

    async def _save_queue(self, chat: Chat, queue: list[QueuedMessage]) -> None:
        """Store a chat's new queue (the chat is attached) and tell its readers; on a disk error
        the old queue stays and UserError is raised."""
        old = chat.get("queue")
        if queue:
            chat["queue"] = queue
        else:
            chat.pop("queue", None)
        try:
            await self._store._save_checked_async(chat)
        except OSError as exc:
            if old is None:
                chat.pop("queue", None)
            else:
                chat["queue"] = old
            raise _disk_error("save this chat", exc) from exc
        self._tell_queue(chat)

    def _tell_queue(self, chat: Chat) -> None:
        gen = self._gens.get(chat["id"])
        if gen is None:
            return
        event: StreamEvent = {"type": "queue", "queue": chat_queue(chat)}
        for sub in list(gen.subscribers):
            sub.push(event)

    async def _queue_peek(self, chat_id: str, item_id: Optional[str] = None) -> QueuedMessage:
        """A waiting message of a chat (None: the oldest), left where it is. Raises NotFound
        when it isn't there."""
        queue = (await self._store.get_async(chat_id)).get("queue") or []
        item = queue[0] if item_id is None and queue else next((q for q in queue if q.get("id") == item_id), None)
        if item is None:
            raise NotFound(QUEUED_GONE)
        return copy.deepcopy(item)

    async def _hand_over(self, chat_id: str, item: QueuedMessage) -> tuple[Message, str]:
        """Send a waiting message: send() takes it out of the queue in the same save that adds
        it to the chat (_HANDING). Meanwhile no other send may start in this chat, and a message
        lined up meanwhile waits behind it. On any error it stays where it was."""
        self._handing.add(chat_id)
        token = _HANDING.set((chat_id, str(item.get("id") or "")))
        try:
            return await self._send_item(chat_id, item)
        finally:
            _HANDING.reset(token)
            self._handing.discard(chat_id)

    async def _send_item(self, chat_id: str, item: QueuedMessage) -> tuple[Message, str]:
        if self._sender is not None:
            return await self._sender(chat_id, copy.deepcopy(item))
        via = item.get("via") or ""
        return await self.send(chat_id, item.get("content", ""), list(item.get("images") or []),
                               from_pc=via == "pc", via=via, effort=item.get("effort"))

    def _is_blocked(self) -> bool:
        if self._blocked is None:
            return False
        try:
            return bool(self._blocked())
        except Exception:  # noqa: BLE001 - when in doubt, wait
            log.debug("blocked() failed", exc_info=True)
            return True

    async def _send_next(self, chat_id: str) -> Optional[dict]:
        """Send the oldest waiting message of a chat whose reply just finished well. Returns
        ``{"messageId", "assistantId"}`` when it went out, else None (it stays waiting)."""
        if self._closing or chat_id in self._sending_now or self._store._is_deleted(chat_id):
            return None
        if self._is_blocked():
            self._wait_then_send(chat_id)
            return None
        if chat_id in self._handing:
            return None
        try:
            item = await self._queue_peek(chat_id)
        except NotFound:
            return None
        try:
            user, assistant_id = await self._hand_over(chat_id, item)
        except Exception as exc:  # noqa: BLE001 - it waits for "Send now"
            log.info("A waiting message in chat %s was not sent: %s", chat_id, exc)
            return None
        return {"messageId": user.get("id", ""), "assistantId": assistant_id}

    def _wait_then_send(self, chat_id: str) -> None:
        if chat_id in self._waiters or self._closing:
            return

        async def wait() -> None:
            try:
                while not self._closing and not self._store._is_deleted(chat_id):
                    await asyncio.sleep(QUEUE_RETRY_SECONDS)
                    if chat_id in self._gens or chat_id in self._starting or chat_id in self._sending_now:
                        return  # a reply runs again: its end sends the next one
                    if not self._is_blocked():
                        break
                else:
                    return
            except asyncio.CancelledError:
                return
            finally:
                self._waiters.pop(chat_id, None)
            if (await self._store.get_async(chat_id)).get("queue"):
                await self._send_next(chat_id)

        task = asyncio.get_running_loop().create_task(wait(), name=f"architect-queue-{chat_id}")
        self._waiters[chat_id] = task

    # -- internals -------------------------------------------------------------

    def _check_open(self) -> None:
        if self._closing:
            raise UserError(CLOSING, 503)

    def _check_free(self, chat_id: str) -> None:
        if chat_id in self._gens or chat_id in self._starting:
            raise Busy()
        if chat_id in self._handing and (_HANDING.get() or ("",))[0] != chat_id:
            raise Busy()  # a waiting message is being sent: only that send may start

    def _model(self) -> tuple[str, str]:
        try:
            model_id, name = self._current_model()
        except Exception:  # noqa: BLE001 - the model name is cosmetic here
            log.debug("current_model() failed", exc_info=True)
            return "", ""
        return (model_id if isinstance(model_id, str) else "", name if isinstance(name, str) else "")

    def _can_see(self, model_id: str) -> bool:
        if self._sees_pictures is None:
            return True
        try:
            return bool(self._sees_pictures(model_id))
        except Exception:  # noqa: BLE001 - when in doubt, send the chat as it is
            log.debug("sees_pictures() failed", exc_info=True)
            return True

    def _new_reply(self, now: str, effort: str = "auto") -> Message:
        model_id, model_name = self._model()
        reply: Message = {"id": new_message_id(), "role": "assistant", "content": "", "reasoning": "",
                          "modelId": model_id, "modelName": model_name, "createdAt": now, "pending": True}
        _set_effort(reply, effort)  # type: ignore[arg-type]
        return reply

    def _save_or_rollback(self, chat: Chat, before: tuple[str, str, int]) -> None:
        """Save after adding messages; on a disk error undo the change
        (``before`` = old title, old updatedAt, old message count) and raise UserError."""
        try:
            self._store.save(chat)
        except OSError as exc:
            chat["title"], chat["updatedAt"] = before[0], before[1]
            del chat["messages"][before[2]:]
            self._store._refresh_summary(chat)
            raise _disk_error("save this chat", exc) from exc

    async def _save_or_rollback_async(self, chat: Chat, before: tuple[str, str, int]) -> None:
        """_save_or_rollback() with the disk write in a worker thread."""
        try:
            await self._store._save_checked_async(chat)
        except OSError as exc:
            chat["title"], chat["updatedAt"] = before[0], before[1]
            del chat["messages"][before[2]:]
            self._store._refresh_summary(chat)
            raise _disk_error("save this chat", exc) from exc

    async def _start_after_save(self, chat: Chat, message: Message, *, from_pc: bool = False,
                                force: str = "", effort: str = "auto") -> None:
        """Start the reply, unless the chat was deleted or Architect began shutting down while the
        new messages were being saved (then the reply is marked interrupted instead)."""
        if self._store._is_deleted(chat["id"]):
            raise NotFound(CHAT_NOT_FOUND)
        if self._closing:
            message.pop("pending", None)
            message["error"] = INTERRUPTED
            await self._save_quietly(chat)
            raise UserError(CLOSING, 503)
        self._start(chat, message, from_pc=from_pc, force=force, effort=effort)

    def _start(self, chat: Chat, message: Message, *, from_pc: bool = False, force: str = "",
               effort: str = "auto") -> None:
        gen = _Generation(chat, message, from_pc=bool(from_pc), force=force if isinstance(force, str) else "",
                          effort=effort if effort in EFFORTS else "auto")
        self._gens[gen.chat_id] = gen
        self._store._set_generating(gen.chat_id, True)
        if self._on_start is not None:
            try:
                self._on_start(gen.chat_id)
            except Exception:  # noqa: BLE001 - a listener never keeps a reply from starting
                log.exception("on_start failed for chat %s", gen.chat_id)
        loop = asyncio.get_running_loop()
        gen.task = loop.create_task(self._run(gen), name=f"architect-reply-{gen.chat_id}")
        gen.saver = loop.create_task(self._autosave(gen), name=f"architect-autosave-{gen.chat_id}")

    def _on_chat_deleted(self, chat_id: str) -> None:
        gen = self._gens.get(chat_id)
        if gen is not None and not gen.finishing and gen.task is not None:
            gen.end("deleted")

    async def _run(self, gen: _Generation) -> None:
        gen.started = True
        msg = gen.message
        result: dict = {}
        error = ""
        loading = False
        try:
            if gen.stop_reason:  # Stop, Delete or Quit arrived before the reply began
                raise asyncio.CancelledError
            if self._council is not None and gen.chat.get("council") is True:
                await self._run_council(gen)  # (the members answer first; the chosen model then writes the reply)
            loading = True
            await self._ensure_loaded()
            model_id, model_name = self._model()
            if not model_id:
                raise UserError(NO_MODEL)
            loading = False
            msg["modelId"], msg["modelName"] = model_id, model_name  # the model that actually answers
            upto = next((i for i, m in enumerate(gen.chat["messages"]) if m is msg), len(gen.chat["messages"]))
            plan = RunPlan()
            if self._tools is not None:
                plan = await self._tools.plan(gen.chat, from_pc=gen.from_pc, model_id=model_id, force=gen.force)
            if plan.error:
                raise UserError(plan.error)
            if msg.get("council"):
                said = council_mod.chair_prompt(msg["council"], budget_ctx=plan.budget_ctx, tags=self._tags(model_id))
                if said:
                    plan.system_text = "\n\n".join(part for part in (plan.system_text, said) if part.strip())
                else:
                    gen.notice(council_mod.NOTICE_NOBODY.format(chair=model_name or "your model"))
            fields = await self._effort_fields(gen, model_id)
            if fields:  # (the same thinking level for every request of the reply)
                plan.step_extra = _merge_fields(dict(plan.step_extra), fields)
            gen.outside = bool(plan.tools or plan.sources or plan.system_text.strip() or plan.user_prefix.strip())
            for text in plan.notices:
                gen.notice(text)
            gen.add_sources(plan.sources)
            history = await fit_history(gen.chat, upto, plan, old_pictures=self._can_see(model_id),
                                        tags=self._tags(model_id))
            if not history or history[-1].get("role") != "user":
                raise UserError(NOTHING_TO_ANSWER)
            gen.t_start = time.monotonic()
            if not plan.tools:
                if plan.step_extra:
                    raw = await self._complete(model_id, history, gen.on_delta, extra=dict(plan.step_extra))
                else:
                    raw = await self._complete(model_id, history, gen.on_delta)
            elif plan.session is not None:
                async with plan.session:  # (a screen run: held from the first step to the last)
                    raw = await self._run_tools(gen, model_id, history, plan, upto)
            else:
                raw = await self._run_tools(gen, model_id, history, plan, upto)
            result = raw if isinstance(raw, dict) else {}
        except asyncio.CancelledError:
            # We are the only ones who cancel this task (stop, shutdown, delete,
            # or the loop closing); finish it properly instead of re-raising.
            error = {"stopped": STOPPED, "deleted": CHAT_DELETED}.get(gen.stop_reason, INTERRUPTED)
        except UserError as exc:
            error = exc.message or GENERIC_ERROR
            gen.no_model = loading
        except (asyncio.TimeoutError, TimeoutError):
            error = TIMEOUT_ERROR
        except ConnectionError:
            error = CONNECTION_ERROR
        except Exception:  # noqa: BLE001
            log.exception("Writing a reply in chat %s failed", gen.chat_id)
            error = GENERIC_ERROR
        await self._finish(gen, result, error)

    async def _effort_fields(self, gen: _Generation, model_id: str) -> dict:
        """The request fields of the reply's thinking level (see ``effort`` in __init__); also
        notes on ``gen`` which levels the model offers."""
        if self._effort is None:
            return {}
        try:
            found = await self._effort(model_id, gen.effort)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - then the model's own setting decides
            log.warning("Working out the thinking level of a reply failed", exc_info=True)
            return {}
        if not found:
            return {}
        fields, choices = found
        gen.choices = [c for c in choices if c in EFFORTS]
        return dict(fields) if isinstance(fields, dict) else {}

    async def _run_council(self, gen: _Generation) -> None:
        """The council's part of a reply (architect.council): each member answers the person's
        latest message in turn, into ``Message.council``; ``_run`` then has the chosen model write
        the reply with their answers in its system message. A member that fails is noted and the
        others go on; Stop ends the whole reply."""
        hooks = self._council
        if hooks is None:
            return
        chair_id, _ = self._model()
        why = ""
        if hooks.sits_out is not None:
            try:
                why = hooks.sits_out(gen.chat) or ""
            except Exception:  # noqa: BLE001 - then it sits
                log.exception("Asking whether the council can sit failed")
        if why:
            gen.notice(why)
            return
        try:
            members = list(hooks.members(gen.chat, chair_id))[:council_mod.MAX_MEMBERS]
        except Exception:  # noqa: BLE001 - the reply is then written by the chosen model alone
            log.exception("Reading the council's members failed")
            members = []
        if not members:
            gen.notice(council_mod.NOTICE_EMPTY)
            return
        gen.message["council"] = [{"modelId": mid, "modelName": name or mid, "status": "waiting", "content": ""}
                                  for mid, name in members]
        gen.council()
        upto = next((i for i, m in enumerate(gen.chat["messages"]) if m is gen.message), len(gen.chat["messages"]))
        held = hooks.session(gen.chat_id) if hooks.session is not None else contextlib.nullcontext()
        async with held:
            for i, (mid, _name) in enumerate(members):
                await self._council_member(gen, i, mid, upto)

    async def _council_member(self, gen: _Generation, i: int, model_id: str, upto: int) -> None:
        hooks = self._council
        assert hooks is not None
        entry = gen.message["council"][i]
        started = time.monotonic()
        entry["status"] = "loading"
        gen.council()
        try:
            await hooks.load(model_id)
            plan = await hooks.plan(gen.chat, model_id) if hooks.plan is not None else RunPlan()
            history = await fit_history(gen.chat, upto, plan, old_pictures=self._can_see(model_id),
                                        tags=self._tags(model_id))
            if not history or history[-1].get("role") != "user":
                raise UserError(NOTHING_TO_ANSWER)
            extra: dict = {"max_tokens": council_mod.MEMBER_MAX_TOKENS}
            fields = await self._member_effort(gen, model_id)
            if fields:
                extra = _merge_fields(extra, fields)
            entry["status"] = "writing"
            gen.council()

            def on_delta(content: Any, reasoning: Any) -> None:
                if isinstance(content, str) and content:
                    if len(entry["content"]) < council_mod.MAX_ANSWER_CHARS:
                        entry["content"] = (entry["content"] + content)[:council_mod.MAX_ANSWER_CHARS]
                    if entry["status"] != "writing":
                        entry["status"] = "writing"
                        gen.council()
                    else:
                        gen.council(i)
                elif isinstance(reasoning, str) and reasoning and not entry["content"] and entry["status"] != "thinking":
                    entry["status"] = "thinking"
                    gen.council()

            complete = hooks.complete or self._complete
            raw = await complete(model_id, history, on_delta, extra=extra)
            result = raw if isinstance(raw, dict) else {}
            if not entry["content"].strip() and isinstance(result.get("content"), str):
                entry["content"] = result["content"][:council_mod.MAX_ANSWER_CHARS]
            if entry["content"].strip():
                entry["status"] = "done"
            else:
                entry["status"], entry["error"] = "error", council_mod.WROTE_NOTHING
        except asyncio.CancelledError:
            entry["status"] = "stopped"
            raise
        except UserError as exc:
            entry["status"], entry["error"] = "error", exc.message or GENERIC_ERROR
        except (asyncio.TimeoutError, TimeoutError):
            entry["status"], entry["error"] = "error", TIMEOUT_ERROR
        except ConnectionError:
            entry["status"], entry["error"] = "error", CONNECTION_ERROR
        except Exception:  # noqa: BLE001
            log.exception("A council member's answer in chat %s failed", gen.chat_id)
            entry["status"], entry["error"] = "error", GENERIC_ERROR
        finally:
            entry["ms"] = max(0, int(round((time.monotonic() - started) * 1000)))
            gen.council()

    async def _member_effort(self, gen: _Generation, model_id: str) -> dict:
        """A council member's request fields for the reply's thinking level (like _effort_fields,
        without touching what the chosen model offers)."""
        if self._effort is None:
            return {}
        try:
            found = await self._effort(model_id, gen.effort)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - then the member's own setting decides
            log.warning("Working out a council member's thinking level failed", exc_info=True)
            return {}
        if not found:
            return {}
        fields = found[0]
        return dict(fields) if isinstance(fields, dict) else {}

    @staticmethod
    def _thought_too_long(gen: _Generation) -> tuple[str, str]:
        """The error of a reply that only thought until it ran out of room, and the level its
        Retry offers ("" when the message box has nothing to offer)."""
        choices = gen.choices
        if not choices:
            return THOUGHT_TOO_LONG, ""
        level = gen.effort
        if level == "auto":
            return THOUGHT_TOO_LONG_AUTO, "low" if "low" in choices else "off"
        if level == "off":
            return THOUGHT_TOO_LONG_OFF, ""
        lower = [c for c in ("off", "low", "medium", "high")[:("off", "low", "medium", "high").index(level)]
                 if c in choices]
        if lower == ["off"]:
            return THOUGHT_TOO_LONG_LOW, "off"
        return THOUGHT_TOO_LONG_LEVEL, lower[-1] if lower else "off"

    def _tags(self, model_id: str) -> Collection[str]:
        if self._control_tags is None:
            return ()
        try:
            tags = self._control_tags(model_id)
            return tuple(t for t in tags if isinstance(t, str)) if tags else ()
        except Exception:  # noqa: BLE001 - defang's own list still applies
            log.debug("control_tags() failed", exc_info=True)
            return ()

    async def _run_tools(self, gen: _Generation, model_id: str, history: list[dict], plan: RunPlan,
                         upto: int) -> dict:
        """Write the reply with the tools of ``plan`` (``architect.tools.loop.run_loop``)."""
        msg = gen.message
        earlier = gen.chat["messages"][:upto]
        epoch = self._epoch()
        first = True

        async def before_step() -> bool:
            """Wait for the model if it is being loaded again; True when it was. Another model
            being current now ends the reply."""
            nonlocal epoch, first
            if first:  # (the model was waited for a moment ago, before the reply began)
                first = False
                return False
            waited = False

            def mark() -> None:
                nonlocal waited
                waited = True

            handle = asyncio.get_running_loop().call_soon(mark)  # runs only if we have to wait
            try:
                await self._ensure_loaded()
            finally:
                handle.cancel()
            if self._model()[0] != model_id:
                raise UserError(MODEL_CHANGED)
            now = self._epoch()
            reloaded = now != epoch if self._load_epoch is not None else waited
            epoch = now
            return reloaded

        def make_context(budget_chars: int, more_room: bool) -> ToolContext:
            return ToolContext(
                chat_id=gen.chat_id, message_id=msg["id"], run_id=gen.run_id, from_pc=gen.from_pc,
                model_id=model_id, n_ctx=plan.n_ctx, budget_chars=budget_chars, more_room=more_room,
                user_texts=[m["content"] for m in earlier
                            if m.get("role") == "user" and isinstance(m.get("content"), str)],
                reply_sources=copy.deepcopy(msg.get("sources") or []),
                earlier_sources=[copy.deepcopy(m["sources"]) for m in reversed(earlier)
                                 if m.get("role") == "assistant" and m.get("sources")],
                next_n=gen.next_n, update_step=lambda **_fields: None)

        return await run_loop(complete=self._complete, model_id=model_id, history=history, plan=plan, sink=gen,
                              make_context=make_context, before_step=before_step)

    def _epoch(self) -> int:
        if self._load_epoch is None:
            return 0
        try:
            return int(self._load_epoch())
        except Exception:  # noqa: BLE001 - then a reload is noticed only when it has to be waited for
            log.debug("load_epoch() failed", exc_info=True)
            return 0

    async def _finish(self, gen: _Generation, result: dict, error: str) -> None:
        gen.finishing = True
        if gen.saver is not None:
            gen.saver.cancel()
        msg = gen.message
        council_mod.finish_answers(msg.get("council"))
        outside = gen.outside or _has_outside_text(gen.chat)
        if not error:
            for key in ("content", "reasoning"):
                if not msg.get(key) and isinstance(result.get(key), str):
                    msg[key] = result[key]
            msg["stats"] = self._stats(gen, result)
            if outside and msg.get("content"):
                msg["content"] = texts.strip_call_markup(msg["content"])  # (markup alone is no answer)
            if not (msg.get("content") or "").strip():
                if result.get("problem") == "call-unreadable":
                    error = CALL_UNREADABLE
                elif result.get("problem") == "cut-in-call":
                    error = CONTEXT_FULL_IN_STEP.format(model=msg.get("modelName") or "your model")
                elif not (msg.get("reasoning") or "").strip():
                    error = EMPTY_REPLY
                elif result.get("finishReason") == "length":
                    error, retry = self._thought_too_long(gen)
                    if retry:
                        msg["retryEffort"] = retry
                else:
                    error = NO_ANSWER_AFTER_THINKING
            elif result.get("finishReason") == "length":
                # The model ran out of room (its context is full) in the middle of the answer.
                # The text is still a normal reply; clients show a quiet note under it.
                msg["truncated"] = True
        msg.pop("pending", None)
        if not msg.get("reasoning"):
            msg.pop("reasoning", None)
        if error:
            msg["error"] = error
        waiting = len(gen.chat.get("queue") or [])
        if error and gen.no_model and waiting and gen.chat_id not in self._sending_now:
            # The waiting messages would fail the same way: they go, with a line saying so.
            gen.chat.pop("queue", None)
            notices = msg.setdefault("notices", [])
            if len(notices) < MAX_NOTICES:
                notices.append(QUEUE_DROPPED_ONE if waiting == 1 else QUEUE_DROPPED.format(n=waiting))
        try:
            _seal_reply(gen.chat, msg, outside)
        except Exception:  # noqa: BLE001 - the reply must end whatever its text holds
            log.exception("Finishing the text of a reply in chat %s failed", gen.chat_id)
        gen.chat["updatedAt"] = now_iso()
        if self._sealer is not None and not self._store._is_deleted(gen.chat_id):
            sealing = asyncio.get_running_loop().create_task(self._seal_quietly(gen.chat, msg))
            try:
                await asyncio.shield(sealing)  # (a late Stop must not leave half of it done)
            except asyncio.CancelledError:
                log.debug("Stopped waiting for the sealer of chat %s", gen.chat_id)
        try:
            if not self._store._is_deleted(gen.chat_id):
                save = asyncio.get_running_loop().create_task(self._save_quietly(gen.chat))
                self._saves.add(save)
                save.add_done_callback(self._saves.discard)
                try:
                    # Saved before "done" goes out, so a reader that saw "done"
                    # finds the same reply on disk. Shielded: a second cancel
                    # must not abandon the save.
                    await asyncio.shield(save)
                except asyncio.CancelledError:
                    log.debug("Stopped waiting for the final save of chat %s", gen.chat_id)
        finally:
            if self._gens.get(gen.chat_id) is gen:
                del self._gens[gen.chat_id]
                self._store._set_generating(gen.chat_id, False)
            nxt = None
            if not error and gen.chat.get("queue"):
                # The oldest waiting message goes out now, before "done", so "done" can say so.
                # Shielded: a late Stop must not leave it half sent.
                sending = asyncio.get_running_loop().create_task(self._send_next(gen.chat_id))
                try:
                    nxt = await asyncio.shield(sending)
                except asyncio.CancelledError:
                    log.debug("Stopped waiting for the next message of chat %s", gen.chat_id)
                except Exception:  # noqa: BLE001
                    log.exception("Sending the next waiting message of chat %s failed", gen.chat_id)
            event: StreamEvent = {"type": "error" if error else "done", "messageId": msg["id"],
                                  "message": light_message(copy.deepcopy(msg))}
            if gen.chat.get("queue"):
                event["queue"] = chat_queue(gen.chat)
            if error:
                event["error"] = error
            if nxt:
                event["next"] = nxt
            for sub in list(gen.subscribers):
                sub.push_final(event)
            self._store._detach(gen.chat_id)
            if self._on_done is not None:
                try:
                    self._on_done(gen.chat_id, copy.deepcopy(msg), error)
                except Exception:  # noqa: BLE001 - a listener never breaks the end of a reply
                    log.exception("on_done failed for chat %s", gen.chat_id)

    @staticmethod
    def _stats(gen: _Generation, result: dict) -> dict:
        raw = result.get("stats")
        stats = dict(raw) if isinstance(raw, dict) else {}
        end = time.monotonic()
        if "durationMs" not in stats:
            stats["durationMs"] = max(0, int(round((end - gen.t_start) * 1000)))
        if gen.t_reasoning is not None and "thinkingMs" not in stats:
            stats["thinkingMs"] = max(0, int(round(((gen.t_content or end) - gen.t_reasoning) * 1000)))
        return stats

    async def _seal_quietly(self, chat: Chat, msg: Message) -> None:
        try:
            await self._sealer(chat, msg)  # type: ignore[misc]
        except Exception:  # noqa: BLE001 - the reply ends whatever the sealer does
            log.exception("Sealing a reply in chat %s failed", chat.get("id"))

    async def _save_quietly(self, chat: Chat) -> bool:
        try:
            await self._store._save_async(chat)
            return True
        except Exception:  # noqa: BLE001 - logged; the reply stays in memory and is saved next time
            log.exception("Couldn't save chat %s", chat.get("id"))
            return False

    async def _autosave(self, gen: _Generation) -> None:
        """Save the reply in progress every SAVE_INTERVAL seconds."""
        while not gen.finishing:
            await asyncio.sleep(SAVE_INTERVAL)
            if gen.finishing or not gen.dirty:
                continue
            gen.dirty = False
            try:
                await self._store._save_async(gen.chat)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.warning("Couldn't save the reply in progress in chat %s", gen.chat_id, exc_info=True)
                gen.dirty = True

    async def _idle_event(self, chat_id: str) -> StreamEvent:
        chat = await self._store.get_async(chat_id)
        event: StreamEvent = {"type": "idle"}
        if chat.get("queue"):
            event["queue"] = chat_queue(chat)
        if chat["messages"] and chat["messages"][-1].get("role") == "assistant":
            last = chat["messages"][-1]
            event["messageId"] = last["id"]
            event["message"] = light_message(last)
        return event

    async def _stream(self, chat_id: str) -> AsyncIterator[StreamEvent]:
        _require_id(chat_id)
        gen = self._gens.get(chat_id)
        if gen is None:
            event = await self._idle_event(chat_id)
            gen = self._gens.get(chat_id)
            if gen is None:  # (a reply may have started while the chat was being read)
                yield event
                return
        sub = _Subscriber(SUBSCRIBER_QUEUE_SIZE)
        gen.subscribers.add(sub)  # registered and snapshotted in the same step: nothing missed or doubled
        try:
            yield _snapshot(gen.message, gen.chat)
            carry: Any = None
            while True:
                if carry is not None:
                    item, carry = carry, None
                else:
                    item = await sub.queue.get()
                if item is _RESYNC:
                    sub.resync = False
                    yield _snapshot(gen.message, gen.chat)
                    continue
                kind = item.get("type")
                if kind == "delta":
                    # Merge deltas that piled up so a slow reader catches up in one write.
                    content, reasoning = [item.get("content", "")], [item.get("reasoning", "")]
                    while not sub.queue.empty():
                        nxt = sub.queue.get_nowait()
                        if nxt is not _RESYNC and nxt.get("type") == "delta":
                            content.append(nxt.get("content", ""))
                            reasoning.append(nxt.get("reasoning", ""))
                        else:
                            carry = nxt
                            break
                    yield {"type": "delta", "messageId": item["messageId"], "content": "".join(content),
                           "reasoning": "".join(reasoning)}
                    continue
                out = dict(item)
                if "message" in out:
                    out["message"] = copy.deepcopy(out["message"])
                yield out  # type: ignore[misc]
                if kind in ("done", "error"):
                    return
        finally:
            gen.subscribers.discard(sub)
