"""One-time relocation of Provider-owned compaction settings into workspace policy."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from shutil import copy2
from uuid import uuid4

from src.context_compaction_settings import (
    CompactionCatalog, RuntimeCompactionSettings, RUNTIME_COMPACTION_FIELDS,
)
from src.file_transaction import atomic_write_text, run_with_interprocess_lock
from src.provider_models import provider_model_ids


def migrate_compaction_files(workspace_path: Path, provider_path: Path, *, preferred_provider: str = "") -> list[str]:
    def migrate():
        providers_doc = json.loads(provider_path.read_text(encoding="utf-8"))
        if not isinstance(providers_doc, dict) or not isinstance(providers_doc.get("providers", {}), dict):
            raise ValueError(f"invalid Provider catalog: {provider_path}")
        providers = providers_doc.get("providers", {})
        if any(not isinstance(provider, dict) for provider in providers.values()):
            raise ValueError(f"Provider configurations must be objects: {provider_path}")
        legacy = {name: {key: value for key, value in provider.items() if key in RUNTIME_COMPACTION_FIELDS}
                  for name, provider in providers.items() if isinstance(provider, dict)
                  and RUNTIME_COMPACTION_FIELDS.intersection(provider)}
        if not legacy:
            return []
        workspace = json.loads(workspace_path.read_text(encoding="utf-8")) if workspace_path.exists() else {}
        if not isinstance(workspace, dict):
            raise ValueError(f"workspace settings must be an object: {workspace_path}")
        section = workspace.get("conversationContext", {})
        catalog = CompactionCatalog.model_validate(section)
        # An already-published workspace policy is authoritative, including recovery
        # after interruption between the workspace and Provider file replacements.
        if "runtime" not in section:
            runtime_by_provider = {name: RuntimeCompactionSettings.model_validate(value) for name, value in legacy.items()}
            if preferred_provider and preferred_provider not in runtime_by_provider:
                raise ValueError(f"压缩迁移指定的供应商不存在或没有旧压缩配置: {preferred_provider}")
            default_runtime = runtime_by_provider.get(preferred_provider)
            signatures = {value.model_dump_json() for value in runtime_by_provider.values()}
            if default_runtime is None:
                default_runtime = (next(iter(runtime_by_provider.values())) if len(signatures) == 1
                                   else RuntimeCompactionSettings())
            by_model: dict[str, tuple[str, RuntimeCompactionSettings]] = {}
            for name, runtime in runtime_by_provider.items():
                for model_id in provider_model_ids(providers[name]):
                    previous = by_model.get(model_id)
                    if previous and previous[1] != runtime:
                        if preferred_provider not in {previous[0], name}:
                            raise ValueError(f"模型 {model_id} 的旧压缩配置冲突: {previous[0]}, {name}; 请指定 preferred_provider")
                        if name != preferred_provider:
                            continue
                    by_model[model_id] = name, runtime
            root = catalog.model_dump()
            root["runtime"] = default_runtime.model_dump()
            grouped: dict[str, dict] = {}
            for model_id, (name, runtime) in by_model.items():
                if runtime == default_runtime:
                    continue
                signature = runtime.model_dump_json()
                entry = grouped.setdefault(signature, {
                    "id": uuid4().hex, "name": f"迁移自 {name}", "model_ids": [],
                    "policy": {**catalog.history_fields(), "runtime": runtime.model_dump()},
                })
                entry["model_ids"].append(model_id)
            root["overrides"].extend(grouped.values())
            workspace["conversationContext"] = CompactionCatalog.model_validate(root).model_dump()
        else:
            workspace["conversationContext"] = catalog.model_dump()
        for provider in providers.values():
            if isinstance(provider, dict):
                for key in RUNTIME_COMPACTION_FIELDS:
                    provider.pop(key, None)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backups = []
        for path in (workspace_path, provider_path):
            if path.exists():
                backup = path.with_name(f"{path.name}.before-context-compaction-{stamp}")
                copy2(path, backup)
                backups.append(str(backup))
        old_workspace = workspace_path.read_text(encoding="utf-8") if workspace_path.exists() else None
        atomic_write_text(str(workspace_path), json.dumps(workspace, ensure_ascii=False, indent=2) + "\n", durable=True)
        try:
            atomic_write_text(str(provider_path), json.dumps(providers_doc, ensure_ascii=False, indent=2) + "\n", durable=True)
        except OSError:
            if old_workspace is None:
                workspace_path.unlink()
            else:
                atomic_write_text(str(workspace_path), old_workspace, durable=True)
            raise
        return backups

    return run_with_interprocess_lock(str(workspace_path) + ".compaction.lock", migrate)


def migrate_workspace_compaction() -> list[str]:
    from src.config_loader import ConfigLoader
    loader = ConfigLoader()
    provider_path = Path(loader.get_provider_config_path(initialize=True))
    workspace_path = Path(loader._resolve_workspace_config_path(str(provider_path)) or provider_path.with_name("config.json"))
    choice_path = workspace_path.with_name(".context-compaction-migration.json")
    choice = json.loads(choice_path.read_text(encoding="utf-8")) if choice_path.exists() else {}
    if choice_path.exists() and (not isinstance(choice, dict) or set(choice) != {"preferred_provider"}
                                 or not isinstance(choice["preferred_provider"], str)):
        raise ValueError(f"invalid compaction migration decision: {choice_path}")
    backups = migrate_compaction_files(workspace_path, provider_path, preferred_provider=choice.get("preferred_provider", ""))
    choice_path.unlink(missing_ok=True)
    return backups
