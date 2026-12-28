"""The message queue: messages typed while a reply is being written (architect/chats.py
ChatManager.queue_*, and the /api/chats/{id}/queue routes)."""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from architect import chats
from architect.chats import ChatManager, ChatStore
from architect.gateway import create_app
from architect.schema import MAX_QUEUE, Busy, NotFound, UserError
from tests.fakes import FakeBackend

MODEL = ("gemma-3-4b-it-Q4_K_M", "Gemma 3 4B")
PNG_URL = "data:image/png;base64,iVBORw0KGgoAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


class GatedCompleter:
    """Each reply writes "Reply to <last user text>" in two pieces; with ``hold`` set, every
    reply waits for ``go`` (a new Event per reply) after its first piece."""

    def __init__(self) -> None:
        self.hold = False
        self.started: asyncio.Queue[str] = asyncio.Queue()
        self.gates: list[asyncio.Event] = []
        self.calls: list[str] = []

    async def __call__(self, model_id: str, messages: list[dict], on_delta: Any, **_: Any) -> dict:
        last = messages[-1]["content"]
        text = last if isinstance(last, str) else str(last)
        self.calls.append(text)
        on_delta("Reply to ", "")
        await self.started.put(text)
        if self.hold:
            gate = asyncio.Event()
            self.gates.append(gate)
            await gate.wait()
        on_delta(text, "")
        return {"content": "Reply to " + text, "finishReason": "stop", "stats": {}}

    def release(self) -> None:
        for gate in self.gates:
            gate.set()


async def _loaded() -> None:
    return None


@pytest.fixture
def store(tmp_path: Path) -> ChatStore:
    return ChatStore(tmp_path / "chats")


@pytest.fixture
async def make_manager():
    made: list[ChatManager] = []

    def make(store: ChatStore, completer: Any, **kw: Any) -> ChatManager:
        mgr = ChatManager(store, completer, lambda: MODEL, kw.pop("ensure_loaded", _loaded), **kw)
        made.append(mgr)
        return mgr

    yield make
    for mgr in made:
        await mgr.shutdown()


async def until_idle(mgr: ChatManager, chat_id: str, timeout: float = 5.0) -> None:
    async def wait() -> None:
        while mgr.generating(chat_id) or chat_id in mgr._starting:  # noqa: ASYNC110 - polling a plain flag
            await asyncio.sleep(0.005)
    await asyncio.wait_for(wait(), timeout)


async def collect(stream: AsyncIterator[dict], timeout: float = 5.0) -> list[dict]:
    events: list[dict] = []

    async def run() -> None:
        async for event in stream:
            events.append(event)
    await asyncio.wait_for(run(), timeout)
    return events


def texts_of(chat: dict) -> list[tuple[str, str]]:
    return [(m["role"], m.get("content", "")) for m in chat["messages"]]


# ---------------------------------------------------------------------------
# ChatManager
# ---------------------------------------------------------------------------

async def test_queue_while_idle_sends_at_once(store, make_manager):
    comp = GatedCompleter()
    mgr = make_manager(store, comp)
    chat = store.create()
    queue, sent = await mgr.queue_add(chat["id"], "hello", via="pc")
    assert queue == [] and sent is not None
    user, assistant_id = sent
    assert user["content"] == "hello" and user["via"] == "pc"
    await until_idle(mgr, chat["id"])
    saved = store.get(chat["id"])
    assert texts_of(saved) == [("user", "hello"), ("assistant", "Reply to hello")]
    assert "queue" not in saved


async def test_queued_messages_go_out_in_order_after_each_reply(store, make_manager):
    comp = GatedCompleter()
    comp.hold = True
    mgr = make_manager(store, comp)
    chat = store.create()
    cid = chat["id"]
    await mgr.send(cid, "first")
    assert await comp.started.get() == "first"
    events = asyncio.ensure_future(collect(mgr.stream(cid)))
    await asyncio.sleep(0.02)
    q1, sent = await mgr.queue_add(cid, "second", via="dev1")
    assert sent is None and [q["content"] for q in q1] == ["second"] and q1[0]["via"] == "dev1"
    q2, _ = await mgr.queue_add(cid, "third", effort="low")
    assert [q["content"] for q in q2] == ["second", "third"] and q2[1]["effort"] == "low"
    # Stored on disk, and every reader of the stream heard about it.
    assert [q["content"] for q in ChatStore(store.dir).get(cid)["queue"]] == ["second", "third"]
    comp.release()
    got = await events
    kinds = [e["type"] for e in got]
    assert kinds[0] == "snapshot" and kinds[-1] == "done"
    queue_events = [e for e in got if e["type"] == "queue"]
    assert [[q["content"] for q in e["queue"]] for e in queue_events] == [["second"], ["second", "third"]]
    done = got[-1]
    assert [q["content"] for q in done["queue"]] == ["third"]  # "second" went out
    assert set(done["next"]) == {"messageId", "assistantId"}
    # The rest follows by itself, each after the reply before it.
    assert await comp.started.get() == "second"
    comp.release()
    assert await comp.started.get() == "third"
    comp.release()
    await until_idle(mgr, cid)
    saved = store.get(cid)
    assert texts_of(saved) == [("user", "first"), ("assistant", "Reply to first"),
                               ("user", "second"), ("assistant", "Reply to second"),
                               ("user", "third"), ("assistant", "Reply to third")]
    assert saved["messages"][2]["via"] == "dev1"
    assert saved["effort"] == "low" and saved["messages"][5]["effort"] == "low"
    assert "queue" not in saved


async def test_snapshot_and_idle_carry_the_queue(store, make_manager):
    comp = GatedCompleter()
    comp.hold = True
    mgr = make_manager(store, comp)
    cid = store.create()["id"]
    await mgr.send(cid, "first")
    await comp.started.get()
    await mgr.queue_add(cid, "second")
    first = await mgr.stream(cid).__anext__()
    assert first["type"] == "snapshot" and [q["content"] for q in first["queue"]] == ["second"]
    await mgr.stop(cid)
    idle = await collect(mgr.stream(cid))
    assert idle[0]["type"] == "idle" and [q["content"] for q in idle[0]["queue"]] == ["second"]


async def test_stop_keeps_the_queue_waiting(store, make_manager):
    comp = GatedCompleter()
    comp.hold = True
    mgr = make_manager(store, comp)
    cid = store.create()["id"]
    await mgr.send(cid, "first")
    await comp.started.get()
    await mgr.queue_add(cid, "second")
    await mgr.stop(cid)
    await asyncio.sleep(0.05)
    saved = store.get(cid)
    assert saved["messages"][-1]["error"] == chats.STOPPED
    assert [q["content"] for q in saved["queue"]] == ["second"]
    assert comp.calls == ["first"]  # nothing went out by itself
    # While nothing runs, a new message joins the line instead of jumping it.
    queue, sent = await mgr.queue_add(cid, "third")
    assert sent is None and [q["content"] for q in queue] == ["second", "third"]
    # The next reply that finishes well sends the oldest one, and so on, each after the one
    # before it. (Waiting for each to start, not for a guessed while: between two replies the
    # next one is read from disk, which a busy Windows runner can take longer over.)
    comp.hold = False
    await mgr.regenerate(cid)
    assert [await asyncio.wait_for(comp.started.get(), 5) for _ in range(3)] == ["first", "second", "third"]
    await until_idle(mgr, cid)
    assert comp.calls == ["first", "first", "second", "third"] and "queue" not in store.get(cid)


async def test_send_now_stops_the_reply_and_sends_that_message(store, make_manager):
    comp = GatedCompleter()
    comp.hold = True
    mgr = make_manager(store, comp)
    cid = store.create()["id"]
    await mgr.send(cid, "first")
    await comp.started.get()
    await mgr.queue_add(cid, "second")
    q, _ = await mgr.queue_add(cid, "third")
    user, assistant_id = await mgr.queue_send_now(cid, q[1]["id"])
    assert user["content"] == "third"
    assert await comp.started.get() == "third"
    saved = store.get(cid)
    assert saved["messages"][1]["error"] == chats.STOPPED and saved["messages"][1]["content"] == "Reply to "
    assert [q["content"] for q in saved["queue"]] == ["second"]
    comp.release()
    assert await comp.started.get() == "second"  # the rest goes on as usual
    comp.release()
    await until_idle(mgr, cid)
    assert [m["content"] for m in store.get(cid)["messages"] if m["role"] == "user"] == ["first", "third", "second"]


async def test_send_now_while_idle_and_its_via(store, make_manager):
    comp = GatedCompleter()
    comp.hold = True
    mgr = make_manager(store, comp)
    cid = store.create()["id"]
    await mgr.send(cid, "first")
    await comp.started.get()
    q, _ = await mgr.queue_add(cid, "typed at the PC", via="pc")
    await mgr.stop(cid)
    comp.hold = False
    # Pressed on a phone: it goes out as sent from the phone.
    user, _ = await mgr.queue_send_now(cid, q[0]["id"], via="dev9")
    assert user["via"] == "dev9"
    await until_idle(mgr, cid)
    with pytest.raises(NotFound):
        await mgr.queue_send_now(cid, q[0]["id"])


async def test_send_now_puts_the_message_back_when_it_cant_go(store, make_manager):
    comp = GatedCompleter()
    comp.hold = True

    async def refuse(chat_id: str, item: dict) -> Any:
        raise UserError("The current model can't look at pictures.")

    mgr = make_manager(store, comp, sender=refuse)
    cid = store.create()["id"]
    await mgr.send(cid, "first")
    await comp.started.get()
    await mgr.queue_add(cid, "a")
    q, _ = await mgr.queue_add(cid, "b")
    with pytest.raises(UserError):
        await mgr.queue_send_now(cid, q[1]["id"])
    assert [x["content"] for x in store.get(cid)["queue"]] == ["a", "b"]


async def test_edit_remove_and_limits(store, make_manager):
    comp = GatedCompleter()
    comp.hold = True
    mgr = make_manager(store, comp)
    cid = store.create()["id"]
    await mgr.send(cid, "first")
    await comp.started.get()
    q, _ = await mgr.queue_add(cid, "draft", images=[PNG_URL])
    item = q[0]["id"]
    assert q[0]["images"] == [PNG_URL]
    q = await mgr.queue_edit(cid, item, "better text")
    assert q[0]["content"] == "better text" and q[0]["images"] == [PNG_URL]
    q = await mgr.queue_edit(cid, item, "")  # the picture alone is still a message
    assert q[0]["content"] == ""
    with pytest.raises(NotFound):
        await mgr.queue_edit(cid, "0123456789ab", "x")
    assert await mgr.queue_remove(cid, item) == []
    assert await mgr.queue_remove(cid, item) == []  # (twice is fine)
    with pytest.raises(UserError):
        await mgr.queue_add(cid, "   ")
    for i in range(MAX_QUEUE):
        await mgr.queue_add(cid, f"m{i}")
    with pytest.raises(UserError) as exc:
        await mgr.queue_add(cid, "one too many")
    assert exc.value.status == 409 and str(MAX_QUEUE) in exc.value.message
    first = store.get(cid)["queue"][0]["id"]
    with pytest.raises(UserError):
        await mgr.queue_edit(cid, first, "  ")  # text only: it can't become empty
    await mgr.stop(cid)


async def test_a_model_that_cant_load_drops_the_queue_with_a_notice(store, make_manager):
    comp = GatedCompleter()
    comp.hold = True
    fail = {"on": False}

    async def ensure_loaded() -> None:
        if fail["on"]:
            raise UserError("Gemma 3 4B couldn't load.")

    mgr = make_manager(store, comp, ensure_loaded=ensure_loaded)
    cid = store.create()["id"]
    await mgr.send(cid, "first")
    await comp.started.get()
    await mgr.queue_add(cid, "second")
    await mgr.queue_add(cid, "third")
    await mgr.stop(cid)
    fail["on"] = True
    await mgr.regenerate(cid)
    await until_idle(mgr, cid)
    saved = store.get(cid)
    last = saved["messages"][-1]
    assert last["error"] == "Gemma 3 4B couldn't load."
    assert last["notices"] == [chats.QUEUE_DROPPED.format(n=2)]
    assert "queue" not in saved


async def test_other_errors_keep_the_queue(store, make_manager):
    calls: list[str] = []

    async def broken(model_id: str, messages: list[dict], on_delta: Any, **_: Any) -> dict:
        calls.append(messages[-1]["content"])
        raise ConnectionError("gone")

    mgr = make_manager(store, broken)
    cid = store.create()["id"]
    store.update(cid, title="t")
    chat = store._attach(cid)
    chat["queue"] = [{"id": "aaaaaaaaaaaa", "content": "waiting", "createdAt": "2026-12-05T10:00:00.000Z"}]
    store.save(chat)
    store._detach(cid)
    await mgr.send(cid, "first")
    await until_idle(mgr, cid)
    saved = store.get(cid)
    assert saved["messages"][-1]["error"] == chats.CONNECTION_ERROR
    assert [q["content"] for q in saved["queue"]] == ["waiting"] and calls == ["first"]


async def test_waits_while_screen_control_runs(store, make_manager, monkeypatch):
    monkeypatch.setattr(chats, "QUEUE_RETRY_SECONDS", 0.01)
    comp = GatedCompleter()
    comp.hold = True
    blocked = {"on": False}
    mgr = make_manager(store, comp, blocked=lambda: blocked["on"])
    cid = store.create()["id"]
    await mgr.send(cid, "first")
    await comp.started.get()
    await mgr.queue_add(cid, "second")
    blocked["on"] = True
    comp.release()
    await until_idle(mgr, cid)
    await asyncio.sleep(0.05)
    assert comp.calls == ["first"] and [q["content"] for q in store.get(cid)["queue"]] == ["second"]
    blocked["on"] = False
    assert await asyncio.wait_for(comp.started.get(), 2) == "second"
    comp.release()
    await until_idle(mgr, cid)
    assert "queue" not in store.get(cid)


async def test_the_queue_survives_a_restart_without_sending(store, make_manager, tmp_path):
    comp = GatedCompleter()
    comp.hold = True
    mgr = make_manager(store, comp)
    cid = store.create()["id"]
    await mgr.send(cid, "first")
    await comp.started.get()
    await mgr.queue_add(cid, "second", images=[PNG_URL], via="dev1", effort="high")
    await mgr.shutdown()
    again = ChatStore(store.dir)
    saved = again.get(cid)
    assert saved["messages"][-1]["error"] == chats.INTERRUPTED
    assert saved["queue"][0]["content"] == "second" and saved["queue"][0]["images"] == [PNG_URL]
    assert saved["queue"][0]["via"] == "dev1" and saved["queue"][0]["effort"] == "high"
    comp2 = GatedCompleter()
    make_manager(again, comp2)
    await asyncio.sleep(0.05)
    assert comp2.calls == []


async def test_deleting_the_chat_drops_its_queue(store, make_manager):
    comp = GatedCompleter()
    comp.hold = True
    mgr = make_manager(store, comp)
    cid = store.create()["id"]
    await mgr.send(cid, "first")
    await comp.started.get()
    await mgr.queue_add(cid, "second")
    store.delete(cid)
    await until_idle(mgr, cid)
    await asyncio.sleep(0.05)
    assert comp.calls == ["first"]
    with pytest.raises(NotFound):
        await mgr.queue_add(cid, "third")


async def test_a_bad_stored_queue_is_cleaned(store):
    cid = store.create()["id"]
    path = store._path(cid)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["queue"] = ["x", {"id": "../bad", "content": "a"}, {"id": "bbbbbbbbbbbb", "content": 5},
                    {"id": "cccccccccccc", "content": "ok", "images": ["data:x", 3], "effort": "nope"},
                    {"id": "cccccccccccc", "content": "same id"}, {"id": "dddddddddddd", "content": "  "}]
    path.write_text(json.dumps(raw), encoding="utf-8")
    again = ChatStore(store.dir)
    # (Read once: an entry stored without a time gets the time it is read, so two reads a
    # millisecond apart differ.)
    queue = again.get(cid)["queue"]
    assert queue == [{"id": "cccccccccccc", "content": "ok", "images": ["data:x"], "createdAt": queue[0]["createdAt"]}]


async def test_send_now_is_busy_while_another_send_now_runs(store, make_manager):
    comp = GatedCompleter()
    mgr = make_manager(store, comp)
    cid = store.create()["id"]
    mgr._sending_now.add(cid)
    with pytest.raises(Busy):
        await mgr.queue_send_now(cid, "aaaaaaaaaaaa")
    mgr._sending_now.discard(cid)


# ---------------------------------------------------------------------------
# The routes (FakeBackend)
# ---------------------------------------------------------------------------

@pytest.fixture
async def gw(tmp_path):
    backend = FakeBackend()
    web_dir = tmp_path / "web"
    (web_dir / "assets").mkdir(parents=True)
    (web_dir / "index.html").write_text("<!doctype html><title>Architect</title>", encoding="utf-8")
    app = create_app(backend, port=8686, devices_path=tmp_path / "devices.json", web_dir=web_dir, version="2.0.0")
    client = TestClient(TestServer(app), cookie_jar=aiohttp.DummyCookieJar())
    await client.start_server()
    yield client, backend
    await client.close()
    await backend.shutdown()


def _local(c: TestClient) -> dict[str, str]:
    return {"Origin": f"http://127.0.0.1:{c.port}"}


async def test_routes(gw):
    client, backend = gw
    h = _local(client)
    cid = (await (await client.post("/api/chats", json={}, headers=h)).json())["id"]
    base = f"/api/chats/{cid}/queue"
    # Nothing runs and nothing waits: sent at once.
    r = await client.post(base, json={"content": "hi"}, headers=h)
    assert r.status == 200, await r.text()
    body = await r.json()
    assert body["queue"] == [] and body["sent"]["message"]["content"] == "hi" and body["sent"]["assistantId"]
    backend.hold_generation()
    await client.post(f"/api/chats/{cid}/send", json={"content": "long one"}, headers=h)
    r = await client.post(base, json={"content": "next", "effort": "low"}, headers=h)
    body = await r.json()
    assert "sent" not in body and [q["content"] for q in body["queue"]] == ["next"]
    item = body["queue"][0]["id"]
    assert backend.calls[-1][0] == "queue_message" and body["queue"][0]["effort"] == "low"
    r = await client.patch(f"{base}/{item}", json={"content": "edited"}, headers=h)
    assert (await r.json())["queue"][0]["content"] == "edited"
    assert (await client.patch(f"{base}/{item}", json={"content": 5}, headers=h)).status == 400
    assert (await client.patch(f"{base}/0123456789ab", json={"content": "x"}, headers=h)).status == 404
    assert (await client.patch(f"{base}/..%2Fx", json={"content": "x"}, headers=h)).status == 404
    assert (await client.post(base, json={"content": ""}, headers=h)).status == 400
    assert (await client.post(base, json={"content": "x", "effort": "max"}, headers=h)).status == 400
    r = await client.post(f"{base}/{item}/send", json={}, headers=h)
    assert r.status == 200, await r.text()
    body = await r.json()
    assert body["message"]["content"] == "edited" and body["assistantId"]
    r = await client.post(base, json={"content": "later"}, headers=h)
    item = (await r.json())["queue"][0]["id"]
    r = await client.delete(f"{base}/{item}", json={}, headers=h)
    assert r.status == 200, await r.text()
    assert (await r.json())["queue"] == []
    backend.release_generation()


async def test_a_paired_device_may_queue(gw):
    client, backend = gw
    h = _local(client)
    code = (await (await client.post("/api/devices/pair-code", json={}, headers=h)).json())["code"]
    ts = "my-pc.tail1234.ts.net"
    dev = {"Host": ts, "X-Forwarded-For": "100.101.102.103", "X-Forwarded-Host": ts, "X-Forwarded-Proto": "https"}
    r = await client.post("/api/pair", json={"code": code, "name": "Alex's iPhone", "kind": "app"}, headers=dev)
    assert r.status == 200, await r.text()
    token = (await r.json())["token"]
    dh = {**dev, "Authorization": f"Bearer {token}"}
    cid = (await (await client.post("/api/chats", json={}, headers=h)).json())["id"]
    backend.hold_generation()
    await client.post(f"/api/chats/{cid}/send", json={"content": "long one"}, headers=h)
    r = await client.post(f"/api/chats/{cid}/queue", json={"content": "from the phone"}, headers=dh)
    assert r.status == 200, await r.text()
    q = (await r.json())["queue"]
    device_id = q[0]["via"]
    assert device_id and device_id != "pc"
    r = await client.post(f"/api/chats/{cid}/queue/{q[0]['id']}/send", json={}, headers=dh)
    assert r.status == 200
    assert (await r.json())["message"]["via"] == device_id
    backend.release_generation()


# ---------------------------------------------------------------------------
# Handing a waiting message over (review findings)
# ---------------------------------------------------------------------------

async def test_a_waiting_message_survives_a_failed_save_while_it_is_sent(store, make_manager, monkeypatch):
    """The message leaves the queue in the same save that adds it to the chat: when that save
    fails (disk full, a file held open on Windows) it is still waiting, in memory and on disk."""
    comp = GatedCompleter()
    comp.hold = True
    mgr = make_manager(store, comp)
    cid = store.create()["id"]
    await mgr.send(cid, "first")
    await comp.started.get()
    await mgr.queue_add(cid, "a")
    real = store._save_checked_async

    async def full_disk(chat: dict) -> Any:
        if any(m.get("content") == "a" for m in chat["messages"]):
            raise OSError(28, "No space left on device")
        return await real(chat)

    monkeypatch.setattr(store, "_save_checked_async", full_disk)
    comp.release()
    await until_idle(mgr, cid)
    await asyncio.sleep(0.05)
    for chat in (store.get(cid), ChatStore(store.dir).get(cid)):
        assert [q["content"] for q in chat["queue"]] == ["a"]
        assert texts_of(chat) == [("user", "first"), ("assistant", "Reply to first")]


async def test_a_message_lined_up_during_the_hand_over_waits_behind_it(store, make_manager):
    comp = GatedCompleter()
    comp.hold = True
    handing = asyncio.Event()
    go_on = asyncio.Event()
    mgr: ChatManager

    async def slow(chat_id: str, item: dict) -> Any:
        handing.set()
        await go_on.wait()
        return await mgr.send(chat_id, item["content"], via=item.get("via", ""))

    mgr = make_manager(store, comp, sender=slow)
    cid = store.create()["id"]
    await mgr.send(cid, "first")
    await comp.started.get()
    await mgr.queue_add(cid, "A")
    comp.release()
    await asyncio.wait_for(handing.wait(), 5)
    # "A" is being handed over: nothing runs, but a new message waits behind it, and a plain send
    # from another device is told to wait.
    queue, sent = await mgr.queue_add(cid, "B", via="dev1")
    assert sent is None and [q["content"] for q in queue] == ["A", "B"]
    with pytest.raises(Busy):
        await mgr.send(cid, "C")
    go_on.set()
    assert await comp.started.get() == "A"
    comp.release()
    assert await comp.started.get() == "B"
    comp.release()
    await until_idle(mgr, cid)
    assert [t for r, t in texts_of(store.get(cid)) if r == "user"] == ["first", "A", "B"]


async def test_an_edit_makes_the_message_the_editors(store, make_manager):
    """Text changed on a phone never goes out with the PC's rights (and the other way round)."""
    comp = GatedCompleter()
    comp.hold = True
    mgr = make_manager(store, comp)
    cid = store.create()["id"]
    await mgr.send(cid, "first")
    await comp.started.get()
    q, _ = await mgr.queue_add(cid, "typed at the PC", via="pc")
    item = q[0]["id"]
    q = await mgr.queue_edit(cid, item, "changed on the phone", via="dev1")
    assert q[0]["via"] == "dev1"
    q = await mgr.queue_edit(cid, item, "changed at the PC again", via="pc")
    assert q[0]["via"] == "pc"
    q = await mgr.queue_edit(cid, item, "no change of author")
    assert q[0]["via"] == "pc"
    comp.hold = False
    comp.release()
    assert await asyncio.wait_for(comp.started.get(), 5) == "no change of author"
    await until_idle(mgr, cid)
    assert store.get(cid)["messages"][2]["via"] == "pc"
