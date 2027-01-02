"""Authenticated WebRTC negotiation and call-owned screenshot delivery.

The gateway never receives media tracks. Only the calling client owns the peer
connection. The opaque handle below identifies its server-side screen sink.
"""
from __future__ import annotations

import asyncio
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TypeVar

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.requests import ClientDisconnect

from src.desktop_capture.contracts import CapturedFrame
from src.provider_auth.codex_oauth import CodexOAuthError
from src.providers.curl_types import CurlTransportTimeout
from src.providers.openai_realtime_voice import OpenAIRealtimeVoiceProvider, RealtimeCallError
from src.providers.voice_screen import VoiceScreenSink
from src.voice_settings import VoiceSettings

from .access_log import PublicGatewayAccessLog
from .protocols import REALTIME_PROTOCOL
from .service import GatewayAuthorization, PublicGatewayService
from .store import GatewayRouteError


_LEASE_SECONDS = 3600  # Same lifetime as the originating node's VoiceLease.
_MAX_BODY = 4 * 1024 * 1024  # Includes JSON escapes for the offer and context.


def _public_failure(exc: Exception, stage: str) -> tuple[int, str, str]:
    """Only the gateway's own validation messages are suitable for clients."""
    if isinstance(exc, GatewayRouteError):
        return exc.status, exc.reason, str(exc)
    if isinstance(exc, ClientDisconnect):
        return 499, "client_disconnected", "Client disconnected."
    if isinstance(exc, (TimeoutError, CurlTransportTimeout)):
        return 504, "upstream_timeout", "Realtime upstream timed out."
    if isinstance(exc, CodexOAuthError) or (isinstance(exc, RealtimeCallError) and exc.status in (401, 403)):
        return 502, "realtime_upstream_auth", "Gateway Realtime provider login failed or access was denied."
    if isinstance(exc, RealtimeCallError):
        if exc.status == 429:
            return 429, "realtime_rate_limited", "Realtime upstream rate limit exceeded."
        if exc.status == 503:
            return 503, "realtime_upstream_unavailable", "Realtime upstream temporarily unavailable."
    if stage == "upstream":
        return 502, "realtime_upstream_error", "Realtime upstream operation failed."
    return 503, "realtime_route_error", "Realtime provider configuration unavailable."


class _Offer(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    model: str = Field(min_length=1, max_length=128)
    voice: str = Field(min_length=1, max_length=200)
    sdp: str = Field(min_length=20, max_length=128_000)
    context: str = Field(max_length=128_000)

    @field_validator("sdp")
    @classmethod
    def audio_offer(cls, value: str) -> str:
        if not value.startswith("v=0") or "m=audio" not in value:
            raise ValueError("Missing WebRTC audio offer.")
        return value


class _Handle(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    session_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class _Screen(_Handle):
    frame: CapturedFrame


_Payload = TypeVar("_Payload", bound=BaseModel)


async def _read(request: Request, schema: type[_Payload]) -> _Payload:
    # Validate after auth and keep the failing input out of FastAPI's 422 body.
    body = bytearray()
    async for part in request.stream():
        if len(body) + len(part) > _MAX_BODY:
            raise GatewayRouteError(413, "payload_too_large", "Realtime request exceeds the size limit.")
        body.extend(part)
    try:
        return schema.model_validate_json(body)
    except ValidationError as exc:
        raise GatewayRouteError(400, "invalid_realtime_request", "Invalid Realtime request body.") from exc


@dataclass(frozen=True)
class _Lease:
    owner: str
    provider: str
    model: str
    screen: VoiceScreenSink | None
    timer: asyncio.TimerHandle
    closed: threading.Event

    def current(self) -> bool:
        return not self.closed.is_set()


class _Calls:
    """Registry mutations run on the gateway loop. Screen I/O runs off-loop."""

    def __init__(self, service: PublicGatewayService, log: PublicGatewayAccessLog):
        self.service = service
        self.log = log
        self.active: dict[str, _Lease] = {}

    async def close(self, handle: str, *, requested: bool = False) -> None:
        lease = self.active.pop(handle, None)
        if lease is None:
            return
        lease.closed.set()
        lease.timer.cancel()
        if lease.screen is not None:
            try:
                await asyncio.to_thread(lease.screen.close)
            except Exception as exc:
                if requested:
                    raise GatewayRouteError(502, "realtime_close_failed", "Realtime screen shutdown failed.") from exc
                self.log.record("realtime_close_failed", providerId=lease.provider, publicModel=lease.model,
                                errorType=type(exc).__name__)

    async def shutdown(self) -> None:
        await asyncio.gather(*(self.close(handle) for handle in tuple(self.active)))

    async def resolve(self, model: str, auth: GatewayAuthorization, fields: dict) -> tuple[str, dict]:
        route, config = await asyncio.to_thread(
            self.service.store.resolve_model, model, REALTIME_PROTOCOL, auth.provider_id,
        )
        fields.update(providerId=route["providerId"], publicModel=route["id"])
        return route["providerId"], config

    async def start(self, request: Request, auth: GatewayAuthorization, fields: dict) -> dict:
        offer = await _read(request, _Offer)
        provider_id, config = await self.resolve(offer.model, auth, fields)
        provider = OpenAIRealtimeVoiceProvider()
        try:
            settings = VoiceSettings(provider_id=provider_id, model=offer.model, voice=offer.voice)
            provider.validate(settings)
        except ValueError as exc:
            raise GatewayRouteError(400, "invalid_voice", "Unsupported Realtime model or voice.") from exc
        fields.update(stage="upstream")
        self.log.record("request_routed", **fields)
        call = await provider.create_call({**config, "providerId": provider_id}, offer.sdp, offer.context, settings)
        handle = uuid.uuid4().hex
        timer = asyncio.get_running_loop().call_later(
            _LEASE_SECONDS, lambda: asyncio.create_task(self.close(handle)),
        )
        self.active[handle] = _Lease(auth.key_id, provider_id, call.model, call.screen, timer, threading.Event())
        if await request.is_disconnected():
            await self.close(handle)
            raise ClientDisconnect()
        return {"model": call.model, "protocol": call.protocol, "sdp": call.sdp, "session_id": handle}

    async def control(self, payload: _Handle, auth: GatewayAuthorization, fields: dict) -> dict:
        handle = payload.session_id
        lease = self.active.get(handle)
        if lease is None and not isinstance(payload, _Screen):
            return {"closed": True}
        if lease is None or lease.owner != auth.key_id or (
            auth.provider_id is not None and auth.provider_id != lease.provider
        ):
            raise GatewayRouteError(404, "session_unavailable", "Realtime session not found or expired.")
        fields.update(providerId=lease.provider, publicModel=lease.model)
        if not isinstance(payload, _Screen):
            await self.close(handle, requested=True)
            return {"closed": True}

        # Revoking or rerouting a published model must also invalidate screenshots.
        provider_id, _ = await self.resolve(lease.model, auth, fields)
        if provider_id != lease.provider or not lease.current():
            raise GatewayRouteError(404, "session_unavailable", "Realtime session not found or expired.")
        if lease.screen is None or getattr(lease.screen, "delivery_mode", "server") != "server":
            raise GatewayRouteError(409, "screen_unavailable", "This Realtime session delivers screens via client DataChannel.")
        fields.update(stage="upstream")
        item_id = await asyncio.to_thread(lease.screen.publish, handle, payload.frame, lease.current)
        return {"item_id": item_id}


def register_realtime_routes(
    app: FastAPI, service: PublicGatewayService, access_log: PublicGatewayAccessLog,
) -> None:
    calls = _Calls(service, access_log)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            await calls.shutdown()

    router = APIRouter(prefix="/v1/realtime", lifespan=lifespan)

    async def dispatch(request: Request, schema: type[_Offer] | type[_Handle]) -> JSONResponse:
        fields = request.state.gateway_fields
        fields.update(protocol=REALTIME_PROTOCOL)
        auth = request.state.gateway_authorization

        def respond(status: int, data: dict, reason: str | None = None, exc: Exception | None = None) -> JSONResponse:
            event = "request_completed" if status < 400 else "request_rejected" if status < 500 else "request_failed"
            access_log.record(event, **fields, status=status, reason=reason, errorType=type(exc).__name__ if exc else None,
                              durationMs=round((time.perf_counter() - request.state.gateway_started_at) * 1000))
            return JSONResponse(data, status_code=status, headers={
                "x-request-id": fields["requestId"], "Cache-Control": "no-store",
            })

        try:
            if not auth.allowed or not auth.key_id:
                raise GatewayRouteError(401, "invalid_endpoint_key", "Realtime requires a valid AgentPark Endpoint Key.")
            if schema is _Offer:
                return respond(201, await calls.start(request, auth, fields))
            return respond(200, await calls.control(await _read(request, schema), auth, fields))
        except Exception as exc:
            if isinstance(exc, RealtimeCallError):
                fields["upstreamStatus"] = exc.status
            status, reason, message = _public_failure(exc, fields["stage"])
            return respond(status, {"error": {"message": message, "type": "agentpark_gateway_error",
                                              "code": status, "reason": reason}}, reason, exc)

    @router.post("/calls", status_code=201)
    async def create(request: Request):
        return await dispatch(request, _Offer)

    @router.post("/screen")
    async def screen(request: Request):
        return await dispatch(request, _Screen)

    @router.post("/end")
    async def end(request: Request):
        return await dispatch(request, _Handle)

    app.include_router(router)
