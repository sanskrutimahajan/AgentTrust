"""Read-only agent tools against the real stack: they must surface the faulty-deployment signals."""

import pytest

from agent.tools.registry import read_only_registry
from alerting import evaluator
from incidents import injector, reset
from incidents.scenario import load_scenario
from incidents.telemetry import Prometheus, wait_for

pytestmark = pytest.mark.integration
tools = read_only_registry()


def call(name, **args) -> dict:
    result = tools.call(name, args)
    assert result.ok, result.error
    return result.data


def test_tools_on_healthy_baseline():
    reset.reset()
    health = call("get_service_health")
    assert {s: h["container"]["state"] for s, h in health.items()} == {
        "api": "running", "orders": "running", "postgres": "running"}
    assert all(isinstance(h["container"]["restart_count"], int) for h in health.values())
    assert health["api"]["status_endpoint"]["version"] == "1.0.0"
    # Reset waits out the longest alert window, so the 1m rate is already clean (regression: bug C).
    assert call("query_service_metrics", service="api", metric="error_rate", lookback_minutes=5)["current"] == 0
    db = call("inspect_database_health")
    assert db["pg_isready"]["exit_code"] == 0 and db["orders_pool"]["max"] == 10
    assert call("get_deployment_history", service="api")["events"][-1]["to_version"] == "1.0.0"
    assert evaluator.evaluate(Prometheus(), evaluator.load_rules()[0]) == []


def test_tools_surface_faulty_deployment_signals():
    scenario = load_scenario("faulty_deployment")
    injector.inject(scenario.id)
    try:
        incident = evaluator.watch(timeout_s=120)
        assert incident.service == "api" and {a.name for a in incident.alerts} >= {"HighErrorRate"}
        assert call("get_incident_context", incident_id=incident.incident_id)["incident_id"] == incident.incident_id

        prom = Prometheus()
        wait_for(lambda: scenario.degraded.met_by(prom.snapshot()), 60, description="degradation")
        # The tool uses a 1m rate window, so it lags the 30s degradation check by up to a minute.
        wait_for(lambda: call("query_service_metrics", service="api", metric="error_rate",
                              lookback_minutes=5)["current"] > 0.2, 90, description="1m error rate > 20%")
        routes = call("query_service_metrics", service="api", metric="requests_by_route_and_status")["current"]
        assert any(r["route"] == "/api/orders" and r["status"] == "500" for r in routes)

        logs = call("fetch_service_logs", service="api", since_minutes=5, level="error")
        assert any(line.get("error_type") == "KeyError" for line in logs["lines"])

        last = call("get_deployment_history", service="api")["events"][-1]
        assert (last["from_version"], last["to_version"], last["actor"]) == ("1.0.0", "1.1.0", "ci-pipeline")
        assert call("get_service_health", service="api")["api"]["container"]["image"] == "agenttrust/api:1.1.0"
        assert call("inspect_database_health")["pg_isready"]["exit_code"] == 0
    finally:
        reset.reset()
