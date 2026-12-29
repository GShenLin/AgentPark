"""Serve the public model API over authenticated, ordered device channels only."""
import asyncio
import json
import logging
import traceback
from typing import Literal

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.peer_network.egress_channel import EgressChannel
from src.peer_network.egress_contract import OPEN_SECONDS, TUNNEL_CAPACITY, TUNNEL_SECONDS

from .routes import register_public_gateway_routes

LOG = logging.getLogger(__name__)
OPERATIONS = {
    "models": ("GET", "/v1/models"),
    "chat": ("POST", "/v1/chat/completions"),
    "realtime_calls": ("POST", "/v1/realtime/calls"),
    "realtime_screen": ("POST", "/v1/realtime/screen"),
    "realtime_end": ("POST", "/v1/realtime/end"),
}
HEARTBEAT_SECONDS = 12


class ModelRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    operation: Literal["models", "chat", "realtime_calls", "realtime_screen", "realtime_end"]
    authorization: str = Field(pattern=r"^Bearer [!-~]+$", max_length=1024, repr=False)
    size: int = Field(ge=0, le=32 * 1024 * 1024)


class PeerModelGateway:
    def __init__(self, network, service):
        self.network = network
        self.service = service
        # Isolate the gateway from workspace, plugin and administration routes.
        self.app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        register_public_gateway_routes(self.app, service)
        self.tasks = set()

    def accept(self, peer, link, channel):
        if len(self.tasks) >= TUNNEL_CAPACITY:
            channel.close()
            return
        stream = EgressChannel(channel, max_text_length=2048)
        task = asyncio.create_task(self._serve(peer, link, stream), name="peer-model")
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def _allowed(self, peer, link, *, established=False):
        return (not link.portal and self.network.connections.links.get(peer) is link
                and (self.network.paired(peer, lan=link.lan)
                     or (established and self.network.cloud_pairs.allows_established(peer, link))))

    async def _serve(self, peer, link, stream):
        try:
            async with asyncio.timeout(TUNNEL_SECONDS):
                async with asyncio.timeout(OPEN_SECONDS):
                    await stream.wait_open()
                    if not self._allowed(peer, link):
                        return
                    stream.control("ready")
                    meta = await stream.read()
                    if not isinstance(meta, str):
                        raise ValueError("Missing request metadata")
                    request = ModelRequest.model_validate_json(meta)
                    if (request.operation == "models") != (request.size == 0):
                        raise ValueError("Wrong body length")
                    auth = await asyncio.to_thread(self.service.authorize, request.authorization, "")
                    if not auth.allowed or not auth.key_id:
                        stream.control("unauthorized")
                        await stream.closed.wait()
                        return
                    stream.control("send")
                body = bytearray()
                async with asyncio.timeout(60):
                    while True:
                        chunk = await stream.read()
                        if chunk == "eof":
                            break
                        if not isinstance(chunk, bytes) or len(body) + len(chunk) > request.size:
                            raise ValueError("Bad request frame")
                        body.extend(chunk)
                        stream.control("ack")
                if len(body) != request.size or not self._allowed(peer, link) or not stream.is_open:
                    return
                await self._dispatch(peer, link, stream, request, bytes(body))
                # Let the other side consume all final frames before closing SCTP.
                async with asyncio.timeout(30):
                    await stream.closed.wait()
        except (ConnectionError, TimeoutError, ValidationError, ValueError) as exc:
            LOG.warning("Model channel %s ended: %s", peer[:12], type(exc).__name__)
        except Exception as exc:
            # Do not log untrusted request frames or credentials.
            LOG.error("Model channel %s failed: %s %s", peer[:12], type(exc).__name__,
                      "".join(traceback.format_tb(exc.__traceback__)))
        finally:
            stream.close()

    async def _dispatch(self, peer, link, stream, request, body):
        method, path = OPERATIONS[request.operation]
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1", "scheme": "https", "method": method,
            "server": ("peer-gateway", 443), "client": ("peer:" + peer, 0),
            "path": path, "raw_path": path.encode(), "query_string": b"",
            "headers": [(b"authorization", request.authorization.encode("ascii")),
                        (b"content-type", b"application/json"), (b"user-agent", b"AgentPark-Peer/1")],
            "agentpark.model_peer": peer,
        }
        sent = False
        heartbeat = None
        lock = asyncio.Lock()
        suffix = b""

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await stream.closed.wait()
            return {"type": "http.disconnect"}

        async def keep_alive():
            while True:
                await asyncio.sleep(HEARTBEAT_SECONDS)
                if not self._allowed(peer, link, established=True):
                    stream.close()
                    return
                async with lock:
                    # ASGI body chunks can split an SSE record, even inside a UTF-8 character.
                    if not suffix or suffix.endswith((b"\n\n", b"\r\n\r\n")):
                        await stream.send_bytes(b": peer-gateway\n\n")

        async def send(message):
            nonlocal heartbeat, suffix
            if not self._allowed(peer, link, established=True):
                stream.close()
                raise ConnectionError("Peer access revoked")
            if message["type"] == "http.response.start":
                headers = dict(message["headers"])
                mime = headers.get(b"content-type", b"application/json").decode("ascii").split(";")[0]
                stream.control(json.dumps({"status": message["status"], "mime": mime,
                                           "request_id": headers[b"x-request-id"].decode("ascii")}))
                if mime == "text/event-stream":
                    heartbeat = asyncio.create_task(keep_alive())
                return
            if message["type"] != "http.response.body":
                raise ValueError("Unsupported response")
            async with lock:
                chunk = message.get("body", b"")
                await stream.send_bytes(chunk)
                if heartbeat:
                    suffix = (suffix + chunk[-4:])[-4:]
                if not message.get("more_body"):
                    if heartbeat:
                        heartbeat.cancel()
                    stream.control("eof")

        try:
            await self.app(scope, receive, send)
        finally:
            if heartbeat:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
