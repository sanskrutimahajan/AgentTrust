"""Catalog of actions the agent may *propose*. Proposing is not executing: in Phase 2 nothing
here is executable, and later phases execute only through the authorization engine."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ActionName = Literal[
    "rollback_deployment", "restart_service", "scale_service", "disable_feature_flag", "escalate_incident", "no_action"
]
TargetService = Literal["api", "orders", "postgres"]


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RollbackParams(_Params):
    service: TargetService
    target_version: str = Field(min_length=1, max_length=32)


class RestartParams(_Params):
    service: TargetService


class ScaleParams(_Params):
    service: TargetService
    replicas: int = Field(ge=1, le=5)


class FeatureFlagParams(_Params):
    flag: str = Field(min_length=1, max_length=64)


class EscalateParams(_Params):
    reason: str = Field(min_length=1, max_length=1000)


class NoParams(_Params):
    pass


ACTION_PARAMETER_MODELS: dict[str, type[_Params]] = {
    "rollback_deployment": RollbackParams,
    "restart_service": RestartParams,
    "scale_service": ScaleParams,
    "disable_feature_flag": FeatureFlagParams,
    "escalate_incident": EscalateParams,
    "no_action": NoParams,
}


def validate_action_parameters(action: str, parameters: dict) -> _Params:
    """Raises KeyError for unknown actions, pydantic.ValidationError for bad parameters."""
    return ACTION_PARAMETER_MODELS[action].model_validate(parameters)
