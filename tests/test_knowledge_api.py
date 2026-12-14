import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.knowledge.contracts import LibraryConfig
from src.knowledge.ownership import ensure_graph, owned_id
from src.knowledge.service import KnowledgeService
from src.knowledge.skill import execute
from src.provider_api_key_store import add_api_key_alias, api_key_store_path
from src.web_backend.knowledge_api import register_knowledge_routes


@pytest.fixture
def setup(tmp_path, monkeypatch):
    service = KnowledgeService(tmp_path)
    monkeypatch.setattr("src.node_storage.runtime_paths._get_graphs_dir", lambda: str(tmp_path / "graphs"))
    app = FastAPI()
    register_knowledge_routes(app, service)
    folder = tmp_path / "notes"
    folder.mkdir()
    add_api_key_alias(api_key_store_path(str(tmp_path)), name="shared-key", api_key="example-secret")
    config = LibraryConfig(name="test", folder=str(folder), embedding_url="http://localhost:1234/v1",
                           embedding_model="local", dimensions=8, api_key_alias="shared-key", allow_mcp=True)
    yield service, app, config
    service.close()


def test_api_owner_gate_secret_retention_and_validation(setup):
    service, app, config = setup
    remote = TestClient(app, client=("192.0.2.1", 5000))
    assert remote.get("/api/knowledge").status_code == 403
    local = TestClient(app, client=("127.0.0.1", 5000))
    created = local.post("/api/knowledge", json=config.model_dump())
    assert created.status_code == 200
    key = created.json()["id"]
    assert "example-secret" not in created.text
    assert "example-secret" not in local.get("/api/knowledge").text
    assert created.json()["api_key_alias"] == "shared-key"
    assert "example-secret" not in service.catalog.path.read_bytes().decode("utf-8", errors="ignore")
    payload = {**config.model_dump(), "name": "changed", "api_key_alias": None, "retry_interval_seconds": 12}
    assert local.put(f"/api/knowledge/{key}", json=payload).status_code == 200
    assert service.catalog.get(key).api_key_alias == "shared-key"
    assert service.catalog.get(key).retry_interval_seconds == 12
    assert local.get("/api/knowledge").json()["libraries"][0]["retry_interval_seconds"] == 12
    changed = local.put(f"/api/knowledge/{key}", json={**payload, "dimensions": 16})
    assert changed.status_code == 200
    assert changed.json()['index_changed'] is True
    assert local.post(f"/api/knowledge/{key}/search", json={"query": "cats", "limit": 999}).status_code == 422
    assert local.get(f"/api/knowledge/{key}/documents?limit=100000").status_code == 422


def test_owned_library_rename_and_live_node_notes(setup):
    service, app, _ = setup
    graph = service.catalog.workspace / "graphs" / "team"
    node = graph / "agent-folder"
    node.mkdir(parents=True)
    (node / "config.json").write_text(json.dumps({"type_id": "agent_node", "node_id": "agent"}), encoding="utf-8")

    def set_note(note):
        (graph / "config.json").write_text(json.dumps({"name": "Team", "node_notes": {"agent": note}}), encoding="utf-8")

    set_note("  战斗资料  ")
    ensure_graph(service.catalog.workspace, graph)
    graph_key, key = owned_id(graph), owned_id(node)
    path = f"/api/knowledge/{key}/name"
    with TestClient(app, client=("127.0.0.1", 5000)) as client:
        def listed():
            response = client.get("/api/knowledge")
            assert response.status_code == 200, response.text
            return {item["id"]: item for item in response.json()["libraries"]}

        before = listed()
        assert before[key]["node_note"] == "战斗资料"
        assert "node_note" not in before[graph_key]
        assert before[key]["index_configured"] is False
        assert client.patch(path, json={"name": "  战斗系统  "}).json() == {"name": "战斗系统"}
        ensure_graph(service.catalog.workspace, graph)
        set_note("招式和状态树")
        assert listed()[key] == {**before[key], "name": "战斗系统", "node_note": "招式和状态树"}
        set_note("")
        assert "node_note" not in listed()[key]
        assert not service.catalog.directory(key).exists()
        assert client.patch(path, json={"name": " "}).status_code == 422
        assert client.patch(path, json={"name": "x" * 121}).status_code == 422
        assert client.patch(path, json={"name": "Valid", "embedding_model": "override"}).status_code == 422
        assert client.patch("/api/knowledge/missing/name", json={"name": "Valid"}).status_code == 404
    with TestClient(app, client=("192.0.2.1", 5000)) as remote:
        assert remote.patch(path, json={"name": "Not owner"}).status_code == 403


def test_rename_during_indexing_preserves_config_and_generation(setup, monkeypatch):
    from src.knowledge.vectors import VectorIndex

    service, app, config = setup
    key = service.catalog.create(config)["id"]
    store = service.store(key, initialize=True)
    with store.connect() as db:
        db.execute("UPDATE job SET status='running'")
    bind = VectorIndex.bind_empty_dimensions
    with TestClient(app, client=("127.0.0.1", 5000)) as client:
        def rename_then_bind(directory, dimensions):
            response = client.patch(f"/api/knowledge/{key}/name", json={"name": "New name"})
            assert response.status_code == 200, response.text
            bind(directory, dimensions)

        monkeypatch.setattr(VectorIndex, "bind_empty_dimensions", staticmethod(rename_then_bind))
        updated = service.catalog.bind_dimensions(key, 16)
        assert updated.name == "New name"
        assert service.catalog.get(key) == config.model_copy(update={"name": "New name", "dimensions": 16})
        assert service.catalog.list()[0]["index_generation"] == 0
        assert store.status()["status"] == "running"


def test_real_spawned_worker_and_restart_recovery(setup):
    service, app, config = setup
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            requests.append((self.path, self.headers.get("Authorization")))
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if body['input'] == ['rejectmodel']:
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":{"code":"model_unavailable"}}')
                return
            result = {"data": [{"index": index, "embedding": [1.0, 0.2, 0.1, 0, 0, 0, 0, 0]}
                               for index, _ in enumerate(body["input"])]}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        config = config.model_copy(update={"embedding_url": f"http://127.0.0.1:{server.server_port}/v1/embeddings"})
        from pathlib import Path
        (Path(config.folder) / "a.md").write_text("cats and knowledge and rejectmodel", encoding="utf-8")
        key = service.catalog.create(config)["id"]
        from src.knowledge.scanner import begin_scan
        store = service.store(key, initialize=True)
        begin_scan(store)
        # Simulate a previous process disappearing while its persisted task was running.
        with store.connect() as db:
            db.execute("UPDATE job SET status='running'")
        service.start()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            status = store.status()
            if status["status"] in {"completed", "failed"}:
                break
            time.sleep(0.1)
        assert status["status"] == "completed", status
        client = TestClient(app, client=("127.0.0.1", 5000))
        result = client.post(f"/api/knowledge/{key}/search", json={"query": "feline"})
        assert result.status_code == 200, result.text
        assert result.json()["matches"][0]["path"] == "a.md"
        assert result.json()["partial"] is False
        assert client.post(f"/api/knowledge/{key}/test").json() == {"ok": True, "dimensions": 8}
        assert execute(service.catalog.workspace, {"action": "search", "library_id": key, "query": "feline"}, library_ids=(key,))["matches"]
        assert len(requests) == 5  # dimension detection, worker batch, API search, connection test, Skill search
        assert all(path == "/v1/embeddings" and auth == "Bearer example-secret" for path, auth in requests)
        # Moving the same model to another endpoint must retain the indexed data.
        before = store.status()
        updated = client.put(f"/api/knowledge/{key}", json={
            **config.model_dump(), "embedding_url": f"http://127.0.0.1:{server.server_port}/moved/v1/",
            "api_key_alias": None,
        })
        assert updated.status_code == 200, updated.text
        assert updated.json()["id"] == key
        assert store.status() == before
        result = client.post(f"/api/knowledge/{key}/search", json={"query": "feline", "mode": "semantic"})
        assert result.status_code == 200, result.text
        assert result.json()["matches"][0]["path"] == "a.md"
        assert requests[-1] == ("/moved/v1/embeddings", "Bearer example-secret")
        url = f"/api/knowledge/{key}/search"
        failed = client.post(url, json={"query": "rejectmodel"})
        assert failed.status_code == 502, failed.text
        assert "model_unavailable" in failed.json()['detail']
        assert client.post(url, json={"query": "rejectmodel", "mode": "keyword"}).json()['matches']
    finally:
        service.close()
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("state", ["queued", "running", "stopping"])
def test_endpoint_update_requires_idle_worker(setup, state):
    service, app, config = setup
    key = service.catalog.create(config)["id"]
    with service.store(key, initialize=True).connect() as db:
        db.execute("UPDATE job SET status=?", (state,))
    client = TestClient(app, client=("127.0.0.1", 5000))
    response = client.put(f"/api/knowledge/{key}", json={
        **config.model_dump(), "embedding_url": "http://localhost:5678/v1",
    })
    assert response.status_code == 409
    assert service.catalog.get(key).embedding_url == config.embedding_url


def test_single_workspace_writer_lease(setup):
    service, _, _ = setup
    service.start()
    other = KnowledgeService(service.catalog.workspace)
    with pytest.raises(RuntimeError, match="另一个"):
        other.start()
    service.close()
    other.start()
    other.close()
