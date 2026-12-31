from collections.abc import Callable
from dataclasses import dataclass
import json
import logging
import threading
import time
from typing import TYPE_CHECKING, Self, cast

from websockets.sync.client import connect


if TYPE_CHECKING:
    from ..mission import MissionControl
    from .lifetime import BrowserRequests, RequestAuthority
    from .results import BrowserResult


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Crash:
    generation: int
    target: str


@dataclass(frozen=True)
class CrashNotice:
    message: str
    session_lost: bool

    @classmethod
    def after(cls, result: "BrowserResult", previous: Self | None) -> Self:
        message = cast(str, result['reason'])
        lost = result['data'].get('recovery', {}).get('session_state_lost', False)
        if previous and previous.session_lost and not lost:
            message = 'Chrome restarted earlier. All tabs and session state from that browser were lost. ' + message
            lost = True
        return cls(message, lost)


class CrashMonitor:
    def __init__(self, requests: "BrowserRequests", control: "MissionControl",
                 on_terminal: "Callable[[RequestAuthority | None], object]") -> None:
        self.requests = requests
        self.control = control
        self.on_terminal = on_terminal
        self.browser = requests.session._browser
        self.timeout = self.browser.settings['scout_lifecycle']['control_connect_timeout']
        self.subscribed = threading.Event()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, name='scout-tab-crashes', daemon=True)

    def start(self) -> None:
        self.thread.start()
        self.subscribed.wait(self.timeout)

    def record(self, result: "BrowserResult") -> None:
        self.control.accept(result)
        if report := self.control.on_idle_crash:
            report(result['data'].get('recovery', {}).get('kind', 'unavailable'))

    def stop(self) -> None:
        self.stopped.set()
        if self.thread is not threading.current_thread():
            self.thread.join(self.browser.settings['scout_lifecycle']['shutdown_timeout'])

    def _current(self, generation: int) -> bool:
        return (not self.stopped.is_set() and not self.requests.closed and self.control.mode == 'research'
                and self.browser.ready and self.browser.generation == generation)

    def _run(self) -> None:
        while self._current(self.browser.generation):
            with self.requests.lock:
                generation, endpoint = self.browser.generation, self.browser.endpoint
            try:
                self.browser.verify_control()
                if self._current(generation):
                    self._listen(generation, endpoint)
            except Exception as error:
                if self._current(generation):
                    logger.warning('Tab crash monitor disconnected (%s). Retrying.', type(error).__name__)
                    self.stopped.wait(.5)

    def _listen(self, generation: int, endpoint: str) -> None:
        with connect(endpoint, proxy=None, open_timeout=self.timeout, close_timeout=.25,
                     ping_interval=None) as events:
            if not self._current(generation):
                return
            events.send(json.dumps({'id': 1, 'method': 'Target.setDiscoverTargets',
                                    'params': {'discover': True, 'filter': [{'type': 'page'}]}}))
            deadline = time.monotonic() + self.timeout
            while self._current(generation):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('Chrome did not acknowledge tab discovery.')
                try:
                    packet = json.loads(events.recv(timeout=min(.25, remaining)))
                except TimeoutError:
                    continue
                if packet.get('id') == 1:
                    if 'error' in packet or not isinstance(packet.get('result'), dict):
                        raise ValueError('Chrome declined tab discovery.')
                    deadline = float('inf')
                    self.subscribed.set()
                elif packet.get('method') == 'Target.targetCrashed':
                    target = packet['params']['targetId']
                    if isinstance(target, str) and target:
                        self.requests.dispatch(Crash(generation, target), on_terminal=self.on_terminal)
