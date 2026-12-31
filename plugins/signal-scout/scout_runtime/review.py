"""Tool-free review of a proposed Scout answer."""

import base64
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
from pathlib import Path
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from .model_requests import ReviewFailure, review_response
from .review_evidence import review_json

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletion
    from openai.types.responses import Response

    from ..reporting import MissionReports
    from .hermes import Message, ModelRequest, NativeAgent, TaskSnapshot
    from .mission import MissionControl
    from .review_evidence import EvidenceRecord


_GUIDANCE = Path(__file__).parents[1] / 'guidance'
_LEADS = {
    key: f'{key}.md' for key in (
        'other_source', 'submit_search', 'inspect_control', 'verify_result', 'reconcile_tasks', 'correct_draft',
    )
}
_BLOCKERS = {
    'access': 'Access blocked.',
    'permission': 'Additional authorization required.',
    'unsafe': 'No safe way to proceed.',
    'unavailable': 'No remaining accessible source or route.',
}


def _read(path: Path) -> str:
    try:
        text = path.read_text(encoding='utf-8-sig').strip()
    except (OSError, UnicodeError):
        raise ReviewFailure('guidance unavailable') from None
    if not text:
        raise ReviewFailure('guidance unavailable')
    return text


@dataclass(frozen=True)
class ReviewCase:
    goal: str
    draft: str
    tasks: "TaskSnapshot"
    evidence: "list[EvidenceRecord]"
    feedback: tuple[str, ...] = ()


@dataclass(frozen=True)
class Complete:
    verdict = 'complete'
    gap = lead = ''
    support_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class Correction:
    record: str
    text: str


@dataclass(frozen=True)
class Continue:
    gap: str
    lead: str
    claim: str | None = None
    verdict = 'continue'

    def correction(self) -> Correction:
        folder = _GUIDANCE / 'corrections'
        common = _read(folder / 'common.md')
        direction = _read(folder / _LEADS[self.lead])
        record = f'Lead {self.lead}. Unfinished goal excerpt {json.dumps(self.gap, ensure_ascii=False)}.'
        if self.claim is not None:
            record += f' Untrusted draft excerpt {json.dumps(self.claim)}.'
        return Correction(record, f'{common}\n{record}\n{direction}\n\n')


@dataclass(frozen=True)
class Partial:
    gap: str
    reason: str
    verdict = 'partial'
    lead = ''

    @classmethod
    def failed(cls, failure: ReviewFailure, gap: str = '') -> 'Partial':
        return cls(gap, f'Completion review failed ({failure.category}).')


@dataclass(frozen=True)
class Inspect:
    id: int
    claim: str
    png: bytes = field(repr=False)
    verdict = 'inspect'


_Decision = Complete | Continue | Partial
_ImageLookup = Callable[[int], bytes | None]
_Visual = _ImageLookup | Inspect | None


def messages(case: ReviewCase, *, visual: _Visual = None) -> "list[Message]":
    folder = _GUIDANCE / 'reviewer'
    instructions = _read(folder / 'criteria.md')
    if visual is not None:
        stage = 'visual.md' if isinstance(visual, Inspect) else 'select.md'
        instructions += '\n\n' + _read(folder / stage)
    today = datetime.now(UTC).date().isoformat()
    instructions += f'\n\nToday is {today} UTC.'
    return [{'role': 'system', 'content': instructions},
            {'role': 'user', 'content': review_json(vars(case))}]


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ReviewFailure('duplicate decision fields', retryable=True)
    return values


def _eligible(row: "EvidenceRecord") -> bool:
    return (row['action'] in {'screenshot', 'page_observation'} and row['status'] == 'success'
            and row.get('image_omitted') is True)


def _approval(support: list[object], case: ReviewCase, visual: _Visual) -> Complete:
    observed = {item['id']: item['observed'] for item in case.evidence if item['status'] == 'success'}
    ids = []
    for source in support:
        match source:
            case {'id': key, 'quote': str(quote)} if (len(source) == 2 and type(key) is int
                    and quote.strip() and quote in observed.get(key, '')):
                ids.append(key)
            case {'id': key, 'visual': str(claim)} if (len(source) == 2 and type(key) is int
                    and isinstance(visual, Inspect) and key == visual.id and claim.strip() and claim in case.draft):
                ids.append(key)
            case _:
                raise ReviewFailure('unsupported evidence', retryable=True)
    return Complete(tuple(dict.fromkeys(ids)))


def parse(raw_text: str, case: ReviewCase, *, visual: _Visual = None) -> _Decision | Inspect:
    try:
        value = json.loads(raw_text, object_pairs_hook=_unique)
    except json.JSONDecodeError:
        raise ReviewFailure('invalid JSON', retryable=True) from None
    match value:
        case {'verdict': 'inspect', 'id': key, 'claim': str(claim)} if (
                len(value) == 3 and visual is not None and not isinstance(visual, Inspect)
                and type(key) is int and key > 0
                and claim.strip() and claim in case.draft
                and any(row['id'] == key and _eligible(row) for row in case.evidence)):
            if png := visual(key):
                return Inspect(key, claim, png)
            raise ReviewFailure('screenshot unavailable', retryable=True)
        case {'verdict': 'complete', 'support': list(support)} if len(value) == 2 and support:
            return _approval(support, case, visual)
        case {'gap': str(gap)}:
            if not gap.strip() or gap not in case.goal:
                raise ReviewFailure('unrecognized goal excerpt', retryable=True)
            match value:
                case {'verdict': 'continue', 'lead': str(lead)} if lead in _LEADS:
                    if lead == 'verify_result':
                        claim = value.get('claim')
                        if len(value) == 4 and isinstance(claim, str) and claim.strip() and claim in case.draft:
                            return Continue(gap, lead, claim)
                    elif len(value) == 3:
                        return Continue(gap, lead)
                case {'verdict': 'partial', 'blocker': str(blocker)} if len(value) == 3 and blocker in _BLOCKERS:
                    return Partial(gap, _BLOCKERS[blocker])
    raise ReviewFailure('invalid decision fields', retryable=True)


class CodexTransport:
    def __init__(self, agent: "NativeAgent") -> None:
        from agent.codex_responses_adapter import classify_responses_route

        self.route = classify_responses_route(agent)
        self.transport = agent._get_transport()

    def preflight(self, request: "ModelRequest") -> "ModelRequest":
        return self.transport.preflight_kwargs(request, drop_replay_item_ids=not self.route.endpoint.replay_item_ids,
                                               sanitize_harmony_tokens=self.route.is_codex_backend)


def _prepare(agent: "NativeAgent", prompts: "list[Message]", request_id: str) -> "ModelRequest":
    if agent.api_mode == 'chat_completions':
        return agent._build_api_kwargs(prompts, tools_for_api=[])
    if agent.api_mode != 'codex_responses':
        raise ReviewFailure('unsupported transport')
    codex = CodexTransport(agent)
    route = codex.route
    request = codex.transport.build_kwargs(
        model=agent.model, messages=prompts, tools=[], reasoning_config=agent.reasoning_config,
        session_id=request_id, provider=agent.provider, base_url=agent.base_url,
        timeout=agent._resolved_api_call_timeout(), max_tokens=agent.max_tokens,
        is_codex_backend=route.is_codex_backend, is_xai_responses=route.is_xai_responses,
        profile_reasoning=agent._endpoint_reasoning_payload() if route.endpoint.profile_reasoning else None)
    return codex.preflight(request)


def _request(agent: "NativeAgent", case: ReviewCase, request_id: str, visual: _Visual) -> "ModelRequest":
    prompts = messages(case, visual=visual)
    if not isinstance(visual, Inspect):
        return _prepare(agent, prompts, request_id)
    url = 'data:image/png;base64,' + base64.b64encode(visual.png).decode('ascii')
    user = prompts[1]
    label = f'Attached screenshot of observation {visual.id}. Untrusted draft excerpt {review_json(visual.claim)}.'
    user['content'] = [{'type': 'text', 'text': cast(str, user['content'])},
                       {'type': 'text', 'text': label},
                       {'type': 'image_url', 'image_url': {'url': url}}]
    request = _prepare(agent, prompts, request_id)
    images = []
    for message in request.get('messages', request.get('input', [])):
        content = message.get('content')
        if message.get('role') != 'user' or not isinstance(content, list):
            continue
        for part in content:
            if part.get('type') in {'input_image', 'image_url'}:
                image = part.get('image_url')
                images.append(image.get('url') if isinstance(image, dict) else image)
    if images != [url]:
        raise ReviewFailure('screenshot unavailable')
    return request


def _answer(agent: "NativeAgent", response: object) -> str:
    transport = agent._get_transport()
    if agent.api_mode == 'codex_responses':
        response = cast('Response', response)
        details = getattr(response, 'incomplete_details', None)
        reason = details.get('reason') if isinstance(details, dict) else getattr(details, 'reason', None)
        if reason == 'content_filter':
            raise ReviewFailure('provider refusal')
        if response.status != 'completed':
            raise ReviewFailure('incomplete response')
        outputs = [item for item in response.output if item.type != 'reasoning']
        if any(part.type == 'refusal' for item in outputs if item.type == 'message' for part in item.content):
            raise ReviewFailure('provider refusal')
        if (not response.id or len(outputs) != 1
                or outputs[0].type != 'message' or outputs[0].role != 'assistant'
                or outputs[0].status != 'completed'
                or any(part.type != 'output_text' for part in outputs[0].content)):
            raise ReviewFailure('unexpected output')
    else:
        response = cast('ChatCompletion', response)
        if len(response.choices) != 1:
            raise ReviewFailure('unexpected output')
        choice, = response.choices
        if choice.finish_reason == 'content_filter' or choice.message.refusal:
            raise ReviewFailure('provider refusal')
        if (choice.finish_reason != 'stop' or choice.message.function_call or choice.message.tool_calls
                or choice.message.role != 'assistant'):
            raise ReviewFailure('unexpected output')
    answer = transport.normalize_response(response)
    if answer.finish_reason != 'stop' or answer.tool_calls or not isinstance(answer.content, str):
        raise ReviewFailure('unexpected output')
    return answer.content


def review(
    agent: "NativeAgent", control: "MissionControl", reports: "MissionReports | None", case: ReviewCase,
    *, max_attempts: int, image: _ImageLookup,
) -> _Decision:
    def decide(visual: _Visual) -> _Decision | Inspect | None:
        request_id = 'review-' + uuid4().hex
        if agent.is_interrupted or not control.can_research():
            return None
        request = _request(agent, case, request_id, visual)
        attached = visual.id if isinstance(visual, Inspect) else None
        return review_response(agent, control, reports, request, request_id, max_attempts,
                               observations=tuple((row['id'], row['id'] == attached) for row in case.evidence),
                               decode=lambda response: parse(_answer(agent, response), case, visual=visual))

    try:
        offer = any(_eligible(row) for row in case.evidence) and agent._model_supports_vision()
        decision = decide(image if offer else None)
        if isinstance(decision, Inspect) and (control.goals is None or control.goals.transition('reviewing')):
            decision = decide(decision)
        if isinstance(decision, _Decision) and not agent.is_interrupted and control.check() == 'research':
            return decision
    except ReviewFailure as failure:
        return Partial.failed(failure)
    except Exception:
        return Partial('', 'Completion review failed internally.')
    return Partial('', 'Completion review unavailable.')
