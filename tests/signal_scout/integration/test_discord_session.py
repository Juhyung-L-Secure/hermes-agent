"""Exercise launcher ownership and the private socket without Discord or Docker."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import re
import stat
import sys
from collections.abc import AsyncIterator
from multiprocessing.connection import Connection
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, TypeAlias, cast
from unittest.mock import Mock, patch

import pytest
import pytest_asyncio

from tests.waiting import async_wait_until

if TYPE_CHECKING:
    from discord_session import Controller, View
    from environment import ScoutEnvironment
    from mission_run import ControlSocket, DiscordSettings
    from scout_runtime.hermes import Task
    from scout_runtime.mission import MissionRequest

    DiscordSession: TypeAlias = tuple[Controller, Connection, list[View]]

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "docker/signal-scout"))
import discord_session
import mission_run


pytestmark = pytest.mark.platforms("posix")
SETTINGS = mission_run.DiscordSettings("offline-test-token", "123456789")
TASK: Task = {"id": "read", "content": "Read the timetable.", "status": "in_progress"}


def _offline_launcher(pipe: Connection, settings: DiscordSettings, goal: str, control: ControlSocket) -> None:
    class OfflineMission:
        def __init__(self, request: MissionRequest, *, environment: Connection) -> None:
            self.goal = request.text
            self.pipe = environment

        def run(self, *, discord: DiscordSettings, control: ControlSocket) -> int:
            self.pipe.send((self.goal, discord.channel, control, os.getpid()))
            try:
                return self.pipe.recv()
            except KeyboardInterrupt:
                self.pipe.send("cleaning")
                self.pipe.recv()
                return 130

    with patch.object(discord_session, "MissionRun", OfflineMission):
        discord_session._launch(cast("ScoutEnvironment", pipe), settings, goal, control)


@pytest_asyncio.fixture
async def session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[DiscordSession]:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(discord_session, "_launch", _offline_launcher)
    peer, launcher = multiprocessing.Pipe()
    monkeypatch.setattr(launcher, "project", "offline", raising=False)
    views = []
    # The offline launcher passes the pipe through the environment argument.
    controller = discord_session.Controller(cast("ScoutEnvironment", launcher), SETTINGS, views.append)
    try:
        yield controller, peer, views
    finally:
        if controller.view.active:
            controller.stop(run=controller.view.run)
            peer.send(130)
        await asyncio.wait_for(controller.close(), timeout=10)
        launcher.close()
        peer.close()


async def _receive(peer: Connection) -> tuple[str, str, ControlSocket, int] | str:
    await async_wait_until(peer.poll, what="launcher handshake or cancellation")
    return peer.recv()


async def _start(controller: Controller, peer: Connection) -> ControlSocket:
    assert controller.start("Read the timetable", run=controller.view.run) == "Starting Scout."
    assert controller.view.phase == "starting"
    started = await _receive(peer)
    assert isinstance(started, tuple)
    goal, channel, control, pid = started
    assert (goal, channel) == ("Read the timetable", "123456789")
    assert control.mission_id == controller.view.run != control.nonce
    assert os.getsid(pid) == pid
    return control


def _write(writer: asyncio.StreamWriter, **event: object) -> None:
    writer.write(json.dumps(event, ensure_ascii=False).encode() + b"\n")


async def _connect(control: ControlSocket) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_unix_connection(control.directory / "control.sock")
    _write(writer, hello=control.nonce)
    _write(writer, phase="running")
    return reader, writer


@pytest.mark.asyncio
async def test_MI_042_MI_043_stop_before_startup_and_shutdown_do_not_launch(session: DiscordSession) -> None:
    controller, peer, views = session
    assert controller.view == discord_session.View()
    assert controller.start(" \n", run="") == "Enter a research request."
    assert controller.start("\ud800", run="") == "Enter a research request."
    assert controller.start("First", run="") == "Starting Scout."
    run = controller.view.run
    assert controller.stop(run=run) == "Stopping Scout."
    assert controller.start("Second", run=run) == "Cannot start a mission. Check Scout status."
    await controller.close()
    assert [view.phase for view in views] == ["starting", "stopping", "cancelled"]
    assert controller.start("Third", run=run) == "Cannot start a mission. Check Scout status."
    assert not peer.poll()


@pytest.mark.asyncio
async def test_RP_044_early_stop_records_cancellation_without_a_child(
    session: DiscordSession, tmp_path: Path,
) -> None:
    controller, peer, _ = session
    assert controller.start("First", run="") == "Starting Scout."
    run = controller.view.run
    assert controller.stop(run=run) == "Stopping Scout."
    await controller.close()
    directory = tmp_path / "signal-scout/mission-reviews/offline" / run
    receipt = json.loads((directory / "receipt.json").read_bytes())
    assert receipt["mission_id"] == run
    assert receipt["state"] == "partial" and receipt["outcome"] == "cancelled"
    assert receipt["cleanup"] == "not_started" and receipt["cancellation"] == "requested"
    assert receipt["hashes"] == {} and receipt["finished_at"] >= receipt["started_at"]
    assert not peer.poll()


@pytest.mark.asyncio
async def test_MI_042_MI_043_RP_040_stop_waits_for_owned_cleanup_and_stale_controls_expire(
    session: DiscordSession,
) -> None:
    controller, peer, views = session
    first = await _start(controller, peer)
    run = controller.view.run
    assert re.fullmatch(r"[a-f0-9]{32}", first.nonce)
    assert run != first.nonce and 0 < len(run) <= 32
    path = first.directory / "control.sock"
    assert path.is_socket()
    assert [stat.S_IMODE(p.stat().st_mode) for p in (path.parent.parent, path.parent, path)] == [0o700, 0o711, 0o666]
    assert controller.change("too early", run=run, revision=0) == "Cannot change this mission. Check Scout status."
    assert controller.start("duplicate", run=run) == "Cannot start a mission. Check Scout status."
    assert controller.stop(run=run) == "Stopping Scout."
    assert await _receive(peer) == "cleaning"
    assert controller.stop(run=run) == "Cannot stop this mission. Check Scout status."
    assert controller.start("too early", run=run) == "Cannot start a mission. Check Scout status."
    assert controller.view.phase == "stopping"
    assert path.exists()
    peer.send(130)
    await async_wait_until(lambda: controller.view.phase == "cancelled")
    assert not first.directory.parent.exists()
    assert controller.start("stale modal", run="") == "Cannot start a mission. Check Scout status."
    second = await _start(controller, peer)
    assert controller.view.run != run and first.nonce != second.nonce
    reader, writer = await asyncio.open_unix_connection(second.directory / "control.sock")
    _write(writer, hello=first.nonce)
    _write(writer, phase="running")
    assert await asyncio.wait_for(reader.read(), timeout=5) == b""
    writer.close()
    assert controller.view.phase == "starting"
    _, writer = await _connect(second)
    await async_wait_until(lambda: controller.view.phase == "running")
    assert controller.stop(run=run) == "Cannot stop this mission. Check Scout status."
    assert controller.change("wrong mission", run=run, revision=0) == "Cannot change this mission. Check Scout status."
    closing = asyncio.create_task(controller.close())
    assert await _receive(peer) == "cleaning"
    assert not closing.done()
    _write(writer, phase="running")
    _write(writer, phase="cancelled")
    peer.send(130)
    await asyncio.wait_for(closing, timeout=5)
    writer.close()
    assert [view.phase for view in views] == [
        "starting", "stopping", "cancelled", "starting", "running", "stopping", "cancelled"]
    assert not second.directory.parent.exists()


@pytest.mark.asyncio
async def test_MI_043_MI_044_RP_041_changes_follow_acknowledgements_and_tasks_follow_revisions(
    session: DiscordSession,
) -> None:
    controller, peer, views = session
    control = await _start(controller, peer)
    reader, writer = await _connect(control)
    run = controller.view.run
    child = {"id": "day", "parent": "read", "content": "When?\n雪", "status": "completed"}
    _write(writer, revision=2, tasks=[TASK, child])
    _write(writer, revision=1, tasks=[])
    _write(writer, revision=2, tasks=[])
    _write(writer, phase="reviewing")
    await async_wait_until(lambda: controller.view.phase == "reviewing")
    assert controller.view.tasks == (TASK, child)
    assert controller.change(" \n", run=run, revision=0) == "Enter a revised research request."
    assert controller.change("\ud800", run=run, revision=0) == "Enter a revised research request."
    assert controller.change("Only Friday.\n雪", run=run, revision=0) == "Goal change queued."
    assert controller.change("too soon", run=run, revision=0) == "Cannot change this mission. Check Scout status."
    assert json.loads(await asyncio.wait_for(reader.readline(), timeout=5)) == {"goal": "Only Friday.\n雪", "change": 1}
    assert controller.view.pending and controller.view.goal == "Read the timetable"
    _write(writer, revision=3, tasks=[child])
    _write(writer, revision=4, tasks=[])
    _write(writer, applied=1)
    await async_wait_until(lambda: controller.view.revision == 1)
    assert controller.view == discord_session.View("running", "Only Friday.\n雪", run=run, revision=1)
    assert [view.tasks for view in views if view.tasks] == [(TASK, child)] * 3 + [(child,)]
    assert controller.change("stale", run=run, revision=0) == "Cannot change this mission. Check Scout status."
    assert controller.change("New goal", run=run, revision=1) == "Goal change queued."
    assert json.loads(await asyncio.wait_for(reader.readline(), timeout=5)) == {"goal": "New goal", "change": 2}
    _write(writer, rejected=2)
    _write(writer, phase="incomplete")
    assert await asyncio.wait_for(reader.read(), timeout=5) == b""
    writer.close()
    assert controller.view.active and controller.view.rejected and not controller.view.pending
    assert controller.view.phase == "finishing" and views[-1] == controller.view
    assert controller.change("late", run=run, revision=1) == "Cannot change this mission. Check Scout status."
    assert controller.start("late", run=run) == "Cannot start a mission. Check Scout status."
    assert controller.stop(run=run) == "Cannot stop this mission. Check Scout status."
    peer.send(1)
    await async_wait_until(lambda: not controller.view.active)
    assert controller.view == discord_session.View("incomplete", "Only Friday.\n雪", run=run, revision=1, rejected=True)


@pytest.mark.asyncio
async def test_MI_043_MI_044_RP_041_lost_stream_keeps_last_tasks_and_independent_stop(
    session: DiscordSession,
) -> None:
    controller, peer, _ = session
    control = await _start(controller, peer)
    reader, writer = await _connect(control)
    tasks = [dict(TASK, id=str(i), content="雪" * 4000) for i in range(256)]
    _write(writer, revision=1, tasks=tasks)
    await writer.drain()
    await async_wait_until(lambda: controller.view.tasks)
    run = controller.view.run
    assert controller.change("Unconfirmed", run=run, revision=0) == "Goal change queued."
    assert json.loads(await asyncio.wait_for(reader.readline(), timeout=5)) == {"goal": "Unconfirmed", "change": 1}
    writer.close()
    await async_wait_until(lambda: controller.view.phase == "disconnected")
    assert controller.view.tasks == tuple(tasks)
    assert controller.stop(run=run) == "Stopping Scout."
    assert await _receive(peer) == "cleaning"
    peer.send(130)
    await async_wait_until(lambda: controller.view.phase == "cancelled")
    assert controller.view.pending and controller.view.goal == "Read the timetable"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [
    b'{"phase":"completed","goal":"injected"}\n',
    b'{"revision":true,"tasks":[]}\n',
    b'{"revision":3,"tasks":[{"id":"x","content":"a","status":"unknown"}]}\n',
    b'{"revision":3,"tasks":[{"id":"x","content":"\\ud800","status":"pending"}]}\n',
    b'{"applied":1}\n',
    b'{"phase":"completed","phase":"running"}\n',
    b'{"phase":"\xff"}\n',
    b'{"phase":"completed"}',
])
async def test_MI_043_RP_041_bad_frames_cannot_complete_a_mission_or_grant_control(
    session: DiscordSession, invalid: bytes
) -> None:
    controller, peer, _ = session
    control = await _start(controller, peer)
    reader, writer = await _connect(control)
    _write(writer, revision=2, tasks=[TASK])
    writer.write(invalid)
    writer.write_eof()
    assert await asyncio.wait_for(reader.read(), timeout=5) == b""
    writer.close()
    run = controller.view.run
    assert controller.view == discord_session.View("disconnected", "Read the timetable", (TASK,), run)
    assert controller.change("new", run=run, revision=0) == "Cannot change this mission. Check Scout status."
    assert controller.start("new", run=run) == "Cannot start a mission. Check Scout status."
    peer.send(0)
    await async_wait_until(lambda: controller.view.phase == "completed")


@pytest.mark.asyncio
async def test_MI_043_failed_start_releases_socket_and_does_not_adopt_other_missions(
    session: DiscordSession,
) -> None:
    controller, peer, _ = session
    control = await _start(controller, peer)
    peer.send(1)
    await async_wait_until(lambda: controller.view.phase == "failed")
    assert not control.directory.parent.exists()
    assert controller.stop(run=controller.view.run) == "Cannot stop this mission. Check Scout status."


@pytest.mark.parametrize("controlled,failed_cleanup", [(False, False), (True, False), (True, True)])
def test_MI_043_RP_039_RP_040_only_controlled_scout_gets_private_socket_and_attach_nonce(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, controlled: bool, failed_cleanup: bool
) -> None:
    """RP_044"""
    browser = SimpleNamespace(
        run="owned", project="fixture", compose=["compose"], __enter__=lambda: None, scout_environment=dict,
        image_id="sha256:" + "f" * 64,
        config={"browser": {"mode": "headless"}, "agent": {"reasoning_effort": "low"},
                "model": {"default": "offline"}, "scout_mission": {"research_seconds": 100, "finalization_seconds": 10}})
    monkeypatch.setattr(mission_run, "BrowserRun", lambda *a, **kw: browser)
    monkeypatch.setattr(mission_run, "RecoveryServer", lambda _: SimpleNamespace(
        start=lambda: None, scout_options=lambda: ["--volume", "/private:/tmp/scout-recovery:ro"]))
    command, attach = Mock(), Mock()
    monkeypatch.setattr(mission_run, "checked", command)
    monkeypatch.setattr(mission_run.subprocess, "Popen", attach)
    attach.return_value.returncode = 0
    owner = mission_run.MissionRun(mission_run.MissionRequest("Read the timetable"))
    states = iter([True, False])
    monkeypatch.setattr(owner, "_scout", lambda *_: {
        "Id": "owned", "State": {"Running": next(states), "ExitCode": 0}, "Image": "sha256:" + "e" * 64,
        "Mounts": [{"Type": "volume", "Destination": "/var/lib/scout", "Name": "fixture_run-auth"}]})
    monkeypatch.setattr(owner, "close", Mock(side_effect=RuntimeError() if failed_cleanup else None))
    mount = tmp_path / "mount"
    mount.mkdir()
    control = mission_run.ControlSocket(mount, "a" * 32, "b" * 32) if controlled else None
    assert owner.run(discord=SETTINGS, control=control) == int(failed_cleanup)
    argv = command.call_args.args[0]
    assert [argv[i + 1] for i, option in enumerate(argv) if option == "--volume"] == [
        "/private:/tmp/scout-recovery:ro", *([f"{mount}:/tmp/scout-control:ro"] if controlled else [])]
    assert attach.call_args.args[0] == ["docker", "attach", "--sig-proxy=false", "owned"]
    assert SETTINGS.token not in str(argv) and "a" * 32 not in str(argv) and "b" * 32 not in str(argv)
    payload = json.loads(attach.return_value.communicate.call_args.kwargs["input"])
    assert payload["discord"].pop("expires_at") > 0
    assert payload == {"text": "Read the timetable", "discord": {"channel": "123456789", "token": "offline-test-token"},
                       **({"control": "a" * 32, "mission_id": "b" * 32} if controlled else {})}
    launcher = tmp_path / "launcher.json"
    if controlled:
        result = json.loads(launcher.read_bytes())
        assert result["cleanup"] == ("failed" if failed_cleanup else "succeeded")
        assert result["images"] == {"scout": "sha256:" + "e" * 64, "browser": "sha256:" + "f" * 64}
        assert result["settings"]["model"] == "offline" and result["volume"] == "fixture_run-auth"
        assert SETTINGS.token not in launcher.read_text() and not list(mount.iterdir())
    else:
        assert not launcher.exists()
