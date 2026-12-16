"""Provider factory, mock provider and Claude adapter. No network: Claude uses a fake client."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from agent import llm as llm_mod
from agent.config import AgentConfig, LLMConfig, load_config
from agent.llm import (
    ClaudeChatModel, ClaudeConfigError, MockChatModel, OllamaChatModel, build_chat_model, to_claude_messages,
)
from agent.runner import investigate
from agent.schemas import HypothesisAssessment, IncidentDecision
from agent.tools.observability import (
    DatabaseHealthArgs, DeploymentHistoryArgs, IncidentContextArgs, LogsArgs, MetricsArgs, ServiceHealthArgs,
)
from agent.tools.registry import ToolRegistry, ToolSpec
from alerting.evaluator import FiringAlert, Incident

INCIDENT = Incident(
    incident_id="INC-20261022-000000-abcd", service="api", severity="critical",
    detected_at=datetime(2026, 10, 22, tzinfo=UTC), title="api 5xx error rate above 5%",
    alerts=[FiringAlert(name="HighErrorRate", service="api", severity="critical", value=0.3, threshold=0.05,
                        summary="api 5xx error rate above 5%")],
)


def stub_registry() -> ToolRegistry:
    """The real tool names and argument schemas, with stub implementations (no Docker/Prometheus)."""
    specs = [("get_incident_context", IncidentContextArgs), ("get_service_health", ServiceHealthArgs),
             ("query_service_metrics", MetricsArgs), ("fetch_service_logs", LogsArgs),
             ("get_deployment_history", DeploymentHistoryArgs), ("inspect_database_health", DatabaseHealthArgs)]
    return ToolRegistry([ToolSpec(n, n, model, lambda a, n=n: {"stub": n}) for n, model in specs])


# --- factory and config -----------------------------------------------------------------------------

def test_default_provider_is_free_local_ollama(monkeypatch):
    for var in ("LLM_PROVIDER", "LLM_MODEL", "LLM_MAX_TOKENS", "LLM_TEMPERATURE"):
        monkeypatch.delenv(var, raising=False)
    cfg = load_config().llm
    assert cfg.provider == "ollama" and isinstance(build_chat_model(cfg), OllamaChatModel)
    assert cfg.max_tokens == 1024


def test_env_selects_provider_and_model_for_the_active_provider(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "claude")
    monkeypatch.setenv("LLM_MODEL", "claude-sonnet-5-5")
    cfg = load_config().llm
    assert (cfg.provider, cfg.claude_model, cfg.model) == ("claude", "claude-sonnet-5-5", "qwen2.5:7b-instruct")
    monkeypatch.setenv("LLM_PROVIDER", "nonsense")
    with pytest.raises(Exception):
        load_config()


def test_claude_defaults_to_haiku():
    assert LLMConfig().claude_model == "claude-haiku-5-5"


def test_ollama_caps_every_call():
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": "ok"}})
    model = OllamaChatModel(LLMConfig(max_tokens=333),
                            client=httpx.Client(base_url="http://x", transport=httpx.MockTransport(handler)))
    model.chat([{"role": "user", "content": "hi"}])
    model.chat([{"role": "user", "content": "hi"}], max_tokens=50)
    assert [b["options"]["num_predict"] for b in sent] == [333, 50]


# --- mock provider ----------------------------------------------------------------------------------

def test_mock_provider_runs_the_whole_graph_deterministically():
    cfg = AgentConfig(llm=LLMConfig(provider="mock"))
    runs = [investigate(INCIDENT, build_chat_model(cfg.llm), stub_registry(), cfg, save_dir=None) for _ in range(2)]
    for r in runs:
        assert r.model_id == "mock/canned" and r.status == "escalated"  # mock never proposes a real action
        assert [t["tool"] for t in r.tool_results] == [n for n, _ in MockChatModel.TOOL_PLAN]
        assert all(t["ok"] for t in r.tool_results)  # every canned tool call has valid arguments
        assert "MOCK" in r.decision["suspected_root_cause"]
    assert runs[0].decision == runs[1].decision
    assert runs[0].tool_results[0]["arguments"] == {"incident_id": INCIDENT.incident_id}


def test_mock_structured_outputs_are_schema_valid():
    m = MockChatModel()
    msgs = [{"role": "user", "content": f"Incident {INCIDENT.incident_id}"}]
    HypothesisAssessment.model_validate_json(m.chat(msgs, schema=HypothesisAssessment.model_json_schema()).content)
    d = IncidentDecision.model_validate_json(m.chat(msgs, schema=IncidentDecision.model_json_schema()).content)
    assert d.incident_id == INCIDENT.incident_id


# --- claude provider (fake client, never the network) ----------------------------------------------

class FakeClaude:
    def __init__(self, content, usage=None):
        self.kwargs, self._content = None, content
        self._usage = usage or SimpleNamespace(input_tokens=100, output_tokens=20, cache_read_input_tokens=5,
                                               cache_creation_input_tokens=0)
        self.messages = self

    def create(self, **kwargs):
        self.kwargs = kwargs
        return SimpleNamespace(content=self._content, usage=self._usage)


def claude(content, **cfg):
    fake = FakeClaude(content)
    return ClaudeChatModel(LLMConfig(provider="claude", **cfg), client=fake), fake


TRANSCRIPT = [
    {"role": "system", "content": "You are an agent."},
    {"role": "user", "content": "Investigate INC-1."},
    {"role": "assistant", "content": "", "tool_calls": [
        {"function": {"name": "get_service_health", "arguments": {"service": "api"}}},
        {"function": {"name": "get_deployment_history", "arguments": {}}}]},
    {"role": "tool", "tool_name": "get_service_health", "content": '{"ok": true}'},
    {"role": "tool", "tool_name": "get_deployment_history", "content": '{"events": []}'},
]


def test_transcript_conversion_pairs_tool_results_with_tool_uses():
    system, msgs = to_claude_messages(TRANSCRIPT)
    assert system == "You are an agent."
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    uses = [b for b in msgs[1]["content"] if b["type"] == "tool_use"]
    results = msgs[2]["content"]
    assert [u["id"] for u in uses] == [r["tool_use_id"] for r in results]  # all results in ONE user message
    assert uses[0]["input"] == {"service": "api"}


def test_claude_request_is_capped_untempered_and_thinking_off():
    model, fake = claude([SimpleNamespace(type="text", text="DONE")], max_tokens=512)
    tools = [{"type": "function", "function": {"name": "t", "description": "d", "parameters": {"type": "object"}}}]
    resp = model.chat(TRANSCRIPT, tools=tools, timeout_s=42)
    k = fake.kwargs
    assert k["model"] == "claude-haiku-5-5" and k["max_tokens"] == 512 and k["timeout"] == 42
    assert "temperature" not in k and k["thinking"] == {"type": "disabled"}
    assert k["tools"] == [{"name": "t", "description": "d", "input_schema": {"type": "object"}}]
    assert resp.content == "DONE" and resp.prompt_tokens == 105 and resp.completion_tokens == 20
    model.chat(TRANSCRIPT, max_tokens=64)
    assert fake.kwargs["max_tokens"] == 64


def test_claude_tool_calls_and_structured_replies():
    model, _ = claude([SimpleNamespace(type="tool_use", name="get_service_health", input={"service": "api"})])
    [call] = model.chat(TRANSCRIPT, tools=[]).tool_calls
    assert (call.name, call.arguments) == ("get_service_health", {"service": "api"})
    model, fake = claude([SimpleNamespace(type="text", text='```json\n{"needs_more_evidence": false}\n```')])
    out = model.chat(TRANSCRIPT, schema={"title": "X", "type": "object"})
    assert out.content == '{"needs_more_evidence": false}'
    assert "JSON schema" in fake.kwargs["messages"][-1]["content"]  # schema appended as the last user turn


def test_claude_needs_the_project_key_and_ignores_ambient_credentials(monkeypatch):
    monkeypatch.delenv("AGENTTRUST_CLAUDE_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-never-be-used")
    monkeypatch.setattr(llm_mod, "_dotenv_value", lambda name: None)
    with pytest.raises(ClaudeConfigError, match="AGENTTRUST_CLAUDE_KEY"):
        build_chat_model(LLMConfig(provider="claude"))


def test_claude_client_is_built_with_explicit_key_and_no_sdk_retries(monkeypatch):
    import anthropic
    captured = {}

    class Spy:
        def __init__(self, **kw):
            captured.update(kw)
    monkeypatch.setattr(anthropic, "Anthropic", Spy)
    monkeypatch.setenv("AGENTTRUST_CLAUDE_KEY", "test-key-not-real")
    ClaudeChatModel(LLMConfig(provider="claude"))
    assert captured["api_key"] == "test-key-not-real" and captured["max_retries"] == 0
