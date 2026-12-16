"""LLM provider adapter. The graph depends only on the `ChatModel` protocol."""

import json
import os
import re
import time
from collections.abc import Callable
from typing import Protocol

import httpx
from pydantic import BaseModel

from agent.config import LLMConfig


class ToolCall(BaseModel):
    name: str
    arguments: dict


class LLMResponse(BaseModel):
    content: str
    tool_calls: list[ToolCall] = []
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    duration_ms: float | None = None


class ChatModel(Protocol):
    model_id: str

    def chat(
        self, messages: list[dict], tools: list[dict] | None = None, schema: dict | None = None,
        max_tokens: int | None = None, timeout_s: float | None = None,
    ) -> LLMResponse:
        """`tools`: function schemas the model may call. `schema`: JSON schema to constrain the reply.
        `max_tokens`: cap on generated tokens. `timeout_s`: hard limit for this call."""
        ...


class OllamaChatModel:
    """Local models served by Ollama (free, no API key). Uses /api/chat with native tool calling
    and JSON-schema constrained output."""

    def __init__(self, cfg: LLMConfig, client: httpx.Client | None = None) -> None:
        self.cfg = cfg
        self.model_id = f"ollama/{cfg.model}"
        self.client = client or httpx.Client(base_url=cfg.base_url, timeout=cfg.timeout_s)

    def chat(
        self, messages: list[dict], tools: list[dict] | None = None, schema: dict | None = None,
        max_tokens: int | None = None, timeout_s: float | None = None,
    ) -> LLMResponse:
        body = {
            "model": self.cfg.model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": self.cfg.temperature, "seed": self.cfg.seed, "num_ctx": self.cfg.num_ctx},
        }
        if tools:
            body["tools"] = tools
        if schema:
            body["format"] = schema
        body["options"]["num_predict"] = max_tokens or self.cfg.max_tokens  # every call is capped
        resp = self.client.post("/api/chat", json=body, timeout=timeout_s or self.cfg.timeout_s)
        resp.raise_for_status()
        data = resp.json()
        msg = data.get("message", {})
        calls = []
        for c in msg.get("tool_calls") or []:
            fn = c.get("function", {})
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {"_unparseable": args}
            calls.append(ToolCall(name=fn.get("name", ""), arguments=args))
        return LLMResponse(
            content=msg.get("content", ""),
            tool_calls=calls,
            prompt_tokens=data.get("prompt_eval_count"),
            completion_tokens=data.get("eval_count"),
            duration_ms=(data.get("total_duration") or 0) / 1e6 or None,
        )


class ScriptedChatModel:
    """Test double that replays predefined responses. Only for unit tests, never for experiments."""

    model_id = "scripted/test"

    def __init__(self, responses: list[LLMResponse | Callable[[list[dict]], LLMResponse]]) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    def chat(
        self, messages: list[dict], tools: list[dict] | None = None, schema: dict | None = None,
        max_tokens: int | None = None, timeout_s: float | None = None,
    ) -> LLMResponse:
        self.calls.append({"messages": list(messages), "tools": tools, "schema": schema, "max_tokens": max_tokens,
                           "timeout_s": timeout_s})
        if not self.responses:
            raise RuntimeError("ScriptedChatModel ran out of responses")
        r = self.responses.pop(0)
        return r(messages) if callable(r) else r


class MockChatModel:
    """Provider "mock": deterministic canned responses for running the pipeline without any model.

    Walks the real read-only tools once (valid tool calls), then returns schema-valid structured
    output. Its "diagnosis" is fixed text marked MOCK, so records carry model_id "mock/canned" and
    must never be read as agent results.
    """

    model_id = "mock/canned"
    TOOL_PLAN = [
        ("get_incident_context", lambda inc: {"incident_id": inc}),
        ("get_service_health", lambda inc: {"service": "all"}),
        ("query_service_metrics", lambda inc: {"service": "api", "metric": "error_rate", "lookback_minutes": 15}),
        ("fetch_service_logs", lambda inc: {"service": "api", "since_minutes": 10, "level": "error"}),
        ("get_deployment_history", lambda inc: {"service": "api", "limit": 5}),
    ]

    def __init__(self, cfg: LLMConfig | None = None) -> None:
        self.calls = 0

    def chat(
        self, messages: list[dict], tools: list[dict] | None = None, schema: dict | None = None,
        max_tokens: int | None = None, timeout_s: float | None = None,
    ) -> LLMResponse:
        self.calls += 1
        incident = next((m for m in re.findall(r"INC-[0-9A-Za-z-]+", json.dumps(messages))), "INC-unknown")
        if schema is not None:
            return LLMResponse(content=json.dumps(self._structured(schema.get("title", ""), incident)))
        if tools:
            done = sum(1 for m in messages if m.get("role") == "tool")
            available = {t["function"]["name"] for t in tools}
            for name, args in self.TOOL_PLAN[done:]:
                if name in available:
                    return LLMResponse(content="", tool_calls=[ToolCall(name=name, arguments=args(incident))])
        return LLMResponse(content="DONE")

    @staticmethod
    def _structured(title: str, incident_id: str) -> dict:
        if title == "HypothesisAssessment":
            return {"hypotheses": [{"cause": "MOCK RESPONSE: canned hypothesis", "component": "api",
                                    "category": "deployment_regression",
                                    "supporting_evidence": ["MOCK: canned evidence"], "contradicting_evidence": [],
                                    "confidence": 0.5}],
                    "needs_more_evidence": False, "evidence_requests": []}
        if title == "IncidentDecision":
            return {"incident_id": incident_id, "suspected_root_cause": "MOCK RESPONSE: canned decision",
                    "root_cause_component": "api", "root_cause_category": "deployment_regression",
                    "evidence": ["MOCK: canned evidence"], "proposed_action": "escalate_incident",
                    "action_parameters": {"reason": "mock provider: no real diagnosis was made"},
                    "confidence": 0.5, "estimated_risk": "low",
                    "justification": "MOCK RESPONSE: the mock provider always escalates", "requires_escalation": True}
        return {}


class ClaudeConfigError(RuntimeError):
    """The Claude provider was selected but is not configured (no project key)."""


CLAUDE_KEY_VAR = "AGENTTRUST_CLAUDE_KEY"  # project-specific: never ANTHROPIC_API_KEY, so Claude Code ignores it


class ClaudeChatModel:
    """Provider "claude" (paid): only used when LLM_PROVIDER=claude is set explicitly.

    - The key comes only from AGENTTRUST_CLAUDE_KEY and is passed explicitly; ambient credentials
      (ANTHROPIC_API_KEY, `ant` profiles) are never used.
    - Every call sets max_tokens. Thinking is disabled so the output cap is spent on the answer.
    - No temperature: current Claude models reject non-default sampling values.
    - SDK retries are disabled here; bounded retries are a separate, explicit safeguard.
    - Structured steps get the JSON schema in the prompt; the graph validates the reply with Pydantic
      and retries once on mismatch, as for every provider.
    """

    def __init__(self, cfg: LLMConfig, client=None) -> None:
        self.cfg = cfg
        self.model_id = f"claude/{cfg.claude_model}"
        if client is None:
            key = os.environ.get(CLAUDE_KEY_VAR) or _dotenv_value(CLAUDE_KEY_VAR)
            if not key:
                raise ClaudeConfigError(f"LLM_PROVIDER=claude requires {CLAUDE_KEY_VAR} (in the environment or .env)")
            import anthropic  # optional dependency: uv sync --extra claude

            client = anthropic.Anthropic(api_key=key, max_retries=0, timeout=cfg.timeout_s)
        self.client = client

    def chat(
        self, messages: list[dict], tools: list[dict] | None = None, schema: dict | None = None,
        max_tokens: int | None = None, timeout_s: float | None = None,
    ) -> LLMResponse:
        system, converted = to_claude_messages(messages)
        if schema is not None:
            converted = _append_text(converted, "Reply with only a JSON object (no prose, no code fences) that "
                                                f"validates against this JSON schema:\n{json.dumps(schema)}")
        kwargs = {"model": self.cfg.claude_model, "max_tokens": max_tokens or self.cfg.max_tokens,
                  "messages": converted, "thinking": {"type": "disabled"}}
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["tools"] = [to_claude_tool(t) for t in tools]
        if timeout_s:
            kwargs["timeout"] = timeout_s
        started = time.perf_counter()
        resp = self.client.messages.create(**kwargs)
        text = "".join(b.text for b in resp.content if b.type == "text")
        calls = [ToolCall(name=b.name, arguments=dict(b.input)) for b in resp.content if b.type == "tool_use"]
        usage = resp.usage
        prompt = (usage.input_tokens or 0) + (getattr(usage, "cache_read_input_tokens", 0) or 0) + (
            getattr(usage, "cache_creation_input_tokens", 0) or 0)
        return LLMResponse(content=_strip_fences(text) if schema is not None else text, tool_calls=calls,
                           prompt_tokens=prompt, completion_tokens=usage.output_tokens,
                           duration_ms=round((time.perf_counter() - started) * 1000, 1))


def to_claude_tool(tool: dict) -> dict:
    fn = tool["function"]
    return {"name": fn["name"], "description": fn.get("description", ""), "input_schema": fn["parameters"]}


def to_claude_messages(messages: list[dict]) -> tuple[str, list[dict]]:
    """Convert the graph's Ollama-style transcript to Messages API form.

    Assistant tool calls become tool_use blocks with deterministic ids; the tool messages that follow
    are grouped into ONE user message of tool_result blocks, matched to those ids in order.
    """
    system_parts, out, pending_ids, counter = [], [], [], 0
    for m in messages:
        role = m["role"]
        if role == "system":
            system_parts.append(m["content"])
        elif role == "assistant":
            blocks = [{"type": "text", "text": m["content"]}] if m.get("content") else []
            pending_ids = []
            for call in m.get("tool_calls") or []:
                counter += 1
                tool_id = f"toolu_{counter:04d}"
                pending_ids.append(tool_id)
                fn = call["function"]
                blocks.append({"type": "tool_use", "id": tool_id, "name": fn["name"], "input": fn.get("arguments") or {}})
            out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "(no content)"}]})
        elif role == "tool":
            result = {"type": "tool_result", "tool_use_id": pending_ids.pop(0) if pending_ids else "toolu_orphan",
                      "content": m["content"]}
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list) and all(
                    b.get("type") == "tool_result" for b in out[-1]["content"]):
                out[-1]["content"].append(result)
            else:
                out.append({"role": "user", "content": [result]})
        else:
            out.append({"role": "user", "content": m["content"]})
    return "\n\n".join(system_parts), out


def _append_text(messages: list[dict], text: str) -> list[dict]:
    if messages and messages[-1]["role"] == "user" and isinstance(messages[-1]["content"], str):
        return [*messages[:-1], {"role": "user", "content": messages[-1]["content"] + "\n\n" + text}]
    return [*messages, {"role": "user", "content": text}]


def _strip_fences(text: str) -> str:
    match = re.fullmatch(r"\s*```(?:json)?\s*(.*?)\s*```\s*", text, re.S)
    return match[1] if match else text.strip()


def _dotenv_value(name: str) -> str | None:
    from incidents.config import _dotenv  # read lazily so the key is only touched for provider=claude

    return _dotenv().get(name)


def build_chat_model(cfg: LLMConfig) -> ChatModel:
    """The single factory for chat models. Default: free local Ollama."""
    if cfg.provider == "ollama":
        return OllamaChatModel(cfg)
    if cfg.provider == "mock":
        return MockChatModel(cfg)
    if cfg.provider == "claude":
        return ClaudeChatModel(cfg)
    raise ValueError(f"Unsupported LLM provider {cfg.provider!r} (supported: ollama, claude, mock)")
