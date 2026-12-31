
from ..scout_runtime.actions import ACTION_FIELDS

import base64
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
from pathlib import Path
import threading
from typing import TYPE_CHECKING, TypeVar

from tools.context import is_thread_interrupted

if TYPE_CHECKING:
    from ..scout_runtime.browser.lifetime import RequestAuthority
    from ..scout_runtime.browser.results import BrowserResult, BrowserStatus
    from ..scout_runtime.browser.session import BrowserSession
    from ..scout_runtime.hermes import MultimodalResult, PluginContext
    from ..scout_runtime.mission import MissionControl
    from ..scout_runtime.review_evidence import Evidence


_Args = TypeVar("_Args")
_Result = TypeVar("_Result")


_SCHEMA = {
    "name": "browser_scout",
    "description": (
        "Use the run-owned browser. Follow the action reference for exact args. "
        "Use string values, or {} for actions without arguments. Optional activity describes progress. "
        "Use current references from snapshots or live updates and tab IDs from list_tabs. "
        "Vision actions require the latest viewport PNG and its view ID. One gesture per PNG. "
        "Rejected actions did not execute. Fatal outcomes stop the run. "
        "Navigation success confirms execution, even on an error page. Check data.observation.url "
        "and the snapshot for the actual destination and content. Incomplete navigation can still "
        "return useful content. The page may keep changing after capture."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(ACTION_FIELDS)},
            "args": {
                "type": "object",
                "description": "The exact action-specific argument object; no extra fields.",
                "properties": {
                    "ref": {"type": "string"},
                    "url": {"type": "string"},
                    "text": {"type": "string"},
                    "key": {"type": "string"},
                    "direction": {"type": "string", "enum": ["up", "down"]},
                    "target_id": {"type": "string"},
                    "view": {"type": "string", "minLength": 1},
                    "x": {"type": "string"},
                    "y": {"type": "string"},
                    "to_x": {"type": "string"},
                    "to_y": {"type": "string"},
                    "delta_x": {"type": "string"},
                    "delta_y": {"type": "string"},
                },
                "additionalProperties": False,
            },
            "activity": {"type": "string", "minLength": 1},
        },
        "required": ["action", "args"],
        "additionalProperties": False,
    },
}


@dataclass(repr=False)
class _Binding:
    session: "BrowserSession"
    on_fatal: Callable[[], object]
    action_reference: Callable[[], str]
    active: bool = True
    stopped: bool = False
    sequence: int = 0
    stale_reply: tuple[str, str, str] | None = None
    control: "MissionControl | None" = None
    evidence: "Evidence | None" = None


_binding: _Binding | None = None
_binding_lock = threading.Lock()
_invocation: ContextVar["_Invocation | None"] = ContextVar('scout_browser_invocation', default=None)
_invocations: list["_Invocation"] = []


@dataclass(eq=False)
class _Invocation:
    binding: _Binding | None
    key: tuple[str, str, str, str]
    parent_tid: int
    revoked: bool = False


def _execution(
    *, tool_name: str, args: _Args, next_call: Callable[[_Args], _Result], tool_call_id: str = '',
    session_id: str = '', turn_id: str = '', api_request_id: str = '', **_: object,
) -> _Result:
    if tool_name != 'browser_scout':
        return next_call(args)
    with _binding_lock:
        invocation = _Invocation(_binding, (session_id, turn_id, api_request_id, tool_call_id), threading.get_ident())
        _invocations.append(invocation)
    token = _invocation.set(invocation)
    try:
        return next_call(args)
    finally:
        _invocation.reset(token)
        with _binding_lock:
            _invocations.remove(invocation)


def _post_call(
    *, tool_name: str, status: str, tool_call_id: str = '', session_id: str = '',
    turn_id: str = '', api_request_id: str = '', **_: object,
) -> None:
    if tool_name != 'browser_scout' or status not in {'timeout', 'cancelled', 'blocked'}:
        return
    key = (session_id, turn_id, api_request_id, tool_call_id)
    abandoned: list[tuple[BrowserSession, int]] = []
    with _binding_lock:
        reports = _binding.evidence.reports if _binding and _binding.evidence else None
        for invocation in _invocations:
            if status != 'blocked' and invocation.key == key and is_thread_interrupted(invocation.parent_tid):
                invocation.revoked = True
                if invocation.binding is not None:
                    abandoned.append((invocation.binding.session, invocation.parent_tid))
    for session, parent_tid in abandoned:
        session.abandon(parent_tid, status)
    if reports is not None:
        reports.interrupted(session_id, tool_call_id, status)



def load_action_reference() -> str:
    """Load the complete required reference before starting a research run."""
    try:
        reference = Path(__file__).with_name("action-reference.md").read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        raise RuntimeError("Scout browser action reference unavailable or empty.") from error
    if not reference.strip():
        raise RuntimeError("Scout browser action reference unavailable or empty.")
    return reference


@contextmanager
def bind_browser(
    session: "BrowserSession", *, on_fatal: Callable[[], object], action_reference: str | Callable[[], str],
    control: "MissionControl | None" = None, evidence: "Evidence | None" = None,
) -> Generator[None, None, None]:
    """Bind one trusted session and mandatory stop callback for a scoped run.

    The caller supplies an already-owned BrowserSession, selects only the
    signal_scout_browser toolset (plus status if explicitly wanted), and binds
    its AIAgent.interrupt(hard_cancel=True) callback. Scope exit closes this
    session; the enclosing BrowserRun owner still removes the owned container.
    The caller supplies loaded reference text or its live snapshot getter. Scope exit
    revokes delayed requests; late results cannot invoke the captured callback.
    Binding overlap fails explicitly.
    """
    global _binding
    reference = (lambda: action_reference) if isinstance(action_reference, str) else action_reference
    binding = _Binding(session, on_fatal, reference, control=control, evidence=evidence)
    with _binding_lock:
        if _binding is not None:
            raise RuntimeError("A Scout browser run is already bound.")
        _binding = binding
    if control is not None:
        control.browser = session
        if evidence is not None and evidence.reports is not None:
            control.on_idle_crash = evidence.reports.idle_crash
    try:
        if control is not None and control.check() == 'research':
            session.watch_crashes(control, lambda authority: _stop(binding, binding.sequence, None, authority))
        yield
    finally:
        with _binding_lock:
            binding.active = False
        try:
            requests = getattr(session, '_requests', None)
            if requests is not None:
                requests.close()
            else:
                session.close()
        finally:
            with _binding_lock:
                if _binding is binding:
                    _binding = None
            if control is not None:
                control.browser = None
                control.on_idle_crash = None


def _unavailable(status: "BrowserStatus", reason: str, *, started: bool = False) -> "BrowserResult":
    return {"status": status, "reason": reason, "execution_started": started, "data": {}}


def _format_result(result: "BrowserResult", action: str | None) -> "str | MultimodalResult":
    result["data"].pop("link_fingerprints", None)
    if action != "screenshot" or result["status"] != "success":
        return json.dumps(result, ensure_ascii=False, allow_nan=False)
    screenshot = result["data"]["screenshot"]
    mime = screenshot["mime_type"]
    data = {**result["data"], "screenshot": {"mime_type": mime}}
    image_text = json.dumps({**result, "data": data}, ensure_ascii=False, allow_nan=False)
    # Hermes substitutes text_summary when the model cannot receive the PNG.
    data.pop("viewport", None)
    summary = json.dumps({**result, "data": data}, ensure_ascii=False, allow_nan=False)
    encoded = base64.b64encode(screenshot["bytes"]).decode("ascii")
    return {
        "_multimodal": True,
        "text_summary": summary,
        "content": [
            {"type": "text", "text": image_text},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}},
        ],
    }


def _stop(
    binding: _Binding, sequence: int, invocation: _Invocation | None,
    authority: "RequestAuthority | None" = None,
) -> bool:
    with _binding_lock:
        if (not binding.active or binding is not _binding or binding.sequence != sequence
                or invocation is not None and invocation.revoked
                or authority is not None and authority.revoked.is_set()):
            return False
        if binding.stopped:
            return True
        binding.stopped = True
    binding.on_fatal()
    return True


def _handle(args: object, **_context: object) -> "str | MultimodalResult":
    invocation = _invocation.get()
    reply = invocation.key[:3] if invocation and invocation.key[2] else None
    with _binding_lock:
        binding = invocation.binding if invocation is not None else _binding
        if binding is None or binding is not _binding or not binding.active or invocation is not None and invocation.revoked:
            return json.dumps(_unavailable("rejected", "Scout browser is not bound to a run."))
        if binding.stopped:
            return json.dumps(_unavailable("fatal", "Scout browser run has stopped."))
        binding.sequence += 1
        sequence = binding.sequence
        stale = reply is not None and binding.stale_reply == reply
    if binding.control is not None and binding.control.check() != 'research':
        feedback = binding.control.feedback()
        if feedback['status'] == 'fatal':
            _stop(binding, sequence, invocation)
        return _format_result(feedback, None)
    call_id = invocation.key[-1] if invocation is not None else ''
    action = args.get('action') if isinstance(args, dict) else None
    name = action if isinstance(action, str) and action in ACTION_FIELDS else 'unknown'
    result: BrowserResult
    if stale and name not in {'snapshot', 'screenshot', 'list_tabs', 'get_images', 'unknown'}:
        result = _unavailable('rejected', 'Recovery changed the selected page. Choose an action for the new page.')
    else:
        result = binding.session.request(args, call_id=call_id,
            on_terminal=lambda authority: _stop(binding, sequence, invocation, authority))
    with _binding_lock:
        revoked = not binding.active or binding.sequence != sequence or invocation is not None and invocation.revoked
        if not revoked and result['data'].get('recovery', {}).get('kind') in {'fresh_tab', 'restarted'}:
            binding.stale_reply = reply
    if revoked:
        if binding.evidence is not None and binding.evidence.reports is not None:
            binding.evidence.reports.observe(event=lambda log: log.action(call_id, name, {}, result, None))
        return json.dumps(_unavailable('incomplete', 'Browser request authority revoked.',
                                       started=result['execution_started']))
    if result["data"].get("error", {}).get("kind") == "request_format":
        result = {
            **result,
            "error": result["reason"],
            "data": {**result["data"], "action_reference": binding.action_reference()},
        }
    if binding.control is not None:
        result = binding.control.accept(result)
    target = result.pop('review_target', {})
    if binding.evidence is not None:
        binding.evidence.action(call_id, name, target, result)
    if result["status"] == "fatal":
        _stop(binding, sequence, invocation)

    return _format_result(result, action)


def register(ctx: "PluginContext") -> None:
    """Register the separate browser toolset without changing bootstrap exposure.

    Availability stays static for a conversation. Runtime binding, not a cached
    check_fn, gates every call. No native tool override or raw executor is added.
    """
    ctx.register_middleware("tool_execution", _execution)
    ctx.register_hook("post_tool_call", _post_call)
    ctx.register_tool(name="browser_scout", toolset="signal_scout_browser",
                      schema=_SCHEMA, handler=_handle)
