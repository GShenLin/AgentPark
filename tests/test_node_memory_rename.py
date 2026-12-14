import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.long_term_memory.jobs import PipelineLease
from src.long_term_memory.store import MemoryStore


@pytest.fixture
def node(monkeypatch, tmp_path):
    import src.web_backend as backend
    from src.node_storage.runtime_paths import _get_graphs_dir

    monkeypatch.setattr("src.runtime_events.event_config_store.event_config_path",
                        lambda: str(tmp_path / "events.json"))

    client = TestClient(backend.create_app(), client=("127.0.0.1", 12345))
    try:
        graph = client.post("/api/graphs/memory-rename", json={"graph": {"id": "memory-rename", "name": "Memory rename"}})
        assert graph.status_code == 200
        response = client.post("/api/nodes/instances", json={
            "node_id": "source", "type_id": "agent_node", "graph_id": "memory-rename",
        })
        assert response.status_code == 200
        yield client, Path(_get_graphs_dir()) / "memory-rename" / "source"
    finally:
        client.close()


def rename(client, name="target"):
    return client.post("/api/nodes/instances/source/rename?graph_id=memory-rename",
                       json={"DisplayName": name})


def test_rename_preserves_memory_owner_notes_and_history(node):
    client, folder = node
    store = MemoryStore(folder, "memory-rename", "source")
    store.add_note("Keep this user preference")
    before = store.state()
    notes = store.notes()
    history = b'{"role":"user","content":"original history"}\n'
    (folder / "messages.jsonl").write_bytes(history)
    response = rename(client)
    assert response.status_code == 200, response.text
    assert response.json()["node_id"] == "source"
    assert folder.is_dir()
    assert not folder.with_name("target").exists()
    assert store.notes() == notes
    assert store.state() == before
    assert (folder / "messages.jsonl").read_bytes() == history
    saved = json.loads((folder / "config.json").read_text(encoding="utf-8"))
    assert saved["DisplayName"] == "target"
    assert "name" not in saved


def test_rename_during_memory_pipeline_keeps_lease_and_owner(node):
    client, folder = node
    store = MemoryStore(folder, "memory-rename", "source")
    lease = PipelineLease(store, 30)
    assert lease.claim()
    try:
        before = store.state()
        response = rename(client)
        assert response.status_code == 200, response.text
        assert store.state() == before
    finally:
        lease.finish()


@pytest.mark.parametrize("graph,node_id", [("wrong-graph", "source"), ("memory-rename", "wrong-node")])
def test_display_rename_does_not_touch_mismatched_memory_owner(node, graph, node_id):
    client, folder = node
    store = MemoryStore(folder, graph, node_id)
    before = store.state()
    response = rename(client)
    assert response.status_code == 200, response.text
    assert folder.is_dir()
    assert store.state() == before


def test_cloned_node_rename_leaves_both_nodes_and_owners_intact(node):
    client, folder = node
    original = MemoryStore(folder, "memory-rename", "source")
    original.add_note("original preference")
    response = client.post("/api/nodes/instances/source/clone?graph_id=memory-rename",
                           json={"new_node_id": "copy"})
    assert response.status_code == 200, response.text
    copied = MemoryStore(folder.with_name("copy"), "memory-rename", "copy")
    before = copied.state()
    original_before = (folder / "config.json").read_bytes()
    for name in ("source", "Display / Name: 中文?"):
        response = client.post("/api/nodes/instances/copy/rename?graph_id=memory-rename",
                               json={"DisplayName": name})
        assert response.status_code == 200, response.text
        assert response.json()["node_id"] == "copy"
        for view in ("full", "board"):
            payload = client.get(f"/api/nodes/instances/configs?graph_id=memory-rename&view={view}").json()
            assert next(n for n in payload["nodes"] if n["node_id"] == "copy")["DisplayName"] == name
        editor = client.get("/api/nodes/instances/copy/config?graph_id=memory-rename&view=editor")
        assert editor.json()["node"]["DisplayName"] == name
        mobile = client.get("/api/mobile/pcs/local/graphs/memory-rename/nodes").json()["nodes"]
        assert next(n for n in mobile if n["id"] == "copy")["name"] == name
    assert copied.state() == before
    assert (folder / "config.json").read_bytes() == original_before


@pytest.mark.parametrize("payload", [{}, {"DisplayName": " "}, {"DisplayName": 42},
                                     {"new_node_id": "target"}, {"DisplayName": "target", "new_node_id": "target"}])
def test_rename_rejects_invalid_display_name_or_identity_mutation(node, payload):
    client, folder = node
    before = (folder / "config.json").read_bytes()
    response = client.post("/api/nodes/instances/source/rename?graph_id=memory-rename", json=payload)
    assert response.status_code == 400
    assert (folder / "config.json").read_bytes() == before
