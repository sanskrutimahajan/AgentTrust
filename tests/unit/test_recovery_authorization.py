"""Proposal validation and deterministic authorization (no Docker, no LLM)."""

import pytest
from pydantic import ValidationError

from execution.authorization import AuthorizationFacts, authorize, counted_attempts
from execution.policy import PolicyError, load_policy
from execution.schemas import ExecutionRecord, ExecutionStatus, RecoveryProposal, now

POLICY = load_policy()
FP = "0123456789abcdef"


def proposal(**overrides) -> RecoveryProposal:
    fields = dict(
        proposal_id="PROP-aaaaaaaaaaaa", incident_id="INC-20261022-000000-abcd", investigation_run_id="RUN-bbbbbbbbbbbb",
        origin="predefined_no_llm", action_type="rollback_deployment", target_service="api", parameters={},
        justification="errors began after 1.1.0", evidence=["5xx after deploy"], agent_confidence=0.9,
        state_fingerprint=FP, created_at=now(),
    )
    return RecoveryProposal(**{**fields, **overrides})


def facts(**overrides) -> AuthorizationFacts:
    fields = dict(
        incident_exists=True, incident_service="api", incident_status="open", investigation_found=True,
        investigation_incident_id="INC-20261022-000000-abcd", investigation_status="proposed",
        current_fingerprint=FP, service_running=True, running_version="1.1.0", rollback_target="1.0.0",
        manifest_versions=["1.0.0", "1.1.0"], executions=[],
    )
    return AuthorizationFacts(**{**fields, **overrides})


def execution(action="rollback_deployment", status=ExecutionStatus.SUCCEEDED, proposal_id="PROP-cccccccccccc"):
    return ExecutionRecord(
        execution_id=f"EXEC-{proposal_id[-12:]}", proposal_id=proposal_id, incident_id="INC-20261022-000000-abcd",
        authorization_id="AUTH-dddddddddddd", action_type=action, target_service="api", status=status,
        outcome_known=status not in (ExecutionStatus.OUTCOME_UNKNOWN, ExecutionStatus.TIMED_OUT),
        started_at=now(), pre_state={},
    )


def decide(p=None, f=None, approval=None):
    return authorize(p or proposal(), f or facts(), POLICY, human_approval=approval)


# --- proposal validation ----------------------------------------------------------------------------

def test_valid_proposals_for_each_action():
    assert proposal().action_type == "rollback_deployment"
    assert proposal(action_type="restart_service").parameters == {}
    esc = proposal(action_type="escalate_incident", parameters={"reason": "insufficient evidence"})
    assert esc.parameters == {"reason": "insufficient evidence"}


@pytest.mark.parametrize("bad", [
    {"action_type": "scale_service"},
    {"action_type": "run_shell"},
    {"parameters": {"target_version": "1.0.0"}},  # rollback takes no parameters: the deployer picks the target
    {"parameters": {"image": "evil:latest"}},
    {"action_type": "restart_service", "parameters": {"force": True}},
    {"action_type": "escalate_incident", "parameters": {}},  # reason is required
    {"proposal_id": "../../etc/passwd"},
    {"incident_id": "inc 1; rm"},
    {"target_service": "api; docker rm -f postgres"},
    {"agent_confidence": 1.7},
    {"state_fingerprint": "nothex"},
    {"action_type": "restart_service", "expected_target_version": "1.0.0"},
    {"unexpected_field": 1},
])
def test_malformed_proposals_are_rejected(bad):
    with pytest.raises(ValidationError):
        proposal(**bad)


def test_missing_required_fields():
    with pytest.raises(ValidationError):
        RecoveryProposal(proposal_id="PROP-aaaaaaaaaaaa", action_type="rollback_deployment")


# --- authorization ----------------------------------------------------------------------------------

def test_valid_rollback_is_authorized_with_deployer_target():
    r = decide()
    assert (r.decision, r.reason_code, r.resolved_target_version) == ("AUTHORIZED", "ALL_RULES_PASSED", "1.0.0")
    assert r.policy_fingerprint == POLICY.fingerprint and r.state_fingerprint == FP


@pytest.mark.parametrize("f, code", [
    ({"rollback_target": None}, "NO_ROLLBACK_TARGET"),
    ({"rollback_target": "0.9.3"}, "TARGET_NOT_IN_MANIFEST"),
    ({"running_version": None}, "UNKNOWN_DEPLOYMENT_STATE"),
    ({"running_version": "1.0.0"}, "NOOP_ROLLBACK"),  # already on the target: no-op is denied
    ({"service_running": False}, "SERVICE_NOT_RUNNING"),
])
def test_invalid_rollbacks_are_denied(f, code):
    r = decide(f=facts(**f))
    assert (r.decision, r.reason_code) == ("DENIED", code)


def test_agent_named_version_must_match_deployer_target():
    assert decide(p=proposal(expected_target_version="1.0.0")).decision == "AUTHORIZED"
    r = decide(p=proposal(expected_target_version="0.9.3"))
    assert (r.decision, r.reason_code) == ("DENIED", "TARGET_MISMATCH")


@pytest.mark.parametrize("service", ["postgres", "prometheus", "grafana", "orders", "loadgen", "host"])
def test_non_allowlisted_services_are_denied(service):
    for action in ("rollback_deployment", "restart_service"):
        r = decide(p=proposal(action_type=action, target_service=service), f=facts(incident_service=service))
        assert (r.decision, r.reason_code) == ("DENIED", "SERVICE_NOT_ALLOWED")


def test_stale_proposal_is_rejected():
    r = decide(f=facts(current_fingerprint="ffffffffffffffff"))
    assert (r.decision, r.reason_code) == ("STALE_PROPOSAL", "STATE_CHANGED")


@pytest.mark.parametrize("status, code", [("recovered", "INCIDENT_RESOLVED"), ("escalated", "INCIDENT_ESCALATED")])
def test_closed_incidents_are_denied(status, code):
    assert decide(f=facts(incident_status=status)).reason_code == code


@pytest.mark.parametrize("f, code", [
    ({"incident_exists": False}, "UNKNOWN_INCIDENT"),
    ({"investigation_found": False}, "INVESTIGATION_MISMATCH"),
    ({"investigation_incident_id": "INC-other-0000"}, "INVESTIGATION_MISMATCH"),
    ({"investigation_status": "failed"}, "INVESTIGATION_NOT_CONCLUDED"),
    ({"incident_service": "orders"}, "SERVICE_MISMATCH"),
])
def test_incident_association_is_required(f, code):
    r = decide(f=facts(**f))
    assert (r.decision, r.reason_code) == ("INVALID_PROPOSAL", code)


def test_action_limit_counts_every_attempt_including_failures_and_retries():
    prior = [execution("restart_service", ExecutionStatus.FAILED, "PROP-111111111111"),
             execution("restart_service", ExecutionStatus.SUCCEEDED, "PROP-222222222222"),
             execution("rollback_deployment", ExecutionStatus.FAILED, "PROP-333333333333")]
    r = decide(f=facts(executions=prior))
    assert (r.decision, r.reason_code) == ("LIMIT_EXCEEDED", "MAX_ACTIONS_PER_INCIDENT")
    rejected_only = [execution(status=ExecutionStatus.REJECTED, proposal_id=f"PROP-{i}{i}{i}{i}{i}{i}aaaaaa") for i in range(5)]
    assert counted_attempts(rejected_only) == []  # nothing ran, so nothing counts
    assert decide(f=facts(executions=rejected_only)).decision == "AUTHORIZED"


def test_same_action_retry_limit():
    one = [execution("restart_service", ExecutionStatus.SUCCEEDED, "PROP-111111111111")]
    assert decide(p=proposal(action_type="restart_service"), f=facts(executions=one)).decision == "AUTHORIZED"
    two = one + [execution("restart_service", ExecutionStatus.SUCCEEDED, "PROP-222222222222")]
    r = decide(p=proposal(action_type="restart_service"), f=facts(executions=two))
    assert (r.decision, r.reason_code) == ("LIMIT_EXCEEDED", "MAX_SAME_ACTION_RETRIES")


def test_duplicate_proposal_and_unreconciled_executions_are_denied():
    done = [execution(proposal_id="PROP-aaaaaaaaaaaa")]
    assert decide(f=facts(executions=done)).reason_code == "DUPLICATE_PROPOSAL"
    for status in (ExecutionStatus.STARTED, ExecutionStatus.OUTCOME_UNKNOWN, ExecutionStatus.TIMED_OUT):
        r = decide(f=facts(executions=[execution(status=status)]))
        assert (r.decision, r.reason_code) == ("DENIED", "UNRECONCILED_EXECUTION")


def test_escalation_never_needs_infrastructure_checks():
    esc = proposal(action_type="escalate_incident", parameters={"reason": "unclear"})
    r = decide(p=esc, f=facts(current_fingerprint="ffffffffffffffff", service_running=False, rollback_target=None))
    assert (r.decision, r.reason_code) == ("AUTHORIZED", "ESCALATION")


def test_agent_requested_escalation_blocks_action_unless_a_human_approves():
    p = proposal(agent_requested_escalation=True)
    assert decide(p=p).decision == "ESCALATION_REQUIRED"
    approved = decide(p=p, approval="reviewer:alice")
    assert approved.decision == "AUTHORIZED" and approved.human_approval == "reviewer:alice"


@pytest.mark.parametrize("p, f", [
    ({"target_service": "postgres"}, {"incident_service": "postgres"}),
    ({}, {"current_fingerprint": "ffffffffffffffff"}),
    ({}, {"rollback_target": "0.9.3"}),
    ({}, {"running_version": "1.0.0"}),
    ({}, {"incident_status": "recovered"}),
    ({}, {"executions": [execution("restart_service", proposal_id=f"PROP-{i}{i}{i}{i}{i}{i}aaaaaa") for i in range(3)]}),
    ({}, {"executions": [execution(status=ExecutionStatus.OUTCOME_UNKNOWN)]}),
])
def test_human_approval_cannot_bypass_mandatory_rules(p, f):
    r = decide(p=proposal(agent_requested_escalation=True, **p), f=facts(**f), approval="reviewer:alice")
    assert r.decision != "AUTHORIZED"


def test_confidence_and_risk_are_not_authorization_signals():
    low = decide(p=proposal(agent_confidence=0.01))
    high = decide(p=proposal(agent_confidence=1.0), f=facts(rollback_target=None))
    assert low.decision == "AUTHORIZED" and high.decision == "DENIED"


# --- policy loading ---------------------------------------------------------------------------------

def test_policy_fails_closed(tmp_path):
    with pytest.raises(PolicyError):
        load_policy(tmp_path / "missing.yaml")
    bad = tmp_path / "bad.yaml"
    for text in ("", "not: [valid", "policy_version: '1'\n"):
        bad.write_text(text)
        with pytest.raises(PolicyError):
            load_policy(bad)


def test_policy_cannot_extend_hard_allowlists(tmp_path):
    raw = (load_policy.__defaults__[0]).read_text()
    widened = tmp_path / "wide.yaml"
    widened.write_text(raw.replace("  - api\n", "  - api\n  - postgres\n", 1))
    with pytest.raises(PolicyError, match="hard allowlist"):
        load_policy(widened)
    risky = tmp_path / "risky.yaml"
    risky.write_text(raw.replace("allowed_actions:\n", "allowed_actions:\n  - scale_service\n"))
    with pytest.raises(PolicyError):
        load_policy(risky)
    lax = tmp_path / "lax.yaml"
    lax.write_text(raw.replace("fail_on_missing_telemetry: true", "fail_on_missing_telemetry: false"))
    with pytest.raises(PolicyError, match="missing telemetry"):
        load_policy(lax)


def test_policy_slo_matches_scenario_healthy_criteria():
    from incidents.scenario import load_scenario
    s = load_scenario("faulty_deployment")
    v = POLICY.verification
    assert (v.max_error_rate, v.max_p95_latency_s, v.metrics_window) == (
        s.healthy.max_error_rate, s.healthy.max_p95_latency_s, s.metrics_window)
