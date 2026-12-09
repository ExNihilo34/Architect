# Architect v2.2.0

Architect is your own private AI on your Windows PC, powered by llama.cpp. Version 2.2 lets you
talk with it: type with your voice, have a spoken conversation, and hear any reply read aloud in
a warm, natural voice. Messages get the everyday actions of the Claude app (copy, edit, retry,
thumbs up or down, delete), and the page now stays still while a reply is written, so you can
read from the start. Everything still runs on your own PC, with no account and nothing to pay
for. Nothing has to be set up again.

**Download**
* `Architect-Setup-v2.2.0.exe`: the installer (recommended). Architect isn't signed with a paid
  certificate, so you may see two warnings. If your browser says the file "isn't commonly
  downloaded", open its list of downloads, click **…** next to the file and choose **Keep**
  (Microsoft Edge: then **Show more → Keep anyway**). If Windows shows "Windows protected your
  PC" when you open it, click **More info → Run anyway**.
* `Architect-v2.2.0-portable.zip`: no installer; unzip anywhere and run `Architect.exe`. The portable
  copy tells you about new versions but doesn't install them: download the new zip when it says
  so.
* `SHA256SUMS.txt`: checksums, to confirm the downloads arrived intact.

Already have Architect 2.1.1? It installs this update by itself (**Settings → About → Updates**
shows it). From an older version, run the new installer over it: there is no need to uninstall
or quit Architect first, and your chats, projects, models, settings and paired devices are kept.
If you built the native iPhone app, build it again from this release with Xcode (see "On the
iPhone" below).

**What's new in 2.2**

Talk instead of typing
* **Press the microphone** in the message box, on the PC, in your phone's browser or in the
  iPhone app, and your words appear as you speak, however long you talk. **✓** keeps the text so
  you can change it, the arrow sends it, **✕** throws it away.
* Your PC writes it down with [whisper.cpp](https://github.com/ggml-org/whisper.cpp). The first
  time, Architect asks to download it: about 1.2 GB with an NVIDIA graphics card (the best model, run
  on the card), 100 to 300 MB without one. It is loaded when you start talking and unloaded after
  10 minutes without use, so it doesn't keep graphics memory from your chat model.

Talk with Architect
* **Voice conversations**, like the Claude app's voice mode. Press the sound-wave button (it
  takes Send's place while the message box is empty), talk, and pause when you're done. Architect
  answers out loud, sentence by sentence while it is still writing, and keeps its spoken answers
  short and natural. Talk over it, or tap the circle, to interrupt; **✕** ends the conversation.
  Everything said stays in the chat as text.
* **Settings → Voice**: **Taking turns** is **Hands-free** (a pause ends your turn) or **Hold to
  talk**; **Interrupt by talking** can be switched off if Architect hears itself through your
  speakers.
* **Read aloud** under any reply says it in Architect's voice. Code is shown, not read.

Architect's voice
* A warm, calm voice by default, at an unhurried pace, with nine more to choose from in
  **Settings → Voice**, and four speeds. English and Chinese use
  [Kokoro](https://huggingface.co/hexgrad/Kokoro-82M), one of the most natural voices that runs
  on an ordinary processor. 22 other languages have a voice of their own (65 to 110 MB each),
  fetched the first time Architect speaks that language; until it arrives, Architect answers in writing.
* Made on your PC by [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx): a one-time download of
  about 330 MB that runs on the processor, so it never takes graphics memory from your model.
  Nothing you say and nothing Architect says leaves your PC.

Message actions
* **Copy** any message, yours or Architect's.
* **Edit** one of your messages and send it again, or **Retry** any reply, not only the last.
  The earlier version and everything after it are kept: **‹ 1/2 ›** goes between them.
* **👍 or 👎.** A thumbs down asks what went wrong (not true, didn't do what you asked, too long,
  too short, should have searched the web, hard to follow, or something else) and takes a note if
  you like. The next reply in that chat takes it into account, a Retry of that reply is told what
  was wrong, and Architect's memory learns what you prefer.
* **Delete** a message: yours goes together with Architect's reply to it.
* In a project's own chat and its threads, which are the record of what Architect did, messages
  can't be edited or deleted; copy, Read aloud and the thumbs work there too.

Read while it writes
* When you send a message it moves to the top of the screen and the reply grows below it. The
  page no longer follows the end of the reply, so you can start reading at once. The round arrow
  at the bottom jumps to the end when you want it.

On the iPhone
* Home Screen app: everything above.
* Native app (build it again from this release with Xcode): voice typing, voice conversations,
  Read aloud, all the message actions (press and hold one of your messages for **Copy**, **Edit**
  and **Delete**) and the steady page. A conversation uses the iPhone's own echo cancellation,
  which keeps Architect from hearing itself through the speaker; it works with headphones and AirPods
  too, keeps the screen on while it lasts, and ends when you leave the app or a call comes in.
* The native app from 2.1 keeps working, without the new parts.

For apps that use Architect's API
* Nothing changed for existing apps; 2.2 only added parts: voice typing
  (`/api/dictation`), Architect's voice (`/api/speech`), `"spoken": true` on a message, and message
  actions (edit, versions, reactions, delete, and `messageId` on regenerate). They are described in
  the [API guide](https://github.com/ExNihilo34/Architect/blob/main/docs/API.md).

**What's in it**
* Starts with Windows and opens the chat window straight away; type while the model loads.
* Updates itself, and installs and updates llama.cpp for you, picking the right build for your
  graphics card.
* Finds models already on your PC and suggests downloads that fit your hardware.
* One-click model switching from the message box or the tray.
* A clean chat app with chat history, search, starred chats, pictures (for models that can see),
  code blocks, the model's "thinking", a Thinking level per chat, and the message actions above.
* Voice typing, voice conversations and Read aloud, all on your PC.
* Web search, Projects with files and instructions, and screen control that asks before every
  action (PC only, off until you switch it on).
* Artifacts, a project chat that starts threads, and a memory Architect keeps up to date itself.
* iPhone: add Architect to the Home Screen, or build the native app in `ios/` with Xcode.
* Access from anywhere through Tailscale. Every new device is paired with a short-lived code
  shown on the PC.
* Use Architect from other apps (editors, scripts) with an API key from Settings → Connect iPhone →
  Create an API key. It works with Architect's OpenAI-compatible API only.

New to Architect? Start with the [setup guide](https://github.com/ExNihilo34/Architect/blob/main/docs/SETUP.md).
