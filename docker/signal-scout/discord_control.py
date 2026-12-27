"""Run the opt-in Scout listener for one Discord server channel."""

import argparse
import asyncio
from collections.abc import Callable, Sequence
from contextlib import suppress
from functools import partial
from io import BytesIO
from pathlib import Path
import re
import secrets
import signal
import sys
from typing import ParamSpec, Self, TypeGuard, cast

from aiohttp import ClientError
import discord
from discord import app_commands, ui

from discord_board import change_notice, progress, render
from discord_session import Controller, View
from environment import ROOT, ScoutEnvironment
from mission_run import DiscordSettings, discord_credentials


_REPLY_SECONDS = 3
_P = ParamSpec("_P")


async def _reply(
    interaction: discord.Interaction["ScoutClient"], action: Callable[_P, str] | None = None,
    *args: _P.args, **kwargs: _P.kwargs,
) -> None:
    client = interaction.client
    if not await client.accept(interaction):
        return
    if action is None:
        result = client.mission_status()
    elif interaction.id <= client.last_action:
        result = "That request is out of date."
    else:
        previous = client.controller.view
        result = action(*args, **kwargs)
        if client.controller.view is not previous:
            client.last_action = interaction.id
    await interaction.response.send_message(result, ephemeral=True)


class _Commands(app_commands.Group, name="scout", description="Control Scout research", guild_only=True):
    @app_commands.command(description="See Scout's current mission and task progress")
    async def status(self, interaction: discord.Interaction["ScoutClient"]) -> None:
        await _reply(interaction)

    @app_commands.command(description="Start a Scout mission")
    @app_commands.describe(request="What should Scout research?")
    async def start(self, interaction: discord.Interaction["ScoutClient"], request: str) -> None:
        owner = interaction.client.controller
        await _reply(interaction, owner.start, request, run=owner.view.run)

    @app_commands.command(description="Replace the current research goal")
    @app_commands.describe(request="The complete revised research request")
    async def change(self, interaction: discord.Interaction["ScoutClient"], request: str) -> None:
        owner = interaction.client.controller
        await _reply(interaction, owner.change, request, run=owner.view.run, revision=owner.view.revision)

    @app_commands.command(description="Stop the current Scout mission")
    async def stop(self, interaction: discord.Interaction["ScoutClient"]) -> None:
        owner = interaction.client.controller
        await _reply(interaction, owner.stop, run=owner.view.run)


class _GoalForm(ui.Modal):
    def __init__(self, title: str, submit: Callable[[str], str], goal: str | None = None) -> None:
        super().__init__(title=title, timeout=900)
        self.submit = submit
        if goal and len(goal.encode("utf-16-le")) > 8000:
            goal = None
        self.request = ui.TextInput(style=discord.TextStyle.paragraph, max_length=4000, default=goal)
        self.add_item(ui.Label(text="Full research request", component=self.request))

    async def on_submit(self, interaction: discord.Interaction["ScoutClient"]) -> None:
        await _reply(interaction, self.submit, self.request.value)


class _Controls(ui.View):
    def __init__(self, view: View) -> None:
        super().__init__(timeout=None)
        self.run, self.revision = view.run, view.revision

    def update(self, view: View) -> None:
        self.start.disabled = view.active
        self.change.disabled = view.phase not in ("running", "reviewing") or view.pending
        self.stop_mission.disabled = not view.active or view.phase == "stopping"

    @ui.button(label="Start", style=discord.ButtonStyle.success)
    async def start(self, interaction: discord.Interaction["ScoutClient"], button: ui.Button[Self]) -> None:
        if await interaction.client.accept(interaction):
            start = partial(interaction.client.controller.start, run=self.run)
            await interaction.response.send_modal(_GoalForm("Start a Scout mission", start))

    @ui.button(label="Change", style=discord.ButtonStyle.primary)
    async def change(self, interaction: discord.Interaction["ScoutClient"], button: ui.Button[Self]) -> None:
        if await interaction.client.accept(interaction):
            owner = interaction.client.controller
            change = partial(owner.change, run=self.run, revision=self.revision)
            await interaction.response.send_modal(_GoalForm("Change research goal", change, owner.view.goal))

    @ui.button(label="Stop", style=discord.ButtonStyle.danger)
    async def stop_mission(self, interaction: discord.Interaction["ScoutClient"], button: ui.Button[Self]) -> None:
        await _reply(interaction, interaction.client.controller.stop, run=self.run)

    @ui.button(label="Status")
    async def status(self, interaction: discord.Interaction["ScoutClient"], button: ui.Button[Self]) -> None:
        await _reply(interaction)


class ScoutClient(discord.Client):
    def __init__(self, environment: ScoutEnvironment, settings: DiscordSettings, channel_id: int) -> None:
        super().__init__(intents=discord.Intents.none(), allowed_mentions=discord.AllowedMentions.none())
        self.tree = app_commands.CommandTree(self)
        self._report_id = int(settings.channel)
        self._channel_id = channel_id
        self.last_action = 0
        self._seen: set[int] = set()
        self._refresh = asyncio.Event()
        self._shutdown = asyncio.Event()
        self._writer: asyncio.Task[None] | None = None
        self._message: discord.Message | None = None
        self._controls: _Controls | None = None
        self._nonce: int | None = None
        self.controller = Controller(environment, settings, lambda view: self._refresh.set())

    async def setup_hook(self) -> None:
        report = await self.fetch_channel(self._report_id)
        channel = report if self._channel_id == report.id else await self.fetch_channel(self._channel_id)
        if not isinstance(report, (discord.TextChannel, discord.Thread)) or not isinstance(channel, (discord.TextChannel, discord.Thread)):
            raise ValueError("Choose a server text channel for Scout.")
        if report.guild.id != channel.guild.id:
            raise ValueError("Choose a control channel in the report server.")
        self.channel = channel
        commands = _Commands()
        self.tree.add_command(commands, guild=channel.guild)
        # CommandTree.sync replaces every command in this guild.
        await self.http.upsert_guild_command(cast(int, self.application_id), channel.guild.id, commands.to_dict(self.tree))

    async def accept(self, interaction: discord.Interaction) -> bool:
        age = (discord.utils.utcnow() - interaction.created_at).total_seconds()
        if interaction.id in self._seen or age >= _REPLY_SECONDS:
            return False
        self._seen.add(interaction.id)
        asyncio.get_running_loop().call_later(_REPLY_SECONDS, self._seen.discard, interaction.id)
        if (interaction.guild_id != self.channel.guild.id or interaction.channel_id != self.channel.id
                or not interaction.user or interaction.user.bot):
            await interaction.response.send_message("Use Scout in its configured channel.", ephemeral=True)
            return False
        return True

    def mission_status(self) -> str:
        view = self.controller.view
        lines = [f"Scout · {view.phase.capitalize()} · {progress(view)}", change_notice(view)]
        if self._message:
            lines.append(f"[Open the task board]({self._message.jump_url})")
        return "\n".join(filter(None, lines))

    async def on_ready(self) -> None:
        self._refresh.set()
        if self._writer is None:
            self._writer = asyncio.create_task(self._update_board())

    async def _update_board(self) -> None:
        while True:
            await self._refresh.wait()
            self._refresh.clear()
            view = self.controller.view
            try:
                if self._shutdown.is_set() and self._message is None:
                    return
                image = await asyncio.to_thread(render, view)
                if self._refresh.is_set():
                    continue
                description = f"{view.phase.capitalize()} · {progress(view)}"
                file = discord.File(BytesIO(image), filename="scout.png", description=description)
                if self._shutdown.is_set():
                    await cast(discord.Message, self._message).edit(
                        content="Scout is offline.", view=None, attachments=[] if view.phase == "idle" else [file])
                    return
                await self._paint(view, file)
            except (discord.DiscordException, ClientError, OSError, ValueError) as error:
                if self._shutdown.is_set():
                    return
                if isinstance(error, discord.NotFound) and error.code == 10008 and self._message:
                    cast(_Controls, self._controls).stop()
                    self._message = self._controls = self._nonce = None
                print("Scout board unavailable. Retrying.", file=sys.stderr)
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._shutdown.wait(), timeout=5)
                self._refresh.set()

    async def _paint(self, view: View, file: discord.File) -> None:
        controls = self._controls
        if controls is None or controls.run != view.run or controls.revision != view.revision:
            controls = _Controls(view)
        controls.update(view)
        if self._message is None:
            if self._nonce is None:
                self._nonce = secrets.randbits(64)
            else:
                # A retried POST can return the original image and button IDs.
                self._refresh.set()
            self._message = await self.channel.send(file=file, view=controls, nonce=self._nonce)
        else:
            self._message = await self._message.edit(
                attachments=[file], view=controls, allowed_mentions=self.allowed_mentions)
        if self._controls and self._controls is not controls:
            self._controls.stop()
        self._controls = controls

    async def close(self) -> None:
        await self.controller.close()
        if self._writer:
            self._shutdown.set()
            self._refresh.set()
            with suppress(TimeoutError):
                await asyncio.wait_for(self._writer, timeout=2)
        await super().close()


async def _listen(environment: ScoutEnvironment, settings: DiscordSettings, channel_id: int) -> None:
    listener = cast(asyncio.Task[None], asyncio.current_task())
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, listener.cancel)
    async with ScoutClient(environment, settings, channel_id) as client:
        await client.start(settings.token)


def _channel_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value) is not None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", type=Path, help="Prepared Scout worker environment.")
    args = parser.parse_args(argv)
    try:
        environment = ScoutEnvironment.resolve(args.environment)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    if environment.source_root != ROOT:
        parser.error("Select a Scout environment for this checkout.")
    credentials = discord_credentials(Path(__file__).with_name(".env.local"),
                                      Path.home() / ".config/signal-scout/config.yaml")
    if not credentials:
        parser.error("Configure the Discord bot token and report channel first.")
    settings, config = credentials
    control = config.get("control_channel", config["home_channel"])
    channel = control.get("chat_id") if isinstance(control, dict) else None
    if not _channel_id(settings.channel) or not _channel_id(channel):
        parser.error("Configure Discord channel IDs as quoted decimal strings.")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", settings.token):
        parser.error("Configure a Discord bot token.")
    try:
        asyncio.run(_listen(environment, settings, int(channel)))
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 130
    except (discord.DiscordException, ClientError, OSError, ValueError):
        print("Scout could not connect. Check the bot, channels and permissions.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
