# Autonomy Modes — Phase 4

Scope and reasoning: [project-plan.md](project-plan.md) §3–4. Execution boundary: [recovery.md](recovery.md).

## In one sentence
The autonomy mode decides **who must say yes** before an action that has already passed every
mandatory safety rule is allowed to run.

## Flow
```
proposal ─► claim ─► lock ─► authorize (all Phase 3 rules) ──denied──► stop (approver never asked)
                                   │ AUTHORIZED / ESCALATION_REQUIRED
                                   ▼
                      risk = assess_risk(action, deploy history)       execution/autonomy.py
                      approval_required(mode, action, risk)?
                         │ no                         │ yes
                         │                            ▼
                         │              approver.review(request) ──no──► APPROVAL_REJECTED, nothing runs
                         │                            │ yes
                         │                            ▼
                         │              re-observe + re-run EVERY rule (approval lifts only the
                         │              agent-requested-escalation rule)
                         ▼                            ▼
                      recheck fingerprint ─► execute ─► verify from telemetry (unchanged)
```

## Modes (`execution/autonomy.py: AutonomyMode`)
| Mode | Approval needed for state-changing actions | Escalation |
|---|---|---|
| `autonomous` | never | no approval |
| `human_approved` | always | no approval |
| `risk_adaptive` | only when risk is `high` | no approval |

An agent-requested escalation (`requires_escalation=true` on a rollback or restart) stays
`ESCALATION_REQUIRED` in autonomous mode, because nobody is there to ask. In the other two modes it
becomes an approval request.

## Risk rule (`assess_risk`)
The rule is pure and deterministic. It reads only the action, the target service and the deployment
history. It has **no parameter** for the agent's confidence or its self-estimated risk (unit-tested).

| Action | Condition | Risk | Reason code |
|---|---|---|---|
| `escalate_incident` | — | low | `NO_INFRA_CHANGE` |
| any state change | agent asked for escalation | high | `AGENT_REQUESTED_ESCALATION` |
| `rollback_deployment` | a successful forward deploy of the service at most `recent_deploy_window_seconds` ago | low | `ROLLBACK_OF_RECENT_DEPLOY` |
| `rollback_deployment` | no such deploy (rollbacks, failed or unknown attempts and other services don't count) | high | `NO_RECENT_DEPLOY` |
| `restart_service` (and any future action) | — | high | `STATE_CHANGE_WITHOUT_DEPLOY_EVIDENCE` |

The window is set in `policies/safety_rules.yaml` (`autonomy.recent_deploy_window_seconds`, 1800 s). The
hard maximum `HARD_MAX_RECENT_DEPLOY_WINDOW_S = 1800` lives in `execution/policy.py`, so the YAML can only
narrow it. Risk is computed and recorded in **every** mode, so later analysis can ask what risk-adaptive
mode would have done.

## Approvers
An approver has `approver_id` and `review(ApprovalRequest) -> ApprovalDecision`. The request shows the
action, the target, the deployer's real rollback target, the justification, the evidence and the risk.
The agent's confidence is left out.

| Approver | Where | Behaviour |
|---|---|---|
| `InteractiveApprover` | `execution/approval.py` | A person answers y/n in the terminal. For live demos |
| `OracleApprover` | `evaluation/approvers.py` (harness-only) | **Simulated ideal reviewer.** Approves exactly the ground-truth `acceptable_actions`. Waits `delay_s` (default 60 s) |
| `RubberStampApprover` | `evaluation/approvers.py` | **Simulated careless reviewer.** Approves everything after `delay_s` |

The simulated approvers live in `evaluation/`, because the oracle reads ground truth. The execution core
never imports them (AST test). The CLI imports them lazily as a harness entry point.

## Guarantees (all unit-tested in `tests/unit/test_autonomy.py`)
- Approval modes **fail closed** without an approver: the orchestrator refuses to construct.
- A mandatory denial (allowlist, limits, staleness, unreconciled execution and so on) is returned
  **before** any approver is asked.
- After a "yes", facts are gathered again and every rule runs again. A state change during the wait
  gives `STALE_PROPOSAL`, and nothing executes.
- An approver that raises an exception counts as a rejection.
- A rejection is `APPROVAL_REJECTED / APPROVER_REJECTED`. Nothing executes, and the incident stays open.
- The wait is measured (`ApprovalRecord.wait_s`) and is part of time to recovery, because the incident
  stays unmitigated meanwhile.
- A duplicate submission replays the stored result, including the approval, and never asks again.

## Records and audit
- `state/recovery/approvals/APPR-*.json` (`ApprovalRecord`: mode, risk, approver, answer, reason, wait).
- `RecoveryResult` gains `mode`, `risk` and `approval`.
- New audit events: `approval_requested`, `approval_granted`, `approval_rejected`.
- Authorization events now carry `autonomy_mode`, `risk_level` and `human_approval`.

## CLI
```bash
# Deterministic, NO LLM (predefined decision): tests the gate, not diagnosis.
uv run python -m execution.cli demo --mode autonomous
uv run python -m execution.cli demo --mode human_approved --approver oracle           # waits 60 s, then rolls back
uv run python -m execution.cli demo --mode risk_adaptive                              # recent deploy: no approval
uv run python -m execution.cli demo --mode risk_adaptive --action restart_service     # asks; the oracle rejects
uv run python -m execution.cli demo --mode human_approved --approver interactive      # you answer y/n
uv run python -m execution.cli submit PROP-... --mode risk_adaptive --approver interactive
```

## Limitations
- One decision per incident. If the approver rejects an action, nothing else is tried, and the incident
  stays open.
- Approvers answer synchronously while the service lock is held. That is fine for a single-host lab.
- The oracle is an *ideal* reviewer, so human-approved results with it are an upper bound on what
  human review can achieve.
