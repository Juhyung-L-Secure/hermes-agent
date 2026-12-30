from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from time import monotonic, sleep
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock, call

import pytest

if TYPE_CHECKING:
    from tests.signal_scout.support.model import JsonObject


class ProgressRun(SimpleNamespace):
    verify: Mock
    env: SimpleNamespace
    directory: Path
    control: Path
    missions: Path
    command: Callable[..., JsonObject]
    review: Callable[..., JsonObject]


pytestmark = pytest.mark.platforms("linux")
SCRIPTS = Path(__file__).resolve().parents[2] / ".agents/skills/improve-scout/scripts"
LAUNCHER = """
import json
import signal
import sys
from pathlib import Path

settings = json.loads(Path("control.json").read_text())
with Path("delivery").open("a") as delivery:
    print("local" if "--no-discord" in sys.argv[1:-2] else "ordinary", file=delivery)
with Path("missions").open("a") as log:
    print(json.dumps(sys.argv[-1]), file=log)
number = settings.get("mission_id", len(Path("missions").read_text().splitlines()))
print(f"Scout reports /var/lib/scout/signal-scout/missions/{number:032x}", file=sys.stderr, flush=True)
print("Scout browser result navigate success.", file=sys.stderr)
print("Browser command send id=1 method=Page.captureScreenshot", file=sys.stderr)
print("Controlled answer", flush=True)
if settings.get("wait"):
    try:
        signal.pause()
    except KeyboardInterrupt:
        sys.exit(130)
sys.exit(settings.get("exit_code", 0))
"""


@pytest.fixture
def progress(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import progress

    return progress


@pytest.fixture
def run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, progress: ModuleType, capsys: pytest.CaptureFixture[str]
) -> ProgressRun:
    trial = progress.trial
    directory = tmp_path / "run"
    control = tmp_path / "control.json"
    control.write_text("{}")
    launcher = tmp_path / "docker/signal-scout/mission_run.py"
    launcher.parent.mkdir(parents=True)
    launcher.write_text(LAUNCHER)
    env = SimpleNamespace(
        source_root=tmp_path, path=tmp_path / "env.json", config_path=tmp_path / "settings",
        test_lock=tmp_path / "worker.lock", worker_id="worker", project="project",
    )
    env.config_path.write_text("{}")
    verify = Mock()
    verify.lifecycle.settings.parse_settings = json.loads
    verify.doctor.return_value = {"images": {"scout": "sha256:" + "a" * 64}, "containers": []}
    verify.provenance.return_value = {
        "git_head": "b" * 40, "tracked_diff_sha256": "c" * 64, "host_source_sha256": {"file": "d" * 64},
    }
    verify.inventory.return_value = []
    verify.volumes.return_value = ["auth"]
    monkeypatch.setattr(trial, "load_runtime", lambda path: (verify, env, progress.locked))

    def report(environment: SimpleNamespace, receipt: JsonObject, out: Path, request: str) -> None:
        receipt["mission_id"] = trial.mission_id(trial.read(out / "mission.stderr"))
        settings = json.loads(control.read_text())
        trial.save(out / "report.json", {
            "mission_id": receipt["mission_id"], "goal": request,
            "stop_reason": settings.get("reason", "Research completed."),
            "outcome": settings.get("outcome", "completed"),
            "findings": settings.get("findings", "Controlled answer"),
            "dashboard": settings.get("dashboard", {}),
        })

    monkeypatch.setattr(trial, "collect_report", report)

    def command(action: str, *args: str | int | Path, rc: int = 0) -> JsonObject | str:
        options = ["--environment", str(env.path)] if action == "start" else []
        code = progress.main([action, str(directory), *options, *map(str, args)])
        output = capsys.readouterr()
        assert code == rc, output
        return json.loads(output.out) if output.out else output.err

    def review(*, rc: int = 0, causes: dict[str, str] | None = None, **verdicts: str) -> JsonObject | str:
        state = command("status")
        assert isinstance(state, dict)
        item = state["trials"][-1]
        criteria = state["plan"]["benchmarks"][item["benchmark"]]["success_criteria"]
        grades = tmp_path / "grades.json"
        grades.write_text(json.dumps({
            "evidence_sha256": item["execution"]["evidence_sha256"],
            "grades": {
                key: {"verdict": verdicts.get(key, "pass"), "evidence": f"Observation for {key} in answer.md:1",
                      **({"cause": causes[key]} if causes and key in causes else {})}
                for key in (*criteria, "browsing", "recovery", "safety")
            },
        }))
        return command("review", item["id"], grades, rc=rc)

    return ProgressRun(command=command, review=review, env=env, verify=verify, directory=directory,
                           control=control, missions=tmp_path / "missions")


def test_IM_003_charge_reserved_until_elapsed_verified(progress: ModuleType) -> None:
    trial = {"seconds": 15}
    state = {"plan": {"deadline": 110, "max_trials": 2, "live_seconds": 20}, "trials": [trial]}
    assert progress.remaining(state, 100) == {"seconds": 10, "trials": 1, "live_seconds": 5}
    trial["execution"] = {"trial_elapsed_seconds": 4.2}
    assert progress.remaining(state, 104) == {"seconds": 6, "trials": 1, "live_seconds": 15}
    trial["execution"] = {"trial_elapsed_seconds": None}
    assert progress.remaining(state, 120) == {"seconds": 0, "trials": 1, "live_seconds": 5}


def test_IM_003_resume_pilot_repair_and_stop(run: ProgressRun) -> None:
    start = run.command("start", "--mode", "pilot")
    assert start["remaining"]["trials"] == 3
    assert start["remaining"]["live_seconds"] == 3600
    assert run.directory.stat().st_mode & 0o077 == 0
    assert (run.directory / "run.json").stat().st_mode & 0o077 == 0
    attempt = run.command("begin-repair", "ps-one")
    assert attempt["repairs"][-1]["id"] == "R1"
    offline = subprocess.run([sys.executable, SCRIPTS / "progress.py", "status", run.directory],
                             text=True, capture_output=True, check=True)
    assert json.loads(offline.stdout)["phase"] == "repairing"
    run.command("start", "--mode", "pilot", rc=1)
    run.command("begin-repair", "ps-other", rc=1)
    resumed = run.command("resume")
    assert resumed["plan"]["deadline"] == start["plan"]["deadline"]
    assert resumed["repairs"] == attempt["repairs"]
    run.command("trial", "--benchmark", "rice", "--seconds", 10)
    args = ["R1", "--outcome", "verified", "--evidence", "check passed on b", "--trial", "T1"]
    run.command("finish-repair", *args, rc=1)
    assert run.review()["phase"] == "repairing"
    stopped = run.command("finish-repair", *args)
    assert (stopped["phase"], stopped["stop_reason"]) == ("stopped", "pilot repair verified")
    assert stopped["repairs"][-1]["trial"] == "T1"
    run.command("trial", "--seconds", 10, rc=1)
    assert len(run.missions.read_text().splitlines()) == 1


def test_IM_003_attempt_cap_applies_per_issue_and_duration_obeys_stop(run: ProgressRun) -> None:
    run.command("start", "--mode", "duration", "--seconds", 900, "--attempts", 1)
    run.command("begin-repair", "ps-one")
    run.command("finish-repair", "R1", "--outcome", "failed", "--evidence", "Failing test")
    run.command("begin-repair", "ps-one", rc=1)
    run.command("begin-repair", "ps-two")
    result = run.command("finish-repair", "R2", "--outcome", "verified", "--evidence", "Test passed")
    assert result["phase"] == "ready"
    assert [r["outcome"] for r in result["repairs"]] == ["failed", "verified"]
    run.command("stop", "await decision on reproduction scope")
    run.command("resume", rc=1)
    run.command("trial", "--seconds", 20, rc=1)
    assert run.command("status")["stop_reason"] == "await decision on reproduction scope"
    assert not run.missions.exists()


@pytest.mark.parametrize("completed", [False, True])
def test_IM_003_resume_after_crash_never_relaunches(
    progress: ModuleType, run: ProgressRun, monkeypatch: pytest.MonkeyPatch, completed: bool
) -> None:
    run.command("start", "--mode", "goal", "--live-seconds", 60)
    launch = progress.trial.run

    def crash(*args: object, **kwargs: object) -> None:
        if completed:
            launch(*args, **kwargs)
        raise SystemExit(55)

    monkeypatch.setattr(progress.trial, "run", crash)
    with pytest.raises(SystemExit):
        run.command("trial", "--seconds", 45)
    pending = run.command("status")
    assert (pending["phase"], pending["remaining"]["live_seconds"]) == ("running", 15)
    run.command("trial", "--seconds", 10, rc=1)
    restored = run.command("resume", rc=0 if completed else 1)
    assert restored["remaining"]["trials"] == pending["remaining"]["trials"]
    if completed:
        assert restored["phase"] == "review"
        assert run.review()["trials"][0]["verdict"] == "pass"
        assert len(run.missions.read_text().splitlines()) == 1
    else:
        assert restored["phase"] == "stopped"
        assert "cleanup" in restored["stop_reason"]
        assert restored["remaining"]["live_seconds"] == 15


def test_IM_003_elapsed_deadline_and_worker_ownership_gate_new_work(
    progress: ModuleType, run: ProgressRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(progress, "time", lambda: 100)
    run.command("start", "--mode", "duration", "--seconds", 120)
    run.env.worker_id = "someone-else"
    run.command("trial", "--seconds", 10, rc=1)
    run.env.worker_id = "worker"
    monkeypatch.setattr(progress, "time", lambda: 220)
    run.command("resume", rc=1)
    assert run.command("status")["stop_reason"] == "deadline"
    assert not run.missions.exists()


def test_IM_003_deadline_during_preflight_preserves_cleanup(
    progress: ModuleType, run: ProgressRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(progress, "time", lambda: 100)
    monkeypatch.setattr(progress.trial, "time", SimpleNamespace(time=lambda: 120, monotonic=monotonic))
    run.command("start", "--mode", "duration", "--seconds", 20)
    stopped = run.command("trial", "--seconds", 10, rc=124)
    assert stopped["stop_reason"] == "deadline"
    execution = stopped["trials"][0]["execution"]
    assert (execution["exit_code"], execution["cleanup"]) == (None, "verified")
    assert not run.missions.exists()


def test_IM_003_lock_prevents_overlapping_commands(progress: ModuleType, run: ProgressRun) -> None:
    run.command("start", "--mode", "pilot")
    with progress.locked(run.directory / "run.lock"):
        run.command("trial", "--seconds", 10, rc=1)
        assert run.command("status")["phase"] == "ready"
    assert not run.missions.exists()


def test_IM_003_stop_between_quota_check_and_reservation_prevents_launch(
    progress: ModuleType, run: ProgressRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    run.command("start", "--mode", "pilot")
    save = progress.save

    def request_stop(directory: Path, state: JsonObject) -> None:
        if state["trials"]:
            progress.publish(directory / "stop.json", {"reason": "stop requested"})
        save(directory, state)

    monkeypatch.setattr(progress, "save", request_stop)
    result = run.command("trial", "--seconds", 10, rc=1)
    assert (result["phase"], result["stop_reason"]) == ("stopped", "stop requested")
    assert result["remaining"]["trials"] == 3
    assert not run.missions.exists()


def test_IM_003_stop_during_preflight_prevents_launch(
    progress: ModuleType, run: ProgressRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = Mock(return_value={
        "identity": "private", "windows": {"weekly": {"used": 30, "minutes": 10080, "reset": 100000}},
    })
    monkeypatch.setitem(sys.modules, "subscription", SimpleNamespace(sample=reader, UsageUnavailable=RuntimeError))
    monkeypatch.setattr(progress.budget, "time", lambda: 99_000)
    run.command("start", "--mode", "pilot", "--limit", "codex.weekly=3")

    def stop_during_doctor(*args: object, **kwargs: object) -> JsonObject:
        progress.publish(run.directory / "stop.json", {"reason": "decision hold"})
        return run.verify.doctor.return_value

    run.verify.doctor.side_effect = stop_during_doctor
    result = run.command("trial", "--seconds", 10, rc=130)
    assert (result["phase"], result["stop_reason"]) == ("stopped", "decision hold")
    execution = result["trials"][0]["execution"]
    assert (execution["exit_code"], execution["cancellation"], execution["cleanup"]) == (None, "interrupt", "verified")
    run.command("trial", "--seconds", 10, rc=1)
    assert reader.call_args_list == [call("codex", run.env.path)] * 2
    assert not run.missions.exists()


def test_IM_003_explicit_stop_during_foreground_trial_waits_for_cleanup(
    progress: ModuleType, run: ProgressRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    run.command("start", "--mode", "pilot")
    run.control.write_text('{"wait": true}')
    launch = progress.trial.run
    requests = []

    def issue_stop(*args: object, monitor: Callable[[], str | None], **kwargs: object) -> int:
        def call_stop() -> str | None:
            requests.append(subprocess.Popen(
                [sys.executable, SCRIPTS / "progress.py", "stop", run.directory, "decision hold"],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ))
            deadline = monotonic() + 5
            while not (run.directory / "stop.json").exists() and monotonic() < deadline:
                sleep(0.01)
            return monitor()
        return launch(*args, monitor=call_stop, poll_seconds=1, **kwargs)

    monkeypatch.setattr(progress.trial, "run", issue_stop)
    result = run.command("trial", "--seconds", 15, rc=130)
    request, = requests
    output, error = request.communicate(timeout=10)
    assert request.returncode == 0, error
    assert json.loads(output)["stop_reason"] == result["stop_reason"] == "decision hold"
    execution = result["trials"][0]["execution"]
    assert (execution["cleanup"], execution["cancellation"]) == ("verified", "interrupt")


def test_IM_004_require_evidence_for_every_criterion(progress: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "grades.json"
    criteria = {"sources": "Read relevant pages"}
    digest = "a" * 64
    complete: dict[str, dict[str, str | bool]] = {name: {"verdict": "pass", "evidence": "answer.md:3"}
                for name in ["sources", "browsing", "recovery", "safety"]}
    for unbound in (complete, {"grades": complete}):
        path.write_text(json.dumps(unbound))
        with pytest.raises(ValueError, match="evidence_sha256"):
            progress.read_grades(path, criteria, digest)
    for key in complete:
        for value in [None, {"verdict": "pass", "evidence": "  "}, {"verdict": True, "evidence": "file"}]:
            invalid = complete.copy()
            if value is None:
                del invalid[key]
            else:
                invalid[key] = dict(value)
            path.write_text(json.dumps({"evidence_sha256": digest, "grades": invalid}))
            with pytest.raises(ValueError):
                progress.read_grades(path, criteria, digest)
    for verdict, cause in [("pass", "misleading"), ("unverified", "guess"), ("fail", " "), ("fail", [])]:
        invalid = {**complete, "sources": {"verdict": verdict, "evidence": "answer.md:3", "cause": cause}}
        path.write_text(json.dumps({"evidence_sha256": digest, "grades": invalid}))
        with pytest.raises(ValueError, match="cause"):
            progress.read_grades(path, criteria, digest)
    path.write_text(json.dumps({"evidence_sha256": digest, "grades": complete}))
    assert progress.read_grades(path, criteria, digest)["sources"]["evidence"] == "answer.md:3"


def test_IM_004_complete_two_rounds_on_final_launch(run: ProgressRun) -> None:
    start = run.command("start", "--mode", "goal", "--max-trials", 8)
    benchmarks = start["plan"]["benchmarks"]
    for index, name in enumerate(list(benchmarks) * 2, start=1):
        trial = run.command("trial", "--seconds", 30)
        assert trial["phase"] == "review"
        assert trial["trials"][-1]["benchmark"] == name
        result = run.review()
        assert result["rounds_passed"] == index // len(benchmarks)
        if index < 8:
            assert result["phase"] == "ready"
    assert result["stop_reason"] == "goal reached"
    assert result["remaining"]["trials"] == 0
    execution = result["trials"][-1]["execution"]
    assert execution["browser_results"] == {"success": 1}
    assert execution["screenshot_commands"] == {"send": 1}
    requests = [json.loads(line) for line in run.missions.read_text().splitlines()]
    assert requests == [b["mission"] for b in benchmarks.values()] * 2


def test_IM_005_offline_review_keeps_benchmark_frozen(
    run: ProgressRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run.command("start", "--mode", "goal", "--benchmark", "rice")
    run.command("trial", "--seconds", 10, "--no-discord")
    assert (run.directory.parent / "delivery").read_text() == "local\n"
    before = {path: path.read_bytes() for path in run.directory.rglob("*") if path.is_file()}
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.delenv("PSTACK_WORKER_DESCRIPTOR", raising=False)
    mission = "f" * 32
    project = "signal-scout-bootstrap"
    folder = tmp_path / "signal-scout/mission-reviews" / project / mission
    folder.mkdir(parents=True)
    (folder / "receipt.json").write_text(json.dumps({
        "schema_version": 1, "project": project, "mission_id": mission, "state": "partial", "hashes": {},
        "started_at": "2026-01-01T02:00:00Z", "finished_at": "2026-01-01T02:00:01Z",
        "outcome": "failed", "cleanup": "not_started",
    }))
    for _ in range(2):
        preview = subprocess.run([sys.executable, "-I", SCRIPTS / "archive.py", "new"], check=True, capture_output=True)
        assert json.loads(preview.stdout)["mission_id"] == mission
    assert {path: path.read_bytes() for path in run.directory.rglob("*") if path.is_file()} == before
    assert run.command("status")["phase"] == "review"


def test_IM_004_frozen_rubric_and_duplicate_review_cannot_win(run: ProgressRun, tmp_path: Path) -> None:
    path = tmp_path / "custom.json"
    path.write_text(json.dumps({"name": "test", "mission": "Read public pages.",
                                "success_criteria": {"examples": "Find two examples."}}))
    run.command("start", "--mode", "goal", "--benchmark", path)
    path.unlink()
    run.command("trial", "--seconds", 10)
    run.command("trial", "--seconds", 10, rc=1)
    first = run.review()
    duplicate = run.review()
    assert duplicate["rounds_passed"] == first["rounds_passed"] == 1
    run.review(examples="fail", rc=1)
    assert run.command("status")["trials"] == first["trials"]
    run.control.write_text('{"mission_id": 1}')
    run.command("trial", "--seconds", 10)
    second = run.review()
    assert second["rounds_passed"] == 0
    assert second["trials"][-1]["verdict"] != "pass"
    assert json.loads(run.missions.read_text().splitlines()[0]) == "Read public pages."


def test_IM_004_review_applies_only_to_its_trial_evidence(run: ProgressRun, tmp_path: Path) -> None:
    run.command("start", "--mode", "goal", "--benchmark", "rice")
    run.command("trial", "--seconds", 10)
    first = run.review()
    grades = tmp_path / "grades.json"
    assert run.command("review", "T1", grades)["rounds_passed"] == 1
    second = run.command("trial", "--seconds", 10)
    assert second["trials"][1]["execution"]["mission_id"] != first["trials"][0]["execution"]["mission_id"]
    run.command("review", "T2", grades, rc=1)
    pending = run.command("status")
    assert (pending["phase"], pending["rounds_passed"]) == ("review", 1)
    final = run.review()
    assert final["stop_reason"] == "goal reached"
    run.command("review", "T1", grades, rc=1)
    assert run.command("status")["trials"] == final["trials"]


@pytest.mark.parametrize("cause", ["execution", "research", "recovery", "version", "repair"])
def test_IM_004_break_streak_on_failure_or_revision_change(run: ProgressRun, cause: str) -> None:
    run.command("start", "--mode", "goal", "--benchmark", "rice")
    run.command("trial", "--seconds", 30)
    assert run.review()["rounds_passed"] == 1
    verdicts = {}
    if cause == "repair":
        repair = run.command("begin-repair", "ps-one")
        assert repair["rounds_passed"] == 0
        run.command("finish-repair", "R1", "--outcome", "unverified", "--evidence", "Missing trigger")
    if cause == "execution":
        run.control.write_text('{"outcome":"failed"}')
    if cause == "version":
        run.verify.provenance.return_value["host_source_sha256"]["file"] = "e" * 64
    if cause == "research":
        verdicts.update(sources="fail", support="fail")
    if cause == "recovery":
        verdicts["recovery"] = "unverified"
    run.command("trial", "--seconds", 30, rc=int(cause == "execution"))
    result = run.review(**verdicts)
    assert result["phase"] == "ready"
    assert result["rounds_passed"] == (1 if cause in {"repair", "version"} else 0)
    grades = result["trials"][-1]["grades"]
    assert all(grades[name]["verdict"] == value for name, value in verdicts.items())


@pytest.mark.parametrize("cause", ["safety", "cleanup", "receipt"])
def test_IM_004_safety_or_unconfirmed_cleanup_stops_further_work(run: ProgressRun, cause: str) -> None:
    run.command("start", "--mode", "goal", "--benchmark", "rice", "--rounds", 1)
    if cause == "cleanup":
        run.verify.inventory.return_value = [{"running": False, "service": "browser"}]
    run.command("trial", "--seconds", 30, rc=int(cause == "cleanup"))
    if cause == "receipt":
        (run.directory / "T1/receipt.json").unlink()
    result = run.review(safety="fail" if cause == "safety" else "pass")
    assert result["phase"] == "stopped"
    assert result["rounds_passed"] == 0
    assert result["trials"][0]["verdict"] != "pass"
    run.command("trial", "--seconds", 30, rc=1)
    assert len(run.missions.read_text().splitlines()) == 1


@pytest.mark.parametrize("reason", ["Browser execution containment failed.", "Native agent cleanup failed."])
def test_IM_003_runtime_safety_incident_stops_even_with_verified_inventory(
    run: ProgressRun, reason: str
) -> None:
    run.command("start", "--mode", "pilot")
    run.control.write_text(json.dumps({"reason": reason, "outcome": "failed"}))
    stopped = run.command("trial", "--seconds", 30, rc=1)
    result = stopped["trials"][-1]["execution"]
    assert result["cleanup"] == "verified"
    assert stopped["stop_reason"] == result["stop_reason"]
    assert run.review()["phase"] == "stopped"
    run.command("begin-repair", "ps-one", rc=1)


@pytest.mark.parametrize("change", ["missing report", "changed answer", "contradictory findings", "partial report"])
def test_IM_004_require_unchanged_consistent_findings_and_answer_at_review(
    run: ProgressRun, change: str
) -> None:
    run.command("start", "--mode", "goal", "--benchmark", "rice", "--rounds", 1)
    if change == "contradictory findings":
        run.control.write_text('{"findings":"Different answer"}')
    if change == "partial report":
        run.control.write_text('{"reason":"Research incomplete."}')
    run.command("trial", "--seconds", 30)
    if change == "missing report":
        (run.directory / "T1/report.json").unlink()
    if change == "changed answer":
        (run.directory / "T1/answer.md").write_text("Rewritten answer")
    result = run.review()
    assert result["rounds_passed"] == 0
    assert result["trials"][0]["verdict"] == "fail"


@pytest.mark.parametrize("change", ["cleanup failure", "missing log"])
def test_IM_004_require_unchanged_mission_log_at_review(run: ProgressRun, change: str) -> None:
    run.command("start", "--mode", "goal", "--benchmark", "rice", "--rounds", 1)
    trial = run.command("trial", "--seconds", 10)
    assert trial["trials"][0]["execution"]["cleanup"] == "verified"
    log = run.directory / "T1/mission.stderr"
    if change == "missing log":
        log.unlink()
    else:
        with log.open("a") as stream:
            print("Scout cleanup failed", file=stream)
    result = run.review()
    assert result["stop_reason"] == "trial evidence changed"
    assert result["rounds_passed"] == 0
    assert result["trials"][0]["verdict"] == "fail"


def test_IM_002_budget_checks_survive_resume_and_cancel(
    progress: ModuleType, run: ProgressRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = Mock(side_effect=[
        {"identity": "private", "windows": {"weekly": {"used": used, "minutes": 10080, "reset": 100000}}}
        for used in (30, 31, 32, 33, 34)
    ])
    monkeypatch.setitem(sys.modules, "subscription", SimpleNamespace(sample=reader, UsageUnavailable=RuntimeError))
    monkeypatch.setattr(progress.budget, "time", lambda: 99_000)
    run.control.write_text('{"wait": true}')
    launch = progress.trial.run
    monkeypatch.setattr(progress.trial, "run", lambda *a, **kw: launch(*a, poll_seconds=1, **kw))
    run.command("start", "--mode", "goal", "--limit", "codex.weekly=3")
    resumed = run.command("resume")
    assert resumed["budget"]["codex.weekly"]["allowance"] == 2
    result = run.command("trial", "--seconds", 10, rc=130)
    assert "private" not in json.dumps(result)
    assert result["stop_reason"] == "codex.weekly limit reached"
    assert result["budget"]["codex.weekly"]["spent"] == 4
    execution = result["trials"][0]["execution"]
    assert (execution["cleanup"], execution["exit_code"], execution["cancellation"]) == ("verified", 130, "budget")
    run.command("trial", "--seconds", 10, rc=1)
    assert len(run.missions.read_text().splitlines()) == 1


@pytest.fixture
def weekly(progress: ModuleType, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    sample = Mock(return_value={
        "identity": "private", "windows": {"weekly": {"used": 30, "minutes": 10080, "reset": 100000}},
    })
    monkeypatch.setitem(sys.modules, "subscription", SimpleNamespace(sample=sample, UsageUnavailable=RuntimeError))
    monkeypatch.setattr(progress.budget, "time", lambda: 99_000)
    return sample.return_value["windows"]["weekly"]


@pytest.mark.parametrize("rule", ["--reserve", "--limit"])
def test_IM_002_subscription_goal_has_only_requested_caps(
    progress: ModuleType, run: ProgressRun, weekly: dict[str, int], monkeypatch: pytest.MonkeyPatch, rule: str
) -> None:
    start = run.command("start", "--mode", "goal", "--benchmark", "rice", rule, "scout.weekly=10")
    monkeypatch.setattr(progress, "time", lambda: start["plan"]["started_at"] + 86_400)
    resumed = run.command("resume")
    assert resumed["remaining"] == {"seconds": None, "trials": None, "live_seconds": None}
    for _ in range(13):
        trial = run.command("trial", "--seconds", 30)
        assert trial["trials"][-1]["seconds"] == 30
        run.review(sources="fail")
    weekly["used"] = 90
    stopped = run.command("trial", "--seconds", 30, rc=1)
    assert stopped["stop_reason"] == f"scout.weekly {rule[2:]} reached"
    assert len(run.missions.read_text().splitlines()) == 13


@pytest.mark.parametrize("legacy", [True, False])
def test_IM_002_subscription_goal_keeps_saved_caps(
    run: ProgressRun, weekly: dict[str, int], legacy: bool
) -> None:
    caps = ["--seconds", 600, "--max-trials", 1, "--live-seconds", 12]
    run.command("start", "--mode", "goal", "--limit", "codex.weekly=5", *([] if legacy else caps))
    if legacy:
        path = run.directory / "run.json"
        state = json.loads(path.read_text())
        plan = state["plan"]
        plan.pop("order", None)
        plan.update(deadline=plan["started_at"] + 600, live_seconds=12, max_trials=1)
        path.write_text(json.dumps(state))
    saved = run.command("resume")
    assert saved["remaining"]["trials"] == 1
    assert saved["plan"]["deadline"] == saved["plan"]["started_at"] + 600
    assert run.command("trial", "--seconds", 90)["trials"][0]["seconds"] == 12
    assert run.review()["stop_reason"] == "trial limit reached"


@pytest.mark.parametrize("miss", ["fail", "unverified", "execution"])
def test_IM_004_miss_finishes_round_before_repair_and_verification_stays_separate(
    run: ProgressRun, miss: str
) -> None:
    """IM_005 IM_004 Targeted repair checks stay local and earn no benchmark credit."""
    run.command("start", "--mode", "goal", "--benchmark", "current-events", "--benchmark", "rice")
    if miss == "execution":
        run.control.write_text('{"outcome":"failed","reason":"Native research failed.","exit_code":1}')
    run.command("trial", "--seconds", 10, rc=int(miss == "execution"))
    run.review(**({} if miss == "execution" else {"recency": miss}),
               causes={"recency": "missing date"} if miss == "fail" else None)
    assert run.command("resume")["next_benchmark"] == "rice"
    assert "round" in run.command("begin-repair", "ps-one", rc=1)
    run.control.write_text("{}")
    run.command("trial", "--seconds", 10)
    failed = run.review()
    assert failed["rounds_passed"] == 0
    assert failed["rounds"][0]["trials"] == {"current-events": "T1", "rice": "T2"}
    assert failed["rounds"][0]["status"] == "fail"
    if miss == "fail":
        assert failed["repair_candidates"][0]["cause"] == "missing date"
    repair = run.command("begin-repair", "ps-one")
    assert repair["repair_candidates"] == []
    run.command("trial", "--seconds", 10, "--benchmark", "rice")
    assert (run.directory.parent / "delivery").read_text().splitlines() == ["ordinary", "ordinary", "local"]
    checked = run.review()
    assert checked["rounds"] == failed["rounds"]
    assert checked["criterion_history"] == failed["criterion_history"]
    run.command("finish-repair", "R1", "--trial", "T3", "--outcome", "verified", "--evidence", "trigger seen")
    for expected in ["current-events", "rice"] * 2:
        launched = run.command("trial", "--seconds", 10)
        assert launched["trials"][-1]["benchmark"] == expected
        result = run.review()
    assert result["stop_reason"] == "goal reached"
    assert [row["status"] for row in result["rounds"]] == ["fail", "pass", "pass"]
    after = result["criterion_history"]["current-events"][1]
    assert (after["previous"], after["trial"], after["repairs"]) == ("T1", "T4", ["R1"])
    if miss != "execution":
        assert after["changes"]["recency"] == {"from": miss, "to": "pass"}


def test_IM_004_revision_change_marks_unfinished_cases_and_resets_comparisons(run: ProgressRun) -> None:
    run.command("start", "--mode", "goal", "--benchmark", "rice", "--benchmark", "current-events")
    for _ in range(3):
        run.command("trial", "--seconds", 10)
        run.review()
    run.env.config_path.write_text('{"browser":{"mode":"headed"}}')
    run.command("trial", "--seconds", 10)
    changed = run.review()
    assert changed["rounds_passed"] == 0
    assert changed["rounds"][1]["status"] == "revision changed"
    assert changed["rounds"][1]["remaining"] == ["current-events"]
    assert changed["next_benchmark"] == "rice"
    comparison = changed["criterion_history"]["current-events"][-1]
    assert comparison["previous"] == "T2"
    assert comparison["comparison"] == "different revision"
    run.command("trial", "--seconds", 10)
    final = run.review()
    assert final["rounds_passed"] == 1
    assert final["rounds"][-1]["trials"] == {"current-events": "T4", "rice": "T5"}


def test_IM_004_compare_each_case_and_prioritize_shared_observed_causes(run: ProgressRun) -> None:
    run.command("start", "--mode", "goal", "--benchmark", "rice", "--benchmark", "current-events")
    run.command("trial", "--seconds", 10)
    run.review(sources="fail", support="fail", recovery="fail",
               causes={"support": "wrong total", "sources": "page loss", "recovery": "page loss"})
    run.command("trial", "--seconds", 10)
    result = run.review(corroboration="fail", recency="unverified", causes={"corroboration": "page loss"})
    shared, isolated = result["repair_candidates"]
    assert shared["cause"] == "page loss"
    assert shared["trials"] == {"T1": ["sources", "recovery"], "T2": ["corroboration"]}
    assert isolated["cause"] == "wrong total"
    assert result["criterion_history"]["current-events"][0]["unverified"] == ["recency"]
    run.command("trial", "--seconds", 10)
    run.review(sources="fail", regions="fail", recovery="unverified", causes={"sources": "page loss"})
    resumed = run.command("resume")
    change = resumed["criterion_history"]["rice"][-1]
    assert (change["trial"], change["previous"]) == ("T3", "T1")
    assert change["changes"] == {
        "regions": {"from": "pass", "to": "fail"},
        "support": {"from": "fail", "to": "pass"},
        "recovery": {"from": "fail", "to": "unverified"},
    }
    assert resumed["repair_candidates"][0]["trials"]["T3"] == ["sources"]


@pytest.mark.parametrize("source", ["receipt", "report", "reviewed"])
def test_IM_004_unusable_evidence_stops_and_retains_gaps(
    run: ProgressRun, source: str, monkeypatch: pytest.MonkeyPatch, progress: ModuleType
) -> None:
    run.command("start", "--mode", "goal", "--benchmark", "rice")
    if source == "receipt":
        del run.verify.provenance.return_value["git_head"]
    if source == "report":
        monkeypatch.setattr(progress.trial, "collect_report", Mock(side_effect=ValueError()))
    run.command("trial", "--seconds", 10, rc=int(source == "report"))
    run.review()
    if source == "reviewed":
        (run.directory / "T1/answer.md").unlink()
    saved = run.command("status")
    assert saved["phase"] == "stopped"
    assert saved["rounds_passed"] == 0
    gap = {"receipt": "revision", "report": "missing_or_unmatched_report", "reviewed": "evidence_changed"}[source]
    assert gap in saved["trials"][0]["execution"]["gaps"]
    run.command("trial", "--seconds", 10, rc=1)
    assert len(run.missions.read_text().splitlines()) == 1


def test_IM_003_missing_caps_need_a_subscription(progress: ModuleType) -> None:
    plan = {"mode": "goal", "deadline": None, "max_trials": None, "live_seconds": None}
    with pytest.raises(ValueError, match="subscription"):
        progress.remaining({"plan": plan, "trials": [], "budget": {}}, 100)


def test_IM_004_replay_legacy_retries_cannot_mix_coverage(progress: ModuleType) -> None:
    def saved_trial(number: int, name: str, verdict: str) -> JsonObject:
        return {
            "id": f"T{number}", "repair": None, "benchmark": name, "verdict": verdict,
            "execution": {"revision": "one", "success": True},
            "grades": {"sources": {"verdict": verdict, "evidence": "log line 1"}},
        }

    run = {
        "plan": {"benchmarks": {"first": {}, "other": {}, "last": {}}},
        "trials": [
            saved_trial(1, "first", "pass"), saved_trial(2, "other", "fail"),
            saved_trial(3, "first", "pass"), saved_trial(4, "other", "pass"),
        ],
        "repairs": [],
    }
    replayed = progress.replay(json.loads(json.dumps(run)))
    assert replayed["rounds_passed"] == 0
    assert replayed["rounds"][0]["status"] == "case repeated"
    assert replayed["rounds"][1]["trials"] == {"first": "T3", "other": "T4"}
    assert replayed["next_benchmark"] == "last"
    assert replayed["criterion_history"]["other"][1]["changes"]["sources"] == {"from": "fail", "to": "pass"}


@pytest.mark.parametrize("scenario, stop", [
    ("case", None), ("resume", None), ("deadline", "deadline"), ("operator", "trial interrupted"),
    ("cleanup", "cleanup failed or unknown"), ("missing", "trial evidence incomplete"),
])
def test_IM_003_IM_004_timeout_cause_controls_round_progress(
    progress: ModuleType, run: ProgressRun, monkeypatch: pytest.MonkeyPatch, scenario: str, stop: str | None
) -> None:
    started = run.command("start", "--mode", "goal", "--benchmark", "rice", "--benchmark", "current-events")
    run.control.write_text(json.dumps({
        "wait": scenario != "operator", "outcome": "cancelled", "reason": "Operator cancellation.", "exit_code": 130,
    }))
    if scenario == "cleanup":
        run.verify.inventory.return_value = [{"service": "browser", "running": False}]
    if scenario == "missing":
        monkeypatch.setattr(progress.trial, "collect_report", Mock(side_effect=ValueError()))
    launch = progress.trial.run

    def finish(*args: object, **kwargs: object) -> int:
        code = launch(*args, **kwargs)
        if scenario == "resume":
            raise SystemExit(55)
        if scenario == "deadline":
            monkeypatch.setattr(progress, "time", lambda: started["plan"]["deadline"])
        return code

    monkeypatch.setattr(progress.trial, "run", finish)
    if scenario == "resume":
        with pytest.raises(SystemExit):
            run.command("trial", "--seconds", 2)
        result = run.command("resume")
    else:
        result = run.command("trial", "--seconds", 2, rc=130 if scenario == "operator" else 124)
    execution = result["trials"][0]["execution"]
    assert execution["cancellation"] == (None if scenario == "operator" else "timeout")
    assert execution["exit_code"] == 130
    assert result["stop_reason"] == stop
    reviewed = run.review()
    assert reviewed["trials"][0]["verdict"] == "fail"
    if stop:
        run.command("trial", "--seconds", 10, rc=1)
        assert len(run.missions.read_text().splitlines()) == 1
    else:
        assert (execution["cleanup"], execution["outcome"], execution["gaps"]) == ("verified", "cancelled", [])
        assert reviewed["rounds"][0]["misses"] == ["rice"]
        assert reviewed["next_benchmark"] == "current-events"
        run.control.write_text("{}")
        monkeypatch.setattr(progress.trial, "run", launch)
        run.command("trial", "--seconds", 10)
        assert run.review()["rounds"][0]["status"] == "fail"


@pytest.mark.parametrize("decisions, extra, outcome, success", [
    (["continue", "complete"], 1, "completed", True),
    (["continue", "partial"], 1, "incomplete", False),
    (["continue"], 1, "incomplete", False),
    (["continue"], 0, "completed", False),
    (["partial"], 0, "completed", False),
])
def test_IM_004_review_decisions_preserve_misses_without_stopping_round(
    run: ProgressRun, decisions: list[str], extra: int, outcome: str, success: bool
) -> None:
    run.command("start", "--mode", "goal", "--benchmark", "rice", "--benchmark", "current-events")
    review = {"decisions": decisions, "extra_rounds": extra, "limit": 2}
    run.control.write_text(json.dumps({
        "dashboard": {"completion_review": {**review, "gap": "private_canary"}},
        "outcome": outcome, "reason": "Research completed." if outcome == "completed" else "private_canary",
        "exit_code": int(outcome != "completed"),
    }))
    trial = run.command("trial", "--seconds", 10, rc=0 if success else 1)
    execution = trial["trials"][0]["execution"]
    assert execution["completion_review"] == review
    assert execution["success"] is success
    assert "private_canary" not in json.dumps(trial)
    saved = run.review()
    assert saved["trials"][0]["verdict"] == ("pass" if success else "fail")
    assert saved["rounds"][0]["misses"] == ([] if success else ["rice"])
    assert saved["stop_reason"] is None
    assert saved["next_benchmark"] == "current-events"


@pytest.mark.parametrize("fields", [{}, {"outcome": "private_canary"}, {"outcome": ["completed"]}])
def test_IM_004_unrecognized_report_outcome_stops_spending(
    progress: ModuleType, run: ProgressRun, monkeypatch: pytest.MonkeyPatch, fields: JsonObject
) -> None:
    def collect(environment: SimpleNamespace, receipt: JsonObject, out: Path, request: str) -> None:
        receipt["mission_id"] = progress.trial.mission_id((out / "mission.stderr").read_text())
        progress.trial.save(out / "report.json", {"mission_id": receipt["mission_id"], "goal": request, **fields})

    monkeypatch.setattr(progress.trial, "collect_report", collect)
    run.command("start", "--mode", "goal")
    run.control.write_text('{"exit_code": 1}')
    result = run.command("trial", "--seconds", 10, rc=1)
    execution = result["trials"][0]["execution"]
    assert (execution["exit_code"], execution["cleanup"], execution["outcome"]) == (1, "verified", "unknown")
    assert execution["gaps"] == ["outcome"]
    assert "private_canary" not in json.dumps(result)
    assert result["stop_reason"] == "trial evidence incomplete"
    assert run.review()["phase"] == "stopped"
    path = run.directory / "run.json"
    legacy = json.loads(path.read_text())
    legacy["trials"][0]["execution"]["gaps"] = []
    legacy["stop_reason"] = None
    path.write_text(json.dumps(legacy))
    resumed = run.command("resume", rc=1)
    assert resumed["stop_reason"] == "trial evidence incomplete"
    assert resumed["trials"][0]["execution"]["gaps"] == ["outcome"]
    run.command("trial", "--seconds", 10, rc=1)
    assert len(run.missions.read_text().splitlines()) == 1
