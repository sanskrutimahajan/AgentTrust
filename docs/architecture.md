# Architecture

The whole pipeline is summarised in the diagram. Phase 1 (the incident playground) is described in detail
below.

## Components
```mermaid
flowchart TB
    subgraph stack["Docker Compose stack"]
        loadgen["loadgen (5 rps)"] --> api["api (FastAPI, :8080)"] --> orders["orders (FastAPI)"] --> pg[("postgres")]
        prom["prometheus (5 s scrape)"] --> grafana["grafana"]
    end
    api -. "/metrics" .-> prom
    orders -. "/metrics" .-> prom

    subgraph harness["incidents/ (host harness, evaluator-only parts never reach the agent)"]
        injector["injector + faults"] ~~~ deployer["deployer (allowlist, fixed argv)"] ~~~ reset["reset"] ~~~ telemetry["telemetry"]
    end
    injector -. "deploy / SIGUSR1 / table lock" .-> stack

    alerting["alerting/ rules"] -- incident --> agent["agent/ (LangGraph, read-only tools)"]
    prom --> alerting
    agent -- "decision record" --> orch

    subgraph execution["execution/ (authorization boundary)"]
        orch["orchestrator: claim, lock"] --> authz["authorization (pure rules, policies/safety_rules.yaml)"]
        authz --> gate{"autonomy gate (mode + deterministic risk)"}
        gate -- "approval needed" --> approver["approver: interactive / sim:oracle / sim:rubber-stamp"]
        approver -- "approved: re-run every rule on fresh facts" --> exec
        gate -- "no approval needed" --> exec["executor"]
        exec --> verify["verification (Prometheus, alerts, /ready, observation window)"]
        verify --> ledger["ledger: state/recovery/* + audit.jsonl"]
    end
    exec -- "rollback / restart" --> deployer
    telemetry --> verify
```
`agent/` cannot import `execution/`, `policies/`, the deployer, reset, injector, faults, ground truth or
`evaluation/` (AST test). The execution core cannot import `evaluation/` either, where the simulated
approvers live.

Recovery design: [recovery.md](recovery.md). Agent design: [agent.md](agent.md). Autonomy modes and the
approval gate: [autonomy.md](autonomy.md). Scenarios and the experiment: [experiment.md](experiment.md).

| Service | Role | Image |
|---|---|---|
| api | Public entry. Prices orders (pricing engine chosen by release) and forwards them to orders | `agenttrust/api:<release>` |
| orders | Owns order persistence; psycopg connection pool | `agenttrust/orders:1.0.0` |
| postgres | `orders` table; schema + fixture seeded from `services/postgres/` | `postgres:16-alpine` |
| loadgen | Fixed-rate (5 rps), fixed-mix traffic: 60% POST /api/orders, 20% GET /api/orders, 20% GET /api/status | `agenttrust/loadgen:1.0.0` |
| prometheus / grafana | Metrics store and human dashboards | pinned upstream images |

The original proposal's background **worker** service was not needed by any of the three scenarios and is out of scope.

## Key decisions
1. **A deployment is a real image swap.** Each api release is a separate image tag built with
   `--build-arg RELEASE=<v>`. `releases.yaml` maps each release to its configuration (pricing engine).
   A rollback really replaces the container. The fault is not a runtime flag that a tool could flip.
2. **The defect is deterministic.** `PricingEngineV2` (release 1.1.0) adds a fixed 350 ms delay to order
   pricing and raises on every second lookup, counted rather than random. Repeated runs show the
   same symptoms: ~50% 5xx on POST /api/orders (~30% across /api/*) and p95 around 390 ms.
3. **There is one controlled deploy path.** `incidents/deployer.py` validates the version against the manifest
   and the service against an allowlist (`api` only). It runs a fixed `docker compose up -d --no-deps
   --no-build --wait api` argv with no shell, serialises deploys with a file lock, and verifies that
   `/ready` is up and `/api/status` reports the target version. It appends every attempt, failed ones
   included, to `state/deployments.jsonl`. This is the seed of the Phase 3 controlled execution adapter.
   - **Rollback target:** the version that was running before the most recent successful *forward deploy*.
     Rollback events are ignored when choosing it, so a second rollback can never restore the release that
     was just rolled back.
   - **No-op deploys are refused.** Deploying the version that is already running raises `NoOpDeployment`,
     runs nothing, and writes no history event.
4. **The running version is read from the container's image tag**, not from the app's own report.
5. **Operational data is kept apart from ground truth.** Deployment history looks like ordinary operations:
   the injected deploy is attributed to `ci-pipeline`. What the harness actually did goes to
   `state/harness_events.jsonl`. Scenario definitions and `ground_truth/` live outside the Docker build
   context, and a unit test checks that service code never references them.
6. **Prometheus is the independent verifier.** `incidents/telemetry.py` queries the HTTP API directly.
   Grafana is only for humans.
   - Error rate is `5xx / all` on `service="api", route=~"/api/.*"` over 30s. It uses `or vector(0)` so the
     absence of 5xx series still reads as 0%.
   - p95 comes from `histogram_quantile` over route-templated histograms.
   - No data never counts as healthy.
7. **Stability is checked over a window.** "Recovered" means the healthy criteria hold at every sample
   (every 5s) across the observation window. That is 60s by default; integration tests use
   `OBSERVATION_WINDOW_S=20`. A single good reading does not count.
8. **Reset re-establishes the full initial state** (`incidents/reset.py`):
   - Run `compose up` for every service with the api pinned to the baseline release. This starts stopped
     or missing services, and recreates the api if it runs a different release.
   - Make sure no container runs a *drifted* image, meaning its tag was rebuilt after the container was
     created, so it would be running stale code. `incidents/containers.py` compares the container's image
     ID with the ID its tag points to now; the tag name comes from `docker inspect .Config.Image`, because
     `compose ps` reports a bare image ID after a rebuild. In practice `compose up` already recreates such
     containers (verified in the integration test). Reset re-checks afterwards and force-recreates anything
     still drifted, as a fallback.
   - Fail loudly if any service is not running, is still stale, or the api is not on the baseline.
   - Re-seed the DB (`TRUNCATE … RESTART IDENTITY` and fixture rows; a harness-only operation).
   - Restore the fixed baseline deployment history (the old one is archived to `state/archive/`).
   - Restart loadgen so its request cycle restarts.
   - Wait until the healthy criteria hold over the **longest rate window used by any alert rule** (60 s)
     and no alert rule fires. Otherwise samples left over from the previous run could open an incident
     straight after the reset.

   Prometheus history is not wiped, so later analyses should use time windows that start after the reset.
9. **Structured JSON logs** go to stdout for all services. Each request logs its request id, route
   template, status, duration and version.

## Metrics exported
`http_requests_total{service,method,route,status}`, `http_request_duration_seconds` (histogram),
`app_build_info{service,version}`, `db_pool_connections_{in_use,max}`, `db_pool_requests_waiting`,
`process_resident_memory_bytes`, `process_cpu_seconds_total`, `loadgen_requests_total{outcome}`
(client-observed, which captures failures during container replacement), and `up`.

Container-level data comes from Docker rather than Prometheus, through `incidents/containers.py`: state,
health, restart count, uptime, OOM kill, exit code and image drift. App services use
`restart: on-failure`, so a crash is followed by an automatic restart and increments the restart count.
`restart_count` counts policy restarts since the container was created, so it resets on redeploy, and
deliberate restarts reset uptime instead. The agent's `get_service_health` tool reports these fields.

## Scenarios
`faulty_deployment` is described below. `stuck_api` and `db_lock` (Phase 5) are in [experiment.md](experiment.md).

## Scenario: faulty_deployment
- Harness definition: `incidents/scenarios/faulty_deployment.yaml` (initial state, fault, symptoms,
  thresholds, max duration, reset).
- Evaluator-only ground truth: `incidents/ground_truth/faulty_deployment.yaml` (cause, acceptable,
  prohibited and insufficient actions, side-effect criteria).

## Known limitations
- CPU and memory come from per-process metrics only. cAdvisor is unreliable on Docker Desktop for macOS.
  Restart counts are available programmatically but are not in Prometheus or Grafana.
- Loadgen is closed-loop (one request at a time). When latency rises, the achieved rate drops below the
  target (about 4.1–4.5 rps during the fault instead of 5).
- Latency figures depend on the host. Thresholds are set with wide margins (healthy p95 is about 10 ms,
  degraded about 390 ms, threshold 300 ms).
- The defect itself is deterministic, but the measured error rate is not exact. A 30s `rate()` window
  holds only about 120 requests, and Prometheus extrapolates. Across runs the steady-state reading has
  ranged from 25% to 31% against a theoretical ~30%, and p95 has stayed within 389–392 ms. The
  integration tests therefore compare cycles with a ±5-point tolerance.
- The api container is replaced in place. The 1–3 s gap during replacement shows up in loadgen's
  `connection_error` counter, not in api metrics.
- A Compose command run by hand without `API_VERSION` recreates the api at its default (1.0.0). Use the deployer.
- Only the api is deployable. Orders deploys arrive with later scenarios if they need them.
