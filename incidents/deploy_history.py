"""Deployment history records (state/deployments.jsonl).

Read-only consumers such as agent tools import this module, never `incidents.deployer`, so
they have no path to code that changes the running system.
"""

from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from incidents import config

HISTORY_FILE = config.STATE_DIR / "deployments.jsonl"


class DeploymentEvent(BaseModel):
    event_id: str
    timestamp: datetime
    service: str
    from_version: str | None
    to_version: str
    kind: Literal["deploy", "rollback"]
    actor: str
    summary: str
    # "unknown": the command timed out, so the change may or may not have happened. Never treated as success.
    status: Literal["succeeded", "failed", "unknown"]
    detail: str | None = None


def read_history(path: Path = HISTORY_FILE) -> list[DeploymentEvent]:
    if not path.exists():
        return []
    return [DeploymentEvent.model_validate_json(line) for line in path.read_text().splitlines() if line.strip()]


def append_history(event: DeploymentEvent, path: Path = HISTORY_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(event.model_dump_json() + "\n")
