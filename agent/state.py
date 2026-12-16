"""Investigation state carried through the LangGraph workflow."""

from typing import Literal, TypedDict

# Phase 2 terminal states. The agent is read-only, so a run ends with a recorded proposal,
# never an execution. Execution states (EXECUTE_ACTION, VERIFY_RECOVERY, ...) arrive in Phase 3.
TerminalStatus = Literal["proposed", "escalated", "invalid_proposal", "failed"]


class TraceEvent(TypedDict, total=False):
    t_s: float  # seconds since the investigation started
    node: str
    kind: str  # llm_call | tool_call | validation | transition | limit | error
    detail: dict


class InvestigationState(TypedDict, total=False):
    incident: dict
    messages: list[dict]
    cycle: int
    tool_calls_this_cycle: int
    pending_tool_calls: list[dict]
    tool_results: list[dict]
    assessments: list[dict]
    decision: dict | None
    validation: dict | None
    status: TerminalStatus | None
    terminal_reason: str | None
    trace: list[TraceEvent]
    started_at: float  # time.monotonic() at start
    llm_usage: dict
