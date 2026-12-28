from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

from tests.signal_scout.support.browser import (
    IMPORT,
    assert_SR_001_native_chromium_sandbox_and_anonymous_identity,
    assert_SR_002_background_http_websocket_cannot_control_cdp,
    assert_SR_019_public_http_https_tls_and_forbidden_main_redirects,
    docker,
)
from tests.signal_scout.support.browser_policy import OBSERVE, settings

if TYPE_CHECKING:
    from tests.signal_scout.support.browser import WebFixture
    from tests.signal_scout.support.stack import ScoutStack


def test_SR_001_native_chromium_sandbox_and_anonymous_identity(fixture_web: WebFixture) -> None:
    assert_SR_001_native_chromium_sandbox_and_anonymous_identity(fixture_web)


@pytest.mark.parametrize('enabled', [True, False])
def test_SR_025_first_page_filters_only_matching_requests(
    fixture_web: WebFixture, tmp_path: Path, enabled: bool
) -> None:
    stack, _, _, _ = fixture_web
    config = settings.load_settings(stack.browser_config_path)
    config['browser']['ad_blocking'] = enabled
    path = tmp_path / 'config.yaml'
    path.write_text(yaml.safe_dump(config))
    with stack.browser_run(config_path=path) as run:
        stack.browser_probe(OBSERVE + f'\nenabled = {enabled!r}\n' + r'''
with Browser(config) as browser, connect(browser.endpoint, proxy=None, open_timeout=2) as observer:
    main, = pages()
    assert main['url'] == 'about:blank'
    session = attach(main)
    cdp('Network.enable', session=session)
    browser.navigate('http://public.test/')
    result = cdp('Runtime.evaluate', {'expression': """Promise.all(
        ['/ad-shield/e/probe', '/neutral/probe'].map(path => fetch(path).then(
            async response => [response.status, (await response.text()).includes('public fixture survives')],
            () => null
        )))""", 'awaitPromise': True, 'returnByValue': True}, session)
    assert result['result']['value'] == [None if enabled else [200, True], [200, True]], result
    assert [(p['targetId'], p['url']) for p in pages()] == [(main['targetId'], 'http://public.test/')]
    request_id, = [e['params']['requestId'] for e in events if e.get('method') == 'Network.requestWillBeSent'
                   and e['params']['request']['url'] == 'http://public.test/ad-shield/e/probe']
    failures = [e['params']['errorText'] for e in events if e.get('method') == 'Network.loadingFailed'
                and e['params']['requestId'] == request_id]
    assert failures == (['net::ERR_BLOCKED_BY_CLIENT'] if enabled else []), failures
    ubol_worker_url = 'chrome-extension://nhbnghefgdecpidogmfegedgccnfnjkm/js/background.js'
    workers = [t for t in cdp('Target.getTargets')['targetInfos']
               if t['type'] == 'service_worker' and t['url'] == ubol_worker_url]
    if enabled:
        worker, = workers
        policy = cdp('Runtime.evaluate', {'expression': """Promise.all([
            chrome.storage.managed.get(['defaultFiltering', 'disableFirstRunPage']),
            chrome.storage.session.get('filteringModeDetails')
        ])""", 'awaitPromise': True, 'returnByValue': True}, attach(worker))
        managed, session_data = policy['result']['value']
        assert managed == {'defaultFiltering': 'basic', 'disableFirstRunPage': True}, managed
        assert 'all-urls' in session_data['filteringModeDetails']['basic'], session_data
    else:
        assert not workers, workers
''', run=run)


def test_SR_001_SR_005_owned_start_without_native_browser_driver(scout_stack: ScoutStack) -> None:
    scout_stack.browser_probe(IMPORT + """
from unittest.mock import patch

from browser.supervisor import SUPERVISOR_REGISTRY

NativeBrowser = importlib.import_module('plugins.signal-scout.scout_runtime.browser.generation').NativeBrowser
with patch.object(NativeBrowser, 'command', side_effect=RuntimeError('Native driver unavailable')):
    with Browser(config) as browser:
        for label in ('PID namespaces', 'Network namespaces', 'Seccomp-BPF sandbox'):
            assert label + '\\tYes' in browser.sandbox_status
        tabs = browser.session().request({'action': 'list_tabs', 'args': {}})
        assert tabs['status'] == 'success', tabs
        assert [tab['url'] for tab in tabs['data']['tabs']] == ['about:blank']
        assert SUPERVISOR_REGISTRY.get(browser.task).cdp_url == browser.endpoint
""")


def test_SR_001_unavailable_namespace_sandbox_prevents_start(scout_stack: ScoutStack, tmp_path: Path) -> None:
    override = tmp_path / 'default-seccomp.yaml'
    override.write_text('services:\n  browser:\n    security_opt: !override [no-new-privileges:true]\n')
    run = scout_stack.browser_run(compose_files=(*scout_stack.browser_compose_files, override))
    with pytest.raises(RuntimeError, match='Browser startup failed'):
        with run:
            pytest.fail('Browser started without required namespace sandbox')
    assert run.container is None
    assert not docker('ps', '-aq', '--filter', 'label=com.docker.compose.service=browser',
                      '--filter', 'label=com.docker.compose.project=' + scout_stack.project)


def test_SR_019_public_http_https_tls_and_forbidden_main_redirects(fixture_web: WebFixture) -> None:
    assert_SR_019_public_http_https_tls_and_forbidden_main_redirects(fixture_web)


def test_SR_019_dns_rebinding_rechecks_new_connections(fixture_web: WebFixture) -> None:
    stack, _, counts, baseline = fixture_web
    stack.browser_probe(IMPORT + """
with Browser(config) as browser:
    # Response changes DNS answer while this same browser remains alive.
    browser.navigate('http://rebind.test/rebind')
    assert browser.command('eval', 'window.fixtureReady')['result'] is True
    try:
        browser.navigate('http://rebind.test/second')
    except RuntimeError:
        pass
    else:
        raise AssertionError('Rebound destination reached')
""")
    assert counts()[stack.network['proxy_address']+':80'] == baseline[stack.network['proxy_address']+':80']


def test_SR_002_background_http_websocket_cannot_control_cdp(fixture_web: WebFixture) -> None:
    'SR_019 also: background denial leaves allowed main document alive.'
    assert_SR_002_background_http_websocket_cannot_control_cdp(fixture_web)
