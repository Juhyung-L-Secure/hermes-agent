from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import logging
from pathlib import Path

from . import model_requests
from .. import browser_tools


logger = logging.getLogger(__name__)
_SKILL = Path(__file__).resolve().parents[1] / 'skills/browser-research'


def _role():
    try:
        role = (_SKILL / 'ROLE.md').read_text(encoding='utf-8')
    except (OSError, UnicodeError) as error:
        raise RuntimeError('Scout research role unavailable or empty.') from error
    if not role.strip():
        raise RuntimeError('Scout research role unavailable or empty.')
    return role


@dataclass(frozen=True)
class _Guidance:
    guide: str
    reference: str

    def render(self):
        return ('<scout-research-guidance>\n'
                'Active browsing guidance. The actual user messages define the task and may override browsing preferences.\n\n'
                + self.guide + '\n\nBrowser action reference:\n' + self.reference
                + '\n</scout-research-guidance>\n\n')


def _guidance():
    from agent.skill_commands import build_preloaded_skills_prompt

    guide, _, missing = build_preloaded_skills_prompt(['signal-scout:browser-research'])
    if missing or not guide.strip():
        raise RuntimeError('Scout browser-research skill unavailable or disabled.')
    return _Guidance(guide, browser_tools.load_action_reference())


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).digest()


@dataclass(frozen=True)
class _Carrier:
    user: int
    part: int | None
    length: int
    digest: bytes


@dataclass(frozen=True)
class _Generation:
    rendered: str
    carrier: _Carrier


def _texts(items):
    ordinal = 0
    for item in items:
        if item.get('role') != 'user':
            continue
        content = item.get('content')
        if isinstance(content, str):
            yield ordinal, None, content
        elif isinstance(content, list):
            for part, value in enumerate(content):
                if value.get('type') in {'text', 'input_text'} and isinstance(value.get('text'), str):
                    yield ordinal, part, value['text']
        ordinal += 1


class ResearchContext:
    """Own required guidance and native history for one live Scout conversation."""

    def __init__(self):
        self._role = _role()
        self._good = _guidance()
        self._generation = None
        self._history = None
        self._incoming = None
        self._agent = self._control = None
        self._pending = None
        self._notice_count = -1
        self._previous = None

    @property
    def role(self):
        return self._role

    @property
    def action_reference(self):
        return self._good.reference

    @contextmanager
    def bind(self, agent, *, max_attempts, control):
        if self._agent is not None:
            raise RuntimeError('Scout research context is already bound.')
        self._agent, self._control = agent, control
        previous_callback = getattr(agent, 'event_callback', None)

        def event(name, payload):
            if self._agent is not agent:
                return
            self._event(name, payload)
            if previous_callback is not None:
                previous_callback(name, payload)

        agent.event_callback = event
        try:
            with model_requests.bind_model_requests(agent, max_attempts=max_attempts,
                                                    control=control, prepare=self._prepare):
                yield self
        finally:
            self._agent = self._control = None
            self._pending = None
            if agent.event_callback is event:
                agent.event_callback = previous_callback

    def turn(self, text):
        if not isinstance(text, str) or not text.strip():
            raise ValueError('Research request must be nonempty.')
        if self._agent is None:
            raise RuntimeError('Scout research context is not bound.')
        self._incoming = text
        result = self._agent.run_conversation(text, system_message=self.role,
                                              conversation_history=self._history)
        self._history = result.get('messages', self._history)
        return result

    def _event(self, name, payload):
        if name != 'session:compress' or self._agent is None:
            return
        if payload.get('session_id') != self._agent.session_id:
            return
        if not payload.get('in_place') and not payload.get('old_session_id'):
            return
        count = payload.get('compression_count')
        if not isinstance(count, int) or count <= self._notice_count:
            return
        self._notice_count = count
        self._pending = count

    def _prepare(self, request, **_):
        # Execution middleware is fail-open. Contain projection errors here so
        # its fallback cannot send an instruction-free request.
        try:
            return self._project(request)
        except Exception as error:
            logger.exception('Scout research context projection failed')
            self._control.require_report('Scout research context unavailable. ' + str(error))
            self._agent.interrupt(hard_cancel=True)
            return None

    def _project(self, request):
        key = 'input' if 'input' in request else 'messages'
        items = request.get(key)
        if not isinstance(items, list):
            raise RuntimeError('Scout context requires a native message list.')
        if any(item.get('type') == 'compaction' for item in items):
            raise RuntimeError('Scout context does not support provider-native compaction checkpoints.')
        changed = self._previous is not None and _digest(items[:self._previous[0]]) != self._previous[1]
        boundary = self._pending is not None and (changed or self._previous is None)
        self._pending = None
        if self._generation is None or boundary:
            guidance = self._good
            if boundary:
                try:
                    guidance = _guidance()
                except Exception as error:
                    logger.exception('Scout research guidance refresh failed; retaining last complete context')
                    self._control.require_report('Scout research guidance refresh failed. ' + str(error))
            candidates = list(_texts(items))
            matching = [value for value in candidates if value[2] == self._incoming]
            if not matching:
                matching = [value for value in candidates
                            if value[2].startswith(self._incoming + '\n\n')
                            or value[2].endswith('\n\n' + self._incoming)]
            if not matching:
                raise RuntimeError('Scout context cannot locate the actual user text after compaction.')
            user, part, text = matching[-1]
            carrier = _Carrier(user, part, len(text), _digest(text))
            self._generation = _Generation(guidance.render(), carrier)
            self._good = guidance
        generation = self._generation
        anchor = generation.carrier
        for user, part, text in _texts(items):
            if (user, part) != (anchor.user, anchor.part):
                continue
            clean = text
            if (_digest(clean[:anchor.length]) != anchor.digest
                    and clean.startswith(generation.rendered)):
                clean = clean[len(generation.rendered):]
            if _digest(clean[:anchor.length]) != anchor.digest:
                raise RuntimeError('Scout context user carrier changed without an adopted compaction.')
            projected = deepcopy(request)
            target = [item for item in projected[key] if item.get('role') == 'user'][user]
            if part is None:
                target['content'] = generation.rendered + clean
            else:
                target['content'][part]['text'] = generation.rendered + clean
            self._previous = (len(items), _digest(items))
            return projected
        raise RuntimeError('Scout context user carrier disappeared without an adopted compaction.')
