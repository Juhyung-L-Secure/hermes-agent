from __future__ import annotations

import json
import os
import runpy
import signal
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from tests.signal_scout.support.stack import ScoutEnvironment


ROOT = Path(__file__).resolve().parents[3]
ENTRY = ROOT / 'docker/signal-scout/browser_smoke.py'


@pytest.fixture
def smoke_environment(tmp_path: Path) -> Path:
    worker = uuid.uuid4()
    path = tmp_path / 'environment.json'
    path.write_text(json.dumps({
        'schema_version': 1, 'worker_id': str(worker), 'engine_id': 'fixture-engine',
        'project': 'scout-worker-' + worker.hex, 'path': str(path), 'source_root': str(tmp_path),
        'compose_files': [str(tmp_path / 'owned.yaml')], 'config_path': str(tmp_path / 'config.yaml'),
        'restricted_subnet': '172.30.250.0/29', 'outbound_subnet': '172.30.250.8/29',
        'public_subnet': '11.203.247.0/29', 'public6_subnet': '2606:4700:ffff:fffe::/64',
    }))
    return path


@pytest.mark.parametrize('outcome', ['success', 'command_failure', 'SIGINT', 'SIGTERM'])
def test_SR_005_operator_smoke_uses_owned_run_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], outcome: str, smoke_environment: Path
) -> None:
    entry = runpy.run_path(str(ENTRY))
    state = []
    handlers = {}
    run = SimpleNamespace(
        compose=['docker', 'compose', '-f', 'owned.yaml'],
        config={'scout_lifecycle': {'smoke_timeout': 83}},
        scout_environment=lambda: {'BROWSER_CDP_URL': 'ws://owned-browser'},
    )

    class OwnedRun:
        def __init__(self, *, environment: ScoutEnvironment, restore_helpers: bool) -> None:
            assert environment.path == smoke_environment
            assert restore_helpers is False

        def __enter__(self) -> SimpleNamespace:
            state.append('entered')
            return run

        def __exit__(self, *_: object) -> None:
            state.append('closed')

    def checked(command: list[str], timeout: float) -> str:
        state.append((command, timeout))
        if outcome == 'command_failure':
            raise RuntimeError('fixture command failed')
        if outcome in ('SIGINT', 'SIGTERM'):
            handlers[getattr(signal, outcome)](None, None)
        return '{"success":true,"sandbox":"verified","observation":"completed"}'

    monkeypatch.setitem(entry['main'].__globals__, 'BrowserRun', OwnedRun)
    monkeypatch.setitem(entry['main'].__globals__, 'checked', checked)
    monkeypatch.setattr(signal, 'signal', lambda sig, handler: handlers.update({sig: handler}))
    monkeypatch.setattr(sys, 'argv', [str(ENTRY), '--environment', str(smoke_environment), 'https://example.com'])
    if outcome == 'success':
        entry['main']()
        assert json.loads(capsys.readouterr().out) == {
            'success': True, 'sandbox': 'verified', 'observation': 'completed',
        }
    else:
        with pytest.raises(RuntimeError if outcome == 'command_failure' else KeyboardInterrupt):
            entry['main']()
        assert capsys.readouterr().out == ''
    assert state == [
        'entered',
        (['docker', 'compose', '-f', 'owned.yaml', 'run', '--rm', '--no-deps', '-T',
          '-e', 'BROWSER_CDP_URL=ws://owned-browser', 'scout', 'browser-smoke', 'https://example.com'], 83),
        'closed',
    ]


@pytest.mark.parametrize('args,code', [(['--help'], 0), ([], 2), (['https://example.com', 'extra'], 2)])
def test_SR_005_operator_smoke_parses_args_from_another_directory(
    tmp_path: Path, args: list[str], code: int
) -> None:
    result = subprocess.run([sys.executable, str(ENTRY), *args], cwd=tmp_path,
                            capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == code
    if code == 0:
        assert result.stdout.startswith(f'usage: {ENTRY.name} [-h] [--environment ENVIRONMENT] url\n')
        assert result.stderr == ''
    else:
        assert result.stdout == ''
        assert result.stderr == 'Invalid Scout smoke command.\n'


def test_SR_005_operator_smoke_runtime_failure_keeps_generic_exit(
    tmp_path: Path, smoke_environment: Path
) -> None:
    docker = tmp_path / 'docker'
    docker.write_text('#!/bin/sh\necho "$1" > docker-command\nexit 17\n')
    docker.chmod(0o700)
    result = subprocess.run([sys.executable, str(ENTRY), '--environment', str(smoke_environment),
                             'https://example.com'], cwd=tmp_path,
                            env={**os.environ, 'PATH': str(tmp_path), 'HOME': str(tmp_path),
                                 'HERMES_HOME': str(tmp_path)},
                            capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == 1
    assert (tmp_path / 'docker-command').read_text().strip() == 'info'
    assert result.stdout == ''
    assert result.stderr == 'Scout browser run failed; inspect owned container if cleanup could not finish.\n'
