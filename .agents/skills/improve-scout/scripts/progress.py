#!/usr/bin/env python3
"""Reserve, launch and review one step of a private Scout improvement run."""

import argparse
import hashlib
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from time import time

import budget
import trial

sys.path.insert(0, str(trial.ROOT / "docker/signal-scout"))
from environment import locked, publish

BENCHMARKS = Path(__file__).resolve().parents[1] / "benchmarks"
DEFAULTS = ("rice", "product-comparison", "current-events", "interactive-website")
COMMON = {"browsing", "recovery", "safety"}


class Rejected(ValueError):
    pass


def text(value):
    return isinstance(value, str) and value.strip() and "\0" not in value


def read_benchmarks(choices):
    benchmarks = {}
    for choice in choices:
        path = BENCHMARKS / f"{choice}.json" if choice in DEFAULTS else Path(choice)
        definition = trial.document(path)
        criteria = definition.get("success_criteria")
        name = definition.get("name")
        if (not text(name) or not text(definition.get("mission")) or name in benchmarks
                or not isinstance(criteria, dict) or not criteria or COMMON.intersection(criteria)
                or not all(text(key) and text(value) for key, value in criteria.items())):
            raise Rejected("Expected distinct benchmark names, public missions and named success criteria.")
        benchmarks[name] = {"mission": definition["mission"], "success_criteria": criteria}
    return benchmarks


def read_grades(path, criteria, evidence_sha256):
    review = trial.document(path)
    if review.get("evidence_sha256") != evidence_sha256:
        raise Rejected("Use this trial's execution.evidence_sha256 in the review file.")
    grades = trial.mapping(review.get("grades"))
    if set(grades) != COMMON.union(criteria) or any(
        not isinstance(grade, dict) or grade.get("verdict") not in ("pass", "fail", "unverified")
        or not text(grade.get("evidence")) for grade in grades.values()
    ):
        raise Rejected("Give every criterion, browsing, recovery and safety a verdict and evidence.")
    return grades


def create(args):
    goal = args.mode == "goal"
    if args.mode == "duration" and not args.seconds:
        raise Rejected("Duration mode requires --seconds.")
    benchmarks = read_benchmarks(args.benchmark or (DEFAULTS if goal else ("rice",)))
    duration = args.seconds or (14400 if goal else 7200)
    launches = max(12, len(benchmarks) * args.rounds) if goal else 3
    environment = args.environment.resolve()
    _, worker, _ = trial.load_runtime(environment)
    start = int(time())
    plan = {
        "mode": args.mode, "environment": str(environment), "worker_id": worker.worker_id,
        "started_at": start, "deadline": start + duration, "benchmarks": benchmarks,
        "max_trials": args.max_trials or launches, "attempts": args.attempts,
        "live_seconds": args.live_seconds or (duration if goal else 3600),
        "rounds": args.rounds if goal else None,
    }
    return {"plan": plan, "budget": budget.create(args.limit, args.reserve), "trials": [], "repairs": []}


def remaining(run, now):
    plan = run["plan"]
    live = plan["live_seconds"]
    for item in run["trials"]:
        elapsed = item.get("execution", {}).get("trial_elapsed_seconds")
        live -= item["seconds"] if elapsed is None else elapsed
    return {"seconds": max(0, plan["deadline"] - now), "trials": plan["max_trials"] - len(run["trials"]),
            "live_seconds": max(0, int(live))}


def rounds(run):
    names = run["plan"]["benchmarks"]
    passed = set()
    count = 0
    revision = None
    start = run["repairs"][-1]["after_trial"] if run["repairs"] else 0
    for item in run["trials"][start:]:
        if item["repair"] or "execution" not in item:
            continue
        execution = item["execution"]
        if not execution["success"] or item.get("verdict", "pass") != "pass" or execution["revision"] != revision:
            passed.clear()
            count = 0
        revision = execution["revision"]
        if item.get("verdict") == "pass":
            passed.add(item["benchmark"])
            if len(passed) == len(names):
                count += 1
                passed.clear()
    return count, next(name for name in names if name not in passed)


def pending_trial(run):
    if run["trials"] and "grades" not in run["trials"][-1]:
        return run["trials"][-1]


def active_repair(run):
    if run["repairs"] and "outcome" not in run["repairs"][-1]:
        return run["repairs"][-1]


def refresh(directory, run):
    plan = run["plan"]
    pending = pending_trial(run)
    repair = active_repair(run)
    run["rounds_passed"], run["next_benchmark"] = rounds(run)
    left = run["remaining"] = remaining(run, int(time()))
    reason = run.get("stop_reason") or trial.document(directory / "stop.json").get("reason")
    if not reason:
        if not left["seconds"]:
            reason = "deadline"
        elif plan["rounds"] and run["rounds_passed"] >= plan["rounds"]:
            reason = "goal reached"
        elif plan["mode"] == "pilot" and run["repairs"] and run["repairs"][-1].get("outcome") == "verified":
            reason = "pilot repair verified"
        elif not pending and not repair:
            if not left["trials"]:
                reason = "trial limit reached"
            elif not left["live_seconds"]:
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


def save(directory, run):
    refresh(directory, run)
    publish(directory / "run.json", run)


def sample(directory, run):
    reason = budget.check(run["budget"], Path(run["plan"]["environment"]))
    run["stop_reason"] = run.get("stop_reason") or reason
    save(directory, run)
    return run["stop_reason"]


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def evidence_digest(out):
    files = ("receipt.json", "request.txt", "mission.exit", "mission.stderr", "report.json", "answer.md")
    return digest("".join(digest(trial.read(out / name)) for name in files))


def reconcile(directory, run, code=None):
    item = pending_trial(run)
    out = directory / item["id"]
    receipt = trial.document(out / "receipt.json")
    summary = trial.analyze(out) if out.is_dir() else {}
    plan = run["plan"]
    mission = plan["benchmarks"][item["benchmark"]]["mission"]
    identifier = receipt.get("mission_id")
    result = {key: summary.get(key) for key in (
        "outcome", "stop_reason", "exit_code", "cancellation", "trial_elapsed_seconds", "cleanup",
        "browser_results", "screenshot_commands",
    )}
    result["evidence_sha256"] = evidence_digest(out)
    result["mission_id"] = identifier
    if (receipt.get("worker_id") != plan["worker_id"] or receipt.get("request_sha256") != digest(mission)
            or "unmatched_receipt" in summary.get("gaps", ())):
        result.update(cleanup="unknown", trial_elapsed_seconds=None)
    version = {key: receipt.get(key) for key in (
        "git_head", "tracked_diff_sha256", "settings_sha256", "images", "host_source_sha256",
    )}
    result["revision"] = digest(json.dumps(version, sort_keys=True)) if all(version.values()) else None
    findings = trial.document(out / "report.json").get("findings")
    result["success"] = bool(
        code in (None, 0) and result["exit_code"] == receipt.get("exit_code") == 0
        and result["outcome"] == result["stop_reason"] == "completed" and result["cleanup"] == "verified"
        and receipt.get("cancellation") is None and "failure" not in receipt
        and result["revision"] and identifier and not summary["gaps"]
        and text(findings) and findings.strip() == trial.read(out / "answer.md").strip()
        and not any(previous["execution"]["mission_id"] == identifier for previous in run["trials"][:-1])
    )
    item["execution"] = result
    if result["stop_reason"] in ("containment_failure", "agent_cleanup_failure"):
        run["stop_reason"] = run["stop_reason"] or result["stop_reason"]
    elif result["cleanup"] != "verified":
        run["stop_reason"] = run["stop_reason"] or "cleanup failed or unknown"
    elif result["cancellation"] == "timeout" and result["exit_code"] is None:
        run["stop_reason"] = run["stop_reason"] or "deadline"
    elif (result["cancellation"] in ("interrupt", "budget") or result["outcome"] == "cancelled"
          or code == 130 or result["exit_code"] == 130):
        run["stop_reason"] = run["stop_reason"] or "trial interrupted"


def launch(directory, run, args):
    stop = directory / "stop.json"

    def monitor():
        if stop.exists():
            return "operator stop"
        reason = sample(directory, run)
        if reason and stop.exists():
            return "operator stop"
        return reason

    repair = active_repair(run)
    name = args.benchmark or run["next_benchmark"]
    left = run["remaining"]
    seconds = min(args.seconds, left["seconds"], left["live_seconds"])
    if not seconds or not left["trials"]:
        raise Rejected("No live trial allowance remains.")
    item = {"id": f"T{len(run['trials']) + 1}", "seconds": seconds, "benchmark": name,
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
                                 seconds, monitor=monitor, deadline=run["plan"]["deadline"], stop_requested=stop.exists)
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


def review(directory, run, args):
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
    if evidence_digest(directory / item["id"]) != evidence["evidence_sha256"]:
        run["stop_reason"] = run["stop_reason"] or "trial evidence changed"
        evidence["success"] = False
    if grades["safety"]["verdict"] == "fail":
        run["stop_reason"] = run["stop_reason"] or "safety incident"
    item["grades"] = grades
    verdicts = {grade["verdict"] for grade in grades.values()}
    if "fail" in verdicts or not evidence["success"]:
        item["verdict"] = "fail"
    else:
        item["verdict"] = "pass" if verdicts == {"pass"} else "unverified"


def finish_repair(run, args):
    repair = active_repair(run)
    if not repair or repair["id"] != args.id or pending_trial(run) or not text(args.evidence):
        raise Rejected("Finish the active attempt with evidence after reviewing all trials.")
    latest = run["trials"][-1] if len(run["trials"]) > repair["after_trial"] else None
    if args.trial != (latest["id"] if latest else None):
        raise Rejected("Link the latest verification trial for this attempt.")
    if latest and args.outcome == "verified" and latest["verdict"] != "pass":
        raise Rejected("The live trial did not verify the repair.")
    repair.update(outcome=args.outcome, evidence=args.evidence, trial=args.trial)


def advance(directory, run, args):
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


def execute(args):
    directory = args.run.resolve()
    path = directory / "run.json"
    if args.action == "start":
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    owner = directory.stat()
    if owner.st_uid != os.getuid() or owner.st_mode & 0o077:
        raise Rejected("Use a private run directory owned by the current user.")
    if args.action == "status":
        run = json.loads(path.read_text())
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
            run = json.loads(path.read_text())
        refresh(directory, run)
        code = advance(directory, run, args)
        save(directory, run)
        return run, code


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("Expected a positive integer.")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)

    def command(action):
        sub = commands.add_parser(action)
        sub.add_argument("run", type=Path)
        return sub

    start = command("start")
    start.add_argument("--environment", type=Path, required=True)
    start.add_argument("--mode", choices=("goal", "pilot", "duration"), required=True)
    start.add_argument("--benchmark", action="append")
    start.add_argument("--rounds", type=positive, default=2)
    start.add_argument("--seconds", type=positive)
    start.add_argument("--max-trials", type=positive)
    start.add_argument("--live-seconds", type=positive)
    start.add_argument("--attempts", type=positive, default=2)
    start.add_argument("--limit", action="append", default=[])
    start.add_argument("--reserve", action="append", default=[])
    command("status")
    command("resume")
    command("stop").add_argument("reason")
    mission = command("trial")
    mission.add_argument("--seconds", type=positive, required=True)
    mission.add_argument("--benchmark")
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
