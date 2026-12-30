from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NotRequired, Protocol, TypedDict, Unpack


class _Manifest(Protocol):
    name: str
    version: str


class PluginContext(Protocol):
    manifest: _Manifest

    def register_tool(
        self, *, name: str, toolset: str, schema: Mapping[str, object], handler: Callable[..., object],
    ) -> object: ...
    def register_hook(self, name: str, callback: Callable[..., object], /) -> object: ...
    def register_middleware(self, kind: str, callback: Callable[..., object], /) -> object: ...
    def register_skill(self, name: str, path: Path, /) -> object: ...


class Task(TypedDict):
    id: str
    status: str
    content: str
    parent: NotRequired[str]


class TaskSnapshot(TypedDict):
    todos: list[Task]
    revision: int


class _TodoStore(Protocol):
    def snapshot(self) -> TaskSnapshot: ...


class ContentPart(TypedDict, total=False):
    type: str
    text: str
    image_url: dict[str, str] | str


class MultimodalResult(TypedDict):
    _multimodal: bool
    text_summary: str
    content: list[ContentPart]


class _ToolCall(TypedDict):
    id: str
    function: dict[str, str]


class Message(TypedDict, total=False):
    type: str
    role: str
    name: str
    tool_name: str
    reasoning: str
    content: str | list[ContentPart]
    output: str | list[ContentPart]
    call_id: str
    tool_call_id: str
    tool_calls: list[_ToolCall]


class ModelRequest(TypedDict, total=False):
    messages: list[Message]
    input: list[Message]


class ConversationResult(TypedDict, total=False):
    completed: bool
    failed: bool
    failure_reason: str
    failure_retryable: bool
    interrupted: bool
    partial: bool
    scout_incomplete: bool
    final_response: str | None
    error: str | None
    api_calls: int
    messages: list[Message]


class _Answer(Protocol):
    finish_reason: str | None
    content: object
    tool_calls: object


class _Transport(Protocol):
    def build_kwargs(self, **options: object) -> ModelRequest: ...
    def preflight_kwargs(self, request: ModelRequest, **options: bool) -> ModelRequest: ...
    def validate_response(self, response: object) -> bool: ...
    def normalize_response(self, response: object) -> _Answer: ...


class ToolArgs(TypedDict, total=False):
    action: str
    args: object
    activity: str


ToolComplete = Callable[[str, str, ToolArgs, object], None]
EventCallback = Callable[[str, Mapping[str, object]], None]


class NativeAgent(Protocol):
    model: str
    provider: str
    session_id: str
    api_mode: str
    base_url: str
    max_tokens: int | None
    reasoning_config: dict[str, object] | None
    event_callback: EventCallback | None
    tool_complete_callback: ToolComplete | None
    is_interrupted: bool
    suppress_status_output: bool
    _todo_store: _TodoStore

    def run_conversation(
        self, text: str, *, system_message: str = ..., conversation_history: list[Message] | None = ...,
    ) -> ConversationResult: ...
    def interrupt(self, *, hard_cancel: bool) -> None: ...
    def close(self) -> None: ...
    def steer(self, text: str, *, ticket: int) -> bool: ...
    def steer_evidence(self, ticket: int) -> str | None: ...
    def withdraw_steer(self, ticket: int) -> bool: ...
    def _get_transport(self) -> _Transport: ...
    def _model_supports_vision(self) -> bool: ...
    def _resolved_api_call_timeout(self) -> float: ...
    def _endpoint_reasoning_payload(self) -> dict[str, object] | None: ...
    def _build_api_kwargs(self, messages: list[Message], *, tools_for_api: list[object]) -> ModelRequest: ...
    def _interruptible_api_call(self, request: ModelRequest) -> object: ...
    def _usage_summary_for_api_request_hook(self, response: object) -> dict[str, object] | None: ...
    def _tool_result_content_for_active_model(
        self, name: str, result: MultimodalResult,
    ) -> str | list[ContentPart]: ...


class AgentOptions(TypedDict, total=False):
    model: str
    provider: str
    requested_provider: str
    api_mode: str
    base_url: str
    api_key: str | None
    credential_pool: object
    reasoning_config: dict[str, str]
    max_iterations: int
    run_budget_seconds: float
    max_tokens: int
    fallback_model: list[dict[str, str]]
    quiet_mode: bool
    save_trajectories: bool
    skip_context_files: bool
    skip_memory: bool
    skip_background_review: bool
    step_callback: Callable[[int, object], None]
    status_callback: Callable[[str, str], None]
    tool_start_callback: Callable[[str, str, ToolArgs], None] | None
    tool_complete_callback: ToolComplete | None
    event_callback: EventCallback | None
    persistence: object


class AgentFactory(Protocol):
    def __call__(self, *, enabled_toolsets: list[str], **options: Unpack[AgentOptions]) -> NativeAgent: ...
