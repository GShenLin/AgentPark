from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from dataclasses import asdict
from pathlib import Path

from typing import Annotated, Literal

from fastapi import HTTPException, Path as PathParam, Request, Response
from pydantic import ValidationError

from src.peer_network.contracts import BoardHttpRequest, DeviceSetup, PeerCall, PeerGrant
from src.peer_network.pairing import PairAction
from src.peer_network.service import PeerNetworkService
from src.peer_network.delivery import DeliveryJournal
from src.peer_network.egress_journal import EgressPriority
from src.peer_network.portal_sign_in import SIGN_IN_CODE_SECONDS, issue_binding_code, issue_sign_in_code
from src.workspace_accounts import workspace_accounts

from src.node_storage import runtime_paths
from .android_download import ANDROID_DOWNLOAD_PATH, android_download
from .node_window_api import launch_desktop_window
from .peer_account_grants import register_account_grants
from .peer_operations import PeerOperations
from .request_access import (
    is_cloud_board_administrator, is_direct_desktop_request, is_local_desktop_request, is_local_request,
    is_workspace_board_owner,
)
from .workspace_account_api import COOKIE, PHONE_SIGN_IN_PATH


PEER_WORKSPACE_OPERATIONS = frozenset({"graphs", "nodes", "conversation", "message", "control"})


class PeerApiDomain:
    def __init__(self, core):
        self.core = core
        self._service: PeerNetworkService | None = None
        self._gateway_lifetime = AsyncExitStack()
        self.board_dispatch = None

    @property
    def service(self) -> PeerNetworkService:
        if self._service is None:
            from src.public_gateway.peer import PeerModelGateway

            root = Path(runtime_paths._get_runtime_root()) / ".auth" / "peer-network"
            self._service = PeerNetworkService(root, PeerOperations(self.core, DeliveryJournal(root / "deliveries.sqlite3")),
                                               device_chat=True)
            self._service.board_dispatch = self.board_dispatch
            self._service.model_gateway = PeerModelGateway(self._service, self.core.public_gateway_api.service)
            remote_api = getattr(self.core, "remote_workspace_api", None)
            if remote_api is not None and remote_api.peer_bridge is not None:
                remote_api.peer_bridge.install(self._service, runtime_paths._get_runtime_root())
        return self._service

    async def start(self) -> None:
        await asyncio.to_thread(workspace_accounts.ensure_device_account, self.device_name)
        # The isolated peer ASGI application owns its own realtime call leases.
        app = self.service.model_gateway.app
        await self._gateway_lifetime.enter_async_context(app.router.lifespan_context(app))
        await self.service.start()

    @property
    def started_service(self) -> PeerNetworkService | None:
        return self._service

    @property
    def device_name(self) -> str:
        return self.service.store.settings.display_name

    async def close(self) -> None:
        try:
            if self._service is not None:
                await self._service.stop()
        finally:
            await self._gateway_lifetime.aclose()

    @staticmethod
    def require_local(request: Request) -> None:
        if is_cloud_board_administrator(request):
            return
        if not is_local_request(request):
            raise HTTPException(403, "Manage peer connections from the local AgentPark backend.")
        # Browser cross-origin form requests must not mutate local trust settings.
        from urllib.parse import urlsplit
        host = request.headers.get("host", "")
        if urlsplit("http://" + host).hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise HTTPException(403, "Open peer management using a loopback hostname.")
        origin = request.headers.get("origin")
        if origin:
            if urlsplit(origin).netloc != request.headers.get("host"):
                raise HTTPException(403, "Peer management requires the same origin.")

    def require_peer_settings_access(self, request: Request) -> None:
        if not is_workspace_board_owner(request):
            self.require_local(request)

    async def get_status(self, request: Request):
        self.require_peer_settings_access(request)
        return {**self.service.status(), "can_manage_accounts": is_local_desktop_request(request)}

    async def pairing(self, network: str, payload: PairAction, request: Request):
        self.require_peer_settings_access(request)
        service = self.service
        try:
            if network == "cloud":
                await service.cloud_pairs.command(payload)
            elif network == "lan":
                row = service.lan_pairs.rows.get(payload.target)
                if not row or row.invitation != payload.invitation:
                    raise ValueError("该局域网邀请已失效。")
                if payload.action in {"accept", "decline"}:
                    service.lan_pairs.accept(payload.target, payload.invitation, payload.action == "accept")
                elif payload.action == "remove":
                    service.lan_pairs.unlink(payload.target)
                    await service.cloud_pairs.close_unlinked()
                else:
                    raise ValueError("请使用目标设备的局域网地址发出邀请。")
            else:
                raise ValueError("未知互联方式。")
        except (OSError, ValueError, TimeoutError) as exc:
            raise HTTPException(409, str(exc) or "互联请求超时。") from exc
        return service.status()

    async def phone_sign_in(self, request: Request, response: Response, purpose: Literal['signin', 'bind'] = 'signin'):
        if not is_direct_desktop_request(request) or (purpose == "bind" and not is_local_desktop_request(request)):
            raise HTTPException(403, "Generate the sign-in code directly on the connected computer.")
        service = self.service
        settings = service.store.settings
        if (not service.coordinator_connected or service.enrollment_state != "approved"
                or not settings.server_ip or not settings.portal_board):
            raise HTTPException(409, "This computer is not available from the device center.")
        if purpose == "bind":
            code = issue_binding_code(service.identity, service.coordinator_public_key)
        else:
            grant = await asyncio.to_thread(workspace_accounts.phone_account_grant, request.cookies.get(COOKIE, ""))
            if grant is None:
                raise HTTPException(401, "Sign in to a workspace account on this computer before generating a QR code.")
            code = issue_sign_in_code(service.identity, service.coordinator_public_key, grant)
        response.headers["Cache-Control"] = "no-store"
        return {"peer_id": service.identity.peer_id, "server_ip": settings.server_ip,
                "code": code, "valid_for": SIGN_IN_CODE_SECONDS}

    async def gateway_egress(self, request: Request):
        service = self.service
        priorities = service.egress_journal.priorities()

        async def peer_row(device):
            peer = device.peer_id
            state = service.connections.status(peer)
            row = {"id": peer, "name": device.name, "state": state, "local": False,
                   "load": None, "load_status": "offline" if state != "connected" else "disabled",
                   "routing": asdict(priorities.get(peer, EgressPriority()))}
            if not service.egress.available(peer):
                return row
            try:
                load = await service.egress.load_from(peer)
            except (OSError, ValueError, TimeoutError):
                state = service.connections.status(peer)
                if state == "disconnected" and service.egress.allows_cloud_peer(peer):
                    state = "online"
                return {**row, "state": state, "load_status": "unavailable"}
            name = device.name if peer in service.store.grants else load.device_name or device.name
            return {**row, "name": name, "state": "connected", "load": load.model_dump(), "load_status": "available"}

        peers = await asyncio.gather(*(peer_row(device) for device in service.egress.devices()))
        local = {"id": service.identity.peer_id, "name": service.store.settings.display_name, "local": True,
                 "state": "local", "load_status": "available", "load": service.egress.load().model_dump(),
                 "routing": None}
        return {"devices": [local, *peers], "events": await asyncio.to_thread(service.egress_journal.recent)}

    async def configure(self, payload: dict, request: Request):
        self.require_peer_settings_access(request)
        try:
            await self.service.configure(DeviceSetup.model_validate(payload).connection_settings())
            await asyncio.to_thread(workspace_accounts.ensure_device_account, self.device_name)
        except (ValueError, ImportError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return self.service.status()

    async def grant(self, payload: dict, request: Request):
        self.require_peer_settings_access(request)
        try:
            await self.service.grant(PeerGrant.model_validate(payload))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return self.service.status()

    async def revoke(self, peer_id: str, request: Request):
        self.require_peer_settings_access(request)
        try:
            await self.service.revoke(peer_id)
        except KeyError as exc:
            raise HTTPException(404, "Device is not paired.") from exc
        return self.service.status()

    async def connect(self, peer_id: str, request: Request):
        self.require_peer_settings_access(request)
        try:
            await self.service.connect(peer_id)
        except (ValueError, OSError, ImportError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return self.service.status()

    async def open_board_window(self, peer_id: Annotated[str, PathParam(pattern=r"^[a-f0-9]{64}$")],
                                request: Request) -> dict:
        if not is_local_desktop_request(request):
            raise HTTPException(403, "请从 AgentPark 所在电脑打开远程窗口。")
        port = request.scope["server"][1]
        probe = PeerCall(operation="board_http", http=BoardHttpRequest(method="GET", path="/api/access/status"))
        reply = await self._send_peer_call(peer_id, probe)
        if type(reply.get("status")) is not int:
            raise HTTPException(502, "对方设备没有返回有效的工作区状态。")
        if reply.get("status") != 200:
            raise HTTPException(409, f"对方设备未允许访问远程工作区（HTTP {reply['status']}）。")
        await asyncio.to_thread(launch_desktop_window, port, [f"--peer-board={peer_id}"])
        return {"ok": True}

    async def call(self, peer_id: str, payload: dict, request: Request):
        self.require_peer_settings_access(request)
        try:
            call = PeerCall.model_validate(payload)
            if call.operation not in PEER_WORKSPACE_OPERATIONS:
                self.require_local(request)
        except ValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        return await self._send_peer_call(peer_id, call)

    async def _send_peer_call(self, peer_id: str, call: PeerCall) -> dict:
        try:
            return await self.service.call(peer_id, call)
        except TimeoutError as exc:
            raise HTTPException(504, "等待对方设备响应超时。") from exc
        except (ValueError, RuntimeError, PermissionError, ConnectionError) as exc:
            if call.operation == "board_http" and str(exc) == "Board transport requires a cloud browser session.":
                raise HTTPException(409, "对方运行的 AgentPark 尚不支持通过设备互联打开工作区。请在对方电脑更新并重启 AgentPark，无需重新配对。") from exc
            raise HTTPException(409, str(exc)) from exc


def register_peer_routes(app, core) -> None:
    from .peer_board_http import PeerBoardHttp
    from .peer_lan_api import register_peer_lan_routes
    from .device_chat_api import register_device_chat_routes
    api = core.peer_api
    api.board_dispatch = PeerBoardHttp(core, app)
    if api._service is not None:
        api._service.board_dispatch = api.board_dispatch
    app.get("/api/peers")(api.get_status)
    app.get(ANDROID_DOWNLOAD_PATH)(android_download)
    register_account_grants(app, api)
    app.post(PHONE_SIGN_IN_PATH)(api.phone_sign_in)
    app.put("/api/peers/settings")(api.configure)
    app.put("/api/peers/grants")(api.grant)
    app.post("/api/peers/pairing/{network}")(api.pairing)
    register_peer_lan_routes(app, api)
    app.delete("/api/peers/{peer_id}")(api.revoke)
    app.post("/api/peers/{peer_id}/connect")(api.connect)
    app.post("/api/peers/{peer_id}/open-window")(api.open_board_window)
    app.post("/api/peers/{peer_id}/call")(api.call)
    register_device_chat_routes(app, api)
