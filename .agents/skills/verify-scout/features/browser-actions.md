# Browser actions

Scout's native `browser_scout` tool validates trusted allowed/blocked permissions, resolves exact current targets, executes native effects and returns truthful observations or bounded nonfatal failure feedback. Scout can reconnect after control loss, check a fresh tab after a renderer failure and replace a lost or unusable browser within the mission limits. Exhausted repair and contained ownership/protection failure stop browser work and permit bounded partial reporting. Uncontained execution retains hard-stop precedence. Independent safety-model adjudication is retired. Existing fixtures drive real owned Chromium and native Hermes while replacing external main-model transport.

## Sub-features

- `reviewer-retirement` starts actual research with reviewer settings and policy absent and rejects unexpected auxiliary inference.
- `exact-effects` preserves once-only native click/type/key/navigation, original-node binding, frame geometry and keyboard focus.
- `feedback` returns compact current accessibility text with clickable references and native untrusted data framing. An explicit screenshot returns a viewport PNG.
- `vision-actions` checks that a current viewport image authorizes one gesture. Inspect the actual image dimensions and view ID on both screenshot paths. Verify the canvas drawing and nested scroll position, rejection of stale images, and explicit recovery after a lost release reply.
- `page-observation` checks the initial view, the automatic viewport image when permitted, and ordered changes carried into the next eligible model request.
- `blocked-stale` rejects disallowed or unavailable original targets without proposed effect and permits healthy continuation.
- `failure-feedback` distinguishes action acknowledgment, missing reply and failed observation; returns bounded fresh state or explicit unavailability without assuming a crash.
- `abandoned-request` revokes actual command dispatch and requests native cancellation, while delayed results, fatal callbacks and cleanup remain private to the old request.
- `infrastructure-repair` performs configured bounded same-browser reconnect after confirmed control loss. A healthy fresh tab preserves the browser. A failed fresh renderer with no usable tab or an authenticated browser exit allows automatic replacement. Explicit `restart` remains available when permitted. Verify that the original action is never replayed.
- `idle-crash` holds a model response while Chrome crashes the selected tab. Verify that Scout selects a readable blank tab before the model replies, preserves unsaved text in another tab and rejects both actions from the old reply. Check that Hermes receives the recovery notice and can navigate again.
- `partial-report` disables browser effects after contained ownership/protection failure or unavailable control with no eligible repair, while preserving bounded model requests and time for an incomplete report.
- `mission-stop` stops further work for uncontained execution, operator cancellation, unrecoverable runtime loss, or the absolute mission deadline before existing bounded exact owned cleanup.
- `ordinary-reload` reaches the selected target before DOM/frame/AX inspection when Hermes chooses reload after renderer or page failure.
- `navigation` preserves matching-document readiness, first incomplete observation, no input replay, bounded original-URL loading-error recovery, dropdown/link/Enter/Back and healthy continuation.
- `model-retry` uses native retries/backoff with a configurable application-attempt cap, initially six total attempts, without repeating completed browser effects or changing retained history. SDK wire attempts remain a separate count.
- `format-guidance` preloads complete reference and preserves it after repeated malformed proposals.

## How to get to it (user POV)

Trusted foreground mission uses `.venv/bin/python docker/signal-scout/mission_run.py [--verbose] "research request"`. The mission supplies the shared role, browser-research guide, and action reference. The researcher uses `browser_scout`, `todo_list`, `scout_report_blocker`, `skills_list` and `skill_view`. Adopted Hermes compaction refreshes the guide and reference and restores the exact request when needed. Research and finalization have separate model and time budgets. The operator command uses live inference. The automated checks use offline model transports.

## Driving it with canonical Scout tests

Require current built scout/browser/proxy images, free serialized stack, Docker, host `openssl` and `ip`. Fixtures seed controlled HTTP/DNS pages and use production `BrowserRun`; missing fixture data is failed setup, not permission to change assertions. Keep actual commands, exit codes, selected counts, skips and cleanup receipts outside pytest scratch. Use one worker and zero file retries.

```bash
scripts/run_tests.sh tests/signal_scout/security/test_actions.py tests/signal_scout/browser_tools/test_adapter.py tests/signal_scout/browser_tools/test_vision.py -k 'AG_011 or AG_012 or BR_006 or native_screenshot_envelope' -q -j 1 --file-retries 0
scripts/run_tests.sh tests/signal_scout/integration/test_research_context_delivery.py --include-integration -q -k AG_011 -j 1 --file-retries 0
HERMES_TEST_FILE_TIMEOUT=900 scripts/run_tests.sh tests/signal_scout/browser_tools/test_vision_integration.py --include-integration -q -k 'AG_011 or AG_012' -j 1 --file-retries 0
scripts/run_tests.sh tests/signal_scout/security/test_actions.py tests/signal_scout/security/test_partial_frames.py tests/signal_scout/security/test_navigation_recovery.py tests/signal_scout/security/test_browser_diagnostics.py tests/signal_scout/browser_tools/test_adapter.py tests/signal_scout/missions/test_cli.py -q -j 1 --file-retries 0
HERMES_TEST_FILE_TIMEOUT=600 scripts/run_tests.sh tests/signal_scout/integration/test_research_context_delivery.py --include-integration -q -k MI_045 -j 1 --file-retries 0
HERMES_TEST_FILE_TIMEOUT=600 scripts/run_tests.sh tests/signal_scout/browser_tools/test_native_integration.py --include-integration -q -j 1 --file-retries 0
HERMES_TEST_FILE_TIMEOUT=600 scripts/run_tests.sh tests/signal_scout/security/test_actions_browser.py tests/signal_scout/security/test_inspection.py --include-integration -q -j 1 --file-retries 0
HERMES_TEST_FILE_TIMEOUT=900 scripts/run_tests.sh tests/signal_scout/missions/test_cli_integration.py --include-integration -q -k 'native_success_retry_and_verbose or failed_native_outcome_and_blocked_action or actual_sigint_and_rejected_second_cli or mixed_invalid_response' -j 1 --file-retries 0
```

Recovery checks use the same stack and production ownership. Select the changed boundary; host/socket/SDK tests do not replace actual Chromium or installed-CLI proof.

```bash
scripts/run_tests.sh tests/signal_scout/security/test_recovery_unit.py tests/signal_scout/security/test_recovery_client.py tests/signal_scout/security/test_host_repair.py tests/signal_scout/integration/test_recovery_model_retries.py --include-integration -q -j 1 --file-retries 0
HERMES_TEST_FILE_TIMEOUT=1200 scripts/run_tests.sh tests/signal_scout/browser_tools/test_recovery_integration.py --include-integration -q -j 1 --file-retries 0
HERMES_TEST_FILE_TIMEOUT=600 scripts/run_tests.sh tests/signal_scout/browser_tools/test_fresh_tab_integration.py --include-integration -q -k 'crashed_renderer_recovery' -j 1 --file-retries 0
scripts/run_tests.sh tests/signal_scout/browser_tools/test_idle_crash.py --include-integration -q -j 1 --file-retries 0
HERMES_TEST_FILE_TIMEOUT=600 scripts/run_tests.sh tests/signal_scout/browser_tools/test_idle_crash_integration.py --include-integration -q -k 'recover_during_model_wait' -j 1 --file-retries 0
HERMES_TEST_FILE_TIMEOUT=600 scripts/run_tests.sh tests/signal_scout/browser_tools/test_recovery_observation.py tests/signal_scout/browser_tools/test_recovery_replacement.py --include-integration -q -j 1 --file-retries 0
HERMES_TEST_FILE_TIMEOUT=900 scripts/run_tests.sh tests/signal_scout/missions/test_cli_integration.py --include-integration -k 'mixed_invalid_response or actual_sigint' -q -j 1 --file-retries 0
```

For shared image tags, build explicit task tags with a temporary Compose override and pass `--scout-compose-file=/absolute/path/images.yaml` to the same test command. The existing production project and locks remain in use. Derived web, policy and CLI fixture images inherit the selected service base. Record actual image IDs and packaged-source hashes before testing.

Require nonempty selected native/browser cases. Check that the first model request includes the full guide and reference, the skill index and only the permitted tools. Confirm that startup needs no action reviewer inputs. In the MI_045 cases, verify that Scout can reopen a guide after compaction and cannot edit skills before or after it. Actual native loop checks blocked/stale continuation, exact typed value, stable system prompt/tools, source-bound untrusted feedback, explicit image envelope, auxiliary-call rejection, recoverable inspection feedback, contained unknown failure and exact cleanup. Action-session/browser cases verify no implicit captures during navigate/click/type/key, one explicit PNG capture, current original targets, same/cross-origin points/focus, closed shadow roots, partial-frame notice, download denial, observation outcomes and bounded recovery. Recovery integration additionally parks workers before actual send, completion and cleanup; forces discovery/handshake/capture deadlines; crashes the selected renderer before ordinary reload; and adopts a fresh owned generation before releasing abandoned replacement work. Replacement checks actual sandbox, private-network and download enforcement, reference invalidation and helper endpoint rebinding. Host tests separately pin authenticated socket input, exact ownership, unresolved creation and diagnostic generation/lifetime boundaries.

CLI success exercises real installed foreground path, main-model retry, final answer, verbose native diagnostics and exact cleanup. Mixed empty-response/transport schedules prove sixth-attempt success or truthful exhaustion through the production mission guard. The contained ownership-failure case disables browser work, permits the next model request, prints an incomplete report, and exits nonzero. Cancellation preserves SIGINT130 and rejects a second owner without changing the active run. The stopped-helper case requires helpers stopped at entry and must be selected deliberately. [Native headed recipe](browser-viewer.md) owns actual WSLg window input; [runtime operating file](runtime-config.md) owns fixed cross-service configuration.

## Gotchas

- Instructions against purchases, account creation, posting, messaging, uploads and account changes guide the main model. They do not independently classify or enforce website effects.
- A passing normal action does not prove stale-target, typing-focus, partial-frame, report-only, or hard-stop behavior. Select the changed boundaries explicitly.
- Offline transport proves runtime wiring and controlled browser effects, not live provider availability, instruction obedience, model vision or research quality.
- Current `@s` refs identify exact originally observed nodes. No semantic replacement, action ticket, approval baseline or automatic input replay exists.
- Old reviewer implementation remains in local Git tag `archive/scout-safety-reviewer-2026-10-29`. Historical receipts retain their original facts. Retirement does not diagnose shared Chromium/frame-observation failures.
