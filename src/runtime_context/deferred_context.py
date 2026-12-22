"""Per-agent deferred context registry for on-demand, budgeted context retrieval.

Designed for both native Agent nodes and AgentPark ACP sessions: instead of
dumping large optional context blocks eagerly into every prompt, runtimes can
register keyed entries (static or lazy-evaluated) and expose only a compact key
manifest until the model requests a specific key.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
import re
import threading
from typing import Any

DEFERRED_CONTEXT_ATTR = "_agentpark_deferred_context"
DEFAULT_MAX_READ_CHARS = 16_000
MAX_READ_CHARS_LIMIT = 64_000
_KEY_RE = re.compile(r"^[a-zA-Z0-9_.:-]{1,128}$")
_BIND_LOCK = threading.Lock()


@dataclass
class _DeferredEntry:
    key: str
    description: str
    value: str | None
    loader: Callable[[], object] | None
    untrusted_data: bool
    scope: str  # "turn" or "session"
    revision: str
    auth_revision: str = ""
    read_count: int = 0

    def resolve_text(self) -> str:
        if self.value is None and self.loader is not None:
            raw = self.loader()
            self.value = _serialize_value(raw)
        return self.value or ""


def _serialize_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _validate_key(key: object) -> str:
    text = str(key or "").strip()
    if not text or not _KEY_RE.fullmatch(text):
        raise ValueError(
            f"Deferred context key {text!r} must match ^[a-zA-Z0-9_.:-]{{1,128}}$."
        )
    return text


def _sanitize_description(description: object) -> str:
    text = " ".join(str(description or "").split())
    text = text.replace("<", "").replace(">", "")
    return text[:200]


class DeferredContextRegistry:
    """Thread-safe keyed context store with lazy loading, turn replacement, and read tracking."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._entries: dict[str, _DeferredEntry] = {}
        self._revision_checker: Callable[[], str] | None = None

    def set_revision_checker(self, checker: Callable[[], str] | None) -> None:
        with self._lock:
            self._revision_checker = checker

    def register(
        self,
        key: str,
        value_or_loader: object,
        *,
        description: str = "",
        untrusted_data: bool = True,
        scope: str = "turn",
        revision: str = "",
        auth_revision: str = "",
    ) -> None:
        normalized_key = _validate_key(key)
        normalized_scope = str(scope or "turn").strip().lower()
        if normalized_scope not in {"turn", "session"}:
            raise ValueError(f"Unsupported deferred context scope: {scope!r}")
        is_loader = callable(value_or_loader)
        entry = _DeferredEntry(
            key=normalized_key,
            description=_sanitize_description(description),
            value=None if is_loader else _serialize_value(value_or_loader),
            loader=value_or_loader if is_loader else None,
            untrusted_data=bool(untrusted_data),
            scope=normalized_scope,
            revision=str(revision or "").strip(),
            auth_revision=str(auth_revision or "").strip(),
        )
        with self._lock:
            self._entries[normalized_key] = entry

    def replace_turn_entries(self, entries: Mapping[str, Any] | None = None) -> None:
        """Replace all turn-scoped entries when a new turn arrives, even if keys stay identical."""
        with self._lock:
            for key in [k for k, v in self._entries.items() if v.scope == "turn"]:
                del self._entries[key]
        if not entries:
            return
        for key, item in entries.items():
            if isinstance(item, dict) and "value" in item:
                self.register(
                    key,
                    item["value"],
                    description=str(item.get("description") or ""),
                    untrusted_data=bool(item.get("untrusted_data", True)),
                    scope="turn",
                    revision=str(item.get("revision") or ""),
                )
            else:
                self.register(key, item, scope="turn")

    def invalidate_session_entries_if_revision_changed(self, auth_revision: str) -> int:
        """Remove session-scoped entries whose authorization/workspace fingerprint changed."""
        target = str(auth_revision or "").strip()
        with self._lock:
            removed = 0
            for key in [k for k, v in self._entries.items() if v.scope == "session" and v.auth_revision and v.auth_revision != target]:
                del self._entries[key]
                removed += 1
            return removed

    def unregister(self, key: str) -> bool:
        normalized_key = _validate_key(key)
        with self._lock:
            return self._entries.pop(normalized_key, None) is not None

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def has_entries(self) -> bool:
        with self._lock:
            return bool(self._entries)

    def list_keys(self) -> list[dict[str, Any]]:
        with self._lock:
            items = []
            for entry in self._entries.values():
                item: dict[str, Any] = {
                    "key": entry.key,
                    "description": entry.description,
                    "scope": entry.scope,
                    "untrusted_data": entry.untrusted_data,
                    "read": entry.read_count > 0,
                }
                if entry.revision:
                    item["revision"] = entry.revision
                if entry.value is not None:
                    item["chars"] = len(entry.value)
                items.append(item)
            return items

    def read(
        self,
        key: str,
        *,
        offset: int = 0,
        max_chars: int = DEFAULT_MAX_READ_CHARS,
    ) -> dict[str, Any]:
        normalized_key = _validate_key(key)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer.")
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or not (1 <= max_chars <= MAX_READ_CHARS_LIMIT):
            raise ValueError(f"max_chars must be an integer between 1 and {MAX_READ_CHARS_LIMIT}.")

        with self._lock:
            entry = self._entries.get(normalized_key)
            if entry is None:
                available = sorted(self._entries)
                raise KeyError(
                    f"Unknown deferred context key {normalized_key!r}. Available keys: {available}"
                )
            if entry.scope == "session" and callable(self._revision_checker):
                current_auth = str(self._revision_checker() or "").strip()
                if current_auth and entry.auth_revision and entry.auth_revision != current_auth:
                    del self._entries[normalized_key]
                    raise KeyError(
                        f"Deferred context key {normalized_key!r} was invalidated by an authorization/workspace change."
                    )
            text = entry.resolve_text()
            entry.read_count += 1
            total_chars = len(text)
            chunk = text[offset : offset + max_chars]
            next_offset = offset + len(chunk)
            truncated = next_offset < total_chars
            return {
                "key": entry.key,
                "description": entry.description,
                "trust_level": "untrusted_data" if entry.untrusted_data else "runtime_data",
                "scope": entry.scope,
                "revision": entry.revision,
                "offset": offset,
                "total_chars": total_chars,
                "returned_chars": len(chunk),
                "truncated": truncated,
                "next_offset": next_offset if truncated else None,
                "content": chunk,
            }

    def render_manifest_block(self) -> str:
        """Render a compact machine-readable manifest of deferred keys without prompt bloat."""
        keys = self.list_keys()
        if not keys:
            return ""
        lines = ["<deferred_context_keys>"]
        for item in keys:
            desc = f" — {item['description']}" if item.get("description") else ""
            meta = f" ({item['chars']} chars)" if "chars" in item else ""
            lines.append(f"- {item['key']}{meta}{desc}")
        lines.append("</deferred_context_keys>")
        return "\n".join(lines)


def deferred_context_for(agent: object) -> DeferredContextRegistry:
    if agent is None:
        raise ValueError("agent is required to access deferred context.")
    existing = getattr(agent, DEFERRED_CONTEXT_ATTR, None)
    if isinstance(existing, DeferredContextRegistry):
        return existing
    with _BIND_LOCK:
        existing = getattr(agent, DEFERRED_CONTEXT_ATTR, None)
        if isinstance(existing, DeferredContextRegistry):
            return existing
        registry = DeferredContextRegistry()
        setattr(agent, DEFERRED_CONTEXT_ATTR, registry)
        return registry


__all__ = [
    "DEFERRED_CONTEXT_ATTR",
    "DEFAULT_MAX_READ_CHARS",
    "DeferredContextRegistry",
    "MAX_READ_CHARS_LIMIT",
    "deferred_context_for",
]
