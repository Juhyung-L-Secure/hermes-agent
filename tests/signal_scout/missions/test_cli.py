from __future__ import annotations

import fcntl
import importlib
import io
import json
import os
import signal
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, TextIO
from unittest.mock import Mock

import pytest
import yaml

from tests.signal_scout.support.diagnostics import isolated
from tests.signal_scout.support.model import FakeSession, dispatch

if TYPE_CHECKING:
    from browser_run import BrowserRun
    from signal_scout.missions.console import NetworkCursor

    from tests.signal_scout.support.model import JsonObject

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "docker/signal-scout"))
import mission_run as host
import browser_run as lifecycle
from environment import project_lock

mission = importlib.import_module("plugins.signal-scout.scout_runtime.mission")
console_module = importlib.import_module("plugins.signal-scout.missions.console")
runtime = importlib.import_module("plugins.signal-scout.scout_runtime.runtime_logging")


@pytest.mark.parametrize("value,expected", [
    ({"completed": True, "final_response": "Answer."}, 0),
    ({"completed": True, "final_response": "Answer.", "failed": True}, 1),
    ({"completed": True, "final_response": "Answer.", "interrupted": True}, 1),
    ({"completed": False, "final_response": "Answer."}, 1),
    ({"completed": True, "final_response": "  "}, 1),
    ({"completed": True, "final_response": None}, 1),
    ({}, 1),
])
def test_MI_035_native_outcome_requires_complete_nonempty_answer(value: JsonObject, expected: int) -> None:
    assert mission.MissionOutcome.from_native(value) == expected


@pytest.mark.parametrize("text", ["", " \n\t"])
def test_MI_032_invalid_request_fails_before_docker(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    monkeypatch.setattr(host, "BrowserRun", lambda *_args, **_kwargs: pytest.fail("Invalid request reached Docker"))
    with pytest.raises(SystemExit) as exit:
        host.main(["--config", str(ROOT / "docker/signal-scout/config.yaml"), text])
    assert exit.value.code == 2
    assert "Research request must be nonempty." in capsys.readouterr().err


@pytest.mark.parametrize('identifier', [None, 1, '..', 'A' * 32, 'a' * 31, 'f' * 32])
def test_RP_044_invalid_launch_id_does_not_reach_research(
    identifier: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = importlib.import_module('plugins.signal-scout.missions.__main__')
    payload = {'text': 'Rice.', 'control': 'f' * 32, 'mission_id': identifier}
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(payload)))
    previous_mask = os.umask(0o077)
    try:
        with pytest.raises(ValueError, match='Invalid Scout mission identifier'):
            runner.main([])
    finally:
        os.umask(previous_mask)


def test_MI_032_full_native_skill_preload_and_disabled_failure(
    native_plugin: ModuleType, plugin_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.skill_commands import build_preloaded_skills_prompt

    prompt, loaded, missing = build_preloaded_skills_prompt(["signal-scout:browser-research"])
    assert loaded == ["signal-scout:browser-research"] and missing == []
    from hermes_cli.plugins import get_plugin_manager
    plugin = get_plugin_manager()._plugins['signal-scout'].module
    assert plugin is not None
    owner = plugin.research_context.ResearchContext()
    assert owner._good.guide == prompt
    assert owner.action_reference == native_plugin.load_action_reference()
    path = plugin_home / "config.yaml"
    config = yaml.safe_load(path.read_text())
    config["skills"] = {"disabled": ["signal-scout:browser-research"]}
    path.write_text(yaml.safe_dump(config))
    runner = importlib.import_module("plugins.signal-scout.missions.__main__")
    import hermes_cli.runtime_provider

    monkeypatch.setattr(hermes_cli.runtime_provider, "resolve_runtime_provider", lambda **_: pytest.fail("Disabled skill reached provider"))
    with pytest.raises(RuntimeError, match="browser-research skill unavailable or disabled"):
        runner.research(mission.MissionRequest("Research rice."), {}, None)


@pytest.mark.parametrize("fault", ["missing", "unreadable", "empty"])
def test_MI_032_BR_006_missing_reference_prevents_provider_and_inference(
    native_plugin: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fault: str
) -> None:
    import hermes_cli.runtime_provider
    import run_agent

    runner = importlib.import_module("plugins.signal-scout.missions.__main__")
    monkeypatch.setattr(native_plugin, "__file__", str(tmp_path / "__init__.py"))
    path = tmp_path / "action-reference.md"
    if fault != "missing":
        path.write_text(" \n" if fault == "empty" else "Required guidance.")
    if fault == "unreadable":
        original = Path.read_text
        def read(current: Path, *args: str | None, **kwargs: str | None) -> str:
            if current == path:
                raise PermissionError("private-file-poison")
            return original(current, *args, **kwargs)
        monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(hermes_cli.runtime_provider, "resolve_runtime_provider",
                        lambda **_: pytest.fail("Missing reference reached provider"))
    monkeypatch.setattr(run_agent, "AIAgent", lambda **_: pytest.fail("Missing reference reached inference"))
    with pytest.raises(RuntimeError, match="^Scout browser action reference unavailable or empty\\.$"):
        runner.research(mission.MissionRequest("Research rice."), {}, None)


def test_MI_032_BR_006_startup_uses_registered_adapter_and_one_reference_copy(
    native_plugin: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from contextlib import nullcontext
    from hermes_cli.plugins import get_plugin_manager
    from tools.schemas import get_tool_definitions
    from tools.todo_tool import TodoStore
    import hermes_cli.runtime_provider
    import run_agent

    runner = importlib.import_module("plugins.signal-scout.missions.__main__")
    browser_module = importlib.import_module("plugins.signal-scout.scout_runtime.browser.owner")
    reference_path = tmp_path / "action-reference.md"
    guide = "# Required fixture reference\n\nExact Unicode guidance 雪.\n"
    reference_path.write_text(guide)
    monkeypatch.setattr(native_plugin, "__file__", str(tmp_path / "__init__.py"))
    config = yaml.safe_load((ROOT / "docker/signal-scout/config.yaml").read_text())
    result = {"status":"rejected", "reason":"args for click must contain exactly: ref.", "execution_started":False,
              "data":{"error":{"kind":"request_format","code":"args_fields","field":"args"}}}
    gate = FakeSession(result)
    plugin = get_plugin_manager()._plugins['signal-scout'].module
    assert plugin is not None
    review = plugin.research_context.review
    monkeypatch.setattr(review, 'review', lambda *_a, **_kw: review.Partial('rice', 'Source blocked.'))
    captured = {}
    monkeypatch.setattr(hermes_cli.runtime_provider, "resolve_runtime_provider", lambda **_: {
        "provider":config["model"]["provider"], "api_mode":"chat_completions", "base_url":"https://offline.test", "api_key":"offline"})
    monkeypatch.setattr(browser_module, "Browser", lambda config: nullcontext(SimpleNamespace(
        session=lambda: gate, observe_selected_page=lambda _timeout: {'url': None})))
    class Agent:
        session_id = 'fixture-agent'
        run_budget_seconds = None
        def __init__(self, *, enabled_toolsets: list[str], **kwargs: object) -> None:
            definitions = get_tool_definitions(enabled_toolsets=enabled_toolsets, quiet_mode=True)
            self.tools = definitions
            self.valid_tool_names = {tool["function"]["name"] for tool in definitions}
            captured["agent"] = self
            self._todo_store = TodoStore()
            reference_path.unlink()
        def interrupt(self, **kwargs: object) -> None:
            pytest.fail("Format rejection stopped mission")
        def run_conversation(
            self, text: str, *, system_message: str, conversation_history: list[JsonObject] | None
        ) -> JsonObject:
            from hermes_cli.middleware import run_llm_execution_middleware
            captured["text"] = text
            captured['role'] = system_message
            assert conversation_history is None
            run_llm_execution_middleware({'messages': [{'role': 'system', 'content': system_message},
                {'role': 'user', 'content': text}]}, lambda value: captured.setdefault('request', value),
                session_id=self.session_id, api_request_id='startup')
            captured["feedback"] = json.loads(dispatch({"action":"click","args":{}}))
            return {"completed":True,"final_response":"Fixture answer."}
        def close(self) -> None:
            captured["closed"] = True
    monkeypatch.setattr(run_agent, "AIAgent", Agent)
    with console_module.MissionConsole(config, stream=io.StringIO()) as console:
        outcome = runner.research(mission.MissionRequest("Research fixture rice."), config, console)
    assert outcome['scout_incomplete'] is True
    assert 'Fixture answer.' in outcome['final_response'] and 'Source blocked.' in outcome['final_response']
    assert captured['text'] == 'Research fixture rice.'
    assert captured['request']['messages'][1]['content'].count(guide) == 1
    assert captured['request']['messages'][1]['content'].endswith('Research fixture rice.')
    assert captured['request']['messages'][0]['content'] == captured['role']
    assert guide not in captured['role']
    assert captured["feedback"] == {
        **result,
        "error": result["reason"],
        "data": {**result["data"], "action_reference": guide},
    }
    assert captured["closed"] and gate.closed
    agent = captured["agent"]
    assert {tool["function"]["name"] for tool in agent.tools} == agent.valid_tool_names == {
        "browser_scout", "scout_report_blocker", "todo_list", "skills_list", "skill_view"}


def test_MI_034_native_console_preserves_saved_handlers_levels_redaction_and_traceback(tmp_path: Path) -> None:
    result = isolated(tmp_path, r'''
        import importlib, io, logging, os, sys, yaml
        from pathlib import Path
        import hermes_logging
        runtime=importlib.import_module('plugins.signal-scout.scout_runtime.runtime_logging')
        MissionConsole=importlib.import_module('plugins.signal-scout.missions.console').MissionConsole
        config=yaml.safe_load((Path(os.environ['HERMES_HOME'])/'config.yaml').read_text())
        runtime.configure_logging('scout',config)
        handlers=list(hermes_logging._queued_file_handlers)
        state=[(h,h.level,h.formatter,list(h.filters),h.maxBytes,h.backupCount) for h in handlers]
        stream=io.StringIO()
        token='glpat-'+'Zx9AbCdEfGhIjKlMnOpQ'
        with MissionConsole(config,verbose=True,stream=stream) as console:
            runtime.configure_logging('scout',config)
            assert sum(bool(getattr(h,'_scout_console',False)) for h in logging.getLogger().handlers)==1
            logger=logging.getLogger('tools.native_probe')
            logger.debug('hidden-debug-detail')
            logger.warning('Retrying API call in 2s (attempt 1/2)')
            try:
                raise ValueError('native-exception-detail '+token)
            except ValueError:
                logger.exception('Provider native failure at https://example.test/path')
            console.progress('Scout token %s',token)
        assert not console.worker.is_alive()
        hermes_logging.flush_log_queue()
        assert state==[(h,h.level,h.formatter,list(h.filters),h.maxBytes,h.backupCount) for h in handlers]
        text=stream.getvalue()
        assert text.count('Retrying API call in 2s (attempt 1/2)')==1
        assert text.count('Traceback (most recent call last):')==1
        assert text.count('ValueError: native-exception-detail')==1
        assert 'Provider native failure at https://example.test/path' in text
        assert 'hidden-debug-detail' not in text and token not in text
        saved=(Path(os.environ['HERMES_HOME'])/'logs/agent.log').read_text()
        assert saved.count('ValueError: native-exception-detail')==1
        assert 'hidden-debug-detail' not in saved and token not in saved
        print('native-console-contract-verified')
    ''')
    assert result.stdout.strip() == "native-console-contract-verified"


def test_MI_034_network_cursor_current_only_append_replace_truncate_and_late_create(tmp_path: Path) -> None:
    path = tmp_path / "proxy.log"
    path.write_text("previous-run\n")
    stream = io.StringIO()
    cursor = console_module.NetworkCursor(path, stream)
    with path.open("a") as file:
        file.write("current\nTraceback detail\n")
    cursor.poll()
    path.rename(tmp_path / "proxy.log.1")
    path.write_text("replacement\n")
    cursor.poll()
    path.write_text("short\n")
    cursor.poll()
    cursor.close()
    late = console_module.NetworkCursor(tmp_path / "firewall.log", stream)
    (tmp_path / "firewall.log").write_text("new-file\n")
    late.poll()
    late.close()
    assert stream.getvalue() == "current\nTraceback detail\nreplacement\nshort\nnew-file\n"


def bare_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> BrowserRun:
    monkeypatch.setenv("HOME", str(tmp_path))
    run = lifecycle.BrowserRun.__new__(lifecycle.BrowserRun)
    run.config = yaml.safe_load((ROOT / "docker/signal-scout/config.yaml").read_text())
    run.project = "scout-unit-" + uuid.uuid4().hex
    run.run = uuid.uuid4().hex
    run.compose = ["docker", "compose", "-p", run.project]
    run.container = run.endpoint = run.lock = run._helper_state = None
    run.restore_helpers = True
    run._diagnostics = Mock()
    run._verbose, run._config_override = False, None
    run._base_compose = run.compose[:]
    run._capture_configuration = Mock()
    monkeypatch.setattr(lifecycle, 'BrowserDiagnostics', lambda *_: run._diagnostics)
    return run


def test_MI_035_lock_rejects_second_owner_without_reading_or_restoring_helpers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    run = bare_run(monkeypatch, tmp_path)
    path = project_lock(run.project, "browser")
    with path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        monkeypatch.setattr(lifecycle, "checked", lambda *_args, **_kwargs: pytest.fail("Rejected owner touched Docker"))
        with pytest.raises(RuntimeError, match="Another Scout browser run is active"):
            run.__enter__()
        run.close()
        assert run.lock is None and run._helper_state is None


@pytest.mark.parametrize("existing", ["browser", "scout"])
@pytest.mark.parametrize('restore_helpers', [True, False])
def test_MI_035_existing_resource_rejection_never_changes_helpers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, existing: str, restore_helpers: bool
) -> None:
    run = bare_run(monkeypatch, tmp_path)
    run.restore_helpers = restore_helpers
    calls = []

    def checked(command: list[str], **_kwargs: object) -> str:
        calls.append(command)
        if command[:3] == ["docker", "ps", "-aq"]:
            return "existing" if "label=com.docker.compose.service=" + existing in command else ""
        pytest.fail("Refusal changed helper state")

    monkeypatch.setattr(lifecycle, "checked", checked)
    with pytest.raises(RuntimeError, match="requires operator inspection"):
        run.__enter__()
    assert len(calls) == (1 if existing == "browser" else 2)


def test_MI_035_partial_helper_start_restores_state_before_unlock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    run = bare_run(monkeypatch, tmp_path)
    state = {"firewall": False, "proxy": True}
    events = []

    def info(service: str) -> JsonObject:
        return {"Id": service * 8, "State": {"Running": state[service]}}

    def checked(command: list[str], **_kwargs: object) -> str:
        if command[:3] == ["docker", "ps", "-aq"]:
            return ""
        if command[:3] == ["docker", "stop", "-t"]:
            service = "firewall" if command[-1] == "firewall" * 8 else "proxy"
            assert run.lock is not None
            events.append(service)
            state[service] = False
            return ""
        pytest.fail(str(command))

    def start() -> None:
        state["firewall"] = True
        raise RuntimeError("Partial helper startup failed")

    monkeypatch.setattr(lifecycle, "checked", checked)
    monkeypatch.setattr(run, "inspect_helper", info)
    monkeypatch.setattr(run, "start_helpers", start)
    with pytest.raises(RuntimeError, match="Partial helper startup failed"):
        run.__enter__()
    assert state == {"firewall": False, "proxy": True}
    assert events == ["firewall"] and run.lock is None


@pytest.mark.parametrize("running,exit_code,cleanup_failed,expected", [
    (False, 0, False, 0), (False, 1, False, 1), (True, 0, False, 1), (False, 0, True, 1),
])
def test_MI_035_attach_status_cannot_override_native_exit_or_cleanup(
    monkeypatch: pytest.MonkeyPatch, running: bool, exit_code: int, cleanup_failed: bool, expected: int
) -> None:
    browser = SimpleNamespace(project="test", run="owned", compose=["compose"],
        config={"scout_mission": {"research_seconds": 100, "finalization_seconds": 10}, "browser": {"mode": "headless"}, "scout_lifecycle": {"shutdown_timeout": 5}},
        scout_environment=dict, __enter__=lambda: None, close=lambda: None)
    monkeypatch.setattr(host, "BrowserRun", lambda *_args, **_kwargs: browser)
    monkeypatch.setattr(host, 'RecoveryServer', lambda _: SimpleNamespace(
        start=lambda: None, cancel=lambda: None, close=lambda: None, scout_options=list))
    owner = host.MissionRun(mission.MissionRequest("Research rice."))
    info = {"Id": "a" * 64, "State": {"Running": True, "ExitCode": 0}}
    state = iter([info, {"Id": "a" * 64, "State": {"Running": running, "ExitCode": exit_code}}, info])
    monkeypatch.setattr(owner, "_scout", lambda *_: next(state))
    monkeypatch.setattr(host.subprocess, "Popen", lambda *_args, **_kwargs: SimpleNamespace(
        stdin=io.StringIO(), communicate=Mock(), returncode=0, wait=lambda **_: 0))
    operations = []

    def checked(command: list[str], **_kwargs: object) -> str:
        operations.append(command)
        if cleanup_failed and command[:2] == ["docker", "rm"]:
            raise RuntimeError("Injected cleanup failure")
        return ""

    monkeypatch.setattr(host, "checked", checked)
    assert owner.run() == expected
    assert ["docker", "rm", "a" * 64] in operations


def test_MI_032_bootstrap_retains_explicit_native_bounds(
    native_plugin: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hermes_cli.runtime_provider
    import run_agent

    bootstrap = importlib.import_module("plugins.signal-scout.bootstrap")
    monkeypatch.setattr(hermes_cli.runtime_provider, "resolve_runtime_provider", lambda **_: {
        "provider": "openai-codex", "api_mode": "codex_responses",
        "base_url": "https://chatgpt.com/backend-api/codex", "api_key": "offline"})
    captured = {}

    class Agent:
        valid_tool_names = {"signal_scout"}
        model = bootstrap.MODEL

        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        def run_conversation(self, _text: str) -> JsonObject:
            return {"completed": True, "final_response": "Bootstrap ready.", "api_calls": 1,
                "messages": [{"role": "assistant", "tool_calls": [{"id": "status", "function": {
                    "name": "signal_scout", "arguments": '{"action":"status"}'}}]},
                    {"role": "tool", "tool_call_id": "status", "content": json.dumps(bootstrap.status())}]}

    monkeypatch.setattr(run_agent, "AIAgent", Agent)
    assert bootstrap.chat()["explanation"] == "Bootstrap ready."
    assert captured["run_budget_seconds"] == 90 and captured["max_iterations"] == 3
    assert captured["enabled_toolsets"] == ["signal_scout"] and captured["fallback_model"] == []


@pytest.mark.parametrize("fault,expected", [("create-error", 1), ("cancel", 130), ("cancel-browser", 130)])
def test_MI_035_creation_failure_and_deferred_cancel_clean_attempted_owner(
    monkeypatch: pytest.MonkeyPatch, fault: str, expected: int
) -> None:
    closed = []
    def enter() -> None:
        if fault == "cancel-browser":
            os.kill(os.getpid(), signal.SIGINT)

    browser = SimpleNamespace(project="test", run="owned", compose=["compose"],
        config={"scout_mission": {"research_seconds": 100, "finalization_seconds": 10}, "browser": {"mode": "headless"}, "scout_lifecycle": {"shutdown_timeout": 5}},
        scout_environment=dict, __enter__=enter, close=lambda: closed.append("browser"))
    monkeypatch.setattr(host, "BrowserRun", lambda *_args, **_kwargs: browser)
    monkeypatch.setattr(host, 'RecoveryServer', lambda _: SimpleNamespace(
        start=lambda: None, cancel=lambda: None, close=lambda: None, scout_options=list))
    owner = host.MissionRun(mission.MissionRequest("Research rice."))
    looked_up = []

    def scout() -> JsonObject | None:
        looked_up.append("lookup")
        return None if fault == "cancel-browser" else {"Id": "a" * 64, "State": {"Running": True, "ExitCode": 0}}

    monkeypatch.setattr(owner, "_scout", scout)
    monkeypatch.setattr(host.subprocess, "Popen", lambda *_args, **_kwargs: pytest.fail("Interrupted create reached attach"))
    operations = []

    def checked(command: list[str], **_kwargs: object) -> str:
        operations.append(command)
        if command[:2] == ["compose", "run"]:
            if fault == "create-error":
                raise RuntimeError("Fixture create-then-start failure")
            os.kill(os.getpid(), signal.SIGINT)
            assert not looked_up
        return ""

    monkeypatch.setattr(host, "checked", checked)
    previous = signal.getsignal(signal.SIGINT)
    assert owner.run() == expected
    assert signal.getsignal(signal.SIGINT) is previous
    assert looked_up == ["lookup"] and closed == ["browser"]
    if fault == "cancel-browser":
        assert operations == []
    else:
        assert ["docker", "stop", "-t", "5", "a" * 64] in operations
        assert ["docker", "rm", "a" * 64] in operations


def test_MI_035_browser_create_then_start_failure_removes_only_exact_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    run = bare_run(monkeypatch, tmp_path)
    state = {"firewall": False, "proxy": False}
    removed = []
    own, foreign = "a" * 64, "b" * 64

    def helper(service: str) -> JsonObject:
        return {"Id": service * 8, "State": {"Running": state[service]}}

    def start() -> None:
        state.update(firewall=True, proxy=True)

    def checked(command: list[str], **_kwargs: object) -> str:
        if command[:3] == ["docker", "ps", "-aq"]:
            return own if "label=" + lifecycle.RUN_LABEL + "=" + run.run in command else ""
        if command[:2] == ["docker", "inspect"]:
            assert command[-1] == own
            return json.dumps([{"Id": own, "Name": '/' + run.project + '-browser-active',
                "State": {"Running": False}, "Config": {"Labels": {
                "com.docker.compose.project": run.project, "com.docker.compose.service": "browser",
                lifecycle.RUN_LABEL: run.run}}}])
        if command[:len(run.compose) + 1] == run.compose + ["run"]:
            raise RuntimeError("Fixture browser created but start failed")
        if command[:2] == ["docker", "stop"]:
            assert run.lock is not None
            if command[-1] != own:
                service = "firewall" if command[-1] == "firewall" * 8 else "proxy"
                state[service] = False
            return ""
        if command[:2] == ["docker", "rm"]:
            removed.append(command[-1])
            return ""
        pytest.fail(str(command))

    monkeypatch.setattr(run, "inspect_helper", helper)
    monkeypatch.setattr(run, "start_helpers", start)
    monkeypatch.setattr(lifecycle, "checked", checked)
    with pytest.raises(RuntimeError, match="created but start failed"):
        run.__enter__()
    assert removed == [own] and foreign not in removed
    assert state == {"firewall": False, "proxy": False}
    assert run.container is None and run.lock is None


def test_MI_034_file_observer_failure_is_visible_and_stops_without_changing_actions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = yaml.safe_load((ROOT / "docker/signal-scout/config.yaml").read_text())
    stream = io.StringIO()
    (tmp_path / "proxy.log").write_text("prior run\n")
    repeated = threading.Event()

    class FailedRead:
        def __init__(self, file: TextIO) -> None:
            self.file = file
            self.attempts = 0

        def __getattr__(self, name: str) -> object:
            return getattr(self.file, name)

        def read(self) -> str:
            self.attempts += 1
            if self.attempts >= 2:
                repeated.set()
            raise OSError("Fixture log read failure")

    native_open = console_module.NetworkCursor._open

    def open_cursor(cursor: NetworkCursor, **kwargs: bool) -> None:
        native_open(cursor, **kwargs)
        if cursor.path.name == "proxy.log" and cursor.file is not None:
            monkeypatch.setattr(cursor, "file", FailedRead(cursor.file))

    monkeypatch.setattr(console_module.NetworkCursor, "_open", open_cursor)
    with console_module.MissionConsole(config, verbose=True, stream=stream, log_dir=tmp_path) as console:
        assert repeated.wait(timeout=3), "Actual follower never attempted failed reads"
        console.tool_complete("one", "browser_scout", {"action":"snapshot"}, {"status":"success"})
    assert "Scout browser result snapshot success." in stream.getvalue()
    assert stream.getvalue().count("Scout diagnostic observer failed.") == 1
    assert console.stopped.is_set() and not console.worker.is_alive()
    assert all(cursor.file is None for cursor in console.cursors)


def test_MI_033_model_action_and_result_progress_at_error_level() -> None:
    config = yaml.safe_load((ROOT / 'docker/signal-scout/config.yaml').read_text())
    config['logging']['level'] = 'ERROR'
    stream = io.StringIO()
    with console_module.MissionConsole(config, stream=stream) as console:
        console.step(1, None)
        console.tool_start('one', 'browser_scout', {'action':'navigate', 'activity':'Find public history'})
        console.tool_complete('one', 'browser_scout', {'action':'navigate'},
                              {'status':'rejected', 'reason':'Browser action is blocked.'})
        console.tool_complete('two', 'scout_report_blocker', {'operation': 'set', 'message': 'private'},
                              {'status': 'success'})
        console.tool_complete('three', 'scout_report_blocker', {'operation': 'clear'}, {'status': 'rejected'})
        console.tool_complete('four', 'scout_report_blocker', {}, {'status': 'private'})
    assert stream.getvalue() == ('Scout model working (step 1).\n'
        'Scout action proposed navigate. Activity "Find public history".\n'
        'Scout browser result navigate rejected. Browser action is blocked.\n'
        'Scout blocker result success.\n'
        'Scout blocker result rejected.\n'
        'Scout blocker result unavailable.\n')


@pytest.mark.parametrize("trial_deadline,remaining,expected", [(None, 2, 1), (2, 1, 124), (8, 2, 1)])
def test_MI_035_host_absolute_deadline_bounds_attach_and_calls_owned_cleanup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    trial_deadline: float | None, remaining: int, expected: int,
) -> None:
    events = []
    browser = SimpleNamespace(project='test', run='owned', compose=['compose'],
        config={'scout_mission': {'research_seconds': 2, 'finalization_seconds': 1},
                'browser': {'mode': 'headless'}}, scout_environment=dict, __enter__=lambda: None)
    clock = SimpleNamespace(monotonic=lambda: 0, time=lambda: 100)

    def prepare(*args: object, **kwargs: object) -> SimpleNamespace:
        clock.monotonic = lambda: 1
        return browser

    monkeypatch.setattr(host, 'BrowserRun', prepare)
    monkeypatch.setattr(host, 'RecoveryServer', lambda _: SimpleNamespace(start=lambda: None, scout_options=list))
    monkeypatch.setattr(host, 'checked', lambda *_args, **_kwargs: '')
    monkeypatch.setattr(host, 'time', clock)

    def communicate(input: str, timeout: float) -> None:
        events.append(('expires_at', json.loads(input)['discord']['expires_at']))
        events.append(('timeout', timeout))
        raise subprocess.TimeoutExpired('docker attach', timeout)

    monkeypatch.setattr(host.subprocess, 'Popen', lambda *_args, **_kwargs: SimpleNamespace(
        stdin=io.StringIO(), communicate=communicate))
    owner = host.MissionRun(mission.MissionRequest('Research fixture.'))
    monkeypatch.setattr(owner, '_scout', lambda *_: {'Id': 'a' * 64, 'State': {'Running': True}})
    monkeypatch.setattr(owner, 'close', lambda: events.append(('cleanup', owner.name)))
    discord = host.DiscordSettings("offline", "123")
    assert owner.run(discord=discord, trial_deadline=trial_deadline) == expected
    assert events == [('expires_at', 100 + remaining), ('timeout', remaining),
                      ('cleanup', 'test-mission-owned')]
    if expected == 1:
        assert 'Research incomplete. Absolute mission deadline reached.' in capsys.readouterr().out


@pytest.mark.parametrize("trial_deadline,expected", [(None, 1), (2, 124), (3, 124), (3.5, 1)])
@pytest.mark.parametrize("expiry", ["browser", "recovery", "scout", "lookup", "inspect", "attach"])
def test_IM_003_expiry_during_creation_cancels_before_more_work(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], expiry: str,
    trial_deadline: float | None, expected: int,
) -> None:
    """MI_035"""
    created = []
    browser = SimpleNamespace(project="worker", run="owned", compose=["compose"],
        config={"scout_mission": {"research_seconds": 2, "finalization_seconds": 1},
                "browser": {"mode": "headless"}, "scout_lifecycle": {"shutdown_timeout": 1}},
        __enter__=lambda: created.append("browser"), scout_environment=dict, close=Mock())
    monkeypatch.setattr(host, "time", SimpleNamespace(monotonic=lambda: 4 if expiry in created else 0))
    monkeypatch.setattr(host, "BrowserRun", lambda *_args, **_kwargs: browser)
    recovery = SimpleNamespace(start=lambda: created.append("recovery"), scout_options=list, cancel=Mock(), close=Mock())
    monkeypatch.setattr(host, "RecoveryServer", lambda _: recovery)
    owner = host.MissionRun(host.MissionRequest("Research fixture."))
    identifier = "a" * 64
    cleanup = []

    def attach(*args: object, **kwargs: object) -> SimpleNamespace:
        created.append("attach")
        return SimpleNamespace(stdin=io.StringIO(), communicate=lambda **_: pytest.fail("Expired mission sent input"),
                               wait=lambda **_: 0)

    def checked(command: list[str], timeout: float = host.DOCKER_COMMAND_TIMEOUT) -> str:
        if command[:2] == ["compose", "run"]:
            if expiry == "scout" and timeout < 4:
                raise subprocess.TimeoutExpired(command, timeout)
            created.append("scout")
        elif command[1] in ("ps", "inspect"):
            if "scout" not in created:
                return ""
            if not recovery.cancel.called:
                assert timeout == (2 if trial_deadline == 2 else 3)
                created.append("lookup" if command[1] == "ps" else "inspect")
            if command[1] == "ps":
                return identifier
            return json.dumps([{"Id": identifier, "Name": "/" + owner.name, "State": {"Running": True},
                                "Config": {"Labels": {"com.docker.compose.project": "worker",
                                                      "com.docker.compose.service": "scout",
                                                      "io.signal-scout.mission-run": "owned"}}}])
        else:
            cleanup.append(command)
        return ""

    monkeypatch.setattr(host.subprocess, "Popen", attach)
    monkeypatch.setattr(host, "checked", checked)
    assert owner.run(trial_deadline=trial_deadline) == expected
    stages = ["browser", "recovery", "scout", "lookup", "inspect", "attach"]
    assert created == stages[:stages.index(expiry) + 1]
    assert cleanup == ([["docker", "stop", "-t", "1", identifier], ["docker", "rm", identifier]]
                       if "scout" in created else [])
    browser.close.assert_called_once_with()
    output = capsys.readouterr()
    if expected == 1:
        assert "Absolute mission deadline reached." in output.out
    else:
        assert "Scout trial deadline reached." in output.err


@pytest.mark.platforms("posix")
def test_MI_035_host_attach_stalled_input_expires_and_reaps_child(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    browser = SimpleNamespace(project="worker", run="owned", compose=["compose"],
        config={"scout_mission": {"research_seconds": 1, "finalization_seconds": 1},
                "browser": {"mode": "headless"}, "scout_lifecycle": {"shutdown_timeout": 1}},
        __enter__=Mock(), scout_environment=dict, close=Mock())
    monkeypatch.setattr(host, "BrowserRun", lambda *args, **kwargs: browser)
    monkeypatch.setattr(host, "RecoveryServer", lambda _: SimpleNamespace(
        start=Mock(), scout_options=list, cancel=Mock(), close=Mock()))
    owner = host.MissionRun(host.MissionRequest("雪" * 400_000))
    identifier = "a" * 64
    monkeypatch.setattr(owner, "_scout", lambda *_: {"Id": identifier, "State": {"Running": True}})
    cleanup = []
    with subprocess.Popen(
        [sys.executable, "-I", "-c", "import threading; threading.Event().wait(8)"],
        stdin=subprocess.PIPE, text=True, start_new_session=True,
    ) as child:
        def checked(command: list[str], **kwargs: object) -> str:
            if command[0] == "docker":
                cleanup.append(command)
                if command[1] == "stop":
                    child.terminate()
            return ""

        monkeypatch.setattr(host, "checked", checked)
        monkeypatch.setattr(host.subprocess, "Popen", lambda *args, **kwargs: child)
        assert owner.run() == 1
        assert child.returncode == -signal.SIGTERM
        assert child.stdin is not None and child.stdin.closed
    assert "Absolute mission deadline reached." in capsys.readouterr().out
    assert cleanup == [["docker", "stop", "-t", "1", identifier], ["docker", "rm", identifier]]
    browser.close.assert_called_once_with()


def test_MI_032_MI_035_host_reads_only_captured_configuration_after_browser_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class CapturedBrowser:
        project, run, compose = 'test', 'owned', ['compose']
        def __enter__(self) -> None:
            self.config = {'scout_mission': {'research_seconds': 3, 'finalization_seconds': 1},
                           'browser': {'mode': 'headless'}}
        def scout_environment(self) -> dict[str, str]:
            return {}
    browser = CapturedBrowser()
    monkeypatch.setattr(host, 'BrowserRun', lambda *_args, **_kwargs: browser)
    monkeypatch.setattr(host, 'RecoveryServer', lambda _: SimpleNamespace(start=lambda: None, scout_options=list))
    monkeypatch.setattr(host, 'checked', lambda *_args, **_kwargs: '')
    monkeypatch.setattr(host.subprocess, 'Popen', lambda *_args, **_kwargs: SimpleNamespace(
        stdin=io.StringIO(), communicate=Mock(), returncode=0))
    owner = host.MissionRun(mission.MissionRequest('Research fixture.'))
    states = iter([True, False])
    monkeypatch.setattr(owner, '_scout', lambda *_: {'Id': 'a' * 64, 'State': {'Running': next(states), 'ExitCode': 0}})
    closed = []
    monkeypatch.setattr(owner, 'close', lambda: closed.append(owner.name))
    assert owner.run() == 0
    assert closed == ['test-mission-owned']
