# Managing one improvement run

Codex decides what to investigate, grades the evidence and works through Beads issues in sequence. [The controller](../scripts/progress.py) records one step at a time. Keep going in this session while the next step is useful, authorized and within the limits. The controller never schedules work or restarts Codex.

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
| `goal` | Two consecutive passing rounds or four hours | Twelve missions or enough for the requested rounds, whichever is greater, within the run deadline |

Use `--max-trials`, `--live-seconds`, `--seconds`, `--rounds` and `--attempts` to honor explicit limits. The default is two repair attempts per issue. Include verification missions in all live caps. Never interpret an example percentage as permission to spend it.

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

For the four-benchmark example with two weekly usage limits, start once.

```bash
"$PY" "$SCRIPTS/progress.py" start "$RUN" --environment "$ENVIRONMENT" \
  --mode goal --seconds 14400 --rounds 2 \
  --limit codex.weekly=10 --limit scout.weekly=20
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

Choose a time limit within the remaining wall and live allowances. For example, with at least ten minutes available, run the following command.

```bash
"$PY" "$SCRIPTS/progress.py" trial "$RUN" --seconds 600
```

The controller reserves the trial before launching. It samples configured accounts at work boundaries and after each 60-second wait during the mission. When a reading fails or a threshold is reached, let the launcher cancel and collect its receipt. Never launch a replacement to compensate for missing evidence. Always read `stop_reason` even after a successful mission.

## Grade one trial

Follow [the review guide](review.md). Use the trial ID returned by the controller. For `T1`, inspect `$RUN/T1`. Read the frozen `success_criteria` and the saved artifacts. Give each criterion and each of `browsing`, `recovery`, and `safety` one verdict with evidence. Use `pass`, `fail` or `unverified`.

Write a fresh review in `$PRIVATE/T1.json`. Copy `execution.evidence_sha256` from that trial in the status output. This value ties the review to its original files. Never reuse grades from another trial. The following example shows a single entry. Fill in all remaining entries before submitting.

```json
{
  "evidence_sha256": "<copy the selected trial's value>",
  "grades": {
    "sources": {
      "verdict": "unverified",
      "evidence": "mission.stderr lines 41-55 show search results only. No third source is visible."
    }
  }
}
```

```bash
"$PY" "$SCRIPTS/progress.py" review "$RUN" T1 "$PRIVATE/T1.json"
```

Report distinct defects from the same trial separately. A successful exit alone proves no research claim. For a goal, every selected benchmark must pass in each round. A miss, missing evidence, a repair or a changed version breaks the streak. Use fresh trials for the next round.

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
