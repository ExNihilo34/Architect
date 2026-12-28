# Architect v0.2.2

Architect is your own private AI on your own computers, powered by llama.cpp. It keeps every one
of Oracle's features and runs on **Windows and macOS** (Apple silicon). Version 0.2 adds what
Architect is named for: it **joins your computers**, so their memory adds up and bigger models fit.

**New in 0.2.2**
* **Safer joining of your computers.** The part of llama.cpp that lends a computer's memory to
  another one has a serious security flaw (CVE-2026-155920), and llama.cpp has no fix for it yet.
  Architect never let your network reach that part: only your paired computers can, through
  Architect's own locked connection. Now, on top of that, only programs running under your own
  account on a computer can use that connection. Architect gets llama.cpp's fix by itself once
  llama.cpp publishes one.
* **The Mac checks who is asking, like Windows does.** Architect trusts a program on the same
  computer as "you" only when it runs under your own account. On a Mac, a program of another
  account or a background service now has to pair first, like a phone.

**New in 0.2.1**
* **llama.cpp updates itself.** llama.cpp, the engine that runs the models, improves almost every
  day: it gets faster and learns to run newly released models. Architect now installs a newer
  llama.cpp by itself, at most once a week, while you aren't using it, and picks a version that
  has been out for at least a day. If the new one doesn't start, Architect goes back to the one
  before and says so in Settings → llama.cpp. Machines that lend their memory get the same
  version by themselves. To switch it off: Settings → llama.cpp → Install updates by itself.
* Settings → llama.cpp also says why a different build than planned is installed, when that
  happens (for example the Vulkan build, because the CUDA build couldn't use the graphics card).

**New in 0.2**
* **Machines** (Settings → Machines): pair your other PCs and Macs with a six-digit code. Any
  number of machines, of any size, Windows and Mac mixed. A model too big for the machine you chat
  on runs across them by itself (or choose per model: Settings → Models → Where it runs). How to
  set it up: docs/MACHINES.md.
* **Bigger models** in the catalog, up to GPT-OSS 120B and Qwen 3.5 122B-A10B, and a model picker
  that says what fits on this machine, what fits across your machines, and what is too big even
  for all of them together.
* **A PC can lend its memory too**: a PC with an NVIDIA graphics card can lend its regular memory
  as well as the card (Settings → Machines → Lend this computer's memory too).
* **The council**: switch on Council in a chat (the + next to the message box) and up to four
  models (Settings → Models → Council) answer first; then your chosen model reads their answers
  and writes the reply. Each member's answer can be opened above the reply.
* **The Mac installs from a disk image** and **updates itself** like Windows does (from the
  Applications folder).

Architect uses its own data folder and its own ports (8686 and 8687; 8688 and 8689 between your
machines), so it can run next to Oracle on the same computer.

**Download**
* `Architect-Setup-v0.2.2.exe`: the Windows installer. Architect isn't signed with a paid
  certificate, so you may see two warnings. If your browser says the file "isn't commonly
  downloaded", open its list of downloads, click **…** next to the file and choose **Keep**. If
  Windows shows "Windows protected your PC" when you open it, click **More info → Run anyway**.
* `Architect-v0.2.2-portable.zip`: Windows without an installer; unzip anywhere and run
  `Architect.exe`.
* `Architect-v0.2.2-macOS.dmg`: the Mac app. Open it, drag **Architect** onto **Applications**,
  and open it from there. The first time, macOS says it can't check the app: open **System
  Settings → Privacy & Security**, scroll down and click **Open Anyway** (see docs/SETUP-MAC.md).
* `Architect-v0.2.2-macOS.zip`: the same Mac app, zipped: what Architect downloads to update
  itself.
* `SHA256SUMS.txt`: checksums, to confirm the downloads arrived intact.

**Good to know**
* Every machine needs Architect 0.2, on the same home network. A network cable between them is
  much faster than Wi-Fi.
* Coming from 0.1 on a Mac: install 0.2 once from the disk image; after that the Mac updates
  itself.
* Architect installs its own updates as well (Settings → About → Updates), while you aren't
  using it.
