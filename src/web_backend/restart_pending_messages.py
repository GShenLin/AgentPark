"""Merge interrupted turns with the authoritative waiting-message queue."""
from copy import deepcopy

from src.node_storage.node_session_turns import inflight_sessions
from src.node_storage.pending_message_store import pending_message_store
from .restart_recovery_contract import RestartRecoveryError, build_restart_model_state


def build_restart_pending_messages(config_path: str, tag: dict, checkpoint: dict,
                                   remaining: list[str], current: dict, owner_id: str) -> list[dict]:
    snapshot = checkpoint["runtime_state"]
    turns = inflight_sessions(snapshot)
    pending = []
    for session_id in remaining:
        turn = deepcopy(turns[session_id])
        turn["_runtime_owner_id"] = owner_id
        turn["_restart_recovery"] = {
            "schema_version": checkpoint["schema_version"],
            "restart_id": str(tag["restart_id"]),
            "graph_id": str(tag["graph_id"]),
            "node_id": str(tag["node_id"]),
            "session_id": session_id,
            "model_state": build_restart_model_state(checkpoint, session_id),
        }
        pending.append(turn)
    # The queue file contains current edits/deletions. Checkpoint waiting
    # messages are needed only when upgrading from a memory-only queue.
    checkpoint_pending = [] if pending_message_store.path(config_path).exists() else snapshot.get("pending") or []
    for item in checkpoint_pending:
        if not isinstance(item, dict):
            raise RestartRecoveryError("restart checkpoint pending items must be objects")
        next_item = deepcopy(item)
        next_item["_runtime_owner_id"] = owner_id
        pending.append(next_item)
    for item in current.get("pending") or []:
        if not isinstance(item, dict):
            raise RestartRecoveryError("current pending items must be objects")
        reference = item.get("_restart_recovery")
        if (isinstance(reference, dict) and reference.get("restart_id") == tag["restart_id"]
                and reference.get("session_id") not in remaining):
            continue
        if any(item.get("trace_id") and item["trace_id"] == entry.get("trace_id") for entry in pending):
            continue
        next_item = deepcopy(item)
        next_item["_runtime_owner_id"] = owner_id
        pending.append(next_item)
    return pending
