"""Direct LAN signaling for the authenticated peer data channels."""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import TYPE_CHECKING

from cryptography.exceptions import InvalidSignature

from src.providers.curl_transport import CurlHttpTransport, CurlTransportError

from .identity import SIGNAL_TTL_SECONDS, peer_id, verify, verify_signal
from .lan_contracts import (
    LAN_IDENTITY_PATH, LAN_OFFER_PATH, LAN_PROTOCOL, LAN_SIGNAL_BODY_LIMIT,
    LanAddress, LanChallenge, LanDevice, LanIdentity, LanSignal,
)
from .rtc_backend import get_rtc_backend

if TYPE_CHECKING:
    from .service import PeerNetworkService


LAN_PEER_LIMIT = 100
LAN_INCOMING_LIMIT = 8
LAN_CONNECT_TIMEOUT = 15


class LanCollision(ConnectionError):
    pass


class LanCapacity(ConnectionError):
    pass


def remote_description(signal: LanSignal, source: str):
    return get_rtc_backend().parse_lan_remote_description(signal.sdp, signal.kind, source)


class LanPeers:
    def __init__(self, service: PeerNetworkService):
        self.service = service
        self.transport = CurlHttpTransport()
        self.mutations = asyncio.Lock()
        self.outgoing: dict[str, asyncio.Task] = {}
        self.replays: dict[tuple[str, str], int] = {}
        self.incoming = 0
        self.task: asyncio.Task | None = None

    def start(self) -> None:
        if self.task is None:
            self.task = asyncio.create_task(self.maintain(), name="agentpark-lan-peers")

    async def stop(self) -> None:
        tasks = [*self.outgoing.values()]
        if self.task is not None:
            tasks.append(self.task)
            self.task = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def request(self, address: LanAddress, path: str, payload: dict) -> bytes:
        try:
            response = await self.transport.request_async(
                url=f"http://{address.endpoint}{path}", method="POST",
                headers={"Content-Type": "application/json"},
                body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                connect_timeout=3, timeout_sec=8, trust_env=False, follow_redirects=False,
                max_response_bytes=LAN_SIGNAL_BODY_LIMIT,
            )
        except CurlTransportError as exc:
            raise ConnectionError(f"无法连接 {address.endpoint}，请检查 AgentPark 服务端口和防火墙。") from exc
        if response.status_code == 409 and path == LAN_OFFER_PATH:
            raise LanCollision("双方正在同时发起局域网连接。")
        if response.status_code != 200:
            raise ConnectionError(f"{address.endpoint} 未接受局域网连接（HTTP {response.status_code}）。")
        return response.content

    def identify(self, challenge: LanChallenge) -> LanIdentity:
        identity = self.service.identity
        body = {"nonce": challenge.nonce, "name": self.service.store.settings.display_name,
                "public_key": identity.public_key}
        return LanIdentity(**body, signature=identity.sign({"protocol": LAN_PROTOCOL, **body}))

    async def discover(self, address: LanAddress) -> tuple[LanDevice, str]:
        challenge = LanChallenge(nonce=uuid.uuid4().hex)
        data = await self.request(address, LAN_IDENTITY_PATH, challenge.model_dump())
        try:
            reply = LanIdentity.model_validate_json(data)
            if reply.nonce != challenge.nonce:
                raise ValueError("Unexpected identity challenge.")
            verify(reply.public_key, reply.signature,
                   {"protocol": LAN_PROTOCOL, **reply.model_dump(exclude={"signature"})})
            peer = peer_id(reply.public_key)
        except (ValueError, InvalidSignature) as exc:
            raise ValueError("目标未返回有效的 AgentPark 局域网设备身份。") from exc
        if peer == self.service.identity.peer_id:
            raise ValueError("不能添加本机。")
        return LanDevice(ip=address.ip, port=address.port, peer_id=peer), reply.name

    async def add(self, address: LanAddress) -> None:
        store = self.service.store
        async with self.mutations:
            device, name = await self.discover(address)
            if any(existing.endpoint == device.endpoint and existing.peer_id != device.peer_id
                   for existing in store.lan_devices.values()):
                raise ValueError("该 IP 和端口对应的设备身份已变化。请核实设备后移除旧记录，再重新添加。")
            if device.peer_id not in store.grants and len(store.grants) >= LAN_PEER_LIMIT:
                raise ValueError("最多可添加 100 台设备。")
            await self.service.lan_pairs.invite(device, name)

    async def cancel(self, peer: str) -> None:
        task = self.outgoing.get(peer)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def connect(self, device: LanDevice, *, verified: bool = False) -> None:
        peer = device.peer_id
        if not self.service.paired(peer, lan=True):
            raise PermissionError("局域网互联邀请尚未被接受。")
        task = self.outgoing.get(peer)
        if task is None:
            task = asyncio.create_task(self.open(device, verified=verified), name=f"lan-peer-{peer[:12]}")
            self.outgoing[peer] = task

            def finished(completed: asyncio.Task) -> None:
                del self.outgoing[peer]
                if not completed.cancelled():
                    error = completed.exception()
                    if error is not None and peer in self.service.store.lan_devices:
                        self.service.errors[peer] = str(error)
                    elif error is None:
                        self.service.errors.pop(peer, None)

            task.add_done_callback(finished)
        await asyncio.shield(task)

    async def open(self, device: LanDevice, *, verified: bool) -> None:
        invalid_state = get_rtc_backend().invalid_state_errors()

        service = self.service
        connections = service.connections
        peer = device.peer_id
        identity = service.identity
        existing = connections.links.get(peer)
        if existing and existing.lan and connections.status(peer) == "connected":
            return
        if not verified:
            found, _ = await self.discover(device)
            if found.peer_id != peer:
                raise ValueError("对方设备身份已变化。请核实设备后移除旧记录，再重新添加。")
        link = None
        try:
            async with asyncio.timeout(LAN_CONNECT_TIMEOUT):
                # An inbound offer may have arrived while discovery was in flight.
                # Let that handshake finish before replacing its answer with a new offer.
                existing = connections.links.get(peer)
                if (existing and existing.lan and time.monotonic() - existing.created_at < LAN_CONNECT_TIMEOUT
                        and existing.pc.connectionState not in {"failed", "closed"}):
                    try:
                        if (await connections.wait_connected(peer, timeout=3)).lan:
                            return
                    except (TimeoutError, ConnectionError):
                        pass
                async with connections.serialized(peer):
                    existing = connections.links.get(peer)
                    if existing and existing.lan and connections.status(peer) == "connected":
                        return
                    link = await connections.new(peer, uuid.uuid4().hex, lan=True)
                    connections.bind(peer, link, link.pc.createDataChannel("agentpark.v1", ordered=True))
                    await link.pc.setLocalDescription(await link.pc.createOffer())
                offer = identity.signal("offer", peer, link.session_id, link.pc.localDescription.sdp,
                                        protocol=LAN_PROTOCOL)
                try:
                    data = await self.request(device, LAN_OFFER_PATH, offer)
                except LanCollision:
                    if identity.peer_id < peer:
                        raise
                else:
                    answer = LanSignal.model_validate_json(data)
                    if (answer.kind != "answer" or answer.session_id != link.session_id
                            or verify_signal(answer, identity.peer_id, protocol=LAN_PROTOCOL) != peer):
                        raise ValueError("局域网设备的连接响应与请求不匹配。")
                    async with connections.serialized(peer):
                        if connections.links.get(peer) is link:
                            await link.pc.setRemoteDescription(remote_description(answer, device.ip))
                if not (await connections.wait_connected(peer, LAN_CONNECT_TIMEOUT)).lan:
                    raise ConnectionError("未建立局域网直连。")
        except TimeoutError as exc:
            raise ConnectionError(f"连接 {device.endpoint} 超时，请检查两台设备之间的网络和防火墙。") from exc
        except (InvalidSignature, *invalid_state) as exc:
            raise ConnectionError("局域网设备未能完成加密连接。") from exc
        finally:
            if link is not None and connections.status(peer) != "connected":
                await connections.remove(peer, expected=link)

    async def accept(self, signal: LanSignal, source: str) -> dict:
        service = self.service
        identity = service.identity
        peer = verify_signal(signal, identity.peer_id, protocol=LAN_PROTOCOL)
        if signal.kind != "offer" or peer == identity.peer_id:
            raise ValueError("无效的局域网连接请求。")
        if not service.paired(peer, lan=True):
            raise PermissionError("局域网互联邀请尚未被接受。")
        if self.incoming >= LAN_INCOMING_LIMIT:
            raise LanCapacity("局域网连接正在处理，请稍后重试。")
        now = time.monotonic()
        self.replays = {key: expiry for key, expiry in self.replays.items() if expiry > now}
        key = (peer, signal.session_id)
        if key in self.replays:
            raise ValueError("局域网连接请求已使用。")
        if len(self.replays) >= LAN_PEER_LIMIT * 10:
            raise LanCapacity("局域网连接正在处理，请稍后重试。")
        self.replays[key] = now + SIGNAL_TTL_SECONDS
        self.incoming += 1
        try:
            return await self.answer(peer, signal, source)
        finally:
            self.incoming -= 1

    async def answer(self, peer: str, signal: LanSignal, source: str) -> dict:
        connections = self.service.connections
        description = remote_description(signal, source)
        identity = self.service.identity
        async with asyncio.timeout(8):
            async with connections.serialized(peer):
                existing = connections.links.get(peer)
                if (existing and existing.lan and identity.peer_id < peer and peer in self.outgoing
                        and existing.pc.signalingState == "have-local-offer"):
                    raise LanCollision("双方正在同时发起局域网连接。")
                if (not (existing and existing.lan)
                        and sum(link.lan for link in connections.links.values()) >= LAN_PEER_LIMIT):
                    raise LanCapacity("已达到局域网连接数量上限。")
                if not self.service.paired(peer, lan=True):
                    raise PermissionError("设备尚未互联。")
                link = await connections.new(peer, signal.session_id, lan=True)
                async with connections._negotiation(peer, link):
                    await link.pc.setRemoteDescription(description)
                    await link.pc.setLocalDescription(await link.pc.createAnswer())
                    return identity.signal("answer", peer, signal.session_id, link.pc.localDescription.sdp,
                                           protocol=LAN_PROTOCOL)

    async def maintain(self) -> None:
        connections = self.service.connections
        while True:
            now = time.monotonic()
            for peer, link in list(connections.links.items()):
                if (link.lan and now - link.created_at >= 2 * LAN_CONNECT_TIMEOUT
                        and connections.status(peer) != "connected"):
                    await connections.remove(peer, expected=link)
            rows = [row for row in self.service.lan_pairs.rows.values() if row.address]
            for start in range(0, len(rows), LAN_INCOMING_LIMIT):
                await asyncio.gather(*(self.service.lan_pairs.refresh(row) for row in rows[start:start + LAN_INCOMING_LIMIT]))
            syncing = {row.peer_id for row in rows}
            devices = [peer for peer in self.service.store.lan_devices
                       if self.service.paired(peer, lan=True) and peer not in syncing]
            for start in range(0, len(devices), LAN_INCOMING_LIMIT):
                await asyncio.gather(*(self.reconnect(peer) for peer in devices[start:start + LAN_INCOMING_LIMIT]))
            await asyncio.sleep(10)

    async def reconnect(self, peer: str) -> None:
        device = self.service.store.lan_devices.get(peer)
        if device is None:
            return
        try:
            await self.connect(device)
        except (ValueError, ConnectionError, ImportError):
            # The owner sees the error from the shared outgoing task; retry on the next pass.
            return
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
