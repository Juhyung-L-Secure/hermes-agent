from __future__ import annotations

import importlib
import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tests.signal_scout.support.unit_browser import BrowserBoundary

session = importlib.import_module('plugins.signal-scout.scout_runtime.browser.session')


def test_AE_001_incomplete_label_metadata_keeps_unambiguous_controls(boundary: BrowserBoundary) -> None:
    gate = boundary.session
    del gate._execute, gate._snapshot
    frame = session._Frame(gate._selected, 'session', 7, 9, 'loader', None)
    setattr(gate, '_frames', lambda _: session._FrameScan({'root': frame}))
    nodes = [
        {'nodeId': '1', 'frameId': 'root', 'backendDOMNodeId': 11, 'role': {'value': 'radio'}},
        {'nodeId': '2', 'frameId': 'root', 'backendDOMNodeId': 12, 'role': {'value': 'checkbox'},
         'name': {'value': 'Alerts', 'sources': [
             {'nativeSource': 'labelfor'},
             {'nativeSource': 'labelfor', 'nativeSourceValue': {}},
             {'nativeSource': 'labelfor', 'nativeSourceValue': {'relatedNodes': [{}, {'backendDOMNodeId': 0}]}},
             {'nativeSource': 'labelfor', 'nativeSourceValue': {'relatedNodes': [{'backendDOMNodeId': 14}]}},
         ]}},
    ]
    setattr(gate, '_accessibility', lambda _: {'root': nodes})
    snapshot = gate.dispatch({'action': 'snapshot', 'args': {}})
    assert snapshot['status'] == 'success'
    assert snapshot['data']['snapshot'].splitlines() == [
        '- radio "" [@s1]',
        '- checkbox "Alerts" [@s2]',
        '- label for checkbox @s2 [@s3]',
    ]


def test_AE_001_checked_state_changes_reach_review_without_rebinding(boundary: BrowserBoundary) -> None:
    review = importlib.import_module('plugins.signal-scout.scout_runtime.review')
    evidence = importlib.import_module('plugins.signal-scout.scout_runtime.review_evidence').Evidence()
    gate = boundary.session
    del gate._execute, gate._snapshot
    frame = session._Frame(gate._selected, 'session', 7, 9, 'loader', None)
    setattr(gate, '_frames', lambda _: session._FrameScan({'root': frame}))
    node = {'nodeId': '1', 'frameId': 'root', 'backendDOMNodeId': 11,
            'role': {'value': 'checkbox'}, 'name': {'value': 'Updates'}}
    setattr(gate, '_accessibility', lambda _: {'root': [node]})
    request = {'action': 'snapshot', 'args': {}}
    for state in ('mixed', 'true', 'false'):
        node['properties'] = [{'name': 'checked', 'value': {'type': 'tristate', 'value': state}}]
        evidence.action(state, 'snapshot', {}, gate.dispatch(request))
    goal, draft = 'Check the updates setting.', 'Updates are off.'
    case = review.ReviewCase(goal, draft, {}, evidence.snapshot(goal, draft))
    packet = json.loads(review.messages(case)[-1]['content'])
    assert [record['observed'] for record in packet['evidence']] == [
        '- checkbox "Updates" checked=mixed [@s1]',
        '- checkbox "Updates" checked=true [@s1]',
        '- checkbox "Updates" checked=false [@s1]',
    ]
    for properties in (None, [{'name': 'checked'}], [{'name': 'checked', 'value': {'value': 'unknown'}}]):
        node['properties'] = properties
        assert gate.dispatch(request)['data']['snapshot'] == '- checkbox "Updates" [@s1]'
