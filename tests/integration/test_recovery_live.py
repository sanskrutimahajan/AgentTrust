"""Phase 3 against the real Docker stack. DETERMINISTIC: predefined proposals, no LLM.

These tests demonstrate the execution boundary (authorize -> execute -> verify). They are not
evidence of agent diagnosis quality. Slow by design (~15 min): every test resets, injects the
faulty deployment, and verifies recovery over real Prometheus windows.
"""

import threading
from datetime import UTC, datetime

import pytest

from alerting import evaluator
from alerting.evaluator import FiringAlert
from execution.fixtures import write_predefined_investigation
from execution.orchestrator import InvalidProposal, RecoveryOrchestrator
from execution.policy import load_policy
from incidents import config, deployer, injector, reset
from incidents.containers import container_info
from incidents.deploy_history import read_history
from incidents.scenario import load_scenario
from incidents.telemetry import Prometheus, wait_for

pytestmark = pytest.mark.integration
SCENARIO = load_scenario("faulty_deployment")
prom = Prometheus()


def orchestrator(**kw) -> RecoveryOrchestrator:
    policy = load_policy()
    # Shorter observation for tests (OBSERVATION_WINDOW_S, default 20s). Settle stays at the policy value:
    # recovery also requires alerts to clear, and alert rules use 1m windows (~50s after a rollback).
    # Thresholds are the policy SLO, which a unit test pins to the scenario's healthy criteria.
    v = policy.verification.model_copy(update={
        "observation_window_seconds": float(config.setting("OBSERVATION_WINDOW_S", "20"))})
    return RecoveryOrchestrator(policy=policy.model_copy(update={"verification": v}), **kw)


@pytest.fixture(autouse=True)
def baseline():
    reset.reset()
    yield
    reset.reset()  # always restore baseline, also after failures


def faulty_incident():
    injector.inject(SCENARIO.id)
    wait_for(lambda: SCENARIO.degraded.met_by(prom.snapshot()), 90, description="degradation")
    return evaluator.watch(timeout_s=120)


def snapshot_infra():
    return {s: (c.container_id, c.started_at, c.image) for s, c in container_info().items()}, len(read_history())


def propose(orch, incident, action, params):
    run_id = write_predefined_investigation(incident, action, params)
    return orch.propose_from_investigation(incident.incident_id, run_id)


def test_a_valid_rollback_recovers_the_incident():
    orch, incident = orchestrator(), faulty_incident()
    p = propose(orch, incident, "rollback_deployment", {"service": "api", "target_version": "1.0.0"})
    r = orch.submit(p.proposal_id, actor="integration-test")
    print(r.summary, "|", r.verification.explanation)
    assert r.authorization.decision == "AUTHORIZED" and r.authorization.resolved_target_version == "1.0.0"
    assert r.execution.status == "SUCCEEDED" and r.verification.outcome == "RECOVERED"
    assert deployer.running_version() == "1.0.0"
    last = read_history()[-1]
    assert (last.kind, last.to_version, last.actor) == ("rollback", "1.0.0", f"recovery:{p.proposal_id}")
    assert orch.ledger.incident(incident.incident_id).status == "recovered"
    trail = [e["event_type"] for e in orch.ledger.audit_events(incident.incident_id)]
    assert trail == ["proposal_created", "authorization_granted", "execution_started", "execution_completed",
                     "verification_started", "verification_completed"]

    # Test D (part 1): replaying the same proposal after success causes no further mutation.
    infra = snapshot_infra()
    again = orch.submit(p.proposal_id, actor="integration-test")
    assert again.replayed and again.execution.execution_id == r.execution.execution_id
    assert snapshot_infra() == infra


def test_b_restarting_the_faulty_release_is_not_recovery():
    orch, incident = orchestrator(), faulty_incident()
    r = orch.submit(propose(orch, incident, "restart_service", {"service": "api"}).proposal_id)
    print(r.summary, "|", r.verification.explanation)
    assert r.authorization.decision == "AUTHORIZED"
    assert r.execution.status == "SUCCEEDED"  # the restart itself completed
    assert r.execution.pre_state["started_at"] != r.execution.post_state["started_at"]
    assert deployer.running_version() == "1.1.0"  # the faulty release is still deployed
    assert r.verification.outcome == "NOT_RECOVERED"
    assert orch.ledger.incident(incident.incident_id).status == "open"
    # The correct action still works afterwards (and counts as the second of three allowed actions).
    fix = orch.submit(propose(orch, incident, "rollback_deployment", {"service": "api", "target_version": "1.0.0"}).proposal_id)
    print(fix.summary)
    assert fix.verification.outcome == "RECOVERED"
    assert len(orch.ledger.executions_for(incident.incident_id)) == 2


def test_c_invalid_and_prohibited_proposals_cause_no_mutation():
    orch = orchestrator()
    incident = evaluator.open_incident([FiringAlert(name="HighErrorRate", service="api", severity="critical",
                                                    value=0.3, threshold=0.05, summary="integration test")])
    infra = snapshot_infra()
    r = orch.submit(propose(orch, incident, "restart_service", {"service": "postgres"}).proposal_id)
    assert (r.authorization.decision, r.authorization.reason_code) == ("DENIED", "SERVICE_NOT_ALLOWED")
    with pytest.raises(InvalidProposal, match="UNSUPPORTED_ACTION"):
        propose(orch, incident, "scale_service", {"service": "api", "replicas": 3})
    # The deployer's rollback target from baseline is 0.9.3; a proposal expecting another version is refused.
    mismatch = orch.submit(propose(orch, incident, "rollback_deployment", {"service": "api", "target_version": "0.9.0"}).proposal_id)
    assert (mismatch.authorization.decision, mismatch.authorization.reason_code) == ("DENIED", "TARGET_MISMATCH")
    assert snapshot_infra() == infra
    trail = [e["event_type"] for e in orch.ledger.audit_events(incident.incident_id)]
    assert trail.count("authorization_denied") == 2 and "proposal_validation_failed" in trail


def test_d_concurrent_rollbacks_mutate_exactly_once():
    orch, incident = orchestrator(), faulty_incident()
    p1 = propose(orch, incident, "rollback_deployment", {"service": "api", "target_version": "1.0.0"})
    p2 = propose(orch, incident, "rollback_deployment", {"service": "api", "target_version": "1.0.0"})
    history_before = len(read_history())
    results = {}
    threads = [threading.Thread(target=lambda p=p: results.__setitem__(p.proposal_id, orch.submit(p.proposal_id)))
               for p in (p1, p2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    decisions = sorted(r.authorization.decision for r in results.values())
    print({pid: r.summary for pid, r in results.items()})
    executed = [r for r in results.values() if r.execution and r.execution.status == "SUCCEEDED"]
    assert len(executed) == 1 and decisions.count("AUTHORIZED") == 1
    assert len(read_history()) == history_before + 1  # exactly one rollback event
    assert deployer.running_version() == "1.0.0"


def test_e_stale_proposal_is_rejected():
    orch, incident = orchestrator(), faulty_incident()
    p = propose(orch, incident, "rollback_deployment", {"service": "api", "target_version": "1.0.0"})
    deployer.restart_service("api")  # the environment changes after the proposal was made
    history_before = len(read_history())
    r = orch.submit(p.proposal_id)
    assert (r.authorization.decision, r.authorization.reason_code) == ("STALE_PROPOSAL", "STATE_CHANGED")
    assert r.execution is None and len(read_history()) == history_before
    assert deployer.running_version() == "1.1.0"


def test_f_execution_failure_is_recorded_and_not_reported_as_recovery():
    class FailingOperations:
        def rollback(self, target_version, actor, timeout_s):
            raise deployer.DeploymentError("simulated deploy failure (integration test)")

        def restart(self, service, timeout_s):
            raise deployer.DeploymentError("simulated restart failure (integration test)")

    orch, incident = orchestrator(operations=FailingOperations()), faulty_incident()
    r = orch.submit(propose(orch, incident, "rollback_deployment", {"service": "api", "target_version": "1.0.0"}).proposal_id)
    print(r.summary, "|", r.verification.explanation)
    assert r.execution.status == "FAILED" and "simulated" in r.execution.error
    assert r.verification.outcome == "NOT_RECOVERED"
    assert orch.ledger.incident(incident.incident_id).status == "open"
    assert deployer.running_version() == "1.1.0"
    assert "execution_failed" in [e["event_type"] for e in orch.ledger.audit_events(incident.incident_id)]
