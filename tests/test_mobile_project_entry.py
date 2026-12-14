from types import SimpleNamespace

from src.web_backend.mobile_project_entry import latest_project_conversation
from src.node_storage.node_execution_context import resolve_node_storage_paths
from src.node_storage.node_memory_store import append_node_memory_entry
from src.node_storage.node_session_store import create_session, write_session


def test_project_entry_uses_recent_messages_and_skips_archived_and_group_sessions(tmp_path):
    def config_path(node_id, graph_id):
        return str(tmp_path / graph_id / node_id / "config.json")

    def message(node_id, timestamp, session_id="default"):
        paths = resolve_node_storage_paths(config_path(node_id, "work"), session_id)
        append_node_memory_entry(**paths, role="user", message={
            "created_at": timestamp, "parts": [{"type": "text", "text": "Message"}],
        })

    runtime = SimpleNamespace(_node_config_path=config_path)
    nodes = [{"id": "first", "type_id": "agent_node"}, {"id": "second", "type_id": "agent_node"}]
    for node in nodes:
        (tmp_path / "work" / node["id"]).mkdir(parents=True)
    assert latest_project_conversation(runtime, "work", nodes, owner_access=True) is None

    target_path = config_path("second", "work")
    latest = create_session(target_path, "Latest")
    archived = create_session(target_path, "Archived")
    write_session(target_path, {**archived, "archived": True})
    group = create_session(target_path, "Group", group_chat_id="group")
    message("first", "2026-11-30T09:00:00+08:00")
    message("second", "2026-11-30T09:05:00+08:00", latest["id"])
    message("second", "2026-11-30T09:10:00+08:00", archived["id"])
    message("second", "2026-11-30T09:15:00+08:00", group["id"])

    assert latest_project_conversation(runtime, "work", nodes, owner_access=True) == {
        "node_id": "second", "session_id": latest["id"],
    }
    assert latest_project_conversation(runtime, "work", nodes, owner_access=False) == {
        "node_id": "first", "session_id": None,
    }
