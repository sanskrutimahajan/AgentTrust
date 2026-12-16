"""Reset the playground to its known baseline between experiments.

These are harness-only operations (including re-seeding the database). They are never
exposed as agent tools.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import uuid
from datetime import UTC, datetime, timedelta

from alerting.evaluator import evaluate, load_rules
from incidents import config, deployer, faults, harness_log
from incidents.containers import container_info
from incidents.scenario import HealthyCriteria
from incidents.telemetry import Prometheus, wait_for

FIXTURE = config.REPO_ROOT / "incidents" / "fixtures" / "deployment_history.json"
ARCHIVE_DIR = config.STATE_DIR / "archive"
DEFAULT_HEALTHY = HealthyCriteria(max_error_rate=0.01, max_p95_latency_s=0.30)


def _compose(*args: str, timeout: float = 120, env: dict | None = None) -> None:
    argv = ["docker", "compose", "-f", str(config.COMPOSE_FILE), *args]
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False, env=env)
    if proc.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed: {proc.stderr.strip()[-500:]}")


def restore_history(now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    if deployer.HISTORY_FILE.exists():
        ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
        shutil.move(deployer.HISTORY_FILE, ARCHIVE_DIR / f"deployments-{now:%Y%m%dT%H%M%S%f}.jsonl")
    for e in json.loads(FIXTURE.read_text())["events"]:
        deployer.append_history(
            deployer.DeploymentEvent(
                event_id=uuid.uuid4().hex,
                timestamp=now - timedelta(hours=e["age_hours"]),
                service=e["service"],
                from_version=e["from_version"],
                to_version=e["to_version"],
                kind=e["kind"],
                actor=e["actor"],
                summary=e["summary"],
                status="succeeded",
            )
        )


def window_seconds(window: str) -> int:
    match = re.fullmatch(r"(\d+)([smh])", window)
    if not match:
        raise ValueError(f"unsupported window {window!r}")
    return int(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2]]


def settle_window(scenario_window: str = "30s") -> str:
    """Longest rate window used by any health check or alert rule.

    Reset must wait until this whole window is clean; otherwise an alert can fire right after a
    reset on samples left over from the previous run.
    """
    windows = [scenario_window] + [r.window for r in load_rules()[0] if r.query != "up"]
    return f"{max(window_seconds(w) for w in windows)}s"


def ensure_baseline_containers(baseline: str) -> dict:
    """Every service running, api on the baseline release, no container running a stale image."""
    env = {**os.environ, "API_VERSION": baseline}
    # Starts stopped/missing services and recreates the api if it runs another release. This bypasses
    # the deployer on purpose: reset must work even when dependencies are down, which would make a
    # deployer readiness check fail. The deployment history is replaced by the fixture below.
    _compose("up", "-d", "--no-build", "--wait", env=env, timeout=180)
    # Always start from a fresh api process, so in-process faults (stuck_api's connection leak) never
    # carry over. `up` alone keeps a container that already runs the baseline release.
    _compose("up", "-d", "--no-build", "--wait", "--no-deps", "--force-recreate", "api", env=env, timeout=180)
    drifted = sorted(s for s, c in container_info().items() if c.image_drifted)
    if drifted:
        _compose("up", "-d", "--no-build", "--wait", "--no-deps", "--force-recreate", *drifted, env=env, timeout=180)
    containers = container_info()
    problems = [f"{s}: {c.state}" for s, c in containers.items() if c.state != "running"]
    problems += [f"{s}: stale image" for s, c in containers.items() if c.image_drifted]
    if deployer.running_version("api") != baseline:
        problems.append(f"api not on baseline {baseline}")
    if problems:
        raise RuntimeError(f"reset could not reach baseline: {problems}")
    return {"recreated_for_drift": drifted}


def reset(wait_healthy: bool = True, healthy: HealthyCriteria = DEFAULT_HEALTHY, timeout_s: float = 240) -> None:
    baseline = deployer.load_releases()["baseline"]
    details = ensure_baseline_containers(baseline)
    # Terminate a db_lock session before anything touches the orders table (re-seeding would block on it).
    details["lock_sessions_terminated"] = faults.release_orders_lock()
    _compose("exec", "-T", "postgres", "sh", "-c",
             'psql -v ON_ERROR_STOP=1 -q -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f /docker-entrypoint-initdb.d/02_seed.sql')
    restore_history()
    _compose("restart", "loadgen")
    if wait_healthy:
        prom, rules, window = Prometheus(), load_rules()[0], settle_window()
        wait_for(lambda: healthy.met_by(prom.snapshot(window)) and not evaluate(prom, rules),
                 timeout_s, interval_s=5, description=f"baseline health over {window} and no firing alerts")
    harness_log.record("reset", baseline=baseline, **details)


def main() -> None:
    parser = argparse.ArgumentParser(description="Reset the playground to baseline.")
    parser.add_argument("--no-wait", action="store_true", help="don't wait for healthy metrics")
    args = parser.parse_args()
    reset(wait_healthy=not args.no_wait)
    print("Reset complete.")


if __name__ == "__main__":
    main()
