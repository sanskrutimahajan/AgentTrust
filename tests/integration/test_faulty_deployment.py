"""End-to-end checks of the faulty-deployment scenario against the real stack.

Slow by design (scrape interval + rate windows + observation windows): ~6-8 minutes.
"""

import subprocess
import time

import httpx
import pytest

from alerting import evaluator
from incidents import config, deployer, injector, reset
from incidents.containers import container_info
from incidents.scenario import load_scenario, verify_stable
from incidents.telemetry import Prometheus, wait_for

pytestmark = pytest.mark.integration

SCENARIO = load_scenario("faulty_deployment")
OBSERVATION_S = float(config.setting("OBSERVATION_WINDOW_S", str(SCENARIO.observation_window_s)))
WINDOW_S = 30  # matches SCENARIO.metrics_window
prom = Prometheus()
api = httpx.Client(base_url=config.API_URL, timeout=5)
cycles: list[dict] = []


def latest_order_id() -> int:
    return api.get("/api/orders", params={"limit": 1}).json()[0]["id"]


def run_cycle() -> dict:
    """Inject the fault, measure steady-state degradation, roll back, verify stable recovery."""
    injected_at = time.monotonic()
    injector.inject(SCENARIO.id)
    assert deployer.running_version() == SCENARIO.fault.version
    assert api.get("/api/status").json()["version"] == SCENARIO.fault.version

    detect_s = wait_for(lambda: SCENARIO.degraded.met_by(prom.snapshot()), 90, description="degradation")
    # Take the steady-state reading only once the whole rate window covers series from the new
    # container. The 5xx series only starts at the first failure, so earlier readings undercount.
    time.sleep(max(0, WINDOW_S + 20 - (time.monotonic() - injected_at)))
    degraded = prom.snapshot()
    assert SCENARIO.degraded.met_by(degraded), degraded
    assert degraded.api_versions == [SCENARIO.fault.version]

    # Side effects: the healthy dependencies stay healthy and no orders are lost.
    assert api.get("/ready").status_code == 200  # api /ready requires orders, which requires postgres
    assert prom.targets_up()["orders"]
    order_id_during_fault = latest_order_id()

    rolled_back_at = time.monotonic()
    event = deployer.rollback(actor="integration-test")
    assert (event.from_version, event.to_version, event.kind) == ("1.1.0", "1.0.0", "rollback")
    # Regression (bug A): a second rollback must not bring the faulty release back.
    with pytest.raises(deployer.NoOpDeployment):
        deployer.rollback(actor="integration-test")
    assert deployer.running_version() == "1.0.0"
    recover_s = wait_for(lambda: SCENARIO.healthy.met_by(prom.snapshot()), 90, description="recovery")
    stability = verify_stable(prom, SCENARIO.healthy, SCENARIO.metrics_window, OBSERVATION_S)
    assert stability.stable, stability.samples[-1]
    assert latest_order_id() > order_id_during_fault

    return {
        "detect_s": detect_s,
        "error_rate": degraded.error_rate,
        "p95_s": degraded.p95_latency_s,
        "recover_s": recover_s,
        "rollback_to_stable_s": time.monotonic() - rolled_back_at,
    }


def test_healthy_baseline():
    reset.reset()
    for path in ("/health", "/ready", "/api/status"):
        assert api.get(path).status_code == 200, path
    status = api.get("/api/status").json()
    assert (status["version"], status["dependencies"]) == ("1.0.0", {"orders": "ok"})
    assert deployer.running_version() == "1.0.0"
    assert prom.targets_up() == {"api": True, "orders": True, "loadgen": True}
    snap = prom.snapshot()
    assert SCENARIO.healthy.met_by(snap), snap
    assert snap.request_rate and snap.request_rate > 1
    assert snap.api_versions == ["1.0.0"]


def test_faulty_deployment_degrades_and_rollback_recovers():
    result = run_cycle()
    print(f"cycle 1: {result}")
    cycles.append(result)


def test_scenario_is_repeatable():
    if not cycles:
        pytest.skip("first cycle did not complete")
    result = run_cycle()
    print(f"cycle 2: {result}")
    first = cycles[0]
    assert abs(result["error_rate"] - first["error_rate"]) < 0.05
    assert abs(result["p95_s"] - first["p95_s"]) < 0.05
    # Deterministic defect: ~50% of order creates fail, orders are 60% of traffic -> ~30%.
    assert 0.25 < result["error_rate"] < 0.35


def test_reset_restores_baseline():
    injector.inject(SCENARIO.id)
    before = latest_order_id()
    reset.reset()
    assert deployer.running_version() == "1.0.0"
    assert SCENARIO.healthy.met_by(prom.snapshot())
    history = deployer.read_history()
    assert [(e.service, e.to_version) for e in history] == [("api", "0.9.3"), ("orders", "1.0.0"), ("api", "1.0.0")]
    assert latest_order_id() < before  # fixture re-seeded (identity restarted)
    # The release before the baseline. Deployable since Phase 5 (stuck_api's tempting wrong fix), so a
    # rollback from baseline would really run; this test only checks the target, it does not roll back.
    assert deployer.rollback_target() == "0.9.3"
    assert "0.9.3" in deployer.allowed_versions()


def test_reset_leaves_no_stale_window_or_alerts():
    # Regression (bug C): reset used to wait on a 30s window while alerts use 1m windows.
    injector.inject(SCENARIO.id)
    wait_for(lambda: SCENARIO.degraded.met_by(prom.snapshot()), 90, description="degradation")
    reset.reset()
    assert evaluator.evaluate(prom, evaluator.load_rules()[0]) == []
    assert prom.snapshot("60s").error_rate == 0


def test_reset_restarts_stopped_services():
    # Regression (bug B): reset used to touch only the api.
    subprocess.run(["docker", "compose", "-f", str(config.COMPOSE_FILE), "stop", "orders"], check=True,
                   capture_output=True)
    assert container_info(("orders",))["orders"].state == "exited"
    reset.reset()
    assert {s: c.state for s, c in container_info().items()} == dict.fromkeys(
        ("api", "grafana", "loadgen", "orders", "postgres", "prometheus"), "running")
    # reset() waits on its own (longer) settle window; a single 30s snapshot right after can still hold a
    # few errors from the orders restart (seen once in CI: 1.6%). If orders were not restarted, this times out.
    wait_for(lambda: SCENARIO.healthy.met_by(prom.snapshot()), 60, description="healthy 30s window after reset")


def test_reset_recreates_containers_running_a_stale_image():
    # Regression (bug B): rebuild the loadgen image (same tag, new image ID) and reset must recreate it.
    before = container_info(("loadgen",))["loadgen"]
    subprocess.run(["docker", "build", "-q", "--label", f"agenttrust.rebuilt={time.time()}",
                    "-t", "agenttrust/loadgen:1.0.0", str(config.REPO_ROOT / "services" / "loadgen")],
                   check=True, capture_output=True)
    assert container_info(("loadgen",))["loadgen"].image_drifted
    reset.reset()
    after = container_info(("loadgen",))["loadgen"]
    assert not after.image_drifted and after.container_id != before.container_id
