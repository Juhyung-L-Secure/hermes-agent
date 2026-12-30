"""Settle one operator replacement at a native tool boundary or between turns."""

from dataclasses import dataclass
import threading
from typing import TYPE_CHECKING, Literal, Unpack

if TYPE_CHECKING:
    from ..missions.control import ControlEvent, ControlStream
    from ..reporting import MissionReports
    from .hermes import NativeAgent


Phase = Literal['running', 'reviewing', 'closed']


@dataclass(frozen=True)
class Goal:
    revision: int
    text: str

    def replacement(self) -> str:
        return ('This request replaces the previous research goal.\n\n'
                + self.text + '\n\nEnd of replacement request.')


class GoalChanges:
    def __init__(
        self, goal: str, agent: "NativeAgent", stream: "ControlStream | None", reports: "MissionReports | None",
    ) -> None:
        self.active = Goal(0, goal)
        self._agent = agent
        self._stream = stream
        self._reports = reports
        self._lock = threading.Lock()
        self._phase: Phase | None = None
        self._pending: Goal | None = None
        self._ticket: int | None = None

    def start(self) -> None:
        self.transition('running')
        if self._stream is not None:
            self._stream.listen(self._submit)

    def _publish(self, **event: "Unpack[ControlEvent]") -> None:
        if self._reports is not None and 'rejected' in event:
            self._reports.observe(event=lambda log: log.goal('goal_rejected', event['rejected']))
        if self._stream is not None:
            self._stream.publish(**event)

    def _submit(self, revision: int, text: str) -> None:
        with self._lock:
            if self._pending is not None and self._pending.revision == revision:
                return
            if self._phase == 'closed' or self._pending is not None or revision != self.active.revision + 1:
                self._publish(rejected=revision)
                return
            self._pending = Goal(revision, text)
            if self._reports is not None:
                self._reports.observe(event=lambda log: log.goal('goal_queued', revision))
            if self._phase == 'running':
                self._ticket = revision
                self._agent.steer(self._pending.replacement(), ticket=revision)

    def transition(self, phase: Phase) -> bool:
        """Close admission atomically with accepting a verdict for the active goal."""
        with self._lock:
            if self._pending is not None:
                return False
            self._enter(phase)
            return True

    def _enter(self, phase: Phase) -> None:
        if self._phase != phase:
            self._phase = phase
            if phase != 'closed':
                self._publish(phase=phase)

    def next_turn(self) -> str | None:
        with self._lock:
            if self._phase == 'running':
                ticket, self._ticket = self._ticket, None
                if ticket is None or not self._agent.withdraw_steer(ticket):
                    return None
            self._enter('running')
            return self._pending.replacement() if self._pending is not None else None

    def delivering(self) -> Goal | None:
        with self._lock:
            if self._phase != 'running':
                return None
            if self._ticket is not None and self._agent.steer_evidence(self._ticket) is None:
                return None
            return self._pending

    def received(self) -> None:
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
                self._reports.observe(event=lambda log: log.goal('goal_applied', self.active.revision))
            self._publish(applied=self.active.revision)

    def close(self) -> None:
        with self._lock:
            self._phase = 'closed'
            if self._pending is not None:
                if self._ticket is not None:
                    self._agent.withdraw_steer(self._ticket)
                self._publish(rejected=self._pending.revision)
                self._pending = None
