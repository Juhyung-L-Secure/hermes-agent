from __future__ import annotations

import json
import logging
import signal
import time
from base64 import b64encode
from collections.abc import Iterator, Sequence
from copy import deepcopy
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any, NotRequired, TypeAlias, TypedDict, Unpack

import httpx
import yaml

if TYPE_CHECKING:
    from httpx._client import UseClientDefault
    from httpx._types import AuthTypes
    from scout_runtime.browser._cdp import _NavigationOutcome
    from scout_runtime.browser.session import BrowserSession
    from scout_runtime.hermes import Message
    from scout_runtime.model_requests import _Attempt
    from scout_runtime.review_evidence import EvidenceRecord


JsonObject: TypeAlias = dict[str, Any]


class CodexRequest(TypedDict):
    model: str
    input: list[Message]
    instructions: NotRequired[str]
    tools: NotRequired[list[JsonObject]]


class _ReviewCase(TypedDict):
    goal: str
    evidence: list[EvidenceRecord]


class SendOptions(TypedDict, total=False):
    stream: bool
    auth: AuthTypes | UseClientDefault | None
    follow_redirects: bool | UseClientDefault

_native_send = httpx.Client.send
_main_calls = 0
_scenario = None
_retry_body = None
_attempt_awaiting_reconnect = None
_REVISED = 'Inspect the source button and report its label.'
_steered = Event()
_REPORT_TASKS = [
    {'id': 'sources', 'content': 'Find sources.', 'status': 'completed'},
    {'id': 'read', 'content': 'Read a source.', 'status': 'in_progress'},
    {'id': 'compare', 'content': 'Compare explanations.', 'status': 'pending'},
    {'id': 'archive', 'content': 'Consult the archive.', 'status': 'cancelled'},
]


class BrokenStream(httpx.SyncByteStream):
    def __init__(self, request: httpx.Request) -> None:
        self.request = request

    def __iter__(self) -> Iterator[bytes]:
        yield b'data: {"type":"response.created","response":{"id":"broken-fixture"}}\n\n'
        raise httpx.ReadError("[Errno 32] Broken pipe", request=self.request)


def _broken(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=BrokenStream(request), request=request)


def _current_attempt() -> _Attempt:
    from hermes_cli.plugins import get_plugin_manager
    plugin = get_plugin_manager()._plugins['signal-scout'].module
    assert plugin is not None
    guard = plugin.model_requests
    attempt = guard._request_attempt.get()
    assert attempt is not None and attempt.binding.max_attempts == 6
    return attempt


def _prompt_and_input(body: CodexRequest) -> tuple[str, list[Message]]:
    from agent.codex_responses_adapter import extract_developer_prompt

    items = body['input']
    prompt = extract_developer_prompt(items)
    if prompt is None:
        prompt = body.get('instructions')
    else:
        items = items[1:]
    assert isinstance(prompt, str) and prompt.strip()
    return prompt, items


def _review_case(body: CodexRequest) -> _ReviewCase:
    _, items = _prompt_and_input(body)
    item, = items
    parts = item['content']
    assert isinstance(parts, list)
    part, = parts
    assert item['role'] == 'user' and part['type'] == 'input_text'
    return json.loads(part['text'])


def _reply(request: httpx.Request, body: CodexRequest, items: Sequence[JsonObject]) -> httpx.Response:
    final = {"id": "cli-fixture", "model": body["model"], "status": "completed", "output": items,
             "usage": {"input_tokens": 10, "output_tokens": 4, "total_tokens": 14}}
    events = [{"type": "response.output_item.done", "output_index": index, "item": item}
              for index, item in enumerate(items)]
    events.append({"type": "response.completed", "response": final})
    data = "".join("data: " + json.dumps(item) + "\n\n" for item in events)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=data, request=request)


def _message(text: str) -> JsonObject:
    return {"type": "message", "id": "fixture-answer", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


def _function_call(name: str, call_id: str, args: JsonObject) -> dict[str, str]:
    return {"type": "function_call", "id": "item-" + call_id, "call_id": call_id,
            "name": name, "arguments": json.dumps(args),
            "status": "completed"}


def _tool(action: str, args: dict[str, str], activity: str) -> dict[str, str]:
    return _function_call("browser_scout", "call-" + action, {"action": action, "args": args, "activity": activity})


def _output_text(body: CodexRequest, call_id: str | None = None) -> str:
    outputs = [item for item in body["input"] if item.get("type") == "function_call_output"
               and (call_id is None or item.get("call_id") == call_id)]
    assert outputs, f"Native result missing from next inference for {call_id}"
    output = outputs[-1]["output"]
    if isinstance(output, list):
        return output[0]["text"]
    native, *_ = output.split('\n\n<untrusted_tool_result source="browser_scout">\n', 1)
    return native


def _result(body: CodexRequest, call_id: str | None = None) -> JsonObject:
    output = _output_text(body, call_id)
    assert output.startswith('<untrusted_tool_result source="browser_scout">\n')
    return json.loads(output.split("\n\n", 1)[1].rsplit("\n</untrusted_tool_result>", 1)[0])


def _inspect_source(result: JsonObject) -> dict[str, str]:
    snapshot = result["data"]["snapshot"]
    matches = [row for row in snapshot.splitlines() if '"Inspect source"' in row and "[@s" in row]
    assert len(matches) == 1
    reference = matches[0].rsplit("[", 1)[1][:-1]
    return _tool("click", {"ref": reference}, "Inspect controlled source control")


def _control(request: httpx.Request, body: CodexRequest) -> httpx.Response:
    if _main_calls == 2:
        assert _result(body)['status'] == 'success'
        # Let the operator read the board before the offline model finishes its next response.
        agent = _current_attempt().binding.agent
        steer = agent.steer

        def observe_change(text: str, *, ticket: int) -> bool:
            accepted = steer(text, ticket=ticket)
            _steered.set()
            return accepted

        setattr(agent, "steer", observe_change)
        return _reply(request, body, [_function_call('todo_list', 'task-write', {'todos': _REPORT_TASKS})])
    if _main_calls == 3:
        assert json.loads(_output_text(body, 'task-write'))['todos'] == _REPORT_TASKS
        assert _steered.wait(30), 'No goal change received during research'
        return _reply(request, body, [_function_call('todo_list', 'task-read', {})])
    if _main_calls == 4:
        assert any(item.get('role') == 'user' and _REVISED in json.dumps(item) for item in body['input'])
        assert json.loads(_output_text(body, 'task-read'))['todos'] == _REPORT_TASKS
        return _reply(request, body, [_inspect_source(_result(body, 'call-navigate'))])
    if _main_calls == 5:
        assert _result(body)['status'] == 'success'
        return _reply(request, body, [_function_call('todo_list', 'task-clear', {'todos': []})])
    assert _main_calls == 6 and json.loads(_output_text(body, 'task-clear'))['todos'] == []
    return _reply(request, body, [_message('The button says Inspect source.')])


def _send(self: httpx.Client, request: httpx.Request, **kwargs: Unpack[SendOptions]) -> httpx.Response:
    global _attempt_awaiting_reconnect
    global _main_calls, _scenario, _retry_body
    if request.url.host == "discord.com":
        post = {
            "method": request.method, "url": str(request.url),
            "authorized": request.headers.get("Authorization") == "Bot offline-discord-fixture",
            "content_type": request.headers["Content-Type"], "body": b64encode(request.read()).decode(),
        }
        with Path("/var/lib/scout/discord.jsonl").open("a") as stream:
            stream.write(json.dumps(post) + "\n")
        if post["content_type"].startswith("application/json") or request.url.path == "/api/v10/channels/403/messages":
            return httpx.Response(403, json={"message": "private fixture rejection"}, request=request)
        return httpx.Response(200, json={"id": "123"}, request=request)
    if request.url.host != "chatgpt.com" or request.url.path != "/backend-api/codex/responses":
        if request.url.host in {"127.0.0.1", "localhost"}:
            return _native_send(self, request, **kwargs)
        raise AssertionError("Unexpected external HTTP request in offline CLI fixture")
    assert b"offline-discord-fixture" not in request.content
    body: CodexRequest = json.loads(request.content)
    if _attempt_awaiting_reconnect is not None:
        assert _current_attempt() is _attempt_awaiting_reconnect and body == _retry_body
        _attempt_awaiting_reconnect = None
        return _broken(request)
    if not body.get('tools'):
        case = _review_case(body)
        assert _scenario is not None
        assert case['goal'] == (_REVISED if _scenario == 'control' else 'CLI fixture ' + _scenario)
        if _scenario == 'blocked':
            record = next(row for row in case['evidence'] if row['action'] == 'navigate')
            assert record['status'] == 'rejected' and not record['execution_started']
            decision = {'verdict': 'partial', 'gap': case['goal'], 'blocker': 'permission'}
        else:
            record = next(row for row in case['evidence'] if 'Inspect source' in row['observed'])
            assert record['status'] == 'success'
            decision = {'verdict': 'complete', 'support': [{'id': record['id'], 'quote': 'Inspect source'}]}
        return _reply(request, body, [_message(json.dumps(decision))])
    _main_calls += 1
    names = {item["name"] for item in body["tools"]}
    assert names == {"browser_scout", "scout_report_blocker", "todo_list", "skills_list", "skill_view"}, names
    if _main_calls == 1:
        assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0), "Research inherited a process alarm"
        prompt, items = _prompt_and_input(body)
        index = prompt.partition("<available_skills>")[2].partition("</available_skills>")[0]
        plugin_root = Path("/opt/hermes/plugins/signal-scout")
        assert (plugin_root / "ROLE.md").read_text(encoding="utf-8-sig").strip() in prompt
        assert "signal-scout:browser-research: " in index
        for path in (plugin_root / "skills").glob("*/SKILL.md"):
            _, header, _ = path.read_text().split("---", 2)
            description = yaml.safe_load(header)["description"]
            assert f"signal-scout:{path.parent.name}: {description}" in index
        initial = json.dumps(items, ensure_ascii=False)
        for scenario in ("success", "exhaust", "fatal", "interrupted", "blocked", "cancel", "headed",
                         "startupfail", "budgetsuccess", "budgetexhaust", "reporting", "control"):
            if "CLI fixture " + scenario in initial:
                _scenario = scenario
                break
        assert _scenario is not None
        if _scenario in {'exhaust', 'budgetsuccess', 'budgetexhaust'}:
            import agent.retry_utils
            setattr(agent.retry_utils, 'jittered_backoff', lambda *_args, **_kwargs: 0)
        if _scenario == "startupfail":
            return httpx.Response(401, json={"error": {"message": "Offline fixture authentication failure", "type": "invalid_request_error"}}, request=request)
        logger = logging.getLogger("tools.cli_fixture")
        logger.debug("fixture-debug-must-stay-hidden")
        detail = "fixture native multiline detail " + "glpat-" + "Zx9AbCdEfGhIjKlMnOpQ"
        try:
            raise ValueError(detail)
        except ValueError:
            logger.exception("fixture native diagnostic")
        if _scenario in {"cancel", "headed"}:
            time.sleep(90)
        if _scenario in {"fatal", "interrupted"}:
            import importlib
            evidence = importlib.import_module('plugins.signal-scout.scout_runtime.browser.session')
            native = evidence.BrowserSession._command
            def command(
                self: BrowserSession, method: str, params: JsonObject | None = None, session: str | None = None,
                **kwargs: object,
            ) -> JsonObject | _NavigationOutcome:
                if method == 'Page.navigate':
                    raise evidence.OwnershipFailure('Controlled permanent browser ownership failure.')
                return native(self, method, params, session, **kwargs)
            evidence.BrowserSession._command = command
        if _scenario == "blocked":
            from hermes_cli.plugins import get_plugin_manager
            plugin = get_plugin_manager()._plugins['signal-scout'].module
            assert plugin is not None
            adapter = plugin.browser_tools
            adapter._binding.session._permissions['navigate'] = 'blocked'
        return _reply(request, body, [_tool("navigate", {"url": "http://public.test/cli-mission"}, "Read controlled research source")])
    if _scenario == 'control':
        return _control(request, body)
    if _scenario == 'reporting':
        if _main_calls == 2:
            assert _result(body)['status'] == 'success'
            return _reply(request, body, [
                _function_call('scout_report_blocker', 'blocker-set', {
                    'operation': 'set', 'key': 'editor-login', 'message': 'Editor login required.'}),
                _function_call('todo_list', 'task-write', {'todos': _REPORT_TASKS}),
            ])
        if _main_calls == 3:
            assert json.loads(_output_text(body, 'blocker-set'))['status'] == 'success'
            assert json.loads(_output_text(body, 'task-write'))['todos'] == _REPORT_TASKS
            from hermes_cli.plugins import get_plugin_manager
            plugin = get_plugin_manager()._plugins['signal-scout'].module
            assert plugin is not None
            reports = plugin.reporting._binding
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                saved = sorted((reports.directory / 'periodic').glob('*.json'))
                if len(saved) >= 2 and json.loads(saved[-1].read_text())['tasks'] == _REPORT_TASKS:
                    break
                time.sleep(0.1)
            else:
                raise AssertionError('No saved dashboard with the active task list')
            return _reply(request, body, [
                _function_call('scout_report_blocker', 'blocker-clear', {'operation': 'clear', 'key': 'editor-login'}),
                _function_call('todo_list', 'task-read', {}),
            ])
        if _main_calls == 4:
            assert json.loads(_output_text(body, 'blocker-clear'))['status'] == 'success'
            assert json.loads(_output_text(body, 'task-read'))['todos'] == _REPORT_TASKS
            return _reply(request, body, [_function_call('todo_list', 'task-clear', {'todos': []})])
        assert _main_calls == 5 and json.loads(_output_text(body, 'task-clear'))['todos'] == []
        return _reply(request, body, [_message('Controlled rice findings. Irrigation and cultivation supported staple use.')])
    latest = _result(body)
    if _scenario in {'fatal', 'interrupted'}:
        assert latest['status'] == 'incomplete'
        assert latest['data']['triage']['mission'] == 'report_only'
        if _scenario == 'interrupted':
            assert _main_calls == 2
            return _reply(request, body, [_tool('snapshot', {}, 'Inspect the source again')])
        return _reply(request, body, [_message('Controlled incomplete report. Browser control is blocked.')])
    if _scenario == "blocked":
        assert latest["status"] == "rejected" and latest["execution_started"] is False
        return _reply(request, body, [_message("Controlled blocked action preserved healthy conversation.")])
    assert latest["status"] == "success"
    if _main_calls == 2:
        return _reply(request, body, [_inspect_source(latest)])
    if _scenario in {'exhaust', 'budgetsuccess', 'budgetexhaust'}:
        attempt = _current_attempt()
        assert attempt.number == _main_calls - 2
        if _main_calls == 3:
            _retry_body = deepcopy(body)
        assert body == _retry_body, 'Native retry changed completed browser history'
        logging.getLogger('tools.cli_fixture').info('fixture application_attempt=%s total=%s',
                                                   attempt.number, attempt.binding.max_attempts)
        assert attempt.number <= 6, 'Seventh application attempt escaped mission guard'
        if _scenario.startswith('budget') and _main_calls == 3:
            return _reply(request, body, [])
        if _scenario == 'budgetsuccess' and attempt.number == 6:
            return _reply(request, body, [_message('Controlled sixth native attempt succeeded.')])
        _attempt_awaiting_reconnect = attempt
        return _broken(request)
    outputs = [item for item in body["input"] if item.get("type") == "function_call_output"]
    assert len(outputs) == (3 if _main_calls == 5 else 2)
    if _main_calls == 3:
        _retry_body = deepcopy(body)
        _attempt_awaiting_reconnect = _current_attempt()
        return _broken(request)
    if _main_calls == 5:
        assert _scenario == "success"
        return _reply(request, body, [_message("Controlled research complete. One navigation and one click retained across native retry.")])
    assert _main_calls == 4 and body == _retry_body, "Native retry changed completed history"
    return _reply(request, body, [_tool("snapshot", {}, "Observe research result after native retry")])


httpx.Client.send = _send
