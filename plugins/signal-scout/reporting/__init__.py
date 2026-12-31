"""Mission-owned operational dashboards and terminal research reports."""

from collections import defaultdict
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
import queue
import re
import tempfile
import threading
import time
from types import TracebackType
from typing import TYPE_CHECKING, Literal, NotRequired, Protocol, Self, TypedDict, cast
import uuid

from .events import Event, Recorder, TokenCounts, token_counts

if TYPE_CHECKING:
    from ..missions.console import MissionConsole
    from ..missions.control import ControlStream
    from ..scout_runtime.browser.owner import SelectedPage
    from ..scout_runtime.browser.triage import PublicTriage
    from ..scout_runtime.hermes import NativeAgent, PluginContext, Task, ToolArgs
    from ..scout_runtime.model_requests import AttemptKey
    from ..scout_runtime.settings import ReportingSettings
    from .discord import Delivery


logger = logging.getLogger(__name__)
_TOKEN_SCOPE = ('Token totals include observed research and completion review responses, finalization '
                'and compression attributed to this mission. They exclude unreported usage and account quota.')

_GUARDRAIL_SUFFIX = re.compile(
    r'(?:\n\n\[Tool loop (?:warning|hard stop): \w+; count=\d+; [^\]\r\n]+\])?'
    r'(?:\n\n\[hermes note: [^\]\r\n]+\])?'
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


class _ObservedPage(TypedDict):
    url: str


class _ToolData(TypedDict, total=False):
    observation: _ObservedPage
    triage: "PublicTriage"


class _ToolResult(TypedDict, total=False):
    status: str
    reason: str | None
    data: _ToolData
    todos: list["Task"]
    revision: int


class _ToolCallback(Protocol):
    def __call__(self, identifier: str, tool_name: str, args: "ToolArgs", result: object = None) -> None: ...


def tool_result(value: object) -> _ToolResult:
    try:
        if isinstance(value, str):
            text = value.strip(' \t\r\n')
            value, end = json.JSONDecoder().raw_decode(text)
            if not _GUARDRAIL_SUFFIX.fullmatch(text, end):
                raise ValueError('Unexpected tool result suffix')
        if isinstance(value, Mapping) and value.get('_multimodal'):
            value = json.loads(value.get('text_summary', ''))
        if isinstance(value, Mapping):
            return cast(_ToolResult, value)
    except (ValueError, TypeError):
        pass
    logger.warning('Scout report tool result unavailable')
    return {}


class _Measurement(TypedDict):
    reported_tokens: int | None
    status: Literal['reported', 'partial', 'unavailable']


class _TokenReport(TypedDict):
    interval: _Measurement
    mission: _Measurement
    scope: str
    interval_started_at: str
    observed_at: str


class _Health(TypedDict):
    state: str
    model_calls: int
    technical_errors: int
    retries: int


class _BlockerReport(TypedDict):
    origin: str
    id: str
    message: str


class _ReviewReport(TypedDict):
    decisions: list[str]
    extra_rounds: int
    limit: int


class Dashboard(TypedDict):
    current_page: "SelectedPage"
    operational_health: _Health
    token_usage: _TokenReport
    blockers: list[_BlockerReport]
    tasks: list["Task"]
    completion_review: NotRequired[_ReviewReport]


class FinalReport(TypedDict):
    mission_id: str
    goal: str
    effective_goal: NotRequired[str]
    outcome: str
    stop_reason: str
    started_at: str
    finished_at: str
    findings: str
    limitations: list[str]
    dashboard: Dashboard


@dataclass(frozen=True)
class _ModelFact:
    key: "AttemptKey"
    state: str
    usage: TokenCounts | None = None
    phase: str = 'research'


@dataclass(frozen=True)
class _ToolFact:
    key: str
    tool: str
    result: _ToolResult | None = None


@dataclass(frozen=True)
class _IdleCrash:
    recovery: str


@dataclass(frozen=True)
class _Blocker:
    origin: str
    key: str
    message: str | None


@dataclass(frozen=True)
class _TaskList:
    revision: int
    items: tuple["Task", ...]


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


_Fact = _ModelFact | _ToolFact | _IdleCrash | _Blocker | _TaskList | _Review


@dataclass
class _Attempt:
    usage: TokenCounts | None = None
    failed: bool = False
    finished: bool = False


@dataclass
class _State:
    phase: str = 'Starting'
    attempts: dict["AttemptKey", _Attempt] = field(default_factory=dict)
    interval: set["AttemptKey"] = field(default_factory=set)
    checkpoint_tokens: int = 0
    errors: set[tuple[str, "AttemptKey | str"]] = field(default_factory=set)
    idle_crashes: int = 0
    blockers: dict[tuple[str, str], str] = field(default_factory=dict)
    reviews: list[_Review] = field(default_factory=list)
    tasks: _TaskList = _TaskList(-1, ())
    page: "SelectedPage" = field(default_factory=lambda: {'url': None, 'observed_at': None, 'state': 'unavailable'})

    def accept(self, fact: _Fact, stream: "ControlStream | None" = None) -> None:
        if isinstance(fact, _ModelFact):
            if fact.state != 'started' and fact.key not in self.attempts:
                return
            entry = self.attempts.setdefault(fact.key, _Attempt())
            self.interval.add(fact.key)
            if fact.phase != 'compression':
                self.phase = 'Waiting for model' if fact.state == 'started' else 'Running'
            if fact.state != 'started':
                entry.finished = True
                entry.failed |= fact.state == 'failed'
                if fact.usage is not None and entry.usage is None:
                    entry.usage = fact.usage
                if entry.failed:
                    self.errors.add(('model', fact.key))
        elif isinstance(fact, _Review):
            self.reviews.append(fact)
        elif isinstance(fact, _IdleCrash):
            self.idle_crashes += 1
        elif isinstance(fact, _ToolFact):
            if fact.result is None:
                self.phase = {'scout_report_blocker': 'Updating blockers', 'todo_list': 'Updating task list'}.get(
                    fact.tool, 'Working in browser')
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
    def measurement(entries: Iterable[_Attempt], *, empty_known: bool = False) -> _Measurement:
        entries = list(entries)
        known = [count for value in entries if value.usage is not None and (count := value.usage.reported) is not None]
        unknown = any(value.usage is None or value.usage.total_tokens is None or value.failed or not value.finished
                      for value in entries)
        total = sum(known) if known else (0 if empty_known and not entries else None)
        return {'reported_tokens': total, 'status': 'unavailable' if total is None else 'partial' if unknown else 'reported'}

    def dashboard(self, *, started_at: str, generated_at: str) -> Dashboard:
        requests: defaultdict[tuple[str, str], int] = defaultdict(int)
        for session, request, _attempt in self.attempts:
            requests[(session, request)] += 1
        pending = {key for key, value in self.attempts.items() if not value.finished}
        mission = self.measurement(self.attempts.values())
        interval = self.measurement((self.attempts[key] for key in self.interval | pending),
                                   empty_known=bool(self.attempts))
        if interval['reported_tokens'] is not None:
            interval['reported_tokens'] = (mission['reported_tokens'] or 0) - self.checkpoint_tokens
        dashboard: Dashboard = {
            'current_page': self.page.copy(),
            'operational_health': {'state': self.phase, 'model_calls': len(self.attempts),
                'technical_errors': len(self.errors) + self.idle_crashes,
                'retries': sum(max(0, count - 1) for count in requests.values())},
            'token_usage': {'interval': interval,
                'mission': mission,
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


def _tokens(value: _Measurement) -> str:
    if value['reported_tokens'] is None:
        return 'Unavailable'
    suffix = ' reported, partial measurement' if value['status'] == 'partial' else ''
    return str(value['reported_tokens']) + suffix


def dashboard_text(value: Dashboard) -> str:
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
    def __init__(
        self, goal: str, settings: "ReportingSettings", console: "MissionConsole",
        *, delivery: "Delivery | None" = None, stream: "ControlStream | None" = None,
        mission_id: str | None = None,
    ) -> None:
        from hermes_constants import get_hermes_home

        self.goal, self.settings, self.console = goal, settings, console
        self.effective_goal = goal
        self._stream = stream
        self._delivery = delivery
        self.directory = get_hermes_home() / 'signal-scout' / 'missions' / (mission_id or uuid.uuid4().hex)
        self._controlled_id = mission_id
        self._recorder: Recorder | None = None
        self._counts: dict[AttemptKey, TokenCounts] = {}
        self._queue: queue.Queue[_Fact | _Final | bytes] = queue.Queue()
        self._lock = threading.Lock()
        self._closing = threading.Event()
        self._worker: threading.Thread | None = None
        self._agent: NativeAgent | None = None
        self._page: Callable[[float], SelectedPage] | None = None
        self.saved = False
        self.started_at = _now()

    def __enter__(self) -> Self:
        try:
            self.directory.mkdir(parents=True, mode=0o700)
        except OSError:
            logger.exception('Scout report directory unavailable')
            self.console.progress('Scout report storage unavailable.')
        else:
            self._recorder = Recorder(self.directory)
            self.observe(event=lambda record: record.goal('goal_applied', 0))
            if self._stream is not None and self._controlled_id is not None:
                self._stream.publish(report_ready=self._controlled_id)
            self.console.progress('Scout reports %s', self.directory)
        self._worker = threading.Thread(target=self._run, name='scout-reports', daemon=True)
        self._worker.start()
        return self

    def observe(self, fact: _Fact | None = None, *, event: Event | None = None) -> bool:
        with self._lock:
            if self._closing.is_set():
                return False
            if event is not None and self._recorder is not None:
                if line := self._recorder.capture(event):
                    self._queue.put(line)
            if fact is not None:
                self._queue.put(fact)
            return True

    def reported(self, key: "AttemptKey", response: object) -> None:
        # Native post-request hooks fill missing counters with zeroes.
        usage = getattr(response, 'usage', None)
        if usage is not None:
            counts = token_counts(usage)
            with self._lock:
                self._counts[key] = counts

    def model(
        self, key: "AttemptKey", state: str, usage: object = None, *, phase: str = 'research',
        observations: tuple[tuple[int, bool], ...] = (), proposed_revision: int | None = None,
        failure: str | None = None, retryable: bool | None = None,
    ) -> None:
        if state == 'started':
            self.observe(_ModelFact(key, state, phase=phase),
                         event=lambda log: log.dispatch(key, phase, observations, proposed_revision))
        else:
            with self._lock:
                counts = self._counts.pop(key, None)
            measured = counts if counts is not None else token_counts(usage)
            self.observe(_ModelFact(key, state, measured, phase),
                         event=lambda log: log.response(key, state, measured, failure, retryable))

    def dispatch_failed(self, key: "AttemptKey") -> None:
        # The native error hook supplies the retry classification after the transport raises.
        self.observe(_ModelFact(key, 'failed'))

    def idle_crash(self, recovery: str) -> None:
        self.observe(_IdleCrash(recovery), event=lambda log: log.idle_crash(recovery))

    def interrupted(self, session: str, identifier: str, status: str) -> None:
        if self._agent is not None and session == self._agent.session_id:
            result = {'status': 'rejected' if status == 'blocked' else status}
            self.observe(event=lambda log: log.tool(identifier, 'browser_scout', None, result))

    def review(self, decision: str, rounds: int, limit: int) -> None:
        self.observe(_Review(decision, rounds, limit))
        self.console.progress('Scout completion review %s. Extra rounds %s of %s.', decision, rounds, limit)

    def callback(self, name: Literal["tool_start", "tool_complete"]) -> _ToolCallback:
        original = getattr(self.console, name)

        def receive(identifier: str, tool_name: str, args: "ToolArgs", result: object = None) -> None:
            if tool_name == 'todo':
                tool_name = 'todo_list'
            value = tool_result(result) if name == 'tool_complete' else None
            self.observe(event=lambda log: log.tool(identifier, tool_name, args.get('action'), value))
            if tool_name in {'skills_list', 'skill_view'}:
                if name == 'tool_start':
                    self.console.progress('Scout skill lookup %s.', tool_name)
                return
            if tool_name == 'todo_list' and value is not None and 'todos' in value:
                tasks = _TaskList(value['revision'], tuple(item.copy() for item in value['todos']))
                self.observe(tasks, event=lambda log: log.tasks(identifier, tasks.revision, tasks.items))
            else:
                self.observe(_ToolFact(identifier, tool_name, value))
            if tool_name != 'todo_list':
                if value is None:
                    return original(identifier, tool_name, args)
                return original(identifier, tool_name, args, value)
        return receive

    @contextmanager
    def bind(self, agent: "NativeAgent") -> Generator[None, None, None]:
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

    def watch_page(self, observer: "Callable[[float], SelectedPage]") -> None:
        with self._lock:
            self._page = observer

    def finish(self, outcome: str, reason: str = '', answer: str | None = None) -> bool:
        deadline = time.monotonic() + self.settings['shutdown_timeout_seconds']
        with self._lock:
            if not self._closing.is_set():
                self._closing.set()
                if self._recorder is not None:
                    if line := self._recorder.capture(lambda log: log.end(outcome), terminal=True):
                        self._queue.put(line)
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

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, _traceback: TracebackType | None,
    ) -> None:
        if not self._closing.is_set():
            self.finish('cancelled' if kind is KeyboardInterrupt else 'failed',
                        'Operator cancellation.' if kind is KeyboardInterrupt else 'Mission ended without completed findings.')

    def _write(self, name: str, value: str) -> None:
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

    def _documents(self, prefix: str, value: Dashboard | FinalReport, text: str) -> bool:
        if self._recorder is None:
            return False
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

    def _refresh_page(self, state: _State) -> None:
        with self._lock:
            observer = self._page
        if observer is None:
            return
        try:
            page = observer(self.settings['page_timeout_seconds'])
            if page.get('url'):
                state.page = {'url': page['url'], 'observed_at': page['observed_at'], 'state': page['state']}
            elif state.page['url']:
                state.page['state'] = 'last_known'
            if page.get('recovering'):
                state.phase = 'Recovering browser'
        except Exception:
            logger.exception('Scout report page observation unavailable')
            if state.page['url']:
                state.page['state'] = 'last_known'

    def _consume(self, state: _State, fact: _Fact | bytes) -> None:
        if isinstance(fact, bytes):
            if self._recorder is not None:
                self._recorder.append(fact)
        else:
            state.accept(fact, self._stream)

    def _run(self) -> None:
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
                value: FinalReport = {'mission_id': self.directory.name, 'goal': self.goal, 'outcome': fact.outcome,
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
                self._consume(state, fact)
            if time.monotonic() >= deadline and not self._closing.is_set():
                while True:
                    try:
                        pending = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if isinstance(pending, _Final):
                        self._queue.put(pending)
                        break
                    self._consume(state, pending)
                self._refresh_page(state)
                if not self._closing.is_set():
                    generated = _now()
                    dashboard = state.dashboard(started_at=interval_started, generated_at=generated)
                    text = dashboard_text(dashboard)
                    if self._documents(f'periodic/{sequence + 1:06d}', dashboard, text):
                        sequence += 1
                        state.interval.clear()
                        state.checkpoint_tokens = dashboard['token_usage']['mission']['reported_tokens'] or 0
                        interval_started = generated
                    self.console.progress('%s', text)
                deadline = time.monotonic() + self.settings['interval_seconds']


_binding: MissionReports | None = None
_binding_lock = threading.Lock()
_SCHEMA = {'name': 'scout_report_blocker',
    'description': 'Report or resolve a current website blocker. This changes report status only and performs no browser action.',
    'parameters': {'type': 'object', 'properties': {
        'operation': {'type': 'string', 'enum': ['set', 'clear']},
        'key': {'type': 'string', 'description': 'Stable short blocker ID.'},
        'message': {'type': 'string', 'description': 'Required for set; omit for clear.'}},
        'required': ['operation', 'key'], 'additionalProperties': False}}


def _blocker(args: object, *, session_id: str = '', **_: object) -> str:
    if not (isinstance(args, dict) and isinstance(args.get('operation'), str) and args['operation'] in {'set', 'clear'}
        and isinstance(args.get('key'), str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', args['key'])
        and ((args['operation'] == 'clear' and set(args) == {'operation', 'key'})
            or (args['operation'] == 'set' and set(args) == {'operation', 'key', 'message'}
                and isinstance(args['message'], str) and 0 < len(args['message'].strip()) <= 2000))):
        return json.dumps({'status': 'rejected', 'reason': 'Expected set with key and message, or clear with key.'})
    with _binding_lock:
        binding = _binding
        if binding is None or binding._agent is None or session_id != binding._agent.session_id:
            return json.dumps({'status': 'rejected', 'reason': 'Scout reporting is not bound to this mission.'})
        accepted = binding.observe(_Blocker('researcher', args['key'], args.get('message')))
    return json.dumps({'status': 'success' if accepted else 'rejected',
        'reason': None if accepted else 'Scout reporting has closed.'})


def _compression(
    *, aux_task: str, session_id: str, api_request_id: str, retry_count: int,
    outcome: str | None = None, usage: Mapping[str, object] | None = None, **_: object,
) -> None:
    if aux_task != 'compression' or not session_id or not api_request_id:
        return
    with _binding_lock:
        reports = _binding
        if reports is None or reports._agent is None or session_id != reports._agent.session_id:
            return
    key = (session_id, api_request_id, retry_count + 1)
    if outcome is None:
        reports.model(key, 'started', phase='compression')
        return
    # Auxiliary hooks expose normalized counters only. A zero may stand for a missing field.
    counters = {name: value for name, value in (usage or {}).items()
                if name in {'prompt_tokens', 'output_tokens', 'cache_read_tokens'} and value}
    reports.model(key, 'completed' if outcome == 'success' else 'failed', counters, phase='compression')


def register(ctx: "PluginContext") -> None:
    ctx.register_tool(name='scout_report_blocker', toolset='signal_scout_reporting', schema=_SCHEMA, handler=_blocker)
    ctx.register_hook('pre_auxiliary_call', _compression)
    ctx.register_hook('post_auxiliary_call', _compression)
