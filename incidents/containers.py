"""Read-only container inspection for every compose service.

Used by the harness (reset drift checks) and, restricted to observable services, by agent tools.
All commands are fixed argv lists; container IDs from `docker compose ps` are validated before use.
"""

import json
import re
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime

from pydantic import BaseModel

from incidents import config

TIMEOUT_S = 15
_CONTAINER_ID = re.compile(r"^[0-9a-f]{12,64}$")

Runner = Callable[..., subprocess.CompletedProcess]


class ContainerInfo(BaseModel):
    service: str
    container_id: str
    # Reference the container was created from (docker inspect .Config.Image), e.g. agenttrust/api:1.0.0.
    # Not `docker compose ps` Image: once the tag is rebuilt, ps reports the bare image ID instead.
    image: str
    state: str
    health: str | None
    restart_count: int  # restarts performed by the restart policy since the container was created
    started_at: datetime | None
    oom_killed: bool
    exit_code: int
    running_image_id: str  # image the container was created from
    tag_image_id: str | None  # image the tag points to now (None if the tag no longer exists)

    @property
    def image_drifted(self) -> bool:
        """True when the tag was rebuilt after this container was created, so it runs stale code."""
        return self.tag_image_id is not None and self.running_image_id != self.tag_image_id

    @property
    def uptime_s(self) -> float | None:
        if self.started_at is None or self.state != "running":
            return None
        return round((datetime.now(UTC) - self.started_at).total_seconds(), 1)


def _run(argv: list[str], runner: Runner) -> str:
    proc = runner(argv, capture_output=True, text=True, timeout=TIMEOUT_S, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"{argv[:3]} failed: {proc.stderr.strip()[-300:]}")
    return proc.stdout


def _parse_started(value: str) -> datetime | None:
    if not value or value.startswith("0001-"):
        return None
    # Docker returns RFC 3339 with nanoseconds; Python parses at most microseconds.
    value = re.sub(r"(\.\d{6})\d+", r"\1", value.replace("Z", "+00:00"))
    return datetime.fromisoformat(value)


def container_info(services: tuple[str, ...] = (), runner: Runner = subprocess.run) -> dict[str, ContainerInfo]:
    """Inspect containers of the given compose services (all services when empty)."""
    ps = _run(["docker", "compose", "-f", str(config.COMPOSE_FILE), "ps", "--all", "--format", "json", *services], runner)
    rows = [json.loads(line) for line in ps.splitlines() if line.strip()]
    rows = [r for r in rows if _CONTAINER_ID.match(r.get("ID", ""))]
    if not rows:
        return {}

    fmt = ("{{.Id}}|{{.Config.Image}}|{{.Image}}|{{.RestartCount}}|{{.State.StartedAt}}|{{.State.OOMKilled}}"
           "|{{.State.ExitCode}}")
    inspected = {}
    for line in _run(["docker", "inspect", "--format", fmt, *(r["ID"] for r in rows)], runner).splitlines():
        cid, ref, image_id, restarts, started, oom, exit_code = line.split("|")
        inspected[cid[:12]] = (ref, image_id, int(restarts), _parse_started(started), oom == "true", int(exit_code))

    tag_ids = {}
    for tag in sorted({ref for ref, *_ in inspected.values()}):
        proc = runner(["docker", "image", "inspect", "--format", "{{.Id}}", tag],
                      capture_output=True, text=True, timeout=TIMEOUT_S, check=False)
        tag_ids[tag] = proc.stdout.strip() if proc.returncode == 0 else None

    result = {}
    for r in rows:
        ref, image_id, restarts, started, oom, exit_code = inspected[r["ID"][:12]]
        result[r["Service"]] = ContainerInfo(
            service=r["Service"], container_id=r["ID"][:12], image=ref, state=r.get("State", "unknown"),
            health=r.get("Health") or None, restart_count=restarts, started_at=started, oom_killed=oom,
            exit_code=exit_code, running_image_id=image_id, tag_image_id=tag_ids.get(ref),
        )
    return result
