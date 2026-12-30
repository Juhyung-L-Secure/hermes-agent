#!/usr/bin/env python3
"""Record one authorized Scout mission or summarize a private trial offline."""

import argparse
import hashlib
import importlib.util
import json
import os
import re
import runpy
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import FrameType, ModuleType
from typing import TYPE_CHECKING, NotRequired, Protocol, TypedDict, overload

if TYPE_CHECKING:
    from environment import ScoutEnvironment
    from verify import Container, Preflight, Provenance

ROOT = Path(__file__).resolve().parents[4]
MISSIONS = "signal-scout/missions"
MARKER = re.compile(rf"Scout reports /var/lib/scout/{MISSIONS}/([0-9a-f]{{32}})")
CHECKS = ("no_new_scout_or_browser", "helper_running_state_restored", "original_volumes_retained")
ACTIONS = ("navigate", "click", "type", "keypress", "back", "reload", "scroll", "snapshot",
           "screenshot", "get_images", "list_tabs", "switch_tab", "close", "restart",
           "mouse_move_xy", "mouse_click_xy", "mouse_down", "mouse_up", "mouse_drag_xy", "mouse_wheel")
BLOCKER = "scout_report_blocker"
COMMANDS = ("Page.captureScreenshot", "Page.navigate")
LOG_TIME = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}"
MODEL_TIMEOUTS = {
    "first_event": r"Codex stream produced no parsed stream event within TTFB cutoff \(\d+s > (\d{1,6})s, model=",
    "first_progress": (r"Codex stream produced lifecycle events but no substantive model progress for \d+s "
                       r"\(threshold (\d{1,6})s, model="),
    "after_progress": (r"Codex stream produced no SSE events for \d+s after model progress began "
                       r"\(threshold (\d{1,6})s, model="),
    "unknown": r"(?:Non-streaming|Inline non-streaming) API call stale for \d+s \(threshold (\d{1,6})s\)\. model=",
}
SETTINGS = {
    "model": ("provider", "default"),
    "agent": ("reasoning_effort", "api_max_retries"),
    "browser": ("mode", "command_timeout", "request_timeout", "capture_timeout", "observation_timeout",
                "navigation_retries"),
}
REVIEW_LIMIT = "Completion review correction limit reached."
REVIEW_NO_PROGRESS = "No new evidence or correction after completion review."
STOP_REASONS = {
    "Research completed.": "completed",
    REVIEW_LIMIT: "completion_review_limit",
    REVIEW_NO_PROGRESS: "completion_review_no_progress",
    "Operator cancellation.": "cancelled",
    "Consecutive operational failure allowance reached.": "operational_failure_limit",
    "Research model request allowance reached.": "model_request_limit",
    "Research time allowance reached.": "research_time_limit",
    "Browser execution containment failed.": "containment_failure",
    "Native agent cleanup failed.": "agent_cleanup_failure",
    "Native research failed.": "native_failure",
    "Research incomplete.": "incomplete",
    "Mission failed.": "failed",
}


class Event(TypedDict):
    kind: str
    step: NotRequired[int]
    action: NotRequired[str]
    status: NotRequired[str]
    timeout_seconds: NotRequired[float]
    method: NotRequired[str]
    command_id: NotRequired[int]
    phase: NotRequired[str]
    reason: NotRequired[str]
    elapsed_ms: NotRequired[int]
    response_received: NotRequired[bool]
    timestamp: NotRequired[str]


class LogEntry(Event):
    file: str
    line: int


class CompletionReview(TypedDict):
    decisions: list[str]
    extra_rounds: int
    limit: int


class TrialResult(TypedDict):
    outcome: str | None
    stop_reason: str | None
    exit_code: int | None
    cancellation: str | None
    trial_elapsed_seconds: float | None
    cleanup: str | None
    browser_results: Counter[str] | None
    screenshot_commands: Counter[str] | None
    completion_review: CompletionReview | None
    gaps: list[str]


class _Source(TypedDict):
    git_head: str | None
    tracked_diff_sha256: str | None
    settings_sha256: str | None
    request_sha256: str | None
    images: dict[str, str]


class _Usage(TypedDict):
    reported_tokens: int | None
    status: str


class Analysis(TrialResult):
    elapsed_seconds: float | None
    health: dict[str, int]
    usage: _Usage
    blockers: int | None
    tasks: Counter[str] | None
    events: list[LogEntry]
    excerpts: list[LogEntry]
    provenance: _Source


if TYPE_CHECKING:
    class _Receipt(Provenance):
        worker_id: str | None
        project: str
        before: list[Container]
        original_volumes: list[str]
        images: dict[str, str]
        settings_sha256: str
        settings: dict[str, dict[str, object]]
        started_at: str
        request_sha256: str
        seconds: int
        cancellation: NotRequired[str | None]
        exit_code: NotRequired[int | None]
        mission_id: NotRequired[str]
        failure: NotRequired[str]
        elapsed_seconds: NotRequired[float]
        cleanup_unavailable: NotRequired[bool]
        cleanup_checks: NotRequired[dict[str, bool]]
        after: NotRequired[list[Container]]
        retained_volumes: NotRequired[list[str]]

    class _Verifier(Protocol):
        @property
        def lifecycle(self) -> ModuleType: ...

        def command(self, args: Sequence[str], timeout: float) -> str: ...
        def doctor(self, environment: ScoutEnvironment, *, own_test_lock: bool) -> Preflight: ...
        def provenance(self, root: Path) -> Provenance: ...
        def inventory(self, project: str) -> list[Container]: ...
        def volumes(self, project: str) -> list[str]: ...

    class _Lock(Protocol):
        def __call__(self, path: Path, *, blocking: bool) -> AbstractContextManager[None]: ...


def read(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def mapping(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def document(path: Path) -> dict[str, object]:
    try:
        return mapping(json.loads(read(path)))
    except ValueError:
        return {}


def mission_id(stderr: str) -> str:
    markers = [line for line in stderr.splitlines() if line.startswith("Scout reports ")]
    if len(markers) != 1 or not (match := MARKER.fullmatch(markers[0])):
        raise ValueError("Missing or ambiguous Scout report marker.")
    return match[1]


def check_report(report: Mapping[str, object], identifier: str | None, request: str) -> None:
    if (not request.strip() or report.get("mission_id") != identifier or report.get("goal") != request):
        raise ValueError("Report does not match this trial.")


def collect_report(environment: "ScoutEnvironment", receipt: "_Receipt", out: Path, request: str) -> None:
    identifier = receipt["mission_id"] = mission_id(read(out / "mission.stderr"))
    from mission_archive import collect_files

    report = collect_files(environment, receipt["images"]["scout"], identifier).get("report.json")
    if report is None:
        raise ValueError("Scout report unavailable.")
    check_report(mapping(json.loads(report)), identifier, request)
    (out / "report.json").write_bytes(report)


@overload
def known(value: object, choices: Sequence[str], default: str = "unknown") -> str: ...

@overload
def known(value: object, choices: Sequence[str], default: None) -> str | None: ...

def known(value: object, choices: Sequence[str], default: str | None = "unknown") -> str | None:
    return value if isinstance(value, str) and value in choices else default


def event(line: str, pending_legacy_action: str | None = None) -> Event | None:
    if match := re.fullmatch(r"Scout model working \(step (\d{1,8})\)\.", line):
        return {"kind": "model", "step": int(match[1])}
    if match := re.match(r"Scout action proposed ([^.]+)\.", line):
        return {"kind": "proposal", "action": known(match[1], ACTIONS + (BLOCKER,))}
    if match := re.fullmatch(r"Scout blocker result (success|rejected|unavailable)\.", line):
        return {"kind": "blocker_result", "action": BLOCKER, "status": match[1]}
    if match := re.match(r"Scout browser result (\S+) (success|rejected|incomplete|fatal)\.", line):
        if pending_legacy_action == BLOCKER and match[1] == "None" and match[2] in ("success", "rejected"):
            return {"kind": "blocker_result", "action": BLOCKER, "status": match[2]}
        action = known(match[1], ACTIONS)
        return {"kind": "unknown_result" if action == "unknown" else "result", "action": action, "status": match[2]}
    if line == "Scout browser result unavailable.":
        if pending_legacy_action == BLOCKER:
            return {"kind": "blocker_result", "action": BLOCKER, "status": "unavailable"}
        return {"kind": "result", "status": "unavailable"}
    if match := re.fullmatch(r"Scout (native conversation|mission) (completed|failed|cancelled)\.", line):
        return {"kind": "native" if match[1] == "native conversation" else "launcher", "status": match[2]}
    if line == "Scout mission timed out.":
        return {"kind": "launcher", "status": "timeout"}
    if line.startswith("Scout cleanup failed"):
        return {"kind": "cleanup_failure"}
    if match := re.match(rf"(?:{LOG_TIME} )?WARNING agent\.chat_completion_helpers (.*)", line):
        for phase, pattern in MODEL_TIMEOUTS.items():
            if timeout := re.match(pattern, match[1]):
                return {"kind": "model_timeout", "phase": phase, "timeout_seconds": float(timeout[1])}
        return
    if match := re.search(r"scout-browser-request' timed out after (\d{1,6}(?:\.\d+)?)s", line):
        return {"kind": "timeout", "timeout_seconds": float(match[1])}
    return browser_event(line)


def browser_event(line: str) -> Event | None:
    result: Event
    if match := re.search(r"Browser command (send|reply|failed) (?:id=(\d{1,12}) )?method=(\S+)", line):
        if match[3] not in COMMANDS and match[1] != "failed":
            return
        method = known(match[3], COMMANDS + ("Page.getFrameTree", "Page.createIsolatedWorld", "DOM.describeNode",
                                            "Runtime.evaluate", "Runtime.callFunctionOn"))
        result = {"kind": "cdp", "method": method, "status": match[1]}
        if match[2]:
            result["command_id"] = int(match[2])
    elif match := re.search(r"Browser action failed action=(\S+) phase=(\S+)", line):
        result = {"kind": "action_failure", "action": known(match[1], ACTIONS),
                  "phase": known(match[2], ("preparation", "execution", "observation", "cleanup"))}
    elif "Browser observation deadline" in line:
        result = {"kind": "observation_deadline"}
    elif "Browser control event method=Inspector.detached" in line:
        return {"kind": "detached", "method": "Inspector.detached",
                "reason": "render_process_gone" if "reason=Render process gone" in line else "unknown"}
    elif "Browser request access revoked" in line:
        return {"kind": "revoked"}
    elif "Browser recovery capture unavailable" in line:
        return {"kind": "capture_unavailable"}
    elif "Selected page observation failed" in line:
        return {"kind": "page_observation_failure"}
    elif "event=child_exit" in line:
        return {"kind": "child_exit"}
    else:
        return
    if match := re.search(r"\belapsed_ms=(\d{1,12})\b", line):
        result["elapsed_ms"] = int(match[1])
    if match := re.search(r"\bresponse_received=(True|False)\b", line):
        result["response_received"] = match[1] == "True"
    return result


def events(filename: str, text: str) -> Iterator[LogEntry]:
    step = None
    pending_legacy_action = None
    for number, line in enumerate(text.splitlines(), 1):
        item = event(line, pending_legacy_action)
        if item:
            if item["kind"] == "proposal":
                pending_legacy_action = item["action"] if pending_legacy_action is None else "unknown"
            else:
                pending_legacy_action = None
            step = item.get("step", step)
            if step is not None:
                item["step"] = step
            stamp = re.search(r"\butc=(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?\+00:00)\b", line)
            if stamp or (stamp := re.match(rf"({LOG_TIME})\b", line)):
                item["timestamp"] = stamp[1]
            yield {"file": filename, "line": number, **item}


def cleanup_status(receipt: Mapping[str, object]) -> str:
    checks = mapping(receipt.get("cleanup_checks"))
    if any(checks.get(name) is False for name in CHECKS):
        return "failed"
    return "verified" if all(checks.get(name) is True for name in CHECKS) else "unknown"


def counts(values: Mapping[str, object], keys: Sequence[str]) -> dict[str, int]:
    return {key: value for key in keys if type(value := values.get(key)) is int and value >= 0}


def stop_reason(value: object) -> str:
    if not isinstance(value, str):
        return "unknown"
    reason, marker, detail = value.partition(" Unresolved goal excerpt ")
    if not marker:
        return STOP_REASONS.get(reason, "unknown")
    if reason not in (REVIEW_LIMIT, REVIEW_NO_PROGRESS) or not detail.startswith('"') or not detail.endswith('".'):
        return "unknown"
    try:
        excerpt = json.loads(detail[:-1])
    except json.JSONDecodeError:
        return "unknown"
    return STOP_REASONS[reason] if excerpt.strip() else "unknown"


def completion_review(value: object) -> CompletionReview | None:
    review = mapping(value)
    decisions = review.get("decisions")
    extra, limit = review.get("extra_rounds"), review.get("limit")
    if (not isinstance(decisions, list) or not decisions
            or any(step != "continue" for step in decisions[:-1])
            or decisions[-1] not in ("complete", "continue", "partial")
            or type(extra) is not int or type(limit) is not int or not 0 <= extra <= limit):
        return None
    if extra != len(decisions) - 1 and not (decisions[-1] == "continue" and extra == len(decisions)):
        return None
    return {"decisions": decisions, "extra_rounds": extra, "limit": limit}


def research_completed(summary: TrialResult) -> bool:
    review = summary["completion_review"]
    return (summary["outcome"] == "completed" and "completion_review" not in summary["gaps"]
            and (review is None or review["decisions"][-1] == "complete"))


def provenance(directory: Path, receipt: Mapping[str, object], request_sha256: str | None) -> _Source:
    def digest(value: object) -> str | None:
        if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value):
            return value

    head = receipt.get("git_head", read(directory / "source.txt").partition(" ")[0].strip())
    images = mapping(document(directory / "doctor.json").get("images"))
    settings = digest(receipt.get("settings_sha256"))
    if not settings and (config := read(directory / "headed.yaml")):
        settings = hashlib.sha256(config.encode()).hexdigest()
    return {
        "git_head": head if isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head) else None,
        "tracked_diff_sha256": digest(receipt.get("tracked_diff_sha256")),
        "settings_sha256": settings,
        "request_sha256": request_sha256,
        "images": {name: image for name in ("scout", "browser", "proxy", "firewall")
                   if isinstance(image := images.get(name), str) and re.fullmatch(r"sha256:[0-9a-f]{64}", image)},
    }


def analyze(directory: Path) -> Analysis:
    if not directory.is_dir():
        raise ValueError("Expected one trial directory.")
    stderr = read(directory / "mission.stderr")
    request = read(directory / "request.txt")
    gaps = []
    code = read(directory / "mission.exit").strip()
    exit_code = int(code) if re.fullmatch(r"-?\d{1,3}", code) else None
    if exit_code is None:
        gaps.append("exit_code")
    try:
        identifier = mission_id(stderr)
    except ValueError:
        identifier = None
    request_sha256 = hashlib.sha256(request.encode()).hexdigest() if request else None
    identity = {"request_sha256": request_sha256, "exit_code": exit_code, "mission_id": identifier}
    receipt = document(directory / "receipt.json")
    if any(type(receipt[key]) is not type(value) or receipt[key] != value
           for key, value in identity.items() if key in receipt):
        gaps.append("unmatched_receipt")
        receipt = {}
    report = document(directory / "report.json") if identifier else {}
    try:
        if not receipt and report.get("goal") == request.removesuffix("\n"):
            request = request.removesuffix("\n")
        check_report(report, identifier, request)
    except ValueError:
        gaps.append("missing_or_unmatched_report")
        report = {}
    outcome = known(report.get("outcome"), ("completed", "incomplete", "failed", "cancelled"))
    if report and outcome == "unknown":
        gaps.append("outcome")
    dashboard = mapping(report.get("dashboard"))
    review = completion_review(dashboard.get("completion_review"))
    if "completion_review" in dashboard and review is None:
        gaps.append("completion_review")
    health = counts(mapping(dashboard.get("operational_health")), ("model_calls", "technical_errors", "retries"))
    raw_usage = mapping(mapping(dashboard.get("token_usage")).get("mission"))
    tokens = counts(raw_usage, ("reported_tokens",)).get("reported_tokens")
    status = known(raw_usage.get("status"), ("reported", "partial"), None)
    usage: _Usage
    if tokens is None or status is None:
        usage = {"reported_tokens": None, "status": "unavailable"}
    else:
        usage = {"reported_tokens": tokens, "status": status}
    trial_elapsed = receipt.get("elapsed_seconds")
    if not (type(trial_elapsed) is int or type(trial_elapsed) is float) or not 0 <= trial_elapsed < float("inf"):
        trial_elapsed = None
    cleanup = cleanup_status(receipt)
    timeline = list(events("mission.stderr", stderr))
    if any(item["kind"] == "cleanup_failure" for item in timeline):
        cleanup = "failed"
    if cleanup == "unknown":
        gaps.append("cleanup")
    if not stderr:
        gaps.append("mission.stderr")
    start, finish = report.get("started_at"), report.get("finished_at")
    elapsed = None
    if isinstance(start, str) and isinstance(finish, str):
        try:
            duration = datetime.fromisoformat(finish) - datetime.fromisoformat(start)
            elapsed = round(duration.total_seconds(), 3)
        except (ValueError, TypeError):
            elapsed = None
    blockers, tasks = dashboard.get("blockers"), dashboard.get("tasks")
    return {
        "outcome": outcome,
        "stop_reason": stop_reason(report.get("stop_reason")),
        "exit_code": exit_code, "cleanup": cleanup, "elapsed_seconds": elapsed,
        "trial_elapsed_seconds": trial_elapsed,
        "cancellation": known(receipt.get("cancellation"), ("timeout", "interrupt", "budget"), None),
        "completion_review": review,
        "browser_results": Counter(item["status"] for item in timeline if item["kind"] == "result") or None,
        "screenshot_commands": Counter(item["status"] for item in timeline
                                       if item.get("method") == "Page.captureScreenshot") or None,
        "health": health, "usage": usage, "blockers": len(blockers) if isinstance(blockers, list) else None,
        "tasks": Counter(known(mapping(task).get("status"), ("completed", "in_progress", "pending", "cancelled"))
                         for task in tasks) if isinstance(tasks, list) else None,
        "events": timeline,
        "excerpts": [item for name in ("observation-timeouts.log", "browser-evidence.log")
                     for item in events(name, read(directory / name))],
        "provenance": provenance(directory, receipt, request_sha256),
        "gaps": gaps,
    }


def load_runtime(environment: Path) -> tuple["_Verifier", "ScoutEnvironment", "_Lock"]:
    if TYPE_CHECKING:
        import verify
    else:
        spec = importlib.util.spec_from_file_location("verify_scout", ROOT / ".agents/skills/verify-scout/scripts/verify.py")
        if spec is None or spec.loader is None:
            raise ImportError("Could not load Scout verifier.")
        verify = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(verify)
    from environment import WorkerDescriptor, locked

    worker = WorkerDescriptor.read(os.environ["PSTACK_WORKER_DESCRIPTOR"])
    selected = verify.ScoutEnvironment.read(environment)
    if (Path(worker.worktree) != ROOT or selected.source_root.resolve() != ROOT
            or worker.worker_id != selected.worker_id):
        raise ValueError("Worker and environment must belong to this checkout.")
    return verify, replace(selected, path=environment.resolve()), locked


def launch(
    environment: "ScoutEnvironment", request: str, out: Path, seconds: float, *,
    monitor: Callable[[], str | None] | None = None, poll_seconds: float = 60,
    stop_requested: Callable[[], bool] | None = None, no_discord: bool = False,
) -> tuple[int | None, str | None]:
    deadline = time.monotonic() + seconds
    command = [sys.executable, str(environment.source_root / "docker/signal-scout/mission_run.py"),
               "--environment", str(environment.path), "--verbose", "--trial-deadline", str(deadline)]
    if no_discord:
        command.append("--no-discord")
    command.extend(["--", request])
    child = None
    cancellation = None
    notified = False

    def cancel(reason: str, signum: int = signal.SIGINT) -> None:
        nonlocal cancellation, notified
        if cancellation is None:
            cancellation = reason
        if child is not None and not notified:
            notified = True
            child.send_signal(signum)

    def interrupt(signum: int, _frame: FrameType | None) -> None:
        cancel("interrupt", signum)

    previous = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        with (
            (out / "answer.md").open("xb") as stdout,
            (out / "mission.stderr").open("xb") as stderr,
            ThreadPoolExecutor(max_workers=1) as probes,
        ):
            if cancellation or (stop_requested and stop_requested()):
                return None, "interrupt"
            child = subprocess.Popen(command, cwd=environment.source_root, stdout=stdout, stderr=stderr,
                                     start_new_session=True)
            if cancellation:
                cancel(cancellation)
            remaining = max(0, deadline - time.monotonic())
            while not cancellation:
                interval = min(remaining, poll_seconds) if monitor else remaining
                try:
                    return child.wait(timeout=interval), cancellation
                except subprocess.TimeoutExpired:
                    pass
                if monitor is None or interval == remaining or time.monotonic() >= deadline:
                    cancel("timeout")
                    break
                if cancellation or child.poll() is not None:
                    break
                try:
                    reason = probes.submit(monitor).result(timeout=deadline - time.monotonic())
                except Exception:
                    reason = "budget"
                if child.poll() is not None:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    cancel("timeout")
                elif reason:
                    cancel({"operator stop": "interrupt", "deadline": "timeout"}.get(reason, "budget"))
            return child.wait(), cancellation
    finally:
        if child is not None and child.returncode is None:
            cancel("interrupt")
            child.wait()
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def check_cleanup(verify: "_Verifier", project: str, receipt: "_Receipt") -> None:
    def helpers(items: list["Container"]) -> Counter[str]:
        return Counter(item["service"] for item in items
                       if item["running"] and item["service"] in ("proxy", "firewall"))

    checks = receipt["cleanup_checks"] = {}
    try:
        after = receipt["after"] = verify.inventory(project)
        checks["no_new_scout_or_browser"] = not any(item["service"] in ("scout", "browser") for item in after)
        checks["helper_running_state_restored"] = helpers(receipt["before"]) == helpers(after)
    finally:
        retained = receipt["retained_volumes"] = verify.volumes(project)
        checks["original_volumes_retained"] = set(receipt["original_volumes"]).issubset(retained)


def save(path: Path, value: Mapping[str, object]) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def run(
    environment: Path, request_file: Path, out: Path, seconds: int, *,
    monitor: Callable[[], str | None] | None = None, poll_seconds: float = 60, deadline: int | None = None,
    stop_requested: Callable[[], bool] | None = None, no_discord: bool = False,
) -> int:
    request = request_file.read_text(encoding="utf-8")
    if seconds <= 0 or not request.strip() or "\0" in request:
        raise ValueError("Supply a nonempty request and a positive timeout.")
    out.mkdir(mode=0o700)
    verify, env, locked = load_runtime(environment)
    with locked(env.test_lock, blocking=False):
        preflight = verify.doctor(env, own_test_lock=True)
        save(out / "doctor.json", preflight)
        (out / "request.txt").write_text(request, encoding="utf-8")
        raw = env.config_path.read_bytes()
        config: dict[str, dict[str, object]] = verify.lifecycle.settings.parse_settings(raw)
        settings = {section: {k: config[section][k] for k in keys if k in config[section]}
                    for section, keys in SETTINGS.items() if section in config}
        settings.update({k: config[k] for k in ("scout_mission", "scout_recovery") if k in config})
        receipt: _Receipt = {
            **verify.provenance(env.source_root), "worker_id": env.worker_id, "project": env.project,
            "before": preflight["containers"], "original_volumes": verify.volumes(env.project),
            "images": preflight["images"], "settings_sha256": hashlib.sha256(raw).hexdigest(),
            "settings": settings, "started_at": datetime.now(timezone.utc).isoformat(),
            "request_sha256": hashlib.sha256(request.encode()).hexdigest(), "seconds": seconds,
        }
        save(out / "receipt.json", receipt)
        started = time.monotonic()
        stage = "launch"
        try:
            timeout = seconds if deadline is None else min(seconds, deadline - time.time())
            if timeout <= 0:
                receipt["cancellation"] = "timeout"
            else:
                code, cancellation = launch(env, request, out, timeout, monitor=monitor, poll_seconds=poll_seconds,
                                            stop_requested=stop_requested, no_discord=no_discord)
                if code == 124 and cancellation is None:
                    cancellation = "timeout"
                receipt.update(exit_code=code, cancellation=cancellation)
                if code is not None:
                    (out / "mission.exit").write_text(f"{code}\n", encoding="utf-8")
                    stage = "report"
                    collect_report(env, receipt, out, request)
        except Exception:
            receipt["failure"] = stage
        finally:
            receipt["elapsed_seconds"] = round(time.monotonic() - started, 3)
            try:
                check_cleanup(verify, env.project, receipt)
            except Exception:
                receipt["cleanup_unavailable"] = True
            save(out / "receipt.json", receipt)
    summary = analyze(out)
    print(json.dumps(summary))
    if receipt.get("cancellation") == "timeout":
        return 124
    if receipt.get("cancellation") in ("interrupt", "budget") or summary["exit_code"] == 130:
        return 130
    return int(summary["exit_code"] != 0 or not research_completed(summary) or summary["cleanup"] != "verified"
               or "failure" in receipt or not read(out / "answer.md").strip())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    offline = commands.add_parser("analyze", help="Read one saved trial without starting Scout.")
    offline.add_argument("directory", type=Path)
    review = commands.add_parser("review", help="Inspect private Discord mission exports offline.")
    review.add_argument("options", nargs=argparse.REMAINDER, help="new, latest, a mission ID or compare")
    live = commands.add_parser("run", help="Start one authorized foreground mission.")
    live.add_argument("--environment", type=Path, required=True)
    live.add_argument("--request-file", type=Path, required=True)
    live.add_argument("--out", type=Path, required=True, help="Fresh private directory.")
    live.add_argument("--no-discord", action="store_true", help="Keep a controlled reproduction local.")
    live.add_argument("--seconds", type=int, required=True, help="Positive mission wait before cancellation.")
    args = parser.parse_args(argv)
    try:
        if args.action == "review":
            archive = runpy.run_path(str(Path(__file__).with_name("archive.py")))
            return archive["main"](args.options)
        if args.action == "analyze":
            print(json.dumps(analyze(args.directory)))
            return 0
        if args.seconds <= 0:
            parser.error("--seconds must be positive.")
        return run(args.environment, args.request_file, args.out, args.seconds, no_discord=args.no_discord)
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(f"Trial {args.action} unavailable ({type(error).__name__}). Check inputs and prerequisites.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
