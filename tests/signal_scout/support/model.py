from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, TypeAlias

import pytest
import yaml

if TYPE_CHECKING:
    from scout_runtime.browser.observation import PageObservation
    from scout_runtime.browser.results import BrowserResult
    from scout_runtime.mission import MissionControl


JsonObject: TypeAlias = dict[str, Any]


class FakeSession:

    def __init__(self, result: JsonObject | None = None) -> None:
        self.result = result or {"status": "success", "reason": None,
                                 "execution_started": False, "data": {"snapshot": "fixture", "target_id": "tab-a"}}
        self.requests = []
        self.closed = False

    def dispatch(self, request: JsonObject) -> JsonObject:
        self.requests.append(deepcopy(request))
        return deepcopy(self.result)

    def request(
        self, proposal: JsonObject, *, call_id: str = "", on_terminal: Callable[[object], None] | None = None
    ) -> JsonObject | BrowserResult:
        result = self.dispatch(proposal)
        if result['status'] == 'fatal' and on_terminal is not None:
            on_terminal(None)
        return result

    def abandon(self, parent_tid: int, reason: str) -> None:
        pass

    def watch_crashes(self, control: MissionControl, on_terminal: Callable[[object], None]) -> None:
        pass

    def take_page_observation(self) -> PageObservation | None:
        return None

    def containment_failed(self) -> bool:
        return False

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def native_plugin(plugin_home: Path) -> ModuleType:
    from hermes_cli.plugins import discover_plugins, get_plugin_manager

    discover_plugins()
    loaded = get_plugin_manager()._plugins["signal-scout"]
    assert loaded.enabled and loaded.error is None
    assert loaded.module is not None
    return loaded.module.browser_tools


def dispatch_result(request: JsonObject) -> str | JsonObject:
    from tools.calls import handle_function_call

    return handle_function_call("browser_scout", request,
                                enabled_tools=["browser_scout"], enabled_toolsets=["signal_scout_browser"])


def dispatch(request: JsonObject) -> str:
    result = dispatch_result(request)
    assert isinstance(result, str)
    return result


@pytest.fixture
def plugin_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({
        "plugins": {"enabled": ["signal-scout"]},
        "tools": {"tool_search": {"enabled": False}},
    }))
    return tmp_path
