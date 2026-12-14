from __future__ import annotations

from dataclasses import dataclass

from src import workspace_settings
from src.agent_profile_inference import AgentProfileUnavailable, resolve_agent_profile_inference
from src.conversation_context.settings import ConversationSettings
from src.context_compaction_settings import compaction_catalog
from src.long_term_memory.settings import MemorySettings


def _default_agent_profile_references(payload: dict) -> dict[str, str]:
    references = {}
    for section, key, default in (
        ("conversationContext", "profile_id", ConversationSettings.profile_id),
        ("longTermMemory", "extract_profile_id", MemorySettings.extract_profile_id),
        ("longTermMemory", "consolidation_profile_id", MemorySettings.consolidation_profile_id),
    ):
        settings = payload.get(section)
        references[f"{section}.{key}"] = settings.get(key, default) if isinstance(settings, dict) else default
    for entry in compaction_catalog(payload).overrides:
        references[f"conversationContext.overrides.{entry.id}.profile_id"] = entry.policy.profile_id
    return references


@dataclass(frozen=True)
class DefaultProfileWarning:
    field: str
    zh: str
    en: str

    def text(self) -> str:
        return f"{self.field}：{self.zh}"


def default_agent_profile_warnings(payload: dict, *, previous: dict | None = None) -> list[DefaultProfileWarning]:
    """Report broken references and reject only newly selected unusable profiles on save."""
    previous_references = _default_agent_profile_references(previous) if previous is not None else None
    warnings = []
    for field, profile_id in _default_agent_profile_references(payload).items():
        if not profile_id.strip():
            continue
        try:
            resolve_agent_profile_inference(profile_id, creation=payload.get("agentNode", {}).get("creationDefaults"))
        except AgentProfileUnavailable as exc:
            warning = DefaultProfileWarning(field, f"预设「{profile_id}」不可用。{exc.settings_message}",
                                            f"Preset '{profile_id}' is unavailable: {exc}")
            if previous_references is not None and previous_references.get(field) != profile_id:
                raise ValueError(warning.text()) from exc
            warnings.append(warning)
    return warnings


def memory_local_config_from_defaults(payload: dict) -> dict:
    storage = payload.get("storage")
    if storage is None:
        return {}
    if not isinstance(storage, dict):
        raise ValueError("config.json field 'storage' must be an object")
    local_config = {}
    if "memoriesPath" in storage:
        local_config["memoriesPath"] = storage["memoriesPath"]
    return workspace_settings.validate_memory_local_config(local_config)


def defaults_without_memory_local_config(payload: dict) -> dict:
    defaults = dict(payload)
    storage = defaults.get("storage")
    if not isinstance(storage, dict):
        return defaults
    persisted_storage = dict(storage)
    persisted_storage.pop("memoriesPath", None)
    if persisted_storage:
        defaults["storage"] = persisted_storage
    else:
        defaults.pop("storage", None)
    return defaults


def defaults_with_memory_local_config(payload: dict, local_config: dict) -> dict:
    defaults = defaults_without_memory_local_config(payload)
    memories_path = local_config.get("memoriesPath")
    if memories_path is None:
        return defaults
    storage = defaults.get("storage")
    merged_storage = dict(storage) if isinstance(storage, dict) else {}
    merged_storage["memoriesPath"] = memories_path
    defaults["storage"] = merged_storage
    return defaults
