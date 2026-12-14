"""Validate ChatGPT export mappings without flattening branches or dropping fields."""
from __future__ import annotations

import json
from dataclasses import replace

from src.memory_contracts import encode
from .contracts import Conversation, MAX_IMPORT_BYTES, snapshot
from .attachment_refs import chatgpt_references
from .attachments import attach, inline_attachment


def _identifier(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


def parse_conversation(raw: object) -> Conversation:
    if not isinstance(raw, dict):
        raise ValueError("ChatGPT conversation must be an object")
    identity = _identifier(raw.get("id", raw.get("conversation_id")), "conversation id")
    if "id" in raw and "conversation_id" in raw and raw["id"] != raw["conversation_id"]:
        raise ValueError("Conflicting conversation identifiers")
    title = _identifier(raw.get("title"), "conversation title")
    mapping = raw.get("mapping")
    page_info = raw.get('page_info')
    if page_info is not None:
        if not isinstance(page_info, dict) or any(page_info.get(flag) is not False
                for flag in ('has_next_page', 'has_previous_page')):
            raise ValueError('Conversation response is paginated or has unverified coverage; assemble all pages first')
    if not isinstance(mapping, dict) or not mapping:
        raise ValueError("A complete ChatGPT mapping is required; summaries are not supported")
    current = raw.get("current_node")
    if current is not None and (not isinstance(current, str) or current not in mapping):
        raise ValueError("current_node is missing from the exported mapping")
    records, roots, leaves, non_text = [], [], 0, 0
    message_ids = set()
    for key, node in mapping.items():
        _identifier(key, "mapping key")
        if not isinstance(node, dict) or node.get("id") != key:
            raise ValueError(f"Invalid mapping node: {key}")
        parent, children = node.get("parent"), node.get("children")
        if not isinstance(children, list) or any(not isinstance(child, str) for child in children):
            raise ValueError(f"Invalid children at {key}")
        if len(children) != len(set(children)):
            raise ValueError(f"Duplicate children at {key}")
        if parent is None:
            roots.append(key)
        elif not isinstance(parent, str) or parent not in mapping:
            raise ValueError(f"Missing parent at {key}")
        if not children:
            leaves += 1
        for child in children:
            if child not in mapping or not isinstance(mapping[child], dict) or mapping[child].get("parent") != key:
                raise ValueError(f"Broken branch link: {key} -> {child}")
        if parent is not None:
            parent_node = mapping[parent]
            if not isinstance(parent_node, dict) or not isinstance(parent_node.get('children'), list) or key not in parent_node['children']:
                raise ValueError(f"Missing reciprocal parent link at {key}")
        if "message" not in node:
            raise ValueError(f"Missing message field at {key}")
        message = node["message"]
        if message is None:
            continue
        if not isinstance(message, dict):
            raise ValueError(f"Invalid message at {key}")
        message_id = _identifier(message.get("id"), "message id")
        if message_id in message_ids:
            raise ValueError(f"Duplicate message id: {message_id}")
        message_ids.add(message_id)
        author, content = message.get("author"), message.get("content")
        if not isinstance(author, dict) or not isinstance(content, dict):
            raise ValueError(f"Message author/content must be objects: {message_id}")
        role = _identifier(author.get("role"), "message role")
        # Unknown content types and metadata are preserved verbatim, never coerced to text.
        parts = content.get("parts")
        metadata = message.get("metadata")
        has_assets = isinstance(metadata, dict) and bool(metadata.get("attachments"))
        if content.get("content_type") != "text" or not isinstance(parts, list) or any(
                not isinstance(part, str) for part in parts) or has_assets:
            non_text += 1
        records.append({"mapping_id": key, "parent": parent, "children": children,
                        "message_id": message_id, "role": role, "message": message})
    if len(roots) != 1:
        raise ValueError("Exported mapping must have exactly one root")
    visited, pending = set(), [roots[0]]
    while pending:
        key = pending.pop()
        if key in visited:
            raise ValueError("Cycle in exported conversation")
        visited.add(key)
        pending.extend(mapping[key]["children"])
    if len(visited) != len(mapping):
        raise ValueError("Disconnected or cyclic branches in exported conversation")
    if not records:
        raise ValueError("Conversation has no messages")
    item = snapshot('chatgpt', identity, title, raw, records, branches=leaves,
                    non_text=non_text, scope='exported_mapping_all_branches')
    refs = chatgpt_references(raw)
    item = replace(item, attachment_refs=refs)
    if all(ref.reference.startswith('data:') for ref in refs):
        return attach(item, [inline_attachment(ref) for ref in refs])
    return item


def parse_batch(items: list[dict]) -> list[Conversation]:
    if not 1 <= len(items) <= 50:
        raise ValueError("Select 1..50 conversations per import")
    if len(encode(items).encode("utf-8")) > MAX_IMPORT_BYTES:
        raise ValueError("Selected conversations exceed 32 MiB; import fewer conversations without truncating them")
    result = [parse_conversation(item) for item in items]
    if len({item.source_id for item in result}) != len(result):
        raise ValueError("Duplicate conversation IDs in selected export")
    return result


def searchable_text(value: object) -> str:
    """Index every JSON string, including structured content, without losing source data."""
    output, pending = [], [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            output.append(item)
        elif isinstance(item, dict):
            pending.extend(reversed(list(item.values())))
        elif isinstance(item, list):
            pending.extend(reversed(item))
    return "\n".join(output)


def display_record(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False, indent=2)
