import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.peer_network.contracts import BoardHttpRequest
from src.peer_network.device_chat_store import ChatStore
from src.peer_network.identity import DeviceIdentity
from src.web_backend.access_api import AccessApiDomain
from src.web_backend.device_chat_api import register_device_chat_routes
from src.web_backend.peer_api import PeerApiDomain
from src.web_backend.peer_board_http import PeerBoardHttp
from src.web_backend.workspace_account_api import WorkspaceAccountMiddleware
from src.workspace_accounts import workspace_accounts


def test_mobile_logins_grant_developer_access_for_device_chat_and_settings(tmp_path, monkeypatch):
    monkeypatch.setattr("src.workspace_accounts.get_workspace_root", lambda: str(tmp_path))
    workspace_accounts.create("Operator", "test-operator-password", developer=False)
    session = workspace_accounts.login("Operator", "test-operator-password", "", local=True)
    grant = workspace_accounts.phone_account_grant(session)

    store = ChatStore(tmp_path / "chat", DeviceIdentity(Ed25519PrivateKey.generate()))
    peer_api = PeerApiDomain(SimpleNamespace(access_api=AccessApiDomain()))
    peer_api._service = SimpleNamespace(
        chat=SimpleNamespace(store=store, scope=None, devices={}, changed=asyncio.Event()),
        status=lambda: {"peer_id": store.me},
        call=AsyncMock(return_value={"graphs": []}),
    )
    app = FastAPI()
    app.add_middleware(WorkspaceAccountMiddleware)
    app.get("/api/peers")(peer_api.get_status)
    app.post("/api/peers/{peer_id}/call")(peer_api.call)
    register_device_chat_routes(app, peer_api)
    desktop = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 10000))
    path = "/api/device-chat/profile"
    assert desktop.put(path, json={"avatar": "fox"}).json() == {"avatar": "fox"}
    profile = desktop.get(path)
    assert profile.json() == {"avatar": "fox"}
    assert profile.headers["cache-control"] == "no-store"

    bridge = PeerBoardHttp(peer_api.core, app)

    def mobile(method, path, data=None):
        request = BoardHttpRequest(method=method, path=path)
        if data is not None:
            request = BoardHttpRequest(method=method, path=path, headers={"content-type": "application/json"},
                                       body=base64.b64encode(json.dumps(data).encode()).decode())
        return asyncio.run(bridge("a" * 64, request, workspace_grant=grant))

    target = "f" * 64
    room = store.open_room("a" * 64, [target], {target})

    for developer in (False, True):
        workspace_accounts.update("Operator", developer=developer, password=None)
        result = mobile("GET", path)
        assert result["status"] == 200
        assert json.loads(base64.b64decode(result["body"])) == ({"avatar": "fox"} if not developer else {"avatar": "wave"})
        assert mobile("PUT", path, {"avatar": "wave"})["status"] == 200
        assert mobile("GET", "/api/peers")["status"] == 200
        peer_call = "/api/peers/" + target + "/call"
        assert mobile("POST", peer_call, {"operation": "graphs"})["status"] == 200
        assert mobile("POST", peer_call, {"operation": "remote_workspace"})["status"] == 403
        for path_to_chat in ("directory", "unread", "rooms", f"rooms/{room.id}"):
            assert mobile("GET", f"/api/device-chat/{path_to_chat}")["status"] == 200
        sent = mobile("POST", f"/api/device-chat/rooms/{room.id}/messages",
                      {"id": ("1" if developer else "2") * 32, "text": "from phone", "room_revision": 1})
        assert sent["status"] == 200

    assert desktop.get(path).json() == {"avatar": "wave"}
    assert peer_api.service.call.await_count == 2
    for protected_path in ("/api/device-chat/rooms", "/api/peers"):
        personal_session = asyncio.run(bridge("a" * 64, BoardHttpRequest(method="GET", path=protected_path),
                                              personal_account="b" * 32))
        assert personal_session["status"] == 200
