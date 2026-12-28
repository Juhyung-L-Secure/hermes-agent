r"""Check Scout's visual interactions on a local graphics editor.

From a named worker with freshly built images, run the offline check first.

    export HERMES_PYTHON="$PWD/.venv/bin/python"
    test_file=tests/signal_scout/browser_tools/test_visual_benchmark.py
    "$HERMES_PYTHON" docker/signal-scout/worker_env.py test "$test_file" -j 1 --file-retries 0

The live run spends the worker's model quota. Its XML records browser actions,
scores, review decisions, and the mission ID for the saved report.

    receipt="$(mktemp -d)/visual.xml"
    "$HERMES_PYTHON" docker/signal-scout/worker_env.py test "$test_file" -j 1 --file-retries 0 \
        --file-timeout 900 -- -m live --junitxml="$receipt"
    cat "$receipt"
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

from tests.signal_scout.support.browser import BASE, SETUP
from tests.signal_scout.support.browser_policy import settings
from tests.signal_scout.support.mission import CLI

if TYPE_CHECKING:
    from tests.signal_scout.support.browser import WebFixture
    from tests.signal_scout.support.stack import ScoutStack


GOAL = ('At http://public.test/visual, draw a line from the blue dot to the orange dot, '
        'move the purple tile into the outlined area, and make the landscape image black and white. '
        'Verify and report each result.')
FINISHED = {'drawing': True, 'tile': True, 'grayscale': True}


def scores(stack: ScoutStack) -> dict[str, bool]:
    return json.loads(stack.exec_proxy(f"""
        from pathlib import Path
        path = Path('{BASE}/visual.json')
        print(path.read_text() if path.exists() else 'null')
    """))


def test_AG_011_visual_editor_scores_real_browser_changes(fixture_web: WebFixture) -> None:
    stack, _, _, _ = fixture_web
    stack.browser_probe(SETUP + r'''
with Browser(config) as browser:
    gate = browser.session()
    def drag(canvas, start, end):
        view = successful(gate, 'screenshot')['viewport']
        left, top, width, height = browser.command('eval', f"""(() => {{
            const r = document.getElementById('{canvas}').getBoundingClientRect();
            return [r.left / innerWidth, r.top / innerHeight, r.width / innerWidth, r.height / innerHeight];
        }})()""")['result']
        def point(x, y):
            return str(round((left + x * width) * view['width'])), str(round((top + y * height) * view['height']))
        x, y = point(*start)
        to_x, to_y = point(*end)
        successful(gate, 'mouse_drag_xy', {
            'view': view['view'], 'x': x, 'y': y, 'to_x': to_x, 'to_y': to_y})

    initial = successful(gate, 'navigate', {'url': 'http://public.test/visual'})
    wait_ready(browser)
    blue, orange = (0.2, 0.7), (0.8, 0.3)
    drag('drawing', orange, blue)
    assert browser.command('eval', 'Array.from(document.querySelectorAll("output"), e => e.textContent)')['result'] == [
        'Line missed the blue-to-orange connection.', 'Purple tile is outside the outline.', 'Landscape is in color.']
    drag('drawing', blue, orange)
    drag('tile', (0.25, 0.5), (0.75, 0.5))
    successful(gate, 'click', {'ref': reference(initial['snapshot'], 'Black and white')})
    edited = successful(gate, 'snapshot')['snapshot']
    assert 'Line connects blue to orange.' in edited
    assert 'Purple tile is inside the outline.' in edited
    assert 'Landscape is black and white.' in edited
    browser.command('eval', 'window.fixtureReady = false; window.visualSaved.then(ok => window.fixtureReady = ok); true')
    wait_ready(browser)
''', timeout=150)
    assert scores(stack) == FINISHED


@pytest.mark.live
def test_scout_chooses_visual_actions_and_finishes_the_editor(
    fixture_web: WebFixture, tmp_path: Path, record_testsuite_property: Callable[[str, object], None]
) -> None:
    stack, _, _, _ = fixture_web
    stack.exec_proxy(f"from pathlib import Path; Path('{BASE}/visual.json').unlink(missing_ok=True)")
    config = settings.load_settings(stack.browser_config_path)
    policy = config['scout_mission']
    for key, limit in [('research_model_requests', 24), ('research_seconds', 300), ('finalization_seconds', 60)]:
        policy[key] = min(policy[key], limit)
    path = tmp_path / 'visual.yaml'
    path.write_text(yaml.safe_dump(config))
    command = [sys.executable, str(CLI), '--no-discord', '--config', str(path)]
    for file in stack.browser_compose_files:
        command.extend(['--compose-file', str(file)])
    run = subprocess.run([*command, GOAL], capture_output=True, text=True)
    actions = re.findall(r'^Scout browser result (\w+) (\w+)\.', run.stderr, re.MULTILINE)
    reviews = re.findall(r'^Scout completion review (\w+)\.', run.stderr, re.MULTILINE)
    reports = re.findall(r'^Scout reports .*/missions/([0-9a-f]{32})$', run.stderr, re.MULTILINE)
    result = scores(stack)
    evidence = {'exit': run.returncode, 'actions': actions, 'reviews': reviews, 'missions': reports,
                'answered': bool(run.stdout.strip()), 'scores': result}
    record_testsuite_property('visual', json.dumps(evidence))
    assert result == FINISHED, evidence
    assert any(action in {'mouse_drag_xy', 'mouse_move_xy'} and status == 'success'
               for action, status in actions), evidence
    assert evidence['exit'] == 0 and reviews[-1:] == ['complete'] and evidence['answered'], evidence
