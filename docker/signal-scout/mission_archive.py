from __future__ import annotations

import base64
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import TYPE_CHECKING, Self

from environment import ROOT, publish, publish_bytes
from reporting.events import MAX_BYTES, valid_event

if TYPE_CHECKING:
    from browser_run import BrowserRun, ContainerInfo
    from discord_session import View
    from environment import ScoutEnvironment


_READ_FILES = """
import base64, json, os, stat, sys

files = {}
limit = int(sys.argv[1])
for name in ("report.json", "events.jsonl"):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= limit:
                data = stream.read(limit + 1)
                if len(data) == info.st_size:
                    files[name] = base64.b64encode(data).decode()
    except OSError:
        continue
print(json.dumps(files))
"""
_IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
_OUTCOMES = ("completed", "cancelled", "incomplete", "failed")
_LINK = re.compile(r"(?:[a-z][a-z0-9+.-]{0,15}://|//|www\.)\S+", re.IGNORECASE)
_CREDENTIAL = r"pass[ _-]?(?:word|code|phrase)|\bpin\b(?=\s*(?:[:=]|\d|is\b|$))"
_SPLIT_CREDENTIAL = re.compile(rf"(?:{_CREDENTIAL})(?:\s+is)?\s*$", re.IGNORECASE)
_PRIVATE = re.compile(
    r"[@=\\/%#&\x00-\x1f]|[.][a-z]{2}|\w{24}|\d{6}|(?:\d[- .()]*){9}|"
    rf"(?:auth(?:orization)?\b|bearer|cookies?|credentials?|{_CREDENTIAL}|secret|session|"
    r"token(?! (?:totals|usage|counts?))|api[ _-]?key|private[ _-]?key)|sk-|gh[pousr]_|xox[baprs]-",
    re.IGNORECASE,
)


def collect_files(
    environment: ScoutEnvironment, image: str, identifier: str, *, volume: str | None = None,
) -> dict[str, bytes]:
    source = volume if volume is not None else environment.volume("scout-auth")
    if (not re.fullmatch("[a-z0-9][a-z0-9_-]*", environment.project)
            or not re.fullmatch("[0-9a-f]{32}", identifier) or not _IMAGE.fullmatch(image)
            or not re.fullmatch(re.escape(environment.project) + r"_[a-zA-Z0-9._-]+", source)):
        raise ValueError("Invalid Scout collection identity.")
    mount = (f"type=volume,source={source},target=/mission,"
             f"volume-subpath=signal-scout/missions/{identifier},readonly,volume-nocopy")
    result = subprocess.run(
        ["docker", "run", "--network", "none", "--read-only", "--rm", "--pull", "never",
         "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--log-driver", "none",
         "--mount", mount, "--workdir", "/mission", "--entrypoint", "python", image,
         "-IS", "-c", _READ_FILES, str(MAX_BYTES)],
        check=True, capture_output=True, timeout=15,
    )
    files = json.loads(result.stdout)
    return {name: base64.b64decode(files[name], validate=True)
            for name in ("report.json", "events.jsonl") if name in files}


def _setting(value: object) -> str | None:
    if (isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", value)
            and not _PRIVATE.search(value.replace(".", ""))):
        return value
    return None


@dataclass(frozen=True)
class LauncherResult:
    cleanup: str = "unknown"
    volume: str | None = None
    images: dict[str, str] = field(default_factory=dict)
    settings: dict[str, object] = field(default_factory=dict)

    @classmethod
    def read(cls, mount: Path) -> Self:
        try:
            return cls(**json.loads((mount.parent / "launcher.json").read_bytes()))
        except (OSError, ValueError, TypeError):
            return cls()

    @classmethod
    def save(cls, mount: Path, browser: BrowserRun, scout: ContainerInfo | None, cleanup: str) -> None:
        try:
            volume = None
            images: dict[str, str] = {}
            if scout:
                volume = next((item.get("Name") for item in scout["Mounts"]
                               if item["Type"] == "volume" and item["Destination"] == "/var/lib/scout"), None)
                images["scout"] = scout["Image"]
            if browser.image_id:
                images["browser"] = browser.image_id
            settings: dict[str, object] = {}
            if config := getattr(browser, "config", None):
                settings = {
                    "model": _setting(config.get("model", {}).get("default")),
                    "reasoning_effort": _setting(config["agent"].get("reasoning_effort")),
                    "browser_mode": config["browser"]["mode"],
                    "limits": config["scout_mission"],
                }
            images = {name: value for name, value in images.items() if _IMAGE.fullmatch(value)}
            publish(mount.parent / "launcher.json", asdict(cls(cleanup, volume, images, settings)))
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            print("Scout launcher evidence unavailable.", file=sys.stderr)


def _now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True)
class Checkout:
    revision: str | None = None
    dirty: bool | None = None

    @classmethod
    def read(cls) -> Self:
        try:
            git = subprocess.run(
                ["git", "--no-optional-locks", "status", "--porcelain=v2", "--branch", "--no-ahead-behind",
                 "--", "docker/signal-scout/*.py", "plugins/signal-scout/*.py"],
                cwd=ROOT, capture_output=True, check=True, timeout=2,
            )
        except (OSError, subprocess.SubprocessError):
            return cls()
        lines = git.stdout.splitlines()
        if lines and (match := re.fullmatch(rb"# branch\.oid ([0-9a-f]{40}|[0-9a-f]{64})", lines[0])):
            return cls(match[1].decode(), any(not line.startswith(b"# ") for line in lines))
        return cls()


def _directory(project: str, identifier: str) -> Path:
    if not re.fullmatch("[a-z0-9][a-z0-9_-]*", project) or not re.fullmatch("[0-9a-f]{32}", identifier):
        raise ValueError("Unsafe Scout archive identity.")
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not root.is_absolute():
        raise ValueError("Scout state directory must be absolute.")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("signal-scout", "mission-reviews", project):
        root /= name
        root.mkdir(mode=0o700, exist_ok=True)
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Unsafe Scout review directory.")
    directory = root / identifier
    directory.mkdir(mode=0o700)
    return directory


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate Scout field.")
    return value


@dataclass(frozen=True)
class _Timeline:
    data: bytes
    revision: int | None
    outcome: str | None
    complete: bool


def _timeline(contents: bytes, identifier: str) -> _Timeline:
    revision = outcome = None
    length = previous = 0
    intact = True
    for line in io.BytesIO(contents):
        if not line.endswith(b"\n") or outcome is not None:
            intact = False
            break
        try:
            event = json.loads(line.decode(), object_pairs_hook=unique_fields)
        except (ValueError, RecursionError):
            break
        if not valid_event(event, identifier) or event["seq"] <= previous:
            break
        kind = event["kind"]
        if kind == "dispatch" and not all(event.get(k) for k in ("request_id", "attempt", "phase")):
            break
        if event["seq"] != previous + 1:
            intact = False
        previous = event["seq"]
        if kind == "goal_applied":
            if event["goal_revision"] != (0 if revision is None else revision + 1):
                intact = False
            revision = event["goal_revision"]
        elif kind in ("goal_queued", "goal_rejected"):
            if revision is None or event["goal_revision"] != revision + 1:
                intact = False
        elif event["goal_revision"] != revision:
            intact = False
        if kind == "end":
            outcome = event["outcome"]
            intact &= event["dropped"] == 0
        length += len(line)
    return _Timeline(contents[:length], revision, outcome, intact and outcome is not None)


def _summary(contents: bytes, initial: View, current: View, token: str) -> dict[str, object]:
    report = json.loads(contents.decode(), object_pairs_hook=unique_fields)
    if (not isinstance(report, dict) or report.get("mission_id") != initial.run
            or report.get("goal") != initial.goal or report.get("outcome") not in _OUTCOMES
            or not isinstance(report.get("findings"), str) or not report["findings"].strip()
            or not isinstance(report.get("stop_reason"), str) or not report["stop_reason"].strip()):
        raise ValueError("Missing or unmatched Scout report.")
    effective = report.get("effective_goal", initial.goal)
    if not isinstance(effective, str) or not effective.strip() or effective != current.goal:
        raise ValueError("Unmatched Scout revision.")
    omissions = {"source_ids"}

    def excerpt(name: str, value: object, limit: int) -> str | None:
        if not isinstance(value, str) or len(value) > 16_384:
            omissions.add(name)
            return None
        lines = []
        for line in value.splitlines():
            text = _LINK.sub("[link]", line)
            if token in text or _PRIVATE.search(text):
                lines.append("[redacted]")
                if line.rstrip().endswith((":", "=")) or "PRIVATE KEY" in line or _SPLIT_CREDENTIAL.search(line):
                    break
            else:
                lines.append(text)
        plain = "\n".join(lines)
        if len(plain) > limit or plain != value:
            omissions.add(name)
        return plain[:limit]

    tasks = []
    dashboard = report.get("dashboard")
    items = dashboard.get("tasks") if isinstance(dashboard, dict) else None
    if not isinstance(items, list) or len(items) > 32:
        omissions.add("tasks")
    for task in items[:32] if isinstance(items, list) else []:
        if not isinstance(task, dict) or task.get("status") not in ("pending", "in_progress", "completed", "cancelled"):
            omissions.add("tasks")
            continue
        tasks.append({"content": excerpt("tasks", task.get("content"), 160), "status": task["status"]})
    limitations = report.get("limitations")
    if not isinstance(limitations, list) or len(limitations) > 8:
        omissions.add("limitations")
    summary: dict[str, object] = {
        "schema_version": 1, "mission_id": initial.run, "goal_revision": current.revision,
        "goal": excerpt("goal", initial.goal, 1024),
        "outcome": report["outcome"], "stop_reason": excerpt("stop_reason", report["stop_reason"], 256),
        "findings": excerpt("findings", report["findings"], 4096), "tasks": tasks,
        "limitations": [excerpt("limitations", item, 256) for item in limitations[:8]]
                       if isinstance(limitations, list) else [],
    }
    if effective != initial.goal or current.revision:
        summary["effective_goal"] = excerpt("effective_goal", effective, 1024)
    summary["omissions"] = sorted(omissions)
    return summary


@dataclass(frozen=True)
class MissionArchive:
    environment: ScoutEnvironment
    initial: View
    directory: Path
    owner: os.stat_result
    receipt: dict[str, object]

    @classmethod
    def begin(cls, environment: ScoutEnvironment, initial: View, startup: Checkout) -> Self | None:
        try:
            started = _now()
            directory = _directory(environment.project, initial.run)
            host = startup if startup == Checkout.read() else Checkout()
            receipt: dict[str, object] = {
                "schema_version": 1, "mission_id": initial.run, "project": environment.project,
                "started_at": started, "state": "starting", "outcome": "unknown", "cleanup": "unknown",
                "delivery": "unknown", "cancellation": "unknown", "hashes": {}, "gaps": [],
                "host_revision": host.revision, "host_dirty": host.dirty,
            }
            publish(directory / "receipt.json", receipt)
            return cls(environment, initial, directory, directory.lstat(), receipt)
        except (OSError, ValueError, TypeError, AttributeError):
            print("Scout review storage unavailable.", file=sys.stderr)
            return None

    def _evidence(
        self, result: LauncherResult, current: View, token: str, gaps: list[str],
    ) -> dict[str, bytes]:
        image = result.images.get("scout")
        if not image or not result.volume:
            gaps.append("launcher_unavailable")
            return {}
        try:
            files = collect_files(self.environment, image, self.initial.run, volume=result.volume)
        except (OSError, subprocess.SubprocessError, ValueError):
            gaps.append("collection_failed")
            return {}
        timeline = _timeline(files.get("events.jsonl", b""), self.initial.run)
        evidence: dict[str, bytes] = {}
        if timeline.data:
            evidence["events.jsonl"] = timeline.data
        if not timeline.complete:
            gaps.append("incomplete_timeline")
        if timeline.revision != current.revision:
            gaps.append("goal_revision_mismatch")
        try:
            summary = _summary(files.get("report.json", b""), self.initial, current, token)
            data = (json.dumps(summary, ensure_ascii=False, indent=2) + "\n").encode()
        except (ValueError, RecursionError):
            gaps.append("missing_or_unmatched_report")
        else:
            evidence["summary.json"] = data
            outcome = summary["outcome"]
            if outcome != current.phase or (timeline.outcome is not None and outcome != timeline.outcome):
                gaps.append("outcome_mismatch")
        return evidence

    def finish(self, result: LauncherResult, current: View, ready: bool, cancelled: bool, token: str) -> None:
        gaps = [] if ready else ["report_directory_unconfirmed"]
        hashes = {}
        try:
            evidence = self._evidence(result, current, token, gaps) if ready else {}
            folder = self.directory.lstat()
            if not os.path.samestat(self.owner, folder) or folder.st_mode & 0o077:
                raise ValueError("Scout review directory changed.")
            for name, data in evidence.items():
                publish_bytes(self.directory / name, data)
                hashes[name] = hashlib.sha256(data).hexdigest()
            publish(self.directory / "receipt.json", {
                **self.receipt, "state": "partial" if gaps else "complete", "finished_at": _now(),
                "outcome": current.phase, "cleanup": result.cleanup, "images": result.images,
                "cancellation": "requested" if cancelled else "none", "settings": result.settings,
                "hashes": hashes, "gaps": gaps,
            })
            if gaps:
                print("Scout review evidence incomplete.", file=sys.stderr)
        except (OSError, ValueError, TypeError):
            print("Scout review export failed.", file=sys.stderr)
