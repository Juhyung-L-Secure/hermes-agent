import base64
from collections import deque
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
import hashlib
import itertools
import json
import logging
import time
from typing import TYPE_CHECKING, Literal, NotRequired, Protocol, TypedDict, TypeVar, cast, overload

from websockets.exceptions import ConnectionClosed

from hermes_sdk.providers import interrupted

from ..actions import VISION_ACTIONS
from . import cdp_types, mouse, observation, results
from ._cdp import (
    EVIDENCE_WORLD, _CDP, _DocumentKey, _NavigationOutcome, _ObservedEffect, _Page, _PageState, _ProtocolError,
)
from ._errors import ActionRejected, BrowserFailure, _RequiredFrameUnavailable, RequestRevoked, OwnershipFailure, ControlUnavailable
from ._geometry import Point, _clip, _project
from .observation import PageObservation, _Cursor, enroll
from .request import _FormatRejected, copy_request
from .facts import Intent, RendererCheck, RendererState
from .triage import BrowserUse


if TYPE_CHECKING:
    from ..mission import MissionControl
    from .lifetime import BrowserRequests, RequestAuthority, _RequestBrowser
    from .owner import Browser


_T = TypeVar("_T")


class _Invoke(Protocol):
    def __call__(self, operation: Callable[[], _T], *, phase_name: str = "execution") -> _T: ...


class _PreparedRequest(TypedDict):
    action: str
    args: dict[str, str] | mouse.Gesture
    activity: NotRequired[str]


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _SelectedPage(_Page):
    baseline: _Cursor | None


@dataclass(frozen=True)
class _Binding:
    tab: str
    target: str
    frame: str
    document: int
    loader: str
    node: int
    label_for: tuple[int, str] | None = None


@dataclass
class _Frame:
    target: str
    session: str
    context: int | None
    document: int
    loader: str
    parent: str | None


@dataclass(frozen=True)
class _FrameOmission:
    frame: str | None
    target: str | None
    parent: str | None


@dataclass
class _FrameScan:
    frames: dict[str, _Frame]
    omitted: tuple[_FrameOmission, ...] = ()
    link_fingerprints: tuple[bytes, ...] = field(default=(), repr=False)

    def exclude(self, frame: str | None, target: str | None = None, parent: str | None = None) -> None:
        unavailable = {frame} if frame is not None else set()
        while True:
            descendants = {key for key, value in self.frames.items() if value.parent in unavailable}
            if descendants <= unavailable:
                break
            unavailable.update(descendants)
        for key in unavailable:
            self.frames.pop(key, None)
        omission = _FrameOmission(frame, target, parent)
        if not any(item.frame == frame and (frame is not None or item.target == target) for item in self.omitted):
            self.omitted += (omission,)

    def summary(self) -> results._Inspection:
        result: results._Inspection = {"complete": not self.omitted,
                  "omitted_branches": sum(item.frame is not None for item in self.omitted)}
        unresolved = sum(item.frame is None for item in self.omitted)
        if unresolved:
            result["unresolved_iframe_targets"] = unresolved
        if self.omitted:
            result["reason"] = "frame_unavailable"
        return result

    def describe(self, text: str) -> str:
        if self.omitted:
            counts = self.summary()
            parts = []
            if count := counts["omitted_branches"]:
                parts.append(f"{count} unavailable frame " + ("branch omitted" if count == 1 else "branches omitted"))
            if count := counts.get("unresolved_iframe_targets"):
                parts.append(f"{count} iframe " + ("target unavailable or unassociated" if count == 1
                    else "targets unavailable or unassociated"))
            text = "[Scout inspection incomplete: " + "; ".join(parts) + ".]\n" + text
        return text


class _Stopped(Exception):
    pass


class _HiddenPoint(ActionRejected):
    pass


def _native_labels(name: cdp_types.AXValue) -> Iterator[int]:
    for source in name.get("sources", ()):
        if source.get("nativeSource") not in {"labelfor", "labelwrapped"} or source.get("superseded"):
            continue
        for label in source.get("nativeSourceValue", {}).get("relatedNodes", ()):
            node = label.get("backendDOMNodeId")
            if type(node) is int and node > 0:
                yield node


def _checked_state(node: cdp_types.AXNode) -> str:
    for prop in node.get("properties") or ():
        match prop:
            case {"name": "checked", "value": {"value": "true" | "false" | "mixed" as state}}:
                return f" checked={state}"
    return ""


def _link_url(node: cdp_types.AXNode) -> str | None:
    for prop in node.get("properties") or ():
        match prop:
            case {"name": "url", "value": {"value": str(url)}} if url.startswith(("http://", "https://")):
                return url
    return None


def _key_params(value: str) -> dict[str, str | int]:
    parts, modifiers, remaining = value.split("+"), 0, []
    for part in parts:
        bit = {"alt": 1, "control": 2, "ctrl": 2, "meta": 4, "cmd": 4,
               "command": 4, "shift": 8}.get(part.lower()) if len(parts) > 1 else None
        if bit:
            modifiers |= bit
        else:
            remaining.append(part)
    key = "+".join(remaining) if modifiers and remaining else value
    named = {
        "enter": ("Enter", 13), "return": ("Enter", 13), "tab": ("Tab", 9),
        "escape": ("Escape", 27), "esc": ("Escape", 27), "backspace": ("Backspace", 8),
        "delete": ("Delete", 46), "home": ("Home", 36), "end": ("End", 35),
        "pageup": ("PageUp", 33), "pagedown": ("PageDown", 34),
        "arrowup": ("ArrowUp", 38), "up": ("ArrowUp", 38),
        "arrowdown": ("ArrowDown", 40), "down": ("ArrowDown", 40),
        "arrowleft": ("ArrowLeft", 37), "left": ("ArrowLeft", 37),
        "arrowright": ("ArrowRight", 39), "right": ("ArrowRight", 39),
        "space": (" ", 32), " ": (" ", 32), "\n": ("Enter", 13),
        "\r": ("Enter", 13), "\t": ("Tab", 9),
    }
    if key.lower() in named:
        key, virtual = named[key.lower()]
        code = "Space" if key == " " else key
    elif len(key) == 1 and key.isascii() and key.isalpha():
        code, virtual = "Key" + key.upper(), ord(key.upper())
    elif len(key) == 1 and key.isascii() and key.isdigit():
        code, virtual = "Digit" + key, ord(key)
    elif len(key) == 1:
        code, virtual = next(((code, virtual) for chars, code, virtual in (
            (";:", "Semicolon", 186), ("=+", "Equal", 187), (",<", "Comma", 188),
            ("-_", "Minus", 189), (".>", "Period", 190), ("/?", "Slash", 191),
            ("`~", "Backquote", 192), ("[{", "BracketLeft", 219),
            ("\\|", "Backslash", 220), ("]}", "BracketRight", 221),
            ("'\"", "Quote", 222)) if key in chars), ("", 0))
    else:
        code, virtual = key, 0
    result = {"key": key, "code": code, "windowsVirtualKeyCode": virtual,
              "nativeVirtualKeyCode": virtual}
    if modifiers:
        result["modifiers"] = modifiers
    text = {"Enter": "\r", "Tab": "\t"}.get(key, key if len(key) == 1 else None)
    if text is not None and not modifiers & 6:
        result.update(text=text, unmodifiedText=text)
    return result


class BrowserSession:
    """Own browser actions, selected page, original refs and private CDP."""

    def __init__(self, browser: "Browser | _RequestBrowser") -> None:
        self._browser = browser
        self._cdp: _CDP | None = None
        self._refs: dict[str, _Binding] = {}
        self._ref_numbers = itertools.count(1)
        self._authority: RequestAuthority | None = None
        self._requests: BrowserRequests | None = None
        self._selected: str | None = None
        self._terminal = False
        self._fatal_reason = "Browser gate is closed."
        self._page_cursor: _Cursor | None = None
        self._view: mouse.View | None = None


    @property
    def _target(self) -> str:
        return cast(str, self._selected)

    @property
    def _active_authority(self) -> "RequestAuthority":
        return cast("RequestAuthority", self._authority)

    @property
    def _transport(self) -> _CDP:
        return cast(_CDP, self._cdp)

    @property
    def _owner(self) -> "Browser":
        return cast("Browser", self._browser)

    def _request_owner(self) -> "BrowserRequests":
        from .lifetime import BrowserRequests

        if self._requests is None:
            self._requests = BrowserRequests(self)
        return self._requests

    def watch_crashes(self, control: "MissionControl",
                      on_terminal: "Callable[[RequestAuthority | None], object]") -> None:
        from .crashes import CrashMonitor

        owner = self._request_owner()
        owner.monitor = CrashMonitor(owner, control, on_terminal)
        owner.monitor.start()

    def request(self, proposal: object, *, call_id: str = '',
                on_terminal: "Callable[[RequestAuthority | None], object] | None" = None) -> results.BrowserResult:
        result = self._request_owner().dispatch(proposal, call_id=call_id, on_terminal=on_terminal)
        return cast(results.BrowserResult, result)

    def take_page_observation(self) -> PageObservation | None:
        from .observation import PAGE_OBSERVATION, UNAVAILABLE

        if self._terminal:
            return None
        result = cast(results.BrowserResult, self._request_owner().dispatch(PAGE_OBSERVATION))
        page = (result['data'].get('page_observation') if result['status'] == 'success'
                else PageObservation(note=UNAVAILABLE, failure=result))
        notice = result['data'].get('crash_notice')
        if notice:
            page = page or PageObservation()
            return replace(page, note=' '.join(filter(None, (notice, page.note))))
        return page


    def abandon(self, parent_tid: int, reason: str) -> None:
        if self._requests is not None:
            self._requests.abandon(parent_tid=parent_tid)

    def containment_failed(self) -> bool:
        return self._requests is not None and self._requests.containment_failed()


    def _bind(self, target_id: str | None) -> None:
        browser = self._browser
        if target_id is None:
            target_id = self._tabs()[0]["target_id"]
        if not browser.ready or browser.failed:
            raise ValueError("Invalid trusted browser gate binding.")
        policy = browser.settings["browser"]
        permissions = policy["action_permissions"]
        self._permissions = dict(permissions)
        self._scroll_pixels = policy["scroll_pixels"]
        self._navigation_retries = policy["navigation_retries"]
        self._selected = target_id
        if not any(tab["target_id"] == target_id for tab in self._tabs()):
            raise ValueError("Invalid trusted browser gate binding.")


    def _live(self) -> None:
        if self._authority is not None:
            self._authority.check()
        if self._terminal:
            raise _Stopped(self._fatal_reason)
        if not self._browser.ready or self._browser.failed:
            raise _Stopped("Browser control unavailable.")
        if interrupted():
            raise _Stopped("Browser action interrupted.")


    @staticmethod
    def _result(status: results.BrowserStatus, reason: str | None = None, *, started: bool = False,
                data: results.BrowserData | None = None) -> results.BrowserResult:
        return {"status": status, "reason": reason, "execution_started": started,
                "data": {} if data is None else data}


    def _fatal(self, reason: str, started: bool) -> results.BrowserResult:
        if not self._terminal:
            self._terminal = True
            self._fatal_reason = reason
            if self._authority is None:
                try:
                    self._owner.close()
                except Exception:
                    pass
        return self._result("fatal", self._fatal_reason, started=started)


    def close(self) -> None:
        """Revoke this binding before closing its Browser.

        Trusted adapter uses this at scope exit. Host BrowserRun remains owner
        of container removal; closing never selects or closes another tab.
        """
        if not self._terminal:
            self._terminal = True
            if self._authority is None:
                try:
                    self._owner.close()
                except Exception:
                    raise RuntimeError("Browser gate cleanup failed.") from None


    @contextmanager
    def _using_object(self, frame: _Frame, obj: str, *, observe: str | None = None) -> Generator[None, None, None]:
        try:
            yield
        except RequestRevoked:
            raise
        except Exception:
            authority = self._authority
            if authority is not None:
                authority.failure()
            try:
                self._command("Runtime.releaseObject", {"objectId": obj}, frame.session)
            except RequestRevoked:
                raise
            except Exception as error:
                if authority is not None:
                    authority.note('ownership' if isinstance(error, OwnershipFailure) else 'cleanup_unavailable')
                with suppress(Exception):
                    logger.exception('Browser object release failed after an earlier command failed')
            raise
        else:
            with self._transport.observe_frames(observe) if observe is not None else nullcontext():
                self._command("Runtime.releaseObject", {"objectId": obj}, frame.session)


    def _type_target(self, binding: _Binding, frames: Mapping[str, _Frame]) -> tuple[_Frame, str]:
        frame, obj = self._resolve(binding, frames)
        editable = self._call(frame, obj, """function() {
            return this.isConnected && !this.matches(':disabled') && !this.readOnly &&
              (this.isContentEditable || this.localName==='textarea' ||
               (this.localName==='input' && !['hidden','file','button','submit','reset',
                 'image','checkbox','radio','range','color'].includes(this.type)));
        }""", intent=Intent.READ)
        if not editable:
            self._command("Runtime.releaseObject", {"objectId": obj}, frame.session)
            raise ActionRejected("Browser typing target is not editable.")
        return frame, obj


    def _observe_effect(self, action: str, origin: str | _DocumentKey, effect: Callable[[], object],
                        invoke: _Invoke, *, prepare: Callable[[], None] | None = None) -> _ObservedEffect:
        explicit = action == "navigate"
        session = origin if isinstance(origin, str) else origin.session
        def enable_lifecycle() -> None:
            self._command("Page.enable", session=session)
            self._command("Page.setLifecycleEventsEnabled", {"enabled": True}, session)
        if not explicit:
            enable_lifecycle()
        if prepare is not None:
            prepare()
        connection = self._transport
        return invoke(lambda: connection.observe(effect, origin,
            lambda: invoke(lambda: self._document_key(self._frames(self._target, root_only=True).frames),
                           phase_name="observation"),
            lambda: invoke(lambda: self._navigation_page(connection), phase_name="observation"),
            current=lambda: invoke(self._current_page, phase_name="observation"),
            after_ack=(lambda: invoke(enable_lifecycle, phase_name="observation")) if explicit else None,
            explicit=explicit, interaction=action in {"click", "keypress"} or action in VISION_ACTIONS,
            authority=self._authority))


    def _verified_page(self, connection: _CDP | None, read: Callable[[], _T]) -> _T:
        self._live()
        if connection is None or self._cdp is not connection:
            raise OwnershipFailure("Browser control connection changed unexpectedly.")
        self._browser.verify_control()
        page = read()
        self._live()
        if self._cdp is not connection:
            raise OwnershipFailure("Browser control connection changed unexpectedly.")
        return page


    def _navigation_page(self, connection: _CDP | None) -> _Page:
        return self._verified_page(connection, lambda: self._page(self._target))


    def _current_page(self) -> _PageState:
        def read() -> _PageState:
            frames = self._frames(self._target, root_only=True).frames
            key = self._document_key(frames)
            state = self._page_state(frames[key.frame], key)
            if key != self._document_key(self._frames(self._target, root_only=True).frames):
                raise BrowserFailure("Browser document changed during observation.")
            return state
        return self._verified_page(self._cdp, read)


    def _accept_page(self, page: _Page, data: results.BrowserData) -> None:
        if page.interrupted is not None:
            facts = self._active_authority.failure("frame_unavailable", effects=page.interrupted)
            data["failure"] = {"kind": "frame_unavailable", **facts.public()}
            data["capture"] = {"state": "fresh"}
            if "observation" in data:
                data["observation"]["action_completed"] = False
            return
        if page.link_fingerprints:
            data["link_fingerprints"] = page.link_fingerprints
        if isinstance(page, _SelectedPage):
            self._page_cursor = page.baseline if page.ready_state != "loading" else None
            if self._page_cursor is None:
                data["note"] = observation.UNAVAILABLE


    def _selected_page(self, session: str) -> results.BrowserData:
        with self._transport.observe_frames(session):
            page = self._verified_page(self._cdp, lambda: self._page(self._target, selected=True))
        data: results.BrowserData = {"snapshot": page.snapshot, "target_id": self._target}
        self._accept_page(page, data)
        return data


    def _effect_data(self, result: _ObservedEffect, action: str, args: dict[str, str] | mouse.Gesture, *,
                     completed: bool) -> results.BrowserData:
        page = result.page
        data: results.BrowserData = {"target_id": self._target,
            "observation": {"url": page.url, "ready_state": page.ready_state,
                "document_relation": result.document_relation,
                "state": result.outcome.value, "commands_acknowledged": True,
                "action_completed": completed,
                "timeout_seconds": result.timeout, "elapsed_seconds": round(result.elapsed, 3)}}
        if isinstance(page, _Page):
            data["snapshot"] = page.snapshot
            if completed:
                self._accept_page(page, data)
        if action == "navigate":
            data["requested_url"] = cast(dict[str, str], args)["url"]
        return data


    @overload
    def _execute(self, action: Literal["close"], args: dict[str, str],
                 invoke: _Invoke) -> results.BrowserData: ...

    @overload
    def _execute(self, action: str, args: dict[str, str],
                 invoke: _Invoke) -> results.BrowserData | _ObservedEffect: ...

    def _execute(self, action: str, args: dict[str, str],
                 invoke: _Invoke) -> results.BrowserData | _ObservedEffect:
        if action == "list_tabs":
            return {"tabs": invoke(self._tabs)}
        if action == "close":
            invoke(self.close)
            return {"closed": True}
        tab = args["target_id"] if action == "switch_tab" else self._target
        if action == 'reload':
            target = self._session(tab)
            invoke(lambda: self._command('Page.reload', {}, target))
            self._active_authority.action_acknowledged = True
            return invoke(lambda: self._selected_page(target), phase_name="observation")
        if action == "navigate":
            self._page_targets(tab)
            session = self._session(tab)
            return self._observe_effect(action, session,
                lambda: self._command("Page.navigate", {"url": args["url"]}, session), invoke)
        if action == "screenshot":
            key, root = observation._root(self, tab)
            screenshot = invoke(lambda: self._capture(root, key))
            return {"screenshot": {"bytes": screenshot, "mime_type": "image/png"}, "target_id": tab,
                    "viewport": cast(mouse.View, self._view).public()}
        scan = self._frames(tab)
        frames = scan.frames
        root = next(frame for frame in frames.values() if frame.parent is None)
        binding, point = None, None
        focus_chain = None
        if action in {"click", "type"}:
            binding = self._refs.get(args["ref"])
            if binding is None or binding.tab != tab:
                raise _RequiredFrameUnavailable("Original browser reference is unavailable.")
            if action == "type" and binding.label_for is not None:
                raise ActionRejected("Label references require a click.")
        elif action == "keypress":
            binding, focus_chain = self._focus(tab, frames)
        if binding:
            self._scroll(binding, frames)
            point = self._point(binding, frames)
        if focus_chain is not None and self._focus(tab, frames) != (binding, focus_chain):
            raise ActionRejected("Exact browser keyboard focus changed.")
        command = lambda method, params: invoke(lambda: self._command(method, params, root.session))
        if action == "click":
            x, y = cast(Point, point)
            def click() -> None:
                for kind, buttons in (("mousePressed", 1), ("mouseReleased", 0)):
                    self._live()
                    self._command("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y,
                        "button": "left", "buttons": buttons, "clickCount": 1}, root.session)
            return self._observe_effect(action, self._document_key(frames), click, invoke)
        elif action == "type":
            frame, obj = self._type_target(cast(_Binding, binding), frames)
            with self._using_object(frame, obj, observe=root.session):
                invoke(lambda: self._call(frame, obj, "function() { this.focus(); }", intent=Intent.MUTATE))
                if self._focus(tab, frames)[0] != binding:
                    raise BrowserFailure("Exact browser typing focus changed.")
                invoke(lambda: self._call(frame, obj, """function() {
                    if (this.isContentEditable) this.textContent='';
                    else { this.select && this.select(); this.value=''; }
                    this.dispatchEvent(new Event('input', {bubbles:true}));
                }""", intent=Intent.MUTATE))
                if self._focus(tab, frames)[0] != binding:
                    raise BrowserFailure("Exact browser typing focus changed.")
                command("Input.insertText", {"text": args["text"]})
                self._active_authority.action_acknowledged = True
        elif action == "keypress":
            params = _key_params(args["key"])
            def keypress() -> None:
                self._live()
                self._command("Input.dispatchKeyEvent", {"type": "keyDown", **params}, root.session)
                self._live()
                self._command("Input.dispatchKeyEvent", {"type": "keyUp", **{
                    key: value for key, value in params.items() if key not in {"text", "unmodifiedText"}}}, root.session)
            return self._observe_effect(action, self._document_key(frames), keypress, invoke)
        elif action == "back":
            history = self._command("Page.getNavigationHistory", session=root.session)
            if history["currentIndex"] == 0:
                raise ActionRejected("Browser history is unavailable.")
            params = {"entryId": history["entries"][history["currentIndex"] - 1]["id"]}
            return self._observe_effect(action, self._document_key(frames),
                lambda: self._command("Page.navigateToHistoryEntry", params, root.session), invoke)
        elif action == "scroll":
            pixels = self._scroll_pixels * (1 if args["direction"] == "down" else -1)
            invoke(lambda: self._evaluate(root, f"window.scrollBy(0, {pixels})", intent=Intent.MUTATE))
        elif action == "switch_tab":
            invoke(lambda: self._command("Target.activateTarget", {"targetId": tab}))
            self._selected = tab
            self._active_authority.action_acknowledged = True
            return invoke(lambda: self._selected_page(root.session), phase_name="observation")
        elif action == "snapshot":
            snapshot = invoke(lambda: self._run(lambda: self._snapshot(tab, scan)))
            return {"snapshot": snapshot, "target_id": tab, "link_fingerprints": scan.link_fingerprints}
        elif action == "get_images":
            images = invoke(lambda: self._evaluate(root, """[...document.images].map(img => ({
                src:img.src, alt:img.alt, width:img.naturalWidth, height:img.naturalHeight
            })).filter(img => img.src && !img.src.startsWith('data:'))""", intent=Intent.READ))["value"]
            return {"images": images, "target_id": tab,
                    **({"inspection": scan.summary()} if scan.omitted else {})}
        else:
            raise BrowserFailure("Browser action execution unavailable.")
        self._active_authority.action_acknowledged = True
        with self._transport.observe_frames(root.session):
            invoke(self._current_page, phase_name="observation")
        return {"target_id": self._target}


    def _prepare(self, request: object) -> tuple[_PreparedRequest, None] | tuple[None, results.BrowserResult]:
        try:
            self._live()
            prepared = copy_request(request, self._permissions)
            args = mouse.prepare(self._view, prepared['action'], prepared['args'])
            return {**prepared, 'args': args}, None
        except _FormatRejected as error:
            return None, self._result('rejected', str(error), data={'error': {
                'kind': 'request_format', 'code': error.rule.code, 'field': error.rule.field}})
        except ActionRejected as error:
            return None, self._result('rejected', str(error))
        except _Stopped as error:
            return None, self._fatal(str(error), False)

    def _perform(self, action: str, args: dict[str, str] | mouse.Gesture,
                 invoke: _Invoke) -> results.BrowserData | _ObservedEffect:
        data = (args.perform(self, action, invoke) if isinstance(args, mouse.Gesture)
                else self._execute(action, args, invoke))
        view = self._view
        if view is not None and view.held is not None and action != 'screenshot':
            with self._transport.observe_frames(view.key.session):
                invoke(lambda: view.verify(self), phase_name='observation')
        return data

    def _action_result(self, action: str, args: dict[str, str] | mouse.Gesture,
                       data: results.BrowserData | _ObservedEffect, started: bool) -> results.BrowserResult:
        if isinstance(data, _ObservedEffect):
            reason = None
            if data.outcome is _NavigationOutcome.LOADING_ERROR:
                reason = "Browser navigation reported a loading error."
            elif data.outcome is _NavigationOutcome.OBSERVATION_TIMEOUT:
                reason = f"Browser document observation deadline reached after {data.timeout:g} seconds."
            elif data.outcome is _NavigationOutcome.UNCONFIRMED:
                reason = "The observed page did not confirm the navigation destination."
            data = self._effect_data(data, action, args, completed=reason is None)
            if reason is not None:
                return self._result("incomplete", reason, started=True, data=data)
        if "failure" in data:
            return self._result("incomplete", "A frame detached while observing the acknowledged action.",
                                started=True, data=data)
        return self._result("success", started=started, data=data)

    def _rejection(self, action: str, error: ActionRejected) -> results.BrowserResult:
        if isinstance(error, mouse.PointUnavailable):
            return self._result('rejected', str(error), data={'error': {'kind': 'point_unavailable'}})
        if action in VISION_ACTIONS:
            return self._result('rejected', mouse.STALE_VIEW)
        if isinstance(error, _HiddenPoint):
            return self._result("rejected", "Target is hidden, covered or outside the visible area. "
                "Clicking a visible label requires its own reference.")
        return self._result("rejected", "Browser context changed.")


    def dispatch(self, request: object) -> results.BrowserResult:
        from .lifetime import RequestAuthority

        previous = self._authority
        action = request.get('action') if type(request) is dict else None
        if previous is None and (
                isinstance(action, str) and action in VISION_ACTIONS | {'screenshot'}
                or self._view is not None and self._view.held is not None
                or self._requests is not None and (
                    self._requests.active is not None or self._requests.use is not BrowserUse.READY)):
            return self.request(request)
        was_terminal = self._terminal
        if previous is None:
            self._authority = RequestAuthority('direct-session')
        try:
            try:
                prepared = self._prepare(request)
                result = prepared[1] if prepared[1] is not None else self._dispatch(prepared[0])
            except RequestRevoked:
                result = self._fatal('Browser action interrupted.', self._active_authority.started)
            if previous is None and self._terminal and not was_terminal:
                self._active_authority.phase = 'cleanup'
                try:
                    self._owner.close()
                except Exception:
                    logger.exception('Browser direct owner cleanup failed')
                    failure = self._failure('unknown', 'cleanup', result['execution_started'], capture=False)
                    failure['data']['cleanup'] = {'state': 'failed'}
                    if result['status'] == 'fatal':
                        failure.update(status=result['status'], reason=result['reason'])
                    result = failure
            return result
        finally:
            if previous is None and self._view is not None and self._active_authority.facts().mutations:
                self._view = None
            self._authority = previous


    def _dispatch(self, request: _PreparedRequest) -> results.BrowserResult:
        started, action, phase, began = False, "unknown", "preparation", time.monotonic()
        self._active_authority.action_acknowledged = False
        def invoke(operation: Callable[[], _T], *, phase_name: str = "execution") -> _T:
            nonlocal started, phase
            if self._permissions.get(action, "blocked") == "blocked":
                raise ActionRejected("Browser action is blocked.")
            phase = phase_name
            self._active_authority.phase = phase
            self._live()
            if self._cdp is not connection:
                raise OwnershipFailure("Browser control connection changed unexpectedly.")
            started = True
            self._active_authority.started = True
            return operation()
        def diagnostic(*, failure: str | None = None) -> None:
            try:
                logger.error("Browser action failed action=%s phase=%s elapsed_ms=%d failure=%s",
                    action, phase, int((time.monotonic() - began) * 1000), failure,
                    exc_info=True if failure is None else None)
            except Exception:
                pass
        def incomplete(attempt: _ObservedEffect,
                       reason: str = "Browser navigation recovery was not performed.") -> results.BrowserResult:
            nonlocal phase
            phase = "observation"
            with self._transport.observe_frames(attempt.page.key.session):
                page = self._navigation_page(connection)
            changed = attempt.outcome is _NavigationOutcome.SAME_DOCUMENT and (
                page.key != attempt.page.key or page.url != attempt.page.url)
            current = attempt if changed else replace(attempt, page=page)
            data = self._effect_data(current, action, request["args"], completed=False)
            if changed:
                data["capture"] = {"state": "unavailable", "reason": "Page changed during retry observation."}
            return self._result("incomplete", reason, started=True, data=data)
        try:
            self._live()
            action = request["action"]
            connection = self._cdp
            if action == 'close':
                data = self._execute(action, cast(dict[str, str], request['args']), invoke)
                return self._result('success', started=started, data=data)
            if self._cdp is None:
                self._connect()
            connection = self._cdp
            loading_error = None
            attempts = 1 + self._navigation_retries if action == "navigate" else 1
            attempt = 0
            while True:
                phase = "preparation"
                self._active_authority.phase = phase
                try:
                    args = request["args"]
                    self._browser.verify_control()
                    if connection is None or self._cdp is not connection:
                        raise OwnershipFailure("Browser control connection changed unexpectedly.")
                    self._live()
                    data = self._perform(action, args, invoke)
                except (ActionRejected, _ProtocolError) as error:
                    if (loading_error is not None and phase == "preparation"
                            and (isinstance(error, ActionRejected) or error.stale)):
                        return incomplete(loading_error)
                    raise
                if isinstance(data, _ObservedEffect):
                    if data.outcome is _NavigationOutcome.LOADING_ERROR and action == "navigate" and attempt + 1 < attempts:
                        loading_error = data
                        attempt += 1
                        continue
                    if loading_error is not None and data.outcome is _NavigationOutcome.SAME_DOCUMENT:
                        return incomplete(data, "Browser navigation recovery did not establish document readiness.")
                return self._action_result(action, args, data, started)
        except RequestRevoked:
            raise
        except TimeoutError:
            diagnostic()
            return self._failure('command_timeout', phase, started)
        except (ConnectionClosed, ControlUnavailable, OSError):
            diagnostic()
            return self._failure('control_lost', phase, started, capture=False)
        except BrowserFailure:
            if self._active_authority.action_acknowledged:
                phase = "observation"
            diagnostic()
            return self._failure('inspection_failed', phase, started)
        except _Stopped as error:
            return self._fatal(str(error), started)
        except _RequiredFrameUnavailable as error:
            if not started:
                return self._result("rejected", str(error))
            diagnostic()
            return self._failure('frame_unavailable', phase, True)
        except ActionRejected as error:
            if not started:
                return self._rejection(action, error)
            diagnostic()
            return self._failure('context_changed', phase, True)
        except _ProtocolError as error:
            if error.frame_unavailable and not error.stale and not started:
                return self._result("rejected", "Required browser target or frame is unavailable.")
            if (error.stale or error.frame_unavailable) and not started:
                return self._result("rejected", "Browser context changed.")
            diagnostic()
            if error.stale or error.frame_unavailable:
                return self._failure('context_changed' if error.stale else 'frame_unavailable', phase, started)
            return self._failure("unknown", phase, started, capture=False)
        except OwnershipFailure:
            diagnostic()
            return self._failure('ownership', phase, started, capture=False)
        except Exception:
            diagnostic()
            return self._failure("unknown", phase, started, capture=False)


    def _failure(self, kind: str, phase: str, started: bool, *,
                 capture: bool = True) -> results.BrowserResult:
        connection = self._cdp
        facts = self._active_authority.failure(kind)
        data: results.BrowserData = {'failure': {'kind': kind, **facts.public(), 'phase': phase},
                'capture': {'state': 'unavailable'}}
        if capture and connection is not None and self._target not in self._active_authority.renderer_issues:
            connection.capture_deadline = time.monotonic() + self._browser.settings['browser']['capture_timeout']
            try:
                self._browser.verify_control()
                snapshot = self._inspect_snapshot(self._target)
                data.update(snapshot=snapshot, target_id=self._target)
                data['capture'] = {'state': 'fresh'}
            except RequestRevoked:
                raise
            except OwnershipFailure:
                self._active_authority.note('ownership')
                logger.exception('Browser recovery capture ownership failed')
            except Exception as error:
                self._active_authority.note('capture_unavailable' if isinstance(error, (TimeoutError, ActionRejected, BrowserFailure)) else 'unknown')
                logger.exception('Browser recovery capture unavailable')
            finally:
                connection.capture_deadline = None
        reason = ('Browser observation command reply deadline reached after action acknowledgment.'
                  if phase == 'observation' and facts.action_acknowledged else 'Browser command reply deadline reached.')
        if kind != 'command_timeout':
            reason = {'context_changed': 'Browser context changed; action completion is uncertain.',
                      'frame_unavailable': 'Browser frame unavailable; action completion is uncertain.',
                      'control_lost': 'Browser control connection unavailable.',
                      'ownership': 'Browser ownership verification failed.',
                      'unknown': 'Unknown browser failure; operation completion is uncertain.'}.get(
                          kind, 'Browser inspection unavailable.')
        return self._result('incomplete', reason, started=started, data=data)


    def _command(self, method: str, params: Mapping[str, object] | None = None, session: str | None = None, *,
                 intent: Intent | None = None, root_target: str | None = None) -> cdp_types.CommandResult:
        self._live()
        if not self._browser.ready or self._browser.failed:
            raise BrowserFailure("Browser evidence unavailable.")
        if self._cdp is None:
            self._connect()
        return self._transport.command(method, params, session, intent=intent, authority=self._authority,
                                 root_target=root_target)


    def _connect(self, timeout: float | None = None) -> None:
        self._live()
        self._browser.verify_control()
        policy = self._browser.settings['browser']
        self._cdp = _CDP(self._browser.endpoint, policy['command_timeout'] if timeout is None else timeout,
                         policy['observation_timeout'], policy['interaction_observation_timeout'], self._authority)



    def _run(self, operation: Callable[[], _T]) -> _T:
        began = time.monotonic()
        try:
            return operation()
        except (ActionRejected, TimeoutError, RequestRevoked, OwnershipFailure, ControlUnavailable, ConnectionClosed, OSError):
            raise
        except Exception as error:
            if isinstance(error, _ProtocolError) and error.stale:
                raise ActionRejected("Original browser target is stale.") from None
            if isinstance(error, _ProtocolError) and error.frame_unavailable:
                raise _RequiredFrameUnavailable() from None
            try:
                logger.error("Browser evidence failed operation=inspection elapsed_ms=%d",
                    int((time.monotonic() - began) * 1000), exc_info=True)
            except Exception:
                pass
            raise


    def _session(self, target: str) -> str:
        if self._cdp is None:
            self._connect()
        sessions = self._transport.owned.sessions
        if target not in sessions:
            session = self._command("Target.attachToTarget",
                {"targetId": target, "flatten": True})["sessionId"]
            if not isinstance(session, str) or not session:
                raise ValueError("Invalid browser target session.")
            sessions[target] = session
        return sessions[target]


    def _evaluate(self, frame: _Frame, expression: str, *, value: bool = True, intent: Intent = Intent.UNKNOWN,
                  root_target: str | None = None) -> cdp_types.RemoteObject:
        result = self._command("Runtime.evaluate", {"expression": expression,
            "contextId": frame.context, "returnByValue": value}, frame.session, intent=intent,
            root_target=root_target)
        if "exceptionDetails" in result:
            raise BrowserFailure("Required browser evidence check failed.")
        return result["result"]


    def _page_targets(self, tab: str) -> list[cdp_types.TargetInfo]:
        targets = self._command("Target.getTargets")["targetInfos"]
        if not any(t["targetId"] == tab and t["type"] == "page" for t in targets):
            raise ActionRejected("Original browser tab is unavailable.")
        return targets

    def _read_renderer(self, target: str, *, blank: bool = False) -> RendererCheck:
        try:
            frames = self._frames(target, root_only=True).frames
            root = frames[self._document_key(frames).frame]
            if blank:
                marker = self._evaluate(root, """(() => {
                    const doc = new DOMParser().parseFromString('<main>Scout</main>', 'text/html');
                    return window === top && !opener && location.href === 'about:blank'
                        && document.readyState === 'complete' && document.body.childNodes.length === 0
                        && doc.querySelector('main').textContent === 'Scout';
                })()""", intent=Intent.READ, root_target=target)
                valid = marker.get('value') is True
            else:
                state = self._evaluate(root, 'document.readyState', intent=Intent.READ, root_target=target)
                valid = state.get('value') in ('loading', 'interactive', 'complete')
        except (TimeoutError, _ProtocolError):
            if target in self._active_authority.renderer_issues:
                return RendererCheck(RendererState.UNRESPONSIVE, target)
            raise
        return RendererCheck(RendererState.RESPONSIVE if valid else RendererState.INCONCLUSIVE, target)

    def _probe_tab(self) -> RendererCheck:
        existing = {info['targetId'] for info in self._page_targets(self._target)}
        try:
            target = self._command('Target.createTarget', {'url': 'about:blank', 'background': True})['targetId']
        except _ProtocolError as error:
            if not error.tab_creation_failed:
                raise
            return self._check_siblings(existing)
        if not isinstance(target, str) or not target or target in existing:
            return RendererCheck(RendererState.INCONCLUSIVE)
        try:
            check = self._read_renderer(target, blank=True)
        except (ActionRejected, BrowserFailure, _ProtocolError, TimeoutError):
            check = RendererCheck(RendererState.INCONCLUSIVE)
        sessions = self._transport.owned.sessions
        attached = sessions.get(target)
        self._browser.verify_control()
        pages = self._page_targets(target)
        tab = next(info for info in pages if info['targetId'] == target)
        if tab.get('url') != 'about:blank' or tab.get('openerId'):
            return RendererCheck(RendererState.INCONCLUSIVE)
        if (check.state is RendererState.RESPONSIVE and attached and sessions.get(target) == attached
                and target not in self._active_authority.renderer_issues):
            self._command('Target.activateTarget', {'targetId': target})
            if sessions.get(target) != attached or target in self._active_authority.renderer_issues:
                return RendererCheck(RendererState.INCONCLUSIVE)
            return RendererCheck(RendererState.FRESH, target)
        closed = self._command('Target.closeTarget', {'targetId': target})
        if closed.get('success') is not True or check.state is not RendererState.UNRESPONSIVE:
            return RendererCheck(RendererState.INCONCLUSIVE)
        return self._check_siblings(existing, target)

    def _check_siblings(self, existing: set[str], closed: str | None = None) -> RendererCheck:
        pages = {page['target_id'] for page in self._tabs()}
        for sibling in pages - {self._target, closed}:
            if sibling not in existing:
                return RendererCheck(RendererState.INCONCLUSIVE)
            other = self._read_renderer(sibling)
            if (other.state is RendererState.UNRESPONSIVE
                    and self._active_authority.renderer_issues.pop(sibling, None) == 'timeout'):
                self._browser.verify_control()
                other = self._read_renderer(sibling)
            if other.state is not RendererState.UNRESPONSIVE:
                return other
        if any(page['target_id'] not in pages for page in self._tabs()):
            return RendererCheck(RendererState.INCONCLUSIVE)
        return RendererCheck(RendererState.UNRESPONSIVE)


    def _frames(self, tab: str, *, root_only: bool = False,
                ax_chunks: dict[str, list[cdp_types.AXNode]] | None = None) -> _FrameScan:
        targets = self._page_targets(tab)
        try:
            root_session = self._session(tab)
            trees = [(tab, root_session, self._command("Page.getFrameTree", session=root_session,
                                                       root_target=tab)["frameTree"])]
        except _ProtocolError as error:
            if error.frame_unavailable and not error.stale:
                raise BrowserFailure("Required browser root is unavailable.") from None
            raise
        scan = _FrameScan({})
        # Out-of-process iframe roots identify themselves via Page.getFrameTree;
        # no title/URL matching and no assumed targetId == frameId correspondence.
        for target in targets:
            if not root_only and target["type"] == "iframe":
                try:
                    session = self._session(target["targetId"])
                    trees.append((target["targetId"], session,
                                  self._command("Page.getFrameTree", session=session)["frameTree"]))
                except _ProtocolError as error:
                    if not (error.frame_unavailable or error.stale):
                        raise
                    scan.exclude(None, target["targetId"])
        frames = scan.frames
        excluded = set()

        def exclude_tree(tree: cdp_types.FrameTree) -> None:
            excluded.add(tree["frame"]["id"])
            for child in tree.get("childFrames", ()):
                exclude_tree(child)

        def visit(tree: cdp_types.FrameTree, target: str, session: str, parent: str | None = None) -> None:
            raw = tree["frame"]
            frame_id = raw["id"]
            if frame_id in excluded:
                return
            parent = raw.get("parentId", parent)
            try:
                if ax_chunks is not None:
                    nodes = self._command("Accessibility.getFullAXTree", {"frameId": frame_id}, session)["nodes"]
                    document = nodes[0].get("backendDOMNodeId") if nodes else None
                    if type(document) is not int or document <= 0 or nodes[0].get("frameId") != frame_id:
                        if parent is None:
                            raise BrowserFailure("Required browser root is unavailable.")
                        scan.exclude(frame_id, target, parent)
                        exclude_tree(tree)
                        return
                    ax_chunks[frame_id] = nodes
                    frame = _Frame(target, session, None, document, raw["loaderId"], parent)
                else:
                    root = tab if parent is None and target == tab else None
                    context = self._command("Page.createIsolatedWorld", {"frameId": frame_id,
                        "worldName": EVIDENCE_WORLD}, session, root_target=root)["executionContextId"]
                    frame = _Frame(target, session, context, 0, raw["loaderId"], parent)
                    doc = self._evaluate(frame, "document", value=False, intent=Intent.READ, root_target=root)["objectId"]
                    frame.document = self._command("DOM.describeNode", {"objectId": doc}, session,
                                                   root_target=root)["node"]["backendNodeId"]
                    self._command("Runtime.releaseObject", {"objectId": doc}, session)
            except _ProtocolError as error:
                if parent is None:
                    if error.frame_unavailable and not error.stale:
                        raise BrowserFailure("Required browser root is unavailable.") from None
                    raise
                if not (error.frame_unavailable or error.stale):
                    raise
                scan.exclude(frame_id, target, parent)
                exclude_tree(tree)
                return
            frames[frame_id] = frame
            if root_only:
                return
            for child in tree.get("childFrames", ()):
                child_id = child["frame"]["id"]
                owned = next(((t, s, tr) for t, s, tr in trees[1:] if tr["frame"]["id"] == child_id), None)
                if owned:
                    visit(owned[2], owned[0], owned[1], frame_id)
                else:
                    visit(child, target, session, frame_id)

        visit(trees[0][2], tab, root_session)
        # Remote child roots need not appear in their parent's local frame tree.
        # Join only actual frame parent IDs, including nested remote descendants.
        pending = list(trees[1:])
        while pending:
            ready = [(t, s, tr) for t, s, tr in pending
                     if tr["frame"].get("parentId") in frames]
            if not ready:
                break
            for target, session, tree in ready:
                if tree["frame"]["id"] not in frames:
                    visit(tree, target, session)
                pending.remove((target, session, tree))
        while True:
            descendants = {tree["frame"]["id"] for _, _, tree in pending
                           if tree["frame"].get("parentId") in excluded}
            if descendants <= excluded:
                break
            excluded.update(descendants)
        for target, _, tree in pending:
            parent = tree["frame"].get("parentId")
            if tree["frame"]["id"] not in excluded:
                scan.exclude(None, target, parent)
        return scan


    def _binding(self, tab: str, frame_id: str, frame: _Frame, node: int) -> _Binding:
        return _Binding(tab, frame.target, frame_id, frame.document, frame.loader, node)


    @staticmethod
    def _owner_chain(frame_id: str | None, frames: Mapping[str, _Frame]) -> list[str]:
        result = []
        while frame_id:
            frame = frames.get(frame_id)
            if frame is None:
                raise _RequiredFrameUnavailable()
            result.append(frame_id)
            frame_id = frame.parent
        return result


    def _resolve(self, binding: _Binding, frames: Mapping[str, _Frame]) -> tuple[_Frame, str]:
        frame = frames.get(binding.frame)
        if frame is None:
            raise _RequiredFrameUnavailable()
        if (frame.target, frame.document, frame.loader) != (
                binding.target, binding.document, binding.loader):
            raise ActionRejected("Original browser document changed.")
        obj = self._command("DOM.resolveNode", {"backendNodeId": binding.node,
            "executionContextId": frame.context}, frame.session)["object"].get("objectId")
        if not obj:
            raise ActionRejected("Original browser target is unavailable.")
        return frame, obj


    @overload
    def _call(self, frame: _Frame, obj: str, function: str, args: Sequence[Mapping[str, str]] = (),
              *, value: Literal[False], intent: Intent = Intent.UNKNOWN) -> cdp_types.RemoteObject: ...

    @overload
    def _call(self, frame: _Frame, obj: str, function: str, args: Sequence[Mapping[str, str]] = (),
              *, value: Literal[True] = True, intent: Intent = Intent.UNKNOWN) -> bool | None: ...

    def _call(self, frame: _Frame, obj: str, function: str, args: Sequence[Mapping[str, str]] = (), *,
              value: bool = True, intent: Intent = Intent.UNKNOWN) -> object:
        result = self._command("Runtime.callFunctionOn", {"objectId": obj,
            "functionDeclaration": function, "arguments": list(args), "returnByValue": value}, frame.session, intent=intent)
        if "exceptionDetails" in result:
            raise BrowserFailure("Required browser evidence check failed.")
        return result["result"].get("value") if value else result["result"]


    def _focus(self, tab: str, frames: Mapping[str, _Frame]) -> tuple[_Binding | None, list[_Binding]]:
        frame_id = next(key for key, value in frames.items() if value.parent is None)
        chain = []
        while True:
            frame = frames[frame_id]
            obj = self._evaluate(frame, "document.activeElement", value=False, intent=Intent.READ)
            while obj.get("objectId"):
                node = self._command("DOM.describeNode", {"objectId": obj["objectId"]}, frame.session)["node"]
                self._command("Runtime.releaseObject", {"objectId": obj["objectId"]}, frame.session)
                chain.append(self._binding(tab, frame_id, frame, node["backendNodeId"]))
                # Privileged CDP resolves author roots even when shadowRoot is null.
                shadow = next((root for root in node.get("shadowRoots", ())
                               if root["shadowRootType"] in {"open", "closed"}), None)
                if shadow:
                    root_obj = self._command("DOM.resolveNode", {"backendNodeId": shadow["backendNodeId"],
                        "executionContextId": frame.context}, frame.session)["object"].get("objectId")
                    if not root_obj:
                        raise ActionRejected("Exact keyboard focus is unavailable.")
                    with self._using_object(frame, root_obj):
                        obj = self._call(frame, root_obj, "function() { return this.activeElement; }", value=False, intent=Intent.READ)
                    if obj.get("objectId"):
                        continue
                if node.get("frameId"):
                    if node["frameId"] not in frames:
                        raise _RequiredFrameUnavailable("Exact keyboard focus is unavailable.",
                            frame=node["frameId"], parent=frame_id)
                    frame_id = node["frameId"]
                    break
                return (None if node["localName"] in {"body", "html"} else chain[-1]), chain
            else:
                return None, chain


    def _require_visible(self, frame: _Frame, obj: str) -> None:
        visible = self._call(frame, obj, """function() {
            if (!this.isConnected || this.ownerDocument !== document) return null;
            return this.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
        }""", intent=Intent.READ)
        if visible is None:
            raise ActionRejected("Original browser target is stale.")
        if not visible:
            raise _HiddenPoint("Original browser target is hidden.")


    def _owners_visible(self, binding: _Binding, frames: Mapping[str, _Frame]) -> None:
        # Child visibility alone cannot see a hidden containing iframe.
        chain = self._owner_chain(binding.frame, frames)
        for current, parent_id in itertools.pairwise(chain):
            parent = frames[parent_id]
            owner = self._command("DOM.getFrameOwner", {"frameId": current}, parent.session)["backendNodeId"]
            frame, obj = self._resolve(self._binding(binding.tab, parent_id, parent, owner), frames)
            with self._using_object(frame, obj):
                self._require_visible(frame, obj)


    def _scroll(self, binding: _Binding, frames: Mapping[str, _Frame]) -> None:
        self._owners_visible(binding, frames)
        frame, obj = self._resolve(binding, frames)
        with self._using_object(frame, obj):
            self._require_visible(frame, obj)
            self._command("DOM.scrollIntoViewIfNeeded", {"objectId": obj}, frame.session)
        current = binding.frame
        while parent_id := frames[current].parent:
            parent = frames[parent_id]
            owner = self._command("DOM.getFrameOwner", {"frameId": current}, parent.session)["backendNodeId"]
            self._command("DOM.scrollIntoViewIfNeeded", {"backendNodeId": owner}, parent.session)
            current = parent_id


    def _hit(self, frame: _Frame, point: Point) -> cdp_types.CommandResult:
        scroll = self._evaluate(frame, "({x:scrollX,y:scrollY})", intent=Intent.READ)["value"]
        try:
            # DOM.getNodeForLocation takes document CSS coordinates, unlike quads.
            return self._command("DOM.getNodeForLocation", {
                "x": round(point[0] + scroll["x"]), "y": round(point[1] + scroll["y"])}, frame.session)
        except _ProtocolError as exc:
            if exc.no_hit:
                raise _HiddenPoint("Target interaction point is hidden or covered.") from None
            raise


    def _matches_hit(self, binding: _Binding, frames: Mapping[str, _Frame], frame: _Frame, obj: str,
                     hit: str) -> bool | None:
        if binding.label_for is None:
            return self._call(frame, obj, "function(hit) { while(hit) { if(hit===this) return true; hit=hit.parentNode ?? hit.host; } return false; }",
                              [{"objectId": hit}], intent=Intent.READ)
        node, kind = binding.label_for
        _, control = self._resolve(replace(binding, node=node, label_for=None), frames)
        with self._using_object(frame, control):
            return self._call(frame, obj, """function(hit, control, kind) {
                if (!(this instanceof HTMLLabelElement) || this.control !== control ||
                    !(control instanceof HTMLInputElement) || control.type !== kind ||
                    !control.isConnected || control.ownerDocument !== document || control.matches(':disabled'))
                    return false;
                while (hit && hit !== this) {
                    if (hit instanceof Element && (hit.tabIndex >= 0 ||
                        hit.matches('a, button, input, select, textarea, label, [role], [contenteditable]')))
                        return false;
                    hit = hit.parentNode ?? hit.host;
                }
                return hit === this;
            }""", [{"objectId": hit}, {"objectId": control}, {"value": kind}], intent=Intent.READ)


    def _point(self, binding: _Binding, frames: Mapping[str, _Frame]) -> Point:
        self._owners_visible(binding, frames)
        frame, obj = self._resolve(binding, frames)
        with self._using_object(frame, obj):
            self._require_visible(frame, obj)
            quads = self._command("DOM.getContentQuads", {"objectId": obj}, frame.session)["quads"]
            root = next(key for key, value in frames.items() if value.parent is None)
            viewport = self._evaluate(frames[root], "({width:innerWidth,height:innerHeight})", intent=Intent.READ)["value"]
            for quad in quads:
                points = [(quad[i], quad[i + 1]) for i in range(0, 8, 2)]
                transforms = []
                # Quads are relative to this CDP target's root viewport.
                current = binding.frame
                while (ancestor := frames[current].parent) and frames[ancestor].target == frame.target:
                    current = ancestor
                while parent_id := frames[current].parent:
                    local = frames[current]
                    size = self._evaluate(local, "({width:innerWidth,height:innerHeight})", intent=Intent.READ)["value"]
                    points = _clip(points, size["width"], size["height"])
                    parent = frames[parent_id]
                    owner = self._command("DOM.getFrameOwner", {"frameId": current}, parent.session)["backendNodeId"]
                    box = self._command("DOM.getBoxModel", {"backendNodeId": owner}, parent.session)["model"]["content"]
                    points = [_project(p, box, size["width"], size["height"]) for p in points]
                    transforms.append((current, parent_id, owner, box, size))
                    current = parent_id
                    while (ancestor := frames[current].parent) and frames[ancestor].target == parent.target:
                        current = ancestor
                points = _clip(points, viewport["width"], viewport["height"])
                if len(points) < 3 or not abs(sum(points[i][0] * points[(i + 1) % len(points)][1]
                        - points[(i + 1) % len(points)][0] * points[i][1] for i in range(len(points)))):
                    continue
                point = (round(sum(x for x, _ in points) / len(points)),
                         round(sum(y for _, y in points) / len(points)))
                if not (0 <= point[0] < viewport["width"] and 0 <= point[1] < viewport["height"]):
                    continue
                local_point, local_root = point, root
                covered = False
                for child, parent_id, owner, box, size in reversed(transforms):
                    hit = self._hit(frames[local_root], local_point)
                    if hit["frameId"] != parent_id or hit["backendNodeId"] != owner:
                        covered = True
                        break
                    local_point = _project(local_point, box, size["width"], size["height"], inverse=True)
                    local_root = child
                if covered:
                    continue
                hit = self._hit(frames[local_root], local_point)
                if hit["frameId"] != binding.frame:
                    continue
                hit_obj = self._command("DOM.resolveNode", {"backendNodeId": hit["backendNodeId"],
                    "executionContextId": frame.context}, frame.session)["object"].get("objectId")
                if hit_obj:
                    with self._using_object(frame, hit_obj):
                        if self._matches_hit(binding, frames, frame, obj, hit_obj):
                            return point
            raise _HiddenPoint("Target interaction point is hidden or covered.")


    @staticmethod
    def _document_key(frames: Mapping[str, _Frame]) -> _DocumentKey:
        frame_id, root = next((key, value) for key, value in frames.items() if value.parent is None)
        return _DocumentKey(root.session, frame_id, root.loader, root.document)


    def _accessibility(self, scan: _FrameScan) -> dict[str, list[cdp_types.AXNode]]:
        chunks = {}
        for frame_id, frame in list(scan.frames.items()):
            if frame_id not in scan.frames:
                continue
            try:
                chunks[frame_id] = self._command("Accessibility.getFullAXTree",
                    {"frameId": frame_id}, frame.session)["nodes"]
            except _ProtocolError as error:
                if frame.parent is None:
                    if error.frame_unavailable and not error.stale:
                        raise BrowserFailure("Required browser root is unavailable.") from None
                    raise
                if not (error.frame_unavailable or error.stale):
                    raise
                scan.exclude(frame_id, frame.target, frame.parent)
        return chunks


    def _reference(self, binding: _Binding, refs: dict[_Binding, str]) -> str:
        if binding not in refs:
            ref = "@s" + str(next(self._ref_numbers))
            self._refs[ref] = binding
            refs[binding] = ref
        return refs[binding]


    def _snapshot_text(self, target_id: str, scan: _FrameScan,
                       chunks: Mapping[str, list[cdp_types.AXNode]]) -> str:
        lines = []
        links: deque[str] = deque(maxlen=256)
        refs = {value: key for key, value in self._refs.items()}
        for frame_id, frame in scan.frames.items():
            nodes = chunks[frame_id]
            by_id = {node["nodeId"]: node for node in nodes}
            for node in nodes:
                owner = node
                while "frameId" not in owner and owner.get("parentId") in by_id:
                    owner = by_id[owner["parentId"]]
                if owner.get("frameId") != frame_id:
                    continue
                if node.get("ignored"):
                    continue
                role, name = node.get("role", {}).get("value", ""), node.get("name", {})
                if role in {"none", "generic", "InlineTextBox"}:
                    continue
                if role == "link" and (url := _link_url(node)) and url.isascii():
                    links.append(url)
                ref = ""
                if node.get("backendDOMNodeId") and role not in {"RootWebArea", "StaticText"}:
                    binding = self._binding(target_id, frame_id, frame, node["backendDOMNodeId"])
                    ref = self._reference(binding, refs)
                text = json.dumps(name.get("value", ""), ensure_ascii=False)
                if role in {"radio", "checkbox"}:
                    text += _checked_state(node)
                lines.append(f"- {role} {text}" + (f" [{ref}]" if ref else ""))
                if ref and role in {"radio", "checkbox"}:
                    for label in _native_labels(name):
                        bound = replace(binding, node=label, label_for=(binding.node, role))
                        lines.append(f"- label for {role} {ref} [{self._reference(bound, refs)}]")
        scan.link_fingerprints = tuple(hashlib.sha256(url.encode()).digest() for url in links)
        return scan.describe("\n".join(lines))


    def _snapshot(self, target_id: str, scan: _FrameScan) -> str:
        with self._transport.observe_frames(self._document_key(scan.frames).session) as reads:
            chunks = self._accessibility(scan)
        if reads.detached:
            for name, frame in list(scan.frames.items()):
                if name in scan.frames and frame.session in reads.detached:
                    scan.exclude(name, frame.target, frame.parent)
        return self._snapshot_text(target_id, scan, chunks)


    def _inspect_snapshot(self, target_id: str) -> str:
        return self._run(lambda: self._snapshot(target_id, self._frames(target_id)))


    def _page_state(self, root: _Frame, key: _DocumentKey) -> _PageState:
        page = self._evaluate(root, "({url:location.href,readyState:document.readyState})", intent=Intent.READ)["value"]
        if (not isinstance(page, dict) or not isinstance(page.get("url"), str)
                or page.get("readyState") not in {"loading", "interactive", "complete"}):
            raise BrowserFailure("Required browser page state unavailable.")
        return _PageState(key, page["url"], page["readyState"])


    def _page(self, target_id: str, *, observed_root: _Frame | None = None, selected: bool = False) -> _Page:
        def capture() -> _Page:
            if observed_root is None:
                scan = self._frames(target_id)
                chunks = None
            else:
                # AX roots identify their documents. Only the final scan needs isolated worlds.
                chunks = {}
                scan = self._frames(target_id, ax_chunks=chunks)
            frames = scan.frames
            key = self._document_key(frames)
            root = observed_root or frames[key.frame]
            mark = selected or (observed_root is None and self._cdp is not None and self._cdp.confirmed_document(key))
            baseline = observation.mark_baseline(self, root, key) if mark else None
            state = self._page_state(root, key)
            if chunks is None:
                chunks = self._accessibility(scan)
            after = self._frames(target_id)
            if key != self._document_key(after.frames):
                raise BrowserFailure("Browser document changed during observation.")
            identity = lambda frame: (frame.target, frame.session, frame.loader, frame.document)
            reads = self._cdp.frame_reads if self._cdp is not None else None
            for name, frame in list(frames.items()):
                current = after.frames.get(name)
                if current is None or identity(frame) != identity(current) or (reads and frame.session in reads.detached):
                    scan.exclude(name, frame.target, frame.parent)
            for name, frame in after.frames.items():
                if name not in frames:
                    scan.exclude(name, frame.target, frame.parent)
            for omission in after.omitted:
                scan.exclude(omission.frame, omission.target, omission.parent)
            snapshot = self._snapshot_text(target_id, scan, chunks)
            interrupted = reads.interrupted if reads else None
            if mark:
                return _SelectedPage(key, snapshot, state.url, state.ready_state, baseline,
                                     link_fingerprints=scan.link_fingerprints, interrupted=interrupted)
            return _Page(key, snapshot, state.url, state.ready_state,
                         link_fingerprints=scan.link_fingerprints, interrupted=interrupted)
        return self._run(capture)


    def _tabs(self) -> list[results._Tab]:
        return self._run(lambda: [{"target_id": t["targetId"], "title": t["title"], "url": t["url"]}
            for t in self._command("Target.getTargets")["targetInfos"] if t["type"] == "page"])


    def _capture(self, root: _Frame, key: _DocumentKey) -> bytes:
        try:
            enroll(self, root)
            geometry = mouse.Geometry.read(self, root)
            raw = self._command("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False}, root.session)
        except _ProtocolError as error:
            if error.frame_unavailable:
                raise BrowserFailure("Required viewport capture failed.") from None
            raise
        screenshot = base64.b64decode(raw["data"], validate=True)
        self._view = mouse.View.captured(self, key, geometry, screenshot)
        return screenshot


    def _disconnect(self) -> None:
        try:
            if self._requests is not None:
                self._requests.disconnect_idle()
        finally:
            if self._cdp is not None:
                try:
                    self._run(self._cdp.close)
                finally:
                    self._cdp = None
