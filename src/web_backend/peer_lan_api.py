from __future__ import annotations

import asyncio

from cryptography.exceptions import InvalidSignature
from fastapi import HTTPException, Request
from starlette.requests import ClientDisconnect

from src.peer_network.lan import LanCapacity, LanCollision
from src.peer_network.rtc_backend import get_rtc_backend
from src.peer_network.lan_contracts import (
    LAN_IDENTITY_PATH, LAN_OFFER_PATH, LAN_SIGNAL_BODY_LIMIT, LanAddress, LanChallenge, LanSignal, lan_ip,
)


def require_direct_lan(request: Request) -> str:
    # Uvicorn may rewrite scope.client for trusted proxies. Reject forwarded
    # requests before using it to authorize signaling or constrain ICE candidates.
    if any(header in request.headers for header in (
        "origin", "sec-fetch-site", "forwarded", "x-forwarded-for", "x-forwarded-proto", "x-real-ip",
    )):
        raise HTTPException(403, "局域网协商仅接受 AgentPark 设备直接连接。")
    try:
        return lan_ip(request.client.host if request.client else "")
    except ValueError as exc:
        raise HTTPException(403, "局域网协商仅接受私有 IP 地址。") from exc


async def read_signal(request: Request) -> bytes:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "局域网协商请求必须使用 JSON。")
    data = bytearray()
    try:
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                if len(data) + len(chunk) > LAN_SIGNAL_BODY_LIMIT:
                    raise HTTPException(413, "局域网协商请求过大。")
                data.extend(chunk)
    except (TimeoutError, ClientDisconnect) as exc:
        raise HTTPException(408, "未收到完整的局域网协商请求。") from exc
    return bytes(data)


def register_peer_lan_routes(app, api) -> None:
    @app.post("/api/peers/lan")
    async def add_lan(payload: dict, request: Request):
        api.require_peer_settings_access(request)
        try:
            await api.service.add_lan(LanAddress.model_validate(payload))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except (OSError, ImportError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return api.service.status()

    from src.peer_network.lan_pairing import PATH, Query

    @app.post(PATH)
    async def invite(request: Request):
        require_direct_lan(request)
        try:
            query = Query.model_validate_json(await read_signal(request))
            return await api.service.lan_pairs.receive_query(query)
        except (ValueError, InvalidSignature) as exc:
            raise HTTPException(400, "无效的局域网邀请。") from exc

    @app.post(LAN_IDENTITY_PATH)
    async def identify(request: Request):
        require_direct_lan(request)
        try:
            challenge = LanChallenge.model_validate_json(await read_signal(request))
        except ValueError as exc:
            raise HTTPException(400, "无效的局域网身份请求。") from exc
        return api.service.lan.identify(challenge)

    @app.post(LAN_OFFER_PATH)
    async def accept(request: Request):
        invalid_state = get_rtc_backend().invalid_state_errors()

        source = require_direct_lan(request)
        try:
            signal = LanSignal.model_validate_json(await read_signal(request))
            return await api.service.lan.accept(signal, source)
        except LanCollision as exc:
            raise HTTPException(409, str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except LanCapacity as exc:
            raise HTTPException(429, str(exc)) from exc
        except (ValueError, InvalidSignature, *invalid_state) as exc:
            raise HTTPException(400, "无效的局域网连接请求。") from exc
        except TimeoutError as exc:
            raise HTTPException(504, "局域网协商超时。") from exc
