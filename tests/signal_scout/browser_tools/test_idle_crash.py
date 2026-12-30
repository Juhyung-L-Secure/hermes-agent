from __future__ import annotations

import importlib
import json
import threading
from collections.abc import Generator
from contextlib import contextmanager
from queue import Empty, Queue
from typing import TYPE_CHECKING, cast

import pytest

from tests.signal_scout.browser_tools.test_fresh_tab import (
    ACTIVATE,
    CREATE,
    FRESH_ROOT,
    ROOT,
    mission,
    owned,
    renderer,
)

if TYPE_CHECKING:
    from scout_runtime.browser._cdp import _Page
    from scout_runtime.browser.session import BrowserSession
    from scout_runtime.mission import MissionControl
    from scout_runtime.review_evidence import Evidence

    from tests.signal_scout.browser_tools.test_fresh_tab import OwnedRenderer
    from tests.signal_scout.support.model import JsonObject

__all__ = ['owned', 'renderer']

adapter = importlib.import_module('plugins.signal-scout.browser_tools')
crashes = importlib.import_module('plugins.signal-scout.scout_runtime.browser.crashes')


class Subscription:
    def __init__(self, endpoint: str, opened: Queue[Subscription], acknowledge: bool) -> None:
        self.endpoint = endpoint
        self.opened = opened
        self.acknowledge = acknowledge
        self.closed = threading.Event()
        self.packets = Queue()

    def send(self, raw: str) -> None:
        command = json.loads(raw)
        if command['method'] == 'Target.setDiscoverTargets' and command['params']['discover']:
            if self.acknowledge:
                self.packets.put({'id': command['id'], 'result': {}})
            self.opened.put(self)

    def recv(self, timeout: float) -> str:
        try:
            packet = self.packets.get(timeout=timeout)
        except Empty:
            raise TimeoutError from None
        if isinstance(packet, threading.Event):
            packet.set()
            raise TimeoutError
        if packet is None:
            raise OSError('Lost event connection')
        return json.dumps(packet)

    def crash(self, target: str = 'owned-page') -> None:
        self.packets.put({'method': 'Target.targetCrashed', 'params': {'targetId': target}})

    def drain(self) -> None:
        consumed = threading.Event()
        self.packets.put(consumed)
        assert consumed.wait(5)


@contextmanager
def monitoring(
    gate: BrowserSession, monkeypatch: pytest.MonkeyPatch, *, drop_first_ack: bool = False, evidence: Evidence | None = None
) -> Generator[tuple[MissionControl, Subscription, Queue[Subscription]], None, None]:
    opened = Queue()

    @contextmanager
    def connect(endpoint: str, **kwargs: object) -> Generator[Subscription, None, None]:
        nonlocal drop_first_ack
        stream = Subscription(endpoint, opened, acknowledge=not drop_first_ack)
        drop_first_ack = False
        try:
            yield stream
        finally:
            stream.closed.set()

    monkeypatch.setattr(crashes, 'connect', connect)
    state = mission.MissionControl(gate._browser.settings['scout_mission'])
    with adapter.bind_browser(gate, action_reference='test', on_fatal=gate.close, control=state, evidence=evidence):
        first = opened.get(timeout=5)
        yield state, first, opened
    assert first.closed.wait(5)


def test_BR_003_AG_010_idle_alerts_only_recover_the_current_failed_page(
    owned: OwnedRenderer, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, chrome, host = owned
    chrome.pages['sibling'] = 'https://public.test/kept'
    with monitoring(gate, monkeypatch) as (state, stream, _):
        recoveries: list[str] = []
        state.on_idle_crash = recoveries.append
        stream.crash()
        stream.drain()
        assert gate._selected == 'owned-page' and chrome.effects() == [] and state.failures == 0
        chrome.missing = [ROOT]
        stream.crash('sibling')
        stream.drain()
        assert chrome.effects() == [] and state.failures == 0
        stream.crash()
        stream.crash()
        stream.drain()
        assert gate._selected == 'fresh' and chrome.effects() == [CREATE, ACTIVATE]
        assert recoveries == ['fresh_tab']
        for action in ('reload', 'back'):
            blocked = gate.request({'action': action, 'args': {}})
            assert blocked['status'] == 'rejected' and blocked['execution_started'] is False
        page = gate.take_page_observation()
        assert page is not None
        assert page.note is not None
        assert 'crash' in page.note.lower() and page.failure is None
        assert gate.take_page_observation() is None and state.failures == 1
        assert recoveries == ['fresh_tab']
        assert gate.request({'action': 'snapshot', 'args': {}})['data']['target_id'] == 'fresh'
        assert chrome.effects() == [CREATE, ACTIVATE] and host.restarts == []


def test_BR_003_AG_010_switch_destination_crashes_before_publication(
    owned: OwnedRenderer, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, chrome, host = owned
    chrome.pages['destination'] = 'https://public.test/next'
    with monitoring(gate, monkeypatch) as (state, stream, _):
        queued = threading.Event()
        read_page = type(gate)._page
        assert gate._requests is not None
        wait = gate._requests.settled.wait

        def waiting_for_action(timeout: float | None = None) -> bool:
            queued.set()
            return wait(timeout)

        def crash_after_snapshot(session: BrowserSession, target: str, *, selected: bool) -> _Page:
            page = read_page(session, target, selected=selected)
            chrome.missing = [(target, 'Page.getFrameTree', None)]
            stream.crash(target)
            assert queued.wait(5)
            return page

        monkeypatch.setattr(gate._requests.settled, 'wait', waiting_for_action)
        monkeypatch.setattr(type(gate), '_page', crash_after_snapshot)
        switch = gate.request({'action': 'switch_tab', 'args': {'target_id': 'destination'}})
        assert switch['status'] == 'success' and switch['data']['target_id'] == 'destination'
        stream.drain()
        assert gate._selected == 'fresh' and state.failures == 1 and host.restarts == []
        assert chrome.effects() == [('Target.activateTarget', {'targetId': 'destination'}), CREATE, ACTIVATE]


@pytest.mark.parametrize('fault', ['replacement', 'disconnect', 'missing_ack'])
def test_BR_007_AG_010_SR_005_rearm_after_replacement_or_disconnect(
    owned: OwnedRenderer, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    gate, chrome, host = owned
    replace = fault == 'replacement'
    if fault == 'missing_ack':
        monkeypatch.setitem(cast('dict[str, float]', gate._browser.settings['scout_lifecycle']), 'control_connect_timeout', .1)
    with monitoring(gate, monkeypatch, drop_first_ack=fault == 'missing_ack') as (state, stream, opened):
        if replace:
            chrome.missing = [ROOT, FRESH_ROOT]
            stream.crash()
        elif fault == 'disconnect':
            stream.packets.put(None)
        current = opened.get(timeout=5)
        assert stream.closed.wait(5)
        assert current.endpoint == host.endpoint
        if replace:
            assert host.restarts == [1] and gate._selected == 'new'
        target = 'new' if replace else 'owned-page'
        chrome.missing = [(target, 'Page.getFrameTree', None)]
        if replace:
            effects = chrome.effects()
            assert gate._requests is not None
            gate._requests.dispatch(crashes.Crash(1, target))
            assert gate._selected == target and chrome.effects() == effects
        current.crash(target)
        current.drain()
        assert gate._selected == 'fresh' and chrome.effects()[-2:] == [CREATE, ACTIVATE]
        assert state.failures == (2 if replace else 1)
        assert host.restarts == ([1] if replace else [])
        page = gate.take_page_observation()
        assert page is not None and page.note is not None
        notice = page.note.lower()
        assert 'blank' in notice and ('lost' in notice) == replace
    assert current.closed.wait(5)


def test_BR_003_AG_010_idle_recovery_obeys_tab_permission(
    owned: OwnedRenderer, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, chrome, host = owned
    gate._permissions['switch_tab'] = 'blocked'
    chrome.missing = [ROOT]
    with monitoring(gate, monkeypatch) as (state, stream, _):
        stream.crash()
        stream.drain()
        assert state.failures == 1 and gate._selected == 'owned-page'
        assert host.restarts == chrome.effects() == []


def test_BR_003_BR_007_AG_010_exit_revokes_pending_idle_probe(
    owned: OwnedRenderer, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate, chrome, host = owned
    creating, revoked = threading.Event(), threading.Event()
    reply = chrome.reply

    def hold_until_disconnect(tab: str, method: str, params: JsonObject) -> JsonObject:
        result = reply(tab, method, params)
        if method == 'Target.createTarget':
            chrome.connections[-1].close_socket = revoked.set
            creating.set()
            assert revoked.wait(10)
        return result

    monkeypatch.setattr(chrome, 'reply', hold_until_disconnect)
    chrome.missing = [ROOT]
    with monitoring(gate, monkeypatch) as (_, stream, _):
        stream.crash()
        assert creating.wait(5)
        action = gate.request({'action': 'navigate', 'args': {'url': 'https://public.test/'}})
        assert action['status'] == 'rejected' and action['execution_started'] is False
    assert revoked.is_set() and gate._selected == 'owned-page'
    assert chrome.effects() == [CREATE] and host.restarts == []
