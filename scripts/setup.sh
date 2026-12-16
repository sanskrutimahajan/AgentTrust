#!/usr/bin/env bash
# Build every api release image, start the stack, and reset it to baseline.
set -euo pipefail
cd "$(dirname "$0")/.."

command -v docker >/dev/null || { echo "docker is required" >&2; exit 1; }
command -v uv >/dev/null || { echo "uv is required (https://docs.astral.sh/uv/)" >&2; exit 1; }
[ -f .env ] || { cp .env.example .env; echo "Created .env from .env.example"; }

uv sync --quiet

for version in $(uv run python -c "from incidents.deployer import allowed_versions; print(' '.join(allowed_versions()))"); do
  echo "Building agenttrust/api:${version}"
  API_VERSION="$version" docker compose build --quiet api
done
docker compose build --quiet orders loadgen

API_VERSION="$(uv run python -c "from incidents.deployer import load_releases; print(load_releases()['baseline'])")" \
  docker compose up -d --no-build --wait
uv run python -m incidents.reset

echo
echo "API         $(uv run python -c 'from incidents import config; print(config.API_URL)')"
echo "Prometheus  $(uv run python -c 'from incidents import config; print(config.PROMETHEUS_URL)')"
echo "Grafana     http://localhost:3000  (dashboard: AgentTrust — Service Health)"
