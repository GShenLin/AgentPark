"""The composer searches only its authorized node's effective workspace."""
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from src.workspace_file_search import FileSearchQuery, FileSearchResult
from tests.test_node_message_queue import queue_app
from tests.test_workspace_file_index import indexes, ready


URL = "/api/nodes/instances/node/file-choices"


def configure(path, **values):
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    Path(path).write_text(json.dumps({**config, **values}), encoding="utf-8")


def test_choices_resolve_node_graph_and_default_workspace(queue_app, indexes, monkeypatch, tmp_path):
    import src.web_backend.node_file_mentions as module
    client, _, path = queue_app
    monkeypatch.setattr(module, "workspace_file_indexes", indexes)
    node_root, graph_root = tmp_path / "node-work", tmp_path / "graph-work"
    for root, filename in ((node_root, "node.txt"), (graph_root, "graph.txt")):
        root.mkdir()
        (root / filename).touch()
        ready(indexes, root)
    graph_config = Path(path).parent.parent / "config.json"
    graph = json.loads(graph_config.read_text(encoding="utf-8"))
    graph_config.write_text(json.dumps({**graph, "working_path": str(graph_root)}), encoding="utf-8")
    configure(path, working_path=str(node_root))
    response = client.get(URL, params={"graph_id": "work", "query": "txt"})
    assert response.status_code == 200, response.text
    assert response.json()["files"][0]["name"] == "node.txt"
    configure(path, working_path="")
    assert client.get(URL, params={"graph_id": "work"}).json()["root"] == str(graph_root)
    graph_config.write_text(json.dumps(graph), encoding="utf-8")
    assert client.get(URL, params={"graph_id": "work"}).json()["root"] == str(Path(path).parent)


def test_file_discovery_requires_developer_and_valid_active_session(queue_app):
    client, app, path = queue_app
    remote = TestClient(app, client=("10.0.0.9", 12345), headers={"X-AgentPark-Client-Id": "remote", "X-AgentPark-Username": "Remote"})
    assert remote.get(URL, params={"graph_id": "work"}).status_code == 403
    assert client.get(URL, params={"graph_id": "work", "session_id": "does-not-exist"}).status_code == 404
    assert client.get(URL, params={"graph_id": "work", "query": "x" * 257}).status_code == 422
    configure(path, working_path="Z:/definitely-missing-workspace")
    assert client.get(URL, params={"graph_id": "work"}).status_code == 422


def test_unconfigured_workspace_uses_the_selected_sessions_storage_directory(queue_app, indexes, monkeypatch):
    import src.web_backend.node_file_mentions as module
    from src.node_storage.node_session_store import create_session, session_directory
    client, _, path = queue_app
    monkeypatch.setattr(module, "workspace_file_indexes", indexes)
    session = create_session(path, "File scope")
    root = session_directory(path, session["id"])
    (root / "session-file.txt").touch()
    ready(indexes, root)
    result = client.get(URL, params={"graph_id": "work", "session_id": session["id"], "query": "session-file"})
    assert result.status_code == 200, result.text
    assert result.json()["root"] == str(root)
    assert result.json()["files"][0]["path"] == str(root / "session-file.txt")


@pytest.mark.parametrize("node_type", ["codex_node", "claude_node"])
def test_cli_nodes_search_their_configured_workspace(queue_app, indexes, monkeypatch, tmp_path, node_type):
    import src.web_backend.node_file_mentions as module
    client, _, path = queue_app
    monkeypatch.setattr(module, "workspace_file_indexes", indexes)
    root = tmp_path / "cli-work"
    root.mkdir()
    (root / "main.py").touch()
    ready(indexes, root)
    configure(path, type_id=node_type, working_path=str(root))
    result = client.get(URL, params={"graph_id": "work", "query": "main"})
    assert result.status_code == 200, result.text
    assert result.json()["files"][0]["path"] == str(root / "main.py")


def test_remote_file_discovery_never_scans_the_server(queue_app, monkeypatch):
    import src.web_backend.node_file_mentions as module
    client, app, path = queue_app
    configure(path, working_path="/remote/work", remote_enabled=True, remote_worker_id="worker-1")

    def local_search(*args):
        raise AssertionError("Remote workspace was searched on the server")

    monkeypatch.setattr(module.workspace_file_indexes, "search", local_search)
    tasks = []
    response = FileSearchResult(root="/remote/work", files=[{"path": "/remote/work/a.py", "relative_path": "a.py", "name": "a.py"}],
                                indexing=False, truncated=False, indexed_count=1)
    service = SimpleNamespace(
        _wait_online=lambda *_: {"capabilities": ["search_workspace_files"]},
        _execute=lambda task: (tasks.append(task), response.model_dump_json())[1],
    )
    app.state.test_core.remote_workspace_api = service
    result = client.get(URL, params={"graph_id": "work", "query": "a.py"})
    assert result.status_code == 200, result.text
    assert result.json()["files"][0]["path"] == "/remote/work/a.py"
    assert tasks[0]["worker_id"] == "worker-1"
    assert tasks[0]["working_path"] == "/remote/work"
    assert tasks[0]["arguments"] == FileSearchQuery(query="a.py").model_dump()
    service._wait_online = lambda *_: {"capabilities": []}
    assert client.get(URL, params={"graph_id": "work"}).status_code == 422
