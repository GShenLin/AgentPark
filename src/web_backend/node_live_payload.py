from __future__ import annotations

from .node_live_responses import response_payload


def copy_live_items(item: dict, field: str) -> list[dict]:
    values = item.get(field)
    return [dict(value) for value in values if isinstance(value, dict)] if isinstance(values, list) else []


MAX_LIVE_ACTIVITY_BLOCKS = 64
MAX_LIVE_EVENT_STRING_CHARS = 4096
MAX_LIVE_EVENT_LIST_ITEMS = 64
MAX_LIVE_EVENT_DICT_FIELDS = 64
MAX_LIVE_EVENT_DEPTH = 6
MAX_LIVE_MEDIA_CHUNKS = 96


def live_output_requires_snapshot(item: object, last_delivered_version: int) -> bool:
    """Return whether a consumer must receive the full live-output snapshot.

    The store intentionally keeps only its latest state. A producer can therefore
    advance through multiple versions before an SSE consumer wakes up. A delta is
    safe only when it is based on the exact version that consumer last received.
    """
    if not isinstance(item, dict):
        return True
    current_version = int(item.get("version") or 0)
    expected_version = int(last_delivered_version or 0) + 1
    return bool(item.get("snapshot_required")) or current_version != expected_version


def build_live_output_payload(
    graph_id: str,
    node_id: str,
    item: dict | None,
    *,
    snapshot: bool = False,
    last_delivered_version: int = 0,
) -> dict:
    current = item if isinstance(item, dict) else {}
    send_snapshot = snapshot or live_output_requires_snapshot(current, last_delivered_version)
    payload = {
        "node_id": str(node_id or "").strip(),
        "graph_id": str(graph_id or "default").strip() or "default",
        "stream_type": "snapshot" if send_snapshot else "delta",
        "base_version": int(current.get("version") or 0) if send_snapshot else int(last_delivered_version or 0),
        "live_message": str(current.get("text") or "") if send_snapshot else "",
        "thinking_message": str(current.get("thinking_text") or "") if send_snapshot else "",
        "live_delta": "" if send_snapshot else str(current.get("live_delta") or ""),
        "thinking_delta": "" if send_snapshot else str(current.get("thinking_delta") or ""),
        "version": int(current.get("version") or 0),
        "trace_id": str(current.get("trace_id") or ""),
        "updated_at": float(current.get("updated_at") or 0),
        "is_streaming": bool(current.get("is_streaming")),
        "event_type": str(current.get("event_type") or ""),
        "event": current.get("event") if isinstance(current.get("event"), dict) else None,
        "interactive_session_id": str(current.get("interactive_session_id") or ""),
        "media_chunks": copy_live_items(current, 'media_chunks'),
    }
    if send_snapshot or bool(current.get("activity_blocks_changed")):
        payload["activity_blocks"] = copy_live_items(current, 'activity_blocks')
    if send_snapshot:
        payload.update(response_payload(current))
    return payload


def _compact_live_value(value: object, *, depth: int = 0) -> object:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) <= MAX_LIVE_EVENT_STRING_CHARS:
            return value
        return value[:MAX_LIVE_EVENT_STRING_CHARS] + "…"
    if isinstance(value, dict):
        if depth >= MAX_LIVE_EVENT_DEPTH:
            return "[nested value omitted]"
        output: dict[str, object] = {}
        for index, (key, child) in enumerate(value.items()):
            if index >= MAX_LIVE_EVENT_DICT_FIELDS:
                output["_truncated_fields"] = len(value) - MAX_LIVE_EVENT_DICT_FIELDS
                break
            output[str(key)] = _compact_live_value(child, depth=depth + 1)
        return output
    if isinstance(value, (list, tuple)):
        if depth >= MAX_LIVE_EVENT_DEPTH:
            return "[nested value omitted]"
        output = [
            _compact_live_value(child, depth=depth + 1)
            for child in list(value)[:MAX_LIVE_EVENT_LIST_ITEMS]
        ]
        if len(value) > MAX_LIVE_EVENT_LIST_ITEMS:
            output.append({"_truncated_items": len(value) - MAX_LIVE_EVENT_LIST_ITEMS})
        return output
    return _compact_live_value(str(value), depth=depth)


def compact_live_event(event: dict | None) -> dict:
    compacted = _compact_live_value(event or {})
    return compacted if isinstance(compacted, dict) else {}
