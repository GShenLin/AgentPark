import copy
from typing import Any

from src.local_model_bindings import MODEL_NODE_TYPES, model_fields
from src.node_storage.profile_storage import ProfileValidationError, validate_profile_folder


def profile_from_editor_payload(
    profile_id: str,
    existing: dict[str, Any],
    payload: dict[str, Any],
) -> dict[str, Any]:
    allowed_payload_keys = {"node_preset", "instruction", "system_prompt"}
    unknown_payload_keys = sorted(set(payload) - allowed_payload_keys)
    if unknown_payload_keys:
        raise ProfileValidationError(
            f"unknown editor payload fields: {', '.join(unknown_payload_keys)}"
        )

    node_preset = payload.get("node_preset")
    if not isinstance(node_preset, dict):
        raise ProfileValidationError("node_preset must be an object")
    allowed_profile_keys = {
        "name",
        "folder",
        "description",
        "node_type_id",
        "source_graph_id",
        "source_node_id",
        "node_name",
        "fields",
        "event_rules",
    }
    unknown_profile_keys = sorted(set(node_preset) - allowed_profile_keys)
    if unknown_profile_keys:
        raise ProfileValidationError(
            f"unknown node_preset fields: {', '.join(unknown_profile_keys)}"
        )

    name = str(node_preset.get("name") or "").strip()
    description = node_preset.get("description")
    node_type_id = str(node_preset.get("node_type_id") or "").strip()
    fields = node_preset.get("fields")
    event_rules = node_preset.get("event_rules", {})
    instruction = payload.get("instruction")
    system_prompt = payload.get("system_prompt")
    if not name:
        raise ProfileValidationError("node_preset.name is required")
    if description is not None and not isinstance(description, str):
        raise ProfileValidationError("node_preset.description must be a string")
    if not node_type_id:
        raise ProfileValidationError("node_preset.node_type_id is required")
    if not isinstance(fields, dict):
        raise ProfileValidationError("node_preset.fields must be an object")
    if node_type_id in MODEL_NODE_TYPES and model_fields(fields):
        raise ProfileValidationError("Configure model selections in local model settings")
    if "instruction" in fields or "system_prompt" in fields:
        raise ProfileValidationError(
            "instruction and system_prompt must use their dedicated editor fields"
        )
    if not isinstance(event_rules, dict):
        raise ProfileValidationError("node_preset.event_rules must be an object")
    if not isinstance(instruction, str):
        raise ProfileValidationError("instruction must be a string")
    if not isinstance(system_prompt, str):
        raise ProfileValidationError("system_prompt must be a string")

    next_fields = copy.deepcopy(fields)
    existing_fields = existing["fields"]
    for key, value in (("instruction", instruction), ("system_prompt", system_prompt)):
        if value or key in existing_fields:
            next_fields[key] = value
    next_profile: dict[str, Any] = {
        "id": profile_id,
        "name": name,
        "node_type_id": node_type_id,
        "fields": next_fields,
        "event_rules": copy.deepcopy(event_rules),
        "created_at": existing.get("created_at"),
    }
    if isinstance(description, str) and description.strip():
        next_profile["description"] = description.strip()
    folder = node_preset.get("folder", existing.get("folder"))
    if folder is not None:
        next_profile["folder"] = validate_profile_folder(folder)
    if "profile_metadata" in existing:
        next_profile["profile_metadata"] = copy.deepcopy(existing["profile_metadata"])
    for key in ("source_graph_id", "source_node_id", "node_name"):
        value = node_preset.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ProfileValidationError(f"node_preset.{key} must be a string")
        next_profile[key] = value
    return next_profile
