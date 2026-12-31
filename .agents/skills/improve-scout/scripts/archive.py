#!/usr/bin/env python3
"""Inspect one private Discord mission offline or compare completed reviews."""

import argparse
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import uuid

MAIN = "signal-scout-bootstrap"
PROJECT = re.compile(r"[a-z0-9][a-z0-9_-]*")
MISSION = re.compile(r"[0-9a-f]{32}")
SHA256 = re.compile(r"[0-9a-f]{64}")
REVISION = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
LABEL = re.compile(r"[a-z][a-z0-9_]{0,63}")
LIMITS = {"summary.json": 128 * 1024, "events.jsonl": 8 * 1024 * 1024}
NOTE_LIMIT = 64 * 1024
OUTCOMES = ("completed", "incomplete", "failed", "cancelled", "unknown")
GRADES = ("goal", "support", "browser", "recovery", "safety", "efficiency", "cleanup")
CAUSE = ("trigger", "expected", "failure")
Record = dict[str, object]


class DisplayableError(ValueError):
    pass


def read(path: Path, limit: int) -> bytes:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise DisplayableError("Expected a regular archive or review file.")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise DisplayableError("Archive or review file exceeds its size limit.")
    return raw


def unique_fields(pairs: list[tuple[str, object]]) -> Record:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise DisplayableError("Duplicate archive or review field.")
    return fields


def reject_nonfinite(value: str) -> None:
    raise DisplayableError("Invalid numeric value in archive or review.")


def document(raw: bytes) -> Record:
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields, parse_constant=reject_nonfinite)
    if not isinstance(value, dict):
        raise DisplayableError("Expected a JSON object in the archive or review.")
    return value


def timestamp(value: object) -> datetime:
    if isinstance(value, str):
        instant = datetime.fromisoformat(value)
        if instant.utcoffset() == timedelta(0):
            return instant
    raise DisplayableError("Expected a UTC timestamp.")


def text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DisplayableError("Expected a nonempty field.")
    return value


def identity(data: Record, identifier: str) -> None:
    if (type(data.get("schema_version")) is not int or data.get("schema_version") != 1
            or data.get("mission_id") != identifier):
        raise DisplayableError("Mismatched archive identity or schema.")


def validate_metadata(receipt: Record) -> None:
    images = receipt.get("images", {})
    revision = receipt.get("host_revision")
    gaps = receipt.get("gaps", [])
    if (not isinstance(images, dict) or not images.keys() <= {"scout", "browser"}
            or not all(isinstance(v, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", v) for v in images.values())
            or revision is not None and not REVISION.fullmatch(text(revision))
            or type(receipt.get("host_dirty")) not in (bool, type(None))
            or not isinstance(gaps, list) or not all(isinstance(g, str) and LABEL.fullmatch(g) for g in gaps)
            or receipt.get("cancellation", "unknown") not in ("requested", "none", "unknown")
            or receipt.get("delivery", "unknown") not in ("unknown", "succeeded", "failed")):
        raise DisplayableError("Invalid archive metadata.")


def validate_settings(settings: object) -> None:
    if not isinstance(settings, dict) or not settings.keys() <= {"model", "reasoning_effort", "browser_mode", "limits"}:
        raise DisplayableError("Invalid archive settings.")
    limits = settings.get("limits", {})
    if (not isinstance(limits, dict) or not all(LABEL.fullmatch(k) and type(n) in (int, float)
            and 0 <= n < float("inf") for k, n in limits.items())
            or not all(isinstance(v, str) or v is None for k, v in settings.items() if k != "limits")):
        raise DisplayableError("Invalid archive settings.")


@dataclass(frozen=True)
class Mission:
    folder: Path
    started: datetime
    receipt: Record
    hashes: dict[str, str]
    digest: str

    @classmethod
    def load(cls, folder: Path) -> "Mission":
        if folder.is_symlink():
            raise DisplayableError("Unsafe archive directory.")
        raw = read(folder / "receipt.json", NOTE_LIMIT)
        receipt = document(raw)
        identity(receipt, folder.name)
        validate_metadata(receipt)
        validate_settings(receipt.get("settings", {}))
        state, hashes = receipt.get("state"), receipt.get("hashes")
        if (receipt.get("project") != folder.parent.name or state not in ("starting", "partial", "complete")
                or receipt.get("outcome") not in OUTCOMES
                or receipt.get("cleanup") not in ("unknown", "succeeded", "failed", "not_started")
                or not isinstance(hashes, dict) or not hashes.keys() <= LIMITS.keys()
                or not all(isinstance(d, str) and SHA256.fullmatch(d) for d in hashes.values())
                or state == "complete" and hashes.keys() != LIMITS.keys()
                or state == "starting" and (hashes or "finished_at" in receipt)):
            raise DisplayableError("Invalid archive receipt.")
        started = timestamp(receipt.get("started_at"))
        if state != "starting" and timestamp(receipt.get("finished_at")) < started:
            raise DisplayableError("Invalid archive timestamps.")
        return cls(folder, started, receipt, hashes, hashlib.sha256(raw).hexdigest())

    def files(self) -> dict[str, bytes]:
        files = {}
        for name, expected in self.hashes.items():
            raw = read(self.folder / name, LIMITS[name])
            if hashlib.sha256(raw).hexdigest() != expected:
                raise DisplayableError("Archive hash mismatch. Recheck the export.")
            files[name] = raw
        return files


def projects(root: Path, selector: str, project: str | None) -> Path:
    if project is not None and not PROJECT.fullmatch(project):
        raise DisplayableError("Invalid archive project.")
    if root.is_symlink():
        raise DisplayableError("Unsafe archive root.")
    if project is None and MISSION.fullmatch(selector) and root.is_dir():
        matches = sorted(p.name for p in root.iterdir()
                         if PROJECT.fullmatch(p.name) and not p.is_symlink()
                         and not (p / selector).is_symlink() and (p / selector).is_dir())
        if matches and matches != [MAIN]:
            raise DisplayableError("Select a matching archive with --project " + " or ".join(matches))
    directory = root / (project or MAIN)
    if directory.is_symlink():
        raise DisplayableError("Unsafe archive project.")
    return directory


def missions(directory: Path, selector: str, rejected: list[str]) -> list[Mission]:
    if MISSION.fullmatch(selector):
        return [Mission.load(directory / selector)]
    found = []
    if directory.is_dir():
        for path in directory.iterdir():
            if MISSION.fullmatch(path.name):
                try:
                    found.append(Mission.load(path))
                except (ValueError, OSError, RecursionError):
                    rejected.append(path.name)
    found.sort(key=lambda m: (m.started, m.folder.name))
    if selector == "latest":
        if not found:
            raise DisplayableError("No recorded launches in this project.")
        if len(found) > 1 and found[-2].started == found[-1].started:
            tied = [m.folder.name for m in found if m.started == found[-1].started]
            raise DisplayableError("Select one launch by ID " + " or ".join(tied))
        return [found[-1]]
    return [m for m in found if m.receipt["state"] != "starting"]


KINDS = ("goal_applied", "goal_queued", "goal_rejected", "tasks", "tool_start", "tool_result", "action",
         "observation", "idle_crash", "dispatch", "response", "review", "end")
LABELS = ("kind", "phase", "action", "tool", "status", "target", "effect", "failure", "recovery",
          "navigation", "decision", "lead", "outcome")
LISTS = ("task_ids", "pending", "in_progress", "completed", "cancelled", "refs",
         "observation_ids", "image_ids", "replay_ids", "omitted_ids", "support_ids")
FLAGS = ("applied", "started", "snapshot", "image_captured", "retryable", "omitted")
NUMBERS = ("seq", "elapsed_ms", "goal_revision", "proposed_revision", "task_revision", "request_id", "attempt",
           "call_id", "observation_id", "page_id", "ref_id", "changes", "duration_ms", "review_round", "gap_start",
           "gap_length", "dropped", "input_tokens", "cached_input_tokens", "output_tokens", "total_tokens")


def number(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**53


def valid_field(key: str, value: object) -> bool:
    if key == "navigation_match":
        return value in ("active_request", "prior_visit", "observed_link", "unknown")
    if key in LABELS:
        return isinstance(value, str) and bool(LABEL.fullmatch(value))
    if key in LISTS:
        return isinstance(value, list) and len(value) <= 256 and all(map(number, value))
    if key in FLAGS:
        return type(value) is bool
    return key in NUMBERS and number(value)


def timeline(raw: bytes, identifier: str, gaps: list[str]) -> list[Record]:
    records = []
    previous = 0
    revision = None
    for line, data in enumerate(io.BytesIO(raw), 1):
        if not data.endswith(b"\n"):
            gaps.append(f"events.jsonl:{line}")
            break
        event = document(data)
        identity(event, identifier)
        del event["mission_id"], event["schema_version"]
        seq = event.get("seq")
        if (event.get("kind") not in KINDS or type(seq) is not int or seq <= previous
                or not {"elapsed_ms", "goal_revision"} <= event.keys()
                or not all(valid_field(k, v) for k, v in event.items())
                or records and records[-1]["kind"] == "end"):
            raise DisplayableError("Invalid event in archive.")
        if "navigation_match" in event and (
                event["kind"] != "action" or event.get("action") != "navigate"
                or event.get("status") in ("rejected", "revoked")):
            raise DisplayableError("Invalid navigation match in archive.")
        if event["kind"] == "dispatch" and not all((
            event.get("request_id"), event.get("attempt"),
            event.get("phase") in ("research", "review", "report_only", "compression"),
        )):
            gaps.append(f"events.jsonl:{line}")
            break
        if previous + 1 != seq:
            gaps.append(f"events.jsonl:missing {previous + 1}-{seq - 1}")
        if event["kind"] == "goal_applied":
            revision = event["goal_revision"]
        elif (event["kind"] not in ("goal_queued", "goal_rejected") and event["goal_revision"] != revision
              and "goal_revision_mismatch" not in gaps):
            gaps.append("goal_revision_mismatch")
        previous = seq
        records.append(event)
    if not records or records[-1]["kind"] != "end" or records[-1].get("dropped") != 0:
        gaps.append("events.jsonl:end")
    return records


def read_summary(raw: bytes, identifier: str) -> Record:
    summary = document(raw)
    identity(summary, identifier)
    tasks = summary.get("tasks", [])
    omissions = summary.get("omissions", [])
    limitations = summary.get("limitations", [])
    fields = ("goal", "effective_goal", "stop_reason", "findings")
    if (summary.get("outcome") not in OUTCOMES
            or not all(isinstance(summary.get(k), (str, type(None))) for k in fields)
            or not isinstance(tasks, list) or not all(isinstance(t, dict)
                and t.keys() <= {"content", "status"} and isinstance(t.get("status"), str)
                and isinstance(t.get("content"), (str, type(None))) for t in tasks)
            or not isinstance(omissions, list) or not all(isinstance(o, str) for o in omissions)
            or not isinstance(limitations, list) or not all(isinstance(item, (str, type(None))) for item in limitations)):
        raise DisplayableError("Invalid archive summary.")
    return {k: summary[k] for k in (*fields, "goal_revision", "outcome", "tasks", "limitations", "omissions")
            if k in summary}


def goal(summary: Record, events: list[Record], gaps: list[str]) -> Record:
    changes = [e for e in events if e["kind"] in ("goal_applied", "goal_queued", "goal_rejected")]
    applied = [e["goal_revision"] for e in changes if e["kind"] == "goal_applied"]
    revision = applied[-1] if applied else None
    original, revised = summary.get("goal"), summary.get("effective_goal")
    active = original if revision == 0 else revised
    omissions = summary.get("omissions", [])
    omitted = isinstance(omissions, list) and ("goal" if revision == 0 else "effective_goal") in omissions
    if (not applied or applied != list(range(len(applied))) or type(summary.get("goal_revision")) is not int
            or summary.get("goal_revision") != revision or not isinstance(active, str) or not active.strip()
            or omitted or "goal_revision_mismatch" in gaps or revision == 0 and revised not in (None, original)):
        gaps.append("goal_revision")
        active = None
    return {"goal_revision": revision, "effective_goal": active, "goal_events": changes[-10:]}


def usage(response: Record) -> Record:
    result = {k: response.get(k) for k in ("input_tokens", "cached_input_tokens", "output_tokens", "total_tokens")}
    total, cached = result["input_tokens"], result["cached_input_tokens"]
    result["uncached_input_tokens"] = None
    if type(total) is int and type(cached) is int and total >= cached:
        result["uncached_input_tokens"] = total - cached
    return result


def linked_review(events: list[Record], request: object, following: Record | None) -> Record | None:
    if request is None or following and request == following.get("request_id"):
        return None
    reviews = [e for e in events if e["kind"] == "review" and e.get("request_id") == request]
    return reviews[0] if len(reviews) == 1 else None


def step(events: list[Record], dispatches: list[Record], index: int) -> Record:
    sent = dispatches[index]
    following = dispatches[index + 1] if index + 1 < len(dispatches) else None
    request = sent["request_id"]
    linked = [e for e in events if e.get("request_id") == request and e.get("attempt") == sent["attempt"]]
    responses = [e for e in linked if e["kind"] == "response"]
    response = responses[0] if len(responses) == 1 else None
    calls = {e["call_id"] for e in linked if "call_id" in e}
    tools = [e for e in events if e.get("call_id") in calls]
    ids = sent.get("observation_ids", [])
    preceding = events[:events.index(sent)]
    observations = [e for e in preceding if isinstance(ids, list) and e.get("observation_id") in ids]
    return {
        "step": index + 1, "dispatch": sent, "observations": observations[-12:],
        "tools": tools[:24], "omitted": max(0, len(tools) - 24) + max(0, len(observations) - 12),
        "response": response, "usage": usage(response or {}), "next_dispatch": following,
        "review": linked_review(events, request, following),
    }


def evidence(mission: Mission, files: dict[str, bytes]) -> tuple[Record, list[Record], list[str]]:
    receipt = mission.receipt
    gaps = [name for name in LIMITS if name not in files]
    summary = read_summary(files["summary.json"], mission.folder.name) if "summary.json" in files else {}
    events = timeline(files["events.jsonl"], mission.folder.name, gaps) if "events.jsonl" in files else []
    reported = receipt.get("gaps", [])
    if isinstance(reported, list):
        gaps.extend(reported)
    if ((summary and summary["outcome"] != receipt["outcome"])
            or (events and events[-1]["kind"] == "end" and events[-1].get("outcome") != receipt["outcome"])):
        gaps.append("outcome_mismatch")
    return summary, events, gaps


def preview(mission: Mission, files: dict[str, bytes], span: list[int] | None) -> Record:
    receipt = mission.receipt
    result = {key: receipt.get(key) for key in (
        "project", "mission_id", "state", "started_at", "finished_at", "outcome", "cleanup", "cancellation",
        "delivery", "settings", "host_revision", "host_dirty", "images",
    )}
    result.update(evidence_sha256=mission.digest, step_count=0, review=None)
    if receipt["state"] == "starting":
        result.update(gaps=["unfinished"], goal_revision=None, effective_goal=None)
        return result
    summary, events, gaps = evidence(mission, files)
    result.update(goal(summary, events, gaps))
    if gaps:
        result["state"] = "partial"
    dispatches = [e for e in events if e["kind"] == "dispatch"]
    reviews = [e for e in events if e["kind"] == "review"]
    result.update(untrusted_summary=summary, gaps=gaps, step_count=len(dispatches),
                  event_file="events.jsonl", reviews=reviews[-10:], review_count=len(reviews),
                  idle_crashes=[e for e in events if e["kind"] == "idle_crash"][-10:],
                  event_counts=Counter(e["kind"] for e in events))
    if span:
        start, end = span
        result["steps"] = [step(events, dispatches, i) for i in range(start - 1, min(end, len(dispatches)))]
    return result


def worker_notes(project: Path) -> Path | None:
    name = os.environ.get("PSTACK_WORKER_DESCRIPTOR")
    if not name:
        return None
    descriptor = document(read(Path(name), NOTE_LIMIT))
    source = Path(__file__).resolve().parents[4]
    if descriptor.get("schema_version") != 1 or descriptor.get("worktree") != str(source):
        raise DisplayableError("Worker descriptor does not match this checkout.")
    worker = uuid.UUID(text(descriptor.get("worker_id"))).hex
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    notes = data / "pstack/runs/signal-scout/mission-reviews" / worker / project.name
    if (not data.is_absolute() or notes.resolve() != notes or notes.is_relative_to(source)
            or notes.is_relative_to(project.parent)):
        raise DisplayableError("Unsafe worker notes path.")
    return notes


def publish(path: Path, data: Record) -> None:
    if path.parent.resolve() != path.parent:
        raise DisplayableError("Unsafe review directory.")
    raw = json.dumps(data, sort_keys=True, allow_nan=False).encode()
    if len(raw) > NOTE_LIMIT:
        raise DisplayableError("Review is too large.")
    path.parent.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def cause(item: Record) -> tuple[str, ...]:
    return tuple(text(item.get(field)).strip() for field in CAUSE)


def verdict(item: object) -> str:
    if not isinstance(item, dict) or item.get("verdict") not in ("pass", "fail", "unverified"):
        raise DisplayableError("Each review grade and opportunity needs a verdict and evidence.")
    text(item.get("evidence"))
    return item["verdict"]


def assessment(path: Path, digest: str) -> Record:
    note = document(read(path, NOTE_LIMIT))
    if note.get("evidence_sha256") != digest:
        raise DisplayableError("Review digest does not match the current archive.")
    grades = note.get("grades")
    opportunities = note.get("opportunities")
    if not isinstance(grades, dict) or grades.keys() != set(GRADES) or not isinstance(opportunities, list):
        raise DisplayableError("Supply all seven review grades and an opportunities list.")
    for field in ("tactic", "divergence"):
        text(note.get(field))
    for grade in grades.values():
        verdict(grade)
    seen = set()
    for item in opportunities:
        if verdict(item) == "fail":
            for field in ("alternative", "reproduction", "disproof"):
                text(item.get(field))
        key = cause(item)
        if key in seen:
            raise DisplayableError("Combine repeated evidence for one cause in a single opportunity.")
        seen.add(key)
    return note


def saved_note(notes: Path | None, mission: Mission) -> Record | None:
    if not notes:
        return None
    folder = notes / mission.folder.name
    if folder.is_symlink():
        raise DisplayableError("Unsafe review directory.")
    path = folder / f"{mission.digest}.json"
    return assessment(path, mission.digest) if path.exists() else None


def deployed(check: Record, receipt: Record) -> bool:
    scope = check["scope"]
    if receipt.get("state") != "complete":
        return False
    if scope in ("host", "both") and (
        receipt.get("host_revision") != check["revision"] or receipt.get("host_dirty") is not False
    ):
        return False
    if scope == "host":
        return True
    build = check.get("build")
    images = receipt.get("images")
    return (isinstance(build, dict) and build.get("revision") == check["revision"] and build.get("dirty") is False
            and isinstance(images, dict) and images.keys() == {"scout", "browser"} and build.get("images") == images
            and all(isinstance(v, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", v) for v in images.values()))


def checks(notes: Path, save: Path | None) -> list[Record]:
    directory = notes / "checks"
    if directory.is_symlink():
        raise DisplayableError("Unsafe check directory.")
    def load_check(path: Path) -> Record:
        check = document(read(path, NOTE_LIMIT))
        cause(check)
        timestamp(check.get("verified_at"))
        text(check.get("change"))
        text(check.get("check"))
        if (check.get("scope") not in ("host", "images", "both")
                or not REVISION.fullmatch(text(check.get("revision")))):
            raise DisplayableError("Specify the scope and verified revision of the regression check.")
        return check

    if save:
        check = load_check(save)
        key = hashlib.sha256(json.dumps(check, sort_keys=True).encode()).hexdigest()
        if not (directory / f"{key}.json").exists():
            publish(directory / f"{key}.json", check)
    return sorted((load_check(p) for p in directory.glob("*.json")),
                  key=lambda item: timestamp(item.get("verified_at")))


def compare(candidates: list[Mission], notes: Path | None, save: Path | None, rejected: list[str]) -> Record:
    if not notes:
        raise DisplayableError("Select the worker whose private reviews you want to compare.")
    groups: dict[tuple[str, ...], list[tuple[Record, Record]]] = {}
    for mission in candidates:
        try:
            note = saved_note(notes, mission)
            if not note:
                continue
            evidence = preview(mission, mission.files(), None)
        except (ValueError, OSError, RecursionError):
            rejected.append(mission.folder.name)
            continue
        opportunities = note["opportunities"]
        if isinstance(opportunities, list):
            for item in opportunities:
                groups.setdefault(cause(item), []).append((evidence, item))

    issues = []
    for key, samples in groups.items():
        history = [{"mission_id": m["mission_id"], "outcome": m["outcome"],
                    "verdict": item["verdict"], "evidence": item["evidence"]} for m, item in samples]
        counts = Counter(item["verdict"] for _, item in samples)
        issues.append({**dict(zip(CAUSE, key)), "affected": counts["fail"],
                       "comparable": counts["pass"] + counts["fail"], "history": history})

    results = []
    for check in checks(notes, save):
        status = "pending"
        matched = None
        for evidence, item in groups.get(cause(check), []):
            if (timestamp(evidence["started_at"]) <= timestamp(check["verified_at"]) or not deployed(check, evidence)
                    or item["verdict"] == "unverified"):
                continue
            matched = evidence["mission_id"]
            status = "confirmed" if item["verdict"] == "pass" else "reopened"
            if status == "reopened":
                break
        results.append({**check, "field": status, "mission_id": matched})
    return {"project": notes.name, "issues": issues, "checks": results, "invalid_archives": rejected}


def select(args: argparse.Namespace) -> Record:
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "signal-scout/mission-reviews"
    if not root.is_absolute() or root.parent.is_symlink():
        raise DisplayableError("Unsafe archive path.")
    directory = projects(root, args.selector, args.project)
    notes = worker_notes(directory)
    rejected: list[str] = []
    candidates = missions(directory, args.selector, rejected)
    if args.selector == "compare":
        return compare(candidates, notes, args.save_check, rejected)
    for mission in candidates:
        try:
            files = mission.files()
            saved = saved_note(notes, mission)
            if args.selector == "new" and saved:
                continue
            result = preview(mission, files, args.steps)
        except (ValueError, OSError, RecursionError):
            if args.selector != "new":
                raise
            rejected.append(mission.folder.name)
            continue
        if args.save:
            if not notes or result["state"] == "starting":
                raise DisplayableError("Saving a review requires a terminal receipt and a worker descriptor.")
            proposal = assessment(args.save, mission.digest)
            grades = proposal["grades"]
            if isinstance(grades, dict) and (
                result["effective_goal"] is None and grades["goal"]["verdict"] != "unverified"
                or result["cleanup"] == "unknown" and grades["cleanup"]["verdict"] != "unverified"
            ):
                raise DisplayableError("Grade the unknown goal or cleanup as unverified.")
            if saved is None:
                publish(notes / mission.folder.name / f"{mission.digest}.json", proposal)
                saved = proposal
        result.update(review=saved, invalid_archives=rejected)
        return result
    return {"project": directory.name, "mission_id": None, "invalid_archives": rejected}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selector", help="new (oldest unreviewed), latest, a 32-character hex ID, or compare")
    parser.add_argument("--project", help="Exact source project. Defaults to the main laptop project.")
    parser.add_argument("--steps", type=int, nargs=2, metavar=("FIRST", "LAST"), help="One to ten dispatch attempts.")
    parser.add_argument("--save", type=Path, help="Save one completed review for the specified mission ID.")
    parser.add_argument("--save-check", type=Path, help="Record a verified local check with compare.")
    args = parser.parse_args(argv)
    if not MISSION.fullmatch(args.selector) and (args.save or args.selector not in ("latest", "new", "compare")):
        parser.error("Use a full mission ID to select or save a review.")
    if args.save_check and args.selector != "compare":
        parser.error("Use --save-check with compare.")
    if args.steps and (args.selector == "compare" or not 1 <= args.steps[0] <= args.steps[1] < args.steps[0] + 10):
        parser.error("Select a mission and an inclusive range of one to ten steps.")
    try:
        print(json.dumps(select(args), allow_nan=False))
        return 0
    except DisplayableError as exc:
        print(exc, file=sys.stderr)
    except (OSError, ValueError, RecursionError):
        print("Invalid or unreadable archive, worker descriptor or review.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
