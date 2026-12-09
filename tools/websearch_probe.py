#!/usr/bin/env python3
"""websearch_probe: ask each search service once and say what came back.

Usage::

    python tools/websearch_probe.py [--save FOLDER] [--searxng http://127.0.0.1:8888]

For developers, run by hand from a home connection (never in CI: CI machines sit on addresses
that search services refuse more often). It makes one request per line below, with one fixed,
harmless query, and prints one line each::

    DuckDuckGo  browser name  status 200  10 results
    DuckDuckGo  honest name   status 202  blocked (block page)
    Mojeek      browser name  status 200  10 results
    Mojeek      honest name   status 403  blocked (status 403)
    Wikipedia   honest name   status 200  5 results

"browser name" is the User-Agent string of a browser, "honest name" is Architect's own
(``architect.websearch.HONEST_UA``). The two search pages are asked with both, which answers the
question behind ``architect.websearch.SEARCH_BROWSER_UA``: when a page answers the honest name too,
that switch can be turned off.

``--save FOLDER`` keeps what each service sent (``duckduckgo-browser.html`` and so on). No
cookie is sent and the query is fixed, so the files hold nothing personal; they are what
``tests/fixtures/web/`` should be refreshed from when a service changes its page.

The same probe runs inside Architect for "Save a test report" (``Search.probe``). The exit code is
0 when at least one service gave results, 1 otherwise.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from architect.config import clean_searxng_url  # noqa: E402
from architect.websearch import SEARCH_BROWSER_UA, Search  # noqa: E402


def report_lines(report: list[dict[str, Any]]) -> list[str]:
    """One line per request of ``Search.probe``."""
    width = max((len(entry["name"]) for entry in report), default=0)
    lines = []
    for entry in report:
        status = f"status {entry['status']}" if entry["status"] is not None else "no answer"
        if entry["blocked"]:
            outcome = f"blocked ({entry['error']})" if entry["error"] else "blocked"
        elif entry["error"]:
            outcome = entry["error"]
        else:
            count = entry["results"]
            outcome = f"{count} result" if count == 1 else f"{count} results"
        saved = f"  saved as {entry['saved']}" if entry["saved"] else ""
        lines.append(f"{entry['name']:<{width}}  {entry['ua'] + ' name':<12}  {status:<10}  {outcome}{saved}")
    return lines


def advice(report: list[dict[str, Any]], browser_ua: bool = SEARCH_BROWSER_UA) -> list[str]:
    """What the answers mean for ``SEARCH_BROWSER_UA``, in a sentence per search page."""
    lines = []
    for ident in dict.fromkeys(entry["id"] for entry in report):
        by_ua = {entry["ua"]: entry for entry in report if entry["id"] == ident}
        if "browser" not in by_ua or "honest" not in by_ua:
            continue
        name = by_ua["browser"]["name"]
        browser, honest = by_ua["browser"]["results"] > 0, by_ua["honest"]["results"] > 0
        if honest and browser_ua:
            lines.append(f"{name} answers Architect's honest name too.")
        elif browser and not honest and by_ua["honest"]["error"] != "resting":
            lines.append(f"{name} answers only the browser name.")
        elif not browser and not honest:
            lines.append(f"{name} gave no results from this connection.")
    if lines and browser_ua and all(line.endswith("honest name too.") for line in lines):
        lines.append("SEARCH_BROWSER_UA in architect/websearch.py could be set to False.")
    return lines


async def probe(save: Path | None, searxng: str) -> list[dict[str, Any]]:
    search = Search(searxng_url=lambda: searxng)
    try:
        return await search.probe(save)
    finally:
        await search.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ask each search service once and say what came back.")
    parser.add_argument("--save", metavar="FOLDER", type=Path, help="keep what each service sent in this folder")
    parser.add_argument("--searxng", metavar="ADDRESS", default="", help="also ask a SearXNG at this address")
    args = parser.parse_args(argv)
    searxng = clean_searxng_url(args.searxng)
    if searxng is None:
        parser.error("--searxng needs an http or https address, for example http://127.0.0.1:8888")
    report = asyncio.run(probe(args.save, searxng))
    for line in report_lines(report) + advice(report):
        print(line)
    if args.save is not None and any(entry["saved"] for entry in report):
        print(f"Saved in {args.save.resolve()}")
    return 0 if any(entry["results"] for entry in report) else 1


if __name__ == "__main__":
    raise SystemExit(main())
