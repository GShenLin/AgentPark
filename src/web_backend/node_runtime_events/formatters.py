"""Pure formatting and classification helpers for node runtime events."""
from __future__ import annotations

import json


def parse_provider_request_summary(value: object) -> dict | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        payload = json.loads(value)
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def persistence_failures(exc: Exception) -> list[dict[str, str]]:
    failures = getattr(exc, "failures", None)
    if not isinstance(failures, (list, tuple)):
        return []
    return [
        {
            "target": str(getattr(failure, "target", "") or ""),
            "path": str(getattr(failure, "path", "") or ""),
            "error": str(getattr(failure, "error", "") or ""),
        }
        for failure in failures
    ]


def is_failed_tool_event(event: dict) -> bool:
    status = str(event.get("status") or "").strip().lower()
    error = str(event.get("error") or "").strip()
    return bool(error) or status in {"error", "blocked", "timeout", "exception", "stopped", "failed"}


def server_tool_history_event(event: dict, *, tool_type: str, status: str) -> dict:
    history_event: dict = {
        "call_id": str(event.get("call_id") or "").strip(),
        "name": tool_type,
        "provider": str(event.get("provider") or "").strip(),
        "status": status,
    }
    action = event.get("action")
    if isinstance(action, dict):
        history_event["arguments"] = dict(action)
    sources = event.get("sources")
    if isinstance(sources, list) and sources:
        history_event["result_preview"] = f"{len(sources)} source{'s' if len(sources) != 1 else ''}"
        history_event["sources"] = [dict(item) for item in sources if isinstance(item, dict)]
    details = event.get("details")
    if isinstance(details, dict) and details:
        history_event["details"] = dict(details)
    if status in {"failed", "error", "cancelled", "timeout"}:
        history_event["error"] = str(event.get("error") or f"Server tool {status}").strip()
    return history_event


def _web_search_display_query(action: dict, details: dict) -> str:
    for value in (
        action.get("query"),
        action.get("search_query"),
        details.get("query"),
        details.get("search_query"),
    ):
        text = str(value or "").strip()
        if text:
            return text
    for value in (action.get("queries"), details.get("queries")):
        if not isinstance(value, list):
            continue
        for query in value:
            text = str(query or "").strip()
            if text:
                return text
    return ""


def server_tool_live_block(event: dict, *, tool_type: str, status: str) -> dict:
    label_by_type = {
        "web_search": "WebSearch",
        "file_search": "FileSearch",
        "image_generation": "ImageGeneration",
    }
    action = event.get("action") if isinstance(event.get("action"), dict) else {}
    details = event.get("details") if isinstance(event.get("details"), dict) else {}
    text = ""
    if tool_type == "web_search":
        text = _web_search_display_query(action, details)
    elif tool_type == "file_search":
        text = str(action.get("query") or action.get("search_query") or details.get("query") or "").strip()
    elif tool_type == "image_generation":
        text = str(action.get("prompt") or details.get("prompt") or details.get("revised_prompt") or "").strip()
    label = (
        "Web Searching"
        if tool_type == "web_search"
        else label_by_type.get(tool_type, "".join(part.title() for part in tool_type.split("_")) or "Tool")
    )
    block: dict = {
        "id": f"server_tool:{str(event.get('call_id') or '').strip()}",
        "type": tool_type,
        "label": label,
        "status": status,
        "provider": str(event.get("provider") or "").strip(),
        "call_id": str(event.get("call_id") or "").strip(),
    }
    if text:
        block["text"] = text
    sources = event.get("sources")
    if isinstance(sources, list) and sources:
        block["sources"] = [dict(item) for item in sources if isinstance(item, dict)]
    if action:
        block["action"] = dict(action)
    if details:
        block["details"] = dict(details)
    return block


def looks_like_network_error(event: dict) -> bool:
    text = " ".join(str(event.get(key) or "") for key in ("message", "stage", "source", "error", "status")).lower()
    return any(
        token in text for token in ("network", "timeout", "retry", "connection", "connect", "http", "rate limit")
    )


def advance_stream_chars(
    *,
    current_total: int,
    previous_text: str,
    next_text: str,
    delta: object,
) -> int:
    total = max(0, int(current_total or 0))
    delta_text = str(delta or "")
    if delta_text:
        return total + len(delta_text)
    if next_text.startswith(previous_text):
        return total + max(0, len(next_text) - len(previous_text))
    return max(total, len(next_text))
