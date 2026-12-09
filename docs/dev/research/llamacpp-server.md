# Research notes: llamacpp-server (2026-12-04)

## llama-server (ggml-org/llama.cpp) as of 2026-12-04

**Baseline:** everything below comes from `master` on 2026-12-04, unless a line says otherwise. The latest release is **b12939**, dated 2026-12-03 (https://github.com/ggml-org/llama.cpp/releases). Main sources:
- README: https://raw.githubusercontent.com/ggml-org/llama.cpp/master/tools/server/README.md (abbreviated below as *README*)
- Server code: https://raw.githubusercontent.com/ggml-org/llama.cpp/master/tools/server/{server.cpp, server-http.cpp, server-models.cpp, server-models.h, server-task.cpp, server-common.cpp, server-chat.cpp, server-schema.cpp}
- Shared code: https://raw.githubusercontent.com/ggml-org/llama.cpp/master/common/{arg.cpp, common.h, common.cpp, hf-cache.cpp, fit.h, fit.cpp, preset.cpp}

"First tag" claims come from checking `raw.githubusercontent.com/ggml-org/llama.cpp/<tag>/...` one tag at a time. Some tags in between returned 404, so a boundary can be off by a few builds.

### Breaking changes to plan for first
| Change | When | Source |
|---|---|---|
| **Default port is now 9931, not 8080.** `common.h` has `int32_t port = 9931`. The Docker image still listens on 8080 inside the container. | PR #30159, merged 2026-10-09, **b11521** (b11500 still had 8080). A warning about the change was added earlier in b10240 (PR #26508, around Aug 2026; exact date UNVERIFIED). | https://github.com/ggml-org/llama.cpp/pull/30159 ; https://prismix.dev/news/994e352fe459 ; https://newreleases.io/project/github/ggml-org/llama.cpp/release/b10240 |
| **`--no-mmap`, `--mmap` and `--mlock` are gone.** Use `-lm/--load-mode {auto,none,mmap,mlock,mmap+mlock,dio}` (default `auto`, env `LLAMA_ARG_LOAD_MODE`). On master, `--no-mmap` fails with `error: invalid argument: --no-mmap`. `--direct-io`/`-dio` are gone too. | `--load-mode` was added between b10050 and b10150. The old flags were deprecated aliases until b10870 and removed by b10875 (around Sept 2026; date UNVERIFIED). | arg.cpp at those tags and at master |
| **`-hf` downloads now go to the Hugging Face hub cache** (`models--user--repo` layout). The old cache was `%LOCALAPPDATA%\llama.cpp`. On first launch the server moves old files over once, and the move was incomplete for split GGUFs. | Between b8490 and b8500 (Mar 2026). Fix PR #21413 landed 2026-04-04. | https://github.com/ggml-org/llama.cpp/issues/21364 ; https://aiproductivity.ai/news/llama-cpp-huggingface-cache-migration/ (2026-03-28) |
| **Web UI renamed.** "webui" became "ui": `--ui`/`--no-ui`, `--ui-config[-file]`, `LLAMA_BUILD_UI`. The old `--webui*` names still work as deprecated aliases. | b9174, PR #23064 (around June 2026; date UNVERIFIED) | https://newreleases.io/project/github/ggml-org/llama.cpp/release/b9174 |
| **UI moved again and is now called "Llama Chat".** Path is `ui/apps/chat`, npm package `@ggml-org/llama-chat`. | b12451, PR #32032 (late Nov 2026; date UNVERIFIED) | https://newreleases.io/project/github/ggml-org/llama.cpp/release/b12451 |
| **`examples/server` became `tools/server`.** | PR #13249, between b5250 and b5280 (May 2025) | https://cdn04132025.gitlink.org.cn/replica/llama.cpp/commit/1d36b3670b285e69e58b9d687c770a2a0a192194 |
| **Speculative-decoding flags removed:** `--draft`, `--draft-max`, `--draft-min`, `--spec-ngram-size-n/m`. They now raise "the argument has been removed". Use `--spec-draft-n-max/-n-min` and `--spec-ngram-*`. | master | README |
| **Deprecated `--chat-template-kwargs` keys:** passing `enable_thinking` there logs a warning; use `--reasoning on/off`. Passing `preserve_reasoning` also warns; use `--[no-]reasoning-preserve`. | master | arg.cpp |

### 1. Router (multi-model) mode
- **How to start:** run `llama-server` with no `-m`, `-mu`, `-hf` or `-dr`. The role check in `server.cpp` is `has_model ? INSTANCE : ROUTER`. One special case: an `-hf` repo that contains a preset also starts a router.
- **Where models come from:**
  - the cache (`LLAMA_CACHE` / HF hub cache)
  - `--models-dir PATH` (env `LLAMA_ARG_MODELS_DIR`). A model's name is the file name minus `.gguf`. A subdirectory name is used for multimodal or multi-shard models; the projector file must start with `mmproj` (preset.cpp).
  - `--models-preset PATH.ini` (env `LLAMA_ARG_MODELS_PRESET`).
- **Related flags:**
  - `--models-max N`: default 4, 0 = unlimited; least-recently-used model is evicted.
  - `--models-memory-margin MiB`: default 0 (off).
  - `--[no-]models-autoload`: default on. Can be overridden per request with `?autoload=true|false`.
- **Defaults and presets:** router command-line arguments and environment variables are passed down to every model instance.
  - In the INI file, section `[*]` holds global settings and `[model-name]` holds per-model settings. Keys are long flag names without dashes, short flags, or `LLAMA_ARG_*` names.
  - Preset-only keys: `load-on-startup`, `stop-timeout` (default 10 s), `dedup-cache-models`.
  - Precedence: command line > model section > `[*]`.
  - The router controls host, port, API key, `hf-repo` and alias itself, and overrides them in children.
- **Child processes:** yes, one `llama-server` child per loaded model, on a random port.
  - The router proxies requests and relays child logs, and asks a child to exit over its stdin.
  - Children refuse browser requests with 403 "Browser requests must go through the router".
  - With `--models-memory-margin`, the router also starts short-lived "measure" children.
  - Sources: PR #17470 (https://github.com/ggml-org/llama.cpp/pull/17470, merged **2025-12-01**, per https://gh.hhj520.top/ggml-org/llama.cpp/pull/17470); HF blog, 2025-12-11 (https://huggingface.co/blog/ggml-org/model-management-in-llamacpp).
- **Minimum build:** the first tag with router docs and code is **b7218** (b7217 has neither).
- **How requests pick a model:**
  - POST requests use the JSON `"model"` field, which can be the id or an alias.
  - GET requests use `?model=<url-encoded>`, e.g. `/props?model=...`; so does WebSocket `/v1/realtime`.
  - Error responses (all 400): `"model name is missing from the request"`, `"model '<x>' not found"`, and `"model is not loaded"` (when autoload is off).
  - With autoload on, the router starts the model and waits for it to be ready before forwarding.
- **Endpoints (`models_routes` in `server.cpp`):**
  - `GET /models` and `GET /v1/models` return `{"object":"list","data":[{id, aliases, tags, object:"model", owned_by:"llamacpp", created, status:{value, args, preset?, failed?, exit_code?}, architecture:{input_modalities, output_modalities}, source:"preset"|"models_dir"|"cache", can_remove, context_length?, memory?, sidecars?, ...}]}`. `?reload=1` rescans the sources.
  - `status.value` is one of `downloading | incomplete | downloaded | unloaded | loading | loaded | sleeping`. A crashed load shows `"unloaded"` with `failed:true` and `exit_code`.
  - `POST /models/load {"model":"..."}` returns `{"success":true}` **immediately**, without waiting for the load. Unknown model gives 404; an already-running model gives 400.
  - `POST /models/unload {"model":"..."}` returns `{"success":true}`.
  - `GET /models/sse` streams events `{model, event, data}`, where `event` is `model_status` (`loading` with `progress.stages/current/value`, `loaded`, `sleeping`, `unloaded`), `download_progress`, `model_memory`, `model_remove`, or `models_reload`. It is also served in single-model mode while the model loads.
  - `POST /models {"model":"user/repo:Q4_K_M","sidecars":["mmproj"]}` downloads without blocking. `DELETE /models?model=...[&sidecar=kind]` deletes from the cache.
- **Detecting router mode:** `GET /props` with no `?model` returns `{"role":"router","max_instances","models_autoload","model_path":"none","default_generation_settings":{"params":{},"n_ctx":0},"build_info",...}`.

### 2. `--fit` (automatic fitting to GPU memory)
- **Flags:**
  - `-fit, --fit [on|off]`, default **on**, env `LLAMA_ARG_FIT`.
  - `-fitt, --fit-target MiB0,MiB1,...`: free memory to leave on each device, default 1024. One value applies to all devices.
  - `-fitc, --fit-ctx N`: smallest context `--fit` may choose, default 4096.
  - `-fitp, --fit-print [on|off]`: print the estimate.
  - Standalone tool: `llama-fit-params` prints the chosen arguments (https://raw.githubusercontent.com/ggml-org/llama.cpp/master/tools/fit-params/README.md).
- **First appeared:** after b7406 and by b7410 (Dec 2025). It builds on PR #16653 (discussion #18049: https://gh.r-mj.com/ggml-org/llama.cpp/discussions/18049).
- **Order of steps:**
  1. Check whether the model fits as given.
  2. If not, shrink the context, interpolating down to `--fit-ctx`.
  3. If it still doesn't fit, move tensors to the CPU: dense layers first, then MoE expert tensors via generated `-ot` rules. It also sets `-ngl` and, with several GPUs, the tensor split.
  - Host RAM is treated as unlimited.
- **Interaction with your own flags (fit.h, fit.cpp, arg.cpp):** "only parameters that have the same value as in llama_default_model_params are modified, with the exception of the context size which is modified if and only if equal to 0."
  - **`-c N` with N > 0:** the context is never changed.
  - **`-c 0` given explicitly:** means the full model context with no reduction (`fit_params_min_ctx = UINT32_MAX`).
  - **`-ngl N`, `-ts`, `-ot`, `-cmoe` or `-ncmoe`:** placement is not automated. The log shows a warning such as "failed to fit params to free device memory: n_gpu_layers already set by user..., abort" and your values are used. Context shrinking still runs first, unless you also set `-c`.
  - `--split-mode tensor` is not supported by fit.

### 3. Flags and defaults (README / arg.cpp)
**GPU, context and model loading**
- `-ngl/--gpu-layers/--n-gpu-layers N|auto|all`: default **auto**.
- `-fa/--flash-attn on|off|auto`: default **auto**.
- `--jinja/--no-jinja`: default **enabled**. This flipped between b7350 and b7400.
- `-c/--ctx-size`: default **0 = from the model**, then reduced by fit.
- `-cmoe/--cpu-moe`, `-ncmoe/--n-cpu-moe N`, `-ot/--override-tensor pattern=buft`. Also new: `--moe-cache-mib`, `-ncffn/--n-cpu-ffn`.
- `-np/--parallel`: default -1 (auto).

**Downloads and multimodal**
- `-hf/-hfr/--hf-repo <user>/<model>[:quant]`: the quant is case-insensitive and defaults to Q4_K_M, otherwise the first file. `-hff` picks a file; `-hft` or `HF_TOKEN` supplies a token; `--offline` disables network access.
- The mmproj is downloaded automatically with `-hf`. Disable with `--no-mmproj` (flag `--mmproj-auto`, default on). `-mm/--mmproj FILE` sets one explicitly; `--mmproj-offload`.
- **Download cache location on Windows (hf-cache.cpp, master), first match wins:**
  1. `LLAMA_CACHE`, used directly as the hub root
  2. `HF_HUB_CACHE`
  3. `HUGGINGFACE_HUB_CACHE`
  4. `%HF_HOME%\hub`
  5. `%XDG_CACHE_HOME%\huggingface\hub`
  6. `%USERPROFILE%\.cache\huggingface\hub`
  
  The legacy `fs_get_cache_directory()` still resolves to `%LOCALAPPDATA%\llama.cpp`. This matches https://knightli.com/en/2026/04/17/llama-cli-hf-download-default-cache-path/ (2026-04-17).

**Network and security**
- `--host`: default 127.0.0.1; takes a comma-separated list or `.sock` paths. `--port`: default **9931**.
- `--api-prefix PREFIX` serves everything under a path prefix. `--path` serves static files from a directory.
- `--api-key` takes a comma-separated list; `--api-key-file` reads keys from a file. Clients send `Authorization: Bearer <key>` or `X-Api-Key`. A wrong key returns 401 `{"error":{"code":401,"message":"Invalid API Key","type":"authentication_error"}}`.
  - Endpoints that skip the key check: **`/health`, `/v1/health`, `/`, and every embedded UI asset** (server-http.cpp).
  - Everything else needs the key, including `/models`, `/props`, `/v1/models` and `/models/sse`.
- `--cors-origins`: default `*`, which echoes the request's Origin back. It switches to `localhost` when `--tools`, `--agent` or MCP features are on.

**Reasoning and chat templates**
- `--reasoning-format none|deepseek|deepseek-legacy`: the help text says default `auto`, which behaves like deepseek (`common.h`).
- `-rea/--reasoning on|off|auto`, `--reasoning-effort`, `--reasoning-budget`.
- `--chat-template-kwargs '{"k":"v"}'`. Per request: `chat_template_kwargs`, `reasoning_effort`, `reasoning_format`.

**UI, logging and other endpoints**
- `--ui/--no-ui`; `--webui`/`--no-webui` still work as aliases.
- `--log-file FNAME`, `--log-jsonl`, `-lv N`.
- `-a/--alias` is comma-separated and sets the model `id` seen by the API. `--tags` is informational only.
- `--props` enables `POST /props`; `GET /props` is always available and read-only.
- `--slots` is on by default; `--metrics` is off.
- `--sleep-idle-seconds` (default -1) unloads the model when idle. `GET /health`, `/props`, `/models` and `/metrics` don't wake it.

### 4. Health, models, props, slots, streaming
- **`GET /health` (also `/v1/health`):**
  - While loading: **503** `{"error":{"code":503,"message":"Loading model","type":"unavailable_error"}}`. Every other non-UI endpoint except `/models/sse` gives the same 503 during loading.
  - When ready: **200** `{"status":"ok"}`.
  - A router answers `ok` once it is listening, regardless of child status. Readiness is per model: check `/models` `status.value`.
- **`GET /v1/models`, single-model mode:**
  - Returns `{"models":[...Ollama-style...],"object":"list","data":[{id, aliases, tags, object, architecture, created, owned_by:"llamacpp", meta:{vocab_type, n_vocab, n_ctx, n_ctx_train, n_embd, n_params, size, ftype}}]}`.
  - `meta` can be null while loading.
  - `output_modalities` can include `"decisions"` or `"audio"`.
- **`GET /props` fields:**
  - `default_generation_settings{params, n_ctx}`, `total_slots`, `model_alias`, `model_ftype`, `model_path`
  - `modalities{vision, video, audio}`, `media_marker`, `endpoint_slots/props/metrics`
  - `ui`, `ui_settings`, `chat_template`, `chat_template_caps`, `chat_template_tool_use?`
  - `bos_token`, `eos_token`, `build_info`, `is_sleeping`, `cors_proxy_enabled`, `ui_agent`
- **`GET /slots`:** an array of `{id, id_task, n_ctx, speculative, is_processing, params{..., chat_format, reasoning_format}, next_token{has_next_token, n_remain, n_decoded}}`. `?fail_on_no_slot=1` returns 503 when no slot is free.
- **Streaming format for `/v1/chat/completions`:**
  - Each event is `data: <json>\n\n`. Keep-alive pings are the comment line `:\n\n`, every `--sse-ping-interval` (default 30 s). The stream ends with `data: [DONE]\n\n`. An error mid-stream arrives as `data: {"error":{...}}`.
  - Every chunk has `{id:"chatcmpl-...", object:"chat.completion.chunk", created, model, system_fingerprint:<build_info>, choices:[{index, finish_reason:null, delta}]}`.
  - The first delta is `{"role":"assistant","content":null}`.
  - Later deltas carry `content`, **`reasoning_content`**, and/or `tool_calls[{index, id?, type:"function", function{name?, arguments?}}]`.
  - The final chunk has `finish_reason` `stop`, `length` or `tool_calls` with `delta:{}`.
  - With `stream_options.include_usage:true` (default false), one more chunk follows with `choices:[]` and `usage{completion_tokens, prompt_tokens, total_tokens, prompt_tokens_details{cached_tokens}}`.
  - The last chunk always carries `timings{cache_n, prompt_n, prompt_ms, prompt_per_token_ms, prompt_per_second, predicted_n, predicted_ms, predicted_per_token_ms, predicted_per_second, draft_n?, draft_n_accepted?}`. Partial chunks carry `timings` only when `timings_per_token` is set.
  - Tokens currently in context = `prompt_n + cache_n + predicted_n`.
  - New endpoint `POST /v1/chat/completions/control {"id","action":"reasoning_end","model"}` ends reasoning early; it requires `reasoning_control:true` on the original request.

### 5. Built-in web UI (Llama Chat)
- It is **SvelteKit**, built with `@sveltejs/adapter-static`, using components from the `@ggml-org/llama-ui` library. It is embedded in the binary from `ui/apps/chat/dist`, and the release archives include `llama-bNNNN-ui.tar.gz`. It can also run standalone via `npx @ggml-org/llama-chat --server http://host:9931`. Sources: https://raw.githubusercontent.com/ggml-org/llama.cpp/master/ui/apps/chat/README.md, package.json v0.4.0.
- **Behind a reverse proxy:** "uses relative paths and a hash router, so any static host can serve it at any path". The API is expected next to the files. Options are a proxy that strips the prefix, or `--api-prefix`, or a `config.json {"server":"..."}` next to the static files.
  - UNVERIFIED caveat: the API-key exemption compares the un-prefixed asset paths, so `--api-prefix` combined with `--api-key` may require the key for UI assets.
- **Router mode support:** yes — "in ROUTER mode, a selector and a models manager: load and unload, downloads, Discover from the Hugging Face Hub". The UI reads the server role from `/props`.
- It is served with `Cross-Origin-Embedder-Policy: require-corp` and `Cross-Origin-Opener-Policy: same-origin`.

### UNVERIFIED / caveats
- Exact dates for b9174, b10240, b10875 and b12451 (newreleases.io only gives relative ages).
- Which PRs introduced the HF-cache move and `--load-mode`.
- The README's `/props` and `/v1/models` examples are out of date. The field lists above come from `server-context.cpp`.