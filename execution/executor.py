"""Recovery executor: performs an *authorized* action through the existing controlled deployer.

Only reachable through execution.orchestrator, which authorizes and rechecks state first. A
SUCCEEDED execution means the operation completed; it does not mean the incident is resolved.
"""

from collections.abc import Callable
from typing import Protocol

from execution.ledger import Ledger, sanitize
from execution.policy import STATE_CHANGING_ACTIONS
from execution.schemas import (
    AuthorizationDecision, AuthorizationResult, ExecutionRecord, ExecutionStatus, RecoveryProposal, new_id, now,
)
from execution.state import EnvironmentState
from incidents import deployer


class Operations(Protocol):
    """The only infrastructure operations the executor can perform."""

    def rollback(self, target_version: str, actor: str, timeout_s: float) -> dict: ...
    def restart(self, service: str, timeout_s: float) -> dict: ...


class DeployerOperations:
    """Delegates to incidents/deployer.py: manifest-validated versions, fixed argv, shared deploy lock."""

    def rollback(self, target_version: str, actor: str, timeout_s: float) -> dict:
        event = deployer.deploy(target_version, actor=actor, kind="rollback",
                                command_timeout_s=timeout_s, ready_timeout_s=timeout_s)
        return {"deployment_event": event.event_id, "from_version": event.from_version, "to_version": event.to_version}

    def restart(self, service: str, timeout_s: float) -> dict:
        out = deployer.restart_service(service, command_timeout_s=timeout_s, ready_timeout_s=timeout_s)
        return {k: str(v) for k, v in out.items()}


def execute(
    proposal: RecoveryProposal,
    authorization: AuthorizationResult,
    pre_state: EnvironmentState,
    observe: Callable[[], EnvironmentState],
    ledger: Ledger,
    operations: Operations,
    timeout_s: float,
    actor: str,
) -> ExecutionRecord:
    if authorization.decision != AuthorizationDecision.AUTHORIZED or authorization.proposal_id != proposal.proposal_id:
        raise ValueError("execute() requires an AUTHORIZED decision for this exact proposal")

    record = ExecutionRecord(
        execution_id=new_id("EXEC"), proposal_id=proposal.proposal_id, incident_id=proposal.incident_id,
        authorization_id=authorization.authorization_id, action_type=proposal.action_type,
        target_service=proposal.target_service, status=ExecutionStatus.STARTED, outcome_known=False,
        started_at=now(), pre_state=pre_state.model_dump(),
    )
    # Persisted before acting: if the process dies mid-action, the STARTED record blocks further
    # actions on this incident until it is reconciled against the real environment.
    ledger.save_execution(record)
    incident = ledger.incident(proposal.incident_id)
    ledger.save_incident(incident.model_copy(update={"execution_ids": [*incident.execution_ids, record.execution_id]}))
    ledger.audit("execution_started", incident_id=proposal.incident_id, actor=actor, status="STARTED",
                 proposal_id=proposal.proposal_id, execution_id=record.execution_id,
                 investigation_run_id=proposal.investigation_run_id, action_type=proposal.action_type,
                 target_service=proposal.target_service, policy_fingerprint=authorization.policy_fingerprint)

    status, known, output, error, reason = ExecutionStatus.SUCCEEDED, True, None, None, None
    try:
        if proposal.action_type == "rollback_deployment":
            output = operations.rollback(authorization.resolved_target_version,
                                         f"recovery:{proposal.proposal_id}", timeout_s)
        elif proposal.action_type == "restart_service":
            output = operations.restart(proposal.target_service, timeout_s)
        elif proposal.action_type == "escalate_incident":
            output = {"escalated": True, "reason": proposal.parameters["reason"]}  # no infrastructure change
        else:  # pragma: no cover - excluded by schema and authorizer
            raise ValueError(f"unsupported action {proposal.action_type}")
    except deployer.DeploymentOutcomeUnknown as exc:
        status, known, error, reason = ExecutionStatus.TIMED_OUT, False, str(exc), "command timed out; outcome unknown"
    except deployer.DeploymentError as exc:
        status, error, reason = ExecutionStatus.FAILED, str(exc), "operation reported failure"
    except Exception as exc:  # anything unexpected: we cannot know what happened
        status, known = ExecutionStatus.OUTCOME_UNKNOWN, False
        error, reason = f"{type(exc).__name__}: {exc}", "unexpected error during execution"

    try:
        post = observe().model_dump() if proposal.action_type in STATE_CHANGING_ACTIONS else pre_state.model_dump()
    except Exception as exc:
        post, known = {"error": sanitize(f"{type(exc).__name__}: {exc}")}, False
        if status == ExecutionStatus.SUCCEEDED:
            status, reason = ExecutionStatus.OUTCOME_UNKNOWN, "post-action state could not be observed"

    record = record.model_copy(update={
        "status": status, "outcome_known": known, "finished_at": now(), "post_state": post,
        "output": output, "error": sanitize(error), "failure_reason": reason,
    })
    ledger.save_execution(record)
    event = "execution_completed" if status == ExecutionStatus.SUCCEEDED else (
        "execution_timed_out" if status == ExecutionStatus.TIMED_OUT else "execution_failed")
    ledger.audit(event, incident_id=proposal.incident_id, actor=actor, status=status.value,
                 reason_code=None if status == ExecutionStatus.SUCCEEDED else status.value,
                 proposal_id=proposal.proposal_id, execution_id=record.execution_id,
                 outcome_known=known, error=record.error, policy_fingerprint=authorization.policy_fingerprint)
    return record
