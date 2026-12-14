import json
from pathlib import Path

from fastapi.testclient import TestClient

from src.web_backend.facade import WebBackendFacade


PRESETS = Path(__file__).resolve().parents[1] / "agent"


def test_bundled_presets_store_event_rule_objects():
    for path in PRESETS.glob("*.json"):
        assert isinstance(json.loads(path.read_text(encoding="utf-8"))["event_rules"], dict), path


def test_change_provider_in_existing_memory_profile(tmp_path, monkeypatch):
    monkeypatch.setattr("src.node_storage.profile_storage.get_workspace_root", lambda: str(tmp_path))
    profile = json.loads((PRESETS / "NodeMemoryConsolidation.json").read_text(encoding="utf-8"))
    profile["event_rules"] = []
    directory = tmp_path / "agent"
    directory.mkdir()
    path = directory / "NodeMemoryConsolidation.json"
    path.write_text(json.dumps(profile), encoding="utf-8")
    client = TestClient(WebBackendFacade().build(), client=("127.0.0.1", 12345))
    url = "/api/profiles/agents"
    draft, = client.get(url).json()["profiles"]
    assert draft["event_rules"] == {}
    fields = draft["fields"]
    fields["provider_id"] = "test-provider"
    fields["model"] = "gpt-6-astra"
    payload = {
        "instruction": fields.pop("instruction", ""),
        "system_prompt": fields.pop("system_prompt", ""),
        "node_preset": {key: value for key, value in draft.items() if key not in {"id", "created_at", "updated_at"}},
    }
    saved = client.put(f"{url}/{draft['id']}", json=payload)
    assert saved.status_code == 400, saved.text
    fields.pop("provider_id")
    fields.pop("model")
    saved = client.put(f"{url}/{draft['id']}", json=payload)
    assert saved.status_code == 200, saved.text
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored == client.get(url).json()["profiles"][0]
    assert stored["fields"] == profile["fields"]
    assert stored["event_rules"] == {}
    payload["node_preset"]["event_rules"] = [{"action": "unkeyed"}]
    assert client.put(f"{url}/{draft['id']}", json=payload).status_code == 400
    assert json.loads(path.read_text(encoding="utf-8")) == stored


def test_presets_expose_same_fields_across_provider_modes(monkeypatch):
    providers = {
        "text": {"type": "openai", "supportmode": ["chat"], "model": "text-model"},
        "image": {"type": "gemini", "supportmode": ["image_generation"], "model": "image-model"},
    }
    monkeypatch.setattr("src.config_loader.ConfigLoader.get_provider_catalog", lambda self: providers)
    client = TestClient(WebBackendFacade().build(), client=("127.0.0.1", 12345))
    url = "/api/nodes/templates/agent_node"
    all_fields = None
    for provider_id in ["text", "image", ""]:
        response = client.get(url, params={"provider_id": provider_id, "for_preset": "true"})
        assert response.status_code == 200, response.text
        template = response.json()
        schema = template["schema"]
        assert {"instruction", "tools", "skills", "image_output_format", "video_duration", "audio_operation"} <= schema.keys()
        if all_fields is None:
            all_fields = schema.keys()
        assert schema.keys() == all_fields
        if provider_id:
            assert template["support_modes"] == providers[provider_id]["supportmode"]
            assert "model" not in schema and "provider_id" not in schema
    assert "video_duration" not in client.get(url, params={"provider_id": "text"}).json()["schema"]


def test_new_preset_and_instantiate_current_draft(tmp_path, monkeypatch):
    from src.node_storage import runtime_paths
    from src.node_storage.node_config_service import node_config_service

    monkeypatch.setattr("src.node_storage.profile_storage.get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(runtime_paths, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(runtime_paths, "_get_graphs_dir", lambda: str(tmp_path / "graphs"))
    client = TestClient(WebBackendFacade().build(), client=("127.0.0.1", 12345))
    url = "/api/profiles/agents"
    assert client.post(url, json={"name": " "}).status_code == 400
    profile = client.post(url, json={"name": "  校对专家  "}).json()["profile"]
    assert profile["name"] == "校对专家" and profile["node_type_id"] == "agent_node"
    assert client.get(url).json()["profiles"] == [profile]

    target = {"graph_id": "current-project", "node_id": "校对专家"}
    draft = {
        "node_preset": {
            "name": profile["name"], "node_type_id": "agent_node", "source_graph_id": "source-project",
            "fields": {"reasoning_effort": "high"}, "event_rules": {},
        },
        "instruction": "检查错别字", "system_prompt": "保持原意",
    }
    endpoint = f"{url}/{profile['id']}/create-from-draft"
    response = client.post(endpoint, json={"node": target, "draft": draft})
    assert response.status_code == 200, response.text
    created = response.json()
    assert created["graph_id"] == target["graph_id"] and created["node_id"] == target["node_id"]
    config = node_config_service.read_strict(created["config_path"])
    assert config["instruction"] == draft["instruction"] and config["system_prompt"] == draft["system_prompt"]
    assert config["reasoning_effort"] == "high"
    assert client.post(endpoint, json={"node": target, "draft": draft}).status_code == 409
    assert client.get(url).json()["profiles"] == [profile]
    assert not (tmp_path / "graphs" / "source-project").exists()
