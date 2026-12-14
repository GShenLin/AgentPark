"""Delete conversation records within one explicitly selected session."""
from pathlib import Path
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .deletion_undo_store import deletion_undo_store
from src.node_storage.node_execution_context import resolve_node_storage_paths
from src.node_storage.node_memory_store import delete_node_memory_record, delete_node_memory_turn, restore_node_memory_records
from src.node_storage.node_session_store import SessionNotFound, read_session, session_id_for_item
from src.node_storage.node_session_turns import inflight_sessions
from src.node_storage.runtime_state_memory_store import runtime_state_memory_store


class SessionMessageSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["messages"]
    message_ids: list[str] = Field(min_length=1)


class SessionTurnSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["turn"]
    user_message_id: str = Field(min_length=1)


def delete_session_records(config_path: str, graph: str, node: str, session_id: str,
                           selection: SessionMessageSelection | SessionTurnSelection) -> dict:
    result = {}

    def delete(state):
        try:
            read_session(config_path, session_id)
        except SessionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        occupied = set(inflight_sessions(state)) | {session_id_for_item(i) for i in state.get("pending", [])}
        if session_id in occupied:
            raise HTTPException(409, "请先停止当前会话的任务并处理待发送消息，再删除对话")
        paths = resolve_node_storage_paths(config_path, session_id)
        ids = ([selection.user_message_id] if isinstance(selection, SessionTurnSelection)
               else selection.message_ids)
        ids = list(dict.fromkeys(value.strip() for value in ids))
        if any(not value for value in ids):
            raise HTTPException(422, "message IDs must not be blank")
        snapshots = []
        deleted_ids = []
        deleted = 0
        entry = None
        try:
            for message_id in ids:
                operation = delete_node_memory_turn if isinstance(selection, SessionTurnSelection) else delete_node_memory_record
                change = operation(**paths, **{
                    "user_message_id" if isinstance(selection, SessionTurnSelection) else "message_id": message_id,
                }, capture_deleted=True)
                if not change["deleted"]:
                    raise HTTPException(404, "message or turn not found in this session")
                snapshots.extend(change["records"])
                deleted += change["deleted"]
                deleted_ids.extend(change.get("message_ids", [message_id]))

            # Keep undo paths relative to the node, including sessions/<id>/.
            node_dir = Path(config_path).resolve().parent
            portable = [{
                "messages_path": str(Path(item["messages_path"]).resolve().relative_to(node_dir)),
                "memory_path": str(Path(item["memory_path"]).resolve().relative_to(node_dir)),
                "records": item["records"],
                "original_order": item["original_order"],
            } for item in reversed(snapshots)]
            entry = deletion_undo_store.begin("delete_dialogue", {
                "graph_id": graph, "node_id": node, "session_id": session_id,
                "message_ids": deleted_ids,
            })
            token = None
            if entry is not None:
                deletion_undo_store.write_json(entry, "records.json", portable)
                token = deletion_undo_store.commit(entry)
            result.update(ok=True, deleted=deleted, message_ids=deleted_ids, undo_token=token)
        except Exception:
            if snapshots:
                restore_node_memory_records(**paths, snapshots=list(reversed(snapshots)))
            deletion_undo_store.discard(entry)
            raise

    runtime_state_memory_store.update(config_path, delete)
    return result
