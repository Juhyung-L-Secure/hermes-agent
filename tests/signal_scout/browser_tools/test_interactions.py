import importlib

session = importlib.import_module('plugins.signal-scout.scout_runtime.browser.session')


def test_AE_001_incomplete_label_metadata_keeps_unambiguous_controls(boundary):
    gate = boundary.session
    del gate._execute, gate._snapshot
    frame = session._Frame(gate._selected, 'session', 7, 9, 'loader', None)
    gate._frames = lambda _: session._FrameScan({'root': frame})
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
    gate._accessibility = lambda _: {'root': nodes}
    snapshot = gate.dispatch({'action': 'snapshot', 'args': {}})
    assert snapshot['status'] == 'success'
    assert snapshot['data']['snapshot'].splitlines() == [
        '- radio "" [@s1]',
        '- checkbox "Alerts" [@s2]',
        '- label for checkbox @s2 [@s3]',
    ]
