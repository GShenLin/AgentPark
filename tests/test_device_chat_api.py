import asyncio
import base64
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.peer_network.contracts import BoardHttpRequest
from src.peer_network.device_chat_contracts import FILE_CHUNK, ChatDevice, ChatPacket, Room
from src.peer_network.device_chat_store import ChatStore
from src.web_backend.peer_board_http import PeerBoardHttp


def test_device_chat_translation_checks_access_and_uses_the_configured_doubao_provider(monkeypatch):
    from src.config_loader import ConfigLoader
    from src.providers.doubao_http_transport import DoubaoHttpTransport
    from src.web_backend.device_chat_api import register_device_chat_routes
    from src.web_backend.peer_api import PeerApiDomain

    config = {"type": "doubao", "xApiKey": "test-translation-key"}
    requests = []

    def get_config(self, provider_id):
        assert provider_id == "seed_audio"
        return dict(config)

    def post_json(self, **kwargs):
        requests.append(kwargs)
        return {"code": 20000000, "data": {"translation_list": [{"translation": "你好"}]}}

    monkeypatch.setattr(ConfigLoader, "get_provider_config", get_config)
    monkeypatch.setattr(DoubaoHttpTransport, "_post_json_with_retry", post_json)
    app = FastAPI()
    register_device_chat_routes(app, PeerApiDomain(None))
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1234))
    path = "/api/device-chat/translate"
    payload = {"text": "Hello", "target_language": "zh"}

    assert client.post(path, json=payload, headers={"Origin": "https://unrelated.invalid"}).status_code == 403
    assert client.post(path, json={**payload, "target_language": "invalid"}).status_code == 422
    assert not requests

    response = client.post(path, json=payload)
    assert response.json() == {"translation": "你好"}
    assert response.headers["cache-control"] == "no-store"
    [request] = requests
    assert json.loads(request["payload_json"]) == {"text_list": ["Hello"], "target_language": "zh"}
    assert request["headers"]["X-Api-Resource-Id"] == "volc.speech.mt"
    assert request["dump_bad_request"] is False

    config.pop("xApiKey")
    assert client.post(path, json=payload).status_code == 503
    assert len(requests) == 1


def test_real_board_creates_and_sends_from_device_messages(tmp_path, monkeypatch):
    import src.web_backend as backend
    from src.web_backend import node_runtime
    from src.node_storage import runtime_paths

    resource_root = backend._get_resource_root()
    for module in (backend, node_runtime, runtime_paths):
        monkeypatch.setattr(module, "_get_runtime_root", lambda: str(tmp_path))
        monkeypatch.setattr(module, "_get_resource_root", lambda: resource_root)
    monkeypatch.setattr(runtime_paths, "_get_graphs_dir", lambda: str(tmp_path / "memories"))
    facade = backend.WebBackendFacade()
    app = facade.build()
    core = facade.core
    monkeypatch.setattr(core.graph_runtime, "_ensure_graph_runner", lambda graph_id: None)
    monkeypatch.setattr(core.graph_runtime, "_wake_graph_runner", lambda graph_id: None)
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1234))
    assert client.post("/api/graphs/default", json={"graph": {"id": "default", "name": "Default", "output_routes": {}}}).status_code == 200
    assert client.post("/api/nodes/instances", json={"node_id": "Chat", "type_id": "device_messager_node", "graph_id": "default"}).status_code == 400
    legacy = tmp_path / "memories" / "default" / "Legacy" / "config.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps({"type_id": "device_messager_node", "node_id": "Legacy", "graph_id": "default", "input_num": 0, "output_num": 0}), encoding="utf-8")
    chat = core.peer_api.service.chat
    chat.scope = "a" * 64
    b, c = [char * 64 for char in "bc"]
    chat.devices = {peer: ChatDevice(peer_id=peer, name=peer[0], online=False) for peer in [b, c]}
    path = "/api/device-chat/rooms"
    assert client.post(path, json={"peer_ids": []}).status_code == 422
    assert client.post(path, json={"peer_ids": ["d" * 64]}).status_code == 409
    first = client.post(path, json={"peer_ids": [b]}).json()
    assert client.post(path, json={"peer_ids": [b]}).json() == first
    details = client.get(path + "/" + first["id"]).json()["room"]
    assert set(details["members"]) == {chat.store.me, b}
    assert details["can_manage"] is False
    assert client.patch(path + "/" + first["id"], json={"peer_ids": [c], "revision": 1}).status_code == 409
    message = {"id": "1" * 32, "text": "offline", "room_revision": 1}
    assert client.post(path + "/" + first["id"] + "/messages", json=message).status_code == 200
    second = client.post(path, json={"peer_ids": [c]}).json()
    assert second["id"] != first["id"]
    group = client.post(path, json={"peer_ids": [b, c]}).json()
    updated = client.patch(path + "/" + group["id"], json={"peer_ids": [b], "revision": 1, "name": "Work"}).json()["room"]
    assert updated["id"] == group["id"] and updated["id"] != first["id"]
    assert updated["name"] == "Work" and updated["revision"] == 2 and updated["can_manage"] is True
    assert client.get("/api/device-chat/unread").json() == {"unread": 0, "latest_received": 0}
    assert client.get("/api/device-chat/rooms/" + first["id"]).json()["messages"][0]["deliveries"] == [
        {"error": None, "state": "pending", "target": b}
    ]
    room_path = "/api/device-chat/rooms/" + first["id"]
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/lFcAAAAASUVORK5CYII=")
    files = [{"name": "图.png", "size": len(png)}, {"name": "报价.pdf", "size": 4}]
    attached = {"id": "3" * 32, "attachments": files}
    upload = room_path + "/transfers/" + attached["id"]
    assert client.put(upload, json={"attachments": files}).json() == {"offsets": [0, 0]}
    assert client.post(room_path + "/messages", json=attached).status_code == 409
    binary = {"Content-Type": "application/octet-stream"}
    assert client.put(upload + "/0/0", content=b"x" * (FILE_CHUNK + 1), headers=binary).status_code == 413
    assert client.put(upload + "/0/0", content=png, headers=binary).json() == {"offsets": [len(png), 0]}
    assert client.put(upload + "/1/0", content=b"%PDF", headers=binary).json() == {"offsets": [len(png), 4]}
    assert client.post(room_path + "/messages", json=attached).status_code == 200
    stored = client.get(room_path).json()["messages"][1]
    assert stored["text"] is None
    assert stored["attachments"] == [
        {"position": 0, "name": "图.png", "size": len(png), "preview_type": "image/png"},
        {"position": 1, "name": "报价.pdf", "size": 4, "preview_type": None},
    ]
    downloads = f"{room_path}/attachments/{stored['seq']}"
    preview = client.get(downloads + "/0?preview=true")
    assert preview.content == png and preview.headers["content-type"] == "image/png"
    download = client.get(downloads + "/1")
    assert download.content == b"%PDF"
    assert download.headers["content-type"] == "application/octet-stream"
    assert download.headers["content-disposition"].startswith("attachment; filename*=UTF-8''")
    assert download.headers["x-content-type-options"] == "nosniff"
    part = client.get(downloads + "/1", headers={"Range": "bytes=1-2"})
    assert part.status_code == 206 and part.content == b"PD" and part.headers["content-range"] == "bytes 1-2/4"
    bridge = PeerBoardHttp(core, app)
    reply = asyncio.run(bridge("a" * 64, BoardHttpRequest(method="GET", path=downloads + "/0?preview=true")))
    assert reply["status"] == 200 and base64.b64decode(reply["body"]) == png
    assert reply["headers"]["cross-origin-resource-policy"] == "same-origin"
    assert client.get(downloads + "/1?preview=true").status_code == 415
    assert client.get(downloads.replace(first["id"], second["id"]) + "/0").status_code == 404
    assert client.get(downloads + "/1", headers={"Origin": "https://unrelated.invalid"}).status_code == 403
    assert client.post(room_path + "/messages", json=attached).status_code == 200
    assert client.post(room_path + "/messages", json={**attached, "attachments": files[:1]}).status_code == 409
    for invalid in [{"name": "../图.png", "size": 0}, {"name": "图.png", "size": -1}]:
        assert client.post(room_path + "/messages", json={"id": "4" * 32, "attachments": [invalid]}).status_code == 422
    assert client.post(room_path + "/messages", json={"id": "4" * 32}).status_code == 422
    assert client.post(room_path + "/messages", content=b"x" * 4_100_001,
                       headers={"Content-Type": "application/json"}).status_code == 413
    assert len(client.get(room_path).json()["messages"]) == 2
    assert client.delete(upload).status_code == 200
    assert client.get(room_path).json()["messages"][1]["deliveries"][0]["state"] == "cancelled"
    partial = room_path + "/transfers/" + "5" * 32
    assert client.put(partial, json={"attachments": files}).status_code == 200
    assert client.delete(partial).status_code == 200
    assert client.put(partial + "/0/0", content=png, headers=binary).status_code == 409
    from src.web_backend.retired_chat_nodes import remove_retired_chat_nodes
    remove_retired_chat_nodes(core, tmp_path / "memories")
    remove_retired_chat_nodes(core, tmp_path / "memories")
    assert not legacy.exists()
    assert client.get("/api/device-chat/nodes/default/Legacy").status_code == 404
    assert client.get(downloads + "/1").content == b"%PDF"
    assert client.get("/api/device-chat/directory").status_code == 200
    assert client.put("/api/device-chat/profile", json={"avatar": "fox"}).json() == {"avatar": "fox"}
    assert client.get("/api/device-chat/directory").json()["avatars"][chat.store.me] == "fox"
    assert client.put("/api/device-chat/profile", json={"avatar": "https://unrelated.invalid/avatar"}).status_code == 422
    assert client.get("/api/device-chat/rooms/" + first["id"]).json()["messages"][0]["deliveries"] == [
        {"error": None, "state": "pending", "target": b}
    ]
    assert client.get("/api/device-chat/rooms", headers={"Origin": "https://unrelated.invalid"}).status_code == 403
    remote = TestClient(app, base_url="http://127.0.0.1", client=("192.0.2.10", 1234))
    assert remote.get("/api/device-chat/rooms").status_code == 403
    assert remote.put("/api/device-chat/profile", json={"avatar": "cat"}).status_code == 403

    received = ChatPacket(room=Room.model_validate({key: value for key, value in details.items()
        if key not in ("name", "can_manage")}), id="9" * 32, sender=b, text="new message")
    assert chat.store.receive(received, None).error is None
    activity = client.get("/api/device-chat/unread").json()
    incoming = client.get(room_path).json()["messages"][-1]["seq"]
    assert activity == {"unread": 1, "latest_received": incoming}
    expected_rooms = [{"id": details["id"], "count": 1, "latest": incoming}]
    assert client.get("/api/device-chat/unread?unread_rooms=true").json()["unread_rooms"] == expected_rooms
    assert client.get(path + "?unread_rooms=true").json()["unread_rooms"] == expected_rooms
    assert client.get(path).json()["latest_received"] == incoming
    assert client.put(room_path + "/read", json={"through": incoming}).status_code == 200
    assert client.get("/api/device-chat/unread").json() == {"unread": 0, "latest_received": incoming}
    assert client.get("/api/device-chat/unread?unread_rooms=true").json()["unread_rooms"] == []
    assert chat.store.metadata.receipt_targets(chat.scope) == {b}

    # Older stores cleared unread locally without keeping a receipt to send.
    chat.store.metadata.complete_receipt([incoming])
    with chat.store.connect(write=True) as db:
        db.execute("PRAGMA user_version=0")
    restored = ChatStore(chat.store.path, chat.store.identity)
    assert restored.metadata.next_receipt(chat.scope, b)[0] == [incoming]
    restored.metadata.complete_receipt([incoming])
    assert not ChatStore(chat.store.path, chat.store.identity).metadata.receipt_targets(chat.scope)

    recall_path = room_path + "/messages/" + attached["id"] + "/recall"
    assert remote.post(recall_path).status_code == 403
    assert client.post(recall_path, headers={"Origin": "https://unrelated.invalid"}).status_code == 403
    assert client.post(room_path + "/messages/" + received.id + "/recall").status_code == 404
    reply = asyncio.run(bridge("a" * 64, BoardHttpRequest(method="POST", path=recall_path)))
    assert reply["status"] == 200
    assert client.post(recall_path).status_code == 200
    recalled = client.get(room_path).json()["messages"][1]
    assert recalled["recalled"] and recalled["recall_pending"] == 1
    assert recalled["text"] is None and recalled["attachments"] == []
    assert client.get(downloads + "/1").status_code == 404
    assert remote.delete(room_path).status_code == 403
    assert client.delete(room_path, headers={"Origin": "https://unrelated.invalid"}).status_code == 403
    assert client.delete(path + "/" + "0" * 64).status_code == 404
    reply = asyncio.run(bridge("a" * 64, BoardHttpRequest(method="DELETE", path=room_path)))
    assert reply["status"] == 200 and json.loads(base64.b64decode(reply["body"])) == first
    assert client.delete(room_path).json() == first
    assert client.get(room_path).status_code == 404
    assert client.get(downloads + "/0").status_code == 404
    assert {item["room"]["id"] for item in client.get(path).json()["rooms"]} == {second["id"], group["id"]}
    assert client.post(path, json={"peer_ids": [b]}).json() == first
    assert client.get(room_path).json()["messages"] == []
