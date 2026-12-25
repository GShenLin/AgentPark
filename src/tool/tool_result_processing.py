from __future__ import annotations

from dataclasses import dataclass
import json
import os
from typing import Any


@dataclass(frozen=True)
class ToolResultProcessingOutcome:
    cleaned_result: Any
    images: tuple[dict[str, Any], ...] = ()
    diagnostics: tuple[str, ...] = ()


def process_tool_result_outcome(tool_result: Any) -> ToolResultProcessingOutcome:
    cleaned_result = tool_result
    image_data = None
    images = []
    diagnostics: list[str] = []

    try:
        result_data = tool_result
        if isinstance(result_data, str):
            try:
                result_data = json.loads(result_data)
            except json.JSONDecodeError:
                pass

        if isinstance(result_data, dict):
            if result_data.get('kind') == 'local_image':
                if (result_data.get('status') != 'success'
                        or not isinstance(result_data.get('base64_image'), str)
                        or not result_data['base64_image']
                        or result_data.get('mime_type') not in {'image/png', 'image/jpeg', 'image/webp'}
                        or result_data.get('detail') not in {'high', 'original'}):
                    raise ValueError('Invalid local_image tool result')
                image_path = str(result_data['image_path'])
                caption = os.path.basename(image_path)
                if isinstance(result_data.get('width'), int) and isinstance(result_data.get('height'), int):
                    caption = f"{caption} ({result_data['width']}x{result_data['height']})" if caption else f"{result_data['width']}x{result_data['height']}"
                image_data = {
                    'base64': result_data['base64_image'], 'path': image_path,
                    'mime_type': result_data['mime_type'], 'detail': result_data['detail'],
                    'placement': 'tool_output', 'source_kind': 'local_image',
                    'caption': caption,
                    **({'width': result_data['width']} if isinstance(result_data.get('width'), int) else {}),
                    **({'height': result_data['height']} if isinstance(result_data.get('height'), int) else {}),
                }
                cleaned_result = json.dumps(
                    {key: value for key, value in result_data.items() if key != 'base64_image'},
                    ensure_ascii=False,
                )
            elif result_data.get('kind') == 'computer_use_state':
                screenshots = result_data['screenshots']
                if not isinstance(screenshots, list) or len(screenshots) > 4:
                    raise ValueError('Computer Use screenshots must be a list of at most 4 images')
                sanitized = []
                for screenshot in screenshots:
                    encoded = screenshot['base64_image']
                    if not isinstance(encoded, str) or not encoded:
                        raise ValueError('Computer Use screenshot must contain base64 image text')
                    historical = result_data.get('read_only') is True or screenshot.get('historical') is True
                    window_info = screenshot.get('window') if isinstance(screenshot.get('window'), dict) else {}
                    window_title = str(window_info.get('title') or '').strip()
                    if len(window_title) > 60:
                        window_title = window_title[:57] + '...'
                    dims = f"{screenshot['width']}x{screenshot['height']}" if screenshot.get('width') and screenshot.get('height') else ''
                    caption_parts = [part for part in (window_title, f"({dims})" if dims else '') if part]
                    shot_id = str(screenshot.get('id') or screenshot.get('screenshotId') or '').strip()
                    artifact_key = (
                        f"cu_state:{shot_id}" if shot_id
                        else f"cu_hist:{window_info.get('id', '')}:{screenshot.get('seq', '')}:{screenshot.get('at_ms', '')}"
                    )
                    images.append({'base64': encoded, 'path': '', 'mime_type': screenshot['mime_type'],
                                   'source_kind': 'computer_use_state',
                                   'artifact_key': artifact_key,
                                   'caption': ' '.join(caption_parts),
                                   **({'width': screenshot['width']} if isinstance(screenshot.get('width'), int) else {}),
                                   **({'height': screenshot['height']} if isinstance(screenshot.get('height'), int) else {}),
                                   'desktop_frame': 'sample' if historical and not result_data.get('actor_status') else 'state',
                                   'label': f"Screenshot {screenshot['image_order']}: window {screenshot['window']['id']}, screenshotId={screenshot['id']}. Coordinates are relative to this image."})
                    if screenshot.get('width') and screenshot.get('height'):
                        images[-1]['label'] += f" image_pixels={screenshot['width']}x{screenshot['height']}."
                    if historical:
                        images[-1]['label'] = (f"Historical sample {screenshot['seq']} at +{screenshot['at_ms']} ms, "
                                               f"window {screenshot['window']['id']}. Not valid for input.")
                    if 'controls' in screenshot:
                        when = 'at action end' if 'player_available' in screenshot['controls'] and not screenshot.get('historical') else 'at capture start'
                        if 'probe_age_ms' in screenshot['controls']:
                            when = 'from the latest verified control sample (search crop)'
                        images[-1]['label'] += f' Input {when} (not proof of response): ' + json.dumps(
                            screenshot['controls'], separators=(',', ':'))
                    if 'action_overlay' in screenshot:
                        images[-1]['label'] += (
                            ' X overlays mark dispatched pointer positions, NOT verified hits. '
                            'Drag: cyan=start, orange=end. Ruler ticks=10 original image pixels. '
                            'Compare the X with the intended target; account for content movement. '
                            'Overlay coordinates are local to THIS image; see action_overlay metadata.')
                    sanitized.append({**screenshot, 'base64_image': '<base64_image_data_truncated>'})
                cleaned_result = json.dumps({**result_data, 'screenshots': sanitized}, ensure_ascii=False)
            elif result_data.get('kind') == 'computer_use_roi':
                roi = result_data.get('roi')
                if not isinstance(roi, dict) or not isinstance(roi.get('base64_image'), str) or not roi['base64_image']:
                    raise ValueError('Computer Use ROI must contain base64 image text')
                obs_id = str(result_data.get('observation_id') or '').strip()
                images.append({
                    'base64': roi['base64_image'],
                    'desktop_frame': 'roi',
                    'source_kind': 'computer_use_roi',
                    'artifact_key': f"cu_roi:{obs_id}:{roi.get('origin_x')}:{roi.get('origin_y')}:{roi.get('width')}:{roi.get('height')}",
                    'caption': f"({roi['origin_x']},{roi['origin_y']}) {roi['width']}x{roi['height']}",
                    **({'width': roi['width']} if isinstance(roi.get('width'), int) else {}),
                    **({'height': roi['height']} if isinstance(roi.get('height'), int) else {}),
                    'path': '',
                    'mime_type': roi['mime_type'],
                    'label': (
                        f"1:1 native ROI crop for window {result_data['window']['id']} "
                        f"at ({roi['origin_x']},{roi['origin_y']}) {roi['width']}x{roi['height']}. "
                        "Grid labels are exact window_pixels; pass coordinate_space='window_pixels'."
                    ),
                })
                cleaned_result = json.dumps(
                    {**result_data, 'roi': {**roi, 'base64_image': '<base64_image_data_truncated>'}},
                    ensure_ascii=False,
                )
            elif _has_mcp_inline_image(result_data):
                sanitized_content, mcp_images = _extract_mcp_inline_images(result_data)
                images.extend(mcp_images)
                cleaned_result = json.dumps(
                    {**result_data, 'content': sanitized_content},
                    ensure_ascii=False,
                )
            elif "base64_image" in result_data:
                original_base64 = result_data["base64_image"]
                mime_type = str(result_data.get("mime_type") or "image/png").strip() or "image/png"
                image_path = str(result_data.get("image_path") or result_data.get("path") or "").strip()

                image_data = {
                    "base64": original_base64,
                    "path": image_path,
                    "mime_type": mime_type,
                }

                log_data = result_data.copy()
                del log_data["base64_image"]
                log_data["base64_image"] = "<base64_image_data_truncated>"
                cleaned_result = json.dumps(log_data, ensure_ascii=False)
            elif result_data.get("action") == "inspect_image" and result_data.get("image_path"):
                image_data = {
                    "base64": None,
                    "path": result_data["image_path"],
                    "mime_type": str(result_data.get("mime_type") or "image/png").strip() or "image/png",
                }
            elif result_data.get("final_image_path"):
                final_image_path = str(result_data.get("final_image_path") or "").strip()
                if final_image_path and os.path.isfile(final_image_path):
                    image_data = {
                        "base64": None,
                        "path": final_image_path,
                        "mime_type": str(result_data.get("mime_type") or "image/png").strip() or "image/png",
                    }
                elif final_image_path:
                    diagnostics.append(f"final_image_path does not exist: {final_image_path}")
    except Exception as e:
        if isinstance(result_data, dict) and result_data.get('kind') == 'local_image':
            raise ValueError(f'Invalid local image result: {e}') from e
        if isinstance(result_data, dict) and result_data.get('kind') in {'computer_use_state', 'computer_use_roi'}:
            raise ValueError(f'Invalid Computer Use image result: {e}') from e
        diagnostics.append(f"Error processing tool result: {type(e).__name__}: {e}")

    return ToolResultProcessingOutcome(
        cleaned_result=cleaned_result,
        images=tuple(images) if images else ((image_data,) if image_data else ()),
        diagnostics=tuple(diagnostics),
    )


def process_tool_result(tool_result: Any) -> tuple[Any, tuple[dict[str, Any], ...]]:
    outcome = process_tool_result_outcome(tool_result)
    return outcome.cleaned_result, outcome.images


def _is_mcp_image_block(item: Any) -> bool:
    return (
        isinstance(item, dict)
        and str(item.get("type") or "") == "image"
        and isinstance(item.get("data"), str)
        and bool(item["data"].strip())
    )


def _has_mcp_inline_image(result_data: dict[str, Any]) -> bool:
    content = result_data.get("content")
    return isinstance(content, list) and any(_is_mcp_image_block(item) for item in content)


def _parse_mcp_text_metadata(content: list[Any]) -> dict[str, Any]:
    for item in content:
        if isinstance(item, dict) and str(item.get("type") or "") == "text":
            raw_text = str(item.get("text") or "").strip()
            if raw_text.startswith("{"):
                try:
                    parsed = json.loads(raw_text)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    pass
    return {}


def _extract_mcp_inline_images(result_data: dict[str, Any]) -> tuple[list[Any], list[dict[str, Any]]]:
    content = result_data["content"]
    meta = _parse_mcp_text_metadata(content)
    raw_window = meta.get("window")
    window_title = (
        str(raw_window.get("title") or "").strip()
        if isinstance(raw_window, dict)
        else (str(raw_window).strip() if isinstance(raw_window, str) else "")
    )
    if len(window_title) > 60:
        window_title = window_title[:57] + "..."
    width = meta.get("width") if isinstance(meta.get("width"), int) else None
    height = meta.get("height") if isinstance(meta.get("height"), int) else None
    is_desktop_frame = bool(
        meta.get("observation_id")
        or raw_window is not None
        or (meta.get("session_id") and meta.get("seq") is not None)
    )

    sanitized_content: list[Any] = []
    extracted: list[dict[str, Any]] = []
    for item in content:
        if not _is_mcp_image_block(item):
            sanitized_content.append(item)
            continue
        encoded = item["data"].strip()
        raw_mime = str(item.get("mimeType") or item.get("mime_type") or "image/png")
        mime_type = raw_mime.split(";")[0].strip().lower() or "image/png"
        idx = len(extracted)
        dims = f"{width}x{height}" if (idx == 0 and width and height) else ""
        caption_parts = [part for part in (window_title if idx == 0 else "", f"({dims})" if dims else "") if part]
        caption = " ".join(caption_parts)
        label = (
            f"MCP screenshot {idx + 1}" + (f" ({caption})" if caption else "")
            if is_desktop_frame
            else (f"MCP image {idx + 1}" + (f" ({caption})" if caption else ""))
        )
        image_entry: dict[str, Any] = {
            "base64": encoded,
            "path": "",
            "mime_type": mime_type,
            "source_kind": "mcp_image",
            "caption": caption,
            "label": label,
        }
        if idx == 0 and width and height:
            image_entry["width"] = width
            image_entry["height"] = height
        if is_desktop_frame:
            image_entry["desktop_frame"] = "state"
        sanitized_content.append({**item, "data": "<base64_image_data_truncated>"})
        extracted.append(image_entry)
    return sanitized_content, extracted


@dataclass(frozen=True)
class ResizeBase64ImageResult:
    value: str
    diagnostics: tuple[str, ...] = ()
    mime_type: str = ""


def _normalize_pil_image(img, *, target_jpeg: bool):
    from PIL import Image

    mode = str(getattr(img, "mode", "") or "")
    # 16-bit grayscale images clip to pure white on naive .convert("RGB"); scale down to 8-bit first.
    if mode.startswith("I;16") or mode == "I":
        img = img.point(lambda v: v * (1.0 / 256.0)).convert("L")
        mode = "L"
    if mode in {"P", "PA"}:
        img = img.convert("RGBA")
        mode = "RGBA"
    if target_jpeg:
        if mode in {"RGBA", "LA"}:
            canvas = Image.new("RGB", img.size, (255, 255, 255))
            alpha = img.getchannel("A")
            canvas.paste(img.convert("RGB"), mask=alpha)
            return canvas
        if mode != "RGB":
            return img.convert("RGB")
        return img
    if mode not in {"RGB", "RGBA", "L"}:
        return img.convert("RGBA" if "A" in mode else "RGB")
    return img


def resize_base64_image_result(
    base64_string: str,
    max_size: tuple[int, int] = (1024, 1024),
    *,
    jpeg_quality: int = 85,
) -> ResizeBase64ImageResult:
    try:
        import base64
        import io

        from PIL import Image

        img_data = base64.b64decode(base64_string)
        img = Image.open(io.BytesIO(img_data))
        src_format = str(getattr(img, "format", "") or "").upper()
        src_mode = str(getattr(img, "mode", "") or "")
        needs_resize = img.width > max_size[0] or img.height > max_size[1]
        needs_sanitize = (
            src_mode in {"P", "PA", "I", "CMYK", "YCbCr"}
            or src_mode.startswith("I;16")
            or src_format in {"MPO", "BMP", "GIF", "TIFF", "ICO"}
        )

        if not needs_resize and not needs_sanitize:
            mime = "image/jpeg" if src_format == "JPEG" else ("image/webp" if src_format == "WEBP" else "image/png")
            return ResizeBase64ImageResult(base64_string, mime_type=mime)

        if needs_resize:
            img.thumbnail(max_size, Image.Resampling.LANCZOS)

        # Prefer JPEG when downsizing large frames or sanitizing MPO camera JPEGs (3-8x smaller than PNG).
        use_jpeg = needs_resize or src_format in {"JPEG", "MPO"}
        normalized = _normalize_pil_image(img, target_jpeg=use_jpeg)
        buffer = io.BytesIO()
        if use_jpeg:
            normalized.save(buffer, format="JPEG", quality=max(50, min(95, int(jpeg_quality))), optimize=True)
            mime = "image/jpeg"
        else:
            normalized.save(buffer, format="PNG", optimize=True)
            mime = "image/png"
        return ResizeBase64ImageResult(
            base64.b64encode(buffer.getvalue()).decode("ascii"),
            mime_type=mime,
        )
    except ImportError:
        return ResizeBase64ImageResult(base64_string, ("Pillow is not installed; image resize skipped.",))
    except Exception as e:
        return ResizeBase64ImageResult(
            base64_string,
            (f"Failed to resize base64 image: {type(e).__name__}: {e}",),
        )


def resize_base64_image(base64_string: str, max_size: tuple[int, int] = (1024, 1024)) -> str:
    return resize_base64_image_result(base64_string, max_size=max_size).value
