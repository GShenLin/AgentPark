"""ACP v1 multimodal content blocks, token usage, and execution plan normalization."""
from __future__ import annotations

import base64
import mimetypes
import os
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname
import uuid

from src.message_resources import build_resource_part, is_url
from src.runtime_context.provider_request_usage import sanitize_provider_usage
from .adapters.cli_session import string_field

MAX_INLINE_MEDIA_BYTES = 10 * 1024 * 1024
MAX_EMBEDDED_TEXT_BYTES = 256 * 1024
_TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".json", ".yaml", ".yml", ".toml", ".xml", ".csv",
    ".py", ".ts", ".tsx", ".js", ".jsx", ".vue", ".html", ".css", ".scss", ".sql",
    ".sh", ".ps1", ".bat", ".ini", ".cfg", ".conf", ".log", ".rs", ".go", ".java",
    ".c", ".cc", ".cpp", ".h", ".hpp", ".cs",
}
_EXT_BY_MIME = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/svg+xml": ".svg",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/mp4": ".m4a",
}


def _local_path_from_uri(uri: str) -> Path | None:
    raw = str(uri or "").strip()
    if not raw:
        return None
    if raw.startswith("file://"):
        parsed = urlparse(raw)
        path_text = url2pathname(parsed.path or "")
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            path_text = f"//{parsed.netloc}{path_text}"
        return Path(path_text) if path_text else None
    if is_url(raw):
        return None
    return Path(raw)


def _uri_for_resource(uri: str, local_path: Path | None) -> str:
    if local_path is not None:
        try:
            return local_path.resolve().as_uri()
        except ValueError:
            return str(local_path)
    return uri


def _guess_mime(resource: dict, local_path: Path | None, kind: str) -> str:
    raw = str(resource.get("mime") or "").split(";")[0].strip().lower()
    if raw:
        return raw
    if local_path is not None:
        guessed = mimetypes.guess_type(str(local_path))[0]
        if guessed:
            return guessed.lower()
    if kind == "image":
        return "image/png"
    if kind == "audio":
        return "audio/mpeg"
    return ""


def _is_text_file(path: Path, mime: str) -> bool:
    if mime.startswith("text/") or mime in {"application/json", "application/xml", "application/javascript"}:
        return True
    return path.suffix.lower() in _TEXT_EXTENSIONS


def _resource_to_prompt_block(resource: dict, prompt_capabilities: dict | None) -> dict | None:
    uri = str(resource.get("uri") or "").strip()
    if not uri:
        return None
    kind = str(resource.get("kind") or "file").strip().lower()
    name = str(resource.get("name") or "").strip()
    local_path = _local_path_from_uri(uri)
    mime = _guess_mime(resource, local_path, kind)
    resolved_uri = _uri_for_resource(uri, local_path)
    if not name and local_path is not None:
        name = local_path.name
    if not name:
        name = uri

    caps = prompt_capabilities if isinstance(prompt_capabilities, dict) else {}
    supports_image = True if prompt_capabilities is None else bool(caps.get("image"))
    supports_audio = True if prompt_capabilities is None else bool(caps.get("audio"))
    supports_embedded = bool(caps.get("embeddedContext"))

    if local_path is not None and local_path.is_file():
        try:
            size = local_path.stat().st_size
            if (kind == "image" or mime.startswith("image/")) and supports_image and size <= MAX_INLINE_MEDIA_BYTES:
                data = base64.b64encode(local_path.read_bytes()).decode("ascii")
                return {"type": "image", "mimeType": mime or "image/png", "data": data, "uri": resolved_uri}
            if (kind == "audio" or mime.startswith("audio/")) and supports_audio and size <= MAX_INLINE_MEDIA_BYTES:
                data = base64.b64encode(local_path.read_bytes()).decode("ascii")
                return {"type": "audio", "mimeType": mime or "audio/mpeg", "data": data, "uri": resolved_uri}
            if supports_embedded and _is_text_file(local_path, mime) and size <= MAX_EMBEDDED_TEXT_BYTES:
                body = local_path.read_text(encoding="utf-8")
                return {
                    "type": "resource",
                    "resource": {"uri": resolved_uri, "mimeType": mime or "text/plain", "text": body},
                }
        except (OSError, UnicodeDecodeError):
            pass

    block = {"type": "resource_link", "uri": resolved_uri, "name": name}
    if mime:
        block["mimeType"] = mime
    return block


def build_acp_prompt_blocks(
    text: str,
    envelope: dict | None = None,
    *,
    prompt_capabilities: dict | None = None,
) -> list[dict]:
    """Convert text and AgentPark message resource parts into ACP prompt content blocks."""
    blocks: list[dict] = []
    if text:
        blocks.append({"type": "text", "text": text})
    if isinstance(envelope, dict):
        parts = envelope.get("parts")
        if isinstance(parts, list):
            for part in parts:
                if not isinstance(part, dict) or part.get("type") != "resource":
                    continue
                resource = part.get("resource")
                if isinstance(resource, dict):
                    block = _resource_to_prompt_block(resource, prompt_capabilities)
                    if block is not None:
                        blocks.append(block)
    if not blocks:
        blocks.append({"type": "text", "text": text or ""})
    return blocks


def _save_artifact(data: bytes, mime: str, artifacts_dir: Path | None, preferred_name: str = "") -> tuple[str, str]:
    clean_mime = str(mime or "").split(";")[0].strip().lower()
    ext = Path(preferred_name).suffix if preferred_name else ""
    if not ext:
        ext = _EXT_BY_MIME.get(clean_mime) or mimetypes.guess_extension(clean_mime) or ".bin"
    name = preferred_name or f"{uuid.uuid4().hex}{ext}"
    if artifacts_dir is not None:
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        target = artifacts_dir / f"{uuid.uuid4().hex}-{Path(name).name}"
        target.write_bytes(data)
        return str(target.resolve()), Path(name).name
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{clean_mime or 'application/octet-stream'};base64,{encoded}", name


def acp_content_to_output(content: dict, *, artifacts_dir: Path | None = None) -> tuple[str, dict | None]:
    """Convert an ACP ContentBlock dict into (text_delta, resource_part_or_none)."""
    if not isinstance(content, dict):
        raise ValueError("ACP content block must be an object.")
    block_type = str(content.get("type") or "").strip()
    if block_type == "text":
        return string_field(content, "text"), None
    if block_type in {"image", "audio"}:
        mime = str(content.get("mimeType") or "").strip()
        if not mime:
            raise ValueError(f"ACP {block_type} block requires mimeType.")
        raw_data = content.get("data")
        if isinstance(raw_data, str) and raw_data:
            try:
                decoded = base64.b64decode(raw_data, validate=True)
            except ValueError as exc:
                raise ValueError(f"ACP {block_type} block contains invalid base64 data.") from exc
            uri, name = _save_artifact(decoded, mime, artifacts_dir)
        else:
            uri = str(content.get("uri") or "").strip()
            if not uri:
                raise ValueError(f"ACP {block_type} block requires data or uri.")
            name = Path(urlparse(uri).path or uri).name or block_type
        return "", build_resource_part(uri=uri, kind=block_type, mime=mime, name=name, source="acp")
    if block_type == "resource_link":
        uri = str(content.get("uri") or "").strip()
        if not uri:
            raise ValueError("ACP resource_link block requires uri.")
        name = str(content.get("name") or "").strip() or Path(urlparse(uri).path or uri).name or uri
        mime = str(content.get("mimeType") or "").strip()
        return "", build_resource_part(uri=uri, mime=mime, name=name, source="acp")
    if block_type == "resource":
        resource = content.get("resource")
        if not isinstance(resource, dict):
            raise ValueError("ACP resource block requires a resource object.")
        uri = str(resource.get("uri") or "").strip()
        mime = str(resource.get("mimeType") or "").strip()
        name = Path(urlparse(uri).path or uri).name if uri else ""
        blob = resource.get("blob")
        text = resource.get("text")
        if isinstance(blob, str) and blob:
            try:
                decoded = base64.b64decode(blob, validate=True)
            except ValueError as exc:
                raise ValueError("ACP embedded resource contains invalid base64 blob.") from exc
            saved_uri, saved_name = _save_artifact(decoded, mime, artifacts_dir, preferred_name=name)
            return "", build_resource_part(uri=saved_uri, mime=mime, name=saved_name, source="acp")
        if isinstance(text, str):
            if artifacts_dir is not None or not uri:
                saved_uri, saved_name = _save_artifact(
                    text.encode("utf-8"), mime or "text/plain", artifacts_dir, preferred_name=name or "resource.txt"
                )
                return "", build_resource_part(uri=saved_uri, kind="doc", mime=mime or "text/plain", name=saved_name, source="acp")
            return "", build_resource_part(uri=uri, kind="doc", mime=mime, name=name or uri, source="acp")
        if not uri:
            raise ValueError("ACP resource block requires text, blob, or uri.")
        return "", build_resource_part(uri=uri, mime=mime, name=name or uri, source="acp")
    raise ValueError(f"Unsupported ACP content block type: {block_type!r}")


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def normalize_acp_usage(payload: dict) -> dict:
    """Normalize ACP `usage_update` or `session/prompt` result usage/cost fields."""
    if not isinstance(payload, dict):
        return {}
    raw_usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    mapped: dict[str, int] = {}
    aliases = (
        ("input_tokens", ("input_tokens", "inputTokens", "promptTokens")),
        ("output_tokens", ("output_tokens", "outputTokens", "completionTokens")),
        ("total_tokens", ("total_tokens", "totalTokens")),
        ("cached_input_tokens", ("cached_input_tokens", "cachedReadTokens", "cachedTokens")),
        ("cache_write_input_tokens", ("cache_write_input_tokens", "cachedWriteTokens")),
        ("reasoning_output_tokens", ("reasoning_output_tokens", "thoughtTokens", "reasoningTokens")),
    )
    for target_key, keys in aliases:
        for source in (raw_usage, payload):
            for key in keys:
                val = _non_negative_int(source.get(key))
                if val is not None:
                    mapped[target_key] = val
                    break
            if target_key in mapped:
                break
    usage = sanitize_provider_usage(mapped)
    result: dict = {}
    if usage:
        result["usage"] = usage
    used = _non_negative_int(payload.get("used"))
    size = _non_negative_int(payload.get("size"))
    if used is not None:
        result["context_used"] = used
    if size is not None:
        result["context_size"] = size
    cost = payload.get("cost")
    if isinstance(cost, dict) and isinstance(cost.get("amount"), (int, float)) and not isinstance(cost.get("amount"), bool):
        currency = str(cost.get("currency") or "").strip()
        result["cost"] = {"amount": float(cost["amount"]), **({"currency": currency} if currency else {})}
    return result


def normalize_acp_plan(update: dict) -> list[dict]:
    """Validate and normalize an ACP v1 `plan` or v2 `plan_update` payload."""
    plan_obj = update.get("plan")
    if isinstance(plan_obj, dict):
        plan_type = str(plan_obj.get("type") or "").strip()
        if plan_type == "markdown":
            text = str(plan_obj.get("content") or "").strip()
            return [{"content": text, "status": "in_progress"}] if text else []
        entries = plan_obj.get("entries")
        if plan_type != "items" and not isinstance(entries, list):
            return []
    else:
        entries = update.get("entries")
    if not isinstance(entries, list):
        raise ValueError("ACP plan update requires an entries list.")
    normalized: list[dict] = []
    for item in entries:
        if not isinstance(item, dict):
            raise ValueError("ACP plan entry must be an object.")
        content = string_field({"type": "plan", **item}, "content")
        status = str(item.get("status") or "pending").strip() or "pending"
        if status not in {"pending", "in_progress", "completed"}:
            status = "pending"
        priority = str(item.get("priority") or "").strip()
        if priority not in {"high", "medium", "low"}:
            priority = ""
        normalized.append({
            "content": content,
            "status": status,
            **({"priority": priority} if priority else {}),
        })
    return normalized
