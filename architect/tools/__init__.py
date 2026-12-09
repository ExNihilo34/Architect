"""Tools the model can call in a chat: the shared types, and the helpers every tool needs.

This module holds no logic about a specific tool. The loop that runs tools is
``architect.tools.loop``, every text Architect adds to a prompt is in ``architect.tools.prompt``, and the
tools themselves are in ``architect.tools.web`` and ``architect.tools.files`` and in ``architect.screen``.

"Outside text" is any text Architect did not write and the user did not type into the chat: web
pages, search results, page titles, addresses, project file text, file names, window titles.
The rule for all of it: **before an outside string enters a prompt it goes through** ``defang``
(directly, or through ``wrap_untrusted`` or ``clean_name``), because llama-server reads control
tokens such as ``<|im_end|>`` in message text as the real thing.

Dependency rule: this module imports only the standard library and ``architect.schema``.
"""

from __future__ import annotations

import math
import re
import secrets
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from architect.schema import Chat, Source, Step

__all__ = [
    "RunPlan", "Source", "Step", "StepSink", "Tool", "ToolContext", "ToolProvider", "ToolResult", "ToolSpec",
    "clean_name", "defang", "est_tokens", "wrap_untrusted",
]


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolSpec:
    """What the model is told about a tool."""

    name: str
    description: str
    parameters: dict  # JSON Schema: a flat object, at most six parameters (string / integer / enum only)
    kind: str  # Step.kind: "search" | "page" | "files" | "screen"

    def openai(self) -> dict:
        """The entry for the ``tools`` array of an OpenAI-style chat request."""
        return {"type": "function",
                "function": {"name": self.name, "description": self.description, "parameters": self.parameters}}


@dataclass
class ToolResult:
    """What a tool hands back to the loop."""

    text: str  # what the model reads; already capped, defanged and wrapped
    ok: bool = True  # False: the tool failed; text says why
    invalid: bool = False  # True: the call was malformed (counts toward "3 in a row")
    refused: bool = False  # True: a rule or the user said no
    acted: bool = False  # screen only: an action was carried out (counts toward the limit)
    summary: str = ""  # Step.result
    error: str = ""  # Step.error
    sources: list[Source] = field(default_factory=list)  # new sources of the reply (one with a known n replaces it)
    images: list[str] = field(default_factory=list)  # data: URLs (a screenshot)
    image_note: str = ""  # the caption that goes with the pictures
    short_note: str = ""  # what the caption becomes once a newer screenshot exists
    step: dict = field(default_factory=dict)  # extra Step fields ("shot", "typed", "public")
    end_run: str = ""  # non-empty: no more tool calls; becomes a notice
    last: bool = False  # True: no more tool calls after this one (the model then writes its answer)


@dataclass
class ToolContext:
    """What a tool is told about the reply it runs in."""

    chat_id: str
    message_id: str
    run_id: str  # 12 hex characters, new for every reply
    from_pc: bool
    model_id: str
    n_ctx: int
    budget_chars: int  # the most text this result may carry
    more_room: bool  # False: do not invite the model to read another part
    user_texts: list[str]  # every user message of the chat (address provenance)
    # This reply's sources so far. A tool may change an entry in place (read_page sets ``read``);
    # the loop passes changed entries on to the reply together with ToolResult.sources.
    reply_sources: list[Source]
    earlier_sources: list[list[Source]]  # the sources of earlier replies, newest reply first
    next_n: Callable[[], int]  # the next free source number in this reply
    update_step: Callable[..., None]  # update_step(status="waiting", ask="...") etc.


class Tool(Protocol):
    spec: ToolSpec

    def describe(self, args: dict, done: bool) -> tuple[str, str]:
        """(Step.title, Step.detail) for a call with these arguments, while it runs and after."""
        ...

    async def run(self, args: dict, ctx: ToolContext) -> ToolResult:
        """Carry the call out. Must honour cancellation and never hold the event loop."""
        ...


@dataclass
class RunPlan:
    """Everything the chat engine needs to write one reply: which tools, which extra prompt
    text, and the budgets. An empty plan (no tools, no text) is a plain reply as before."""

    tools: list[Tool] = field(default_factory=list)  # empty: a plain reply, no loop
    system_text: str = ""  # appended to the single system message
    # Architect's own words for the system message that are not outside text (how to make an
    # artifact, what Architect remembers about the person): appended after system_text, counted in
    # the budgets, but a reply that got nothing else is still a plain reply (its links stay).
    house_text: str = ""
    user_prefix: str = ""  # put before the newest user message, in the request only
    notices: list[str] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)  # known before the reply (project passages)
    error: str = ""  # non-empty: the reply ends with this error at once
    n_ctx: int = 8192  # the real context size
    budget_ctx: int = 8192  # what the budgets are computed against
    reserve: int = 1638  # R: room kept for the reply
    tool_tokens: int = 0  # T: all tool results of this reply
    history_tokens: int | None = None  # H; None: the 400,000 character rule of architect.chats
    max_rounds: int = 8  # model calls that end in a tool call
    max_actions: int | None = None  # screen runs: carried-out actions (the number the user sees)
    max_seconds: float = 900.0
    per_tool: dict[str, int] = field(default_factory=dict)  # tool name -> calls allowed per reply
    step_max_tokens: int | None = None  # None: min(8192, what is free) per step; screen runs: 2048
    step_extra: dict = field(default_factory=dict)  # sent with every step, e.g. {"presence_penalty": 0}
    force_tool: str = ""  # the first step must be this call
    keep_images: int = 3
    image_role: str = "user"  # "user" | "tool": where a ToolResult's pictures go
    call_content: str = ""  # content of in-run tool-call messages
    compact: bool = False  # screen runs: old steps are shortened
    count: Callable[[dict], Awaitable[int | None]] | None = None  # exact prompt tokens of a request body
    verify: Callable[[str], Awaitable[str]] | None = None  # the control-token check on the real tokenizer
    refresh: Callable[[], Awaitable[int]] | None = None  # re-read the context size after a reload
    session: Any = None  # async context manager held for the whole reply (a screen run)


class ToolProvider(Protocol):
    """Decides what one reply gets. ``architect.toolkit.Toolkit`` is the one implementation."""

    async def plan(self, chat: Chat, *, from_pc: bool, model_id: str, force: str = "") -> RunPlan: ...


class StepSink(Protocol):
    """Where the loop reports to. Implemented by the generation in ``architect.chats``."""

    def on_delta(self, content: str, reasoning: str) -> None: ...

    def step(self, step: Step, sources: Sequence[Source] = ()) -> None:
        """Insert the step, or replace the one with the same id; ``sources`` are new ones."""
        ...

    def notice(self, text: str) -> None: ...


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def est_tokens(text: str) -> int:
    """About how many tokens ``text`` is, without a tokenizer: three ASCII characters or one
    and a half other characters per token, rounded up. It errs on the high side."""
    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ch < "\x80")
    return math.ceil(ascii_chars / 3 + (len(text) - ascii_chars) / 1.5)


# Characters that are removed: controls other than tab and line feed, zero-width and
# direction characters (which hide text or change its order on screen), the byte-order mark and
# the Unicode "tag" block (an invisible copy of ASCII).
_INVISIBLE = dict.fromkeys([
    *range(0x00, 0x09), 0x0B, 0x0C, *range(0x0E, 0x20), *range(0x7F, 0xA0),
    0x061C, *range(0x200B, 0x2010), *range(0x202A, 0x202F), *range(0x2060, 0x2070), 0xFEFF,
    *range(0xE0000, 0xE0080),
])
# Tag names that are control tokens in some model family. A tag that starts with one of them
# is broken, in any letter case: <tool_call>, </think>, <start_of_turn>, <unused12>, <s>.
_TAG_NAMES = (
    "tool_call", "tool_response", "tool_code", "tools", "think", "thinking", "function", "parameter",
    "start_of_", "end_of_", "im_start", "im_end", "bos", "eos", "s>", "unk", "pad", "mask", "unused",
    "image", "audio", "file",
)
_TAG_RE = re.compile(r"(</?)(?=(?:" + "|".join(re.escape(n) for n in _TAG_NAMES) + r"))", re.IGNORECASE)
_BRACKET_NAMES = ("INST", "TOOL_CALLS", "TOOL_RESULTS", "AVAILABLE_TOOLS", "SYSTEM_PROMPT", "TOOL_CONTENT",
                  "CALL_ID", "ARGS", "IMG", "THINK")
_BRACKET_RE = re.compile(r"\[(?=/?(?:" + "|".join(_BRACKET_NAMES) + r")\])", re.IGNORECASE)
_SYS_RE = re.compile(r"<(?=</?SYS>>)", re.IGNORECASE)
_TAG_HEAD_RE = re.compile(r"</?|.", re.DOTALL)


def _break_tag(tag: str) -> re.Pattern[str] | None:
    """A pattern for the place where a space breaks ``tag`` (after its ``<`` or ``</``, or after
    its first character)."""
    if len(tag) < 2 or len(tag) > 64 or any(ch.isspace() for ch in tag):
        return None
    head = _TAG_HEAD_RE.match(tag)
    assert head is not None
    rest = tag[head.end():]
    if not rest:
        return None
    return re.compile("(" + re.escape(head.group()) + ")(?=" + re.escape(rest) + ")", re.IGNORECASE)


def defang(text: str, tags: Collection[str] = ()) -> str:
    """Make outside text harmless against the model's own control tokens.

    llama-server looks for control tokens in all of the prompt, message text included, so a web
    page that contains ``<|im_end|>`` or ``</tool_response>`` could end the tool result and open
    a turn the model can't tell from the user's. No wording in a prompt helps against that, so
    the strings themselves are broken with a space:

    1. Invisible characters are removed (controls other than line break and tab, zero-width and
       direction characters, the Unicode tag block).
    2. ``<|`` becomes ``< |`` and ``|>`` becomes ``| >`` (also with the full-width bar).
    3. A space goes after ``<`` or ``</`` in front of a known control name (``tool_call``,
       ``think``, ``start_of_turn``, ``im_end``, ``unused``, ``file`` and so on, in any case).
    4. A space goes after the first bracket of ``[INST]``, ``<<SYS>>``, ``[TOOL_CALLS]`` and
       their relatives.
    5. ``tags`` are the tags of the loaded model's own chat template (ModelCaps.control_tags);
       each is broken the same way wherever it occurs.

    Pure, and idempotent: ``defang(defang(x, tags), tags) == defang(x, tags)``. The price is
    that program code which uses ``<|`` or ``|>`` as operators reaches the model with a space
    inside them."""
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n").translate(_INVISIBLE)
    text = text.replace("<|", "< |").replace("|>", "| >").replace("<｜", "< ｜").replace("｜>", "｜ >")
    text = _TAG_RE.sub(r"\1 ", text)
    text = _BRACKET_RE.sub("[ ", text)
    text = _SYS_RE.sub("< ", text)
    for tag in sorted({t for t in tags if isinstance(t, str)}, key=lambda t: (-len(t), t)):
        pattern = _break_tag(tag)
        if pattern is not None:
            text = pattern.sub(r"\1 ", text)
    return text


_TOKEN_TRIES = 16


def _new_token() -> str:
    return secrets.token_hex(2)


def wrap_untrusted(label: str, text: str, tags: Collection[str] = ()) -> str:
    """Outside text, defanged and wrapped so the model can see where it begins and ends::

        <<web content 7f3a>>
        ...the text...
        <<end of web content 7f3a>>

    ``label`` is ``web content``, ``file content`` or ``screen``. The four hex characters are
    new for every call and never occur in the text between the two lines, and a line in the
    text that imitates one of the two lines is broken (``< <end of web content ...``), so a page
    cannot close its own wrapper. No outside string may stand outside a wrapper: a page's title
    and address are the first lines inside it."""
    body = defang(text, tags).strip("\n")
    # A look-alike of the opening or closing line can't survive, whatever token it guesses.
    body = re.sub(r"<(?=<\s*(?:end\s+of\s+)?" + re.escape(label) + r"\b)", "< ", body, flags=re.IGNORECASE)
    token = _new_token()
    for _ in range(_TOKEN_TRIES):
        if token.lower() not in body.lower():
            break
        token = _new_token()
    else:  # (a text that holds every token it was offered: take the last one out of it)
        body = re.sub(re.escape(token), "", body, flags=re.IGNORECASE)
    return f"<<{label} {token}>>\n{body}\n<<end of {label} {token}>>"


_NAME_DROP_RE = re.compile(r"[\"“”„‟«»`<>\[\]{}]")


def clean_name(text: str, limit: int) -> str:
    """A short outside string (a page title, a file name, a window title) made fit for one of
    Architect's own sentences and for the bar: defanged, without double quotes, backticks, square,
    curly and angle brackets, on one line with single spaces, at most ``limit`` characters."""
    out = _NAME_DROP_RE.sub("", defang(text))
    out = " ".join(out.split())
    return out[:max(0, limit)].rstrip()
