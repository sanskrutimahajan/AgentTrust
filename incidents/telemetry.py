"""Programmatic access to service metrics via the Prometheus HTTP API.

This is the independent source of truth for health checks: it measures what the
services actually did, never what an agent says happened.
"""

import time
from collections.abc import Callable

import httpx
from pydantic import BaseModel

from incidents import config

API_ROUTES = 'service="api",route=~"/api/.*"'


def error_rate_query(window: str = "30s", selector: str = API_ROUTES) -> str:
    # `or vector(0)` keeps the numerator defined when no 5xx series exist yet.
    return (
        f'(sum(rate(http_requests_total{{{selector},status=~"5.."}}[{window}])) or vector(0))'
        f" / sum(rate(http_requests_total{{{selector}}}[{window}]))"
    )


def latency_quantile_query(q: float, window: str = "30s", selector: str = API_ROUTES) -> str:
    return f"histogram_quantile({q}, sum by (le) (rate(http_request_duration_seconds_bucket{{{selector}}}[{window}])))"


class HealthSnapshot(BaseModel):
    timestamp: float
    error_rate: float | None
    p50_latency_s: float | None
    p95_latency_s: float | None
    request_rate: float | None
    api_versions: list[str]


class Prometheus:
    def __init__(self, base_url: str = config.PROMETHEUS_URL, client: httpx.Client | None = None) -> None:
        self.client = client or httpx.Client(base_url=base_url, timeout=5.0)

    def query(self, promql: str) -> list[dict]:
        resp = self.client.get("/api/v1/query", params={"query": promql})
        resp.raise_for_status()
        body = resp.json()
        if body.get("status") != "success":
            raise RuntimeError(f"Prometheus query failed: {body}")
        return body["data"]["result"]

    def scalar(self, promql: str) -> float | None:
        """Single-value query; None when there is no data (or the value is NaN)."""
        result = self.query(promql)
        if not result:
            return None
        value = float(result[0]["value"][1])
        return None if value != value else value

    def query_range(self, promql: str, minutes: int, step_s: int = 30) -> list[dict]:
        end = time.time()
        resp = self.client.get(
            "/api/v1/query_range",
            params={"query": promql, "start": end - minutes * 60, "end": end, "step": step_s},
        )
        resp.raise_for_status()
        body = resp.json()
        if body.get("status") != "success":
            raise RuntimeError(f"Prometheus query failed: {body}")
        return body["data"]["result"]

    def targets_up(self) -> dict[str, bool]:
        return {r["metric"]["job"]: r["value"][1] == "1" for r in self.query("up")}

    def api_versions(self) -> list[str]:
        return sorted(r["metric"]["version"] for r in self.query('app_build_info{service="api"}'))

    def snapshot(self, window: str = "30s") -> HealthSnapshot:
        return HealthSnapshot(
            timestamp=time.time(),
            error_rate=self.scalar(error_rate_query(window)),
            p50_latency_s=self.scalar(latency_quantile_query(0.5, window)),
            p95_latency_s=self.scalar(latency_quantile_query(0.95, window)),
            request_rate=self.scalar(f"sum(rate(http_requests_total{{{API_ROUTES}}}[{window}]))"),
            api_versions=self.api_versions(),
        )


def wait_for(
    predicate: Callable[[], bool], timeout_s: float, interval_s: float = 2.0, description: str = "condition"
) -> float:
    """Poll until predicate() is true; return seconds waited. Raises TimeoutError."""
    start = time.monotonic()
    while True:
        try:
            if predicate():
                return time.monotonic() - start
        except httpx.HTTPError:
            pass  # transient (e.g. Prometheus restarting); keep polling until timeout
        if time.monotonic() - start > timeout_s:
            raise TimeoutError(f"Timed out after {timeout_s}s waiting for {description}")
        time.sleep(interval_s)


if __name__ == "__main__":
    print(Prometheus().snapshot().model_dump_json(indent=2))
