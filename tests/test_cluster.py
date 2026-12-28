"""Machines (architect.cluster): pairing with a code, the signed machines API, the sealed RPC
tunnel, searching the network, machines.json, and when a model runs across the machines."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import socket
import stat
import sys
import time
from pathlib import Path
from typing import Any, Optional

import pytest

from architect import cluster as c
from architect.schema import UserError

TAG = "b12939"
HW_MAC = {"os": "darwin", "ramBytes": 64 << 30,
          "gpus": [{"vendor": "apple", "name": "Apple M5 Pro", "vramBytes": 48 << 30, "integrated": True}]}


# ---------------------------------------------------------------------------
# The numbers
# ---------------------------------------------------------------------------


def _pi_times_2_to(bits: int) -> int:
    """floor(pi * 2**bits), with integers only (Machin's formula and guard bits)."""
    guard = 64
    one = 1 << (bits + guard)

    def arctan_inv(x: int) -> int:
        total = term = one // x
        x2, n, sign = x * x, 1, 1
        while term:
            term //= x2
            n += 2
            sign = -sign
            total += sign * (term // n)
        return total

    return (4 * (4 * arctan_inv(5) - arctan_inv(239))) >> guard


def _probably_prime(n: int, rounds: int) -> bool:
    import random

    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    rng = random.Random(14)
    for _ in range(rounds):
        x = pow(rng.randrange(2, n - 2), d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def test_the_group_is_rfc_3526_group_14() -> None:
    """The prime is the RFC's formula, and 2 generates its subgroup of prime order Q (SPAKE2 works
    in that subgroup)."""
    rfc = 2**2048 - 2**1984 - 1 + 2**64 * (_pi_times_2_to(1918) + 124476)
    assert rfc == c.DH_P
    assert c.DH_P % 8 == 7 and pow(c.DH_G, c.DH_Q, c.DH_P) == 1
    assert _probably_prime(c.DH_Q, 6)
    assert c.SPAKE_M != c.SPAKE_N and c.in_group(c.SPAKE_M) and c.in_group(c.SPAKE_N)


def test_spake2_gives_both_machines_the_same_key_only_with_the_same_code() -> None:
    w = c.code_scalar("482913")
    x, t = c.spake_half(w, c.SPAKE_M)
    y, s = c.spake_half(w, c.SPAKE_N)
    assert c.spake_shared(x, w, s, c.SPAKE_N) == c.spake_shared(y, w, t, c.SPAKE_M)
    wrong = c.code_scalar("482914")
    assert c.spake_shared(x, wrong, s, c.SPAKE_N) != c.spake_shared(y, w, t, c.SPAKE_M)
    assert c.in_group(t) and c.in_group(s)
    non_residue = next(v for v in range(3, 100) if pow(v, c.DH_Q, c.DH_P) != 1)
    for bad in (0, 1, c.DH_P - 1, c.DH_P, c.DH_P + 4, -4, non_residue, "4"):
        assert not c.in_group(bad), bad
        with pytest.raises(ValueError):
            c.spake_shared(x, w, bad, c.SPAKE_N)  # type: ignore[arg-type]


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


USER, HELPER = "1" * 32, "2" * 32


def attempt(window: c.PairingWindow, code: str) -> dict[str, Any]:
    """What the machine where ``code`` was typed sends (and keeps)."""
    offer = window.offer()
    assert offer is not None
    w = c.code_scalar(code)
    x, t = c.spake_half(w, c.SPAKE_M)
    shared = c.spake_shared(x, w, c.hex_to_int(offer["B"]), c.SPAKE_N)
    transcript = c.pair_transcript(USER, HELPER, c.int_to_hex(t), offer["B"])
    confirm, secret = c.pair_keys(shared, w, transcript)
    return {"session": offer["session"], "a_hex": c.int_to_hex(t), "given": c.proof(confirm, "user", transcript),
            "confirm": confirm, "secret": secret, "transcript": transcript}


def accept(window: c.PairingWindow, sent: dict[str, Any]) -> tuple[bytes, str]:
    return window.accept(session=sent["session"], a_hex=sent["a_hex"], given=sent["given"], user_id=USER,
                         my_id=HELPER, my_name="Mac mini")


def test_the_right_code_pairs_once_and_both_machines_keep_the_same_key() -> None:
    window = c.PairingWindow()
    code = window.open()
    assert len(code) == 6 and code.isdigit() and c.format_code(code) == f"{code[:3]} {code[3:]}"
    sent = attempt(window, code)
    kept, helper_proof = accept(window, sent)
    assert kept == sent["secret"] and len(kept) == 32
    assert c.proof_ok(sent["confirm"], "helper", sent["transcript"], helper_proof)
    assert not window.active()  # a code works once
    with pytest.raises(c.PairError) as e:
        accept(window, sent)
    assert e.value.status == 409 and "isn't showing a pairing code" in e.value.message


def test_five_wrong_codes_close_the_window() -> None:
    window = c.PairingWindow()
    code = window.open()
    wrong = f"{(int(code) + 1) % 10**6:06d}"
    for left in (4, 3, 2, 1):
        with pytest.raises(c.PairError) as e:
            accept(window, attempt(window, wrong))
        assert e.value.left == left and "isn't right" in e.value.message and window.active()
    with pytest.raises(c.PairError) as e:
        accept(window, attempt(window, wrong))
    assert e.value.left == 0 and "Too many wrong codes" in e.value.message
    assert not window.active() and window.offer() is None


def test_a_pairing_code_lasts_ten_minutes() -> None:
    clock = Clock()
    window = c.PairingWindow(clock=clock)
    window.open()
    clock.t += c.PAIR_SECONDS - 1
    assert window.active() and window.seconds_left() == 1
    clock.t += 1
    assert not window.active() and window.seconds_left() == 0 and window.offer() is None


def test_something_that_is_not_a_spake2_half_is_refused_without_costing_a_try() -> None:
    window = c.PairingWindow()
    window.open()
    sent = attempt(window, "000000")
    for bad in ("1", c.int_to_hex(c.DH_P - 1), "zz", "", None):
        with pytest.raises(c.PairError) as e:
            accept(window, {**sent, "a_hex": bad})
        assert e.value.status == 400
    assert window.failures == 0 and window.active()


def test_a_repeated_nonce_is_refused_until_it_is_long_forgotten() -> None:
    cache = c.NonceCache(limit=3)
    assert cache.fresh("a", 0.0) and not cache.fresh("a", 1.0)
    assert cache.fresh("a", 2 * c.SIGN_WINDOW + 1.0)
    for n in "bcde":
        assert cache.fresh(n, 2 * c.SIGN_WINDOW + 2.0)
    assert len(cache._seen) <= 4


# ---------------------------------------------------------------------------
# The sealed tunnel
# ---------------------------------------------------------------------------


async def test_the_tunnel_seals_every_chunk_and_notices_any_change() -> None:
    secret = os.urandom(32)
    send, _ = c.tunnel_sealers(secret, b"n1|n2|helper|user")
    recv, _ = c.tunnel_sealers(secret, b"n1|n2|helper|user")
    chunks = [b"x", os.urandom(1000), os.urandom(c.RELAY_CHUNK)]
    sealed = [send.seal(ch) for ch in chunks]
    assert chunks[1] not in sealed[1]  # encrypted
    reader = asyncio.StreamReader(limit=c.TUNNEL_BUFFER)
    for blob in sealed:
        reader.feed_data(blob)
    reader.feed_eof()
    assert [await recv.read(reader) for _ in range(4)] == [*chunks, b""]

    def opened(blobs: list[bytes]) -> tuple[c.Sealer, asyncio.StreamReader]:
        r = c.tunnel_sealers(secret, b"n1|n2|helper|user")[0]
        reader = asyncio.StreamReader(limit=c.TUNNEL_BUFFER)
        for b in blobs:
            reader.feed_data(b)
        reader.feed_eof()
        return r, reader

    changed = bytearray(sealed[1])
    changed[-1] ^= 1
    for blobs in ([sealed[0], bytes(changed)],  # a changed byte
                  [sealed[1]],  # one dropped
                  [sealed[0], sealed[0]],  # one repeated
                  [sealed[0], sealed[1][:50]]):  # cut short
        r, reader = opened(blobs)
        with pytest.raises(ValueError):
            for _ in blobs:
                await r.read(reader)
    # Keys differ from tunnel to tunnel (fresh nonces), and from direction to direction.
    a, b = c.tunnel_sealers(secret, b"n1|n2|helper|user")
    other, _ = c.tunnel_sealers(secret, b"n3|n4|helper|user")
    assert len({a.enc_key, b.enc_key, other.enc_key, a.mac_key, b.mac_key}) == 5


# ---------------------------------------------------------------------------
# What people type, what the network says, machines.json
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("text", "expected"), [
    ("192.168.1.20", ("192.168.1.20", 8688)),
    ("  mac-mini.local ", ("mac-mini.local", 8688)),
    ("mac-mini.local:9000", ("mac-mini.local", 9000)),
    ("http://192.168.1.20:8688/", ("192.168.1.20", 8688)),
    ("[fe80::1]:8690", ("fe80::1", 8690)),
    ("fe80::1", ("fe80::1", 8688)),
])
def test_addresses_people_type(text: str, expected: tuple[str, int]) -> None:
    assert c.parse_address(text) == expected


@pytest.mark.parametrize("text", ["", "   ", "mac mini", "me@mac-mini", "mac-mini:99999", "mac-mini:x",
                                  "[fe80::1", "bad_host!", None, 5])
def test_addresses_that_cannot_be_used(text: Any) -> None:
    with pytest.raises(UserError):
        c.parse_address(text)


def test_codes_people_type() -> None:
    assert c.code_digits("482 913") == c.code_digits("482-913") == c.code_digits("482913") == "482913"
    for bad in ("48291", "4829134", "", None, "٤٨٢٩١٣"):
        assert c.code_digits(bad) == ""


def test_where_a_search_is_sent() -> None:
    assert c.broadcast_addresses(["192.168.1.20", "169.254.3.4", "127.0.0.1", "bogus", "10.0.0.5", "192.168.1.9"]) \
        == ["255.255.255.255", "192.168.1.255", "169.254.255.255", "10.0.0.255"]


def test_answers_to_a_search() -> None:
    good = {"architect": c.PROTOCOL, "id": "3" * 32, "name": " Mac\nmini ", "os": "macos", "port": 8688,
            "pairing": True, "version": "0.2.0"}
    assert c.parse_answer(json.dumps(good).encode(), "192.168.1.20") == {
        "id": "3" * 32, "name": "Mac mini", "os": "macos", "version": "0.2.0", "address": "192.168.1.20",
        "port": 8688, "pairing": True}
    for bad in ({**good, "architect": 99}, {**good, "id": "nope"}, {**good, "port": 0}, {**good, "port": "8688"}):
        assert c.parse_answer(json.dumps(bad).encode(), "192.168.1.20") is None
    assert c.parse_answer(b"\xff garbage", "192.168.1.20") is None


def test_machines_json_keeps_the_keys_and_a_broken_one_is_set_aside(tmp_path: Path) -> None:
    path = tmp_path / "machines.json"
    store = c.Store(path)
    store.load()
    assert c._is_id(store.id) and path.exists()
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600  # (it holds keys)
    store.helpers["4" * 32] = c.Helper(id="4" * 32, name="Mac mini", address="192.168.1.20", port=8688,
                                       secret=b"k" * 32, os="macos")
    store.users["5" * 32] = c.User(id="5" * 32, name="Gaming PC", secret=b"u" * 32, os="windows")
    store.save()
    again = c.Store(path)
    again.load()
    assert again.id == store.id and again.helpers == store.helpers and again.users == store.users

    data = json.loads(path.read_text(encoding="utf-8"))
    data["helpers"]["not-an-id"] = data["helpers"]["4" * 32]
    data["helpers"]["6" * 32] = {"name": "x", "address": "y", "secret": "c2hvcnQ="}  # (a short key)
    data["users"]["7" * 32] = "nonsense"
    path.write_text(json.dumps(data), encoding="utf-8")
    again.load()
    assert set(again.helpers) == {"4" * 32} and set(again.users) == {"5" * 32}

    path.write_text("{ not json", encoding="utf-8")
    broken = c.Store(path)
    broken.load()
    assert broken.helpers == {} and c._is_id(broken.id)
    assert (tmp_path / "machines.json.broken").read_text(encoding="utf-8") == "{ not json"


def test_what_a_machine_can_lend() -> None:
    assert c.model_memory(HW_MAC) == {"bytes": 48 << 30, "kind": "apple", "label": "Apple M5 Pro"}
    pc = {"ramBytes": 32 << 30, "gpus": [
        {"vendor": "nvidia", "name": "NVIDIA GeForce RTX 4060", "vramBytes": 8 << 30},
        {"vendor": "amd", "name": "AMD Radeon(TM) Graphics", "vramBytes": 512 << 20, "integrated": True}]}
    assert c.model_memory(pc) == {"bytes": 8 << 30, "kind": "gpu", "label": "NVIDIA GeForce RTX 4060"}
    assert c.model_memory({"ramBytes": 16 << 30, "gpus": []})["bytes"] == int((16 << 30) * 0.7)
    assert c.model_memory(None)["bytes"] == 0  # type: ignore[arg-type]
    # "Lend this computer's memory too": the graphics card and 70% of the memory.
    assert c.model_memory(pc, with_ram=True) == {"bytes": (8 << 30) + int((32 << 30) * 0.7), "kind": "gpu+ram",
                                                 "label": "NVIDIA GeForce RTX 4060 + memory"}
    assert c.model_memory(HW_MAC, with_ram=True)["kind"] == "apple"  # (a Mac's GPU already uses its memory)


HW_PC = {"os": "win32", "ramBytes": 32 << 30, "gpus": [
    {"vendor": "nvidia", "name": "NVIDIA GeForce RTX 4060", "vramBytes": 8 << 30},
    {"vendor": "amd", "name": "AMD Radeon(TM) Graphics", "vramBytes": 512 << 20, "integrated": True}]}


def test_a_pc_lends_its_memory_too_only_when_asked_and_only_with_an_nvidia_card(tmp_path: Path) -> None:
    settings: dict[str, Any] = {"lendMachine": True, "lendMemory": False}
    backend, hw = ["cuda"], [HW_PC]
    hooks = c.EngineHooks(tag=lambda: TAG, backend=lambda: backend[0], rpc_folder=lambda tag: None,
                          want_build=lambda tag: None, installing=lambda: None)
    pc = c.Cluster(tmp_path / "machines.json", data_dir=tmp_path, version="0.2.0", hardware=lambda: hw[0],
                   engine=hooks, settings=lambda: settings, host="127.0.0.1")
    assert pc.nvidia_cards() == 1 and pc.rpc_devices() == []  # (rpc-server's own choice: the card)
    assert pc.lent_memory()["bytes"] == 8 << 30
    settings["lendMemory"] = True
    assert pc.rpc_devices() == ["CUDA0", "CPU"]
    assert pc.lent_memory() == {"bytes": (8 << 30) + int((32 << 30) * 0.7), "kind": "gpu+ram",
                                "label": "NVIDIA GeForce RTX 4060 + memory", "ramBytes": 32 << 30}
    two = dict(HW_PC, gpus=[*HW_PC["gpus"], {"vendor": "nvidia", "name": "NVIDIA GeForce RTX 3060",
                                              "vramBytes": 12 << 30}])
    hw[0] = two
    assert pc.rpc_devices() == ["CUDA0", "CUDA1", "CPU"]
    backend[0] = "vulkan"  # (only llama.cpp's CUDA build is asked for both)
    assert pc.rpc_devices() == [] and pc.nvidia_cards() == 0
    backend[0], hw[0] = "metal", HW_MAC
    assert pc.rpc_devices() == [] and pc.lent_memory()["kind"] == "apple"


RECORDING_RPC_SERVER = '''
import json, os, socket, sys
args = sys.argv[1:]
with open(os.environ["RPC_ARGS_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps(args) + "\\n")
if "--device" in args and os.environ.get("RPC_KNOWS_DEVICE") != "1":
    sys.exit("error: unknown argument: --device")
srv = socket.socket()
srv.bind((args[args.index("-H") + 1], int(args[args.index("-p") + 1])))
srv.listen(4)
print("listening", flush=True)
while True:
    srv.accept()[0].close()
'''


@pytest.mark.skipif(sys.platform == "win32", reason="the fake rpc-server is a Python script "
                    "(tools/e2e_real.py starts the real one on Windows)")
@pytest.mark.parametrize("knows_device", [True, False])
async def test_rpc_server_offers_the_card_and_the_memory_or_falls_back(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knows_device: bool) -> None:
    program = tmp_path / "rpc-server"
    program.write_text(f"#!{sys.executable}\n{RECORDING_RPC_SERVER}", encoding="utf-8")
    program.chmod(0o755)
    log = tmp_path / "args.jsonl"
    monkeypatch.setenv("RPC_ARGS_LOG", str(log))
    monkeypatch.setenv("RPC_KNOWS_DEVICE", "1" if knows_device else "0")
    rpc = c.RpcServer(tmp_path / "cache")
    try:
        port = await rpc.ensure(program, ["CUDA0", "CPU"])
        assert port and rpc.running() and rpc.devices == ["CUDA0", "CPU"]
        runs = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        assert runs[0][-3:] == ["--device", "CUDA0,CPU", "-c"]
        assert len(runs) == (1 if knows_device else 2)  # an older build: the plain command line
        assert runs[-1][:2] == ["-H", "127.0.0.1"]
        assert await rpc.ensure(program, ["CUDA0", "CPU"]) == port  # (kept running)
        await rpc.ensure(program)  # switched off: rpc-server's own choice again
        assert "--device" not in json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    finally:
        await rpc.stop()


# ---------------------------------------------------------------------------
# Machines talking to each other (on 127.0.0.1)
# ---------------------------------------------------------------------------

SHIFT = bytes((i + 1) % 256 for i in range(256))
FAKE_RPC_SERVER = '''
import socket, sys, threading
args = sys.argv[1:]
host, port = args[args.index("-H") + 1], int(args[args.index("-p") + 1])
if host != "127.0.0.1":
    sys.exit("rpc-server must never listen on the network")
SHIFT = bytes((i + 1) % 256 for i in range(256))
srv = socket.socket()
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind((host, port))
srv.listen(4)
print("fake rpc-server listening", flush=True)

def serve(conn):
    with conn:
        while True:
            data = conn.recv(65536)
            if not data:
                break
            conn.sendall(data.translate(SHIFT))

while True:
    conn, _ = srv.accept()
    threading.Thread(target=serve, args=(conn,), daemon=True).start()
'''


def fake_rpc_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "llama-b12939-rpc"
    folder.mkdir()
    program = folder / "rpc-server"
    program.write_text(f"#!{sys.executable}\n{FAKE_RPC_SERVER}", encoding="utf-8")
    program.chmod(0o755)
    return folder


def two_free_ports() -> int:
    """A port p where p (the machines API) and p + 1 (the tunnel) are both free."""
    for _ in range(100):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port >= 65535:
            continue
        try:
            with socket.socket() as s:
                s.bind(("127.0.0.1", port + 1))
        except OSError:
            continue
        return port
    raise RuntimeError("no two free ports")


class Machine:
    """One Architect's machines side, with a fake llama.cpp."""

    def __init__(self, root: Path, name: str, *, lend: bool = False, rpc_folder: Optional[Path] = None,
                 port: Optional[int] = None):
        self.settings: dict[str, Any] = {"lendMachine": lend, "machineName": name}
        self.tag = TAG
        self.rpc_folder = rpc_folder
        self.wanted: list[str] = []
        self.changes = 0
        hooks = c.EngineHooks(tag=lambda: self.tag, backend=lambda: "metal",
                              rpc_folder=lambda tag: self.rpc_folder if tag == self.tag else None,
                              want_build=self.wanted.append, installing=lambda: None)
        port = port or two_free_ports()
        self.cluster = c.Cluster(root / name / "machines.json", data_dir=root / name, version="0.2.0",
                                 hardware=lambda: HW_MAC, engine=hooks, settings=lambda: self.settings,
                                 on_change=self._changed, port=port, host="127.0.0.1", discover_port=port)
        self.cluster.poll_seconds = 3600.0  # (the tests poll when they want to)

    def _changed(self) -> None:
        self.changes += 1

    @property
    def id(self) -> str:
        return self.cluster.store.id

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.cluster.port}"


@pytest.fixture
async def machine(tmp_path: Path):
    made: list[Machine] = []

    async def make(name: str, **kw: Any) -> Machine:
        m = Machine(tmp_path, name, **kw)
        await m.cluster.start()
        made.append(m)
        return m

    yield make
    for m in made:
        await m.cluster.stop()


async def pair(user: Machine, helper: Machine) -> dict[str, Any]:
    code = (await helper.cluster.open_pairing())["code"]
    return await user.cluster.add(helper.address, code)


async def wait_for(cond: Any, timeout: float = 10.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        v = cond()
        if v:
            return v
        await asyncio.sleep(0.02)
    raise AssertionError("timed out")


async def test_two_machines_pair_with_the_code_shown_on_the_lending_one(machine) -> None:
    mac = await machine("Mac mini", lend=True)
    pc = await machine("Gaming PC")
    with pytest.raises(UserError) as e:
        await pc.cluster.add(mac.address, "123456")
    assert "isn't showing a pairing code" in e.value.message

    code = (await mac.cluster.open_pairing())["code"]
    assert mac.cluster.summary()["pairing"] is True
    wrong = f"{(int(code.replace(' ', '')) + 1) % 10**6:06d}"
    with pytest.raises(UserError) as e:
        await pc.cluster.add(mac.address, wrong)
    assert "isn't right" in e.value.message and mac.cluster.window.failures == 1

    view = await pc.cluster.add(mac.address, code)
    assert view["name"] == "Mac mini" and view["online"] and view["memory"]["bytes"] == 48 << 30
    assert not mac.cluster.window.active()
    helper, user = pc.cluster.store.helpers[mac.id], mac.cluster.store.users[pc.id]
    assert helper.secret == user.secret and user.name == "Gaming PC" and pc.changes >= 1
    # Both remember it after a restart.
    assert pc.id in json.loads((pc.cluster.store.path.parent.parent / "Mac mini" / "machines.json")
                               .read_text(encoding="utf-8"))["users"]
    # A new name travels with the next "how are you?".
    pc.settings["machineName"] = "Studio PC"
    await pc.cluster.links[mac.id].poll()
    assert mac.cluster.store.users[pc.id].name == "Studio PC"
    # Pairing with itself, and with something that doesn't lend, is refused in plain words.
    with pytest.raises(UserError) as e:
        await mac.cluster.add(mac.address, "123456")
    assert e.value.message == c.MSG_SELF
    with pytest.raises(UserError) as e:
        await mac.cluster.add(pc.address, "123456")
    assert "couldn't reach" in e.value.message  # (the PC doesn't lend: nothing listens there)


async def test_the_machines_api_refuses_unsigned_changed_old_and_repeated_requests(machine) -> None:
    import aiohttp

    mac = await machine("Mac mini", lend=True)
    pc = await machine("Gaming PC")
    await pair(pc, mac)
    helper = pc.cluster.store.helpers[mac.id]
    session = pc.cluster.session()
    info = await c.signed_call(session, helper, pc.id, "/cluster/status", {"tag": TAG})
    assert info["lend"] is True and info["engine"]["readyTag"] == "" and set(mac.wanted) == {TAG}

    with pytest.raises(c.PeerError) as e:
        await c.signed_call(session, dataclasses.replace(helper, secret=b"x" * 32), pc.id, "/cluster/status", {})
    assert e.value.status == 401
    with pytest.raises(c.PeerError) as e:
        await c.signed_call(session, helper, "8" * 32, "/cluster/status", {})
    assert e.value.status == 401

    url = f"http://{mac.address}/cluster/status"

    def signed(stamp: int, nonce: str, body: bytes = b"{}") -> dict[str, str]:
        return {"Content-Type": "application/json", "X-Architect-Id": pc.id, "X-Architect-Time": str(stamp),
                "X-Architect-Nonce": nonce,
                "X-Architect-Proof": c.sign_request(helper.secret, "POST", "/cluster/status", str(stamp), nonce, body)}

    now = int(time.time())
    headers = signed(now, "ab" * 12)
    async with session.post(url, data=b"{}", headers=headers, timeout=aiohttp.ClientTimeout(total=5)) as r:
        assert r.status == 200
    async with session.post(url, data=b"{}", headers=headers, timeout=aiohttp.ClientTimeout(total=5)) as r:
        assert r.status == 401  # the same request again
    async with session.post(url, data=b'{"tag":"b1"}', headers=signed(now, "cd" * 12),
                            timeout=aiohttp.ClientTimeout(total=5)) as r:
        assert r.status == 401  # another body under that signature
    async with session.post(url, data=b"{}", headers=signed(now - c.SIGN_WINDOW - 5, "ef" * 12),
                            timeout=aiohttp.ClientTimeout(total=5)) as r:
        assert r.status == 401  # too old


@pytest.mark.skipif(sys.platform == "win32", reason="the fake rpc-server is a Python script")
async def test_a_model_reaches_the_other_machine_through_the_sealed_tunnel(machine, tmp_path: Path) -> None:
    mac = await machine("Mac mini", lend=True, rpc_folder=fake_rpc_folder(tmp_path))
    pc = await machine("Gaming PC")
    view = await pair(pc, mac)
    assert view["state"] == "ready", view
    link = pc.cluster.links[mac.id]
    assert pc.cluster.endpoints() == [f"127.0.0.1:{link.relay_port}"]
    assert pc.cluster.lent_bytes() == 48 << 30 and pc.cluster.summary()["ready"] == 1

    # llama-server talks to the relay as if it were rpc-server itself.
    reader, writer = await asyncio.open_connection("127.0.0.1", link.relay_port)
    payload = os.urandom(700_000)
    writer.write(payload)
    await writer.drain()
    assert await asyncio.wait_for(reader.readexactly(len(payload)), 20) == payload.translate(SHIFT)
    assert mac.cluster.used_by() == ["Gaming PC"] and mac.cluster.rpc.running()

    # While it works for the PC, the Mac is busy for any other machine.
    laptop = await machine("MacBook Air")
    await pair(laptop, mac)
    other = laptop.cluster.links[mac.id]
    assert other.view(TAG)["state"] == "busy" and not other.ready(TAG) and laptop.cluster.endpoints() == []
    with pytest.raises(c.PeerError) as e:
        await c.tunnel_open(laptop.cluster.store.helpers[mac.id], laptop.id, TAG)
    assert e.value.code == "busy"

    writer.close()
    await wait_for(lambda: not mac.cluster.used_by())
    await other.poll()
    assert other.view(TAG)["state"] == "ready"


async def test_only_programs_of_this_machines_own_user_may_use_a_relay(machine, monkeypatch) -> None:
    """A relay leads to the other machine's rpc-server, which has no password (and has had flaws
    one crafted request could use, CVE-2026-155920): a program of another user or a service on
    this machine is closed at once, before any tunnel is opened."""
    from architect.gateway import auth

    mac = await machine("Mac mini", lend=True)
    pc = await machine("Gaming PC")
    await pair(pc, mac)
    link = pc.cluster.links[mac.id]
    asked: list[tuple] = []
    monkeypatch.setattr(auth, "_same_user_peer", lambda *ends: asked.append(ends) or False)
    reader, writer = await asyncio.open_connection("127.0.0.1", link.relay_port)
    assert await asyncio.wait_for(reader.read(), 15) == b""
    client_port = writer.get_extra_info("sockname")[1]
    writer.close()
    assert [(str(a), p, str(b), q) for a, p, b, q in asked] == [("127.0.0.1", client_port, "127.0.0.1",
                                                                 link.relay_port)]
    assert link.tunnels == 0 and not link.tunnel_error and mac.cluster.used_by() == []


async def test_a_relay_goes_by_loopback_where_the_system_cant_tell(monkeypatch) -> None:
    """As the web app's local trust does (macOS before Architect could read its list of
    connections, or an API that fails): only a definite "another user" is refused."""
    from architect.gateway import auth

    class Writer:
        transport = object()

    def broken(transport: Any) -> Optional[bool]:
        raise OSError("the system won't say")

    for verdict, allowed in ((True, True), (None, True), (broken, True), (False, False)):
        check = verdict if callable(verdict) else (lambda transport, v=verdict: v)
        monkeypatch.setattr(auth, "connection_is_same_user", check)
        assert await c.local_program_is_ours(Writer()) is allowed, verdict  # type: ignore[arg-type]


async def test_strangers_cannot_open_the_tunnel(machine) -> None:
    mac = await machine("Mac mini", lend=True)
    pc = await machine("Gaming PC")
    await pair(pc, mac)
    real = pc.cluster.store.helpers[mac.id]
    for who, secret in (("9" * 32, real.secret), (pc.id, os.urandom(32))):
        with pytest.raises(c.PeerError) as e:
            await c.tunnel_open(dataclasses.replace(real, secret=secret), who, TAG)
        assert e.value.code == "unknown"
    # Something that isn't the tunnel's handshake is simply closed.
    reader, writer = await asyncio.open_connection("127.0.0.1", mac.cluster.port + c.TUNNEL_OFFSET)
    writer.write(b"GET / HTTP/1.1\r\n\r\n")
    await writer.drain()
    assert await asyncio.wait_for(reader.read(), 15) == b""
    writer.close()


async def test_lending_switched_off_means_no_tunnel_and_no_answers(machine) -> None:
    mac = await machine("Mac mini", lend=True)
    pc = await machine("Gaming PC")
    await pair(pc, mac)
    found = await c.discover(mac.cluster.discover_port, seconds=0.4, addresses=["127.0.0.1"])
    assert [(f["id"], f["name"], f["port"]) for f in found] == [(mac.id, "Mac mini", mac.cluster.port)]

    mac.settings["lendMachine"] = False
    await mac.cluster.apply_settings()
    assert await c.discover(mac.cluster.discover_port, seconds=0.4, addresses=["127.0.0.1"]) == []
    link = pc.cluster.links[mac.id]
    await link.poll()
    assert link.view(TAG)["state"] == "offline" and not link.ready(TAG)
    with pytest.raises(UserError):
        await mac.cluster.open_pairing()


async def test_removing_a_machine_makes_both_forget(machine) -> None:
    mac = await machine("Mac mini", lend=True)
    pc = await machine("Gaming PC")
    await pair(pc, mac)
    await pc.cluster.remove(mac.id)
    assert mac.id not in pc.cluster.store.helpers and mac.id not in pc.cluster.links
    assert pc.id not in mac.cluster.store.users
    with pytest.raises(UserError) as e:
        await pc.cluster.remove(mac.id)
    assert e.value.status == 404


async def test_a_machine_that_was_forgotten_says_how_to_fix_it(machine) -> None:
    mac = await machine("Mac mini", lend=True)
    pc = await machine("Gaming PC")
    await pair(pc, mac)
    await mac.cluster.remove_user(pc.id)
    link = pc.cluster.links[mac.id]
    await link.poll()
    view = link.view(TAG)
    assert not view["online"] and "no longer knows this machine" in view["stateText"]


async def test_a_machine_switched_off_here_is_not_used(machine) -> None:
    mac = await machine("Mac mini", lend=True)
    pc = await machine("Gaming PC")
    await pair(pc, mac)
    await pc.cluster.set_enabled(mac.id, False)
    link = pc.cluster.links[mac.id]
    assert link.view(TAG)["state"] == "paused" and pc.cluster.endpoints() == []
    assert pc.cluster.store.helpers[mac.id].enabled is False


async def test_lending_says_when_its_port_is_taken(tmp_path: Path) -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        m = Machine(tmp_path, "Mac mini", lend=True, port=s.getsockname()[1])
        await m.cluster.start()
        try:
            assert "couldn't open port" in m.cluster.lending_error
            assert m.cluster.view(from_pc=True)["this"]["lendingError"] == m.cluster.lending_error
        finally:
            await m.cluster.stop()


async def test_the_machines_page_shows_the_code_only_on_the_machine_itself(machine) -> None:
    mac = await machine("Mac mini", lend=True)
    await mac.cluster.open_pairing()
    mine, theirs = mac.cluster.view(from_pc=True), mac.cluster.view(from_pc=False)
    assert mine["pairing"]["open"] and len(mine["pairing"]["code"]) == 7
    assert "pairing" not in theirs and theirs["this"]["addresses"] == []
    assert mine["pool"] == {"bytes": 48 << 30, "thisBytes": 48 << 30, "lentBytes": 0, "ready": 0}
