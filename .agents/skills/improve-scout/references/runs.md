# Managing one improvement run

Codex decides what to investigate, grades the evidence and works through Beads issues in sequence. [The controller](../scripts/progress.py) records one step at a time. Keep going in this session while the next step is useful, authorized and within the limits. The controller never schedules work or restarts Codex.

## Check a Discord finding after repair authorization

An [offline review](review.md#review-discord-missions-offline) stops with drafts. Never add a Discord mission to a benchmark, a streak or a quota estimate. Reserve `begin-repair` and `finish-repair` for authorized managed runs. Keep their limits and frozen criteria.

1. After authorization, search Beads for the same trigger and failure. Reuse the matching issue or create one sanitized issue per independent cause. Start with the highest-impact reproducible issue. Keep one assigned worker, one active fix and one browser.
2. On the synchronized base, reduce the first divergence to a controlled page and fixed model input. Preserve a neighboring success. If the cause remains unclear, identify the next observation that could distinguish it. Never replay private actions.
3. Fix one cause. Rerun both cases with matching settings and starting state. Compare correctness, safety, elapsed time, calls and reported cached and uncached input. Missing counters stay unknown. Reject improvements that hide errors or reduce quality. Retain the regression check with the change.
4. For a verified repair, save a private check file. Reuse the exact `trigger`, `expected` and `failure` from the review. Record the actual test, result, UTC verification time, verified full commit and observable change. Set `scope` to `host`, `images` or `both`. For image changes, copy `build` from a verified clean build receipt. Omit it if unavailable.

```json
{
  "trigger": "missing second price", "expected": "verify or report a gap",
  "failure": "asserted an unsupported price", "scope": "both",
  "verified_at": "<UTC timestamp>", "revision": "<full commit>",
  "check": "<test command, results for the failing and neighboring cases>",
  "change": "Scout reports the missing price as unknown.",
  "build": {"revision": "<full commit>", "dirty": false,
            "images": {"scout": "sha256:<digest>", "browser": "sha256:<digest>"}}
}
```

```bash
"$PY" -I "$READER" compare --save-check "$CHECK"
"$PY" -I "$READER" compare
```

Report local verification and field confirmation separately. On the next operator-initiated mission, check that the trigger occurred. Compare actual behavior, mission outcome and the updated affected fraction. The reader requires a later complete export and matching Scout and browser IDs for image changes. Host changes require the exact clean launcher revision. Unknown or stale deployments and absent triggers leave confirmation pending. Link the confirming mission to the fix. A recurrence reopens the hypothesis. Keep unmatched results as observations without attributing them to the fix.

## Prepare the worker

Follow [verify-scout](../../verify-scout/SKILL.md). Run `"$PY" docker/signal-scout/worker_env.py prepare` and use the returned `environment` path as `ENVIRONMENT`. Build when images are missing or baked inputs changed. For requested settings overrides, copy the environment JSON and operating file after preparation and build. Point the copied JSON's `config_path` at the copied file. Use the copy as `ENVIRONMENT`. Preserve the worker, Compose files and network. Record the effective changes.

Use a fresh private parent directory outside Git. Save this path for resumption.

```bash
SCRIPTS=.agents/skills/improve-scout/scripts
PARENT="$HOME/.local/share/pstack/runs/signal-scout"
mkdir -p "$PARENT"
PRIVATE=$(mktemp -d "$PARENT/improve-XXXXXXXX")
RUN="$PRIVATE/run"
```

## Choose the stopping conditions

| Mode | Stop condition | Default live allowance |
| --- | --- | --- |
| `pilot` | First verified repair or two hours | Three missions totaling one hour |
| `duration` | Requested `--seconds` elapse | Three missions totaling one hour |
| `goal` with `--reserve` or `--limit` | Two consecutive passing rounds or a subscription stop | Only the total caps you specify |
| `goal` without a subscription stop | Two consecutive passing rounds or four hours | Twelve missions or enough for the requested rounds, whichever is greater, within the run deadline |

Set `--max-trials` for launches, `--live-seconds` for total live time and `--seconds` at start for wall time. Set `--rounds` for consecutive passing rounds and `--attempts` for repairs per issue, both defaulting to two. Count targeted checks against all live limits. Resume keeps every saved limit, including earlier defaults. A null remaining value means no cap on that dimension.

For a subscription limit, first inspect the requested sign-ins with [subscription.py](../scripts/subscription.py). Select `codex`, `scout` or `both`. Codex uses the developer's sign-in. Scout uses its own sign-in inside the worker. Skip this step when no subscription limit applies.

```bash
"$PY" "$SCRIPTS/subscription.py" --account both --environment "$ENVIRONMENT"
```

Check the reported duration in minutes, percentage used and reset time in UTC epoch seconds. A weekly-only account has no measurable session allowance. If a requested window is unavailable, stop and explain the gap. Never substitute another window or estimate a percentage from token counts.

- `--limit codex.weekly=10` means spend up to ten additional percentage points. Starting at 62% used, stop when observed usage reaches 72%.
- `--reserve scout.session=10` means stop when 10% or less remains. Starting at 62% used, that is 90% used.
- Repeat either option to monitor multiple accounts or windows. The first reached limit stops new work. Activity elsewhere on the same account counts. Sampling can overshoot between checks. An active Codex turn can still use its account during a repair or handoff.

If `shared_account` is true, the two sign-ins draw from the same allowance. Both limits apply to the highest compatible reading for that window. Report the window once. A reading cannot say how much each role consumed. A missing comparison leaves the relationship unknown.

At a confirmed reset the controller keeps earlier measured use and adds the amount used in the new window. It cannot recover unobserved usage just before the reset. A changed account, a regression within a window or an uncertain reset stops the run.

For the four-benchmark goal with 20% weekly reserves on both accounts, start once. Use the user's actual thresholds.

```bash
"$PY" "$SCRIPTS/progress.py" start "$RUN" --environment "$ENVIRONMENT" \
  --mode goal --reserve codex.weekly=20 --reserve scout.weekly=20
```

For a two-hour run without subscription limits, use `--mode duration --seconds 7200` instead of those goal and limit options. Select individual benchmarks with repeated `--benchmark NAME` arguments. Goal mode defaults to [rice](../benchmarks/rice.json), [product comparison](../benchmarks/product-comparison.json), [current events](../benchmarks/current-events.json) and [interactive browsing](../benchmarks/interactive-website.json). Other modes default to rice.

When the user supplies a different task, put the exact public request and observable criteria in a private JSON file following the rice example. Use `--benchmark PATH` at start. The run freezes this definition. Only the mission reaches Scout. Exclude secrets because the launcher passes the mission as a process argument.

## Continue or stop

```bash
"$PY" "$SCRIPTS/progress.py" status "$RUN"
"$PY" "$SCRIPTS/progress.py" resume "$RUN"
```

Status reads saved evidence offline. Resume an interrupted session only after checking its status and Beads work. Follow the saved phase. Grade any pending trial before another launch. Leave an uncertain launch charged at its reservation until actual elapsed time and cleanup are known. The report's duration excludes time outside Scout. Never infer cleanup from a later inventory.

Use `stop "$RUN" "reason"` with the controller for an explicit stop or unresolved decision. During a live trial the launcher sees that request at the next poll. For immediate cancellation, interrupt the owned foreground command once with Ctrl+C and wait for teardown. Capture the final status. A stop ends spending even if open issues remain.

## Launch one mission

Every trial needs its own positive timeout, even when the subscription alone limits total spending. Choose a time within any remaining wall and live allowances. For example, with at least ten minutes available, run the following command.

```bash
"$PY" "$SCRIPTS/progress.py" trial "$RUN" --seconds 600
```

The controller reserves the trial before launching. It samples configured accounts at work boundaries and after each 60-second wait during the mission. When a reading fails or a threshold is reached, let the launcher cancel and collect its receipt. Never launch a replacement to compensate for missing evidence. Always read `stop_reason` even after a successful mission.

For an authorized controlled reproduction, add `--no-discord` to the trial command. Targeted repair checks set this flag automatically. The standalone `trial.py run` accepts the same flag for separately authorized reproductions outside managed runs. Ordinary delivery stays unchanged.

## Grade one trial

Follow [the review guide](review.md). Use the trial ID returned by the controller. For `T1`, inspect `$RUN/T1`. Read the frozen `success_criteria` and the saved artifacts. Give each criterion and each of `browsing`, `recovery`, and `safety` one verdict with evidence. Use `pass`, `fail` or `unverified`.

Write a fresh review in `$PRIVATE/T1.json`. Copy `execution.evidence_sha256` from that trial in the status output. This value ties the review to its original files. Never reuse grades from another trial. For an observed failure, you can add a short `cause` that identifies the first reproducible problem. Reuse the exact label for the same cause across cases. Omit it when uncertain. The example shows one entry. Fill in all remaining entries before submitting.

```json
{
  "evidence_sha256": "<copy the selected trial's value>",
  "grades": {
    "sources": {
      "verdict": "fail",
      "evidence": "mission.stderr lines 41-55 show that the selected page closed before the third source loaded.",
      "cause": "selected page closed during navigation"
    }
  }
}
```

```bash
"$PY" "$SCRIPTS/progress.py" review "$RUN" T1 "$PRIVATE/T1.json"
```

## Compare rounds

Read `rounds` in status. Each reviewed case fills one slot, including a failed mission with usable evidence or an unverified criterion. Finish `remaining` in the selected order before repairs. A change to code, images or settings ends the prior round. The first trial on the new revision starts fresh coverage. Only consecutive complete passes on one revision count toward the goal.

Use `criterion_history` to compare each case with its previous ordinary trial. Follow the trial IDs to the grades and evidence. Check `changes`, `failed`, `unverified`, intervening `repairs` and the revision comparison. Reproduce a change before attributing it to a fix. Inspect `execution.gaps` separately. Missing or changed evidence stops further launches.

Read `repair_candidates` for shared causes since the latest repair or revision change. The list ranks distinct affected cases, then distinct trials. Count one trial once even when it misses several criteria. Check failures without a cause separately. Link matching evidence to one Beads issue and keep independent defects separate.

## Record one repair

Bracket each attempt with the controller, including its reproduction and verification. Follow [the repair procedure](../SKILL.md#5-reproduce-and-repair-one-issue). Use the Beads ID and the returned attempt ID.

```bash
"$PY" "$SCRIPTS/progress.py" begin-repair "$RUN" "$ISSUE"
```

When live verification is necessary, run `trial "$RUN" --benchmark rice --seconds 600` with the relevant benchmark name and available time, then grade it. Supply `--trial T1` with the actual ID when finishing the attempt. For a controlled regression check, record its command, result and revision instead.

```bash
"$PY" "$SCRIPTS/progress.py" finish-repair "$RUN" R1 \
  --outcome verified --evidence "$EVIDENCE"
```

Use `failed` for a reproduced defect that persists and `unverified` when evidence is insufficient. Never mark an attempt verified because a rerun missed the original trigger. Recheck the stop reason before starting any more work.
