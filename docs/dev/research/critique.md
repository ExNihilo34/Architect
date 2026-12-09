# Research notes: critique (2026-12-04)

# Skeptical review of the six research reports (checked 2026-12-04)

I checked these against llama.cpp `master` source (`raw.githubusercontent.com`), direct `releases/download` URLs, Tailscale docs, firt.dev, the Hugging Face tree API, and other web sources. `api.github.com` and the `gh` CLI were blocked in this session, so I verified release assets with direct `github.com/.../releases/download` requests instead of the API.

## 1. Contradictions
1. **Turning thinking off.** The models report says to use `--chat-template-kwargs '{"enable_thinking":false}'`. The server report says this is deprecated in favour of `--reasoning off`. The code confirms the deprecation: `arg.cpp:3608` logs a warning when `enable_thinking` is set that way.
2. **`-hf` default quant.** One report says "Q4_K_M, otherwise first file"; the other says "Q4_K_M then Q8_0". The code (`download.cpp:777-795`) tries Q4_K_M, then Q8_0, then the first file.
3. **Shape of `status` in `GET /models`.** The server report shows an object (`status.value`). A third-party guide shows a plain string. The code uses an object in `GET /models` and a plain string in the SSE `model_status` event (`data.status`).
4. **Default port.** It is now 9931, but the HF blog, the glukhov guide and the Docker image all use 8080.
5. **Release history.** The Windows-releases report says semver releases started with v1.0.0, yet it also saw v0.7.0 (2026-10-15) returned as "latest", and macdigest dates the port change to "0.7.0".
6. **Tailscale.**
   - Funnel default: kb/1312 says "enabled by default"; kb/1223 says disabled.
   - Admin rights: kb/1242 says "run from an Administrator console" with no qualifier. serve.md says admin is needed only to serve a file or directory.
7. **Which binary to launch.** One report says `llama-server.exe` is a stub plus `llama-server-impl.dll`. The models report and the main README use a unified `llama serve`. The README confirms both `llama serve` and `llama cli` exist.
8. **`-fitp/--fit-print` is not a llama-server flag.** `arg.cpp` limits it to `llama-fit-params`, and its env var is `LLAMA_ARG_FIT_ESTIMATE`.
9. **OpenVINO asset name.** The report says `openvino-2026.4.1` (b12939). Master's `release-publish.yml` already says `openvino-2026.5`.

## 2. Stale, guessed or unsourced claims (do not rely on these without a fallback)
- **GPU/VRAM detection.** These are all unverified: nvidia-smi `nounits` giving MiB, the future of `driver_version`, the undocumented registry value `qwMemorySize`, and the DXGI calls through COM. Use `llama-server --list-devices` output as the primary source.
- **CUDA 13.5 driver branch.** Unknown. Rocm minimum driver is also unknown.
- **`tailscale serve status --json` and `status --json`.**
  - The key names are inferred; the docs say the format is "subject to change".
  - "Empty `CertDomains` means HTTPS is off" is a guess.
- **iOS.** These remain unverified:
  - the iOS 17 ATS rule for IP literals;
  - the TN3179 claim that VPN traffic doesn't count as local network;
  - whether an `http://` Home Screen app opens standalone;
  - `AsyncBytes.lines` dropping blank lines.
- **`--api-prefix` with `--api-key`.** The list of paths that skip the key check contains literal, un-prefixed paths only (`/health`, `/v1/health`, `/`, UI assets; `server-http.cpp:338-354`). So with a prefix, health and UI assets probably need the key too. Avoid `--api-prefix`.
- **Clean shutdown.** The CTRL_BREAK handler exists (`server.cpp:355`). My own reasoning, not tested: a `-H windowsgui` parent with a `CREATE_NO_WINDOW` child shares no console, so `GenerateConsoleCtrlEvent` will probably fail. Fall back to `TerminateProcess` or closing the job object.
- **Post-June-2026 versions not checked by me:** iOS 27, Xcode 27, the `xcode-27` runner label, Go 1.27 `SysProcAttr.Jobs`, x/sys v0.50.0, fyne systray v1.12.2. Verify each before pinning it.
- **`POST /models/load` returns before the model is loaded.** Poll `/models` or subscribe to `/models/sse`.
- **Context size.** With `-c 0` plus fit, the context is silently reduced. Read the real `n_ctx` from `/props`.
- **SSE with an API key.** Browsers' `EventSource` cannot send `Authorization` headers, so with `--api-key` the web app must read `/models/sse` with `fetch` streaming.

## 3. Verification results

### CONFIRMED
- **Router endpoints** (`server.cpp:180-181, 560-564`):
  - `GET /models`, `GET /v1/models`, `POST /models`, `POST /models/load`, `POST /models/unload`, `GET /models/sse`, `DELETE /models`.
  - Load returns `{"success":true}` immediately. Errors are "model is not found" and "model is already running".
  - `status` is `{value, args, preset?, failed?, exit_code?}`. `value` is one of downloading | incomplete | downloaded | unloaded | loading | loaded | sleeping, with "unknown" as the default case.
- **Port and host:** port 9931 and host `127.0.0.1` (`common.h:653,675`; README HEAD; Debian `llama.cpp-tools` 1.1.0 man page).
- **`--fit`:**
  - On by default; `-fitt` default 1024 MiB; `-fitc` default 4096.
  - The `fit.h` comment is verbatim: only parameters still at default values are changed, and context only when it equals 0.
  - `--split-mode tensor` is rejected (`fit.cpp:269`).
- **Load flags:** `--no-mmap` is gone (no match in `arg.cpp`); `-lm/--load-mode` defaults to `auto`.
- **API key:** `/health` and `/v1/health` skip it; clients may send `Authorization: Bearer` or `X-Api-Key`.
- **Windows assets for b12939** (direct `releases/download` requests returned 302):
  - Found: `llama-b12939-bin-win-cuda-13.5-x64.zip`, `…-cuda-12.4-x64.zip`, `cudart-llama-bin-win-cuda-13.5-x64.zip` (no build number in the name), `…-rocm-10.0-x64.zip`, `…-openvino-2026.4.1-x64.zip`, `…-cpu-x64.zip`.
  - The Windows CUDA matrix is 12.4 and 13.5 (`release.yml:1222-1228`).
  - v1.1.0's `nightly-tag.txt` contains `b12774`.
  - `winget.yml` picks the first release with a `win-vulkan` asset.
- **`tailscale serve`:**
  - Usage is `tailscale serve [flags] <target>`; a bare port works as the target; `--bg` survives reboots; `off` turns one rule off and `reset` clears all.
  - "only `http://127.0.0.1` is supported for proxies".
  - Admin is needed only to serve a file or directory; "Forwarding a port does not require root."
- **iOS Home Screen apps** (firt.dev, updated 2026-10-13):
  - Storage is not shared with Safari.
  - Login cookies are copied into the installed app at install time (since 17.2).
  - Since iOS 26, sites added to the Home Screen open as web apps by default.
- **Hugging Face repos:**
  - `unsloth/gemma-4-12b-it-GGUF` exists with lowercase file names and the byte sizes the report gave.
  - `unsloth/Qwen3.8-27B-GGUF` and `unsloth/Qwen3.6-35B-A3B-GGUF` exist.
- **Shutdown signals:** `CTRL_C_EVENT` and `CTRL_BREAK_EVENT` are handled (`server.cpp:355`).

### REFUTED or CORRECTED
- **`/releases/latest`:** it is not v0.7.0. `github.com/ggml-org/llama.cpp/releases/latest` now redirects to **v1.1.0**, which has no binaries.
- **Old HIP asset name:** `…-bin-win-hip-radeon-x64.zip` returns **404**. The current name is `rocm-10.0`.
- **OpenVINO version is not stable:** master already uses 2026.5.
- **Qwen3.8 quant list:** it does have plain `Q4_0`, `Q4_1` and `Q8_0` files besides the `UD-` ones. `:Q4_K_M` resolves to `UD-Q4_K_M`.
- **`-fitp`** is not a server flag.
- **`enable_thinking` on the command line** is deprecated; use `--reasoning off`. Per request, `chat_template_kwargs` still works.

### STILL UNCERTAIN, with recommended defensive design
- **Port:** always pass `--port` and `--host 127.0.0.1` explicitly, and never assume 8080 or 9931.
- **Finding binaries:**
  - Read the latest tag from `https://github.com/ggml-org/llama.cpp/releases/latest/download/nightly-tag.txt`. This is a redirect, not an API call, so it does not use the 60/hour rate limit.
  - Build asset names with the regex `^llama-b\d+-bin-win-(cpu|vulkan|cuda|rocm|sycl|openvino|opencl-adreno)(-[\d.]+)?-(x64|arm64)\.zip$`, then HEAD-check each one.
  - Use the API listing only as a fallback, with ETag caching.
- **Backend choice:** after extracting, run `--list-devices`. If no CUDA device shows up, fall back from cuda-13.5 to cuda-12.4, then Vulkan, then CPU.
- **Launch command:** probe `llama-server.exe` first, then `llama.exe serve`.
- **Parsing router JSON:** accept `status` as either an object or a string, and treat unknown values as "not ready".
- **Tailscale:**
  - Run serve as a normal user first; if it fails with a permission error, offer to elevate.
  - Parse `--json` output loosely and fall back to the text output.
  - After setup, check `tailscale funnel status`. Never call `tailscale funnel`.
- **Hugging Face:** resolve file names at run time through `/api/models/{repo}/tree/main`. Do not trust the reports' file names for bartowski, lmstudio-community or ggml-org repos.
- **iOS:** use only HTTPS `*.ts.net` URLs, which avoids the open ATS and local-network questions. Give the Home Screen app its own API-key entry screen, because it does not share Safari's storage.

Sources:
- [llama.cpp server README (HEAD)](https://raw.githubusercontent.com/ggml-org/llama.cpp/HEAD/tools/server/README.md)
- [Debian llama-server man page](https://manpages.debian.org/unstable/llama.cpp-tools/llama-server.1.en.html)
- [HF blog: model management](https://huggingface.co/blog/ggml-org/model-management-in-llamacpp)
- [glukhov: unloading router models](https://glukhov.org/llm-hosting/llama-cpp/unload-llama-cpp-router-models/)
- [Tailscale kb/1242](https://tailscale.com/kb/1242/tailscale-serve)
- [Tailscale serve.md](https://tailscale.com/docs/reference/tailscale-cli/serve.md)
- [firt.dev iOS PWA notes](https://firt.dev/notes/pwa-ios/)
- [WebKit bug 181849](https://bugs.webkit.org/show_bug.cgi?id=181849)
- [HF tree API: gemma-4-12b-it-GGUF](https://huggingface.co/api/models/unsloth/gemma-4-12b-it-GGUF/tree/main)
- [HF tree API: Qwen3.8-27B-GGUF](https://huggingface.co/api/models/unsloth/Qwen3.8-27B-GGUF/tree/main)
- [HF: Qwen3.6-35B-A3B-GGUF](https://huggingface.co/unsloth/Qwen3.6-35B-A3B-GGUF/tree/main)
- [knightli: b9196 Windows builds](https://knightli.com/en/2026/05/18/llama-cpp-windows-cuda-vulkan-gguf/)
- llama.cpp master source files: `server.cpp`, `server-http.cpp`, `server-models.cpp`, `server-models.h`, `common/{common.h, arg.cpp, fit.h, fit.cpp, download.cpp}`, and `.github/workflows/{release, release-publish, make-release, winget}.yml`

Copies of the source files I grepped are in `/tmp/claude-0/-home-user/244e6229-05a6-5179-a902-b548ea26c210/scratchpad/verify/`.