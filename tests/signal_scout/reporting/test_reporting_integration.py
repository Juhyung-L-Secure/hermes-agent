import json
from pathlib import Path
import signal
import subprocess

import yaml

from tests.signal_scout.support.mission import assert_clean, receipt, wait_pending
from tests.signal_scout.support.browser import IMPORT


def _saved(stack, cli_images):
    code = """import json
from pathlib import Path
root=Path('/var/lib/scout/signal-scout/missions')
print(json.dumps({p.name: {str(f.relative_to(p)): f.read_text() for f in p.rglob('*') if f.is_file()} for p in (root.iterdir() if root.exists() else [])}))
"""
    return json.loads(stack.compose('run', '--rm', '--no-deps', '-T', '--entrypoint', 'python',
        'scout', '-c', code, compose_command=[*stack.compose_command, '-f', str(cli_images)]))


def test_RP_030_RP_033_RP_034_RP_035_RP_036_actual_cli_dashboard_and_two_retained_missions(cli_stack, cli_images, tmp_path):
    """RP_037 RP_038"""
    stack, command, _counts, _baseline = cli_stack
    config = yaml.safe_load(stack.browser_config_path.read_bytes())
    review_limit = 5
    config['scout_mission']['max_review_rounds'] = review_limit
    config['scout_reporting'] = {'interval_seconds': 0.1, 'page_timeout_seconds': 0.2, 'shutdown_timeout_seconds': 2}
    operating_file = tmp_path / 'reporting.yaml'
    operating_file.write_text(yaml.safe_dump(config))
    command = list(command)
    command[command.index('--config') + 1] = str(operating_file)
    result = subprocess.run([*command, 'CLI fixture reporting'], text=True, capture_output=True, timeout=120)
    receipt(tmp_path, result)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'Controlled rice findings. Irrigation and cultivation supported staple use.'
    assert 'Current page:' in result.stderr and 'Operational health:' in result.stderr
    first = _saved(stack, cli_images)
    assert len(first) == 1
    first_id, files = next(iter(first.items()))
    final = json.loads(files['report.json'])
    assert final['outcome'] == 'completed' and final['goal'] == 'CLI fixture reporting'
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
    second = subprocess.run([*command, 'CLI fixture blocked'], text=True, capture_output=True, timeout=120)
    assert second.returncode == 1, second.stderr
    saved = _saved(stack, cli_images)
    assert len(saved) == 2 and saved[first_id] == files
    second_files = next(value for key, value in saved.items() if key != first_id)
    blocked = json.loads(second_files['report.json'])
    assert blocked['outcome'] == 'incomplete'
    assert blocked['dashboard']['completion_review']['decisions'] == ['partial']
    assert 'Unverified draft.' in blocked['findings'] and 'Additional authorization required.' in blocked['stop_reason']
    assert_clean(stack)


def test_RP_030_RP_036_actual_cancel_and_model_failure_save_truthful_terminal_reports(cli_stack, cli_images, tmp_path):
    stack, command, _counts, _baseline = cli_stack
    before = set(_saved(stack, cli_images))
    child = subprocess.Popen([*command, 'CLI fixture cancel'], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, start_new_session=True)
    prefix = ''
    try:
        prefix = wait_pending(child)
        child.send_signal(signal.SIGINT)
        output, error = child.communicate(timeout=30)
        assert child.returncode == 130 and output == '', prefix + error
        receipt(tmp_path, subprocess.CompletedProcess(command, child.returncode, output, prefix + error))
    finally:
        if child.poll() is None:
            child.send_signal(signal.SIGINT)
            child.communicate(timeout=30)
    saved = _saved(stack, cli_images)
    added = set(saved) - before
    assert len(added) == 1
    value = json.loads(saved[added.pop()]['report.json'])
    assert value['outcome'] == 'cancelled' and value['findings'] == 'No completed findings available.'
    assert value['dashboard']['operational_health']['model_calls'] <= 1
    before = set(saved)
    result = subprocess.run([*command, 'CLI fixture startupfail'], text=True, capture_output=True, timeout=120)
    assert result.returncode == 1, result.stderr
    saved = _saved(stack, cli_images)
    added = set(saved) - before
    assert len(added) == 1
    final = json.loads(saved[added.pop()]['report.json'])
    assert final['outcome'] == 'incomplete'
    assert final['dashboard']['operational_health']['technical_errors'] == 1
    assert final['dashboard']['token_usage']['mission']['status'] == 'unavailable'
    assert_clean(stack)


def test_RP_030_cli_interrupted_retry_reports_no_completed_findings(cli_stack, cli_images, tmp_path):
    stack, command, _counts, _baseline = cli_stack
    config = yaml.safe_load(stack.browser_config_path.read_bytes())
    config['scout_mission']['finalization_model_requests'] = 1
    config['agent']['api_max_retries'] = 2
    operating_file = tmp_path / 'interrupted.yaml'
    operating_file.write_text(yaml.safe_dump(config))
    command = list(command)
    command[command.index('--config') + 1] = str(operating_file)
    before = set(_saved(stack, cli_images))
    result = subprocess.run([*command, 'CLI fixture interrupted'], text=True, capture_output=True, timeout=120)
    receipt(tmp_path, result)
    assert result.returncode == 1, result.stderr
    assert 'browser result snapshot incomplete' in result.stderr
    saved = _saved(stack, cli_images)
    added = set(saved) - before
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


def test_RP_034_native_retry_metrics_match_actual_cli_attempts(cli_stack, cli_images, tmp_path):
    """RP_038"""
    stack, command, _counts, _baseline = cli_stack
    before = set(_saved(stack, cli_images))
    result = subprocess.run([*command, 'CLI fixture success'], text=True, capture_output=True, timeout=180)
    receipt(tmp_path, result)
    assert result.returncode == 0, result.stderr
    saved = _saved(stack, cli_images)
    added = set(saved) - before
    assert len(added) == 1
    final = json.loads(saved[added.pop()]['report.json'])
    assert final['dashboard']['operational_health'] == {
        'state': 'Completed', 'model_calls': 6, 'technical_errors': 1, 'retries': 1}
    assert final['dashboard']['token_usage']['mission'] == {'reported_tokens': 70, 'status': 'partial'}
    assert_clean(stack)


def test_RP_033_live_page_observer_redirect_tab_and_independent_action_socket(fixture_web):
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
