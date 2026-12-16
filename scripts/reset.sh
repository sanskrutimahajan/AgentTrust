#!/usr/bin/env bash
# Return the playground to its baseline state (api 1.0.0, seeded DB, baseline deploy history).
set -euo pipefail
cd "$(dirname "$0")/.."
uv run python -m incidents.reset "$@"
