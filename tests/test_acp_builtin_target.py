"""Canvas integration with the real packaged/source ACP entry point, without model traffic."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.harness import acp_sessions, install_manager
from src.harness.acp_session_state import load_session_meta
from src.harness.config import load_cli_request
from src.harness.contracts import HarnessContext
from src.harness.jobs import HarnessJobs
from src.harness.process_manager import HarnessProcesses
from src.harness.registry import AGENTPARK_ACP, INSTALLATIONS
from src.web_backend import harness_api


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTPARK_WORKSPACE_ROOT", str(tmp_path))
    provider = tmp_path / "config/modelProvider.json"
    monkeypatch.setenv("AGENTPARK_CONFIG_PATH", str(provider))
    _write(provider, {"providers": {
        "one": {"type": "openai", "supportmode": ["chat"], "models": ["a", "b"], "apiKey": "hidden-secret"},
        "two": {"type": "gemini", "supportmode": ["chat"], "model": "next"},
    }})
    _write(tmp_path / "config/agent-creation-defaults.local.json", {"provider_id": "one", "model": "a"})
    _write(tmp_path / "memories/project/Reader/config.json", {
        "type_id": "agent_node", "node_id": "reader", "graph_id": "project",
        "DisplayName": "审阅", "provider_id": "one", "model": "b",
    })
    _write(tmp_path / "memories/default/Other/config.json", {
        "type_id": "agent_node", "node_id": "other", "graph_id": "default",
    })
    return tmp_path


def test_builtin_does_not_require_external_installation_or_updater(workspace, monkeypatch):
    assert AGENTPARK_ACP not in INSTALLATIONS
    monkeypatch.setattr(install_manager, "_probe_version", lambda *_: pytest.fail("external launch"))
    monkeypatch.setattr(install_manager, "file_lease", lambda *_: pytest.fail("external lease"))
    monkeypatch.setattr(install_manager, "check_updates", lambda *_: pytest.fail("npm update check"))
    status = install_manager.check_installation("agentpark", include_updates=True)
    assert status["status"] == "ready" and status["source"] == "builtin"
    assert not status["can_upgrade"] and not status["can_uninstall"]
    assert status["executable_path"] == install_manager.command_argv("agentpark")[0]
    jobs = HarnessJobs()
    for action in ("upgrade", "install", "uninstall"):
        for method in (jobs.start, install_manager.mutate_installation):
            with pytest.raises(ValueError, match="built into"):
                method("agentpark", action)
    assert not jobs.list()


def test_builtin_catalog_is_standalone_and_respects_owner_access(workspace, monkeypatch):
    def local_status(key):
        return install_manager.check_installation(key) if key == "agentpark" else {"status": "missing"}

    monkeypatch.setattr(harness_api, "check_installation", local_status)
    core = SimpleNamespace(access_api=SimpleNamespace(require_developer=lambda _: None))
    domain = harness_api.HarnessApiDomain(core)
    app = FastAPI()
    app.get("/targets")(domain.acp_targets)
    app.post("/controls")(domain.acp_controls)
    config = {"target": "agentpark", "selections": {}}
    params = {"config": config}
    with TestClient(app, client=("192.0.2.99", 8000)) as remote:
        assert remote.get("/targets").json() == {"targets": []}
        assert remote.post("/controls", json=params).status_code == 403
    with TestClient(app, client=("127.0.0.1", 8000)) as owner:
        assert owner.get("/targets").json() == {"targets": [
            {"value": "agentpark", "label": "AgentPark Agent", "status": "ready", "error": ""},
        ]}
        assert owner.post("/controls", json={**params, "graph_id": "/project"}).status_code == 422
        response = owner.post("/controls", json=params)
        assert response.status_code == 200, response.text
        fields = {item["id"]: item for item in response.json()["fields"]}
        assert fields["model"]["current"] == "one/a"
        assert list(fields)[:2] == ["model", "mode"]
        assert "agent" not in fields
        assert "hidden-secret" not in response.text and "node:other" not in response.text
        changed = owner.post("/controls", json={**params, "change": ["model", "one/b"]})
        assert changed.json()["fields"][0]["current"] == "one/b"
    assert not (workspace / "memories/.acp").exists()


def test_external_discovery_does_not_read_any_graph(monkeypatch):
    # Some developers may only see a non-default project. External agents have
    # no access to the local catalog and need no graph lookup at all.
    core = SimpleNamespace(access_api=SimpleNamespace(require_developer=lambda _: None))
    monkeypatch.setattr("src.harness.acp_controls.discover", lambda config, change: [])
    domain = harness_api.HarnessApiDomain(core)
    app = FastAPI()
    app.post("/controls")(domain.acp_controls)
    remote = TestClient(app, client=("192.0.2.99", 8080))
    params = {"config": {"target": "opencode", "selections": {}}}
    assert remote.post("/controls", json=params).json() == {"fields": []}
    assert remote.post("/controls", json={**params, "graph_id": "other"}).status_code == 422


def test_injected_acp_selections_cannot_bypass_catalog_access(tmp_path, monkeypatch):
    from src.web_backend import create_app
    from src.web_backend.access_api import AccessApiDomain

    monkeypatch.setattr(AccessApiDomain, "require_developer", lambda *_: None)
    monkeypatch.setattr(AccessApiDomain, "require_registered_user", lambda *_: {"role": "developer"})
    folder = tmp_path / "memories/default/canvas"
    fields = {"acp_config": {"target": "agentpark", "selections": {"model": "hidden/model"}}}
    _write(folder / "config.json", {"type_id": "acp_agent_node", "node_id": "canvas",
                                   "graph_id": "default", "working_path": "", **fields})
    app = create_app()
    remote = TestClient(app, client=("192.0.2.99", 8080))
    route = "/api/nodes/instances/canvas"
    assert remote.get(route + "/config").json()["node"]["acp_config"]["selections"] == {}
    assert "hidden/model" not in remote.get("/api/nodes/instances/configs").text
    assert remote.post(route + "/config", json={"fields": fields}).status_code == 403
    assert remote.get(route + "/sessions/default/acp-state").status_code == 403
    assert remote.get(route + "/cli-sessions").status_code == 403
    assert remote.post(route + "/cli-sessions/select", json={"session_id": ""}).status_code == 403
    for method in ("run", "run_async"):
        payload = {"node_id": "acp_agent_node", "context": fields, "input": "hello"}
        assert remote.post("/api/nodes/" + method, json=payload).status_code == 403
        payload["context"] = {"graph_id": "default", "node_instance_id": "canvas"}
        assert remote.post("/api/nodes/" + method, json=payload).status_code == 403
    assert not (folder / ".harness").exists()
    owner = TestClient(app, client=("127.0.0.1", 8080))
    assert owner.get(route + "/config").json()["node"]["acp_config"] == fields["acp_config"]


def test_canvas_provider_hint_cannot_create_an_outer_acp_model_binding():
    from src.web_backend import create_app

    client = TestClient(create_app(), client=("127.0.0.1", 8000))
    response = client.get("/api/nodes/templates/acp_agent_node", params={"provider_id": "canvas-provider"})
    assert response.status_code == 200, response.text
    template = response.json()
    for key in ("fields", "schema"):
        assert "acp_config" in template[key]
        assert "provider_id" not in template[key] and "model" not in template[key]


def test_saved_default_marker_is_retired_without_losing_model_or_touching_other_targets(workspace):
    from src.node_storage.node_config_service import node_config_service

    path = workspace / "memories/default/Canvas/config.json"
    selections = {"model": "one/b", "mode": "plan"}
    for target, source in (("agentpark", "new"), ("agentpark", "node:reader"), ("opencode", "new")):
        saved = {**selections, "agent": source}
        _write(path, {"type_id": "acp_agent_node", "acp_config": {"target": target, "selections": saved}})
        original = path.read_bytes()
        config = node_config_service.read_persistent_strict(str(path))["acp_config"]
        if target == "agentpark" and source == "new":
            assert config["selections"] == selections
        else:
            assert config["selections"] == saved
        assert path.read_bytes() == original


def test_builtin_native_session_controls_and_history_survive_resident_changes(workspace):
    node = workspace / "memories/project/Canvas"
    path = node / "config.json"
    config = {"type_id": "acp_agent_node", "node_id": "canvas", "graph_id": "project",
              "acp_config": {"target": "agentpark", "selections": {"model": "one/b"}}}
    _write(path, config)
    context = HarnessContext(str(path), str(node), {"access_role": "developer"})
    manager = HarnessProcesses()
    try:
        manager.execute("acp_agent", context)
        adapter = manager.peek_adapter(node)
        state = adapter.session_state.to_dict()
        sid = state["session_id"]
        assert state["selections"]["model"] == "one/b" and state["commands"]
        assert manager.list("agentpark")[0]["node_id"] == "Canvas"
        edited = manager.run_live_control(
            "acp_agent", context, lambda a: a.set_control("model", "two/next"),
        )
        assert edited["selections"]["model"] == "two/next"
        assert adapter.session_state.selections == edited["selections"]
        assert "reasoning_effort" not in edited["selections"]
        manager.stop(node)
        manager.execute("acp_agent", context)
        restored = manager.peek_adapter(node).session_state.to_dict()
        assert restored["session_id"] == sid and restored["selections"] == edited["selections"]
        manager.stop(node)

        other = node / "sessions" / "copy"
        acp_sessions.fork_acp_session(str(path), config, node, other)
        supported, copied_id, rows = acp_sessions.list_acp_sessions(str(path), config, other)
        assert supported and copied_id != sid and {row["id"] for row in rows} == {sid, copied_id}

        config["acp_config"]["selections"] = {}
        _write(path, config)
        manager.execute("acp_agent", context)
        reset = manager.peek_adapter(node).session_state.to_dict()
        assert reset["session_id"] == sid
        assert "agent" not in reset["selections"] and reset["selections"]["model"] == "one/a"
        manager.stop(node)

        records, cwd, selected = acp_sessions.load_acp_session_history(str(path), config, node, copied_id)
        assert not records and selected.to_dict()["selections"] == edited["selections"]
        acp_sessions.write_acp_selected_session(str(path), config, node, copied_id, cwd, selected)
        assert load_session_meta(load_cli_request("acp_agent", context).state_dir)["session_id"] == copied_id
        manager.execute("acp_agent", context)
        assert manager.peek_adapter(node).session_state.to_dict()["selections"] == edited["selections"]
    finally:
        manager.close_all()
