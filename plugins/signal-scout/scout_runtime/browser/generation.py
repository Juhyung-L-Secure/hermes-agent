import json
import logging
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
from typing import NotRequired, TypedDict

import psutil

from browser.supervisor import SUPERVISOR_REGISTRY
from gateway import status
from hermes_cli.config import DEFAULT_CONFIG
from hermes_sdk.providers import interrupted
from terminal_backends.process_registry import ProcessRegistry


logger = logging.getLogger(__name__)
_DRIVER = '/usr/local/bin/agent-browser'


class _NativeResponse(TypedDict):
    success: bool
    error: NotRequired[str]
    data: NotRequired[dict[str, object]]


class GenerationHelper:
    def __init__(self, task: str, endpoint: str) -> None:
        self.task, self.endpoint = task, endpoint
        self.retired = threading.Event()
        self.finished = threading.Event()

    def start(self, *, wait: bool = False) -> None:
        if wait:
            self._start()
        else:
            threading.Thread(target=self._start, daemon=True, name='scout-generation-helper').start()

    def _start(self) -> None:
        try:
            if not self.retired.is_set():
                SUPERVISOR_REGISTRY.get_or_start(self.task, self.endpoint)
                if self.retired.is_set():
                    SUPERVISOR_REGISTRY.stop(self.task)
        except Exception:
            logger.exception('Browser generation helper unavailable generation_task=%s', self.task)
        finally:
            self.finished.set()

    def retire(self) -> None:
        self.retired.set()
        threading.Thread(target=SUPERVISOR_REGISTRY.stop, args=(self.task,), daemon=True,
                         name='scout-retire-generation').start()


def _owns_daemon(pid: int, directory: Path) -> bool:
    process = psutil.Process(pid)
    return process.exe() == _DRIVER and process.environ().get('AGENT_BROWSER_SOCKET_DIR') == str(directory)


class NativeBrowser:
    def __init__(self, endpoint: str) -> None:
        self.endpoint = endpoint
        self.helper: GenerationHelper | None = None
        self.directory: Path | None = None
        self._lock = threading.Lock()
        self._closed = False

    def command(self, name: str, args: list[str], *, timeout: float) -> _NativeResponse:
        with self._lock:
            if self._closed:
                raise RuntimeError('Native browser session closed.')
            if interrupted():
                return {'success': False, 'error': 'Interrupted'}
            if name != 'close' and self.helper is not None:
                self.helper.start(wait=True)
                if self.helper.retired.is_set():
                    raise RuntimeError('Native browser session retired.')
            if self.directory is None:
                self.directory = Path(tempfile.mkdtemp(prefix='agent-browser-', dir='/tmp'))
            directory = str(self.directory)
            env = {
                'HOME': directory,
                'AGENT_BROWSER_SOCKET_DIR': directory,
                'AGENT_BROWSER_IDLE_TIMEOUT_MS': str(DEFAULT_CONFIG['browser']['inactivity_timeout'] * 1000),
            }
            # The daemon can inherit stdout and keep a pipe open after the CLI exits.
            with tempfile.TemporaryFile(dir=directory) as output:
                try:
                    process = subprocess.run(
                        [_DRIVER, '--cdp', self.endpoint, '--json', name, *args],
                        stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                        env=env, cwd=directory, timeout=timeout,
                    )
                    output.seek(0)
                    result = json.load(output)
                except subprocess.TimeoutExpired:
                    return {'success': False, 'error': 'Browser command timed out.'}
                except (OSError, ValueError):
                    return {'success': False, 'error': 'Browser command unavailable.'}
            if (not isinstance(result, dict) or type(result.get('success')) is not bool
                    or (process.returncode and result['success'])):
                return {'success': False, 'error': 'Invalid browser command response.'}
            return result

    def close(self) -> None:
        with self._lock:
            self._closed = True
            directory, self.directory = self.directory, None
        if directory is None:
            return
        try:
            for path in directory.glob('*.pid'):
                pid = int(path.read_text().strip())
                started = status.get_process_start_time(pid)
                if started is not None:
                    if _owns_daemon(pid, directory):
                        ProcessRegistry._terminate_host_pid(pid, started)
                    else:
                        logger.warning('Refused to stop an unrelated native browser daemon.')
        except (OSError, ValueError, psutil.Error):
            logger.warning('Could not verify the native browser daemon for cleanup.')
        finally:
            shutil.rmtree(directory, ignore_errors=True)
