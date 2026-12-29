"""Lightweight conversation projection and explicit, per-turn detail reads.

File indexes retain record locations and dialogue bodies, never tool/metadata
payloads. They are keyed by the file identity so append, rotation, deletion and
restore invalidate them. Callers hold the normal node-memory transaction lock.
"""
from __future__ import annotations

import hashlib
import json
import os
from collections import OrderedDict
from dataclasses import dataclass, replace
from threading import Lock

from src.native import jsonl as _native_jsonl

from .node_memory_paths import active_paths, iter_archive_date_dirs, node_memory_dir
from .node_memory_records import parse_record_line
from .node_conversation_usage import with_conversation_token_usage
from .secure_fs import open_private_file
from .session_tree import filter_locations_for_active_branch


USER_ROLES = {"user", "human"}
FINAL_ROLES = {"assistant", "agent", "system"}
DIALOGUE_ROLES = FINAL_ROLES | {"assistant_progress"}
ASSISTANT_ROLES = {"assistant", "agent", "assistant_progress"}
BODY_ROLES = USER_ROLES | DIALOGUE_ROLES | {"voice"}


@dataclass(frozen=True)
class RecordLocation:
    path: str
    offset: int
    length: int
    role: str
    record_id: str
    digest: str
    tool_count: int
    body: dict | None
    legacy_tool_reply: tuple[str, bytes] | None


def _legacy_tool_reply(record: dict) -> tuple[str, bytes] | None:
    """Fingerprint the old JSON body only when its final metadata copy survives."""
    if record["role"] != "metadata":
        return None
    for part in record["parts"]:
        data = part.get("data")
        if not isinstance(data, dict) or data.get("kind") != "response_metadata" or data.get("scope") != "final_assistant":
            continue
        target = data.get("target")
        if not isinstance(target, dict) or target.get("type") != "message":
            continue
        message_id = target.get("message_id")
        metadata = data.get("response_metadata")
        if isinstance(message_id, str) and message_id and isinstance(metadata, dict) and metadata.get("runtime_tool_calls"):
            old_body = json.dumps({"response": "", "response_metadata": metadata}, ensure_ascii=False)
            return message_id, hashlib.sha256(old_body.encode("utf-8")).digest()
    return None


@dataclass(frozen=True)
class _CachedFileIndex:
    size: int
    mtime_ns: int
    ctime_ns: int
    line_count: int
    head: bytes
    tail: bytes
    records: tuple[RecordLocation, ...]


class _IncrementalFileIndex:
    def __init__(self, maxsize: int = 128) -> None:
        self._maxsize = maxsize
        self._entries: OrderedDict[str, _CachedFileIndex] = OrderedDict()
        self._lock = Lock()

    def cache_clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __call__(self, path: str, size: int, mtime_ns: int, ctime_ns: int) -> tuple[RecordLocation, ...]:
        key = os.path.normcase(os.path.abspath(path))
        with self._lock:
            prev = self._entries.get(key)
            if prev is not None and prev.size == size and prev.mtime_ns == mtime_ns and prev.ctime_ns == ctime_ns:
                self._entries.move_to_end(key)
                return prev.records

        if _native_jsonl.is_available():
            entry = self._scan_native(path, size, mtime_ns, ctime_ns, prev)
        else:
            entry = self._scan_python(path, size, mtime_ns, ctime_ns)

        with self._lock:
            self._entries[key] = entry
            self._entries.move_to_end(key)
            if len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)
        return entry.records

    def _scan_native(
        self, path: str, size: int, mtime_ns: int, ctime_ns: int, prev: _CachedFileIndex | None,
    ) -> _CachedFileIndex:
        can_append = prev is not None and prev.ctime_ns == ctime_ns and size > prev.size
        incremental, _, line_count, head, tail, raw_rows = _native_jsonl.index_messages_jsonl_incremental(
            path,
            size,
            prev.size if can_append else 0,
            prev.line_count if can_append else 0,
            prev.head if can_append else None,
            prev.tail if can_append else None,
        )
        new_records: list[RecordLocation] = []
        for offset, length, role, record_id, digest, tool_count, dialogue_json, legacy_json, needs_python_id in raw_rows:
            body: dict | None = None
            legacy: tuple[str, bytes] | None = None
            if dialogue_json is not None:
                parsed = parse_record_line(dialogue_json, line_number=0)
                if parsed is None:
                    continue
                role = parsed["role"]
                record_id = parsed["id"]
                body = parsed if role in BODY_ROLES else None
                if legacy_json is not None:
                    legacy = _legacy_tool_reply(parsed)
            elif legacy_json is not None:
                parsed = parse_record_line(legacy_json, line_number=0)
                if parsed is not None:
                    legacy = _legacy_tool_reply(parsed)
            new_records.append(
                RecordLocation(path, offset, length, role, record_id, digest, tool_count, body, legacy)
            )
        combined = (prev.records + tuple(new_records)) if (incremental and prev is not None) else tuple(new_records)
        return _CachedFileIndex(size, mtime_ns, ctime_ns, line_count, bytes(head), bytes(tail), combined)

    def _scan_python(self, path: str, size: int, mtime_ns: int, ctime_ns: int) -> _CachedFileIndex:
        records = []
        line_number = 0
        with open_private_file(path, "rb") as handle:
            while handle.tell() < size:
                offset = handle.tell()
                raw = handle.readline(size - offset)
                line_number += 1
                record = parse_record_line(raw.decode("utf-8"), line_number=line_number)
                if record is None:
                    continue
                role = record["role"]
                records.append(RecordLocation(
                    path, offset, len(raw), role, record["id"], hashlib.sha256(raw).hexdigest(),
                    sum(1 for part in record["parts"] if part.get("type") == "tool_call"),
                    record if role in BODY_ROLES else None,
                    _legacy_tool_reply(record),
                ))
        return _CachedFileIndex(size, mtime_ns, ctime_ns, line_number, b"", b"", tuple(records))


_file_index = _IncrementalFileIndex(maxsize=128)


def _locations(memory_path: str, messages_path: str) -> list[RecordLocation]:
    node_dir = node_memory_dir(memory_path, messages_path)
    paths = [os.path.join(directory, "messages.jsonl")
             for directory in iter_archive_date_dirs(node_dir, reverse=False)]
    paths.append(active_paths(node_dir)["messages_path"])
    result = []
    inputs: dict[str, dict] = {}
    for path in paths:
        try:
            stat = os.stat(path)
        except FileNotFoundError:
            continue
        for item in _file_index(path, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns):
            # Older restart checkpoints appended the same input again after tool
            # progress. Keep its first position and all subsequent turn details.
            if item.role in USER_ROLES and item.body is not None:
                if inputs.get(item.record_id) == item.body:
                    continue
                inputs[item.record_id] = item.body
            result.append(item)
    # The assistant and its sidecar can lie on opposite sides of archive rotation.
    copies = dict(item.legacy_tool_reply for item in result if item.legacy_tool_reply is not None)
    for i, item in enumerate(result):
        if item.role != "assistant" or item.record_id not in copies or item.body is None:
            continue
        parts = item.body["parts"]
        if not parts or parts[0].get("type") != "text":
            continue
        text = parts[0]["text"]
        if hashlib.sha256(text.encode("utf-8")).digest() == copies[item.record_id]:
            body = {**item.body, "parts": [{**parts[0], "text": ""}, *parts[1:]]}
            result[i] = replace(item, body=body)
    return filter_locations_for_active_branch(node_dir, result)


def _read_records(locations: list[RecordLocation]) -> list[dict]:
    result = []
    # A turn can span archive files. Open only files containing this turn.
    handles = {}
    try:
        for location in locations:
            if location.body is not None:
                result.append(location.body)
                continue
            if location.path not in handles:
                handles[location.path] = open_private_file(location.path, "rb")
            handle = handles[location.path]
            handle.seek(location.offset)
            record = parse_record_line(handle.read(location.length).decode("utf-8"), line_number=0)
            if record is None:
                raise ValueError(f"Indexed memory record is empty: {location.path}:{location.offset}")
            result.append(record)
    finally:
        for handle in handles.values():
            handle.close()
    return result


def _progress_segments(turn: list[RecordLocation]) -> list[dict]:
    """Seal processing at each persisted assistant, retaining an empty live tail.

    The preceding assistant ID is a stable segment anchor across appends and
    detail loads. Metadata has its own disclosure and is not a processing item.
    """
    segments = []
    segment = {"after_message_id": None, "item_count": 0, "tool_count": 0}
    for item in turn[1:]:
        if item.role in ASSISTANT_ROLES:
            segments.append(segment)
            segment = {"after_message_id": item.record_id, "item_count": 0, "tool_count": 0}
        elif item.role not in DIALOGUE_ROLES and item.role != "metadata":
            segment["item_count"] += 1
            segment["tool_count"] += item.tool_count
    segments.append(segment)
    return segments


def read_conversation(
    memory_path: str, messages_path: str, *, running: bool, turn_id: str = "",
) -> list[dict]:
    locations = _locations(memory_path, messages_path)
    turns: list[list[RecordLocation]] = []
    preamble = []
    voice_records = []
    for location in locations:
        if location.role == "voice":
            voice_records.append(location.body)
        elif location.role in USER_ROLES:
            turns.append([location])
        elif turns:
            turns[-1].append(location)
        elif location.body is not None:
            preamble.append(location.body)

    if turn_id:
        for turn in turns:
            if turn[0].record_id == turn_id:
                return with_conversation_token_usage(_read_records(turn), node_memory_dir(memory_path, messages_path))
        raise KeyError(turn_id)

    output = list(preamble)
    for index, turn in enumerate(turns):
        progress = [item for item in turn[1:] if item.role not in DIALOGUE_ROLES]
        active = running and index == len(turns) - 1
        # All turns use the same lazy detail contract, including the active turn.
        visible = [turn[0], *(item for item in turn[1:] if item.role in DIALOGUE_ROLES)]
        messages = _read_records(visible)
        summary = {
            "turn_id": turn[0].record_id,
            "revision": hashlib.sha256("".join(item.digest for item in turn).encode("ascii")).hexdigest(),
            "running": active,
            "item_count": len(progress),
            "tool_count": sum(item.tool_count for item in progress),
            "has_metadata": any(item.role == "metadata" for item in turn),
            "progress_segments": _progress_segments(turn),
        }
        messages[0] = {**messages[0], "turn_summary": summary}
        output.extend(messages)
    # Voice calls are standalone history entries, never a task's final response
    # or hidden execution detail. Preserve their original chronological position.
    output.extend(voice_records)
    positions = {location.record_id: index for index, location in enumerate(locations)}
    return with_conversation_token_usage(
        sorted(output, key=lambda record: positions[record["id"]]), node_memory_dir(memory_path, messages_path),
    )
