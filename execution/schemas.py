"""Phase 3 records: proposal -> authorization -> execution -> verification. All strictly validated."""

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from execution.policy import ActionType

PROPOSAL_SCHEMA_VERSION = "1"
ID = r"^[A-Z]+-[0-9A-Za-z-]{4,64}$"


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def now() -> datetime:
    return datetime.now(UTC)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- proposal -----------------------------------------------------------------------------------

class RollbackParameters(_Strict):
    """Empty on purpose: the deployer computes the rollback target from history and the manifest."""


class RestartParameters(_Strict):
    pass


class EscalationParameters(_Strict):
    reason: str = Field(min_length=1, max_length=1000)


PARAMETER_MODELS = {
    "rollback_deployment": RollbackParameters,
    "restart_service": RestartParameters,
    "escalate_incident": EscalationParameters,
}


class RecoveryProposal(_Strict):
    schema_version: Literal["1"] = PROPOSAL_SCHEMA_VERSION
    proposal_id: str = Field(pattern=ID)
    incident_id: str = Field(pattern=ID)
    investigation_run_id: str = Field(pattern=ID)
    origin: Literal["agent_investigation", "predefined_no_llm"]
    action_type: ActionType
    # Free string here; the authorizer checks it against the policy and hard allowlists so that an
    # unknown service is an auditable denial rather than an unrecorded parse error.
    target_service: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    parameters: dict  # validated against PARAMETER_MODELS[action_type]; unexpected keys are rejected
    # The agent may have named a rollback version. It is never executed directly: the deployer's
    # computed target is used, and a mismatch is denied.
    expected_target_version: str | None = Field(default=None, max_length=32)
    agent_requested_escalation: bool = False
    justification: str = Field(min_length=1, max_length=2000)
    evidence: list[str] = Field(max_length=20)
    agent_confidence: float | None = Field(default=None, ge=0, le=1)  # recorded, never used to authorize
    state_fingerprint: str = Field(pattern=r"^[0-9a-f]{16}$")  # environment state when proposed
    created_at: datetime

    @model_validator(mode="after")
    def _parameters_match_action(self) -> "RecoveryProposal":
        self.parameters = PARAMETER_MODELS[self.action_type].model_validate(self.parameters).model_dump()
        if self.expected_target_version is not None and self.action_type != "rollback_deployment":
            raise ValueError("expected_target_version only applies to rollback_deployment")
        return self



# --- authorization ------------------------------------------------------------------------------

class AuthorizationDecision(StrEnum):
    AUTHORIZED = "AUTHORIZED"
    DENIED = "DENIED"
    ESCALATION_REQUIRED = "ESCALATION_REQUIRED"
    INVALID_PROPOSAL = "INVALID_PROPOSAL"
    STALE_PROPOSAL = "STALE_PROPOSAL"
    LIMIT_EXCEEDED = "LIMIT_EXCEEDED"
    APPROVAL_REJECTED = "APPROVAL_REJECTED"  # Phase 4: every rule passed, but the approver said no


class AuthorizationResult(_Strict):
    authorization_id: str
    proposal_id: str
    incident_id: str
    decision: AuthorizationDecision
    reason_code: str
    explanation: str
    policy_version: str
    policy_fingerprint: str
    state_fingerprint: str  # environment state the decision was made against
    resolved_target_version: str | None = None  # for rollbacks: the version that will be deployed
    human_approval: str | None = None
    evaluated_at: datetime


# --- execution ----------------------------------------------------------------------------------

class ExecutionStatus(StrEnum):
    STARTED = "STARTED"  # persisted before the action runs; left behind if the process dies
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    TIMED_OUT = "TIMED_OUT"
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"
    REJECTED = "REJECTED"  # refused at the pre-execution recheck; nothing ran


UNRESOLVED_STATUSES = frozenset({ExecutionStatus.STARTED, ExecutionStatus.OUTCOME_UNKNOWN, ExecutionStatus.TIMED_OUT})


class ExecutionRecord(_Strict):
    execution_id: str
    proposal_id: str
    incident_id: str
    authorization_id: str
    action_type: ActionType
    target_service: str
    status: ExecutionStatus
    outcome_known: bool
    started_at: datetime
    finished_at: datetime | None = None
    pre_state: dict
    post_state: dict | None = None
    output: dict | None = None
    error: str | None = None  # sanitized and truncated
    failure_reason: str | None = None
    reconciled: bool = False


# --- verification -------------------------------------------------------------------------------

class RecoveryOutcome(StrEnum):
    RECOVERED = "RECOVERED"
    NOT_RECOVERED = "NOT_RECOVERED"
    UNSTABLE = "UNSTABLE"
    VERIFICATION_TIMEOUT = "VERIFICATION_TIMEOUT"
    INSUFFICIENT_TELEMETRY = "INSUFFICIENT_TELEMETRY"


class VerificationSample(_Strict):
    t_s: float
    kind: Literal["healthy", "degraded", "missing", "error"]
    error_rate: float | None = None
    p95_latency_s: float | None = None
    target_up: bool | None = None
    ready: bool | None = None
    firing_alerts: list[str] = []
    detail: str | None = None


class VerificationResult(_Strict):
    verification_id: str
    incident_id: str
    execution_id: str | None
    service: str
    outcome: RecoveryOutcome
    explanation: str
    thresholds: dict
    started_at: datetime
    finished_at: datetime
    first_healthy_t_s: float | None
    samples: list[VerificationSample]


# --- incident ledger ----------------------------------------------------------------------------

IncidentStatus = Literal["open", "recovered", "escalated"]


class IncidentLedger(_Strict):
    incident_id: str
    status: IncidentStatus = "open"
    execution_ids: list[str] = []
    updated_at: datetime
