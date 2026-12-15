import json

import pytest

from nodes import agent_node
from src.providers.openai_agent import OpenAIAgent
from src.providers.openai_chat_runtime import OpenAIChatRuntime
from src.skills.activation_state import load_active_skills
from src.skills.turn_context import is_selected_skill_context_text
from src.node_storage.node_memory_store import append_node_memory_entry


@pytest.mark.parametrize("responses_api", [True, False], ids=["responses", "chat-completions"])
def test_explicit_workspace_skill_invocations_reach_provider_even_after_restoring_activation(tmp_path, monkeypatch, responses_api):
    instructions = "Interview the user one round at a time."
    root = tmp_path / ".agents/skills"
    for name, body in [("interview", instructions), ("review", "Review the user's plan.")]:
        directory = root / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Test skill\nmetadata:\n  activation_scope: conversation\n---\n{body}\n",
            encoding="utf-8",
        )
    config = {
        "type": "openai", "supportmode": ["chat"], "model": "gpt-test",
        "baseUrl": "https://provider.test/v1", "apiKey": "test", "responsesApi": responses_api,
    }
    monkeypatch.setattr(agent_node.ConfigLoader, "get_provider_config", lambda *_: dict(config))
    monkeypatch.setattr(agent_node.ConfigLoader, "get_workspace_config", lambda self: {})

    payloads = []

    def fake_provider(_agent, *, payload_json, **_kwargs):
        payloads.append(json.loads(payload_json))
        if responses_api:
            return {"output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]}
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(OpenAIAgent, "_post_json_with_retry", fake_provider, raising=False)
    monkeypatch.setattr(OpenAIAgent, "_stream_responses_with_retry", fake_provider, raising=False)
    monkeypatch.setattr(OpenAIChatRuntime, "_stream_chat_completions_with_retry", fake_provider)

    memory_path = tmp_path / "memory.md"
    messages_path = tmp_path / "messages.jsonl"
    context = {
        "node_instance_id": "test-node", "provider_id": "test-provider", "access_role": "developer",
        "memory_path": str(memory_path), "working_path": str(tmp_path), "skills": ["interview", "review"],
    }
    prompt = "你会用这个技能吗？"
    message = {"id": "explicit-turn", "role": "user", "parts": [
        {"type": "text", "text": prompt},
        {"type": "meta", "meta": {"requested_skills": ["review", "interview"]}},
    ]}
    node = agent_node.Node()
    assert node.on_input(message, context)["display"] == "ok"
    assert load_active_skills(str(tmp_path)) == {"review", "interview"}
    assert node.on_input(message, context)["display"] == "ok"
    append_node_memory_entry(str(memory_path), str(messages_path), "user", message)
    assert node.on_input("Continue", context)["display"] == "ok"

    def wire_messages(payload):
        if not responses_api:
            return [(item["role"], item["content"]) for item in payload["messages"]]
        return [(item["role"], part["text"]) for item in payload["input"]
                if "role" in item for part in item["content"] if "text" in part]

    assert len(payloads) == 3
    for payload in payloads[:2]:
        messages = wire_messages(payload)
        selected = [(role, text) for role, text in messages if is_selected_skill_context_text(text)]
        assert [role for role, _ in selected] == ["user", "user"]
        assert "<name>review</name>" in selected[0][1]
        assert "<name>interview</name>" in selected[1][1]
        assert "Interview the user one round at a time." in selected[1][1]
        assert "explicitly selected this skill for the current turn" in selected[1][1]
        assert messages[-3:] == [*selected, ("user", prompt)]

    next_messages = wire_messages(payloads[-1])
    assert not any(is_selected_skill_context_text(text) for _, text in next_messages)
    assert ("user", prompt) in next_messages
    assert any(role == ("developer" if responses_api else "system") and instructions in text
               for role, text in next_messages)
    if responses_api:
        records = [json.loads(line) for line in (tmp_path / "responses_payloads.jsonl").read_text(encoding="utf-8").splitlines()]
        counts = [record["request_summary"]["selected_skill_context_chars"] for record in records]
        assert counts[0] == counts[1] > 0
        assert counts[2] == 0
