# Recovery Execution — Phase 3

## Architecture
```
Phase 2 investigation (read-only agent)
      │  state/investigations/<incident>/<run_id>.json   (decision record)
      ▼
execution/orchestrator.py  ── the only supported entry point ─────────────────────────────┐
  1. propose_from_investigation  → RecoveryProposal (validated; state fingerprint taken)  │
  2. submit:  claim (single use) → service lock → gather facts                            │
  3. execution/authorization.py   pure deterministic rules → AuthorizationResult          │
  4. recheck: environment fingerprint must equal the authorized one                       │
  5. execution/executor.py        → incidents/deployer.py (rollback, restart) / escalation │
  6. execution/verification.py    real telemetry, observation window → VerificationResult │
  7. execution/ledger.py          state/recovery/* records + append-only audit.jsonl ─────┘
```
**Roles.** The agent *proposes*. The authorizer *decides*. The executor *performs*. The verifier
*measures*. The agent package cannot import `execution/` or `policies/`; an AST test enforces this. The
agent's tool registry still contains only read-only tools.

## Proposal schema (`execution/schemas.py: RecoveryProposal`)
`schema_version`, `proposal_id`, `incident_id`, `investigation_run_id`, `origin`
(`agent_investigation` | `predefined_no_llm`), `action_type`, `target_service`, `parameters`,
`expected_target_version`, `agent_requested_escalation`, `justification`, `evidence`, `agent_confidence`,
`state_fingerprint`, `created_at`. Unknown fields are rejected.

| Action | Parameters | Effect |
|---|---|---|
| `rollback_deployment` | `{}` | Redeploys `deployer.rollback_target()`, the version before the last successful forward deploy. The agent cannot supply a version, image or command. If the agent named a version, it is kept as `expected_target_version`, and a mismatch with the computed target is denied. |
| `restart_service` | `{}` | `docker compose restart <svc>` on an allowlisted service (`api` only), keeping its current release |
| `escalate_incident` | `{"reason": str}` | No infrastructure change. The incident becomes `escalated`, which blocks further automated actions |

Phase 2 decisions are mapped onto proposals as follows:
- `no_action` produces no proposal (audited as `no_recovery_proposed`).
- `scale_service` and `disable_feature_flag` are refused as `UNSUPPORTED_ACTION` (audited as `proposal_validation_failed`).
- `requires_escalation=true` on a state-changing action becomes `agent_requested_escalation`.

## Authorization (`execution/authorization.py`)
Authorization is a pure function of the proposal, facts gathered just beforehand, and the policy. It does
no I/O and calls no LLM. Rules run in this order. All except the last are **mandatory**: no human approval
can override them.

| # | Rule | Outcome / reason code |
|---|---|---|
| 1 | Action in the hard allowlist *and* the policy | `DENIED ACTION_NOT_ALLOWED` |
| 2 | Service in the hard allowlist *and* the policy | `DENIED SERVICE_NOT_ALLOWED` |
| 3 | Incident exists; proposal targets the incident's service | `INVALID_PROPOSAL UNKNOWN_INCIDENT / SERVICE_MISMATCH` |
| 4 | Investigation record exists, belongs to this incident and concluded | `INVALID_PROPOSAL INVESTIGATION_MISMATCH / INVESTIGATION_NOT_CONCLUDED` |
| 5 | Incident still open | `DENIED INCIDENT_RESOLVED / INCIDENT_ESCALATED` |
| 6 | No execution with an unknown outcome on this incident | `DENIED UNRECONCILED_EXECUTION` |
| 7 | Proposal not already executed | `DENIED DUPLICATE_PROPOSAL` |
| – | Escalation passes here (no infrastructure checks needed) | `AUTHORIZED ESCALATION` |
| 8 | Environment fingerprint unchanged since the proposal | `STALE_PROPOSAL STATE_CHANGED` |
| 9 | At most 3 actions per incident; same action on the same service at most 1 + 1 retry | `LIMIT_EXCEEDED MAX_ACTIONS_PER_INCIDENT / MAX_SAME_ACTION_RETRIES` |
| 10 | Target service running | `DENIED SERVICE_NOT_RUNNING` |
| 11 | Rollback: current version known; a target exists, is in the manifest and differs from the current version; matches the agent's expectation | `DENIED UNKNOWN_DEPLOYMENT_STATE / NO_ROLLBACK_TARGET / TARGET_NOT_IN_MANIFEST / NOOP_ROLLBACK / TARGET_MISMATCH` |
| 12 | *Conditional:* the agent asked for escalation. A `human_approval` (Phase 4) lifts only this rule | `ESCALATION_REQUIRED AGENT_REQUESTED_ESCALATION` |

How attempts are counted: **every state-changing execution that started counts toward the limits**,
including retries, failures, timeouts and unknown outcomes. Only `REJECTED` does not count, because
nothing ran.

The orchestrator adds three more outcomes:
- `DENIED CONCURRENT_EXECUTION`: the service lock is held.
- `DENIED ENVIRONMENT_UNAVAILABLE`: Docker or state could not be observed.
- `DENIED DUPLICATE_IN_PROGRESS`: a replay arrived while the first submission was still running.

The agent's confidence and risk estimate are recorded but **never** used by any rule (there is a unit test for this).

## Policy (`policies/safety_rules.yaml`, `execution/policy.py`)
- **Hard limits live in code:** `HARD_ALLOWED_SERVICES = {api}` and `HARD_ALLOWED_ACTIONS` (the three above).
  The YAML can only narrow them. A policy that names another service or action fails to load.
- **Fail closed:** a missing, empty or invalid policy raises `PolicyError`, and the orchestrator cannot
  be constructed. `fail_on_missing_telemetry: false` is rejected.
- **Fingerprint:** a SHA-256 of the file is recorded on every authorization and audit event.
- **SLO thresholds:** `verification.max_error_rate`, `max_p95_latency_s` and `metrics_window` mirror the
  scenario's healthy criteria. A unit test fails if they drift apart.

## Staleness and idempotency
- **State fingerprint** (`execution/state.py`): the target service's container state, container ID, start
  time and running release, the deployment history's length and newest event ID, and the incident
  status. It is taken when the proposal is created, compared at authorization, and **compared again
  immediately before executing**. A mismatch at that last point produces a `REJECTED` execution
  (`state_consistency_failed`).
- **Single-use proposals:** `submit` atomically creates `claims/<proposal_id>` (`O_EXCL`). A second
  submission replays the stored result without executing, and is audited as `duplicate_submission`.
- **Service lock:** a non-blocking file lock is held from authorization through verification, so a
  concurrent submission on the same service is denied. The deployer additionally serialises every
  deploy, rollback and restart with its own lock.
- **No automatic retries.** A retry requires a new proposal, which goes through every rule again.

## Execution (`execution/executor.py`)
- A `STARTED` record is persisted **before** acting.
- `ExecutionRecord` stores IDs, timestamps, pre-action and post-action state, sanitized output and
  error, failure reason, and whether the outcome is known.

| Status | When | Outcome known |
|---|---|---|
| `SUCCEEDED` | The operation completed (the deployer confirmed readiness, or the restart produced a new start time and a healthy container) | yes |
| `FAILED` | The deployer reported failure (non-zero exit, not ready in time, no-op) | yes |
| `TIMED_OUT` | The command exceeded its timeout; the change may or may not have happened | **no** |
| `OUTCOME_UNKNOWN` | Unexpected error, or post-action state could not be observed | **no** |
| `REJECTED` | The pre-execution recheck failed; nothing ran | yes |

**SUCCEEDED does not mean recovered.** Restarting the faulty release succeeds as an operation and
leaves the incident unresolved.

**Uncertainty is never treated as success.**
- An unknown outcome is not verified and blocks the incident (`UNRECONCILED_EXECUTION`) until
  `reconcile(execution_id)` compares the real environment with the pre-action state. For a rollback it
  checks whether the version changed; for a restart, whether the start time or container changed.
- A process killed mid-action leaves its `STARTED` record behind, with the same blocking effect.

Errors are sanitized: credentials in URLs and `password` / `secret` / `token` values are redacted, and
text is truncated at 500 characters.

## Verification (`execution/verification.py`)
**What counts as a healthy sample.** All of these must hold:
- error rate and p95 within the SLO over the metrics window;
- the Prometheus target up;
- the api's `/ready` returns 200;
- **no alert rule is firing** for the service.

Missing data, or a failed Prometheus query, is never healthy.

**The procedure.** After the action, wait up to `settle_timeout_seconds` (120) for the first healthy
sample. Then every sample must stay healthy for `observation_window_seconds` (60; the tests use 20).

| Outcome | Meaning |
|---|---|
| `RECOVERED` | Healthy, and stayed healthy for the whole observation window |
| `NOT_RECOVERED` | Still degraded when the settle period ended (with telemetry present) |
| `UNSTABLE` | Became healthy, then degraded again during observation |
| `INSUFFICIENT_TELEMETRY` | Data missing or Prometheus unavailable, so health could not be established or confirmed |
| `VERIFICATION_TIMEOUT` | Sampling too slow to finish the observation window within its budget |

Only `RECOVERED` marks the incident `recovered`. The verifier never reads the agent's explanation,
confidence or the executor's status.

Because alerts must clear and the alert rules use 1-minute windows, a successful rollback verifies as
healthy about 50 s after the action, not about 18 s.

## Audit (`state/recovery/audit.jsonl`)
**Event types:**
- `proposal_created`, `proposal_validation_failed`, `no_recovery_proposed`;
- `authorization_granted`, `authorization_denied`, `escalation_required`, `duplicate_submission`;
- `state_consistency_failed`;
- `execution_started`, `execution_completed`, `execution_failed`, `execution_timed_out`, `execution_reconciled`;
- `verification_started`, `verification_completed`;
- `incident_escalated`.

**What each event carries:** timestamp, incident ID, run, proposal and execution IDs, actor, status,
reason code, policy fingerprint, and sanitized metadata.

**Durability:**
- The log is append-only and fsynced.
- If an audit write fails, `AuditError` stops the workflow **before** any execution.
- Records are written atomically: a temp file, then a rename.
- Retries create new records; nothing is overwritten.

Records live under `state/recovery/`: `proposals/`, `authorizations/`, `executions/`, `verifications/`,
`incidents/` (status and execution IDs), `claims/` and `locks/`.

## Failure handling
| Condition | Handling |
|---|---|
| Docker daemon unavailable or container missing | Facts can't be gathered: `DENIED ENVIRONMENT_UNAVAILABLE` / `SERVICE_NOT_RUNNING` |
| Target container unhealthy | Rollback/restart may proceed (that may be the fix); the verifier decides the outcome |
| Deploy command fails | `FAILED` (outcome known); verified; incident stays open |
| Rollback target unavailable | `DENIED NO_ROLLBACK_TARGET / TARGET_NOT_IN_MANIFEST / NOOP_ROLLBACK` |
| Prometheus unavailable / missing metrics | `INSUFFICIENT_TELEMETRY`; never `RECOVERED` |
| Action exceeds timeout | `TIMED_OUT`; deploy history status `unknown`; reconcile required |
| Duplicate request | Replay of the stored result, or `DUPLICATE_IN_PROGRESS`; never a second mutation |
| Result cannot be determined | `OUTCOME_UNKNOWN`; reconcile required |
| Audit persistence failure | `AuditError` before execution; nothing runs |
| Process interruption | `STARTED` record remains; incident blocked until reconciled |
| Environment changes after authorization | `REJECTED` at the pre-execution recheck |

## Trust boundary (what this is and isn't)
**Supported entry point.** `RecoveryOrchestrator.submit` (and its CLI). The agent cannot reach it:
- it has no recovery tools;
- an import guard bars `agent/` from `execution/` and `policies/`;
- it runs in a process that only receives the decision record, through a file.

**These are Python module boundaries, not a sandbox.** Any code running as the same user can still call
`incidents/deployer.py` or `docker` directly; the harness itself does exactly that for injection and
reset. The guarantees therefore apply to:
- the agent's tool interface, and
- the orchestrator entry point,

and both are tested. OS-level isolation (a separate user, socket permissions, a policy service) would be
needed against a hostile process.

## Known limitations
- Only the `api` service and three actions are supported; restarts of other services are not allowed.
- Locks are host-local file locks. They are fine for this single-host lab, not for a distributed deployment.
- Reconciliation infers outcomes from the observed state (version or start time). It can't distinguish
  "our change" from a concurrent outside change made by the harness.
- Verification time is dominated by Prometheus windows: about 50 s to the first healthy sample, plus the
  observation window.
- **Host sleep invalidates live runs.** On 2026-10-22 a full integration run happened while the Mac was
  asleep (lid closed), waking only for about 30 s every 15 minutes.
  - Docker's VM and Prometheus froze during sleep, so right after each wake the telemetry briefly had no
    data. Two tests failed: one verification returned `INSUFFICIENT_TELEMETRY`, and one baseline check saw
    a stale p95.
  - The verifier behaved correctly, refusing to report `RECOVERED` without data.
  - Both tests passed on rerun.
  - Python's monotonic clock stops during macOS sleep, so pytest durations count only awake time.
  - Run live tests with the machine awake (`caffeinate -i -s` on AC power; it cannot prevent clamshell sleep).
- **Clock skew.** After that sleep, Docker Desktop's VM clock was 15 minutes behind the host clock.
  Prometheus timestamps use the VM clock; recovery records use the host clock. Comparisons across the two
  need care until Docker resyncs (restarting Docker Desktop fixes it).
- Phase 4 autonomy modes sit on top of this boundary: see [autonomy.md](autonomy.md). Approvals come only
  from an `Approver` and are recorded. `submit()` no longer takes a free-form `human_approval` string.
- The Phase 2 limitation still applies: the local LLM often can't finish an investigation within 600 s.
  The Phase 3 tests therefore use predefined decisions, which test the execution boundary, not diagnosis.
