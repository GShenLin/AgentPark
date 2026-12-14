"""Signed invitation and decision exchange for devices without a coordinator."""
import json
import time
from typing import Literal
from uuid import uuid4

from pydantic import Field, TypeAdapter
from cryptography.exceptions import InvalidSignature
from src.file_transaction import atomic_write_text
from .contracts import Contract, DeviceName, PeerGrant
from .identity import peer_id, verify
from .lan_contracts import LanDevice
from .pairing import InviteId, PeerId

PATH = "/api/peers/lan/invitation"
PROTOCOL = "agentpark.lan.invitation.v1"
State = Literal["incoming", "outgoing", "linked", "declined"]


class Invitation(Contract):
    peer_id: PeerId
    name: DeviceName
    invitation: InviteId
    state: State
    address: LanDevice | None = None


class Query(Contract):
    action: Literal["invite", "withdraw"]
    target: PeerId
    invitation: InviteId
    nonce: InviteId
    name: DeviceName
    public_key: str = Field(max_length=64)
    expires_at: int
    signature: str = Field(max_length=100)


class Answer(Contract):
    target: PeerId
    invitation: InviteId
    nonce: InviteId
    state: Literal["incoming", "linked", "declined"]
    public_key: str = Field(max_length=64)
    signature: str = Field(max_length=100)


def signed(identity, phase, **body):
    body["public_key"] = identity.public_key
    return {**body, "signature": identity.sign({"protocol": PROTOCOL, "phase": phase, **body})}


def signer(message, phase):
    verify(message.public_key, message.signature,
           {"protocol": PROTOCOL, "phase": phase, **message.model_dump(exclude={"signature"})})
    return peer_id(message.public_key)


class LanPairing:
    def __init__(self, service):
        self.service = service
        self.path = service.store.root / "lan-invitations.json"
        self.rows = {}
        if self.path.exists():
            self.rows = {row.peer_id: row for row in TypeAdapter(list[Invitation]).validate_json(self.path.read_bytes())}

    def save(self, row):
        rows = {**self.rows, row.peer_id: row}
        atomic_write_text(str(self.path), json.dumps([r.model_dump() for r in rows.values()], ensure_ascii=False))
        self.rows = rows

    def linked(self, peer):
        row = self.rows.get(peer)
        return bool(row and row.state == "linked")

    def save_grant(self, row):
        store = self.service.store
        grants = {**store.grants}
        grants.setdefault(row.peer_id, PeerGrant(peer_id=row.peer_id, name=row.name))
        devices = {**store.lan_devices}
        if row.address:
            devices[row.peer_id] = row.address
        store.replace_peers(grants, devices)

    async def receive_query(self, query):
        identity = self.service.identity
        if query.target != identity.peer_id or not 0 < query.expires_at - time.time() <= 120:
            raise ValueError("局域网邀请对象或有效期不符。")
        peer = signer(query, "request")
        if peer == identity.peer_id:
            raise ValueError("不能邀请本机。")
        row = self.rows.get(peer)
        if query.action == "withdraw":
            if row and row.invitation == query.invitation and row.state != "declined":
                self.unlink(peer)
                await self.service.cloud_pairs.close_unlinked()
            return signed(identity, "answer", target=peer, invitation=query.invitation, nonce=query.nonce, state="declined")
        # Crossed invitations retain a single recipient who must still confirm.
        if (not row or (row.state == "declined" and row.invitation != query.invitation)
                or (row.state == "outgoing" and peer < identity.peer_id)):
            if row is None and sum(item.state != "declined" for item in self.rows.values()) >= 100:
                raise ValueError("局域网邀请列表已满。")
            row = Invitation(peer_id=peer, name=query.name, invitation=query.invitation, state="incoming")
            self.save(row)
        state = row.state if row.invitation == query.invitation and row.state != "outgoing" else "declined"
        return signed(identity, "answer", target=peer, invitation=query.invitation, nonce=query.nonce, state=state)

    def accept(self, peer, invitation, accept):
        row = self.rows.get(peer)
        if not row or row.invitation != invitation or row.state != "incoming":
            raise ValueError("该邀请已失效。")
        if accept:
            self.save_grant(row)
        self.save(row.model_copy(update={"state": "linked" if accept else "declined"}))

    def unlink(self, peer):
        row = self.rows.get(peer)
        if row:
            self.save(row.model_copy(update={"state": "declined"}))
        self.service.remote.discard_lan_host(peer)

    async def invite(self, device, name):
        row = self.rows.get(device.peer_id)
        if row and row.state == "incoming":
            raise ValueError("该设备已向你发送邀请，请先处理收到的邀请。")
        if row and row.state == "linked" and row.address is None:
            self.save_grant(row.model_copy(update={"address": device}))
            return
        if row is None or row.state == "declined":
            if row is None and sum(item.state != "declined" for item in self.rows.values()) >= 100:
                raise ValueError("局域网邀请列表已满。")
            row = Invitation(peer_id=device.peer_id, name=name, invitation=uuid4().hex, state="outgoing", address=device)
        elif row.address != device:
            row = row.model_copy(update={"address": device})
        self.save(row)
        await self.poll(row)

    async def poll(self, row):
        identity = self.service.identity
        nonce = uuid4().hex
        request = signed(identity, "request", action="withdraw" if row.state == "declined" else "invite", target=row.peer_id, name=self.service.store.settings.display_name,
                         nonce=nonce, invitation=row.invitation, expires_at=int(time.time()) + 60)
        raw = await self.service.lan.request(row.address, PATH, request)
        try:
            answer = Answer.model_validate_json(raw)
            if (signer(answer, "answer") != row.peer_id or answer.target != identity.peer_id or answer.nonce != nonce
                    or answer.invitation != row.invitation):
                raise ValueError("局域网设备返回的邀请凭据不匹配。")
        except InvalidSignature as exc:
            raise ValueError("局域网邀请响应签名无效。") from exc
        if self.rows.get(row.peer_id) != row:
            return
        if answer.state == "declined":
            self.save(row.model_copy(update={"state": "declined", "address": None}))
            if row.state == "linked":
                await self.service.cloud_pairs.close_unlinked()
            return
        state = "outgoing" if answer.state == "incoming" else answer.state
        if state == "linked" and (state != row.state or self.service.store.lan_devices.get(row.peer_id) != row.address):
            self.save_grant(row)
        if state != row.state:
            self.save(row.model_copy(update={"state": state}))
            if row.state == "linked":
                await self.service.connections.remove(row.peer_id)

    async def refresh(self, row):
        try:
            await self.poll(row)
            if self.linked(row.peer_id):
                await self.service.lan.reconnect(row.peer_id)
        except (OSError, ValueError) as exc:
            self.service.errors[row.peer_id] = str(exc)
