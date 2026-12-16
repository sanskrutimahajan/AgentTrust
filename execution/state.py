"""Observed environment state and its fingerprint, used to detect stale proposals."""

import hashlib
import json
from collections.abc import Callable

from pydantic import BaseModel

from incidents.containers import ContainerInfo, container_info
from incidents.deploy_history import read_history


class EnvironmentState(BaseModel):
    service: str
    container_state: str | None
    container_id: str | None
    started_at: str | None
    running_version: str | None
    history_length: int
    history_head: str | None  # event_id of the newest deployment event
    incident_status: str

    def fingerprint(self) -> str:
        canonical = json.dumps(self.model_dump(), sort_keys=True)
        return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def observe_state(
    service: str,
    incident_status: str,
    inspect: Callable[[tuple[str, ...]], dict[str, ContainerInfo]] = container_info,
    history: Callable[[], list] = read_history,
) -> EnvironmentState:
    info = inspect((service,)).get(service)
    events = history()
    version = info.image.rsplit(":", 1)[1] if info is not None and ":" in info.image else None
    return EnvironmentState(
        service=service,
        container_state=info.state if info else None,
        container_id=info.container_id if info else None,
        started_at=info.started_at.isoformat() if info and info.started_at else None,
        running_version=version,
        history_length=len(events),
        history_head=events[-1].event_id if events else None,
        incident_status=incident_status,
    )
