import asyncio
import base64
import json

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from src.peer_network.aliyun_sms import AliyunSms
from src.peer_network.contracts import BoardHttpRequest
from src.peer_network.enrollment import DeviceAdmissions
from src.peer_network.identity import DeviceIdentity
from src.peer_network.portal_sign_in import issue_binding_code, issue_member_access, issue_member_command, issue_sign_in_code
from src.peer_network.signaling import create_signaling_app
from src.providers.curl_types import CurlResponse
from src.web_backend.peer_board_http import PeerBoardHttp


ORIGIN = "https://portal.example"
HEADERS = {"origin": ORIGIN}


class TestSmsProvider:
    async def send(self, phone, key):
        pass

    async def verify(self, phone, code, key):
        return code == "123456"


def post(client, path, body=None):
    return client.post("/portal/api/" + path, json=body, headers=HEADERS)


def login(client, number, *, register=True):
    assert post(client, "sms/register-code" if register else "sms/send", {"phone": number}).status_code == 204
    assert post(client, "sms/register" if register else "sms/login", {"phone": number, "code": "123456"}).status_code == 204


def test_two_users_bind_one_device_and_revoke_independently(tmp_path):
    signer, device, other = [DeviceIdentity(Ed25519PrivateKey.generate()) for _ in range(3)]
    admissions = DeviceAdmissions(tmp_path / "devices.json")
    for identity in (device, other):
        admissions.request(identity.peer_id, "Work PC", "local")
    app = create_signaling_app(admissions=admissions, signing_identity=signer, sms=TestSmsProvider())
    with TestClient(app, base_url=ORIGIN) as first:
        second = TestClient(app, base_url=ORIGIN)
        login(first, "13800000001")
        login(second, "13800000002")
        assert first.get("/portal/api/enrollments").json()["devices"] == []
        assert first.get("/portal/api/admin/devices").status_code == 403
        assert first.get("/portal/api/pairings").status_code == 403
        assert first.put("/portal/api/enrollments/" + other.peer_id, json={"state": "approved"}, headers=HEADERS).status_code == 404
        with first.websocket_connect("/connect") as ws:
            challenge = ws.receive_json()["challenge"]
            meta = {"display_name": "Work PC", "portal_board": True, "stun_urls": []}
            ws.send_json({**meta, "public_key": device.public_key, "signature": device.sign({"challenge": challenge, **meta})})
            assert ws.receive_json()["kind"] == "ready"
            temporary = issue_sign_in_code(device, signer.public_key, "a" * 32)
            assert post(first, "authorization/bind/preview", {"code": temporary}).status_code == 400
            for client in (first, second):
                payload = {"code": issue_binding_code(device, signer.public_key)}
                preview = post(client, "authorization/bind/preview", payload).json()
                assert preview["target"] == "Work PC"
                payload["account_id"] = preview["account_id"]
                assert post(client, "authorization/bind/confirm", payload).status_code == 200
                assert post(client, "authorization/bind/confirm", payload).status_code == 409
                assert [d["peer_id"] for d in client.get("/portal/api/devices").json()["devices"]] == [device.peer_id]
            removed = first.delete("/portal/api/my-devices/" + device.peer_id, headers=HEADERS)
            assert removed.status_code == 204
            directory = first.get("/portal/api/devices").json()
            assert directory["devices"] == directory["enrollments"] == []
            assert second.get("/portal/api/devices").json()["devices"][0]["peer_id"] == device.peer_id
            binding = {"code": issue_binding_code(device, signer.public_key)}
            user = post(first, "authorization/bind/preview", binding).json()["account_id"]
            assert post(first, "authorization/bind/confirm", {**binding, "account_id": user}).status_code == 200
            access_path = "/portal/api/my-devices/" + device.peer_id + "/access"
            def desktop_access(action, account=""):
                proof = issue_member_access(device, signer.public_key, account, action)
                return post(first, "device-member-access", {"proof": proof})

            assert all(not m["read_only"] for m in desktop_access("list").json()["members"])
            for read_only in (True, False, True):
                result = desktop_access("restrict" if read_only else "restore", user)
                assert result.status_code == 200
                assert [m["read_only"] for m in result.json()["members"] if m["id"] == user] == [read_only]
                assert first.get("/portal/api/enrollments").json()["devices"][0]["read_only"] is read_only
                assert second.get("/portal/api/enrollments").json()["devices"][0]["read_only"] is False
            assert first.put(access_path, json={"read_only": False}, headers=HEADERS).status_code in (404, 405)
            assert post(first, "device-member-access", {"account": user, "read_only": False}).status_code == 422
            assert desktop_access("restrict", "f"*32).status_code == 404
            proof = issue_member_access(device, signer.public_key, user, "restrict")
            assert post(first, "device-member-access", {"proof": proof}).status_code == 200
            assert post(first, "device-member-access", {"proof": proof}).status_code == 409
            scopes = [c.get("/portal/api/devices").headers["x-agentpark-history-scope"] for c in (first, second)]
            assert scopes[0] != scopes[1]
            browser = DeviceIdentity(Ed25519PrivateKey.generate())
            with first.websocket_connect("wss://portal.example/portal/connect", headers=HEADERS) as visitor:
                challenge = visitor.receive_json()["challenge"]
                visitor.send_json({"public_key": browser.public_key, "signature": browser.sign({"challenge": challenge})})
                assert visitor.receive_json()["kind"] == "ready"
                visitor.send_json(browser.signal("offer", other.peer_id, "a"*32, "offer"))
                assert visitor.receive_json()["kind"] == "error"
                visitor.send_json(browser.signal("offer", device.peer_id, "b"*32, "offer"))
                ticket = ws.receive_json()["ticket"]
                assert ticket["read_only"] is True
                assert len(ticket["personal_account"]) == 32
                assert desktop_access("restore", user).status_code == 200
                assert ws.receive_json() == {"kind": "portal_close", "peer_id": browser.peer_id}
            def members(account=""):
                proof = issue_member_command(device, signer.public_key, account)
                return post(first, "device-members", {"proof": proof}).json()["members"]
            assert len(members()) == 2
            assert len(members(user)) == 1
            assert first.get("/portal/api/enrollments").json()["devices"] == []
        assert second.get("/portal/api/devices").json()["devices"] == []
        assert [row["peer_id"] for row in second.get("/portal/api/devices").json()["enrollments"]] == [device.peer_id]
        assert [row["peer_id"] for row in second.get("/portal/api/enrollments").json()["devices"]] == [device.peer_id]
    # A new coordinator opens the persisted grant database with a fresh session.
    from src.peer_network.personal_accounts import PersonalAccounts
    store = PersonalAccounts(tmp_path / "personal-accounts.sqlite3")
    assert [m["label"] for m in store.members(device.peer_id)] == ["138****0002"]
    store.db.close()


def test_qr_login_requires_phone_confirmation_and_browser_secret():
    app = create_signaling_app(sms=TestSmsProvider())
    with TestClient(app, base_url=ORIGIN) as phone:
        browser = TestClient(app, base_url=ORIGIN)
        login(phone, "13800000001")
        payload = post(browser, "browser-login/new").json()
        check = {k: payload[k] for k in ("private", "code")}
        code = {"code": payload["code"]}
        assert post(browser, "browser-login/check", check).status_code == 202
        assert post(browser, "authorization/browser/preview", code).status_code == 401
        user = post(phone, "authorization/browser/preview", code).json()["account_id"]
        assert post(phone, "authorization/browser/confirm", {**code, "account_id": "0"*32}).status_code == 409
        assert post(phone, "authorization/browser/confirm", {**code, "account_id": user}).status_code == 200
        assert post(browser, "browser-login/check", {**code, "private": "x"*43}).status_code == 403
        assert post(browser, "browser-login/check", check).status_code == 204
        assert post(browser, "browser-login/check", check).status_code == 410
        assert browser.get("/portal/api/devices").json()["personal_account"] == "138****0001"


def test_sms_limits_verification_and_configuration():
    phone = {"phone": "13800000000"}
    with TestClient(create_signaling_app(), base_url=ORIGIN) as c:
        assert post(c, "sms/send", phone).status_code == 503
    with TestClient(create_signaling_app(sms=TestSmsProvider(), sms_daily_limit=1), base_url=ORIGIN) as c:
        assert c.post("/portal/api/sms/send", json=phone).status_code == 403
        assert post(c, "sms/send", phone).status_code == 204
        assert post(c, "sms/send", {"phone": "13800000001"}).status_code == 429
        for _ in range(5):
            assert post(c, "sms/login", {**phone, "code": "111111"}).status_code == 401
        assert post(c, "sms/login", {**phone, "code": "123456"}).status_code == 401


def test_signed_aliyun_response_requires_pass(monkeypatch):
    sms = AliyunSms("id", "secret", "test", "001")
    result = {"Code": "OK", "Success": True, "Model": {"VerifyResult": "UNKNOWN"}}
    async def transport(**req):
        assert req["method"] == "POST" and req["follow_redirects"] is False
        assert req["headers"]["Authorization"].startswith("ACS3-HMAC-SHA256 Credential=id")
        assert req["headers"]["x-acs-action"] == "CheckSmsVerifyCode"
        return CurlResponse(json.dumps(result), 200)
    monkeypatch.setattr(sms.transport, "request_async", transport)
    assert not asyncio.run(sms.verify("13800000000", "123456", "id"))
    result["Model"]["VerifyResult"] = "PASS"
    assert asyncio.run(sms.verify("13800000000", "123456", "id"))
    result["Success"] = False
    with pytest.raises(HTTPException):
        asyncio.run(sms.verify("13800000000", "123456", "id"))


def test_personal_ticket_grants_developer_access_on_mobile_board():
    from fastapi import Request
    from src.web_backend.access_api import AccessApiDomain

    app = FastAPI()
    access_api = AccessApiDomain()

    @app.get("/api/access/status")
    def status(request: Request):
        return access_api.get_status(request)

    dispatcher = PeerBoardHttp(None, app)
    call = BoardHttpRequest(method="GET", path="/api/access/status")
    resp = asyncio.run(dispatcher("a" * 64, call, personal_account="b" * 32))
    assert resp["status"] == 200
    import base64
    payload = json.loads(base64.b64decode(resp["body"]))
    assert payload["role"] == "developer"
    assert payload["is_developer"] is True


def test_read_only_personal_ticket_cannot_call_workspace_admin_api():
    dispatcher = PeerBoardHttp(None, FastAPI())
    call = BoardHttpRequest(method="GET", path="/api/access/accounts")
    assert asyncio.run(dispatcher("a"*64, call, personal_account="b"*32, read_only=True))["status"] == 403

def test_desktop_account_list_uses_coordinator_tls_policy(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from src.web_backend import peer_account_grants

    center = DeviceIdentity.load(tmp_path / "center.json")
    device = DeviceIdentity.load(tmp_path / "device.json")
    service = SimpleNamespace(coordinator_connected=True, identity=device, coordinator_public_key=center.public_key,
                              store=SimpleNamespace(settings=SimpleNamespace(signaling_url="wss://192.0.2.10/connect")))
    app = FastAPI()
    peer_account_grants.register_account_grants(app, SimpleNamespace(service=service))
    pin = bytes(range(32))
    monkeypatch.setattr(peer_account_grants, "coordinator_pin", lambda url: pin)

    async def request(self, **options):
        assert options["url"] == "https://192.0.2.10/portal/api/device-member-access"
        assert options["revocation_best_effort"] is True
        assert options["pinned_spki_sha256"] == pin
        assert options["follow_redirects"] is False
        return CurlResponse('{"members":[]}', 200)

    monkeypatch.setattr(peer_account_grants.CurlHttpTransport, "request_async", request)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 45000)) as client:
        response = client.get("/api/peers/account-grants")
        assert response.status_code == 200
        assert response.json() == {"members": []}


@pytest.mark.parametrize("read_only", [False, True])
def test_personal_board_cannot_change_its_account_access(read_only):
    from src.web_backend.peer_account_grants import register_account_grants
    app = FastAPI()
    register_account_grants(app, None)
    account = "b" * 32
    request = BoardHttpRequest(method="PUT", path="/api/peers/account-grants/" + account,
        headers={"content-type": "application/json"}, body=base64.b64encode(json.dumps({"read_only": False}).encode()).decode())
    result = asyncio.run(PeerBoardHttp(None, app)("a"*64, request, personal_account=account, read_only=read_only))
    assert result["status"] == 403


def test_change_phone_and_delete_revoke_sessions(monkeypatch):
    import time
    from types import SimpleNamespace
    from src.peer_network import personal_accounts
    now = [time.time()]
    monkeypatch.setattr(personal_accounts, "time", SimpleNamespace(time=lambda: now[0]))
    app = create_signaling_app(sms=TestSmsProvider())
    with TestClient(app, base_url=ORIGIN) as client:
        login(client, "13800000001")
        initial_scope = client.get("/portal/api/devices").headers["x-agentpark-history-scope"]
        now[0] += 61
        assert post(client, "profile-code").status_code == 204
        assert post(client, "change-phone-code", {"phone": "13800000002"}).status_code == 204
        assert post(client, "profile/change-phone", {"code": "111111", "phone": "13800000002", "new_code": "123456"}).status_code == 401
        assert post(client, "profile/change-phone", {"code": "123456", "phone": "13800000002", "new_code": "123456"}).status_code == 204
        assert client.get("/portal/api/devices").status_code == 401
        now[0] += 61
        login(client, "13800000002", register=False)
        assert client.get("/portal/api/devices").headers["x-agentpark-history-scope"] == initial_scope
        now[0] += 61
        assert post(client, "profile-code").status_code == 204
        assert post(client, "profile/delete", {"code": "123456"}).status_code == 204
        assert client.get("/portal/api/devices").status_code == 401
        now[0] += 61
        login(client, "13800000002")
        assert client.get("/portal/api/devices").headers["x-agentpark-history-scope"] != initial_scope
