import re
import time
from typing import TYPE_CHECKING

from ._errors import OwnershipFailure
from .facts import Intent


if TYPE_CHECKING:
    from .owner import Browser
    from .session import BrowserSession


_PROTECTIONS = tuple(re.compile(re.escape(label) + r'\s+Yes\b') for label in (
    'PID namespaces', 'Network namespaces', 'Seccomp-BPF sandbox',
))


def verify_sandbox(candidate: "BrowserSession") -> None:
    connection = candidate._transport
    deadline = time.monotonic() + connection.timeout
    connection.capture_deadline = deadline
    try:
        tabs = candidate._tabs()
        if not tabs:
            raise OwnershipFailure('Chromium has no owned page.')
        candidate._selected = tabs[0]['target_id']
        session = candidate._session(candidate._selected)
        candidate._command('Page.navigate', {'url': 'chrome://sandbox'}, session)
        while time.monotonic() < deadline:
            status = candidate._command('Runtime.evaluate', {
                'expression': "document.body?.innerText || ''",
                'returnByValue': True,
            }, session, intent=Intent.READ).get('result', {}).get('value', '')
            if all(protection.search(status) for protection in _PROTECTIONS):
                candidate._command('Page.navigate', {'url': 'about:blank'}, session)
                candidate._browser.sandbox_status = status
                return
            if 'PID namespaces' in status and 'Seccomp-BPF sandbox' in status:
                break
            time.sleep(0.05)
        raise OwnershipFailure('Chromium sandbox unavailable.')
    finally:
        connection.capture_deadline = None


def startup_sandbox(browser: "Browser") -> str | None:
    from .lifetime import RequestAuthority, _RequestBrowser
    from .session import BrowserSession

    timeout = min(browser.settings['scout_lifecycle']['startup_timeout'],
                  browser.settings['browser']['command_timeout'])
    authority = RequestAuthority('startup-sandbox', phase='sandbox', generation=browser.generation)
    private = _RequestBrowser(browser, authority)
    private.ready = True
    probe = BrowserSession(private)
    probe._authority = authority
    try:
        probe._connect(timeout=timeout)
        verify_sandbox(probe)
    finally:
        try:
            probe._disconnect()
        except BaseException:
            authority.revoke()
            raise
    return private.sandbox_status
