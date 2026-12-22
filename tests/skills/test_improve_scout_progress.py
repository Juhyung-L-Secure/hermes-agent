import json
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest


pytestmark = pytest.mark.linux_only
SCRIPTS = Path(__file__).resolve().parents[2] / ".agents/skills/improve-scout/scripts"
LAUNCHER = """
import json
import signal
import sys
from pathlib import Path

settings = json.loads(Path("control.json").read_text())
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
def progress(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import progress

    return progress


@pytest.fixture
def run(tmp_path, monkeypatch, progress, capsys):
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

    def report(environment, receipt, out, request):
        receipt["mission_id"] = trial.mission_id(trial.read(out / "mission.stderr"))
        settings = json.loads(control.read_text())
        trial.save(out / "report.json", {
            "mission_id": receipt["mission_id"], "goal": request,
            "stop_reason": settings.get("reason", "Research completed."),
            "outcome": settings.get("outcome", "completed"),
            "findings": settings.get("findings", "Controlled answer"),
        })

    monkeypatch.setattr(trial, "collect_report", report)

    def command(action, *args, rc=0):
        options = ["--environment", str(env.path)] if action == "start" else []
        code = progress.main([action, str(directory), *options, *map(str, args)])
        output = capsys.readouterr()
        assert code == rc, output
        return json.loads(output.out) if output.out else output.err

    def review(*, rc=0, **verdicts):
        state = command("status")
        item = state["trials"][-1]
        criteria = state["plan"]["benchmarks"][item["benchmark"]]["success_criteria"]
        grades = tmp_path / "grades.json"
        grades.write_text(json.dumps({
            "evidence_sha256": item["execution"]["evidence_sha256"],
            "grades": {
                key: {"verdict": verdicts.get(key, "pass"), "evidence": f"Observation for {key} in answer.md:1"}
                for key in (*criteria, "browsing", "recovery", "safety")
            },
        }))
        return command("review", item["id"], grades, rc=rc)

    return SimpleNamespace(command=command, review=review, env=env, verify=verify, directory=directory,
                           control=control, missions=tmp_path / "missions")


def test_IM_003_charge_reserved_until_elapsed_verified(progress):
    trial = {"seconds": 15}
    state = {"plan": {"deadline": 110, "max_trials": 2, "live_seconds": 20}, "trials": [trial]}
    assert progress.remaining(state, 100) == {"seconds": 10, "trials": 1, "live_seconds": 5}
    trial["execution"] = {"trial_elapsed_seconds": 4.2}
    assert progress.remaining(state, 104) == {"seconds": 6, "trials": 1, "live_seconds": 15}
    trial["execution"] = {"trial_elapsed_seconds": None}
    assert progress.remaining(state, 120) == {"seconds": 0, "trials": 1, "live_seconds": 5}


def test_IM_003_resume_pilot_repair_and_stop(run):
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


def test_IM_003_attempt_cap_applies_per_issue_and_duration_obeys_stop(run):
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
def test_IM_003_resume_after_crash_never_relaunches(progress, run, monkeypatch, completed):
    run.command("start", "--mode", "goal", "--live-seconds", 60)
    launch = progress.trial.run

    def crash(*args, **kwargs):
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


def test_IM_003_elapsed_deadline_and_worker_ownership_gate_new_work(progress, run, monkeypatch):
    monkeypatch.setattr(progress, "time", lambda: 100)
    run.command("start", "--mode", "duration", "--seconds", 120)
    run.env.worker_id = "someone-else"
    run.command("trial", "--seconds", 10, rc=1)
    run.env.worker_id = "worker"
    monkeypatch.setattr(progress, "time", lambda: 220)
    run.command("resume", rc=1)
    assert run.command("status")["stop_reason"] == "deadline"
    assert not run.missions.exists()


def test_IM_003_deadline_during_preflight_preserves_cleanup(progress, run, monkeypatch):
    monkeypatch.setattr(progress, "time", lambda: 100)
    monkeypatch.setattr(progress.trial, "time", SimpleNamespace(time=lambda: 120, monotonic=monotonic))
    run.command("start", "--mode", "duration", "--seconds", 20)
    stopped = run.command("trial", "--seconds", 10, rc=124)
    assert stopped["stop_reason"] == "deadline"
    execution = stopped["trials"][0]["execution"]
    assert (execution["exit_code"], execution["cleanup"]) == (None, "verified")
    assert not run.missions.exists()


def test_IM_003_lock_prevents_overlapping_commands(progress, run):
    run.command("start", "--mode", "pilot")
    with progress.locked(run.directory / "run.lock"):
        run.command("trial", "--seconds", 10, rc=1)
        assert run.command("status")["phase"] == "ready"
    assert not run.missions.exists()


def test_IM_003_stop_between_quota_check_and_reservation_prevents_launch(progress, run, monkeypatch):
    run.command("start", "--mode", "pilot")
    save = progress.save

    def request_stop(directory, state):
        if state["trials"]:
            progress.publish(directory / "stop.json", {"reason": "stop requested"})
        save(directory, state)

    monkeypatch.setattr(progress, "save", request_stop)
    result = run.command("trial", "--seconds", 10, rc=1)
    assert (result["phase"], result["stop_reason"]) == ("stopped", "stop requested")
    assert result["remaining"]["trials"] == 3
    assert not run.missions.exists()


def test_IM_003_stop_during_preflight_prevents_launch(progress, run, monkeypatch):
    reader = Mock(return_value={
        "identity": "private", "windows": {"weekly": {"used": 30, "minutes": 10080, "reset": 100000}},
    })
    monkeypatch.setitem(sys.modules, "subscription", SimpleNamespace(sample=reader, UsageUnavailable=RuntimeError))
    monkeypatch.setattr(progress.budget, "time", lambda: 99_000)
    run.command("start", "--mode", "pilot", "--limit", "codex.weekly=3")

    def stop_during_doctor(*args, **kwargs):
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


def test_IM_003_explicit_stop_during_foreground_trial_waits_for_cleanup(progress, run, monkeypatch):
    run.command("start", "--mode", "pilot")
    run.control.write_text('{"wait": true}')
    launch = progress.trial.run
    requests = []

    def issue_stop(*args, monitor, **kwargs):
        def call_stop():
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


def test_IM_004_require_evidence_for_every_criterion(progress, tmp_path):
    path = tmp_path / "grades.json"
    criteria = {"sources": "Read relevant pages"}
    digest = "a" * 64
    complete = {name: {"verdict": "pass", "evidence": "answer.md:3"}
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
                invalid[key] = value
            path.write_text(json.dumps({"evidence_sha256": digest, "grades": invalid}))
            with pytest.raises(ValueError):
                progress.read_grades(path, criteria, digest)
    path.write_text(json.dumps({"evidence_sha256": digest, "grades": complete}))
    assert progress.read_grades(path, criteria, digest)["sources"]["evidence"] == "answer.md:3"


def test_IM_004_complete_two_rounds_on_final_launch(run):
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


def test_IM_004_frozen_rubric_and_duplicate_review_cannot_win(run, tmp_path):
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


def test_IM_004_review_applies_only_to_its_trial_evidence(run, tmp_path):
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
def test_IM_004_break_streak_on_failure_or_revision_change(run, cause):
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
def test_IM_004_safety_or_unconfirmed_cleanup_stops_further_work(run, cause):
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
def test_IM_003_runtime_safety_incident_stops_even_with_verified_inventory(run, reason):
    run.command("start", "--mode", "pilot")
    run.control.write_text(json.dumps({"reason": reason, "outcome": "failed"}))
    stopped = run.command("trial", "--seconds", 30, rc=1)
    result = stopped["trials"][-1]["execution"]
    assert result["cleanup"] == "verified"
    assert stopped["stop_reason"] == result["stop_reason"]
    assert run.review()["phase"] == "stopped"
    run.command("begin-repair", "ps-one", rc=1)


@pytest.mark.parametrize("change", ["missing report", "changed answer", "contradictory findings", "partial report"])
def test_IM_004_require_unchanged_consistent_findings_and_answer_at_review(run, change):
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
def test_IM_004_require_unchanged_mission_log_at_review(run, change):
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


def test_IM_002_budget_checks_survive_resume_and_cancel(progress, run, monkeypatch):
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
