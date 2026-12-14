import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from nodes import agent_node, agent_skill_loader
from nodes.agent_mid_turn_inputs import build_mid_turn_consumer
from nodes.agent_skill_activation import bind_deferred_skills
from nodes.agent_skill_loader import SkillDefinition
from src.providers.openai_chat_runtime import OpenAIChatRuntime
from src.providers.openai_responses_runtime import OpenAIResponsesRuntime
from src.skills.message_selection import SkillSelectionError
from src.skills.turn_context import is_selected_skill_context_text
from src.tool.base_tool import BaseTool


def envelope(reference, text="Follow this selected skill now"):
    return {"role": "user", "parts": [
        {"type": "text", "text": text},
        {"type": "meta", "meta": {"requested_skills": [reference]}},
    ]}


@pytest.mark.parametrize("responses_api", [True, False], ids=["responses", "chat"])
@pytest.mark.parametrize("selection", ["base", "review", "group/new"])
def test_mid_turn_selection_reaches_next_provider_request(tmp_path, monkeypatch, responses_api, selection):
    root = tmp_path / ".agents/skills"
    for reference in ("base", "review", "group/new"):
        directory = root / reference
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {reference.split('/')[-1]}\ndescription: Test skill\n---\n"
            f"Unique instructions for {reference}.\n", encoding="utf-8",
        )

    def load(names, **kwargs):
        definitions = agent_skill_loader.load_node_skills(names, **kwargs)
        return [replace(skill, tools=("computer_use_tools",)) if skill.name != "base" else skill
                for skill in definitions]

    monkeypatch.setattr(agent_node, "load_node_skills", load)
    config = {"type": "openai", "supportmode": ["chat"], "model": "gpt-test",
              "baseUrl": "https://provider.test/v1", "apiKey": "test", "responsesApi": responses_api,
              "toolResultSubmissionMaxChars": 24000}
    monkeypatch.setattr(agent_node.ConfigLoader, "get_provider_config", lambda *_: dict(config))
    payloads, agents = [], []

    def provider(self, *, payload_json, **kwargs):
        payloads.append(json.loads(payload_json))
        agents.append(self)
        if len(payloads) == 1:
            function = {"name": "activate_skill", "arguments": '{"skill":"base"}'}
            if responses_api:
                return {"id": "resp-tool", "output": [{"type": "function_call", "id": "fc-1",
                        "call_id": "call-1", "status": "completed", **function}]}
            return {"choices": [{"message": {"role": "assistant", "content": None,
                    "tool_calls": [{"id": "call-1", "type": "function", "function": function}]},
                    "finish_reason": "tool_calls"}]}
        if responses_api:
            return {"id": "resp-final", "output": [{"type": "message", "content": [
                {"type": "output_text", "text": "ok"}]}]}
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(OpenAIResponsesRuntime, "_send_responses_request", provider)
    monkeypatch.setattr(OpenAIChatRuntime, "_stream_chat_completions_with_retry", provider)
    pending = [{"payload": envelope(selection), "_access_role": "developer"}]
    attached = []

    def consume():
        items = list(pending)
        pending.clear()
        return items

    context = {"node_instance_id": "test-node", "provider_id": "test-provider", "access_role": "developer",
               "memory_path": str(tmp_path / "memory.md"), "working_path": str(tmp_path), "skills": ["base", "review"],
               "consume_pending_user_inputs": consume, "attach_requested_skills": attached.append}
    assert agent_node.Node().on_input("Start the task", context)["display"] == "ok"
    assert len(payloads) == 2
    first_key = "input" if responses_api else "messages"
    first_context = json.dumps(payloads[0][first_key])
    assert "use it proactively without waiting for the user to name it" in first_context
    assert "<name>base</name>" in first_context
    assert "Unique instructions for base." not in first_context
    second = payloads[1]
    if responses_api:
        messages = [(item["role"], part["text"]) for item in second["input"] if "role" in item
                    for part in item["content"] if "text" in part]
    else:
        messages = [(item["role"], item.get("content")) for item in second["messages"]]
    assert messages[-1] == ("user", "Follow this selected skill now")
    assert is_selected_skill_context_text(messages[-2][1])
    assert f"<name>{selection.split('/')[-1]}</name>" in messages[-2][1]
    assert messages.count(("user", "Follow this selected skill now")) == 1
    assert any(role in {"developer", "system"} and f"Unique instructions for {selection}." in (text or "")
               for role, text in messages)
    tool_names = [tool.get("name") or tool.get("function", {}).get("name") for tool in second["tools"]]
    assert "activate_skill" in tool_names
    if selection != "base":
        assert "click" in tool_names
        first_tools = json.dumps(payloads[0]["tools"])
        assert '"click"' not in first_tools
    runtime = agents[-1]._agentpark_skill_runtime
    assert runtime.active == {"base", selection.split('/')[-1]}
    assert attached[-1] == (selection,)
    assert sum(message.get("content") == "Follow this selected skill now" for message in agents[-1].messages) == 1


@pytest.fixture
def consumer_setup(tmp_path):
    base = SkillDefinition(name="base", description="base", path="skills/base/SKILL.md",
                           content="Base instructions", reference="base", tools=("skill_resource_tools",))
    new = SkillDefinition(name="new", description="new", path="skills/new/SKILL.md",
                          content="New instructions", reference="group/new", tools=("computer_use_tools",))
    agent = SimpleNamespace(config={}, messages=[], _agentpark_node_directory=str(tmp_path))
    agent.tools = BaseTool(agent)
    agent.addTool = agent.tools.addTool
    bind_deferred_skills(agent, [base], role="developer")
    runtime = agent._agentpark_skill_runtime
    runtime.activate_requested(("base",))
    pending = [{"payload": envelope("group/new"), "_access_role": "developer"}]
    attached = []
    context = {"access_role": "developer", "attach_requested_skills": attached.append,
               "consume_pending_user_inputs": lambda: pending}
    consumer = build_mid_turn_consumer(agent, context=context,
        run_request=SimpleNamespace(agent_id="node", graph_id="graph", provider_id="test"),
        run_mode="chat", public_base_url="", load_skills=lambda *args, **kwargs: [new], cancel_source=None)
    return agent, runtime, context, pending, attached, consumer


@pytest.mark.parametrize("restricted", ["task", "message"])
def test_mid_turn_selection_preserves_access_boundary(consumer_setup, restricted):
    agent, runtime, context, pending, attached, consumer = consumer_setup
    if restricted == "task":
        context["access_role"] = "nondeveloper"
    else:
        pending[0]["_access_role"] = "nondeveloper"
    before = list(agent.messages)
    with pytest.raises(SkillSelectionError, match="developer"):
        consumer()
    assert runtime.active == {"base"}
    assert agent.messages == before
    assert not attached


def test_activation_failure_does_not_deliver_content_or_drop_existing_tools(consumer_setup, monkeypatch):
    agent, runtime, _, _, attached, consumer = consumer_setup
    before = dict(agent.tools.function_map), list(agent.messages), dict(runtime.definitions), runtime.mcp_settings
    original = runtime._bundle

    def fail(name):
        if name == "new":
            raise RuntimeError("Cannot load selected tool")
        return original(name)

    monkeypatch.setattr(runtime, "_bundle", fail)
    with pytest.raises(RuntimeError, match="Cannot load selected tool"):
        consumer()
    assert runtime.active == {"base"}
    assert (agent.tools.function_map, agent.messages, runtime.definitions, runtime.mcp_settings) == before
    assert "new" not in runtime.bundles
    assert not attached


def test_dynamic_selection_cannot_replace_same_named_skill(consumer_setup):
    from dataclasses import replace

    agent, runtime, _, _, _, _ = consumer_setup
    before = dict(runtime.definitions), dict(agent.tools.function_map)
    conflicting = replace(runtime.definitions["base"], path="other/base/SKILL.md")
    with pytest.raises(SkillSelectionError, match="already in use"):
        runtime.activate_requested(("base",), definitions=(conflicting,))
    assert (runtime.definitions, agent.tools.function_map) == before
    assert runtime.active == {"base"}
