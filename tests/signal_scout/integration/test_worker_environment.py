from __future__ import annotations

import importlib
import importlib.util
import ipaddress
import json
import os
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
import yaml

from discord_session import View
from mission_archive import Checkout, MissionArchive
from tests.signal_scout.support.stack import ROOT, ScoutEnvironment, ScoutStack, lifecycle

if TYPE_CHECKING:
    from scout_runtime.mission import MissionRequest

environments = importlib.import_module('environment')


def temporary_worker(tmp_path: Path, name: str, *, object_format: str | None = None) -> Path:
    root = tmp_path / name
    root.mkdir()
    subprocess.run(['git', 'init', '-q', '-b', name, *(['--object-format=' + object_format] if object_format else []), str(root)], check=True)
    directory = root / 'docker/signal-scout'
    directory.mkdir(parents=True)
    config = yaml.safe_load((ROOT / 'docker/signal-scout/config.yaml').read_text())
    config['scout_proxy']['idle_timeout'] = 29
    (directory / 'config.yaml').write_text(yaml.safe_dump(config))
    (directory / 'compose.yaml').write_text(yaml.safe_dump({'name': 'signal-scout-bootstrap',
        'services': {key: {'image': 'example-' + key + ':local', 'networks': {'outbound': {}}, 'configs': [{'source': 'scout-operating', 'target': '/opt/scout/config.yaml'}]} for key in ('scout', 'proxy', 'firewall', 'browser')},
        'configs': {'scout-operating': {'file': './config.yaml'}},
        'networks': {'restricted': {'internal': True, 'ipam': {'config': [{'subnet': '172.30.242.0/29'}]}}, 'outbound': {}},
        'volumes': {'scout-auth': {}, 'scout-logs': {}}}))
    subprocess.run(['git', '-C', str(root), 'add', 'docker'], check=True)
    subprocess.run(['git', '-C', str(root), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'fixture'], check=True)
    descriptor = tmp_path / (name + '.json')
    value = {'schema_version': 1, 'worker_id': str(uuid.uuid4()), 'repository_id': 'test-repository',
             'git_common_dir': str(root / '.git'), 'name': name, 'branch': name, 'worktree': str(root),
             'initial_commit': subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()}
    descriptor.write_text(json.dumps(value))
    return descriptor


@pytest.fixture
def offline_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('XDG_STATE_HOME', raising=False)
    original_command = environments.command
    def command(argv: list[str], *, cwd: str | Path | None = None, timeout: float = 60) -> str:
        if argv[:2] == ['docker', 'info']:
            return 'fixture-engine'
        return original_command(argv, cwd=cwd, timeout=timeout)
    monkeypatch.setattr(environments, 'command', command)
    monkeypatch.setattr(environments, 'occupied_networks', list)
    monkeypatch.setattr(environments, 'own_network_ids', lambda _: [])


@pytest.mark.parametrize('capture_first', [False, True])
def test_BT_007_clean_home_supports_worker_capture_and_archive(
    tmp_path: Path, offline_engine: None, capture_first: bool,
) -> None:
    descriptor = temporary_worker(tmp_path, 'first')
    mask = os.umask(0o022)
    try:
        if capture_first:
            default = lifecycle.BrowserRun()
            default._capture_configuration()
            default.close()
        environment = environments.prepare(descriptor)
        run = lifecycle.BrowserRun(environment=environment)
        run._capture_configuration()
        run.close()
        archive = MissionArchive.begin(environment, View('starting', 'Read the timetable.', run=run.run), Checkout())
    finally:
        os.umask(mask)
    assert archive is not None
    root = tmp_path / '.local/state/signal-scout'
    assert root.stat().st_mode & 0o777 == 0o700
    assert (root / environment.project / 'config.yaml').read_bytes() == environment.config_path.read_bytes()
    receipt = root / 'mission-reviews' / environment.project / run.run / 'receipt.json'
    assert json.loads(receipt.read_text())['mission_id'] == run.run


def test_BT_007_existing_public_state_is_refused(tmp_path: Path, offline_engine: None) -> None:
    root = tmp_path / '.local/state/signal-scout'
    root.mkdir(parents=True)
    root.chmod(0o755)
    with pytest.raises(ValueError, match='Unsafe Scout'):
        environments.prepare(temporary_worker(tmp_path, 'first'))
    assert root.stat().st_mode & 0o777 == 0o755
    assert not list(root.iterdir())


def test_BT_007_retained_worker_parent_under_private_root(tmp_path: Path, offline_engine: None) -> None:
    root = tmp_path / '.local/state/signal-scout'
    root.mkdir(mode=0o700, parents=True)
    workers = root / 'worker-environments'
    workers.mkdir()
    workers.chmod(0o755)
    descriptor = temporary_worker(tmp_path, 'first')
    environment = environments.prepare(descriptor)
    assert environment.config_path.is_relative_to(workers)
    assert environment.config_path.parent.stat().st_mode & 0o777 == 0o700
    assert workers.stat().st_mode & 0o777 == 0o755


def test_BT_007_allocator_and_real_config_handoff(tmp_path: Path, offline_engine: None, monkeypatch: pytest.MonkeyPatch) -> None:
    first = temporary_worker(tmp_path, 'first')
    second = temporary_worker(tmp_path, 'second')
    root = tmp_path / 'state'
    a = environments.prepare(first, state_root=root)
    b = environments.prepare(second, state_root=root)
    assert environments.prepare(first, state_root=root) == a
    assert a.project != b.project and a.config_path != b.config_path and a.test_lock != b.test_lock
    for x in (a.restricted_subnet, a.outbound_subnet, a.public_subnet, a.public6_subnet):
        for y in (b.restricted_subnet, b.outbound_subnet, b.public_subnet, b.public6_subnet):
            assert x is not None and y is not None
            nx, ny = ipaddress.ip_network(x), ipaddress.ip_network(y)
            assert nx.version != ny.version or not nx.overlaps(ny)
    assert a.path is not None
    assert ScoutEnvironment.read(a.path) == a
    assert ScoutEnvironment.resolve(a.path, option="--scout-environment") == a
    with monkeypatch.context() as worker:
        worker.setenv('PSTACK_WORKER_DESCRIPTOR', str(first))
        with pytest.raises(ValueError, match='requires explicit --scout-environment'):
            ScoutEnvironment.resolve(None, source_root=ROOT, option="--scout-environment")
    assert a.config_path.stat().st_mode & 0o777 == 0o444
    upper = json.loads(first.read_text())
    upper['worker_id'] = upper['worker_id'].upper()
    first.write_text(json.dumps(upper))
    assert environments.prepare(first, state_root=root) == a
    with pytest.raises(ValueError, match='Choose a Scout environment'):
        lifecycle.BrowserRun(environment=a, config_path=b.config_path)
    stack = ScoutStack(environment=a)
    run = stack.browser_run()
    assert run.project == a.project
    run._capture_configuration()
    try:
        assert run.config['scout_proxy']['idle_timeout'] == 29
        assert run.config['scout_network']['proxy_address'] == a.network['proxy_address']
        assert run.config['scout_network']['proxy_address'] != b.network['proxy_address']
        model = json.loads(lifecycle.checked(run.compose + ['config', '--format', 'json']))
        assert model['services']['scout']['build']['context'] == str(a.source_root)
        assert model['networks']['restricted']['ipam']['config'] == [{'subnet': a.restricted_subnet}]
        assert model['networks']['outbound']['ipam']['config'] == [{'subnet': a.outbound_subnet}]
        assert {model['services'][key]['image'] for key in ('scout', 'proxy', 'browser')} == {
            a.project + '-runtime:local', a.project + '-network:local', a.project + '-browser:local'}
        assert model['configs']['scout-operating']['file'] == str(run._slot_path())
    finally:
        assert run._config_override is not None
        run._config_override.unlink()


def test_BT_007_retained_allocation_rejects_foreign_network(
    tmp_path: Path, offline_engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    descriptor = temporary_worker(tmp_path, 'worker')
    environment = environments.prepare(descriptor, state_root=tmp_path / 'state')
    reserved = ipaddress.ip_network(environment.network['subnet'])
    monkeypatch.setattr(environments, 'occupied_networks', lambda: [(reserved, {}, 'foreign')])
    with pytest.raises(RuntimeError, match='occupied by another resource'):
        environments.prepare(descriptor, state_root=tmp_path / 'state')
    assert environment.path is not None
    assert ScoutEnvironment.read(environment.path) == environment


@pytest.mark.parametrize('options,passthrough,expected', [
    ([], [], []),
    ([], ['--', '--scout-peer-environment=peer.json'], ['--scout-peer-environment=peer.json']),
    (
        ['--scout-peer-environment=peer.json', '--scout-compose-file', 'first override.yaml',
         '--scout-compose-file=second.yaml'],
        [],
        ['--scout-peer-environment=peer.json', '--scout-compose-file', 'first override.yaml',
         '--scout-compose-file=second.yaml'],
    ),
    (
        ['--scout-compose-file=before.yaml', '--scout-peer-environment', 'peer environment.json'],
        ['--', '--durations', '5', '--scout-compose-file', 'after.yaml'],
        ['--scout-compose-file=before.yaml', '--scout-peer-environment', 'peer environment.json',
         '--durations', '5', '--scout-compose-file', 'after.yaml'],
    ),
])
def test_BT_007_worker_test_forwards_scout_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: list[str], passthrough: list[str], expected: list[str]
) -> None:
    import worker_env

    environment = Mock(source_root=tmp_path / 'checkout', path=tmp_path / 'worker' / 'environment.json')
    monkeypatch.setattr(worker_env, 'prepare', lambda _: environment)
    launch = Mock(return_value=Mock(stdout=(), returncode=1))
    monkeypatch.setattr(worker_env.subprocess, 'Popen', launch)
    selection = ['tests/signal_scout', '-k', 'BT_007 and not absent']
    runner = ['-j', '1', '-q', '--file-retries', '0']
    status = worker_env.main(['test', '--worker', str(tmp_path / 'worker.json'),
                              *selection, *options, *runner, *passthrough])
    assert status == 1
    assert launch.call_args.kwargs['cwd'] == environment.source_root
    assert launch.call_args.args[0] == [
        str(environment.source_root / 'scripts/run_tests.sh'), *selection, *runner,
        '--', *expected, '--scout-environment=' + str(environment.path),
    ]


def test_BT_007_rejects_foreign_descriptor_branch(tmp_path: Path) -> None:
    descriptor = temporary_worker(tmp_path, 'worker')
    value = json.loads(descriptor.read_text())
    value.update(name='foreign', branch='foreign')
    descriptor.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='Git ownership'):
        environments.WorkerDescriptor.read(descriptor)


def test_BT_007_two_running_environments_stop_one(request: pytest.FixtureRequest) -> None:
    primary = request.config.getoption('--scout-environment')
    selected = request.config.getoption('--scout-peer-environment')
    if not selected or not primary:
        pytest.skip('Requires two explicitly prepared and built worker environments.')
    scout_stack = ScoutStack(environment=ScoutEnvironment.read(primary))
    from browser_smoke import smoke
    from worker_env import stop
    peer = ScoutEnvironment.read(selected)
    peer.check_networks()
    assert peer.worker_id != scout_stack.environment.worker_id
    peer_stack = ScoutStack(environment=peer)
    baseline_ids = lifecycle.checked(['docker', 'ps', '-aq', '--no-trunc', '--filter', 'label=com.docker.compose.project=signal-scout-bootstrap']).splitlines()
    baseline = lifecycle.checked(['docker', 'inspect', *baseline_ids]) if baseline_ids else '[]'
    with peer_stack.browser_run(restore_helpers=False) as second:
        with scout_stack.browser_run() as first:
            assert first.container != second.container and first.project != second.project
            for stack, run in ((scout_stack, first), (peer_stack, second)):
                stack.browser_probe('''
from pathlib import Path
import errno, os
assert scout_network['proxy_address'] == EXPECTED
for path in ('/opt/scout/config.yaml', '/var/lib/scout/config.yaml'):
    try:
        os.open(path, os.O_WRONLY)
    except OSError as error:
        assert error.errno in (errno.EROFS, errno.EACCES)
    else:
        raise AssertionError('Worker operating configuration is writable')
print('worker-settings-readonly')
'''.replace('EXPECTED', repr(stack.network['proxy_address'])), run=run)
            retained_volumes = [stack.environment.volume(name) for stack in (scout_stack, peer_stack)
                                for name in ('scout-auth', 'scout-logs')]
            volumes_before = lifecycle.checked(['docker', 'volume', 'inspect', *retained_volumes])
            assert smoke(first, 'https://example.com') == {'success': True, 'sandbox': 'verified', 'observation': 'completed'}
            assert smoke(second, 'https://example.com') == {'success': True, 'sandbox': 'verified', 'observation': 'completed'}
        with pytest.raises(RuntimeError, match='in use'):
            stop(peer)
        stop(scout_stack.environment)
        assert lifecycle.checked(['docker', 'volume', 'inspect', *retained_volumes]) == volumes_before
        assert second.inspect_owned()['State']['Running'] is True
        assert smoke(second, 'https://example.com')['success'] is True
        assert lifecycle.checked(['docker', 'inspect', *baseline_ids]) == baseline if baseline_ids else True
    stop(peer)


def test_BT_007_stop_requires_exact_engine_owner(
    tmp_path: Path, offline_engine: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import worker_env
    environment = environments.prepare(temporary_worker(tmp_path, 'worker'), state_root=tmp_path / 'state')
    identity = 'a' * 64
    record = {'Id': identity, 'Config': {'Labels': {'io.signal-scout.worker': environment.worker_id,
              'io.signal-scout.engine': 'foreign-engine', 'com.docker.compose.service': 'proxy'}}, 'State': {'Running': True}}
    stopped = []
    def command(argv: list[str]) -> str:
        if argv[1] == 'ps':
            return identity
        if argv[1] == 'inspect':
            return json.dumps([record])
        stopped.append(argv)
        return identity
    monkeypatch.setattr(worker_env, 'command', command)
    with pytest.raises(RuntimeError, match='Foreign container'):
        worker_env.stop(environment)
    assert stopped == []
    record['Config']['Labels']['io.signal-scout.engine'] = environment.engine_id
    worker_env.stop(environment)
    assert stopped == [['docker', 'stop', '-t', '5', identity]]


def test_BT_007_accepts_full_sha256_git_commit(tmp_path: Path) -> None:
    descriptor = temporary_worker(tmp_path, 'worker', object_format='sha256')
    worker = environments.WorkerDescriptor.read(descriptor)
    assert len(worker.initial_commit) == 64
    assert worker.initial_commit == json.loads(descriptor.read_text())['initial_commit']


def test_BT_007_crash_repro_refuses_unscoped_worker_before_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repro = importlib.import_module('tests.signal_scout.security.test_chromium_crash_repro')
    monkeypatch.setenv('HERMES_E2E_BROWSER', '1')
    monkeypatch.setenv('PSTACK_WORKER_DESCRIPTOR', str(tmp_path / 'descriptor.json'))
    monkeypatch.setattr(repro.lifecycle, 'checked', lambda *_args, **_kwargs: pytest.fail('Unscoped worker reached Docker.'))
    request = Mock(spec=pytest.FixtureRequest)
    request.config.getoption.return_value = None
    with pytest.raises(ValueError, match='requires explicit --scout-environment'):
        repro.test_headed_google_baseline(request)


@pytest.mark.parametrize('entrypoint,argv', [
    ('browser_smoke', ['https://example.com']),
    ('mission_run', ['Controlled research request']),
    ('verify', ['doctor']),
])
def test_BT_007_operator_commands_refuse_unscoped_worker_before_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entrypoint: str, argv: list[str]
) -> None:
    if entrypoint == 'verify':
        spec = importlib.util.spec_from_file_location('scout_worker_verifier_boundary', ROOT / '.agents/skills/verify-scout/scripts/verify.py')
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    else:
        module = importlib.import_module(entrypoint)
    monkeypatch.setenv('PSTACK_WORKER_DESCRIPTOR', str(tmp_path / 'descriptor.json'))
    monkeypatch.setattr(subprocess, 'run', lambda *_args, **_kwargs: pytest.fail('Unscoped worker reached a subprocess.'))
    with pytest.raises(SystemExit) as error:
        module.main(argv)
    assert error.value.code == 2


def test_BT_007_explicit_mission_files_remain_available_in_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    import mission_run
    monkeypatch.setenv('PSTACK_WORKER_DESCRIPTOR', str(tmp_path / 'descriptor.json'))
    monkeypatch.setattr(mission_run.signal, 'signal', lambda *_args: None)
    captured = []
    def mission(request: MissionRequest, **options: object) -> SimpleNamespace:
        captured.append((request.text, options))
        return SimpleNamespace(run=lambda: 0)
    monkeypatch.setattr(mission_run, 'MissionRun', mission)
    config = tmp_path / 'config.yaml'
    compose = tmp_path / 'compose.yaml'
    assert mission_run.main(['--config', str(config), '--compose-file', str(compose), 'Controlled request']) == 0
    assert captured == [('Controlled request', {'verbose': False, 'compose_files': [str(compose)],
                                              'config_path': str(config), 'environment': None})]


def test_BT_007_mission_helpers_use_selected_project(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    inactivity = importlib.import_module('tests.signal_scout.missions.test_cli_inactivity')
    headed = importlib.import_module('tests.signal_scout.missions.test_cli_headed')
    selected = SimpleNamespace(project='scout-worker-selected')
    calls = []
    def checked(argv: list[str]) -> str:
        calls.append(argv)
        return ''
    monkeypatch.setattr(inactivity.lifecycle, 'checked', checked)
    assert inactivity.owned_state(selected) == []
    assert calls == [['docker', 'ps', '-aq', '--no-trunc', '--filter',
                      'label=com.docker.compose.project=scout-worker-selected']]
    calls.clear()
    headed.assert_clean(selected)
    assert calls == [['docker', 'ps', '-aq', '--filter',
                      'label=com.docker.compose.project=scout-worker-selected', '--filter',
                      'label=com.docker.compose.service=' + service] for service in ('scout', 'browser')]
    calls.clear()
    headed.mission_container(selected)
    assert calls == [['docker', 'ps', '-q', '--no-trunc', '--filter',
                      'label=com.docker.compose.project=scout-worker-selected', '--filter',
                      'label=io.signal-scout.mission-run']]
