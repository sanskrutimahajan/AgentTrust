"""Prometheus metrics and request instrumentation shared by all services."""

import logging
import time
import uuid

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

HTTP_REQUESTS = Counter(
    "http_requests_total",
    "HTTP requests handled, by route template and status code.",
    ["service", "method", "route", "status"],
)
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency by route template.",
    ["service", "method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.75, 1.0, 2.5, 5.0),
)
BUILD_INFO = Gauge(
    "app_build_info",
    "Constant 1, labelled with the running service version.",
    ["service", "version"],
)


def _route_template(request: Request) -> str:
    # Use the matched route template (e.g. /api/orders/{order_id}) to keep label cardinality bounded.
    route = request.scope.get("route")
    return getattr(route, "path", "unmatched")


def instrument(app: FastAPI, service: str, version: str) -> None:
    """Attach request metrics, JSON request logs, and a /metrics endpoint."""
    BUILD_INFO.labels(service=service, version=version).set(1)
    log = logging.getLogger(service)

    @app.middleware("http")
    async def _observe(request: Request, call_next):
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        start = time.perf_counter()
        status = 500
        try:
            try:
                response = await call_next(request)
            except Exception as exc:
                # Log unhandled errors as structured JSON (with traceback) and answer 500 ourselves.
                log.error(
                    "unhandled_exception",
                    exc_info=True,
                    extra={"request_id": request_id, "route": _route_template(request), "error_type": type(exc).__name__},
                )
                response = JSONResponse({"detail": "internal server error", "request_id": request_id}, status_code=500)
            status = response.status_code
            response.headers["x-request-id"] = request_id
            return response
        finally:
            elapsed = time.perf_counter() - start
            route = _route_template(request)
            if route != "/metrics":
                HTTP_REQUESTS.labels(service, request.method, route, str(status)).inc()
                HTTP_LATENCY.labels(service, request.method, route).observe(elapsed)
                log.info(
                    "http_request",
                    extra={
                        "request_id": request_id,
                        "method": request.method,
                        "route": route,
                        "status": status,
                        "duration_ms": round(elapsed * 1000, 2),
                    },
                )

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
