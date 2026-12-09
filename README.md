<p align="center">
  <img src="architect/web/icons/icon-192.png" width="96" height="96" alt="Architect logo">
</p>

<h1 align="center">Architect</h1>

<p align="center">Your own private AI, running on your own computers, joined together so bigger models fit. Chat from any of them, your iPhone, or anywhere.</p>

<p align="center">
  <img src="docs/images/desktop.png" width="640" alt="Architect on the PC">
  &nbsp;
  <img src="docs/images/phone.png" width="180" alt="Architect on an iPhone">
</p>

Architect makes [llama.cpp](https://github.com/ggml-org/llama.cpp) effortless on Windows and on Macs,
and joins your computers so that their memory adds up: a model too big for any one of them runs
across them. It installs and updates llama.cpp for you, finds the AI models already on your
computer (or downloads good ones that fit your hardware), and gives you a calm, modern chat app
that opens by itself when you sign in. Everything runs on your own computers: nothing you type is
sent to an AI company.

* **Join your computers.** Pair your PCs and Macs with a six-digit code (**Settings → Machines**)
  and their memory adds up, so models too big for one of them, like GPT-OSS 120B, run across
  them. Any number of machines, of any size, Windows and Mac mixed. See
  [docs/MACHINES.md](docs/MACHINES.md).
* **A council of models.** Switch on **Council** in a chat (the **+** next to the message box):
  up to four models answer first, then your chosen model reads their answers and writes the
  reply from the best of them.
* **Chatting within a minute of turning on your PC.** Architect starts with Windows, opens the chat
  window right away and loads your last model in the background. You can type immediately; your
  first message is answered as soon as the model is ready.
* **Switch models in one click**, from the model picker in the message box or the tray icon. Architect
  unloads the old model and loads the new one for you, and remembers your choice.
* **Your iPhone too.** Add Architect to your iPhone's Home Screen in a few taps, or build the native
  iPhone app with Xcode. Chats are stored on the PC, so every device sees the same history.
* **From anywhere, safely.** With the free [Tailscale](https://tailscale.com) app, your phone
  reaches your PC over a private encrypted network. Architect is never exposed to the open internet,
  and every new device has to be paired with a short-lived code shown on the PC.
* **Works with other apps.** Architect offers the standard OpenAI-style API, so other chat apps, code
  editors and scripts can use your local models too, each with its own API key.
* **Tools, like the Claude app.** The model can search the web and read pages (with numbered
  sources you can open), answer from your own files in **Projects**, and, on the PC only and when
  you switch it on, use the mouse and keyboard for short jobs, asking you before every single
  action. Everything stays free: no accounts, no keys, nothing to pay.
* **You decide how hard it thinks.** The **Thinking** button in the message box offers Auto, Off,
  Low, Medium and High for models that can think before they answer.
* **Type while it answers.** Messages you send while a reply is being written line up and go out
  one after another. **Send now** stops the reply and sends that message at once.
* **Talk instead of typing.** Press the microphone in the message box, on the PC, the phone or the
  iPhone app, and your words appear as you speak, however long you talk. Your PC turns speech into
  text with [whisper.cpp](https://github.com/ggml-org/whisper.cpp); your voice never leaves it.
* **Talk with Architect.** The sound-wave button starts a voice conversation, like the Claude app's
  voice mode: you talk, Architect answers out loud in a warm, calm, natural voice, and you can talk
  over it to interrupt. Any reply can also be **read aloud**. Architect's voice runs on your PC too.
* **Copy, edit, retry, rate and delete messages**, like the Claude app. Edit a message and send it
  again, or retry any reply: the earlier versions stay, with **‹ 1/2 ›** to go between them. A
  thumbs up or down (with what was wrong, if you like) teaches Architect what you prefer.
* **Read while it writes.** Your message moves to the top of the screen and the reply grows below
  it; the page stays still, so you can read from the start while the rest is written.

## Install (Windows 10 or 11)

On a Mac (Apple silicon, macOS 13 or newer), download the file ending in **-macOS.dmg** instead
and follow [docs/SETUP-MAC.md](docs/SETUP-MAC.md).

1. Open the [latest release](https://github.com/ExNihilo34/Architect/releases/latest) and download
   the file whose name starts with **Architect-Setup** and ends in `.exe`.
   * Architect is new and its installer is not signed with a paid certificate, so your browser may
     hold the download back and say the file *"isn't commonly downloaded"*. Open the browser's
     list of downloads, click **…** next to the file and choose **Keep** (Microsoft Edge then
     asks once more: **Show more → Keep anyway**).
2. Open it. For the same reason Windows may say *"Windows protected your PC"*: click
   **More info**, then **Run anyway**.
3. Architect opens and walks you through three steps: it checks your PC, installs llama.cpp (one
   click; the right version for your graphics card is chosen for you) and helps you pick a model.
   You can use models you already have (Architect looks for them on your PC, in LM Studio, Jan and
   other AI apps too, or you point it at their folder) or download a new one.

Prefer not to install? Download the file ending in **-portable.zip** instead, unzip it anywhere
and run `Architect.exe`. A portable copy behaves like an installed one: it starts with Windows and
keeps your chats and settings in `%LOCALAPPDATA%\Architect`, not in its own folder. It has no
uninstaller, so before you delete its folder follow
[Removing a portable copy](docs/SETUP.md#removing-a-portable-copy).

## Updating Architect

Architect updates itself (since 2.1.1). It looks for a new version on GitHub a few minutes after it
starts and every few hours after that, downloads it in the background, checks it, and installs it
the next time it has had nothing to do for ten minutes. It closes, updates and opens again by
itself, in about half a minute. Your chats, models, settings and paired devices are all kept.

**Settings → About → Updates** shows what's new, has **Check now**, lets you choose
**Automatically**, **Ask me** or **Off**, and offers to **go back** to the version you had before.

Coming from 2.1.0 or older? Install the newest version once by hand: download its **Architect-Setup**
file from the [latest release](https://github.com/ExNihilo34/Architect/releases/latest) and open it (no need to
uninstall or quit Architect first). More detail, also for the portable copy, is in
[docs/SETUP.md](docs/SETUP.md#6-updating-architect).

## Use it on your iPhone

The step-by-step guide is in **[docs/SETUP.md](docs/SETUP.md)**. In short:

1. Install **Tailscale** on the PC and the iPhone and sign in to both with the same account.
2. In Architect, open **Settings → Remote access** and choose **Tailscale**.
3. Open **Settings → Connect iPhone** and scan the code with the iPhone's camera.
4. In Safari, tap **Share → Add to Home Screen**. Architect now opens like an app.

There is also a native iPhone app in [`ios/`](ios/README.md) for chatting, switching models, web
search, Projects and the Thinking level, built with Xcode on a Mac. It is free to install on your own phone (it needs re-installing every
7 days with a free Apple account).

## Use Architect from other apps

Many apps can talk to an AI through the "OpenAI API": code editors, scripts, and chat apps that
let you choose your own server. They can use the models on your PC too. Each app gets its own
API key, a password just for that app.

1. On the PC, open **Settings → Connect iPhone**. Under **Other apps**, click **Create an API key**.
2. Give the key a name you'll recognise (for example the app's name) and click **Create key**.
3. Click **Copy** and paste the key into the other app where it asks for an API key. Architect shows
   the key only once; if you lose it, remove it and create a new one.
4. In the other app, set the **base URL** to the address Architect shows: `http://127.0.0.1:8686/v1`
   for apps on this PC, or your PC's Tailscale address followed by `/v1` (for example
   `https://my-pc.tail1234.ts.net/v1`) for your other devices. If the app asks for a model
   name, any name works: Architect answers with the model you have selected. One exception: if the
   app names one of your installed models exactly (some apps let you pick from a list), Architect
   loads that model for the app and unloads yours, because only one model is loaded at a time.
   Your own next message then waits a moment while your model loads again.

An API key only works with this API: it can't read your chats or change your settings. Your keys
are listed under **Paired devices**, where you can remove one at any time.

## Everyday use

| You want to… | Do this |
| --- | --- |
| Start a new chat | **New chat** at the top of the sidebar, or `Ctrl+Shift+O` |
| Switch models | Click the model name in the message box |
| Free your graphics card (e.g. for a game) | Model picker → **Unload model**, or right-click the tray icon |
| Get more models | Model picker → **Get more models…** |
| Stop a reply | The square button, or `Esc` |
| Send another message while it answers | Type it and press `Enter`: it waits above the message box. **Send now** sends it at once, the pencil changes it, the **×** removes it |
| Let the model search the web | **+** in the message box → **Web search** (for this chat). **Settings → Tools** switches it on for new chats |
| Make it think more, or less | The **Thinking** button next to the model name: Auto, Off, Low, Medium or High |
| Talk instead of typing | The **microphone** in the message box. The first time, Architect asks to download voice typing (about 1.2 GB with an NVIDIA card, less without). Talk, then **✓** keeps the text to edit, the arrow sends it, **✕** throws it away |
| Have a conversation out loud | The **sound-wave** button in Send's place (when the box is empty). Talk; pause when you're done; Architect answers out loud. Talk or tap the circle to interrupt, **✕** ends it |
| Hear a reply | The **speaker** under the reply (**Read aloud**) |
| Change what you asked | Your message → the **pencil** (on the iPhone: press and hold it → **Edit**), change it, **Send**. **‹ ›** goes back to the earlier version |
| Get another answer | **Retry** (↻) under any reply. The earlier answer stays: **‹ ›** |
| Tell Architect what was good or wrong | 👍 or 👎 under a reply. 👎 asks what went wrong (pick a reason, add a note if you like); Architect takes it into account from the next reply on |
| Remove a message | The **trash can** (on the iPhone: press and hold → **Delete**). Your message goes with Architect's reply to it |
| Give the model your files and instructions | **Projects** in the sidebar → **New project**, then add files (PDF, Word, text and more) and start a chat in it |
| Let the model use the mouse and keyboard (PC only) | First **Settings → Tools → Screen control**: **Check this PC**, **Test this model**, then switch it on. Then **+** → **Screen control** in a chat |
| Quit Architect | Right-click the tray icon (bottom-right of the screen) → **Quit Architect** |

### Artifacts, threads and memory (2.1)

* **Artifacts.** Pages, documents, programs and drawings the model writes open beside the chat,
  with a live preview, versions, editing and download.
* **Projects that work by themselves.** Each project has its own chat. Tell it what you need and
  it starts **threads**: chats that work through a task on their own with a checklist, ask you
  when they must, and report back. Threads take turns, because the PC runs one model at a time.
* **Memory.** Architect keeps its own notes about you and about each project, updates them after
  chats, and reads them before it answers, whichever model is loaded. You can read and edit
  every note in **Settings → Memory**.

Step by step: [docs/SETUP.md](docs/SETUP.md#5a-2-artifacts-threads-and-memory-new-in-21).

### Voice typing (2.2)

Press the microphone in the message box and talk: the words appear in the box while you speak,
and you can talk for as long as you like (up to 30 minutes at a time). Press **✓** to keep the
text and edit it, the arrow to send it, **✕** to throw it away. It works in the PC's chat window,
in a phone's browser and in the iPhone app; a phone sends the sound to your PC, so it is just as
accurate there. The speech recognizer is [whisper.cpp](https://github.com/ggml-org/whisper.cpp),
downloaded once and run by Architect on your PC (on an NVIDIA graphics card when you have one), so
nothing you say goes anywhere else. **Settings → Voice** picks the quality and the language.
Step by step: [docs/SETUP.md](docs/SETUP.md#5a-3-voice-typing-new-in-22).

### Voice conversations and message actions (2.2)

* **Talk with Architect.** Press the sound-wave button (it takes Send's place while the message box is
  empty). Talk whenever you like and pause when you're done: your words are written down on your
  PC, sent, and Architect answers out loud, sentence by sentence while it is still writing. Talk over
  it, or tap the circle, to interrupt. In **Settings → Voice**, **Taking turns** can be **Hold to
  talk** instead (hold the circle while you talk), and you choose Architect's voice (ten to choose
  from; the default is warm and calm) and how fast it speaks. Everything you say and everything
  Architect says stays on your PC: the voice ([Kokoro](https://huggingface.co/hexgrad/Kokoro-82M),
  run by [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)) is a one-time download of about
  330 MB and runs on the processor, so it never takes graphics memory from your model.
* **Read aloud** under any reply says it in Architect's voice. Code is shown, not read.
* **Message actions.** Copy any message. Edit one of yours and send it again, or **Retry** any
  reply: the earlier version and everything after it are kept, and **‹ 1/2 ›** goes between them.
  👍 or 👎 a reply (👎 asks what went wrong): the next reply in the chat takes it into account,
  and Architect's memory learns what you like. Delete a message, and Architect's reply goes with it. In
  a project's own chat and its threads, which are the record of what Architect did, messages can't be
  edited or deleted.
* **Read while it writes.** When you send a message it moves to the top of the screen and the reply
  grows below it. The page no longer follows the end of the reply, so you can start reading at
  once; the round arrow at the bottom jumps to the end when you want it.

Step by step: [docs/SETUP.md](docs/SETUP.md#5a-4-voice-conversations-and-message-actions-new-in-22).

### Tools, said honestly

* **Web search** asks DuckDuckGo, Mojeek and Wikipedia (or your own SearXNG, if you have one),
  with no account and no key. Only the search words the model writes and the pages it opens
  leave your PC, never your chat itself. Small models search less well than big ones: Architect
  tells you when a search didn't work.
* **Projects** keep files and instructions together. When everything fits in the model's memory
  it reads all of it; otherwise it looks up the parts it needs. The files stay on your PC.
* **Screen control** is off until you switch it on in Settings, works only on the PC itself (a
  phone or another device can never start it or say yes to an action) and asks before every
  action: a bar at the top of the screen shows what the model wants to do, `F8` allows it, `F9`
  skips it, `Esc` stops everything. It is slow (often 10 to 30 seconds per step), it works best
  with large models, and it is not for banking, shopping, passwords or anything you could not
  easily undo.

## Privacy and security

* The AI runs entirely on your PC. Architect never sends your chats anywhere, voice typing turns
  speech into text on the PC too, and Architect's voice is made on the PC. With web search on in
  a chat, only the search words and the addresses of the pages the model opens go out (see
  [Tools, said honestly](#tools-said-honestly)). Text from the web, a file or the screen is
  marked as outside text, so a page can't pose as you or as Architect.
* llama.cpp only listens on your own PC, protected by a secret key that Architect keeps to itself.
* Other devices must be paired with a code shown on the PC. A code is valid for 10 minutes and
  works up to three times, so the same code also connects the Home Screen app on that iPhone.
  Afterwards, look at **Paired devices** in **Settings → Connect iPhone** and remove anything
  you don't recognise. Paired devices and API keys can be removed there at any time.
* Some things can only be done on the PC itself: connecting new devices, creating API keys,
  changing remote access, installing llama.cpp, adding model folders and anything to do with
  screen control. While the model controls the screen, Architect accepts no changes from anywhere
  (only **Stop**).
* Remote access uses Tailscale's private network (never "Funnel", which would make it public).

## Troubleshooting

* **The browser won't let you open the download**: see step 1 under [Install](#install-windows-10-or-11).
* **"Windows protected your PC" when installing**: click **More info → Run anyway** (see above).
* **The model is slow**: pick a smaller model, or one marked *"Fits your GPU"*.
* **The iPhone can't connect**: make sure the PC is on and awake (not asleep), Architect is running
  on it (look for its icon in the tray) and Tailscale is switched on on both devices. While
  remote access is on, Architect keeps a plugged-in PC from going to sleep by itself; closing a
  laptop's lid or choosing Sleep still stops access. See
  [Keeping the PC awake](docs/SETUP.md#2d-keeping-the-pc-awake).
* **Remote access says "The Tailscale address is already in use"**: another program on the PC
  already uses the PC's Tailscale address. In **Settings → Remote access** on the PC, choose
  **Replace** (Architect takes the address) or **Keep both** (Architect gets its own address ending in
  `:8443`). See [Turn on remote access](docs/SETUP.md#2b-turn-on-remote-access-in-architect-once).
* **Architect doesn't start**: the message says why. If it says another program is already using
  the connection Architect needs, close that program or restart the PC. If it says Architect is already
  running in another Windows account, quit Architect there (right-click its tray icon → **Quit
  Architect**) or sign that account out.
* **A reply ends with "This reply was cut off…"**: the chat has grown past what the model can
  keep in view at once. Start a new chat, or raise **Context size** for that model in
  **Settings → Models**.
* **Web search, Projects or screen control don't work well**: on the PC, open **Settings → About**
  and click **Save a test report**. After a few minutes a text file appears on your Desktop that
  says what works on this PC with this model (tool calls, web search, screen control). It holds
  no chats and no file names, so you can share it.
* **Something else**: **Settings → Logs** shows what Architect and llama.cpp are doing. You can copy
  the log into an issue on this repository. Issues are public, and the log can contain your
  Windows user name, folder names, network addresses and the names of your devices: read it
  through and remove what you'd rather not share before you post it.

Your chats and settings are kept in `%LOCALAPPDATA%\Architect`; uninstalling Architect leaves them in
place, so reinstalling keeps everything. Uninstalling does turn off Architect's Tailscale share (the
private address your other devices used to reach it). Tailscale itself, and anything else you share
with it, stays as it is. More in [Removing Architect](docs/SETUP.md#7-removing-architect).

## For developers

Architect is written in Python (3.10 or newer; the Windows build uses 3.12) with asyncio + aiohttp,
a plain HTML/CSS/JS web app (no build step) and a SwiftUI iPhone app.

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
python -m architect                                   # run from source (tray + window)
python -m architect --headless --home ./dev-data      # servers only, separate data folder
pytest -q && ruff check .                          # tests and lint
python tools/ui_preview.py --port 8600             # web app with a fake backend (no llama.cpp needed)
python tools/ui_preview.py --remote                # ...as a paired device (or open the page with ?as=device)
python tools/ui_preview.py --unauth                # ...as this PC with "Require pairing on this PC too" on
node --test tests/web/*.test.mjs                   # web app unit tests (Node 22)
node tests/web/smoke.mjs                           # web app smoke test (needs Playwright)
python tools/e2e_real.py                           # end-to-end with a real llama.cpp build and tiny model
python tools/e2e_real.py --check-builds            # llama.cpp has a download for every graphics card
```

CI and the release build install the exact versions in `requirements-lock.txt`
(`pip install -r requirements-dev.txt -c requirements-lock.txt`, Python 3.11 or newer). Change a
version there in a pull request, so the tests run with it before a release is built with it.

* [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): how the pieces fit together, the startup path and
  the security model.
* [docs/API.md](docs/API.md): the HTTP API used by the web app and the iPhone app.
* [docs/dev/](docs/dev/): module contracts, the design system and research notes.

### Making a release

Releases are built by GitHub Actions ([.github/workflows/ci.yml](.github/workflows/ci.yml)). The
files are named after the version in the code, the release after its tag, so the two have to
agree:

1. Set the new version in `architect/__init__.py` (`__version__`) and in the other places that
   state it: `pyproject.toml`, `packaging/installer.iss`, `ios/project.yml`,
   `ios/Architect.xcodeproj/project.pbxproj` (twice) and `tools/ui_preview.py`.
2. Rewrite `docs/RELEASE_NOTES.md` for the new version: its heading and the two file names. This
   file becomes the text of the release.
3. Run `pytest -q` (it fails while any of those places still shows the old version), commit and
   push to `main`.
4. That is all: when a push to `main` carries a version that has no release yet, CI tests it,
   builds the installer and the portable zip, installs and uninstalls the installer once, builds
   the iPhone app, and then publishes the release `v` + the version (creating the tag) with both
   files and `SHA256SUMS.txt`. If any step fails, nothing is published; fix it and push again.

Pushing a tag `v` + the version, or making a release by hand on GitHub's Releases page, works too.
A tag that is not exactly `v` + the version fails the run at its first step and publishes nothing.

Architect is an independent project. llama.cpp is © the ggml authors (MIT License).
