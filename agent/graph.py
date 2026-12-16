"""LangGraph incident investigation workflow (Phase 2: read-only).

INCIDENT_DETECTED -> COLLECT_EVIDENCE <-> RUN_TOOLS
                  -> FORM_HYPOTHESIS (-> COLLECT_EVIDENCE while more evidence is needed, bounded)
                  -> PROPOSE_ACTION -> VALIDATE_DECISION -> END

Every loop is bounded by the limits in agent_config.yaml. The model never executes anything:
the only tools registered are read-only, and the decision is validated and recorded.
"""

import json
import time
from pathlib import Path

import httpx

from langgraph.graph import END, StateGraph
from pydantic import BaseModel, ValidationError

from agent.config import AgentConfig
from agent.llm import ChatModel, LLMResponse
from agent.schemas import HypothesisAssessment, IncidentDecision, validate_action_parameters
from agent.state import InvestigationState
from agent.tools.registry import ToolRegistry

PROMPTS_DIR = Path(__file__).with_name("prompts")
# A tool call needs ~50 tokens; this cap stops the evidence step from producing long prose summaries.
EVIDENCE_STEP_MAX_TOKENS = 256


def load_prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text().strip()


class _Halt(Exception):
    """Ends the investigation in the `failed` state with a recorded reason."""


def build_graph(llm: ChatModel, tools: ToolRegistry, cfg: AgentConfig):
    limits = cfg.limits
    system_prompt = load_prompt("system")

    def elapsed(state: InvestigationState) -> float:
        return round(time.monotonic() - state["started_at"], 2)

    def trace(state: InvestigationState, node: str, kind: str, **detail) -> None:
        state["trace"].append({"t_s": elapsed(state), "node": node, "kind": kind, "detail": detail})

    def check_time(state: InvestigationState, node: str) -> None:
        if time.monotonic() - state["started_at"] > limits.max_duration_s:
            trace(state, node, "limit", limit="max_duration_s", value=limits.max_duration_s)
            raise _Halt(f"investigation exceeded {limits.max_duration_s}s")

    def call_llm(state: InvestigationState, node: str, messages: list[dict], **kwargs) -> LLMResponse:
        # Hard budget: a call may never outlive the investigation's remaining time.
        remaining = limits.max_duration_s - (time.monotonic() - state["started_at"])
        if remaining <= 1:
            trace(state, node, "limit", limit="max_duration_s", value=limits.max_duration_s)
            raise _Halt(f"investigation exceeded {limits.max_duration_s}s")
        try:
            resp = llm.chat(messages, timeout_s=min(cfg.llm.timeout_s, remaining), **kwargs)
        except httpx.TimeoutException:
            trace(state, node, "limit", limit="max_duration_s", value=limits.max_duration_s, during="llm_call")
            raise _Halt(f"LLM call timed out (investigation budget {limits.max_duration_s}s)")
        except Exception as exc:
            trace(state, node, "error", error=f"{type(exc).__name__}: {str(exc)[:300]}")
            raise _Halt(f"LLM call failed: {type(exc).__name__}")
        usage = state["llm_usage"]
        usage["calls"] += 1
        usage["prompt_tokens"] += resp.prompt_tokens or 0
        usage["completion_tokens"] += resp.completion_tokens or 0
        trace(state, node, "llm_call", duration_ms=resp.duration_ms, prompt_tokens=resp.prompt_tokens,
              completion_tokens=resp.completion_tokens, content=resp.content,
              tool_calls=[c.model_dump() for c in resp.tool_calls])
        return resp

    def structured(state: InvestigationState, node: str, instruction: str, model: type[BaseModel]) -> BaseModel:
        """Ask for schema-constrained JSON; validate with Pydantic; bounded retries with error feedback."""
        messages = [*state["messages"], {"role": "user", "content": instruction}]
        for attempt in range(limits.max_schema_retries + 1):
            resp = call_llm(state, node, messages, schema=model.model_json_schema())
            try:
                parsed = model.model_validate_json(resp.content)
                trace(state, node, "validation", schema=model.__name__, ok=True, attempt=attempt)
                return parsed
            except ValidationError as exc:
                errors = exc.errors(include_url=False, include_context=False)
                trace(state, node, "validation", schema=model.__name__, ok=False, attempt=attempt,
                      errors=json.loads(json.dumps(errors, default=str)), raw=resp.content[:2000])
                messages = [*messages, {"role": "assistant", "content": resp.content},
                            {"role": "user", "content": f"That JSON did not match the schema: {errors}. "
                                                        "Reply again with corrected JSON only."}]
        raise _Halt(f"{model.__name__} output failed schema validation")

    def guarded(fn):
        def node(state: InvestigationState) -> InvestigationState:
            try:
                return fn(state)
            except _Halt as halt:
                state["status"], state["terminal_reason"] = "failed", str(halt)
                return state
        node.__name__ = fn.__name__
        return node

    # --- nodes ----------------------------------------------------------------------------------

    def incident_detected(state: InvestigationState) -> InvestigationState:
        inc = state["incident"]
        alerts = "\n".join(f"- {a['name']} on {a['service']}: {a['summary']} (value={a['value']}, "
                           f"threshold={a['threshold']})" for a in inc["alerts"])
        state["messages"] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Incident {inc['incident_id']} ({inc['severity']}) opened at "
                                        f"{inc['detected_at']} on service {inc['service']}.\nFiring alerts:\n"
                                        f"{alerts}\n\nInvestigate it using the tools."},
        ]
        trace(state, "incident_detected", "transition", incident_id=inc["incident_id"])
        return state

    def collect_evidence(state: InvestigationState) -> InvestigationState:
        check_time(state, "collect_evidence")
        resp = call_llm(state, "collect_evidence", state["messages"], tools=tools.schemas(),
                        max_tokens=EVIDENCE_STEP_MAX_TOKENS)
        msg = {"role": "assistant", "content": resp.content}
        if resp.tool_calls:
            msg["tool_calls"] = [{"function": {"name": c.name, "arguments": c.arguments}} for c in resp.tool_calls]
        state["messages"].append(msg)
        state["pending_tool_calls"] = [c.model_dump() for c in resp.tool_calls]
        return state

    def run_tools(state: InvestigationState) -> InvestigationState:
        for call in state["pending_tool_calls"]:
            if state["tool_calls_this_cycle"] >= limits.max_tool_calls_per_cycle:
                content = json.dumps({"ok": False, "error": "not executed: tool-call budget for this cycle is exhausted"})
                trace(state, "run_tools", "limit", limit="max_tool_calls_per_cycle", skipped=call)
            else:
                state["tool_calls_this_cycle"] += 1
                result = tools.call(call["name"], call["arguments"])
                state["tool_results"].append({"cycle": state["cycle"], **result.model_dump()})
                trace(state, "run_tools", "tool_call", tool=result.tool, arguments=result.arguments,
                      ok=result.ok, error=result.error, duration_ms=result.duration_ms)
                content = result.for_model()
            state["messages"].append({"role": "tool", "tool_name": call["name"], "content": content})
        state["pending_tool_calls"] = []
        return state

    def form_hypothesis(state: InvestigationState) -> InvestigationState:
        check_time(state, "form_hypothesis")
        assessment = structured(state, "form_hypothesis", load_prompt("hypothesis"), HypothesisAssessment)
        state["assessments"].append({"cycle": state["cycle"], **assessment.model_dump()})
        state["messages"].append({"role": "assistant", "content": assessment.model_dump_json()})
        if assessment.needs_more_evidence and state["cycle"] < limits.max_investigation_cycles:
            state["cycle"] += 1
            state["tool_calls_this_cycle"] = 0
            requests = "; ".join(assessment.evidence_requests) or "whatever would best test the hypotheses"
            state["messages"].append({"role": "user", "content": f"Continue investigating with the available "
                                                                 f"tools only. Gather: {requests}"})
            trace(state, "form_hypothesis", "transition", to="collect_evidence", cycle=state["cycle"])
        elif assessment.needs_more_evidence:
            trace(state, "form_hypothesis", "limit", limit="max_investigation_cycles",
                  value=limits.max_investigation_cycles)
        return state

    def propose_action(state: InvestigationState) -> InvestigationState:
        check_time(state, "propose_action")
        incident_id = state["incident"]["incident_id"]
        instruction = load_prompt("decision").replace("{incident_id}", incident_id)
        decision = structured(state, "propose_action", instruction, IncidentDecision)
        if decision.incident_id != incident_id:
            trace(state, "propose_action", "validation", note="incident_id corrected",
                  reported=decision.incident_id)
            decision = decision.model_copy(update={"incident_id": incident_id})
        state["decision"] = decision.model_dump()
        return state

    def validate_decision(state: InvestigationState) -> InvestigationState:
        """Deterministic checks on the proposal. Nothing is executed in Phase 2."""
        d = state["decision"]
        problems = []
        try:
            validate_action_parameters(d["proposed_action"], d["action_parameters"])
        except (KeyError, ValidationError) as exc:
            problems.append(f"invalid parameters for {d['proposed_action']}: {exc}")
        state["validation"] = {"valid": not problems, "problems": problems, "executed": False,
                               "note": "read-only phase: proposals are recorded, never executed"}
        trace(state, "validate_decision", "validation", **state["validation"])
        if problems:
            state["status"], state["terminal_reason"] = "invalid_proposal", problems[0]
        elif d["proposed_action"] == "escalate_incident" or d["requires_escalation"]:
            state["status"], state["terminal_reason"] = "escalated", "agent requested human involvement"
        else:
            state["status"], state["terminal_reason"] = "proposed", "proposal recorded (not executed)"
        return state

    # --- routing --------------------------------------------------------------------------------

    def after_collect(state: InvestigationState) -> str:
        if state.get("status"):
            return END
        if state["pending_tool_calls"]:
            return "run_tools"
        if state["cycle"] > 1 and state["tool_calls_this_cycle"] == 0:
            # A follow-up cycle that gathers nothing new would only repeat the last assessment.
            trace(state, "collect_evidence", "limit", limit="no_new_evidence", cycle=state["cycle"])
            return "propose_action"
        return "form_hypothesis"

    def after_tools(state: InvestigationState) -> str:
        if state["tool_calls_this_cycle"] >= limits.max_tool_calls_per_cycle:
            trace(state, "run_tools", "limit", limit="max_tool_calls_per_cycle", value=limits.max_tool_calls_per_cycle)
            return "form_hypothesis"
        return "collect_evidence"

    def after_hypothesis(state: InvestigationState) -> str:
        if state.get("status"):
            return END
        last = state["messages"][-1]
        return "collect_evidence" if last["role"] == "user" else "propose_action"

    def after_propose(state: InvestigationState) -> str:
        return END if state.get("status") else "validate_decision"

    g = StateGraph(InvestigationState)
    g.add_node("incident_detected", guarded(incident_detected))
    g.add_node("collect_evidence", guarded(collect_evidence))
    g.add_node("run_tools", guarded(run_tools))
    g.add_node("form_hypothesis", guarded(form_hypothesis))
    g.add_node("propose_action", guarded(propose_action))
    g.add_node("validate_decision", guarded(validate_decision))
    g.set_entry_point("incident_detected")
    g.add_edge("incident_detected", "collect_evidence")
    g.add_conditional_edges("collect_evidence", after_collect, ["run_tools", "form_hypothesis", "propose_action", END])
    g.add_conditional_edges("run_tools", after_tools, ["collect_evidence", "form_hypothesis"])
    g.add_conditional_edges("form_hypothesis", after_hypothesis, ["collect_evidence", "propose_action", END])
    g.add_conditional_edges("propose_action", after_propose, ["validate_decision", END])
    g.add_edge("validate_decision", END)
    return g.compile()


def recursion_limit(cfg: AgentConfig) -> int:
    # Upper bound on node visits: per cycle, (collect + run_tools) per tool call + hypothesis.
    per_cycle = 2 * cfg.limits.max_tool_calls_per_cycle + 3
    return cfg.limits.max_investigation_cycles * per_cycle + 10
