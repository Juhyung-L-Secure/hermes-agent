"""Bounded browser observations for one foreground mission."""

from collections import deque
import hashlib
import re
from urllib.parse import urlsplit


def _host(url):
    if isinstance(url, str):
        try:
            parsed = urlsplit(url)
            if parsed.scheme in ('https', 'http') and parsed.hostname:
                return parsed.hostname[:256]
        except ValueError:
            pass
    return ''


def _text(value):
    if not isinstance(value, str):
        return ''
    return re.sub(r'\b(?:https?://|data:)[^\s"<>]+', lambda match: _host(match[0]) or '[omitted]',
                  value, flags=re.IGNORECASE)


def _excerpt(text, limit, terms):
    width = limit // 2 - 12
    windows = range(width, len(text), width)
    start = max(windows, key=lambda offset: len(terms.intersection(
        re.findall(r'\w{3,}', text[offset:offset + width].casefold()))))
    return text[:width] + '\n[excerpt]\n' + text[start:start + width]


class Evidence:
    def __init__(self):
        self._records = deque(maxlen=256)
        self._count = 0
        self._observed = set()

    @property
    def progress(self):
        return len(self._observed)

    def _add(self, *, action, status, observed, reason, truncated=False, **details):
        self._count += 1
        if observed and status == 'success':
            stable = ' '.join(re.sub(r'(?: @s\d+)? \[@s\d+\]', '', observed).split())
            self._observed.add(hashlib.sha256(stable.encode(errors='replace')).digest())
        reason = _text(reason)
        self._records.append(dict(id=self._count, action=action, status=status,
                                  observed=observed[:65536], reason=reason[:512],
                                  truncated=truncated or len(observed) > 65536 or len(reason) > 512, **details))

    def action(self, identifier, args, result):
        data = result.get('data')
        data = data if isinstance(data, dict) else {}
        state = data.get('observation')
        state = state if isinstance(state, dict) else {}
        observations = [_text(data.get('snapshot'))]
        truncated = False
        for field, label in (('tabs', 'title'), ('images', 'alt')):
            rows = data.get(field)
            if isinstance(rows, list):
                truncated |= len(rows) > 64
                for row in rows[:64]:
                    if isinstance(row, dict):
                        text = _text(row.get(label))
                        truncated |= len(text) > 512
                        observations.append(text[:512])
        observed = '\n'.join(filter(None, observations))
        target = {}
        params = args.get('args')
        if isinstance(params, dict):
            target = {key: _text(params[key])[:128] for key in ('ref', 'key', 'direction', 'target_id')
                      if key in params}
            if 'url' in params:
                target['requested_host'] = _host(params['url'])
        self._add(action=_text(args.get('action'))[:64], status=_text(result.get('status'))[:64] or 'unavailable',
                  reason=result.get('reason'), observed=observed, call_id=_text(identifier)[:128], target=target,
                  execution_started=result.get('execution_started') is True, tab=_text(data.get('target_id'))[:128],
                  host=_host(state.get('url')), state=_text(state.get('state'))[:64],
                  image_omitted='screenshot' in data, truncated=truncated)

    def page(self, page):
        text = '\n'.join(filter(None, (page.snapshot, *page.changes)))
        self._add(action='page_observation', observed=_text(text), image_omitted=page.png is not None,
                  reason=page.failure.get('reason') if page.failure else page.note,
                  status=page.failure['status'] if page.failure else 'success' if text else 'unavailable')

    def snapshot(self, goal, draft):
        records = [dict(record) for record in self._records]
        if records and records[0]['id'] > 1:
            records[0]['earlier_records_omitted'] = records[0]['id'] - 1
        terms = set(re.findall(r'\w{3,}', (goal + ' ' + draft).casefold()))
        remaining = 96000
        for index, row in enumerate(sorted(records, key=lambda item: len(item['observed']))):
            limit = remaining // (len(records) - index)
            text = row['observed']
            if len(text) > limit:
                row['observed'] = _excerpt(text, limit, terms)
                row['truncated'] = True
            remaining -= len(row['observed'])
        return records
