import subprocess
from datetime import UTC, datetime

import pytest

from incidents import deployer
from incidents.deployer import DeploymentError, DeploymentEvent


class FakeRunner:
    def __init__(self, running: str = "1.0.0", returncode: int = 0) -> None:
        self.calls: list[tuple[list[str], dict | None]] = []
        self.running, self.returncode = running, returncode

    def __call__(self, argv, env=None, **kwargs):
        self.calls.append((argv, env))
        cid = "c" * 12
        if "ps" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=f'{{"ID": "{cid}", "Service": "api", "State": "running"}}\n')
        if argv[:2] == ["docker", "inspect"]:
            line = f"{cid}|agenttrust/api:{self.running}|sha256:x|0|2026-10-21T05:00:00Z|false|0"
            return subprocess.CompletedProcess(argv, 0, stdout=line)
        if argv[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, stdout="sha256:x")
        return subprocess.CompletedProcess(argv, self.returncode, stdout="", stderr="boom")


@pytest.fixture
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(deployer, "HISTORY_FILE", tmp_path / "deployments.jsonl")
    monkeypatch.setattr(deployer, "LOCK_FILE", tmp_path / "deploy.lock")
    return tmp_path / "deployments.jsonl"


def test_allowed_versions_come_from_manifest():
    assert deployer.allowed_versions() == ["0.9.3", "1.0.0", "1.0.1", "1.1.0"]


def test_rejects_unknown_version_without_running_anything(isolated_state):
    runner = FakeRunner()
    with pytest.raises(DeploymentError, match="not in the release manifest"):
        deployer.deploy("1.0.0; rm -rf /", actor="t", runner=runner, history_path=isolated_state)
    assert runner.calls == []
    assert not isolated_state.exists()


def test_rejects_non_deployable_service(isolated_state):
    with pytest.raises(DeploymentError, match="not deployable"):
        deployer.deploy("1.0.0", actor="t", service="postgres", runner=FakeRunner(), history_path=isolated_state)


def test_compose_argv_is_fixed():
    argv = deployer.compose_up_argv("api")
    assert argv[:2] == ["docker", "compose"]
    assert argv[-1] == "api" and "--no-build" in argv and "--no-deps" in argv


def test_successful_deploy_records_event(isolated_state):
    runner = FakeRunner(running="1.0.0")
    event = deployer.deploy(
        "1.1.0", actor="ci-pipeline", runner=runner, verify=lambda v: True, history_path=isolated_state
    )
    up_argv, env = runner.calls[-1]
    assert up_argv == deployer.compose_up_argv("api")
    assert env["API_VERSION"] == "1.1.0"
    assert (event.from_version, event.to_version, event.status) == ("1.0.0", "1.1.0", "succeeded")
    assert deployer.read_history(isolated_state) == [event]


def test_failed_deploy_is_recorded_and_raised(isolated_state):
    with pytest.raises(DeploymentError, match="exited 1"):
        deployer.deploy("1.1.0", actor="t", runner=FakeRunner(returncode=1), history_path=isolated_state)
    [event] = deployer.read_history(isolated_state)
    assert event.status == "failed"


def test_unready_deploy_is_failure(isolated_state):
    with pytest.raises(DeploymentError, match="Timed out"):
        deployer.deploy(
            "1.1.0", actor="t", runner=FakeRunner(), verify=lambda v: False,
            ready_timeout_s=0, history_path=isolated_state,
        )


def _event(frm, to, status="succeeded", service="api", kind="deploy"):
    return DeploymentEvent(
        event_id="x", timestamp=datetime.now(UTC), service=service, from_version=frm, to_version=to,
        kind=kind, actor="t", summary="s", status=status,
    )


def test_rollback_target_ignores_failed_and_other_services():
    history = [_event("0.9.3", "1.0.0"), _event("1.0.0", "1.1.0"), _event("1.1.0", "1.2.0", status="failed"),
               _event("0.9.0", "1.0.0", service="orders")]
    assert deployer.rollback_target("api", history) == "1.0.0"
    assert deployer.rollback_target("api", []) is None


def test_rollback_after_rollback_never_returns_to_the_bad_release():
    # Regression: the target used to be the from_version of the latest event, which after a
    # rollback is the faulty release itself.
    history = [_event("0.9.3", "1.0.0"), _event("1.0.0", "1.1.0"), _event("1.1.0", "1.0.0", kind="rollback")]
    assert deployer.rollback_target("api", history) == "1.0.0"


def test_second_rollback_is_a_refused_no_op(isolated_state, monkeypatch):
    history = [_event("1.0.0", "1.1.0"), _event("1.1.0", "1.0.0", kind="rollback")]
    monkeypatch.setattr(deployer, "read_history", lambda path=None: history)
    runner = FakeRunner(running="1.0.0")
    with pytest.raises(deployer.NoOpDeployment):
        deployer.rollback(actor="t", runner=runner, verify=lambda v: True, history_path=isolated_state)
    assert [argv for argv, _ in runner.calls if "up" in argv] == []


def test_deploying_the_running_version_does_nothing(isolated_state):
    runner = FakeRunner(running="1.1.0")
    with pytest.raises(deployer.NoOpDeployment, match="already running 1.1.0"):
        deployer.deploy("1.1.0", actor="t", runner=runner, verify=lambda v: True, history_path=isolated_state)
    assert [argv for argv, _ in runner.calls if "up" in argv] == []
    assert not isolated_state.exists()


# --- Phase 3 additions: restart and unknown outcomes ------------------------------------------------

def test_restart_is_restricted_to_allowlisted_services():
    assert deployer.restart_argv("api")[-2:] == ["restart", "api"]
    for svc in ("postgres", "prometheus", "grafana", "orders", "loadgen", "api; rm -rf /"):
        with pytest.raises(DeploymentError, match="not restartable"):
            deployer.restart_argv(svc)


class RestartRunner(FakeRunner):
    """Simulates `docker compose restart`: the container start time changes after the restart."""

    def __init__(self, restart_rc=0, timeout=False):
        super().__init__()
        self.started, self.restart_rc, self.timeout = "2026-10-21T05:00:00Z", restart_rc, timeout

    def __call__(self, argv, env=None, **kwargs):
        if "restart" in argv:
            self.calls.append((argv, env))
            if self.timeout:
                raise subprocess.TimeoutExpired(argv, 1)
            if self.restart_rc == 0:
                self.started = "2026-10-21T06:00:00Z"
            return subprocess.CompletedProcess(argv, self.restart_rc, stdout="", stderr="restart failed")
        if argv[:2] == ["docker", "inspect"]:
            self.calls.append((argv, env))
            line = f"{'c' * 12}|agenttrust/api:{self.running}|sha256:x|0|{self.started}|false|0"
            return subprocess.CompletedProcess(argv, 0, stdout=line)
        return super().__call__(argv, env, **kwargs)


def test_restart_service_waits_for_a_new_start_time(isolated_state):
    out = deployer.restart_service("api", runner=RestartRunner(), ready_timeout_s=1)
    assert out["started_before"] != out["started_after"] and out["image"] == "agenttrust/api:1.0.0"


def test_restart_failure_and_timeout(isolated_state):
    with pytest.raises(DeploymentError, match="exited 1"):
        deployer.restart_service("api", runner=RestartRunner(restart_rc=1), ready_timeout_s=1)
    with pytest.raises(deployer.DeploymentOutcomeUnknown):
        deployer.restart_service("api", runner=RestartRunner(timeout=True), ready_timeout_s=1)


class TimeoutRunner(FakeRunner):
    def __call__(self, argv, env=None, **kwargs):
        if "up" in argv:
            raise subprocess.TimeoutExpired(argv, 1)
        return super().__call__(argv, env, **kwargs)


def test_deploy_timeout_is_recorded_as_unknown_not_failed(isolated_state):
    with pytest.raises(deployer.DeploymentOutcomeUnknown):
        deployer.deploy("1.1.0", actor="t", runner=TimeoutRunner(), history_path=isolated_state)
    [event] = deployer.read_history(isolated_state)
    assert event.status == "unknown"
    # An unknown deploy is never treated as a successful forward deploy for rollback purposes.
    assert deployer.rollback_target("api", [event]) is None
