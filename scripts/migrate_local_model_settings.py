"""Move model choices from this installation's old settings into local files.

Run on the original workspace before replacing its presets with portable copies.
Only remove source values after persisting them. Existing local selections win.
"""
import json
from pathlib import Path

from src import workspace_settings
from src.file_transaction import atomic_write_text
from src.local_model_bindings import (
    MODEL_NODE_TYPES, PROJECT_FILE, expert_models, model_fields, model_path, project_creation_fields,
    portable_fields, save_creation_fields, save_expert_model,
)
from src.node_storage.profile_storage import validate_profile_id


def _write(path: Path, data: dict):
    atomic_write_text(str(path), json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def migrate() -> int:
    root = Path(workspace_settings.get_workspace_root())
    config = model_path("config.json")
    if config.exists():
        settings = json.loads(config.read_text(encoding="utf-8"))
        section = settings.get("agentNode", {})
        if "creationDefaults" in section:
            if not model_path(PROJECT_FILE).exists():
                save_creation_fields(section["creationDefaults"])
            elif section["creationDefaults"] != project_creation_fields():
                raise ValueError(f"Local creation defaults differ from {config}; both copies have been retained")
            del section["creationDefaults"]
            _write(config, settings)
    count = 0
    for path in sorted((root / "agent").glob("*.json")):
        profile = json.loads(path.read_text(encoding="utf-8"))
        if profile.get("node_type_id") not in MODEL_NODE_TYPES:
            continue
        profile_id = validate_profile_id(profile["id"])
        if profile_id != path.stem:
            raise ValueError(f"Profile ID does not match filename: {path}")
        fields = profile["fields"]
        binding = model_fields(fields)
        if binding:
            saved = expert_models().get(profile_id)
            if saved is None:
                save_expert_model(profile_id, binding)
            elif saved != binding:
                raise ValueError(f"Local model selection differs from {path}; both copies have been retained")
            profile["fields"] = portable_fields(fields)
            _write(path, profile)
            count += 1
    return count


if __name__ == "__main__":
    print(f"Migrated {migrate()} expert profiles.")
