from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING

if __package__ == 'reporting':
    from scout_runtime.actions import ACTION_FIELDS, VISION_ACTIONS
else:
    from ..scout_runtime.actions import ACTION_FIELDS, VISION_ACTIONS

if TYPE_CHECKING:
    from ..scout_runtime.browser.observation import PageObservation
    from ..scout_runtime.browser.results import BrowserResult
    from ..scout_runtime.hermes import Task
    from ..scout_runtime.model_requests import AttemptKey

logger = logging.getLogger(__name__)
MAX_BYTES = 8 * 1024 * 1024
_LIMIT = 256
_URL_QUOTES = {'"': '"', "'": "'", '`': '`', '<': '>', '(': ')', '[': ']', '“': '”', '‘': '’'}
_COMMON = frozenset({'schema_version', 'mission_id', 'seq', 'elapsed_ms', 'kind', 'goal_revision'})
_TOOL = 'call_id request_id attempt tool action task_ids status duration_ms effect'
_FIELDS = {
    'goal_applied': '', 'goal_queued': '', 'goal_rejected': '',
    'tasks': 'call_id task_revision task_ids pending in_progress completed cancelled',
    'tool_start': _TOOL, 'tool_result': _TOOL,
    'action': ('call_id action observation_id target ref_id page_id status started effect failure recovery '
               'snapshot image_captured navigation navigation_match duration_ms'),
    'observation': 'observation_id page_id snapshot changes refs image_captured status failure recovery',
    'idle_crash': 'failure recovery',
    'dispatch': ('request_id attempt phase review_round task_revision task_ids observation_ids image_ids '
                 'replay_ids omitted_ids proposed_revision'),
    'response': ('request_id attempt phase review_round status duration_ms failure retryable input_tokens '
                 'cached_input_tokens output_tokens total_tokens'),
    'review': 'request_id review_round decision applied lead gap_start gap_length support_ids',
    'end': 'dropped outcome',
}
_ALLOWED = {kind: _COMMON.union(fields.split(), {'omitted'}) for kind, fields in _FIELDS.items()}
_LISTS = frozenset(('task_ids pending in_progress completed cancelled refs observation_ids image_ids '
                    'replay_ids omitted_ids support_ids').split())
_FLAGS = frozenset({'applied', 'started', 'snapshot', 'image_captured', 'retryable', 'omitted'})
_LABELS = {
    'tool': {'browser_scout', 'todo_list', 'skills_list', 'skill_view', 'scout_report_blocker', 'unknown'},
    'action': {'unknown', *ACTION_FIELDS},
    'phase': {'research', 'review', 'report_only', 'compression'},
    'decision': {'complete', 'continue', 'partial'},
    'lead': {'other_source', 'submit_search', 'inspect_control', 'verify_result', 'reconcile_tasks', 'correct_draft'},
    'outcome': {'completed', 'failed', 'incomplete', 'cancelled'},
    'status': {'success', 'completed', 'failed', 'rejected', 'incomplete', 'fatal', 'unavailable',
               'timeout', 'cancelled', 'revoked', 'unknown'},
    'effect': {'acknowledged', 'not_started', 'unknown'},
    'target': {'reference', 'coordinate', 'tab', 'host', 'key', 'direction', 'unknown'},
    'navigation': {'ready', 'current', 'same_document', 'restored', 'download_denied', 'unconfirmed',
                   'observation_timeout', 'loading_error', 'unknown'},
    'navigation_match': {'active_request', 'prior_visit', 'observed_link', 'unknown'},
    'recovery': {'reconnected', 'restarted', 'fresh_tab', 'page_unavailable', 'unavailable', 'busy',
                 'failed', 'pending', 'exhausted', 'unknown'},
    'failure': {'unknown', 'rejected', 'request_format', 'point_unavailable', 'worker_timeout',
                'command_timeout', 'context_changed', 'frame_unavailable', 'inspection_failed',
                'cleanup_unavailable', 'control_lost', 'owner_check_failed', 'renderer_crash', 'ownership', 'protection',
                'observation_timeout', 'loading_error', 'download_denied', 'timeout', 'cancelled',
                'revoked', 'provider', 'auth', 'auth_permanent', 'billing', 'rate_limit',
                'upstream_rate_limit', 'overloaded', 'server_error', 'context_overflow', 'payload_too_large',
                'image_too_large', 'image_corrupt', 'incomplete_response', 'format_error',
                'multimodal_tool_content_unsupported', 'invalid_provider_response', 'invalid_json',
                'invalid_decision_fields', 'duplicate_decision_fields', 'unsupported_evidence',
                'unrecognized_goal_excerpt', 'provider_refusal', 'unexpected_output', 'research_timeout'},
}


def _number(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**53


def _valid_field(key: str, value: object) -> bool:
    if key in _LABELS:
        return isinstance(value, str) and value in _LABELS[key]
    if key in _FLAGS:
        return type(value) is bool
    if key in _LISTS:
        return isinstance(value, list) and len(value) <= _LIMIT and all(_number(item) for item in value)
    return _number(value)


def valid_event(value: object, mission_id: str) -> bool:
    if not isinstance(value, dict) or not _COMMON.issubset(value):
        return False
    kind = value['kind']
    if not isinstance(kind, str) or kind not in _ALLOWED or not value.keys() <= _ALLOWED[kind]:
        return False
    if 'navigation_match' in value and (
            value.get('action') != 'navigate' or value.get('status') in ('rejected', 'revoked')):
        return False
    return (value['mission_id'] == mission_id and value['schema_version'] == 1
            and all(_valid_field(k, v) for k, v in value.items() if k not in {'mission_id', 'kind'})
            and value['seq'] > 0 and (kind != 'end' or 'dropped' in value and 'outcome' in value))


def _label(name: str, value: object) -> str:
    return value if isinstance(value, str) and value in _LABELS[name] else 'unknown'


def _failure(reason: str | None) -> str | None:
    if not reason:
        return None
    category = reason.lower().replace(' ', '_')
    return category if category in _LABELS['failure'] else _label('failure', category.removeprefix('provider_'))


def _in_request(goal: str, fingerprint: bytes) -> bool:
    for token in goal.split():
        # Punctuation may belong to a bare URL. Only discard it outside a matched pair.
        if closing := _URL_QUOTES.get(token[0]):
            quoted = token.rstrip('.,;:!?')
            if not quoted.endswith(closing):
                continue
            token = quoted[1:-1]
        if token[:8].lower().startswith(('http://', 'https://')) and token.isascii():
            if hashlib.sha256(token.encode()).digest() == fingerprint:
                return True
    return False


@dataclass(frozen=True)
class TokenCounts:
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None

    @property
    def reported(self) -> int | None:
        if self.total_tokens is not None:
            return self.total_tokens
        return self.input_tokens if self.input_tokens is not None else self.output_tokens


def token_counts(usage: object) -> TokenCounts:
    def read(value: object, key: str) -> object:
        return value.get(key) if isinstance(value, Mapping) else getattr(value, key, None)

    def count(*names: str) -> int | None:
        for name in names:
            value = usage
            for part in name.split('.'):
                value = read(value, part)
            if type(value) is int and _number(value):
                return value
        return None

    incoming = count('prompt_tokens', 'input_tokens')
    outgoing = count('output_tokens', 'completion_tokens')
    total = count('total_tokens')
    if total is None and incoming is not None and outgoing is not None and _number(incoming + outgoing):
        total = incoming + outgoing
    cached = count('input_tokens_details.cached_tokens', 'prompt_tokens_details.cached_tokens',
                   'cache_read_input_tokens', 'prompt_cache_hit_tokens', 'cached_tokens',
                   'cache_read_tokens', 'cached_input_tokens')
    return TokenCounts(incoming, cached, outgoing, total)


@dataclass
class _Call:
    identifier: int
    request: int | None
    attempt: int | None
    start: int | None = None
    action: str | None = None
    effect: str = 'unknown'
    finished: bool = False


@dataclass
class _Dispatch:
    request: int
    phase: str
    started: int
    review: int | None


Payload = dict[str, object]
Event = Callable[['Recorder'], Payload | None]


class Recorder:
    def __init__(self, directory: Path) -> None:
        self._path = directory / 'events.jsonl'
        self._origin = time.monotonic()
        self._elapsed = self._sequence = self._dropped = 0
        self._remaining = MAX_BYTES
        self._full = False
        self._first = True
        self._failed = False
        self._revision = self._review_round = 0
        self._review_request: int | None = None
        self._requests: dict[tuple[str, str], int] = {}
        self._attempts: dict[AttemptKey, _Dispatch] = {}
        self._current: tuple[int | None, int | None] = (None, None)
        self._calls: dict[str, _Call] = {}
        self._tasks: dict[str, int] = {}
        self._active: list[int] = []
        self._task_revision: int | None = None
        self._pages: dict[str, int] = {}
        self._visits: deque[bytes] = deque(maxlen=_LIMIT)
        self._links: deque[bytes] = deque(maxlen=_LIMIT)
        self._refs: dict[str, int] = {}
        self._observed: set[int] = set()
        self._sent: dict[bool, set[int]] = {True: set(), False: set()}

    def capture(self, event: Event, *, terminal: bool = False) -> bytes | None:
        if self._failed:
            return None
        self._elapsed = int((time.monotonic() - self._origin) * 1000)
        try:
            if not self._full or terminal:
                fields = event(self)
                if fields is None:
                    return None
                row: Payload = dict(schema_version=1, mission_id=self._path.parent.name, seq=self._sequence + 1,
                                    elapsed_ms=self._elapsed, goal_revision=self._revision)
                for key, value in fields.items():
                    if isinstance(value, list) and len(value) > _LIMIT:
                        row['omitted'] = True
                        value = value[:_LIMIT]
                    if value is not None:
                        row[key] = value
                if not valid_event(row, self._path.parent.name):
                    raise ValueError('Invalid Scout event')
                line = (json.dumps(row, separators=(',', ':')) + '\n').encode()
                if len(line) + (0 if terminal else 512) <= self._remaining:
                    self._remaining -= len(line)
                    self._sequence += 1
                    return line
                self._full = True
        except Exception:  # health: allow BLE001 -- Event callbacks can fail with private data and must never stop a mission.
            logger.warning('Scout event unavailable. The mission record is partial.')
        self._dropped += 1
        self._sequence += 1
        return None

    def append(self, line: bytes) -> None:
        if self._failed:
            return
        try:
            mode = os.O_CREAT | os.O_EXCL if self._first else os.O_APPEND
            fd = os.open(self._path, os.O_WRONLY | os.O_NOFOLLOW | mode, 0o600)
            with os.fdopen(fd, 'ab') as stream:
                stream.write(line)
            self._first = False
        except OSError:
            self._failed = True
            logger.warning('Scout event storage unavailable. The mission record is partial.')

    def goal(self, kind: str, revision: int) -> Payload:
        if kind == 'goal_applied':
            self._revision = revision
        return dict(kind=kind, goal_revision=revision)

    def end(self, outcome: str) -> Payload:
        return dict(kind='end', outcome=outcome, dropped=self._dropped)

    def _call(self, identifier: str) -> _Call:
        return self._calls.setdefault(identifier, _Call(self._sequence + 1, *self._current))

    def tasks(self, identifier: str, revision: int, tasks: tuple["Task", ...]) -> Payload | None:
        if self._task_revision is not None and revision <= self._task_revision:
            return None
        self._task_revision = revision
        groups: dict[str, list[int]] = {name: [] for name in ('pending', 'in_progress', 'completed', 'cancelled')}
        ids = []
        for task in tasks[:_LIMIT]:
            key = self._tasks.setdefault(task['id'], len(self._tasks) + 1)
            groups[task['status']].append(key)
            ids.append(key)
        self._active = groups['in_progress']
        return dict(kind='tasks', call_id=self._call(identifier).identifier, task_revision=revision,
                    task_ids=ids, omitted=len(tasks) > _LIMIT, **groups)

    def tool(
        self, identifier: str, tool: str, action: object, result: Mapping[str, object] | None,
    ) -> Payload | None:
        if result is None:
            self._calls[identifier] = _Call(self._sequence + 1, *self._current, start=self._elapsed)
        call = self._call(identifier)
        if call.finished:
            return None
        if tool == 'browser_scout' and call.action is None:
            call.action = _label('action', action)
        fields: Payload = dict(kind='tool_start', call_id=call.identifier, request_id=call.request,
                               attempt=call.attempt, tool=_label('tool', tool), action=call.action,
                               task_ids=self._active)
        if result is not None:
            call.finished = True
            status = _label('status', result.get('status'))
            if status == 'unknown':
                if type(result.get('success')) is bool:
                    status = 'success' if result['success'] else 'failed'
                elif tool == 'todo_list' and 'todos' in result:
                    status = 'success'
                elif result.get('error'):
                    status = 'failed'
            if status == 'rejected':
                call.effect = 'not_started'
            fields.update(kind='tool_result', status=status,
                          duration_ms=self._elapsed - call.start if call.start is not None else None)
        if tool == 'browser_scout':
            fields['effect'] = call.effect
        return fields

    def _navigation_match(self, goal: str, fingerprint: bytes) -> str:
        if _in_request(goal, fingerprint):
            return 'active_request'
        if fingerprint in self._visits:
            return 'prior_visit'
        return 'observed_link' if fingerprint in self._links else 'unknown'

    def action(
        self, identifier: str, name: str, target: dict[str, str], result: "BrowserResult", observation_id: int | None,
        *, goal: str = '',
    ) -> Payload:
        call = self._call(identifier)
        data = result['data']
        status = result['status']
        page = data.get('target_id')
        nav = data.get('observation', {})
        match = None
        if observation_id is not None:
            self._observed.add(observation_id)
            if name == 'navigate' and 'requested_fingerprint' in target and status != 'rejected':
                match = self._navigation_match(goal, bytes.fromhex(target['requested_fingerprint']))
            if status == 'success':
                self._links.extend(data.get('link_fingerprints', ()))
                if nav.get('state') in ('ready', 'restored', 'same_document', 'current') and nav['url'].isascii():
                    self._visits.append(hashlib.sha256(nav['url'].encode()).digest())
        operation = data.get('operation', {})
        failure = data.get('failure', {})
        reason = failure.get('kind') or data.get('error', {}).get('kind')
        recovery = data.get('recovery', {}).get('kind')
        effect = operation.get('remote_effects') or failure.get('remote_effects')
        if effect is None and nav.get('commands_acknowledged'):
            effect = 'acknowledged'
        call.effect = 'not_started' if status == 'rejected' else _label('effect', effect)
        targets = {'ref': 'reference', 'requested_host': 'host', 'target_id': 'tab',
                   'key': 'key', 'direction': 'direction'}
        kind = next((value for key, value in targets.items() if key in target), None)
        if name in VISION_ACTIONS and (status == 'success' or result['execution_started']):
            kind = 'coordinate'
        ref = target.get('ref')
        return dict(kind='action', call_id=call.identifier, action=_label('action', name), observation_id=observation_id,
                    target=kind, ref_id=self._refs.setdefault(ref, len(self._refs) + 1) if ref else None,
                    page_id=self._pages.setdefault(page, len(self._pages) + 1) if page else None,
                    status=status if observation_id is not None else 'revoked',
                    started=result['execution_started'], effect=call.effect,
                    failure=_failure(reason or ('rejected' if status == 'rejected' else None)),
                    recovery=_label('recovery', recovery) if recovery else None,
                    snapshot='snapshot' in data, image_captured='screenshot' in data,
                    navigation=_label('navigation', nav.get('state')) if nav else None,
                    navigation_match=match,
                    duration_ms=self._elapsed - call.start if call.start is not None else None)

    def idle_crash(self, recovery: str) -> Payload:
        return dict(kind='idle_crash', failure='renderer_crash', recovery=_label('recovery', recovery))

    def observation(self, key: int, page: "PageObservation", status: str) -> Payload:
        self._observed.add(key)
        if status == 'success':
            self._links.extend(page.link_fingerprints)
        data = page.failure.get('data', {}) if page.failure else {}
        recovery = data.get('recovery', {}).get('kind')
        reason = data.get('failure', {}).get('kind')
        refs = [self._refs.setdefault(ref, len(self._refs) + 1)
                for text in page.changes for ref in re.findall(r'\[(@s[1-9][0-9]*)\]', text)]
        target = page.target_id
        return dict(kind='observation', observation_id=key, snapshot=page.snapshot is not None,
                    changes=len(page.changes), refs=refs, image_captured=page.png is not None, status=status,
                    page_id=self._pages.setdefault(target, len(self._pages) + 1) if target else None,
                    failure=_failure(reason), recovery=_label('recovery', recovery) if recovery else None)

    def dispatch(
        self, key: "AttemptKey", phase: str, observations: tuple[tuple[int, bool], ...],
        proposed_revision: int | None,
    ) -> Payload:
        request = self._requests.setdefault(key[:2], len(self._requests) + 1)
        review = phase == 'review'
        if review:
            self._review_request = request
        elif phase != 'compression':
            self._current = request, key[2]
        attempt = _Dispatch(request, phase, self._elapsed, self._review_round + 1 if review else None)
        self._attempts[key] = attempt
        if phase == 'compression':
            return dict(kind='dispatch', request_id=request, attempt=key[2], phase=phase)
        ids = [item for item, _ in observations]
        replay = [item for item in ids if item in self._sent[review]]
        self._sent[review].update(ids)
        return dict(kind='dispatch', request_id=request, attempt=key[2], phase=phase, review_round=attempt.review,
                    task_ids=self._active, task_revision=self._task_revision, proposed_revision=proposed_revision,
                    observation_ids=ids, image_ids=[item for item, image in observations if image],
                    replay_ids=replay, omitted_ids=sorted(self._observed.difference(ids)))

    def response(
        self, key: "AttemptKey", status: str, usage: TokenCounts, failure: str | None, retryable: bool | None,
    ) -> Payload | None:
        attempt = self._attempts.pop(key, None)
        if attempt is None:
            return None
        fields: Payload = dict(kind='response', request_id=attempt.request, attempt=key[2], phase=attempt.phase,
                               review_round=attempt.review, status=status, duration_ms=self._elapsed - attempt.started,
                               failure=_failure(failure), retryable=retryable)
        fields.update(asdict(usage))
        return fields

    def review(
        self, decision: str, applied: bool, lead: str, goal: str, gap: str, support: tuple[int, ...],
    ) -> Payload:
        self._review_round += 1
        request, self._review_request = self._review_request, None
        return dict(kind='review', review_round=self._review_round, request_id=request, decision=decision,
                    applied=applied, lead=lead or None, support_ids=list(support),
                    gap_start=goal.find(gap) if gap else None, gap_length=len(gap) if gap else None)
