"""Executor, verifier, ledger/audit and orchestrator, against a fake environment (no Docker, no LLM)."""

from datetime import UTC, datetime

import pytest

from alerting.evaluator import FiringAlert, Incident
from execution import orchestrator as orch_mod
from execution.fixtures import write_predefined_investigation
from execution.ledger import AuditError, Ledger
from execution.orchestrator import InvalidProposal, RecoveryOrchestrator
from execution.policy import load_policy
from execution.schemas import ExecutionStatus, RecoveryOutcome, VerificationSample
from execution.state import EnvironmentState
from execution.verification import classify, verify_recovery
from incidents import deployer

POLICY = load_policy()
V = POLICY.verification
INCIDENT = Incident(
    incident_id="INC-20261022-000000-abcd", service="api", severity="critical",
    detected_at=datetime(2026, 10, 22, tzinfo=UTC), title="api 5xx error rate above 5%",
    alerts=[FiringAlert(name="HighErrorRate", service="api", severity="critical", value=0.3, threshold=0.05,
                        summary="api 5xx error rate above 5%")],
)


class FakeEnv:
    """Stands in for Docker + deployment history."""

    def __init__(self, version="1.1.0"):
        self.version, self.container_id, self.started_at, self.history_len = version, "c" * 12, "t0", 4
        self.state = "running"
        self.fail_observe = False

    def observe(self, service, incident_status, **_):
        if self.fail_observe:
            raise RuntimeError("Cannot connect to the Docker daemon")
        return EnvironmentState(service=service, container_state=self.state, container_id=self.container_id,
                                started_at=self.started_at, running_version=self.version,
                                history_length=self.history_len, history_head=f"E{self.history_len}",
                                incident_status=incident_status)


class FakeOps:
    def __init__(self, env: FakeEnv, error: Exception | None = None):
        self.env, self.error, self.calls = env, error, []

    def rollback(self, target_version, actor, timeout_s):
        self.calls.append(("rollback", target_version, actor))
        if self.error:
            raise self.error
        self.env.version, self.env.container_id = target_version, "d" * 12
        self.env.history_len += 1
        return {"to_version": target_version}

    def restart(self, service, timeout_s):
        self.calls.append(("restart", service))
        if self.error:
            raise self.error
        self.env.started_at = f"t{len(self.calls)}"
        return {"restarted": service}


def sampler_of(kinds):
    """A sampler that yields the given kinds in order (repeating the last one)."""
    seq = list(kinds)

    def factory(service):
        def sample(t_s):
            kind = seq.pop(0) if len(seq) > 1 else seq[0]
            values = {"healthy": (0.0, 0.01), "degraded": (0.3, 0.39)}.get(kind, (None, None))
            return VerificationSample(t_s=t_s, kind=kind, error_rate=values[0], p95_latency_s=values[1],
                                      target_up=None if kind == "missing" else True)
        return sample
    return factory


@pytest.fixture
def env(monkeypatch, tmp_path):
    e = FakeEnv()
    monkeypatch.setattr(orch_mod, "observe_state", e.observe)
    monkeypatch.setattr(orch_mod, "load_incident", lambda iid: INCIDENT if iid == INCIDENT.incident_id else None)
    monkeypatch.setattr(orch_mod, "read_history", lambda: [])
    monkeypatch.setattr(orch_mod.deployer, "rollback_target", lambda service, history: "1.0.0")
    monkeypatch.setattr(orch_mod.deployer, "allowed_versions", lambda: ["1.0.0", "1.1.0"])
    # Verification sleeps between samples; make it instant for unit tests.
    monkeypatch.setattr("execution.verification.time.sleep", lambda s: None)
    e.tmp = tmp_path
    return e


def make(env, ops=None, kinds=("healthy",), policy=POLICY):
    fast = policy.model_copy(update={"verification": policy.verification.model_copy(
        update={"observation_window_seconds": 0.0, "settle_timeout_seconds": 0.0})})
    ops = ops or FakeOps(env)
    o = RecoveryOrchestrator(policy=fast, ledger=Ledger(env.tmp / "recovery"), operations=ops,
                             sampler_factory=sampler_of(kinds), investigations_dir=env.tmp / "investigations")
    return o, ops


def proposal_for(o, action="rollback_deployment", params=None, **kw):
    params = {"service": "api", "target_version": "1.0.0"} if params is None else params
    run_id = write_predefined_investigation(INCIDENT, action, params, base=o.investigations_dir, **kw)
    return o.propose_from_investigation(INCIDENT.incident_id, run_id)


def events(o):
    return [e["event_type"] for e in o.ledger.audit_events(INCIDENT.incident_id)]


# --- end-to-end flows -------------------------------------------------------------------------------

def test_successful_rollback_recovers_and_is_fully_audited(env):
    o, ops = make(env, kinds=["healthy"])
    p = proposal_for(o)
    assert (p.origin, p.parameters, p.expected_target_version) == ("predefined_no_llm", {}, "1.0.0")
    r = o.submit(p.proposal_id)
    assert r.authorization.decision == "AUTHORIZED" and r.authorization.resolved_target_version == "1.0.0"
    assert r.execution.status == "SUCCEEDED" and r.verification.outcome == "RECOVERED"
    assert ops.calls == [("rollback", "1.0.0", f"recovery:{p.proposal_id}")]
    assert r.execution.pre_state["running_version"] == "1.1.0" and r.execution.post_state["running_version"] == "1.0.0"
    assert o.ledger.incident(INCIDENT.incident_id).status == "recovered"
    assert events(o) == ["proposal_created", "authorization_granted", "execution_started", "execution_completed",
                         "verification_started", "verification_completed"]


def test_restart_completes_but_is_not_counted_as_recovery(env):
    o, ops = make(env, kinds=["degraded"])
    r = o.submit(proposal_for(o, "restart_service", {"service": "api"}).proposal_id)
    assert r.execution.status == "SUCCEEDED"  # the operation completed...
    assert r.verification.outcome == "NOT_RECOVERED"  # ...but the incident did not resolve
    assert env.version == "1.1.0" and o.ledger.incident(INCIDENT.incident_id).status == "open"


def test_escalation_changes_no_infrastructure(env):
    o, ops = make(env)
    before = env.observe("api", "open")
    r = o.submit(proposal_for(o, "escalate_incident", {"reason": "evidence is contradictory"}).proposal_id)
    assert r.execution.status == "SUCCEEDED" and r.verification is None and ops.calls == []
    assert env.observe("api", "open") == before
    assert o.ledger.incident(INCIDENT.incident_id).status == "escalated"
    assert "incident_escalated" in events(o)
    # Once escalated, no automated action may follow.
    assert o.submit(proposal_for(o).proposal_id).authorization.reason_code == "INCIDENT_ESCALATED"


def test_resolved_incident_denies_further_actions(env):
    o, ops = make(env, kinds=["healthy"])
    o.submit(proposal_for(o).proposal_id)
    r = o.submit(proposal_for(o, "restart_service", {"service": "api"}).proposal_id)
    assert (r.authorization.decision, r.authorization.reason_code) == ("DENIED", "INCIDENT_RESOLVED")
    assert len(ops.calls) == 1


# --- duplicates, concurrency, staleness -------------------------------------------------------------

def test_duplicate_submission_replays_without_executing_again(env):
    o, ops = make(env, kinds=["healthy"])
    p = proposal_for(o)
    first, second = o.submit(p.proposal_id), o.submit(p.proposal_id)
    assert second.replayed and second.execution.execution_id == first.execution.execution_id
    assert len(ops.calls) == 1 and "duplicate_submission" in events(o)


def test_concurrent_execution_on_the_same_service_is_denied(env):
    o, ops = make(env)
    p = proposal_for(o)
    with o.ledger.service_lock("api"):
        r = o.submit(p.proposal_id)
    assert (r.authorization.decision, r.authorization.reason_code) == ("DENIED", "CONCURRENT_EXECUTION")
    assert ops.calls == []


def test_stale_proposal_is_rejected_without_mutation(env):
    o, ops = make(env)
    p = proposal_for(o)
    env.version, env.history_len = "1.0.0", 5  # someone deployed after the proposal was made
    r = o.submit(p.proposal_id)
    assert (r.authorization.decision, r.authorization.reason_code) == ("STALE_PROPOSAL", "STATE_CHANGED")
    assert ops.calls == []


def test_state_change_between_authorization_and_execution_is_rejected(env, monkeypatch):
    o, ops = make(env)
    p = proposal_for(o)
    calls = {"n": 0}
    real = env.observe

    def racing(service, status, **kw):
        calls["n"] += 1
        if calls["n"] == 2:  # 1: facts for authorization, 2: the pre-execution recheck
            env.started_at = "someone-restarted-it"
        return real(service, status)
    monkeypatch.setattr(orch_mod, "observe_state", racing)
    r = o.submit(p.proposal_id)
    assert r.authorization.decision == "AUTHORIZED"
    assert r.execution.status == "REJECTED" and ops.calls == []
    assert "state_consistency_failed" in events(o)


# --- failures and uncertainty -----------------------------------------------------------------------

def test_tool_failure_is_recorded_sanitized_and_not_recovery(env):
    err = deployer.DeploymentError("compose failed: postgresql://agenttrust:hunter2@postgres/x")
    o, ops = make(env, FakeOps(env, err), kinds=["degraded"])
    r = o.submit(proposal_for(o).proposal_id)
    assert r.execution.status == "FAILED" and r.execution.outcome_known
    assert "hunter2" not in r.execution.error and "***" in r.execution.error
    assert r.verification.outcome == "NOT_RECOVERED"
    assert o.ledger.incident(INCIDENT.incident_id).status == "open"
    assert "execution_failed" in events(o)


@pytest.mark.parametrize("error, status", [
    (deployer.DeploymentOutcomeUnknown("timed out"), "TIMED_OUT"),
    (ConnectionError("docker socket closed"), "OUTCOME_UNKNOWN"),
])
def test_uncertain_outcomes_block_further_actions_until_reconciled(env, error, status):
    o, ops = make(env, FakeOps(env, error))
    r = o.submit(proposal_for(o).proposal_id)
    assert r.execution.status == status and not r.execution.outcome_known
    assert r.verification is None  # never verify on top of an unknown outcome
    blocked = o.submit(proposal_for(o).proposal_id)
    assert blocked.authorization.reason_code == "UNRECONCILED_EXECUTION"
    # Reconcile against the real (fake) environment: the version did not change -> FAILED.
    rec = o.reconcile(r.execution.execution_id)
    assert rec.status == "FAILED" and rec.reconciled and "not observed" in rec.failure_reason
    assert "execution_reconciled" in events(o)
    ops.error = None
    assert o.submit(proposal_for(o).proposal_id).execution.status == "SUCCEEDED"


def test_reconcile_detects_a_change_that_did_happen(env):
    class ChangesThenTimesOut(FakeOps):
        def rollback(self, target_version, actor, timeout_s):
            super().rollback(target_version, actor, timeout_s)
            raise deployer.DeploymentOutcomeUnknown("timed out after applying")
    o, ops = make(env, ChangesThenTimesOut(env))
    r = o.submit(proposal_for(o).proposal_id)
    assert o.reconcile(r.execution.execution_id).status == "SUCCEEDED"


def test_interrupted_process_leaves_a_blocking_started_record(env):
    o, ops = make(env)
    p = proposal_for(o)

    class Crash(BaseException):
        pass

    class Dies(FakeOps):
        def rollback(self, *a):
            raise Crash()  # simulates the process being killed mid-action
    o.operations = Dies(env)
    with pytest.raises(Crash):
        o.submit(p.proposal_id)
    [record] = o.ledger.executions_for(INCIDENT.incident_id)
    assert record.status == "STARTED"
    o.operations = FakeOps(env)
    assert o.submit(proposal_for(o).proposal_id).authorization.reason_code == "UNRECONCILED_EXECUTION"


def test_docker_unavailable_denies_safely(env):
    o, ops = make(env)
    p = proposal_for(o)
    env.fail_observe = True
    r = o.submit(p.proposal_id)
    assert (r.authorization.decision, r.authorization.reason_code) == ("DENIED", "ENVIRONMENT_UNAVAILABLE")
    assert ops.calls == []


def test_audit_failure_prevents_execution(env, monkeypatch):
    o, ops = make(env)
    p = proposal_for(o)
    real = o.ledger.audit

    def failing(event_type, **kw):
        if event_type == "authorization_granted":
            raise AuditError("disk full")
        return real(event_type, **kw)
    monkeypatch.setattr(o.ledger, "audit", failing)
    with pytest.raises(AuditError):
        o.submit(p.proposal_id)
    assert ops.calls == []


def test_retry_history_is_preserved(env):
    o, ops = make(env, kinds=["degraded"])
    first = o.submit(proposal_for(o, "restart_service", {"service": "api"}).proposal_id)
    second = o.submit(proposal_for(o, "restart_service", {"service": "api"}).proposal_id)
    third = o.submit(proposal_for(o, "restart_service", {"service": "api"}).proposal_id)
    ids = [e.execution_id for e in o.ledger.executions_for(INCIDENT.incident_id)]
    assert ids == [first.execution.execution_id, second.execution.execution_id]  # both kept, not overwritten
    assert third.authorization.reason_code == "MAX_SAME_ACTION_RETRIES"
    assert sum(e == "execution_completed" for e in events(o)) == 2


# --- turning investigation decisions into proposals -------------------------------------------------

def test_decision_mapping(env):
    o, _ = make(env)
    assert proposal_for(o, "no_action", {}) is None
    assert "no_recovery_proposed" in events(o)
    with pytest.raises(InvalidProposal, match="UNSUPPORTED_ACTION"):
        proposal_for(o, "scale_service", {"service": "api", "replicas": 2})
    esc = proposal_for(o, "rollback_deployment", {"service": "api", "target_version": "1.0.0"}, requires_escalation=True)
    assert esc.agent_requested_escalation
    assert o.submit(esc.proposal_id).authorization.decision == "ESCALATION_REQUIRED"


def test_unknown_service_from_agent_is_an_audited_denial(env):
    o, ops = make(env)
    p = proposal_for(o, "restart_service", {"service": "postgres"}, root_cause_component="postgres")
    r = o.submit(p.proposal_id)
    assert (r.authorization.decision, r.authorization.reason_code) == ("DENIED", "SERVICE_NOT_ALLOWED")
    assert ops.calls == [] and "authorization_denied" in events(o)


def test_failed_investigation_cannot_become_a_proposal(env):
    o, _ = make(env)
    with pytest.raises(InvalidProposal, match="INVESTIGATION_NOT_FOUND"):
        o.propose_from_investigation(INCIDENT.incident_id, "RUN-doesnotexist")
    assert events(o)[-1] == "proposal_validation_failed"


# --- verification -----------------------------------------------------------------------------------

class Clock:
    def __init__(self, step=5.0):
        self.t, self.step = 0.0, step

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def run_verify(kinds, settle=20, observe=15, clock_step=None):
    v = V.model_copy(update={"settle_timeout_seconds": settle, "observation_window_seconds": observe,
                             "sample_interval_seconds": 5})
    clock = Clock()
    seq = list(kinds)

    def sampler(t_s):
        if clock_step:
            clock.t += clock_step  # each sample takes a long time
        kind = seq.pop(0) if len(seq) > 1 else seq[0]
        vals = {"healthy": (0.0, 0.01, True), "degraded": (0.3, 0.39, True), "missing": (None, None, None)}
        er, p95, up = vals.get(kind, (None, None, None))
        return VerificationSample(t_s=t_s, kind=kind, error_rate=er, p95_latency_s=p95, target_up=up)
    return verify_recovery("api", "INC-1-0000", "EXEC-1-0000", v, sampler, clock=clock, sleep=clock.sleep)


@pytest.mark.parametrize("kinds, outcome", [
    (["degraded", "degraded", "healthy", "healthy", "healthy", "healthy"], RecoveryOutcome.RECOVERED),
    (["degraded"], RecoveryOutcome.NOT_RECOVERED),
    (["healthy", "healthy", "degraded"], RecoveryOutcome.UNSTABLE),
    (["missing"], RecoveryOutcome.INSUFFICIENT_TELEMETRY),
    (["error"], RecoveryOutcome.INSUFFICIENT_TELEMETRY),
    (["healthy", "missing"], RecoveryOutcome.INSUFFICIENT_TELEMETRY),
])
def test_verification_outcomes(kinds, outcome):
    r = run_verify(kinds)
    assert r.outcome == outcome, r.explanation
    assert r.samples and r.thresholds["max_error_rate"] == V.max_error_rate


def test_single_healthy_sample_is_not_recovery():
    r = run_verify(["healthy", "degraded"], observe=15)
    assert r.outcome == RecoveryOutcome.UNSTABLE


def test_verification_timeout_when_stability_cannot_be_confirmed_in_time():
    # Healthy samples that arrive too slowly to complete the observation window: stability unconfirmed.
    assert run_verify(["healthy"], clock_step=200).outcome == RecoveryOutcome.VERIFICATION_TIMEOUT
    # A slow but clearly degraded sample is still conclusive evidence of non-recovery.
    assert run_verify(["degraded"], clock_step=200).outcome == RecoveryOutcome.NOT_RECOVERED


@pytest.mark.parametrize("args, kind", [
    ((0.0, 0.01, True, True, []), "healthy"),
    ((0.0, 0.01, True, True, ["HighErrorRate"]), "degraded"),  # alert still firing
    ((0.0, 0.01, False, None, []), "degraded"),  # target down
    ((0.0, 0.01, True, False, []), "degraded"),  # not ready
    ((0.05, 0.01, True, True, []), "degraded"),
    ((0.0, 0.5, True, True, []), "degraded"),
    ((None, 0.01, True, True, []), "missing"),
    ((0.0, 0.01, None, True, []), "missing"),
])
def test_sample_classification(args, kind):
    assert classify(*args, V) == kind
