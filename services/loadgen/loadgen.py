"""Fixed-rate, fixed-mix traffic generator so service metrics are never empty.

The request sequence is a deterministic cycle; the cycle restarts when the container
restarts (the reset procedure restarts it). Client-observed outcomes are exported as
metrics, which captures failures the api itself cannot report (e.g. container down).
"""

import json
import os
import sys
import time
from datetime import UTC, datetime
from itertools import cycle

import httpx
from prometheus_client import Counter, Histogram, start_http_server

TARGET = os.environ.get("TARGET_URL", "http://api:8000")
RPS = float(os.environ.get("LOADGEN_RPS", "5"))

SKUS = ["widget", "gadget", "gizmo", "doohickey"]
# 60% order creation, 20% order listing, 20% status checks.
MIX = [("POST", "/api/orders"), ("POST", "/api/orders"), ("GET", "/api/orders"),
       ("POST", "/api/orders"), ("GET", "/api/status")]

REQUESTS = Counter("loadgen_requests_total", "Requests sent by the load generator.", ["method", "path", "outcome"])
LATENCY = Histogram("loadgen_request_duration_seconds", "Client-observed latency.", ["method", "path"])


def log(event: str, **fields) -> None:
    print(json.dumps({"ts": datetime.now(UTC).isoformat(), "service": "loadgen", "event": event, **fields}),
          file=sys.stdout, flush=True)


def main() -> None:
    start_http_server(9100)
    log("loadgen_started", target=TARGET, rps=RPS)
    interval = 1.0 / RPS
    with httpx.Client(base_url=TARGET, timeout=5.0) as client:
        next_at = time.monotonic()
        for i, (method, path) in enumerate(cycle(MIX)):
            body = {"sku": SKUS[i % len(SKUS)], "quantity": 1 + i % 3} if method == "POST" else None
            started = time.monotonic()
            try:
                resp = client.request(method, path, json=body)
                outcome = "ok" if resp.status_code < 500 else "server_error"
            except httpx.HTTPError as exc:
                outcome = "connection_error"
                log("request_failed", method=method, path=path, error=type(exc).__name__)
            LATENCY.labels(method, path).observe(time.monotonic() - started)
            REQUESTS.labels(method, path, outcome).inc()
            # Fixed schedule (not "sleep after each request") so slow responses don't lower the rate.
            next_at += interval
            time.sleep(max(0.0, next_at - time.monotonic()))
            if time.monotonic() - next_at > 5:
                next_at = time.monotonic()  # don't burst to catch up after long stalls


if __name__ == "__main__":
    main()
