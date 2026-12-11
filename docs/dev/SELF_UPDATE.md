# Self-update: how Architect updates itself (and the recipe for other apps)

The rule for every app in this family: once installed from GitHub, it updates itself by checking
its repository for new releases. This page describes Architect's implementation and is written so the
same design can be copied into any other desktop app that is released through GitHub.

## The parts

| Part | Where | What it does |
|---|---|---|
| Releases | `.github/workflows/ci.yml` (job `release`) | Each version is a GitHub release `v<version>` with `Architect-Setup-v<version>.exe`, the portable zip, `Architect-v<version>-macOS.dmg` (to install), `Architect-v<version>-macOS.zip` (to update) and `SHA256SUMS.txt`. Published only when every test, the real-installer check and the iPhone build pass. |
| Updater | `architect/selfupdate.py` (`AppUpdater`) | Check, download, verify, start Setup (Mac: the update helper), read the result at the next start, go back. No UI, no settings: plain methods and a small status dict. Each kind of computer takes its own file (`installer_name`). |
| Policy | `architect/app.py` (`_app_update_round`; llama.cpp: `_engine_update_round`) | When to look (90 s after start, then every 6 h), when to install (mode `auto`, downloaded, Architect quiet for 10 min). |
| Installer | `packaging/installer.iss` | `/RELAUNCH=window|tray` starts Architect again after a silent install; `DeinitializeSetup` starts the old Architect again when Setup stopped it but failed before the new files were in. |
| API | `architect/gateway/server.py` | `GET /api/app-update`, `POST …/check|install|rollback|skip` (installing is PC-only). |
| UI | `architect/web/assets/ui/settings.js` (About → Updates), `ui/updates.js` | Version, what's new (release notes), Check now, mode, Install, Go back; one-time notices; reload of an open page once the PC runs another version. |
| iPhone | `ios/Architect/Networking/Models.swift` (`AppUpdateStatus`) | Says what is coming; never installs. |

## The flow

1. **Check**: `GET https://api.github.com/repos/<owner>/<repo>/releases?per_page=20` with
   `If-None-Match` (an unchanged answer is a free `304`). Use the newest release that is not a
   draft or pre-release and whose tag parses as `v<major>.<minor>.<patch>`; compare as numbers.
   A list (not `/releases/latest`) survives a stray release with an odd tag.
2. **Download** to `<data>/updates/` with HTTP `Range` resume. Only from `github.com` /
   `*.githubusercontent.com` over HTTPS (also after redirects).
3. **Verify** three ways: the size GitHub lists, the SHA-256 in the release's `SHA256SUMS.txt`, and
   GitHub's own `digest` for the asset when it has one. Delete anything that doesn't match. Check
   the hash once more right before running it (the folder is writable by the user).
4. **Install**: write `update.json` `pending = {from, to, at, kind}`, start Setup detached
   (`DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB`) with
   `/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP- /NOCANCEL /LOG=… /RELAUNCH=…`. Setup closes the
   app itself (it already did for manual upgrades), replaces the files, and starts the app again.
   The app does not quit by itself first: if Setup can't start, the app keeps running.
5. **Next start**: `pending.to == running version` → success (keep `updatedFrom` to offer going
   back); otherwise, after a grace period, report that the update didn't finish.
6. **Go back**: fetch `releases/tags/v<updatedFrom>`, install it the same way, and add the version
   being left to `skipped` so automatic mode doesn't reinstall it.

### On a Mac (0.2)

There is no Setup: the zipped Architect.app is the update, and `MAC_HELPER` (a short /bin/sh
script, run with `sh -c` so no script file sits in a writable folder) does what Setup does:

1. Architect starts it in a session of its own (`start_new_session`: it outlives Architect, also
   when a LaunchAgent started Architect), then quits by itself a second later (`quit_app`).
2. The helper waits until Architect's process is gone (at most 2 minutes; otherwise it changes
   nothing), unpacks the zip with `ditto` into a hidden folder next to Architect.app (same disk,
   so the moves below are renames), and checks that it holds `Architect.app/Contents/MacOS/Architect`.
3. It moves the old app aside, moves the new one in place, deletes the old one, and opens
   Architect (`open … --args --no-window` for `relaunch=tray`). If the new one can't be put in
   place, the old one goes back and is opened again.
4. Its log, `update-install.log`, ends with `Log closed.` (as Inno Setup's does), so the next
   start reads the result as on Windows.

The app is signed ad hoc (not notarized), and files Architect downloads itself carry no
quarantine mark, so macOS doesn't ask again after an update. An Architect.app that runs from
the disk image, from App Translocation (a download that wasn't moved to Applications yet), or
from a folder the account may not change, doesn't install updates and says why
(`install_problem`).

## llama.cpp updates itself too (0.2.1)

`App._engine_update_round` (every minute, next to `_app_update_round`) keeps Architect's own
llama.cpp current with the setting `engineAutoUpdate` (on by default; needs `checkUpdates`, the
daily look):

* Due once the installed build is a week old (`engine.installedAt`) and the daily look knows a
  newer one; never for a llama-server chosen by hand (`engineBackend` `custom`, `--server`).
* Waits until Architect has been quiet for 10 minutes, then installs the newest build that has
  been out for a day (`engine.settled_release` over the 40 newest releases): a nightly with a
  problem is usually followed by a fixed one within hours. The build type last chosen by hand
  (`engine.choice`) is kept; otherwise "auto" picks one again.
* The download happens with the old build still running. If Architect got busy meanwhile, the
  switch (a restart of llama.cpp) waits an hour; the downloaded build is reused.
* After the switch, a llama.cpp that doesn't start (`Supervisor.start` fails its health check)
  is replaced by the build from before (kept by `prune`), deleted, remembered in
  `engine.autoFailed` (not installed automatically again), and the next try waits a week
  (`engine.autoNextTry`). `EngineStatus.message` says what happened.
* A model that was in use is loaded again, unless it runs across machines: those first get the
  same build by themselves (the machines page shows them "getting llama.cpp b… to match").

## Rules worth keeping in any app

* Only an installed copy installs updates. From source or a portable copy, only tell.
* Never install while the user is in the middle of something; "quiet for N minutes" is measured,
  not guessed. A click on "Install" is the only way to install at a busy moment.
* User data lives outside the program folder, so an update can't touch it.
* Every failure is a sentence in the UI and a line in the log, never a crash or a silent stop.
* Automatic checks can be switched off with an environment variable
  (`ARCHITECT_NO_SELF_UPDATE=1`) for test machines; CI's real-installer check runs the self-update
  path (`/RELAUNCH=tray`) on Windows before every release.
* The first self-updating version has to be installed by hand once; say so in its release notes.

## Testing

* `tests/test_selfupdate.py`: a stand-in GitHub on 127.0.0.1 (ETag, Range, a dropped connection,
  bad checksums, missing files, other hosts), Setup replaced by a recorder, the app's loop with a
  fake clock. The Mac helper runs for real in /bin/sh with stand-ins for `ditto` and `open`: it
  puts the new app in place, leaves the old one when the zip is unusable, and waits for
  Architect to quit.
* `tests/test_packaging.py`: the installer script's `[Run]` entries; the real-installer check with
  a fake Windows.
* `tools/e2e_real.py --installer`: on the Windows CI runner, a real silent Setup with
  `/RELAUNCH=tray` closes a running Architect and starts it again; `run()` asks GitHub for real
  through `POST /api/app-update/check`.
* `tools/ui_preview.py`: the About page with an update available, downloading, installing, done.
