from collections.abc import Callable
from copy import copy
from dataclasses import dataclass, field, replace
import logging
import socket
import threading
import time
import uuid
from typing import TYPE_CHECKING, Literal, Protocol, TypedDict, Unpack, cast, overload

from agent.deadline import run_bounded_sync
from tools.context import is_thread_interrupted, set_interrupt

from ._errors import ActionRejected, BrowserFailure, ControlUnavailable, RequestRevoked, OwnershipFailure
from .crashes import Crash, CrashMonitor, CrashNotice
from .facts import CommandTicket, EffectFacts, Intent, RendererCheck, RendererState
from .observation import PAGE_OBSERVATION, UNAVAILABLE, PageObservation, collect_page
from .request import validated_request_target
from .sandbox import verify_sandbox
from .triage import BrowserUse, RequestFacts, decide


if TYPE_CHECKING:
    from ._cdp import _Connection
    from .owner import Browser
    from .recovery import OwnedEndpoint, OwnerResponse, RecoveryClient
    from .results import BrowserData, BrowserResult, RecoveryDetails
    from .session import BrowserSession, _Binding, _PreparedRequest

    _Repaired = tuple[BrowserData, dict[str, _Binding], str]


class _Transport(Protocol):
    def abort(self) -> None: ...


class _CommandChanges(TypedDict, total=False):
    sent: bool
    response_received: bool
    response_valid: bool
    acknowledged: bool


class _RepairProof(TypedDict, total=False):
    descriptor: "OwnedEndpoint"
    owner: "OwnerResponse"
    data: "BrowserData"


logger = logging.getLogger(__name__)


def _log(level: int, message: str, *args: object, exc_info: bool | None = None) -> None:
    try:
        logger.log(level, message, *args, exc_info=exc_info)
    except Exception:
        pass


@dataclass(eq=False)
class RequestAuthority:
    call_id: str
    parent_tid: int = field(default_factory=threading.get_ident)
    worker_tid: int | None = None
    parent: "RequestAuthority | None" = None
    children: list["RequestAuthority"] = field(default_factory=list)
    transport: _Transport | None = None
    sockets: list[socket.socket] = field(default_factory=list)
    revoked: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    phase: str = 'preparation'
    started: bool = False
    action_acknowledged: bool = False
    inherited_press: bool = False
    commands: list[CommandTicket] = field(default_factory=list)
    sealed: RequestFacts | None = None
    contained: bool = True
    revocation_in_progress: bool = False
    completed: bool = False
    generation: int = 0
    primary_kind: str | None = None
    primary_effects: EffectFacts | None = None
    secondary: list[str] = field(default_factory=list)
    renderer_issues: dict[str, str] = field(default_factory=dict)
    deadline: float = float('inf')
    lifecycle_lock: threading.Lock = field(default_factory=threading.Lock)
    gate: threading.RLock = field(default_factory=threading.RLock)

    def __post_init__(self) -> None:
        if self.parent is not None:
            self.gate = self.parent.gate
            if self.generation == 0:
                self.generation = self.parent.generation
            with self.gate:
                self.parent.check()
                self.parent.children.append(self)

    def check(self) -> None:
        with self.gate:
            if self.parent is not None:
                self.parent.check()
            if self.completed or self.revoked.is_set() or is_thread_interrupted(self.parent_tid):
                raise RequestRevoked('Browser request authority revoked.')

    def admit(self, number: int, method: str, intent: Intent) -> int:
        with self.gate:
            self.check()
            ticket = CommandTicket(number, method, intent, self.phase)
            self.commands.append(ticket)
            return len(self.commands) - 1

    def record(self, ticket: int, **changes: Unpack[_CommandChanges]) -> None:
        with self.gate:
            if not self.completed and not self.revoked.is_set():
                self.commands[ticket] = replace(self.commands[ticket], **changes)

    def facts(self) -> EffectFacts:
        with self.gate:
            return self.sealed.effects if self.sealed is not None else EffectFacts(tuple(self.commands), self.phase, self.started,
                                             self.action_acknowledged, self.inherited_press)

    def operation_facts(self) -> EffectFacts:
        with self.gate:
            return self.sealed.effects if self.sealed is not None else (self.primary_effects or self.facts())

    def failure(self, kind: str | None = None, *, effects: EffectFacts | None = None) -> EffectFacts:
        with self.gate:
            if self.primary_kind is None:
                self.primary_kind = kind
            if self.primary_effects is None:
                self.primary_effects = effects or self.facts()
            return self.primary_effects

    def note(self, kind: str) -> None:
        with self.gate:
            if not self.completed and not self.revoked.is_set():
                self.secondary.append(kind)
                if self.parent is not None:
                    self.parent.note(kind)

    def secondary_facts(self) -> tuple[str, ...]:
        with self.gate:
            return self.sealed.secondary if self.sealed is not None else tuple(self.secondary)

    def snapshot(self, kind: str | None = None) -> RequestFacts:
        with self.gate:
            contained = self.contained and all(child.contained for child in self.children)
            if self.sealed is not None:
                return replace(self.sealed, kind=kind or self.sealed.kind, contained=contained)
            return RequestFacts(kind or self.primary_kind, self.operation_facts(), self.secondary_facts(),
                                contained=contained)

    def revocation_settled(self) -> bool:
        with self.gate:
            return not self.revocation_in_progress and (self.parent is None or self.parent.revocation_settled())

    def repair_settled(self) -> bool:
        with self.gate:
            return self.revocation_settled() and (
                self.done.is_set() or self.revoked.is_set() and self.snapshot().contained)

    def lifecycle_settled(self) -> bool:
        with self.gate:
            return (self.done.is_set() and self.revocation_settled()
                    and all(child.lifecycle_settled() for child in self.children))

    def complete(self) -> None:
        self.sealed = self.snapshot()
        self.transport = None
        self.sockets = []
        self.completed = True

    def attach(self, transport: _Transport) -> None:
        try:
            with self.gate:
                self.check()
                self.transport = transport
        except RequestRevoked:
            try:
                transport.abort()
            except Exception:
                self.contained = False
            raise

    def _shutdown(self) -> None:
        for raw in tuple(self.sockets):
            try:
                raw.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                raw.close()
            except Exception:
                self.contained = False
        if self.transport is not None:
            try:
                self.transport.abort()
            except Exception:
                self.contained = False
                _log(logging.ERROR, 'Browser transport revocation failed', exc_info=True)

    def own_socket(self, connection: socket.socket) -> None:
        try:
            with self.gate:
                self.check()
                self.sockets.append(connection)
        except RequestRevoked:
            try:
                connection.close()
            except Exception:
                self.contained = False
            raise

    def begin_revocation(self) -> "tuple[RequestAuthority, ...] | None":
        with self.gate:
            if self.completed or self.revoked.is_set():
                return None
            self.revocation_in_progress = True
            self.sealed = self.snapshot()
            self.revoked.set()
            children = tuple(self.children)
            for child in children:
                child.sealed = child.snapshot()
                child.revoked.set()
            return (self, *children)

    def finish_revocation(self, authorities: "tuple[RequestAuthority, ...] | None") -> None:
        if authorities is None:
            return
        try:
            for authority in authorities:
                with authority.lifecycle_lock:
                    if authority.worker_tid is not None and not authority.done.is_set():
                        set_interrupt(True, authority.worker_tid, reason='Scout request abandoned')
                authority._shutdown()
                if not authority.contained:
                    self.contained = False
        finally:
            with self.gate:
                self.revocation_in_progress = False

    def revoke(self) -> None:
        self.finish_revocation(self.begin_revocation())

    def feedback(self) -> "BrowserResult":
        facts = self.operation_facts()
        return {'status': 'incomplete', 'reason': 'Browser request deadline reached; access revoked, cancellation requested.',
                'execution_started': facts.started, 'data': {
                    'failure': {'kind': 'worker_timeout', 'primary_kind': self.primary_kind, **facts.public()},
                    'capture': {'state': 'unavailable', 'reason': 'Whole request deadline reached.'},
                    'worker': {'cancel_requested': True, 'access_revoked': True, 'termination_confirmed': False}}}


class _RequestBrowser:
    def __init__(self, browser: "Browser | _RequestBrowser", authority: RequestAuthority) -> None:
        self.settings, self.endpoint = browser.settings, browser.endpoint
        self.ready, self.failed = browser.ready, browser.failed
        self.generation, self.recovery = browser.generation, browser.recovery
        self.sandbox_status = browser.sandbox_status
        self.authority = authority

    def verify_control(self) -> None:
        from .control import discover
        from ._errors import OwnershipFailure

        self.authority.check()
        network = self.settings['scout_network']
        endpoint = discover(network['browser_address'], network['relay_port'],
                            self.settings['scout_lifecycle']['control_connect_timeout'])
        self.authority.check()
        if endpoint != self.endpoint:
            raise OwnershipFailure('Browser ownership verification failed.')

class BrowserRequests:
    def __init__(self, session: "BrowserSession") -> None:
        self.session = session
        self.lock = threading.RLock()
        self.settled = threading.Condition(self.lock)
        self.monitor: CrashMonitor | None = None
        self.crash_notice: CrashNotice | None = None
        self.active: RequestAuthority | None = None
        self.idle: tuple[int, _Connection] | None = None
        self.closed = False
        self.use = BrowserUse.READY
        self.replacement_required = False
        self.repair_elapsed = 0.0
        self.remote_pending = False
        self.remote_pending_since: float | None = None
        self.abandoned: list[RequestAuthority] = []
        self.repair_pending: dict[RequestAuthority, float] = {}
        self.unavailable_page: tuple[int, str] | None = None
        self.replacements_remaining = session._browser.settings['scout_recovery']['max_replacements']

    def abandon(self, *, parent_tid: int) -> None:
        with self.lock:
            active = self.active
            if active is None or active.parent_tid != parent_tid:
                return
            authorities = active.begin_revocation()
        active.finish_revocation(authorities)
        self._finish(self.session, active, active.feedback())

    def close(self) -> None:
        with self.lock:
            self.closed = True
            active = self.active
            self.settled.notify_all()
        if active is not None:
            active.revoke()
        if self.monitor is not None:
            self.monitor.stop()
        self.session.close()

    def disconnect_idle(self, authority: RequestAuthority | None = None) -> None:
        with self.lock:
            idle, self.idle = self.idle, None
        if idle is None:
            return
        if authority is None:
            idle[1].close()
            return
        try:
            cleanup = RequestAuthority(authority.call_id + '-idle-close', parent=authority)
        except RequestRevoked:
            try:
                idle[1].abort()
            except Exception:
                authority.contained = False
                raise
            raise
        try:
            cleanup.attach(idle[1])
            try:
                idle[1].close()
            except Exception:
                cleanup._shutdown()
                raise
        finally:
            cleanup.done.set()

    def _borrow(self, private: "BrowserSession", authority: RequestAuthority) -> None:
        from ._cdp import _CDP

        with self.lock, authority.gate:
            authority.check()
            if self.active is not authority or self.closed:
                raise RequestRevoked('Browser connection admission revoked.')
            if self.idle is None:
                if authority.inherited_press:
                    raise ControlUnavailable('Held mouse connection is unavailable.')
                return
            generation, connection = self.idle
            if generation != private._browser.generation:
                raise OwnershipFailure('Browser connection generation changed unexpectedly.')
            self.idle = None
            policy = private._browser.settings['browser']
            private._cdp = _CDP(private._browser.endpoint, policy['command_timeout'],
                policy['observation_timeout'], policy['interaction_observation_timeout'], authority,
                connection=connection)

    def _settle_repairs(self) -> float:
        now = time.monotonic()
        for child, began in tuple(self.repair_pending.items()):
            if child.repair_settled():
                self.repair_elapsed += now - began
                del self.repair_pending[child]
        if not self.repair_pending and self.remote_pending and self.remote_pending_since is None:
            self.remote_pending_since = now
        return now

    def _begin_repair(self, child: RequestAuthority) -> None:
        with self.lock, child.gate:
            child.check()
            now = self._settle_repairs()
            if self.remote_pending_since is not None:
                self.repair_elapsed += now - self.remote_pending_since
                self.remote_pending_since = None
            self.repair_pending[child] = now

    def _end_repair(self) -> None:
        with self.lock:
            self._settle_repairs()

    def _remaining_repair(self) -> float:
        with self.lock:
            now = self._settle_repairs()
            spent = self.repair_elapsed + sum(now - began for began in self.repair_pending.values())
            if self.remote_pending_since is not None:
                spent += now - self.remote_pending_since
            return max(0, self.session._browser.settings['scout_recovery']['max_repair_seconds'] - spent)

    def _owner_budget(self, response: "OwnerResponse", authority: RequestAuthority) -> None:
        with self.lock, authority.gate:
            authority.check()
            budget = response.get('budget', {})
            self.replacements_remaining = min(self.replacements_remaining,
                budget.get('remaining_replacements', self.replacements_remaining))
            self.remote_pending = budget.get('pending', False)
            if not self.remote_pending and self.remote_pending_since is not None:
                self.repair_elapsed += time.monotonic() - self.remote_pending_since
                self.remote_pending_since = None

    def _restart_available(self, private: "BrowserSession") -> bool:
        return (private._browser.recovery is not None
                and not self.closed and private._permissions.get('restart') == 'allowed'
                and private._browser.settings['scout_recovery']['strategy'] != 'reconnect'
                and self.replacements_remaining > 0 and self._remaining_repair() > 0)

    def _can_reuse(self, private: "BrowserSession", authority: RequestAuthority) -> bool:
        return (not authority.revoked.is_set() and authority.lifecycle_settled()
                and not self.closed and self.use is BrowserUse.READY
                and not self.replacement_required
                and private._browser.generation == self.session._browser.generation
                and private._cdp is not None and private._cdp.reusable)

    def _accept_view(self, private: "BrowserSession", authority: RequestAuthority, result: "BrowserResult",
                     effects: EffectFacts) -> EffectFacts:
        root = self.session
        if authority.generation < root._browser.generation:
            root._view = None
            return replace(effects, inherited_press=False)
        if (result['status'] == 'rejected' and not effects.commands and self.idle is not None
                and not authority.revoked.is_set() and not self.closed):
            return replace(effects, continued_press=effects.inherited_press)
        root._view = None
        correctable = result['data'].get('error', {}).get('kind') == 'point_unavailable'
        if ((result['status'] != 'success' and not correctable) or private._view is None
                or not self._can_reuse(private, authority)
                or authority.secondary_facts() or private._selected in authority.renderer_issues):
            return effects
        if private._view.held is not None:
            if all(command.acknowledged for command in effects.mutations):
                root._view = private._view
                return replace(effects, continued_press=True)
        elif not effects.mutations:
            root._view = private._view
        return effects

    def _decision(self, private: "BrowserSession", authority: RequestAuthority,
                  result: "BrowserResult") -> "BrowserResult":
        failure = result['data'].get('failure', {})
        recovery = result['data'].get('recovery', {})
        facts = authority.snapshot(authority.primary_kind or failure.get('kind'))
        effects = self._accept_view(private, authority, result, facts.effects)
        self.replacement_required |= effects.unresolved_input
        restart = self._restart_available(private) and not recovery.get('restart_denied')
        restored = (not self.replacement_required and (
            recovery.get('kind') in {'reconnected', 'restarted', 'fresh_tab'} or 'responsive_target_id' in recovery))
        facts = replace(facts, effects=effects, restored=restored, restart_available=restart,
                        closed=self.closed or bool(result['data'].get('closed')))
        decision = decide(facts, self.use)
        self.use = decision.browser_use
        if result['status'] == 'rejected' and not effects.commands and facts.kind is None and self.use is BrowserUse.READY and 'recovery' not in result['data']:
            return result
        data: BrowserData = {**result['data'], 'operation': effects.public(),
                'triage': {**decision.public(restart_available=restart, closed=facts.closed),
                           'secondary_failures': list(facts.secondary)}}
        if decision.mission == 'stop':
            return {**result, 'status': 'fatal', 'reason': 'Browser execution containment failed.', 'data': data}
        if effects.unresolved_input and result['status'] == 'rejected' and not facts.closed:
            return {**result, 'reason': 'The held viewport changed. An owned restart is required.', 'data': data}
        if effects.unresolved_input and result['status'] == 'success' and not facts.closed:
            return private._result('incomplete', 'Mouse hold could not be confirmed. An owned restart is required.',
                                   started=effects.started, data={'operation': data['operation'], 'triage': data['triage']})
        page = data.get('page_observation')
        if (self.session._view is None and result['status'] == 'success'
                and ('viewport' in data or page is not None and page.viewport is not None)):
            return private._result('incomplete', 'The viewport is unavailable. Take a fresh screenshot.',
                                   started=effects.started, data={'operation': data['operation'], 'triage': data['triage']})
        return {**result, 'data': data}

    def _finish(self, private: "BrowserSession", authority: RequestAuthority, result: "BrowserResult", *,
                on_terminal: Callable[[], None] | None = None) -> "BrowserResult":
        with self.lock:
            if self.active is not authority:
                return authority.feedback()
            if authority.revoked.is_set():
                if authority.generation < self.session._browser.generation:
                    return authority.feedback()
                result = authority.feedback()
            try:
                return self._decision(private, authority, result)
            except Exception:
                _log(logging.ERROR, 'Browser triage publication failed', exc_info=True)
                authorities = authority.begin_revocation()
                self.use = BrowserUse.BLOCKED
        authority.finish_revocation(authorities)
        with self.lock:
            if self.active is not authority:
                return authority.feedback()
            contained = authority.snapshot().contained
            self.use = BrowserUse.BLOCKED if contained else BrowserUse.UNCONTAINED
            fallback: BrowserResult = {'status': 'incomplete' if contained else 'fatal',
                        'reason': 'Browser result unavailable; control disabled.',
                        'execution_started': authority.facts().started,
                        'data': {**result['data'], 'capture': {'state': 'unavailable'},
                                 'triage': {'browser_use': self.use.value, 'allowed_operations': [],
                                            'mission': 'report_only' if contained else 'stop'}}}
        if not contained and on_terminal is not None:
            on_terminal()
        return fallback

    def _settle_lifecycle(self) -> None:
        completed = {previous for previous in self.abandoned if previous.lifecycle_settled()}
        owners = (*self.abandoned, *((self.active,) if self.active is not None else ()))
        if any(not owned.contained and owned.generation >= self.session._browser.generation
               for previous in owners for owned in (previous, *previous.children)):
            self.use = BrowserUse.UNCONTAINED
        self.abandoned = [previous for previous in self.abandoned if previous not in completed]

    def containment_failed(self) -> bool:
        with self.lock:
            self._settle_lifecycle()
            return self.use is BrowserUse.UNCONTAINED

    def dispatch(self, proposal: object, *, call_id: str = '',
                 on_terminal: Callable[[RequestAuthority | None], object] | None = None) -> "BrowserResult | None":
        root = self.session
        policy = root._browser.settings['browser']
        crash = isinstance(proposal, Crash)
        with self.lock:
            if crash:
                monitor = cast(CrashMonitor, self.monitor)
                if proposal.generation != root._browser.generation:
                    return
                self.settled.wait_for(lambda: self.active is None or self.closed)
                if (self.closed or monitor.control.check() != 'research'
                        or (proposal.generation, proposal.target) != (root._browser.generation, root._selected)
                        or self.unavailable_page == (proposal.generation, proposal.target)
                        or self.use is not BrowserUse.READY or self.replacement_required or self.remote_pending):
                    return
            self._settle_lifecycle()
            if self.closed:
                return root._result('fatal', 'Browser binding is closing or closed.')
            if (not crash and proposal is not PAGE_OBSERVATION and self.crash_notice
                    and self.use is not BrowserUse.UNCONTAINED):
                return root._result('rejected', 'The selected tab crashed. Wait for the new page observation.')
            if self.active is not None:
                if not self.active.revoked.is_set():
                    return root._result('rejected', 'Another browser request is active.')
                if self.active.generation == root._browser.generation:
                    self._finish(root, self.active, self.active.feedback())
                self.abandoned.append(self.active)
            authority = RequestAuthority(call_id or uuid.uuid4().hex, generation=root._browser.generation,
                inherited_press=root._view is not None and root._view.held is not None)
            self.active = authority
        private = self._fork(root, authority)

        stop_sent = threading.Event()
        def notify_stop() -> None:
            with self.lock:
                accepted = self.active is authority and not stop_sent.is_set()
                if accepted:
                    stop_sent.set()
            if accepted and on_terminal is not None:
                on_terminal(None)

        def expire() -> None:
            authority.revoke()
            if not authority.contained:
                notify_stop()

        def work() -> "BrowserResult":
            result: BrowserResult | None = None
            with authority.lifecycle_lock:
                authority.worker_tid = threading.get_ident()
            try:
                authority.check()
                pending: tuple[_PreparedRequest, None] | tuple[None, BrowserResult]
                if self.use is BrowserUse.UNCONTAINED:
                    pending = None, private._result('fatal', 'Browser execution containment failed.')
                elif crash:
                    pending = None, self._handle_crash(private, authority)
                elif proposal is PAGE_OBSERVATION:
                    pending = None, self._observe_page(private, authority)
                else:
                    pending = private._prepare(proposal)
                if pending[1] is not None:
                    result = pending[1]
                else:
                    prepared = pending[0]
                    action = prepared['action']
                    if self.use is not BrowserUse.READY and action not in {'restart', 'close'}:
                        result = private._result('rejected', 'Browser control unavailable. Request eligible owned restart or report partial findings.')
                    elif action == 'restart':
                        if self.use in {BrowserUse.BLOCKED, BrowserUse.UNCONTAINED}:
                            result = private._result('rejected', 'Browser control is blocked by ownership or protection failure.')
                        else:
                            result = self._restart(private, authority)
                    else:
                        if private._browser.recovery is not None and action != 'close':
                            result = self._owner_status(private, authority)
                        if result is None:
                            if action != 'close':
                                self._borrow(private, authority)
                            result = private._dispatch(prepared)
                            failure = result['data'].get('failure', {})
                            effects = authority.operation_facts()
                            issue = authority.renderer_issues.get(private._selected)
                            if (issue and failure.get('kind') in {'command_timeout', 'unknown'}
                                    and action not in {'list_tabs', 'switch_tab', 'close'}
                                    and not effects.unresolved_input
                                    and (not effects.mutations or effects.action_acknowledged)):
                                result = self._recover_page(private, authority, result, issue)
                            elif failure.get('kind') in {'unknown', 'control_lost'} and not effects.unresolved_input:
                                result = self._repair(private, authority, result)
                    if result['status'] != 'rejected' and isinstance(prepared['args'], dict):
                        result['review_target'] = validated_request_target(action, prepared['args'])
                authority.check()
                hard_terminal = result['status'] == 'fatal' or not authority.snapshot().contained
                if result['data'].get('closed') or hard_terminal:
                    with self.lock:
                        if self.active is not authority or authority.revoked.is_set():
                            raise RequestRevoked('Browser terminal cleanup was abandoned.')
                        self.closed = True
                    if hard_terminal:
                        notify_stop()
                    authority.phase = 'cleanup'
                    self.disconnect_idle(authority)
                    root.close()
            except RequestRevoked:
                raise
            except OwnershipFailure:
                _log(logging.ERROR, 'Browser request ownership failed', exc_info=True)
                result = private._failure('ownership', authority.phase, authority.started, capture=False)
            except Exception:
                _log(logging.ERROR, 'Browser request failed outside action dispatch', exc_info=True)
                result = private._failure('unknown', authority.phase, authority.started, capture=False)
            finally:
                authority.phase = 'cleanup'
                try:
                    if (private._cdp is not None and (not private._cdp.reusable
                            or authority.revoked.is_set()
                            or authority.primary_kind in {'ownership', 'unknown', 'control_lost'}
                            or {'ownership', 'unknown'} & set(authority.secondary_facts()) or self.closed)):
                        private._disconnect()
                except Exception:
                    _log(logging.ERROR, 'Request-owned browser cleanup failed', exc_info=True)
                    authority.note('cleanup_unavailable')
                    authority._shutdown()
                    if not authority.contained:
                        notify_stop()
                    if result is not None:
                        result = {**result, 'status': 'incomplete',
                                  'data': {**result['data'], 'cleanup': {'state': 'failed'}}}
                finally:
                    retired = []
                    with self.lock, authority.gate:
                        if (self.active is authority and not authority.revoked.is_set()
                                and private._browser.generation > root._browser.generation):
                            retired_generation = root._browser.generation
                            if root._cdp is not None:
                                retired.append(root._cdp)
                            root._cdp = None
                            if self.idle is not None:
                                retired.append(self.idle[1])
                                self.idle = None
                    for transport in retired:
                        try:
                            transport.abort()
                        except Exception:
                            _log(logging.ERROR, 'Retired browser transport cleanup failed generation=%s',
                                 retired_generation, exc_info=True)
                            if result is not None:
                                result = {**result, 'data': {**result['data'], 'retired_cleanup': {
                                    'state': 'failed', 'generation': retired_generation}}}
                    with authority.lifecycle_lock:
                        set_interrupt(False)
                        authority.done.set()
            return result

        publish_cursor = False
        try:
            timeout = policy['request_timeout']
            if proposal is PAGE_OBSERVATION:
                timeout = min(timeout, policy['page_update_timeout'])
            authority.deadline = time.monotonic() + timeout
            bounded = run_bounded_sync(work, timeout, label='scout-browser-request',
                                       on_timeout=expire)
            with self.lock:
                if self.active is not authority:
                    result = authority.feedback()
                elif bounded.timed_out or authority.revoked.is_set():
                    _log(logging.ERROR, 'Browser request access revoked phase=%s', authority.facts().phase)
                    result = authority.feedback()
                else:
                    result = bounded.value
                    if private._browser.generation != root._browser.generation:
                        root._owner.accept_replacement(cast(_RequestBrowser, private._browser))
                        self.replacement_required = False
                        self.use = BrowserUse.READY
                    root._refs, root._selected = private._refs, private._selected
                    if proposal is not PAGE_OBSERVATION:
                        self.unavailable_page = ((root._browser.generation, root._target)
                            if result['data'].get('recovery', {}).get('kind') == 'page_unavailable' else None)
            result = self._finish(private, authority, result, on_terminal=notify_stop)
            publish_cursor = result['status'] == 'success' or private._page_cursor is None
        except RequestRevoked:
            authority.revoke()
            result = self._finish(private, authority, authority.feedback(), on_terminal=notify_stop)
        finally:
            stop_at_detach = False
            failed_at_detach = False
            discard = None
            with self.lock, authority.gate:
                if self.active is authority:
                    if authority.revoked.is_set():
                        result = self._finish(private, authority, authority.feedback())
                    elif publish_cursor:
                        root._page_cursor = private._page_cursor
                    if authority not in self.abandoned:
                        self.abandoned.append(authority)
                    self._settle_lifecycle()
                    if self._can_reuse(private, authority):
                        connection = private._transport.release()
                        authority.complete()
                        private._cdp = None
                        self.idle = (root._browser.generation, connection)
                    elif private._cdp is not None:
                        discard = authority.begin_revocation()
                        if authority not in self.abandoned:
                            self.abandoned.append(authority)
                    elif authority.lifecycle_settled() and not authority.revoked.is_set():
                        authority.complete()
                    failed_at_detach = self.use is BrowserUse.UNCONTAINED
                    if failed_at_detach and not stop_sent.is_set():
                        stop_sent.set()
                        stop_at_detach = True
                    self.active = None
                    self.settled.notify_all()
                    if not self.closed and not authority.revoked.is_set() and not failed_at_detach:
                        if crash and result['status'] != 'success':
                            self.crash_notice = CrashNotice.after(result, self.crash_notice)
                            monitor.record(result)
                            _log(logging.WARNING, 'Scout tab crash recovery: %s', self.crash_notice.message)
                        elif proposal is PAGE_OBSERVATION and self.crash_notice:
                            result['data']['crash_notice'] = self.crash_notice.message
                            self.crash_notice = None
            if discard is not None:
                def discard_transport() -> None:
                    try:
                        authority.finish_revocation(discard)
                    except Exception:
                        authority.contained = False
                        _log(logging.ERROR, 'Discarded browser transport shutdown failed', exc_info=True)
                try:
                    threading.Thread(target=discard_transport, daemon=True,
                                     name='scout-browser-discard').start()
                except Exception:
                    with authority.gate:
                        authority.contained = False
                        authority.revocation_in_progress = False
                    _log(logging.ERROR, 'Discarded browser transport shutdown could not start', exc_info=True)
                with self.lock:
                    self._settle_lifecycle()
                    failed_at_detach = self.use is BrowserUse.UNCONTAINED
                    if failed_at_detach and not stop_sent.is_set():
                        stop_sent.set()
                        stop_at_detach = True
            if stop_at_detach and on_terminal is not None:
                on_terminal(None)
        if failed_at_detach:
            return {**result, 'status': 'fatal', 'reason': 'Browser execution containment failed.',
                    'data': {**result['data'], 'triage': {**result['data'].get('triage', {}),
                        'browser_use': 'uncontained', 'mission': 'stop', 'allowed_operations': [],
                        'operational_failure': True}}}
        return result

    def _handle_crash(self, private: "BrowserSession", authority: RequestAuthority) -> "BrowserResult":
        if authority.inherited_press:
            return private._result('incomplete', 'The tab crashed during a mouse hold. An owned restart is required.',
                                   data={'failure': {'kind': 'renderer_crash'}})
        if private._browser.recovery is not None:
            result = self._owner_status(private, authority)
            if result is not None:
                return result
        # A navigation can restore the same target before we read its earlier crash event.
        if self._renderer_check(private, authority).state is RendererState.RESPONSIVE:
            return private._result('success')
        self._borrow(private, authority)
        failed = private._result('incomplete', 'The selected tab crashed.',
                                 data={'failure': {'kind': 'renderer_crash'}})
        return self._recover_page(private, authority, failed, 'crashed')

    def _observe_page(self, private: "BrowserSession", authority: RequestAuthority) -> "BrowserResult":
        if self.use is not BrowserUse.READY:
            return private._result('rejected', 'Selected page is unavailable.')
        if private._browser.recovery is not None:
            result = self._owner_status(private, authority, purpose='observation')
            if result is not None:
                return result
        if self.unavailable_page == (private._browser.generation, private._selected):
            if authority.inherited_press:
                return private._result('incomplete', 'Selected page is unavailable during a mouse hold.')
            return private._result('success', data={'page_observation': PageObservation(note=UNAVAILABLE)})
        self._borrow(private, authority)
        refs = dict(private._refs)
        try:
            return private._result('success', data={'page_observation': collect_page(private)})
        except (OwnershipFailure, RequestRevoked):
            private._refs = refs
            raise
        except Exception:
            private._refs = refs
            _log(logging.WARNING, 'Selected page observation failed', exc_info=True)
            return private._result('incomplete', 'Selected page observation is unavailable.')

    @staticmethod
    def _fork(root: "BrowserSession", authority: RequestAuthority, *,
              keep_refs: bool = True) -> "BrowserSession":
        private = copy(root)
        private._browser = _RequestBrowser(root._browser, authority)
        private._authority = authority
        private._requests = None
        private._cdp = None
        private._refs = dict(root._refs) if keep_refs else {}
        private._permissions = dict(root._permissions)
        private._terminal = False
        return private

    def _renderer_check(self, private: "BrowserSession", authority: RequestAuthority, *,
                        fresh: bool = False) -> RendererCheck:
        settings = private._browser.settings
        browser = settings['browser']
        timeout = min(settings['scout_recovery']['attempt_timeout'], self._remaining_repair(),
                      authority.deadline - time.monotonic())
        if not fresh:
            timeout = min(timeout, browser['capture_timeout'])
        if (timeout <= 0 or self.repair_pending or self.remote_pending or self.replacement_required
                or not authority.snapshot().contained or authority.secondary_facts()):
            return RendererCheck(RendererState.INCONCLUSIVE)
        phase = 'fresh_tab' if fresh else 'selected_page'
        child = RequestAuthority(authority.call_id + '-' + phase, parent=authority, phase=phase)
        candidate = self._fork(private, child, keep_refs=False)

        def inspect() -> RendererCheck:
            with child.lifecycle_lock:
                child.worker_tid = threading.get_ident()
            try:
                candidate._connect(timeout=min(browser['command_timeout'], browser['capture_timeout'], timeout / 2))
                return candidate._probe_tab() if fresh else candidate._read_renderer(candidate._target)
            finally:
                child.phase = 'cleanup'
                try:
                    candidate._disconnect()
                except Exception:
                    child.note('cleanup_unavailable')
                    child._shutdown()
                    raise
                finally:
                    with child.lifecycle_lock:
                        set_interrupt(False)
                        child.done.set()

        self._begin_repair(child)
        try:
            outcome = run_bounded_sync(inspect, timeout, label='scout-browser-' + phase, on_timeout=child.revoke)
            authority.check()
            if not outcome.timed_out and child.contained:
                child.check()
                return outcome.value
        except RequestRevoked:
            raise
        except OwnershipFailure:
            authority.note('ownership')
            _log(logging.ERROR, 'Renderer check refused ownership mismatch', exc_info=True)
        except Exception:
            _log(logging.WARNING, 'Renderer check inconclusive phase=%s', phase, exc_info=True)
        finally:
            self._end_repair()
        return RendererCheck(RendererState.INCONCLUSIVE)

    def _recover_page(self, private: "BrowserSession", authority: RequestAuthority, failed: "BrowserResult",
                      issue: str) -> "BrowserResult":
        if private._cdp is not None:
            private._cdp.abort()
            private._cdp = None
        selected = private._target
        check = (RendererCheck(RendererState.UNRESPONSIVE, selected) if issue == 'crashed'
                 else self._renderer_check(private, authority))
        if check.state is RendererState.RESPONSIVE:
            return failed
        if check.state is RendererState.UNRESPONSIVE and private._permissions.get('switch_tab') == 'allowed':
            check = self._renderer_check(private, authority, fresh=True)
            if check.state is RendererState.UNRESPONSIVE:
                return self._replace_failed(private, authority, failed)
        recovery: RecoveryDetails = {'previous_target_id': selected, 'generation': private._browser.generation,
                    'action_replayed': False, 'session_state_lost': False}
        if check.state is RendererState.FRESH:
            private._selected = check.target
            private._page_cursor = None
            private._refs = {ref: binding for ref, binding in private._refs.items() if binding.tab != selected}
            recovery.update(kind='fresh_tab', target_id=private._target, refs_invalidated=True)
            reason = ' Selected a verified blank tab. Other tabs remain open. Choose a destination. No action was replayed.'
        else:
            recovery.update(kind='page_unavailable')
            reason = ' Selected page unavailable. No action was replayed.'
            if check.state is RendererState.RESPONSIVE:
                recovery['responsive_target_id'] = cast(str, check.target)
                reason += ' Another tab is responsive. Use switch_tab to select it.'
        return {**failed, 'reason': cast(str, failed['reason']) + reason, 'data': {
            **failed['data'], 'target_id': private._target, 'recovery': recovery}}

    def _repair(self, private: "BrowserSession", authority: RequestAuthority,
                failed: "BrowserResult") -> "BrowserResult":
        policy = private._browser.settings['scout_recovery']
        diagnostics: list[str] = []
        data: BrowserData
        if private._cdp is not None:
            private._cdp.abort()
            private._cdp = None
        if policy['strategy'] != 'restart' and not self.repair_pending:
            for attempt in range(policy['reconnect_attempts']):
                authority.check()
                remaining = self._remaining_repair()
                if remaining <= 0:
                    break
                timeout = min(policy['attempt_timeout'], remaining)
                authority.phase = 'reconnect'
                child = RequestAuthority(authority.call_id + '-reconnect-' + str(attempt), parent=authority)
                candidate = self._fork(private, child, keep_refs=False)
                proof: _RepairProof = {}

                def reconnect(child: RequestAuthority = child, candidate: "BrowserSession" = candidate,
                              proof: _RepairProof = proof, attempt: int = attempt) -> "_Repaired":
                    with child.lifecycle_lock:
                        child.worker_tid = threading.get_ident()
                    try:
                        child.phase = 'reconnect'
                        child.check()
                        candidate._connect(timeout=timeout)
                        tabs = candidate._tabs()
                        child.check()
                        data: BrowserData = {**failed['data'], 'tabs': [tab.copy() for tab in tabs],
                                'recovery': {'kind': 'reconnected', 'reconnect_attempts': attempt + 1,
                                             'restart_attempts': 0, 'refs_invalidated': True,
                                             'session_state_lost': False, 'action_replayed': False},
                                'capture': {'state': 'unavailable'}}
                        proof['data'] = data
                        if any(tab['target_id'] == candidate._target for tab in tabs):
                            child.phase = 'recovery_observation'
                            candidate._transport.capture_deadline = time.monotonic() + \
                                candidate._browser.settings['browser']['capture_timeout']
                            try:
                                snapshot = candidate._inspect_snapshot(candidate._target)
                                data = {**data, 'snapshot': snapshot, 'target_id': candidate._target,
                                        'capture': {'state': 'fresh'}}
                            except (RequestRevoked, OwnershipFailure):
                                raise
                            except Exception as error:
                                child.note('capture_unavailable' if isinstance(error, (TimeoutError, ActionRejected, BrowserFailure)) else 'unknown')
                                _log(logging.ERROR, 'Browser reconnected but capture unavailable', exc_info=True)
                        child.check()
                        return data, dict(candidate._refs), candidate._target
                    finally:
                        child.phase = 'cleanup'
                        try:
                            candidate._disconnect()
                        except Exception:
                            child.note('cleanup_unavailable')
                            child._shutdown()
                            raise
                        finally:
                            with child.lifecycle_lock:
                                set_interrupt(False)
                                child.done.set()

                self._begin_repair(child)
                try:
                    outcome = run_bounded_sync(reconnect, timeout, label='scout-browser-reconnect',
                                               on_timeout=lambda child=child: child.revoke())
                    authority.check()
                    if outcome.timed_out:
                        diagnostics.append('TimeoutError')
                        _log(logging.ERROR, 'Browser reconnect attempt deadline attempt=%s cancel_requested=True access_revoked=True', attempt + 1)
                        if 'data' not in proof:
                            continue
                        data, refs, selected = proof['data'], {}, private._selected
                        data = {**data, 'recovery_worker': {'cancel_requested': True, 'access_revoked': True,
                                                          'termination_confirmed': False}}
                    else:
                        data, refs, selected = outcome.value
                    private._refs, private._selected = refs, selected
                    _log(logging.WARNING, 'Browser control repaired reconnect_attempts=%s restart_attempts=0', attempt + 1)
                    return private._result('incomplete', 'Browser control reconnected; original action was not replayed.',
                                           started=failed['execution_started'], data=data)
                except RequestRevoked:
                    raise
                except OwnershipFailure:
                    _log(logging.ERROR, 'Browser repair refused ownership mismatch', exc_info=True)
                    authority.note('ownership')
                    return private._result('incomplete', 'Browser ownership verification failed.',
                                           started=failed['execution_started'], data=failed['data'])
                except Exception as error:
                    _log(logging.ERROR, 'Browser reconnect failed attempt=%s', attempt + 1, exc_info=True)
                    diagnostics.append(type(error).__name__)
                    if 'data' in proof:
                        private._refs = {}
                        return private._result('incomplete', 'Browser control reconnected; capture unavailable.',
                                               started=failed['execution_started'], data=proof['data'])
                finally:
                    self._end_repair()
        unavailable = private._result('incomplete', 'Browser control unavailable. No action was replayed.',
            started=failed['execution_started'], data={**failed['data'],
                'recovery': {'kind': 'unavailable', 'reconnect_failures': diagnostics, 'action_replayed': False}})
        effects = authority.operation_facts()
        if (private._browser.recovery is not None and authority.primary_kind == 'control_lost'
                and not effects.unresolved_input and (not effects.mutations or effects.action_acknowledged)
                and not authority.secondary_facts() and authority.snapshot().contained):
            return self._owner_status(private, authority, failed=unavailable)
        return unavailable

    @overload
    def _owner_status(self, private: "BrowserSession", authority: RequestAuthority, *,
                      purpose: Literal["request", "observation", "reconcile"] = 'request',
                      failed: "BrowserResult") -> "BrowserResult": ...

    @overload
    def _owner_status(self, private: "BrowserSession", authority: RequestAuthority, *,
                      purpose: Literal["request", "observation", "reconcile"] = 'request',
                      failed: None = None) -> "BrowserResult | None": ...

    def _owner_status(self, private: "BrowserSession", authority: RequestAuthority, *,
                      purpose: Literal["request", "observation", "reconcile"] = 'request',
                      failed: "BrowserResult | None" = None) -> "BrowserResult | None":
        browser = private._browser
        try:
            authority.phase = 'owner_status'
            owner = cast('RecoveryClient', browser.recovery)
            response = owner.request('status', browser.generation, authority,
                                     browser.settings['scout_recovery']['attempt_timeout'])
            self._owner_budget(response, authority)
            if response['status'] == 'unavailable':
                unavailable = failed or private._result('incomplete', 'Owned browser unavailable.',
                    data={'failure': {'kind': 'control_lost'}, 'recovery': {'kind': 'unavailable'}})
                if (response['generation'] == browser.generation and response['reason'] is None
                        and not self.remote_pending and not self.replacement_required and not authority.inherited_press):
                    if purpose == 'request':
                        return self._replace_failed(private, authority, unavailable, status=response)
                    if purpose == 'observation' and self._restart_available(private):
                        return private._result('success', data={'page_observation': PageObservation(note=UNAVAILABLE)})
                return unavailable
            if response['status'] == 'ready' and response['owned'].generation == browser.generation:
                if response['owned'].endpoint != browser.endpoint:
                    raise OwnershipFailure('Browser endpoint changed without owned generation transition.')
                return failed
            if failed is not None:
                return failed
            if response['status'] == 'ready':
                if purpose == 'observation' or authority.inherited_press:
                    return private._result('incomplete', 'Owned browser generation changed.')
                return self._restart(private, authority, owned=response['owned'])
            if response['status'] == 'busy':
                return private._result('incomplete', 'Owned browser repair remains in progress.', data={
                    'recovery': {'kind': 'busy', 'action_replayed': False}, 'capture': {'state': 'unavailable'}})
            return private._result('incomplete', 'Browser owner unavailable.', data={
                'failure': {'kind': 'owner_check_failed'},
                'recovery': {'kind': 'failed', 'reason': response['reason']}})
        except (OwnershipFailure, ControlUnavailable, TimeoutError):
            _log(logging.ERROR, 'Browser owner status failed', exc_info=True)
            authority.note('ownership')
            return failed or private._result('incomplete', 'Browser owner or ownership verification failed.')

    def _replace_failed(self, private: "BrowserSession", authority: RequestAuthority, failed: "BrowserResult",
                        *, status: "OwnerResponse | None" = None) -> "BrowserResult":
        try:
            repair = self._restart(private, authority, automatic=True, status=status)
        except (OwnershipFailure, ControlUnavailable, TimeoutError):
            _log(logging.ERROR, 'Automatic browser replacement owner verification failed', exc_info=True)
            authority.note('ownership')
            repair = private._result('incomplete', 'Browser owner verification failed.')
        if repair['data'].get('recovery', {}).get('kind') != 'restarted':
            authority.note('control_lost')
        data: BrowserData = {**failed['data'], **repair['data'], 'failure': failed['data']['failure']}
        return {**failed, 'reason': cast(str, failed['reason']) + ' ' + cast(str, repair['reason']), 'data': data}

    def _restart(self, private: "BrowserSession", authority: RequestAuthority, *,
                 owned: "OwnedEndpoint | None" = None, automatic: bool = False,
                 status: "OwnerResponse | None" = None) -> "BrowserResult":
        policy = private._browser.settings['scout_recovery']
        healthy = self.use is BrowserUse.READY and not automatic
        expected_generation = private._browser.generation
        if automatic and (self.replacement_required or private._permissions.get('restart') != 'allowed'
                          or not authority.snapshot().contained or authority.secondary_facts()):
            return private._result('incomplete', 'Automatic browser replacement is not permitted.',
                data={'recovery': {'kind': 'unavailable', 'restart_denied': True}})
        if owned is None and private._browser.recovery is not None:
            if status is None:
                status = private._browser.recovery.request('status', expected_generation,
                                                           authority, policy['attempt_timeout'])
                self._owner_budget(status, authority)
            if automatic and (self.remote_pending or status['generation'] != expected_generation
                              or status['reason'] is not None):
                return private._result('incomplete', 'Owned browser repair requires fresh owner state.',
                    data={'recovery': {'kind': 'pending', 'action_replayed': False}})
            if status['status'] == 'ready' and status['owned'].generation > private._browser.generation:
                owned = status['owned']
            elif status['status'] == 'ready' and status['owned'].endpoint != private._browser.endpoint:
                raise OwnershipFailure('Browser endpoint changed without owned generation transition.')
            elif status['status'] == 'unavailable':
                healthy = False
                expected_generation = status['generation']
            elif status['status'] != 'ready':
                return private._result('incomplete', 'Owned browser repair is pending or unavailable.',
                    data={'failure': {'kind': 'control_lost'},
                          'recovery': {'kind': 'pending', 'restart_denied': status['status'] not in {'busy'}}})
        if owned is None and (policy['strategy'] == 'reconnect' or private._browser.recovery is None
                              or self.replacements_remaining <= 0 or self._remaining_repair() <= 0 or self.repair_pending):
            return private._result('rejected' if healthy else 'incomplete', 'Owned replacement unavailable within mission allowance.',
                data={**({} if healthy else {'failure': {'kind': 'control_lost'}}),
                      'recovery': {'kind': 'exhausted', 'restart_denied': True}})
        failures = []
        proof: _RepairProof = {}
        for attempt in range(2 if automatic else policy['restart_attempts']):
            authority.check()
            if automatic and attempt:
                owned = proof.get('descriptor')
                if (owned is None or owned.generation <= expected_generation or self.replacements_remaining
                        or self.remote_pending or self.repair_pending or not authority.snapshot().contained
                        or authority.secondary_facts()):
                    break
            timeout = min(policy['attempt_timeout'], self._remaining_repair(), authority.deadline - time.monotonic())
            if timeout <= 0:
                break
            child = RequestAuthority(authority.call_id + '-restart-' + str(attempt), parent=authority)
            candidate = self._fork(private, child, keep_refs=False)
            proof = {}

            def restart(child: RequestAuthority = child, candidate: "BrowserSession" = candidate,
                        proof: _RepairProof = proof, attempt: int = attempt,
                        owned: "OwnedEndpoint | None" = owned,
                        expected_generation: int = expected_generation) -> "_Repaired | None":
                with child.lifecycle_lock:
                    child.worker_tid = threading.get_ident()
                try:
                    child.phase = 'restart'
                    descriptor = owned
                    recovery = cast("RecoveryClient", candidate._browser.recovery)
                    if descriptor is None and attempt:
                        status = recovery.request('status', expected_generation, child, timeout)
                        if status['status'] == 'ready':
                            descriptor = status['owned']
                        elif status['status'] == 'unavailable':
                            expected_generation = status['generation']
                        else:
                            proof['owner'] = status
                            return None
                    if descriptor is None:
                        with self.lock, child.gate:
                            child.check()
                            self.remote_pending = True
                        response = recovery.request('restart', expected_generation, child, timeout)
                        self._owner_budget(response, child)
                        if response['status'] != 'ready':
                            proof['owner'] = response
                            return None
                        descriptor = response['owned']
                    if descriptor.generation <= candidate._browser.generation:
                        if descriptor.endpoint != candidate._browser.endpoint:
                            raise OwnershipFailure('Browser endpoint changed without owned generation transition.')
                        raise ControlUnavailable('Browser replacement did not advance the generation.')
                    proof['descriptor'] = descriptor
                    child.generation = descriptor.generation
                    candidate._browser.endpoint = descriptor.endpoint
                    candidate._browser.generation = descriptor.generation
                    candidate._connect(timeout=timeout)
                    child.phase = 'sandbox'
                    verify_sandbox(candidate)
                    child.check()
                    data: BrowserData = {'recovery': {'kind': 'restarted',
                            'generation': descriptor.generation, 'reconnect_failures': [],
                            'restart_attempts': 1 if automatic else attempt + 1, 'refs_invalidated': True,
                            'session_state_lost': True, 'action_replayed': False},
                            'capture': {'state': 'unavailable'}}
                    proof['data'] = data
                    child.phase = 'recovery_observation'
                    candidate._transport.capture_deadline = time.monotonic() + candidate._browser.settings['browser']['capture_timeout']
                    try:
                        data = {**data, 'snapshot': candidate._inspect_snapshot(candidate._target),
                                'target_id': candidate._target, 'capture': {'state': 'fresh'}}
                    except (RequestRevoked, OwnershipFailure):
                        raise
                    except Exception as error:
                        child.note('capture_unavailable' if isinstance(error, (TimeoutError, ActionRejected, BrowserFailure)) else 'unknown')
                        _log(logging.ERROR, 'Replacement browser capture unavailable', exc_info=True)
                    child.check()
                    return data, dict(candidate._refs), candidate._target
                finally:
                    child.phase = 'cleanup'
                    try:
                        candidate._disconnect()
                    except Exception:
                        child.note('cleanup_unavailable')
                        child._shutdown()
                        raise
                    finally:
                        with child.lifecycle_lock:
                            set_interrupt(False)
                            child.done.set()

            self._begin_repair(child)
            try:
                outcome = run_bounded_sync(restart, timeout, label='scout-browser-restart',
                                           on_timeout=lambda child=child: child.revoke())
                authority.check()
                if outcome.timed_out:
                    failures.append('TimeoutError')
                    if automatic or 'data' not in proof:
                        continue
                    data, refs, selected = proof['data'], {}, candidate._target
                elif outcome.value is None:
                    response = proof['owner']
                    expected_generation = response['generation']
                    if response['status'] == 'busy' or response['reason'] == 'stale_generation':
                        return private._result('incomplete', 'Owned browser repair requires fresh owner state.',
                            data={'recovery': {'kind': 'pending', 'action_replayed': False},
                                  'capture': {'state': 'unavailable'}})
                    failures.append(response['reason'])
                    continue
                else:
                    data, refs, selected = outcome.value
                private._browser = _RequestBrowser(candidate._browser, authority)
                private._refs, private._selected = refs, selected
                private._page_cursor = None
                _log(logging.WARNING, 'Browser control repaired generation=%s restart_attempts=%s',
                               private._browser.generation, data['recovery']['restart_attempts'])
                return private._result('incomplete', 'Owned browser replaced; tabs and session state lost; action not replayed.',
                                       data=data)
            except RequestRevoked:
                raise
            except OwnershipFailure:
                _log(logging.ERROR, 'Browser replacement refused ownership or sandbox mismatch', exc_info=True)
                authority.note('protection')
                return private._result('incomplete', 'Browser ownership or protection verification failed.', data={})
            except Exception as error:
                _log(logging.ERROR, 'Browser replacement failed attempt=%s', attempt + 1, exc_info=True)
                failures.append(type(error).__name__)
            finally:
                self._end_repair()
        if automatic and self.remote_pending and authority.snapshot().contained:
            reconciled = self._owner_status(private, authority, purpose='reconcile')
            if reconciled is not None:
                return reconciled
            return private._result('incomplete', 'Browser replacement could not be confirmed.',
                data={'recovery': {'kind': 'pending', 'action_replayed': False}})
        if automatic and 'descriptor' in proof and self._restart_available(private):
            return private._result('incomplete', 'Replacement verification incomplete. Request restart to verify it.',
                data={'recovery': {'kind': 'pending', 'action_replayed': False}})
        return private._result('incomplete', 'Browser infrastructure repair exhausted.',
            data={'failure': {'kind': 'control_lost'},
                  'recovery': {'kind': 'exhausted', 'failures': failures, 'restart_denied': True}})
