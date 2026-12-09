"""architect.textindex: passages, search terms and BM25 ranking."""

from __future__ import annotations

import time

import pytest

from architect import textindex
from architect.textindex import Index, chunks, parts, places, tokens

# ---------------------------------------------------------------------------
# Cutting into passages
# ---------------------------------------------------------------------------


def _prose(paragraphs: int, words: int = 60) -> str:
    return "\n\n".join(" ".join(f"word{p}x{w}" for w in range(words)) + "." for p in range(paragraphs))


def test_chunks_stay_within_the_size_and_cover_the_whole_text():
    text = _prose(40)
    found = chunks(text, 1600, 200)
    assert len(found) > 5
    assert all(len(c.text) <= 1600 for c in found)
    # Every word of the text is in some passage, in order.
    joined = " ".join(c.text for c in found)
    for p in range(40):
        assert f"word{p}x0 " in joined and f"word{p}x59." in joined
    starts = [c.start for c in found]
    assert starts == sorted(starts) and starts[0] == 0


def test_chunks_end_at_a_blank_line_in_the_second_half_and_overlap():
    text = ("a" * 900) + "\n\n" + ("b " * 600)
    first, second = chunks(text, 1600, 200)[:2]
    assert first.text == "a" * 900  # cut at the blank line, not in the middle of the b's
    assert second.start < 902 + 1  # the next passage overlaps the end of the first
    assert second.text.lstrip("a").startswith("b") or second.text.startswith("b")


def test_chunks_cut_at_a_line_a_sentence_or_a_space_when_there_is_no_blank_line():
    text = "One sentence here. " * 200
    found = chunks(text, 400, 50)
    assert all(c.text.endswith(".") for c in found[:-1])
    words = ("x" * 7 + " ") * 300
    assert all(not c.text.endswith("xx x") for c in chunks(words, 400, 50))  # never inside a word


def test_chunks_of_an_empty_or_blank_text():
    assert chunks("") == []
    assert chunks("   \n\n  ") == []
    assert chunks("short") == [textindex.Chunk("short", 0, "")]


def test_where_names_the_page_slide_sheet_or_heading():
    pdf = "\n\n".join(f"[page {n}]\n" + f"Text of page {n}. " * 40 for n in range(1, 6))
    wheres = [c.where for c in chunks(pdf, 800, 100)]
    assert wheres[0] == "page 1" and "page 5" in wheres and all(w.startswith("page ") for w in wheres)
    deck = "## Slide 1\nRoadmap\n\n## Slide 2\nQuestions"
    assert places(deck) == [(0, "slide 1"), (deck.index("## Slide 2"), "slide 2")]
    book = "## Sheet: Costs  and  more\nA | B"
    assert places(book) == [(0, "sheet Costs and more")]
    notes = "Intro\n\n# Insulation\n\nThe roof needs wool.\n### Price ###\n12 euros"
    assert [name for _, name in places(notes)] == ["Insulation", "Price"]


def test_a_hash_line_in_program_code_is_not_a_heading():
    code = "# set the port\nport = 8080\n# and the host\nhost = 'x'\n"
    assert places(code, headings=False) == []
    assert chunks(code, headings=False)[0].where == ""
    assert chunks(code)[0].where == "set the port"


def test_a_place_mark_at_the_end_of_the_overlap_does_not_name_the_next_passage():
    text = "[page 1]\n" + "alpha " * 250 + "\n[page 2]\n" + "beta " * 250
    found = chunks(text, 1600, 200)
    assert found[0].where == "page 1"
    assert found[-1].where == "page 2"


def test_a_passage_across_two_pages_is_named_after_the_one_it_mostly_holds():
    text = "[page 1]\n" + "alpha " * 100 + "\n[page 2]\n" + "beta " * 300
    found = chunks(text, 1600, 200)
    assert found[0].text.startswith("[page 1]") and "[page 2]" in found[0].text
    assert found[0].where == "page 2"  # 600 characters of page 1, about 1,000 of page 2
    assert chunks("Intro.\n[page 4]\n" + "x " * 50)[0].where == "page 4"


def test_parts_follow_each_other_without_overlap():
    text = _prose(30)
    bounds = parts(text, 2000)
    assert len(bounds) > 3
    assert all(end - start <= 2000 for start, end in bounds)
    assert all(a[1] <= b[0] for a, b in zip(bounds, bounds[1:], strict=False))
    rebuilt = "".join(text[s:e] for s, e in bounds)
    assert rebuilt.replace("\n", "").replace(" ", "") == text.replace("\n", "").replace(" ", "")
    assert parts("", 2000) == [(0, 0)]
    assert parts("  \n hello \n", 2000) == [(4, 9)]


# ---------------------------------------------------------------------------
# Search terms
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("text", "expected"), [
    ("The Invoices", ["invoic"]),
    ("invoice", ["invoic"]),
    ("Café CAFE cafe", ["cafe", "cafe", "cafe"]),
    ("Über uber", ["uber", "uber"]),
    ("running runs", ["run", "run"]),
    ("stopped stopping stop", ["stop", "stop", "stop"]),
    ("priced pricing price prices", ["pric", "pric", "pric", "pric"]),
    ("boxes classes", ["box", "class"]),
    ("the and of is", []),
])
def test_words_are_folded_and_lightly_stemmed(text, expected):
    assert tokens(text) == expected


def test_a_term_like_an_invoice_number_is_found_whole_and_by_its_parts():
    found = tokens("Invoice INV-1003 from example.org")
    assert "inv-1003" in found and "inv" in found and "1003" in found
    assert "example.org" in found and tokens("example")[0] in found and "org" in found


def test_text_without_spaces_is_indexed_as_pairs_of_letters():
    found = tokens("東京都の天気")
    assert "東京" in found and "京都" in found
    assert tokens("東") == ["東"]


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------


def test_the_passage_with_the_words_ranks_first():
    docs = [
        ("notes.md Garden", "Plant two apple trees in spring."),
        ("offer.pdf page 3", "Insulation of the roof costs 4,200 euros. The price includes the material."),
        ("offer.pdf page 1", "Offer for the roof from a roofing company."),
    ]
    index = Index(docs)
    ranked = index.search("roof insulation price", 3)
    assert ranked[0][0] == 1
    assert {i for i, _ in ranked} == {1, 2}  # the garden shares no word and is never returned
    assert ranked[0][1] > ranked[1][1] > 0


def test_the_title_counts_double():
    index = Index([("garden.md", "trees"), ("other.md", "garden trees")])
    assert index.search("garden", 2)[0][0] == 0


def test_k_and_all_matches():
    index = Index([(f"f{i}", "apple pie" if i % 2 else "pear") for i in range(10)])
    assert len(index.search("apple", 3)) == 3
    assert len(index.search("apple", None)) == 5
    assert index.search("apple", 0) == []
    assert index.search("banana", 5) == []
    assert Index([]).search("apple", 5) == [] and len(Index([])) == 0


def test_an_invoice_number_finds_its_passage():
    index = Index([("a.pdf", "Invoice INV-1003 was paid."), ("b.pdf", "Invoice INV-1004 is open.")])
    assert index.search("INV-1003", 1)[0][0] == 0
    assert index.search("1004", 1)[0][0] == 1


def test_indexing_a_large_text_is_quick():
    text = _prose(2500, 40)  # about 1.3 million characters
    started = time.monotonic()
    found = chunks(text)
    index = Index([("big.txt", c.text) for c in found])
    built = time.monotonic() - started
    started = time.monotonic()
    index.search("word17x3 word2400x9", 5)
    assert built < 20 and time.monotonic() - started < 1
