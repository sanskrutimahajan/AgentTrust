# AgentTrust

An experimental framework for evaluating how much autonomy an AI agent should have in DevOps
incident response. It compares fully autonomous, human-approved, and risk-adaptive modes on
reproducible incidents in a local containerized environment.

**Status: Phase 5 of 6 — scenarios and experiment runner.** Project scope: [docs/project-plan.md](docs/project-plan.md).
- Phase 1 built a local, observable, resettable microservice environment with a deterministic
  faulty-deployment incident ([docs/architecture.md](docs/architecture.md)).
- Phase 2 adds alerting and a LangGraph agent. The agent investigates with read-only tools and proposes a
  structured, validated recovery action; nothing is executed ([docs/agent.md](docs/agent.md)).
- Phase 3 adds the execution boundary. A proposal is authorized by deterministic rules, executed through
  the constrained deployer, independently verified from telemetry, and every step is audited
  ([docs/recovery.md](docs/recovery.md)).
- Phase 4 adds the three autonomy modes (`autonomous`, `human_approved`, `risk_adaptive`): a deterministic
  risk rule and an approval gate in front of execution, with real or simulated approvers
  ([docs/autonomy.md](docs/autonomy.md)).
- Phase 5 adds two incidents where rollback is the wrong fix: `stuck_api` (an in-process connection leak:
  restart) and `db_lock` (a table lock behind a red-herring deploy: escalate). It also adds a paired
  experiment runner that replays one agent decision under every autonomy condition
  ([docs/experiment.md](docs/experiment.md)).

## Requirements
- Docker with Compose v2
- [uv](https://docs.astral.sh/uv/) (provisions Python 3.12 for the host-side harness)
- For the agent: [Ollama](https://ollama.com) with `ollama pull qwen2.5:7b-instruct`. It is free, local and
  needs no API key. Set the model in `agent/agent_config.yaml`.

## Quick start
```bash
./scripts/setup.sh        # build images (both api releases), start the stack, reset to baseline
./scripts/run_demo.sh     # baseline -> inject faulty deployment -> roll back, printing metrics
```

| Endpoint | URL |
|---|---|
| API | http://localhost:8080 (`/health`, `/ready`, `/metrics`, `/api/orders`, `/api/status`) |
| Prometheus | http://localhost:9090 |
| Grafana | http://localhost:3000 — dashboard "AgentTrust — Service Health" (anonymous viewer) |

Ports are bound to 127.0.0.1 and configurable in `.env`.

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
uv run python -m evaluation.experiment --trials 10                         # real agent decisions (slow, Ollama)
uv run python -m evaluation.experiment --decisions predefined --action rollback_deployment \
    --scenarios db_lock --trials 1                                         # pipeline check, NOT results
uv run python -m incidents.injector stuck_api                              # or db_lock; then ./scripts/reset.sh
```

## Tests
```bash
uv run pytest                                   # unit tests (no Docker needed)
uv run pytest -m integration -v tests/integration   # end-to-end against the running stack (~25 min)
uv run pytest -m llm -s tests/scenarios             # one live agent diagnosis trial (needs Ollama; ~5-10 min)
```

## Layout
```
services/    api (public), orders (owns Postgres), loadgen, common (logging/metrics), postgres SQL
monitoring/  Prometheus config, Grafana provisioning + dashboard
incidents/   deployer, injector, reset, telemetry, deploy_history, scenarios/, ground_truth/ (evaluator-only)
alerting/    alert rules and evaluator (telemetry -> incidents)
agent/       LangGraph workflow, LLM adapter, read-only tools, schemas, prompts
evaluation/  ground-truth scoring, diagnosis trials, reports/
execution/   recovery orchestration: proposals, authorization, executor, verification, audit ledger
policies/    safety_rules.yaml (version-controlled safety policy)
tests/       unit/, integration/
```
