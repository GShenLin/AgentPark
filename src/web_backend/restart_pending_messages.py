"""Merge interrupted turns with the authoritative waiting-message queue."""
from copy import deepcopy
import os

from nodes.codex_node.runtime.thread_state import THREAD_STATE_FILENAME, read_active_turn_state
from src.node_storage.node_session_store import session_directory
from src.node_storage.node_session_turns import inflight_sessions
from src.node_storage.pending_message_store import pending_message_store
from .restart_recovery_contract import RestartRecoveryError, build_restart_model_state


def _codex_native_turn_reference(config_path: str, tag: dict, session_id: str, turn: dict) -> dict[str, str]:
    if str(tag.get("node_type_id") or "").strip() != "codex_node":
        return {}
    state_path = str(session_directory(config_path, session_id) / THREAD_STATE_FILENAME)
    if not os.path.isfile(state_path):
        return {}
    try:
        state = read_active_turn_state(state_path)
    except Exception as exc:
        return {"native_turn_lookup_error": f"{type(exc).__name__}: {exc}"}
    turn_id = state.get("active_turn_id", "")
    thread_id = state.get("thread_id", "")
    active_trace = state.get("active_trace_id", "")
    turn_trace = str(turn.get("trace_id") or "").strip()
    if not turn_id or not thread_id:
        return {}
    if not active_trace or not turn_trace or active_trace != turn_trace:
        return {}
    return {"native_thread_id": thread_id, "native_turn_id": turn_id}


def build_restart_pending_messages(config_path: str, tag: dict, checkpoint: dict,
                                   remaining: list[str], current: dict, owner_id: str) -> list[dict]:
    snapshot = checkpoint["runtime_state"]
    turns = inflight_sessions(snapshot)
    pending = []
    for session_id in remaining:
        turn = deepcopy(turns[session_id])
        turn["_runtime_owner_id"] = owner_id
        recovery = {
            "schema_version": checkpoint["schema_version"],
            "restart_id": str(tag["restart_id"]),
            "graph_id": str(tag["graph_id"]),
            "node_id": str(tag["node_id"]),
            "session_id": session_id,
            "model_state": build_restart_model_state(checkpoint, session_id),
        }
        recovery.update(_codex_native_turn_reference(config_path, tag, session_id, turn))
        turn["_restart_recovery"] = recovery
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
