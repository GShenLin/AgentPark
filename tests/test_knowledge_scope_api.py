import pytest
from fastapi.testclient import TestClient

from tests.test_node_knowledge import libraries


@pytest.fixture
def api(monkeypatch, libraries):
    import src.web_backend as backend
    catalog, first, second, _ = libraries
    monkeypatch.setattr("src.web_backend.graph_knowledge_api.get_workspace_root", lambda: str(catalog.workspace))
    monkeypatch.setattr("src.web_backend.group_api.get_workspace_root", lambda: str(catalog.workspace))
    client = TestClient(backend.create_app(), client=("127.0.0.1", 50001))
    try:
        response = client.post("/api/graphs/team", json={"graph": {"name": "Team", "output_routes": {}}})
        assert response.status_code == 200, response.text
        yield client, first, second
    finally:
        client.close()


def test_graph_selection_survives_stale_canvas_save_and_copy(api):
    client, first, second = api
    path = "/api/graphs/team/knowledge"
    assert client.get(path).json() == {"knowledge_ids": []}
    response = client.put(path, json={"expected_knowledge_ids": [], "knowledge_ids": [first, second, first]})
    assert response.status_code == 200, response.text
    assert response.json() == {"knowledge_ids": [first, second]}
    # A canvas snapshot loaded before the edit cannot reset the managed selection.
    response = client.post("/api/graphs/team", json={"graph": {
        "name": "Renamed", "knowledge_ids": [], "output_routes": {}, "working_path": "C:/Project"}})
    assert response.status_code == 200, response.text
    assert client.get(path).json()["knowledge_ids"] == [first, second]
    graph = client.get("/api/graphs/team").json()["graph"]
    assert graph["knowledge_ids"] == [first, second]
    assert graph["name"] == "Renamed"
    response = client.patch("/api/graphs/team/visibility", json={"private": True})
    assert response.status_code == 200, response.text
    assert client.get(path).json()["knowledge_ids"] == [first, second]
    response = client.post("/api/graphs/copy", json={"source_graph_id": "team", "graph": {"name": "Copy", "knowledge_ids": []}})
    assert response.status_code == 200, response.text
    assert client.get("/api/graphs/copy/knowledge").json()["knowledge_ids"] == [first, second]
    assert client.put(path, json={"expected_knowledge_ids": [], "knowledge_ids": []}).status_code == 409
    assert client.put(path, json={"expected_knowledge_ids": [first, second], "knowledge_ids": []}).status_code == 200
    assert client.get(path).json()["knowledge_ids"] == []


@pytest.mark.parametrize("invalid", [None, "id", [1], [""], [" id "]])
def test_graph_update_rejects_invalid_contracts(api, invalid):
    client, *_ = api
    response = client.put("/api/graphs/team/knowledge", json={"expected_knowledge_ids": [], "knowledge_ids": invalid})
    assert response.status_code == 422


def test_group_selection_persists_validates_and_detects_conflicts(api):
    client, first, second = api
    node = client.post("/api/nodes/instances", json={"graph_id": "team", "node_id": "Agent", "type_id": "agent_node"})
    assert node.status_code == 200, node.text
    response = client.post("/api/graphs/team/groups", json={"name": "Team",
        "bounds": {"x": 0, "y": 0, "width": 600, "height": 400},
        "members": [{"node_id": "Agent"}], "knowledge_ids": [first]})
    assert response.status_code == 200, response.text
    group = response.json()
    path = f'/api/graphs/team/groups/{group["id"]}'
    response = client.patch(path, json={"expected_revision": group["revision"], "knowledge_ids": [second, second]})
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated["knowledge_ids"] == [second]
    assert client.get(path).json()["knowledge_ids"] == [second]
    assert client.patch(path, json={"expected_revision": group["revision"], "knowledge_ids": []}).status_code == 409
    assert client.patch(path, json={"expected_revision": updated["revision"], "knowledge_ids": ["deleted"]}).status_code == 400
    assert client.patch(path, json={"expected_revision": updated["revision"], "knowledge_ids": None}).status_code == 422
    assert client.patch(path, json={"expected_revision": updated["revision"], "knowledge_ids": []}).json()["knowledge_ids"] == []


def test_graph_missing_library_and_missing_graph_are_rejected(api):
    client, first, _ = api
    assert client.put("/api/graphs/team/knowledge", json={"expected_knowledge_ids": [], "knowledge_ids": ["deleted"]}).status_code == 400
    assert client.put("/api/graphs/missing/knowledge", json={"expected_knowledge_ids": [], "knowledge_ids": [first]}).status_code == 404
    assert client.get("/api/graphs/team/knowledge").json()["knowledge_ids"] == []


def test_graph_and_group_can_remove_deleted_selections_one_at_a_time(api, libraries):
    from src.knowledge.service import KnowledgeService

    client, first, second = api
    catalog, *_ = libraries
    graph = '/api/graphs/team/knowledge'
    assert client.put(graph, json={'expected_knowledge_ids': [], 'knowledge_ids': [first, second]}).status_code == 200
    node = client.post('/api/nodes/instances', json={'graph_id': 'team', 'node_id': 'Agent', 'type_id': 'agent_node'})
    assert node.status_code == 200, node.text
    created = client.post('/api/graphs/team/groups', json={'name': 'Team',
        'bounds': {'x': 0, 'y': 0, 'width': 600, 'height': 400},
        'members': [{'node_id': 'Agent'}], 'knowledge_ids': [first, second]})
    assert created.status_code == 200, created.text
    group = created.json()
    group_url = f'/api/graphs/team/groups/{group["id"]}'
    service = KnowledgeService(catalog.workspace)
    service.delete(first)
    service.delete(second)

    assert client.put(graph, json={'expected_knowledge_ids': [first, second], 'knowledge_ids': [second]}).status_code == 200
    assert client.put(graph, json={'expected_knowledge_ids': [second], 'knowledge_ids': [first, second]}).status_code == 400
    updated = client.patch(group_url, json={'expected_revision': group['revision'], 'knowledge_ids': [second]})
    assert updated.status_code == 200, updated.text
    assert client.patch(group_url, json={'expected_revision': updated.json()['revision'],
                                        'knowledge_ids': [first, second]}).status_code == 400
