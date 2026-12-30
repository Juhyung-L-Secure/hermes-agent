from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from openai.types.chat import ChatCompletion

from agent.transports.chat_completions import ChatCompletionsTransport

if TYPE_CHECKING:
    from scout_runtime import review
else:
    review = importlib.import_module('plugins.signal-scout.scout_runtime.review')
mission = importlib.import_module('plugins.signal-scout.scout_runtime.mission')


@pytest.fixture
def case() -> review.ReviewCase:
    return review.ReviewCase('Describe the controls.', 'The Save button is green.', {'revision': 0, 'todos': []}, [
        {'id': 1, 'action': 'screenshot', 'status': 'success', 'observed': '', 'reason': '',
         'image_omitted': True, 'truncated': False},
        {'id': 2, 'action': 'page_observation', 'status': 'incomplete', 'observed': 'Rejected', 'reason': '',
         'image_omitted': True, 'truncated': False},
        {'id': 3, 'action': 'snapshot', 'status': 'success', 'observed': 'Save', 'reason': '',
         'image_omitted': True, 'truncated': False},
        {'id': 4, 'action': 'page_observation', 'status': 'success', 'observed': 'Save', 'reason': '',
         'image_omitted': False, 'truncated': False},
    ])


SELECT = '{"verdict":"inspect","id":1,"claim":"Save button is green"}'


@pytest.mark.parametrize('invalid', [
    {'id': True}, {'id': 1.0}, {'id': 2}, {'id': 3}, {'id': 4}, {'id': 5},
    {'claim': ' '}, {'claim': 'Save is green'}, {'claim': 1}, {'action': 'screenshot'},
])
def test_MI_039_inspection_requires_a_visible_capture_and_exact_claim(
    case: review.ReviewCase, invalid: dict[str, object],
) -> None:
    lookup = Mock(return_value=b'private pixels')
    with pytest.raises(review.ReviewFailure) as failure:
        review.parse(json.dumps(json.loads(SELECT) | invalid), case, visual=lookup)
    assert failure.value.retryable and not lookup.called


@pytest.mark.parametrize('invalid', [
    {'id': True, 'visual': 'green'}, {'id': 4, 'visual': 'green'}, {'id': 1, 'visual': ' '},
    {'id': 1, 'visual': 'red'}, {'id': 1, 'visual': 'green', 'quote': 'Save'},
    {'id': 1, 'quote': 'green'}, {'id': 2, 'quote': 'Rejected'},
])
def test_MI_039_MI_041_visual_support_requires_the_attached_image_and_a_draft_excerpt(
    case: review.ReviewCase, invalid: dict[str, object],
) -> None:
    def approval(source: dict[str, object]) -> str:
        return json.dumps({'verdict': 'complete', 'support': [{'id': 3, 'quote': 'Save'}, source]})

    selected = review.parse(SELECT, case, visual={1: b'private pixels'}.get)
    assert isinstance(selected, review.Inspect)
    valid = approval({'id': 1, 'visual': 'Save button is green'})
    assert review.parse(valid, case, visual=selected) == review.Complete((3, 1))
    for raw in (SELECT, approval(invalid)):
        with pytest.raises(review.ReviewFailure):
            review.parse(raw, case, visual=selected)
    with pytest.raises(review.ReviewFailure):
        review.parse(valid, case)
    with pytest.raises(review.ReviewFailure):
        review.parse(SELECT, case, visual=lambda _: None)


@pytest.mark.parametrize(('vision', 'available'), [(False, True), (True, False), (True, True)])
def test_MI_039_MI_041_text_only_or_stripped_request_cannot_verify_pixels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: review.ReviewCase, vision: bool, available: bool,
) -> None:
    monkeypatch.setattr(review, '_GUIDANCE', tmp_path)
    reviewer = tmp_path / 'reviewer'
    reviewer.mkdir()
    for stage in ('criteria', 'select', 'visual'):
        (reviewer / f'{stage}.md').write_text(f'{stage}-marker', encoding='utf-8')
    if not available:
        case.evidence.pop(0)
    agent = Mock(api_mode='chat_completions', is_interrupted=False, _get_transport=ChatCompletionsTransport)
    agent._model_supports_vision.return_value = vision
    agent._build_api_kwargs.return_value = {'messages': [{'role': 'user', 'content': 'Text only'}]}
    agent._interruptible_api_call.return_value = ChatCompletion.model_validate({
        'id': 'test', 'object': 'chat.completion', 'created': 1, 'model': 'test',
        'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': SELECT}}],
    })
    control = mission.MissionControl({'research_seconds': 60, 'research_model_requests': 2})
    image = Mock(return_value=b'private pixels')
    decision = review.review(agent, control, None, case, image=image, max_attempts=1)
    assert isinstance(decision, review.Partial)
    offered = vision and available
    assert ('screenshot unavailable' if offered else 'invalid decision fields') in decision.reason
    assert image.called is offered and agent._interruptible_api_call.call_count == 1
    instructions = agent._build_api_kwargs.call_args_list[0].args[0][0]['content']
    assert 'criteria-marker' in instructions and 'visual-marker' not in instructions
    assert ('select-marker' in instructions) is offered
