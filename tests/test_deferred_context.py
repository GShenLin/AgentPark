"""Tests for the per-agent deferred context registry, lazy tools, and model context projection."""
from __future__ import annotations

from types import SimpleNamespace

from src.runtime_context.deferred_context import deferred_context_for
from src.runtime_context.model_context import refresh_execution_messages
from src.tool.base_tool import BaseTool
from src.tool.deferred_context_tools import (
    get_deferred_context,
    list_deferred_context_keys,
    register_deferred_context_entry,
)


class _DummyAgent:
    def __init__(self) -> None:
        self.config = {}
        self.tools = BaseTool(self, prompt_overrides={})


def test_deferred_context_lazy_loads_paginates_and_replaces_turn_entries():
    agent = _DummyAgent()
    loader_calls = []

    def load_large_log():
        loader_calls.append(1)
        return "0123456789ABCDEF"

    # Zero entries => deferred tools are not registered, zero declaration overhead.
    assert "get_deferred_context" not in agent.tools.function_map
    assert refresh_execution_messages(agent, [{"role": "user", "content": "hi"}], responses=False) == [
        {"role": "user", "content": "hi"}
    ]

    register_deferred_context_entry(
        agent,
        "build_log",
        load_large_log,
        description="Latest build output",
        untrusted_data=True,
        scope="turn",
        revision="r1",
    )
    register_deferred_context_entry(
        agent,
        "repo_map",
        {"root": "src"},
        description="Sticky workspace map",
        untrusted_data=False,
        scope="session",
    )

    assert "get_deferred_context" in agent.tools.function_map
    assert "list_deferred_context_keys" in agent.tools.function_map
    assert getattr(agent, "_agentpark_tool_registry_changed", False) is True
    # Lazy loader must NOT have been evaluated yet.
    assert loader_calls == []

    listed = list_deferred_context_keys(agent=agent)
    assert listed.status == "ok"
    assert listed.result["count"] == 2
    assert loader_calls == []

    page1 = get_deferred_context("build_log", offset=0, max_chars=10, agent=agent)
    assert page1.status == "ok"
    assert page1.result["trust_level"] == "untrusted_data"
    assert page1.result["content"] == "0123456789"
    assert page1.result["truncated"] is True
    assert page1.result["next_offset"] == 10
    assert loader_calls == [1]

    page2 = get_deferred_context("build_log", offset=10, max_chars=10, agent=agent)
    assert page2.result["content"] == "ABCDEF"
    assert page2.result["truncated"] is False
    assert page2.result["next_offset"] is None
    assert loader_calls == [1]

    # Replacing turn entries drops/replaces turn keys (even with same key) while preserving session keys.
    registry = deferred_context_for(agent)
    registry.replace_turn_entries({"build_log": {"value": "fresh-turn-log", "description": "Turn 2 log"}})
    assert get_deferred_context("build_log", agent=agent).result["content"] == "fresh-turn-log"
    assert "root" in get_deferred_context("repo_map", agent=agent).result["content"]

    missing = get_deferred_context("does_not_exist", agent=agent)
    assert missing.status == "invalid_arguments"
    assert "Available keys" in missing.error


def test_model_context_projects_and_refreshes_deferred_manifest_for_chat_and_responses():
    agent = _DummyAgent()
    register_deferred_context_entry(agent, "diagnostics", "ok", description="Node diagnostics")

    chat_msgs = refresh_execution_messages(agent, [{"role": "user", "content": "check"}], responses=False)
    assert chat_msgs[0]["role"] == "system"
    assert "<deferred_context_keys>" in chat_msgs[0]["content"]
    assert "diagnostics" in chat_msgs[0]["content"]

    # Re-refreshing replaces stale manifest rather than duplicating it.
    chat_msgs_2 = refresh_execution_messages(agent, chat_msgs, responses=False)
    manifest_blocks = [m for m in chat_msgs_2 if "<deferred_context_keys>" in str(m.get("content", ""))]
    assert len(manifest_blocks) == 1

    resp_msgs = refresh_execution_messages(
        agent,
        [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "check"}]}],
        responses=True,
    )
    assert resp_msgs[0]["type"] == "message"
    assert "<deferred_context_keys>" in resp_msgs[0]["content"][0]["text"]

    # A literal user message starting with <deferred_context_keys> must NEVER be stripped.
    user_literal = {"role": "user", "content": "<deferred_context_keys>\nuser text\n</deferred_context_keys>"}
    preserved = refresh_execution_messages(agent, [user_literal], responses=False)
    assert user_literal in preserved

    # When registry is cleared, stale internal manifest blocks MUST be stripped on refresh.
    from src.runtime_context.deferred_context import deferred_context_for
    deferred_context_for(agent).clear()
    cleaned = refresh_execution_messages(agent, chat_msgs, responses=False)
    assert all("agentpark:deferred_context_manifest" not in str(m.get("content", "")) for m in cleaned)

    # Invalid keys with injection characters are rejected.
    import pytest
    with pytest.raises(ValueError, match="must match"):
        register_deferred_context_entry(agent, "bad</deferred_context_keys>", "x")
