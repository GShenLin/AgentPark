"""Runtime capability manifest, paginated feature probing, and scoped cache for Codex runtimes."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import os
import threading
from typing import Any

from .model_catalog import CodexModelDescriptor, read_codex_model_catalog


def _sanitize_executable_path(path: str) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    home = os.path.expanduser("~")
    normalized = os.path.abspath(raw) if any(sep in raw for sep in ("/", "\\")) else raw
    if home and normalized.lower().startswith(os.path.abspath(home).lower()):
        suffix = normalized[len(os.path.abspath(home)) :]
        return "~" + suffix
    return normalized


@dataclass(frozen=True)
class CodexRuntimeCapabilities:
    executable_path: str
    cli_version: str
    protocol: str
    provider_id: str
    account_id: str
    workspace_key: str
    models: tuple[CodexModelDescriptor, ...]
    experimental_features: tuple[dict[str, Any], ...]
    refreshed_at: str
    probe_warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "executable_path": self.executable_path,
            "cli_version": self.cli_version,
            "protocol": self.protocol,
            "provider_id": self.provider_id,
            "account_id": self.account_id,
            "workspace_key": self.workspace_key,
            "models": [asdict(item) for item in self.models],
            "experimental_features": [dict(item) for item in self.experimental_features],
            "refreshed_at": self.refreshed_at,
            "probe_warnings": list(self.probe_warnings),
        }


def _parse_feature_entry(item: object) -> dict[str, Any] | None:
    # Compact tuple form from upstream `ExperimentalFeatureState::State`:
    # [name, stage, enabled, defaultEnabled]
    if isinstance(item, (list, tuple)) and len(item) >= 4:
        name = str(item[0] or "").strip()
        if not name:
            return None
        return {
            "name": name,
            "stage": str(item[1] or "").strip(),
            "enabled": bool(item[2]),
            "default_enabled": bool(item[3]),
        }
    if isinstance(item, dict):
        name = str(item.get("name") or item.get("id") or "").strip()
        if not name:
            return None
        return {
            "name": name,
            "stage": str(item.get("stage") or "").strip(),
            "enabled": bool(item.get("enabled", False)),
            "default_enabled": bool(item.get("defaultEnabled", False)),
        }
    return None


def probe_experimental_features(
    request: Callable[..., dict[str, Any]],
    *,
    names: Iterable[str] | None = None,
    thread_id: str = "",
    compact: bool = True,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Query `experimentalFeature/list` across pages, handling both `states` (compact) and `data`."""
    warnings: list[str] = []
    name_list = sorted({str(n).strip() for n in (names or ()) if str(n).strip()})
    base_params: dict[str, Any] = {}
    if name_list:
        base_params["names"] = name_list
    if str(thread_id or "").strip():
        base_params["threadId"] = str(thread_id).strip()
    if compact:
        base_params["compact"] = True

    normalized: list[dict[str, Any]] = []
    name_filter = set(name_list)
    cursor = ""
    seen_cursors: set[str] = set()
    active_params = dict(base_params)

    while True:
        page_params = dict(active_params)
        if cursor:
            page_params["cursor"] = cursor
        try:
            result = request("experimentalFeature/list", page_params, timeout=15.0)
        except Exception as exc:
            rpc_error = getattr(exc, "rpc_error", None)
            code = rpc_error.get("code") if isinstance(rpc_error, dict) else None
            if code == -32601:
                warnings.append("experimentalFeature/list is not supported by this Codex runtime.")
                return [], warnings
            if active_params and code == -32602:
                if "compact" in active_params or "names" in active_params:
                    warnings.append("Codex runtime rejected filter/compact params on experimentalFeature/list; retrying while preserving threadId.")
                    active_params = {"threadId": active_params["threadId"]} if "threadId" in active_params else {}
                else:
                    warnings.append("Codex runtime rejected threadId on experimentalFeature/list; retrying unfiltered.")
                    active_params = {}
                cursor = ""
                seen_cursors.clear()
                normalized.clear()
                continue
            warnings.append(f"experimentalFeature/list failed: {exc}")
            return normalized, warnings

        if not isinstance(result, dict):
            warnings.append("experimentalFeature/list returned a non-object response.")
            return normalized, warnings

        raw_states = result.get("states")
        raw_data = result.get("data")
        raw_items = raw_states if isinstance(raw_states, list) and raw_states else raw_data
        if isinstance(raw_items, list):
            for entry in raw_items:
                parsed = _parse_feature_entry(entry)
                if parsed is None:
                    continue
                if name_filter and parsed["name"] not in name_filter:
                    continue
                normalized.append(parsed)
        elif raw_data is None and raw_states is None:
            warnings.append("experimentalFeature/list returned neither states nor data.")
            return normalized, warnings

        next_cursor = str(result.get("nextCursor") or "").strip()
        if not next_cursor:
            break
        if next_cursor in seen_cursors:
            warnings.append("experimentalFeature/list returned a repeated pagination cursor.")
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor

    return normalized, warnings


def probe_codex_capabilities(
    request: Callable[..., dict[str, Any]],
    *,
    executable_path: str,
    cli_version: str = "",
    protocol: str = "app-server-v2",
    provider_id: str = "",
    account_id: str = "",
    workspace_key: str = "",
    thread_id: str = "",
    feature_names: Iterable[str] | None = None,
) -> CodexRuntimeCapabilities:
    frozen_names = tuple(feature_names) if feature_names is not None else None
    models = tuple(read_codex_model_catalog(request))
    features, warnings = probe_experimental_features(
        request,
        names=frozen_names,
        thread_id=thread_id,
        compact=True,
    )
    refreshed_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return CodexRuntimeCapabilities(
        executable_path=_sanitize_executable_path(executable_path),
        cli_version=str(cli_version or "").strip(),
        protocol=str(protocol or "").strip() or "app-server-v2",
        provider_id=str(provider_id or "").strip(),
        account_id=str(account_id or "").strip(),
        workspace_key=str(workspace_key or "").strip(),
        models=models,
        experimental_features=tuple(features),
        refreshed_at=refreshed_at,
        probe_warnings=tuple(warnings),
    )


class CodexCapabilityCache:
    """Thread-safe cache keyed by runtime, workspace, thread_id, and normalized feature_names, with invalidation epoch."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._epoch = 0
        self._entries: dict[tuple[str, str, str, str, str, str, tuple[str, ...]], CodexRuntimeCapabilities] = {}

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    @staticmethod
    def _normalize_names(feature_names: Iterable[str] | None) -> tuple[str, ...]:
        if feature_names is None:
            return ()
        return tuple(sorted({str(n or "").strip() for n in feature_names if str(n or "").strip()}))

    @classmethod
    def _key(
        cls,
        executable_path: str,
        cli_version: str,
        provider_id: str,
        account_id: str,
        workspace_key: str,
        thread_id: str = "",
        feature_names: Iterable[str] | None = None,
    ) -> tuple[str, str, str, str, str, str, tuple[str, ...]]:
        raw_exec = str(executable_path or "").strip()
        norm_exec = (
            os.path.normcase(os.path.abspath(raw_exec))
            if any(sep in raw_exec for sep in ("/", "\\"))
            else raw_exec
        )
        return (
            norm_exec,
            str(cli_version or "").strip(),
            str(provider_id or "").strip(),
            str(account_id or "").strip(),
            str(workspace_key or "").strip(),
            str(thread_id or "").strip(),
            cls._normalize_names(feature_names),
        )

    def get(
        self,
        *,
        executable_path: str,
        cli_version: str = "",
        provider_id: str = "",
        account_id: str = "",
        workspace_key: str = "",
        thread_id: str = "",
        feature_names: Iterable[str] | None = None,
    ) -> CodexRuntimeCapabilities | None:
        key = self._key(executable_path, cli_version, provider_id, account_id, workspace_key, thread_id, feature_names)
        with self._lock:
            return self._entries.get(key)

    def put(
        self,
        *,
        executable_path: str,
        capabilities: CodexRuntimeCapabilities,
        thread_id: str = "",
        feature_names: Iterable[str] | None = None,
        expected_epoch: int | None = None,
    ) -> CodexRuntimeCapabilities:
        key = self._key(
            executable_path,
            capabilities.cli_version,
            capabilities.provider_id,
            capabilities.account_id,
            capabilities.workspace_key,
            thread_id,
            feature_names,
        )
        with self._lock:
            if expected_epoch is None or expected_epoch == self._epoch:
                self._entries[key] = capabilities
        return capabilities

    def invalidate(
        self,
        *,
        executable_path: str | None = None,
        cli_version: str | None = None,
        provider_id: str | None = None,
        account_id: str | None = None,
        workspace_key: str | None = None,
        thread_id: str | None = None,
    ) -> int:
        norm_exec = self._key(executable_path, "", "", "", "")[0] if executable_path is not None else None
        with self._lock:
            self._epoch += 1
            removed = 0
            for key in list(self._entries):
                if norm_exec is not None and key[0] != norm_exec:
                    continue
                if cli_version is not None and key[1] != str(cli_version).strip():
                    continue
                if provider_id is not None and key[2] != str(provider_id).strip():
                    continue
                if account_id is not None and key[3] != str(account_id).strip():
                    continue
                if workspace_key is not None and key[4] != str(workspace_key).strip():
                    continue
                if thread_id is not None and key[5] != str(thread_id).strip():
                    continue
                del self._entries[key]
                removed += 1
            return removed

    def clear(self) -> None:
        with self._lock:
            self._epoch += 1
            self._entries.clear()


__all__ = [
    "CodexCapabilityCache",
    "CodexRuntimeCapabilities",
    "probe_codex_capabilities",
    "probe_experimental_features",
]
