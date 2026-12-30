"""Run one foreground browser-only Scout mission through the configured images."""

import argparse
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import importlib
import json
import math
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from typing import TYPE_CHECKING, NotRequired, TypedDict

from browser_run import BrowserRun, DOCKER_COMMAND_TIMEOUT, ROOT, checked
from mission_archive import LauncherResult
from repair_server import RecoveryServer

if TYPE_CHECKING:
    from browser_run import ContainerInfo
    from environment import ScoutEnvironment
    from reporting.discord import Destination
    from scout_runtime.mission import MissionRequest
else:
    MissionRequest = importlib.import_module("scout_runtime.mission").MissionRequest
    Destination = importlib.import_module("reporting.discord").Destination

MISSION_LABEL = "io.signal-scout.mission-run"


class _DiscordConfig(TypedDict):
    home_channel: dict[str, object]
    control_channel: NotRequired[dict[str, object]]


class _MissionPayload(TypedDict):
    text: str
    control: NotRequired[str]
    mission_id: NotRequired[str]
    discord: NotRequired[dict[str, str | float]]


@dataclass(frozen=True, repr=False)
class DiscordSettings:
    token: str
    channel: str

    def destination(self, deadline: float) -> Destination | None:
        try:
            return Destination(self.token, self.channel, time.time() + (deadline - time.monotonic()))
        except ValueError:
            print("Scout Discord settings invalid. Reports will stay local.", file=sys.stderr)
            return None


@dataclass(frozen=True, repr=False)
class ControlSocket:
    directory: Path
    nonce: str
    mission_id: str | None = None


def discord_settings(env_path: Path, config_path: Path) -> DiscordSettings | None:
    credentials = discord_credentials(env_path, config_path)
    return credentials[0] if credentials else None


def discord_credentials(env_path: Path, config_path: Path) -> tuple[DiscordSettings, _DiscordConfig] | None:
    try:
        if not env_path.is_file() or not config_path.is_file():
            return None
        from dotenv import dotenv_values
        import yaml

        token = dotenv_values(env_path, interpolate=False).get("DISCORD_BOT_TOKEN")
        if token is None:
            return None
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        discord = config["platforms"]["discord"]
        return DiscordSettings(token, discord["home_channel"]["chat_id"]), discord
    except ImportError:
        print("Scout Discord unavailable. Install python-dotenv for delivery.", file=sys.stderr)
    except Exception:
        print("Scout Discord settings unavailable or invalid. Reports will stay local.", file=sys.stderr)
    return None


@contextmanager
def cleanup_signals() -> Generator[None, None, None]:
    previous = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


class _DeadlineExpired(TimeoutError):
    pass


def _remaining(deadline: float, limit: float = math.inf) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _DeadlineExpired
    return min(remaining, limit)


@contextmanager
def defer_creation_cancellation(deadline: float) -> Generator[None, None, None]:
    pending = []
    previous = {sig: signal.signal(sig, lambda *_: pending.append(True)) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        _remaining(deadline)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if pending:
            raise KeyboardInterrupt


class MissionRun:
    """Own the exact foreground Scout, browser and helpers."""

    def __init__(
        self, request: MissionRequest, *, verbose: bool = False, compose_files: Sequence[str | Path] | None = None,
        config_path: str | Path | None = None, environment: "ScoutEnvironment | None" = None,
    ) -> None:
        self.started = time.monotonic()
        self.request, self.verbose = request, verbose
        self.browser = BrowserRun(compose_files, config_path, environment=environment, restore_helpers=True, verbose=verbose)
        self.child: subprocess.Popen[str] | None = None
        self.recovery: RecoveryServer | None = None
        self.name = self.browser.project + "-mission-" + self.browser.run

    def _scout(self, deadline: float = math.inf) -> "ContainerInfo | None":
        identifiers = checked(["docker", "ps", "-aq", "--no-trunc",
            "--filter", "name=^/" + re.escape(self.name) + "$",
            "--filter", "label=com.docker.compose.project=" + self.browser.project,
            "--filter", "label=com.docker.compose.service=scout",
            "--filter", "label=" + MISSION_LABEL + "=" + self.browser.run],
            timeout=_remaining(deadline, DOCKER_COMMAND_TIMEOUT))
        if not identifiers:
            return None
        if not re.fullmatch("[0-9a-f]{64}", identifiers):
            raise RuntimeError("Mission ownership verification failed.")
        info = json.loads(checked(["docker", "inspect", identifiers],
                                  timeout=_remaining(deadline, DOCKER_COMMAND_TIMEOUT)))[0]
        labels = info["Config"]["Labels"]
        if (info["Id"] != identifiers or info["Name"] != "/" + self.name
                or labels.get("com.docker.compose.project") != self.browser.project
                or labels.get("com.docker.compose.service") != "scout"
                or labels.get(MISSION_LABEL) != self.browser.run):
            raise RuntimeError("Mission ownership verification failed.")
        return info

    def _attach(self, identifier: str, payload: _MissionPayload, deadline: float) -> int:
        data = json.dumps(payload)
        try:
            with defer_creation_cancellation(deadline):
                self.child = subprocess.Popen(["docker", "attach", "--sig-proxy=false", identifier],
                    stdin=subprocess.PIPE, text=True, start_new_session=True)
            self.child.communicate(input=data, timeout=_remaining(deadline))
        except subprocess.TimeoutExpired:
            raise _DeadlineExpired from None
        finally:
            if self.child is not None and self.child.stdin is not None:
                self.child.stdin.close()
        return self.child.returncode

    def run(
        self, *, discord: DiscordSettings | None = None, control: ControlSocket | None = None,
        trial_deadline: float | None = None,
    ) -> int:
        code = 1
        launched = None
        deadline = trial_deadline if trial_deadline is not None else math.inf
        try:
            print("Scout starting browser.", file=sys.stderr, flush=True)
            with defer_creation_cancellation(deadline):
                self.browser.__enter__()
            policy = self.browser.config["scout_mission"]
            deadline = min(deadline, self.started + policy["research_seconds"] + policy["finalization_seconds"])
            _remaining(deadline)
            print("Scout browser ready (" + self.browser.config["browser"]["mode"] + ").", file=sys.stderr, flush=True)
            with defer_creation_cancellation(deadline):
                self.recovery = RecoveryServer(self.browser)
                self.recovery.start()
            _remaining(deadline)
            environment = [part for key, value in self.browser.scout_environment().items()
                           for part in ("-e", key + "=" + value)]
            command = self.browser.compose + ["run", "--no-deps", "-d", "-T", "--name", self.name,
                "--label", MISSION_LABEL + "=" + self.browser.run, *environment, *self.recovery.scout_options()]
            if control is not None:
                command.extend(["--volume", f"{control.directory}:/tmp/scout-control:ro"])
            command.extend(["--entrypoint", "python", "scout", "-m", "plugins.signal-scout.missions"])
            if self.verbose:
                command.append("--verbose")
            with defer_creation_cancellation(deadline):
                # Cutting Compose short can leave Docker creating the container after cleanup runs.
                checked(command)
            info = self._scout(deadline)
            _remaining(deadline)
            if info is None or not info["State"]["Running"]:
                raise RuntimeError("Scout mission startup failed.")
            launched = info
            payload: _MissionPayload = {"text": self.request.text}
            if control is not None:
                payload["control"] = control.nonce
                if control.mission_id:
                    payload["mission_id"] = control.mission_id
            if discord is not None:
                destination = discord.destination(deadline)
                if destination is not None:
                    payload["discord"] = asdict(destination)
            attached = self._attach(info["Id"], payload, deadline)
            info = self._scout(deadline)
            _remaining(deadline)
            code = 0 if (attached == 0 and info is not None and not info["State"]["Running"]
                         and info["State"]["ExitCode"] == 0) else 1
        except (_DeadlineExpired, subprocess.TimeoutExpired) as error:
            if deadline == trial_deadline and (isinstance(error, _DeadlineExpired) or time.monotonic() >= deadline):
                print("Scout trial deadline reached.", file=sys.stderr, flush=True)
                code = 124
            else:
                print("Partial research report\n\nResearch incomplete. Absolute mission deadline reached.", flush=True)
        except KeyboardInterrupt:
            print("Scout cancellation requested.", file=sys.stderr, flush=True)
            code = 130
        except Exception:
            print("Scout mission failed during startup or execution.", file=sys.stderr, flush=True)
            code = 1
        finally:
            with cleanup_signals():
                try:
                    self.close()
                    cleanup = "succeeded"
                except Exception:
                    print("Scout cleanup failed; inspect owned resources before another run.", file=sys.stderr, flush=True)
                    if code not in (124, 130):
                        code = 1
                    cleanup = "failed"
                if control and control.mission_id:
                    LauncherResult.save(control.directory, self.browser, launched, cleanup)
        print("Scout mission " + ({0: "completed", 124: "timed out", 130: "cancelled"}.get(code, "failed")) + ".",
              file=sys.stderr, flush=True)
        return code

    def close(self) -> None:
        errors = []
        if self.recovery is not None:
            try:
                self.recovery.cancel()
            except Exception as error:
                errors.append(error)
        try:
            info = self._scout()
            if info is not None:
                grace = self.browser.config["scout_lifecycle"]["shutdown_timeout"]
                if info["State"]["Running"]:
                    checked(["docker", "stop", "-t", str(grace), info["Id"]], timeout=grace + DOCKER_COMMAND_TIMEOUT)
                checked(["docker", "rm", info["Id"]])
        except Exception as error:
            errors.append(error)
        if self.child is not None:
            try:
                self.child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.child.terminate()
                try:
                    self.child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.child.kill()
                    self.child.wait(timeout=5)
                errors.append(RuntimeError("Scout foreground client did not stop."))
        recovery_closed = True
        if self.recovery is not None:
            try:
                self.recovery.close()
            except Exception as error:
                recovery_closed = False
                errors.append(error)
        if recovery_closed:
            try:
                self.browser.close()
            except Exception as error:
                errors.append(error)
        if errors:
            raise RuntimeError("Scout cleanup failed.") from None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verbose", action="store_true", help="Stream configured native diagnostics.")
    parser.add_argument("--no-discord", action="store_true", help="Save reports locally without Discord delivery.")
    parser.add_argument("--compose-file", action="append", help="Explicit operator Compose file; repeat in merge order.")
    parser.add_argument("--environment", type=Path, help="Prepared Scout environment; conflicts with explicit Compose/config flags.")
    parser.add_argument("--config", default=None, help="Operator settings captured for this run.")
    parser.add_argument("--trial-deadline", type=float, help=argparse.SUPPRESS)
    parser.add_argument("request", help="Nonempty research request.")
    args = parser.parse_args(argv)
    if args.trial_deadline is not None:
        if not math.isfinite(args.trial_deadline) or args.trial_deadline <= 0:
            parser.error("--trial-deadline must be finite and positive.")
        if time.monotonic() >= args.trial_deadline:
            return 124
    if args.environment and (args.compose_file or args.config):
        parser.error("--environment cannot combine with --compose-file or --config.")
    from environment import ScoutEnvironment
    try:
        environment = ScoutEnvironment.resolve(args.environment, explicit_files=args.compose_file is not None or args.config is not None)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    try:
        request = MissionRequest(args.request)
    except ValueError as error:
        parser.error(str(error))
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        discord = None
        if not args.no_discord and not args.compose_file and (environment is None or environment.source_root == ROOT):
            discord = discord_settings(Path(__file__).with_name(".env.local"),
                                       Path.home() / ".config/signal-scout/config.yaml")
        mission = MissionRun(request, verbose=args.verbose, compose_files=args.compose_file,
                             config_path=args.config, environment=environment)
        if args.trial_deadline is not None:
            return mission.run(discord=discord, trial_deadline=args.trial_deadline)
        return mission.run(discord=discord) if discord is not None else mission.run()
    except KeyboardInterrupt:
        return 130
    except Exception:
        print("Scout mission configuration unavailable or invalid.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
