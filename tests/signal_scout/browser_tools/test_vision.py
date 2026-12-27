from __future__ import annotations

import importlib
import json
from base64 import b64decode
from typing import TYPE_CHECKING, TypeAlias

import pytest

from agent.vision_message_prep import VisionMessagePrepMixin
from tests.signal_scout.browser_tools.test_fresh_tab import owned as owned, renderer as renderer
from tests.signal_scout.browser_tools.test_idle_crash import monitoring

if TYPE_CHECKING:
    from scout_runtime.browser.session import BrowserSession

    from tests.signal_scout.browser_tools.test_fresh_tab import Chromium, OwnedRenderer, Renderer
    from tests.signal_scout.support.model import JsonObject

    Viewport: TypeAlias = tuple[BrowserSession, Chromium, dict[str, str]]


lifetime = importlib.import_module('plugins.signal-scout.scout_runtime.browser.lifetime')
research = importlib.import_module('plugins.signal-scout.scout_runtime.research_context')
IMAGE = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jKkkAAAAASUVORK5CYII='


def test_AG_011_BR_008_automatic_view_id_travels_only_with_image() -> None:
    page = lifetime.PageObservation(snapshot='Drawing surface', png=b64decode(IMAGE),
                                    viewport={'view': '@v53', 'width': 1, 'height': 1})
    agent = VisionMessagePrepMixin()
    agent._model_supports_vision = lambda: True
    agent._provider_supports_vision_tool_messages = lambda: True
    text, png = research._observation_parts(page, agent)
    payload = text['text'].split('Selected page observation. ', 1)[1]
    assert json.JSONDecoder().raw_decode(payload)[0] == {
        'snapshot': 'Drawing surface', 'viewport': {'view': '@v53', 'width': 1, 'height': 1}}
    assert png['image_url']['url'] == 'data:image/png;base64,' + IMAGE

    agent._provider_supports_vision_tool_messages = lambda: False
    for supported in (True, False):
        setattr(agent, '_vision_supported', supported)
        summary, = research._observation_parts(page, agent)
        assert summary['type'] == 'text' and 'Drawing surface' in summary['text']
        assert 'viewport' not in summary['text'] and '@v53' not in summary['text']


@pytest.mark.parametrize('late', [False, True])
def test_AG_012_BR_003_only_release_acknowledged_before_revocation_resolves_hold(late: bool) -> None:
    owner = lifetime.RequestAuthority('held-release', inherited_press=True)
    release = owner.admit(1, 'Input.dispatchMouseEvent', lifetime.Intent.RELEASE)
    owner.record(release, sent=True)
    if late:
        owner.revoke()
    owner.record(release, response_received=True, response_valid=True, acknowledged=True)
    owner.revoke()
    failure = owner.feedback()['data']['failure']
    assert failure['effect_commands_sent'] == 1
    assert failure['effect_commands_acknowledged'] == (0 if late else 1)
    assert failure['unresolved_input'] is late
    decision = lifetime.decide(owner.snapshot('worker_timeout'), lifetime.BrowserUse.READY)
    assert decision.browser_use == ('unavailable' if late else 'ready')


@pytest.fixture
def viewport(renderer: Renderer, monkeypatch: pytest.MonkeyPatch) -> Viewport:
    gate, chrome = renderer
    reply = chrome.reply

    def page(tab: str, method: str, params: JsonObject) -> JsonObject:
        if method == 'Page.captureScreenshot':
            return {'data': IMAGE}
        if method == 'Runtime.evaluate':
            if 'innerWidth' in params['expression']:
                return {'result': {'value': [1, 1, 1, 0, 0, 'current', 0, 0]}}
            if 'location.href' in params['expression']:
                return {'result': {'value': {'url': chrome.pages[tab], 'readyState': 'complete'}}}
        return reply(tab, method, params)

    monkeypatch.setattr(chrome, 'reply', page)
    screenshot = gate.request({'action': 'screenshot', 'args': {}})
    view = screenshot['data']['viewport']['view']
    return gate, chrome, {'view': view, 'x': '0', 'y': '0'}


def test_AG_012_hidden_point_rejection_keeps_the_confirmed_hold(viewport: Viewport) -> None:
    gate, chrome, point = viewport
    assert gate.request({'action': 'mouse_down', 'args': point})['status'] == 'success'
    chrome.marker = False
    hidden = gate.request({'action': 'mouse_move_xy', 'args': point})
    assert hidden['status'] == 'rejected' and not hidden['execution_started']
    assert hidden['data']['triage']['browser_use'] == 'ready'
    chrome.marker = True
    assert gate.request({'action': 'mouse_move_xy', 'args': point})['status'] == 'success'
    released = gate.request({'action': 'mouse_up', 'args': {'view': point['view']}})
    assert released['status'] == 'success' and not released['data']['operation']['unresolved_input']
    assert [params['type'] for _, params in chrome.effects()] == ['mousePressed', 'mouseMoved', 'mouseReleased']


def assert_input_blocked(owned: OwnedRenderer, view: str, events: list[str]) -> None:
    gate, chrome, host = owned
    for proposal in ({'action': 'mouse_up', 'args': {'view': view}},
                     {'action': 'keypress', 'args': {'key': 'Tab'}}):
        denied = gate.request(proposal)
        assert denied['status'] == 'rejected' and denied['execution_started'] is False
        assert denied['data']['triage']['browser_use'] == 'unavailable'
        assert 'restart' in denied['data']['triage']['allowed_operations']
    assert [params['type'] for _, params in chrome.effects()] == events
    assert host.restarts == []


@pytest.mark.parametrize('action,events', [
    ('mouse_down', ['mousePressed']),
    ('mouse_move_xy', ['mousePressed', 'mouseMoved']),
])
def test_AG_012_BR_003_missing_mouse_reply_blocks_further_input(
    owned: OwnedRenderer, viewport: Viewport, action: str, events: list[str]
) -> None:
    gate, chrome, point = viewport
    if action == 'mouse_move_xy':
        assert gate.request({'action': 'mouse_down', 'args': point})['status'] == 'success'
    chrome.missing = [('owned-page', 'Input.dispatchMouseEvent', None)]
    lost = gate.request({'action': action, 'args': point})
    assert lost['status'] == 'incomplete' and lost['execution_started'] is True
    data = lost['data']
    assert data['failure']['kind'] == 'command_timeout'
    assert data['operation']['effect_commands_sent'] == 1
    assert data['operation']['effect_commands_acknowledged'] == 0
    assert data['operation']['remote_effects'] == 'unknown'
    assert data['operation']['unresolved_input'] is True
    assert data['triage']['browser_use'] == 'unavailable'
    assert 'restart' in data['triage']['allowed_operations']
    assert 'recovery' not in data
    assert_input_blocked(owned, point['view'], events)


def test_AG_012_BR_003_idle_crash_during_hold_requires_restart(
    owned: OwnedRenderer, viewport: Viewport, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, _, point = viewport
    with monitoring(gate, monkeypatch) as (state, stream, _):
        assert gate.request({'action': 'mouse_down', 'args': point})['status'] == 'success'
        stream.crash()
        stream.drain()
        page = gate.take_page_observation()
        assert page is not None
        assert page.note is not None
        assert 'crash' in page.note.lower() and 'restart' in page.note.lower()
        assert page.failure is not None
        assert page.failure['data']['triage']['browser_use'] == 'unavailable'
        assert state.failures == 1
        assert_input_blocked(owned, point['view'], ['mousePressed'])
