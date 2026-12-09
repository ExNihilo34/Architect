# Architect for iPhone

The native iPhone (and iPad) app for Architect. It talks to Architect on your Windows PC, so your chats
stay on your own computer. It looks and works like the Architect web app: a chat list on the left,
a new chat with a greeting, the model picker in the message box, and replies that appear as they
are written.

With Architect 2.0 on the PC the app also shows what Architect did for a reply (web searches, pages
and files it read, with numbered sources), lets you turn web search on or off per chat, choose how
much the model thinks, line up messages while a reply is being written, and work with
**Projects** (instructions and files that every chat in the project uses). When Architect is
controlling the PC's screen the app says so and offers **Stop**; starting or approving that
happens only on the PC. Connected to an older Architect, the app simply works as before.

You don't need this app to use Architect on your iPhone. The **Home Screen web app** is free, works
today and does more: it can also download models and change settings (see "The free alternative"
at the end). This app is for chatting, switching models and projects in a real App Store-style
app.

---

## What you need

* **A Mac with Xcode 26 or 27.** Xcode is Apple's free app for building iPhone apps. It only runs
  on a Mac. Get it from the Mac App Store (it is large, so allow an hour for the download).
* **Your iPhone** and its cable (USB-C or Lightning). With Xcode 27.2 or later you can also
  connect the iPhone over Wi-Fi from Xcode's Device Hub after the first time.
* **Your Apple ID** (the one you use for the App Store). A free account is enough.
* **Architect running on your PC**, with remote access turned on (Architect → Settings → Remote access →
  Tailscale) and Tailscale installed on both the PC and the iPhone.

## Install it for free (Personal Team)

You do this once, then about once a week (see "Every 7 days" below).

1. **Get the code onto the Mac.** Download or clone this project, then open the folder
   `ios` and double-click **`Architect.xcodeproj`**. Xcode opens.
2. **Sign in to Xcode.** In the menu bar choose **Xcode → Settings… → Accounts**, click **+**,
   choose **Apple ID** and sign in.
3. **Choose your team.** In Xcode's left column click the blue **Architect** project icon, then the
   **Architect** target, then the **Signing & Capabilities** tab. Leave **Automatically manage
   signing** ticked and pick **Team: (your name) (Personal Team)**.
   * If Xcode says the bundle identifier is not available, change **Bundle Identifier** to
     something unique, for example `com.yourname.architect`.
4. **Connect the iPhone** with its cable and unlock it. If the iPhone asks "Trust This
   Computer?", tap **Trust** and enter your passcode.
5. **Turn on Developer Mode on the iPhone.** Open **Settings → Privacy & Security → Developer
   Mode** (at the bottom), switch it on, and restart the iPhone when asked. After the restart,
   tap **Turn On** and enter your passcode.
   * The Developer Mode switch only appears after the iPhone has been connected to Xcode once,
     so do step 4 first.
6. **Pick the iPhone in Xcode.** At the top of the Xcode window, click the device menu (next to
   "Architect") and choose your iPhone.
7. **Press Run** (the ▶ button, or Command-R). The first build takes a few minutes. Architect opens
   on the iPhone.
8. **The first time only**, the iPhone may say "Untrusted Developer". Open **Settings → General →
   VPN & Device Management**, tap your Apple ID under "Developer App", tap **Trust**, then open
   Architect again.

### Every 7 days

Apps installed with a free Personal Team stop opening after **7 days**. That is an Apple rule,
not a problem with Architect. To refresh it, connect the iPhone to the Mac, open `Architect.xcodeproj`
and press **Run** again. Your chats are not affected: they live on your PC.

Free accounts can have up to 3 apps installed this way on one iPhone at a time.

## Connect the app to Architect

1. On the PC, open Architect and go to **Settings → Connect iPhone**. A QR code and a pairing code
   like `ABCD-EFGH` appear.
2. On the iPhone, open Architect and tap **Scan QR code**, then point the camera at the QR code.
   Or type the **Server address** (shown on the same page, for example
   `https://your-pc.tailnet.ts.net`) and the **Pairing code**, then tap **Connect**.
3. That's it. The iPhone remembers the connection. If you ever sign out (Settings → Sign out) or
   remove the iPhone on the PC, make a new code and connect again.

Signing out also removes the iPhone from the PC's list of paired devices. If the PC is off or
out of reach at that moment, the app says so: remove the iPhone yourself on the PC, under
**Settings → Connect iPhone**.

If it says **"Can't reach your PC"**: check that the PC is on and awake (not asleep), that Architect
is running on it, that Tailscale is on (on both devices), and that remote access is turned on in
Architect.

## The paid option ($99 per year)

Apple's **Developer Program** costs **99 US dollars per year**. With it, installed from Xcode
the app keeps working for a year; installed through **TestFlight** (Apple's beta-testing app,
no cable needed) each build lasts 90 days. This costs money and is not needed for everyday use.

## The free alternative: the Home Screen web app

No Mac needed, nothing expires:

1. On the PC, open Architect → **Settings → Connect iPhone**.
2. Scan the QR code with the iPhone's **Camera** app and open the link in **Safari**.
3. In Safari tap **Share → Add to Home Screen**.

Architect now has its own icon on the Home Screen and opens full-screen like an app.

---

## For developers

* Project: `Architect.xcodeproj` (hand-written, Xcode 16+ format with synchronized `Architect/` and
  `ArchitectTests/` folders, so new Swift files are picked up automatically). App target `Architect`,
  bundle id `com.exnihilo34.architect`, iOS 17.0+, iPhone and iPad, Swift 5 language mode, no
  third-party packages. Unit-test target `ArchitectTests`, hosted in the app.
* `Architect-Info.plist` (next to the project, outside the synchronized folder) only holds the App
  Transport Security exceptions for plain-HTTP fallback addresses (Tailscale `100.64.0.0/10`
  and home-network ranges); all other Info.plist keys come from `INFOPLIST_KEY_*` build settings.
* Command-line build (no signing):

  ```
  xcodebuild -project ios/Architect.xcodeproj -scheme Architect -sdk iphonesimulator \
    -destination 'generic/platform=iOS Simulator' CODE_SIGNING_ALLOWED=NO build
  ```

* Tests (Product → Test in Xcode, or on the command line with any simulated iPhone):

  ```
  xcodebuild -project ios/Architect.xcodeproj -scheme Architect \
    -destination 'platform=iOS Simulator,name=iPhone 17' CODE_SIGNING_ALLOWED=NO test
  ```

  They decode the JSON in `ArchitectTests/Fixtures/` (most of it exported from the PC side with
  `python tools/ui_preview.py --export-fixtures ios/ArchitectTests/Fixtures`) and check the
  merging of tool steps and the text rules. Details: `docs/dev/IOS.md`, "Tests".
* If Xcode ever refuses to open the project, regenerate it with XcodeGen from `project.yml`:
  `brew install xcodegen && cd ios && xcodegen generate`.
* CI: `.github/workflows/ios.yml` builds for the simulator on a `macos-26` runner, then runs the
  tests on a simulated iPhone. It runs for pushes and pull requests that change `ios/`, for every
  version tag (the release waits for it) and by hand (Actions → iOS app → Run workflow); it fails
  unless the committed `Architect.xcodeproj` builds and its tests pass.
* Architect 2.0 features (tools, projects, screen control, thinking, queue) appear only when the
  PC lists them in `features` of `GET /api/status`, so the app keeps working with Architect 1.0.x.
* Code map: `App/` (app entry, `AppModel`, `ChatController`, `ProjectsModel`, the pure rules in
  `StepMerge`, `Effort`, `ProjectText`, `LinkRule`, `Features`), `Networking/` (`APIClient`
  actor, the event-stream line parser, tolerant `Codable` models, Keychain, address parsing),
  `Design/` (tokens in `Theme`, logo, falling-glyph background, shared components), `Views/`
  (Connect, sidebar/drawer, chat with work row, sources, tools sheet, thinking picker and queue,
  composer, markdown, model picker, projects, settings), `Support/` (image encoding, formatting,
  typewriter reveal).
* The device token is sent as `Authorization: Bearer` and kept in the Keychain only; both
  `URLSession`s refuse cookies (the server's `architect_token` cookie is for the web app).
* Event streams are split into lines at LF by `SSELineParser`, not by `bytes.lines`, which also
  splits at U+0085, U+2028 and U+2029 (JSON may carry those unescaped inside a string).
