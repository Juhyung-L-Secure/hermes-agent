from __future__ import annotations

import json
import multiprocessing
import os
import signal
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TypedDict
from unittest.mock import Mock, call

import pytest

from tests.waiting import pid_gone, wait_until


class UsageWindow(TypedDict):
    used: float
    reset: int
    minutes: int


class UsageReading(TypedDict):
    identity: str
    windows: dict[str, UsageWindow]

SCRIPTS = Path(__file__).resolve().parents[2] / ".agents/skills/improve-scout/scripts"
RESET = 100_000
WEEK = 10_080


@pytest.fixture
def budget(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import budget

    monkeypatch.setattr(budget, "time", lambda: RESET - 1)
    return budget


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> Mock:
    reader = SimpleNamespace(sample=Mock(), UsageUnavailable=RuntimeError)
    monkeypatch.setitem(sys.modules, "subscription", reader)
    return reader.sample


def reading(
    used: float, *, reset: int = RESET, minutes: int = WEEK, identity: str = "private", window: str = "weekly"
) -> UsageReading:
    return {"identity": identity, "windows": {window: {"used": used, "reset": reset, "minutes": minutes}}}


@pytest.mark.parametrize("setting", [
    "unknown.weekly=20", "codex.monthly=10", "session=50", "scout.weekly=",
    "scout.weekly=-0.1", "scout.session=100.1", "codex.weekly=nan", "codex.weekly=inf",
])
def test_IM_002_invalid_thresholds_fail_before_probing(budget: ModuleType, setting: str) -> None:
    with pytest.raises(ValueError):
        budget.create([setting], [])
    with pytest.raises(ValueError):
        budget.create([], [setting])


def test_IM_002_duplicate_rules_fail_and_no_rules_skip_probes(
    budget: ModuleType, probe: Mock, tmp_path: Path
) -> None:
    with pytest.raises(ValueError):
        budget.create(["scout.session=1", "scout.session=2"], [])
    with pytest.raises(ValueError):
        budget.create([], ["codex.weekly=10", "codex.weekly=20"])
    state = budget.create([], [])
    assert state == {}
    assert budget.shared_account(state) is None
    assert budget.check(state, tmp_path) is None
    assert probe.call_args_list == []


def test_IM_002_weekly_only_cap_survives_repeated_samples_and_restart(
    budget: ModuleType, probe: Mock, tmp_path: Path
) -> None:
    state = budget.create(["codex.weekly=0.2"], [])
    probe.side_effect = [reading(20.1), reading(20.2), reading(20.2), reading(20.3)]
    assert budget.check(state, tmp_path) is None
    assert budget.check(state, tmp_path) is None
    state = json.loads(json.dumps(state))
    assert budget.check(state, tmp_path) is None
    summary = budget.summary(state)
    assert "private" not in json.dumps(summary)
    weekly = summary["codex.weekly"]
    assert (weekly["spent"], weekly["allowance"], weekly["remaining"]) == (0.1, 0.1, 79.8)
    assert budget.check(state, tmp_path) == "codex.weekly limit reached"
    assert budget.summary(state)["codex.weekly"]["allowance"] == 0
    assert budget.shared_account(state) is None
    assert probe.call_args_list == [call("codex", tmp_path)] * 4


def test_IM_002_accounts_and_windows_use_separate_allowances(
    budget: ModuleType, probe: Mock, tmp_path: Path
) -> None:
    state = budget.create(["codex.weekly=10", "scout.weekly=5"], ["scout.session=20"])
    scout = reading(33, identity="worker")
    scout["windows"]["session"] = {"used": 79, "reset": RESET, "minutes": 300}
    probe.side_effect = [reading(75), scout, reading(80), scout]
    assert budget.check(state, tmp_path) is None
    scout["windows"]["session"]["used"] = 80
    assert budget.check(state, tmp_path) == "scout.session reserve reached"
    summary = budget.summary(state)
    assert summary["codex.weekly"]["spent"] == 5
    assert summary["scout.weekly"]["spent"] == 0
    assert summary["scout.session"]["spent"] == 1
    assert summary["scout.session"]["remaining"] == 20
    assert probe.call_args_list == [call("codex", tmp_path), call("scout", tmp_path)] * 2


@pytest.mark.parametrize("identity, shared", [("private", True), ("other", False)])
def test_IM_002_early_limit_keeps_both_role_readings_separate(
    budget: ModuleType, probe: Mock, tmp_path: Path, identity: str, shared: bool
) -> None:
    state = budget.create(["codex.weekly=2", "scout.weekly=5"], [])
    assert budget.shared_account(state) is None
    probe.side_effect = [reading(11), reading(11, identity=identity), reading(13), reading(13, identity=identity)]
    assert budget.check(state, tmp_path) is None
    assert budget.check(state, tmp_path) == "codex.weekly limit reached"
    assert budget.shared_account(state) is shared
    summary = budget.summary(state)
    assert (summary["codex.weekly"]["spent"], summary["scout.weekly"]["spent"]) == (2, 2)
    assert summary["scout.weekly"]["allowance"] == 3


@pytest.mark.parametrize("first, second", [(11, 12), (12, 11)])
def test_IM_002_shared_account_applies_fresh_usage_to_both_limits(
    budget: ModuleType, probe: Mock, tmp_path: Path, first: int, second: int
) -> None:
    state = budget.create(["codex.weekly=2", "scout.weekly=10"], [])
    probe.side_effect = [reading(10), reading(10), reading(first), reading(second)]
    assert budget.check(state, tmp_path) is None
    assert budget.check(state, tmp_path) == "codex.weekly limit reached"
    summary = budget.summary(state)
    assert "private" not in json.dumps(summary)
    assert summary["codex.weekly"]["allowance"] == 0
    assert summary["scout.weekly"]["allowance"] == 8
    for rule in summary.values():
        assert (rule["used"], rule["spent"], rule["remaining"]) == (12, 2, 88)


def test_IM_002_shared_allowance_starts_at_first_reading_and_survives_reset(
    budget: ModuleType, probe: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = budget.create(["codex.weekly=10", "scout.weekly=3"], [])
    next_reset = RESET + WEEK * 60
    probe.side_effect = [reading(10), reading(11), reading(1, reset=next_reset), reading(2, reset=next_reset)]
    assert budget.check(state, tmp_path) is None
    for rule in budget.summary(state).values():
        assert (rule["start"], rule["used"], rule["spent"]) == (10, 11, 1)
    state = json.loads(json.dumps(state))
    monkeypatch.setattr(budget, "time", lambda: RESET)
    assert budget.check(state, tmp_path) == "scout.weekly limit reached"
    summary = budget.summary(state)
    assert summary["codex.weekly"]["allowance"] == 7
    assert summary["scout.weekly"]["allowance"] == 0


def test_IM_002_shared_reserve_uses_other_sign_in_reported_windows(
    budget: ModuleType, probe: Mock, tmp_path: Path
) -> None:
    state = budget.create([], ["codex.session=20", "scout.weekly=70"])
    codex = reading(10)
    codex["windows"].update(reading(79, window="session", minutes=300)["windows"])
    scout = reading(15)
    scout["windows"].update(reading(80, window="session", minutes=300)["windows"])
    probe.side_effect = [codex, scout]
    assert budget.check(state, tmp_path) == "codex.session reserve reached"
    summary = budget.summary(state)
    assert summary["scout.weekly"]["spent"] == 5
    assert summary["codex.session"]["remaining"] == 20


@pytest.mark.parametrize("first, second, reason, used", [
    (reading(9), reading(11), "codex.weekly usage decreased", 10),
    (reading(11), reading(10), "codex.weekly usage decreased", 11),
    (reading(11), reading(11, reset=RESET + 1), "codex.weekly reset uncertain", 10),
    (reading(11), reading(11, minutes=300), "codex.weekly duration changed", 10),
    (reading(1, window="session", minutes=300), reading(11), "codex.weekly usage unavailable", 10),
])
def test_IM_002_shared_usage_cannot_mask_bad_readings(
    budget: ModuleType, probe: Mock, tmp_path: Path, first: UsageReading, second: UsageReading, reason: str,
    used: int,
) -> None:
    state = budget.create(["codex.weekly=2", "scout.weekly=10"], [])
    probe.side_effect = [reading(10), reading(10), first, second]
    assert budget.check(state, tmp_path) is None
    assert budget.check(state, tmp_path) == reason
    assert budget.summary(state)["codex.weekly"]["used"] == used


@pytest.mark.parametrize("limits, reserves, used, reason", [
    (["codex.weekly=0"], [], 0, "limit reached"),
    ([], ["codex.weekly=100"], 0, "reserve reached"),
    (["codex.weekly=50"], [], 100, "quota exhausted"),
])
def test_IM_002_initial_threshold_can_prohibit_work(
    budget: ModuleType, probe: Mock, tmp_path: Path, limits: list[str], reserves: list[str], used: int, reason: str
) -> None:
    probe.return_value = reading(used)
    assert budget.check(budget.create(limits, reserves), tmp_path) == "codex.weekly " + reason


def test_IM_002_confirmed_reset_keeps_prior_spending(
    budget: ModuleType, probe: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = budget.create(["codex.weekly=10"], ["codex.weekly=1"])
    next_reset = RESET + WEEK * 60
    probe.side_effect = [reading(80), reading(86), reading(3, reset=next_reset), reading(4, reset=next_reset)]
    assert budget.check(state, tmp_path) is None
    assert budget.check(state, tmp_path) is None
    monkeypatch.setattr(budget, "time", lambda: RESET)
    state = json.loads(json.dumps(state))
    assert budget.check(state, tmp_path) is None
    weekly = budget.summary(state)["codex.weekly"]
    assert (weekly["start"], weekly["used"]) == (80, 3)
    assert (weekly["spent"], weekly["remaining"], weekly["reset"]) == (9, 97, next_reset)
    assert budget.check(state, tmp_path) == "codex.weekly limit reached"


@pytest.mark.parametrize("now, update, reason", [
    (RESET - 1, reading(51, identity="other"), "codex account changed"),
    (RESET - 1, reading(51, window="session", minutes=300), "codex.weekly usage unavailable"),
    (RESET - 1, reading(49), "codex.weekly usage decreased"),
    (RESET - 1, reading(51, minutes=300), "codex.weekly duration changed"),
    (RESET - 1, reading(51, reset=RESET + 1), "codex.weekly reset uncertain"),
    (RESET, reading(51), "codex.weekly usage expired"),
    (RESET, reading(1, reset=RESET + WEEK * 60 - 1), "codex.weekly reset uncertain"),
    (RESET + WEEK * 60, reading(1, reset=RESET + WEEK * 120), "codex.weekly reset uncertain"),
    (RESET, RuntimeError("private provider data"), "codex usage unavailable"),
])
def test_IM_002_unreliable_readings_stop_without_rebasing(
    budget: ModuleType, probe: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, now: int,
    update: UsageReading | RuntimeError, reason: str,
) -> None:
    state = budget.create(["codex.weekly=10"], [])
    probe.side_effect = [reading(50), update]
    assert budget.check(state, tmp_path) is None
    monkeypatch.setattr(budget, "time", lambda: now)
    assert budget.check(state, tmp_path) == reason
    assert budget.summary(state)["codex.weekly"]["used"] == 50


def test_IM_002_weekly_only_reading_cannot_supply_a_session_limit(
    budget: ModuleType, probe: Mock, tmp_path: Path
) -> None:
    state = budget.create(["scout.session=10"], [])
    probe.return_value = reading(40)
    assert budget.check(state, tmp_path) == "scout.session usage unavailable"


def test_IM_002_first_window_cannot_expire_during_second_probe(
    budget: ModuleType, probe: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = budget.create(["codex.weekly=30", "scout.weekly=20"], [])

    def sample(account: str, environment: Path | None) -> UsageReading:
        if account == "scout":
            monkeypatch.setattr(budget, "time", lambda: RESET)
            return reading(30, reset=RESET + 100)
        return reading(20)

    probe.side_effect = sample
    assert budget.check(state, tmp_path) == "codex.weekly usage expired"


@pytest.fixture
def trial(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import trial

    return trial


def test_IM_002_trial_counts_only_observed_results_and_screenshots(trial: ModuleType, tmp_path: Path) -> None:
    empty = trial.analyze(tmp_path)
    assert (empty["browser_results"], empty["screenshot_commands"]) == (None, None)
    events = (
        "Scout browser result navigate success.\n"
        "Scout browser result click incomplete.\n"
        "Scout browser result unavailable.\n"
        "Browser command send id=11 method=Page.captureScreenshot\n"
        "Browser command reply id=11 method=Page.captureScreenshot\n"
        "Browser command send id=12 method=Page.captureScreenshot\n"
        "Browser command failed method=Page.navigate\n"
    )
    (tmp_path / "mission.stderr").write_text(events)
    (tmp_path / "browser-evidence.log").write_text(events)
    summary = trial.analyze(tmp_path)
    assert summary["browser_results"] == {"success": 1, "incomplete": 1, "unavailable": 1}
    assert summary["screenshot_commands"] == {"send": 2, "reply": 1}


def _offline_runtime(trial: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    environment = SimpleNamespace(
        source_root=tmp_path, path=tmp_path / "env.json", config_path=tmp_path / "config",
        test_lock=tmp_path / "lock", worker_id="worker", project="worker",
    )
    environment.config_path.write_text("{}")
    verify = Mock()
    verify.doctor.return_value = {"images": {}, "containers": []}
    verify.provenance.return_value = {}
    verify.lifecycle.settings.parse_settings = json.loads
    verify.volumes.return_value = ["auth"]
    verify.inventory.return_value = []
    monkeypatch.setattr(trial, "load_runtime", lambda path: (verify, environment, lambda *a, **kw: nullcontext()))
    return environment.path


@pytest.fixture
def mission(trial: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path, Path]:
    environment = _offline_runtime(trial, monkeypatch, tmp_path)
    request = tmp_path / "question"
    request.write_text("Read a page.")
    launcher = tmp_path / "docker/signal-scout/mission_run.py"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("""
import os, signal, sys, time
from pathlib import Path

def stop(signum, frame):
    print(signal.Signals(signum).name, file=sys.stderr, flush=True)
    Path("stopped").touch()
    sys.exit(23)

signal.signal(signal.SIGINT, stop)
Path("ready").write_text(str(os.getpid()))
time.sleep(8)
""")
    return environment, request, tmp_path / "trial"


@pytest.mark.platforms("linux")
def test_IM_002_live_limit_interrupts_and_reaps_the_launcher(
    trial: ModuleType, mission: tuple[Path, Path, Path], budget: ModuleType, probe: Mock, tmp_path: Path
) -> None:
    environment, request, out = mission
    state = budget.create(["scout.weekly=3"], [])
    probe.side_effect = [reading(20), reading(21), reading(23)]
    assert budget.check(state, environment) is None

    def monitor() -> str | None:
        if (tmp_path / "ready").exists():
            return budget.check(state, environment)

    assert trial.run(environment, request, out, 6, monitor=monitor, poll_seconds=0.05) == 130
    summary = trial.analyze(out)
    assert (summary["exit_code"], summary["cancellation"], summary["cleanup"]) == (23, "budget", "verified")
    assert (out / "mission.stderr").read_text() == "SIGINT\n"
    assert budget.summary(state)["scout.weekly"]["spent"] == 3
    with pytest.raises(ChildProcessError):
        os.waitpid(int((tmp_path / "ready").read_text()), os.WNOHANG)


def test_IM_002_expired_deadline_after_preflight_prevents_launch(
    trial: ModuleType, mission: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    environment, request, out = mission
    monkeypatch.setattr(trial, "time", SimpleNamespace(time=lambda: RESET, monotonic=time.monotonic))
    start = Mock()
    monkeypatch.setattr(subprocess, "Popen", start)
    assert trial.run(environment, request, out, 15, deadline=RESET) == 124
    summary = trial.analyze(out)
    assert (summary["exit_code"], summary["cancellation"], summary["cleanup"]) == (None, "timeout", "verified")
    assert start.call_args_list == []


@pytest.mark.platforms("linux")
def test_IM_002_slow_probe_cannot_extend_the_mission_deadline(
    trial: ModuleType, mission: tuple[Path, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment, request, out = mission
    monkeypatch.setattr(trial, "time", SimpleNamespace(time=lambda: RESET, monotonic=time.monotonic))
    acknowledged = []

    def monitor() -> str | None:
        if not (tmp_path / "ready").exists():
            return
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if (tmp_path / "stopped").exists():
                acknowledged.append(True)
                break
            time.sleep(0.01)
        return "scout usage unavailable"

    assert trial.run(environment, request, out, 12, monitor=monitor, poll_seconds=0.05, deadline=RESET + 2) == 124
    assert acknowledged == [True]
    summary = trial.analyze(out)
    assert (summary["exit_code"], summary["cancellation"], summary["cleanup"]) == (23, "timeout", "verified")
    assert (out / "mission.stderr").read_text() == "SIGINT\n"


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("trigger, expected, code", [
    ("operator stop", "interrupt", 130),
    ("deadline", "timeout", 124),
    ("interrupt", "interrupt", 130),
    ("probe error", "budget", 130),
])
def test_IM_002_first_stop_owns_cancellation_and_cleanup(
    trial: ModuleType, mission: tuple[Path, Path, Path], tmp_path: Path, trigger: str, expected: str, code: int
) -> None:
    environment, request, out = mission

    def monitor() -> str | None:
        if not (tmp_path / "ready").exists():
            return
        if trigger == "interrupt":
            os.kill(os.getpid(), signal.SIGINT)
            return "codex.weekly limit reached"
        if trigger == "probe error":
            raise RuntimeError("private probe failure")
        return trigger

    assert trial.run(environment, request, out, 6, monitor=monitor, poll_seconds=0.05) == code
    summary = trial.analyze(out)
    assert (summary["exit_code"], summary["cancellation"], summary["cleanup"]) == (23, expected, "verified")
    assert (out / "mission.stderr").read_text() == "SIGINT\n"
    assert "private probe failure" not in (out / "receipt.json").read_text()


def _supervise_trial(request: Path, out: Path, seconds: int) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(SCRIPTS))
        import trial

        environment = _offline_runtime(trial, patch, request.parent)
        sys.exit(trial.run(environment, request, out, seconds, no_discord=True))


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("blocked_input", [False, True], ids=["attached", "blocked-write"])
def test_IM_002_IM_003_trial_deadline_survives_supervisor_loss(
    trial: ModuleType, tmp_path: Path, blocked_input: bool,
) -> None:
    from tests.e2e.core.cli_tmux._classic import adopt_tmux_orphans

    # The launcher and each fake Docker command start separate interpreters before attachment.
    seconds = 10
    cleanup_grace = 10
    request, out = tmp_path / "question", tmp_path / "trial"
    request.write_text("雪" * 40_000 if blocked_input else "Read a page.")
    launcher = tmp_path / "docker/signal-scout/mission_run.py"
    launcher.parent.mkdir(parents=True)
    launcher.write_text(f"""
import os, sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, {str(trial.ROOT / "docker/signal-scout")!r})
import environment, mission_run
os.environ["PATH"] = str(Path("bin").resolve())
environment.ScoutEnvironment.resolve = lambda *a, **kw: None
mission_run.BrowserRun = lambda *a, **kw: SimpleNamespace(
    project="worker", run="owned", compose=["docker", "compose"],
    config={{"scout_mission": {{"research_seconds": 100, "finalization_seconds": 10}},
            "browser": {{"mode": "headless"}}, "scout_lifecycle": {{"shutdown_timeout": 1}}}},
    __enter__=lambda: None, scout_environment=lambda: {{}}, close=Path("browser-closed").touch)
mission_run.RecoveryServer = lambda _: SimpleNamespace(
    start=lambda: None, cancel=lambda: None, close=lambda: None, scout_options=lambda: [])
raise SystemExit(mission_run.main())
""")
    docker = tmp_path / "bin/docker"
    docker.parent.mkdir()
    docker.write_text(f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
sys.path.insert(0, {str(trial.ROOT)!r})
from tests.waiting import wait_until

command, ident = sys.argv[1], sys.argv[-1]
if command == "compose":
    Path("created").open("x").close()
elif command == "ps":
    print("a" * 64 if "label=io.signal-scout.mission-run=owned" in sys.argv else "b" * 64)
elif command == "inspect":
    print(json.dumps([{{"Id": ident, "Name": "/worker-mission-owned", "State": {{"Running": True}},
        "Config": {{"Labels": {{"com.docker.compose.project": "worker", "com.docker.compose.service": "scout",
            "io.signal-scout.mission-run": "owned"}}}}}}]))
elif command == "attach":
    if ident == "a" * 64 and not {blocked_input!r}:
        assert json.load(sys.stdin) == {{"text": "Read a page."}}
    Path("ready-" + ident).write_text(str(os.getppid()))
    wait_until(Path("stop-" + ident).exists, timeout={seconds + 2 * cleanup_grace})
elif command in ("stop", "rm"):
    Path(command + "-" + ident).touch()
else:
    raise AssertionError(sys.argv)
""")
    docker.chmod(0o700)
    owned, peer = "a" * 64, "b" * 64
    supervisor = multiprocessing.get_context("spawn").Process(target=_supervise_trial, args=(request, out, seconds))
    ready = tmp_path / f"ready-{owned}"
    with adopt_tmux_orphans(), subprocess.Popen([docker, "attach", peer], cwd=tmp_path) as sibling:
        earliest_expiry = time.monotonic() + seconds
        supervisor.start()
        try:
            wait_until((tmp_path / f"ready-{peer}").exists)
            wait_until(lambda: ready.exists() and ready.stat().st_size, timeout=seconds, what="owned mission attach")
            receipt = (out / "receipt.json").read_bytes()
            supervisor.kill()
            supervisor.join(timeout=5)
            assert supervisor.exitcode == -signal.SIGKILL
            remaining = max(0, earliest_expiry - time.monotonic())
            wait_until((tmp_path / f"stop-{owned}").exists, timeout=remaining + cleanup_grace, what="trial cancellation")
            assert time.monotonic() >= earliest_expiry
            assert sibling.poll() is None
            assert not (tmp_path / f"stop-{peer}").exists()
        finally:
            (tmp_path / f"stop-{peer}").touch()
            if supervisor.is_alive():
                supervisor.kill()
                supervisor.join(timeout=5)
            if ready.exists():
                pid = int(ready.read_text())
                (tmp_path / f"stop-{owned}").touch()
                wait_until(lambda: pid_gone(pid), what="launcher exit")
                _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 124
    assert (tmp_path / f"rm-{owned}").exists() and (tmp_path / "browser-closed").exists()
    assert not (tmp_path / f"rm-{peer}").exists()
    assert (out / "receipt.json").read_bytes() == receipt
    summary = trial.analyze(out)
    assert (summary["exit_code"], summary["cancellation"], summary["cleanup"]) == (None, None, "unknown")


def test_IM_002_launcher_expiry_retains_its_actual_exit(
    trial: ModuleType, mission: tuple[Path, Path, Path], tmp_path: Path,
) -> None:
    environment, request, out = mission
    (tmp_path / "docker/signal-scout/mission_run.py").write_text("raise SystemExit(124)")
    assert trial.run(environment, request, out, 10) == 124
    summary = trial.analyze(out)
    assert (summary["exit_code"], summary["cancellation"], summary["cleanup"]) == (124, "timeout", "verified")
