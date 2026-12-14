"""Preserve native inter-agent messages across the Responses-to-Chat boundary."""
from __future__ import annotations

import json

from .contracts import CanonicalMessage, CodexProtocolError


def agent_message_to_canonical(item: dict) -> CanonicalMessage:
    route = {}
    for key in ("author", "recipient"):
        value = item.get(key)
        if not isinstance(value, str) or not value:
            raise CodexProtocolError(f"Responses agent_message requires a nonempty {key}.")
        route[key] = value
    content = item.get("content")
    if not isinstance(content, list) or not content:
        raise CodexProtocolError("Responses agent_message requires content blocks.")
    texts = []
    for block in content:
        if not isinstance(block, dict):
            raise CodexProtocolError("Responses agent_message content must contain objects.")
        kind = block.get("type")
        # Native collaboration marks model-supplied argument strings as protected
        # content. Chat providers return those strings directly; preserve their
        # exact bytes here, without attempting to decode or decrypt them.
        field = {"input_text": "text", "encrypted_content": "encrypted_content"}.get(kind)
        if field is None or not isinstance(block.get(field), str):
            raise CodexProtocolError(f"Unsupported Responses agent_message block: {kind}")
        texts.append(block[field])
    return CanonicalMessage(role="user", content=(
        "[Inter-agent message " + json.dumps(route, ensure_ascii=False) + "]\n" + "".join(texts)))
