from __future__ import annotations

import hashlib
import uuid

from .device_chat_contracts import Room
from .identity import DeviceIdentity, canonical, peer_id, verify


def private_room(scope: str, members: list[str]) -> Room:
    members = sorted(members)
    identifier = hashlib.sha256(canonical({"device_chat_private_v1": [scope, *members]})).hexdigest()
    return Room(scope=scope, id=identifier, members=members, revision=1)


def group_room(scope: str, owner: DeviceIdentity, members: list[str], previous: Room | None = None) -> Room:
    revision = previous.revision + 1 if previous else 1
    old_admissions = previous.admitted_at if previous else {}
    room = Room(scope=scope, id=previous.id if previous else owner.peer_id + uuid.uuid4().hex,
                members=sorted(members), revision=revision,
                admitted_at={member: old_admissions.get(member, revision) for member in members},
                owner_key=owner.public_key)
    return room.model_copy(update={"signature": owner.sign(_proof(room))})


def _proof(room: Room) -> dict:
    return {"device_chat_roster_v1": room.model_dump(exclude={"signature"})}


def verify_room(room: Room) -> str | None:
    if not room.owner_key:
        if len(room.members) != 2 or room != private_room(room.scope, room.members):
            raise ValueError("Invalid private chat identity.")
        return None
    owner = peer_id(room.owner_key)
    if len(room.id) != 96 or not room.id.startswith(owner) or owner not in room.members:
        raise ValueError("Invalid group owner.")
    verify(room.owner_key, room.signature, _proof(room))
    return owner
