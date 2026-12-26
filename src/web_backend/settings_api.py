from __future__ import annotations

import json
import os
from dataclasses import asdict

from fastapi import File, Form, HTTPException, UploadFile

from src import workspace_settings
from src.computer_use_settings import ComputerUseSettings, FILENAME as COMPUTER_USE_FILE, load_computer_use_settings
from src.local_model_bindings import model_path
from src.local_model_bindings import project_creation_fields, save_creation_fields, model_fields, validate_binding
from src.subagent_defaults import (
    load_subagent_defaults,
    save_subagent_defaults,
    validate_subagent_defaults,
)
from src.agent_creation_defaults import validate_agent_creation_defaults
from src.agent_groups.settings import GroupSettings, group_settings_path, read_group_settings
from src.board_layout_settings import normalize_board_layout_settings
from src.agent_panel_settings import normalize_agent_panel_settings
from src.work_alert_settings import normalize_work_alert_settings
from src.companion.companion_paths import companion_node_config_path
from src.config_loader import ConfigLoader
from src.long_term_memory.settings import MemorySettings
from src.context_compaction_settings import CompactionCatalog, RUNTIME_COMPACTION_FIELDS, compaction_catalog
from src.file_transaction import atomic_write_text
from src.project_process_environment import DEFAULT_NO_PROXY, read_project_proxy_settings
from src.provider_order import provider_ids_in_display_order
from src.provider_limits.provider_limit_view import read_current_provider_limits
from src.providers.provider_pressure import get_provider_pressure_manager
from src.runtime_events.event_config_store import event_config_path, load_or_create_event_config
from src.web_backend.theme_settings import (
    active_theme_preset_id,
    list_theme_presets,
    load_or_create_theme_config,
    load_theme_preset,
    save_theme_asset,
    save_theme_preset,
    theme_config_path,
    theme_image_response,
    validate_theme_config,
)
from src.tool.tool_stats_store import (
    clear_tool_stats as clear_tool_stats_store,
)

from .domain_base import DomainBase
from src.node_storage import runtime_paths
from .default_settings_storage import (
    default_agent_profile_warnings,
    defaults_with_memory_local_config,
    defaults_without_memory_local_config,
    memory_local_config_from_defaults,
)
from .provider_limit_update import prepare_provider_limit_update_plan
from .settings_maintenance import MemoryMaintenanceError, run_memory_maintenance
from .tool_stats_document import build_scoped_tool_failure_history, build_scoped_tool_stats_document
from .turn_audit_query import get_turn_audit, list_turn_audits


SETTINGS_SECTIONS = {
    "group": {"label": "Group", "filename": "group.json"},
    "toolsets": {"label": "Toolset", "filename": "toolsets.json"},
    "computer-use": {"label": "Computer Use", "filename": COMPUTER_USE_FILE},
    "model-provider": {
        "label": "modelProvider",
        "filename": "modelProvider.json",
    },
    "defaults": {
        "label": "Default settings",
        "filename": "config.json",
    },
    "companion": {
        "label": "Companion",
        "filename": "config.json",
    },
    "events": {
        "label": "Runtime Events",
        "filename": "events.json",
    },
    "theme": {
        "label": "Theme",
        "filename": "theme.json",
    },
}


class SettingsApiDomain(DomainBase):
    def _run_memory_maintenance(self, script_filename: str) -> dict:
        workspace_root = workspace_settings.get_workspace_root()
        script_path = os.path.join(workspace_root, script_filename)
        try:
            return run_memory_maintenance(
                script_path=script_path,
                workspace_root=workspace_root,
                memories_root=runtime_paths._get_graphs_dir(),
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"maintenance script not found: {exc}") from exc
        except MemoryMaintenanceError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    def _section_meta(self, section: str) -> dict:
        safe_section = str(section or "").strip()
        meta = SETTINGS_SECTIONS.get(safe_section)
        if meta is None:
            raise HTTPException(status_code=404, detail=f"unknown settings section: {safe_section}")
        return {"id": safe_section, **meta}

    def _settings_path(self, section: str) -> str:
        if section == "computer-use":
            return str(model_path(COMPUTER_USE_FILE))
        if section == "group":
            return str(group_settings_path())
        if section == "toolsets":
            from src.tool.toolset_registry import toolsets_path
            return toolsets_path()
        if section == "model-provider":
            explicit_path = str(os.environ.get(ConfigLoader.CONFIG_PATH_ENV) or "").strip()
            if explicit_path:
                return os.path.abspath(explicit_path)
            return os.path.join(workspace_settings.get_workspace_root(), "config", "modelProvider.json")
        if section == "defaults":
            explicit_path = str(os.environ.get(ConfigLoader.CONFIG_PATH_ENV) or "").strip()
            if explicit_path:
                return os.path.join(os.path.dirname(os.path.abspath(explicit_path)), "config.json")
            return workspace_settings.get_workspace_config_path()
        if section == "companion":
            return companion_node_config_path(runtime_paths._get_graphs_dir())
        if section == "events":
            return event_config_path()
        if section == "theme":
            return theme_config_path()
        raise HTTPException(status_code=404, detail=f"unknown settings section: {section}")

    def _settings_runtime_metadata(self, section: str, payload: dict) -> dict:
        if section == "computer-use":
            import sys
            from src.computer_use.fast_actor.runtime import resolve_default_fast_vision
            provider, model = resolve_default_fast_vision()
            mcp_cfg = payload.get("mcp") if isinstance(payload.get("mcp"), dict) else {}
            server_name = str(mcp_cfg.get("server_name") or "agentpark-computer-use")
            complex_cfg = payload.get("complex") if isinstance(payload.get("complex"), dict) else {}
            complex_server_name = str(complex_cfg.get("server_name") or "agentpark-computer-use-complex")
            ws_root = workspace_settings.get_workspace_root()
            return {
                "automatic_actor": {"provider_id": provider, "model": model},
                "mcp_endpoint": {
                    "server_name": server_name,
                    "command": sys.executable,
                    "args": ["-m", "src.computer_use.mcp"],
                    "cwd": ws_root,
                },
                "complex_mcp_endpoint": {
                    "server_name": complex_server_name,
                    "command": sys.executable,
                    "args": ["-m", "src.computer_use.complex_mcp"],
                    "cwd": ws_root,
                },
            }
        if section == "group":
            return {"group_defaults": GroupSettings().model_dump()}
        if section == "toolsets":
            from .toolset_settings import toolset_metadata
            return toolset_metadata()
        if section == "model-provider":
            return {"provider_ids": list(payload["providers"]),
                    "embedded_android": os.environ.get("AGENTPARK_ANDROID_APP") == "1"}
        if section != "defaults":
            return {}
        try:
            local_config = memory_local_config_from_defaults(payload)
            proxy_config = read_project_proxy_settings(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        configured_root = workspace_settings.resolve_memories_root(local_config)
        active_root = os.path.abspath(runtime_paths._get_graphs_dir())
        proxy_restart_required = False
        if "network" in payload:
            configured_http_proxy = proxy_config["http_proxy"]
            configured_no_proxy = proxy_config["no_proxy"]
            if configured_http_proxy and not configured_no_proxy:
                configured_no_proxy = DEFAULT_NO_PROXY
            active_http_proxy = str(os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or "")
            active_https_proxy = str(os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or "")
            active_no_proxy = str(os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "")
            proxy_restart_required = (
                configured_http_proxy != active_http_proxy
                or configured_http_proxy != active_https_proxy
                or configured_no_proxy != active_no_proxy
            )
        return {
            "long_term_memory_defaults": asdict(MemorySettings()),
            "conversation_context_defaults": CompactionCatalog().model_dump(),
            "restart_required": (
                os.path.normcase(configured_root) != os.path.normcase(active_root)
                or proxy_restart_required
            ),
            "runtime": {
                "active_memories_root": active_root,
                "configured_memories_root": configured_root,
            },
        }

    def _read_payload(self, path: str, section: str) -> tuple[str, dict, list[str]]:
        if section == "computer-use":
            try:
                data = load_computer_use_settings().model_dump()
            except (ValueError, OSError) as exc:
                raise HTTPException(status_code=500, detail=f"Cannot read Computer Use settings: {exc}") from exc
            return json.dumps(data, ensure_ascii=False, indent=2) + "\n", data, []
        if section == "group":
            try:
                payload = read_group_settings().model_dump()
            except (OSError, ValueError) as exc:
                raise HTTPException(status_code=500, detail=f"Group settings are invalid: {exc}") from exc
            return json.dumps(payload, ensure_ascii=False, indent=2) + "\n", payload, []
        if section == "toolsets":
            from .toolset_settings import read_toolsets
            payload = read_toolsets()
            return json.dumps(payload, ensure_ascii=False, indent=2) + "\n", payload, []
        if not os.path.isfile(path):
            if section == "events":
                payload = load_or_create_event_config()
                return json.dumps(payload, ensure_ascii=False, indent=2) + "\n", payload, []
            if section == "theme":
                payload = load_or_create_theme_config()
                return json.dumps(payload, ensure_ascii=False, indent=2) + "\n", payload, []
            if section == "defaults":
                try:
                    payload = workspace_settings.load_or_create_workspace_settings(path)
                except json.JSONDecodeError as exc:
                    raise HTTPException(status_code=500, detail=f"{section} settings JSON is invalid: {exc}") from exc
                except (OSError, ValueError) as exc:
                    raise HTTPException(status_code=500, detail=f"failed to initialize {section} settings: {exc}") from exc
                self._validate_payload(section, payload)
                return json.dumps(payload, ensure_ascii=False, indent=2) + "\n", payload, []
            if section == "model-provider":
                from src.file_transaction import run_with_interprocess_lock

                def load_or_create_providers() -> dict:
                    if not os.path.isfile(path):
                        initial = {"providers": {}}
                        atomic_write_text(path, json.dumps(initial, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                        return initial
                    with open(path, "r", encoding="utf-8") as handle:
                        return json.load(handle)

                try:
                    payload = run_with_interprocess_lock(path + ".lock", load_or_create_providers)
                except json.JSONDecodeError as exc:
                    raise HTTPException(status_code=500, detail=f"{section} settings JSON is invalid: {exc}") from exc
                except OSError as exc:
                    raise HTTPException(status_code=500, detail=f"failed to initialize {section} settings: {exc}") from exc
                self._validate_model_provider_structure(payload)
                warnings = self._model_provider_validation_warnings(payload)
                return json.dumps(payload, ensure_ascii=False, indent=2) + "\n", payload, warnings
            raise HTTPException(status_code=404, detail=f"{section} settings file not found: {path}")
        try:
            with open(path, "r", encoding="utf-8") as handle:
                content = handle.read()
            payload = json.loads(content)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=500, detail=f"{section} settings JSON is invalid: {exc}") from exc
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"failed to read {section} settings: {exc}") from exc
        warnings: list[str] = []
        if section == "events":
            if not isinstance(payload, dict):
                raise HTTPException(status_code=400, detail="events settings must be a top-level object")
        elif section == "model-provider":
            self._validate_model_provider_structure(payload)
            warnings = self._model_provider_validation_warnings(payload)
            try:
                provider_ids_in_display_order(payload, payload["providers"])
            except ValueError as exc:
                warnings.insert(0, str(exc))
        else:
            self._validate_payload(section, payload)
        return content, payload, warnings

    def _validate_model_provider_structure(self, payload: object) -> None:
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="model-provider settings must be a top-level object")
        if not isinstance(payload.get("providers"), dict):
            raise HTTPException(status_code=400, detail="modelProvider.json field 'providers' must be an object")

    def _model_provider_validation_warnings(self, payload: dict) -> list[str]:
        warnings: list[str] = []
        config_loader = ConfigLoader()
        for provider_id, provider in payload["providers"].items():
            if not str(provider_id or "").strip():
                warnings.append("provider id must be non-empty")
                continue
            if not isinstance(provider, dict):
                warnings.append(f"provider '{provider_id}' configuration must be an object")
                continue
            try:
                config_loader._validate_provider_config(str(provider_id), provider, require_api_key=False)
            except ValueError as exc:
                warnings.append(str(exc))
        return warnings

    def _parse_content(self, section: str, content: object) -> dict:
        if not isinstance(content, str):
            raise HTTPException(status_code=400, detail="content must be a JSON string")
        try:
            payload = json.loads(content)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail=f"{section} settings JSON is invalid: {exc}") from exc
        if section == "computer-use":
            try:
                return ComputerUseSettings.model_validate(payload).model_dump()
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        self._validate_payload(section, payload)
        if section == "group":
            return GroupSettings.model_validate(payload).model_dump()
        return payload

    def _validate_payload(self, section: str, payload: object) -> None:
        if section == "group":
            try:
                GroupSettings.model_validate(payload)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return
        if section == "toolsets":
            from .toolset_settings import validate_toolset_settings
            validate_toolset_settings(payload)
            return
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail=f"{section} settings must be a top-level object")
        if section == "model-provider":
            self._validate_model_provider_structure(payload)
            providers = payload["providers"]
            try:
                provider_ids_in_display_order(payload, providers)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            config_loader = ConfigLoader()
            for provider_id, provider in providers.items():
                if not str(provider_id or "").strip():
                    raise HTTPException(status_code=400, detail="provider id must be non-empty")
                if not isinstance(provider, dict):
                    raise HTTPException(
                        status_code=400,
                        detail=f"provider '{provider_id}' configuration must be an object",
                    )
                moved = RUNTIME_COMPACTION_FIELDS.intersection(provider)
                if moved:
                    raise HTTPException(status_code=400, detail=f"Provider '{provider_id}' 的压缩配置已移至系统设置的上下文压缩: {', '.join(sorted(moved))}")
                try:
                    config_loader._validate_provider_config(str(provider_id), provider, require_api_key=False)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
        elif section == "defaults":
            for key in (
                "server",
                "storage",
                "agentNode",
                "longTermMemory",
                "conversationContext",
                "graphRunner",
                "consoleCommand",
                "nodeMemory",
                "mcpServers",
                "network",
                "undo",
                "boardLayout",
            ):
                value = payload.get(key)
                if value is not None and not isinstance(value, dict):
                    raise HTTPException(status_code=400, detail=f"config.json field '{key}' must be an object")
            try:
                memory_local_config_from_defaults(payload)
                read_project_proxy_settings(payload)
                normalize_board_layout_settings(payload.get("boardLayout"))
                normalize_agent_panel_settings(payload.get("agentPanel"))
                normalize_work_alert_settings(payload.get("notifications"))
                MemorySettings.from_config(payload)
                compaction_catalog(payload)
                validate_binding(model_fields(validate_agent_creation_defaults(payload)))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            undo = payload.get("undo")
            if isinstance(undo, dict) and "maxSteps" in undo:
                max_steps = undo.get("maxSteps")
                if isinstance(max_steps, bool) or not isinstance(max_steps, int) or not 0 <= max_steps <= 100:
                    raise HTTPException(
                        status_code=400,
                        detail="config.json field 'undo.maxSteps' must be an integer between 0 and 100",
                    )
            agent_node = payload.get("agentNode")
            if isinstance(agent_node, dict):
                for bool_key in ("reviewNodeRunsWithCompanion", "reviseToolFailureMemoryWithCompanion"):
                    value = agent_node.get(bool_key)
                    if value is not None and not isinstance(value, bool):
                        raise HTTPException(
                            status_code=400,
                            detail=f"config.json field 'agentNode.{bool_key}' must be a boolean",
                        )
                if "subagentDefaults" in agent_node:
                    try:
                        agent_node["subagentDefaults"] = validate_subagent_defaults(agent_node.get("subagentDefaults"))
                    except ValueError as exc:
                        raise HTTPException(status_code=400, detail=str(exc)) from exc
        elif section == "companion":
            type_id = str(payload.get("type_id") or "agent_node").strip() or "agent_node"
            if type_id != "agent_node":
                raise HTTPException(status_code=400, detail="companion config field 'type_id' must be 'agent_node'")
            for key in ("provider_id", "model"):
                if key in payload and not isinstance(payload[key], str):
                    raise HTTPException(status_code=400, detail=f"companion config field '{key}' must be a string")
            for key in ("tools", "mcp_servers", "skills", "plugins"):
                value = payload.get(key)
                if value is not None and not isinstance(value, list):
                    raise HTTPException(status_code=400, detail=f"companion config field '{key}' must be a list")
            ui = payload.get("ui")
            if ui is not None and not isinstance(ui, dict):
                raise HTTPException(status_code=400, detail="companion config field 'ui' must be an object")
        elif section == "events":
            runtime_events = getattr(self.core, "runtime_events", None)
            registry = getattr(runtime_events, "registry", None)
            compile_config = getattr(registry, "compile", None)
            if callable(compile_config):
                try:
                    compile_config(payload, strict_sources=True)
                except Exception as exc:
                    errors = getattr(exc, "errors", None)
                    if isinstance(errors, list):
                        detail = "; ".join(
                            str(item.get("message") if isinstance(item, dict) else item)
                            for item in errors[:5]
                        )
                        raise HTTPException(status_code=400, detail=detail or "events config validation failed") from exc
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
        elif section == "theme":
            try:
                validate_theme_config(payload)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    def list_settings_sections(self):
        sections = []
        for section_id in SETTINGS_SECTIONS:
            meta = self._section_meta(section_id)
            sections.append(
                {
                    "id": meta["id"],
                    "label": meta["label"],
                    "path": self._settings_path(section_id),
                    "filename": meta["filename"],
                }
            )
        return {"sections": sections}

    def get_settings_section(self, section: str):
        meta = self._section_meta(section)
        path = self._settings_path(meta["id"])
        content, payload, warnings = self._read_payload(path, meta["id"])
        profile_warnings = []
        if meta["id"] == "companion":
            from src.companion.companion_config import COMPANION_LOCAL_FIELDS

            preset_fields = set(payload) - COMPANION_LOCAL_FIELDS
            if preset_fields:
                payload = {key: value for key, value in payload.items() if key in COMPANION_LOCAL_FIELDS}
                content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
                warnings.append(
                    "Companion contains inline Preset settings. Select a Preset and save to replace "
                    "those settings with the selected Preset; node identity and working path are preserved."
                )
        if meta["id"] == "defaults":
            creation = project_creation_fields()
            if creation or "creationDefaults" in payload.get("agentNode", {}):
                payload.setdefault("agentNode", {})["creationDefaults"] = creation
            subagent_defaults = load_subagent_defaults()
            if subagent_defaults or "subagentDefaults" in payload.get("agentNode", {}):
                payload.setdefault("agentNode", {})["subagentDefaults"] = subagent_defaults
            profile_warnings = default_agent_profile_warnings(payload)
            warnings.extend(warning.text() for warning in profile_warnings)
            try:
                local_config = workspace_settings.load_memory_local_config()
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                raise HTTPException(
                    status_code=500,
                    detail=f"memory local settings JSON is invalid: {exc}",
                ) from exc
            payload = defaults_with_memory_local_config(payload, local_config)
            content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        return {
            "section": meta["id"],
            "label": meta["label"],
            "path": path,
            "content": content,
            "data": payload,
            "warnings": warnings,
            "profile_warnings": profile_warnings,
            **self._settings_runtime_metadata(meta["id"], payload),
            **({"active_preset_id": active_theme_preset_id(), **list_theme_presets()} if meta["id"] == "theme" else {}),
        }

    def update_settings_section(self, section: str, payload: dict):
        meta = self._section_meta(section)
        path = self._settings_path(meta["id"])
        parsed = self._parse_content(meta["id"], (payload or {}).get("content"))
        if meta["id"] == "companion":
            from src.companion.companion_config import resolve_companion_config

            try:
                resolve_companion_config(parsed)
            except (ValueError, RuntimeError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        provider_limit_update_plan = None
        raw_provider_limit_copies = (payload or {}).get("provider_limit_copies")
        raw_provider_model_additions = (payload or {}).get("provider_model_additions")
        if raw_provider_limit_copies is not None or raw_provider_model_additions is not None:
            if meta["id"] != "model-provider":
                raise HTTPException(
                    status_code=400,
                    detail="provider limit updates are only valid for model-provider settings",
                )
            try:
                provider_limit_update_plan = prepare_provider_limit_update_plan(
                    raw_provider_limit_copies,
                    raw_provider_model_additions,
                    parsed["providers"],
                )
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        response_content = json.dumps(parsed, ensure_ascii=False, indent=2) + "\n"
        persisted = parsed
        warnings: list[str] = []
        profile_warnings = []
        if meta["id"] == "defaults":
            try:
                with open(path, encoding="utf-8") as handle:
                    previous = json.load(handle)
            except (FileNotFoundError, json.JSONDecodeError):
                # A new document can replace a missing or malformed one.
                previous = {}
            except OSError as exc:
                raise HTTPException(status_code=500, detail=f"failed to read defaults settings: {exc}") from exc
            try:
                profile_warnings = default_agent_profile_warnings(parsed, previous=previous if isinstance(previous, dict) else {})
                warnings = [warning.text() for warning in profile_warnings]
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            local_config = memory_local_config_from_defaults(parsed)
            persisted = defaults_without_memory_local_config(parsed)
            try:
                if "agentNode" in persisted:
                    persisted["agentNode"] = dict(persisted["agentNode"])
                    creation = persisted["agentNode"].pop("creationDefaults", None)
                    if creation is not None and creation != project_creation_fields():
                        save_creation_fields(creation)
                    subagent_cfg = persisted["agentNode"].pop("subagentDefaults", None)
                    if subagent_cfg is not None and subagent_cfg != load_subagent_defaults():
                        save_subagent_defaults(subagent_cfg)
                workspace_settings.save_memory_local_config(local_config)
            except OSError as exc:
                raise HTTPException(status_code=500, detail=f"failed to write local defaults: {exc}") from exc
        persisted_content = json.dumps(persisted, ensure_ascii=False, indent=2) + "\n"
        try:
            atomic_write_text(path, persisted_content, encoding="utf-8")
            if provider_limit_update_plan is not None and provider_limit_update_plan.content:
                atomic_write_text(
                    provider_limit_update_plan.path,
                    provider_limit_update_plan.content,
                    encoding="utf-8",
                )
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"failed to write {meta['id']} settings: {exc}") from exc
        return {
            "ok": True,
            "section": meta["id"],
            "label": meta["label"],
            "path": path,
            "content": response_content,
            "data": parsed,
            "warnings": warnings,
            "profile_warnings": profile_warnings,
            **(
                {
                    "provider_limit_update": {
                        "copied_targets": list(provider_limit_update_plan.copied_targets),
                        "added_models": [
                            {"provider_id": provider_id, "model_id": model_id}
                            for provider_id, model_id in provider_limit_update_plan.added_models
                        ],
                        "missing_sources": list(provider_limit_update_plan.missing_sources),
                    }
                }
                if provider_limit_update_plan is not None
                else {}
            ),
            **self._settings_runtime_metadata(meta["id"], parsed),
            **({"active_preset_id": active_theme_preset_id(), **list_theme_presets()} if meta["id"] == "theme" else {}),
        }

    def get_theme_image(self, asset_path: str, preset: str | None = None):
        return theme_image_response(asset_path, preset=preset)

    def list_theme_presets(self):
        return list_theme_presets()

    def load_theme_preset(self, payload: dict | None = None):
        preset_id = str((payload or {}).get("preset_id") or "").strip()
        try:
            data = load_theme_preset(preset_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        content = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        return {
            "ok": True,
            "section": "theme",
            "label": "Theme",
            "path": theme_config_path(),
            "content": content,
            "data": data,
            **list_theme_presets(),
        }

    def save_theme_preset(self, payload: dict | None = None):
        preset_id = str((payload or {}).get("preset_id") or "").strip()
        content = (payload or {}).get("content")
        if not isinstance(content, str):
            raise HTTPException(status_code=400, detail="content must be a JSON string")
        try:
            data = json.loads(content)
            data = save_theme_preset(preset_id, data)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail=f"theme preset JSON is invalid: {exc}") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "section": "theme",
            "label": "Theme",
            "path": theme_config_path(),
            "content": json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            "data": data,
            **list_theme_presets(),
        }

    def upload_theme_asset(self, file: UploadFile = File(...), preset_id: str = Form("")):
        try:
            return save_theme_asset(file, preset_id=preset_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"failed to save theme image: {exc}") from exc

    def get_provider_limits(self):
        try:
            return read_current_provider_limits()
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"failed to read provider limits: {exc}") from exc

    def get_provider_pressure(self):
        try:
            return {"ok": True, **get_provider_pressure_manager().snapshot()}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"failed to read provider pressure: {exc}") from exc

    def get_tool_stats(self, graph_id: str = "", scope_hours: int = 0):
        try:
            return build_scoped_tool_stats_document(graph_id=graph_id, scope_hours=scope_hours)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"failed to read tool stats: {exc}") from exc

    def get_tool_failure_history(self, tool_name: str, graph_id: str = "", scope_hours: int = 0):
        try:
            return build_scoped_tool_failure_history(
                tool_name,
                graph_id=graph_id,
                scope_hours=scope_hours,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"failed to read tool failure history: {exc}") from exc

    def list_turn_audits(
        self,
        start_date: str,
        end_date: str,
        graph_id: str = "",
        node_id: str = "",
    ):
        try:
            return list_turn_audits(
                start_date_text=start_date,
                end_date_text=end_date,
                graph_id=graph_id,
                node_id=node_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"failed to read turn audits: {exc}") from exc

    def get_turn_audit(self, trace_id: str, graph_id: str, node_id: str, session_id: str = "default"):
        try:
            return get_turn_audit(
                trace_id=trace_id,
                graph_id=graph_id,
                node_id=node_id,
                session_id=session_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"failed to read turn audit: {exc}") from exc

    def clear_tool_stats(self, graph_id: str = "", scope_hours: int = 0):
        try:
            clear_tool_stats_store()
            return {"ok": True, **build_scoped_tool_stats_document(graph_id=graph_id, scope_hours=scope_hours)}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"failed to clear tool stats: {exc}") from exc

    def clear_long_term_memory(self):
        from src.long_term_memory.lifecycle import clear_derived_memories
        from src.node_storage.runtime_paths import _get_graphs_dir
        return clear_derived_memories(_get_graphs_dir())

    def clear_logs(self):
        return self._run_memory_maintenance("ClearLog.bat")

    def start_provider_limit_tests(self, payload: dict | None = None):
        running = self.core.provider_limit_jobs.latest_running()
        if running is not None:
            return {"ok": True, "job": running, "result": self.core.provider_limit_jobs.read_result()}
        timeout_seconds = self._provider_limit_timeout(payload)
        try:
            job = self.core.provider_limit_jobs.start(timeout_seconds=timeout_seconds)
            return {"ok": True, "job": job, "result": self.core.provider_limit_jobs.read_result()}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"failed to start provider limit tests: {exc}") from exc

    def start_provider_model_discovery(self, payload: dict | None = None):
        timeout_seconds = self._provider_limit_timeout(payload)
        ids = (payload or {}).get("provider_ids")
        if ids is not None and (not isinstance(ids, list) or not ids or any(
            not isinstance(item, str) or not item.strip() for item in ids
        )):
            raise HTTPException(status_code=400, detail="provider_ids must be a non-empty list of provider IDs")
        scope = {"provider_ids": tuple(dict.fromkeys(item.strip() for item in ids))} if ids is not None else {}
        try:
            job = self.core.provider_limit_jobs.start_model_discovery(timeout_seconds=timeout_seconds, **scope)
            return {"ok": True, "job": job, "result": self.core.provider_limit_jobs.read_result()}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"failed to start provider model discovery: {exc}") from exc

    def get_provider_limit_test_job(self, job_id: str):
        job = self.core.provider_limit_jobs.get(job_id)
        if job.get("status") == "not_found":
            raise HTTPException(status_code=404, detail="provider limit test job not found")
        return {"ok": True, "job": job, "result": self.core.provider_limit_jobs.read_result()}

    def _provider_limit_timeout(self, payload: dict | None) -> float:
        raw_timeout = (payload or {}).get("timeout_seconds")
        try:
            timeout_seconds = float(raw_timeout) if raw_timeout not in {None, ""} else 30.0
        except Exception:
            raise HTTPException(status_code=400, detail="timeout_seconds must be a number")
        if timeout_seconds <= 0:
            raise HTTPException(status_code=400, detail="timeout_seconds must be greater than 0")
        return timeout_seconds

__all__ = ["SettingsApiDomain"]
