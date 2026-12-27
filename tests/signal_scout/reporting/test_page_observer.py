from __future__ import annotations

import importlib
import json
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Protocol

import pytest
from websockets.sync.server import serve

if TYPE_CHECKING:
    from websockets.sync.server import ServerConnection


class ObservedBrowser(Protocol):
    generation: int
    _session: SimpleNamespace

    def observe_selected_page(self, timeout: float) -> dict[str, object]: ...


def make_browser(endpoint: str) -> ObservedBrowser:
    module = importlib.import_module('plugins.signal-scout.scout_runtime.browser.owner')
    browser = module.Browser.__new__(module.Browser)
    browser.ready, browser.failed = True, False
    browser.endpoint, browser.generation = endpoint, 1
    owner = SimpleNamespace(lock=threading.RLock(), active=None, repair_pending={}, remote_pending=False)
    browser._session = SimpleNamespace(_selected='one', _requests=owner, _cdp=object())
    return browser


@pytest.mark.parametrize('change', ['generation', 'selection'])
def test_RP_033_observer_discards_browser_identity_change(change: str) -> None:
    observed = []
    browser = None
    def handler(connection: ServerConnection) -> None:
        assert browser is not None
        packet = json.loads(connection.recv())
        observed.append(packet)
        with browser._session._requests.lock:
            if change == 'generation':
                browser.generation += 1
            else:
                browser._session._selected = 'two'
        connection.send(json.dumps({'id': packet['id'], 'result': {'targetInfos': [
            {'targetId': 'one', 'url': 'https://old.test/'}, {'targetId': 'two', 'url': 'https://new.test/'}]}}))
    with serve(handler, '127.0.0.1', 0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        browser = make_browser('ws://127.0.0.1:' + str(server.socket.getsockname()[1]))
        action_socket = browser._session._cdp
        result = browser.observe_selected_page(1)
        assert result == {'url': None, 'observed_at': None, 'state': 'unavailable'}
        assert observed == [{'id': 1, 'method': 'Target.getTargets'}]
        assert browser._session._cdp is action_socket
        server.shutdown()
        thread.join(1)


def test_RP_033_observer_owner_lock_has_bounded_admission(caplog: pytest.LogCaptureFixture) -> None:
    browser = make_browser('ws://unused.test/')
    entered, release = threading.Event(), threading.Event()
    def hold() -> None:
        with browser._session._requests.lock:
            entered.set()
            release.wait(3)
    thread = threading.Thread(target=hold)
    thread.start()
    assert entered.wait(1)
    try:
        assert browser.observe_selected_page(0.01) == {'url': None, 'observed_at': None, 'state': 'unavailable'}
        assert 'Selected-page owner busy.' in caplog.text
    finally:
        release.set()
        thread.join(1)
    assert not thread.is_alive()
