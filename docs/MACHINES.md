# Using your computers together

Architect can join your computers so that their memory adds up. A model that is too big for
any one of them then runs across them, and you chat with it from one machine as usual. This
works with any number of machines, Windows PCs and Macs mixed, small or large.

A second feature, the **council**, lets several models answer the same message before your
chosen model writes the reply. It is described at the end of this page.

## How it works, in one minute

* The machine you chat on **uses** the others. Every other machine **lends** itself.
* A model is made of layers. When it doesn't fit on the machine you chat on, llama.cpp (the
  engine inside Architect) puts some layers on each machine, in proportion to the memory each
  one lends. Each message then flows through the machines in turn.
* The model file stays on the machine you chat on. It sends each machine its part the first
  time, and every machine keeps its parts for next time ("Model parts kept here").

## What you need

* Architect on every machine (Windows 10/11 PC, or a Mac with Apple silicon), the same
  version on all of them.
* All machines on the same home network. **A network cable is much faster than Wi-Fi.**
* llama.cpp installed on the machine you chat on (Settings → llama.cpp). The other machines get
  the matching llama.cpp by themselves.

## Setting it up

**On each machine that will lend itself:**

1. Open Architect, then **Settings → Machines**.
2. Switch on **Let my other machines use this one**.
   * On Windows, a firewall window may ask whether Architect may use the network: tick
     **Private networks** and press **Allow**.
   * On a Mac, allow incoming connections if asked, and allow **Local Network** access
     (System Settings → Privacy & Security → Local Network).
3. Press **Show pairing code**. A six-digit code appears for 10 minutes.

**On the machine you chat on:**

4. Open **Settings → Machines**. The lending machine appears under **Found on your network**
   (if it doesn't, type its address, for example `192.168.1.20` or `mac-mini.local`).
5. Pick it, type the code it shows, and press **Pair a machine**.
6. The page now shows the memory of all your machines together. The model picker sorts
   models by what fits, and marks the ones that need several machines
   ("Fits across your machines").

That's all. A model that wouldn't run well on this machine alone now runs across them by
itself. To choose for one model, open **Settings → Models**, pick the model, and set
**Where it runs**:

| Choice | What it does |
|---|---|
| Auto | Across your machines only when it wouldn't run well on this machine alone. |
| This machine | Always on this machine alone, even when it doesn't fit well. |
| All machines | Always across your machines that are ready. |

## Which machine to chat on

Chat on the machine with the most memory for models, so the fewest layers travel over the
network. A Mac can use about three quarters of its memory for models; a PC counts its graphics
card (or, without one, part of its memory).

A PC with an NVIDIA graphics card can also lend its regular memory: switch on
**Lend this computer's memory too** on that PC. Much bigger models fit, but answers come more
slowly. Best when nobody needs that computer for other work.

**Example.** A Mac mini with 64 GB, a PC with an 8 GB graphics card and 32 GB of memory, and a
MacBook Air with 24 GB. Chat on the Mac mini, which offers about 48 GB. The PC lends its 8 GB
graphics card, the MacBook Air about 18 GB: about 74 GB together, enough for GPT-OSS 120B
(about 65 GB). With "Lend this computer's memory too" on the PC (about 22 GB more), Qwen 3.5
122B-A10B (about 77 GB) fits as well.

## What to expect

* **Speed.** Across machines, answers come more slowly than on one machine, because every
  word travels over the network. Wi-Fi is much slower than a cable. Models that fit on one
  machine stay there (Auto does that).
* **Best models to spread.** "Mixture of experts" models such as GPT-OSS 120B and Qwen 3.5
  122B-A10B only use a small part of themselves for each word, so they stay reasonably quick.
* **The first time** a big model runs across your machines, sending its parts takes a few
  minutes. After that, each machine has them.
* **One at a time.** A lending machine serves one machine at a time. Another one sees it as
  "Busy".

## Is it safe?

* Only machines you pair with the code may use a machine. The code works once, for
  10 minutes, and five wrong codes close it. Pairing uses a method (SPAKE2) that lets
  nobody listening on the network learn the code or the key it creates.
* Everything the machines send each other is encrypted and signed with the key they agreed
  on when they paired.
* llama.cpp's helper program on a lending machine only listens inside that machine; Architect
  passes the network traffic to it after checking who is asking.
* You can stop it at any time: switch off "Let my other machines use this one", press
  **Stop … using this machine**, or **Remove** a machine.

## When something doesn't work

| What you see | What to do |
|---|---|
| Doesn't answer | Check that the other machine is on, runs Architect and is on the same network. A VPN can hide machines from each other. |
| Lending is switched off on … | On that machine: Settings → Machines → Let my other machines use this one. |
| Getting llama.cpp … to match this machine | Wait: the other machine downloads the llama.cpp version this machine runs. |
| Busy: … is using it | Another machine is using it. Wait, or stop it on that machine. |
| Too big even for all your machines together | Pick a smaller model, add a machine, or (on a PC with an NVIDIA card) lend its memory too. |
| None found | Type the other machine's address. On Windows, allow Architect through the firewall for Private networks. |

## The council

With the council on, several models answer your message first, one after another. Then the
model chosen for the chat reads their answers and writes the reply: it can take the best of
each, point out where they disagree, and correct them.

1. Choose the members: **Settings → Models → Council** (up to four models).
2. In a chat, press **+** next to the message box and switch on **Council**.
3. Send your message. Each member's answer appears above the reply as it is written; click a
   member to read its answer.

Good to know:

* Each member is loaded in its turn, so even models that only fit one at a time can sit on
  the council (across your machines too). It takes longer than one model: about the time
  each model needs to load and answer, added up.
* Different model families (for example Gemma, Qwen and Llama) disagree more usefully than
  three versions of one model.
* A member that fails is shown as such, and the reply goes on with the others.
* The council sits out while screen control is on.
