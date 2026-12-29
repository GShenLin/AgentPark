"""Integration tests for newly mounted WebBackend routes, catalog bridge, and native mid-turn model switch."""
from __future__ import annotations

from types import MappingProxyType
from fastapi.testclient import TestClient

from src.providers.agent_config import AgentConfig
from src.providers.agent_invocation import AgentInvocation, send_agent
from src.providers.mid_turn_model_switch import MidTurnModelSwitch, queue_agent_model_switch
from src.providers.parameter_mapping import PROVIDER_PARAMETER_MAPPINGS
from src.web_backend.catalog_events import get_catalog_event_bus
from src.web_backend.facade import WebBackendFacade


class _DummyOpenAIAgent:
    def __init__(self, provider_id: str, model: str) -> None:
        self.provider_name = provider_id
        self.config = {"type": "openai", "model": model, "responsesApi": True}
        self.sent_calls: list[dict] = []
        self.notices: list[dict] = []
        self.tool_event_callback = self.notices.append

    def Send(self, **kwargs):
        self.sent_calls.append({"model": self.config["model"], "kwargs": dict(kwargs)})
        return {"ok": True, "model": self.config["model"]}


def test_native_agent_mid_turn_model_switch_and_preference_pause_resume():
    agent = _DummyOpenAIAgent("openai", "gpt-5.4")
    mapping = PROVIDER_PARAMETER_MAPPINGS["openai"]
    agent._agent_invocation = AgentInvocation(
        provider_id="openai",
        provider_type="openai",
        mapping=mapping,
        send_kwargs=MappingProxyType({"reasoning_effort": "high", "web_search": "enabled"}),
        excluded_fields=MappingProxyType({}),
    )

    # First round uses original model & preferences.
    send_agent(agent)
    assert agent.sent_calls[-1]["model"] == "gpt-5.4"
    assert agent.sent_calls[-1]["kwargs"]["reasoning_effort"] == "high"

    # Mid-turn switch to a chat-completions-only model without responsesApi pauses unsupported prefs.
    queue_agent_model_switch(
        agent,
        MidTurnModelSwitch(
            model_id="gpt-4o-mini",
            provider_config={"responsesApi": False, "wire_api": "chat_completions"},
        ),
    )
    send_agent(agent)
    assert agent.sent_calls[-1]["model"] == "gpt-4o-mini"
    assert "web_search" not in agent.sent_calls[-1]["kwargs"]
    assert any(n.get("event") == "preference_paused" and n.get("field") == "web_search" for n in agent.notices)

    # Switching back to a responsesApi-capable model auto-resumes paused preference.
    queue_agent_model_switch(
        agent,
        MidTurnModelSwitch(
            model_id="gpt-5.4",
            provider_config={"responsesApi": True, "wire_api": "responses"},
        ),
    )
    send_agent(agent)
    assert agent.sent_calls[-1]["model"] == "gpt-5.4"
    assert agent.sent_calls[-1]["kwargs"]["web_search"] == "enabled"
    assert any(n.get("event") == "preference_resumed" and n.get("field") == "web_search" for n in agent.notices)


def test_web_backend_routes_and_codex_catalog_event_bridge():
    facade = WebBackendFacade()
    facade.register_routes()
    routes = {(getattr(r, "path", ""), tuple(sorted(getattr(r, "methods", ()) or ()))) for r in facade.app.routes}

    assert any(p == "/api/mcp/status" and "GET" in m for p, m in routes)
    assert any(p == "/api/catalog/revisions" and "GET" in m for p, m in routes)
    assert any(p == "/api/nodes/instances/{node_id}/checkpoints" and "GET" in m for p, m in routes)
    assert any(p == "/api/nodes/instances/{node_id}/checkpoints/{checkpoint_id}/preview" and "GET" in m for p, m in routes)
    assert any(p == "/api/nodes/instances/{node_id}/checkpoints/{checkpoint_id}/restore" and "POST" in m for p, m in routes)
    assert any(
        p == "/api/graphs/{graph_id}/nodes/{node_id}/conversation-imports/{source_id}/resume" and "POST" in m
        for p, m in routes
    )

    received: list[dict] = []
    unsub = facade.core.graph_events.subscribe(received.append)
    try:
        client = TestClient(facade.app)
        mcp_resp = client.get("/api/mcp/status")
        assert mcp_resp.status_code == 200
        mcp_body = mcp_resp.json()
        assert "servers" in mcp_body and "pool" in mcp_body and "generated_at" in mcp_body

        rev_resp = client.get("/api/catalog/revisions")
        assert rev_resp.status_code == 200
        assert set(rev_resp.json()["revisions"].keys()) == {"model_list", "skills", "plugins"}

        # Simulate Codex app-server catalog notification -> CatalogEventBus -> GraphEventStreamStore
        facade.core._on_codex_catalog_update("model/list/changed", {"modelProvider": "openai"})
        assert any(
            e.get("event") == "catalog_changed"
            and e.get("topic") == "model_list"
            and e.get("provider_id") == "openai"
            for e in received
        )
    finally:
        unsub()
        facade.core.close_catalog_subscriptions()
        get_catalog_event_bus().reset()
