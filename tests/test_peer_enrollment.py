import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from src.peer_network.contracts import DeviceSetup
from src.peer_network.device_chat_contracts import CHAT_PROTOCOL
from src.peer_network.device_installation import DEVICE_ACCOUNTS_PROTOCOL
from src.peer_network.enrollment import DeviceAdmissions
from src.peer_network.identity import DeviceIdentity
from src.peer_network.signaling import create_signaling_app


BASE = "http://127.0.0.1"
PASSWORD = "enrollment-test-password"


def proof(ws, identity, signer=None, *, installed_at_ms=None):
    challenge = ws.receive_json()["challenge"]
    metadata = {"display_name": "My computer", "portal_board": True, "stun_urls": []}
    if ws.accepted_subprotocol == DEVICE_ACCOUNTS_PROTOCOL:
        metadata["installed_at_ms"] = installed_at_ms
    ws.send_json({"public_key": identity.public_key, **metadata,
                  "signature": (signer or identity).sign({"challenge": challenge, **metadata})})
    return ws.receive_json()


def login(client):
    assert client.post("/portal/api/login", headers={"origin": BASE}, json={"password": PASSWORD}).status_code == 204


def test_device_chat_subprotocol_is_opt_in_for_new_devices():
    identity = DeviceIdentity(Ed25519PrivateKey.generate())
    for trusted in (False, True):
        with TestClient(create_signaling_app(trusted_device_chat=trusted)) as client:
            with client.websocket_connect("/connect", subprotocols=[CHAT_PROTOCOL]) as ws:
                assert ws.accepted_subprotocol == (CHAT_PROTOCOL if trusted else None)
                assert proof(ws, identity)["kind"] == "ready"
                if trusted:
                    assert ws.receive_json()["kind"] == "chat_directory"
                ws.send_json({"kind": "pairing_subscribe"})
                assert ws.receive_json()["kind"] == "pairing_directory"


def test_host_setup_derives_secure_endpoints_and_rejects_injected_configuration():
    settings = DeviceSetup(enabled=True, server_ip=" 203.0.113.10 ").connection_settings()
    assert settings.signaling_url == "wss://203.0.113.10/connect"
    assert settings.stun_urls == ["stun:203.0.113.10:3478"]
    assert settings.display_name and "access_token" not in settings.model_dump()
    ipv6 = DeviceSetup(enabled=True, server_ip="2001:db8::1").connection_settings()
    assert ipv6.signaling_url == "wss://[2001:db8::1]/connect"
    assert ipv6.stun_urls == ["stun:[2001:db8::1]:3478"]
    domain = DeviceSetup(enabled=True, server_ip=" Coord.Example.COM ").connection_settings()
    assert domain.server_ip == "coord.example.com"
    assert domain.signaling_url == "wss://coord.example.com/connect"
    assert domain.stun_urls == ["stun:coord.example.com:3478"]
    for value in [
        "http://203.0.113.10",
        "https://coord.example.com",
        "coord.example.com:443",
        "203.0.113.10:80",
        "1.2.3.4/connect",
        "coord.example.com/connect",
        "fe80::1%eth0",
        "localhost",
        "999.999.999.999",
        "1.2.3.4.5",
        ".example.com",
        "example.com.",
        "-bad.example.com",
        "bad-.example.com",
        "user@example.com",
    ]:
        with pytest.raises(ValidationError):
            DeviceSetup(enabled=True, server_ip=value)
    with pytest.raises(ValueError):
        DeviceSetup(enabled=True, server_ip="").connection_settings()
    with pytest.raises(ValidationError):
        DeviceSetup(enabled=True, server_ip="203.0.113.10", access_token="old-token")


def test_new_device_is_online_on_first_signed_connection_and_persists(tmp_path):
    path = tmp_path / "devices.json"
    identity = DeviceIdentity(Ed25519PrivateKey.generate())
    for _ in range(2):
        app = create_signaling_app(admissions=DeviceAdmissions(path), portal_password=PASSWORD)
        with TestClient(app, base_url=BASE) as client:
            assert client.get("/portal/api/enrollments").status_code == 401
            with client.websocket_connect("/connect") as ws:
                assert proof(ws, identity)["kind"] == "ready"
                login(client)
                devices = client.get("/portal/api/admin/devices").json()["devices"]
                assert [row["peer_id"] for row in devices] == [identity.peer_id]
                assert client.get("/portal/api/enrollments").json()["devices"] == []
                assert json.loads(path.read_text())[0]["state"] == "approved"
                assert client.put("/portal/api/enrollments/" + identity.peer_id, json={"state": "approved"}).status_code == 404
            assert client.get("/portal/api/admin/devices").json()["devices"] == []
    assert "private_key" not in path.read_text()


def test_upgrade_admits_formerly_pending_and_rejected_devices_after_identity_proof(tmp_path):
    path = tmp_path / "devices.json"
    pending, rejected, unknown = (DeviceIdentity(Ed25519PrivateKey.generate()) for _ in range(3))
    rows = [dict(peer_id=identity.peer_id, name="Saved", state=state, requested_at=1, last_seen=2)
            for identity, state in ((pending, "pending"), (rejected, "rejected"))]
    path.write_text(json.dumps(rows))
    admissions = DeviceAdmissions(path)
    assert [row["state"] for row in json.loads(path.read_text())] == ["approved", "approved"]
    assert admissions.records[pending.peer_id].requested_at == 1
    with TestClient(create_signaling_app(admissions=admissions)) as client:
        with client.websocket_connect("/connect") as ws:
            assert proof(ws, pending)["kind"] == "ready"
        with client.websocket_connect("/connect") as ws:
            assert proof(ws, rejected)["kind"] == "ready"
        with client.websocket_connect("/connect") as ws:
            with pytest.raises(WebSocketDisconnect):
                proof(ws, unknown, signer=pending)
        assert unknown.peer_id not in admissions.records


def test_device_account_ids_sort_known_installations_and_append_late_arrivals(tmp_path):
    path = tmp_path / "devices.json"
    admissions = DeviceAdmissions(path)
    newer, older, late = (DeviceIdentity(Ed25519PrivateKey.generate()) for _ in range(3))
    for identity, stamp in [(newer, 3000), (older, 2000)]:
        admissions.request(identity.peer_id, "My computer", "local", installed_at_ms=stamp)
    for identity, stamp, number in [(newer, 3000, "A10002"), (older, 2000, "A10001"), (late, 1000, "A10003")]:
        with TestClient(create_signaling_app(admissions=DeviceAdmissions(path))) as client:
            with client.websocket_connect("/connect", subprotocols=[DEVICE_ACCOUNTS_PROTOCOL]) as ws:
                assert proof(ws, identity, installed_at_ms=stamp)["device_account_id"] == number


def test_enrollment_limits_and_failed_persistence_do_not_grant_access(tmp_path, monkeypatch):
    admissions = DeviceAdmissions(tmp_path / "devices.json")
    for index in range(10):
        assert admissions.request(f"{index:064x}", "Device", "address") == "approved"
    with pytest.raises(ValueError, match="limit"):
        admissions.request("f" * 64, "Device", "address")

    def fail_save():
        raise OSError("disk full")

    monkeypatch.setattr(admissions, "save", fail_save)
    with pytest.raises(OSError):
        admissions.request("f" * 64, "Device", "another address")
    assert "f" * 64 not in admissions.records
