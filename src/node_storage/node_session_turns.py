"""Session turn ownership with a single representative for node-wide views."""

from .node_session_store import session_id_for_item
from .node_state_machine import parse_node_state


def inflight_sessions(state: dict) -> dict[str, dict]:
    turns = state.get("inflight_sessions")
    if turns:
        return turns
    item = state.get("inflight")
    return {session_id_for_item(item): item} if isinstance(item, dict) else {}


def session_state(state: dict, session_id: str) -> str:
    node_state = parse_node_state(state.get("state"))
    turns = inflight_sessions(state)
    if node_state != "stop" and turns:
        return "working" if session_id in turns else "idle"
    return node_state


def set_inflight_sessions(state: dict, turns: dict[str, dict]) -> None:
    if turns:
        state["inflight_sessions"] = turns
        state["inflight"] = next(iter(turns.values()))
    else:
        state.pop("inflight_sessions", None)
        state.pop("inflight", None)
        state.pop("inflight_at", None)
