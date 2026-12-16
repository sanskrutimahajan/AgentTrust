import httpx
import pytest

from incidents.scenario import load_scenario
from incidents.telemetry import HealthSnapshot, Prometheus, error_rate_query, wait_for


def prom_returning(results: dict[str, list]) -> Prometheus:
    def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params["query"]
        key = next((k for k in results if k in q), None)
        return httpx.Response(200, json={"status": "success", "data": {"result": results.get(key, [])}})

    return Prometheus(client=httpx.Client(base_url="http://prom", transport=httpx.MockTransport(handler)))


def test_error_rate_query_guards_missing_5xx_series():
    q = error_rate_query("1m")
    assert "or vector(0)" in q and "[1m]" in q and 'status=~"5.."' in q


def test_scalar_handles_empty_and_nan():
    prom = prom_returning({"empty": [], "nan": [{"metric": {}, "value": [0, "NaN"]}], "ok": [{"metric": {}, "value": [0, "0.25"]}]})
    assert prom.scalar("empty") is None
    assert prom.scalar("nan") is None
    assert prom.scalar("ok") == 0.25


def test_targets_and_versions():
    prom = prom_returning({
        "up": [{"metric": {"job": "api"}, "value": [0, "1"]}, {"metric": {"job": "orders"}, "value": [0, "0"]}],
        "app_build_info": [{"metric": {"version": "1.1.0"}, "value": [0, "1"]}],
    })
    assert prom.targets_up() == {"api": True, "orders": False}
    assert prom.api_versions() == ["1.1.0"]


def snap(err, p95):
    return HealthSnapshot(timestamp=0, error_rate=err, p50_latency_s=None, p95_latency_s=p95, request_rate=5, api_versions=[])


def test_scenario_criteria():
    s = load_scenario("faulty_deployment")
    assert s.fault.version == "1.1.0"
    assert s.healthy.met_by(snap(0.0, 0.01))
    assert not s.healthy.met_by(snap(0.05, 0.01))
    assert not s.healthy.met_by(snap(None, None))  # no data is never "healthy"
    assert s.degraded.met_by(snap(0.3, 0.39))
    assert not s.degraded.met_by(snap(0.3, 0.05))


def test_unknown_scenario():
    with pytest.raises(ValueError, match="Unknown scenario"):
        load_scenario("does_not_exist")
    # Path traversal into ground truth must be refused before touching the file.
    with pytest.raises(ValueError, match="Unknown scenario"):
        load_scenario("../ground_truth/faulty_deployment")


def test_wait_for_times_out():
    with pytest.raises(TimeoutError):
        wait_for(lambda: False, timeout_s=0, interval_s=0)
    assert wait_for(lambda: True, timeout_s=0) >= 0
