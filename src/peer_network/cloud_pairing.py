"""One live coordinator's authoritative directory and command acknowledgements."""
import asyncio
import json
from uuid import uuid4
from pydantic import TypeAdapter
from .pairing import PairDevice


class CloudPairing:
    def __init__(self, service):
        self.service = service
        self.devices = {}
        self.pending = {}
        self.detached_links = {}
        self.ready = False

    def linked(self, peer):
        row = self.devices.get(peer)
        return bool(row and row.state == "linked")

    def allows_established(self, peer, link):
        return self.detached_links.get(peer) is link and self.service.connections.links.get(peer) is link

    async def clear(self):
        if self.ready:
            self.detached_links = {peer: link for peer, link in self.service.connections.links.items()
                                   if not link.lan and not link.portal and self.linked(peer)
                                   and self.service.connections.status(peer) == "connected"}
        self.ready = False
        self.devices.clear()
        for future in self.pending.values():
            if not future.done():
                future.set_exception(ConnectionError("授权服务器连接已断开。"))
        await self.close_unlinked()

    async def close_unlinked(self):
        service = self.service
        for peer, link in list(service.connections.links.items()):
            if not link.portal and not self.allows_established(peer, link) and not service.paired(peer, lan=link.lan):
                async with service.connections.serialized(peer):
                    if not service.paired(peer, lan=link.lan):
                        await service.connections.remove(peer, expected=link)

    async def receive(self, packet):
        if packet["kind"] == "pairing_result":
            future = self.pending.get(packet["id"])
            if future and not future.done():
                future.set_result(packet["error"])
            return
        rows = TypeAdapter(list[PairDevice]).validate_python(packet["devices"])
        self.devices = {row.peer_id: row for row in rows}
        self.detached_links.clear()
        self.ready = True
        await self.close_unlinked()

    async def command(self, action):
        service = self.service
        if not self.ready or not service.coordinator_connected:
            raise ConnectionError("请先连接授权服务器。")
        socket = service.socket
        key = uuid4().hex
        future = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(15):
                async with service.send_lock:
                    if socket is not service.socket:
                        raise ConnectionError("授权服务器连接已断开。")
                    await socket.send(json.dumps({"kind": "pairing_command", "id": key, "command": action.model_dump()}))
                error = await future
                if error:
                    raise ValueError(error)
        finally:
            self.pending.pop(key, None)
