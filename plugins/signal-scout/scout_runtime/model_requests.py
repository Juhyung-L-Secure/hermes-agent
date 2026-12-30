from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
import logging
import sys
import threading
import time
from types import TracebackType
from typing import TYPE_CHECKING, Protocol, TypeVar, cast, overload

if TYPE_CHECKING:
    from ..reporting import MissionReports
    from .hermes import ModelRequest, NativeAgent, PluginContext
    from .mission import MissionControl


logger = logging.getLogger(__name__)
_Response = TypeVar('_Response')
_Decision = TypeVar('_Decision')
AttemptKey = tuple[str, str, int]


@dataclass(frozen=True)
class Delivery:
    request: "ModelRequest"
    observations: tuple[tuple[int, bool], ...] = ()
    proposed_revision: int | None = None


class _Prepare(Protocol):
    def __call__(self, request: "ModelRequest", **context: object) -> "ModelRequest | None": ...


class _Observe(Protocol):
    def __call__(
        self, request: "ModelRequest", *, api_request_id: str, collect: bool,
    ) -> Delivery | None: ...


@dataclass(eq=False)
class _Binding:
    agent: "NativeAgent"
    max_attempts: int
    control: "MissionControl | None" = None
    prepare: _Prepare | None = None
    reports: "MissionReports | None" = None
    observe: _Observe | None = None
    attempts: dict[str, int] = field(default_factory=dict)
    dispatched: set[AttemptKey] = field(default_factory=set)
    stopped: bool = False


@dataclass(frozen=True)
class _Attempt:
    binding: _Binding
    session_id: str
    api_request_id: str
    number: int
    exc_info: tuple[type[BaseException], BaseException, TracebackType | None] | tuple[None, None, None] | None = None


_binding: _Binding | None = None
_binding_lock = threading.Lock()
_request_attempt: ContextVar[_Attempt | None] = ContextVar('scout_model_request_attempt', default=None)


@overload
@contextmanager
def bind_model_requests(
    agent: "NativeAgent", *, max_attempts: int, control: "MissionControl | None" = None,
    prepare: _Prepare | None = None, reports: "MissionReports | None" = None, observe: None = None,
) -> Generator[None, None, None]: ...


@overload
@contextmanager
def bind_model_requests(
    agent: "NativeAgent", *, max_attempts: int, control: "MissionControl",
    prepare: _Prepare | None = None, reports: "MissionReports | None" = None, observe: _Observe | None = None,
) -> Generator[None, None, None]: ...


@contextmanager
def bind_model_requests(
    agent: "NativeAgent", *, max_attempts: int, control: "MissionControl | None" = None,
    prepare: _Prepare | None = None, reports: "MissionReports | None" = None, observe: _Observe | None = None,
) -> Generator[None, None, None]:
    global _binding
    binding = _Binding(agent, max_attempts, control, prepare, reports, observe)
    with _binding_lock:
        if _binding is not None:
            raise RuntimeError('A Scout model request budget is already bound.')
        _binding = binding
    try:
        yield
    finally:
        with _binding_lock:
            if _binding is binding:
                _binding = None
        attempt = _request_attempt.get()
        if attempt is not None and attempt.binding is binding:
            _request_attempt.set(None)


def _execute(
    *, request: "ModelRequest", next_call: "Callable[[ModelRequest], _Response]",
    session_id: str = '', api_request_id: str = '', **context: object,
) -> _Response | None:
    _request_attempt.set(None)
    with _binding_lock:
        binding = _binding
        matched = (binding is not None
                   and session_id == binding.agent.session_id and bool(api_request_id))
        if matched:
            number = binding.attempts.get(api_request_id, 0) + 1
            binding.attempts[api_request_id] = number
            attempt = _Attempt(binding, session_id, api_request_id, number)
    if not matched:
        return next_call(request)
    _request_attempt.set(attempt)
    if binding.prepare is not None:
        prepared = binding.prepare(request, session_id=session_id, api_request_id=api_request_id, **context)
        if prepared is None:
            return None
        request = prepared
    control = binding.control
    if control is not None and not control.before_model_request(api_request_id):
        binding.agent.interrupt(hard_cancel=True)
        return None
    observed = Delivery(request)
    if binding.observe is not None:
        control = cast("MissionControl", control)
        observed = binding.observe(request, api_request_id=api_request_id, collect=control.mode == 'research')
        if observed is None:
            return None
        request = observed.request
        if not control.before_model_request(api_request_id, reclassify=True):
            binding.agent.interrupt(hard_cancel=True)
            return None
    key = (session_id, api_request_id, number)

    def dispatch() -> _Response:
        with _binding_lock:
            binding.dispatched.add(key)
        if binding.reports is not None:
            binding.reports.model(key, 'started', phase=control.mode if control else 'research',
                                  observations=observed.observations, proposed_revision=observed.proposed_revision)
        try:
            response = next_call(request)
        except Exception:
            if binding.reports is not None:
                binding.reports.dispatch_failed(key)
            raise
        if binding.reports is not None:
            binding.reports.observe(event=lambda log: log.reported(key, response))
        return response

    try:
        if control is not None and control.mode == 'report_only':
            from agent.deadline import run_bounded_sync

            def expire() -> None:
                control.expire_report()
                binding.agent.interrupt(hard_cancel=True)
            remaining = control.remaining_report_seconds()
            if remaining <= 0:
                expire()
                return None
            bounded = run_bounded_sync(dispatch, remaining,
                                       label='scout-finalization-request', on_timeout=expire)
            return None if bounded.timed_out else bounded.value
        return dispatch()
    except Exception:
        _request_attempt.set(replace(attempt, exc_info=sys.exc_info()))
        raise


def _on_error(
    *, session_id: str = '', api_request_id: str = '', retryable: bool | None = None,
    reason: str | None = None, **_: object,
) -> None:
    _report_response(session_id, api_request_id, 'failed', failure=reason or 'provider', retryable=retryable)
    attempt = _request_attempt.get()
    _request_attempt.set(None)
    if (attempt is None or attempt.session_id != session_id
            or attempt.api_request_id != api_request_id or retryable is not True):
        return
    binding = attempt.binding
    exhausted = False
    with _binding_lock:
        if (_binding is binding and not binding.stopped
                and attempt.number >= binding.max_attempts):
            binding.stopped = True
            binding.agent.interrupt(hard_cancel=True)
            exhausted = True
    if exhausted:
        logger.error('Scout model application budget exhausted session_id=%s api_request_id=%s attempts=%s',
                     session_id, api_request_id, attempt.number, exc_info=attempt.exc_info)


def _report_response(
    session_id: str, request_id: str, state: str, usage: object = None, *,
    failure: str | None = None, retryable: bool | None = None,
) -> None:
    attempt = _request_attempt.get()
    with _binding_lock:
        binding = _binding
        if (binding is not None and attempt is not None
                and attempt.binding is binding and attempt.session_id == session_id
                and attempt.api_request_id == request_id):
            key = (session_id, request_id, attempt.number)
            if key in binding.dispatched:
                if binding.reports is not None:
                    binding.reports.model(key, state, usage, failure=failure, retryable=retryable)
                if state == 'completed' and binding.control is not None and binding.control.goals is not None:
                    binding.control.goals.received()


def _on_response(*, session_id: str = '', api_request_id: str = '', usage: object = None, **_: object) -> None:
    _report_response(session_id, api_request_id, 'completed', usage)


def register(ctx: "PluginContext") -> None:
    ctx.register_middleware('llm_execution', _execute)
    ctx.register_hook('api_request_error', _on_error)
    ctx.register_hook('post_api_request', _on_response)


class ReviewFailure(ValueError):
    """Only fixed categories may reach logs and reports. The provider can echo page data."""

    def __init__(self, category: str, *, retryable: bool = False, delay: float | None = None) -> None:
        super().__init__(category)
        self.category = category
        self.retryable = retryable
        self.delay = delay


def _review_call(
    agent: "NativeAgent", control: "MissionControl", request: "ModelRequest", remaining: float,
) -> object:
    from agent.deadline import run_bounded_sync
    from agent.error_classifier import classify_api_error
    from agent.retry_utils import parse_retry_after_seconds

    try:
        result = run_bounded_sync(lambda: agent._interruptible_api_call(request), remaining,
                                  label='scout-completion-review')
    except Exception as error:
        failure = classify_api_error(error, provider=agent.provider, model=agent.model)
        retryable = failure.retryable and not failure.is_auth and not isinstance(error, InterruptedError)
        delay = parse_retry_after_seconds(getattr(getattr(error, 'response', None), 'headers', None))
        raise ReviewFailure('provider ' + failure.reason.value, retryable=retryable, delay=delay) from None
    if result.timed_out:
        control.require_report('Research time allowance reached during completion review.')
        agent.interrupt(hard_cancel=True)
        raise ReviewFailure('research timeout')
    return result.value


def review_response(
    agent: "NativeAgent", control: "MissionControl", reports: "MissionReports | None", request: "ModelRequest",
    request_id: str, max_attempts: int, *, decode: Callable[[object], _Decision],
    observations: tuple[tuple[int, bool], ...],
) -> _Decision | None:
    """Run one tool-free review. Provider and decision failures spend the same attempts."""
    from agent.retry_utils import jittered_backoff

    def can_review() -> bool:
        return (not agent.is_interrupted and control.check() == 'research'
                and (control.goals is None or control.goals.transition('reviewing')))

    for number in range(1, max_attempts + 1):
        remaining = control.remaining_research_seconds()
        if remaining <= 0 or not can_review():
            return None
        key = agent.session_id, request_id, number
        if reports is not None:
            reports.model(key, 'started', phase='review', observations=observations)
        decision = usage = None
        cause = retryable = None
        try:
            response = _review_call(agent, control, request, remaining)
            if reports is not None:
                reports.observe(event=lambda log: log.reported(key, response))
                usage = agent._usage_summary_for_api_request_hook(response)
            if not agent._get_transport().validate_response(response):
                raise ReviewFailure('invalid provider response', retryable=True)
            decision = decode(response)
            return decision
        except ReviewFailure as failure:
            cause, retryable = failure.category, failure.retryable
            logger.warning('Scout completion review attempt %s of %s failed (%s).',
                           number, max_attempts, failure.category)
            if not failure.retryable or number == max_attempts:
                raise
            delay = failure.delay
        finally:
            if reports is not None:
                reports.model(key, 'completed' if decision is not None else 'failed', usage,
                              failure=cause, retryable=retryable)
        if not can_review():
            return None
        if delay is None:
            delay = jittered_backoff(number, base_delay=2, max_delay=60)
        if delay >= control.remaining_research_seconds():
            return None
        until = time.monotonic() + delay
        while (wait := until - time.monotonic()) > 0:
            if not can_review():
                return None
            time.sleep(min(0.2, wait))
