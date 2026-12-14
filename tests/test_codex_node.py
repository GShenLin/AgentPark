import json
import os
from types import SimpleNamespace

import pytest

from nodes.codex_node import Node
from nodes.codex_node.runtime.thread_state import THREAD_STATE_FILENAME
from nodes.codex_node.runtime.thread_state import session_runtime_key


def test_codex_node_exposes_provider_dropdown_and_runtime_configuration(monkeypatch):
    captured = {}
    catalog = {"provider-a": {"supportmode": ["chat"]}, "provider-b": {"supportmode": ["chat"]}}
    monkeypatch.setattr("src.harness.node.ConfigLoader.get_provider_catalog", lambda self: catalog)

    def fake_provider_options(supported_modes, providers, *, include_private=True):
        assert providers is catalog
        captured["supported_modes"] = set(supported_modes)
        captured["include_private"] = include_private
        return [
            {"value": "provider-a", "label": "provider-a"},
            {"value": "provider-b", "label": "provider-b"},
        ]

    monkeypatch.setattr(
        "src.harness.node.build_provider_options_for_support_modes",
        fake_provider_options,
    )
    node = Node()
    schema = node.get_config_schema({"_include_private_providers": False})
    defaults = node.get_config_defaults({})

    assert node.name == "Codex"
    assert schema["provider_id"]["type"] == "select"
    assert schema["provider_id"]["options"] == [
        {"value": "provider-a", "label": "provider-a"},
        {"value": "provider-b", "label": "provider-b"},
    ]
    assert captured == {
        "supported_modes": {"chat"},
        "include_private": False,
    }
    assert schema["codex_command"]["type"] == "text"
    assert [item["value"] for item in schema["sandbox"]["options"]] == [
        "danger-full-access",
        "workspace-write",
        "read-only",
    ]
    assert defaults["sandbox"] == "danger-full-access"
    assert defaults["codex_command"] == "codex"
    assert "tools" not in schema
    assert "skills" not in schema


def test_codex_node_on_input_uses_node_thread_pointer(tmp_path, monkeypatch):
    node_dir = tmp_path / "Codex"
    node_dir.mkdir()
    config_path = node_dir / "config.json"
    config_path.write_text(
        json.dumps({
            "node_id": "Codex",
            "type_id": "codex_node",
            "provider_id": "provider-a",
            "model": "selected-model",
            "working_path": str(tmp_path),
            "sandbox": "danger-full-access",
        }),
        encoding="utf-8",
    )
    captured = {}

    class FakeManager:
        def prepare(self, spec):
            pass
        def close_session(self, key):
            pass
        def is_alive(self, key):
            return True
        def run_turn(self, spec, text, **_kwargs):
            captured["spec"] = spec
            captured["text"] = text
            return "done"

    monkeypatch.setattr(
        "src.harness.provider_binding.ConfigLoader",
        lambda: SimpleNamespace(get_provider_config=lambda _provider_id: {
            "model": "test-model",
            "models": ["test-model", "selected-model"],
            "type": "openai",
            "supportmode": ["chat"],
        }),
    )
    monkeypatch.setattr(
        "src.harness.adapters.codex.CodexSessionManager.instance",
        lambda: FakeManager(),
    )
    context = {
        "node_config_path": str(config_path),
        "memory_path": str(node_dir / "memory.md"),
        "messages_path": str(node_dir / "messages.jsonl"),
        "graph_id": "default",
        "node_instance_id": "Codex",
        "provider_id": "stale-provider",
        "model": "test-model",
    }

    result = Node().on_input("Start this session", context)

    state_path = os.path.join(str(node_dir), THREAD_STATE_FILENAME)
    assert context["memory_path"] == str(node_dir / "memory.md")
    assert context["messages_path"] == str(node_dir / "messages.jsonl")
    assert captured["spec"].state_path == state_path
    assert captured["spec"].session_key == session_runtime_key("default", "Codex", state_path)
    assert captured["spec"].sandbox == "danger-full-access"
    assert captured["spec"].provider_id == "provider-a"
    assert captured["spec"].model == "selected-model"
    assert captured["text"] == "Start this session"
    assert result["display"] == "done"

    context["access_role"] = "nondeveloper"
    Node().on_input("Restricted session", context)
    assert captured["spec"].sandbox == "read-only"

    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["model"] = "unconfigured-model"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    captured.clear()
    with pytest.raises(ValueError, match="not allowed"):
        Node().on_input("Invalid model", context)
    assert captured == {}
