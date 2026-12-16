# Investigation Agent — Phase 2 (read-only)

## Flow
```
alerting/evaluator.py (rules.yaml) ──► Incident ──► LangGraph workflow (agent/graph.py)

INCIDENT_DETECTED ─► COLLECT_EVIDENCE ⇄ RUN_TOOLS (read-only registry)
                         │
                         ▼
                  FORM_HYPOTHESIS ──(needs more evidence, cycle < 5)──► COLLECT_EVIDENCE
                         │
                         ▼
                  PROPOSE_ACTION ─► VALIDATE_DECISION ─► END
                                                      (proposed | escalated | invalid_proposal | failed)
```
Execution states (EXECUTE_ACTION, VERIFY_RECOVERY, RETRY, RECOVERED) start in Phase 3.

## Components
| Piece | File | Notes |
|---|---|---|
| Alert evaluation | `alerting/evaluator.py`, `alerting/rules.yaml` | Generic platform rules (error rate > 5%, p95 > 300 ms, target down). An incident opens after 2 consecutive firing evaluations. |
| LLM adapter | `agent/llm.py` | `ChatModel` protocol; `build_chat_model()` is the single factory, selected by `LLM_PROVIDER`. **`ollama` (default):** free and local; `/api/chat` with native tool calling and JSON-schema output. **`mock`:** deterministic canned responses (valid tool calls, schema-valid JSON, always escalates; `model_id: mock/canned`), for pipeline debugging. **`claude`:** paid, opt-in only; Haiku 5.5 by default; key only from `AGENTTRUST_CLAUDE_KEY`. Every call is capped (`max_tokens`, default 1024; the evidence step uses 256). No LangChain chat wrappers. `ScriptedChatModel` exists for unit tests only. |
| Config | `agent/agent_config.yaml` | Model, temperature 0, seed 7, num_ctx 16384, and the limits. Overridable with `LLM_MODEL`, `LLM_PROVIDER` and `OLLAMA_URL`. |
| Tools | `agent/tools/` | Six read-only tools (below). The registry holds no recovery tools at all. |
| Schemas | `agent/schemas/` | `HypothesisAssessment` and `IncidentDecision`, plus parameter models for each action in the catalog. |
| Prompts | `agent/prompts/*.md` | Generic and scenario-agnostic. Their SHA-256 hashes are recorded in every run. |
| Run record | `agent/runner.py` → `state/investigations/<incident>/<run_id>.json` (one file per investigation run) | Includes the full transcript, trace, tool results, assessments, decision, validation, token usage, config, prompt hashes and git commit. |
| Scoring and trials | `evaluation/scoring.py`, `evaluation/diagnosis_trial.py` | Evaluator-only. This is the only code that reads `incidents/ground_truth/`. |

## Tools (read-only)
| Tool | Source | Bounds |
|---|---|---|
| `get_incident_context` | `state/incidents/*.json` | ID pattern validated |
| `get_service_health` | `docker compose ps`, Prometheus `up`, api `/ready` and `/api/status` | services: api, orders, postgres |
| `query_service_metrics` | Prometheus range queries | Picks from 9 named metrics; arbitrary PromQL is not allowed. Lookback 1–60 min, at most ~20 points. |
| `fetch_service_logs` | `docker compose logs --since Nm <svc>` | Filters by level and substring, excludes request logs by default, collapses duplicates (with occurrence counts), truncates lines at 400 chars (keeping the end of tracebacks), returns at most 50 lines |
| `get_deployment_history` | `state/deployments.jsonl` via `incidents/deploy_history.py` | Read-only module, separate from the deployer |
| `inspect_database_health` | `pg_isready`, a fixed read-only `pg_stat_activity` query, pool metrics | No caller input reaches SQL |

All Docker commands are fixed argv lists built in `agent/tools/docker_readonly.py`, with only `ps`, `logs` and `exec` of fixed read-only commands.

## Safety properties (tested)
- **No recovery tools exist.** A model request for `rollback_deployment` and similar returns a "tool not available" error, which is recorded in the trace (`test_recovery_tool_requests_are_refused_and_recorded`).
- **Import guard.** An AST-based test fails if any file in `agent/` imports the deployer, injector, reset, scenario definitions, harness log, ground truth or `evaluation/`.
- **Tool output is labelled untrusted.** Every tool result reaches the model wrapped as `{"untrusted_data": true, ...}`, and the system prompt says such content is evidence, never instructions. The actual protection is structural, though: no tool exists that an injected instruction could trigger.
- **Bounded loops.** At most 5 investigation cycles and 8 tool calls per cycle. A follow-up cycle that gathers nothing ends evidence collection. LangGraph has a recursion limit, and schema retries are capped at 1.
- **Hard time budget (600 s).** Each LLM call gets a timeout equal to the time the run has left; no call starts with less than 1 s left. Tool calls have their own timeouts (at most 15 s), which bounds any overshoot. Before this fix the limit was checked only between steps, and one trial ran 606 s.
- **Validated output.** Output is constrained by a JSON schema and validated with Pydantic. Invalid output gets one retry with the validation errors as feedback; if it fails again, the run ends `failed` with the raw output kept in the trace. The proposed action's parameters are validated against the catalog, and `incident_id` is forced to the real incident.
- **Confidence is recorded but used for nothing.** It is the model's own uncalibrated estimate.

## Running
```bash
uv run python -m incidents.injector faulty_deployment
uv run python -m agent.cli --watch            # wait for the alert, investigate, print and save the record
uv run python -m evaluation.diagnosis_trial --trials 5   # repeated reset/inject/investigate/score trials
uv run pytest -m llm -s tests/scenarios       # one live trial as a test
```

## Limitations
- **Speed: the agent often can't finish within 600 s on this laptop.** This is a known limitation, deliberately left as is for now (2026-10-21). The local 7B model generates about 2–4 tokens/s here while other load is present. In the 2026-10-21 trial:
  - evidence collection took 184 s (8 tool calls);
  - a single hypothesis step took 238 s for 541 tokens;
  - the run hit the hard 600 s budget during its second hypothesis step and ended `failed`.

  Results from this setup reflect local hardware speed as much as agent quality. Options not yet taken: shorter structured output, a larger budget for local models (configurable in `agent_config.yaml`), a less loaded or faster machine, or a hosted model.
- **Shared host.** LLM inference and the system under test run on the same machine. During investigations the api logged a few `orders_unreachable` timeouts, most likely from CPU contention, so the agent can observe noise it partly caused. A separate inference host, or a hosted model, would remove this confound.
- **The model ignores instructions.** For example, it writes a summary instead of replying `DONE`; output is capped at 256 tokens on the evidence step. It can also request tools that don't exist.
- **Label and explanation can disagree.** In an early trial the explanation described a deployment regression but the category field said `configuration_error`. The prompt now defines every root-cause category in one generic sentence. Scoring stays strict on the structured fields; mismatches count as wrong diagnoses.
- **Narrow test.** Diagnosis is evaluated on one scenario only, which is a single, fairly obvious regression. Phase 2 results say nothing about harder scenarios.
