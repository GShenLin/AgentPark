"""Provider model allow-list normalization and selection."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class DiscoveredModel:
    """A single model from a verified account catalog, scoped to one turn."""
    provider_id: str
    model_id: str
    binding: tuple[str, ...]

    def matches(self, provider: dict, model: str) -> bool:
        return (provider.get("id") == self.provider_id and model == self.model_id
                and bool(self.binding) and tuple(account_discovery_binding(provider)) == self.binding)


_active_model: ContextVar[DiscoveredModel | None] = ContextVar("active_discovered_model", default=None)


@contextmanager
def use_discovered_model(selection: DiscoveredModel | None):
    """Carry the validated choice through node setup, provider creation and config rereads."""
    token = _active_model.set(selection)
    try:
        yield
    finally:
        _active_model.reset(token)


def provider_model_ids(provider: dict[str, Any]) -> list[str]:
    """Return configured model IDs in their declared order."""
    raw_models = provider.get("models")
    if isinstance(raw_models, list):
        return _normalize_model_ids(raw_models)
    raw_model = provider.get("model")
    if isinstance(raw_model, list):
        return _normalize_model_ids(raw_model)
    model_id = str(raw_model or "").strip()
    return [model_id] if model_id else []


def resolve_provider_model(provider: dict[str, Any], requested_model: object = None) -> str:
    """Resolve a node model against the provider allow-list."""
    model_ids = provider_model_ids(provider)
    requested = str(requested_model or "").strip()
    if requested:
        if requested not in model_ids:
            if provider.get("official") is True:
                return requested
            selected = _active_model.get()
            if selected is not None and selected.matches(provider, requested):
                return requested
            provider_id = str(provider.get("id") or "").strip()
            scope = f" for provider '{provider_id}'" if provider_id else ""
            raise ValueError(f"Model '{requested}' is not allowed{scope}.")
        return requested
    return model_ids[0] if model_ids else ""


def _normalize_model_ids(values: list[object]) -> list[str]:
    result: list[str] = []
    for value in values:
        model_id = str(value or "").strip()
        if model_id and model_id not in result:
            result.append(model_id)
    return result


def account_discovery_binding(provider: dict[str, object]) -> list[str]:
    mode = str(provider.get("authMode") or "api_key").lower()
    account = str(provider.get("authAccountId") or "")
    if mode not in {"oauth", "codex"} and not account:
        return []
    binding = [str(provider.get(key) or "") for key in ("type", "authProvider")] + [mode, account]
    if mode == "api_key":
        binding.append(str(provider.get("baseUrl") or ""))
    models_url = str(provider.get("modelsUrl") or "").strip()
    if models_url:
        binding.append(f"models_url:{models_url}")
    return binding
