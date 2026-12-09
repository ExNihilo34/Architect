# Research notes: models-windows (2026-12-04)

## Topic A: Hugging Face GGUF repositories (checked 2026-12-04)

WebFetch hit its shared rate limit partway through. Byte sizes come from `/api/models/.../tree/main` where I could fetch it. Otherwise sizes are the GB figures shown on the HF page.

### Gemma 4 12B instruction-tuned (`google/gemma-4-12B-it`, released about 2026-06-04)
- **Unsloth repo:** `unsloth/gemma-4-12b-it-GGUF`. File names are lowercase: `gemma-4-12b-it-<QUANT>.gguf`.
  - `Q4_K_M`: 7,121,861,440 B
  - `UD-Q4_K_XL`: 7,366,423,360 B
  - `Q5_K_M`: 8,413,576,000 B
  - `Q6_K`: 9,786,022,720 B
  - `Q8_0`: 12,669,647,680 B
  - `BF16`: 23,832,066,656 B
- **Vision/audio:** yes. Files are `mmproj-BF16.gguf` (175,115,840 B), `mmproj-F16.gguf` (175,115,840 B) and `mmproj-F32.gguf`.
- **Other files:** `mtp-gemma-4-12b-it.gguf` (multi-token-prediction draft, 465 MB), an `MTP/` folder and `imatrix_unsloth.gguf_file`. These are not model files.
  - Source: https://huggingface.co/api/models/unsloth/gemma-4-12b-it-GGUF/tree/main
- **Context:** 256K (262,144) native.
- **Inputs:** text, image, audio (30 s max) and video (60 s at 1 fps).
- **Sampling:** temperature 1.0, top_p 0.95, top_k 64. min_p is not stated (UNVERIFIED).
- **Thinking:** on by default. Disable with `--chat-template-kwargs '{"enable_thinking":false}'`. Even with thinking off, the 12B still emits an empty thought block.
- **Example command:** `llama-server -hf unsloth/gemma-4-12b-it-GGUF:UD-Q4_K_XL --jinja`. The mmproj downloads automatically with `-hf`; `--no-mmproj` disables it.
  - Sources: https://huggingface.co/unsloth/gemma-4-12b-it-GGUF (card, "Jun 9 update"), https://huggingface.co/unsloth/gemma-4-12B-it, https://unsloth.ai/docs/models/gemma-4.md (undated; updates listed Jun 2–9)
- **Other repos found:**
  - QAT build: `unsloth/gemma-4-12B-it-qat-GGUF`.
  - `bartowski/gemma-4-12B-it-GGUF` and `lmstudio-community/gemma-4-12B-it-GGUF` exist (search listing). Their file names are UNVERIFIED.
  - No `ggml-org` 12B repo was found (UNVERIFIED).

### Qwen3.8 27B dense (`Qwen/Qwen3.8-27B`, released 2026-08-14)
Source: https://raw.githubusercontent.com/QwenLM/Qwen3.8/main/README.md
- **Unsloth repo:** `unsloth/Qwen3.8-27B-GGUF`. It has no plain `Q4_K_M`, `Q5_K_M` or `Q6_K`, only `UD-` versions:
  - `Qwen3.8-27B-UD-Q4_K_M.gguf`: 16,564,259,744 B
  - `Qwen3.8-27B-UD-Q4_K_XL.gguf`: 17,659,407,264 B
  - `Qwen3.8-27B-UD-Q5_K_M.gguf`: 19,870,878,624 B
  - `Qwen3.8-27B-UD-Q6_K.gguf`: 21,980,441,504 B
  - `Qwen3.8-27B-Q8_0.gguf`: 29,047,086,048 B
- **Vision:** `mmproj-BF16.gguf` (931,146,432 B) and `mmproj-F16.gguf` (927,607,488 B).
- **Other folders:** `BF16/` and `MTP/`.
  - Source: https://huggingface.co/api/models/unsloth/Qwen3.8-27B-GGUF/tree/main (card mentions a "Nov 11 update")
- **Bartowski repo:** `bartowski/Qwen3.8-27B-GGUF`.
  - `Qwen3.8-27B-Q4_K_M.gguf`: 17.44 GB
  - `Qwen3.8-27B-Q5_K_M.gguf`: 20.92 GB
  - `Qwen3.8-27B-Q6_K.gguf`: 23.86 GB
  - `Qwen3.8-27B-Q8_0.gguf`: 29.12 GB
  - mmproj files: `mmproj-Qwen3.8-27B-f16.gguf` and `mmproj-Qwen3.8-27B-bf16.gguf`
  - Quantized with llama.cpp b10896; files re-uploaded 2026-11-09. Source: https://huggingface.co/bartowski/Qwen3.8-27B-GGUF
- **Context:** 262,144 native, up to 1M with YaRN. Architecture alternates Gated DeltaNet and full-attention layers, with built-in vision and MTP.
- **Sampling, thinking mode (default):** temperature 1.0, top_p 0.95, top_k 20, min_p 0, presence_penalty 0.
- **Sampling, non-thinking mode:** temperature 0.7, top_p 0.8, top_k 20, min_p 0, presence_penalty 1.5.
- **Thinking off:** `chat_template_kwargs: {"enable_thinking": false}`.
  - Source: https://huggingface.co/Qwen/Qwen3.8-27B (citation dated Aug 2026)

### Qwen3.6 35B-A3B MoE (released 2026-04-16 per llm-stats.com / gigazine)
- **Unsloth repo:** `unsloth/Qwen3.6-35B-A3B-GGUF`. Again only `UD-` names below Q8_0:
  - `Qwen3.6-35B-A3B-UD-Q4_K_M.gguf`: 22.1 GB
  - `UD-Q4_K_XL`: 22.4 GB
  - `UD-Q5_K_M`: 26.5 GB
  - `UD-Q6_K`: 29.3 GB
  - `Qwen3.6-35B-A3B-Q8_0.gguf`: 36.9 GB
  - `MXFP4_MOE`: 21.7 GB
- **Vision:** `mmproj-BF16.gguf` (903 MB), `mmproj-F16.gguf` (899 MB) and `mmproj-F32.gguf`.
- **Split BF16:** `BF16/Qwen3.6-35B-A3B-BF16-00001-of-00002.gguf` (49,913,715,424 B) and `-00002-of-00002.gguf` (19,462,922,752 B).
  - Sources: https://huggingface.co/unsloth/Qwen3.6-35B-A3B-GGUF/tree/main, https://huggingface.co/api/models/unsloth/Qwen3.6-35B-A3B-GGUF/tree/main/BF16
- **Other repos:** `ggml-org/Qwen3.6-35B-A3B-GGUF`, `lmstudio-community/Qwen3.6-35B-A3B-GGUF`, and an MTP variant `unsloth/Qwen3.6-35B-A3B-MTP-GGUF`. File lists are UNVERIFIED.
- **Context:** 262,144 native, up to about 1,010,000 with YaRN.
- **Sampling, thinking mode (default), general:** temperature 1.0, top_p 0.95, top_k 20, min_p 0, presence_penalty 1.5.
- **Sampling, thinking mode, precise coding:** temperature 0.6, top_p 0.95, top_k 20, presence_penalty 0.
- **Sampling, non-thinking:** temperature 0.7, top_p 0.8, top_k 20, min_p 0, presence_penalty 1.5.
  - Source: Unsloth card above (no date on page). Note that `-hf` cards now show a unified binary, `llama serve -hf …` and `llama cli`, installable with `winget install llama.cpp` (llama.cpp README, master, 2026-12-04).

### Small models for weak hardware
There are no official Qwen3.8 small models; the README lists only 27B and 2.4T-A95B. `empero-ai/Qwen3.8-4B` and `-9B` are community uploads (UNVERIFIED). The newest official small Qwen models are Qwen3.5-0.8B, 2B, 4B and 9B, released 2026-03-02 (Qwen3.8 README news section).

| Model / repo | Q4_K_M | UD-Q4_K_XL | Q5_K_M | Q6_K | Q8_0 | mmproj-F16 |
|---|---|---|---|---|---|---|
| `unsloth/Qwen3.5-4B-GGUF` (`Qwen3.5-4B-*.gguf`) | 2,740,937,888 | 2,912,109,728 | 3,143,656,608 | 3,525,956,768 | 4,482,403,488 | 672,423,616 |
| `unsloth/Qwen3.5-9B-GGUF` (`Qwen3.5-9B-*.gguf`) | 5,680,522,464 | 5,966,095,584 | 6,577,841,376 | 7,458,301,152 | 9,527,502,048 | 918,166,080 |
| `unsloth/gemma-4-E4B-it-GGUF` (`gemma-4-E4B-it-*.gguf`, note uppercase E4B) | 4,977,171,584 | 5,126,306,944 | 5,481,798,784 | 7,074,929,792 | 8,192,953,472 | 990,372,672 |

Sizes are in bytes. Sources: `/api/models/{repo}/tree/main` for each repo, fetched 2026-12-04.

- **Qwen3.5 small models:** 256K context, thinking off by default.
  - Enable thinking with `--chat-template-kwargs '{"enable_thinking":true}'`.
  - Non-thinking sampling: temperature 0.7, top_p 0.8, top_k 20, min_p 0, presence_penalty 1.5.
  - Thinking sampling: temperature 1.0, top_p 0.95, top_k 20, presence_penalty 1.5.
  - Source: https://unsloth.ai/docs/models/qwen3.5.md (undated; updates listed Mar 5 and Mar 17)
- **Gemma 4 E4B:** 128K context; text, image and audio input; sampling temperature 1.0, top_p 0.95, top_k 64. Source: unsloth.ai/docs/models/gemma-4.md

### Hugging Face HTTP endpoints
- **List files:** `GET https://huggingface.co/api/models/{repo}/tree/main`, optionally `/tree/main/{subdir}` or `?recursive=true`. llama.cpp uses `/tree/{commit}?recursive=true` and `/api/models/{repo}/refs`.
  - Entry fields: `type` ("file" or "directory"), `oid`, `size`, `path`, `xetHash`, `lfs{oid,size,pointerSize}`.
  - Results are paged at 1000 entries using a GitHub-style `Link` header.
  - Sources: observed API output; huggingface_hub `hf_api.py` (main, 2026-12-04); llama.cpp `common/hf-cache.cpp` (master, 2026-12-04).
- **Repo metadata:** `GET /api/models/{repo}?blobs=true` returns `siblings[]` with `rfilename`, `blobId`, `size` and `lfs{sha256,size,pointerSize}`. The Python client sends `blobs=True` when `files_metadata` is requested. Source: huggingface_hub `hf_api.py`.
- **Download:** `GET https://huggingface.co/{repo}/resolve/main/{path}`.
  - For LFS/Xet files the response redirects to a CDN.
  - Response headers include `X-Linked-Size`, `X-Linked-Etag` and `X-Repo-Commit`. Source: huggingface_hub `constants.py`.
  - Send `Authorization: Bearer <token>` for gated repos.
- **Resuming downloads:** HTTP Range works.
  - llama.cpp sends a HEAD request, checks that `Accept-Ranges` is not `none`, then sends `Range: bytes=N-`.
  - It writes partial data to `<file>.downloadInProgress` and stores an `.etag` sidecar file.
  - huggingface_hub handles a 200 reply to a Range request (some CDNs ignore Range) by truncating and starting over. The client should do the same.
  - huggingface_hub notes that files over 50 GB are not available through plain HTTP (`MAX_HTTP_DOWNLOAD_SIZE`).
  - Sources: llama.cpp `common/download.cpp`, huggingface_hub `file_download.py` and `constants.py` (all fetched 2026-12-04).
- **Split file naming:** `<prefix>-%05d-of-%05d.gguf`, for example `X-00001-of-00003.gguf`.
  - Pass only shard 1 to `-m`; llama.cpp loads the rest.
  - With `-hf`, the default tag is `Q4_K_M`, then `Q8_0`. Tags match as a whole token, case-insensitively, with the regex `(^|[-./])TAG[.-]`. So `:Q4_K_M` also matches `…-UD-Q4_K_M.gguf`.
  - mmproj and MTP files are picked up automatically.
  - Sources: llama.cpp `src/llama.cpp` and `common/download.cpp` (master).

## Topic B: Unsigned single Go .exe on Windows

### 1. Starting at login
- **Run key:** `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`, value name to a command line of at most 260 characters. No admin rights are needed. Microsoft says the system "may choose to delay the execution of programs in the Run key and in the Startup group" and gives no timing guarantee. A program started from the key should not write to the key while it runs. Source: https://learn.microsoft.com/windows/win32/setupapi/run-and-runonce-registry-keys (ms.date 2024-07-19)
- **Startup delay tweak (undocumented):** create `HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\Serialize` with DWORD `StartupDelayInMSec`=0, plus DWORD `WaitForIdleState`=0 on 24H2 and later. This setting is per user and affects every startup app, so the app should not set it silently. Source: https://www.windowslatest.com/2026/11/13/your-pc-isnt-slow-to-start-windows-11-is-quietly-holding-your-apps-back-on-purpose-and-one-tweak-cut-a-users-wait-from-2-5-minutes-to-30-seconds/ (2026-11-13)
- **Task Scheduler:** `schtasks /create /sc ONLOGON /tn … /tr … /rl LIMITED [/delay mmmm:ss]`. The docs say ONLOGON with no `/ru` means "any user logs on". Source: https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/schtasks-create (ms.date 2023-10-10)
  - UNVERIFIED: that logon tasks skip the Explorer startup delay, and that creating a logon task as a standard user needs an XML task with `LogonTrigger/UserId` set to the current user.
- **Settings > Apps > Startup toggle:** stored at `HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run` as a 12-byte REG_BINARY under the same value name as the Run entry. First byte `0x02` (or the value missing) means enabled; `0x03…` means disabled.
  - Electron's login-item code reads it this way. It deletes the value to enable and writes `03 00…` to disable. Source: https://github.com/electron/electron/blob/main/shell/browser/browser_win.cc (main, 2026-12-04)
  - The app should read this key to show the real state and should not override a disable the user chose in Windows.
  - The Run32 and StartupFolder subkeys are UNVERIFIED.
- **Recommendation:** use the HKCU Run key with a quoted exe path plus something like `--autostart`.

### 2. SmartScreen, Mark-of-the-Web and Defender
- **SmartScreen:** checks publisher reputation and file-hash reputation.
  - An unsigned or self-signed file shows "Windows protected your PC" and needs "Run anyway". Enterprise policy can block that option.
  - Each unsigned version starts with zero reputation. Building it takes "several weeks and hundreds of clean installs". There is no submission process for consumers.
  - EV certificates no longer bypass SmartScreen. Microsoft recommends Artifact Signing (formerly Trusted Signing), about $10/month.
  - Smart App Control on Windows 11 "will block execution of unsigned files unless the file has a positive reputation" and applies to all executables, not only downloaded ones.
  - Admins can submit files at https://www.microsoft.com/en-us/wdsi/filesubmission.
  - Source: https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/smartscreen-reputation (ms.date 2026-05-04)
- **Mark-of-the-Web:** browsers write a `Zone.Identifier` alternate data stream (`[ZoneTransfer] ZoneId=3`) that triggers the SmartScreen check. A file the app downloads itself with net/http (for example a llama.cpp zip) gets no MotW unless the app writes one. Users can clear it with `Unblock-File` or Properties > Unblock. Source: https://isc.sans.edu/diary/31732 (2025-03-03; search listing only, UNVERIFIED in detail)
- **Defender false positives:** the Go FAQ calls them "a common occurrence, especially on Windows… almost always a false positive" and says to report them to the vendor. Source: https://go.dev/doc/faq#virus (fetched 2026-12-04)
  - Community advice (UNVERIFIED): don't use UPX or garble, embed version info and a manifest, build with `-trimpath`, sign builds, and submit each release to WDSI.
  - Stripping with `-s -w` has been linked to more detections. Source: golang-nuts thread "Virus detection issues on Windows/386 binaries built with -ldflags -s -w" (title only).
  - This app combines a hidden child process, a Run key entry and exe downloads, which matches common heuristics.

### 3. System tray library (no cgo)
- **`fyne.io/systray` v1.12.2 (2026-06-09) is the recommended choice.**
  - On Windows it is pure Go, using `golang.org/x/sys/windows`; only darwin uses cgo. The README's "requires cgo" note is generic. It is the GTK-free fork of getlantern/systray.
  - **Threading:** `init()` calls `runtime.LockOSThread()`. Call `systray.Run(onReady, onExit func())` from `main()`; it blocks until `Quit()`. `onReady` runs on its own goroutine. Other methods "may be called from any Goroutine".
  - Alternative entry points: `RunWithExternalLoop(onReady, onExit) (start, end func())` and `Register(onReady, onExit)`.
  - **Icon:** `SetIcon(iconBytes []byte)` expects ".ico for windows". It writes the bytes to `%TEMP%\systray_temp_icon_<md5>`. `SetIconFromFilePath(path) error` also exists.
  - **Tray-level calls:** `SetTooltip(string)`, `SetTitle(string)`.
  - **Menus:** `AddMenuItem(title, tooltip string) *MenuItem`, `AddMenuItemCheckbox(title, tooltip string, checked bool)`, `AddSeparator()`.
  - **Submenus:** `(*MenuItem).AddSubMenuItem(title, tooltip)` and `AddSubMenuItemCheckbox(title, tooltip, checked)`.
  - **Item methods:** `Check`, `Uncheck`, `Checked() bool`, `Enable`, `Disable`, `Hide`, `Show`, `Remove`, `SetTitle`, `SetTooltip`, `SetIcon`, and the `ClickedCh chan struct{}` field.
    - Clicks are sent without blocking, so they are dropped if nobody is receiving.
    - Checkboxes do not toggle themselves; call `Check()` or `Uncheck()` yourself.
  - **Other:** `SetOnTapped(func())` and `SetOnSecondaryTapped(func())` replace the default menu on left or right click. `ResetMenu()` and `Quit()` are available. It re-adds the icon when Explorer restarts (TaskbarCreated).
  - Source: module source from proxy.golang.org
- **`github.com/energye/systray` v1.0.3 (2026-01-31):** a fork with `SetOnClick`, `SetOnDClick` and `SetOnRClick(func(IMenu))`. It uses callbacks via `item.Click(fn)` instead of `ClickedCh`.
- **`github.com/getlantern/systray` v1.2.2 (2023-03-27):** stale, not recommended.

### 4. Killing child processes and hiding their console
- **Job Object API**, from `golang.org/x/sys/windows` v0.50.0 (2026-11-06):
  - `CreateJobObject(jobAttr *SecurityAttributes, name *uint16) (Handle, error)`
  - `SetInformationJobObject(job Handle, class uint32, info uintptr, length uint32) (int, error)`, using `JobObjectExtendedLimitInformation` (=9) and `JOBOBJECT_EXTENDED_LIMIT_INFORMATION{BasicLimitInformation{LimitFlags: JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (0x2000)}}`
  - `AssignProcessToJobObject(job, process Handle) error`
  - `OpenProcess(PROCESS_SET_QUOTA|PROCESS_TERMINATE, false, uint32(cmd.Process.Pid))`
  - Also available: `TerminateJobObject`, `CREATE_NO_WINDOW` (0x08000000), `CREATE_SUSPENDED`, `CREATE_BREAKAWAY_FROM_JOB`
- **How it works:** keep the job handle open for the life of the app. When the app exits or crashes, the handle closes and every process in the job is killed. Grandchildren (for example llama-server router children) inherit the job.
- **Hiding the console:** `cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: windows.CREATE_NO_WINDOW}`. Stdout and stderr pipes still work.
- **Race to be aware of:** Go master (not in go1.27.0, released 2026-08-18) adds `SysProcAttr.Jobs []Handle`, which starts the process directly inside the job. Until that ships, there is a short gap between start and assign. Alternatively, assign the app's own process to the job at startup so every child inherits it.
  - Source: raw `src/syscall/exec_windows.go`, master vs go1.27.0, compared 2026-12-04

### 5. Icon and version info from Linux
- **Tool:** `go install github.com/tc-hib/go-winres@latest` (v0.3.3, 2023-10-13).
  1. `go-winres init` creates `winres/winres.json`, `winres/icon.png` and `winres/icon16.png`.
  2. Edit the JSON: `RT_GROUP_ICON` → `"APP"` → `"0000"` → png or ico; `RT_MANIFEST` → `"#1"` → `"0409"` (for example `"dpi-awareness":"per monitor v2"`); `RT_VERSION` → `"#1"` → `"0000"` → `fixed{file_version,product_version}` and `info{"0409":{CompanyName,FileDescription,ProductName,…}}`.
  3. `go-winres make [--arch amd64] [--product-version=git-tag --file-version=git-tag]` writes `rsrc_windows_amd64.syso`. The default arch is amd64,386. `go build` picks up the `.syso` automatically from the main package directory.
  - `go-winres simply --icon …` works without a JSON file.
  - Source: module README
- **Build command:** `GOOS=windows GOARCH=amd64 go build -trimpath -ldflags "-H windowsgui" -o app.exe .` The `-H windowsgui` flag "writes a 'GUI binary' instead of a 'console binary'" (no console window). Source: `cmd/link/doc.go` (master)
- **Tray icon:** embed a separate `.ico` with `go:embed` for `systray.SetIcon`.