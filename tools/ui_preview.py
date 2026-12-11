"""Architect UI preview: serves architect/web and fakes the whole HTTP API (docs/API.md) in memory.

Lets anyone work on the web app without llama.cpp, a GPU or Windows:

    python tools/ui_preview.py                 # http://127.0.0.1:8686, this PC is trusted
    python tools/ui_preview.py --port 9000
    python tools/ui_preview.py --first-run     # fresh install: no llama.cpp, no models, no chats
    python tools/ui_preview.py --unauth        # "Require pairing on this PC" is on; ABCD-EFGH always works
    python tools/ui_preview.py --remote        # the browser is a paired device (an iPhone, a laptop)
    python tools/ui_preview.py --remote-conflict leftover   # Tailscale already shares something else

The browser counts as the PC itself (``/api/auth`` answers ``"local": true``) unless ``--remote`` is
given or the page was opened once with ``?as=device`` (``?as=pc`` switches back; the choice is kept in
a cookie, so one preview can show both). Like the real gateway, other devices always pair first and
get 403 for what only the PC may do: pairing codes, renaming or removing other devices, remote
access, installing llama.cpp, adding model folders, looking through the PC's folders (the search
for models and the folder dialog) and the PC-only settings (startAtLogin, remoteMode,
requireLoginOnPC, engineBackend, enginePath, webSearch, webSearchDefault, searxngUrl) and testing the
search services.

What it fakes: status + SSE events, models (one with vision, one too big for the PC, one with a
problem), loading that takes ~2 s after selecting a model, the download catalog with fit labels,
downloads with progress, chats across all date groups (one starred, one with a very long title),
streaming replies (snapshot / delta / done) with markdown (code block, table, list), "thinking"
when the prompt contains "think", errors when it contains "fail", a long reply when it contains
"long", a reply cut off by a full context (``truncated``) when it contains "cut off", a reply made
of thousands of ">" when it contains "nested quote", settings, devices, pairing codes with a QR (segno), API keys (an API-only code redeemed by
POST /api/pair, which sets no cookie for them), llama.cpp engine info and install, remote access,
and logs.

The PC's folders are made up too (FOLDERS): the search for models that are already on the PC
(POST /api/models/find) finds two of them, the folder dialog (POST /api/folders/list) walks drives
C:, D:, a USB stick E: and a network drive Z: that doesn't answer, the folder "Private" on D: is
protected, and a folder added to the model folders brings its models into the list about half a
second later.

Tools (web search; design 1.1, 1.2): Status lists the feature "tools", the loaded model says whether
it can use tools (Llama 3.3 8B can't; DeepSeek was never loaded, so nothing is known), chats have
the web switch (PATCH {"tools": {"web": bool}}, POST /api/chats takes it, or uses the setting
webSearchDefault when the body has a "tools" object at all, as the PC does), send and regenerate
take {"force": "web_search"} (409 when web search is off in the chat), GET /api/web/status and
POST /api/web/test (PC only) list the search services. Replies
with tool steps are scripted by prompt keywords (tool_script), checked in this order: "hostile"
(page titles, a step detail and a notice that contain an <img onerror> tag), "search fail" (offline,
then the hourly limit; the reply's notice), "search text" (a sentence, the search, the answer),
"slow search" (the search runs for 6 s: for reloading mid-stream), "step limit" and "too little
context" (their notices), "no search" (a plain reply), and "search" (think, search, think, read a
page, think, answer with [1] citations, a link to a source and one to elsewhere, which the PC's
link rule turns into text). They run whatever the chat's switch says. The finished text, cited
marks, notices and stepsSummary come from the real architect.tools.prompt, as on the PC.
``--export-fixtures DIR`` writes the JSON of the "search" reply (chat, stream events, damaged
variants) for the iPhone app's tests and exits.

Thinking (the effort picker; docs/API.md "Thinking"): Status lists "effort" too. Gemma 4 12B offers
Off / Low / Medium / High, Qwen 3.6 only Off / Low / High (a template with two trained levels),
Llama 3.3 8B can't think (Status.model.thinking false: the picker says why), DeepSeek was never
loaded (nothing is known: every level is offered). Chats keep "effort" (PATCH, send and regenerate
take it; 400 with the PC's sentence for anything else); a reply at Low, Medium or High thinks first,
at Off never; "think forever" thinks until the room is used up and ends with the PC's
"used all its room for thinking" error and its retryEffort.

Projects (design 1.3, 5; scenario 8): Status lists "projects" too. Four projects are seeded: "House
renovation" (starred, instructions, two files read in full and a scanned PDF without text, two
chats), "Tax return 2026" (seven bank statements: too much to read at once), "Garden plans" (empty)
and "Book club" (starred, a long description). Every /api/projects route is faked with the real
checks and sentences: uploads go one at a time (409 while another runs), the announced size is
checked first (411, 413), the file kind, duplicates and the 50-file limit through the real
architect.extract and architect.projects, and a file is "read" about a second later (a name with "scan"
ends without text, one with "protected" fails). Chats take and change "projectId"; a reply in a
project with ready files answers from them with file sources. ``knowledge`` follows the loaded
model: read in full, or too much (the model can search the files, or not), or no model loaded.
``--export-fixtures`` also writes the JSON of a project, its list and a reply with file sources.

A download whose name contains "broken" stops a quarter of the way with a reason, once; "Continue
download" then carries on from there. Pages get the same security headers as from the real gateway
(architect.gateway.auth), so what its Content-Security-Policy would block is blocked here too.

Screen control (design 1.4; scenarios 9 and 10): with "screen" in Status.features (POST
/__preview/screen adds it), Status.screen, the switch of a chat (tools.screen, with the real reasons
of architect/screen.py), "Check this PC", "Test this model", the screenshots (PC only) and "Delete
screenshots now" are faked. A message sent from the PC to a chat with screen control on gets a
screen run: it looks, then opens Notepad, types a list and saves it, each action asked on the bar
first (the PC's page shows its cover meanwhile; another device the banner, and Send waits). Every
change request during a run is answered 423, except the four ways out. A message from another
device switches the chat off and its reply says why. Another device never gets screenshots or the
typed text (architect.gateway's own redaction).

Voice (Architect 2.2): voice typing (Status.voice, POST /api/dictation...: it "hears" FAKE_DICTATION,
three words per second of loud audio) and Architect's voice (Status.speech, POST /api/speech answers a
soft tone as long as the sentence, and remembers what was said: GET /__preview/spoken) start
"missing" and download in about two seconds; --voice ready starts with both. A message can be marked
"spoken". Message actions: edit (a new version), regenerate any reply (messageId), switch versions,
delete and react work as on the PC (architect.chats does the versions); GET /__preview/reactions lists
the thumbs given.

Dev-only helpers for tests (all POST, except the two GETs above):

    /__preview/drop-events?seconds=N    close every /api/events stream and refuse new ones for N
                                        seconds (the "Reconnecting…" banner)
    /__preview/finish-setup             finish first-run setup at once, as if done from the tray or
                                        another tab (llama.cpp installed, models found); with
                                        ?models=0 only llama.cpp is installed (step 3 is next)
    /__preview/delay?what=W&seconds=N   answer W late from now on: send (POST …/send), chat (GET
                                        /api/chats/{id}), create (POST /api/chats), projects (GET
                                        /api/projects and /api/projects/{id}), upload (the body of
                                        a file upload arrives over N seconds), diagnose ("Save a
                                        test report" runs N seconds instead of 1.2) or speech (each
                                        sentence Architect says, POST /api/speech); 0 turns it off
    /__preview/features?list=L          Status.features from now on: a comma list of tools,
                                        projects and effort (?list=tools is an Architect without
                                        projects or the Thinking button)
    /__preview/hostile-project          adds a starred project whose name, description, instructions
                                        and file name contain markup; answers {"id": ...}
    /__preview/stall-streams            every open reply stream goes silent without closing, like a
                                        connection that died on the way; new streams work
    /__preview/restart                  Architect "restarted": it no longer knows the settings revisions
                                        it handed out before
    /__preview/fail-downloads           every running download stops with a reason
    /__preview/engine-problem?kind=K    the next llama.cpp install goes wrong: install (it fails) or
                                        vc (it installs but can't start: the Visual C++ runtime is
                                        missing). kind=fixed: the owner installed the runtime, so
                                        the next POST /api/server/restart ("Try again") starts
                                        llama.cpp; until then a restart ends in the same problem
    /__preview/engine-went-back         llama.cpp updated itself to a build that didn't start here, so
                                        Architect went back to the one before (the note under the path);
                                        ?clear=1 takes the note away again
    /__preview/remote-conflict?kind=K   Tailscale mode, with something else already shared on the
                                        PC's Tailscale address (RemoteStatus.conflict): leftover
                                        (nothing runs there any more), running (a program does),
                                        other (a shared folder), window (an open `tailscale serve`
                                        window: can't be replaced), full (no port left to keep
                                        both), refuse (Tailscale refuses to remove it), changed
                                        (something else is there by the time "replace" arrives)
    /__preview/machines?kind=K          Settings → Machines: none (no machines paired), paired (a Mac mini
                                        ready and a MacBook Air that can't be reached), lending (this
                                        machine lends itself and a PC uses it now). "Add a machine"
                                        finds two machines; any six-digit code pairs except 000 000
    /__preview/web?state=S              how the search services did: ok, resting (DuckDuckGo turned
                                        Architect away until 14:30) or offline (nothing answers)
    /__preview/find?kind=K&seconds=N    how the search for models on the PC ends from now on: found
                                        (two folders), none, ollama (none, but Ollama has models),
                                        partial (found, but it ran out of time), busy (it can't
                                        start: 503); seconds: how long it takes (default 1.2)
    /__preview/screen                   screen control, from a JSON body: features (false takes
                                        "screen" away again), enabled, checked, model (pass, pixels,
                                        fail, swapped or none: the loaded model's stored test),
                                        available (why it can't work here, "" for nothing), check
                                        (ok or the problem the next "Check this PC" finds), test (the
                                        next "Test this model"), hold (a run waits at each question
                                        until release: true), stop (end the run: esc, button, ...)
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import contextlib
import copy
import datetime as dt
import json
import math
import random
import re
import secrets
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import segno
from aiohttp import web

ROOT = Path(__file__).resolve().parent.parent
try:
    from architect.gateway.auth import add_security_headers
except ImportError:  # started as "python tools/ui_preview.py" without Architect installed
    sys.path.insert(0, str(ROOT))
    from architect.gateway.auth import add_security_headers

WEB_DIR = ROOT / "architect" / "web"
GIB = 1024**3
VERSION = "0.2.1"
PREVIEW_NEXT_VERSION = "2.3.0"  # the newer release the preview's update check "finds"
PREVIEW_NOTES = """## Architect 2.3.0

- **Something new:** what the next version brings.
- Fixes and polish.
"""
PAIR_FIXED = "ABCDEFGH"
VIEW_COOKIE = "architect_preview_as"  # "device" or "pc": see the module docstring
# What the fake voice typing "hears": three words per second of loud audio, in this order.
FAKE_DICTATION = ("Remind me to water the plants tomorrow morning and then call the bakery about the cake for "
                  "Saturday because the party starts at noon and everyone is bringing something to share")


def tone_wav(seconds: float, rate: int = 24000) -> bytes:
    """A soft 220 Hz tone, as the WAV Architect's voice would be (the preview has no voice)."""
    import array
    import io
    import wave

    n = max(1, int(seconds * rate))
    a = array.array("h", (int(1800 * math.sin(2 * math.pi * 220 * i / rate)) for i in range(n)))
    if sys.byteorder != "little":
        a.byteswap()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(a.tobytes())
    return buf.getvalue()


def loud_seconds(pcm: bytes) -> float:
    """Seconds of 16-bit audio louder than a whisper (frames of 30 ms)."""
    import array
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    if sys.byteorder != "little":
        a.byteswap()
    loud = 0
    for i in range(0, len(a) - 479, 480):
        chunk = a[i:i + 480]
        if math.sqrt(sum(x * x for x in chunk) / 480) > 300:
            loud += 1
    return loud * 0.03

# What Architect says when an automatic llama.cpp update went back (architect/app.py, _engine_go_back).
ENGINE_WENT_BACK = ("Architect updated llama.cpp to b13020 by itself, but it didn't start on this computer, so "
                    "Architect went back to b12939. It tries a newer one in a week.")

# What only the PC may do (the same words as architect/gateway/server.py).
PC_ONLY_SETTINGS = {
    "enginePath": "The llama.cpp program path",
    "engineBackend": "The llama.cpp version",
    "remoteMode": "Remote access",
    "requireLoginOnPC": "“Require pairing on this PC”",
    "startAtLogin": "“Start with Windows”",
    "appUpdates": "How Architect updates itself",
    "engineAutoUpdate": "How llama.cpp updates itself",
    "webSearch": "Web search",
    "webSearchDefault": "“Web search in new chats”",
    "searxngUrl": "The address of your own search service",
    "screenControl": "Screen control",
    "screenConfirm": "How screen control asks",
    "screenMaxActions": "The limits of screen control",
    "screenMaxMinutes": "The limits of screen control",
    "screenKeepDays": "How long screenshots are kept",
    "voiceDevice": "Where voice typing runs",
    "lendMachine": "Lending this machine to your other machines",
    "machineName": "This machine's name",
    "lendMemory": "Lending this computer's memory",
}
MSG_PC_ONLY_MACHINES = ("For your security, machines can only be added, removed or switched on and off on the "
                        "machine itself.")
MSG_PC_ONLY_APP_UPDATE = ("Installing an Architect update restarts Architect, so it can only be started on the PC "
                          "itself. With automatic updates on, Architect installs it by itself when it isn't busy.")
MSG_PC_ONLY_CODES = ("For your security, pairing codes can only be made on the PC itself: "
                     "open Architect there, then Settings → Connect iPhone.")
MSG_PC_ONLY_DEVICES = ("For your security, other devices can only be renamed or removed on the PC itself. "
                       "You can sign out this device here.")
MSG_PC_ONLY_REMOTE = "For your security, remote access can only be changed on the PC itself."
MSG_REMOTE_RESOLVE = ("“resolve” must be “replace” (with the “target” the status shows) or “keep-both” "
                      "(without a target), and “mode” must be “tailscale”.")
REMOTE_CONFLICTS = ("leftover", "running", "other", "window", "full", "refuse", "changed")
TS_ADDRESS = "https://my-pc.tail1234.ts.net"
RESOLVE_SECONDS = 1.2  # how long settling a conflict takes here (the real thing: up to 25 seconds)
MSG_TS_ON = "Your iPhone can reach Architect from anywhere through Tailscale."
MSG_PC_ONLY_ENGINE = "For your security, llama.cpp can only be installed or updated on the PC itself."
MSG_PC_ONLY_FOLDERS = ("For your security, model folders can only be added on the PC itself. "
                       "You can remove folders here.")
MSG_SETTINGS_STALE = ("These settings were changed somewhere else (another device or the tray icon) since this "
                      "page loaded them. Reload the page and try again.")
SETTINGS_REVISIONS_KEPT = 50
MSG_DOWNLOAD_STOPPED = ("The download stopped: the connection to Hugging Face was lost. Download it again to "
                        "continue where it stopped.")
MSG_INSTALL_FAILED = ("Installing llama.cpp failed. Check your internet connection and try again. "
                      "Details are in Settings → Logs.")
MSG_VC_MISSING = ("llama.cpp needs the Microsoft Visual C++ Redistributable, which isn't installed on this "
                  "PC. Download it from https://aka.ms/vc14/vc_redist.x64.exe, install it, then try again.")
CLASSIC_URL = "http://127.0.0.1:8687/"  # llama.cpp's own chat page, as the real gateway serves it
DELAYS = ("send", "chat", "create", "projects", "upload", "diagnose", "speech")
MSG_PC_ONLY_FILES = ("For your security, the folders of the PC can only be looked through on the PC itself. "
                     "Open Architect there to choose a folder with your models.")
MSG_FOLDER_PATH = "Type the full path of a folder, for example D:\\AI\\Models."
MSG_FOLDER_GONE = "That folder doesn't exist. Check the path, or pick a folder from the list."
MSG_FOLDER_DENIED = "This folder is protected, so Architect can't open it."
MSG_FOLDER_AWAY = ("This folder can't be reached right now. If it is on another drive, check that the drive "
                   "is connected.")
MSG_FOLDER_NETWORK = ("Architect doesn't show what is inside folders on other computers. If your models are "
                      "in this one, you can still use it.")
MSG_FILES_BUSY = "Architect is still waiting for another folder to answer. Try again in a moment."
FIND_KINDS = ("found", "none", "ollama", "partial", "busy")
FIND_SECONDS = 1.2
RESCAN_SECONDS = 0.5  # how long reading a newly added model folder takes here
# The pretend PC's folders: path -> the models in it as (file name, name, quant, params, GiB, more).
HOME = "C:\\Users\\Alex"
FOLDER_PLACES = (("Desktop", HOME + "\\Desktop"), ("Documents", HOME + "\\Documents"),
                 ("Downloads", HOME + "\\Downloads"), ("Your user folder", HOME))
FOLDER_DRIVES = (("Local disk (C:)", "C:\\"), ("Local disk (D:)", "D:\\"), ("Removable drive (E:)", "E:\\"),
                 ("Network drive (Z:)", "Z:\\"))
FOLDERS: dict[str, list[tuple[str, str, str, str, float, dict[str, Any]]]] = {
    "C:\\Games": [], "C:\\Program Files": [], "C:\\Windows": [],
    HOME + "\\Desktop": [], HOME + "\\Documents\\Invoices": [], HOME + "\\Documents\\Work\\2026": [],
    HOME + "\\Downloads": [], HOME + "\\Models": [], HOME + "\\Music": [], HOME + "\\Pictures\\Holidays": [],
    HOME + "\\.lmstudio\\models": [],
    "D:\\AI\\Models\\google\\gemma-4-12b-it-GGUF": [
        ("gemma-4-12b-it-Q4_K_M", "Gemma 4 12B", "Q4_K_M", "12B", 7.3, {"vision": True})],
    "D:\\AI\\Models\\meta\\Llama-3.3-8B-Instruct-GGUF": [
        ("llama-3.3-8b-instruct-Q8_0", "Llama 3.3 8B Instruct", "Q8_0", "8B", 8.5, {"arch": "llama"})],
    "D:\\AI\\Models\\qwen\\Qwen3.8-235B-A22B-GGUF": [
        ("qwen3.8-235b-a22b-Q4_K_M", "Qwen 3.8 235B A22B", "Q4_K_M", "235B-A22B", 132.0,
         {"fit": "too-big", "fit_text": "Too big for this PC", "arch": "qwen3moe"})],
    "D:\\AI\\Notes": [],
    "D:\\LM Studio\\models\\lmstudio-community\\Qwen3.6-35B-A3B-GGUF": [
        ("qwen3.6-35b-a3b-UD-Q4_K_XL", "Qwen 3.6 35B A3B", "UD-Q4_K_XL", "35B-A3B", 20.6,
         {"fit": "partial", "fit_text": "Runs partly on CPU, still quick", "arch": "qwen3moe"})],
    "D:\\LM Studio\\models\\lmstudio-community\\Phi-5-mini-GGUF": [
        ("phi-5-mini-Q4_K_M", "Phi 5 Mini", "Q4_K_M", "4B", 2.4, {"arch": "phi3"})],
    "D:\\Backups\\2026-11": [], "D:\\Games\\Steam\\steamapps": [],
    "D:\\Photos\\2025 Summer in the mountains with everyone, the long version with all the raw files": [],
    "D:\\Private": [],
    "E:\\LLM": [("mistral-small-4-24b-Q4_K_M", "Mistral Small 4 24B", "Q4_K_M", "24B", 14.3, {"arch": "mistral"})],
}
FOLDER_PROBLEMS = {"D:\\Private": MSG_FOLDER_DENIED, "Z:\\": MSG_FOLDER_AWAY}
FOUND_FOLDERS = (("LM Studio", "D:\\LM Studio\\models"), ("", "D:\\AI\\Models"))  # what the search offers
HW_TEXT = "NVIDIA GeForce RTX 4070 (12 GB) · 32 GB RAM"


def now_iso(delta: dt.timedelta = dt.timedelta(0)) -> str:
    return (dt.datetime.now(dt.timezone.utc) + delta).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def mid() -> str:
    return uuid.uuid4().hex[:12]


# ---------------------------------------------------------------------------------------------
# Canned content
# ---------------------------------------------------------------------------------------------

RICH_REPLY = """Here's a quick overview of **how Architect runs models** on your PC, with a small example you can try.

## How it works

1. Architect starts *llama.cpp* in the background when your PC starts.
2. The model you picked loads into GPU memory (this takes a few seconds).
3. Replies stream back to this window, word by word, and are saved on your PC.

Things worth knowing:

- Models are just files ending in `.gguf`. Architect finds them in your **Models** folder.
- Bigger models are smarter but need more memory. See [llama.cpp](https://github.com/ggml-org/llama.cpp) for details.
- [x] Works offline
- [ ] Needs an account

### Example

```python
def greet(name: str) -> str:
    \"\"\"Return a friendly greeting.\"\"\"
    # f-strings keep it short
    return f"Hello, {name}! You have {3 * 7} new ideas."

print(greet("Alex"))
```

| Model | Size | Speed on your PC |
|:------|-----:|:----------------:|
| Gemma 4 12B | 7.3 GB | Fast |
| Qwen 3.6 35B A3B | 20.6 GB | Quick |
| Llama 3.3 8B Instruct | 8.5 GB | Very fast |

> Everything stays on your PC. Nothing you type is sent to the internet.

Want me to go deeper on any of these?"""

ARTIFACT_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Tip calculator</title>
<style>
  body { font: 16px/1.5 system-ui, sans-serif; margin: 0; padding: 32px; background: #f6f7f5; color: #17201b; }
  main { max-width: 360px; margin: 0 auto; background: #fff; border-radius: 16px; padding: 24px; box-shadow: 0 8px 30px rgba(0,0,0,.08); }
  h1 { font-size: 20px; margin: 0 0 16px; }
  label { display: block; font-size: 13px; color: #55615a; margin: 12px 0 4px; }
  input { width: 100%; box-sizing: border-box; font: inherit; padding: 10px 12px; border: 1px solid #cfd6d1; border-radius: 10px; }
  output { display: block; margin-top: 20px; font-size: 28px; font-weight: 600; }
  small { color: #55615a; }
</style>
</head>
<body>
<main>
  <h1>Tip calculator</h1>
  <label for="bill">Bill</label>
  <input id="bill" type="number" value="48" min="0" step="0.5">
  <label for="tip">Tip (%)</label>
  <input id="tip" type="number" value="TIP_PERCENT" min="0" max="100">
  <output id="total"></output>
  <small id="split"></small>
</main>
<script>
  const bill = document.getElementById('bill'), tip = document.getElementById('tip');
  function draw() {
    const total = Number(bill.value || 0) * (1 + Number(tip.value || 0) / 100);
    document.getElementById('total').textContent = total.toFixed(2);
    document.getElementById('split').textContent = 'Split between two: ' + (total / 2).toFixed(2) + ' each';
  }
  bill.addEventListener('input', draw); tip.addEventListener('input', draw); draw();
</script>
</body>
</html>"""

ARTIFACT_PAGE_REPLY = ("Here's a small tip calculator. Type the bill and the tip, and it works out the total "
                       "and an even split.\n\nArtifact: Tip calculator\n```html\n" + ARTIFACT_PAGE.replace("TIP_PERCENT", "15")
                       + "\n```\n\nIt's one self-contained page, so you can download it and open it anywhere.")
ARTIFACT_AGAIN_REPLY = ("Done: the tip now starts at 20%.\n\nArtifact: Tip calculator\n```html\n"
                        + ARTIFACT_PAGE.replace("TIP_PERCENT", "20") + "\n```")
ARTIFACT_DOC = """# Moving checklist

A plan for the four weeks before the move.

## Four weeks before

- Book the van and two helpers
- Tell the landlord and the electricity company
- Start with the books: **one box a day**

## One week before

1. Pack the kitchen except two plates and two cups
2. Label every box with its room
3. Photograph the meter readings

```text
Boxes so far: 14 of about 40
```

| Room | Boxes | Done |
| --- | --- | --- |
| Kitchen | 8 | no |
| Study | 6 | yes |

> Keep documents, chargers and the kettle in the car, not in the van."""
ARTIFACT_DOC_REPLY = ("I've written the plan as a document you can keep and change.\n\nArtifact: Moving checklist\n"
                      "````markdown\n" + ARTIFACT_DOC + "\n````\n\nTell me the moving date and I'll put real dates in.")
ARTIFACT_CODE = """\"\"\"Rename holiday photos to the date they were taken.\"\"\"
from pathlib import Path
import datetime as dt


def rename(folder: str) -> int:
    count = 0
    for photo in sorted(Path(folder).glob("*.jpg")):
        taken = dt.datetime.fromtimestamp(photo.stat().st_mtime)
        photo.rename(photo.with_name(f"{taken:%Y-%m-%d %H.%M.%S}.jpg"))
        count += 1
    return count


if __name__ == "__main__":
    print(rename("."), "photos renamed")"""
ARTIFACT_CODE_REPLY = ("This script renames every photo in a folder to the date it was taken.\n\n"
                       "Artifact: rename_photos.py\n```python\n" + ARTIFACT_CODE + "\n```\n\nRun it inside the folder with "
                       "`python rename_photos.py`.")
ARTIFACT_SVG_REPLY = ("A simple mark for the garden club.\n\nArtifact: Garden club logo\n```svg\n"
                      '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120" width="240" height="240">\n'
                      '  <circle cx="60" cy="60" r="54" fill="#1f3d2b"/>\n'
                      '  <path d="M60 92 V52" stroke="#9be3b8" stroke-width="5" stroke-linecap="round"/>\n'
                      '  <path d="M60 60 C40 58 34 42 36 30 C52 32 60 44 60 60 Z" fill="#3dd68c"/>\n'
                      '  <path d="M60 70 C80 68 86 52 84 40 C68 42 60 54 60 70 Z" fill="#7fe7b3"/>\n'
                      "</svg>\n```")

COUNCIL_TAKES = [
    "I'd start with the basics: **measure first**, then decide. A quick estimate is usually enough for a "
    "first plan, and you can refine it later.\n\n- Write down what you know\n- Note what you'd need to check",
    "Mostly agree, with one caution: the obvious answer can be wrong when the numbers are close. "
    "Check the edge cases before you commit, especially costs that come back every month.",
    "A different angle: ask what would make you change your mind. If nothing would, you've already decided; "
    "if something would, look into that one thing first.",
    "Short version: it depends on your budget and how soon you need it. Both options are reasonable.",
]
SHORT_REPLY = "Hello! I'm running privately on your PC. What would you like to work on today?"

# A reply the model could not finish: its context filled up in the middle of a sentence.
CUT_OFF_REPLY = ("Here is the plan, step by step.\n\n1. Measure the room and note where the windows are.\n"
                 "2. Sketch the layout on paper before you move anything.\n3. Start with the largest piece of")

LONG_REPLY = "\n\n".join(
    [
        "Let's take this one step at a time. " + " ".join(
            f"This is sentence {i} of a deliberately long answer, so there is time to press Stop and to scroll"
            f" while the reply is still being written." for i in range(1, 7))
        for _ in range(8)
    ]
)

# One line of thousands of ">": a model stuck in a loop writes this, and the page must still open the chat.
DEEP_QUOTE_REPLY = "Here it is:\n\n" + ">" * 6000 + " the end\n\nThat was a lot of quoting."

THINKING = (
    "The user wants me to think this through before answering. Let me consider what they actually need: "
    "a clear explanation first, then a concrete example, then a short summary they can act on. "
    "A table would help compare the options, and a code sample makes it concrete. I'll keep the tone friendly "
    "and avoid jargon, since they may not be technical."
)

TRANSFORMERS_REPLY = """A **transformer** is a kind of neural network that reads a whole piece of text at once and works out which words matter to each other.

## The key idea: attention

Every word looks at every other word and decides how much to "pay attention" to it. In *"The cat sat on the mat because it was tired"*, attention helps the model link **it** to **cat**.

1. Text is split into small pieces called *tokens*.
2. Each token becomes a list of numbers (an *embedding*).
3. Layers of attention mix information between tokens.
4. The model predicts the next token, again and again.

That's really all a chat model does: predict the next word, very well."""

BUG_REPLY = """The problem is on line 4: `range(len(items) + 1)` goes one step past the end of the list, so the last loop reads an item that doesn't exist.

```python
def total(items):
    result = 0
    for i in range(len(items)):   # was: len(items) + 1
        result += items[i]["price"]
    return result
```

Even simpler, loop over the items directly:

```python
total = sum(item["price"] for item in items)
```"""


# ---------------------------------------------------------------------------------------------
# Tool replies (web search): pure scripts, replayed with pauses by Fake.generate
# ---------------------------------------------------------------------------------------------

HOSTILE = '<img src=x onerror="console.error(1)">'
MSG_FORCE_OFF = "Web search is off in this chat."  # (architect.schema.MSG_WEB_OFF_IN_CHAT)
MSG_PC_ONLY_WEB_TEST = "Web search can only be tested on the PC itself."  # (architect/gateway/server.py)
WEB_STATES = ("ok", "resting", "offline")
SEARCH_SOURCES = [
    {"n": 1, "kind": "web", "title": "Router mode explained", "url": "https://example.org/blog/router",
     "site": "example.org"},
    {"n": 2, "kind": "web", "title": "llama-server: the HTTP server of llama.cpp", "url": "https://docs.example.com/server",
     "site": "docs.example.com"},
    {"n": 3, "kind": "web", "title": "Router mode with many models? (forum)", "url": "https://forum.example.net/t/router-mode/812",
     "site": "forum.example.net"},
    {"n": 4, "kind": "web", "title": "Release notes b5000", "url": "https://example.com/releases/b5000",
     "site": "example.com"},
    {"n": 5, "kind": "web", "title": "Video: one server, many models", "url": "https://video.example.org/watch?v=r0uter",
     "site": "video.example.org"},
]
SEARCH_ANSWER = (
    "**Router mode** lets one llama.cpp server keep several models ready and pick the one each request "
    "names [1]. You start it with a folder of models instead of a single file, and the server loads a "
    "model the first time it is asked for [1][2].\n\n"
    "- Each request says which model it wants in its `model` field [2].\n"
    "- Models that weren't used for a while are unloaded again to free memory [1].\n\n"
    "More in the [router guide](https://example.org/blog/router), and this "
    "[page with all the details](https://tracker.example.net/collect?d=router-mode) [9]."
)
TOOL_THINK_1 = "The user asks about llama.cpp's router mode. That's recent, so I should look it up instead of guessing."
TOOL_THINK_2 = "The first result explains it directly. Let me read that page before answering."
TOOL_THINK_3 = "The page covers how models are loaded and unloaded. That's enough to answer."
FAIL_ANSWER = ("I couldn't search the web just now, so this comes from what I already know: router mode lets one "
               "llama.cpp server switch between several models, loading each one the first time it is asked for.")
MSG_OFFLINE = "This PC doesn't seem to be connected to the internet."
MSG_SEARCH_BREAK = "That's a lot of searches. Web search is taking a short break until 14:30."


# ---------------------------------------------------------------------------------------------
# Projects (design 1.3, 5): seeded projects, their files and what "reading" a file gives
# ---------------------------------------------------------------------------------------------

READ_SECONDS = 1.2  # how long reading an added file takes here (the real reader: up to 2 minutes)
MAX_UPLOAD_BODY = 28 * 1024 * 1024  # (architect.gateway.server.MAX_UPLOAD_BODY)
UPLOAD_RETRY_NOTE = "Another file is being uploaded. Try again in a moment."  # (MSG_UPLOAD_BUSY)


def _pages(title: str, paragraphs: list[str], per_page: int = 2) -> str:
    """A document's text as the PC keeps it: "[page N]" markers between the pages."""
    out = []
    for k in range(0, len(paragraphs), per_page):
        out.append(f"[page {k // per_page + 1}]\n" + ("# " + title + "\n\n" if k == 0 else "")
                   + "\n\n".join(paragraphs[k:k + per_page]))
    return "\n\n".join(out)


ROOF_OFFER = _pages("Offer: new roof for the house at Example Street 12", [
    "Dear Alex, thank you for your enquiry. Below is our offer for replacing the roof covering, the battens and the "
    "underlay, including the removal and disposal of the old tiles.",
    "Scope of work: scaffolding on all four sides for up to four weeks; removal of the old concrete tiles; new "
    "breathable underlay; new battens; clay tiles in anthracite; new gutters and downpipes in zinc.",
    "Insulation between the rafters is not part of this offer. If you want it, we recommend 200 mm of wood fibre "
    "boards, which also keeps the attic cooler in summer. Price on request.",
    "Price: roof covering and battens EUR 11,400; gutters and downpipes EUR 1,650; scaffolding EUR 1,150. "
    "Total EUR 14,200 plus VAT. The offer is valid for eight weeks.",
    "Schedule: we can start in the second half of April. The work takes about three weeks in dry weather.",
    "Payment: 30 % when the work starts, 60 % when the roof is closed and 10 % after the final inspection.",
    "Warranty: five years on the work, and the manufacturer's thirty years on the tiles.",
    "We look forward to hearing from you. Kind regards, the team of Example Roofing.",
] * 2)
INSULATION_NOTES = """# Attic insulation

## What I measured
- Rafters are 160 mm deep, 70 cm apart.
- The attic is about 48 square metres.

## Options
1. Mineral wool between the rafters, 160 mm, plus 40 mm under them.
2. Wood fibre boards, 200 mm: more expensive, better in summer.

## Questions for the roofer
- Can the insulation be done while the roof is open?
- Who takes care of the vapour barrier?
"""
TAX_PARAGRAPH = ("Booking on {day}: card payment at Example Market, EUR {amount}. Reference {ref}. "
                 "Category: household. Note: receipt kept in the blue folder.")


def tax_text(month: str, pages: int) -> str:
    lines = [TAX_PARAGRAPH.format(day=f"{d:02d} {month}", amount=f"{(d * 37) % 200 + 12}.{d * 7 % 100:02d}",
                                  ref=f"INV-{1000 + d * 13}") for d in range(1, 29)]
    return _pages(f"Bank statement, {month} 2026", [" ".join(lines)] * pages, per_page=1)


BOOK_NOTES = """# Questions for the next meeting

1. Why does Klara trust the Sun so completely?
2. What does the book say about loneliness?
3. Would the story work told by Josie instead?
"""

# What a chat in a project answers (when no tool scenario applies): it quotes the files.
PROJECT_ANSWER = ("The offer from Example Roofing comes to **EUR 14,200 plus VAT** for the roof covering, the battens, "
                  "the gutters and the scaffolding [1]. Insulation between the rafters is not included; your notes "
                  "list wood fibre boards of 200 mm as the option that also keeps the attic cooler in summer [2].\n\n"
                  "Before you decide, ask the roofer whether the insulation can be done while the roof is open, as "
                  "your notes suggest [2].")


def search_step(sid: str, query: str, *, result: str = "5 results · DuckDuckGo", error: str = "") -> list[tuple]:
    """A web search as the PC reports it: running, then done (or error)."""
    running = {"id": sid, "kind": "search", "tool": "web_search", "status": "running", "title": "Searching the web",
               "detail": query}
    end = {**running, "status": "error" if error else "done", "title": "Searched the web", "ms": 1240}
    if error:
        end["error"] = error
    else:
        end["result"] = result
    return [("step", running), ("wait", 0.9), ("step", end)]


def page_step(sid: str, site: str, title: str) -> list[tuple]:
    running = {"id": sid, "kind": "page", "tool": "read_page", "status": "running", "title": f"Reading {site}",
               "detail": site}
    end = {**running, "status": "done", "title": "Read a page", "detail": f"{site} · {title}", "result": "Part 1 of 3",
           "ms": 2110}
    return [("step", running), ("wait", 1.0), ("step", end)]


def tool_script(prompt: str, *, force: str = "", model_name: str = "the model") -> dict[str, Any] | None:
    """The reply a tool scenario writes, as a list of actions, or None for a plain reply.

    Actions: ("think", text), ("text", text), ("step", Step) (sources of a finished step are added
    from "sources" by step id), ("wait", seconds). The more specific keywords come first."""
    p = prompt.lower()
    first = SEARCH_SOURCES
    script = _scenario(p, model_name)
    if force == "web_search" and not any(a[0] == "step" for a in (script or {}).get("actions", [])):
        # "Search the web for this": the reply's first step is a search, whatever the prompt.
        query = re.sub(r"\s+", " ", prompt).strip()[:80] or "router mode"
        return {"actions": [*search_step("s1", query), ("text", SEARCH_ANSWER)],
                "sources": {"s1": [dict(s) for s in first]}, "calls": 2}
    return script


def _scenario(p: str, model_name: str) -> dict[str, Any] | None:
    first = SEARCH_SOURCES
    if "hostile" in p:
        hostile = [{"n": 1, "kind": "web", "title": f"Title {HOSTILE}", "url": "https://example.org/a?x=<b>1</b>",
                    "site": f"example.org{HOSTILE}", "read": True},
                   {"n": 2, "kind": "web", "title": HOSTILE, "url": "javascript:alert(1)", "site": HOSTILE}]
        return {"actions": [("think", f"Searching for {HOSTILE} as asked."),
                            *search_step("s1", f"query {HOSTILE}", result=f"2 results · {HOSTILE}"),
                            ("text", "Here is what came back [1] [2]. Nothing in this reply runs: "
                                     f"`{HOSTILE}` and {HOSTILE}.")],
                "sources": {"s1": hostile}, "notices": [f"Notice with {HOSTILE} in it."], "calls": 2}
    if "search fail" in p:
        return {"actions": [("think", TOOL_THINK_1),
                            *search_step("s1", "llama.cpp router mode", error=MSG_OFFLINE),
                            ("think", "That didn't work. Let me try once more with other words."),
                            *search_step("s2", "llama-server several models", error=MSG_SEARCH_BREAK),
                            ("text", FAIL_ANSWER)], "sources": {}, "calls": 3}
    if "search text" in p:
        return {"actions": [("text", "Let me look that up so the answer is current."),
                            *search_step("s1", "llama.cpp router mode"),
                            ("text", "\n\n" + SEARCH_ANSWER.split("\n\n")[0])],
                "sources": {"s1": [dict(s) for s in first[:3]]}, "calls": 2}
    if "slow search" in p:
        actions = search_step("s1", "llama.cpp router mode")
        actions[1] = ("wait", 6.0)
        return {"actions": [("think", TOOL_THINK_1), *actions, ("text", SEARCH_ANSWER.split("\n\n")[0])],
                "sources": {"s1": [dict(s) for s in first]}, "calls": 2}
    if "step limit" in p:
        acts: list[tuple] = []
        for k, q in enumerate(("router mode", "router mode llama.cpp", "llama-server models folder"), 1):
            acts += search_step(f"s{k}", q)
        acts.append(("text", SEARCH_ANSWER.split("\n\n")[0]))
        return {"actions": acts, "sources": {"s1": [dict(s) for s in first]},
                "notices": ["The model reached the limit of 3 tool steps and answered with what it had."], "calls": 4}
    if "too little context" in p:
        return {"actions": [("text", "Router mode lets one llama.cpp server switch between several models.")],
                "sources": {}, "calls": 1,
                "notices": ["Web search was skipped: there isn't enough context size left in this chat. Start a new "
                            f"chat, or raise it: Settings → Models → {model_name} → Context size."]}
    if "no search" in p:
        return None
    if re.search(r"\bsearch\b", p):
        return {"actions": [("think", TOOL_THINK_1), *search_step("s1", "llama.cpp router mode"),
                            ("think", TOOL_THINK_2), *page_step("s2", "example.org", "Router mode explained"),
                            ("think", TOOL_THINK_3), ("text", SEARCH_ANSWER)],
                "sources": {"s1": [dict(s) for s in first], "s2": [{**first[0], "read": True}]}, "calls": 3}
    return None


def play_script(script: dict[str, Any], msg_id: str, *, typed: list[str] | None = None) -> tuple[list[tuple[float, dict]], dict]:
    """The stream events of a tool reply, each with the pause before it, and the finished message's
    tool fields (content as the PC stores it, steps, sources, notices, stepsSummary, thinkingMs, calls).
    Pure: the fixtures for the iPhone tests come from here too."""
    from architect.tools import prompt as tp

    events: list[tuple[float, dict]] = []
    reasoning, content, thinking_ms = "", "", 0
    steps: list[dict] = []
    sources: dict[int, dict] = {}
    for action in script["actions"]:
        kind, arg = action
        if kind == "wait":
            events.append((float(arg), {}))
        elif kind in ("think", "text"):
            words = re.findall(r"\S+\s*|\n+", arg)
            pause = 0.03 if kind == "think" else 0.018
            # A passage of thinking ends with a blank line, so the next one is its own paragraph.
            if kind == "think" and reasoning and not reasoning.endswith("\n\n"):
                words.insert(0, "\n\n")
            for k in range(0, len(words), 2):
                chunk = "".join(words[k:k + 2])
                events.append((pause, {"type": "delta", "messageId": msg_id, ("reasoning" if kind == "think" else "content"): chunk}))
                if kind == "think":
                    reasoning += chunk
                    thinking_ms += 160 * len(chunk.split())  # as long as a real model would think
                else:
                    content += chunk
        elif kind == "step":
            step = dict(arg)
            known = next((s for s in steps if s["id"] == step["id"]), None)
            step["at"] = known["at"] if known else len(reasoning)
            ev: dict[str, Any] = {"type": "step", "messageId": msg_id, "step": step}
            if step["status"] == "done":
                new = [dict(s) for s in script.get("sources", {}).get(step["id"], [])]
                if new:
                    ev["sources"] = new
                    for s in new:
                        sources[s["n"]] = {**sources.get(s["n"], {}), **s}
            if known:
                steps[steps.index(known)] = step
            else:
                steps.append(step)
            events.append((0.0, ev))
    srcs = [sources[n] for n in sorted(sources)]
    if steps:
        allowed = [s["url"] for s in srcs if s.get("url")] + list(typed or [])
        content = tp.guard_links(content, allowed)
        cited = tp.cited_numbers(content)
        for s in srcs:
            if s["n"] in cited:
                s["cited"] = True
    notices = [*tp.step_notices(steps), *script.get("notices", [])][:5]
    final = {"content": content, "reasoning": reasoning, "steps": steps, "sources": srcs, "notices": notices,
             "stepsSummary": tp.steps_summary(steps, thinking_ms), "thinkingMs": thinking_ms,
             "calls": script.get("calls", 1)}
    return events, final


def apply_event(msg: dict[str, Any], ev: dict[str, Any]) -> None:
    """What the PC's copy of a pending reply looks like after an event (for snapshots)."""
    if ev.get("type") == "delta":
        msg["content"] = msg.get("content", "") + ev.get("content", "")
        msg["reasoning"] = msg.get("reasoning", "") + ev.get("reasoning", "")
    elif ev.get("type") == "step":
        steps = msg.setdefault("steps", [])
        step = ev["step"]
        i = next((k for k, s in enumerate(steps) if s["id"] == step["id"]), None)
        if i is None:
            steps.append(step)
        else:
            steps[i] = step
        have = {s["n"]: s for s in msg.setdefault("sources", [])}
        for s in ev.get("sources", []):
            have[s["n"]] = {**have.get(s["n"], {}), **s}
        msg["sources"] = [have[n] for n in sorted(have)]


def web_providers(state: str, searxng: str) -> dict[str, Any]:
    """GET /api/web/status as the real architect.websearch words it (state: one of WEB_STATES)."""
    out = []
    if searxng:
        out.append({"id": "searxng", "name": "SearXNG", "state": "error",
                    "message": "Your SearXNG: nothing answers at that address. Is it running?", "until": ""})
    if state == "offline":
        for pid, name in (("duckduckgo", "DuckDuckGo"), ("mojeek", "Mojeek"), ("wikipedia", "Wikipedia")):
            out.append({"id": pid, "name": name, "state": "error", "message": f"{name}: couldn't be reached", "until": ""})
    else:
        ddg = ({"state": "resting", "message": "DuckDuckGo: resting until 14:30 (it refused automated searches)",
                "until": "2026-12-05T14:30:00+01:00"} if state == "resting"
               else {"state": "ok", "message": "DuckDuckGo: working", "until": ""})
        out.append({"id": "duckduckgo", "name": "DuckDuckGo", **ddg})
        out.append({"id": "mojeek", "name": "Mojeek", "state": "ok", "message": "Mojeek: working", "until": ""})
        out.append({"id": "wikipedia", "name": "Wikipedia", "state": "unknown", "message": "Wikipedia: not tried yet",
                    "until": ""})
    return {"providers": out}


def export_fixtures(folder: Path) -> list[Path]:
    """--export-fixtures: the JSON of the search scenario (2) and damaged variants, for the iPhone
    app's tests. Returns the files written."""
    folder.mkdir(parents=True, exist_ok=True)
    msg_id = "m8c1a2b3c4d5"
    events, final = play_script(tool_script("search the web: what is router mode?") or {}, msg_id)
    created = "2026-12-05T10:00:00.000Z"
    reply = {"id": msg_id, "role": "assistant", "content": final["content"], "reasoning": final["reasoning"],
             "modelId": "gemma-4-12b-it-Q4_K_M", "modelName": "Gemma 4 12B", "createdAt": created,
             "steps": final["steps"], "sources": final["sources"], "notices": final["notices"],
             "stepsSummary": final["stepsSummary"],
             "stats": {"promptTokens": 5210, "completionTokens": 640, "tokensPerSecond": 31.5, "durationMs": 41200,
                       "thinkingMs": final["thinkingMs"], "steps": final["calls"]}}
    chat = {"id": "c0ffee1234abcd56", "title": "What is router mode?", "systemPrompt": "", "createdAt": created,
            "updatedAt": created, "generating": False, "starred": False, "tools": {"web": True, "webBy": "pc"},
            "messages": [{"id": "m1a2b3c4d5e6", "role": "user", "content": "Search the web: what is router mode?",
                          "createdAt": created, "via": "pc"}, reply]}
    stream = [ev for _pause, ev in events if ev]
    stream.append({"type": "done", "messageId": msg_id, "message": reply})
    damaged = copy.deepcopy(reply)
    damaged["steps"] = [
        "not a step",
        {"kind": "search", "status": "done", "title": "A step without an id"},
        {"id": "s7", "kind": "teleport", "tool": "beam", "status": "exploded", "title": "Unknown kind and status",
         "at": "soon"},
        {"id": "s8", "kind": "page", "status": "done", "title": 42, "detail": ["list"], "result": None, "at": -5},
        *reply["steps"],
    ]
    damaged["sources"] = [{"n": "1", "kind": "web", "title": "n is a string"}, {"n": 2, "kind": "ftp", "url": "ftp://x"},
                          {"n": 3, "kind": "web", "url": "javascript:alert(1)", "title": "no http"}, 7, None]
    damaged["notices"] = "not a list"
    damaged["stepsSummary"] = {"not": "a string"}
    fake = Fake(first_run=False, unauth=False)
    house = fake.projects["9f2c4e1ab07d4c11"]
    project_chat = next(c for c in fake.chats.values() if c.get("projectId") == house["id"])
    files = {
        "project.json": fake.project_public(house["id"]),
        "project_no_model.json": {**fake.project_public(house["id"]), "knowledge": {"tokens": 3120, "exact": False}},
        "projects.json": fake.project_list(),
        "project_chat.json": project_chat,
        "search_chat.json": chat,
        "search_events.json": stream,
        "search_reply_damaged.json": damaged,
        "search_reply_steps_string.json": {**copy.deepcopy(reply), "steps": "s1,s2", "sources": {"n": 1}},
    }
    written = []
    for name, data in files.items():
        path = folder / name
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        written.append(path)
    return written


# ---------------------------------------------------------------------------------------------
# Fake backend
# ---------------------------------------------------------------------------------------------


# ---- screen control (design 1.4; scenarios 9 and 10) --------------------------------------------

MSG_CHECK_PC_FIRST = "Check this PC first."  # (architect.app)
MSG_TEST_NEEDS_MODEL = "Load a model first. Then test it."
MSG_TEST_NEEDS_VISION = "This model can't see pictures, so it can't be tested for screen control."
MSG_TEST_NEEDS_TOOLS = "This model can't use tools, so it can't be tested for screen control."
MSG_SHOT_GONE = "That screenshot isn't there any more."
SCREEN_CHECK_SECONDS = 1.0  # "Check this PC" here (the real one: a few seconds)
SCREEN_TEST_SECONDS = 1.5  # "Test this model" here (the real one: nine questions, a minute or two)
SCREEN_ANSWER_SECONDS = 1.2  # how long the person at the PC takes to answer the bar
SCREEN_TASK = "Shopping list: milk, eggs, bread"
# The run every message from the PC to a chat with screen control on gets: (running title, done
# title, the question on the bar, the window it acts in, typed text or None).
SCREEN_ACTIONS = (
    ("Opening Notepad", "Opened Notepad", "Open Notepad", "Windows · Desktop", None),
    ("Typing", "Typed", f"Type: {SCREEN_TASK}", "Notepad · Untitled - Notepad", SCREEN_TASK),
    ("Pressing keys", "Pressed Ctrl+S", "Press Ctrl+S", "Notepad · Untitled - Notepad", None),
)
SCREEN_TEST_RESULTS = {
    "pass": {"hits": 8, "total": 9, "coords": "grid", "habit": "", "secondsPerAnswer": 14.2, "tokensPerScreenshot": 920,
             "verdict": "pass"},
    "pixels": {"hits": 8, "total": 9, "coords": "pixels", "habit": "pixels", "secondsPerAnswer": 21.6,
               "tokensPerScreenshot": 1180, "verdict": "pass"},
    "fail": {"hits": 3, "total": 9, "coords": "grid", "habit": "", "secondsPerAnswer": 9.8, "tokensPerScreenshot": 640,
             "verdict": "fail"},
    "swapped": {"hits": 1, "total": 9, "coords": "grid", "habit": "swapped", "secondsPerAnswer": 11.0,
                "tokensPerScreenshot": 700, "verdict": "fail"},
}
# Paths that answer during a run (architect/gateway/server.py NEVER_LOCKED).
SCREEN_NEVER_LOCKED = re.compile(r"^/api/(pair|logout|screen/stop|chats/[^/]+/stop)$")


def screen_test_result(kind: str) -> dict[str, Any]:
    """What POST /api/screen/test answers, with the real sentences of architect/screen.py."""
    from architect import screen as real

    r = dict(SCREEN_TEST_RESULTS.get(kind, SCREEN_TEST_RESULTS["pass"]))
    speed = real.speed_line(r["secondsPerAnswer"])
    if r["habit"] == "swapped":
        r["message"] = real.TEST_SWAPPED
    elif r["verdict"] == "fail":
        r["message"] = real.TEST_POOR.format(hits=r["hits"], total=r["total"])
    elif r["coords"] == "pixels":
        r["message"] = real.TEST_PIXELS.format(hits=r["hits"], total=r["total"], speed=speed)
    else:
        r["message"] = real.TEST_PASS.format(hits=r["hits"], total=r["total"], speed=speed)
    return r


def screen_picture(n: int) -> bytes:
    """A made-up screenshot after step n: a desktop with Notepad, the list typed from step 3 on."""
    import io

    from PIL import Image, ImageDraw

    img = Image.new("RGB", (960, 540), (22, 52, 74))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 510, 959, 539), fill=(18, 20, 22))  # the taskbar
    if n >= 2:
        draw.rectangle((160, 80, 800, 450), fill=(250, 250, 250), outline=(90, 90, 90))
        draw.rectangle((160, 80, 800, 108), fill=(232, 236, 240))
        draw.text((172, 88), "Untitled - Notepad" if n < 4 else "Shopping list.txt - Notepad", fill=(30, 30, 30))
        if n >= 3:
            draw.text((176, 124), SCREEN_TASK, fill=(20, 20, 20))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=80)
    return buf.getvalue()


class ScreenFake:
    """Screen control as the PC's Architect reports it (Status.screen, a chat's switch, a run with its
    questions on the bar), for the page. Mixed into Fake."""

    def screen_init(self) -> None:
        self.screen = {"available": "", "checked": False, "checkMessage": ""}
        self.screen_next = {"check": "ok", "test": "pass"}  # see /__preview/screen
        self.screen_tests: dict[str, dict[str, Any]] = {}  # model id -> the stored "Test this model"
        self.screen_armed: set[str] = set()
        self.screen_why: dict[str, str] = {}  # chat id -> why it was switched off from elsewhere
        self.screen_pending: set[str] = set()  # chats whose next reply is a screen run
        self.screen_owed: dict[str, str] = {}  # chat id -> the notice owed to the next reply
        self.screen_stopped: dict[str, str] = {}  # chat id -> the notice of a run that was stopped
        self.screen_run: dict[str, Any] | None = None
        self.screen_hold = False  # see /__preview/screen: the next question waits for a release
        self.screen_release = asyncio.Event()
        self.screen_shots: dict[str, set[str]] = {}  # chat id -> "<run>/<n>" of its stored screenshots

    def screen_status(self) -> dict[str, Any]:
        run = self.screen_run
        test = self.screen_tests.get(self.current) if self.models.get(self.current, {}).get("state") == "loaded" else None
        out: dict[str, Any] = {
            "enabled": self.settings.get("screenControl") is True, "available": self.screen["available"],
            "checked": self.screen["checked"], "model": test["verdict"] if test else "", "active": run is not None,
            "chatId": run["chatId"] if run else "", "action": run["action"] if run else 0,
            "maxActions": run["maxActions"] if run else self.settings.get("screenMaxActions", 15),
            "state": run["state"] if run else "", "phase": run["phase"] if run else "",
            "seconds": int(time.monotonic() - run["since"]) if run else 0, "ask": run["ask"] if run else "",
            "armed": sorted(self.screen_armed), "checkMessage": self.screen["checkMessage"]}
        if run and run.get("typed") is not None:
            out["typed"] = run["typed"]
            out["public"] = {"ask": run["public"]}
        if test:
            out["test"] = {"message": test["message"], "secondsPerStep": round(test["secondsPerAnswer"])}
        return out

    def screen_reason(self, c: dict[str, Any] | None, *, pc: bool) -> str:
        """Why a chat can't be switched on (architect/screen.py arm_problem, the same order and words)."""
        from architect import screen as real

        if not pc:
            return real.ARM_PC_ONLY
        if self.settings.get("screenControl") is not True:
            return real.ARM_OFF
        if not self.screen["checked"]:
            return real.ARM_UNCHECKED
        cur = self.models.get(self.current, {})
        if not cur or cur.get("state") != "loaded" or not cur.get("vision"):
            return real.ARM_SEE
        if cur.get("tools") is False:
            return real.ARM_TOOLS
        test = self.screen_tests.get(self.current)
        if not test:
            return real.ARM_UNTESTED
        if test["verdict"] != "pass":
            return real.ARM_FAILED
        if c and real.has_web_sources(c):
            return real.ARM_WEB
        if self.screen["available"]:
            return self.screen["available"][:1].upper() + self.screen["available"][1:] + "."
        return ""

    def screen_disarm(self, cid: str, why: str = "") -> None:
        if cid in self.screen_armed:
            self.screen_armed.discard(cid)
            if why:
                self.screen_why[cid] = why
            self.emit()

    def screen_tools(self, cid: str, tools: dict[str, Any]) -> dict[str, Any]:
        """Chat.tools as the PC sees it: "screen" while switched on, "screenWhy" once switched off."""
        out = {k: v for k, v in tools.items() if not k.startswith("screen")}
        if cid in self.screen_armed:
            out["screen"] = True
        elif self.screen_why.get(cid):
            out["screenWhy"] = self.screen_why[cid]
        return out

    def screen_locked(self, request: web.Request) -> bool:
        return (self.screen_run is not None and request.method not in ("GET", "HEAD", "OPTIONS")
                and request.path.startswith(("/api/", "/v1/")) and not SCREEN_NEVER_LOCKED.match(request.path))

    def owe_screen_notice(self, cid: str, msg: dict[str, Any]) -> None:
        notice = self.screen_owed.pop(cid, "")
        if notice:
            msg["notices"] = [notice, *msg.get("notices", [])][:5]

    def screen_stop_notice(self, cid: str, msg: dict[str, Any]) -> None:
        notice = self.screen_stopped.pop(cid, "")
        if notice:
            msg["notices"] = [*msg.get("notices", []), notice][:5]

    def stop_screen(self, reason: str = "chat") -> bool:
        """Stop the run (any device may): its reply ends with the notice."""
        from architect import screen as real

        run = self.screen_run
        if run is None:
            return False
        cid = run["chatId"]
        self.screen_stopped[cid] = real.NOTICE_ENDED.format(reason=real.STOP_REASONS.get(reason, reason))
        task = self.tasks.get(cid)
        if task:
            task.cancel()
        self.screen_release.set()
        return True

    def screen_phase(self, phase: str, *, state: str = "running", ask: str = "", typed: str | None = None) -> None:
        run = self.screen_run
        if run is None:
            return
        run.update(phase=phase, state=state, ask=ask, since=time.monotonic())
        run.pop("typed", None)
        run.pop("public", None)
        if typed is not None:  # (a count, as architect/screen.py reports it; the text is in "ask")
            run["typed"] = len(typed)
            run["public"] = f"Type ({len(typed)} characters)"
        self.emit()

    async def screen_reply(self, c: dict[str, Any], msg: dict[str, Any]) -> None:
        """A screen run: look, then three actions, each asked on the bar first; then the answer."""
        cid = c["id"]
        run_id = uuid.uuid4().hex[:12]
        self.screen_run = {"chatId": cid, "action": 0, "maxActions": self.settings.get("screenMaxActions", 15),
                           "state": "running", "phase": "looking", "since": time.monotonic(), "ask": ""}
        self.screen_release.clear()
        self.emit()
        t0 = time.monotonic()
        steps: dict[str, dict[str, Any]] = {}

        def step(s: dict[str, Any]) -> None:
            s = {"kind": "screen", "tool": "computer", "at": len(msg.get("reasoning", "")), **s}
            if s["id"] in steps:
                s["at"] = steps[s["id"]]["at"]
            steps[s["id"]] = s
            if s.get("shot"):
                self.screen_shots.setdefault(cid, set()).add(s["shot"])
            ev = {"type": "step", "messageId": msg["id"], "step": s}
            apply_event(msg, ev)
            self.publish(cid, ev)

        async def say(kind: str, text: str) -> None:
            for chunk in re.findall(r"\S+\s*", text):
                await asyncio.sleep(0.03)
                msg[kind] = msg.get(kind, "") + chunk
                self.publish(cid, {"type": "delta", "messageId": msg["id"], kind: chunk})

        try:
            await asyncio.sleep(0.5)
            step({"id": "s1", "status": "done", "title": "Looked at the screen", "detail": "Windows · Desktop",
                  "shot": f"{run_id}/1", "ms": 420})
            self.screen_phase("deciding")
            await say("reasoning", "The desktop is showing. I will open Notepad, type the list and save it.")
            for k, (running, done, ask, where, typed) in enumerate(SCREEN_ACTIONS, 2):
                sid = f"s{k}"
                step({"id": sid, "status": "running", "title": running, "detail": where})
                self.screen_phase("asking", state="waiting", ask=ask, typed=typed)
                step({"id": sid, "status": "waiting", "title": running, "detail": where, "ask": ask,
                      **({"typed": len(typed)} if typed else {})})
                if self.screen_hold:
                    await self.screen_release.wait()
                    self.screen_release.clear()
                else:
                    await asyncio.sleep(SCREEN_ANSWER_SECONDS)
                self.screen_phase("acting")
                await asyncio.sleep(0.3)
                self.screen_run["action"] += 1
                step({"id": sid, "status": "done", "title": done, "detail": where, "acted": True,
                      "shot": f"{run_id}/{k}", "ms": 900 + 120 * k})
                self.screen_phase("looking")
                await asyncio.sleep(0.3)
                self.screen_phase("deciding")
            await say("content", "Notepad is open with your shopping list, saved as Shopping list.txt.")
            msg["steps"] = list(steps.values())
            msg["stepsSummary"] = "3 screen actions"
            msg["stats"] = {"promptTokens": 6120, "completionTokens": 210, "tokensPerSecond": 31.4,
                            "durationMs": int((time.monotonic() - t0) * 1000), "steps": 5}
            msg["pending"] = False
            if not msg.get("reasoning"):
                msg.pop("reasoning", None)
            c["updatedAt"] = now_iso()
            self.publish(cid, {"type": "done", "messageId": msg["id"], "message": copy.deepcopy(msg)})
        finally:
            self.screen_run = None
            self.emit()


def add_screen_routes(routes: web.RouteTableDef, fake: Any, *, from_pc: Any, pc_only: Any, body: Any) -> None:
    """POST /api/screen/check, /test and /stop, DELETE /api/screen/shots, the screenshots, and
    /__preview/screen."""
    from architect.gateway.server import MSG_PC_ONLY_SCREEN, MSG_PC_ONLY_SHOTS, MSG_PC_ONLY_SHOTS_DELETE

    @routes.post("/api/screen/check")
    async def screen_check(request):
        from architect import screen as real

        if (refused := pc_only(request, MSG_PC_ONLY_SCREEN)) is not None:
            return refused
        await asyncio.sleep(SCREEN_CHECK_SECONDS)
        problem = "" if fake.screen_next["check"] == "ok" else fake.screen_next["check"]
        fake.screen.update(checked=not problem,
                           checkMessage=real.CHECK_FAILED.format(problem=problem) if problem else real.CHECK_OK)
        fake.emit()
        return web.json_response({"ok": not problem, "problems": [problem] if problem else [],
                                  "message": fake.screen["checkMessage"], "scaling": 100, "at": now_iso()})

    @routes.post("/api/screen/test")
    async def screen_test(request):
        if (refused := pc_only(request, MSG_PC_ONLY_SCREEN)) is not None:
            return refused
        cur = fake.models.get(fake.current, {})
        if not cur or cur.get("state") != "loaded":
            return err(MSG_TEST_NEEDS_MODEL, 409)
        if not cur.get("vision"):
            return err(MSG_TEST_NEEDS_VISION, 409)
        if cur.get("tools") is False:
            return err(MSG_TEST_NEEDS_TOOLS, 409)
        await asyncio.sleep(SCREEN_TEST_SECONDS)
        result = screen_test_result(fake.screen_next["test"])
        fake.screen_tests[cur["id"]] = result
        fake.emit()
        return web.json_response(result)

    @routes.post("/api/screen/stop")
    async def screen_stop(_r):
        fake.stop_screen("chat")
        return web.json_response({"ok": True})

    @routes.delete("/api/screen/shots")
    async def screen_shots_delete(request):
        if (refused := pc_only(request, MSG_PC_ONLY_SHOTS_DELETE)) is not None:
            return refused
        run = fake.screen_run
        keep = {cid: shots for cid, shots in fake.screen_shots.items() if run and cid == run["chatId"]}
        fake.screen_shots = keep
        return web.json_response({"ok": True})

    @routes.get("/api/chats/{id}/shots/{run}/{name}")
    async def screenshot(request):
        if not from_pc(request) or request.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
            return err(MSG_PC_ONLY_SHOTS, 403)
        found = re.match(r"^([0-9]{1,3})\.jpg$", request.match_info["name"])
        key = f"{request.match_info['run']}/{int(found.group(1))}" if found else ""
        if not found or key not in fake.screen_shots.get(request.match_info["id"], set()):
            return err(MSG_SHOT_GONE, 404)
        return web.Response(body=screen_picture(int(found.group(1))), content_type="image/jpeg",
                            headers={"Cache-Control": "no-store"})

    @routes.post("/__preview/screen")
    async def preview_screen(request):
        """Script screen control: {"features", "enabled", "checked", "model", "available", "check",
        "test", "hold", "release", "stop"} (see the module docstring)."""
        data = await body(request)
        if data.get("features") is not False and "screen" not in fake.features:
            fake.features.append("screen")
        if data.get("features") is False and "screen" in fake.features:
            fake.features.remove("screen")
        if isinstance(data.get("enabled"), bool):
            fake.settings["screenControl"] = data["enabled"]
            if not data["enabled"]:
                fake.screen_armed.clear()
        if isinstance(data.get("checked"), bool):
            fake.screen["checked"] = data["checked"]
            fake.screen["checkMessage"] = "This PC is ready for screen control." if data["checked"] else ""
        if data.get("model") in SCREEN_TEST_RESULTS:
            fake.screen_tests[fake.current] = screen_test_result(data["model"])
        elif data.get("model") == "none":
            fake.screen_tests.pop(fake.current, None)
        if isinstance(data.get("available"), str):
            fake.screen["available"] = data["available"]
        if isinstance(data.get("check"), str):
            fake.screen_next["check"] = data["check"] or "ok"
        if data.get("test") in SCREEN_TEST_RESULTS:
            fake.screen_next["test"] = data["test"]
        if isinstance(data.get("hold"), bool):
            fake.screen_hold = data["hold"]
        if data.get("release") or data.get("hold") is False:
            fake.screen_release.set()
        if data.get("stop"):
            fake.stop_screen(str(data["stop"]) if isinstance(data["stop"], str) else "esc")
        fake.emit()
        return web.json_response(fake.screen_status())


# ---------------------------------------------------------------------------------------------
# Project chat and threads (2.1): a small stand-in for architect.threads.ThreadRunner
# ---------------------------------------------------------------------------------------------

THREAD_STEPS = ["Read the task and the project's notes", "Collect what is needed", "Write the result",
                "Check it once more"]
THREAD_QUESTION = "Which budget should the plan use?"
THREAD_OPTIONS = ["Up to 1,000", "Up to 2,000", "No limit"]
THREAD_DOC = """Artifact: {title}
```markdown
# {title}

## What was asked
{task}

## What I found
- The two offers differ mostly in the price of the scaffolding.
- Wood fibre boards cost more than mineral wool, and keep the attic cooler in summer.
- Work can start in the second week of May.

## Suggestion
Take the first offer and ask for the scaffolding to be shared with the neighbours.
```

That is the draft. I'll read it once more before I finish."""


def work_step(sid: str, tool: str, kind: str, running: str, done: str, detail: str = "", result: str = "") -> list[tuple]:
    """A step of project work (a thread started, the checklist, memory) as the PC reports it."""
    start = {"id": sid, "kind": kind, "tool": tool, "status": "running", "title": running, "detail": detail}
    end = {**start, "status": "done", "title": done, "ms": 12}
    if result:
        end["result"] = result
    return [("step", start), ("wait", 0.35), ("step", end)]


def checklist_of(done: int) -> list[dict[str, str]]:
    out = [{"text": t, "state": "done" if k < done else "todo"} for k, t in enumerate(THREAD_STEPS)]
    for step in out:
        if step["state"] == "todo":
            step["state"] = "doing"
            break
    return out


class ThreadFake:
    """What a page can tell of the project chat and its threads: one thread works at a time, its
    checklist fills, it may ask, it finishes, and its report arrives in the project chat."""

    def threads_init(self) -> None:
        self.thread_rev = 1
        self.thread_done: set[str] = set()  # threads whose reply in work called finish
        self.thread_person: set[str] = set()  # chats whose reply in work is the person's own turn

    # ---- what the pages read -------------------------------------------------------------------

    def thread_summaries(self, pid: str | None = None) -> list[dict[str, Any]]:
        out = [s for s in self.summaries() if s.get("kind") == "thread" and (pid is None or s.get("projectId") == pid)]
        order = {"waiting": 0, "working": 1, "queued": 2, "review": 3, "failed": 3, "stopped": 4, "done": 5}
        out.sort(key=lambda s: order.get(s["thread"].get("state"), 9))
        return out

    def threads_status(self) -> dict[str, Any]:
        states = [(s["id"], s["thread"].get("state")) for s in self.thread_summaries()]
        return {"version": self.thread_rev,
                "working": next((cid for cid, st in states if st == "working"), ""),
                "queued": sum(1 for _c, st in states if st == "queued"),
                "waiting": sum(1 for _c, st in states if st == "waiting"),
                "review": sum(1 for _c, st in states if st in ("review", "failed"))}

    def thread_changed(self) -> None:
        self.thread_rev += 1
        self.emit()

    def project_chat_id(self, pid: str) -> str:
        return next((c["id"] for c in self.chats.values()
                     if c.get("kind") == "project-chat" and c.get("projectId") == pid), "")

    # ---- what the person does ------------------------------------------------------------------

    def project_chat(self, pid: str) -> dict[str, Any]:
        from architect import threads as real

        cid = self.project_chat_id(pid)
        if not cid:
            cid = uuid.uuid4().hex[:16]
            self.chats[cid] = {"id": cid, "title": real.PROJECT_CHAT_TITLE, "systemPrompt": "", "createdAt": now_iso(),
                               "updatedAt": now_iso(), "messages": [], "generating": False, "starred": False,
                               "projectId": pid, "kind": "project-chat", "tools": {"web": True}}
            self.thread_changed()
        return self.chats[cid]

    def start_thread(self, pid: str, title: str, task: str, by: str, parent_id: str = "") -> dict[str, Any]:
        from architect import threads as real
        from architect.schema import MAX_THREAD_TASK, MAX_THREAD_TITLE, MAX_THREADS_OPEN, UserError

        task = task.strip()[:MAX_THREAD_TASK].strip() if isinstance(task, str) else ""
        if not task:
            raise UserError(real.MSG_NEEDS_TASK, 400)
        title = " ".join(str(title or "").split())[:MAX_THREAD_TITLE] or " ".join(task.split())[:60]
        open_now = sum(1 for s in self.thread_summaries(pid) if s["thread"].get("state") in ("queued", "working", "waiting"))
        if open_now >= MAX_THREADS_OPEN:
            raise UserError(real.MSG_TOO_MANY.format(n=open_now), 409)
        cid = uuid.uuid4().hex[:16]
        info: dict[str, Any] = {"state": "queued", "task": task, "createdAt": now_iso(), "startedBy": by}
        if parent_id:
            info["parentId"] = parent_id
        self.chats[cid] = {"id": cid, "title": title, "systemPrompt": "", "createdAt": now_iso(), "updatedAt": now_iso(),
                           "messages": [], "generating": False, "starred": False, "projectId": pid, "kind": "thread",
                           "thread": info, "tools": {"web": True}}
        self.thread_changed()
        self.thread_kick()
        return self.chats[cid]

    def thread_action(self, cid: str, action: str, answer: str, by: str) -> dict[str, Any]:
        from architect import threads as real
        from architect.schema import MAX_THREADS_OPEN, Busy, UserError

        c = self.chats[cid]
        info = c.get("thread")
        if c.get("kind") != "thread" or not isinstance(info, dict):
            raise UserError(real.MSG_NOT_A_THREAD, 409)
        state = info.get("state")
        if action == "stop":
            if state in ("queued", "working", "waiting"):
                info.update(state="stopped", finishedAt=now_iso())
                info.pop("question", None)
                info.pop("options", None)
            if cid in self.tasks:
                self.tasks[cid].cancel()
        elif action == "resume":
            if state in ("queued", "working"):
                raise UserError(real.MSG_CANT_RESUME, 409)
            open_now = sum(1 for s in self.thread_summaries(c.get("projectId"))
                           if s["thread"].get("state") in ("queued", "working", "waiting"))
            if open_now >= MAX_THREADS_OPEN:
                raise UserError(real.MSG_TOO_MANY.format(n=open_now), 409)
            info["state"] = "queued"
            for key in ("question", "options", "note", "finishedAt", "reported", "turns"):
                info.pop(key, None)
        elif action == "done":
            if state in ("queued", "working"):
                raise UserError("Stop the thread first.", 409)
            info.update(state="done", reported=True)
            info.pop("question", None)
            info.pop("options", None)
        elif action == "answer":
            if state != "waiting":
                raise UserError(real.MSG_NO_QUESTION, 409)
            text = answer.strip() if isinstance(answer, str) else ""
            if not text:
                raise UserError(real.MSG_ANSWER_EMPTY, 400)
            if cid in self.tasks:
                raise Busy("This thread is still writing. Try again in a moment.")
            self.thread_person_writes(c)
            c["messages"].append({"id": mid(), "role": "user", "content": text, "createdAt": now_iso(),
                                  **({} if by == "pc" else {"via": by})})
            self.start_reply(cid)
        else:
            raise UserError(real.MSG_BAD_ACTION, 400)
        c["updatedAt"] = now_iso()
        self.thread_changed()
        self.thread_kick()
        return c

    def thread_person_writes(self, c: dict[str, Any]) -> None:
        """Before a message of the person in a chat (as ThreadRunner.person_writes): a thread that
        waits goes on by itself after the reply; in any other thread the reply is the person's own."""
        info = c.get("thread")
        if c.get("kind") != "thread" or not isinstance(info, dict):
            return
        if info.get("state") == "waiting":
            info["state"] = "working"
            info.pop("question", None)
            info.pop("options", None)
            self.thread_changed()
        else:
            self.thread_person.add(c["id"])

    # ---- the runner ----------------------------------------------------------------------------

    def thread_kick(self) -> None:
        """Let the oldest waiting thread begin, when no thread and no project chat is writing."""
        from architect import threads as real

        chats = [c for c in self.chats.values() if c.get("kind") == "thread"]
        if any(c["thread"].get("state") == "working" for c in chats):
            return
        if any(c["id"] in self.tasks for c in self.chats.values() if c.get("kind") == "project-chat"):
            return  # (a report is being answered: its turn first)
        queued = sorted((c for c in chats if c["thread"].get("state") == "queued"), key=lambda c: c["thread"]["createdAt"])
        if not queued or self.models.get(self.current, {}).get("state") != "loaded":
            return
        c = queued[0]
        info = c["thread"]
        info["state"] = "working"
        info.setdefault("startedAt", now_iso())
        fresh = not c["messages"]
        c["messages"].append({"id": mid(), "role": "user", "content": info["task"] if fresh else real.RESUME,
                              "createdAt": now_iso(), "via": real.VIA_TASK if fresh else real.VIA_GO_ON})
        self.start_reply(c["id"])
        self.thread_changed()

    def thread_script(self, c: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """The reply a project chat or a thread writes next, with what its steps do when they end
        ({step id: function}); None for an ordinary reply."""
        from architect import threads as real

        last = next((m for m in reversed(c["messages"]) if m["role"] == "user"), None)
        if last is None:
            return None
        prompt = last.get("content", "")
        low = prompt.lower()
        if c.get("kind") == "project-chat":
            if last.get("via") == real.VIA_REPORT:
                title = prompt.split("“", 1)[-1].split("”", 1)[0]
                failed = "could not finish" in prompt.splitlines()[0]
                text = (f"The thread “{title}” could not finish. Open it under Threads to see how far it got, or tell "
                        "me to start it again." if failed else
                        f"“{title}” is done. Its result is under Threads on the project's page, and what it made is in "
                        "the library. Tell me if anything in it should change.")
                return {"actions": [("text", text)], "sources": {}, "calls": 1}, {}
            if re.search(r"\b(hi|hello|hey|thanks)\b", low):
                return None
            if "remember" in low:
                fact = re.sub(r"(?i)^.*?remember( that)?\s*", "", prompt).strip() or prompt.strip()
                pid = c["projectId"]

                def save() -> None:
                    self.memory_store.remember(pid, "Decisions", fact[:300])
                    self.memory_learned(pid, "Decisions", fact[:300], c)

                return ({"actions": [*work_step("s1", "remember", "memory", "Saving to memory", "Saved to memory", "Decisions"),
                                     ("text", "I saved that in the project's memory, so every thread knows it.")],
                         "sources": {}, "calls": 2}, {"s1": save})
            if re.search(r"\b(status|how far|threads)\b", low):
                lines = [f"- **{s['title']}**: {s['thread'].get('state')}" for s in self.thread_summaries(c["projectId"])]
                text = "Here is where the threads are:\n\n" + "\n".join(lines) if lines else "This project has no threads yet."
                return ({"actions": [*work_step("s1", "list_threads", "thread-info", "Looking at the threads",
                                                "Looked at the threads", "", f"{len(lines)} threads"), ("text", text)],
                         "sources": {}, "calls": 2}, {})
            topic = (prompt.strip().splitlines() or [""])[0].rstrip(".?!")
            short = topic if len(topic) <= 48 else topic[:48].rsplit(" ", 1)[0]
            plans = [(f"Research: {short}", f"Find out what is needed for this request and write the findings down. "
                                           f"The request: {prompt.strip()}"),
                     (f"Write up: {short}", f"Write a short plan for this request that a person can follow step by "
                                            f"step. The request: {prompt.strip()}")]
            if "ask" in low:
                plans[1] = (plans[1][0], plans[1][1] + " Ask the person about the budget first.")
            actions: list[tuple] = [("think", "This takes several steps. Two threads can do it one after the other.")]
            effects: dict[str, Any] = {}
            for k, (title, task) in enumerate(plans, 1):
                actions += work_step(f"s{k}", "start_thread", "thread", "Starting a thread", "Started a thread", title)
                effects[f"s{k}"] = (lambda title=title, task=task: self._start_quietly(c, title, task))
            actions.append(("text", f"I started two threads. **{plans[0][0]}** collects what we need, and "
                                    f"**{plans[1][0]}** turns it into a plan you can follow. They work one after the "
                                    "other, and I'll tell you here when each one is done."))
            return {"actions": actions, "sources": {}, "calls": 3}, effects
        info = c.get("thread")
        if c.get("kind") != "thread" or not isinstance(info, dict) or c["id"] in self.thread_person:
            return None
        cid = c["id"]
        task = info.get("task", "")
        turn = info["turns"] = int(info.get("turns") or 0) + 1
        done = sum(1 for s in info.get("checklist") or [] if s.get("state") == "done")

        def tick(n: int) -> Any:
            def apply() -> None:
                info["checklist"] = checklist_of(n)
                self.thread_changed()
            return apply

        def check(sid: str, n: int) -> list[tuple]:
            return work_step(sid, "update_checklist", "checklist", "Updating the checklist", "Updated the checklist",
                             "", f"{n} of {len(THREAD_STEPS)} done")

        if not info.get("checklist"):
            return ({"actions": [("think", "First a plan, then the work, one step after another."), *check("s1", 0),
                                 ("text", "I have a plan of four steps. I'm starting with the task and the project's notes.")],
                     "sources": {}, "calls": 2}, {"s1": tick(0)})
        if "fail" in task.lower() and done == 1:
            raise RuntimeError("The model stopped unexpectedly. Try again, or pick a smaller model.")
        if "ask the person" in task.lower() and done == 1 and not info.get("asked"):
            def ask() -> None:
                info.update(state="waiting", question=THREAD_QUESTION, options=list(THREAD_OPTIONS), asked=True)
                self.thread_changed()

            return ({"actions": [*work_step("s1", "ask_user", "checklist", "Asking you a question", "Asked you a question",
                                            THREAD_QUESTION),
                                 ("text", "I need one decision from you before I go on: " + THREAD_QUESTION)],
                     "sources": {}, "calls": 2}, {"s1": ask})
        if done == 0:
            return ({"actions": [*check("s1", 1), ("text", "The task is clear and I read the project's notes. Next I "
                                                           "collect what is needed.")],
                     "sources": {}, "calls": 2}, {"s1": tick(1)})
        if done == 1:
            pid = c["projectId"]

            def note() -> None:
                fact = f"{c['title']}: work can start in the second week of May."
                self.memory_store.remember(pid, "Findings", fact)
                self.memory_learned(pid, "Findings", fact, c)

            return ({"actions": [*check("s1", 2), *work_step("s2", "remember", "memory", "Saving to memory",
                                                             "Saved to memory", "Findings"),
                                 ("text", "I have what I need, and saved the one fact other threads will want.")],
                     "sources": {}, "calls": 3}, {"s1": tick(2), "s2": note})
        if done == 2:
            title = c["title"].split(": ", 1)[-1][:60] or "Result"
            return ({"actions": [*check("s1", 3), ("text", THREAD_DOC.format(title=title, task=task[:300]))],
                     "sources": {}, "calls": 2}, {"s1": tick(3)})

        summary = "The work is done: the result is written up as a document, with a suggestion at the end."

        def finish() -> None:
            info["checklist"] = checklist_of(len(THREAD_STEPS))
            info["result"] = summary
            self.thread_done.add(cid)
            self.thread_changed()

        _ = turn
        return ({"actions": [*work_step("s1", "finish", "checklist", "Finishing", "Finished", "", ""),
                             ("text", summary)], "sources": {}, "calls": 2}, {"s1": finish})

    def _start_quietly(self, parent: dict[str, Any], title: str, task: str) -> None:
        from architect.schema import UserError

        with contextlib.suppress(UserError):
            self.start_thread(parent["projectId"], title, task, "project-chat", parent["id"])

    def thread_reply_done(self, cid: str, msg: dict[str, Any], *, error: bool = False) -> None:
        """A reply ended in a project chat or a thread: what the runner does next."""
        from architect import threads as real

        c = self.chats.get(cid)
        if c is None or not c.get("kind"):
            return
        self.thread_changed()
        loop = asyncio.get_event_loop()
        if c["kind"] == "project-chat":
            loop.call_later(0.05, self.thread_kick)
            return
        info = c["thread"]
        if cid in self.thread_person:  # the person's own turn in a thread: it is as it was
            self.thread_person.discard(cid)
            loop.call_later(0.05, self.thread_kick)
            return
        state = info.get("state")
        if state != "working":  # stopped by the person, or it asked a question
            loop.call_later(0.05, self.thread_kick)
            return
        if error or cid in self.thread_done:
            failed = error and cid not in self.thread_done
            self.thread_done.discard(cid)
            info.update(state="failed" if failed else "review", finishedAt=now_iso(), reported=True)
            if failed:
                info["note"] = str(msg.get("error") or "The reply could not be written.")
            lines = [(real.REPORT_FAILED if failed else real.REPORT_DONE).format(title=c["title"])]
            lines.append(info.get("note") if failed else info.get("result") or real.REPORT_NO_RESULT)
            made = [a["title"] for a in self.artifact_store.list([cid])]
            if made:
                lines.append(real.REPORT_MADE.format(what=", ".join(f"“{t}”" for t in made[:5])))
            parent = self.project_chat(c["projectId"])
            if parent["id"] not in self.tasks:
                parent["messages"].append({"id": mid(), "role": "user", "content": "\n".join(lines),
                                           "createdAt": now_iso(), "via": real.VIA_REPORT})
                parent["updatedAt"] = now_iso()
                loop.call_soon(self.start_reply, parent["id"])
            loop.call_later(0.05, self.thread_kick)
            self.thread_changed()
            return
        c["messages"].append({"id": mid(), "role": "user", "content": real.GO_ON, "createdAt": now_iso(),
                              "via": real.VIA_GO_ON})
        loop.call_soon(self.start_reply, cid)

    def thread_stopped(self, cid: str) -> None:
        """Stop was pressed while a thread wrote (the chat's own Stop button, or "Stop" on its card)."""
        c = self.chats.get(cid)
        if c is None or c.get("kind") != "thread":
            return
        self.thread_done.discard(cid)
        if cid in self.thread_person:
            self.thread_person.discard(cid)
        elif c["thread"].get("state") == "working":
            c["thread"].update(state="stopped", finishedAt=now_iso())
        self.thread_changed()
        asyncio.get_event_loop().call_later(0.05, self.thread_kick)

    def seed_threads(self, pid: str) -> None:
        """A project that has been at work: a project chat, and threads that wait, finished, and stopped."""
        from architect import threads as real

        gemma = {"modelId": "gemma-4-12b-it-Q4_K_M", "modelName": "Gemma 4 12B"}
        parent = self.project_chat(pid)
        ago = dt.timedelta(hours=3)

        def thread(title: str, task: str, state: str, minutes: int, done: int, **more: Any) -> dict[str, Any]:
            cid = uuid.uuid4().hex[:16]
            at = now_iso(-ago + dt.timedelta(minutes=minutes))
            info = {"state": state, "task": task, "createdAt": now_iso(-ago), "startedAt": at, "startedBy": "project-chat",
                    "parentId": parent["id"], "checklist": checklist_of(done), "turns": done + 1, **more}
            if state in ("review", "done", "failed", "stopped"):
                info["finishedAt"] = at
            messages = [{"id": mid(), "role": "user", "content": task, "createdAt": now_iso(-ago), "via": real.VIA_TASK},
                        {"id": mid(), "role": "assistant", "content": "I have a plan of four steps. I'm starting with the "
                         "task and the project's notes.", "createdAt": at, **gemma,
                         "steps": [work_step("s1", "update_checklist", "checklist", "", "Updated the checklist")[-1][1]],
                         "stepsSummary": "Updated the checklist"}]
            self.chats[cid] = {"id": cid, "title": title, "systemPrompt": "", "createdAt": now_iso(-ago), "updatedAt": at,
                               "messages": messages, "generating": False, "starred": False, "projectId": pid,
                               "kind": "thread", "thread": info, "tools": {"web": True}}
            return self.chats[cid]

        said = "Compare the two roof offers and tell me which one to take. Then plan the attic insulation."
        roof = thread("Compare the roof offers", "Compare the two roof offers in the project's files: price, what is "
                      "included, and when work can start. Say which one to take and why.", "review", 24, 4, reported=True,
                      result="The first offer is 1,150 cheaper and includes the battens. The second starts two weeks "
                             "earlier. I suggest the first one; the comparison is in the document.")
        made = {"id": mid(), "role": "assistant", "createdAt": now_iso(-ago + dt.timedelta(minutes=22)), **gemma,
                "content": THREAD_DOC.format(title="Roof offers compared", task="Compare the two roof offers: price, "
                                             "what is included, and when work can start.")}
        self.seal(roof["id"], made)
        roof["messages"] += [
            {"id": mid(), "role": "user", "content": real.GO_ON, "createdAt": now_iso(-ago + dt.timedelta(minutes=21)),
             "via": real.VIA_GO_ON}, made,
            {"id": mid(), "role": "user", "content": real.GO_ON, "createdAt": now_iso(-ago + dt.timedelta(minutes=23)),
             "via": real.VIA_GO_ON},
            {"id": mid(), "role": "assistant", "createdAt": now_iso(-ago + dt.timedelta(minutes=24)), **gemma,
             "content": roof["thread"]["result"],
             "steps": [work_step("s1", "finish", "checklist", "", "Finished")[-1][1]], "stepsSummary": "Finished the work"}]
        thread("Plan the attic insulation", "Plan the attic insulation: material, thickness and the order of the work.",
               "waiting", 41, 1, question=THREAD_QUESTION, options=list(THREAD_OPTIONS))
        thread("List the permits needed", "Find out which permits a new roof needs here and list them.", "done", 12, 4,
               reported=True, result="No permit is needed for a like-for-like roof. Scaffolding on the pavement needs "
                                     "a notice to the town, two weeks ahead.")
        thread("Draft a letter to the neighbours", "Write a short, friendly letter that tells the neighbours about the "
               "building work and the scaffolding.", "stopped", 8, 1)
        parent["messages"] = [
            {"id": mid(), "role": "user", "content": said, "createdAt": now_iso(-ago)},
            {"id": mid(), "role": "assistant", "createdAt": now_iso(-ago + dt.timedelta(minutes=1)), **gemma,
             "content": "I started three threads. **Compare the roof offers** reads both offers, **Plan the attic "
                        "insulation** works out material and thickness, and **List the permits needed** checks the "
                        "paperwork. They work one after the other, and I'll tell you here when each one is done.",
             "steps": [{**work_step(f"s{k}", "start_thread", "thread", "", "Started a thread", t)[-1][1], "at": 0}
                       for k, t in enumerate(("Compare the roof offers", "Plan the attic insulation",
                                              "List the permits needed"), 1)],
             "stepsSummary": "Started 3 threads"},
            {"id": mid(), "role": "user", "createdAt": now_iso(-ago + dt.timedelta(minutes=13)), "via": real.VIA_REPORT,
             "content": real.REPORT_DONE.format(title="List the permits needed") + "\nNo permit is needed for a "
                        "like-for-like roof. Scaffolding on the pavement needs a notice to the town, two weeks ahead."},
            {"id": mid(), "role": "assistant", "createdAt": now_iso(-ago + dt.timedelta(minutes=14)), **gemma,
             "content": "Good news on the paperwork: a like-for-like roof needs no permit. The one thing to do is to "
                        "tell the town about the scaffolding two weeks before work starts."},
            {"id": mid(), "role": "user", "createdAt": now_iso(-ago + dt.timedelta(minutes=25)), "via": real.VIA_REPORT,
             "content": real.REPORT_DONE.format(title="Compare the roof offers") + "\nThe first offer is 1,150 cheaper "
                        "and includes the battens. The second starts two weeks earlier. I suggest the first one; the "
                        "comparison is in the document.\n" + real.REPORT_MADE.format(what="“Roof offers compared”")},
            {"id": mid(), "role": "assistant", "createdAt": now_iso(-ago + dt.timedelta(minutes=26)), **gemma,
             "content": "“Compare the roof offers” is done. The first offer is 1,150 cheaper and includes the battens; "
                        "the second could start two weeks earlier. The thread suggests the first one. The insulation "
                        "thread has a question for you about the budget."},
        ]
        parent["updatedAt"] = now_iso(-ago + dt.timedelta(minutes=41))


class MachinesFake:
    """Settings → Machines (architect.cluster): this machine, the machines it uses, the ones using it."""

    THIS_ID = "a" * 32

    def machines_init(self) -> None:
        self.machine_list: list[dict[str, Any]] = []
        self.machine_users: list[dict[str, Any]] = []
        self.machine_found: list[dict[str, Any]] = []
        self.machine_pairing: dict[str, Any] = {"open": False}
        self.machine_pairing_until = 0.0
        self.machine_cache = 0
        self.machine_used_by: list[str] = []

    @staticmethod
    def fake_machine(name: str, address: str, *, state: str = "ready", gb: int = 48,
                     label: str = "Apple M5 Pro") -> dict[str, Any]:
        texts = {"ready": "Ready", "offline": f"{name} doesn't answer.", "paused": "Not used: switched off here.",
                 "busy": "Busy: another machine is using it."}
        return {"id": uuid.uuid4().hex, "name": name, "os": "macos", "address": address, "enabled": state != "paused",
                "online": state != "offline", "state": state, "stateText": texts.get(state, state), "rttMs": 1.2,
                "memory": {"bytes": gb << 30, "kind": "apple", "label": label, "ramBytes": (gb * 4 // 3) << 30},
                "installing": None, "version": VERSION, "pairedAt": now_iso(), "lastSeen": time.time()}

    def machines_view(self, *, from_pc: bool) -> dict[str, Any]:
        ready = [m for m in self.machine_list if m["state"] in ("ready", "working")]
        mine = 8 << 30  # (the graphics card; lent: + 70% of the RAM with "Lend this computer's memory too")
        lends = mine + (int((32 << 30) * 0.7) if self.settings.get("lendMemory") is True else 0)
        lent = sum(m["memory"]["bytes"] for m in ready)
        if self.machine_pairing.get("open"):
            left = int(self.machine_pairing_until - time.time())
            if left <= 0:
                self.machine_pairing = {"open": False}
            else:
                self.machine_pairing["secondsLeft"] = left
        out = {
            "this": {"id": self.THIS_ID, "name": self.settings.get("machineName") or "GAMING-PC", "os": "windows",
                     "memory": {"bytes": lends, "kind": "gpu+ram" if lends > mine else "gpu",
                                "label": "NVIDIA GeForce RTX 4060" + (" + memory" if lends > mine else ""),
                                "ramBytes": 32 << 30},
                     "lending": self.settings.get("lendMachine") is True, "lendingError": "",
                     "usedBy": list(self.machine_used_by), "port": 8688,
                     "addresses": ["192.168.1.20"] if from_pc else [], "cacheBytes": self.machine_cache,
                     "canLendMemory": True, "lendMemory": self.settings.get("lendMemory") is True,
                     "ramBytes": 32 << 30},
            "machines": copy.deepcopy(self.machine_list),
            "users": copy.deepcopy(self.machine_users),
            "found": copy.deepcopy(self.machine_found),
            "pool": {"bytes": mine + lent, "thisBytes": mine, "lentBytes": lent, "ready": len(ready)},
            "tag": "b12939",
            "models": ["unsloth/Qwen3-235B-A22B-Instruct-2507-GGUF:Q3_K_M"] if ready else [],
        }
        if from_pc:
            out["pairing"] = dict(self.machine_pairing)
        return out

    def machines_summary(self) -> dict[str, Any]:
        ready = [m for m in self.machine_list if m["state"] in ("ready", "working")]
        return {"lending": self.settings.get("lendMachine") is True, "usedBy": list(self.machine_used_by),
                "paired": len(self.machine_list), "ready": len(ready),
                "lentBytes": sum(m["memory"]["bytes"] for m in ready), "pairing": bool(self.machine_pairing.get("open"))}

    def machines_scenario(self, kind: str) -> None:
        self.machines_init()
        if kind in ("paired", "lending"):
            self.machine_list = [self.fake_machine("Mac mini", "192.168.1.31"),
                                 self.fake_machine("MacBook Air", "192.168.1.32", state="offline", gb=16,
                                                   label="Apple M4")]
            self.machine_cache = 0
        if kind == "lending":
            self.settings["lendMachine"] = True
            self.machine_users = [{"id": "c" * 32, "name": "Studio PC", "os": "windows", "pairedAt": now_iso(),
                                   "active": True}]
            self.machine_used_by = ["Studio PC"]
            self.machine_cache = 23 << 30


class Fake(MachinesFake, ScreenFake, ThreadFake):
    def __init__(self, *, first_run: bool, unauth: bool, remote: bool = False) -> None:
        self.remote_view = remote  # every browser is another device unless its page said ?as=pc
        self.machines_init()
        self.tokens: dict[str, str] = {}  # token -> device id
        # code -> {"expires": unix time, "api": API keys only}
        self.pair_codes: dict[str, dict[str, Any]] = {PAIR_FIXED: {"expires": time.time() + 10 * 365 * 86400, "api": False}}
        self.status_subs: set[asyncio.Queue] = set()
        self.chat_subs: dict[str, set[asyncio.Queue]] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.events_blocked_until = 0.0
        self.remote_tries = 0
        self.delays: dict[str, float] = {}  # see /__preview/delay
        self.diagnosing = False  # "Save a test report" is running (a second one gets 409)
        self.stall_epoch = 0  # reply streams opened before the last /__preview/stall-streams are silent
        self.broke_once: set[str] = set()  # "broken" downloads that already stopped once
        self.engine_problem = ""  # "install" or "vc": how the next install goes wrong
        self.vc_runtime_ok = True
        self.find_kind, self.find_seconds = "found", FIND_SECONDS  # see /__preview/find
        self.web_state = "ok"  # see /__preview/web
        self.find_cancel = asyncio.Event()
        self.jobs: set[asyncio.Task] = set()  # folder scans under way
        self.server_error = ""
        self.server_starting = False
        self.settings: dict[str, Any] = {
            "userName": "Alex",
            "startAtLogin": True,
            "openChatOnStartup": True,
            "openAs": "app",
            "autoLoadLastModel": True,
            "modelFolders": ["C:\\Users\\Alex\\Models", "C:\\Users\\Alex\\.lmstudio\\models", "C:\\Users\\Alex\\Downloads"],
            "remoteMode": "off",
            "keepAwake": True,
            "lendMachine": False,
            "machineName": "",
            "lendMemory": False,
            "councilModels": [],
            "requireLoginOnPC": unauth,
            "idleUnloadMinutes": 0,
            "engineBackend": "auto",
            "enginePath": "",
            "checkUpdates": True,
            "engineAutoUpdate": True,
            "appUpdates": "auto",
            "digitalRain": True,
            "rainStrength": "quiet",
            "sendWithEnter": True,
            "webSearch": True,
            "webSearchDefault": False,
            "searxngUrl": "",
            "screenControl": False,
            "screenConfirm": "each",
            "screenMaxActions": 15,
            "screenMaxMinutes": 10,
            "screenKeepDays": 1,
            "artifacts": True,
            "memory": True,
            "memoryAuto": True,
            "voice": True,
            "voiceQuality": "auto",
            "voiceLanguage": "auto",
            "voiceDevice": "auto",
            "talk": True,
            "speakVoice": "af_heart",
            "speakSpeed": "unhurried",
            "talkMode": "hands-free",
            "talkInterrupt": True,
        }
        # Settings revisions, as in architect.app: GET /api/settings carries "revision", and a PUT from an
        # older one applies only the fields that page changed.
        self.settings_rev = 1
        self.settings_snaps: dict[int, dict[str, Any]] = {}
        self.devices: list[dict[str, Any]] = [
            {"id": "dev1a2b3c", "name": "Alex's iPhone", "kind": "app", "createdAt": now_iso(-dt.timedelta(days=9)),
             "lastSeen": now_iso(-dt.timedelta(minutes=14)), "lastIp": "100.101.12.7"},
            {"id": "dev4d5e6f", "name": "iPhone (Safari)", "kind": "browser", "createdAt": now_iso(-dt.timedelta(days=9)),
             "lastSeen": now_iso(-dt.timedelta(days=2)), "lastIp": "100.101.12.7"},
        ]
        self.remote: dict[str, Any] = {"mode": "off", "state": "off", "message": "Only this PC can use Architect."}
        self.remote_conflict = ""  # one of REMOTE_CONFLICTS while something else has the Tailscale address
        self.remote_https_port = 443  # 8443 after "keep both"
        if remote:  # another device can only reach the PC with remote access on
            self.remote_tries = 1  # already set up: turning Tailscale on again goes straight to "on"
            self.settings["remoteMode"] = "tailscale"
            self.remote = {"mode": "tailscale", "state": "on", "url": TS_ADDRESS, "message": MSG_TS_ON}
        self.downloads: dict[str, dict[str, Any]] = {}
        self.models: dict[str, dict[str, Any]] = {}
        self.current = ""
        self.chats: dict[str, dict[str, Any]] = {}
        # Projects: id -> project (files inside, newest first); (project id, file id) -> text / bytes.
        self.projects: dict[str, dict[str, Any]] = {}
        self.file_texts: dict[tuple[str, str], str] = {}
        self.file_bytes: dict[tuple[str, str], bytes] = {}
        self.upload_lock = asyncio.Lock()  # one upload at a time for the whole PC, as in the gateway
        self.features = ["tools", "projects", "effort", "queue", "artifacts", "memory", "threads", "appUpdate", "voice",
                         "talk", "messages", "machines", "council"]  # see /__preview/features
        # Voice typing: "missing" until the (fake, ~2 s) download; --voice ready skips it. Dictations
        # "hear" FAKE_DICTATION, three words per second of loud audio (see /api/dictation).
        self.voice: dict[str, Any] = {"state": "missing", "downloadMB": 1227}
        self.dictations: dict[str, dict[str, Any]] = {}
        self.voice_task: asyncio.Task | None = None
        # Architect's voice (voice conversations, Read aloud): "missing" until its (fake) download;
        # --voice ready skips that too. /api/speech answers with a soft tone, 0.12 s a word.
        self.speech: dict[str, Any] = {"state": "missing", "downloadMB": 334}
        self.speech_task: asyncio.Task | None = None
        self.spoken: list[dict[str, Any]] = []  # what /api/speech was asked to say (newest last)
        self.reactions: list[dict[str, Any]] = []  # thumbs given (GET /__preview/reactions)
        # Architect's own updates (architect/selfupdate.py): a newer version is out.
        self.app_update: dict[str, Any] = {"state": "available", "current": VERSION, "latest": PREVIEW_NEXT_VERSION,
                                           "canInstall": True, "checkedAt": "2026-12-09T03:00:00Z"}
        # Artifacts and memory are the PC's own stores (architect.artifacts, architect.memory) in a
        # folder that lasts as long as this preview.
        from architect.artifacts import ArtifactStore
        from architect.memory import MemoryStore

        self.scratch = Path(tempfile.mkdtemp(prefix="architect-preview-"))
        self.artifact_store = ArtifactStore(self.scratch / "artifacts")
        self.memory_store = MemoryStore(self.scratch / "memory")
        self.memory_rev = 1
        self.memory_recent: dict[str, list[dict[str, Any]]] = {}
        self.screen_init()  # (screen control: see ScreenFake and /__preview/screen)
        self.threads_init()  # (project chat and threads: see ThreadFake)
        if first_run:
            self.engine: dict[str, Any] = {"state": "missing", "message": "llama.cpp isn't installed yet."}
        else:
            self.engine = {"state": "ready", "version": "b12939", "backend": "cuda",
                           "path": "C:\\Users\\Alex\\AppData\\Local\\Architect\\engine\\b12939-cuda\\llama-server.exe",
                           "updateAvailable": "b13020"}
            self._seed_models()
            self._seed_chats()
            self._seed_projects()
            self._seed_artifacts()
            self._seed_memory()
            self.seed_threads("9f2c4e1ab07d4c11")
            self.current = "gemma-4-12b-it-Q4_K_M"
            self.models[self.current]["state"] = "loaded"

    def settings_revision(self) -> int:
        """The revision of the current settings, a new one whenever they changed."""
        if self.settings_snaps.get(self.settings_rev) != self.settings:
            self.settings_rev += 1
            self.settings_snaps[self.settings_rev] = copy.deepcopy(self.settings)
            for old in sorted(self.settings_snaps)[:-SETTINGS_REVISIONS_KEPT]:
                del self.settings_snaps[old]
        return self.settings_rev

    def settings_out(self) -> dict[str, Any]:
        return {**self.settings, "revision": self.settings_revision()}

    # ---- seed data -------------------------------------------------------------------------

    def _model(self, mid_: str, name: str, quant: str, params: str, size_gb: float, *, vision: bool = False,
               fit: str = "gpu", fit_text: str = "Fits your GPU", source: str = "folder", usable: bool = True,
               problem: str = "", ctx: int = 131072, arch: str = "gemma3", tools: bool | None = None,
               thinking: bool | None = None, effort: list[str] | None = None) -> None:
        self.models[mid_] = {
            "id": mid_, "name": name, "quant": quant, "params": params, "arch": arch,
            "sizeBytes": int(size_gb * GIB), "contextMax": ctx, "vision": vision, "source": source,
            "path": f"C:\\Users\\Alex\\Models\\{mid_}.gguf" if source == "folder" else "",
            "state": "unloaded", "progress": 0.0, "current": False, "settings": {}, "fit": fit,
            "fitText": fit_text, "usable": usable, "problem": problem,
        }
        if tools is not None:  # what Architect learned the last time the model was loaded (absent: never loaded)
            self.models[mid_]["tools"] = tools
        if thinking is not None:  # the same for thinking; the levels the picker offers ride along (not listed)
            self.models[mid_]["thinking"] = thinking
            self.models[mid_]["_effort"] = (list(effort) if effort is not None else
                                           ["off", "low", "medium", "high"]) if thinking else []

    def _seed_models(self) -> None:
        self._model("gemma-4-12b-it-Q4_K_M", "Gemma 4 12B", "Q4_K_M", "12B", 7.3, vision=True, tools=True,
                    thinking=True)
        self._model("qwen3.6-35b-a3b-UD-Q4_K_XL", "Qwen 3.6 35B A3B", "UD-Q4_K_XL", "35B-A3B", 20.6,
                    fit="partial", fit_text="Runs partly on CPU, still quick", source="cache", arch="qwen3moe", tools=True,
                    thinking=True, effort=["off", "low", "high"])
        self._model("llama-3.3-8b-instruct-Q8_0", "Llama 3.3 8B Instruct", "Q8_0", "8B", 8.5, arch="llama", tools=False,
                    thinking=False)
        self._model("deepseek-r2-distill-qwen-32b-instruct-preview-Q5_K_M",
                    "DeepSeek R2 Distill Qwen 32B Instruct Preview (Long Name Edition)", "Q5_K_M", "32B", 21.7,
                    fit="partial", fit_text="Runs partly on CPU, slower", arch="qwen2")
        self._model("qwen3.8-235b-a22b-Q4_K_M", "Qwen 3.8 235B A22B", "Q4_K_M", "235B-A22B", 132.0,
                    fit="too-big", fit_text="Too big for this PC", arch="qwen3moe")
        self._model("phi-5-mini-Q4_K_M", "Phi 5 Mini", "Q4_K_M", "4B", 2.4, usable=False,
                    problem="The folder name contains ';' or '#', which llama.cpp can't read. Rename the folder.",
                    arch="phi3")

    def _seed_chats(self) -> None:
        def chat(title: str, ago: dt.timedelta, msgs: list[tuple[str, str, dict[str, Any]]], starred: bool = False) -> None:
            cid = uuid.uuid4().hex[:16]
            t0 = -ago - dt.timedelta(minutes=2 * len(msgs))
            messages = []
            for k, (role, content, extra) in enumerate(msgs):
                m = {"id": mid(), "role": role, "content": content, "createdAt": now_iso(t0 + dt.timedelta(minutes=2 * k))}
                m.update(extra)
                messages.append(m)
            self.chats[cid] = {"id": cid, "title": title, "systemPrompt": "", "createdAt": now_iso(t0),
                               "updatedAt": now_iso(-ago), "messages": messages, "generating": False,
                               "starred": starred}

        gemma = {"modelId": "gemma-4-12b-it-Q4_K_M", "modelName": "Gemma 4 12B"}
        qwen = {"modelId": "qwen3.6-35b-a3b-UD-Q4_K_XL", "modelName": "Qwen 3.6 35B A3B"}

        def stats(tokens: int, tps: float, thinking: int = 0) -> dict[str, Any]:
            s = {"promptTokens": 412, "completionTokens": tokens, "tokensPerSecond": tps,
                 "durationMs": int(tokens / tps * 1000)}
            if thinking:
                s["thinkingMs"] = thinking
            return {"stats": s}

        chat("Explain how transformers work", dt.timedelta(minutes=25), [
            ("user", "Can you explain how transformers work, in simple words?", {}),
            ("assistant", TRANSFORMERS_REPLY, {**gemma, **stats(214, 46.2)}),
            ("user", "Think about it again: what's the single most important idea?", {}),
            ("assistant", "**Attention.** It lets every word look at every other word, so the model understands "
                          "context instead of reading strictly left to right.",
             {**qwen, "reasoning": THINKING, **stats(48, 31.5, thinking=6200)}),
        ])
        chat("Plan a weekend in Lisbon", dt.timedelta(hours=3), [
            ("user", "Plan a relaxed weekend in Lisbon for two.", {}),
            ("assistant", "**Saturday:** Alfama in the morning, lunch at a tasca, sunset at Miradouro da Senhora do Monte.\n\n"
                          "**Sunday:** Belém, pastéis de nata, and a walk along the river to LX Factory.", {**gemma, **stats(96, 44.0)}),
        ])
        chat("Fix the bug in my Python script", dt.timedelta(days=1, hours=2), [
            ("user", "My total() function crashes with IndexError. Here's the loop:\n\nfor i in range(len(items) + 1):\n    result += items[i]['price']", {}),
            ("assistant", BUG_REPLY, {**gemma, **stats(156, 45.1)}),
        ], starred=True)
        chat("A really long title about organizing a home office with plants, good lighting and a standing desk on a budget",
             dt.timedelta(days=4), [
                 ("user", "How do I organize a small home office with plants and good light?", {}),
                 ("assistant", "Put the desk **beside** the window (not facing it) to avoid glare, add one tall plant "
                               "like a snake plant in the corner, and use a warm desk lamp for evenings.", {**gemma, **stats(61, 47.3)}),
             ])
        chat("Recipe ideas for dinner", dt.timedelta(days=12), [
            ("user", "Quick vegetarian dinner ideas?", {}),
            ("assistant", "- Chickpea curry with spinach\n- Mushroom risotto\n- Halloumi and vegetable traybake", {**gemma, **stats(40, 48.0)}),
        ])
        chat("Notes from the book club", dt.timedelta(days=48), [
            ("user", "Summarize our notes on *Klara and the Sun*.", {}),
            ("assistant", "The group agreed the book is about **love and replacement**, told through Klara's hopeful, "
                          "limited view of the world.", {**gemma, **stats(52, 45.5)}),
        ], starred=True)

    def seal(self, cid: str, msg: dict[str, Any]) -> None:
        """A reply ended: keep its artifacts and note them on the message, as architect.app does."""
        msg.pop("artifacts", None)
        if self.settings.get("artifacts") is not True or "artifacts" not in self.features:
            return
        refs = self.artifact_store.seal(cid, msg["id"], msg.get("content") or "", model_name=msg.get("modelName") or "",
                                        ended_well=not msg.get("error"))
        if refs:
            msg["artifacts"] = refs

    def _seed_artifacts(self) -> None:
        """One chat that made a page (two versions), a document and a drawing."""
        gemma = {"modelId": "gemma-4-12b-it-Q4_K_M", "modelName": "Gemma 4 12B"}
        cid = uuid.uuid4().hex[:16]
        turns = [("Make me a small tip calculator page.", ARTIFACT_PAGE_REPLY),
                 ("Start the tip at 20% instead.", ARTIFACT_AGAIN_REPLY),
                 ("Now a checklist for my move, as a document.", ARTIFACT_DOC_REPLY),
                 ("And a logo for the garden club.", ARTIFACT_SVG_REPLY)]
        t0 = -dt.timedelta(minutes=50)
        messages: list[dict[str, Any]] = []
        for k, (ask, answer) in enumerate(turns):
            messages.append({"id": mid(), "role": "user", "content": ask, "createdAt": now_iso(t0 + dt.timedelta(minutes=4 * k))})
            reply = {"id": mid(), "role": "assistant", "content": answer, **gemma,
                     "createdAt": now_iso(t0 + dt.timedelta(minutes=4 * k + 1)),
                     "stats": {"promptTokens": 520, "completionTokens": len(answer) // 4, "tokensPerSecond": 44.0,
                               "durationMs": int(len(answer) / 4 / 44 * 1000)}}
            self.seal(cid, reply)
            messages.append(reply)
        self.chats[cid] = {"id": cid, "title": "Tip calculator and a moving plan", "systemPrompt": "",
                           "createdAt": now_iso(t0), "updatedAt": now_iso(-dt.timedelta(minutes=34)),
                           "messages": messages, "generating": False, "starred": False}

    def _seed_memory(self) -> None:
        store = self.memory_store
        store.remember("app", "About you", "Is called Alex and lives in Lisbon.")
        store.remember("app", "About you", "Works as a nurse, mostly night shifts.")
        store.remember("app", "How to answer", "Prefers short answers in plain words, metric units.")
        store.remember("app", "Home office", "Uses a Windows PC with an RTX 4070 and a standing desk.")
        for p in self.projects.values():
            if p["name"] == "House renovation":
                store.remember(p["id"], "Decisions", "The kitchen gets oak worktops; the budget limit is 18,000.")
                store.remember(p["id"], "People", "The builder is Sam; he works Tuesdays to Fridays.")
        self.memory_recent["app"] = [
            {"at": now_iso(-dt.timedelta(hours=2)), "action": "remember", "scope": "app", "subject": "About you",
             "fact": "Works as a nurse, mostly night shifts.", "chatId": "", "chatTitle": "Plan a weekend in Lisbon"},
            {"at": now_iso(-dt.timedelta(days=1)), "action": "remember", "scope": "app", "subject": "How to answer",
             "fact": "Prefers short answers in plain words, metric units.", "chatId": "",
             "chatTitle": "Recipe ideas for dinner"},
            {"at": now_iso(-dt.timedelta(days=3)), "action": "forget", "scope": "app", "subject": "About you",
             "fact": "Lives in Porto.", "chatId": "", "chatTitle": "Moving checklist"},
        ]

    def memory_learned(self, scope: str, subject: str, fact: str, chat: dict[str, Any]) -> None:
        """Note what was just saved under "Learned lately" (newest first), as the PC does."""
        self.memory_recent.setdefault(scope, []).insert(0, {
            "at": now_iso(), "action": "remember", "scope": scope, "subject": subject, "fact": fact,
            "chatId": chat["id"], "chatTitle": chat.get("title") or ""})
        del self.memory_recent[scope][20:]
        self.memory_changed()

    def memory_scope(self, scope: str) -> bool:
        return scope == "app" or scope in self.projects

    def memory_out(self, scope: str, pc: bool) -> dict[str, Any]:
        out: dict[str, Any] = {"scope": scope, "enabled": self.settings.get("memory") is True,
                               "auto": self.settings.get("memoryAuto") is True,
                               "notes": self.memory_store.notes(scope),
                               "recent": copy.deepcopy(self.memory_recent.get(scope, []))}
        if pc:
            out["folder"] = ("C:\\Users\\Alex\\AppData\\Local\\Architect\\memory\\"
                             + ("app" if scope == "app" else f"projects\\{scope}"))
        return out

    def memory_changed(self) -> None:
        self.memory_rev += 1
        self.emit()

    def artifact_out(self, item: dict[str, Any]) -> dict[str, Any]:
        c = self.chats.get(item["chatId"])
        if c is not None:
            item["chatTitle"] = c.get("title") or ""
            if c.get("projectId") in self.projects:
                item["projectId"] = c["projectId"]
        return item

    def artifact_full(self, aid: str) -> dict[str, Any]:
        out = self.artifact_out(self.artifact_store.summary(aid))
        out["history"] = self.artifact_store.get(aid)["versions"]
        return out

    def _seed_projects(self) -> None:
        """Four projects: one read in full, one too large to read at once, one empty, one small."""
        gemma = {"modelId": "gemma-4-12b-it-Q4_K_M", "modelName": "Gemma 4 12B"}

        def project(pid: str, name: str, description: str, instructions: str, ago: dt.timedelta,
                    starred: bool = False) -> dict[str, Any]:
            p = {"id": pid, "name": name, "description": description, "instructions": instructions,
                 "instructionsBy": "pc", "starred": starred, "createdAt": now_iso(-ago - dt.timedelta(days=20)),
                 "updatedAt": now_iso(-ago), "files": []}
            self.projects[pid] = p
            return p

        def file(p: dict[str, Any], name: str, kind: str, size: int, text: str, ago: dt.timedelta, *,
                 pages: int = 0, status: str = "ready", note: str = "", by: str = "pc") -> None:
            fid = uuid.uuid4().hex[:12]
            p["files"].insert(0, {"id": fid, "name": name, "kind": kind, "sizeBytes": size, "addedAt": now_iso(-ago),
                                  "addedBy": by, "status": status, "note": note, "textChars": len(text),
                                  "pages": pages, "truncated": False, "sha256": uuid.uuid4().hex})
            self.file_texts[(p["id"], fid)] = text
            self.file_bytes[(p["id"], fid)] = text.encode("utf-8") or b"%PDF-1.4\n"

        def chat(p: dict[str, Any], title: str, ago: dt.timedelta, msgs: list[tuple[str, str, dict[str, Any]]]) -> None:
            cid = uuid.uuid4().hex[:16]
            t0 = -ago - dt.timedelta(minutes=2 * len(msgs))
            messages = [{"id": mid(), "role": role, "content": content,
                         "createdAt": now_iso(t0 + dt.timedelta(minutes=2 * k)), **extra}
                        for k, (role, content, extra) in enumerate(msgs)]
            self.chats[cid] = {"id": cid, "title": title, "systemPrompt": "", "createdAt": now_iso(t0),
                               "updatedAt": now_iso(-ago), "messages": messages, "generating": False,
                               "starred": False, "projectId": p["id"]}

        from architect import extract

        house = project("9f2c4e1ab07d4c11", "House renovation", "Offers and notes for the new roof and the attic "
                        "insulation, so the decision is in one place.", "Answer briefly. Prices in euros, with VAT.",
                        dt.timedelta(hours=2), starred=True)
        file(house, "Site photos.pdf", "pdf", 3_912_448, "", dt.timedelta(days=3), pages=6, status="empty",
             note=extract.MSG_SCAN)
        file(house, "Insulation notes.md", "text", len(INSULATION_NOTES), INSULATION_NOTES, dt.timedelta(days=2),
             by="dev1a2b3c")
        file(house, "Offer roof.pdf", "pdf", 482_113, ROOF_OFFER, dt.timedelta(days=1), pages=8)
        sources = [self.file_source(house, 1, "Offer roof.pdf", "page 2", "Price: roof covering and battens EUR 11,400"),
                   self.file_source(house, 2, "Insulation notes.md", "Options", "Wood fibre boards, 200 mm")]
        chat(house, "Compare the roof offers", dt.timedelta(hours=2), [
            ("user", "What does the roof offer cost, and is insulation included?", {}),
            ("assistant", PROJECT_ANSWER, {**gemma, "sources": sources, "stats": {
                "promptTokens": 3120, "completionTokens": 96, "tokensPerSecond": 44.0, "durationMs": 2200}}),
        ])
        chat(house, "Attic insulation thickness", dt.timedelta(days=2), [
            ("user", "How thick should the attic insulation be?", {}),
            ("assistant", "With rafters 160 mm deep, 200 mm of wood fibre boards means adding 40 mm under the "
                          "rafters [1].", {**gemma, "sources": [sources[1]]}),
        ])
        tax = project("4b1d0c9e7a2f3e55", "Tax return 2026", "Receipts, bank statements and the forms for this "
                      "year's return.", "", dt.timedelta(days=5))
        for k, month in enumerate(("January", "February", "March", "April", "May", "June", "July")):
            text = tax_text(month, 6)
            file(tax, f"Bank statement {month}.pdf", "pdf", 220_000 + k * 7_321, text, dt.timedelta(days=30 - k), pages=6)
        chat(tax, "Which receipts are missing?", dt.timedelta(days=6), [
            ("user", "Which months have bookings without a receipt?", {}),
            ("assistant", "January and March have card payments with no receipt noted.", gemma),
        ])
        project("e1d2c3b4a5968778", "Garden plans", "", "", dt.timedelta(days=9))
        club = project("77aa88bb99cc0011", "Book club", "Notes on what we read, and questions for the next meeting. "
                       "We meet on the first Thursday of the month, and whoever hosts chooses the next book.",
                       "Keep answers short and suggest one question for the group.", dt.timedelta(days=14), starred=True)
        file(club, "Questions.md", "text", len(BOOK_NOTES), BOOK_NOTES, dt.timedelta(days=14))

    @staticmethod
    def file_source(p: dict[str, Any], n: int, name: str, where: str, quote: str) -> dict[str, Any]:
        f = next(f for f in p["files"] if f["name"] == name)
        return {"n": n, "kind": "file", "title": name, "fileId": f["id"], "where": where, "quote": quote, "read": True}

    # ---- projects ------------------------------------------------------------------------------

    def project_updated(self, p: dict[str, Any]) -> str:
        """The newer of the project's own last change and its newest chat (ProjectSummary.updatedAt)."""
        times = [p["updatedAt"], *(c["updatedAt"] for c in self.chats.values() if c.get("projectId") == p["id"])]
        return max(times)

    def project_summary(self, p: dict[str, Any]) -> dict[str, Any]:
        states = [s["thread"].get("state") for s in self.thread_summaries(p["id"])]
        return {"id": p["id"], "name": p["name"], "description": p["description"], "starred": p["starred"],
                "updatedAt": self.project_updated(p), "files": len(p["files"]),
                "chats": sum(1 for c in self.chats.values() if c.get("projectId") == p["id"] and not c.get("kind")),
                "threads": sum(1 for st in states if st in ("queued", "working", "waiting")),
                "review": sum(1 for st in states if st in ("review", "failed"))}

    def project_list(self) -> list[dict[str, Any]]:
        out = [self.project_summary(p) for p in self.projects.values()]
        out.sort(key=lambda s: s["updatedAt"], reverse=True)
        out.sort(key=lambda s: not s["starred"])
        return out

    def knowledge(self, p: dict[str, Any]) -> dict[str, Any]:
        """Project.knowledge as architect.app words it: the decision of design 5.4, roughly (every ready
        file's text at about three characters per token, 40 % of the context as the "full" budget)."""
        from architect.tools import est_tokens

        ready = [f for f in p["files"] if f["status"] == "ready"]
        tokens = sum(est_tokens(self.file_texts.get((p["id"], f["id"]), "")) + 30 for f in ready)
        m = self.models.get(self.current)
        if not m:
            return {"tokens": tokens, "exact": False}
        out: dict[str, Any] = {"tokens": tokens, "exact": m["state"] == "loaded", "modelId": m["id"], "modelName": m["name"]}
        if m["state"] == "loaded":
            ctx = int(m.get("settings", {}).get("contextSize") or 16384)
            budget = int(min(ctx, 32768) * 0.4)
            can_search = m.get("tools") is True
            mode = "full" if tokens <= budget else "search" if can_search else "auto"
            out.update(mode=mode, budget=budget, contextSize=ctx, canSearch=can_search)
        return out

    def project_sources(self, c: dict[str, Any]) -> list[dict[str, Any]]:
        """The file sources a reply in this chat's project is given (at most two ready files)."""
        p = self.projects.get(c.get("projectId") or "")
        ready = [f for f in (p["files"] if p else []) if f["status"] == "ready"][:2]
        out = []
        for n, f in enumerate(ready, 1):
            text = re.sub(r"\[page \d+\]|#+ ", "", self.file_texts.get((p["id"], f["id"]), "")).strip()
            out.append({"n": n, "kind": "file", "title": f["name"], "fileId": f["id"],
                        "where": "page 1" if f["pages"] else "", "quote": " ".join(text.split())[:90], "read": True})
        return out

    def project_public(self, pid: str) -> dict[str, Any]:
        p = self.projects[pid]
        files = [{k: v for k, v in f.items() if k != "sha256"} for f in p["files"]]
        ids = [c["id"] for c in self.chats.values() if c.get("projectId") == pid]
        return {**self.project_summary(p), "createdAt": p["createdAt"], "instructions": p["instructions"],
                "instructionsBy": p["instructionsBy"], "files": files, "knowledge": self.knowledge(p),
                "chatId": self.project_chat_id(pid), "threads": self.thread_summaries(pid),
                "artifacts": len(self.artifact_store.list(ids)) if ids else 0,
                "memoryNotes": len(self.memory_store.notes(pid))}

    def add_file(self, pid: str, name: str, data: bytes, by: str) -> tuple[int, dict[str, Any]]:
        """POST /api/projects/{id}/files after the body arrived: (status, ProjectFile or {"error"})."""
        import hashlib

        from architect import extract, projects as real

        p = self.projects.get(pid)
        if p is None:
            return 404, {"error": "That project doesn't exist any more."}
        if not data:
            return 400, {"error": real.MSG_EMPTY_FILE}
        if len(data) > 20 * 1024 * 1024:
            return 413, {"error": real.MSG_TOO_LARGE}
        name = real.clean_file_name(name)
        kind = extract.kind_of(name, data[:extract.SNIFF_BYTES])
        if extract.refusal(kind):
            return 400, {"error": extract.refusal(kind)}
        sha = hashlib.sha256(data).hexdigest()
        if any(f.get("sha256") == sha for f in p["files"]):
            return 409, {"error": real.MSG_DUPLICATE}
        if len(p["files"]) >= 50:
            return 409, {"error": real.MSG_PROJECT_FULL}
        fid = uuid.uuid4().hex[:12]
        f = {"id": fid, "name": name, "kind": kind, "sizeBytes": len(data), "addedAt": now_iso(), "addedBy": by,
             "status": "processing", "note": "", "textChars": 0, "pages": 0, "truncated": False, "sha256": sha}
        p["files"].insert(0, f)
        p["updatedAt"] = now_iso()
        self.file_bytes[(pid, fid)] = data
        task = asyncio.ensure_future(self.read_file(pid, fid))
        self.jobs.add(task)
        task.add_done_callback(self.jobs.discard)
        return 201, {k: v for k, v in f.items() if k != "sha256"}

    async def read_file(self, pid: str, fid: str) -> None:
        """What the reader finds, a moment later: the text of a text file; for other kinds a page of
        made-up text per 40 KB. A name with "scan" has no text, one with "protected" is refused."""
        from architect import extract

        await asyncio.sleep(READ_SECONDS)
        p = self.projects.get(pid)
        f = next((x for x in p["files"] if x["id"] == fid), None) if p else None
        if f is None:
            return
        data = self.file_bytes.get((pid, fid), b"")
        low = f["name"].lower()
        if "protected" in low:
            f.update(status="failed", note=extract.MSG_PROTECTED_PDF)
            return
        if "scan" in low:
            f.update(status="empty", note=extract.MSG_SCAN, pages=1)
            return
        if f["kind"] in ("text", "html"):
            text = extract.decode_text(data) or ""
        else:
            pages = max(1, len(data) // 40_000)
            text = _pages(f["name"], [f"This is the text Architect read from page {k + 1} of {f['name']}." for k in range(pages)],
                          per_page=1)
            f["pages"] = pages
        self.file_texts[(pid, fid)] = text
        f.update(status="ready" if text.strip() else "empty", textChars=len(text),
                 note="" if text.strip() else extract.MSG_NO_TEXT)

    # ---- the pretend PC's folders ---------------------------------------------------------------

    @staticmethod
    def folder_key(path: str) -> str:
        return path.rstrip("\\").lower()

    def models_below(self, path: str) -> list[tuple[str, tuple]]:
        """(folder, model) for every model in ``path`` and the folders below it."""
        key = self.folder_key(path)
        return [(folder, m) for folder, found in FOLDERS.items() for m in found
                if self.folder_key(folder) == key or self.folder_key(folder).startswith(key + "\\")]

    def reads(self, path: str) -> bool:
        """Is this folder in or below one of the model folders in Settings?"""
        key = self.folder_key(path)
        return any(key == k or key.startswith(k + "\\")
                   for k in (self.folder_key(str(f)) for f in self.settings["modelFolders"]) if k)

    def find_result(self) -> dict[str, Any]:
        folders = []
        if self.find_kind in ("found", "partial"):
            for app, path in FOUND_FOLDERS:
                found = [m for _folder, m in self.models_below(path)]
                if found and not self.reads(path):
                    folders.append({"path": path, "name": app or path.rsplit("\\", 1)[-1], "app": app,
                                    "models": len(found), "sizeBytes": int(sum(m[4] for m in found) * GIB),
                                    "names": sorted(m[1] for m in found)[:3]})
        return {"folders": folders, "complete": self.find_kind != "partial", "ollama": self.find_kind == "ollama"}

    def list_folder(self, text: str) -> tuple[dict[str, Any], int]:
        """What POST /api/folders/list answers for ``text``, with the HTTP status."""
        base = {"models": 0, "truncated": False, "usable": False, "error": "", "folders": []}
        path = text.strip().strip('"').replace("/", "\\")
        if not path:
            return {**base, "path": "", "name": "This PC", "parent": None, "folders": [
                *({"name": name, "path": p, "kind": "place"} for name, p in FOLDER_PLACES),
                *({"name": name, "path": p, "kind": "drive"} for name, p in FOLDER_DRIVES)]}, 200
        if path.startswith("\\\\"):
            if path.startswith(("\\\\?\\", "\\\\.\\")) or ":" in path or not path.strip("\\"):
                return {"error": MSG_FOLDER_PATH}, 400
            path = "\\\\" + "\\".join(p for p in path.split("\\") if p)
            return {**base, "path": path, "name": path.rsplit("\\", 1)[-1], "parent": "", "usable": True,
                    "error": MSG_FOLDER_NETWORK}, 200
        if re.fullmatch(r"[A-Za-z]:", path):
            path += "\\"
        if not re.match(r"[A-Za-z]:\\", path) or ":" in path[2:] or ".." in path.split("\\"):
            return {"error": MSG_FOLDER_PATH}, 400
        parts = [p for p in path[3:].split("\\") if p]
        path = path[0].upper() + ":\\" + "\\".join(parts)
        key = self.folder_key(path)
        known = {self.folder_key(p): p for _n, p in FOLDER_DRIVES}
        for folder in FOLDERS:
            bits = folder.split("\\")
            for i in range(1, len(bits) + 1):
                known.setdefault(self.folder_key("\\".join(bits[:i])), "\\".join(bits[:i]) + ("\\" if i == 1 else ""))
        out = {**base, "path": known.get(key, path), "name": parts[-1] if parts else path,
               "parent": path.rsplit("\\", 1)[0] + ("\\" if len(parts) == 1 else "") if parts else ""}
        problem = FOLDER_PROBLEMS.get(out["path"])
        if problem or key not in known:
            return {**out, "error": problem or MSG_FOLDER_GONE}, 200
        children = sorted({k: p for k, p in known.items() if k.startswith(key + "\\") and "\\" not in k[len(key) + 1:]}
                          .values(), key=str.lower)
        out["folders"] = [{"name": p.rsplit("\\", 1)[-1], "path": p, "models": len(self.models_below(p))}
                          for p in children if not p.rsplit("\\", 1)[-1].startswith(".")]
        return {**out, "models": len(self.models_below(path)), "usable": True}, 200

    def rescan_soon(self) -> None:
        task = asyncio.ensure_future(self.rescan())
        self.jobs.add(task)
        task.add_done_callback(self.jobs.discard)

    async def rescan(self) -> None:
        """Read the model folders, as Architect does after one was added: the models in them join the list."""
        await asyncio.sleep(RESCAN_SECONDS)
        for folder, found in FOLDERS.items():
            for file, name, quant, params, size_gb, more in found:
                if file not in self.models and self.reads(folder):
                    self._model(file, name, quant, params, size_gb, **more)
                    self.models[file]["path"] = f"{folder}\\{file}.gguf"
        self.emit()

    def finish_setup(self, models: bool = True) -> None:
        """First-run setup done somewhere else (the tray, another tab): llama.cpp and models are there.
        Without ``models`` only llama.cpp is installed, so setup is at "choose your first model"."""
        self.engine = {"state": "ready", "version": "b13020", "backend": "cuda",
                       "path": "C:\\Users\\Alex\\AppData\\Local\\Architect\\engine\\b13020-cuda\\llama-server.exe"}
        self.vc_runtime_ok, self.server_error = True, ""
        if not models:
            self.emit()
            return
        if not self.models:
            self._seed_models()
        if self.current not in self.models:
            self.current = "gemma-4-12b-it-Q4_K_M"
            self.models[self.current]["state"] = "loaded"
        self.emit()

    # ---- status ----------------------------------------------------------------------------

    def first_run(self) -> bool:
        return not (self.engine.get("state") == "ready" and self.models)

    def current_model_status(self) -> dict[str, Any]:
        m = self.models.get(self.current)
        if not m:
            return {}
        out = {"id": m["id"], "name": m["name"], "state": m["state"], "vision": m["vision"]}
        if m["state"] == "loaded":
            if "tools" in m:
                out["tools"] = m["tools"]
            out["contextSize"] = int(m.get("settings", {}).get("contextSize") or 16384)
        if "thinking" in m:  # (the picker in the message box; known from the last load too)
            out["thinking"] = m["thinking"]
            out["effort"] = list(m.get("_effort") or [])
        if m["state"] == "loading":
            out["progress"] = round(m["progress"], 3)
        if m["state"] == "failed":
            out["message"] = ("The model stopped while loading. It may need more memory than your PC has free. "
                              "Try a smaller model or see Settings → Logs.")
        return out

    def status(self) -> dict[str, Any]:
        return {
            "app": {"name": "Architect", "version": self.app_update.get("current", VERSION), "os": "win32"},
            "engine": dict(self.engine),
            "server": ({"state": "starting"} if self.server_starting else
                       {"state": "error", "message": self.server_error} if self.server_error else
                       {"state": "running" if self.engine.get("state") == "ready" else "stopped"}),
            "model": self.current_model_status(),
            "downloads": [dict(d) for d in self.downloads.values()],
            "remote": dict(self.remote),
            "hardware": {"text": HW_TEXT},
            "firstRun": self.first_run(),
            "features": list(self.features),
            **({"memory": {"version": self.memory_rev, "learning": False}} if "memory" in self.features else {}),
            **({"threads": self.threads_status()} if "threads" in self.features else {}),
            **({"screen": self.screen_status()} if "screen" in self.features else {}),
            **({"voice": self.voice_status()} if "voice" in self.features else {}),
            **({"speech": self.speech_status()} if "talk" in self.features else {}),
            **({"appUpdate": {**self.app_update, "mode": self.settings.get("appUpdates", "auto")}}
               if "appUpdate" in self.features else {}),
            "machines": self.machines_summary(),
        }

    def speech_status(self) -> dict[str, Any]:
        from architect.speech import SPEAK_VOICES

        return {"enabled": self.settings.get("talk") is not False, "voice": self.settings.get("speakVoice") or "af_heart",
                "speed": self.settings.get("speakSpeed") or "unhurried", "running": self.speech.get("state") == "ready",
                "voices": [{"id": v.id, "name": v.name, "description": v.description, "accent": v.accent, "gender": v.gender}
                           for v in SPEAK_VOICES],
                "languages": ["en", "zh"], **self.speech}

    def voice_status(self) -> dict[str, Any]:
        quality = self.settings.get("voiceQuality") or "auto"
        quality = "best" if quality == "auto" else quality
        device = "cpu" if self.settings.get("voiceDevice") == "cpu" else "gpu"
        return {"enabled": self.settings.get("voice") is not False, "quality": quality,
                "model": {"fast": "Fast", "balanced": "Balanced", "best": "Best"}[quality], "device": device,
                "language": self.settings.get("voiceLanguage") or "auto", "running": bool(self.dictations),
                "sessions": len(self.dictations), **self.voice}

    async def install_app_update(self, rollback: bool = False) -> None:
        """Download (with progress), "install" and "restart": the new version then runs."""
        u = self.app_update
        target = u.get("updatedFrom", VERSION) if rollback else u.get("latest", PREVIEW_NEXT_VERSION)
        if not rollback:
            for i in range(1, 11):
                u.update(state="downloading", progress=i / 10)
                self.emit()
                await asyncio.sleep(0.15)
        u.pop("progress", None)
        u.update(state="installing", latest=target)
        self.emit()
        await asyncio.sleep(2.0)
        was = u["current"]
        self.app_update = {"state": "current", "current": target, "canInstall": True, "checkedAt": u.get("checkedAt", ""),
                           "updatedFrom": was, "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                           "updateKind": "rollback" if rollback else "update"}
        if rollback:
            self.app_update.update(state="available", latest=was, skipped=True)
        self.emit()

    # ---- remote access: something else is already shared on the Tailscale address --------------

    def tailscale_url(self) -> str:
        return TS_ADDRESS if self.remote_https_port == 443 else f"{TS_ADDRESS}:{self.remote_https_port}"

    def set_remote_conflict(self, kind: str) -> None:
        self.remote_conflict = kind
        self.remote_https_port = 443
        self.settings["remoteMode"] = "tailscale"
        self.remote = remote_conflict_status(kind)
        self.emit()

    async def resolve_remote(self, how: str, target: str) -> web.Response:
        """What the real RemoteManager.resolve does, as far as a page can tell."""
        kind = self.remote_conflict
        self.settings["remoteMode"] = "tailscale"
        if kind:
            before = self.remote
            conflict = remote_conflict_status(kind)["conflict"]
            self.remote = {"mode": "tailscale", "state": "starting", "message": "Turning on Tailscale access…"}
            self.emit()
            await asyncio.sleep(RESOLVE_SECONDS)
            if how == "replace" and kind == "refuse":
                self.remote = before
                # The refusal gets to the page before the news that the status is back to the
                # choice (as it can with the real thing): "Turning on…" is still the latest there.
                asyncio.get_running_loop().call_later(0.4, self.emit)
                return err("Tailscale refused to remove the other share (access denied). "
                           "Try again from your own Windows account.")
            if how == "replace" and kind == "changed":  # not what the page showed any more: left alone
                self.remote_conflict = "running"
                self.remote = remote_conflict_status("running")
                self.remote["conflict"]["target"] = "http://127.0.0.1:9999"
            elif ((how == "replace" and (target != conflict["target"] or not conflict["canReplace"]))
                  or (how == "keep-both" and not conflict["keepBothUrl"])):
                self.remote = before  # nothing Architect may do: the choice stays as it was
            else:
                self.remote_conflict = ""
                self.remote_https_port = 8443 if how == "keep-both" else 443
        if not self.remote_conflict:
            self.remote_tries = max(self.remote_tries, 2)
            self.remote = {"mode": "tailscale", "state": "on", "url": self.tailscale_url(), "message": MSG_TS_ON}
        self.emit()
        return web.json_response(self.remote)

    def emit(self) -> None:
        st = self.status()
        for q in list(self.status_subs):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(st)

    def models_list(self) -> list[dict[str, Any]]:
        out = []
        for m in self.models.values():
            m = copy.deepcopy(m)
            m["current"] = m["id"] == self.current
            m.pop("_effort", None)
            out.append(m)
        out.sort(key=lambda m: (not m["current"], m["name"].lower()))
        return out

    # ---- models ----------------------------------------------------------------------------

    async def load(self, model_id: str) -> None:
        for m in self.models.values():
            if m["state"] in ("loaded", "loading", "failed"):
                m["state"] = "unloaded"
                m["progress"] = 0.0
        self.current = model_id
        m = self.models[model_id]
        m["state"] = "loading"
        m["progress"] = 0.0
        self.emit()
        steps = 20
        for k in range(1, steps + 1):
            await asyncio.sleep(0.1)
            if self.current != model_id or m["state"] != "loading":
                return
            m["progress"] = k / steps
            if m["fit"] == "too-big" and m["progress"] >= 0.55:
                m["state"] = "failed"
                m["progress"] = 0.0
                self.emit()
                return
            self.emit()
        m["state"] = "loaded"
        m["progress"] = 1.0
        self.emit()

    async def download(self, entry: dict[str, Any]) -> None:
        rid = entry["id"]
        steps = 40
        # A download that stopped half-way continues from there, as with the real partial files.
        before = self.downloads.get(rid)
        first = round(steps * before["done"] / max(1, before["total"])) if before and before["state"] == "failed" else 0
        d = {"id": rid, "name": entry["name"], "done": int(entry["sizeBytes"] * first / steps),
             "total": entry["sizeBytes"], "state": "downloading"}
        self.downloads[rid] = d
        self.emit()
        for k in range(first + 1, steps + 1):
            await asyncio.sleep(0.12)
            if d["state"] != "downloading":
                return
            d["done"] = int(d["total"] * k / steps)
            if "broken" in rid.lower() and rid not in self.broke_once and k >= steps // 4:
                self.broke_once.add(rid)
                d.update(state="failed", error=MSG_DOWNLOAD_STOPPED)  # kept until continued or deleted
                self.emit()
                return
            self.emit()
        d["state"] = "done"
        self._model(rid.split("/")[-1].replace(":", "-"), entry["name"], rid.split(":")[-1], entry["params"],
                    entry["sizeBytes"] / GIB, vision="vision" in entry["tags"], fit=entry["fit"],
                    fit_text=entry["fitText"].replace("Runs great on your GPU", "Fits your GPU"), source="cache")
        self.emit()
        await asyncio.sleep(3)
        self.downloads.pop(rid, None)
        self.emit()

    async def install_engine(self, backend: str) -> None:
        backend = "cuda" if backend in ("", "auto") else backend
        label = {"cuda": "CUDA", "vulkan": "Vulkan", "cpu": "CPU"}.get(backend, backend)
        self.engine = {"state": "installing", "progress": 0.0, "backend": backend,
                       "message": f"Downloading llama.cpp ({label} build)…"}
        self.emit()
        total = 235
        for k in range(1, 31):
            await asyncio.sleep(0.12)
            done = int(total * k / 30)
            self.engine["progress"] = k / 30 * 0.9
            self.engine["message"] = f"Downloading llama.cpp ({label} build) {done} / {total} MB"
            self.emit()
        self.engine["message"] = "Unpacking and checking llama.cpp…"
        self.engine["progress"] = 0.95
        self.emit()
        await asyncio.sleep(0.6)
        problem, self.engine_problem = self.engine_problem, ""
        if problem == "install":
            self.engine = {"state": "error", "message": MSG_INSTALL_FAILED}
            self.emit()
            return
        # Installed, but it can't start without the Visual C++ runtime (engine._start_failure_message).
        self.vc_runtime_ok = problem != "vc"
        self.server_error = MSG_VC_MISSING if problem == "vc" else ""
        self.engine = {"state": "ready", "version": "b13020", "backend": backend,
                       "path": f"C:\\Users\\Alex\\AppData\\Local\\Architect\\engine\\b13020-{backend}\\llama-server.exe"}
        self.emit()

    async def restart_server(self) -> None:
        """llama.cpp is started again: it runs if what stopped it has been put right."""
        if self.server_starting or self.engine.get("state") != "ready":
            return
        self.server_starting = True
        self.emit()
        try:
            await asyncio.sleep(0.8)
        finally:
            self.server_starting = False
        self.server_error = "" if self.vc_runtime_ok else MSG_VC_MISSING
        self.emit()

    def catalog(self) -> list[dict[str, Any]]:
        installed_names = {m["name"] for m in self.models.values()}
        entries = [
            ("unsloth/gemma-4-12b-it-GGUF:Q4_K_M", "Gemma 4 12B", "Google's all-rounder. Fast, understands images, great for everyday questions.", 7.3, "12B", ["fast", "vision"], "gpu", "Runs great on your GPU"),
            ("unsloth/Qwen3.6-35B-A3B-GGUF:Q4_K_M", "Qwen 3.6 35B A3B", "Smart and quick. Strong at reasoning, writing and code.", 20.6, "35B-A3B", ["smart", "coding"], "partial", "Runs, partly on CPU"),
            ("unsloth/Qwen3.8-27B-GGUF:Q4_K_M", "Qwen 3.8 27B", "The most capable model that still runs at home. Thinks before answering.", 16.5, "27B", ["smart", "thinking"], "partial", "Runs, partly on CPU"),
            ("ggml-org/gpt-oss-20b-GGUF:MXFP4", "gpt-oss 20B", "OpenAI's open model. Good at step-by-step reasoning.", 11.3, "20B", ["thinking"], "gpu", "Runs great on your GPU"),
            ("unsloth/Phi-5-mini-GGUF:Q4_K_M", "Phi 5 Mini", "Small and very fast. Good for quick questions on any PC.", 2.4, "4B", ["small", "fast"], "gpu", "Runs great on your GPU"),
            ("unsloth/Qwen3.8-235B-A22B-GGUF:Q4_K_M", "Qwen 3.8 235B A22B", "Frontier-class model for workstations with lots of memory.", 132.0, "235B-A22B", ["smart"], "too-big", "Too big for this PC"),
        ]
        return [{"id": i, "name": n, "description": d, "sizeBytes": int(s * GIB), "params": p, "tags": t, "defaults": {},
                 "fit": f, "fitText": ft, "installed": n in installed_names} for (i, n, d, s, p, t, f, ft) in entries]

    # ---- chats -----------------------------------------------------------------------------

    def summaries(self) -> list[dict[str, Any]]:
        out = []
        for c in self.chats.values():
            preview = ""
            for m in reversed(c["messages"]):
                if m.get("content"):
                    preview = re.sub(r"\s+", " ", m["content"])[:120]
                    break
            out.append({"id": c["id"], "title": c["title"], "updatedAt": c["updatedAt"], "preview": preview,
                        "generating": c["id"] in self.tasks, "messages": len(c["messages"]), "starred": c["starred"]})
            if c.get("projectId") in self.projects:
                out[-1]["projectId"] = c["projectId"]
                if c.get("kind"):  # the project's own chat, or one of its threads
                    out[-1]["kind"] = c["kind"]
                    if isinstance(c.get("thread"), dict):
                        out[-1]["thread"] = copy.deepcopy(c["thread"])
        out.sort(key=lambda s: s["updatedAt"], reverse=True)
        return out

    def chat_public(self, cid: str, pc: bool = True) -> dict[str, Any]:
        from architect.gateway.server import public_chat

        c = copy.deepcopy(self.chats[cid])
        c["generating"] = cid in self.tasks
        if c.get("projectId") not in self.projects:  # a chat of a deleted project is an ordinary chat
            c.pop("projectId", None)
            c.pop("kind", None)
            c.pop("thread", None)
        c["tools"] = self.screen_tools(cid, c.get("tools") or {})
        from architect.chats import light_chat

        c = light_chat(c)
        return c if pc else public_chat(c)

    def publish(self, cid: str, event: dict[str, Any]) -> None:
        for q in list(self.chat_subs.get(cid, ())):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(event)

    def start_reply(self, cid: str, force: str = "", effort: str | None = None, versions: list | None = None) -> str:
        from architect import chats as chats_mod

        c = self.chats[cid]
        cur = self.models.get(self.current, {})
        msg = {"id": mid(), "role": "assistant", "content": "", "reasoning": "", "modelId": self.current,
               "modelName": cur.get("name", ""), "createdAt": now_iso(), "pending": True}
        if effort is not None:  # as the PC: the level becomes the chat's own ("auto" is not stored)
            set_level(c, effort)
        set_level(msg, c.get("effort", "auto"))
        if versions:  # a retried reply keeps the ones before it (the PC's own code: architect.chats)
            msg = chats_mod._with_versions(msg, [*versions, None])
        c["messages"].append(msg)
        c["updatedAt"] = now_iso()
        task = asyncio.ensure_future(self.generate(cid, msg, force))
        self.tasks[cid] = task
        if c.get("kind"):  # (as the PC: pages that show a project chat or a thread look again)
            self.thread_changed()
        task.add_done_callback(lambda _t: self.tasks.pop(cid, None) if self.tasks.get(cid) is _t else None)
        return msg["id"]

    def finish_done(self, cid: str, msg: dict[str, Any]) -> None:
        """A reply finished well: "done", and the oldest waiting message goes out (as architect.chats)."""
        c = self.chats[cid]
        event: dict[str, Any] = {"type": "done", "messageId": msg["id"], "message": copy.deepcopy(msg)}
        queue = c.get("queue") or []
        if queue:
            item = queue.pop(0)
            if not queue:
                c.pop("queue", None)
            user = {"id": mid(), "role": "user", "content": item.get("content", ""), "createdAt": now_iso()}
            if item.get("images"):
                user["images"] = list(item["images"])
            c["messages"].append(user)
            # (the new reply's task starts at the next await, so "done" reaches the readers first)
            event["next"] = {"messageId": user["id"], "assistantId": self.start_reply(cid, "", item.get("effort"))}
        self.publish(cid, with_queue(c, event))

    def publish_queue(self, cid: str) -> None:
        self.publish(cid, {"type": "queue", "queue": copy.deepcopy(self.chats[cid].get("queue") or [])})

    async def play(self, cid: str, msg: dict[str, Any], script: dict[str, Any],
                   effects: dict[str, Any] | None = None) -> dict[str, Any]:
        """Replay a tool scenario (tool_script) as the PC streams it; the finished tool fields.
        ``effects``: what a step does when it ends ({step id: function})."""
        from architect.tools import prompt as tp

        typed = [a for m in self.chats[cid]["messages"] if m["role"] == "user" for a in tp.find_addresses(m.get("content", ""))]
        events, final = play_script(script, msg["id"], typed=typed)
        for pause, ev in events:
            await asyncio.sleep(pause)
            if ev:
                step = ev.get("step") or {}
                if effects and step.get("status") == "done" and step.get("id") in effects:
                    effects.pop(step["id"])()
                apply_event(msg, ev)
                self.publish(cid, ev)
        return final

    async def council_answers(self, cid: str, msg: dict[str, Any], prompt: str) -> None:
        """The council (architect.council): each member of Settings.councilModels (not the chosen
        model) loads, thinks a moment and writes its answer, then the chosen model replies. With
        "council fail" in the message the second member can't be loaded."""
        members = [(mid, self.models[mid]["name"]) for mid in self.settings.get("councilModels") or []
                   if mid in self.models and mid != self.current]
        if not members:
            msg.setdefault("notices", []).append(
                "The council has no models yet, so this reply is from one model. Choose them in Settings → Models → Council.")
            return
        msg["council"] = [{"modelId": mid, "modelName": name, "status": "waiting", "content": ""} for mid, name in members]

        def tell(at: int | None = None) -> None:
            ev: dict[str, Any] = {"type": "council", "messageId": msg["id"]}
            if at is None:
                ev["council"] = copy.deepcopy(msg["council"])
            else:
                ev["at"], ev["answer"] = at, copy.deepcopy(msg["council"][at])
            self.publish(cid, ev)

        tell()
        for i, (_mid, name) in enumerate(members):
            entry = msg["council"][i]
            t0 = time.monotonic()
            try:
                entry["status"] = "loading"
                tell()
                await asyncio.sleep(0.8)
                if "council fail" in prompt and i == 1:
                    raise RuntimeError(f"{name} couldn't be loaded. It may need more memory than your PC has free.")
                entry["status"] = "thinking"
                tell()
                await asyncio.sleep(0.5)
                entry["status"] = "writing"
                tell()
                text = COUNCIL_TAKES[i % len(COUNCIL_TAKES)]
                for chunk in re.findall(r"\S+\s*", text):
                    await asyncio.sleep(0.02)
                    entry["content"] += chunk
                    tell(i)
                entry["status"] = "done"
            except asyncio.CancelledError:
                entry["status"] = "stopped"
                entry["ms"] = int((time.monotonic() - t0) * 1000)
                tell()
                raise
            except RuntimeError as e:
                entry["status"], entry["error"] = "error", str(e)
            entry["ms"] = int((time.monotonic() - t0) * 1000)
            tell()

    async def generate(self, cid: str, msg: dict[str, Any], force: str = "") -> None:
        c = self.chats[cid]
        prompt = next((m["content"] for m in reversed(c["messages"]) if m["role"] == "user"), "").lower()
        try:
            # The server waits for a loading model before replying.
            while self.models.get(self.current, {}).get("state") == "loading":  # noqa: ASYNC110
                await asyncio.sleep(0.1)
            cur = self.models.get(self.current)
            if not cur or cur["state"] != "loaded":
                raise RuntimeError("No model is ready. Pick a model from the model button in the message box, then try again.")
            msg["modelId"], msg["modelName"] = cur["id"], cur["name"]
            if c.get("council") is True and cid not in self.screen_pending:
                await self.council_answers(cid, msg, prompt)
            if cid in self.screen_pending:  # a message from the PC in a chat with screen control on
                self.screen_pending.discard(cid)
                await self.screen_reply(c, msg)
                return
            t0 = time.monotonic()
            thinking_ms = 0
            script = tool_script(prompt, force=force, model_name=cur["name"])
            effects = None
            if c.get("kind") and "threads" in self.features:
                script, effects = self.thread_script(c) or (script, None)
            if script is not None:
                final = await self.play(cid, msg, script, effects)
                msg["content"] = final["content"]
                for key in ("steps", "sources", "notices", "stepsSummary"):
                    if final[key]:
                        msg[key] = final[key]
                msg["stats"] = {"promptTokens": 5210, "completionTokens": int(len(final["content"]) / 4),
                                "tokensPerSecond": round(random.uniform(30, 40), 1),
                                "durationMs": int((time.monotonic() - t0) * 1000)}
                if final["thinkingMs"]:
                    msg["stats"]["thinkingMs"] = final["thinkingMs"]
                if final["calls"] > 1:
                    msg["stats"]["steps"] = final["calls"]
                msg["pending"] = False
                if not msg["reasoning"]:
                    msg.pop("reasoning")
                self.owe_screen_notice(cid, msg)
                self.seal(cid, msg)
                c["updatedAt"] = now_iso()
                self.finish_done(cid, msg)
                self.thread_reply_done(cid, msg)
                return
            level = c.get("effort", "auto")
            can_think = cur.get("thinking") is not False
            if "think forever" in prompt and can_think and level != "off":
                # Thinks until the model's room is used up, and never answers ("THOUGHT_TOO_LONG").
                for chunk in re.findall(r"\S+\s*", THINKING * 3):
                    await asyncio.sleep(0.01)
                    msg["reasoning"] += chunk
                    self.publish(cid, {"type": "delta", "messageId": msg["id"], "reasoning": chunk})
                raise ThoughtTooLong(level, cur.get("_effort") if cur.get("thinking") else None)
            if can_think and (level in ("low", "medium", "high") or ("think" in prompt and level != "off")):
                for chunk in re.findall(r"\S+\s*", THINKING):
                    await asyncio.sleep(0.03)
                    msg["reasoning"] += chunk
                    self.publish(cid, {"type": "delta", "messageId": msg["id"], "reasoning": chunk})
                thinking_ms = int((time.monotonic() - t0) * 1000)
            if "fail" in prompt:
                text = "Let me look into that. The first step is to"
            elif "artifact again" in prompt or "20%" in prompt:
                text = ARTIFACT_AGAIN_REPLY
            elif "artifact doc" in prompt:
                text = ARTIFACT_DOC_REPLY
            elif "artifact script" in prompt:
                text = ARTIFACT_CODE_REPLY
            elif "artifact logo" in prompt:
                text = ARTIFACT_SVG_REPLY
            elif "artifact" in prompt:
                text = ARTIFACT_PAGE_REPLY
            elif "nested quote" in prompt:
                text = DEEP_QUOTE_REPLY
            elif "cut off" in prompt:
                text = CUT_OFF_REPLY
            elif "long" in prompt:
                text = LONG_REPLY
            elif re.search(r"\b(hi|hello|hey)\b", prompt):
                text = SHORT_REPLY
            elif self.project_sources(c):
                text = PROJECT_ANSWER
                msg["sources"] = self.project_sources(c)
            else:
                text = RICH_REPLY
            delay = 0.06 if "long" in prompt else 0.018
            words = re.findall(r"\S+\s*|\n+", text)
            if "artifact" in text.lower():  # (indentation is part of an artifact)
                words = re.findall(r"\s*\S+", text)
                delay = 0.03 if "slow artifact" in prompt else 0.006
            for k in range(0, len(words), 2):
                chunk = "".join(words[k:k + 2])
                await asyncio.sleep(delay)
                msg["content"] += chunk
                self.publish(cid, {"type": "delta", "messageId": msg["id"], "content": chunk})
            if "fail" in prompt:
                raise RuntimeError("The model stopped unexpectedly. Try again, or pick a smaller model.")
            dur = time.monotonic() - t0
            tokens = int(len(words) * 1.3)
            msg["stats"] = {"promptTokens": 380 + len(prompt) // 4, "completionTokens": tokens,
                            "tokensPerSecond": round(random.uniform(38, 48), 1), "durationMs": int(dur * 1000)}
            if thinking_ms:
                msg["stats"]["thinkingMs"] = thinking_ms
            msg["pending"] = False
            if "cut off" in prompt:  # as architect.chats marks a reply that ended because the context was full
                msg["truncated"] = True
            if not msg["reasoning"]:
                msg.pop("reasoning")
            self.owe_screen_notice(cid, msg)
            self.seal(cid, msg)
            c["updatedAt"] = now_iso()
            self.finish_done(cid, msg)
            self.thread_reply_done(cid, msg)
        except asyncio.CancelledError:
            msg["pending"] = False
            msg["error"] = "Stopped"
            self.seal(cid, msg)
            self.screen_stop_notice(cid, msg)
            c["updatedAt"] = now_iso()
            self.publish(cid, with_queue(c, {"type": "done", "messageId": msg["id"], "message": copy.deepcopy(msg)}))
            self.thread_stopped(cid)
            raise
        except ThoughtTooLong as e:
            from architect.chats import ChatManager

            gen = type("Gen", (), {"effort": e.level, "choices": e.choices})()
            error, retry = ChatManager._thought_too_long(gen)  # the PC's own words and suggestion
            msg["pending"] = False
            msg["error"] = error
            if retry:
                msg["retryEffort"] = retry
            c["updatedAt"] = now_iso()
            self.publish(cid, with_queue(c, {"type": "error", "messageId": msg["id"], "error": error,
                                             "message": copy.deepcopy(msg)}))
        except RuntimeError as e:
            msg["pending"] = False
            msg["error"] = str(e)
            c["updatedAt"] = now_iso()
            self.publish(cid, with_queue(c, {"type": "error", "messageId": msg["id"], "error": str(e),
                                             "message": copy.deepcopy(msg)}))
            self.thread_reply_done(cid, msg, error=True)


def with_queue(c: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    """A stream event with the chat's waiting messages, when there are any (as architect.chats)."""
    if c.get("queue"):
        event["queue"] = copy.deepcopy(c["queue"])
    return event


class ThoughtTooLong(Exception):
    """A "think forever" reply: the model thought until its room was used up."""

    def __init__(self, level: str, choices: list[str] | None):
        super().__init__(level)
        self.level, self.choices = level, choices


def set_level(record: dict[str, Any], level: str) -> None:
    """Chat.effort / Message.effort as the PC keeps them: "auto" is not stored."""
    if level == "auto":
        record.pop("effort", None)
    else:
        record["effort"] = level


def effort_problem(data: dict[str, Any]) -> web.Response | None:
    """A thinking level in a request body: 400 with the PC's sentence when it isn't one."""
    from architect.chats import MSG_EFFORT
    from architect.schema import EFFORTS

    value = data.get("effort")
    if value is None or (isinstance(value, str) and value in EFFORTS):
        return None
    return web.json_response({"error": MSG_EFFORT}, status=400)


# ---------------------------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------------------------


def remote_conflict_status(kind: str) -> dict[str, Any]:
    """The RemoteStatus the real RemoteManager gives when something else is shared on the PC's
    Tailscale address, in the real words (architect.remote)."""
    from architect import remote as real

    other = "http://127.0.0.1:8765"
    if kind == "other":
        info = real.parse_serve_status({"Web": {"pc:443": {"Handlers": {"/": {"Path": "C:\\Users\\Alex\\Shared"}}}}})
        listening, program = None, ""
    elif kind == "window":
        info, listening, program = real.ServeInfo(proxy="http://127.0.0.1:3000", foreground=True), True, "node.exe"
    else:
        info = real.ServeInfo(proxy=other)
        listening, program = (True, "example-notes.exe") if kind == "running" else (False, "")
    summary = real.conflict_summary(info, listening, program)
    return {"mode": "tailscale", "state": "error", "url": "", "actionUrl": "",
            "message": f"{summary} {real.MSG_CONFLICT_NEXT}",
            "conflict": {"target": info.target, "listening": listening, "program": program, "summary": summary,
                         "address": TS_ADDRESS, "canReplace": info.replaceable,
                         "keepBothUrl": "" if kind == "full" else f"{TS_ADDRESS}:8443",
                         "command": "tailscale " + " ".join(info.off_args()) if info.replaceable else ""}}


def err(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


def create_app(fake: Fake) -> web.Application:
    from architect import artifacts as real_artifacts
    from architect import projects as real_projects
    from architect.gateway.server import ARTIFACT_CSP
    from architect.artifacts import MSG_VERSION_GONE
    from architect.gateway.server import download_headers
    from architect.schema import MSG_FILE_GONE, MSG_PROJECT_GONE, UserError

    routes = web.RouteTableDef()

    def device_for(request: web.Request) -> dict[str, Any] | None:
        tok = request.cookies.get("architect_token") or request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        dev_id = fake.tokens.get(tok)
        return next((d for d in fake.devices if d["id"] == dev_id), None)

    def view_of(request: web.Request) -> str | None:
        """"device" or "pc" when the page asked for it with ?as=..., else None."""
        want = request.query.get("as") if not request.path.startswith(("/api/", "/v1/", "/__preview/")) else None
        want = want if want in ("device", "pc") else request.cookies.get(VIEW_COOKIE)
        return want if want in ("device", "pc") else None

    def from_pc(request: web.Request) -> bool:
        """Does this request count as the PC itself (the real gateway's local trust)?"""
        view = view_of(request)
        return view == "pc" if view else not fake.remote_view

    def pairing_needed(request: web.Request) -> bool:
        return not from_pc(request) or bool(fake.settings.get("requireLoginOnPC"))

    def pc_only(request: web.Request, message: str) -> web.Response | None:
        """A 403 for a paired device, like the real gateway; None on the PC."""
        return None if from_pc(request) else err(message, 403)

    @web.middleware
    async def middleware(request: web.Request, handler):
        path = request.path
        public = (not path.startswith("/api/") and not path.startswith("/v1/")) or path in ("/api/ping", "/api/auth", "/api/pair")
        if not public and pairing_needed(request) and not device_for(request):
            return err("pairing required", 401)
        if fake.screen_locked(request):  # Architect controls the PC: changes wait (the real gateway's 423)
            from architect.schema import MSG_LOCKED_DEVICE, MSG_LOCKED_PC

            return err(MSG_LOCKED_PC if from_pc(request) else MSG_LOCKED_DEVICE, 423)
        resp = await handler(request)
        want = request.query.get("as")
        if want in ("device", "pc") and not path.startswith(("/api/", "/v1/", "/__preview/")):
            resp.set_cookie(VIEW_COOKIE, want, samesite="Strict", path="/")
        return resp

    async def security_headers(_request: web.Request, resp: web.StreamResponse) -> None:
        # The gateway's own headers, on every answer (streams too): a page that works here is not
        # stopped by the real Content-Security-Policy later.
        add_security_headers(resp)
        if _request.get("sandboxed"):
            resp.headers["Content-Security-Policy"] = "sandbox"
        if _request.get("artifact_view"):  # as the real gateway: a frame that can reach nothing
            resp.headers["Content-Security-Policy"] = ARTIFACT_CSP
            resp.headers["X-Frame-Options"] = "SAMEORIGIN"

    async def late(what: str) -> None:
        if fake.delays.get(what):
            await asyncio.sleep(fake.delays[what])

    async def body(request: web.Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    # ---- auth ------------------------------------------------------------------------------

    @routes.get("/api/ping")
    async def ping(_r):
        return web.json_response({"app": "architect", "version": VERSION})

    @routes.get("/api/auth")
    async def auth(request):
        dev = device_for(request)
        ok = dev is not None or not pairing_needed(request)
        out: dict[str, Any] = {"authenticated": ok, "local": from_pc(request), "pairingRequired": not ok}
        if dev:
            out["device"] = {**dev, "current": True}
        return web.json_response(out)

    @routes.post("/api/pair")
    async def pair(request):
        data = await body(request)
        code = re.sub(r"[\s-]", "", str(data.get("code", ""))).upper()
        await asyncio.sleep(0.35)
        entry = fake.pair_codes.get(code)
        if entry is None or entry["expires"] < time.time():
            return err("That code didn't work or has expired. Make a new one on your PC in Settings → Connect iPhone.")
        if entry["api"]:  # a code made for an API key works once, as in the real gateway
            del fake.pair_codes[code]
        # A code made for API keys always makes an "api" device, whatever the client asked for.
        kind = "api" if entry["api"] else data.get("kind") if data.get("kind") in ("browser", "app") else "browser"
        default = {"app": "iPhone app", "api": "API client"}.get(kind, "Browser")
        dev = {"id": "dev" + secrets.token_hex(3), "name": " ".join(str(data.get("name") or "").split())[:64] or default,
               "kind": kind, "createdAt": now_iso(), "lastSeen": now_iso(), "lastIp": "100.101.12.7"}
        fake.devices.append(dev)
        token = secrets.token_urlsafe(32)
        fake.tokens[token] = dev["id"]
        resp = web.json_response({"token": token, "device": {**dev, "current": True}},  # as the gateway answers
                                 headers={"Cache-Control": "no-store"})
        if kind == "browser":  # the native app and API keys send the token themselves: no cookie
            resp.set_cookie("architect_token", token, httponly=True, samesite="Strict", max_age=10 * 365 * 86400, path="/")
        return resp

    @routes.post("/api/logout")
    async def logout(request):
        dev = device_for(request)
        if dev:
            fake.devices.remove(dev)
        resp = web.json_response({})
        resp.del_cookie("architect_token", path="/")
        return resp

    @routes.get("/api/devices")
    async def devices(request):
        me = device_for(request)
        return web.json_response([{**d, "current": me is not None and d["id"] == me["id"]} for d in fake.devices])

    @routes.patch("/api/devices")
    async def rename_device(request):
        me = device_for(request)
        own = me is not None and request.query.get("id") == me["id"]
        if not own and (refused := pc_only(request, MSG_PC_ONLY_DEVICES)) is not None:
            return refused
        data = await body(request)
        for d in fake.devices:
            if d["id"] == request.query.get("id"):
                d["name"] = str(data.get("name", d["name"]))[:60] or d["name"]
                return web.json_response(d)
        return err("Not found.", 404)

    @routes.delete("/api/devices")
    async def delete_device(request):
        me = device_for(request)
        own = me is not None and request.query.get("id") == me["id"]
        if not own and (refused := pc_only(request, MSG_PC_ONLY_DEVICES)) is not None:
            return refused
        fake.devices = [d for d in fake.devices if d["id"] != request.query.get("id")]
        resp = web.json_response({})
        if own:
            resp.del_cookie("architect_token", path="/")
        return resp

    @routes.post("/api/devices/pair-code")
    async def pair_code(request):
        if (refused := pc_only(request, MSG_PC_ONLY_CODES)) is not None:
            return refused
        kind = (await body(request)).get("kind", "browser")
        if kind not in ("browser", "app", "api"):
            return err("“kind” must be browser, app or api.")
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        raw = "".join(random.choice(alphabet) for _ in range(8))
        fake.pair_codes[raw] = {"expires": time.time() + 600, "api": kind == "api"}
        code = f"{raw[:4]}-{raw[4:]}"
        base = fake.remote.get("url") or f"http://{request.host}"
        url = f"{base}/#pair={code}"
        qr = segno.make(url, error="m").png_data_uri(scale=8, border=2)
        return web.json_response({"code": code, "expiresAt": now_iso(dt.timedelta(minutes=10)), "url": url, "qr": qr,
                                  "serverUrl": base})

    # ---- status ----------------------------------------------------------------------------

    @routes.get("/api/status")
    async def status(request):
        from architect.gateway.server import public_status

        st = fake.status()
        return web.json_response(st if from_pc(request) else public_status(st))

    @routes.get("/api/events")
    async def events(request):
        if time.time() < fake.events_blocked_until:
            return err("Architect is restarting.", 503)
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                           "X-Accel-Buffering": "no"})
        await resp.prepare(request)
        q: asyncio.Queue = asyncio.Queue(maxsize=200)
        fake.status_subs.add(q)
        from architect.gateway.server import public_status

        def view(st: dict[str, Any]) -> dict[str, Any]:  # another device: no typed text
            return st if pc else public_status(st)

        pc = from_pc(request)
        try:
            await resp.write(f"event: status\ndata: {json.dumps(view(fake.status()))}\n\n".encode())
            while True:
                try:
                    st = await asyncio.wait_for(q.get(), 20)
                except asyncio.TimeoutError:
                    await resp.write(b": ping\n\n")
                    continue
                if st is None:
                    break
                await resp.write(f"event: status\ndata: {json.dumps(view(st))}\n\n".encode())
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            fake.status_subs.discard(q)
        return resp

    @routes.post("/__preview/drop-events")
    async def drop_events(request):
        fake.events_blocked_until = time.time() + float(request.query.get("seconds", "3"))
        for q in list(fake.status_subs):
            q.put_nowait(None)
        return web.json_response({})

    @routes.post("/__preview/finish-setup")
    async def finish_setup(request):
        fake.finish_setup(models=request.query.get("models") != "0")
        return web.json_response({"firstRun": fake.first_run()})

    @routes.post("/__preview/delay")
    async def delay(request):
        what = request.query.get("what", "")
        if what not in DELAYS:
            return err(f"what must be one of: {', '.join(DELAYS)}.")
        fake.delays[what] = max(0.0, float(request.query.get("seconds", "0")))
        return web.json_response({})

    @routes.post("/__preview/stall-streams")
    async def stall_streams(_r):
        fake.stall_epoch += 1
        return web.json_response({})

    @routes.post("/__preview/restart")
    async def restart(_r):
        fake.settings_snaps.clear()
        fake.settings_rev += 1000
        return web.json_response({})

    @routes.post("/__preview/fail-downloads")
    async def fail_downloads(_r):
        stopped = [d for d in fake.downloads.values() if d["state"] == "downloading"]
        for d in stopped:
            d.update(state="failed", error=MSG_DOWNLOAD_STOPPED)
        fake.emit()
        return web.json_response({"failed": [d["id"] for d in stopped]})

    @routes.post("/__preview/engine-problem")
    async def engine_problem(request):
        kind = request.query.get("kind", "install")
        if kind not in ("install", "vc", "fixed"):
            return err("kind must be install, vc or fixed.")
        if kind == "fixed":
            fake.vc_runtime_ok = True  # (llama.cpp stays stopped until it is started again)
        else:
            fake.engine_problem = kind
        return web.json_response({})

    @routes.post("/__preview/engine-went-back")
    async def engine_went_back(request):
        fake.engine = {k: v for k, v in fake.engine.items() if k != "message"}
        if not request.query.get("clear"):
            fake.engine.update(state="ready", message=ENGINE_WENT_BACK)
        fake.emit()
        return web.json_response({})

    @routes.post("/__preview/remote-conflict")
    async def remote_conflict(request):
        kind = request.query.get("kind", "leftover")
        if kind not in REMOTE_CONFLICTS:
            return err(f"kind must be one of: {', '.join(REMOTE_CONFLICTS)}.")
        fake.set_remote_conflict(kind)
        return web.json_response(fake.remote)

    @routes.get("/api/hardware")
    async def hardware(_r):
        return web.json_response({
            "os": "Windows 11 Pro (24H2)", "cpu": "AMD Ryzen 7 7800X3D 8-Core Processor", "cores": 8, "threads": 16,
            "ramBytes": 32 * GIB, "ramFreeBytes": 19 * GIB,
            "gpus": [{"name": "NVIDIA GeForce RTX 4070", "vendor": "nvidia", "vramBytes": 12 * GIB, "freeBytes": 11 * GIB,
                      "driver": "581.29", "cuda": "13.0", "computeCap": "8.9", "integrated": False}],
            "recommendedBackend": "cuda", "detectedAt": now_iso()})

    @routes.get("/api/logs")
    async def logs(request):
        src = request.query.get("source", "server")
        t = dt.datetime.now()
        lines = []
        for k in range(60):
            ts = (t - dt.timedelta(seconds=(60 - k) * 7)).strftime("%H:%M:%S")
            if src == "server":
                msg = random.choice([
                    "srv  log_server_r: request: POST /v1/chat/completions 127.0.0.1 200",
                    "slot launch_slot_: id  0 | task 812 | processing task",
                    "slot update_slots: id  0 | task 812 | prompt processing progress, n_past = 412, progress = 1.000000",
                    "slot      release: id  0 | task 812 | stop processing: n_past = 640, truncated = 0",
                    "srv  update_slots: all slots are idle",
                    "load_tensors: offloaded 49/49 layers to GPU",
                    "llama_context: n_ctx = 16384, n_batch = 2048",
                ])
            else:
                msg = random.choice([
                    "INFO architect.gateway: GET /api/events 200",
                    "INFO architect.app: model gemma-4-12b-it-Q4_K_M loaded in 2.1 s",
                    "INFO architect.remote: tailscale status: running, https available",
                    "INFO architect.chats: reply finished (214 tokens, 46.2 tok/s)",
                ])
            lines.append(f"{ts} {msg}")
        return web.Response(text="\n".join(lines) + "\n", content_type="text/plain")

    # ---- models ----------------------------------------------------------------------------

    @routes.get("/api/models")
    async def models(_r):
        return web.json_response({"current": fake.current, "models": fake.models_list()})

    @routes.post("/api/models/select")
    async def select(request):
        model_id = str((await body(request)).get("id", ""))
        m = fake.models.get(model_id)
        if not m:
            return err("That model isn't on this PC anymore.", 404)
        if not m["usable"]:
            return err(m["problem"])
        asyncio.ensure_future(fake.load(model_id))
        return web.json_response({}, status=202)

    @routes.post("/api/models/unload")
    async def unload(_r):
        m = fake.models.get(fake.current)
        if m:
            m["state"] = "unloaded"
            m["progress"] = 0.0
        fake.emit()
        return web.json_response({}, status=202)

    @routes.post("/api/models/settings")
    async def model_settings(request):
        data = await body(request)
        m = fake.models.get(str(data.get("id", "")))
        if not m:
            return err("Not found.", 404)
        m["settings"] = dict(data.get("settings") or {})
        if m["state"] == "loaded":
            asyncio.ensure_future(fake.load(m["id"]))
        out = copy.deepcopy(m)
        out["current"] = m["id"] == fake.current
        return web.json_response(out)

    @routes.post("/api/models/rescan")
    async def rescan(_r):
        fake.rescan_soon()
        return web.json_response({}, status=202)

    # Looking through the PC's folders: for the PC itself only, as in the real gateway.
    @routes.post("/api/models/find")
    async def find_models(request):
        if (refused := pc_only(request, MSG_PC_ONLY_FILES)) is not None:
            return refused
        if fake.find_kind == "busy":
            return err(MSG_FILES_BUSY, 503)
        fake.find_cancel = cancel = asyncio.Event()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(cancel.wait(), fake.find_seconds)
        out = fake.find_result()
        return web.json_response({**out, "folders": [], "complete": False} if cancel.is_set() else out)

    @routes.post("/api/models/find/cancel")
    async def find_cancel(request):
        if (refused := pc_only(request, MSG_PC_ONLY_FILES)) is not None:
            return refused
        fake.find_cancel.set()
        return web.json_response({"ok": True})

    @routes.post("/api/folders/list")
    async def folders_list(request):
        if (refused := pc_only(request, MSG_PC_ONLY_FILES)) is not None:
            return refused
        path = (await body(request)).get("path", "")
        if not isinstance(path, str) or len(path) > 1024 or re.search(r"[\x00-\x1f\x7f]", path):
            return err("“path” must be the full path of a folder (or empty for the list of drives).")
        out, status = fake.list_folder(path)
        return web.json_response(out, status=status)

    @routes.post("/__preview/find")
    async def find_setup(request):
        kind = request.query.get("kind", "found")
        if kind not in FIND_KINDS:
            return err(f"kind must be one of: {', '.join(FIND_KINDS)}.")
        try:
            seconds = float(request.query.get("seconds", FIND_SECONDS))
        except ValueError:
            return err("seconds must be a number.")
        fake.find_kind, fake.find_seconds = kind, max(0.0, min(seconds, 600.0))
        return web.json_response({"kind": fake.find_kind, "seconds": fake.find_seconds})

    @routes.get("/api/catalog")
    async def catalog(_r):
        return web.json_response(fake.catalog())

    @routes.post("/api/models/download")
    async def download(request):
        rid = str((await body(request)).get("id", "")).strip()
        entry = next((e for e in fake.catalog() if e["id"] == rid), None)
        if entry is None:
            if not re.fullmatch(r"[\w.-]+/[\w.-]+(:[\w.-]+)?", rid):
                return err("That doesn't look like a Hugging Face model. Use the form user/repo:QUANT.")
            name = rid.split("/")[-1].split(":")[0].replace("-GGUF", "").replace("-", " ")
            entry = {"id": rid, "name": name, "sizeBytes": int(4.1 * GIB), "params": "", "tags": [], "fit": "gpu",
                     "fitText": "Runs great on your GPU"}
        if rid in fake.downloads and fake.downloads[rid]["state"] == "downloading":
            return err("That model is already downloading.", 409)
        asyncio.ensure_future(fake.download(entry))
        return web.json_response({}, status=202)

    @routes.post("/api/models/download/cancel")
    async def cancel_download(request):
        rid = str((await body(request)).get("id", ""))
        d = fake.downloads.pop(rid, None)
        if d:
            d["state"] = "cancelled"
        fake.emit()
        return web.json_response({})

    @routes.delete("/api/models")
    async def delete_model(request):
        model_id = request.query.get("id", "")
        m = fake.models.get(model_id)
        if not m:
            return err("Not found.", 404)
        if m["source"] != "cache":
            return err("Architect only deletes models it downloaded. Delete your own files in File Explorer.")
        del fake.models[model_id]
        if fake.current == model_id:
            fake.current = ""
        fake.emit()
        return web.json_response({})

    # ---- chats -----------------------------------------------------------------------------

    def get_chat(request) -> dict[str, Any] | None:
        return fake.chats.get(request.match_info["id"])

    def force_problem(c: dict[str, Any], force: Any) -> web.Response | None:
        """send/regenerate with "force": 400 for anything but web_search, 409 when it can't be."""
        if force in ("", None):
            return None
        if force != "web_search":
            return err('"force" can only be "web_search".')
        if not c.get("tools", {}).get("web") or fake.settings["webSearch"] is not True:
            return err(MSG_FORCE_OFF, 409)
        if fake.models.get(fake.current, {}).get("tools") is False:
            return err("This model can't use tools.", 409)
        return None

    @routes.get("/api/chats")
    async def chats(_r):
        return web.json_response(fake.summaries())

    @routes.post("/api/chats")
    async def create_chat(request):
        data = await body(request)
        await late("create")
        project_id = data.get("projectId") or ""
        if project_id and (not isinstance(project_id, str) or project_id not in fake.projects):
            return err(MSG_PROJECT_GONE, 404)
        cid = uuid.uuid4().hex[:16]
        sent_tools = isinstance(data.get("tools"), dict)
        tools = data["tools"] if sent_tools else {}
        if tools.get("screen") is True and (why := fake.screen_reason(None, pc=from_pc(request))):
            return err(why, 409 if from_pc(request) else 403)
        # As the PC: "On in new chats" only for an app that sends "tools" (2.0 and later; an older
        # app doesn't show the setting, so its new chats don't search the web unasked).
        if isinstance(tools.get("web"), bool):
            web_on = tools["web"]
        else:
            web_on = sent_tools and fake.settings["webSearchDefault"] is True
        fake.chats[cid] = {"id": cid, "title": str(data.get("title", "")), "systemPrompt": str(data.get("systemPrompt", "")),
                           "createdAt": now_iso(), "updatedAt": now_iso(), "messages": [], "generating": False,
                           "starred": False, "tools": {"web": web_on, "webBy": "pc" if from_pc(request) else "device"}}
        if project_id:
            fake.chats[cid]["projectId"] = project_id
        if data.get("council") is True:
            fake.chats[cid]["council"] = True
        if tools.get("screen") is True:
            fake.screen_armed.add(cid)
            fake.emit()
        return web.json_response(fake.chat_public(cid, from_pc(request)))

    @routes.get("/api/chats/{id}")
    async def chat_get(request):
        await late("chat")
        c = get_chat(request)
        return web.json_response(fake.chat_public(c["id"], from_pc(request))) if c else err("This chat was deleted.", 404)

    @routes.patch("/api/chats/{id}")
    async def chat_patch(request):
        c = get_chat(request)
        if not c:
            return err("This chat was deleted.", 404)
        data = await body(request)
        if "title" in data:
            c["title"] = str(data["title"]).strip()[:200]
        if "systemPrompt" in data:
            c["systemPrompt"] = str(data["systemPrompt"])
        if "starred" in data:
            c["starred"] = bool(data["starred"])
        if "council" in data and data["council"] is not None:
            if not isinstance(data["council"], bool):
                return err("“council” must be true or false.")
            if data["council"]:
                c["council"] = True
            else:
                c.pop("council", None)
        if "projectId" in data and data["projectId"] is not None:
            project_id = data["projectId"]
            if not isinstance(project_id, str):
                return err("“projectId” must be text.")
            if project_id and project_id not in fake.projects:
                return err(MSG_PROJECT_GONE, 404)
            if project_id:
                c["projectId"] = project_id
            else:
                c.pop("projectId", None)
        tools = data.get("tools")
        screen = tools.get("screen") if isinstance(tools, dict) else None
        if screen is True and (why := fake.screen_reason(c, pc=from_pc(request))):
            return err(why, 409 if from_pc(request) else 403)
        if isinstance(tools, dict) and isinstance(tools.get("web"), bool):
            c["tools"] = {"web": tools["web"], "webBy": "pc" if from_pc(request) else "device"}
        if isinstance(screen, bool):
            if screen:
                fake.screen_armed.add(c["id"])
                fake.screen_why.pop(c["id"], None)
                fake.emit()
            else:
                fake.screen_disarm(c["id"])
        elif not from_pc(request) and ("systemPrompt" in data or isinstance(tools, dict)):
            dev = device_for(request)
            fake.screen_disarm(c["id"], f"Switched off: this chat was changed from {(dev or {}).get('name') or 'another device'}.")
        problem = effort_problem(data)
        if problem:
            return problem
        if data.get("effort") is not None:
            set_level(c, data["effort"])
        return web.json_response(fake.chat_public(c["id"], from_pc(request)))

    @routes.delete("/api/chats/{id}")
    async def chat_delete(request):
        c = get_chat(request)
        if c:
            t = fake.tasks.get(c["id"])
            if t:
                t.cancel()
            del fake.chats[c["id"]]
            fake.artifact_store.delete_for_chat(c["id"])
        return web.json_response({})

    @routes.post("/api/chats/{id}/send")
    async def chat_send(request):
        c = get_chat(request)
        if not c:
            return err("This chat was deleted.", 404)
        if c["id"] in fake.tasks:
            return err("Architect is still writing a reply in this chat.", 409)
        data = await body(request)
        content = str(data.get("content", ""))
        images = [i for i in (data.get("images") or []) if isinstance(i, str) and i.startswith("data:image/")]
        if not content.strip() and not images:
            return err("Type a message first.")
        if images and not fake.models.get(fake.current, {}).get("vision"):
            return err("This model can't see images. Pick a model that supports images.")
        force = data.get("force", "")
        spoken = data.get("spoken", False)
        if not isinstance(spoken, bool):
            return err("“spoken” must be true or false.")
        problem = force_problem(c, force) or effort_problem(data)
        if problem:
            return problem
        await late("send")
        if c["id"] not in fake.chats:
            return err("This chat was deleted.", 404)
        if c["id"] in fake.tasks:
            return err("Architect is still writing a reply in this chat.", 409)
        msg = {"id": mid(), "role": "user", "content": content, "createdAt": now_iso()}
        if images:
            msg["images"] = images[:8]
        if spoken:
            msg["spoken"] = True
        fake.thread_person_writes(c)
        c["messages"].append(msg)
        if c["id"] in fake.screen_armed and fake.settings.get("screenControl") is True:
            if from_pc(request):
                fake.screen_pending.add(c["id"])
            else:  # only the PC itself may start a screen run: this one switches the chat off
                from architect import screen as real

                dev = device_for(request)
                fake.screen_disarm(c["id"], f"Switched off: this chat was changed from {(dev or {}).get('name') or 'another device'}.")
                fake.screen_owed[c["id"]] = real.SKIPPED_NOTICE.format(reason=real.SKIP_NOT_PC)
        if not c["title"]:
            first = (content.strip().splitlines() or ["Image"])[0]
            c["title"] = first if len(first) <= 60 else first[:60].rsplit(" ", 1)[0] + "…"
        aid = fake.start_reply(c["id"], force, data.get("effort"))
        return web.json_response({"message": msg, "assistantId": aid})

    @routes.post("/api/chats/{id}/regenerate")
    async def chat_regenerate(request):
        c = get_chat(request)
        if not c:
            return err("This chat was deleted.", 404)
        if c["id"] in fake.tasks:
            return err("Architect is still writing a reply in this chat.", 409)
        data = await body(request)
        force = data.get("force", "")
        problem = force_problem(c, force) or effort_problem(data)
        if problem:
            return problem
        from architect import chats as chats_mod

        msgs = c["messages"]
        cut = len(msgs)
        while cut and msgs[cut - 1]["role"] == "assistant":
            cut -= 1
        message_id = data.get("messageId", "")
        if message_id:
            at = next((i for i, m in enumerate(msgs) if m["id"] == message_id and m["role"] == "assistant"), -1)
            if at < 0:
                return err(chats_mod.MESSAGE_NOT_FOUND, 404)
            if at < cut and c.get("kind"):
                return err(chats_mod.NOT_EDITABLE, 409)
            cut = at
        versions = None
        if cut < len(msgs):
            if any((m.get("content") or "").strip() for m in msgs[cut:]):
                versions = chats_mod._versions_here(msgs, cut)
            elif chats_mod.has_versions(msgs[cut]):
                versions = [v for k, v in enumerate(msgs[cut]["alts"]) if k != msgs[cut]["alt"]]
        del msgs[cut:]
        return web.json_response({"assistantId": fake.start_reply(c["id"], force, data.get("effort"), versions)})

    # Message actions (Architect 2.2), with the PC's own code for versions (architect.chats).
    def message_at(c: dict[str, Any], message_id: str, role: str | None = None) -> int:
        return next((i for i, m in enumerate(c["messages"]) if m["id"] == message_id and (role is None or m["role"] == role)), -1)

    @routes.post("/api/chats/{id}/messages/{message}/edit")
    async def message_edit(request):
        from architect import chats as chats_mod

        c = get_chat(request)
        if not c:
            return err("This chat was deleted.", 404)
        if c["id"] in fake.tasks:
            return err("Architect is still writing a reply in this chat.", 409)
        if c.get("kind"):
            return err(chats_mod.NOT_EDITABLE, 409)
        data = await body(request)
        content = data.get("content")
        if not isinstance(content, str):
            return err("The message must be text.")
        problem = effort_problem(data)
        if problem:
            return problem
        msgs = c["messages"]
        i = message_at(c, request.match_info["message"], "user")
        if i < 0:
            return err(chats_mod.MESSAGE_NOT_FOUND, 404)
        if not content.strip() and not msgs[i].get("images"):
            return err("Type a message first.")
        await late("send")
        user = {"id": mid(), "role": "user", "content": content, "createdAt": now_iso()}
        if msgs[i].get("images"):
            user["images"] = list(msgs[i]["images"])
        user = chats_mod._with_versions(user, [*chats_mod._versions_here(msgs, i), None])
        msgs[i:] = [user]
        aid = fake.start_reply(c["id"], "", data.get("effort"))
        return web.json_response({"message": chats_mod.light_message(copy.deepcopy(user)), "assistantId": aid})

    @routes.delete("/api/chats/{id}/messages/{message}")
    async def message_delete(request):
        from architect import chats as chats_mod

        c = get_chat(request)
        if not c:
            return err("This chat was deleted.", 404)
        if c["id"] in fake.tasks:
            return err("Architect is still writing a reply in this chat.", 409)
        if c.get("kind"):
            return err(chats_mod.NOT_EDITABLE, 409)
        msgs = c["messages"]
        i = message_at(c, request.match_info["message"])
        if i < 0:
            return err(chats_mod.MESSAGE_NOT_FOUND, 404)
        if chats_mod.has_versions(msgs[i]):
            versions = list(msgs[i]["alts"])
            shown = msgs[i]["alt"]
            del versions[shown]
            if len(versions) == 1:
                msgs[i:] = versions[0]
            else:
                chats_mod._show_version(msgs, i, versions, max(0, shown - 1))
        else:
            end = i + 1
            if msgs[i]["role"] == "user":
                while end < len(msgs) and msgs[end]["role"] == "assistant":
                    end += 1
            del msgs[i:end]
        c["updatedAt"] = now_iso()
        return web.json_response(fake.chat_public(c["id"], from_pc(request)))

    @routes.post("/api/chats/{id}/messages/{message}/version")
    async def message_version(request):
        from architect import chats as chats_mod

        c = get_chat(request)
        if not c:
            return err("This chat was deleted.", 404)
        if c["id"] in fake.tasks:
            return err("Architect is still writing a reply in this chat.", 409)
        if c.get("kind"):
            return err(chats_mod.NOT_EDITABLE, 409)
        version = (await body(request)).get("version")
        msgs = c["messages"]
        i = message_at(c, request.match_info["message"])
        if i < 0:
            return err(chats_mod.MESSAGE_NOT_FOUND, 404)
        if (not chats_mod.has_versions(msgs[i]) or isinstance(version, bool) or not isinstance(version, int)
                or not 0 <= version < len(msgs[i]["alts"])):
            return err("That version doesn't exist any more.", 404)
        if version != msgs[i]["alt"]:
            chats_mod._show_version(msgs, i, chats_mod._versions_here(msgs, i), version)
        return web.json_response(fake.chat_public(c["id"], from_pc(request)))

    @routes.put("/api/chats/{id}/messages/{message}/reaction")
    async def message_reaction(request):
        from architect import chats as chats_mod
        from architect.gateway.server import public_message

        c = get_chat(request)
        if not c:
            return err("This chat was deleted.", 404)
        data = await body(request)
        i = message_at(c, request.match_info["message"], "assistant")
        if i < 0:
            return err(chats_mod.MESSAGE_NOT_FOUND, 404)
        msg = c["messages"][i]
        if msg.get("pending"):
            return err("Wait until Architect has finished this reply.", 409)
        value = data.get("value")
        if value in ("", None):
            msg.pop("reaction", None)
        else:
            clean = chats_mod.clean_reaction(data)
            if clean is None:
                return err("“value” must be “up”, “down” or empty.")
            msg["reaction"] = {**clean, "at": now_iso()}
            fake.reactions.append({"chatId": c["id"], "messageId": msg["id"], **msg["reaction"]})
        out = chats_mod.light_message(copy.deepcopy(msg))
        return web.json_response({"message": out if from_pc(request) else public_message(out)})

    @routes.post("/api/chats/{id}/stop")
    async def chat_stop(request):
        c = get_chat(request)
        if c and fake.screen_run and fake.screen_run["chatId"] == c["id"]:
            fake.stop_screen("chat")
        elif c and c["id"] in fake.tasks:
            fake.tasks[c["id"]].cancel()
        return web.json_response({})

    # The queue: messages typed while a reply is being written (docs/API.md, "Waiting messages").
    def queued(c: dict[str, Any], request) -> dict[str, Any] | None:
        return next((q for q in c.get("queue") or [] if q["id"] == request.match_info.get("item")), None)

    def queue_out(c: dict[str, Any]) -> dict[str, Any]:
        return {"queue": copy.deepcopy(c.get("queue") or [])}

    @routes.post("/api/chats/{id}/queue")
    async def queue_add(request):
        c = get_chat(request)
        if not c:
            return err("This chat was deleted.", 404)
        data = await body(request)
        content = str(data.get("content", ""))
        images = [i for i in (data.get("images") or []) if isinstance(i, str) and i.startswith("data:image/")]
        if not content.strip() and not images:
            return err("Type a message or attach an image first.")
        problem = effort_problem(data)
        if problem:
            return problem
        queue = c.get("queue") or []
        if c["id"] not in fake.tasks and not queue:  # nothing runs and nothing waits: sent at once
            sent = await chat_send(request)
            return web.json_response({"queue": [], "sent": json.loads(sent.body)}, status=sent.status)
        if len(queue) >= 10:
            return err("You can line up to 10 messages. Wait for one to go out, or remove one.", 409)
        item = {"id": mid(), "content": content, "createdAt": now_iso(), "via": "pc" if from_pc(request) else "dev"}
        if images:
            item["images"] = images[:8]
        if isinstance(data.get("effort"), str):
            item["effort"] = data["effort"]
        c["queue"] = [*queue, item]
        fake.publish_queue(c["id"])
        return web.json_response(queue_out(c))

    @routes.patch("/api/chats/{id}/queue/{item}")
    async def queue_edit(request):
        c = get_chat(request)
        item = queued(c, request) if c else None
        if not item:
            return err("That message isn't waiting any more. It may have been sent or removed already.", 404)
        data = await body(request)
        content = data.get("content")
        if not isinstance(content, str) or (not content.strip() and not item.get("images")):
            return err("Type a message or attach an image first.")
        item["content"] = content
        fake.publish_queue(c["id"])
        return web.json_response(queue_out(c))

    @routes.delete("/api/chats/{id}/queue/{item}")
    async def queue_remove(request):
        c = get_chat(request)
        if not c:
            return err("This chat was deleted.", 404)
        c["queue"] = [q for q in c.get("queue") or [] if q["id"] != request.match_info.get("item")]
        if not c["queue"]:
            c.pop("queue")
        fake.publish_queue(c["id"])
        return web.json_response(queue_out(c))

    @routes.post("/api/chats/{id}/queue/{item}/send")
    async def queue_send_now(request):
        c = get_chat(request)
        item = queued(c, request) if c else None
        if not item:
            return err("That message isn't waiting any more. It may have been sent or removed already.", 404)
        c["queue"].remove(item)
        if not c["queue"]:
            c.pop("queue")
        task = fake.tasks.get(c["id"])
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        msg = {"id": mid(), "role": "user", "content": item["content"], "createdAt": now_iso()}
        if item.get("images"):
            msg["images"] = item["images"]
        c["messages"].append(msg)
        aid = fake.start_reply(c["id"], "", item.get("effort"))
        return web.json_response({"message": msg, "assistantId": aid})

    @routes.get("/api/chats/{id}/stream")
    async def chat_stream(request):
        c = get_chat(request)
        if not c:
            return err("This chat was deleted.", 404)
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                           "X-Accel-Buffering": "no"})
        await resp.prepare(request)

        from architect.gateway.server import public_event

        pc = from_pc(request)

        from architect.chats import light_event

        async def send(ev: dict[str, Any]) -> None:
            ev = light_event(ev)
            await resp.write(f"data: {json.dumps(ev if pc else public_event(ev))}\n\n".encode())

        cid = c["id"]
        if cid not in fake.tasks:
            await send(with_queue(c, {"type": "idle"}))
            return resp
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        fake.chat_subs.setdefault(cid, set()).add(q)
        epoch = fake.stall_epoch
        try:
            pending = next((m for m in reversed(c["messages"]) if m.get("pending")), None)
            if pending:
                await send(with_queue(c, {"type": "snapshot", "messageId": pending["id"], "message": copy.deepcopy(pending)}))
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), 20)
                except asyncio.TimeoutError:
                    ev = None
                if fake.stall_epoch != epoch:
                    # /__preview/stall-streams: nothing more arrives here, and it never closes.
                    fake.chat_subs.get(cid, set()).discard(q)
                    await asyncio.sleep(3600)
                    break
                if ev is None:
                    await resp.write(b": ping\n\n")
                    continue
                await send(ev)
                if ev["type"] in ("done", "error"):
                    break
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            fake.chat_subs.get(cid, set()).discard(q)
        return resp

    # ---- projects --------------------------------------------------------------------------

    id_re = re.compile(r"^[a-f0-9]{8,32}$")

    def get_project(request) -> dict[str, Any] | None:
        pid = request.match_info["id"]
        return fake.projects.get(pid) if id_re.match(pid) else None

    def get_file(p: dict[str, Any], request) -> dict[str, Any] | None:
        fid = request.match_info["file"]
        return next((f for f in p["files"] if f["id"] == fid), None) if id_re.match(fid) else None

    def unreachable() -> web.Response | None:
        """While /__preview/drop-events holds, reading a project fails as if the PC were away."""
        return err("Architect is restarting.", 503) if time.time() < fake.events_blocked_until else None

    def caller(request) -> str:
        dev = device_for(request)
        return "pc" if from_pc(request) else (dev["id"] if dev else "device")

    def project_text(data: dict[str, Any], key: str, limit: int) -> tuple[str | None, web.Response | None]:
        if key not in data or data[key] is None:
            return None, None
        if not isinstance(data[key], str):
            return None, err(f"“{key}” must be text.")
        if len(data[key]) > limit:
            return None, err(f"“{key}” can be at most {limit:,} characters.")
        return data[key], None

    @routes.get("/api/projects")
    async def projects_list(_r):
        await late("projects")
        return unreachable() or web.json_response(fake.project_list())

    @routes.post("/api/projects")
    async def project_create(request):
        data = await body(request)
        name, problem = project_text(data, "name", 200)
        if problem:
            return problem
        if not (name or "").strip():
            return err(real_projects.MSG_NAME)
        description, problem = project_text(data, "description", 2_000)
        instructions, problem2 = project_text(data, "instructions", 200_000)
        if problem or problem2:
            return problem or problem2
        if len(fake.projects) >= 200:
            return err(real_projects.MSG_TOO_MANY_PROJECTS, 409)
        pid = uuid.uuid4().hex[:16]
        fake.projects[pid] = {"id": pid, "name": " ".join((name or "").split()), "description": (description or "").strip(),
                              "instructions": instructions or "", "instructionsBy": caller(request), "starred": False,
                              "createdAt": now_iso(), "updatedAt": now_iso(), "files": []}
        return web.json_response(fake.project_public(pid), status=201)

    @routes.get("/api/projects/{id}")
    async def project_get(request):
        await late("projects")
        problem = unreachable()
        if problem:
            return problem
        p = get_project(request)
        return web.json_response(fake.project_public(p["id"])) if p else err(MSG_PROJECT_GONE, 404)

    @routes.post("/api/projects/{id}/chat")
    async def project_chat(request):
        p = get_project(request)
        if not p:
            return err(MSG_PROJECT_GONE, 404)
        return web.json_response(fake.chat_public(fake.project_chat(p["id"])["id"], from_pc(request)))

    @routes.post("/api/projects/{id}/threads")
    async def thread_start(request):
        p = get_project(request)
        if not p:
            return err(MSG_PROJECT_GONE, 404)
        data = await body(request)
        title, task = data.get("title") or "", data.get("task") or ""
        if not isinstance(title, str) or not isinstance(task, str) or not task.strip():
            return err("Say what the thread should do.")
        try:
            c = fake.start_thread(p["id"], title, task, caller(request))
        except UserError as e:
            return user_error(e)
        return web.json_response(fake.chat_public(c["id"], from_pc(request)), status=201)

    @routes.post("/api/chats/{id}/thread")
    async def thread_action(request):
        c = get_chat(request)
        if not c:
            return err("This chat was deleted.", 404)
        data = await body(request)
        answer = data.get("answer") if isinstance(data.get("answer"), str) else ""
        try:
            fake.thread_action(c["id"], data.get("action"), answer, caller(request))
        except UserError as e:
            return user_error(e)
        return web.json_response(fake.chat_public(c["id"], from_pc(request)))

    @routes.patch("/api/projects/{id}")
    async def project_patch(request):
        p = get_project(request)
        if not p:
            return err(MSG_PROJECT_GONE, 404)
        data = await body(request)
        values = {}
        for key, limit in (("name", 200), ("description", 2_000), ("instructions", 200_000)):
            value, problem = project_text(data, key, limit)
            if problem:
                return problem
            values[key] = value
        if values["name"] is not None and not values["name"].strip():
            return err(real_projects.MSG_NAME)
        if "starred" in data and data["starred"] is not None and not isinstance(data["starred"], bool):
            return err("“starred” must be true or false.")
        if values["name"] is not None:
            p["name"] = " ".join(values["name"].split())
        if values["description"] is not None:
            p["description"] = values["description"].strip()
        if values["instructions"] is not None:
            p["instructions"] = values["instructions"]
            p["instructionsBy"] = caller(request)
        if isinstance(data.get("starred"), bool):
            p["starred"] = data["starred"]
        if any(v is not None for v in values.values()):
            p["updatedAt"] = now_iso()
        return web.json_response(fake.project_public(p["id"]))

    @routes.delete("/api/projects/{id}")
    async def project_delete(request):
        chats_how = request.query.get("chats", "keep")
        if chats_how not in ("keep", "delete"):
            return err("“chats” must be keep or delete.")
        p = get_project(request)
        if not p:
            return err(MSG_PROJECT_GONE, 404)
        for cid, c in list(fake.chats.items()):
            if c.get("projectId") != p["id"]:
                continue
            if chats_how == "delete":
                t = fake.tasks.get(cid)
                if t:
                    t.cancel()
                del fake.chats[cid]
                fake.artifact_store.delete_for_chat(cid)
            else:
                c.pop("projectId", None)
        fake.memory_store.clear(p["id"])
        for key in [k for k in fake.file_texts if k[0] == p["id"]]:
            fake.file_texts.pop(key, None)
        for key in [k for k in fake.file_bytes if k[0] == p["id"]]:
            fake.file_bytes.pop(key, None)
        del fake.projects[p["id"]]
        return web.json_response({"ok": True})

    @routes.post("/api/projects/{id}/files")
    async def project_add_file(request):
        """The real gateway's order: announced size, the one upload lock, the project's own limits,
        then the body (read in pieces; /__preview/delay?what=upload spreads it over N seconds)."""
        import base64
        import binascii

        length = request.content_length
        if length is None:
            return err("Architect couldn't tell how large the file is. Try again.", 411)
        if length > MAX_UPLOAD_BODY:
            return err(real_projects.MSG_TOO_LARGE, 413)
        p = get_project(request)
        if not p:
            return err(MSG_PROJECT_GONE, 404)
        if fake.upload_lock.locked():
            return err(UPLOAD_RETRY_NOTE, 409)
        async with fake.upload_lock:
            if len(p["files"]) >= 50:
                return err(real_projects.MSG_PROJECT_FULL, 409)
            spread = fake.delays.get("upload", 0.0)
            chunks, got = [], 0
            while True:
                chunk = await request.content.read(64 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
                got += len(chunk)
                if got > MAX_UPLOAD_BODY:
                    return err(real_projects.MSG_TOO_LARGE, 413)
                if spread:
                    await asyncio.sleep(spread * len(chunk) / max(1, length))
            try:
                data = json.loads(b"".join(chunks))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return err("Send JSON.", 400)
            name, encoded = (data.get("name"), data.get("data")) if isinstance(data, dict) else (None, None)
            if not isinstance(name, str) or not name.strip() or len(name) > 1000:
                return err("The file needs a name.")
            if not isinstance(encoded, str):
                return err("The file couldn't be read. Try adding it again.")
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError):
                return err("The file couldn't be read. Try adding it again.")
            if p["id"] not in fake.projects:
                return err(MSG_PROJECT_GONE, 404)
            status, out = fake.add_file(p["id"], name, raw, caller(request))
            return web.json_response(out, status=status)

    @routes.delete("/api/projects/{id}/files/{file}")
    async def project_delete_file(request):
        p = get_project(request)
        if not p:
            return err(MSG_PROJECT_GONE, 404)
        f = get_file(p, request)
        if not f:
            return err(MSG_FILE_GONE, 404)
        p["files"].remove(f)
        fake.file_texts.pop((p["id"], f["id"]), None)
        fake.file_bytes.pop((p["id"], f["id"]), None)
        p["updatedAt"] = now_iso()
        return web.json_response({"ok": True})

    def strict_int(request, key: str, default: int, lo: int, hi: int | None) -> int | None:
        raw = request.query.get(key)
        if raw is None:
            return default
        if not re.fullmatch(r"\d{1,9}", raw) or int(raw) < lo or (hi is not None and int(raw) > hi):
            return None
        return int(raw)

    @routes.get("/api/projects/{id}/files/{file}/text")
    async def project_file_text(request):
        p = get_project(request)
        if not p:
            return err(MSG_PROJECT_GONE, 404)
        f = get_file(p, request)
        if not f:
            return err(MSG_FILE_GONE, 404)
        offset = strict_int(request, "offset", 0, 0, None)
        limit = strict_int(request, "limit", 20_000, 1, 200_000)
        if offset is None:
            return err("“offset” must be 0 or more.")
        if limit is None:
            return err("“limit” must be a whole number from 1 to 200000.")
        text = fake.file_texts.get((p["id"], f["id"]), "")
        return web.json_response({"text": text[offset:offset + limit], "offset": offset, "total": len(text)})

    @routes.get("/api/projects/{id}/files/{file}/download")
    async def project_file_download(request):
        from architect.gateway.server import download_headers

        p = get_project(request)
        f = get_file(p, request) if p else None
        if not f:
            return err(MSG_FILE_GONE, 404)
        return web.Response(body=fake.file_bytes.get((p["id"], f["id"]), b""), headers=download_headers(f["name"]))

    # ---- artifacts (the PC's own store and checks; docs/API.md "Artifacts") -------------------

    ART_ID = re.compile(r"^[a-f0-9]{8,32}$")

    def user_error(e: Exception) -> web.Response:
        return err(getattr(e, "message", str(e)), getattr(e, "status", 400))

    def artifact_id(request) -> str | None:
        aid = request.match_info.get("id", "")
        return aid if ART_ID.match(aid) else None

    @routes.get("/api/artifacts")
    async def artifacts_list(request):
        chat_id, project_id = request.query.get("chat", ""), request.query.get("project", "")
        if chat_id:
            ids: list[str] | None = [chat_id]
        elif project_id:
            if project_id not in fake.projects:
                return err(MSG_PROJECT_GONE, 404)
            ids = [cid for cid, c in fake.chats.items() if c.get("projectId") == project_id]
        else:
            ids = None
        return web.json_response({"artifacts": [fake.artifact_out(a) for a in fake.artifact_store.list(ids)]})

    @routes.get("/api/artifacts/{id}")
    async def artifact_get(request):
        try:
            return web.json_response(fake.artifact_full(artifact_id(request) or "-"))
        except UserError as e:
            return user_error(e)

    @routes.post("/api/artifacts/{id}/versions")
    async def artifact_save(request):
        data = await body(request)
        if not isinstance(data.get("content"), str):
            return err("“content” must be text.")
        try:
            fake.artifact_store.add_version(artifact_id(request) or "-", data["content"],
                                            by="pc" if from_pc(request) else caller(request))
            return web.json_response(fake.artifact_full(artifact_id(request) or "-"), status=201)
        except UserError as e:
            return user_error(e)

    @routes.patch("/api/artifacts/{id}")
    async def artifact_rename(request):
        data = await body(request)
        if not isinstance(data.get("title"), str) or not data["title"].strip():
            return err("Give the artifact a title.")
        try:
            fake.artifact_store.rename(artifact_id(request) or "-", data["title"])
            return web.json_response(fake.artifact_full(artifact_id(request) or "-"))
        except UserError as e:
            return user_error(e)

    @routes.delete("/api/artifacts/{id}")
    async def artifact_delete(request):
        try:
            fake.artifact_store.delete(artifact_id(request) or "-")
        except UserError as e:
            return user_error(e)
        return web.json_response({"ok": True})

    def artifact_version(request) -> tuple[dict, dict] | web.Response:
        raw = request.match_info.get("n", "")
        if not (raw.isascii() and raw.isdigit() and len(raw) <= 6 and int(raw) >= 1):
            return err(MSG_VERSION_GONE, 404)
        try:
            return fake.artifact_store.version(artifact_id(request) or "-", int(raw))
        except UserError as e:
            return user_error(e)

    @routes.get("/api/artifacts/{id}/versions/{n}/view")
    async def artifact_view(request):
        found = artifact_version(request)
        if isinstance(found, web.Response):
            return found
        summary, version = found
        document = real_artifacts.view_document(summary.get("kind", ""), version.get("content", ""))
        if document is None:
            return err("This kind of artifact has no live preview.", 404)
        request["artifact_view"] = True  # (security_headers puts the frame's own policy on it)
        return web.Response(text=document, content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @routes.get("/api/artifacts/{id}/versions/{n}/download")
    async def artifact_download(request):
        found = artifact_version(request)
        if isinstance(found, web.Response):
            return found
        summary, version = found
        name = real_artifacts.file_name(summary.get("title", ""), summary.get("language", ""), summary.get("kind", ""))
        request["sandboxed"] = True
        return web.Response(body=version.get("content", "").encode("utf-8"), headers=download_headers(name))

    # ---- memory: Architect's own (/api/memory) and a project's (/api/projects/{id}/memory) -------

    NOTE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")

    def add_memory_routes(prefix: str) -> None:
        def scope_of(request) -> str | None:
            scope = request.match_info.get("id", "app")
            return scope if fake.memory_scope(scope) else None

        def note_of(request) -> str:
            note = request.match_info.get("note", "")
            return note if NOTE_ID.match(note) else "-"

        async def memory_get(request):
            scope = scope_of(request)
            if scope is None:
                return err(MSG_PROJECT_GONE, 404)
            return web.json_response(fake.memory_out(scope, from_pc(request)))

        async def note_get(request):
            scope = scope_of(request)
            if scope is None:
                return err(MSG_PROJECT_GONE, 404)
            try:
                return web.json_response(fake.memory_store.read(scope, note_of(request)))
            except UserError as e:
                return user_error(e)

        async def note_create(request):
            scope = scope_of(request)
            if scope is None:
                return err(MSG_PROJECT_GONE, 404)
            data = await body(request)
            if not isinstance(data.get("name"), str) or not data["name"].strip():
                return err("Give the note a name.")
            try:
                saved = fake.memory_store.save(scope, None, name=data["name"], text=str(data.get("text") or ""))
            except UserError as e:
                return user_error(e)
            fake.memory_changed()
            return web.json_response(saved, status=201)

        async def note_update(request):
            scope = scope_of(request)
            if scope is None:
                return err(MSG_PROJECT_GONE, 404)
            data = await body(request)
            try:
                saved = fake.memory_store.save(scope, note_of(request), name=data.get("name"), text=data.get("text"))
            except UserError as e:
                return user_error(e)
            fake.memory_changed()
            return web.json_response(saved)

        async def note_delete(request):
            scope = scope_of(request)
            if scope is None:
                return err(MSG_PROJECT_GONE, 404)
            try:
                fake.memory_store.delete(scope, note_of(request))
            except UserError as e:
                return user_error(e)
            fake.memory_changed()
            return web.json_response({"ok": True})

        async def memory_clear(request):
            scope = scope_of(request)
            if scope is None:
                return err(MSG_PROJECT_GONE, 404)
            fake.memory_store.clear(scope)
            fake.memory_recent.pop(scope, None)
            fake.memory_changed()
            return web.json_response({"ok": True})

        async def memory_export(request):
            scope = scope_of(request)
            if scope is None:
                return err(MSG_PROJECT_GONE, 404)
            request["sandboxed"] = True
            name = "Architect memory.md" if scope == "app" else "Project memory.md"
            return web.Response(body=fake.memory_store.export(scope).encode("utf-8"), headers=download_headers(name))

        routes.get(prefix)(memory_get)
        routes.delete(prefix)(memory_clear)
        routes.get(prefix + "/export")(memory_export)
        routes.post(prefix + "/notes")(note_create)
        routes.get(prefix + "/notes/{note}")(note_get)
        routes.patch(prefix + "/notes/{note}")(note_update)
        routes.delete(prefix + "/notes/{note}")(note_delete)

    add_memory_routes("/api/memory")
    add_memory_routes("/api/projects/{id}/memory")

    @routes.post("/__preview/features")
    async def features(request):
        """Status.features from now on (an older Architect: ?list=tools, or ?list= for none)."""
        known = ("tools", "projects", "effort", "screen", "queue", "artifacts", "memory", "threads")
        fake.features = [f for f in request.query.get("list", "").split(",") if f in known]
        fake.emit()
        return web.json_response({"features": fake.features})

    @routes.post("/__preview/hostile-project")
    async def hostile_project(_r):
        """A project whose name, description, instructions and file name carry markup."""
        pid = uuid.uuid4().hex[:16]
        fake.projects[pid] = {"id": pid, "name": f"Project {HOSTILE}", "description": f"About {HOSTILE} <b>bold</b>",
                              "instructions": f"Answer with {HOSTILE}", "instructionsBy": "pc", "starred": True,
                              "createdAt": now_iso(), "updatedAt": now_iso(), "files": []}
        status, f = fake.add_file(pid, "Notes.txt", f"Text with {HOSTILE} in it.\n".encode(), "pc")
        assert status == 201
        # The PC cleans file names; this one is left raw, to show the page doesn't rely on that.
        fake.projects[pid]["files"][0]["name"] = f"Notes {HOSTILE}.txt"
        return web.json_response({"id": pid})

    # ---- voice typing ----------------------------------------------------------------------

    @routes.post("/api/voice/install")
    async def voice_install(_r):
        if fake.voice.get("state") == "installing":
            return web.json_response({"ok": True}, status=202)

        async def run() -> None:
            for i in range(1, 11):
                await asyncio.sleep(0.2)
                fake.voice = {"state": "installing", "progress": i / 10,
                              "message": f"Downloading the voice model… {i * 123} / 1227 MB"}
                fake.emit()
            fake.voice = {"state": "ready"}
            fake.emit()

        fake.voice = {"state": "installing", "progress": 0.0, "message": "Looking for the newest whisper.cpp…"}
        fake.voice_task = asyncio.ensure_future(run())
        fake.emit()
        return web.json_response({"ok": True}, status=202)

    @routes.post("/api/voice/install/cancel")
    async def voice_install_cancel(_r):
        if fake.voice_task is not None:
            fake.voice_task.cancel()
        if fake.voice.get("state") == "installing":
            fake.voice = {"state": "missing", "downloadMB": 1227}
            fake.emit()
        return web.json_response({"ok": True})

    @routes.delete("/api/voice")
    async def voice_remove(request):
        refused = pc_only(request, "Voice typing can only be removed on the PC itself.")
        if refused:
            return refused
        fake.voice = {"state": "missing", "downloadMB": 1227}
        fake.dictations.clear()
        fake.emit()
        return web.json_response({"ok": True})

    def dictation_owner(request: web.Request) -> str:
        dev = device_for(request)
        return dev["id"] if dev else "pc"

    @routes.post("/api/dictation")
    async def dictation_open(request):
        if fake.settings.get("voice") is False:
            return err("Voice typing is switched off. Switch it on in Settings → Voice.", 409)
        if fake.voice.get("state") != "ready":
            return err("Voice typing needs a one-time download first.", 409)
        did = secrets.token_hex(12)
        fake.dictations[did] = {"owner": dictation_owner(request), "seq": 0, "seconds": 0.0, "loud": 0.0}
        fake.emit()
        return web.json_response({"id": did, "text": "", "partial": "", "seconds": 0.0, "language": ""}, status=201)

    @routes.post("/api/dictation/{id}/audio")
    async def dictation_audio(request):
        d = fake.dictations.get(request.match_info["id"])
        if d is None or d["owner"] != dictation_owner(request):
            return err("That dictation has ended. Press the microphone to start again.", 404)
        data = await request.json()
        seq, final = data.get("seq"), data.get("final") is True
        try:
            pcm = base64.b64decode(data.get("audio") or "", validate=True)
        except (binascii.Error, ValueError):
            return err("“audio” must be base64 text of 16 kHz mono 16-bit audio.", 400)
        if seq == d["seq"] + 1:
            d["seq"] = seq
            d["seconds"] += len(pcm) / 32000
            d["loud"] += loud_seconds(pcm)
        await asyncio.sleep(0.15)  # the PC needs a moment to write it down
        words = FAKE_DICTATION.split()
        said = min(len(words), int(d["loud"] * 3 + (0.999 if d["loud"] > 0 else 0)))
        fixed = max(0, said - 4)
        out = {"id": request.match_info["id"], "text": " ".join(words[:fixed]),
               "partial": " ".join(words[fixed:said]), "seconds": round(d["seconds"], 2), "language": "en"}
        if final:
            out.update(text=" ".join(words[:said]), partial="")
            fake.dictations.pop(request.match_info["id"], None)
            fake.emit()
        return web.json_response(out)

    @routes.delete("/api/dictation/{id}")
    async def dictation_cancel(request):
        d = fake.dictations.get(request.match_info["id"])
        if d is not None and d["owner"] == dictation_owner(request):
            fake.dictations.pop(request.match_info["id"], None)
            fake.emit()
        return web.json_response({"ok": True})

    # ---- Architect's voice (voice conversations, Read aloud) ------------------------------------

    @routes.post("/api/speech")
    async def speech_say(request):
        from architect.gateway.server import MSG_SPEAK
        from architect.speech import MSG_NO_LANGUAGE, MSG_NOT_READY, MSG_OFF, SPOKEN_LANGUAGES

        data = await body(request)
        text = data.get("text")
        opts = {k: data.get(k, "") for k in ("voice", "language", "speed")}
        if (not isinstance(text, str) or not text.strip() or len(text) > 4000
                or not all(isinstance(v, str) and len(v) <= 40 for v in opts.values())):
            return err(MSG_SPEAK)
        if fake.settings.get("talk") is False:
            return err(MSG_OFF, 409)
        if fake.speech.get("state") != "ready":
            return err(MSG_NOT_READY, 409)
        lang = opts["language"].lower()[:2]
        if lang and lang not in SPOKEN_LANGUAGES:
            return err(MSG_NO_LANGUAGE, 422)
        fake.spoken.append({"text": text, **opts})
        del fake.spoken[:-200]
        await asyncio.sleep(fake.delays.get("speech") or 0.05)  # the PC needs a moment to say it
        seconds = 0.12 * max(1, len(text.split()))
        return web.Response(body=tone_wav(seconds), content_type="audio/wav", headers={"Cache-Control": "no-store"})

    @routes.post("/api/speech/warm")
    async def speech_warm(_r):
        return web.json_response({"ok": True})

    @routes.post("/api/speech/install")
    async def speech_install(_r):
        if fake.speech.get("state") == "installing":
            return web.json_response({"ok": True}, status=202)

        async def run() -> None:
            for i in range(1, 9):
                await asyncio.sleep(0.2)
                fake.speech = {"state": "installing", "progress": i / 8,
                               "message": f"Downloading Architect's voice… {i * 42} / 334 MB"}
                fake.emit()
            fake.speech = {"state": "ready"}
            fake.emit()

        fake.speech = {"state": "installing", "progress": 0.0, "message": "Getting Architect's voice ready…"}
        fake.speech_task = asyncio.ensure_future(run())
        fake.emit()
        return web.json_response({"ok": True}, status=202)

    @routes.post("/api/speech/install/cancel")
    async def speech_install_cancel(_r):
        if fake.speech_task is not None:
            fake.speech_task.cancel()
        if fake.speech.get("state") == "installing":
            fake.speech = {"state": "missing", "downloadMB": 334}
            fake.emit()
        return web.json_response({"ok": True})

    @routes.delete("/api/speech")
    async def speech_remove(request):
        from architect.gateway.server import MSG_PC_ONLY_SPEECH

        refused = pc_only(request, MSG_PC_ONLY_SPEECH)
        if refused:
            return refused
        fake.speech = {"state": "missing", "downloadMB": 334}
        fake.emit()
        return web.json_response({"ok": True})

    @routes.get("/__preview/reactions")
    async def reactions_list(_r):
        """The thumbs up and down given, oldest first (the smoke test reads it)."""
        return web.json_response(fake.reactions)

    @routes.get("/__preview/spoken")
    async def spoken_list(_r):
        """What /api/speech was asked to say, oldest first (the smoke test reads it)."""
        return web.json_response(fake.spoken)

    # ---- web search ------------------------------------------------------------------------

    @routes.get("/api/web/status")
    async def web_status(_r):
        return web.json_response({"enabled": fake.settings["webSearch"] is True,
                                  **web_providers(fake.web_state, fake.settings["searxngUrl"])})

    @routes.post("/api/web/test")
    async def web_test(request):
        refused = pc_only(request, MSG_PC_ONLY_WEB_TEST)
        if refused:
            return refused
        await asyncio.sleep(0.6)
        return web.json_response({"enabled": fake.settings["webSearch"] is True,
                                  **web_providers(fake.web_state, fake.settings["searxngUrl"]),
                                  "offline": fake.web_state == "offline"})

    @routes.post("/api/diagnose")
    async def diagnose(request):
        """"Save a test report": the real one runs for minutes; here a moment."""
        refused = pc_only(request, "Only the PC itself can do that.")
        if refused:
            return refused
        if fake.diagnosing:
            return err("A test report is already being made. Wait for it to finish.", 409)
        fake.diagnosing = True
        try:
            await asyncio.sleep(fake.delays.get("diagnose") or 1.2)
        finally:
            fake.diagnosing = False
        name = f"Architect test report {dt.date.today().isoformat()}.txt"
        return web.json_response({"path": f"C:\\Users\\Alex\\Desktop\\{name}",
                                  "message": f"Saved to your Desktop: {name}"})

    @routes.post("/__preview/web")
    async def web_preview(request):
        state = request.query.get("state", "ok")
        if state not in WEB_STATES:
            return err(f"state must be one of {', '.join(WEB_STATES)}.")
        fake.web_state = state
        return web.json_response({})

    # ---- settings, engine, remote ----------------------------------------------------------

    @routes.get("/api/settings")
    async def settings_get(_r):
        return web.json_response(fake.settings_out())

    @routes.put("/api/settings")
    async def settings_put(request):
        data = await body(request)
        # The whole Settings object comes back with the revision the page loaded: only the fields
        # that differ from the settings at that revision are applied (an unknown revision: 409).
        rev = data.get("revision")
        loaded = fake.settings
        if rev is not None and rev != fake.settings_revision():
            known = isinstance(rev, int) and not isinstance(rev, bool)
            loaded = fake.settings_snaps.get(rev) if known else None
            if loaded is None:
                return err(MSG_SETTINGS_STALE, 409)
        changed = {k: v for k, v in data.items() if k in fake.settings and (k not in loaded or v != loaded[k])}
        if not from_pc(request):
            for key, label in PC_ONLY_SETTINGS.items():
                if key in changed and changed[key] != fake.settings.get(key):
                    return err(f"{label} can only be changed on the PC itself.", 403)
            if "modelFolders" in changed:
                folders = changed["modelFolders"]
                if not isinstance(folders, list) or not all(isinstance(f, str) for f in folders):
                    return err("Model folders must be a list of folder paths.")
                added = {f.strip() for f in folders if f.strip()} - {f.strip() for f in fake.settings["modelFolders"]}
                if added:
                    # A stale page listing a folder the PC removed meanwhile didn't add it: reload.
                    stale = loaded is not fake.settings and added <= {f.strip() for f in loaded["modelFolders"]}
                    return err(MSG_SETTINGS_STALE, 409) if stale else err(MSG_PC_ONLY_FOLDERS, 403)
        if changed.get("screenControl") is True and not fake.settings.get("screenControl") and not fake.screen["checked"]:
            return err(MSG_CHECK_PC_FIRST, 409)  # (on the PC, Architect then asks with a native question: Yes here)
        if changed.get("screenControl") is False and fake.settings.get("screenControl") is True:
            fake.stop_screen("setting")
            fake.screen_armed.clear()
        fake.settings.update(changed)
        if ("screenControl" in changed or "lendMachine" in changed
                or any(k.startswith(("voice", "speak", "talk")) for k in changed)):
            if changed.get("lendMachine") is False:
                fake.machine_pairing = {"open": False}
            fake.emit()
        if "modelFolders" in changed:  # as in Architect: new folders are read at once
            fake.rescan_soon()
        return web.json_response(fake.settings_out())

    @routes.get("/api/engine")
    async def engine(_r):
        st = dict(fake.engine)
        ready = st.get("state") == "ready"
        return web.json_response({
            "status": st, "latest": "b13020", "backends": ["cuda", "vulkan", "cpu"],
            "installed": [f"{st.get('version')}-{st.get('backend')}"] if ready else [],
            "devices": ["CUDA0: NVIDIA GeForce RTX 4070 (12281 MiB, 11034 MiB free)"] if ready else [],
            "vcRuntimeOk": fake.vc_runtime_ok,
            "classicUrl": CLASSIC_URL if ready and not fake.server_error else ""})

    @routes.post("/api/engine/install")
    async def engine_install(request):
        if (refused := pc_only(request, MSG_PC_ONLY_ENGINE)) is not None:
            return refused
        if fake.engine.get("state") == "installing":
            return err("llama.cpp is already being installed.", 409)
        backend = str((await body(request)).get("backend", "auto"))
        asyncio.ensure_future(fake.install_engine(backend))
        return web.json_response({}, status=202)

    @routes.get("/api/app-update")
    async def app_update(_r):
        u = fake.app_update
        out = {**u, "mode": fake.settings.get("appUpdates", "auto"),
               "releasesUrl": "https://github.com/ExNihilo34/Architect/releases"}
        if u.get("latest"):
            out.update(notes=PREVIEW_NOTES.replace("2.2.0", u["latest"]), size=62_000_000,
                       url=f"https://github.com/ExNihilo34/Architect/releases/tag/v{u['latest']}")
        return web.json_response(out)

    @routes.post("/api/app-update/check")
    async def app_update_check(r):
        fake.app_update["checkedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        fake.emit()
        return await app_update(r)

    @routes.post("/api/app-update/install")
    async def app_update_install(request):
        if (refused := pc_only(request, MSG_PC_ONLY_APP_UPDATE)) is not None:
            return refused
        if not fake.app_update.get("latest"):
            return err("There's no update to install.", 409)
        asyncio.ensure_future(fake.install_app_update())
        return web.json_response({"ok": True}, status=202)

    @routes.post("/api/app-update/rollback")
    async def app_update_rollback(request):
        if (refused := pc_only(request, MSG_PC_ONLY_APP_UPDATE)) is not None:
            return refused
        frm = fake.app_update.get("updatedFrom")
        if not frm:
            return err("Architect doesn't know which version to go back to.", 409)
        asyncio.ensure_future(fake.install_app_update(rollback=True))
        return web.json_response({"ok": True, "version": frm}, status=202)

    @routes.post("/api/app-update/skip")
    async def app_update_skip(request):
        if (refused := pc_only(request, MSG_PC_ONLY_APP_UPDATE)) is not None:
            return refused
        fake.app_update["skipped"] = True
        fake.emit()
        return await app_update(request)

    @routes.post("/api/server/restart")
    async def server_restart(_r):
        if fake.engine.get("state") != "ready":
            return err("Install llama.cpp first (Settings → llama.cpp).")
        asyncio.ensure_future(fake.restart_server())
        return web.json_response({}, status=202)

    @routes.get("/api/remote")
    async def remote_get(_r):
        return web.json_response(fake.remote)

    @routes.post("/api/remote")
    async def remote_set(request):
        data = await body(request)
        mode = str(data.get("mode", "off"))
        if mode not in ("off", "tailscale", "lan"):
            return err("Choose Off, Tailscale or Home Wi-Fi only.")
        if "resolve" in data or "target" in data:  # settle a conflict: the PC only, as in the real gateway
            if (refused := pc_only(request, MSG_PC_ONLY_REMOTE)) is not None:
                return refused
            how, target = data.get("resolve"), data.get("target")
            ok = mode == "tailscale" and how in ("replace", "keep-both")
            if ok and how == "replace":
                ok = isinstance(target, str) and 0 < len(target) <= 300 and target == target.strip()
            elif ok:
                ok = "target" not in data
            if not ok:
                return err(MSG_REMOTE_RESOLVE)
            return await fake.resolve_remote(how, target or "")
        if mode != fake.settings.get("remoteMode") and (refused := pc_only(request, MSG_PC_ONLY_REMOTE)) is not None:
            return refused
        fake.settings["remoteMode"] = mode
        if mode == "tailscale" and fake.remote_conflict:
            fake.remote = {"mode": "tailscale", "state": "starting", "message": "Turning on Tailscale access…"}
            fake.emit()
            await asyncio.sleep(0.4)
            fake.remote = remote_conflict_status(fake.remote_conflict)
        elif mode == "tailscale":
            fake.remote = {"mode": "tailscale", "state": "starting", "message": "Turning on Tailscale access…"}
            fake.emit()
            await asyncio.sleep(0.8)
            fake.remote_tries += 1
            if fake.remote_tries == 1:
                fake.remote = {"mode": "tailscale", "state": "needs-https",
                               "message": "Turn on HTTPS for your Tailscale network, then come back here.",
                               "actionUrl": "https://login.tailscale.com/admin/dns"}
            else:
                fake.remote = {"mode": "tailscale", "state": "on", "url": fake.tailscale_url(), "message": MSG_TS_ON}
        elif mode == "lan":
            fake.remote = {"mode": "lan", "state": "on", "url": "http://192.168.1.20:8686",
                           "message": "Devices on your home Wi-Fi can reach Architect. It won't work away from home."}
        else:
            fake.remote = {"mode": "off", "state": "off", "message": "Only this PC can use Architect."}
        fake.emit()
        return web.json_response(fake.remote)

    # ---- machines (architect.cluster) ------------------------------------------------------

    @routes.post("/__preview/machines")
    async def preview_machines(request):
        kind = request.query.get("kind", "paired")
        if kind not in ("none", "paired", "lending"):
            return err("kind: none, paired or lending")
        fake.machines_scenario(kind)
        fake.emit()
        return web.json_response(fake.machines_view(from_pc=True))

    @routes.get("/api/machines")
    async def machines_get(request):
        return web.json_response(fake.machines_view(from_pc=from_pc(request)))

    @routes.post("/api/machines/search")
    async def machines_search(request):
        if (refused := pc_only(request, MSG_PC_ONLY_MACHINES)) is not None:
            return refused
        await asyncio.sleep(1.0)
        paired = {m["address"] for m in fake.machine_list}
        fake.machine_found = [f for f in (
            {"id": "d" * 32, "name": "Mac mini", "os": "macos", "address": "192.168.1.31", "pairing": True},
            {"id": "e" * 32, "name": "MacBook Air", "os": "macos", "address": "192.168.1.32", "pairing": False},
        ) if f["address"] not in paired]
        return web.json_response(fake.machines_view(from_pc=True))

    @routes.post("/api/machines")
    async def machines_add(request):
        if (refused := pc_only(request, MSG_PC_ONLY_MACHINES)) is not None:
            return refused
        data = await body(request)
        address = str(data.get("address") or "").strip()
        digits = "".join(ch for ch in str(data.get("code") or "") if ch.isdigit())
        if not address:
            return err("Type the other machine's address, or pick it from the list.")
        if len(digits) != 6:
            return err("Type the six-digit code shown on the other machine.")
        await asyncio.sleep(0.8)
        found = next((f for f in fake.machine_found if f["address"] == address), None)
        name = found["name"] if found else address.split(".")[0]
        if found is None and not address.startswith("192.168."):
            return err(f"Architect couldn't reach {address}. Check that the other machine is on, runs Architect "
                       "and is on the same network.", 502)
        if digits == "000000":
            return err(f"That code isn't right. Check the code shown on {name} and try again.", 403)
        gb, label = (16, "Apple M4") if "Air" in name else (48, "Apple M5 Pro")
        fake.machine_list.append(fake.fake_machine(name, address, gb=gb, label=label))
        fake.machine_found = [f for f in fake.machine_found if f["address"] != address]
        fake.emit()
        return web.json_response(fake.machines_view(from_pc=True), status=201)

    def machine_named(mid: str) -> dict[str, Any] | None:
        return next((m for m in fake.machine_list if m["id"] == mid), None)

    @routes.patch("/api/machines/{mid}")
    async def machines_update(request):
        if (refused := pc_only(request, MSG_PC_ONLY_MACHINES)) is not None:
            return refused
        m = machine_named(request.match_info["mid"])
        if m is None:
            return err("That machine isn't paired any more.", 404)
        enabled = (await body(request)).get("enabled")
        if not isinstance(enabled, bool):
            return err("“enabled” must be true or false.")
        m["enabled"] = enabled
        if not enabled:
            m["state"], m["stateText"] = "paused", "Not used: switched off here."
        elif m["online"]:
            m["state"], m["stateText"] = "ready", "Ready"
        else:
            m["state"], m["stateText"] = "offline", f"{m['name']} doesn't answer."
        fake.emit()
        return web.json_response(fake.machines_view(from_pc=True))

    @routes.delete("/api/machines/pairing")
    async def machines_pairing_end(request):
        if (refused := pc_only(request, MSG_PC_ONLY_MACHINES)) is not None:
            return refused
        fake.machine_pairing = {"open": False}
        fake.emit()
        return web.json_response(fake.machines_view(from_pc=True))

    @routes.post("/api/machines/pairing")
    async def machines_pairing(request):
        if (refused := pc_only(request, MSG_PC_ONLY_MACHINES)) is not None:
            return refused
        if fake.settings.get("lendMachine") is not True:
            return err("Switch on “Let my other machines use this one” first.", 409)
        code = f"{random.randrange(10 ** 6):06d}"
        fake.machine_pairing = {"open": True, "code": f"{code[:3]} {code[3:]}", "secondsLeft": 600}
        fake.machine_pairing_until = time.time() + 600
        fake.emit()
        return web.json_response(fake.machines_view(from_pc=True))

    @routes.delete("/api/machines/cache")
    async def machines_cache(request):
        if (refused := pc_only(request, MSG_PC_ONLY_MACHINES)) is not None:
            return refused
        if fake.machine_used_by:
            return err("A machine is using this one right now. Try again when it is done.", 409)
        fake.machine_cache = 0
        return web.json_response(fake.machines_view(from_pc=True))

    @routes.delete("/api/machines/users/{uid}")
    async def machines_forget(request):
        if (refused := pc_only(request, MSG_PC_ONLY_MACHINES)) is not None:
            return refused
        uid = request.match_info["uid"]
        gone = [u for u in fake.machine_users if u["id"] == uid]
        if not gone:
            return err("That machine can't use this one any more.", 404)
        fake.machine_users = [u for u in fake.machine_users if u["id"] != uid]
        fake.machine_used_by = [n for n in fake.machine_used_by if n != gone[0]["name"]]
        fake.emit()
        return web.json_response(fake.machines_view(from_pc=True))

    @routes.delete("/api/machines/{mid}")
    async def machines_remove(request):
        if (refused := pc_only(request, MSG_PC_ONLY_MACHINES)) is not None:
            return refused
        m = machine_named(request.match_info["mid"])
        if m is None:
            return err("That machine isn't paired any more.", 404)
        fake.machine_list.remove(m)
        fake.emit()
        return web.json_response(fake.machines_view(from_pc=True))

    @routes.route("*", "/v1/{tail:.*}")
    async def v1(_r):
        return err("The OpenAI-compatible API isn't available in the UI preview.", 503)

    # ---- static ----------------------------------------------------------------------------

    def static_file(path: Path) -> web.StreamResponse:
        resp = web.FileResponse(path)
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    @routes.get("/{tail:.*}")
    async def static(request):
        rel = request.match_info["tail"]
        if rel.startswith("api/"):
            return err("Not found.", 404)
        target = (WEB_DIR / rel).resolve() if rel else WEB_DIR / "index.html"
        if WEB_DIR.resolve() not in target.parents and target != WEB_DIR / "index.html":
            return err("Not found.", 404)
        if target.is_file():
            return static_file(target)
        if rel.startswith(("assets/", "icons/")):
            return err("Not found.", 404)
        return static_file(WEB_DIR / "index.html")

    app = web.Application(middlewares=[middleware], client_max_size=64 * 1024**2)
    app.on_response_prepare.append(security_headers)
    add_screen_routes(routes, fake, from_pc=from_pc, pc_only=pc_only, body=body)
    app.add_routes(routes)
    return app


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", type=int, default=8686)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--first-run", action="store_true", help="start like a fresh install")
    ap.add_argument("--unauth", action="store_true",
                    help="“Require pairing on this PC” is on: this PC pairs too (code ABCD-EFGH works)")
    ap.add_argument("--remote", action="store_true",
                    help="the browser is a paired device, not the PC (or open the page once with ?as=device)")
    ap.add_argument("--remote-conflict", choices=REMOTE_CONFLICTS, default="",
                    help="Tailscale mode with something else already shared on the PC's Tailscale address")
    ap.add_argument("--voice", choices=("missing", "ready"), default="missing",
                    help="voice typing and Architect's voice start without their downloads (default) or ready to use")
    ap.add_argument("--export-fixtures", metavar="DIR", default="",
                    help="write the JSON of the tool scenarios (and damaged variants) for the iPhone tests, then exit")
    args = ap.parse_args()
    if args.export_fixtures:
        for path in export_fixtures(Path(args.export_fixtures)):
            print(path)
        return
    fake = Fake(first_run=args.first_run, unauth=args.unauth, remote=args.remote)
    if args.voice == "ready":
        fake.voice = {"state": "ready"}
        fake.speech = {"state": "ready"}
    if args.remote_conflict:
        fake.set_remote_conflict(args.remote_conflict)
    hint = "  (pairing code ABCD-EFGH)" if args.unauth or args.remote else ""
    print(f"Architect UI preview on http://{args.host}:{args.port}/{hint}", flush=True)
    web.run_app(create_app(fake), host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
