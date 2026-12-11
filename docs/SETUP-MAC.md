# Architect on a Mac

Architect runs on Macs with Apple silicon (M1 or newer) and macOS 13 or newer.

## Install

1. Download `Architect-v<version>-macOS.dmg` from the latest release and double-click it.
2. In the window that opens, drag **Architect** onto **Applications**. Then eject the disk
   image (the ⏏ next to "Architect" in Finder's sidebar) and open Architect from Applications.
   (Architect can only update itself from there.)
3. macOS says *"Apple could not verify Architect is free of malware"*: Architect isn't notarized
   (that needs a paid Apple developer account). Click **Done**, open **System Settings → Privacy &
   Security**, scroll down to the message about Architect and click **Open Anyway**, then
   **Open Anyway** again. macOS only asks once.
4. Architect's icon appears in the menu bar at the top right of the screen, and its chat window
   opens. It walks you through the same three steps as on Windows: check the Mac, install
   llama.cpp, pick a model.

## Permissions

macOS asks before an app may use some things. Architect asks only when you use the feature:

* **Microphone**: voice typing and voice conversations.
* **Accessibility** and **Screen Recording**: screen control only (System Settings → Privacy &
  Security). Screen control stays off until you switch it on, and asks before every action.
* **Local Network**: talking to your other computers running Architect (Settings → Machines,
  see [MACHINES.md](MACHINES.md)). macOS may also ask whether Architect may accept incoming
  network connections when you let your other machines use this Mac: allow it.

## Open at login

Settings → General → **Open at login** (or **Open at Login** in the menu bar icon's menu) starts
Architect quietly when you log in (a LaunchAgent in `~/Library/LaunchAgents`). You can also
remove it in System Settings → General → Login Items.

## Updates

Architect updates itself from its GitHub releases, as on Windows (Settings → About → Updates:
automatically, ask me, or off). On a Mac it downloads the new `Architect.app`, checks it, quits,
puts the new app in place of the old one, and opens again; your chats, settings and models stay
where they are. It only does this from the Applications folder: an Architect opened straight
from the disk image or from Downloads says so in Settings → About. llama.cpp updates itself too,
about once a week, while Architect has nothing to do (Settings → llama.cpp → Install updates by
itself).

## Where things are

| What | Where |
|---|---|
| Program | `/Applications/Architect.app` |
| Data (chats, settings, llama.cpp, voice) | `~/Library/Application Support/Architect/` |
| Logs | `~/Library/Application Support/Architect/logs/` |

## Removing Architect

Quit it from the menu bar icon, drag `Architect.app` to the Bin, and delete
`~/Library/Application Support/Architect` and `~/Library/LaunchAgents/com.exnihilo34.architect.plist`.
