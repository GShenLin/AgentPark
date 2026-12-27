import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from nodes.agent_skill_activation import bind_deferred_skills, refresh_skill_messages
from nodes.agent_skill_loader import SkillDefinition, load_node_skills
from src.skills.activation_state import load_active_skills
from src.tool.base_tool import BaseTool


def make_agent(path, skills, *, base_tools=()):
    agent = type("Agent", (), {})()
    agent.config = {}
    agent._agentpark_node_directory = str(path)
    agent.messages = []
    agent.tools = BaseTool(agent)
    agent.addTool = agent.tools.addTool
    agent.Message = lambda role, content, **kwargs: agent.messages.append({"role": role, "content": content})
    agent.addTool("skill_activation_tools")
    for module in base_tools:
        agent.addTool(module)
    bind_deferred_skills(agent, skills, role="developer")
    return agent


def skill(name, **kwargs):
    return SkillDefinition(name=name, description=name, path=f"skills/{name}/SKILL.md",
                           content=f"Private instructions for {name}.", **kwargs)


def change(agent, name, active=True):
    return json.loads(agent.tools.execute_tool("activate_skill" if active else "deactivate_skill", {"skill": name}))


def test_grill_me_agentpark_uses_the_turn_scoped_interaction_skill(tmp_path):
    interview = "grill-me-agentpark"
    interaction = "user-interaction"
    root = Path(__file__).resolve().parents[1] / ".agents" / "skills"
    definitions = load_node_skills([interview, interaction], skill_root=str(root))
    agent = make_agent(tmp_path, definitions)

    assert change(agent, interview)["status"] == "success"
    assert "ask_user" not in agent.tools.function_map
    assert change(agent, interaction)["tools_added"] == ["ask_user", "tips"]

    restored = make_agent(tmp_path, definitions)
    assert load_active_skills(str(tmp_path)) == {interview}
    assert "ask_user" not in restored.tools.function_map
    assert change(restored, interaction)["tools_added"] == ["ask_user", "tips"]
    assert change(restored, interaction, False)["tools_removed"] == ["ask_user", "tips"]
    assert change(restored, interview, False)["status"] == "success"
    assert load_active_skills(str(tmp_path)) == set()


@pytest.mark.parametrize("activation_scope", ["conversation", "turn"])
def test_skill_changes_preserve_unique_base_and_memory_tools(tmp_path, activation_scope):
    definitions = [skill("node-memory", tools=("node_memory_tools",),
                         activation_scope=activation_scope)]
    agent = make_agent(tmp_path, definitions, base_tools=("skill_resource_tools",))
    base_declarations = list(agent.tools.tool_declarations)
    base_functions = dict(agent.tools.function_map)
    assert len(base_declarations) == 4

    def assert_registry(target, expected_count):
        names = [d["function"]["name"] for d in target.tools.tool_declarations]
        assert len(names) == len(set(names)) == expected_count
        assert set(names) | set(target.tools.deferred_declarations) == set(target.tools.function_map)
        assert target.tools.tool_declarations[:4] == base_declarations
        for name, function in base_functions.items():
            assert target.tools.function_map[name] is function

    for _ in range(2):
        assert change(agent, "node-memory")["status"] == "success"
        assert_registry(agent, 8)
        assert change(agent, "node-memory")["already_active"] is True
        assert_registry(agent, 8)
        restored = make_agent(tmp_path, definitions, base_tools=("skill_resource_tools",))
        assert_registry(restored, 8 if activation_scope == "conversation" else 4)
        assert change(agent, "node-memory", False)["status"] == "success"
        assert_registry(agent, 4)
        assert agent.tools.tool_declarations == base_declarations
        assert agent.tools.function_map == base_functions


def test_shared_tools_survive_until_last_owner_closes(tmp_path):
    definitions = [skill(name, tools=("computer_use_tools",)) for name in ("a", "b")]
    agent = make_agent(tmp_path, definitions)
    assert "click" not in agent.tools.function_map
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda name: change(agent, name), ["a", "b"]))
    assert all(r["status"] == "success" for r in results)
    assert load_active_skills(str(tmp_path)) == set()
    assert change(agent, "a", False)["tools_removed"] == []
    assert "click" in agent.tools.function_map
    assert "click" in change(agent, "b", False)["tools_removed"]
    assert "click" not in agent.tools.function_map
    assert change(agent, "b", False)["already_inactive"] is True
    assert "click" not in make_agent(tmp_path, definitions).tools.function_map


def test_explicit_base_tools_survive_skill_deactivation(tmp_path):
    agent = make_agent(tmp_path, [skill("a", tools=("computer_use_tools",))],
                       base_tools=("computer_use_tools",))
    change(agent, "a")
    assert change(agent, "a", False)["tools_removed"] == []
    assert "click" in agent.tools.function_map


def test_shared_mcp_restores_then_retracts_declarations(monkeypatch, tmp_path):
    from nodes import agent_skill_runtime
    calls = []

    def register(target, names, *, settings):
        calls.append(names)
        target.tools.register_external_tool({"type": "function", "function": {
            "name": "mcp__docs__search", "description": "Search", "parameters": {"type": "object"},
        }}, lambda: "ok")

    monkeypatch.setattr(agent_skill_runtime, "register_mcp_server_tools", register)
    definitions = [skill(name, mcp_servers=("docs",), activation_scope="conversation") for name in ("a", "b")]
    agent = make_agent(tmp_path, definitions)
    assert calls == []
    change(agent, "a")
    change(agent, "b")
    assert calls == [["docs"]]
    restored = make_agent(tmp_path, definitions)
    assert "mcp__docs__search" in restored.tools.function_map
    change(restored, "a", False)
    assert "mcp__docs__search" in restored.tools.function_map
    change(restored, "b", False)
    assert "mcp__docs__search" not in restored.tools.function_map


def test_failed_state_save_preserves_current_tools_and_state(monkeypatch, tmp_path):
    from nodes import agent_skill_runtime
    agent = make_agent(tmp_path, [skill("a", tools=("computer_use_tools",), activation_scope="conversation")])
    change(agent, "a")

    def fail(*args):
        raise OSError("disk unavailable")

    monkeypatch.setattr(agent_skill_runtime, "save_active_skills", fail)
    result = change(agent, "a", False)
    assert result["status"] == "exception"
    assert "click" in agent.tools.function_map
    assert load_active_skills(str(tmp_path)) == {"a"}


def test_current_context_replaces_stale_provider_copy_after_closing(tmp_path):
    agent = make_agent(tmp_path, [skill("a", tools=("computer_use_tools",))])
    change(agent, "a")
    stale = refresh_skill_messages(agent, [], responses=True)
    assert len(stale) == 2
    assert "Private instructions for a" not in stale[0]["content"][0]["text"]
    assert "Private instructions for a" in stale[-1]["content"][0]["text"]
    change(agent, "a", False)
    fresh = refresh_skill_messages(agent, stale, responses=True)
    assert len(fresh) == 1
    assert fresh[0] == stale[0], "Static catalog prefix at index 0 must remain byte-for-byte immutable for KV cache"
    catalog = fresh[0]["content"][0]["text"]
    assert fresh[0]["role"] == "developer"
    assert catalog.count("use it proactively without waiting for the user to name it") == 1
    assert "Private instructions for a" not in json.dumps(fresh)


def test_clearing_conversation_resets_activation(tmp_path):
    from src.node_storage.node_memory_store import clear_node_memory
    definitions = [skill("a", tools=("computer_use_tools",), activation_scope="conversation")]
    agent = make_agent(tmp_path, definitions)
    change(agent, "a")
    assert load_active_skills(str(tmp_path)) == {"a"}
    clear_node_memory(str(tmp_path / "memory.md"), str(tmp_path / "messages.jsonl"))
    assert load_active_skills(str(tmp_path)) == set()
    assert "click" not in make_agent(tmp_path, definitions).tools.function_map


def test_removed_skill_is_not_restored_or_resurrected(tmp_path):
    definitions = [skill("a", tools=("computer_use_tools",), activation_scope="conversation")]
    change(make_agent(tmp_path, definitions), "a")
    assert load_active_skills(str(tmp_path)) == {"a"}
    make_agent(tmp_path, [])
    assert load_active_skills(str(tmp_path)) == set()
    assert "click" not in make_agent(tmp_path, definitions).tools.function_map


def test_corrupt_activation_state_is_reported(tmp_path):
    (tmp_path / "agent_skill_state.json").write_text('{"schema_version":1,"active_skills":false}', encoding="utf-8")
    with pytest.raises(ValueError, match="array of skill names"):
        make_agent(tmp_path, [skill("a")])


@pytest.mark.parametrize("activation_scope", ["conversation", "turn"])
@pytest.mark.parametrize("provider", ["openai", "deepseek"])
def test_responses_requests_gain_and_lose_skill_tools_and_instructions(tmp_path, activation_scope, provider):
    from src.providers.deepseek_agent import DeepSeekAgent
    from src.providers.openai_agent import OpenAIAgent
    from src.tool.tool_call_protocol import ToolCallExecution

    agent_class = DeepSeekAgent if provider == "deepseek" else OpenAIAgent
    agent = agent_class.__new__(agent_class)
    agent.config = {
        "apiKey": "test", "baseUrl": "https://api.test/v1", "model": "test",
        "responsesApi": True, "maxRetries": 0, "retryDelaySec": 0,
        "responsesReplayReasoningItems": False, "toolResultSubmissionMaxChars": 50000,
        "toolContextCompactionEnabled": False,
    }
    agent.provider_name = provider
    agent._agentpark_node_directory = str(tmp_path)
    agent.messages = []
    agent.tools = BaseTool(agent)
    agent.Message = lambda role, content, **kwargs: agent.messages.append({"role": role, "content": content, **kwargs})
    agent.addTool("skill_activation_tools")
    bind_deferred_skills(agent, [skill("a", tools=("computer_use_tools",),
                                     activation_scope=activation_scope)], role="developer")
    payloads = []

    def send(**kwargs):
        payloads.append(json.loads(kwargs["payload_json"]))
        names = [tool["name"] for tool in payloads[-1]["tools"]]
        assert len(names) == len(set(names)), "Provider request contains duplicate tool names"
        index = len(payloads)
        if index <= 2:
            name = "activate_skill" if index == 1 else "deactivate_skill"
            return {"id": f"resp-{index}", "output": [{"type": "function_call", "id": f"fc-{index}",
                    "call_id": f"call-{index}", "name": name, "arguments": '{"skill":"a"}'}]}
        return {"id": "resp-3", "output": [{"type": "message", "content": [{"type": "output_text", "text": "done"}]}]}

    def execute(_calls):
        index = len(payloads)
        name = "activate_skill" if index == 1 else "deactivate_skill"
        result = agent.tools.execute_tool(name, {"skill": "a"})
        return [ToolCallExecution(func_name=name, call_id=f"call-{index}", cleaned_result=result, images=())]

    agent._post_json_with_retry = send
    agent._stream_responses_with_retry = send
    agent._execute_tool_call_envelopes_parallel = execute
    result = agent._send_via_responses(messages=[{"role": "user", "content": "activate then close"}],
                                     active_tools=list(agent.tool_declarations), run_tools=True)
    assert result == "done"
    assert ["click" in {t["name"] for t in p["tools"]} for p in payloads] == [False, True, False]
    assert ["Private instructions for a" in json.dumps(p["input"]) for p in payloads] == [False, True, False]


def test_turn_activation_preserves_other_persisted_skills(tmp_path):
    definitions = [skill("persistent", tools=("computer_use_tools",), activation_scope="conversation"),
                   skill("temporary", tools=("cron_tools",), activation_scope="turn")]
    agent = make_agent(tmp_path, definitions)
    change(agent, "persistent")
    change(agent, "temporary")
    assert {"click", "cron_list"}.issubset(agent.tools.function_map)
    assert load_active_skills(str(tmp_path)) == {"persistent"}
    restored = make_agent(tmp_path, definitions)
    assert "click" in restored.tools.function_map
    assert "cron_list" not in restored.tools.function_map


@pytest.mark.parametrize("capabilities", [{}, {"tools": ("computer_use_tools",)}])
def test_default_skill_starts_inactive_on_next_user_message(tmp_path, capabilities):
    from src.skills.activation_state import save_active_skills
    definitions = [skill("demo", **capabilities)]
    save_active_skills(str(tmp_path), {"demo"})
    first = make_agent(tmp_path, definitions)
    assert first._agentpark_skill_runtime.active == set()
    assert "Private instructions for demo" not in json.dumps(first.messages)
    assert change(first, "demo")["active"] is True
    assert "Private instructions for demo" in json.dumps(first.messages)
    assert load_active_skills(str(tmp_path)) == set()
    # Repeated provider calls in the same turn retain activation.
    assert "Private instructions for demo" in json.dumps(refresh_skill_messages(first, first.messages))
    second = make_agent(tmp_path, definitions)
    assert "Private instructions for demo" not in json.dumps(second.messages)
    assert "click" not in second.tools.function_map
    assert change(second, "demo")["active"] is True
