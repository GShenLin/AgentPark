"""Coordinator-owned bilateral links. Device enrollment and resource grants are separate."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, TypeAdapter
from src.file_transaction import atomic_write_text
from .contracts import Contract, DeviceName

PeerId = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
InviteId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class Pair(Contract):
    sender: PeerId
    recipient: PeerId
    invitation: InviteId
    linked: bool = False


class PairAction(Contract):
    target: PeerId
    action: Literal["invite", "accept", "decline", "remove"]
    invitation: InviteId | None = None


class PairDevice(Contract):
    peer_id: PeerId
    name: DeviceName
    state: Literal["incoming", "outgoing", "linked"]
    invitation: InviteId


class PairBook:
    def __init__(self, path: Path | None):
        self.path = path
        saved = TypeAdapter(list[Pair]).validate_json(path.read_bytes()) if path and path.exists() else []
        self.rows = {self.key(row.sender, row.recipient): row for row in saved}
        if len(saved) != len(self.rows):
            raise ValueError("Duplicate device pair.")

    @staticmethod
    def key(a, b):
        if a == b:
            raise ValueError("不能与本机建立互联关系。")
        return tuple(sorted((a, b)))

    def linked(self, a, b):
        row = self.rows.get(tuple(sorted((a, b))))
        return bool(row and row.linked)

    def set(self, a, b, row):
        key = self.key(a, b)
        rows = self.rows.copy()
        if row is None:
            rows.pop(key, None)
        else:
            rows[key] = row
        if self.path:
            atomic_write_text(str(self.path), json.dumps([item.model_dump() for item in rows.values()]))
        self.rows = rows

    def admin(self, a, b, linked):
        self.set(a, b, Pair(sender=a, recipient=b, invitation=uuid4().hex, linked=True) if linked else None)

    def apply(self, actor, command):
        other = command.target
        row = self.rows.get(self.key(actor, other))
        if command.action == "invite":
            if row:
                if row.sender == actor and not row.linked:
                    return
                raise ValueError("互联状态已变化，请刷新后操作。")
            self.set(actor, other, Pair(sender=actor, recipient=other, invitation=uuid4().hex))
            return
        if not row or command.invitation != row.invitation:
            raise ValueError("该邀请或互联关系已失效。")
        if command.action in {"accept", "decline"} and (row.linked or actor != row.recipient):
            raise ValueError("只有收到邀请的设备可以处理待确认的邀请。")
        self.set(actor, other, row.model_copy(update={"linked": True}) if command.action == "accept" else None)

    def directory(self, actor, admissions):
        devices = []
        for row in self.rows.values():
            if actor not in (row.sender, row.recipient):
                continue
            incoming = row.recipient == actor
            device = admissions.records.get(row.sender if incoming else row.recipient)
            if device is None or device.state != "approved":
                continue
            state = "linked" if row.linked else "incoming" if incoming else "outgoing"
            devices.append(PairDevice(peer_id=device.peer_id, name=device.name, state=state,
                                      invitation=row.invitation).model_dump())
        return devices
