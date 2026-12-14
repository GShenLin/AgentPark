import asyncio
import json
import socket
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
import uvicorn
from aioice.ice import get_host_addresses
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.peer_network.contracts import DeviceSetup, NetworkSettings, PeerCall, PeerGrant
from src.peer_network.delivery import DeliveryJournal
from src.peer_network.lan_contracts import LAN_IDENTITY_PATH, LanAddress, lan_ip
from src.peer_network.service import PeerNetworkService
from src.providers.curl_transport import CurlHttpTransport
from src.public_gateway.usage_stats import PublicGatewayUsageStore
from src.web_backend.device_gateway_billing import workspace_device_billing
from src.web_backend.peer_api import PeerApiDomain, register_peer_routes
from src.web_backend.peer_operations import PeerOperations
from src.web_backend.workspace_account_api import WorkspaceAccountMiddleware, workspace_accounts


def lan_app(service):
    app = FastAPI()
    api = PeerApiDomain(core=None)
    api._service = service
    register_peer_routes(app, SimpleNamespace(peer_api=api))
    app.add_middleware(WorkspaceAccountMiddleware)
    return app, api


@asynccontextmanager
async def serve(app):
    with socket.socket() as listener:
        listener.bind(("0.0.0.0", 0))
        host_port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(.01)
            yield host_port
        finally:
            server.should_exit = True
            await task


def private_host():
    for address in get_host_addresses(use_ipv4=True, use_ipv6=False):
        try:
            return lan_ip(address)
        except ValueError:
            continue
    pytest.skip("The integration test needs a private IPv4 interface for host ICE.")


def test_lan_pairing_reconnect_and_permissions(tmp_path, monkeypatch):
    ip = private_host()
    monkeypatch.setattr(workspace_accounts, "enabled", lambda: True)

    async def scenario():
        network_settings = DeviceSetup(enabled=False, server_ip="", display_name="测试设备")

        def new_device(name):
            root = tmp_path / name
            store = PublicGatewayUsageStore(str(root))
            core = SimpleNamespace(public_gateway_api=SimpleNamespace(service=SimpleNamespace(usage_store=store)),
                                   graph_api=SimpleNamespace(list_graphs=lambda request: {"graphs": [{"id": "default", "name": "Default"}]}))
            operations = PeerOperations(core, DeliveryJournal(root / "deliveries.sqlite3"))
            return PeerNetworkService(root, operations, device_chat=True)

        first, second = new_device("first"), new_device("second")
        for service in (first, second):
            await service.configure(network_settings.connection_settings())
        first_app, first_api = lan_app(first)
        second_app, second_api = lan_app(second)
        transport = CurlHttpTransport()

        async def manage(port, path, method="POST", body=None):
            return await transport.request_async(
                url=f"http://127.0.0.1:{port}/api/peers{path}", method=method,
                headers={"Content-Type": "application/json"},
                body=json.dumps(body).encode() if body is not None else None,
                follow_redirects=False, trust_env=False, timeout_sec=25,
            )

        async def echo(reader, writer):
            try:
                writer.write(await reader.readexactly(4))
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        try:
            async with serve(first_app) as first_port, serve(second_app) as second_port:
                address = {"ip": ip, "port": second_port}
                first_id, second_id = first.identity.peer_id, second.identity.peer_id
                added = await manage(first_port, "/lan", body=address)
                assert added.status_code == 200, added.body
                assert added.json()["peers"] == [] and not second.connections.links
                row = second.lan_pairs.rows[first_id]
                assert row.state == "incoming"
                with pytest.raises(PermissionError):
                    await first.lan.connect(first.lan_pairs.rows[second_id].address)
                accepted = await manage(second_port, "/pairing/lan", body={
                    "target": first_id, "action": "accept", "invitation": row.invitation})
                assert accepted.status_code == 200, accepted.body
                await first.connections.wait_connected(second_id, timeout=25)
                await second.connections.wait_connected(first_id, timeout=5)
                [peer] = first.status()["peers"]
                assert peer["state"] == "connected" and peer["lan"] == address
                assert peer["peer_id"] == second_id and peer["name"] == "测试设备"
                assert not peer["read_only"]
                assert not first.coordinator_connected and not second.coordinator_connected
                assert first.connections.links[second_id].lan and second.connections.links[first_id].lan
                assert not second.store.grants[first_id].read_only

                assert (await first.call(second_id, PeerCall(operation="graphs")))["graphs"][0]["id"] == "default"
                with pytest.raises(RuntimeError, match="not authorized"):
                    await first.connections.links[second_id].channel.call(PeerCall(operation="device_chat"))
                with pytest.raises(ConnectionError):
                    await first.egress.load_from(second_id)
                assert not second.egress.permits(first_id)
                await second.configure(NetworkSettings(enabled=True, signaling_url="ws://127.0.0.1:1/connect",
                                                       display_name="测试设备"))
                load = await first.egress.load_from(second_id)
                assert load.capacity > 0 and not second.store.grants[first_id].read_only
                assert [target.peer_id for target in second.egress.candidates()] == [first_id]
                async with await asyncio.start_server(echo, "127.0.0.1", 0) as upstream:
                    port = upstream.sockets[0].getsockname()[1]

                    async def test_dial(host):
                        assert host == "model.example.test"
                        return await asyncio.open_connection("127.0.0.1", port)

                    monkeypatch.setattr("src.peer_network.egress.open_public_tcp", test_dial)
                    tunnel, route = await first.egress.open(second_id, "model.example.test")
                    reader, writer = await asyncio.open_connection("127.0.0.1", route.local_port)
                    try:
                        writer.write(b"test")
                        await writer.drain()
                        assert await asyncio.wait_for(reader.readexactly(4), 2) == b"test"
                    finally:
                        writer.close()
                        await writer.wait_closed()
                        first.egress.close(tunnel)
                assert (await first.call(second_id, PeerCall(operation="graphs")))["graphs"][0]["id"] == "default"
                await second.grant(PeerGrant(peer_id=first_id, name="First", read_only=True))
                assert (await first.call(second_id, PeerCall(operation="graphs")))["graphs"][0]["id"] == "default"
                with pytest.raises(RuntimeError, match="read-only"):
                    await first.call(second_id, PeerCall(operation="message", graph_id="default", node_id="agent",
                                                         text="send", message_id="test-readonly"))
                await first.grant(PeerGrant(peer_id=second_id, name="Second"))

                period = "2024-02"
                local_store = first.dispatch.core.public_gateway_api.service.usage_store
                remote_store = second.dispatch.core.public_gateway_api.service.usage_store
                for store, tokens, day in ((local_store, 19, 1), (remote_store, 30, 2)):
                    store.record_completed(
                        request_id=f"req-{day}", client_ip="192.168.1.70", model_id="gpt", protocol="responses",
                        usage={"total_tokens": tokens}, source="agent_node", account_provider="openai", account_id="shared",
                        recorded_at=datetime(2024, 2, day, 12),
                    )
                await second.grant(PeerGrant(peer_id=first_id, name="First"))
                partial = await workspace_device_billing(local_store, first, period)
                assert [row["totalTokens"] for row in partial["records"]] == [19]
                assert partial["unavailableDevices"] == [{"id": second_id, "name": "Second", "reason": "permission_required"}]
                await second.grant(PeerGrant(peer_id=first_id, name="First", share_billing=True))
                with pytest.raises(RuntimeError, match="dedicated billing channel"):
                    await first.call(second_id, PeerCall(operation="billing_month", billing_month=period))
                combined = await workspace_device_billing(local_store, first, period)
                assert [account["id"] for account in combined["providerAccounts"]] == ["account:openai:shared"]
                assert [(row["date"], row["accountId"], row["totalTokens"]) for row in combined["records"]] == [
                    ("2024-02-01", f"device:{first_id}", 19), ("2024-02-02", f"device:{second_id}", 30),
                ]
                assert not combined["unavailableDevices"]
                await second.grant(PeerGrant(peer_id=first_id, name="First"))
                assert (await workspace_device_billing(local_store, first, period))["unavailableDevices"]

                existing = first.connections.links[second_id]
                await first.configure(network_settings.connection_settings())
                assert first.connections.links[second_id] is existing
                await first.stop()
                first = first_api._service = new_device("first")
                assert first.store.lan_devices[second_id].endpoint == f"{ip}:{second_port}"
                assert not first.store.grants[second_id].read_only
                await first.start()
                await first.connections.wait_connected(second_id, timeout=10)

                await second.stop()
                second = second_api._service = new_device("replacement")
                await second.configure(network_settings.connection_settings())
                await first.connections.remove(second_id)
                replaced = await manage(first_port, f"/{second_id}/connect", body={})
                assert replaced.status_code == 409 and "身份已变化" in replaced.body
                replaced = await manage(first_port, "/lan", body=address)
                assert replaced.status_code == 400 and "设备身份已变化" in replaced.body
                assert first.store.lan_devices[second_id].peer_id == second_id
                removed = await manage(first_port, f"/{second_id}", method="DELETE")
                assert removed.status_code == 200 and not removed.json()["peers"]

                # Both endpoints can initiate at the same time. One signed RTC session wins.
                simultaneous = await asyncio.gather(
                    manage(first_port, "/lan", body=address),
                    manage(second_port, "/lan", body={"ip": ip, "port": first_port}),
                )
                assert {reply.status_code for reply in simultaneous} <= {200, 400}
                assert not first.connections.links and not second.connections.links
                sender, recipient = (first, second) if second.lan_pairs.rows[first_id].state == "incoming" else (second, first)
                invitation = recipient.lan_pairs.rows[sender.identity.peer_id].invitation
                recipient.lan_pairs.accept(sender.identity.peer_id, invitation, True)
                await sender.lan_pairs.refresh(sender.lan_pairs.rows[recipient.identity.peer_id])
                assert first.connections.links[second.identity.peer_id].session_id == second.connections.links[first_id].session_id
        finally:
            await asyncio.gather(first.stop(), second.stop())

    asyncio.run(scenario())


@pytest.mark.parametrize("ip", ["127.0.0.1", "8.8.8.8", "169.254.169.254", "agentpark.local", "fd00::1%eth0"])
def test_lan_address_rejects_non_lan_targets(ip):
    with pytest.raises(ValueError):
        LanAddress(ip=ip, port=8766)


def test_only_direct_lan_clients_can_signal(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_accounts, "enabled", lambda: True)
    service = PeerNetworkService(tmp_path, None)
    app, _ = lan_app(service)
    nonce = {"nonce": uuid4().hex}
    public = TestClient(app, client=("203.0.113.5", 9000))
    assert public.post(LAN_IDENTITY_PATH, json=nonce).status_code == 403
    private = TestClient(app, client=("192.168.1.5", 9000))
    assert private.post(LAN_IDENTITY_PATH, json=nonce, headers={"Origin": "https://example.test"}).status_code == 403
    assert private.post(LAN_IDENTITY_PATH, json=nonce, headers={"X-Forwarded-For": "192.168.1.6"}).status_code == 403
    assert private.post(LAN_IDENTITY_PATH, json=nonce).status_code == 200
    assert private.post("/api/peers/lan", json={"ip": "192.168.1.2", "port": 8766}).status_code == 401
