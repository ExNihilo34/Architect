# Setting up Architect, step by step

This guide assumes no technical background. Each part takes a few minutes.

* [1. Install Architect on your PC](#1-install-architect-on-your-pc)
* [2. Use Architect on your iPhone, at home or anywhere](#2-use-architect-on-your-iphone-at-home-or-anywhere)
* [3. Optional: the native iPhone app](#3-optional-the-native-iphone-app)
* [4. Optional: use Architect from other apps](#4-optional-use-architect-from-other-apps)
* [5. Good to know](#5-good-to-know)
* [6. Updating Architect](#6-updating-architect)
* [7. Removing Architect](#7-removing-architect)

## 1. Install Architect on your PC

1. Go to the [latest release](https://github.com/ExNihilo34/Architect/releases/latest) and download
   the file whose name starts with **Architect-Setup** and ends in `.exe`.
   * Architect is new and its installer is not signed with a paid certificate, so your browser may
     hold the download back and say the file *"isn't commonly downloaded"*. The file is then
     listed with a warning and can't be opened yet. Open the browser's list of downloads
     (`Ctrl+J`), move the mouse over the file, click **…** and choose **Keep**. Microsoft Edge
     asks once more: click **Show more**, then **Keep anyway**.
2. Open the file. For the same reason Windows shows *"Windows protected your PC"*. Click
   **More info**, then **Run anyway**. Architect installs just for you; it does not need
   administrator rights.
3. Architect opens a welcome screen:
   * **Your PC**: Architect shows the graphics card and memory it found.
   * **Install the AI engine**: click **Install llama.cpp**. Architect downloads the right version for your
     graphics card (about 1–2 minutes). If it says the *Microsoft Visual C++ Redistributable* is
     missing, click **Download it from Microsoft**, install it, and click **Try again**. If
     something else goes wrong, **Show details** opens the log.
   * **Choose a model**: there are two ways, and both are always on this screen.
     * **Use a model I already have.** Architect looks for model files (they end in `.gguf`) in your
       own folders, in other AI apps such as LM Studio, Jan and GPT4All, and on your drives. This
       takes a few seconds and changes nothing. For each folder it finds, click **Use this
       folder**. If your models are somewhere Architect didn't look (a network drive, a USB drive, a
       deeply nested folder), click **Choose a folder…** and open the folder they are in; you can
       also paste its path. Architect only reads your model files. It never moves, changes or deletes
       them. Models from Ollama can't be used this way, because Ollama keeps them in its own
       format: download the model again below.
     * **Download a new one.** Architect suggests good models, each marked with how well it will run
       on your PC. Pick one marked **Fits your GPU** if you can.

     You can do this later too: **Settings → Models** has the same **Browse…** button under
     *Model folders*, and a **Download** tab. Choosing a folder is done on the PC itself; a phone or
     another computer can download models but can't look through the PC's folders.
4. That's it. From now on Architect starts when you sign in to Windows and opens the chat window.
   You'll find its icon in the tray at the bottom-right of the screen (click **^** if it's hidden).

> **What "loading" means.** A model has to be copied into your graphics card's memory before it
> can answer. Architect does this in the background while you start typing; the message box shows the
> progress. Switching models repeats this, which takes a few seconds to a minute depending on size.

## 2. Use Architect on your iPhone, at home or anywhere

Your iPhone reaches the PC through **Tailscale**, a free app that links your own devices with a
private, encrypted connection. Nothing is opened to the public internet.

### 2a. Install Tailscale (once)

1. **On the PC**: download Tailscale from [tailscale.com/download/windows](https://tailscale.com/download/windows),
   install it, and sign in (a Google, Microsoft or Apple account works).
2. **On the iPhone**: install **Tailscale** from the App Store, open it, sign in with the **same
   account**, and allow it to add a VPN configuration when asked.
3. Both devices now appear in the Tailscale app. Leave Tailscale switched on.

### 2b. Turn on remote access in Architect (once)

1. In Architect on the PC, open **Settings → Remote access** and choose **Tailscale (recommended)**.
2. The first time, Tailscale needs your permission to give your PC a secure web address. Architect
   shows an **Open Tailscale settings** button: click it, sign in if asked, and confirm. (Tailscale
   publishes the PC's name, such as `my-pc`, in a public list of web certificates; this is
   normal and reveals nothing else.)
3. Architect now shows your PC's private address, something like
   `https://my-pc.tail1234.ts.net`. Only your own Tailscale devices can open it.

**"The Tailscale address is already in use"?** Another program on this PC already uses the PC's
Tailscale address. Architect never takes it over by itself. It tells you what is there and whether
that program is still running, and gives you two buttons:

* **Replace**: Architect uses the address, and the other program is no longer shared through
  Tailscale. Right when it is a leftover from something you no longer use.
* **Keep both**: the other program stays as it is and Architect gets an address of its own, the same
  one with `:8443` at the end, such as `https://my-pc.tail1234.ts.net:8443`. The QR code under
  **Connect iPhone** uses it by itself.

Both are done on the PC; on a phone the page only explains what is going on.

### 2c. Connect the iPhone (once per device)

1. In Architect on the PC, open **Settings → Connect iPhone**. A QR code and a code like
   `ABCD-EFGH` appear (valid for 10 minutes).
2. On the iPhone, open the **Camera** and point it at the QR code. Tap the link that appears.
   Safari opens Architect and connects automatically.
3. Tap the **Share** button (the square with an arrow), then **Add to Home Screen**, then **Add**.
4. Open Architect from the Home Screen. It connects itself with the same code, so do this within the
   10 minutes. If the code has expired, make a new one on the PC and type it in.
5. Back on the PC, the iPhone is now listed under **Paired devices** on the same page (the
   Home Screen app counts as a device of its own). A code works up to three times within its
   10 minutes, so have a look at that list and remove anything you don't recognise.

You can now chat from anywhere with an internet connection, as long as the PC is on and awake
(not asleep), Architect is running and Tailscale is on on both devices. Replies keep being written
on the PC even if you lock the phone; open the chat again to see the rest.

**No Tailscale?** At home you can choose **Home Wi-Fi only** in *Settings → Remote access*
instead. It works only on the same Wi-Fi network as the PC and uses a plain (unencrypted)
connection, so Tailscale is the better choice.

### 2d. Keeping the PC awake

Your iPhone can only reach a PC that is awake. To the phone, a PC that has gone to sleep looks
switched off: Architect on the iPhone says it can't reach your PC, and nothing on the phone can
wake it up.

* While remote access is on and the PC is plugged in, Architect asks Windows not to put the PC to
  sleep by itself. The screen may still turn off; that is fine. The switch for this is
  **Settings → Remote access → Keep this PC awake**; it is on unless you turn it off.
* Architect does not stop a sleep you ask for: **Sleep** in the Start menu, the power button, or
  closing a laptop's lid. On battery, Architect lets Windows sleep as usual so the battery isn't
  drained.
* **A laptop you want to reach with the lid closed**: keep it plugged in, then open the Start
  menu, type *lid*, open **Change what closing the lid does** and set **When I close the lid**
  (under *Plugged in*) to **Do nothing**.
* **If the PC still falls asleep while you're away**: open Windows **Settings → System → Power**
  (called *Power & battery* or *Power & sleep* on some PCs) and set **When plugged in, put my
  device to sleep after** to **Never**.

## 3. Optional: the native iPhone app

The folder [`ios/`](../ios/README.md) contains a native iPhone app for chatting, switching
models, web search, Projects (with files from the iPhone) and the Thinking level. Downloading
models and the other settings stay in the Home Screen app or on the PC, so keep the Home Screen
app too. Screen control is never offered on a phone. Building the native app needs a Mac with Xcode (free from the Mac
App Store). The full steps are in [ios/README.md](../ios/README.md); in short:

* **Free**: sign in to Xcode with your Apple ID, plug in the iPhone, turn on *Developer Mode* on
  the iPhone, and press **Run**. Apps installed this way stop opening after **7 days**; plug in
  and press Run again to refresh them.
* **Paid** ($99 per year, Apple Developer Program): installed from Xcode the app keeps working
  for a year; installed through TestFlight each build lasts 90 days. This costs money and is
  not needed for everyday use.

## 4. Optional: use Architect from other apps

Many apps can talk to an AI through the "OpenAI API": code editors, scripts, and chat apps that
let you choose your own server. They can use the models on your PC too. You give each app its own
**API key**, a password just for that app.

1. In Architect on the PC, open **Settings → Connect iPhone**. Under **Other apps**, click
   **Create an API key**.
2. Type a name you'll recognise later, such as the app's name, and click **Create key**.
3. Architect shows the new key. Click **Copy** and paste it into the other app where it asks for an
   API key. **Architect shows the key only this once.** If you lose it, remove it (see below) and
   create a new one.
4. In the other app, set the **base URL** (sometimes called "server address" or "endpoint") to
   the address Architect shows under **Base URL**:
   * **On this PC**: `http://127.0.0.1:8686/v1`
   * **From your other devices**: your PC's Tailscale address followed by `/v1`, for example
     `https://my-pc.tail1234.ts.net/v1` (remote access must be on).
5. If the app asks for a model name, any name works: Architect answers with the model you have
   selected. One exception: if the app names one of your installed models exactly (some apps
   show a list to pick from), Architect loads that model for the app and unloads yours, because
   only one model is loaded at a time. Your own next message in Architect then waits a moment
   while your model loads again.

An API key only works with this API. It can't read your chats, see your settings or connect
other devices. Your keys are listed with your other devices under **Paired devices**; remove a key
there and it stops working at once.

## 5. Good to know

* **Quitting**: right-click the tray icon → **Quit Architect**. Closing the chat window keeps Architect
  running so your phone can still reach it.
* **Gaming or video editing**: model picker → **Unload model** frees your graphics card's memory.
  Pick the model again when you're done.
* **More models**: model picker → **Get more models…**. You can also paste any model from
  Hugging Face in the form `user/repo:Q4_K_M`.
* **Starting with Windows**: on by default; switch it off in **Settings → General** or from the
  tray menu.
* **Paired devices**: listed in **Settings → Connect iPhone**, together with your API keys. Remove
  any device or key you no longer use; a device will need a new code to connect again.
* **Changes only the PC can make**: connecting new devices, creating API keys, changing remote
  access, installing llama.cpp, adding model folders, the web search switches in Settings and
  everything about screen control. Your iPhone can still chat, switch models, search the web in
  a chat, use Projects and change everyday settings.
* **Where things are kept**: chats and settings in `%LOCALAPPDATA%\Architect`, downloaded models in
  `%USERPROFILE%\.cache\huggingface`. To open one of these folders, paste its name into the
  address bar of File Explorer.
* **Help**: **Settings → Logs** shows what Architect and llama.cpp are doing. If something goes
  wrong you can copy it into an issue on GitHub. Issues are public, and the log can contain your
  Windows user name, folder names, network addresses and the names of your devices: read it
  through and remove what you'd rather not share before you post it.

### 5a. Web search, Projects and Thinking

* **Web search**: click **+** in the message box and switch on **Web search** for this chat. The
  model then decides when to search, reads a few pages and answers with numbered sources; click
  a number to open the page. **Search the web for this** under a reply makes it search right
  away. **Settings → Tools** (on the PC) has the main switch, **On in new chats** and, if you
  run one, the address of your own SearXNG. No account or key is needed; only the search words
  and the pages the model opens go out, never your chat.
* **Projects**: **Projects** in the sidebar → **New project**. Give it a name, add files (PDF,
  Word, PowerPoint, Excel, e-books, web pages and text, up to 20 MB each) and, if you like,
  instructions such as "Answer in Dutch" or "Be brief". Every chat you start in the project
  sees them. The project page shows how much of the files the loaded model can read at once:
  all of it, or the parts it looks up for each question.
* **Thinking**: the **Thinking** button next to the model name sets how long the model thinks
  before it answers: **Auto** (the model's own setting), **Off**, **Low**, **Medium** or
  **High**. Higher is slower but better for hard questions. The choice stays with the chat.
* **Typing while it answers**: press `Enter` as usual; the message waits above the message box
  and goes out as soon as the reply is done (up to 10 can wait). **Send now** stops the reply
  and sends it at once; the pencil changes a waiting message and **×** removes it. After you
  press **Stop**, or when a reply fails, waiting messages stay until you send them.

### 5a-2. Artifacts, threads and memory (new in 2.1)

* **Artifacts**: when you ask for something to keep (a web page, a document, a small program, a
  drawing), the model writes it as an artifact. A card appears in the reply and the artifact
  opens beside the chat: **Preview** shows a page or drawing live, **Code** shows its text. You
  can edit it by hand, copy it, download it as a file and step back through its versions; ask
  the model to change it and you get a new version. A preview runs closed off from Architect and
  from the internet. **Settings → Tools → Artifacts** switches this off.
* **The project chat and threads**: every project has a chat of its own. Type what you need in
  the box on the project's page: the project chat answers, or hands the work to **threads**.
  A thread is a chat that works by itself on one task: it keeps a checklist, saves what it
  finds to the project's memory, writes its results as artifacts, and reports back to the
  project chat when it is done. Because the PC runs one model at a time, threads work one after
  another. The project page lists them by what they need: **Needs you** (a thread has a
  question, or is ready to look at), **At work** and **Finished**. Answer a question with one
  of its buttons or in your own words. **Stop**, **Run again** and **Mark as done** are on
  each thread; **New thread** starts one yourself. This needs a model that can use tools, and
  larger models (27B and up) manage it much better than small ones. To start an ordinary chat
  in the project instead, pick **New chat** above the box.
* **Library**: everything the project's chats and threads made, in one list on the project page.
* **Memory**: Architect keeps notes about you and how you like things, reads them before it
  answers, and updates them by itself after a chat when the PC has nothing else to do. The
  notes belong to Architect, not to a model: switch models and they are still there. Each project
  has a memory of its own that all its chats and threads share. **Settings → Memory → View and
  edit** shows every note; you can change, add and delete them, see what was learned lately
  and from which chat, save a copy, or clear everything. **Remember across chats** switches
  the memory off; **Learn from chats** only stops Architect from adding to it by itself. The
  notes are plain text files on your PC and never leave it.
* **Background animation**: the falling green glyphs are back around the chat, never behind
  text. **Settings → General → Background animation**: **Off**, **Quiet** or **Full**.

### 5a-3. Voice typing (new in 2.2)

* **The first time**: press the **microphone** in the message box (left of the send arrow).
  Architect asks whether to download voice typing: the speech recognizer
  [whisper.cpp](https://github.com/ggml-org/whisper.cpp) and a voice model, about 1.2 GB on a PC
  with an NVIDIA graphics card (the best model, run on the card) and 100 to 300 MB without one.
  A ring around the microphone shows how far the download got; you can keep chatting meanwhile.
  **Settings → Voice** has the same download button.
* **Talking**: press the microphone and speak. The buttons of the message box make room for a
  bar with moving lines and a clock, and your words appear in the box as you go (the last few
  words may still change while Architect hears more). Talk as long as you like, with pauses; after
  30 minutes it stops by itself and keeps the text. Then:
  **✓** (or `Enter`) keeps the text in the box so you can change it before sending,
  the **arrow** sends it right away, **✕** (or `Esc`) throws it away and puts back what was there.
  Anything you had typed stays, and the spoken words go where the cursor was.
* **On the phone**: the microphone works in Safari or Chrome over your Tailscale address (a
  browser only allows the microphone on a secure `https://` address), and in the native iPhone
  app. The first time, the phone asks whether Architect may use the microphone: allow it. The phone
  sends the sound to your PC, which writes it down, so it is just as good as on the PC.
* **The first words take a moment** when voice typing hasn't been used for a while: Architect loads
  the voice model when you start talking ("Loading the voice model…") and unloads it after 10
  minutes without use, so it doesn't take graphics memory away from the chat model.
* **Settings → Voice**: **Quality** (Automatic, Fast, Balanced, Best; Automatic picks the best
  this PC can run while you talk), **Language** (Automatic finds it by itself; choosing yours
  helps with short sentences), and on the PC **Runs on** (graphics card or processor) and
  **Remove** (deletes the download). Switching off **Microphone in the message box** hides the
  button everywhere.
* **Privacy**: the sound goes from the microphone to your PC and is thrown away once it is
  written down. Nothing is sent to the internet, and other paired devices can't listen in.

### 5a-4. Voice conversations and message actions (new in 2.2)

* **Talk with Architect**: when the message box is empty, the send arrow becomes a green
  **sound-wave** button. The first time, Architect asks to download what a conversation needs: voice
  typing (above) if it isn't there yet, and Architect's voice (about 330 MB, once). Then press it
  and talk. The message box turns into a panel with a circle: **Listening** while it waits for
  you, the circle grows with your voice while you talk, and a pause of about a second ends your
  turn. Your words are written down on the PC and sent; Architect answers out loud, sentence by
  sentence, while it is still writing. Everything said stays in the chat as text.
  * **Interrupt** by starting to talk while Architect speaks, or tap the circle. If it hears itself
    through the speakers, use headphones or switch off **Interrupt by talking**.
  * The **microphone** button in the panel pauses listening; **✕** ends the conversation.
  * **Hold to talk**: in **Settings → Voice**, set **Taking turns** to **Hold to talk**, then hold
    the circle (or the space bar on the PC) for as long as you talk.
  * On the iPhone, the screen stays on during a conversation; a phone call, or leaving the app,
    ends it.
* **Read aloud**: the speaker button under a reply reads it in Architect's voice; press it again to
  stop. Code is shown, not read.
* **Architect's voice**: **Settings → Voice → Architect's voice** lists ten voices with a sample each
  (the first, Heart, is warm and calm) and the **Speed** (Slow, Unhurried, Natural, Brisk). It
  runs on the PC's processor, so it never takes graphics memory from the model. Replies in
  another language are read with a voice for that language, downloaded the first time it is
  needed (Chinese is included).
* **Your messages**: under each message of yours, **Copy**, the **pencil** (edit) and the **trash
  can** (delete); on the iPhone app press and hold the message. Editing opens your words in a
  box: change them and press **Send**. Architect answers again, and the earlier version (with its
  answer and everything after it) is kept: **‹ 1/2 ›** under the message goes between them.
* **Architect's replies**: under each reply, **Copy**, **Read aloud**, 👍, 👎, **Retry** and the
  trash can (on the iPhone app, Delete is in the press-and-hold menu). Retry works on any reply,
  not only the last; the earlier answer stays behind **‹ ›**. 👍 offers a note about what you
  liked; 👎 asks what went wrong (Not true, Too long, Should have searched the web, …) with an
  optional note. Architect takes it into account in the next reply, and its memory learns from it
  (when **Learn from chats** is on in Settings → Memory). Press the same thumb again to take it
  back.
* **Deleting** your message deletes Architect's reply to it too. Where a message has versions, only
  the version you see is deleted.
* In a project's own chat and in its threads, messages can't be edited or deleted: they are the
  record of what Architect did. Copy, Read aloud and the thumbs still work there.
* **Reading while it writes**: after you send a message, it moves to the top of the screen and
  the reply appears below it. The page stays still while the reply is written, so you can read
  from the beginning; scroll as you like, and the round arrow at the bottom goes to the end.

### 5b. Screen control (on the PC only)

The model can use the mouse and keyboard for short, simple jobs: open a program, change a setting
in a dialog, fill in a short form. It is off until you switch it on, and it asks before every
single action.

1. Load a large model that can see pictures (Architect says which ones can).
2. Open **Settings → Tools → Screen control** on the PC. Click **Check this PC** (it checks the
   screen and moves the pointer once), then **Test this model** (it asks the model nine
   questions about a picture and clicks nothing). Then switch **Screen control** on.
3. In a chat, click **+** → **Screen control** and say what you want done.
4. A bar at the top of the screen shows each action before it happens: `F8` allows it (for a
   risky one, hold `F8` for one second), `F9` skips it, `Esc` stops everything and gives you the
   mouse back. Only a key pressed on the PC's own keyboard counts; a phone, a web page or another
   program can't say yes.

It is slow (often 10 to 30 seconds per step), stops after 15 actions unless you change that, and
sometimes clicks the wrong thing. Don't use it for banking, shopping, passwords or anything you
could not easily undo. Architect never lets it touch Architect's own windows, password managers or
programs running as administrator, blacks out the windows it may not touch in the screenshots
the model sees, and hands over to you when Windows itself asks something (such as "Do you want
to allow this app to make changes?").

### 5c. A test report

If web search, Projects or screen control don't work well, open **Settings → About** on the PC
and click **Save a test report**. Architect checks what only your PC can tell (whether the loaded
model calls tools correctly, whether the search services answer, whether screen control works on
this PC and with this model) and after a few minutes saves a text file on your Desktop. It holds
no chats and no file names, so you can attach it to a question or an issue on GitHub.

## 6. Updating Architect

Architect updates itself, and it keeps llama.cpp up to date for you too.

* **What happens.** A few minutes after it starts, and every few hours after that, Architect asks
  GitHub whether a newer version is out. If one is, Architect downloads it in the background and
  checks it (its size and two checksums; a file that doesn't match is deleted, never run). Then it
  waits until it has had nothing to do for ten minutes (no reply being written, no thread at work,
  no download, no screen control), closes, installs the new version and opens again by itself. That
  takes about half a minute. An Architect window that was open loads the new version by itself.
* **Your choice.** **Settings → About → Updates → Install updates**: **Automatically** (the
  default), **Ask me** (Architect downloads the update and you click **Install update** when it suits
  you) or **Off** (no looking; **Check now** still works). The same place shows what's new in the
  next version.
* **Going back.** After an update, **Settings → About → Go back to …** reinstalls the version you
  had. Architect then doesn't install the newer one again by itself until you click **Install update**.
* **If an update fails** half way, Windows Setup puts the old files back and Architect opens again as
  it was; **Settings → About** says what went wrong, and the details are in Architect's logs folder
  (`update-install.log`).
* **llama.cpp updates itself too.** About once a week, while Architect has nothing to do, it installs
  a newer llama.cpp (one that has been out for at least a day), so models run faster and new kinds
  of models work. If the new one doesn't start, Architect goes back to the one before and says so in
  **Settings → llama.cpp**. **Install updates by itself** there switches this off; **Update** there
  installs the newest one right away.

Everything is kept: your chats, settings, models, llama.cpp, your paired iPhone and other
devices, API keys and remote access. Nothing has to be connected again.

**Updating by hand** (when updates are switched off, or one couldn't be installed):

1. See which version you have: **Settings → About**.
2. Open the [latest release](https://github.com/ExNihilo34/Architect/releases/latest). If its number
   is higher, download its **Architect-Setup** file, as in [part 1](#1-install-architect-on-your-pc)
   (the browser and Windows show the same warnings again).
3. Open the file. You don't need to uninstall the old version or quit Architect first: Setup closes
   Architect, replaces the program and offers to open it again when it has finished. If Setup
   reports that files are still in use, quit Architect yourself (right-click the tray icon →
   **Quit Architect**) and run Setup again.

* **The portable copy** tells you when a new version is out but can't install it. Quit Architect (tray icon → **Quit Architect**), delete the old folder, unzip
  the new zip in the same place and start `Architect.exe`. Your chats and settings are not in that
  folder, so nothing is lost.

## 7. Removing Architect

**Installed with Setup**: open Windows **Settings → Apps → Installed apps** (*Apps & features* on
Windows 10), find **Architect** and choose **Uninstall**. You don't need to quit Architect first: the
uninstaller closes it for you. It removes the program, its shortcuts and its start-with-Windows
entry, and turns off Architect's Tailscale share, so your PC's private Architect address stops working.
Tailscale itself, and anything else you share with it, stays as it is.

Your chats and settings (`%LOCALAPPDATA%\Architect`) and downloaded models
(`%USERPROFILE%\.cache\huggingface`) are kept, so installing Architect again picks up where you left
off. Delete those two folders to remove them for good. (Other AI programs may keep their models
in the second folder too.)

### Removing a portable copy

A portable copy (the zip) does not appear in Windows' list of apps and has no uninstaller, but it
does the same things as an installed one: it starts with Windows, keeps its data in the folders
above and, if you turned remote access on, set up a Tailscale share. Tidy these up **before** you
delete its folder:

1. In Architect, open **Settings → Remote access** and choose **Off**. This removes Architect's
   Tailscale share; it would otherwise stay behind.
2. Open **Settings → General** and switch **Start with Windows** off.
3. Right-click the tray icon and choose **Quit Architect**.
4. Delete the folder you unzipped, and the two data folders above if you want your chats,
   settings and models gone too.

Already deleted the folder? Unzip the portable copy once more, start `Architect.exe` and follow the
steps above.
