import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi.testclient import TestClient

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
