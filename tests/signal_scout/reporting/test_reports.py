from __future__ import annotations

import importlib
import json
import time
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
import yaml

if TYPE_CHECKING:
    from signal_scout.reporting import MissionReports

    from tests.signal_scout.support.model import JsonObject


ROOT = Path(__file__).resolve().parents[3]


class Console:
    def __init__(self) -> None:
        self.messages = []

    def progress(self, message: str, *args: object) -> None:
        self.messages.append(message % args if args else message)

    def tool_start(self, *args: object) -> None:
        pass

    def tool_complete(self, *args: object) -> None:
        pass


@pytest.fixture
def reporting(native_plugin: ModuleType) -> ModuleType:
    from hermes_cli.plugins import get_plugin_manager

    plugin = get_plugin_manager()._plugins['signal-scout'].module
    assert plugin is not None
    return plugin.reporting


def settings(**changes: object) -> JsonObject:
    return {'interval_seconds': 0.04, 'page_timeout_seconds': 0.01,
            'shutdown_timeout_seconds': 1, **changes}


def wait_document(path: Path) -> JsonObject:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if path.exists():
            return json.loads(path.read_text())
        time.sleep(0.005)
    pytest.fail('Expected report not published: ' + str(path))


def wait_dashboard(
    reports: MissionReports, predicate: Callable[[JsonObject], bool], *, after: str = ''
) -> tuple[str, JsonObject]:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        for path in sorted((reports.directory / 'periodic').glob('*.json')):
            if path.name > after:
                value = json.loads(path.read_text())
                if predicate(value):
                    return path.name, value
        time.sleep(0.005)
    pytest.fail('No dashboard matched expected observed state.')


def test_RP_034_native_attempt_hooks_count_retry_once_and_ignore_unadmitted(reporting: ModuleType) -> None:
    from hermes_cli.lifecycle import invoke_hook
    from hermes_cli.middleware import run_llm_execution_middleware
    from hermes_cli.plugins import get_plugin_manager

    plugin = get_plugin_manager()._plugins['signal-scout'].module
    assert plugin is not None
    model = plugin.model_requests
    agent = SimpleNamespace(session_id='report-native', interrupt=lambda **_: None)
    console = Console()
    actual = []
    request = {'messages': [{'role': 'user', 'content': 'Research rice.'}]}
    def send(value: JsonObject) -> str:
        actual.append(value)
        if len(actual) == 1:
            raise ValueError('Controlled provider failure.')
        return 'Research response.'
    with reporting.MissionReports('Research rice.', settings(interval_seconds=30), console) as reports:
        with model.bind_model_requests(agent, max_attempts=3, reports=reports):
            with pytest.raises(ValueError, match='Controlled provider failure'):
                run_llm_execution_middleware(request, send, session_id=agent.session_id, api_request_id='request')
            invoke_hook('api_request_error', session_id=agent.session_id, api_request_id='request', retryable=True)
            assert run_llm_execution_middleware(request, send,
                session_id=agent.session_id, api_request_id='request') == 'Research response.'
            invoke_hook('post_api_request', session_id=agent.session_id, api_request_id='request',
                        usage={'total_tokens': 17, 'cache_read_tokens': 10})
            invoke_hook('post_api_request', session_id='foreign', api_request_id='request', usage={'total_tokens': 1000})
        with model.bind_model_requests(agent, max_attempts=3, reports=reports, prepare=lambda *_a, **_k: None):
            assert run_llm_execution_middleware(request, send,
                session_id=agent.session_id, api_request_id='denied') is None
            invoke_hook('api_request_error', session_id=agent.session_id, api_request_id='denied', retryable=False)
        assert reports.finish('completed', answer='Rice grows in wet fields.')
    value = json.loads((reports.directory / 'report.json').read_text())
    assert actual == [request, request]
    assert value['dashboard']['operational_health'] == {
        'state': 'Completed', 'model_calls': 2, 'technical_errors': 1, 'retries': 1}
    assert value['dashboard']['token_usage']['mission'] == {'reported_tokens': 17, 'status': 'partial'}


@pytest.mark.parametrize(('usage', 'counters', 'tokens', 'status'), [
    ({'total_tokens': 37}, {'total_tokens': 37}, 37, 'reported'),
    ({'input_tokens': 23}, {'input_tokens': 23}, 23, 'partial'),
    ({'output_tokens': 14}, {'output_tokens': 14}, 14, 'partial'),
    ({'input_tokens': 23, 'output_tokens': 14, 'input_tokens_details': {'cached_tokens': 7}},
     {'input_tokens': 23, 'output_tokens': 14, 'cached_input_tokens': 7, 'total_tokens': 37}, 37, 'reported'),
    ({'total_tokens': 0}, {'total_tokens': 0}, 0, 'reported'),
    ({'total_tokens': -1, 'input_tokens': True}, {}, None, 'unavailable'),
])
def test_RP_034_RP_043_provider_counters_survive_native_normalization(
    reporting: ModuleType, usage: JsonObject, counters: dict[str, int], tokens: int | None, status: str,
) -> None:
    from agent.api_request_hooks import ApiRequestHooksMixin
    from hermes_cli.lifecycle import invoke_hook
    from hermes_cli.middleware import run_llm_execution_middleware
    from hermes_cli.plugins import get_plugin_manager

    plugin = get_plugin_manager()._plugins['signal-scout'].module
    assert plugin is not None

    class Agent(ApiRequestHooksMixin):
        session_id = 'report-native'
        provider = 'openai-codex'
        api_mode = 'codex_responses'

    agent = Agent()
    response = SimpleNamespace(usage={**usage, 'debug': 'private-usage'})
    identity = {'session_id': agent.session_id, 'api_request_id': 'request'}
    with reporting.MissionReports('Research rice.', settings(interval_seconds=30), Console()) as reports:
        with plugin.model_requests.bind_model_requests(agent, max_attempts=3, reports=reports):
            received = run_llm_execution_middleware({'messages': []}, lambda _: response, **identity)
            normalized = agent._usage_summary_for_api_request_hook(received)
            invoke_hook('post_api_request', **identity, usage=normalized)
        assert reports.finish('completed', answer='Rice grows in wet fields.')
    saved = (reports.directory / 'report.json').read_text()
    measured = json.loads(saved)['dashboard']['token_usage']
    assert measured['mission'] == measured['interval'] == {'reported_tokens': tokens, 'status': status}
    row, = [item for item in timeline(reports.directory) if item['kind'] == 'response']
    assert {key: value for key, value in row.items() if key.endswith('_tokens')} == counters
    assert 'private-usage' not in saved + json.dumps(row)


def test_RP_034_RP_043_auxiliary_compression_is_bound_to_the_mission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent import context_compressor
    from agent.auxiliary_hooks import run_with_aux_hooks
    from hermes_cli.lifecycle import invoke_hook
    from hermes_cli.plugins import get_plugin_manager
    from tests.signal_scout.integration.test_research_context_delivery import native_research

    def plan(index: int, _: JsonObject) -> JsonObject | str:
        if summaries or index > 10:
            return 'Finished.'
        return {'action': 'snapshot', 'args': {}}

    with native_research(tmp_path, monkeypatch, plan, threshold_tokens=24000) as (
            research, agent, _, _, summaries, _):
        plugin = get_plugin_manager()._plugins['signal-scout'].module
        assert plugin is not None
        summarize = context_compressor.call_llm

        def compress(**kwargs: object) -> object:
            response = summarize(**kwargs)
            if len(summaries) != 1:
                return response
            response.usage = {'prompt_tokens': 23, 'completion_tokens': 14, 'private': 'private-counter'}
            return run_with_aux_hooks(
                lambda: response, aux_task=str(kwargs['task']), metadata={'api_request_id': 'aux-summary'},
                client=None, kwargs={}, provider=agent.provider, model=agent.model, api_mode=agent.api_mode)

        monkeypatch.setattr(context_compressor, 'call_llm', compress)
        with plugin.reporting.MissionReports('Rice.', settings(interval_seconds=900), Console()) as reports, reports.bind(agent):
            result = research.turn('Rice.')
            assert result['completed'] and summaries
            for session, task in [('foreign', 'compression'), ('', 'compression'), (agent.session_id, 'title_generation')]:
                identity = dict(session_id=session, aux_task=task, api_request_id='foreign', retry_count=0)
                invoke_hook('pre_auxiliary_call', **identity)
                invoke_hook('post_auxiliary_call', **identity, outcome='success', usage={'prompt_tokens': 999, 'output_tokens': 1})
            assert reports.finish('completed', answer=result['final_response'])
    events = timeline(reports.directory)
    rows = [row for row in events if row['kind'] == 'response']
    assert [row['total_tokens'] for row in rows if row['phase'] == 'compression'] == [37]
    saved = (reports.directory / 'report.json').read_text()
    dashboard = json.loads(saved)['dashboard']
    assert dashboard['operational_health']['model_calls'] == 1
    assert dashboard['token_usage']['mission'] == {'reported_tokens': 37, 'status': 'reported'}
    assert 'private-counter' not in saved + json.dumps(events)


def test_RP_034_RP_043_compression_ignores_synthetic_zeroes(reporting: ModuleType) -> None:
    from hermes_cli.lifecycle import invoke_hook

    agent = SimpleNamespace(session_id='report-native')
    with reporting.MissionReports('Rice.', settings(interval_seconds=900), Console()) as reports, reports.bind(agent):
        for index, tokens in enumerate([0, 23]):
            identity = dict(session_id=agent.session_id, aux_task='compression',
                            api_request_id=f'aux-summary-{index}', retry_count=0)
            invoke_hook('pre_auxiliary_call', **identity)
            invoke_hook('post_auxiliary_call', **identity, outcome='success',
                        usage={'prompt_tokens': tokens, 'output_tokens': 0, 'cache_read_tokens': 0, 'total_tokens': tokens})
        assert reports.finish('completed')
    rows = [row for row in timeline(reports.directory) if row['kind'] == 'response']
    assert [{k: v for k, v in row.items() if k.endswith('_tokens')} for row in rows] == [{}, {'input_tokens': 23}]
    usage = json.loads((reports.directory / 'report.json').read_text())['dashboard']['token_usage']
    assert usage['mission'] == usage['interval'] == {'reported_tokens': 23, 'status': 'partial'}


def test_RP_033_RP_034_periodic_intervals_pending_usage_and_terminal_order(reporting: ModuleType) -> None:
    console = Console()
    with reporting.MissionReports('Rice research.', settings(), console) as reports:
        reports.watch_page(lambda _: {'url': 'https://actual.test/rice', 'state': 'current', 'observed_at': 'observed'})
        reports.model(('session', 'one', 1), 'started')
        reports.model(('session', 'one', 1), 'completed', {'total_tokens': 10})
        first_name, first = wait_dashboard(reports, lambda value: value['token_usage']['interval']['reported_tokens'] == 10)
        reports.model(('session', 'two', 1), 'started')
        second_name, second = wait_dashboard(reports, lambda value: value['operational_health']['model_calls'] == 2,
                                            after=first_name)
        third_name, third = wait_dashboard(reports, lambda value: value['operational_health']['model_calls'] == 2,
                                          after=second_name)
        assert first['token_usage']['interval'] == {'reported_tokens': 10, 'status': 'reported'}
        assert second['token_usage']['interval'] == third['token_usage']['interval'] == {
            'reported_tokens': None, 'status': 'unavailable'}
        reports.model(('session', 'two', 1), 'completed', {'total_tokens': 25})
        _, fourth = wait_dashboard(reports, lambda value: value['token_usage']['interval']['reported_tokens'] == 25,
                                  after=third_name)
        assert fourth['token_usage']['interval'] == {'reported_tokens': 25, 'status': 'reported'}
        assert fourth['token_usage']['mission'] == {'reported_tokens': 35, 'status': 'reported'}
        assert reports.finish('completed', answer='Rice research complete.')
        before = sorted(path.name for path in (reports.directory / 'periodic').iterdir())
        assert reports.observe(reporting._Blocker('researcher', 'late', 'Should not appear.')) is False
        time.sleep(0.06)
        assert sorted(path.name for path in (reports.directory / 'periodic').iterdir()) == before
    assert set(first) == {'current_page', 'operational_health', 'token_usage', 'blockers', 'tasks'}
    assert first['current_page']['url'] == 'https://actual.test/rice'
    text = (reports.directory / 'periodic' / first_name.replace('.json', '.md')).read_text()
    assert [line for line in text.splitlines() if line and not line.startswith(' ')] == [
        'Current page: https://actual.test/rice (current, observed observed)',
        'Operational health:', 'Token usage:', 'Blockers:', 'Task list']
    assert json.loads((reports.directory / 'report.json').read_text())['dashboard']['operational_health']['model_calls'] == 2


@pytest.mark.parametrize('outcome', ['completed', 'cancelled', 'failed'])
@pytest.mark.parametrize('tool_name', ['todo_list', 'todo'])
def test_RP_037_preserves_the_accepted_native_list_in_both_reports(
    reporting: ModuleType, outcome: str, tool_name: str
) -> None:
    from tools.todo_tool import TodoStore, todo_tool

    tasks = [
        {'id': 'search', 'content': 'Find sources.', 'status': 'completed'},
        {'id': 'read', 'content': 'Read the second source.', 'status': 'in_progress'},
        {'id': 'compare', 'content': 'Compare explanations.', 'status': 'pending'},
        {'id': 'visit', 'content': 'Visit the archive.\nLogin required.', 'status': 'cancelled'},
    ]
    store = TodoStore()
    with reporting.MissionReports('Research rice.', settings(), Console()) as reports:
        complete = reports.callback('tool_complete')
        complete('write', tool_name, {'todos': tasks}, todo_tool(todos=tasks, store=store))
        first_name, first = wait_dashboard(reports, lambda value: value.get('tasks') == tasks)
        complete('read', tool_name, {}, todo_tool(store=store))
        complete('invalid', tool_name, {'todos': 'invalid'}, todo_tool(todos=cast('list[JsonObject]', 'invalid'), store=store))
        unrelated = todo_tool(todos=[], store=TodoStore())
        complete('unrelated', 'browser_scout', {'action': 'snapshot'}, unrelated)
        reports.model(('session', 'after-updates', 1), 'started')
        _, second = wait_dashboard(reports, lambda value: value['operational_health']['model_calls'] == 1,
                                   after=first_name)
        assert first['tasks'] == second['tasks'] == tasks

        expected = tasks
        if outcome == 'completed':
            complete('clear', tool_name, {'todos': []}, todo_tool(todos=[], store=store))
            newer_name, _ = wait_dashboard(reports, lambda value: value.get('tasks') == [], after=first_name)
            expected = []
        assert reports.finish(outcome)

    dashboard_text = (reports.directory / 'periodic' / first_name).with_suffix('.md').read_text()
    assert '  [cancelled] Visit the archive.\n  Login required.' in dashboard_text
    result = json.loads((reports.directory / 'report.json').read_text())
    assert result['outcome'] == outcome
    assert result['dashboard']['tasks'] == expected
    final_text = (reports.directory / 'report.md').read_text()
    if expected:
        assert all(f"  [{task['status']}] {task['content'].splitlines()[0]}" in final_text for task in tasks)
    else:
        assert 'Task list\n  No tasks' in final_text
        assert 'Task list\n  No tasks' in (reports.directory / 'periodic' / newer_name).with_suffix('.md').read_text()


def test_RP_035_registered_blocker_tool_separates_runtime_and_researcher(reporting: ModuleType) -> None:
    from tools.calls import handle_function_call

    def call(args: JsonObject, session: str = 'blockers') -> JsonObject:
        return json.loads(handle_function_call('scout_report_blocker', args, session_id=session,
            enabled_tools=['scout_report_blocker'], enabled_toolsets=['signal_scout_reporting']))
    with reporting.MissionReports('Rice.', settings(interval_seconds=30), Console()) as reports:
        with reports.bind(SimpleNamespace(session_id='blockers')):
            assert call({'operation': 'set', 'key': 'login', 'message': 'Login required.'})['status'] == 'success'
            assert call({'operation': 'set', 'key': 'login', 'message': 'Editor login required.'})['status'] == 'success'
            assert call({'operation': 'set', 'key': 'wrong', 'message': 'Foreign.'}, 'foreign')['status'] == 'rejected'
            assert call({'operation': 'set', 'key': 'bad', 'message': ''})['status'] == 'rejected'
            reports.callback('tool_complete')('broken', 'browser_scout', {'action': 'snapshot'}, json.dumps({
                'status': 'incomplete', 'reason': 'Browser control unavailable.',
                'data': {'triage': {'browser_use': 'blocked', 'operational_failure': True}}}))
            assert call({'operation': 'clear', 'key': 'browser'})['status'] == 'success'
            assert call({'operation': 'clear', 'key': 'login'})['status'] == 'success'
            reports.finish('incomplete', 'Browser control unavailable.')
            assert call({'operation': 'set', 'key': 'late', 'message': 'Late.'})['status'] == 'rejected'
    assert call({'operation': 'clear', 'key': 'login'})['status'] == 'rejected'
    saved = json.loads((reports.directory / 'report.json').read_text())
    assert saved['dashboard']['blockers'] == [{'origin': 'runtime', 'id': 'browser', 'message': 'Browser control unavailable.'}]
    assert saved['dashboard']['operational_health']['technical_errors'] == 1


def test_RP_033_RP_035_multiline_blocker_stays_inside_dashboard_section(reporting: ModuleType) -> None:
    with reporting.MissionReports('Rice.', settings(), Console()) as reports:
        reports.observe(reporting._Blocker('researcher', 'login', 'Login required.\nUnexpected heading:\nDetails.'))
        wait_document(reports.directory / 'periodic/000001.json')
        reports.finish('completed', answer='Known findings.')
    text = (reports.directory / 'periodic/000001.md').read_text()
    assert '  researcher: Login required.\n  Unexpected heading:\n  Details.' in text
    assert [line for line in text.splitlines() if line and not line.startswith(' ')] == [
        'Current page: Unavailable', 'Operational health:', 'Token usage:', 'Blockers:', 'Task list']


@pytest.mark.parametrize('args', [None, [], {'operation': [], 'key': 'bad'},
    {'operation': 'set', 'key': 'bad', 'message': 7}, {'operation': 'clear', 'key': 'bad', 'message': 'Extra.'}])
def test_RP_035_malformed_blocker_payload_rejected_without_exception(
    reporting: ModuleType, args: JsonObject | list[object] | None
) -> None:
    assert json.loads(reporting._blocker(args)) == {'status': 'rejected',
        'reason': 'Expected set with key and message, or clear with key.'}


def test_MI_033_unavailable_feedback_and_multimodal_browser_result(
    reporting: ModuleType, native_plugin: ModuleType
) -> None:
    from tests.signal_scout.support.model import FakeSession, dispatch_result

    stream = StringIO()
    console = importlib.import_module('plugins.signal-scout.missions.console').MissionConsole({}, stream=stream)
    screenshot = {'action': 'screenshot', 'args': {}}
    session = FakeSession({'status': 'success', 'reason': None, 'execution_started': False,
                           'data': {'screenshot': {'mime_type': 'image/png', 'bytes': b'private image'}}})
    malformed = [None, '{"status":"success"', '{"status":"success"}\n\nstray text', {'_multimodal': True}]
    with reporting.MissionReports('Rice.', settings(interval_seconds=30), console) as reports, \
            native_plugin.bind_browser(session, action_reference=native_plugin.load_action_reference(), on_fatal=pytest.fail):
        complete = reports.callback('tool_complete')
        for index, result in enumerate(malformed):
            complete(str(index), 'browser_scout', screenshot, result)
        complete('image', 'browser_scout', screenshot, dispatch_result(screenshot))
        assert reports.finish('completed')
    assert [line.rstrip() for line in stream.getvalue().splitlines() if line.startswith('Scout browser result')] == (
        ['Scout browser result unavailable.'] * len(malformed) + ['Scout browser result screenshot success.'])
    assert 'data:image/' not in stream.getvalue() + (reports.directory / 'report.json').read_text()


@pytest.mark.parametrize('tool_name, args, result', [
    ('skills_list', {}, {'success': True, 'skills': [{'name': 'private-guide'}]}),
    ('skill_view', {'name': 'private-guide'}, {'success': True, 'content': 'private-guide instructions'}),
])
def test_MI_033_MI_045_skill_lookups_are_not_browser_results(
    reporting: ModuleType, tool_name: str, args: JsonObject, result: JsonObject
) -> None:
    stream = StringIO()
    console = importlib.import_module('plugins.signal-scout.missions.console').MissionConsole({}, stream=stream)
    with reporting.MissionReports('Rice.', settings(interval_seconds=30), console) as reports:
        reports.callback('tool_start')('lookup', tool_name, args)
        started = stream.getvalue()
        assert tool_name in started
        reports.callback('tool_complete')('lookup', tool_name, args, json.dumps(result))
        assert stream.getvalue() == started
        assert reports.finish('completed')
    assert 'private-guide' not in stream.getvalue() + (reports.directory / 'report.json').read_text()


def test_RP_034_RP_035_normal_page_conditions_not_technical_failures(reporting: ModuleType) -> None:
    console = Console()
    with reporting.MissionReports('Rice.', settings(interval_seconds=30), console) as reports:
        for identifier, message in [('404', '404 Not Found'), ('captcha', 'CAPTCHA')]:
            reports.callback('tool_complete')(identifier, 'browser_scout', {'action': 'navigate'}, json.dumps({
                'status': 'incomplete', 'reason': message, 'data': {'triage': {'browser_use': 'ready', 'operational_failure': False}}}))
        reports.finish('completed', answer='Other source consulted.')
    value = json.loads((reports.directory / 'report.json').read_text())
    assert value['dashboard']['operational_health']['technical_errors'] == 0
    assert value['dashboard']['blockers'] == []
    assert 'None reported' in (reports.directory / 'report.md').read_text()


def test_RP_030_RP_036_distinct_private_missions_and_handled_cancellation(reporting: ModuleType) -> None:
    first = reporting.MissionReports('First goal.', settings(interval_seconds=30), Console())
    with first:
        first.finish('completed', answer='Rice research complete.')
    original = (first.directory / 'report.md').read_bytes()
    with pytest.raises(KeyboardInterrupt):
        with reporting.MissionReports('Second goal.', settings(interval_seconds=30), Console()) as second:
            raise KeyboardInterrupt
    assert first.directory != second.directory
    assert (first.directory / 'report.md').read_bytes() == original
    value = json.loads((second.directory / 'report.json').read_text())
    assert value['outcome'] == 'cancelled' and value['findings'] == 'No completed findings available.'
    assert value['dashboard']['operational_health']['model_calls'] == 0
    assert value['dashboard']['token_usage']['mission'] == {'reported_tokens': None, 'status': 'unavailable'}
    assert first.directory.stat().st_mode & 0o777 == 0o700
    assert (first.directory / 'report.json').stat().st_mode & 0o777 == 0o600
    assert b'References' not in original and b'http' not in original


def test_RP_030_incomplete_without_explicit_reason_never_claims_completion(reporting: ModuleType) -> None:
    with reporting.MissionReports('Rice.', settings(interval_seconds=30), Console()) as reports:
        reports.finish('incomplete', answer='Partial finding.')
    saved = json.loads((reports.directory / 'report.json').read_text())
    assert saved['outcome'] == 'incomplete' and saved['stop_reason'] == 'Research incomplete.'
    text = (reports.directory / 'report.md').read_text()
    assert 'Stop reason: Research incomplete.' in text
    assert 'Research completed.' not in text


def test_RP_036_storage_failure_logged_without_erasing_previous_report(
    reporting: ModuleType, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    console = Console()
    with reporting.MissionReports('Rice.', settings(), console) as reports:
        prior = wait_document(reports.directory / 'periodic/000001.json')
        original = reports._write
        def write(name: str, value: object) -> None:
            if name == 'report.md':
                raise OSError('Controlled unwritable final document.')
            original(name, value)
        monkeypatch.setattr(reports, '_write', write)
        assert reports.finish('completed', answer='Known findings.') is False
    assert json.loads((reports.directory / 'periodic/000001.json').read_text()) == prior
    assert json.loads((reports.directory / 'report.json').read_text())['findings'] == 'Known findings.'
    assert 'Scout report write failed' in caplog.text
    assert 'Scout final report unavailable. See native errors.log.' in console.messages


@pytest.mark.parametrize('fault', ['browser', 'agent', 'cancel_browser', 'cancel_agent'])
def test_RP_030_cleanup_failure_preserves_findings_and_terminal_failure(
    reporting: ModuleType, native_plugin: ModuleType, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    import hermes_cli.runtime_provider
    import run_agent
    from hermes_cli.plugins import get_plugin_manager
    from tools.todo_tool import TodoStore
    from tests.signal_scout.support.model import FakeSession

    runner = importlib.import_module('plugins.signal-scout.missions.__main__')
    owner = importlib.import_module('plugins.signal-scout.scout_runtime.browser.owner')
    mission = importlib.import_module('plugins.signal-scout.scout_runtime.mission')
    config = yaml.safe_load((ROOT / 'docker/signal-scout/config.yaml').read_text())
    events = []
    plugin = get_plugin_manager()._plugins['signal-scout'].module
    assert plugin is not None
    review = plugin.research_context.review
    monkeypatch.setattr(review, 'review', lambda *_a, **_kw: review.Complete())
    class Browser:
        def __enter__(self) -> SimpleNamespace:
            return SimpleNamespace(session=lambda: FakeSession(), observe_selected_page=lambda _: {'url': None})
        def __exit__(self, *_: object) -> None:
            if fault == 'cancel_browser':
                raise KeyboardInterrupt
            if fault == 'browser':
                raise RuntimeError('Controlled browser cleanup failure.')
    class Agent:
        session_id = 'cleanup-test'
        def __init__(self, **_: object) -> None:
            self._todo_store = TodoStore()
        def run_conversation(self, *_args: object, **_kwargs: object) -> JsonObject:
            events.append('inference')
            return {'completed': True, 'final_response': 'Known rice findings.'}
        def close(self) -> None:
            if fault == 'cancel_agent':
                raise KeyboardInterrupt
            if fault == 'agent':
                raise RuntimeError('Controlled agent cleanup failure.')
        def interrupt(self, **_: object) -> None:
            pass
    monkeypatch.setattr(owner, 'Browser', lambda _: Browser())
    monkeypatch.setattr(run_agent, 'AIAgent', Agent)
    monkeypatch.setattr(hermes_cli.runtime_provider, 'resolve_runtime_provider', lambda **_: {
        'api_mode': 'chat_completions', 'base_url': 'https://offline.test', 'api_key': 'offline'})
    console = Console()
    monkeypatch.setattr(console, "step", lambda *_: None, raising=False)
    monkeypatch.setattr(console, "status", lambda *_: None, raising=False)
    if fault.startswith('cancel_'):
        with pytest.raises(KeyboardInterrupt):
            runner.research(mission.MissionRequest('Research rice.'), config, console)
    else:
        result = runner.research(mission.MissionRequest('Research rice.'), config, console)
        assert mission.MissionOutcome.from_native(result) == mission.MissionOutcome.FAILURE
    path = next(message.removeprefix('Scout reports ') for message in console.messages if message.startswith('Scout reports '))
    final = json.loads((Path(path) / 'report.json').read_text())
    assert final['outcome'] == ('cancelled' if fault.startswith('cancel_') else 'failed')
    assert 'Known rice findings.' in final['findings']
    assert events == ['inference']


@pytest.mark.parametrize('change', [{'interval_seconds': 0}, {'interval_seconds': True},
    {'page_timeout_seconds': float('nan')}, {'shutdown_timeout_seconds': 1}])
def test_RP_033_invalid_reporting_settings_rejected(
    change: dict[str, bool] | dict[str, float] | dict[str, int],
) -> None:
    module = importlib.import_module('plugins.signal-scout.scout_runtime.settings')
    config = yaml.safe_load((ROOT / 'docker/signal-scout/config.yaml').read_text())
    config['scout_reporting'].update(change)
    with pytest.raises(ValueError, match='Invalid Scout operating settings'):
        module.parse_settings(yaml.safe_dump(config))


def test_RP_033_reporting_interval_configured_through_parser() -> None:
    module = importlib.import_module('plugins.signal-scout.scout_runtime.settings')
    config = yaml.safe_load((ROOT / 'docker/signal-scout/config.yaml').read_text())
    config['scout_reporting']['interval_seconds'] = 0.125
    parsed = module.parse_settings(yaml.safe_dump(config))
    assert parsed['scout_reporting']['interval_seconds'] == 0.125


@pytest.mark.parametrize('contents', ['', 'null', '[]', '42', 'false'])
def test_RP_033_non_mapping_yaml_root_has_canonical_settings_error(contents: str) -> None:
    module = importlib.import_module('plugins.signal-scout.scout_runtime.settings')
    with pytest.raises(ValueError, match='^Invalid Scout operating settings\\.$'):
        module.parse_settings(contents)


def test_RP_038_final_report_separates_reviewer_advice_from_research_status(reporting: ModuleType) -> None:
    console = Console()
    with reporting.MissionReports('Compare the routes.', settings(), console) as reports:
        reports.review('continue', 1, 2)
        reports.review('partial', 1, 2)
        assert reports.finish('incomplete', 'Access blocked.', 'Unverified draft. One route found.')
    saved = json.loads((reports.directory / 'report.json').read_text())
    assert saved['dashboard']['completion_review'] == {
        'decisions': ['continue', 'partial'], 'extra_rounds': 1, 'limit': 2}
    assert saved['outcome'] == 'incomplete' and saved['dashboard']['operational_health']['state'] == 'Incomplete'
    report = (reports.directory / 'report.md').read_text()
    assert 'Completion reviews: continue, partial' in report and 'Extra research rounds: 1 of 2' in report
    assert 'research and completion review responses' in report
    assert saved['dashboard']['token_usage']['scope'] == saved['limitations'][0]
    assert saved['limitations'][0] in report
    assert 'Unverified draft. One route found.' in report


def timeline(directory: Path) -> list[JsonObject]:
    return [json.loads(line) for line in (directory / 'events.jsonl').read_text().splitlines()]


def test_RP_043_ordered_private_events_survive_dashboard_refreshes(reporting: ModuleType) -> None:
    from tools.todo_tool import TodoStore, todo_tool

    marker = 'private-sentinel'
    tasks = [{'id': marker, 'content': marker, 'status': 'in_progress'}]
    store = TodoStore()
    with reporting.MissionReports(marker, settings(), Console()) as reports:
        start, complete = reports.callback('tool_start'), reports.callback('tool_complete')
        complete('one', 'todo_list', {}, todo_tool(todos=tasks, store=store))
        start('lookup', 'skill_view', {'name': marker})
        complete('lookup', 'skill_view', {'name': marker}, json.dumps({'success': True, 'content': marker}))
        tasks[0]['status'] = 'completed'
        complete('two', 'todo_list', {}, todo_tool(todos=tasks, store=store))
        wait_dashboard(reports, lambda row: row['tasks'] == tasks)
        prefix = timeline(reports.directory)
        reports.model((marker, marker, 1), 'started')
        reports.model((marker, marker, 1), 'completed', {'prompt_tokens': 23, 'cache_read_tokens': 18,
                                                        'output_tokens': 3, 'total_tokens': 26, 'debug': marker})
        assert reports.finish('completed', answer=marker)

    path = reports.directory / 'events.jsonl'
    assert path.stat().st_mode & 0o777 == 0o600 and marker not in path.read_text()
    rows = timeline(reports.directory)
    assert rows[:len(prefix)] == prefix
    assert [row['kind'] for row in rows] == [
        'goal_applied', 'tool_result', 'tasks', 'tool_start', 'tool_result', 'tool_result', 'tasks',
        'dispatch', 'response', 'end']
    assert [row['seq'] for row in rows] == list(range(1, 11))
    assert {row['mission_id'] for row in rows} == {reports.directory.name}
    assert [row['elapsed_ms'] for row in rows] == sorted(row['elapsed_ms'] for row in rows)
    first, second = [row for row in rows if row['kind'] == 'tasks']
    assert (first['task_revision'], second['task_revision']) == (1, 2)
    assert first['in_progress'] == second['completed'] == [1]
    assert rows[1]['status'] == rows[5]['status'] == 'success'
    assert rows[3]['call_id'] == rows[4]['call_id'] and rows[3]['tool'] == 'skill_view'
    assert rows[3]['task_ids'] == [1] and rows[4]['status'] == 'success'
    assert (rows[8]['input_tokens'], rows[8]['cached_input_tokens'], rows[8]['output_tokens'],
            rows[8]['total_tokens']) == (23, 18, 3, 26)
    assert rows[-1]['dropped'] == 0


@pytest.mark.parametrize('fault', ['budget', 'storage'])
def test_RP_043_partial_timeline_preserves_final_report(
    reporting: ModuleType, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    events = importlib.import_module(reporting.__name__ + '.events')
    if fault == 'budget':
        monkeypatch.setattr(events, 'MAX_BYTES', 725)
    with reporting.MissionReports('Rice.', settings(), Console()) as reports:
        wait_document(reports.directory / 'periodic/000001.json')
        path = reports.directory / 'events.jsonl'
        if fault == 'storage':
            saved = path.with_suffix('.saved')
            path.rename(saved)
            path.symlink_to(saved)
        reports.model(('session', 'request', 1), 'started')
        reports.model(('session', 'request', 1), 'completed', {'total_tokens': 6})
        assert reports.finish('completed', answer='Rice is a staple.')
    assert path.stat().st_size <= events.MAX_BYTES
    steps = timeline(reports.directory)
    if fault == 'budget':
        assert [(row['kind'], row['seq']) for row in steps] == [('goal_applied', 1), ('end', 4)]
        assert steps[-1]['dropped'] == 2
    else:
        assert [row['kind'] for row in steps] == ['goal_applied']
    final = json.loads((reports.directory / 'report.json').read_text())
    assert final['findings'] == 'Rice is a staple.' and final['dashboard']['token_usage']['mission'] == {
        'reported_tokens': 6, 'status': 'reported'}


def test_RP_044_controlled_directory_is_exclusive_and_acknowledged_only_once(reporting: ModuleType) -> None:
    frames = []
    stream = SimpleNamespace(publish=lambda **frame: frames.append(frame))
    identifier = 'f' * 32
    with reporting.MissionReports('First.', settings(), Console(), stream=stream, mission_id=identifier) as first:
        assert first.finish('completed', answer='First result.')
    before = {path.name: path.read_bytes() for path in first.directory.glob('*') if path.is_file()}
    assert first.directory.name == identifier and json.loads(before['report.json'])['mission_id'] == identifier
    assert {row['mission_id'] for row in timeline(first.directory)} == {identifier}
    with reporting.MissionReports('Second.', settings(), Console(), stream=stream, mission_id=identifier) as second:
        assert not second.finish('failed', answer='Second result.')
    assert frames == [{'report_ready': identifier}, {'phase': 'completed'}, {'phase': 'failed'}]
    assert before == {path.name: path.read_bytes() for path in first.directory.glob('*') if path.is_file()}
