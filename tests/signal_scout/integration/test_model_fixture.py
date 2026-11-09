import json
import traceback

import pytest

from tests.signal_scout.support.model_fixture import FAKE_MAIN


@pytest.fixture
def main_fixture(native_plugin):
    namespace = {'json': json}
    exec(FAKE_MAIN, namespace)
    return namespace


def test_callback_assertion_escapes_native_retries_after_cleanup(main_fixture, monkeypatch):
    import agent.conversation_loop

    monkeypatch.setattr(agent.conversation_loop, 'jittered_backoff', lambda *_args, **_kwargs: 0)
    first = AssertionError('First callback check failed')
    later = AssertionError('Later callback check failed')
    closed = []

    def plan(index, kwargs):
        raise first if index == 1 else later

    with pytest.raises(AssertionError) as failure:
        with main_fixture['fake_main'](plan) as (agent, requests):
            agent._api_max_retries = 2
            close = agent.close

            def finish():
                close()
                closed.append(True)

            monkeypatch.setattr(agent, 'close', finish)
            outcome = agent.run_conversation('Check offline fixture failure propagation.')
            assert outcome['failed'] is True
            assert len(requests) == 2

    assert failure.value is first
    assert 'plan' in [frame.name for frame in traceback.extract_tb(failure.value.__traceback__)]
    assert closed == [True]


def test_swallowed_auxiliary_model_assertion_escapes_fixture(main_fixture):
    with pytest.raises(AssertionError, match='Unexpected auxiliary model'):
        with main_fixture['offline_main'](lambda *_: None):
            from agent.auxiliary_client import resolve_provider_client

            with pytest.raises(AssertionError, match='Unexpected auxiliary model'):
                resolve_provider_client(purpose='fixture')


def test_callback_assertion_preserves_simultaneous_body_failure(main_fixture):
    first = AssertionError('Callback check failed')
    body = RuntimeError('Conversation check failed')

    def plan(index, kwargs):
        raise first

    with pytest.raises(AssertionError) as failure:
        with main_fixture['offline_main'](plan) as (client, requests):
            with pytest.raises(AssertionError):
                client.chat.completions.create(messages=[])
            raise body

    assert failure.value is first
    assert failure.value.__cause__ is body
    assert 'plan' in [frame.name for frame in traceback.extract_tb(failure.value.__traceback__)]
