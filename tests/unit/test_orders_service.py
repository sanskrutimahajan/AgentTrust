from datetime import UTC, datetime

from fastapi.testclient import TestClient

from orders.app import NewOrder, Order, create_app


class InMemoryRepo:
    def __init__(self, healthy: bool = True) -> None:
        self.healthy = healthy
        self.orders: list[Order] = []

    def ping(self) -> None:
        if not self.healthy:
            raise ConnectionError("db down")

    def create(self, order: NewOrder) -> Order:
        created = Order(id=len(self.orders) + 1, created_at=datetime.now(UTC), **order.model_dump())
        self.orders.append(created)
        return created

    def list_recent(self, limit: int) -> list[Order]:
        return list(reversed(self.orders))[:limit]

    def pool_stats(self) -> dict[str, int]:
        return {"in_use": 1, "max": 10, "waiting": 0}

    def close(self) -> None:
        pass


def client(repo: InMemoryRepo) -> TestClient:
    return TestClient(create_app(repo=repo))


def test_health_and_ready():
    with client(InMemoryRepo()) as c:
        assert c.get("/health").json()["status"] == "ok"
        assert c.get("/ready").json() == {"status": "ready", "postgres": "ok"}


def test_ready_fails_when_db_unavailable():
    with client(InMemoryRepo(healthy=False)) as c:
        assert c.get("/ready").status_code == 503


def test_create_and_list_orders():
    with client(InMemoryRepo()) as c:
        r = c.post("/orders", json={"sku": "widget", "quantity": 2, "total_cents": 2598})
        assert r.status_code == 201
        assert c.get("/orders").json()[0]["sku"] == "widget"


def test_rejects_invalid_order():
    with client(InMemoryRepo()) as c:
        assert c.post("/orders", json={"sku": "widget", "quantity": 0, "total_cents": 1}).status_code == 422


def test_metrics_exposes_pool_and_requests():
    with client(InMemoryRepo()) as c:
        c.get("/health")
        body = c.get("/metrics").text
        assert 'db_pool_connections_max{service="orders"} 10.0' in body
        assert 'http_requests_total{method="GET",route="/health",service="orders",status="200"}' in body
