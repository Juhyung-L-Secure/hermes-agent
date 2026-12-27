from __future__ import annotations

import importlib
import threading
from typing import TYPE_CHECKING

import pytest

from tests.signal_scout.support.unit_browser import is_action_failure, page_transport, transport

if TYPE_CHECKING:
    from tests.signal_scout.support.unit_browser import BrowserBoundary

lifetime = importlib.import_module('plugins.signal-scout.scout_runtime.browser.lifetime')
facts = importlib.import_module('plugins.signal-scout.scout_runtime.browser.facts')


def test_AG_005_AE_006_send_failure_and_wrong_session_never_acknowledge() -> None:
    for messages, send_error in [([], OSError('send interrupted')),
                                  ([{'id': 1, 'sessionId': 'foreign', 'result': {}}], None),
                                  ([{'id': 1, 'sessionId': 'owned', 'result': {}}], None)]:
        cdp, sent = transport(messages, send_error=send_error)
        authority = cdp.authority = lifetime.RequestAuthority('one')
        try:
            cdp.command('Input.insertText', {'text': 'x'}, 'owned')
        except (OSError, ValueError):
            pass
        ticket = authority.facts().commands[0]
        assert sent == [{'id': 1, 'method': 'Input.insertText', 'params': {'text': 'x'}, 'sessionId': 'owned'}]
        assert ticket.intent is facts.Intent.MUTATE
        assert ticket.sent is (send_error is None)
        assert ticket.response_received is bool(messages)
        assert ticket.acknowledged is (bool(messages) and messages[0]['sessionId'] == 'owned')
        assert ticket.response_valid is ticket.acknowledged


def test_AG_006_AE_006_revoke_freezes_admitted_send_without_waiting_for_io() -> None:
    cdp, sent = transport([{'id': 1, 'sessionId': 'owned', 'result': {}}])
    authority = cdp.authority = lifetime.RequestAuthority('one')
    parked, release = threading.Event(), threading.Event()
    original = cdp.connection.send
    def send(raw: str) -> None:
        original(raw)
        parked.set()
        assert release.wait(5)
    setattr(cdp.connection, 'send', send)
    cdp.abort = lambda: None
    errors = []
    def run() -> None:
        try:
            cdp.command('Input.dispatchKeyEvent', {'type': 'keyDown'}, 'owned')
        except lifetime.RequestRevoked:
            errors.append('revoked')
    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert parked.wait(5)
        authority.revoke()
        sealed = authority.facts()
        assert sealed.commands[0].sent is False
        assert sealed.unresolved_input is True
        with pytest.raises(lifetime.RequestRevoked):
            lifetime.RequestAuthority('late-child', parent=authority)
        release.set()
        thread.join(5)
        assert not thread.is_alive()
        assert authority.facts() == sealed
        assert errors == ['revoked']
        assert len(sent) == 1
    finally:
        release.set()
        thread.join(5)


def test_AG_006_root_revocation_excludes_existing_child_admission() -> None:
    parent = lifetime.RequestAuthority('parent')
    child = lifetime.RequestAuthority('child', parent=parent)
    first = child.admit(1, 'Input.insertText', facts.Intent.MUTATE)
    child.record(first, sent=True, response_valid=True, acknowledged=True)
    parent.revoke()
    with pytest.raises(lifetime.RequestRevoked):
        child.admit(2, 'Input.insertText', facts.Intent.MUTATE)
    assert child.facts().commands[0].acknowledged is True
    assert len(child.facts().commands) == 1


def test_AG_006_AE_006_secondary_ownership_freezes_with_primary_facts() -> None:
    authority = lifetime.RequestAuthority('one')
    ticket = authority.admit(1, 'Input.insertText', facts.Intent.MUTATE)
    authority.record(ticket, sent=True, response_valid=True, acknowledged=True)
    authority.action_acknowledged = True
    original = authority.failure('command_timeout')
    authority.note('ownership')
    capture = authority.admit(2, 'Runtime.evaluate', facts.Intent.READ)
    authority.revoke()
    sealed = authority.snapshot()
    authority.note('late_fault')
    authority.record(capture, sent=True)
    assert sealed.kind == 'command_timeout'
    assert sealed.secondary == ('ownership',)
    assert sealed.effects == original
    assert [command.method for command in sealed.effects.commands] == ['Input.insertText']
    assert authority.snapshot() == sealed


def test_AE_006_AG_005_navigation_retry_ack_is_scoped_to_current_effect_attempt(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = boundary.session
    session = importlib.import_module('plugins.signal-scout.scout_runtime.browser.session')
    gate._cdp, sent = page_transport([
        {'id': 3, 'sessionId': 'owned', 'result': {'frameId': 'root', 'errorText': 'net::ERR_NAME_NOT_RESOLVED'}},
        {'id': 4, 'result': {'targetInfos': [{'targetId': 'owned-page', 'type': 'page'}]}},
    ])
    monkeypatch.setattr(gate, '_execute', session.BrowserSession._execute.__get__(gate))
    monkeypatch.setattr(gate, '_inspect_snapshot', lambda *_: '- heading "Current"')
    monkeypatch.setattr(gate, '_navigation_page', lambda _: session._Page(
        session._DocumentKey('owned', 'root', 'old', 1), '- heading "Current"', 'http://public.test/', 'complete'))
    result = gate.dispatch({'action': 'navigate', 'args': {'url': 'http://public.test/'}})
    failure = result['data']['failure']
    assert failure['kind'] == 'command_timeout'
    assert [row['method'] for row in sent].count('Target.getTargets') == 2
    assert [row['params'] for row in sent if row['method'] == 'Page.navigate'] == [
        {'url': 'http://public.test/'}, {'url': 'http://public.test/'}]
    assert is_action_failure(failure)
    assert failure['action_acknowledged'] is False
    assert failure['remote_effects'] == 'unknown'
    assert [command['acknowledged'] for command in failure['commands']] == [True, False]
