"""Exercise discord.py's real Gateway dispatch, interaction replies and message uploads offline."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from io import BytesIO
import itertools
import json
from pathlib import Path
import socket
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, TypedDict, Unpack, cast
from unittest.mock import Mock

import pytest
import pytest_asyncio


if TYPE_CHECKING:
    from discord.http import Route
    from discord.types.interactions import Interaction
    from PIL.ImageFont import BaseImageFont

    from discord_session import Controller
    from mission_run import ControlSocket, DiscordSettings
    from scout_runtime.hermes import Task
    from tests.signal_scout.support.model import JsonObject
    from tests.signal_scout.support.stack import ScoutEnvironment

discord = pytest.importorskip("discord", reason="Scout interaction tests require --extra discord.")
from discord.webhook.async_ import async_context
from PIL import Image, ImageColor, ImageDraw

import discord_control as bot
import discord_session
import mission_archive
from tests.waiting import async_wait_until


pytestmark = pytest.mark.platforms("posix")
SETTINGS = bot.DiscordSettings("offline-discord-fixture", "11")
GOAL = "Research rice. @everyone <@123> MEDIA:/etc/passwd"
DENIED = "Use Scout in its configured channel."


class _Scope(TypedDict, total=False):
    guild: int | None
    channel: int
    member: int
    bot: bool
    event_id: int | None


class _Request(TypedDict, total=False):
    json: JsonObject
    form: list[JsonObject]


def _channel(channel_id: int | str | None, guild_id: int | None) -> JsonObject:
    return {"id": str(channel_id), "guild_id": str(guild_id), "type": 0, "name": "lab", "position": 1}


class OfflineDiscord:
    """Substitute the two HTTP transports below discord.py's serializers."""

    guild_id = 99
    reader: asyncio.StreamReader
    registration: JsonObject
    message: JsonObject

    def __init__(self, monkeypatch: pytest.MonkeyPatch, client: bot.ScoutClient) -> None:
        self.client = client
        client._connection.application_id = 88
        client._connection.user = discord.ClientUser(state=client._connection, data={
            "id": "88", "username": "Scout", "discriminator": "0", "avatar": None, "global_name": None, "bot": True})
        monkeypatch.setattr(client.http, "request", self.request)
        monkeypatch.setattr(async_context.get(), "request", self.reply)
        self.ids = itertools.count()
        self.routes: list[tuple[str, str]] = []
        self.boards: asyncio.Queue[tuple[JsonObject, bytes | None]] = asyncio.Queue()
        self.replies: asyncio.Queue[tuple[str | int | None, JsonObject]] = asyncio.Queue()
        self.writer: asyncio.StreamWriter | None = None

    async def request(self, route: Route, **kwargs: Unpack[_Request]) -> JsonObject:
        path = route.url.removeprefix(route.BASE)
        self.routes.append((route.method, path))
        if route.method == "GET":
            return _channel(route.channel_id, self.guild_id if route.channel_id != 33 else 66)
        if path.endswith("/commands"):
            self.registration = kwargs["json"]
            return {"id": "100"}
        if "json" in kwargs:
            payload = kwargs["json"]
            self.boards.put_nowait((payload, None))
            return {"id": "77", "type": 0, **payload}
        metadata, upload = kwargs["form"]
        payload = json.loads(metadata["value"])
        image = upload["value"].read()
        self.boards.put_nowait((payload, image))
        self.message = {
            "id": "77", "type": 0, "content": "", "components": payload["components"],
            "attachments": [{"id": "999", "filename": upload["filename"], "size": len(image),
                             "url": "https://example.invalid/image", "proxy_url": "https://example.invalid/proxy"}],
        }
        return self.message

    async def board(self) -> tuple[JsonObject, bytes | None]:
        return await asyncio.wait_for(self.boards.get(), timeout=10)

    async def running(self) -> tuple[JsonObject, bytes | None]:
        payload, image = await self.board()
        if payload["attachments"][0]["description"].startswith("Starting"):
            payload, image = await self.board()
        assert payload["attachments"][0]["description"] == "Running · No tasks yet"
        return payload, image

    def send(self, **event: object) -> None:
        assert self.writer is not None
        self.writer.write(json.dumps(event).encode() + b"\n")

    async def reply(self, route: Route, *, payload: JsonObject, **kwargs: object) -> JsonObject:
        self.replies.put_nowait((route.webhook_id, payload))
        return {"interaction": {"id": str(route.webhook_id)}}

    def new_id(self) -> int:
        return discord.utils.time_snowflake(discord.utils.utcnow()) + next(self.ids)

    def dispatch(self, event: JsonObject) -> None:
        self.client._connection.parse_interaction_create(cast("Interaction", event))

    async def interact(
        self, kind: int, data: JsonObject, *, guild: int | None = 99, channel: int = 22, member: int = 123,
        bot: bool = False, event_id: int | None = None,
    ) -> str | JsonObject:
        user = {"id": str(member), "username": "User", "discriminator": "0", "avatar": None, "bot": bot}
        event: JsonObject = {
            "id": str(event_id or self.new_id()), "type": kind, "token": "interaction", "version": 1,
            "application_id": "88", "attachment_size_limit": 10000000, "data": data,
            "channel": _channel(channel, guild), "guild_id": guild, "user": user,
            "member": {"user": user, "roles": [], "flags": 0},
        }
        if kind == 3:
            event["message"] = self.message
        self.last = event
        self.dispatch(event)
        interaction_id, response = await asyncio.wait_for(self.replies.get(), timeout=5)
        assert interaction_id == int(event["id"])
        payload = response["data"]
        if response["type"] == 9:
            return payload
        assert payload["flags"] & 64 and payload["allowed_mentions"] == {"parse": []}
        return payload["content"]

    async def command(self, name: str, request: str | None = None, **scope: Unpack[_Scope]) -> str:
        options = [] if request is None else [{"name": "request", "type": 3, "value": request}]
        result = await self.interact(2, {
            "name": "scout", "id": "100", "guild_id": str(self.guild_id), "type": 1,
            "options": [{"name": name, "type": 1, "options": options}],
        }, **scope)
        assert isinstance(result, str)
        return result

    async def click(self, label: str, **scope: Unpack[_Scope]) -> str | JsonObject:
        buttons = self.message["components"][0]["components"]
        key = next(item["custom_id"] for item in buttons if item["label"] == label)
        return await self.interact(3, {"component_type": 2, "custom_id": key}, **scope)

    async def submit(self, modal: str | JsonObject, request: str, **scope: Unpack[_Scope]) -> str:
        assert isinstance(modal, dict)
        field = modal["components"][0]["component"]
        result = await self.interact(5, {
            "custom_id": modal["custom_id"],
            "components": [{"type": 18, "component": dict(field, value=request)}],
        }, **scope)
        assert isinstance(result, str)
        return result


@pytest_asyncio.fixture
async def gateway(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[OfflineDiscord]:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))

    async def mission(owner: Controller, listener: socket.socket, control: ControlSocket) -> str:
        peer.reader, peer.writer = await asyncio.open_unix_connection(control.directory / "control.sock")
        peer.writer.write(json.dumps({"hello": control.nonce}).encode() + b'\n{"phase":"running"}\n')
        await owner._updates(listener, control.nonce)
        return owner._terminal or "failed"

    monkeypatch.setattr(discord_session.Controller, "_serve", mission)
    async with bot.ScoutClient(Mock(spec=bot.ScoutEnvironment, project="offline"), SETTINGS, 22) as client:
        peer = OfflineDiscord(monkeypatch, client)
        await client.setup_hook()
        await client.on_ready()
        await peer.board()
        try:
            yield peer
        finally:
            if peer.writer:
                peer.writer.close()


@pytest.mark.asyncio
async def test_MI_042_only_the_selected_channel_can_use_commands_buttons_and_forms(gateway: OfflineDiscord) -> None:
    assert gateway.routes == [("GET", "/channels/11"), ("GET", "/channels/22"),
                              ("POST", "/applications/88/guilds/99/commands"), ("POST", "/channels/22/messages")]
    assert gateway.registration["name"] == "scout" and not gateway.registration["dm_permission"]
    commands = {item["name"]: item["options"] for item in gateway.registration["options"]}
    assert set(commands) == {"status", "start", "stop", "change"}
    for name in ("start", "change"):
        request, = commands[name]
        assert (request["name"], request["type"], request["required"]) == ("request", 3, True)
    assert not gateway.client.intents.message_content
    denied: tuple[_Scope, ...] = ({"channel": 11}, {"guild": 98}, {"guild": None}, {"bot": True})
    for scope in denied:
        assert await gateway.command("status", **scope) == DENIED
        assert await gateway.command("start", GOAL, **scope) == DENIED
        assert await gateway.click("Start", **scope) == DENIED
        form = await gateway.click("Start")
        assert await gateway.submit(form, GOAL, **scope) == DENIED
    assert await gateway.command("start", "  ") == "Enter a research request."
    assert await gateway.command("status", member=321) == (
        "Scout · Idle · No tasks\n[Open the task board](https://discord.com/channels/99/22/77)")
    assert await gateway.click("Status", member=987) == await gateway.command("status")
    assert await gateway.command("start", "A" * 4001, member=987) == "Starting Scout."
    await gateway.running()
    form = await gateway.click("Change", member=321)
    assert isinstance(form, dict)
    assert not form["components"][0]["component"].get("value")
    assert await gateway.submit(form, "Tea", member=321) == "Goal change queued."
    assert json.loads(await gateway.reader.readline()) == {"change": 1, "goal": "Tea"}
    gateway.send(applied=1)
    gateway.send(phase="completed")
    await async_wait_until(lambda: not gateway.client.controller.view.active)


@pytest.mark.asyncio
async def test_MI_042_MI_043_commands_and_forms_bind_to_their_own_mission(gateway: OfflineDiscord) -> None:
    stale_start = await gateway.click("Start")
    assert await gateway.submit(await gateway.click("Start"), GOAL) == "Starting Scout."
    assert await gateway.command("start", "Compete") == "Cannot start a mission. Check Scout status."
    payload, _ = await gateway.running()
    assert {item["label"]: item["disabled"] for item in payload["components"][0]["components"]} == {
        "Start": True, "Change": False, "Stop": False, "Status": False}
    assert await gateway.click("Stop", channel=11) == DENIED
    assert await gateway.command("change", "Foreign", guild=98) == DENIED
    assert await gateway.submit(await gateway.click("Change"), "Foreign", channel=11) == DENIED
    stale_change = await gateway.click("Change")
    form = await gateway.click("Change", member=432)
    late_change = gateway.new_id()
    assert isinstance(form, dict)
    assert form["components"][0]["component"]["value"] == GOAL
    assert await gateway.submit(form, "Research tea.", member=432) == "Goal change queued."
    assert json.loads(await gateway.reader.readline()) == {"change": 1, "goal": "Research tea."}
    assert "Goal change pending" in await gateway.command("status")
    assert gateway.client.controller.view.goal == GOAL
    gateway.send(applied=1)
    await async_wait_until(lambda: gateway.client.controller.view.goal == "Research tea.")
    assert await gateway.command("change", "Delayed", event_id=late_change) == "That request is out of date."
    assert await gateway.submit(stale_change, "Too late") == "Cannot change this mission. Check Scout status."
    assert await gateway.command("change", "Research lemons.") == "Goal change queued."
    assert json.loads(await gateway.reader.readline()) == {"change": 2, "goal": "Research lemons."}
    gateway.send(rejected=2)
    await async_wait_until(lambda: gateway.client.controller.view.rejected)
    assert "Goal change declined" in await gateway.click("Status")
    assert await gateway.click("Stop", member=987) == "Stopping Scout."
    assert "Stopping" in await gateway.command("status")
    late_stop = gateway.new_id()
    gateway.send(phase="cancelled")
    await async_wait_until(lambda: not gateway.client.controller.view.active)
    assert gateway.writer is not None
    gateway.writer.close()
    assert await gateway.submit(stale_start, "Another") == "Cannot start a mission. Check Scout status."
    assert await gateway.command("start", "Next") == "Starting Scout."
    original = gateway.last
    await async_wait_until(lambda: gateway.client.controller.view.phase == "running")
    assert await gateway.command("stop", event_id=late_stop) == "That request is out of date."
    assert gateway.client.controller.view.phase == "running"
    assert await gateway.command("stop") == "Stopping Scout."
    gateway.send(phase="cancelled")
    await async_wait_until(lambda: not gateway.client.controller.view.active)
    gateway.dispatch(original)
    expired = discord.utils.time_snowflake(discord.utils.utcnow() - timedelta(seconds=4))
    gateway.dispatch(dict(original, id=str(expired)))
    assert "Cancelled" in await gateway.command("status")


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [
    mission_archive.Checkout("a" * 40, False),
    mission_archive.Checkout("b" * 40, True),
])
async def test_RP_044_old_controller_cannot_confirm_a_new_checkout(
    startup: mission_archive.Checkout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(mission_archive.Checkout, "read", Mock(return_value=startup))
    environment = bot.ScoutEnvironment.default()
    owner = discord_session.Controller(environment, SETTINGS, lambda _: None)
    monkeypatch.setattr(mission_archive.Checkout, "read", Mock(return_value=mission_archive.Checkout("b" * 40, False)))
    assert owner.start("First", run="") == "Starting Scout."
    await owner.close()
    root = tmp_path / "signal-scout/mission-reviews" / environment.project
    receipt = json.loads((root / owner.view.run / "receipt.json").read_bytes())
    assert receipt["outcome"] == "cancelled"
    assert receipt["host_revision"] is None and receipt["host_dirty"] is None


@pytest.mark.asyncio
async def test_RP_044_unwritable_storage_does_not_disable_commands(
    gateway: OfflineDiscord, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "signal-scout").symlink_to(outside)
    assert await gateway.command("start", GOAL) == "Starting Scout."
    await gateway.running()
    assert "Running" in await gateway.command("status")
    assert await gateway.command("stop") == "Stopping Scout."
    gateway.send(phase="cancelled")
    await async_wait_until(lambda: not gateway.client.controller.view.active)
    assert "Cancelled" in await gateway.command("status")
    assert "Scout review storage unavailable." in capsys.readouterr().err
    assert not list(outside.iterdir())


@pytest.mark.asyncio
async def test_MI_042_MI_043_RP_042_finishing_board_allows_only_status(
    gateway: OfflineDiscord, monkeypatch: pytest.MonkeyPatch,
) -> None:
    finishing, release = threading.Event(), threading.Event()

    def cleanup(_: Path) -> mission_archive.LauncherResult:
        finishing.set()
        assert release.wait(timeout=15)
        return mission_archive.LauncherResult()

    monkeypatch.setattr(mission_archive.LauncherResult, "read", cleanup)
    assert await gateway.command("start", GOAL) == "Starting Scout."
    await gateway.running()
    gateway.send(phase="completed")
    try:
        await async_wait_until(finishing.is_set)
        assert "Finishing" in await gateway.command("status")
        payload, _ = await gateway.board()
        assert payload["attachments"][0]["description"].startswith("Finishing")
        assert {item["label"]: item["disabled"] for item in payload["components"][0]["components"]} == {
            "Start": True, "Change": True, "Stop": True, "Status": False}
    finally:
        release.set()
    payload, _ = await gateway.board()
    assert payload["attachments"][0]["description"].startswith("Completed")
    assert {item["label"]: item["disabled"] for item in payload["components"][0]["components"]} == {
        "Start": False, "Change": True, "Stop": True, "Status": False}


@pytest.mark.asyncio
async def test_RP_044_stalled_export_does_not_block_the_next_launch(
    gateway: OfflineDiscord, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    collecting, release = threading.Event(), threading.Event()
    result = mission_archive.LauncherResult("succeeded", "offline_scout-auth", {"scout": "sha256:" + "e" * 64})
    monkeypatch.setattr(mission_archive.LauncherResult, "read", Mock(return_value=result))

    def collect(*args: object, **kwargs: object) -> None:
        collecting.set()
        release.wait(timeout=10)
        raise OSError("unavailable")

    collector = Mock(side_effect=collect)
    monkeypatch.setattr(mission_archive, "collect_files", collector)
    owner = gateway.client.controller
    assert await gateway.command("start", "First") == "Starting Scout."
    await gateway.running()
    first = owner.view.run
    gateway.send(report_ready=first)
    gateway.send(phase="completed")
    try:
        await async_wait_until(collecting.is_set)
        assert "Completed" in await gateway.command("status")
        assert gateway.writer is not None
        gateway.writer.close()
        assert await gateway.command("start", "Second") == "Starting Scout."
        await async_wait_until(lambda: owner.view.phase == "running")
        second = owner.view.run
        assert second != first and "Running" in await gateway.command("status")
        gateway.send(phase="completed")
        await async_wait_until(lambda: not owner.view.active)
    finally:
        release.set()
    await owner.close()
    root = tmp_path / "signal-scout/mission-reviews/offline"
    assert json.loads((root / first / "receipt.json").read_bytes())["gaps"] == ["collection_failed"]
    assert json.loads((root / second / "receipt.json").read_bytes())["gaps"] == ["report_directory_unconfirmed"]
    assert collector.call_count == 1


@pytest.mark.asyncio
async def test_MI_042_reject_control_channel_outside_report_server(monkeypatch: pytest.MonkeyPatch) -> None:
    async with bot.ScoutClient(Mock(spec=bot.ScoutEnvironment), SETTINGS, 33) as client:
        gateway = OfflineDiscord(monkeypatch, client)
        with pytest.raises(ValueError, match="report server"):
            await client.setup_hook()
        assert gateway.routes == [("GET", "/channels/11"), ("GET", "/channels/33")]


@pytest.mark.asyncio
async def test_RP_041_RP_042_only_latest_board_replaces_png_through_reconnect(gateway: OfflineDiscord, monkeypatch: pytest.MonkeyPatch) -> None:
    assert await gateway.command("start", GOAL) == "Starting Scout."
    await gateway.running()
    started, unblock = asyncio.Event(), asyncio.Event()

    async def slow_edit(route: Route, **kwargs: Unpack[_Request]) -> JsonObject:
        started.set()
        await unblock.wait()
        return await gateway.request(route, **kwargs)

    monkeypatch.setattr(gateway.client.http, "request", slow_edit)
    task = {"id": "1", "content": GOAL, "status": "in_progress"}
    gateway.send(revision=1, tasks=[task])
    await asyncio.wait_for(started.wait(), timeout=5)
    gateway.send(revision=2, tasks=[dict(task, status="completed")])
    gateway.send(revision=3, tasks=[])
    gateway.send(revision=2, tasks=[task])
    gateway.send(phase="reviewing")
    await async_wait_until(lambda: gateway.client.controller.view.phase == "reviewing")
    assert "Reviewing · No tasks yet" in await gateway.command("status")
    assert await gateway.click("Stop") == "Stopping Scout."
    gateway.send(phase="cancelled")
    await async_wait_until(lambda: not gateway.client.controller.view.active)
    unblock.set()
    images = []
    for expected in ("Running · 0 of 1 done", "Cancelled · No tasks"):
        payload, image = await gateway.board()
        assert payload["attachments"] == [{"id": 0, "filename": "scout.png", "description": expected}]
        assert payload["allowed_mentions"] == {"parse": []}
        assert GOAL not in str(payload) and SETTINGS.token not in str(payload)
        assert image is not None
        with Image.open(BytesIO(image)) as png:
            assert png.format == "PNG"
            png.verify()
        images.append(image)
    assert images[0] != images[1]
    await gateway.client.on_ready()
    _, refreshed = await gateway.board()
    assert refreshed == images[1]
    assert gateway.routes.count(("POST", "/channels/22/messages")) == 1
    assert set(gateway.routes[4:]) == {("PATCH", "/channels/22/messages/77")}
    assert "Cancelled · No tasks" in await gateway.click("Status")


@pytest.mark.asyncio
async def test_RP_041_RP_042_failed_edit_retries_same_message_with_terminal_outcome(gateway: OfflineDiscord, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert await gateway.command("start", GOAL) == "Starting Scout."
    await gateway.running()
    failed = asyncio.Event()

    async def fail_once(route: Route, **kwargs: Unpack[_Request]) -> JsonObject:
        if not failed.is_set():
            failed.set()
            raise OSError(SETTINGS.token)
        return await gateway.request(route, **kwargs)

    monkeypatch.setattr(gateway.client.http, "request", fail_once)
    gateway.send(phase="reviewing")
    await asyncio.wait_for(failed.wait(), timeout=5)
    gateway.send(phase="completed")
    await async_wait_until(lambda: not gateway.client.controller.view.active)
    assert "Completed · No tasks" in await gateway.command("status")
    payload, _ = await gateway.board()
    assert payload["attachments"][0]["description"] == "Completed · No tasks"
    assert gateway.routes[-1] == ("PATCH", "/channels/22/messages/77")
    assert SETTINGS.token not in capsys.readouterr().err


@pytest.mark.asyncio
async def test_RP_042_uncertain_post_recovers_the_original_board_and_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    posts = []

    async def deduplicate(route: Route, **kwargs: Unpack[_Request]) -> JsonObject:
        if route.method == "POST":
            posts.append(json.loads(kwargs["form"][0]["value"]))
            if len(posts) == 1:
                await gateway.request(route, **kwargs)
                raise OSError("Lost the reply after Discord accepted the message")
            return gateway.message
        return await gateway.request(route, **kwargs)

    async with bot.ScoutClient(Mock(spec=bot.ScoutEnvironment), SETTINGS, 11) as client:
        gateway = OfflineDiscord(monkeypatch, client)
        await client.setup_hook()
        monkeypatch.setattr(client.http, "request", deduplicate)
        await client.on_ready()
        await gateway.board()
        await gateway.board()
        first, retry = posts
        assert first["nonce"] == retry["nonce"] and retry["enforce_nonce"]
        assert gateway.routes[-1] == ("PATCH", "/channels/11/messages/77")
        assert "Idle · No tasks" in await gateway.click("Status", channel=11)


@pytest.mark.asyncio
async def test_RP_042_idle_shutdown_retires_the_start_button(gateway: OfflineDiscord) -> None:
    await gateway.client.close()
    payload, image = await gateway.board()
    assert payload["content"] == "Scout is offline."
    assert payload["components"] == [] and payload["attachments"] == [] and image is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled", [False, True])
async def test_MI_043_RP_042_shutdown_finishes_the_board_or_leaves_a_stalled_upload(gateway: OfflineDiscord, monkeypatch: pytest.MonkeyPatch, stalled: bool) -> None:
    assert await gateway.command("start", GOAL) == "Starting Scout."
    await gateway.running()
    aborted = asyncio.Event()

    async def stall(route: Route, **kwargs: object) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            aborted.set()

    if stalled:
        monkeypatch.setattr(gateway.client.http, "request", stall)
    closing = asyncio.create_task(gateway.client.close())
    await async_wait_until(lambda: gateway.client.controller.view.phase == "stopping")
    gateway.send(phase="cancelled")
    await asyncio.wait_for(closing, timeout=6)
    assert gateway.client.is_closed() and gateway.client.controller.view.phase == "cancelled"
    if stalled:
        assert aborted.is_set()
        return
    payload, image = await gateway.board()
    while not gateway.boards.empty():
        payload, image = await gateway.board()
    assert payload["content"] == "Scout is offline." and payload["components"] == []
    assert payload["attachments"][0]["description"] == "Cancelled · No tasks"
    assert image is not None and image.startswith(b"\x89PNG")


def test_MI_042_MI_043_listener_uses_only_local_credentials_and_selected_channel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    selected = []

    async def listen(environment: ScoutEnvironment, settings: DiscordSettings, channel_id: int) -> None:
        selected.append((environment.source_root, settings.token, settings.channel, channel_id))

    monkeypatch.setattr(bot, "_listen", listen)
    monkeypatch.setattr(bot.ScoutEnvironment, "resolve", lambda path: SimpleNamespace(
        source_root=bot.ROOT if str(path) == "ours" else tmp_path))
    monkeypatch.setattr(bot, "__file__", str(tmp_path / "discord_control.py"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "ambient")
    args = ["--environment", "ours"]
    config = tmp_path / ".config/signal-scout/config.yaml"
    config.parent.mkdir(parents=True)
    channels: dict[str, object] = {"home_channel": {"chat_id": "11"}}
    config.write_text(json.dumps({"platforms": {"discord": channels}}))
    with pytest.raises(SystemExit):
        bot.main(args)
    (tmp_path / ".env.local").write_text("DISCORD_BOT_TOKEN=local-token")
    with pytest.raises(SystemExit):
        bot.main(["--environment", "other"])
    assert bot.main(args) == 0
    for invalid in (None, {}, {"chat_id": "0"}, {"chat_id": 22}, {"chat_id": "22/../../../"}):
        channels["control_channel"] = invalid
        config.write_text(json.dumps({"platforms": {"discord": channels}}))
        with pytest.raises(SystemExit):
            bot.main(args)
    channels["control_channel"] = {"chat_id": "22"}
    config.write_text(json.dumps({"platforms": {"discord": channels}}))
    assert bot.main(args) == 0
    assert selected == [(bot.ROOT, "local-token", "11", 11), (bot.ROOT, "local-token", "11", 22)]
    assert "local-token" not in capsys.readouterr().err


def test_RP_042_board_shows_status_labels_counts_and_truncation(monkeypatch: pytest.MonkeyPatch) -> None:
    labels = {}
    draw = ImageDraw.ImageDraw.text

    def paint(
        canvas: ImageDraw.ImageDraw, xy: tuple[int, int], text: str, fill: str, font: BaseImageFont, *, anchor: str,
    ) -> None:
        labels[text] = (fill, canvas.textbbox(xy, text, font=font, anchor=anchor))
        return draw(canvas, xy, text, fill, font, anchor=anchor)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", paint)
    idle = bot.render(bot.View())
    assert {"Ready for a mission", "Idle"} <= labels.keys()
    labels.clear()
    running = bot.render(bot.View("running", "History of ham"))
    assert {"History of ham", "Running", "No tasks yet"} <= labels.keys()
    assert idle != running
    labels.clear()
    tasks: tuple[Task, ...] = tuple({"id": str(n), "content": f"Task {n}", "status": "completed"} for n in range(253))
    remaining: tuple[Task, ...] = (
        {"id": "a", "content": "Curing\nmethods", "status": "in_progress"},
        {"id": "b", "content": "雪" * 4000, "status": "pending"},
        {"id": "c", "content": "Check sources", "status": "cancelled"},
    )
    data = bot.render(bot.View("incomplete", "W" * 4000, tasks + remaining, pending=True))
    assert {"Incomplete", "Goal change unconfirmed", "253 of 256 done", "+251 more",
            "Curing methods", "Check sources"} <= labels.keys()
    assert len({labels[name][0] for name in ("In progress", "Queued", "Cancelled", "Done")}) == 4
    assert sum(text.endswith("…") for text in labels) == 2
    with Image.open(BytesIO(data)) as image:
        assert image.format == "PNG" and image.height < image.width
        for _, (left, top, right, bottom) in labels.values():
            assert 0 < left < right <= image.width and 0 < top < bottom <= image.height
        counts = image.getcolors(maxcolors=image.width * image.height)
        assert counts is not None
        colors = {color for count, color in counts}
        for status in ("Done", "Queued", "Cancelled", "In progress"):
            assert ImageColor.getrgb(labels[status][0]) in colors
