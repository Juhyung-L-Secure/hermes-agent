"""Mission-owned operational dashboards and terminal research reports."""

from collections import defaultdict
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import queue
import re
import tempfile
import threading
import time
import uuid


logger = logging.getLogger(__name__)
_TOKEN_SCOPE = ('Token totals include observed research and completion review responses. '
                'They exclude unreported usage and account quota.')

_GUARDRAIL_SUFFIX = re.compile(
    r'(?:\n\n\[Tool loop (?:warning|hard stop): \w+; count=\d+; [^\]\r\n]+\])?'
    r'(?:\n\n\[hermes note: [^\]\r\n]+\])?'
)


def _now():
    return datetime.now(timezone.utc).isoformat()


def tool_result(value) -> Mapping:
    try:
        if isinstance(value, str):
            text = value.strip(' \t\r\n')
            value, end = json.JSONDecoder().raw_decode(text)
            if not _GUARDRAIL_SUFFIX.fullmatch(text, end):
                raise ValueError('Unexpected tool result suffix')
        if isinstance(value, Mapping) and value.get('_multimodal'):
            value = json.loads(value.get('text_summary'))
        if isinstance(value, Mapping):
            return value
    except (ValueError, TypeError):
        pass
    logger.warning('Scout report tool result unavailable')
    return {}


@dataclass(frozen=True)
class _ModelFact:
    key: tuple
    state: str
    usage: dict | None = None


@dataclass(frozen=True)
class _ToolFact:
    key: str
    action: str
    result: Mapping | None = None


@dataclass(frozen=True)
class _Blocker:
    origin: str
    key: str
    message: str | None


@dataclass(frozen=True)
class _TaskList:
    revision: int
    items: tuple[dict[str, str], ...]


@dataclass(frozen=True)
class _Review:
    decision: str
    rounds: int
    limit: int


@dataclass(frozen=True)
class _Final:
    outcome: str
    reason: str
    answer: str | None


@dataclass
class _Attempt:
    usage: dict | None = None
    failed: bool = False
    finished: bool = False


@dataclass
class _State:
    phase: str = 'Starting'
    attempts: dict = field(default_factory=dict)
    interval: set = field(default_factory=set)
    checkpoint_tokens: int = 0
    errors: set = field(default_factory=set)
    blockers: dict = field(default_factory=dict)
    reviews: list = field(default_factory=list)
    tasks: _TaskList = _TaskList(-1, ())
    page: dict = field(default_factory=lambda: {'url': None, 'observed_at': None, 'state': 'unavailable'})

    def accept(self, fact, stream=None):
        if isinstance(fact, _ModelFact):
            if fact.state != 'started' and fact.key not in self.attempts:
                return
            entry = self.attempts.setdefault(fact.key, _Attempt())
            self.interval.add(fact.key)
            if fact.state == 'started':
                self.phase = 'Waiting for model'
            else:
                entry.finished = True
                entry.failed |= fact.state == 'failed'
                if fact.usage is not None and entry.usage is None:
                    entry.usage = fact.usage
                if entry.failed:
                    self.errors.add(('model', fact.key))
                self.phase = 'Running'
        elif isinstance(fact, _Review):
            self.reviews.append(fact)
        elif isinstance(fact, _ToolFact):
            if fact.result is None:
                self.phase = {'scout_report_blocker': 'Updating blockers', 'todo_list': 'Updating task list'}.get(
                    fact.action, 'Working in browser')
                return
            self.phase = 'Running'
            data = fact.result.get('data', {})
            observation = data.get('observation', {})
            if isinstance(observation.get('url'), str):
                self.page = {'url': observation['url'], 'observed_at': _now(), 'state': 'last_known'}
            triage = data.get('triage', {})
            if triage.get('operational_failure'):
                self.errors.add(('browser', fact.key))
            if triage.get('browser_use') in {'unavailable', 'blocked', 'uncontained', 'restart_required'}:
                self.blockers[('runtime', 'browser')] = fact.result.get('reason') or 'Browser control unavailable.'
            elif triage.get('browser_use') == 'ready':
                self.blockers.pop(('runtime', 'browser'), None)
        elif isinstance(fact, _Blocker):
            key = (fact.origin, fact.key)
            if fact.message is None:
                self.blockers.pop(key, None)
            else:
                self.blockers[key] = fact.message
        elif isinstance(fact, _TaskList):
            if fact.revision > self.tasks.revision:
                self.tasks = fact
                if stream is not None:
                    stream.publish(revision=fact.revision, tasks=list(fact.items))
            self.phase = 'Running'

    @staticmethod
    def measurement(entries, *, empty_known=False):
        entries = list(entries)
        known = [value.usage['total_tokens'] for value in entries if value.usage is not None]
        unknown = any(value.usage is None or value.failed or not value.finished for value in entries)
        total = sum(known) if known else (0 if empty_known and not entries else None)
        return {'reported_tokens': total, 'status': 'unavailable' if total is None else 'partial' if unknown else 'reported'}

    def dashboard(self, *, started_at, generated_at):
        requests = defaultdict(int)
        for session, request, _attempt in self.attempts:
            requests[(session, request)] += 1
        pending = {key for key, value in self.attempts.items() if not value.finished}
        interval = self.measurement((self.attempts[key] for key in self.interval | pending),
                                   empty_known=bool(self.attempts))
        if interval['reported_tokens'] is not None:
            interval['reported_tokens'] = sum(value.usage['total_tokens'] for value in self.attempts.values()
                if value.usage is not None) - self.checkpoint_tokens
        dashboard = {
            'current_page': dict(self.page),
            'operational_health': {'state': self.phase, 'model_calls': len(self.attempts),
                'technical_errors': len(self.errors), 'retries': sum(max(0, count - 1) for count in requests.values())},
            'token_usage': {'interval': interval,
                'mission': self.measurement(self.attempts.values()),
                'scope': _TOKEN_SCOPE,
                'interval_started_at': started_at, 'observed_at': generated_at},
            'blockers': [{'origin': origin, 'id': key, 'message': message}
                for (origin, key), message in sorted(self.blockers.items())],
            'tasks': [item.copy() for item in self.tasks.items],
        }
        if self.reviews:
            last = self.reviews[-1]
            dashboard['completion_review'] = {'decisions': [value.decision for value in self.reviews],
                                              'extra_rounds': last.rounds, 'limit': last.limit}
        return dashboard


def _tokens(value):
    if value['reported_tokens'] is None:
        return 'Unavailable'
    suffix = ' reported, partial measurement' if value['status'] == 'partial' else ''
    return str(value['reported_tokens']) + suffix


def dashboard_text(value):
    page = value['current_page']
    location = page['url'] or 'Unavailable'
    if page['observed_at']:
        location += f" ({page['state']}, observed {page['observed_at']})"
    health, usage = value['operational_health'], value['token_usage']
    blockers = '\n'.join('  ' + line for row in value['blockers']
                         for line in (row['origin'] + ': ' + row['message']).splitlines()) or '  None reported'
    tasks = '\n'.join('  ' + line for item in value['tasks']
                      for line in f"[{item['status']}] {item['content']}".splitlines()) or '  No tasks'
    review = value.get('completion_review')
    summary = (f"  Completion reviews: {', '.join(review['decisions'])}\n"
               f"  Extra research rounds: {review['extra_rounds']} of {review['limit']}\n") if review else ''
    return (f"Current page: {location}\n\nOperational health:\n"
        f"  State: {health['state']}\n  Model calls: {health['model_calls']}\n"
        f"  Technical errors: {health['technical_errors']}\n  Retries: {health['retries']}\n"
        f"{summary}\n"
        f"Token usage:\n  Since previous report: {_tokens(usage['interval'])}\n"
        f"  Mission total: {_tokens(usage['mission'])}\n\nBlockers:\n{blockers}\n\nTask list\n{tasks}\n")


class MissionReports:
    def __init__(self, goal, settings, console, *, delivery=None, stream=None):
        from hermes_constants import get_hermes_home

        self.goal, self.settings, self.console = goal, settings, console
        self.effective_goal = goal
        self._stream = stream
        self._delivery = delivery
        self.directory = get_hermes_home() / 'signal-scout' / 'missions' / uuid.uuid4().hex
        self._queue = queue.Queue()
        self._lock = threading.Lock()
        self._closing = threading.Event()
        self._worker = None
        self._agent = None
        self._page = None
        self.saved = False
        self.started_at = _now()

    def __enter__(self):
        try:
            self.directory.mkdir(parents=True, mode=0o700)
            self.console.progress('Scout reports %s', self.directory)
        except OSError:
            logger.exception('Scout report directory unavailable')
            self.console.progress('Scout report storage unavailable.')
        self._worker = threading.Thread(target=self._run, name='scout-reports', daemon=True)
        self._worker.start()
        return self

    def observe(self, fact):
        with self._lock:
            if self._closing.is_set():
                return False
            self._queue.put(fact)
            return True

    def model(self, key, state, usage=None):
        if usage is not None:
            total = usage.get('total_tokens') if isinstance(usage, dict) else None
            usage = {'total_tokens': total} if type(total) is int and total >= 0 else None
        self.observe(_ModelFact(key, state, usage))

    def review(self, decision, rounds, limit):
        self.observe(_Review(decision, rounds, limit))
        self.console.progress('Scout completion review %s. Extra rounds %s of %s.', decision, rounds, limit)

    def callback(self, name):
        original = getattr(self.console, name)

        def receive(identifier, tool_name, args, result=None):
            if tool_name in {'skills_list', 'skill_view'}:
                if name == 'tool_start':
                    self.console.progress('Scout skill lookup %s.', tool_name)
                return
            if tool_name == 'todo':
                tool_name = 'todo_list'
            value = tool_result(result) if name == 'tool_complete' else None
            if tool_name == 'todo_list' and value is not None and 'todos' in value:
                self.observe(_TaskList(value['revision'], tuple(item.copy() for item in value['todos'])))
            else:
                self.observe(_ToolFact(identifier, args.get('action', tool_name), value))
            if tool_name != 'todo_list':
                if value is None:
                    return original(identifier, tool_name, args)
                return original(identifier, tool_name, args, value)
        return receive

    @contextmanager
    def bind(self, agent):
        global _binding
        with _binding_lock:
            if _binding is not None:
                raise RuntimeError('Scout reporting is already bound.')
            self._agent = agent
            _binding = self
        try:
            yield
        finally:
            with _binding_lock:
                if _binding is self:
                    _binding = None
                self._agent = None

    def watch_page(self, observer):
        with self._lock:
            self._page = observer

    def finish(self, outcome, reason='', answer=None):
        deadline = time.monotonic() + self.settings['shutdown_timeout_seconds']
        with self._lock:
            if not self._closing.is_set():
                self._closing.set()
                self._queue.put(_Final(outcome, reason, answer))
        if self._worker is not None:
            self._worker.join(timeout=max(0, deadline - time.monotonic()))
        if self._delivery is not None:
            try:
                self._delivery.close(deadline)
            except Exception:
                logger.warning('Scout Discord delivery unconfirmed at shutdown.')
        if not self.saved:
            logger.error('Scout final report unavailable directory=%s', self.directory)
            self.console.progress('Scout final report unavailable. See native errors.log.')
        return self.saved

    def __exit__(self, kind, error, _traceback):
        if not self._closing.is_set():
            self.finish('cancelled' if kind is KeyboardInterrupt else 'failed',
                        'Operator cancellation.' if kind is KeyboardInterrupt else 'Mission ended without completed findings.')

    def _write(self, name, value):
        target = self.directory / name
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=target.parent, delete=False) as file:
                temporary = Path(file.name)
                file.write(value)
            temporary.replace(target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _documents(self, prefix, value, text):
        try:
            self._write(prefix + '.json', json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + '\n')
            self._write(prefix + '.md', text)
        except (OSError, ValueError):
            logger.exception('Scout report write failed directory=%s document=%s', self.directory, prefix)
            self.console.progress('Scout report write failed. See native errors.log.')
            return False
        if self._delivery is not None:
            try:
                self._delivery.offer(text, value.get('outcome'))
            except Exception:
                logger.warning('Scout Discord sender unavailable.')
        return True

    def _refresh_page(self, state):
        with self._lock:
            observer = self._page
        if observer is None:
            return
        try:
            page = observer(self.settings['page_timeout_seconds'])
            if page.get('url'):
                state.page = {key: page[key] for key in ('url', 'observed_at', 'state')}
            elif state.page['url']:
                state.page['state'] = 'last_known'
            if page.get('recovering'):
                state.phase = 'Recovering browser'
        except Exception:
            logger.exception('Scout report page observation unavailable')
            if state.page['url']:
                state.page['state'] = 'last_known'

    def _run(self):
        state = _State()
        interval_started = self.started_at
        deadline = time.monotonic() + self.settings['interval_seconds']
        sequence = 0
        while True:
            try:
                fact = self._queue.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                fact = None
            if isinstance(fact, _Final):
                state.phase = {'completed': 'Completed', 'cancelled': 'Cancelled',
                               'incomplete': 'Incomplete'}.get(fact.outcome, 'Failed')
                generated = _now()
                dashboard = state.dashboard(started_at=interval_started, generated_at=generated)
                answer = fact.answer if isinstance(fact.answer, str) and fact.answer.strip() else 'No completed findings available.'
                reason = fact.reason or {'completed': 'Research completed.', 'cancelled': 'Operator cancellation.',
                    'failed': 'Mission failed.'}.get(fact.outcome, 'Research incomplete.')
                value = {'mission_id': self.directory.name, 'goal': self.goal, 'outcome': fact.outcome,
                    'stop_reason': reason, 'started_at': self.started_at, 'finished_at': generated,
                    'findings': answer, 'limitations': [_TOKEN_SCOPE],
                    'dashboard': dashboard}
                goals = f"Goal: {self.goal}\n\n"
                if self.effective_goal != self.goal:
                    value['effective_goal'] = self.effective_goal
                    goals += f"Effective goal: {self.effective_goal}\n\n"
                text = (f"# Research report\n\n{goals}Outcome: {fact.outcome}\n\n"
                    f"Stop reason: {reason}\n\n{answer}\n\n"
                    '## Execution summary\n\n' + dashboard_text(dashboard) + '\n'
                    f'{_TOKEN_SCOPE}\n')
                self.saved = self._documents('report', value, text)
                if self._stream is not None:
                    self._stream.publish(phase=fact.outcome)
                return
            if fact is not None:
                state.accept(fact, self._stream)
            if time.monotonic() >= deadline and not self._closing.is_set():
                while True:
                    try:
                        pending = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if isinstance(pending, _Final):
                        self._queue.put(pending)
                        break
                    state.accept(pending, self._stream)
                self._refresh_page(state)
                if not self._closing.is_set():
                    generated = _now()
                    value = state.dashboard(started_at=interval_started, generated_at=generated)
                    text = dashboard_text(value)
                    if self._documents(f'periodic/{sequence + 1:06d}', value, text):
                        sequence += 1
                        state.interval.clear()
                        state.checkpoint_tokens = sum(entry.usage['total_tokens'] for entry in state.attempts.values()
                                                     if entry.usage is not None)
                        interval_started = generated
                    self.console.progress('%s', text)
                deadline = time.monotonic() + self.settings['interval_seconds']


_binding = None
_binding_lock = threading.Lock()
_SCHEMA = {'name': 'scout_report_blocker',
    'description': 'Report or resolve a current website blocker. This changes report status only and performs no browser action.',
    'parameters': {'type': 'object', 'properties': {
        'operation': {'type': 'string', 'enum': ['set', 'clear']},
        'key': {'type': 'string', 'description': 'Stable short blocker ID.'},
        'message': {'type': 'string', 'description': 'Required for set; omit for clear.'}},
        'required': ['operation', 'key'], 'additionalProperties': False}}


def _blocker(args, *, session_id='', **_):
    valid = (isinstance(args, dict) and isinstance(args.get('operation'), str) and args['operation'] in {'set', 'clear'}
        and isinstance(args.get('key'), str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', args['key']))
    if valid:
        valid = ((args['operation'] == 'clear' and set(args) == {'operation', 'key'})
            or (args['operation'] == 'set' and set(args) == {'operation', 'key', 'message'}
                and isinstance(args['message'], str) and 0 < len(args['message'].strip()) <= 2000))
    if not valid:
        return json.dumps({'status': 'rejected', 'reason': 'Expected set with key and message, or clear with key.'})
    with _binding_lock:
        binding = _binding
        if binding is None or binding._agent is None or session_id != binding._agent.session_id:
            return json.dumps({'status': 'rejected', 'reason': 'Scout reporting is not bound to this mission.'})
        accepted = binding.observe(_Blocker('researcher', args['key'], args.get('message')))
    return json.dumps({'status': 'success' if accepted else 'rejected',
        'reason': None if accepted else 'Scout reporting has closed.'})


def register(ctx):
    ctx.register_tool(name='scout_report_blocker', toolset='signal_scout_reporting', schema=_SCHEMA, handler=_blocker)
