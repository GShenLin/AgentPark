"""Paired LAN and cloud peer devices for memory synchronization."""
from __future__ import annotations

import asyncio
from concurrent.futures import TimeoutError as FutureTimeout
import re
from urllib.parse import urlsplit

from fastapi import HTTPException

from src.peer_network.contracts import PeerCall, SyncCall
from src.peer_network.portal_client import SYNC_OPERATIONS
from src.web_backend.peer_api import PeerApiDomain
from .contracts import SyncConflict

PEER_ID_RE = re.compile(r"^[a-f0-9]{64}$")


class PeerSyncDevices:
    def __init__(self, core):
        self.core = core

    def require_access(self, request) -> None:
        peer_api = getattr(self.core, "peer_api", None)
        if peer_api is not None and hasattr(peer_api, "require_peer_settings_access"):
            peer_api.require_peer_settings_access(request)
        else:
            PeerApiDomain.require_local(request)

    def _service(self):
        peer_api = getattr(self.core, "peer_api", None)
        if peer_api is None:
            return None
        service = getattr(peer_api, "started_service", None)
        if service is None:
            service = getattr(peer_api, "_service", None)
        loop = getattr(service, "event_loop", None)
        if service is None or loop is None or not loop.is_running():
            return None
        return service

    @staticmethod
    def _cloud_origin(service) -> str:
        signaling_url = getattr(getattr(getattr(service, "store", None), "settings", None), "signaling_url", "")
        url = urlsplit(signaling_url)
        if not url.netloc:
            return ""
        return ("https" if url.scheme == "wss" else "http") + "://" + url.netloc

    def _snapshot(self, service) -> list[dict]:
        lan_linked = [peer for peer, row in service.lan_pairs.rows.items() if row.state == "linked"]
        cloud_linked = [peer for peer, row in service.cloud_pairs.devices.items() if row.state == "linked"]
        ordered_peers: list[str] = []
        for peer in (*lan_linked, *cloud_linked):
            if peer != service.identity.peer_id and peer not in ordered_peers:
                ordered_peers.append(peer)
        cloud_origin = self._cloud_origin(service)
        result: list[dict] = []
        for peer in ordered_peers:
            grant = service.workspace_grant(peer)
            if grant is None:
                continue
            is_lan = service.lan_pairs.linked(peer)
            is_cloud = service.cloud_pairs.linked(peer)
            link = service.connections.links.get(peer)
            conn_state = service.connections.status(peer)
            lan_device = service.store.lan_devices.get(peer)
            if link is not None and link.lan and conn_state == "connected":
                connection_kind = "lan"
            elif is_lan and (lan_device is not None or not (is_cloud and service.coordinator_connected)):
                connection_kind = "lan"
            else:
                connection_kind = "cloud"

            can_dial_lan = is_lan and (lan_device is not None or peer in service.lan.outgoing)
            can_dial_cloud = is_cloud and service.coordinator_connected
            if conn_state == "connected":
                available, state = True, "已连接"
            elif conn_state in {"connecting", "new"}:
                available, state = True, "正在连接"
            elif connection_kind == "lan" and can_dial_lan:
                available, state = True, "可直连"
            elif can_dial_cloud:
                available, state = True, "可连接"
            else:
                available, state = False, "未连接"

            address = lan_device.endpoint if connection_kind == "lan" and lan_device is not None else (
                cloud_origin if connection_kind == "cloud" else ""
            )
            result.append({
                "id": "peer:" + peer,
                "name": grant.name,
                "kind": "peer",
                "connection_kind": connection_kind,
                "address": address,
                "available": available,
                "state": state,
            })
        return result

    def remotes(self, request) -> list[dict]:
        try:
            self.require_access(request)
        except HTTPException as exc:
            if exc.status_code == 403:
                return []
            raise
        service = self._service()
        if service is None:
            return []
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is service.event_loop:
            return self._snapshot(service)

        async def collect():
            return self._snapshot(service)

        future = asyncio.run_coroutine_threadsafe(collect(), service.event_loop)
        try:
            return future.result(5)
        except FutureTimeout as exc:
            future.cancel()
            raise SyncConflict("读取互联设备列表超时。") from exc

    def call(self, remote_id: str, operation: str, payload: dict, request) -> dict:
        self.require_access(request)
        peer_id = remote_id.removeprefix("peer:")
        if not remote_id.startswith("peer:") or not PEER_ID_RE.fullmatch(peer_id):
            raise SyncConflict("无效的互联设备标识。")
        if operation not in SYNC_OPERATIONS:
            raise SyncConflict("不支持的同步协议操作，请更新两端 AgentPark。")
        service = self._service()
        if service is None:
            raise SyncConflict("设备互联服务未运行。")

        async def invoke():
            if not service.paired(peer_id, lan=True):
                raise SyncConflict("该互联设备已解除配对或不可访问，请刷新设备列表。")
            if service.connections.status(peer_id) != "connected":
                can_dial = (
                    (service.lan_pairs.linked(peer_id) and (peer_id in service.store.lan_devices or peer_id in service.lan.outgoing))
                    or (service.cloud_pairs.linked(peer_id) and service.coordinator_connected)
                )
                if not can_dial:
                    raise SyncConflict("该互联设备当前未连接，请保持对方在线后刷新列表。")
                await service.connect(peer_id)
                await service.connections.wait_connected(peer_id, timeout=25)
            return await service.call(
                peer_id,
                PeerCall(operation="node_sync", sync=SyncCall(operation=operation, payload=payload)),
            )

        future = asyncio.run_coroutine_threadsafe(invoke(), service.event_loop)
        try:
            return future.result(185)
        except FutureTimeout as exc:
            future.cancel()
            raise SyncConflict("互联设备请求超时，未自动重发；请检查设备连接后继续任务。") from exc
        except SyncConflict:
            raise
        except (PermissionError, ConnectionError, TimeoutError, RuntimeError, ValueError, OSError) as exc:
            raise SyncConflict(str(exc)) from exc
