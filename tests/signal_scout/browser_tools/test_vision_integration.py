from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import yaml
from tests.signal_scout.browser_tools.test_native_integration import LIVE_RESEARCH
from tests.signal_scout.support.browser import SETUP
from tests.signal_scout.support.browser_policy import settings
from repair_server import RecoveryServer

if TYPE_CHECKING:
    from tests.signal_scout.support.browser import WebFixture


def test_AG_011_BR_008_native_model_uses_both_scaled_viewports(fixture_web: WebFixture, tmp_path: Path) -> None:
    stack, _, _, _ = fixture_web
    config = settings.load_settings(stack.browser_config_path)
    config['browser']['viewport'] = {'width': 960, 'height': 600, 'device_scale_factor': 2}
    path = tmp_path / 'scaled.yaml'
    path.write_text(yaml.safe_dump(config))
    with stack.browser_run(config_path=path, restore_helpers=True) as run:
        stack.browser_probe(LIVE_RESEARCH + r'''
import struct

views = []
def read_image(parts, viewport):
    url = parts[-1]['image_url']['url']
    assert url.startswith('data:image/png;base64,')
    png = base64.b64decode(url.split(',', 1)[1], validate=True)
    assert png[:8] == b'\x89PNG\r\n\x1a\n'
    assert struct.unpack('>II', png[16:24]) == (viewport['width'], viewport['height']) == (1920, 1200)
    view = viewport['view']
    assert isinstance(view, str) and view and view not in views
    views.append(view)
    return view

def propose(action, **args):
    return response([tool({'action': action, 'args': args}, call_id=action)])

def plan(index, request):
    if index == 1:
        return propose('navigate', url=url)
    reply = wire_tool_replies(request)[-1]
    result = model_result(reply)
    assert result['status'] == 'success', result
    parts = reply['content']
    browser = adapter._binding.session._browser
    if index == 2:
        assert 'Observation controls' in result['data']['snapshot']
        page = observation(parts[1]['text'])
        assert set(page) == {'viewport'}, page
        view = read_image(parts, page['viewport'])
        browser.command('eval', """addEventListener('mousemove', e => {
            window.hover = [e.clientX, e.clientY, e.buttons, e.isTrusted]
        }); true""")
        return propose('mouse_move_xy', view=view, x='1420', y='960')
    if index == 3:
        assert 'snapshot' not in result['data'] and result['data']['observation']['state'] == 'current'
        assert browser.command('eval', 'window.hover')['result'] == [710, 480, 0, True]
        return propose('screenshot')
    if index == 4:
        assert result['data']['screenshot'] == {'mime_type': 'image/png'}
        view = read_image(parts, result['data']['viewport'])
        x, y = browser.command('eval', """(() => {
            const rect = document.querySelector('a').getBoundingClientRect();
            return [Math.round(rect.left + rect.right), Math.round(rect.top + rect.bottom)];
        })()""")['result']
        return propose('mouse_click_xy', view=view, x=str(x), y=str(y))
    assert index == 5
    assert result['data']['observation']['url'] == 'http://public.test/navigation/always/link-observation'
    assert 'Navigation attempt 1' in result['data']['snapshot']
    page = observation(parts[1]['text'])
    assert set(page) == {'viewport'}, page
    read_image(parts, page['viewport'])
    return response()

run_research(plan, draft='Offline fixture complete.', quote='Navigation attempt 1')
''', run=run, timeout=150)


CANVAS = SETUP + r'''
from unittest.mock import patch

def evaluate(script):
    return browser.command('eval', script)['result']

def action(name, **args):
    result = gate.request({'action': name, 'args': args})
    assert result['status'] == 'success', (name, result['reason'], result['data'].get('triage'))
    if name.startswith('mouse_'):
        assert result['execution_started'] is True and result['data']['target_id'] == gate._selected
        assert 'snapshot' not in result['data'] and result['data']['observation']['action_completed'] is True
    return result['data']

def reject(name, **args):
    result = gate.request({'action': name, 'args': args})
    assert result['status'] == 'rejected' and not result['execution_started'], (name, result)
    assert not any(command['method'].startswith('Input.')
                   for command in result['data'].get('operation', {}).get('commands', ()))

def capture():
    data = action('screenshot')
    png = data['screenshot']['bytes']
    viewport = data['viewport']
    assert png[:8] == b'\x89PNG\r\n\x1a\n'
    assert struct.unpack('>II', png[16:24]) == (viewport['width'], viewport['height'])
    return viewport['view']

def drawing_page():
    action('navigate', url='http://public.test/safe')
    evaluate("""(() => {
        document.body.style = 'margin:0;height:2400px';
        document.body.innerHTML = '<canvas id="pad" width="420" height="320"></canvas>' +
            '<div id="panel" style="position:absolute;left:440px;top:0;width:200px;height:200px;overflow:auto">' +
            '<div style="height:1000px;background:linear-gradient(red,blue)"></div></div>' +
            '<p id="result">Ready</p>';
        window.events = [];
        const ink = pad.getContext('2d');
        ink.lineWidth = 6;
        for (const name of ['mousedown', 'mousemove', 'mouseup', 'click']) {
            pad.addEventListener(name, e => {
                events.push([name, e.clientX, e.clientY, e.buttons, e.isTrusted]);
                if (name === 'mousedown') {
                    ink.beginPath();
                    ink.moveTo(e.clientX, e.clientY);
                    result.textContent = 'Drawing';
                } else if (name === 'mousemove' && e.buttons === 1) {
                    ink.lineTo(e.clientX, e.clientY);
                    ink.stroke();
                } else if (name === 'mouseup') {
                    result.textContent = 'Released at ' + e.clientX + ', ' + e.clientY;
                }
            });
        }
        panel.addEventListener('wheel', e => {
            events.push(['wheel', e.clientX, e.clientY, e.deltaX, e.deltaY, e.isTrusted]);
        });
        return true;
    })()""")
'''


def test_AG_011_image_required_once_bounds_and_changed_context_reject_before_input(
    fixture_web: WebFixture,
) -> None:
    stack, _, _, _ = fixture_web
    stack.browser_probe(CANVAS + r'''
with Browser(config) as browser:
    gate = browser.session()
    drawing_page()
    text = action('snapshot')
    assert 'Ready' in text['snapshot'] and 'viewport' not in text
    reject('mouse_click_xy', view='@v1', x='80', y='90')
    page = gate.take_page_observation()
    first = page.viewport
    assert struct.unpack('>II', page.png[16:24]) == (first['width'], first['height'])
    view = capture()
    reject('mouse_click_xy', view=first['view'], x='80', y='90')
    reject('mouse_click_xy', view=view, x=str(first['width']), y='0')
    reject('mouse_drag_xy', view=view, x='80', y='90', to_x='130', to_y=str(first['height']))
    reject('mouse_up', view=view)
    assert evaluate('events') == []
    action('mouse_click_xy', view=view, x='80', y='90')
    reject('mouse_click_xy', view=view, x='80', y='90')
    view = capture()
    assert evaluate('scrollTo(0, 40); scrollY') == 40
    reject('mouse_click_xy', view=view, x='80', y='90')
    assert evaluate('events.filter(e => e[0] !== "mousemove")') == [
        ['mousedown', 80, 90, 1, True], ['mouseup', 80, 90, 0, True], ['click', 80, 90, 0, True]]

    view = capture()
    browser.navigate('http://public.test/safe')
    reject('mouse_click_xy', view=view, x='80', y='90')
    view = capture()
    browser.command('tab', 'new', 'http://public.test/safe')
    other = next(tab['target_id'] for tab in action('list_tabs')['tabs'] if tab['target_id'] != text['target_id'])
    action('switch_tab', target_id=other)
    reject('mouse_click_xy', view=view, x='80', y='90')
    action('mouse_move_xy', view=capture(), x='80', y='90')
''', timeout=120)


def test_AG_011_AG_012_trusted_hold_recapture_drag_and_wheel_over_nested_panel(fixture_web: WebFixture) -> None:
    stack, _, _, _ = fixture_web
    stack.browser_probe(CANVAS + r'''
with Browser(config) as browser:
    gate = browser.session()
    drawing_page()
    page = gate.take_page_observation()
    view = page.viewport['view']
    action('mouse_down', view=view, x='50', y='60')
    assert evaluate('result.textContent') == 'Drawing'
    reject('mouse_down', view=view, x='80', y='60')
    reject('keypress', key='Tab')
    reject('scroll', direction='down')
    reject('navigate', url='http://public.test/other')
    changes = gate.take_page_observation()
    assert changes.png is None and changes.viewport is None and changes.snapshot is None
    assert changes.changes == ('Replaced text "Ready" with text "Drawing".',)
    action('mouse_move_xy', view=view, x='150', y='60')
    assert 'Drawing' in action('snapshot')['snapshot']
    newer = capture()
    assert newer != view
    reject('mouse_up', view=view)
    action('mouse_move_xy', view=newer, x='250', y='60')
    action('mouse_up', view=newer)
    assert evaluate('result.textContent') == 'Released at 250, 60'
    reject('mouse_up', view=newer)
    assert evaluate('events.filter(e => e[0] !== "click" && (e[0] !== "mousemove" || e[3]))') == [
        ['mousedown', 50, 60, 1, True], ['mousemove', 150, 60, 1, True],
        ['mousemove', 250, 60, 1, True], ['mouseup', 250, 60, 0, True]]
    assert evaluate('pad.getContext("2d").getImageData(200, 60, 1, 1).data[3]') == 255
    evaluate('events.length=0; true')
    action('mouse_drag_xy', view=capture(), x='30', y='120', to_x='330', to_y='120')
    assert evaluate('result.textContent') == 'Released at 330, 120'
    assert evaluate('events.filter(e => ["mousedown","mouseup"].includes(e[0]))') == [
        ['mousedown', 30, 120, 1, True], ['mouseup', 330, 120, 0, True]]
    assert evaluate('pad.getContext("2d").getImageData(180, 120, 1, 1).data[3]') == 255
    action('mouse_wheel', view=capture(), x='500', y='80', delta_x='-32', delta_y='96')
    deadline = time.monotonic() + 5
    while not evaluate('panel.scrollTop > 0 && events.some(e => e[0] === "wheel")'):
        assert time.monotonic() < deadline, evaluate('events')
    assert evaluate('events.filter(e => e[0] === "wheel")') == [['wheel', 500, 80, -32, 96, True]]
    assert evaluate('scrollY') == 0
''', timeout=120)


def test_AG_012_passive_observation_never_transfers_press_to_new_document(fixture_web: WebFixture) -> None:
    stack, _, _, _ = fixture_web
    stack.browser_probe(CANVAS + r'''
with Browser(config) as browser:
    gate = browser.session()
    drawing_page()
    view = gate.take_page_observation().viewport['view']
    action('mouse_down', view=view, x='80', y='90')
    assert evaluate('events.filter(e => e[0] === "mousedown")') == [['mousedown', 80, 90, 1, True]]
    browser.navigate('http://public.test/observation-controls')
    evaluate("""window.inputs=[]; for (const type of ['mouseup','keydown']) {
        addEventListener(type, e => inputs.push(e.type))
    } true""")
    page = gate.take_page_observation()
    assert page.viewport is None and page.png is None
    assert page.failure['data']['operation']['unresolved_input'] is True
    assert page.failure['data']['triage']['browser_use'] == 'unavailable'
    reject('mouse_up', view=view)
    reject('keypress', key='Tab')
    assert evaluate('inputs') == []
''', timeout=120)


def test_AG_012_BR_003_lost_release_reply_blocks_reuse_until_explicit_restart(fixture_web: WebFixture) -> None:
    stack, _, _, _ = fixture_web
    with stack.browser_run() as run, RecoveryServer(run) as server:
        initial = run.container
        stack.browser_probe(CANVAS + r'''
with Browser(config) as browser:
    gate = browser.session()
    drawing_page()
    view = capture()
    action('mouse_down', view=view, x='80', y='90')
    action('mouse_move_xy', view=view, x='160', y='90')

    inputs = []
    command = g._CDP.command
    def lose_release(cdp, method, params=None, *args, **kwargs):
        if method == 'Input.dispatchMouseEvent':
            inputs.append(params['type'])
            if params['type'] == 'mouseReleased':
                receive = cdp._receive
                def drop_reply(deadline):
                    reply = receive(deadline)
                    if reply.get('id') == cdp.sequence:
                        raise g.ControlUnavailable('Lost release acknowledgement')
                    return reply
                with patch.object(cdp, '_receive', drop_reply):
                    return command(cdp, method, params, *args, **kwargs)
        return command(cdp, method, params, *args, **kwargs)

    with patch.object(g._CDP, 'command', lose_release):
        lost = gate.request({'action': 'mouse_up', 'args': {'view': view}})
        assert lost['status'] == 'incomplete' and lost['data']['operation']['unresolved_input'], lost
        assert lost['data']['triage']['browser_use'] == 'unavailable'
        assert 'restart' in lost['data']['triage']['allowed_operations']
        assert 'recovery' not in lost['data']
        reject('mouse_up', view=view)
        reject('keypress', key='Tab')
        assert browser.generation == 1 and inputs == ['mouseReleased']
        assert evaluate('events.filter(e => e[0] === "mouseup")') == [['mouseup', 160, 90, 0, True]]
        restarted = gate.request({'action': 'restart', 'args': {}})
        assert restarted['data']['recovery']['kind'] == 'restarted' and browser.generation == 2
        assert restarted['data']['triage']['browser_use'] == 'ready'
        action('navigate', url='http://public.test/safe')
        reject('mouse_up', view=view)
        reject('mouse_move_xy', view=view, x='10', y='10')
        assert inputs == ['mouseReleased']
    action('mouse_move_xy', view=capture(), x='10', y='10')
''', *server.scout_options(), run=run, timeout=180)
        assert run.generation == 2 and run.container != initial
    assert run.container is None
