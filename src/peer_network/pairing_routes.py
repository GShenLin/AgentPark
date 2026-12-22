import asyncio
import logging
from fastapi import HTTPException, Request
from .contracts import Contract
from .pairing import PairAction, PeerId


class AdminPair(Contract):
    first: PeerId
    second: PeerId
    linked: bool


def register_pairing(app, registry, admissions, auth):
    book = registry.pairs
    lock = asyncio.Lock()

    async def directory(peer):
        try:
            async with asyncio.timeout(5):
                await registry.send_device(peer, {"kind": "pairing_directory", "devices": book.directory(peer, admissions)})
        except (ConnectionError, RuntimeError, TimeoutError):
            logging.getLogger(__name__).warning("Pairing directory delivery failed for %s", peer)

    async def publish(first, second):
        await asyncio.gather(*(directory(peer) for peer in (first, second)
                               if peer in registry.devices and registry.devices[peer].pairing_enabled))
        await registry.publish_remote_directory()
        await registry.publish_chat_directory(admissions)

    def require_registered(*devices: tuple[str, PeerId]) -> None:
        missing = []
        for label, peer in devices:
            row = admissions.records.get(peer)
            if row is None or row.state != "approved":
                missing.append(label)
        if missing:
            raise ValueError(
                f"此设备中心未找到{'、'.join(missing)}的设备码。"
                "请在对应设备的「设置 → 设备互联」中核对授权服务器 IP，启用云端互联并保存。"
                "连接成功后，重新复制本机设备码再试。"
            )

    def administrator(request):
        if not auth.require_session(request).administrator:
            raise HTTPException(403, "需要设备中心管理员账号。")

    @app.get("/portal/api/pairings")
    async def listing(request: Request):
        administrator(request)
        return {"pairs": [row.model_dump() for row in book.rows.values()]}

    @app.put("/portal/api/pairings")
    async def set_pair(payload: AdminPair, request: Request):
        administrator(request)
        auth.require_origin(request)
        async with lock:
            try:
                require_registered(("第一台设备", payload.first), ("第二台设备", payload.second))
                book.admin(payload.first, payload.second, payload.linked)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            await publish(payload.first, payload.second)
        return {"linked": payload.linked}

    async def handle(peer, packet):
        async with lock:
            if packet == {"kind": "pairing_subscribe"}:
                registry.devices[peer].pairing_enabled = True
                await directory(peer)
                return
            if set(packet) != {"kind", "command", "id"} or not isinstance(packet["id"], str) or len(packet["id"]) != 32:
                raise ValueError("Invalid pairing command.")
            try:
                command = PairAction.model_validate(packet["command"])
                require_registered(("对方设备", command.target))
                book.apply(peer, command)
            except ValueError as exc:
                await registry.send_device(peer, {"kind": "pairing_result", "id": packet["id"], "error": str(exc)})
                return
            await publish(peer, command.target)
            await registry.send_device(peer, {"kind": "pairing_result", "id": packet["id"], "error": ""})
    return handle
