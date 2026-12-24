"""Completion receipts for the exact results present when the user clicked."""
from .node_event_sequence import bump_node_event_seq
from .node_session_store import (
    SessionCompletionCursor, SessionNotFound, is_group_task_session, read_session,
    unread_completion, write_session,
)
from .node_session_turns import inflight_sessions
from .runtime_state_memory_store import runtime_state_memory_store


def acknowledge_completion(path: str, document: dict, completion_id: str) -> bool:
    """Compare and write while holding the node's runtime lock."""
    if unread_completion(document) != completion_id:
        return False
    document["read_completion_id"] = completion_id
    document["read_completion_cursor"] = document.get("completion_cursor")
    write_session(path, document)
    return True


def acknowledge_group_tasks(path: str, completions: dict[str, str]) -> dict[str, SessionCompletionCursor | None]:
    receipts = {}

    def acknowledge(state):
        running = inflight_sessions(state)
        for session_id, completion_id in completions.items():
            if session_id in running:
                continue
            try:
                document = read_session(path, session_id)
            except SessionNotFound:
                continue  # Cleared since the list was displayed.
            if document["archived"] or not is_group_task_session(document):
                continue
            if acknowledge_completion(path, document, completion_id):
                receipts[session_id] = document["read_completion_cursor"]
        if receipts:
            bump_node_event_seq(state)

    runtime_state_memory_store.update(path, acknowledge)
    return receipts
