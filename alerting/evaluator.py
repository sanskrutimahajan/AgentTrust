"""Python alert evaluation: turns Prometheus telemetry into incidents for the agent."""

import argparse
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict

from incidents import config
from incidents.telemetry import Prometheus, error_rate_query, latency_quantile_query

RULES_FILE = Path(__file__).with_name("rules.yaml")
INCIDENTS_DIR = config.STATE_DIR / "incidents"
SEVERITY_ORDER = {"info": 0, "warning": 1, "critical": 2}
SERVICE_SELECTORS = {"api": 'service="api",route=~"/api/.*"', "orders": 'service="orders",route=~"/orders.*"'}


class AlertRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    service: Literal["api", "orders"]
    query: Literal["error_rate", "p95_latency", "up"]
    window: str = "1m"
    op: Literal[">", "<"]
    threshold: float
    severity: Literal["info", "warning", "critical"]
    summary: str

    def promql(self) -> str:
        selector = SERVICE_SELECTORS[self.service]
        if self.query == "error_rate":
            return error_rate_query(self.window, selector)
        if self.query == "p95_latency":
            return latency_quantile_query(0.95, self.window, selector)
        return f'up{{job="{self.service}"}}'

    def fires(self, value: float | None) -> bool:
        if value is None:
            return self.query == "up"  # a missing target is down; missing traffic is not an alert
        return value > self.threshold if self.op == ">" else value < self.threshold


class FiringAlert(BaseModel):
    name: str
    service: str
    severity: str
    value: float | None
    threshold: float
    summary: str


class Incident(BaseModel):
    incident_id: str
    service: str
    severity: str
    detected_at: datetime
    alerts: list[FiringAlert]
    title: str


def load_rules(path: Path = RULES_FILE) -> tuple[list[AlertRule], dict]:
    raw = yaml.safe_load(path.read_text())
    return [AlertRule.model_validate(r) for r in raw["rules"]], raw


def evaluate(prom: Prometheus, rules: list[AlertRule]) -> list[FiringAlert]:
    firing = []
    for rule in rules:
        value = prom.scalar(rule.promql())
        if rule.fires(value):
            firing.append(FiringAlert(name=rule.name, service=rule.service, severity=rule.severity,
                                      value=value, threshold=rule.threshold, summary=rule.summary))
    return firing


def open_incident(alerts: list[FiringAlert], now: datetime | None = None) -> Incident:
    now = now or datetime.now(UTC)
    worst = max(alerts, key=lambda a: SEVERITY_ORDER[a.severity])
    incident = Incident(
        incident_id=f"INC-{now:%Y%m%d-%H%M%S}-{secrets.token_hex(2)}",
        service=worst.service,
        severity=worst.severity,
        detected_at=now,
        alerts=alerts,
        title="; ".join(sorted({a.summary for a in alerts})),
    )
    INCIDENTS_DIR.mkdir(parents=True, exist_ok=True)
    (INCIDENTS_DIR / f"{incident.incident_id}.json").write_text(incident.model_dump_json(indent=2))
    return incident


def load_incident(incident_id: str) -> Incident | None:
    path = INCIDENTS_DIR / f"{incident_id}.json"
    if not path.is_file() or path.parent != INCIDENTS_DIR:
        return None
    return Incident.model_validate_json(path.read_text())


def watch(prom: Prometheus | None = None, timeout_s: float = 300) -> Incident:
    """Poll until alerts fire for `for_evaluations` consecutive evaluations, then open an incident."""
    prom = prom or Prometheus()
    rules, raw = load_rules()
    streak, deadline = 0, time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        firing = evaluate(prom, rules)
        streak = streak + 1 if firing else 0
        if streak >= raw["for_evaluations"]:
            return open_incident(firing)
        time.sleep(raw["evaluation_interval_s"])
    raise TimeoutError(f"No alert fired within {timeout_s}s")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Evaluate alert rules against live telemetry.")
    parser.add_argument("--watch", action="store_true", help="wait until an incident opens")
    args = parser.parse_args()
    if args.watch:
        print(watch().model_dump_json(indent=2))
    else:
        for alert in evaluate(Prometheus(), load_rules()[0]) or ["no alerts firing"]:
            print(alert)
