"""Run an investigation and persist a complete, reproducible record of it."""

import hashlib
import subprocess
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel

from agent.config import AgentConfig
from agent.graph import PROMPTS_DIR, build_graph, recursion_limit
from agent.llm import ChatModel
from agent.tools.registry import ToolRegistry
from alerting.evaluator import Incident
from incidents.config import REPO_ROOT, STATE_DIR

INVESTIGATIONS_DIR = STATE_DIR / "investigations"


class InvestigationRecord(BaseModel):
    run_id: str  # unique per investigation; one incident may be investigated more than once
    incident: dict
    status: str
    terminal_reason: str | None
    decision: dict | None
    validation: dict | None
    assessments: list[dict]
    tool_results: list[dict]
    trace: list[dict]
    messages: list[dict]
    llm_usage: dict
    cycles: int
    started_at: datetime
    duration_s: float
    model_id: str
    config: dict
    prompt_sha256: dict[str, str]
    tools: list[str]
    git_commit: str | None


def _prompt_hashes() -> dict[str, str]:
    return {p.stem: hashlib.sha256(p.read_bytes()).hexdigest()[:16] for p in sorted(PROMPTS_DIR.glob("*.md"))}


def _git_commit() -> str | None:
    proc = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "--short", "HEAD"],
                          capture_output=True, text=True, check=False)
    return proc.stdout.strip() or None


def investigate(
    incident: Incident, llm: ChatModel, tools: ToolRegistry, cfg: AgentConfig, save_dir: Path | None = INVESTIGATIONS_DIR
) -> InvestigationRecord:
    started_at, t0 = datetime.now(UTC), time.monotonic()
    initial = {
        "incident": incident.model_dump(mode="json"), "messages": [], "cycle": 1, "tool_calls_this_cycle": 0,
        "pending_tool_calls": [], "tool_results": [], "assessments": [], "decision": None, "validation": None,
        "status": None, "terminal_reason": None, "trace": [], "started_at": t0,
        "llm_usage": {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0},
    }
    graph = build_graph(llm, tools, cfg)
    final = graph.invoke(initial, {"recursion_limit": recursion_limit(cfg)})
    record = InvestigationRecord(
        run_id=f"RUN-{uuid.uuid4().hex[:12]}",
        incident=final["incident"],
        status=final["status"] or "failed",
        terminal_reason=final["terminal_reason"] or "graph ended without a terminal status",
        decision=final["decision"],
        validation=final["validation"],
        assessments=final["assessments"],
        tool_results=final["tool_results"],
        trace=final["trace"],
        messages=final["messages"],
        llm_usage=final["llm_usage"],
        cycles=final["cycle"],
        started_at=started_at,
        duration_s=round(time.monotonic() - t0, 2),
        model_id=llm.model_id,
        config=cfg.model_dump(),
        prompt_sha256=_prompt_hashes(),
        tools=tools.names,
        git_commit=_git_commit(),
    )
    if save_dir is not None:
        path = record_path(record.incident["incident_id"], record.run_id, save_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(record.model_dump_json(indent=2))
    return record


def record_path(incident_id: str, run_id: str, base: Path = INVESTIGATIONS_DIR) -> Path:
    return base / incident_id / f"{run_id}.json"
