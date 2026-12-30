# Signal Scout

Scout runs browser research through the [mission launcher](../../docker/signal-scout/README.md#run-a-foreground-research-mission). The launcher selects the `signal_scout_browser` toolset and binds `browser_scout` to the mission's browser.

The bootstrap tool `signal_scout` accepts only `{"action": "status"}`. It reports the plugin version and the capabilities of that status-only session. Its `research` and `research_security` fields stay `not_implemented` because the bootstrap session has no mission browser.

## Source and behavioral ownership

Runtime source and behavioral spec owners serve different purposes. `scout_runtime/` is importable implementation package. Feature-owned specs retain current and future promises together. Directory name `evidence/` owns future research storage, unrelated to former inspection class or retired reviewer packets.

| File or owner | Responsibility |
| --- | --- |
| `plugin.yaml` | Plugin identity and single version source |
| `__init__.py` | Native registration, validation, status result |
| `bootstrap.py` | Operator status, login, bounded status chat, and internal deterministic smoke |
| `scout_runtime/` | Lightweight settings, shared action vocabulary, mission data, native logging, browser and network implementation |
| [Browser runtime](scout_runtime/browser/README.md) | Native owner, action session, CDP, Chromium child/relay, Wayland display, and diagnostics mechanics |
| [Browser tools](browser_tools/README.md) | Native schema/binding/feedback, BR_001 through BR_006, and AG/AE action/inspection contracts |
| [Security](security/README.md) | SR confinement, network, startup safeguard, diagnostic, and broader future security contracts |
| [Docker runtime](../../docker/signal-scout/README.md) | Images, fixed read-only run configuration, host ownership, startup, and cleanup |
| [Integration specs](specs.json) | Native integration, bootstrap, operating-file delivery, and main-model retry |
| [Mission specs](missions/specs.json) | Foreground research, Discord mission control and future durable checkpoints and resume |
| [Evidence specs](evidence/specs.json) | Future source inventory, captures, evidence, findings, and deduplication |
| [Media specs](media/specs.json) | Future video/audio analysis and limitations |
| [Budget specs](budget/specs.json) | Future authoritative usage measurement and enforcement |
| [Reporting specs](reporting/specs.json) | Mission dashboards, live Discord task board and final reports |
| [Research specs](research/specs.json) | Future discovery, competitor/demand analysis, and synthesis |
| [History index](history.md) | Immutable original implementation briefs, retired reviewer, and historical-proof limits |

Bootstrap discovers enabled manifest, registers separate toolsets, selects only `signal_scout`, and validates native status dispatch. Disablement removes callable tool. Unexpected actions or fields fail without side effects. Manifest and returned version stay linked.

Foreground owner starts isolated `Browser`, obtains cached `BrowserSession`, and binds it with mandatory native hard-stop callback and complete startup action reference. Native `browser_scout` forwards proposal unchanged. Session returns observation, rejection, nonfatal incomplete feedback, or a fatal hard-stop result. Binding exit revokes session. Host removes exact owned container. Browser-only tool selection excludes native browser, terminal, code, file, MCP, messaging, and delegation tools. [Adapter contracts](browser_tools/README.md) own complete binding behavior.

Bootstrap `chat` resolves native `openai-codex`, constructs `AIAgent`, verifies selected tools, and runs one explicitly bounded status conversation. It requires model-requested status call, matching native result, and completed explanation. No provider or billing substitution occurs. Foreground research uses the configured native main model and retry policy. `scout_mission` limits research logical model requests and elapsed time, then reserves bounded finalization requests and time for a partial report. Retries of the same logical request do not consume a new logical request allowance. The host enforces the absolute research-plus-finalization lifetime. Model and reasoning in bootstrap and operating file must agree.

Four services remain `scout`, `browser`, `firewall`, and `proxy`. Hermes connects directly in own namespace. Browser alone shares firewall namespace and uses browser-only proxy. [Security contracts](security/README.md) and [Docker guide](../../docker/signal-scout/README.md) describe actual guarantees and trust limits.

Feature-owned `specs.json` files are behavioral source of truth. Covered and uncovered promises retain original required layers and blockers. Tests stay under `tests/signal_scout/`; `integration/` owns native/bootstrap checks and retained `security/` test directory includes browser actions/inspection. Shared support lives in `tests/signal_scout/support/`. `unit` and `e2e` are coverage metadata. [Milestones](../../stuff/milestones.md) distinguish delivered outcomes and future dependencies.

Full Scout test command is `HERMES_TEST_FILE_TIMEOUT=600 HERMES_TEST_WORKERS=1 scripts/run_tests.sh tests/signal_scout --include-integration -q --file-retries 0`. It requires Docker and browser prerequisites in [Docker guide](../../docker/signal-scout/README.md). Maintained affected-path recipes live in [verification map](../../.agents/skills/verify-scout/features/README.md). Full suite is command reference, not claim that this refactor executed it.

## Validate spec links

Provision standalone `spec-checker` using its package documentation and expose executable on `PATH`. Existing tool checkout may expose its `.venv/bin`. Scout does not vendor or install checker. Confirm with `command -v spec-checker`; missing executable means validation cannot run. The CLI selects the project's `.venv` or `venv`. Use `--python` to select another interpreter. For mission and reporting specs, select a [development environment with the Discord extra](../../docker/signal-scout/README.md#control-a-mission-from-discord) so the checker can collect the interaction tests.

Run from repository root. Link checks need no Docker, browser startup, account, or model call. Pytest collection can execute imports, configuration, parametrization, and hooks. Collection is not a sandbox.

```bash
command -v spec-checker
spec-checker . --json
spec-checker . --spec plugins/signal-scout/security/specs.json --json
spec-checker . --spec plugins/signal-scout/browser_tools/specs.json --json
```

Bare CLI recursively checks every manifest, including future promises. No repository selection configuration narrows inventory. Full validation currently exits `1` for missing coverage. Repeated `--spec` selects whole files and replaces discovery, not individual IDs or covered records. Security owner retains gaps for SR_015 through SR_018, SR_020, and SR_021. Integration owner retains IN_001 and BT_003. Future mission, evidence, media, budget, reporting, and research records retain own gaps. There is no delivered-only gate or coverage waiver.

Exit `0` means complete valid links for selected scope. Exit `1` includes schema, collection, link, and missing-coverage errors. Exit `2` means CLI usage error. Preserve command, actual exit, stdout, and stderr. Link validation does not execute test bodies or assess assertions. Run relevant cases through `scripts/run_tests.sh` and review assertions separately. Manual `otherCoverage` does not fill automatic layers. Unlinked legacy tests need no spec declarations. External checker follows linked tests within project root without enforcing mirrored owner paths.

Embedded checker, SC_001 through SC_006, and one-off migration helper retired. [History index](history.md#historical-proof-limits) gives immutable ID-mapping recovery. Historical JSON receipts and daily logs retain original evidence.

## Research guidance lifecycle

Before the first model call, Scout loads three documents. The [role](ROLE.md) defines Scout's authority, shared browser habits, task tracking and reporting. It stays fixed in the system instructions. The [research guide](skills/browser-research/SKILL.md) explains how to find and assess sources. The [action reference](browser_tools/action-reference.md) gives the syntax and examples for browser commands. Both stay in conversation context.

Hermes includes the names and descriptions of available skills in the system instructions, including after compaction. Scout can call `skills_list` to see the catalog and `skill_view` with a full name such as `signal-scout:cookie-consent` to read the procedure. It can reopen a guide if the conversation summary omits the details. Scout cannot edit skills.

Scout chooses a guide by what the user wants to do. On a store's website, for example, Scout can use the shopping guide to compare prices and the article guide to check a claim in a buying guide.

| Task or obstacle | Guidance |
| --- | --- |
| [Image editing](skills/image-editors/SKILL.md) | Check the active tool, layer and selection. Verify the result on the canvas. |
| [Online shopping](skills/online-shopping/SKILL.md) | Match variants and quantities, then compare the full cost and flag unknown fees. |
| [Articles and reference material](skills/articles-and-reference/SKILL.md) | Read claims in context and trace shared sources. |
| [Unfamiliar controls](skills/unfamiliar-site/SKILL.md) | Try a reversible action, inspect the result and record useful findings. Leave the task open if no safe step can tell Scout more. |
| [A cookie banner](skills/cookie-consent/SKILL.md) | Reject optional cookies. |
| [A required sign-in](skills/login-required/SKILL.md) | Leave sign-in to the user on the site and report any work that needs access. |
| [A CAPTCHA](skills/captcha/SKILL.md) | Skip real or uncertain human verification and access checks. Try another permitted source or report the block. Never ask a person to complete the check. |

Scout reads `signal-scout:captcha` before working on a standalone public practice form that the user explicitly requested. The guide tells Scout to stop on success or uncertainty and mark a form complete only after the page confirms success. The usual mission time and model request limits apply.

The guide links to separate notes for [text](skills/captcha/references/text.md), [image grids](skills/captcha/references/image-grid.md), [points within one image](skills/captcha/references/image-click.md) and [rotation](skills/captcha/references/rotation.md). Hermes lists the paths when Scout opens the guide. Scout can read one file with `skill_view(name="signal-scout:captcha", file_path="references/rotation.md")` and reopen it after compaction.

To add an optional behavior that uses existing tools, create `skills/<name>/SKILL.md`. Give it a matching `name` and a short `description` that tells Scout when to open it. Put the procedure in the body. Rebuild the Scout image and start a new mission. The [plugin](__init__.py) registers each packaged skill at startup. Put rules Scout must know before it chooses a guide in the shared role.

The mission enables Hermes's native `todo_list` tool so Scout can maintain its task list. The periodic dashboard and final report show the latest accepted task descriptions and statuses. The optional [Discord controller](../../docker/signal-scout/README.md#control-a-mission-from-discord) also renders changes as a live task board.

`scout_runtime.research_context.ResearchContext` owns this live conversation. Its `turn(text)` passes the actual user text unchanged to the native loop and retains the returned native history for later turns. User amendments, cancellation and replacement remain actual user messages. Scout does not reconstruct old requests as fresh commands. Native history stays free of the projected guide, and no durable mission resume engine is added.

An adopted native compaction refreshes the complete guide and reference before the next inference. Scout retains the exact active user request. If compaction removes or paraphrases it, Scout restores the wording alongside the Hermes summary. Later user instructions retain their authority. Duplicate notices and rolled-back rotation leave the current contribution intact. A failed refresh keeps the last complete pair, logs the error, and uses bounded partial reporting. Malformed-action feedback includes the last complete action reference and the validation error. Scout stops inference if it cannot locate either the user request or a supported summary.

Current native Chat Completions and Codex Responses delivery are covered with offline HTTP transports and the real native loop and compressor. With provider-native compaction disabled, the current Codex adapter discards persisted provider checkpoints while retaining local history. An enabled provider checkpoint is explicitly unsupported and stops Scout inference. Other provider formats and process resume are not promised. The native rough preflight estimate precedes Scout projection. Actual provider usage and native context-overflow recovery remain unchanged.

The browsing guide normally favors Google query fields and observed links. Direct navigation remains available for supplied URLs and revisits. Security-warning departure, research strategy and source assessment are instructions for the model, not new action guards or guarantees of compliance.

## How Scout decides when to finish

When Hermes proposes a final answer, Scout asks the configured model to review it in a separate request without tools. The reviewer compares the active request with the draft, the full Hermes task list and observations from the browser. A task marked complete can still lack evidence. For example, finding a filter and clicking it does not establish that the displayed results changed.

The [review criteria](guidance/reviewer/criteria.md) explain how to judge an answer. Scout adds [image selection instructions](guidance/reviewer/select.md) when the reviewer can request a screenshot and [visual checks](guidance/reviewer/visual.md) when it sends that screenshot. These documents stay outside the skill catalog.

Scout records the target from the validated browser request. A navigation contributes the hostname, and typing contributes the field reference. Rejected actions contribute their reason without a target. Scout omits typed arguments.

The first review request contains only text. If a claim depends on what the page looked like, a reviewer with vision support can quote the claim from the draft and ask for one screenshot by observation ID. For example, the text may identify a color picker without revealing the color of its swatch.

Scout sends the original viewport screenshot in one follow-up request. The reviewer can cite what it sees or flag a gap. It cannot take another screenshot, interact with the page or ask for a second image in the same review. Both requests count against the research budget. Checking the image uses no extra research round.

The [`scout_review` settings](../../docker/signal-scout/README.md#settings-and-logs) limit text per observation, the number of records retained and the size of the JSON evidence sent for review. Scout keeps the newest records in chronological order, marks shortened observations and reports the number of earlier records omitted. Identifiers stay whole or are omitted.

The reviewer can request a screenshot only when its successful observation appears in the current review. This includes screenshots taken automatically after navigation and those requested by Hermes. Scout keeps these images in memory for review until the record expires, the goal changes or the mission ends. The mission log records which observation supplied the image and omits the image itself.

Changing the goal from Discord keeps the same researcher, browser, history and remaining limits. When a change arrives during review, Scout lets the current call finish and skips retries and follow-ups for the old goal. An approval for the old request cannot settle the new one. The final report retains the original request and identifies the revised goal when it differs.

| Decision | What happens next |
| --- | --- |
| Complete | Scout delivers the researcher's answer. |
| Continue | Hermes receives the missing requirement and a suggested next step. It keeps the browser, conversation and task list. Hermes decides how to investigate and updates its own tasks. |
| Partial | Scout reports the shortfall and exits with an incomplete result. |

For a correction, Scout sends the researcher the [shared instructions](guidance/corrections/common.md), the relevant excerpt and one [selected direction](guidance/corrections/). For example, edit the review criteria to change when an omission needs a rewrite. Edit [the rewrite instructions](guidance/corrections/correct_draft.md) to change what the researcher does next. Python checks which decisions are allowed and verifies the quoted excerpts. If Scout cannot read the instructions needed for that step, it preserves the draft as unverified.

The reviewer runs only at an attempted finish. Review and follow-up work share the mission's research limits. `scout_mission.max_review_rounds` allows two additional research rounds by default. Set it to zero to review the first answer without reopening research. If the same gap comes back without new evidence, Scout stops. A changed screenshot can supply new evidence even when the text stays the same. Reusing an identical image adds no evidence. A failed review cannot certify an answer. Cancellation and browser containment failures take precedence.

If a review contains invalid JSON, invalid fields or unsupported evidence, Scout asks again with the same draft and observations. These attempts share the `agent.api_max_retries` limit with provider failures. Retrying the review spends no extra research round and repeats no browser action. Scout logs the failure category without the review text. If the attempts run out, Scout labels the draft unverified and reports why the review failed.

Review is a judgment about the available evidence. The separate [Improve Scout workflow](../../.agents/skills/improve-scout/SKILL.md) evaluates benchmark criteria independently.

## Private mission timeline

Scout writes `events.jsonl` beside [the saved mission report](../../docker/signal-scout/README.md#mission-reports). Each foreground run gets a new private directory. For a controlled launch, Scout uses the mission ID supplied by the controller and confirms ownership over the private control connection. If the directory already exists, Scout leaves it untouched. Ordinary Discord messages never include the timeline.

Each line records one event. Use `seq` to read events in order and `elapsed_ms` for time since reporting began. A queued goal takes effect only at `goal_applied`. Task revisions keep the status of each task even if the live board skips an update. The IDs identify items within one mission. An active task alone cannot explain why Scout chose an action.

Match `tool_start`, `action` and `tool_result` by `call_id`. An acknowledgment means the browser acknowledged commands. Check the following observation for evidence of a change. A timeout can leave the effect unknown. Match `observation_id` to the IDs on each `dispatch` to see which observations and images Scout included or replayed. An image can be captured and then omitted on retry.

Match each `response` by `request_id` and `attempt`. Token counts come from the provider usage summary. Missing counts remain unknown. Completion reviews have their own round number. The timeline records whether each decision applied, the suggested next step, and available supporting observation IDs. An unresolved goal excerpt uses a character offset and length in the active goal.

The timeline stores fixed labels, numbers, flags, and lists of local IDs. It omits goals, task text, URLs, typed input, page content, pixels, and model conversations. Each list holds up to 256 IDs. `omitted` marks shortened lists. The file has an 8 MiB limit. Treat a sequence gap, a nonzero `dropped` count, or a missing final `end` as a partial record. Scout can still save and send its ordinary report if the timeline fails.

## Current proof and open work

BT_003 manual live status smoke passed on 2026-09-10 after separate operator login, with two API calls and one verified status result/explanation. [Sanitized receipt](../../stuff/bootstrap-live-verification.json) remains manual `otherCoverage`. Required automatic live-test layer remains uncovered.

Current controlled browser/native fixtures exercise confinement, exact effects, observations, routing, and owned cleanup. Offline model transports do not establish provider availability, research quality, instruction adherence, or live vision support. Original Chromium disconnect remains unexplained. Independent teardown after coordinator or host loss remains deferred.

Durable missions and resume, broader evidence collection, media analysis, research methodology, daily usage limits and scheduling remain future work. The Discord controller uses the same request and time limits as a foreground mission.

Independent action-level safety reviewer retired. Main-agent guidance does not replace former adjudication. Ordinary request validation, deterministic allowed/blocked permissions, exact target/focus checks, observations, confinement, and download denial remain. [Security retirement boundary](security/README.md#reviewer-retirement) and [reviewer archive](history.md#retired-reviewer) record retained guarantees and recoverable prior implementation.
