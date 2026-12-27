from __future__ import annotations

import importlib
import json
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

from tests.signal_scout.support.stack import lifecycle

if TYPE_CHECKING:
    from browser_run import BrowserRun, ContainerInfo

    from tests.signal_scout.support.model import JsonObject
    from tests.signal_scout.support.stack import ScoutStack

settings = importlib.import_module('plugins.signal-scout.scout_runtime.settings')


@pytest.fixture
def runtime_logs(scout_stack: ScoutStack, tmp_path: Path) -> Iterator[Path]:
    owner = uuid.uuid4().hex
    volume = 'scout-config-logs-' + owner
    override = tmp_path / 'logs.yaml'
    override.write_text(yaml.safe_dump({'volumes': {volume: {'labels': {'io.signal-scout.fixture': owner}}}, 'services': {
        'scout': {'volumes': [volume + ':/var/lib/scout/logs']},
        'proxy': {'volumes': [volume + ':/var/log/scout']},
        'firewall': {'volumes': [volume + ':/var/log/scout']}}}))
    try:
        yield override
    finally:
        scout_stack.compose('up', '-d', '--wait', '--no-build', '--pull', 'never', '--force-recreate', 'proxy', 'firewall')
        identifier = scout_stack.environment.volume(volume)
        existing = lifecycle.checked(['docker', 'volume', 'ls', '-q', '--filter', 'name=^' + identifier + '$'])
        if existing:
            info = json.loads(lifecycle.checked(['docker', 'volume', 'inspect', identifier]))[0]
            assert existing == identifier and info['Labels']['io.signal-scout.fixture'] == owner
            lifecycle.checked(['docker', 'volume', 'rm', identifier])


def helper(run: BrowserRun, service: str) -> ContainerInfo:
    info = run.inspect_helper(service)
    assert info is not None
    return info


def consumers(stack: ScoutStack, run: BrowserRun, config: JsonObject, *, native: bool = True) -> dict[str, str]:
    expected = config
    helpers = {}
    for service in ('proxy', 'firewall'):
        info = helper(run, service)
        helpers[service] = info['Id']
    code = r'''
import errno, importlib, json, os
from pathlib import Path
s=importlib.import_module('plugins.signal-scout.scout_runtime.settings')
config=s.load_settings()
importlib.import_module('plugins.signal-scout.scout_runtime.runtime_logging').configure_logging('scout',config)
assert config==EXPECTED
from hermes_cli.config import load_config
native=load_config()
assert native['model']['default']==config['model']['default']
assert native['agent']['api_max_retries']==config['agent']['api_max_retries']
if CHECK_NATIVE_CONSUMERS:
    from run_agent import AIAgent
    agent=AIAgent(model=config['model']['default'],provider='openai-codex',requested_provider='openai-codex',
        api_mode='codex_responses',base_url='https://chatgpt.com/backend-api/codex',api_key='offline-test',
        enabled_toolsets=['signal_scout_browser'],quiet_mode=True,skip_memory=True,
        skip_context_files=True,skip_background_review=True,fallback_model=[])
    try:
        assert agent.model==config['model']['default']
        assert agent._api_max_retries==config['agent']['api_max_retries']
    finally:
        agent.close()
    Browser=importlib.import_module('plugins.signal-scout.scout_runtime.browser.owner').Browser
    with Browser(config) as browser:
        assert browser.settings==config
        assert browser.command('eval','window.innerWidth')['result']==config['browser']['viewport']['width']
    import hermes_logging
    handlers=list(hermes_logging._queued_file_handlers)
    assert handlers and all(h.maxBytes==config['logging']['max_size_mb']*1024**2
                           and h.backupCount==config['logging']['backup_count'] for h in handlers)
assert Path('/var/lib/scout/config.yaml').is_symlink()
assert Path('/var/lib/scout/config.yaml').resolve()==Path('/opt/scout/config.yaml')
for path in ('/opt/scout/config.yaml','/var/lib/scout/config.yaml'):
    try:
        fd=os.open(path,os.O_WRONLY)
    except OSError as error:
        assert error.errno in (errno.EACCES,errno.EROFS)
    else:
        os.close(fd)
        raise AssertionError('Operating file writable')
print('all-consumers-fixed-and-readonly')
'''.replace('EXPECTED', repr(expected)).replace('CHECK_NATIVE_CONSUMERS', repr(native))
    assert stack.browser_probe(code, run=run, timeout=120).splitlines()[-1] == 'all-consumers-fixed-and-readonly'
    for service, identifier in (*helpers.items(), ('browser', run.container)):
        mounts = json.loads(lifecycle.checked(['docker', 'inspect', identifier]))[0]['Mounts']
        binds = [m for m in mounts if m['Type'] == 'bind']
        expected_binds={'/opt/scout/config.yaml':str(run._slot_path())}
        if service=='browser' and config['browser']['mode']=='headed':
            assert run._config_override is not None
            expected_binds[str(lifecycle.wayland.SOCKET)]=json.loads(run._config_override.read_text())['services']['browser']['volumes'][0]['source']
        assert {m['Destination']:m['Source'] for m in binds}==expected_binds
        assert all(m['RW'] is False for m in binds)
        assert lifecycle.checked(['docker', 'exec', '-u', '10000:10000', identifier, 'python3', '-c',
            "import errno,os;\ntry: os.open('/opt/scout/config.yaml',os.O_WRONLY)\n"
            "except OSError as e: assert e.errno in (errno.EACCES,errno.EROFS)\n"
            "else: raise AssertionError('Writable operating file')"]) == ''
    return helpers


def test_BT_006_selected_file_reaches_real_browser_without_build(
    scout_stack: ScoutStack, tmp_path: Path, runtime_logs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_checked = lifecycle.checked

    def checked(command: list[str], **kwargs: object) -> str:
        assert 'build' not in command and '--build' not in command, 'Config-only run invoked image build'
        return real_checked(command, **kwargs)

    monkeypatch.setattr(lifecycle, 'checked', checked)
    config = settings.load_settings(scout_stack.browser_config_path)
    config['browser']['command_timeout'] = 19
    config['scout_proxy']['idle_timeout'] = 37
    config['agent']['api_max_retries'] = 4
    config['model']['default'] = 'gpt-6-luna'
    config['browser']['viewport']['width'] = 1000
    config['logging'].update(max_size_mb=2, backup_count=2)
    path = tmp_path / 'operating.yaml'
    path.write_text(yaml.safe_dump(config))
    images = {name: lifecycle.checked(['docker', 'image', 'inspect', definition['image'],
                                      '--format', '{{.Id}}'])
              for name, definition in scout_stack.browser_run().model['services'].items()}
    files = (*scout_stack.browser_compose_files, runtime_logs)
    with scout_stack.browser_run(compose_files=files, config_path=path, restore_helpers=True) as run:
        assert run.config['browser']['command_timeout'] == 19
        actual = lifecycle.checked(['docker', 'exec', run.container, 'python3', '-c',
            'from scout_runtime.settings import load_settings; import json; print(json.dumps(load_settings()))'])
        assert json.loads(actual)['browser']['command_timeout'] == 19
        assert json.loads(actual)['scout_proxy']['idle_timeout'] == 37
        first_helpers = consumers(scout_stack, run, config)
        later = settings.load_settings(path)
        later['browser']['command_timeout'] = 23
        path.write_text(yaml.safe_dump(later))
        consumers(scout_stack, run, config, native=False)
        later['browser']['viewport']['width'] = 1080
        later['agent']['api_max_retries'] = 5
        later['model']['default'] = 'gpt-5.6-luna'
        replacement = tmp_path / 'replacement.yaml'
        replacement.write_text(yaml.safe_dump(later))
        replacement.replace(path)
        consumers(scout_stack, run, config, native=False)
        backing = run._slot_path()
        override = run._config_override
    assert override is not None
    assert backing.is_file() and not override.exists()
    for service, identifier in first_helpers.items():
        lifecycle.checked(['docker', 'restart', identifier])
        deadline = time.monotonic() + 30
        while helper(run, service)['State']['Health']['Status'] != 'healthy':
            assert time.monotonic() < deadline
            time.sleep(.1)
        assert helper(run, service)['State']['Health']['Status'] == 'healthy'
    with scout_stack.browser_run(compose_files=files, config_path=path, restore_helpers=True) as second:
        assert second.config == later
        next_helpers = consumers(scout_stack, second, later)
        assert all(next_helpers[name] != identifier for name, identifier in first_helpers.items())
    assert {name: lifecycle.checked(['docker', 'image', 'inspect', definition['image'],
                                    '--format', '{{.Id}}'])
            for name, definition in scout_stack.browser_run().model['services'].items()} == images


@pytest.mark.parametrize('state', ['proxy-stopped', 'firewall-stopped', 'proxy-absent'])
def test_BT_006_actual_mixed_or_absent_helper_state_restores(scout_stack: ScoutStack, state: str) -> None:
    service = state.split('-')[0]
    original = scout_stack.browser_run()
    info = helper(original, service)
    lifecycle.checked(['docker', 'stop', '-t', '5', info['Id']])
    if state.endswith('absent'):
        lifecycle.checked(['docker', 'rm', info['Id']])
    try:
        with scout_stack.browser_run(restore_helpers=True) as run:
            assert all(helper(run, name)['State']['Running'] for name in ('proxy', 'firewall'))
        assert helper(original, service)['State']['Running'] is False
        other = 'firewall' if service == 'proxy' else 'proxy'
        assert helper(original, other)['State']['Running'] is True
    finally:
        scout_stack.compose('up', '-d', '--wait', '--no-build', '--pull', 'never', '--force-recreate', 'proxy', 'firewall')


def test_BT_006_SR_012_headed_display_and_configuration_are_fixed(
    scout_stack: ScoutStack, tmp_path: Path, native_display: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config=settings.load_settings(scout_stack.browser_config_path)
    config['browser']['mode']='headed'
    path=tmp_path/'native.yaml'
    path.write_text(yaml.safe_dump(config))
    with scout_stack.browser_run(config_path=path,restore_helpers=True) as run:
        source=lifecycle.wayland.resolve_wayland().source
        original_mounts=run.inspect_owned()['Mounts']
        consumers(scout_stack,run,config)
        monkeypatch.setenv('WAYLAND_DISPLAY','/var/run/docker.sock')
        config['browser']['mode']='headless'
        path.write_text(yaml.safe_dump(config))
        fixed=settings.load_settings(run._slot_path())
        assert fixed['browser']['mode']=='headed'
        assert run.inspect_owned()['Mounts']==original_mounts
        assert any(m['Source']==str(source) for m in original_mounts)
        consumers(scout_stack,run,fixed,native=False)
    with scout_stack.browser_run(config_path=path,restore_helpers=True) as run:
        assert run.config['browser']['mode']=='headless'
        assert not any(m['Destination']==str(lifecycle.wayland.SOCKET) for m in run.inspect_owned()['Mounts'])
        consumers(scout_stack,run,config,native=False)
