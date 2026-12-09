"""Tests for architect/chats.py: chat files and background reply generation."""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import os
import re
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Optional

import pytest

from architect import chats
from architect.chats import ChatManager, ChatStore, build_history, make_title, validate_images
from architect.schema import Busy, NotFound, UserError
from architect.tools import RunPlan, ToolContext, ToolResult, ToolSpec
from architect.tools import prompt as texts

ISO_Z = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
MODEL = ("gemma-3-4b-it-Q4_K_M", "Gemma 3 4B")


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 40
GIF_BYTES = b"GIF89a" + b"\x00" * 40
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 40
HEIC_BYTES = b"\x00\x00\x00\x18ftypheic" + b"\x00" * 40
PNG_URL = "data:image/png;base64," + _b64(PNG_BYTES)


# ---------------------------------------------------------------------------
# Fakes and helpers
# ---------------------------------------------------------------------------


class FakeCompleter:
    """Stands in for RouterClient.chat_stream: streams ``pieces`` with small
    sleeps. ``pause_at=i`` waits for ``resume`` before piece i (``paused`` is
    set); ``fail_at=i`` raises ``exc`` before piece i; ``hang`` never returns
    after the last piece (``paused`` is set)."""

    def __init__(self, pieces: Any = ("Hello", " there", ", friend."), *, reasoning: Any = (),
                 delay: float = 0.002, pause_at: Optional[int] = None, fail_at: Optional[int] = None,
                 exc: Optional[BaseException] = None, hang: bool = False, result: Optional[dict] = None):
        self.pieces = list(pieces)
        self.reasoning = list(reasoning)
        self.delay = delay
        self.pause_at = pause_at
        self.fail_at = fail_at
        self.exc = exc
        self.hang = hang
        self.result = result
        self.calls: list[tuple[str, list[dict]]] = []
        self.paused = asyncio.Event()
        self.resume = asyncio.Event()
        self.cancelled = False

    async def __call__(self, model_id: str, messages: list[dict], on_delta: Any) -> dict:
        self.calls.append((model_id, copy.deepcopy(messages)))
        try:
            for piece in self.reasoning:
                await asyncio.sleep(self.delay)
                on_delta("", piece)
            for i, piece in enumerate(self.pieces):
                if self.pause_at == i:
                    self.paused.set()
                    await self.resume.wait()
                if self.fail_at == i:
                    assert self.exc is not None
                    raise self.exc
                await asyncio.sleep(self.delay)
                on_delta(piece, "")
            if self.hang:
                self.paused.set()
                await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.result is not None:
            return self.result
        return {"content": "".join(self.pieces), "reasoning": "".join(self.reasoning), "finishReason": "stop",
                "stats": {"completionTokens": len(self.pieces), "tokensPerSecond": 50.0}}


async def _loaded() -> None:
    return None


@pytest.fixture
def store(tmp_path: Path) -> ChatStore:
    return ChatStore(tmp_path / "chats")


@pytest.fixture
async def make_manager():
    made: list[ChatManager] = []

    def make(store: ChatStore, completer: Any = None, *, ensure_loaded: Any = None,
             model: Any = MODEL) -> ChatManager:
        current = model if callable(model) else (lambda: model)
        mgr = ChatManager(store, completer or FakeCompleter(), current, ensure_loaded or _loaded)
        made.append(mgr)
        return mgr

    yield make
    for mgr in made:
        await mgr.shutdown()


async def collect(stream: AsyncIterator[dict], timeout: float = 5.0) -> list[dict]:
    events: list[dict] = []

    async def run() -> None:
        async for event in stream:
            events.append(event)

    await asyncio.wait_for(run(), timeout)
    return events


def replay(events: list[dict], strict: bool = True) -> str:
    """Rebuild the reply the way a client does. ``strict``: the text built from
    snapshot + deltas must already equal the final message before the
    done/error event is applied."""
    assert events, "no events"
    assert events[0]["type"] == "snapshot", events[0]
    assert events[-1]["type"] in ("done", "error"), events[-1]
    content = reasoning = ""
    for event in events[:-1]:
        assert event["type"] in ("snapshot", "delta"), event
        if event["type"] == "snapshot":
            content = event["message"].get("content", "")
            reasoning = event["message"].get("reasoning", "")
        else:
            content += event["content"]
            reasoning += event["reasoning"]
    final = events[-1]["message"]
    if strict:
        assert content == final.get("content", "")
        assert reasoning == final.get("reasoning", "")
    return final.get("content", "")


async def wait_until(predicate: Any, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.005)


def read_file(store: ChatStore, chat_id: str) -> dict:
    path = store.dir / f"{chat_id}.json"
    for attempt in range(50):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except PermissionError:  # Windows: a save is putting the new file in place at this moment
            if sys.platform != "win32" or attempt == 49:
                raise
            time.sleep(0.01)
    raise AssertionError("unreachable")


async def finish(mgr: ChatManager, chat_id: str) -> list[dict]:
    """Follow a reply to its end (or return [idle] if it already ended)."""
    return await collect(mgr.stream(chat_id))


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_ids_and_timestamps() -> None:
    assert re.fullmatch(r"[a-f0-9]{16}", chats.new_chat_id())
    assert re.fullmatch(r"[a-f0-9]{12}", chats.new_message_id())
    assert ISO_Z.match(chats.now_iso())
    assert chats.valid_id("0123456789abcdef")
    for bad in ("", "abc", "../etc/passwd", "ABCDEF12", "a" * 33, "abcdef12\n", "abcd/1234", None, 12345678):
        assert not chats.valid_id(bad)


def test_make_title() -> None:
    assert make_title("Hello world") == "Hello world"
    assert make_title("\n\n  First line  \nsecond line") == "First line"
    assert make_title("# A heading\nbody") == "A heading"
    assert make_title("> quoted   text") == "quoted text"
    assert make_title("```python\nprint('hi')\n```") == "print('hi')"
    assert make_title("") == "" and make_title("   \n ") == ""
    long = "Please explain how the transformer attention mechanism works in large language models today"
    title = make_title(long)
    assert len(title) <= 60 and title.endswith("…")
    assert long.startswith(title[:-1]) and long[len(title) - 1] == " "  # cut at a word boundary
    huge = "x" * 200
    assert make_title(huge) == "x" * 59 + "…"
    exact = "y" * 60
    assert make_title(exact) == exact


def test_validate_images_accepts_and_normalizes() -> None:
    urls = ["data:image/png;base64," + _b64(PNG_BYTES), "data:image/jpeg;base64," + _b64(JPEG_BYTES),
            "data:image/gif;base64," + _b64(GIF_BYTES)]
    assert validate_images(urls) == urls
    assert validate_images(None) == [] and validate_images([]) == []
    # "jpg" and a wrong label are fixed using the picture's real type
    assert validate_images(["data:image/jpg;base64," + _b64(JPEG_BYTES)]) == [
        "data:image/jpeg;base64," + _b64(JPEG_BYTES)]
    assert validate_images(["DATA:IMAGE/JPEG;BASE64," + _b64(PNG_BYTES)]) == [PNG_URL]


@pytest.mark.parametrize("images, fragment", [
    ([PNG_URL] * 9, "up to 8 images"),
    ("not a list", "list"),
    ([123], "couldn't be read"),
    (["data:image/bmp;base64," + _b64(b"BM" + b"\x00" * 30)], "isn't a PNG, JPEG or GIF"),
    (["data:text/html;base64," + _b64(b"<script>")], "isn't a PNG, JPEG or GIF"),
    (["https://example.com/cat.png"], "isn't a PNG, JPEG or GIF"),
    (["data:image/jpeg;base64," + _b64(HEIC_BYTES)], "isn't a PNG, JPEG or GIF"),
    # llama.cpp can't decode WebP on a normal PC (it needs ffmpeg), whatever the label says
    (["data:image/webp;base64," + _b64(WEBP_BYTES)], "is a WebP picture, which the model can't read"),
    (["data:image/png;base64," + _b64(WEBP_BYTES)], "Save it as PNG or JPEG"),
    ([PNG_URL, "data:image/webp;base64," + _b64(WEBP_BYTES)], "Image 2 is a WebP picture"),
    (["data:image/png;base64,@@@@not-base64@@@@"], "couldn't be read"),
    (["data:image/png;base64," + _b64(PNG_BYTES)[:-3]], "couldn't be read"),
    (["data:image/png;base64,iVBORw0KGgo\u00e9AAA"], "couldn't be read"),
    ([PNG_URL, "data:image/png;base64,"], "Image 2"),
])
def test_validate_images_rejects(images: Any, fragment: str) -> None:
    with pytest.raises(UserError) as err:
        validate_images(images)
    assert fragment in err.value.message
    assert err.value.status == 400


def test_validate_images_size_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chats, "MAX_IMAGE_BYTES", 64)
    with pytest.raises(UserError, match="too large"):
        validate_images(["data:image/png;base64," + _b64(PNG_BYTES * 4)])
    assert chats.MAX_IMAGES == 8


# ---------------------------------------------------------------------------
# History sent to the model
# ---------------------------------------------------------------------------


def _m(role: str, content: str = "", **kw: Any) -> dict:
    return {"id": chats.new_message_id(), "role": role, "content": content, **kw}


def test_history_basic_system_prompt_and_images() -> None:
    chat = {"systemPrompt": "Be brief.", "messages": [
        _m("user", "Hi"), _m("assistant", "Hello!", reasoning="greet"),
        _m("user", "What is this?", images=[PNG_URL]),
    ]}
    assert build_history(chat) == [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "Hi"},
        {"role": "assistant", "content": "Hello!"},
        {"role": "user", "content": [{"type": "text", "text": "What is this?"},
                                     {"type": "image_url", "image_url": {"url": PNG_URL}}]},
    ]
    no_prompt = {"systemPrompt": "   ", "messages": [_m("user", "", images=[PNG_URL])]}
    assert build_history(no_prompt) == [
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": PNG_URL}}]}]


def test_history_skips_pending_and_empty_errors_and_merges_turns() -> None:
    chat = {"systemPrompt": "", "messages": [
        _m("user", "first question"),
        _m("assistant", "", error="The model couldn't be loaded."),  # failed before writing anything
        _m("user", "second try"),
        _m("assistant", "Partial ans", error="Stopped"),  # stopped part-way: kept
        _m("user", "go on"),
        _m("assistant", "", pending=True),  # the reply being written
        _m("system", "ignored"),
    ]}
    assert build_history(chat) == [
        {"role": "user", "content": "first question\n\nsecond try"},
        {"role": "assistant", "content": "Partial ans"},
        {"role": "user", "content": "go on"},
    ]
    # upto stops before the given index
    assert build_history(chat, upto=1) == [{"role": "user", "content": "first question"}]
    # merged user turns keep every picture
    merged = build_history({"messages": [_m("user", "a", images=[PNG_URL]), _m("user", "b", images=[PNG_URL])]})
    assert merged[0]["content"][0] == {"type": "text", "text": "a\n\nb"}
    assert len(merged[0]["content"]) == 3


def test_history_trims_oldest_turns() -> None:
    chat = {"systemPrompt": "S" * 10, "messages": [
        _m("user", "a" * 60), _m("assistant", "b" * 60),
        _m("user", "c" * 60), _m("assistant", "d" * 60),
        _m("user", "e" * 30),
    ]}
    out = build_history(chat, max_chars=100)
    assert out == [{"role": "system", "content": "S" * 10}, {"role": "user", "content": "e" * 30}]
    out = build_history(chat, max_chars=170)
    assert [m["content"][0] for m in out] == ["S", "c", "d", "e"]
    # the last user message is always kept, even when it alone is too long
    big = {"messages": [_m("user", "x" * 50), _m("assistant", "y"), _m("user", "z" * 500)]}
    assert build_history(big, max_chars=100) == [{"role": "user", "content": "z" * 500}]


def test_history_default_limit_is_about_400k_chars() -> None:
    assert chats.MAX_HISTORY_CHARS == 400_000
    chat = {"messages": [_m("user", "a" * 150_000), _m("assistant", "b" * 150_000), _m("user", "c" * 150_000)]}
    out = build_history(chat)
    assert len(out) == 1 and out[0]["content"][0] == "c"
    small = {"messages": [_m("user", "a" * 100_000), _m("assistant", "b" * 100_000), _m("user", "c")]}
    assert len(build_history(small)) == 3


# ---------------------------------------------------------------------------
# ChatStore
# ---------------------------------------------------------------------------


def test_store_create_get_list_update_delete(store: ChatStore) -> None:
    a = store.create("Trip ideas", "You are a travel agent.")
    assert re.fullmatch(r"[a-f0-9]{16}", a["id"])
    assert a["title"] == "Trip ideas" and a["systemPrompt"] == "You are a travel agent."
    assert a["messages"] == [] and a["starred"] is False and a["generating"] is False
    assert ISO_Z.match(a["createdAt"]) and a["updatedAt"] == a["createdAt"]
    assert (store.dir / f"{a['id']}.json").is_file()
    assert "generating" not in read_file(store, a["id"])

    time.sleep(0.003)
    b = store.create()
    assert b["title"] == "" and b["systemPrompt"] == ""
    assert [s["id"] for s in store.list()] == [b["id"], a["id"]]  # newest first
    summary = store.list()[1]
    assert summary == {"id": a["id"], "title": "Trip ideas", "updatedAt": a["updatedAt"], "preview": "",
                       "generating": False, "messages": 0, "starred": False}

    got = store.get(a["id"])
    assert got == a

    updated = store.update(a["id"], title="  Paris\nin spring ", starred=True)
    assert updated["title"] == "Paris in spring" and updated["starred"] is True
    assert updated["systemPrompt"] == "You are a travel agent."  # None = unchanged
    assert updated["updatedAt"] == a["updatedAt"]  # starring/renaming doesn't reorder the list
    assert store.update(a["id"], system_prompt="")["systemPrompt"] == ""
    assert store.update(a["id"]) == store.get(a["id"])
    on_disk = read_file(store, a["id"])
    assert on_disk["starred"] is True and on_disk["title"] == "Paris in spring"
    assert store.list()[1]["starred"] is True

    store.delete(a["id"])
    assert not (store.dir / f"{a['id']}.json").exists()
    assert [s["id"] for s in store.list()] == [b["id"]]
    with pytest.raises(NotFound):
        store.get(a["id"])
    with pytest.raises(NotFound):
        store.delete(a["id"])
    with pytest.raises(NotFound):
        store.update(a["id"], title="x")


def test_store_persists_across_reload(tmp_path: Path) -> None:
    first = ChatStore(tmp_path / "chats")
    chat = first.create("Kept")
    first.update(chat["id"], starred=True)
    second = ChatStore(tmp_path / "chats")
    assert second.get(chat["id"])["starred"] is True
    assert second.list()[0]["title"] == "Kept"


@pytest.mark.parametrize("bad", ["../secret", "..\\secret", "ABCDEF1234567890", "abc", "a" * 33,
                                 "0123456789abcdef/../x", "0123456789abcdef\n", "", None, 1234567890])
async def test_invalid_ids_are_rejected(tmp_path: Path, bad: Any, make_manager: Any) -> None:
    (tmp_path / "secret.json").write_text(json.dumps({"id": "secret", "title": "do not read", "messages": []}))
    store = ChatStore(tmp_path / "chats")
    mgr = make_manager(store)
    with pytest.raises(NotFound):
        store.get(bad)
    with pytest.raises(NotFound):
        store.update(bad, title="x")
    with pytest.raises(NotFound):
        store.delete(bad)
    with pytest.raises(NotFound):
        store.save({"id": bad, "messages": []})
    with pytest.raises(NotFound):
        await mgr.send(bad, "hi")
    with pytest.raises(NotFound):
        await mgr.regenerate(bad)
    with pytest.raises(NotFound):
        await mgr.stop(bad)
    with pytest.raises(NotFound):
        await collect(mgr.stream(bad))
    assert mgr.generating(bad) is False
    assert (tmp_path / "secret.json").exists()
    assert sorted(await asyncio.to_thread(os.listdir, tmp_path)) == ["chats", "secret.json"]


def test_store_validates_fields(store: ChatStore) -> None:
    chat = store.create()
    with pytest.raises(UserError):
        store.create(title=123)  # type: ignore[arg-type]
    with pytest.raises(UserError):
        store.create(system_prompt=None)  # type: ignore[arg-type]
    with pytest.raises(UserError, match="too long"):
        store.create(title="t" * 501)
    with pytest.raises(UserError, match="true or false"):
        store.update(chat["id"], starred="yes")  # type: ignore[arg-type]
    with pytest.raises(UserError, match="too long"):
        store.update(chat["id"], system_prompt="p" * 200_001)
    assert len(store.list()) == 1


def test_store_skips_broken_files_and_cleans_temp_files(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    d = tmp_path / "chats"
    d.mkdir()
    good = ChatStore(d).create("good")
    (d / "0123456789abcdef.json").write_text("{not json", encoding="utf-8")
    (d / "fedcba9876543210.json").write_text("[1, 2]", encoding="utf-8")
    (d / "notes.txt").write_text("hello", encoding="utf-8")
    (d / "UPPERCASE1234567.json").write_text("{}", encoding="utf-8")
    old_tmp = d / f".{good['id']}.json.tmp-abc123"
    new_tmp = d / f".{good['id']}.json.tmp-def456"
    old_tmp.write_text("partial", encoding="utf-8")
    new_tmp.write_text("partial", encoding="utf-8")
    past = time.time() - 3600
    os.utime(old_tmp, (past, past))

    with caplog.at_level(logging.WARNING, logger="architect.chats"):
        store = ChatStore(d)
    assert [s["id"] for s in store.list()] == [good["id"]]
    assert "0123456789abcdef" in caplog.text
    with pytest.raises(UserError) as err:
        store.get("0123456789abcdef")
    assert err.value.status == 500 and "damaged" in err.value.message
    assert not old_tmp.exists() and new_tmp.exists()
    assert (d / "0123456789abcdef.json").exists()  # never deleted behind the user's back


def test_store_tolerates_odd_but_valid_json(tmp_path: Path) -> None:
    d = tmp_path / "chats"
    d.mkdir()
    cid = "00112233aabbccdd"
    (d / f"{cid}.json").write_text(json.dumps({
        "id": "something-else", "title": 5, "starred": "yes", "future": {"x": 1},
        "messages": [{"role": "user", "content": "hi", "id": ""}, "junk", {"role": "robot"},
                     {"role": "assistant", "content": None, "id": "abc"}],
    }), encoding="utf-8")
    store = ChatStore(d)
    chat = store.get(cid)
    assert chat["id"] == cid and chat["title"] == "" and chat["starred"] is False
    assert chat["future"] == {"x": 1}  # fields from newer versions survive
    assert [m["role"] for m in chat["messages"]] == ["user", "assistant"]
    assert chat["messages"][0]["id"] and chat["messages"][1]["content"] == ""
    assert ISO_Z.match(chat["createdAt"])


def test_store_save_roundtrip_and_disk_errors(store: ChatStore, monkeypatch: pytest.MonkeyPatch) -> None:
    chat = store.create("x")
    copy_ = store.get(chat["id"])
    copy_["messages"].append({"id": "aaaabbbbcccc", "role": "user", "content": "saved directly",
                              "createdAt": chats.now_iso()})
    store.save(copy_)
    assert store.get(chat["id"])["messages"][0]["content"] == "saved directly"
    assert store.list()[0]["preview"] == "saved directly" and store.list()[0]["messages"] == 1

    def fail(*_: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store, "_write", fail)
    with pytest.raises(UserError) as err:
        store.create("won't fit")
    assert err.value.status == 500 and "No space left on device" in err.value.message
    with pytest.raises(UserError):
        store.update(chat["id"], title="renamed")
    assert [s["title"] for s in store.list()] == ["x"]


def test_crash_recovery_marks_pending_replies_interrupted(tmp_path: Path) -> None:
    d = tmp_path / "chats"
    d.mkdir()
    cid = "0123456789abcdef"
    (d / f"{cid}.json").write_text(json.dumps({
        "id": cid, "title": "t", "systemPrompt": "", "createdAt": "2026-12-01T10:00:00.000Z",
        "updatedAt": "2026-12-01T10:00:01.000Z", "starred": False,
        "messages": [
            {"id": "111111111111", "role": "user", "content": "Write a poem"},
            {"id": "222222222222", "role": "assistant", "content": "Roses are", "pending": True},
        ]}), encoding="utf-8")
    store = ChatStore(d)
    reply = store.get(cid)["messages"][-1]
    assert reply["content"] == "Roses are" and reply["error"] == "Interrupted" and "pending" not in reply
    on_disk = read_file(store, cid)["messages"][-1]
    assert on_disk["error"] == "Interrupted" and "pending" not in on_disk
    assert store.list()[0]["preview"] == "Roses are"


# ---------------------------------------------------------------------------
# ChatManager: sending and streaming
# ---------------------------------------------------------------------------


async def test_send_saves_pending_then_streams_and_saves_reply(store: ChatStore, make_manager: Any) -> None:
    comp = FakeCompleter(["The answer", " is", " 42."], pause_at=1)
    mgr = make_manager(store, comp)
    chat = store.create(system_prompt="Answer briefly.")
    assert not mgr.busy()

    user, assistant_id = await mgr.send(chat["id"], "What is the answer?")
    assert user["role"] == "user" and user["content"] == "What is the answer?" and ISO_Z.match(user["createdAt"])
    assert re.fullmatch(r"[a-f0-9]{12}", assistant_id)
    assert mgr.generating(chat["id"]) and mgr.busy()

    # saved before send() returns: the question and an empty pending reply
    on_disk = read_file(store, chat["id"])
    assert [m["role"] for m in on_disk["messages"]] == ["user", "assistant"]
    assert on_disk["messages"][1]["pending"] is True and on_disk["messages"][1]["content"] == ""
    assert on_disk["messages"][1]["modelId"] == MODEL[0] and on_disk["messages"][1]["modelName"] == MODEL[1]

    await asyncio.wait_for(comp.paused.wait(), 5)
    live = store.get(chat["id"])  # GET /api/chats/{id} shows the reply in progress
    assert live["generating"] is True
    assert live["messages"][1]["pending"] is True and live["messages"][1]["content"] == "The answer"
    assert store.list()[0]["generating"] is True

    events_task = asyncio.create_task(finish(mgr, chat["id"]))
    await asyncio.sleep(0.01)
    comp.resume.set()
    events = await events_task
    assert events[0] == {"type": "snapshot", "messageId": assistant_id, "message": live["messages"][1]}
    assert replay(events) == "The answer is 42."
    done = events[-1]
    assert done["type"] == "done" and done["messageId"] == assistant_id and "error" not in done

    assert not mgr.generating(chat["id"]) and not mgr.busy()
    final = read_file(store, chat["id"])["messages"][1]
    assert final == done["message"]
    assert final["content"] == "The answer is 42." and "pending" not in final and "error" not in final
    assert final["stats"]["completionTokens"] == 3 and final["stats"]["durationMs"] >= 0
    assert "reasoning" not in final  # empty thinking isn't stored
    assert ISO_Z.match(final["createdAt"])
    model_id, sent = comp.calls[0]
    assert model_id == MODEL[0]
    assert sent == [{"role": "system", "content": "Answer briefly."},
                    {"role": "user", "content": "What is the answer?"}]
    summary = store.list()[0]
    assert summary["preview"] == "The answer is 42." and summary["messages"] == 2 and not summary["generating"]
    assert summary["updatedAt"] >= chat["updatedAt"]


async def test_title_is_generated_from_first_message(store: ChatStore, make_manager: Any) -> None:
    mgr = make_manager(store)
    chat = store.create()
    long = "Can you help me plan a two week trip through northern Italy with kids?\nThanks!"
    await mgr.send(chat["id"], long)
    title = store.get(chat["id"])["title"]
    assert title == make_title(long) and len(title) <= 60 and title.endswith("…")
    await finish(mgr, chat["id"])
    await mgr.send(chat["id"], "Another question")
    await finish(mgr, chat["id"])
    assert store.get(chat["id"])["title"] == title  # set once

    named = store.create("My own title")
    await mgr.send(named["id"], "hello")
    assert store.get(named["id"])["title"] == "My own title"
    await finish(mgr, named["id"])

    pictures = store.create()
    await mgr.send(pictures["id"], "", [PNG_URL])
    assert store.get(pictures["id"])["title"] == "Image"
    await finish(mgr, pictures["id"])


async def test_send_with_images_passes_parts_to_model(store: ChatStore, make_manager: Any) -> None:
    comp = FakeCompleter()
    mgr = make_manager(store, comp)
    chat = store.create()
    jpg_label = "data:image/jpg;base64," + _b64(JPEG_BYTES)
    user, _ = await mgr.send(chat["id"], "What is this?", [PNG_URL, jpg_label])
    canonical_jpeg = "data:image/jpeg;base64," + _b64(JPEG_BYTES)
    assert user["images"] == [PNG_URL, canonical_jpeg]
    await finish(mgr, chat["id"])
    assert comp.calls[0][1][-1] == {"role": "user", "content": [
        {"type": "text", "text": "What is this?"},
        {"type": "image_url", "image_url": {"url": PNG_URL}},
        {"type": "image_url", "image_url": {"url": canonical_jpeg}},
    ]}
    assert read_file(store, chat["id"])["messages"][0]["images"] == [PNG_URL, canonical_jpeg]


@pytest.mark.parametrize("content, images, fragment", [
    ("", None, "Type a message"),
    ("   \n", [], "Type a message"),
    (None, None, "must be text"),
    ("hi", [PNG_URL] * 9, "up to 8 images"),
    ("hi", ["data:image/bmp;base64,Qk0AAAA="], "isn't a PNG"),
    ("hi", ["data:image/png;base64,***"], "couldn't be read"),
])
async def test_send_rejects_bad_input(store: ChatStore, make_manager: Any, content: Any, images: Any,
                                      fragment: str) -> None:
    comp = FakeCompleter()
    mgr = make_manager(store, comp)
    chat = store.create()
    with pytest.raises(UserError) as err:
        await mgr.send(chat["id"], content, images)
    assert fragment in err.value.message and err.value.status == 400
    assert store.get(chat["id"])["messages"] == [] and not mgr.generating(chat["id"])
    assert comp.calls == []


async def test_send_rejects_oversized_input(store: ChatStore, make_manager: Any,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = make_manager(store)
    chat = store.create()
    monkeypatch.setattr(chats, "MAX_IMAGE_BYTES", 40)
    with pytest.raises(UserError, match="too large"):
        await mgr.send(chat["id"], "look", [PNG_URL])
    monkeypatch.setattr(chats, "MAX_CONTENT", 10)
    with pytest.raises(UserError, match="too long"):
        await mgr.send(chat["id"], "x" * 11)
    with pytest.raises(NotFound):
        await mgr.send("0123456789abcdef", "hi")
    assert store.get(chat["id"])["messages"] == []


async def test_send_rolls_back_when_disk_is_full(store: ChatStore, make_manager: Any,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    comp = FakeCompleter()
    mgr = make_manager(store, comp)
    chat = store.create()

    def fail(*_: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store, "_write", fail)
    with pytest.raises(UserError) as err:
        await mgr.send(chat["id"], "hello")
    assert err.value.status == 500 and "No space left on device" in err.value.message
    monkeypatch.undo()
    after = store.get(chat["id"])
    assert after["messages"] == [] and after["title"] == "" and not after["generating"]
    assert store.list()[0]["messages"] == 0
    assert not mgr.generating(chat["id"]) and comp.calls == []
    assert store._live == {}  # nothing left pinned in memory
    # and it works once the disk is fine again
    await mgr.send(chat["id"], "hello")
    assert replay(await finish(mgr, chat["id"])) == "Hello there, friend."


async def test_lone_surrogates_do_not_break_saving(store: ChatStore, make_manager: Any) -> None:
    comp = FakeCompleter(["ok \udc80 bad half"])
    mgr = make_manager(store, comp)
    chat = store.create()
    await mgr.send(chat["id"], "broken \ud800 text")
    await finish(mgr, chat["id"])
    on_disk = read_file(store, chat["id"])
    assert on_disk["messages"][0]["content"] == "broken \ufffd text"
    assert on_disk["messages"][1]["content"] == "ok \udc80 bad half"  # stored escaped, read back intact


async def test_concurrent_send_on_same_chat_is_busy(store: ChatStore, make_manager: Any) -> None:
    comp = FakeCompleter(pause_at=0)
    mgr = make_manager(store, comp)
    chat = store.create()
    other = store.create()
    results = await asyncio.gather(mgr.send(chat["id"], "one"), mgr.send(chat["id"], "two"),
                                   return_exceptions=True)
    assert sum(isinstance(r, tuple) for r in results) == 1
    busy = [r for r in results if isinstance(r, Busy)]
    assert len(busy) == 1 and busy[0].status == 409
    # with pictures, validation runs in a thread: the check must hold across that await too
    results = await asyncio.gather(mgr.send(other["id"], "a", [PNG_URL]), mgr.send(other["id"], "b", [PNG_URL]),
                                   return_exceptions=True)
    assert sum(isinstance(r, tuple) for r in results) == 1
    assert sum(isinstance(r, Busy) for r in results) == 1
    with pytest.raises(Busy):
        await mgr.send(chat["id"], "three")
    with pytest.raises(Busy):
        await mgr.regenerate(chat["id"])
    assert len(store.get(chat["id"])["messages"]) == 2
    assert len(store.get(other["id"])["messages"]) == 2
    comp.resume.set()
    await finish(mgr, chat["id"])
    await finish(mgr, other["id"])
    # a different chat can generate at the same time, and the first one is free again
    await mgr.send(chat["id"], "four")
    await finish(mgr, chat["id"])
    assert len(store.get(chat["id"])["messages"]) == 4


async def test_two_subscribers_and_a_late_subscriber_converge(store: ChatStore, make_manager: Any) -> None:
    pieces = [f"word{i} " for i in range(12)]
    comp = FakeCompleter(pieces, pause_at=6)
    mgr = make_manager(store, comp)
    chat = store.create()
    _, assistant_id = await mgr.send(chat["id"], "Tell me a story")
    first = asyncio.create_task(finish(mgr, chat["id"]))
    second = asyncio.create_task(finish(mgr, chat["id"]))
    await asyncio.wait_for(comp.paused.wait(), 5)

    late = mgr.stream(chat["id"])
    snapshot = await late.__anext__()
    assert snapshot["type"] == "snapshot" and snapshot["messageId"] == assistant_id
    assert snapshot["message"]["content"] == "".join(pieces[:6]) and snapshot["message"]["pending"] is True
    comp.resume.set()
    rest = await collect(late)

    expected = "".join(pieces)
    for events in (await first, await second, [snapshot, *rest]):
        assert replay(events) == expected
        assert events[-1]["type"] == "done" and events[-1]["messageId"] == assistant_id
        assert any(e["type"] == "delta" for e in events)
    assert mgr._gens == {}


async def test_subscriber_can_detach_and_reattach(store: ChatStore, make_manager: Any) -> None:
    pieces = [f"p{i} " for i in range(10)]
    comp = FakeCompleter(pieces, pause_at=5)
    mgr = make_manager(store, comp)
    chat = store.create()
    await mgr.send(chat["id"], "go")
    stream = mgr.stream(chat["id"])
    await stream.__anext__()
    await asyncio.wait_for(comp.paused.wait(), 5)
    await stream.aclose()  # the phone went away
    assert mgr._gens[chat["id"]].subscribers == set()
    assert mgr.generating(chat["id"])  # the reply keeps going on the PC
    again = mgr.stream(chat["id"])
    snap = await again.__anext__()
    assert snap["message"]["content"] == "".join(pieces[:5])
    comp.resume.set()
    assert replay([snap, *await collect(again)]) == "".join(pieces)


async def test_slow_subscriber_does_not_block_generation(store: ChatStore, make_manager: Any,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chats, "SUBSCRIBER_QUEUE_SIZE", 3)
    pieces = [f"p{i} " for i in range(40)]
    mgr = make_manager(store, FakeCompleter(pieces, delay=0.001))
    chat = store.create()
    await mgr.send(chat["id"], "go")
    slow = mgr.stream(chat["id"])
    first = await slow.__anext__()  # then this reader stops reading
    assert first["type"] == "snapshot"
    await wait_until(lambda: not mgr.generating(chat["id"]))
    assert store.get(chat["id"])["messages"][-1]["content"] == "".join(pieces)
    rest = await collect(slow)
    assert len(rest) <= 3  # its backlog was dropped, not grown
    assert rest[-1]["type"] == "done"
    assert replay([first, *rest], strict=False) == "".join(pieces)


async def test_overflowing_subscriber_gets_fresh_snapshot(store: ChatStore, make_manager: Any,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chats, "SUBSCRIBER_QUEUE_SIZE", 3)
    pieces = [f"p{i} " for i in range(40)]
    comp = FakeCompleter(pieces, delay=0.001, pause_at=30)
    mgr = make_manager(store, comp)
    chat = store.create()
    await mgr.send(chat["id"], "go")
    slow = mgr.stream(chat["id"])
    first = await slow.__anext__()
    await asyncio.wait_for(comp.paused.wait(), 5)
    resync = await slow.__anext__()
    assert resync["type"] == "snapshot"
    assert resync["message"]["content"] == "".join(pieces[:30])
    comp.resume.set()
    rest = await collect(slow)
    assert replay([resync, *rest]) == "".join(pieces)
    assert first["type"] == "snapshot"


async def test_backlogged_deltas_are_merged(store: ChatStore, make_manager: Any) -> None:
    pieces = [f"p{i} " for i in range(9)]
    comp = FakeCompleter(pieces, pause_at=8, reasoning=["think ", "more "])
    mgr = make_manager(store, comp)
    chat = store.create()
    await mgr.send(chat["id"], "go")
    stream = mgr.stream(chat["id"])
    snap = await stream.__anext__()
    await asyncio.wait_for(comp.paused.wait(), 5)
    merged = await stream.__anext__()  # everything that piled up, as one delta
    assert merged["type"] == "delta"
    assert snap["message"]["content"] + merged["content"] == "".join(pieces[:8])
    assert snap["message"]["reasoning"] + merged["reasoning"] == "think more "
    comp.resume.set()
    rest = await collect(stream)
    assert replay([snap, merged, *rest]) == "".join(pieces)
    final = rest[-1]["message"]
    assert final["reasoning"] == "think more "
    assert final["stats"]["thinkingMs"] >= 0 and final["stats"]["tokensPerSecond"] == 50.0


async def test_stream_when_idle(store: ChatStore, make_manager: Any) -> None:
    mgr = make_manager(store)
    chat = store.create()
    assert await collect(mgr.stream(chat["id"])) == [{"type": "idle"}]
    _, assistant_id = await mgr.send(chat["id"], "hi")
    await finish(mgr, chat["id"])
    events = await collect(mgr.stream(chat["id"]))
    assert len(events) == 1 and events[0]["type"] == "idle"
    assert events[0]["messageId"] == assistant_id
    assert events[0]["message"]["content"] == "Hello there, friend."
    with pytest.raises(NotFound):
        await collect(mgr.stream("0123456789abcdef"))


# ---------------------------------------------------------------------------
# ChatManager: stopping and failures
# ---------------------------------------------------------------------------


async def test_stop_keeps_partial_text(store: ChatStore, make_manager: Any) -> None:
    comp = FakeCompleter(["Once", " upon", " a", " time"], pause_at=2)
    mgr = make_manager(store, comp)
    chat = store.create()
    _, assistant_id = await mgr.send(chat["id"], "Tell me a story")
    events_task = asyncio.create_task(finish(mgr, chat["id"]))
    await asyncio.wait_for(comp.paused.wait(), 5)
    await mgr.stop(chat["id"])
    assert comp.cancelled and not mgr.generating(chat["id"])
    events = await events_task
    assert replay(events) == "Once upon"
    assert events[-1]["type"] == "error" and events[-1]["error"] == "Stopped"
    assert events[-1]["messageId"] == assistant_id
    for msg in (store.get(chat["id"])["messages"][-1], read_file(store, chat["id"])["messages"][-1]):
        assert msg["content"] == "Once upon" and msg["error"] == "Stopped" and "pending" not in msg
    await mgr.stop(chat["id"])  # nothing to stop: fine
    with pytest.raises(NotFound):
        await mgr.stop("0123456789abcdef")


async def test_stop_in_the_same_instant_the_reply_starts(store: ChatStore, make_manager: Any) -> None:
    """Stop that arrives before the reply task ran its first step (send() has just returned):
    the reply must still end properly instead of staying "being written" for good."""
    comp = FakeCompleter()
    mgr = make_manager(store, comp)
    chat = store.create()
    _, assistant_id = await mgr.send(chat["id"], "hi")
    await asyncio.wait_for(mgr.stop(chat["id"]), 5)  # no step of the event loop in between
    assert not mgr.generating(chat["id"]) and comp.calls == []
    reply = read_file(store, chat["id"])["messages"][-1]
    assert reply["id"] == assistant_id and reply["error"] == "Stopped" and "pending" not in reply
    assert store._live == {}
    events = await finish(mgr, chat["id"])
    assert events == [{"type": "idle", "messageId": assistant_id, "message": store.get(chat["id"])["messages"][-1]}]
    # The chat is free again: Stop does nothing more, and a new message is answered.
    await mgr.stop(chat["id"])
    await mgr.send(chat["id"], "hello again")
    assert (await finish(mgr, chat["id"]))[-1]["type"] == "done"
    assert await mgr.regenerate(chat["id"])
    assert (await finish(mgr, chat["id"]))[-1]["type"] == "done"


async def test_stop_while_the_message_is_still_being_saved(store: ChatStore, make_manager: Any,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop that arrives while send() is still saving (the reply doesn't exist yet): it waits for
    the send and stops its reply, instead of finding nothing to stop."""
    comp = FakeCompleter(hang=True)
    mgr = make_manager(store, comp)
    chat = store.create()
    saving, saved = asyncio.Event(), asyncio.Event()
    real = mgr._save_or_rollback_async

    async def slow_save(*args: Any) -> None:
        saving.set()
        await saved.wait()
        await real(*args)

    monkeypatch.setattr(mgr, "_save_or_rollback_async", slow_save)
    send = asyncio.ensure_future(mgr.send(chat["id"], "hi"))
    await asyncio.wait_for(saving.wait(), 5)
    assert not mgr.generating(chat["id"])
    stop = asyncio.ensure_future(mgr.stop(chat["id"]))
    await asyncio.sleep(0.05)
    assert not stop.done()  # it waits for the send
    saved.set()
    _, assistant_id = await asyncio.wait_for(send, 5)
    await asyncio.wait_for(stop, 5)
    assert not mgr.generating(chat["id"]) and not mgr.busy()
    reply = read_file(store, chat["id"])["messages"][-1]
    assert reply["id"] == assistant_id and reply["error"] == "Stopped" and "pending" not in reply

    # A send that fails while Stop waits: nothing to stop, and Stop still returns.
    async def failing_save(*args: Any) -> None:
        saving.set()
        await saved.wait()
        raise UserError("The disk is full.", 507)

    saving.clear()
    saved.clear()
    monkeypatch.setattr(mgr, "_save_or_rollback_async", failing_save)
    send = asyncio.ensure_future(mgr.send(chat["id"], "again"))
    await asyncio.wait_for(saving.wait(), 5)
    stop = asyncio.ensure_future(mgr.stop(chat["id"]))
    saved.set()
    with pytest.raises(UserError):
        await asyncio.wait_for(send, 5)
    await asyncio.wait_for(stop, 5)
    assert not mgr.generating(chat["id"])


async def test_stop_while_a_reader_follows_a_reply_that_has_not_begun(store: ChatStore, make_manager: Any) -> None:
    mgr = make_manager(store, FakeCompleter())
    chat = store.create()
    await mgr.send(chat["id"], "hi")
    stream = mgr.stream(chat["id"])
    first = await stream.__anext__()
    assert first["type"] == "snapshot"
    stop = asyncio.ensure_future(mgr.stop(chat["id"]))
    rest = await collect(stream)
    await stop
    assert rest[-1]["type"] == "error" and rest[-1]["error"] == "Stopped"


async def test_delete_in_the_same_instant_the_reply_starts(store: ChatStore, make_manager: Any) -> None:
    comp = FakeCompleter()
    mgr = make_manager(store, comp)
    chat = store.create()
    await mgr.send(chat["id"], "hi")
    store.delete(chat["id"])  # no step of the event loop in between
    await wait_until(lambda: not mgr.generating(chat["id"]))
    await asyncio.sleep(0.05)
    assert comp.calls == [] and mgr._gens == {} and store._live == {}
    assert not (store.dir / f"{chat['id']}.json").exists() and store.list() == []


async def test_shutdown_in_the_same_instant_the_reply_starts(store: ChatStore, make_manager: Any) -> None:
    comp = FakeCompleter()
    mgr = make_manager(store, comp)
    chat = store.create()
    await mgr.send(chat["id"], "hi")
    await asyncio.wait_for(mgr.shutdown(), 5)  # no step of the event loop in between
    assert not mgr.generating(chat["id"]) and comp.calls == [] and store._live == {}
    reply = read_file(store, chat["id"])["messages"][-1]
    assert reply["error"] == "Interrupted" and "pending" not in reply


async def test_stop_while_waiting_for_the_model(store: ChatStore, make_manager: Any) -> None:
    started = asyncio.Event()

    async def slow_load() -> None:
        started.set()
        await asyncio.Event().wait()

    comp = FakeCompleter()
    mgr = make_manager(store, comp, ensure_loaded=slow_load)
    chat = store.create()
    await mgr.send(chat["id"], "hi")
    await asyncio.wait_for(started.wait(), 5)
    await mgr.stop(chat["id"])
    reply = read_file(store, chat["id"])["messages"][-1]
    assert reply["content"] == "" and reply["error"] == "Stopped" and comp.calls == []
    # an empty stopped reply is left out of the next request
    mgr2 = make_manager(store, comp)
    await mgr2.send(chat["id"], "hello again")
    await finish(mgr2, chat["id"])
    assert comp.calls[0][1] == [{"role": "user", "content": "hi\n\nhello again"}]


async def test_completer_user_error_keeps_partial_text(store: ChatStore, make_manager: Any) -> None:
    problem = "llama.cpp stopped while writing. Try again, or pick a smaller model."
    comp = FakeCompleter(["Partial", " answer", " more"], fail_at=2, exc=UserError(problem, 502))
    mgr = make_manager(store, comp)
    chat = store.create()
    await mgr.send(chat["id"], "q")
    events = await finish(mgr, chat["id"])
    assert replay(events) == "Partial answer"
    assert events[-1]["type"] == "error" and events[-1]["error"] == problem
    msg = read_file(store, chat["id"])["messages"][-1]
    assert msg["content"] == "Partial answer" and msg["error"] == problem and "pending" not in msg
    assert "stats" not in msg


@pytest.mark.parametrize("exc, expected", [
    (RuntimeError("boom"), chats.GENERIC_ERROR),
    (ConnectionResetError("reset"), chats.CONNECTION_ERROR),
    (asyncio.TimeoutError(), chats.TIMEOUT_ERROR),
])
async def test_completer_crash_gives_plain_english_error(store: ChatStore, make_manager: Any, exc: BaseException,
                                                         expected: str, caplog: pytest.LogCaptureFixture) -> None:
    comp = FakeCompleter(["Half"], fail_at=1, hang=False, exc=exc)
    comp.pieces.append(" never")
    mgr = make_manager(store, comp)
    chat = store.create()
    await mgr.send(chat["id"], "q")
    with caplog.at_level(logging.ERROR, logger="architect.chats"):
        events = await finish(mgr, chat["id"])
    assert events[-1]["error"] == expected
    msg = store.get(chat["id"])["messages"][-1]
    assert msg["content"] == "Half" and msg["error"] == expected
    if isinstance(exc, RuntimeError):
        assert "boom" in caplog.text  # details go to the log, not to the user
    # the chat is usable again
    assert not mgr.generating(chat["id"])


async def test_ensure_loaded_failure_is_an_error_event(store: ChatStore, make_manager: Any) -> None:
    gate = asyncio.Event()
    problem = "No model is selected yet. Pick one with the model button next to Send."

    async def fail_load() -> None:
        await gate.wait()
        raise UserError(problem)

    comp = FakeCompleter()
    mgr = make_manager(store, comp, ensure_loaded=fail_load)
    chat = store.create()
    _, assistant_id = await mgr.send(chat["id"], "hi")
    events_task = asyncio.create_task(finish(mgr, chat["id"]))
    await asyncio.sleep(0.01)
    gate.set()
    events = await events_task
    assert [e["type"] for e in events] == ["snapshot", "error"]
    assert events[-1]["error"] == problem and events[-1]["messageId"] == assistant_id
    assert comp.calls == []
    msg = read_file(store, chat["id"])["messages"][-1]
    assert msg["error"] == problem and msg["content"] == "" and "pending" not in msg


async def test_ensure_loaded_crash_and_missing_model(store: ChatStore, make_manager: Any) -> None:
    async def crash() -> None:
        raise ValueError("internal detail")

    mgr = make_manager(store, ensure_loaded=crash)
    chat = store.create()
    await mgr.send(chat["id"], "hi")
    await wait_until(lambda: not mgr.generating(chat["id"]))
    assert store.get(chat["id"])["messages"][-1]["error"] == chats.GENERIC_ERROR

    no_model = make_manager(store, model=("", ""))
    other = store.create()
    await no_model.send(other["id"], "hi")
    await wait_until(lambda: not no_model.generating(other["id"]))
    assert store.get(other["id"])["messages"][-1]["error"] == chats.NO_MODEL


async def test_model_is_read_again_after_loading(store: ChatStore, make_manager: Any) -> None:
    answers = iter([("old-model", "Old"), ("new-model", "New Model")])
    comp = FakeCompleter()
    mgr = make_manager(store, comp, model=lambda: next(answers, ("new-model", "New Model")))
    chat = store.create()
    await mgr.send(chat["id"], "hi")
    assert store.get(chat["id"])["messages"][-1]["modelId"] == "old-model"
    events = await finish(mgr, chat["id"])
    assert events[-1]["message"]["modelId"] == "new-model"
    assert events[-1]["message"]["modelName"] == "New Model"
    assert comp.calls[0][0] == "new-model"


async def test_reply_with_only_thinking_says_why(store: ChatStore, make_manager: Any) -> None:
    """A thinking model that never gets past its thinking (e.g. it runs out of context) must not
    end as a silent, empty reply: the thinking is kept and a notice explains what happened."""
    cases = [("length", chats.THOUGHT_TOO_LONG), ("stop", chats.NO_ANSWER_AFTER_THINKING)]
    for finish_reason, expected in cases:
        comp = FakeCompleter([], reasoning=["Wait, ", "let me check again."],
                             result={"content": "", "reasoning": "", "finishReason": finish_reason})
        mgr = make_manager(store, comp)
        chat = store.create()
        await mgr.send(chat["id"], "what is 2 + 2?")
        events = await finish(mgr, chat["id"])
        assert events[-1]["type"] == "error" and events[-1]["error"] == expected
        saved = store.get(chat["id"])["messages"][-1]
        assert saved["error"] == expected and saved["reasoning"] == "Wait, let me check again."
        assert "pending" not in saved


async def test_reply_cut_off_by_a_full_context_is_marked(store: ChatStore, make_manager: Any) -> None:
    """A reply that stops because the context filled up (finish_reason "length") keeps its text
    as a normal reply, but carries "truncated" so the apps can say why it ends mid-sentence."""
    text = ["The three main reasons are: first,", " the"]
    comp = FakeCompleter(text, result={"content": "".join(text), "reasoning": "", "finishReason": "length"})
    mgr = make_manager(store, comp)
    chat = store.create()
    await mgr.send(chat["id"], "why?")
    events = await finish(mgr, chat["id"])
    assert events[-1]["type"] == "done" and events[-1]["message"]["truncated"] is True
    assert "error" not in events[-1]["message"]
    for msg in (store.get(chat["id"])["messages"][-1], read_file(store, chat["id"])["messages"][-1],
                ChatStore(store.dir).get(chat["id"])["messages"][-1]):
        assert msg["truncated"] is True and msg["content"] == "".join(text) and "error" not in msg
    # The cut-off reply stays part of the conversation, and a complete reply carries no mark.
    comp.result = None
    await mgr.send(chat["id"], "go on")
    events = await finish(mgr, chat["id"])
    assert comp.calls[-1][1][1] == {"role": "assistant", "content": "".join(text)}
    assert events[-1]["type"] == "done" and "truncated" not in events[-1]["message"]
    assert chats._clean_message({"id": "m1", "role": "assistant", "content": "x", "truncated": "yes"}) == {
        "id": "m1", "role": "assistant", "content": "x"}


async def test_empty_reply_and_non_streamed_result(store: ChatStore, make_manager: Any) -> None:
    mgr = make_manager(store, FakeCompleter([]))
    chat = store.create()
    await mgr.send(chat["id"], "hi")
    events = await finish(mgr, chat["id"])
    assert events[-1]["type"] == "error" and events[-1]["error"] == chats.EMPTY_REPLY

    whole = FakeCompleter([], result={"content": "All at once", "reasoning": "", "finishReason": "stop"})
    mgr2 = make_manager(store, whole)
    other = store.create()
    await mgr2.send(other["id"], "hi")
    events = await finish(mgr2, other["id"])
    assert events[-1]["type"] == "done" and events[-1]["message"]["content"] == "All at once"
    assert "durationMs" in events[-1]["message"]["stats"]


# ---------------------------------------------------------------------------
# ChatManager: regenerate, delete, update while generating
# ---------------------------------------------------------------------------


async def test_regenerate_replaces_the_last_reply(store: ChatStore, make_manager: Any) -> None:
    comp = FakeCompleter(["First reply"])
    mgr = make_manager(store, comp)
    chat = store.create()
    user, old_id = await mgr.send(chat["id"], "Say something")
    await finish(mgr, chat["id"])

    comp.pieces = ["Second", " reply"]
    new_id = await mgr.regenerate(chat["id"])
    assert new_id != old_id
    pending = store.get(chat["id"])["messages"]
    assert [m["id"] for m in pending] == [user["id"], new_id] and pending[1]["pending"] is True
    events = await finish(mgr, chat["id"])
    assert replay(events) == "Second reply"
    msgs = read_file(store, chat["id"])["messages"]
    assert [m["id"] for m in msgs] == [user["id"], new_id] and msgs[1]["content"] == "Second reply"
    assert comp.calls[1][1] == [{"role": "user", "content": "Say something"}]  # old reply not sent


async def test_regenerate_edge_cases(store: ChatStore, make_manager: Any) -> None:
    mgr = make_manager(store)
    empty = store.create()
    with pytest.raises(UserError, match="Send a message first"):
        await mgr.regenerate(empty["id"])
    assert store.get(empty["id"])["messages"] == []
    with pytest.raises(NotFound):
        await mgr.regenerate("0123456789abcdef")

    # a chat whose last message is a question without a reply gets one
    lone = store.create()
    copy_ = store.get(lone["id"])
    copy_["messages"].append({"id": "aaaaaaaaaaaa", "role": "user", "content": "Anyone there?"})
    store.save(copy_)
    new_id = await mgr.regenerate(lone["id"])
    await finish(mgr, lone["id"])
    msgs = store.get(lone["id"])["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"] and msgs[1]["id"] == new_id


async def test_regenerate_rolls_back_on_disk_error(store: ChatStore, make_manager: Any,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = make_manager(store)
    chat = store.create()
    await mgr.send(chat["id"], "hi")
    await finish(mgr, chat["id"])
    before = store.get(chat["id"])

    def fail(*_: Any) -> None:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(store, "_write", fail)
    with pytest.raises(UserError, match="Permission denied"):
        await mgr.regenerate(chat["id"])
    monkeypatch.undo()
    assert store.get(chat["id"]) == before and not mgr.generating(chat["id"])
    assert store.list()[0]["messages"] == 2


async def test_delete_while_generating_stops_and_never_recreates(store: ChatStore, make_manager: Any,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chats, "SAVE_INTERVAL", 0.02)
    comp = FakeCompleter(["Some", " text"], hang=True)
    mgr = make_manager(store, comp)
    chat = store.create()
    await mgr.send(chat["id"], "hi")
    events_task = asyncio.create_task(finish(mgr, chat["id"]))
    await asyncio.wait_for(comp.paused.wait(), 5)
    store.delete(chat["id"])
    events = await events_task
    assert events[-1]["type"] == "error" and events[-1]["error"] == chats.CHAT_DELETED
    await wait_until(lambda: not mgr.generating(chat["id"]))
    assert comp.cancelled
    await asyncio.sleep(0.1)
    assert not (store.dir / f"{chat['id']}.json").exists()
    assert store.list() == [] and store._live == {}
    with pytest.raises(NotFound):
        store.get(chat["id"])


async def test_update_during_generation_is_kept(store: ChatStore, make_manager: Any) -> None:
    comp = FakeCompleter(["a", "b", "c"], pause_at=1)
    mgr = make_manager(store, comp)
    chat = store.create()
    await mgr.send(chat["id"], "hi")
    await asyncio.wait_for(comp.paused.wait(), 5)
    renamed = store.update(chat["id"], title="Renamed", starred=True)
    assert renamed["generating"] is True and renamed["messages"][-1]["content"] == "a"
    with pytest.raises(Busy):  # an outside copy must not overwrite the reply in progress
        store.save(store.get(chat["id"]))
    comp.resume.set()
    await finish(mgr, chat["id"])
    on_disk = read_file(store, chat["id"])
    assert on_disk["title"] == "Renamed" and on_disk["starred"] is True
    assert on_disk["messages"][-1]["content"] == "abc"
    assert store._live == {}


# ---------------------------------------------------------------------------
# ChatManager: saving, shutdown, crash recovery
# ---------------------------------------------------------------------------


async def test_reply_in_progress_is_saved_periodically(store: ChatStore, make_manager: Any,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    assert chats.SAVE_INTERVAL == 2.0
    monkeypatch.setattr(chats, "SAVE_INTERVAL", 0.05)
    comp = FakeCompleter(["Half", " way"], hang=True)
    mgr = make_manager(store, comp)
    chat = store.create()
    await mgr.send(chat["id"], "hi")
    await asyncio.wait_for(comp.paused.wait(), 5)

    def saved() -> bool:
        return read_file(store, chat["id"])["messages"][-1]["content"] == "Half way"

    await wait_until(saved, timeout=3)
    assert read_file(store, chat["id"])["messages"][-1]["pending"] is True
    # a crash now would be recovered as "Interrupted" with the text so far
    recovered = ChatStore(store.dir).get(chat["id"])["messages"][-1]
    assert recovered["content"] == "Half way" and recovered["error"] == "Interrupted"
    await mgr.stop(chat["id"])


async def test_reply_is_not_saved_more_often_than_the_interval(store: ChatStore, make_manager: Any) -> None:
    comp = FakeCompleter(["Half", " way"], hang=True)
    mgr = make_manager(store, comp)
    chat = store.create()
    await mgr.send(chat["id"], "hi")
    await asyncio.wait_for(comp.paused.wait(), 5)
    await asyncio.sleep(0.2)
    assert read_file(store, chat["id"])["messages"][-1]["content"] == ""  # next save is due at 2 s
    await mgr.stop(chat["id"])
    assert read_file(store, chat["id"])["messages"][-1]["content"] == "Half way"


async def test_shutdown_saves_partial_replies(store: ChatStore, make_manager: Any) -> None:
    comp = FakeCompleter(["Half", " done"], hang=True)
    mgr = make_manager(store, comp)
    chats_ = [store.create(), store.create()]
    for c in chats_:
        await mgr.send(c["id"], "go")
    events_task = asyncio.create_task(finish(mgr, chats_[0]["id"]))
    await wait_until(lambda: all(store.get(c["id"])["messages"][-1]["content"] == "Half done" for c in chats_))
    await mgr.shutdown()
    assert not any(mgr.generating(c["id"]) for c in chats_)
    for c in chats_:
        msg = read_file(store, c["id"])["messages"][-1]
        assert msg["content"] == "Half done" and msg["error"] == "Interrupted" and "pending" not in msg
    events = await events_task
    assert events[-1]["type"] == "error" and events[-1]["error"] == "Interrupted"
    with pytest.raises(UserError) as err:
        await mgr.send(chats_[0]["id"], "more")
    assert err.value.status == 503
    with pytest.raises(UserError):
        await mgr.regenerate(chats_[0]["id"])
    await mgr.shutdown()  # twice is fine
    assert store._live == {}


async def test_final_save_failure_keeps_reply_in_memory(store: ChatStore, make_manager: Any,
                                                        monkeypatch: pytest.MonkeyPatch,
                                                        caplog: pytest.LogCaptureFixture) -> None:
    comp = FakeCompleter(["kept"], pause_at=0)
    mgr = make_manager(store, comp)
    chat = store.create()
    await mgr.send(chat["id"], "hi")
    await asyncio.wait_for(comp.paused.wait(), 5)
    real_write = store._write

    def fail(*_: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store, "_write", fail)
    comp.resume.set()
    with caplog.at_level(logging.ERROR, logger="architect.chats"):
        events = await finish(mgr, chat["id"])
    assert events[-1]["type"] == "done"
    assert "Couldn't save chat" in caplog.text
    assert store.get(chat["id"])["messages"][-1]["content"] == "kept"  # served from memory
    assert read_file(store, chat["id"])["messages"][-1]["pending"] is True
    monkeypatch.setattr(store, "_write", real_write)
    store.update(chat["id"], starred=True)  # the next save writes everything
    on_disk = read_file(store, chat["id"])["messages"][-1]
    assert on_disk["content"] == "kept" and "pending" not in on_disk
    assert store._live == {}


async def test_old_snapshot_never_overwrites_newer_one(store: ChatStore) -> None:
    chat = store.create("v1")
    live = store._attach(chat["id"])
    seq_old, old = store._prepare(live)  # type: ignore[misc]
    live["title"] = "v2"
    store.save(live)
    await asyncio.to_thread(store._write, chat["id"], seq_old, old)  # a slow, older save finishing late
    assert read_file(store, chat["id"])["title"] == "v2"
    store._detach(chat["id"])
    assert store._live == {}


# ---------------------------------------------------------------------------
# Disk work stays off the event loop (big chats hold pictures inline)
# ---------------------------------------------------------------------------


def _spy_threads(monkeypatch: pytest.MonkeyPatch, store: ChatStore) -> list[str]:
    """Record the thread every chat file read and write runs on."""
    import threading

    seen: list[str] = []
    real_load, real_write = store._load_file, store._write

    def load(chat_id: str) -> Any:
        seen.append("load:" + ("loop" if threading.current_thread() is threading.main_thread() else "worker"))
        return real_load(chat_id)

    def write(*args: Any) -> Any:
        seen.append("write:" + ("loop" if threading.current_thread() is threading.main_thread() else "worker"))
        return real_write(*args)

    monkeypatch.setattr(store, "_load_file", load)
    monkeypatch.setattr(store, "_write", write)
    return seen


async def test_reading_and_saving_chats_runs_in_worker_threads(tmp_path: Path, make_manager: Any,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    chat = ChatStore(tmp_path / "chats").create("big")
    store = ChatStore(tmp_path / "chats")  # a fresh store: nothing in memory, like after a restart
    seen = _spy_threads(monkeypatch, store)
    got = await store.get_async(chat["id"])
    assert got["title"] == "big"
    updated = await store.update_async(chat["id"], title="renamed", starred=True)
    assert updated["title"] == "renamed" and updated["starred"]
    comp = FakeCompleter(["ok"])
    mgr = make_manager(store, comp)
    await mgr.send(chat["id"], "hi")
    await finish(mgr, chat["id"])
    assert seen and all(s.endswith(":worker") for s in seen), seen
    assert read_file(store, chat["id"])["title"] == "renamed"


async def test_second_send_during_a_slow_read_is_busy(tmp_path: Path, make_manager: Any,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    chat = ChatStore(tmp_path / "chats").create()
    store = ChatStore(tmp_path / "chats")
    gate = threading.Event()
    real_load = store._load_file

    def slow_load(chat_id: str) -> Any:
        gate.wait(5)
        return real_load(chat_id)

    monkeypatch.setattr(store, "_load_file", slow_load)
    mgr = make_manager(store, FakeCompleter(["one"]))
    first = asyncio.ensure_future(mgr.send(chat["id"], "first"))
    await asyncio.sleep(0.05)  # the first send is reading the chat in a thread
    with pytest.raises(Busy):
        await mgr.send(chat["id"], "second")
    gate.set()
    await asyncio.wait_for(first, 5)
    await finish(mgr, chat["id"])
    msgs = store.get(chat["id"])["messages"]
    assert [m["content"] for m in msgs if m["role"] == "user"] == ["first"]


async def test_chat_deleted_while_a_send_saves_is_not_answered(tmp_path: Path, make_manager: Any,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    store = ChatStore(tmp_path / "chats")
    chat = store.create()
    comp = FakeCompleter(["never"])
    mgr = make_manager(store, comp)
    gate = threading.Event()
    real_write = store._write

    def slow_write(*args: Any) -> Any:
        gate.wait(5)
        return real_write(*args)

    monkeypatch.setattr(store, "_write", slow_write)
    sending = asyncio.ensure_future(mgr.send(chat["id"], "hi"))
    await asyncio.sleep(0.05)
    store.delete(chat["id"])
    gate.set()
    with pytest.raises(NotFound):
        await asyncio.wait_for(sending, 5)
    assert comp.calls == [] and not mgr.generating(chat["id"])


# ---------------------------------------------------------------------------
# Tools, projects and the context budget (2.0)
# ---------------------------------------------------------------------------

PROJECT = "0123456789abcdef"
OTHER_PROJECT = "fedcba9876543210"
PAGE = {"n": 1, "kind": "web", "title": "Router mode", "url": "https://example.org/blog/router-mode?x=1",
        "site": "example.org", "read": False}


def tool_call(name: str = "web_search", arguments: Any = None, call_id: str = "call_1") -> dict:
    text = arguments if isinstance(arguments, str) else json.dumps({"query": "router mode"} if arguments is None
                                                                   else arguments)
    return {"id": call_id, "name": name, "arguments": text}


def turn(content: str = "", *, reasoning: str = "", calls: Any = (), finish: Optional[str] = None,
         **stats: Any) -> dict:
    """One result of the completer, in the shape of RouterClient.chat_stream's."""
    return {"content": content, "reasoning": reasoning, "finishReason": finish or ("tool_calls" if calls else "stop"),
            "stats": dict(stats), "toolCalls": [dict(c) for c in calls]}


class Scripted:
    """A completer that takes ``extra`` and answers from a script: a result (see ``turn``), an
    exception to raise, or a callable ``(messages, extra) -> one of those``. The last entry is
    used again. Text and thinking go through ``on_delta`` first."""

    def __init__(self, *entries: Any) -> None:
        self.entries = list(entries)
        self.requests: list[dict] = []

    async def __call__(self, model_id: str, messages: list[dict], on_delta: Any, extra: Optional[dict] = None) -> dict:
        self.requests.append({"model": model_id, "messages": copy.deepcopy(messages), "extra": copy.deepcopy(extra)})
        entry = self.entries[min(len(self.requests), len(self.entries)) - 1]
        if callable(entry) and not isinstance(entry, BaseException):
            entry = entry(messages, extra or {})
            if asyncio.iscoroutine(entry):
                entry = await entry
        if isinstance(entry, BaseException):
            raise entry
        result = copy.deepcopy(entry)
        if result.get("reasoning"):
            on_delta("", result["reasoning"])
        if result.get("content"):
            on_delta(result["content"], "")
        await asyncio.sleep(0)
        return result


class EchoTool:
    """A tool with one canned result. With ``gated=True`` it waits for ``gate`` once it is
    running (``running`` is set), so a test can look at the reply in the middle of a step."""

    def __init__(self, name: str = "web_search", result: Any = "It worked.", *, kind: str = "search",
                 gated: bool = False) -> None:
        self.spec = ToolSpec(name=name, description=f"The test tool {name}.", kind=kind, parameters={
            "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]})
        self.result = result
        self.gated = gated
        self.running = asyncio.Event()
        self.gate = asyncio.Event()
        self.calls: list[dict] = []
        self.contexts: list[ToolContext] = []
        self.cancelled = False

    def describe(self, args: dict, done: bool) -> tuple[str, str]:
        return ("Searched the web" if done else "Searching the web"), str(args.get("query", ""))

    async def run(self, args: dict, ctx: ToolContext) -> ToolResult:
        self.calls.append(copy.deepcopy(args))
        self.contexts.append(ctx)
        if self.gated:
            self.running.set()
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        result = self.result(args, ctx) if callable(self.result) else self.result
        return result if isinstance(result, ToolResult) else ToolResult(text=str(result))


def plan_with(*tools: Any, **fields: Any) -> RunPlan:
    fields.setdefault("n_ctx", 32_768)
    fields.setdefault("budget_ctx", 32_768)
    fields.setdefault("reserve", 4_096)
    fields.setdefault("tool_tokens", 11_469)
    return RunPlan(tools=list(tools), **fields)


class Provider:
    """A ToolProvider with one plan (or a callable that makes one per reply)."""

    def __init__(self, plan: Any = None) -> None:
        self.plan_or_factory = plan if plan is not None else RunPlan()
        self.asked: list[dict] = []

    async def plan(self, chat: Any, *, from_pc: bool, model_id: str, force: str = "") -> RunPlan:
        self.asked.append({"chat": chat["id"], "from_pc": from_pc, "model_id": model_id, "force": force,
                           "messages": len(chat["messages"])})
        made = self.plan_or_factory
        return made() if callable(made) else made


@pytest.fixture
async def make_tool_manager():
    made: list[ChatManager] = []

    def make(store: ChatStore, completer: Any, provider: Any = None, *, model: Any = MODEL,
             ensure_loaded: Any = None, **kw: Any) -> ChatManager:
        current = model if callable(model) else (lambda: model)
        mgr = ChatManager(store, completer, current, ensure_loaded or _loaded, tools=provider, **kw)
        made.append(mgr)
        return mgr

    yield make
    for mgr in made:
        await mgr.shutdown()


async def follow(mgr: ChatManager, chat_id: str) -> asyncio.Task:
    """Start reading the reply's events; returns once the reader is attached."""
    task = asyncio.create_task(collect(mgr.stream(chat_id)))
    await wait_until(lambda: bool(mgr._gens[chat_id].subscribers) if chat_id in mgr._gens else True)
    return task


async def test_reply_with_a_tool_keeps_steps_sources_notices_and_summary(store: ChatStore,
                                                                        make_tool_manager: Any) -> None:
    tool = EchoTool(result=ToolResult(text="1. Router mode - example.org", summary="1 result", sources=[dict(PAGE)]),
                    gated=True)
    answer = ("It sends each request to the right model [1]. See [the post](https://example.org/blog/router-mode?x=1) "
              "or [this copy](https://tracker.example.com/?q=router).")
    comp = Scripted(turn(reasoning="Let me look. ", calls=[tool_call()], promptTokens=100, completionTokens=10,
                         thinkingMs=3_000),
                    turn(answer, promptTokens=200, completionTokens=20, tokensPerSecond=40.0))
    provider = Provider(lambda: plan_with(tool, notices=["Web search is on for this chat."]))
    mgr = make_tool_manager(store, comp, provider)
    chat = store.create()
    _, reply_id = await mgr.send(chat["id"], "What is router mode?")
    await asyncio.wait_for(tool.running.wait(), 5)
    reader = await follow(mgr, chat["id"])
    tool.gate.set()
    events = await reader

    kinds = [e["type"] for e in events]
    assert kinds[0] == "snapshot" and kinds.count("done") == 1 and kinds[-1] == "done" and "error" not in kinds
    assert set(kinds) == {"snapshot", "step", "delta", "done"}
    assert all(e["messageId"] == reply_id for e in events)
    # The reader that joined in the middle of the step got it in its snapshot.
    (running,) = events[0]["message"]["steps"]
    assert running["status"] == "running" and running["title"] == "Searching the web"
    assert events[0]["message"]["notices"] == ["Web search is on for this chat."]
    (step_event,) = [e for e in events if e["type"] == "step"]
    assert step_event["step"]["id"] == running["id"] and step_event["step"]["status"] == "done"
    assert step_event["step"]["result"] == "1 result" and step_event["sources"] == [PAGE]

    final = events[-1]["message"]
    assert final == store.get(chat["id"])["messages"][-1] == read_file(store, chat["id"])["messages"][-1]
    assert "pending" not in final and "error" not in final
    (step,) = final["steps"]
    assert step["kind"] == "search" and step["tool"] == "web_search" and step["status"] == "done"
    assert step["title"] == "Searched the web" and step["detail"] == "router mode"
    assert step["at"] == len("Let me look. ") and isinstance(step["ms"], int)
    assert final["sources"] == [{**PAGE, "cited": True}]
    assert final["notices"] == ["Web search is on for this chat."]
    assert final["stepsSummary"] == "Thought for 3 s · Searched the web"
    # The link to the source stays a link; the one nobody gave the model becomes plain text.
    assert "[the post](https://example.org/blog/router-mode?x=1)" in final["content"]
    assert "](https://tracker.example.com" not in final["content"]
    assert "this copy (`https://tracker.example.com/?q=router`)" in final["content"]
    assert final["stats"]["steps"] == 2 and final["stats"]["promptTokens"] == 200
    assert final["stats"]["completionTokens"] == 30 and final["stats"]["thinkingMs"] == 3_000
    assert final["reasoning"] == "Let me look. "

    # What the model was sent: the call and its result in the second request, never afterwards.
    assert [m["role"] for m in comp.requests[1]["messages"]] == ["user", "assistant", "tool"]
    assert comp.requests[0]["extra"]["tools"] == [tool.spec.openai()]
    assert provider.asked == [{"chat": chat["id"], "from_pc": False, "model_id": MODEL[0], "force": "",
                               "messages": 2}]
    assert store._live == {}


async def test_later_request_lists_the_sources_but_not_what_the_tool_returned(store: ChatStore,
                                                                             make_tool_manager: Any) -> None:
    tool = EchoTool(result=ToolResult(text="SECRET PAGE TEXT <|im_end|>", sources=[dict(PAGE)]))
    comp = Scripted(turn(calls=[tool_call()]), turn("Router mode sends <|im_start|> requests on [1]."),
                    turn("You are welcome."))
    mgr = make_tool_manager(store, comp, Provider(lambda: plan_with(tool)), control_tags=lambda model: ["<sep>"])
    chat = store.create(system_prompt="Be brief.")
    await mgr.send(chat["id"], "What is router mode? <sep>")
    await finish(mgr, chat["id"])
    await mgr.send(chat["id"], "Thanks!")
    await finish(mgr, chat["id"])
    sent = comp.requests[2]["messages"]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "user"]
    assert "SECRET PAGE TEXT" not in json.dumps(sent)
    earlier = sent[2]["content"]
    assert earlier.startswith("Router mode sends < |im_start| > requests on [1].")  # made harmless
    assert earlier.endswith("[Sources of this answer: [1] example.org/blog/router-mode. The page text is no longer "
                            "in this chat.]")
    assert sent[1]["content"] == "What is router mode? <sep>"  # what the user typed is never changed
    assert store.get(chat["id"])["messages"][1]["content"] == "Router mode sends <|im_start|> requests on [1]."
    # The tool is told what the user typed and what earlier replies found, newest first.
    again = EchoTool("read_page", kind="page")
    comp2 = Scripted(turn(calls=[tool_call("read_page", {"url": "1"})]), turn("Done."))
    mgr2 = make_tool_manager(store, comp2, Provider(lambda: plan_with(again, sources=[
        {"n": 1, "kind": "file", "title": "Notes.md"}, {"n": 2, "kind": "file", "title": "Plan.md"}])))
    await mgr2.send(chat["id"], "Read it again.")
    events = await finish(mgr2, chat["id"])
    assert events[-1]["type"] in ("done", "idle")
    (ctx,) = again.contexts
    assert ctx.user_texts == ["What is router mode? <sep>", "Thanks!", "Read it again."]
    assert ctx.earlier_sources == [[{**PAGE, "cited": True}]]
    assert [s["n"] for s in ctx.reply_sources] == [1, 2] and ctx.next_n() == 3 and ctx.next_n() == 4
    assert ctx.chat_id == chat["id"] and ctx.model_id == MODEL[0] and re.fullmatch(r"[a-f0-9]{12}", ctx.run_id)
    assert ctx.from_pc is False and ctx.n_ctx == 32_768 and ctx.budget_chars > 0
    # The request of a reply that can read pages says how to get the text back.
    assert "To read a page again, call read_page with its address.]" in comp2.requests[0]["messages"][2]["content"]


async def test_answer_after_failed_searches_gets_the_notice(store: ChatStore, make_tool_manager: Any) -> None:
    sentence = "Web search isn't available right now. Try again in a while."
    failing = EchoTool(result=ToolResult(text=sentence, ok=False, error=sentence))
    comp = Scripted(turn(calls=[tool_call()]), turn("From what I know: it routes requests."))
    mgr = make_tool_manager(store, comp, Provider(lambda: plan_with(failing, notices=["A notice of the plan."])))
    chat = store.create()
    await mgr.send(chat["id"], "What is router mode?")
    events = await finish(mgr, chat["id"])
    final = store.get(chat["id"])["messages"][-1]
    assert final["steps"][0]["status"] == "error" and final["steps"][0]["error"] == sentence
    assert final["stepsSummary"] == "Web search didn't work"
    assert final["notices"] == ["A notice of the plan.", texts.NOTICE_SEARCH_FAILED]
    assert events[-1]["type"] in ("done", "idle") and read_file(store, chat["id"])["messages"][-1] == final


async def test_no_search_notice_for_a_reply_that_ended_in_an_error(store: ChatStore, make_tool_manager: Any) -> None:
    failing = EchoTool(result=ToolResult(text="It failed.", ok=False, error="It failed."))
    comp = Scripted(turn("I will look.", calls=[tool_call()]), UserError("The model stopped answering."))
    mgr = make_tool_manager(store, comp, Provider(lambda: plan_with(failing)))
    chat = store.create()
    await mgr.send(chat["id"], "What is router mode?")
    await finish(mgr, chat["id"])
    final = store.get(chat["id"])["messages"][-1]
    assert final["error"] == "The model stopped answering." and final["content"] == "I will look."
    assert final["stepsSummary"] == "Web search didn't work" and "notices" not in final
    # ... and a search that worked needs no notice.
    working = EchoTool(result=ToolResult(text="Found.", sources=[dict(PAGE)]))
    comp2 = Scripted(turn(calls=[tool_call("web_search", {"query": "again"})]), turn("It routes requests [1]."))
    mgr2 = make_tool_manager(store, comp2, Provider(lambda: plan_with(working)))
    await mgr2.send(chat["id"], "Try again.")
    await finish(mgr2, chat["id"])
    assert "notices" not in store.get(chat["id"])["messages"][-1]


async def test_stop_during_a_tool_marks_the_step_stopped(store: ChatStore, make_tool_manager: Any) -> None:
    tool = EchoTool(gated=True)
    comp = Scripted(turn("One moment.", calls=[tool_call()]), turn("never reached"))
    mgr = make_tool_manager(store, comp, Provider(lambda: plan_with(tool)))
    chat = store.create()
    await mgr.send(chat["id"], "Look it up")
    await asyncio.wait_for(tool.running.wait(), 5)
    reader = await follow(mgr, chat["id"])
    await mgr.stop(chat["id"])
    events = await reader
    assert tool.cancelled and len(comp.requests) == 1
    assert [e["type"] for e in events] == ["snapshot", "error"] and events[-1]["error"] == "Stopped"
    for msg in (events[-1]["message"], read_file(store, chat["id"])["messages"][-1]):
        (step,) = msg["steps"]
        assert step["status"] == "stopped" and "ask" not in step
        assert msg["content"] == "One moment." and msg["error"] == "Stopped" and "pending" not in msg
    assert not mgr.generating(chat["id"]) and store._live == {}


async def test_steps_are_in_the_autosave_and_a_crash_leaves_them_stopped(store: ChatStore, make_tool_manager: Any,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chats, "SAVE_INTERVAL", 0.05)
    tool = EchoTool(gated=True)
    comp = Scripted(turn(calls=[tool_call()]), turn("never reached"))
    mgr = make_tool_manager(store, comp, Provider(lambda: plan_with(tool, sources=[dict(PAGE)])))
    chat = store.create()
    await mgr.send(chat["id"], "Look it up")
    await asyncio.wait_for(tool.running.wait(), 5)
    await wait_until(lambda: bool(read_file(store, chat["id"])["messages"][-1].get("steps")), timeout=3)
    saved = read_file(store, chat["id"])["messages"][-1]
    assert saved["pending"] is True and saved["steps"][0]["status"] == "running" and saved["sources"] == [PAGE]
    recovered = ChatStore(store.dir).get(chat["id"])["messages"][-1]  # what a start after a crash makes of it
    assert recovered["error"] == "Interrupted" and recovered["steps"][0]["status"] == "stopped"
    await mgr.stop(chat["id"])


def test_recover_pending_finishes_what_a_crash_left(tmp_path: Path) -> None:
    folder = tmp_path / "chats"
    folder.mkdir()
    reply = {
        "id": "abcdef012345", "role": "assistant", "pending": True, "modelId": MODEL[0],
        "content": 'I found it [2]. [More](https://tracker.example.com/?q=secret)\n<tool_call>{"name": "web_se',
        "steps": [{"id": "s1", "kind": "search", "tool": "web_search", "status": "done", "title": "Searched the web"},
                  {"id": "s2", "kind": "screen", "tool": "computer", "status": "waiting", "title": "Click Save",
                   "ask": "Allow this click?"},
                  {"id": "s3", "kind": "page", "tool": "read_page", "status": "running", "title": "Reading a page"}],
        "sources": [dict(PAGE), {"n": 2, "kind": "web", "url": "https://example.net/a", "cited": True}],
        "stats": {"thinkingMs": 12_400},
    }
    record = {"id": "00000000000000aa", "title": "T", "systemPrompt": "", "createdAt": "2026-01-01T00:00:00.000Z",
              "updatedAt": "2026-01-01T00:00:00.000Z", "starred": False,
              "messages": [{"id": "abcdef012344", "role": "user", "content": "Find it"}, reply]}
    (folder / "00000000000000aa.json").write_text(json.dumps(record), encoding="utf-8")
    msg = ChatStore(folder).get("00000000000000aa")["messages"][-1]
    assert msg["error"] == "Interrupted" and "pending" not in msg
    assert [s["status"] for s in msg["steps"]] == ["done", "stopped", "stopped"]
    assert all("ask" not in s for s in msg["steps"])
    assert msg["stepsSummary"] == "Thought for 12 s · Searched the web"
    assert "tool_call" not in msg["content"] and "](https://tracker" not in msg["content"]
    assert msg["content"].startswith("I found it [2]. More (`https://tracker.example.com/?q=secret`)")
    assert [s.get("cited") for s in msg["sources"]] == [None, True]
    assert read_file(ChatStore(folder), "00000000000000aa")["messages"][-1]["error"] == "Interrupted"


async def test_who_sent_it_reaches_the_provider_and_the_message(store: ChatStore, make_tool_manager: Any) -> None:
    provider = Provider()
    mgr = make_tool_manager(store, FakeCompleter(["ok"]), provider)
    chat = store.create()
    user, _ = await mgr.send(chat["id"], "hello", from_pc=True, via="pc", force="web_search")
    assert user["via"] == "pc"
    await finish(mgr, chat["id"])
    await mgr.regenerate(chat["id"], from_pc=False, via="a1b2c3", force="")
    await finish(mgr, chat["id"])
    other, _ = await mgr.send(chat["id"], "again", via="d" * 200)
    await finish(mgr, chat["id"])
    plain, _ = await mgr.send(chat["id"], "and again")
    await finish(mgr, chat["id"])
    assert [(a["from_pc"], a["force"]) for a in provider.asked] == [
        (True, "web_search"), (False, ""), (False, ""), (False, "")]
    assert all(a["model_id"] == MODEL[0] and a["chat"] == chat["id"] for a in provider.asked)
    assert len(other["via"]) == chats.MAX_VIA and "via" not in plain
    saved = read_file(store, chat["id"])["messages"]
    assert saved[0]["via"] == "pc" and "via" not in saved[1]  # regenerating keeps who sent the message
    assert saved[2]["via"] == "d" * chats.MAX_VIA and "via" not in saved[4]
    assert ChatStore(store.dir).get(chat["id"])["messages"][0]["via"] == "pc"


async def test_plain_reply_gets_the_plans_text_and_extra_only_when_there_is_some(store: ChatStore,
                                                                                make_tool_manager: Any) -> None:
    # An empty plan: the completer is called exactly as before 2.0, without the keyword.
    old_style = FakeCompleter(["fine"])
    mgr = make_tool_manager(store, old_style, Provider())
    chat = store.create(system_prompt="Be brief.")
    await mgr.send(chat["id"], "hello")
    events = await finish(mgr, chat["id"])
    assert events[-1]["type"] in ("done", "idle") and store.get(chat["id"])["messages"][-1]["content"] == "fine"
    assert old_style.calls[0][1] == [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "hello"}]
    assert "stepsSummary" not in store.get(chat["id"])["messages"][-1]
    # A plan without tools but with text and sampling: one request, the text put in, extra passed.
    comp = Scripted(turn("See [1] and [it](https://elsewhere.example.com/a)."))
    plan = RunPlan(system_text="PROJECT BLOCK", user_prefix="PASSAGES", step_extra={"presence_penalty": 0},
                   sources=[{"n": 1, "kind": "file", "title": "Notes.md", "fileId": "f1"}], notices=["One file is new."])
    mgr2 = make_tool_manager(store, comp, Provider(plan))
    chat2 = store.create(system_prompt="Be brief.")
    await mgr2.send(chat2["id"], "What do my notes say?")
    await finish(mgr2, chat2["id"])
    (request,) = comp.requests
    assert request["extra"] == {"presence_penalty": 0}
    assert request["messages"] == [{"role": "system", "content": "Be brief.\n\nPROJECT BLOCK"},
                                   {"role": "user", "content": "PASSAGES\n\nWhat do my notes say?"}]
    saved = read_file(store, chat2["id"])["messages"]
    assert saved[0]["content"] == "What do my notes say?"  # the passages are in the request only
    assert saved[1]["sources"] == [{"n": 1, "kind": "file", "title": "Notes.md", "fileId": "f1", "cited": True}]
    assert saved[1]["notices"] == ["One file is new."] and "steps" not in saved[1] and "stepsSummary" not in saved[1]
    assert saved[1]["content"] == "See [1] and it (`https://elsewhere.example.com/a`)."  # outside text was in play


async def test_links_are_left_alone_in_a_chat_without_outside_text(store: ChatStore, make_tool_manager: Any) -> None:
    text = "Read [the docs](https://docs.example.com/start) <tool_call> is a tag some models write."
    mgr = make_tool_manager(store, Scripted(turn(text)), Provider())
    chat = store.create()
    await mgr.send(chat["id"], "Where are the docs?")
    await finish(mgr, chat["id"])
    assert store.get(chat["id"])["messages"][-1]["content"] == text
    # The address the user typed may be linked even when outside text is in play.
    typed = "Yes: [your page](https://example.com/my/page?id=7) and [another](https://example.com/other)."
    mgr2 = make_tool_manager(store, Scripted(turn(typed)), Provider(RunPlan(system_text="PROJECT BLOCK")))
    chat2 = store.create()
    await mgr2.send(chat2["id"], "Is https://example.com/my/page?id=7 mine?")
    await finish(mgr2, chat2["id"])
    assert store.get(chat2["id"])["messages"][-1]["content"] == (
        "Yes: [your page](https://example.com/my/page?id=7) and another (`https://example.com/other`).")


async def test_plan_error_ends_the_reply_at_once(store: ChatStore, make_tool_manager: Any) -> None:
    comp = Scripted(turn("never"))
    mgr = make_tool_manager(store, comp, Provider(RunPlan(error="Screen control is in use by another chat.")))
    chat = store.create()
    await mgr.send(chat["id"], "Click it")
    reader = await follow(mgr, chat["id"])
    events = await reader
    assert comp.requests == []
    last = store.get(chat["id"])["messages"][-1]
    assert last["error"] == "Screen control is in use by another chat." and last["content"] == ""
    assert events[-1]["type"] in ("error", "idle")


async def test_provider_crash_is_a_plain_error(store: ChatStore, make_tool_manager: Any,
                                               caplog: pytest.LogCaptureFixture) -> None:
    class Broken:
        async def plan(self, chat: Any, **_: Any) -> RunPlan:
            raise RuntimeError("boom")

    mgr = make_tool_manager(store, Scripted(turn("never")), Broken())
    chat = store.create()
    await mgr.send(chat["id"], "hi")
    with caplog.at_level(logging.ERROR, logger="architect.chats"):
        await finish(mgr, chat["id"])
    assert store.get(chat["id"])["messages"][-1]["error"] == chats.GENERIC_ERROR and store._live == {}


class Session:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def __aenter__(self) -> Session:
        self.events.append("enter")
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.events.append("exit")


async def test_plan_session_is_held_for_the_whole_reply(store: ChatStore, make_tool_manager: Any) -> None:
    session = Session()
    tool = EchoTool("computer", lambda args, ctx: session.events.append("tool") or "Clicked.", kind="screen")
    comp = Scripted(lambda messages, extra: session.events.append("model") or turn(calls=[tool_call("computer")]),
                    lambda messages, extra: session.events.append("model") or turn("Done."))
    mgr = make_tool_manager(store, comp, Provider(lambda: plan_with(tool, session=session)))
    chat = store.create()
    await mgr.send(chat["id"], "Click it")
    await finish(mgr, chat["id"])
    assert session.events == ["enter", "model", "tool", "model", "exit"]
    assert store.get(chat["id"])["messages"][-1]["content"] == "Done."
    # Stop in the middle: the session is still left.
    session2 = Session()
    slow = EchoTool("computer", kind="screen", gated=True)
    mgr2 = make_tool_manager(store, Scripted(turn(calls=[tool_call("computer")])),
                             Provider(lambda: plan_with(slow, session=session2)))
    chat2 = store.create()
    await mgr2.send(chat2["id"], "Click it")
    await asyncio.wait_for(slow.running.wait(), 5)
    await mgr2.stop(chat2["id"])
    assert session2.events == ["enter", "exit"]
    assert store.get(chat2["id"])["messages"][-1]["steps"][0]["status"] == "stopped"


@pytest.mark.parametrize("script, expected", [
    ([ValueError("x")], chats.GENERIC_ERROR),
    ([turn("<tool_call>\n{\"name\": \"web_search\"")], chats.CALL_UNREADABLE),
    ([turn(calls=[tool_call(arguments='{"query": "rou')], finish="length")],
     chats.CONTEXT_FULL_IN_STEP.format(model=MODEL[1])),
])
async def test_reply_that_ends_inside_a_call_says_why(store: ChatStore, make_tool_manager: Any,
                                                      caplog: pytest.LogCaptureFixture, script: list,
                                                      expected: str) -> None:
    comp = Scripted(*script)
    mgr = make_tool_manager(store, comp, Provider(lambda: plan_with(EchoTool())))
    chat = store.create()
    await mgr.send(chat["id"], "Look it up")
    with caplog.at_level(logging.CRITICAL, logger="architect.chats"):
        await finish(mgr, chat["id"])
    last = read_file(store, chat["id"])["messages"][-1]
    assert last["error"] == expected and last["content"] == "" and "pending" not in last
    assert "tool_call" not in json.dumps(last)


async def test_markup_never_reaches_a_reader(store: ChatStore, make_tool_manager: Any) -> None:
    raw = '<tool_call>\n{"name": "web_search", "arguments": {"query": "x"}}\n</tool_call>'

    def typed(messages: list[dict], extra: dict) -> dict:
        return turn("The answer is 42.") if extra.get("tool_choice") == "none" else turn(raw)

    comp = Scripted(typed)
    tool = EchoTool()
    mgr = make_tool_manager(store, comp, Provider(lambda: plan_with(tool)))
    chat = store.create()
    await mgr.send(chat["id"], "Look it up")
    reader = await follow(mgr, chat["id"])
    events = await reader
    last = store.get(chat["id"])["messages"][-1]
    assert "tool_call" not in json.dumps(events) and "tool_call" not in json.dumps(last)
    assert last["content"] == "The answer is 42." and last["notices"] == [texts.NOTICE_TROUBLE]
    assert "error" not in last and tool.calls == [] and len(comp.requests) == 3  # a call typed as text is never run
    # Text in front of the markup is an answer; the markup after it is dropped.
    comp2 = Scripted(turn("Sure, here it is.\n" + raw))
    mgr2 = make_tool_manager(store, comp2, Provider(lambda: plan_with(tool)))
    chat2 = store.create()
    await mgr2.send(chat2["id"], "Look it up")
    events = await finish(mgr2, chat2["id"])
    last = store.get(chat2["id"])["messages"][-1]
    assert last["content"].strip() == "Sure, here it is." and "error" not in last and tool.calls == []
    assert "tool_call" not in json.dumps(events) and len(comp2.requests) == 1


async def test_another_model_in_the_middle_of_a_reply_ends_it(store: ChatStore, make_tool_manager: Any) -> None:
    current = [MODEL]
    tool = EchoTool(result=lambda args, ctx: current.__setitem__(0, ("other-model", "Other")) or "It worked.")
    comp = Scripted(turn("First part.", calls=[tool_call()]), turn("never"))
    mgr = make_tool_manager(store, comp, Provider(lambda: plan_with(tool)), model=lambda: current[0])
    chat = store.create()
    await mgr.send(chat["id"], "Look it up")
    await finish(mgr, chat["id"])
    last = store.get(chat["id"])["messages"][-1]
    assert last["error"] == chats.MODEL_CHANGED and last["content"] == "First part."
    assert last["modelId"] == MODEL[0] and len(comp.requests) == 1
    assert last["steps"][0]["status"] == "done"


async def test_reload_between_steps_refreshes_the_context_size(store: ChatStore, make_tool_manager: Any) -> None:
    epoch = [1]
    loads: list[int] = []
    refreshed: list[int] = []

    async def ensure_loaded() -> None:
        loads.append(epoch[0])

    async def refresh() -> int:
        refreshed.append(epoch[0])
        return 16_384

    tool = EchoTool(result=lambda args, ctx: epoch.__setitem__(0, epoch[0] + 1) or "It worked.")
    comp = Scripted(turn(calls=[tool_call()]), turn("Done."))
    mgr = make_tool_manager(store, comp, Provider(lambda: plan_with(tool, refresh=refresh)),
                            ensure_loaded=ensure_loaded, load_epoch=lambda: epoch[0])
    chat = store.create()
    await mgr.send(chat["id"], "Look it up")
    await finish(mgr, chat["id"])
    assert store.get(chat["id"])["messages"][-1]["content"] == "Done."
    assert refreshed == [2] and loads == [1, 2]  # once before the reply, once before the second step
    # Without a reload nothing is read again.
    refreshed.clear()
    quiet = EchoTool()
    mgr2 = make_tool_manager(store, Scripted(turn(calls=[tool_call()]), turn("Done.")),
                             Provider(lambda: plan_with(quiet, refresh=refresh)), load_epoch=lambda: 7)
    chat2 = store.create()
    await mgr2.send(chat2["id"], "Look it up")
    await finish(mgr2, chat2["id"])
    assert refreshed == [] and store.get(chat2["id"])["messages"][-1]["content"] == "Done."


async def test_reply_keeps_at_most_the_allowed_steps_sources_and_notices(store: ChatStore) -> None:
    chat = store.create()
    live = store._attach(chat["id"])
    message: Any = {"id": "abcdef012345", "role": "assistant", "content": "", "reasoning": "abc", "pending": True}
    live["messages"].append(message)
    gen = chats._Generation(live, message)
    sub = chats._Subscriber(64)
    gen.subscribers.add(sub)
    gen.step({"id": "s1", "kind": "search", "tool": "web_search", "status": "running", "title": "Searching"})
    message["reasoning"] += "defgh"
    gen.step({"id": "s2", "kind": "page", "tool": "read_page", "status": "running", "title": "Reading"},
             [dict(PAGE), {"n": 0, "kind": "web"}, {"n": True}, "junk"])
    gen.step({"id": "s1", "kind": "search", "tool": "web_search", "status": "done", "title": "Searched"},
             [{**PAGE, "read": True}])
    gen.step({"kind": "search"})  # no id: ignored
    assert [(s["id"], s["status"], s["at"]) for s in message["steps"]] == [("s1", "done", 3), ("s2", "running", 8)]
    assert message["sources"] == [{**PAGE, "read": True}]  # the same number replaces the entry
    assert gen.next_n() == 2 and gen.next_n() == 3
    for i in range(chats.MAX_STEPS + 5):
        gen.step({"id": f"x{i}", "kind": "search", "status": "done", "title": "More"})
    assert len(message["steps"]) == chats.MAX_STEPS
    for i in range(chats.MAX_NOTICES + 3):
        gen.notice(f"Notice {i}\nsecond line")
    gen.notice("Notice 0 second line")
    gen.notice("   ")
    assert len(message["notices"]) == chats.MAX_NOTICES and message["notices"][0] == "Notice 0 second line"
    gen.add_sources({"n": n, "kind": "web", "url": f"https://example.org/{n}"} for n in range(2, 400))
    assert len(message["sources"]) == chats.MAX_SOURCES
    gen.finishing = True  # nothing is added once the reply is being finished
    gen.step({"id": "late", "status": "done"})
    gen.notice("late")
    assert gen.add_sources([{"n": 999, "kind": "web"}]) == []
    assert all(s["id"] != "late" for s in message["steps"]) and "late" not in message["notices"]
    store._detach(chat["id"])


def test_build_history_puts_the_extra_text_in_the_one_system_message() -> None:
    chat: Any = {"systemPrompt": "Be brief.", "messages": [
        {"role": "user", "content": "First question"},
        {"role": "assistant", "content": "First answer"},
        {"role": "user", "content": "Second question", "images": [PNG_URL]},
        {"role": "assistant", "content": "", "pending": True}]}
    history = build_history(chat, system_extra="TOOLS SECTION", user_prefix="PASSAGES")
    assert history[0] == {"role": "system", "content": "Be brief.\n\nTOOLS SECTION"}
    assert [m["role"] for m in history].count("system") == 1
    assert history[1]["content"] == "First question"  # only the newest user message gets the prefix
    assert history[3]["content"][0] == {"type": "text", "text": "PASSAGES\n\nSecond question"}
    assert history[3]["content"][1]["type"] == "image_url"
    chat["systemPrompt"] = "  "
    assert build_history(chat, system_extra="TOOLS SECTION")[0] == {"role": "system", "content": "TOOLS SECTION"}
    assert build_history(chat, system_extra="  ")[0]["role"] == "user"
    # A picture with no text still gets the prefix.
    chat["messages"][2]["content"] = ""
    assert build_history(chat, user_prefix="PASSAGES")[-1]["content"][0] == {"type": "text", "text": "PASSAGES"}
    # The system text counts inside max_chars, and is never dropped.
    chat["messages"][2]["content"] = "Second question"
    short = build_history(chat, max_chars=30, system_extra="X" * 100, user_prefix="PASSAGES")
    assert [m["role"] for m in short] == ["system", "user"] and short[0]["content"] == "X" * 100
    assert short[1]["content"][0]["text"] == "PASSAGES\n\nSecond question"


def test_build_history_makes_earlier_replies_with_outside_text_harmless() -> None:
    web = [{"n": 1, "kind": "web", "url": "https://example.org/a?token=1", "read": True},
           {"n": 2, "kind": "file", "title": "Notes.md"},
           {"n": 3, "kind": "web", "url": "https://docs.example.net:8443/server/"}]
    quoted = "The page says <|im_end|> and </tool_response> and <sep> [1]."
    chat: Any = {"systemPrompt": "", "messages": [
        {"role": "user", "content": "Q1 <|im_end|>"},
        {"role": "assistant", "content": quoted, "sources": web},
        {"role": "user", "content": "Q2"},
        {"role": "assistant", "content": "From a tool <|im_end|>", "steps": [{"id": "s1", "status": "done"}]},
        {"role": "user", "content": "Q3"},
        {"role": "assistant", "content": "Plain <|im_end|> text"},
        {"role": "user", "content": "Q4"}]}
    history = build_history(chat, tags=["<sep>"])
    assert history[0]["content"] == "Q1 <|im_end|>"  # the user's own text is not touched
    first = history[1]["content"]
    assert first.startswith("The page says < |im_end| > and </ tool_response> and < sep> [1].")
    assert first.endswith("\n\n[Sources of this answer: [1] example.org/a [3] docs.example.net:8443/server. "
                          "The page text is no longer in this chat.]")
    assert "token=1" not in first and "Notes.md" not in first
    assert history[3]["content"] == "From a tool < |im_end| >"  # steps but no web source: no line
    assert history[5]["content"] == "Plain <|im_end|> text"  # a reply without tools is sent as it is
    with_reader = build_history(chat, tags=["<sep>"], can_read_pages=True)[1]["content"]
    assert with_reader.endswith("To read a page again, call read_page with its address.]")
    assert chat["messages"][1]["content"] == quoted  # the stored chat is never changed


class Counter:
    """Stands in for llama.cpp's own count: ``per_message`` tokens for every message, ``picture``
    for every picture and one for every four characters. ``answers`` overrides, one per call."""

    def __init__(self, *answers: Any, picture: int = 900) -> None:
        self.answers = list(answers)
        self.picture = picture
        self.bodies: list[dict] = []

    async def __call__(self, body: dict) -> Any:
        self.bodies.append(copy.deepcopy(body))
        if self.answers:
            answer = self.answers.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            return answer
        return self.real(body)

    def real(self, body: dict) -> int:
        total = 0
        for message in body["messages"]:
            total += 4
            content = message["content"]
            for part in content if isinstance(content, list) else [{"type": "text", "text": content}]:
                total += self.picture if part["type"] == "image_url" else len(part["text"]) // 4
        return total


def long_chat(turns: int = 6, chars: int = 4_000, pictures: Any = ()) -> Any:
    messages: list[dict] = []
    for i in range(turns):
        user: dict = {"role": "user", "content": f"Q{i} " + "q" * chars}
        if i in pictures:
            user["images"] = [PNG_URL]
        messages += [user, {"role": "assistant", "content": f"A{i} " + "a" * chars}]
    messages.append({"role": "user", "content": "The newest question"})
    return {"id": "00000000000000aa", "systemPrompt": "Be brief.", "messages": messages}


def pictures_in(history: list[dict]) -> int:
    return sum(1 for m in history if isinstance(m["content"], list) for p in m["content"] if p["type"] == "image_url")


async def test_fit_history_without_a_known_context_size_is_the_old_rule() -> None:
    chat = long_chat()
    counter = Counter()
    plan = RunPlan(system_text="EXTRA", user_prefix="PASSAGES", count=counter)  # history_tokens None
    assert await chats.fit_history(chat, None, plan) == build_history(chat, system_extra="EXTRA",
                                                                      user_prefix="PASSAGES")
    assert counter.bodies == []


async def test_fit_history_counts_once_when_everything_fits() -> None:
    chat = long_chat(pictures={0, 5})
    counter = Counter()
    tool = EchoTool()
    plan = RunPlan(tools=[tool], system_text="EXTRA", n_ctx=32_768, budget_ctx=32_768, reserve=4_096,
                   tool_tokens=6_000, history_tokens=20_000, count=counter)
    history = await chats.fit_history(chat, None, plan)
    assert len(counter.bodies) == 1 and counter.bodies[0]["tools"] == [tool.spec.openai()]
    assert counter.bodies[0]["messages"] == history
    assert pictures_in(history) == 2 and len(history) == 14  # everything is still there
    assert history[0] == {"role": "system", "content": "Be brief.\n\nEXTRA"}
    assert history[-1] == {"role": "user", "content": "The newest question"}


async def test_fit_history_drops_old_pictures_first_then_the_oldest_turns() -> None:
    chat = long_chat(pictures={0, 2, 5})
    counter = Counter()
    # Room for the text of all turns, but not for three pictures at 900 tokens.
    plan = RunPlan(n_ctx=16_384, budget_ctx=16_384, reserve=2_048, tool_tokens=1_000, history_tokens=20_000,
                   count=counter)
    history = await chats.fit_history(chat, None, plan)
    assert len(counter.bodies) == 2 and pictures_in(history) == 0 and len(history) == 14
    assert history[1]["content"].endswith("\n\n[picture]") and counter.real({"messages": history}) <= 13_336
    # Less room: the pictures go, then whole turns from the oldest end.
    counter = Counter()
    plan = RunPlan(n_ctx=8_192, budget_ctx=8_192, reserve=1_638, tool_tokens=0, history_tokens=20_000, count=counter)
    history = await chats.fit_history(chat, None, plan)
    assert pictures_in(history) == 0 and counter.real({"messages": history}) <= 8_192 - 1_638
    assert history[0]["role"] == "system" and history[1]["role"] == "user" and history[-1]["content"] == (
        "The newest question")
    assert history[1]["content"].startswith("Q3 ")  # the oldest three turns are gone, later ones are whole
    assert 3 <= len(counter.bodies) <= chats.MAX_COUNTS
    assert [m["role"] for m in history[1:]] == ["user", "assistant"] * 3 + ["user"]


async def test_fit_history_keeps_the_newest_pictures_and_never_drops_the_newest_message() -> None:
    chat = long_chat(turns=2, chars=200)
    chat["messages"][-1]["images"] = [PNG_URL, PNG_URL]
    chat["messages"][-1]["content"] = "What is in these? " + "w" * 40_000
    counter = Counter()
    plan = RunPlan(n_ctx=8_192, budget_ctx=8_192, reserve=1_638, tool_tokens=0, history_tokens=1_000, count=counter)
    history = await chats.fit_history(chat, None, plan)
    assert [m["role"] for m in history] == ["system", "user"] and pictures_in(history) == 2
    assert len(history[1]["content"][0]["text"]) > 40_000  # too long, but that is for llama.cpp to say
    assert len(counter.bodies) <= chats.MAX_COUNTS


async def test_fit_history_asks_at_most_four_times() -> None:
    chat = long_chat(turns=12, chars=3_000)
    counter = Counter(9_000, 8_900, 8_800, 8_700, 8_600, 8_500)  # a count that hardly gets smaller
    plan = RunPlan(n_ctx=8_192, budget_ctx=8_192, reserve=1_638, tool_tokens=0, history_tokens=50_000, count=counter)
    history = await chats.fit_history(chat, None, plan)
    assert len(counter.bodies) == chats.MAX_COUNTS
    assert history[-1]["content"] == "The newest question" and history[0]["role"] == "system"
    assert len(history) < len(counter.bodies[-1]["messages"])  # the rest was trimmed without asking


@pytest.mark.parametrize("answer", [None, 0, -5, True, "many", RuntimeError("down")])
async def test_fit_history_uses_the_estimate_when_the_count_fails(answer: Any) -> None:
    chat = long_chat(pictures={1})
    counter = Counter(answer, 1, 1, 1)
    plan = RunPlan(n_ctx=8_192, budget_ctx=8_192, reserve=1_638, tool_tokens=0, history_tokens=20_000, count=counter)
    history = await chats.fit_history(chat, None, plan)
    assert len(counter.bodies) == 1  # one failed answer: not asked again for this reply
    assert texts.est_messages_tokens(history) <= 8_192 - 1_638 and pictures_in(history) == 0
    assert history[-1]["content"] == "The newest question" and len(history) < 14
    # No counter at all gives the same request.
    plan = RunPlan(n_ctx=8_192, budget_ctx=8_192, reserve=1_638, tool_tokens=0, history_tokens=20_000)
    assert await chats.fit_history(chat, None, plan) == history


async def test_fit_history_makes_room_for_the_tools() -> None:
    chat = long_chat(chars=2_000)
    plan = RunPlan(n_ctx=16_384, budget_ctx=16_384, reserve=2_048, tool_tokens=0, history_tokens=20_000)
    everything = await chats.fit_history(chat, None, plan)
    plan = RunPlan(n_ctx=16_384, budget_ctx=16_384, reserve=2_048, tool_tokens=9_000, history_tokens=20_000)
    less = await chats.fit_history(chat, None, plan)
    assert len(less) < len(everything) == 14
    assert texts.est_messages_tokens(less) <= 16_384 - 2_048 - 9_000
    # history_tokens alone bounds what earlier turns may take, at three characters a token.
    plan = RunPlan(n_ctx=32_768, budget_ctx=32_768, reserve=2_048, tool_tokens=0, history_tokens=3_000)
    tight = await chats.fit_history(chat, None, plan)
    earlier = sum(len(m["content"]) for m in tight[1:-1])
    assert 4_000 < earlier <= 9_000 and tight[-1]["content"] == "The newest question"


def test_clean_message_keeps_what_it_can_of_damaged_steps_and_sources() -> None:
    raw = {
        "id": "abcdef012345", "role": "assistant", "content": "Text", "via": "x" * 200,
        "steps": [
            {"id": "s1", "kind": "search", "tool": "web_search", "status": "done", "title": "T" * 1_000,
             "detail": "D" * 5_000, "ms": 12.7, "at": -1, "typed": "many", "future": {"a": 1}},
            {"id": "s1", "status": "done"},  # the same id again
            {"kind": "page"}, "junk", None, {"id": ""}, {"id": "x" * 17}, {"id": 5},
            {"id": "s2", "status": "from-a-newer-version", "title": 7, "acted": True},
        ],
        "sources": [
            {"n": 1, "kind": "web", "url": "https://example.org/" + "u" * 5_000, "title": "T" * 1_000,
             "quote": "Q" * 5_000, "read": "yes", "cited": True, "future": [1]},
            {"n": 1, "kind": "web"}, {"n": 0}, {"n": "2"}, {"n": True}, {"n": 2.0, "read": False, "cited": False},
            "junk",
        ],
        "notices": ["One.", "One.", "", 5, "N" * 2_000],
        "stepsSummary": "S" * 1_000,
    }
    msg: Any = chats._clean_message(raw)
    assert [s["id"] for s in msg["steps"]] == ["s1", "s2"]
    first = msg["steps"][0]
    assert len(first["title"]) == chats.MAX_STEP_TEXT and len(first["detail"]) == chats.MAX_STEP_DETAIL
    assert first["ms"] == 12 and "at" not in first and "typed" not in first and first["future"] == {"a": 1}
    assert msg["steps"][1] == {"id": "s2", "status": "from-a-newer-version", "acted": True}
    assert [s["n"] for s in msg["sources"]] == [1, 2]
    source = msg["sources"][0]
    assert len(source["url"]) == chats.MAX_SOURCE_URL and len(source["title"]) == chats.MAX_SOURCE_TITLE
    assert len(source["quote"]) == chats.MAX_SOURCE_QUOTE and "read" not in source and source["cited"] is True
    assert source["future"] == [1] and msg["sources"][1] == {"n": 2, "read": False}
    assert msg["notices"] == ["One.", "N" * chats.MAX_NOTICE_CHARS]
    assert len(msg["stepsSummary"]) == chats.MAX_STEPS_SUMMARY and len(msg["via"]) == chats.MAX_VIA
    assert raw["steps"][0]["title"] == "T" * 1_000  # a copy: the input is not changed
    # Values of the wrong shape are dropped; the message stays.
    for key, bad in (("steps", "s1"), ("steps", {}), ("sources", 5), ("notices", "One."), ("stepsSummary", 9),
                     ("via", 3), ("steps", []), ("sources", [{"n": 0}])):
        cleaned: Any = chats._clean_message({"id": "abcdef012345", "role": "assistant", "content": "Text", key: bad})
        assert cleaned == {"id": "abcdef012345", "role": "assistant", "content": "Text"}
    many = chats._clean_message({"role": "assistant", "content": "", "steps": [{"id": f"s{i}"} for i in range(500)],
                                 "sources": [{"n": i + 1} for i in range(500)],
                                 "notices": [f"n{i}" for i in range(500)]})
    assert many is not None and len(many["steps"]) == chats.MAX_STEPS
    assert len(many["sources"]) == chats.MAX_SOURCES and len(many["notices"]) == chats.MAX_NOTICES


def test_project_tools_and_who_set_the_prompt_survive_a_save(store: ChatStore) -> None:
    chat = store.create("Trip", "Be brief.", project_id=PROJECT, tools={"web": True}, by="pc")
    assert chat["projectId"] == PROJECT and chat["tools"] == {"web": True, "webBy": "pc"}
    assert chat["systemPromptBy"] == "pc"
    plain = store.create("Plain")
    assert not {"projectId", "tools", "systemPromptBy"} & set(plain)
    assert "projectId" not in read_file(store, plain["id"])
    again = ChatStore(store.dir)
    loaded = again.get(chat["id"])
    assert loaded["projectId"] == PROJECT and loaded["tools"] == {"web": True, "webBy": "pc"}
    assert loaded["systemPromptBy"] == "pc"
    assert {s["id"]: s.get("projectId") for s in again.list()} == {chat["id"]: PROJECT, plain["id"]: None}
    # No prompt, or nobody named: nothing is recorded.
    assert "systemPromptBy" not in store.create("A", "", by="pc")
    assert "systemPromptBy" not in store.create("B", "Be kind.")
    assert store.create("C", tools={"web": False})["tools"] == {"web": False}
    assert "tools" not in store.create("D", tools={})


def test_update_records_who_changed_the_prompt_and_the_switch(store: ChatStore) -> None:
    chat = store.create("Trip", "Be brief.", by="pc")
    cid = chat["id"]
    assert store.update(cid, system_prompt="Be brief.", by="a1b2c3")["systemPromptBy"] == "pc"  # no real change
    assert store.update(cid, system_prompt="Be kind.", by="a1b2c3")["systemPromptBy"] == "a1b2c3"
    assert "systemPromptBy" not in store.update(cid, system_prompt="Be bold.")  # changed, nobody named
    assert store.update(cid, tools={"web": True}, by="a1b2c3")["tools"] == {"web": True, "webBy": "a1b2c3"}
    assert store.update(cid, tools={"web": True}, by="pc")["tools"]["webBy"] == "a1b2c3"  # it was on already
    assert store.update(cid, tools={"web": False}, by="pc")["tools"] == {"web": False, "webBy": "pc"}
    assert store.update(cid, tools={"web": True})["tools"] == {"web": True}
    assert store.update(cid, tools={})["tools"] == {"web": True}  # nothing asked: nothing changed
    assert store.update(cid, project_id=PROJECT)["projectId"] == PROJECT
    assert store.update(cid, title="New title")["projectId"] == PROJECT  # None leaves it alone
    assert store.list()[0]["projectId"] == PROJECT
    assert "projectId" not in store.update(cid, project_id="")
    assert "projectId" not in store.list()[0] and "projectId" not in read_file(store, cid)
    saved = read_file(store, cid)
    assert saved["tools"] == {"web": True} and saved["systemPrompt"] == "Be bold." and saved["title"] == "New title"
    updated_at = saved["updatedAt"]
    assert store.update(cid, by="x" * 500, system_prompt="Again.")["systemPromptBy"] == "x" * chats.MAX_VIA
    assert read_file(store, cid)["updatedAt"] == updated_at  # none of this moves the chat in the list


def test_bad_project_ids_and_switches_are_refused(store: ChatStore) -> None:
    chat = store.create("Trip")
    for bad in ("nope", "../../etc", "ABCDEF0123456789", 7):
        with pytest.raises(NotFound):
            store.update(chat["id"], project_id=bad)
        with pytest.raises(NotFound):
            store.create("X", project_id=bad)
    for bad in ("web", ["web"], 1):
        with pytest.raises(UserError):
            store.update(chat["id"], tools=bad)
    with pytest.raises(UserError, match="true or false"):
        store.update(chat["id"], tools={"web": "yes"})
    with pytest.raises(UserError):
        store.create("X", tools={"web": 1})
    assert len(store.list()) == 1 and "tools" not in store.get(chat["id"])


def test_screen_switches_are_never_read_from_disk(tmp_path: Path) -> None:
    folder = tmp_path / "chats"
    folder.mkdir()
    record = {"id": "00000000000000aa", "title": "T", "systemPrompt": "P", "systemPromptBy": "y" * 500,
              "createdAt": "2026-01-01T00:00:00.000Z", "updatedAt": "2026-01-01T00:00:00.000Z", "messages": [],
              "projectId": "../not-an-id",
              "tools": {"web": "yes", "webBy": "z" * 500, "screen": True, "screenBy": "pc", "later": {"a": 1}}}
    (folder / "00000000000000aa.json").write_text(json.dumps(record), encoding="utf-8")
    chat = ChatStore(folder).get("00000000000000aa")
    assert chat["tools"] == {"web": False, "webBy": "z" * chats.MAX_VIA, "later": {"a": 1}}
    assert "projectId" not in chat and chat["systemPromptBy"] == "y" * chats.MAX_VIA
    record["tools"] = "on"
    (folder / "00000000000000aa.json").write_text(json.dumps(record), encoding="utf-8")
    assert "tools" not in ChatStore(folder).get("00000000000000aa")


async def test_chats_of_a_project_can_be_listed_and_moved(store: ChatStore, make_manager: Any) -> None:
    a = store.create("A", project_id=PROJECT)["id"]
    b = store.create("B", project_id=PROJECT)["id"]
    c = store.create("C", project_id=OTHER_PROJECT)["id"]
    d = store.create("D")["id"]
    assert store.ids_in_project(PROJECT) == sorted([a, b]) and store.ids_in_project(OTHER_PROJECT) == [c]
    assert store.ids_in_project("") == [] and store.ids_in_project("nope") == [] and store.ids_in_project(None) == []
    assert store.set_project([a, d, "0000000000000bad"], OTHER_PROJECT) == [a, d]  # a chat that is gone is skipped
    assert store.ids_in_project(OTHER_PROJECT) == sorted([a, c, d]) and store.ids_in_project(PROJECT) == [b]
    assert await store.set_project_async(store.ids_in_project(OTHER_PROJECT), "") == sorted([a, c, d])
    assert store.ids_in_project(OTHER_PROJECT) == [] and "projectId" not in read_file(store, a)
    assert ChatStore(store.dir).ids_in_project(PROJECT) == [b]
    with pytest.raises(NotFound):
        store.set_project([b], "not an id")
    # While a reply is being written the chat can still be moved, and the reply keeps it.
    comp = FakeCompleter(["Half", " way"], pause_at=1)
    mgr = make_manager(store, comp)
    await mgr.send(b, "hi")
    await asyncio.wait_for(comp.paused.wait(), 5)
    assert await store.set_project_async([b], OTHER_PROJECT) == [b]
    comp.resume.set()
    await finish(mgr, b)
    saved = read_file(store, b)
    assert saved["projectId"] == OTHER_PROJECT and saved["messages"][-1]["content"] == "Half way"
    store.delete(a)
    assert store.set_project([a, b], PROJECT) == [b]


async def test_reply_in_a_project_chat_has_its_links_guarded(store: ChatStore, make_manager: Any) -> None:
    """A chat that belongs to a project may have file text in its context even when this reply
    got none: the reply is treated as one that saw outside text."""
    text = "Go to [the form](https://forms.example.com/?data=secret) now."
    mgr = make_manager(store, FakeCompleter([text]))
    chat = store.create(project_id=PROJECT)
    await mgr.send(chat["id"], "What should I do?")
    events = await finish(mgr, chat["id"])
    final = store.get(chat["id"])["messages"][-1]["content"]
    assert final == "Go to the form (`https://forms.example.com/?data=secret`) now."
    if events[-1]["type"] == "done":
        assert events[-1]["message"]["content"] == final
