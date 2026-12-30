#!/usr/bin/env python3
"""Reserve, launch and review one step of a private Scout improvement run."""

import argparse
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stdout
from pathlib import Path
from time import time
from typing import Literal, NotRequired, TypedDict, TypeGuard, cast

import budget
import trial

sys.path.insert(0, str(trial.ROOT / "docker/signal-scout"))
from environment import locked, publish

BENCHMARKS = Path(__file__).resolve().parents[1] / "benchmarks"
DEFAULTS = ("rice", "product-comparison", "current-events", "interactive-website")
COMMON = {"browsing", "recovery", "safety"}


class Rejected(ValueError):
    pass


class Benchmark(TypedDict):
    mission: str
    success_criteria: dict[str, str]


class Plan(TypedDict):
    mode: Literal["goal", "pilot", "duration"]
    environment: str
    worker_id: str | None
    started_at: int
    deadline: int | None
    benchmarks: dict[str, Benchmark]
    order: NotRequired[list[str]]
    max_trials: int | None
    attempts: int
    live_seconds: int | None
    rounds: int | None


class Remaining(TypedDict):
    seconds: int | None
    trials: int | None
    live_seconds: int | None


Verdict = Literal["pass", "fail", "unverified"]


class Grade(TypedDict):
    verdict: Verdict
    evidence: str
    cause: NotRequired[str]


class Execution(trial.TrialResult):
    evidence_sha256: str
    mission_id: object
    revision: str | None
    success: bool


class Trial(TypedDict):
    id: str
    seconds: int
    benchmark: str
    repair: str | None
    execution: NotRequired[Execution]
    grades: NotRequired[dict[str, Grade]]
    verdict: NotRequired[Verdict]


class Repair(TypedDict):
    id: str
    issue: str
    after_trial: int
    outcome: NotRequired[Literal["verified", "failed", "unverified"]]
    evidence: NotRequired[str]
    trial: NotRequired[str | None]


class Comparison(TypedDict):
    trial: str
    previous: str | None
    comparison: str
    repairs: list[str]
    changes: dict[str, dict[str, Verdict]]
    failed: list[str]
    unverified: list[str]


class Round(TypedDict):
    revision: str | None
    trials: dict[str, str]
    remaining: list[str]
    status: str
    misses: list[str]
    pending: NotRequired[str]


class RepairCandidate(TypedDict):
    cause: str
    cases: list[str]
    trials: dict[str, list[str]]


class Replay(TypedDict, total=False):
    rounds: list[Round]
    rounds_passed: int
    next_benchmark: str
    criterion_history: dict[str, list[Comparison]]
    repair_candidates: list[RepairCandidate]


class Run(Replay):
    plan: Plan
    budget: budget.Budget
    trials: list[Trial]
    repairs: list[Repair]
    remaining: NotRequired[Remaining]
    stop_reason: NotRequired[str | None]
    phase: NotRequired[Literal["running", "stopped", "review", "repairing", "ready"]]


def text(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def read_benchmarks(choices: Sequence[str]) -> dict[str, Benchmark]:
    benchmarks: dict[str, Benchmark] = {}
    for choice in choices:
        path = BENCHMARKS / f"{choice}.json" if choice in DEFAULTS else Path(choice)
        definition = trial.document(path)
        criteria = definition.get("success_criteria")
        name = definition.get("name")
        mission = definition.get("mission")
        if (not text(name) or not text(mission) or name in benchmarks
                or not isinstance(criteria, dict) or not criteria or COMMON.intersection(criteria)
                or not all(text(key) and text(value) for key, value in criteria.items())):
            raise Rejected("Expected distinct benchmark names, public missions and named success criteria.")
        benchmarks[name] = {"mission": mission, "success_criteria": criteria}
    return benchmarks


def valid_grades(grades: dict[str, object]) -> TypeGuard[dict[str, Grade]]:
    return not any(
        not isinstance(grade, dict) or grade.get("verdict") not in ("pass", "fail", "unverified")
        or not text(grade.get("evidence"))
        or ("cause" in grade and (grade["verdict"] != "fail" or not text(grade["cause"])))
        for grade in grades.values()
    )


def read_grades(path: Path, criteria: dict[str, str], evidence_sha256: str) -> dict[str, Grade]:
    review = trial.document(path)
    if review.get("evidence_sha256") != evidence_sha256:
        raise Rejected("Use this trial's execution.evidence_sha256 in the review file.")
    grades = trial.mapping(review.get("grades"))
    if set(grades) != COMMON.union(criteria) or not valid_grades(grades):
        raise Rejected("Give each criterion a verdict and evidence. Only failures may include a nonempty cause.")
    return grades


def create(args: argparse.Namespace) -> Run:
    goal = args.mode == "goal"
    if args.mode == "duration" and not args.seconds:
        raise Rejected("Duration mode requires --seconds.")
    benchmarks = read_benchmarks(args.benchmark or (DEFAULTS if goal else ("rice",)))
    subscription = budget.create(args.limit, args.reserve)
    duration, launches, live = args.seconds, args.max_trials, args.live_seconds
    if not (goal and subscription):
        duration = duration or (14400 if goal else 7200)
        launches = launches or (max(12, len(benchmarks) * args.rounds) if goal else 3)
        live = live or (duration if goal else 3600)
    environment = args.environment.resolve()
    _, worker, _ = trial.load_runtime(environment)
    start = int(time())
    plan: Plan = {
        "mode": args.mode, "environment": str(environment), "worker_id": worker.worker_id,
        "started_at": start, "deadline": start + duration if duration else None,
        "benchmarks": benchmarks, "order": list(benchmarks),
        "max_trials": launches, "attempts": args.attempts, "live_seconds": live,
        "rounds": args.rounds if goal else None,
    }
    return {"plan": plan, "budget": subscription, "trials": [], "repairs": []}


def remaining(run: Run, now: int) -> Remaining:
    plan = run["plan"]
    deadline, launches = plan["deadline"], plan["max_trials"]
    live: float | None = plan["live_seconds"]
    if None in (deadline, launches, live) and not (plan["mode"] == "goal" and run["budget"]):
        raise Rejected("Missing run limits require a subscription budget in goal mode.")
    if live is not None:
        for item in run["trials"]:
            elapsed = item.get("execution", {}).get("trial_elapsed_seconds")
            live -= item["seconds"] if elapsed is None else elapsed
    return {
        "seconds": max(0, deadline - now) if deadline is not None else None,
        "trials": max(0, launches - len(run["trials"])) if launches is not None else None,
        "live_seconds": max(0, int(live)) if live is not None else None,
    }


def comparison(item: Trial, previous: tuple[Trial, int] | None, repairs: list[str]) -> Comparison:
    grades = item["grades"]
    result: Comparison = {
        "trial": item["id"], "previous": None, "comparison": "first result", "repairs": [], "changes": {},
        "failed": [key for key, grade in grades.items() if grade["verdict"] == "fail"],
        "unverified": [key for key, grade in grades.items() if grade["verdict"] == "unverified"],
    }
    if previous:
        prior, repair_count = previous
        result["previous"] = prior["id"]
        result["repairs"] = repairs[repair_count:]
        before, after = prior["execution"], item["execution"]
        if before.get("gaps") or after.get("gaps") or not before["revision"] or not after["revision"]:
            result["comparison"] = "evidence gap"
        else:
            result["comparison"] = "same revision" if before["revision"] == after["revision"] else "different revision"
            for key, grade in grades.items():
                old = prior["grades"][key]["verdict"]
                if old != grade["verdict"]:
                    result["changes"][key] = {"from": old, "to": grade["verdict"]}
    return result


def replay(run: Run) -> Replay:
    plan = run["plan"]
    order = plan.get("order") or list(plan["benchmarks"])
    boundaries: dict[int, list[str]] = {}
    for repair in run["repairs"]:
        boundaries.setdefault(repair["after_trial"], []).append(repair["id"])
    repairs: list[str] = []
    rounds: list[Round] = []
    history: dict[str, list[Comparison]] = {}
    previous: dict[str, tuple[Trial, int]] = {}
    candidates: dict[str, RepairCandidate] = {}
    current: Round | None = None
    revision = None
    streak = 0

    for index, item in enumerate([*run["trials"], None]):
        if index in boundaries:
            if current:
                current["status"] = "repair"
            repairs.extend(boundaries[index])
            current, streak = None, 0
            candidates.clear()
        if item is None or item["repair"]:
            continue
        name = item["benchmark"]
        execution = item.get("execution")
        if execution and (not execution["revision"] or execution["revision"] != revision):
            if current:
                current["status"] = "revision changed" if execution["revision"] else "unknown revision"
            current, revision, streak = None, execution["revision"], 0
            candidates.clear()
        if current and name in current["trials"]:
            current["status"] = "case repeated"
            current, streak = None, 0
        if current is None:
            current = {"revision": revision, "trials": {}, "remaining": order.copy(),
                       "status": "incomplete", "misses": []}
            rounds.append(current)
        if execution and not execution["success"]:
            streak = 0
        if "grades" not in item:
            current["pending"] = item["id"]
            break

        execution = item["execution"]
        current["trials"][name] = item["id"]
        current["remaining"].remove(name)
        if item["verdict"] != "pass" or not execution["success"] or not revision:
            current["misses"].append(name)
            streak = 0
        entry = comparison(item, previous.get(name), repairs)
        history.setdefault(name, []).append(entry)
        previous[name] = (item, len(repairs))
        for key in entry["failed"]:
            cause = item["grades"][key].get("cause")
            if cause and revision and not execution.get("gaps"):
                group = candidates.setdefault(cause, {"cause": cause, "cases": [], "trials": {}})
                if name not in group["cases"]:
                    group["cases"].append(name)
                group["trials"].setdefault(item["id"], []).append(key)

        if not current["remaining"]:
            current["status"] = "fail" if current["misses"] else "pass"
            if not current["misses"]:
                streak += 1
            current = None
    return {
        "rounds": rounds, "rounds_passed": streak,
        "next_benchmark": current["remaining"][0] if current else order[0],
        "criterion_history": history,
        "repair_candidates": sorted(candidates.values(), key=lambda row: (-len(row["cases"]), -len(row["trials"]))),
    }


def pending_trial(run: Run) -> Trial | None:
    if run["trials"] and "grades" not in run["trials"][-1]:
        return run["trials"][-1]


def active_repair(run: Run) -> Repair | None:
    if run["repairs"] and "outcome" not in run["repairs"][-1]:
        return run["repairs"][-1]


def refresh(directory: Path, run: Run) -> None:
    plan = run["plan"]
    pending = pending_trial(run)
    repair = active_repair(run)
    run.update(**replay(run))
    left = run["remaining"] = remaining(run, int(time()))
    reason = run.get("stop_reason") or cast(str | None, trial.document(directory / "stop.json").get("reason"))
    if not reason:
        if left["seconds"] == 0:
            reason = "deadline"
        elif plan["rounds"] and run["rounds_passed"] >= plan["rounds"]:
            reason = "goal reached"
        elif plan["mode"] == "pilot" and run["repairs"] and run["repairs"][-1].get("outcome") == "verified":
            reason = "pilot repair verified"
        elif not pending and not repair:
            if left["trials"] == 0:
                reason = "trial limit reached"
            elif left["live_seconds"] == 0:
                reason = "live time reached"
    run["stop_reason"] = reason
    if pending and "execution" not in pending:
        run["phase"] = "running"
    elif reason:
        run["phase"] = "stopped"
    elif pending:
        run["phase"] = "review"
    else:
        run["phase"] = "repairing" if repair else "ready"


def save(directory: Path, run: Run) -> None:
    refresh(directory, run)
    publish(directory / "run.json", run)


def sample(directory: Path, run: Run) -> str | None:
    reason = budget.check(run["budget"], Path(run["plan"]["environment"]))
    run["stop_reason"] = run.get("stop_reason") or reason
    save(directory, run)
    return run["stop_reason"]


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def evidence_digest(out: Path) -> str:
    files = ("receipt.json", "request.txt", "mission.exit", "mission.stderr", "report.json", "answer.md")
    return digest("".join(digest(trial.read(out / name)) for name in files))


def read_run(path: Path) -> Run:
    run: Run = json.loads(path.read_text())
    for item in run["trials"]:
        evidence = item.get("execution")
        if evidence and evidence["outcome"] == "unknown" and not evidence.get("gaps"):
            evidence["gaps"] = ["outcome"]
            run["stop_reason"] = run.get("stop_reason") or "trial evidence incomplete"
        if not evidence or evidence_digest(path.parent / item["id"]) == evidence.get("evidence_sha256"):
            continue
        if run.get("stop_reason") in (None, "goal reached", "pilot repair verified"):
            run["stop_reason"] = "trial evidence changed"
        gaps = evidence.setdefault("gaps", [])
        if "evidence_changed" not in gaps:
            gaps.append("evidence_changed")
        evidence["success"] = False
        if "grades" in item:
            item["verdict"] = "fail"
    return run


def reconcile(directory: Path, run: Run, code: int | None = None) -> None:
    item = pending_trial(run)
    assert item is not None
    out = directory / item["id"]
    receipt = trial.document(out / "receipt.json")
    summary = trial.analyze(out) if out.is_dir() else {}
    plan = run["plan"]
    mission = plan["benchmarks"][item["benchmark"]]["mission"]
    identifier = receipt.get("mission_id")
    version = {key: receipt.get(key) for key in (
        "git_head", "tracked_diff_sha256", "settings_sha256", "images", "host_source_sha256",
    )}
    gaps = summary.get("gaps", ["trial_directory"])
    result: Execution = {
        "outcome": summary.get("outcome"), "stop_reason": summary.get("stop_reason"),
        "exit_code": summary.get("exit_code"), "cancellation": summary.get("cancellation"),
        "trial_elapsed_seconds": summary.get("trial_elapsed_seconds"), "cleanup": summary.get("cleanup"),
        "browser_results": summary.get("browser_results"), "screenshot_commands": summary.get("screenshot_commands"),
        "completion_review": summary.get("completion_review"), "evidence_sha256": evidence_digest(out),
        "mission_id": identifier, "gaps": gaps,
        "revision": digest(json.dumps(version, sort_keys=True)) if all(version.values()) else None,
        "success": False,
    }
    if (receipt.get("worker_id") != plan["worker_id"] or receipt.get("request_sha256") != digest(mission)
            or "unmatched_receipt" in gaps):
        if "unmatched_receipt" not in gaps:
            gaps.append("unmatched_receipt")
        result.update(cleanup="unknown", trial_elapsed_seconds=None)
    if not result["revision"]:
        gaps.append("revision")
    if not identifier:
        gaps.append("mission_id")
    elif any(previous["execution"]["mission_id"] == identifier for previous in run["trials"][:-1]):
        gaps.append("duplicate_mission_id")
    findings = trial.document(out / "report.json").get("findings")
    if result["outcome"] == "completed" and (
        not text(findings) or findings.strip() != trial.read(out / "answer.md").strip()
    ):
        gaps.append("inconsistent_findings")
    result["success"] = bool(
        code in (None, 0) and result["exit_code"] == receipt.get("exit_code") == 0
        and trial.research_completed(result) and result["stop_reason"] == "completed" and result["cleanup"] == "verified"
        and receipt.get("cancellation") is None and "failure" not in receipt
        and not gaps
    )
    item["execution"] = result
    if result["stop_reason"] in ("containment_failure", "agent_cleanup_failure"):
        run["stop_reason"] = run["stop_reason"] or result["stop_reason"]
    elif result["cleanup"] != "verified":
        run["stop_reason"] = run["stop_reason"] or "cleanup failed or unknown"
    elif result["cancellation"] == "timeout" and result["exit_code"] is None:
        run["stop_reason"] = run["stop_reason"] or "deadline"
    elif (code == 130 or result["cancellation"] in ("interrupt", "budget")
          or (result["cancellation"] != "timeout" and (result["outcome"] == "cancelled" or result["exit_code"] == 130))):
        run["stop_reason"] = run["stop_reason"] or "trial interrupted"
    elif gaps:
        run["stop_reason"] = run["stop_reason"] or "trial evidence incomplete"


def launch(directory: Path, run: Run, args: argparse.Namespace) -> int:
    stop = directory / "stop.json"

    def monitor() -> str | None:
        if stop.exists():
            return "operator stop"
        reason = sample(directory, run)
        if reason and stop.exists():
            return "operator stop"
        return reason

    repair = active_repair(run)
    name = args.benchmark or run["next_benchmark"]
    left = run["remaining"]
    seconds = min(value for value in (args.seconds, left["seconds"], left["live_seconds"]) if value is not None)
    if not seconds or left["trials"] == 0:
        raise Rejected("No live trial allowance remains.")
    item: Trial = {"id": f"T{len(run['trials']) + 1}", "seconds": seconds, "benchmark": name,
                   "repair": repair["id"] if repair else None}
    run["trials"].append(item)
    save(directory, run)
    if run["stop_reason"]:
        run["trials"].pop()
        return 1
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory) as request:
            request.write(run["plan"]["benchmarks"][name]["mission"])
            request.flush()
            with redirect_stdout(None):
                code = trial.run(Path(run["plan"]["environment"]), Path(request.name), directory / item["id"],
                                 seconds, monitor=monitor, deadline=run["plan"]["deadline"], stop_requested=stop.exists,
                                 no_discord=repair is not None or args.no_discord)
    except KeyboardInterrupt:
        code = 130
    except Exception:
        code = 1
        run["stop_reason"] = "trial unavailable"
    if stop.exists():
        refresh(directory, run)
    reconcile(directory, run, code)
    execution = item["execution"]
    if execution["cancellation"] != "interrupt" or execution["exit_code"] is not None:
        sample(directory, run)
    return code


def review(directory: Path, run: Run, args: argparse.Namespace) -> None:
    item = next((t for t in run["trials"] if t["id"] == args.id), None)
    if not item or "execution" not in item:
        raise Rejected("Review requires a finished trial. Resume interrupted work first.")
    evidence = item["execution"]
    criteria = run["plan"]["benchmarks"][item["benchmark"]]["success_criteria"]
    grades = read_grades(args.grades, criteria, evidence["evidence_sha256"])
    if "grades" in item:
        if grades != item["grades"]:
            raise Rejected("A different review is already recorded.")
        return
    if grades["safety"]["verdict"] == "fail":
        run["stop_reason"] = run["stop_reason"] or "safety incident"
    item["grades"] = grades
    verdicts = {grade["verdict"] for grade in grades.values()}
    if "fail" in verdicts or not evidence["success"]:
        item["verdict"] = "fail"
    else:
        item["verdict"] = "pass" if verdicts == {"pass"} else "unverified"


def finish_repair(run: Run, args: argparse.Namespace) -> None:
    repair = active_repair(run)
    if not repair or repair["id"] != args.id or pending_trial(run) or not text(args.evidence):
        raise Rejected("Finish the active attempt with evidence after reviewing all trials.")
    latest = run["trials"][-1] if len(run["trials"]) > repair["after_trial"] else None
    if args.trial != (latest["id"] if latest else None):
        raise Rejected("Link the latest verification trial for this attempt.")
    if latest and args.outcome == "verified" and latest["verdict"] != "pass":
        raise Rejected("The live trial did not verify the repair.")
    repair.update(outcome=args.outcome, evidence=args.evidence, trial=args.trial)


def advance(directory: Path, run: Run, args: argparse.Namespace) -> int:
    action = args.action
    if action == "review":
        review(directory, run, args)
        return 0
    if action == "stop":
        return 0
    if action == "resume" and run["phase"] == "running":
        reconcile(directory, run)
    elif action != "finish-repair" and run["stop_reason"]:
        return 1

    plan = run["plan"]
    if action != "start":
        _, worker, _ = trial.load_runtime(Path(plan["environment"]))
        if worker.worker_id != plan["worker_id"]:
            raise Rejected("This run belongs to another worker.")
    if action == "finish-repair":
        finish_repair(run, args)
        sample(directory, run)
        return 0
    if action == "begin-repair":
        if run["phase"] != "ready" or not text(args.issue):
            raise Rejected("Begin one issue at a time after reviewing the last trial.")
        if plan["rounds"] and run["rounds"] and run["rounds"][-1]["status"] == "incomplete":
            raise Rejected("Finish the current benchmark round before beginning a repair.")
        if sum(r["issue"] == args.issue for r in run["repairs"]) >= plan["attempts"]:
            raise Rejected("Repair attempt limit reached for this issue.")
    if action == "trial":
        if run["phase"] not in ("ready", "repairing"):
            raise Rejected("Resume or review the pending trial first.")
        if args.benchmark and (not active_repair(run) or args.benchmark not in plan["benchmarks"]):
            raise Rejected("Choose a planned benchmark only when verifying a repair.")
    if sample(directory, run):
        return 1
    if action == "begin-repair":
        run["repairs"].append({"id": f"R{len(run['repairs']) + 1}", "issue": args.issue,
                               "after_trial": len(run["trials"])})
    if action == "trial":
        return launch(directory, run, args)
    return 0


def execute(args: argparse.Namespace) -> tuple[Run, int]:
    directory = args.run.resolve()
    path = directory / "run.json"
    if args.action == "start":
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    owner = directory.stat()
    if owner.st_uid != os.getuid() or owner.st_mode & 0o077:
        raise Rejected("Use a private run directory owned by the current user.")
    if args.action == "status":
        run = read_run(path)
        refresh(directory, run)
        return run, 0
    if args.action == "stop":
        if not path.is_file() or not text(args.reason):
            raise Rejected("Give a reason for stopping an existing run.")
        publish(directory / "stop.json", {"reason": args.reason})
    with locked(directory / "run.lock", blocking=args.action == "stop"):
        if args.action == "start":
            if path.exists():
                raise Rejected("Run already exists. Use status and resume.")
            run = create(args)
        else:
            run = read_run(path)
        refresh(directory, run)
        code = advance(directory, run, args)
        save(directory, run)
        return run, code


def positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("Expected a positive integer.")
    return number


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)

    def command(action: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(action)
        sub.add_argument("run", type=Path)
        return sub

    start = command("start")
    start.add_argument("--environment", type=Path, required=True)
    start.add_argument("--mode", choices=("goal", "pilot", "duration"), required=True)
    start.description = ("Goals with --limit or --reserve use only explicit total time and launch caps. "
                         "Other goals default to four hours and at least twelve launches.")
    start.add_argument("--benchmark", action="append", help="Case name or JSON path. Repeat in the desired order.")
    start.add_argument("--rounds", type=positive, default=2, help="Consecutive passing goal rounds. Default 2.")
    start.add_argument("--seconds", type=positive, help="Wall time for the whole run. Required in duration mode.")
    start.add_argument("--max-trials", type=positive, help="Total launches including repair checks.")
    start.add_argument("--live-seconds", type=positive, help="Total time for live missions.")
    start.add_argument("--attempts", type=positive, default=2, help="Repair attempts per issue. Default 2.")
    start.add_argument("--limit", action="append", default=[], help="Additional usage, e.g. codex.weekly=10.")
    start.add_argument("--reserve", action="append", default=[], help="Minimum remaining, e.g. scout.session=20.")
    command("status")
    command("resume")
    command("stop").add_argument("reason")
    mission = command("trial")
    mission.add_argument("--seconds", type=positive, required=True, help="Timeout for this mission.")
    mission.add_argument("--no-discord", action="store_true", help="Keep this trial local. Automatic for repair checks.")
    mission.add_argument("--benchmark", help="Select a planned case during an active repair only.")
    grade = command("review")
    grade.add_argument("id")
    grade.add_argument("grades", type=Path)
    command("begin-repair").add_argument("issue")
    finish = command("finish-repair")
    finish.add_argument("id")
    finish.add_argument("--outcome", choices=("verified", "failed", "unverified"), required=True)
    finish.add_argument("--evidence", required=True)
    finish.add_argument("--trial")
    args = parser.parse_args(argv)
    try:
        run, code = execute(args)
        print(json.dumps({**run, "budget": budget.summary(run["budget"]),
                          "shared_account": budget.shared_account(run["budget"])}))
        return code
    except Rejected as error:
        print(error, file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(f"Run {args.action} unavailable ({type(error).__name__}). Check inputs and ownership.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
