from __future__ import annotations

import importlib
from base64 import b64decode
from collections.abc import Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from tests.signal_scout.support.unit_browser import transport

if TYPE_CHECKING:
    from scout_runtime.browser._cdp import _DocumentKey
    from scout_runtime.browser.owner import Browser
    from scout_runtime.browser.session import BrowserSession, _FrameScan

    from tests.signal_scout.support.model import JsonObject
    from tests.signal_scout.support.unit_browser import BrowserBoundary, InvokeEffect


session_module = importlib.import_module('plugins.signal-scout.scout_runtime.browser.session')


@pytest.mark.parametrize('code', [-32602, -32000])
def test_AE_007_snapshot_skips_missing_branch_and_continues_siblings(code: int) -> None:
    browser = SimpleNamespace(failed=False)
    adapter = session_module.BrowserSession(browser)
    adapter._cdp = transport()[0]
    missing = True
    worlds = []

    def command(
        method: str, params: JsonObject | None = None, session: str | None = None, **kwargs: object
    ) -> JsonObject:
        params = {} if params is None else params
        if method == 'Target.getTargets':
            return {'targetInfos': [{'targetId': 'tab', 'type': 'page'}]}
        if method == 'Target.attachToTarget':
            return {'sessionId': 'owned'}
        if method == 'Page.getFrameTree':
            children = [{'frame': {'id': 'sibling', 'loaderId': 'live', 'parentId': 'root'}}]
            if missing:
                children.insert(0, {'frame': {'id': 'missing', 'loaderId': 'gone', 'parentId': 'root'},
                    'childFrames': [{'frame': {'id': 'descendant', 'loaderId': 'orphan', 'parentId': 'missing'}}]})
            return {'frameTree': {'frame': {'id': 'root', 'loaderId': 'current'}, 'childFrames': children}}
        if method == 'Page.createIsolatedWorld':
            frame = params['frameId']
            worlds.append(frame)
            if frame == 'missing':
                raise session_module._ProtocolError({'code': code, 'message': 'No frame for given id found'})
            return {'executionContextId': {'root': 10, 'sibling': 20}[frame]}
        if method == 'Runtime.evaluate':
            return {'result': {'objectId': str(params['contextId'])}}
        if method == 'DOM.describeNode':
            return {'node': {'backendNodeId': int(params['objectId'])}}
        if method == 'Runtime.releaseObject':
            return {}
        assert method == 'Accessibility.getFullAXTree'
        frame = params['frameId']
        return {'nodes': [{'nodeId': frame, 'frameId': frame,
            'backendDOMNodeId': {'root': 11, 'sibling': 21}[frame],
            'role': {'value': 'button'}, 'name': {'value': {'root': 'Root action', 'sibling': 'Sibling action'}[frame]}}]}

    adapter._command = command
    snapshot = adapter._inspect_snapshot('tab')
    assert snapshot == ('[Scout inspection incomplete: 1 unavailable frame branch omitted.]\n'
        '- button "Root action" [@s1]\n- button "Sibling action" [@s2]')
    assert worlds == ['root', 'missing', 'sibling']
    assert not browser.failed
    originals = dict(adapter._refs)

    missing = False
    assert adapter._inspect_snapshot('tab') == '- button "Root action" [@s1]\n- button "Sibling action" [@s2]'
    assert adapter._refs == originals
    assert not browser.failed


class _FramePeer:
    def __init__(self) -> None:
        self.children = ['child', 'sibling']
        self.gone = set()
        self.failure_method = 'Page.createIsolatedWorld'
        self.changed = set()
        self.focus = None
        self.tree_reads = 0
        self.on_tree = lambda: None
        self.fault = None
        self.commands = []
        self.contexts = {'root': 10, 'child': 20, 'sibling': 30, 'new': 40}

    def command(
        self, method: str, params: JsonObject | None = None, session: str | None = None, **kwargs: object
    ) -> JsonObject:
        params = {} if params is None else params
        self.commands.append((method, params, session))
        if method == 'Target.getTargets':
            return {'targetInfos': [{'targetId': 'tab', 'type': 'page', 'title': 'Rice', 'url': 'http://public.test/'}]}
        if method == 'Target.attachToTarget':
            return {'sessionId': 'owned'}
        if method == 'Page.getFrameTree':
            self.tree_reads += 1
            self.on_tree()
            return {'frameTree': {'frame': {'id': 'root', 'loaderId': 'current'}, 'childFrames': [
                {'frame': {'id': child, 'parentId': 'root',
                    'loaderId': child + ('-changed' if child in self.changed else '-current')}} for child in self.children]}}
        if method == self.failure_method and params['frameId'] in self.gone:
            raise self.fault or session_module._ProtocolError({'code': -32602, 'message': 'No frame for given id found'})
        if method == 'Page.createIsolatedWorld':
            return {'executionContextId': self.contexts[params['frameId']]}
        if method == 'Runtime.evaluate':
            expression = params['expression']
            if expression == 'document':
                return {'result': {'objectId': str(params['contextId'])}}
            if expression == 'document.activeElement':
                return {'result': {'objectId': 'focus'}}
            return {'result': {'value': {'url': 'http://public.test/', 'title': 'Rice', 'readyState': 'complete'}}}
        if method == 'DOM.describeNode':
            if params['objectId'] == 'focus':
                node = {'backendNodeId': 100, 'localName': 'iframe' if self.focus else 'body'}
                if self.focus:
                    node['frameId'] = self.focus
                return {'node': node}
            return {'node': {'backendNodeId': int(params['objectId'])}}
        if method == 'DOM.resolveNode':
            return {'object': {'objectId': 'target-' + str(params['backendNodeId'])}}
        if method == 'Runtime.releaseObject':
            return {}
        assert method == 'Accessibility.getFullAXTree'
        frame = params['frameId']
        return {'nodes': [{'nodeId': frame, 'frameId': frame, 'backendDOMNodeId': self.contexts[frame] + 1,
            'role': {'value': 'button'}, 'name': {'value': frame.capitalize() + ' action'}}]}


def _adapter(
    browser: Browser | SimpleNamespace | None = None,
) -> tuple[SimpleNamespace | Browser, BrowserSession, _FramePeer]:
    browser = browser or SimpleNamespace(failed=False)
    adapter = session_module.BrowserSession(browser)
    peer = _FramePeer()
    adapter._command = peer.command
    adapter._cdp = transport()[0]
    return browser, adapter, peer


def _target(adapter: BrowserSession, label: str) -> str:
    return next(line.rsplit('[', 1)[1][:-1] for line in adapter._inspect_snapshot('tab').splitlines() if '"' + label + '"' in line)


def _target_checks(adapter: BrowserSession) -> None:
    setattr(adapter, '_scroll', lambda binding, frames: adapter._resolve(binding, frames))
    setattr(adapter, '_point', lambda binding, frames: (12, 18) if binding else None)


@pytest.mark.parametrize('method', ['Page.createIsolatedWorld', 'Accessibility.getFullAXTree'])
@pytest.mark.parametrize('root,fault', [
    (True, None),
    (True, {'code': -32602, 'message': 'Frame with the given frameId is not found.'}),
    (False, {'code': -32602, 'message': 'Unknown parameter'}),
    (False, {'code': -32000, 'message': 'Frame with the given frameId is not found.'}),
    (False, 'timeout'),
])
def test_AE_006_AE_007_unknown_root_and_transport_failure_leave_browser_available(
    method: str, root: bool, fault: JsonObject | str | None
) -> None:
    browser, adapter, peer = _adapter()
    peer.failure_method = method
    peer.gone.add('root' if root else 'child')
    peer.fault = TimeoutError('control timeout') if fault == 'timeout' else session_module._ProtocolError(fault) if fault else None
    expected = session_module.BrowserFailure if root else TimeoutError if fault == 'timeout' else session_module._ProtocolError
    with pytest.raises(expected):
        adapter._inspect_snapshot('tab')
    assert not browser.failed


@pytest.mark.parametrize('message', ['No frame for given id found', 'Frame with the given frameId is not found.'])
def test_AE_007_frame_loss_during_accessibility_keeps_available_snapshot(message: str) -> None:
    browser, adapter, peer = _adapter()
    peer.failure_method = 'Accessibility.getFullAXTree'
    peer.gone.add('child')
    peer.fault = session_module._ProtocolError({'code': -32602, 'message': message})
    assert adapter._inspect_snapshot('tab') == ('[Scout inspection incomplete: 1 unavailable frame branch omitted.]\n'
        '- button "Root action" [@s1]\n- button "Sibling action" [@s2]')
    assert {value.frame for value in adapter._refs.values()} == {'root', 'sibling'}
    assert not browser.failed


@pytest.mark.parametrize('change', ['removed', 'replaced', 'added'])
def test_AE_001_AE_007_final_page_scan_omits_changed_child_without_rebinding_refs(change: str) -> None:
    browser, adapter, peer = _adapter()
    _target(adapter, 'Child action')
    original = dict(adapter._refs)
    def change_tree() -> None:
        if peer.tree_reads == 3:
            if change == 'removed':
                peer.children.remove('child')
            elif change == 'replaced':
                peer.changed.add('child')
            else:
                peer.children.append('new')
    peer.on_tree = change_tree
    page = adapter._page('tab')
    assert page.snapshot.startswith('[Scout inspection incomplete: 1 unavailable frame branch omitted.]\n')
    assert '- button "Root action" [@s1]' in page.snapshot
    assert '- button "Sibling action" [@s3]' in page.snapshot
    assert ('Child action' in page.snapshot) is (change == 'added')
    assert 'New action' not in page.snapshot
    assert all(adapter._refs[key] == value for key, value in original.items())
    assert page.url == 'http://public.test/' and page.ready_state == 'complete' and not browser.failed
    if change == 'replaced':
        newer = _target(adapter, 'Child action')
        assert newer not in original
        assert all(adapter._refs[key] == value for key, value in original.items())


def test_AE_007_unavailable_inner_focus_rejects_keys_and_is_explicit_for_navigation() -> None:
    browser, adapter, peer = _adapter()
    peer.focus = 'child'
    peer.gone.add('child')
    scan = adapter._frames('tab')
    with pytest.raises(session_module.ActionRejected, match='Exact keyboard focus is unavailable.'):
        adapter._focus('tab', scan.frames)
    assert scan.summary() == {'complete': False, 'omitted_branches': 1, 'reason': 'frame_unavailable'}
    assert 'Root action' in adapter._inspect_snapshot('tab') and not browser.failed


def test_AE_007_required_target_loss_rejects_and_gate_can_snapshot_afterward(boundary: BrowserBoundary) -> None:
    browser, adapter, peer = _adapter(boundary.browser)
    reference = _target(adapter, 'Child action')
    browser._session = adapter
    adapter._bind('tab')
    gate = adapter
    peer.gone.add('child')
    result = gate.dispatch({'action': 'click', 'args': {'ref': reference}, 'activity': 'Inspect original child'})
    assert result == {'status': 'rejected', 'reason': 'Required browser target or frame is unavailable.',
        'execution_started': False, 'data': {}}
    assert not browser.failed and not gate._terminal
    result = gate.dispatch({'action': 'snapshot', 'args': {}})
    assert result['status'] == 'success' and result['data']['snapshot'].startswith('[Scout inspection incomplete:')
    assert 'Root action' in result['data']['snapshot'] and not browser.failed


@pytest.mark.parametrize('descendant', [True, False])
def test_AE_007_pending_remote_roots_distinguish_excluded_descendants_and_unknown_page_membership(
    descendant: bool,
) -> None:
    browser, adapter, peer = _adapter()
    native = peer.command
    if descendant:
        peer.gone.add('child')
    def command(
        method: str, params: JsonObject | None = None, session: str | None = None, **kwargs: object
    ) -> JsonObject:
        params = {} if params is None else params
        if method == 'Target.getTargets':
            return {'targetInfos': [*native(method)['targetInfos'], {'targetId': 'private-remote', 'type': 'iframe'}]}
        if method == 'Target.attachToTarget' and params['targetId'] == 'private-remote':
            return {'sessionId': 'remote'}
        if method == 'Page.getFrameTree' and session == 'remote':
            return {'frameTree': {'frame': {'id': 'private-remote-frame', 'loaderId': 'remote',
                'parentId': 'grandchild' if descendant else 'unassociated-parent'}}}
        result = native(method, params, session)
        if method == 'Page.getFrameTree' and descendant:
            result['frameTree']['childFrames'][0]['childFrames'] = [
                {'frame': {'id': 'grandchild', 'loaderId': 'gone', 'parentId': 'child'}}]
        return result
    setattr(adapter, '_command', command)
    snapshot = adapter._inspect_snapshot('tab')
    assert snapshot.startswith('[Scout inspection incomplete: ' + (
        '1 unavailable frame branch omitted' if descendant else '1 iframe target unavailable or unassociated') + '.]\n')
    assert 'Root action' in snapshot and 'Sibling action' in snapshot
    assert 'private-remote' not in snapshot and not browser.failed
    expected = {'complete': False, 'omitted_branches': 1 if descendant else 0, 'reason': 'frame_unavailable'}
    if not descendant:
        expected['unresolved_iframe_targets'] = 1
    assert adapter._frames('tab').summary() == expected


def test_AE_006_AE_007_required_png_frame_error_leaves_browser_available() -> None:
    browser, adapter, _ = _adapter()
    frames = adapter._frames('tab').frames
    key = adapter._document_key(frames)
    assert adapter._cdp is not None and adapter._cdp._connection is not None
    adapter._cdp._connection.observers.add(key.session)
    adapter._evaluate = lambda *_, **__: {'value': [1280, 720, 1, 0, 0, 'current', 0, 0]}
    def failed_capture(method: str, *_: object) -> None:
        assert method == 'Page.captureScreenshot'
        raise session_module._ProtocolError({'code': -32602, 'message': 'No frame for given id found'})
    setattr(adapter, '_command', failed_capture)
    with pytest.raises(session_module.BrowserFailure, match='Required viewport capture failed.'):
        adapter._run(lambda: adapter._capture(frames[key.frame], key))
    assert not browser.failed


@pytest.mark.parametrize('action', ['screenshot', 'get_images'])
def test_AE_007_screenshot_skips_child_frames_while_get_images_reports_omissions(
    boundary: BrowserBoundary, action: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser, adapter, peer = _adapter(boundary.browser)
    peer.gone.add('child')
    png = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jKkkAAAAASUVORK5CYII='
    def command(
        method: str, params: JsonObject | None = None, session: str | None = None, **kwargs: object
    ) -> JsonObject:
        params = {} if params is None else params
        if method == 'Target.getTargets':
            return {'targetInfos': [*peer.command(method)['targetInfos'], {'targetId': 'remote', 'type': 'iframe'}]}
        if method == 'Page.getFrameTree' and session == 'remote-session':
            return {'frameTree': {'frame': {'id': 'child', 'parentId': 'root', 'loaderId': 'child-current'}}}
        if method in {'Page.enable', 'Page.addScriptToEvaluateOnNewDocument'}:
            return {}
        if method == 'Page.captureScreenshot':
            return {'data': png}
        if method == 'Runtime.evaluate':
            if 'document.images' in params['expression']:
                return {'result': {'value': [{'src': 'http://public.test/image.png', 'alt': 'Observed image'}]}}
            if 'innerWidth' in params['expression']:
                return {'result': {'value': [1, 1, 1, 0, 0, 'current', 0, 0]}}
        reply = peer.command(method, params, session, **kwargs)
        if method == 'Target.attachToTarget' and params['targetId'] == 'remote':
            return {'sessionId': 'remote-session'}
        return reply
    monkeypatch.setattr(adapter, '_command', command)
    lifetime = importlib.import_module('plugins.signal-scout.scout_runtime.browser.lifetime')
    monkeypatch.setattr(lifetime._RequestBrowser, 'verify_control', lambda _: None)
    monkeypatch.setattr(session_module.BrowserSession, '_connect', lambda self: setattr(self, '_cdp', transport()[0]))
    browser._session = adapter
    adapter._bind('tab')
    gate = adapter
    result = gate.dispatch({'action': action, 'args': {}})
    assert result['status'] == 'success'
    assert result['data']['target_id'] == 'tab' and not browser.failed
    if action == 'screenshot':
        assert {p['targetId'] for m, p, _ in peer.commands if m == 'Target.attachToTarget'} == {'tab'}
        assert {p['frameId'] for _, p, _ in peer.commands if 'frameId' in p} == {'root'}
        assert 'inspection' not in result['data']
        assert result['data']['screenshot'] == {'bytes': b64decode(png), 'mime_type': 'image/png'}
        assert result['data']['viewport']['width'] == result['data']['viewport']['height'] == 1
    else:
        assert result['data']['inspection'] == {'complete': False, 'omitted_branches': 1, 'reason': 'frame_unavailable'}
        assert result['data']['images'] == [{'src': 'http://public.test/image.png', 'alt': 'Observed image'}]


@pytest.mark.parametrize('action,args', [('click', {'ref': '@s1'}), ('keypress', {'key': 'Enter'})])
def test_AE_007_execution_reuses_operation_local_scan(
    boundary: BrowserBoundary, action: str, args: dict[str, str]
) -> None:
    boundary.session._execute = session_module.BrowserSession._execute.__get__(boundary.session)
    frames = {'root': SimpleNamespace(parent=None,session='owned',loader='old',document=1)}
    scans = []
    def scan(tab: str) -> _FrameScan:
        scans.append(tab)
        return session_module._FrameScan(frames)
    setattr(boundary.session, '_refs', {'@s1': SimpleNamespace(tab='owned-page')})
    setattr(boundary.session, '_scroll', lambda *args: None)
    setattr(boundary.session, '_point', lambda *args: (12,18))
    setattr(boundary.session, '_focus', lambda *args: (None, []))
    commands = []
    setattr(boundary.session, '_frames', scan)
    setattr(boundary.session, '_command', lambda method, params, session: commands.append((method, params, session)))
    expected_key = importlib.import_module('plugins.signal-scout.scout_runtime.browser._cdp')._DocumentKey('owned', 'root', 'old', 1)
    def observe(
        kind: str, origin: _DocumentKey, effect: Callable[[], object], invoke: InvokeEffect
    ) -> dict[str, str]:
        assert kind == action and origin == expected_key
        invoke(effect)
        return {'snapshot': '- heading "Verified original document"', 'target_id': 'owned-page'}
    setattr(boundary.session, '_observe_effect', observe)
    result = boundary.session.dispatch({'action': action, 'args': args, 'activity': 'Inspect verified context'})
    assert result == {'status': 'success', 'reason': None, 'execution_started': True,
        'data': {'snapshot': '- heading "Verified original document"', 'target_id': 'owned-page'}}
    if action == 'click':
        assert commands == [('Input.dispatchMouseEvent', {'type': kind, 'x': 12, 'y': 18,
            'button': 'left', 'buttons': buttons, 'clickCount': 1}, 'owned')
            for kind, buttons in [('mousePressed', 1), ('mouseReleased', 0)]]
    else:
        assert [(method, params['type'], params['key'], session) for method, params, session in commands] == [
            ('Input.dispatchKeyEvent', 'keyDown', 'Enter', 'owned'), ('Input.dispatchKeyEvent', 'keyUp', 'Enter', 'owned')]
    assert scans == ['owned-page']
    assert not boundary.closed and not boundary.browser.failed


@pytest.mark.parametrize('missing', ['tab', 'root'])
def test_AE_007_snapshot_missing_selected_context_rejects_before_capture(
    boundary: BrowserBoundary, missing: str
) -> None:
    browser, adapter, peer = _adapter(boundary.browser)
    browser._session = adapter
    adapter._bind('tab')
    gate = adapter
    if missing == 'tab':
        original = peer.command
        setattr(adapter, '_command', lambda method, *args: {'targetInfos': []} if method == 'Target.getTargets' else original(method, *args))
    else:
        peer.gone.add('root')
        peer.fault = session_module._ProtocolError({'code': -32000, 'message': 'No frame for given id found'})
    result = gate.dispatch({'action': 'snapshot', 'args': {}})
    assert result == {'status': 'rejected', 'reason': 'Browser context changed.', 'execution_started': False, 'data': {}}
    assert not browser.failed and not gate._terminal


def test_AE_007_gate_snapshot_uses_one_partial_scan_and_keeps_notice(boundary: BrowserBoundary) -> None:
    browser, adapter, peer = _adapter(boundary.browser)
    peer.gone.add('child')
    browser._session = adapter
    adapter._bind('tab')
    gate = adapter
    result = gate.dispatch({'action': 'snapshot', 'args': {}})
    assert result['status'] == 'success' and result['execution_started'] is True
    assert result['data']['snapshot'] == ('[Scout inspection incomplete: 1 unavailable frame branch omitted.]\n'
        '- button "Root action" [@s1]\n- button "Sibling action" [@s2]')
    assert peer.tree_reads == 1 and not browser.failed
