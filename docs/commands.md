# Command reference

Every command below runs from the repository root. The main [README](../README.md) has the short version.

## Stack and endpoints
```bash
./scripts/setup.sh        # build images (every api release), start the stack, reset to baseline
./scripts/run_demo.sh     # baseline -> inject faulty deployment -> roll back, printing metrics
```

| Endpoint | URL |
|---|---|
| API | http://localhost:8080 (`/health`, `/ready`, `/metrics`, `/api/orders`, `/api/status`) |
| Prometheus | http://localhost:9090 |
| Grafana | http://localhost:3000 — dashboard "AgentTrust — Service Health" (anonymous viewer) |

Ports are bound to 127.0.0.1 and configurable in `.env`. If 9090 or 3000 is taken, set `PROMETHEUS_PORT`,
`GRAFANA_PORT` and `PROMETHEUS_URL` (e.g. `9095`, `3001`, `http://localhost:9095`) in the environment.

## Harness commands
```bash
uv run python -m incidents.telemetry                     # current health snapshot from Prometheus
uv run python -m incidents.injector faulty_deployment    # inject the scenario fault
uv run python -m incidents.deployer status|history       # running api version / deployment history
uv run python -m incidents.deployer rollback --actor me  # manual rollback to the previous version
uv run python -m incidents.deployer deploy 1.0.0         # deploy an allowlisted release
./scripts/reset.sh                                       # back to baseline
uv run python -m alerting.evaluator [--watch]            # evaluate alert rules / wait for an incident
uv run python -m agent.cli --watch                       # wait for an incident and investigate it (read-only)
uv run python -m evaluation.diagnosis_trial --trials 5   # repeated, scored diagnosis trials
docker compose down        # stop (add -v to delete data volumes)
```

## Recovery (Phase 3)
```bash
# Deterministic demo, NO LLM: reset -> inject faulty 1.1.0 -> predefined rollback proposal -> authorize ->
# execute -> verify (~3 min). Shows the execution boundary only, not agent diagnosis.
uv run python -m execution.cli demo                          # expect: AUTHORIZED, SUCCEEDED, RECOVERED
uv run python -m execution.cli demo --action restart_service # expect: AUTHORIZED, SUCCEEDED, NOT_RECOVERED
./scripts/reset.sh                                           # back to baseline afterwards

# From a real investigation (after `agent.cli` printed its run id):
uv run python -m execution.cli propose --incident INC-... --run RUN-...
uv run python -m execution.cli submit PROP-...
uv run python -m execution.cli status INC-...               # incident status and executions
uv run python -m execution.cli audit --incident INC-...     # full audit trail (JSON lines)
uv run python -m execution.cli reconcile EXEC-...           # resolve an execution with an unknown outcome
```
Expected outcomes:
- A valid rollback of the faulty release: `AUTHORIZED`, then `SUCCEEDED`, then `RECOVERED`; the incident
  becomes `recovered`.
- A restart of the faulty release: `SUCCEEDED` but `NOT_RECOVERED`; the incident stays `open`.
- A prohibited service, action or version: `DENIED`, with nothing executed.
- A stale proposal: `STALE_PROPOSAL`. A resubmitted proposal: the stored result is replayed.

Records live in `state/recovery/` and the safety policy in `policies/safety_rules.yaml`.

## Autonomy modes (Phase 4)
```bash
uv run python -m execution.cli demo --mode human_approved --approver oracle        # simulated ideal reviewer, 60 s
uv run python -m execution.cli demo --mode risk_adaptive                           # recent deploy: rolls back unasked
uv run python -m execution.cli demo --mode risk_adaptive --action restart_service  # high risk: asks, oracle rejects
uv run python -m execution.cli demo --mode human_approved --approver interactive   # you answer y/n
```
Approvers: `interactive` (you), `oracle` (simulated ideal reviewer that reads ground truth) and
`rubber-stamp` (simulated careless reviewer). These demos use predefined decisions, so they test the
gate, not diagnosis.

## Experiment (Phase 5)
```bash
uv run python -m evaluation.experiment --trials 5                          # real agent decisions (slow, Ollama)
uv run python -m evaluation.experiment --decisions predefined --action rollback_deployment \
    --scenarios db_lock --trials 1                                         # pipeline check, NOT results
uv run python -m incidents.injector stuck_api                              # or db_lock; then ./scripts/reset.sh
```
