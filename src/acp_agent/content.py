"""ACP content admission and projection into the native Agent message contract."""
from __future__ import annotations

import base64
from pathlib import Path

from src.harness.acp_content import acp_content_to_output
from src.message_protocol import build_text_part, normalize_envelope


def _required_string(obj: dict, key: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"ACP content requires a non-empty {key}.")
    return value


def _validate_data(data: str) -> None:
    try:
        base64.b64decode(data, validate=True)
    except ValueError as exc:
        raise ValueError("Invalid base64 in ACP content.") from exc


def validate_prompt(prompt: list[dict]) -> None:
    if not isinstance(prompt, list) or not prompt:
        raise ValueError("ACP prompt requires a non-empty list of content blocks.")
    for block in prompt:
        if not isinstance(block, dict):
            raise ValueError("ACP content must be an object.")
        kind = block.get("type")
        if kind == "text":
            if not isinstance(block.get("text"), str):
                raise ValueError("ACP text content requires string text.")
        elif kind in ("image", "audio"):
            mime = _required_string(block, "mimeType")
            if not mime.lower().startswith(f"{kind}/"):
                raise ValueError(f"Expected {kind} MIME type.")
            _validate_data(_required_string(block, "data"))
        elif kind == "resource_link":
            _required_string(block, "uri")
            _required_string(block, "name")
        elif kind == "resource":
            resource = block.get("resource")
            if not isinstance(resource, dict):
                raise ValueError("ACP embedded resource requires an object.")
            _required_string(resource, "uri")
            if ("text" in resource) == ("blob" in resource):
                raise ValueError("ACP resource requires exactly one of text and blob.")
            if "blob" in resource:
                _validate_data(_required_string(resource, "blob"))
            elif not isinstance(resource["text"], str):
                raise ValueError("ACP embedded text must be a string.")
        else:
            raise ValueError(f"Unsupported ACP content block: {kind!r}")


def user_message(prompt: list[dict], directory: Path) -> dict:
    parts = []
    for block in prompt:
        kind = block["type"]
        if kind == "text":
            parts.append(build_text_part(block["text"]))
        elif kind == "resource_link":
            # A link is a reference, never permission to read or upload a file.
            parts.append(build_text_part(f'[{block["name"]}] {block["uri"]}'))
        elif kind == "resource" and "text" in block["resource"]:
            resource = block["resource"]
            parts.append(build_text_part(f'[{resource["uri"]}]\n{resource["text"]}'))
        else:
            _, part = acp_content_to_output(block, artifacts_dir=directory / "attachments")
            if part is None:
                raise ValueError(f"Missing ACP attachment: {kind}.")
            parts.append(part)
    return normalize_envelope({"role": "user", "parts": parts})
