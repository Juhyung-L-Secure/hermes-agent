from dataclasses import dataclass, field
import logging
from typing import TYPE_CHECKING, cast

from ._cdp import EVIDENCE_WORLD, _DocumentKey, _ProtocolError
from ._errors import BrowserFailure, ControlUnavailable, OwnershipFailure, RequestRevoked
from .facts import Intent


if TYPE_CHECKING:
    from .mouse import View, Viewport
    from .results import BrowserResult
    from .session import BrowserSession, _Binding, _Frame


logger = logging.getLogger(__name__)
PAGE_OBSERVATION = object()
UNAVAILABLE = 'Selected page observation is unavailable. A later request may refresh the view.'
_OBSERVER = r'''
(() => {
    if (globalThis.top !== globalThis || globalThis.__scoutPageChanges) return;
    const records = [];
    const id = `${Date.now()}:${Math.random()}`;
    let occurrence = 0;
    let sequence = 0;
    let retained = 0;
    let viewportVersion = 0;
    const invalidate = () => ++viewportVersion;
    addEventListener('scroll', invalidate, true);
    addEventListener('resize', invalidate);
    visualViewport?.addEventListener('scroll', invalidate);
    visualViewport?.addEventListener('resize', invalidate);
    document.addEventListener('visibilitychange', invalidate);
    globalThis.__scoutView = () => [id, occurrence, viewportVersion];
    const roles = ('button checkbox combobox link listbox menuitem menuitemcheckbox menuitemradio ' +
        'option radio searchbox slider spinbutton switch tab textbox treeitem').split(' ');
    const control = ['a', 'area[href]', 'button', 'input:not([type=hidden i])', 'select', 'option',
        'textarea', 'summary', '[contenteditable]:not([contenteditable=false i])', '[onclick]',
        '[tabindex]', ...roles.map(role => `[role~="${role}" i]`)].join(',');
    const compact = text => (text || '').trim().replace(/\s+/g, ' ').slice(0, 160);
    const plain = text => text.replace(/@(?=s\d)/gi, '\\u0040');
    const describe = node => {
        if (node.nodeType === Node.TEXT_NODE) {
            if (node.parentElement?.closest('script, style')) return 'text';
            const text = compact(node.data);
            return text ? `text ${JSON.stringify(text)}` : 'text';
        }
        if (!(node instanceof Element)) return node.nodeName;
        const role = node.getAttribute('role')?.toLowerCase();
        const tag = roles.includes(role) ? role : node.localName === 'a' ? 'link' : node.localName;
        if (node.matches('script, style, template')) return tag;
        const label = compact(node.getAttribute('aria-label') || node.getAttribute('alt') ||
            node.textContent || node.getAttribute('placeholder') || node.getAttribute('title'));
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
    const affected = mutation => {
        const target = mutation.target;
        const parent = target instanceof Element ? target : target.parentElement;
        const owner = parent?.closest(control);
        const nodes = new Set(owner ? [owner] : []);
        const restyled = (mutation.attributeName === 'class' || mutation.attributeName === 'style') &&
            target !== document.documentElement && target !== document.body && target.childElementCount > 0;
        const revealed = mutation.type === 'attributes' && (
            (mutation.attributeName === 'hidden' && !target.hidden) ||
            (mutation.attributeName === 'aria-hidden' && target.getAttribute('aria-hidden') !== 'true') ||
            (mutation.attributeName === 'open' && target.open));
        for (const added of revealed || restyled ? [target] : mutation.addedNodes) {
            if (!(added instanceof Element)) continue;
            if (added.matches(control)) nodes.add(added);
            for (const child of added.querySelectorAll(control)) {
                if (restyled && !child.checkVisibility({visibilityProperty: true, opacityProperty: true})) continue;
                nodes.add(child);
                if (nodes.size > 256) break;
            }
            if (nodes.size > 256) break;
        }
        return [...nodes];
    };
    const collect = mutations => {
        for (const mutation of mutations) {
            const nodes = affected(mutation);
            const text = plain(mutationText(mutation));
            const direct = text.length <= 512 && nodes.length === 1 && (
                (mutation.type === 'attributes' && nodes[0] === mutation.target) ||
                (mutation.addedNodes.length === 1 && nodes[0] === mutation.addedNodes[0]));
            records.push([++sequence, text.slice(0, 512), nodes, direct]);
            retained += nodes.length;
            while (records.length > 256 || retained > 256) retained -= records.shift()[2].length;
        }
    };
    const observer = new MutationObserver(collect);
    observer.observe(document, {childList: true, characterData: true, attributes: true, subtree: true});
    addEventListener('pageshow', event => {
        if (event.isTrusted && event.persisted) {
            occurrence += 1;
            sequence = 0;
            retained = 0;
            records.length = 0;
            observer.takeRecords();
        }
    });
    const live = node => node?.isConnected && node.ownerDocument === document &&
        !(node instanceof HTMLLabelElement) && node.matches(control);
    globalThis.__scoutChangedNode = (number, index) => {
        const node = records[number - records[0]?.[0]]?.[2][index];
        return live(node) ? node : null;
    };
    globalThis.__scoutPageChanges = (after = Infinity) => {
        collect(observer.takeRecords());
        const controls = new Map();
        const changedControl = node => {
            if (!live(node)) return null;
            if (!controls.has(node)) controls.set(node, [controls.size, plain(describe(node)).slice(0, 512)]);
            return controls.get(node);
        };
        const changes = records.filter(([number]) => number > after).map(([number, text, nodes, direct]) =>
            [number, text, nodes.map(changedControl), direct]);
        return {id: `${id}:${occurrence}`, sequence, records: changes, blank: location.href === 'about:blank'};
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
    target_id: str | None = None
    link_fingerprints: tuple[bytes, ...] = field(default=(), repr=False)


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
    pending_viewport: bool = False


@dataclass(frozen=True)
class _Control:
    identity: int
    label: str


@dataclass(frozen=True)
class _Change:
    number: int
    text: str
    controls: tuple[_Control | None, ...]
    direct: bool


def _changed_control(value: object) -> _Control | None:
    if value is None:
        return None
    if (not isinstance(value, list) or len(value) != 2 or type(value[0]) is not int
            or not 0 <= value[0] < 256 or not isinstance(value[1], str) or len(value[1]) > 512):
        raise BrowserFailure('Invalid selected page control.')
    return _Control(value[0], value[1])


def _change(record: object, number: int) -> _Change:
    if (not isinstance(record, list) or len(record) != 4 or type(record[0]) is not int
            or record[0] != number or not isinstance(record[1], str) or len(record[1]) > 512
            or not isinstance(record[2], list) or len(record[2]) > 256 or type(record[3]) is not bool):
        raise BrowserFailure('Invalid selected page observation.')
    return _Change(number, record[1], tuple(_changed_control(item) for item in record[2]), record[3])


def _read(session: "BrowserSession", root: "_Frame", after: int | None = None) -> tuple[str, int, list[_Change], bool]:
    expression = f'globalThis.__scoutPageChanges?.({after if after is not None else ""})'
    state = session._evaluate(root, expression, intent=Intent.READ).get('value')
    if (not isinstance(state, dict) or not isinstance(state.get('id'), str) or not state['id']
            or type(state.get('blank')) is not bool):
        raise BrowserFailure('Selected page observer is unavailable.')
    sequence, records = state.get('sequence'), state.get('records')
    if (type(sequence) is not int or sequence < 0 or not isinstance(records, list)
            or len(records) > min(sequence, 256)):
        raise BrowserFailure('Invalid selected page observations.')
    changes = [_change(record, number) for number, record in enumerate(records, sequence - len(records) + 1)]
    return state['id'], sequence, changes, state['blank']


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


def mark_baseline(session: "BrowserSession", root: "_Frame", key: _DocumentKey) -> _Cursor | None:
    """Publish this cursor only if the action delivers its full text capture."""
    try:
        enroll(session, root)
        identity, sequence, _, _ = _read(session, root)
    except (OwnershipFailure, RequestRevoked, ControlUnavailable):
        raise
    except Exception:
        logger.warning('Selected page change baseline unavailable', exc_info=True)
        return None
    document = _Document(session._browser.generation, session._target, key, identity)
    cursor = session._page_cursor
    if cursor is not None and cursor.document == document:
        return cursor
    return _Cursor(document, sequence, pending_viewport=True)


def _control(session: "BrowserSession", root: "_Frame", key: _DocumentKey,
             number: int, index: int) -> "_Binding | None":
    expression = f'globalThis.__scoutChangedNode({number}, {index})'
    obj = session._evaluate(root, expression, value=False, intent=Intent.READ).get('objectId')
    if not obj:
        return None
    try:
        node = session._command('DOM.describeNode', {'objectId': obj}, root.session)['node']['backendNodeId']
    except _ProtocolError as error:
        if error.stale:
            return None
        raise
    finally:
        session._command('Runtime.releaseObject', {'objectId': obj}, root.session)
    if type(node) is not int or node <= 0:
        raise BrowserFailure('Invalid selected page control.')
    return session._binding(session._target, key.frame, root, node)


def _describe(session: "BrowserSession", records: list[_Change], current: list[_Change],
              bindings: "dict[int, _Binding]") -> tuple[str, ...]:
    if not bindings:
        return tuple(change.text for change in records)
    refs = {binding: ref for ref, binding in session._refs.items()}
    live = {(change.number, i) for change in current for i, control in enumerate(change.controls) if control is not None}
    descriptions = []
    for change in records:
        text = change.text
        for i, control in enumerate(change.controls):
            if control is None or (change.number, i) not in live or control.identity not in bindings:
                continue
            ref = session._reference(bindings[control.identity], refs)
            if change.direct:
                text = f'{text[:-1]} [{ref}]'
            else:
                text += f'\n- {control.label} [{ref}]'
        descriptions.append(text)
    return tuple(descriptions)


def _viewport(session: "BrowserSession", root: "_Frame", key: _DocumentKey) -> tuple[bytes | None, str | None]:
    if session._permissions.get('screenshot') != 'allowed':
        return None, 'Browser screenshot permission blocks viewport capture.'
    try:
        return session._capture(root, key), None
    except (OwnershipFailure, RequestRevoked):
        raise
    except Exception:
        return None, 'The current page viewport could not be captured.'


def collect_page(session: "BrowserSession") -> PageObservation | None:
    target = session._target
    key, root = _root(session, target)
    enroll(session, root)
    cursor = session._page_cursor
    after = cursor.sequence if cursor is not None and cursor.document.key == key else None
    identity, sequence, records, blank = _read(session, root, after)
    document = _Document(session._browser.generation, target, key, identity)
    unchanged = cursor is not None and cursor.document == document
    if unchanged and sequence < cursor.sequence:
        raise BrowserFailure('Selected page observation moved backwards.')
    missed = unchanged and cursor.sequence < sequence - len(records)
    notes = []
    if missed:
        notes.append('Some page changes expired before delivery. The view has been refreshed.')
    if (cursor is not None and cursor.document.generation == document.generation
            and cursor.document.target == document.target and cursor.document.key.session != key.session):
        notes.append('The browser connection changed between observations. The view has been refreshed.')

    page = None
    png = None
    new_page = not unchanged and (cursor is not None or not blank)
    viewport = new_page or (unchanged and cursor.pending_viewport)
    if viewport or missed:
        if session._evaluate(root, 'document.readyState', intent=Intent.READ)['value'] not in ('interactive', 'complete'):
            raise BrowserFailure('Selected page is changing.')
        if viewport:
            png, warning = _viewport(session, root, key)
            if warning:
                notes.append(warning)
        if new_page or missed:
            page = session._page(target, observed_root=root)
            if page.key != key or page.ready_state == 'loading':
                raise BrowserFailure('Selected page is changing.')
        session._browser.verify_control()

    pending = records if unchanged and not missed else []
    latest = {control.identity: (change.number, index) for change in pending
              for index, control in enumerate(change.controls) if control is not None}
    bindings = {control_id: binding for control_id, slot in latest.items()
                if (binding := _control(session, root, key, *slot)) is not None}

    final_key, final_root = _root(session, target)
    final_identity, _, current, _ = _read(session, final_root, after if bindings else None)
    if final_key != key or final_identity != identity:
        raise BrowserFailure('Selected page changed during observation.')
    if session._view is not None and session._view.held is not None:
        session._view.verify(session, current=(final_key, final_root))
    changes = _describe(session, pending, current, bindings)
    session._page_cursor = _Cursor(document, sequence)
    if page is not None or png or changes or notes:
        note = ' '.join(notes) or None
        return PageObservation(page.snapshot if page else None, png, changes, note, target_id=target,
                               link_fingerprints=page.link_fingerprints if page else (),
                               viewport=cast("View", session._view).public() if png else None)
    return None
