from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime
import json
import os
import threading
from typing import Any
import uuid

from src.message_resources import build_resource_part
from .tool_result_processing import ToolResultProcessingOutcome


CONVERSATION_IMAGE_SOURCE_KINDS = frozenset({
    "local_image",
    "computer_use_state",
    "computer_use_roi",
    "mcp_image",
})

_EXT_BY_MIME = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
}
_CACHE_LOCK = threading.Lock()
_MAX_CACHE_ENTRIES = 256


@dataclass(frozen=True)
class MaterializedToolImages:
    cleaned_result: Any
    images: tuple[dict[str, Any], ...] = ()
    tool_images: tuple[dict[str, Any], ...] = ()
    diagnostics: tuple[str, ...] = ()


def materialize_tool_images(
    owner: object,
    *,
    tool_name: str,
    call_id: str,
    outcome: ToolResultProcessingOutcome,
) -> MaterializedToolImages:
    if not outcome.images:
        return MaterializedToolImages(
            cleaned_result=outcome.cleaned_result,
            images=outcome.images,
            diagnostics=outcome.diagnostics,
        )

    qualifying = [
        isinstance(image, dict) and image.get("source_kind") in CONVERSATION_IMAGE_SOURCE_KINDS
        for image in outcome.images
    ]
    if not any(qualifying):
        return MaterializedToolImages(
            cleaned_result=outcome.cleaned_result,
            images=outcome.images,
            diagnostics=outcome.diagnostics,
        )

    artifact_dir = _artifact_dir(owner)
    diagnostics = list(outcome.diagnostics)
    updated_images: list[dict[str, Any]] = []
    tool_images: list[dict[str, Any]] = []
    saved_paths: dict[int, str] = {}

    for index, image in enumerate(outcome.images):
        if not isinstance(image, dict) or image.get("source_kind") not in CONVERSATION_IMAGE_SOURCE_KINDS:
            updated_images.append(image)
            continue

        source_kind = str(image.get("source_kind") or "")
        mime_type = str(image.get("mime_type") or "image/png").split(";")[0].strip().lower() or "image/png"
        artifact_key = str(image.get("artifact_key") or "").strip()
        resolved_path = ""
        already_published = False

        if source_kind == "local_image":
            raw_path = str(image.get("path") or "").strip()
            if raw_path and os.path.isfile(raw_path):
                resolved_path = os.path.abspath(raw_path)
            elif artifact_dir is not None and isinstance(image.get("base64"), str) and image["base64"].strip():
                try:
                    resolved_path = _write_base64_image(
                        artifact_dir=artifact_dir,
                        base64_text=image["base64"],
                        mime_type=mime_type,
                        tool_name=tool_name,
                        call_id=call_id,
                        index=index,
                    )
                except Exception as exc:
                    diagnostics.append(f"Failed to persist tool image: {type(exc).__name__}: {exc}")
        else:
            cached_path = _lookup_cached_artifact(owner, artifact_key) if artifact_key else ""
            if cached_path and os.path.isfile(cached_path):
                resolved_path = cached_path
                already_published = True
            elif artifact_dir is not None and isinstance(image.get("base64"), str) and image["base64"].strip():
                try:
                    resolved_path = _write_base64_image(
                        artifact_dir=artifact_dir,
                        base64_text=image["base64"],
                        mime_type=mime_type,
                        tool_name=tool_name,
                        call_id=call_id,
                        index=index,
                    )
                    if artifact_key:
                        _remember_cached_artifact(owner, artifact_key, resolved_path)
                except Exception as exc:
                    diagnostics.append(f"Failed to persist tool screenshot: {type(exc).__name__}: {exc}")

        updated = dict(image)
        if resolved_path:
            updated["path"] = resolved_path
            saved_paths[index] = resolved_path
            if not already_published:
                caption = _build_caption(tool_name, image, resolved_path)
                metadata: dict[str, Any] = {
                    "tool_name": str(tool_name or "").strip() or "tool",
                    "call_id": str(call_id or "").strip(),
                    "source_kind": source_kind,
                    "caption": caption,
                }
                if isinstance(image.get("width"), int) and isinstance(image.get("height"), int):
                    metadata["width"] = image["width"]
                    metadata["height"] = image["height"]
                tool_images.append(
                    build_resource_part(
                        uri=resolved_path,
                        kind="image",
                        mime=mime_type,
                        name=os.path.basename(resolved_path),
                        source="tool_image",
                        metadata=metadata,
                    )
                )
        updated_images.append(updated)

    cleaned_result = _inject_saved_paths(outcome.cleaned_result, saved_paths)
    return MaterializedToolImages(
        cleaned_result=cleaned_result,
        images=tuple(updated_images),
        tool_images=tuple(tool_images),
        diagnostics=tuple(diagnostics),
    )


def _artifact_dir(owner: object) -> str | None:
    if owner is None:
        return None
    memory_path = str(getattr(owner, "current_memory_path", "") or "").strip()
    if not memory_path:
        memory = getattr(owner, "memory", None)
        memory_path = str(getattr(memory, "current_memory_path", "") or "").strip()
    if memory_path:
        return os.path.join(os.path.dirname(os.path.abspath(memory_path)), "tool_images")
    node_dir = str(getattr(owner, "_agentpark_node_directory", "") or "").strip()
    if node_dir:
        return os.path.join(os.path.abspath(node_dir), "tool_images")
    return None


def _write_base64_image(
    *,
    artifact_dir: str,
    base64_text: str,
    mime_type: str,
    tool_name: str,
    call_id: str,
    index: int,
) -> str:
    raw_bytes = base64.b64decode(base64_text)
    os.makedirs(artifact_dir, exist_ok=True)
    ext = _EXT_BY_MIME.get(mime_type, ".png")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    safe_tool = _safe_component(tool_name, fallback="tool")
    safe_call = _safe_component(call_id, fallback="call")[:32]
    filename = f"{stamp}_{safe_tool}_{safe_call}_{index}{ext}"
    target = os.path.abspath(os.path.join(artifact_dir, filename))
    temp_path = f"{target}.{uuid.uuid4().hex}.tmp"
    try:
        with open(temp_path, "wb") as handle:
            handle.write(raw_bytes)
        os.replace(temp_path, target)
    except Exception:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass
        raise
    return target


def _inject_saved_paths(cleaned_result: Any, saved_paths: dict[int, str]) -> Any:
    if not saved_paths:
        return cleaned_result
    is_json_text = isinstance(cleaned_result, str)
    if is_json_text:
        try:
            data = json.loads(cleaned_result)
        except Exception:
            return cleaned_result
    elif isinstance(cleaned_result, dict):
        data = dict(cleaned_result)
    else:
        return cleaned_result

    if not isinstance(data, dict):
        return cleaned_result

    kind = data.get("kind")
    modified = False
    if kind == "computer_use_state" and isinstance(data.get("screenshots"), list):
        updated_shots = []
        for index, shot in enumerate(data["screenshots"]):
            if isinstance(shot, dict) and index in saved_paths:
                updated_shots.append({**shot, "image_path": saved_paths[index]})
                modified = True
            else:
                updated_shots.append(shot)
        if modified:
            data["screenshots"] = updated_shots
            if 0 in saved_paths and not data.get("image_path"):
                data["image_path"] = saved_paths[0]
    elif kind == "computer_use_roi" and isinstance(data.get("roi"), dict) and 0 in saved_paths:
        data["roi"] = {**data["roi"], "image_path": saved_paths[0]}
        data["image_path"] = saved_paths[0]
        modified = True
    elif isinstance(data.get("content"), list):
        updated_content = []
        img_index = 0
        for item in data["content"]:
            if isinstance(item, dict) and str(item.get("type") or "") == "image":
                if img_index in saved_paths:
                    updated_content.append({**item, "image_path": saved_paths[img_index]})
                    modified = True
                else:
                    updated_content.append(item)
                img_index += 1
            else:
                updated_content.append(item)
        if modified:
            data["content"] = updated_content

    if not modified:
        return cleaned_result
    return json.dumps(data, ensure_ascii=False) if is_json_text else data


def _build_caption(tool_name: str, image: dict[str, Any], resolved_path: str) -> str:
    tool = str(tool_name or "").strip() or "tool"
    explicit = str(image.get("caption") or "").strip()
    if explicit:
        return f"{tool} · {explicit}"
    filename = os.path.basename(resolved_path)
    return f"{tool} · {filename}" if filename else tool


def _owner_cache(owner: object) -> dict[str, str] | None:
    if owner is None:
        return None
    with _CACHE_LOCK:
        cache = getattr(owner, "_tool_image_artifact_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            try:
                setattr(owner, "_tool_image_artifact_cache", cache)
            except Exception:
                return None
        return cache


def _lookup_cached_artifact(owner: object, key: str) -> str:
    cache = _owner_cache(owner)
    if cache is None:
        return ""
    with _CACHE_LOCK:
        return str(cache.get(key) or "")


def _remember_cached_artifact(owner: object, key: str, path: str) -> None:
    cache = _owner_cache(owner)
    if cache is None:
        return
    with _CACHE_LOCK:
        cache[key] = path
        while len(cache) > _MAX_CACHE_ENTRIES:
            oldest = next(iter(cache))
            del cache[oldest]


def _safe_component(value: str, *, fallback: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in str(value or ""))
    return safe or fallback
