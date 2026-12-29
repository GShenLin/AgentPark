"""Read only the model IDs returned by a query for the same provider account."""
from __future__ import annotations

from src.provider_auth.codex_oauth import RESPONSES_BASE_URL

from .provider_limit_schema import read_provider_limit_file


def account_catalog(entry: dict, binding: list[str]) -> tuple[list[str], str]:
    """Return the last confirmed catalog and timestamp, excluding manual additions."""
    discovery = entry.get("model_discovery")
    if (len(binding) < 4 or not binding[3].strip() or not isinstance(discovery, dict)
            or discovery.get("binding") != binding):
        return [], ""
    source = discovery.get("source")
    if source == "codex":
        url = discovery.get("endpoint")
        if url and url.partition("?")[0] != RESPONSES_BASE_URL + "/models":
            return [], ""
    if discovery.get("supported") is True:
        stamp, count = discovery.get("tested_at"), discovery.get("model_count")
    elif discovery.get("supported") is False and source == "codex":
        stamp, count = discovery.get("last_success_at"), discovery.get("last_success_count")
    else:
        return [], ""
    ids = entry.get("available_model_ids")
    if not isinstance(ids, list) or type(count) is not int or not 0 < count <= len(ids):
        return [], ""
    # Settings appends manually entered IDs after the returned model_count.
    verified = ids[:count]
    if not isinstance(stamp, str) or not stamp or not all(isinstance(i, str) and i.strip() for i in verified):
        return [], ""
    return verified, stamp


def read_provider_account_models(provider_id: str, binding: list[str]) -> list[str]:
    """Return verified discovered models for one provider and exact account binding."""
    if not provider_id or not binding:
        return []
    snapshots = read_provider_limit_file().get("providers")
    if not isinstance(snapshots, dict):
        raise ValueError("ProviderLimit.json field 'providers' must be an object")
    entry = snapshots.get(provider_id)
    if entry is None:
        return []
    if not isinstance(entry, dict):
        raise ValueError(f"ProviderLimit.json provider '{provider_id}' must be an object")
    ids, _ = account_catalog(entry, binding)
    return ids


def read_account_model_ids(catalog: dict[str, dict]) -> dict[str, list[str]]:
    """Join one snapshot to the already loaded catalog without resolving any credentials."""
    result = {}
    snapshots = read_provider_limit_file().get("providers")
    if not isinstance(snapshots, dict):
        raise ValueError("ProviderLimit.json field 'providers' must be an object")
    for provider_id, provider in catalog.items():
        binding = provider["discovery_binding"]
        if not binding or provider_id not in snapshots:
            continue
        entry = snapshots[provider_id]
        if not isinstance(entry, dict):
            raise ValueError(f"ProviderLimit.json provider '{provider_id}' must be an object")
        ids, _ = account_catalog(entry, binding)
        if ids:
            result[provider_id] = ids
    return result
