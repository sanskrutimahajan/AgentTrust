"""Controlled deployment of api release images.

The only supported way to change the running api version. Versions are validated
against the release manifest, commands are fixed argv lists (no shell, no
caller-supplied flags), and every attempt is appended to the deployment history.
"""

import argparse
import fcntl
import os
import subprocess
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import httpx
import yaml

from incidents import config
from incidents.containers import container_info
from incidents.deploy_history import HISTORY_FILE, DeploymentEvent, append_history, read_history
from incidents.telemetry import wait_for

DEPLOYABLE_SERVICES = ("api",)
LOCK_FILE = config.STATE_DIR / "deploy.lock"

Runner = Callable[..., subprocess.CompletedProcess]


class DeploymentError(RuntimeError):
    pass


class NoOpDeployment(DeploymentError):
    """The requested version is already running."""


class DeploymentOutcomeUnknown(DeploymentError):
    """The command timed out: the change may or may not have been applied. Reconcile before acting again."""


# Services that may ever be restarted by any caller. Data and monitoring services are never restartable.
RESTARTABLE_SERVICES = ("api",)


def load_releases(path: Path = config.RELEASES_FILE) -> dict:
    return yaml.safe_load(path.read_text())


def allowed_versions(path: Path = config.RELEASES_FILE) -> list[str]:
    return sorted(load_releases(path)["releases"])


def compose_up_argv(service: str) -> list[str]:
    if service not in DEPLOYABLE_SERVICES:
        raise DeploymentError(f"Service {service!r} is not deployable")
    return ["docker", "compose", "-f", str(config.COMPOSE_FILE), "up", "-d", "--no-deps", "--no-build", "--wait", service]


def running_version(service: str = "api", runner: Runner = subprocess.run) -> str | None:
    """Release of the running container, from the image reference it was created with (not from the app)."""
    info = container_info((service,), runner).get(service)
    if info is None or ":" not in info.image:
        return None
    return info.image.rsplit(":", 1)[1]


@contextmanager
def deploy_lock():
    """Serialises every state-changing operation on deployable services (deploys, rollbacks, restarts)."""
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DeploymentError("Another deployment is in progress")
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _api_serves(version: str) -> bool:
    with httpx.Client(base_url=config.API_URL, timeout=2.0) as c:
        return c.get("/ready").status_code == 200 and c.get("/api/status").json().get("version") == version


def deploy(
    version: str,
    actor: str,
    service: str = "api",
    kind: Literal["deploy", "rollback"] = "deploy",
    *,
    runner: Runner = subprocess.run,
    verify: Callable[[str], bool] = _api_serves,
    ready_timeout_s: float = 60,
    command_timeout_s: float = 120,
    history_path: Path = HISTORY_FILE,
) -> DeploymentEvent:
    releases = load_releases()["releases"]
    if version not in releases:
        raise DeploymentError(f"Version {version!r} is not in the release manifest: {sorted(releases)}")
    argv = compose_up_argv(service)  # validates service

    with deploy_lock():
        from_version = running_version(service, runner)
        if from_version == version:
            # Idempotency: nothing would change, so nothing runs and no history event is written.
            raise NoOpDeployment(f"{service} is already running {version}")
        env = {**os.environ, "API_VERSION": version}
        status, detail = "succeeded", None
        try:
            proc = runner(argv, env=env, capture_output=True, text=True, timeout=command_timeout_s, check=False)
            if proc.returncode != 0:
                raise DeploymentError(f"docker compose exited {proc.returncode}: {proc.stderr.strip()[-500:]}")
            wait_for(lambda: verify(version), ready_timeout_s, description=f"{service} {version} ready")
        except subprocess.TimeoutExpired:
            status, detail = "unknown", f"docker compose did not finish within {command_timeout_s}s"
        except (DeploymentError, TimeoutError) as exc:
            status, detail = "failed", str(exc)
        event = DeploymentEvent(
            event_id=uuid.uuid4().hex,
            timestamp=datetime.now(UTC),
            service=service,
            from_version=from_version,
            to_version=version,
            kind=kind,
            actor=actor,
            summary=releases[version]["summary"],
            status=status,
            detail=detail,
        )
        append_history(event, history_path)
    if status == "unknown":
        raise DeploymentOutcomeUnknown(detail)
    if status == "failed":
        raise DeploymentError(detail)
    return event


def restart_argv(service: str) -> list[str]:
    if service not in RESTARTABLE_SERVICES:
        raise DeploymentError(f"Service {service!r} is not restartable")
    return ["docker", "compose", "-f", str(config.COMPOSE_FILE), "restart", service]


def restart_service(
    service: str,
    *,
    runner: Runner = subprocess.run,
    ready_timeout_s: float = 60,
    command_timeout_s: float = 120,
) -> dict:
    """Restart the running container of an allowlisted service, keeping its current release.

    Completing a restart says nothing about whether an incident is fixed; that is the verifier's job.
    Returns the container's start time before and after. Raises DeploymentError on failure and
    DeploymentOutcomeUnknown if the command times out.
    """
    argv = restart_argv(service)  # validates service
    with deploy_lock():
        before = container_info((service,), runner).get(service)
        if before is None or before.state != "running":
            raise DeploymentError(f"{service} is not running; restart refused")
        try:
            proc = runner(argv, capture_output=True, text=True, timeout=command_timeout_s, check=False)
        except subprocess.TimeoutExpired:
            raise DeploymentOutcomeUnknown(f"docker compose restart did not finish within {command_timeout_s}s")
        if proc.returncode != 0:
            raise DeploymentError(f"docker compose exited {proc.returncode}: {proc.stderr.strip()[-500:]}")

        def restarted_and_healthy() -> bool:
            now = container_info((service,), runner).get(service)
            return (now is not None and now.state == "running" and now.started_at != before.started_at
                    and now.health in (None, "healthy"))

        try:
            wait_for(restarted_and_healthy, ready_timeout_s, interval_s=1, description=f"{service} healthy after restart")
        except TimeoutError as exc:
            raise DeploymentError(str(exc))
        after = container_info((service,), runner)[service]
    return {"service": service, "image": after.image, "started_before": before.started_at,
            "started_after": after.started_at, "container_id": after.container_id}


def rollback_target(service: str = "api", history: list[DeploymentEvent] | None = None) -> str | None:
    """Version that was running before the most recent successful forward deploy of `service`.

    Rollback events are skipped on purpose: after deploy 1.0.0 -> 1.1.0 and rollback 1.1.0 -> 1.0.0,
    the target is still 1.0.0 (never the release that was just rolled back).
    """
    events = history if history is not None else read_history()
    deploys = [e for e in events if e.service == service and e.status == "succeeded" and e.kind == "deploy"]
    return deploys[-1].from_version if deploys else None


def rollback(actor: str, service: str = "api", **kwargs) -> DeploymentEvent:
    target = rollback_target(service)
    if target is None:
        raise DeploymentError(f"No previous version recorded for {service}")
    return deploy(target, actor, service, kind="rollback", **kwargs)


def main() -> None:
    parser = argparse.ArgumentParser(description="Deploy or roll back the api service.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("deploy")
    d.add_argument("version", choices=allowed_versions())
    d.add_argument("--actor", default="operator")
    r = sub.add_parser("rollback")
    r.add_argument("--actor", default="operator")
    sub.add_parser("history")
    sub.add_parser("status")
    args = parser.parse_args()

    if args.cmd == "deploy":
        print(deploy(args.version, args.actor).model_dump_json(indent=2))
    elif args.cmd == "rollback":
        print(rollback(args.actor).model_dump_json(indent=2))
    elif args.cmd == "history":
        for e in read_history():
            print(e.model_dump_json())
    else:
        print(running_version())


if __name__ == "__main__":
    main()
