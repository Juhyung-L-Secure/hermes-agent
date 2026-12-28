# Scout browser tools and action contracts

Native Hermes tool `browser_scout` forwards proposals to trusted run-owned `BrowserSession`. Separate `signal_scout_browser` toolset leaves bootstrap status-only. This owner holds BR routing contracts and ordinary AG/AE action/inspection contracts in [specs.json](specs.json). [Browser runtime mechanics](../scout_runtime/browser/README.md) explain implementation. [Security contracts](../security/README.md) retain confinement and network guarantees.

| File | Owns |
| --- | --- |
| `__init__.py` | Fixed schema, runtime binding, native registration, and result packaging |
| `action-reference.md` | Complete request syntax and examples, loaded at startup and adopted compaction, supplied after format rejection |
| `specs.json` | Browser tool, action, inspection, and page observation requirements |
| `../scout_runtime/actions.py` | Ordered action vocabulary shared by schema, settings, and parser |
| `../scout_runtime/browser/session.py` | Complete action dispatch, selected page, original refs, private CDP, observations, and terminal closure |
| `../../../tests/signal_scout/browser_tools/` | Native discovery, dispatch, main-model loop, framing, exact effects, and hard stop |
| `../../../tests/signal_scout/security/` | Action/inspection unit and real-browser checks, alongside retained security checks |
| `../../../tests/signal_scout/support/` | Reusable external model transports, browser fixtures, stack, diagnostics, and mission support |
| `../../../docker/signal-scout/browser_run.py` | Trusted host container ownership and exact normal teardown |

## Native binding

Trusted owner starts isolated `Browser`, obtains `browser.session(target_id=...)`, and calls `bind_browser(session, on_fatal=..., action_reference=...)` on native-loaded plugin's `browser_tools` module. Explicitly selected `signal_scout_browser` then dispatches unchanged proposal to captured session. Unbound calls cannot attach or create browser, choose provider, or execute an effect.

One binding is supported. Trusted caller loads the complete nonempty action reference through the registered module's `load_action_reference()` before provider resolution and inference. Missing, unreadable, invalid UTF-8, or empty startup resources prevent inference. `action_reference` accepts loaded text or a getter for the current complete snapshot. Foreground research supplies the last-good snapshot getter. The guide and reference stay fixed between adopted native compactions, which refresh the complete pair before the next inference. Format rejection returns the current last-good reference without rereading files. [Research guidance lifecycle](../README.md#research-guidance-lifecycle) describes placement and refresh failure handling.

Mandatory callable `on_fatal` invokes enclosing `AIAgent.interrupt(hard_cancel=True)`. Fatal dispatch calls callback before return. Later calls on same binding stay fatal. Native registry catches handler exceptions, so throwing or asking model to stop cannot replace callback.

Scope exit marks binding inactive, closes exact session, then releases binding. Session terminal state revokes later calls before browser transport cleanup. Enclosing host `BrowserRun` owns exact container removal. Delayed calls retain captured session, stop callback, and action reference. Each request owns private state and transport; accepted results alone publish references or replacement generations. A native outer-timeout observer revokes only its captured binding/run/call. Delayed work cannot admit further browser commands, while previously admitted sends can remain in flight. It cannot publish state, stop a newer binding or close its resources. Cancellation does not confirm physical thread termination.

Binding must use module loaded by native plugin discovery. Importing another namespace creates another Python module and cannot bind registered handler. No binding-dependent `check_fn` changes tool discovery. Handler checks binding per call. Hermes can normalize the spelling of `browser_scout`. It rejects unavailable tools such as `browser_exec` before dispatch.

Only `browser_scout` can interact with the page. The researcher can also track work with `todo_list`, report obstacles with `scout_report_blocker`, and read [behavior guides](../README.md#research-guidance-lifecycle) with `skills_list` and `skill_view`. The tool schema and system role stay fixed. Ordinary calls and retries preserve the guide and reference until adopted compaction replaces them.

## Requests and outcomes

Model supplies `action`, exact action-specific `args`, and optional progress `activity`. [Packaged action reference](action-reference.md) owns complete syntax and examples. Browser identity, permissions, stop callback, and executor come only from trusted caller. Request parser validates closed grammar and sanitized format rules. Session owns selected page and current observations.

`browser.action_permissions` accepts `allowed` or `blocked`. Canonical configured actions start allowed. Missing entries deny. Unknown actions, extra fields, malformed refs, keys, or URLs reject without proposed effect. `switch_tab` accepts exact existing tab ID. Popups never auto-select. The `scroll` action uses `browser.scroll_pixels`.

The [vision actions](action-reference.md#vision-actions) operate on points in a viewport PNG. Each requires its own permission and `screenshot`. Primary-button actions also require `click`, starting a hold requires `mouse_up`, and `mouse_wheel` requires `scroll`. Wheel distances use signed CSS pixels. Coordinates and distances accept up to ten ASCII digits within the signed 32-bit range. Only distances accept a sign.

One image authorizes one gesture. A rejected proposal that sends no input can be corrected while the view remains current. A confirmed `mouse_down` permits further moves and a release at the last confirmed position. A fresh image replaces the view ID. Changes to the selected document, tab, browser, viewport geometry or scroll position invalidate the view. Page content can still change under a point. An element reference retains the original node identity.

The [visual benchmark](../../../tests/signal_scout/browser_tools/test_visual_benchmark.py) checks a line drawing, tile placement and a grayscale edit in a local browser fixture. The offline test checks the scoring with known gestures. The optional live test gives Scout the goals, records its chosen actions and compares the result with the page state. It uses the worker's model quota. Both commands are at the top of the test file.

`@s` references bind exact original tab/frame/document/loader/node. Click/type check current original node, visibility, iframe owners, projected hit point, and applicable editability/focus. Keypress retains actual focus through cross-origin frames and closed author shadow roots. Page-level key invents no element. No semantic reacquisition, replacement target, action ticket, approval baseline, or staged prepare/commit API exists.

A styled radio button or checkbox can have a separate visible label. A snapshot line such as `label for radio @s1 [@s2]` lets the researcher click `@s2` explicitly. Clicking a hidden input never redirects to its label. Scout checks that the label still targets the original enabled control and that the click reaches the visible label or its text.

Radio buttons and checkboxes show `checked=true`, `checked=false`, or `checked=mixed` when Chromium reports that state in the accessibility tree. A missing state means the selection is unknown. The same snapshot text reaches the completion reviewer.

When Scout inspects embedded pages, it reports any unavailable frame and continues reading the others. Missing required original target or focus rejects before execution. Known inspection/context loss after execution returns incomplete facts and a bounded fresh observation or explicit unavailability. Missing reply alone causes no replay, reload or infrastructure repair. One authority-owned command ledger records preparation, focus, clear, insertion and compound input, including send uncertainty and validated replies. Unknown protocol/Python failures remain unknown and use deterministic triage at `BrowserRequests`. Scout can reconnect to the same browser. A selected page crash or repeated failure to read its main document triggers a [fresh-tab check](../scout_runtime/browser/README.md#recovering-an-unresponsive-page). The host controls every browser replacement, including explicit `restart` requests. Persistent permission blocks unavailable control independently of model compliance. Partial mouse/key input requires a fresh owned browser before further ordinary input, without automatic release or replay. Capture ownership/protection faults block control. Unavailable control with denied or spent repair enters bounded report-only mode; failed containment retains fatal precedence. Session checks owned control and the same private CDP connection before effects. A contained browser failure reaches the next ordinary model call. Accepted fatal dispatch invokes the guarded native hard-interrupt callback. Initial guidance and current tool feedback carry report instructions. Ordinary calls and retries preserve already-sent context prefixes, the system prompt, and tools. Host removes exact owned container and preserves helper state and volumes.

Results retain `status`, sanitized `reason`, `execution_started`, and `data`. Success includes applicable current observation. Rejection permits healthy continuation and no proposed effect. Fatal ends enclosing run. Started means dispatch entered execution, not proof of completed server-side effect. Page actions report the selected target. After a successful interaction on the same document, Scout sends the outcome and any pending changes. Use `snapshot` to read the current controls or confirm a state that the page did not announce. A snapshot can include typed text. Proposal packets are not copied into results.

When Scout rejects a malformed request, it returns `data.error` with `kind` set to `request_format`, a `code`, and the affected `field`. It includes the full retained reference in `data.action_reference`. Scout derives the expected keys from the action grammar and omits submitted values and unknown keys from its diagnostics. Permission, stale-reference, and fatal outcomes keep their existing data. Hermes handles invalid JSON and undeclared top-level parameters before the Scout handler runs.

For format rejections, the adapter copies the sanitized `reason` to the top-level `error` field. Hermes uses that field to recognize the failure and keep the corrective reference when the same malformed request repeats. Native next-request tests cover repeated identical malformed calls, a two-error batch, and history without earlier guidance. Existing native warnings, guardrails, and context-scaled result budgets remain active. Large batches can exceed inherited budgets. The main model chooses the next proposal. Scout does not rewrite or replay rejected requests, call a correction model, or add a retry cap.

## Observations and native feedback

Click, keypress, navigate, and back return the selected target. `data.observation` gives the actual URL, document readiness, and timing for the action. Explicit navigate retains separate `data.requested_url`. Matching initial-document DOMContentLoaded permits early success while media remains pending. Healthy configured observation expiry returns `incomplete` without replay or fatal callback. Ordinary interactions use shorter configured interval. Future delayed navigation remains possible. Each command has independent response deadline. Only explicit-navigation loading errors retain bounded original-URL recovery. [Runtime observation mechanics](../scout_runtime/browser/README.md#observations-and-deadlines) describe matching and retry checks.

Adapter returns raw JSON text. Native `make_tool_result_message` recognizes actual `browser_scout` name, marks external text untrusted, and neutralizes embedded boundary tokens. Same native path frames multimodal text while retaining image parts. No alias, alternate source label, custom warning wrapper, or core change exists.

An explicit `screenshot` checks the selected tab’s main document and asks Chrome for a PNG of the visible viewport. The image includes visible content from embedded pages. Scout skips inspecting those pages individually and sends the PNG to Hermes as a native image. During research a new selected document supplies a text-and-controls snapshot with a viewport PNG when screenshot permission allows capture. The next model request carries the observation as untrusted browser data. Image bytes stay in memory and use the active model's native image format. Offline tests verify the outgoing request format.

The PNG comes with a `viewport` object under `data` for explicit screenshots and in the page observation for automatic captures. It contains the `view` ID and the PNG's pixel `width` and `height`. The text-only fallback omits this object.

Scout uses the navigation result for the initial text snapshot. If the page changes documents later, the monitor captures the new document. It checks the document again before delivery. A changed main document invalidates the observation. A changed child frame produces an omission notice. The observation deadline still applies to the complete request.

Codex can continue an incomplete response with only its own assistant and reasoning items. Scout leaves those items intact and keeps page changes pending until a fresh tool result or user message can carry them.

## Verification and remaining scope

Schema/handler pair with BR_001 through BR_006. Request, effects, observations, and closure pair with AG/AE records in same owner. [Security specs](../security/specs.json) retain SR guarantees. [Browser action recipe](../../../.agents/skills/verify-scout/features/browser-actions.md) selects maintained checks through canonical `scripts/run_tests.sh`, one worker, and zero file retries. [Standalone checker workflow](../README.md#validate-spec-links) checks whole documents independently of execution and assertion review.

Real native integration covers click/key effects, retained typed AX values, explicit PNG, delimiter defanging, blocked/stale continuation, partial frames, contained unknown failure, partial-input fencing, explicit replacement, bounded partial reports, hard stop, and exact host cleanup. BR_006 covers actual research startup to first inference and reference failure before provider resolution. External model doubles prove controlled wiring and effects, not live model correction quality or research reliability.

AG_009 keeps model approval out of browser actions. The [retired safety reviewer](../history.md#retired-reviewer) remains in Git history. [Completion review](../README.md#how-scout-decides-when-to-finish) checks the proposed answer and cannot grant browser permissions. Request supervision handles dispatch revocation and native cancellation. The researcher still has to follow the user's instructions about website effects.
