from copy import deepcopy
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

owner_module = importlib.import_module('plugins.signal-scout.scout_runtime.browser.owner')
from tools.interrupt import set_interrupt

cdp_module = importlib.import_module('plugins.signal-scout.scout_runtime.browser._cdp')
session_module = importlib.import_module('plugins.signal-scout.scout_runtime.browser.session')
settings = importlib.import_module('plugins.signal-scout.scout_runtime.settings')
CONFIG = Path(__file__).resolve().parents[3] / 'docker/signal-scout/config.yaml'


@pytest.fixture
def boundary(monkeypatch):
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
    def close():
        browser.ready, browser.failed = False, True
        closed.append(True)
    browser.close = close
    session._bind('owned-page')
    def execute(action, args, invoke):
        calls.append(('execute', deepcopy(args)))
        invoke(lambda: effects.append((action, deepcopy(args))))
        return {'snapshot': '- heading "Current observation"', 'target_id': 'owned-page'}
    monkeypatch.setattr(session, '_execute', execute)
    yield SimpleNamespace(session=session, browser=browser,
                          calls=calls, effects=effects, closed=closed)
    set_interrupt(False)

def transport(messages=(), *, send_error=None, receive_error=None):
    pending, sent = iter(messages), []
    def send(message):
        sent.append(json.loads(message))
        if send_error:
            raise send_error
    def receive(**_):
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


def page_transport(messages=(), *, receive_error=None):
    return transport([
        {'id': 1, 'result': {'targetInfos': [{'targetId': 'owned-page', 'type': 'page'}]}},
        {'id': 2, 'result': {'sessionId': 'owned'}},
        *messages,
    ], receive_error=receive_error)


def navigation(cdp, url='http://public.test/', session='owned', frame='root', *, loader='current'):
    current = cdp_module._DocumentKey(session, frame, loader, 2)
    return cdp.observe(lambda: cdp.command('Page.navigate', {'url':url}, session), session,
        lambda: current, lambda: cdp_module._Page(current, '- heading "Current"', url, 'interactive'),
        explicit=True).outcome
