from __future__ import annotations

from typing import TYPE_CHECKING

from tests.signal_scout.support.browser import SETUP

if TYPE_CHECKING:
    from tests.signal_scout.support.browser import WebFixture


def test_AE_001_AE_004_AE_005_explicit_label_click_keeps_both_original_nodes(fixture_web: WebFixture) -> None:
    stack, _, _, _ = fixture_web
    stack.browser_probe(SETUP + r'''
with Browser(config) as browser:
    gate = browser.session()
    def action(name, **args):
        return gate.request({'action': name, 'args': args})
    def evaluate(script):
        return browser.command('eval', script)['result']
    assert action('navigate', url='http://public.test/safe')['status'] == 'success'
    evaluate("""(() => {
        document.body.innerHTML = `
            <style>input {position:absolute;left:-999em} label {display:flex;padding:12px;justify-content:center}</style>
            <input type=radio name=choice id=feed><label for=feed><span>Local feed</span></label>
            <input type=radio name=choice id=other><label for=other>Other feed</label>
            <input type=checkbox id=box style="width:0;height:0;left:0"><label for=box>Include updates</label>
            <input type=radio aria-labelledby=impostor><span id=impostor>Text only</span>`;
        window.events = [];
        document.getElementById('box').indeterminate = true;
        document.addEventListener('click', e => events.push([e.target.localName, e.isTrusted]));
        window.label = document.querySelector('label');
        return true;
    })()""")
    def labels(snapshot, role, ref):
        return [line.rsplit('[', 1)[1][:-1] for line in snapshot.splitlines()
                if line.startswith(f'- label for {role} {ref} [')]
    def rejected(ref):
        result = action('click', ref=ref)
        assert result['status'] == 'rejected' and result['execution_started'] is False, result
        assert not any(cmd['method'].startswith('Input.') for cmd in result['data']['operation']['commands'])
        assert evaluate('events') == []
        return result['reason']
    snap = action('snapshot')['data']['snapshot']
    feed = reference(snap, 'Local feed')
    assert f'- radio "Local feed" checked=false [{feed}]' in snap.splitlines()
    assert 'label' in rejected(feed)
    choice, = labels(snap, 'radio', feed)
    assert labels(snap, 'radio', reference(snap, 'Text only')) == []
    assert evaluate('feed.checked || other.checked') is False
    evaluate("label.htmlFor='other';true")
    rejected(choice)
    evaluate("label.htmlFor='feed';label.style.opacity=0;true")
    rejected(choice)
    evaluate("label.style.opacity=1;feed.disabled=true;true")
    rejected(choice)
    evaluate("feed.disabled=false;feed.type='checkbox';true")
    rejected(choice)
    evaluate("feed.type='radio';document.body.insertAdjacentHTML('beforeend','<div id=cover style=position:fixed;inset:0;z-index:99></div>');true")
    rejected(choice)
    evaluate("cover.remove();label.innerHTML='<button>Local feed</button>';true")
    rejected(choice)
    evaluate("label.innerHTML='<span>Local feed</span>';feed.replaceWith(feed.cloneNode());true")
    rejected(choice)
    assert evaluate('feed.checked || other.checked') is False
    fresh = action('snapshot')['data']['snapshot']
    current = reference(fresh, 'Local feed')
    replacement, = labels(fresh, 'radio', current)
    assert replacement != choice
    assert f'- radio "Local feed" checked=false [{current}]' in fresh.splitlines()
    selected = action('click', ref=replacement)
    assert selected['status'] == 'success' and 'snapshot' not in selected['data']
    assert f'- radio "Local feed" checked=true [{current}]' in action('snapshot')['data']['snapshot'].splitlines()
    assert evaluate('[feed.checked,other.checked,events]') == [True, False, [['span', True], ['input', True]]]
    evaluate('events.length=0;true')
    box = reference(fresh, 'Include updates')
    assert f'- checkbox "Include updates" checked=mixed [{box}]' in fresh.splitlines()
    assert 'label' in rejected(box)
    check, = labels(fresh, 'checkbox', box)
    updated = action('click', ref=check)
    assert updated['status'] == 'success' and 'snapshot' not in updated['data']
    assert f'- checkbox "Include updates" checked=true [{box}]' in action('snapshot')['data']['snapshot'].splitlines()
    assert evaluate('[box.checked, events]') == [True, [['label',True], ['input',True]]]
''', timeout=120)


def test_BR_008_AE_007_busy_children_leave_time_for_current_viewport(fixture_web: WebFixture) -> None:
    stack, _, _, _ = fixture_web
    stack.browser_probe(SETUP + r'''
from unittest.mock import patch
with Browser(config) as browser:
    gate = browser.session()
    assert gate.take_page_observation() is None
    browser.navigate('http://public.test/safe')
    browser.command('eval', """(() => {
        for (let i=0; i<9; i++) {
            const frame = document.createElement('iframe');
            frame.srcdoc = '<h1>Child view ' + i + '</h1>';
            document.body.append(frame);
        }
        return true;
    })()""")
    deadline = time.monotonic() + 5
    while not browser.command('eval', "Array.from(frames).every(f => f.document.querySelector('h1'))")['result']:
        assert time.monotonic() < deadline
    original = type(gate)._command
    def busy(self, method, *args, **kwargs):
        if method == 'Page.createIsolatedWorld':
            time.sleep(.25)
        return original(self, method, *args, **kwargs)
    with patch.object(type(gate), '_command', busy):
        view = gate.take_page_observation()
    assert view.note is None and view.failure is None, view.note
    viewport = config['browser']['viewport']
    pixels = tuple(round(viewport[axis] * viewport['device_scale_factor']) for axis in ('width', 'height'))
    assert view.png.startswith(b'\x89PNG\r\n\x1a\n') and struct.unpack('>II', view.png[16:24]) == pixels
    assert 'public fixture survives' in view.snapshot and all(
        f'Child view {i}' in view.snapshot for i in range(9)), view.snapshot
    assert gate.take_page_observation() is None
    browser.navigate('http://public.test/safe')
    browser.command('eval', """document.body.insertAdjacentHTML('beforeend',
        '<iframe srcdoc="<button>Old child action</button>"></iframe>');true""")
    deadline = time.monotonic() + 5
    while not browser.command('eval', "!!frames[0].document.querySelector('button')")['result']:
        assert time.monotonic() < deadline
    def detach(self, method, *args, **kwargs):
        reply = original(self, method, *args, **kwargs)
        if method == 'Accessibility.getFullAXTree' and 'Old child action' in str(reply):
            browser.command('eval', "document.querySelector('iframe').remove();true")
        return reply
    with patch.object(type(gate), '_command', detach):
        partial = gate.take_page_observation()
    assert partial.failure is None and 'unavailable frame branch omitted' in partial.snapshot, partial.note
    assert 'Old child action' not in partial.snapshot and 'public fixture survives' in partial.snapshot

    navigation = gate.request({'action':'navigate', 'args':{'url':'http://public.test/safe'}})
    assert navigation['status'] == 'success' and 'public fixture survives' in navigation['data']['snapshot']
    def change_document(self, method, *args, **kwargs):
        reply = original(self, method, *args, **kwargs)
        if method == 'Page.captureScreenshot':
            browser.navigate('http://public.test/observation-controls')
        return reply
    with patch.object(type(gate), '_command', change_document):
        changed = gate.take_page_observation()
    assert changed.failure['status'] == 'incomplete' and changed.snapshot is None and changed.png is None
    fresh = gate.take_page_observation()
    assert 'Observation controls' in fresh.snapshot and fresh.png.startswith(b'\x89PNG\r\n\x1a\n')
''', timeout=120)


def test_AG_005_AE_007_screenshot_skips_embedded_frames(fixture_web: WebFixture) -> None:
    stack, _, _, _ = fixture_web
    stack.browser_probe(SETUP + r'''
from unittest.mock import patch
with Browser(config) as browser:
    open_fixture(browser)
    gate = browser.session()
    snapshot = successful(gate, 'snapshot')['snapshot']
    assert snapshot.count('- button "Frame button" [@s') == 2, snapshot
    root = gate._refs[reference(snapshot, 'Controlled click')].frame
    original = type(gate)._command
    child_reads = []
    def record(self, method, params=None, *args, **kwargs):
        reply = original(self, method, params, *args, **kwargs)
        if (params and params.get('frameId', root) != root
                or method == 'Target.attachToTarget' and params['targetId'] != self._selected
                or method == 'Page.getFrameTree' and reply['frameTree']['frame']['id'] != root):
            child_reads.append(method)
        return reply
    with patch.object(type(gate), '_command', record):
        data = successful(gate, 'screenshot')
    png = data['screenshot']['bytes']
    viewport = data['viewport']
    assert png.startswith(b'\x89PNG\r\n\x1a\n') and viewport['view']
    assert struct.unpack('>II', png[16:24]) == (viewport['width'], viewport['height'])
    assert not child_reads, child_reads
''', timeout=120)


def test_BR_007_close_and_abort_release_paused_receivers(fixture_web: WebFixture) -> None:
    stack, _, _, _ = fixture_web
    stack.browser_probe(SETUP + r'''
config['browser']['command_timeout'] = 4
with Browser(config) as browser:
    gate = browser.session()
    for abort in (True, False):
        result = gate.request({'action':'navigate','args':{'url':'http://public.test/safe'}})
        assert result['status'] == 'success', result
        owned = gate._requests.idle[1]
        wire = owned.socket
        gate._command('Page.enable', session=gate._session(gate._selected))
        bootstrap = gate._cdp.connection
        browser.command('eval', "for (let i=0;i<100;i++) history.replaceState({}, '', '/safe#'+i);true")
        deadline = time.monotonic() + 5
        while not (wire.recv_messages.paused and bootstrap.recv_messages.paused):
            assert time.monotonic() < deadline, 'Expected both receivers to pause under load'
            time.sleep(.01)
        began = time.monotonic()
        if abort:
            owned.abort()
        gate._disconnect()
        for socket in (wire, bootstrap):
            socket.recv_events_thread.join(timeout=1)
            assert socket.socket.fileno() == -1 and not socket.recv_events_thread.is_alive()
        assert gate._requests.idle is None and gate._cdp is None
        assert time.monotonic() - began < 2, 'Idle shutdown waited for a browser command deadline'
''', timeout=120)
