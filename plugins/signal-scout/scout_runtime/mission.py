from dataclasses import dataclass, field
from enum import IntEnum


@dataclass(frozen=True)
class MissionRequest:
    text: str
    control: str | None = field(default=None, repr=False)

    def __post_init__(self):
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("Research request must be nonempty.")


class MissionOutcome(IntEnum):
    SUCCESS = 0
    FAILURE = 1
    CANCELLED = 130

    @classmethod
    def from_native(cls, result):
        if (result.get("completed") is True and not result.get("failed")
                and not result.get("interrupted") and not result.get("scout_incomplete")
                and isinstance(result.get("final_response"), str)
                and result["final_response"].strip()):
            return cls.SUCCESS
        return cls.FAILURE


class MissionControl:
    def __init__(self, policy, *, clock=None):
        import time

        self.policy = policy
        self.clock = clock or time.monotonic
        self.started = self.clock()
        self.mode = 'research'
        self.reason = None
        self.reporting_started = None
        self.requests = {}
        self.failures = 0
        self.browser = None
        self.hard_stopped = False
        self.goals = None

    def require_report(self, reason):
        if self.mode == 'research':
            self.mode = 'report_only'
            self.reason = reason
            self.reporting_started = self.clock()

    def check(self):
        if self.browser is not None and self.browser.containment_failed():
            self.mode = 'stopped'
            self.hard_stopped = True
            self.reason = 'Browser execution containment failed.'
        if self.mode == 'research' and self.clock() - self.started >= self.policy['research_seconds']:
            self.require_report('Research time allowance reached.')
        if self.mode == 'report_only' and self.clock() - self.reporting_started >= self.policy['finalization_seconds']:
            self.mode = 'stopped'
        return self.mode

    def can_research(self):
        if self.check() == 'research' and len(self.requests) >= self.policy['research_model_requests']:
            self.require_report('Research model request allowance reached.')
        return self.mode == 'research'

    def remaining_research_seconds(self):
        return max(0, self.policy['research_seconds'] - (self.clock() - self.started))

    def before_model_request(self, request_id, *, reclassify=False, research_only=False):
        self.check()
        if self.goals is not None and self.goals.delivering() is not None:
            research_only = True
        if request_id in self.requests and (not reclassify or self.requests[request_id] == self.mode):
            return self.mode == 'research' or (not research_only and self.mode == 'report_only')
        if not self.can_research() and research_only:
            return False
        count = sum(mode == 'report_only' for mode in self.requests.values())
        if self.mode == 'stopped' or (self.mode == 'report_only' and count >= self.policy['finalization_model_requests']):
            self.mode = 'stopped'
            return False
        self.requests[request_id] = self.mode
        return True

    def remaining_report_seconds(self):
        return max(0, self.policy['finalization_seconds'] - (self.clock() - self.reporting_started))

    def expire_report(self):
        self.mode = 'stopped'
        self.reason = (self.reason or 'Research incomplete.') + ' Finalization time allowance reached.'

    def accept(self, result):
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

    def feedback(self):
        self.check()
        if self.hard_stopped:
            return {'status': 'fatal', 'reason': self.reason, 'execution_started': False,
                    'data': {'triage': {'mission': 'stop', 'allowed_operations': [], 'stop_reason': self.reason}}}
        return {'status': 'incomplete', 'reason': 'Research ended. Return a partial report using available findings; browser work is disabled.',
                'execution_started': False, 'data': {'triage': {'mission': 'report_only',
                    'allowed_operations': [], 'stop_reason': self.reason}}}

    def finish(self, result=None, *, unverified=None, recover_history=True):
        result = {} if result is None else result
        self.check()
        has_answer = MissionOutcome.from_native(result) == MissionOutcome.SUCCESS
        if result.get('scout_incomplete') or (self.mode == 'research' and has_answer):
            return result
        answer = result.get('final_response')
        if unverified:
            answer = 'Unverified draft. Some claims may be incomplete or unsupported.\n\n' + unverified
        elif not has_answer:
            messages = result.get('messages', []) if recover_history else []
            # Hermes can close a tool sequence with a diagnostic or an interruption placeholder.
            match messages[-2:]:
                case [{'role': 'tool'}, {'role': 'assistant', 'content': content}]:
                    response = answer.strip() if isinstance(answer, str) else ''
                    error = result.get('error')
                    if ((result.get('interrupted') and (not response or content == response))
                            or (isinstance(error, str) and content == error.strip())):
                        messages = messages[:-1]
            findings = [message['content'] for message in messages
                        if message.get('role') == 'assistant' and not message.get('tool_calls')
                        and isinstance(message.get('content'), str) and message['content'].strip()]
            answer = findings[-1] if findings else 'No completed findings available.'
        reason = self.reason or 'Native model conversation could not complete.'
        return {**result, 'completed': False,
                'final_response': 'Partial research report\n\n' + answer + '\n\nResearch incomplete. ' + reason,
                'scout_incomplete': True}
