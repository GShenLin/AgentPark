import asyncio
from pathlib import Path
import time
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
import pytest
from pydantic import ValidationError

from nodes.agent_plugin_api_loader import register_installed_plugin_apis
from src.cli_provider_runtime.gateway_dispatch import GatewayDispatchResult
from src.peer_network.egress_channel import EgressChannel
from src.peer_network.service import PeerNetworkService
from src.public_gateway.peer import ModelRequest, PeerModelGateway
from src.public_gateway.service import PublicGatewayService
from src.web_backend.peer_api import PeerApiDomain
from tests.test_peer_egress import _coordinator
from tests.test_public_gateway_realtime import ANSWER, FRAME, ITEM_ID, OFFER, gateway as voice_gateway


def test_peer_voice_call_screen_and_end(tmp_path, voice_gateway):
    pytest.importorskip("aiortc")
    g = voice_gateway

    async def run():
        a = PeerNetworkService(tmp_path / "caller", None)
        b = PeerNetworkService(tmp_path / "host", None)
        b.model_gateway = PeerModelGateway(b, g.service)
        app = FastAPI()
        register_installed_plugin_apis(app, plugin_root=str(Path(__file__).parents[1] / "plugins" / "peer-model"),
                                      runtime_root=str(tmp_path), resource_root=str(tmp_path),
                                      core=SimpleNamespace(peer_api=SimpleNamespace(service=a)))
        url = "/api/peer-model/" + b.identity.peer_id + "/v1/realtime"
        async with _coordinator(a, b), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8788",
            headers={"Authorization": "Bearer " + g.key["key"]},
        ) as client:
            assert (await client.post(url + "/calls", json={})).status_code == 400
            answer = await client.post(url + "/calls", json=OFFER)
            assert answer.status_code == 201 and answer.json()["sdp"] == ANSWER
            assert len(g.sent) == 1
            session = {"session_id": answer.json()["session_id"]}
            other = g.store.create_key({"name": "another caller"})
            denied = await client.post(url + "/end", json=session,
                                       headers={"Authorization": "Bearer " + other["key"]})
            assert denied.status_code == 404 and not g.closed.is_set()
            frame = {**session, "frame": FRAME}
            assert (await client.post(url + "/screen", json=frame)).json() == {"item_id": ITEM_ID}
            assert (await client.post(url + "/end", json=session)).json() == {"closed": True}
            assert g.closed.is_set()
            assert (await client.post(url + "/screen", json=frame)).status_code == 404
            assert (await client.post(url + "/unknown", json={})).status_code == 404

    asyncio.run(run())


def test_model_protocol_rejects_arbitrary_operations_and_invalid_frames():
    msg = dict(operation="models", size=0, authorization="Bearer local-key")
    for changes in (dict(operation="/api/system/restart"), dict(url="http://localhost"),
                    dict(size=2**31), dict(size=-1), dict(authorization="Bearer test\r\nX: b")):
        with pytest.raises(ValidationError):
            ModelRequest(**{**msg, **changes})


def test_model_device_choices_are_paired_and_use_backend_port(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTPARK_SERVER_PORT", "9777")
    network = PeerNetworkService(tmp_path, None)
    peer = "a" * 64
    lan = "b" * 64
    for store, key, state in [
        (network.cloud_pairs.devices, peer, "linked"),
        (network.lan_pairs.rows, peer, "linked"),
        (network.lan_pairs.rows, lan, "linked"),
        (network.lan_pairs.rows, "c" * 64, "incoming"),
        (network.cloud_pairs.devices, "d" * 64, "outgoing"),
        (network.cloud_pairs.devices, network.identity.peer_id, "linked"),
    ]:
        store[key] = SimpleNamespace(peer_id=key, name="电脑", state=state)
    api = PeerApiDomain(None)
    api._service = network
    app = FastAPI()
    register_installed_plugin_apis(app, plugin_root=str(Path(__file__).parents[1] / "plugins" / "peer-model"),
                                  runtime_root=str(tmp_path), resource_root=str(tmp_path),
                                  core=SimpleNamespace(peer_api=api))

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1:8788") as client:
            path = "/api/peer-model/devices"
            assert (await client.get(path, headers={"origin": "https://example.org"})).status_code == 403
            result = (await client.get(path)).json()
            assert result["devices"] == [
                {"id": key, "name": "电脑", "connected": False,
                 "baseUrl": f"http://127.0.0.1:9777/api/peer-model/{key}/v1"}
                for key in (peer, lan)
            ]

    asyncio.run(run())


def test_real_device_stream_with_plugin(tmp_path, monkeypatch):
    pytest.importorskip("aiortc")
    monkeypatch.setattr("src.public_gateway.peer.HEARTBEAT_SECONDS", .04)
    calls = []
    payload = {"model": "example", "stream": True, "messages": [{"role": "user", "content": "中文" * 60000}]}

    def dispatch(protocol, data, **kwargs):
        kwargs["on_route"]({"providerId": "test", "upstreamModel": "example"})
        calls.append((protocol, data))

        def stream():
            yield b'data: {"cho'
            time.sleep(.08)
            yield b'ices":[]}\n\n'
            time.sleep(.12)
            yield b'data: [DONE]\n\n'
        return GatewayDispatchResult(200, "text/event-stream", stream=stream())

    async def run():
        a = PeerNetworkService(tmp_path / "a", None)
        b = PeerNetworkService(tmp_path / "b", None)
        gateway = PublicGatewayService(str(tmp_path))
        key = gateway.store.create_key({"name": "test device"})
        gateway.dispatch = dispatch
        gateway.models = lambda *args, **kwargs: {"data": [{"id": "example"}]}
        b.model_gateway = PeerModelGateway(b, gateway)
        core = SimpleNamespace(peer_api=SimpleNamespace(service=a))
        app = FastAPI()
        register_installed_plugin_apis(app, plugin_root=str(Path(__file__).parents[1] / "plugins" / "peer-model"),
                                      runtime_root=str(tmp_path), resource_root=str(tmp_path), core=core)
        url = "/api/peer-model/" + b.identity.peer_id + "/v1"
        async with _coordinator(a, b), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8788",
            headers={"Authorization": "Bearer " + key["key"]},
        ) as client:
            assert (await client.get(url + "/models", headers={"origin": "https://example.com"})).status_code == 403
            assert (await client.get(url + "/models", headers={"authorization": "Bearer wrong"})).status_code == 401
            with monkeypatch.context() as cold:
                cold.setattr(a.cloud_pairs, "ready", False)
                cold.setattr(a.cloud_pairs, "devices", {})
                pending = asyncio.create_task(client.get(url + "/models"))
                await asyncio.sleep(.15)
                assert not pending.done()
            assert (await pending).json() == {"data": [{"id": "example"}]}
            assert (await client.get(url.replace(b.identity.peer_id, "0" * 64) + "/models")).status_code == 403
            res = await client.post(url + "/chat/completions", json=payload)
            assert res.status_code == 200
            assert res.headers["x-request-id"].startswith("req_")
            assert b": peer-gateway\n\n" in res.content
            assert res.content.replace(b": peer-gateway\n\n", b"") == b'data: {"choices":[]}\n\ndata: [DONE]\n\n'
            assert b'data: {"choices":[]}\n\n' in res.content
            assert calls == [("chat_completions", payload)]
            send_bytes = EgressChannel.send_bytes

            async def drop_after_first_data(wire, data):
                await send_bytes(wire, data)
                if data.startswith(b"data: "):
                    asyncio.get_running_loop().call_later(.02, wire.close)

            with monkeypatch.context() as cut:
                cut.setattr(EgressChannel, "send_bytes", drop_after_first_data)
                with pytest.raises(ConnectionError, match="channel closed"):
                    await client.post(url + "/chat/completions", json=payload)
            assert len(calls) == 2
            gateway.store.delete_key(key["id"])
            assert (await client.post(url + "/chat/completions", json=payload)).status_code == 401
            assert len(calls) == 2
        assert not b.model_gateway.tasks

    asyncio.run(run())
