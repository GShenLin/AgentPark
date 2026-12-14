from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from src.web_backend.access_api import AccessApiDomain
from src.web_backend.mobile_api import MobileApiDomain
from src.web_backend.request_access import has_owner_access, is_local_request
from src.web_backend.workspace_account_api import WorkspaceAccountMiddleware, register_workspace_accounts
from src.workspace_accounts import INITIAL_DEVICE_PASSWORD, workspace_accounts


ORIGIN = "http://localhost"
SESSION = "/api/access/session"
ACCOUNTS = "/api/access/accounts"


def make_client(tmp_path, monkeypatch, *, device_registration=None):
    monkeypatch.setattr("src.workspace_accounts.get_workspace_root", lambda: str(tmp_path))
    app = FastAPI()
    app.add_middleware(WorkspaceAccountMiddleware)
    register_workspace_accounts(app, device_registration=device_registration)
    app.get("/api/access/status")(AccessApiDomain().get_status)

    @app.get("/api/workspace/bootstrap")
    def bootstrap(request: Request):
        return {"owner": has_owner_access(request), "local": is_local_request(request)}

    @app.get("/api/settings/model-provider")
    def providers():
        return {"sensitive": True}

    return TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 50000))


def test_account_switch_applies_role_and_revokes_previous_session(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as client:
        headers = {"origin": ORIGIN}
        assert client.post(ACCOUNTS, json={"username": "Operator", "password": "operator-test-value", "developer": False}, headers=headers).status_code == 201
        assert client.post(ACCOUNTS, json={"username": "Owner", "password": "owner-test-value", "developer": True}, headers=headers).status_code == 201
        assert client.post(ACCOUNTS, json={"username": "OPERATOR", "password": "duplicate-test-value"}, headers=headers).status_code == 409

        signed_in = client.post(SESSION, json={"username": "operator", "password": "operator-test-value"}, headers=headers)
        assert signed_in.status_code == 200
        assert "HttpOnly" in signed_in.headers["set-cookie"]
        assert client.get("/api/access/status").json()["username"] == "Operator"
        assert client.get("/api/workspace/bootstrap").json() == {"owner": False, "local": False}
        assert client.get("/api/settings/model-provider").status_code == 403
        assert client.get(ACCOUNTS).status_code == 403
        previous = client.cookies.get("agentpark_workspace_account")

        assert client.post(SESSION, json={"username": "Owner", "password": "owner-test-value"}, headers=headers).status_code == 200
        assert client.get("/api/workspace/bootstrap").json() == {"owner": True, "local": True}
        assert client.get(ACCOUNTS).json()["accounts"] == [
            {"username": "Operator", "developer": False},
            {"username": "Owner", "developer": True},
        ]
        client.cookies.clear()
        client.cookies.set("agentpark_workspace_account", previous)
        assert client.get("/api/access/status").json()["account_login_required"]
        assert client.get("/api/settings/model-provider").status_code == 401


def test_credentials_require_same_origin_and_keep_password_out_of_errors(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as client:
        headers = {"origin": ORIGIN}
        assert client.post(ACCOUNTS, json={"username": "Owner", "password": "owner-test-value", "developer": True}, headers=headers).status_code == 201
        assert client.post(SESSION, json={"username": "Owner", "password": "owner-test-value"}, headers={"origin": "https://elsewhere.example"}).status_code == 403
        assert client.post(SESSION, json={"username": "Owner", "password": "incorrect-test-value"}, headers=headers).status_code == 401
        invalid = client.post(SESSION, json={"username": "Owner", "password": "secret"}, headers=headers)
        assert invalid.status_code == 422
        assert "secret" not in invalid.text


def test_remote_workspace_requires_account_after_provisioning(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch) as local:
        assert local.post(ACCOUNTS, json={"username": "Operator", "password": "operator-test-value"}).status_code == 201
        with TestClient(local.app, base_url="https://agentpark.example", client=("192.0.2.12", 50000)) as remote:
            assert remote.get("/api/access/status").json()["account_login_required"]
            assert remote.get("/api/workspace/bootstrap").status_code == 401
            login = remote.post(SESSION, json={"username": "Operator", "password": "operator-test-value"},
                                headers={"origin": "https://agentpark.example"})
            assert login.status_code == 200
            assert "Secure" in login.headers["set-cookie"]
            assert remote.get("/api/workspace/bootstrap").json() == {"owner": False, "local": False}
            assert remote.get(ACCOUNTS).status_code == 403


def test_standard_mobile_account_can_read_device_directory_without_peer_settings(tmp_path, monkeypatch):
    settings = SimpleNamespace(server_ip="2001:db8::1")
    access = AccessApiDomain()
    peer = SimpleNamespace(service=SimpleNamespace(store=SimpleNamespace(settings=settings)))
    mobile = MobileApiDomain(SimpleNamespace(access_api=access, peer_api=peer))
    local = make_client(tmp_path, monkeypatch)
    path = "/api/mobile/device-directory"
    local.app.get(path)(mobile.get_mobile_device_directory)

    with local:
        assert local.post(ACCOUNTS, json={"username": "Operator", "password": "operator-test-value"}).status_code == 201
        with TestClient(local.app, base_url="https://agentpark.example", client=("192.0.2.12", 50000)) as remote:
            assert remote.get(path).status_code == 401
            remote.post(SESSION, headers={"origin": "https://agentpark.example"},
                        json={"username": "Operator", "password": "operator-test-value"}).raise_for_status()
            assert remote.get(path).raise_for_status().json() == {"server_ip": "2001:db8::1"}
            assert remote.get("/api/settings/model-provider").status_code == 403
            settings.server_ip = ""
            assert remote.get(path).raise_for_status().json() == {"server_ip": None}


def test_device_account_tracks_device_name_and_keeps_the_initial_password_local(tmp_path, monkeypatch):
    with make_client(tmp_path, monkeypatch, device_registration=lambda: ("A10001", "approved")) as local:
        workspace_accounts.ensure_device_account("原设备")
        workspace_accounts.ensure_device_account("潘潘宝贝")
        reply = local.get(ACCOUNTS).raise_for_status()
        assert reply.headers["cache-control"] == "no-store"
        assert reply.json() == {"accounts": [], "current_account": {
            "username": "潘潘宝贝", "id": "A10001", "initial_password": INITIAL_DEVICE_PASSWORD, "enrollment_state": "approved",
        }}
        payload = {"username": "潘潘宝贝", "password": INITIAL_DEVICE_PASSWORD}
        assert local.post(SESSION, headers={"origin": ORIGIN}, json=payload).status_code == 200
        cookie = local.cookies.get("agentpark_workspace_account")
        workspace_accounts.ensure_device_account("改名后的设备")
        assert local.get("/api/access/status").json()["username"] == "改名后的设备"
        with TestClient(local.app, base_url="https://agentpark.example", client=("192.0.2.12", 50000)) as remote:
            assert remote.get("/api/workspace/bootstrap").status_code == 200
            payload["username"] = "改名后的设备"
            login = remote.post(SESSION, headers={"origin": "https://agentpark.example"}, json=payload)
            assert login.status_code == 401
            remote.cookies.set("agentpark_workspace_account", cookie)
            assert remote.get("/api/workspace/bootstrap").status_code == 401
        changed = local.put("/api/access/device-account", headers={"origin": ORIGIN}, json={"password": "custom-device-pass"})
        assert changed.raise_for_status().json() == {
            "username": "改名后的设备", "id": "A10001", "initial_password": None, "enrollment_state": "approved",
        }
        workspace_accounts.ensure_device_account("下一次改名")
        payload["username"] = "下一次改名"
        assert local.post(SESSION, headers={"origin": ORIGIN}, json=payload).status_code == 401
        payload["password"] = "custom-device-pass"
        assert local.post(SESSION, headers={"origin": ORIGIN}, json=payload).status_code == 200
