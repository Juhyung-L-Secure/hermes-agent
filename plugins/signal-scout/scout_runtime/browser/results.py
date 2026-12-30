from typing import Literal, NotRequired, TypedDict

from . import mouse
from .facts import PublicEffects
from .observation import PageObservation
from .triage import PublicTriage


class _Inspection(TypedDict):
    complete: bool
    omitted_branches: int
    unresolved_iframe_targets: NotRequired[int]
    reason: NotRequired[str]


class _Tab(TypedDict):
    target_id: str
    title: str
    url: str


class _Image(TypedDict):
    src: str
    alt: str
    width: int
    height: int


class _Screenshot(TypedDict):
    bytes: bytes
    mime_type: str


class _ObservationDetails(TypedDict):
    url: str
    ready_state: str
    document_relation: str
    state: str
    commands_acknowledged: bool
    action_completed: bool
    timeout_seconds: float
    elapsed_seconds: float


class _ActionError(TypedDict):
    kind: str
    code: NotRequired[str]
    field: NotRequired[str]


class _WorkerStatus(TypedDict):
    cancel_requested: bool
    access_revoked: bool
    termination_confirmed: bool


class _Capture(TypedDict):
    state: Literal["fresh", "unavailable"]
    reason: NotRequired[str]


class _Cleanup(TypedDict):
    state: str
    generation: NotRequired[int]


class _Failure(TypedDict):
    kind: str


class _ActionFailure(PublicEffects):
    kind: str
    primary_kind: NotRequired[str | None]


class RecoveryDetails(TypedDict, total=False):
    kind: str
    reason: str | None
    generation: int
    previous_target_id: str
    target_id: str
    responsive_target_id: str
    refs_invalidated: bool
    session_state_lost: bool
    action_replayed: bool
    reconnect_attempts: int
    restart_attempts: int
    restart_denied: bool
    reconnect_failures: list[str]
    failures: list[str | None]


class BrowserData(TypedDict, total=False):
    action_reference: str
    snapshot: str
    link_fingerprints: tuple[bytes, ...]
    note: str
    target_id: str
    requested_url: str
    tabs: list[_Tab]
    images: list[_Image]
    screenshot: _Screenshot
    viewport: mouse.Viewport
    observation: _ObservationDetails
    inspection: _Inspection
    page_observation: PageObservation | None
    operation: PublicEffects
    triage: PublicTriage
    error: _ActionError
    failure: _ActionFailure | _Failure
    capture: _Capture
    recovery: RecoveryDetails
    worker: _WorkerStatus
    recovery_worker: _WorkerStatus
    crash_notice: str
    cleanup: _Cleanup
    retired_cleanup: _Cleanup
    closed: bool


BrowserStatus = Literal["success", "rejected", "incomplete", "fatal"]


class BrowserResult(TypedDict):
    status: BrowserStatus
    reason: str | None
    execution_started: bool
    data: BrowserData
    error: NotRequired[str | None]
    review_target: NotRequired[dict[str, str]]
