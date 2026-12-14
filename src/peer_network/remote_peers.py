"""Directory ownership and execution routing for coordinator-admitted and LAN-paired devices."""
from __future__ import annotations

import asyncio
import json
import logging
import time

from .channel import PeerChannel
from .contracts import REMOTE_DIRECTORY_CHANNEL, PeerCall
from .remote_contracts import RemoteHost, RemoteRequest, validate_descriptors
from .rtc_backend import get_rtc_backend


LOGGER = logging.getLogger(__name__)


class RemotePeers:
    def __init__(self, service):
        self.service = service
        self.hosts: dict[str, RemoteHost] = {}
        self.lan_hosts: dict[str, RemoteHost] = {}
        self._lan_refreshes: dict[str, asyncio.Task] = {}
        self.provider = lambda: []
        self.dispatch = None
        self._published = None
        self._changed = asyncio.Event()

    def reset(self) -> None:
        self.hosts = {}
        self._published = None
        self._changed.set()

    async def close_lan(self) -> None:
        tasks = list(self._lan_refreshes.values())
        self._lan_refreshes.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.lan_hosts:
            self.lan_hosts.clear()
            self._changed.set()

    def describe(self) -> dict:
        return {"remote_workers": validate_descriptors(self.provider())}

    async def publish(self) -> None:
        workers = validate_descriptors(self.provider())
        if self._published == workers:
            return
        async with self.service.send_lock:
            await self.service.socket.send(json.dumps(
                {"kind": "remote_publish", "remote_workers": workers}, ensure_ascii=False,
            ))
        self._published = workers

    def receive(self, packet: dict) -> None:
        if set(packet) != {"kind", "hosts"} or not isinstance(packet["hosts"], list):
            raise ValueError("Invalid remote directory.")
        hosts = [RemoteHost.model_validate(item) for item in packet["hosts"]]
        if len(hosts) > 100 or len({host.peer_id for host in hosts}) != len(hosts):
            raise ValueError("Invalid remote host identities.")
        self.hosts = {host.peer_id: host for host in hosts}
        self._changed.set()

    def allows_cloud(self, peer: str) -> bool:
        if self.service.socket is None or peer not in self.hosts:
            return False
        # Automatic trust only opens a remote execution channel. Ordinary peer
        # operations still resolve their explicit grants on every call.
        return bool(self.hosts[peer].remote_workers or self.provider())

    def allows_lan_peer(self, peer: str, link=None) -> bool:
        active = link if link is not None else self.service.connections.links.get(peer)
        return bool(
            peer != self.service.identity.peer_id
            and active is not None
            and active.lan
            and not active.portal
            and self.service.connections.links.get(peer) is active
            and self.service.paired(peer, lan=True)
        )

    def allows_lan(self, peer: str, link=None) -> bool:
        return self.allows_lan_peer(peer, link=link) and bool(self.provider())

    def allows_connection(self, peer: str, link=None) -> bool:
        return self.allows_cloud(peer) or self.allows_lan(peer, link=link)

    def bind_lan_directory(self, peer: str, link, channel) -> None:
        inbound = link.remote_directory_inbound
        if not self.allows_lan_peer(peer, link=link) or not channel.ordered or (
            inbound is not None and not inbound.closed
        ):
            channel.close()
            return

        async def dispatch(call: PeerCall) -> dict:
            if not self.allows_lan_peer(peer, link=link) or call.operation != "remote_directory":
                raise PermissionError("This remote directory request is not authorized.")
            return self.describe()

        link.remote_directory_inbound = PeerChannel(channel, dispatch)

    async def _request_lan_directory(self, peer: str, *, timeout: float = 2.0) -> dict:
        invalid_state = get_rtc_backend().invalid_state_errors()
        link = self.service.connections.links.get(peer)
        if link is None or not self.allows_lan_peer(peer, link=link) or self.service.connections.status(peer) != "connected":
            raise ConnectionError("Device has no active LAN connection.")

        async def reject_call(call: PeerCall) -> dict:
            raise PermissionError("Outgoing remote directory channels cannot serve requests.")

        rpc = None
        try:
            rpc = link.remote_directory_outbound
            if rpc is None or rpc.closed:
                channel = link.pc.createDataChannel(REMOTE_DIRECTORY_CHANNEL, ordered=True)
                rpc = link.remote_directory_outbound = PeerChannel(channel, reject_call)
            return await asyncio.wait_for(rpc.call(PeerCall(operation="remote_directory")), timeout)
        except TimeoutError as exc:
            if rpc is not None and not rpc.ready.is_set():
                rpc.close()
            raise TimeoutError("Remote directory request timed out.") from exc
        except invalid_state as exc:
            raise ConnectionError("The remote directory channel was closed.") from exc

    def discard_lan_host(self, peer: str) -> None:
        task = self._lan_refreshes.pop(peer, None)
        if task is not None and not task.done():
            task.cancel()
        if self.lan_hosts.pop(peer, None) is not None:
            self._changed.set()

    def on_link_closed(self, peer: str, link) -> None:
        if link.lan and self.service.connections.links.get(peer) in (None, link):
            self.discard_lan_host(peer)

    def schedule_lan_refresh(self, peer: str, link) -> None:
        if not self.allows_lan_peer(peer, link=link):
            return
        existing = self._lan_refreshes.get(peer)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(
            self._refresh_lan_peer_safe(peer, expected_link=link),
            name=f"lan-remote-dir-{peer[:12]}",
        )
        self._lan_refreshes[peer] = task
        task.add_done_callback(lambda completed: self._finish_lan_refresh(peer, completed))

    def _finish_lan_refresh(self, peer: str, completed: asyncio.Task) -> None:
        if self._lan_refreshes.get(peer) is completed:
            self._lan_refreshes.pop(peer, None)
        if not completed.cancelled():
            completed.exception()

    async def refresh_lan_peer(self, peer: str, *, timeout: float = 2.0, expected_link=None) -> None:
        link = self.service.connections.links.get(peer)
        if expected_link is not None and link is not expected_link:
            return
        if not self.allows_lan_peer(peer, link=link) or self.service.connections.status(peer) != "connected":
            self.discard_lan_host(peer)
            return
        response = await self._request_lan_directory(peer, timeout=timeout)
        if not isinstance(response, dict) or set(response) != {"remote_workers"}:
            raise ValueError("Invalid LAN remote directory response.")
        host = RemoteHost.model_validate({"peer_id": peer, "remote_workers": response["remote_workers"]})
        current = self.service.connections.links.get(peer)
        if (
            current is not link
            or not self.allows_lan_peer(peer, link=current)
            or self.service.connections.status(peer) != "connected"
        ):
            return
        if self.lan_hosts.get(peer) != host:
            self.lan_hosts[peer] = host
            self._changed.set()

    async def _refresh_lan_peer_safe(self, peer: str, *, timeout: float = 2.0, expected_link=None) -> None:
        try:
            await self.refresh_lan_peer(peer, timeout=timeout, expected_link=expected_link)
        except (ConnectionError, PermissionError, RuntimeError, TimeoutError, ValueError) as exc:
            LOGGER.debug("LAN remote directory refresh skipped for %s: %s", peer[:12], exc)

    async def refresh_lan_hosts(self, *, timeout: float = 2.0) -> None:
        for peer in list(self.lan_hosts):
            if not (self.allows_lan_peer(peer) and self.service.connections.status(peer) == "connected"):
                self.discard_lan_host(peer)
        peers = [
            peer for peer, link in list(self.service.connections.links.items())
            if self.allows_lan_peer(peer, link=link) and self.service.connections.status(peer) == "connected"
        ]
        if peers:
            await asyncio.gather(*(self._refresh_lan_peer_safe(peer, timeout=timeout) for peer in peers))

    def runtime_device(self, peer: str) -> str | None:
        host = self.hosts.get(peer)
        if host is None:
            return None
        return next((worker.display_name for worker in host.remote_workers
                     if worker.host_kind == "runtime" and worker.worker_id == f"runtime:{peer}"
                     and worker.online), None)

    def workers(self) -> list[dict]:
        seen_hosts: set[str] = set()
        result: list[dict] = []
        for peer, host in self.lan_hosts.items():
            if peer == self.service.identity.peer_id:
                continue
            link = self.service.connections.links.get(peer)
            if not (self.allows_lan_peer(peer, link=link) and self.service.connections.status(peer) == "connected"):
                continue
            seen_hosts.add(peer)
            for worker in host.remote_workers:
                result.append({
                    **worker.model_dump(),
                    "worker_id": f"peer:{host.peer_id}:{worker.worker_id}",
                    "connection_kind": "lan",
                    "host_peer_id": host.peer_id,
                })
        for host in self.hosts.values():
            if host.peer_id == self.service.identity.peer_id or host.peer_id in seen_hosts:
                continue
            for worker in host.remote_workers:
                result.append({
                    **worker.model_dump(),
                    "worker_id": f"peer:{host.peer_id}:{worker.worker_id}",
                    "connection_kind": "coordinator",
                    "host_peer_id": host.peer_id,
                })
        return result

    @staticmethod
    def split_target(worker_id: str) -> tuple[str, str]:
        parts = worker_id.split(":", 2)
        if len(parts) != 3 or parts[0] != "peer" or len(parts[1]) != 64 or not parts[2]:
            raise ValueError("Invalid peer remote identity.")
        return parts[1], parts[2]

    async def wait_online(self, worker_id: str, timeout: float) -> dict:
        host, _ = self.split_target(worker_id)
        deadline = time.monotonic() + max(0, min(timeout, 30))
        tried_lan_connect = False
        tried_lan_refresh = False
        while True:
            self._changed.clear()
            worker = next((w for w in self.workers() if w["worker_id"] == worker_id and w["online"]), None)
            if worker is not None:
                return worker
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LookupError("Remote device is offline or is not paired.")
            device = self.service.store.lan_devices.get(host)
            if (
                not tried_lan_connect
                and device is not None
                and self.service.paired(host, lan=True)
                and self.service.connections.status(host) != "connected"
            ):
                tried_lan_connect = True
                try:
                    await asyncio.wait_for(self.service.lan.connect(device), min(remaining, 5.0))
                except (ConnectionError, PermissionError, ValueError, TimeoutError):
                    pass
                continue
            if (
                not tried_lan_refresh
                and self.allows_lan_peer(host)
                and self.service.connections.status(host) == "connected"
            ):
                tried_lan_refresh = True
                await self._refresh_lan_peer_safe(host, timeout=min(remaining, 2.0))
                continue
            try:
                await asyncio.wait_for(self._changed.wait(), remaining)
            except TimeoutError as exc:
                raise LookupError("Remote device did not reconnect in time.") from exc

    async def accept(self, peer: str, call: PeerCall, *, link=None) -> dict:
        if not self.allows_connection(peer, link=link) or self.dispatch is None or call.remote is None:
            raise PermissionError("Remote execution is not authorized for this device.")
        owned = {worker["worker_id"] for worker in self.provider()}
        if call.remote.worker_id not in owned:
            raise PermissionError("The requested worker does not belong to this host.")
        return await self.dispatch(peer, call.remote)

    async def call(self, worker_id: str, request: RemoteRequest) -> dict:
        host, worker = self.split_target(worker_id)
        await self.wait_online(worker_id, 5)
        if self.service.connections.status(host) != "connected":
            if host not in self.service.store.lan_devices and not self.service.paired(host):
                raise ConnectionError("LAN device disconnected before the request could be sent.")
            await self.service.connect(host)
        link = await self.service.connections.wait_connected(host)
        return await link.channel.call(PeerCall(
            operation="remote_workspace", remote=request.model_copy(update={"worker_id": worker}),
        ))
