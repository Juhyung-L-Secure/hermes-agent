# Scout security contracts

[specs.json](specs.json) owns SR confinement, network, startup safeguards, diagnostics, and uncovered broader security promises. Runtime code lives in `../scout_runtime/`. [Browser tools](../browser_tools/README.md) own BR routing and AG/AE action/inspection behavior. [Browser runtime](../scout_runtime/browser/README.md) owns mechanics. [Docker guide](../../../docker/signal-scout/README.md) owns build, run, resource, and cleanup procedures. [History index](../history.md) preserves superseded implementation records.

| Contract | Implementation owner |
| --- | --- |
| SR_001 and SR_002, sandbox and exact owned control | `../scout_runtime/browser/owner.py`, `control.py`, and `chromium.py` |
| SR_004 and SR_005, container separation and disposable lifetime | `../../../docker/signal-scout/browser_run.py` and `../scout_runtime/browser/chromium.py` |
| SR_006 through SR_010, native download policy and configured sizing | `../../../docker/signal-scout/chrome-policy.json` and `../scout_runtime/browser/chromium.py` |
| SR_011 through SR_013, explicit modes and narrow native display access | `../scout_runtime/browser/wayland.py`, `chromium.py`, settings and host run ownership |
| SR_019, browser-only public-web filtering | `../scout_runtime/network/proxy.py`, `firewall.py`, and `urls.py` |
| SR_025, optional ad blocking | `../../../docker/signal-scout/Dockerfile` and `../scout_runtime/browser/chromium.py` |
| SR_003 and SR_022 through SR_024, persistent best-effort diagnostics | `../scout_runtime/runtime_logging.py`, `process_output.py`, browser runtime, and host `browser_diagnostics.py` |
| Parsed operating settings and read-only delivery | `../scout_runtime/settings.py` and host run ownership, paired with BT_004 and BT_006 |

## Container and control boundary

Hermes and pinned native helper run in `scout`. Chrome and trusted launcher run in disposable `browser`, without shared PID, mount, or network namespace. Browser has no Hermes runtime/auth/log volume, personal host folder, Docker socket or writable artifact mount. Its operating file is read-only. Explicit local headed debugging additionally allows the single Wayland socket under SR_012. Headless receives no display mount. Chrome runs non-root with sandbox, read-only root, dropped capabilities, no-new-privileges, and bounded anonymous `/tmp`.

Trusted host locks one run, refuses existing or stopped Scout/browser containers, and verifies exact Docker ID/project/service/run labels and readiness. Create/start failure cleanup resolves only exact attempted name/project/service/current-run match. Launcher starts one fresh child/profile, proves socket inode owns loopback CDP, and opens relay accepting only Hermes IP and forwarding only to owned endpoint. Exact host, port, and browser UUID path must match non-redirecting discovery. Child exit closes relay. The launcher does not autonomously respawn, attach externally, fall back, reuse, or adopt another browser. Mission-owned repair follows the separate lifetime rules below.

Actual `chrome://sandbox` must attest PID/network namespaces and seccomp-BPF before browsing. Failure stops startup without disabling sandbox. Healthy HTTP discovery cannot override observed action-driver CDP loss. Source-IP checks are not cryptographic authentication. Authorized trusted code can reach control. Compromised Chromium, kernel, Docker, or host remains trust risk.

## Download, sizing, and headed safeguards

With `browser.ad_blocking` enabled, Scout loads one external extension. The image build verifies uBlock Origin Lite and uses its [path-based ID](https://chromium.googlesource.com/chromium/src/+/main/components/crx_file/id_util.cc) for the [Basic filtering policy](https://github.com/uBlockOrigin/uBOL-home/wiki/Managed-settings). When you upgrade, check that the release still uses a path-based ID and opens no extra tabs. Turning off ad blocking disables external extensions. Chrome's built-in components remain available. The firewall, proxy, and download restrictions apply in both cases.

Chrome writes its [index of network rules](https://chromium.googlesource.com/chromium/src/+/refs/heads/main/extensions/browser/api/declarative_net_request/README.md) under `/opt/scout/ubol/_metadata`. Only that part of the extension directory is writable. Its private, non-executable tmpfs can use up to 32 MiB within the existing browser memory limit. Removing the browser discards the index.

Chrome for Testing loads root-owned `0444` policy at `/etc/opt/chrome_for_testing/policies/managed/scout.json` with `DownloadRestrictions: 3`. Startup trusts the installed policy. Its temporary sizing connection closes before readiness. Controlled download tests prove actual cancellation. Policy persists for fresh default-context tabs and popups without another context or filter. HTML, images, audio, and video still load. Save Page and print-to-PDF remain outside policy. Native canceled download leaves browser healthy.

`browser.viewport` sets initial main contents and browser-wide scale. Startup sends `Browser.setContentsSize` and launch-time device scale configuration without polling readbacks. Normal tabs share window. Popups retain native size and shared scale/download/network protections. No per-tab emulation, later resize, continuous guard, or all-window sizing guarantee exists.

Explicit `browser.mode` selects headless production or native local WSLg headed debugging. Headless does not require or receive display access. Headed receives exactly one validated read-only Wayland socket bind. Host resolves its canonical WSLg location and fixes the grant with run configuration. The display-input boundary rejects unrelated sockets and symlink escapes before constructing the browser grant. Missing display fails without fallback. Chromium gets a private runtime directory, without host X11, full runtime directories, PulseAudio, GPU devices, extra capabilities or host networking.

This headed-only connection intentionally exposes the host display service to the browser container. A read-only socket mount does not prevent socket communication. There is no VNC listener, published viewer port or viewer credential. Human input reaches actual Chromium and can stale original Scout references, which ordinary action checks reject. Closing the native window closes the browser and follows existing browser-loss handling.

## Browser network boundary

Browser shares `firewall` namespace at `.4` on internal `172.30.242.0/29`. Proxy `.2:3128` accepts only browser. Hermes `.3` keeps own namespace and direct outbound/DNS access. Scout does not enforce Hermes host/LAN isolation. Hermes reaches private relay `.4:9223`, which forwards only to owned `127.0.0.1:9222`. Remaining browser IPv4/IPv6/direct DNS defaults to deny. Browser cannot initiate into Hermes, host/LAN, metadata, direct Internet, or DNS.

No viewer bridge or host-published Scout port exists. The local headed display grant uses a UNIX socket and adds no IP-network exception. Supplied Compose declarations configure the deployment topology.

Raw URL validation checks HTTP(S) syntax and rejects embedded credentials. Proxy owns fresh DNS, every-answer classification, numeric connect, and actual-peer checks. Mixed public/private answers fail. New connections resolve again. Existing connections stay pinned. Only public HTTP:80 and opaque HTTPS CONNECT:443 pass. TLS remains end-to-end verified without MITM. Forbidden main navigation fails. Embedded requests fail individually while public document can survive.

Forced proxy includes loopback webpage HTTP, WebSocket, frame, fetch, and image requests. Pages cannot reach known live relay/raw-CDP paths. Real boundary tests require completed failures, unchanged listener `PassiveOpens`, and before/after trusted positive controls. Direct probes cover Hermes, host/LAN/metadata, public Internet, DNS, and management endpoints.

## Lifetime and cleanup limits

Normal mission completion and surfaced hard stop remove the exact run-owned browser/container/profile. Second claimant leaves first untouched. Helpers, images, auth, and log volumes remain. Launcher, Hermes, Docker, or host loss has no independent teardown guarantee. Confirmed control loss permits configurable bounded same-browser reconnect. After confirmed browser loss or [failed tab recovery](../scout_runtime/browser/README.md#recovering-an-unresponsive-page), Scout can request automatic replacement. The host verifies ownership and enforces the same permission and mission limits as for an explicit `restart`. Each replacement verifies the actual sandbox, invalidates references and reports lost tabs/session state; it preserves the captured configuration and browser protections. Contained ownership/protection failure blocks ordinary browser actions and replacement and enters bounded report-only mode. Unavailable control with no eligible repair also enters bounded report-only mode. Operator cancellation, unrecoverable runtime loss, the absolute mission deadline, and uncontained execution retain hard-stop precedence. The mission-private authenticated Unix socket is mounted into Scout only, with no browser control/auth/log mount, public listener or Docker privilege. Abandoned requests cannot publish a later generation, and captured old cleanup cannot remove the current one. No watchdog, orphan adoption or automatic sweep exists. Operator must inspect exact ownership before deliberate cleanup. Auxiliary reconnect/degraded policy and selected-tab closure remain deferred.

## Logs and diagnostic boundaries

Native Hermes diagnostics preserve logger names, formatted messages, session context, exceptions, and stacks under native secret redaction. Scout WARNING console uses same native redactor. Other handlers retain own formatters. Native/backend logs may retain URLs, request/evidence/response content, provider errors, and SDK DEBUG records. Native redaction does not guarantee removal of all sensitive content.

Protection event producers retain timestamp, level, component, and fixed class. They omit raw browser/CDP arguments/results, screenshots, bodies, cookies, credentials, secret configuration, and provider exceptions. Focused SR_022 action diagnostics record phase, timing, and original technical errors without full packets or website bodies. [Browser diagnostic mechanics](../scout_runtime/browser/README.md#diagnostics) describe exact observations and transport.

Hermes writes `agent.log` and `errors.log` at `/var/lib/scout/logs`. Proxy/firewall write `proxy.log`, `firewall.log`, and proxy-side `browser.log` at `/var/log/scout`. All three services share writable `scout-logs` volume and can access its files. Browser has no log-volume mount. Renamed firewall appends to `firewall.log`, which may retain older Hermes-firewall events. Historical `browser-firewall.log` and backups remain unchanged.

Scout Docker log driver remains `none`. Browser uses bounded temporary Docker output without persistent mount. Host collects only verified current run through final teardown. Native host redactor processes complete raw text before persistent browser writer. Default rotation is 5 MiB with three backups. Validated settings govern level, rotation, complete-record size, and pending payload. Temporary output is unredacted until container removal and can be lost or evicted. Delivery is best effort, cannot replace action outcomes, and cannot prevent owned closure. Exit 137 or SIGKILL alone does not establish OOM. Original mission disconnect remains unexplained.

## Verification and future promises

Controlled tests use same host lifecycle and Compose, serialized Docker, controlled HTTP/TLS/DNS fixtures, and prior helper-state restoration. They make no model calls or login changes. [Verification map](../../../.agents/skills/verify-scout/features/README.md) names current selections. [Standalone checker workflow](../README.md#validate-spec-links) validates whole owning documents. Valid links prove collection, not passing cases or assertion quality.

SR_015 through SR_018, SR_020, and SR_021 remain incomplete. They retain broader mission identity/policy, untrusted-content handling, media quarantine, secret protection, and Scout-only authenticated-account promises. Current safeguards do not complete whole-mission policy, durable evidence/report storage, or account provisioning.

## Reviewer retirement

Scout retired the safety model that assessed individual browser actions. [Completion review](../README.md#how-scout-decides-when-to-finish) evaluates a proposed answer after research. It has no tools and cannot authorize a browser action. Scout treats observed page content as untrusted data. The researcher still needs permission for purchases, account changes, posts, messages and uploads. Guidance alone cannot enforce website effects. Confinement, network restrictions, native download denial and exact target and focus checks apply to follow-up research too.

Local tag `archive/scout-safety-reviewer-2026-10-29` at `d41fda0016b58a4d1a8bb460999556ca781e9c6d` preserves the old implementation. The [history index](../history.md#retired-reviewer) gives the recovery command. RV_001 through RV_007 and AE_003 remain retired. AG_009 in the [browser contracts](../browser_tools/specs.json) covers startup and actions without an action-level reviewer.
