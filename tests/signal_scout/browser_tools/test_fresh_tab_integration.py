from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from repair_server import RecoveryServer

from tests.signal_scout.browser_tools.test_native_integration import SETUP
from tests.signal_scout.security.test_browser_modes import configured_mode

if TYPE_CHECKING:
    from tests.signal_scout.support.browser import WebFixture


@pytest.mark.parametrize('mode, outcome', [
    ('headless', 'fresh-tab'),
    ('headed', 'fresh-tab'),
    ('headless', 'owned-replacement'),
    ('headed', 'owned-replacement'),
    ('headless', 'healthy-sibling'),
])
def test_BR_003_AG_004_AG_010_SR_005_crashed_renderer_recovery(
    fixture_web: WebFixture, tmp_path: Path, request: pytest.FixtureRequest, mode: str, outcome: str
) -> None:
    stack, _, _, _ = fixture_web
    if mode == 'headed':
        request.getfixturevalue('native_display')
    with configured_mode(stack, tmp_path / 'browser', mode) as run, run, RecoveryServer(run) as server:
        initial = run.container
        stack.browser_probe(SETUP + f'\noutcome = {outcome!r}\n' + r'''
from unittest.mock import patch
from websockets.sync.client import connect

mission = importlib.import_module('plugins.signal-scout.scout_runtime.mission')
attempted = set()
crashes = []

def crash(target, *, blank=False):
    # A recovery snapshot can request the same frame tree before Chrome reports the crash.
    attempted.add(target)
    with connect(browser.endpoint, proxy=None, open_timeout=5, close_timeout=1) as observer:
        deadline = time.monotonic() + 10
        events = []
        sequence = 0

        def command(method, params=None, session=None):
            nonlocal sequence
            sequence += 1
            packet = {'id': sequence, 'method': method, 'params': params or {}}
            if session:
                packet['sessionId'] = session
            observer.send(json.dumps(packet))
            while True:
                try:
                    reply = json.loads(observer.recv(timeout=max(0, deadline - time.monotonic())))
                except TimeoutError:
                    raise AssertionError(('No Chrome response', target, method, events[-8:])) from None
                if reply.get('id') == sequence:
                    assert 'error' not in reply, (target, method, reply['error'])
                    if method != 'Page.crash':
                        return reply['result']
                name = reply.get('method')
                page = reply.get('params', {}).get('targetId')
                events.append((name, page, reply.get('sessionId')))
                if method == 'Page.crash' and (
                        name == 'Target.targetCrashed' and page == target
                        or name == 'Inspector.targetCrashed' and reply.get('sessionId') == session):
                    crashes.append(target)
                    return

        command('Target.setDiscoverTargets', {'discover': True})
        sid = command('Target.attachToTarget', {'targetId': target, 'flatten': True})['sessionId']
        command('Inspector.enable', session=sid)
        ready = 'location.href === "about:blank"' if blank else 'window.fixtureReady === true'
        while True:
            state = command('Runtime.evaluate', {
                'expression': 'document.readyState === "complete" && ' + ready, 'returnByValue': True}, sid)
            if state['result'].get('value') is True:
                break
            assert time.monotonic() < deadline, ('Page never became ready', target, state)
            time.sleep(.02)
        deadline = time.monotonic() + config['scout_recovery']['attempt_timeout']
        command('Page.crash', session=sid)

def action(name, **args):
    return unpack(dispatch({'action': name, 'args': args}))

with Browser(config) as browser:
    gate = browser.session()
    tab = gate._selected
    replace = outcome == 'owned-replacement'
    if replace:
        assert [page['target_id'] for page in gate._tabs()] == [tab]
    else:
        sibling = gate._command('Target.createTarget', {'url': 'about:blank', 'background': True})['targetId']
        gate._command('Runtime.evaluate', {'expression': 'document.body.innerText="Unsaved notes"'}, gate._session(sibling))
    config['browser']['command_timeout'] = 3
    state = mission.MissionControl(config['scout_mission'])
    created, effects = [], []
    original = g._CDP.command
    def command(self, method, params=None, session=None, **kwargs):
        if outcome != 'healthy-sibling' and tab not in attempted and method == 'Page.getFrameTree' and kwargs.get('root_target') == tab:
            crash(tab)
        if method.startswith('Input.'):
            effects.append(params.get('type', method))
        if method in {'Page.reload', 'Page.navigateToHistoryEntry'}:
            effects.append(method)
        if method == 'Page.navigate' and params['url'] not in {'about:blank', 'chrome://sandbox', 'chrome://sandbox/'}:
            effects.append(params['url'])
        result = original(self, method, params, session, **kwargs)
        if method == 'Target.createTarget':
            created.append((result['targetId'], params['url']))
        if outcome != 'fresh-tab' and method == 'Target.attachToTarget' and (params['targetId'], 'about:blank') in created:
            crash(params['targetId'], blank=True)
        if method == 'Input.dispatchMouseEvent' and params['type'] == 'mouseReleased':
            crash(tab)
        return result

    with adapter.bind_browser(gate, action_reference=action_reference, on_fatal=browser.close, control=state):
        before = action('navigate', url='http://public.test/evidence')
        assert before['status'] == 'success' and before['data']['target_id'] == tab, before
        old_ref = reference(before['data']['snapshot'], 'Below fold')
        with patch.object(g._CDP, 'command', command):
            if outcome == 'healthy-sibling':
                failed = action('click', ref=old_ref)
                assert failed['execution_started'] is True and failed['data']['operation']['action_acknowledged'] is True, failed
                assert effects == ['mousePressed', 'mouseReleased'], effects
            else:
                failed = action('snapshot')
                assert failed['execution_started'] is False and effects == [], (failed, effects)
            assert failed['status'] == 'incomplete', failed
            assert len(created) == 1 and created[0][1] == 'about:blank', (failed, created)
            fresh = created[0][0]
            assert crashes == ([tab] if outcome == 'fresh-tab' else [tab, fresh]), crashes
            recovery = failed['data']['recovery']
            assert recovery['action_replayed'] is False, failed
            assert failed['data']['triage']['browser_use'] == 'ready' and state.failures == 1, failed
            assert browser.generation == (2 if replace else 1)
            tabs = {page['target_id']: page for page in action('list_tabs')['data']['tabs']}
            if outcome == 'healthy-sibling':
                assert gate._selected == tab and set(tabs) == {tab, sibling}, tabs
                switched = action('switch_tab', target_id=sibling)
                assert switched['status'] == 'success' and 'Unsaved notes' in switched['data']['snapshot'], switched
                assert gate._selected == sibling
                expected_effects = ['mousePressed', 'mouseReleased']
            else:
                assert old_ref not in gate._refs and gate._selected != tab
                assert recovery['session_state_lost'] is replace, recovery
                assert tabs[gate._selected]['url'] == 'about:blank', tabs
                if replace:
                    assert tab not in tabs and fresh not in tabs, tabs
                    assert 'You are adequately sandboxed.' in browser.sandbox_status
                else:
                    assert recovery['previous_target_id'] == tab and recovery['target_id'] == gate._selected == fresh, recovery
                    assert {tab, sibling, fresh} == set(tabs), tabs
                    saved = gate._command('Runtime.evaluate', {'expression': 'document.body.innerText'}, gate._session(sibling))
                    assert saved['result']['value'] == 'Unsaved notes', saved
                url = 'http://public.test/observation-controls'
                resumed = action('navigate', url=url)
                assert resumed['status'] == 'success' and resumed['data']['target_id'] == gate._selected, resumed
                assert 'Observation controls' in resumed['data']['snapshot'], resumed
                expected_effects = [url]
            assert state.failures == 0
            stale = action('click', ref=old_ref)
            assert stale['status'] == 'rejected' and stale['execution_started'] is False, stale
            assert effects == expected_effects, effects
        if replace:
            replacement_tab = gate._selected
            crash(replacement_tab)
            deadline = time.monotonic() + 15
            while gate._selected == replacement_tab:
                assert time.monotonic() < deadline, 'No idle recovery after browser replacement'
                time.sleep(.02)
            assert browser.generation == 2
            assert browser.observe_selected_page(3)['url'] == 'about:blank'
''', *server.scout_options(), run=run, timeout=180)
        replaced = outcome == 'owned-replacement'
        assert len(server._receipts) == int(replaced)
        assert run.generation == (2 if replaced else 1)
        assert (run.container != initial) is replaced
    assert run.container is None
