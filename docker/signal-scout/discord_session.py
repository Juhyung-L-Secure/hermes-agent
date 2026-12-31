"""Host-side ownership of one Discord-controlled Scout mission."""

import asyncio
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
import json
import multiprocessing
from multiprocessing.connection import wait
import os
from pathlib import Path
import secrets
import signal
import socket
import tempfile
from typing import TYPE_CHECKING, Never

from mission_run import ControlSocket, MissionRequest, MissionRun
from mission_archive import Checkout, LauncherResult, MissionArchive, unique_fields

if TYPE_CHECKING:
    from multiprocessing.process import BaseProcess

    from environment import ScoutEnvironment
    from mission_run import DiscordSettings
    from scout_runtime.hermes import Task

_MAX_FRAME = 8 * 1024 * 1024
_RESEARCH = ("running", "reviewing")
_TERMINAL = ("completed", "incomplete", "cancelled", "failed")


@dataclass(frozen=True)
class View:
    phase: str = "idle"
    goal: str = ""
    tasks: tuple["Task", ...] = ()
    run: str = ""
    revision: int = 0
    pending: bool = False
    rejected: bool = False

    @property
    def active(self) -> bool:
        return self.phase in ("starting", *_RESEARCH, "stopping", "finishing", "disconnected")

    @property
    def can_change(self) -> bool:
        return self.phase in _RESEARCH and not self.pending

    @property
    def can_stop(self) -> bool:
        return self.active and self.phase not in ("stopping", "finishing")


def _launch(environment: "ScoutEnvironment", settings: "DiscordSettings", goal: str, control: ControlSocket) -> Never:
    # MissionRun installs process-wide handlers and must own its main thread.
    os.setsid()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, signal.default_int_handler)
    try:
        mission = MissionRun(MissionRequest(goal), environment=environment)
        raise SystemExit(mission.run(discord=settings, control=control))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except Exception:
        raise SystemExit(1) from None


async def _frame(reader: asyncio.StreamReader) -> dict[str, object]:
    line = await reader.readline()
    if not line.endswith(b"\n") or len(line) > _MAX_FRAME:
        raise ValueError
    value = json.loads(line.decode(), object_pairs_hook=unique_fields)
    if not isinstance(value, dict):
        raise ValueError
    return value


def _text(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def _tasks(items: object) -> tuple["Task", ...]:
    fields = {"id", "content", "status"}
    if not isinstance(items, list) or len(items) > 256:
        raise ValueError
    for task in items:
        if (not isinstance(task, dict) or task.keys() not in (fields, fields | {"parent"})
                or not all(_text(value) for value in task.values())
                or len(task["content"]) > 4000
                or task["status"] not in ("pending", "in_progress", "completed", "cancelled")):
            raise ValueError
    return tuple(items)


class Controller:
    """Serialize commands and private Scout events on the bot's event loop."""

    def __init__(
        self, environment: "ScoutEnvironment", settings: "DiscordSettings", notify: Callable[[View], None],
    ) -> None:
        self._environment, self._settings, self._notify = environment, settings, notify
        self._startup = Checkout.read()
        self.view = View()
        self._closed = False
        self._task: asyncio.Task[None] | None = None
        self._exports: set[asyncio.Task[None]] = set()
        self._child: BaseProcess | None = None
        self._writer: asyncio.StreamWriter | None = None

    def _publish(self, view: View) -> None:
        if self.view != view:
            self.view = view
            self._notify(view)

    def start(self, goal: str, *, run: str) -> str:
        if self._closed or self.view.active or run != self.view.run:
            return "Cannot start a mission. Check Scout status."
        if not _text(goal):
            return "Enter a research request."
        self._pending: str | None = None
        self._terminal: str | None = None
        self._report_ready = False
        self._task_revision = -1
        self._task = asyncio.create_task(self._run())
        self._publish(View("starting", goal, run=secrets.token_hex(16)))
        return "Starting Scout."

    def change(self, goal: str, *, run: str, revision: int) -> str:
        view = self.view
        if (run != view.run or type(revision) is not int or revision != view.revision
                or not view.can_change or self._writer is None or self._writer.is_closing()):
            return "Cannot change this mission. Check Scout status."
        if not _text(goal):
            return "Enter a revised research request."
        frame = json.dumps({"change": revision + 1, "goal": goal}, ensure_ascii=False).encode() + b"\n"
        if len(frame) > _MAX_FRAME:
            return "Research request is too long."
        self._writer.write(frame)
        self._pending = goal
        self._publish(replace(view, pending=True, rejected=False))
        return "Goal change queued."

    def stop(self, *, run: str) -> str:
        if run != self.view.run or not self.view.can_stop:
            return "Cannot stop this mission. Check Scout status."
        self._publish(replace(self.view, phase="stopping"))
        if self._child is not None:
            self._child.terminate()
        return "Stopping Scout."

    async def close(self) -> None:
        self._closed = True
        if self._task is not None:
            self.stop(run=self.view.run)
            await asyncio.shield(self._task)
        if self._exports:
            await asyncio.gather(*self._exports)

    async def _run(self) -> None:
        phase = "failed"
        result = LauncherResult(cleanup="not_started")
        archive = await asyncio.to_thread(MissionArchive.begin, self._environment, self.view, self._startup)
        try:
            if self.view.phase == "stopping":
                phase = "cancelled"
            else:
                with tempfile.TemporaryDirectory(prefix="scout-control-") as directory:
                    mount = Path(directory) / "mount"
                    mount.mkdir()
                    mount.chmod(0o711)
                    with socket.socket(socket.AF_UNIX) as listener:
                        path = mount / "control.sock"
                        listener.bind(str(path))
                        path.chmod(0o666)
                        listener.listen()
                        listener.setblocking(False)
                        result = LauncherResult()
                        control = ControlSocket(mount, secrets.token_hex(16), self.view.run)
                        phase = await self._serve(listener, control)
                        result = await asyncio.to_thread(LauncherResult.read, mount)
        except (OSError, RuntimeError, ValueError):
            phase = "failed"
        final = replace(self.view, phase=phase)
        if archive:
            export = asyncio.create_task(asyncio.to_thread(
                archive.finish, result, final, self._report_ready, self.view.phase == "stopping", self._settings.token))
            self._exports.add(export)
            export.add_done_callback(self._exports.discard)
        self._publish(final)

    async def _serve(self, listener: socket.socket, control: ControlSocket) -> str:
        child = multiprocessing.get_context("spawn").Process(
            target=_launch, args=(self._environment, self._settings, self.view.goal, control))
        updates = asyncio.create_task(self._updates(listener, control.nonce))
        try:
            await asyncio.to_thread(child.start)
            self._child = child
            if self.view.phase == "stopping":
                child.terminate()
            # Reap only after dropping the stop target, so a PID can never be reused under it.
            await asyncio.to_thread(wait, [child.sentinel])
            self._child = None
            child.join()
            code = child.exitcode
            child.close()
            if self._writer:
                await asyncio.wait({updates}, timeout=1)
        finally:
            updates.cancel()
            with suppress(asyncio.CancelledError):
                await updates
        if code in (130, -signal.SIGTERM):
            return "cancelled"
        if code == 0:
            return "completed"
        return "incomplete" if self._terminal == "incomplete" else "failed"

    async def _updates(self, listener: socket.socket, nonce: str) -> None:
        while True:
            connection, _ = await asyncio.get_running_loop().sock_accept(listener)
            reader, writer = await asyncio.open_unix_connection(sock=connection, limit=_MAX_FRAME)
            try:
                hello = await asyncio.wait_for(_frame(reader), timeout=5)
                credential = hello.get("hello")
                if (len(hello) != 1 or not isinstance(credential, str)
                        or not secrets.compare_digest(credential.encode(), nonce.encode())):
                    continue
                self._writer = writer
                listener.close()
                while self._terminal is None:
                    self._accept(await _frame(reader))
            except (OSError, ValueError, RecursionError):
                if self._writer is not writer:
                    continue
                if self.view.phase != "stopping":
                    self._publish(replace(self.view, phase="disconnected"))
            finally:
                self._writer = None
                writer.close()
            return

    def _accept(self, event: Mapping[str, object]) -> None:
        view = self.view
        match event:
            case {"report_ready": report} if len(event) == 1 and report == view.run:
                self._report_ready = True
            case {"phase": str() as phase} if len(event) == 1 and phase in _TERMINAL:
                self._terminal = phase
                if view.phase != "stopping":
                    self._publish(replace(view, phase="finishing"))
            case {"phase": str() as phase} if len(event) == 1 and phase in _RESEARCH:
                if view.phase != "stopping":
                    self._publish(replace(view, phase=phase))
            case {"revision": revision, "tasks": items} if len(event) == 2:
                if type(revision) is not int or revision < 0:
                    raise ValueError
                if revision > self._task_revision:
                    tasks = _tasks(items)
                    self._task_revision = revision
                    self._publish(replace(view, tasks=tasks))
            case {"applied": revision} | {"rejected": revision} if len(event) == 1:
                if type(revision) is not int or revision != view.revision + 1 or not view.pending:
                    raise ValueError
                if "applied" in event:
                    phase = "stopping" if view.phase == "stopping" else "running"
                    view = replace(view, phase=phase, goal=self._pending, revision=revision)
                self._pending = None
                self._publish(replace(view, pending=False, rejected="rejected" in event))
            case _:
                raise ValueError
