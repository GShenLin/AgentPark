"""Write-through, stat-validated session index cache for node_session_store."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import json
import os
import re
import threading
import time

HEX32_RE = re.compile(r"^[a-f0-9]{32}$")
DEFAULT_SESSION_ID = "default"
UNTITLED_SESSION = "新会话"
MAX_CACHED_NODES = 256
REVALIDATE_INTERVAL_SECONDS = 5.0


@dataclass
class _NodeSessionCacheEntry:
    node_dir: str
    sessions_dir: str
    sessions_dir_stamp: tuple[int, int] | None
    default_stamp: tuple[int, int, int] | None
    order_stamp: tuple[int, int, int] | None
    default_doc: dict
    additional_by_id: dict[str, dict]
    file_stamps: dict[str, tuple[int, int, int]]
    order: tuple[str, ...] | None
    additional_sorted: tuple[dict, ...]
    listed_rows: tuple[dict, ...]
    unread_session_ids: frozenset[str]
    validated_at: float


_LOCK = threading.Lock()
_CACHE: OrderedDict[str, _NodeSessionCacheEntry] = OrderedDict()


def _node_dir_key(config_path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.dirname(os.path.abspath(config_path))))


def _dir_stamp(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (int(st.st_mtime_ns), int(st.st_ctime_ns))


def _file_stamp(path: str) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (int(st.st_size), int(st.st_mtime_ns), int(st.st_ctime_ns))


def _clone_session(doc: dict) -> dict:
    copied = dict(doc)
    cursor = doc.get("completion_cursor")
    if isinstance(cursor, dict):
        copied["completion_cursor"] = dict(cursor)
    return copied


def _default_document_fallback() -> dict:
    return {
        "id": DEFAULT_SESSION_ID,
        "title": UNTITLED_SESSION,
        "created_at": "",
        "archived": False,
        "title_source": "pending",
    }


def _read_json_file(path: str) -> object:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _read_session_file(path: str, session_id: str) -> dict:
    document = _read_json_file(path)
    if not isinstance(document, dict) or document.get("id") != session_id:
        raise ValueError("session metadata does not match its directory")
    return document


def _read_default_doc(sessions_dir: str) -> tuple[dict, tuple[int, int, int] | None]:
    default_path = os.path.join(sessions_dir, "default.json")
    stamp = _file_stamp(default_path)
    if stamp is None:
        return _default_document_fallback(), None
    try:
        return _read_session_file(default_path, DEFAULT_SESSION_ID), stamp
    except FileNotFoundError:
        return _default_document_fallback(), None


def _read_order(sessions_dir: str) -> tuple[tuple[str, ...] | None, tuple[int, int, int] | None]:
    order_path = os.path.join(sessions_dir, "order.json")
    stamp = _file_stamp(order_path)
    if stamp is None:
        return None, None
    try:
        raw = _read_json_file(order_path)
    except FileNotFoundError:
        return None, None
    if not isinstance(raw, list) or not all(isinstance(key, str) for key in raw):
        raise ValueError("invalid session display order")
    return tuple(raw), stamp


def _rebuild_projections(entry: _NodeSessionCacheEntry) -> None:
    additional = sorted(
        entry.additional_by_id.values(),
        key=lambda item: (item["created_at"], item["id"]),
        reverse=True,
    )
    entry.additional_sorted = tuple(additional)
    rows = [row for row in additional if "group_chat_id" not in row]
    if not entry.default_doc.get("deleted"):
        rows.insert(0, entry.default_doc)
    if entry.order is not None:
        rank = {key: index for index, key in enumerate(entry.order)}
        rows.sort(key=lambda row: rank.get(row["id"], -1))
    entry.listed_rows = tuple(rows)
    entry.unread_session_ids = frozenset(
        row["id"]
        for row in rows
        if row.get("completion_id") and row.get("completion_id") != row.get("read_completion_id")
    )


def _load_or_refresh_entry(node_dir: str, existing: _NodeSessionCacheEntry | None) -> _NodeSessionCacheEntry:
    sessions_dir = os.path.join(node_dir, "sessions")
    sessions_dir_stamp = _dir_stamp(sessions_dir)
    default_doc, default_stamp = _read_default_doc(sessions_dir)
    order, order_stamp = _read_order(sessions_dir)

    prev_docs = existing.additional_by_id if existing is not None else {}
    prev_stamps = existing.file_stamps if existing is not None else {}
    additional_by_id: dict[str, dict] = {}
    file_stamps: dict[str, tuple[int, int, int]] = {}

    if sessions_dir_stamp is not None:
        try:
            with os.scandir(sessions_dir) as it:
                for dir_entry in it:
                    sid = dir_entry.name
                    if not HEX32_RE.fullmatch(sid):
                        continue
                    if not dir_entry.is_dir(follow_symlinks=False):
                        continue
                    json_path = os.path.join(dir_entry.path, "session.json")
                    stamp = _file_stamp(json_path)
                    if stamp is None:
                        continue
                    prev_stamp = prev_stamps.get(sid)
                    if prev_stamp == stamp and sid in prev_docs:
                        file_stamps[sid] = stamp
                        additional_by_id[sid] = prev_docs[sid]
                        continue
                    doc = _read_session_file(json_path, sid)
                    file_stamps[sid] = stamp
                    if not doc.get("deleted"):
                        additional_by_id[sid] = doc
        except FileNotFoundError:
            sessions_dir_stamp = None

    entry = _NodeSessionCacheEntry(
        node_dir=node_dir,
        sessions_dir=sessions_dir,
        sessions_dir_stamp=sessions_dir_stamp,
        default_stamp=default_stamp,
        order_stamp=order_stamp,
        default_doc=default_doc,
        additional_by_id=additional_by_id,
        file_stamps=file_stamps,
        order=order,
        additional_sorted=(),
        listed_rows=(),
        unread_session_ids=frozenset(),
        validated_at=time.monotonic(),
    )
    _rebuild_projections(entry)
    return entry


def _get_valid_entry(config_path: str) -> _NodeSessionCacheEntry:
    node_dir = _node_dir_key(config_path)
    sessions_dir = os.path.join(node_dir, "sessions")
    now = time.monotonic()
    with _LOCK:
        cached = _CACHE.get(node_dir)
        if cached is not None:
            dir_stamp = _dir_stamp(sessions_dir)
            def_stamp = _file_stamp(os.path.join(sessions_dir, "default.json"))
            ord_stamp = _file_stamp(os.path.join(sessions_dir, "order.json"))
            if (
                dir_stamp == cached.sessions_dir_stamp
                and def_stamp == cached.default_stamp
                and ord_stamp == cached.order_stamp
                and (now - cached.validated_at) < REVALIDATE_INTERVAL_SECONDS
            ):
                _CACHE.move_to_end(node_dir)
                return cached

    entry = _load_or_refresh_entry(node_dir, cached)
    with _LOCK:
        _CACHE[node_dir] = entry
        _CACHE.move_to_end(node_dir)
        if len(_CACHE) > MAX_CACHED_NODES:
            _CACHE.popitem(last=False)
    return entry


def list_cached_sessions(config_path: str) -> list[dict]:
    entry = _get_valid_entry(config_path)
    return [_clone_session(row) for row in entry.listed_rows]


def list_cached_additional_sessions(config_path: str) -> list[dict]:
    entry = _get_valid_entry(config_path)
    return [_clone_session(row) for row in entry.additional_sorted]


def cached_unread_session_ids(config_path: str) -> frozenset[str]:
    entry = _get_valid_entry(config_path)
    return entry.unread_session_ids


def read_cached_document(config_path: str, session_id: str) -> dict | None:
    """Return a cloned session document if present and up-to-date, or None when not found."""
    node_dir = _node_dir_key(config_path)
    sessions_dir = os.path.join(node_dir, "sessions")
    if session_id == DEFAULT_SESSION_ID:
        json_path = os.path.join(sessions_dir, "default.json")
        stamp = _file_stamp(json_path)
        with _LOCK:
            cached = _CACHE.get(node_dir)
            if cached is not None and cached.default_stamp == stamp:
                _CACHE.move_to_end(node_dir)
                return _clone_session(cached.default_doc)
        if stamp is None:
            with _LOCK:
                cached = _CACHE.get(node_dir)
                if cached is not None and cached.default_stamp is not None:
                    cached.default_doc = _default_document_fallback()
                    cached.default_stamp = None
                    _rebuild_projections(cached)
            return _default_document_fallback()
        doc = _read_session_file(json_path, DEFAULT_SESSION_ID)
        on_session_written(config_path, doc)
        return _clone_session(doc)

    if not isinstance(session_id, str) or not HEX32_RE.fullmatch(session_id):
        return None
    json_path = os.path.join(sessions_dir, session_id, "session.json")
    stamp = _file_stamp(json_path)
    if stamp is None:
        with _LOCK:
            cached = _CACHE.get(node_dir)
            if cached is not None and (session_id in cached.file_stamps or session_id in cached.additional_by_id):
                cached.file_stamps.pop(session_id, None)
                cached.additional_by_id.pop(session_id, None)
                cached.sessions_dir_stamp = _dir_stamp(sessions_dir)
                _rebuild_projections(cached)
        return None
    with _LOCK:
        cached = _CACHE.get(node_dir)
        if cached is not None and cached.file_stamps.get(session_id) == stamp:
            doc = cached.additional_by_id.get(session_id)
            if doc is not None:
                _CACHE.move_to_end(node_dir)
                return _clone_session(doc)
    doc = _read_session_file(json_path, session_id)
    on_session_written(config_path, doc)
    return _clone_session(doc)


def on_session_written(config_path: str, document: dict) -> None:
    node_dir = _node_dir_key(config_path)
    sid = document.get("id")
    stored = _clone_session(document)
    now = time.monotonic()
    with _LOCK:
        cached = _CACHE.get(node_dir)
        if cached is None:
            return
        cached.sessions_dir_stamp = _dir_stamp(cached.sessions_dir)
        if sid == DEFAULT_SESSION_ID:
            cached.default_doc = stored
            cached.default_stamp = _file_stamp(os.path.join(cached.sessions_dir, "default.json"))
        elif isinstance(sid, str) and HEX32_RE.fullmatch(sid):
            stamp = _file_stamp(os.path.join(cached.sessions_dir, sid, "session.json"))
            if stamp is not None:
                cached.file_stamps[sid] = stamp
            if stored.get("deleted"):
                cached.additional_by_id.pop(sid, None)
            else:
                cached.additional_by_id[sid] = stored
        _rebuild_projections(cached)
        cached.validated_at = now
        _CACHE.move_to_end(node_dir)


def on_order_written(config_path: str, order: list[str]) -> None:
    node_dir = _node_dir_key(config_path)
    now = time.monotonic()
    with _LOCK:
        cached = _CACHE.get(node_dir)
        if cached is None:
            return
        cached.sessions_dir_stamp = _dir_stamp(cached.sessions_dir)
        cached.order = tuple(order)
        cached.order_stamp = _file_stamp(os.path.join(cached.sessions_dir, "order.json"))
        _rebuild_projections(cached)
        cached.validated_at = now
        _CACHE.move_to_end(node_dir)


def invalidate_session_cache(config_path: str | None = None) -> None:
    with _LOCK:
        if config_path is None:
            _CACHE.clear()
            return
        _CACHE.pop(_node_dir_key(config_path), None)
