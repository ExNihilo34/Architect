"""Web search: the parsers, the chain of services, and manners.

No test here leaves this PC: the parsers read saved pages (``tests/fixtures/web``), the chain
runs on made-up services and a clock of its own, and the real service classes talk to a small
server on this PC (``fakes_tools.LocalSite``) through the real address checks. One optional test
at the end asks the real services; it runs only with ``ARCHITECT_LIVE_WEB=1``.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from architect import netguard, schema, websearch
from architect.websearch import (
    BROWSER_UA,
    HONEST_UA,
    MSG_DDG_BLOCKED,
    MSG_OFFLINE,
    MSG_SEARXNG_DOWN,
    MSG_SEARXNG_LIMITER,
    MSG_SEARXNG_NO_JSON,
    MSG_SEARXNG_ODD,
    MSG_UNAVAILABLE,
    DuckDuckGo,
    Hit,
    Mojeek,
    Search,
    SearchBlocked,
    SearchFailed,
    SearchUnavailable,
    Wikipedia,
    clean_query,
    parse_duckduckgo,
    parse_mojeek,
    parse_searxng,
    parse_wikipedia,
)
from tests.fakes_tools import LocalSite, closed_port

FIXTURES = Path(__file__).parent / "fixtures" / "web"


def page(name: str) -> str:
    return (FIXTURES / name).read_bytes().decode("utf-8")


def raw(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


# ---------------------------------------------------------------------------
# The parsers
# ---------------------------------------------------------------------------


def test_duckduckgo_results_are_read() -> None:
    hits = parse_duckduckgo(page("ddg_results.html"))
    assert hits is not None
    assert [h.url for h in hits] == [
        "https://example.org/blog/router-mode",
        "https://example.org/blog/presets?page=2&sort=new",
        "https://docs.example.net/server",
        "http://192.168.1.1/admin",  # read here, dropped before anything is shown (see below)
        "https://forum.example.com/t/123",
        "https://wiki.example.org/Router_mode",
        "https://news.example.com/2026/router",
        "https://blog.example.io/router",
    ]
    assert hits[0].title == "llama-server router mode explained"
    assert hits[0].snippet.startswith("Start llama-server without -m and it lists models from a preset file & loads")
    assert hits[4].title == "Router mode: questions & answers"
    assert hits[4].snippet == "How do I list the models? Use the models endpoint."


def test_an_advertisement_never_becomes_a_result() -> None:
    hits = parse_duckduckgo(page("ddg_results.html")) or []
    assert not any("shop.example" in h.url or "y.js" in h.url or "llamas online" in h.title for h in hits)


def test_five_results_one_per_site_and_no_private_address() -> None:
    picked = Search._select(parse_duckduckgo(page("ddg_results.html")) or [], 5)
    assert [h.url for h in picked] == [
        "https://example.org/blog/router-mode",
        "https://docs.example.net/server",
        "https://forum.example.com/t/123",
        "https://wiki.example.org/Router_mode",
        "https://news.example.com/2026/router",
    ]


def test_duckduckgo_block_page_is_a_block() -> None:
    assert parse_duckduckgo(page("ddg_block.html")) is None
    assert websearch.duckduckgo_blocked(page("ddg_block.html"))
    assert not websearch.duckduckgo_blocked(page("ddg_results.html"))


def test_duckduckgo_no_results_is_an_answer() -> None:
    assert parse_duckduckgo(page("ddg_no_results.html")) == []


def test_a_redesigned_duckduckgo_page_is_still_read() -> None:
    """No class name of this page is known: only the links with their ``uddg`` target are."""
    hits = parse_duckduckgo(page("ddg_redesigned.html"))
    assert hits == [
        Hit("llama-server router mode explained", "https://example.org/blog/router-mode",
            "Start llama-server without -m and it lists models from a preset file."),
        Hit("Server documentation", "https://docs.example.net/server", ""),
        Hit("Router mode: questions and answers", "https://forum.example.com/t/123", ""),
    ]


@pytest.mark.parametrize("html", ["", "<html><body><p>Something else entirely.</p></body></html>", "\x00\x01<<<>>>",
                                  "<a href='/l/?uddg=javascript%3Aalert(1)'>x</a>"])
def test_a_page_nobody_can_read_is_not_an_answer(html: str) -> None:
    assert parse_duckduckgo(html) is None
    assert parse_mojeek(html) is None


def test_mojeek_results_are_read() -> None:
    assert parse_mojeek(page("mojeek_results.html")) == [
        Hit("llama-server router mode explained", "https://example.org/blog/router-mode",
            "Start llama-server without -m and it lists models from a preset file."),
        Hit("Server documentation", "https://docs.example.net/server",
            "The router starts without a model & serves several of them."),
        Hit("Router mode: questions and answers", "https://forum.example.com/t/123", "How do I list the models?"),
    ]


def test_mojeek_no_results_and_block() -> None:
    assert parse_mojeek(page("mojeek_no_results.html")) == []
    assert parse_mojeek("<html><body><h1>Sorry</h1><p>Automated queries are not allowed.</p></body></html>") is None


def test_searxng_results_are_read() -> None:
    hits = parse_searxng(json.loads(raw("searxng.json")))
    assert [h.url for h in hits] == ["https://example.org/blog/router-mode", "https://docs.example.net/server",
                                     "http://nas.local/share", "https://forum.example.com/t/123"]
    assert hits[3] == Hit("", "https://forum.example.com/t/123", "")  # a title and a text that are no strings
    picked = Search._select(hits, 5)
    assert [h.url for h in picked] == ["https://example.org/blog/router-mode", "https://docs.example.net/server",
                                       "https://forum.example.com/t/123"]
    assert picked[2].title == "forum.example.com"  # a result without a title is named after its site


@pytest.mark.parametrize("obj", [None, [], "text", {}, {"results": "none"}, {"results": None}])
def test_searxng_other_answers_are_refused(obj: object) -> None:
    with pytest.raises(ValueError):
        parse_searxng(obj)


def test_wikipedia_results_are_read() -> None:
    hits = parse_wikipedia(json.loads(raw("wikipedia.json")), "en")
    assert [h.url for h in hits] == [
        "https://en.wikipedia.org/wiki/Llama.cpp",
        "https://en.wikipedia.org/wiki/Router_(computing)",
        "https://en.wikipedia.org/wiki/C%2B%2B",
        "https://en.wikipedia.org/wiki/Mode_(statistics)/%C3%9Cbersicht%3F",
    ]
    assert hits[0].snippet == ("llama.cpp is an open source software library that performs inference on large "
                               "language models & more")
    assert hits[1].snippet == 'A router is a computer "networking" device'
    assert [h.url for h in Search._select(hits, 5)] == [h.url for h in hits]  # every address is a public one


@pytest.mark.parametrize("obj", [None, [], {}, {"error": {"code": "ratelimited"}}, {"query": []},
                                 {"query": {"search": "x"}}])
def test_wikipedia_other_answers_are_refused(obj: object) -> None:
    with pytest.raises(ValueError):
        parse_wikipedia(obj, "en")


@pytest.mark.parametrize(("lang", "host"), [("de", "de"), ("pt_BR", "pt-br"), (" FR ", "fr"), ("", "en"),
                                            (None, "en"), ("evil.example/x", "en"), ("a", "en"), ("en@x", "en")])
def test_the_language_of_wikipedia_can_only_be_a_language(lang: object, host: str) -> None:
    assert websearch.wikipedia_lang(lang) == host
    hits = parse_wikipedia({"query": {"search": [{"title": "Lama"}]}}, lang)  # type: ignore[arg-type]
    assert hits[0].url == f"https://{host}.wikipedia.org/wiki/Lama"


# ---------------------------------------------------------------------------
# The query
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("given", "sent"), [
    ("  llama.cpp   router\nmode ", "llama.cpp router mode"),
    ("!w llama", "llama"),  # a "bang" would send the query to another site
    ("!g !yt cats", "cats"),
    ("\\llama", ""),  # "\\" means "open the first result"
    ("cats !w", "cats w"),
    ("what is c++?!", "what is c++?!"),
    ("price of bread\x00\u200b\u202e today", "price of bread today"),
    ("", ""),
    (None, ""),
    (42, "42"),
    (["first", "second"], "first"),
    ({"q": "x"}, ""),
])
def test_clean_query(given: object, sent: str) -> None:
    assert clean_query(given) == sent


def test_a_query_is_at_most_200_characters() -> None:
    assert len(clean_query("word " * 100)) <= 200
    assert clean_query("x" * 500) == "x" * 200


# ---------------------------------------------------------------------------
# The chain, with made-up services and a clock of its own
# ---------------------------------------------------------------------------


class Clock:
    """A clock that only moves when somebody sleeps or the test says so."""

    def __init__(self) -> None:
        self.t = 5000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds

    def now(self) -> datetime:
        return datetime(2026, 3, 1, 14, 0, 0) + timedelta(seconds=self.t - 5000.0)


class Service:
    """A made-up search service: ``answers`` one per call, the last one again and again."""

    def __init__(self, ident: str, name: str, *answers: Any) -> None:
        self.id, self.name = ident, name
        self.answers = list(answers)
        self.calls: list[tuple[str, int, str]] = []

    async def search(self, query: str, *, count: int, lang: str) -> list[Hit]:
        self.calls.append((query, count, lang))
        answer = self.answers[min(len(self.calls), len(self.answers)) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return list(answer)


def some(n: int = 3, site: str = "site{i}.example.org") -> list[Hit]:
    return [Hit(f"Title {i}", f"https://{site.format(i=i)}/p{i}", f"Snippet {i}") for i in range(1, n + 1)]


def chain(*answers: Any, clock: Clock | None = None, **kwargs: Any) -> tuple[Search, list[Service], Clock]:
    """A ``Search`` over DuckDuckGo, Mojeek and Wikipedia stand-ins with one answer list each."""
    clock = clock or Clock()
    names = [("duckduckgo", "DuckDuckGo"), ("mojeek", "Mojeek"), ("wikipedia", "Wikipedia")]
    services = [Service(ident, name, *(a if isinstance(a, tuple) else (a,)))
                for (ident, name), a in zip(names, answers, strict=False)]
    return Search(providers=services, clock=clock, sleep=clock.sleep, now=clock.now, **kwargs), services, clock


def states(search: Search) -> dict[str, str]:
    return {p["id"]: p["state"] for p in search.health()}


def messages(search: Search) -> dict[str, str]:
    return {p["id"]: p["message"] for p in search.health()}


async def test_the_first_service_that_answers_is_the_answer() -> None:
    search, (ddg, mojeek, wiki), _clock = chain(some(), some(), some())
    out = await search.search("llama.cpp router mode")
    assert (out.provider_id, out.provider_name, out.wikipedia_only) == ("duckduckgo", "DuckDuckGo", False)
    assert [h.url for h in out.hits] == ["https://site1.example.org/p1", "https://site2.example.org/p2",
                                         "https://site3.example.org/p3"]
    assert ddg.calls == [("llama.cpp router mode", 5, "en")]
    assert mojeek.calls == wiki.calls == []
    assert states(search) == {"duckduckgo": "ok", "mojeek": "unknown", "wikipedia": "unknown"}
    assert messages(search)["duckduckgo"] == "DuckDuckGo: working"
    assert messages(search)["mojeek"] == "Mojeek: not tried yet"


async def test_really_no_results_is_an_answer_and_nobody_else_is_asked() -> None:
    search, (_ddg, mojeek, _wiki), _clock = chain([], some(), some())
    out = await search.search("qzxjkvwpqy")
    assert out.hits == [] and out.provider_id == "duckduckgo"
    assert mojeek.calls == []
    assert states(search)["duckduckgo"] == "ok"


async def test_a_blocked_service_rests_for_30_minutes() -> None:
    search, (ddg, mojeek, _wiki), clock = chain(SearchBlocked("block page"), some(), some())
    out = await search.search("first question")
    assert out.provider_id == "mojeek"
    health = {p["id"]: p for p in search.health()}
    assert health["duckduckgo"]["state"] == "resting"
    assert health["duckduckgo"]["message"] == "DuckDuckGo: resting until 14:30 (it refused automated searches)"
    assert datetime.fromisoformat(health["duckduckgo"]["until"]).strftime("%H:%M") == "14:30"
    assert health["mojeek"]["until"] == ""

    clock.t += 29 * 60
    await search.search("second question")
    assert len(ddg.calls) == 1  # left alone
    assert len(mojeek.calls) == 2

    clock.t += 61
    assert states(search)["duckduckgo"] == "unknown"
    assert messages(search)["duckduckgo"] == "DuckDuckGo: not tried again yet"
    ddg.answers = [some()]
    out = await search.search("third question")
    assert out.provider_id == "duckduckgo" and len(ddg.calls) == 2


async def test_a_failed_service_is_asked_again_the_next_time() -> None:
    search, (ddg, mojeek, _wiki), _clock = chain(SearchFailed("timed out"), some(), some())
    assert (await search.search("first question")).provider_id == "mojeek"
    assert states(search)["duckduckgo"] == "error"
    assert messages(search)["duckduckgo"] == "DuckDuckGo: didn't work the last time"
    await search.search("second question")
    assert len(ddg.calls) == 2  # no rest after a failure


async def test_no_connection_anywhere_means_offline_and_starts_no_rest() -> None:
    down = SearchFailed("could not connect", connect=True)
    search, services, _clock = chain(down, down, down)
    with pytest.raises(SearchUnavailable) as caught:
        await search.search("anything")
    assert caught.value.message == MSG_OFFLINE == "This PC doesn't seem to be connected to the internet."
    assert caught.value.offline is True
    assert search.offline() is True
    assert set(states(search).values()) == {"error"}
    assert messages(search)["mojeek"] == "Mojeek: couldn't be reached"
    with pytest.raises(SearchUnavailable):
        await search.search("anything else")
    assert [len(s.calls) for s in services] == [2, 2, 2]  # all asked again: nobody rests

    for s in services:  # the connection is back
        s.answers = [some()]
    assert (await search.search("a third thing")).provider_id == "duckduckgo"
    assert search.offline() is False


async def test_everybody_refusing_names_duckduckgo() -> None:
    blocked = SearchBlocked("status 403")
    search, services, _clock = chain(blocked, blocked, blocked)
    with pytest.raises(SearchUnavailable) as caught:
        await search.search("anything")
    assert caught.value.message == MSG_DDG_BLOCKED == (
        "Web search isn't available right now: DuckDuckGo is refusing automated searches from this PC for a while.")
    assert caught.value.offline is False and search.offline() is False
    with pytest.raises(SearchUnavailable) as caught:  # all resting now: the same sentence, and nobody is asked
        await search.search("anything else")
    assert caught.value.message == MSG_DDG_BLOCKED
    assert [len(s.calls) for s in services] == [1, 1, 1]


async def test_other_failures_give_the_plain_sentence() -> None:
    search, _services, _clock = chain(SearchFailed("timed out"), SearchFailed("status 500"),
                                      SearchFailed("could not connect", connect=True))
    with pytest.raises(SearchUnavailable) as caught:
        await search.search("anything")
    assert caught.value.message == MSG_UNAVAILABLE == "Web search isn't available right now. Try again in a while."
    assert caught.value.offline is False and search.offline() is False


async def test_only_wikipedia_answering_is_said() -> None:
    search, _services, _clock = chain(SearchBlocked("x"), SearchFailed("y"), some())
    out = await search.search("llama")
    assert (out.provider_id, out.wikipedia_only) == ("wikipedia", True)


async def test_a_bug_in_a_service_counts_as_failed() -> None:
    search, (ddg, _mojeek, _wiki), _clock = chain(RuntimeError("boom"), some(), some())
    assert (await search.search("anything")).provider_id == "mojeek"
    assert states(search)["duckduckgo"] == "error"
    await search.search("something else")
    assert len(ddg.calls) == 2


async def test_two_requests_to_one_service_are_2_seconds_apart() -> None:
    search, (ddg, _mojeek, _wiki), clock = chain(some(), some(), some())
    await search.search("first question")
    assert clock.slept == []
    await search.search("second question")
    assert clock.slept == [2.0]
    clock.t += 1.5
    await search.search("third question")
    assert clock.slept == [2.0, 0.5]
    clock.t += 10
    await search.search("fourth question")
    assert clock.slept == [2.0, 0.5]
    assert len(ddg.calls) == 4


async def test_the_same_question_within_10_minutes_is_answered_from_memory() -> None:
    search, (ddg, _mojeek, _wiki), clock = chain(some(), some(), some())
    first = await search.search("Llama.cpp  Router mode")
    clock.t += 9 * 60
    again = await search.search("llama.cpp router MODE ")
    assert again is first and len(ddg.calls) == 1
    assert len((await search.search("llama.cpp router mode", lang="de")).hits) == 3 and len(ddg.calls) == 2
    clock.t += 2 * 60  # the first answer is 11 minutes old now
    await search.search("llama.cpp router mode")
    assert len(ddg.calls) == 3


async def test_a_failure_is_not_remembered() -> None:
    search, (ddg, mojeek, wiki), _clock = chain((SearchFailed("x"), some()), SearchFailed("x"), SearchFailed("x"))
    with pytest.raises(SearchUnavailable):
        await search.search("llama")
    assert (await search.search("llama")).provider_id == "duckduckgo"
    assert len(ddg.calls) == 2 and len(mojeek.calls) == len(wiki.calls) == 1


async def test_the_memory_holds_50_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(websearch, "HOURLY_SEARCHES", 1000)
    search, (ddg, _mojeek, _wiki), clock = chain(some(), some(), some())
    for i in range(60):
        await search.search(f"question {i}")
        clock.t += 1
    assert len(search._cache) == websearch.CACHE_ENTRIES == 50
    await search.search("question 59")  # still there
    assert len(ddg.calls) == 60
    await search.search("question 0")  # pushed out by the newer ones
    assert len(ddg.calls) == 61


async def test_30_searches_an_hour_and_the_sentence_says_until_when() -> None:
    search, (ddg, _mojeek, _wiki), clock = chain(some(), some(), some())
    clock.t += 30  # 14:00:30
    for i in range(30):
        await search.search(f"question {i}")
        clock.t += 60
    assert len(ddg.calls) == 30
    with pytest.raises(SearchUnavailable) as caught:
        await search.search("one too many")
    assert caught.value.message == "That's a lot of searches. Web search is taking a short break until 15:01."
    assert caught.value.offline is False
    assert len(ddg.calls) == 30  # nobody was asked

    # An answer from memory costs nothing, and neither does an empty question.
    assert (await search.search("question 29")).provider_id == "duckduckgo"
    assert (await search.search("   ")).hits == []
    assert len(ddg.calls) == 30

    clock.t = 5000.0 + 3600 + 31  # 15:00:31: the first search is an hour old
    await search.search("one more")
    assert len(ddg.calls) == 31
    with pytest.raises(SearchUnavailable) as caught:
        await search.search("and another")
    assert caught.value.message.endswith("until 15:02.")


async def test_an_empty_question_asks_nobody() -> None:
    search, (ddg, _mojeek, _wiki), _clock = chain(some(), some(), some())
    out = await search.search("!w")
    assert out == websearch.SearchOutcome([], "", "", False)
    assert ddg.calls == []


@pytest.mark.parametrize(("asked", "given"), [(99, 5), (0, 1), (-3, 1), (2, 2)])
async def test_never_more_than_five_results(asked: int, given: int) -> None:
    search, (ddg, _mojeek, _wiki), _clock = chain(some(12), some(), some())
    out = await search.search("llama", count=asked, lang="fr")
    assert len(out.hits) == given
    assert ddg.calls == [("llama", given, "fr")]


def test_results_are_checked_cleaned_and_spread_over_sites() -> None:
    hits = [
        Hit("One", "https://a.example.org/1", "s"),
        Hit("Two", "https://a.example.org/2", "s"),
        Hit("Same again", "https://a.example.org/1", "s"),
        Hit("Three", "https://www.a.example.org/3", "s"),  # www. is the same site
        Hit("Home", "http://192.168.0.10/", "s"),
        Hit("This PC", "http://localhost:8686/", "s"),
        Hit("Tailscale", "https://my-pc.tailnet.ts.net/", "s"),
        Hit("File", "file:///C:/Windows/win.ini", "s"),
        Hit("Script", "javascript:alert(1)", "s"),
        Hit("With a password", "https://user:pw@b.example.org/", "s"),
        Hit("B", "https://b.example.org/b", "s"),
        Hit("", "https://c.example.org/c", ""),
        Hit("T" * 300 + "\x00\u202e\n\nline", " https://d.example.org/d ", "S" * 900),
        "not a hit",
        Hit("E", None, "s"),  # type: ignore[arg-type]
    ]
    picked = Search._select(hits, 5)  # type: ignore[arg-type]
    assert [h.url for h in picked] == ["https://a.example.org/1", "https://a.example.org/2", "https://b.example.org/b",
                                       "https://c.example.org/c", "https://d.example.org/d"]
    assert picked[3].title == "c.example.org"
    assert len(picked[4].title) <= 100 and len(picked[4].snippet) <= 300
    assert "\n" not in picked[4].title and "\x00" not in picked[4].title and "\u202e" not in picked[4].title
    assert [h.url for h in Search._select(hits, 2)] == ["https://a.example.org/1", "https://b.example.org/b"]  # type: ignore[arg-type]
    for hit in picked:
        netguard.check_url(hit.url)


async def test_health_has_the_shape_of_the_api() -> None:
    search, _services, _clock = chain(SearchBlocked("x"), SearchFailed("y", connect=True), some())
    await search.search("llama")
    health = search.health()
    assert [p["id"] for p in health] == ["duckduckgo", "mojeek", "wikipedia"]
    for entry in health:
        assert set(entry) == set(schema.WebProvider.__annotations__)
        assert all(isinstance(v, str) for v in entry.values())
        assert entry["message"].startswith(entry["name"] + ": ")
    assert [p["state"] for p in health] == ["resting", "error", "ok"]
    health[0]["state"] = "changed"  # a copy: changing it changes nothing
    assert search.health()[0]["state"] == "resting"


async def test_test_search_asks_everybody_once_and_costs_no_search() -> None:
    search, (ddg, mojeek, wiki), clock = chain(some(), SearchBlocked("x"), SearchFailed("y", connect=True))
    health = await search.test()
    assert [p["state"] for p in health] == ["ok", "resting", "error"]
    assert ddg.calls == mojeek.calls == wiki.calls == [("weather", 3, "en")]
    assert search.offline() is False  # one of them answered
    assert len(search._recent) == 0

    clock.t += 60
    await search.test()
    assert len(ddg.calls) == 2 and len(wiki.calls) == 2
    assert len(mojeek.calls) == 1  # resting: asking again would only lengthen the rest


async def test_test_search_on_a_pc_without_internet() -> None:
    down = SearchFailed("could not connect", connect=True)
    search, _services, _clock = chain(down, down, down)
    health = await search.test()
    assert [p["state"] for p in health] == ["error"] * 3
    assert search.offline() is True


async def test_nothing_about_the_question_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    search, _services, _clock = chain(SearchBlocked("zebra-secret"), SearchFailed("zebra-secret"),
                                      RuntimeError("zebra-secret"))
    with pytest.raises(SearchUnavailable):
        await search.search("zebra-secret question")
    assert caplog.records  # something was logged ...
    assert "zebra" not in caplog.text  # ... but nothing of the question or of what a service said


# ---------------------------------------------------------------------------
# The real services, against a server on this PC
# ---------------------------------------------------------------------------


def html(name: str, status: int = 200) -> tuple[int, str, bytes]:
    return status, "text/html; charset=utf-8", raw(name)


def real(site: LocalSite, clock: Clock | None = None, *, searxng: str = "",
         guarded: dict[str, Any] | None = None, **table: Any) -> tuple[Search, Clock]:
    """A ``Search`` whose three services are the real classes, asked at made-up names that lead
    to ``site`` (``table`` adds or replaces names; ``guarded`` names go through the real check
    of resolved addresses, see ``fakes_tools.local_session``)."""
    clock = clock or Clock()
    extra = {name.replace("_", "."): value for name, value in table.items()}
    names = [n for n in ("ddg.example", "mojeek.example", "en.wiki.example", "de.wiki.example")
             if n not in (guarded or {})]
    session = site.session(*names, user_agent=HONEST_UA, extra=extra, guarded=guarded)
    services = [DuckDuckGo(lambda: session, url="http://ddg.example/html/"),
                Mojeek(lambda: session, url="http://mojeek.example/search"),
                Wikipedia(lambda: session, url="http://{lang}.wiki.example/w/api.php")]
    search = Search(providers=services, searxng_url=lambda: searxng, clock=clock, sleep=clock.sleep, now=clock.now)
    return search, clock


async def test_duckduckgo_is_asked_like_a_browser_would() -> None:
    async with LocalSite({"/html/": html("ddg_results.html")}) as site:
        search, _clock = real(site)
        out = await search.search("llama.cpp router mode")
        assert out.provider_id == "duckduckgo" and len(out.hits) == 5
        assert out.hits[0].url == "https://example.org/blog/router-mode"
        (request,) = site.requests
        assert request["method"] == "POST" and request["path"] == "/html/"
        assert request["form"] == {"q": "llama.cpp router mode", "b": "", "kl": "wt-wt"}
        assert request["headers"]["User-Agent"] == BROWSER_UA
        assert request["headers"]["Referer"] == "http://ddg.example/"
        assert "Cookie" not in request["headers"]
        assert not any(name.lower().startswith(("x-architect", "authorization")) for name in request["headers"])
        await search.close()


async def test_the_honest_name_is_one_switch_away(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(websearch, "SEARCH_BROWSER_UA", False)
    async with LocalSite({"/html/": html("ddg_block.html"), "/search": html("mojeek_results.html")}) as site:
        search, _clock = real(site)
        assert (await search.search("llama")).provider_id == "mojeek"
        assert [r["headers"]["User-Agent"] for r in site.requests] == [HONEST_UA, HONEST_UA]


@pytest.mark.parametrize("answer", [html("ddg_block.html", 202), html("ddg_block.html", 200),
                                    (403, "text/html", b"Forbidden"), (429, "text/plain", b"Slow down")])
async def test_duckduckgo_turning_architect_away_is_a_block(answer: tuple) -> None:
    async with LocalSite({"/html/": answer, "/search": html("mojeek_results.html")}) as site:
        search, _clock = real(site)
        out = await search.search("llama")
        assert out.provider_id == "mojeek" and len(out.hits) == 3
        assert states(search)["duckduckgo"] == "resting"
        await search.search("something else")
        assert site.paths("ddg.example") == ["/html/"]  # asked once, then left alone


@pytest.mark.parametrize("answer", [(500, "text/html", b"Oops"), (503, "text/html", b"Later"),
                                    (200, "text/html", b"<html><body>Under maintenance</body></html>"),
                                    (200, "application/json", b"{}")])
async def test_duckduckgo_being_broken_is_a_failure_without_a_rest(answer: tuple) -> None:
    async with LocalSite({"/html/": answer, "/search": html("mojeek_results.html")}) as site:
        search, _clock = real(site)
        assert (await search.search("llama")).provider_id == "mojeek"
        assert states(search)["duckduckgo"] == "error"
        await search.search("something else")
        assert site.paths("ddg.example") == ["/html/", "/html/"]


async def test_a_service_that_sends_architect_elsewhere_counts_as_blocked() -> None:
    """A redirect to another site (a consent page, a "bang" that got through) is never followed:
    that site would receive the query."""
    routes = {"/html/": (302, "text/html", b"", {"Location": "http://elsewhere.example/landing?q=llama"}),
              "/search": (302, "text/html", b"", {"Location": "http://elsewhere.example/landing"}),
              "/w/api.php": (301, "text/html", b"", {"Location": "http://elsewhere.example/landing"}),
              "/landing": "<p>You should never see this.</p>"}
    async with LocalSite(routes) as site:
        search, _clock = real(site, elsewhere_example=[("127.0.0.1", site.port)])
        with pytest.raises(SearchUnavailable) as caught:
            await search.search("llama")
        assert caught.value.message == MSG_DDG_BLOCKED
        assert set(states(search).values()) == {"resting"}
        assert site.paths("elsewhere.example") == []


async def test_a_redirect_within_the_service_is_followed() -> None:
    routes = {"/html/": (303, "text/html", b"", {"Location": "/html/results"}), "/html/results": html("ddg_results.html")}
    async with LocalSite(routes) as site:
        search, _clock = real(site)
        assert len((await search.search("llama")).hits) == 5
        assert [(r["method"], r["path"]) for r in site.requests] == [("POST", "/html/"), ("GET", "/html/results")]


async def test_mojeek_is_asked_with_one_plain_request() -> None:
    async with LocalSite({"/html/": (500, "text/html", b""), "/search": html("mojeek_results.html")}) as site:
        search, _clock = real(site)
        out = await search.search("llama.cpp router & mode")
        assert (out.provider_id, out.provider_name, out.wikipedia_only) == ("mojeek", "Mojeek", False)
        request = site.requests[-1]
        assert (request["method"], request["path"]) == ("GET", "/search")
        assert request["query"] == {"q": "llama.cpp router & mode"}
        assert request["headers"]["User-Agent"] == BROWSER_UA
        assert "Cookie" not in request["headers"]


async def test_mojeek_no_results_and_refusals() -> None:
    async with LocalSite({"/html/": (500, "text/html", b""), "/search": html("mojeek_no_results.html")}) as site:
        search, _clock = real(site)
        out = await search.search("qzxjkvwpqy")
        assert out.provider_id == "mojeek" and out.hits == []
        site.routes["/search"] = (403, "text/html", b"<h1>403 Forbidden</h1>")
        site.routes["/w/api.php"] = (200, "application/json", raw("wikipedia.json"))
        out = await search.search("llama")
        assert out.provider_id == "wikipedia"
        assert states(search)["mojeek"] == "resting"


async def test_wikipedia_gets_the_honest_name_and_the_language() -> None:
    routes = {"/html/": (500, "text/html", b""), "/search": (500, "text/html", b""),
              "/w/api.php": (200, "application/json", raw("wikipedia.json"))}
    async with LocalSite(routes) as site:
        search, _clock = real(site)
        out = await search.search("Lama", lang="de")
        assert (out.provider_id, out.provider_name, out.wikipedia_only) == ("wikipedia", "Wikipedia", True)
        assert out.hits[0].url == "https://de.wikipedia.org/wiki/Llama.cpp"
        request = site.requests[-1]
        assert request["host"].split(":")[0] == "de.wiki.example"
        assert request["query"] == {"action": "query", "list": "search", "srsearch": "Lama", "srlimit": "5",
                                    "srprop": "snippet", "format": "json", "formatversion": "2"}
        assert request["headers"]["User-Agent"] == HONEST_UA
        assert netguard.FETCH_UA_MARK in HONEST_UA and "github.com" in HONEST_UA


async def test_wikipedia_refusing_or_talking_nonsense() -> None:
    routes = {"/html/": (500, "text/html", b""), "/search": (500, "text/html", b""),
              "/w/api.php": (429, "text/plain", b"Too many requests")}
    async with LocalSite(routes) as site:
        search, _clock = real(site)
        with pytest.raises(SearchUnavailable) as caught:
            await search.search("llama")
        assert caught.value.message == MSG_UNAVAILABLE
        assert states(search)["wikipedia"] == "resting"
    async with LocalSite({**routes, "/w/api.php": (200, "text/html", b"<html>not json</html>")}) as site:
        search, _clock = real(site)
        with pytest.raises(SearchUnavailable):
            await search.search("llama")
        assert states(search)["wikipedia"] == "error"


async def test_nothing_listening_anywhere_is_offline() -> None:
    port = closed_port()
    async with LocalSite() as site:
        nowhere = [("127.0.0.1", port)]
        search, _clock = real(site, ddg_example=nowhere, mojeek_example=nowhere, en_wiki_example=nowhere)
        with pytest.raises(SearchUnavailable) as caught:
            await search.search("llama")
        assert caught.value.message == MSG_OFFLINE and caught.value.offline
        assert set(states(search).values()) == {"error"}
        assert site.requests == []


async def test_names_that_do_not_resolve_are_offline_too() -> None:
    async with LocalSite() as site:
        session = site.session("unrelated.example")
        search = Search(providers=[DuckDuckGo(lambda: session, url="http://ddg.example/html/"),
                                   Mojeek(lambda: session, url="http://mojeek.example/search"),
                                   Wikipedia(lambda: session, url="http://{lang}.wiki.example/w/api.php")])
        with pytest.raises(SearchUnavailable) as caught:
            await search.search("llama")
        assert caught.value.message == MSG_OFFLINE


async def test_a_sign_in_page_of_a_network_is_not_asked() -> None:
    """In a hotel every name can lead to a private address. Nothing is sent there, and it
    counts as not connected."""
    async with LocalSite({"/html/": "<p>Please sign in to the hotel network</p>"}) as site:
        private = ["10.0.0.1"]
        search, _clock = real(site, guarded={"ddg.example": private, "mojeek.example": ["192.168.1.1"],
                                             "en.wiki.example": ["93.184.216.34", "127.0.0.1"]})
        with pytest.raises(SearchUnavailable) as caught:
            await search.search("llama")
        assert caught.value.message == MSG_OFFLINE
        assert site.requests == []
        assert "resting" not in states(search).values()


async def test_a_service_that_never_answers_is_given_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(websearch, "PROVIDER_TIMEOUT", 0.3)

    async with LocalSite() as site:
        async def never(request: web.Request) -> str:
            await site.hang()
            return "late"

        site.routes.update({"/html/": never, "/search": html("mojeek_results.html")})
        search, _clock = real(site)
        assert (await search.search("llama")).provider_id == "mojeek"
        assert states(search)["duckduckgo"] == "error"
        assert messages(search)["duckduckgo"] == "DuckDuckGo: didn't work the last time"
        assert search.offline() is False


# ---------------------------------------------------------------------------
# The owner's own SearXNG
# ---------------------------------------------------------------------------


def with_searxng(address: str, *answers: Any) -> tuple[Search, list[Service], Clock]:
    return chain(*(answers or (some(), some(), some())), searxng_url=lambda: address)


async def test_searxng_comes_first_when_an_address_is_set() -> None:
    async with LocalSite({"/search": (200, "application/json", raw("searxng.json"))}) as site:
        search, (ddg, _mojeek, _wiki), _clock = with_searxng(f"http://127.0.0.1:{site.port}")
        out = await search.search("llama.cpp router mode")
        assert (out.provider_id, out.provider_name, out.wikipedia_only) == ("searxng", "SearXNG", False)
        assert [h.url for h in out.hits] == ["https://example.org/blog/router-mode", "https://docs.example.net/server",
                                             "https://forum.example.com/t/123"]  # the home-network one is gone
        assert ddg.calls == []
        (request,) = site.requests
        assert (request["method"], request["path"]) == ("GET", "/search")
        assert request["query"] == {"q": "llama.cpp router mode", "format": "json", "pageno": "1", "safesearch": "0"}
        assert request["headers"]["User-Agent"] == HONEST_UA
        assert "Cookie" not in request["headers"]
        health = search.health()
        assert [p["id"] for p in health] == ["searxng", "duckduckgo", "mojeek", "wikipedia"]
        assert health[0] == {"id": "searxng", "name": "SearXNG", "state": "ok", "message": "Your SearXNG: working",
                             "until": ""}
        await search.close()


@pytest.mark.parametrize(("setting", "path"), [("http://127.0.0.1:{port}/", "/search"),
                                               ("http://127.0.0.1:{port}/searxng", "/searxng/search"),
                                               ("http://127.0.0.1:{port}/searxng/", "/searxng/search"),
                                               ("http://127.0.0.1:{port}/search", "/search")])
async def test_the_searxng_address_may_have_a_path(setting: str, path: str) -> None:
    async with LocalSite({path: (200, "application/json", raw("searxng.json"))}) as site:
        search, _services, _clock = with_searxng(setting.format(port=site.port))
        assert (await search.search("llama")).provider_id == "searxng"
        assert site.paths() == [path]
        await search.close()


@pytest.mark.parametrize(("answer", "sentence"), [
    ((403, "text/html", b"<h1>403 Forbidden</h1>"), MSG_SEARXNG_NO_JSON),
    ((429, "text/plain", b"Too Many Requests"), MSG_SEARXNG_LIMITER),
    ((200, "text/html", b"<html><body>A router's login page</body></html>"), MSG_SEARXNG_ODD),
    ((200, "application/json", b"[1, 2, 3]"), MSG_SEARXNG_ODD),
    ((200, "application/json", b"{not json"), MSG_SEARXNG_ODD),
    ((404, "text/html", b"Not found"), MSG_SEARXNG_ODD),
    ((302, "text/html", b"", {"Location": "/elsewhere"}), MSG_SEARXNG_ODD),
])
async def test_what_goes_wrong_with_searxng_is_said_plainly(answer: tuple, sentence: str) -> None:
    async with LocalSite({"/search": answer, "/elsewhere": (200, "application/json", raw("searxng.json"))}) as site:
        search, (ddg, _mojeek, _wiki), _clock = with_searxng(f"http://127.0.0.1:{site.port}")
        out = await search.search("llama")
        assert out.provider_id == "duckduckgo"  # the search goes on with the others
        entry = search.health()[0]
        assert (entry["id"], entry["state"], entry["message"], entry["until"]) == ("searxng", "error", sentence, "")
        assert site.paths() == ["/search"]  # no redirect is followed
        await search.search("something else")
        assert site.paths() == ["/search", "/search"]  # and it never rests: it is the owner's own
        assert len(ddg.calls) == 2
        await search.close()


def test_the_searxng_sentences() -> None:
    assert MSG_SEARXNG_NO_JSON == ('Your SearXNG doesn\'t allow JSON. Add "json" under "search: formats:" in its '
                                   "settings.yml and restart it.")
    assert MSG_SEARXNG_LIMITER == ('Your SearXNG\'s limiter is blocking Architect. Set "server: limiter: false" for a '
                                   "private instance.")
    assert MSG_SEARXNG_DOWN == "Your SearXNG: nothing answers at that address. Is it running?"


async def test_searxng_not_running() -> None:
    search, (ddg, _mojeek, _wiki), _clock = with_searxng(f"http://127.0.0.1:{closed_port()}")
    assert (await search.search("llama")).provider_id == "duckduckgo"
    assert search.health()[0]["message"] == MSG_SEARXNG_DOWN
    assert search.offline() is False
    await search.close()


async def test_searxng_settings_are_the_most_useful_thing_to_say() -> None:
    failed = SearchFailed("status 500")
    async with LocalSite({"/search": (403, "text/html", b"Forbidden")}) as site:
        search, _services, _clock = with_searxng(f"http://127.0.0.1:{site.port}", failed, failed, failed)
        with pytest.raises(SearchUnavailable) as caught:
            await search.search("llama")
        assert caught.value.message == MSG_SEARXNG_NO_JSON
        await search.close()


async def test_searxng_down_and_no_internet_is_offline() -> None:
    down = SearchFailed("could not connect", connect=True)
    search, _services, _clock = with_searxng(f"http://127.0.0.1:{closed_port()}", down, down, down)
    with pytest.raises(SearchUnavailable) as caught:
        await search.search("llama")
    assert caught.value.message == MSG_OFFLINE and search.offline() is True
    await search.close()


async def test_searxng_follows_the_setting() -> None:
    address = [""]
    clock = Clock()
    ddg = Service("duckduckgo", "DuckDuckGo", some())
    search = Search(providers=[ddg], searxng_url=lambda: address[0], clock=clock, sleep=clock.sleep, now=clock.now)
    assert [p["id"] for p in search.health()] == ["duckduckgo"]
    async with LocalSite({"/search": (403, "text/html", b"")}) as site:
        address[0] = f"http://127.0.0.1:{site.port}"
        await search.search("first")
        assert search.health()[0]["state"] == "error"
        address[0] = f"http://127.0.0.1:{site.port}/other"  # another address: nothing is known about it yet
        assert search.health()[0] == {"id": "searxng", "name": "SearXNG", "state": "unknown",
                                      "message": "Your SearXNG: not tried yet", "until": ""}
        address[0] = "   "
        assert [p["id"] for p in search.health()] == ["duckduckgo"]
        await search.search("second")
        assert len(site.requests) == 1
    await search.close()


# ---------------------------------------------------------------------------
# The probe
# ---------------------------------------------------------------------------


async def test_the_probe_asks_each_service_with_each_name(tmp_path: Path) -> None:
    routes = {"/html/": lambda request: html("ddg_results.html" if "Firefox" in request.headers["User-Agent"]
                                             else "ddg_block.html", 200 if "Firefox" in request.headers["User-Agent"]
                                             else 202),
              "/search": html("mojeek_results.html"),
              "/w/api.php": (200, "application/json", raw("wikipedia.json")),
              "/sx/search": (200, "application/json", raw("searxng.json"))}
    async with LocalSite(routes) as site:
        search, clock = real(site, searxng=f"http://127.0.0.1:{site.port}/sx")
        folder = tmp_path / "saved" / "pages"
        report = await search.probe(folder)
        assert [(e["id"], e["ua"], e["status"], e["results"], e["blocked"]) for e in report] == [
            ("searxng", "honest", 200, 4, False),
            ("duckduckgo", "browser", 200, 8, False),
            ("duckduckgo", "honest", 202, 0, True),
            ("mojeek", "browser", 200, 3, False),
            ("mojeek", "honest", 200, 3, False),
            ("wikipedia", "honest", 200, 4, False),
        ]
        for entry in report:
            assert set(entry) == {"id", "name", "ua", "status", "results", "blocked", "error", "saved"}
        assert sorted(p.name for p in folder.iterdir()) == [
            "duckduckgo-browser.html", "duckduckgo-honest.html", "mojeek-browser.html", "mojeek-honest.html",
            "searxng-honest.json", "wikipedia-honest.json"]
        assert (folder / "duckduckgo-browser.html").read_bytes() == raw("ddg_results.html")
        assert [e["saved"] for e in report] == ["searxng-honest.json", "duckduckgo-browser.html",
                                                "duckduckgo-honest.html", "mojeek-browser.html", "mojeek-honest.html",
                                                "wikipedia-honest.json"]
        uas = [(r["host"].split(":")[0], r["headers"]["User-Agent"]) for r in site.requests]
        assert uas == [("127.0.0.1", HONEST_UA), ("ddg.example", BROWSER_UA), ("ddg.example", HONEST_UA),
                       ("mojeek.example", BROWSER_UA), ("mojeek.example", HONEST_UA), ("en.wiki.example", HONEST_UA)]
        assert all(r["form"].get("q", r["query"].get("q", r["query"].get("srsearch"))) == "weather"
                   for r in site.requests)  # one fixed, harmless word
        assert clock.slept == [2.0, 2.0]  # the second request to DuckDuckGo and to Mojeek waited its turn
        # The honest name being refused is what the probe is there to find out: no rest for that.
        assert states(search)["duckduckgo"] != "resting"
        await search.close()


async def test_the_probe_reports_what_went_wrong_and_respects_a_rest() -> None:
    port = closed_port()
    routes = {"/html/": html("ddg_block.html", 202), "/w/api.php": (200, "text/html", b"<html>not json</html>")}
    async with LocalSite(routes) as site:
        search, _clock = real(site, mojeek_example=[("127.0.0.1", port)])
        report = {(e["id"], e["ua"]): e for e in await search.probe()}
        assert report[("duckduckgo", "browser")]["blocked"] is True
        assert report[("duckduckgo", "browser")]["status"] == 202
        assert report[("duckduckgo", "honest")] == {
            "id": "duckduckgo", "name": "DuckDuckGo", "ua": "honest", "status": None, "results": 0,
            "blocked": False, "error": "resting", "saved": ""}  # blocked a moment ago: not asked again
        assert report[("mojeek", "browser")]["status"] is None
        assert report[("mojeek", "browser")]["error"] == "could not connect"
        assert report[("wikipedia", "honest")]["status"] == 200
        assert report[("wikipedia", "honest")]["error"] == "the answer could not be read"
        assert site.paths("ddg.example") == ["/html/"]
        assert states(search)["duckduckgo"] == "resting"


# ---------------------------------------------------------------------------
# The rest
# ---------------------------------------------------------------------------


async def test_the_sessions_are_made_late_and_closed() -> None:
    made: list[Any] = []

    def factory():
        session = netguard.make_session(user_agent=HONEST_UA)
        made.append(session)
        return session

    search = Search(session_factory=factory)
    assert made == []  # nothing is opened before the first search
    session = search._get_session()
    assert search._get_session() is session and made == [session]
    assert session.headers["User-Agent"] == HONEST_UA
    await search.close()
    assert session.closed
    await search.close()  # twice is fine
    assert search._get_session() is not session  # and it can be used again
    await search.close()


async def test_the_default_session_is_the_guarded_one() -> None:
    session = websearch.guarded_session()
    try:
        assert session.headers["User-Agent"] == HONEST_UA
        assert isinstance(session.connector._resolver, netguard.PublicOnlyResolver)  # type: ignore[union-attr]
    finally:
        await session.close()


def test_the_names_architect_goes_by() -> None:
    assert HONEST_UA.startswith("Mozilla/5.0 (compatible; ArchitectLocalAI/")
    assert HONEST_UA.endswith("; +https://github.com/ExNihilo34/Architect)")
    assert netguard.FETCH_UA_MARK not in BROWSER_UA
    assert "Architect" not in BROWSER_UA
    assert websearch.SEARCH_BROWSER_UA is True


def test_the_real_services_are_asked_over_https() -> None:
    search = Search()
    urls = [p.url for p in search._providers]  # type: ignore[attr-defined]
    assert urls == ["https://html.duckduckgo.com/html/", "https://www.mojeek.com/search",
                    "https://{lang}.wikipedia.org/w/api.php"]
    assert [p.id for p in search._providers] == ["duckduckgo", "mojeek", "wikipedia"]


# ---------------------------------------------------------------------------
# tools/websearch_probe.py
# ---------------------------------------------------------------------------


def _probe_tool() -> Any:
    path = Path(__file__).resolve().parents[1] / "tools" / "websearch_probe.py"
    spec = importlib.util.spec_from_file_location("websearch_probe", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _entry(ident: str, name: str, ua: str, status: int | None, found: int, blocked: bool = False, error: str = "",
           saved: str = "") -> dict[str, Any]:
    return {"id": ident, "name": name, "ua": ua, "status": status, "results": found, "blocked": blocked,
            "error": error, "saved": saved}


REPORT = [
    _entry("duckduckgo", "DuckDuckGo", "browser", 200, 10, saved="duckduckgo-browser.html"),
    _entry("duckduckgo", "DuckDuckGo", "honest", 202, 0, True, "block page"),
    _entry("mojeek", "Mojeek", "browser", 200, 1),
    _entry("mojeek", "Mojeek", "honest", None, 0, False, "could not connect"),
    _entry("wikipedia", "Wikipedia", "honest", 200, 5),
]


def test_the_probe_tool_prints_one_line_per_request() -> None:
    tool = _probe_tool()
    assert tool.report_lines(REPORT) == [
        "DuckDuckGo  browser name  status 200  10 results  saved as duckduckgo-browser.html",
        "DuckDuckGo  honest name   status 202  blocked (block page)",
        "Mojeek      browser name  status 200  1 result",
        "Mojeek      honest name   no answer   could not connect",
        "Wikipedia   honest name   status 200  5 results",
    ]
    assert tool.report_lines([]) == []
    assert tool.advice(REPORT, True) == ["DuckDuckGo answers only the browser name.",
                                         "Mojeek answers only the browser name."]
    both = [_entry("duckduckgo", "DuckDuckGo", "browser", 200, 10), _entry("duckduckgo", "DuckDuckGo", "honest", 200, 9),
            _entry("mojeek", "Mojeek", "browser", 200, 8), _entry("mojeek", "Mojeek", "honest", 200, 8)]
    assert tool.advice(both, True) == ["DuckDuckGo answers Architect's honest name too.",
                                       "Mojeek answers Architect's honest name too.",
                                       "SEARCH_BROWSER_UA in architect/websearch.py could be set to False."]
    assert tool.advice(both, False) == []
    nothing = [_entry("duckduckgo", "DuckDuckGo", "browser", 403, 0, True, "status 403"),
               _entry("duckduckgo", "DuckDuckGo", "honest", None, 0, False, "resting")]
    assert tool.advice(nothing, True) == ["DuckDuckGo gave no results from this connection."]


def test_the_probe_tool_from_the_command_line(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                              capsys: pytest.CaptureFixture[str]) -> None:
    tool = _probe_tool()
    made: list[Any] = []

    class Probed:
        def __init__(self, *, searxng_url: Any) -> None:
            self.searxng_url, self.closed, self.saved_to = searxng_url, False, "unset"
            made.append(self)

        async def probe(self, save_dir: Path | None = None) -> list[dict[str, Any]]:
            self.saved_to = save_dir
            return REPORT if self.searxng_url() else [REPORT[1], REPORT[3]]

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(tool, "Search", Probed)
    assert tool.main(["--save", str(tmp_path / "pages"), "--searxng", " http://127.0.0.1:8888 "]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[:5] == tool.report_lines(REPORT)
    assert out[-1] == f"Saved in {(tmp_path / 'pages').resolve()}"
    assert made[0].searxng_url() == "http://127.0.0.1:8888" and made[0].closed
    assert made[0].saved_to == tmp_path / "pages"

    assert tool.main([]) == 1  # nobody gave results
    assert made[1].saved_to is None and made[1].searxng_url() == "" and made[1].closed
    assert "Saved in" not in capsys.readouterr().out

    with pytest.raises(SystemExit) as stopped:
        tool.main(["--searxng", "ftp://example.org"])
    assert stopped.value.code == 2 and len(made) == 2
    assert "http or https address" in capsys.readouterr().err


@pytest.mark.skipif(os.environ.get("ARCHITECT_LIVE_WEB") != "1",
                    reason="asks the real search services; run with ARCHITECT_LIVE_WEB=1 and -k live")
async def test_live_services_answer() -> None:
    """Asks each real service once (one fixed word). Not part of any normal run."""
    search = Search()
    try:
        report = await search.probe()
    finally:
        await search.close()
    for entry in report:
        print(f"{entry['name']} ({entry['ua']}): status {entry['status']}, {entry['results']} results"
              f"{', blocked' if entry['blocked'] else ''}{', ' + entry['error'] if entry['error'] else ''}")
    assert any(entry["results"] for entry in report)
