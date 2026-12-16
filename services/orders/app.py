"""Orders service: internal service that owns order persistence in PostgreSQL."""

import os
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Protocol

from fastapi import FastAPI, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from prometheus_client import Gauge
from pydantic import BaseModel, Field

from common.logs import configure_logging
from common.metrics import instrument

SERVICE = "orders"
VERSION = os.environ.get("APP_VERSION", "1.0.0")

DB_POOL_IN_USE = Gauge("db_pool_connections_in_use", "Pool connections currently checked out.", ["service"])
DB_POOL_MAX = Gauge("db_pool_connections_max", "Maximum pool size.", ["service"])
DB_POOL_WAITING = Gauge("db_pool_requests_waiting", "Requests waiting for a pool connection.", ["service"])


class NewOrder(BaseModel):
    sku: str = Field(min_length=1, max_length=64)
    quantity: int = Field(ge=1, le=1000)
    total_cents: int = Field(ge=0)


class Order(NewOrder):
    id: int
    created_at: datetime


class OrderRepository(Protocol):
    def ping(self) -> None: ...
    def create(self, order: NewOrder) -> Order: ...
    def list_recent(self, limit: int) -> list[Order]: ...
    def pool_stats(self) -> dict[str, int]: ...
    def close(self) -> None: ...


class PostgresOrderRepository:
    def __init__(self, dsn: str, max_size: int) -> None:
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        self.pool = ConnectionPool(
            dsn, min_size=1, max_size=max_size, timeout=2.0, kwargs={"row_factory": dict_row}, open=True
        )

    def ping(self) -> None:
        with self.pool.connection() as conn:
            conn.execute("SELECT 1")

    def create(self, order: NewOrder) -> Order:
        with self.pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO orders (sku, quantity, total_cents) VALUES (%s, %s, %s) "
                "RETURNING id, sku, quantity, total_cents, created_at",
                (order.sku, order.quantity, order.total_cents),
            ).fetchone()
        return Order(**row)

    def list_recent(self, limit: int) -> list[Order]:
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT id, sku, quantity, total_cents, created_at FROM orders ORDER BY id DESC LIMIT %s",
                (limit,),
            ).fetchall()
        return [Order(**r) for r in rows]

    def pool_stats(self) -> dict[str, int]:
        stats = self.pool.get_stats()
        size, available = stats.get("pool_size", 0), stats.get("pool_available", 0)
        return {
            "in_use": size - available,
            "max": stats.get("pool_max", 0),
            "waiting": stats.get("requests_waiting", 0),
        }

    def close(self) -> None:
        self.pool.close()


def create_app(repo: OrderRepository | None = None) -> FastAPI:
    log = configure_logging(SERVICE, VERSION)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal repo
        if repo is None:
            repo = PostgresOrderRepository(
                os.environ["DATABASE_URL"], max_size=int(os.environ.get("DB_POOL_MAX", "10"))
            )
        DB_POOL_IN_USE.labels(SERVICE).set_function(lambda: repo.pool_stats()["in_use"])
        DB_POOL_MAX.labels(SERVICE).set_function(lambda: repo.pool_stats()["max"])
        DB_POOL_WAITING.labels(SERVICE).set_function(lambda: repo.pool_stats()["waiting"])
        log.info("service_started")
        yield
        repo.close()

    app = FastAPI(title="AgentTrust orders", version=VERSION, lifespan=lifespan)
    instrument(app, SERVICE, VERSION)

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "service": SERVICE, "version": VERSION}

    @app.get("/ready")
    async def ready() -> dict:
        try:
            await run_in_threadpool(repo.ping)
        except Exception as exc:
            log.warning("readiness_failed", extra={"dependency": "postgres", "error": str(exc)})
            raise HTTPException(503, detail={"status": "not_ready", "postgres": "unavailable"})
        return {"status": "ready", "postgres": "ok"}

    @app.post("/orders", status_code=201)
    async def create_order(order: NewOrder) -> Order:
        return await run_in_threadpool(repo.create, order)

    @app.get("/orders")
    async def list_orders(limit: int = Query(50, ge=1, le=200)) -> list[Order]:
        return await run_in_threadpool(repo.list_recent, limit)

    return app


app = create_app()
