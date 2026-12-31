# Signal Scout Docker runtime

Run commands from repository root. Requires Linux Docker Engine, Compose with native `include` support, and unused `172.30.242.0/29`. No VPS provisioning.

| File | Responsibility |
| --- | --- |
| `compose.yaml` | Project identity, native includes, shared networks and volumes |
| `services/scout.yaml` | Hermes/driver container, auth/log mounts, resource limits |
| `services/browser.yaml` | Disposable Chromium container, sandbox and resource limits |
| `services/{proxy,firewall}.yaml` | Browser policy, public-web proxy and helper limits |
| `Dockerfile` / `Dockerfile.dockerignore` | Pinned images, driver/browser archives, source inclusion |
| `config.yaml` | Runtime operating settings |
| `chrome-policy.json` | Root-owned native mandatory Chrome for Testing download policy |
| `browser_run.py` | Trusted host ownership lock, browser creation, exact teardown |
| `browser_smoke.py` | Operator smoke command using the shared browser lifecycle |
| `mission_run.py` | Foreground mission ownership and native headed browser launch |
| `discord_control.py`, `discord_session.py`, `discord_board.py` | Discord commands, the owned launcher and the live task image |
| `mission_archive.py` | Private local evidence for each Discord launch and read-only collection for foreground trials |
| `../../plugins/signal-scout/scout_runtime/network/` | Direct `scout_runtime.network.firewall` and `scout_runtime.network.proxy` module entrypoints |
| `chromium-seccomp.json` | Browser container namespace sandbox syscall profile |
| `../../plugins/signal-scout/scout_runtime/` | Importable browser/network runtime, settings/readiness, mission data, and logging |
| `../../plugins/signal-scout/security/` | SR security contracts and confinement/network ownership |
| `../../plugins/signal-scout/browser_tools/` | Separately selected native browser tool and trusted run binding |

## Build, verify, and run deterministic smoke

```bash
docker compose -f docker/signal-scout/compose.yaml config --quiet
docker compose -f docker/signal-scout/compose.yaml build
HERMES_TEST_FILE_TIMEOUT=600 scripts/run_tests.sh tests/signal_scout/integration/test_runtime_config.py --include-integration -q -j 1 --file-retries 0
docker compose -f docker/signal-scout/compose.yaml run --rm -T scout status
.venv/bin/python docker/signal-scout/browser_smoke.py https://example.com
```

Smoke creates fresh browser, attests actual `chrome://sandbox`, navigates operator URL, observes one snapshot, and returns fixed success metadata. No model call, screenshot archive, raw page output, or model browser tool. Denied URL/fatal control/startup failure removes owned browser.

Tests use the same host lifecycle, serialize helpers, restore prior running/stopped state, and retain auth/log volumes. Rotation-changing variants use disposable log volumes. Configured rotation can expire old archives. Controlled HTTP/TLS/DNS fixtures give the existing proxy test-owned public-classified addresses in `11.203.247.0/29` and `2606:4700:ffff:fffe::/64` after route-conflict checks. Their test image and disposable state volume keep controlled peers available after helper recreation. Host `openssl` and `ip` are controlled-network test prerequisites. Native-window checks additionally require WSLg and Windows PowerShell through WSL interoperability. Headless checks need no desktop. One worker serializes shared-stack fixtures; existing 600-second per-file allowance changes no runtime deadline or test selection.

Run standalone link validation separately from test execution using the [plugin checker guide](../../plugins/signal-scout/README.md#validate-spec-links). This checks all promises, including uncovered work, without executing test bodies or assessing assertions; current missing coverage produces exit `1`:

```bash
spec-checker . --json
```

## Run a foreground research mission

Build once when migrating to runtime configuration, or after source, dependencies, browser, or policy changes. Later configuration edits need no image build. Authenticate the dedicated Scout account with the existing login command first.

```bash
docker compose -f docker/signal-scout/compose.yaml build scout browser proxy
.venv/bin/python docker/signal-scout/mission_run.py "Research why rice became a staple food."
.venv/bin/python docker/signal-scout/mission_run.py --verbose "Research the history of bacon."
```

One command owns one foreground mission. Normal stderr shows browser startup, model steps, proposed actions and activities, browser results, native recoverable warnings, and the outcome. Stdout contains a final answer on success or a labeled partial report on incomplete research. Exit codes are `0` for completed research with a nonempty answer, `1` for execution or cleanup failure, `2` for invalid input, and `130` for handled Ctrl+C. Closing the last Chromium window can trigger automatic browser replacement while a mission is running. Use Ctrl+C in the mission terminal to stop Scout. This stops the owned browser, closes diagnostic observers and restores helpers to their initial state while retaining auth and log volumes.

The launcher counts startup against the combined research and finalization time. If startup consumes that allowance, the launcher skips sending the request. The same deadline bounds delivery and the wait for the mission to finish. Resource creation already in progress and cleanup can take longer.

For `improve-scout` trials the earlier of the mission and trial deadlines applies, even if the supervisor exits. When the trial deadline wins, the launcher cancels the mission and returns `124`. If the supervisor disappears before recording the exit code and cleanup result, those fields remain unknown.

The researcher uses `browser_scout`, `todo_list`, and `scout_report_blocker` to browse, track tasks, and report obstacles. It can also list and read [behavior guides](../../plugins/signal-scout/README.md#research-guidance-lifecycle) with `skills_list` and `skill_view`. Scout loads the required `signal-scout:browser-research` skill before inference. A missing or disabled research guide stops startup.

The [CAPTCHA guide](../../plugins/signal-scout/skills/captcha/SKILL.md) directs Scout to skip real or uncertain access checks. Practice is limited to standalone public forms you explicitly request. If you maintain a separate configuration, remove the retired `scout_mission.max_captcha_practice_attempts` key before starting Scout.

Before accepting a final answer, Scout sends the configured model a text-only [completion review](../../plugins/signal-scout/README.md#how-scout-decides-when-to-finish) request without tools. A reviewer with vision support can spend one additional research request to check an existing screenshot in the same review. The reviewer can also ask Hermes to continue in the same browser. Set `scout_mission.max_review_rounds` to control how many times research can resume. The default is two. Zero still allows the screenshot check and prevents research from resuming.

Review and research share the logical request and time limits in `scout_mission`. Provider retries count separately. Report-only mode rejects browser work, keeps the conversation and tool schema, and prints partial findings with a nonzero exit code. If the model cannot answer, Scout prints an incomplete summary. Operator cancellation skips finalization. Bootstrap `chat` retains its 90-second budget, three iterations and 120-second alarm.

`--verbose` adds configured-level native Hermes diagnostics, new proxy/firewall log content, and current-run browser diagnostics. The host includes browser startup records and continues through browser teardown after Scout exits. Native secret redaction, saved handler levels, and rotation remain configured. Network followers start at current EOF and reopen replaced or truncated files. WARNING diagnostics remain visible in both modes. Verbose mode neither forces DEBUG nor replays older missions. Observer failure attempts a fixed stderr warning and cannot grant browser permission.

For local headed debugging, set `browser.mode: headed` in `docker/signal-scout/config.yaml`, then invoke the same mission command. The next run captures that setting without rebuilding images. Chromium stays in its container and opens a native WSLg window. The host resolves the standard `WAYLAND_DISPLAY` and `XDG_RUNTIME_DIR` environment to an existing WSLg socket. Missing or invalid display fails startup without changing modes. Restore `browser.mode: headless` for production. Headless operation does not require WSLg or a host display.

Select another operating file with `--config /absolute/path/scout.yaml`. Repeated `--compose-file PATH` arguments apply explicit operator overrides in merge order, with the base Compose file first. Each process parses its supplied operating file at entry. Missing or malformed raw settings fail before work. Another active or leftover Scout/browser prevents startup. Host death, SIGKILL, and Docker loss can prevent cleanup. Durable missions, saved stop requests, and resume remain separate work.

## Mission reports

Each foreground mission prints its report directory on stderr. Files remain in `/var/lib/scout/signal-scout/missions/<mission-id>/` on the persistent Scout auth volume after the mission container exits. Starting another mission creates a different directory and preserves previous reports. Discord is not required.

Periodic reports use `periodic/000001.json` and `periodic/000001.md`, followed by numbered pairs. Each report includes the current page, tasks, operational health, token usage and blockers. The timer defaults to 900 seconds. Model and browser callbacks supply metrics without another model request. Totals include observed research, review and finalization usage, plus context compression when Hermes identifies the mission. Scout uses the provider's total when available. A count for just input or just output is partial. Missing usage stays unavailable. Account quota is measured separately.

The mission-only `scout_report_blocker` tool sets and clears researcher-reported website blockers. Runtime blockers remain code-owned. The final `report.json` and `report.md` record the goal, outcome, stop reason, available findings, and measured totals. Research instructions request findings, conclusions, useful recommendations, and gaps without citations. The formatter preserves the model answer and adds no reference list. Handled cancellation writes known terminal state without another model call.

Configure `scout_reporting.interval_seconds`, `page_timeout_seconds`, and `shutdown_timeout_seconds` in the operating file. Defaults are 900, 2, and 5 seconds. The page observer uses a separate read-only browser connection. File writes replace complete documents independently. Storage failure appears in native logs and stderr. Process or host loss can prevent final output.

### Send reports to Discord

Choose a private text channel whose members can see the research request, page URLs, task list, and findings. Give the bot permission to view the channel, send messages, and attach files. Report delivery works without the optional controller.

1. Use the project's Python environment for the launcher. It includes `python-dotenv`.
2. In the checkout that launches the mission, put `DISCORD_BOT_TOKEN=your-bot-token` in the ignored file `docker/signal-scout/.env.local`. Keep this file private.
3. Set the destination in `~/.config/signal-scout/config.yaml`. Replace the example with the channel ID. Leave the ID in quotes.

   ```yaml
   platforms:
     discord:
       home_channel:
         chat_id: "123456789012345678"
   ```

4. Run a foreground mission as usual. For a named worker, use its own `--environment` file. Use `--no-discord` for a local-only mission. Runs with an explicit `--compose-file` also stay local.

The first dashboard is due after 15 minutes by default. If a dashboard is too long for one message, Scout attaches the full Markdown. A mission that finishes sooner sends only the outcome and `report.md`. Handled cancellations, failures, and incomplete missions also send their saved final reports.

Scout saves each report before sending it. If delivery falls behind, Scout keeps the newest pending dashboard and gives the final report priority. All saved dashboards stay on disk. If Discord rejects a message or times out, check stderr and read the saved report. Scout does not retry a post that might already have reached Discord.

### Control a mission from Discord

Use the same application, bot token and report channel as above. **Anyone with access to the control channel can spend Scout's model quota, change the goal or stop a mission.** Set channel permissions accordingly. Install the bot with application commands enabled. Leave Discord's Interactions Endpoint URL empty. The controller listens through the [Discord Gateway](https://docs.discord.com/developers/events/gateway).

The task board and commands use the report channel by default. To use a different text channel on the same server, add `control_channel` next to `home_channel` in `~/.config/signal-scout/config.yaml`. Both channels need the bot permissions listed above.

```yaml
platforms:
  discord:
    home_channel:
      chat_id: "123456789012345678"
    control_channel:
      chat_id: "234567890123456789"
```

Build Scout and sign in to its model account as for a foreground mission. Include `--extra discord` when creating the host Python environment. The following example creates a new environment. Use a fresh output directory.

```bash
python -m pm.build_env --source . --out "$HOME/.local/share/scout-discord" --group dev --group test --extra all --extra trace-upload --extra discord --no-install-project
"$HOME/.local/share/scout-discord/bin/python" docker/signal-scout/discord_control.py
```

For a [named worker](#use-a-named-development-worker), add `--environment /absolute/path/to/environment.json` to the second command. Run one controller for the bot. Keep that process running while you want to receive commands. It registers the server's `/scout` commands. A connected bot can be idle between missions.

When upgrading to private mission reviews, let the current mission finish and stop the controller. Rebuild the Scout images and restart the controller from the same checkout. Older Scout images reject the mission ID that the updated controller sends.

| Command | Result |
| --- | --- |
| `/scout status` | Check the current phase and task progress. |
| `/scout start request:Research the history of ham` | Start a mission if the controller is free. |
| `/scout change request:Focus on how refrigeration changed ham production` | Replace the goal while keeping the same browser, conversation, tasks and remaining budget. |
| `/scout stop` | Request cancellation. Wait for cleanup before starting again. |

The buttons on the board use the same commands. Start and Change open a form. Enter the complete new goal when changing direction. A queued change can wait for a tool batch to finish. Check the board for the active goal. A task can be marked done before the completion review accepts the research.

The board updates in place when Scout changes its task list. It can skip intermediate edits when Discord is slow. The periodic dashboard and final Markdown still go to the report channel. The controller only operates missions it starts. It cannot take over an independently launched CLI mission or resume a mission after a host crash.

### Review a Discord launch locally

The controller saves each launch under `$XDG_STATE_HOME/signal-scout/mission-reviews/PROJECT/MISSION_ID`. The default state directory is `~/.local/state`. The main project is `signal-scout-bootstrap`. For a worker, use the exact project from `worker_env.py prepare`.

Ask the nominated worker to `$improve-scout review new Discord missions`, or inspect one launch offline from the checkout.

```bash
.venv/bin/python -I .agents/skills/improve-scout/scripts/archive.py latest --project signal-scout-bootstrap
.venv/bin/python -I .agents/skills/improve-scout/scripts/archive.py MISSION_ID --project PROJECT --steps 1 3
```

The controller creates a private folder before launch. After cleanup, a network-disabled collector uses the observed Scout image to read just that mission's directory. It accepts only regular files up to 8 MiB each. A missing ownership confirmation, mismatched request, or damaged record leaves a gap. The board can show the final result while the export finishes.

| Local file | How to read it |
| --- | --- |
| `receipt.json` | `starting` means the export has yet to finish or the host stopped. The controller replaces the receipt last with `complete` or `partial`, file hashes, and any gaps. Check the launch outcome, cancellation, and cleanup separately. The host cannot confirm report delivery. |
| `summary.json` | Bounded excerpts from the original request, applied request, tasks, findings, stop reason, and limitations. Links and suspected secrets are filtered. Check `omissions` for redacted or unavailable fields. |
| `events.jsonl` | Ordered mission events. An interrupted mission may have only a prefix. A queued goal changes the evaluation only after Scout applies it. |

Keep these files private. Excerpts can contain sensitive information and untrusted text. The launcher's OS account owns the folders (`0700`) and files (`0600`). Workers on that account share its permissions. Allow the nominated worker to read only the selected exports. The controller never posts these files to Discord. They stay local until you remove them. Check the controller's stderr for storage errors. The original reports stay on Scout's private volume.

### Verify which revision ran

The receipt records the host revision when Git reports the same revision and dirty flag at controller startup and mission launch. `host_dirty` covers tracked and untracked Python sources under `docker/signal-scout` and `plugins/signal-scout`. Restart the controller after changing its code. The receipt also records the observed Scout and browser image IDs, the model, reasoning effort, browser mode, and mission limits when known. If a replacement browser has a different or unknown image ID, the receipt omits the browser ID for the whole mission.

To confirm an image fix, keep a separate private build receipt with the successful build and verification results. Record the full Git `revision`, the build tree's `dirty` flag, and the `images` object with the exact `scout` and `browser` IDs from the [worker verifier](../../.agents/skills/verify-scout/SKILL.md). Keep any source diff and its hash with the build receipt. Use a clean, verified revision and match both IDs to the launch. If the build record is missing or the IDs differ, deployment remains unconfirmed.

## Ownership and lifetime

Host helper locks one run, rejects existing containers, starts healthy helpers and creates one run-labelled browser. Exact Docker ID/project/service/run labels and newly owned Chromium listener are checked before passing endpoint to Scout. Launcher checks its child listener and sets main-window contents before readiness. Scout checks discovery and actual sandbox before browsing. Redirects and wrong or stale endpoints fail closed. Create/start failure cleanup resolves exact attempted name/project/service/run, verifies full ID and removes only current owner; foreign collisions/old runs remain untouched.

Scout owns the pinned `agent-browser` driver for operator commands and a private CDP session for browser actions. Hermes supplies the browser supervisor. [Browser runtime mechanics](../../plugins/signal-scout/scout_runtime/browser/README.md#native-owner-and-action-session) describe startup, control checks, and cleanup. Confirmed action-driver loss may reconnect the same owned browser. Scout may replace a lost browser or one that fails the [fresh-tab check](../../plugins/signal-scout/scout_runtime/browser/README.md#recovering-an-unresponsive-page). Automatic and explicit restarts share the same host and mission limits. Missing replies and ordinary page failures return facts to Hermes. Existing auxiliary-supervisor reconnect policy remains unchanged.

One run uses one fresh anonymous default context for tabs/popups; no incognito/additional contexts. Fresh container/process/profile every run and after owned replacement. Replacement invalidates all references and loses tabs and session state; the interrupted action is never replayed. Normal/fatal end removes only owned browser/temporary state. Helpers/images/volumes remain; browser has no Hermes runtime/credentials or shared writable artifact mount.

**Cleanup is not guaranteed if Hermes, the launcher, Docker, or the host disappears. A browser may remain running and require manual cleanup. No watchdog, orphan adoption, or automatic sweep is implemented. Recovery operates only while the current mission launcher retains exact ownership.**

Inspect a leftover before removing it. These commands identify exact ownership; substitute the inspected full ID, never a wildcard or unrelated container:

```bash
docker ps -a --filter label=com.docker.compose.project=signal-scout-bootstrap --filter label=com.docker.compose.service=browser
docker inspect FULL_BROWSER_CONTAINER_ID --format '{{.Id}} {{json .Config.Labels}} {{.State.Status}}'
docker stop -t 5 FULL_BROWSER_CONTAINER_ID
docker rm FULL_BROWSER_CONTAINER_ID
```

Confirm no run still owns that browser before manual removal. Use configured `scout_lifecycle.shutdown_timeout` if changed from five seconds. Never add volume deletion. Existing/leftover browser prevents a new run until explicitly resolved.

## Enforced boundary

Four services remain `scout`, `browser`, `firewall`, and `proxy`. Hermes `.3` has own namespace and direct outbound/DNS connectivity. Browser shares firewall namespace `.4` and can reach browser-only proxy `.2:3128`, necessary replies, and narrow local relay/launcher control. All remaining browser IPv4/IPv6/direct DNS defaults to deny. Hermes host/LAN isolation is not enforced.

Control path is `scout (.3) → browser relay (.4:9223) → Chromium loopback (127.0.0.1:9222)`. No Scout service publishes a host port. CDP remains unpublished. Proxy admits public HTTP:80 and opaque HTTPS:443 after DNS, every-answer, numeric-connect, and actual-peer checks. TLS remains end-to-end verified.

Chrome uses installed native mandatory download policy. Startup checks actual sandbox availability and sets initial main-window size. Tabs share default context and normal window sizing. Popups retain own size. Source-IP checks are not cryptographic identity. [Security contracts](../../plugins/signal-scout/security/README.md) give exact confinement, forced-proxy, policy, sizing, and trust limits. Compromised browser/controller, Docker daemon, or kernel remains trust risk.

Both applications run UID/GID 10000, read-only root, zero capabilities/no-new-privileges. Browser retains namespace/seccomp-BPF sandbox, 1 GiB tmpfs, 3,000,000,000-byte memory+swap, no CPU quota, 1,024 PIDs. Hermes: 1 GiB memory+swap, 1 CPU, 512 PIDs. Each helper: 256 MiB memory+swap, 0.5 CPU, 128 PIDs; limits are per container. Firewall initially needs NET_ADMIN/SETUID/SETGID/SETPCAP, then drops all capabilities/runs UID10000; Docker healthcheck retains startup identity.

Pins remain `agent-browser 0.26.0`, Chrome for Testing `153.0.8010.36`, verified archives and existing base digests. Browser includes hash-verified `websockets==15.0.1` and no Hermes runtime or credentials. Headed debugging uses the host WSLg Wayland service without a separate virtual display or VNC stack. Browser seccomp derives from Playwright v1.58.2 commit `ce480a952553175eae75342aad2c5e86cdf2cbba`, with in-user-namespace `chroot` allowed. SQLite retains upstream WAL-reset fix. Build downloads are distinct from restricted runtime networking.

## Settings and logs

Edit `docker/signal-scout/config.yaml`, then start the next mission or browser run. Each owned run captures validated bytes after taking the project lock and refusing existing Scout/browser containers. It atomically publishes one private file at `~/.local/state/signal-scout/PROJECT/config.yaml` and gives all four services the same read-only Compose config at `/opt/scout/config.yaml`. For configuration delivery, only that file crosses the host filesystem boundary. An explicitly headed browser additionally receives the narrow Wayland socket grant described below. Headless and other services receive no display grant. The Scout auth volume retains `/var/lib/scout/config.yaml` as a symlink to that canonical file. Images contain no operating-config fallback.

Both helpers are recreated for each owned run, even when settings are unchanged. Each helper clears its ready marker before startup and publishes it after successful binding or rule installation and privilege drop. The host waits for actual running health. The original operator file remains editable. In-place edits and atomic replacement affect the next run only. Diagnostics also use the entry-captured settings.

The private project file remains after cleanup because running or stopped helpers need its backing source for later restarts. Temporary Compose overrides are removed after final diagnostics and helper-state restoration. Constructor-only inventory and doctor create no snapshot and mutate no helpers. The next owner replaces the slot only while holding the existing lock with no Scout/browser present. Ordinary host/filesystem/Docker failures or forced termination can prevent publication or cleanup. There is no watchdog, object collector, or hot reload.

Raw Compose `status`, `login`, `chat`, and helper commands receive the default file directly as a read-only named config. Raw long-running helpers retain startup settings. Recreate them after editing their source. Use the owned mission/browser launcher for a fixed cross-service run. Edit resource limits in the corresponding service YAML and recreate containers. Docker addresses, subnet, and port mappings must match `scout_network`. The host uses the supplied Compose declarations. Application ports and Python network rules derive from `scout_network`.

| Application settings | Defaults |
| --- | --- |
| `logging.level/max_size_mb/backup_count` | INFO / 5 MiB / 3 |
| `scout_diagnostics.max_record_bytes/max_pending_bytes` | 65536 / 1048576 bytes |
| `agent.api_max_retries` | 6 native application attempts per model request: initial plus 5 retries |
| `browser.command_timeout/scroll_pixels` | 60 seconds / 500 pixels |
| `browser.request_timeout/capture_timeout` | 400 seconds for the whole request / 3 seconds for best-effort capture |
| `timeouts.tools.sequential_call` | 420 seconds, native outer backstop |
| `scout_recovery.strategy` | `reconnect_then_restart`; alternatives `reconnect` and `restart` |
| `scout_recovery.reconnect_attempts/restart_attempts/attempt_timeout` | 2 reconnect attempts / 1 restart attempt / 30 seconds per repair attempt |
| `scout_recovery.max_replacements/max_repair_seconds` | 2 actual replacement admissions / 120 cumulative repair seconds |
| `scout_mission.max_consecutive_failures` | 5 operational failures; ordinary format/stale/page rejections excluded |
| `scout_mission.research_model_requests/research_seconds` | 100 logical model requests / 3600 seconds |
| `scout_mission.finalization_model_requests/finalization_seconds` | 2 logical model requests / 60 seconds |
| `scout_review.max_observation_chars` | 65,536 characters of text per browser observation, including separators between labels |
| `scout_review.max_records` | 256 most recent browser records, including any screenshots retained with them for review |
| `scout_review.max_evidence_chars` | 96,000 characters for the entire JSON evidence array, including metadata and escapes. Scout sends a requested image separately from the JSON. |
| `browser.observation_timeout` | 30 seconds for `DOMContentLoaded` after the browser acknowledges navigation |
| `browser.interaction_observation_timeout` | 0.25 seconds to detect navigation after a click, keypress, or screenshot-based mouse action |
| `browser.page_update_timeout` | 10 seconds to check the selected page for changes before a research model call |
| `browser.navigation_retries` | 1 additional explicit-navigation attempt after ordinary loading error |
| `browser.mode` | `headless` in production, `headed` for local WSLg debugging |
| `browser.ad_blocking` | `true` enables uBlock Origin Lite in Basic mode |
| `browser.viewport.width/height/device_scale_factor` | 1280×720 main-window CSS contents / browser-wide scale 1 |
| `scout_lifecycle.startup_timeout/control_connect_timeout` | 20 / 2 seconds |
| `scout_lifecycle.shutdown_timeout/smoke_timeout` | 5 / 120 seconds |
| `scout_proxy.dns_timeout/connect_timeout/idle_timeout` | 5 / 10 / 60 seconds |
| `scout_network` | Restricted subnet/.2/.3/.4, proxy3128/control9222/relay9223 |

Use positive integers for the three `scout_review` settings. Set `max_evidence_chars` to at least 256 so the reviewer can receive the latest outcome and an omission count. The goal, draft, task list and previous review feedback are outside that limit.

Scout filters advertising requests in both browser modes, including when the operating file omits `browser.ad_blocking`. Basic mode can leave empty ad spaces on the page. If a site breaks or you need to inspect its ads, set `browser.ad_blocking` to `false` before the next run. A replacement browser keeps the original run's setting.

The browser image includes a fixed [uBlock Origin Lite release](https://github.com/uBlockOrigin/uBOL-home/releases). To update the filter lists, update the Chromium archive and its SHA-256 digest in the Dockerfile, rebuild the images, and rerun the `SR_025` tests. Changing the setting alone needs no rebuild.

Command timeouts are integers from 1 through 120 seconds. Proxy/lifecycle timeouts range from 1 through 300 seconds. Log size ranges from 1 through 1024 MiB, backup count from 1 through 20, and level is DEBUG, INFO, WARNING, or ERROR.

Scout limits each Codex model call attempt to 30 seconds, even when the model is still responding. To change this limit, edit `HERMES_CODEX_HARD_TIMEOUT_SECONDS` in [services/scout.yaml](services/scout.yaml). Each retry gets its own timer.

Hermes `agent.api_max_retries` counts total native application attempts. Value 1 means no retry; value 6 allows initial request plus 5 retries. Scout retains native retries and backoff, and uses mission-scoped middleware plus the native classified-error hook to stop after the configured total, including responses that native validation rejects after transport returns. Exhaustion logs its application-attempt count and ends the mission with failure. Permanent authentication/configuration errors retain native classification. Retry preserves the pending request, conversation prefix and completed browser effects. SDK retries can produce additional wire requests; the application budget does not claim a wire-attempt limit.

All three browser observation timeouts require finite positive numbers up to 120 seconds. The interaction timeout cannot exceed the document timeout. After the browser acknowledges a click, keypress, or screenshot-based mouse action, Scout checks briefly for navigation. If navigation starts, Scout uses the document timeout measured from the same acknowledgment. Browser responses, capture, and cleanup have separate deadlines, so the full action can take longer.

`browser.page_update_timeout` limits only the automatic page check before a research model call. The check also ends if `browser.request_timeout` expires first. If the operating file omits `browser.page_update_timeout`, Scout uses `browser.observation_timeout` for both navigation and the automatic check.

If the document wait expires while the browser remains healthy, Scout returns the current observation as `incomplete` without repeating the action. `browser.navigation_retries` requires a nonnegative integer, initially 1. Booleans and nonintegers fail. Only acknowledged explicit-navigation loading errors permit original-URL retry. [Observation mechanics](../../plugins/signal-scout/scout_runtime/browser/README.md#observations-and-deadlines) preserve current-target checks, bounded retry, and fatal boundaries.

These values are initial engineering defaults, configurable in the operating file. A successful replacement never resets cumulative limits. A spent replacement allowance leaves a healthy browser usable. Failure streak resets only after completed ordinary browser work in a usable state with resolved input. Host bounds mission lifetime by research plus finalization seconds, followed by existing bounded exact teardown. This is an active-run deadline, not a host-death watchdog.

Whole-request expiry requests cooperative cancellation and revokes that request’s dispatch authority; it does not confirm worker termination or undo already admitted commands. Root command admission and revocation share a short gate, never held over network I/O. Already admitted sends can remain in flight. Whole expiry returns capture unavailable; no further observation worker starts under revoked authority. The native outer timeout must retain at least `capture_timeout + 1` seconds of headroom above `request_timeout`. Repair attempts include discovery, handshake, sandbox verification, observation and private cleanup. A live control connection with unavailable capture stays repaired; capture failure alone never causes a restart.

Mission launch exposes an authenticated private Unix socket to Scout only. Fixed requests carry operation, expected generation and deadline; no model-supplied command, path or endpoint reaches Docker. Browser receives no socket, auth/log mount, host listener or Docker privilege. Abandoned RPC closes its socket, preventing late host publication; old cleanup remains bound to its captured generation. Startup settings, helper state and auth/log volumes remain owned by the original run.

Viewport requires positive CDP signed-integer width/height and finite positive numeric scale, never booleans. Missing or invalid values fail parsing. Failed native sizing commands fail startup without fallback. Explicit screenshot captures actual full viewport in memory, including native popup size, without archive.

The shipped `browser.action_permissions` enables the six [vision actions](../../plugins/signal-scout/browser_tools/action-reference.md#vision-actions). An older operating file keeps each missing action blocked. To enable one, set its entry and `screenshot` to `allowed`. Primary-button actions also require `click`. A hold needs both `mouse_down` and `mouse_up`. The wheel needs `scroll` and uses the requested CSS pixel distances.

Lifecycle bounds cover owned startup/control/shutdown/smoke, not research duration or auxiliary-supervisor retries. Docker stop's host deadline adds existing bounded 60-second Docker-command allowance to configured shutdown grace, including supported grace above 60 seconds.

```bash
docker compose -f docker/signal-scout/compose.yaml up -d --force-recreate --wait --no-build --pull never proxy firewall
```

## Watch and control a test browser

Set `browser.mode: headed` in `config.yaml`, then start the next owned run without rebuilding. Chromium opens directly on the local Windows desktop through WSLg. No separate host browser, viewer login or viewer URL exists. Restore `headless` before the next production run.

You can click and type in the actual Chromium window. Manual page changes can stale an original Scout reference. Closing this window closes the actual browser. A running mission follows its configured owned repair policy. Normal owned cleanup closes it too.

Only an explicitly headed browser receives one read-only bind of the resolved WSLg Wayland socket. The host resolves the display input once and supplies this grant with the captured run configuration. Chromium uses its own private runtime directory. Host X11, the whole WSLg directory, PulseAudio and GPU devices are not shared. Headless does not discover or mount a display. This local-debug connection grants access to the host display service, so it differs from the old container-local display boundary. [Headed security contracts](../../plugins/signal-scout/security/README.md#download-sizing-and-headed-safeguards) define the exception.

When migrating a saved operating file, remove `browser.viewer` and `scout_network.viewer_subnet`, `viewer_address` and `viewer_port`. The old viewer transport and its settings are retired. Invalid settings fail validation without a compatibility fallback.

## Diagnostic logs

Active persistent logs are `agent.log`, `errors.log`, `proxy.log`, `firewall.log`, and `browser.log` in the shared `scout-logs` volume. Hermes mounts it at `/var/lib/scout/logs`; proxy and firewall mount it at `/var/log/scout`. All three services have writable access to the same files. Browser has no log-volume mount. Renamed browser firewall appends to existing `firewall.log`, which can contain historical Hermes-firewall events. Historical `browser-firewall.log` and backups stay untouched; no migration or wiping.

Each active file rotates independently, with 5 MiB per current file and three backups by default. One firewall writer remains. Protection events retain timestamp/level/component/fixed event class. These event producers omit raw browser/CDP arguments/results, screenshots, bodies, cookies, credentials, secret configuration, and provider exceptions.

Native Hermes diagnostics preserve logger names, formatted messages, session context, exceptions, and stacks under native secret redaction. Scout's WARNING console uses the native redactor too. Native/backend diagnostics may retain URLs, request/evidence/response content, and provider errors, including SDK DEBUG records. Native redaction does not guarantee removal of all sensitive content. Logging failure is best effort and never weakens enforcement. Scout Docker logging remains `none`.

Browser Docker output uses bounded `local` driver with two 1 MiB files and 1 MiB nonblocking delivery buffer. Temporary output remains unredacted until container removal and may evict records. Host collects only verified current run, applies checkout's native redactor, and writes `browser.log` through verified proxy. No persistent or console raw-output fallback exists if redaction fails. [Diagnostic mechanics](../../plugins/signal-scout/scout_runtime/browser/README.md#diagnostics) describe exact process/relay/container records and writer shutdown.

`scout_diagnostics` bounds complete records and pending user-space payload, not whole-process memory or kernel pipe buffers. Record size is 1024 through 1048576 bytes. Pending capacity is at least twice record cap and at most 16 MiB. Oversized records and overflow drop with attempted fixed warning. Source drainage continues after sink/formatter failure. Configured shutdown allowance bounds observer close and transport cleanup. Host death, Docker loss, forced kill, and buffer eviction can lose evidence. Exit 137 or SIGKILL alone is not OOM proof. Current observations do not diagnose original mission failure.

## Existing subscription interfaces

The existing container commands below stay status-only. The foreground mission command separately supplies trusted action-session binding and explicitly selected `signal_scout_browser` toolset.

```bash
docker compose -f docker/signal-scout/compose.yaml run --rm -it scout login
docker compose -f docker/signal-scout/compose.yaml run --rm -T scout chat
docker compose -f docker/signal-scout/compose.yaml down
```

Login uses native OpenAI device OAuth and dedicated `scout-auth` volume; never mount host credentials. Chat remains bounded status-only `gpt-5.6-luna` / `openai-codex` / low reasoning, no provider fallback. Do not run login/chat for non-generating verification. `down` retains volumes unless explicitly requested otherwise. Historical receipts in `stuff/` remain unchanged. [History index](../../plugins/signal-scout/history.md) preserves old isolation briefs/checkpoint and review plan. Their superseded Hermes-firewall/proxy instructions do not alter current browser-only boundary.

Open work includes independent crash cleanup, supervisor failure policy, selected-tab closure, durable mission/resume, live-provider research completion, and broader IN_001/SR_015/SR_016. [Milestones](../../stuff/milestones.md) retain future outcomes. [Security ownership](../../plugins/signal-scout/security/README.md), [browser contracts](../../plugins/signal-scout/browser_tools/README.md), and [spec validation](../../plugins/signal-scout/README.md#validate-spec-links) distinguish current guarantees, executed proof, and link checks.

The [browser contracts](../../plugins/signal-scout/browser_tools/specs.json) cover action permissions and target checks. Configured actions start `allowed`. A `blocked` or missing entry denies the action. Completion review cannot approve an action or relax confinement, network filtering, native download denial or target checks. The earlier [action safety reviewer](../../plugins/signal-scout/history.md#retired-reviewer) remains retired. Offline checks cannot establish live provider availability, instruction adherence or research quality.

## Use a named development worker

Follow the [pstack base worker instructions](/home/juhyu/skills/pstack/agents/base.md) for checkout ownership, delegation, and integration. This section owns Scout's environment commands. The original checkout is called `main`. Named workers use their operator-supplied names. An absent `PSTACK_WORKER_DESCRIPTOR` alone does not identify `main`.

Use a development interpreter with PyYAML for the host tools and tests. The worker adapter does not install dependencies. Set `HERMES_PYTHON` to the absolute path of that interpreter and use it for the `python` commands below.

To prepare a fresh environment in a linked worktree, run the following commands from the checkout with the Hermes bootstrap Python. The current Hermes lock includes PyYAML through the `trace-upload` extra. Installing the extra does not enable uploads.

```bash
python -m pm.build_env --source . --out .venv --group dev --group test --extra all --extra trace-upload --extra discord --no-install-project
export HERMES_PYTHON="$PWD/.venv/bin/python"
"$HERMES_PYTHON" -c 'import yaml, pytest'
```

Use the worker created by the operator. `PSTACK_WORKER_DESCRIPTOR` is already set inside `pstack worker run NAME`. Outside that session, pass `--worker FILE` to each command. Match the descriptor's worktree and branch to the assigned checkout before choosing the environment. The adapter follows the descriptor's worktree, even if the current directory is different. A delegate editing another checkout needs that checkout's own descriptor and environment.

```bash
pstack worker show otter --repo /path/to/repository --json > /tmp/otter-worker.json
python docker/signal-scout/worker_env.py prepare --worker /tmp/otter-worker.json
python docker/signal-scout/worker_env.py build --worker /tmp/otter-worker.json
python docker/signal-scout/worker_env.py smoke --worker /tmp/otter-worker.json
python docker/signal-scout/worker_env.py test --worker /tmp/otter-worker.json tests/signal_scout/security/test_browser_boundary.py -j 1 --file-retries 0
python docker/signal-scout/worker_env.py stop --worker /tmp/otter-worker.json
```

`prepare` resolves settings, build context, scripts, and test paths from the descriptor's worktree. It reserves durable addresses for that worker on the selected Docker engine and renders a private configuration and Compose override. It starts no containers and builds no images. Worker images, Compose project, auth and log volumes, operating file, browser lock, test lock, and controlled-web fixture networks belong to that worker. The allocator checks Docker networks and host routes, refuses occupied retained addresses, and retains reservations while helpers are stopped. Host CPU, RAM, disk, Docker capacity, and provider quota remain shared.

Current Compose projects use `scout-worker-<worker-uuid-hex>`. Image tags use that project followed by `-runtime:local`, `-browser:local`, or `-network:local`. Resolve actual names from the prepared environment rather than appending the display name yourself. Exact worker and engine labels remain the ownership checks. The original `main` checkout retains its `signal-scout-bootstrap` defaults.

The prepared JSON path appears in `prepare` output. Its `source_root` must be the assigned checkout. Use it with existing entry points when needed.

```bash
python docker/signal-scout/browser_smoke.py --environment /absolute/environment.json https://example.com
python docker/signal-scout/mission_run.py --environment /absolute/environment.json "Research request"
python .agents/skills/verify-scout/scripts/verify.py doctor --environment /absolute/environment.json
python .agents/skills/verify-scout/scripts/verify.py smoke --environment /absolute/environment.json
```

`--environment` carries both Compose files and the operating file. Mission commands reject combining it with separate `--compose-file` or `--config` flags. Raw smoke, mission, and verifier commands require `--environment` inside a worker. Deliberate mission `--compose-file` or `--config` inputs remain available. Main-checkout commands keep their prior defaults. Docker tests from a linked worktree require `--scout-environment=/absolute/environment.json`; they cannot fall back to the main stack. The adapter forwards that option through `scripts/run_tests.sh`.

### Check Scout's Python types

Run this from the repository root with the development environment above. The `discord` extra lets the checker resolve the Discord client. You can run the check without Docker or credentials.

```bash
.venv/bin/python .agents/skills/verify-scout/scripts/check_types.py
```

Ruff checks function parameters and return annotations. ty checks how callers use those types. Both checks cover the Scout plugin, Docker commands, development scripts and tests. A failure in either check returns a nonzero exit code. Run the relevant behavior tests separately.

### Build and verify the changed source

Run `worker_env.py build` after application source, dependencies, Dockerfiles, or baked browser policy changes. Runtime commands use existing images without automatic builds or pulls. A fixture's derived-image build does not refresh the production image beneath it. Reuse images between focused tests when baked inputs are unchanged.

For changes to runtime `config.yaml`, run `prepare` again before the next owned run. No image rebuild is needed. Apply Compose declaration changes through the owned lifecycle. Do not change an environment while its mission or Docker tests are active.

Use the assigned checkout's `scripts/run_tests.sh` for host tests. Use `worker_env.py test` for Docker tests so the harness and selected images match. Select explicit files or `-k` expressions. Keep Docker runs at `-j 1 --file-retries 0`. Follow the project-local [verification skill](../../.agents/skills/verify-scout/SKILL.md) for affected checks. Record the tested source snapshot, environment, image IDs, command, and receipt. Separate workers still share host capacity and provider quota.

### Deliver and retain the worker

Integrate only under the granted authority through one integration owner. After integration, verify the combined source in the target checkout's own environment. Rebuild its images if merged baked inputs changed. Git integration does not move runtime resources. Retain the worker branch, checkout, and unfinished work, then receive accepted main-branch changes deliberately before another assignment.

`stop` refuses active or leftover browser and mission containers. It verifies exact helper ownership and stops only the selected worker's helper IDs. It retains images, volumes, source worktree, branch, and allocation. No automatic deletion or orphan adoption is provided. Test operations retain runner receipts under the environment directory. Failed tests also copy pytest artifacts there before the hermetic runner removes its scratch root; inspect their exact resource owners before manual cleanup.
