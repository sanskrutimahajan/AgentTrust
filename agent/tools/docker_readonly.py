"""Read-only Docker access for observability tools.

Every command is a fixed argv built here. Callers choose only from allowlisted services
and bounded integers; nothing is passed through a shell, and no state-changing
subcommand exists in this module.
"""

import subprocess
from collections.abc import Callable

from incidents import config
from incidents.containers import container_info

OBSERVABLE_SERVICES = ("api", "orders", "postgres")
TIMEOUT_S = 15

Runner = Callable[..., subprocess.CompletedProcess]


def _base() -> list[str]:
    return ["docker", "compose", "-f", str(config.COMPOSE_FILE)]


def _check_service(service: str) -> None:
    if service not in OBSERVABLE_SERVICES:
        raise ValueError(f"service must be one of {OBSERVABLE_SERVICES}")


def ps_argv() -> list[str]:
    return [*_base(), "ps", "--all", "--format", "json", *OBSERVABLE_SERVICES]


def logs_argv(service: str, since_minutes: int) -> list[str]:
    _check_service(service)
    if not (isinstance(since_minutes, int) and 1 <= since_minutes <= 60):
        raise ValueError("since_minutes must be an integer in [1, 60]")
    return [*_base(), "logs", "--no-color", "--no-log-prefix", "--since", f"{since_minutes}m", service]


def pg_isready_argv() -> list[str]:
    return [*_base(), "exec", "-T", "postgres", "sh", "-c", 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"']


# Fixed, read-only catalog query; no caller input reaches the SQL text.
PG_ACTIVITY_SQL = (
    "SELECT state, count(*) FROM pg_stat_activity WHERE datname = current_database() GROUP BY state "
    "UNION ALL SELECT 'max_connections', setting::int FROM pg_settings WHERE name = 'max_connections' "
    "UNION ALL SELECT 'waiting_on_lock', count(*) FROM pg_stat_activity "
    "WHERE datname = current_database() AND wait_event_type = 'Lock'"
)
# Sessions that block others: who they are, their state, how long their transaction has been open and how
# many sessions wait on them. Fixed and read-only, like the query above.
PG_BLOCKERS_SQL = (
    "SELECT coalesce(nullif(b.application_name, ''), 'unknown'), coalesce(b.state, 'unknown'), "
    "coalesce(extract(epoch FROM now() - b.xact_start)::int, 0), count(w.pid) "
    "FROM pg_stat_activity w JOIN pg_stat_activity b ON b.pid = ANY(pg_blocking_pids(w.pid)) "
    "GROUP BY 1, 2, 3 ORDER BY 4 DESC LIMIT 5"
)


def pg_activity_argv() -> list[str]:
    return [*_base(), "exec", "-T", "postgres", "sh", "-c",
            f'psql -At -F "," -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "{PG_ACTIVITY_SQL}"']


def pg_blockers_argv() -> list[str]:
    return [*_base(), "exec", "-T", "postgres", "sh", "-c",
            f'psql -At -F "," -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "{PG_BLOCKERS_SQL}"']


def run(argv: list[str], runner: Runner = subprocess.run) -> subprocess.CompletedProcess:
    return runner(argv, capture_output=True, text=True, timeout=TIMEOUT_S, check=False)


def container_states(runner: Runner = subprocess.run) -> dict[str, dict]:
    """State, health, image, restart count and uptime of the observable services."""
    return {
        svc: {
            "state": c.state,
            "health": c.health,
            "image": c.image,
            "restart_count": c.restart_count,
            "uptime_s": c.uptime_s,
            "oom_killed": c.oom_killed,
            "exit_code": c.exit_code,
        }
        for svc, c in container_info(OBSERVABLE_SERVICES, runner).items()
    }
