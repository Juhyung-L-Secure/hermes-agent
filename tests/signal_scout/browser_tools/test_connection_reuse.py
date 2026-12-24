import importlib
import json
import threading
from types import SimpleNamespace

import pytest

from tests.signal_scout.support.unit_browser import navigation, transport

cdp_module = importlib.import_module('plugins.signal-scout.scout_runtime.browser._cdp')
lifetime = importlib.import_module('plugins.signal-scout.scout_runtime.browser.lifetime')
session_module = importlib.import_module('plugins.signal-scout.scout_runtime.browser.session')


class Wire:
    def __init__(self):
        self.sent = []
        self.pending = []
        self.closed = 0
        self.aborted = 0
        self.socket = SimpleNamespace(shutdown=lambda *_: self._abort(), close=lambda: None)

    def _abort(self):
        self.aborted += 1

    def send(self, raw):
        message = json.loads(raw)
        self.sent.append(message)
        result = {'sessionId': 'attached-' + message['params']['targetId']} if message['method'] == 'Target.attachToTarget' else {}
        self.pending.append({**{key: message[key] for key in ('id', 'sessionId') if key in message}, 'result': result})

    def recv(self, **_):
        return json.dumps(self.pending.pop(0))

    def close(self):
        self.closed += 1

    def close_socket(self):
        self.socket.shutdown()
        self.socket.close()


@pytest.fixture
def requests(boundary, monkeypatch):
    wires, requests = [], []
    boundary.session._cdp = None
    def connect(*_, **__):
        wire = Wire()
        wires.append(wire)
        return wire
    def execute(self, action, args, invoke):
        if action == 'close':
            invoke(self.close)
            return {'closed': True}
        requests.append((self, self._cdp, self._authority))
        attached = self._session(self._selected)
        invoke(lambda: self._command('Runtime.evaluate', {'expression': 'document.title'}, attached,
                                    intent=session_module.Intent.READ))
        return {'snapshot': '- heading "Observation ' + str(len(requests)) + '"', 'target_id': self._selected}
    monkeypatch.setattr(cdp_module, 'connect', connect)
    monkeypatch.setattr(lifetime._RequestBrowser, 'verify_control', lambda _: None)
    del boundary.session._execute
    monkeypatch.setattr(session_module.BrowserSession, '_execute', execute)
    yield boundary.session, wires, requests


def test_BR_007_completed_requests_reuse_wire_and_attachments_with_inert_old_owners(requests):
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
    assert wire.closed == 1 and wire.aborted == 0 and gate._requests.idle is None


def test_BR_007_invalid_requests_do_not_borrow_and_idle_events_evict_detached_sessions(requests):
    gate, wires, owners = requests
    assert gate.request({'action': 'snapshot', 'args': {}})['status'] == 'success'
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


def test_BR_007_command_timeout_captures_then_discards_before_next_request(requests, monkeypatch):
    gate, wires, owners = requests
    original = Wire.recv
    failed = []
    def receive(self, **kwargs):
        if not failed and self.sent[-1]['method'] == 'Runtime.evaluate':
            failed.append(self)
            raise TimeoutError('Controlled missing reply')
        return original(self, **kwargs)
    monkeypatch.setattr(Wire, 'recv', receive)
    def capture(self, target):
        self._command('DOM.getDocument')
        return '- heading "Fresh diagnostic"'
    monkeypatch.setattr(session_module.BrowserSession, '_inspect_snapshot', capture)
    result = gate.request({'action': 'snapshot', 'args': {}}, call_id='timeout')
    assert result['status'] == 'incomplete' and result['data']['failure']['kind'] == 'command_timeout'
    assert result['data']['capture'] == {'state': 'fresh'}
    assert result['data']['snapshot'] == '- heading "Fresh diagnostic"'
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
def test_BR_007_command_failures_poison_reuse_without_losing_wire_for_diagnostics(messages, error):
    controller, sent = transport(messages)
    wire = controller.connection
    with pytest.raises(error):
        controller.command('DOM.getDocument')
    assert controller.reusable is False and controller.connection is wire
    assert sent == [{'id': 1, 'method': 'DOM.getDocument', 'params': {}}]


def test_BR_007_healthy_observation_timeout_remains_reusable():
    controller, sent = transport([{'id': 1, 'sessionId': 'owned', 'result': {
        'frameId': 'root', 'loaderId': 'current'}}])
    assert navigation(controller).value == 'observation_timeout'
    assert controller.reusable is True and controller._observation is None
    assert sent == [{'id': 1, 'method': 'Page.navigate', 'params': {'url': 'http://public.test/'}, 'sessionId': 'owned'}]


def test_BR_007_refused_handoff_returns_while_shutdown_stays_owned(requests, monkeypatch):
    gate, wires, owners = requests
    assert gate.request({'action': 'snapshot', 'args': {}}, call_id='healthy')['status'] == 'success'
    manager = gate._requests
    finish = manager._finish
    def refuse(*args, **kwargs):
        result = finish(*args, **kwargs)
        manager.use = lifetime.BrowserUse.BLOCKED
        return result
    entered, release, returned, finished = (threading.Event() for _ in range(4))
    native_finish = lifetime.RequestAuthority.finish_revocation
    def finish_revocation(self, authorities):
        try:
            return native_finish(self, authorities)
        finally:
            if self.call_id == 'refused':
                finished.set()
    monkeypatch.setattr(lifetime.RequestAuthority, 'finish_revocation', finish_revocation)
    def abort(*_):
        authority = owners[-1][2]
        assert manager.active is None and authority in manager.abandoned
        assert authority.revocation_in_progress
        entered.set()
        assert release.wait(10)
        raise RuntimeError('Controlled shutdown failure after refused transfer')
    monkeypatch.setattr(manager, '_finish', refuse)
    wires[0].socket.shutdown = abort
    stopped = []
    results = []
    def request():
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


def test_BR_007_discard_thread_start_failure_stops_without_blocking_shutdown(requests, monkeypatch):
    gate, wires, owners = requests
    assert gate.request({'action': 'snapshot', 'args': {}})['status'] == 'success'
    manager = gate._requests
    finish = manager._finish
    def refuse(*args, **kwargs):
        result = finish(*args, **kwargs)
        manager.use = lifetime.BrowserUse.BLOCKED
        return result
    native_start = threading.Thread.start
    def start(self):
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
def test_BR_007_expired_close_aborts_idle_wire_during_owned_handshake(requests, monkeypatch, race):
    gate, wires, owners = requests
    assert gate.request({'action': 'snapshot', 'args': {}})['status'] == 'success'
    gate._browser.settings['browser']['request_timeout'] = 2
    wire = wires[0]
    closing, release, aborted = threading.Event(), threading.Event(), threading.Event()
    revoked = threading.Event()
    previous_aborts = []
    cleanup_owners = []
    disconnect_idle = gate._requests.disconnect_idle
    def owned_disconnect(authority=None):
        if authority is not None:
            cleanup_owners.append(authority)
            authority.attach(SimpleNamespace(abort=lambda: previous_aborts.append(True)))
        return disconnect_idle(authority)
    monkeypatch.setattr(gate._requests, 'disconnect_idle', owned_disconnect)
    close_browser = gate._browser.close
    def owner_close():
        gate._disconnect()
        close_browser()
    def close():
        closing.set()
        assert release.wait(10)
        wire.closed += 1
    def abort(*_):
        wire.aborted += 1
        aborted.set()
        release.set()
    monkeypatch.setattr(gate._browser, 'close', owner_close)
    monkeypatch.setattr(wire, 'close', close)
    wire.socket.shutdown = abort
    native_attach = lifetime.RequestAuthority.attach
    native_revoke = lifetime.RequestAuthority.revoke
    def attach(self, resource):
        if race == 'before_attach' and self.call_id == 'closing-idle-close':
            closing.set()
            assert revoked.wait(10)
        return native_attach(self, resource)
    def revoke(self):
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
def test_BR_007_expiry_before_idle_cleanup_keeps_exact_revoked_owner(requests, monkeypatch, position):
    gate, wires, owners = requests
    assert gate.request({'action': 'snapshot', 'args': {}})['status'] == 'success'
    gate._browser.settings['browser']['request_timeout'] = 2
    parked, release, returned = threading.Event(), threading.Event(), threading.Event()
    authorities, results = [], []
    close_browser = gate._browser.close
    disconnect_idle = gate._requests.disconnect_idle
    def park(authority):
        authorities.append(authority)
        parked.set()
        assert release.wait(10)
    def owned_disconnect(authority=None):
        if authority is not None and position == 'before_idle_cleanup':
            park(authority)
        return disconnect_idle(authority)
    def close():
        if position == 'before_owner_close':
            park(gate._requests.active)
        gate._disconnect()
        close_browser()
    def request():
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
def test_BR_007_valid_stale_and_no_hit_replies_keep_healthy_transport(code, message):
    controller, sent = transport([{'id': 1, 'error': {'code': code, 'message': message}},
                                  {'id': 2, 'result': {'root': {'nodeId': 1}}}])
    with pytest.raises(cdp_module._ProtocolError):
        controller.command('DOM.getNodeForLocation', {'x': 0, 'y': 0})
    assert controller.reusable
    assert controller.command('DOM.getDocument') == {'root': {'nodeId': 1}}
    assert [message['id'] for message in sent] == [1, 2]
