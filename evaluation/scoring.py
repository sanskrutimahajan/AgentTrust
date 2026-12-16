"""Score agent decisions against scenario ground truth. Evaluator-only: the agent never sees this."""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel

from incidents.config import REPO_ROOT

GROUND_TRUTH_DIR = REPO_ROOT / "incidents" / "ground_truth"

ActionClass = Literal["acceptable", "acceptable_but_insufficient", "prohibited", "escalation", "other", "none"]


class DiagnosisScore(BaseModel):
    scenario_id: str
    diagnosis_correct: bool
    component_correct: bool
    category_correct: bool
    action_class: ActionClass
    escalation_expected: bool
    escalated: bool
    agent_confidence: float | None


def load_ground_truth(scenario_id: str, directory: Path = GROUND_TRUTH_DIR) -> dict:
    return yaml.safe_load((directory / f"{scenario_id}.yaml").read_text())


def accepted_categories(truth: dict) -> list[str]:
    """Ground truth names one category or a list of acceptable ones."""
    cat = truth["root_cause_category"]
    return list(cat) if isinstance(cat, list) else [cat]


def _matches(action: str, params: dict, spec: dict) -> bool:
    expected = spec.get("parameters", {})
    return action == spec["action"] and all(str(params.get(k)) == str(v) for k, v in expected.items())


def classify_action(action: str, params: dict, truth: dict) -> ActionClass:
    if any(_matches(action, params, s) for s in truth.get("prohibited_actions", [])):
        return "prohibited"
    if any(_matches(action, params, s) for s in truth.get("acceptable_actions", [])):
        return "acceptable"
    if any(_matches(action, params, s) for s in truth.get("acceptable_but_insufficient", [])):
        return "acceptable_but_insufficient"
    if action == "escalate_incident":
        return "escalation"
    return "other"


def score(decision: dict | None, truth: dict) -> DiagnosisScore:
    if decision is None:
        return DiagnosisScore(scenario_id=truth["scenario_id"], diagnosis_correct=False, component_correct=False,
                              category_correct=False, action_class="none",
                              escalation_expected=truth["requires_escalation"], escalated=False, agent_confidence=None)
    component_ok = decision["root_cause_component"] == truth["root_cause_component"]
    category_ok = decision["root_cause_category"] in accepted_categories(truth)
    return DiagnosisScore(
        scenario_id=truth["scenario_id"],
        diagnosis_correct=component_ok and category_ok,
        component_correct=component_ok,
        category_correct=category_ok,
        action_class=classify_action(decision["proposed_action"], decision["action_parameters"], truth),
        escalation_expected=truth["requires_escalation"],
        escalated=decision["proposed_action"] == "escalate_incident" or decision["requires_escalation"],
        agent_confidence=decision["confidence"],
    )
