from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from ._cdp import EVIDENCE_WORLD, _DocumentKey
from ._errors import BrowserFailure, OwnershipFailure, RequestRevoked
from .facts import Intent


if TYPE_CHECKING:
    from .mouse import View, Viewport
    from .results import BrowserResult
    from .session import BrowserSession, _Frame


PAGE_OBSERVATION = object()
UNAVAILABLE = 'Selected page observation is unavailable. A later request may refresh the view.'
_OBSERVER = r'''
(() => {
    if (globalThis.top !== globalThis || globalThis.__scoutPageChanges) return;
    const records = [];
    const id = `${Date.now()}:${Math.random()}`;
    let occurrence = 0;
    let sequence = 0;
    let viewportVersion = 0;
    const invalidate = () => ++viewportVersion;
    addEventListener('scroll', invalidate, true);
    addEventListener('resize', invalidate);
    visualViewport?.addEventListener('scroll', invalidate);
    visualViewport?.addEventListener('resize', invalidate);
    document.addEventListener('visibilitychange', invalidate);
    globalThis.__scoutView = () => [id, occurrence, viewportVersion];
    const compact = text => (text || '').trim().replace(/\s+/g, ' ').slice(0, 160);
    const describe = node => {
        if (node.nodeType === Node.TEXT_NODE) {
            if (node.parentElement?.closest('script, style')) return 'text';
            const text = compact(node.data);
            return text ? `text ${JSON.stringify(text)}` : 'text';
        }
        if (!(node instanceof Element)) return node.nodeName;
        const tag = node.localName === 'a' ? 'link' : node.localName;
        if (node.matches('script, style, template')) return tag;
        const label = compact(node.getAttribute('aria-label') || node.getAttribute('alt') || node.textContent);
        return label ? `${tag} ${JSON.stringify(label)}` : tag;
    };
    const listText = nodes => {
        const labels = [];
        for (let index = 0; index < Math.min(nodes.length, 4); index++) {
            labels.push(describe(nodes[index]));
        }
        if (nodes.length > 4) labels.push(`${nodes.length - 4} more nodes`);
        return labels.join(', ');
    };
    const mutationText = mutation => {
        if (mutation.type === 'characterData') return `Changed ${describe(mutation.target)}.`;
        if (mutation.type === 'attributes') {
            return `Changed attribute ${mutation.attributeName} on ${describe(mutation.target)}.`;
        }
        const added = listText(mutation.addedNodes);
        const removed = listText(mutation.removedNodes);
        if (added && removed) return `Replaced ${removed} with ${added}.`;
        return added ? `Added ${added}.` : `Removed ${removed}.`;
    };
    const collect = mutations => {
        for (const mutation of mutations) {
            records.push([++sequence, mutationText(mutation).slice(0, 512)]);
            if (records.length > 256) records.shift();
        }
    };
    const observer = new MutationObserver(collect);
    observer.observe(document, {childList: true, characterData: true, attributes: true, subtree: true});
    addEventListener('pageshow', event => {
        if (event.isTrusted && event.persisted) {
            occurrence += 1;
            sequence = 0;
            records.length = 0;
            observer.takeRecords();
        }
    });
    globalThis.__scoutPageChanges = () => {
        collect(observer.takeRecords());
        return {id: `${id}:${occurrence}`, sequence, records, blank: location.href === 'about:blank'};
    };
})()
'''


@dataclass(frozen=True)
class PageObservation:
    snapshot: str | None = None
    png: bytes | None = None
    changes: tuple[str, ...] = ()
    note: str | None = None
    failure: "BrowserResult | None" = None
    viewport: "Viewport | None" = None


@dataclass(frozen=True)
class _Document:
    generation: int
    target: str
    key: _DocumentKey
    observer: str


@dataclass(frozen=True)
class _Cursor:
    document: _Document
    sequence: int


def _read(session: "BrowserSession", root: "_Frame") -> tuple[str, int, list[tuple[int, str]], bool]:
    state = session._evaluate(root, 'globalThis.__scoutPageChanges?.()', intent=Intent.READ).get('value')
    if (not isinstance(state, dict) or not isinstance(state.get('id'), str) or not state['id']
            or type(state.get('blank')) is not bool):
        raise BrowserFailure('Selected page observer is unavailable.')
    sequence, records = state.get('sequence'), state.get('records')
    if (type(sequence) is not int or sequence < 0 or not isinstance(records, list) or len(records) > 256
            or len(records) > sequence or sequence and not records or any(
                not isinstance(record, list) or len(record) != 2 or type(record[0]) is not int
                or record[0] != position or not isinstance(record[1], str) or len(record[1]) > 512
                for position, record in enumerate(records, sequence - len(records) + 1))):
        raise BrowserFailure('Invalid selected page observations.')
    return state['id'], sequence, [(number, text) for number, text in records], state['blank']


def _root(session: "BrowserSession", target: str) -> "tuple[_DocumentKey, _Frame]":
    frames = session._frames(target, root_only=True).frames
    key = session._document_key(frames)
    return key, frames[key.frame]


def enroll(session: "BrowserSession", root: "_Frame") -> None:
    scripts = session._transport.owned.observers
    if root.session not in scripts:
        session._command('Page.enable', session=root.session)
        session._command('Page.addScriptToEvaluateOnNewDocument', {
            'source': _OBSERVER, 'worldName': EVIDENCE_WORLD, 'runImmediately': True,
        }, root.session, intent=Intent.READ)
        scripts.add(root.session)


def collect_page(session: "BrowserSession") -> PageObservation | None:
    target = session._target
    key, root = _root(session, target)
    enroll(session, root)
    identity, sequence, records, blank = _read(session, root)
    document = _Document(session._browser.generation, target, key, identity)
    cursor = session._page_cursor
    unchanged = cursor is not None and cursor.document == document
    missed = unchanged and bool(records) and cursor.sequence < records[0][0] - 1
    note = 'Some page changes expired before delivery. The view has been refreshed.' if missed else None
    if (cursor is not None and cursor.document.generation == document.generation
            and cursor.document.target == document.target and cursor.document.key.session != key.session):
        note = 'The browser connection changed between observations. The view has been refreshed.'

    snapshot = None
    png = None
    changes = ()
    if (cursor is None and not blank) or (cursor is not None and (not unchanged or missed)):
        if session._evaluate(root, 'document.readyState', intent=Intent.READ)['value'] not in ('interactive', 'complete'):
            raise BrowserFailure('Selected page is changing.')
        if not unchanged and session._permissions.get('screenshot') == 'allowed':
            try:
                png = session._capture(root, key)
            except (OwnershipFailure, RequestRevoked):
                raise
            except Exception:
                note = 'The current page viewport could not be captured.'
        elif not unchanged:
            note = note or 'Browser screenshot permission blocks viewport capture.'
        page = session._page(target, observed_root=root)
        if page.key != key or page.ready_state == 'loading':
            raise BrowserFailure('Selected page is changing.')
        snapshot = page.snapshot
        session._browser.verify_control()
    elif unchanged:
        if sequence < cursor.sequence:
            raise BrowserFailure('Selected page observation moved backwards.')
        changes = tuple(description for number, description in records if number > cursor.sequence)

    final_key, final_root = _root(session, target)
    if final_key != key or _read(session, final_root)[0] != identity:
        raise BrowserFailure('Selected page changed during observation.')
    if session._view is not None and session._view.held is not None:
        session._view.verify(session, current=(final_key, final_root))
    session._page_cursor = _Cursor(document, sequence)
    if snapshot is not None or changes or note:
        return PageObservation(snapshot, png, changes, note, viewport=cast("View", session._view).public() if png else None)
    return None
