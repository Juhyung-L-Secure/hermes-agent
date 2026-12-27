from __future__ import annotations

import importlib
import json
from collections.abc import Callable, Iterable, Iterator
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Protocol, TypeGuard, TypeVar

import pytest

if TYPE_CHECKING:
    from scout_runtime.browser._cdp import _CDP, _NavigationOutcome
    from scout_runtime.browser.owner import Browser
    from scout_runtime.browser.results import _ActionFailure, _Failure
    from scout_runtime.browser.session import BrowserSession

    from tests.signal_scout.support.model import JsonObject


_T = TypeVar("_T")


class AbortableTransport(SimpleNamespace):
    abort: Callable[[], None]


def is_action_failure(failure: _ActionFailure | _Failure) -> TypeGuard[_ActionFailure]:
    return "phase" in failure


class InvokeEffect(Protocol):
    def __call__(self, operation: Callable[[], _T], *, phase_name: str = "execution") -> _T: ...


class BrowserBoundary(SimpleNamespace):
    session: BrowserSession
    browser: Browser
    calls: list[tuple[str, dict[str, str]]]
    effects: list[tuple[str, dict[str, str]] | str]
    closed: list[bool]

owner_module = importlib.import_module('plugins.signal-scout.scout_runtime.browser.owner')
from tools.context import set_interrupt

cdp_module = importlib.import_module('plugins.signal-scout.scout_runtime.browser._cdp')
session_module = importlib.import_module('plugins.signal-scout.scout_runtime.browser.session')
settings = importlib.import_module('plugins.signal-scout.scout_runtime.settings')
CONFIG = Path(__file__).resolve().parents[3] / 'docker/signal-scout/config.yaml'


@pytest.fixture
def boundary(monkeypatch: pytest.MonkeyPatch) -> Iterator[BrowserBoundary]:
    browser = owner_module.Browser.__new__(owner_module.Browser)
    browser.settings = settings.load_settings(CONFIG)
    browser.ready, browser.failed, browser.endpoint = True, False, 'ws://trusted-owned-browser'
    browser.generation, browser.recovery, browser.sandbox_status = 1, None, 'fixture-sandbox'
    monkeypatch.setenv('BROWSER_CDP_URL', browser.endpoint)
    calls, effects, closed = [], [], []
    session = session_module.BrowserSession(browser)
    session._cdp = SimpleNamespace(capture_deadline=None)
    session._tabs = lambda: [{'target_id': 'owned-page'}]
    session._run = lambda operation: operation()
    session._snapshot = lambda tab, scan: session._inspect_snapshot(tab)
    browser._session = session
    browser.verify_control = lambda: None
    def close() -> None:
        browser.ready, browser.failed = False, True
        closed.append(True)
    browser.close = close
    session._bind('owned-page')
    def execute(action: str, args: dict[str, str], invoke: InvokeEffect) -> dict[str, str]:
        calls.append(('execute', deepcopy(args)))
        invoke(lambda: effects.append((action, deepcopy(args))))
        return {'snapshot': '- heading "Current observation"', 'target_id': 'owned-page'}
    monkeypatch.setattr(session, '_execute', execute)
    yield BrowserBoundary(session=session, browser=browser,
                          calls=calls, effects=effects, closed=closed)
    set_interrupt(False)

def transport(
    messages: Iterable[JsonObject] = (), *, send_error: Exception | None = None,
    receive_error: Exception | None = None,
) -> tuple[_CDP, list[JsonObject]]:
    pending, sent = iter(messages), []
    def send(message: str) -> None:
        sent.append(json.loads(message))
        if send_error:
            raise send_error
    def receive(**_: object) -> str:
        try:
            return json.dumps(next(pending))
        except StopIteration:
            raise receive_error or TimeoutError('fixture response deadline')
    cdp = cdp_module._CDP.__new__(cdp_module._CDP)
    cdp.timeout = 30
    cdp.observation_timeout, cdp.interaction_observation_timeout = 5, 0.25
    cdp._observation = None
    cdp.authority, cdp.capture_deadline = None, None
    cdp._connection = cdp_module._Connection(SimpleNamespace(send=send, recv=receive))
    return cdp, sent


def page_transport(
    messages: Iterable[JsonObject] = (), *, receive_error: Exception | None = None
) -> tuple[_CDP, list[JsonObject]]:
    return transport([
        {'id': 1, 'result': {'targetInfos': [{'targetId': 'owned-page', 'type': 'page'}]}},
        {'id': 2, 'result': {'sessionId': 'owned'}},
        *messages,
    ], receive_error=receive_error)


def navigation(
    cdp: _CDP, url: str = 'http://public.test/', session: str = 'owned', frame: str = 'root', *,
    loader: str = 'current',
) -> _NavigationOutcome:
    current = cdp_module._DocumentKey(session, frame, loader, 2)
    return cdp.observe(lambda: cdp.command('Page.navigate', {'url':url}, session), session,
        lambda: current, lambda: cdp_module._Page(current, '- heading "Current"', url, 'interactive'),
        explicit=True).outcome
