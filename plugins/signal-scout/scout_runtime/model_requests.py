from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
import logging
import sys
import threading


logger = logging.getLogger(__name__)


@dataclass(eq=False)
class _Binding:
    agent: object
    max_attempts: int
    control: object = None
    prepare: object = None
    reports: object = None
    observe: object = None
    attempts: dict[str, int] = field(default_factory=dict)
    dispatched: set = field(default_factory=set)
    stopped: bool = False


@dataclass(frozen=True)
class _Attempt:
    binding: _Binding
    session_id: str
    api_request_id: str
    number: int
    exc_info: tuple | None = None


_binding = None
_binding_lock = threading.Lock()
_request_attempt = ContextVar('scout_model_request_attempt', default=None)


@contextmanager
def bind_model_requests(agent, *, max_attempts, control=None, prepare=None, reports=None, observe=None):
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


def _execute(*, request, next_call, session_id='', api_request_id='', **context):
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
        request = binding.prepare(request, session_id=session_id,
                                  api_request_id=api_request_id, **context)
        if request is None:
            return None
    if binding.control is not None and not binding.control.before_model_request(api_request_id):
        binding.agent.interrupt(hard_cancel=True)
        return None
    if binding.observe is not None:
        request = binding.observe(request, api_request_id=api_request_id,
                                  collect=binding.control.mode == 'research')
        if request is None:
            return None
        if not binding.control.before_model_request(api_request_id, reclassify=True):
            binding.agent.interrupt(hard_cancel=True)
            return None
    key = (session_id, api_request_id, number)

    def dispatch():
        with _binding_lock:
            binding.dispatched.add(key)
        if binding.reports is not None:
            binding.reports.model(key, 'started')
        try:
            return next_call(request)
        except Exception:
            if binding.reports is not None:
                binding.reports.model(key, 'failed')
            raise

    try:
        if binding.control is not None and binding.control.mode == 'report_only':
            from agent.deadline import run_bounded_sync

            def expire():
                binding.control.expire_report()
                binding.agent.interrupt(hard_cancel=True)
            remaining = binding.control.remaining_report_seconds()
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


def _on_error(*, session_id='', api_request_id='', retryable=None, **_):
    _report_response(session_id, api_request_id, 'failed')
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


def _report_response(session_id, request_id, state, usage=None):
    attempt = _request_attempt.get()
    with _binding_lock:
        binding = _binding
        if (binding is not None and binding.reports is not None and attempt is not None
                and attempt.binding is binding and attempt.session_id == session_id
                and attempt.api_request_id == request_id):
            key = (session_id, request_id, attempt.number)
            if key in binding.dispatched:
                binding.reports.model(key, state, usage)


def _on_response(*, session_id='', api_request_id='', usage=None, **_):
    _report_response(session_id, api_request_id, 'completed', usage)


def register(ctx):
    ctx.register_middleware('llm_execution', _execute)
    ctx.register_hook('api_request_error', _on_error)
    ctx.register_hook('post_api_request', _on_response)
