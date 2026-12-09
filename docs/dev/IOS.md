# Architect for iPhone (ios/)

A native SwiftUI app that talks to the Architect server on the PC over the same HTTP API as the web
app (docs/API.md). Same understated Matrix-inspired look (design tokens in WEB_UI.md), same
Claude-app-style flow.

## Project

```
ios/Architect.xcodeproj/project.pbxproj    hand-written, Xcode 16+ format (objectVersion 77) using
                                        PBXFileSystemSynchronizedRootGroup for the Architect/ and
                                        ArchitectTests/ folders. iOS app target "Architect", bundle id
                                        com.exnihilo34.architect, iOS 17.0+, iPhone + iPad, Swift 5
                                        language mode (Swift 6 OK), automatic signing,
                                        DEVELOPMENT_TEAM empty (user picks it). Unit-test target
                                        "ArchitectTests" (bundle com.exnihilo34.architect.tests, hosted
                                        in the app: TEST_HOST/BUNDLE_LOADER, no MARKETING_VERSION
                                        of its own).
ios/Architect/App/ArchitectApp.swift          @main App (with AppModel and ChatController)
ios/Architect-Info.plist                   next to the project, outside the synchronized folder: only
                                        the App Transport Security exceptions (see "ATS" below);
                                        every other key comes from INFOPLIST_KEY_* build settings
ios/Architect/Assets.xcassets              AppIcon (1024 single-size), AccentColor (#3DD68C)
ios/Architect/...                          sources: App/, Networking/, Design/, Views/, Support/
ios/ArchitectTests/                        XCTest: *Tests.swift, Fixture.swift, Fixtures/*.json
ios/project.yml                         XcodeGen spec mirroring the project (to regenerate it)
ios/README.md                           plain-English install steps (see "Getting it onto the iPhone")
```

No third-party packages. Must build with
`xcodebuild -project ios/Architect.xcodeproj -scheme Architect -sdk iphonesimulator -destination 'generic/platform=iOS Simulator' CODE_SIGNING_ALLOWED=NO build`
(CI runs this on a `macos-26` GitHub runner: for pushes and pull requests that change `ios/`,
for every version tag, where the release waits for it, and by hand. The job fails unless this
committed project builds and its tests pass, see "Tests"). A shared scheme lives at
`ios/Architect.xcodeproj/xcshareddata/xcschemes/Architect.xcscheme`; its Test action runs
ArchitectTests (not parallelized). A new file in `Architect/` or `ArchitectTests/` needs no project
change (synchronized folders); a new target or folder outside them needs the same change in
`project.pbxproj`, the scheme and `project.yml`.

## Features

* **Connect screen** (first launch or after sign-out): faint falling-glyph background, logo, fields for
  *Server address* (e.g. `https://my-pc.tail1234.ts.net`) and *Pairing code*, plus **Scan
  QR code** (VisionKit `DataScannerViewController` when supported; parses the pairing URL
  `<server>/#pair=ABCD-EFGH` into both fields). Calls `POST /api/pair` with `kind: "app"` and the
  device name (`UIDevice.current.name`). Stores server URL in UserDefaults and the token in the
  Keychain (`kSecClassGenericPassword`, accessible after first unlock). Friendly errors: "Can't reach
  your PC. Is it on and awake, Architect running and Tailscale on?", "That code didn't work or expired.
  Make a new one in Architect → Settings → Connect iPhone."
* **Chats list** (sidebar/drawer like the Claude app: `NavigationSplitView` on iPad, a slide-in
  drawer or list on iPhone): New chat button, search, Starred + Recents grouped by date,
  swipe actions (Star, Rename, Delete), pull to refresh, a pulsing dot on chats being generated.
* **Chat screen**: messages as in the web app (user bubbles right, assistant full-width
  markdown via `AttributedString(markdown:options:)` with `.inlineOnlyPreservingWhitespace`
  fallback plus a small custom block parser for headings, lists, code blocks (monospace, copy
  button, horizontal scroll) and tables (simple grid)); collapsible "Thinking" section;
  context menu Copy / Retry; stats line; a quiet note under a reply the PC marks `truncated`
  (cut off because the model's context filled up). Streaming via `GET /api/chats/{id}/stream` using
  `URLSession.bytes(for:)`, split into lines at LF by `SSELineParser` (never `bytes.lines`), parsing
  `data:` lines into `StreamEvent`; resumes on `scenePhase == .active` and after errors with backoff.
  A reply being written flows in letter by letter (`Support/Typewriter.swift`: the web app's
  pacing with the same constants, see WEB_UI.md; `ChatController.visibleMessages` is what the
  list shows). Shown at once instead: what a snapshot holds, everything after Stop, with Reduce
  Motion, and when the app was not in front.
  Empty-state greeting + suggestion chips.
* **Composer**: multi-line `TextField(axis: .vertical)`, `+` button with `PhotosPicker` for
  images when the model supports vision (downscale to ≤ 1600 px JPEG 0.8, send as data URLs),
  model picker menu (current model, list from `/api/models`, progress while loading; select →
  `POST /api/models/select`), Send/Stop button, haptics on send.
* **Status**: a status pill in the toolbar from `GET /api/events` (model name, loading %, server
  state); reconnecting banner.
* **Settings sheet**: server address, signed-in device name, Sign out (calls `/api/logout`,
  clears Keychain; if the PC can't be reached, the Connect screen says to remove the iPhone on
  the PC), model list with Unload, About (version).
* **Look** (top priority: it must feel like a polished, professional App Store app, as calm and
  precise as the Claude app): use the exact design tokens and brand rules from
  docs/dev/WEB_UI.md ("Design tokens", "Brand") via a `Theme` enum of `Color(hex:)` constants;
  dark appearance forced (`.preferredColorScheme(.dark)`); SF Pro (system font) everywhere with
  Dynamic Type; `.monospaced()` only for the wordmark, stats line, quant/size labels and code;
  SF Symbols for all icons (one weight, `.medium`); native components (List, Menu, sheets with
  detents, `.searchable`, swipe actions, `ContentUnavailableView` for empty states) styled with
  the tokens so it feels native, not like a web page; bars use `.toolbarBackground(.visible)` with
  the background token; accent only on primary actions, the send button, toggles, links and the
  current-model check. No glows, neon text or scanlines. The quiet falling-glyph background
  (`TimelineView(.animation(minimumInterval: 1/24))` + `Canvas`, ≈ 6–8% visibility, faded behind
  the centre) appears only on the Connect screen, paused under Reduce Motion. The new-chat greeting
  uses the same brief "decode" reveal as the web app (instant under Reduce Motion). Haptics: light
  impact on send, success notification on pairing.
* Networking: one `APIClient` actor; base URL normalisation (adds https:// if missing, strips
  trailing slash and `#pair=` fragments); JSON with camelCase keys; ISO 8601 dates with fractional
  seconds tolerant decoding; 401 → back to the Connect screen. Both URLSessions refuse cookies;
  the token lives in the Keychain only and is sent as `Authorization: Bearer` (the gateway hands
  the `architect_token` cookie to browsers only).
* ATS: HTTPS `*.ts.net` works without exceptions. For plain-HTTP fallback addresses
  (`http://100.x.y.z:8686`, LAN IPs) use an `Info.plist` kept OUTSIDE the synchronized `Architect/`
  folder (e.g. `ios/Architect-Info.plist`, referenced by `INFOPLIST_FILE`, merged with the generated
  keys) containing `NSAppTransportSecurity` → `NSAllowsLocalNetworking` = YES and
  `NSExceptionDomains` for the CIDR ranges `100.64.0.0/10`, `192.168.0.0/16`, `10.0.0.0/8`,
  `172.16.0.0/12`, each with `NSExceptionAllowsInsecureHTTPLoads` = YES (iOS 17+ needs explicit
  IP/CIDR exceptions; do NOT add `NSAllowsArbitraryLoads`: it is ignored when other ATS keys are
  present). Plus `NSLocalNetworkUsageDescription` ("Architect connects to your PC on your home
  network.") and `NSCameraUsageDescription` ("Scan the pairing QR code shown by Architect on your
  PC."). The system may deny the first local-network request while it asks permission: retry.
* SSE parsing: split the byte stream at LF only (`SSELineParser`). `AsyncLineSequence` also splits
  at U+0085/U+2028/U+2029, which JSON may carry unescaped (the gateway escapes them since 1.0.1,
  for apps built from 1.0.0). Every `data:` line is one complete event.

## Architect 2.0 on the phone

Everything below is switched on by `features` in `GET /api/status` ("tools", "projects",
"screen", "effort", "queue"; `App/Features.swift`, `AppModel.hasTools` and friends). A 1.0.x PC
sends no `features`: the app then looks and behaves exactly like 1.0 (no new rows, buttons or
requests, and no new fields in request bodies). The phone never switches on, starts or approves
anything on the PC's screen.

* **Decoding stays tolerant** (`Networking/Decoding.swift`, `ToolModels.swift`): server strings
  (step kind and status, source kind, file status, effort levels) stay `String`, never Swift
  enums; unknown values fall back to a neutral look. A `steps`, `sources` or `notices` field that
  is not a list becomes empty and entries that don't decode are dropped (`Lossy<T>`), so a damaged
  reply never fails its chat. A step without an `id` is dropped.
* **Tools** (design 1.1, section 7): a work row on a reply with steps (`Views/Chat/WorkRowView.swift`:
  a live line while it runs, a summary after, expands to a timeline of thinking passages, steps
  and sources); a Sources row under the answer (`SourcesRow.swift`; a web chip opens only an
  http/https address, a file chip opens the file's text); plain notice lines; "Search the web for
  this" under the last reply when it used no tool and web search is on (regenerate with
  `force: "web_search"`);
  the `+` button opens a sheet with Add pictures and the chat's Web search switch
  (`ToolsSheet.swift`; `PATCH /api/chats/{id}` with `tools.web`; "Web search is on. Turn off" pill
  in the box); "Tools" / "No tools" in the model picker. `POST /api/chats` always carries `tools`
  to a PC that lists "tools" (`{}` when the switch wasn't touched): the PC applies its "on in new
  chats" setting only then, so apps from before 2.0 never get web search without knowing. `step`
  events are merged by id (`App/StepMerge.swift`, pure and tested); a step line appears only once
  the text and thinking that arrived before it are on screen (`StepGate` in
  `Support/Typewriter.swift`), so the typewriter reveal keeps its order. While a reply is written
  in a chat that may hold outside text (a project chat, or one that used tools), a link stays a
  link only when its address is one of the chat's sources or was typed by the user; any other
  shows as "label (address)" (`App/LinkRule.swift`, the same rule the PC applies to the stored
  reply). Only http, https and mailto addresses are ever opened. Step details, source titles,
  project and file names are always plain `Text`, never Markdown.
* **Projects** (design 1.3; `Views/Projects/`, `App/ProjectsModel.swift`): "Projects" in the
  sidebar opens a sheet with the list (search, star, rename, delete with "keep its chats" or
  "delete them too", Undo toast), a project (chats, instructions, files, "Start a chat in this
  project"), the instructions editor and a plain-text file viewer. Add file uses `fileImporter`
  and sends the file as JSON (`name`, `data` base64) with upload progress; the body is written to
  a temporary file in pieces (`UploadBody` in `ToolModels.swift`) and sent with
  `URLSession.upload(for:fromFile:)`, so a 20 MB file is never in memory whole. A busy PC (409)
  is asked again by itself; a lost connection is retried once by itself (the PC closes the
  connection when it refuses an upload before reading it); 423 (screen control running) shows the
  PC's sentence with Try again. Swipe or long-press removes a file after a confirmation. Deleting
  a project (or finding it gone) takes the new, empty chat on screen out of it, as does a 404
  `That project doesn't exist any more.` when the chat is made. "Move to project…" in a chat's
  menu and the sidebar's long-press menu; a project chat's title reads "Project / Chat".
* **Screen control** (view only): while `status.screen.active`, a banner "Architect is controlling
  the PC." with Stop (`POST /api/screen/stop`) sits under the toolbar, and the message box says
  "Architect is controlling the PC. You can send again when it has finished." instead of sending.
* **Thinking** (effort): a button next to the model button (Auto plus the levels in
  `status.model.effort`, every level when the PC doesn't say), sticky per chat
  (`PATCH /api/chats/{id}` `effort`), sent with send and regenerate; greyed out, with "This model
  can't think before it answers." in its sheet, when `status.model.thinking` is false. A reply
  that ran out of room for thinking offers "Retry with X thinking" (`message.retryEffort`).
* **Queue**: while a reply is written the box stays usable; the arrow button queues the message
  (`POST /api/chats/{id}/queue`). Waiting messages are listed above the box with Send now, Edit
  and Remove; `queue` events keep the list current and `done.next` names the message that starts
  next, which the app follows. A message can also go out without a `done` that names it (the
  stream reconnected after the reply ended, a screen run held the queue, Send now on another
  device): the app then loads the chat again, when a new connection's snapshot or idle event
  carries a reply it doesn't have while its own still waits (`StreamRules.missedReply`), when the
  chat list says the chat is generating and the screen isn't following, when a send gets 409, and
  shortly after the screen banner clears while messages wait. POST and DELETE requests without
  fields send `{}` (the gateway wants a JSON body).

Files: `App/Features.swift`, `App/StepMerge.swift` (+ `SafeLink`), `App/Effort.swift` (+
`QueueText`), `App/ProjectText.swift`, `App/LinkRule.swift`, `App/ProjectsModel.swift`,
`Networking/ToolModels.swift`, `Views/Chat/{WorkRowView, SourcesRow, ToolsSheet, ScreenBanner,
EffortPicker, QueueRows}.swift`, `Views/Projects/*.swift`.

## Tests

`ios/ArchitectTests` is an XCTest bundle hosted in the app (`@testable import Architect`). Run it with
Product → Test in Xcode, or:

```
xcodebuild -project ios/Architect.xcodeproj -scheme Architect \
  -destination 'platform=iOS Simulator,name=iPhone 17' CODE_SIGNING_ALLOWED=NO test
```

(any simulated iPhone; CI picks the newest one the runner has). What it covers:

* `ToolModelsTests`: decoding the 2.0 fixtures (a search reply and its event stream, a damaged
  reply, `steps` sent as a string, a project, the project list, a project chat, statuses with and
  without `features`, a queue) and that a 1.0 status switches nothing on; request bodies (a new
  chat's `tools`, the upload body written in pieces).
* `StepMergeTests`: merging `step` events by id, ordering, the timeline split, labels, the work
  row summary, source chips and which addresses may open.
* `TextRulesTests`: effort and queue words, when a reconnected stream has missed a reply,
  project texts (sizes, capacity line, upload rows), the link rule and how a refused link is
  shown.

Fixtures (`ArchitectTests/Fixtures/`, copied into the test bundle; `Fixture.swift` also finds them
next to the source file):

* exported by the PC's preview tool:
  `python tools/ui_preview.py --export-fixtures ios/ArchitectTests/Fixtures` writes
  `search_chat.json`, `search_events.json`, `search_reply_damaged.json`,
  `search_reply_steps_string.json`, `project.json`, `project_no_model.json`, `projects.json` and
  `project_chat.json`. Re-export after changing the API shape and run the tests.
* written by hand until the export covers them: `status_screen.json` (a 2.0 status during a
  screen run, all features, a thinking model), `status_1_0.json` (a 1.0 status without
  `features`), `chat_queue.json`, `queue_events.json`, `queue_response.json`.

Manual check on a phone before a release (the tests can't see layout or the stream):

1. Ask for a web search: the work row runs live, then shows its summary; Sources chips appear and
   open the page in Safari; reopen the chat: the same row and chips.
2. `+` → Web search off and on again; "Search the web for this" under the last reply.
3. Projects: create one, add instructions and a file (watch the progress), open the file's text,
   start a chat in it ("Project / Chat" title), move another chat into it, delete the project
   and press Undo.
4. Start screen control on the PC: the banner shows, Send is replaced by the plain line, Stop
   ends the run.
5. Thinking: change the level, send; with a model that can't think the button is greyed out.
6. Queue two messages while a reply is written, edit one, Send now the other.
7. Against a 1.0.x PC (or `features` removed): none of the above shows.

## Getting it onto the iPhone (README content)

* Needs a Mac with Xcode 26 or 27. Xcode 27.2 can also pair
  the iPhone over Wi-Fi from its Device Hub.
* Free: open `ios/Architect.xcodeproj`, Xcode → Settings → Accounts → add Apple ID, select the
  "Personal Team" under Signing & Capabilities, plug in the iPhone, enable Developer Mode on the
  iPhone (Settings → Privacy & Security → Developer Mode), press Run. Apps signed this way stop
  opening after 7 days; reconnect and press Run again to refresh.
* Paid ($99/year Apple Developer Program): installed from Xcode the app keeps working for a
  year; installed through TestFlight each build lasts 90 days. Not needed for everyday use.
* Until then (and always as a backup): the Home Screen web app.

## Architect 2.2 on the iPhone: voice typing

`MicButton` sits in the composer's bottom row (only with `Features.voice` and an enabled
`ArchitectStatus.voice` that is not `unavailable`), with a progress ring while the PC downloads it.
The first tap on a PC that hasn't set it up asks once and starts `POST /api/voice/install`.
`DictationController` records with `AVAudioEngine`, converts to 16 kHz mono 16-bit with
`AVAudioConverter`, and sends a piece about every 0.9 s (`DictationAudioBody`); a piece whose
answer got lost is sent again with the same `seq`. While it listens, `DictationBar` replaces the
bottom row (✕, moving bars, clock, ✓, send) and the text field shows
`VoiceText.compose(before:spoken:)`. The words and rules are in `VoiceText` (tested in
`ArchitectTests/VoiceTextTests.swift`). The microphone permission text is
`INFOPLIST_KEY_NSMicrophoneUsageDescription` in both build configurations and `project.yml`.

## Architect 2.2 on the iPhone: voice conversations, message actions, a steady page

The rules without a screen are in `MessageRules` and `TalkRules` (with `TurnDetector`), the same
as the web app's `ui/msgstate.js` and `ui/talkstate.js`, and tested in
`ArchitectTests/MessageRulesTests.swift` and `TalkRulesTests.swift` with the web app's cases.

* **A steady page** (`ConversationView`): `ChatController.turnAnchor` is the person's message of
  the latest turn (`turnCount` changes with each turn; `turnStart` says whether it started here,
  elsewhere or as the chat opened). The rows from that message on are one group at least as tall as
  the screen (`containerRelativeFrame`), so `scrollTo(turnID, anchor: .top)` can put the message at
  the top whatever the length of the reply, which then grows below it without moving the page.
  The jump button shows while the end is out of view (iOS 18: `onScrollGeometryChange`; iOS 17:
  the end marker's appearing). On iOS 18 a chat opens at its end with
  `defaultScrollAnchor(.bottom, for: .initialOffset)`; iOS 17 scrolls there on appear (its
  `defaultScrollAnchor` would follow every change of size).
* **Message actions** (PCs that list `"messages"`): long-press your message for Copy, Edit (a sheet,
  `EditMessageSheet`) and Delete (a confirmation that says what goes); `VersionSwitcher` (‹ 2 / 3 ›)
  under a message or reply with versions. Under a reply: Copy, Read aloud, 👍, 👎, Retry (any
  reply: `retry(reply:)` sends `messageId`); long-press adds Delete. `FeedbackSheet` asks what went
  wrong (reason chips in a `FlowLayout`, a note); 👍 is saved first and offers a note. An older PC
  gets Copy and Retry of the last reply only.
* **Read aloud**: `Speaker` fetches each sentence from `POST /api/speech` (two ahead) and plays
  them through an `AVAudioEngine`; the first tap on a PC without Architect's voice asks once and
  starts `POST /api/speech/install`.
* **Voice conversations** (`"talk"`): `TalkButton` (a sound wave) takes Send's place while the box
  is empty; `TalkPanel` takes the message box's place while talking (microphone switch, the circle,
  title and hint, ✕). `TalkController` opens the audio session as `.playAndRecord` / `.voiceChat`
  and one `AVAudioEngine` with voice processing on: the microphone tap feeds `TurnDetector` and the
  turn's dictation (`TalkTurn`, the same calls as voice typing, with 0.7 s of audio from before the
  speech began), and `Speaker` plays Architect's voice through the same engine, so the echo is taken
  out of what the microphone hears. A turn is sent with `ChatController.sendSpoken`;
  `ChatController.onReply` hands every piece of the reply over, and its sentences are said as
  they become complete. Talking over Architect (when `talkInterrupt` is on) or tapping the circle
  stops its voice and the reply. Hold to talk follows `talkMode`. The screen stays on; a phone
  call, Siri or leaving the app ends the conversation; new headphones restart the engine.

## Architect 2.1 on the iPhone

The native app shows a project's own chat and its threads in a section of the project's page
(`ProjectView.threadsSection`), with each thread's state, and leaves them out of the chat list
(`ChatSummary.isPlain`). Messages Architect sent itself (`ChatMessage.via` starts with `architect`) are
drawn as notes (`ArchitectNote`). Answering a thread's question, or writing to a thread, is sending
a message in its chat. Artifacts appear as their code block; the side panel, the library, the
memory editor and the thread actions (Stop, Run again, Mark as done) are in the web app, which
the iPhone also opens from the Home Screen.
