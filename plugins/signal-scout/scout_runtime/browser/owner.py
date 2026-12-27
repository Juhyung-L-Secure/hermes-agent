
from datetime import datetime, timezone
import json
import logging
import os
import socket
import threading
import time
import uuid
from typing import TYPE_CHECKING, Literal, NotRequired, Self, TypedDict

from .control import discover
from ._errors import OwnershipFailure
from .recovery import RecoveryClient
from .generation import GenerationHelper, NativeBrowser
from .sandbox import startup_sandbox
from ..runtime_logging import event
from ..network.urls import validate_url


if TYPE_CHECKING:
    from ..settings import ScoutSettings
    from .lifetime import _RequestBrowser
    from .session import BrowserSession


class SelectedPage(TypedDict):
    url: str | None
    observed_at: str | None
    state: Literal['unavailable', 'last_known', 'current']
    recovering: NotRequired[bool]


class Browser:
    """Use native Hermes CDP against the host-owned disposable browser only."""

    def __init__(self, config: "ScoutSettings") -> None:
        self.settings = config
        self.task = "scout-" + uuid.uuid4().hex
        self.ready = False
        self.failed = False
        self._session: BrowserSession | None = None
        self.endpoint = os.environ.get("BROWSER_CDP_URL", "")
        self.recovery, self.generation = RecoveryClient.from_environment(config)
        self.sandbox_status: str | None = None
        self._native: NativeBrowser | None = NativeBrowser(self.endpoint)
        self._generation_helper: GenerationHelper | None = None

    def verify_control(self) -> None:
        """Reject unavailable or stale discovery before any sandbox/navigation work."""
        network = self.settings["scout_network"]
        actual = discover(network["browser_address"], network["relay_port"],
                          self.settings["scout_lifecycle"]["control_connect_timeout"])
        if actual != self.endpoint:
            raise OwnershipFailure("Browser ownership verification failed.")

    @property
    def _bootstrap(self) -> NativeBrowser:
        native = self._native
        if native is None:
            raise RuntimeError("Native bootstrap session was retired after browser replacement.")
        return native

    def command(self, name: str, *args: str) -> dict[str, object]:
        """Invoke the pinned driver for trusted operator commands."""
        if self.failed:
            raise RuntimeError("Browser control unavailable.")
        if not self.ready:
            raise RuntimeError("Browser sandbox has not been verified.")
        result = self._bootstrap.command(name, list(args), timeout=self.settings["browser"]["command_timeout"])
        if result.get("success"):
            return result.get("data", {})
        error = str(result.get("error", "")).lower()
        # Pinned native CDP transport loss is terminal even if HTTP discovery remains live.
        if any(reason in error for reason in ("cdp response channel closed",
                "failed to send cdp command:", "cdp websocket connect failed:")):
            self.failed = True
            raise RuntimeError("Browser control unavailable.")
        try:
            self.verify_control()
        except Exception:
            self.failed = True
            raise RuntimeError("Browser control unavailable.") from None
        if "timeout" in error or "timed out" in error:
            self.failed = True
        raise RuntimeError("Browser command failed.")

    def start(self) -> Self:
        """Require actual namespace and seccomp status from Chromium's internal page."""
        try:
            self.sandbox_status = startup_sandbox(self)
            self._generation_helper = GenerationHelper(self.task, self.endpoint)
            self._bootstrap.helper = self._generation_helper
            self._generation_helper.start(wait=True)
            self.ready = True
            event("scout", "sandbox_verified")
            return self
        except KeyboardInterrupt:
            self.close()
            raise
        except Exception:
            self.close()
            event("scout", "sandbox_failed", "WARNING")
            raise RuntimeError("Chromium sandbox unavailable.") from None

    def navigate(self, url: str) -> dict[str, object]:
        """Validate raw URL input, then let proxy enforce every connection destination."""
        if not self.ready:
            raise RuntimeError("Browser sandbox has not been verified.")
        try:
            validate_url(url)
        except ValueError:
            event("scout", "invalid_url", "WARNING")
            raise
        try:
            result = self.command("open", url)
        except RuntimeError:
            event("scout", "navigation_failed", "WARNING")
            raise RuntimeError("Navigation failed.") from None
        event("scout", "navigation_allowed")
        return result

    def session(self, target_id: str | None = None) -> "BrowserSession":
        """Bind one cached action session to the original selected page."""
        if self._session is None:
            from .session import BrowserSession

            self._session = BrowserSession(self)
            self._session._bind(target_id)
        elif target_id is not None and target_id != self._session._selected:
            raise ValueError("Invalid trusted browser gate binding.")
        return self._session

    def observe_selected_page(self, timeout: float) -> SelectedPage:
        from websockets.sync.client import connect

        unavailable: SelectedPage = {'url': None, 'observed_at': None, 'state': 'unavailable'}
        root = self._session
        if root is None or not self.ready or self.failed:
            return unavailable
        owner = root._requests
        lock = owner.lock if owner is not None else threading.Lock()
        deadline = time.monotonic() + timeout
        connection = None
        try:
            if not lock.acquire(timeout=max(0, deadline - time.monotonic())):
                raise TimeoutError('Selected-page owner busy.')
            try:
                identity = self.endpoint, self.generation, root._selected
                active = owner is not None and owner.active is not None
                recovering = owner is not None and bool(owner.repair_pending or owner.remote_pending)
            finally:
                lock.release()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Selected-page deadline reached.')
            connection = connect(identity[0], open_timeout=remaining, close_timeout=remaining, proxy=None, max_size=2**20)
            connection.socket.settimeout(max(0.001, deadline - time.monotonic()))
            connection.send(json.dumps({'id': 1, 'method': 'Target.getTargets'}))
            while True:
                packet = json.loads(connection.recv(timeout=max(0, deadline - time.monotonic())))
                if packet.get('id') != 1:
                    continue
                target = next(target for target in packet['result']['targetInfos'] if target['targetId'] == identity[2])
                if not isinstance(target['url'], str):
                    raise ValueError('Invalid selected-page URL.')
                if not lock.acquire(timeout=max(0, deadline - time.monotonic())):
                    raise TimeoutError('Selected-page publication busy.')
                try:
                    if identity != (self.endpoint, self.generation, root._selected) or root._requests is not owner:
                        return unavailable
                    active |= owner is not None and owner.active is not None
                finally:
                    lock.release()
                return {'url': target['url'], 'observed_at': datetime.now(timezone.utc).isoformat(),
                        'state': 'last_known' if active else 'current', 'recovering': recovering}
        except Exception:
            logging.getLogger(__name__).warning('Scout report selected-page observation failed', exc_info=True)
            return unavailable
        finally:
            if connection is not None:
                try:
                    connection.socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                connection.socket.close()

    def close(self) -> None:
        """Release native session transport; host lifecycle removes browser/profile."""
        self.ready = False
        try:
            if self._session is not None:
                self._session._disconnect()
        finally:
            if self._generation_helper is not None:
                self._generation_helper.retire()
            native, self._native = self._native, None
            if native is not None:
                native.close()
            self.failed = True
            event("scout", "closed")

    def accept_replacement(self, replacement: "_RequestBrowser") -> None:
        native, self._native = self._native, None
        self.endpoint, self.generation = replacement.endpoint, replacement.generation
        self.sandbox_status = replacement.sandbox_status
        previous = self._generation_helper
        helper = GenerationHelper(self.task + '-generation-' + str(self.generation), self.endpoint)
        self._generation_helper = helper
        if native is not None:
            threading.Thread(target=native.close, daemon=True, name='scout-retire-bootstrap').start()
        if previous is not None:
            previous.retire()
        helper.start()

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.close()
