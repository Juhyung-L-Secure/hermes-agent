
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import fcntl
import importlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from typing import TYPE_CHECKING, Literal, NotRequired, Self, TypedDict, cast
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "plugins/signal-scout"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_diagnostics import BrowserDiagnostics
from repair_server import OwnershipError, RepairStopped

if TYPE_CHECKING:
    from environment import ScoutEnvironment
    from scout_runtime import settings
    from scout_runtime.browser import wayland
    from scout_runtime.settings import ScoutSettings
else:
    settings = importlib.import_module("scout_runtime.settings")
    wayland = importlib.import_module("scout_runtime.browser.wayland")

CONFIG = Path(__file__).with_name("config.yaml")
COMPOSE = Path(__file__).with_name("compose.yaml")
RUN_LABEL = "io.signal-scout.browser-run"
DOCKER_COMMAND_TIMEOUT = 60


class _Service(TypedDict):
    image: str
    logging: NotRequired[dict[str, dict[str, str]]]
    tmpfs: NotRequired[list[str]]
    volumes: NotRequired[list[dict[str, str]]]


class _ComposeModel(TypedDict):
    name: str
    services: dict[str, _Service]
    networks: dict[str, dict[str, str]]
    volumes: dict[str, dict[str, str]]


class _Config(TypedDict):
    Labels: dict[str, str]
    User: str


class _LogConfig(TypedDict):
    Type: str
    Config: dict[str, str]


class _HostConfig(TypedDict):
    Memory: int
    MemorySwap: int
    NanoCpus: int
    CpuQuota: int
    CpusetCpus: str
    PidsLimit: int
    ReadonlyRootfs: bool
    CapDrop: list[str]
    CapAdd: list[str] | None
    Privileged: bool
    PortBindings: dict[str, list[dict[str, str]]] | None
    SecurityOpt: list[str]
    LogConfig: _LogConfig
    NetworkMode: str
    PidMode: str
    VolumesFrom: list[str] | None
    Tmpfs: dict[str, str]


class _Mount(TypedDict):
    Type: str
    Name: NotRequired[str]
    Source: str
    Destination: str
    RW: bool


class _State(TypedDict):
    Running: bool
    Status: str
    ExitCode: int
    OOMKilled: bool
    Error: str
    StartedAt: NotRequired[str]
    FinishedAt: NotRequired[str]
    Health: NotRequired[dict[str, str]]


class ContainerSnapshot(TypedDict):
    State: _State


class ContainerInfo(ContainerSnapshot):
    Id: str
    Name: str
    Image: str
    Config: _Config
    HostConfig: _HostConfig
    Mounts: list[_Mount]
    NetworkSettings: dict[str, dict[str, dict[str, str]]]


@dataclass(frozen=True)
class _PendingCreate:
    name: str
    not_started: bool = False


def checked(command: Sequence[str], timeout: float = DOCKER_COMMAND_TIMEOUT) -> str:
    """Run a bounded host command without disclosing raw container output on failure."""
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError("Scout container operation failed.")
    return result.stdout.strip()


class BrowserRun:
    """Serialize ownership, verify readiness, and remove only this run's container.

    The context is also the integration-test lifecycle. Optional Compose files
    apply explicit test/operator configurations; none is a fallback source.
    """

    def __init__(
        self, compose_files: Sequence[str | Path] | None = None, config_path: str | Path | None = None, *,
        environment: "ScoutEnvironment | None" = None, restore_helpers: bool = False, verbose: bool = False,
    ) -> None:
        if environment is not None:
            if compose_files is not None or config_path is not None:
                raise ValueError('Choose a Scout environment or explicit Compose/config files.')
            if environment.worker_id:
                environment.check_networks()
            compose_files, config_path = environment.compose_files, environment.config_path
        else:
            compose_files, config_path = compose_files or (COMPOSE,), config_path or CONFIG
        self.config_path = Path(config_path).absolute()
        self.compose = ["docker", "compose"]
        for path in compose_files:
            self.compose += ["-f", str(path)]
        self.model: _ComposeModel = json.loads(checked(self.compose + ["config", "--format", "json"]))
        self._base_compose = self.compose[:]
        self.project = self.model["name"]
        self.run = uuid.uuid4().hex
        self.container: str | _PendingCreate | None = None
        self.image_id: str | None = None
        self.endpoint: str | None = None
        self.generation = 1
        self.lock: int | None = None
        self.restore_helpers = restore_helpers
        self._helper_state: dict[str, bool] | None = None
        self._verbose = verbose
        self._diagnostics: BrowserDiagnostics | None = None
        self._config_override: Path | None = None

    def _slot_path(self) -> Path:
        if not re.fullmatch('[a-z0-9][a-z0-9_-]*', self.project):
            raise ValueError('Invalid Scout project identity.')
        return Path.home().resolve() / '.local' / 'state' / 'signal-scout' / self.project / 'config.yaml'

    def _capture_configuration(self) -> None:
        with os.fdopen(os.open(self.config_path, os.O_RDONLY | os.O_NONBLOCK), 'rb') as handle:
            before = os.fstat(handle.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ValueError('Invalid Scout operating settings.')
            contents = handle.read()
            after = os.fstat(handle.fileno())
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError('Scout operating settings changed during capture.')
        config = settings.parse_settings(contents)
        display = wayland.resolve_wayland() if config['browser']['mode'] == 'headed' else None
        slot = self._slot_path()
        directory = Path.home().resolve()
        for index, part in enumerate(('.local', 'state', 'signal-scout', self.project)):
            directory /= part
            directory.mkdir(mode=0o700, exist_ok=True)
            metadata = directory.lstat()
            if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid()
                    or index >= 2 and metadata.st_mode & 0o077):
                raise ValueError('Unsafe Scout configuration directory.')
        with tempfile.NamedTemporaryFile(dir=slot.parent, prefix='.config-', delete=False) as handle:
            temporary = Path(handle.name)
            try:
                handle.write(contents)
                handle.flush()
                os.fchmod(handle.fileno(), 0o444)
                os.fsync(handle.fileno())
                temporary.replace(slot)
            finally:
                temporary.unlink(missing_ok=True)
        self.config = config
        with tempfile.NamedTemporaryFile(mode='w', dir=slot.parent, prefix='.compose-', suffix='.json', delete=False) as handle:
            self._config_override = Path(handle.name)
            override: dict[str, object] = {'configs': {'scout-operating': {'file': str(slot)}}}
            if display is not None:
                override['services'] = {'browser': {'volumes': [display.mount()]}}
            json.dump(override, handle)
        self.compose = self._base_compose + ['-f', str(self._config_override)]

    def inspect_helper(self, service: str, *, deadline: float | None = None) -> ContainerInfo | None:
        def remaining() -> float:
            return DOCKER_COMMAND_TIMEOUT if deadline is None else self._remaining(deadline, lambda: False)

        identifier = checked(self.compose + ["ps", "-a", "-q", service], timeout=remaining())
        if not identifier:
            return None
        if not re.fullmatch("[0-9a-f]{64}", identifier):
            raise RuntimeError("Helper ownership verification failed.")
        info = json.loads(checked(["docker", "inspect", identifier], timeout=remaining()))[0]
        labels = info["Config"]["Labels"]
        if (info["Id"] != identifier or labels.get("com.docker.compose.project") != self.project
                or labels.get("com.docker.compose.service") != service):
            raise RuntimeError("Helper ownership verification failed.")
        return info

    def _restore_helpers(self) -> None:
        if self._helper_state is None:
            return
        errors = []
        try:
            for service, running in self._helper_state.items():
                try:
                    info = self.inspect_helper(service)
                    if running and (info is None or not info["State"]["Running"]):
                        checked(self.compose + ["up", "-d", "--wait", '--no-build', '--pull', 'never', service])
                except Exception as error:
                    errors.append(error)
            for service, running in self._helper_state.items():
                try:
                    info = self.inspect_helper(service)
                    if not running and info is not None and info["State"]["Running"]:
                        grace = self.config["scout_lifecycle"]["shutdown_timeout"]
                        checked(["docker", "stop", "-t", str(grace), info["Id"]],
                                timeout=grace + DOCKER_COMMAND_TIMEOUT)
                except Exception as error:
                    errors.append(error)
        finally:
            self._helper_state = None
        if errors:
            raise RuntimeError("Scout helper restoration failed.") from None

    def start_helpers(self) -> None:
        """Install browser policy and start its proxy before creating the browser."""
        if self.lock is None:
            raise RuntimeError('Scout helper startup requires run ownership.')
        checked(self.compose + ['up', '-d', '--wait', '--no-build', '--pull', 'never',
                                '--force-recreate', 'proxy', 'firewall'])
        for service in ("proxy", "firewall"):
            info = self.inspect_helper(service)
            if (info is None or not info['State']['Running']
                    or info['State'].get('Health', {}).get('Status') != 'healthy'):
                raise RuntimeError('Scout helper startup failed.')

    def inspect_owned(self, *, timeout: float = DOCKER_COMMAND_TIMEOUT) -> ContainerInfo:
        """Bind every readiness/cleanup operation to exact Docker ID and owner labels."""
        return self.inspect_container(self.container, timeout=timeout)

    def inspect_container(self, identifier: str | _PendingCreate | None, *, timeout: float = DOCKER_COMMAND_TIMEOUT) -> ContainerInfo:
        if not isinstance(identifier, str) or not re.fullmatch("[0-9a-f]{64}", identifier):
            raise OwnershipError("Browser ownership verification failed.")
        info = json.loads(checked(["docker", "inspect", identifier], timeout=timeout))[0]
        labels = info.get("Config", {}).get("Labels") or {}
        if (info.get("Id") != identifier or labels.get("com.docker.compose.project") != self.project
                or labels.get("com.docker.compose.service") != "browser" or labels.get(RUN_LABEL) != self.run):
            raise OwnershipError("Browser ownership verification failed.")
        return info

    def _new_diagnostics(self, identifier: str | None, *, deadline: float | None = None) -> BrowserDiagnostics:
        return BrowserDiagnostics(_DiagnosticOwner(self, identifier, deadline), self._verbose)

    @property
    def repair_cleanup_timeout(self) -> int:
        bounds = self.config['scout_lifecycle']
        return bounds['shutdown_timeout'] * 2 + bounds['control_connect_timeout'] * 2 + 2

    @staticmethod
    def _remaining(deadline: float, cancelled: Callable[[], bool]) -> float:
        remaining = deadline - time.monotonic()
        if cancelled() or remaining <= 0:
            raise RepairStopped('Browser repair stopped.')
        return remaining

    @property
    def creation_pending(self) -> bool:
        return isinstance(self.container, _PendingCreate)

    def recovery_status(self, deadline: float, cancelled: Callable[[], bool]) -> str | None:
        remaining = self._remaining(deadline, cancelled)
        if self.container is None or isinstance(self.container, _PendingCreate):
            return None
        info = self.inspect_container(self.container, timeout=remaining)
        self._remaining(deadline, cancelled)
        return self.endpoint if info['State']['Running'] else None

    def _attempted_container(self, name: str, timeout: float) -> str | None:
        return checked(['docker', 'ps', '-aq', '--no-trunc',
            '--filter', 'name=^/' + re.escape(name) + '$',
            '--filter', 'label=com.docker.compose.project=' + self.project,
            '--filter', 'label=com.docker.compose.service=browser',
            '--filter', 'label=' + RUN_LABEL + '=' + self.run], timeout=timeout) or None

    def _resolve_pending_create(self, deadline: float, cancelled: Callable[[], bool]) -> str | None:
        pending = cast(_PendingCreate, self.container)
        if pending.not_started:
            self.container = None
            return
        identifier = self._attempted_container(pending.name, self._remaining(deadline, cancelled))
        if identifier is not None:
            info = self.inspect_container(identifier, timeout=self._remaining(deadline, cancelled))
            if info.get('Name') != '/' + pending.name:
                raise OwnershipError('Browser ownership verification failed.')
        else:
            raise RuntimeError('Browser creation completion remains unknown.')
        self.container = identifier
        return identifier

    def _create_browser(self, name: str, *, timeout: float = DOCKER_COMMAND_TIMEOUT) -> str:
        self.container = _PendingCreate(name)
        try:
            identifier = checked(self.compose + ['run', '--no-deps', '-d', '--name', name,
                '--label', RUN_LABEL + '=' + self.run, 'browser'], timeout=timeout)
        except (FileNotFoundError, PermissionError):
            self.container = _PendingCreate(name, not_started=True)
            raise
        if not re.fullmatch('[0-9a-f]{64}', identifier):
            raise RuntimeError('Browser creation identity unavailable.')
        self.container = identifier
        return identifier

    @property
    def _run_diagnostics(self) -> BrowserDiagnostics:
        return cast(BrowserDiagnostics, self._diagnostics)

    def settle_creation(self, deadline: float) -> None:
        if isinstance(self.container, _PendingCreate):
            identifier = self._resolve_pending_create(deadline, lambda: False)
            if identifier is not None:
                self._run_diagnostics.close()
                self._remaining(deadline, lambda: False)
                self._diagnostics = self._new_diagnostics(identifier, deadline=deadline)
                self._diagnostics.start_host()

    def ensure_repair_diagnostics(self, deadline: float) -> None:
        diagnostics = self._run_diagnostics
        if diagnostics.worker is None or diagnostics.closed:
            diagnostics.close()
            self._remaining(deadline, lambda: False)
            identifier = self.container if isinstance(self.container, str) else None
            self._diagnostics = self._new_diagnostics(identifier, deadline=deadline)
            self._diagnostics.start_host()

    def report_repair_failure(self, phase: str, error: str, *, diagnostics: BrowserDiagnostics | None = None) -> None:
        (self._run_diagnostics if diagnostics is None else diagnostics).capture(phase,
            error=f'Browser repair generation={self.generation} phase={phase}.\n{error}')

    def _retire(
        self, identifier: str, diagnostics: BrowserDiagnostics, deadline: float, cancelled: Callable[[], bool],
        *, close_diagnostics: bool = True,
    ) -> None:
        reserve = min(self.config['scout_lifecycle']['shutdown_timeout'],
                      max(0, (deadline - time.monotonic()) / 2))
        deadline -= reserve
        info = self.inspect_container(identifier, timeout=self._remaining(deadline, cancelled))
        diagnostics.capture('pre_stop', info)
        if info['State']['Running']:
            remaining = self._remaining(deadline, cancelled)
            grace = min(int(self.config['scout_lifecycle']['shutdown_timeout']), max(0, int(remaining - 1)))
            checked(['docker', 'stop', '-t', str(grace), identifier], timeout=remaining)
        info = self.inspect_container(identifier, timeout=self._remaining(deadline, cancelled))
        diagnostics.capture('after_stop_attempt', info)
        checked(['docker', 'rm', identifier], timeout=self._remaining(deadline, cancelled))
        if close_diagnostics:
            diagnostics.close()

    def replace_owned(
        self, expected_generation: int, deadline: float, cancelled: Callable[[], bool], publish: Callable[[str], None],
    ) -> tuple[Literal["ready"], None] | tuple[Literal["rejected"], Literal["stale_generation"]]:
        if expected_generation != self.generation:
            return 'rejected', 'stale_generation'
        self._remaining(deadline, cancelled)
        if isinstance(self.container, _PendingCreate):
            self.settle_creation(deadline)
        previous, previous_diagnostics = cast(str | None, self.container), self._run_diagnostics
        if previous is not None:
            self.inspect_container(previous, timeout=self._remaining(deadline, cancelled))
        self.generation += 1
        self.endpoint = None
        candidate = None
        diagnostics = None
        name = f'{self.project}-browser-{self.run}-{self.generation}'
        phase = 'repair_retire'
        try:
            if previous is not None:
                self._retire(previous, previous_diagnostics, deadline, cancelled, close_diagnostics=False)
                self.container = None
            self._remaining(deadline, cancelled)
            phase = 'repair_create'
            try:
                candidate = self._create_browser(name, timeout=self._remaining(deadline, cancelled))
            except Exception:
                candidate = self._resolve_pending_create(time.monotonic() +
                    self.config['scout_lifecycle']['control_connect_timeout'], lambda: False)
                raise
            self.inspect_container(candidate, timeout=self._remaining(deadline, cancelled))
            self.container = candidate
            diagnostics = self._new_diagnostics(candidate, deadline=deadline)
            previous_diagnostics.close()
            self._diagnostics = diagnostics
            diagnostics.start()
            phase = 'repair_readiness'
            while True:
                remaining = self._remaining(deadline, cancelled)
                info = self.inspect_container(candidate, timeout=remaining)
                if not info['State']['Running']:
                    raise RuntimeError('Browser replacement exited.')
                result = subprocess.run(['docker', 'exec', candidate, 'python3', '-m',
                    'scout_runtime.browser.chromium', '--status'], capture_output=True, text=True,
                    timeout=min(self._remaining(deadline, cancelled),
                                self.config['scout_lifecycle']['control_connect_timeout'] + 1))
                if result.returncode == 0:
                    endpoint = json.loads(result.stdout)['endpoint']
                    parsed = urlsplit(endpoint)
                    network = self.config['scout_network']
                    if (parsed.scheme != 'ws' or parsed.hostname != network['browser_address']
                            or parsed.port != network['relay_port'] or parsed.username is not None
                            or parsed.password is not None or parsed.query or parsed.fragment
                            or not re.fullmatch('/devtools/browser/[A-Za-z0-9-]+', parsed.path)):
                        raise OwnershipError('Browser control ownership verification failed.')
                    phase = 'repair_publish'
                    publish(endpoint)
                    if info.get('Image') != self.image_id:
                        self.image_id = None
                    diagnostics.owner = _DiagnosticOwner(self, candidate)
                    return 'ready', None
                time.sleep(min(0.05, self._remaining(deadline, cancelled)))
        except Exception:
            self.report_repair_failure(phase, traceback.format_exc())
            try:
                if candidate is not None:
                    cleanup_deadline = time.monotonic() + self.repair_cleanup_timeout
                    diagnostics = diagnostics or self._new_diagnostics(candidate)
                    self.container, self._diagnostics = candidate, diagnostics
                    self._retire(candidate, diagnostics, cleanup_deadline, lambda: False)
                    self.container = None
            except Exception:
                error = traceback.format_exc()
                self.report_repair_failure('repair_cleanup', error)
                if previous_diagnostics is not self._diagnostics:
                    self.report_repair_failure('repair_cleanup', error, diagnostics=previous_diagnostics)
                raise
            raise
        finally:
            if not isinstance(self.container, _PendingCreate):
                previous_diagnostics.close()

    def __enter__(self) -> Self:
        path = Path(tempfile.gettempdir()) / (self.project + ".browser.lock")
        self.lock = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.lock)
            self.lock = None
            raise RuntimeError("Another Scout browser run is active.") from None
        try:
            existing = checked(["docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=" + self.project,
                                "--filter", "label=com.docker.compose.service=browser"])
            if existing:
                raise RuntimeError("Existing Scout browser requires operator inspection.")
            existing = checked(["docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=" + self.project,
                                "--filter", "label=com.docker.compose.service=scout"])
            if existing:
                raise RuntimeError("Existing Scout mission requires operator inspection.")
            self._capture_configuration()
            if self.restore_helpers:
                snapshot = {}
                for service in ("firewall", "proxy"):
                    info = self.inspect_helper(service)
                    snapshot[service] = bool(info and info["State"]["Running"])
                self._helper_state = snapshot
            self._diagnostics = self._new_diagnostics(None)
            self.start_helpers()
            name = self.project + "-browser-active"
            try:
                identifier = self._create_browser(name)
            except BaseException:
                # Compose can create then fail to start without returning its ID.
                # Resolve only this attempted owner, never an existing/foreign run.
                identifier = self._resolve_pending_create(time.monotonic() + DOCKER_COMMAND_TIMEOUT, lambda: False)
                if identifier:
                    self._diagnostics = self._new_diagnostics(identifier)
                    self._diagnostics.start()
                raise
            self._diagnostics = self._new_diagnostics(identifier)
            self._diagnostics.start()
            deadline = time.monotonic() + self.config["scout_lifecycle"]["startup_timeout"]
            while time.monotonic() < deadline:
                info = self.inspect_owned()
                if not info["State"]["Running"]:
                    raise RuntimeError("Browser startup failed.")
                result = subprocess.run(["docker", "exec", identifier, "python3", "-m", "scout_runtime.browser.chromium", "--status"],
                                        capture_output=True, text=True,
                                        timeout=self.config["scout_lifecycle"]["control_connect_timeout"] + 1)
                if result.returncode == 0:
                    record = json.loads(result.stdout)
                    self.endpoint = record["endpoint"]
                    self.image_id = info.get("Image")
                    return self
                time.sleep(0.05)
            raise RuntimeError("Browser startup timeout.")
        except BaseException:
            if self._diagnostics is not None:
                self._diagnostics.capture('startup_failure', error=traceback.format_exc())
            self.close()
            raise

    def scout_environment(self) -> dict[str, str]:
        """Provide native CDP override only after binding this run to its owned browser."""
        info = self.inspect_owned()
        if not info["State"]["Running"] or self.endpoint is None:
            raise RuntimeError("Browser control unavailable.")
        return {"BROWSER_CDP_URL": self.endpoint}

    def close(self) -> None:
        """Remove exact owned browser, optionally restore helpers; retain images/volumes."""
        if isinstance(self.container, _PendingCreate):
            self.settle_creation(time.monotonic() + self.repair_cleanup_timeout)
        try:
            identifier = cast(str | None, self.container)
            if identifier is not None:
                diagnostics = self._run_diagnostics
                try:
                    info = self.inspect_owned()
                except Exception:
                    diagnostics.capture('pre_stop')
                    raise
                diagnostics.capture('pre_stop', info)
                grace = self.config["scout_lifecycle"]["shutdown_timeout"]
                try:
                    checked(["docker", "stop", "-t", str(grace), identifier],
                            timeout=grace + DOCKER_COMMAND_TIMEOUT)
                finally:
                    diagnostics.capture('after_stop_attempt')
                    diagnostics.close()
                checked(["docker", "rm", identifier])
                self.container = None
        finally:
            try:
                if self._diagnostics is not None:
                    self._diagnostics.close()
            finally:
                if self.container is None:
                    try:
                        self._restore_helpers()
                    finally:
                        try:
                            if self._config_override is not None:
                                self._config_override.unlink(missing_ok=True)
                                self._config_override = None
                                self.compose = self._base_compose[:]
                        finally:
                            if self.lock is not None:
                                os.close(self.lock)
                                self.lock = None

    def __exit__(self, *_: object) -> None:
        self.close()


@dataclass(frozen=True)
class _DiagnosticOwner:
    source: BrowserRun
    container: str | None
    deadline: float | None = None

    @property
    def config(self) -> "ScoutSettings":
        return self.source.config

    @property
    def run(self) -> str:
        return self.source.run

    @property
    def project(self) -> str:
        return self.source.project

    def inspect_owned(self, *, timeout: float = DOCKER_COMMAND_TIMEOUT) -> ContainerInfo:
        if self.deadline is not None:
            timeout = min(timeout, self.source._remaining(self.deadline, lambda: False))
        return self.source.inspect_container(self.container, timeout=timeout)

    def inspect_helper(self, service: str) -> ContainerInfo | None:
        if self.deadline is None:
            return self.source.inspect_helper(service)
        return self.source.inspect_helper(service, deadline=self.deadline)
