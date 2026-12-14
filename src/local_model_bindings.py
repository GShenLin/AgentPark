"""Machine-local model choices for portable expert profiles and new Agent nodes."""
from __future__ import annotations

import json
import os
from pathlib import Path

from src import workspace_settings
from src.agent_creation_defaults import validate_agent_creation_defaults
from src.config_loader import ConfigLoader
from src.file_transaction import atomic_write_text, run_with_interprocess_lock
from src.harness.registry import PROVIDER_HARNESS_NODE_TYPES

MODEL_NODE_TYPES = {"agent_node"} | PROVIDER_HARNESS_NODE_TYPES
MODEL_FIELDS = frozenset({
    "provider_id", "model", "voice_provider_id", "voice_model",
    "audio_model", "tts_model", "asr_model_name", "realtime_model", "native_model",
})
PROJECT_FILE = "agent-creation-defaults.local.json"
EXPERT_FILE = "expert-models.local.json"


def model_path(filename: str) -> Path:
    provider_path = os.environ.get(ConfigLoader.CONFIG_PATH_ENV, "").strip()
    directory = Path(provider_path).resolve().parent if provider_path else Path(workspace_settings.get_workspace_root(), "config")
    return directory / filename


def model_fields(fields: dict) -> dict:
    return {key: value for key, value in fields.items() if key in MODEL_FIELDS}


def portable_fields(fields: dict) -> dict:
    return {key: value for key, value in fields.items() if key not in MODEL_FIELDS}


def portable_profile(profile: dict) -> dict:
    if profile.get("node_type_id") in MODEL_NODE_TYPES and isinstance(profile.get("fields"), dict):
        return {**profile, "fields": portable_fields(profile["fields"])}
    return profile


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise ValueError(f"{path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} must contain an object")
    return data


def validate_binding(data: dict) -> dict:
    if not isinstance(data, dict) or set(data) - MODEL_FIELDS:
        raise ValueError("Expected a local model settings object containing only model fields")
    if any(not isinstance(v, str) for v in data.values()):
        raise ValueError("Local model IDs must be strings")
    if data.get("model") and not data.get("provider_id", "").strip():
        raise ValueError("A model ID requires a provider ID")
    return {key: value.strip() for key, value in data.items()}


def project_creation_fields() -> dict:
    return validate_agent_creation_defaults({"agentNode": {"creationDefaults": _read(model_path(PROJECT_FILE))}})


def project_model() -> dict:
    return validate_binding(model_fields(project_creation_fields()))


def expert_models() -> dict[str, dict]:
    return {key: validate_binding(value) for key, value in _read(model_path(EXPERT_FILE)).items()}


def effective_model(profile_id: str, creation: dict | None = None) -> dict:
    base = project_model() if creation is None else validate_binding(model_fields(creation))
    special = expert_models().get(profile_id, {})
    # A model belongs to its provider. A provider-only override uses that
    # provider's configured default and cannot inherit a different provider's ID.
    if not special.get("provider_id"):
        special = {k: v for k, v in special.items() if k not in {"provider_id", "model"}}
    else:
        base["model"] = ""
    if "voice_provider_id" in special:
        base["voice_model"] = ""
    return {**base, **special}


def _write(path: Path, data: dict) -> None:
    atomic_write_text(str(path), json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def save_creation_fields(data: dict) -> None:
    validated = validate_agent_creation_defaults({"agentNode": {"creationDefaults": data}})
    validate_binding(model_fields(validated))
    _write(model_path(PROJECT_FILE), validated)


def save_expert_model(profile_id: str, data: dict) -> None:
    validated = validate_binding(data)
    path = model_path(EXPERT_FILE)

    def update():
        entries = expert_models()
        if validated:
            entries[profile_id] = validated
        else:
            entries.pop(profile_id, None)
        _write(path, entries)

    run_with_interprocess_lock(str(path) + ".lock", update)


def runtime_profile_fields(profile: dict, creation: dict | None = None) -> dict:
    fields = profile["fields"]
    if profile.get("node_type_id") not in MODEL_NODE_TYPES:
        return dict(fields)
    binding = effective_model(profile["id"], creation)
    if profile["node_type_id"] != "agent_node":
        binding = {k: v for k, v in binding.items() if k in {"provider_id", "model", "native_model"}}
    return {"provider_id": "", "model": "", **portable_fields(fields), **binding}
