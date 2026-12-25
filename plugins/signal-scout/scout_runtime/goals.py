"""Settle one operator replacement at a native tool boundary or between turns."""

from dataclasses import dataclass
import threading


@dataclass(frozen=True)
class Goal:
    revision: int
    text: str

    def replacement(self):
        return ('This request replaces the previous research goal.\n\n'
                + self.text + '\n\nEnd of replacement request.')


class GoalChanges:
    def __init__(self, goal, agent, stream, reports):
        self.active = Goal(0, goal)
        self._agent = agent
        self._stream = stream
        self._reports = reports
        self._lock = threading.Lock()
        self._phase = None
        self._pending = None
        self._ticket = None

    def start(self):
        self.transition('running')
        if self._stream is not None:
            self._stream.listen(self._submit)

    def _submit(self, revision, text):
        with self._lock:
            if self._pending is not None and self._pending.revision == revision:
                return
            if self._phase == 'closed' or self._pending is not None or revision != self.active.revision + 1:
                self._stream.publish(rejected=revision)
                return
            self._pending = Goal(revision, text)
            if self._phase == 'running':
                self._ticket = revision
                self._agent.steer(self._pending.replacement(), ticket=revision)

    def transition(self, phase):
        """Close admission atomically with accepting a verdict for the active goal."""
        with self._lock:
            if self._pending is not None:
                return False
            self._enter(phase)
            return True

    def _enter(self, phase):
        if self._phase != phase:
            self._phase = phase
            if self._stream is not None and phase != 'closed':
                self._stream.publish(phase=phase)

    def next_turn(self):
        with self._lock:
            if self._phase == 'running':
                ticket, self._ticket = self._ticket, None
                if ticket is None or not self._agent.withdraw_steer(ticket):
                    return None
            self._enter('running')
            return self._pending.replacement()

    def delivering(self):
        with self._lock:
            if self._phase != 'running':
                return None
            if self._ticket is not None and self._agent.steer_evidence(self._ticket) is None:
                return None
            return self._pending

    def received(self):
        with self._lock:
            if self._pending is None or self._phase != 'running':
                return
            if self._ticket is not None:
                if self._agent.steer_evidence(self._ticket) != 'consumed':
                    return
                self._agent.withdraw_steer(self._ticket)
                self._ticket = None
            self.active = self._pending
            self._pending = None
            if self._reports is not None:
                self._reports.effective_goal = self.active.text
            self._stream.publish(applied=self.active.revision)

    def close(self):
        with self._lock:
            self._phase = 'closed'
            if self._pending is not None:
                if self._ticket is not None:
                    self._agent.withdraw_steer(self._ticket)
                self._stream.publish(rejected=self._pending.revision)
                self._pending = None
