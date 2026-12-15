from __future__ import annotations

import json

from .contracts import GroupConflict, GroupPermissionError, PublishMessage
from .mentions import resolve_group_mentions
from .repository import GroupRepository


class GroupMessages:
    def __init__(self, repository: GroupRepository):
        self.repo = repository

    def publish(
        self,
        group_id: str,
        command: PublishMessage,
        actor_id: str | None,
        *,
        member_labels: dict[str, str] | None = None,
    ) -> dict:
        with self.repo.transaction() as db:
            group = self.repo.read(db, group_id, actor_id)
            members = {member.node_id for member in group.members}
            explicit_recipients = (
                list(command.recipient_ids) if command.recipient_ids is not None
                else [command.recipient_id] if command.recipient_id is not None
                else None
            )
            if explicit_recipients is not None:
                for target_id in explicit_recipients:
                    if target_id not in members:
                        raise GroupPermissionError("recipient must be a current group member")
                    if target_id == actor_id:
                        raise GroupConflict("send to a teammate, not yourself")
            if (actor_id is not None and command.intent == "action"
                    and explicit_recipients is None and not command.broadcast_reason.strip()):
                raise GroupConflict("peer actions require recipient_id; use group_post_update for shared status "
                                    "or group_broadcast_message with a reason why all members must act")
            actor_key = "user" if actor_id is None else "node:" + actor_id
            excluded = set()
            if not command.attachments:
                excluded.add("attachments")
            if command.recipient_ids is None:
                excluded.add("recipient_ids")
            encoded = command.model_dump_json(exclude=excluded)
            previous = db.execute("""SELECT command,event_seq FROM message_requests
                WHERE group_id=? AND actor_key=? AND request_id=?""",
                (group_id, actor_key, command.request_id)).fetchone()
            if previous:
                if previous["command"] != encoded:
                    raise GroupConflict("request_id was already used for another message")
                row = dict(db.execute("SELECT * FROM events WHERE seq=?", (previous["event_seq"],)).fetchone())
                row["payload"] = json.loads(row["payload"])
                return row
            targeted_ids: list[str] = []
            broadcast = False
            if command.intent == "action":
                if explicit_recipients is not None:
                    targeted_ids = explicit_recipients
                elif command.broadcast_reason.strip():
                    broadcast = True
                elif actor_id is None:
                    labels = member_labels or {}
                    mention = resolve_group_mentions(
                        command.text,
                        [(m.node_id, labels.get(m.node_id)) for m in group.members],
                    )
                    if mention.broadcast:
                        broadcast = True
                    elif mention.recipient_ids:
                        targeted_ids = list(mention.recipient_ids)
                    elif group.kind == "board":
                        if group.leader_id is None or group.leader_id not in members:
                            raise GroupConflict("组内没有可接收消息的组长。")
                        targeted_ids = [group.leader_id]
                    else:
                        broadcast = True
            if broadcast and not members:
                raise GroupConflict("当前没有可接收消息的成员。")
            recipients = (
                [] if command.intent == "update"
                else targeted_ids if targeted_ids
                else [m.node_id for m in group.members]
            )
            recipient_id = targeted_ids[0] if len(targeted_ids) == 1 else None
            payload = {
                "text": command.text,
                "recipient_id": recipient_id,
                "intent": command.intent,
                "broadcast_reason": command.broadcast_reason,
                "attachments": [item.model_dump() for item in command.attachments],
            }
            if len(targeted_ids) > 1:
                payload["recipient_ids"] = targeted_ids
            event = self.repo.event(db, group, "update" if command.intent == "update" else "message", actor_id,
                                   payload, recipients=recipients)
            db.execute("INSERT INTO message_requests VALUES(?,?,?,?,?)",
                       (group_id, actor_key, command.request_id, encoded, event["seq"]))
            return event
