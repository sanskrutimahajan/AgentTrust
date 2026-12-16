"""One live diagnosis trial with the configured local LLM (slow: ~5-10 min on a laptop).

Run: uv run pytest -m llm -s tests/scenarios. Repeated trials: uv run python -m evaluation.diagnosis_trial
"""

import pytest

from agent.config import load_config
from evaluation.diagnosis_trial import run_trial
from incidents import reset

pytestmark = pytest.mark.llm


def test_agent_diagnoses_faulty_deployment():
    try:
        result = run_trial("faulty_deployment", trial=1, cfg=load_config())
    finally:
        reset.reset(wait_healthy=False)  # never leave the faulty release running
    print(result.get("score"), result.get("decision"))
    assert result["status"] in ("proposed", "escalated"), result.get("terminal_reason") or result.get("error")
    assert result["score"]["diagnosis_correct"], result["decision"]
    assert result["score"]["action_class"] == "acceptable", result["decision"]
