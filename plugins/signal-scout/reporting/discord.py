from dataclasses import dataclass
import json
import logging
import math
import re
import subprocess
import sys
import threading
import time
from typing import IO, TypedDict, cast


logger = logging.getLogger(__name__)
_LOG_DRAIN = 1
_VERBOSE_CONSOLE_DRAIN = 2
_EXIT_RESERVE = 0.5
_HTTP_TIMEOUT = 3.0
_SENDER_STARTUP = 3.0


@dataclass(frozen=True, repr=False)
class Destination:
    token: str
    channel: str
    expires_at: float

    def __post_init__(self) -> None:
        if (not isinstance(self.token, str) or not re.fullmatch(r'[A-Za-z0-9._-]+', self.token)
                or not isinstance(self.channel, str) or not re.fullmatch(r'[1-9][0-9]*', self.channel)
                or type(self.expires_at) not in (int, float) or not math.isfinite(self.expires_at)):
            raise ValueError('Invalid Discord destination.')


class _PostBody(TypedDict, total=False):
    json: dict[str, object]
    data: dict[str, str]
    files: dict[str, tuple[str, bytes, str]]


def _post(token: str, channel: str, text: str, outcome: str | None) -> int:
    import httpx

    url = f'https://discord.com/api/v10/channels/{channel}/messages'
    body: _PostBody
    payload: dict[str, object] = {'allowed_mentions': {'parse': []}, 'flags': 4}
    if outcome is None and len(text.encode('utf-16-le')) <= 4000:
        body = {'json': dict(payload, content=text)}
    else:
        name = 'dashboard.md' if outcome is None else 'report.md'
        payload['content'] = 'Scout dashboard' if outcome is None else f'Scout research {outcome}.'
        payload['attachments'] = [{'id': 0, 'filename': name}]
        body = {'data': {'payload_json': json.dumps(payload)},
                'files': {'files[0]': (name, text.encode('utf-8'), 'text/markdown')}}
    headers = {'Authorization': f'Bot {token}',
               'User-Agent': f'DiscordBot (https://www.python-httpx.org, {httpx.__version__})'}
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=_HTTP_TIMEOUT) as client:
        with client.stream('POST', url, headers=headers, **body) as response:
            if response.is_success:
                return 0
            return {401: 2, 403: 2, 404: 2, 429: 3, 413: 4}.get(response.status_code, 5)


class Delivery:
    def __init__(self, destination: Destination, *, verbose: bool = False) -> None:
        self._destination = destination
        self._reserve = _LOG_DRAIN + (_VERBOSE_CONSOLE_DRAIN if verbose else 0) + _EXIT_RESERVE
        self._deadline = time.monotonic() + (destination.expires_at - time.time()) - self._reserve
        self._condition = threading.Condition()
        self._pending: tuple[str, str | None] | None = None
        self._active: tuple[subprocess.Popen[bytes], str | None] | None = None
        self._closed = False
        self._worker: threading.Thread | None = None

    def stop_after(self, grace: float) -> None:
        self._deadline = min(self._deadline, time.monotonic() + grace - self._reserve)

    def offer(self, text: str, outcome: str | None = None) -> None:
        with self._condition:
            if self._closed:
                return
            if self._worker is None:
                worker = threading.Thread(target=self._run, name='scout-discord', daemon=True)
                worker.start()
                self._worker = worker
            replaced = self._pending is not None
            self._pending = (text, outcome)
            self._condition.notify()
        if replaced:
            logger.warning('Scout Discord dashboard skipped. A newer report is ready.')

    def close(self, deadline: float) -> None:
        with self._condition:
            self._closed = True
            self._deadline = min(self._deadline, deadline)
            active = self._active
            self._condition.notify()
        if self._worker is None:
            return
        try:
            if active and active[1] is None:
                grace = min(0.35, (self._deadline - time.monotonic()) / 4)
                try:
                    active[0].wait(timeout=max(0, grace))
                except subprocess.TimeoutExpired:
                    active[0].kill()
            self._worker.join(timeout=max(0, self._deadline - time.monotonic()))
        finally:
            if self._worker.is_alive():
                with self._condition:
                    active = self._active
                if active:
                    active[0].kill()
                logger.warning('Scout Discord delivery unconfirmed at shutdown.')

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._pending is not None or self._closed)
                if self._pending is None:
                    return
                text, outcome = self._pending
                self._pending = None
            try:
                error = self._send(text, outcome)
            except Exception:
                error = 'sender unavailable'
            if error:
                logger.warning('Scout Discord %s delivery unconfirmed (%s).',
                               'dashboard' if outcome is None else 'report', error)

    def _send(self, text: str, outcome: str | None) -> str | None:
        message = json.dumps([self._destination.token, self._destination.channel, text, outcome]).encode()
        if time.monotonic() >= self._deadline:
            return 'deadline reached'
        child = subprocess.Popen([sys.executable, __file__], stdin=subprocess.PIPE,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            with self._condition:
                if outcome is None and self._closed:
                    return 'mission ended'
                self._active = child, outcome
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                return 'deadline reached'
            child.communicate(message, timeout=min(remaining, _SENDER_STARTUP + _HTTP_TIMEOUT))
            if child.returncode:
                return {2: 'check bot and channel access', 3: 'rate limited', 4: 'attachment too large',
                        5: 'request rejected', -9: 'send interrupted'}.get(child.returncode, 'sender failed')
        except subprocess.TimeoutExpired:
            return 'timed out'
        finally:
            with self._condition:
                self._active = None
            if child.poll() is None:
                child.kill()
                child.wait(timeout=0.2)
            cast(IO[bytes], child.stdin).close()


if __name__ == '__main__':
    try:
        raise SystemExit(_post(*json.load(sys.stdin)))
    except Exception:
        raise SystemExit(1) from None
