from __future__ import annotations

import importlib
from copy import deepcopy
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, TypeAlias

import pytest

from tests.signal_scout.support.model import FakeSession, dispatch

if TYPE_CHECKING:
    from scout_runtime.browser.observation import PageObservation
    from scout_runtime.mission import MissionControl
    from scout_runtime.research_context import _Guidance

    from tests.signal_scout.support.model import JsonObject

    ResearchFixture: TypeAlias = tuple[ModuleType, "Agent", MissionControl, list[int]]


class Agent:
    session_id = 'context-unit'

    def __init__(self) -> None:
        self.events, self.wires, self.interrupts = [], [], []
        self.event_callback = lambda name, data: self.events.append((name, data))
        self.prepare_history = None
        self.retry = False
        self.calls = 0

    def interrupt(self, **kwargs: object) -> None:
        self.interrupts.append(kwargs)

    def run_conversation(
        self, text: str, *, system_message: str, conversation_history: list[JsonObject] | None
    ) -> JsonObject:
        from hermes_cli.middleware import run_llm_execution_middleware

        self.calls += 1
        messages = deepcopy(conversation_history) if conversation_history is not None else [
            {'role': 'system', 'content': system_message}]
        messages.append({'role': 'user', 'content': text})
        if self.prepare_history is not None:
            messages = self.prepare_history(messages, text)
        request = {'messages': messages, 'tools': [{'function': {'name': 'browser_scout'}}]}

        def send(value: JsonObject) -> str:
            self.wires.append(deepcopy(value))
            return 'Controlled answer.'

        for _ in range(2 if self.retry else 1):
            response = run_llm_execution_middleware(request, send, session_id=self.session_id,
                                                   api_request_id='request-' + str(self.calls))
        return {'completed': response is not None, 'final_response': response,
                'messages': messages + [{'role': 'assistant', 'content': response or ''}]}


@pytest.fixture
def context(native_plugin: ModuleType, monkeypatch: pytest.MonkeyPatch) -> ResearchFixture:
    from hermes_cli.plugins import get_plugin_manager

    plugin = get_plugin_manager()._plugins['signal-scout'].module
    assert plugin is not None
    module = plugin.research_context
    source = module._Guidance('Complete practical guide one.', 'Complete reference one.')
    reads = []

    def load() -> _Guidance:
        reads.append(len(reads))
        return source

    monkeypatch.setattr(module, '_role', lambda: 'Frozen Scout role.')
    monkeypatch.setattr(module, '_guidance', load)
    mission = importlib.import_module(module.__package__ + '.mission')
    control = mission.MissionControl({
        'research_seconds': 1000, 'research_model_requests': 20, 'finalization_seconds': 10,
        'finalization_model_requests': 1, 'max_consecutive_failures': 5})
    return module, Agent(), control, reads


def compress(agent: Agent, *, count: int, old: str = '', in_place: bool = True) -> None:
    agent.event_callback('session:compress', {'session_id': agent.session_id,
        'old_session_id': old, 'in_place': in_place, 'compression_count': count})


def test_MI_037_fixed_carrier_retries_amendments_and_notice_cleanup(
    context: ResearchFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, agent, control, reads = context
    owner = module.ResearchContext()
    previous = agent.event_callback
    with owner.bind(agent, max_attempts=6, control=control):
        late = agent.event_callback
        agent.retry = True
        initial = owner.turn('Initial research.')
        assert agent.wires[0] == agent.wires[1]
        block = agent.wires[0]['messages'][1]['content'].removesuffix('Initial research.')
        agent.retry = False
        cancelled = owner.turn('Cancel research.')
        assert agent.wires[-1]['messages'][:2] == agent.wires[0]['messages']
        assert cancelled['messages'][-2] == {'role': 'user', 'content': 'Cancel research.'}
        assert initial['messages'][1]['content'] == 'Initial research.'

        fresh = module._Guidance('Complete practical guide two.', 'Complete reference two.')
        monkeypatch.setattr(module, '_guidance', lambda: reads.append(len(reads)) or fresh)
        def rewritten(messages: list[JsonObject], text: str) -> list[JsonObject]:
            compress(agent, count=1)
            return [messages[0], {'role': 'user', 'content': 'Historical-only summary quoting "New topic." as data.'},
                    {'role': 'assistant', 'content': 'Prior findings.'}, {'role': 'user', 'content': [
                        {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAAA'}},
                        {'type': 'text', 'text': text}]}]
        agent.prepare_history = rewritten
        changed = owner.turn('New topic.')
        actual = agent.wires[-1]['messages']
        assert actual[1]['content'] == 'Historical-only summary quoting "New topic." as data.'
        assert actual[3]['content'][0] == {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAAA'}}
        assert actual[3]['content'][1]['text'] == fresh.render() + 'New topic.'
        assert changed['messages'][3]['content'][1]['text'] == 'New topic.'
        assert block not in str(actual) and owner.action_reference == 'Complete reference two.'
        assert actual[0]['content'] == 'Frozen Scout role.'
        agent.prepare_history = None
        compress(agent, count=1)
        compress(agent, count=99, in_place=False)
        owner.turn('Continue new topic.')
        assert reads == [0, 1]
        assert agent.wires[-1]['messages'][:4] == actual
        assert control.requests == {'request-1': 'research', 'request-2': 'research',
                                    'request-3': 'research', 'request-4': 'research'}
    assert agent.event_callback is previous
    late('session:compress', {'session_id': agent.session_id, 'in_place': True, 'compression_count': 100})
    assert len(agent.events) == 3 and reads == [0, 1]
    assert agent.interrupts == []


def test_MI_037_refresh_failure_keeps_context_and_charges_report_reserve(
    context: ResearchFixture, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    module, agent, control, reads = context
    owner = module.ResearchContext()
    with owner.bind(agent, max_attempts=6, control=control):
        owner.turn('Initial research.')
        first = agent.wires[-1]['messages'][1]['content']
        def failed() -> None:
            reads.append(len(reads))
            raise PermissionError('Controlled guide read failure.')
        monkeypatch.setattr(module, '_guidance', failed)
        def rewritten(messages: list[JsonObject], text: str) -> list[JsonObject]:
            compress(agent, count=1)
            return [messages[0], {'role': 'user', 'content': text}]
        agent.prepare_history = rewritten
        result = owner.turn('Cancel research. Report findings.')
        assert result['completed'] is True
        assert agent.wires[-1]['messages'][1]['content'] == first.removesuffix('Initial research.') + 'Cancel research. Report findings.'
        assert control.requests == {'request-1': 'research', 'request-2': 'report_only'}
        assert control.finish(result)['scout_incomplete'] is True
        final = control.finish(result)['final_response']
        assert final is not None and 'Controlled guide read failure.' in final
        agent.prepare_history = None
        denied = owner.turn('Do not restart research.')
        assert denied['completed'] is False and len(agent.wires) == 2
        assert reads == [0, 1] and control.mode == 'stopped'
        assert owner.action_reference == 'Complete reference one.'
    assert 'retaining last complete context' in caplog.text


@pytest.mark.parametrize('wire', ['missing', 'summary-quote', 'checkpoint'])
def test_MI_037_unprojectable_context_never_reaches_provider(context: ResearchFixture, wire: str) -> None:
    module, agent, control, _ = context
    owner = module.ResearchContext()
    def malformed(messages: list[JsonObject], text: str) -> list[JsonObject]:
        if wire == 'missing':
            return [messages[0]]
        if wire == 'checkpoint':
            return [{'type': 'compaction', 'encrypted_content': 'opaque-checkpoint'}, *messages]
        return [messages[0], {'role': 'user', 'content': 'Historical quote "' + text + '" only.'}]
    agent.prepare_history = malformed
    with owner.bind(agent, max_attempts=6, control=control):
        result = owner.turn('Initial research.')
    assert result['completed'] is False and agent.wires == []
    assert agent.interrupts == [{'hard_cancel': True}]
    assert control.requests == {} and control.mode == 'report_only'
    assert control.finish(result)['scout_incomplete'] is True


def test_MI_037_exact_owned_text_in_real_user_message_is_preserved(context: ResearchFixture) -> None:
    module, agent, control, _ = context
    owner = module.ResearchContext()
    guidance = owner._good.render()
    quoted = guidance + 'This quoted guide is evidence. Explain it.'
    with owner.bind(agent, max_attempts=6, control=control):
        result = owner.turn(quoted)
        assert agent.wires[-1]['messages'][1]['content'] == guidance + quoted
        assert result['messages'][1]['content'] == quoted
        owner.turn('Keep all quoted evidence.')
        assert agent.wires[-1]['messages'][1]['content'] == guidance + quoted


@pytest.mark.parametrize('layout', ['standalone', 'merged', 'bare', 'summary-only', 'assistant-summary', 'legacy'])
def test_MI_038_restores_only_the_latest_exact_request_after_compaction(
    context: ResearchFixture, layout: str,
) -> None:
    from session_rules.turns import SUMMARY_PREFIX, _INFLIGHT_TASK_REPLAY_HEADER, _SUMMARY_END_MARKER

    module, agent, control, _ = context
    owner = module.ResearchContext()
    with owner.bind(agent, max_attempts=6, control=control):
        owner.turn('Visit three sites about rice.')
        count = 0

        def summarized(messages: list[JsonObject], text: str) -> list[JsonObject]:
            nonlocal count
            count += 1
            compress(agent, count=count)
            body = 'The user discussed research. Summary ' + str(count)
            summary = SUMMARY_PREFIX + '\n' + body + '\n\n' + _SUMMARY_END_MARKER
            replay = _INFLIGHT_TASK_REPLAY_HEADER + '\n' + text
            carrier = {'role': 'user', 'content': summary}
            if layout == 'legacy':
                carrier['content'] = '[CONTEXT SUMMARY]:\n' + body
            if layout == 'assistant-summary':
                carrier['role'] = 'assistant'
            if layout == 'merged':
                carrier['content'] += '\n\n' + replay
            if layout in {'standalone', 'bare'}:
                return [messages[0], carrier, {'role': 'user', 'content': text if layout == 'bare' else replay}]
            return [messages[0], carrier]

        agent.prepare_history = summarized
        agent.retry = True
        for text in ['Cancel the rice search.\nReport partial findings.', 'New task. Compare sources about barley.']:
            outcome = owner.turn(text)
            assert outcome['completed'] is True
            assert all('Complete practical guide one.' not in row['content'] for row in outcome['messages'])
            assert agent.wires[-1] == agent.wires[-2]
            wire = agent.wires[-1]['messages']
            transcript = '\n'.join(row['content'] for row in wire)
            assert transcript.count(text) == 1
            assert wire[-1]['role'] == 'user' and wire[-1]['content'].endswith(text)
            assert transcript.index('Summary ' + str(count)) < transcript.index(text)
            assert 'Visit three sites about rice.' not in transcript
        assert 'Cancel the rice search.' not in transcript


def test_BR_009_observation_reads_only_after_native_research_admission(context: ResearchFixture) -> None:
    module, agent, control, _ = context
    assert module.__package__ is not None
    observation = importlib.import_module(module.__package__ + '.browser.observation')
    owner = module.ResearchContext()
    calls = []

    def observe() -> PageObservation:
        calls.append(dict(control.requests))
        return observation.PageObservation(changes=('Added link "Rice".', 'Added link "Rice".'))

    with owner.bind(agent, max_attempts=6, control=control, observe_page=observe):
        agent.retry = True
        assert owner.turn('Find rice sources.')['completed']
        first, replay = agent.wires
        assert first == replay
        user = first['messages'][-1]['content']
        assert user.count('Added link') == 2
        assert '<untrusted_tool_result source="browser_scout">' in user
        assert 'Find rice sources.' in user
        control.require_report('Controlled end of research.')
        assert owner.turn('Report available findings.')['completed']
        assert agent.wires[-1]['messages'][:len(first['messages'])] == first['messages']
        assert agent.wires[-1]['messages'][-1]['content'] == 'Report available findings.'
    assert calls == [{'request-1': 'research'}]


def test_BR_009_uncontained_observation_stops_before_native_inference(context: ResearchFixture) -> None:
    module, agent, control, _ = context
    assert module.__package__ is not None
    observation = importlib.import_module(module.__package__ + '.browser.observation')
    owner = module.ResearchContext()

    def observe() -> PageObservation:
        return observation.PageObservation(note='Unavailable.', failure={
            'status': 'fatal', 'reason': 'Browser execution containment failed.',
            'data': {'triage': {'mission': 'stop'}}, 'execution_started': False})

    with owner.bind(agent, max_attempts=6, control=control, observe_page=observe):
        assert owner.turn('Find rice sources.')['completed'] is False
        assert control.hard_stopped is True
        assert agent.wires == []
        assert agent.interrupts == [{'hard_cancel': True}]


def test_BR_009_rolling_cache_markers_preserve_the_old_observation_and_tool_identity(
    context: ResearchFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.prompt_caching import apply_anthropic_cache_control
    from hermes_cli.middleware import run_llm_execution_middleware

    module, agent, control, _ = context
    assert module.__package__ is not None
    observation = importlib.import_module(module.__package__ + '.browser.observation')
    owner = module.ResearchContext()
    reads = []

    def observe() -> PageObservation:
        text = 'Added first rice source.' if not reads else 'Added second rice source.'
        reads.append(text)
        return observation.PageObservation(changes=(text,))

    def conversation(
        text: str, *, system_message: str, conversation_history: list[JsonObject] | None
    ) -> JsonObject:
        initial = [{'role': 'system', 'content': system_message}, {'role': 'user', 'content': text}]
        with_tool = [*initial, {'role': 'assistant', 'content': None, 'tool_calls': [{
            'type': 'function', 'id': 'rice-todo', 'function': {'name': 'todo', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'rice-todo', 'name': 'todo', 'content': 'Read rice sources.'}]

        def send(wire: JsonObject) -> str:
            agent.wires.append(deepcopy(wire))
            return 'Controlled answer.'

        staged = [apply_anthropic_cache_control(initial), initial,
                  apply_anthropic_cache_control(with_tool), with_tool]
        for index, messages in enumerate(staged):
            response = run_llm_execution_middleware({'messages': messages}, send, session_id=agent.session_id,
                                                     api_request_id='cache-' + str(index))
            assert response == 'Controlled answer.'
        return {'completed': True, 'final_response': response, 'messages': with_tool}

    def text_of(item: JsonObject) -> str:
        content = item['content']
        return content if isinstance(content, str) else '\n\n'.join(part['text'] for part in content)

    monkeypatch.setattr(agent, 'run_conversation', conversation)
    with owner.bind(agent, max_attempts=6, control=control, observe_page=observe):
        owner.turn('Find rice sources.')
    assert reads == ['Added first rice source.', 'Added second rice source.']
    wires = [wire['messages'] for wire in agent.wires]
    assert wires[0][1]['content'][0]['cache_control'] == {'type': 'ephemeral'}
    assert wires[2][-1]['content'][0]['cache_control'] == {'type': 'ephemeral'}
    assert all(text_of(messages[1]) == text_of(wires[0][1]) for messages in wires)
    assert text_of(wires[0][1]).count('Added first rice source.') == 1
    assert text_of(wires[2][-1]) == text_of(wires[3][-1])
    assert text_of(wires[3][-1]).count('Added second rice source.') == 1
    assert wires[3][-1]['tool_call_id'] == 'rice-todo' and wires[3][-1]['name'] == 'todo'


def test_BR_009_ownership_failure_spends_the_single_final_report_request(context: ResearchFixture) -> None:
    module, agent, control, _ = context
    assert module.__package__ is not None
    observation = importlib.import_module(module.__package__ + '.browser.observation')
    owner = module.ResearchContext()
    reads = []

    def observe() -> PageObservation:
        reads.append(control.requests.copy())
        return observation.PageObservation(note='Selected page unavailable.', failure={
            'status': 'incomplete', 'reason': 'Browser ownership verification failed.',
            'data': {'triage': {'mission': 'report_only'}}, 'execution_started': False})

    with owner.bind(agent, max_attempts=6, control=control, observe_page=observe):
        assert owner.turn('Find rice sources.')['completed'] is True
        assert 'Selected page unavailable.' in agent.wires[-1]['messages'][-1]['content']
        assert control.requests == {'request-1': 'report_only'}
        assert control.reason == 'Browser ownership verification failed.'
        assert owner.turn('Continue researching.')['completed'] is False
    assert reads == [{'request-1': 'research'}]
    assert len(agent.wires) == 1


def test_MI_037_unbound_and_other_native_sessions_keep_original_request(context: ResearchFixture) -> None:
    from hermes_cli.middleware import run_llm_execution_middleware

    module, agent, control, reads = context
    owner = module.ResearchContext()
    ordinary = {'messages': [{'role': 'system', 'content': 'Ordinary role.'},
                             {'role': 'user', 'content': 'Explain caching.'}]}
    delivered = []
    def send(request: JsonObject) -> str:
        delivered.append(deepcopy(request))
        return 'Ordinary response.'
    with owner.bind(agent, max_attempts=6, control=control):
        response = run_llm_execution_middleware(ordinary, send, session_id='other-session', api_request_id='ordinary')
        assert response == 'Ordinary response.' and delivered == [ordinary]
        owner.turn('Initial research.')
    response = run_llm_execution_middleware(ordinary, send, session_id=agent.session_id, api_request_id='after-close')
    assert response == 'Ordinary response.' and delivered == [ordinary, ordinary]
    assert control.requests == {'request-1': 'research'} and reads == [0]


def test_MI_037_BR_006_corrective_reference_reads_last_good_snapshot(
    context: ResearchFixture, native_plugin: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, agent, control, _ = context
    owner = module.ResearchContext()
    malformed = {'status': 'rejected', 'execution_started': False, 'reason': 'args.ref is required.',
                 'data': {'error': {'kind': 'request_format', 'code': 'args_fields', 'field': 'args'}}}
    with owner.bind(agent, max_attempts=6, control=control), native_plugin.bind_browser(
            FakeSession(malformed), on_fatal=lambda: pytest.fail('Format error stopped research'),
            action_reference=lambda: owner.action_reference):
        import json
        owner.turn('Initial research.')
        fresh = module._Guidance('Complete practical guide two.', 'Complete reference two.')
        monkeypatch.setattr(module, '_guidance', lambda: fresh)
        def rewritten(messages: list[JsonObject], text: str) -> list[JsonObject]:
            compress(agent, count=1)
            return [messages[0], {'role': 'user', 'content': text}]
        agent.prepare_history = rewritten
        owner.turn('Replacement task.')
        feedback = json.loads(dispatch({'action': 'click', 'args': {}}))
        assert feedback == {
            **malformed,
            'error': malformed['reason'],
            'data': {**malformed['data'], 'action_reference': 'Complete reference two.'},
        }
        assert agent.wires[-1]['messages'][1]['content'] == fresh.render() + 'Replacement task.'


@pytest.mark.parametrize('fault', ['missing', 'empty', 'unreadable'])
def test_MI_037_missing_role_prevents_provider_resolution(
    native_plugin: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fault: str
) -> None:
    from hermes_cli.plugins import get_plugin_manager
    import hermes_cli.runtime_provider

    plugin = get_plugin_manager()._plugins['signal-scout'].module
    assert plugin is not None
    path = tmp_path / 'ROLE.md'
    monkeypatch.setattr(plugin.research_context, '_ROLE', path)
    if fault != 'missing':
        path.write_text(' ' if fault == 'empty' else 'Required role.')
    original = Path.read_text
    def read(current: Path, *args: str | None, **kwargs: str | None) -> str:
        if fault == 'unreadable' and current == path:
            raise PermissionError('Controlled role read failure.')
        return original(current, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', read)
    monkeypatch.setattr(hermes_cli.runtime_provider, 'resolve_runtime_provider',
                        lambda **_: pytest.fail('Missing role reached provider resolution'))
    runner = importlib.import_module('plugins.signal-scout.missions.__main__')
    with pytest.raises(RuntimeError, match='^Scout research role unavailable or empty.$'):
        runner.research(importlib.import_module(plugin.research_context.__package__ + '.mission').MissionRequest('Research.'), {}, None)
