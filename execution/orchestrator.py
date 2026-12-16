"""Recovery orchestration: the only supported entry point for executing a recovery action.

  investigation record (Phase 2) -> proposal -> claim -> lock -> authorize -> [approval gate] -> recheck
  -> execute -> verify

The approval gate (Phase 4) depends on the autonomy mode. After an approval every authorization rule
is evaluated again on fresh facts, so an approval never bypasses a mandatory rule.

The investigation agent has no access to this module (import guard), and nothing here accepts a
free-form command: actions come from the fixed catalog and are authorized against observed facts.
"""

import json
import time
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, ValidationError

from agent.runner import INVESTIGATIONS_DIR, record_path
from alerting.evaluator import load_incident
from execution.approval import ApprovalRecord, ApprovalRequest, Approver
from execution.authorization import AuthorizationFacts, authorize
from execution.autonomy import AutonomyMode, RiskAssessment, approval_required, assess_risk
from execution.executor import DeployerOperations, Operations, execute
from execution.ledger import Ledger, ServiceBusy, sanitize
from execution.policy import HARD_ALLOWED_SERVICES, STATE_CHANGING_ACTIONS, SafetyPolicy, load_policy
from execution.schemas import (
    AuthorizationDecision, AuthorizationResult, ExecutionRecord, ExecutionStatus, RecoveryOutcome, RecoveryProposal,
    VerificationResult, new_id, now,
)
from execution.state import EnvironmentState, observe_state
from execution.verification import Sampler, telemetry_sampler, verify_recovery
from incidents import deployer
from incidents.deploy_history import read_history

ACTOR = "recovery-orchestrator"


class InvalidProposal(ValueError):
    """The investigation decision cannot be turned into an executable proposal (recorded in the audit log)."""


class RecoveryResult(BaseModel):
    proposal: RecoveryProposal
    authorization: AuthorizationResult
    execution: ExecutionRecord | None = None
    verification: VerificationResult | None = None
    mode: AutonomyMode | None = None
    risk: RiskAssessment | None = None  # computed in every mode, so modes can be compared afterwards
    approval: ApprovalRecord | None = None
    replayed: bool = False  # duplicate submission: the stored result of the first submission

    @property
    def summary(self) -> str:
        parts = [f"{self.proposal.action_type} on {self.proposal.target_service}"]
        if self.mode:
            parts.append(f"mode={self.mode}")
        if self.risk:
            parts.append(f"risk={self.risk.level} ({self.risk.reason_code})")
        if self.approval:
            parts.append(f"approval={'granted' if self.approval.approved else 'rejected'} by "
                         f"{self.approval.approver_id} after {self.approval.wait_s:.0f}s")
        parts.append(f"authorization={self.authorization.decision} ({self.authorization.reason_code})")
        if self.execution:
            parts.append(f"execution={self.execution.status}")
        if self.verification:
            parts.append(f"verification={self.verification.outcome}")
        return ", ".join(parts) + (" [replayed]" if self.replayed else "")


class RecoveryOrchestrator:
    def __init__(
        self,
        policy: SafetyPolicy | None = None,
        ledger: Ledger | None = None,
        operations: Operations | None = None,
        sampler_factory: Callable[[str], Sampler] | None = None,
        investigations_dir: Path = INVESTIGATIONS_DIR,
        mode: AutonomyMode = AutonomyMode.AUTONOMOUS,
        approver: Approver | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.mode = AutonomyMode(mode)
        if self.mode != AutonomyMode.AUTONOMOUS and approver is None:
            # Fail closed: a mode that needs approvals cannot run without someone to ask.
            raise ValueError(f"autonomy mode {self.mode} requires an approver")
        self.approver, self.clock = approver, clock
        self.policy = policy or load_policy()  # raises PolicyError: fail closed
        self.ledger = ledger or Ledger()
        self.operations = operations or DeployerOperations()
        self.sampler_factory = sampler_factory or (lambda svc: telemetry_sampler(svc, self.policy.verification))
        self.investigations_dir = investigations_dir

    # --- state -------------------------------------------------------------------------------------

    def observe(self, service: str, incident_id: str) -> EnvironmentState:
        return observe_state(service, self.ledger.incident(incident_id).status)

    def _load_investigation(self, incident_id: str, run_id: str) -> dict | None:
        path = record_path(incident_id, run_id, self.investigations_dir)
        return json.loads(path.read_text()) if path.is_file() else None

    # --- proposal ---------------------------------------------------------------------------------

    def propose_from_investigation(self, incident_id: str, run_id: str) -> RecoveryProposal | None:
        """Turn a completed investigation's decision into a validated proposal (None for no_action)."""

        def invalid(code: str, detail: str):
            self.ledger.audit("proposal_validation_failed", incident_id=incident_id, actor=ACTOR, status="INVALID",
                              reason_code=code, investigation_run_id=run_id, detail=detail,
                              policy_fingerprint=self.policy.fingerprint)
            raise InvalidProposal(f"{code}: {detail}")

        record = self._load_investigation(incident_id, run_id)
        if record is None:
            invalid("INVESTIGATION_NOT_FOUND", f"no investigation {run_id} for {incident_id}")
        if record["status"] not in ("proposed", "escalated") or not record.get("decision"):
            invalid("INVESTIGATION_NOT_CONCLUDED", f"investigation ended {record['status']!r} without a decision")
        incident = load_incident(incident_id)
        if incident is None:
            invalid("UNKNOWN_INCIDENT", f"incident {incident_id} does not exist")

        d = record["decision"]
        action, params = d["proposed_action"], d.get("action_parameters") or {}
        if action == "no_action":
            self.ledger.audit("no_recovery_proposed", incident_id=incident_id, actor=ACTOR, status="NO_ACTION",
                              investigation_run_id=run_id, policy_fingerprint=self.policy.fingerprint)
            return None
        if action == "rollback_deployment":
            service, parameters, expected = params.get("service"), {}, params.get("target_version")
        elif action == "restart_service":
            service, parameters, expected = params.get("service"), {}, None
        elif action == "escalate_incident":
            service, parameters, expected = incident.service, {"reason": params.get("reason") or d["justification"]}, None
        else:
            invalid("UNSUPPORTED_ACTION", f"{action!r} is not executable in this phase")
        if not isinstance(service, str):
            invalid("MISSING_TARGET_SERVICE", f"decision parameters {params} name no service")

        try:
            state = self.observe(service, incident_id) if service in HARD_ALLOWED_SERVICES else None
            proposal = RecoveryProposal(
                proposal_id=new_id("PROP"), incident_id=incident_id, investigation_run_id=run_id,
                origin="predefined_no_llm" if record.get("model_id", "").startswith("predefined/") else "agent_investigation",
                action_type=action, target_service=service, parameters=parameters, expected_target_version=expected,
                agent_requested_escalation=bool(d.get("requires_escalation")) and action != "escalate_incident",
                justification=d["justification"], evidence=list(d.get("evidence", []))[:20],
                agent_confidence=d.get("confidence"),
                # A service outside the allowlist is never observed; it is denied at authorization.
                state_fingerprint=state.fingerprint() if state else "0" * 16, created_at=now(),
            )
        except ValidationError as exc:
            invalid("SCHEMA_INVALID", sanitize(str(exc)))
        self.ledger.save_proposal(proposal)
        self.ledger.audit("proposal_created", incident_id=incident_id, actor=ACTOR, status="CREATED",
                          proposal_id=proposal.proposal_id, investigation_run_id=run_id, origin=proposal.origin,
                          action_type=action, target_service=service, policy_fingerprint=self.policy.fingerprint)
        return proposal

    # --- submission -------------------------------------------------------------------------------

    def submit(self, proposal_id: str, actor: str = ACTOR) -> RecoveryResult:
        proposal = self.ledger.load_proposal(proposal_id)
        if proposal is None:
            self.ledger.audit("proposal_validation_failed", incident_id=None, actor=actor, status="INVALID",
                              reason_code="UNKNOWN_PROPOSAL", proposal_id=proposal_id)
            raise InvalidProposal(f"UNKNOWN_PROPOSAL: {proposal_id}")

        # Proposals are single-use. A duplicate submission replays the stored outcome and never
        # executes again, even if the first submission is still running.
        if not self.ledger.claim(proposal_id):
            self.ledger.audit("duplicate_submission", incident_id=proposal.incident_id, actor=actor,
                              status="REPLAYED", reason_code="DUPLICATE_PROPOSAL", proposal_id=proposal_id,
                              policy_fingerprint=self.policy.fingerprint)
            stored = self.ledger.claim_result(proposal_id)
            if stored is None:
                return RecoveryResult(proposal=proposal, replayed=True, authorization=self._record_auth(
                    proposal, self._synthetic(proposal, AuthorizationDecision.DENIED, "DUPLICATE_IN_PROGRESS",
                                              "the first submission of this proposal has not finished"), actor))
            return RecoveryResult.model_validate({**stored, "replayed": True})

        try:
            with self.ledger.service_lock(proposal.target_service):
                result = self._run(proposal, actor)
        except ServiceBusy as exc:
            auth = self._synthetic(proposal, AuthorizationDecision.DENIED, "CONCURRENT_EXECUTION", str(exc))
            result = RecoveryResult(proposal=proposal, authorization=self._record_auth(proposal, auth, actor))
        except ValueError as exc:  # e.g. a malformed service name refused by the lock
            auth = self._synthetic(proposal, AuthorizationDecision.INVALID_PROPOSAL, "INVALID_SERVICE", str(exc))
            result = RecoveryResult(proposal=proposal, authorization=self._record_auth(proposal, auth, actor))
        self.ledger.save_claim_result(proposal_id, result.model_dump(mode="json", exclude={"replayed"}))
        return result

    def _run(self, proposal: RecoveryProposal, actor: str) -> RecoveryResult:
        def unavailable(exc: Exception) -> RecoveryResult:
            auth = self._synthetic(proposal, AuthorizationDecision.DENIED, "ENVIRONMENT_UNAVAILABLE",
                                   sanitize(f"could not observe the environment: {type(exc).__name__}: {exc}"))
            return RecoveryResult(proposal=proposal, authorization=self._record_auth(proposal, auth, actor),
                                  mode=self.mode)

        try:
            facts, state = self._facts(proposal)
            risk = self._assess_risk(proposal)
        except (RuntimeError, OSError, ValueError) as exc:  # e.g. Docker daemon or files unavailable
            return unavailable(exc)
        gate = {"mode": self.mode, "risk": risk}
        auth = self._record_auth(proposal, authorize(proposal, facts, self.policy), actor, risk)

        # --- Phase 4 approval gate --------------------------------------------------------------------
        needs_approval = approval_required(self.mode, proposal.action_type, risk)
        if auth.decision == AuthorizationDecision.ESCALATION_REQUIRED and self.mode != AutonomyMode.AUTONOMOUS:
            needs_approval = True  # the agent asked for a human, and this mode has one to ask
        if auth.decision not in (AuthorizationDecision.AUTHORIZED, AuthorizationDecision.ESCALATION_REQUIRED) \
                or (auth.decision == AuthorizationDecision.ESCALATION_REQUIRED and not needs_approval):
            return RecoveryResult(proposal=proposal, authorization=auth, **gate)
        if needs_approval:
            approval = self._request_approval(proposal, auth, risk, actor)
            gate["approval"] = approval
            if not approval.approved:
                rejected = self._synthetic(proposal, AuthorizationDecision.APPROVAL_REJECTED, "APPROVER_REJECTED",
                                           f"{approval.approver_id}: {approval.reason}")
                return RecoveryResult(proposal=proposal, authorization=self._record_auth(proposal, rejected, actor, risk),
                                      **gate)
            # Time passed while waiting. Re-observe and re-run EVERY rule: the approval lifts only the
            # agent-requested-escalation rule, never a mandatory one.
            try:
                facts, state = self._facts(proposal)
            except (RuntimeError, OSError, ValueError) as exc:
                return unavailable(exc)
            auth = self._record_auth(proposal, authorize(
                proposal, facts, self.policy, human_approval=f"{approval.approver_id}/{approval.approval_id}"),
                actor, risk)
            if auth.decision != AuthorizationDecision.AUTHORIZED:
                return RecoveryResult(proposal=proposal, authorization=auth, **gate)

        # Recheck immediately before acting: the environment must still be exactly what was authorized.
        changes_state = proposal.action_type in STATE_CHANGING_ACTIONS
        current = self.observe(proposal.target_service, proposal.incident_id) if changes_state else None
        if changes_state and current.fingerprint() != auth.state_fingerprint:
            rejected = ExecutionRecord(
                execution_id=new_id("EXEC"), proposal_id=proposal.proposal_id, incident_id=proposal.incident_id,
                authorization_id=auth.authorization_id, action_type=proposal.action_type,
                target_service=proposal.target_service, status=ExecutionStatus.REJECTED, outcome_known=True,
                started_at=now(), finished_at=now(), pre_state=current.model_dump(),
                failure_reason="state changed between authorization and execution")
            self.ledger.save_execution(rejected)
            incident = self.ledger.incident(proposal.incident_id)
            self.ledger.save_incident(incident.model_copy(
                update={"execution_ids": [*incident.execution_ids, rejected.execution_id]}))
            self.ledger.audit("state_consistency_failed", incident_id=proposal.incident_id, actor=actor,
                              status="REJECTED", reason_code="STATE_CHANGED", proposal_id=proposal.proposal_id,
                              execution_id=rejected.execution_id, policy_fingerprint=self.policy.fingerprint)
            return RecoveryResult(proposal=proposal, authorization=auth, execution=rejected, **gate)

        record = execute(proposal, auth, state or EnvironmentState(
            service=proposal.target_service, container_state=None, container_id=None, started_at=None,
            running_version=None, history_length=0, history_head=None, incident_status=facts.incident_status),
            lambda: self.observe(proposal.target_service, proposal.incident_id),
            self.ledger, self.operations, self.policy.limits.execution_timeout_seconds, actor)

        if proposal.action_type == "escalate_incident":
            self._set_incident_status(proposal.incident_id, "escalated")
            self.ledger.audit("incident_escalated", incident_id=proposal.incident_id, actor=actor, status="ESCALATED",
                              proposal_id=proposal.proposal_id, execution_id=record.execution_id,
                              reason=proposal.parameters["reason"], policy_fingerprint=self.policy.fingerprint)
            return RecoveryResult(proposal=proposal, authorization=auth, execution=record, **gate)

        if not record.outcome_known:
            # Never verify (or retry) on top of an unknown outcome: reconcile first.
            return RecoveryResult(proposal=proposal, authorization=auth, execution=record, **gate)
        verification = self.verify(proposal.target_service, proposal.incident_id, record.execution_id, actor)
        return RecoveryResult(proposal=proposal, authorization=auth, execution=record, verification=verification,
                              **gate)

    def verify(self, service: str, incident_id: str, execution_id: str | None, actor: str = ACTOR) -> VerificationResult:
        self.ledger.audit("verification_started", incident_id=incident_id, actor=actor, status="STARTED",
                          execution_id=execution_id, policy_fingerprint=self.policy.fingerprint)
        result = verify_recovery(service, incident_id, execution_id, self.policy.verification,
                                 self.sampler_factory(service))
        self.ledger.save_verification(result)
        if result.outcome == RecoveryOutcome.RECOVERED:
            self._set_incident_status(incident_id, "recovered")
        self.ledger.audit("verification_completed", incident_id=incident_id, actor=actor, status=result.outcome.value,
                          execution_id=execution_id, verification_id=result.verification_id,
                          explanation=result.explanation, samples=len(result.samples),
                          policy_fingerprint=self.policy.fingerprint)
        return result

    # --- reconciliation ---------------------------------------------------------------------------

    def reconcile(self, execution_id: str, actor: str = ACTOR) -> ExecutionRecord:
        """Resolve an execution with an unknown outcome by inspecting the real environment."""
        record = self.ledger.load_execution(execution_id)
        if record is None:
            raise ValueError(f"unknown execution {execution_id}")
        if record.status not in (ExecutionStatus.STARTED, ExecutionStatus.OUTCOME_UNKNOWN, ExecutionStatus.TIMED_OUT):
            return record
        state = self.observe(record.target_service, record.incident_id)
        before = record.pre_state
        if record.action_type == "rollback_deployment":
            happened = state.running_version != before.get("running_version")
        elif record.action_type == "restart_service":
            happened = state.started_at != before.get("started_at") or state.container_id != before.get("container_id")
        else:
            happened = True
        record = record.model_copy(update={
            "status": ExecutionStatus.SUCCEEDED if happened else ExecutionStatus.FAILED, "outcome_known": True,
            "reconciled": True, "post_state": state.model_dump(), "finished_at": record.finished_at or now(),
            "failure_reason": (record.failure_reason or "") + f"; reconciled: change {'observed' if happened else 'not observed'}",
        })
        self.ledger.save_execution(record)
        self.ledger.audit("execution_reconciled", incident_id=record.incident_id, actor=actor,
                          status=record.status.value, execution_id=execution_id, proposal_id=record.proposal_id,
                          change_observed=happened, policy_fingerprint=self.policy.fingerprint)
        return record

    # --- approval gate ----------------------------------------------------------------------------

    def _assess_risk(self, proposal: RecoveryProposal) -> RiskAssessment:
        history = read_history() if proposal.action_type in STATE_CHANGING_ACTIONS else []
        return assess_risk(proposal.action_type, proposal.target_service, proposal.agent_requested_escalation,
                           history, now(), self.policy.autonomy.recent_deploy_window_seconds)

    def _request_approval(self, proposal: RecoveryProposal, auth: AuthorizationResult, risk: RiskAssessment,
                          actor: str) -> ApprovalRecord:
        request = ApprovalRequest(
            incident_id=proposal.incident_id, proposal_id=proposal.proposal_id, mode=self.mode,
            action_type=proposal.action_type, target_service=proposal.target_service,
            resolved_target_version=auth.resolved_target_version,
            agent_requested_escalation=proposal.agent_requested_escalation,
            justification=proposal.justification, evidence=proposal.evidence, risk=risk)
        self.ledger.audit("approval_requested", incident_id=proposal.incident_id, actor=actor, status="PENDING",
                          reason_code=risk.reason_code, proposal_id=proposal.proposal_id, autonomy_mode=self.mode.value,
                          risk_level=risk.level.value, approver_id=self.approver.approver_id,
                          policy_fingerprint=self.policy.fingerprint)
        requested_at, t0 = now(), self.clock()
        try:
            decision = self.approver.review(request)
            approved, reason = decision.approved, decision.reason
        except Exception as exc:  # an approver that fails never counts as a yes
            approved, reason = False, sanitize(f"approver failed: {type(exc).__name__}: {exc}")
        record = ApprovalRecord(
            approval_id=new_id("APPR"), proposal_id=proposal.proposal_id, incident_id=proposal.incident_id,
            mode=self.mode, risk=risk, approver_id=self.approver.approver_id, approved=approved, reason=reason,
            requested_at=requested_at, decided_at=now(), wait_s=round(max(0.0, self.clock() - t0), 3))
        self.ledger.save_approval(record)
        self.ledger.audit("approval_granted" if approved else "approval_rejected", incident_id=proposal.incident_id,
                          actor=self.approver.approver_id, status="APPROVED" if approved else "REJECTED",
                          proposal_id=proposal.proposal_id, approval_id=record.approval_id, wait_s=record.wait_s,
                          reason=reason, autonomy_mode=self.mode.value, policy_fingerprint=self.policy.fingerprint)
        return record

    # --- helpers ----------------------------------------------------------------------------------

    def _facts(self, proposal: RecoveryProposal) -> tuple[AuthorizationFacts, EnvironmentState | None]:
        incident = load_incident(proposal.incident_id)
        investigation = self._load_investigation(proposal.incident_id, proposal.investigation_run_id)
        status = self.ledger.incident(proposal.incident_id).status
        state = None
        if proposal.target_service in HARD_ALLOWED_SERVICES:
            state = self.observe(proposal.target_service, proposal.incident_id)
        target = None
        if proposal.action_type == "rollback_deployment" and proposal.target_service in deployer.DEPLOYABLE_SERVICES:
            target = deployer.rollback_target(proposal.target_service, read_history())
        return AuthorizationFacts(
            incident_exists=incident is not None,
            incident_service=incident.service if incident else None,
            incident_status=status,
            investigation_found=investigation is not None,
            investigation_incident_id=(investigation or {}).get("incident", {}).get("incident_id"),
            investigation_status=(investigation or {}).get("status"),
            current_fingerprint=state.fingerprint() if state else "f" * 16,
            service_running=bool(state and state.container_state == "running"),
            running_version=state.running_version if state else None,
            rollback_target=target,
            manifest_versions=deployer.allowed_versions(),
            executions=self.ledger.executions_for(proposal.incident_id),
        ), state

    def _synthetic(self, p: RecoveryProposal, decision: AuthorizationDecision, code: str, why: str) -> AuthorizationResult:
        return AuthorizationResult(
            authorization_id=new_id("AUTH"), proposal_id=p.proposal_id, incident_id=p.incident_id, decision=decision,
            reason_code=code, explanation=why, policy_version=self.policy.policy_version,
            policy_fingerprint=self.policy.fingerprint, state_fingerprint="0" * 16, evaluated_at=now())

    def _record_auth(self, p: RecoveryProposal, auth: AuthorizationResult, actor: str,
                     risk: RiskAssessment | None = None) -> AuthorizationResult:
        self.ledger.save_authorization(auth)
        event = {AuthorizationDecision.AUTHORIZED: "authorization_granted",
                 AuthorizationDecision.ESCALATION_REQUIRED: "escalation_required"}.get(auth.decision, "authorization_denied")
        self.ledger.audit(event, incident_id=p.incident_id, actor=actor, status=auth.decision.value,
                          reason_code=auth.reason_code, proposal_id=p.proposal_id,
                          authorization_id=auth.authorization_id, investigation_run_id=p.investigation_run_id,
                          explanation=auth.explanation, autonomy_mode=self.mode.value,
                          risk_level=risk.level.value if risk else None, human_approval=auth.human_approval,
                          policy_fingerprint=auth.policy_fingerprint)
        return auth

    def _set_incident_status(self, incident_id: str, status: str) -> None:
        ledger = self.ledger.incident(incident_id)
        self.ledger.save_incident(ledger.model_copy(update={"status": status}))
