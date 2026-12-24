"""Prompt-cache-preserving batch image pruning and tool image input serialization."""
from __future__ import annotations

from typing import Any

from src.providers.provider_message_policy import MESSAGE_KIND_FIELD
from src.providers.responses_input_items import build_responses_message_input_item
from src.tool.local_image import prepare_local_image

_FRAME_KINDS = {key: f"computer_use_{key}" for key in ("state", "sample", "roi")}
_ALL_FRAME_KINDS = frozenset(_FRAME_KINDS.values())

PRUNE_IMAGES_AT = 16
KEEP_IMAGE_RESULTS = 2
PRUNED_FRAME_STUB = "[older desktop frame pruned]"


def _is_live_desktop_frame_message(msg: object) -> bool:
    if not isinstance(msg, dict):
        return False
    if msg.get("role") != "user" or msg.get(MESSAGE_KIND_FIELD) not in _ALL_FRAME_KINDS:
        return False
    content = msg.get("content")
    return isinstance(content, list) and any(
        isinstance(part, dict) and part.get("type") in {"image_url", "input_image"}
        for part in content
    )


def prune_desktop_frame_images_batch(
    messages: list[dict[str, Any]],
    *,
    prune_at: int = PRUNE_IMAGES_AT,
    keep_recent: int = KEEP_IMAGE_RESULTS,
) -> int:
    """Batch-prune older desktop screenshots only when count exceeds prune_at (preserves KV cache prefix)."""
    live_indices = [idx for idx, msg in enumerate(messages) if _is_live_desktop_frame_message(msg)]
    if len(live_indices) <= prune_at:
        return 0
    keep = max(1, int(keep_recent))
    to_prune = live_indices[:-keep] if keep < len(live_indices) else []
    pruned = 0
    for idx in to_prune:
        msg = messages[idx]
        messages[idx] = {**msg, "content": [{"type": "text", "text": PRUNED_FRAME_STUB}]}
        pruned += 1
    return pruned


def append_chat_tool_images(
    runtime: Any,
    images,
    *,
    prune_at: int | None = None,
    keep_recent: int | None = None,
) -> None:
    """Append tool images at tail and hysteresis-prune old desktop frames in batches to protect KV cache."""
    pending = []
    has_desktop_frame = False
    for image in images:
        part = build_tool_image_content_item(image)
        if part is None:
            raise ValueError("Image tool output has no image data")
        image_url = {"url": part["image_url"]}
        if "detail" in part:
            image_url["detail"] = part["detail"]
        kind = _FRAME_KINDS.get(image.get("desktop_frame"))
        if kind:
            has_desktop_frame = True
        pending.append((kind, [
            {"type": "text", "text": image.get("label") or f"Image from tool: {image.get('path', '')}"},
            {"type": "image_url", "image_url": image_url},
        ]))

    for kind, content in pending:
        tags = {MESSAGE_KIND_FIELD: kind} if kind else {}
        runtime.Message("user", content, persist=False, **tags)

    if has_desktop_frame and isinstance(getattr(runtime, "messages", None), list):
        cfg = getattr(runtime, "config", None) if isinstance(getattr(runtime, "config", None), dict) else {}
        effective_prune_at = int(prune_at if prune_at is not None else cfg.get("desktopImagePruneAt", PRUNE_IMAGES_AT))
        effective_keep = int(keep_recent if keep_recent is not None else cfg.get("desktopImageKeepRecent", KEEP_IMAGE_RESULTS))
        prune_desktop_frame_images_batch(runtime.messages, prune_at=effective_prune_at, keep_recent=effective_keep)


def build_tool_image_content_item(image_data: dict[str, Any] | None):
    if not isinstance(image_data, dict):
        return None

    base64_data = image_data.get("base64")
    if base64_data:
        encoded = base64_data.decode("utf-8") if isinstance(base64_data, bytes) else str(base64_data)
        encoded = encoded.strip()
        if not encoded:
            return None
        mime_type = str(image_data.get("mime_type") or "image/png").strip() or "image/png"
        image_url = f"data:{mime_type};base64,{encoded}"
    else:
        path = str(image_data.get("path") or "").strip()
        if not path:
            return None
        if path.startswith(("https://", "http://", "data:image/")):
            image_url = path
        else:
            prepared = prepare_local_image(path, image_data.get("detail", "high"))
            image_url = f"data:{prepared['mime_type']};base64,{prepared['base64_image']}"

    part = {"type": "input_image", "image_url": image_url}
    if "detail" in image_data:
        if image_data["detail"] not in {"high", "original"}:
            raise ValueError("Tool image detail must be high or original")
        part["detail"] = image_data["detail"]
    return part


def build_image_tool_output(call_id: str, text: str, images) -> dict[str, Any]:
    content = [{"type": "input_text", "text": text}]
    for image in images:
        part = build_tool_image_content_item(image)
        if part is None:
            raise ValueError("Image tool output has no image data")
        content.append(part)
    return {"type": "function_call_output", "call_id": call_id, "output": content, "status": "completed"}


def build_tool_image_responses_input_item(image_data: dict[str, Any] | None):
    part = build_tool_image_content_item(image_data)
    if part is None:
        return None

    return build_responses_message_input_item(
        role="user",
        content=[
            {"type": "input_text", "text": image_data.get("label") or "Image captured by tool."},
            part,
        ],
    )
