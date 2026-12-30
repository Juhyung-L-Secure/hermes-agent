"""Bounded browser observations for one foreground mission."""

from collections import deque
from collections.abc import Iterable, Iterator
import hashlib
import json
import re
from typing import TYPE_CHECKING, TypedDict, Unpack
from urllib.parse import urlsplit

from .settings import DEFAULT_REVIEW, ReviewSettings

if TYPE_CHECKING:
    from ..reporting import MissionReports
    from .browser.observation import PageObservation
    from .browser.results import BrowserData, BrowserResult


_URL = re.compile(r'(?:https?://|\bdata:)[^\s"<>]+', re.IGNORECASE)
_URL_IN_ID = re.compile(r'https?://|data:', re.IGNORECASE)


class _EvidenceDetails(TypedDict, total=False):
    call_id: str
    target: dict[str, str]
    execution_started: bool
    tab: str
    host: str
    state: str
    image_omitted: bool
    earlier_records_omitted: int


class EvidenceRecord(_EvidenceDetails):
    id: int
    action: str
    status: str
    observed: str
    reason: str
    truncated: bool


def review_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def _host(url: str) -> str:
    try:
        parsed = urlsplit(url)
        if parsed.scheme in ('https', 'http') and parsed.hostname:
            return parsed.hostname
    except ValueError:
        pass
    return ''


def _sanitize_urls(text: str) -> str:
    return _URL.sub(lambda match: _host(match[0]) or '[omitted]', text)


def _observations(data: "BrowserData") -> Iterator[str]:
    yield data.get('snapshot', '')
    for tab in data.get('tabs', []):
        yield tab['title']
    for image in data.get('images', []):
        yield image['alt']


def _collect(lines: Iterable[str], limit: int) -> tuple[str, bool]:
    parts = []
    for line in lines:
        if not line:
            continue
        if limit == 0:
            return '\n'.join(parts), True
        if parts:
            limit -= 1
        text = _sanitize_urls(line)
        parts.append(text[:limit])
        if len(text) > limit:
            return '\n'.join(parts), True
        limit -= len(text)
    return '\n'.join(parts), False


def _json_chars(text: str) -> int:
    return len(review_json(text)) - 2


def _prefix_within_json_budget(text: str, limit: int) -> str:
    lo, hi = 0, min(len(text), limit)
    if _json_chars(text[:hi]) <= limit:
        return text[:hi]
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _json_chars(text[:mid]) <= limit:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo]


def _excerpt(text: str, limit: int, terms: set[str]) -> str:
    marker = '\n[excerpt]\n'
    width = (limit - _json_chars(marker)) // 2
    if width < 3 or not terms or len(text) <= width:
        return _prefix_within_json_budget(text, limit)
    windows = range(width, len(text), width)
    start = max(windows, key=lambda offset: len(terms.intersection(
        re.findall(r'\w{3,}', text[offset:offset + width].casefold()))))
    return (_prefix_within_json_budget(text, width) + marker
            + _prefix_within_json_budget(text[start:start + width], width))


def _minimal_latest_outcome(source: EvidenceRecord, limit: int) -> EvidenceRecord:
    row = EvidenceRecord(id=source['id'], action=source['action'], status=source['status'],
                         reason='', observed='', truncated=True)
    if source['id'] > 1:
        row['earlier_records_omitted'] = source['id'] - 1
    remaining = limit - len(review_json(row))
    reason_space = max(0, remaining - _json_chars(source['observed']))
    row['reason'] = _prefix_within_json_budget(source['reason'], reason_space)
    return row


class Evidence:
    def __init__(self, limits: ReviewSettings = DEFAULT_REVIEW, *, reports: "MissionReports | None" = None) -> None:
        self._limits = limits
        self.reports = reports
        self.calls: dict[str, int] = {}
        self._records: deque[EvidenceRecord] = deque(maxlen=limits['max_records'])
        self._count = 0
        self._observed: set[bytes] = set()

    @property
    def progress(self) -> int:
        return len(self._observed)

    def _add(
        self, *, action: str, status: str, lines: Iterable[str], reason: str | None,
        **details: Unpack[_EvidenceDetails],
    ) -> None:
        observed, truncated = _collect(lines, self._limits['max_observation_chars'])
        self._count += 1
        if observed and status == 'success':
            stable = ' '.join(re.sub(r'(?: @s\d+)? \[@s\d+\]', '', observed).split())
            self._observed.add(hashlib.sha256(stable.encode(errors='replace')).digest())
        self._records.append(EvidenceRecord(
            id=self._count, action=action, status=status, observed=observed,
            reason=_sanitize_urls(reason or ''), truncated=truncated, **details,
        ))

    def action(self, identifier: str, action: str, target: dict[str, str], result: "BrowserResult") -> None:
        if (reports := self.reports) is not None:
            key = self._count + 1
            reports.observe(event=lambda log: log.action(identifier, action, target, result, key,
                                                         goal=reports.effective_goal))
            self.calls[identifier] = key
        data = result['data']
        page = data.get('observation')
        details = _EvidenceDetails(execution_started=result['execution_started'], image_omitted='screenshot' in data)
        if not _URL_IN_ID.search(identifier):
            details['call_id'] = identifier
        if 'requested_host' in target:
            target = {'requested_host': target['requested_host']}
        if target and not any(_URL_IN_ID.search(value) for value in target.values()):
            details['target'] = target
        if (tab := data.get('target_id')) and not _URL_IN_ID.search(tab):
            details['tab'] = tab
        if page:
            details.update(host=_host(page['url']), state=page['state'])
        self._add(action=action, status=result['status'], reason=result.get('reason'),
                  lines=_observations(data), **details)

    def page(self, page: "PageObservation") -> int:
        has_image = page.png is not None
        status = 'success' if page.snapshot or page.changes or has_image else 'unavailable'
        status = page.failure['status'] if page.failure else status
        if self.reports is not None:
            self.reports.observe(event=lambda log: log.observation(self._count + 1, page, status))
        self._add(
            action='page_observation',
            lines=(page.snapshot or '', *page.changes),
            image_omitted=has_image,
            reason=page.failure.get('reason') if page.failure else page.note,
            status=status,
        )
        return self._count

    def _reserve_recent_records(self) -> list[tuple[EvidenceRecord, str]]:
        remaining = self._limits['max_evidence_chars'] - len('[]')
        selected: list[tuple[EvidenceRecord, str]] = []
        for source in reversed(self._records):
            row = source.copy()
            row['observed'] = ''
            metadata_size = len(review_json(row))
            text_reserve = min(metadata_size, _json_chars(source['observed'][:metadata_size]))
            if row['id'] > 1:
                row['earlier_records_omitted'] = row['id'] - 1
            if len(review_json(row)) + text_reserve > remaining:
                if selected:
                    break
                return [(_minimal_latest_outcome(source, remaining), source['observed'])]
            if selected:
                selected[-1][0].pop('earlier_records_omitted', None)
            selected.append((row, source['observed']))
            remaining -= metadata_size + text_reserve + len(',')
        return selected

    def snapshot(self, goal: str, draft: str) -> list[EvidenceRecord]:
        selected = self._reserve_recent_records()
        remaining = self._limits['max_evidence_chars'] - len(review_json([row for row, _ in selected]))
        terms = set(re.findall(r'\w{3,}', (goal + ' ' + draft).casefold()))
        for index, (row, text) in enumerate(sorted(selected, key=lambda pair: len(pair[1]))):
            limit = remaining // (len(selected) - index)
            if _json_chars(text) > limit:
                text = _excerpt(text, limit, terms)
                row['truncated'] = True
            row['observed'] = text
            remaining -= _json_chars(text)
        return [row for row, _ in reversed(selected)]
