from __future__ import annotations

import importlib
import json
from typing import TYPE_CHECKING

import pytest

from tests.signal_scout.browser_tools import test_fresh_tab
from tests.signal_scout.browser_tools.test_idle_crash import monitoring
from tests.signal_scout.reporting.test_reports import Console, settings, timeline

if TYPE_CHECKING:
    from tests.signal_scout.browser_tools.test_fresh_tab import OwnedRenderer

renderer = test_fresh_tab.renderer
owned = test_fresh_tab.owned


def test_RP_034_RP_043_idle_recovery_survives_without_another_request(
    owned: OwnedRenderer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reporting = importlib.import_module('plugins.signal-scout.reporting')
    evidence = importlib.import_module('plugins.signal-scout.scout_runtime.review_evidence')
    gate, chrome, _ = owned
    with reporting.MissionReports('Rice.', settings(interval_seconds=900), Console()) as reports:
        with monitoring(gate, monkeypatch, evidence=evidence.Evidence(reports=reports)) as (state, stream, _):
            stream.crash()
            stream.drain()
            assert state.failures == 0
            chrome.missing = [test_fresh_tab.ROOT]
            stream.crash()
            stream.crash()
            stream.drain()
            assert gate._selected == 'fresh' and state.failures == 1
        assert reports.finish('cancelled')
    dashboard = json.loads((reports.directory / 'report.json').read_text())['dashboard']
    assert dashboard['operational_health'] == {
        'state': 'Cancelled', 'model_calls': 0, 'technical_errors': 1, 'retries': 0}
    start, incident, end = timeline(reports.directory)
    assert start['kind'] == 'goal_applied' and end['kind'] == 'end' and end['dropped'] == 0
    assert (incident['kind'], incident['failure'], incident['recovery']) == ('idle_crash', 'renderer_crash', 'fresh_tab')
    assert 'owned-page' not in json.dumps(incident)
