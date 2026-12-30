from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
from base64 import b64decode
from email import policy
from email.parser import BytesParser
from pathlib import Path
from subprocess import CompletedProcess
from typing import TYPE_CHECKING

import yaml

from tests.signal_scout.support.browser import IMPORT
from tests.signal_scout.support.mission import CLI, assert_clean, receipt, wait_pending
from tests.signal_scout.support.stack import lifecycle

if TYPE_CHECKING:
    from tests.signal_scout.support.browser import WebFixture
    from tests.signal_scout.support.mission import CliStack
    from tests.signal_scout.support.model import JsonObject
    from tests.signal_scout.support.stack import ScoutStack


def _saved(stack: ScoutStack, cli_images: Path) -> tuple[dict[str, dict[str, str]], list[JsonObject]]:
    code = """import json
from pathlib import Path
root=Path('/var/lib/scout/signal-scout/missions')
missions = {p.name: {str(f.relative_to(p)): f.read_bytes().decode() for f in p.rglob('*') if f.is_file()} for p in (root.iterdir() if root.exists() else [])}
posts = Path('/var/lib/scout/discord.jsonl')
print(json.dumps([missions, [json.loads(line) for line in posts.read_text().splitlines()] if posts.exists() else []]))
"""
    return json.loads(stack.compose('run', '--rm', '--no-deps', '-T', '--entrypoint', 'python',
        'scout', '-c', code, compose_command=[*stack.compose_command, '-f', str(cli_images)]))


def _discord_cli(
    stack: ScoutStack, cli_images: Path, tmp_path: Path, config: Path, channel: str = '123'
) -> tuple[list[str], dict[str, str]]:
    launcher = shutil.copy(CLI, tmp_path)
    (tmp_path / '.env.local').write_text('DISCORD_BOT_TOKEN=offline-discord-fixture\n')
    settings = tmp_path / '.config/signal-scout/config.yaml'
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(yaml.safe_dump({'platforms': {'discord': {'home_channel': {'chat_id': channel}}}}))
    env = dict(os.environ, HOME=str(tmp_path), PYTHONPATH=str(CLI.parent))
    wrapper = """import json, runpy, sys
from dataclasses import replace
from environment import ScoutEnvironment
from pathlib import Path
launcher, config, *files = map(Path, json.loads(sys.argv.pop(1)))
resolve = ScoutEnvironment.resolve
def controlled(*args, **kwargs):
    return replace(resolve(*args, **kwargs), config_path=config, compose_files=tuple(files))
ScoutEnvironment.resolve = controlled
runpy.run_path(str(launcher), run_name='__main__')
"""
    paths = [launcher, config, *stack.browser_compose_files, cli_images]
    command = [sys.executable, '-c', wrapper, json.dumps(paths, default=str)]
    if stack.environment.path:
        command.extend(['--environment', str(stack.environment.path)])
    return command, env


def _assert_discord(
    posts: list[JsonObject], files: dict[str, str], outcome: str, console: str, channel: str = '123'
) -> None:
    assert 'offline-discord-fixture' not in console + json.dumps(files)
    assert posts
    for post in posts:
        assert post['authorized'] and post['method'] == 'POST'
        assert post['url'] == f'https://discord.com/api/v10/channels/{channel}/messages'
    *updates, report = posts
    dashboards = [json.loads(b64decode(post['body'])) for post in updates]
    saved = (text for name, text in sorted(files.items()) if name.startswith('periodic/') and name.endswith('.md'))
    for dashboard in dashboards:
        assert dashboard['content'] in saved
    header = f"Content-Type: {report['content_type']}\r\n\r\n".encode()
    message = BytesParser(policy=policy.default).parsebytes(header + b64decode(report['body']))
    assert message.get_content_type() == 'multipart/form-data'
    parts = {part.get_param('name', header='content-disposition'): part for part in message.iter_parts()}
    assert len(message.get_payload()) == 2
    assert set(parts) == {'payload_json', 'files[0]'}
    assert parts['files[0]'].get_filename() == 'report.md'
    assert parts['files[0]'].get_payload(decode=True) == files['report.md'].encode()
    raw = parts['payload_json'].get_payload(decode=True)
    assert isinstance(raw, bytes)
    caption = json.loads(raw)
    assert outcome in caption['content'].lower()
    for payload in [*dashboards, caption]:
        assert payload['allowed_mentions'] == {'parse': []}
        assert payload['flags'] & 4


def _assert_private_containers(stack: ScoutStack) -> None:
    runs = []
    for service, label in [('scout', 'io.signal-scout.mission-run'), ('browser', 'io.signal-scout.browser-run')]:
        identifier = lifecycle.checked(['docker', 'ps', '-q', '--no-trunc',
            '--filter', 'label=com.docker.compose.project=' + stack.project,
            '--filter', 'label=com.docker.compose.service=' + service, '--filter', 'label=' + label])
        config = lifecycle.checked(['docker', 'inspect', '--format', '{{json .Config}}', identifier])
        assert 'offline-discord-fixture' not in config
        runs.append(json.loads(config)['Labels'][label])
    assert runs[0] == runs[1]


def _run_cli(
    command: list[str], env: dict[str, str], *, cancel_stack: ScoutStack | None = None
) -> CompletedProcess[str]:
    child = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, start_new_session=True)
    prefix = ''
    try:
        if cancel_stack is not None:
            prefix = wait_pending(child, timeout=180)
            _assert_private_containers(cancel_stack)
            child.send_signal(signal.SIGINT)
        output, error = child.communicate(timeout=240)
        return subprocess.CompletedProcess(command, child.returncode, output, prefix + error)
    finally:
        if child.poll() is None:
            child.send_signal(signal.SIGINT)
            child.communicate(timeout=120)


def test_RP_030_RP_033_RP_034_RP_035_RP_036_actual_cli_dashboard_and_two_retained_missions(
    cli_stack: CliStack, cli_images: Path, tmp_path: Path
) -> None:
    """RP_037 RP_038 RP_039 RP_040 RP_043"""
    stack, _command, _counts, _baseline = cli_stack
    config = yaml.safe_load(stack.browser_config_path.read_bytes())
    review_limit = 5
    config['scout_mission']['max_review_rounds'] = review_limit
    config['scout_reporting']['interval_seconds'] = 2
    operating_file = tmp_path / 'reporting.yaml'
    operating_file.write_text(yaml.safe_dump(config))
    command, env = _discord_cli(stack, cli_images, tmp_path, operating_file)
    before, previous = _saved(stack, cli_images)
    offsets = stack.exec_proxy("""
from pathlib import Path
print({p.stat().st_ino: p.stat().st_size for p in Path('/var/log/scout').glob('agent.log*')})
""")
    result = _run_cli([*command, 'CLI fixture reporting'], env)
    receipt(tmp_path, result)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'Controlled rice findings. Irrigation and cultivation supported staple use.'
    assert 'Current page:' in result.stderr and 'Operational health:' in result.stderr
    assert 'Discord dashboard delivery unconfirmed' in result.stderr
    assert 'private fixture rejection' not in result.stderr
    stack.exec_proxy(f"""
from pathlib import Path
offsets = {offsets}
current = []
for path in Path('/var/log/scout').glob('agent.log*'):
    with path.open('rb') as stream:
        stream.seek(offsets.get(path.stat().st_ino, 0))
        current.append(stream.read())
assert any(b'Discord dashboard delivery unconfirmed' in data for data in current)
assert all(b'offline-discord-fixture' not in data and b'private fixture rejection' not in data for data in current)
""")
    first, posts = _saved(stack, cli_images)
    first_id, = first.keys() - before.keys()
    files = first[first_id]
    assert len(posts) - len(previous) >= 2
    _assert_discord(posts[len(previous):], files, 'completed', result.stdout + result.stderr)
    final = json.loads(files['report.json'])
    assert final['outcome'] == 'completed' and final['goal'] == 'CLI fixture reporting'
    steps = [json.loads(line) for line in files['events.jsonl'].splitlines()]
    assert [row['seq'] for row in steps] == list(range(1, len(steps) + 1))
    assert {row['mission_id'] for row in steps} == {first_id}
    assert steps[-1]['kind'] == 'end' and steps[-1]['dropped'] == 0
    assert not any(text in files['events.jsonl'] for text in (
        'public.test', 'editor-login', 'Consult the archive.', 'Inspect source', 'Controlled rice findings.'))
    dispatches = [step for step in steps if step['kind'] == 'dispatch']
    assert [step['phase'] for step in dispatches] == ['research'] * 5 + ['review']
    assert [step['task_revision'] for step in steps if step['kind'] == 'tasks'] == [1, 2]
    navigate, = [row for row in steps if row['kind'] == 'action']
    assert (navigate['action'], navigate['target'], navigate['status']) == ('navigate', 'host', 'success')
    assert [row['kind'] for row in steps if row.get('call_id') == navigate['call_id']] == [
        'tool_start', 'action', 'tool_result']
    review, = [row for row in steps if row['kind'] == 'review']
    assert review['support_ids'] == [navigate['observation_id']] and review['applied']
    assert review['request_id'] == dispatches[-1]['request_id']
    assert sum(row['total_tokens'] for row in steps if row['kind'] == 'response') == 84
    assert final['dashboard']['operational_health'] == {
        'state': 'Completed', 'model_calls': 6, 'technical_errors': 0, 'retries': 0}
    assert final['dashboard']['token_usage']['mission'] == {'reported_tokens': 84, 'status': 'reported'}
    assert final['dashboard']['completion_review'] == {
        'decisions': ['complete'], 'extra_rounds': 0, 'limit': review_limit}
    assert 'Completion reviews: complete' in files['report.md']
    assert f'Extra research rounds: 0 of {review_limit}' in files['report.md']
    assert final['dashboard']['blockers'] == []
    assert final['dashboard']['tasks'] == [] and 'Task list\n  No tasks' in files['report.md']
    periodic = {name: json.loads(text) for name, text in files.items()
                if name.startswith('periodic/') and name.endswith('.json')}
    assert len(periodic) >= 2
    assert any(value['current_page']['url'] == 'http://public.test/cli-mission' for value in periodic.values())
    assert any(value['blockers'] == [{'origin': 'researcher', 'id': 'editor-login', 'message': 'Editor login required.'}]
               for value in periodic.values())
    tasks = [
        {'id': 'sources', 'content': 'Find sources.', 'status': 'completed'},
        {'id': 'read', 'content': 'Read a source.', 'status': 'in_progress'},
        {'id': 'compare', 'content': 'Compare explanations.', 'status': 'pending'},
        {'id': 'archive', 'content': 'Consult the archive.', 'status': 'cancelled'},
    ]
    snapshots = [files[str(Path(name).with_suffix('.md'))] for name, value in periodic.items() if value['tasks'] == tasks]
    expected_text = [f"  [{task['status']}] {task['content']}" for task in tasks]
    assert any(all(line in text.splitlines() for line in expected_text) for text in snapshots)
    assert '## References' not in files['report.md'] and '## Sources' not in files['report.md']
    assert_clean(stack)
    second = _run_cli([*command, '--no-discord', 'CLI fixture blocked'], env)
    assert second.returncode == 1, second.stderr
    saved, after = _saved(stack, cli_images)
    assert after == posts and saved[first_id] == files
    added = saved.keys() - first.keys()
    assert len(added) == 1, second.stderr
    second_id = added.pop()
    second_files = saved[second_id]
    blocked = json.loads(second_files['report.json'])
    rejected, = [row for row in map(json.loads, second_files['events.jsonl'].splitlines()) if row['kind'] == 'action']
    assert rejected['status'] == 'rejected' and rejected['effect'] == 'not_started' and 'target' not in rejected
    assert blocked['outcome'] == 'incomplete'
    assert blocked['dashboard']['completion_review']['decisions'] == ['partial']
    assert 'Unverified draft.' in blocked['findings'] and 'Additional authorization required.' in blocked['stop_reason']
    assert_clean(stack)


def test_RP_030_RP_036_actual_cancel_and_model_failure_save_truthful_terminal_reports(
    cli_stack: CliStack, cli_images: Path, tmp_path: Path
) -> None:
    """RP_039 RP_040"""
    stack, _command, _counts, _baseline = cli_stack
    command, env = _discord_cli(stack, cli_images, tmp_path, stack.browser_config_path)
    before, previous = _saved(stack, cli_images)
    cancelled = _run_cli([*command, 'CLI fixture cancel'], env, cancel_stack=stack)
    receipt(tmp_path, cancelled)
    assert cancelled.returncode == 130 and cancelled.stdout == '', cancelled.stderr
    saved, posts = _saved(stack, cli_images)
    added, = saved.keys() - before.keys()
    _assert_discord(posts[len(previous):], saved[added], 'cancelled', cancelled.stderr)
    value = json.loads(saved[added]['report.json'])
    assert value['outcome'] == 'cancelled' and value['findings'] == 'No completed findings available.'
    assert value['dashboard']['operational_health']['model_calls'] <= 1
    command, env = _discord_cli(stack, cli_images, tmp_path, stack.browser_config_path, channel='403')
    result = _run_cli([*command, 'CLI fixture startupfail'], env)
    assert result.returncode == 1, result.stderr
    assert any('discord' in line and 'delivery unconfirmed' in line for line in result.stderr.lower().splitlines())
    assert 'private fixture rejection' not in result.stdout + result.stderr
    after, rejected = _saved(stack, cli_images)
    added, = after.keys() - saved.keys()
    _assert_discord(rejected[len(posts):], after[added], 'incomplete', result.stdout + result.stderr, channel='403')
    final = json.loads(after[added]['report.json'])
    assert final['outcome'] == 'incomplete'
    assert final['dashboard']['operational_health']['technical_errors'] == 1
    assert final['dashboard']['token_usage']['mission']['status'] == 'unavailable'
    assert_clean(stack)


def test_RP_030_cli_interrupted_retry_reports_no_completed_findings(
    cli_stack: CliStack, cli_images: Path, tmp_path: Path
) -> None:
    stack, command, _counts, _baseline = cli_stack
    config = yaml.safe_load(stack.browser_config_path.read_bytes())
    config['scout_mission']['finalization_model_requests'] = 1
    config['agent']['api_max_retries'] = 2
    operating_file = tmp_path / 'interrupted.yaml'
    operating_file.write_text(yaml.safe_dump(config))
    command = list(command)
    command[command.index('--config') + 1] = str(operating_file)
    before, _ = _saved(stack, cli_images)
    result = subprocess.run([*command, 'CLI fixture interrupted'], text=True, capture_output=True, timeout=120)
    receipt(tmp_path, result)
    assert result.returncode == 1, result.stderr
    assert 'browser result snapshot incomplete' in result.stderr
    saved, _ = _saved(stack, cli_images)
    added = saved.keys() - before.keys()
    assert len(added) == 1
    files = saved[added.pop()]
    final = json.loads(files['report.json'])
    reason = 'Browser ownership verification failed.'
    report = f'Partial research report\n\nNo completed findings available.\n\nResearch incomplete. {reason}'
    assert final['dashboard']['operational_health']['model_calls'] == 2
    assert final['outcome'] == 'incomplete' and final['stop_reason'] == reason
    assert result.stdout.strip() == report
    assert final['findings'] == report
    assert f'Outcome: incomplete\n\nStop reason: {reason}\n\n{report}' in files['report.md']
    assert_clean(stack)


def test_RP_034_native_retry_metrics_match_actual_cli_attempts(
    cli_stack: CliStack, cli_images: Path, tmp_path: Path
) -> None:
    """RP_038"""
    stack, command, _counts, _baseline = cli_stack
    before, _ = _saved(stack, cli_images)
    result = subprocess.run([*command, 'CLI fixture success'], text=True, capture_output=True, timeout=180)
    receipt(tmp_path, result)
    assert result.returncode == 0, result.stderr
    saved, _ = _saved(stack, cli_images)
    added = saved.keys() - before.keys()
    assert len(added) == 1
    final = json.loads(saved[added.pop()]['report.json'])
    assert final['dashboard']['operational_health'] == {
        'state': 'Completed', 'model_calls': 6, 'technical_errors': 1, 'retries': 1}
    assert final['dashboard']['token_usage']['mission'] == {'reported_tokens': 70, 'status': 'partial'}
    assert_clean(stack)


def test_RP_033_live_page_observer_redirect_tab_and_independent_action_socket(fixture_web: WebFixture) -> None:
    stack, _records, _counts, _baseline = fixture_web
    code = IMPORT + r'''
import threading
with Browser(config) as browser:
    session=browser.session()
    result=session.request({'action':'navigate','args':{'url':'http://public.test/redirect/http://public.test/gate'}})
    assert result['status']=='success',result
    before=session._cdp
    observed=browser.observe_selected_page(2)
    assert observed['url']=='http://public.test/gate' and observed['state']=='current',observed
    assert session._cdp is before
    snapshot=result['data']['snapshot']
    row=next(row for row in snapshot.splitlines() if '"Open popup"' in row and '[@s' in row)
    ref=row.rsplit('[',1)[1][:-1]
    result=session.request({'action':'click','args':{'ref':ref}})
    assert result['status']=='success',result
    tabs=session.request({'action':'list_tabs','args':{}})['data']['tabs']
    popup=next(tab for tab in tabs if tab['url']=='http://public.test/gate-popup')
    result=session.request({'action':'switch_tab','args':{'target_id':popup['target_id']}})
    assert result['status']=='success',result
    assert browser.observe_selected_page(2)['url']=='http://public.test/gate-popup'
    prior=browser.observe_selected_page(2)
    entered,release=threading.Event(),threading.Event()
    native=type(session)._dispatch
    def paused(self,proposal):
        entered.set()
        assert release.wait(3)
        return native(self,proposal)
    type(session)._dispatch=paused
    results=[]
    thread=threading.Thread(target=lambda:results.append(session.request({'action':'snapshot','args':{}})))
    thread.start()
    assert entered.wait(3)
    try:
        observed=browser.observe_selected_page(2)
        assert observed['url']==prior['url'] and observed['state']=='last_known',observed
    finally:
        release.set()
        thread.join(5)
        type(session)._dispatch=native
    assert not thread.is_alive() and results[0]['status']=='success',results
    print('independent-page-observer-verified')
'''
    assert stack.browser_probe(code, timeout=90).endswith('independent-page-observer-verified')
