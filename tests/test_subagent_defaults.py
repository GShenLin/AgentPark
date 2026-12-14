"""Tests for machine-local subagent defaults, Settings API persistence, and runtime resolution."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.runtime_context.agent_runtime_context import AgentRuntimeContext, bind_agent_runtime_context
from src.subagent_defaults import (
    SUBAGENT_DEFAULTS_FILE,
    load_subagent_defaults,
    save_subagent_defaults,
    validate_subagent_defaults,
)
from src.tool.base_tool import BaseTool
from src.tool.subagent_tools import run_subagent, run_subagents


def test_validate_subagent_defaults_enforces_contracts():
    assert validate_subagent_defaults(None) == {}
    assert validate_subagent_defaults({}) == {}
    assert validate_subagent_defaults({
        "provider_id": "  fast-provider ",
        "model": " gemini-flash ",
        "thinking": "disabled",
        "reasoning_effort": "low",
        "max_concurrency": 6,
        "timeout_sec": 90,
    }) == {
        "provider_id": "fast-provider",
        "model": "gemini-flash",
        "thinking": "disabled",
        "reasoning_effort": "low",
        "max_concurrency": 6,
        "timeout_sec": 90,
    }
    # Empty strings are stripped cleanly
    assert validate_subagent_defaults({"provider_id": "", "model": "", "thinking": ""}) == {}

    with pytest.raises(ValueError, match="requires provider_id"):
        validate_subagent_defaults({"model": "orphan-model"})
    with pytest.raises(ValueError, match="unsupported fields"):
        validate_subagent_defaults({"unknown_field": "x"})
    with pytest.raises(ValueError, match="thinking"):
        validate_subagent_defaults({"thinking": "always"})
    with pytest.raises(ValueError, match="max_concurrency"):
        validate_subagent_defaults({"max_concurrency": 99})
    with pytest.raises(ValueError, match="timeout_sec"):
        validate_subagent_defaults({"timeout_sec": 1})


def test_settings_api_persists_subagent_defaults_locally_without_polluting_config_json(tmp_path, monkeypatch):
    import src.access_policy as access_policy
    import src.web_backend as backend
    from src.config_loader import ConfigLoader
    from src.node_storage import runtime_paths
    from src.web_backend.graph_runner_runtime import GraphRunnerRuntime

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    config_file = config_dir / "config.json"
    config_file.write_text(json.dumps({"agentNode": {"minSendDelayMs": 100}}), encoding="utf-8")
    (config_dir / "modelProvider.json").write_text(json.dumps({"providers": {}}), encoding="utf-8")

    monkeypatch.setenv(ConfigLoader.CONFIG_PATH_ENV, str(config_dir / "modelProvider.json"))
    monkeypatch.setattr("src.workspace_settings.get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(runtime_paths, "_get_graphs_dir", lambda: str(tmp_path / "memories"))
    monkeypatch.setattr(runtime_paths, "_get_runtime_root", lambda: str(tmp_path))
    monkeypatch.setattr(access_policy, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(GraphRunnerRuntime, "_ensure_graph_runner", lambda *args: None)
    monkeypatch.setattr(GraphRunnerRuntime, "_wake_graph_runner", lambda *args: None)

    client = TestClient(backend.create_app(), client=("127.0.0.1", 12345))

    initial = client.get("/api/settings/defaults")
    assert initial.status_code == 200, initial.text
    data = initial.json()["data"]
    data.setdefault("agentNode", {})["subagentDefaults"] = {
        "provider_id": "FastProvider",
        "model": "fast-mini",
        "thinking": "disabled",
        "reasoning_effort": "low",
        "max_concurrency": 6,
        "timeout_sec": 120,
    }
    saved = client.post("/api/settings/defaults", json={"content": json.dumps(data, ensure_ascii=False)})
    assert saved.status_code == 200, saved.text

    # Stored in subagent-defaults.local.json, NOT in config.json
    local_file = config_dir / SUBAGENT_DEFAULTS_FILE
    assert local_file.exists()
    assert json.loads(local_file.read_text(encoding="utf-8")) == {
        "provider_id": "FastProvider",
        "model": "fast-mini",
        "thinking": "disabled",
        "reasoning_effort": "low",
        "max_concurrency": 6,
        "timeout_sec": 120,
    }
    persisted_config = json.loads(config_file.read_text(encoding="utf-8"))
    assert "subagentDefaults" not in persisted_config.get("agentNode", {})

    # Re-reading /api/settings/defaults returns the local subagentDefaults cleanly
    reloaded = client.get("/api/settings/defaults")
    assert reloaded.status_code == 200
    assert reloaded.json()["data"]["agentNode"]["subagentDefaults"]["provider_id"] == "FastProvider"

    # Invalid subagentDefaults returns 400
    data["agentNode"]["subagentDefaults"] = {"model": "missing-provider"}
    invalid = client.post("/api/settings/defaults", json={"content": json.dumps(data, ensure_ascii=False)})
    assert invalid.status_code == 400


def test_subagent_runtime_applies_project_subagent_defaults(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    monkeypatch.setenv("MODEL_PROVIDER_CONFIG_PATH", str(config_dir / "modelProvider.json"))

    save_subagent_defaults({
        "provider_id": "FastProvider",
        "model": "fast-flash",
        "thinking": "disabled",
        "reasoning_effort": "low",
        "max_concurrency": 2,
        "timeout_sec": 45,
    })
    assert load_subagent_defaults()["provider_id"] == "FastProvider"

    captured_calls: list[dict] = []

    class _FakeSub:
        def __init__(self, provider_id, model_id):
            self.provider_name = provider_id
            self.selected_model_id = model_id or "provider-default-model"
            self.config = {"model": self.selected_model_id}
            self.tools = BaseTool(self, prompt_overrides={})
            self.messages = []

        def addTool(self, name):
            self.tools.addTool(name)

        def Message(self, role, content, persist=True):
            self.messages.append((role, content))

    def fake_create_agent(provider_id, *, model_id=None, agent_config=None, **kwargs):
        captured_calls.append({
            "provider_id": provider_id,
            "model_id": model_id,
            "thinking": agent_config.thinking,
            "reasoning_effort": agent_config.reasoning_effort,
        })
        return _FakeSub(provider_id, model_id)

    monkeypatch.setattr("src.providers.create_agent", fake_create_agent)
    monkeypatch.setattr("src.providers.send_agent", lambda sub, ctx: "ok")

    parent = SimpleNamespace(
        provider_name="HeavyProvider",
        selected_model_id="heavy-opus",
        config={"model": "heavy-opus"},
        _agent_invocation=SimpleNamespace(provider_id="HeavyProvider"),
        tool_event_callback=None,
        cancel_event=None,
        cancel_check=None,
    )
    bind_agent_runtime_context(
        parent,
        AgentRuntimeContext(workspace_root=str(tmp_path), working_path=str(tmp_path), access_role="developer"),
    )

    # 1. Uses configured provider + model + thinking + reasoning_effort instead of parent
    res1 = json.loads(run_subagent(role="Researcher", task="Check files", agent=parent))
    assert res1["status"] == "completed"
    assert res1["provider_id"] == "FastProvider"
    assert res1["model"] == "fast-flash"
    assert captured_calls[-1] == {
        "provider_id": "FastProvider",
        "model_id": "fast-flash",
        "thinking": "disabled",
        "reasoning_effort": "low",
    }

    # 2. Provider-only subagentDefaults NEVER leaks parent's model ID ('heavy-opus') to FastProvider
    save_subagent_defaults({"provider_id": "FastProvider"})
    res2 = json.loads(run_subagent(role="Researcher", task="Check again", agent=parent))
    assert res2["status"] == "completed"
    assert captured_calls[-1]["provider_id"] == "FastProvider"
    assert captured_calls[-1]["model_id"] is None

    # 3. Resetting subagentDefaults falls back to inheriting parent provider + model
    save_subagent_defaults({})
    res3 = json.loads(run_subagents(tasks=[{"role": "R1", "task": "t1"}], agent=parent))
    assert res3["status"] == "completed"
    assert captured_calls[-1]["provider_id"] == "HeavyProvider"
    assert captured_calls[-1]["model_id"] == "heavy-opus"
