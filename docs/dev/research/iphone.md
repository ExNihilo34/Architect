# Research notes: iphone (2026-12-04)

> **Premise correction:** iOS 26 is no longer the current iOS. Apple released iOS 27 on **2026-09-14**, and it runs on every iPhone that runs iOS 26 ([MacRumors, 2026-09-14](https://www.macrumors.com/2026/09/14/apple-releases-ios-27/)). Xcode 27.2 ships the iOS 27.2 SDK.

## 1. Home Screen web apps (PWA), iOS 26/27

- **Every site opens as a web app by default (since 26.0).** "In iOS 26 and iPadOS 26, every site added to the Home Screen opens as a web app by default." The user can turn off the **"Open as Web App"** switch to get a plain bookmark. "No requirements for installability": a manifest is not needed, but if one exists its icons are used. Service workers "never required". Source: [WebKit, Safari 26.0, 2025-09-15](https://webkit.org/blog/17333/webkit-features-in-safari-26-0/); [heise](https://heise.de/-10749652) (undated).
- **Manifest support** ([firt.dev iOS PWA notes, updated 2026-10-13](https://firt.dev/notes/pwa-ios/)):
  - `start_url` has been supported since iOS 11.3.
  - `display`: `standalone` and `browser` work. `minimal-ui` falls back to `browser`, and `fullscreen` falls back to `standalone`.
  - SVG icons work from 26.0, but only when declared in the manifest.
  - **UNVERIFIED:** whether iOS 26 uses `start_url` or the URL of the page being viewed when the manifest is missing or the page is out of scope. Set `start_url` and `scope` explicitly.
- **`apple-mobile-web-app-capable`:** optional since 11.3 and "not needed to open as an app" since 26.0. `display: standalone` replaces it. It is still needed for startup images (firt.dev).
- **Storage:** "Storage shared with Browser" is not supported, so the Home Screen app is isolated from Safari. Login cookies have been copied into the installed app at install time since **17.2**. Source: firt.dev; [WebKit bug 257786](https://bugs.webkit.org/show_bug.cgi?id=257786) (2023-06). Do not rely on Safari's localStorage or IndexedDB carrying over.
- **HTTPS:** service workers and Push need a secure context, so plan on HTTPS (for example `*.ts.net` via `tailscale serve`). **UNVERIFIED:** that an `http://` site still opens standalone on iOS 26/27.
- **Safe area:** `env()` has been supported since iOS 11 ([caniuse data](https://raw.githubusercontent.com/Fyrd/caniuse/main/features-json/css-env-function.json), fetched 2026-12-04). Use `<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">` plus `env(safe-area-inset-top|bottom|left|right)`. Dynamic viewport units (`dvh`/`svh`/`lvh`) have been supported since 15.4.
- **Keyboard:**
  - The Virtual Keyboard API is not supported (firt.dev).
  - Known bug in **iOS 26.0**: after the keyboard closes, "`visualViewport.offsetTop` does not reset to 0" and `visualViewport.height` stays smaller than `innerHeight`, so `position: fixed` headers and footers are misaligned. Reports say 26.1 beta fixed it and 26.0.1 did not. Tracked as FB19889436 and [WebKit 297779](https://bugs.webkit.org/show_bug.cgi?id=297779). Source: [Apple forums 800125, 2025-09-12](https://developer.apple.com/forums/thread/800125).
  - Mitigation (not verified): listen to `visualViewport` `resize`/`scroll` and lay out with JavaScript.
- **Streaming fetch:** Streams are partially supported in iOS Safari from 10.3 through 27.x. The only gap listed is "No support for BYOB readers" ([caniuse streams.json](https://raw.githubusercontent.com/Fyrd/caniuse/main/features-json/streams.json)). `response.body.getReader()` with `TextDecoder` works for SSE-style POST streams.
- **Web Push:** supported since **16.4**, only for apps added to the Home Screen. Declarative Web Push since 18.4 needs no service worker (firt.dev; caniuse push-api note "Requires website to first be added to the Home Screen").
- **EU:** iOS 17.4 betas disabled Home Screen web apps in the EU. Apple reversed this before release ([MacRumors, 2024-03-01](https://www.macrumors.com/2024/03/01/apple-walks-back-decision-to-disable-eu-web-apps/), title only, not read). **UNVERIFIED:** any further EU-specific differences on 26/27.

## 2. Free (no paid membership) native distribution

- **Personal Team limits** ([Apple, Compare memberships](https://developer.apple.com/support/compare-memberships/), fetched 2026-12-04):
  - "up to 10 App IDs, which expire after 7 days"
  - "up to 3 devices, which expire after 7 days"
  - "up to 3 apps per device"
  - "Provisioning profiles … expire 7 days from issuance", after which you rebuild and reinstall.
- **Xcode is macOS-only** (see section 4). Xcode 27 debugs on iOS 17 and later. Xcode 27's **Device Hub** can pair iOS 27 devices over the network without a cable ([Xcode 27 release notes](https://developer.apple.com/documentation/xcode-release-notes/xcode-27-release-notes.md)).
- **Developer Mode:** "In the Privacy & Security settings … turn on the Developer Mode switch under Security", restart, then confirm. The switch "only appears in Settings if you initiate pairing or if you previously paired the device to a Mac" ([Apple doc](https://developer.apple.com/documentation/xcode/enabling-developer-mode-on-a-device), fetched 2026-12-04).
- **SideStore:**
  - Re-signs apps with your free certificate and uses the LocalDevVPN loopback tunnel to install on the device. It refreshes apps in the background "to keep their normal 7-day development period from expiring" ([SideStore README](https://raw.githubusercontent.com/SideStore/SideStore/develop/README.md)).
  - Setup needs a PC; Windows works, using **iloader**. The 3-app limit includes SideStore itself, there is a weekly cap of 10 installs, and the author tested on iOS 26.5 ([Gigazine, 2026-06-28](https://www.gigazine.net/gsc_news/en/20260628-sidestore-sideloading-ios)).
- **AltStore Classic:** refreshes only "when on same WiFi as AltServer". The README lists macOS 11 for AltServer ([AltStore README](https://raw.githubusercontent.com/altstoreio/AltStore/master/README.md)). AltStore PAL is EU-only.
- **Windows-only path (UNVERIFIED end to end):** build an unsigned `iphoneos` `.app` on a GitHub macOS runner, zip `Payload/App.app` into an `.ipa`, then let SideStore sign and install it.

## 3. Paid Apple Developer Program

- **Price:** "99 USD per membership year", with prices in local currency during enrollment ([Apple enroll page](https://developer.apple.com/programs/enroll/), fetched 2026-12-04).
- **TestFlight:**
  - Up to 100 internal testers and 10,000 external testers ([Apple TestFlight page](https://developer.apple.com/testflight/)).
  - "You can test a build for up to 90 days" ([App Store Connect help](https://developer.apple.com/help/app-store-connect/test-a-beta-version/testflight-overview/)).
  - External testing requires Beta App Review.
- **Ad hoc:** "up to 100 … devices, per product family, per membership year" ([Apple devices overview](https://developer.apple.com/help/account/devices/devices-overview/)).
- **SDK rules:**
  - Since 2026-04-28, uploads "must be built with Xcode 26 or later using an SDK for iOS 26" ([Apple upcoming requirements](https://developer.apple.com/news/upcoming-requirements/)).
  - From April 2027, the iOS 27 SDK is required ([9to5Mac, 2026-09-10](https://9to5mac.com/2026/09/10/apple-now-accepting-app-store-submissions-built-for-ios-27-macos-27-more/)).

## 4. Xcode versions, project formats, XcodeGen

**Xcode and macOS versions** ([Apple Xcode support table](https://developer.apple.com/xcode/system-requirements), fetched 2026-12-04):

| Xcode | macOS required | SDK / note |
|---|---|---|
| 27, 27.1, 27.2, 27.3 beta 2 | Tahoe 26.6 or later | iOS SDK up to 27.3; device support iOS 17+ |
| 26.4–26.6 | Tahoe 26.2–26.x | iOS 26.4/26.5 SDK |
| 26.0–26.3 | Sequoia 15.6 – Tahoe 26.x | iOS 26.0–26.2 SDK |
| 16.x | — | Max iOS 18 SDK; no longer accepted for upload |

- **UNVERIFIED:** whether Xcode 27 runs on Intel Macs ([Apple forums thread 829619](https://developer.apple.com/forums/thread/829619) exists).
- **Synchronized folders:** Xcode 16 introduced "buildable folder references", which "only record the folder path into the project file" ([Xcode 16 release notes](https://developer.apple.com/documentation/xcode-release-notes/xcode-16-release-notes.md)). The pbxproj types are `PBXFileSystemSynchronizedRootGroup` and `PBXFileSystemSynchronizedBuildFileExceptionSet` with `objectVersion = 77` ([pepicrft](https://pepicrft.me/blog/how-synchronized-groups-work-at-the-pbxproj-level/), undated).
- **Newer format versions:** XcodeGen documents Xcode 26.3 as `objectVersion = 100` and Xcode 27.0 as `110`.
- **New JSON format:** Xcode 27.2 defaults new projects to a **JSON `project.xcproj`**, "compatible with Xcode 27 and later" ([Apple doc](https://developer.apple.com/documentation/xcode/updating-your-xcode-project-configuration-file-format)). A `project.pbxproj` with format 77 still works with Xcode 16–27.

**Minimal skeleton.** This is taken from a real project Xcode 26 generated ([Aeru pbxproj](https://github.com/sskarz/Aeru/blob/22b97cb8af73902ce7b85ef5a592d17cf9d71ebc/Aeru.xcodeproj/project.pbxproj)). **UNVERIFIED:** that a hand-trimmed version opens cleanly. IDs must be 24 unique hex characters.

```
// !$*UTF8*$!
{ archiveVersion = 1; classes = {}; objectVersion = 77; objects = {
 P1 /* App.app */ = {isa = PBXFileReference; explicitFileType = wrapper.application; includeInIndex = 0; path = App.app; sourceTree = BUILT_PRODUCTS_DIR; };
 S1 /* App */ = {isa = PBXFileSystemSynchronizedRootGroup; path = App; sourceTree = "<group>"; };  // add exceptions = (E1) if App/Info.plist exists
 E1 = {isa = PBXFileSystemSynchronizedBuildFileExceptionSet; membershipExceptions = (Info.plist,); target = T1; };
 G0 = {isa = PBXGroup; children = (S1, G1); sourceTree = "<group>"; };
 G1 /* Products */ = {isa = PBXGroup; children = (P1); name = Products; sourceTree = "<group>"; };
 BS = {isa = PBXSourcesBuildPhase; buildActionMask = 2147483647; files = (); runOnlyForDeploymentPostprocessing = 0; };
 BF = {isa = PBXFrameworksBuildPhase; ...same...}; BR = {isa = PBXResourcesBuildPhase; ...same...};
 T1 /* App */ = {isa = PBXNativeTarget; buildConfigurationList = L2; buildPhases = (BS, BF, BR); buildRules = (); dependencies = ();
   fileSystemSynchronizedGroups = (S1); name = App; productName = App; productReference = P1; productType = "com.apple.product-type.application"; };
 R0 /* Project object */ = {isa = PBXProject; attributes = {BuildIndependentTargetsInParallel = 1; LastUpgradeCheck = 2600; LastSwiftUpdateCheck = 2600;};
   buildConfigurationList = L1; developmentRegion = en; hasScannedForEncodings = 0; knownRegions = (en, Base); mainGroup = G0;
   minimizedProjectReferenceProxies = 1; preferredProjectObjectVersion = 77; productRefGroup = G1; projectDirPath = ""; projectRoot = ""; targets = (T1); };
 C1/C2 = XCBuildConfiguration Debug/Release (project): SDKROOT = iphoneos; IPHONEOS_DEPLOYMENT_TARGET = 17.0; SWIFT_VERSION = 5.0 ...
 C3/C4 = XCBuildConfiguration Debug/Release (target): CODE_SIGN_STYLE = Automatic; GENERATE_INFOPLIST_FILE = YES; INFOPLIST_FILE = App/Info.plist;
   INFOPLIST_KEY_UIApplicationSceneManifest_Generation = YES; INFOPLIST_KEY_UILaunchScreen_Generation = YES; PRODUCT_BUNDLE_IDENTIFIER = com.x.app;
   PRODUCT_NAME = "$(TARGET_NAME)"; TARGETED_DEVICE_FAMILY = "1,2"; LD_RUNPATH_SEARCH_PATHS = ("$(inherited)", "@executable_path/Frameworks");
 L1 = {isa = XCConfigurationList; buildConfigurations = (C1, C2); defaultConfigurationIsVisible = 0; defaultConfigurationName = Release; };
 L2 = same with (C3, C4);
}; rootObject = R0; }
```

- **Info.plist:** keep a real `App/Info.plist` for the `NSAppTransportSecurity` dictionary. It cannot go in an `INFOPLIST_KEY_` setting (UNVERIFIED). Exclude it from the synced folder through the exception set, as the Aeru project does.
- **XcodeGen** ([CHANGELOG](https://raw.githubusercontent.com/yonaskolb/XcodeGen/master/CHANGELOG.md), [ProjectSpec](https://raw.githubusercontent.com/yonaskolb/XcodeGen/master/Docs/ProjectSpec.md)):
  - Latest version is **2.49.0**; release date not confirmed (newreleases.io showed only "8 days ago").
  - 2.48.0 requires macOS 14 and Swift 6.1, and adds experimental `options.projectFileFormat: xcproj`.
  - Synced folders: `sources: - path: App` with `type: syncedFolder` (added in 2.44.0). 2.44.1 set `objectVersion` 77.
  - Default `projectFormat` is `xcode16_0`. Options include `xcode26_3` and `xcode27_0`.
  - Usage: `brew install xcodegen`, then `xcodegen generate` (UNVERIFIED wording).

## 5. ATS and Local Network

Source for the first two points: [Apple NSAllowsLocalNetworking doc](https://developer.apple.com/documentation/bundleresources/information-property-list/nsapptransportsecurity/nsallowslocalnetworking), fetched 2026-12-04.

- **What `NSAllowsLocalNetworking` covers:** "allows your app to connect to unqualified domains, `.local` domains, and IP addresses using IPv4 or IPv6".
- **IP addresses since iOS 17:** "In iOS 17 … ATS no longer allows connections to IP addresses by default. Add individual IP addresses and … CIDR ranges in `NSExceptionDomains`."
  - The doc does not limit this to RFC 1918 ranges, so a literal `100.x.y.z` should be covered. **UNVERIFIED empirically.**
  - `.ts.net` names are fully qualified, so they are **not** covered. MagicDNS short names are unqualified, so they are.
- **Most explicit setup:** `NSAppTransportSecurity` → `NSAllowsLocalNetworking = YES`, plus `NSExceptionDomains` → `"100.64.0.0/10"` → `NSExceptionAllowsInsecureHTTPLoads = YES`. CIDR is supported from iOS 17 ([NSExceptionDomains doc](https://developer.apple.com/documentation/bundleresources/information-property-list/nsapptransportsecurity/nsexceptiondomains)).
- **Gotcha:** on iOS 10 and later, if any other global key is set, "ATS ignores the `NSAllowsArbitraryLoads` value". So `NSAllowsArbitraryLoads` together with `NSAllowsLocalNetworking` does **not** allow everything ([NSAppTransportSecurity doc](https://developer.apple.com/documentation/bundleresources/information-property-list/nsapptransportsecurity)).
- **ATS scope:** ATS applies only to URLSession and APIs built on it ([Apple forums 747421, 2024-02](https://developer.apple.com/forums/thread/747421)).
- **HTTPS to `*.ts.net`:** Tailscale's Let's Encrypt certificates should need no ATS keys (not individually checked).
- **Local Network privacy** ([TN3179, revised 2026-10-06](https://developer.apple.com/documentation/technotes/tn3179-understanding-local-network-privacy)):
  - A local network is one on a "broadcast-capable network interface … Wi-Fi and Ethernet, but not cellular (WWAN) or VPN". So **Tailscale 100.x traffic does not trigger the prompt, but a 192.168.x LAN IP does.**
  - Add `NSLocalNetworkUsageDescription`. Use `URLSessionConfiguration.waitsForConnectivity` or retry logic, because the system may deny the first attempt.
  - The Simulator does not enforce local network privacy.

## 6. Streaming in Swift

- `URLSession.bytes(for:delegate:) async throws -> (URLSession.AsyncBytes, URLResponse)` needs **iOS 15.0+**. `AsyncBytes` is iOS 15+, and its `.lines` returns an `AsyncLineSequence` ([bytes doc](https://developer.apple.com/documentation/foundation/urlsession/bytes(for:delegate:)), [AsyncBytes doc](https://developer.apple.com/documentation/foundation/urlsession/asyncbytes)).
- Parse lines starting with `data: ` and stop on `[DONE]`.
- **UNVERIFIED** (community reports): `.lines` drops empty lines, so don't rely on blank-line event delimiters.

## 7. GitHub Actions macOS runners

**Labels and default Xcode** ([runner-images README](https://raw.githubusercontent.com/actions/runner-images/main/README.md), image versions 20261123):

| Label | Image | Default Xcode | Other Xcodes |
|---|---|---|---|
| `macos-latest` = `macos-26` | arm64, macOS 26.7.2 | **26.6** | 26.0.1–26.5 |
| `macos-15` | arm64 | **16.4** | — |
| **`xcode-27`** (or `xcode-27-xlarge`) | arm64, macOS 27.0.1 | **27.1** | 27.0, 27.2 |

- Intel images use `macos-26-intel` and `macos-15-intel`.
- Changelog posts exist for "macOS 26 GA" (2026-02-26) and "Xcode 27 runner image GA" (2026-10-16); I saw their titles only.
- **Build command:** `xcodebuild -project App.xcodeproj -scheme App -sdk iphonesimulator -configuration Debug CODE_SIGNING_ALLOWED=NO build`. For a sideloadable `.ipa`, use `-sdk iphoneos` instead. Apple's build-settings reference does not document `CODE_SIGNING_ALLOWED` (common practice).
- **Billing** ([GitHub docs](https://docs.github.com/en/billing/concepts/product-billing/github-actions), fetched 2026-12-04):
  - GitHub Free includes **$12 USD/month** of compute, "expressed as a monetary amount, not a fixed number of minutes".
  - Linux 2-core is $0.006/min, so $12 ≈ 2,000 Linux minutes. macOS is $0.062/min, about **10x**, so roughly **193 macOS minutes**.
  - Standard runners in **public repos are free**.
  - "If your account does not have a valid payment method on file, usage is blocked once you consume the included compute usage", so there is no charge.
  - Storage: 500 MB artifacts and 10 GB cache per repo.

**Research limits:** the session's web-fetch budget ran out partway through. Apple forum threads, github.blog and docs.github.com were blocked for direct download. Claims taken from search titles only are marked as such.