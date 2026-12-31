from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from types import SimpleNamespace
from typing import TextIO
from unittest.mock import Mock

import pytest

import browser_run
import browser_smoke
from environment import locked
from tests.signal_scout.support.stack import ROOT, ScoutEnvironment, lifecycle


@pytest.mark.parametrize('owner', ['browser', 'tests'])
def test_BT_007_project_locks_span_temporary_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str,
) -> None:
    monkeypatch.setenv('HOME', str(tmp_path))
    environment = ScoutEnvironment.default()
    other_temp = tmp_path / 'child'
    other_temp.mkdir()

    def probe() -> None:
        result = subprocess.run([sys.executable, '-c', '''
from dataclasses import replace
import json
import worker_env
from environment import ScoutEnvironment

worker_env.command = lambda args: ''
selected = ScoutEnvironment.default()
results = []
for environment in (selected, replace(selected, project='other', worker_id='other')):
    try:
        worker_env.stop(environment)
    except RuntimeError as error:
        results.append(str(error))
    else:
        results.append('free')
print(json.dumps(results))
'''], cwd=ROOT / 'docker/signal-scout', text=True, capture_output=True, check=True, timeout=20,
                                env={**os.environ, 'TMPDIR': str(other_temp)})
        assert json.loads(result.stdout) == ['Selected Scout environment is in use.', 'free']

    if owner == 'tests':
        with locked(environment.test_lock):
            probe()
    else:
        run = lifecycle.BrowserRun(environment=environment)
        monkeypatch.setattr(lifecycle, 'checked', lambda *args, **kwargs: '')

        def before_helpers() -> None:
            probe()
            raise RuntimeError('Probe completed')

        monkeypatch.setattr(run, 'start_helpers', before_helpers)
        with pytest.raises(RuntimeError, match='Probe completed'):
            run.__enter__()


@pytest.mark.parametrize('action', ['status', 'smoke'])
def test_BT_007_verification_never_stops_another_runs_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    spec = importlib.util.spec_from_file_location('verify', ROOT / '.agents/skills/verify-scout/scripts/verify.py')
    assert spec and spec.loader
    verify = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verify)
    monkeypatch.setenv('HOME', str(tmp_path))
    environment = ScoutEnvironment.default()
    evidence = tmp_path / 'evidence'
    other = [{'service': name, 'id': 'other-' + name, 'running': True}
             for name in ('browser', 'scout', 'firewall', 'proxy')]
    services = []
    stops = []
    started = False

    def docker(args: list[str], **kwargs: object) -> str:
        nonlocal started
        if args[-3:] == ['config', '--format', 'json']:
            return json.dumps({'name': environment.project, 'services': {}})
        if args[:3] == ['docker', 'ps', '-aq']:
            return ''
        if args[:2] == ['docker', 'stop']:
            with pytest.raises(RuntimeError, match='in use'):
                with locked(environment.browser_lock, blocking=False):
                    pytest.fail('Stopped helpers without browser ownership')
            stops.append(args[-1])
            started = False
            return ''
        pytest.fail(str(args))

    def partial_start(run: browser_run.BrowserRun) -> None:
        nonlocal started
        started = True
        raise RuntimeError('Partial startup')

    def operate(
        args: list[str], *, cwd: Path, stdout: TextIO, stderr: TextIO, check: bool,
    ) -> subprocess.CompletedProcess[bytes]:
        assert not check
        if action == 'status':
            assert args[-6:] == ['run', '--rm', '--no-deps', '-T', 'scout', 'status']
            json.dump({'plugin': 'signal-scout', 'version': '1', 'readiness': {
                'status': 'ready', 'research': 'not_implemented', 'research_security': 'not_implemented'}}, stdout)
        else:
            assert Path(args[1]) == ROOT / 'docker/signal-scout/browser_smoke.py'
            with pytest.raises(RuntimeError, match='Partial startup'):
                browser_smoke.main(args[2:])
        services.extend(other)
        return subprocess.CompletedProcess(args, int(action == 'smoke'))

    monkeypatch.setattr(verify, 'provenance', lambda root: {})
    monkeypatch.setattr(verify, 'inventory', lambda project: services.copy())
    monkeypatch.setattr(verify, 'volumes', lambda project: ['retained'])
    monkeypatch.setattr(verify, 'subprocess', SimpleNamespace(run=operate))
    monkeypatch.setattr(verify.lifecycle, 'checked', docker)
    monkeypatch.setattr(browser_run, 'checked', docker)
    monkeypatch.setattr(browser_run.BrowserRun, 'start_helpers', partial_start)
    monkeypatch.setattr(browser_run.BrowserRun, '_new_diagnostics', Mock())
    monkeypatch.setattr(browser_run.BrowserRun, 'inspect_helper', lambda run, service:
                        {'Id': 'our-firewall', 'State': {'Running': started}} if service == 'firewall' else None)
    monkeypatch.setattr(ScoutEnvironment, 'resolve', lambda path: environment)
    monkeypatch.setattr(signal, 'signal', lambda *args: None)
    args = argparse.Namespace(evidence_dir=evidence, action=action, url='https://example.com')
    assert verify.prove(args, environment) == 1
    receipt = json.loads((evidence / 'receipt.json').read_text())
    assert receipt['exit_code'] == int(action == 'smoke')
    assert receipt['after'] == other
    assert receipt['cleanup_checks']['no_new_scout_or_browser'] is False
    assert stops == (['our-firewall'] if action == 'smoke' else [])
