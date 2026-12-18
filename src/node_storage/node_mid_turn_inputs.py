"""Atomic admission of direct user messages into an already running node turn."""
from .node_event_sequence import bump_node_event_seq
from .node_state_machine import parse_node_state
from .runtime_state_memory_store import runtime_state_memory_store
from .node_message_delivery import GROUP_TASK_SOURCES, persist_delivered_message
from .node_session_store import DEFAULT_SESSION_ID, session_id_for_item
from .node_session_turns import inflight_sessions


def consume_mid_turn_user_inputs(config_path: str, limit: int = 16, *, developer_only: bool = False,
                                 session_id: str = DEFAULT_SESSION_ID) -> list[dict]:
    if not config_path:
        return []
    consumed: list[dict] = []
    max_items = max(1, int(limit or 16))

    def mutate(payload: dict) -> None:
        if bool(payload.get("_delete_requested")) or bool(payload.get("_stop_requested")):
            return
        if parse_node_state(payload.get("state")) != "working" or session_id not in inflight_sessions(payload):
            return
        pending = payload.get("pending")
        if not pending:
            return
        node_id = str(payload.get("node_id") or "").strip()
        remaining: list = []
        for item in pending:
            if (len(consumed) < max_items and isinstance(item, dict) and item.get("delivery") != "queue"
                    and session_id_for_item(item) == session_id
                    and is_mid_turn_input(item, node_id, developer_only=developer_only)):
                persist_delivered_message(config_path, item)
                consumed.append(item)
            else:
                remaining.append(item)
        if len(remaining) != len(pending):
            payload["pending"] = remaining
            payload["pending_count"] = len(remaining)
            bump_node_event_seq(payload)

    runtime_state_memory_store.update(config_path, mutate)
    return consumed


def is_mid_turn_input(item: object, node_id: str, *, developer_only: bool) -> bool:
    if is_direct_user_input(item, node_id, developer_only=developer_only):
        return True
    if not isinstance(item, dict) or str(item.get("source") or "").strip() not in GROUP_TASK_SOURCES:
        return False
    if item.get("delivery") != "immediate":
        return False
    if developer_only and item.get("_access_role") == "nondeveloper":
        return False
    payload = item.get("payload")
    return isinstance(payload, dict) and str(payload.get("role") or "").strip().lower() == "user"


def is_direct_user_input(item: object, node_id: str, *, developer_only: bool) -> bool:
    if not isinstance(item, dict) or str(item.get("source") or "").strip() != "emit":
        return False
    if developer_only and item.get("_access_role") == "nondeveloper":
        return False
    try:
        depth = int(float(item.get("depth") or 0))
    except (ValueError, TypeError, OverflowError):
        return False
    if depth != 0 or str(item.get("link_id") or "").strip():
        return False
    from_node = str(item.get("from") or "").strip()
    if node_id and from_node and from_node != node_id:
        return False
    payload = item.get("payload")
    return isinstance(payload, dict) and str(payload.get("role") or "").strip().lower() == "user"
