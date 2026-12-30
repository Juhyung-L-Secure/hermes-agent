
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
import json
import logging
import time
from typing import TYPE_CHECKING, cast, overload
from urllib.parse import urlsplit

from websockets.sync.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from . import cdp_types
from .facts import EffectFacts, Intent, command_intent
from ._errors import BrowserFailure, RequestRevoked


if TYPE_CHECKING:
    from .lifetime import RequestAuthority


logger = logging.getLogger(__name__)
EVIDENCE_WORLD = 'scout-evidence'


def _destination(url: str) -> tuple[str, str | None, int | None, tuple[str, ...], str, str, bool, bool]:
    parts = urlsplit(url)
    port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    segments = parts.path.removeprefix("/").split("/")
    path = []
    for index, segment in enumerate(segments):
        dots = segment.lower().replace("%2e", ".")
        if dots not in {".", ".."}:
            path.append(segment)
            continue
        if dots == ".." and path:
            path.pop()
        if index == len(segments) - 1:
            path.append("")
    before_fragment, fragment_marker, _ = url.partition("#")
    return (parts.scheme, parts.hostname, port, tuple(path), parts.query, parts.fragment,
            "?" in before_fragment, bool(fragment_marker))


class _NavigationOutcome(Enum):
    READY = "ready"
    CURRENT = "current"
    SAME_DOCUMENT = "same_document"
    RESTORED = "restored"
    DOWNLOAD_DENIED = "download_denied"
    UNCONFIRMED = "unconfirmed"
    OBSERVATION_TIMEOUT = "observation_timeout"
    LOADING_ERROR = "loading_error"


@dataclass(frozen=True)
class _DocumentKey:
    session: str
    frame: str
    loader: str
    document: int


@dataclass(frozen=True)
class _PageState:
    key: _DocumentKey
    url: str
    ready_state: str


@dataclass(frozen=True)
class _Page:
    key: _DocumentKey
    snapshot: str
    url: str
    ready_state: str
    link_fingerprints: tuple[bytes, ...] = field(default=(), kw_only=True, repr=False)
    interrupted: EffectFacts | None = field(default=None, kw_only=True, repr=False)


@dataclass(frozen=True)
class _ObservedEffect:
    outcome: _NavigationOutcome
    document_relation: str
    page: _Page | _PageState
    timeout: float
    elapsed: float


@dataclass
class _FrameReads:
    session: str
    detached: set[str] = field(default_factory=set)
    interrupted: EffectFacts | None = None

    def check_session(self, authority: "RequestAuthority", session: str | None = None) -> None:
        if self.session in self.detached:
            authority.check()
            raise BrowserFailure("Required browser root is unavailable.")
        if session in self.detached:
            authority.check()
            if self.interrupted is None:
                self.interrupted = authority.facts()
            raise _SessionDetached()


@dataclass
class _Observation:
    session: str
    frame: str | None = None
    baseline: _DocumentKey | None = None
    interaction: bool = False
    effects: set[int] = field(default_factory=set)
    replies: set[int] = field(default_factory=set)
    ready: dict[tuple[str, str], float] = field(default_factory=dict)
    deadline: float | None = None
    starts: set[str] = field(default_factory=set)
    commits: set[str] = field(default_factory=set)
    restorations: set[str] = field(default_factory=set)
    confirmed: _DocumentKey | None = None
    expected: str | None = None
    requested_url: str | None = None
    native: _NavigationOutcome | None = None
    executing: bool = True
    sent: bool = False
    navigation: bool = True
    history_changed: bool = False
    acknowledged: float | None = None

    def navigation_reply(self, session: str | None, params: Mapping[str, object] | None,
                         result: cdp_types.CommandResult) -> None:
        frame = result.get("frameId")
        if (session != self.session or "exceptionDetails" in result
                or not isinstance(frame, str) or not frame
                or "loaderId" in result and (not isinstance(result["loaderId"], str) or not result["loaderId"])
                or "errorText" in result and (not isinstance(result["errorText"], str) or not result["errorText"])
                or "isDownload" in result and type(result["isDownload"]) is not bool
                or result.get("isDownload") and "errorText" not in result):
            raise ValueError("Invalid browser navigation result.")
        self.frame = frame
        if result.get("errorText"):
            self.native = (_NavigationOutcome.DOWNLOAD_DENIED if result.get("isDownload") is True
                and result["errorText"] == "net::ERR_ABORTED" else _NavigationOutcome.LOADING_ERROR)
        elif "loaderId" not in result:
            self.native = _NavigationOutcome.SAME_DOCUMENT
            self.requested_url = cast(Mapping[str, str], params)["url"]
        else:
            self.expected = result["loaderId"]
            self.ready = {key: stamp for key, stamp in self.ready.items() if key == (frame, self.expected)}

    def event(self, response: cdp_types._Packet) -> None:
        if not self.sent or response.get("sessionId") != self.session:
            return
        values = response.get("params", {})
        if not isinstance(values, dict):
            raise ValueError("Invalid browser protocol event.")
        method = response.get("method")
        if method == "Page.lifecycleEvent" and values.get("name") == "DOMContentLoaded":
            frame = values.get("frameId")
            if not isinstance(frame, str) or not frame or self.frame is not None and frame != self.frame:
                return
            loader = values.get("loaderId")
            if not isinstance(loader, str) or not loader:
                raise ValueError("Invalid browser readiness event.")
            if self.expected is None or loader == self.expected or loader in self.commits:
                self.ready.setdefault((frame, loader), time.monotonic())
            return
        if self.frame is None:
            return
        if method == "Page.frameNavigated":
            frame = values.get("frame")
            if not isinstance(frame, dict):
                raise ValueError("Invalid browser navigation event.")
            if frame.get("id") == self.frame:
                loader = frame.get("loaderId")
                if not isinstance(loader, str) or not loader:
                    raise ValueError("Invalid browser document loader.")
                if self.expected is None or loader in self.starts:
                    self.commits.add(loader)
                if self.baseline is None or loader != self.baseline.loader:
                    self.navigation = True
                if values.get("type") == "BackForwardCacheRestore":
                    self.restorations.add(loader)
        elif values.get("frameId") == self.frame:
            if method == "Page.frameStartedNavigating":
                loader = values.get("loaderId")
                if isinstance(loader, str) and loader:
                    self.starts.add(loader)
                self.navigation = True
            elif method in {"Page.frameRequestedNavigation", "Page.frameStartedLoading"}:
                self.navigation = True
            elif method == "Page.navigatedWithinDocument":
                self.history_changed = True

    @property
    def same_document(self) -> bool:
        return self.history_changed and self.baseline is not None and self.commits <= {self.baseline.loader}

    def ready_loaders(self) -> set[str]:
        anchored = self.starts & self.commits
        if self.expected is not None:
            anchored.add(self.expected)
        frame, deadline = cast(str, self.frame), cast(float, self.deadline)
        return {loader for loader in anchored - self.restorations
                if (frame, loader) in self.ready and self.ready[frame, loader] <= deadline}

    def candidate(self, key: _DocumentKey) -> _NavigationOutcome:
        if (key.session, key.frame) != (self.session, self.frame):
            return _NavigationOutcome.UNCONFIRMED
        if self.native is not None:
            return self.native
        if key == self.baseline:
            if self.same_document:
                return _NavigationOutcome.SAME_DOCUMENT
            if self.interaction and not self.navigation:
                return _NavigationOutcome.CURRENT
            return _NavigationOutcome.UNCONFIRMED
        if self.baseline is not None and key.loader in self.restorations:
            return _NavigationOutcome.RESTORED
        if key.loader in self.ready_loaders():
            return _NavigationOutcome.READY
        return _NavigationOutcome.UNCONFIRMED

    def classify(self, page: _Page | _PageState) -> tuple[_NavigationOutcome, str]:
        key = page.key
        outcome = self.candidate(key)
        if outcome in {_NavigationOutcome.READY, _NavigationOutcome.RESTORED} and key != self.confirmed:
            outcome = _NavigationOutcome.UNCONFIRMED
        if self.baseline is not None:
            return outcome, "same" if key == self.baseline else "changed"
        if outcome is _NavigationOutcome.SAME_DOCUMENT:
            if (self.commits or key != self.confirmed
                    or _destination(page.url) != _destination(cast(str, self.requested_url))):
                return _NavigationOutcome.UNCONFIRMED, "unknown"
            return outcome, "same"
        if self.expected is not None and not page.url.startswith(("http://", "https://")):
            return _NavigationOutcome.UNCONFIRMED, "unknown"
        if outcome is _NavigationOutcome.READY or (
                self.confirmed is None and self.expected is not None and key.loader not in self.restorations
                and (key.session, key.frame, key.loader) == (self.session, self.frame, self.expected)):
            return outcome, "changed"
        return outcome, "unknown"


class _ProtocolError(Exception):
    def __init__(self, error: Mapping[str, object]) -> None:
        code, message = error.get("code"), error.get("message")
        self.frame_unavailable = code in {-32602, -32000} and message in {
            "No frame for given id found", "Frame with the given id was not found.",
            "No target with given id found",
        } or (code, message) == (-32602, "Frame with the given frameId is not found.")
        self.stale = code == -32000 and message in {
            "No node with given id found", "Node with given id does not belong to the document",
            "Could not find node with given id", "Cannot find context with specified id",
            "Cannot find context with specified id.", "Cannot find object with given id",
            "No frame for given id found", "No target with given id found",
            "Node is detached from document", "Frame with the given id was not found.",
            "Node does not have a layout object",
        }
        self.no_hit = code == -32000 and message == "No node found at given location"
        self.tab_creation_failed = code == -32000 and message == "Failed to open a new tab"
        super().__init__("Browser inspection protocol failed.")


class _SessionDetached(_ProtocolError):
    def __init__(self) -> None:
        self.frame_unavailable = True
        self.stale = self.no_hit = self.tab_creation_failed = False
        Exception.__init__(self, "Browser frame session detached.")


@dataclass
class _Connection:
    socket: ClientConnection
    sequence: int = 0
    sessions: dict[str, str] = field(default_factory=dict)
    observers: set[str] = field(default_factory=set)
    dialogs: set[str | None] = field(default_factory=set)
    reusable: bool = True

    def abort(self) -> None:
        self.reusable = False
        self.sessions.clear()
        self.observers.clear()
        self.socket.close_socket()

    def close(self) -> None:
        self.reusable = False
        self.sessions.clear()
        self.observers.clear()
        self.socket.close()


class _CDP:
    frame_reads: _FrameReads | None = None

    @overload
    def __init__(self, endpoint: str, timeout: float, observation_timeout: float,
                 interaction_observation_timeout: float, authority: "RequestAuthority | None" = None,
                 *, connection: None = None) -> None: ...

    @overload
    def __init__(self, endpoint: str, timeout: float, observation_timeout: float,
                 interaction_observation_timeout: float, authority: "RequestAuthority",
                 *, connection: _Connection | None = None) -> None: ...

    def __init__(self, endpoint: str, timeout: float, observation_timeout: float,
                 interaction_observation_timeout: float, authority: "RequestAuthority | None" = None,
                 *, connection: _Connection | None = None) -> None:
        self.authority = authority
        self.capture_deadline: float | None = None
        self.timeout = timeout
        self.observation_timeout = observation_timeout
        self.interaction_observation_timeout = interaction_observation_timeout
        self._observation: _Observation | None = None
        self._connection: _Connection | None
        if connection is not None:
            self._connection = connection
            cast("RequestAuthority", authority).transport = self
        else:
            if authority is not None:
                authority.check()
            # An idle event backlog can pause the reader before it sees the close reply.
            self._connection = _Connection(connect(endpoint, proxy=None, open_timeout=timeout,
                                      close_timeout=min(timeout, .25), ping_interval=None, max_size=None))
            if authority is not None:
                authority.attach(self)

    @property
    def owned(self) -> _Connection:
        if self._connection is None:
            raise RequestRevoked('Browser connection ownership released.')
        return self._connection

    @property
    def connection(self) -> ClientConnection:
        return self.owned.socket

    @property
    def sequence(self) -> int:
        return self.owned.sequence

    @property
    def reusable(self) -> bool:
        return self._connection is not None and self._connection.reusable

    def release(self) -> _Connection:
        connection, self._connection = self._connection, None
        self.authority = None
        return cast(_Connection, connection)

    def _log(self, level: int, message: str, *args: object, exc_info: bool | None = None) -> None:
        try:
            logger.log(level, "utc=%s local=%s remote=%s " + message,
                datetime.now(UTC).isoformat(),
                getattr(self.connection, "local_address", None),
                getattr(self.connection, "remote_address", None), *args, exc_info=exc_info)
        except Exception:
            pass

    def _event(self, response: cdp_types._Packet) -> None:
        method = response.get("method")
        values = response.get("params", {})
        if not isinstance(values, dict):
            raise ValueError("Invalid browser protocol event.")
        connection = self.owned
        sessions = connection.sessions
        if method in {'Target.detachedFromTarget', 'Target.targetDestroyed', 'Inspector.detached'}:
            if method == 'Target.targetDestroyed':
                target_id = values.get('targetId')
                detached = sessions.get(target_id) if isinstance(target_id, str) else None
            elif method == 'Inspector.detached':
                detached = response.get('sessionId')
            else:
                detached = values.get('sessionId')
            if isinstance(detached, str) and detached:
                if self.frame_reads is not None:
                    self.frame_reads.detached.add(detached)
                connection.observers.discard(detached)
                connection.dialogs.discard(detached)
                for target, session in tuple(sessions.items()):
                    if session == detached:
                        del sessions[target]
                        if self.authority is not None:
                            self.authority.renderer_issues.pop(target, None)
        elif (method in {'Inspector.targetCrashed', 'Target.targetCrashed'} and self.authority is not None
              and self.authority.primary_effects is None):
            for target, session in sessions.items():
                if (method == 'Inspector.targetCrashed' and session == response.get('sessionId')
                        or method == 'Target.targetCrashed' and target == values.get('targetId')):
                    self.authority.renderer_issues[target] = 'crashed'
        elif method == 'Page.javascriptDialogOpening':
            connection.dialogs.add(response.get('sessionId'))
        elif method == 'Page.javascriptDialogClosed':
            connection.dialogs.discard(response.get('sessionId'))
        if method in {"Page.lifecycleEvent", "Page.frameNavigated", "Page.frameStartedNavigating",
                      "Page.frameRequestedNavigation", "Page.frameStartedLoading", "Page.navigatedWithinDocument"}:
            frame = values.get("frame", {})
            self._log(logging.INFO, "Browser event method=%s session=%s frame=%s loader=%s name=%s type=%s",
                method, response.get("sessionId"), values.get("frameId", frame.get("id")),
                values.get("loaderId", frame.get("loaderId")), values.get("name"), values.get("type"))
        elif method == "Page.javascriptDialogOpening":
            self._log(logging.INFO, "Browser dialog session=%s type=%s", response.get("sessionId"), values.get("type"))
        elif method in {"Inspector.detached", "Target.detachedFromTarget", "Inspector.targetCrashed", "Target.targetCrashed"}:
            self._log(logging.ERROR, "Browser control event method=%s session=%s target=%s reason=%s status=%s",
                method, values.get("sessionId", response.get("sessionId")), values.get("targetId"),
                values.get("reason"), values.get("status"))
        if self._observation is not None:
            self._observation.event(response)

    def _receive(self, deadline: float) -> cdp_types._Packet:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Browser receive deadline reached.")
        raw = self.connection.recv(timeout=remaining)
        if time.monotonic() > deadline:
            raise TimeoutError("Browser receive deadline reached.")
        response = json.loads(raw)
        if not isinstance(response, dict):
            raise ValueError("Invalid browser protocol response.")
        if "id" in response:
            number = response["id"]
            if type(number) is not int or number <= 0:
                raise ValueError("Invalid browser command response ID.")
            observation = self._observation
            if observation is not None and number in observation.replies:
                raise ValueError("Duplicate browser effect response.")
        else:
            self._event(response)
        return response

    def command(self, method: str, params: Mapping[str, object] | None = None, session: str | None = None, *,
                intent: Intent | None = None, authority: "RequestAuthority | None" = None,
                root_target: str | None = None) -> cdp_types.CommandResult:
        if self._connection is None:
            raise RequestRevoked('Browser connection ownership released.')
        self._connection.sequence += 1
        command_id = self.sequence
        message = {"id": command_id, "method": method, "params": params or {}}
        if session is not None:
            message["sessionId"] = session
        began = time.monotonic()
        deadline = began + self.timeout
        if self.capture_deadline is not None:
            deadline = min(deadline, self.capture_deadline)
        response_received, wait_state = False, "send"
        protocol_code, protocol_message = None, None
        observation = self._observation
        effect = observation is not None and observation.executing
        if effect:
            observation.sent = True
            observation.effects.add(command_id)
        authority = authority or self.authority
        if authority is None:
            from .lifetime import RequestAuthority

            authority = getattr(self, '_local_authority', None)
            if authority is None:
                authority = self._local_authority = RequestAuthority('direct-cdp')
        intent = command_intent(method, params or {}) if intent is None else intent
        ticket = authority.admit(command_id, method, intent)
        read = self.frame_reads if intent is Intent.READ else None
        try:
            authority.check()
            if read is not None:
                read.check_session(authority, session)
            self._log(logging.INFO, "Browser command send id=%s method=%s session=%s", command_id, method, session)
            self.connection.send(json.dumps(message))
            authority.record(ticket, sent=True)
            authority.check()
            wait_state = "command_response"
            while True:
                response = self._receive(deadline)
                if response.get("id") != command_id:
                    if "id" in response:
                        self._log(logging.INFO, "Browser late response id=%s waiting_id=%s", response["id"], command_id)
                    elif read is not None:
                        read.check_session(authority, session)
                    continue
                response_received = True
                authority.record(ticket, response_received=True)
                if response.get("sessionId") != session:
                    raise ValueError("Invalid browser response session.")
                if "error" in response:
                    error = response["error"]
                    if not isinstance(error, dict):
                        raise ValueError("Invalid browser protocol error.")
                    protocol_code, protocol_message = error.get("code"), error.get("message")
                    authority.record(ticket, response_valid=True)
                    raise _ProtocolError(error)
                result = response["result"]
                if not isinstance(result, dict):
                    raise ValueError("Invalid browser protocol result.")
                if method in {"Runtime.evaluate", "Runtime.callFunctionOn"} and "exceptionDetails" in result:
                    details = result["exceptionDetails"]
                    exception = details.get("exception", {})
                    self._log(logging.ERROR, "Browser runtime failed method=%s timeout_seconds=%s elapsed_ms=%d "
                        "response_received=%s wait_state=%s text=%s description=%s class_name=%s", method,
                        self.timeout, int((time.monotonic() - began) * 1000), response_received, wait_state,
                        details.get("text"), exception.get("description"), exception.get("className"))
                if effect and method == "Page.navigate":
                    observation.navigation_reply(session, params, result)
                    if result.get("errorText") and observation.native is _NavigationOutcome.LOADING_ERROR:
                        self._log(logging.ERROR, "Browser navigation failed id=%s method=%s session=%s error_text=%s",
                            command_id, method, session, result["errorText"])
                replied = time.monotonic()
                if effect:
                    observation.replies.add(command_id)
                    observation.acknowledged = replied
                authority.record(ticket, response_valid=True, acknowledged="exceptionDetails" not in result)
                if root_target is not None and method == 'Page.createIsolatedWorld' and result.get('executionContextId'):
                    authority.renderer_issues.pop(root_target, None)
                self._log(logging.INFO, "Browser command reply id=%s method=%s session=%s elapsed_ms=%d response_received=True",
                    command_id, method, session, int((replied - began) * 1000))
                return result
        except Exception as error:
            if (root_target is not None and authority.primary_effects is None and isinstance(error, TimeoutError)
                    and wait_state == 'command_response' and not response_received
                    and self._connection.sessions.get(root_target) == session and session not in self._connection.dialogs):
                authority.renderer_issues.setdefault(root_target, 'timeout')
            expected = isinstance(error, _ProtocolError) and (error.stale or error.no_hit or error.frame_unavailable)
            if not expected:
                self._connection.reusable = False
            self._log(logging.INFO if expected else logging.ERROR,
                "Browser command failed id=%s method=%s session=%s timeout_seconds=%s elapsed_ms=%d "
                "response_received=%s wait_state=%s protocol_code=%s protocol_message=%s",
                command_id, method, session, self.timeout, int((time.monotonic() - began) * 1000),
                response_received, wait_state, protocol_code, protocol_message, exc_info=True)
            raise

    @contextmanager
    def observe_frames(self, session: str) -> Generator[_FrameReads, None, None]:
        self.frame_reads = reads = _FrameReads(session)
        try:
            yield reads
        finally:
            self.frame_reads = None

    def confirmed_document(self, key: _DocumentKey) -> bool:
        observation = self._observation
        return (observation is not None and observation.confirmed == key
                and observation.candidate(key) in {_NavigationOutcome.READY, _NavigationOutcome.RESTORED})

    def observe(self, effect: Callable[[], object], origin: str | _DocumentKey,
                inspect: Callable[[], _DocumentKey], capture: Callable[[], _Page], *, explicit: bool = False,
                interaction: bool = False, authority: "RequestAuthority | None" = None,
                current: Callable[[], _PageState] | None = None,
                after_ack: Callable[[], None] | None = None) -> _ObservedEffect:
        if self._observation is not None:
            raise RuntimeError("Browser observation is already active.")
        authority = authority or self.authority or getattr(self, '_local_authority', None)
        if authority is not None:
            authority.action_acknowledged = False
        if explicit:
            observation = _Observation(cast(str, origin))
        else:
            baseline = cast(_DocumentKey, origin)
            observation = _Observation(baseline.session, baseline.frame, baseline, interaction, navigation=not interaction)
        connection = self.connection
        self._observation = observation
        try:
            effect()
            observation.executing = False
            if not observation.effects or observation.replies != observation.effects:
                raise ValueError("Browser effect acknowledgment unavailable.")
            authority = authority or self.authority or self._local_authority
            authority.action_acknowledged = True
            self.frame_reads = reads = _FrameReads(observation.session)
            began = cast(float, observation.acknowledged)
            deadline = began + self.observation_timeout
            observation.deadline = deadline
            short_deadline = began + self.interaction_observation_timeout
            if after_ack is not None and observation.expected is not None:
                after_ack()
            document_timeout = False
            while observation.native not in {_NavigationOutcome.DOWNLOAD_DENIED, _NavigationOutcome.LOADING_ERROR}:
                if observation.native is _NavigationOutcome.SAME_DOCUMENT:
                    observation.confirmed = inspect()
                    break
                if not explicit and observation.same_document:
                    break
                if observation.ready_loaders() or (not explicit and observation.restorations):
                    key = inspect()
                    if observation.candidate(key) is not _NavigationOutcome.UNCONFIRMED:
                        observation.confirmed = key
                        break
                try:
                    self._receive(deadline if observation.navigation else short_deadline)
                    reads.check_session(authority)
                except TimeoutError:
                    document_timeout = observation.navigation
                    break
            same = observation.native is _NavigationOutcome.SAME_DOCUMENT if explicit else observation.same_document
            page = current() if current is not None and (same or not observation.navigation) else capture()
            outcome, relation = observation.classify(page)
            if isinstance(page, _PageState) and outcome not in {
                    _NavigationOutcome.CURRENT, _NavigationOutcome.SAME_DOCUMENT}:
                page = capture()
                outcome, relation = observation.classify(page)
            if self.connection is not connection:
                raise RuntimeError("Browser control connection changed.")
            elapsed = time.monotonic() - began
            if document_timeout and outcome is _NavigationOutcome.UNCONFIRMED:
                outcome = _NavigationOutcome.OBSERVATION_TIMEOUT
                self._log(logging.INFO, "Browser observation deadline timeout_seconds=%s elapsed_ms=%d "
                    "response_received=True wait_state=document_observation", self.observation_timeout, int(elapsed * 1000))
            return _ObservedEffect(outcome, relation, page, self.observation_timeout, elapsed)
        except (ValueError, ConnectionClosed, OSError):
            self.owned.reusable = False
            raise
        finally:
            self.frame_reads = None
            self._observation = None

    def abort(self) -> None:
        if self._connection is not None:
            self._connection.abort()

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
