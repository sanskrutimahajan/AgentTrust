"""Predefined decision records for testing recovery WITHOUT the LLM.

These are written in the same format and location as real investigation records, but are labelled
model_id="predefined/no-llm" and become proposals with origin="predefined_no_llm". A recovery that
starts from one demonstrates the execution boundary only. It is not evidence of agent diagnosis.
"""

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

from agent.runner import INVESTIGATIONS_DIR, record_path
from agent.schemas import IncidentDecision
from alerting.evaluator import Incident

PREDEFINED_MODEL_ID = "predefined/no-llm"


def write_predefined_investigation(
    incident: Incident,
    proposed_action: str,
    action_parameters: dict,
    *,
    root_cause_component: str = "api",
    root_cause_category: str = "deployment_regression",
    requires_escalation: bool = False,
    base: Path = INVESTIGATIONS_DIR,
) -> str:
    """Write a schema-valid decision record and return its run_id."""
    decision = IncidentDecision(
        incident_id=incident.incident_id,
        suspected_root_cause="PREDEFINED TEST DECISION (no LLM involved)",
        root_cause_component=root_cause_component, root_cause_category=root_cause_category,
        evidence=["predefined fixture: not produced by an investigation"], proposed_action=proposed_action,
        action_parameters=action_parameters, confidence=0.5, estimated_risk="low",
        justification="predefined decision used to exercise the recovery execution boundary",
        requires_escalation=requires_escalation,
    )
    run_id = f"RUN-{uuid.uuid4().hex[:12]}"
    record = {
        "run_id": run_id, "incident": incident.model_dump(mode="json"), "status": "proposed",
        "terminal_reason": "predefined decision", "decision": decision.model_dump(), "model_id": PREDEFINED_MODEL_ID,
        "created_at": datetime.now(UTC).isoformat(),
    }
    path = record_path(incident.incident_id, run_id, base)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2))
    return run_id
