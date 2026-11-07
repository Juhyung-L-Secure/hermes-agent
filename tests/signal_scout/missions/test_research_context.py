from copy import deepcopy
import importlib
from pathlib import Path

import pytest

from tests.signal_scout.support.model import FakeSession, dispatch


class Agent:
    session_id = 'context-unit'

    def __init__(self):
        self.events, self.wires, self.interrupts = [], [], []
        self.event_callback = lambda name, data: self.events.append((name, data))
        self.prepare_history = None
        self.retry = False
        self.calls = 0

    def interrupt(self, **kwargs):
        self.interrupts.append(kwargs)

    def run_conversation(self, text, *, system_message, conversation_history):
        from hermes_cli.middleware import run_llm_execution_middleware

        self.calls += 1
        messages = deepcopy(conversation_history) if conversation_history is not None else [
            {'role': 'system', 'content': system_message}]
        messages.append({'role': 'user', 'content': text})
        if self.prepare_history is not None:
            messages = self.prepare_history(messages, text)
        request = {'messages': messages, 'tools': [{'function': {'name': 'browser_scout'}}]}

        def send(value):
            self.wires.append(deepcopy(value))
            return 'Controlled answer.'

        for _ in range(2 if self.retry else 1):
            response = run_llm_execution_middleware(request, send, session_id=self.session_id,
                                                   api_request_id='request-' + str(self.calls))
        return {'completed': response is not None, 'final_response': response,
                'messages': messages + [{'role': 'assistant', 'content': response or ''}]}


@pytest.fixture
def context(native_plugin, monkeypatch):
    from hermes_cli.plugins import get_plugin_manager

    module = get_plugin_manager()._plugins['signal-scout'].module.research_context
    source = module._Guidance('Complete practical guide one.', 'Complete reference one.')
    reads = []

    def load():
        reads.append(len(reads))
        return source

    monkeypatch.setattr(module, '_role', lambda: 'Frozen Scout role.')
    monkeypatch.setattr(module, '_guidance', load)
    mission = importlib.import_module(module.__package__ + '.mission')
    control = mission.MissionControl(mission.MissionRequest('Initial research.'), {
        'research_seconds': 1000, 'research_model_requests': 20, 'finalization_seconds': 10,
        'finalization_model_requests': 1, 'max_consecutive_failures': 5})
    return module, Agent(), control, reads


def compress(agent, *, count, old='', in_place=True):
    agent.event_callback('session:compress', {'session_id': agent.session_id,
        'old_session_id': old, 'in_place': in_place, 'compression_count': count})


def test_MI_037_fixed_carrier_retries_amendments_and_notice_cleanup(context, monkeypatch):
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
        def rewritten(messages, text):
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


def test_MI_037_refresh_failure_keeps_context_and_charges_report_reserve(context, monkeypatch, caplog):
    module, agent, control, reads = context
    owner = module.ResearchContext()
    with owner.bind(agent, max_attempts=6, control=control):
        owner.turn('Initial research.')
        first = agent.wires[-1]['messages'][1]['content']
        def failed():
            reads.append(len(reads))
            raise PermissionError('Controlled guide read failure.')
        monkeypatch.setattr(module, '_guidance', failed)
        def rewritten(messages, text):
            compress(agent, count=1)
            return [messages[0], {'role': 'user', 'content': text}]
        agent.prepare_history = rewritten
        result = owner.turn('Cancel research. Report findings.')
        assert result['completed'] is True
        assert agent.wires[-1]['messages'][1]['content'] == first.removesuffix('Initial research.') + 'Cancel research. Report findings.'
        assert control.requests == {'request-1': 'research', 'request-2': 'report_only'}
        assert control.finish(result)['scout_incomplete'] is True
        assert 'Controlled guide read failure.' in control.finish(result)['final_response']
        agent.prepare_history = None
        denied = owner.turn('Do not restart research.')
        assert denied['completed'] is False and len(agent.wires) == 2
        assert reads == [0, 1] and control.mode == 'stopped'
        assert owner.action_reference == 'Complete reference one.'
    assert 'retaining last complete context' in caplog.text


@pytest.mark.parametrize('wire', ['missing', 'summary-quote', 'checkpoint'])
def test_MI_037_unprojectable_context_never_reaches_provider(context, wire):
    module, agent, control, _ = context
    owner = module.ResearchContext()
    def malformed(messages, text):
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


def test_MI_037_exact_owned_text_in_real_user_message_is_preserved(context):
    module, agent, control, _ = context
    owner = module.ResearchContext()
    quoted = owner._good.render() + 'This quoted guide is evidence. Explain it.'
    with owner.bind(agent, max_attempts=6, control=control):
        result = owner.turn(quoted)
        assert agent.wires[-1]['messages'][1]['content'] == owner._good.render() + quoted
        assert result['messages'][1]['content'] == quoted
        owner.turn('Keep all quoted evidence.')
        assert agent.wires[-1]['messages'][1]['content'] == owner._good.render() + quoted


def test_MI_037_unbound_and_other_native_sessions_keep_original_request(context):
    from hermes_cli.middleware import run_llm_execution_middleware

    module, agent, control, reads = context
    owner = module.ResearchContext()
    ordinary = {'messages': [{'role': 'system', 'content': 'Ordinary role.'},
                             {'role': 'user', 'content': 'Explain caching.'}]}
    delivered = []
    def send(request):
        delivered.append(deepcopy(request))
        return 'Ordinary response.'
    with owner.bind(agent, max_attempts=6, control=control):
        response = run_llm_execution_middleware(ordinary, send, session_id='other-session', api_request_id='ordinary')
        assert response == 'Ordinary response.' and delivered == [ordinary]
        owner.turn('Initial research.')
    response = run_llm_execution_middleware(ordinary, send, session_id=agent.session_id, api_request_id='after-close')
    assert response == 'Ordinary response.' and delivered == [ordinary, ordinary]
    assert control.requests == {'request-1': 'research'} and reads == [0]


def test_MI_037_BR_006_corrective_reference_reads_last_good_snapshot(context, native_plugin, monkeypatch):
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
        def rewritten(messages, text):
            compress(agent, count=1)
            return [messages[0], {'role': 'user', 'content': text}]
        agent.prepare_history = rewritten
        owner.turn('Replacement task.')
        feedback = json.loads(dispatch({'action': 'click', 'args': {}}))
        assert feedback == {**malformed, 'data': {**malformed['data'], 'action_reference': 'Complete reference two.'}}
        assert agent.wires[-1]['messages'][1]['content'] == fresh.render() + 'Replacement task.'


@pytest.mark.parametrize('fault', ['missing', 'empty', 'unreadable'])
def test_MI_037_missing_role_prevents_provider_resolution(native_plugin, monkeypatch, tmp_path, fault):
    from hermes_cli.plugins import get_plugin_manager
    import hermes_cli.runtime_provider

    plugin = get_plugin_manager()._plugins['signal-scout'].module
    monkeypatch.setattr(plugin.research_context, '_SKILL', tmp_path)
    path = tmp_path / 'ROLE.md'
    if fault != 'missing':
        path.write_text(' ' if fault == 'empty' else 'Required role.')
    original = Path.read_text
    def read(current, *args, **kwargs):
        if fault == 'unreadable' and current == path:
            raise PermissionError('Controlled role read failure.')
        return original(current, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', read)
    monkeypatch.setattr(hermes_cli.runtime_provider, 'resolve_runtime_provider',
                        lambda **_: pytest.fail('Missing role reached provider resolution'))
    runner = importlib.import_module('plugins.signal-scout.missions.__main__')
    with pytest.raises(RuntimeError, match='^Scout research role unavailable or empty.$'):
        runner.research(importlib.import_module(plugin.research_context.__package__ + '.mission').MissionRequest('Research.'), {}, None)
