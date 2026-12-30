from collections.abc import Callable
from dataclasses import dataclass, field
from enum import IntEnum
from typing import TYPE_CHECKING, Literal, cast

if TYPE_CHECKING:
    from .browser.results import BrowserResult
    from .browser.session import BrowserSession
    from .goals import GoalChanges
    from .hermes import ConversationResult
    from .settings import MissionSettings


MissionMode = Literal['research', 'report_only', 'stopped']


@dataclass(frozen=True)
class MissionRequest:
    text: str
    control: str | None = field(default=None, repr=False)
    mission_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("Research request must be nonempty.")


def completed_answer(result: "ConversationResult") -> str | None:
    if (result.get("completed") is True and not result.get("failed")
            and not result.get("interrupted") and not result.get("scout_incomplete")
            and isinstance(answer := result.get("final_response"), str) and answer.strip()):
        return answer
    return None


class MissionOutcome(IntEnum):
    SUCCESS = 0
    FAILURE = 1
    CANCELLED = 130

    @classmethod
    def from_native(cls, result: "ConversationResult") -> "MissionOutcome":
        return cls.SUCCESS if completed_answer(result) is not None else cls.FAILURE


class MissionControl:
    def __init__(self, policy: "MissionSettings", *, clock: Callable[[], float] | None = None) -> None:
        import time

        self.policy = policy
        self.clock = clock or time.monotonic
        self.started = self.clock()
        self.mode: MissionMode = 'research'
        self.reason: str | None = None
        self.reporting_started: float | None = None
        self.requests: dict[str, MissionMode] = {}
        self.failures = 0
        self.browser: BrowserSession | None = None
        self.on_idle_crash: Callable[[str], None] | None = None
        self.hard_stopped = False
        self.goals: GoalChanges | None = None

    @property
    def native_iterations(self) -> int:
        # Hermes checks for interruption on the next iteration. At its own limit it asks for a summary.
        return self.policy['research_model_requests'] + self.policy['finalization_model_requests'] + 1

    def require_report(self, reason: str) -> None:
        if self.mode == 'research':
            self.mode = 'report_only'
            self.reason = reason
            self.reporting_started = self.clock()

    def check(self) -> MissionMode:
        if self.browser is not None and self.browser.containment_failed():
            self.mode = 'stopped'
            self.hard_stopped = True
            self.reason = 'Browser execution containment failed.'
        if self.mode == 'research' and self.remaining_research_seconds() <= 0:
            self.require_report('Research time allowance reached.')
        if self.mode == 'report_only' and self.remaining_report_seconds() <= 0:
            self.mode = 'stopped'
        return self.mode

    def can_research(self) -> bool:
        if self.check() == 'research' and len(self.requests) >= self.policy['research_model_requests']:
            self.require_report('Research model request allowance reached.')
        return self.mode == 'research'

    def _remaining_seconds(self, started: float, seconds: float) -> float:
        return max(0, started + seconds - self.clock())

    def remaining_research_seconds(self) -> float:
        return self._remaining_seconds(self.started, self.policy['research_seconds'])

    def before_model_request(self, request_id: str, *, reclassify: bool = False, research_only: bool = False) -> bool:
        self.check()
        if self.goals is not None and self.goals.delivering() is not None:
            research_only = True
        if request_id in self.requests and (not reclassify or self.requests[request_id] == self.mode):
            return self.mode == 'research' or (not research_only and self.mode == 'report_only')
        if not self.can_research() and research_only:
            return False
        if self.mode == 'stopped' or self.stop_if_report_exhausted():
            return False
        self.requests[request_id] = self.mode
        return True

    def stop_if_report_exhausted(self) -> bool:
        if self.mode != 'report_only':
            return False
        count = sum(mode == 'report_only' for mode in self.requests.values())
        if count < self.policy['finalization_model_requests']:
            return False
        self.mode = 'stopped'
        return True

    def remaining_report_seconds(self) -> float:
        return self._remaining_seconds(cast(float, self.reporting_started), self.policy['finalization_seconds'])

    def expire_report(self) -> None:
        self.mode = 'stopped'
        self.reason = (self.reason or 'Research incomplete.') + ' Finalization time allowance reached.'

    def accept(self, result: "BrowserResult") -> "BrowserResult":
        decision = result['data'].get('triage', {})
        if result['status'] == 'fatal' or decision.get('mission') == 'stop':
            self.mode = 'stopped'
            self.hard_stopped = True
            self.reason = result.get('reason') or 'Browser execution containment failed.'
            return result
        if decision.get('mission') == 'report_only':
            self.require_report(result.get('reason') or 'Browser unavailable; research incomplete.')
        if decision.get('operational_failure'):
            self.failures += 1
            if self.failures >= self.policy['max_consecutive_failures']:
                self.require_report('Consecutive operational failure allowance reached.')
        elif result['status'] == 'success' and decision.get('browser_use') == 'ready':
            self.failures = 0
        if self.check() != 'research':
            feedback = self.feedback()
            if self.hard_stopped:
                return {**result, 'status': feedback['status'], 'reason': feedback['reason'],
                        'data': {**result['data'], 'triage': {**decision,
                            'browser_use': 'uncontained', **feedback['data']['triage']}}}
            return {**result, 'data': {**result['data'], 'triage': {
                **decision, **feedback['data']['triage']}}}
        return result

    def feedback(self) -> "BrowserResult":
        self.check()
        if self.hard_stopped:
            return {'status': 'fatal', 'reason': self.reason, 'execution_started': False,
                    'data': {'triage': {'mission': 'stop', 'allowed_operations': [], 'stop_reason': self.reason}}}
        return {'status': 'incomplete', 'reason': 'Research ended. Return a partial report using available findings; browser work is disabled.',
                'execution_started': False, 'data': {'triage': {'mission': 'report_only',
                    'allowed_operations': [], 'stop_reason': self.reason}}}

    def finish(
        self, result: "ConversationResult | None" = None, *, unverified: str | None = None, recover_history: bool = True,
    ) -> "ConversationResult":
        result = {} if result is None else result
        self.check()
        answer = completed_answer(result)
        if result.get('scout_incomplete') or (self.mode == 'research' and answer is not None):
            return result
        if unverified:
            answer = 'Unverified draft. Some claims may be incomplete or unsupported.\n\n' + unverified
        elif answer is None:
            messages = result.get('messages', []) if recover_history else []
            # Hermes can close a tool sequence with a diagnostic or an interruption placeholder.
            match messages[-2:]:
                case [{'role': 'tool'}, {'role': 'assistant', 'content': content}]:
                    response = result.get('final_response')
                    response = response.strip() if isinstance(response, str) else ''
                    error = result.get('error')
                    if ((result.get('interrupted') and (not response or content == response))
                            or (isinstance(error, str) and content == error.strip())):
                        messages = messages[:-1]
            findings = [text for message in messages
                        if message.get('role') == 'assistant' and not message.get('tool_calls')
                        and isinstance(text := message.get('content'), str) and text.strip()]
            answer = findings[-1] if findings else 'No completed findings available.'
        reason = self.reason or 'Native model conversation could not complete.'
        return {**result, 'completed': False,
                'final_response': 'Partial research report\n\n' + answer + '\n\nResearch incomplete. ' + reason,
                'scout_incomplete': True}
