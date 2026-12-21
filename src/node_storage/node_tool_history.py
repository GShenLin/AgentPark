from __future__ import annotations

from typing import Any

from src.message_protocol import now_text
from src.message_resources import build_resource_part


def build_tool_call_history_envelope(event: dict[str, Any]) -> dict[str, Any]:
    call_id = str(event.get("call_id") or "").strip()
    name = str(event.get("name") or "tool").strip() or "tool"
    if not call_id:
        raise ValueError("tool history entry requires call_id")

    part: dict[str, Any] = {
        "type": "tool_call",
        "call_id": call_id,
        "name": name,
        "provider": str(event.get("provider") or "").strip(),
        "status": str(event.get("status") or "completed").strip() or "completed",
        "duration_ms": event.get("duration_ms"),
        "error": str(event.get("error") or "").strip(),
        "result_preview": str(event.get("result_preview") or "").strip(),
    }
    if isinstance(event.get("result_chars"), int):
        part["result_chars"] = event.get("result_chars")
    if "result_preview_truncated" in event:
        part["result_preview_truncated"] = bool(event.get("result_preview_truncated"))
    result_tail_preview = str(event.get("result_tail_preview") or "").strip()
    if result_tail_preview:
        part["result_tail_preview"] = result_tail_preview
    if "result_tail_preview_truncated" in event:
        part["result_tail_preview_truncated"] = bool(event.get("result_tail_preview_truncated"))
    arguments = event.get("arguments")
    if isinstance(arguments, dict):
        part["args"] = arguments
    diagnostics = event.get("diagnostics")
    if isinstance(diagnostics, list):
        part["diagnostics"] = [str(item) for item in diagnostics]
    sources = event.get("sources")
    if isinstance(sources, list):
        part["sources"] = [dict(item) for item in sources if isinstance(item, dict)]
    details = event.get("details")
    if isinstance(details, dict) and details:
        part["details"] = dict(details)

    return {
        "id": f"tool-{call_id}",
        "role": "tool",
        "parts": [part],
        "created_at": now_text(),
    }


def build_tool_image_history_envelope(event: dict[str, Any]) -> dict[str, Any] | None:
    raw_images = event.get("tool_images")
    if not isinstance(raw_images, list) or not raw_images:
        return None
    call_id = str(event.get("call_id") or "").strip()
    if not call_id:
        return None
    name = str(event.get("name") or "tool").strip() or "tool"
    resource_parts: list[dict[str, Any]] = []
    captions: list[str] = []
    for item in raw_images:
        if not isinstance(item, dict):
            continue
        raw_res = item.get("resource") if item.get("type") == "resource" and isinstance(item.get("resource"), dict) else item
        uri = str(raw_res.get("uri") or "").strip()
        if not uri:
            continue
        metadata = raw_res.get("metadata") if isinstance(raw_res.get("metadata"), dict) else None
        if metadata:
            caption_text = str(metadata.get("caption") or "").strip()
            if caption_text:
                captions.append(caption_text)
        resource_parts.append(
            build_resource_part(
                uri=uri,
                kind=raw_res.get("kind") or "image",
                mime=raw_res.get("mime") or "",
                name=raw_res.get("name") or "",
                source=raw_res.get("source") or "tool_image",
                metadata=metadata,
                resource_id=raw_res.get("id") or "",
            )
        )
    if not resource_parts:
        return None
    caption = captions[0] if len(resource_parts) == 1 and captions else f"{name} ({len(resource_parts)})"
    return {
        "id": f"tool-image-{call_id}",
        "role": "assistant_progress",
        "parts": [
            {
                "type": "meta",
                "meta": {
                    "kind": "tool_image",
                    "context_policy": "exclude",
                    "tool_name": name,
                    "call_id": call_id,
                    "caption": caption,
                },
            },
            *resource_parts,
        ],
        "created_at": now_text(),
    }
