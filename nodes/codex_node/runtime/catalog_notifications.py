"""App-server notification observers and PluginSummary parsing for Codex runtimes."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

CATALOG_NOTIFICATION_METHODS = frozenset(
    {
        "model/list/changed",
        "skills/changed",
        "plugin/list/changed",
        "plugin/list/updated",
        "plugin/list",
    }
)


@dataclass(frozen=True)
class CodexPluginSummary:
    """Normalized summary of a Codex plugin preserving `installedPath`."""

    plugin_id: str
    name: str
    marketplace: str = ""
    version: str = ""
    description: str = ""
    installed: bool = False
    enabled: bool = False
    installed_path: str = ""
    source_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.plugin_id,
            "name": self.name,
            "marketplace": self.marketplace,
            "version": self.version,
            "description": self.description,
            "installed": self.installed,
            "enabled": self.enabled,
            "installedPath": self.installed_path,
            "installed_path": self.installed_path,
            "source_path": self.source_path,
        }


def parse_plugin_summary(entry: Any, *, default_marketplace: str = "") -> CodexPluginSummary | None:
    """Parse a Codex app-server `PluginSummary` dict while preserving `installedPath`."""
    if not isinstance(entry, dict):
        return None
    plugin_id = str(entry.get("pluginId") or entry.get("id") or entry.get("name") or "").strip()
    if not plugin_id:
        return None
    name = str(entry.get("displayName") or entry.get("name") or plugin_id).strip() or plugin_id
    marketplace = str(entry.get("marketplaceName") or entry.get("marketplace") or default_marketplace).strip()
    version = str(entry.get("version") or "").strip()
    description = str(entry.get("description") or entry.get("summary") or "").strip()
    source_block = entry.get("source") if isinstance(entry.get("source"), dict) else {}
    source_path = str(source_block.get("path") or "").strip()
    installed_path = str(
        entry.get("installedPath")
        or entry.get("installed_path")
        or entry.get("installPath")
        or source_path
        or ""
    ).strip()
    installed = bool(entry.get("installed", bool(installed_path)))
    enabled = bool(entry.get("enabled", installed)) if installed else False
    return CodexPluginSummary(
        plugin_id=plugin_id,
        name=name,
        marketplace=marketplace,
        version=version,
        description=description,
        installed=installed,
        enabled=enabled,
        installed_path=installed_path,
        source_path=source_path,
    )


def parse_plugin_list_payload(payload: Any) -> list[dict[str, Any]]:
    """Extract normalized plugin summaries from a `plugin/list` response or notification."""
    if not isinstance(payload, dict):
        return []
    summaries: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _consume(raw_items: Any, *, marketplace: str = "", default_installed: bool | None = None) -> None:
        if not isinstance(raw_items, list):
            return
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            enriched = dict(item)
            if default_installed is not None and "installed" not in enriched:
                enriched["installed"] = default_installed
            parsed = parse_plugin_summary(enriched, default_marketplace=marketplace)
            if parsed is None or parsed.plugin_id in seen:
                continue
            seen.add(parsed.plugin_id)
            summaries.append(parsed.to_dict())

    _consume(payload.get("data"))
    _consume(payload.get("plugins"))
    _consume(payload.get("installed"), default_installed=True)
    _consume(payload.get("available"), default_installed=False)
    marketplaces = payload.get("marketplaces")
    if isinstance(marketplaces, list):
        for mp in marketplaces:
            if not isinstance(mp, dict):
                continue
            mp_name = str(mp.get("name") or mp.get("marketplace") or "").strip()
            _consume(mp.get("plugins"), marketplace=mp_name)
            _consume(mp.get("installed"), marketplace=mp_name, default_installed=True)
            _consume(mp.get("available"), marketplace=mp_name, default_installed=False)
    return summaries


def list_plugins_paginated(
    request_fn: Callable[..., dict[str, Any]],
    *,
    error_type: type[Exception],
) -> list[dict[str, Any]]:
    """Query `plugin/list` across pages and preserve `installedPath` on each summary."""
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    cursor = ""
    seen_cursors: set[str] = set()
    while True:
        params: dict[str, Any] = {}
        if cursor:
            params["cursor"] = cursor
        response = request_fn("plugin/list", params, timeout=30.0)
        if not isinstance(response, dict):
            raise error_type("Codex app-server plugin/list returned invalid payload.")
        for summary in parse_plugin_list_payload(response):
            pid = summary["id"]
            if pid not in seen_ids:
                seen_ids.add(pid)
                results.append(summary)
        next_cursor = str(response.get("nextCursor") or "").strip()
        if not next_cursor:
            return results
        if next_cursor in seen_cursors:
            raise error_type("Codex app-server plugin/list returned a repeated pagination cursor.")
        seen_cursors.add(next_cursor)
        cursor = next_cursor


class NotificationObserverRegistry:
    """Thread-safe observer registry for Codex app-server push notifications."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._next_token = 1
        self._observers: dict[int, tuple[frozenset[str] | None, Callable[[str, dict[str, Any]], None]]] = {}

    def subscribe(
        self,
        callback: Callable[[str, dict[str, Any]], None],
        *,
        methods: Iterable[str] | None = None,
    ) -> Callable[[], None]:
        if not callable(callback):
            raise TypeError("Notification observer callback must be callable.")
        method_filter = (
            frozenset(str(m).strip() for m in methods if str(m).strip())
            if methods is not None
            else None
        )
        with self._lock:
            token = self._next_token
            self._next_token += 1
            self._observers[token] = (method_filter, callback)

        def unsubscribe() -> None:
            with self._lock:
                self._observers.pop(token, None)

        return unsubscribe

    def dispatch(self, method: str, params: dict[str, Any]) -> int:
        """Invoke matching observers synchronously; isolate observer errors with logging."""
        normalized_method = str(method or "").strip()
        if not normalized_method:
            return 0
        with self._lock:
            snapshot = list(self._observers.values())
        called = 0
        for method_filter, callback in snapshot:
            if method_filter is not None and normalized_method not in method_filter:
                continue
            called += 1
            try:
                callback(normalized_method, dict(params))
            except Exception:
                logger.exception("Codex notification observer failed for %r", normalized_method)
        return called


__all__ = [
    "CATALOG_NOTIFICATION_METHODS",
    "CodexPluginSummary",
    "NotificationObserverRegistry",
    "list_plugins_paginated",
    "parse_plugin_list_payload",
    "parse_plugin_summary",
]
