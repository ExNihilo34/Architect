# Research notes: llamacpp-windows-releases (2026-12-04)

## 1. Release channels and tag formats (as of 2026-12-04)

- **Nightly builds `bNNNN`** carry all the binaries. They are created with `prerelease: true` (`.github/workflows/release-publish.yml` at tag b12939). The newest is **b12939**, published 2026-12-03 ([releases page](https://github.com/ggml-org/llama.cpp/releases), fetched 2026-12-04).
- **Semver releases `vX.Y.Z`** started in 2026: v1.0.0 on 2026-11-13 (nightly b12359) and v1.1.0 on 2026-11-26 (nightly b12774, shown with the "Latest" badge). They have **no binaries**. Each has one asset, `nightly-tag.txt`, which holds the matching bNNNN, and its body says "**Nightly build:** [bNNNN]". Sources: API `releases/tags/v1.0.0`, [v1.1.0 page](https://github.com/ggml-org/llama.cpp/releases/tag/v1.1.0), `make-release.yml` lines 91-146 at b12939.
- **Consequence:** `GET https://api.github.com/repos/ggml-org/llama.cpp/releases/latest` returns a v-release with no zips. My fetch of it returned `v0.7.0` (`published_at` 2026-10-15) with the single asset `nightly-tag.txt`. That response looked like a cached copy: v1.0.0 has `prerelease:false`, and the v1.1.0 page shows "Latest".
- **Two ways to get binaries:**
  - (a) Call `/releases/latest`, download `nightly-tag.txt`, then call `GET /repos/ggml-org/llama.cpp/releases/tags/{bNNNN}`. This gives the stable channel.
  - (b) Call `GET /repos/ggml-org/llama.cpp/releases?per_page=10` and take the first entry that has an asset matching `-bin-win-`. This gives the newest nightly. llama.cpp's own `winget.yml` does exactly this: `releases.find(({assets}) => assets.find(a => a.name.includes('win-vulkan')))`.
- **GitHub API rules** ([GitHub rate limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api), API version 2026-03-10):
  - Unauthenticated: **60 requests/hour per originating IP**. Authenticated: 5,000/hour.
  - Over the limit you get `403` or `429` with `x-ratelimit-remaining: 0`.
  - Headers: `x-ratelimit-limit`, `x-ratelimit-remaining`, `x-ratelimit-used`, `x-ratelimit-reset` (epoch seconds).
  - `/releases/latest` = "most recent non-prerelease, non-draft release, sorted by created_at". `per_page` max is 100 ([releases API](https://docs.github.com/en/rest/releases/releases)).
  - A `304` reply to an ETag request is free only when it carries an `Authorization` header ([best practices](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api)).
  - UNVERIFIED: whether `github.com/.../releases/download/...` URLs count against the API limit. They redirected and downloaded fine without auth in my tests.

## 2. Exact Windows asset names (b12939, 2026-12-03, each checked with HTTP 200)

```
llama-b12939-bin-win-cpu-x64.zip                 (25.6 MB)
llama-b12939-bin-win-cpu-arm64.zip
llama-b12939-bin-win-cuda-12.4-x64.zip           + cudart-llama-bin-win-cuda-12.4-x64.zip  (391 MB)
llama-b12939-bin-win-cuda-13.5-x64.zip  (235 MB) + cudart-llama-bin-win-cuda-13.5-x64.zip  (426 MB)
llama-b12939-bin-win-cuda-13.5-arm64.zip         + cudart-llama-bin-win-cuda-13.5-arm64.zip
llama-b12939-bin-win-vulkan-x64.zip     (38 MB)
llama-b12939-bin-win-vulkan-arm64.zip
llama-b12939-bin-win-rocm-10.0-x64.zip  (315 MB)   # HIP/Radeon
llama-b12939-bin-win-sycl-x64.zip       (175 MB)   # Intel
llama-b12939-bin-win-openvino-2026.4.1-x64.zip     # Intel CPU/GPU/NPU
llama-b12939-bin-win-opencl-adreno-arm64.zip       # Snapdragon
```

- **Pattern:** `llama-{tag}-bin-win-{backend}[-{ver}]-{arch}.zip`.
- **The cudart zips have no build number in their name.** This is easy to miss.
- **The version numbers in names change over time.** b11785 (2026-10-21) used `cuda-13.4` and the same `openvino-2026.4.1`. Match names with a regex such as `^llama-b\d+-bin-win-(cuda)-(\d+\.\d+)-(x64|arm64)\.zip$` rather than hard-coding them.
- The labels in the release body are "Windows x64 (CUDA 12)" with "CUDA 12.4 DLLs" and "Windows x64 (CUDA 13)" with "CUDA 13.5 DLLs" (`release-publish.yml` lines 192-203 at b12939).

## 3. Zip layout and runtime dependencies (I inspected the actual b12939 zips)

- **Everything is at the zip root; there is no subfolder.** The one exception is `openvino-licensing/`.
- **Every backend zip also contains the full CPU toolset.** The publish job unzips the CPU zip and merges it into each backend zip ("Merge artifacts" step).
- **Root files:** `llama-server.exe` (10 KB stub), `llama-server-impl.dll`, `llama.dll`, `llama-common.dll`, `mtmd.dll`, `ggml.dll`, `ggml-base.dll`, `ggml-rpc.dll`, `libomp.dll`, `llama.exe`, `llama-connect.exe`, the `ggml-cpu-*.dll` variants, and the backend files:
  - CUDA: `ggml-cuda.dll`
  - Vulkan: `ggml-vulkan.dll`
  - ROCm: `ggml-hip.dll`, `amdhip64_7.dll`, `amd_comgr.dll`, `rocm_kpack.dll`
  - SYCL: `ggml-sycl.dll` plus the bundled oneAPI runtime (`sycl9.dll`, `mkl_*.dll`, `dnnl.dll`, `ur_adapter_level_zero*.dll`, …)
  - OpenVINO: `ggml-openvino.dll`, `openvino*.dll`
- **The CUDA zip does not include the CUDA runtime.** The cudart zip holds only `cudart64_13.dll`, `cublas64_13.dll`, `cublasLt64_13.dll` (or `*_12.dll` for 12.4). Extract it into the **same folder**.
- **The Visual C++ runtime is required.** `objdump` shows imports of `VCRUNTIME140.dll`, `VCRUNTIME140_1.dll`, `MSVCP140.dll` and `api-ms-win-crt-*`. The winget manifest declares a dependency on `Microsoft.VCRedist.2015+.x64` / `.arm64`. Installer links: `https://aka.ms/vc14/vc_redist.x64.exe` and `.../vc_redist.arm64.exe` ([MS Learn](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist), updated 2026-03-09).
- **Vulkan needs no extra download.** `ggml-vulkan.dll` imports the system `vulkan-1.dll`, which GPU drivers install.

## 4. CUDA details

- **Default CUDA architectures** (`ggml/src/ggml-cuda/CMakeLists.txt` at b12939; the release does not override them):
  - Toolkit <13 adds `50-virtual 61-virtual 70-virtual`.
  - All toolkits add `75-virtual 80-virtual 86-real`.
  - ≥11.8 adds `89-real 90-virtual`.
  - ≥12.8 adds `120a-real`.
  - ≥12.9 adds `103-real 121a-real`.
  - So the **12.4 build has no native sm_120 (RTX 50) code**, and the **13.5 build drops Maxwell, Pascal and Volta**. CUDA 13 removed pre-Turing support ([CUDA release notes](https://docs.nvidia.com/cuda/cuda-toolkit-release-notes/index.html), fetched 2026-12-04).
- **Minimum drivers** (same NVIDIA page):
  - CUDA 12.4 GA needs Windows ≥ **551.61** (12.4 Update 1: ≥551.78).
  - CUDA 13.x runs on drivers **≥580** under minor-version compatibility. Driver branches: 13.0=R580, 13.1=R590, 13.2=R595, 13.3=R610, 13.4=R615.
  - The page lists nothing for 13.5, so its branch is UNVERIFIED.
  - UNVERIFIED inference: the `-virtual` (PTX) architectures, for example sm_75 on the 13.5 build, are compiled on first run and may need a driver from the toolkit's own branch.

## 5. Which build for which hardware (my recommendation, derived from the facts above)

| Hardware | Build |
|---|---|
| RTX 50 (sm_120) | cuda-13.5 + cudart-13.5 (has `120a-real`) |
| RTX 20/30/40 (sm_75/86/89) | cuda-13.5 if driver ≥580; otherwise cuda-12.4 + cudart-12.4 |
| GTX 900/10, Volta | cuda-12.4 only |
| AMD RX 5000/6000/7000/9000, Ryzen AI (gfx1150/1151) | rocm-10.0 (targets `gfx1010…gfx1036; gfx1100-1103; gfx1150-1153; gfx1200/1201`), or vulkan as the safe default |
| Older AMD (Polaris/Vega) | vulkan |
| Intel Arc A/B, Core Ultra built-in Arc | sycl or vulkan; openvino also covers the NPU |
| Generic Intel/AMD iGPU | vulkan, or cpu |
| Snapdragon (arm64) | cpu-arm64, opencl-adreno-arm64, vulkan-arm64 |
| No GPU | cpu-x64 |

- The ROCm target list comes from `release.yml` line 957 at b12939.
- The minimum AMD Adrenalin driver for the ROCm zip is UNVERIFIED.
- Intel SYCL support covers "Arc Series, built-in Arc GPU, iGPU 11th gen+" (`docs/backend/SYCL.md`).
- Every GPU zip still runs on CPU because the CPU DLLs are included.

## 6. CPU variant auto-selection

- **x64 picks the best CPU variant at run time.** The x64 CPU build uses `-DGGML_BACKEND_DL=ON -DGGML_CPU_ALL_VARIANTS=ON -DGGML_NATIVE=OFF` and ships these variants: `ggml-cpu-{x64,sse42,sandybridge,ivybridge,piledriver,haswell,skylakex,cannonlake,cascadelake,icelake,cooperlake,zen4,alderlake,sapphirerapids}.dll`.
- **How the pick works** (`ggml_backend_load_best` in `ggml/src/ggml-backend-reg.cpp`, b12939):
  - It searches the exe directory, then the current directory, for `ggml-<name>-*.dll`.
  - It calls each DLL's `ggml_backend_score` and loads the highest positive score.
  - `ggml_backend_load_all` loads: blas, zendnn, cann, cuda, hip, metal, rpc, sycl, vulkan, virtgpu, opencl, hexagon, musa, openvino, cpu.
  - `GGML_BACKEND_PATH` loads one extra out-of-tree backend.
- **arm64 has no variants.** The arm64 CPU build has `ALL_VARIANTS=OFF` and ships a single `ggml-cpu.dll`.

## 7. winget

- **Package id `ggml.llamacpp`**. Command: `winget install --id ggml.llamacpp --exact --source winget`. llama.cpp's `docs/install.md` says `winget install llama.cpp`.
- **It installs the Vulkan zip**, updated daily at 05:28 UTC by komac. Manifest (2026-12-03, from [microsoft/winget-pkgs](https://github.com/microsoft/winget-pkgs) at `manifests/g/ggml/llamacpp/b12939/ggml.llamacpp.installer.yaml`):

```
PackageVersion: b12939
InstallerType: zip
NestedInstallerType: portable
ArchiveBinariesDependOnPath: true
InstallerUrl: .../b12939/llama-b12939-bin-win-vulkan-x64.zip
```

- `NestedInstallerFiles` includes `llama-server.exe`.
- `ArchiveBinariesDependOnPath: true` means winget "add[s] the install location directly to PATH" instead of creating symlinks ([winget installer schema 1.12.0](https://github.com/microsoft/winget-pkgs/blob/master/doc/manifest/schema/1.12.0/installer.md)).
- UNVERIFIED: the exact folder. The usual portable location is `%LOCALAPPDATA%\Microsoft\WinGet\Packages\ggml.llamacpp_*`.

## 8. GPU/VRAM detection from Go without cgo

**nvidia-smi**
- Command: `nvidia-smi --query-gpu=index,name,memory.total,memory.free,memory.used,driver_version --format=csv,noheader,nounits`.
- The `--format` options `csv` (mandatory), `noheader`, `nounits` are documented in the [nvidia-smi docs](https://docs.nvidia.com/deploy/nvidia%2Dsmi/index.html) and the [Dell KB](https://www.dell.com/support/kbdoc/en-in/000190243/na) (modified 2026-10-27).
- With `nounits`, memory values are in MiB. That is standard behaviour, but no source I fetched states it, so UNVERIFIED.
- The current man page marks "Driver Version" as "Deprecated; use KMD Version instead." UNVERIFIED: whether the `driver_version` query field still works on future drivers. Have a fallback ready.
- **Where to find it:** try `exec.LookPath("nvidia-smi")`, then `C:\Windows\System32\nvidia-smi.exe` (newer/DCH drivers; [MS Q&A](https://learn.microsoft.com/en-us/answers/a/289965), 2021-02-25), then `%ProgramW6432%\NVIDIA Corporation\NVSMI\nvidia-smi.exe` (legacy).
- One user found it under `C:\Windows\System32\DriverStore\FileRepository\nv_dispi.inf_amd64_*\` ([NVIDIA forum](https://forums.developer.nvidia.com/t/where-can-i-find-nvidia-smi-exe-utility/21253), 2021-01-27).

**NVML directly (no cgo)**
- llama.cpp itself loads `nvml.dll` from System32, falling back to `%ProgramW6432%\NVIDIA Corporation\NVSMI\nvml.dll`. Its code comment: "NVSMI directory is not added to PATH on Windows" (`ggml-cuda.cu` lines 316-335, b12939).
- From Go: `syscall.NewLazyDLL` plus `nvmlInit_v2` and `nvmlDeviceGetMemoryInfo`. The exact call sequence is my suggestion, not from a source.

**Registry, works for all vendors**
- Path: `HKLM\SYSTEM\ControlSet001\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\0000…000N` (prefer `CurrentControlSet`). Value `HardwareInformation.qwMemorySize` is a 64-bit byte count.
- Source: a community answer ([SO dump](https://kiwix.lema.org/stackoverflow.com_en_all_2023-11/questions/68274009/wmi-win32-videocontroller-ram-4gb-limit), 2023-11). Microsoft documents only `HardwareInformation.MemorySize` ("ULONG … in megabytes"), `ChipType`, `DacType`, `AdapterString`, `BiosString` ([MS Learn](https://learn.microsoft.com/en-us/windows-hardware/drivers/display/registering-hardware-information), 2021-12-15). **qwMemorySize is undocumented.**
- Pair each size with `DriverDesc` or `HardwareInformation.AdapterString` from the **same** subkey. Pairing with WMI rows is wrong when there are several adapters (same SO page).
- UNVERIFIED (my own experience): skip the ACL-protected `Properties` subkey. `golang.org/x/sys/windows/registry` `GetIntegerValue` reads both DWORD and QWORD. Use `MatchingDeviceId` `VEN_10DE`/`1002`/`8086` to tell the vendor.

**WMI `Win32_VideoController.AdapterRAM`**
- Declared `uint32`, so it can never exceed 4 GiB−1 ([MS Learn](https://learn.microsoft.com/windows/win32/cimwin32prov/win32-videocontroller), 2022-03-29).
- msinfo32 is worse: it stores a signed 32-bit value and goes wrong at ≥2 GB ([KB2495801](https://learn.microsoft.com/en-us/troubleshoot/windows-client/setup-upgrade-and-drivers/msinfo32-report-wrong-display-adapter-ram), 2026-02-12).

**DXGI**
- `DXGI_ADAPTER_DESC` has `SIZE_T DedicatedVideoMemory/DedicatedSystemMemory/SharedSystemMemory`, which are 64-bit ([MS Learn](https://learn.microsoft.com/sv-se/windows-hardware/drivers/display/retrieving-graphics-memory-numbers)).
- `IDXGIAdapter3::QueryVideoMemoryInfo(NodeIndex, MemorySegmentGroup, *DXGI_QUERY_VIDEO_MEMORY_INFO)` gives a **per-process** budget ([MS Learn](https://learn.microsoft.com/en-us/windows/win32/api/dxgi1_4/nf-dxgi1_4-idxgiadapter3-queryvideomemoryinfo), 2024-02-22).
- From Go you can call it through `dxgi.dll!CreateDXGIFactory1` and COM vtable calls with `syscall.SyscallN`. I did not verify this.

**Detection through llama.cpp itself (most reliable)**
- `llama-server.exe --list-devices` prints `Available devices:` and then one line per device: `  %s: %s (%zu MiB, %zu MiB free)`, for example `CUDA0: <desc> (… MiB, … MiB free)`. With no GPU it prints `  (none)` (`common/arg.cpp` lines 1169-1191, b12939).
- Use it after download to confirm the backend actually loads.

**System RAM**
- `GlobalMemoryStatusEx` in `kernel32.dll`. Set `dwLength = sizeof(MEMORYSTATUSEX)` first. Read `ullTotalPhys` and `ullAvailPhys` ([MS Learn](https://learn.microsoft.com/en-us/windows/win32/api/sysinfoapi/nf-sysinfoapi-globalmemorystatusex)).
- `golang.org/x/sys/windows` v0.50.0 (2026-11-06) does not wrap it. Use `windows.NewLazySystemDLL("kernel32.dll").NewProc("GlobalMemoryStatusEx")`.

## 9. Free GPU memory on Windows and sysmem fallback

- **NVIDIA spills to system RAM instead of failing.** Since driver **536.40**, NVIDIA's WDDM driver lets CUDA allocations overflow into shared system memory when VRAM is full, which is "reducing the application speed".
- **Control setting:** NVIDIA Control Panel → Manage 3D settings → Program Settings → add the exe → **"CUDA - Sysmem Fallback Policy" = "Prefer No Sysmem Fallback"**. "Driver Default" turns the fallback back on ([NVIDIA KB 5490](https://nvidia.custhelp.com/app/answers/detail/a_id/5490), updated 2023-10-31). For your app, add `llama-server.exe` as the program.
- **llama.cpp's own docs** say the Windows equivalent of `GGML_CUDA_ENABLE_UNIFIED_MEMORY=1` is the Control Panel "System Memory Fallback" (`docs/build.md`).
- **How llama.cpp reads free VRAM:** on Windows it uses plain `cudaMemGetInfo`, with no special WDDM handling (`ggml-cuda.cu` ~line 4066).
- **`--fit` is on by default.** It sets unset arguments to fit device memory, with `-fitt/--fit-target` defaulting to a 1024 MiB margin per device (env `LLAMA_ARG_FIT_TARGET`) (`tools/server/README.md`, HEAD).
- **Practical rule:** leave a margin of free VRAM, because the desktop and other apps use it, or set the policy above. Otherwise layers that overflow silently run from shared memory and are slow.

## Side facts that matter for the app

- **The default port is now 9931.** `--port` defaults to **9931**, env `LLAMA_ARG_PORT`. `--host` defaults to `127.0.0.1`, env `LLAMA_ARG_HOST`. The change came in 0.7.0, 2026-10 ([macdigest](https://macdigest.news/llama-cpp-070-default-server-port-9931-mac/); `tools/server/README.md`).
- **Clean shutdown signal:** v1.1.0 (2026-11-26) handles `CTRL_BREAK_EVENT` on Windows for clean shutdown. Start the process with `CREATE_NEW_PROCESS_GROUP` and send `GenerateConsoleCtrlEvent(CTRL_BREAK_EVENT, pid)`.
- **Breaking change in 1.0:** `--defrag-thold` was removed ([insiderllm](https://insiderllm.com/blog/newsletter-2026-11-16/), 2026-11-16).

Scratch files (downloaded zip, extracted DLLs, fetched workflow files) are in `/tmp/claude-0/-home-user/244e6229-05a6-5179-a902-b548ea26c210/scratchpad/`.