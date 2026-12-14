import json
from pathlib import Path

from fastapi.testclient import TestClient

from src.web_backend.facade import WebBackendFacade
from src.node_storage.profile_storage import get_profile


PRESETS = Path(__file__).resolve().parents[1] / "agent"


def test_system_folder_contains_the_three_internal_presets():
    expected = {"ConversationCompaction", "NodeMemoryConsolidation", "NodeMemoryExtraction"}
    members = {p.stem for p in PRESETS.glob("*.json")
               if json.loads(p.read_text(encoding="utf-8")).get("folder") == "System"}
    assert expected <= members


def test_create_folder_move_preset_and_return_to_ungrouped(tmp_path, monkeypatch):
    monkeypatch.setattr("src.node_storage.profile_storage.get_workspace_root", lambda: str(tmp_path))
    directory = tmp_path / "agent"
    directory.mkdir()
    path = directory / "demo.json"
    profile = {"id": "demo", "name": "Demo", "node_type_id": "agent_node", "fields": {"provider_id": "test"}}
    path.write_text(json.dumps(profile), encoding="utf-8")
    client = TestClient(WebBackendFacade().build(), client=("127.0.0.1", 12345))
    catalog = "/api/profiles/agents"
    create = "/api/profiles/agent-folders"
    assert client.get(catalog).json()["folders"] == []
    for name in (" 专家 ", "专家"):
        assert client.post(create, json={"name": name}).json() == {"name": "专家"}
    for value in (None, "", [], 123):
        assert client.post(create, json={"name": value}).status_code == 400
    assert client.get(catalog).json()["folders"] == ["专家"]
    base = {k: v for k, v in profile.items() if k != "id"}
    payload = {"node_preset": {**base, "folder": "专家"}, "instruction": "", "system_prompt": ""}
    assert client.put(catalog + "/demo", json=payload).status_code == 200
    stored = get_profile(str(directory), "demo")
    assert stored["folder"] == "专家" and stored["fields"] == profile["fields"]
    del payload["node_preset"]["folder"]
    assert client.put(catalog + "/demo", json=payload).json()["profile"]["folder"] == "专家"
    payload["node_preset"]["folder"] = None
    assert client.put(catalog + "/demo", json=payload).status_code == 200
    assert "folder" not in json.loads(path.read_text(encoding="utf-8"))
    assert client.get(catalog).json()["folders"] == ["专家"]
