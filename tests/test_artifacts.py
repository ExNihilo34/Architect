"""architect.artifacts: finding artifacts in a reply's text and keeping them with their versions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from architect import artifacts
from architect.artifacts import ArtifactStore, Found, parse
from architect.schema import NotFound, UserError

CASES = json.loads((Path(__file__).parent / "fixtures" / "artifact_cases.json").read_text(encoding="utf-8"))
CHAT = "c0ffee0123456789"
OTHER = "badc0de123456789"
F = "```"


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_the_parser_finds_what_the_web_app_finds(case: dict) -> None:
    got = [{"title": f.title, "language": f.language, "content": f.content, "closed": f.closed,
            "kind": artifacts.kind_of(f.language, f.content)} for f in parse(case["text"])]
    assert got == case["found"]


def test_start_and_end_point_at_the_whole_block() -> None:
    text = f"Before.\r\n\r\nArtifact: A\r\n{F}html\r\n<p>x</p>\r\n{F}\r\nAfter."
    (found,) = parse(text)
    src = text.replace("\r\n", "\n")
    assert src[found.start:found.end] == f"Artifact: A\n{F}html\n<p>x</p>\n{F}"
    assert src[found.end:] == "\nAfter."


def test_odd_input_is_no_artifact() -> None:
    assert parse("") == [] and parse(None) == [] and parse(42) == []  # type: ignore[arg-type]
    assert parse(f"{F}html\n<p></p>\n{F}") == []


def test_titles_and_file_names() -> None:
    assert artifacts.clean_title("  **My   plan** ") == "My plan"
    assert artifacts.clean_title("`snake_game.py`") == "snake_game.py"
    assert artifacts.clean_title("__Bold__") == "Bold"
    assert artifacts.clean_title("") == "Untitled"
    assert len(artifacts.clean_title("x" * 300)) == artifacts.MAX_TITLE
    assert artifacts.clean_title("a​b\x07c") == "abc"
    assert artifacts.title_key("  Landing   PAGE ") == artifacts.title_key("landing page")
    assert artifacts.file_name("Snake: the game?", "python") == "Snake- the game-.py"
    assert artifacts.file_name("con", "html", "html") == "con-artifact.html"
    assert artifacts.file_name("Dockerfile", "dockerfile") == "Dockerfile"
    assert artifacts.file_name("notes.md", "md", "markdown") == "notes.md"
    assert artifacts.file_name("", "") == "Untitled.txt"
    assert artifacts.file_name("../../etc/passwd", "sh") == "-..-etc-passwd.sh"
    assert artifacts.extension("xml", "svg") == "svg" and artifacts.extension("klingon") == "txt"


def test_an_old_version_in_an_earlier_reply_becomes_one_line() -> None:
    old = f"Here it is.\n\nArtifact: Page\n{F}html\n<p>one</p>\n{F}\n\nAnd a note.\n\nArtifact: Other\n{F}css\na{{}}\n{F}"
    short = artifacts.shorten_old(old, {artifacts.title_key("PAGE")})
    assert "<p>one</p>" not in short and "a{}" in short
    assert 'An earlier version of the artifact "Page" was here' in short
    assert short.startswith("Here it is.\n\n[") and "And a note." in short
    assert artifacts.shorten_old(old, set()) == old
    assert artifacts.shorten_old(old, {"something else"}) == old
    # One that was never closed (a stopped reply) is left alone: it may be all there is.
    cut = f"Artifact: Page\n{F}html\n<p>half"
    assert artifacts.shorten_old(cut, {artifacts.title_key("Page")}) == cut


def _found(title: str, content: str, language: str = "html") -> Found:
    return Found(title, language, content, 0, 0, True)


def test_a_reply_s_artifacts_are_kept_and_the_same_title_makes_a_new_version(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    refs = store.record(CHAT, "m1", [_found("Page", "<p>1</p>"), _found("Notes", "# n", "markdown")], model_name="Test 4B")
    assert [(r["title"], r["version"], r["kind"], r["language"]) for r in refs] == [
        ("Page", 1, "html", "html"), ("Notes", 1, "markdown", "markdown")]
    page_id = refs[0]["id"]

    again = store.record(CHAT, "m2", [_found("  page ", "<p>2</p>")])
    assert again[0]["id"] == page_id and again[0]["version"] == 2 and again[0]["title"] == "page"
    same = store.record(CHAT, "m3", [_found("Page", "<p>2</p>")])  # the same text: no new version
    assert same[0]["id"] == page_id and same[0]["version"] == 2

    full = store.get(page_id)
    assert [v["n"] for v in full["versions"]] == [1, 2]
    assert full["versions"][0] == {"n": 1, "content": "<p>1</p>", "createdAt": full["versions"][0]["createdAt"],
                                   "messageId": "m1", "modelName": "Test 4B"}
    summary, version = store.version(page_id, 1)
    assert version["content"] == "<p>1</p>" and summary["version"] == 2 and summary["versions"] == 2
    assert store.version(page_id)[1]["content"] == "<p>2</p>"
    with pytest.raises(NotFound):
        store.version(page_id, 9)

    # Another chat with the same title has an artifact of its own.
    other = store.record(OTHER, "m1", [_found("Page", "<p>x</p>")])
    assert other[0]["id"] != page_id and other[0]["version"] == 1
    assert {s["title"] for s in store.list([CHAT])} == {"page", "Notes"}
    assert len(store.list()) == 3 and store.list([])  == []
    assert store.list()[0]["updatedAt"] >= store.list()[-1]["updatedAt"]


def test_what_is_kept_survives_a_restart_and_bad_files_are_skipped(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    store = ArtifactStore(root)
    (ref,) = store.record(CHAT, "m1", [_found("Page", "<p>1</p>")])
    (root / "nothex.json").write_text("{}", encoding="utf-8")
    (root / "0123456789abcdef.json").write_text("not json", encoding="utf-8")
    (root / "fedcba9876543210.json").write_text(json.dumps({"chatId": CHAT, "versions": []}), encoding="utf-8")
    opened = ArtifactStore(root)
    assert [s["id"] for s in opened.list()] == [ref["id"]]
    assert opened.get(ref["id"])["versions"][0]["content"] == "<p>1</p>"
    assert opened.titles(CHAT) == {"page": ref["id"]}
    # A new version after the restart continues the count.
    assert opened.record(CHAT, "m2", [_found("Page", "<p>2</p>")])[0]["version"] == 2


def test_limits(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    assert store.record(CHAT, "m1", [_found("Empty", "  \n")]) == []
    assert store.record(CHAT, "m1", [_found("Huge", "x" * (artifacts.MAX_ARTIFACT_CHARS + 1))]) == []
    assert store.record("not an id", "m1", [_found("Page", "x")]) == []
    many = [_found(f"A{i}", "x") for i in range(artifacts.MAX_PER_MESSAGE + 3)]
    assert len(store.record(CHAT, "m1", many)) == artifacts.MAX_PER_MESSAGE
    for i in range(artifacts.MAX_VERSIONS + 5):
        (ref,) = store.record(OTHER, f"m{i}", [_found("Page", f"<p>{i}</p>")])
    full = store.get(ref["id"])
    assert len(full["versions"]) == artifacts.MAX_VERSIONS
    assert full["versions"][-1]["n"] == artifacts.MAX_VERSIONS + 5 and full["versions"][0]["n"] == 6


def test_the_person_s_own_version_a_new_title_and_deleting(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    (page,) = store.record(CHAT, "m1", [_found("Page", "<p>1</p>")])
    (notes,) = store.record(CHAT, "m1", [_found("Notes", "n", "md")])
    edited = store.add_version(page["id"], "<p>mine</p>", by="pc")
    assert edited["version"] == 2 and store.get(page["id"])["versions"][-1]["by"] == "pc"
    assert store.add_version(page["id"], "<p>mine</p>")["version"] == 2  # unchanged: no new version
    with pytest.raises(UserError):
        store.add_version(page["id"], "   ")
    with pytest.raises(UserError):
        store.add_version(page["id"], "x" * (artifacts.MAX_ARTIFACT_CHARS + 1))

    with pytest.raises(UserError):
        store.rename(page["id"], "notes")  # taken in this chat
    assert store.rename(page["id"], "Home page")["title"] == "Home page"
    assert store.titles(CHAT) == {"home page": page["id"], "notes": notes["id"]}
    # The model writes "Home page" again: the next version of the renamed artifact.
    assert store.record(CHAT, "m2", [_found("Home page", "<p>3</p>")])[0] == {
        "id": page["id"], "version": 3, "title": "Home page", "kind": "html", "language": "html"}

    store.delete(notes["id"])
    with pytest.raises(NotFound):
        store.get(notes["id"])
    with pytest.raises(NotFound):
        store.delete(notes["id"])
    with pytest.raises(NotFound):
        store.get("../../config")
    store.delete_for_chat(CHAT)
    assert store.list() == [] and not list((tmp_path / "artifacts").glob("*.json"))


def test_a_full_disk_leaves_the_reply_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = ArtifactStore(tmp_path / "artifacts")

    def fail(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(artifacts, "write_json_atomic", fail)
    assert store.record(CHAT, "m1", [_found("Page", "<p>1</p>")]) == []
    assert store.list() == []
