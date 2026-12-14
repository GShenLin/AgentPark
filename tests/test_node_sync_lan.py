"""Real LAN WebRTC memory sync: bidirectional sync, grant enforcement, reconnect, and deduplication."""
from __future__ import annotations

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import uvicorn
from aioice.ice import get_host_addresses
from fastapi import FastAPI, HTTPException, Request

from src.node_storage.node_memory_records import read_jsonl_records, write_jsonl_records
from src.peer_network.contracts import DeviceSetup, PeerGrant
from src.peer_network.delivery import DeliveryJournal
from src.peer_network.lan_contracts import lan_ip
from src.peer_network.service import PeerNetworkService
from src.providers.curl_transport import CurlHttpTransport
from src.web_backend.access_api import AccessApiDomain
from src.web_backend.node_sync.blobs import write_json
from src.web_backend.node_sync.jobs import SyncJobs
from src.web_backend.node_sync.routes import register_node_sync_routes
from src.web_backend.node_sync.service import SyncService
from src.web_backend.peer_api import PeerApiDomain, register_peer_routes
from src.web_backend.peer_operations import PeerOperations
from tests.test_node_sync import core_for, make_node, record


def _private_host() -> str:
    for address in get_host_addresses(use_ipv4=True, use_ipv6=False):
        try:
            return lan_ip(address)
        except ValueError:
            continue
    pytest.skip("The integration test needs a private IPv4 interface for host ICE.")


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


def test_lan_paired_devices_bidirectional_memory_sync_and_permissions(tmp_path):
    pytest.importorskip("aiortc")
    ip = _private_host()

    async def scenario():
        def new_device(name: str, display_name: str):
            root = tmp_path / name
            core = core_for(root)
            def save_graph(graph_id: str, payload: dict, request=None):
                graph = payload.get("graph") or {"id": graph_id, "name": graph_id, "output_routes": {}}
                write_json(root / graph_id / "config.json", graph)
                return {"ok": True, "graph": graph}
            core.graph_api.save_graph = save_graph
            core.access_api = AccessApiDomain()
            core.remote_api = SimpleNamespace(
                list_remotes=lambda request: {"remotes": [
                    {"id": "default", "name": "Default", "host": "127.0.0.1", "port": 8788},
                ]},
            )
            peer_api = PeerApiDomain(core)
            core.peer_api = peer_api
            operations = PeerOperations(core, DeliveryJournal(root / "deliveries.sqlite3"))
            service = PeerNetworkService(root / ".peer", operations, device_chat=False, egress_enabled=False)
            peer_api._service = service

            app = FastAPI()
            sync_service = SyncService(core, root / ".sync")
            jobs = register_node_sync_routes(app, core, service=sync_service)
            register_peer_routes(app, core)
            return root, core, service, jobs, app

        root_a, core_a, peer_a, jobs_a, app_a = new_device("first", "Device A")
        root_b, core_b, peer_b, jobs_b, app_b = new_device("second", "Device B")

        node_a = make_node(root_a, "source", "Agent")
        node_b = make_node(root_b, "target", "Worker")
        make_node(root_b, "secret", "Hidden")
        picture = node_a / "picture.png"
        picture.write_bytes(b"lan-chunked-attachment" * 20000)
        user_msg = record("u1", "user", "局域网同步测试")
        user_msg["parts"].append({
            "type": "resource",
            "resource": {"id": "p", "uri": str(picture), "kind": "image", "name": picture.name},
        })
        write_jsonl_records(
            str(node_a / "archive/2026-09-27/messages.jsonl"),
            [user_msg, record("p1", "assistant_progress"), record("a1", "assistant")],
        )

        await peer_a.configure(DeviceSetup(enabled=False, server_ip="", display_name="Device A").connection_settings())
        await peer_b.configure(DeviceSetup(enabled=False, server_ip="", display_name="Device B").connection_settings())

        transport = CurlHttpTransport()

        async def api(port: int, path: str, method: str = "GET", body=None):
            return await transport.request_async(
                url=f"http://127.0.0.1:{port}{path}",
                method=method,
                headers={"Content-Type": "application/json"},
                body=json.dumps(body).encode() if body is not None else None,
                follow_redirects=False,
                trust_env=False,
                timeout_sec=30,
            )

        async def wait_job(port: int, job_id: str):
            async with asyncio.timeout(25):
                while True:
                    res = await api(port, f"/api/node-sync/jobs/{job_id}")
                    assert res.status_code == 200, res.body
                    data = res.json()
                    if data["state"] not in {"preparing", "applying"}:
                        return data
                    await asyncio.sleep(0.03)

        try:
            async with _serve(app_a) as port_a, _serve(app_b) as port_b:
                id_a, id_b = peer_a.identity.peer_id, peer_b.identity.peer_id

                # Without a cloud authorization server, /api/node-sync/cloud returns disconnected + empty origin cleanly.
                cloud_status = await api(port_a, "/api/node-sync/cloud")
                assert cloud_status.status_code == 200, cloud_status.body
                assert cloud_status.json() == {"connected": False, "origin": ""}

                # Before pairing, only local default remote is listed.
                assert [r["id"] for r in (await api(port_a, "/api/node-sync/remotes")).json()["remotes"]] == ["default"]

                # Pair Device A -> Device B over LAN only.
                invited = await api(port_a, "/api/peers/lan", "POST", {"ip": ip, "port": port_b})
                assert invited.status_code == 200, invited.body
                row = peer_b.lan_pairs.rows[id_a]
                accepted = await api(port_b, "/api/peers/pairing/lan", "POST", {
                    "target": id_a, "action": "accept", "invitation": row.invitation,
                })
                assert accepted.status_code == 200, accepted.body
                await peer_a.connections.wait_connected(id_b, timeout=25)
                await peer_b.connections.wait_connected(id_a, timeout=5)

                # Both sides see each other as LAN interconnected peers in memory sync remotes.
                remotes_a = (await api(port_a, "/api/node-sync/remotes")).json()["remotes"]
                remotes_b = (await api(port_b, "/api/node-sync/remotes")).json()["remotes"]
                peer_entry_on_a = next(r for r in remotes_a if r["id"] == f"peer:{id_b}")
                peer_entry_on_b = next(r for r in remotes_b if r["id"] == f"peer:{id_a}")
                assert peer_entry_on_a["kind"] == "peer" and peer_entry_on_a["connection_kind"] == "lan"
                assert peer_entry_on_a["available"] is True and peer_entry_on_a["state"] == "已连接"
                assert peer_entry_on_a["address"] == f"{ip}:{port_b}"
                assert peer_entry_on_b["kind"] == "peer" and peer_entry_on_b["connection_kind"] == "lan"
                assert peer_entry_on_b["available"] is True and peer_entry_on_b["state"] == "已连接"
                assert peer_entry_on_b["address"] == ""
                assert id_a not in peer_b.store.lan_devices

                # 1. Initiator A pushes agent conversation + chunked attachment to B over LAN WebRTC.
                push_job = (await api(port_a, "/api/node-sync/jobs", "POST", {
                    "source": {"remote_id": "default", "graph_id": "source", "node_id": "Agent"},
                    "target": {"remote_id": f"peer:{id_b}", "graph_id": "target", "node_id": "Worker"},
                })).json()
                ready = await wait_job(port_a, push_job["id"])
                assert ready["state"] == "ready" and ready["result"]["added"] == 2, ready
                assert not (node_b / "archive/2026-09-27/messages.jsonl").exists()

                committed = await api(port_a, f"/api/node-sync/jobs/{push_job['id']}/commit", "POST", {})
                assert committed.status_code == 200, committed.body
                done = await wait_job(port_a, push_job["id"])
                assert done["state"] == "complete", done
                records = read_jsonl_records(str(node_b / "archive/2026-09-27/messages.jsonl"))
                assert [r["id"] for r in records] == ["u1", "a1"]
                assert next((node_b / "sync_attachments").rglob("*.png")).read_bytes() == picture.read_bytes()

                # Incremental second preview detects 0 new messages.
                again = (await api(port_a, "/api/node-sync/jobs", "POST", {
                    "source": {"remote_id": "default", "graph_id": "source", "node_id": "Agent"},
                    "target": {"remote_id": f"peer:{id_b}", "graph_id": "target", "node_id": "Worker"},
                })).json()
                again_ready = await wait_job(port_a, again["id"])
                assert again_ready["state"] == "ready" and again_ready["result"]["added"] == 0

                # 2. Recipient B (without A's LAN IP stored) pulls whole graph from A over LAN WebRTC!
                created_graph = await api(port_b, "/api/node-sync/catalog/default/graphs", "POST", {
                    "id": "pulled", "name": "Pulled From A",
                })
                assert created_graph.status_code == 200, created_graph.body
                pull_job = (await api(port_b, "/api/node-sync/jobs", "POST", {
                    "source": {"remote_id": f"peer:{id_a}", "graph_id": "source"},
                    "target": {"remote_id": "default", "graph_id": "pulled"},
                })).json()
                pull_ready = await wait_job(port_b, pull_job["id"])
                assert pull_ready["state"] == "ready" and pull_ready["result"]["added"] == 2, pull_ready
                await api(port_b, f"/api/node-sync/jobs/{pull_job['id']}/commit", "POST", {})
                pull_done = await wait_job(port_b, pull_job["id"])
                assert pull_done["state"] == "complete", pull_done
                assert (root_b / "pulled/Agent/config.json").exists()

                # 3. Read-only grant on B blocks A from syncing with B.
                await peer_b.grant(PeerGrant(peer_id=id_a, name="Device A", read_only=True))
                blocked = await api(port_a, f"/api/node-sync/catalog/peer:{id_b}")
                assert blocked.status_code == 409 and "read-only" in blocked.body

                # 4. graph_ids grant restriction filters catalog and blocks unshared graphs.
                await peer_b.grant(PeerGrant(peer_id=id_a, name="Device A", read_only=False, graph_ids=["target"]))
                filtered_catalog = await api(port_a, f"/api/node-sync/catalog/peer:{id_b}")
                assert filtered_catalog.status_code == 200, filtered_catalog.body
                assert [g["id"] for g in filtered_catalog.json()["graphs"]] == ["target"]
                denied_secret = await api(port_a, f"/api/node-sync/catalog/peer:{id_b}?graph_id=secret")
                assert denied_secret.status_code == 409 and "not shared" in denied_secret.body
                denied_create = await api(port_a, f"/api/node-sync/catalog/peer:{id_b}/graphs", "POST", {
                    "id": "unshared_new", "name": "Unshared",
                })
                assert denied_create.status_code == 409 and "not shared" in denied_create.body
                await peer_b.grant(PeerGrant(peer_id=id_a, name="Device A", read_only=False, graph_ids=[]))

                # 5. Non-owner remote HTTP client cannot list peer remotes or inspect a peer job.
                remote_req = Request({"type": "http", "headers": [(b"host", b"127.0.0.1")], "client": ("192.0.2.9", 9999)})
                assert jobs_a.peers.remotes(remote_req) == []
                with pytest.raises(HTTPException) as exc_info:
                    jobs_a.get(push_job["id"], remote_req)
                assert exc_info.value.status_code == 403

                # 6. Dropping the LAN link shows B as unavailable on B (no saved address) and dialable on A;
                #    calling B from A reconnects on demand automatically.
                await peer_a.connections.remove(id_b)
                await peer_b.connections.remove(id_a)
                b_offline = next(r for r in (await api(port_b, "/api/node-sync/remotes")).json()["remotes"] if r["id"] == f"peer:{id_a}")
                assert b_offline["available"] is False and b_offline["state"] == "未连接"
                a_dialable = next(r for r in (await api(port_a, "/api/node-sync/remotes")).json()["remotes"] if r["id"] == f"peer:{id_b}")
                assert a_dialable["available"] is True and a_dialable["state"] == "可直连"

                reconnected_catalog = await api(port_a, f"/api/node-sync/catalog/peer:{id_b}")
                assert reconnected_catalog.status_code == 200, reconnected_catalog.body
                assert any(g["id"] == "target" for g in reconnected_catalog.json()["graphs"])
        finally:
            await asyncio.to_thread(jobs_a.cloud.close)
            await asyncio.to_thread(jobs_b.cloud.close)
            await asyncio.gather(peer_a.stop(), peer_b.stop())

    asyncio.run(scenario())


def test_remotes_deduplicates_paired_peer_and_cloud_device(tmp_path):
    peer_online = "a" * 64
    peer_offline = "b" * 64
    peer_both_off = "c" * 64
    cloud_only = "d" * 64

    core = SimpleNamespace(
        remote_api=SimpleNamespace(list_remotes=lambda _: {"remotes": [
            {"id": "default", "name": "Default", "host": "127.0.0.1", "port": 8788},
        ]}),
    )
    jobs = SyncJobs(SimpleNamespace(root=tmp_path, core=core))
    jobs.peers.remotes = lambda _: [
        {"id": f"peer:{peer_online}", "name": "LAN Online", "kind": "peer", "connection_kind": "lan",
         "address": "192.168.1.10:8788", "available": True, "state": "已连接"},
        {"id": f"peer:{peer_offline}", "name": "LAN Offline", "kind": "peer", "connection_kind": "lan",
         "address": "", "available": False, "state": "未连接"},
        {"id": f"peer:{peer_both_off}", "name": "Both Offline", "kind": "peer", "connection_kind": "lan",
         "address": "", "available": False, "state": "未连接"},
    ]
    jobs.cloud.remotes = lambda _: [
        {"id": f"cloud:0123456789abcdef:{peer_online}", "name": "LAN Online", "kind": "cloud",
         "address": "https://center.test", "available": True, "state": "在线"},
        {"id": f"cloud:0123456789abcdef:{peer_offline}", "name": "LAN Offline", "kind": "cloud",
         "address": "https://center.test", "available": True, "state": "在线"},
        {"id": f"cloud:0123456789abcdef:{peer_both_off}", "name": "Both Offline", "kind": "cloud",
         "address": "https://center.test", "available": False, "state": "未启用云端访问"},
        {"id": f"cloud:0123456789abcdef:{cloud_only}", "name": "Cloud Only", "kind": "cloud",
         "address": "https://center.test", "available": True, "state": "在线"},
    ]
    result = jobs.remotes(None)["remotes"]
    assert [r["id"] for r in result] == [
        "default",
        f"peer:{peer_online}",
        f"peer:{peer_both_off}",
        f"cloud:0123456789abcdef:{peer_offline}",
        f"cloud:0123456789abcdef:{cloud_only}",
    ]
