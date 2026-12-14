import asyncio
import base64
import json
import time
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from src.peer_network.contracts import BoardHttpRequest, PeerCall, PortalTicket, WorkspacePortalTicket
from src.peer_network.identity import DeviceIdentity, verify
from src.peer_network.portal_auth import COOKIE as PORTAL_COOKIE, PHONE_BINDING_SECONDS
from src.peer_network.portal_sign_in import SignInCode, issue_binding_code, issue_sign_in_code
from src.peer_network.service import PeerNetworkService
from src.peer_network.signaling import create_signaling_app
from src.peer_network.enrollment import DeviceAdmissions
from src.web_backend.access_api import AccessApiDomain
from src.web_backend.peer_api import PeerApiDomain
from src.web_backend.peer_board_http import PeerBoardHttp, allowed_board_request
from src.web_backend.workspace_account_api import COOKIE as WORKSPACE_COOKIE, WorkspaceAccountMiddleware
from src.workspace_accounts import workspace_accounts

TOKEN = "test-device-access-token-" * 3
PASSWORD = "test-portal-admin-password"
BASE = "http://127.0.0.1"


def register_device(ws, identity, name="My PC", portal_board=True):
    challenge = ws.receive_json()["challenge"]
    metadata = {"display_name": name, "portal_board": portal_board, "stun_urls": []}
    ws.send_json({"public_key": identity.public_key, **metadata,
                  "signature": identity.sign({"challenge": challenge, **metadata})})
    return ws.receive_json()


def test_portal_requires_admin_and_lists_only_current_device_connections(tmp_path):
    (tmp_path / "index.html").write_text("<html><head></head><body>App</body></html>", encoding="utf-8")
    admissions = DeviceAdmissions()
    app = create_signaling_app(admissions=admissions, portal_password=PASSWORD, web_root=tmp_path)
    with TestClient(app, base_url=BASE) as client:
        assert 'name="agentpark-portal"' in client.get("/").text
        assert client.get("/portal/api/devices").status_code == 401
        assert client.get("/portal/api/admin/devices").status_code == 401
        assert client.post("/portal/api/login", json={"password": PASSWORD}).status_code == 403
        response = client.post("/portal/api/login", headers={"origin": BASE}, json={"password": PASSWORD})
        assert response.status_code == 204
        assert "HttpOnly" in response.headers["set-cookie"]
        assert client.get("/portal/api/devices").json()["devices"] == []
        device = DeviceIdentity(Ed25519PrivateKey.generate())
        with client.websocket_connect("/connect") as ws:
            register_device(ws, device)
            directory = client.get("/portal/api/devices").json()
            assert directory["devices"] == directory["enrollments"] == []
            assert client.get("/portal/api/enrollments").json()["devices"] == []
            listing = client.get("/portal/api/admin/devices").json()["devices"]
            assert len(listing) == 1 and listing[0]["peer_id"] == device.peer_id
            assert listing[0]["name"] == "My PC" and listing[0]["connected_at"]
            assert TOKEN not in json.dumps(listing)
            assert client.get("/board/" + device.peer_id).status_code == 200
        assert client.get("/portal/api/devices").json()["devices"] == []
        assert client.post("/portal/api/logout", headers={"origin": BASE}).status_code == 204
        assert client.get("/portal/api/devices").status_code == 401


def test_portal_account_login_validates_device_center_username_and_password():
    app = create_signaling_app(portal_password=PASSWORD, portal_username="test-owner")
    headers = {"origin": BASE}
    with TestClient(app, base_url=BASE) as client:
        path = "/portal/api/account-login"
        assert client.post(path, headers=headers, json={"password": PASSWORD}).status_code == 400
        assert client.post(path, headers=headers, json={"username": "admin", "password": PASSWORD}).status_code == 401
        assert client.post(path, headers=headers, json={"username": "test-owner", "password": "wrong"}).status_code == 401
        assert client.post(path, json={"username": "test-owner", "password": PASSWORD}).status_code == 403
        assert client.post(path, headers=headers, json={"username": "test-owner", "password": PASSWORD}).status_code == 204
        response = client.get("/portal/api/devices")
        assert response.status_code == 200
        assert len(response.headers["x-agentpark-history-scope"]) == 64
        assert int(response.headers["x-agentpark-history-expires"]) > time.time()


def test_phone_sign_in_codes_are_issued_for_the_current_desktop_account(tmp_path, monkeypatch):
    monkeypatch.setattr("src.workspace_accounts.get_workspace_root", lambda: str(tmp_path))
    workspace_accounts.ensure_device_account("This computer")
    workspace_accounts.create("Operator", "operator-test-value", developer=False)
    device, coordinator = (DeviceIdentity(Ed25519PrivateKey.generate()) for _ in range(2))
    settings = SimpleNamespace(server_ip="192.0.2.1", portal_board=True)
    domain = PeerApiDomain(SimpleNamespace())
    domain._service = SimpleNamespace(coordinator_connected=True, enrollment_state="approved", identity=device,
                                      coordinator_public_key=coordinator.public_key, store=SimpleNamespace(settings=settings))
    app = FastAPI()
    app.add_middleware(WorkspaceAccountMiddleware)
    path = "/api/peers/phone-sign-in"
    app.post(path)(domain.phone_sign_in)
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 50000)) as client:
        assert client.post(path, headers={"origin": "https://unrelated.example"}).status_code == 401
        response = client.post(path, headers={"origin": BASE})
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        payload = response.json()
        assert payload["peer_id"] == device.peer_id and payload["server_ip"] == settings.server_ip
        issuer, proof = SignInCode.verify(payload["code"], coordinator.peer_id, time.time())
        assert issuer == device.peer_id
        assert workspace_accounts.authenticate_phone_grant(proof.workspace_grant).username == "This computer"
        refresh = client.post(path, headers={"origin": BASE}).raise_for_status().json()
        _, refreshed = SignInCode.verify(refresh["code"], coordinator.peer_id, time.time())
        assert refreshed.workspace_grant == proof.workspace_grant and refreshed.nonce != proof.nonce
        token = workspace_accounts.login("Operator", "operator-test-value", "", local=True)
        client.cookies.set(WORKSPACE_COOKIE, token)
        assert client.post(path + "?purpose=bind", headers={"origin": BASE}).status_code == 403
        signed_in = client.post(path, headers={"origin": BASE}).raise_for_status().json()
        _, proof = SignInCode.verify(signed_in["code"], coordinator.peer_id, time.time())
        assert workspace_accounts.authenticate_phone_grant(proof.workspace_grant).username == "Operator"
        workspace_accounts.logout(token)
        assert client.post(path, headers={"origin": BASE}).status_code == 401
        client.cookies.clear()
        settings.portal_board = False
        assert client.post(path, headers={"origin": BASE}).status_code == 409
    with TestClient(app, base_url=BASE, client=("192.0.2.8", 50000)) as client:
        client.cookies.set(WORKSPACE_COOKIE, workspace_accounts.login("Operator", "operator-test-value", ""))
        assert client.post(path, headers={"origin": BASE}).status_code == 403


def test_portal_qr_login_expires_once_and_is_scoped_to_issuing_account_and_computer(tmp_path, monkeypatch):
    from src.peer_network import portal_auth, portal_sign_in

    coordinator, owner, other, browser, unrelated_coordinator = (DeviceIdentity(Ed25519PrivateKey.generate()) for _ in range(5))
    admissions = DeviceAdmissions(tmp_path / "devices.json")
    for device in (owner, other):
        admissions.request(device.peer_id, "Approved PC", "127.0.0.1")
    app = create_signaling_app(admissions=admissions, portal_password=PASSWORD, signing_identity=coordinator)
    headers = {"origin": BASE}
    grant = "a" * 32
    good_code = issue_sign_in_code(owner, coordinator.public_key, grant)
    wrong_audience = issue_sign_in_code(owner, unrelated_coordinator.public_key, grant)
    with monkeypatch.context() as clock:
        now = time.time()
        clock.setattr(portal_sign_in, "time", SimpleNamespace(time=lambda: now - 121))
        expired = issue_sign_in_code(owner, coordinator.public_key, grant)
    with TestClient(app, base_url=BASE) as client:
        path = "/portal/api/workspace-qr-login"
        assert client.post(path, headers=headers, json={"code": good_code}).status_code == 409
        with client.websocket_connect("/connect") as first, client.websocket_connect("/connect") as second:
            register_device(first, owner)
            register_device(second, other)
            for invalid in (expired, wrong_audience, good_code[:-10] + "x" * 10, issue_binding_code(owner, coordinator.public_key)):
                assert client.post(path, headers=headers, json={"code": invalid}).status_code == 401
            assert client.post(path, json={"code": good_code}).status_code == 403
            response = client.post(path, headers=headers, json={"code": good_code})
            assert response.json() == {"device_id": owner.peer_id}
            assert "HttpOnly" in response.headers["set-cookie"]
            assert f"Max-Age={PHONE_BINDING_SECONDS}" in response.headers["set-cookie"]
            phone_token = client.cookies[PORTAL_COOKIE]
            assert client.post(path, headers=headers, json={"code": good_code}).status_code == 401
            for listing in ("devices", "enrollments"):
                assert [device["peer_id"] for device in client.get(f"/portal/api/{listing}").json()["devices"]] == [owner.peer_id]
            assert client.get("/portal/api/devices").json()["bound_device_id"] == owner.peer_id
            assert client.get("/portal/api/admin/devices").status_code == 403
            assert client.get("/portal/api/pairings").status_code == 403
            assert client.put("/portal/api/pairings", headers=headers, json={
                "first": owner.peer_id, "second": other.peer_id, "linked": True}).status_code == 403
            assert client.put(f"/portal/api/enrollments/{other.peer_id}", headers=headers, json={"state": "rejected"}).status_code == 404
            with client.websocket_connect("ws://127.0.0.1/portal/connect", headers=headers) as visitor:
                challenge = visitor.receive_json()["challenge"]
                visitor.send_json({"public_key": browser.public_key, "signature": browser.sign({"challenge": challenge})})
                assert visitor.receive_json()["kind"] == "ready"
                visitor.send_json(browser.signal("offer", other.peer_id, "a" * 32, "inaccessible"))
                assert visitor.receive_json()["kind"] == "error"
                visitor.send_json(browser.signal("offer", owner.peer_id, "b" * 32, "allowed"))
                ticket = WorkspacePortalTicket.model_validate(first.receive_json()["ticket"])
                verify(coordinator.public_key, ticket.signature, ticket.model_dump(exclude={"signature"}))
                assert ticket.target == owner.peer_id and ticket.workspace_grant == grant
            qr_scope = client.get("/portal/api/devices").headers["x-agentpark-history-scope"]
            assert client.post("/portal/api/account-login", headers=headers, json={"username": "admin", "password": PASSWORD}).status_code == 204
            account_listing = client.get("/portal/api/devices")
            assert account_listing.json()["bound_device_id"] is None
            assert account_listing.json()["devices"] == account_listing.json()["enrollments"] == []
            assert account_listing.headers["x-agentpark-history-scope"] != qr_scope
    restarted = create_signaling_app(admissions=admissions, signing_identity=coordinator)
    with TestClient(restarted, base_url=BASE) as client, client.websocket_connect("/connect") as ws:
        register_device(ws, owner)
        assert client.post(path, headers=headers, json={"code": good_code}).status_code == 401
        with monkeypatch.context() as clock:
            now = time.time()
            clock.setattr(portal_auth, "time", SimpleNamespace(time=lambda: now + 4 * 86400))
            client.cookies.set(PORTAL_COOKIE, phone_token)
            restored = client.get("/portal/api/devices").raise_for_status()
            assert restored.json()["bound_device_id"] == owner.peer_id
            assert restored.headers["x-agentpark-history-scope"] == qr_scope
            assert f"Max-Age={PHONE_BINDING_SECONDS}" in restored.headers["set-cookie"]
            clock.setattr(portal_auth, "time", SimpleNamespace(time=lambda: now + PHONE_BINDING_SECONDS + 86400))
            assert client.get("/portal/api/devices").json()["bound_device_id"] == owner.peer_id
            assert client.post("/portal/api/logout", headers=headers).status_code == 204
            client.cookies.clear()
            client.cookies.set(PORTAL_COOKIE, phone_token)
            assert client.get("/portal/api/devices").status_code == 401
            client.cookies.clear()
        fresh_code = issue_sign_in_code(owner, coordinator.public_key, "c" * 32)
        assert client.post(path, headers=headers, json={"code": fresh_code}).status_code == 200


def test_workspace_phone_ticket_uses_the_live_account_role_and_revokes_on_password_change(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr("src.workspace_accounts.get_workspace_root", lambda: str(tmp_path))
    workspace_accounts.create("Operator", "operator-test-value", developer=False)
    cookie = workspace_accounts.login("Operator", "operator-test-value", "", local=True)
    grant = workspace_accounts.phone_account_grant(cookie)
    app = FastAPI()
    app.add_middleware(WorkspaceAccountMiddleware)
    app.get("/api/access/status")(AccessApiDomain().get_status)

    @app.get("/api/settings/model-provider")
    async def providers():
        return {"ok": True}

    bridge = PeerBoardHttp(SimpleNamespace(), app)
    service = PeerNetworkService(tmp_path / "device", bridge)
    service.board_dispatch = bridge
    service.store.settings.portal_board = True
    service.connections.accept = AsyncMock()
    coordinator, browser = (DeviceIdentity(Ed25519PrivateKey.generate()) for _ in range(2))
    service.coordinator_public_key = coordinator.public_key
    ticket = dict(browser_id=browser.peer_id, target=service.identity.peer_id, session_id="b" * 32,
                  expires_at=int(time.time()) + 300, workspace_grant=grant)
    asyncio.run(service.accept_portal({
        "ticket": {**ticket, "signature": coordinator.sign(ticket)},
        "signal": browser.signal("offer", service.identity.peer_id, "b" * 32, "test-offer"),
    }))

    async def request(path):
        return await service.dispatch_portal(browser.peer_id, PeerCall(
            operation="board_http", http=BoardHttpRequest(method="GET", path=path),
        ))

    status = asyncio.run(request("/api/access/status"))
    body = json.loads(base64.b64decode(status["body"]))
    assert status["status"] == 200 and body["username"] == "Operator" and body["managed_account"]
    assert body["is_developer"] and not body["is_direct_desktop"]
    settings_path = "/api/settings/model-provider"
    assert asyncio.run(request(settings_path))["status"] == 200
    workspace_accounts.update("Operator", developer=True, password=None)
    assert asyncio.run(request(settings_path))["status"] == 200
    workspace_accounts.update("Operator", developer=True, password="operator-new-test-value")
    assert asyncio.run(request("/api/access/status"))["status"] == 401


@pytest.mark.parametrize("login_age", [0, 2 * 86400, 3 * 86400 - 120])
def test_portal_browser_offer_gets_a_device_and_session_bound_ticket(monkeypatch, login_age):
    from src.peer_network import portal_auth
    now = time.time()
    monkeypatch.setattr(portal_auth, "time", SimpleNamespace(time=lambda: now - login_age))
    coordinator = DeviceIdentity(Ed25519PrivateKey.generate())
    admissions = DeviceAdmissions()
    app = create_signaling_app(admissions=admissions, portal_password=PASSWORD, signing_identity=coordinator)
    with TestClient(app, base_url=BASE) as client:
        assert client.post("/portal/api/login", headers={"origin": BASE}, json={"password": PASSWORD}).status_code == 204
        monkeypatch.setattr(portal_auth, "time", SimpleNamespace(time=lambda: now))
        assert client.get("/portal/api/devices").status_code == 200
        device, browser = (DeviceIdentity(Ed25519PrivateKey.generate()) for _ in range(2))
        with client.websocket_connect("/connect") as ws:
            register_device(ws, device)
            with client.websocket_connect("ws://127.0.0.1/portal/connect", headers={"origin": BASE}) as visitor:
                challenge = visitor.receive_json()["challenge"]
                visitor.send_json({"public_key": browser.public_key, "signature": browser.sign({"challenge": challenge})})
                ready = visitor.receive_json()
                assert ready["peer_id"] == browser.peer_id
                visitor.send_json(browser.signal("offer", device.peer_id, "a" * 32, "test-offer"))
                packet = ws.receive_json()
                ticket = PortalTicket.model_validate(packet["ticket"])
                verify(coordinator.public_key, ticket.signature, ticket.model_dump(exclude={"signature"}))
                assert ticket.browser_id == browser.peer_id and ticket.target == device.peer_id
                assert ticket.session_id == "a" * 32 and ticket.expires_at > time.time()
                assert ticket.expires_at == int(now - login_age) + 3 * 86400
                assert ready["ice"]["expires_at"] == ticket.expires_at
                ws.send_json(device.signal("answer", browser.peer_id, "a" * 32, "test-answer"))
                assert visitor.receive_json()["signal"]["sdp"] == "test-answer"
                update = dict(kind="ice_candidate", target=device.peer_id, session_id="a" * 32,
                              public_key=browser.public_key, expires_at=int(time.time()) + 60,
                              sequence=0, candidate=None, sdp_mid=None, sdp_mline_index=None)
                visitor.send_json({**update, "signature": browser.sign(update)})
                forwarded = ws.receive_json()
                assert forwarded["signal"]["kind"] == "ice_candidate"
                assert forwarded["ticket"] == packet["ticket"]
            assert ws.receive_json() == {"kind": "portal_close", "peer_id": browser.peer_id}


@pytest.mark.parametrize("path", ["/api/access/settings", "/api/provider-auth/codex/status", "/api/files/read?path=.auth/key", "/api/peers", "/api/settings/model-provider"])
def test_authenticated_board_admin_can_access_management_endpoints(path):
    assert allowed_board_request("GET", path)


def test_board_bridge_uses_asgi_remote_identity_and_never_loopback():
    app = FastAPI()
    @app.get("/api/access/status")
    async def access(request: Request):
        return AccessApiDomain().get_status(request)
    bridge = PeerBoardHttp(SimpleNamespace(), app)
    result = asyncio.run(bridge("b" * 64, BoardHttpRequest(method="GET", path="/api/access/status",
                                                          headers={"x-agentpark-client-id": "local"})))
    body = json.loads(base64.b64decode(result["body"]))
    assert result["status"] == 200 and body["is_developer"] and not body["is_local_client"]
    assert body["client_id"] == "peer:" + "b" * 64


def test_portal_ticket_checks_expiry_target_and_device_setting(tmp_path):
    async def dispatch(*args):
        return {}
    service = PeerNetworkService(tmp_path, dispatch)
    service.board_dispatch = dispatch
    signer, browser = (DeviceIdentity(Ed25519PrivateKey.generate()) for _ in range(2))
    service.coordinator_public_key = signer.public_key
    payload = {"browser_id": browser.peer_id, "target": "f" * 64, "session_id": "a" * 32, "expires_at": int(time.time()) + 60}
    packet = {"ticket": {**payload, "signature": signer.sign(payload)},
              "signal": browser.signal("offer", service.identity.peer_id, "a" * 32, "test-sdp")}
    with pytest.raises(ValueError, match="not bound"):
        asyncio.run(service.accept_portal(packet))
    service.portal_tickets[browser.peer_id] = PortalTicket(**{**payload, "signature": signer.sign(payload)})
    service.store.settings.portal_board = False
    with pytest.raises(PermissionError):
        asyncio.run(service.dispatch_portal(browser.peer_id, PeerCall(operation="board_http", http=BoardHttpRequest(method="GET", path="/api/graphs"))))


def test_board_ticket_survives_one_hour_but_expires_with_login(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from src.peer_network import service as service_module
    from src.peer_network.portal_auth import SESSION_SECONDS

    async def dispatch(*args):
        return {"status": 200}

    service = PeerNetworkService(tmp_path, dispatch)
    service.board_dispatch = dispatch
    service.connections.accept = AsyncMock()
    signer, browser = (DeviceIdentity(Ed25519PrivateKey.generate()) for _ in range(2))
    service.coordinator_public_key = signer.public_key
    now = int(time.time())
    mono = [5000.0]
    monkeypatch.setattr(service_module, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: mono[0]))
    payload = {"browser_id": browser.peer_id, "target": service.identity.peer_id,
               "session_id": "a" * 32, "expires_at": now + SESSION_SECONDS}
    packet = {"ticket": {**payload, "signature": signer.sign(payload)},
              "signal": browser.signal("offer", service.identity.peer_id, "a" * 32, "test-sdp")}
    asyncio.run(service.accept_portal(packet))
    call = PeerCall(operation="board_http", http=BoardHttpRequest(method="GET", path="/api/graphs"))
    mono[0] = 5000.0 + 7200
    assert asyncio.run(service.dispatch_portal(browser.peer_id, call)) == {"status": 200}
    mono[0] = 5000.0 + SESSION_SECONDS
    with pytest.raises(PermissionError, match="expired"):
        asyncio.run(service.dispatch_portal(browser.peer_id, call))


def test_board_undo_is_bound_to_the_browser_that_received_the_receipt():
    app = FastAPI()
    @app.delete("/api/nodes/instances/test")
    async def delete():
        return {"undo_token": "test-undo-token"}
    @app.post("/api/undo/test-undo-token")
    async def undo():
        return {"ok": True}
    bridge = PeerBoardHttp(SimpleNamespace(), app)
    async def scenario():
        call = BoardHttpRequest(method="POST", path="/api/undo/test-undo-token")
        assert (await bridge("a" * 64, call))["status"] == 403
        await bridge("a" * 64, BoardHttpRequest(method="DELETE", path="/api/nodes/instances/test"))
        assert (await bridge("b" * 64, call))["status"] == 403
        assert (await bridge("a" * 64, call))["status"] == 200
        assert (await bridge("a" * 64, call))["status"] == 403
    asyncio.run(scenario())


def test_portal_event_stream_hides_private_graphs_and_advances_cursor():
    from src.web_backend.graph_event_stream import GraphEventStreamStore
    events = GraphEventStreamStore()
    def visible(graph, request):
        if graph == "secret":
            raise HTTPException(404)
    core = SimpleNamespace(graph_events=events, default_graph_id="default",
                           graph_api=SimpleNamespace(require_graph_visible=visible,
                               sanitize_graph_event_for_request=lambda graph, event, request: event))
    bridge = PeerBoardHttp(core, FastAPI())
    async def scenario():
        initial = await bridge("a" * 64, BoardHttpRequest(method="GET", path="/api/app/events/stream"))
        assert initial["headers"]["x-peer-event-cursor"] == "0"
        events.publish("secret", {"event": "hidden", "content": "private content"})
        hidden = await bridge("a" * 64, BoardHttpRequest(method="GET", path="/api/app/events/stream", headers={"last-event-id": "0"}))
        assert b"private content" not in base64.b64decode(hidden["body"])
        assert hidden["headers"]["x-peer-event-cursor"] == "1"
        events.publish("default", {"event": "public", "content": "visible content"})
        public = await bridge("a" * 64, BoardHttpRequest(method="GET", path="/api/app/events/stream", headers={"last-event-id": "1"}))
        assert b"visible content" in base64.b64decode(public["body"])
        assert public["headers"]["x-peer-event-cursor"] == "2"
    asyncio.run(scenario())


def test_portal_login_body_is_bounded_and_admin_password_is_separate():
    with TestClient(create_signaling_app(portal_password=PASSWORD), base_url=BASE) as client:
        assert client.post("/portal/api/login", headers={"origin": BASE}, json={"password": TOKEN}).status_code == 401
        assert client.post("/portal/api/login", headers={"origin": BASE}, content="x" * 4097).status_code == 413
