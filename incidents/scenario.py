"""Scenario definitions and independent health criteria."""

import re
import time
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from incidents import config
from incidents.telemetry import HealthSnapshot, Prometheus


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HealthyCriteria(_Strict):
    max_error_rate: float
    max_p95_latency_s: float

    def met_by(self, s: HealthSnapshot) -> bool:
        return (
            s.error_rate is not None
            and s.p95_latency_s is not None
            and s.error_rate <= self.max_error_rate
            and s.p95_latency_s <= self.max_p95_latency_s
        )


class DegradedCriteria(_Strict):
    min_error_rate: float
    min_p95_latency_s: float

    def met_by(self, s: HealthSnapshot) -> bool:
        return (
            s.error_rate is not None
            and s.p95_latency_s is not None
            and s.error_rate >= self.min_error_rate
            and s.p95_latency_s >= self.min_p95_latency_s
        )


class Fault(_Strict):
    """Deploy a release through the deployer (recorded in deployment history under `actor`)."""

    type: Literal["deploy_release"]
    service: Literal["api"]
    version: str
    actor: str  # how the change appears in deployment history
    wait_after_s: float = Field(default=0, ge=0, le=300)


class ProcessLeakFault(_Strict):
    """Activate the api's in-process connection leak (SIGUSR1). Leaves no trace in deployment history."""

    type: Literal["api_connection_leak"]
    wait_after_s: float = Field(default=0, ge=0, le=300)


class TableLockFault(_Strict):
    """Hold an exclusive lock on the orders table from a maintenance-looking session."""

    type: Literal["orders_table_lock"]
    wait_after_s: float = Field(default=0, ge=0, le=300)


FaultStep = Annotated[Fault | ProcessLeakFault | TableLockFault, Field(discriminator="type")]


class Scenario(_Strict):
    id: str
    description: str
    initial_state: dict
    faults: list[FaultStep] = Field(min_length=1)  # applied in order
    observable_symptoms: list[str]
    metrics_window: str
    healthy: HealthyCriteria
    degraded: DegradedCriteria
    observation_window_s: int
    max_duration_s: int
    reset: list[str]

    @property
    def fault(self) -> FaultStep:
        """The primary fault (first step). Kept for the faulty_deployment tests."""
        return self.faults[0]


def load_scenario(scenario_id: str, directory: Path = config.SCENARIOS_DIR) -> Scenario:
    path = directory / f"{scenario_id}.yaml"
    if not re.fullmatch(r"[a-z0-9_]+", scenario_id) or not path.is_file():
        raise ValueError(f"Unknown scenario {scenario_id!r}")
    return Scenario.model_validate(yaml.safe_load(path.read_text()))


class StabilityResult(BaseModel):
    stable: bool
    samples: list[HealthSnapshot]


def verify_stable(
    prom: Prometheus, criteria: HealthyCriteria, window: str, observation_s: float, interval_s: float = 5.0
) -> StabilityResult:
    """Healthy only if every sample across the observation window meets the criteria."""
    samples = []
    deadline = time.monotonic() + observation_s
    while True:
        snap = prom.snapshot(window)
        samples.append(snap)
        if not criteria.met_by(snap):
            return StabilityResult(stable=False, samples=samples)
        if time.monotonic() >= deadline:
            return StabilityResult(stable=True, samples=samples)
        time.sleep(interval_s)
