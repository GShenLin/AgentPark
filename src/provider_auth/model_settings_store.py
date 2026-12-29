"""Model list settings persistence for official provider authorization pools."""
from __future__ import annotations

import urllib.parse
from typing import Any

from src.file_transaction import run_with_interprocess_lock
from .store import (
    AuthStoreError,
    _index_path,
    _load_index,
    _write_json,
)


def normalize_models_url_override(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise AuthStoreError("Model list URL must start with http:// or https:// and include a host.")
    return raw


def normalize_custom_models(values: object) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise AuthStoreError("customModels must be a list of model IDs.")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in values:
        if not isinstance(item, str):
            raise AuthStoreError("Each custom model ID must be a string.")
        model_id = item.strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        normalized.append(model_id)
    return normalized


def _extract_model_settings(index: dict[str, Any]) -> dict[str, Any]:
    raw = index.get("modelSettings")
    if not isinstance(raw, dict):
        return {"modelsUrlOverride": "", "customModels": []}
    url_override = str(raw.get("modelsUrlOverride") or "").strip()
    raw_custom = raw.get("customModels")
    custom_models: list[str] = []
    if isinstance(raw_custom, list):
        seen: set[str] = set()
        for item in raw_custom:
            model_id = str(item or "").strip()
            if model_id and model_id not in seen:
                seen.add(model_id)
                custom_models.append(model_id)
    return {
        "modelsUrlOverride": url_override,
        "customModels": custom_models,
    }


def get_model_settings(provider: str) -> dict[str, Any]:
    return _extract_model_settings(_load_index(provider))


def update_model_settings(
    provider: str,
    *,
    models_url_override: str | None = None,
    custom_models: list[str] | None = None,
) -> dict[str, Any]:
    normalized_url = (
        normalize_models_url_override(models_url_override)
        if models_url_override is not None
        else None
    )
    normalized_models = (
        normalize_custom_models(custom_models)
        if custom_models is not None
        else None
    )
    index_path = _index_path(provider)

    def mutate() -> dict[str, Any]:
        index = _load_index(provider)
        current = _extract_model_settings(index)
        next_settings = {
            "modelsUrlOverride": current["modelsUrlOverride"] if normalized_url is None else normalized_url,
            "customModels": current["customModels"] if normalized_models is None else normalized_models,
        }
        index["modelSettings"] = next_settings
        _write_json(index_path, index)
        return dict(next_settings)

    return run_with_interprocess_lock(f"{index_path}.lock", mutate)


__all__ = [
    "get_model_settings",
    "normalize_custom_models",
    "normalize_models_url_override",
    "update_model_settings",
]
