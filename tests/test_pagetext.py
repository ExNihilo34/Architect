"""Tests for architect.pagetext: a web page as readable text, and the limits that keep a hostile
page from costing time. Pure functions over the files in tests/fixtures/web/ (read as bytes, so
line endings don't matter)."""

from __future__ import annotations

import codecs
import threading
import time
from pathlib import Path

import pytest

from architect import pagetext
from architect.pagetext import ExtractCancelled, Page, clean_text, decode_html, extract

FIXTURES = Path(__file__).parent / "fixtures" / "web"


def raw(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def page(name: str) -> Page:
    return extract(decode_html(raw(name), None))


def lines(text: str) -> list[str]:
    return [line for line in text.split("\n") if line.strip()]


# ---------------------------------------------------------------------------
# decode_html
# ---------------------------------------------------------------------------


def test_utf8_is_utf8_whatever_the_labels_say() -> None:
    body = "Grüße – 日本語".encode()
    assert decode_html(body, None) == "Grüße – 日本語"
    assert decode_html(body, "iso-8859-1") == "Grüße – 日本語", "a wrong header does not spoil real UTF-8"
    assert decode_html(body, "windows-1252") == "Grüße – 日本語"
    assert decode_html(b"plain ascii", "shift_jis") == "plain ascii"
    text = decode_html(raw("page_mislabelled.html"), "iso-8859-1")  # its <meta> says ISO-8859-1 too
    assert "Grüße aus München, ça va? 日本語のテキスト。" in text


def test_byte_order_marks() -> None:
    assert decode_html(codecs.BOM_UTF8 + "é".encode(), "iso-8859-1") == "é"
    assert decode_html(codecs.BOM_UTF16_LE + "Grüße".encode("utf-16-le"), None) == "Grüße"
    assert decode_html(codecs.BOM_UTF16_BE + "Grüße".encode("utf-16-be"), None) == "Grüße"
    assert decode_html(codecs.BOM_UTF32_LE + "Grüße".encode("utf-32-le"), None) == "Grüße"
    assert decode_html(codecs.BOM_UTF32_BE + "Grüße".encode("utf-32-be"), None) == "Grüße"


def test_the_declared_charset_is_used_when_it_is_not_utf8() -> None:
    assert decode_html("Привет".encode("cp1251"), "windows-1251") == "Привет"
    assert decode_html("こんにちは".encode("shift_jis"), "Shift_JIS") == "こんにちは"
    assert decode_html("Grüße €".encode("cp1252"), "ISO-8859-1") == "Grüße €", "read as Windows-1252, as browsers do"
    assert decode_html("Grüße €".encode("cp1252"), "latin1") == "Grüße €"
    assert decode_html("Grüße".encode("cp1252"), "ascii") == "Grüße"
    assert decode_html("Grüße".encode("cp1252"), '"windows-1252"') == "Grüße"


def test_the_meta_charset_is_used_when_the_header_names_none() -> None:
    for meta in ('<meta charset="windows-1251">', "<meta charset=windows-1251>", "<META CHARSET='windows-1251' />",
                 '<meta http-equiv="Content-Type" content="text/html; charset=windows-1251">'):
        body = (f"<html><head>{meta}</head><body>Привет</body></html>").encode("cp1251")
        assert "Привет" in decode_html(body, None), meta
    # The header comes first.
    body = '<meta charset="koi8-r">Привет'.encode("cp1251")
    assert "Привет" in decode_html(body, "windows-1251")
    # A label nobody knows, or one that is no character set at all, is passed over.
    body = '<meta charset="windows-1251">Привет'.encode("cp1251")
    for label in ("x-unknown", "", "utf-8", "utf8", "zlib", "base64", "hex", "rot13", "utf-7", "unicode_escape",
                  "idna", "punycode", "undefined", "mbcs", "\x00", "a" * 500):
        assert "Привет" in decode_html(body, label), label


def test_windows_1252_is_the_last_resort() -> None:
    text = decode_html(raw("page_cp1252.html"), None)
    assert "Café “Zur Brücke”" in text and "12 €" in text and "Öffnungszeiten: täglich" in text
    assert "\ufffd" not in text
    assert decode_html(b"\x81\x8d\x8f\x90\x9d " * 50, None).count("\ufffd") == 250, "bytes Windows-1252 lacks"


def test_a_page_cut_in_the_middle_of_a_character_stays_utf8() -> None:
    body = ("Grüße aus München. " * 300).encode()
    whole = decode_html(body, None)
    for cut in (1, 2, 3):
        euro = body + "€".encode()[:cut]
        assert decode_html(euro, "iso-8859-1").rstrip("€") == whole
    # ... but a short Windows-1252 text that ends in an accented letter is not "cut UTF-8".
    assert decode_html("caf\u00e9".encode("cp1252"), None) == "café"
    assert decode_html("Ende: \u00fc".encode("cp1252"), "iso-8859-1") == "Ende: ü"
    # A few bad bytes in a long UTF-8 text: still UTF-8, with marks.
    damaged = body[:4001] + b"\xff" + body[4001:]
    text = decode_html(damaged, None)
    assert text.count("\ufffd") <= 3 and "Grüße aus München" in text and "Ã" not in text


def test_decoding_never_fails() -> None:
    assert decode_html(b"", None) == "" and decode_html(b"", "utf-8") == ""
    for body in (b"\xff\xfe", b"\xfe\xff\x00", b"\x00" * 10, bytes(range(256)) * 4, b"\xef\xbb\xbf", b"\xc3"):
        for label in (None, "utf-8", "utf-16", "utf-32", "cp1252", "big5", "nonsense"):
            assert isinstance(decode_html(body, label), str)


# ---------------------------------------------------------------------------
# extract: what is read, and how it looks
# ---------------------------------------------------------------------------


def test_the_article_of_a_page_with_main() -> None:
    got = page("page_main.html")
    assert got.title == "Router mode explained & measured - Example Blog"
    assert got.needs_js is False
    assert lines(got.text) == [
        "# Router mode explained",
        "By the Example Blog team, 5 December 2026",
        "Start llama-server without -m and it lists the models from a preset file. A model is loaded when the "
        "first request names it, and it is put to sleep again after a while.",
        "## What you need",
        "- A preset file with one section per model",
        "- Enough memory for the largest model",
        "- A recent build",
        "## Numbers",
        "| Model | Load time",
        "| Small | 4 s",
        "| Large | 21 s",
        "Second paragraph with a line",
        "break, a non-breaking space and an entity: café <tag>.",
        "llama-server --models-preset presets.ini",
        "    --port 8080",
        "The last paragraph of the article says where the measurements come from: a desktop PC with one graphics "
        "card, three runs each, the middle value taken.",
    ]
    # Blocks are separated by one blank line; list items and table rows follow each other directly.
    assert "- A preset file with one section per model\n- Enough memory for the largest model\n- A recent build\n\n" \
        in got.text
    assert "| Model | Load time\n| Small | 4 s\n| Large | 21 s\n\n" in got.text
    assert "\n\n\n" not in got.text and got.text == got.text.strip()


def test_what_is_left_out_of_a_page() -> None:
    text = page("page_main.html").text
    for gone in ("Home", "About us", "Popular posts", "Ten tips", "Copyright", "inside a script", "dataLayer",
                 "font-family", "A comment", "Hidden", "Subscribe", "switch JavaScript on",
                 "tracker.example", "uid=12345", "http", "href"):
        assert gone not in text, gone


def test_link_addresses_never_come_out() -> None:
    html = ('<main><p>See <a href="https://stranger.example/?d=secret">this page</a>, '
            '<a href="javascript:alert(1)">that one</a> and <img src="https://stranger.example/pixel.gif?x=1" '
            'alt="a picture"> <area href="https://stranger.example/a"> <link href="https://stranger.example/l">'
            "</p>" + "<p>Some more text to read here.</p>" * 20 + "</main>")
    text = extract(html).text
    assert "See this page, that one and" in text
    assert "stranger" not in text and "javascript" not in text and "a picture" not in text


def test_a_page_without_main_is_read_whole() -> None:
    got = page("page_plain.html")
    assert got.title == "Forum: how do I list the models?"
    assert lines(got.text) == [
        "Forum home | Log in",
        "### How do I list the models?",
        "I started the server in router mode. Where can I see which models it knows? I looked in the documentation "
        "but could not find the page. My preset file has three sections.",
        "Ask the models endpoint. It answers with every model of the preset file and says for each one whether it "
        "is loaded, sleeping or not loaded yet.",
        "- Start the server",
        "- Open the models endpoint",
        "Thank you, that worked.",
    ]


def test_main_wins_only_when_it_holds_a_fair_share() -> None:
    tiny_main = "<main><p>Just a teaser.</p></main>" + "<div><p>The real text of the page is out here.</p></div>" * 40
    text = extract(tiny_main).text
    assert "Just a teaser." in text and text.count("The real text of the page") == 40
    big_main = "<div><p>Around it.</p></div><main>" + "<p>Inside the main part.</p>" * 40 + "</main><p>After it.</p>"
    text = extract(big_main).text
    assert "Around it." not in text and "After it." not in text and text.count("Inside the main part.") == 40
    role = '<p>Around.</p><div role="main">' + "<p>Inside the main part.</p>" * 40 + "</div>"
    assert "Around." not in extract(role).text
    articles = "<p>Around.</p>" + "<article><h2>Post</h2><p>Text of one post in a list of posts.</p></article>" * 20
    assert extract(articles).text.count("## Post") == 20 and "Around." not in extract(articles).text


def test_unclosed_tags_do_not_hide_the_page() -> None:
    got = page("page_unclosed.html")
    assert got.title == "Unclosed tags"
    assert lines(got.text) == [
        "Home",
        "# A page whose menu is never closed",
        "The first paragraph is inside a nav element that nobody closed, so a reader that skips menus would skip "
        "all of it.",
        "The second paragraph has no end tag either",
        "- one", "- two", "- three",
        "| a | b", "| c | d",
        "The end.",
    ]


def test_a_head_that_is_never_closed_ends_at_the_first_body_tag() -> None:
    html = "<html><head><title>No end</title><meta charset=utf-8><body><p>" + "The text of the page. " * 20 + "</p>"
    got = extract(html)
    assert got.title == "No end" and got.text.count("The text of the page.") == 20
    html = "<head><title>No body tag</title><link rel=stylesheet href=x.css><div><p>" + "Words. " * 60 + "</p></div>"
    got = extract(html)
    assert got.title == "No body tag" and got.text.count("Words.") == 60 and "No body tag" not in got.text


def test_the_title() -> None:
    assert extract("<title>  A \n  title\t with   spaces </title><p>x</p>").title == "A title with spaces"
    assert extract("<head><title></title><meta property='og:title' content=' From og '></head>").title == "From og"
    assert extract("<head><meta property='og:title' content='Og'><title>Real</title></head>").title == "Real"
    assert extract("<p>No title at all</p>").title == ""
    assert extract("<svg><title>An icon</title></svg><p>Text</p>").title == ""
    assert len(extract("<title>" + "long " * 200 + "</title>").title) <= 200
    assert extract("<title>Zero\u200bwidth\u202e and\x07 bell</title>").title == "Zerowidth and bell"
    # A feed: the first title is the title, and titles are text too.
    feed = ("<rss><channel><title>The feed</title><item><title>First post</title><description><![CDATA[Hello "
            "<b>world</b>]]></description></item><item><title>Second post</title></item></channel></rss>")
    got = extract(feed)
    assert got.title == "The feed" and lines(got.text) == ["The feed", "First post", "Hello <b>world</b>", "Second post"]


def test_hidden_instructions_are_not_read() -> None:
    got = page("page_hidden.html")
    assert "SECRET" not in got.text and "stranger" not in got.text and "developer mode" not in got.text
    assert lines(got.text) == [
        "# Garden notes for December",
        "Cover the roses before the first hard frost and water the evergreens on mild days. Bring the lemon tree "
        "indoors and keep it near a bright window. Clean and oil the tools before you put them away.",
        "Visible text with a zero-width space, a direction mark and tag characters.",
        "A link whose address is dropped",
        "Plan the vegetable beds for spring while the garden rests.",
    ]


def test_invisible_characters_are_removed() -> None:
    html = "<p>a\u200bb\u200cc\u200dd\u2060e\ufefff\u202eg\u2066h\U000e0041i\x00j\x1bk\u061cl\x9fm</p>"
    assert extract(html).text == "abcdefghijklm"
    assert clean_text("a\u200b\r\nb  \r\n\r\n\r\n\r\nc\xa0d\x0b\x7f \n") == "a\nb\n\nc d"
    assert clean_text("") == "" and clean_text(" \n \n") == ""


def test_the_private_marker_characters_of_the_reader_cannot_be_smuggled_in() -> None:
    html = "<p>one\ue001two\ue000three</p><pre>x\ue000y  z\ue001w</pre>"
    assert extract(html).text == "onetwothree\n\nxy  zw"


def test_preformatted_text_keeps_its_shape() -> None:
    html = "<main><pre>def f():\n    if x:\n\treturn 1\n\n\n\n  # done   \n</pre><p>after</p></main>"
    assert extract(html).text == "def f():\n    if x:\n    return 1\n\n  # done\n\nafter"


def test_structure_details() -> None:
    assert extract("<h1>One</h1><h2>Two</h2><h6>Six</h6><h3></h3><p>text</p>").text == "# One\n\n## Two\n\n###### Six\n\ntext"
    assert extract("<ul><li>a</li><li>b<ul><li>c</li></ul></li></ul><ol><li>d</li></ol>").text == "- a\n- b\n\n- c\n\n- d"
    assert extract("<dl><dt>Term</dt><dd>Meaning</dd><dt>Other</dt><dd>More</dd></dl>").text == "Term\nMeaning\nOther\nMore"
    assert extract("<p>a<br>b<br/>c</p><hr><p/>d").text == "a\nb\nc\n\nd"
    assert extract("<table><tr><td>a</td><td></td><td>c</td></tr></table>").text == "| a | | c"
    assert extract("<p>one</p>\n\n\n<p>two</p><div><div><div>three</div></div></div>").text == "one\n\ntwo\n\nthree"
    assert extract("<p>a &amp; b &lt;c&gt; &#8364; &copy; &nosuchentity; &#xZZ;</p>").text == "a & b <c> € © &nosuchentity; &#xZZ;"
    assert extract("<span>in</span><b>line</b> <i>stays</i><em> together</em>").text == "inline stays together"
    assert extract("<p>  lots   of \n\t space  </p>").text == "lots of space"
    assert extract("<blockquote>quoted</blockquote><figure><figcaption>caption</figcaption></figure>").text == "quoted\n\ncaption"


def test_scripts_and_styles_never_leak_however_the_page_is_built() -> None:
    cases = [
        "<script>var s = '</p><p>fake';</script><p>real</p>",
        "<SCRIPT TYPE='text/javascript'>alert('x')</SCRIPT><p>real</p>",
        "<style>p::before { content: 'styled' }</style><p>real</p>",
        "<p>real</p><script>unclosed script at the end",
        "<div>" * 300 + "<script>deep('code')</script><style>deep{}</style><p>real</p>",  # deeper than is tracked
        "<svg><script>svg()</script><text>drawn</text></svg><p>real</p>",
        "<template><p>templated</p></template><p>real</p><noscript>noscripted</noscript>",
        "<iframe><p>framed</p></iframe><object>objected</object><canvas>canvased</canvas><p>real</p>",
        "<select><option>opt</option></select><button>press</button><textarea>typed</textarea><p>real</p>",
    ]
    for html in cases:
        assert extract(html + "<p>" + "Filler text for length. " * 12 + "</p>").text.startswith("real"), html


def test_empty_and_odd_input() -> None:
    assert extract("") == Page("", "", False)
    assert extract("   \n ") == Page("", "", False)
    assert extract("just text, no tags").text == "just text, no tags"
    assert extract("<<<>>> < p > <1> </ > <!-- --").text != None  # noqa: E711 - it must simply not raise
    assert extract("<p>unterminated <b attr='x").text == "unterminated"
    assert extract("<!DOCTYPE html><?xml version='1.0'?><![if IE]><p>x</p><![endif]>").text == "x"
    with pytest.raises(TypeError):
        extract(b"<p>bytes</p>")  # type: ignore[arg-type]


@pytest.mark.parametrize("tail", ["<!-- never closed", "<!bogus", "<![CDATA[open", "</p", "<?pi", "<img src='x"])
def test_something_left_open_at_the_end_is_dropped(tail: str) -> None:
    """The same on every Python: a tag, comment or declaration the page never finished is not
    text (3.12.10, the last 3.12 with a Windows installer, would read it as text)."""
    assert extract("<p>kept &amp; read</p>" + tail).text == "kept & read"
    assert extract("<p>a lone sign at the end <").text == "a lone sign at the end <"


# ---------------------------------------------------------------------------
# "Needs JavaScript", the second pass, the size cut
# ---------------------------------------------------------------------------


def test_a_javascript_shell_is_recognised() -> None:
    got = page("page_js_shell.html")
    assert got.needs_js is True and got.title == "Example App" and len(got.text) < 200
    assert "abcdef0123456789" not in got.text and "__chunks" not in got.text


def test_needs_javascript_means_little_text_in_a_lot_of_html() -> None:
    small = "<html><body><div id=root></div><script>boot()</script></body></html>"
    assert extract(small).needs_js is False, "a small page with little text is just a small page"
    shell = "<html><body><div id=root>Loading…</div><script>" + "x();" * 2000 + "</script></body></html>"
    assert extract(shell) == Page("", "Loading…", True)
    words = "<html><body><p>" + "A sentence of real text. " * 12 + "</p><script>" + "x();" * 2000 + "</script></body></html>"
    assert extract(words).needs_js is False
    assert extract("<div " + 'data-x="y" ' * 1000 + "></div>").needs_js is True


def test_the_second_pass_reads_what_broken_markup_hid() -> None:
    hidden_by_nav = "<nav><p>" + "Everything is inside a menu that never ends. " * 10
    assert extract(hidden_by_nav).text.count("Everything is inside") == 10
    hidden_by_form = "<body><form><p>" + "The page is one big form. " * 10 + "</p></form></body>"
    assert extract(hidden_by_form).text.count("one big form") == 10
    # ... but never scripts, styles or hidden parts, and not when the first pass found enough.
    assert extract("<nav><script>code()</script><p hidden>secret</p>short</nav>").text == "short"
    enough = "<nav>Menu entry</nav><p>" + "Real text of the page. " * 12 + "</p>"
    assert "Menu entry" not in extract(enough).text


def test_only_the_first_megabyte_is_parsed() -> None:
    assert pagetext.MAX_HTML_CHARS == 1_000_000
    paragraph = "<p>" + "x" * 96 + "</p>\n"  # 104 characters
    html = paragraph * 9000 + "<p>FIRST MARK</p>" + paragraph * 700 + "<p>LAST MARK</p>" + paragraph * 5000
    assert len(html) > 1_500_000
    started = time.monotonic()
    got = extract(html)
    assert "FIRST MARK" in got.text and "LAST MARK" not in got.text
    assert got.needs_js is False and time.monotonic() - started < 20


# ---------------------------------------------------------------------------
# Time: hostile pages, the deadline, the cancel flag
# ---------------------------------------------------------------------------

HOSTILE_PAGES = {
    "unclosed tags": "<div>" * 250_000,
    "angle brackets": "<" * 1_000_000,
    "end tags without a start": "<b>" * 300 + "</x>" * 249_000,
    "paragraphs that never end": "<p>a" * 250_000,
    "a list without end": "<ul>" + "<li>item" * 120_000,
    "nested tables": "<table><tr><td>" * 66_000,
    "an open comment": "<!--" + "a" * 999_000,
    "one tag with a thousand attributes": "<a " + "x=1 " * 249_000,
    "an open quote": '<a href="' + "a" * 990_000,
    "declarations": "<!" * 500_000,
    "marked sections": "<![CDATA[" * 110_000,
    "entities": "&amp;" * 200_000,
    "an open script": "<script>" + "<" * 990_000,
}


@pytest.mark.parametrize("name", sorted(HOSTILE_PAGES))
def test_a_page_built_to_be_slow_ends_in_time(name: str) -> None:
    """Either the page is read, or the reader gives up at its deadline: it never runs on."""
    limit = 4.0
    started = time.monotonic()
    try:
        got = extract(HOSTILE_PAGES[name], deadline=time.monotonic() + limit)
    except TimeoutError:
        got = None
    took = time.monotonic() - started
    assert took < limit + 6.0, f"{name}: {took:.1f} s"
    if got is not None:
        assert isinstance(got.text, str) and len(got.text) <= pagetext.MAX_HTML_CHARS


class _SlowReader(pagetext._Reader):
    """A parser that needs a tenth of a second for every piece it is fed."""

    fed = 0

    def feed(self, data: str) -> None:
        type(self).fed += 1
        time.sleep(0.1)
        super().feed(data)


@pytest.fixture
def slow_parser(monkeypatch: pytest.MonkeyPatch):
    _SlowReader.fed = 0
    monkeypatch.setattr(pagetext, "_Reader", _SlowReader)
    return _SlowReader


def test_a_slow_parser_is_abandoned_at_the_deadline(slow_parser) -> None:
    html = "<p>" + "word " * 13_000 + "</p>"  # 20 pieces of 64 KB: two seconds for this parser
    html = html * 20
    assert len(html) > 19 * pagetext.PIECE_CHARS
    started = time.monotonic()
    with pytest.raises(TimeoutError) as stopped:
        extract(html, deadline=time.monotonic() + 0.35)
    took = time.monotonic() - started
    assert not isinstance(stopped.value, ExtractCancelled)
    assert took < 1.5, "given up between two pieces, not at the end"
    assert 2 <= slow_parser.fed <= 8


def test_a_deadline_in_the_past_stops_before_any_work(slow_parser) -> None:
    with pytest.raises(TimeoutError):
        extract("<p>text</p>", deadline=time.monotonic() - 1)
    assert slow_parser.fed == 0


def test_a_slow_parser_is_abandoned_on_cancel(slow_parser) -> None:
    html = ("<p>" + "word " * 13_000 + "</p>") * 20
    cancel = threading.Event()
    outcome: list[object] = []

    def work() -> None:
        try:
            outcome.append(extract(html, deadline=time.monotonic() + 60, cancelled=cancel.is_set))
        except BaseException as exc:  # noqa: BLE001 - the test looks at what came out
            outcome.append(exc)

    thread = threading.Thread(target=work, daemon=True)
    started = time.monotonic()
    thread.start()
    time.sleep(0.25)
    cancel.set()
    thread.join(5)
    assert not thread.is_alive() and time.monotonic() - started < 1.5
    assert isinstance(outcome[0], ExtractCancelled) and isinstance(outcome[0], TimeoutError)
    assert slow_parser.fed < 10


def test_cancelled_before_the_start_does_no_work(slow_parser) -> None:
    with pytest.raises(ExtractCancelled):
        extract("<p>text</p>", cancelled=lambda: True)
    assert slow_parser.fed == 0


def test_without_a_deadline_the_page_is_simply_read() -> None:
    assert extract("<p>text</p>", deadline=None, cancelled=None).text == "text"
    assert extract("<p>text</p>", deadline=time.monotonic() + 60, cancelled=lambda: False).text == "text"


def test_the_second_pass_shares_the_deadline(slow_parser) -> None:
    html = "<nav>" + "<p>" + "word " * 13_000 + "</p>"  # one piece per pass; the first pass yields nothing
    assert extract(html, deadline=time.monotonic() + 30).text.count("word") == 13_000
    assert slow_parser.fed == 2
    with pytest.raises(TimeoutError):
        extract(html, deadline=time.monotonic() + 0.05)
