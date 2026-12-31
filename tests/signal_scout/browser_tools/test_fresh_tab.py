from __future__ import annotations

import importlib
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, TypeAlias

import pytest

from tests.signal_scout.integration.test_research_context_delivery import native_research
from tests.signal_scout.support.unit_browser import cdp_module

if TYPE_CHECKING:
    from scout_runtime.browser.lifetime import RequestAuthority, _RequestBrowser
    from scout_runtime.browser.owner import Browser
    from scout_runtime.browser.session import BrowserSession

    from tests.signal_scout.integration.test_research_context_delivery import PlanReply
    from tests.signal_scout.support.model import JsonObject
    from tests.signal_scout.support.unit_browser import BrowserBoundary

    Renderer: TypeAlias = tuple[BrowserSession, "Chromium"]
    OwnedRenderer: TypeAlias = tuple[BrowserSession, "Chromium", SimpleNamespace]

lifetime = importlib.import_module('plugins.signal-scout.scout_runtime.browser.lifetime')
mission = importlib.import_module('plugins.signal-scout.scout_runtime.mission')


class Chromium:
    def __init__(self) -> None:
        self.pages = {'owned-page': 'https://public.test/'}
        self.documents = {'owned-page': ('loading', '')}
        self.commands = []
        self.connections = []
        self.events = []
        self.activation_events = []
        self.missing: list[tuple[str | None, str, str | None]] = []
        self.marker = True
        self.create_error = None
        self.protocol_failure = None

    def connect(self, *_: object, **__: object) -> SimpleNamespace:
        pending = []
        wire = SimpleNamespace(closed=False, pending=pending)
        self.connections.append(wire)

        def send(raw: str) -> None:
            packet = json.loads(raw)
            method, params = packet['method'], packet['params']
            session = packet.get('sessionId')
            tab = session and session.removeprefix('session-')
            self.commands.append((tab, method, params))
            if method == 'Target.createTarget' and self.create_error:
                pending.append({'id': packet['id'], 'error': {'code': -32000, 'message': self.create_error}})
                return
            if method == 'Target.activateTarget':
                pending.extend(self.activation_events)
            if self.protocol_failure == (tab, method):
                pending.extend(self.events)
                self.events.clear()
                pending.append({'id': packet['id'], 'sessionId': session,
                                'error': {'code': -32000, 'message': 'Renderer failed'}})
                return
            if self.missing and self.missing[0] == (tab, method, params.get('frameId')):
                self.missing.pop(0)
                pending.extend(self.events)
                self.events.clear()
                return
            reply = self.reply(tab, method, params)
            pending.append({'id': packet['id'], 'sessionId': session, 'result': reply})

        def recv(**_: object) -> str:
            if not pending:
                raise TimeoutError('Missing renderer reply.')
            return json.dumps(pending.pop(0))

        def close() -> None:
            wire.closed = True

        wire.send, wire.recv, wire.close_socket, wire.close = send, recv, close, close
        return wire

    def reply(self, tab: str, method: str, params: JsonObject) -> JsonObject:
        ready_state, title = self.documents.get(tab, ('complete', ''))
        if method == 'Target.getTargets':
            return {'targetInfos': [{'targetId': key, 'type': 'page', 'url': url, 'title': ''}
                                    for key, url in self.pages.items()]}
        if method == 'Target.attachToTarget':
            return {'sessionId': 'session-' + params['targetId']}
        if method == 'Target.createTarget':
            self.pages['fresh'] = params['url']
            return {'targetId': 'fresh'}
        if method == 'Target.closeTarget':
            del self.pages[params['targetId']]
            return {'success': True}
        if method == 'Page.navigate':
            return {'frameId': 'root', 'loaderId': 'new'}
        if method == 'Page.getFrameTree':
            return {'frameTree': {'frame': {'id': 'root', 'loaderId': 'main'},
                                  'childFrames': [{'frame': {'id': 'child', 'loaderId': 'nested'}}]}}
        if method == 'Page.createIsolatedWorld':
            return {'executionContextId': 5}
        if method == 'Runtime.evaluate':
            if 'document.body?.innerText' in params['expression']:
                return {'result': {'value': 'PID namespaces Yes Network namespaces Yes Seccomp-BPF sandbox Yes'}}
            if params['expression'] == 'document':
                return {'result': {'objectId': 'doc'}}
            if params['expression'] == 'document.readyState':
                return {'result': {'value': ready_state}}
            if params['expression'] == '({url:location.href,readyState:document.readyState})':
                return {'result': {'value': {'url': self.pages[tab], 'readyState': ready_state}}}
            if params['expression'] in ('globalThis.__scoutPageChanges?.()', 'globalThis.__scoutPageChanges?.(0)'):
                return {'result': {'value': {'id': tab, 'sequence': 0, 'records': [],
                                             'blank': self.pages[tab] == 'about:blank'}}}
            return {'result': {'value': self.marker}}
        if method == 'DOM.describeNode':
            return {'node': {'backendNodeId': 4}}
        if method == 'Accessibility.getFullAXTree':
            return {'nodes': [{'frameId': params['frameId'], 'nodeId': '1', 'backendDOMNodeId': 4,
                               'role': {'value': 'RootWebArea'},
                               'name': {'value': title if params['frameId'] == 'root' else ''}}]}
        return {}

    def effects(self) -> list[tuple[str, JsonObject]]:
        return [(method, params) for _, method, params in self.commands
                if method in {'Target.createTarget', 'Target.activateTarget', 'Target.closeTarget',
                              'Page.navigate', 'Page.reload'} or method.startswith('Input.')]


@pytest.fixture
def renderer(boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch) -> Iterator[Renderer]:
    gate = boundary.session
    del gate._execute, gate._tabs, gate._snapshot, gate._run
    gate._cdp = None
    chrome = Chromium()
    monkeypatch.setattr(cdp_module, 'connect', chrome.connect)
    monkeypatch.setattr(lifetime._RequestBrowser, 'verify_control', lambda self: None)
    yield gate, chrome
    gate._disconnect()


ROOT = ('owned-page', 'Page.getFrameTree', None)
CRASH = {'method': 'Inspector.targetCrashed', 'sessionId': 'session-owned-page'}
CREATE = ('Target.createTarget', {'url': 'about:blank', 'background': True})
ACTIVATE = ('Target.activateTarget', {'targetId': 'fresh'})
CLOSE = ('Target.closeTarget', {'targetId': 'fresh'})


def test_BR_008_switch_to_loading_tab_delivers_ready_text_once(renderer: Renderer) -> None:
    gate, chrome = renderer
    gate._permissions['screenshot'] = 'blocked'
    chrome.pages['report'] = 'https://public.test/report'
    chrome.documents['report'] = ('loading', 'Loading report')
    switched = gate.request({'action': 'switch_tab', 'args': {'target_id': 'report'}})
    assert switched['status'] == 'success' and switched['data']['target_id'] == 'report'
    assert 'Loading report' in switched['data']['snapshot']

    chrome.documents['report'] = ('interactive', 'Quarterly results')
    page = gate.take_page_observation()
    assert page is not None and page.failure is None and page.snapshot is not None
    assert 'Quarterly results' in page.snapshot and 'Loading report' not in page.snapshot
    assert gate.take_page_observation() is None


@pytest.mark.parametrize('events', [[], [CRASH, CRASH],
    [{'method': 'Target.targetCrashed', 'params': {'targetId': 'owned-page'}}]])
def test_BR_003_AG_004_AG_010_acknowledged_navigate_recovers_without_replay(
    renderer: Renderer, monkeypatch: pytest.MonkeyPatch, events: list[JsonObject]
) -> None:
    gate, chrome = renderer
    monkeypatch.setitem(gate._refs, '@s1', SimpleNamespace(tab='owned-page'))
    monkeypatch.setattr(gate, "_page_cursor", object())
    chrome.events = list(events)
    chrome.missing = [('owned-page', 'Page.createIsolatedWorld', 'root'), ROOT]
    url = 'https://public.test/third-source'
    result = gate.request({'action': 'navigate', 'args': {'url': url}})
    assert result['status'] == 'incomplete' and result['execution_started'] is True
    data = result['data']
    assert data['failure']['kind'] == 'command_timeout'
    assert data['operation']['remote_effects'] == 'acknowledged'
    assert [cmd['method'] for cmd in data['operation']['commands']] == ['Page.navigate']
    assert data['triage']['browser_use'] == 'ready' and data['triage']['operational_failure'] is True
    repair = data['recovery']
    assert repair['kind'] == 'fresh_tab' and repair['previous_target_id'] == 'owned-page'
    assert repair['session_state_lost'] is repair['action_replayed'] is False
    assert repair['target_id'] == data['target_id'] == gate._selected == 'fresh'
    assert gate._refs == {} and gate._page_cursor is None
    assert chrome.effects() == [('Page.navigate', {'url': url}), CREATE, ACTIVATE]
    assert all(connection.closed for connection in chrome.connections)
    assert gate.request({'action': 'snapshot', 'args': {}})['data']['target_id'] == 'fresh'


def test_AG_004_AG_010_live_document_after_one_timeout_keeps_selection(renderer: Renderer) -> None:
    gate, chrome = renderer
    chrome.missing = [ROOT]
    chrome.events = [{'method': 'Inspector.targetCrashed', 'sessionId': 'foreign'},
                     {'method': 'Target.targetCrashed', 'params': {'targetId': 'other'}}]
    result = gate.request({'action': 'snapshot', 'args': {}})
    assert result['data']['failure']['kind'] == 'command_timeout'
    assert gate._selected == 'owned-page' and chrome.effects() == []
    assert all(connection.closed for connection in chrome.connections)
    assert any(tab == 'owned-page' and method == 'Runtime.evaluate' and params.get('returnByValue')
               for tab, method, params in chrome.commands)


@pytest.mark.parametrize('missing,events', [
    (('owned-page', 'Page.createIsolatedWorld', 'child'), []),
    (ROOT, [{'method': 'Page.javascriptDialogOpening', 'sessionId': 'session-owned-page'}]),
    (ROOT, [CRASH, {'method': 'Target.detachedFromTarget', 'params': {'sessionId': 'session-owned-page'}}]),
])
def test_AG_004_AG_010_unrelated_timeout_is_not_a_page_crash(
    renderer: Renderer, missing: tuple[str, str, str | None], events: list[JsonObject]
) -> None:
    gate, chrome = renderer
    chrome.missing = [missing, ROOT]
    chrome.events = list(events)
    result = gate.request({'action': 'snapshot', 'args': {}})
    assert result['data']['failure']['kind'] == 'command_timeout'
    assert gate._selected == 'owned-page' and chrome.effects() == []
    assert len(chrome.connections) == 1


@pytest.fixture
def owned(renderer: Renderer, monkeypatch: pytest.MonkeyPatch) -> OwnedRenderer:
    gate, chrome = renderer
    browser = gate._browser
    browser.settings['scout_recovery']['restart_attempts'] = 3
    host = SimpleNamespace(status='ready', reason=None, pending=False, restarts=[], limit=2, lose_reply=False,
                           endpoint=browser.endpoint, generation=1)

    def request(operation: str, generation: int, authority: RequestAuthority, timeout: float) -> JsonObject:
        authority.check()
        if operation == 'restart':
            host.restarts.append(generation)
            host.status, host.generation, host.endpoint = 'ready', 2, 'ws://replacement'
            chrome.pages = {'new': 'about:blank'}
            if host.lose_reply:
                raise TimeoutError('Lost owner reply')
        return {'status': host.status, 'generation': host.generation, 'reason': host.reason,
                'owned': SimpleNamespace(generation=host.generation, endpoint=host.endpoint),
                'budget': {'pending': host.pending, 'remaining_replacements': host.limit - len(host.restarts)}}

    def accept(replacement: Browser) -> None:
        browser.endpoint, browser.generation = replacement.endpoint, replacement.generation
        browser.sandbox_status = replacement.sandbox_status

    monkeypatch.setattr(browser, "accept_replacement", accept)
    monkeypatch.setattr(browser, "recovery", host)
    host.request = request
    return gate, chrome, host


FRESH_ROOT = ('fresh', 'Page.getFrameTree', None)


@pytest.mark.parametrize('scenario,target,reloads', [
    ('healthy', 'owned-page', 2), ('responsive', 'owned-page', 2), ('switch', 'report', 2),
    ('fresh_tab', 'fresh', 1), ('restarted', 'new', 1),
])
def test_AG_004_AG_010_native_batch_respects_recovery_selection(
    owned: OwnedRenderer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, target: str, reloads: int,
) -> None:
    gate, chrome, host = owned
    first = {'action': 'snapshot', 'args': {}}
    if scenario == 'switch':
        chrome.pages['report'] = 'https://public.test/report'
        first = {'action': 'switch_tab', 'args': {'target_id': 'report'}}
    elif scenario == 'restarted':
        host.status = 'unavailable'
    elif scenario in {'responsive', 'fresh_tab'}:
        chrome.missing = [ROOT] if scenario == 'responsive' else [ROOT, ROOT]
    reload_tab = {'action': 'reload', 'args': {}}

    def plan(index: int, _: JsonObject) -> PlanReply:
        if index == 1:
            return [{'type': 'function_call', 'id': f'fc_{i}', 'call_id': f'batch_{i}', 'name': 'browser_scout',
                     'arguments': json.dumps(action), 'status': 'completed'}
                    for i, action in enumerate((first, {'action': 'list_tabs', 'args': {}}, reload_tab))]
        if index == 2:
            return reload_tab
        return 'Checked the selected page.'

    with native_research(tmp_path, monkeypatch, plan, browser_result=gate.request) as (research, _, wires, *_):
        answer = research.turn('Check the selected page.')
    assert answer['completed'] is True and len(wires) == 3
    assert [tab for tab, method, _ in chrome.commands if method == 'Page.reload'] == [target] * reloads
    outputs = [item['output'] for item in wires[1]['input'] if item.get('type') == 'function_call_output']
    assert '"tabs":' in outputs[1]
    if reloads == 1:
        assert f'"kind": "{scenario}"' in outputs[0]
        assert '"status": "rejected"' in outputs[2] and '"execution_started": false' in outputs[2]


@pytest.mark.parametrize('failure', ['host', 'fresh', 'create', 'lost_reply'])
def test_BR_003_AG_010_SR_005_unusable_browser_gets_one_verified_replacement(
    owned: OwnedRenderer, failure: str
) -> None:
    gate, chrome, host = owned
    if failure == 'host':
        host.status = 'unavailable'
    else:
        chrome.missing = [ROOT, ROOT, FRESH_ROOT]
        host.lose_reply = failure == 'lost_reply'
        if failure == 'create':
            chrome.create_error = 'Failed to open a new tab'
    result = gate.request({'action': 'snapshot', 'args': {}})
    assert result['status'] == 'incomplete' and result['execution_started'] is False
    data = result['data']
    assert data['failure']['kind'] == ('control_lost' if failure == 'host' else 'command_timeout')
    assert host.restarts == [1] and gate._browser.generation == 2
    assert data['recovery']['kind'] == 'restarted' and data['recovery']['session_state_lost']
    assert data['recovery']['action_replayed'] is False
    assert data['triage']['browser_use'] == 'ready' and data['triage']['operational_failure']
    assert gate._browser.sandbox_status is not None
    assert data['target_id'] == 'new' and 'Seccomp-BPF sandbox Yes' in gate._browser.sandbox_status
    assert gate.request({'action': 'snapshot', 'args': {}})['data']['target_id'] == 'new'


@pytest.mark.parametrize('denied', ['permission', 'strategy', 'replacements'])
def test_BR_003_AG_010_unusable_browser_respects_replacement_limits(owned: OwnedRenderer, denied: str) -> None:
    gate, chrome, host = owned
    policy = gate._browser.settings['scout_recovery']
    if denied == 'permission':
        gate._permissions.pop('restart')
    elif denied == 'strategy':
        policy['strategy'] = 'reconnect'
    else:
        policy['max_replacements'] = 0
    chrome.missing = [ROOT, ROOT, FRESH_ROOT]
    result = gate.request({'action': 'snapshot', 'args': {}})
    triage = result['data']['triage']
    assert triage['browser_use'] == 'unavailable' and triage['mission'] == 'report_only'
    assert host.restarts == [] and chrome.effects() == [CREATE, CLOSE]


@pytest.mark.parametrize('reason', ['sibling', 'slow_sibling', 'crash_error', 'no_permission', 'marker',
                                    'ambiguous', 'refused', 'read_error'])
def test_BR_003_AG_004_AG_010_inconclusive_or_usable_browser_stays_owned(
    owned: OwnedRenderer, reason: str
) -> None:
    gate, chrome, host = owned
    chrome.missing = [ROOT, ROOT]
    expected = [CREATE, CLOSE]
    if reason in {'sibling', 'slow_sibling', 'crash_error'}:
        chrome.pages['sibling'] = 'https://public.test/kept'
        chrome.missing.append(FRESH_ROOT)
        if reason == 'slow_sibling':
            chrome.missing.append(('sibling', 'Page.getFrameTree', None))
        elif reason == 'crash_error':
            chrome.events.append(CRASH)
            chrome.protocol_failure = ('owned-page', 'Page.getFrameTree')
            chrome.missing = [FRESH_ROOT]
    elif reason == 'no_permission':
        gate._permissions.pop('switch_tab')
        expected = []
    elif reason == 'marker':
        chrome.marker = False
    elif reason == 'read_error':
        chrome.protocol_failure = ('fresh', 'Page.getFrameTree')
    elif reason == 'ambiguous':
        chrome.missing.append((None, 'Target.createTarget', None))
        expected = [CREATE]
    else:
        chrome.create_error = 'Not allowed'
        expected = [CREATE]
    control = mission.MissionControl(gate._browser.settings['scout_mission'])
    result = control.accept(gate.request({'action': 'snapshot', 'args': {}}))
    assert result['data']['triage']['browser_use'] == 'ready'
    assert host.restarts == [] and gate._selected == 'owned-page'
    assert chrome.effects() == expected
    page = gate.take_page_observation()
    assert page is not None
    assert page.note and page.failure is None and control.failures == 1
    if 'sibling' in chrome.pages:
        switched = gate.request({'action': 'switch_tab', 'args': {'target_id': 'sibling'}})
        assert switched['status'] == 'success' and switched['data']['target_id'] == 'sibling'


@pytest.mark.parametrize('status,reason,pending,generation', [
    ('unavailable', None, True, 1), ('unavailable', 'closing', False, 1),
    ('unavailable', None, False, 2), ('busy', 'repair_in_progress', True, 1),
    ('failed', 'repair_failed', False, 1)])
def test_AG_010_SR_005_no_replacement_from_ambiguous_owner_status(
    owned: OwnedRenderer, status: str, reason: str | None, pending: bool, generation: int
) -> None:
    gate, chrome, host = owned
    host.status, host.reason, host.pending, host.generation = status, reason, pending, generation
    result = gate.request({'action': 'snapshot', 'args': {}})
    assert result['status'] == 'incomplete' and result['execution_started'] is False
    assert chrome.effects() == host.restarts == [] and gate._browser.generation == 1


def test_AG_005_AG_010_MI_032_failed_owner_checks_reach_partial_report(owned: OwnedRenderer) -> None:
    gate, chrome, host = owned
    control = mission.MissionControl(gate._browser.settings['scout_mission'])
    request = {'action': 'snapshot', 'args': {}}
    for count in range(1, 6):
        host.status, host.reason, host.pending = 'busy', 'repair_in_progress', True
        busy = control.accept(gate.request(request))
        assert busy['data']['recovery']['kind'] == 'busy' and control.failures == count - 1
        host.status, host.reason, host.pending = 'failed', 'repair_failed', False
        result = control.accept(gate.request(request))
        assert result['status'] == 'incomplete' and result['execution_started'] is False
        assert control.failures == count
        assert result['data']['failure']['kind'] == 'owner_check_failed'
        assert result['data']['triage']['mission'] == ('report_only' if count == 5 else 'continue')
    assert host.restarts == chrome.effects() == [] and control.mode == 'report_only'
    report = control.finish()
    assert report['scout_incomplete'] and 'Consecutive operational failure allowance reached.' in report['final_response']


@pytest.mark.parametrize('reply', ['failed', 'unchanged', 'lost'])
def test_AG_010_SR_005_restart_verifies_only_a_new_generation(
    owned: OwnedRenderer, monkeypatch: pytest.MonkeyPatch, reply: str,
) -> None:
    gate, chrome, host = owned
    gate._browser.settings['scout_recovery']['restart_attempts'] = 2
    request = host.request
    host.lose_reply = reply == 'lost'

    def restart(operation: str, generation: int, authority: RequestAuthority, timeout: float) -> JsonObject:
        if operation == 'restart' and reply != 'lost':
            host.restarts.append(generation)
            if reply == 'failed':
                return {'status': 'failed', 'generation': generation, 'reason': 'repair_failed'}
            operation = 'status'
        return request(operation, generation, authority, timeout)

    monkeypatch.setattr(host, 'request', restart)
    result = gate.request({'action': 'restart', 'args': {}})
    assert host.restarts == [1] and result['status'] == 'incomplete'
    if reply == 'lost':
        assert gate._browser.generation == 2 and result['data']['recovery']['kind'] == 'restarted'
        assert chrome.effects() == [('Page.navigate', {'url': 'chrome://sandbox'}),
                                    ('Page.navigate', {'url': 'about:blank'})]
    else:
        assert chrome.effects() == [] and gate._browser.generation == 1
        assert result['data']['recovery']['kind'] == 'exhausted' and gate._selected == 'owned-page'


@pytest.mark.parametrize('lost_during', ['observation', 'navigation', 'ownership_change'])
def test_BR_003_AG_010_SR_005_verify_exact_owner_loss_after_failed_reconnect(
    owned: OwnedRenderer, monkeypatch: pytest.MonkeyPatch, lost_during: str
) -> None:
    gate, chrome, host = owned
    reply = chrome.reply
    connect = chrome.connect
    url = 'https://public.test/third-source'

    def losing_control(tab: str, method: str, params: JsonObject) -> JsonObject:
        if tab == 'owned-page' and method == ('Page.navigate' if lost_during == 'navigation' else 'Page.getFrameTree'):
            if lost_during == 'ownership_change':
                host.endpoint = 'ws://wrong-owner'
            else:
                host.status = 'unavailable'
            raise OSError('Owned browser exited.')
        return reply(tab, method, params)

    def open_browser(*args: object, **kwargs: object) -> SimpleNamespace:
        if host.status == 'unavailable' or host.endpoint == 'ws://wrong-owner':
            raise OSError('Connection refused.')
        return connect(*args, **kwargs)

    monkeypatch.setattr(chrome, 'reply', losing_control)
    monkeypatch.setattr(cdp_module, 'connect', open_browser)
    result = gate.request({'action': 'navigate', 'args': {'url': url}})
    assert result['status'] == 'incomplete' and result['execution_started'] is True
    data = result['data']
    assert data['failure']['kind'] == 'control_lost'
    assert data['operation']['commands'][0]['method'] == 'Page.navigate'
    assert chrome.effects().count(('Page.navigate', {'url': url})) == 1
    if lost_during == 'observation':
        assert data['operation']['remote_effects'] == 'acknowledged' and host.restarts == [1]
        assert data['recovery']['kind'] == 'restarted' and data['triage']['browser_use'] == 'ready'
    elif lost_during == 'ownership_change':
        assert host.restarts == [] and data['triage']['browser_use'] == 'blocked'
    else:
        assert data['operation']['remote_effects'] == 'unknown' and host.restarts == []
        assert data['triage']['browser_use'] == 'unavailable'


def test_AG_004_AG_010_recovered_root_supersedes_queued_crash_before_child_timeout(
    owned: OwnedRenderer,
) -> None:
    gate, chrome, host = owned
    assert gate.request({'action': 'snapshot', 'args': {}})['status'] == 'success'
    chrome.connections[0].pending.append(CRASH)
    chrome.missing = [('owned-page', 'Page.createIsolatedWorld', 'child'), ROOT]
    result = gate.request({'action': 'snapshot', 'args': {}})
    assert result['data']['failure']['kind'] == 'command_timeout'
    assert host.restarts == chrome.effects() == [] and gate._selected == 'owned-page'


def test_BR_003_AG_010_refuse_probe_activation_and_cleanup_after_ownership_loss(
    owned: OwnedRenderer, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, chrome, host = owned
    chrome.missing = [ROOT, ROOT]

    def verify(self: _RequestBrowser) -> None:
        if 'fresh' in chrome.pages:
            raise lifetime.OwnershipFailure('Endpoint changed.')

    monkeypatch.setattr(lifetime._RequestBrowser, 'verify_control', verify)
    result = gate.request({'action': 'snapshot', 'args': {}})
    assert result['data']['triage']['browser_use'] == 'blocked'
    assert chrome.effects() == [CREATE] and host.restarts == []
    assert gate._selected == 'owned-page'


def test_BR_003_AG_010_abandoned_probe_cannot_select_or_close_late_target(
    owned: OwnedRenderer, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, chrome, host = owned
    chrome.missing = [ROOT, ROOT]
    creating, release = threading.Event(), threading.Event()
    reply = chrome.reply

    def park(tab: str, method: str, params: JsonObject) -> JsonObject:
        result = reply(tab, method, params)
        if method == 'Target.createTarget':
            creating.set()
            assert release.wait(10)
        return result

    monkeypatch.setattr(chrome, 'reply', park)
    results = []
    thread = threading.Thread(target=lambda: results.append(gate.request({'action': 'snapshot', 'args': {}})))
    thread.start()
    try:
        assert creating.wait(5)
        assert thread.ident is not None
        gate.abandon(thread.ident, 'cancelled')
        current = gate.request({'action': 'snapshot', 'args': {}})
        assert current['status'] == 'success' and current['data']['target_id'] == 'owned-page'
    finally:
        release.set()
        thread.join(5)
    assert results[0]['data']['worker']['access_revoked'] is True
    assert host.restarts == [] and chrome.effects() == [CREATE]
    assert gate._selected == 'owned-page' and gate._browser.generation == 1


@pytest.mark.parametrize('eligible', [True, False])
def test_BR_003_AG_010_passive_observation_never_restarts_or_charges_twice(
    owned: OwnedRenderer, eligible: bool
) -> None:
    gate, chrome, host = owned
    if not eligible:
        gate._permissions['restart'] = 'blocked'
    gate._permissions['screenshot'] = 'blocked'
    host.status = 'unavailable'
    control = mission.MissionControl(gate._browser.settings['scout_mission'])
    page = gate.take_page_observation()
    assert page is not None
    assert page.note and host.restarts == chrome.effects() == []
    if eligible:
        assert page.failure is None
        rejected = gate.request({'action': 'screenshot', 'args': {}})
        assert rejected['status'] == 'rejected' and host.restarts == []
        result = control.accept(gate.request({'action': 'snapshot', 'args': {}}))
        assert result['data']['recovery']['kind'] == 'restarted' and host.restarts == [1]
        assert control.mode == 'research'
    else:
        control.accept(page.failure)
        assert control.mode == 'report_only' and host.restarts == []
    assert control.failures == 1


@pytest.mark.parametrize('event', [
    {'method': 'Inspector.targetCrashed', 'sessionId': 'session-fresh'},
    {'method': 'Target.detachedFromTarget', 'params': {'sessionId': 'session-fresh'}}])
def test_AG_004_AG_010_renderer_lost_during_activation_is_not_published(
    owned: OwnedRenderer, event: JsonObject
) -> None:
    gate, chrome, host = owned
    chrome.missing = [ROOT, ROOT]
    chrome.activation_events = [event]
    result = gate.request({'action': 'snapshot', 'args': {}})
    assert result['data']['recovery']['kind'] == 'page_unavailable'
    assert gate._selected == 'owned-page' and host.restarts == []
    assert chrome.effects() == [CREATE, ACTIVATE]


@pytest.mark.parametrize('method', ['Runtime.evaluate', 'DOM.describeNode'])
def test_AG_010_second_root_document_reply_missing_opens_one_tab(owned: OwnedRenderer, method: str) -> None:
    gate, chrome, host = owned
    chrome.missing = [ROOT, ('owned-page', method, None)]
    result = gate.request({'action': 'snapshot', 'args': {}})
    assert result['data']['recovery']['kind'] == 'fresh_tab'
    assert gate._selected == 'fresh' and chrome.effects() == [CREATE, ACTIVATE]
    assert host.restarts == []


@pytest.mark.parametrize('fault', [TimeoutError, lifetime.OwnershipFailure])
def test_AG_010_SR_005_transient_failure_allows_explicit_verified_adoption(
    owned: OwnedRenderer, monkeypatch: pytest.MonkeyPatch, fault: type[Exception]
) -> None:
    gate, _, host = owned
    host.status = 'unavailable'

    def fail(*args: object, **kwargs: object) -> None:
        raise fault('Replacement connection failed.')

    with monkeypatch.context() as block:
        block.setattr(cdp_module, 'connect', fail)
        result = gate.request({'action': 'snapshot', 'args': {}})
    assert gate._browser.generation == 1 and host.restarts == [1]
    triage = result['data']['triage']
    if fault is lifetime.OwnershipFailure:
        assert triage['browser_use'] == 'blocked' and triage['mission'] == 'report_only'
    else:
        assert triage['browser_use'] == 'unavailable' and 'restart' in triage['allowed_operations']
        adopted = gate.request({'action': 'restart', 'args': {}})
        assert adopted['data']['recovery']['kind'] == 'restarted'
        assert gate._browser.generation == 2 and host.restarts == [1]


@pytest.mark.parametrize('transient', [True, False])
def test_AG_010_SR_005_last_admission_allows_one_verification_retry(
    owned: OwnedRenderer, monkeypatch: pytest.MonkeyPatch, transient: bool
) -> None:
    gate, chrome, host = owned
    host.status, host.limit = 'unavailable', 1
    connections = []

    def connect(endpoint: str, **kwargs: object) -> SimpleNamespace:
        connections.append(endpoint)
        if len(connections) == 1 or not transient:
            raise TimeoutError('Replacement handshake timed out.')
        return chrome.connect(endpoint, **kwargs)

    monkeypatch.setattr(cdp_module, 'connect', connect)
    result = gate.request({'action': 'snapshot', 'args': {}})
    assert host.restarts == [1] and connections == ['ws://replacement', 'ws://replacement']
    data = result['data']
    if transient:
        assert data['recovery']['kind'] == 'restarted' and data['recovery']['restart_attempts'] == 1
        assert data['triage']['browser_use'] == 'ready' and gate._browser.generation == 2
    else:
        assert data['triage']['mission'] == 'report_only' and gate._browser.generation == 1
