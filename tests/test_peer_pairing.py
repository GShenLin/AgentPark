import asyncio
from fastapi.testclient import TestClient
import pytest

from src.peer_network.enrollment import DeviceAdmissions
from src.peer_network.identity import DeviceIdentity
from src.peer_network.pairing import PairAction, PairBook
from src.peer_network.signaling import create_signaling_app
from src.peer_network.service import PeerNetworkService
from src.peer_network.lan_contracts import LanDevice
from tests.test_peer_enrollment import BASE, PASSWORD, login, proof


def test_cloud_directory_is_private_through_offline_invite_accept_and_removal(tmp_path):
    admissions = DeviceAdmissions(tmp_path / "devices.json")
    alice, bob, carol = [DeviceIdentity.load(tmp_path / name / "key.json") for name in ("alice", "bob", "carol")]
    for device in (alice, bob, carol):
        admissions.request(device.peer_id, "Device", "127.0.0.1")

    def subscribe(ws, identity):
        assert proof(ws, identity)["kind"] == "ready"
        ws.send_json({"kind": "pairing_subscribe"})
        return directory(ws)

    def directory(ws):
        packet = ws.receive_json()
        assert packet["kind"] == "pairing_directory"
        return [(row["peer_id"], row["state"], row["invitation"]) for row in packet["devices"]]

    def command(ws, action, target, invitation=None):
        ws.send_json({"kind": "pairing_command", "id": "1" * 32,
                      "command": {"action": action, "target": target, "invitation": invitation}})

    def acknowledged(ws):
        assert ws.receive_json() == {"kind": "pairing_result", "id": "1" * 32, "error": ""}

    with TestClient(create_signaling_app(admissions=admissions)) as client, client.websocket_connect("/connect") as a:
        assert subscribe(a, alice) == []
        command(a, "invite", bob.peer_id)
        [(target, state, invitation)] = directory(a)
        assert (target, state) == (bob.peer_id, "outgoing")
        acknowledged(a)
        with client.websocket_connect("/connect") as b, client.websocket_connect("/connect") as c:
            assert subscribe(b, bob) == [(alice.peer_id, "incoming", invitation)]
            assert subscribe(c, carol) == []
            command(b, "accept", alice.peer_id, invitation)
            assert directory(a) == [(bob.peer_id, "linked", invitation)]
            assert directory(b) == [(alice.peer_id, "linked", invitation)]
            acknowledged(b)
            c.send_json({"kind": "pairing_subscribe"})
            assert directory(c) == []
            command(a, "remove", bob.peer_id, invitation)
            assert directory(a) == directory(b) == []
            acknowledged(a)


def test_admin_pairing_identifies_each_unregistered_device_without_exposing_codes(tmp_path):
    admissions = DeviceAdmissions(tmp_path / "devices.json")
    first, second = "a" * 64, "b" * 64
    admissions.request(first, "Registered", "127.0.0.1")
    app = create_signaling_app(admissions=admissions, portal_password=PASSWORD)
    with TestClient(app, base_url=BASE) as client:
        login(client)
        for a, b, missing in (
            (first, second, "第二台设备"),
            (second, first, "第一台设备"),
            (second, "c" * 64, "第一台设备、第二台设备"),
        ):
            response = client.put("/portal/api/pairings", json={"first": a, "second": b, "linked": True},
                                  headers={"origin": BASE})
            assert response.status_code == 400
            detail = response.json()["detail"]
            assert f"未找到{missing}的设备码" in detail and "授权服务器 IP" in detail
            assert a not in detail and b not in detail
        assert client.get("/portal/api/pairings").json() == {"pairs": []}


def test_administrator_can_set_and_remove_a_persistent_pair(tmp_path):
    admissions = DeviceAdmissions(tmp_path / "devices.json")
    first, second = "a" * 64, "b" * 64
    for peer in (first, second):
        admissions.request(peer, peer[:8], "127.0.0.1")
    app = create_signaling_app(admissions=admissions, portal_password=PASSWORD)
    put = {"first": first, "second": second, "linked": True}
    with TestClient(app, base_url=BASE) as client:
        assert client.put("/portal/api/pairings", json=put, headers={"origin": BASE}).status_code == 401
        login(client)
        assert client.put("/portal/api/pairings", json=put).status_code == 403
        assert client.put("/portal/api/pairings", json=put, headers={"origin": BASE}).status_code == 200
    assert PairBook(tmp_path / "pairings.json").linked(second, first)
    restarted = create_signaling_app(admissions=DeviceAdmissions(admissions.path), portal_password=PASSWORD)
    with TestClient(restarted, base_url=BASE) as client:
        login(client)
        assert client.get("/portal/api/pairings").json()["pairs"][0]["linked"]
        assert client.put("/portal/api/pairings", json={**put, "linked": False}, headers={"origin": BASE}).status_code == 200
    assert not PairBook(tmp_path / "pairings.json").linked(first, second)


def test_declined_and_superseded_invites_cannot_be_accepted(tmp_path):
    book = PairBook(tmp_path / "pairs.json")
    a, b, c = "a" * 64, "b" * 64, "c" * 64
    book.apply(a, PairAction(target=b, action="invite"))
    invite = book.rows[(a, b)].invitation
    with pytest.raises(ValueError):
        book.apply(c, PairAction(target=a, action="accept", invitation=invite))
    book.apply(b, PairAction(target=a, action="decline", invitation=invite))
    book.apply(a, PairAction(target=b, action="invite"))
    with pytest.raises(ValueError):
        book.apply(b, PairAction(target=a, action="accept", invitation=invite))
    assert not book.linked(a, b)


def test_lan_decisions_survive_restart_and_withdrawal_reaches_recipient(tmp_path, monkeypatch):
    async def scenario():
        from src.peer_network.lan_pairing import Query
        import json
        a = PeerNetworkService(tmp_path / "a", None)
        b = PeerNetworkService(tmp_path / "b", None)
        address = LanDevice(peer_id=b.identity.peer_id, ip="192.168.1.2", port=8766)

        async def exchange(_address, _path, data):
            return json.dumps(await b.lan_pairs.receive_query(Query.model_validate(data))).encode()

        monkeypatch.setattr(a.lan, "request", exchange)
        await a.lan_pairs.invite(address, "B")
        invitation = b.lan_pairs.rows[a.identity.peer_id].invitation
        b = PeerNetworkService(tmp_path / "b", None)
        assert b.lan_pairs.rows[a.identity.peer_id].state == "incoming"
        b.lan_pairs.accept(a.identity.peer_id, invitation, True)
        await a.lan_pairs.poll(a.lan_pairs.rows[b.identity.peer_id])
        assert a.lan_pairs.linked(b.identity.peer_id)
        a.lan_pairs.unlink(b.identity.peer_id)
        await a.lan_pairs.poll(a.lan_pairs.rows[b.identity.peer_id])
        assert not b.lan_pairs.linked(a.identity.peer_id)
        assert not PeerNetworkService(tmp_path / "b", None).lan_pairs.linked(a.identity.peer_id)

    asyncio.run(scenario())
