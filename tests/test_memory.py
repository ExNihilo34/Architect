"""architect.memory: notes per subject, an index file, and what a model is shown of them."""

from __future__ import annotations

from pathlib import Path

import pytest

from architect import memory
from architect.memory import APP, MemoryStore
from architect.schema import NotFound, UserError

PROJECT = "abcdef0123456789"


def test_remembering_makes_a_note_per_subject_and_an_index(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    assert store.notes(APP) == [] and store.block(APP, 5000) == ""
    assert "(Nothing yet.)" in store.export(APP)

    note = store.remember(APP, "Preferences", "- Likes short answers.  ")
    assert note is not None and note["id"] == "preferences" and note["text"] == "- Likes short answers."
    assert store.remember(APP, "preferences", "likes short answers") is None  # the same fact again
    store.remember(APP, "Preferences", "Works as a nurse.\nOn night shifts.")
    store.remember(APP, "Home network", "The PC is called my-pc.")
    assert store.remember(APP, "Empty", "   ") is None

    assert [(n["name"], n["facts"]) for n in store.notes(APP)] == [("Home network", 1), ("Preferences", 2)]
    assert store.read(APP, "preferences")["text"] == "- Likes short answers.\n- Works as a nurse. On night shifts."
    assert store.notes(APP)[1]["description"] == "Likes short answers."

    folder = tmp_path / "memory" / "app"
    index = (folder / "MEMORY.md").read_text(encoding="utf-8")
    assert "# Architect's memory" in index
    assert "- [Home network](home-network.md): The PC is called my-pc." in index
    assert "- [Preferences](preferences.md): Likes short answers." in index
    raw = (folder / "preferences.md").read_text(encoding="utf-8")
    assert raw.startswith("---\nname: Preferences\ndescription: \nupdated: ") and raw.endswith("On night shifts.\n")
    assert store.export(APP) == ("# Architect's memory\n\n## Home network\n\n- The PC is called my-pc.\n\n"
                                 "## Preferences\n\n- Likes short answers.\n- Works as a nurse. On night shifts.\n")
    assert store.version(APP) == 3


def test_a_project_s_memory_is_its_own_and_survives_a_restart(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    store.remember(PROJECT, "Decisions", "The roof gets clay tiles.")
    store.remember(APP, "Preferences", "Metric units.")
    assert [n["name"] for n in store.notes(PROJECT)] == ["Decisions"]
    assert [n["name"] for n in store.notes(APP)] == ["Preferences"]
    assert (tmp_path / "memory" / "projects" / PROJECT / "decisions.md").exists()
    assert "# Project memory" in (tmp_path / "memory" / "projects" / PROJECT / "MEMORY.md").read_text(encoding="utf-8")

    again = MemoryStore(tmp_path / "memory")  # another start, another model: the same notes
    assert again.read(PROJECT, "decisions")["text"] == "- The roof gets clay tiles."
    again.clear(PROJECT)
    assert again.notes(PROJECT) == [] and not (tmp_path / "memory" / "projects" / PROJECT).exists()
    assert [n["name"] for n in again.notes(APP)] == ["Preferences"]
    for bad in ("", "../app", "APP", "projects", "xyz", None, 5):
        with pytest.raises(NotFound):
            again.notes(bad)  # type: ignore[arg-type]


def test_the_person_can_write_rename_and_delete_notes(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    made = store.save(APP, None, name="  About   me ", text="- I am Alex.\r\n- I live in Lisbon.\n")
    assert made["id"] == "about-me" and made["name"] == "About me" and made["text"] == "- I am Alex.\n- I live in Lisbon."
    with pytest.raises(UserError):
        store.save(APP, None, name="about me", text="x")
    with pytest.raises(UserError):
        store.save(APP, None, name="   ", text="x")
    with pytest.raises(UserError):
        store.save(APP, "about-me", text="x" * (memory.MAX_NOTE_CHARS + 1))
    second = store.save(APP, None, name="About me!", text="other")
    assert second["id"] == "about-me-2"

    changed = store.save(APP, "about-me", name="Me", description="Who the person is")
    assert changed["name"] == "Me" and changed["id"] == "about-me" and changed["description"] == "Who the person is"
    assert changed["text"] == "- I am Alex.\n- I live in Lisbon."
    with pytest.raises(UserError):
        store.save(APP, "about-me-2", name="me")
    # Architect's own remembering finds the renamed note by its name.
    assert store.remember(APP, "me", "Has two cats.")["id"] == "about-me"

    store.delete(APP, "about-me-2")
    with pytest.raises(NotFound):
        store.read(APP, "about-me-2")
    with pytest.raises(NotFound):
        store.delete(APP, "../../config")
    assert [n["id"] for n in store.notes(APP)] == ["about-me"]


def test_forgetting_removes_the_lines_that_hold_the_words(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    store.remember(APP, "Food", "Is vegetarian.")
    store.remember(APP, "Food", "Allergic to peanuts.")
    store.remember(APP, "Work", "Works at a bakery in Porto.")
    assert store.forget(APP, "Food", "vegetarian") == 1
    assert store.read(APP, "food")["text"] == "- Allergic to peanuts."
    assert store.forget(APP, "", "bakery Porto") == 1  # no subject: every note is looked at
    assert [n["name"] for n in store.notes(APP)] == ["Food"]  # the note left empty is gone
    assert store.forget(APP, "Food", "") == 0 and store.forget(APP, "Nothing", "zebra") == 0


def test_a_note_written_by_hand_is_read_as_it_is(tmp_path: Path) -> None:
    folder = tmp_path / "memory" / "app"
    folder.mkdir(parents=True)
    (folder / "my-setup.md").write_text("The printer is in the hall.\n", encoding="utf-8")
    (folder / "Not A Note.md").write_text("ignored", encoding="utf-8")
    (folder / "readme.txt").write_text("ignored", encoding="utf-8")
    store = MemoryStore(tmp_path / "memory")
    (note,) = store.notes(APP)
    assert note["id"] == "my-setup" and note["name"] == "My setup" and note["updatedAt"]
    assert store.read(APP, "my-setup")["text"] == "The printer is in the hall."


def test_what_a_model_is_shown_fits_its_room(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    store.remember(APP, "Garden", "Grows tomatoes and basil on the balcony.")
    store.remember(APP, "Work", "Is a nurse on night shifts.")
    for i in range(40):
        store.remember(APP, "Reading", f"Finished book number {i} about medieval history and liked it.")
    whole = store.block(APP, 100_000)
    assert whole.startswith("## Garden\n- Grows tomatoes") and "## Reading" in whole and "## Work" in whole

    small = store.block(APP, 600, query="what should I plant on my balcony with the tomatoes?")
    assert len(small) <= 700
    assert small.startswith("Subjects: Garden; Reading; Work")
    assert "## Garden\n- Grows tomatoes and basil on the balcony." in small
    assert store.block(APP, 0) == ""
    # Without a question the newest notes come first; a long one is cut with a line that says so.
    cut = store.block(APP, 900)
    assert "(…the rest of this note is left out)" in cut


def test_limits_and_notes_due_for_tidying(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    for i in range(memory.MAX_NOTES):
        assert store.remember(APP, f"Subject {i}", "a fact") is not None
    assert store.remember(APP, "One too many", "a fact") is None
    with pytest.raises(UserError):
        store.save(APP, None, name="One too many", text="x")
    assert store.remember(APP, "Subject 3", "another fact") is not None  # an existing note still grows

    other = MemoryStore(tmp_path / "other")
    for i in range(60):
        other.remember(APP, "Log", f"Entry {i}: " + "words " * 20)
    (due,) = other.due_for_tidying(APP)
    assert due["id"] == "log" and len(due["text"]) > memory.TIDY_CHARS
    for i in range(60):
        other.remember(APP, "Log", f"More {i}: " + "x" * 380)
    text = other.read(APP, "log")["text"]
    assert len(text) <= memory.MAX_NOTE_CHARS and "More 59" in text and "Entry 0:" not in text
    assert memory.clean_fact("  3. " + "y" * 900) == "y" * memory.MAX_FACT_CHARS
    assert memory.note_id("Größe & Maße!") == "groe-mae" and memory.note_id("日本語") == "note"
