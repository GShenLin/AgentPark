from __future__ import annotations

from src.capabilities.registry import CapabilityRegistry
from src.audio_speaker_catalog import AudioSpeakerCatalog
from src.config_loader import ConfigLoader
from src.provider_selection_schema import provider_selection_schema
from nodes.agent_node_modes import MODE_ORDER, capability_mode, modes_for_field
from nodes.agent_image_generation_schema import materialize_image_generation_schema
from nodes.agent_voice_schema import materialize_voice_schema
from pathlib import Path
from src.knowledge.node_access import library_options
from src.skills.builtins import DEFAULT_AGENT_SKILLS
from src.workspace_settings import get_workspace_root


def build_agent_config_schema(base_schema: dict, context: dict | None) -> dict:
    schema = dict(base_schema)
    ctx = context if isinstance(context, dict) else {}
    provider_id = str(ctx.get("provider_id") or "").strip()
    loader = ConfigLoader()
    catalog = getattr(loader, "get_provider_catalog", None)
    providers = catalog() if callable(catalog) else loader.get_all_providers()
    schema = materialize_voice_schema(schema, providers)
    if provider_id:
        provider_config = dict(providers.get(provider_id, {}) or {})
    else:
        provider_config = {}
    provider_features = dict(provider_config.get("features") or {})
    schema.update(provider_selection_schema(
        provider_config, provider_options=schema["provider_id"].get("options", []),
    ))
    configured_modes = provider_config.get("supportmode")
    provider_modes = (
        [str(mode).strip() for mode in configured_modes if str(mode).strip() in MODE_ORDER]
        if isinstance(configured_modes, list)
        else []
    )
    # Existing nodes with a removed provider can still edit their saved settings.
    # The template endpoint reports actual provider support separately.
    editing_preset = ctx.get("_edit_agent_preset") is True
    editable_modes = MODE_ORDER if editing_preset or ctx.get("_edit_unbound_agent_fields") is True else provider_modes
    if not editing_preset:
        schema = materialize_image_generation_schema(schema, provider_config)
    workspace_skill_root = ctx.get("_node_workspace_skill_root")
    capability_payload = (
        CapabilityRegistry(workspace_skill_root=workspace_skill_root if isinstance(workspace_skill_root, Path) else None)
        .discover_payload(context)
        if any(capability_mode(mode) for mode in editable_modes)
        else {}
    )
    for kind, field in (
        ("tool", "tools"),
        ("mcp", "mcp_servers"),
        ("skill", "skills"),
        ("plugin", "plugins"),
    ):
        field_schema = dict(schema.get(field) or {})
        field_schema["type"] = "multiselect"
        field_schema["options"] = list((capability_payload.get(kind) or {}).get("available") or [])
        schema[field] = field_schema

    schema["knowledge_ids"] = {
        **schema.get("knowledge_ids", {}), "type": "multiselect", "label": "Knowledge",
        "options": library_options(Path(get_workspace_root())),
    }
    schema["skills"]["options"] = [
        {**option, "default_availability": DEFAULT_AGENT_SKILLS[reference]}
        if (reference := option["value"]) in DEFAULT_AGENT_SKILLS else option
        for option in schema["skills"]["options"] if option["value"] != "knowledge"
    ]

    for key, raw_field in tuple(schema.items()):
        field_schema = dict(raw_field or {})
        field_modes = modes_for_field(key)
        if field_modes:
            field_schema["modes"] = list(field_modes)
        schema[key] = field_schema

    schema.pop("mode", None)
    schema = {
        key: field_schema
        for key, field_schema in schema.items()
        if not field_schema.get("modes")
        or "*" in field_schema.get("modes", [])
        or any(mode in editable_modes for mode in field_schema.get("modes", []))
    }

    speaker_options = AudioSpeakerCatalog().get_provider_options(provider_id) if provider_id else []
    if speaker_options:
        for field in ("audio_speaker", "tts_speaker", "realtime_speaker", "simultrans_speaker"):
            if field in schema:
                field_schema = dict(schema[field] or {})
                existing = field_schema.get("options") if isinstance(field_schema.get("options"), list) else []
                known = {str(item.get("value") or "") for item in existing if isinstance(item, dict)}
                field_schema["options"] = [*existing, *(item for item in speaker_options if item["value"] not in known)]
                schema[field] = field_schema

    for field in ("web_search", "thinking", "reasoning_effort", "reasoning_summary", "tools"):
        if field not in schema:
            continue
        field_schema = dict(schema.get(field) or {})
        feature = provider_features.get(field) if isinstance(provider_features, dict) else None
        if isinstance(feature, dict):
            field_schema["provider_feature"] = dict(feature)
            field_schema["description"] = provider_feature_description(field, feature)
            if field == "reasoning_effort" and feature.get("supported") is True:
                values = feature.get("values")
                if isinstance(values, list) and values:
                    field_schema["options"] = [
                        {
                            "value": str(value),
                            "label": "None" if str(value) == "none" else str(value),
                        }
                        for value in values
                        if str(value or "").strip()
                    ]
        schema[field] = field_schema

    terminal_keys = ("tools", "mcp_servers", "skills", "knowledge_ids", "plugins")
    ordered_schema = {
        key: value
        for key, value in schema.items()
        if key not in terminal_keys
    }
    for key in terminal_keys:
        if key in schema:
            ordered_schema[key] = schema[key]
    return ordered_schema


def provider_feature_description(field: str, feature: dict) -> str:
    supported = bool(feature.get("supported"))
    values = feature.get("values")
    allowed = (
        ", ".join(str(item) for item in values if str(item or "").strip())
        if isinstance(values, list)
        else ""
    )
    requires = str(feature.get("requires") or "").strip()
    if supported:
        suffix = f" Supported values: {allowed}." if allowed else ""
        return f"{field} is supported by the selected provider.{suffix}"
    if requires:
        return f"{field} is not available for this provider until {requires}."
    return f"{field} is not supported by the selected provider."
