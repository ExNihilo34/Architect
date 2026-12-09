"""The tool loop: one reply in which the model may call tools.

``run_loop`` asks the model, runs the one tool it called, hands the result back and asks
again, until the model answers in text or a limit says it must. It knows no tool by name: the
tools, the limits and the budgets come in a ``RunPlan``, and everything it reports goes to a
``StepSink`` (the generation in ``architect.chats``).

What it guarantees, whatever the model does:

* One tool call per model turn (``parallel_tool_calls: false``; extra calls are dropped).
* Every request it builds is one llama-server accepts: it never ends with an assistant
  message, an assistant call message always carries valid JSON arguments, a tool message always
  has ``content``, and it adds no system message.
* Call markup the model wrote as plain text is never run and never reaches the reader.
* A reply ends in bounded time and a bounded number of steps, with one final answer that is
  asked for with ``tool_choice: "none"`` and the same ``tools`` array (so llama.cpp's prompt
  cache stays valid).

Dependency rule: this module imports only the standard library, ``architect.schema``,
``architect.tools`` (and its ``prompt``) and the error type ``architect.llamasrv.ModelOutputError``.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from architect.llamasrv import EFFORT_BUDGET_MESSAGE, EFFORT_FIELDS, ModelOutputError
from architect.schema import MAX_STEP_DETAIL
from architect.tools import RunPlan, StepSink, Tool, ToolContext, ToolResult, clean_name
from architect.tools import prompt as texts

log = logging.getLogger(__name__)

__all__ = ["run_loop"]

# ---------------------------------------------------------------------------
# Limits (ceilings; what a small context really allows is decided by the budget in the plan)
# ---------------------------------------------------------------------------

MAX_ROUNDS = 8  # model turns that end in a tool call, per reply (RunPlan.max_rounds)
PER_TOOL = {"web_search": 4, "read_page": 4, "search_files": 3, "read_file": 6}  # calls per reply
MAX_SECONDS = 900.0  # one reply, not counting model loading (RunPlan.max_seconds)
STEP_MAX_TOKENS = 8192  # max_tokens of one step, when that much is free
SCREEN_STEP_MAX_TOKENS = 2048  # the same for a screen run (RunPlan.step_max_tokens)
STEP_HEADROOM = 256  # tokens left free beside max_tokens
FORCED_MAX_TOKENS = 512  # a forced first call: Qwen's grammar allows text before it ...
FORCED_THINK_BUDGET = 256  # ... and thinking: a model that thinks gets this budget, and the room
ANSWER_ROOM = 1024  # beside a thinking budget: room for the call or the answer after it
LOW_ROOM = 4096  # an answer forced with less room than this may think a third of it at most
MAX_BAD_CALLS = 3  # malformed calls in a row, then the answer is forced
MAX_REPEATS = 2  # the same call again: not run; this many times in a row forces the answer
MAX_REFUSALS = 3  # screen runs: refused actions, then the run ends
RESCUE_MAX_TOKENS = 2048  # the request after the model stumbled twice
FINAL_MAX_TOKENS = 1024  # the last request when the time is up
FINAL_SECONDS = 120.0  # and how long it may take
GUARD_REPLY_TOKENS = 2048  # screen runs: room the next step needs for its answer ...
GUARD_MARGIN = 300  # ... and for what the template adds
GUARD_SUMMARY_TOKENS = 1024  # max_tokens of the summary once that room is gone
GUARD_SUMMARY_HEADROOM = 64
MIN_MAX_TOKENS = 64  # max_tokens is never asked for below this
# llama-server accepts a per-request thinking budget. None: nothing is sent (not every build
# honours it); a number is sent as "reasoning_budget_tokens" with every step that offers tools.
TOOL_REASONING_BUDGET: int | None = None

_POLL = 0.25  # seconds between two looks at the reply's clock while a step is awaited
_CANCEL_GRACE = 5.0  # how long a cancelled step gets to end before the loop moves on without it

Complete = Callable[..., Awaitable[dict]]
"""``complete(model_id, messages, on_delta, extra=<request fields>) -> result`` like
``RouterClient.chat_stream`` (see ``architect.chats.Completer``)."""


class _TimeUp(Exception):
    """The reply's time ran out while a step was awaited (the step was cancelled)."""


class _Timer:
    """The time a reply has left. It stands still while it is paused: while the model is being
    loaded and while a step waits for the user."""

    def __init__(self, clock: Callable[[], float], seconds: float):
        self._clock = clock
        self._deadline = clock() + max(0.0, float(seconds))
        self._paused: float | None = None

    def left(self) -> float:
        return math.inf if self._paused is not None else self._deadline - self._clock()

    def pause(self) -> None:
        if self._paused is None:
            self._paused = self._clock()

    def resume(self) -> None:
        if self._paused is not None:
            self._deadline += self._clock() - self._paused
            self._paused = None

    def restart(self, seconds: float) -> None:
        self._paused = None
        self._deadline = self._clock() + seconds


async def _within(timer: _Timer, awaitable: Awaitable[Any]) -> Any:
    """Await ``awaitable`` inside what is left of the reply's time. When the time runs out, or
    when the reply itself is cancelled, what was awaited is cancelled first.

    The clock is looked at every ``_POLL`` seconds (not one fixed timeout), because the time
    left can grow while a step runs: it stands still while the step waits for the user."""
    task = asyncio.ensure_future(awaitable)
    try:
        while True:
            left = timer.left()
            if left <= 0:
                raise _TimeUp
            done, _ = await asyncio.wait({task}, timeout=min(_POLL, max(left, 0.001)))
            if done:
                return task.result()
    except BaseException:
        if task.done():
            if not task.cancelled():
                task.exception()  # (looked at, so asyncio doesn't report it as never retrieved)
        else:
            task.cancel()
            try:
                await asyncio.wait({task}, timeout=_CANCEL_GRACE)
            except asyncio.CancelledError:  # a second cancel: the first one is raised below anyway
                pass
            if not task.done():
                log.warning("A step of a reply did not end when it was cancelled")
        raise


@dataclass
class _Shot:
    """A tool result with pictures (a screenshot) in the run, and what is left of it."""

    call_index: int  # index in the run of the assistant message that made the call
    index: int  # index in the run of the message that holds the pictures
    text: str  # the tool result's text
    short: str  # what the caption becomes once a newer screenshot exists
    parts: list[dict]  # the picture parts
    in_tool: bool  # the pictures are in the tool message (else in a user message after it)
    call_id: str = ""
    name: str = ""
    removed: bool = False


def _parse_args(raw: Any) -> dict | None:
    """The arguments of a call as a dict, or None when they are not a JSON object."""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    try:
        value = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if math.isfinite(value) else None


def _join(*pieces: str) -> str:
    return " ".join(p for p in pieces if p)


def _by_number(sources: Any, *, copies: bool = False) -> dict[int, dict]:
    """The sources of a list by their number ``n`` (entries without one are left out).
    ``copies``: deep copies, so that a later change to an entry can be seen."""
    out: dict[int, dict] = {}
    if not isinstance(sources, (list, tuple)):
        return out
    for source in sources:
        n = source.get("n") if isinstance(source, dict) else None
        if isinstance(n, int) and not isinstance(n, bool):
            out[n] = copy.deepcopy(source) if copies else source
    return out


def _gap(text: str) -> str:
    """What must be written after ``text`` so that what follows starts a new paragraph."""
    if not text or text.endswith("\n\n"):
        return ""
    return "\n" if text.endswith("\n") else "\n\n"


async def run_loop(*, complete: Complete, model_id: str, history: list[dict], plan: RunPlan, sink: StepSink,
                   make_context: Callable[[int, bool], ToolContext],
                   before_step: Callable[[], Awaitable[bool]],
                   clock: Callable[[], float] = time.monotonic) -> dict:
    """Write one reply with the tools of ``plan``.

    ``complete(model_id, messages, on_delta, extra=...)`` writes one model turn (see
    ``architect.chats.Completer``). ``history`` is the request for the reply without tools (the
    one system message, the earlier turns, the newest user message); the loop never changes it
    and appends the messages of this reply's steps to it. ``make_context(budget_chars,
    more_room)`` builds the ToolContext for one tool run (the loop sets its ``update_step``).
    ``before_step()`` is awaited before every model turn: it waits for the model if it is being
    loaded again and returns True when it was (the plan then re-reads the context size), and it
    raises UserError when another model is current now. ``clock`` is the reply's clock.

    Text and thinking go to ``sink.on_delta`` as they arrive (a blank line between two steps),
    steps to ``sink.step``, quiet lines for the user to ``sink.notice``.

    Returns a result like the completer's: ``content`` and ``reasoning`` are everything that
    was passed on, ``stats`` the figures of all steps together (``steps`` = model turns),
    ``toolCalls`` is empty. When the reply ends without any answer text because the model
    stumbled, ``problem`` says how: ``"call-unreadable"`` (it wrote a tool call nobody could
    read) or ``"cut-in-call"`` (the context ended inside a call).

    Raises what ``complete`` and ``before_step`` raise (a full context, an unreachable
    llama-server, a changed model: none of these is retried), ``asyncio.TimeoutError`` when the
    time ran out and even the last short request wrote nothing, and ``CancelledError`` when the
    reply is stopped (whatever was awaited is cancelled first)."""
    return await _Run(complete, model_id, history, plan, sink, make_context, before_step, clock).go()


class _Run:
    """The state of one ``run_loop`` call."""

    def __init__(self, complete: Complete, model_id: str, history: list[dict], plan: RunPlan, sink: StepSink,
                 make_context: Callable[[int, bool], ToolContext], before_step: Callable[[], Awaitable[bool]],
                 clock: Callable[[], float]):
        self.complete = complete
        self.model_id = model_id
        self.history = list(history)
        self.plan = plan
        self.sink = sink
        self.make_context = make_context
        self.before_step = before_step
        self.clock = clock

        self.tools: dict[str, Tool] = {t.spec.name: t for t in plan.tools}
        self.specs = [t.spec for t in plan.tools]
        self.tools_array = [s.openai() for s in self.specs]
        self.screen = plan.max_actions is not None
        self.choice: Any = "auto"
        if plan.force_tool and plan.force_tool in self.tools:
            self.choice = {"type": "function", "function": {"name": plan.force_tool}}

        self.run: list[dict] = []  # the messages of this reply's steps
        self.shots: list[_Shot] = []
        self.rounds = self.actions = self.bad = self.refused = self.failures = self.repeats = 0
        self.last_call: tuple[str, str] | None = None
        self.used: Counter[str] = Counter()  # runs per tool
        self.used_tokens = 0  # tool results so far, against plan.tool_tokens
        self.no_think = False  # thinking is switched off for the requests that are left
        self.rescue = False  # the model stumbled twice: one short forced answer
        self.guard = False  # a screen run that ran out of context: a short summary
        self.problem = ""
        self.step: dict | None = None  # the step whose tool is running
        self.step_n = 0

        self.gate = texts.MarkupGate()
        self.content = ""  # all text passed on to the sink
        self.reasoning = ""
        self.turn_content = ""  # the same, of the model turn that is being written
        self.turn_reasoning = ""
        self.gap_content = self.gap_reasoning = False

        self.timer = _Timer(clock, plan.max_seconds)
        self.t0 = clock()
        self.turns = 0  # model turns that came back
        self.last_prompt: int | None = None
        self.completion_tokens = 0
        self.have_completion = False
        self.thinking_ms = 0
        self.generation_seconds = 0.0
        # The prompt of the next request: the real figure of the last turn plus an estimate of
        # what was added since; an estimate of everything until there is a real figure.
        self.real_prompt: int | None = None
        self.turn_tokens: int | None = None  # what the last turn wrote (it becomes a call message)
        self.pending = 0
        self.history_estimate = texts.est_messages_tokens(self.history) + texts.est_tools_tokens(self.specs)

    # -- the loop ------------------------------------------------------------------------

    async def go(self) -> dict:
        while True:
            await self._check_model()
            if self.plan.compact:
                self._compact()
            self._check_room()
            self._begin_turn()
            try:
                raw = await _within(self.timer, self.complete(self.model_id, self.history + self.run,
                                                              self._on_delta, extra=self._extra()))
            except _TimeUp:
                self._end_turn()
                return await self._time_up(bool(self.turn_content.strip()))
            except ModelOutputError:
                self._end_turn()
                self.problem = "call-unreadable"
                if self._stumbled():
                    return self._result("stop")
                continue
            self._end_turn()
            raw = raw if isinstance(raw, dict) else {}
            self._add_stats(raw)
            finish = raw.get("finishReason") if isinstance(raw.get("finishReason"), str) else ""
            calls = [] if self.choice == "none" else [c for c in raw.get("toolCalls") or () if isinstance(c, dict)]
            wrote = bool(self.turn_content.strip())
            cut = bool(calls) and finish == "length"
            if not wrote and (not calls or cut):
                # Nothing a reader can use: no text and no call (reported for small models right
                # after a tool result), only thinking, only call markup that was held back, or
                # a call the context cut off.
                self.problem = "cut-in-call" if cut else "call-unreadable" if self.gate.held() else self.problem
                if self._stumbled(futile=finish == "length" and not calls and bool(self.turn_reasoning.strip())):
                    return self._result(finish)
                continue
            if not calls or cut:
                return self._result(finish)  # the answer (a call that was cut off is never run)
            if await self._call(calls[0]):  # further calls of the same turn are dropped
                return await self._time_up(False)

    async def _check_model(self) -> None:
        self.timer.pause()  # loading the model does not count
        try:
            reloaded = await self.before_step()
        finally:
            self.timer.resume()
        if not reloaded:
            return
        if self.plan.refresh is not None:
            n_ctx = _as_int(await self.plan.refresh())
            if n_ctx and n_ctx > 0:
                self.plan.n_ctx = n_ctx
        if self.screen and self.choice != "none":  # what is on the screen was left alone meanwhile
            self._end_screen(texts.SCREEN_RELOADED)

    def _check_room(self) -> None:
        """Screen runs: end the run while there is still room for the summary."""
        if not self.screen or self.choice == "none":
            return
        need = self._prompt() + texts.PICTURE_TOKENS + GUARD_REPLY_TOKENS + GUARD_MARGIN
        if need > self.plan.n_ctx:
            self.guard = True
            self._end_screen(texts.SCREEN_NO_CONTEXT)

    def _extra(self) -> dict:
        """The request fields of the next step. llama.cpp counts thinking in max_tokens, and the
        models Architect is made for think by default: so a step that may think gets room for its
        thinking budget and for the call or answer after it, a forced call thinks briefly, and
        an answer forced with little room left thinks little."""
        plan = self.plan
        free = plan.n_ctx - self._prompt() - STEP_HEADROOM
        extra = dict(plan.step_extra)
        kwargs = extra.get("chat_template_kwargs")
        thinks = not self.no_think and not (isinstance(kwargs, dict) and kwargs.get("enable_thinking") is False)
        budget = _budget_of(extra) if thinks else None
        if self.guard:
            max_tokens = min(GUARD_SUMMARY_TOKENS, plan.n_ctx - self._prompt() - GUARD_SUMMARY_HEADROOM)
        elif self.rescue:
            max_tokens = min(RESCUE_MAX_TOKENS, free)
        elif isinstance(self.choice, dict):
            if thinks:
                budget = FORCED_THINK_BUDGET if budget is None else min(budget, FORCED_THINK_BUDGET)
                _set_budget(extra, budget)
            max_tokens = min(FORCED_MAX_TOKENS + (budget or 0), free)
        else:
            cap = plan.step_max_tokens or STEP_MAX_TOKENS
            if thinks and self.choice == "none" and free < LOW_ROOM:
                small = max(MIN_MAX_TOKENS, free // 3)
                budget = small if budget is None else min(budget, small)
                _set_budget(extra, budget)
            if budget is not None:
                cap = max(cap, budget + ANSWER_ROOM)
            max_tokens = min(cap, free)
        extra.update(tools=self.tools_array, tool_choice=self.choice, parallel_tool_calls=False,
                     max_tokens=max(MIN_MAX_TOKENS, max_tokens))
        if self.no_think:
            kwargs = extra.get("chat_template_kwargs")
            extra["chat_template_kwargs"] = {**(kwargs if isinstance(kwargs, dict) else {}), "enable_thinking": False}
            for key in EFFORT_FIELDS:  # (the reply's thinking level: a template may refuse it with thinking off)
                extra.pop(key, None)
        elif (TOOL_REASONING_BUDGET is not None and self.choice != "none"
              and not any(key in extra for key in EFFORT_FIELDS)):
            extra["reasoning_budget_tokens"] = TOOL_REASONING_BUDGET
        return extra

    def _stumbled(self, futile: bool = False) -> bool:
        """The rescue ladder. True: the reply ends here. ``futile``: the same request would fail
        the same way (it only thought until max_tokens): straight to the short answer."""
        self.failures += 1
        if futile:
            self.failures = max(self.failures, 2)
        if self.failures == 1:
            return False  # the same request once more
        self._notice(texts.NOTICE_TROUBLE)
        if self.failures == 2:  # one short request that can only answer, without thinking
            self.choice = "none"
            self.no_think = self.rescue = True
            return False
        return True

    async def _time_up(self, has_answer: bool) -> dict:
        """The reply's time is over. With answer text after the last step it ends there;
        otherwise the model gets one short request to answer with what it has."""
        minutes = max(1, int(self.plan.max_seconds / 60 + 0.5))
        if self.screen:
            self._end_screen(texts.SCREEN_TIME_LIMIT.format(minutes=minutes))
        else:
            self._notice(texts.NOTICE_TIME_LIMIT.format(minutes=minutes))
            self.choice = "none"
        if has_answer:
            return self._result("stop")
        self.timer.restart(FINAL_SECONDS)
        await self._check_model()
        self.no_think = True
        extra = self._extra()
        extra["max_tokens"] = max(MIN_MAX_TOKENS, min(FINAL_MAX_TOKENS, extra["max_tokens"]))
        self._begin_turn()
        try:
            raw = await _within(self.timer, self.complete(self.model_id, self.history + self.run, self._on_delta,
                                                          extra=extra))
        except _TimeUp:
            self._end_turn()
            if self.content.strip():
                return self._result("stop")
            raise asyncio.TimeoutError from None
        except ModelOutputError:
            self._end_turn()
            self.problem = "call-unreadable"
            return self._result("stop")
        self._end_turn()
        raw = raw if isinstance(raw, dict) else {}
        self._add_stats(raw)
        if not self.turn_content.strip() and self.gate.held():
            self.problem = "call-unreadable"
        return self._result(raw.get("finishReason") if isinstance(raw.get("finishReason"), str) else "")

    # -- text ----------------------------------------------------------------------------

    def _begin_turn(self) -> None:
        self.gate.reset()
        self.turn_content = self.turn_reasoning = ""
        # Text after a step starts a new paragraph, in the answer and in the thinking.
        self.gap_content, self.gap_reasoning = bool(self.content), bool(self.reasoning)

    def _end_turn(self) -> None:
        self._emit(self.gate.flush(), "")

    def _on_delta(self, content: Any, reasoning: Any) -> None:
        self._emit(self.gate.feed(content) if isinstance(content, str) and content else "",
                   reasoning if isinstance(reasoning, str) else "")

    def _emit(self, content: str, reasoning: str) -> None:
        if content:
            self.turn_content += content
            if self.gap_content:
                content, self.gap_content = _gap(self.content) + content, False
            self.content += content
        if reasoning:
            self.turn_reasoning += reasoning
            if self.gap_reasoning:
                reasoning, self.gap_reasoning = _gap(self.reasoning) + reasoning, False
            self.reasoning += reasoning
        if content or reasoning:
            self.sink.on_delta(content, reasoning)

    def _notice(self, text: str) -> None:
        if text:
            self.sink.notice(text)

    def _end_screen(self, reason: str) -> None:
        self.choice = "none"
        self._notice(texts.NOTICE_SCREEN_ENDED.format(reason=reason))

    # -- figures -------------------------------------------------------------------------

    def _prompt(self) -> int:
        """About how many tokens the next request's prompt is."""
        if self.real_prompt is None:
            return self.history_estimate + texts.est_messages_tokens(self.run)
        return max(0, self.real_prompt + self.pending)

    def _add_stats(self, raw: dict) -> None:
        stats = raw.get("stats") if isinstance(raw.get("stats"), dict) else {}
        self.turns += 1
        prompt, completion = _as_int(stats.get("promptTokens")), _as_int(stats.get("completionTokens"))
        if prompt is not None and prompt > 0:
            self.last_prompt = self.real_prompt = prompt
            self.pending = 0
        else:
            self.real_prompt = None
        self.turn_tokens = completion
        if completion is not None and completion >= 0:
            self.completion_tokens += completion
            self.have_completion = True
            rate = stats.get("tokensPerSecond")
            if isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate > 0:
                self.generation_seconds += completion / rate
        thinking = _as_int(stats.get("thinkingMs"))
        if thinking is not None and thinking > 0:
            self.thinking_ms += thinking

    def _stats(self) -> dict:
        stats: dict[str, Any] = {}
        if self.last_prompt is not None:
            stats["promptTokens"] = self.last_prompt  # the context in use
        if self.have_completion:
            stats["completionTokens"] = self.completion_tokens
            if self.generation_seconds > 0:
                stats["tokensPerSecond"] = round(self.completion_tokens / self.generation_seconds, 2)
        stats["durationMs"] = max(0, int(round((self.clock() - self.t0) * 1000)))
        if self.thinking_ms:
            stats["thinkingMs"] = self.thinking_ms
        stats["steps"] = self.turns
        return stats

    def _result(self, finish: str) -> dict:
        has_text = bool(self.content.strip())
        if self.failures >= 3 and has_text:
            finish = "stop"  # ends as a normal reply; the notice says it may be incomplete
        out: dict[str, Any] = {"content": self.content, "reasoning": self.reasoning,
                               "finishReason": "stop" if finish in ("", "tool_calls") else finish,
                               "stats": self._stats(), "toolCalls": []}
        if not has_text and self.problem:
            out["problem"] = self.problem
        return out

    # -- one tool call -------------------------------------------------------------------

    async def _call(self, call: dict) -> bool:
        """Carry out the model's call and put it and its result into the run. True: the reply's
        time ran out while the tool ran."""
        plan = self.plan
        self.rounds += 1
        self.choice = "auto"  # a forced first call is forced once
        if self.turn_tokens is not None:  # what the model just wrote is part of the next prompt
            self.pending += self.turn_tokens
        name = call.get("name") if isinstance(call.get("name"), str) else ""
        tool = self.tools.get(name)
        args = _parse_args(call.get("arguments"))
        # What goes back into the request must be valid whatever the model wrote: llama-server
        # refuses the whole request when an earlier call has arguments that are not JSON.
        stored_name = name if texts.TOOL_NAME_RE.fullmatch(name) else texts.UNKNOWN_TOOL_NAME
        stored_args = json.dumps(args, ensure_ascii=False) if args is not None else "{}"
        call_id = call.get("id") if isinstance(call.get("id"), str) else ""
        if not call_id or len(call_id) > 64 or not call_id.isprintable():
            call_id = f"call_{self.rounds}"
        valid = tool is not None and args is not None
        key = (stored_name, stored_args)
        repeated = valid and not self.screen and key == self.last_call
        self.repeats = self.repeats + 1 if repeated else 0
        self.last_call = key if valid else None

        step = self._new_step(tool, name, stored_name, args)
        time_up = skipped = False
        if tool is None:
            result = ToolResult(texts.unknown_tool(name, self.specs), ok=False, invalid=True,
                                error=texts.STEP_UNKNOWN_TOOL)
        elif args is None:
            result = ToolResult(texts.unreadable_input(tool.spec), ok=False, invalid=True,
                                error=texts.STEP_UNREADABLE)
        elif self.used[name] >= plan.per_tool.get(name, math.inf):
            result = ToolResult(texts.PER_TOOL_LIMIT.format(name=name), ok=False, error=texts.STEP_LIMIT)
            skipped = True
            self.choice = "none"
            self._notice(texts.NOTICE_STEP_LIMIT.format(n=self.rounds - 1))
        elif repeated:
            result = ToolResult(texts.REPEATED_CALL, ok=False, error=texts.STEP_REPEAT)
            skipped = True
            if self.repeats >= MAX_REPEATS:
                self.choice = "none"
                self._notice(texts.NOTICE_TROUBLE)
        else:
            left = min(plan.tool_tokens - self.used_tokens, plan.n_ctx - self._prompt() - plan.reserve)
            if not self.screen and left < texts.TOOL_RUN_MIN_TOKENS:
                result = ToolResult(texts.NO_ROOM, ok=False, error=texts.STEP_NO_ROOM)
                skipped = True
                self.choice = "none"
            else:
                result, time_up = await self._run_tool(tool, args, step, left)

        if result.acted:
            self.actions += 1
        self.bad = self.bad + 1 if result.invalid else 0
        if result.refused:
            self.refused += 1
        told = ""  # the last line of the result when this was the last call the reply gets
        if result.end_run:
            self._notice(result.end_run)
            self.choice = "none"
        elif result.last:
            self.choice = "none"
        elif self.choice != "none" and not time_up:
            told = self._limit_reached()

        text = await self._verify(result.text if isinstance(result.text, str) else str(result.text or ""))
        images = [u for u in result.images or () if isinstance(u, str) and u]
        note = await self._verify(result.image_note) if images and isinstance(result.image_note, str) else ""
        if told and note:
            note = f"{note} {told}"
        elif told:
            text = f"{text.rstrip()}\n\n{told}" if text.strip() else told

        step["status"] = "done" if result.ok else "refused" if result.refused or skipped else "error"
        if result.ok and tool is not None:
            step["title"], detail = self._describe(tool, args or {}, True)
            if detail:
                step["detail"] = detail[:MAX_STEP_DETAIL]
        if result.summary:
            step["result"] = result.summary
        if result.error and not result.ok:
            step["error"] = result.error
        if result.acted:
            step["acted"] = True
        step.pop("ask", None)
        for field, value in (result.step or {}).items():
            if field not in ("id", "status"):
                step[field] = value
        self.step = None
        self.sink.step(dict(step), list(result.sources or ()))

        self._append(call_id, stored_name, stored_args, text, images, note, result.short_note or "")
        self.used_tokens += texts.est_tokens(text)
        return time_up

    def _limit_reached(self) -> str:
        """Check the counters after a call. When one is at its limit: the next request only
        answers, the user gets the notice, and the sentence for the model is returned."""
        plan = self.plan
        if self.screen:
            if plan.max_actions is not None and self.actions >= plan.max_actions:
                reason = texts.SCREEN_ACTION_LIMIT.format(n=plan.max_actions)
            elif self.refused >= MAX_REFUSALS:
                reason = texts.SCREEN_REFUSED
            elif self.bad >= MAX_BAD_CALLS or self.rounds >= max(1, plan.max_rounds):
                reason = texts.SCREEN_CIRCLES
            else:
                return ""
            self._end_screen(reason)
            return texts.LIMIT_REACHED
        if self.bad >= MAX_BAD_CALLS:
            self._notice(texts.NOTICE_TROUBLE)
        elif self.rounds >= max(1, plan.max_rounds):
            self._notice(texts.NOTICE_STEP_LIMIT.format(n=self.rounds))
        else:
            return ""
        self.choice = "none"
        return texts.LIMIT_REACHED

    def _new_step(self, tool: Tool | None, name: str, stored_name: str, args: dict | None) -> dict:
        self.step_n += 1
        if tool is not None:
            kind = tool.spec.kind
            title, detail = self._describe(tool, args or {}, False)
        else:  # (the name is the model's own text: it is shown, but tidied)
            kind, title, detail = "other", "Tried to use a tool", clean_name(name, 60)
        step = {"id": f"s{self.step_n}", "kind": kind, "tool": stored_name, "status": "running", "title": title,
                "detail": detail[:MAX_STEP_DETAIL]}
        self.sink.step(dict(step))
        return step

    @staticmethod
    def _describe(tool: Tool, args: dict, done: bool) -> tuple[str, str]:
        try:
            title, detail = tool.describe(args, done)
            if isinstance(title, str) and title and isinstance(detail, str):
                return title, detail
        except Exception as exc:  # noqa: BLE001 - a title must never end a reply
            log.debug("Tool %s could not describe a call: %s", tool.spec.name, type(exc).__name__)
        return tool.spec.name, ""

    async def _run_tool(self, tool: Tool, args: dict, step: dict, left: int) -> tuple[ToolResult, bool]:
        plan = self.plan
        name = tool.spec.name
        self.used[name] += 1
        if self.screen:  # (no share for tool text: screenshots dominate, see _check_room)
            budget, more_room = max(0, plan.n_ctx - self._prompt() - plan.reserve) * 3, True
        else:
            budget = max(0, left) * 3
            more_room = left >= 2 * math.ceil(texts.part_chars(plan.budget_ctx) / 3)
        ctx = self.make_context(budget, more_room)
        ctx.update_step = self._update_step
        before = _by_number(ctx.reply_sources, copies=True)
        self.step = step
        started = self.clock()
        time_up = False
        try:
            result = await _within(self.timer, tool.run(args, ctx))
            if not isinstance(result, ToolResult):
                raise TypeError("a tool must return a ToolResult")
            # A tool may change a source the reply already has in place (read_page marks the
            # page it opened as read). The sink only hears of sources it is handed, so those
            # go along with the new ones.
            mentioned = _by_number(result.sources or ())
            changed = [copy.deepcopy(source) for n, source in _by_number(ctx.reply_sources).items()
                       if n in before and n not in mentioned and source != before[n]]
            if changed:
                result.sources = [*changed, *(result.sources or ())]
        except _TimeUp:
            result, time_up = ToolResult(texts.TOOK_TOO_LONG, ok=False, error=texts.STEP_TOO_LONG), True
        except Exception as exc:  # noqa: BLE001 - a tool that breaks must not end the reply
            # Only these three facts: arguments, addresses, file names, titles and typed text
            # must never reach the log, which paired devices can read.
            log.warning("Tool %s failed in step %s: %s", name, step["id"], type(exc).__name__)
            result = ToolResult(texts.TOOL_CRASHED, ok=False, error=texts.STEP_CRASHED)
        finally:
            self.timer.resume()  # (a step that was still waiting for the user when it ended)
        step["ms"] = max(0, int(round((self.clock() - started) * 1000)))
        return result, time_up

    def _update_step(self, **fields: Any) -> None:
        """``ToolContext.update_step``: the running tool changes its own step, for example
        ``update_step(status="waiting", ask="...")``. While a step waits for the user the
        reply's clock stands still."""
        step = self.step
        if step is None:
            return
        for field, value in fields.items():
            if field != "id":
                step[field] = value[:MAX_STEP_DETAIL] if field == "detail" and isinstance(value, str) else value
        if step.get("status") == "waiting":
            self.timer.pause()
        else:
            self.timer.resume()
            step.pop("ask", None)
        self.sink.step(dict(step))

    async def _verify(self, text: str) -> str:
        """The control-token check on the model's own tokenizer (see RunPlan.verify)."""
        if self.plan.verify is None or not text:
            return text
        try:
            checked = await self.plan.verify(text)
        except Exception as exc:  # noqa: BLE001 - without the check, defang alone applies
            log.debug("The control-token check failed: %s", type(exc).__name__)
            return text
        return checked if isinstance(checked, str) else text

    # -- the messages of the run ---------------------------------------------------------

    def _append(self, call_id: str, name: str, arguments: str, text: str, images: list[str], note: str,
                short: str) -> None:
        """Add one step to the run: the model's call, the tool's result, and the pictures."""
        plan = self.plan
        # The text the model wrote before the call stays in the visible reply, but it is not
        # sent back: Gemma's template would replay it after the tool result, as if it were the
        # answer. The thinking of this step is sent back (both vendors ask for that).
        call_message: dict[str, Any] = {
            "role": "assistant", "content": plan.call_content if isinstance(plan.call_content, str) else "",
            "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}]}
        if self.turn_reasoning.strip():
            call_message["reasoning_content"] = self.turn_reasoning
        call_index = len(self.run)
        self.run.append(call_message)
        if self.turn_tokens is None:
            self.pending += texts.est_message_tokens(call_message)
        parts = [{"type": "image_url", "image_url": {"url": url}} for url in images]
        in_tool = bool(parts) and plan.image_role == "tool"
        tool_message: dict[str, Any] = {"role": "tool", "tool_call_id": call_id, "name": name, "content": text}
        if in_tool:
            tool_message["content"] = [{"type": "text", "text": _join(text, note)}, *parts]
        added = [tool_message]
        if parts and not in_tool:
            added.append({"role": "user", "content": [*parts, {"type": "text", "text": note}] if note else parts})
        if parts:
            if self.shots and not self.shots[-1].removed:
                self._shorten(self.shots[-1])  # only the newest caption restates the task
            self.shots.append(_Shot(call_index, len(self.run) + len(added) - 1, text, short, parts, in_tool,
                                    call_id, name))
        self.run.extend(added)
        self.pending += texts.est_messages_tokens(added)

    def _replace(self, index: int, message: dict) -> None:
        """Put ``message`` in the place of a message of the run (never changed in place: a
        request that is being sent holds the old one)."""
        self.pending += texts.est_message_tokens(message) - texts.est_message_tokens(self.run[index])
        self.run[index] = message

    def _shorten(self, shot: _Shot) -> None:
        if not shot.short:
            return
        if shot.in_tool:
            content: list[dict] = [{"type": "text", "text": _join(shot.text, shot.short)}, *shot.parts]
        else:
            content = [*shot.parts, {"type": "text", "text": shot.short}]
        self._replace(shot.index, {**self.run[shot.index], "content": content})

    def _compact(self) -> None:
        """Screen runs: when one picture more than ``plan.keep_images`` is in the run, the two
        oldest are taken out and the thinking of the steps before the ones that are kept goes
        with them. Done in pairs, so the part of the prompt llama.cpp has cached changes only at
        every second step."""
        live = [s for s in self.shots if not s.removed]
        keep = max(1, self.plan.keep_images)
        if len(live) <= keep:
            return
        drop = len(live) - max(1, keep - 1)
        for shot in live[:drop]:
            shot.removed = True
            if shot.in_tool:
                self._replace(shot.index, {"role": "tool", "tool_call_id": shot.call_id, "name": shot.name,
                                           "content": _join(shot.text, shot.short, texts.SCREENSHOT_REMOVED)})
            else:
                self._replace(shot.index, {"role": "user", "content": texts.SCREENSHOT_REMOVED})
        for index in range(live[drop].call_index):
            message = self.run[index]
            if message.get("role") == "assistant" and "reasoning_content" in message:
                self._replace(index, {k: v for k, v in message.items() if k != "reasoning_content"})


def _budget_of(extra: dict) -> int | None:
    """The thinking budget a request carries (llama.cpp reads reasoning_budget_tokens first), or
    None when its thinking is not capped."""
    for key in ("reasoning_budget_tokens", "thinking_budget_tokens"):
        value = extra.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return None


def _set_budget(extra: dict, tokens: int) -> None:
    extra.pop("reasoning_budget_tokens", None)
    extra["thinking_budget_tokens"] = tokens
    extra.setdefault("reasoning_budget_message", EFFORT_BUDGET_MESSAGE)
