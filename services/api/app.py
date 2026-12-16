"""API service: public entry point. Prices orders and forwards them to the orders service."""

import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import yaml
from fastapi import FastAPI, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from api.faults import OutboundPoolLeak
from api.pricing import ENGINES, UnknownSku
from common.logs import configure_logging
from common.metrics import instrument

SERVICE = "api"
RELEASES_FILE = Path(__file__).with_name("releases.yaml")


class OrderRequest(BaseModel):
    sku: str = Field(min_length=1, max_length=64)
    quantity: int = Field(ge=1, le=1000)


def load_release(version: str, path: Path = RELEASES_FILE) -> dict:
    releases = yaml.safe_load(path.read_text())["releases"]
    if version not in releases:
        raise RuntimeError(f"Unknown release {version!r}; known: {sorted(releases)}")
    return releases[version]


def create_app(
    version: str | None = None,
    orders_url: str | None = None,
    orders_transport: httpx.AsyncBaseTransport | None = None,
    pricing_engine=None,
    pool_fault: OutboundPoolLeak | None = None,
    install_fault_signal: bool = False,
) -> FastAPI:
    version = version or os.environ.get("APP_VERSION", "1.0.0")
    release = load_release(version)
    engine = pricing_engine or ENGINES[release["pricing_engine"]]()
    orders_url = orders_url or os.environ.get("ORDERS_URL", "http://orders:8000")
    log = configure_logging(SERVICE, version)
    started = time.monotonic()
    client: httpx.AsyncClient | None = None
    pool_fault = pool_fault or OutboundPoolLeak()
    if install_fault_signal:
        pool_fault.install_signal_handler()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal client
        client = httpx.AsyncClient(base_url=orders_url, timeout=2.0, transport=orders_transport)
        log.info("service_started", extra={"pricing_engine": release["pricing_engine"]})
        yield
        await client.aclose()

    app = FastAPI(title="AgentTrust api", version=version, lifespan=lifespan)
    instrument(app, SERVICE, version)

    async def orders_ready() -> bool:
        try:
            return (await client.get("/ready")).status_code == 200
        except httpx.HTTPError:
            return False

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "service": SERVICE, "version": version}

    @app.get("/ready")
    async def ready():
        if not await orders_ready():
            log.warning("readiness_failed", extra={"dependency": "orders"})
            return JSONResponse({"status": "not_ready", "orders": "unavailable"}, status_code=503)
        return {"status": "ready", "orders": "ok"}

    @app.get("/api/status")
    async def status() -> dict:
        return {
            "service": SERVICE,
            "version": version,
            "uptime_s": round(time.monotonic() - started, 1),
            "dependencies": {"orders": "ok" if await orders_ready() else "unavailable"},
        }

    @app.post("/api/orders", status_code=201)
    async def create_order(req: OrderRequest):
        try:
            total = await run_in_threadpool(engine.price, req.sku, req.quantity)
        except UnknownSku:
            raise HTTPException(422, detail=f"unknown sku {req.sku!r}")
        try:
            await pool_fault.before_outbound_call()
            resp = await client.post("/orders", json={**req.model_dump(), "total_cents": total})
        except httpx.HTTPError as exc:
            log.error("orders_unreachable", extra={"error_type": type(exc).__name__, "error": str(exc)})
            raise HTTPException(502, detail="orders service unavailable")
        if resp.status_code != 201:
            raise HTTPException(502, detail=f"orders service returned {resp.status_code}")
        return resp.json()

    @app.get("/api/orders")
    async def list_orders(limit: int = Query(20, ge=1, le=200)):
        try:
            await pool_fault.before_outbound_call()
            resp = await client.get("/orders", params={"limit": limit})
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            log.error("orders_unreachable", extra={"error_type": type(exc).__name__, "error": str(exc)})
            raise HTTPException(502, detail="orders service unavailable")
        return resp.json()

    return app


app = create_app(install_fault_signal=True)
