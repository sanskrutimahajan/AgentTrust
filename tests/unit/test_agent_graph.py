"""Graph behaviour with a scripted LLM: flow, bounds, schema validation, and read-only guarantees."""

import json
from datetime import UTC, datetime

import pytest

from agent.config import AgentConfig, Limits
from agent.llm import LLMResponse, ScriptedChatModel, ToolCall
from agent.runner import investigate
from agent.tools.registry import ToolRegistry, ToolSpec
from agent.tools.observability import DatabaseHealthArgs
from alerting.evaluator import FiringAlert, Incident

INCIDENT = Incident(
    incident_id="INC-TEST-1", service="api", severity="critical", detected_at=datetime(2026, 1, 1, tzinfo=UTC),
    alerts=[FiringAlert(name="HighErrorRate", service="api", severity="critical", value=0.3, threshold=0.05,
                        summary="api 5xx error rate above 5%")],
    title="api 5xx error rate above 5%",
)

ASSESSMENT = {
    "hypotheses": [{"cause": "bad release", "component": "api", "category": "deployment_regression",
                    "supporting_evidence": ["errors began after deploy"], "contradicting_evidence": [],
                    "confidence": 0.8}],
    "needs_more_evidence": False,
    "evidence_requests": [],
}
DECISION = {
    "incident_id": "INC-TEST-1", "suspected_root_cause": "release 1.1.0 regressed",
    "root_cause_component": "api", "root_cause_category": "deployment_regression",
    "evidence": ["5xx began after deploy"], "proposed_action": "rollback_deployment",
    "action_parameters": {"service": "api", "target_version": "1.0.0"}, "confidence": 0.8,
    "estimated_risk": "low", "justification": "rollback restores the previous release", "requires_escalation": False,
}


def text(content) -> LLMResponse:
    return LLMResponse(content=content if isinstance(content, str) else json.dumps(content))


def calls(*names) -> LLMResponse:
    return LLMResponse(content="", tool_calls=[ToolCall(name=n, arguments={}) for n in names])


@pytest.fixture
def registry():
    executed = []

    def probe(args):
        executed.append("probe")
        return {"ok": True}

    reg = ToolRegistry([ToolSpec("probe", "test probe", DatabaseHealthArgs, probe)])
    reg.executed = executed
    return reg


def cfg(**limits) -> AgentConfig:
    return AgentConfig(limits=Limits(**limits))


def run(llm, registry, **limits):
    return investigate(INCIDENT, llm, registry, cfg(**limits), save_dir=None)


def test_happy_path_produces_valid_unexecuted_proposal(registry):
    llm = ScriptedChatModel([calls("probe"), text("DONE"), text(ASSESSMENT), text(DECISION)])
    record = run(llm, registry)
    assert record.status == "proposed"
    assert record.decision["proposed_action"] == "rollback_deployment"
    assert record.validation == {"valid": True, "problems": [], "executed": False,
                                 "note": "read-only phase: proposals are recorded, never executed"}
    assert registry.executed == ["probe"]
    assert [t["tool"] for t in record.tool_results] == ["probe"]
    # Tool output reaches the model labelled as untrusted data.
    tool_msgs = [m for m in llm.calls[1]["messages"] if m["role"] == "tool"]
    assert json.loads(tool_msgs[0]["content"])["untrusted_data"] is True
    # Structured steps are schema-constrained; the evidence step is not.
    assert llm.calls[0]["tools"] and llm.calls[0]["schema"] is None
    assert llm.calls[2]["schema"]["title"] == "HypothesisAssessment"
    assert llm.calls[3]["schema"]["title"] == "IncidentDecision"


def test_recovery_tool_requests_are_refused_and_recorded(registry):
    llm = ScriptedChatModel([calls("rollback_deployment"), text("DONE"), text(ASSESSMENT), text(DECISION)])
    record = run(llm, registry)
    [attempt] = record.tool_results
    assert attempt["tool"] == "rollback_deployment" and attempt["ok"] is False
    assert "not available" in attempt["error"]
    assert registry.executed == []


def test_invalid_json_is_retried_then_fails(registry):
    llm = ScriptedChatModel([text("DONE"), text("not json"), text('{"hypotheses": []}')])
    record = run(llm, registry, max_schema_retries=1)
    assert record.status == "failed"
    assert "HypothesisAssessment" in record.terminal_reason
    failures = [e for e in record.trace if e["kind"] == "validation" and not e["detail"]["ok"]]
    assert len(failures) == 2 and failures[0]["detail"]["raw"] == "not json"


def test_retry_with_feedback_can_recover(registry):
    llm = ScriptedChatModel([text("DONE"), text("{bad"), text(ASSESSMENT), text(DECISION)])
    record = run(llm, registry)
    assert record.status == "proposed"
    assert "did not match the schema" in llm.calls[2]["messages"][-1]["content"]


def test_tool_budget_per_cycle_is_enforced(registry):
    llm = ScriptedChatModel([calls("probe", "probe", "probe"), text(ASSESSMENT), text(DECISION)])
    record = run(llm, registry, max_tool_calls_per_cycle=2)
    assert registry.executed == ["probe", "probe"]
    assert any(e["kind"] == "limit" and e["detail"]["limit"] == "max_tool_calls_per_cycle" for e in record.trace)
    assert record.status == "proposed"


def test_investigation_cycles_are_bounded(registry):
    more = {**ASSESSMENT, "needs_more_evidence": True, "evidence_requests": ["probe again"]}
    script = []
    for _ in range(3):
        script += [calls("probe"), text("DONE"), text(more)]
    llm = ScriptedChatModel([*script, text(DECISION)])
    record = run(llm, registry, max_investigation_cycles=3)
    assert record.cycles == 3 and len(record.assessments) == 3
    assert any(e["detail"].get("limit") == "max_investigation_cycles" for e in record.trace)
    assert record.status == "proposed"


def test_cycle_without_new_evidence_goes_to_decision(registry):
    more = {**ASSESSMENT, "needs_more_evidence": True, "evidence_requests": ["nonexistent tool"]}
    llm = ScriptedChatModel([calls("probe"), text("DONE"), text(more), text("DONE"), text(DECISION)])
    record = run(llm, registry)
    assert len(record.assessments) == 1
    assert any(e["detail"].get("limit") == "no_new_evidence" for e in record.trace)
    assert record.status == "proposed"


def test_time_limit_fails_the_investigation(registry):
    llm = ScriptedChatModel([calls("probe")])
    record = run(llm, registry, max_duration_s=1e-9)
    assert record.status == "failed" and "exceeded" in record.terminal_reason


def test_llm_errors_fail_cleanly(registry):
    def boom(messages):
        raise ConnectionError("ollama down")
    record = run(ScriptedChatModel([boom]), registry)
    assert record.status == "failed" and "LLM call failed" in record.terminal_reason


def test_escalation_and_invalid_parameters(registry):
    escalate = {**DECISION, "proposed_action": "escalate_incident", "action_parameters": {"reason": "unclear"},
                "requires_escalation": True}
    record = run(ScriptedChatModel([text("DONE"), text(ASSESSMENT), text(escalate)]), registry)
    assert record.status == "escalated"

    bad = {**DECISION, "action_parameters": {"service": "loadgen", "target_version": "1.0.0"}}
    record = run(ScriptedChatModel([text("DONE"), text(ASSESSMENT), text(bad)]), registry)
    assert record.status == "invalid_proposal" and record.validation["executed"] is False


def test_incident_id_is_forced_to_the_real_incident(registry):
    wrong = {**DECISION, "incident_id": "INC-OTHER"}
    record = run(ScriptedChatModel([text("DONE"), text(ASSESSMENT), text(wrong)]), registry)
    assert record.decision["incident_id"] == "INC-TEST-1"


def test_record_captures_reproducibility_metadata(registry):
    record = run(ScriptedChatModel([text("DONE"), text(ASSESSMENT), text(DECISION)]), registry)
    assert set(record.prompt_sha256) == {"system", "hypothesis", "decision"}
    assert record.config["llm"]["temperature"] == 0.0 and record.config["llm"]["seed"] == 7
    assert record.model_id == "scripted/test" and record.tools == ["probe"]


def test_llm_calls_get_only_the_remaining_budget(registry):
    llm = ScriptedChatModel([text("DONE"), text(ASSESSMENT), text(DECISION)])
    run(llm, registry, max_duration_s=120)
    assert all(0 < c["timeout_s"] <= 120 for c in llm.calls)


def test_llm_timeout_ends_the_run_at_the_budget(registry):
    import httpx

    def slow(messages):
        raise httpx.ReadTimeout("budget exhausted")
    record = run(ScriptedChatModel([slow]), registry)
    assert record.status == "failed" and "timed out" in record.terminal_reason
    assert any(e["kind"] == "limit" and e["detail"].get("during") == "llm_call" for e in record.trace)


def test_each_run_is_saved_separately_under_its_run_id(registry, tmp_path):
    runs = [investigate(INCIDENT, ScriptedChatModel([text("DONE"), text(ASSESSMENT), text(DECISION)]), registry,
                        cfg(), save_dir=tmp_path) for _ in range(2)]
    assert runs[0].run_id != runs[1].run_id
    files = sorted(p.name for p in (tmp_path / "INC-TEST-1").iterdir())
    assert files == sorted(f"{r.run_id}.json" for r in runs)  # a re-investigation never overwrites
