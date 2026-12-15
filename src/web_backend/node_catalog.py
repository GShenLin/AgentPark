import importlib
import os
import pkgutil

from fastapi import Request

from nodes.agent_node_modes import MODE_ORDER
from src.config_loader import ConfigLoader
from src.local_model_bindings import MODEL_NODE_TYPES, portable_fields, project_creation_fields
from src.harness.registry import HARNESS_NODE_TYPES, PROVIDER_HARNESS_NODE_TYPES
from src.provider_options import PROVIDER_VISIBILITY_CONTEXT_KEY
from src.skills.node_workspace import node_workspace_skill_root

from src.node_storage import runtime_paths
from .node_metadata_reader import NodeMetadataError
from .node_metadata_reader import load_node_instance
from .node_metadata_reader import read_node_internal_fields
from .node_metadata_reader import read_node_schema
from .service_host import HostBoundService
from .route_parser import NodeRouteParser
from .request_access import has_owner_access
from .shared import HTTPException, _list_node_metas, _read_json_dict, _read_node_capabilities


class NodeCatalog(HostBoundService):
    def list_tools(self):
        tools = []
        functions_dir = runtime_paths._get_functions_dir()
        try:
            if functions_dir and os.path.isdir(functions_dir):
                for filename in os.listdir(functions_dir):
                    if filename.endswith(".py") and filename != "__init__.py":
                        tools.append(filename[:-3])
            else:
                functions_pkg = importlib.import_module("functions")
                for mod in pkgutil.iter_modules(getattr(functions_pkg, "__path__", [])):
                    if mod.name != "__init__":
                        tools.append(mod.name)
            from src.tool.toolset_registry import load_toolset_config
            config = load_toolset_config()
            tools = sorted((set(tools) | set(config["toolsets"])) - set(config["deleted_toolsets"]))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"failed to list tools: {type(exc).__name__}: {exc}")
        return {"tools": tools}

    def list_nodes(self):
        nodes = _list_node_metas(runtime_paths._get_nodes_dir())
        if os.environ.get("AGENTPARK_ANDROID_APP") == "1":
            for node in nodes:
                if node["id"] in HARNESS_NODE_TYPES:
                    node["creation_requirement"] = "external_agent_runtime"
        return {"nodes": nodes}

    def get_node_template(
        self,
        type_id: str,
        provider_id: str = "",
        request: Request = None,
        node_id: str = "",
        graph_id: str = "",
        working_path: str | None = None,
        remote_enabled: bool | None = None,
        for_preset: bool = False,
        for_creation_defaults: bool = False,
    ):
        if not isinstance(type_id, str) or not type_id.strip():
            raise HTTPException(status_code=400, detail="type_id is required")

        safe_type_id = type_id.strip()
        try:
            node = load_node_instance(safe_type_id)
        except NodeMetadataError as exc:
            raise HTTPException(status_code=500, detail=str(exc))
        if node is None:
            raise HTTPException(status_code=404, detail="node type not found")

        cfg: dict = {
            "node_id": "template",
            "type_id": safe_type_id,
            "name": str(getattr(node, "name", type_id) or type_id),
            "graph_id": self.default_graph_id,
        }
        creation_defaults = {}
        if safe_type_id == "agent_node" and not node_id and not (for_preset or for_creation_defaults):
            creation_defaults = project_creation_fields()
            cfg.update(creation_defaults)
        context_overrides = {PROVIDER_VISIBILITY_CONTEXT_KEY: has_owner_access(request)}
        if (for_preset or for_creation_defaults) and safe_type_id == "agent_node":
            context_overrides["_edit_agent_preset"] = True
        requested_provider = bool(str(provider_id or "").strip())
        safe_provider_id = str(provider_id or cfg.get("provider_id") or "").strip()
        # The canvas may pass its preferred provider when opening any template.
        # ACP agents negotiate models with the target via configOptions.
        if requested_provider and (safe_type_id in MODEL_NODE_TYPES or "provider_id" in getattr(node, "config_schema", {})):
            cfg["provider_id"] = safe_provider_id
        if node_id and safe_type_id == "agent_node":
            node_context = self._agent_template_context(node_id, graph_id, working_path, remote_enabled, request)
            saved_provider_id = node_context.pop("provider_id")
            context_overrides.update(node_context)
            safe_provider_id = safe_provider_id or saved_provider_id
        if safe_type_id in MODEL_NODE_TYPES and safe_provider_id:
            provider_metadata = ConfigLoader().get_provider_catalog().get(safe_provider_id)
            if provider_metadata is None and requested_provider:
                raise HTTPException(
                    status_code=400,
                    detail=f"Provider {safe_provider_id!r} not found in configuration",
                )
            if provider_metadata is None:
                context_overrides["_edit_unbound_agent_fields"] = True
            else:
                support_modes = [mode for mode in provider_metadata["supportmode"] if mode in MODE_ORDER]
                if safe_type_id in PROVIDER_HARNESS_NODE_TYPES and "chat" not in support_modes:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Provider {safe_provider_id!r} does not declare chat support.",
                    )
                context_overrides["support_modes"] = support_modes
                context_overrides["provider_id"] = safe_provider_id
        try:
            self.graph_runtime._try_init_node_config(
                safe_type_id,
                cfg,
                self.default_graph_id,
                "template",
                context_overrides,
                node=node,
            )
        except NodeMetadataError as exc:
            raise HTTPException(status_code=500, detail=str(exc))
        context = self.graph_runtime._build_node_context(
            safe_type_id,
            self.default_graph_id,
            "template",
            cfg,
            context_overrides,
        )

        try:
            schema = read_node_schema(node, context)
            internal_fields = read_node_internal_fields(node, context)
        except NodeMetadataError as exc:
            raise HTTPException(status_code=500, detail=str(exc))
        fields: dict[str, object] = {}
        accepts, produces = _read_node_capabilities(node, None)

        for key, value in cfg.items():
            if (
                isinstance(key, str)
                and key.strip()
                and key not in self.reserved_node_fields
                and not key.startswith("_")
                and key not in internal_fields
            ):
                fields[key] = value

        if isinstance(schema, dict):
            for key in schema.keys():
                if isinstance(key, str) and key.strip() and key not in self.reserved_node_fields and key not in fields:
                    fields[key] = ""

        if for_preset and safe_type_id in MODEL_NODE_TYPES:
            fields = portable_fields(fields)
            schema = portable_fields(schema)
            if "voice" in schema:
                # A portable preset may name a voice without a local voice provider catalog.
                schema["voice"] = {**schema["voice"], "type": "string", "options": []}

        payload = {
            "type_id": safe_type_id,
            "name": str(getattr(node, "name", type_id) or type_id),
            "description": str(getattr(node, "description", "") or ""),
            "input_num": NodeRouteParser.parse_port_count(cfg.get("input_num"), default=1),
            "output_num": NodeRouteParser.parse_port_count(cfg.get("output_num"), default=1),
            "accepts": accepts,
            "produces": produces,
            "schema": schema,
            "fields": fields,
        }
        if safe_type_id == "agent_node":
            payload["support_modes"] = list(context_overrides.get("support_modes") or [])
            payload["creation_default_fields"] = list(creation_defaults)
        return payload

    def _agent_template_context(self, node_id: str, graph_id: str, working_path: str | None,
                                remote_enabled: bool | None, request: Request | None) -> dict:
        self.core.access_api.require_developer(request)
        graph = self.graph_runtime._sanitize_graph_id(graph_id)
        self.core.graph_api.require_graph_visible(graph, request)
        instance = self.graph_runtime._resolve_existing_node_id(graph, node_id)
        self.core.node_ops.require_node_visible(instance, graph, request)
        config_path = self.graph_runtime._node_config_path(instance, graph)
        if not config_path or not os.path.isfile(config_path):
            raise HTTPException(404, "node instance not found")
        config = _read_json_dict(config_path)
        if config.get("type_id") != "agent_node":
            raise HTTPException(422, "node type does not match template")
        # Resolve the editor's draft when present, otherwise use the saved workspace.
        workspace_config = {**config, "graph_id": graph}
        if working_path is not None:
            workspace_config["working_path"] = working_path
        if remote_enabled is not None:
            workspace_config["remote_enabled"] = remote_enabled
        try:
            root = node_workspace_skill_root(workspace_config)
        except (ValueError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"provider_id": str(config.get("provider_id") or "").strip(),
                "skills": config.get("skills", []), "_node_workspace_skill_root": root}
