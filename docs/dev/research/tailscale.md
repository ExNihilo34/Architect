# Research notes: tailscale (2026-12-04)

# Tailscale for reaching a Windows PC's localhost app from an iPhone

## 1. `tailscale serve` CLI syntax, 2025–2026

Source: Tailscale KB "tailscale serve command", https://tailscale.com/docs/reference/tailscale-cli/serve.md (also kb/1242). Last validated Jan 26, 2026.

- **Proxy HTTPS on the tailnet to a local port:** `tailscale serve localhost:3000`. A bare port also works: `tailscale serve 3000` proxies `http://127.0.0.1:3000`. HTTPS is the default listener (`--https=<port>`, "(default)").
  - Without `--bg` the command runs in the foreground until Ctrl+C. Tailscale Serve page: https://tailscale.com/kb/1312/serve, validated Jan 20, 2026.
- **Background, persistent:** `tailscale serve --bg 8080` or `tailscale serve --bg --https=443 http://127.0.0.1:8080`. `--bg` is described as "Determines whether the command should run as a background process."
  - kb/1242 says that without `--bg`, Serve has to be restarted by hand after a reboot or a Tailscale restart.
- **Other flags (verbatim list):** `--accept-app-caps`, `--bg`, `--http=<port>`, `--https=<port>`, `--proxy-protocol`, `--service=<virtual-ip>`, `--set-path=<path>`, `--tcp=<port>`, `--tls-terminated-tcp=<port>`, `--tun`, `--yes` ("Update without interactive prompts").
- **Turn off:** add `off` to the end of the command that turned it on. The target may be left out, but "all original flags are required", for example `tailscale serve --https=443 off`.
  - Source for the target-optional rule: kb/1242 and the funnel CLI page https://tailscale.com/docs/reference/tailscale-cli/funnel.md, validated Jan 26, 2026.
- **Clear everything:** `tailscale serve reset`
- **Status:** `tailscale serve status` and `tailscale serve status --json`. The docs warn: "Currently, `tailscale serve status` and `tailscale serve status --json` return different information."
- **Proxy target:** the docs say "only `http://127.0.0.1` is supported for proxies". The daemon-side parser does accept `host:port`, full `http(s)://`, `https+insecure://` and `unix:` targets (source mirror: https://git.quad4.io/Mirrors/tailscale/src/commit/f4d34f38bece35652ec0c4d73e2a9ffaf1fa6823/ipn/ipnlocal/serve.go, mirror synced 2025-12). Stick to 127.0.0.1.
- **`serve status --json` shape:** this is `ipn.ServeConfig` (pkg.go.dev `tailscale.com/ipn` v1.106.4, https://pkg.go.dev/tailscale.com/ipn).
  - Confirmed: `HTTPHandler{Path, Proxy, Text}`, with `json:",omitempty"` and key names equal to the Go field names.
  - Confirmed: Web keys are `HostPort` strings in the form `"name.tailnet.ts.net:443"`.
  - **Partly UNVERIFIED:** the top-level key names `TCP`, `Web`, `AllowFunnel`, `Foreground`, `Services` and `ETag`, and `TCPPortHandler.HTTPS/HTTP/TCPForward/TerminateTLS`, are inferred from the View accessor names. I could not read the struct tags.
  - Example: `{"TCP":{"443":{"HTTPS":true}},"Web":{"pc.tailXXXX.ts.net:443":{"Handlers":{"/":{"Proxy":"http://127.0.0.1:8080"}}}}}`
  - To check that Funnel is off, look for an empty or missing `AllowFunnel`.
- **Added 2026-12-05, for "the Tailscale address is already in use"** (read in the CLI's and the daemon's source on the main branch: https://github.com/tailscale/tailscale/blob/main/cmd/tailscale/cli/serve_v2.go, `ipn/serve.go`, `ipn/ipnlocal/serve.go`):
  - `--https=<port>` takes any port up to 65535 for Serve. Only Funnel is limited to 443, 8443 and 10000. Architect uses 8443, then 10000, for "keep both".
  - `off` **without** `--set-path` removes every path on that port (it asks first when there is more than one; `--yes` skips the question). `off` **with** `--set-path=/` removes only `/`. Architect therefore turns its own share off with `tailscale serve --https=<port> --set-path=/ off`. A TCP forward goes with `tailscale serve --tcp=<port> off`. "handler does not exist" and "serve config does not exist" mean it was off already.
  - Sharing `/` again on a port replaces the `/` handler, keeps the other paths, and switches Funnel off for that port.
  - `Foreground` in the status JSON maps a session id to the `ServeConfig` of a `tailscale serve` that runs without `--bg`. The background config can't take such a port ("foreground listener already exists for port N"), so Architect doesn't offer to replace it.
  - The proxy passes the browser's `Host` on unchanged (`pc.tailnet.ts.net:8443` on another port) and adds `X-Forwarded-Host`, `X-Forwarded-Proto: https` and `X-Forwarded-For`.

### Requirements, admin console steps and consent

- **Enable MagicDNS and HTTPS** (https://tailscale.com/kb/1153/enabling-https, validated Dec 10, 2025):
  1. Admin console, then the **DNS** page.
  2. Turn on **MagicDNS**.
  3. Under **HTTPS Certificates**, click **Enable HTTPS**.
  4. Accept that machine names will be published in public Certificate Transparency logs. Machine names stay visible, so warn users not to put sensitive words in the PC name.
- **Certificates:** issued by Let's Encrypt through DNS-01. Names follow `machine-name.tailnet-name.ts.net`. They last 90 days; Serve provisions and renews them automatically. Re-requesting too often can hit Let's Encrypt rate limits (up to 34 h).
- **First-use consent:** kb/1312 (Jan 20, 2026) says Serve requires HTTPS. If it isn't enabled, `tailscale serve` "opens an interactive web UI" and sends you to a web consent page ("Start using serve").
  - The exact CLI text is `Serve is not enabled on your tailnet.` then `To enable, visit:` then `https://login.tailscale.com/f/serve?node=...`.
  - Source for that wording: the t3code PR that parses this output, https://github.com/pingdotgg/t3code/pull/4552 (date not shown).
  - **For the Go app:** run with a timeout, capture stdout/stderr, extract the `https://login.tailscale.com/f/serve` URL, and open it in the browser.

## 2. Windows specifics

- **Path:** `C:\Program Files\Tailscale\tailscale.exe` is the MSI default (`INSTALLDIR` can change it). Source: https://tailscale.com/docs/install/windows/msi.md, validated Jan 5, 2026. The same path appears in the PsExec example on kb/1088.
  - Whether the installer adds it to PATH: UNVERIFIED. Resolve the absolute path, and fall back to PATH.
- **Service:** `tailscaled` runs as a Windows service named **"Tailscale"**. Logs go to `C:\ProgramData\Tailscale\Logs`; the env file is `C:\ProgramData\Tailscale\tailscaled-env.txt`. Source: https://tailscale.com/docs/reference/tailscaled.md, validated Jan 5, 2026.
- **Non-admin users:**
  - Docs: "Serving a file or directory requires root… Forwarding a port does not." "On Windows, run the command from an Administrator console" applies to file/directory serving only (serve.md, Jan 26, 2026).
  - Code: the LocalAPI refuses a path handler from a non-admin with HTTP 401 "must be a Windows local admin to serve a path". Proxy configs are not affected. Source: commit `baa1fd97` (Tyler Smalley), https://git.quad4.io/Mirrors/tailscale/commit/baa1fd976e581335c4c4795c3e892b8608663f84.
  - So a normal user can run `tailscale serve --bg 8080`.
- **Operator:** `--operator` is a Unix concept ("A Unix username other than root"). It does not apply on Windows. Source: https://tailscale.com/kb/1080/cli, validated Jul 30, 2026.
  - On Windows the connecting user gets LocalAPI read/write only if it matches the user who owns the running backend. Otherwise you get the error `Tailscale already in use by <user>, pid N`.
  - Source: `localAPIPermissions` → `case "windows": if s.checkConnIdentityLocked(ci) == nil { return true, true }` in an older commit, https://git.quad4.io/Mirrors/tailscale/src/commit/55cd5c575bce2c7557c9063c813040dc196b6847/ipn/ipnserver/server.go. That code has since been refactored; the current equivalent is UNVERIFIED.
- **Logout behaviour:** by default Windows Tailscale disconnects when the user signs out. **Run unattended** (tray Preferences > Run unattended, `tailscale set --unattended`, or the `UnattendedMode` policy) keeps it up. While unattended mode is on, other users can't change the configuration. Source: https://tailscale.com/kb/1088/run-unattended, validated Sep 25, 2026.
- **`tailscale status --json`:** source is pkg.go.dev `tailscale.com/ipn/ipnstate` v1.106.4, https://pkg.go.dev/tailscale.com/ipn/ipnstate. The struct has no json tags, so keys are the Go field names. The CLI page warns that the format is "subject to change".
  - `Version`, `BackendState`
    - Possible values: `"NoState"`, `"NeedsLogin"`, `"NeedsMachineAuth"`, `"Stopped"`, `"Starting"`, `"Running"`.
  - `AuthURL`, `TailscaleIPs`, `Health` ([]string), `CertDomains` ([]string).
    - Inference, UNVERIFIED: an empty `CertDomains` means HTTPS is not enabled.
  - `Self` (PeerStatus): `DNSName` (FQDN **with a trailing dot**, e.g. `pc.tailXXXX.ts.net.`), `HostName`, `TailscaleIPs`, `Online`, `OS`, `UserID`, `Tags` (omitted if empty).
  - `MagicDNSSuffix`: **deprecated**. Use `CurrentTailnet.MagicDNSSuffix` instead.
  - `CurrentTailnet` {`Name`, `MagicDNSSuffix`, `MagicDNSEnabled`}. It is nil when not connected.
  - `Peer` (map keyed by public key) and `User`.
  - The URL to show the user is `"https://" + strings.TrimSuffix(Self.DNSName, ".")`.

## 3. Headers added by Serve

Sources: kb/1312 (Jan 20, 2026) and the `serve.go` source linked in section 1.

- **Identity headers:** `Tailscale-User-Login` (e.g. `alice@example.com`), `Tailscale-User-Name`, `Tailscale-User-Profile-Pic`, plus `Tailscale-Headers-Info`. Non-ASCII values may be RFC 2047 "Q"-encoded.
  - These are not on every request. They appear only when the request comes from a tailnet user, including someone you shared the device with, and comes through Serve.
  - They are **absent** for Funnel traffic: there Serve sets `Tailscale-Funnel-Request: ?1` and stops. They are also absent from **tagged** source devices (`node.IsTagged()`) and when WhoIs fails.
- **Spoofing:** Serve always **deletes** any incoming `Tailscale-User-Login`, `-Name`, `-Profile-Pic`, `Tailscale-Funnel-Request`, `Tailscale-Headers-Info` and `Tailscale-App-Capabilities` before setting its own values.
  - They can be trusted only if the backend listens on 127.0.0.1. Otherwise anyone who can reach the port directly can forge them; the docs recommend localhost-only.
- **Forwarding headers:** `X-Forwarded-For` (the tailnet source IP, 100.x), `X-Forwarded-Host` (the incoming Host), and `X-Forwarded-Proto: https` (when TLS).
  - The `Host` header passes through unchanged to TCP backends (e.g. `pc.tailXXXX.ts.net`), so any Host allow-list in the Windows app must accept the `.ts.net` name.
  - `Tailscale-App-Capabilities` needs v1.92+ and `--accept-app-caps`.

## 4. Serve vs Funnel, and keeping Funnel off

- **Serve** is reachable only from your tailnet (and devices you shared it with), and access-control rules apply. **Funnel** publishes to the public internet, to people without Tailscale, on ports 443, 8443 or 10000 only. Funnel needs v1.38.3+, MagicDNS, HTTPS, and the `funnel` node attribute in the tailnet policy file. Source: https://tailscale.com/kb/1223/funnel, validated Jan 20, 2026.
- "A port can't be used for Serve and Funnel at once. The most recent command determines" which one applies (kb/1312). Running `tailscale serve ...` on that port makes it private again.
- **Default state:** the two docs pages disagree.
  - kb/1312 says "Funnel is enabled by default. You can turn it off."
  - kb/1223 says Funnel is disabled by default; enabling it through the CLI adds a policy that lets `autogroup:member` use it.
  - Likely reading (UNVERIFIED): newer tailnets' default policy already contains `"nodeAttrs":[{"target":["autogroup:member"],"attr":["funnel"]}]`.
- **Making sure Funnel is off:**
  1. Run `tailscale funnel reset`, or `tailscale funnel --https=443 off`.
  2. Check `tailscale funnel status --json` and `tailscale serve status --json` for no `AllowFunnel` entries.
  3. Optionally remove the `funnel` nodeAttr in Admin console > Access controls.
  4. The app should never call `tailscale funnel`.

## 5. Plans and the iPhone app

- **Personal (free) plan:** $0, up to **6 users**, **unlimited user devices**, 50 tagged resources, 3 ACL groups. Source: https://tailscale.com/pricing?plan=personal, fetched 2026-12-04.
  - The April 8, 2026 pricing change retired Personal Plus and raised the free plan to 6 users. Source: https://tailscale.com/blog/pricing-v4.
  - Whether Serve and HTTPS are explicitly listed on the free plan: UNVERIFIED (the checkmarks didn't render). In practice both are documented features with no plan restriction stated.
- **iOS VPN On Demand** (app 1.48+). Source: https://tailscale.com/docs/features/client/ios-vpn-on-demand.md, validated Jan 5, 2026.
  - Path: app > profile picture > **VPN On Demand**.
  - Wi-Fi rules: Always / Only On (SSIDs) / Except On / Never / Do Nothing. Cellular and Ethernet: Always / Never / Do Nothing.
  - With **Do Nothing**, iOS auto-connects when you visit a `*.ts.net` hostname (MagicDNS hostname matching). This fits a web app: tapping the bookmark brings the VPN up.
  - When Tailscale is enabled it already applies a broad On Demand policy that reconnects after reboot, update or crash. Custom rules replace that policy.
  - Only one VPN app can use On Demand at a time.
  - A **Never** rule undoes a manual reconnect.
  - Managed devices can use MDM `AlwaysOn.Enabled`.
  - A native SwiftUI app reaches `https://pc.tailXXXX.ts.net` normally while the VPN is up, with a valid Let's Encrypt certificate, so no ATS exceptions are needed. That last point is my inference.

## 6. Alternatives

- **Cloudflare Tunnel + Access:**
  - A named tunnel with a stable hostname **requires "A domain on Cloudflare"**. Source: https://developers.cloudflare.com/tunnel/get-started/, updated Sep 30, 2026.
  - Access, the login gate, is on the Zero Trust Free plan for up to **50 users**. Source: https://www.cloudflare.com/plans/sase-zero-trust.md (undated).
  - New: **Protected Quick Tunnels**. `cloudflared` 2026.9.3+ with `--allowed-mail` needs no account or domain and uses an email one-time PIN. But the URL is not stable, sessions last at most 4 h, and access ends when the process exits, so it is suited to demos. Source: https://blog.cloudflare.com/protected-quick-tunnels/, Oct 2, 2026.
  - The service still lives on a public hostname, and setup is heavier for a layperson.
- **ZeroTier:** the free Personal plan allows **10 devices**, 1 network and 10 users, for personal use, with no API. Source: https://www.zerotier.com/pricing.md, effective Oct 20, 2026.
  - It has no built-in HTTPS certificate or reverse-proxy equivalent of Serve. You would get plain `http://10.x` and have to bind the app beyond localhost (my inference).
- **Plain port forwarding:** not recommended (my reasoning, no source fetched).
  - It exposes the app to internet-wide scanning. llama-server has no auth unless `--api-key` is set.
  - It needs your own TLS and dynamic DNS, and it often fails behind CGNAT or mobile carriers.
  - It requires binding beyond 127.0.0.1, which breaks the "localhost-only" trust model and lets anyone reaching the port forge the identity headers from section 3.
- **Recommendation for a layperson:** Tailscale Serve.
  - It needs no domain and no router changes. The PC stays private, with automatic HTTPS and identity headers, and the app can bind to 127.0.0.1 only.
  - Setup is: install Tailscale on PC and iPhone, sign in to the same account, enable MagicDNS and HTTPS (the CLI consent link handles this), then run `tailscale serve --bg <port>`.