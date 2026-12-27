from __future__ import annotations

import importlib
import socket
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, TypeAlias, cast

import pytest

from tests.signal_scout.support.stack import lifecycle
from tests.signal_scout.support.unit_browser import CONFIG, owner_module, settings

if TYPE_CHECKING:
    from browser_run import BrowserRun
    from scout_runtime.browser.recovery import RecoveryClient

    from tests.signal_scout.support.model import JsonObject
    from tests.signal_scout.support.unit_browser import BrowserBoundary

    OwnerChannel: TypeAlias = tuple[RecoveryClient, "RecoveryServer", SimpleNamespace]

recovery = importlib.import_module('plugins.signal-scout.scout_runtime.browser.recovery')
lifetime = importlib.import_module('plugins.signal-scout.scout_runtime.browser.lifetime')
generation = importlib.import_module('plugins.signal-scout.scout_runtime.browser.generation')
from repair_server import RecoveryServer


@pytest.fixture
def owner_channel() -> Iterator[OwnerChannel]:
    config = settings.load_settings(CONFIG)
    endpoint = 'ws://172.30.242.3:9222/devtools/browser/12345678-1234-1234-1234-123456789abc'
    network = config['scout_network']
    endpoint = endpoint.replace('172.30.242.3:9222', f"{network['browser_address']}:{network['relay_port']}")
    browser = SimpleNamespace(config=config, generation=1, creation_pending=False, endpoint=endpoint, repair_cleanup_timeout=1,
        recovery_status=lambda *_: endpoint, settle_creation=lambda *_: None,
        report_repair_failure=lambda *_: None, ensure_repair_diagnostics=lambda *_: None)
    with RecoveryServer(cast("BrowserRun", browser)) as server:
        assert server.socket_directory is not None
        client = recovery.RecoveryClient('/tmp/scout-recovery/owner.sock', server.nonce, config)
        client.path = str(server.socket_directory / 'owner.sock')
        yield client, server, browser


def test_AG_010_SR_005_actual_owner_channel_validates_grant_and_descriptor(owner_channel: OwnerChannel) -> None:
    client, server, browser = owner_channel
    result = client.request('status', 1, lifetime.RequestAuthority('valid'), 2)
    assert 'owned' in result
    assert result['owned'] == recovery.OwnedEndpoint(1, browser.endpoint)
    assert server.socket_directory is not None
    assert server.socket_directory.stat().st_mode & 0o777 == 0o711
    client.nonce = 'f' * 64
    with pytest.raises(recovery.OwnershipFailure):
        client.request('status', 1, lifetime.RequestAuthority('bad-grant'), 2)


def test_SR_022_owner_rpc_preserves_original_exception_and_phase(
    owner_channel: OwnerChannel, caplog: pytest.LogCaptureFixture
) -> None:
    client, server, _ = owner_channel
    assert server.socket_directory is not None
    client.path = str(server.socket_directory / 'unavailable.sock')
    with pytest.raises(recovery.ControlUnavailable, match='Browser owner channel unavailable'):
        client.request('status', 1, lifetime.RequestAuthority('unavailable'), 2)
    records = [record for record in caplog.records if record.name == recovery.__name__]
    assert len(records) == 1
    record = records[0]
    assert record.exc_info
    assert record.exc_info[0] is FileNotFoundError
    assert 'operation=status phase=connect generation=1' in record.getMessage()
    assert client.nonce not in record.getMessage()


def test_AG_006_AG_010_revoke_closes_actual_rpc_and_blocks_host_publish(owner_channel: OwnerChannel) -> None:
    client, server, browser = owner_channel
    parked, release, finished = threading.Event(), threading.Event(), threading.Event()
    published = []
    def replace(
        expected: int, deadline: float, stopped: Callable[[], bool], publish: Callable[[str], None]
    ) -> tuple[str, None]:
        parked.set()
        assert release.wait(5)
        if stopped():
            raise lifecycle.RepairStopped('Abandoned owner request.')
        publish(browser.endpoint)
        published.append(expected)
        return 'ready', None
    browser.replace_owned = replace
    authority = lifetime.RequestAuthority('abandoned-rpc')
    errors = []
    def request() -> None:
        try:
            client.request('restart', 1, authority, 3)
        except Exception as error:
            errors.append(error)
        finally:
            finished.set()
    thread = threading.Thread(target=request)
    thread.start()
    try:
        assert parked.wait(2)
        authority.revoke()
        assert finished.wait(2), 'RPC did not unblock when authority was revoked'
        release.set()
        assert not published
        assert errors and isinstance(errors[0], lifetime.RequestRevoked)
    finally:
        release.set()
        thread.join(5)


def test_AG_006_socket_registered_after_revocation_cannot_send() -> None:
    authority = lifetime.RequestAuthority('expired')
    authority.revoke()
    left, right = socket.socketpair()
    try:
        with pytest.raises(lifetime.RequestRevoked):
            authority.own_socket(left)
        assert right.recv(1) == b''
    finally:
        left.close()
        right.close()


@pytest.mark.parametrize('proposal,blocked,format_error', [
    ({'action': 'click', 'args': {'ref': 'css=#untrusted'}}, False, True),
    ({'action': 'navigate', 'args': {'url': 'https://example.com/'}}, True, False),
])
def test_BR_006_AG_010_invalid_or_blocked_request_never_calls_owner(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, proposal: JsonObject, blocked: bool,
    format_error: bool,
) -> None:
    calls = []
    monkeypatch.setattr(boundary.browser, 'recovery', SimpleNamespace(request=lambda *args: calls.append(args)))
    if blocked:
        boundary.session._permissions['navigate'] = 'blocked'
    result = boundary.session.request(proposal)
    assert result['status'] == 'rejected' and result['execution_started'] is False
    assert ('error' in result['data']) is format_error
    assert calls == [] and not boundary.effects and not boundary.closed


def test_AG_010_retired_helper_finishes_only_its_captured_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    from browser.supervisor import SUPERVISOR_REGISTRY
    parked, release = threading.Event(), threading.Event()
    started, stopped = [], []
    def start(task: str, endpoint: str, **_: object) -> SimpleNamespace:
        started.append((task, endpoint))
        if task == 'old-generation':
            parked.set()
            assert release.wait(5)
        return SimpleNamespace(cdp_url=endpoint)
    monkeypatch.setattr(SUPERVISOR_REGISTRY, 'get_or_start', start)
    monkeypatch.setattr(SUPERVISOR_REGISTRY, 'stop', stopped.append)
    old = generation.GenerationHelper('old-generation', 'ws://old')
    fresh = generation.GenerationHelper('fresh-generation', 'ws://fresh')
    try:
        old.start()
        assert parked.wait(2)
        old.retire()
        fresh.start()
        assert fresh.finished.wait(2)
        release.set()
        assert old.finished.wait(2)
        assert started == [('old-generation', 'ws://old'), ('fresh-generation', 'ws://fresh')]
        assert stopped and set(stopped) == {'old-generation'}
        assert not fresh.retired.is_set()
    finally:
        release.set()


def test_AG_010_bootstrap_retirement_never_reenters_global_session_creation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from browser.supervisor import SUPERVISOR_REGISTRY

    monkeypatch.setenv('BROWSER_CDP_URL', 'ws://initial')
    browser = owner_module.Browser(settings.load_settings(CONFIG))
    browser.ready = True
    browser._generation_helper = generation.GenerationHelper(browser.task, browser.endpoint)
    native = browser._native
    directory = native.directory = tmp_path / 'initial'
    directory.mkdir()
    close = native.close
    parked, release, finished = threading.Event(), threading.Event(), threading.Event()
    stopped = []
    retired = threading.Event()

    def delayed_close() -> None:
        parked.set()
        if release.wait(10):
            close()
            finished.set()

    def stop(task: str) -> None:
        stopped.append(task)
        retired.set()

    started = []
    monkeypatch.setattr(native, 'close', delayed_close)
    monkeypatch.setattr(SUPERVISOR_REGISTRY, 'get_or_start', lambda task, endpoint: started.append((task, endpoint)))
    monkeypatch.setattr(SUPERVISOR_REGISTRY, 'stop', stop)
    try:
        browser.accept_replacement(SimpleNamespace(endpoint='ws://new', generation=2, sandbox_status='verified'))
        assert parked.wait(5) and retired.wait(5)
        assert browser._native is None and directory.exists()
        with pytest.raises(RuntimeError, match='retired'):
            browser.command('eval', 'true')
        newer = browser._generation_helper
        assert newer.finished.wait(5)
        assert started == [(newer.task, 'ws://new')] and newer.task != browser.task
    finally:
        release.set()
    assert finished.wait(5) and not directory.exists()
    assert stopped == [browser.task]
    assert browser._generation_helper is newer and not newer.retired.is_set()


@pytest.mark.parametrize('executable,own_directory,owned', [
    ('/usr/local/bin/agent-browser', True, True),
    ('/usr/local/bin/agent-browser', False, False),
    ('/usr/bin/foreign', True, False),
])
def test_SR_005_bootstrap_reaper_keeps_start_identity_captured_before_pid_recycle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, executable: str, own_directory: bool, owned: bool
) -> None:
    from terminal_backends.process_registry import ProcessRegistry
    import gateway.status

    name, pid = 'captured-daemon', 12345
    directory = tmp_path / ('agent-browser-' + name)
    directory.mkdir()
    (directory / (name + '.pid')).write_text(str(pid))
    current = ['old-start']
    events, signals = [], []
    def start(actual: int) -> str:
        events.append(('start', actual))
        return current[0]
    def process(actual: int) -> SimpleNamespace:
        events.append(('inspect', actual))
        current[0] = 'recycled-foreign-start'
        return SimpleNamespace(exe=lambda: executable, environ=lambda: {
            'AGENT_BROWSER_SOCKET_DIR': str(directory if own_directory else tmp_path),
        })
    def terminate(actual: int, captured: str) -> None:
        events.append(('terminate', actual, captured))
        if current[0] == captured:
            signals.append(actual)
    monkeypatch.setattr(generation.psutil, 'Process', process)
    monkeypatch.setattr(gateway.status, 'get_process_start_time', start)
    monkeypatch.setattr(ProcessRegistry, '_terminate_host_pid', terminate)
    native = generation.NativeBrowser('ws://initial')
    native.directory = directory
    native.close()
    assert events == [('start', pid), ('inspect', pid)] + ([('terminate', pid, 'old-start')] if owned else [])
    assert signals == []
