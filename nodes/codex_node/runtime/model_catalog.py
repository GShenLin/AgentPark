from __future__ import annotations

# Resolves provider models against the Codex model catalog.
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


class CodexModelCatalogError(RuntimeError):
    pass


@dataclass(frozen=True)
class CodexModelDescriptor:
    model_id: str
    display_name: str
    is_default: bool
    default_reasoning_effort: str
    supported_reasoning_efforts: tuple[str, ...]
    context_window: int | None = None
    max_context_window: int | None = None
    service_tiers: tuple[str, ...] = ()
    input_modalities: tuple[str, ...] = ()


@dataclass(frozen=True)
class CodexRuntimeModelSelection:
    requested_model: str
    runtime_model: str
    source: str
    descriptor: CodexModelDescriptor | None = None
    catalog_size: int = 0


def parse_codex_model_descriptor(model: dict[str, Any]) -> CodexModelDescriptor:
    model_id = str(model.get("model") or model.get("id") or "").strip()
    display_name = str(model.get("displayName") or model.get("display_name") or model_id).strip() or model_id
    default_effort = str(
        model.get("defaultReasoningEffort")
        or model.get("default_reasoning_level")
        or ""
    ).strip()
    raw_efforts = model.get("supportedReasoningEfforts")
    efforts: list[str] = []
    if isinstance(raw_efforts, list):
        for item in raw_efforts:
            if isinstance(item, dict):
                effort = str(item.get("reasoningEffort") or item.get("effort") or "").strip()
                if effort and effort not in efforts:
                    efforts.append(effort)
    raw_tiers = model.get("serviceTiers") or model.get("service_tiers")
    tiers: list[str] = []
    if isinstance(raw_tiers, list):
        for tier in raw_tiers:
            if isinstance(tier, dict):
                tid = str(tier.get("id") or "").strip()
                if tid and tid not in tiers:
                    tiers.append(tid)
            elif isinstance(tier, str) and tier.strip() and tier.strip() not in tiers:
                tiers.append(tier.strip())
    raw_modalities = model.get("inputModalities") or model.get("input_modalities")
    modalities = tuple(
        str(m).strip() for m in raw_modalities if isinstance(m, str) and str(m).strip()
    ) if isinstance(raw_modalities, list) else ()
    return CodexModelDescriptor(
        model_id=model_id,
        display_name=display_name,
        is_default=model.get("isDefault") is True,
        default_reasoning_effort=default_effort,
        supported_reasoning_efforts=tuple(efforts),
        context_window=_positive_int(model.get("contextWindow") or model.get("context_window")),
        max_context_window=_positive_int(model.get("maxContextWindow") or model.get("max_context_window")),
        service_tiers=tuple(tiers),
        input_modalities=modalities,
    )


def read_codex_model_catalog(request: Callable[..., dict[str, Any]]) -> list[CodexModelDescriptor]:
    return [parse_codex_model_descriptor(item) for item in _read_model_catalog(request)]


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def resolve_codex_runtime_model(
    request: Callable[..., dict[str, Any]],
    requested_model: str,
    *,
    reasoning_effort: str = "",
) -> CodexRuntimeModelSelection:
    requested = str(requested_model or "").strip()
    if not requested:
        raise ValueError("Codex requested model is required.")

    models = _read_model_catalog(request)
    exact_matches = [
        item
        for item in models
        if requested in {str(item.get("id") or "").strip(), str(item.get("model") or "").strip()}
    ]
    if exact_matches:
        selected = _require_single_runtime_model(exact_matches, label=f"requested model {requested!r}")
        source = "requested"
    else:
        defaults = [item for item in models if item.get("isDefault") is True]
        selected = _require_single_runtime_model(defaults, label="catalog default")
        source = "catalog_default"

    runtime_model = str(selected.get("model") or selected.get("id") or "").strip()
    _validate_reasoning_effort(selected, reasoning_effort)
    return CodexRuntimeModelSelection(
        requested_model=requested,
        runtime_model=runtime_model,
        source=source,
        descriptor=parse_codex_model_descriptor(selected),
        catalog_size=len(models),
    )


def _read_model_catalog(request: Callable[..., dict[str, Any]]) -> list[dict[str, Any]]:
    models: list[dict[str, Any]] = []
    cursor = ""
    seen_cursors: set[str] = set()
    while True:
        params: dict[str, Any] = {"limit": 100, "includeHidden": True}
        if cursor:
            params["cursor"] = cursor
        result = request("model/list", params, timeout=30.0)
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise CodexModelCatalogError("Codex app-server model/list returned invalid model data.")
        models.extend(dict(item) for item in data)
        next_cursor = str(result.get("nextCursor") or "").strip()
        if not next_cursor:
            break
        if next_cursor in seen_cursors:
            raise CodexModelCatalogError("Codex app-server model/list returned a repeated pagination cursor.")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    if not models:
        raise CodexModelCatalogError("Codex app-server model catalog is empty.")
    return models


def _require_single_runtime_model(models: list[dict[str, Any]], *, label: str) -> dict[str, Any]:
    runtime_models = {
        str(item.get("model") or item.get("id") or "").strip()
        for item in models
        if str(item.get("model") or item.get("id") or "").strip()
    }
    if len(runtime_models) != 1:
        raise CodexModelCatalogError(
            f"Codex app-server must expose exactly one {label}; found {len(runtime_models)}."
        )
    runtime_model = next(iter(runtime_models))
    return next(
        item
        for item in models
        if str(item.get("model") or item.get("id") or "").strip() == runtime_model
    )


def _validate_reasoning_effort(model: dict[str, Any], reasoning_effort: str) -> None:
    requested_effort = str(reasoning_effort or "").strip()
    if not requested_effort:
        return
    raw_efforts = model.get("supportedReasoningEfforts")
    if not isinstance(raw_efforts, list):
        raise CodexModelCatalogError("Codex app-server model catalog omitted supportedReasoningEfforts.")
    supported = {
        str(item.get("reasoningEffort") or "").strip()
        for item in raw_efforts
        if isinstance(item, dict) and str(item.get("reasoningEffort") or "").strip()
    }
    if requested_effort not in supported:
        runtime_model = str(model.get("model") or model.get("id") or "").strip()
        supported_text = ", ".join(sorted(supported)) if supported else "<none>"
        raise CodexModelCatalogError(
            f"Codex runtime model {runtime_model!r} does not support reasoning effort {requested_effort!r} "
            f"(supported: {supported_text})."
        )


__all__ = [
    "CodexModelCatalogError",
    "CodexModelDescriptor",
    "CodexRuntimeModelSelection",
    "parse_codex_model_descriptor",
    "read_codex_model_catalog",
    "resolve_codex_runtime_model",
]
