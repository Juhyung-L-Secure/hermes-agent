from __future__ import annotations

from dataclasses import replace
import hashlib
import importlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from types import ModuleType
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from discord_session import View
from environment import ScoutEnvironment
import mission_archive
from mission_archive import Checkout, LauncherResult, MissionArchive, collect_files
from tests.signal_scout.reporting.test_reports import Console, settings
from tests.signal_scout.support.unit_browser import session_module
from tools.calls import handle_function_call

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.signal_scout.support.model import JsonObject
    from tests.signal_scout.support.unit_browser import BrowserBoundary

pytestmark = pytest.mark.platforms("posix")

RUN = "b" * 32
IMAGE = "sha256:" + "d" * 64
TOKEN = "offline-fixture"
INITIAL = View("starting", "Explore https://name:do-not-save@example.invalid/studio?key=private for the author.", run=RUN)
FINAL = View("completed", "Check the schedule.", run=RUN, revision=1)
RESULT = LauncherResult("succeeded", "signal-scout-bootstrap_temporary-auth", {"scout": IMAGE})


def _event(seq: int, kind: str, revision: int, **fields: object) -> bytes:
    row = dict(schema_version=1, mission_id=RUN, seq=seq, elapsed_ms=seq * 10, kind=kind, goal_revision=revision, **fields)
    return (json.dumps(row) + "\n").encode()


def _files() -> dict[str, bytes]:
    report = {
        "mission_id": RUN, "goal": INITIAL.goal, "effective_goal": FINAL.goal,
        "outcome": "completed", "stop_reason": "Research completed.",
        "findings": "Author: Tim\nVisit https://example.invalid/private?id=do-not-save in May.\n" + TOKEN,
        "limitations": ["Token totals exclude quota.", "api key: do-not-save", "PIN: 1234",
                        "Password: fig", "Passphrase:\nred fox", "Your PIN is\n4321",
                        "Pin a location.", "Pinned on May 1."],
        "dashboard": {"tasks": [{"content": "Read timetable.", "status": "completed", "id": "do-not-save"},
                                {"content": "user@example.invalid", "status": "cancelled"}]},
    }
    events = [_event(1, "goal_applied", 0), _event(2, "goal_queued", 1), _event(3, "goal_applied", 1),
              _event(4, "dispatch", 1, request_id=1, attempt=1, phase="research"),
              _event(5, "end", 1, dropped=0, outcome="completed")]
    return {"events.jsonl": b"".join(events), "report.json": json.dumps(report).encode()}


@pytest.fixture
def archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MissionArchive:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    launch = MissionArchive.begin(ScoutEnvironment.default(), INITIAL, Checkout.read())
    assert launch is not None
    return launch


def test_RP_043_IM_005_direct_navigation_matches_survive_private_export(
    tmp_path: Path, boundary: BrowserBoundary, native_plugin: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    initial = View("starting", "Check fees.", run=RUN)
    archive = MissionArchive.begin(ScoutEnvironment.default(), initial, Checkout.read())
    assert archive is not None
    reporting = importlib.import_module("plugins.signal-scout.reporting")
    evidence = importlib.import_module("plugins.signal-scout.scout_runtime.review_evidence")
    linked = "https://source.test/fees?secret=monthly"
    unlinked = "https://source.test/fees?secret=annual"
    frame = session_module._Frame("owned-page", "session", 1, 2, "loader", None)
    monkeypatch.delattr(boundary.session, "_execute")
    monkeypatch.delattr(boundary.session, "_snapshot")
    monkeypatch.setattr(boundary.session, "_frames", lambda _: session_module._FrameScan({"root": frame}))
    nodes = [{"nodeId": url, "frameId": "root", "role": {"value": "link"}, "name": {"value": "Fees"},
              "ignored": url == unlinked, "properties": [{"name": "label", "value": {"value": unlinked}},
                                                        {"name": "url", "value": {"value": url}}]}
             for url in (linked, unlinked)]
    nodes.append({"nodeId": "bad", "frameId": "root", "role": {"value": "link"}, "name": {"value": "Broken"},
                  "properties": [{"name": "url", "value": {"value": "https://source.test/\ud800"}}]})
    read = Mock(return_value={"root": nodes})
    monkeypatch.setattr(boundary.session, "_accessibility", read)

    snapshot = {"action": "snapshot", "args": {}}
    captured = boundary.session.dispatch(snapshot)

    def execute(request: JsonObject) -> JsonObject:
        if request["action"] == "snapshot":
            return dict(captured)
        url = request["args"]["url"]
        return {"status": "success", "execution_started": True, "reason": None, "data": {
            "requested_url": url, "observation": {"state": "ready", "url": url, "action_completed": True}}}

    monkeypatch.setattr(boundary.session, "_dispatch", execute)
    with reporting.MissionReports(initial.goal, settings(interval_seconds=60), Console(), mission_id=RUN) as reports:
        records = evidence.Evidence(reports=reports)
        with native_plugin.bind_browser(boundary.session, on_fatal=pytest.fail, action_reference="rules", evidence=records):
            reports.model(("mission", "research", 1), "started")
            requests = [snapshot, *({"action": "navigate", "args": {"url": url}} for url in (linked, unlinked))]
            for index, request in enumerate(requests):
                identifier = f"call-{index}"
                reports.callback("tool_start")(identifier, "browser_scout", request)
                reply = handle_function_call("browser_scout", request, tool_call_id=identifier,
                                             enabled_tools=["browser_scout"], enabled_toolsets=["signal_scout_browser"])
                assert json.loads(reply)["status"] == "success"
                reports.callback("tool_complete")(identifier, "browser_scout", request, reply)
                if index == 0:
                    assert json.loads(reply)["data"]["snapshot"] == '- link "Fees"\n- link "Broken"'
                    assert "secret" not in reply and "fingerprint" not in reply and "navigation_match" not in reply
        assert read.call_count == 1
        review = json.dumps(records.snapshot("Check fees", ""))
        assert "secret" not in review and "navigation_match" not in review
        assert reports.finish("completed", answer="Checked fees.")
    files = {name: (reports.directory / name).read_bytes() for name in ("events.jsonl", "report.json")}
    monkeypatch.setattr(mission_archive, "collect_files", Mock(return_value=files))
    archive.finish(RESULT, replace(initial, phase="completed"), True, False, TOKEN)
    reader = Path(__file__).resolve().parents[3] / ".agents/skills/improve-scout/scripts/archive.py"
    step = json.loads(subprocess.check_output([sys.executable, "-I", reader, RUN, "--steps", "1", "1"]))
    assert step["state"] == "complete", step["gaps"]
    actions = [event for event in step["steps"][0]["tools"] if event["kind"] == "action"]
    assert [event.get("navigation_match") for event in actions] == [None, "observed_link", "unknown"]
    for path in archive.directory.iterdir():
        assert "source.test" not in path.read_text() and hashlib.sha256(linked.encode()).hexdigest() not in path.read_text()


def test_RP_044_private_receipt_binds_redacted_evidence_to_one_launch(
    archive: MissionArchive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "signal-scout/mission-reviews/signal-scout-bootstrap" / RUN
    initial = json.loads((folder / "receipt.json").read_bytes())
    assert initial["state"] == "starting" and initial["hashes"] == {}
    assert MissionArchive.begin(archive.environment, INITIAL, Checkout.read()) is None
    assert json.loads((folder / "receipt.json").read_bytes()) == initial
    collect = Mock(return_value=_files())
    monkeypatch.setattr(mission_archive, "collect_files", collect)
    archive.finish(RESULT, FINAL, True, False, TOKEN)
    assert collect.call_args.args == (archive.environment, IMAGE, RUN)
    assert collect.call_args.kwargs == {"volume": "signal-scout-bootstrap_temporary-auth"}
    receipt = json.loads((folder / "receipt.json").read_bytes())
    assert receipt["state"] == "complete" and receipt["outcome"] == "completed"
    assert receipt["delivery"] == "unknown" and receipt["cleanup"] == "succeeded"
    assert receipt["hashes"] == {name: hashlib.sha256((folder / name).read_bytes()).hexdigest()
                                 for name in ("events.jsonl", "summary.json")}
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o700 for p in [folder, folder.parent, folder.parent.parent])
    for path in folder.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert not any(secret in path.read_text() for secret in ("do-not-save", TOKEN, "example.invalid", "private"))
    summary = json.loads((folder / "summary.json").read_bytes())
    assert summary["goal"] == "Explore [link] for the author."
    assert (summary["goal_revision"], summary["effective_goal"]) == (1, "Check the schedule.")
    assert summary["findings"] == "Author: Tim\nVisit [link] in May.\n[redacted]"
    assert summary["limitations"] == [
        "Token totals exclude quota.", "[redacted]", "[redacted]", "[redacted]",
        "[redacted]", "[redacted]", "Pin a location.", "Pinned on May 1.",
    ]
    assert summary["tasks"] == [{"content": "Read timetable.", "status": "completed"},
                                {"content": "[redacted]", "status": "cancelled"}]
    assert {"goal", "findings", "limitations", "tasks"} <= set(summary["omissions"])


@pytest.mark.parametrize("fields", [
    {"attempt": 1, "phase": "research"}, {"request_id": 1, "phase": "research"},
    {"request_id": 1, "attempt": 1}, {"request_id": 1, "attempt": 1, "phase": "unknown"},
])
def test_RP_044_incomplete_dispatch_keeps_prior_events(
    archive: MissionArchive, monkeypatch: pytest.MonkeyPatch, fields: dict[str, object],
) -> None:
    files = _files()
    prefix = _event(1, "goal_applied", 0) + _event(2, "goal_applied", 1)
    files["events.jsonl"] = prefix + _event(3, "dispatch", 1, **fields) + _event(
        4, "end", 1, dropped=0, outcome="completed",
    )
    monkeypatch.setattr(mission_archive, "collect_files", Mock(return_value=files))
    archive.finish(RESULT, FINAL, True, False, TOKEN)
    receipt = json.loads((archive.directory / "receipt.json").read_bytes())
    assert receipt["state"] == "partial" and receipt["gaps"] == ["incomplete_timeline"]
    assert (archive.directory / "events.jsonl").read_bytes() == prefix


@pytest.mark.parametrize("filename, damage, retained", [
    pytest.param("report.json", lambda _: None, 5, id="missing"),
    pytest.param("report.json", lambda raw: raw.replace(b"Explore", b"do-not-save"), 5, id="foreign"),
    pytest.param("report.json", lambda raw: b'{"goal":"foreign",' + raw[1:], 5, id="duplicate"),
    pytest.param("events.jsonl", lambda _: _event(1, "goal_applied", 0) + _event(2, "action", 0, text="do-not-save"),
                 1, id="injected"),
    pytest.param("events.jsonl", lambda raw: raw[:-1], 4, id="truncated"),
    pytest.param("events.jsonl", lambda raw: raw.replace(b'"goal_revision": 1', b'"goal_revision": 2'), 5, id="revision"),
    pytest.param("events.jsonl", lambda raw: raw.replace(b'"seq": 5', b'"seq": 8'), 5, id="gap"),
])
def test_RP_044_partial_archive_keeps_only_matched_evidence(
    archive: MissionArchive, monkeypatch: pytest.MonkeyPatch, filename: str,
    damage: Callable[[bytes], bytes | None], retained: int,
) -> None:
    files = _files()
    damaged = damage(files.pop(filename))
    if damaged is not None:
        files[filename] = damaged
    monkeypatch.setattr(mission_archive, "collect_files", Mock(return_value=files))
    archive.finish(replace(RESULT, cleanup="failed"), FINAL, True, False, TOKEN)
    receipt = json.loads((archive.directory / "receipt.json").read_bytes())
    assert (receipt["state"], receipt["cleanup"], receipt["outcome"]) == ("partial", "failed", "completed")
    assert receipt["gaps"] and "events.jsonl" in receipt["hashes"]
    assert all("do-not-save" not in f.read_text() for f in archive.directory.iterdir())
    if filename == "report.json":
        assert "summary.json" not in receipt["hashes"]
        assert not (archive.directory / "summary.json").exists()
    events = (archive.directory / "events.jsonl").read_bytes()
    assert len(events.splitlines()) == retained
    if retained == 1:
        assert events == _event(1, "goal_applied", 0)


def test_RP_044_unconfirmed_directory_never_reads_an_older_mission(
    archive: MissionArchive, monkeypatch: pytest.MonkeyPatch,
) -> None:
    collect = Mock(side_effect=AssertionError("Unowned directory"))
    monkeypatch.setattr(mission_archive, "collect_files", collect)
    archive.finish(RESULT, FINAL, False, False, TOKEN)
    receipt = json.loads((archive.directory / "receipt.json").read_bytes())
    assert receipt["state"] == "partial" and receipt["gaps"] == ["report_directory_unconfirmed"]
    assert receipt["hashes"] == {} and not collect.called


def test_RP_044_queued_change_never_replaces_the_applied_request(
    archive: MissionArchive, monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = json.loads(_files()["report.json"])
    del report["effective_goal"]
    report.update(outcome="cancelled", stop_reason="Operator cancellation.")
    files = {
        "report.json": json.dumps(report).encode(),
        "events.jsonl": _event(1, "goal_applied", 0) + _event(2, "goal_queued", 1)
                        + _event(3, "end", 0, outcome="cancelled", dropped=0),
    }
    monkeypatch.setattr(mission_archive, "collect_files", Mock(return_value=files))
    archive.finish(RESULT, replace(INITIAL, phase="cancelled", pending=True), True, True, TOKEN)
    receipt = json.loads((archive.directory / "receipt.json").read_bytes())
    assert (receipt["state"], receipt["cancellation"], receipt["outcome"]) == ("complete", "requested", "cancelled")
    summary = json.loads((archive.directory / "summary.json").read_bytes())
    assert summary["goal_revision"] == 0 and "effective_goal" not in summary
    assert summary["goal"] == "Explore [link] for the author."


@pytest.mark.parametrize("moved", [False, True])
def test_RP_044_interrupted_export_leaves_starting_receipt(
    archive: MissionArchive, monkeypatch: pytest.MonkeyPatch, moved: bool, tmp_path: Path,
) -> None:
    monkeypatch.setattr(mission_archive, "collect_files", Mock(return_value=_files()))
    original = archive.directory
    if moved:
        original = original.rename(tmp_path / "old")
        archive.directory.mkdir(mode=0o700)
        (archive.directory / "receipt.json").write_bytes(b"someone else")
    else:
        monkeypatch.setattr(mission_archive, "publish", Mock(side_effect=OSError("disk full")))
    archive.finish(RESULT, FINAL, True, False, TOKEN)
    receipt = json.loads((original / "receipt.json").read_bytes())
    assert receipt["state"] == "starting" and receipt["hashes"] == {} and "finished_at" not in receipt
    if moved:
        assert (archive.directory / "receipt.json").read_bytes() == b"someone else"
        assert not (archive.directory / "events.jsonl").exists()
    else:
        assert (archive.directory / "events.jsonl").read_bytes() == _files()["events.jsonl"]


def test_RP_044_read_only_collector_rejects_links_devices_and_oversize_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = subprocess.run

    def offline(argv: list[str], *, capture_output: bool, check: bool, timeout: int) -> subprocess.CompletedProcess[bytes]:
        assert argv[:2] == ["docker", "run"]
        assert "--read-only" in argv and argv[argv.index("--network") + 1] == "none"
        assert argv[argv.index("--mount") + 1] == (
            "type=volume,source=signal-scout-bootstrap_scout-auth,target=/mission,"
            f"volume-subpath=signal-scout/missions/{RUN},readonly,volume-nocopy")
        assert argv[argv.index("--workdir") + 1] == "/mission"
        return run([sys.executable, *argv[argv.index(IMAGE) + 1:]], check=check, cwd=tmp_path,
                   capture_output=capture_output, timeout=timeout)

    environment = ScoutEnvironment.default()
    monkeypatch.setattr(subprocess, "run", offline)
    report, events = tmp_path / "report.json", tmp_path / "events.jsonl"
    report.write_bytes(b"original report")
    events.write_bytes(b"timeline")
    assert collect_files(environment, IMAGE, RUN) == {"report.json": b"original report", "events.jsonl": b"timeline"}
    other = tmp_path / "other"
    report.rename(other)
    report.symlink_to(other)
    assert collect_files(environment, IMAGE, RUN) == {"events.jsonl": b"timeline"}
    report.unlink()
    os.link(other, report)
    events.unlink()
    os.mkfifo(events)
    assert collect_files(environment, IMAGE, RUN) == {}
    report.unlink()
    with report.open("wb") as stream:
        stream.truncate(8 * 1024 * 1024 + 1)
    assert collect_files(environment, IMAGE, RUN) == {}
    with pytest.raises(ValueError):
        collect_files(environment, IMAGE, "../../other")
    with pytest.raises(ValueError):
        collect_files(environment, IMAGE, RUN, volume="different_auth")
