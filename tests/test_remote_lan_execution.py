"""Real LAN WebRTC endpoints: remote worker discovery, bidirectional execution, permissions, and deduplication."""
from __future__ import annotations

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import uvicorn
from aioice.ice import get_host_addresses
from fastapi import FastAPI

from src.peer_network.contracts import DeviceSetup, PeerCall, PeerGrant
from src.peer_network.delivery import DeliveryJournal
from src.peer_network.lan_contracts import lan_ip
from src.peer_network.remote_contracts import RemoteHost, RemoteRequest
from src.peer_network.service import PeerNetworkService
from src.providers.curl_transport import CurlHttpTransport
from src.web_backend.peer_api import PeerApiDomain, register_peer_routes
from src.web_backend.peer_operations import PeerOperations
from src.web_backend.remote_workspace_api import RemoteWorkspaceApiDomain


def _private_host() -> str:
    for address in get_host_addresses(use_ipv4=True, use_ipv6=False):
        try:
            return lan_ip(address)
        except ValueError:
            continue
    pytest.skip("The integration test needs a private IPv4 interface for host ICE.")


def _device_app(service: PeerNetworkService, workspace: str):
    app = FastAPI()
    api = PeerApiDomain(core=None)
    api._service = service
    remote_api = RemoteWorkspaceApiDomain(api)
    remote_api.peer_bridge.install(service, workspace)
    register_peer_routes(app, SimpleNamespace(peer_api=api))
    app.get("/api/remote-workers")(remote_api.list_workers)
    app.post("/api/remote-workers/directories")(remote_api.list_worker_directories)
    app.post("/api/remote-workers/{worker_id}/wait-online")(remote_api.wait_worker_online)
    return app, api, remote_api


@asynccontextmanager
async def _serve(app: FastAPI):
    with socket.socket() as listener:
        listener.bind(("0.0.0.0", 0))
        host_port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.01)
            yield host_port
        finally:
            server.should_exit = True
            await task


def test_lan_paired_devices_support_bidirectional_remote_execution(tmp_path):
    pytest.importorskip("aiortc")
    ip = _private_host()

    async def wait_for(predicate):
        async with asyncio.timeout(25):
            while not predicate():
                await asyncio.sleep(0.02)

    async def scenario():
        def new_device(name: str):
            root = tmp_path / name
            workspace = root / "workspace"
            workspace.mkdir(parents=True)
            (workspace / f"{name}.txt").write_text(f"hello from {name}", encoding="utf-8")
            (workspace / f"{name}-dir").mkdir()
            core = SimpleNamespace(
                graph_api=SimpleNamespace(list_graphs=lambda request: {"graphs": []}),
            )
            operations = PeerOperations(core, DeliveryJournal(root / "deliveries.sqlite3"))
            service = PeerNetworkService(root, operations, device_chat=False, egress_enabled=False)
            return service, workspace

        first, first_ws = new_device("first")
        second, second_ws = new_device("second")
        await first.configure(DeviceSetup(enabled=False, server_ip="", display_name="Device A").connection_settings())
        await second.configure(DeviceSetup(enabled=False, server_ip="", display_name="Device B").connection_settings())

        first_app, first_api, first_remote = _device_app(first, str(first_ws))
        second_app, second_api, second_remote = _device_app(second, str(second_ws))
        transport = CurlHttpTransport()

        async def request_json(port: int, path: str, method: str = "GET", body=None):
            return await transport.request_async(
                url=f"http://127.0.0.1:{port}{path}",
                method=method,
                headers={"Content-Type": "application/json"},
                body=json.dumps(body).encode() if body is not None else None,
                follow_redirects=False,
                trust_env=False,
                timeout_sec=25,
            )

        try:
            async with _serve(first_app) as first_port, _serve(second_app) as second_port:
                first_id, second_id = first.identity.peer_id, second.identity.peer_id

                # Before pairing, neither device sees any remote workers and coordinator is off.
                assert not first.coordinator_connected and not second.coordinator_connected
                assert (await request_json(first_port, "/api/remote-workers")).json() == {"workers": []}
                assert (await request_json(second_port, "/api/remote-workers")).json() == {"workers": []}

                # Pair Device A -> Device B over LAN only.
                invited = await request_json(first_port, "/api/peers/lan", "POST", {"ip": ip, "port": second_port})
                assert invited.status_code == 200, invited.body
                row = second.lan_pairs.rows[first_id]
                accepted = await request_json(second_port, "/api/peers/pairing/lan", "POST", {
                    "target": first_id, "action": "accept", "invitation": row.invitation,
                })
                assert accepted.status_code == 200, accepted.body
                await first.connections.wait_connected(second_id, timeout=25)
                await second.connections.wait_connected(first_id, timeout=5)

                # Register a directly attached standalone worker on Device B as well.
                second_remote.broker.register({
                    "protocol_version": 2,
                    "worker_id": "lan-hosted",
                    "token": "secret-token",
                    "display_name": "Hosted on B",
                    "host_kind": "standalone",
                    "workspace_path": str(second_ws),
                    "capabilities": ["read_file"],
                }, "10.0.0.2")

                # Both sides discover each other via /api/remote-workers without any coordinator.
                await wait_for(lambda: len(first.remote.workers()) >= 1 and len(second.remote.workers()) >= 1)
                a_catalog = (await request_json(first_port, "/api/remote-workers")).json()["workers"]
                b_catalog = (await request_json(second_port, "/api/remote-workers")).json()["workers"]

                assert {w["display_name"] for w in a_catalog} == {"Device B", "Hosted on B"}
                assert all(w["connection_kind"] == "lan" and w["online"] for w in a_catalog)
                assert [(w["display_name"], w["connection_kind"]) for w in b_catalog] == [
                    ("Hosted on B", "direct"),
                    ("Device A", "lan"),
                ]
                b_lan_workers = [w for w in b_catalog if w["connection_kind"] == "lan"]
                assert len(b_lan_workers) == 1 and b_lan_workers[0]["online"]
                assert first_id not in second.store.lan_devices

                b_runtime_id = next(w["worker_id"] for w in a_catalog if w["host_kind"] == "runtime")
                a_runtime_id = b_lan_workers[0]["worker_id"]

                # Dedicated remote directory channel is enforced on main agentpark.v1 channel.
                with pytest.raises(RuntimeError, match="dedicated remote directory channel"):
                    await first.connections.links[second_id].channel.call(PeerCall(operation="remote_directory"))

                # Initiator A executes read_file and list_directories on B over LAN.
                read_b = await first.remote.call(b_runtime_id, RemoteRequest(
                    action="execute", worker_id=b_runtime_id, task_id="lan-read-b",
                    tool_name="read_file", arguments={"file_path": "second.txt"},
                    working_path=str(second_ws), timeout_seconds=10.0,
                ))
                assert json.loads(read_b["result"])["content"] == "hello from second"

                browse_b = await request_json(first_port, "/api/remote-workers/directories", "POST", {
                    "worker_id": b_runtime_id, "path": str(second_ws),
                })
                assert browse_b.status_code == 200, browse_b.body
                assert [entry["name"] for entry in browse_b.json()["files"]] == ["second-dir"]

                # Recipient B (without A's LAN IP saved) executes read_file and list_directories on A over LAN.
                read_a = await second.remote.call(a_runtime_id, RemoteRequest(
                    action="execute", worker_id=a_runtime_id, task_id="lan-read-a",
                    tool_name="read_file", arguments={"file_path": "first.txt"},
                    working_path=str(first_ws), timeout_seconds=10.0,
                ))
                assert json.loads(read_a["result"])["content"] == "hello from first"

                browse_a = await request_json(second_port, "/api/remote-workers/directories", "POST", {
                    "worker_id": a_runtime_id, "path": str(first_ws),
                })
                assert browse_a.status_code == 200, browse_a.body
                assert [entry["name"] for entry in browse_a.json()["files"]] == ["first-dir"]

                # Coordinator reset must not discard LAN remote workers, and duplicate cloud host is deduplicated.
                first.remote.hosts[second_id] = RemoteHost.model_validate({
                    "peer_id": second_id,
                    "remote_workers": second.remote.describe()["remote_workers"],
                })
                deduped = first.remote.workers()
                assert len(deduped) == 2
                assert all(w["connection_kind"] == "lan" for w in deduped)
                first.remote.reset()
                assert len(first.remote.workers()) == 2
                assert all(w["connection_kind"] == "lan" for w in first.remote.workers())

                # Read-only grant on Device B blocks remote_workspace execution from A.
                await second.grant(PeerGrant(peer_id=first_id, name="Device A", read_only=True))
                blocked = await request_json(first_port, "/api/remote-workers/directories", "POST", {
                    "worker_id": b_runtime_id, "path": str(second_ws),
                })
                assert blocked.status_code == 400 and "read-only" in blocked.body
                await second.grant(PeerGrant(peer_id=first_id, name="Device A", read_only=False))

                # Dropping the LAN link and calling wait-online reconnects automatically on initiator A.
                await first.connections.remove(second_id)
                assert not first.remote.workers()
                reconnected = await request_json(
                    first_port, f"/api/remote-workers/{b_runtime_id}/wait-online", "POST", {"timeout_seconds": 10},
                )
                assert reconnected.status_code == 200, reconnected.body
                assert reconnected.json()["worker"]["worker_id"] == b_runtime_id
                assert reconnected.json()["worker"]["connection_kind"] == "lan"

                # Revoking removes the LAN device from remote workers and rejects further calls.
                revoked = await request_json(first_port, f"/api/peers/{second_id}", "DELETE")
                assert revoked.status_code == 200
                assert (await request_json(first_port, "/api/remote-workers")).json() == {"workers": []}
                offline = await request_json(
                    first_port, f"/api/remote-workers/{b_runtime_id}/wait-online", "POST", {"timeout_seconds": 0.2},
                )
                assert offline.status_code == 409
        finally:
            first_remote.close()
            second_remote.close()
            await asyncio.gather(first.stop(), second.stop())

    asyncio.run(scenario())
