"""Stand-ins for the tools, for tests that must not touch the network or a model.

* ``FakeSearch`` and ``FakePages`` take the place of ``architect.websearch.Search`` and
  ``architect.tools.web.PageReader`` (same methods, canned answers, every call recorded).
* ``ScriptedCompleter`` takes the place of the chat engine's completer: it answers with the
  results it was given, one per call, and records what it was asked.
* ``FakeTool`` is a ``Tool`` with canned results.
* ``tool_context`` builds a ``ToolContext`` with sensible defaults.
* ``LocalSite`` is a small web server on this PC with canned answers, and ``FakeResolver`` /
  ``local_session`` make made-up public names lead to it, so the real address checks stay in
  the way of every test request.

Nothing here opens a connection that leaves this PC.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import socket
from collections.abc import Callable, Sequence
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.abc import AbstractResolver

from architect import netguard
from architect.tools import Source, ToolContext, ToolResult, ToolSpec
from architect.tools.web import PageError, PageText
from architect.websearch import Hit, SearchOutcome, SearchUnavailable

# ---------------------------------------------------------------------------
# The network
# ---------------------------------------------------------------------------


class FakeResolver(AbstractResolver):
    """Resolves made-up names for tests. ``table`` maps a host name to a list of addresses; an
    address is ``"93.184.216.34"`` or ``("127.0.0.1", port)``, where the port replaces the one
    aiohttp asked for (aiohttp connects to exactly what its resolver returns, so
    ``http://public.example/`` can be served by a local test server on any port). A name that
    is not in the table does not exist."""

    def __init__(self, table: dict[str, Sequence[Any]] | None = None) -> None:
        self.table = dict(table or {})
        self.asked: list[str] = []

    async def resolve(self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET) -> list[Any]:
        self.asked.append(host)
        if host not in self.table:
            raise OSError(f"no such name: {host}")
        out = []
        for entry in self.table[host]:
            address, to_port = entry if isinstance(entry, tuple) else (entry, port)
            out.append({"hostname": host, "host": address, "port": to_port,
                        "family": socket.AF_INET6 if ":" in address else socket.AF_INET, "proto": 0,
                        "flags": socket.AI_NUMERICHOST})
        return out

    async def close(self) -> None:
        pass


class _Mixed(AbstractResolver):
    """The names in ``local`` lead straight to the test server; every other name goes through
    the real ``PublicOnlyResolver``, with ``guarded`` as the DNS behind it."""

    def __init__(self, local: dict[str, Sequence[Any]], guarded: dict[str, Sequence[Any]]) -> None:
        self.local = FakeResolver(local)
        self.guarded = netguard.PublicOnlyResolver(FakeResolver(guarded))

    async def resolve(self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET) -> list[Any]:
        return await (self.local if host in self.local.table else self.guarded).resolve(host, port, family)

    async def close(self) -> None:
        pass


def local_session(port: int, *names: str, user_agent: str = "ArchitectLocalAI/test",
                  extra: dict[str, Sequence[Any]] | None = None,
                  guarded: dict[str, Sequence[Any]] | None = None) -> aiohttp.ClientSession:
    """A session from ``netguard.make_session`` in which ``names`` (default ``public.example``)
    lead to the local test server on ``port``; ``extra`` adds names with addresses of their own
    (a port on which nothing listens, say). Everything else about the session is real: the
    address check of every hop, no cookies, no proxy.

    ``guarded`` is a made-up DNS for all other names, behind the real ``PublicOnlyResolver``:
    ``{"rebind.example": ["10.0.0.1"]}`` is a public name that leads into a home network, and is
    refused before any connection. A name that is nowhere does not exist."""
    table: dict[str, Sequence[Any]] = {name: [("127.0.0.1", port)] for name in (names or ("public.example",))}
    table.update(extra or {})
    return netguard.make_session(user_agent=user_agent, resolver=_Mixed(table, dict(guarded or {})))


class LocalSite:
    """A web server on this PC (plain HTTP, any free port) with canned answers.

    ``routes`` maps a path to an answer: a text (an HTML page), bytes, a
    ``(status, content_type, body)`` or ``(status, content_type, body, headers)`` tuple, or a
    callable ``(request) -> one of those`` (sync or async; it may also return an aiohttp
    response). A path that is not there answers 404. ``requests`` keeps what arrived:
    ``{"method", "host", "path", "query", "headers", "form"}``.

    Use it as ``async with LocalSite({...}) as site:``; ``site.session("public.example")`` is a
    guarded session in which that name leads here, and ``await site.hang()`` inside a callable
    waits until the test is over (a site that never answers)."""

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self.routes: dict[str, Any] = dict(routes or {})
        self.port = 0
        self.requests: list[dict[str, Any]] = []
        self._closing = asyncio.Event()
        self._runner: web.AppRunner | None = None
        self._sessions: list[aiohttp.ClientSession] = []

    async def __aenter__(self) -> LocalSite:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._serve)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        tcp = web.TCPSite(self._runner, "127.0.0.1", 0)
        await tcp.start()
        self.port = self._runner.addresses[0][1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._closing.set()
        for session in self._sessions:
            await session.close()
        if self._runner is not None:
            await self._runner.cleanup()

    async def hang(self) -> None:
        try:
            await asyncio.wait_for(self._closing.wait(), 30)
        except asyncio.TimeoutError:
            pass

    def session(self, *names: str, user_agent: str = "ArchitectLocalAI/test",
                extra: dict[str, Sequence[Any]] | None = None,
                guarded: dict[str, Sequence[Any]] | None = None) -> aiohttp.ClientSession:
        """A guarded session (``local_session``) that is closed with the site."""
        session = local_session(self.port, *names, user_agent=user_agent, extra=extra, guarded=guarded)
        self._sessions.append(session)
        return session

    def paths(self, host: str | None = None) -> list[str]:
        return [r["path"] for r in self.requests if host is None or r["host"].split(":")[0] == host]

    async def _serve(self, request: web.Request) -> web.StreamResponse:
        form = dict(await request.post()) if request.method == "POST" else {}
        self.requests.append({"method": request.method, "host": request.headers.get("Host", ""),
                              "path": request.path, "query": dict(request.query),
                              "headers": dict(request.headers), "form": form})
        answer = self.routes.get(request.path)
        if callable(answer):
            answer = answer(request)
            if inspect.isawaitable(answer):
                answer = await answer
        if answer is None:
            return web.Response(status=404, text="Not found")
        if isinstance(answer, web.StreamResponse):
            return answer
        status, content_type, body, headers = 200, "text/html; charset=utf-8", answer, {}
        if isinstance(answer, tuple):
            status, content_type, body = answer[:3]
            headers = dict(answer[3]) if len(answer) > 3 else {}
        if isinstance(body, str):
            body = body.encode("utf-8")
        if content_type:
            headers["Content-Type"] = content_type
        return web.Response(status=status, body=body, headers=headers)


def closed_port() -> int:
    """A port of this PC on which nothing listens (it was free a moment ago)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# ---------------------------------------------------------------------------
# Search and pages
# ---------------------------------------------------------------------------


def hits(count: int = 5, *, site: str = "example{i}.org", start: int = 1) -> list[Hit]:
    """``count`` made-up results, each from its own site."""
    return [Hit(f"Result {i}", f"https://{site.format(i=i)}/page-{i}", f"Snippet of result {i}.")
            for i in range(start, start + count)]


class FakeSearch:
    """``Search`` without the network. ``answers`` are used one per call, the last one again
    and again: a list of ``Hit`` (results), ``[]`` (really nothing found), a ``SearchOutcome``,
    or an exception such as ``SearchUnavailable("...")`` to raise."""

    def __init__(self, answers: Sequence[Any] | None = None, *, provider: tuple[str, str] = ("duckduckgo", "DuckDuckGo"),
                 wikipedia_only: bool = False) -> None:
        self.answers: list[Any] = list(answers) if answers is not None else [hits()]
        self.provider = provider
        self.wikipedia_only = wikipedia_only
        self.calls: list[dict[str, Any]] = []
        self.providers: list[dict[str, Any]] = [
            {"id": "duckduckgo", "name": "DuckDuckGo", "state": "ok", "message": "DuckDuckGo: working", "until": ""},
            {"id": "mojeek", "name": "Mojeek", "state": "unknown", "message": "Mojeek: not tried yet", "until": ""},
            {"id": "wikipedia", "name": "Wikipedia", "state": "unknown", "message": "Wikipedia: not tried yet",
             "until": ""}]
        self.is_offline = False
        self.tested = 0
        self.probed: list[Any] = []
        self.closed = False

    async def search(self, query: str, *, count: int = 5, lang: str = "en") -> SearchOutcome:
        self.calls.append({"query": query, "count": count, "lang": lang})
        answer = self.answers[min(len(self.calls), len(self.answers)) - 1] if self.answers else []
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, SearchOutcome):
            return answer
        return SearchOutcome(list(answer)[:count], self.provider[0], self.provider[1], self.wikipedia_only)

    def health(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self.providers)

    def offline(self) -> bool:
        return self.is_offline

    async def test(self) -> list[dict[str, Any]]:
        self.tested += 1
        return self.health()

    async def probe(self, save_dir: Any = None) -> list[dict[str, Any]]:
        self.probed.append(save_dir)
        return [{"id": p["id"], "name": p["name"], "ua": "browser", "status": 200, "results": 5, "blocked": False,
                 "error": "", "saved": ""} for p in self.providers]

    async def close(self) -> None:
        self.closed = True


def unavailable(message: str = "Web search isn't available right now. Try again in a while.") -> SearchUnavailable:
    return SearchUnavailable(message)


class FakePages:
    """``PageReader`` without the network. ``pages`` maps an address to its text, to a
    ``(title, text)`` pair, to a ``PageText``, or to an exception (``PageError("...")``) to
    raise. An address that is not there is "not answering"."""

    def __init__(self, pages: dict[str, Any] | None = None) -> None:
        self.pages: dict[str, Any] = dict(pages or {})
        self.calls: list[str] = []
        self.closed = False

    async def read(self, url: str) -> PageText:
        self.calls.append(url)
        page = self.pages.get(url)
        if page is None:
            raise PageError("That site isn't answering.")
        if isinstance(page, BaseException):
            raise page
        if isinstance(page, PageText):
            return page
        title, text = page if isinstance(page, tuple) else ("", page)
        return PageText(url, title, text)

    async def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# The tool loop
# ---------------------------------------------------------------------------


def tool_context(*, user_texts: Sequence[str] = (), reply_sources: list[Source] | None = None,
                 earlier_sources: Sequence[list[Source]] = (), budget_chars: int = 24000, more_room: bool = True,
                 n_ctx: int = 32768, from_pc: bool = True, update_step: Callable[..., None] | None = None,
                 chat_id: str = "c0ffee00", message_id: str = "m0000001", run_id: str = "0123456789ab",
                 model_id: str = "test-model") -> ToolContext:
    """A ``ToolContext`` as the loop would hand it to a tool. ``reply_sources`` is the live list
    of the reply's sources: ``next_n`` answers the next free number in it, and
    ``ctx.steps`` (added for tests) collects what the tool passed to ``update_step``."""
    sources: list[Source] = reply_sources if reply_sources is not None else []
    steps: list[dict[str, Any]] = []
    ctx = ToolContext(
        chat_id=chat_id, message_id=message_id, run_id=run_id, from_pc=from_pc, model_id=model_id, n_ctx=n_ctx,
        budget_chars=budget_chars, more_room=more_room, user_texts=list(user_texts), reply_sources=sources,
        earlier_sources=[list(reply) for reply in earlier_sources],
        next_n=lambda: max((s.get("n", 0) for s in sources), default=0) + 1,
        update_step=update_step or (lambda **fields: steps.append(fields)))
    ctx.steps = steps  # type: ignore[attr-defined]
    return ctx


def call(name: str, arguments: Any = None, call_id: str = "call_1") -> dict[str, str]:
    """One tool call as the completer reports it (``arguments`` as the raw string)."""
    import json

    raw = arguments if isinstance(arguments, str) else json.dumps(arguments if arguments is not None else {})
    return {"id": call_id, "name": name, "arguments": raw}


def said(content: str = "", *, reasoning: str = "", calls: Sequence[dict] = (), finish: str | None = None,
         prompt: int = 100, completion: int = 10) -> dict[str, Any]:
    """One result of the completer, in the shape of ``llamasrv``'s chat result."""
    return {"content": content, "reasoning": reasoning,
            "finishReason": finish or ("tool_calls" if calls else "stop"),
            "stats": {"promptTokens": prompt, "completionTokens": completion, "durationMs": 10},
            "toolCalls": [dict(c) for c in calls]}


class ScriptedCompleter:
    """A completer that answers from a script. Each entry is a result (see ``said``), an
    exception to raise, or a callable ``(model_id, messages, extra) -> result``. The text and
    thinking of a result are sent through ``on_delta`` first, as a real completion would.
    ``requests`` keeps a copy of every call: ``{"model", "messages", "extra"}``. When the
    script is used up, the last entry is used again."""

    def __init__(self, script: Sequence[Any]) -> None:
        self.script = list(script)
        self.requests: list[dict[str, Any]] = []

    async def __call__(self, model_id: str, messages: list[dict], on_delta: Callable[[str, str], None],
                       extra: dict | None = None) -> dict[str, Any]:
        self.requests.append({"model": model_id, "messages": copy.deepcopy(messages),
                              "extra": copy.deepcopy(extra) if extra else {}})
        entry = self.script[min(len(self.requests), len(self.script)) - 1]
        if callable(entry) and not isinstance(entry, BaseException):
            entry = entry(model_id, messages, extra or {})
        if isinstance(entry, BaseException):
            raise entry
        result = copy.deepcopy(entry)
        if result.get("reasoning"):
            on_delta("", result["reasoning"])
        if result.get("content"):
            on_delta(result["content"], "")
        return result


class FakeTool:
    """A ``Tool`` with canned results: a ``ToolResult``, a text, an exception to raise, or a
    callable ``(args, ctx) -> ToolResult`` (sync or async). Used one per call, the last one
    again and again. ``calls`` keeps the arguments of every run."""

    def __init__(self, name: str = "fake_tool", results: Sequence[Any] = ("It worked.",), *, kind: str = "search",
                 parameters: dict | None = None) -> None:
        self.spec = ToolSpec(
            name=name, description=f"A test tool called {name}.", kind=kind,
            parameters=parameters or {"type": "object", "properties": {"text": {"type": "string"}}, "required": []})
        self.results = list(results)
        self.calls: list[dict] = []
        self.contexts: list[ToolContext] = []

    def describe(self, args: dict, done: bool) -> tuple[str, str]:
        return (f"Used {self.spec.name}" if done else f"Using {self.spec.name}"), str(args.get("text", ""))[:200]

    async def run(self, args: dict, ctx: ToolContext) -> ToolResult:
        self.calls.append(copy.deepcopy(args))
        self.contexts.append(ctx)
        entry = self.results[min(len(self.calls), len(self.results)) - 1]
        if callable(entry) and not isinstance(entry, BaseException):
            entry = entry(args, ctx)
            if hasattr(entry, "__await__"):
                entry = await entry
        if isinstance(entry, BaseException):
            raise entry
        return entry if isinstance(entry, ToolResult) else ToolResult(text=str(entry))
