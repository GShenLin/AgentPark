import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from src.node_storage.node_session_store import create_session
from src.node_storage.runtime_paths import _get_graphs_dir, _get_uploads_dir
from src.peer_network.connections import Link
from src.peer_network.contracts import PeerGrant
from src.web_backend import WebBackendFacade


PEER = "a" * 64


class LoopbackDataChannel:
    """Exercise both ends of the framed peer RPC without a network connection."""

    readyState = "open"
    bufferedAmount = 0

    def on(self, event, callback):
        if event == "message":
            self.receive = callback

    def send(self, data):
        self.receive(data)


def paired_backend(monkeypatch, tmp_path):
    from src.node_storage.runtime_paths import _get_resource_root
    monkeypatch.setenv("AGENTPARK_RESOURCE_ROOT", _get_resource_root())
    monkeypatch.setenv("AGENTPARK_WORKSPACE_ROOT", str(tmp_path))
    facade = WebBackendFacade()
    app = facade.build()
    core = facade.core
    monkeypatch.setattr(core.graph_runtime, "_ensure_graph_runner", lambda graph_id: None)
    monkeypatch.setattr(core.graph_runtime, "_wake_graph_runner", lambda graph_id: None)
    service = core.peer_api.service
    service.store.grants[PEER] = PeerGrant(peer_id=PEER, name="Test peer")
    service.lan_pairs.rows[PEER] = SimpleNamespace(state="linked", model_dump=lambda **kw: {})
    link = Link("test", None, time.monotonic(), lan=True)
    service.connections.bind(PEER, link, LoopbackDataChannel())
    service.connections.links[PEER] = link
    return app, service


def test_paired_board_uses_live_grants_and_never_becomes_portal_admin(monkeypatch, tmp_path):
    app, service = paired_backend(monkeypatch, tmp_path)
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1234))
    for graph in ("default", "shared"):
        assert client.post(f"/api/graphs/{graph}", json={
            "graph": {"id": graph, "name": graph, "output_routes": {}},
        }).status_code == 200
    assert client.post("/api/nodes/instances", json={
        "node_id": "target", "type_id": "agent_node", "name": "Target", "graph_id": "shared",
    }).status_code == 200

    def board(path, method="GET", expected=200):
        response = client.post(f"/api/peers/{PEER}/call", json={
            "operation": "board_http", "http": {"method": method, "path": "/api/" + path},
        })
        assert response.status_code == 200, response.text
        reply = response.json()
        body = base64.b64decode(reply["body"])
        assert reply["status"] == expected, body
        return json.loads(body)

    access = board("access/status")
    assert access["client_id"] == "peer:" + PEER
    assert not access["is_local_client"] and not access["username_required"]
    board("peers", expected=403)
    board("access/accounts", expected=403)
    board("settings/model-provider", expected=403)
    board("files/write", "POST", expected=403)
    board("system/restart", "POST", expected=403)
    assert board("nodes/instances/target/sessions?graph_id=shared")["sessions"]
    service.store.grants[PEER] = PeerGrant(peer_id=PEER, name="Limited", graph_ids=["shared"])
    bootstrap = board("workspace/bootstrap")
    assert [item["id"] for item in bootstrap["graphs"]] == ["shared"]
    assert bootstrap["startup_graph"]["id"] == "shared"
    board("graphs/default", expected=404)
    board("nodes/instances/configs?graph_id=default", expected=404)
    service.store.grants[PEER] = PeerGrant(peer_id=PEER, name="Viewer", read_only=True)
    assert board("access/status")["device_read_only"]
    board("files/upload", "POST", expected=403)
    board("nodes/instances/target/control?graph_id=shared", "POST", expected=403)
    del service.store.grants[PEER]
    assert client.post(f"/api/peers/{PEER}/call", json={
        "operation": "board_http", "http": {"method": "GET", "path": "/api/access/status"},
    }).status_code == 409


def test_board_opens_a_channel_for_an_online_paired_worker_only_on_initial_read(monkeypatch, tmp_path):
    app, service = paired_backend(monkeypatch, tmp_path)
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1234))
    link = service.connections.links.pop(PEER)
    connect = AsyncMock(side_effect=lambda peer: service.connections.links.update({peer: link}))
    monkeypatch.setattr(service, "connect", connect)

    def request(method, path):
        return client.post(f"/api/peers/{PEER}/call", json={
            "operation": "board_http", "http": {"method": method, "path": path},
        })

    assert request("POST", "/api/nodes/instances/target/control").status_code == 409
    connect.assert_not_awaited()
    assert request("GET", "/api/access/status").json()["status"] == 200
    connect.assert_awaited_once_with(PEER)
    service.connections.links.clear()
    service.lan_pairs.rows.clear()
    assert request("GET", "/api/access/status").status_code == 409
    connect.assert_awaited_once()


def test_native_window_requires_direct_local_origin_and_a_working_peer_board(monkeypatch, tmp_path):
    app, service = paired_backend(monkeypatch, tmp_path)
    launch = Mock()
    monkeypatch.setattr("src.web_backend.peer_api.launch_desktop_window", launch)
    origin = "http://127.0.0.1:8788"
    client = TestClient(app, base_url=origin, client=("127.0.0.1", 1234))
    url = f"/api/peers/{PEER}/open-window"
    assert client.post(url, headers={"origin": "http://localhost:9000"}).status_code == 403
    assert client.post(url, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert client.post("/api/peers/invalid/open-window").status_code == 422
    launch.assert_not_called()
    assert client.post(url, headers={"origin": origin}).json() == {"ok": True}
    launch.assert_called_once_with(8788, [f"--peer-board={PEER}"])
    launch.reset_mock()

    async def old_device(*args, **kwargs):
        raise PermissionError("Board transport requires a cloud browser session.")

    monkeypatch.setattr(service, "board_dispatch", old_device)
    for path, data in (("open-window", None), ("call", {
        "operation": "board_http", "http": {"method": "GET", "path": "/api/access/status"},
    })):
        result = client.post(f"/api/peers/{PEER}/{path}", json=data)
        assert result.status_code == 409
        assert "对方电脑更新并重启" in result.json()["detail"]
    launch.assert_not_called()


def test_paired_board_previews_shared_node_files_while_blocking_secrets_and_unshared_paths(monkeypatch, tmp_path):
    app, service = paired_backend(monkeypatch, tmp_path)
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1234))

    project_dir = tmp_path / "game_project"
    project_dir.mkdir()
    design_doc = project_dir / "Docs" / "spec.md"
    design_doc.parent.mkdir(parents=True)
    design_doc.write_text("# Spec\nhello", encoding="utf-8")

    outside_secret = tmp_path.parent / f"outside_secret_{tmp_path.name}.txt"
    outside_secret.write_text("top-secret", encoding="utf-8")
    auth_secret = tmp_path / ".auth" / "peer-network" / "identity.json"
    auth_secret.parent.mkdir(parents=True, exist_ok=True)
    auth_secret.write_text('{"private_key": "secret"}', encoding="utf-8")
    provider_secret = tmp_path / "config" / "modelProvider.json"
    provider_secret.parent.mkdir(parents=True, exist_ok=True)
    provider_secret.write_text('{"api_key": "secret"}', encoding="utf-8")

    try:
        for graph in ("default", "shared"):
            assert client.post(f"/api/graphs/{graph}", json={
                "graph": {"id": graph, "name": graph, "output_routes": {}},
            }).status_code == 200
        assert client.post("/api/nodes/instances", json={
            "node_id": "target", "type_id": "agent_node", "name": "Target",
            "graph_id": "shared",
        }).status_code == 200
        assert client.post("/api/nodes/instances/target/config?graph_id=shared", json={
            "fields": {"working_path": str(project_dir)},
        }).status_code == 200
        assert client.post("/api/nodes/instances", json={
            "node_id": "private_node", "type_id": "agent_node", "name": "Private",
            "graph_id": "shared",
        }).status_code == 200
        assert client.patch("/api/nodes/instances/private_node/visibility?graph_id=shared",
                            json={"private": True}).status_code == 200
        assert client.post("/api/nodes/instances", json={
            "node_id": "unshared_node", "type_id": "agent_node", "name": "Unshared",
            "graph_id": "default",
        }).status_code == 200

        graphs_dir = _get_graphs_dir()
        node_config = f"{graphs_dir}/shared/target/config.json"
        regular_session = create_session(node_config, "Visible Session")
        group_session = create_session(node_config, "Group Session", group_chat_id="g1")

        tool_image_bytes = b"\xff\xd8\xff\xe0test-jpeg"
        tool_image = (
            f"{graphs_dir}/shared/target/sessions/{regular_session['id']}/tool_images/shot.jpg"
        )
        group_image = (
            f"{graphs_dir}/shared/target/sessions/{group_session['id']}/tool_images/group.jpg"
        )
        private_node_file = f"{graphs_dir}/shared/private_node/note.md"
        unshared_file = f"{graphs_dir}/default/unshared_node/note.md"
        upload_file = f"{_get_uploads_dir()}/message-composer/photo.png"
        groups_db = f"{graphs_dir}/shared/groups.sqlite3"
        draft_file = f"{graphs_dir}/shared/target/composer-draft.json"

        for file_path, payload in (
            (tool_image, tool_image_bytes),
            (group_image, tool_image_bytes),
            (private_node_file, b"private-note"),
            (unshared_file, b"unshared-note"),
            (upload_file, b"\x89PNGupload"),
            (groups_db, b"sqlite"),
            (draft_file, b'{"draft":"secret"}'),
        ):
            from pathlib import Path
            p = Path(file_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(payload)

        def board_raw(full_path, expected=200):
            response = client.post(f"/api/peers/{PEER}/call", json={
                "operation": "board_http", "http": {"method": "GET", "path": full_path},
            })
            assert response.status_code == 200, response.text
            reply = response.json()
            body = base64.b64decode(reply["body"])
            assert reply["status"] == expected, (full_path, reply["status"], body)
            return body, reply["headers"]

        def file_url(endpoint, **params):
            return f"/api/files/{endpoint}?{urlencode(params)}"

        # Writable paired peer scoped to graph_ids=["shared"].
        service.store.grants[PEER] = PeerGrant(peer_id=PEER, name="Scoped", graph_ids=["shared"])

        preview_body, _ = board_raw(file_url("preview", path=tool_image, node_id="target", graph_id="shared"))
        preview = json.loads(preview_body)
        assert preview["kind"] == "image" and preview["can_open_containing_folder"] is False

        raw_body, raw_headers = board_raw(file_url("raw", path=tool_image, node_id="target", graph_id="shared"))
        assert raw_body == tool_image_bytes and raw_headers["content-type"] == "image/jpeg"

        upload_body, _ = board_raw(file_url("raw", path=upload_file, node_id="target", graph_id="shared"))
        assert upload_body == b"\x89PNGupload"
        assert board_raw("/memories/uploads/message-composer/photo.png")[0] == b"\x89PNGupload"
        assert board_raw(f"/memories/shared/target/sessions/{regular_session['id']}/tool_images/shot.jpg")[0] == tool_image_bytes
        board_raw("/memories/default/unshared_node/note.md", expected=404)

        spec_preview = json.loads(board_raw(file_url("preview", path="Docs/spec.md", node_id="target", graph_id="shared"))[0])
        assert spec_preview["kind"] == "text" and spec_preview["content"] == "# Spec\nhello"
        spec_abs = json.loads(board_raw(file_url("preview", path=str(design_doc), node_id="target", graph_id="shared"))[0])
        assert spec_abs["content"] == "# Spec\nhello"
        spec_read = json.loads(board_raw(file_url("read", path="Docs/spec.md", node_id="target", graph_id="shared"))[0])
        assert spec_read["content"] == "# Spec\nhello"

        # Secrets, arbitrary host files, traversal, private stores, drafts, and unshared graphs are rejected.
        board_raw(file_url("read", path=".auth/peer-network/identity.json"), expected=403)
        board_raw(file_url("raw", path=str(auth_secret), node_id="target", graph_id="shared"), expected=403)
        board_raw(file_url("raw", path=str(provider_secret), node_id="target", graph_id="shared"), expected=403)
        board_raw(file_url("raw", path=str(outside_secret), node_id="target", graph_id="shared"), expected=403)
        board_raw(file_url("preview", path=f"../../{outside_secret.name}", node_id="target", graph_id="shared"), expected=403)
        board_raw(file_url("raw", path=unshared_file, node_id="target", graph_id="shared"), expected=404)
        board_raw(file_url("raw", path=groups_db, node_id="target", graph_id="shared"), expected=404)
        board_raw(file_url("raw", path=draft_file, node_id="target", graph_id="shared"), expected=404)

        # Read-only paired peer can still preview/load visible session tool images & uploads,
        # but cannot read private nodes or group-chat sessions.
        service.store.grants[PEER] = PeerGrant(peer_id=PEER, name="Viewer", graph_ids=["shared"], read_only=True)
        ro_preview = json.loads(board_raw(file_url("preview", path=tool_image, node_id="target", graph_id="shared"))[0])
        assert ro_preview["kind"] == "image"
        assert board_raw(file_url("raw", path=tool_image, node_id="target", graph_id="shared"))[0] == tool_image_bytes
        assert board_raw(file_url("raw", path=upload_file, node_id="target", graph_id="shared"))[0] == b"\x89PNGupload"
        board_raw(file_url("raw", path=group_image, node_id="target", graph_id="shared"), expected=404)
        board_raw(file_url("raw", path=private_node_file, node_id="target", graph_id="shared"), expected=404)
    finally:
        if outside_secret.exists():
            outside_secret.unlink()


def test_paired_board_git_workspace_and_graph_scoped_operations(monkeypatch, tmp_path):
    import subprocess

    app, service = paired_backend(monkeypatch, tmp_path)
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1234))

    repo = tmp_path / "git_workspace"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    tracked = repo / "hello.txt"
    tracked.write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "hello.txt"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)
    tracked.write_text("v2\n", encoding="utf-8")

    for graph in ("default", "shared"):
        assert client.post(f"/api/graphs/{graph}", json={
            "graph": {"id": graph, "name": graph, "output_routes": {}},
        }).status_code == 200
    assert client.post("/api/nodes/instances", json={
        "node_id": "target", "type_id": "agent_node", "name": "Target", "graph_id": "shared",
    }).status_code == 200
    assert client.post("/api/nodes/instances/target/config?graph_id=shared", json={
        "fields": {"working_path": str(repo)},
    }).status_code == 200
    assert client.post("/api/nodes/instances", json={
        "node_id": "other", "type_id": "agent_node", "name": "Other", "graph_id": "default",
    }).status_code == 200

    def board_json(path, method="GET", payload=None, expected=200):
        http = {"method": method, "path": path}
        if payload is not None:
            http["headers"] = {"content-type": "application/json"}
            http["body"] = base64.b64encode(json.dumps(payload).encode()).decode()
        response = client.post(f"/api/peers/{PEER}/call", json={"operation": "board_http", "http": http})
        assert response.status_code == 200, response.text
        reply = response.json()
        body = base64.b64decode(reply["body"])
        assert reply["status"] == expected, (method, path, reply["status"], body)
        return json.loads(body)

    service.store.grants[PEER] = PeerGrant(peer_id=PEER, name="Scoped", graph_ids=["shared"])

    status = board_json("/api/nodes/instances/target/git/status?graph_id=shared")
    assert status["is_repo"] is True
    assert any(entry["path"] == "hello.txt" for entry in status["entries"])

    diff = board_json("/api/nodes/instances/target/git/diff?graph_id=shared&path=hello.txt&scope=unstaged")
    assert "+v2" in diff["patch"]

    file_data = board_json("/api/nodes/instances/target/git/file?graph_id=shared&path=hello.txt")
    assert file_data["content"] == "v2\n"

    updated = board_json(
        "/api/nodes/instances/target/git/file?graph_id=shared",
        method="PUT",
        payload={"path": "hello.txt", "content": "v3\n", "expected_sha256": file_data["sha256"]},
    )
    assert updated["content"] == "v3\n"

    staged = board_json(
        "/api/nodes/instances/target/git/action?graph_id=shared",
        method="POST",
        payload={"action": "stage", "paths": ["hello.txt"]},
    )
    assert staged["ok"] is True

    # Other node/graph-scoped workspace APIs work on the shared graph and are isolated from unshared graphs.
    assert "jobs" in board_json("/api/nodes/instances/target/schedules?graph_id=shared")
    assert "processes" in board_json("/api/graphs/shared/harness-processes")
    board_json("/api/nodes/instances/other/git/status?graph_id=default", expected=404)
    board_json("/api/graphs/default/harness-processes", expected=404)

    # Read-only paired peers cannot access Git workspace operations.
    service.store.grants[PEER] = PeerGrant(peer_id=PEER, name="Viewer", graph_ids=["shared"], read_only=True)
    board_json("/api/nodes/instances/target/git/status?graph_id=shared", expected=403)
    board_json(
        "/api/nodes/instances/target/git/action?graph_id=shared",
        method="POST",
        payload={"action": "stage", "path": "hello.txt"},
        expected=403,
    )
