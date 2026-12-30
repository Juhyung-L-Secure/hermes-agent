"""Private, per-launch channel to the controller that started this mission."""

from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
import json
import logging
import socket
import threading
from typing import TYPE_CHECKING, TypedDict, Unpack

from agent.memory_provider import spawn_context_thread


if TYPE_CHECKING:
    from ..scout_runtime.hermes import Task


class ControlEvent(TypedDict, total=False):
    hello: str
    report_ready: str
    phase: str
    applied: int
    rejected: int
    revision: int
    tasks: list["Task"]


logger = logging.getLogger(__name__)
_FRAME_LIMIT = 8 * 1024 * 1024


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError('Duplicate control field.')
    return value


class ControlStream:
    def __init__(self, connection: socket.socket, nonce: str) -> None:
        self._connection = connection
        self._ready = threading.Condition()
        self._closing = False
        self._outgoing: list[ControlEvent] = []
        self.publish(hello=nonce)
        self._writer = spawn_context_thread(self._send, name='scout-control-writer')
        self._writer.start()

    def publish(self, **event: Unpack[ControlEvent]) -> None:
        with self._ready:
            if self._closing:
                return
            if 'tasks' in event:
                self._outgoing = [frame for frame in self._outgoing if 'tasks' not in frame]
            if len(self._outgoing) < 16:
                self._outgoing.append(event)
                self._ready.notify()
                return
        self._disconnect()

    def _disconnect(self) -> None:
        with self._ready:
            self._closing = True
            self._outgoing.clear()
            self._ready.notify()
        with suppress(OSError):
            self._connection.shutdown(socket.SHUT_RDWR)

    def _send(self) -> None:
        try:
            while True:
                with self._ready:
                    self._ready.wait_for(lambda: self._outgoing or self._closing)
                    if not self._outgoing:
                        return
                    event = self._outgoing.pop(0)
                data = json.dumps(event, ensure_ascii=False, separators=(',', ':')).encode() + b'\n'
                if len(data) > _FRAME_LIMIT:
                    break
                self._connection.sendall(data)
        except (OSError, UnicodeError):
            logger.debug('Scout control writer unavailable.')
        finally:
            self._disconnect()

    def listen(self, receive: Callable[[int, str], None]) -> None:
        spawn_context_thread(self._read, name='scout-control-reader', args=(receive,)).start()

    def _read(self, receive: Callable[[int, str], None]) -> None:
        try:
            with self._connection.makefile('rb') as incoming:
                while line := incoming.readline(_FRAME_LIMIT + 1):
                    if len(line) > _FRAME_LIMIT or not line.endswith(b'\n'):
                        break
                    event = json.loads(line.decode(), object_pairs_hook=_object)
                    match event:
                        case {'change': int(revision), 'goal': str(goal)} if (
                                len(event) == 2 and type(revision) is int and revision > 0):
                            goal.encode()
                            if goal.strip():
                                receive(revision, goal)
                            else:
                                self.publish(rejected=revision)
                        case _:
                            break
        except (ValueError, OSError, RecursionError):
            logger.debug('Scout control reader unavailable.')
        finally:
            self._disconnect()

    def close(self) -> None:
        with self._ready:
            self._closing = True
            self._ready.notify()
        self._writer.join(timeout=0.25)
        if self._writer.is_alive():
            self._disconnect()


@contextmanager
def control_stream(nonce: str | None) -> Generator[ControlStream | None, None, None]:
    if nonce is None:
        yield None
        return
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.setblocking(False)
        try:
            connection.connect('/tmp/scout-control/control.sock')
        except OSError:
            logger.warning('Scout control channel unavailable. Continuing research.')
            yield None
            return
        connection.setblocking(True)
        stream = ControlStream(connection, nonce)
        try:
            yield stream
        finally:
            stream.close()
