from __future__ import annotations

import importlib
import json
import socket
from collections.abc import Callable
from pathlib import Path
from queue import Queue
from typing import TYPE_CHECKING

import httpx
import pytest

from tests.signal_scout.integration.test_completion_review import (
    ANSWER,
    FEE,
    GOAL,
    MODES,
    OPENING,
    SCREENSHOT,
    WHITE,
    approve,
    museum_result,
    navigate,
    observed,
    review_case,
)
from tests.signal_scout.integration.test_research_context_delivery import (
    assert_tool_pairs,
    content,
    native_research,
    research_texts,
)
from tests.signal_scout.reporting.test_reports import Console, settings, timeline
from tests.signal_scout.support.model import FakeSession

if TYPE_CHECKING:
    from scout_runtime.review_evidence import EvidenceRecord
    from tests.signal_scout.integration.test_research_context_delivery import PlanReply
    from tests.signal_scout.support.model import JsonObject


reporting = importlib.import_module('plugins.signal-scout.reporting')
REVISED = 'When does the exhibit open?\nOnly give the opening day.'
TASKS = [{'id': 'plan', 'content': 'Check the schedule.', 'status': 'in_progress'},
         {'id': 'day', 'content': 'Read the opening day.', 'status': 'pending', 'parent': 'plan'}]


class Stream:
    def __init__(self) -> None:
        self.events = []

    def listen(self, receive: Callable[[int, str], None]) -> None:
        self.change = receive

    def publish(self, **event: object) -> None:
        self.events.append(event)


@pytest.mark.parametrize('change_at', [3, 4], ids=['during-selection', 'during-image-review'])
def test_MI_039_MI_041_MI_044_replaced_goal_cannot_replay_an_earlier_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change_at: int
) -> None:
    stream = Stream()
    revised = 'Check the panel again and report its current color.'
    claim = 'The panel is white.'
    inspect = json.dumps({'verdict': 'inspect', 'id': 1, 'claim': claim})
    answers = iter([SCREENSHOT, claim, SCREENSHOT, claim])

    def plan(index: int, body: JsonObject) -> PlanReply:
        if body.get('tools'):
            return next(answers)
        if index == change_at:
            stream.change(1, revised)
            if change_at == 4:
                return 'malformed image verdict'
        # Even identical pixels in a new capture cannot substitute for the stale ID.
        return inspect

    with native_research(tmp_path, monkeypatch, plan, vision=True, browser_result=museum_result) as (
            research, _, wires, _, _, control):
        result = research.resolve('What color is the panel?', stream=stream)
        image_calls = [i for i, wire in enumerate(wires, 1) if not wire.get('tools') and WHITE in json.dumps(wire)]
        assert image_calls == ([4] if change_at == 4 else [])
        assert wires[change_at]['tools'] and revised in json.dumps(wires[change_at])
        assert result['scout_incomplete'] and result['final_response'] is not None
        assert 'Unverified draft.' in result['final_response'] and claim in result['final_response']
        assert isinstance(control.browser, FakeSession)
        assert control.browser.requests == [SCREENSHOT, SCREENSHOT]
        assert len(control.requests) == change_at + 3
        original, current = [review_case(wires[i], 'codex_responses') for i in (2, change_at + 2)]
        assert current['goal'] == revised
        assert [row['id'] for row in original['evidence'] if row.get('image_omitted')] == [1]
        assert [row['id'] for row in current['evidence'] if row.get('image_omitted')] == [2]


def test_RP_037_RP_041_live_native_tasks_include_clears_and_ignore_stale_revisions() -> None:
    from tools.todo_tool import TodoStore, todo_tool

    stream = Stream()
    store = TodoStore()
    with reporting.MissionReports(GOAL, settings(interval_seconds=900), Console(), stream=stream) as reports:
        complete = reports.callback('tool_complete')
        first = todo_tool(todos=TASKS, store=store)
        complete('one', 'todo_list', {}, first)
        complete('same', 'todo_list', {}, todo_tool(store=store))
        complete('unrelated', 'browser_scout', {}, {'todos': [], 'revision': 30})
        complete('partial', 'todo', {}, todo_tool(todos=TASKS[:1], store=store))
        complete('clear', 'todo_list', {}, todo_tool(todos=[], store=store))
        complete('stale', 'todo_list', {}, first)
        assert reports.finish('cancelled')
    assert stream.events == [{'revision': 1, 'tasks': TASKS}, {'revision': 2, 'tasks': TASKS[:1]},
                             {'revision': 3, 'tasks': []}, {'phase': 'cancelled'}]
    assert json.loads((reports.directory / 'report.json').read_text())['dashboard']['tasks'] == []


@pytest.mark.parametrize('mode', MODES)
def test_MI_039_MI_043_MI_044_RP_030_RP_038_change_during_review_discards_old_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """RP_043"""
    stream = Stream()

    def plan(index: int, _: object) -> PlanReply:
        if index == 4:
            stream.change(1, REVISED)
        return [navigate('details'), ('todo_list', {'todos': TASKS}), ANSWER, approve(1, 1),
                OPENING, approve(1, 1)][index - 1]

    with reporting.MissionReports(GOAL, settings(interval_seconds=900), Console(), stream=stream) as reports, \
            native_research(tmp_path, monkeypatch, plan, mode=mode, reports=reports,
                            browser_result=lambda _: observed(ANSWER), observe_page=lambda: None) as (
                                research, agent, wires, _, _, control):
        assert isinstance(control.browser, FakeSession)
        browser = control.browser
        result = research.resolve(GOAL, stream=stream)
        assert result['completed'] is True and result['final_response'] == OPENING
        assert reports.finish('completed', answer=result['final_response'])
        assert control.browser is browser and browser.requests == [navigate('details')]
        assert list(control.requests.values()) == ['research'] * 6
        original, current = [review_case(w, mode) for w in wires if not w.get('tools')]
        assert original['goal'] == GOAL and original['draft'] == ANSWER
        assert current['goal'] == REVISED and current['draft'] == OPENING and current['feedback'] == []
        assert current['tasks'] == original['tasks'] == agent._todo_store.snapshot() == {'revision': 1, 'todos': TASKS}
        assert current['evidence'] == original['evidence']
        assert content(wires[4], mode)[:len(content(wires[2], mode))] == content(wires[2], mode)
        assert wires[0]['tools'] == wires[4]['tools']
    assert [event for event in stream.events if 'tasks' not in event] == [
        {'phase': 'running'}, {'phase': 'reviewing'}, {'phase': 'running'}, {'applied': 1},
        {'phase': 'reviewing'}, {'phase': 'completed'}]
    doc = json.loads((reports.directory / 'report.json').read_text())
    assert doc['goal'] == GOAL and doc['effective_goal'] == REVISED and doc['findings'] == OPENING
    assert doc['dashboard']['completion_review'] == {'decisions': ['complete'], 'extra_rounds': 0, 'limit': 2}
    assert doc['dashboard']['operational_health']['model_calls'] == 6
    text = (reports.directory / 'report.md').read_text()
    assert GOAL in text and REVISED in text and OPENING in text and FEE not in text
    events = timeline(reports.directory)
    assert [(item['kind'], item['goal_revision']) for item in events if item['kind'].startswith('goal_')] == [
        ('goal_applied', 0), ('goal_queued', 1), ('goal_applied', 1)]
    assert [(row['review_round'], row['goal_revision'], row['decision'], row['applied'])
            for row in events if row['kind'] == 'review'] == [(1, 0, 'complete', False), (2, 1, 'complete', True)]
    replacement, = [row for row in events if row.get('proposed_revision') == 1]
    assert replacement['phase'] == 'research' and replacement['goal_revision'] == 0


def test_MI_041_MI_044_change_during_evidence_collection_spends_only_dispatched_reviews(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = Stream()

    def plan(index: int, _: JsonObject) -> PlanReply:
        return [navigate('details'), ('todo_list', {'todos': TASKS}), ANSWER, OPENING, approve(1, 1)][index - 1]

    with native_research(tmp_path, monkeypatch, plan, browser_result=lambda _: observed(ANSWER)) as (
            research, _, wires, _, _, control):
        control.policy['research_model_requests'] = 5
        snapshot = research.evidence.snapshot

        def collect(goal: str, draft: str) -> list[EvidenceRecord]:
            if goal == GOAL:
                stream.change(1, REVISED)
            return snapshot(goal, draft)

        monkeypatch.setattr(research.evidence, 'snapshot', collect)
        result = research.resolve(GOAL, stream=stream)
        assert result['completed'] and result['final_response'] == OPENING
        assert len(wires) == len(control.requests) == 5
        review, = [wire for wire in wires if not wire.get('tools')]
        assert review_case(review, 'codex_responses')['goal'] == REVISED


@pytest.mark.parametrize('mode', MODES)
def test_MI_038_MI_039_MI_044_native_batch_steer_survives_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    stream = Stream()
    boundaries = []

    def plan(index: int, _: object) -> PlanReply:
        if not boundaries:
            assert index <= 16
            return navigate(str(index))
        if index == boundaries[-1] + 1:
            return OPENING
        return approve(1, 1)

    def visit(proposal: JsonObject) -> JsonObject:
        if proposal == navigate('1'):
            stream.change(1, REVISED)
            stream.change(1, 'Duplicate delivery')
            stream.change(2, 'Cannot overtake the first change')
        return observed(ANSWER + ' archive observation ' * 1400)

    with native_research(tmp_path, monkeypatch, plan, mode=mode, browser_result=visit, threshold_tokens=52000,
                         on_compress=lambda _, index: boundaries.append(index)) as (
                             research, _, wires, _, summaries, control):
        result = research.resolve(GOAL, stream=stream)
        assert result['completed'] and result['final_response'] == OPENING
        assert boundaries and summaries and boundaries[-1] == len(wires) - 2
        assert content(wires[1], mode)[:len(content(wires[0], mode))] == content(wires[0], mode)
        assert list(control.requests.values()) == ['research'] * len(wires)
        assert stream.events == [{'phase': 'running'}, {'rejected': 2}, {'applied': 1}, {'phase': 'reviewing'}]
        for wire in wires[1:-1]:
            assert_tool_pairs(wire, mode)
            assert wire['tools'] == wires[0]['tools']
            users = '\n'.join(text for role, _, text in research_texts(wire, mode) if role == 'user')
            assert users.count(REVISED) == 1
            assert users.count(research.action_reference) == 1
            assert 'Duplicate delivery' not in users and 'Cannot overtake' not in users
        case = review_case(wires[-1], mode)
        assert case['goal'] == REVISED and case['draft'] == OPENING


@pytest.mark.parametrize('requests', [3, 5])
def test_MI_040_MI_041_MI_044_unread_change_uses_remaining_turn_and_correction_allowance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requests: int
) -> None:
    stream = Stream()
    more = json.dumps({'verdict': 'continue', 'gap': 'opening day', 'lead': 'other_source'})

    def plan(index: int, _: object) -> PlanReply:
        if index == 3:
            stream.change(1, REVISED)
        return [FEE, more, ANSWER, OPENING, more][index - 1]

    with native_research(tmp_path, monkeypatch, plan) as (research, _, wires, _, _, control):
        control.policy.update(research_model_requests=requests, max_review_rounds=1)
        result = research.resolve(GOAL, stream=stream)
        assert len(wires) == requests
        assert list(control.requests.values()) == ['research'] * requests
        assert result['final_response'] is not None
        assert result['scout_incomplete'] and FEE not in result['final_response']
        if requests == 3:
            assert 'No completed findings available.' in result['final_response']
            assert 'request allowance' in result['final_response']
            assert stream.events[-1] == {'rejected': 1}
        else:
            assert 'correction limit' in result['final_response'] and OPENING in result['final_response']
            assert stream.events[-2:] == [{'applied': 1}, {'phase': 'reviewing'}]
            turns = [row for row in result['messages'] if row['role'] == 'user' and REVISED in row['content']]
            assert len(turns) == 1
            case = review_case(wires[-1], 'codex_responses')
            assert case['goal'] == REVISED and case['feedback'] == []


@pytest.mark.parametrize('fault', ['cancel', 'out-of-requests', 'unconfirmed', 'later-failure'])
def test_MI_041_MI_044_failed_inference_never_replays_change_or_old_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    stream = Stream()

    def visit(_: object) -> JsonObject:
        if fault != 'later-failure':
            stream.change(1, REVISED)
        if fault == 'cancel':
            agent.interrupt(hard_cancel=True)
        return observed(OPENING)

    def plan(index: int, _: object) -> PlanReply:
        if index == 1 and fault == 'later-failure':
            stream.change(1, REVISED)
            return FEE
        if index == 1 or index == 2 and fault == 'later-failure':
            return navigate('opening')
        return httpx.Response(401, json={'error': {'message': 'Unauthorized', 'type': 'invalid_request_error'}})

    with native_research(tmp_path, monkeypatch, plan, browser_result=visit) as (research, agent, wires, _, _, control):
        if fault == 'out-of-requests':
            control.policy['research_model_requests'] = 1
        result = research.resolve(GOAL, stream=stream)
        assert result['final_response'] is not None
        assert result['scout_incomplete'] and 'No completed findings available.' in result['final_response']
        assert FEE not in result['final_response']
        assert len(wires) == {'cancel': 1, 'out-of-requests': 1, 'unconfirmed': 2, 'later-failure': 3}[fault]
        assert list(control.requests.values()) == ['research'] * len(wires)
        assert isinstance(control.browser, FakeSession)
        assert control.browser.requests == [navigate('opening')]
        assert stream.events == [{'phase': 'running'},
                                 {'applied': 1} if fault == 'later-failure' else {'rejected': 1}]
        if fault == 'out-of-requests':
            assert control.before_model_request('first-report') and control.before_model_request('second-report')


def test_MI_043_MI_044_RP_040_private_stream_accepts_only_framed_goals(
    caplog: pytest.LogCaptureFixture,
) -> None:
    control = importlib.import_module('plugins.signal-scout.missions.control')
    received = Queue()
    nonce = 'f' * 32
    connection, host = socket.socketpair()
    with connection, host, host.makefile('rb') as replies:
        host.settimeout(3)
        stream = control.ControlStream(connection, nonce)
        try:
            stream.listen(lambda revision, goal: received.put((revision, goal)))
            assert json.loads(replies.readline()) == {'hello': nonce}
            host.sendall(b'{"change":1,"goal":"   "}\n')
            assert json.loads(replies.readline()) == {'rejected': 1}
            host.sendall(b'{"change":1,')
            host.sendall('"goal":"雪"}\n'.encode())
            assert received.get(timeout=3) == (1, '雪')
            host.sendall(b'{"change":2,"goal":"private","token":"not allowed"}\n')
            assert replies.readline() == b''
            assert received.empty()
        finally:
            stream.close()
    assert nonce not in caplog.text and 'private' not in caplog.text


@pytest.mark.parametrize('latest', [TASKS[:1], []], ids=['partial', 'clear'])
def test_RP_041_busy_stream_keeps_latest_tasks_and_ordered_controls(latest: list[dict[str, str]]) -> None:
    control = importlib.import_module('plugins.signal-scout.missions.control')
    received = Queue()
    connection, host = socket.socketpair()
    with connection, host, host.makefile('rb') as replies:
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        host.settimeout(3)
        stream = control.ControlStream(connection, 'a' * 32)
        try:
            stream.listen(lambda revision, goal: received.put((revision, goal)))
            assert json.loads(replies.readline()) == {'hello': 'a' * 32}
            first = [{'id': str(i), 'status': 'pending', 'content': '雪' * 4000} for i in range(12)]
            stream.publish(revision=1, tasks=first)
            # The first frame exceeds the socket buffer, so the writer stays busy until we drain it.
            assert replies.peek(1)
            stream.publish(phase='running')
            host.sendall(b'{"change":1,"goal":"Look up the schedule."}\n')
            assert received.get(timeout=3) == (1, 'Look up the schedule.')
            for revision in range(2, 34):
                stream.publish(revision=revision, tasks=TASKS)
            stream.publish(applied=1)
            stream.publish(revision=34, tasks=latest)
            stream.publish(phase='reviewing')
            assert json.loads(replies.readline()) == {'revision': 1, 'tasks': first}
            assert [json.loads(replies.readline()) for _ in range(4)] == [
                {'phase': 'running'}, {'applied': 1}, {'revision': 34, 'tasks': latest}, {'phase': 'reviewing'}]
            host.sendall(b'{"change":2,"goal":"Check the opening day."}\n')
            assert received.get(timeout=3) == (2, 'Check the opening day.')
        finally:
            stream.close()


def test_RP_039_RP_041_unread_stream_does_not_block_saved_report_or_delivery() -> None:
    from tools.todo_tool import TodoStore, todo_tool

    control = importlib.import_module('plugins.signal-scout.missions.control')
    delivered = []

    class Delivery:
        def offer(self, text: str, outcome: str) -> None:
            delivered.append((text, outcome, (reports.directory / 'report.md').read_text()))

        def close(self, deadline: float) -> None:
            return None

    connection, host = socket.socketpair()
    with connection, host:
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        stream = control.ControlStream(connection, 'a' * 32)
        try:
            tasks = [{'id': str(i), 'status': 'pending', 'content': '雪' * 4000} for i in range(12)]
            with reporting.MissionReports(GOAL, settings(interval_seconds=900), Console(), stream=stream,
                                          delivery=Delivery()) as reports:
                complete = reports.callback('tool_complete')
                complete('write', 'todo_list', {}, todo_tool(todos=tasks, store=TodoStore()))
                assert reports.finish('cancelled')
        finally:
            stream.close()
    text, outcome, saved = delivered[0]
    assert text == saved and outcome == 'cancelled' and 'Operator cancellation.' in text
    assert json.loads((reports.directory / 'report.json').read_text())['dashboard']['tasks'] == tasks
