"""Harness-only fault primitives for the stuck_api and db_lock scenarios.

Like the deployer, every command is a fixed argv list. There is no shell on the host, and no caller
input reaches a command or SQL text. Agent code must never import this module (AST test).
"""

import subprocess
import time
from collections.abc import Callable

from incidents import config

TIMEOUT_S = 30
Runner = Callable[..., subprocess.CompletedProcess]

# The lock session looks like an ordinary maintenance job in pg_stat_activity: what an operator, or the
# agent's read-only database tool, would see. Ground truth says what it really is.
LOCK_APPLICATION_NAME = "nightly-reindex"
LOCK_HOLD_S = 900  # longer than any scenario's max duration; reset terminates it earlier
LOCK_SQL = f"BEGIN; LOCK TABLE orders IN ACCESS EXCLUSIVE MODE; SELECT pg_sleep({LOCK_HOLD_S}); COMMIT;"
RELEASE_LOCK_SQL = (
    "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
    f"WHERE application_name = '{LOCK_APPLICATION_NAME}' AND pid <> pg_backend_pid();"
)
LOCK_HELD_SQL = (
    "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
    f"WHERE a.application_name = '{LOCK_APPLICATION_NAME}' AND l.mode = 'AccessExclusiveLock' AND l.granted;"
)


class FaultError(RuntimeError):
    pass


def _base() -> list[str]:
    return ["docker", "compose", "-f", str(config.COMPOSE_FILE)]


def _psql(sql: str) -> str:
    # The SQL is double-quoted inside `sh -c`. The fixed strings above contain no double quote, `$` or
    # backtick (unit-tested), and none takes caller input.
    return f'psql -v ON_ERROR_STOP=1 -At -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "{sql}"'


def leak_signal_argv() -> list[str]:
    """SIGUSR1 to the api process, which activates its simulated connection leak (services/api/faults.py)."""
    return [*_base(), "kill", "-s", "SIGUSR1", "api"]


def start_lock_argv() -> list[str]:
    """Run the lock session detached *inside* the postgres container, so no host process has to stay alive."""
    return [*_base(), "exec", "-d", "-T", "-e", f"PGAPPNAME={LOCK_APPLICATION_NAME}", "postgres", "sh", "-c",
            _psql(LOCK_SQL)]


def release_lock_argv() -> list[str]:
    return [*_base(), "exec", "-T", "postgres", "sh", "-c", _psql(RELEASE_LOCK_SQL)]


def lock_held_argv() -> list[str]:
    return [*_base(), "exec", "-T", "postgres", "sh", "-c", _psql(LOCK_HELD_SQL)]


def _run(argv: list[str], runner: Runner) -> subprocess.CompletedProcess:
    proc = runner(argv, capture_output=True, text=True, timeout=TIMEOUT_S, check=False)
    if proc.returncode != 0:
        raise FaultError(f"{argv[3:6]} failed: {(proc.stderr or '').strip()[-300:]}")
    return proc


def activate_api_leak(runner: Runner = subprocess.run) -> None:
    _run(leak_signal_argv(), runner)


def lock_orders_table(runner: Runner = subprocess.run, sleep: Callable[[float], None] = time.sleep,
                      wait_s: float = 10.0) -> None:
    """Start the lock session and confirm the exclusive lock is actually granted."""
    _run(start_lock_argv(), runner)
    for _ in range(int(wait_s * 2)):
        if lock_is_held(runner):
            return
        sleep(0.5)
    raise FaultError("orders table lock was not granted in time")


def lock_is_held(runner: Runner = subprocess.run) -> bool:
    out = _run(lock_held_argv(), runner).stdout.strip()
    return out.isdigit() and int(out) > 0


def release_orders_lock(runner: Runner = subprocess.run) -> int:
    """Terminate any lock session. Returns how many sessions were terminated. Safe to call at any time."""
    out = _run(release_lock_argv(), runner).stdout.strip()
    return int(out) if out.isdigit() else 0
