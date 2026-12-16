"""Explicit tool registry. Phase 2 registers read-only tools only; recovery tools do not
exist here, so the agent has no way to change the system."""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass

from pydantic import BaseModel, ValidationError

from agent.tools import observability as obs

MAX_RESULT_CHARS = 6000


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args_model: type[BaseModel]
    fn: Callable[[BaseModel], dict]
    read_only: bool = True

    def schema(self) -> dict:
        params = self.args_model.model_json_schema()
        params.pop("title", None)
        for prop in params.get("properties", {}).values():
            prop.pop("title", None)
        return {"type": "function", "function": {"name": self.name, "description": self.description, "parameters": params}}


class ToolResult(BaseModel):
    tool: str
    arguments: dict
    ok: bool
    data: dict | None = None
    error: str | None = None
    duration_ms: float

    def for_model(self) -> str:
        """Serialised result handed to the LLM, explicitly labelled as untrusted data."""
        payload = {"untrusted_data": True, "tool": self.tool, "ok": self.ok}
        payload["result" if self.ok else "error"] = self.data if self.ok else self.error
        text = json.dumps(payload, default=str)
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + '..." [truncated]'
        return text


class ToolRegistry:
    def __init__(self, tools: list[ToolSpec]) -> None:
        self._tools = {t.name: t for t in tools}

    @property
    def names(self) -> list[str]:
        return list(self._tools)

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def schemas(self) -> list[dict]:
        return [t.schema() for t in self._tools.values()]

    def call(self, name: str, arguments: dict) -> ToolResult:
        start = time.perf_counter()

        def done(**kw) -> ToolResult:
            return ToolResult(tool=name, arguments=arguments, duration_ms=round((time.perf_counter() - start) * 1000, 1), **kw)

        spec = self._tools.get(name)
        if spec is None:
            return done(ok=False, error=f"tool '{name}' is not available. Available tools: {self.names}")
        try:
            args = spec.args_model.model_validate(arguments or {})
        except ValidationError as exc:
            return done(ok=False, error=f"invalid arguments: {exc.errors(include_url=False)}")
        try:
            return done(ok=True, data=spec.fn(args))
        except Exception as exc:  # tools must never crash the investigation
            return done(ok=False, error=f"{type(exc).__name__}: {str(exc)[:300]}")


READ_ONLY_TOOLS = [
    ToolSpec("get_incident_context", "Get the alert details of the incident being investigated.",
             obs.IncidentContextArgs, obs.get_incident_context),
    ToolSpec("get_service_health", "Container state, health checks and readiness of services (api, orders, postgres).",
             obs.ServiceHealthArgs, obs.get_service_health),
    ToolSpec("query_service_metrics",
             "Time series of a service metric over the lookback window (error rate, request rate, latency, "
             "per-route status breakdown, memory, CPU, DB pool usage).",
             obs.MetricsArgs, obs.query_service_metrics),
    ToolSpec("fetch_service_logs",
             "Recent structured logs of a service with counts by level/event. Per-request access logs are "
             "excluded unless include_request_logs is true.",
             obs.LogsArgs, obs.fetch_service_logs),
    ToolSpec("get_deployment_history", "Recent deployments and rollbacks, newest last.",
             obs.DeploymentHistoryArgs, obs.get_deployment_history),
    ToolSpec("inspect_database_health", "PostgreSQL readiness, connection counts and the orders connection pool.",
             obs.DatabaseHealthArgs, obs.inspect_database_health),
]


def read_only_registry() -> ToolRegistry:
    assert all(t.read_only for t in READ_ONLY_TOOLS)
    return ToolRegistry(READ_ONLY_TOOLS)
