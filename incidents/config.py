"""Host-side harness configuration: environment variables, falling back to .env, then defaults."""

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = REPO_ROOT / "docker-compose.yml"
RELEASES_FILE = REPO_ROOT / "services" / "api" / "releases.yaml"
STATE_DIR = REPO_ROOT / "state"
SCENARIOS_DIR = REPO_ROOT / "incidents" / "scenarios"


def _dotenv() -> dict[str, str]:
    path = REPO_ROOT / ".env"
    if not path.exists():
        return {}
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


_DOTENV = _dotenv()


def setting(name: str, default: str) -> str:
    return os.environ.get(name) or _DOTENV.get(name) or default


API_URL = setting("API_URL", "http://localhost:8080")
PROMETHEUS_URL = setting("PROMETHEUS_URL", "http://localhost:9090")
