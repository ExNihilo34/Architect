# Machines: how Architect joins computers (architect/cluster.py)

The user guide is [docs/MACHINES.md](../MACHINES.md). This page is for people changing the code.

## Roles

* The **user** is the machine you chat on. It runs llama-server as always; a model that runs
  across machines gets `rpc = 127.0.0.1:<port>,...` in its section of `presets.ini`, one
  address per ready machine (`Cluster.endpoints()`).
* A **helper** (lending machine) answers on the network, and runs llama.cpp's `rpc-server` on
  127.0.0.1 when a user needs it. `rpc-server` has no password of its own, so it never listens
  on the network: Architect's tunnel stands in front of it.

Any machine can be both. Nothing assumes a number of machines: `Store.helpers` and
`Store.users` are maps, and every view is built from them.

## Ports

| Port | What |
|---|---|
| UDP 8688 (`CLUSTER_PORT`) | Discovery: a broadcast `{"architect": 1, "ask": true}` gets `{architect, id, name, os, version, port, pairing}` back (`_answer`). Only answered while lending. |
| TCP 8688 | The machines API, `/cluster/...` (JSON, aiohttp). |
| TCP 8689 (`CLUSTER_PORT + 1`) | The RPC tunnel. |
| 127.0.0.1:<free port> | On the helper: `rpc-server -H 127.0.0.1 -p <port>`. On the user: one relay per helper, which llama-server's `--rpc` connects to. |

## Pairing (SPAKE2 with a six-digit code)

1. The helper opens a `PairingWindow`: a random code for `PAIR_SECONDS` (600), and its SPAKE2
   half `B = g^y · N^w` (w = the code as a number, `code_scalar`), offered in `GET /cluster/hello`.
2. The user, with the code typed by the person, computes `A = g^x · M^w`, the shared value,
   and `pair_keys(shared, w, transcript)` → (confirmation key, long-term secret). It posts
   `POST /cluster/pair {protocol, id, name, os, session, A, proof}`; `proof` shows it knows the
   code (HMAC over the transcript, label "user").
3. The helper checks the proof, keeps the user (`User`: id, name, os, secret) in
   `machines.json`, and answers with its own proof (label "helper"), which the user checks
   before keeping the helper (`Helper`: id, name, address, port, secret).

The group is RFC 3526 group 14 (2048-bit MODP); M and N are hashed into the group
(`_hash_to_group`), so nobody knows their logarithms. A listener learns nothing; a machine in
the middle can test one guess of the code per attempt. Attempts are spaced by at least a
second, and `PAIR_FAILURES` (5) wrong codes close the window. The code works once.

## Signed requests

Every request after pairing (`/cluster/status`, `/cluster/forget`) carries:

* `X-Architect-Id`: the user's id; `X-Architect-Time`: Unix seconds (`SIGN_WINDOW`: ±300 s);
* `X-Architect-Nonce`: random hex, remembered (`NonceCache`) so a request can't be replayed;
* `X-Architect-Proof`: `HMAC(secret, "request" | METHOD | path | time | nonce | sha256(body))`.

The answer is signed too (`X-Architect-Proof` = `HMAC(secret, "reply" | nonce | sha256(body))`).

## The tunnel

The user's relay connects to the helper's port 8689 and sends `TUNNEL_MAGIC`, then a framed
JSON hello `{id, nonce, tag}` (`tag`: the llama.cpp build it runs; the RPC protocol changes
between builds). The helper answers with its nonce; the user proves it holds the secret
(label "tunnel-user" over both nonces and ids); the helper starts `rpc-server` of that build
and proves itself ("tunnel-helper"). (The helper gets that build by itself as soon as a
user's signed `/cluster/status` names it: `EngineHooks.want_build`; until then the user shows
"Getting llama.cpp … to match this machine".) From then on, every chunk in each direction is sealed (`Sealer`): XOR with a
SHAKE-256 key stream, HMAC-SHA256 over the sequence number, length and ciphertext. Keys come
from HKDF over the secret and both nonces, so each tunnel has its own. Only hashlib and hmac
are used: no extra library.

A helper serves one user at a time (`_tunnel_refusal` → "busy"). `rpc-server` is stopped after
`RPC_IDLE_SECONDS` (600) without a tunnel.

On the user, a relay only serves programs of the machine's own OS user
(`local_program_is_ours`, the check behind the web app's local trust:
`gateway/auth.connection_is_same_user`). Whatever reaches a relay goes on to the helper's
`rpc-server`, which trusts every byte: CVE-2026-155920 (December 2026, llama.cpp b12658 to at
least b13656, no fixed build yet at the end of December) is an out-of-bounds read and write in
it that one crafted `GRAPH_COMPUTE` request triggers. So the network never reaches `rpc-server`
(only the tunnel, after the handshake), and on the user only that machine's own user's programs
reach a relay; where the system can't tell who connected, loopback alone decides, as for the web
app. (On the helper, `rpc-server`'s 127.0.0.1 port is open to the programs of that machine: it
runs only while a user needs it, and stops `RPC_IDLE_SECONDS` after the last tunnel.)

## rpc-server

`RpcServer.ensure(program, devices)` starts it with, in order, the first command line that
works: `--device CUDA0,CPU -c` (Settings.lendMemory on a PC with an NVIDIA card: lend the RAM
too), `-c` (keep received model parts in `LLAMA_CACHE`, `<data>/rpc-cache`), then no options
(older builds). The cache can be emptied from Settings → Machines.

## How much memory, and what fits

* `model_memory(hw)`: what a machine offers: its graphics cards; on a Mac, 3/4 of its memory;
  without a graphics card, 70% of its RAM; with `lendMemory`, cards + 70% of RAM.
* The user adds up what the ready helpers report (`lent_bytes`), and `models.fit_verdict(size,
  moe, hw, lent)` says `pool` / `pool-partial` / `too-big` (shown in the model picker).
* `App._use_pool`: placement "pool" or "local" decides; "auto" uses the machines only when the
  model wouldn't run well here alone (an MoE model that fits here with its experts on the
  processor stays here).

## Status, API and UI

* `Status.machines` (`MachinesSummary`): counts for badges.
* `GET /api/machines`: the whole page (`Cluster.view`): `this`, `machines`, `users`, `found`,
  `pool`, `tag`, and `pairing` (the code) only for the machine itself.
* Changes only from the machine itself (`MSG_PC_ONLY_MACHINES`): `POST /api/machines`
  (address, code), `POST /api/machines/search`, `POST|DELETE /api/machines/pairing`,
  `PATCH /api/machines/{id}` (`enabled`), `DELETE /api/machines/{id}`,
  `DELETE /api/machines/users/{id}`, `DELETE /api/machines/cache`. See docs/API.md.
* Web: `ui/settings.js` (Machines page), `ui/machinestate.js` (pure helpers, tested in
  `tests/web/machines.test.mjs`).

## Tests

`tests/test_cluster.py`: the SPAKE2 group and key agreement, pairing (right and wrong codes,
expiry, five failures), signed requests (unsigned, changed, old and repeated ones are
refused), the sealed tunnel (any change is noticed), machines on 127.0.0.1 pairing and
using each other through the tunnel with a stand-in for `rpc-server` (its command lines),
lending switched off, removing a machine, and the views.
