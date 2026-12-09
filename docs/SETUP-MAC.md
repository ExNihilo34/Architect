# Architect on a Mac

Architect runs on Macs with Apple silicon (M1 or newer) and macOS 13 or newer.

## Install

1. Download `Architect-v<version>-macOS.zip` from the latest release and double-click it to unzip.
2. Drag **Architect** into your **Applications** folder, then open it.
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
* **Local Network**: talking to your other computers running Architect (coming in the next
  version).

## Open at login

Settings → General → "Start Architect when I sign in" adds Architect to your login items (a
LaunchAgent in `~/Library/LaunchAgents`). You can also remove it in System Settings → General →
Login Items.

## Where things are

| What | Where |
|---|---|
| Program | `/Applications/Architect.app` |
| Data (chats, settings, llama.cpp, voice) | `~/Library/Application Support/Architect/` |
| Logs | `~/Library/Application Support/Architect/logs/` |

## Removing Architect

Quit it from the menu bar icon, drag `Architect.app` to the Bin, and delete
`~/Library/Application Support/Architect` and `~/Library/LaunchAgents/com.exnihilo34.architect.plist`.
