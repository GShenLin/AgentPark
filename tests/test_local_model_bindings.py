import json
import shutil
import zipfile

from fastapi.testclient import TestClient
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from scripts import migrate_local_model_settings
from src import workspace_settings
from src.config_loader import ConfigLoader
from src.local_model_bindings import expert_models, project_creation_fields
from src.node_storage import profile_storage, runtime_paths
from src.web_backend.facade import WebBackendFacade


def test_two_workspaces_share_behavior_and_keep_their_own_models(tmp_path, monkeypatch):
    roots = [tmp_path / name for name in ("author", "recipient")]
    current = roots[0]
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(current))
    monkeypatch.setattr(profile_storage, "get_workspace_root", lambda: str(current))
    monkeypatch.setattr(runtime_paths, "_get_runtime_root", lambda: str(current))
    monkeypatch.setattr(runtime_paths, "_get_graphs_dir", lambda: str(current / "memories"))
    catalog = {"publisher": {"model": "a", "supportmode": ["chat"]},
               "recipient": {"models": ["b", "c"], "supportmode": ["chat"]}}
    monkeypatch.setattr(ConfigLoader, "get_provider_catalog", lambda _: catalog)
    monkeypatch.setattr(ConfigLoader, "get_provider_config", lambda _, key: catalog[key])
    client = TestClient(WebBackendFacade().build(), client=("127.0.0.1", 12345))
    from src.agent_profile_inference import resolve_agent_profile_inference

    for current, provider, model in zip(roots, ("publisher", "recipient"), ("a", "b")):
        (current / "config").mkdir(parents=True)
        (current / "agent").mkdir()
        (current / "config/config.json").write_text("{}", encoding="utf-8")
        defaults = {"agentNode": {"creationDefaults": {"provider_id": provider, "model": model, "thinking": "enabled"}}}
        result = client.post("/api/settings/defaults", json={"content": json.dumps(defaults)})
        assert result.status_code == 200, result.text
        assert client.get("/api/settings/defaults").json()["data"]["agentNode"] == defaults["agentNode"]
        assert "creationDefaults" not in (current / "config/config.json").read_text()
    current = roots[0]
    profile = client.post("/api/profiles/agents", json={"name": "Reviewer"}).json()["profile"]
    key = profile["id"]
    rel = f"agent/{key}.json"
    local = f"/api/profiles/local-models/{key}"
    assert client.put(local, json={"provider_id": "publisher", "model": "a"}).status_code == 200
    shutil.copyfile(current / rel, roots[1] / rel)
    current = roots[1]
    assert resolve_agent_profile_inference(key).model_id == "b"
    assert not expert_models()
    assert client.put(local, json={"provider_id": "recipient", "model": "unknown"}).status_code == 400
    assert client.put(local, json={"provider_id": "recipient", "model": "c"}).status_code == 200
    current = roots[0]
    draft = {"node_preset": {"name": "Reviewer v2", "node_type_id": "agent_node", "fields": {}},
             "system_prompt": "Report regressions", "instruction": ""}
    assert client.put(f"/api/profiles/agents/{key}", json=draft).status_code == 200
    shutil.copyfile(current / rel, roots[1] / rel)
    current = roots[1]
    resolved = resolve_agent_profile_inference(key)
    assert (resolved.model_id, resolved.system_prompt) == ("c", "Report regressions")
    target = {"graph_id": "test", "node_id": "Reviewer"}
    created = client.post(f"/api/profiles/agents/{key}/create", json=target)
    assert created.status_code == 200, created.text
    from src.node_storage.node_config_service import node_config_service
    cfg = node_config_service.read_strict(created.json()["config_path"])
    assert (cfg["provider_id"], cfg["model"]) == ("recipient", "c")
    assert client.post("/api/profiles/agents/from-node", json={**target, "profile_id": key}).status_code == 200
    assert not {"model", "provider_id"} & json.loads((current / rel).read_text(encoding="utf-8"))["fields"].keys()
    assert client.put(local, json={}).status_code == 200
    applied = client.post(f"/api/profiles/agents/{key}/load", json=target)
    assert applied.status_code == 200, applied.text
    assert applied.json()["config"]["after"]["model"] == "b"
    current = roots[0]
    assert expert_models()[key] == {"provider_id": "publisher", "model": "a"}


def test_migration_preserves_existing_settings_and_can_be_repeated(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_settings, "get_workspace_root", lambda: str(tmp_path))
    (tmp_path / "config").mkdir()
    (tmp_path / "agent").mkdir()
    fields = {"provider_id": "old", "model": "selected", "thinking": "enabled"}
    (tmp_path / "config/config.json").write_text(json.dumps({"agentNode": {"creationDefaults": fields}}))
    preset = tmp_path / "agent/portable.json"
    preset.write_text(json.dumps({"id": "portable", "node_type_id": "agent_node", "fields": fields}))
    assert migrate_local_model_settings.migrate() == 1
    assert project_creation_fields() == fields
    assert expert_models()["portable"] == {"provider_id": "old", "model": "selected"}
    assert json.loads(preset.read_bytes())["fields"] == {"thinking": "enabled"}
    assert migrate_local_model_settings.migrate() == 0


def test_windows_release_omits_both_local_documents(tmp_path, monkeypatch):
    from scripts.windows_update import manifest, publish
    tree = tmp_path / "tree"
    (tree / "config").mkdir(parents=True)
    for name in ("agent-creation-defaults.local.json", "expert-models.local.json", "expert-models.local.json.lock"):
        (tree / "config" / name).write_text("private-local-data")
    for name in (manifest.MAIN, manifest.UPDATER):
        (tree / name).write_text(name)
    key = Ed25519PrivateKey.generate()
    signing = tmp_path / "signing"
    signing.write_bytes(key.private_bytes_raw())
    monkeypatch.setattr(manifest, "PUBLIC_KEY", key.public_key().public_bytes_raw().hex())
    out = tmp_path / "release"
    publish.publish(tree, out, signing, 1, "test", [])
    with zipfile.ZipFile(next(out.glob("*.zip"))) as release:
        assert not any(".local.json" in name for name in release.namelist())
    assert all(obj.read_bytes() != b"private-local-data" for obj in (out / "feed/objects").iterdir())
