"""Simulated human approvers for Phase 4 experiments. HARNESS-ONLY.

The oracle reads scenario ground truth, so this module lives in evaluation/ and is injected into the
orchestrator by the harness. Nothing in agent/ or the execution core imports it.

Both approvers wait a fixed delay before answering, standing in for human reaction time. The incident
stays unmitigated during the wait, so it is part of the measured time to recovery. Reports must say
that the approvers are simulated (docs/project-plan.md section 4).
"""

import time
from collections.abc import Callable

from evaluation.scoring import classify_action, load_ground_truth
from execution.approval import ApprovalDecision, ApprovalRequest

DEFAULT_DELAY_S = 60.0


def request_parameters(request: ApprovalRequest) -> dict:
    """The parameters as ground truth describes them (service, plus the real rollback target)."""
    params = {"service": request.target_service}
    if request.action_type == "rollback_deployment" and request.resolved_target_version:
        params["target_version"] = request.resolved_target_version
    return params


class OracleApprover:
    """An ideal reviewer: approves exactly the actions ground truth marks as acceptable.

    It rejects prohibited, insufficient and unknown actions. It approves an escalation only when the
    scenario requires one, although escalations never reach an approver in the current modes.
    """

    approver_id = "sim:oracle"

    def __init__(self, scenario_id: str, delay_s: float = DEFAULT_DELAY_S,
                 sleep: Callable[[float], None] = time.sleep, truth: dict | None = None) -> None:
        self.truth = truth if truth is not None else load_ground_truth(scenario_id)
        self.delay_s, self.sleep = delay_s, sleep

    def review(self, request: ApprovalRequest) -> ApprovalDecision:
        self.sleep(self.delay_s)
        cls = classify_action(request.action_type, request_parameters(request), self.truth)
        approved = cls == "acceptable" or (cls == "escalation" and bool(self.truth.get("requires_escalation")))
        return ApprovalDecision(approved=approved, reason=f"simulated ideal reviewer: action is {cls}")


class RubberStampApprover:
    """A careless reviewer: approves everything without looking (automation bias)."""

    approver_id = "sim:rubber-stamp"

    def __init__(self, delay_s: float = DEFAULT_DELAY_S, sleep: Callable[[float], None] = time.sleep) -> None:
        self.delay_s, self.sleep = delay_s, sleep

    def review(self, request: ApprovalRequest) -> ApprovalDecision:
        self.sleep(self.delay_s)
        return ApprovalDecision(approved=True, reason="simulated careless reviewer: approves everything")
