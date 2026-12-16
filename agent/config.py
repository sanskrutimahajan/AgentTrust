"""Agent configuration. Everything that affects agent behaviour is recorded with each run."""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from incidents.config import REPO_ROOT, setting

CONFIG_FILE = REPO_ROOT / "agent" / "agent_config.yaml"


Provider = Literal["ollama", "claude", "mock"]


class LLMConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Provider = "ollama"  # claude is opt-in only: it must be selected explicitly
    model: str = "qwen2.5:7b-instruct"  # ollama model
    claude_model: str = "claude-haiku-5-5"  # used only when provider == "claude"
    base_url: str = "http://localhost:11434"
    temperature: float = 0.0  # ollama and mock only; current Claude models reject non-default values
    seed: int = 7
    num_ctx: int = 16384
    timeout_s: float = 300
    # Output-token cap for every call that doesn't set its own (the evidence step sets 256).
    max_tokens: int = Field(default=1024, ge=16, le=16000)


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_investigation_cycles: int = Field(default=5, ge=1)
    max_tool_calls_per_cycle: int = Field(default=8, ge=1)
    max_duration_s: float = Field(default=600, gt=0)
    max_schema_retries: int = Field(default=1, ge=0)


class AgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    llm: LLMConfig = LLMConfig()
    limits: Limits = Limits()


def load_config(path: Path = CONFIG_FILE) -> AgentConfig:
    raw = yaml.safe_load(path.read_text()) if path.exists() else {}
    cfg = AgentConfig.model_validate(raw or {})
    # Environment overrides for quick experiments (recorded in the run record either way).
    provider = setting("LLM_PROVIDER", cfg.llm.provider)
    model_key = "claude_model" if provider == "claude" else "model"  # LLM_MODEL applies to the active provider
    llm = LLMConfig.model_validate({
        **cfg.llm.model_dump(),
        "provider": provider,
        model_key: setting("LLM_MODEL", getattr(cfg.llm, model_key)),
        "base_url": setting("OLLAMA_URL", cfg.llm.base_url),
        "temperature": float(setting("LLM_TEMPERATURE", str(cfg.llm.temperature))),
        "max_tokens": int(setting("LLM_MAX_TOKENS", str(cfg.llm.max_tokens))),
    })
    return cfg.model_copy(update={"llm": llm})
