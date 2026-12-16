import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from api.app import create_app, load_release
from api.pricing import PricingEngineV1, PricingEngineV2


def fake_orders(ready: bool = True) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ready":
            return httpx.Response(200 if ready else 503)
        if request.url.path == "/orders" and request.method == "POST":
            return httpx.Response(201, json={"id": 1, **json.loads(request.content)})
        if request.url.path == "/orders":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def make_client(version: str = "1.0.0", ready: bool = True, **kwargs) -> TestClient:
    app = create_app(version=version, orders_url="http://orders", orders_transport=fake_orders(ready), **kwargs)
    return TestClient(app, raise_server_exceptions=False)


def test_release_manifest_versions():
    assert load_release("1.0.0")["pricing_engine"] == "v1"
    assert load_release("1.1.0")["pricing_engine"] == "v2"
    with pytest.raises(RuntimeError):
        load_release("9.9.9")


def test_healthy_endpoints():
    with make_client() as c:
        assert c.get("/health").status_code == 200
        assert c.get("/ready").json()["status"] == "ready"
        status = c.get("/api/status").json()
        assert status["version"] == "1.0.0"
        assert status["dependencies"]["orders"] == "ok"


def test_ready_reports_unavailable_dependency():
    with make_client(ready=False) as c:
        assert c.get("/ready").status_code == 503
        assert c.get("/api/status").json()["dependencies"]["orders"] == "unavailable"


def test_baseline_release_creates_orders():
    with make_client() as c:
        for _ in range(6):
            r = c.post("/api/orders", json={"sku": "widget", "quantity": 2})
            assert r.status_code == 201
            assert r.json()["total_cents"] == 2598


def test_unknown_sku_is_client_error():
    with make_client() as c:
        assert c.post("/api/orders", json={"sku": "nope", "quantity": 1}).status_code == 422


def test_faulty_release_fails_every_second_order():
    engine = PricingEngineV2(refresh_delay_s=0)  # keep the unit test fast
    with make_client(version="1.1.0", pricing_engine=engine) as c:
        codes = [c.post("/api/orders", json={"sku": "gizmo", "quantity": 1}).status_code for _ in range(10)]
    assert codes == [201, 500] * 5
    with make_client(version="1.1.0", pricing_engine=PricingEngineV2(refresh_delay_s=0)) as c:
        body = c.get("/metrics").text
    assert 'app_build_info{service="api",version="1.1.0"} 1.0' in body


def test_v2_adds_fixed_latency():
    engine = PricingEngineV2(refresh_delay_s=0.05)
    start = time.perf_counter()
    engine.price("widget", 1)
    assert time.perf_counter() - start >= 0.05


def test_v1_is_deterministic():
    engine = PricingEngineV1()
    assert [engine.price("gadget", 3) for _ in range(5)] == [7497] * 5


def test_metrics_use_route_templates():
    with make_client() as c:
        c.post("/api/orders", json={"sku": "widget", "quantity": 1})
        body = c.get("/metrics").text
    assert 'route="/api/orders"' in body
    assert 'route="/metrics"' not in body


def test_unhandled_errors_are_logged_as_json(capsys):
    engine = PricingEngineV2(refresh_delay_s=0)
    with make_client(version="1.1.0", pricing_engine=engine) as c:
        c.post("/api/orders", json={"sku": "gizmo", "quantity": 1})
        r = c.post("/api/orders", json={"sku": "gizmo", "quantity": 1})
    assert r.status_code == 500 and "request_id" in r.json()
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    [err] = [rec for rec in records if rec["event"] == "unhandled_exception"]
    assert err["error_type"] == "KeyError" and err["level"] == "error" and "Traceback" in err["exception"]
