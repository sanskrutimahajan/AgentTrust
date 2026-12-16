#!/usr/bin/env bash
# Manual walkthrough of the faulty-deployment scenario: baseline -> fault -> rollback.
set -euo pipefail
cd "$(dirname "$0")/.."

snapshot() { uv run python -c "
from incidents.telemetry import Prometheus
s = Prometheus().snapshot()
print(f'  api={s.api_versions}  error_rate={s.error_rate:.1%}  p95={s.p95_latency_s*1000:.0f}ms  rps={s.request_rate:.1f}')"; }

echo "== Reset to baseline";            ./scripts/reset.sh; snapshot
echo "== Inject faulty deployment";     uv run python -m incidents.injector faulty_deployment
echo "   waiting 40s for the 30s rate window to fill..."; sleep 40; snapshot
echo "== Roll back";                    uv run python -m incidents.deployer rollback --actor demo >/dev/null
echo "   waiting 40s..."; sleep 40; snapshot
echo "== Deployment history";           uv run python -m incidents.deployer history
