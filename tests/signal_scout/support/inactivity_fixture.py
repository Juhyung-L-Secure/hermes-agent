from copy import deepcopy
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import json
import os
from pathlib import Path
import threading
import time

import httpx

_native_send = httpx.Client.send
from inference_helpers import _message, _reply, _result, _tool


@dataclass(frozen=True)
class ReplayStep:
    name: str
    delay: float
    expected: str
    action: str
    args: dict


MAIN = (
    ReplayStep("first-search", 2.8, "initial", "navigate", {"url": "http://public.test/inactivity-replay/slow"}),
    ReplayStep("alternate-search", 2.6, "incomplete", "navigate", {"url": "http://public.test/inactivity-replay/alternate"}),
    ReplayStep("stalled-third-call", 101.0, "success", "scroll", {"direction": "down"}),
    ReplayStep("native-retry", 2.8, "same-history", "scroll", {"direction": "down"}),
    ReplayStep("final-source", 7.0, "success", "navigate", {"url": "http://public.test/inactivity-replay/final"}),
    ReplayStep("final-answer", 0, "success", "answer", {}),
)
_began = time.monotonic()
_lock = threading.Lock()
_main_calls = 0
_retry_body = None
_browser = None
_installed = False


def observe(event, **fields):
    record = {"event": event, "elapsed": round(time.monotonic() - _began, 3),
              "thread": threading.current_thread().name, **fields}
    try:
        os.write(2, ("SCOUT_REPLAY " + json.dumps(record, sort_keys=True) + "\n").encode())
    except OSError:
        pass


def _state(native=None):
    from browser.supervisor import SUPERVISOR_REGISTRY
    from hermes_cli.config import DEFAULT_CONFIG

    if native is None and _browser is not None:
        native = _browser._native
    directory = None if native is None else native.directory
    supervisor = None if _browser is None else SUPERVISOR_REGISTRY.get(_browser.task)
    thread = getattr(supervisor, "_thread", None)
    daemons = []
    for path in Path('/proc').iterdir():
        if not path.name.isdigit():
            continue
        try:
            command = (path / 'cmdline').read_bytes().split(b'\0')
            if command[0] == b'/usr/local/bin/agent-browser':
                setting = next((part.split(b'=', 1)[1].decode() for part in
                    (path / 'environ').read_bytes().split(b'\0')
                    if part.startswith(b'AGENT_BROWSER_IDLE_TIMEOUT_MS=')), None)
                daemons.append({"pid": int(path.name), "idle_timeout_ms": setting,
                                "argument_count": len([part for part in command if part])})
        except (OSError, ProcessLookupError):
            pass
    return {"native_present": directory is not None,
            "native_age": None if directory is None else round(time.time() - directory.stat().st_mtime, 3),
            "inactivity_timeout": DEFAULT_CONFIG['browser']['inactivity_timeout'],
            "supervisor_present": supervisor is not None,
            "supervisor_active": supervisor is not None and supervisor.snapshot().active,
            "supervisor_thread_alive": bool(thread and thread.is_alive()),
            "browser_ready": None if _browser is None else _browser.ready,
            "browser_failed": None if _browser is None else _browser.failed,
            "native_daemons": daemons}


def state(native=None):
    try:
        return _state(native)
    except Exception as error:
        return {"observer_error": type(error).__name__}


def stalled_response(client, request, body, step, kwargs):
    item = _tool(step.action, step.args, step.name)
    item['id'], item['call_id'] = 'item-' + step.name, 'call-' + step.name
    payload = _reply(request, body, [item]).content

    class DelayedResponse(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            observe('loopback-request-received', delay=step.delay)
            time.sleep(step.delay)
            try:
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                observe('loopback-delayed-response', outcome='written')
            except OSError as error:
                observe('loopback-delayed-response', outcome=type(error).__name__)

    server = ThreadingHTTPServer(('127.0.0.1', 0), DelayedResponse)
    server.daemon_threads = True
    worker = threading.Thread(target=server.serve_forever, daemon=True, name='replay-inference-server')
    worker.start()
    local = httpx.Request('POST', 'http://127.0.0.1:' + str(server.server_port) + '/stall',
                         content=request.content, extensions=request.extensions)
    observe('loopback-stall-start', **state())
    try:
        return _native_send(client, local, **kwargs)
    except Exception as error:
        observe('loopback-native-abort', exception=type(error).__name__, **state())
        raise
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)
        observe('loopback-listener-released', worker_alive=worker.is_alive())


def install_observers():
    global _installed
    if _installed:
        return
    _installed = True
    native_class = importlib.import_module('plugins.signal-scout.scout_runtime.browser.generation').NativeBrowser
    gate_class = importlib.import_module('plugins.signal-scout.scout_runtime.browser.session').BrowserSession
    cdp_class = importlib.import_module('plugins.signal-scout.scout_runtime.browser._cdp')._CDP
    cleanup = native_class.close
    native_request = gate_class.request
    exchange = cdp_class.command
    observed_effect = cdp_class.observe

    def record_cleanup(self):
        observe("native-cleanup-start", **state(self))
        try:
            return cleanup(self)
        finally:
            observe("native-cleanup-end", **state(self))

    def record_request(self, proposal, *, call_id='', on_terminal=None):
        global _browser
        _browser = self._browser
        action = proposal.get('action')
        observe("dispatch-start", action=action, terminal=self._terminal, **state())
        result = native_request(self, proposal, call_id=call_id, on_terminal=on_terminal)
        observe("dispatch-end", action=action, status=result['status'],
                execution_started=result['execution_started'], terminal=self._terminal, **state())
        return result

    def record_exchange(self, method, params=None, session=None, **kwargs):
        selected = method in {'Page.navigate', 'Input.dispatchMouseEvent'}
        if selected:
            observe("cdp-start", method=method, timeout=self.timeout,
                    connection=id(self.connection), **state())
        try:
            result = exchange(self, method, params, session, **kwargs)
        except Exception as error:
            try:
                observe("cdp-error", method=method, exception=type(error).__name__,
                        connection=id(self.connection), **state())
                deadline = time.monotonic() + 10
                while not Path('/tmp/scout-replay-error-release').exists() and time.monotonic() < deadline:
                    time.sleep(0.1)
            except Exception:
                pass
            raise
        if selected:
            observe("cdp-end", method=method, outcome=getattr(result, 'value', 'response'),
                    connection=id(self.connection), **state())
        return result

    native_class.close = record_cleanup
    gate_class.request = record_request
    def record_observation(self, *args, **kwargs):
        self.observation_timeout = 60
        observe("document-observation-start", explicit=kwargs.get("explicit", False),
                connection=id(self.connection), **state())
        result = observed_effect(self, *args, **kwargs)
        observe("document-observed", outcome=result.outcome.value, explicit=kwargs.get("explicit", False),
                connection=id(self.connection), **state())
        return result

    cdp_class.command = record_exchange
    cdp_class.observe = record_observation
    observe("observer-ready", **state())


def send(self, request, **kwargs):
    global _main_calls, _retry_body
    if request.url.host != 'chatgpt.com' or request.url.path != '/backend-api/codex/responses':
        if request.url.host in {'127.0.0.1', 'localhost'}:
            return _native_send(self, request, **kwargs)
        raise AssertionError('Unexpected external HTTP request in offline inactivity fixture')
    install_observers()
    body = json.loads(request.content)
    if not body.get('tools'):
        item, = body['input']
        part, = item['content']
        assert item['role'] == 'user' and part['type'] == 'input_text'
        case = json.loads(part['text'])
        final = next(row for row in case['evidence'] if row.get('call_id') == 'call-final-source')
        decision = {'verdict': 'complete', 'support': [{'id': final['id'], 'quote': 'Observed final source'}]}
        return _reply(request, body, [_message(json.dumps(decision))])
    with _lock:
        assert {tool['name'] for tool in body['tools']} == {
            'browser_scout', 'scout_report_blocker', 'todo_list', 'skills_list', 'skill_view'}
        step = MAIN[_main_calls]
        _main_calls += 1
    observe('response-start', step=step.name, delay=step.delay, expected=step.expected, **state())
    if step.expected == 'initial':
        assert 'CLI inactivity replay' in json.dumps(body['input'])
    elif step.expected == 'same-history':
        assert body == _retry_body, 'Native retry changed completed browser history'
    else:
        latest = _result(body)
        observe('native-tool-result', step=step.name, status=latest['status'],
                execution_started=latest['execution_started'])
        assert latest['status'] == step.expected, (step.name, latest['status'])
    if step.name == 'stalled-third-call':
        _retry_body = deepcopy(body)
        return stalled_response(self, request, body, step, kwargs)
    time.sleep(step.delay)
    observe('response-return', step=step.name, **state())
    if step.action == 'answer':
        observe('before-final-response', **state())
        deadline = time.monotonic() + 20
        while not Path('/tmp/scout-replay-release').exists():
            assert time.monotonic() < deadline, 'Host did not capture state before CLI teardown'
            time.sleep(0.1)
        return _reply(request, body, [_message('Controlled inactivity replay completed.')])
    item = _tool(step.action, step.args, step.name)
    item['id'] = 'item-' + step.name
    item['call_id'] = 'call-' + step.name
    return _reply(request, body, [item])


httpx.Client.send = send
