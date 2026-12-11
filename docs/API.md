# Architect HTTP API (v1)

Base URL: `http://127.0.0.1:8686` on the PC, or the Tailscale HTTPS URL
(`https://<pc-name>.<tailnet>.ts.net`) from other devices. Types are defined in
`architect/schema.py`; JSON keys below match the TypedDicts there exactly.

Errors: non-2xx with body `{"error": "plain English message"}`.

Everything added in Architect 2.0 (tools in chats, web search, Projects, screen control) is additive:
new keys, new routes, one new stream event type (`step`) and one new status code (`423`, only
while Architect controls the screen). A client shows the new parts only when
[`Status.features`](#status-and-events) lists them, never by comparing version numbers. A route of
a part this PC's Architect doesn't have answers `501 {"error":"This isn't available yet."}`.

## Authentication

* PC browser: trusted automatically (see ARCHITECTURE.md "Local trust") unless
  Settings → "Require pairing on this PC too" (`requireLoginOnPC`) is on. Local trust needs the
  connecting program to run as the same Windows user as Architect.
* Other devices: pair once, then send the cookie `architect_token` (web) or the header
  `Authorization: Bearer <token>` (native app).
* Other apps (editors, scripts, OpenAI-compatible chat apps): create an API key (see
  [API keys](#api-keys)) and send it as `Authorization: Bearer <key>`.
* Unauthenticated requests to protected routes get `401 {"error":"pairing required"}`.

### Request rules

* **Same-origin.** Requests authenticated by the cookie or by local trust must not come from
  another site: an `Origin` that isn't the request's own origin, or `Sec-Fetch-Site: cross-site`
  / `same-site`, gets 403. `POST`, `PUT`, `PATCH` and `DELETE` must also carry the same-origin
  `Origin` header (403 without it) and `Content-Type: application/json` (415 without it), even
  when there is no data to send (send `{}`).
* **Programs on the PC** may leave out `Origin` on `/v1/*` (local trust only; the JSON content
  type is still required on `POST`).
* **Bearer** requests (native app, API keys) need no `Origin`.
* **Host check.** A request that reaches `127.0.0.1:<port>` with a `Host` naming that port under
  another name (`evil.example:8686`, DNS rebinding) gets 403 on every route, the web app
  included. Use `127.0.0.1`, `localhost` or `[::1]`.
* **Revoked access ends streams.** When a device or API key is removed or signs out (or
  "Require pairing on this PC too" is turned on while the PC browser streams), its `/v1` responses
  stop within about 2 seconds and its event streams (`/api/events`, chat streams) at their next
  event or `: ping`. Architect then drops the connection to llama-server, which stops generating.
* **Architect's own page reader is refused.** The web tools fetch pages as a program of the owner's
  Windows user, which local trust would accept. Every request whose `User-Agent` contains
  `ArchitectLocalAI/` (the page reader's honest name) gets `403 Architect's page reader can't open Architect
  itself.` on every route of both ports, the web app included, whatever else it carries.
* **While Architect controls the screen** (`Status.screen.active`), every `POST`, `PUT`, `PATCH` and
  `DELETE` gets `423`, with four exceptions. See [423 Locked](#423-locked).

### PC-only actions

Paired devices (browsers, the native app) get `403` with a plain-English reason for:

| Action | Notes |
|---|---|
| `POST /api/devices/pair-code` | pairing codes and API keys are made on the PC only |
| `PATCH` / `DELETE /api/devices?id=...` for another device | a device may rename or remove itself |
| `POST /api/engine/install` | installing or updating llama.cpp |
| `POST /api/app-update/install`, `/rollback`, `/skip` | installing (or going back to) a version of Architect restarts it; looking (`/check`) is fine |
| `POST /api/remote` with a different mode | sending the current mode again is fine |
| `POST /api/remote` with `resolve` or `target` | always, also when the mode stays the same: it changes what Tailscale shares |
| `PUT /api/settings` changing `enginePath`, `engineBackend`, `remoteMode`, `requireLoginOnPC`, `startAtLogin`, `appUpdates` or `engineAutoUpdate` | values sent back unchanged are fine |
| `PUT /api/settings` changing `webSearch`, `webSearchDefault`, `searxngUrl`, `screenControl`, `screenConfirm`, `screenMaxActions`, `screenMaxMinutes` or `screenKeepDays` | what leaves the PC, and what may act on it; values sent back unchanged are fine |
| `PUT /api/settings` adding to `modelFolders` | removing folders is fine |
| `POST /api/models/find`, `POST /api/models/find/cancel` | looking for models on the PC's disks |
| `POST /api/folders/list` | the names of the PC's folders are shown on the PC only |
| `POST` / `PATCH /api/chats…` with `"tools": {"screen": true}` | `Screen control can only be switched on at the PC itself.` Switching it off is fine. |
| `POST /api/web/test` | a live query to every search service |
| `POST /api/screen/check`, `POST /api/screen/test`, `DELETE /api/screen/shots` | everything about screen control except stopping it |
| `GET /api/chats/{id}/shots/{run}/{n}.jpg` | screenshots show whatever was on the PC's screen |
| `POST /api/diagnose` | the test report |
| `PUT /api/settings` changing `voiceDevice` | where voice typing runs (graphics card or processor) |
| `DELETE /api/voice` | removing voice typing's downloads |
| `PUT /api/settings` changing `lendMachine`, `machineName` or `lendMemory` | what this machine lends to the user's other machines |
| `POST /api/machines`, `POST /api/machines/search`, `POST` / `DELETE /api/machines/pairing`, `PATCH` / `DELETE /api/machines/{id}`, `DELETE /api/machines/users/{id}`, `DELETE /api/machines/cache` | `For your security, machines can only be added, removed or switched on and off on the machine itself.` Reading (`GET /api/machines`) is fine. |

The settings list is `PC_ONLY_SETTINGS` in `architect/gateway/server.py`, and the web app keeps the
same list in `assets/ui/access.js` (a test compares them).

API keys get `403` on every route they may not use (see [API keys](#api-keys)); that includes every
route added in Architect 2.0.

A paired device also never receives two things, although it may read the chats they belong to:
screenshots of a screen run, and text that was typed during one. See
[What a paired device is not sent](#what-a-paired-device-is-not-sent).

### Public routes (no auth)

| Method | Path | Notes |
|---|---|---|
| GET | `/`, `/index.html`, `/assets/*`, `/manifest.webmanifest`, `/icons/*`, `/sw.js` | the web app |
| GET | `/api/ping` | `{"app":"architect","version":"2.2.0"}` |
| GET | `/api/auth` | `{"authenticated":bool,"local":bool,"device":Device?,"pairingRequired":bool}` |
| POST | `/api/pair` | body `{"code":"ABCD-EFGH","name":"Alex's iPhone","kind":"browser"\|"app"\|"api"}` → `{"token":"...","device":Device}` and, for a `browser`, sets the cookie (the native app and API keys send the token themselves and get no cookie). A `browser` device paired from the PC itself (also the default when `kind` is left out) gets a token that only works from this PC; from anywhere else it gets 401. Programs that need a token for use elsewhere pair as `app` or use an API key. Codes are case-insensitive; dash and spaces optional. A code made for API keys always makes an API key. 400 bad code, 409 too many devices (100), 429 rate-limited, 503 while the device list can't be read. |

### Session

| Method | Path | Notes |
|---|---|---|
| POST | `/api/logout` | forgets this device (revokes its token) and clears the cookie |
| GET | `/api/devices` | `[]Device` (API keys are listed with `kind:"api"`; 503 while the device list can't be read) |
| PATCH | `/api/devices?id=...` | `{"name":"..."}` (503 while the device list can't be read) |
| DELETE | `/api/devices?id=...` | revoke (503 while the device list can't be read) |
| POST | `/api/devices/pair-code` | PC only. Body `{}` or `{"kind":"browser"\|"app"\|"api"}` → `PairCode` (new code; QR encodes `URL`, which is `<best remote URL>/#pair=ABCD-EFGH`). `"api"` makes a code that pairs an API key; it works once. 503 while the device list can't be read (restart Architect). While screen control is switched on, the request first waits for a Yes on the PC (see [Confirmed on the PC](#confirmed-on-the-pc)). |

## Status and events

| Method | Path | Notes |
|---|---|---|
| GET | `/api/status` | `Status` |
| GET | `/api/events` | Server-Sent Events. `event: status` with `data: <Status JSON>` immediately, then on every change; `: ping` comment every 20 s. |
| GET | `/api/hardware` | `Hardware` |
| GET | `/api/logs?source=server\|app\|voice&tail=500` | `text/plain` (`voice`: whisper.cpp's output, 2.2) |

New in `Status` with Architect 2.0 (all absent on a 1.0.x PC):

```json
"features": ["tools", "projects", "screen", "effort", "queue"],
"model":  { "...": "...", "tools": true, "contextSize": 16384, "thinking": true,
            "effort": ["off", "low", "medium", "high"] },
"screen": { "enabled": false, "available": "", "checked": false, "model": "", "active": false,
            "chatId": "", "action": 0, "maxActions": 15, "state": "", "phase": "", "seconds": 0, "ask": "" }
```

* `features`: what this PC's Architect can do. Show the tools menu and sources only with `"tools"`,
  Projects only with `"projects"`, the screen-control banner and its Stop only with `"screen"`. No
  `features` means none. `"screen"` says that the banner and Stop exist, not that screen control is
  switched on. The Thinking button of the message box only with `"effort"` (see
  [Thinking](#thinking)), and lining up messages while a reply is written only with `"queue"`
  (see [Waiting messages](#waiting-messages-the-queue)). Architect 2.2 adds `"voice"` (the
  microphone, [Voice typing](#voice-typing-22)), `"talk"` (voice conversations and Read aloud,
  [Architect's voice](#architects-voice-and-voice-conversations-22)) and `"messages"` (edit, delete,
  versions and reactions, [Message actions](#message-actions-22)). Architect 0.2 adds `"machines"`
  ([Machines](#machines-02)) and `"council"` ([The council](#the-council-02)).
* `model.tools`: present once the loaded model was asked whether it can use tools; absent = not
  known yet (leave the switches usable; the PC decides when a message is sent).
  `model.contextSize`: the real context size of the loaded model.
  `model.thinking` / `model.effort`: whether the current model can think before it answers, and the
  levels it offers; see [Thinking](#thinking).
* `screen` (absent when this PC has no screen control): `enabled` = the setting `screenControl`;
  `available` = `""` or the reason it can't run on this PC right now; `checked` = "Check this PC"
  has passed; `model` = `""` (not tested), `"pass"` or `"fail"` for the loaded model; `active` = a
  run is going on (unsafe requests get 423); `chatId` = its chat; `action` of `maxActions`; `state`
  = `""`, `"running"`, `"waiting"` or `"paused"`; `phase` = `""`, `"looking"`, `"deciding"`,
  `"asking"` or `"acting"`; `seconds` = how long the current phase has lasted; `ask` = the question
  on the PC's bar (without typed text for a reader that is not the PC).
  Also, for the PC's own page only (other readers never get them): `armed` = the ids of the chats that have
  screen control switched on right now (it follows the 30 idle minutes, a restart and a switch from
  another device); `checkMessage` = the result line of the last "Check this PC" (`""` before one);
  `test` = `{"message":"...","secondsPerStep":14}` once the loaded model has been tested (absent
  before), for the line `About 14 seconds per step with <model>.` in Settings.

## Models

| Method | Path | Notes |
|---|---|---|
| GET | `/api/models` | `{"current":"<id>","models":[]Model}` sorted: current first, then by name. Each model has `tools` (true or false) once Architect has seen it loaded; absent = never loaded, not known. `thinking` (true or false) likewise: whether it can think before it answers. |
| POST | `/api/models/select` | `{"id":"..."}` → 202. Unloads the old model, loads this one, remembers it. |
| POST | `/api/models/unload` | → 202. Frees GPU memory (e.g. before gaming). |
| POST | `/api/models/settings` | `{"id":"...","settings":ModelSettings}` → `Model`. Reloads the model if it is loaded. |
| POST | `/api/models/rescan` | → 202 |
| POST | `/api/models/find` | PC only. Body `{}` → `ModelSearch`: folders with models (`.gguf`) that Architect doesn't read yet, see below. Answers when the search is done: up to about 15 seconds. |
| POST | `/api/models/find/cancel` | PC only. Body `{}` → `{"ok":true}`. Ends a running search early; the waiting `find` request answers with what was found so far (`complete:false`). |
| POST | `/api/folders/list` | PC only. `{"path":"D:\\AI"}` → `FolderListing`: the sub-folders of that folder, by name. `{"path":""}` lists the user's folders and the drives. 400 when `path` is not the full path of a folder. |
| GET | `/api/catalog` | `[]CatalogEntry` |
| POST | `/api/models/download` | `{"id":"user/repo:QUANT"}` → 202. Progress appears in `Status.downloads`. |
| POST | `/api/models/download/cancel` | `{"id":"..."}` |
| DELETE | `/api/models?id=...` | deletes a downloaded (cache) model; never touches your own folders |

### Models that are already on the PC

The first-run setup and Settings → Models use these to find models the owner already has. Both only
work from the PC itself (a paired device gets 403, an API key too), and neither changes anything:
a folder is used by adding it to `modelFolders` with `PUT /api/settings` (which reads it).

`POST /api/models/find` looks in the model folders of other local-AI apps (LM Studio, Jan, GPT4All and
others), in Desktop, Documents and Downloads, in the user's own folder and in the top levels of
every fixed drive. It never follows links or junctions, skips Windows, program, hidden and system
folders, the recycle bin and online-only cloud files, reads only the first bytes of each `.gguf`
file, and stops after about 12 seconds. One search runs at a time: a second request waits for the
same answer.

```json
{"folders":[{"path":"D:\\LM Studio\\models","name":"models","app":"LM Studio",
             "models":2,"sizeBytes":24700000000,"names":["Phi 5 Mini","Qwen 3.6 35B A3B"]}],
 "complete":true,"ollama":false}
```

* `folders`: at most 12, other apps' folders first. Folders that `modelFolders` already covers are
  left out. `app` is `""` for a folder that belongs to no known app; `names` holds up to 3 model
  names.
* `complete`: `false` when time ran out (or the search was cancelled) before everything was looked
  at.
* `ollama`: `true` when models from Ollama are on the PC. They are kept in Ollama's own format,
  which Architect can't read, so they are never in `folders`.
* 503 when too many searches and listings are still waiting for a disk to answer.

`POST /api/folders/list` gives the names of the folders in one folder. No file is listed or opened.

```json
{"path":"D:\\AI","name":"AI","parent":"D:\\",
 "folders":[{"name":"Models","path":"D:\\AI\\Models","models":3}],
 "models":3,"truncated":false,"usable":true,"error":""}
```

* `path` in the request: a full path (`D:\AI`, `\\nas\share\models`), at most 1024 characters;
  `""` for the top list. Relative paths, device paths (`\\?\`) and control characters get 400.
* `parent`: the folder above; `""` for a drive (the top list is above it) and `null` for the top
  list itself.
* `folders[].models`: how many models lie in that folder and the folders inside it, by file name.
  Left out when there was no time to count. In the top list each entry has `kind`: `"place"` (one
  of the user's folders) or `"drive"`. Hidden and system folders are not listed; at most 400
  folders are given (`truncated:true` when there were more).
* `usable`: whether this folder can be added as a model folder.
* `error`: `""`, or a plain-English reason why the folder can't be shown (it doesn't exist, it is
  protected, its drive is not connected or didn't answer within about 5 seconds). The answer is
  still 200. Folders on other computers (`\\computer\share`) are never opened by this route: they
  come back with `usable:true` and a reason in `error`.

## Chats (stored on the PC; every device sees the same history)

| Method | Path | Notes |
|---|---|---|
| GET | `/api/chats` | `[]ChatSummary`, newest first. A chat in a project has `projectId`. |
| POST | `/api/chats` | `{"title":"","systemPrompt":""}` → `Chat`. May carry `"projectId":"<id>"` and `"tools":{"web":bool,"screen":bool}`. With a `tools` object that has no `web` the chat gets the setting `webSearchDefault`; without `tools` (apps from before 2.0, which can't show web search) web search stays off, so a 2.0 app always sends `tools`, `{}` at least. 404 `That project doesn't exist any more.` |
| GET | `/api/chats/{id}` | `Chat` (an in-progress reply is included with `pending:true`; a reply that was cut off because the model's context filled up while it was written has `truncated:true` and no `error`: its text is a normal reply, and clients show a note under it) |
| PATCH | `/api/chats/{id}` | any of `{"title":"...","systemPrompt":"...","starred":true,"projectId":"<id>","tools":{...},"effort":"low"}` → `Chat`. Absent keys are left as they are; `"projectId":""` takes the chat out of its project; in `tools` only the keys given change. `tools.screen: true` is for the PC only (403) and gets 409 with a plain reason when screen control can't be switched on in this chat. |
| DELETE | `/api/chats/{id}` | |
| POST | `/api/chats/{id}/send` | `{"content":"...","images":["data:image/jpeg;base64,..."]}` → `{"message":Message,"assistantId":"..."}`; 409 if already generating. Pictures are PNG, JPEG or GIF data URLs; anything else, WebP included, gets 400 with a message that names the picture (the web app converts WebP to PNG before sending). The reply is generated on the PC even if the phone disconnects. May carry `"force":"web_search"`: the reply's first step is a web search (400 for any other value; 409 `Web search is off in this chat.` or another plain reason when it can't be). May carry `"effort"`, the chat's [thinking level](#thinking) from now on. |
| POST | `/api/chats/{id}/regenerate` | → `{"assistantId":"..."}` replaces the last reply. The body is optional: none, `{}`, `{"force":"web_search"}` and/or `{"effort":"low"}` as for send. |
| POST | `/api/chats/{id}/stop` | stops the reply in progress (keeps what was written). A stop that arrives while a send or regenerate is still being saved waits for it and stops that reply. Also stops the tools the reply is using. Never answered 423. |
| GET | `/api/chats/{id}/stream` | SSE, each `data:` is a `StreamEvent`: first `snapshot` (or `idle` when no reply is being written; it carries the chat's last reply as `message`, if there is one), then `delta`s and `step`s, then `done` or `error`. `done` and `error` carry the finished `message` (with `truncated:true` when the reply was cut off by a full context). Each event is one line: line-break characters inside the JSON (U+0085, U+2028, U+2029) are sent as `\u` escapes. Reconnect at any time to resume. |

### Tools in a chat

Three facts keep older apps working: they ignore unknown keys, they ignore unknown stream event
types, and they stop following a reply at the first `done` or `error`. So a reply that uses tools
is still one assistant message with one `done`; `content` is always a string and `images` a list
of strings; there are no new message roles.

New keys of a `Chat`:

| Key | Type | Meaning | Absent means |
|---|---|---|---|
| `projectId` | string | The project this chat belongs to. | No project. |
| `tools` | `{"web": bool, "webBy": string}` | The chat's switches. `webBy`: who last changed web search, `"pc"` or a device id. The PC also gets `"screen": bool` (screen control is switched on for this chat; kept in memory only, so a restart switches it off) and, once it was switched off by a write from another device, `"screenWhy"`: the line saying so (`Switched off: this chat was changed from Alex's iPhone.`). | Web search off. |
| `systemPromptBy` | string | Who last changed `systemPrompt`: `"pc"` or a device id. | Not known (a chat from 1.0.x). |

New keys of a `Message`:

| Key | On | Type | Meaning |
|---|---|---|---|
| `via` | user | string | Where the message was sent from: `"pc"` or a device id. |
| `steps` | assistant | `[]Step`, at most 80 | What the tools did in this reply, in order. |
| `sources` | assistant | `[]Source`, at most 40 | What the reply could cite. Numbers start at 1 in every reply. |
| `notices` | assistant | list of at most 5 strings of at most 300 characters | Quiet lines under the reply (`Web search was skipped: this model can't use tools.`). |
| `stepsSummary` | assistant | string, at most 200 characters | The one-line summary of the work, written by the PC: `Thought for 9 s · Searched the web · Read a page`. |
| `stats.steps` | assistant | integer | Model calls in this reply (absent or 1 = a plain reply). |

```json
{"id": "m8c1...", "role": "assistant", "content": "The router mode was added in ... [1]",
 "modelId": "...", "modelName": "Gemma 4 12B", "createdAt": "2026-12-05T10:00:00.000Z",
 "steps": [
   {"id": "s1", "kind": "search", "tool": "web_search", "status": "done", "title": "Searched the web",
    "detail": "llama.cpp router mode", "result": "5 results · DuckDuckGo", "ms": 1240, "at": 412},
   {"id": "s2", "kind": "page", "tool": "read_page", "status": "done", "title": "Read a page",
    "detail": "example.org · Router mode explained", "result": "Part 1 of 3", "ms": 2110, "at": 655}],
 "sources": [
   {"n": 1, "kind": "web", "title": "Router mode explained", "url": "https://example.org/blog/router",
    "site": "example.org", "read": true, "cited": true},
   {"n": 2, "kind": "web", "title": "...", "url": "https://...", "site": "...", "read": false}],
 "notices": [],
 "stepsSummary": "Thought for 9 s · Searched the web · Read a page",
 "stats": {"promptTokens": 5210, "completionTokens": 640, "tokensPerSecond": 31.5, "durationMs": 41200, "steps": 3}}
```

`Step`: `id` (`"s1"`, `"s2"`, … within one message), `kind` (`"search"`, `"page"`, `"files"` or
`"screen"`; picks the icon, anything else is shown as a generic step), `tool` (its name), `status`
(`"running"`, `"waiting"`, `"done"`, `"error"`, `"refused"` or `"stopped"`), `title`, `detail`
(the query, site, file name or screen action), `result`, `error` (a plain sentence for `"error"`
and `"refused"`), `ms`, `at` (the length of the reply's `reasoning` when the step began: its place
among the thinking), `ask` (the question on the PC's bar while `"waiting"`), and for screen steps
`shot` (`"<run>/<n>"` of the screenshot, see [Screen control](#screen-control-and-the-test-report))
and `acted: true` (the action was carried out). `"refused"` also stands for a call that was not run
because a limit of the reply was reached, the model repeated itself, or no room was left. A call to
a tool that does not exist has the kind `"other"` and the title `Tried to use a tool`.

`Source`: `n`, `kind` (`"web"` or `"file"`), `title`, `read` (the model got its text) and `cited`
(the finished reply contains `[n]`); for the web `url` and `site`; for a file `fileId`, `where`
(`"page 3"`, `"sheet Costs"`) and `quote` (the first 200 characters of the passage).

Tool result texts (page text, passages) and screenshots are not part of a message.

One new stream event:

```json
{"type": "step", "messageId": "m8c1...", "step": { ...the whole Step... }, "sources": [ ...new or changed Source entries, optional... ]}
```

It is sent when a step starts and at every change of it: insert the step, or replace the one with
the same `id`. Add the `sources` to the reply's: one whose `n` the reply already has replaces that
entry (a search result that was then opened with `read_page` comes again with `read: true`), any
other is appended. `snapshot`, `done` and `error` carry the whole message with
`steps`, `sources`, `notices` and `stepsSummary`, so a reader that reconnects needs nothing else.
`cited` and `stepsSummary` are only set in the finished message, and so is the notice that every
web search of the reply failed.
The text in `done` can differ from the streamed deltas (tool-call markup and links to addresses
that are neither a source nor typed by the user are taken out): show the `done` text.

A write by a caller that is not the PC to a chat that has screen control switched on (a message,
the system prompt, `projectId`, the web switch), or to that chat's project, works as usual and
switches screen control off for the chat.

### Waiting messages (the queue)

Listed in `Status.features` as `"queue"`. While a reply is being written, the message box stays
usable: a message sent then waits in the chat's queue and goes out by itself when the reply
finishes well. Each waiting message can be changed, removed, or sent at once ("Send now", which
stops the reply in progress, keeping what was written, like Stop).

| Method | Path | Notes |
|---|---|---|
| POST | `/api/chats/{id}/queue` | Body as for `send` (`content`, `images`, `effort`; no `force`) → `{"queue":[]QueuedMessage}`. When no reply is being written and nothing waits (the reply ended just before the message arrived) the message is sent at once instead: `{"queue":[],"sent":{"message":Message,"assistantId":"..."}}`. 409 `You can line up to 10 messages. ...` |
| PATCH | `/api/chats/{id}/queue/{item}` | `{"content":"..."}` → `{"queue":[...]}`. 404 when the message isn't waiting any more (it may have been sent). |
| DELETE | `/api/chats/{id}/queue/{item}` | → `{"queue":[...]}` (also when it was gone already). |
| POST | `/api/chats/{id}/queue/{item}/send` | "Send now" → `{"message":Message,"assistantId":"..."}`, as `send`. Stops the reply in progress first. The rest of the queue goes on as usual after the new reply. 404 when gone; on any other error the message stays where it was. Pressed on a device that is not the PC, the message goes out as sent from that device. |

`QueuedMessage`: `{"id":"...","content":"...","images":["data:..."],"via":"pc","createdAt":"...","effort":"low"}`
(`images` and `effort` only when given). `Chat.queue` holds the waiting messages, oldest first
(absent: none). They are stored on the PC, so they survive a reload and a restart.

The rules:

* The oldest waiting message is sent when a reply finishes **without an error**. After Stop, an
  error or a restart of Architect, the messages wait (each with its Send now) until a reply finishes
  well again or someone presses Send now. A message sent while nothing runs and something waits
  joins the end of the queue.
* When a reply fails because no model could be loaded, the waiting messages would fail the same
  way: they are removed, and the reply gets the notice `The 2 waiting messages were removed
  because they couldn't be answered either. Fix the problem above, then send them again.`
* While screen control runs (every send would get 423) nothing is sent by itself; the oldest
  message goes out as soon as the run has ended.

Stream events: a `queue` event `{"type":"queue","queue":[...]}` whenever the queue changes while a
reply is being written; `snapshot`, `idle`, `done` and `error` carry `queue` when something waits
(absent: nothing). A `done` after which the next message was sent carries
`"next":{"messageId":"<the user message>","assistantId":"<its reply>"}`: open the chat's stream
again to follow that reply. Older apps ignore all of this and see the sent message the next time
they load the chat.

### What a paired device is not sent

In chats (`GET`, and the answers to `POST` and `PATCH`), in the `snapshot`, `step`, `delta`,
`done` and `error` events and in `Status.screen`, a reader that is not the PC gets:

* no `shot` in a step;
* `Type (12 characters)` in place of typed text in a step's `detail` and `ask` and in
  `screen.ask`: typed text can be something the model read on the screen;
* no `screen` key in `Chat.tools`;
* an empty `reasoning` in a reply in which screen control acted (it has a step of kind
  `screen`), and in its `delta` events from the first screen step on: the model thinks about
  what it sees on the screen.

(For implementers of the backend: a step, or `Status.screen`, says that it shows typed text with
`"typed": <number of characters>`, and may give the wording for other readers in
`"public": {"detail": "...", "ask": "..."}`. The gateway removes `public`, and replaces lines that
begin `Type: ` or `after typing: ` in a screen step even when neither is given.)

## Architect's own updates (2.1.1)

Architect updates itself from its GitHub releases (`architect/selfupdate.py`; the whole path is
described at the top of that file). `Status.appUpdate` (absent before 2.1.1, and `"appUpdate"`
in `features`):

```json
"appUpdate": { "state": "ready", "current": "2.1.1", "latest": "2.2.0", "canInstall": true,
               "mode": "auto", "checkedAt": "2026-12-09T03:00:00Z" }
```

* `state`: `"current"` (nothing newer), `"checking"`, `"available"` (a newer version is out),
  `"downloading"` (with `progress` 0..1), `"ready"` (downloaded and checked) or `"installing"`
  (Windows: Setup has started; it closes Architect and starts the new version. Mac, 0.2: the
  update helper has started and Architect quits a second later; the helper puts the new
  Architect.app in place and opens it).
* `latest`: the newer version, when there is one. `skipped`: true when the owner went back from
  it (or skipped it): it is then not installed automatically.
* `canInstall`: false for Architect run from source and for the portable copy, and on a Mac for an
  Architect.app that can't change its own files (on the disk image, not yet moved to Applications,
  or an account that may not change Applications); they only say that a new version is out
  (`message` says what to do instead).
* `mode`: the setting `appUpdates`: `"auto"` (download, and install once Architect has had nothing to
  do for 10 minutes), `"ask"` (download; install when asked) or `"off"` (no automatic checks).
* `message`: the last problem in plain English (GitHub unreachable, a damaged download that was
  deleted, an update that didn't finish, or (0.2) GitHub not showing the releases because the
  project is private).
* `updatedFrom`, `updatedAt`, `updateKind` (`"update"` or `"rollback"`): set after Architect was
  updated (or went back), so a page can say so once and offer to go back.

| Method | Path | Notes |
|---|---|---|
| GET | `/api/app-update` | The status above plus `notes` (the new version's release notes, Markdown), `url` (its page on GitHub), `publishedAt`, `size` (bytes) and `releasesUrl`. |
| POST | `/api/app-update/check` | `{}` → as GET, after asking GitHub now. |
| POST | `/api/app-update/install` | PC only. `{}` → 202 once Setup (Mac: the update helper) has started (it downloads and checks the file first if needed: `Architect-Setup-v<version>.exe`, or `Architect-v<version>-macOS.zip` on a Mac). 409 when there is nothing to install or this Architect can't install updates. |
| POST | `/api/app-update/rollback` | PC only. `{}` → 202 `{"ok":true,"version":"2.1.1"}`: installs the version Architect was updated from; the version left is skipped. |
| POST | `/api/app-update/skip` | PC only. `{"version":"2.2.0"}` → as GET: that version isn't installed automatically. Installing it by hand undoes this. |

## Settings, engine, remote

| Method | Path | Notes |
|---|---|---|
| GET | `/api/settings` | `Settings`, including `revision` (a number that changes whenever the settings change, on any device, the tray icon or Architect itself) |
| PUT | `/api/settings` | `Settings` → `Settings` (applies start-at-login, remote mode, folders, etc.). See below. 503 while Architect can't read its settings file (another program has it open): it runs on default settings until it can, and saves nothing over the file. |
| GET | `/api/engine` | `EngineInfo`. `classicUrl` is the address of llama.cpp's own chat page on the PC (`http://127.0.0.1:8687/`), or `""` when Architect isn't serving it (its port is taken by another program). |
| POST | `/api/engine/install` | `{"backend":"auto"}` → 202 (also used to update). The build type asked for is remembered: automatic updates keep it. |
| POST | `/api/server/restart` | → 202 |
| GET | `/api/remote` | `RemoteStatus` |
| POST | `/api/remote` | `{"mode":"off"\|"tailscale"\|"lan"}` → `RemoteStatus`. A change of mode waits for a Yes on the PC while screen control is switched on ([Confirmed on the PC](#confirmed-on-the-pc)). |
| POST | `/api/remote` | PC only. `{"mode":"tailscale","resolve":"replace","target":"<conflict.target>"}` or `{"mode":"tailscale","resolve":"keep-both"}` → `RemoteStatus`. Settles a Tailscale conflict, see below. Can take up to 25 seconds. |

**llama.cpp updates itself (0.2.1).** With `checkUpdates` (look once a day) and `engineAutoUpdate` (PC only, default `true`) both on, a llama.cpp that Architect installed (not one chosen with `engineBackend` `"custom"` or `--server`) is replaced once it is a week old: Architect installs the newest build that has been out for a day, after it has had nothing to do for 10 minutes (no reply, thread, screen run or model download). While it works, `EngineStatus.state` is `"installing"`. If the new build doesn't start, Architect uses the build from before again, doesn't install that one automatically again, waits a week before the next try, and `EngineStatus.message` says so. Machines lending their memory get the same build by themselves. Switched off by the environment variable `ARCHITECT_NO_SELF_UPDATE` (as Architect's own updates).

**Settings revisions.** A page sends the whole `Settings` object back with the `revision` it
loaded. Only the fields that differ from the settings at that revision are applied, so a page
that loaded the settings a while ago doesn't undo changes made since somewhere else. Without
`revision` (or with the current one) every field sent is applied. A revision Architect doesn't know
(never handed out, or too old) gets `409` "These settings were changed somewhere else … Reload the
page and try again." The response always carries the new `revision`. A paired device whose page
still lists a model folder that was removed on the PC after the page loaded also gets that `409`
(adding a folder it never had is a `403`).

**When the PC's Tailscale address is already in use.** Turning on Tailscale mode never overwrites
what Tailscale Serve already shares on the PC's address. `RemoteStatus` then has `state: "error"`,
a `message` that explains it in plain words (all an older page or the iPhone app needs), and next
to it `conflict` (absent otherwise):

| Field | |
|---|---|
| `target` | what is shared there now: an address (`"http://127.0.0.1:8765"`), a folder's path, or a few words (`"a text page"`). At most 200 characters. Send it back unchanged with `resolve: "replace"`. |
| `listening` | `true`: a program on the PC answers at `target` right now; `false`: nothing does (probably a leftover); `null`: can't be told (not an address on this PC) |
| `program` | the file name of that program (`"notes.exe"`) when Windows tells, else `""` |
| `summary` | one or two plain sentences on what is there (`message` is this plus where to settle it) |
| `address` | the address Architect gets after "replace", e.g. `"https://pc.tail1234.ts.net"` |
| `canReplace` | `false` when Architect can't remove it itself (a program holds it in its own `tailscale serve` window, or it is not something Architect knows how to remove) |
| `keepBothUrl` | the address Architect gets after "keep-both", e.g. `"https://pc.tail1234.ts.net:8443"`; `""` when no other port of the address is free |
| `command` | the terminal command that removes the other share by hand, or `""` |

The person at the PC then chooses, with `POST /api/remote` (`mode` must be `"tailscale"`):

* `"resolve": "replace"` with `"target"` exactly as the status showed it: removes that share and
  shares Architect at `address` instead. Architect reads Tailscale's configuration again first and
  removes the share only if it is still that `target`; otherwise nothing is removed and the answer
  is the status as it is now (usually the conflict again, with the new `target`).
* `"resolve": "keep-both"` (no `target`): leaves the other share alone and shares Architect on another
  HTTPS port of the same address (8443, else 10000). `url` then carries the port
  (`https://pc.tail1234.ts.net:8443`), and so do pairing links and QR codes. Architect keeps using
  that port from then on.

Neither touches other ports or paths of Tailscale Serve, and neither turns on Funnel. `400` for
anything else (`resolve` without `mode: "tailscale"`, an unknown `resolve`, `replace` without
`target`, `keep-both` with one, a `target` over 300 characters or not a string) and when Tailscale
refuses (the reason is in `error`); `403` for a paired device, always. When there is nothing to
settle any more the request simply turns Tailscale mode on.

`keepAwake` (on by default; any device may change it): while remote access is on and the PC runs
on mains power, Architect keeps Windows from putting the PC to sleep by itself. While a reply is
being written it does so whatever the setting says.

**Settings of web search and screen control** (all only changeable on the PC itself):

| Key | Type, default | Allowed | Notes |
|---|---|---|---|
| `webSearch` | bool, `true` | | Master switch. Off: no chat can search. |
| `webSearchDefault` | bool, `false` | | Web search switched on in new chats (it decides that new chats send words to a search service). |
| `searxngUrl` | string, `""` | `""`, or an `http://` / `https://` address of at most 300 characters without a user name or password | The owner's own search service. It may point at this PC or the home network on purpose. Changing it waits for a Yes on the PC while screen control is switched on. |
| `screenControl` | bool, `false` | | Master switch of screen control. Turning it on asks on the PC and needs "Check this PC" to have passed (403 `Screen control stays off.`, 409 `Check this PC first.`); turning it off stops a running screen run. |
| `screenConfirm` | `"each"` | only `"each"` | When to ask. Anything else: 400 `Architect 2.0 asks before every action.` |
| `screenMaxActions` | int, `15` | 5 to 30 | |
| `screenMaxMinutes` | int, `10` | 2 to 30 | |
| `screenKeepDays` | int, `1` | 0, 1 or 7 | How long screenshots of screen runs are kept. 0: deleted when the run ends. |

A value of the wrong kind or outside its range gets 400 with a plain sentence. An old page sends
the whole settings object back with its revision, so keys it echoes unchanged are harmless, and it
does not send keys it doesn't know.

## Machines (0.2)

The user's other computers, which lend their memory so that bigger models fit
(`architect/cluster.py`; how it works: [docs/dev/MACHINES.md](dev/MACHINES.md)). `Status.machines`:

```json
"machines": { "lending": false, "usedBy": [], "paired": 2, "ready": 2, "lentBytes": 34359738368,
              "pairing": false }
```

`lending`: this machine lends itself (setting `lendMachine`); `usedBy`: names of the machines using
it now; `paired` / `ready`: machines this one may use, and how many a model can use now;
`lentBytes`: the memory they lend; `pairing`: a pairing code is showing.

| Method | Path | Notes |
|---|---|---|
| GET | `/api/machines` | The Machines page: `this` (`id`, `name`, `os` `"windows"`/`"macos"`/`"linux"`, `memory` `{bytes, kind, label}`, `lending`, `lendingError`, `usedBy`, `port`, `addresses`, `cacheBytes`, `canLendMemory`, `lendMemory`, `ramBytes`), `machines` (each: `id`, `name`, `os`, `address`, `enabled`, `online`, `state` `ready`/`working`/`busy`/`installing`/`problem`/`off`/`paused`/`offline`/`waiting` with `stateText`, `rttMs`, `memory`, `installing` `{tag, progress}`, `version`, `pairedAt`, `lastSeen`), `users` (machines that may use this one: `id`, `name`, `os`, `pairedAt`, `active`), `found` (machines answering on the network, not paired yet), `pool` `{bytes, thisBytes, lentBytes, ready}`, `tag` (this machine's llama.cpp build) and, on the machine itself only, `pairing` (`open`, and while open `code` and `secondsLeft`). |
| POST | `/api/machines/search` | → `found` after asking the network (about 2 s). |
| POST | `/api/machines` | `{"address":"192.168.1.20","code":"123456"}` → 201, the new machine. 409 with a plain reason when it doesn't lend itself or shows no code, 403 for a wrong code, 502 when it can't be reached. |
| PATCH | `/api/machines/{id}` | `{"enabled":false}`: stop (or start again) using it, without forgetting it. |
| DELETE | `/api/machines/{id}` | Forget it (it is asked to forget this one too). |
| POST / DELETE | `/api/machines/pairing` | Show a new six-digit code for 10 minutes / hide it. |
| DELETE | `/api/machines/users/{id}` | Stop that machine using this one (it must pair again). |
| DELETE | `/api/machines/cache` | Delete the model parts other machines sent this one. |

Settings: `lendMachine` (bool), `machineName` (`""` = the computer's name), `lendMemory` (bool; a
PC with an NVIDIA card also lends its RAM). Per model, `ModelSettings.placement`: `"auto"` (default:
across the machines only when the model wouldn't run well on this one alone), `"local"` or `"pool"`.
Models get the fit verdicts `"pool"` and `"pool-partial"` when the machines together hold them.

## The council (0.2)

Several models answer a message one after another, then the chat's model writes the reply with
their answers in front of it (`architect/council.py`).

* Setting `councilModels`: up to 4 model ids (400 for more, or for a value that isn't a list of ids).
  The chat's own model is left out of its council; models that are gone are skipped.
* `Chat.council: true` switches it on for a chat: `POST /api/chats` and `PATCH /api/chats/{id}`
  take `"council": true|false`. Absent = off.
* A council reply's `Message.council` lists what each member answered: `modelId`, `modelName`,
  `status` (`waiting`, `loading`, `thinking`, `writing`, `done`, `error` or `stopped`), `content`
  (at most 16,000 characters), `error` (a plain sentence) and `ms` (loading included).
* The stream sends `{"type":"council","messageId":"...","council":[...]}` (every member) or
  `{"type":"council","messageId":"...","at":1,"answer":{...}}` (one member changed), at most four
  times a second, before the reply's own `delta`s.
* With no members chosen, or none that could answer, the reply comes from the chat's model alone
  and carries a notice saying so. The council sits out while screen control runs in the chat.

## Projects

Chats grouped under instructions and files. Listed in `Status.features` as `"projects"`. Paired
devices may do everything here (a paired device can already set a chat's system prompt and delete
every chat); who did it is recorded (`instructionsBy`, `addedBy`: `"pc"` or a device id).

| Method | Path | Notes |
|---|---|---|
| GET | `/api/projects` | `[]ProjectSummary` `{id, name, description, starred, updatedAt, files, chats}` (`files` and `chats` are counts): starred first, then newest activity |
| POST | `/api/projects` | `{"name":"...","description":"...","instructions":"..."}` (the last two optional) → 201 `Project`. 400 `Give the project a name.` · 409 `You can have up to 200 projects.` |
| GET | `/api/projects/{id}` | `Project` = the summary with `files` as the list `[]ProjectFile` (newest first), plus `createdAt`, `instructions`, `instructionsBy` and `knowledge`. 404 `That project doesn't exist any more.` |
| PATCH | `/api/projects/{id}` | any of `name`, `description`, `instructions`, `starred` → `Project` |
| DELETE | `/api/projects/{id}?chats=keep` | → `{"ok":true}`. `chats=keep` (the default) leaves the project's chats as ordinary chats; `chats=delete` deletes them too. |
| POST | `/api/projects/{id}/files` | `{"name":"Offer roof.pdf","data":"<base64>"}` → 201 `ProjectFile` with `status:"processing"`. See below. |
| DELETE | `/api/projects/{id}/files/{fileId}` | → `{"ok":true}`. 404 `That file isn't in the project any more.` |
| GET | `/api/projects/{id}/files/{fileId}/text?offset=0&limit=20000` | `{"text":"...","offset":0,"total":48211}`: the text the model reads, in pieces. `offset` 0 or more, `limit` 1 to 200,000 (400 outside that; nothing is clamped). |
| GET | `/api/projects/{id}/files/{fileId}/download` | the original bytes, always as a download (see below) |

```json
ProjectFile: {"id": "a1b2c3d4e5f6", "name": "Offer roof.pdf", "kind": "pdf", "sizeBytes": 482113,
              "addedAt": "...", "addedBy": "pc", "status": "ready", "note": "", "textChars": 48211,
              "pages": 14, "truncated": false}
knowledge:   {"mode": "full", "tokens": 12034, "budget": 13107, "contextSize": 32768, "exact": true,
              "modelId": "...", "modelName": "Gemma 4 12B", "canSearch": true}
```

* `status`: `processing` (being read), `ready`, `empty` (no text found) or `failed` (`note` says
  why). While a file is `processing`, read `GET /api/projects/{id}` again every second.
* `knowledge.mode`: `full` (the model reads all the files), `search` (it looks things up in them),
  `auto`, or absent when no model is selected. `exact: false`: `tokens` is an estimate.
  `knowledge` is worked out for the selected model as for a new chat in this project. `mode`,
  `budget` and `canSearch` are present once that model's context size is known (now, or from the
  last time it was loaded); `contextSize` only while it is loaded (or asleep): without it, show
  that a model has to be loaded to see how much of the project it can read.
* In a chat of a project every reply carries the file sources it was given (`kind: "file"`,
  `read: true`): each file when they are read in full, else the passages put in front of the
  message, numbered from 1. A chat whose `projectId` names a project that is gone is answered as
  an ordinary chat and is shown without `projectId`.
* Limits: 200 projects; name 200, description 2,000, instructions 200,000 characters; 50 files per
  project, 20 MB each, 2 GB for all projects together; file names are cleaned and cut to 120
  characters.
* Ids of projects and files look like chat ids (`[a-f0-9]{8,32}`); anything else is a 404.

**Uploading.** The body is JSON of at most 28 MiB (a 20 MB file as base64). The checks run in this
order, so that a device can fill neither memory nor the disk:

1. `Content-Length`: missing → 411; over 28 MiB → 413 `This file is larger than 20 MB.`
2. One upload at a time for the whole PC: another one is running → 409 `Another file is being
   uploaded. Try again in a moment.` (Clients upload one file after the other.)
3. The project's limits, before the body is read: 404 gone · 409 already there, project full or
   too many files waiting to be read · 507 all projects together too large, or the disk almost full.
4. The body: 400 without a name, when `data` is not base64, when the file is empty or of a kind
   Architect can't read (the sentence names the kinds) · 413 when the file itself is over 20 MB · 408
   when the body took more than 5 minutes to arrive.

**Downloading.** A file somebody added is never shown as a page of Architect, whatever it contains:

```
Content-Type: application/octet-stream
Content-Disposition: attachment; filename="Offer roof.pdf"; filename*=UTF-8''Offer%20roof.pdf
Content-Security-Policy: sandbox
X-Content-Type-Options: nosniff
```

`filename` is plain ASCII (other characters become `_`), `filename*` carries the real name; neither
holds quotes, control characters or path separators.

## Artifacts, memory and threads (2.1)

Listed in `Status.features` as `"artifacts"`, `"memory"` and `"threads"` (absent on a 2.0 PC:
then none of these routes exist). A paired device may use all of it; who did something is
recorded (`by`, `startedBy`: `"pc"` or a device id). Like every route that changes something,
`POST`, `PATCH` and `DELETE` need `Content-Type: application/json` (send `{}` when there is
nothing to say).

New in `Status`:

```json
"threads": { "version": 12, "working": "<chat id or empty>", "queued": 1, "waiting": 0, "review": 2 },
"memory":  { "version": 4, "learning": false }
```

`threads.version` goes up whenever a thread changes and whenever a reply starts or ends in a
project chat or a thread: read the project (or the open chat) again then. `review` counts threads
that are ready to look at or have failed. `memory.version` goes up when any note changes;
`learning` is true while Architect updates its memory after a chat.

### Artifacts

The model writes an artifact in its reply as a line `Artifact: <title>` followed by one fenced
code block. The PC keeps it when the reply ends and notes it on the message:
`Message.artifacts = [{id, version, title, kind, language, at}]` (`at`: its place among the
artifacts of the text). The same title in the same chat is a new version of the same artifact.
A client that knows nothing of this simply shows the code block.

| Method | Path | Notes |
|---|---|---|
| GET | `/api/artifacts?chat=<id>` or `?project=<id>` | `{"artifacts": []Artifact}` without contents, newest first; with neither, all of them. `Artifact` = `{id, chatId, chatTitle, projectId?, title, kind, language, version, versions, chars, createdAt, updatedAt}` (`version` = the newest one's number, `versions` = how many are kept); `kind` is `html`, `svg`, `markdown`, `code` or `text` |
| GET | `/api/artifacts/{id}` | the artifact plus `history`: every kept version `{n, content, createdAt, messageId?, modelName?, by?}` (40 at most). 404 when it is gone |
| POST | `/api/artifacts/{id}/versions` | `{"content":"..."}` → 201, the artifact with the new version (an edit by hand). 400 empty · 413 over 1,000,000 characters |
| PATCH | `/api/artifacts/{id}` | `{"title":"..."}` → the artifact |
| DELETE | `/api/artifacts/{id}` | → `{"ok":true}`. Deleting a chat deletes what it made |
| GET | `/api/artifacts/{id}/versions/{n}/view` | the live preview as `text/html` for a frame of Architect's own page (`html` and `svg` only; 404 for other kinds). Served with `Content-Security-Policy: sandbox allow-scripts; default-src 'none'; …`: its scripts run with an origin of their own and can load or reach nothing |
| GET | `/api/artifacts/{id}/versions/{n}/download` | the version as a file (`Content-Disposition: attachment`) |

### Memory

`/api/memory…` is Architect's own memory; `/api/projects/{id}/memory…` is a project's, with the same
routes. A memory is a set of notes, one per subject; a note's text is lines that start with `- `.
With the setting `memory` on, the notes are part of what the model is told before every reply
(a chat in a project gets both memories). With `memoryAuto` on, Architect updates its memory by
itself after a reply, when nothing else is being written.

| Method | Path | Notes |
|---|---|---|
| GET | `/api/memory` | `{scope, enabled, auto, notes: [{id, name, description, updatedAt, chars, facts}], recent: []MemoryChange, folder?}`. `recent` = what was learned or dropped lately, newest first: `{at, action: "remember"\|"forget"\|"tidy", scope, subject, fact, chatId, chatTitle}`. `folder` (where the notes are kept) is sent to the PC only |
| GET | `/api/memory/notes/{note}` | the note with its `text` |
| POST | `/api/memory/notes` | `{"name":"...","text":"..."}` → 201 the note. 400 no name · 409 a note with that name exists, or 100 notes already |
| PATCH | `/api/memory/notes/{note}` | any of `name`, `text` → the note |
| DELETE | `/api/memory/notes/{note}` | → `{"ok":true}` |
| DELETE | `/api/memory` | clears the whole memory → `{"ok":true}` |
| GET | `/api/memory/export` | every note as one Markdown file (a download) |

### The project chat and threads

A project has one chat of its own (`Chat.kind = "project-chat"`). Its model is offered the tools
`start_thread`, `list_threads`, `read_thread`, `message_thread` and `remember`. A thread is a chat
with `kind = "thread"` and a record `Chat.thread`:

```json
{ "state": "working", "task": "…", "checklist": [{"text": "Read the offers", "state": "done"}],
  "result": "", "question": "", "options": [], "note": "", "startedBy": "project-chat",
  "parentId": "<the project chat>", "createdAt": "…", "startedAt": "…", "finishedAt": "…" }
```

`state` is `queued`, `working`, `waiting` (it asked the person something: `question`, `options`),
`review` (finished, not looked at yet), `done`, `failed` or `stopped`. A thread's model is offered
`update_checklist`, `remember`, `finish` and `ask_user`. The PC runs one thread at a time; the
others wait as `queued`. What Architect sends in these chats itself are user messages with
`Message.via` = `"architect:task"` (the task), `"architect:go-on"`, `"architect:report"` (a thread's report
in the project chat) or `"architect:note"`: draw them as notes, not as the person's own words. A
message the person sends in a thread is theirs as in any chat (it answers a waiting question).
In `GET /api/chats`, summaries of these chats carry `kind` and `thread`; leave them out of the
ordinary chat list.

| Method | Path | Notes |
|---|---|---|
| POST | `/api/projects/{id}/chat` | → the project's own `Chat` (made the first time it is asked for) |
| POST | `/api/projects/{id}/threads` | `{"title":"...","task":"..."}` (`title` optional) → 201 the thread's `Chat`, `state: "queued"`. 400 no task · 409 too many unfinished threads in the project |
| POST | `/api/chats/{id}/thread` | `{"action":"stop"\|"resume"\|"done"\|"answer","answer":"..."}` → the `Chat`. 409 `That chat is not a thread.`, or the action does not fit its state |

`ProjectSummary` gains `threads` (not finished) and `review` (ready to look at, or failed), and
`chats` no longer counts these chats. `Project` gains `chatId` (`""` until the project chat was
opened), `threads` (their chat summaries, each with `thread` and `generating`), `artifacts` and
`memoryNotes` (counts). New step kinds in replies: `thread`, `thread-info`, `memory`, `checklist`.
New settings: `artifacts`, `memory`, `memoryAuto` (all `true` by default) and `rainStrength`
(`"quiet"` or `"full"`, beside `digitalRain`).

## Web search

Listed in `Status.features` as `"tools"`. The per-chat switch is `Chat.tools.web`; the master
switch is the setting `webSearch`.

| Method | Path | Notes |
|---|---|---|
| GET | `/api/web/status` | `{"enabled":bool,"providers":[{"id","name","state","message","until"}]}`: `enabled` = the setting `webSearch`; one entry per search service in the order they are tried; `state` = `"ok"`, `"resting"` (it turned Architect away; tried again at `until`), `"unknown"` or `"error"`; `message` is a plain sentence. |
| POST | `/api/web/test` | PC only. `{}` → the same shape after one live query per service, plus `"offline":bool` (nothing answered at all). |

## Thinking

How much the model thinks before it answers. Listed in `Status.features` as `"effort"`; a PC
without it ignores the key and keeps its own setting (the 1.0.x behaviour). The level belongs to a
chat and never reloads the model: it only changes the request the PC makes to llama.cpp.

The levels: `"auto"` (the model's own setting; the default), `"off"`, `"low"`, `"medium"`,
`"high"`. Any other value gets 400 `“effort” must be “auto”, “off”, “low”, “medium” or “high”.`

| Where | Key | Meaning | Absent means |
|---|---|---|---|
| `Chat` | `effort` | The chat's level. `"auto"` is never stored. | Auto. |
| `PATCH /api/chats/{id}` | `effort` | Sets the chat's level (`"auto"` clears it). | Unchanged. |
| `send` / `regenerate` body | `effort` | The level for this reply, and the chat's level from now on. | The chat's level. |
| `Message` (assistant) | `effort` | The level the reply was written with. | Auto, or a 1.0.x reply. |
| `Message` (assistant) | `retryEffort` | Set on a reply that thought until it ran out of room and never answered: the level its Retry offers (`regenerate` with `{"effort": retryEffort}`). | Plain Retry only. |
| `Status.model` | `thinking` | `true`: the loaded model can think; `false`: it can't (show why, offer another model). | Not known yet: offer every level. |
| `Status.model` | `effort` | The levels to offer besides `"auto"` (always offered): `["off","low","medium","high"]` for a model that can think; a model trained on fewer levels may lack `"medium"` or `"low"`; `[]` with `thinking:false`. | Every level. |
| `Model` (`GET /api/models`) | `thinking` | As above, for each model Architect has seen loaded. | Not known. |

`Status.model.thinking` and `effort` come from the last time the model was loaded, so they are
there before it is loaded again. A chat keeps its level when the model changes; a level the new
model doesn't offer is used as the next one up (`medium` on a model with only `low` and `high` is
`high`), and every level is ignored by a model that can't think.

What the PC sends to llama.cpp (`/v1/chat/completions`) for each level, read from the model's chat
template (`/props`). `low`, `medium` and `high` also send `chat_template_kwargs.enable_thinking:
true`, so a model set to Off in its own settings still thinks:

| Level | Model with a thinking switch | Model trained on effort levels |
|---|---|---|
| `auto` | nothing | nothing |
| `off` | `chat_template_kwargs.enable_thinking: false` | the same |
| `low` | `thinking_budget_tokens: min(512, n_ctx/16)` | `reasoning_effort`: the lowest level the template knows |
| `medium` | `thinking_budget_tokens: min(2048, n_ctx/8)` | `reasoning_effort: "medium"`, or the middle level |
| `high` | `thinking_budget_tokens: min(8192, n_ctx/4)` | `reasoning_effort`: the highest level |

A budget comes with `reasoning_budget_message` (a short sentence that ends the thinking when the
budget is used up, so the model goes on to the answer). `n_ctx` is the loaded context size (8192
when not known); no budget is below 64 tokens. Every model call of a reply that uses tools gets the
same fields; when the tools part has to switch thinking off to finish the reply, the level's fields
are dropped for that call.

A reply that thought until it ran out of room ends with an `error` that says so, worded for the
level (`… Try again with less thinking, or start a new chat.`), and `retryEffort` when a lower
level can help.

## Voice typing (2.2)

Listed in `Status.features` as `"voice"`. The person talks instead of typing: the app records
the microphone and sends the audio to the PC about once a second; the PC turns it into text with
whisper.cpp (`whisper-server`, run by Architect on 127.0.0.1) and answers with the text so far, which
the app shows in the message box while the person is still talking. Nothing leaves the PC.

`Status.voice` (absent on an older PC):

```json
"voice": { "enabled": true, "state": "ready", "quality": "best", "model": "Best", "device": "gpu",
           "language": "auto", "running": false, "sessions": 0,
           "message": "", "progress": 0.0, "downloadMB": 0, "note": "" }
```

* `enabled`: the setting `voice` (the microphone in the message box). Off: hide the button.
* `state`: `"missing"` (needs its one-time download; `downloadMB` says about how much), `"installing"`
  (`progress` 0 to 1 and `message`, e.g. `Downloading the voice model… 120 / 610 MB`), `"ready"`,
  `"failed"` (the download failed; `message` says why, and the download can be started again) or
  `"unavailable"` (this PC can't run it; `message` says why: hide the button).
* `quality` (`fast`, `balanced`, `best`) and `device` (`gpu`, `cpu`) are what "Automatic" stands for
  on this PC; `model` is the quality's name. `running`: whisper.cpp is started (it stops by itself
  after 10 minutes without use, which frees its graphics memory for llama.cpp). `sessions`:
  dictations open now. `note`: a sentence to show in Settings, e.g. when the graphics card had no
  room and it runs on the processor.

| Method | Path | Notes |
|---|---|---|
| POST | `/api/voice/install` | `{}` → 202. Downloads whisper.cpp (from github.com/ggml-org/whisper.cpp releases: the CUDA build on an NVIDIA card, else the CPU build) and the voice model (from huggingface.co/ggerganov/whisper.cpp) for the current settings; follow it in `Status.voice`. Any paired device may start it (the microphone offers it). 409 when it is switched off or unavailable. |
| POST | `/api/voice/install/cancel` | `{}` → `{"ok":true}` |
| DELETE | `/api/voice` | PC only. `{}` → `{"ok":true}`: removes the programs and models. |
| POST | `/api/dictation` | `{}` → 201 `Dictation`. Starts a dictation for this device and starts whisper.cpp if needed (loading the model can take a few seconds; the audio sent meanwhile waits). 409 not set up yet or switched off, 429 four dictations are open already. |
| POST | `/api/dictation/{id}/audio` | `{"seq":1,"audio":"<base64>","final":false}` → `Dictation`. `audio`: 16 kHz mono 16-bit little-endian samples, at most 25 seconds per piece (the body at most 1.2 MB); `seq` counts the pieces from 1. A piece sent again with the same `seq` (a retry after a lost answer) is not added twice; a gap gets 409. With `"final": true` (the last piece, may be empty) the whole text is written down and the dictation ends. 404 for a dictation that ended or belongs to another device, 413 after 30 minutes. |
| DELETE | `/api/dictation/{id}` | `{}` → `{"ok":true}`: drops it (✕). |

`Dictation` is `{"id":"<24 hex>","text":"...","partial":"...","seconds":12.5,"language":"en"}`:
`text` is written down for good, `partial` is the best guess for what is being said now (it may
still change), so the message box shows `text + " " + partial`. A dictation without audio for two
minutes is dropped.

How long speech works: Whisper reads at most 30 seconds at a time, so the PC writes the dictation
down in pieces. Each piece of audio is transcribed with what is not yet fixed; after 12 seconds the
text up to the longest pause is fixed (from 24 seconds also without a pause, at Whisper's own
sentence ends), and the fixed text is given to Whisper as context so spelling and punctuation carry
on. Silence is never sent to Whisper, and the phrases it tends to invent for silence ("Thank you.")
and noise tags (`[BLANK_AUDIO]`, `(music)`) are removed.

**Settings** (any device may change them, except `voiceDevice`):

| Key | Type, default | Allowed | Notes |
|---|---|---|---|
| `voice` | bool, `true` | | The microphone in the message box. |
| `voiceQuality` | `"auto"` | `auto`, `fast`, `balanced`, `best` | Fast: base (82 MB), Balanced: small (264 MB), Best: large-v3-turbo (574 MB). Automatic: Best on an NVIDIA card, else Balanced (8 or more processor threads) or Fast. With the language English, Fast and Balanced use the English-only models. |
| `voiceLanguage` | `"auto"` | `auto` or one of 30 language codes (`en`, `es`, `fr`, `de`, …) | Auto: Whisper finds the language and keeps it after 4 seconds of speech. |
| `voiceDevice` | `"auto"` | `auto`, `gpu`, `cpu` | PC only. Where whisper.cpp runs. |

## Architect's voice and voice conversations (2.2)

Listed in `Status.features` as `"talk"`. Talk with Architect and hear it answer, like the Claude
app's voice mode: the app listens (a pause ends the person's turn), the turn is written down on the
PC like voice typing (a dictation, above), sent as a message with `"spoken": true`, and Architect's
reply is said aloud sentence by sentence while it is still being written. Every reply also has
"Read aloud". Architect's voice is Kokoro (82M parameters, Apache-2.0) run by sherpa-onnx in a helper
process on the PC's processor (no graphics memory); nothing leaves the PC.

`Status.speech` (absent on an older PC):

```json
"speech": { "enabled": true, "state": "ready", "message": "", "progress": 0.0, "downloadMB": 0,
            "voice": "af_heart", "speed": "unhurried", "running": false,
            "voices": [{"id": "af_heart", "name": "Heart", "description": "Warm and calm",
                        "accent": "us", "gender": "female"}],
            "languages": ["en", "zh"] }
```

* `enabled`: the setting `talk` (the conversation button and Read aloud). Off: hide them.
* `state`: as `Status.voice.state`: `"missing"` (one-time download of about `downloadMB`),
  `"installing"` (`progress`, `message`), `"ready"`, `"failed"` (`message` says why; start it again)
  or `"unavailable"` (`message` says why: hide the buttons).
* `voices`: the voices to choose from in Settings → Voice; `languages`: what it can say right now
  besides English. Another language's voice (Piper, about 65 to 110 MB; 22 languages) downloads
  the first time a reply in that language is to be said; until it is there, replies in it are
  answered in writing only.

A conversation needs both `Status.voice` and `Status.speech` ready; the button offers one question
that downloads whatever is missing (`/api/voice/install`, then `/api/speech/install`).

| Method | Path | Notes |
|---|---|---|
| POST | `/api/speech` | `{"text":"...","language"?:"zh","voice"?:"af_heart","speed"?:"natural"}` → `audio/wav` (mono 16-bit, 24 kHz for Kokoro). One or two sentences at a time (at most 1,200 characters said; Markdown is read as plain words). `language` picks a voice that speaks it (`""`: English or the chosen voice); `voice` and `speed` default to the settings. 409 switched off, not downloaded yet, or another language's voice is being fetched (the sentence says which), 422 no voice for that language, 413 too long, 503 the helper stopped (it starts again with the next sentence). |
| POST | `/api/speech/warm` | `{}` → `{"ok":true}`: loads the voice now (a conversation is starting), so the first answer isn't late. |
| POST | `/api/speech/install` | `{"language"?:"es"}` → 202. Downloads sherpa-onnx's voice files (Kokoro from github.com/k2-fsa/sherpa-onnx releases, checked against a fixed checksum; with `language`, that language's voice). Any paired device may start it. 409 when switched off or unavailable. |
| POST | `/api/speech/install/cancel` | `{}` → `{"ok":true}` |
| DELETE | `/api/speech` | PC only. `{}` → `{"ok":true}`: removes the voices. |

`send` takes `"spoken": true` for a message said in a conversation: the PC asks the model for an
answer that sounds natural read aloud (warm sentences, usually two to four; no headings, lists,
tables, links or emoji; code is shown in the chat but not read aloud), and the message carries
`spoken: true`.

**Settings** (any device may change them):

| Key | Type, default | Allowed | Notes |
|---|---|---|---|
| `talk` | bool, `true` | | Voice conversations and Read aloud. |
| `speakVoice` | `"af_heart"` | `af_heart`, `bf_emma`, `af_nicole`, `af_bella`, `bf_isabella`, `af_sarah`, `am_michael`, `bm_george`, `am_fenrir`, `bm_daniel` | Architect's voice. Heart: warm and calm. |
| `speakSpeed` | `"unhurried"` | `slow`, `unhurried`, `natural`, `brisk` | How fast Architect speaks. |
| `talkMode` | `"hands-free"` | `hands-free`, `push` | Hands-free: a pause ends your turn. Push: hold the circle while talking. |
| `talkInterrupt` | bool, `true` | | Talking while Architect speaks stops it (hands-free). Off: tap the circle to stop it. |

## Message actions (2.2)

Listed in `Status.features` as `"messages"`. Like the Claude app: copy any message; edit one of
yours and send it again; write any reply again; earlier versions stay, with ‹ 1/2 › to go between
them; a thumbs up or down on a reply, which Architect learns from; delete a message. An app that
doesn't see `"messages"` offers Copy and Retry of the last reply only, as before.

In a project chat or a thread (`Chat.kind`, Architect works there by itself) messages can't be edited
or deleted and versions can't be switched: those routes answer 409 `Messages in a project chat or a
thread stay as they were: …`. Reactions and Copy work everywhere. While a reply is being written,
edit, delete, Retry and switching versions answer 409 (the same sentence as `send`).

New in `Message` (absent when not set):

| Key | Meaning |
|---|---|
| `versionCount` | This place in the chat has 2 or more versions (an edited message of the person's, or a reply written again). At most 10 are kept; the oldest goes first. |
| `version` | Which of them is shown, from 0 (the oldest). Absent with `versionCount`: the newest. |
| `reaction` | On a reply: `{"value":"up"\|"down","reasons":["Too long"],"note":"...","at":"..."}` (reasons only with `down`). |
| `spoken` | On the person's message: it was said in a voice conversation. |

A version is the message and everything that followed it, so going back to version 1 of an edited
message shows the reply it had then, and the rest of that conversation.

| Method | Path | Notes |
|---|---|---|
| POST | `/api/chats/{id}/messages/{m}/edit` | `{"content":"...","effort"?: "..."}` → `{"message": Message, "assistantId": "..."}`, like `send`: the person's message `m` with new words (its pictures stay) is answered again, and the stream follows the new reply. The old message and all that followed it stay as the previous version. 400 empty (and no pictures), 404 `m` is gone or is not the person's. |
| POST | `/api/chats/{id}/regenerate` | New key `"messageId"`: write that reply again (any reply, not only the last); the old one and all that followed it stay as the previous version. Without it, the last reply, as before. |
| POST | `/api/chats/{id}/messages/{m}/version` | `{"version": 0}` → `Chat`: shows that version of the place where `m` is (`m` is the message that carries `versionCount`). 404 no such version. |
| DELETE | `/api/chats/{id}/messages/{m}` | → `Chat`. A message of the person's goes with Architect's reply to it; a reply goes alone. Where `m` has versions, only the one shown goes and the one before it is shown. |
| PUT | `/api/chats/{id}/messages/{m}/reaction` | `{"value":"up"\|"down"\|null,"reasons"?:[...],"note"?:"..."}` → `{"message": Message}`. `null` (or no `value`) takes it back. `reasons` (down only, others are dropped): `Not true`, `Didn't do what I asked`, `Too long`, `Too short`, `Should have searched the web`, `Hard to follow`, `Other`. `note`: at most 500 characters are kept. 409 while that reply is still being written. |

What Architect does with a reaction: the next reply in that chat is told about it (with the reasons and
note, so it can do better at once, or keep doing what was liked); a reply written again after a
thumbs down is told what was wrong. Architect's memory also looks at it like something the person
said, once things are quiet, and keeps what lasts (when Settings → Memory → "Learn from chats" is
on). It stays on the PC like the rest of the chat.

## Screen control and the test report

Listed in `Status.features` as `"screen"`. On a PC where its checks have not passed it simply
stays unavailable (`Status.screen.available` and the 409 sentences say why).

| Method | Path | Notes |
|---|---|---|
| POST | `/api/screen/stop` | `{}` → `{"ok":true}`, also when nothing runs. Any paired device may stop a run. Never answered 423. |
| POST | `/api/screen/check` | PC only. `{}` → `{"ok":bool,"problems":["..."],"message":"...","scaling":125,"at":"..."}` ("Check this PC"). 409 while a run is active. |
| POST | `/api/screen/test` | PC only. `{}` → `{"hits":8,"total":9,"coords":"grid","habit":"","secondsPerAnswer":14.2,"tokensPerScreenshot":920,"verdict":"pass","message":"..."}` ("Test this model": `coords` `grid` or `pixels`; `habit` `""`, `pixels` or `swapped`; `verdict` `pass` or `fail`). 409 when no model is loaded, or it can't see pictures or use tools. |
| GET | `/api/chats/{id}/shots/{run}/{n}.jpg` | PC only, **and** only with the request header `Sec-Fetch-Site: same-origin`, which a page of Architect sends and a program that is merely handed the address (llama-server fetching a picture) does not. The screenshot the model saw after step `n` (`run`: 12 hex characters; `n`: 1 to 3 digits; `Step.shot` is `"<run>/<n>"`). 403, 404. |
| DELETE | `/api/screen/shots` | PC only. → `{"ok":true}`: deletes every stored screenshot now. |
| POST | `/api/diagnose` | PC only. `{}` → `{"path":"...","message":"Saved to your Desktop: Architect test report 2026-12-05.txt"}`. The request stays open while the checks run (minutes). 409 while a reply is being written, a run is active or a report is already being made. |

There is **no route that approves an action**. An action is allowed on the PC's own bar (a key or
a click there) and nowhere else, so a web page, a paired device and a program that talks to this
API can approve nothing.

### 423 Locked

While a screen run is active, these are answered `423` for every caller, the PC included:

* every `POST`, `PUT`, `PATCH` and `DELETE` to `/api/*`, except `POST /api/chats/{id}/stop`,
  `POST /api/screen/stop`, `POST /api/logout` and `POST /api/pair`;
* every `POST`, `PUT`, `PATCH` and `DELETE` to `/v1/*`;
* every request, reads included, to the classic llama.cpp page on port 8687 (it talks to
  llama-server with Architect's own key).

`GET` requests on port 8686 and the event streams go on. The sentence is, on the PC: `Architect is
controlling the screen right now. Stop it first (press Esc), then try again.` and for another
device: `Architect is controlling the PC right now. Stop it (here, or with Esc on the PC), then try
again.` Older apps show it as an ordinary error. (A request without valid sign-in still gets 401.)

### Confirmed on the PC

While the setting `screenControl` is on (whether or not a run is active), these wait for a Yes to a
question that Windows shows on the PC itself, and get `403 Not confirmed on the PC.` after a No, no
answer within 60 seconds, or while another such question is open:

* `POST /api/devices/pair-code` (pairing codes and API keys);
* `POST /api/remote` when it changes the mode, and always with `resolve`;
* `PUT /api/settings` when it changes `remoteMode`, `requireLoginOnPC` or `searxngUrl`.

The caller's right and the request itself are checked first: a paired device (403), a wrong value
(400) and a value sent back unchanged never cause a question. While `screenControl` is off nothing
is asked.

## OpenAI-compatible passthrough

`/v1/*` (e.g. `POST /v1/chat/completions`, `GET /v1/models`) is forwarded to llama-server with
streaming intact. The `"model"` field may be omitted or set to anything: unknown names are
replaced by the current model, so apps that speak the OpenAI API work with
`Base URL = <server>/v1` and an API key (below). A name that is the exact id of an installed
model (as listed by `GET /v1/models`) is passed on unchanged: the router loads that model and,
because only one model is loaded at a time, unloads the current one. The model selected in
Architect stays selected and is loaded again by the next chat message. The client's own `Authorization` and cookies are
never passed on to llama-server.

**Media addresses.** llama-server downloads picture, audio and video addresses in a request by
itself, as a program on the PC. So an address in a `…_url` field (`image_url`, `audio_url`,
`video_url`, as a string or as `{"url": "..."}`) or in the `url` of a media part must be a `data:`
address or a public `http(s)` address on port 80 or 443. Anything on this PC, the home network or
Tailscale, a host name without a dot, another port or scheme, or an address with a user name gets
`400 Architect doesn't fetch media from this PC or your home network. Send the file itself (a data:
address).` That holds for programs on this PC, where public picture addresses keep working. From
another device or with an API key only `data:` addresses are taken (`400 From other devices Architect
takes pictures and other media only as the file itself (a data: address), not as a link.`):
llama-server looks a name up again by itself and follows redirects, so a public-looking address
could still lead it into the home network. A body that starts like JSON is checked whatever its
`Content-Type` says, and refused (400) when it can't be read; anything else (a sound file) is
passed on as it is.

## API keys

An API key lets another app (an editor, a script, an OpenAI-compatible chat app) use Architect
without giving it a device's sign-in. It is a paired device of kind `"api"`.

* **Create** (on the PC only; the web app's Settings → Connect iPhone → **Create an API key**
  does this): `POST /api/devices/pair-code` with `{"kind":"api"}`, then `POST /api/pair` with
  `{"code":"<that code>","name":"My editor","kind":"api"}` → `{"token":"<the key>","device":Device}`.
  No cookie is set, so the browser stays signed in as itself.
* **Shown once.** Only a SHA-256 hash of the key is stored, so it can't be shown again. If a key
  is lost, remove it and create a new one.
* **Use:** `Authorization: Bearer <key>` with base URL `http://127.0.0.1:8686/v1` on the PC, or
  `https://<pc-name>.<tailnet>.ts.net/v1` from other devices (`http://<PC's address>:8686/v1` in
  "Home Wi-Fi only" mode).
* **Limited:** an API key may use `/v1/*`, `GET /api/models` and `POST /api/logout` (which
  deletes the key), plus the public routes. Everything else gets `403` ("This key only works with
  the OpenAI-compatible API (/v1). …").
* **Remove:** Settings → Connect iPhone → Paired devices on the PC (`DELETE /api/devices?id=...`).
  Requests it has in progress stop.
