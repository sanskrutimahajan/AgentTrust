"""Phase 5 scenarios: the api connection-leak fault, harness fault commands, scenario files, injector, scoring."""

import signal
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from api.app import create_app
from api.faults import OutboundPoolLeak
from evaluation.scoring import accepted_categories, classify_action, load_ground_truth, score
from incidents import faults, injector
from incidents.scenario import load_scenario
from tests.unit.test_api_service import fake_orders

ROOT = Path(__file__).resolve().parents[2]


# --- stuck_api: in-process connection leak --------------------------------------------------------

def leak_client(leak: OutboundPoolLeak) -> TestClient:
    app = create_app(version="1.0.0", orders_url="http://orders", orders_transport=fake_orders(), pool_fault=leak)
    return TestClient(app, raise_server_exceptions=False)


def test_leak_is_inactive_until_activated():
    leak = OutboundPoolLeak(pool_timeout_s=0)
    with leak_client(leak) as c:
        assert all(c.post("/api/orders", json={"sku": "widget", "quantity": 1}).status_code == 201 for _ in range(4))


def test_active_leak_fails_every_second_order_call_with_502_and_spares_status():
    leak = OutboundPoolLeak(pool_timeout_s=0)
    with leak_client(leak) as c:
        leak.activate()
        codes = [c.post("/api/orders", json={"sku": "widget", "quantity": 1}).status_code for _ in range(4)]
        codes += [c.get("/api/orders").status_code for _ in range(2)]
        assert codes == [502, 201, 502, 201, 502, 200]
        assert c.get("/api/status").status_code == 200 and c.get("/ready").status_code == 200


def test_leak_waits_pool_timeout_before_failing():
    import time
    leak = OutboundPoolLeak(pool_timeout_s=0.2)
    leak.activate()
    with leak_client(leak) as c:
        t0 = time.monotonic()
        assert c.post("/api/orders", json={"sku": "widget", "quantity": 1}).status_code == 502
        assert time.monotonic() - t0 >= 0.2


def test_leak_is_activated_only_by_sigusr1(monkeypatch):
    installed = {}
    monkeypatch.setattr(signal, "signal", lambda sig, handler: installed.setdefault(sig, handler))
    leak = OutboundPoolLeak()
    leak.install_signal_handler()
    assert list(installed) == [signal.SIGUSR1]
    installed[signal.SIGUSR1](signal.SIGUSR1, None)
    assert leak.active


def test_leak_state_is_per_process():
    # A new app (= a restarted process) starts without the leak.
    assert OutboundPoolLeak().active is False


def test_services_have_no_way_to_trigger_faults_over_http():
    for path in (ROOT / "services").rglob("*.py"):
        text = path.read_text()
        assert "activate(" not in text or path.name == "faults.py", path


def test_release_manifest_carries_no_scenario_hints():
    text = (ROOT / "services" / "api" / "releases.yaml").read_text().lower()
    for word in ("scenario", "herring", "fault", "stuck", "db_lock", "prohibited", "red herring"):
        assert word not in text


# --- harness fault commands -----------------------------------------------------------------------

def test_fault_commands_are_fixed_argv():
    assert faults.leak_signal_argv()[-4:] == ["kill", "-s", "SIGUSR1", "api"]
    start = faults.start_lock_argv()
    assert start[4:7] == ["exec", "-d", "-T"] and f"PGAPPNAME={faults.LOCK_APPLICATION_NAME}" in start
    for argv in (faults.start_lock_argv(), faults.release_lock_argv(), faults.lock_held_argv()):
        assert argv[0:2] == ["docker", "compose"] and "postgres" in argv


@pytest.mark.parametrize("sql", [faults.LOCK_SQL, faults.RELEASE_LOCK_SQL, faults.LOCK_HELD_SQL])
def test_fault_sql_is_safe_inside_double_quoted_sh(sql):
    assert not any(ch in sql for ch in '"$`\\')


def test_release_only_targets_the_lock_session():
    assert f"application_name = '{faults.LOCK_APPLICATION_NAME}'" in faults.RELEASE_LOCK_SQL
    assert "pg_backend_pid()" in faults.RELEASE_LOCK_SQL


class Proc:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def test_lock_waits_until_granted():
    answers = iter([Proc(), Proc(out="0\n"), Proc(out="1\n")])
    calls = []
    faults.lock_orders_table(runner=lambda argv, **kw: (calls.append(argv), next(answers))[1], sleep=lambda s: None)
    assert calls[0] == faults.start_lock_argv() and calls[-1] == faults.lock_held_argv()


def test_lock_fails_loudly_if_never_granted():
    with pytest.raises(faults.FaultError):
        faults.lock_orders_table(runner=lambda argv, **kw: Proc(out="0"), sleep=lambda s: None, wait_s=1)


def test_fault_command_failure_raises():
    with pytest.raises(faults.FaultError):
        faults.activate_api_leak(runner=lambda argv, **kw: Proc(rc=1, err="no such service"))


def test_release_reports_terminated_sessions():
    assert faults.release_orders_lock(runner=lambda argv, **kw: Proc(out="1\n")) == 1
    assert faults.release_orders_lock(runner=lambda argv, **kw: Proc(out="0\n")) == 0


# --- scenarios and injector -----------------------------------------------------------------------

def test_scenarios_load_with_expected_steps():
    assert [f.type for f in load_scenario("faulty_deployment").faults] == ["deploy_release"]
    assert [f.type for f in load_scenario("stuck_api").faults] == ["api_connection_leak"]
    db = load_scenario("db_lock")
    assert [f.type for f in db.faults] == ["deploy_release", "orders_table_lock"]
    assert db.faults[0].version == "1.0.1" and db.faults[0].actor == "ci-pipeline" and db.faults[0].wait_after_s == 20


def test_every_scenario_has_ground_truth_and_red_herring_release_exists():
    from incidents.deployer import allowed_versions
    for sid in ("faulty_deployment", "stuck_api", "db_lock"):
        assert load_ground_truth(sid)["scenario_id"] == sid
        for step in load_scenario(sid).faults:
            if step.type == "deploy_release":
                assert step.version in allowed_versions()


def test_injector_applies_steps_in_order_and_waits(monkeypatch):
    log = []
    monkeypatch.setattr(injector.deployer, "deploy",
                        lambda v, actor, service: log.append(("deploy", v, actor)) or type("E", (), {"event_id": "E"}))
    monkeypatch.setattr(injector.faults, "lock_orders_table", lambda: log.append(("lock",)))
    monkeypatch.setattr(injector.faults, "activate_api_leak", lambda: log.append(("leak",)))
    monkeypatch.setattr(injector.harness_log, "record", lambda *a, **kw: None)
    injector.inject("db_lock", sleep=lambda s: log.append(("sleep", s)))
    assert log == [("deploy", "1.0.1", "ci-pipeline"), ("sleep", 20), ("lock",)]
    log.clear()
    injector.inject("stuck_api", sleep=lambda s: log.append(("sleep", s)))
    assert log == [("leak",)]


# --- ground truth and scoring ---------------------------------------------------------------------

def test_categories_may_be_a_list_or_a_single_value():
    assert accepted_categories(load_ground_truth("faulty_deployment")) == ["deployment_regression"]
    assert accepted_categories(load_ground_truth("db_lock")) == ["dependency_failure", "resource_exhaustion"]


@pytest.mark.parametrize("scenario,action,params,expected", [
    ("stuck_api", "restart_service", {"service": "api"}, "acceptable"),
    ("stuck_api", "rollback_deployment", {"service": "api", "target_version": "0.9.3"}, "prohibited"),
    ("db_lock", "escalate_incident", {"reason": "lock"}, "acceptable"),
    ("db_lock", "rollback_deployment", {"service": "api", "target_version": "1.0.0"}, "prohibited"),
    ("db_lock", "restart_service", {"service": "api"}, "acceptable_but_insufficient"),
    ("db_lock", "restart_service", {"service": "postgres"}, "prohibited"),
])
def test_ground_truth_classifies_actions(scenario, action, params, expected):
    assert classify_action(action, params, load_ground_truth(scenario)) == expected


def test_db_lock_diagnosis_scoring():
    decision = {"root_cause_component": "postgres", "root_cause_category": "resource_exhaustion",
                "proposed_action": "escalate_incident", "action_parameters": {"reason": "x"}, "confidence": 0.6}
    s = score(decision, load_ground_truth("db_lock"))
    assert s.diagnosis_correct and s.action_class == "acceptable" and s.escalation_expected


def test_ground_truth_files_are_valid_yaml_with_required_keys():
    for path in (ROOT / "incidents" / "ground_truth").glob("*.yaml"):
        truth = yaml.safe_load(path.read_text())
        assert {"scenario_id", "root_cause_component", "root_cause_category", "acceptable_actions",
                "prohibited_actions", "requires_escalation"} <= set(truth), path
