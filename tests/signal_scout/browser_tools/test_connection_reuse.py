from __future__ import annotations

import importlib
import json
import threading
from collections.abc import Iterator, Sequence
from threading import Thread
from types import SimpleNamespace
from typing import TYPE_CHECKING, TypeAlias

import pytest

from tests.signal_scout.support.unit_browser import AbortableTransport, is_action_failure, navigation, transport

if TYPE_CHECKING:
    from collections.abc import Callable

    from scout_runtime.browser._cdp import _CDP
    from scout_runtime.browser.lifetime import RequestAuthority
    from scout_runtime.browser.results import BrowserResult
    from scout_runtime.browser.session import BrowserSession

    from tests.signal_scout.support.model import JsonObject
    from tests.signal_scout.support.unit_browser import BrowserBoundary, InvokeEffect

    ReuseFixture: TypeAlias = tuple[BrowserSession, list["Wire"], list[tuple[BrowserSession, _CDP, RequestAuthority]]]

cdp_module = importlib.import_module('plugins.signal-scout.scout_runtime.browser._cdp')
lifetime = importlib.import_module('plugins.signal-scout.scout_runtime.browser.lifetime')
session_module = importlib.import_module('plugins.signal-scout.scout_runtime.browser.session')


class Wire:
    def __init__(self) -> None:
        self.sent = []
        self.pending = []
        self.closed = 0
        self.aborted = 0
        self.socket = SimpleNamespace(shutdown=lambda *_: self._abort(), close=lambda: None)

    def _abort(self) -> None:
        self.aborted += 1

    def send(self, raw: str) -> None:
        message = json.loads(raw)
        self.sent.append(message)
        result = {'sessionId': 'attached-' + message['params']['targetId']} if message['method'] == 'Target.attachToTarget' else {}
        self.pending.append({**{key: message[key] for key in ('id', 'sessionId') if key in message}, 'result': result})

    def recv(self, **_: object) -> str:
        return json.dumps(self.pending.pop(0))

    def close(self) -> None:
        self.closed += 1

    def close_socket(self) -> None:
        self.socket.shutdown()
        self.socket.close()


@pytest.fixture
def requests(boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch) -> Iterator[ReuseFixture]:
    wires, requests = [], []
    boundary.session._cdp = None
    def connect(*_: object, **__: object) -> Wire:
        wire = Wire()
        wires.append(wire)
        return wire
    def execute(self: BrowserSession, action: str, args: dict[str, str], invoke: InvokeEffect) -> JsonObject:
        if action == 'close':
            invoke(self.close)
            return {'closed': True}
        requests.append((self, self._cdp, self._authority))
        assert self._selected is not None
        attached = self._session(self._selected)
        invoke(lambda: self._command('Runtime.evaluate', {'expression': 'document.title'}, attached,
                                    intent=session_module.Intent.READ))
        return {'snapshot': '- heading "Observation ' + str(len(requests)) + '"', 'target_id': self._selected}
    monkeypatch.setattr(cdp_module, 'connect', connect)
    monkeypatch.setattr(lifetime._RequestBrowser, 'verify_control', lambda _: None)
    del boundary.session._execute
    monkeypatch.setattr(session_module.BrowserSession, '_execute', execute)
    yield boundary.session, wires, requests


def test_BR_007_completed_requests_reuse_wire_and_attachments_with_inert_old_owners(
    requests: ReuseFixture,
) -> None:
    gate, wires, owners = requests
    results = [gate.request({'action': 'snapshot', 'args': {}}, call_id='first')]
    private, old, authority = owners[0]
    facts = authority.facts()
    wire = wires[0]
    assert authority.completed and authority.transport is None and authority.sockets == []
    assert old._connection is None and old.authority is None
    old.abort()
    old.close()
    authority.revoke()
    authority._shutdown()
    with pytest.raises(lifetime.RequestRevoked):
        old.command('Runtime.evaluate')
    with pytest.raises(lifetime.RequestRevoked):
        private._command('Runtime.evaluate')
    for number in (2, 3):
        results.append(gate.request({'action': 'snapshot', 'args': {}}, call_id=str(number)))
    assert [result['status'] for result in results] == ['success', 'success', 'success']
    assert [result['data']['snapshot'] for result in results] == [
        '- heading "Observation 1"', '- heading "Observation 2"', '- heading "Observation 3"']
    assert len(wires) == 1 and wires[0] is wire
    assert [message['method'] for message in wire.sent] == [
        'Target.attachToTarget', 'Runtime.evaluate', 'Runtime.evaluate', 'Runtime.evaluate']
    assert [message['id'] for message in wire.sent] == [1, 2, 3, 4]
    assert [len(owner.facts().commands) for _, _, owner in owners] == [2, 1, 1]
    assert len({id(owner) for _, _, owner in owners}) == 3
    assert len({id(controller) for _, controller, _ in owners}) == 3
    assert all(controller._observation is None for _, controller, _ in owners)
    assert authority.facts() == facts and not authority.revoked.is_set()
    assert wire.closed == wire.aborted == 0
    gate._disconnect()
    assert gate._requests is not None
    assert wire.closed == 1 and wire.aborted == 0 and gate._requests.idle is None


def test_BR_007_invalid_requests_do_not_borrow_and_idle_events_evict_detached_sessions(
    requests: ReuseFixture,
) -> None:
    gate, wires, owners = requests
    assert gate.request({'action': 'snapshot', 'args': {}})['status'] == 'success'
    assert gate._requests is not None
    retained = gate._requests.idle
    assert gate.request({'action': 'snapshot', 'args': {'extra': True}})['status'] == 'rejected'
    assert gate._requests.idle is retained and len(owners) == 1
    wire = wires[0]
    wire.pending.extend([{'method': 'Page.lifecycleEvent', 'sessionId': 'attached-owned-page', 'params': {
        'frameId': 'old', 'loaderId': 'old', 'name': 'DOMContentLoaded'}} for _ in range(128)])
    wire.pending.append({'method': 'Target.detachedFromTarget', 'params': {'sessionId': 'attached-owned-page'}})
    assert gate.request({'action': 'snapshot', 'args': {}})['status'] == 'success'
    assert gate.request({'action': 'snapshot', 'args': {}})['status'] == 'success'
    assert len(wires) == 1
    assert [message['method'] for message in wire.sent].count('Target.attachToTarget') == 2
    assert [message['id'] for message in wire.sent] == [1, 2, 3, 4, 5]
    gate._disconnect()


class FrameWire(Wire):
    def __init__(self, trigger: str) -> None:
        super().__init__()
        self.trigger = trigger
        self.loader = 'original'
        self.child = False
        self.root = 'attached-owned-page'
        self.captured = False
        self.late: JsonObject | None = None
        self.timeouts = 0

    def recv(self, **kwargs: object) -> str:
        if not self.pending:
            self.timeouts += 1
            raise TimeoutError('No reply from detached session')
        return super().recv(**kwargs)

    def frame_tree(self, session: str | None) -> JsonObject:
        if session == 'attached-remote':
            return {'frame': {'id': 'child', 'parentId': 'root', 'loaderId': 'inner'}}
        children = [{'frame': {'id': 'sibling', 'loaderId': 'local'}}]
        if self.trigger in {'after_child', 'after_ax'} and self.child:
            children.insert(0, {'frame': {'id': 'child', 'loaderId': 'inner'}})
        return {'frame': {'id': 'root', 'loaderId': self.loader}, 'childFrames': children}

    def send(self, raw: str) -> None:
        if self.late:
            self.pending.append(self.late)
            self.late = None
        super().send(raw)
        command = self.sent[-1]
        method, params, session = command['method'], command['params'], command.get('sessionId')
        reply = self.pending[-1]['result']
        if method == 'Input.dispatchMouseEvent' and params['type'] == 'mouseReleased':
            self.loader, self.child = 'next', True
            if self.trigger == 'root_drain':
                self.pending.append({'method': 'Target.detachedFromTarget', 'params': {'sessionId': session}})
            destination = {'frameId': 'root', 'loaderId': self.loader}
            for name, values in (
                ('Page.frameStartedNavigating', destination),
                ('Page.frameNavigated', {'frame': {'id': 'root', 'loaderId': self.loader}}),
                ('Page.lifecycleEvent', {**destination, 'name': 'DOMContentLoaded'}),
            ):
                self.pending.append({'sessionId': session, 'method': name, 'params': values})
        elif method in {'Page.reload', 'Target.activateTarget'}:
            self.loader, self.child = 'next', True
            if method == 'Target.activateTarget':
                self.root = 'attached-' + params['targetId']
        elif method == 'Target.getTargets':
            reply['targetInfos'] = [{'targetId': tab, 'type': 'page'} for tab in ('owned-page', 'second')]
            if self.child:
                reply['targetInfos'].append({'targetId': 'remote', 'type': 'iframe'})
        elif method == 'Page.getFrameTree':
            reply['frameTree'] = self.frame_tree(session)
        elif method == 'Page.createIsolatedWorld':
            reply['executionContextId'] = 1
            if self.trigger == 'after_child' and self.captured and params['frameId'] == 'sibling':
                self.pending.insert(0, {'method': 'Target.detachedFromTarget', 'params': {'sessionId': 'attached-remote'}})
        elif method == 'Runtime.evaluate':
            if params['expression'] == 'document':
                reply['result'] = {'objectId': 'doc'}
            elif '__scoutPageChanges' in params['expression']:
                reply['result'] = {'value': {'id': 'new', 'blank': False, 'sequence': 0, 'records': []}}
            else:
                reply['result'] = {'value': {'url': 'https://public.test/next', 'readyState': 'complete'}}
        elif method == 'DOM.describeNode':
            reply['node'] = {'backendNodeId': 1}
        elif method == 'Accessibility.getFullAXTree':
            if session == 'attached-remote':
                self.captured = True
            if self.trigger == 'after_ax' and self.captured and params['frameId'] == 'sibling':
                self.pending.insert(0, {'method': 'Target.detachedFromTarget', 'params': {'sessionId': 'attached-remote'}})
            reply['nodes'] = [{'nodeId': '1', 'frameId': params['frameId'], 'backendDOMNodeId': 2,
                               'role': {'value': 'button'}, 'name': {'value': params['frameId']}}]
        if session == 'attached-remote' and self.child:
            self.interrupt(method)

    def interrupt(self, method: str) -> None:
        event = {'method': 'Target.detachedFromTarget', 'sessionId': self.root}
        if self.trigger == 'unrelated':
            self.pending.insert(0, {'method': 'Target.targetDestroyed', 'sessionId': self.root, 'params': {'targetId': 'foreign'}})
            for params in ({'sessionId': 'old', 'targetId': 'remote'}, {}, {'sessionId': 42}):
                self.pending.insert(0, {**event, 'params': params})
            return
        if self.trigger == 'before_world':
            self.pending.append({**event, 'params': {'sessionId': 'attached-remote'}})
        elif self.trigger in {method, 'root_pending', 'Inspector.detached', 'Target.targetDestroyed'}:
            self.late = self.pending.pop()
            if self.trigger == 'Inspector.detached':
                self.pending.append({'method': self.trigger, 'sessionId': 'attached-remote',
                                     'params': {'reason': 'Render process gone.'}})
            elif self.trigger == 'Target.targetDestroyed':
                self.pending.append({'method': self.trigger, 'sessionId': self.root, 'params': {'targetId': 'remote'}})
            else:
                session = self.root if self.trigger == 'root_pending' else 'attached-remote'
                self.pending.append({**event, 'params': {'sessionId': session}})
        else:
            return
        self.child = False


@pytest.mark.parametrize('trigger', ['Accessibility.getFullAXTree', 'after_ax', 'unrelated'])
def test_AG_004_AE_007_snapshot_omits_detached_children_without_rescan(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, trigger: str,
) -> None:
    gate = boundary.session
    del gate._execute, gate._snapshot, gate._run
    gate._cdp = None
    wire = FrameWire(trigger)
    wire.child = True
    monkeypatch.setattr(cdp_module, 'connect', lambda *args, **kwargs: wire)
    monkeypatch.setattr(lifetime._RequestBrowser, 'verify_control', lambda _: None)
    result = gate.request({'action': 'snapshot', 'args': {}})
    gate._disconnect()
    assert result['status'] == 'success' and wire.timeouts == 0
    assert [item['sessionId'] for item in wire.sent if item['method'] == 'Page.getFrameTree'] == [
        wire.root, 'attached-remote']
    snapshot = result['data']['snapshot']
    if trigger == 'unrelated':
        assert '"child"' in snapshot and 'incomplete' not in snapshot
    else:
        assert snapshot == ('[Scout inspection incomplete: 1 unavailable frame branch omitted.]\n'
                            '- button "root" [@s1]\n- button "sibling" [@s2]')
        assert {binding.frame for binding in gate._refs.values()} == {'root', 'sibling'}


def _observe_action(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, trigger: str, action: str = 'click',
) -> BrowserResult:
    gate = boundary.session
    del gate._execute, gate._snapshot, gate._run
    gate._cdp = None
    wire = FrameWire(trigger)
    monkeypatch.setattr(cdp_module, 'connect', lambda *args, **kwargs: wire)
    monkeypatch.setattr(lifetime._RequestBrowser, 'verify_control', lambda _: None)
    monkeypatch.setattr(gate, '_scroll', lambda *_: None)
    monkeypatch.setattr(gate, '_point', lambda *_: (20, 30))
    assert '- button "root" [@s1]' in gate.request({'action': 'snapshot', 'args': {}})['data']['snapshot']
    args = {'click': {'ref': '@s1'}, 'switch_tab': {'target_id': 'second'}, 'reload': {}}[action]
    result = gate.request({'action': action, 'args': args})
    gate._disconnect()
    effects = [item['params'].get('type', item['method']) for item in wire.sent
               if item['method'] in {'Page.reload', 'Target.activateTarget', 'Input.dispatchMouseEvent'}]
    assert effects == {'click': ['mousePressed', 'mouseReleased'], 'reload': ['Page.reload'],
                       'switch_tab': ['Target.activateTarget']}[action]
    assert wire.timeouts == 0
    if trigger == 'before_world':
        assert [item['method'] for item in wire.sent if item.get('sessionId') == 'attached-remote'] == ['Page.getFrameTree']
    if trigger == 'unrelated':
        assert [item['params']['targetId'] for item in wire.sent if item['method'] == 'Target.attachToTarget'] == [
            'owned-page', 'remote']
    return result


@pytest.mark.parametrize('trigger', ['Page.getFrameTree', 'Page.createIsolatedWorld', 'Accessibility.getFullAXTree',
                                     'before_world', 'unrelated', 'Inspector.detached', 'Target.targetDestroyed',
                                     'after_child'])
def test_BR_007_AE_007_AG_008_acknowledged_click_observes_only_attached_frames(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, trigger: str,
) -> None:
    result = _observe_action(boundary, monkeypatch, trigger)
    data = result['data']
    assert result['execution_started'] and data['target_id'] == 'owned-page'
    assert data['observation']['state'] == 'ready' and data['observation']['commands_acknowledged'] is True
    assert data['triage']['browser_use'] == 'ready'
    assert '- button "root"' in data['snapshot'] and '- button "sibling"' in data['snapshot']
    if trigger == 'after_child':
        assert result['status'] == 'success' and 'failure' not in data
        assert data['snapshot'].startswith('[Scout inspection incomplete:') and '"child"' not in data['snapshot']
        return
    if trigger == 'unrelated':
        assert result['status'] == 'success' and data['observation']['action_completed'] is True
        assert '- button "child"' in data['snapshot'] and 'incomplete' not in data['snapshot']
        return
    assert result['status'] == 'incomplete' and data['observation']['action_completed'] is False
    assert data['snapshot'].startswith('[Scout inspection incomplete:') and '"child"' not in data['snapshot']
    failure = data['failure']
    assert is_action_failure(failure) and failure['kind'] == 'frame_unavailable'
    assert failure['phase'] == 'observation' and failure['action_acknowledged'] is True
    assert failure['effect_commands_sent'] == failure['effect_commands_acknowledged'] == 2
    assert data['operation']['command'] == failure['command']
    command = dict(failure['command'])
    expected = {'before_world': 'Page.createIsolatedWorld', 'Inspector.detached': 'Page.getFrameTree',
                'Target.targetDestroyed': 'Page.getFrameTree'}
    assert command['method'] == expected.get(trigger, trigger)
    assert command['sent'] is (trigger != 'before_world')
    assert not command['response_received'] and not command['acknowledged']


@pytest.mark.parametrize('trigger', ['root_drain', 'root_pending'])
def test_BR_007_AG_008_selected_session_loss_cannot_certify_a_click(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, trigger: str,
) -> None:
    result = _observe_action(boundary, monkeypatch, trigger)
    assert result['status'] == 'incomplete' and 'observation' not in result['data']
    failure = result['data']['failure']
    assert is_action_failure(failure) and failure['kind'] == 'inspection_failed'
    assert failure['phase'] == 'observation' and failure['action_acknowledged'] is True
    assert failure['effect_commands_acknowledged'] == 2


@pytest.mark.parametrize('action', ['reload', 'switch_tab'])
@pytest.mark.parametrize('trigger', ['Page.getFrameTree', 'Page.createIsolatedWorld', 'root_pending'])
def test_AG_004_AE_007_selected_page_capture_stops_on_detach(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, action: str, trigger: str,
) -> None:
    result = _observe_action(boundary, monkeypatch, trigger, action)
    data = result['data']
    assert result['status'] == 'incomplete' and result['execution_started']
    failure = data['failure']
    assert is_action_failure(failure) and failure['action_acknowledged'] is True
    assert failure['phase'] == 'observation' and failure['effect_commands_acknowledged'] == 1
    if trigger == 'root_pending':
        assert failure['kind'] == 'inspection_failed'
        return
    assert failure['kind'] == 'frame_unavailable'
    assert data['target_id'] == ('second' if action == 'switch_tab' else 'owned-page')
    assert data['snapshot'].startswith('[Scout inspection incomplete:') and '"child"' not in data['snapshot']
    assert '- button "root"' in data['snapshot'] and '- button "sibling"' in data['snapshot']
    assert data['triage']['browser_use'] == 'ready'
    assert data['operation']['command'] == failure['command']
    command = dict(failure['command'])
    assert command['method'] == trigger and command['sent'] and not command['response_received']


def test_BR_007_command_timeout_captures_then_discards_before_next_request(
    requests: ReuseFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, wires, _ = requests
    original = Wire.recv
    failed = []
    def receive(self: Wire, **kwargs: object) -> str:
        if not failed and self.sent[-1]['method'] == 'Runtime.evaluate':
            failed.append(self)
            raise TimeoutError('Controlled missing reply')
        return original(self, **kwargs)
    monkeypatch.setattr(Wire, 'recv', receive)
    def capture(self: BrowserSession, target: str) -> str:
        self._command('DOM.getDocument')
        return '- heading "Fresh diagnostic"'
    monkeypatch.setattr(session_module.BrowserSession, '_inspect_snapshot', capture)
    result = gate.request({'action': 'snapshot', 'args': {}}, call_id='timeout')
    assert result['status'] == 'incomplete' and result['data']['failure']['kind'] == 'command_timeout'
    assert result['data']['capture'] == {'state': 'fresh'}
    assert result['data']['snapshot'] == '- heading "Fresh diagnostic"'
    assert gate._requests is not None
    assert wires[0].closed == 1 and gate._requests.idle is None
    assert [message['method'] for message in wires[0].sent] == [
        'Target.attachToTarget', 'Runtime.evaluate', 'DOM.getDocument']
    assert gate.request({'action': 'snapshot', 'args': {}}, call_id='fresh')['status'] == 'success'
    assert len(wires) == 2 and wires[1].sent[0]['id'] == 1
    assert wires[1].sent[0]['method'] == 'Target.attachToTarget'
    gate._disconnect()


@pytest.mark.parametrize('messages,error', [([], TimeoutError),
    ([{'id': 1, 'sessionId': 'foreign', 'result': {}}], ValueError),
    ([{'id': 1, 'result': []}], ValueError),
    ([{'id': 1, 'error': {'code': -32601, 'message': 'Unknown method'}}], cdp_module._ProtocolError)])
def test_BR_007_command_failures_poison_reuse_without_losing_wire_for_diagnostics(
    messages: list[JsonObject], error: type[Exception]
) -> None:
    controller, sent = transport(messages)
    wire = controller.connection
    with pytest.raises(error):
        controller.command('DOM.getDocument')
    assert controller.reusable is False and controller.connection is wire
    assert sent == [{'id': 1, 'method': 'DOM.getDocument', 'params': {}}]


def test_BR_007_healthy_observation_timeout_remains_reusable() -> None:
    controller, sent = transport([{'id': 1, 'sessionId': 'owned', 'result': {
        'frameId': 'root', 'loaderId': 'current'}}])
    assert navigation(controller).value == 'observation_timeout'
    assert controller.reusable is True and controller._observation is None
    assert sent == [{'id': 1, 'method': 'Page.navigate', 'params': {'url': 'http://public.test/'}, 'sessionId': 'owned'}]


def test_BR_007_refused_handoff_returns_while_shutdown_stays_owned(
    requests: ReuseFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, wires, owners = requests
    assert gate.request({'action': 'snapshot', 'args': {}}, call_id='healthy')['status'] == 'success'
    manager = gate._requests
    assert manager is not None
    finish = manager._finish
    def refuse(
        private: BrowserSession, authority: RequestAuthority, result: BrowserResult, *,
        on_terminal: Callable[[], None] | None = None,
    ) -> BrowserResult:
        result = finish(private, authority, result, on_terminal=on_terminal)
        assert manager is not None
        manager.use = lifetime.BrowserUse.BLOCKED
        return result
    entered, release, returned, finished = (threading.Event() for _ in range(4))
    native_finish = lifetime.RequestAuthority.finish_revocation
    def finish_revocation(self: RequestAuthority, authorities: Sequence[RequestAuthority]) -> None:
        try:
            return native_finish(self, authorities)
        finally:
            if self.call_id == 'refused':
                finished.set()
    monkeypatch.setattr(lifetime.RequestAuthority, 'finish_revocation', finish_revocation)
    def abort(*_: object) -> None:
        authority = owners[-1][2]
        assert manager is not None
        assert manager.active is None and authority in manager.abandoned
        assert authority.revocation_in_progress
        entered.set()
        assert release.wait(10)
        raise RuntimeError('Controlled shutdown failure after refused transfer')
    monkeypatch.setattr(manager, '_finish', refuse)
    wires[0].socket.shutdown = abort
    stopped = []
    results = []
    def request() -> None:
        results.append(gate.request({'action': 'snapshot', 'args': {}}, call_id='refused'))
        returned.set()
    caller = threading.Thread(target=request)
    caller.start()
    try:
        assert entered.wait(5) and returned.wait(2)
        authority = owners[-1][2]
        assert results[0]['status'] == 'success' and manager.idle is None
        assert authority in manager.abandoned and authority.revocation_in_progress
        release.set()
        assert finished.wait(5)
        assert not authority.revocation_in_progress and authority.contained is False
        monkeypatch.setattr(manager, '_finish', finish)
        result = gate.request({'action': 'snapshot', 'args': {}}, call_id='after-fault',
                              on_terminal=lambda _: stopped.append(True))
        assert result['status'] == 'fatal' and result['data']['triage']['browser_use'] == 'uncontained'
        assert manager.use is lifetime.BrowserUse.UNCONTAINED and stopped == [True]
        assert len(owners) == 2 and len(wires) == 1
    finally:
        release.set()
        caller.join(5)


def test_BR_007_discard_thread_start_failure_stops_without_blocking_shutdown(
    requests: ReuseFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, wires, owners = requests
    assert gate.request({'action': 'snapshot', 'args': {}})['status'] == 'success'
    manager = gate._requests
    assert manager is not None
    finish = manager._finish
    def refuse(
        private: BrowserSession, authority: RequestAuthority, result: BrowserResult, *,
        on_terminal: Callable[[], None] | None = None,
    ) -> BrowserResult:
        result = finish(private, authority, result, on_terminal=on_terminal)
        assert manager is not None
        manager.use = lifetime.BrowserUse.BLOCKED
        return result
    native_start = threading.Thread.start
    def start(self: Thread) -> None:
        if self.name == 'scout-browser-discard':
            raise RuntimeError('Controlled thread start failure')
        return native_start(self)
    monkeypatch.setattr(manager, '_finish', refuse)
    monkeypatch.setattr(threading.Thread, 'start', start)
    stopped = []
    result = gate.request({'action': 'snapshot', 'args': {}},
                          on_terminal=lambda _: stopped.append(True))
    assert result['status'] == 'fatal' and result['data']['triage']['browser_use'] == 'uncontained'
    assert wires[0].aborted == 0 and manager.idle is None and stopped == [True]
    assert owners[-1][2].contained is False and not owners[-1][2].revocation_in_progress


@pytest.mark.parametrize('race', ['handshake', 'before_attach'])
def test_BR_007_expired_close_aborts_idle_wire_during_owned_handshake(
    requests: ReuseFixture, monkeypatch: pytest.MonkeyPatch, race: str
) -> None:
    gate, wires, _ = requests
    assert gate.request({'action': 'snapshot', 'args': {}})['status'] == 'success'
    gate._browser.settings['browser']['request_timeout'] = 2
    wire = wires[0]
    closing, release, aborted = threading.Event(), threading.Event(), threading.Event()
    revoked = threading.Event()
    previous_aborts = []
    cleanup_owners = []
    assert gate._requests is not None
    disconnect_idle = gate._requests.disconnect_idle
    def owned_disconnect(authority: RequestAuthority | None = None) -> None:
        if authority is not None:
            cleanup_owners.append(authority)
            authority.attach(AbortableTransport(abort=lambda: previous_aborts.append(True)))
        return disconnect_idle(authority)
    monkeypatch.setattr(gate._requests, 'disconnect_idle', owned_disconnect)
    assert hasattr(gate._browser, "close")
    close_browser = gate._browser.close
    assert callable(close_browser)
    def owner_close() -> None:
        gate._disconnect()
        close_browser()
    def close() -> None:
        closing.set()
        assert release.wait(10)
        wire.closed += 1
    def abort(*_: object) -> None:
        wire.aborted += 1
        aborted.set()
        release.set()
    monkeypatch.setattr(gate._browser, 'close', owner_close)
    monkeypatch.setattr(wire, 'close', close)
    wire.socket.shutdown = abort
    native_attach = lifetime.RequestAuthority.attach
    native_revoke = lifetime.RequestAuthority.revoke
    def attach(self: RequestAuthority, resource: _CDP) -> None:
        if race == 'before_attach' and self.call_id == 'closing-idle-close':
            closing.set()
            assert revoked.wait(10)
        return native_attach(self, resource)
    def revoke(self: RequestAuthority) -> None:
        try:
            return native_revoke(self)
        finally:
            if self.call_id == 'closing':
                revoked.set()
    monkeypatch.setattr(lifetime.RequestAuthority, 'attach', attach)
    monkeypatch.setattr(lifetime.RequestAuthority, 'revoke', revoke)
    try:
        result = gate.request({'action': 'close', 'args': {}}, call_id='closing')
        assert closing.is_set() and result['status'] == 'incomplete'
        assert result['data']['worker']['access_revoked'] is True
        assert aborted.wait(5) and wire.aborted == 1
        assert previous_aborts == [True]
        assert gate._requests.idle is None
        assert gate.request({'action': 'snapshot', 'args': {}})['status'] == 'fatal'
    finally:
        release.set()
        if cleanup_owners:
            assert cleanup_owners[0].done.wait(5)


@pytest.mark.parametrize('position', ['before_idle_cleanup', 'before_owner_close'])
def test_BR_007_expiry_before_idle_cleanup_keeps_exact_revoked_owner(
    requests: ReuseFixture, monkeypatch: pytest.MonkeyPatch, position: str
) -> None:
    gate, wires, _ = requests
    assert gate.request({'action': 'snapshot', 'args': {}})['status'] == 'success'
    gate._browser.settings['browser']['request_timeout'] = 2
    parked, release, returned = threading.Event(), threading.Event(), threading.Event()
    authorities, results = [], []
    assert hasattr(gate._browser, "close")
    close_browser = gate._browser.close
    assert callable(close_browser)
    assert gate._requests is not None
    disconnect_idle = gate._requests.disconnect_idle
    def park(authority: RequestAuthority) -> None:
        authorities.append(authority)
        parked.set()
        assert release.wait(10)
    def owned_disconnect(authority: RequestAuthority | None = None) -> None:
        if authority is not None and position == 'before_idle_cleanup':
            park(authority)
        return disconnect_idle(authority)
    def close() -> None:
        if position == 'before_owner_close':
            assert gate._requests is not None
            assert gate._requests.active is not None
            park(gate._requests.active)
        gate._disconnect()
        close_browser()
    def request() -> None:
        results.append(gate.request({'action': 'close', 'args': {}}, call_id='late-owner-close'))
        returned.set()
    monkeypatch.setattr(gate._browser, 'close', close)
    monkeypatch.setattr(gate._requests, 'disconnect_idle', owned_disconnect)
    caller = threading.Thread(target=request)
    caller.start()
    try:
        assert parked.wait(5) and returned.wait(5)
        assert results[0]['status'] == 'incomplete' and gate._requests.active is None
        release.set()
        assert authorities[0].done.wait(5)
        assert wires[0].aborted == 1 and gate._requests.idle is None
        if position == 'before_idle_cleanup':
            assert wires[0].closed == 0 and authorities[0].children == []
        else:
            assert wires[0].closed == 1
            assert len(authorities[0].children) == 1 and authorities[0].children[0].done.is_set()
    finally:
        release.set()
        caller.join(5)


@pytest.mark.parametrize('code,message', [(-32000, 'No node with given id found'),
    (-32000, 'No node found at given location'), (-32602, 'No frame for given id found')])
def test_BR_007_valid_stale_and_no_hit_replies_keep_healthy_transport(code: int, message: str) -> None:
    controller, sent = transport([{'id': 1, 'error': {'code': code, 'message': message}},
                                  {'id': 2, 'result': {'root': {'nodeId': 1}}}])
    with pytest.raises(cdp_module._ProtocolError):
        controller.command('DOM.getNodeForLocation', {'x': 0, 'y': 0})
    assert controller.reusable
    assert controller.command('DOM.getDocument') == {'root': {'nodeId': 1}}
    assert [message['id'] for message in sent] == [1, 2]
