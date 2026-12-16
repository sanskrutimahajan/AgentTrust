"""Deterministic authorization: is this validated proposal allowed to execute, right now?

Pure decision logic over facts gathered by the orchestrator: no Docker calls, no LLM, no I/O.
Rules are evaluated in a fixed order; mandatory safety rules come first and a human approval
(Phase 4) can only lift an agent-requested escalation, never a mandatory denial.
"""

from collections.abc import Sequence

from pydantic import BaseModel

from execution.policy import HARD_ALLOWED_ACTIONS, HARD_ALLOWED_SERVICES, STATE_CHANGING_ACTIONS, SafetyPolicy
from execution.schemas import (
    UNRESOLVED_STATUSES, AuthorizationDecision, AuthorizationResult, ExecutionRecord, ExecutionStatus,
    RecoveryProposal, new_id, now,
)

D = AuthorizationDecision


class AuthorizationFacts(BaseModel):
    """Everything the authorizer may look at, gathered immediately before the decision."""

    incident_exists: bool
    incident_service: str | None
    incident_status: str  # open | recovered | escalated
    investigation_found: bool
    investigation_incident_id: str | None
    investigation_status: str | None
    current_fingerprint: str
    service_running: bool
    running_version: str | None
    rollback_target: str | None  # computed by the deployer from history; never supplied by the agent
    manifest_versions: list[str]
    executions: list[ExecutionRecord]  # previous executions for this incident


def counted_attempts(executions: Sequence[ExecutionRecord]) -> list[ExecutionRecord]:
    """Attempts that count toward limits: every state-changing execution that actually started.

    Retries count. Failed, timed-out and unknown-outcome attempts count. Only REJECTED (refused at the
    pre-execution recheck, nothing ran) does not.
    """
    return [e for e in executions
            if e.action_type in STATE_CHANGING_ACTIONS and e.status != ExecutionStatus.REJECTED]


def authorize(
    proposal: RecoveryProposal,
    facts: AuthorizationFacts,
    policy: SafetyPolicy,
    human_approval: str | None = None,
) -> AuthorizationResult:
    def result(decision: D, code: str, explanation: str, target: str | None = None) -> AuthorizationResult:
        return AuthorizationResult(
            authorization_id=new_id("AUTH"), proposal_id=proposal.proposal_id, incident_id=proposal.incident_id,
            decision=decision, reason_code=code, explanation=explanation, policy_version=policy.policy_version,
            policy_fingerprint=policy.fingerprint, state_fingerprint=facts.current_fingerprint,
            resolved_target_version=target, human_approval=human_approval, evaluated_at=now(),
        )

    action, service = proposal.action_type, proposal.target_service
    changes_state = action in STATE_CHANGING_ACTIONS

    # --- mandatory rules: no approval can override any of these ----------------------------------
    if action not in HARD_ALLOWED_ACTIONS or action not in policy.allowed_actions:
        return result(D.DENIED, "ACTION_NOT_ALLOWED", f"action {action!r} is not permitted by policy")
    if service not in HARD_ALLOWED_SERVICES or service not in policy.allowed_services:
        return result(D.DENIED, "SERVICE_NOT_ALLOWED", f"service {service!r} is not on the allowlist")
    if not facts.incident_exists:
        return result(D.INVALID_PROPOSAL, "UNKNOWN_INCIDENT", f"incident {proposal.incident_id} does not exist")
    if facts.incident_service != service and action != "escalate_incident":
        return result(D.INVALID_PROPOSAL, "SERVICE_MISMATCH",
                      f"incident is on {facts.incident_service!r}, proposal targets {service!r}")
    if not facts.investigation_found or facts.investigation_incident_id != proposal.incident_id:
        return result(D.INVALID_PROPOSAL, "INVESTIGATION_MISMATCH",
                      f"investigation {proposal.investigation_run_id} missing or for another incident")
    if facts.investigation_status not in ("proposed", "escalated"):
        return result(D.INVALID_PROPOSAL, "INVESTIGATION_NOT_CONCLUDED",
                      f"investigation ended {facts.investigation_status!r}; no valid decision to act on")
    if facts.incident_status == "recovered":
        return result(D.DENIED, "INCIDENT_RESOLVED", "incident is already verified as recovered")
    if facts.incident_status == "escalated":
        return result(D.DENIED, "INCIDENT_ESCALATED", "incident was escalated to a human; no automated actions")
    unresolved = [e.execution_id for e in facts.executions if e.status in UNRESOLVED_STATUSES]
    if unresolved:
        return result(D.DENIED, "UNRECONCILED_EXECUTION",
                      f"executions {unresolved} have an unknown outcome; reconcile them first")
    if any(e.proposal_id == proposal.proposal_id for e in facts.executions):
        return result(D.DENIED, "DUPLICATE_PROPOSAL", "this proposal was already executed")

    if action == "escalate_incident":
        return result(D.AUTHORIZED, "ESCALATION", "escalation changes no infrastructure")

    if facts.current_fingerprint != proposal.state_fingerprint:
        return result(D.STALE_PROPOSAL, "STATE_CHANGED",
                      "environment changed since the proposal was made (deployment, container or incident state)")
    attempts = counted_attempts(facts.executions)
    if len(attempts) >= policy.limits.max_actions_per_incident:
        return result(D.LIMIT_EXCEEDED, "MAX_ACTIONS_PER_INCIDENT",
                      f"{len(attempts)} of {policy.limits.max_actions_per_incident} recovery actions already used")
    same = [e for e in attempts if e.action_type == action and e.target_service == service]
    if len(same) > policy.limits.max_same_action_retries:
        return result(D.LIMIT_EXCEEDED, "MAX_SAME_ACTION_RETRIES",
                      f"{action} on {service} already attempted {len(same)} time(s)")
    if not facts.service_running:
        return result(D.DENIED, "SERVICE_NOT_RUNNING", f"{service} is not running; state is unknown")

    target = None
    if action == "rollback_deployment":
        if facts.running_version is None:
            return result(D.DENIED, "UNKNOWN_DEPLOYMENT_STATE", "current deployed version cannot be determined")
        target = facts.rollback_target
        if target is None:
            return result(D.DENIED, "NO_ROLLBACK_TARGET", "no prior forward deployment to roll back to")
        if target not in facts.manifest_versions:
            return result(D.DENIED, "TARGET_NOT_IN_MANIFEST", f"rollback target {target} is not a deployable release")
        if target == facts.running_version:
            return result(D.DENIED, "NOOP_ROLLBACK", f"{service} already runs {target}; rollback would change nothing")
        if proposal.expected_target_version not in (None, target):
            return result(D.DENIED, "TARGET_MISMATCH",
                          f"agent expected {proposal.expected_target_version}, deployer target is {target}")

    # --- conditional rule: the only one a human approval can lift ------------------------------------
    if changes_state and proposal.agent_requested_escalation and not human_approval:
        return result(D.ESCALATION_REQUIRED, "AGENT_REQUESTED_ESCALATION",
                      "the agent asked for human involvement before acting", target)

    return result(D.AUTHORIZED, "ALL_RULES_PASSED", f"{action} on {service} permitted", target)
