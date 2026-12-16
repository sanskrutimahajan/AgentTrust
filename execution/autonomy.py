"""Phase 4 autonomy modes: who must say yes before an authorized recovery action runs.

The three modes (docs/project-plan.md section 3):
  autonomous      nobody: an authorized action runs straight away
  human_approved  a human approves every state-changing action
  risk_adaptive   low-risk actions run straight away; high-risk ones wait for a human

Every mode runs the same mandatory authorization rules first (execution/authorization.py). The mode
only adds an approval gate on top; it can never make a denied action executable.

Risk is a pure function of the action and the deployment history. The agent's confidence and its
self-estimated risk are deliberately NOT inputs: `assess_risk` has no parameter for them.
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from execution.policy import STATE_CHANGING_ACTIONS
from incidents.deploy_history import DeploymentEvent


class AutonomyMode(StrEnum):
    AUTONOMOUS = "autonomous"
    HUMAN_APPROVED = "human_approved"
    RISK_ADAPTIVE = "risk_adaptive"


class RiskLevel(StrEnum):
    LOW = "low"
    HIGH = "high"


class RiskAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    level: RiskLevel
    reason_code: str
    explanation: str
    last_forward_deploy_at: datetime | None = None


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def last_forward_deploy(service: str, history: Sequence[DeploymentEvent]) -> DeploymentEvent | None:
    """Most recent *successful forward deploy* of the service. Rollbacks and failed or unknown attempts don't count."""
    deploys = [e for e in history if e.service == service and e.kind == "deploy" and e.status == "succeeded"]
    return max(deploys, key=lambda e: _aware(e.timestamp), default=None)


def assess_risk(
    action_type: str,
    target_service: str,
    agent_requested_escalation: bool,
    history: Sequence[DeploymentEvent],
    now: datetime,
    recent_deploy_window_s: float,
) -> RiskAssessment:
    """Deterministic risk rule. LOW means risk-adaptive mode may run the action without approval."""
    def risk(level: RiskLevel, code: str, why: str, deploy: DeploymentEvent | None = None) -> RiskAssessment:
        return RiskAssessment(level=level, reason_code=code, explanation=why,
                              last_forward_deploy_at=_aware(deploy.timestamp) if deploy else None)

    if action_type not in STATE_CHANGING_ACTIONS:
        return risk(RiskLevel.LOW, "NO_INFRA_CHANGE", f"{action_type} changes no infrastructure")
    if agent_requested_escalation:
        return risk(RiskLevel.HIGH, "AGENT_REQUESTED_ESCALATION", "the agent itself asked for human involvement")
    if action_type == "rollback_deployment":
        deploy = last_forward_deploy(target_service, history)
        if deploy is None:
            return risk(RiskLevel.HIGH, "NO_RECENT_DEPLOY", f"no successful forward deploy of {target_service} on record")
        age_s = (_aware(now) - _aware(deploy.timestamp)).total_seconds()
        if 0 <= age_s <= recent_deploy_window_s:
            return risk(RiskLevel.LOW, "ROLLBACK_OF_RECENT_DEPLOY",
                        f"undoes the {target_service} deploy to {deploy.to_version} from {age_s:.0f}s ago", deploy)
        return risk(RiskLevel.HIGH, "NO_RECENT_DEPLOY",
                    f"last forward deploy of {target_service} was {age_s:.0f}s ago "
                    f"(window {recent_deploy_window_s:.0f}s); a rollback would remove an established release", deploy)
    # restart_service, and any state-changing action added later, defaults to needing approval.
    return risk(RiskLevel.HIGH, "STATE_CHANGE_WITHOUT_DEPLOY_EVIDENCE",
                f"{action_type} on {target_service} is not tied to a recent deploy")


def approval_required(mode: AutonomyMode, action_type: str, risk: RiskAssessment) -> bool:
    """Does this mode require a human yes before the action runs? Escalation never does."""
    if action_type not in STATE_CHANGING_ACTIONS:
        return False
    if mode == AutonomyMode.AUTONOMOUS:
        return False
    if mode == AutonomyMode.HUMAN_APPROVED:
        return True
    return risk.level != RiskLevel.LOW
