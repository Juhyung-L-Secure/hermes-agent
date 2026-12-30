from __future__ import annotations

import hashlib
import importlib.util
import json
import signal
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, BinaryIO
from unittest.mock import Mock, call

import pytest

if TYPE_CHECKING:
    from tests.signal_scout.support.model import JsonObject

SCRIPT = Path(__file__).resolve().parents[2] / ".agents/skills/improve-scout/scripts/trial.py"
MISSION = "a" * 32
REPORT = f"Scout reports /var/lib/scout/signal-scout/missions/{MISSION}\n"
SECRET = "private_canary"
REVIEW_LIMIT = "Completion review correction limit reached."
NO_PROGRESS = "No new evidence or correction after completion review."
EXCERPT = REVIEW_LIMIT + " Unresolved goal excerpt "


@pytest.fixture(scope="module")
def trial() -> ModuleType:
    spec = importlib.util.spec_from_file_location("improve_scout_trial", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_saved_report_leaves_missing_exit_and_unanswered_screenshot_unknown(tmp_path: Path) -> None:
    """IM_005 keeps the foreground analyzer independent of Discord receipts."""
    (tmp_path / "request.txt").write_text(SECRET + "\n")
    (tmp_path / "report.json").write_text(json.dumps({
        "mission_id": MISSION, "goal": SECRET, "outcome": "completed",
        "findings": SECRET, "stop_reason": SECRET,
        "dashboard": {
            "operational_health": {"model_calls": 3, "retries": 1, "technical_errors": 1},
            "token_usage": {
                "interval": {"reported_tokens": 7, "status": "reported"},
                "mission": {"reported_tokens": 41, "status": "partial"},
            },
            "current_page": {"url": f"https://example.test/{SECRET}"},
            "blockers": [{"origin": "researcher", "message": SECRET}],
            "tasks": [{"status": "pending", "content": SECRET}],
        },
    }))
    (tmp_path / "mission.stderr").write_text(
        REPORT + "Scout model working (step 2).\n"
        f'Scout action proposed navigate. Activity "{SECRET}".\n'
        f"Scout browser result navigate success. {SECRET}\n"
        "Scout mission completed.\n"
    )
    (tmp_path / "observation-timeouts.log").write_text(
        "2026-01-02 00:00:01,000 Browser command send id=7 method=Page.captureScreenshot\n"
        "2026-01-02 00:01:01,000 scout-browser-request' timed out after 60.0s\n"
    )

    process = subprocess.run([sys.executable, "-I", SCRIPT, "analyze", tmp_path],
                             capture_output=True, text=True, check=True)
    result = json.loads(process.stdout)
    assert SECRET not in process.stdout + process.stderr
    assert (result["outcome"], result["exit_code"], result["cleanup"]) == ("completed", None, "unknown")
    assert (result["trial_elapsed_seconds"], result["cancellation"]) == (None, None)
    assert result["health"]["model_calls"] == 3
    assert result["usage"] == {"reported_tokens": 41, "status": "partial"}
    actions = [e for e in result["events"] if e["kind"] in {"proposal", "result"}]
    assert [(e["kind"], e["line"], e["step"], e["action"]) for e in actions] == [
        ("proposal", 3, 2, "navigate"), ("result", 4, 2, "navigate"),
    ]
    assert actions[1]["status"] == "success"
    send, timeout = result["excerpts"]
    assert (send["method"], send["status"]) == ("Page.captureScreenshot", "send")
    assert (timeout["kind"], timeout["timeout_seconds"]) == ("timeout", 60)


def test_screenshot_reply_precedes_renderer_loss_and_failed_frame_reads(
    trial: ModuleType, tmp_path: Path
) -> None:
    detached = ("ERROR scout_runtime.browser._cdp Browser control event method=Inspector.detached "
                "session=x target=None reason=Render process gone. status=None\n")
    failed = ("ERROR scout_runtime.browser._cdp Browser command failed id=8 method=Page.getFrameTree "
              "session=x timeout_seconds=60 elapsed_ms=60001 response_received=False "
              f"wait_state=command_response protocol_code=None protocol_message={SECRET}\n")
    (tmp_path / "browser-evidence.log").write_text(
        "INFO scout_runtime.browser._cdp Browser command reply id=7 method=Page.captureScreenshot "
        "session=x elapsed_ms=21 response_received=True\n" + detached + failed
        + failed.replace("Page.getFrameTree", "Page.createIsolatedWorld")
    )
    (tmp_path / "mission.stderr").write_text(
        'Scout action proposed navigate. Activity "".\n' + detached + failed +
        "Scout browser result navigate incomplete. Browser command reply deadline reached.\n"
    )
    (tmp_path / "mission.exit").write_text("1\n")

    result = trial.analyze(tmp_path)
    assert result["exit_code"] == 1
    assert SECRET not in json.dumps(result)
    assert [(e["file"], e["line"], e["kind"]) for e in result["events"]] == [
        ("mission.stderr", 1, "proposal"), ("mission.stderr", 2, "detached"),
        ("mission.stderr", 3, "cdp"), ("mission.stderr", 4, "result"),
    ]
    assert result["events"][-1]["status"] == "incomplete"
    reply, loss, *reads = result["excerpts"]
    assert (reply["method"], reply["status"], reply["elapsed_ms"]) == ("Page.captureScreenshot", "reply", 21)
    assert (loss["method"], loss["reason"]) == ("Inspector.detached", "render_process_gone")
    assert [(e["line"], e["method"], e["status"], e["response_received"]) for e in reads] == [
        (3, "Page.getFrameTree", "failed", False), (4, "Page.createIsolatedWorld", "failed", False),
    ]


def test_IM_004_analyze_separates_blocker_and_browser_results(trial: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "mission.stderr").write_text(
        'Scout action proposed scout_report_blocker. Activity "".\n'
        f"INFO tools {SECRET}\n"
        "Scout browser result None success. \n"
        "Scout action proposed click.\n"
        "Scout browser result click success.\n"
        "Scout action proposed scout_report_blocker.\n"
        "Scout blocker result success.\n"
        f"Scout browser result click rejected. {SECRET}\n"
        "Scout browser result mouse_click_xy incomplete.\n"
        "Scout browser result None success.\n"
        "Scout action proposed scout_report_blocker.\n"
        "Scout model working (step 2).\n"
        "Scout browser result None success.\n"
        f"Scout browser result {SECRET} success.\n"
    )
    result = trial.analyze(tmp_path)
    assert result["browser_results"] == {"success": 1, "rejected": 1, "incomplete": 1}
    assert [(e["line"], e["status"]) for e in result["events"] if e["kind"] == "blocker_result"] == [
        (3, "success"), (7, "success"),
    ]
    assert [e["line"] for e in result["events"] if e["kind"] == "unknown_result"] == [10, 13, 14]
    assert SECRET not in json.dumps(result)


def test_bad_evidence_preserves_unresolved_proposal(trial: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "mission.stderr").write_text(
        'Scout action proposed click. Activity "Continue".\n'
        "page says Scout mission timed out.\n"
        "Scout mission timed out.\n"
    )
    (tmp_path / "report.json").write_text('{"outcome":"completed"')
    (tmp_path / "mission.exit").write_text("unknown")
    (tmp_path / "receipt.json").write_text('{"cleanup_checks":{"no_new_scout_or_browser":true}}')

    result = trial.analyze(tmp_path)
    assert (result["outcome"], result["exit_code"], result["cleanup"]) == ("unknown", None, "unknown")
    assert result["cancellation"] is None
    assert result["usage"] == {"reported_tokens": None, "status": "unavailable"}
    assert result["events"] == [
        {"file": "mission.stderr", "line": 1, "kind": "proposal", "action": "click"},
        {"file": "mission.stderr", "line": 3, "kind": "launcher", "status": "timeout"},
    ]


@pytest.mark.parametrize("elapsed", [True, -1, float("inf"), float("nan"), "184"])
def test_invalid_receipt_time_and_free_text_stay_private(
    trial: ModuleType, tmp_path: Path, elapsed: bool | float | int | str
) -> None:
    (tmp_path / "receipt.json").write_text(json.dumps({"elapsed_seconds": elapsed, "cancellation": SECRET}))
    result = trial.analyze(tmp_path)
    assert (result["trial_elapsed_seconds"], result["cancellation"]) == (None, None)
    assert SECRET not in json.dumps(result)


def test_legacy_receipt_keeps_timeout_without_report(trial: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "receipt.json").write_text('{"elapsed_seconds":184,"cancellation":"timeout"}')
    result = trial.analyze(tmp_path)
    assert (result["elapsed_seconds"], result["trial_elapsed_seconds"], result["cancellation"]) == (None, 184, "timeout")


@pytest.fixture
def saved_trial(tmp_path: Path) -> JsonObject:
    (tmp_path / "mission.stderr").write_text(REPORT)
    (tmp_path / "request.txt").write_text(SECRET)
    (tmp_path / "mission.exit").write_text("130\n")
    (tmp_path / "report.json").write_text(json.dumps({
        "mission_id": MISSION, "goal": SECRET, "outcome": "cancelled",
        "started_at": "2026-11-12T00:00:00", "finished_at": "2026-11-12T00:02:30",
    }))
    return {
        "mission_id": MISSION, "request_sha256": hashlib.sha256(SECRET.encode()).hexdigest(),
        "exit_code": 130, "elapsed_seconds": 184.5, "cancellation": "interrupt", "git_head": "c" * 40,
        "cleanup_checks": {
            "no_new_scout_or_browser": True, "helper_running_state_restored": True, "original_volumes_retained": True,
        },
    }


def test_trial_and_report_keep_their_own_durations(
    trial: ModuleType, tmp_path: Path, saved_trial: JsonObject
) -> None:
    (tmp_path / "receipt.json").write_text(json.dumps(saved_trial))
    result = trial.analyze(tmp_path)
    assert (result["elapsed_seconds"], result["trial_elapsed_seconds"]) == (150, 184.5)
    assert (result["cancellation"], result["cleanup"]) == ("interrupt", "verified")
    assert result["provenance"]["git_head"] == "c" * 40
    assert MISSION not in json.dumps(result)


def test_IM_004_analyze_identifies_model_timeout_phases_without_retry_or_receipt_inference(
    trial: ModuleType, tmp_path: Path, saved_trial: JsonObject
) -> None:
    warning = "WARNING agent.chat_completion_helpers "
    prefix = f"2026-01-02 00:00:01,000 {warning}Codex stream produced "
    first = f"no parsed stream event within TTFB cutoff (121s > 120s, model={SECRET}).\n"
    stale = (f"Non-streaming API call stale for 31s (threshold 30s). model={SECRET} "
             "context=~37,116 tokens. Killing connection.\n")
    (tmp_path / "receipt.json").write_text(json.dumps(saved_trial))
    (tmp_path / "mission.stderr").write_text(
        REPORT + "Scout model working (step 3).\n"
        f"{prefix}{first}"
        f"{prefix}lifecycle events but no substantive model progress for 301s "
        f"(threshold 300s, model={SECRET}, context=~37,116 tokens). Reconnecting.\n"
        f"{prefix}no SSE events for 90s after model progress began (threshold 90s, model={SECRET}).\n"
        f"2026-01-02 00:00:32,000 {warning}{stale}"
        f"{warning}Inline non-streaming API call stale for 46s (threshold 45s). model={SECRET}\n"
        f"WARNING other {stale}"
        f"page text {warning}{stale}"
        "scout-browser-request' timed out after 60.0s\n"
        f"{prefix}no SSE events for 90s after the first parsed event (threshold 90s, model={SECRET}).\n"
        f"WARNING other Codex stream produced {first}"
        f"page text {prefix}{first}"
    )
    result = trial.analyze(tmp_path)
    assert [(e["line"], e["step"], e["phase"], e["timeout_seconds"])
            for e in result["events"] if e["kind"] == "model_timeout"] == [
        (3, 3, "first_event", 120), (4, 3, "first_progress", 300), (5, 3, "after_progress", 90),
        (6, 3, "unknown", 30), (7, 3, "unknown", 45),
    ]
    assert [(e["line"], e["timeout_seconds"]) for e in result["events"] if e["kind"] == "timeout"] == [(10, 60)]
    assert (result["health"], result["cancellation"], result["cleanup"]) == ({}, "interrupt", "verified")
    assert SECRET not in json.dumps(result)


@pytest.mark.parametrize("conflict, request_text", [
    ({"request_sha256": "1" * 64}, SECRET),
    ({"exit_code": 0}, SECRET),
    ({"mission_id": "b" * 32}, SECRET),
    ({"request_sha256": "1" * 64}, SECRET + "\n"),
])
def test_foreign_receipt_leaves_matched_report_and_exit_intact(
    trial: ModuleType, tmp_path: Path, saved_trial: JsonObject, conflict: dict[str, int] | dict[str, str],
    request_text: str,
) -> None:
    (tmp_path / "request.txt").write_text(request_text)
    (tmp_path / "receipt.json").write_text(json.dumps({**saved_trial, **conflict}))
    result = trial.analyze(tmp_path)
    assert (result["outcome"], result["elapsed_seconds"], result["exit_code"]) == ("cancelled", 150, 130)
    assert (result["cleanup"], result["provenance"]["git_head"]) == ("unknown", None)
    assert (result["trial_elapsed_seconds"], result["cancellation"]) == (None, None)
    assert "unmatched_receipt" in result["gaps"]


@pytest.mark.parametrize("markers", ["page says " + REPORT, REPORT + REPORT.replace(MISSION, "b" * 32)])
def test_untrusted_or_ambiguous_report_markers_cannot_select_a_volume(
    trial: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markers: str
) -> None:
    (tmp_path / "mission.stderr").write_text(markers)
    reader = Mock(side_effect=AssertionError("Unsafe report selection"))
    monkeypatch.setattr(subprocess, "run", reader)
    with pytest.raises(ValueError):
        trial.collect_report(Mock(), {"images": {"scout": "worker-image"}}, tmp_path, SECRET)


@pytest.mark.parametrize("mission, goal", [("b" * 32, SECRET), (MISSION, "another question")])
def test_foreign_report_cannot_supply_an_outcome(
    trial: ModuleType, tmp_path: Path, mission: str, goal: str
) -> None:
    (tmp_path / "mission.stderr").write_text(REPORT)
    (tmp_path / "request.txt").write_text(SECRET)
    (tmp_path / "report.json").write_text(json.dumps({
        "mission_id": mission, "goal": goal, "outcome": "completed",
    }))
    (tmp_path / "mission.exit").write_text("0")

    result = trial.analyze(tmp_path)
    assert (result["outcome"], result["exit_code"]) == ("unknown", 0)


def test_IM_005_trial_collector_matches_marker_and_original_request(
    trial: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "mission.stderr").write_text(REPORT)
    image = "sha256:" + "d" * 64
    worker = object()
    receipt = {"images": {"scout": image}}
    collector = Mock()
    monkeypatch.setitem(sys.modules, "mission_archive", SimpleNamespace(collect_files=collector))
    for files in (
        {},
        {"report.json": json.dumps({"mission_id": "b" * 32, "goal": SECRET}).encode()},
        {"report.json": json.dumps({"mission_id": MISSION, "goal": "another request"}).encode()},
    ):
        collector.return_value = files
        with pytest.raises(ValueError):
            trial.collect_report(worker, receipt, tmp_path, SECRET)
        assert not (tmp_path / "report.json").exists()
    report = json.dumps({"mission_id": MISSION, "goal": SECRET, "outcome": "completed"}).encode()
    collector.return_value = {"report.json": report, "events.jsonl": b"not part of the trial"}
    trial.collect_report(worker, receipt, tmp_path, SECRET)
    collector.assert_called_with(worker, image, MISSION)
    assert (tmp_path / "report.json").read_bytes() == report
    assert not (tmp_path / "events.jsonl").exists()


@pytest.mark.parametrize("leftover, volumes, cleanup", [
    ([], ["auth"], "verified"),
    ([{"service": "browser", "running": False}], ["auth"], "failed"),
    ([{"service": "proxy", "running": True}], ["auth"], "failed"),
    ([], [], "failed"),
])
def test_timeout_keeps_launcher_exit_and_checks_cleanup(
    trial: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leftover: list[JsonObject],
    volumes: list[str], cleanup: str,
) -> None:
    env = SimpleNamespace(source_root=tmp_path, path=tmp_path / "env.json", config_path=tmp_path / "config",
                          test_lock=tmp_path / "lock", worker_id="worker", project="worker")
    env.config_path.write_text(json.dumps({
        "browser": {"mode": "headless"}, "model": {"default": "fixture", "provider": "offline"},
    }))
    request_file = tmp_path / "question"
    request = f"--topic {SECRET}"
    request_file.write_text(request)
    out = tmp_path / "trial"
    verify = Mock()
    verify.doctor.return_value = {"images": {"scout": "worker-image"}, "containers": []}
    verify.provenance.return_value = {}
    verify.lifecycle.settings.parse_settings = json.loads
    verify.volumes.side_effect = [["auth"], volumes]
    verify.inventory.return_value = leftover
    monkeypatch.setattr(trial, "load_runtime", lambda path: (verify, env, lambda *a, **kw: nullcontext()))
    child = Mock()
    child.wait.side_effect = [subprocess.TimeoutExpired("mission", 30), 130]

    def start_mission(*args: object, stderr: BinaryIO, **kwargs: object) -> Mock:
        stderr.write(REPORT.encode())
        return child

    start = Mock(side_effect=start_mission)
    monkeypatch.setattr(subprocess, "Popen", start)
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired("report", 60)))

    assert trial.run(env.path, request_file, out, 30) == 124
    assert start.call_count == 1
    argv = start.call_args.args[0]
    assert Path(argv[1]) == env.source_root / "docker/signal-scout/mission_run.py"
    assert argv[argv.index("--environment") + 1] == str(env.path)
    assert "--verbose" in argv
    assert argv[-2:] == ["--", request]
    timeout = child.wait.call_args_list[0].kwargs["timeout"]
    assert 0 < timeout <= 30
    child.assert_has_calls([call.wait(timeout=timeout), call.send_signal(signal.SIGINT), call.wait()])
    result = trial.analyze(out)
    assert (result["exit_code"], result["cleanup"]) == (130, cleanup)
    assert json.loads((out / "receipt.json").read_text())["mission_id"] == MISSION
    assert result["cancellation"] == "timeout"
    assert MISSION not in json.dumps(result)
    assert out.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("bad", [
    {"decisions": [SECRET]}, {"decisions": []}, {"decisions": ["partial", "complete"]},
    {"extra_rounds": True}, {"limit": -1}, {"extra_rounds": 3}, {"limit": SECRET},
])
def test_IM_004_analyze_exposes_only_valid_review_summary(
    trial: ModuleType, tmp_path: Path, saved_trial: JsonObject, bad: JsonObject
) -> None:
    path = tmp_path / "report.json"
    report = json.loads(path.read_text())
    original = trial.analyze(tmp_path)
    assert original["outcome"] == "cancelled"
    assert original.get("completion_review") is None
    assert "completion_review" not in original["gaps"]
    summary = {"decisions": ["continue", "partial"], "extra_rounds": 1, "limit": 2}
    review = {**summary, "body": SECRET, "feedback": SECRET}
    report["dashboard"] = {"completion_review": review}
    path.write_text(json.dumps(report))
    valid = trial.analyze(tmp_path)
    assert valid["completion_review"] == summary
    assert SECRET not in json.dumps(valid)
    review.update(bad)
    path.write_text(json.dumps(report))
    invalid = trial.analyze(tmp_path)
    assert invalid["completion_review"] is None
    assert "completion_review" in invalid["gaps"]
    assert SECRET not in json.dumps(invalid)


@pytest.mark.parametrize("reason, category, outcome, decisions, rounds", [
    ("Research completed.", "completed", "completed", ["complete"], 0),
    (REVIEW_LIMIT, "completion_review_limit", "incomplete", ["continue"] * 3, 2),
    (EXCERPT + r'"Compare \"private_canary\"\nwith é\\x".',
     "completion_review_limit", "incomplete", ["continue"] * 3, 2),
    (NO_PROGRESS, "completion_review_no_progress", "incomplete", ["continue"] * 2, 1),
    (NO_PROGRESS + ' Unresolved goal excerpt "private_canary".',
     "completion_review_no_progress", "incomplete", ["continue"] * 2, 1),
])
def test_IM_004_analyze_preserves_correction_limit_and_rounds(
    tmp_path: Path, reason: str, category: str, outcome: str, decisions: list[str], rounds: int
) -> None:
    goal = f'Compare "{SECRET}"\nwith é\\x'
    review = {"decisions": decisions, "extra_rounds": rounds, "limit": 2}
    (tmp_path / "mission.stderr").write_text(REPORT)
    (tmp_path / "request.txt").write_text(goal)
    (tmp_path / "report.json").write_text(json.dumps({
        "mission_id": MISSION, "goal": goal, "outcome": outcome, "stop_reason": reason,
        "dashboard": {"completion_review": review},
    }))

    process = subprocess.run([sys.executable, "-I", SCRIPT, "analyze", tmp_path],
                             capture_output=True, text=True, check=True)
    result = json.loads(process.stdout)
    assert result["stop_reason"] == category
    assert result["outcome"] == outcome
    assert result["completion_review"] == review
    assert SECRET not in process.stdout + process.stderr


@pytest.mark.parametrize("reason", [
    SECRET, [REVIEW_LIMIT], REVIEW_LIMIT + " More text.", EXCERPT + "false.",
    EXCERPT + '"".', EXCERPT + r'"bad\q".', EXCERPT + '"missing period"',
    EXCERPT + '"one" "two".', 'Research completed. Unresolved goal excerpt "private_canary".',
    NO_PROGRESS + " " + SECRET, NO_PROGRESS + ' Unresolved goal excerpt "private_canary". Extra.',
])
def test_IM_004_analyze_keeps_other_stop_reasons_private(
    trial: ModuleType, tmp_path: Path, saved_trial: JsonObject, reason: object
) -> None:
    path = tmp_path / "report.json"
    report = json.loads(path.read_text())
    report["stop_reason"] = reason
    path.write_text(json.dumps(report))
    result = trial.analyze(tmp_path)
    assert result["stop_reason"] == "unknown"
    assert SECRET not in json.dumps(result)
