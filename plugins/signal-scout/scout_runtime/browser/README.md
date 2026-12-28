# Scout browser runtime

`Browser` owns startup and sandbox attestation. `BrowserSession` owns one run's selected page, private CDP connection, original references, complete actions, and observations. Native tool binding and behavioral AG/AE contracts belong to [browser tools](../../browser_tools/README.md). Confinement, network, download, and diagnostic-retention guarantees belong to [security](../../security/README.md). [Docker guide](../../../../docker/signal-scout/README.md) owns operator commands and resources.

## Module ownership

| Module | Owns |
| --- | --- |
| `owner.py` | `Browser`, startup, native operator commands, cached `session()`, cleanup |
| `session.py` | `BrowserSession.dispatch()` and `close()`, selected page, exact refs, frame scans, focus, native effects, observations, terminal state |
| [`results.py`](results.py) | What Scout returns after a browser action, including status, page data, errors and recovery details |
| `request.py` | Closed request grammar and sanitized format rules |
| `mouse.py` | Binds vision actions to a viewport screenshot, converts PNG pixels to browser coordinates and tracks the held mouse button |
| `observation.py` | Captures the selected document and delivers the navigation image and later page changes |
| `lifetime.py` | Native bounded requests and private repair attempts, irreversible dispatch authority, accepted state publication |
| `crashes.py` | Listens for Chrome tab crashes during research and sends them to the browser request owner |
| `recovery.py` | Authenticated owner RPC and validated generation/endpoint descriptors |
| `generation.py` | Dialog supervisor for each owned generation and the pinned operator CLI for the initial browser |
| `sandbox.py` | Direct inspection of actual Chromium protection state at startup and replacement |
| `_errors.py` | Ordinary rejection and required inspection-failure classes |
| `_geometry.py` | Pure polygon clipping and coordinate projection |
| `_cdp.py` | Private CDP transport, command acknowledgment, document observation |
| [`cdp_types.py`](cdp_types.py) | The fields Chromium sends in Chrome DevTools Protocol (CDP) replies and events |
| `chromium.py` | Owned Chromium child/profile/listener, initial window sizing, relay |
| `control.py` | Exact host/port/browser UUID endpoint validation and non-redirecting discovery |
| `wayland.py` | Validated local WSLg socket grant, fixed container endpoint and private child display environment |
| `../actions.py` | Ordered `ACTION_FIELDS` vocabulary and allowed/blocked modes, shared by schema, settings, and request parser |
| `../settings.py` | Raw operating-file parsing at process entry |
| `../process_output.py` and `../runtime_logging.py` | Bounded child-record assembly, nonblocking delivery, component logging, and proxy-side browser writer |

## Native owner and action session

The trusted host's `BrowserRun` creates and verifies the run's browser container. `Browser.start()` opens a private connection to the owned endpoint and reads the PID namespace, network namespace, and seccomp status from `chrome://sandbox`. It restores the blank page and releases that connection before marking the browser ready. The dialog supervisor starts on the owned browser endpoint. The operator smoke command then uses native browser commands to navigate and take a snapshot.

`Browser.session(target_id=None)` creates one cached `BrowserSession` after startup. Trusted explicit page ID must exist. Without an ID, initial page enumeration selects first current page. Repeated calls retain same session, refs, selection, and connection. Conflicting explicit ID rejects. The selection changes when `switch_tab` succeeds or Scout recovers from an unresponsive page. Owned replacement initializes the new generation’s fresh page and reports state loss. Popups never auto-select.

Each supervised request resolves complete operations within private frame/ref/CDP state. A root admission gate records each command before I/O and orders child admission against irrevocable request cancellation; revocation also shuts down its raw sockets. Late results, fatal callbacks and cleanup cannot publish into a continuing request. Cleanup may finish for captured old resources without restoring authority.

Session resolves complete operations within its own frame/ref/CDP state. Click and type retain exact original-node binding through reveal, current visibility, iframe owners, coordinate projection, and hit testing. Typing checks editability and exact focus before replacement and insertion. Keypress resolves actual focus through cross-origin frames and closed author shadow roots, reveals it, and verifies focus again. Page-level keys invent no target. When an action inspects embedded pages, Scout reports any frame it had to skip.

Every dispatch retains existing interruption, readiness, owner discovery, and same-private-connection checks. Native effect checks stay within each operation. `execution_started` marks entry into execution, including read-only operations and close. [Browser outcomes](../../browser_tools/README.md#requests-and-outcomes) define observable rejection and fatal boundaries.

Session close first latches terminal, then closes `Browser`. Owner marks unavailable, disconnects session transport, and cleans native helper in `finally`. Private disconnect never calls owner close. Repeated outer owner cleanup retains native cleanup behavior. Old captured session stays terminal after native adapter unbind and cannot use another run. Host `BrowserRun` separately removes exact container/profile and restores helper state.

`NativeBrowser` runs the image's pinned `agent-browser` for trusted operator commands after sandbox verification. It passes the captured `BROWSER_CDP_URL` through `--cdp` and never selects a local session or installs software. Each browser has a private temporary directory. The driver receives only its home directory, socket directory, and idle timeout. Command output stays in an anonymous temporary file. Cleanup verifies the daemon's executable, socket directory, and process start time before stopping it.

Confirmed action-driver loss may reconnect the same owned browser first. The host counts each replacement against the mission allowance before it starts, retains failed and ambiguous charges and resolves pending creation before another launch. Each request and repair attempt owns its connection and state. Only a live accepted result publishes references or a new generation. Replacement verifies the actual sandbox through fenced CDP, invalidates references and reports lost tabs and session state without replay. A private owner status request lets a later explicit restart adopt an already completed owned generation without another charge. The replacement starts its own Hermes supervisor with the new endpoint and task. Scout detaches the initial driver before publishing the replacement and retires it separately.

## Recovering an unresponsive page

During research, Scout listens for Chrome crash alerts on a separate connection. If the selected tab crashes while Hermes waits for a model reply, Scout can start recovery immediately. The listener leaves browser commands and their replies on the action connection. It ignores crashes in other tabs and alerts from a browser that Scout has replaced.

The browser request owner runs one operation at a time. A crash alert that arrives during an action must still apply when the action finishes. A working page that has already replaced the crashed document needs no recovery. An ordinary loading delay or a missing frame is insufficient to trigger the check.

1. After a missing page reply, Scout tries a short read of the selected page on a separate connection. It leaves a responsive tab selected. Reloading a page could resubmit a form, so Scout leaves that decision to Hermes.
2. If the page is unusable, Scout opens a blank tab and checks that Chrome can read local HTML there. This check needs no network access. A working tab becomes the new selection. Scout keeps other tabs open and discards references from the old page.
3. If the fresh page also fails, Scout checks for a surviving working page before risking the loss of all tabs. When no page is usable, or the host confirms the owned browser exited, Scout may request one automatic replacement. Ownership, permissions and mission limits still apply.

If recovery changes the selected page while Hermes is thinking, Scout rejects actions planned for the old page. The next fresh observation tells Hermes what happened, even when the new tab is blank. Hermes then decides where to go. Scout never repeats a click, keystroke or navigation as part of recovery. Interrupted mouse and key sequences still require explicit replacement.

## Observations and deadlines

Private CDP associates effect acknowledgments with selected root/session/loader and document readiness. Matching initial-document DOMContentLoaded permits early return while images or application data remain pending. Command-response, document-observation, short interaction-observation, capture, and cleanup deadlines remain independent. Settings and default durations live in [Docker operating reference](../../../../docker/signal-scout/README.md#settings-and-logs).

Missing command replies and known inspection/context failures return incomplete facts with send/acknowledgment, phase, uncertainty and a bounded fresh capture or explicit capture unavailability. Missing reply alone does not trigger infrastructure repair. Whole-request timeout includes cleanup, requests cancellation and revokes dispatch authority; worker termination remains unconfirmed.

Healthy observation expiry returns first current incomplete capture without replay. Only explicit `navigate` loading errors permit bounded retry of copied original URL. Retry revalidates permissions, original selected target, and owned connection. Blocked or stale recovery returns current incomplete observations without another effect. Same-document recovery after loading error remains incomplete. Click, type, keypress, back, and scroll never replay.

Hermes may choose ordinary `reload` after page or renderer failure. Reload attaches the selected owned target and issues `Page.reload` before frame, isolated-world or AX inspection, then obtains bounded fresh observation. No universal automatic page reload is added.

On navigation, Scout takes one text snapshot with references for the new document. The next research request includes that text, a viewport PNG when permitted, and any later changes. If a redirect loads a different document before the request, Scout reads that document and drops changes from the previous one.

On the same page, successful clicks, typing, keypresses, scrolling, and mouse gestures return the action outcome. Following a link to a section of that page or going back to the previous section also keeps the current snapshot. The monitor reports changes to the main document in order, including references for new or changed controls it can still identify. Scout checks each reference against the original element before input. A retry uses the same changes as the original request.

A property change, a canvas update, or a change inside an embedded page may leave no record in the main document. Use `snapshot` for current text and controls, including those in embedded pages. Use `screenshot` for visible content. It verifies the main document and viewport and skips inspecting embedded pages. A history gap or a failed action can still trigger a fresh text snapshot.

## Diagnostics

Action failures record action, preparation/execution/observation phase, monotonic elapsed milliseconds, and original traceback before public error conversion. CDP records method, configured timeout, response receipt, and send/command-response/navigation-load wait state. Native protocol code/message, navigation `errorText`, and selected Runtime exception text/description/class name remain available before callers discard them. Inspection logs original exceptions before generic failure conversion. Expected stale/no-hit detail uses INFO. Other unexpected failures use ERROR. Native canceled-download success produces no ERROR record. No command parameters, complete packets, proposals, screenshots, or website bodies are dumped by these focused diagnostics.

Chromium launcher drains separate stdout/stderr and records child status, received launcher signals, requested child termination, and directional relay EOF/error/cancellation with run-local connection IDs. Socket metadata does not identify whether peer was native helper or private action client. Child status differs from container status. Exit 137 or SIGKILL alone does not prove OOM.

Host `docker/signal-scout/browser_diagnostics.py` continuously collects only verified current container, including startup and final teardown after Scout exits. Private host worker applies native `RedactingFormatter` to complete raw records before single-line encoding. Fixed stdin-only writer runs in verified proxy through `python3 -m scout_runtime.runtime_logging --browser-writer TOKEN`. Each diagnostic generation owns a unique writer token while records retain the mission run ID. Shutdown checks captured token, exact argv, PID and start time; late old shutdown cannot address a newer writer marker. `pre_stop` and `after_stop_attempt` records retain selected Docker status/OOM/error/time fields, or explicit unavailable observation, before removal.

Configured record and pending-payload caps, continuous source drain, nonblocking output, rotation, and bounded close prevent failed diagnostic endpoints from controlling mission outcomes. Unredacted temporary Docker transport is finite and can evict output. Native redaction is not universal content removal. [Security logging contract](../../security/README.md#logs-and-diagnostic-boundaries) owns retention and access. Existing deadlines, retries, results, and closure stay independent of best-effort delivery. Original mission disconnect remains unexplained.

## Native headed debugging

Headless production has no display dependency or mount. Explicit headed mode uses native Wayland to open the owned container's Chromium window through local WSLg. Host `BrowserRun` captures one immutable socket grant with the run configuration. The host resolves external display input once and supplies that browser-only read-only socket. `wayland.py` supplies the shared endpoint and a private runtime directory for Chromium's reconstructed environment. No X11, VNC, remote viewer, display server or separate host Chrome is started.

Native input reaches the actual browser and can stale Scout's original references. Closing the native window closes Chromium and follows existing browser-loss handling. Policy, viewport, sandbox, CDP and cleanup remain owned by their existing code.

## Verification ownership

Action and inspection tests live in `tests/signal_scout/security/test_actions.py`, `test_actions_browser.py`, and `test_inspection.py`. Existing security test directory names remain stable where no collection move is needed. Ordinary reusable doubles and stack/browser/model/mission support live under `tests/signal_scout/support/`, outside collected test modules. Native adapter tests stay under `tests/signal_scout/browser_tools/`. [Verification recipes](../../../../.agents/skills/verify-scout/features/README.md) select actual host/browser routes. Link collection, executed cases, assertion review, and packaged-image proof remain separate evidence.
