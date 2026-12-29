"""Local provider Base URL: /api/peer-model/{peer_id}/v1, one channel per request."""
import asyncio
import json
import os
import re
from typing import Literal

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from src.peer_network.egress_channel import EgressChannel
from src.web_backend.request_access import is_direct_desktop_request

CHANNEL = "agentpark.models.v1"
PREFIX = "/api/peer-model/{peer_id}/v1"


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: int = Field(ge=200, le=599)
    request_id: str = Field(pattern=r"^req_[0-9a-f]{32}$")
    mime: Literal["application/json", "text/event-stream", "text/plain"]


class ModelResponse(StreamingResponse):
    def __init__(self, wire, reply):
        self.wire = wire
        super().__init__(self.frames(), status_code=reply.status, media_type=reply.mime,
                         headers={"x-request-id": reply.request_id, "Cache-Control": "no-store"})

    async def frames(self):
        while True:
            frame = await self.wire.read()
            if frame == "eof":
                return
            if not isinstance(frame, bytes):
                raise ConnectionError("Unexpected model channel frame")
            yield frame
            self.wire.control("ack")

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.wire.close()


async def exchange(wire, operation, authorization, body):
    async with asyncio.timeout(12):
        await wire.wait_open()
        if await wire.read() != "ready":
            raise ConnectionError("Peer did not accept the model channel")
        wire.control(json.dumps({"operation": operation, "size": len(body), "authorization": authorization}))
        response = await wire.read()
        if response == "unauthorized":
            raise HTTPException(401, "Invalid gateway endpoint key")
        if response != "send":
            raise ConnectionError("Peer refused model upload")
    reader = asyncio.StreamReader()
    reader.feed_data(body)
    reader.feed_eof()
    async with asyncio.timeout(60):
        await wire._while_connected(wire._upload(reader))
    async with asyncio.timeout(180):
        header = await wire.read()
        if not isinstance(header, str):
            raise ValueError("Expected response headers")
        return Reply.model_validate_json(header)


async def model_link(network, peer_id):
    # Restart recovery can run before the coordinator delivers the first directory.
    async with asyncio.timeout(30):
        while (network.store.settings.enabled and not network.cloud_pairs.ready
               and not network.paired(peer_id, lan=True)):
            await asyncio.sleep(.1)
    if not network.paired(peer_id, lan=True):
        raise HTTPException(403, "Model device is not paired")
    if network.connections.status(peer_id) != "connected":
        await network.connect(peer_id)
        try:
            return await network.connections.wait_connected(peer_id, timeout=40)
        except TimeoutError:
            # A stale outstanding offer is replaceable after 40 s. No model data
            # has been sent, so it is safe to negotiate the transport again.
            await network.connect(peer_id)
    return await network.connections.wait_connected(peer_id)


async def relay(network, peer_id, request, operation):
    if not is_direct_desktop_request(request) or request.headers.get("origin"):
        raise HTTPException(403, "Only direct local provider requests are allowed")
    if not re.fullmatch("[0-9a-f]{64}", peer_id):
        raise HTTPException(403, "Model device is not paired")
    authorization = request.headers.get("authorization", "")
    if not re.fullmatch(r"Bearer [!-~]{1,1017}", authorization):
        raise HTTPException(401, "A gateway endpoint key is required")
    if request.url.query:
        raise HTTPException(400, "Query parameters are not supported")
    body = await request.body()
    if (operation == "models") != (not body):
        raise HTTPException(400, "Unexpected request body")
    if len(body) > 32 * 1024 * 1024:
        raise HTTPException(413, "Model request exceeds 32 MiB")
    wire = None
    try:
        async with asyncio.timeout(105):
            link = await model_link(network, peer_id)
        if await request.is_disconnected():
            raise HTTPException(499, "Local model client disconnected")
        if link.portal or not network.paired(peer_id, lan=link.lan):
            raise HTTPException(403, "Model device is no longer paired")
        wire = EgressChannel(link.pc.createDataChannel(CHANNEL, ordered=True), max_text_length=2048)
        call = asyncio.create_task(exchange(wire, operation, authorization, body))
        try:
            while not call.done():
                await asyncio.wait((call,), timeout=0.25)
                if await request.is_disconnected():
                    raise HTTPException(499, "Local model client disconnected")
            reply = call.result()
        finally:
            if not call.done():
                call.cancel()
                await asyncio.gather(call, return_exceptions=True)
        response = ModelResponse(wire, reply)
        wire = None  # The response now owns the lifetime, including cancellation.
        return response
    except TimeoutError as exc:
        raise HTTPException(504, "Device model channel timed out. Delivery may be unknown.") from exc
    except (ConnectionError, ValueError, PermissionError, RuntimeError) as exc:
        raise HTTPException(502, "Device model channel failed. Request was not replayed.") from exc
    finally:
        if wire is not None:
            wire.close()


def get_api_routes(context):
    async def devices(request: Request):
        api = context.core.peer_api
        api.require_peer_settings_access(request)
        network = api.service
        # The desktop backend owns the provider. A browser or Board may use a different port.
        port = int(os.environ["AGENTPARK_SERVER_PORT"])
        rows = {}
        for device in (*network.lan_pairs.rows.values(), *network.cloud_pairs.devices.values()):
            peer = device.peer_id
            if device.state != "linked" or peer == network.identity.peer_id:
                continue
            rows[peer] = {
                "id": peer, "name": device.name,
                "connected": network.connections.status(peer) == "connected",
                "baseUrl": f"http://127.0.0.1:{port}" + PREFIX.format(peer_id=peer),
            }
        return {"devices": list(rows.values()),
                "pending": network.store.settings.enabled and not network.cloud_pairs.ready}

    async def models(peer_id: str, request: Request):
        return await relay(context.core.peer_api.service, peer_id, request, "models")

    async def chat(peer_id: str, request: Request):
        return await relay(context.core.peer_api.service, peer_id, request, "chat")

    async def realtime_calls(peer_id: str, request: Request):
        return await relay(context.core.peer_api.service, peer_id, request, "realtime_calls")

    async def realtime_screen(peer_id: str, request: Request):
        return await relay(context.core.peer_api.service, peer_id, request, "realtime_screen")

    async def realtime_end(peer_id: str, request: Request):
        return await relay(context.core.peer_api.service, peer_id, request, "realtime_end")

    return [{"method": "get", "path": "/api/peer-model/devices", "handler": devices},
            {"method": "get", "path": PREFIX + "/models", "handler": models},
            {"method": "post", "path": PREFIX + "/chat/completions", "handler": chat},
            {"method": "post", "path": PREFIX + "/realtime/calls", "handler": realtime_calls},
            {"method": "post", "path": PREFIX + "/realtime/screen", "handler": realtime_screen},
            {"method": "post", "path": PREFIX + "/realtime/end", "handler": realtime_end}]
