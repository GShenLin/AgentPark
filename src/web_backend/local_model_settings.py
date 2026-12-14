"""Edit per-expert bindings separately from the shareable profile catalog."""
from fastapi import HTTPException

from src.config_loader import ConfigLoader
from src.local_model_bindings import (
    MODEL_FIELDS, MODEL_NODE_TYPES, expert_models, project_model, save_expert_model, validate_binding,
)
from src.node_storage.profile_storage import AGENT_PROFILE_DIR, get_profile, profile_category_dir, validate_profile_id
from src.provider_models import resolve_provider_model


def get_local_model_settings():
    return {"experts": expert_models(), "default": project_model(), "fields": sorted(MODEL_FIELDS)}


def set_expert_model(profile_id: str, payload: dict):
    try:
        safe_id = validate_profile_id(profile_id)
        binding = validate_binding(payload)
        profile = get_profile(profile_category_dir(AGENT_PROFILE_DIR), safe_id)
        if profile is None:
            raise HTTPException(404, "Expert profile not found")
        if profile.get("node_type_id") not in MODEL_NODE_TYPES:
            raise ValueError("This profile does not select a model provider")
        provider_id = binding.get("provider_id")
        if provider_id:
            provider = ConfigLoader().get_provider_catalog().get(provider_id)
            if provider is None:
                raise ValueError(f"Provider '{provider_id}' is not configured")
            resolve_provider_model({**provider, "id": provider_id}, binding.get("model"))
        save_expert_model(safe_id, binding)
        return binding
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
