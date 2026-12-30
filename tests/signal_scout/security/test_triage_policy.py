from __future__ import annotations

import importlib
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, NoReturn

import pytest

from tests.signal_scout.support.unit_browser import AbortableTransport, is_action_failure, transport

lifetime = importlib.import_module('plugins.signal-scout.scout_runtime.browser.lifetime')
session_module = importlib.import_module('plugins.signal-scout.scout_runtime.browser.session')

if TYPE_CHECKING:
    from scout_runtime.browser import facts, triage
    from scout_runtime.browser._cdp import _ObservedEffect
    from scout_runtime.browser.cdp_types import CommandResult
    from scout_runtime.browser.results import BrowserData
    from scout_runtime.browser.session import BrowserSession

    from tests.signal_scout.support.model import JsonObject
    from tests.signal_scout.support.unit_browser import BrowserBoundary, InvokeEffect
else:
    facts = importlib.import_module('plugins.signal-scout.scout_runtime.browser.facts')
    triage = importlib.import_module('plugins.signal-scout.scout_runtime.browser.triage')


@pytest.mark.parametrize('phase', ['preparation', 'execution', 'observation', 'recovery_observation'])
@pytest.mark.parametrize('kind,permission,mission', [
    ('unknown', 'unavailable', 'continue'), ('ownership', 'blocked', 'report_only'),
    ('context_changed', 'ready', 'continue'), ('command_timeout', 'ready', 'continue'),
])
def test_AG_005_AE_006_AE_007_phase_does_not_hide_failure_kind(
    phase: str, kind: str, permission: str, mission: str
) -> None:
    observed = facts.EffectFacts((), phase, phase != 'preparation', False)
    result = triage.decide(triage.RequestFacts(kind, observed), triage.BrowserUse.READY)
    assert result.browser_use == permission and result.mission == mission


def test_AG_005_AE_006_capture_ownership_and_partial_gesture_never_clear_on_read() -> None:
    authority = lifetime.RequestAuthority('one')
    pressed = authority.admit(1, 'Input.dispatchMouseEvent', facts.Intent.PRESS)
    authority.record(pressed, sent=True, response_valid=True, acknowledged=True)
    authority.admit(2, 'Input.dispatchMouseEvent', facts.Intent.RELEASE)
    before = triage.decide(triage.RequestFacts('control_lost', authority.facts()), triage.BrowserUse.READY)
    assert before.browser_use == 'unavailable'
    blocked = triage.decide(triage.RequestFacts('command_timeout', authority.facts(), ('ownership',)), before.browser_use)
    assert blocked.browser_use == 'blocked' and blocked.mission == 'report_only'
    fresh = triage.decide(triage.RequestFacts(None, facts.EffectFacts((), 'observation', True, False)), blocked.browser_use)
    assert fresh.browser_use == 'blocked'


@pytest.mark.parametrize('fault,status,permission,mission', [
    ('normal', 'success', 'closed', 'continue'),
    ('timeout', 'incomplete', 'closed', 'report_only'),
    ('cleanup_failure', 'incomplete', 'closed', 'report_only'),
    ('ownership', 'success', 'blocked', 'report_only'),
    ('protection', 'success', 'blocked', 'report_only'),
    ('uncontained', 'fatal', 'uncontained', 'stop'),
])
def test_BR_003_AG_005_AG_006_MI_035_closed_owner_publishes_no_operations(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, fault: str, status: str, permission: str,
    mission: str,
) -> None:
    import threading

    mission_module = importlib.import_module('plugins.signal-scout.scout_runtime.mission')
    gate = boundary.session
    boundary.browser.settings['browser']['request_timeout'] = 2
    entered, release = threading.Event(), threading.Event()
    owners, calls, stops = [], [], []
    native_close = boundary.browser.close
    native_execute = session_module.BrowserSession._execute
    def close() -> None:
        assert gate._requests is not None
        authority = gate._requests.active
        assert authority is not None
        owners.append(authority)
        entered.set()
        if fault == 'timeout':
            assert release.wait(10), 'Owned cleanup was not released'
        if fault in {'ownership', 'protection'}:
            authority.note(fault)
        if fault == 'uncontained':
            authority.contained = False
        if fault == 'cleanup_failure':
            raise OSError('Owned cleanup failed')
        native_close()
    def execute(
        self: BrowserSession, action: str, args: dict[str, str], invoke: InvokeEffect
    ) -> BrowserData | CommandResult | _ObservedEffect | None:
        calls.append(action)
        return native_execute(self, action, args, invoke)
    monkeypatch.setattr(boundary.browser, 'close', close)
    del gate._execute
    monkeypatch.setattr(session_module.BrowserSession, '_execute', execute)
    try:
        result = gate.request({'action': 'close', 'args': {}},
                              on_terminal=lambda _: stops.append(True))
        assert entered.is_set() and result['status'] == status, result
        assert result['execution_started'] is True
        decision = result['data']['triage']
        assert decision['browser_use'] == permission and decision['mission'] == mission, result
        assert decision['allowed_operations'] == []
        assert decision['operational_failure'] is (fault != 'normal')
        assert decision['secondary_failures'] == ([fault] if fault in {'ownership', 'protection'} else [])
        assert stops == ([True] if fault == 'uncontained' else [])
        assert result['data']['operation']['phase'] == 'cleanup'
        if fault == 'timeout':
            assert not release.is_set() and not owners[0].done.is_set()
            assert result['data']['failure']['kind'] == 'worker_timeout'
            assert is_action_failure(result['data']['failure'])
            assert result['data']['failure']['phase'] == 'cleanup'
            assert result['data']['capture']['state'] == 'unavailable'
            assert result['data']['worker']['termination_confirmed'] is False
        elif fault == 'cleanup_failure':
            assert result['data']['failure']['kind'] == 'unknown'
            assert is_action_failure(result['data']['failure'])
            assert result['data']['failure']['phase'] == 'cleanup'
        denied = gate.request({'action': 'snapshot', 'args': {}})
        assert denied['status'] == 'fatal' and denied['reason'] == 'Browser binding is closing or closed.'
        assert calls == ['close'] and boundary.effects == []
        control = mission_module.MissionControl(boundary.browser.settings['scout_mission'])
        control.accept(result)
        finished = control.finish({'completed': True, 'final_response': 'A verified finding.'})
        assert mission_module.MissionOutcome.from_native(finished) == (
            mission_module.MissionOutcome.SUCCESS if fault == 'normal' else mission_module.MissionOutcome.FAILURE)
        if fault == 'normal':
            assert finished == {'completed': True, 'final_response': 'A verified finding.'}
        else:
            assert finished['scout_incomplete'] and finished['final_response'].startswith('Partial research report\n\nA verified finding.')
    finally:
        release.set()
        if owners:
            assert owners[0].done.wait(5)
    assert boundary.closed == ([] if fault == 'cleanup_failure' else [True])


def test_BR_003_AG_005_AE_006_persistent_gate_blocks_ignored_partial_input(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = boundary.session
    boundary.browser.settings['scout_recovery']['strategy'] = 'reconnect'
    monkeypatch.setattr(lifetime._RequestBrowser, 'verify_control', lambda _: None)
    monkeypatch.setattr(session_module.BrowserSession, '_disconnect', lambda _: None)
    calls = []
    def connect(self: BrowserSession, timeout: float | None = None) -> None:
        self._cdp, _ = transport([{'id': 1, 'sessionId': 'owned', 'result': {}}])
        self._cdp.authority = self._authority
    def execute(
        self: BrowserSession, action: str, args: dict[str, str], invoke: InvokeEffect
    ) -> BrowserData | CommandResult | _ObservedEffect | None:
        calls.append(action)
        def compound() -> None:
            self._command('Input.dispatchKeyEvent', {'type': 'keyDown'}, 'owned')
            self._command('Input.dispatchKeyEvent', {'type': 'keyUp'}, 'owned')
        return invoke(compound)
    monkeypatch.setattr(session_module.BrowserSession, '_connect', connect)
    del gate._execute
    monkeypatch.setattr(session_module.BrowserSession, '_execute', execute)
    monkeypatch.setattr(session_module.BrowserSession, '_inspect_snapshot', lambda *_: '- heading "Current"')
    first = gate.request({'action': 'keypress', 'args': {'key': 'Enter'}})
    assert first['status'] == 'incomplete'
    assert first['data']['operation']['unresolved_input'] is True
    assert first['data']['triage']['browser_use'] == 'unavailable'
    denied = gate.request({'action': 'keypress', 'args': {'key': 'Enter'}})
    assert denied['status'] == 'rejected' and denied['execution_started'] is False
    assert calls == ['keypress']
    assert denied['data']['triage']['mission'] == 'report_only'


def test_AE_006_AG_005_runtime_exception_is_valid_reply_without_mutation_ack() -> None:
    cdp, sent = transport([{'id': 1, 'sessionId': 'owned', 'result': {
        'result': {'type': 'undefined'}, 'exceptionDetails': {'text': 'Throw after mutation'}}}])
    authority = cdp.authority = lifetime.RequestAuthority('one')
    cdp.command('Runtime.callFunctionOn', {}, 'owned', intent=facts.Intent.MUTATE)
    ticket = authority.facts().commands[0]
    assert ticket.sent and ticket.response_valid
    assert ticket.acknowledged is False
    assert authority.facts().public()['remote_effects'] == 'unknown'
    assert sent[0]['method'] == 'Runtime.callFunctionOn'


def test_BR_003_AE_006_AG_005_capture_ownership_fault_persists_after_acknowledged_input(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = boundary.session
    checks = []
    def verify(_: object) -> None:
        checks.append('verify')
        if len(checks) > 1:
            raise lifetime.OwnershipFailure('Controlled capture ownership mismatch')
    monkeypatch.setattr(lifetime._RequestBrowser, 'verify_control', verify)
    monkeypatch.setattr(session_module.BrowserSession, '_disconnect', lambda _: None)
    def connect(self: BrowserSession, timeout: float | None = None) -> None:
        self._cdp, _ = transport([{'id': 1, 'sessionId': 'owned', 'result': {}}])
        self._cdp.authority = self._authority
    def execute(
        self: BrowserSession, action: str, args: dict[str, str], invoke: InvokeEffect
    ) -> BrowserData | CommandResult | _ObservedEffect | None:
        invoke(lambda: self._command('Input.insertText', {'text': 'x'}, 'owned'))
        assert self._authority is not None
        self._authority.action_acknowledged = True
        return invoke(lambda: (_ for _ in ()).throw(TimeoutError('Observation reply missing')), phase_name='observation')
    monkeypatch.setattr(session_module.BrowserSession, '_connect', connect)
    del gate._execute
    monkeypatch.setattr(session_module.BrowserSession, '_execute', execute)
    result = gate.request({'action': 'type', 'args': {'ref': '@s1', 'text': 'x'}})
    assert result['status'] == 'incomplete'
    assert is_action_failure(result['data']['failure'])
    assert result['data']['failure']['action_acknowledged'] is True
    assert result['data']['failure']['remote_effects'] == 'acknowledged'
    assert result['data']['triage']['browser_use'] == 'blocked'
    assert result['data']['triage']['mission'] == 'report_only'
    assert result['data']['capture']['state'] == 'unavailable'
    denied = gate.request({'action': 'snapshot', 'args': {}})
    assert denied['status'] == 'rejected' and checks == ['verify', 'verify']


@pytest.mark.parametrize('failed_step,release_error', [(1, False), (2, False), (3, False), (3, True), (None, True)])
def test_AE_006_AG_005_type_focus_clear_and_insert_preserve_prior_mutations(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, failed_step: int | None, release_error: bool
) -> None:
    import json

    gate = boundary.session
    frame = SimpleNamespace(session='owned', parent=None)
    binding = SimpleNamespace(tab='owned-page', label_for=None)
    monkeypatch.setitem(gate._refs, '@s1', binding)
    monkeypatch.setattr(gate, '_execute', session_module.BrowserSession._execute.__get__(gate))
    monkeypatch.setattr(gate, '_frames', lambda _: SimpleNamespace(frames={'root': frame}))
    monkeypatch.setattr(gate, '_scroll', lambda *_: gate._command('DOM.scrollIntoViewIfNeeded', {}, 'owned'))
    monkeypatch.setattr(gate, '_point', lambda *_: (1, 1))
    monkeypatch.setattr(gate, '_type_target', lambda *_: (frame, 'object'))
    monkeypatch.setattr(gate, '_focus', lambda *_: (binding, None))
    monkeypatch.setattr(gate, '_inspect_snapshot', lambda _: '- heading "Current state"')
    cdp, sent = transport()
    gate._cdp = cdp
    authority = lifetime.RequestAuthority('typing')
    gate._authority = authority
    stage = [0]
    def receive(**kwargs: object) -> str:
        command = sent[-1]
        if command['method'] == 'Runtime.releaseObject' and release_error:
            return json.dumps({'id': command['id'], 'sessionId': 'owned',
                               'error': {'code': -32000, 'message': 'Release failed'}})
        if command['method'] in {'Runtime.callFunctionOn', 'Input.insertText'}:
            stage[0] += 1
            if stage[0] == failed_step:
                raise TimeoutError('Controlled mutation reply missing')
        return json.dumps({'id': command['id'], 'sessionId': 'owned', 'result': {'result': {'value': None}}})
    monkeypatch.setattr(cdp.connection, 'recv', receive)
    result = gate.dispatch({'action': 'type', 'args': {'ref': '@s1', 'text': 'x'}})
    assert is_action_failure(result['data']['failure'])
    failure = result['data']['failure']
    assert sent[-1]['method'] == 'Runtime.releaseObject'
    if failed_step is None:
        assert failure['kind'] == 'unknown' and failure['action_acknowledged']
        assert dict(failure['command'])['method'] == 'Runtime.releaseObject'
        return
    mutations = failure['commands']
    assert failure['kind'] == 'command_timeout' and failure['command'] == mutations[-1]
    assert authority.secondary_facts() == (('cleanup_unavailable',) if release_error else ())
    expected = ['DOM.scrollIntoViewIfNeeded', 'Runtime.callFunctionOn', 'Runtime.callFunctionOn', 'Input.insertText']
    assert [command['method'] for command in mutations] == expected[:failed_step + 1]
    assert all(command['intent'] == 'mutate' for command in mutations)
    assert all(command['acknowledged'] for command in mutations[:-1])
    assert mutations[-1]['sent'] is True and mutations[-1]['acknowledged'] is False
    assert is_action_failure(result['data']['failure'])
    assert result['data']['failure']['remote_effects'] == 'unknown'
    assert result['data']['capture']['state'] == 'fresh'


def test_BR_003_AG_005_uncontained_failure_preserves_stop_before_cleanup(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = boundary.session
    events = []
    monkeypatch.setattr(lifetime._RequestBrowser, 'verify_control', lambda _: None)
    def connect(self: BrowserSession, timeout: float | None = None) -> None:
        self._cdp, _ = transport()
        self._cdp.authority = self._authority
    def execute(
        self: BrowserSession, action: str, args: dict[str, str], invoke: InvokeEffect
    ) -> BrowserData | CommandResult | _ObservedEffect | None:
        assert self._authority is not None
        self._authority.contained = False
        return {'snapshot': 'Unavailable control', 'target_id': 'owned-page'}
    def disconnect(self: BrowserSession) -> None:
        events.append('cleanup')
        assert events[0] == 'stop'
    monkeypatch.setattr(session_module.BrowserSession, '_connect', connect)
    del gate._execute
    monkeypatch.setattr(session_module.BrowserSession, '_execute', execute)
    monkeypatch.setattr(session_module.BrowserSession, '_disconnect', disconnect)
    result = gate.request({'action': 'snapshot', 'args': {}}, on_terminal=lambda _: events.append('stop'))
    assert result['status'] == 'fatal'
    assert result['data']['triage']['mission'] == 'stop'
    assert events == ['stop', 'cleanup']


def test_AE_006_AG_005_switch_tab_acknowledgment_survives_observation_failure(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing_observation(target: str, *, selected: bool) -> NoReturn:
        assert target == 'existing-tab' and selected
        raise TimeoutError('Observation reply missing')

    gate = boundary.session
    frame = SimpleNamespace(session='owned', parent=None)
    cdp, sent = transport([{'id': 1, 'result': {}}])
    gate._cdp = cdp
    monkeypatch.setattr(gate, '_execute', session_module.BrowserSession._execute.__get__(gate))
    monkeypatch.setattr(gate, '_frames', lambda _: SimpleNamespace(frames={'root': frame}))
    monkeypatch.setattr(gate, '_page', missing_observation)
    monkeypatch.setattr(gate, '_snapshot', lambda *_: '- heading "Recovered"')
    result = gate.dispatch({'action': 'switch_tab', 'args': {'target_id': 'existing-tab'}})
    assert sent == [{'id': 1, 'method': 'Target.activateTarget', 'params': {'targetId': 'existing-tab'}}]
    assert result['status'] == 'incomplete' and result['execution_started'] is True
    assert is_action_failure(result['data']['failure'])
    assert result['data']['failure']['kind'] == 'command_timeout'
    mutation, = result['data']['failure']['commands']
    assert mutation['intent'] == 'mutate' and mutation['acknowledged'] is True
    assert result['data']['failure']['remote_effects'] == 'acknowledged'
    assert result['data']['failure']['phase'] == 'observation'
    assert result['data']['capture']['state'] == 'fresh'
    assert result['data']['target_id'] == 'existing-tab' and result['data']['snapshot'] == '- heading "Recovered"'


def test_BR_003_AG_010_denied_restart_does_not_disable_healthy_browser(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = boundary.session
    boundary.browser.settings['scout_recovery']['max_replacements'] = 0
    monkeypatch.setattr(lifetime._RequestBrowser, 'verify_control', lambda _: None)
    monkeypatch.setattr(session_module.BrowserSession, '_disconnect', lambda _: None)
    def connect(self: BrowserSession, timeout: float | None = None) -> None:
        self._cdp, _ = transport()
    monkeypatch.setattr(session_module.BrowserSession, '_connect', connect)
    denied = gate.request({'action': 'restart', 'args': {}})
    assert denied['status'] == 'rejected'
    assert denied['data']['triage']['browser_use'] == 'ready'
    assert denied['data']['triage']['mission'] == 'continue'
    observed = gate.request({'action': 'snapshot', 'args': {}})
    assert observed['status'] == 'success'
    assert observed['data']['snapshot'] == '- heading "Current observation"'
    assert boundary.effects == [('snapshot', {})]


def test_AG_010_pending_remote_work_keeps_cumulative_repair_clock(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [10.0]
    monkeypatch.setattr(lifetime.time, 'monotonic', lambda: clock[0])
    manager = lifetime.BrowserRequests(boundary.session)
    boundary.browser.settings['scout_recovery']['max_repair_seconds'] = 5
    manager.repair_elapsed = 2
    manager.remote_pending, manager.remote_pending_since = True, 10
    clock[0] = 12
    assert manager._remaining_repair() == 1
    manager._owner_budget({'budget': {'remaining_replacements': 1, 'pending': True}}, lifetime.RequestAuthority('status'))
    clock[0] = 14
    assert manager._remaining_repair() == 0
    manager._owner_budget({'budget': {'remaining_replacements': 1, 'pending': False}}, lifetime.RequestAuthority('status'))
    assert manager.repair_elapsed == 6 and manager.remote_pending_since is None
    clock[0] = 20
    assert manager._remaining_repair() == 0


def test_BR_003_AG_006_late_retired_generation_fault_cannot_disable_current_browser(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = boundary.session
    monkeypatch.setattr(lifetime._RequestBrowser, 'verify_control', lambda _: None)
    monkeypatch.setattr(session_module.BrowserSession, '_disconnect', lambda _: None)
    def connect(self: BrowserSession, timeout: float | None = None) -> None:
        self._cdp, _ = transport()
    monkeypatch.setattr(session_module.BrowserSession, '_connect', connect)
    manager = gate._requests = lifetime.BrowserRequests(gate)
    retired = lifetime.RequestAuthority('retired', generation=1)
    retired.revoke()
    boundary.browser.generation = 2
    retired.contained = False
    retired.done.set()
    manager.abandoned.append(retired)
    fresh = gate.request({'action': 'snapshot', 'args': {}})
    assert fresh['status'] == 'success' and fresh['data']['triage']['browser_use'] == 'ready'
    assert boundary.effects == [('snapshot', {})]
    current = lifetime.RequestAuthority('current', generation=2)
    current.contained = False
    manager.abandoned.append(current)
    stops = []
    failed = gate.request({'action': 'snapshot', 'args': {}}, on_terminal=lambda _: stops.append('hard-stop'))
    assert failed['status'] == 'fatal' and failed['data']['triage']['mission'] == 'stop'
    assert stops == ['hard-stop'] and boundary.effects == [('snapshot', {})]


def test_AG_006_AG_010_child_abort_failure_cannot_publish_reconnected_ready(boundary: BrowserBoundary) -> None:
    manager = lifetime.BrowserRequests(boundary.session)
    root = lifetime.RequestAuthority('root', generation=1)
    child = lifetime.RequestAuthority('child', parent=root)
    child.transport = AbortableTransport(abort=lambda: (_ for _ in ()).throw(OSError('Abort failed')))
    child.revoke()
    manager.active = root
    result = manager._finish(boundary.session, root, {'status': 'incomplete', 'reason': 'Reconnected.',
        'execution_started': True, 'data': {'recovery': {'kind': 'reconnected'}}})
    assert child.contained is False and root.snapshot().contained is False
    assert result['status'] == 'fatal' and result['data']['triage']['mission'] == 'stop'
    assert result['data']['triage']['browser_use'] == 'uncontained'


def test_BR_003_AG_006_outer_abandonment_fences_before_old_request_returns(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    gate = boundary.session
    monkeypatch.setattr(lifetime._RequestBrowser, 'verify_control', lambda _: None)
    monkeypatch.setattr(session_module.BrowserSession, '_disconnect', lambda _: None)
    parked, release = threading.Event(), threading.Event()
    sent = []
    def connect(self: BrowserSession, timeout: float | None = None) -> None:
        self._cdp, calls = transport([{'id': 1, 'sessionId': 'owned', 'result': {}}])
        self._cdp.authority = self._authority
        sent.append(calls)
    def execute(
        self: BrowserSession, action: str, args: dict[str, str], invoke: InvokeEffect
    ) -> BrowserData | CommandResult | _ObservedEffect | None:
        if action == 'keypress':
            invoke(lambda: self._command('Input.dispatchKeyEvent', {'type': 'keyDown'}, 'owned'))
            parked.set()
            assert release.wait(5)
            assert self._authority is not None
            self._authority.check()
        assert self._selected is not None
        return {'snapshot': '- heading "Accepted fresh generation"', 'target_id': self._selected}
    monkeypatch.setattr(session_module.BrowserSession, '_connect', connect)
    del gate._execute
    monkeypatch.setattr(session_module.BrowserSession, '_execute', execute)
    old = []
    caller = threading.Thread(target=lambda: old.append(gate.request({'action': 'keypress', 'args': {'key': 'Enter'}})))
    caller.start()
    try:
        assert parked.wait(5)
        assert gate._requests is not None
        assert caller.ident is not None
        gate._requests.abandon(parent_tid=caller.ident)
        denied = gate.request({'action': 'keypress', 'args': {'key': 'Enter'}})
        assert denied['status'] == 'rejected'
        assert denied['data']['triage']['browser_use'] == 'unavailable'
        assert len(sent[0]) == 1 and len(sent) == 1
        boundary.browser.generation = 2
        gate._requests.use = triage.BrowserUse.READY
        gate._requests.replacement_required = False
        gate._selected = 'fresh-page'
        monkeypatch.setattr(gate, '_refs', {'@s999': 'fresh reference'})
        fresh = gate.request({'action': 'snapshot', 'args': {}})
        assert fresh['status'] == 'success'
        release.set()
        caller.join(5)
        assert not caller.is_alive() and old[0]['status'] == 'incomplete'
        assert gate._requests.use is triage.BrowserUse.READY
        assert gate._selected == 'fresh-page' and gate._refs == {'@s999': 'fresh reference'}
    finally:
        release.set()
        caller.join(5)


def test_BR_003_AG_005_MI_032_machinery_read_timeout_advances_mission_failure_limit(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch
) -> None:
    mission = importlib.import_module('plugins.signal-scout.scout_runtime.mission')
    state = mission.MissionControl({
        'research_model_requests': 10, 'research_seconds': 100, 'max_consecutive_failures': 2,
        'finalization_model_requests': 2, 'finalization_seconds': 10})
    gate = boundary.session
    monkeypatch.setattr(lifetime._RequestBrowser, 'verify_control', lambda _: None)
    monkeypatch.setattr(session_module.BrowserSession, '_disconnect', lambda _: None)
    def connect(self: BrowserSession, timeout: float | None = None) -> None:
        self._cdp, _ = transport()
        self._cdp.authority = self._authority
    def execute(
        self: BrowserSession, action: str, args: dict[str, str], invoke: InvokeEffect
    ) -> BrowserData | CommandResult | _ObservedEffect | None:
        return invoke(lambda: self._command('Target.getTargets'))
    monkeypatch.setattr(session_module.BrowserSession, '_connect', connect)
    monkeypatch.setattr(session_module.BrowserSession, '_inspect_snapshot', lambda *_: '- heading "Current"')
    del gate._execute
    monkeypatch.setattr(session_module.BrowserSession, '_execute', execute)
    for count in (1, 2):
        result = gate.request({'action': 'list_tabs', 'args': {}})
        assert result['data']['failure']['kind'] == 'command_timeout'
        assert result['data']['triage']['operational_failure'] is True
        assert result['data']['triage']['browser_use'] == 'ready'
        state.accept(result)
        assert state.failures == count
    assert state.mode == 'report_only'


@pytest.mark.parametrize('fault,permission', [(ValueError('Unknown capture protocol'), 'unavailable'),
                                            (TimeoutError('Capture reply missing'), 'ready')])
def test_AG_005_AG_010_new_capture_fault_outranks_earlier_reconnect_proof(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, fault: TimeoutError | ValueError, permission: str
) -> None:
    boundary.browser.settings['scout_recovery'].update(reconnect_attempts=1, strategy='reconnect')
    gate = boundary.session
    monkeypatch.setattr(lifetime._RequestBrowser, 'verify_control', lambda _: None)
    monkeypatch.setattr(session_module.BrowserSession, '_disconnect', lambda _: None)
    def connect(self: BrowserSession, timeout: float | None = None) -> None:
        self._cdp, _ = transport()
        self._cdp.authority = self._authority
    monkeypatch.setattr(session_module.BrowserSession, '_connect', connect)
    monkeypatch.setattr(session_module.BrowserSession, '_inspect_snapshot', lambda *_: (_ for _ in ()).throw(fault))
    manager = lifetime.BrowserRequests(gate)
    authority = lifetime.RequestAuthority('root')
    private = manager._fork(gate, authority)
    repaired = manager._repair(private, authority, gate._result('incomplete', started=True,
        data={'failure': {'kind': 'control_lost'}}))
    assert repaired['data']['recovery']['kind'] == 'reconnected'
    manager.active = authority
    result = manager._finish(private, authority, repaired)
    assert result['data']['triage']['browser_use'] == permission


def test_AE_006_AG_005_neutral_missing_reply_preserves_uncertainty_without_disabling_control() -> None:
    authority = lifetime.RequestAuthority('navigation')
    ticket = authority.admit(1, 'Page.navigate', facts.Intent.MUTATE)
    authority.record(ticket, sent=True)
    missing = authority.failure('command_timeout')
    result = triage.decide(triage.RequestFacts('command_timeout', missing), triage.BrowserUse.READY)
    assert result.browser_use == 'ready' and result.operational_failure is True
    assert missing.public()['remote_effects'] == 'unknown'
    authority.revoke()
    expired = triage.decide(authority.snapshot(), triage.BrowserUse.READY)
    assert expired.browser_use == 'ready' and expired.mission == 'continue'
    assert authority.feedback()['data']['capture']['state'] == 'unavailable'
    down = lifetime.RequestAuthority('partial')
    down.admit(1, 'Input.dispatchMouseEvent', facts.Intent.PRESS)
    down.revoke()
    assert triage.decide(down.snapshot(), triage.BrowserUse.READY).browser_use == 'unavailable'


def test_AG_006_AG_010_repair_time_charged_before_abandoned_worker_finishes(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]
    monkeypatch.setattr(lifetime.time, 'monotonic', lambda: now[0])
    boundary.browser.settings['scout_recovery']['max_repair_seconds'] = 5
    manager = lifetime.BrowserRequests(boundary.session)
    root = lifetime.RequestAuthority('root')
    child = lifetime.RequestAuthority('repair', parent=root)
    manager._begin_repair(child)
    now[0] = 3
    assert manager._remaining_repair() == 2
    child.revoke()
    assert not child.done.is_set()
    assert manager._remaining_repair() == 2
    now[0] = 4
    child.done.set()
    manager._end_repair()
    manager._end_repair()
    assert manager.repair_elapsed == 3 and manager._remaining_repair() == 2
    manager._owner_budget({'budget': {'remaining_replacements': 0, 'pending': False}}, root)
    manager._owner_budget({'budget': {'remaining_replacements': 2, 'pending': False}}, root)
    assert manager.replacements_remaining == 0
    root.revoke()
    with pytest.raises(lifetime.RequestRevoked):
        manager._owner_budget({'budget': {'remaining_replacements': 1, 'pending': True}}, root)
    assert manager.remote_pending is False


@pytest.mark.parametrize('current_generation,child_generation,expected', [(1, 1, 'fatal'), (2, 1, 'success'), (1, 2, 'fatal')])
@pytest.mark.parametrize('admission', ['browser', 'tool', 'model'])
def test_BR_004_AG_006_AG_010_MI_035_late_child_gates_all_admission(
    boundary: BrowserBoundary, native_plugin: ModuleType, monkeypatch: pytest.MonkeyPatch,
    current_generation: int, child_generation: int, expected: str, admission: str,
) -> None:
    from copy import deepcopy
    import threading

    gate = boundary.session
    boundary.browser.settings['scout_recovery'].update(reconnect_attempts=2, attempt_timeout=2)
    monkeypatch.setattr(lifetime._RequestBrowser, 'verify_control', lambda _: None)
    parked, release = threading.Event(), threading.Event()
    abort_entered, abort_release = threading.Event(), threading.Event()
    old, connections = [], []
    def connect(self: BrowserSession, timeout: float | None = None) -> None:
        token = self._authority
        assert token is not None
        connections.append(token.call_id)
        late = token.parent is not None and token.call_id.endswith('-reconnect-0')
        def abort() -> None:
            if late:
                abort_entered.set()
                assert abort_release.wait(10)
                raise OSError('Late handoff abort failed')
        resource = AbortableTransport(capture_deadline=None, abort=abort, close=lambda: None, reusable=False)
        if late:
            token.generation = child_generation
            old.append(token)
            parked.set()
            assert release.wait(10)
        token.attach(resource)
        monkeypatch.setattr(self, '_cdp', resource)
    first = [True]
    def execute(
        self: BrowserSession, action: str, args: dict[str, str], invoke: InvokeEffect
    ) -> BrowserData | CommandResult | _ObservedEffect | None:
        if first[0]:
            first[0] = False
            return invoke(lambda: (_ for _ in ()).throw(session_module.ControlUnavailable('Initial control lost')))
        invoke(lambda: boundary.effects.append('snapshot'))
        assert self._selected is not None
        return {'snapshot': '- heading "Current owned page"', 'target_id': self._selected}
    monkeypatch.setattr(session_module.BrowserSession, '_connect', connect)
    monkeypatch.setattr(session_module.BrowserSession, '_disconnect', lambda self: setattr(self, '_cdp', None))
    monkeypatch.setattr(session_module.BrowserSession, '_inspect_snapshot', lambda *_: '- heading "Recovered page"')
    del gate._execute
    monkeypatch.setattr(session_module.BrowserSession, '_execute', execute)
    try:
        recovered = gate.request({'action': 'snapshot', 'args': {}}, call_id='normal-root')
        assert parked.is_set() and recovered['data']['recovery']['kind'] == 'reconnected'
        assert recovered['data']['recovery']['reconnect_attempts'] == 2
        assert recovered['data']['triage']['browser_use'] == 'ready'
        accepted = deepcopy(recovered)
        root = old[0].parent
        assert root.done.is_set() and not old[0].done.is_set()
        assert gate._requests is not None
        assert gate._requests.abandoned == [root]
        assert gate.request({'action': 'snapshot', 'args': {}})['status'] == 'success'
        assert gate._requests.abandoned == [root] and boundary.effects == ['snapshot']
        boundary.browser.generation = current_generation
        release.set()
        assert abort_entered.wait(5)
        original_done = root.done.is_set
        def complete_at_retirement() -> bool:
            abort_release.set()
            assert old[0].done.wait(5)
            return original_done()
        monkeypatch.setattr(root.done, 'is_set', complete_at_retirement)
        before = len(connections)
        stops = []
        if admission == 'browser':
            result = gate.request({'action': 'snapshot', 'args': {}}, on_terminal=lambda _: stops.append(True))
            assert result['status'] == expected
            assert stops == ([True] if expected == 'fatal' else [])
            assert len(connections) == before + (0 if expected == 'fatal' else 1)
            assert boundary.effects == (['snapshot'] if expected == 'fatal' else ['snapshot', 'snapshot'])
        else:
            import json
            from hermes_cli.plugins import get_plugin_manager
            from tests.signal_scout.support.model import dispatch
            from tests.signal_scout.support.model_fixture import load_model_fixture

            scope = load_model_fixture()
            mission = importlib.import_module('plugins.signal-scout.scout_runtime.mission')
            state = mission.MissionControl({
                'research_model_requests': 10, 'research_seconds': 100,
                'finalization_model_requests': 2, 'finalization_seconds': 10, 'max_consecutive_failures': 5})
            state.require_report('Research allowance reached.')
            def plan(index: int, kwargs: JsonObject) -> SimpleNamespace:
                assert expected == 'success' and index == 1, 'Uncontained owned worker admitted provider'
                return scope['response'](content='Earlier verified finding.')
            plugin = get_plugin_manager()._plugins['signal-scout'].module
            assert plugin is not None
            models = plugin.model_requests
            with scope['fake_main'](plan) as (agent, requests):
                def stop() -> None:
                    stops.append(True)
                    agent.interrupt(hard_cancel=True)
                with native_plugin.bind_browser(gate, action_reference=native_plugin.load_action_reference(),
                        on_fatal=stop, control=state), models.bind_model_requests(agent, max_attempts=1, control=state):
                    if admission == 'tool':
                        result = json.loads(dispatch({'action': 'snapshot', 'args': {}}))
                        assert result['status'] == ('fatal' if expected == 'fatal' else 'incomplete')
                        assert result['data']['triage']['mission'] == ('stop' if expected == 'fatal' else 'report_only')
                        assert stops == ([True] if expected == 'fatal' else [])
                        assert requests == []
                    else:
                        result = agent.run_conversation('Report earlier available findings.')
                        assert len(requests) == (0 if expected == 'fatal' else 1)
                        assert bool(result.get('completed')) is (expected == 'success')
                        assert state.hard_stopped is (expected == 'fatal')
                assert len(connections) == before and boundary.effects == ['snapshot']
        assert recovered == accepted
    finally:
        release.set()
        abort_release.set()
        if old:
            assert old[0].done.wait(5)


def test_AG_006_AG_010_overlapping_settlement_cannot_drop_new_repair_charge(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    now = [0.0]
    monkeypatch.setattr(lifetime.time, 'monotonic', lambda: now[0])
    boundary.browser.settings['scout_recovery']['max_repair_seconds'] = 5
    manager = lifetime.BrowserRequests(boundary.session)
    old = lifetime.RequestAuthority('old')
    fresh = lifetime.RequestAuthority('fresh')
    manager._begin_repair(old)
    parked, release, entering = threading.Event(), threading.Event(), threading.Event()
    def old_done() -> bool:
        parked.set()
        assert release.wait(5)
        return True
    monkeypatch.setattr(old.done, 'is_set', old_done)
    now[0] = 3
    errors = []
    def settle() -> None:
        try:
            manager._end_repair()
        except Exception as error:
            errors.append(error)
    def admit() -> None:
        entering.set()
        try:
            manager._begin_repair(fresh)
        except Exception as error:
            errors.append(error)
    previous = threading.Thread(target=settle)
    incoming = threading.Thread(target=admit)
    previous.start()
    try:
        assert parked.wait(5)
        incoming.start()
        assert entering.wait(5)
        release.set()
        previous.join(5)
        incoming.join(5)
        assert not previous.is_alive() and not incoming.is_alive() and errors == []
        assert set(manager.repair_pending) == {fresh}
        assert manager.repair_elapsed == 3
        now[0] = 4
        assert manager._remaining_repair() == 1
    finally:
        release.set()
        previous.join(5)
        if incoming.ident is not None:
            incoming.join(5)
