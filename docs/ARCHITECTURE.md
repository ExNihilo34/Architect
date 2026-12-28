# Architect architecture

Architect is a Python app for Windows that makes llama.cpp feel like a polished chat app:

* **Prompt in under 60 seconds after turning the PC on.** Architect starts at login, opens its chat
  window at once (you can type while the model is still loading) and loads the last model you used.
* **One-click model switching** from the chat window, the iPhone, or the tray icon.
* **Private access from anywhere** through Tailscale (a free private network between your own
  devices). Nothing is opened to the public internet. Every device other than the PC must be
  paired once with a code.
* **iPhone**: a Home Screen web app (free, works today) and a native SwiftUI app (Xcode project
  in `ios/`, needs a Mac to install).
* **Tools (2.0)**: web search with sources, Projects (files + instructions), screen control on
  the PC (off by default, asks before every action), a Thinking level per chat, and messages that
  wait their turn while a reply is written. All local and free: no accounts, no keys.
* **Look and feel**: professional, modern and understated: a calm dark theme with a quiet
  phosphor-green accent as the Matrix nod (design tokens in docs/dev/WEB_UI.md), and a chat layout
  modeled on the Claude app (sidebar of chats, centered composer, model picker in the composer,
  rich markdown, collapsible "thinking"). Architect uses its own name, logo and artwork.

## Big picture

```
 iPhone (web app or native app) ──Tailscale (HTTPS, private)──┐
                                                               │ tailscale serve
 PC: Edge app window / browser ────────────────────────────────┤ → 127.0.0.1:8686
                                                               ▼
                    ┌──────────────────── Architect (Python, asyncio + aiohttp) ─────────────────┐
                    │ gateway: auth, pairing, /api/*, /v1/* proxy, web app (architect/web)       │
                    │ chats: history on the PC + background generation, resumable streams    │
                    │ toolkit + tools/: the tool loop (web search, project files, screen)    │
                    │ projects + extract: project files, read in a child process              │
                    │ websearch + netguard: search services, public-internet-only fetching    │
                    │ screen + winscreen: screen control (PC only, asks before each action)   │
                    │ models: folder scan, GGUF metadata, catalog, presets                    │
                    │ engine: downloads the right llama.cpp build (CUDA / Vulkan / CPU ...)   │
                    │ llamasrv: runs llama-server in router mode, talks to it                 │
                    │ remote: Tailscale serve on/off, LAN option                              │
                    │ tray + winsys: tray icon, start at login, open window, single instance  │
                    └───────────────────────────────┬────────────────────────────────────────┘
                                                    │ http://127.0.0.1:<free port> + secret key
                                                    ▼
                    llama-server router (--models-preset presets.ini --models-max 1)
                    → one child llama-server per loaded model (killed with the router's Job Object)
```

* llama.cpp's own **Llama Chat** UI stays available on the PC at `http://127.0.0.1:8687`
  (a loopback-only proxy that adds the secret key).
* llama-server only listens on 127.0.0.1 and always requires a key only Architect knows
  (`--api-key-file`). Before any request carries that key, Architect checks that the program
  listening on the port is the llama-server it started itself (`llamasrv.listener_owner`: the
  port's owning process and Architect's Job Object on Windows). If another program took the port,
  the key is never sent to it: Architect moves to another port, or the start fails with a plain
  message. Requests with the key (Architect's own and the ones it forwards for `/v1` and the
  classic page) are also held back while llama-server starts, restarts or stops, from the
  moment its process is gone.

## Why router mode

llama-server (b7218+, Dec 2025) has a router mode: started without `-m`, it lists models from a
preset INI (`--models-preset`) and the Hugging Face cache, loads/unloads them on request
(`POST /models/load|unload`), downloads new ones (`POST /models`), streams progress
(`GET /models/sse`) and routes each OpenAI request by its `"model"` field. `--fit` (on by
default) picks GPU layers and context to fit the GPU. Architect writes the preset INI from what it
finds on disk plus your per-model settings. See `docs/dev/research/llamacpp-server.md`.

## Folders (Windows)

| What | Where |
|---|---|
| Program (installer) | `%LOCALAPPDATA%\Programs\Architect\Architect.exe` (PyInstaller one-folder build) |
| Data | `%LOCALAPPDATA%\Architect\` (`config.json`, `devices.json`, `presets.ini`, `internal.key`, caches) |
| Chats | `%LOCALAPPDATA%\Architect\chats\<id>.json` |
| Logs | `%LOCALAPPDATA%\Architect\logs\` |
| llama.cpp builds | `%LOCALAPPDATA%\Architect\engine\<tag>-<backend>\` |
| Voice typing (2.2) | `%LOCALAPPDATA%\Architect\voice\engine\<tag>-cuda\` or `<tag>-cpu\` (whisper.cpp) and `voice\models\` (Whisper models) |
| Architect's voice (2.2) | `%LOCALAPPDATA%\Architect\speech\<voice pack>\` (Kokoro, and Piper voices for other languages) |
| Downloaded models | llama.cpp's cache = Hugging Face hub cache (`%USERPROFILE%\.cache\huggingface\hub` unless `LLAMA_CACHE`/`HF_HOME` say otherwise) |
| Your own GGUF files | folders in Settings (defaults: `%USERPROFILE%\Models`, `%USERPROFILE%\.lmstudio\models`, `%USERPROFILE%\Downloads`) |

`ARCHITECT_LOCALAI_HOME` (or `--home`) overrides the data folder (tests, portable use). The old
name `ARCHITECT_HOME` still works, but only for a folder that doesn't exist yet or holds nothing but
Architect's own files, because Architect Database and Instant Client set `ARCHITECT_HOME` to their own
program folder. Linux/macOS run headless (no tray) for development and CI.

## Startup sequence (the 60-second promise)

1. Windows login runs `Architect.exe --autostart` (HKCU `Run` value `Architect`).
2. Single-instance check (named mutex `Local\ArchitectLocalAI`; a custom data folder gets its own
   name). A second copy opens the window and exits.
3. Load `config.json`, start the gateway on 127.0.0.1:8686 **immediately**.
4. Open the chat window (Edge `--app` window, else the default browser). The page works at once;
   a message typed before the model is ready is queued and sent automatically.
5. Write `presets.ini` from the cached model list, start the llama-server router, wait for
   `/health`, then `POST /models/load` the last-used model.
6. In the background: refresh hardware info, rescan model folders (rewrite presets +
   `GET /models?reload=1` only if something changed), check Tailscale, check for llama.cpp
   updates (once a day; a week after an install, the newest build out for a day is installed
   while Architect has nothing to do, see docs/API.md, "llama.cpp updates itself").

Architect also updates itself from its GitHub releases (docs/dev/SELF_UPDATE.md): on Windows its
Setup runs over the old copy, closes the running Architect (`Architect.exe --quit`, then
`taskkill`), removes the old `_internal` folder and copies the new files; the data folder is
not touched.

## Staying reachable

A phone can only reach a PC that is awake, and Windows counts only keyboard and mouse use as
activity. While remote access is on and the PC runs on mains power, and while a reply is being
written, Architect therefore holds a Windows power request (`winsys.KeepAwake`, decided by
`main.wants_awake`) so the idle timer doesn't put the PC to sleep. The remote-access part can be
switched off (Settings → Remote access → "Keep this PC awake", setting `keepAwake`, on by
default). It never overrides the user: Start → Sleep, the power button and a closed laptop lid
still put the PC to sleep. docs/SETUP.md, "Keeping the PC awake", tells owners what to change in
Windows for those cases.

The clients cope with the connection going away and coming back: the web app reads the chat list
again every 15 seconds while it is visible and whenever it gets focus or the device wakes (so a
chat changed from another device catches up), reconnects a reply stream that has been silent for
50 seconds (the PC sends at least a `: ping` every 20), and retries a settings save once after a
409 by loading the settings again.

## Security model

* Gateway listens on 127.0.0.1 only (plus 0.0.0.0 in the optional "Home Wi-Fi only" mode).
* Remote access = `tailscale serve` (tailnet-only HTTPS). Never Tailscale Funnel. The share
  outlives Architect: Architect removes it when remote access is turned off, and the uninstaller removes
  it too (`Architect.exe --cleanup-remote`). Both only touch a share that points at Architect's own port.
* **Local trust**: a request counts as "this PC" only if it comes from a loopback address, its
  Host header is `127.0.0.1:<port>`, `localhost:<port>` or `[::1]:<port>` (the port it arrived
  on), it has no proxy or forwarding header (`X-Forwarded-*`, `Forwarded`, `X-Real-IP`, `Via`,
  `Tailscale-*`), **and** the program that opened the connection runs as the same Windows user
  as Architect. Loopback is shared by every account and service on the PC, so Architect looks up the
  connecting process (`GetExtendedTcpTable`) and compares its user with its own; a program of
  another user or a service must pair like any other device. (Linux checks the socket's owner
  in `/proc/net/tcp`, macOS in the kernel's list of TCP sockets, `sysctl net.inet.tcp.pcblist_n`,
  which must also show Architect's own end of the connection as its own. Where the system can't
  be asked, the address rules alone decide and a warning is logged.) The relays to other
  machines (docs/dev/MACHINES.md) serve only the same user's programs, by the same check.
  `tailscale serve` keeps the `.ts.net` Host and adds `X-Forwarded-For`, so its requests always
  need pairing. Settings → "Require pairing on this PC too" turns local trust off.
* **Pairing**: the PC shows a code `ABCD-EFGH` (+ QR). Codes are random (40 bits), expire after
  10 minutes, can be redeemed at most 3 times (Safari + Home Screen app + native app; a code
  for an API key only once), and at most 4 are open at once. Wrong codes are limited to 10 per IP address per 10 minutes. When
  300 wrong codes arrive within 10 minutes from all addresses together (someone guessing from
  many addresses), every open code is cancelled; pairing itself is never blocked, and a new code
  made on the PC works at once. Redeeming yields a device token (32 random bytes; only its
  SHA-256 is stored in `devices.json`), sent to a browser as an HttpOnly, SameSite=Strict cookie
  `architect_token` (Secure on HTTPS) and returned in JSON for the native app
  (`Authorization: Bearer <token>`; the app and API keys are not handed the cookie).
  A browser paired on the PC itself (possible when "Require pairing on this PC too" is on) gets a
  token that is accepted only from this PC (`"localOnly": true` in `devices.json`), as a cookie
  or as a Bearer token: browsers send a cookie for 127.0.0.1 to every local port, so another
  account's web server on the PC could otherwise collect and reuse it. A browser paired on
  the PC by Architect 1.0.0 is tied to the PC the first time its cookie arrives from the PC.
* **PC-only actions**: making pairing codes and API keys, renaming or removing other devices,
  remote access, installing llama.cpp, the llama.cpp program and version, "Start with Windows",
  "Require pairing on this PC too" and adding model folders can only be changed from the PC itself
  (a paired device gets 403). The same holds for everything that shows what is on the PC's disks:
  looking for models and the folder dialog. See docs/API.md, "PC-only actions".
* **API keys** for other apps are devices of kind `api`, made on the PC and shown once. They may
  only use `/v1/*`, `GET /api/models` and `POST /api/logout`.
* Devices and API keys can be renamed or revoked in Settings. Revoking ends that device's open
  streams too: `/v1` responses re-check access every 2 seconds and stop (dropping the connection
  to llama-server, which stops generating), and Architect's own event streams stop at their next
  event or keep-alive ping (within 20 seconds).
* **DNS rebinding**: a request on loopback whose Host names Architect's port under another name
  (a web page that pointed its own domain at 127.0.0.1) is refused with 403 on every route.
* **Cross-site requests**: requests authenticated by cookie or local trust are refused (403)
  when they carry a foreign `Origin` or the browser marks them as started by another site
  (`Sec-Fetch-Site: cross-site` or `same-site`), even a plain GET. Unsafe methods must also
  carry an `Origin` equal to the request's own origin and a JSON content type (programs on the
  PC may leave out `Origin` on `/v1/*`). Bearer requests can't be forged by a web page and pass.
* Headers: strict CSP (`default-src 'self'`), `X-Frame-Options: DENY`,
  `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`.

## Tools (2.0)

A reply that may use tools is a short loop (`architect/tools/loop.py`): Architect sends the chat with
the tools the reply may use, llama.cpp's own tool-call parser turns the model's call into JSON,
Architect runs the tool, adds its result and asks again, until the model answers in text or a limit
is reached (rounds, actions, time, context). `architect/toolkit.py` decides per reply which tools are
offered (`RunPlan`), sized for local models of 27B to 35B: few tools, short descriptions, results
capped to the room left in the context.

* **Web search** (`websearch.py`, `tools/web.py`): the owner's own SearXNG if set, then
  DuckDuckGo's and Mojeek's plain pages, then Wikipedia. Pages are fetched by Architect itself,
  turned into text (`pagetext.py`) and cut to fit. `netguard.py` lets the tools reach the public
  internet only: never this PC, the home network or Tailscale (every resolved address and every
  redirect is checked, and the gateway refuses any request that carries the tools' User-Agent).
* **Projects** (`projects.py`, `extract.py`, `textindex.py`, `tools/files.py`): files are read
  into text in a child process with memory and time limits. A chat in a project gets the
  instructions and, when they fit (`Project.knowledge`), all files; otherwise a search over them.
* **Prompt injection**: everything from outside (pages, files, the screen) reaches the model only
  inside a wrapper with a fresh random mark, after `defang` has broken anything that could be
  read as one of the model's control tokens (checked against the real tokenizer by the test
  report). Tool results never go into the next reply's context again; only the answer does.
* **Screen control** (`screen.py`, `winscreen.py`; design 6): PC only, off until switched on in
  Settings after "Check this PC" and "Test this model". One action at a time, each checked
  against fixed rules (Architect's own windows, administrator programs, password managers and the
  like are refused and blacked out in screenshots) and shown on a bar on the PC, where only the
  person at the PC allows it: a key press (`F8`) or a click on the bar's Allow. Neither the model's
  own input nor any API route can approve an action. (A program already running as the same
  Windows user could fake a key press; Architect doesn't claim to stop that, as such a program could
  do anything that user can anyway.) While a run is active the API refuses every change with 423
  except Stop.
* **Thinking level**: per chat (`effort`), sent to llama.cpp as `enable_thinking` and a thinking
  budget, or the template's own trained levels (docs/API.md, "Thinking").
* **The queue**: messages sent while a reply is being written are stored in the chat
  (`Chat.queue`) and sent one by one when a reply ends well (not after Stop, an error or a
  restart). "Send now" stops the reply and sends at once.
* **Test report** (`diagnose.py`): Settings → About → "Save a test report" runs the checks only
  the owner's PC can answer and saves a text file without chat text to the Desktop.

## Artifacts, memory and threads (2.1)

Three additions, all kept as plain files on the PC and none tied to a model:

* **Artifacts** (`artifacts.py`): a reply makes one by writing a line `Artifact: <title>` and
  one fenced code block, so no tool calling is needed and an old client just shows the code.
  When a reply ends, `App._seal_reply` keeps what it made with its versions
  (`%LOCALAPPDATA%\Architect\artifacts`). A preview is served as a document that may run its own
  scripts but has an origin of its own and can load or reach nothing (`ARTIFACT_CSP`).
* **Memory** (`memory.py`, `memkeeper.py`): Architect's own memory and one memory per project,
  each a folder of Markdown notes with an index (`%LOCALAPPDATA%\Architect\memory`). The notes
  are part of the system message of every reply. After a reply, when nothing else needs the
  model, the keeper asks the loaded model whether the person's own messages hold anything
  worth keeping, and records every change with the chat it came from. Only the person's own
  words are read, so a web page or a file cannot plant a memory.
* **Threads** (`threads.py`): a project has a chat of its own whose model can start threads:
  chats that work on one task by themselves. The `ThreadRunner` runs one at a time (one model
  is loaded at a time), sends each its task, says "go on" after every reply until the model
  calls `finish`, asks the person something or runs out of rounds, and then reports to the
  project chat, whose model answers the report. A reply the person asked for always comes
  first: it interrupts a thread's reply, which is written again afterwards. Every thread's
  state is in its chat file, so a restart loses nothing. Threads share what they learn through
  the project's memory, which is why it survives a switch of model.

## Voice typing (2.2)

`voice.py` turns speech into text on the PC with whisper.cpp. The microphone button of the web
app (any browser, the PC's or a phone's) and of the iPhone app records 16 kHz mono audio and sends
it about once a second (`POST /api/dictation/{id}/audio`, base64 in JSON like every other change);
the answer is the text so far, shown in the message box while the person talks.

* **The program**: `whisper-server` from the releases of ggml-org/whisper.cpp (the CUDA build on
  an NVIDIA card, else the CPU build with OpenBLAS), with a Whisper model from Hugging Face
  (large-v3-turbo on a graphics card, small or base on the processor). Both are downloaded once,
  when the person first presses the microphone or in Settings → Voice. Architect starts it on
  127.0.0.1 when someone begins to speak, in the same kind of job object as llama-server, and
  stops it after 10 minutes without use so its graphics memory goes back to llama.cpp. When the
  card has no room for it, it starts again on the processor (`-ng`).
* **Long speech**: Whisper reads 30 seconds at most, so each dictation keeps its audio and a
  point up to which the text is fixed. Every piece of audio triggers a pass over the open part;
  once that is 12 seconds long, the audio up to the longest pause (by loudness) is written down
  for good and the rest stays open, so text appears within a second or two however long the
  person talks (up to 30 minutes). The fixed text is Whisper's prompt for what follows.
* **What it never does**: send silence to Whisper (it invents "Thank you."), keep its typical
  inventions and noise tags, or let one device add to or read another's dictation.

## Architect's voice and voice conversations (2.2)

`speech.py` makes Architect's speaking voice on the PC. A voice conversation is three parts that
already exist working together: voice typing hears the person (a dictation per turn), the chat
answers (the message carries `spoken: true`, and the reply is asked to sound natural read aloud),
and `speech.py` says the reply sentence by sentence while it is still being written.

* **The voice**: Kokoro (82M parameters) for English and Chinese, Piper voices for 22 other
  languages, run with sherpa-onnx 1.13.8 (a Python package inside Architect; version 2.0 lacks the
  phonemizer Kokoro needs). Downloaded once from sherpa-onnx's GitHub releases, checked against
  fixed checksums. It runs on the processor and never takes graphics memory from the model.
* **A process of its own**: `Architect.exe --speak-worker <port>` serves `POST /speak` on 127.0.0.1
  with a random token. A crash in the speech engine can't take Architect down, and making a sentence
  doesn't hold up the rest. Started when a conversation begins (`/api/speech/warm`), stopped after
  10 minutes without use.
* **The apps do the timing**: the web app (`ui/talk.js`, `ui/speaker.js`) and the iPhone app
  (`TalkController`, `Speaker`) listen with one microphone for the whole conversation, decide when
  a turn starts and ends by loudness (`TurnDetector`, which learns the room's noise), cut the
  reply into sentences as it streams (code is never read), fetch the next sentences while one
  plays, and stop everything when the person talks over Architect. The iPhone plays Architect's voice
  through the same audio engine as its microphone with voice processing on, so the echo of
  Architect's own voice is taken out of what the microphone hears.

## Message actions (2.2)

Edit, Retry of any reply, versions, delete and reactions live in `chats.py`. A place in a chat with
more than one version stores them on its first message (`alts`: each version is that message and
everything after it; `alt`: the one shown). The API never shows `alts`: a message there carries
`versionCount` and `version`, and the chat's `messages` are the version shown. At most 10 versions
are kept per place. A reaction (`reaction` on a reply) is saved with the chat; the next reply in
that chat is told about it, a reply written again after a thumbs down gets what was wrong
(`RETRY_GUIDE`), and the memory keeper looks at it like something the person said. Project chats
and threads refuse edits and deletes (they are the record of what Architect did).

The apps keep the page steady while a reply is written: the person's message is placed at the top
of the screen and blank space below a short reply keeps it there, so the reply can be read from its
start; the page never follows the end of the reply.

## Modules

| Module | Job |
|---|---|
| `architect/schema.py` | JSON shapes (TypedDicts), `Backend` protocol, `UserError`. |
| `architect/config.py` | Paths, `config.json` (atomic writes), defaults. |
| `architect/procutil.py` | Hidden helper processes, Job Objects (kill process trees). |
| `architect/hardware.py` | CPU / RAM / GPU / VRAM detection, backend recommendation. |
| `architect/engine.py` | Find / download / install / update llama.cpp builds. |
| `architect/gguf.py`, `architect/models.py` | GGUF metadata, folder scan, names, catalog, fit verdicts. |
| `architect/llamasrv.py` | Router supervisor, preset writer, router + chat streaming client. |
| `architect/chats.py` | Chat files + background generation manager, the queue. |
| `architect/toolkit.py`, `architect/tools/` | Which tools a reply gets; the tool loop; web, file and screen tools; `defang`. |
| `architect/websearch.py`, `architect/pagetext.py`, `architect/netguard.py` | Search services, page text, public-internet-only connections. |
| `architect/projects.py`, `architect/extract.py`, `architect/textindex.py` | Projects, reading files into text, searching them. |
| `architect/screen.py`, `architect/winscreen.py` | Screen control: rules, the bar, pictures; the Windows side. |
| `architect/diagnose.py` | "Save a test report". |
| `architect/artifacts.py` | Artifacts: finding them in a reply, keeping their versions, the preview document. |
| `architect/memory.py`, `architect/memkeeper.py` | Architect's and each project's memory (Markdown notes); learning after a reply. |
| `architect/threads.py` | The project chat's and the threads' tools; the runner that makes threads work by themselves. |
| `architect/voice.py` | Voice typing: downloading whisper.cpp and its model, running `whisper-server`, dictations of any length. |
| `architect/speech.py` | Architect's voice: downloading Kokoro and Piper voices, the `--speak-worker` helper process, cleaning text to be said. |
| `architect/remote.py` | Tailscale status / `serve`, LAN addresses. |
| `architect/gateway/` | aiohttp server: auth, pairing, API, proxies, static web app. |
| `architect/winsys.py`, `architect/tray.py` | Start at login, window opening, single instance, tray icon. |
| `architect/app.py` | Wires everything; implements `Backend`. |
| `architect/main.py` | Command line + startup. |
| `architect/web/` | The web app (plain HTML/CSS/JS, no build step). |
| `tools/mockllama.py` | Fake llama-server router for tests and UI work. |
| `tools/mockwhisper.py` | Fake whisper-server for tests and UI work (it "hears" tone bursts as numbered words). |
| `tools/e2e_real.py` | What CI runs against the real thing: a real llama.cpp build and model (chat, the test report, the tool loop, a Thinking level, a project, the queue, 2.1's memory, artifacts and a thread, and 2.2's voice typing with real speech), llama.cpp's live release list (a download for every graphics card), the built Architect.exe and the installer (install, upgrade, uninstall). |
| `packaging/` | PyInstaller spec, Inno Setup installer, icons. |
| `ios/` | Native SwiftUI iPhone app (Xcode project). |
