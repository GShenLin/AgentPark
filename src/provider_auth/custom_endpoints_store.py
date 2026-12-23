"""Custom endpoint persistence for provider authorization pools."""
from __future__ import annotations

import hashlib
import os
import re
import time
import urllib.parse
from typing import Any

from src.file_transaction import run_with_interprocess_lock
from .store import (
    AuthStoreError,
    _account_path,
    _index_path,
    _load_index,
    _write_json,
)

_HEX_ID = re.compile(r"^[a-f0-9]{12}$")


def normalize_custom_base_url(base_url: str) -> str:
    raw = str(base_url or "").strip()
    if not raw:
        raise AuthStoreError("Custom endpoint URL is required.")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise AuthStoreError("Custom endpoint URL must start with http:// or https:// and include a host.")
    return raw.rstrip("/")


def validate_endpoint_id(endpoint_id: str) -> str:
    normalized = str(endpoint_id or "").strip()
    if not _HEX_ID.fullmatch(normalized):
        raise AuthStoreError("Invalid custom endpoint id.")
    return normalized


def _stable_endpoint_id(provider: str, base_url: str) -> str:
    return hashlib.sha256(f"{provider.lower()}\0endpoint\0{base_url}".encode("utf-8")).hexdigest()[:12]


def list_custom_endpoints(provider: str) -> list[dict[str, Any]]:
    index = _load_index(provider)
    return [
        {
            "id": str(item.get("id") or ""),
            "baseUrl": str(item.get("baseUrl") or ""),
            "label": str(item.get("label") or ""),
            "addedAt": int(item.get("addedAt") or 0),
        }
        for item in index["customEndpoints"]
        if isinstance(item, dict) and item.get("id") and item.get("baseUrl")
    ]


def save_custom_endpoint(
    provider: str,
    *,
    base_url: str,
    label: str = "",
) -> dict[str, Any]:
    normalized_url = normalize_custom_base_url(base_url)
    normalized_label = str(label or "").strip()
    endpoint_id = _stable_endpoint_id(provider, normalized_url)
    index_path = _index_path(provider)

    def mutate() -> dict[str, Any]:
        index = _load_index(provider)
        endpoints = index["customEndpoints"]
        if any(
            str(item.get("baseUrl") or "").rstrip("/") == normalized_url
            or str(item.get("id") or "") == endpoint_id
            for item in endpoints
        ):
            raise AuthStoreError(f"Custom endpoint '{normalized_url}' already exists.")
        entry = {
            "id": endpoint_id,
            "baseUrl": normalized_url,
            "label": normalized_label,
            "addedAt": int(time.time() * 1000),
        }
        endpoints.append(entry)
        _write_json(index_path, index)
        return dict(entry)

    return run_with_interprocess_lock(f"{index_path}.lock", mutate)


def update_custom_endpoint(
    provider: str,
    endpoint_id: str,
    *,
    base_url: str,
    label: str = "",
) -> dict[str, Any]:
    safe_id = validate_endpoint_id(endpoint_id)
    normalized_url = normalize_custom_base_url(base_url)
    normalized_label = str(label or "").strip()
    index_path = _index_path(provider)

    def mutate() -> dict[str, Any]:
        index = _load_index(provider)
        endpoints = index["customEndpoints"]
        target = next((item for item in endpoints if item.get("id") == safe_id), None)
        if target is None:
            raise AuthStoreError(f"Unknown custom endpoint '{safe_id}' for provider '{provider}'.")
        if any(
            item.get("id") != safe_id and str(item.get("baseUrl") or "").rstrip("/") == normalized_url
            for item in endpoints
        ):
            raise AuthStoreError(f"Custom endpoint '{normalized_url}' already exists.")
        target["baseUrl"] = normalized_url
        target["label"] = normalized_label
        for account in index["accounts"]:
            if account.get("endpointId") == safe_id:
                account["baseUrl"] = normalized_url
        _write_json(index_path, index)
        return {
            "id": str(target.get("id") or ""),
            "baseUrl": str(target.get("baseUrl") or ""),
            "label": str(target.get("label") or ""),
            "addedAt": int(target.get("addedAt") or 0),
        }

    return run_with_interprocess_lock(f"{index_path}.lock", mutate)


def remove_custom_endpoint(provider: str, endpoint_id: str) -> bool:
    safe_id = validate_endpoint_id(endpoint_id)
    index_path = _index_path(provider)

    def mutate() -> bool:
        index = _load_index(provider)
        endpoints = index["customEndpoints"]
        remaining_endpoints = [item for item in endpoints if item.get("id") != safe_id]
        if len(remaining_endpoints) == len(endpoints):
            return False
        removed_account_ids = [
            str(item.get("id") or "")
            for item in index["accounts"]
            if item.get("endpointId") == safe_id and item.get("id")
        ]
        remaining_accounts = [item for item in index["accounts"] if item.get("endpointId") != safe_id]
        index["customEndpoints"] = remaining_endpoints
        index["accounts"] = remaining_accounts
        if index.get("activeAccountId") in removed_account_ids:
            index["activeAccountId"] = str(remaining_accounts[0].get("id") or "") if remaining_accounts else ""
        for removed_id in removed_account_ids:
            try:
                os.remove(_account_path(provider, removed_id))
            except FileNotFoundError:
                pass
        _write_json(index_path, index)
        return True

    return run_with_interprocess_lock(f"{index_path}.lock", mutate)


__all__ = [
    "list_custom_endpoints",
    "normalize_custom_base_url",
    "remove_custom_endpoint",
    "save_custom_endpoint",
    "update_custom_endpoint",
    "validate_endpoint_id",
]
