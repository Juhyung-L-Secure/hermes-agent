from __future__ import annotations

import json
import subprocess
import textwrap
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests.signal_scout.support.diagnostics import isolated
from tests.signal_scout.support.stack import helper_changes

if TYPE_CHECKING:
    from tests.signal_scout.support.stack import ScoutStack


def test_SR_003_native_diagnostics_redact_rotate_and_honor_settings(tmp_path: Path) -> None:
    result = isolated(tmp_path, """
        import importlib, io, logging, os, sys, yaml
        from pathlib import Path
        runtime = importlib.import_module('plugins.signal-scout.scout_runtime.runtime_logging')
        config = yaml.safe_load((Path(os.environ['HERMES_HOME']) / 'config.yaml').read_text())
        foreign = logging.StreamHandler(io.StringIO())
        formatter = logging.Formatter('%(name)s %(message)s')
        foreign.setFormatter(formatter)
        logging.getLogger().addHandler(foreign)
        runtime.configure_logging('scout', config)
        runtime.configure_logging('scout', config)
        assert foreign.formatter is formatter and foreign.filters == []
        assert sum(bool(getattr(h, '_scout_console', False)) for h in logging.getLogger().handlers) == 1
        import hermes_logging
        hermes_logging.set_session_context('research-session')
        token = 'glpat-' + 'Zx9AbCdEfGhIjKlMnOpQ'
        message = 'Provider request %s count=%d credential=%s'
        args = ('https://example.test/research?q=bacon', 7, token)
        try:
            raise ValueError('native-error-context ' + token)
        except ValueError:
            exception = sys.exc_info()
            logger = logging.getLogger('tools.native_probe')
            record = logger.makeRecord(logger.name, logging.ERROR, 'native-probe.py', 1,
                message, args, exception, sinfo='Stack (most recent call last): native-stack-context')
            logger.handle(record)
            assert record.name == 'tools.native_probe' and record.msg == message and record.args == args
            assert record.session_tag == ' [research-session]' and record.exc_info is exception
            assert record.stack_info == 'Stack (most recent call last): native-stack-context'
        hermes_logging.flush_log_queue()  # Deterministic test read, not runtime acknowledgment.
        handlers = list(hermes_logging._queued_file_handlers)
        assert all(h.maxBytes == 1024**2 and h.backupCount == 2 for h in handlers)
        assert all('Rotating' in type(h).__name__ for h in handlers)
        assert {Path(h.baseFilename).name: h.level for h in handlers} == {
            'agent.log': logging.INFO, 'errors.log': logging.WARNING}
        for handler in handlers:
            text = Path(handler.baseFilename).read_text()
            assert 'ERROR [research-session] tools.native_probe:' in text
            assert 'Provider request https://example.test/research?q=bacon count=7 credential=' in text
            assert 'Traceback (most recent call last):' in text and 'ValueError: native-error-context' in text
            assert 'native-stack-context' in text and 'Zx9AbCdEfGhIjKlMnOpQ' not in text
        # Seed near real configured limit; three native events trigger real
        # rollovers/oldest-backup eviction without a 45,000-record queue drain.
        for _ in range(3):
            for handler in handlers:
                path = Path(handler.baseFilename)
                handler.stream.write(' ' * (handler.maxBytes - 1 - path.stat().st_size))
                handler.flush()
            runtime.event('scout', 'started', 'WARNING')
            hermes_logging.flush_log_queue()
        runtime.event('scout', 'connection_allowed', 'DEBUG')
        hermes_logging.flush_log_queue()
    """)
    files = sorted((tmp_path / 'logs').glob('*.log*'))
    assert {path.name for path in files} == {name + suffix for name in ('agent.log', 'errors.log')
                                           for suffix in ('', '.1', '.2')}
    assert all(0 < path.stat().st_size <= 1024 ** 2 for path in files)
    output = result.stdout + result.stderr + ''.join(path.read_text() for path in files)
    assert 'event=started' in output
    assert 'Provider request https://example.test/research?q=bacon count=7 credential=' in result.stderr
    assert 'ValueError: native-error-context' in result.stderr and 'native-stack-context' in result.stderr
    assert 'Zx9AbCdEfGhIjKlMnOpQ' not in output
    assert 'connection_allowed' not in output


def test_SR_003_native_write_failure_has_fixed_diagnostic_and_keeps_events_safe(tmp_path: Path) -> None:
    result = isolated(tmp_path, """
        import importlib, logging, os, yaml
        from pathlib import Path
        runtime = importlib.import_module('plugins.signal-scout.scout_runtime.runtime_logging')
        config = yaml.safe_load((Path(os.environ['HERMES_HOME']) / 'config.yaml').read_text())
        runtime.configure_logging('scout', config)
        import hermes_logging
        for handler in list(hermes_logging._queued_file_handlers):
            def fail(*_):
                raise OSError('secret-error-poison')
            handler.doRollover = fail
            handler.shouldRollover = lambda _: True
        logging.getLogger('tools.native').error('Native request https://example.test/research')
        hermes_logging.flush_log_queue()
        assert not importlib.import_module('plugins.signal-scout.scout_runtime.network.proxy').public_address('127.0.0.1')
        print('enforcement intact')
    """)
    assert 'scout logging write failed' in result.stderr
    assert 'poison' not in result.stderr + result.stdout
    assert 'Native request https://example.test/research' in result.stderr
    assert result.stdout.strip() == 'enforcement intact'


def test_SR_003_partial_native_log_open_failure_preserves_redacted_diagnostics(tmp_path: Path) -> None:
    (tmp_path / 'logs/errors.log').mkdir(parents=True)
    result = isolated(tmp_path, """
        import importlib, logging, os, yaml
        from pathlib import Path
        runtime = importlib.import_module('plugins.signal-scout.scout_runtime.runtime_logging')
        config = yaml.safe_load((Path(os.environ['HERMES_HOME']) / 'config.yaml').read_text())
        runtime.configure_logging('scout', config)
        token = 'glpat-' + 'Zx9AbCdEfGhIjKlMnOpQ'
        logging.getLogger('tools.native').warning('Native request %s credential=%s',
            'https://example.test/research', token)
        import hermes_logging
        hermes_logging.flush_log_queue()
        handler, = hermes_logging._queued_file_handlers
        assert handler.maxBytes == 1024**2 and handler.backupCount == 2
        assert handler.level == logging.INFO
    """)
    text = (tmp_path / 'logs/agent.log').read_text()
    assert 'tools.native: Native request https://example.test/research credential=' in text
    assert 'scout logging write failed' in result.stderr
    assert 'Native request https://example.test/research credential=' in result.stderr
    assert 'Zx9AbCdEfGhIjKlMnOpQ' not in text + result.stderr + result.stdout


@pytest.mark.parametrize('write_failure', [False, True])
def test_SR_022_browser_failure_uses_saved_native_logs_redaction_and_best_effort(
    tmp_path: Path, write_failure: bool
) -> None:
    result = isolated(tmp_path, 'write_failure = ' + repr(write_failure) + '\n' + textwrap.dedent("""
        import importlib, json, logging, os, yaml
        from pathlib import Path
        from tests.signal_scout.support.unit_browser import page_transport
        runtime = importlib.import_module('plugins.signal-scout.scout_runtime.runtime_logging')
        gate_module = importlib.import_module('plugins.signal-scout.scout_runtime.browser.session')
        directory = Path(os.environ['HERMES_HOME'])
        config = yaml.safe_load((directory / 'config.yaml').read_text())
        runtime.configure_logging('scout', config)
        import hermes_logging
        hermes_logging.set_session_context('diagnostic-browser-session')
        if write_failure:
            def fail(*_):
                raise OSError('fixture sink failure')
            for handler in list(hermes_logging._queued_file_handlers):
                handler.doRollover = fail
                handler.shouldRollover = lambda _: True
        token = 'glpat-' + 'Zx9AbCdEfGhIjKlMnOpQ'
        cdp, sent = page_transport([
            {'id': 3, 'sessionId': 'owned', 'error': {'code': -32601,
                'message': 'native browser detail ' + token, 'data': 'bulk-response-marker'}},
        ])
        Browser = importlib.import_module('plugins.signal-scout.scout_runtime.browser.owner').Browser
        browser = Browser.__new__(Browser)
        browser.settings, browser.ready, browser.failed = config, True, False
        browser.endpoint = 'ws://owned-fixture'
        os.environ['BROWSER_CDP_URL'] = browser.endpoint
        closed = []
        def close():
            closed.append(True)
            browser.ready, browser.failed = False, True
        browser.close = close
        adapter = gate_module.BrowserSession(browser)
        adapter._tabs = lambda: [{'target_id':'owned-page'}]
        adapter._cdp = cdp
        browser._session = adapter
        browser.verify_control = lambda: None
        adapter._bind('owned-page')
        gate = browser.session(target_id='owned-page')
        result = gate.dispatch({'action':'navigate','args':{'url':'https://bulk-params-marker.test/'},
                                'activity':'bulk-activity-marker'})
        assert result['status']=='incomplete' and result['execution_started'] is True
        assert [item['method'] for item in sent if item['method'].startswith('Page.')] == ['Page.navigate']
        assert result['data']['failure']['kind']=='unknown'
        assert closed == [] and not gate._terminal and browser.ready and not browser.failed
        assert 'native browser detail' not in repr(result) + repr(gate)
        hermes_logging.flush_log_queue()
        handlers = list(hermes_logging._queued_file_handlers)
        assert {Path(h.baseFilename).name:h.level for h in handlers} == {
            'agent.log':logging.INFO, 'errors.log':logging.WARNING}
        assert all(h.maxBytes == 1024**2 and h.backupCount == 2 for h in handlers)
        if not write_failure:
            for handler in handlers:
                text = Path(handler.baseFilename).read_text()
                assert 'ERROR [diagnostic-browser-session]' in text
                assert 'method=Page.navigate' in text and 'timeout_seconds=30' in text
                assert 'response_received=True' in text and 'wait_state=command_response' in text
                assert 'protocol_code=-32601' in text and 'native browser detail' in text
                assert 'action=navigate phase=execution elapsed_ms=' in text
                assert 'Traceback (most recent call last):' in text and '_ProtocolError:' in text
                assert 'Zx9AbCdEfGhIjKlMnOpQ' not in text and 'bulk-' not in text
        print(json.dumps(result, sort_keys=True))
    """))
    feedback=json.loads(result.stdout)
    assert feedback['status']=='incomplete' and feedback['data']['failure']['kind']=='unknown'
    assert 'Zx9AbCdEfGhIjKlMnOpQ' not in result.stderr + result.stdout
    assert 'scout logging write failed' in result.stderr if write_failure else 'native browser detail' in result.stderr


def test_SR_003_proxy_firewall_events_persist_after_replacement(scout_stack: ScoutStack) -> None:
    code = """
        import json
        from pathlib import Path
        directory = Path('/var/log/scout')
        names = ('proxy.log', 'firewall.log') + tuple(p.name for p in directory.glob('browser-firewall.log*'))
        print(json.dumps({name: (directory / name).read_text() for name in names}))
    """
    prior = json.loads(scout_stack.exec_proxy(code))
    scout_stack.exec_firewall(r"""
        import socket
        for request in (b'GET http://127.0.0.1/secret-url-poison HTTP/1.1\r\nHost: x\r\nCookie: secret-cookie-poison\r\n\r\n',
                        b'CONNECT 127.0.0.1:9222 HTTP/1.1\r\nHost: x\r\n\r\n'):
            with socket.create_connection((scout_network['proxy_address'], 3128), timeout=2) as connection:
                connection.sendall(request)
                try:
                    assert not connection.recv(4096)
                except ConnectionResetError:
                    pass
        try:
            socket.create_connection(('127.0.0.1', 9223), timeout=0.5)
        except OSError:
            pass
        else:
            raise AssertionError('Unexpected loopback exception')
    """)
    before = json.loads(scout_stack.exec_proxy(code))
    assert 'event=private_destination' in before['proxy.log'][len(prior['proxy.log']):]
    assert 'event=destination_port' in before['proxy.log'][len(prior['proxy.log']):]
    assert 'signal_scout.firewall event=denied_ipv4' in before['firewall.log'][len(prior['firewall.log']):]
    assert 'poison' not in str(before)
    scout_stack.recreate_helpers()
    after = json.loads(scout_stack.exec_proxy(code))
    assert all(after[name].startswith(value) for name, value in before.items())
    for service in ('proxy', 'firewall'):
        identity = scout_stack.compose('ps', '-q', service)
        info = json.loads(subprocess.check_output(['docker', 'inspect', identity]))[0]
        assert any(mount['Name'] == scout_stack.environment.volume('scout-logs')
                   and mount['Destination'] == '/var/log/scout' for mount in info['Mounts'] if mount['Type'] == 'volume')


def test_SR_003_scout_attached_output_is_not_retained_in_docker_logs(scout_stack: ScoutStack) -> None:
    identity = scout_stack.compose('run', '--rm', '--no-deps', '-d', '--entrypoint', 'sleep', 'scout', '30')
    try:
        info = json.loads(subprocess.check_output(['docker', 'inspect', identity]))[0]
        assert info['HostConfig']['LogConfig']['Type'] == 'none'
    finally:
        subprocess.run(['docker', 'stop', '-t', '1', identity], check=True, capture_output=True)
    attached = json.loads(scout_stack.compose('run', '--rm', '--no-deps', '-T', 'scout', 'status'))
    assert attached['readiness']['status'] == 'ready'
    log = scout_stack.exec_proxy("from pathlib import Path; print(Path('/var/log/scout/agent.log').read_text())")
    assert 'event=started' in log and '"readiness"' not in log
    result = subprocess.run(scout_stack.compose_command +
                            ['run', '--rm', '--no-deps', '-T', 'scout', 'secret-argument-poison'],
                            text=True, capture_output=True, timeout=30, check=False)
    assert result.returncode == 2
    assert 'Invalid Scout command.' in result.stderr
    assert 'poison' not in result.stdout + result.stderr


def test_SR_003_helper_rotation_uses_supplied_file_limits(scout_stack: ScoutStack) -> None:
    for component in ('proxy', 'firewall'):
        result = json.loads(scout_stack.exec_proxy(f"""
            import json, logging, yaml
            from functools import partial
            from pathlib import Path
            from tempfile import TemporaryDirectory
            from scout_runtime.settings import load_settings
            from scout_runtime.runtime_logging import configure_logging, event
            import scout_runtime.runtime_logging as runtime
            with TemporaryDirectory(prefix='scout-log-rotation-') as temporary:
                directory = Path(temporary)
                runtime._rotating_handler = partial(runtime._rotating_handler, directory=directory)
                config = load_settings()
                config['logging'] = {{'level':'INFO', 'max_size_mb':1, 'backup_count':2}}
                path = directory / 'settings.yaml'
                path.write_text(yaml.safe_dump(config))
                config = load_settings(path)
                try:
                    configure_logging({component!r}, config)
                    handler, = [handler for handler in logging.getLogger().handlers
                                if isinstance(handler, runtime.RotatingFileHandler)]
                    assert handler.maxBytes == 1024 ** 2 and handler.backupCount == 2
                    log = Path(handler.baseFilename)
                    log.with_name(log.name + '.2').write_text('oldest-backup-marker')
                    for _ in range(3):
                        handler.stream.write(' ' * (handler.maxBytes - 1 - log.stat().st_size))
                        handler.flush()
                        event({component!r}, 'started')
                finally:
                    logging.shutdown()
                files = list(directory.glob('{component}.log*'))
                assert all('oldest-backup-marker' not in path.read_text() for path in files)
                assert 'event=started' in log.read_text()
                print(json.dumps({{path.name: path.stat().st_size for path in files}}))
        """))
        assert set(result) == {component + suffix for suffix in ('.log', '.log.1', '.log.2')}
        assert all(0 < size <= 1024 ** 2 for size in result.values())


def test_SR_003_proxy_write_failure_does_not_disable_public_access_or_private_denial(
    scout_stack: ScoutStack,
) -> None:
    """Real ENOSPC stream in existing proxy; retain and restore prior log file."""
    with helper_changes(scout_stack.environment):
        _exercise_proxy_write_failure(scout_stack)


def _exercise_proxy_write_failure(scout_stack: ScoutStack) -> None:
    prepare = """
        from pathlib import Path
        log = Path('/var/log/scout/proxy.log')
        retained = log.with_name('proxy.log.failure-test-retained')
        assert not retained.exists() and not log.is_symlink()
        log.rename(retained)
        log.symlink_to('/dev/full')
    """
    scout_stack.exec_proxy(prepare)
    try:
        scout_stack.compose('up', '-d', '--force-recreate', '--wait', 'proxy')
        scout_stack.exec_firewall(r"""
            import socket, ssl
            for host in ('127.0.0.1', 'example.com'):
                with socket.create_connection((scout_network['proxy_address'], 3128), timeout=10) as connection:
                    connection.sendall(f'CONNECT {host}:443 HTTP/1.1\r\nHost: {host}\r\n\r\n'.encode())
                    if host == '127.0.0.1':
                        try:
                            assert not connection.recv(4096)
                        except ConnectionResetError:
                            pass
                    else:
                        assert b' 200 ' in connection.recv(4096)
                        with ssl.create_default_context().wrap_socket(connection, server_hostname=host) as tls:
                            assert tls.getpeercert()
        """)
        logs = scout_stack.compose('logs', '--no-log-prefix', 'proxy')
        assert 'scout logging write failed' in logs
        assert 'event=private_destination' in logs
        assert '/dev/full' not in logs and 'Traceback' not in logs
    finally:
        scout_stack.exec_proxy("""
            from pathlib import Path
            log = Path('/var/log/scout/proxy.log')
            assert log.is_symlink() and str(log.readlink()) == '/dev/full'
            log.unlink()
            log.with_name('proxy.log.failure-test-retained').rename(log)
        """)
        scout_stack.compose('up', '-d', '--force-recreate', '--wait', 'proxy')
