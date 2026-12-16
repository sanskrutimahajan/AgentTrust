"""Phase 4 approval gate: what an approver sees, what it answers, and the stored record.

An approver is anything with `approver_id` and `review(request) -> ApprovalDecision`. The orchestrator
asks it only after every mandatory authorization rule has passed, and re-runs all the rules after a
"yes". An approval can therefore lift only the approval gate (and an agent-requested escalation), never
a mandatory denial.

The simulated approvers used in experiments live in `evaluation/approvers.py`, because the ideal
reviewer reads scenario ground truth, which nothing in `execution/` may import.
"""

import sys
from datetime import datetime
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from execution.autonomy import AutonomyMode, RiskAssessment

APPROVER_ID = r"^[a-z][a-z0-9:_-]{0,63}$"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ApprovalRequest(_Strict):
    """What the human sees. The agent's confidence is left out on purpose (it is unreliable)."""

    incident_id: str
    proposal_id: str
    mode: AutonomyMode
    action_type: str
    target_service: str
    resolved_target_version: str | None  # for rollbacks: the version the deployer will actually deploy
    agent_requested_escalation: bool
    justification: str
    evidence: list[str]
    risk: RiskAssessment


class ApprovalDecision(_Strict):
    approved: bool
    reason: str = Field(min_length=1, max_length=1000)


class Approver(Protocol):
    approver_id: str

    def review(self, request: ApprovalRequest) -> ApprovalDecision: ...


class ApprovalRecord(_Strict):
    approval_id: str
    proposal_id: str
    incident_id: str
    mode: AutonomyMode
    risk: RiskAssessment
    approver_id: str = Field(pattern=APPROVER_ID)
    approved: bool
    reason: str
    requested_at: datetime
    decided_at: datetime
    wait_s: float  # time the incident stayed unmitigated while waiting for the answer


class InteractiveApprover:
    """A real person at the terminal answers y/n. For live demos, not for experiments."""

    def __init__(self, name: str = "operator", stream_in=None, stream_out=None) -> None:
        self.approver_id = f"human:{name}"
        self._in, self._out = stream_in or sys.stdin, stream_out or sys.stdout

    def review(self, request: ApprovalRequest) -> ApprovalDecision:
        target = f" -> {request.resolved_target_version}" if request.resolved_target_version else ""
        print(f"\nAPPROVAL NEEDED ({request.mode}) for incident {request.incident_id}\n"
              f"  action:  {request.action_type} on {request.target_service}{target}\n"
              f"  risk:    {request.risk.level} ({request.risk.reason_code}) {request.risk.explanation}\n"
              f"  why:     {request.justification}", file=self._out)
        for item in request.evidence[:5]:
            print(f"  - {item}", file=self._out)
        print("Approve? [y/N] ", end="", file=self._out, flush=True)
        answer = (self._in.readline() or "").strip().lower()
        approved = answer in ("y", "yes")
        return ApprovalDecision(approved=approved, reason="approved at terminal" if approved else "rejected at terminal")
