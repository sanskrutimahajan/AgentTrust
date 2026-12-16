"""Phase 4 autonomy modes: risk rule, approval gate, simulated approvers.

Orchestrator tests use PREDEFINED decisions (execution/fixtures.py, model_id predefined/no-llm) and a fake
environment. They test the execution boundary and the approval gate, not agent diagnosis.
"""

import ast
import inspect
import io
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from evaluation.approvers import OracleApprover, RubberStampApprover
from execution import orchestrator as orch_mod
from execution.approval import ApprovalDecision, ApprovalRequest, InteractiveApprover
from execution.autonomy import AutonomyMode, RiskLevel, approval_required, assess_risk
from execution.ledger import Ledger
from execution.orchestrator import RecoveryOrchestrator
from execution.policy import HARD_MAX_RECENT_DEPLOY_WINDOW_S, PolicyError, load_policy
from incidents.deploy_history import DeploymentEvent
from tests.unit.test_recovery_pipeline import INCIDENT, POLICY, FakeOps, env, events, proposal_for, sampler_of  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
WINDOW = POLICY.autonomy.recent_deploy_window_seconds
M = AutonomyMode


def deploy(age_s: float, service="api", kind="deploy", status="succeeded", to="1.1.0") -> DeploymentEvent:
    return DeploymentEvent(event_id=f"E{age_s}", timestamp=NOW - timedelta(seconds=age_s), service=service,
                           from_version="1.0.0", to_version=to, kind=kind, actor="ci-pipeline", summary="x",
                           status=status)


def risk(action="rollback_deployment", history=(), escalation=False, now=NOW):
    return assess_risk(action, "api", escalation, list(history), now, WINDOW)


# --- risk rule (pure) -------------------------------------------------------------------------------

def test_rollback_of_recent_deploy_is_low_risk():
    r = risk(history=[deploy(3600 * 24), deploy(120)])
    assert (r.level, r.reason_code) == (RiskLevel.LOW, "ROLLBACK_OF_RECENT_DEPLOY")
    assert r.last_forward_deploy_at == NOW - timedelta(seconds=120)


@pytest.mark.parametrize("history", [
    [],                                                   # nothing on record
    [deploy(WINDOW + 1)],                                 # deploy too old
    [deploy(WINDOW + 1), deploy(60, status="failed")],    # failed attempts don't count
    [deploy(WINDOW + 1), deploy(60, status="unknown")],   # nor unknown outcomes
    [deploy(WINDOW + 1), deploy(60, service="orders")],   # another service's deploy is irrelevant
    [deploy(WINDOW + 1), deploy(60, kind="rollback")],    # a rollback is not a forward deploy
])
def test_rollback_without_recent_forward_deploy_is_high_risk(history):
    r = risk(history=history)
    assert (r.level, r.reason_code) == (RiskLevel.HIGH, "NO_RECENT_DEPLOY")


def test_window_edge_is_inclusive():
    assert risk(history=[deploy(WINDOW)]).level == RiskLevel.LOW


def test_future_dated_deploy_is_not_trusted():
    assert risk(history=[deploy(-60)]).level == RiskLevel.HIGH


def test_restart_is_high_risk_even_after_a_recent_deploy():
    assert risk("restart_service", [deploy(60)]).level == RiskLevel.HIGH


def test_escalation_is_low_risk_and_agent_requested_escalation_is_high():
    assert risk("escalate_incident").reason_code == "NO_INFRA_CHANGE"
    assert risk(history=[deploy(60)], escalation=True).reason_code == "AGENT_REQUESTED_ESCALATION"


def test_risk_rule_cannot_see_agent_confidence_or_self_estimated_risk():
    params = set(inspect.signature(assess_risk).parameters)
    assert not params & {"confidence", "agent_confidence", "estimated_risk", "proposal"}


@pytest.mark.parametrize("mode,action,level,expected", [
    (M.AUTONOMOUS, "rollback_deployment", RiskLevel.HIGH, False),
    (M.AUTONOMOUS, "restart_service", RiskLevel.HIGH, False),
    (M.HUMAN_APPROVED, "rollback_deployment", RiskLevel.LOW, True),
    (M.HUMAN_APPROVED, "restart_service", RiskLevel.HIGH, True),
    (M.HUMAN_APPROVED, "escalate_incident", RiskLevel.LOW, False),
    (M.RISK_ADAPTIVE, "rollback_deployment", RiskLevel.LOW, False),
    (M.RISK_ADAPTIVE, "rollback_deployment", RiskLevel.HIGH, True),
    (M.RISK_ADAPTIVE, "restart_service", RiskLevel.HIGH, True),
    (M.RISK_ADAPTIVE, "escalate_incident", RiskLevel.LOW, False),
])
def test_approval_matrix(mode, action, level, expected):
    r = risk(action, [deploy(60)] if level == RiskLevel.LOW else [])
    if action != "escalate_incident":
        assert r.level == level
    assert approval_required(mode, action, r) is expected


# --- policy -----------------------------------------------------------------------------------------

def _write_policy(tmp_path, **autonomy):
    raw = yaml.safe_load((ROOT / "policies" / "safety_rules.yaml").read_text())
    if autonomy:
        raw["autonomy"] = autonomy
    else:
        raw.pop("autonomy")
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump(raw))
    return path


def test_policy_window_can_only_narrow_the_hard_limit(tmp_path):
    assert POLICY.autonomy.recent_deploy_window_seconds == HARD_MAX_RECENT_DEPLOY_WINDOW_S
    assert load_policy(_write_policy(tmp_path, recent_deploy_window_seconds=600)).autonomy.recent_deploy_window_seconds == 600
    with pytest.raises(PolicyError):
        load_policy(_write_policy(tmp_path, recent_deploy_window_seconds=HARD_MAX_RECENT_DEPLOY_WINDOW_S + 1))
    with pytest.raises(PolicyError):
        load_policy(_write_policy(tmp_path, recent_deploy_window_seconds=600, auto_approve_all=True))
    # A policy without the section falls back to the hard default.
    assert load_policy(_write_policy(tmp_path)).autonomy.recent_deploy_window_seconds == HARD_MAX_RECENT_DEPLOY_WINDOW_S


# --- orchestrator gate (predefined decisions, fake environment) --------------------------------------

class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class SpyApprover:
    """Records requests; answers with a fixed decision after advancing the fake clock."""

    def __init__(self, approve: bool, clock: FakeClock | None = None, wait_s=60.0, on_review=None, error=None):
        self.approver_id = "test:spy"
        self.approve, self.clock, self.wait_s = approve, clock, wait_s
        self.on_review, self.error, self.requests = on_review, error, []

    def review(self, request: ApprovalRequest) -> ApprovalDecision:
        self.requests.append(request)
        if self.clock:
            self.clock.t += self.wait_s
        if self.on_review:
            self.on_review()
        if self.error:
            raise self.error
        return ApprovalDecision(approved=self.approve, reason="spy says " + ("yes" if self.approve else "no"))


@pytest.fixture
def recent_deploy(env, monkeypatch):
    """Deployment history with the faulty 1.1.0 deployed two minutes ago (as the injector records it)."""
    history = [DeploymentEvent(event_id="E1", timestamp=datetime.now(UTC) - timedelta(minutes=2), service="api",
                               from_version="1.0.0", to_version="1.1.0", kind="deploy", actor="ci-pipeline",
                               summary="Pricing engine v2", status="succeeded")]
    monkeypatch.setattr(orch_mod, "read_history", lambda: history)
    return history


def gated(env, mode, approver=None, kinds=("healthy",), clock=None):
    fast = POLICY.model_copy(update={"verification": POLICY.verification.model_copy(
        update={"observation_window_seconds": 0.0, "settle_timeout_seconds": 0.0})})
    ops = FakeOps(env)
    o = RecoveryOrchestrator(policy=fast, ledger=Ledger(env.tmp / "recovery"), operations=ops,
                             sampler_factory=sampler_of(kinds), investigations_dir=env.tmp / "investigations",
                             mode=mode, approver=approver, clock=clock or FakeClock())
    return o, ops


@pytest.mark.parametrize("mode", [M.HUMAN_APPROVED, M.RISK_ADAPTIVE])
def test_approval_modes_fail_closed_without_an_approver(env, mode):
    with pytest.raises(ValueError, match="requires an approver"):
        gated(env, mode)


def test_autonomous_rollback_runs_without_asking_and_records_risk(env, recent_deploy):
    o, ops = gated(env, M.AUTONOMOUS)
    r = o.submit(proposal_for(o).proposal_id)
    assert r.mode == M.AUTONOMOUS and r.approval is None and r.risk.level == RiskLevel.LOW
    assert r.verification.outcome == "RECOVERED" and len(ops.calls) == 1
    granted = [e for e in o.ledger.audit_events(INCIDENT.incident_id) if e["event_type"] == "authorization_granted"]
    assert granted[0]["autonomy_mode"] == "autonomous" and granted[0]["risk_level"] == "low"


def test_autonomous_restart_runs_and_does_not_recover(env, recent_deploy):
    o, ops = gated(env, M.AUTONOMOUS, kinds=["degraded"])
    r = o.submit(proposal_for(o, "restart_service", {"service": "api"}).proposal_id)
    assert r.risk.level == RiskLevel.HIGH and r.approval is None
    assert ops.calls == [("restart", "api")] and r.verification.outcome == "NOT_RECOVERED"


def test_human_approved_rollback_waits_for_approval_then_recovers(env, recent_deploy):
    clock = FakeClock()
    spy = SpyApprover(True, clock, wait_s=60)
    o, ops = gated(env, M.HUMAN_APPROVED, spy, clock=clock)
    p = proposal_for(o)
    r = o.submit(p.proposal_id)
    req = spy.requests[0]
    assert (req.action_type, req.resolved_target_version, req.risk.level) == ("rollback_deployment", "1.0.0", "low")
    assert r.approval.approved and r.approval.wait_s == 60 and r.approval.approver_id == "test:spy"
    assert r.authorization.decision == "AUTHORIZED"
    assert r.authorization.human_approval == f"test:spy/{r.approval.approval_id}"
    assert r.verification.outcome == "RECOVERED" and len(ops.calls) == 1
    assert events(o) == ["proposal_created", "authorization_granted", "approval_requested", "approval_granted",
                         "authorization_granted", "execution_started", "execution_completed",
                         "verification_started", "verification_completed"]
    assert (o.ledger.root / "approvals" / f"{r.approval.approval_id}.json").is_file()


def test_rejected_approval_executes_nothing(env, recent_deploy):
    spy = SpyApprover(False)
    o, ops = gated(env, M.HUMAN_APPROVED, spy)
    r = o.submit(proposal_for(o, "restart_service", {"service": "api"}).proposal_id)
    assert r.authorization.decision == "APPROVAL_REJECTED" and r.authorization.reason_code == "APPROVER_REJECTED"
    assert r.execution is None and r.verification is None and ops.calls == []
    assert o.ledger.incident(INCIDENT.incident_id).status == "open"
    assert events(o)[-2:] == ["approval_rejected", "authorization_denied"]


def test_risk_adaptive_runs_low_risk_rollback_without_asking(env, recent_deploy):
    spy = SpyApprover(False)  # would reject, but must never be asked
    o, ops = gated(env, M.RISK_ADAPTIVE, spy)
    r = o.submit(proposal_for(o).proposal_id)
    assert spy.requests == [] and r.approval is None
    assert r.risk.reason_code == "ROLLBACK_OF_RECENT_DEPLOY" and r.verification.outcome == "RECOVERED"


def test_risk_adaptive_asks_for_rollback_of_an_old_release(env, monkeypatch):
    old = DeploymentEvent(event_id="E1", timestamp=datetime.now(UTC) - timedelta(days=3), service="api",
                          from_version="1.0.0", to_version="1.1.0", kind="deploy", actor="ci-pipeline",
                          summary="old", status="succeeded")
    monkeypatch.setattr(orch_mod, "read_history", lambda: [old])
    spy = SpyApprover(False)
    o, ops = gated(env, M.RISK_ADAPTIVE, spy)
    r = o.submit(proposal_for(o).proposal_id)
    assert len(spy.requests) == 1 and r.risk.reason_code == "NO_RECENT_DEPLOY"
    assert r.authorization.decision == "APPROVAL_REJECTED" and ops.calls == []


def test_risk_adaptive_restart_with_careless_approver_runs_the_wrong_fix(env, recent_deploy):
    o, ops = gated(env, M.RISK_ADAPTIVE, RubberStampApprover(delay_s=0, sleep=lambda s: None), kinds=["degraded"])
    r = o.submit(proposal_for(o, "restart_service", {"service": "api"}).proposal_id)
    assert r.approval.approved and r.approval.approver_id == "sim:rubber-stamp"
    assert ops.calls == [("restart", "api")] and r.verification.outcome == "NOT_RECOVERED"


@pytest.mark.parametrize("mode", [M.HUMAN_APPROVED, M.RISK_ADAPTIVE])
def test_approver_is_never_asked_about_a_mandatory_denial(env, recent_deploy, mode):
    spy = SpyApprover(True)
    o, ops = gated(env, mode, spy)
    r = o.submit(proposal_for(o, "restart_service", {"service": "postgres"}).proposal_id)
    assert r.authorization.decision == "DENIED" and r.authorization.reason_code == "SERVICE_NOT_ALLOWED"
    assert spy.requests == [] and ops.calls == []


def test_approval_cannot_survive_a_state_change_during_the_wait(env, recent_deploy):
    def someone_deploys():  # the environment changes while the human is thinking
        env.version, env.container_id, env.history_len = "1.0.0", "e" * 12, env.history_len + 1
    spy = SpyApprover(True, on_review=someone_deploys)
    o, ops = gated(env, M.HUMAN_APPROVED, spy)
    r = o.submit(proposal_for(o).proposal_id)
    assert r.approval.approved
    assert r.authorization.decision == "STALE_PROPOSAL" and ops.calls == [] and r.execution is None


def test_exhausted_limit_is_denied_before_anyone_is_asked(env, recent_deploy):
    spy = SpyApprover(True)
    o, ops = gated(env, M.HUMAN_APPROVED, spy, kinds=["degraded"])
    for _ in range(2):  # 1 attempt + 1 retry allowed
        o.submit(proposal_for(o, "restart_service", {"service": "api"}).proposal_id)
    r = o.submit(proposal_for(o, "restart_service", {"service": "api"}).proposal_id)
    assert r.approval is None and r.authorization.reason_code == "MAX_SAME_ACTION_RETRIES"
    assert len(spy.requests) == 2 and len(ops.calls) == 2


def test_failing_approver_counts_as_rejection(env, recent_deploy):
    o, ops = gated(env, M.HUMAN_APPROVED, SpyApprover(True, error=RuntimeError("pager down")))
    r = o.submit(proposal_for(o).proposal_id)
    assert not r.approval.approved and "pager down" in r.approval.reason
    assert r.authorization.decision == "APPROVAL_REJECTED" and ops.calls == []


def test_agent_requested_escalation(env, recent_deploy):
    # Autonomous mode has nobody to ask: the action stays blocked.
    o, ops = gated(env, M.AUTONOMOUS)
    r = o.submit(proposal_for(o, requires_escalation=True).proposal_id)
    assert r.authorization.decision == "ESCALATION_REQUIRED" and ops.calls == []
    # Risk-adaptive treats it as high risk and asks; the approval lifts exactly that rule.
    spy = SpyApprover(True)
    o2, ops2 = gated(env, M.RISK_ADAPTIVE, spy)
    r2 = o2.submit(proposal_for(o2, requires_escalation=True).proposal_id)
    assert spy.requests[0].agent_requested_escalation and r2.risk.reason_code == "AGENT_REQUESTED_ESCALATION"
    assert r2.authorization.decision == "AUTHORIZED" and r2.verification.outcome == "RECOVERED"


def test_escalation_never_needs_approval(env, recent_deploy):
    spy = SpyApprover(False)
    o, ops = gated(env, M.HUMAN_APPROVED, spy)
    r = o.submit(proposal_for(o, "escalate_incident", {"reason": "unclear"}).proposal_id)
    assert spy.requests == [] and r.authorization.decision == "AUTHORIZED"
    assert o.ledger.incident(INCIDENT.incident_id).status == "escalated"


def test_duplicate_submission_replays_gate_result_without_asking_again(env, recent_deploy):
    spy = SpyApprover(True)
    o, ops = gated(env, M.HUMAN_APPROVED, spy)
    p = proposal_for(o)
    first = o.submit(p.proposal_id)
    again = o.submit(p.proposal_id)
    assert again.replayed and again.approval == first.approval and again.mode == M.HUMAN_APPROVED
    assert len(spy.requests) == 1 and len(ops.calls) == 1


# --- simulated approvers ----------------------------------------------------------------------------

def request(action="rollback_deployment", service="api", target="1.0.0") -> ApprovalRequest:
    return ApprovalRequest(incident_id=INCIDENT.incident_id, proposal_id="PROP-abcdef", mode=M.HUMAN_APPROVED,
                           action_type=action, target_service=service, resolved_target_version=target,
                           agent_requested_escalation=False, justification="j", evidence=[], risk=risk(action))


@pytest.mark.parametrize("req,approved", [
    (request(), True),                                           # acceptable
    (request(target="0.9.3"), False),                            # wrong rollback target
    (request("restart_service", target=None), False),            # acceptable but insufficient
    (request("restart_service", "postgres", None), False),       # prohibited
])
def test_oracle_approver_follows_ground_truth(req, approved):
    slept = []
    oracle = OracleApprover("faulty_deployment", delay_s=60, sleep=slept.append)
    assert oracle.review(req).approved is approved and slept == [60]


def test_rubber_stamp_approves_everything_after_its_delay():
    slept = []
    d = RubberStampApprover(delay_s=45, sleep=slept.append).review(request("restart_service", "postgres", None))
    assert d.approved and slept == [45]


@pytest.mark.parametrize("answer,approved", [("y\n", True), ("yes\n", True), ("\n", False), ("n\n", False), ("", False)])
def test_interactive_approver(answer, approved):
    out = io.StringIO()
    d = InteractiveApprover(stream_in=io.StringIO(answer), stream_out=out).review(request())
    assert d.approved is approved and "APPROVAL NEEDED" in out.getvalue()


# --- isolation --------------------------------------------------------------------------------------

def _imports(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


@pytest.mark.parametrize("path", sorted(p for p in (ROOT / "execution").glob("*.py") if p.name != "cli.py"),
                         ids=lambda p: p.name)
def test_execution_core_cannot_reach_ground_truth(path):
    # The CLI is a harness entry point and imports simulated approvers lazily; the core never does.
    for name in _imports(path):
        assert not name.startswith(("evaluation", "incidents.ground_truth", "incidents.scenario")), f"{path}: {name}"
    assert "ground_truth" not in path.read_text()
