"""Safety policy: hard limits in code, narrowed by version-controlled YAML. Fails closed."""

import hashlib
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from incidents.config import REPO_ROOT

POLICY_FILE = REPO_ROOT / "policies" / "safety_rules.yaml"

# Hard limits. No configuration and no human approval can extend these.
HARD_ALLOWED_SERVICES = frozenset({"api"})
HARD_ALLOWED_ACTIONS = frozenset({"rollback_deployment", "restart_service", "escalate_incident"})
# Actions that change infrastructure (escalation does not).
STATE_CHANGING_ACTIONS = frozenset({"rollback_deployment", "restart_service"})

# Risk-adaptive mode may run a rollback without approval only if it undoes a deploy at most this old.
# The YAML may shorten the window (fewer automatic actions), never lengthen it.
HARD_MAX_RECENT_DEPLOY_WINDOW_S = 1800

ActionType = Literal["rollback_deployment", "restart_service", "escalate_incident"]


class PolicyError(RuntimeError):
    """The policy could not be loaded or is invalid. Callers must not execute anything."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Limits(_Strict):
    max_actions_per_incident: int = Field(ge=1, le=10)
    max_same_action_retries: int = Field(ge=0, le=3)
    execution_timeout_seconds: float = Field(gt=0, le=600)


class VerificationPolicy(_Strict):
    max_error_rate: float = Field(ge=0, le=1)
    max_p95_latency_s: float = Field(gt=0)
    metrics_window: str = Field(pattern=r"^\d+[smh]$")
    settle_timeout_seconds: float = Field(gt=0)
    observation_window_seconds: float = Field(ge=0)
    sample_interval_seconds: float = Field(gt=0)
    require_stable_observation: bool
    fail_on_missing_telemetry: bool

    @field_validator("fail_on_missing_telemetry")
    @classmethod
    def _must_fail_closed(cls, v: bool) -> bool:
        if not v:
            raise ValueError("missing telemetry must never count as healthy")
        return v


class AutonomyPolicy(_Strict):
    recent_deploy_window_seconds: float = Field(default=HARD_MAX_RECENT_DEPLOY_WINDOW_S, gt=0,
                                                le=HARD_MAX_RECENT_DEPLOY_WINDOW_S)


class SafetyPolicy(_Strict):
    policy_version: str = Field(min_length=1)
    allowed_services: tuple[str, ...] = Field(min_length=1)
    allowed_actions: tuple[ActionType, ...] = Field(min_length=1)
    limits: Limits
    verification: VerificationPolicy
    autonomy: AutonomyPolicy = AutonomyPolicy()
    fingerprint: str = ""  # sha256 of the policy file, recorded with every decision

    @field_validator("allowed_services")
    @classmethod
    def _within_hard_services(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        extra = set(v) - HARD_ALLOWED_SERVICES
        if extra:
            raise ValueError(f"services {sorted(extra)} exceed the hard allowlist {sorted(HARD_ALLOWED_SERVICES)}")
        return v


def load_policy(path: Path = POLICY_FILE) -> SafetyPolicy:
    try:
        raw_bytes = path.read_bytes()
        raw = yaml.safe_load(raw_bytes)
        if not isinstance(raw, dict):
            raise PolicyError("policy file is empty or not a mapping")
        return SafetyPolicy.model_validate({**raw, "fingerprint": hashlib.sha256(raw_bytes).hexdigest()[:16]})
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        raise PolicyError(f"invalid safety policy {path}: {exc}") from exc
