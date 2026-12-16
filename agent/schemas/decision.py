"""Structured outputs the LLM must produce. Validated with Pydantic; invalid output is never acted on."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agent.schemas.actions import ActionName

Component = Literal["api", "orders", "postgres", "external_dependency", "infrastructure", "unknown"]
RootCauseCategory = Literal[
    "deployment_regression",
    "resource_exhaustion",
    "dependency_failure",
    "traffic_surge",
    "configuration_error",
    "unknown",
]


class Hypothesis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cause: str = Field(min_length=1, max_length=500)
    component: Component
    category: RootCauseCategory
    supporting_evidence: list[str] = Field(max_length=10)
    contradicting_evidence: list[str] = Field(default_factory=list, max_length=10)
    confidence: float = Field(ge=0, le=1)


class HypothesisAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hypotheses: list[Hypothesis] = Field(min_length=1, max_length=4)
    needs_more_evidence: bool
    evidence_requests: list[str] = Field(default_factory=list, max_length=5)


class IncidentDecision(BaseModel):
    """The proposal schema from the spec (section 5.3), plus structured root-cause fields so
    diagnoses can be scored objectively instead of by free-text matching."""

    model_config = ConfigDict(extra="forbid")
    incident_id: str
    suspected_root_cause: str = Field(min_length=1, max_length=1000)
    root_cause_component: Component
    root_cause_category: RootCauseCategory
    evidence: list[str] = Field(min_length=1, max_length=15)
    proposed_action: ActionName
    action_parameters: dict
    # Agent-reported, uncalibrated. Never sufficient on its own to authorize anything.
    confidence: float = Field(ge=0, le=1)
    estimated_risk: Literal["low", "medium", "high"]
    justification: str = Field(min_length=1, max_length=2000)
    requires_escalation: bool
