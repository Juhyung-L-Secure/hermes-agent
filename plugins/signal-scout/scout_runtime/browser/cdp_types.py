from typing import Any, NotRequired, TypedDict


class TargetInfo(TypedDict):
    targetId: str
    type: str
    title: str
    url: str
    openerId: NotRequired[str]


class _FrameInfo(TypedDict):
    id: str
    loaderId: str
    parentId: NotRequired[str]


class FrameTree(TypedDict):
    frame: _FrameInfo
    childFrames: NotRequired[list["FrameTree"]]


class _LabelSource(TypedDict, total=False):
    nativeSource: str
    superseded: bool
    nativeSourceValue: dict[str, list[dict[str, object]]]


class AXValue(TypedDict, total=False):
    value: str
    sources: list[_LabelSource]


class AXNode(TypedDict):
    nodeId: str
    frameId: NotRequired[str]
    parentId: NotRequired[str]
    backendDOMNodeId: NotRequired[int]
    ignored: NotRequired[bool]
    role: NotRequired[AXValue]
    name: NotRequired[AXValue]
    properties: NotRequired[list[dict[str, object]]]


class _DOMNode(TypedDict):
    backendNodeId: int
    localName: str
    shadowRoots: NotRequired[list["_DOMNode"]]
    shadowRootType: NotRequired[str]
    frameId: NotRequired[str]


class RemoteObject(TypedDict, total=False):
    objectId: str
    value: Any


class _ExceptionDetails(TypedDict, total=False):
    text: str
    exception: dict[str, object]


class _HistoryEntry(TypedDict):
    id: int


class CommandResult(TypedDict, total=False):
    targetInfos: list[TargetInfo]
    targetId: str
    sessionId: str
    frameId: str
    loaderId: str
    frameTree: FrameTree
    executionContextId: int
    result: RemoteObject
    object: RemoteObject
    node: _DOMNode
    nodes: list[AXNode]
    backendNodeId: int
    quads: list[list[float]]
    model: dict[str, list[float]]
    currentIndex: int
    entries: list[_HistoryEntry]
    success: bool
    data: str
    isDownload: bool
    errorText: str
    exceptionDetails: _ExceptionDetails


class _EventParams(TypedDict, total=False):
    type: str
    name: str
    reason: str
    status: str
    targetId: str
    sessionId: str
    frameId: str
    loaderId: str
    frame: _FrameInfo


class _Packet(TypedDict, total=False):
    id: int
    sessionId: str
    method: str
    params: _EventParams
    error: dict[str, object]
    result: CommandResult
