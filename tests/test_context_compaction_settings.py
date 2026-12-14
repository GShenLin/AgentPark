import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.context_compaction_settings import CompactionCatalog, apply_compaction_policy, compaction_catalog
from src.conversation_context.settings import ConversationSettings


def workspace_policy():
    return {"conversationContext": {
        "profile_id": "", "runtime": {"toolContextCompactionEveryToolCalls": 30},
        "overrides": [{"id": "special", "name": "Long models", "model_ids": ["model-b", "model-c"],
                       "policy": {"input_tokens": 48000, "runtime": {
                           "toolContextCompactionEnabled": True, "toolContextCompactionEveryToolCalls": 7,
                           "modelContextWindowTokens": 200000, "sessionContextCompactionEnabled": True,
                       }}}],
    }}


def test_model_policy_is_exact_and_provider_independent():
    workspace = workspace_policy()
    for provider_id in ("first", "second"):
        provider = {"id": provider_id, "toolContextCompactionEveryToolCalls": 999, "modelContextWindowTokens": 3}
        selected = apply_compaction_policy(provider, workspace, "model-b")
        assert selected["toolContextCompactionEveryToolCalls"] == 7
        assert selected["modelContextWindowTokens"] == 200000
        assert selected["sessionContextCompactionEnabled"] is True
        for model in ("model-a", "model-b-preview", "MODEL-B", ""):
            default = apply_compaction_policy(provider, workspace, model)
            assert default["toolContextCompactionEveryToolCalls"] == 30
            assert "modelContextWindowTokens" not in default
        assert provider["toolContextCompactionEveryToolCalls"] == 999
    assert ConversationSettings.from_config(workspace, "model-c").input_tokens == 48000
    assert ConversationSettings.from_config(workspace, "other").input_tokens == 24000


def test_factory_and_reload_use_selected_model_not_provider_default(monkeypatch, tmp_path):
    from src.config_loader import ConfigLoader
    from src.providers import create_agent
    monkeypatch.setattr(ConfigLoader, "get_provider_config", lambda *_: {
        "type": "openai", "models": ["model-a", "model-b"], "responsesApi": True,
    })
    workspace = workspace_policy()
    monkeypatch.setattr(ConfigLoader, "get_workspace_config", lambda *_: workspace)
    agent = create_agent("test", memory_file_path=str(tmp_path / "memory.md"), model_id="model-b", internal_memory_enabled=False)
    assert agent.config["model"] == "model-b"
    assert agent.config["toolContextCompactionEveryToolCalls"] == 7
    workspace["conversationContext"]["overrides"][0]["policy"]["runtime"]["toolContextCompactionEveryToolCalls"] = 9
    assert agent._read_provider_config_from_file()["toolContextCompactionEveryToolCalls"] == 9
    agent.selected_model_id = "model-a"
    assert agent._read_provider_config_from_file()["toolContextCompactionEveryToolCalls"] == 30


@pytest.mark.parametrize("mutate", [
    lambda d: d["overrides"].append({**d["overrides"][0], "id": "duplicate"}),
    lambda d: d["overrides"][0].update(model_ids=[]),
    lambda d: d["overrides"][0].update(model_ids=["model-b", "model-b"]),
    lambda d: d["overrides"][0].update(model_ids=[" model-b"]),
    lambda d: d["runtime"].update(sessionContextCompactionEnabled=True),
    lambda d: d["runtime"].update(toolContextCompactionEveryToolCalls=True),
    lambda d: d["runtime"].update(modelContextWindowTokens=200000, toolContextCompactionContextPercent=80,
                                  toolContextCompactionCurrentInputTokens=2000),
    lambda d: d["overrides"][0]["policy"].update(retain_tokens=47000),
])
def test_invalid_catalog_rejected_without_writing(mutate, monkeypatch, tmp_path):
    from src import workspace_settings
    from src.config_loader import ConfigLoader
    from src.web_backend.settings_api import SettingsApiDomain
    path = tmp_path / "config.json"
    path.write_text('{}', encoding="utf-8")
    provider_path = tmp_path / "modelProvider.json"
    provider_path.write_text('{"providers":{}}', encoding="utf-8")
    monkeypatch.setenv(ConfigLoader.CONFIG_PATH_ENV, str(provider_path))
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))
    data = workspace_policy()
    mutate(data["conversationContext"])
    with pytest.raises(HTTPException) as error:
        SettingsApiDomain(SimpleNamespace()).update_settings_section("defaults", {"content": json.dumps(data)})
    assert error.value.status_code == 400
    assert path.read_text(encoding="utf-8") == '{}'


def test_catalog_roundtrip_has_strict_types_and_independent_policies():
    catalog = compaction_catalog(workspace_policy())
    saved = json.loads(catalog.model_dump_json())
    assert CompactionCatalog.model_validate(saved) == catalog
    first = catalog.resolve("model-a")
    first.runtime.toolContextCompactionEveryToolCalls = 88
    assert catalog.resolve("model-a").runtime.toolContextCompactionEveryToolCalls == 30
    assert catalog.resolve("model-b").runtime.toolContextCompactionEveryToolCalls == 7


def test_settings_api_roundtrips_model_policies(tmp_path, monkeypatch):
    from src import workspace_settings
    from src.config_loader import ConfigLoader
    from src.web_backend.settings_api import SettingsApiDomain
    path = tmp_path / "config.json"
    path.write_text('{"other":"preserve"}', encoding="utf-8")
    provider_path = tmp_path / "modelProvider.json"
    provider_path.write_text('{"providers":{}}', encoding="utf-8")
    monkeypatch.setenv(ConfigLoader.CONFIG_PATH_ENV, str(provider_path))
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))
    api = SettingsApiDomain(SimpleNamespace())
    data = {**workspace_policy(), "other": "preserve"}
    response = api.update_settings_section("defaults", {"content": json.dumps(data)})
    assert response["ok"] and not response["restart_required"]
    loaded = api.get_settings_section("defaults")
    assert loaded["data"] == data
    assert loaded["conversation_context_defaults"]["overrides"] == []
    assert compaction_catalog(ConfigLoader().get_workspace_config()).resolve("model-b").runtime.sessionContextCompactionEnabled
    assert json.loads(path.read_text(encoding="utf-8"))["other"] == "preserve"


@pytest.mark.parametrize("selected_model,expected_budget", [("model-b", 48000), ("", 24000)])
def test_background_history_check_uses_selected_or_actual_default_model(tmp_path, monkeypatch, selected_model, expected_budget):
    from nodes import agent_history_background as module
    from src.config_loader import ConfigLoader
    from src.conversation_context import jobs
    workspace = workspace_policy()
    workspace["conversationContext"]["profile_id"] = "default-summary"
    workspace["conversationContext"]["overrides"][0]["policy"]["profile_id"] = "model-summary"
    monkeypatch.setattr(ConfigLoader, "get_workspace_config", lambda *_: workspace)
    monkeypatch.setattr(ConfigLoader, "get_provider_config", lambda *_: {
        "models": ["model-a", "model-b"], "supportmode": ["chat"],
    })
    captured = []
    monkeypatch.setattr(module, "load_agent_history_messages", lambda **kwargs: captured.append(kwargs["settings"]))
    coordinator = jobs.CompactionCoordinator()
    monkeypatch.setattr(jobs, "coordinator", coordinator)
    try:
        future = module.schedule_agent_history_compaction(
            context={"graph_id": "g", "node_instance_id": "n", "task_id": "task",
                     "memory_path": str(tmp_path / "memory.md"), "messages_path": str(tmp_path / "messages.jsonl")},
            config={"type_id": "agent_node", "provider_id": "test", "model": selected_model},
            input_message={"role": "user", "parts": [{"type": "text", "text": "hello"}]},
            output_message={"id": "answer"}, log_event=lambda *args, **kwargs: None,
        )
        future.result(timeout=5)
        assert captured[0].input_tokens == expected_budget
    finally:
        coordinator.shutdown()
