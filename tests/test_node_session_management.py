import asyncio
import base64
import json
from pathlib import Path
from uuid import uuid4

from src.knowledge.contracts import LibraryConfig
from src.knowledge.ownership import ensure_node, owned_id
from src.knowledge.service import KnowledgeService
from src.node_storage.node_session_store import list_sessions, session_directory
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store
from tests.test_node_knowledge_deposit import append_turn
from tests.test_node_message_queue import queue_app


URL = "/api/nodes/instances/node/sessions"
GRAPH = {"graph_id": "work"}


def create(client, title):
    return client.post(URL, params=GRAPH, json={"title": title}).raise_for_status().json()["id"]


def archive(client, key):
    client.patch(f"{URL}/{key}", params=GRAPH, json={"archived": True}).raise_for_status()


def test_workspace_member_phone_reads_sessions_only_for_visible_agents(queue_app, tmp_path, monkeypatch):
    from src.workspace_accounts import workspace_accounts
    monkeypatch.setattr("src.workspace_accounts.get_workspace_root", lambda: str(tmp_path))
    workspace_accounts.create("reader", "member-test-password", developer=False)
    token = workspace_accounts.login("reader", "member-test-password", "", local=True)
    grant = workspace_accounts.phone_account_grant(token)
    from src.node_storage.node_session_store import create_session
    from src.peer_network.contracts import BoardHttpRequest
    from src.web_backend.peer_board_http import PeerBoardHttp

    from fastapi.testclient import TestClient
    _, app, config = queue_app
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 12345))
    board = PeerBoardHttp(app.state.test_core, app)
    key = create(client, "Ordinary session")
    append_turn(session_directory(config, key), 1)
    archive(client, key)
    group = create_session(config, "Group conversation", group_chat_id="group")["id"]

    def phone(method, suffix="", payload=None, *, read_only=False):
        body = base64.b64encode(json.dumps(payload).encode()).decode() if payload is not None else ""
        response = asyncio.run(board("phone", BoardHttpRequest(
            method=method, path=f"{URL}{suffix}?graph_id=work", body=body,
            headers={"content-type": "application/json"},
        ), workspace_grant=grant, read_only=read_only))
        return response["status"], json.loads(base64.b64decode(response["body"]))

    status, collection = phone("GET")
    assert status == 200
    assert {item["id"] for item in collection["sessions"]} == {"default", key}
    history = f"/{key}/history"
    assert phone("GET", history) == (200, client.get(URL + history, params=GRAPH).raise_for_status().json())
    assert phone("GET", "/default/history")[0] == 200
    assert phone("GET", f"/{group}/history")[0] == 200
    assert phone("GET", f"/{key}/draft")[0] == 200
    selected = create(client, "Continue this session")
    assert phone("PATCH", f"/{selected}", {"title": "Renamed from phone"})[0] == 200
    message = {"text": "Continue here", "trace_id": str(uuid4())}
    endpoint = f"/{selected}/messages"
    assert phone("POST", f"/{key}/messages", message)[0] == 409
    assert phone("POST", f"/{uuid4().hex}/messages", message)[0] == 404
    assert phone("POST", endpoint, {**message, "text": " "})[0] == 422
    assert phone("POST", endpoint, {**message, "source": "cron"})[0] == 422
    deletion = {"kind": "turn", "user_message_id": "user-1"}
    assert phone("POST", history + "/delete", deletion, read_only=True)[0] == 403
    assert phone("POST", f"/{group}/history/delete", deletion)[0] == 404
    for visibility in ("/api/nodes/instances/node/visibility", "/api/graphs/work/visibility"):
        client.patch(visibility, params=GRAPH, json={"private": True}).raise_for_status()
        assert phone("GET")[0] == phone("GET", history)[0] == 200
        assert phone("GET", history, read_only=True)[0] == 404
        client.patch(visibility, params=GRAPH, json={"private": False}).raise_for_status()
    status, deleted = phone("POST", history + "/delete", deletion)
    assert status == 200 and set(deleted["message_ids"]) == {"user-1", "assistant-1"}
    assert phone("GET", history)[1]["messages"] == []
    status, sent = phone("POST", endpoint, message)
    assert status == 200 and sent["session_id"] == selected
    assert phone("POST", endpoint, message)[1]["duplicate"]
    pending, = runtime_state_memory_store.snapshot(config)["pending"]
    assert pending["session_id"] == selected and pending["trace_id"] == message["trace_id"]
    assert pending["_access_role"] == "developer"


def test_board_resumes_the_desktop_session_and_shares_its_draft(queue_app, tmp_path, monkeypatch):
    from src.peer_network.contracts import BoardHttpRequest
    from src.web_backend.peer_board_http import PeerBoardHttp

    client, app, config_path = queue_app
    monkeypatch.setattr("src.workspace_settings.get_startup_graph_cache_path", lambda: str(tmp_path / "startup.json"))
    monkeypatch.setattr("src.web_backend.workspace_conversation_location._location_path", lambda: tmp_path / "conversation.json")
    client.post("/api/graphs/startup/config", json={"graph_id": "work", "graph_name": "Work"}).raise_for_status()
    session_id = create(client, "Shared desktop conversation")
    append_turn(session_directory(config_path, session_id), 1)
    target = {"graph_id": "work", "node_id": "node", "session_id": session_id}
    client.put("/api/workspace/desktop-conversation", json=target).raise_for_status()
    board = PeerBoardHttp(app.state.test_core, app)

    async def on_phone(method, path, payload=None):
        body = base64.b64encode(json.dumps(payload).encode()).decode() if payload is not None else ""
        response = await board("test-phone", BoardHttpRequest(
            method=method, path=path, body=body, headers={"content-type": "application/json"},
        ))
        assert response["status"] == 200, base64.b64decode(response["body"])
        return json.loads(base64.b64decode(response["body"]))

    bootstrap = asyncio.run(on_phone("GET", "/api/workspace/bootstrap"))
    assert bootstrap["desktop_conversation"] == target
    history_url = f"{URL}/{session_id}/history?graph_id=work"
    phone_history = asyncio.run(on_phone("GET", history_url))
    assert phone_history == client.get(history_url).raise_for_status().json()
    assert phone_history["messages"]

    draft_url = f"{URL}/{session_id}/draft?graph_id=work"
    phone_draft = asyncio.run(on_phone("PUT", draft_url, {
        "revision": None, "draft": {"text": "Continue from phone", "attachments": [], "skills": []},
    }))
    assert client.get(draft_url).raise_for_status().json() == phone_draft
    assert phone_draft["draft"]["text"] == "Continue from phone"


def test_relative_moves_survive_reload_and_do_not_change_the_implicit_target(queue_app):
    client, _, path = queue_app
    first, second = create(client, "First"), create(client, "Second")
    move = f"{URL}/default/move"
    client.post(move, params=GRAPH, json={"anchor_id": first, "position": "after"}).raise_for_status()
    assert [row["id"] for row in list_sessions(path)] == [second, first, "default"]
    client.post(move, params=GRAPH, json={"anchor_id": second, "position": "before"}).raise_for_status()
    assert [row["id"] for row in list_sessions(path)] == ["default", second, first]
    archive(client, second)
    assert client.post(move, params=GRAPH, json={"anchor_id": second, "position": "before"}).status_code == 409
    from src.node_storage.node_session_store import resolve_implicit_session
    assert resolve_implicit_session(path)["id"] == "default"


def test_session_deposit_and_archive_clear_are_isolated_and_retryable(queue_app, tmp_path, monkeypatch):
    client, app, path = queue_app
    service = app.state.test_core.knowledge_service
    temporary = KnowledgeService(tmp_path)
    monkeypatch.setattr(service, "catalog", temporary.catalog)
    monkeypatch.setattr(service, "application_sources", temporary.application_sources)
    monkeypatch.setattr(service, "start", lambda: None)
    first, second = create(client, "First"), create(client, "Second")
    directory = session_directory(path)
    append_turn(directory, 0)
    append_turn(session_directory(path, first), 1)
    append_turn(session_directory(path, second), 2)
    endpoint = f"{URL}/{first}/knowledge-deposit"
    owned = ensure_node(tmp_path, directory, "node")
    library = temporary.catalog.create(LibraryConfig(name="Project Notes", source_mode="application"))["id"]
    second_library = temporary.catalog.create(LibraryConfig(name="Archive", source_mode="application"))["id"]
    library_ids = [item["id"] for item in temporary.catalog.list()]
    assert {library, second_library}.issubset({
        item["value"] for item in client.get("/api/knowledge/options").raise_for_status().json()["options"]
    })

    def deposit(target=library):
        return client.post(endpoint, params=GRAPH, json={"library_id": target})

    assert client.post(endpoint, params=GRAPH).status_code == 422
    assert deposit("missing").status_code == 404
    # Default is running in this fixture, while the selected session is idle.
    result = deposit().raise_for_status().json()
    assert result["saved_messages"] == 2
    retry = deposit().raise_for_status().json()
    assert (retry["saved_messages"], retry["skipped_messages"]) == (0, 2)
    assert deposit(second_library).raise_for_status().json()["saved_messages"] == 2
    assert temporary.application_sources.list(owned) == []
    assert owned_id(directory) == owned
    assert [item["id"] for item in temporary.catalog.list()] == library_ids
    source_url = f"/api/knowledge/{library}/application-sources/{result['entry_id']}"
    snapshot = client.get(source_url).raise_for_status().json()
    assert snapshot["title"] == "First"
    assert snapshot["provenance"]["session_id"] == first
    assert [record["id"] for record in snapshot["provenance"]["records"]] == ["user-1", "assistant-1"]
    assert snapshot["live_source"] == {"graph_id": "work", "node_id": "node"}
    archive(client, first)
    append_turn(session_directory(path, first), 3)
    assert deposit().raise_for_status().json()["saved_messages"] == 2

    def clear(*ids):
        return client.post(URL + "/clear-archived", params=GRAPH, json={"session_ids": ids})

    assert clear(first, second).status_code == 409
    assert client.get(f"{URL}/{first}/history", params=GRAPH).json()["messages"]
    runtime_state_memory_store.replace(path, {"state": "idle"})
    archive(client, "default")
    assert clear(first, "default").status_code == 200
    assert clear(first, "default").status_code == 200
    assert [row["id"] for row in list_sessions(path)] == [second]
    assert client.get(f"{URL}/default/history", params=GRAPH).status_code == 404
    assert deposit().status_code == 404
    for key in (first, "default"):
        assert (session_directory(path, key) / "messages.jsonl").read_text(encoding="utf-8") == ""
    assert Path(path).is_file()
    assert "assistant-2" in (session_directory(path, second) / "messages.jsonl").read_text(encoding="utf-8")
    after = client.get(source_url).raise_for_status().json()
    assert after["body"] == snapshot["body"] and after["live_source"] is None
    assert client.post("/api/graphs/work/emit", json={"from_id": "node", "payload": "new input"}).is_success
    assert runtime_state_memory_store.snapshot(path)["pending"][0]["session_id"] not in {"default", first}


def test_group_session_category_partitioning_rename_copy_and_move(queue_app):
    from src.node_storage.node_session_store import create_session, read_session, write_session

    client, app, path = queue_app
    core = app.state.test_core
    runtime_state_memory_store.replace(path, {"state": "idle"})

    manual_prefixed = create(client, "组任务：手动创建的普通会话")
    regular = create(client, "普通对话")

    enqueued_task = core.node_ops.enqueue_session_task(
        "node",
        {"payload": "执行任务", "source": "group_task", "idempotency_key": "gt-1"},
        graph_id="work",
        title="组任务：代码复核",
    )["session_id"]
    enqueued_help = core.node_ops.enqueue_session_task(
        "node",
        {"payload": "组员求助", "source": "group_task_help", "idempotency_key": "gh-1"},
        graph_id="work",
        title="组求助：实机卡点",
    )["session_id"]
    legacy_report = create_session(path, "组汇报：旧版本遗留汇报")["id"]
    legacy_error = create_session(path, "组异常：旧版本遗留异常")["id"]
    legacy_bracket = create_session(path, "[组长任务指派] 任务 ID: abc")["id"]
    # Default session must stay default even if its title begins with a group prefix.
    default_doc = read_session(path, "default")
    default_doc["title"] = "组任务：默认会话测试"
    write_session(path, default_doc)

    def by_id():
        rows = client.get(URL, params=GRAPH).raise_for_status().json()["sessions"]
        return {row["id"]: row for row in rows}

    rows = by_id()
    assert rows["default"]["category"] == "default"
    assert rows[manual_prefixed]["category"] == "default"
    assert rows[regular]["category"] == "default"
    assert rows[enqueued_task]["category"] == "group"
    assert rows[enqueued_help]["category"] == "group"
    assert rows[legacy_report]["category"] == "group"
    assert rows[legacy_error]["category"] == "group"
    assert rows[legacy_bracket]["category"] == "group"

    # Renaming preserves each session's category rather than reclassifying by new title.
    renamed_group = client.patch(f"{URL}/{legacy_report}", params=GRAPH, json={"title": "武轩复盘"}).raise_for_status().json()
    assert renamed_group["category"] == "group"
    renamed_regular = client.patch(f"{URL}/{regular}", params=GRAPH, json={"title": "组汇报：个人笔记"}).raise_for_status().json()
    assert renamed_regular["category"] == "default"

    # Copying a group session creates a regular interactive session.
    runtime_state_memory_store.replace(path, {"state": "idle"})
    copied = client.post(f"{URL}/{enqueued_task}/copy", params=GRAPH).raise_for_status().json()
    assert copied["category"] == "default"

    # Drag/reorder is allowed within group sessions, blocked across regular <-> group partitions.
    assert client.post(
        f"{URL}/{enqueued_task}/move", params=GRAPH, json={"anchor_id": legacy_report, "position": "after"},
    ).status_code == 200
    assert client.post(
        f"{URL}/{enqueued_task}/move", params=GRAPH, json={"anchor_id": regular, "position": "before"},
    ).status_code == 409

    # Archiving moves a group session into the archived partition; restoring brings it back to group.
    archive(client, enqueued_task)
    archive(client, regular)
    assert client.post(
        f"{URL}/{enqueued_task}/move", params=GRAPH, json={"anchor_id": regular, "position": "after"},
    ).status_code == 200
    restored = client.patch(f"{URL}/{enqueued_task}", params=GRAPH, json={"archived": False}).raise_for_status().json()
    assert restored["archived"] is False and restored["category"] == "group"

