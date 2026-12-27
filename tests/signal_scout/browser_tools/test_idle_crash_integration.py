from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from repair_server import RecoveryServer

from tests.signal_scout.browser_tools.test_native_integration import LIVE_RESEARCH
from tests.signal_scout.security.test_browser_modes import configured_mode
from tests.signal_scout.support.browser_policy import OBSERVE

if TYPE_CHECKING:
    from tests.signal_scout.support.browser import WebFixture


@pytest.mark.parametrize('mode', ['headless', 'headed'])
def test_BR_003_AG_004_AG_010_SR_005_recover_during_model_wait(
    fixture_web: WebFixture, tmp_path: Path, request: pytest.FixtureRequest, mode: str
) -> None:
    stack, _, counts, _ = fixture_web
    if mode == 'headed':
        request.getfixturevalue('native_display')
    with configured_mode(stack, tmp_path / 'browser', mode) as run, run, RecoveryServer(run) as server:
        initial = run.container
        effects = counts().get('cli-effects', 0)
        stack.browser_probe(LIVE_RESEARCH + OBSERVE + r'''
plugin = get_plugin_manager()._plugins['signal-scout'].module
research = plugin.research_context.ResearchContext()
state = mission.MissionControl(config['scout_mission'])

def evaluate(session, expression):
    return cdp('Runtime.evaluate', {'expression': expression, 'returnByValue': True}, session)['result']['value']

def plan(index, request):
    if index == 1:
        return response([tool({'action': 'click', 'args': {'ref': ref}}, call_id='original')], content='')
    assert request['messages'][-1]['role'] == 'tool'
    replies = wire_tool_replies(request)
    reply = replies[-1]
    if index == 2:
        result = model_result(reply)
        assert result['status'] == 'success', result
        selected = attach({'targetId': tab})
        cdp('Target.setDiscoverTargets', {'discover': True})
        cdp('Inspector.enable', session=selected)
        observer.send(json.dumps({'id': 0, 'method': 'Page.crash', 'sessionId': selected}))
        deadline = time.monotonic() + 15
        while True:
            tabs = {page['targetId']: page for page in pages()}
            crashed = any(
                event.get('method') == 'Target.targetCrashed' and event['params']['targetId'] == tab
                or event.get('method') == 'Inspector.targetCrashed' and event.get('sessionId') == selected
                for event in events)
            if crashed and gate._selected in tabs.keys() - {tab, sibling}:
                break
            assert time.monotonic() < deadline, ('Waiting for idle recovery', crashed, gate._selected, list(tabs))
            time.sleep(.02)
        fresh = tabs[gate._selected]
        assert set(tabs) == {tab, sibling, fresh['targetId']}
        assert evaluate(attach(fresh), 'location.href') == 'about:blank'
        assert evaluate(notes, 'document.body.innerText') == 'Unsaved notes'
        return response([
            tool({'action': 'click', 'args': {'ref': ref}}, call_id='stale-click'),
            tool({'action': 'navigate', 'args': {'url': 'http://public.test/evidence'}}, call_id='stale-nav'),
        ], content='')
    if index == 3:
        click, navigation = replies[-2:]
        assert [click['tool_call_id'], navigation['tool_call_id']] == ['stale-click', 'stale-nav']
        original, separator, page = navigation['content'].partition('\n\n' + frame)
        assert separator, navigation
        for result in [model_result(click), model_result({**navigation, 'content': original})]:
            assert result['status'] == 'rejected' and result['execution_started'] is False, result
        note = observation(frame + page)['note'].lower()
        assert 'crash' in note and 'blank' in note, note
        tabs = {page['targetId']: page for page in pages()}
        assert set(tabs) == {tab, sibling, gate._selected} and tabs[gate._selected]['url'] == 'about:blank', tabs
        return response([tool({'action': 'navigate', 'args': {'url': url}}, call_id='resume')], content='')
    assert index == 4 and reply['tool_call_id'] == 'resume'
    resumed = model_result(reply)
    assert resumed['status'] == 'success' and resumed['data']['target_id'] == gate._selected, resumed
    assert 'Observation controls' in resumed['data']['snapshot']
    return response()

with Browser(config) as browser, connect(browser.endpoint, proxy=None, open_timeout=5, close_timeout=1) as observer:
    gate = browser.session()
    sibling = cdp('Target.createTarget', {'url': 'about:blank', 'background': True})['targetId']
    notes = attach({'targetId': sibling})
    evaluate(notes, 'document.body.innerText = "Unsaved notes"')
    with fake_main(plan) as (agent, requests), \
         research.bind(agent, max_attempts=1, control=state, observe_page=gate.take_page_observation), \
         adapter.bind_browser(gate, action_reference=lambda: research.action_reference, control=state,
                              on_fatal=partial(agent.interrupt, hard_cancel=True)):
        first = unpack(dispatch({'action': 'navigate', 'args': {'url': 'http://public.test/cli-mission'}}))
        assert first['status'] == 'success', first
        tab = first['data']['target_id']
        ref = reference(first['data']['snapshot'], 'Inspect source')
        outcome = research.turn('Inspect the controlled source.')
        assert outcome.get('completed') and len(requests) == 4, outcome
''', *server.scout_options(), run=run, timeout=150)
        assert counts().get('cli-effects', 0) == effects + 1
        assert run.container == initial and not server._receipts
    assert run.container is None
