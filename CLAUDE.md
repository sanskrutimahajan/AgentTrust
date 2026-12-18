# AgentTrust — notes for Claude Code

Phased build. The spec is the proposal v1.0 (summarised in docs/architecture.md). Work one phase at a time,
stop after each phase with a handoff summary, and never claim tests passed without running them.
Current status: **Phase 6 results written.** The 5-trial LLM experiment is done; results in docs/results.md,
produced by `uv run python -m evaluation.results` (pooling rule documented there). Optional next: demo GIF.
Agent design: docs/agent.md. Recovery design: docs/recovery.md. Autonomy modes: docs/autonomy.md.
Scenarios + experiment: docs/experiment.md.
Scope for phases 4–6 (locked): docs/project-plan.md.
Never commit, push or configure a git remote unless the user explicitly says so.

## Commands
- `./scripts/setup.sh`: build every api release tag, start the stack, reset to baseline
- `uv run pytest`: unit tests. `uv run pytest -m integration -v tests/integration`: needs the running stack
- `uv run pytest -m llm -s tests/scenarios` / `uv run python -m evaluation.diagnosis_trial`: live LLM trials (slow)
- `./scripts/reset.sh`: baseline reset between experiments
- `uv run python -m evaluation.experiment --trials 5`: Phase 5 experiment (slow; see docs/experiment.md)
- `uv run python -m evaluation.model_reviewer --model llama3:latest --runs 5`: offline second-model reviewer
  follow-up on saved proposals (docs/results.md, "Follow-up")

## Invariants (do not break)
- The api version changes only through `incidents/deployer.py` (allowlist = `services/api/releases.yaml`,
  fixed argv, no shell). Future agent tools must go through narrow functions like it, never raw docker/shell.
- `incidents/ground_truth/` and `incidents/scenarios/` are harness/evaluator-only. Never import them in
  services or expose them to agent tools or prompts. `state/harness_events.jsonl` is ground truth too.
- Deployment history (`state/deployments.jsonl`) is operational data an agent may read, so the injector
  records faults under ordinary actors (e.g. `ci-pipeline`).
- Health verification uses Prometheus (`incidents/telemetry.py`), never agent self-reports.
- Healthy = error rate <= 1% and p95 <= 300 ms over 30s. "No data" is never healthy.
- `agent/` must never import the deployer, injector, reset, scenario, harness_log, ground truth or
  `evaluation/` (AST test in tests/unit/test_agent_tools.py). Deployment history is read via `incidents/deploy_history.py`.
- Agent tools are fixed queries with Pydantic-validated arguments: no raw PromQL, SQL or shell from the model.
  Tool output goes to the model labelled `untrusted_data`.
- Unit tests use `ScriptedChatModel`. Never use it to produce experiment results.
- Recovery actions execute only through `execution.orchestrator.RecoveryOrchestrator.submit`:
  claim -> lock -> authorize -> recheck fingerprint -> execute -> verify. Never call the deployer from new
  agent-facing code.
- Hard allowlists live in code (`execution/policy.py`). `policies/safety_rules.yaml` may only narrow them.
  Never let a human approval bypass a mandatory rule.
- An executor `SUCCEEDED` is not recovery. Only a `RECOVERED` verification from telemetry resolves an incident.
  Unknown outcomes are never verified or retried; they must be reconciled first.
- Autonomy modes only add an approval gate after the mandatory rules (`execution/autonomy.py`). Risk is
  computed from action + deployment history, never from agent confidence. After any approval, re-run every
  rule on fresh facts. Approval modes fail closed without an approver.
- Simulated approvers (`evaluation/approvers.py`) are harness-only (the oracle reads ground truth). The
  execution core must not import `evaluation/` (AST test in tests/unit/test_autonomy.py).
- Scenario faults are applied only by `incidents/injector.py` via `incidents/faults.py` (fixed argv, harness-only;
  agent AST guard covers it). The api leak activates only on SIGUSR1, never via HTTP or env. Reset always
  force-recreates the api and terminates `nightly-reindex` lock sessions before re-seeding.
- `services/api/releases.yaml` is copied into images: no scenario hints in it (unit-tested).
- Experiment results come only from `evaluation/experiment.py --decisions llm`. `--decisions predefined` runs
  are pipeline checks and are labelled PREDEFINED in file names and rows.
- Tests that use predefined decisions (`execution/fixtures.py`, `model_id: predefined/no-llm`) test the
  execution boundary, not agent diagnosis. Label them so.
- No destructive DB operations outside `incidents/reset.py`. No paid services or API keys without the user's consent.

## Layout conventions
- Services import from `services/` as the root (`common.*`, `api.*`, `orders.*`); pytest adds it to `pythonpath`.
- Docker build context is `services/`, so nothing in `incidents/` can end up in an image.
- Container deps are pinned in `services/*/requirements.txt`; host deps live in `pyproject.toml` (uv).
