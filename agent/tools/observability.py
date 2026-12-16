"""Read-only observability tools available to the investigation agent.

Each tool takes a validated Pydantic argument model and returns JSON-serialisable data.
Log content is operational data from the systems under investigation and is treated as
untrusted: it is filtered, truncated, and labelled before it reaches the model.
"""

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from agent.tools import docker_readonly
from alerting.evaluator import SERVICE_SELECTORS, load_incident
from incidents import config
from incidents.deploy_history import read_history
from incidents.telemetry import Prometheus, error_rate_query, latency_quantile_query

MAX_LINE_CHARS = 400


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- get_incident_context -------------------------------------------------------------------

class IncidentContextArgs(_Args):
    incident_id: str = Field(pattern=r"^INC-[0-9A-Za-z-]{1,40}$")


def get_incident_context(args: IncidentContextArgs) -> dict:
    incident = load_incident(args.incident_id)
    if incident is None:
        return {"error": f"incident {args.incident_id} not found"}
    return incident.model_dump(mode="json")


# --- get_service_health ---------------------------------------------------------------------

class ServiceHealthArgs(_Args):
    service: Literal["api", "orders", "postgres", "all"] = "all"


def get_service_health(args: ServiceHealthArgs, prom: Prometheus | None = None) -> dict:
    prom = prom or Prometheus()
    containers = docker_readonly.container_states()
    scrape_up = prom.targets_up()
    services = docker_readonly.OBSERVABLE_SERVICES if args.service == "all" else (args.service,)
    result = {}
    for svc in services:
        entry = {"container": containers.get(svc, {"state": "missing"})}
        if svc in scrape_up:
            entry["metrics_target_up"] = scrape_up[svc]
        result[svc] = entry
    if "api" in services:
        try:
            with httpx.Client(base_url=config.API_URL, timeout=3) as c:
                ready = c.get("/ready")
                result["api"]["ready_endpoint"] = {"status_code": ready.status_code, "body": ready.json()}
                result["api"]["status_endpoint"] = c.get("/api/status").json()
        except (httpx.HTTPError, ValueError) as exc:
            result["api"]["ready_endpoint"] = {"error": type(exc).__name__}
    return result


# --- query_service_metrics ------------------------------------------------------------------

MetricName = Literal[
    "error_rate", "request_rate", "p50_latency_seconds", "p95_latency_seconds",
    "requests_by_route_and_status", "memory_rss_bytes", "cpu_usage_cores",
    "db_pool_connections_in_use", "db_pool_requests_waiting",
]


class MetricsArgs(_Args):
    service: Literal["api", "orders"]
    metric: MetricName
    lookback_minutes: int = Field(default=15, ge=1, le=60)


def _metric_query(service: str, metric: str) -> str:
    sel = SERVICE_SELECTORS[service]
    return {
        "error_rate": error_rate_query("1m", sel),
        "request_rate": f"sum(rate(http_requests_total{{{sel}}}[1m]))",
        "p50_latency_seconds": latency_quantile_query(0.5, "1m", sel),
        "p95_latency_seconds": latency_quantile_query(0.95, "1m", sel),
        "requests_by_route_and_status": f"sum by (method, route, status) (rate(http_requests_total{{{sel}}}[1m]))",
        "memory_rss_bytes": f'process_resident_memory_bytes{{job="{service}"}}',
        "cpu_usage_cores": f'rate(process_cpu_seconds_total{{job="{service}"}}[1m])',
        "db_pool_connections_in_use": f'db_pool_connections_in_use{{service="{service}"}}',
        "db_pool_requests_waiting": f'db_pool_requests_waiting{{service="{service}"}}',
    }[metric]


def _round(v: str) -> float | None:
    f = float(v)
    return None if f != f else round(f, 4)


def query_service_metrics(args: MetricsArgs, prom: Prometheus | None = None) -> dict:
    prom = prom or Prometheus()
    if args.metric.startswith("db_pool") and args.service != "orders":
        return {"error": "db_pool metrics are only exported by the orders service"}
    promql = _metric_query(args.service, args.metric)
    if args.metric == "requests_by_route_and_status":
        rows = [{**r["metric"], "requests_per_s": _round(r["value"][1])} for r in prom.query(promql)]
        return {"service": args.service, "metric": args.metric, "current": rows}
    step = max(30, args.lookback_minutes * 60 // 20)  # at most ~20 points per series
    series = prom.query_range(promql, args.lookback_minutes, step)
    if not series:
        return {"service": args.service, "metric": args.metric, "points": [], "note": "no data"}
    points = [
        {"t": datetime.fromtimestamp(float(t), UTC).strftime("%H:%M:%S"), "v": _round(v)}
        for t, v in series[0]["values"]
    ]
    return {
        "service": args.service,
        "metric": args.metric,
        "step_seconds": step,
        "current": points[-1]["v"],
        "points": points,
    }


# --- fetch_service_logs ---------------------------------------------------------------------

class LogsArgs(_Args):
    service: Literal["api", "orders", "postgres"]
    since_minutes: int = Field(default=10, ge=1, le=60)
    level: Literal["any", "error", "warning", "info"] = "any"
    contains: str = Field(default="", max_length=64)
    include_request_logs: bool = False
    limit: int = Field(default=10, ge=1, le=50)


def _truncate(entry: dict) -> dict:
    out = {}
    for k, v in entry.items():
        if v is None or isinstance(v, (int, float, bool)):
            out[k] = v
            continue
        text = v if isinstance(v, str) else json.dumps(v, default=str)
        if len(text) > MAX_LINE_CHARS:
            # Keep the end of tracebacks, where the actual error is.
            text = "..." + text[-MAX_LINE_CHARS:] if k == "exception" else text[:MAX_LINE_CHARS] + "..."
        out[k] = text
    return out


def parse_log_lines(raw: str) -> list[dict]:
    entries = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
            if not isinstance(entry, dict):
                raise ValueError
        except ValueError:
            entry = {"level": "unknown", "event": "unstructured", "raw": line}
        entries.append(entry)
    return entries


_VOLATILE_FIELDS = ("ts", "request_id", "duration_ms")


def filter_logs(entries: list[dict], args: LogsArgs) -> dict:
    summary = Counter((e.get("level", "unknown"), e.get("event", "unknown")) for e in entries)
    selected = [
        e for e in entries
        if (args.include_request_logs or e.get("event") != "http_request")
        and (args.level == "any" or e.get("level") == args.level)
        and (not args.contains or args.contains.lower() in json.dumps(e).lower())
    ]
    # Collapse entries that are identical apart from timestamps/request ids, keeping order of last occurrence.
    groups: dict[str, dict] = {}
    for e in selected:
        key = json.dumps({k: v for k, v in e.items() if k not in _VOLATILE_FIELDS}, sort_keys=True, default=str)
        g = groups.pop(key, None) or {"entry": e, "occurrences": 0, "first_ts": e.get("ts")}
        g["occurrences"] += 1
        g["last_ts"] = e.get("ts")
        groups[key] = g
    lines = []
    for g in list(groups.values())[-args.limit:]:
        line = _truncate({k: v for k, v in g["entry"].items() if k not in _VOLATILE_FIELDS})
        if g["occurrences"] > 1:
            line.update(occurrences=g["occurrences"], first_ts=g["first_ts"], last_ts=g["last_ts"])
        else:
            line["ts"] = g["entry"].get("ts")
        lines.append(line)
    return {
        "service": args.service,
        "window_minutes": args.since_minutes,
        "total_lines": len(entries),
        "counts_by_level_and_event": [
            {"level": lvl, "event": evt, "count": n} for (lvl, evt), n in summary.most_common(10)
        ],
        "matching_lines": len(selected),
        "distinct_matching_lines": len(groups),
        "lines": lines,
    }


def fetch_service_logs(args: LogsArgs) -> dict:
    proc = docker_readonly.run(docker_readonly.logs_argv(args.service, args.since_minutes))
    if proc.returncode != 0:
        return {"error": f"log retrieval failed: {proc.stderr.strip()[-200:]}"}
    return filter_logs(parse_log_lines(proc.stdout + proc.stderr), args)


# --- get_deployment_history -----------------------------------------------------------------

class DeploymentHistoryArgs(_Args):
    service: Literal["api", "orders", "all"] = "all"
    limit: int = Field(default=10, ge=1, le=20)


def get_deployment_history(args: DeploymentHistoryArgs) -> dict:
    events = [e for e in read_history() if args.service == "all" or e.service == args.service]
    now = datetime.now(UTC)
    return {
        "now": now.isoformat(timespec="seconds"),
        "events": [
            {
                **e.model_dump(mode="json", exclude={"event_id"}),
                "minutes_ago": round((now - e.timestamp) / timedelta(minutes=1), 1),
            }
            for e in events[-args.limit:]
        ],
    }


# --- inspect_database_health ----------------------------------------------------------------

class DatabaseHealthArgs(_Args):
    pass


def inspect_database_health(args: DatabaseHealthArgs, prom: Prometheus | None = None) -> dict:
    prom = prom or Prometheus()
    ready = docker_readonly.run(docker_readonly.pg_isready_argv())
    activity = docker_readonly.run(docker_readonly.pg_activity_argv())
    connections = {}
    for line in activity.stdout.splitlines():
        if "," in line:
            state, count = line.rsplit(",", 1)
            connections[state or "unknown"] = int(count)
    blockers = []
    for line in docker_readonly.run(docker_readonly.pg_blockers_argv()).stdout.splitlines():
        parts = line.rsplit(",", 3)
        if len(parts) == 4 and parts[2].lstrip("-").isdigit() and parts[3].isdigit():
            blockers.append({"application_name": parts[0][:64], "state": parts[1][:32],
                             "transaction_age_s": int(parts[2]), "sessions_blocked": int(parts[3])})
    return {
        "container": docker_readonly.container_states().get("postgres"),
        "pg_isready": {"exit_code": ready.returncode, "output": ready.stdout.strip()[:200]},
        "connections_by_state": connections,
        "blocking_sessions": blockers,
        "orders_pool": {
            "in_use": prom.scalar('db_pool_connections_in_use{service="orders"}'),
            "max": prom.scalar('db_pool_connections_max{service="orders"}'),
            "waiting": prom.scalar('db_pool_requests_waiting{service="orders"}'),
        },
    }
