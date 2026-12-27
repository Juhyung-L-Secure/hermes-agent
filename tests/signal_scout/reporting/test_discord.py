from __future__ import annotations

import importlib
import io
import json
import subprocess
import sys
import threading
import time
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
from subprocess import Popen
from types import SimpleNamespace
from typing import TYPE_CHECKING, Unpack
from unittest.mock import Mock

import httpx
import mission_run as host
import pytest
import yaml

if TYPE_CHECKING:
    from scout_runtime.mission import MissionRequest

    from tests.signal_scout.support.model import JsonObject
    from tests.signal_scout.support.stack import PipeOptions

reporting = importlib.import_module('plugins.signal-scout.reporting')
discord = importlib.import_module('plugins.signal-scout.reporting.discord')
runner = importlib.import_module('plugins.signal-scout.missions.__main__')
TOKEN = 'synthetic.private.value'
CHANNEL = '12345678'
TEXT = '@everyone <@123> https://example.invalid/ MEDIA:/etc/passwd\n\n농업 🌱\n'


def test_RP_040_local_settings_never_expand_or_inherit_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env, config = tmp_path / '.env.local', tmp_path / 'config.yaml'
    monkeypatch.setenv('DISCORD_BOT_TOKEN', 'ambient')
    config.write_text(yaml.safe_dump({'platforms': {'discord': {'home_channel': {'chat_id': CHANNEL}}}}))
    env.write_text('OTHER=value')
    assert host.discord_settings(env, config) is None
    env.write_text('DISCORD_BOT_TOKEN=${DISCORD_BOT_TOKEN}')
    settings = host.discord_settings(env, config)
    assert settings is not None and settings.destination(123) is None
    env.write_text('DISCORD_BOT_TOKEN=' + TOKEN)
    settings = host.discord_settings(env, config)
    assert settings is not None
    destination = settings.destination(123)
    assert destination is not None
    assert (destination.token, destination.channel) == (TOKEN, CHANNEL)
    assert TOKEN not in repr(settings) + repr(destination)
    for value in (None, 123, True, '0', '-1', '１２', '1/../../webhooks'):
        config.write_text(yaml.safe_dump({'platforms': {'discord': {'home_channel': {'chat_id': value}}}}))
        settings = host.discord_settings(env, config)
        assert settings is not None and settings.destination(123) is None
    config.write_text('[' + TOKEN)
    assert host.discord_settings(env, config) is None
    messages = capsys.readouterr().err
    assert 'Scout Discord' in messages and TOKEN not in messages and 'ambient' not in messages


def test_RP_040_only_regular_settings_files_need_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env, config = tmp_path / '.env.local', tmp_path / 'config.yaml'
    monkeypatch.setitem(sys.modules, 'dotenv', None)
    assert host.discord_settings(env, config) is None
    env.write_text('DISCORD_BOT_TOKEN=' + TOKEN)
    assert host.discord_settings(env, tmp_path) is None
    config.write_text('{}')
    assert host.discord_settings(tmp_path, config) is None
    assert capsys.readouterr().err == ''
    assert host.discord_settings(env, config) is None
    message = capsys.readouterr().err
    assert 'python-dotenv' in message and TOKEN not in message


@pytest.mark.parametrize('options,enabled', [
    ([], True), (['--config', 'file'], True), (['--environment', 'ours'], True),
    (['--environment', 'foreign'], False), (['--no-discord'], False),
    (['--compose-file', 'override'], False),
])
def test_RP_040_only_operator_missions_in_this_checkout_can_read_credentials(
    monkeypatch: pytest.MonkeyPatch, options: list[str], enabled: bool
) -> None:
    import environment

    monkeypatch.setattr(host.signal, 'signal', lambda *_: None)
    monkeypatch.setattr(environment.ScoutEnvironment, 'resolve', lambda path, **_: SimpleNamespace(
        source_root=host.ROOT.parent if str(path) == 'foreign' else host.ROOT))
    read = Mock(return_value=host.DiscordSettings(TOKEN, CHANNEL))
    monkeypatch.setattr(host, 'discord_settings', read)
    monkeypatch.setattr(host, 'MissionRun', lambda request, **_: SimpleNamespace(
        run=lambda *, discord=None: (request.text, discord is read.return_value)))
    assert host.main([*options, 'Research rice.']) == ('Research rice.', enabled)
    assert read.call_count == int(enabled)


def test_RP_040_mission_captures_recipient_before_browser_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(host, '__file__', str(tmp_path / 'mission_run.py'))
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setattr(host.signal, 'signal', lambda *_: None)
    env, config = tmp_path / '.env.local', tmp_path / '.config/signal-scout/config.yaml'
    config.parent.mkdir(parents=True)
    env.write_text('DISCORD_BOT_TOKEN=' + TOKEN)
    config.write_text(yaml.safe_dump({'platforms': {'discord': {'home_channel': {'chat_id': CHANNEL}}}}))
    clock = SimpleNamespace(time=lambda: 900, monotonic=lambda: 100)
    monkeypatch.setattr(host, 'time', clock)

    def startup() -> None:
        env.write_text('DISCORD_BOT_TOKEN=new-token')
        config.write_text("platforms: {discord: {home_channel: {chat_id: '98765'}}}")
        clock.monotonic = lambda: 107

    browser = SimpleNamespace(project='test', run='owned', compose=['compose'], __enter__=startup,
        scout_environment=lambda: {}, config={'browser': {'mode': 'headless'},
        'scout_mission': {'research_seconds': 20, 'finalization_seconds': 3}})
    monkeypatch.setattr(host, 'BrowserRun', lambda *args, **kwargs: browser)
    monkeypatch.setattr(host, 'RecoveryServer', lambda _: SimpleNamespace(start=lambda: None, scout_options=lambda: []))
    states = iter([True, False])
    monkeypatch.setattr(host.MissionRun, '_scout', lambda _: {
        'Id': 'a' * 64, 'State': {'Running': next(states), 'ExitCode': 0}})
    monkeypatch.setattr(host.MissionRun, 'close', lambda _: None)
    command, attach = Mock(), Mock()
    monkeypatch.setattr(host, 'checked', command)
    monkeypatch.setattr(host.subprocess, 'Popen', attach)
    attach.return_value.wait.return_value = 0
    assert host.main(['--config', 'mission.yaml', 'Research rice.']) == 0
    assert TOKEN not in str(command.call_args) + str(attach.call_args)
    payload = json.loads(attach.return_value.stdin.write.call_args.args[0])
    assert payload == {'text': 'Research rice.', 'discord': {'token': TOKEN, 'channel': CHANNEL, 'expires_at': 916}}


def test_RP_040_invalid_destination_keeps_research_local_and_unknown_fields_fail(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    received = []
    monkeypatch.setattr(runner.os, 'umask', lambda _: None)
    monkeypatch.setattr(runner.signal, 'signal', lambda *_: None)
    monkeypatch.setattr(runner, 'load_settings', lambda: {})
    monkeypatch.setattr(runner, 'configure_logging', lambda *_: None)

    def research(
        request: MissionRequest, config: JsonObject, console: object, *, delivery: object
    ) -> JsonObject:
        received.append((request.text, config, delivery))
        return {'completed': True, 'final_response': 'Rice.'}

    monkeypatch.setattr(runner, 'research', research)
    data = {'text': 'Research rice.', 'discord': {'token': TOKEN, 'channel': '../users', 'expires_at': 1}}
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(data)))
    assert runner.main([]) == 0
    assert received == [('Research rice.', {}, None)]
    assert 'Scout Discord' in caplog.text and TOKEN not in caplog.text
    data['discord']['channel'] = CHANNEL
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(data)))
    assert runner.main([]) == 0
    assert received[-1][:2] == ('Research rice.', {}) and isinstance(received[-1][2], discord.Delivery)
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(dict(data, tool='send'))))
    with pytest.raises(ValueError, match='Invalid Scout research request'):
        runner.main([])


@pytest.mark.parametrize('text,outcome,name', [
    ('🌱' * 1000, None, None), ('🌱' * 1000 + 'x', None, 'dashboard.md'),
    (TEXT, 'cancelled', 'report.md'), (TEXT, None, None),
])
def test_RP_039_RP_040_fixed_post_preserves_bytes_and_suppresses_mentions(
    monkeypatch: pytest.MonkeyPatch, text: str, outcome: str | None, name: str | None
) -> None:
    requests = []

    def handle(client: httpx.Client, request: httpx.Request, **_: object) -> httpx.Response:
        request.read()
        requests.append(request)
        return httpx.Response(200, request=request)

    monkeypatch.setattr(httpx.Client, 'send', handle)
    assert discord._post(TOKEN, CHANNEL, text, outcome) == 0
    request, = requests
    assert request.method == 'POST' and str(request.url) == f'https://discord.com/api/v10/channels/{CHANNEL}/messages'
    assert set(request.extensions['timeout'].values()) == {discord._HTTP_TIMEOUT}
    assert request.headers['authorization'] == 'Bot ' + TOKEN
    assert request.headers['user-agent'].startswith('DiscordBot (')
    assert TOKEN.encode() not in request.content
    if name is None:
        payload = json.loads(request.content)
        assert payload['content'] == text
    else:
        message = BytesParser(policy=default).parsebytes(
            b'Content-Type: ' + request.headers['content-type'].encode() + b'\r\n\r\n' + request.content)
        metadata, attachment = message.iter_parts()
        assert metadata.get_param('name', header='content-disposition') == 'payload_json'
        raw = metadata.get_payload(decode=True)
        assert isinstance(raw, bytes)
        payload = json.loads(raw)
        assert payload['attachments'] == [{'id': 0, 'filename': name}]
        assert attachment.get_filename() == name and attachment.get_payload(decode=True) == text.encode()
        assert (outcome or 'dashboard') in payload['content']
    assert payload['allowed_mentions'] == {'parse': []} and payload['flags'] & 4


def test_RP_040_discord_redirect_cannot_forward_a_report(monkeypatch: pytest.MonkeyPatch) -> None:
    urls = []

    def redirect(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return httpx.Response(307, headers={'Location': 'https://other.invalid/'}, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', redirect)
    assert discord._post(TOKEN, CHANNEL, TEXT, 'failed') != 0
    assert urls == [f'https://discord.com/api/v10/channels/{CHANNEL}/messages']


@pytest.mark.parametrize('outcome', ['completed', 'incomplete', 'failed', 'cancelled'])
def test_RP_039_final_delivery_only_after_save_and_failure_never_changes_result(
    outcome: str, caplog: pytest.LogCaptureFixture
) -> None:
    saved = []

    def offer(text: str, status: str | None) -> None:
        saved.append((status, text.encode(), (reports.directory / 'report.md').read_bytes()))
        raise RuntimeError(TOKEN)

    delivery = SimpleNamespace(offer=offer, close=lambda deadline: None)
    console = SimpleNamespace(progress=lambda *_: None)
    settings = {'interval_seconds': 30, 'shutdown_timeout_seconds': 2}
    with reporting.MissionReports('Find rice.', settings, console, delivery=delivery) as reports:
        assert reports.finish(outcome, answer=TEXT)
    status, offered, contents = saved[0]
    assert len(saved) == 1 and status == outcome and offered == contents
    assert TEXT.encode() in contents and TOKEN.encode() not in contents
    assert 'Scout Discord' in caplog.text and TOKEN not in caplog.text
    with reporting.MissionReports('No storage.', settings, console, delivery=delivery) as reports:
        reports.directory = reports.directory / 'block'
        reports.directory.write_text('not a directory')
        assert not reports.finish(outcome)
    assert len(saved) == 1


@pytest.mark.parametrize('expiry,stop', [(905, None), (1000, 4)])
def test_RP_039_host_expiry_and_cancellation_leave_time_for_log_drains(
    monkeypatch: pytest.MonkeyPatch, expiry: int, stop: int | None
) -> None:
    attempts = []

    def sender(*args: object, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(stdin=io.BytesIO(), returncode=0, poll=lambda: 0,
            communicate=lambda body, timeout: attempts.append((json.loads(body)[-1], timeout)))

    monkeypatch.setattr(discord.subprocess, 'Popen', sender)
    monkeypatch.setattr(discord, 'time', SimpleNamespace(monotonic=lambda: 5000, time=lambda: 901))
    outcome = 'cancelled' if stop else 'completed'
    for verbose in (False, True):
        delivery = discord.Delivery(discord.Destination(TOKEN, CHANNEL, expiry), verbose=verbose)
        if stop:
            delivery.stop_after(stop)
        delivery.offer(TEXT, outcome)
        delivery.close(5010)
    (normal, normal_seconds), (verbose, verbose_seconds) = attempts
    assert normal == verbose == outcome
    assert 0 < normal_seconds <= 3 and 0 < verbose_seconds <= 1
    assert normal_seconds - verbose_seconds == 2


def test_RP_039_active_dashboard_can_finish_before_the_final(monkeypatch: pytest.MonkeyPatch) -> None:
    mission_seconds, shutdown_seconds = 30, 2
    ready = threading.Event()
    finished = threading.Event()
    posts = []

    def communicate(body: bytes, timeout: float) -> None:
        status = json.loads(body)[-1]
        if status is None:
            ready.set()
            if not finished.wait(timeout):
                return
        posts.append((status, timeout))

    def wait(timeout: float) -> None:
        if timeout > 0:
            finished.set()

    monkeypatch.setattr(discord.subprocess, 'Popen', lambda *_args, **_kwargs: SimpleNamespace(
        stdin=io.BytesIO(), communicate=communicate, returncode=0, poll=lambda: 0, wait=wait))
    delivery = discord.Delivery(discord.Destination(TOKEN, CHANNEL, time.time() + mission_seconds))
    delivery.offer('Dashboard')
    assert ready.wait(3)
    delivery.offer(TEXT, 'completed')
    delivery.close(time.monotonic() + shutdown_seconds)
    (dashboard, dashboard_seconds), (report, report_seconds) = posts
    assert dashboard is None and report == 'completed'
    assert discord._HTTP_TIMEOUT < dashboard_seconds < mission_seconds
    assert 0 < report_seconds <= shutdown_seconds < dashboard_seconds


def test_RP_039_RP_040_stalled_dashboard_gives_way_to_final_and_hides_process_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    processes = []
    launch = subprocess.Popen

    def offline(command: list[str], **options: Unpack[PipeOptions]) -> Popen[bytes]:
        assert TOKEN not in str(command) and TOKEN not in str(options)
        child = launch([sys.executable, '-c', '''
import json, pathlib, sys, time
token, channel, text, outcome = json.load(sys.stdin)
target = pathlib.Path(sys.argv[1], outcome or 'dashboard')
pending = target.with_suffix('.tmp')
pending.write_bytes(text.encode())
pending.replace(target)
if not outcome:
    time.sleep(30)
print(token, file=sys.stderr)
raise SystemExit(3)
''', str(tmp_path)], **options)
        processes.append(child)
        return child

    monkeypatch.setattr(discord.subprocess, 'Popen', offline)
    delivery = discord.Delivery(discord.Destination(TOKEN, CHANNEL, time.time() + 30))
    settings = {'interval_seconds': 0.05, 'shutdown_timeout_seconds': 2}
    console = SimpleNamespace(progress=lambda *_: None)
    with reporting.MissionReports('Find rice.', settings, console, delivery=delivery) as reports:
        until = time.monotonic() + 3
        while not (tmp_path / 'dashboard').exists() and time.monotonic() < until:
            time.sleep(0.01)
        saved = (path.read_bytes() for path in reports.directory.glob('periodic/*.md'))
        assert (tmp_path / 'dashboard').read_bytes() in saved
        assert reports.finish('completed', answer=TEXT)
    assert (tmp_path / 'completed').read_bytes() == (reports.directory / 'report.md').read_bytes()
    assert [child.poll() for child in processes] == [-9, 3]
    assert 'rate limited' in caplog.text and TOKEN not in caplog.text + capfd.readouterr().err


def test_RP_039_cancellation_deadline_stops_a_stalled_final(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    children = []
    started = threading.Event()
    launch = subprocess.Popen

    def stall(command: list[str], **options: Unpack[PipeOptions]) -> Popen[bytes]:
        child = launch([sys.executable, '-c', 'import time; time.sleep(30)'], **options)
        children.append(child)
        started.set()
        return child

    monkeypatch.setattr(discord.subprocess, 'Popen', stall)
    delivery = discord.Delivery(discord.Destination(TOKEN, CHANNEL, time.time() + 60))
    delivery.offer(TEXT, 'cancelled')
    assert started.wait(3)
    delivery.stop_after(2)
    delivery.close(time.monotonic() + 5)
    child, = children
    assert child.wait(timeout=2) == -9
    assert 'Scout Discord' in caplog.text and TOKEN not in caplog.text
