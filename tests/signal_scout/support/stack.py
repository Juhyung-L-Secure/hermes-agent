from __future__ import annotations

import importlib.util
import json
import subprocess
import textwrap
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypedDict


class PipeOptions(TypedDict, total=False):
    stdin: int
    stdout: int
    stderr: int
    start_new_session: bool


if TYPE_CHECKING:
    from browser_run import BrowserRun


ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ["docker", "compose", "-f", str(ROOT / "docker/signal-scout/compose.yaml")]
_spec = importlib.util.spec_from_file_location("scout_browser_run", ROOT / "docker/signal-scout/browser_run.py")
assert _spec is not None and _spec.loader is not None
lifecycle = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lifecycle)
from environment import ScoutEnvironment, locked


NETWORK_SETTINGS = "import importlib; scout_network=importlib.import_module('scout_runtime.settings').load_settings()['scout_network']; scout_network['gateway']=str(__import__('ipaddress').ip_network(scout_network['subnet'])[1])\n"


class Project(Protocol):
    project: str


class Proxy(Protocol):
    def exec_proxy(self, code: str) -> str: ...


@contextmanager
def helper_changes(environment: ScoutEnvironment) -> Generator[None, None, None]:
    with locked(environment.browser_lock, blocking=False):
        lifecycle.require_idle(environment.project)
        yield


class ScoutStack:

    def __init__(
        self, compose_files: Sequence[Path] | None = None, *, environment: ScoutEnvironment | None = None,
        config_path: Path | None = None,
    ) -> None:
        self.environment = environment or ScoutEnvironment.default(compose_files=compose_files, config_path=config_path)
        self.browser_compose_files = tuple(compose_files or self.environment.compose_files)
        self.browser_config_path = Path(config_path or self.environment.config_path)
        self.compose_command = ['docker', 'compose']
        for path in self.browser_compose_files:
            self.compose_command.extend(['-f', str(path)])
        self.network = self.environment.network
        self.project = self.environment.project

    def image(self, service: str) -> str:
        return json.loads(self.compose('config', '--format', 'json'))['services'][service]['image']

    def compose(self, *args: str, timeout: float = 90, compose_command: list[str] | None = None) -> str:
        result = subprocess.run((compose_command or self.compose_command) + list(args), capture_output=True, text=True, timeout=timeout, check=False)
        assert result.returncode == 0, result.stderr[-4000:]
        return result.stdout.strip()

    def recreate_helpers(self) -> None:
        with helper_changes(self.environment):
            self.compose('up', '-d', '--wait', '--no-build', '--pull', 'never', '--force-recreate',
                         'proxy', 'firewall')

    def probe(
        self, code: str, *options: str, timeout: float = 90, compose_command: list[str] | None = None
    ) -> str:
        return self.compose('run', '--rm', '--no-deps', '-T', *options, '--entrypoint', 'python',
            'scout', '-c', NETWORK_SETTINGS.replace("'scout_runtime.settings'", "'plugins.signal-scout.scout_runtime.settings'") + textwrap.dedent(code), timeout=timeout, compose_command=compose_command)

    def exec_proxy(self, code: str) -> str:
        return self.compose("exec", "-T", "proxy", "python3", "-c", NETWORK_SETTINGS + textwrap.dedent(code))

    def exec_firewall(self, code: str) -> str:
        return self.compose("exec", "-T", "-u", "10000:10000", "firewall", "python3", "-c", NETWORK_SETTINGS + textwrap.dedent(code))

    def browser_run(self, **kwargs: object) -> BrowserRun:
        kwargs.setdefault('compose_files', self.browser_compose_files)
        kwargs.setdefault('config_path', self.browser_config_path)
        return lifecycle.BrowserRun(**kwargs)

    def browser_probe(
        self, code: str, *options: str, timeout: float = 90, run: BrowserRun | None = None
    ) -> str:
        if run is None:
            with self.browser_run() as owned:
                return self.browser_probe(code, *options, timeout=timeout, run=owned)
        env = [value for key, setting in run.scout_environment().items() for value in ("-e", key + "=" + setting)]
        return self.probe(code, *env, *options, timeout=timeout, compose_command=run.compose)
