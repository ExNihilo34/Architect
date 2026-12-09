# Web fixtures

What `tests/test_websearch.py`, `tests/test_pagetext.py` and `tests/test_tools_web.py` read. No
test opens a real connection.

The search pages (`ddg_*.html`, `mojeek_*.html`) are **hand-made** from the class names other
scrapers use, because they could not be fetched where the tests were written. Replace them with
real ones captured from a home connection before a release:

    python tools/websearch_probe.py --save some-folder

That saves what each search service answered to one fixed, harmless query (no cookie is sent, so
the pages hold nothing personal). Keep `ddg_redesigned.html` hand-made: it stands for a page
whose class names changed, which only the fallback rule can read.

The tests read these files as bytes and do not depend on line endings.
