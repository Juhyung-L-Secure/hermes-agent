"""Drive a real Scout launcher and isolated browser through offline Discord interactions."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest
from discord_control import ScoutClient

from tests.signal_scout.reporting.test_discord_control import SETTINGS, OfflineDiscord
from tests.signal_scout.reporting.test_reporting_integration import _assert_discord, _saved
from tests.signal_scout.support.mission import assert_clean, helper_state
from tests.waiting import async_wait_until

if TYPE_CHECKING:
    from discord_session import View

    from tests.signal_scout.support.mission import CliStack


def _diagnostics(console: str) -> list[str]:
    return [line.replace(SETTINGS.token, "[redacted]") for line in console.splitlines()
            if "Scout Discord " in line or line.startswith(("Scout native conversation ", "Scout mission "))]


async def _board(peer: OfflineDiscord, description: str) -> bytes:
    while True:
        payload, image = await peer.board()
        if payload["attachments"][0]["description"] == description:
            assert image is not None
            assert image.startswith(b"\x89PNG\r\n\x1a\n")
            return image


@pytest.mark.asyncio
async def test_MI_042_MI_043_MI_044_RP_030_RP_039_RP_040_RP_041_RP_042_change_then_stop(
    cli_stack: CliStack, cli_images: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """RP_043 RP_044"""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    stack, _, counts, _ = cli_stack
    environment = replace(stack.environment, compose_files=(*stack.browser_compose_files, cli_images),
                          config_path=stack.browser_config_path)
    helpers = helper_state(stack)
    effects = counts().get("cli-effects", 0)
    revised = "Inspect the source button and report its label."
    async with ScoutClient(environment, SETTINGS, 22) as client:
        peer = OfflineDiscord(monkeypatch, client)
        owner = client.controller
        views = []
        notify = owner._notify

        def observe(view: View) -> None:
            views.append(view)
            notify(view)

        monkeypatch.setattr(owner, "_notify", observe)
        await client.setup_hook()
        await client.on_ready()
        await _board(peer, "Idle · No tasks")
        assert await peer.command("start", "CLI fixture control") == "Starting Scout."
        await async_wait_until(lambda: owner.view.tasks or not owner.view.active, timeout=180,
                               what="Scout's first task list")
        assert [task["status"] for task in owner.view.tasks] == [
            "completed", "in_progress", "pending", "cancelled"], views
        first_run = owner.view.run
        active = await _board(peer, "Running · 1 of 4 done")
        assert "Running · 1 of 4 done" in await peer.command("status")
        assert await peer.submit(await peer.click("Change"), revised) == "Goal change queued."
        await async_wait_until(lambda: not owner.view.active, timeout=180, what="revised mission cleanup")
        assert owner.view.phase == "completed" and owner.view.goal == revised, views
        assert any(v.pending and v.goal == "CLI fixture control" for v in views)
        assert any(v.revision == 1 and not v.pending and v.goal == revised and v.tasks for v in views)
        assert any(v.phase == "reviewing" and not v.tasks for v in views)
        assert active != await _board(peer, "Completed · No tasks")
        assert_clean(stack)
        assert counts().get("cli-effects", 0) == effects + 1
        first = capfd.readouterr()
        first_post_count = len(_saved(stack, cli_images)[1])

        views.clear()
        assert await peer.command("start", "CLI fixture cancel") == "Starting Scout."
        second_run = owner.view.run
        assert second_run != first_run
        assert owner.stop(run=first_run) == "Cannot stop this mission. Check Scout status."
        output = errors = ""

        def researching() -> bool:
            nonlocal output, errors
            captured = capfd.readouterr()
            output += captured.out
            errors += captured.err
            return not owner.view.active or (
                owner.view.phase == "running" and "Scout model working (step 1)." in errors)

        await async_wait_until(researching, timeout=180, interval=0.1, what="second research request")
        assert owner.view.phase == "running", (views, _diagnostics(errors))
        await _board(peer, "Running · No tasks yet")
        assert await peer.click("Stop") == "Stopping Scout."
        await async_wait_until(lambda: not owner.view.active, timeout=120, what="cancelled mission cleanup")
        assert [v.phase for v in views] == ["starting", "running", "stopping", "cancelled"]
        await _board(peer, "Cancelled · No tasks")
        assert peer.routes.count(("POST", "/channels/22/messages")) == 1
        assert set(peer.routes[4:]) == {("PATCH", "/channels/22/messages/77")}
        assert_clean(stack)
        assert helper_state(stack) == helpers

    second = capfd.readouterr()
    first_console = first.out + first.err
    second_console = output + second.out + errors + second.err
    launches = {"completed": _diagnostics(first_console), "cancelled": _diagnostics(second_console)}
    saved, posts = _saved(stack, cli_images)
    assert len(saved) == 2, launches
    reports = {json.loads(files["report.json"])["outcome"]: files for files in saved.values()}
    completed, cancelled = reports["completed"], reports["cancelled"]
    result = json.loads(completed["report.json"])
    assert result["goal"] == "CLI fixture control" and result["effective_goal"] == revised
    assert result["findings"] == "The button says Inspect source."
    assert result["dashboard"]["completion_review"]["decisions"] == ["complete"]
    assert result["dashboard"]["tasks"] == []
    assert "Goal: CLI fixture control" in completed["report.md"]
    assert f"Effective goal: {revised}" in completed["report.md"]
    assert json.loads(cancelled["report.json"])["goal"] == "CLI fixture cancel"
    deliveries = {"completed": first_post_count, "cancelled": len(posts) - first_post_count}
    assert deliveries == {"completed": 1, "cancelled": 1}, launches
    _assert_discord(posts[:1], completed, "completed", first_console, channel="11")
    _assert_discord(posts[1:], cancelled, "cancelled", second_console, channel="11")

    root = tmp_path / "signal-scout/mission-reviews" / environment.project
    assert set(saved) == {first_run, second_run} == {p.name for p in root.iterdir()}
    for identifier, outcome in ((first_run, "completed"), (second_run, "cancelled")):
        folder = root / identifier
        receipt = json.loads((folder / "receipt.json").read_bytes())
        assert (receipt["state"], receipt["outcome"], receipt["cleanup"]) == ("complete", outcome, "succeeded")
        assert receipt["images"]["scout"].startswith("sha256:") and receipt["images"]["browser"].startswith("sha256:")
        assert receipt["settings"]["browser_mode"] == "headless"
        assert receipt["hashes"] == {name: hashlib.sha256((folder / name).read_bytes()).hexdigest()
                                     for name in ("events.jsonl", "summary.json")}
        assert all(SETTINGS.token.encode() not in path.read_bytes() for path in folder.iterdir())
        lines = (folder / "events.jsonl").read_text()
        assert lines == saved[identifier]["events.jsonl"]
        events = [json.loads(line) for line in lines.splitlines()]
        assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
        assert events[-1]["kind"] == "end" and events[-1]["outcome"] == outcome
        assert {event["mission_id"] for event in events} == {identifier}
        assert [event["goal_revision"] for event in events if event["kind"] == "goal_applied"] == (
            [0, 1] if identifier == first_run else [0])
    summary = json.loads((root / first_run / "summary.json").read_bytes())
    assert (summary["goal"], summary["effective_goal"], summary["goal_revision"]) == ("CLI fixture control", revised, 1)
    assert summary["findings"] == result["findings"]
    reader = Path(__file__).resolve().parents[3] / ".agents/skills/improve-scout/scripts/archive.py"
    output = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-I", str(reader), "latest", "--project", environment.project],
        capture_output=True, check=True, timeout=10,
    )
    latest = json.loads(output.stdout)
    assert (latest["mission_id"], latest["outcome"], latest["review"]) == (second_run, "cancelled", None)
