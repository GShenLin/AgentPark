"""Expose managed and workspace skills to authorized Agent chat composers."""
import os
from pathlib import Path

from fastapi import HTTPException, Request

from src.skills.message_selection import SkillSelectionError, requested_skills
from src.skills.node_workspace import node_workspace_skill_root
from src.node_storage.node_config_service import node_config_service
from src.node_storage.node_session_store import SessionArchived, SessionNotFound, read_session, resolve_implicit_session, session_directory
from .request_access import has_owner_access
from .service_host import HostBoundService
from .shared import _read_json_dict


def read_skill_selection(message: dict) -> tuple[str, ...]:
    try:
        return requested_skills(message)
    except SkillSelectionError as exc:
        raise HTTPException(422, str(exc)) from exc


def validate_skill_selection(names: tuple[str, ...], *, type_id: str, access_role: object) -> None:
    if not names:
        return
    if access_role != "developer":
        raise HTTPException(403, "Explicit skill selection requires developer access.")
    if type_id != "agent_node":
        raise HTTPException(422, "Explicit skill selection is supported by Agent chat nodes only.")


def attach_node_skills(config_path: str, references: tuple[str, ...]) -> None:
    from nodes.agent_skill_loader import SKILL_NAME_LIST

    def attach(config: dict) -> None:
        if config.get("type_id") != "agent_node":
            raise SkillSelectionError("Only Agent nodes support attaching skills from chat.")
        current = SKILL_NAME_LIST.parse(config.get("skills"))
        # Knowledge is configured by mounting libraries, not by editing the skills list.
        merged = SKILL_NAME_LIST.parse([*current, *(ref for ref in references if ref != "knowledge")])
        if merged != current:
            config["skills"] = merged

    node_config_service.update(config_path, attach)


class NodeSkillSelection(HostBoundService):
    @staticmethod
    def _skill_requirements(config: dict, path: str, session_id: str, references: set[str]) -> dict[str, str]:
        from src.knowledge.node_access import effective_knowledge_ids
        from src.long_term_memory.service import node_memory_available
        from src.workspace_settings import get_workspace_root

        unavailable = {}
        if "knowledge" in references and not effective_knowledge_ids(
            Path(get_workspace_root()), config.get("knowledge_ids", []),
            node_id=config["node_id"], node_directory=Path(path).parent,
        ):
            unavailable["knowledge"] = "knowledge_required"
        if "node-memory" in references:
            session = read_session(path, session_id, active=True) if session_id else resolve_implicit_session(path)
            directory = None
            if not session["archived"] and not session.get("implicit_retired"):
                directory = str(session_directory(path, session["id"]))
            if not node_memory_available(directory, config["graph_id"], config["node_id"]):
                unavailable["node-memory"] = "memory_required"
        return unavailable

    def _node_skill_options(self, config: dict) -> list[dict[str, str]]:
        return self.core.skills_api.managed_skill_options(workspace_skill_root=node_workspace_skill_root(config))

    def validate_node_skill_selection(self, references: tuple[str, ...], config: dict, message: dict,
                                      path: str, session_id: str) -> None:
        from nodes.agent_node_modes import MODE_CHAT, resolve_input_support_mode
        from src.config_loader import ConfigLoader

        try:
            provider = ConfigLoader().get_provider_config(config.get("provider_id"))
            if resolve_input_support_mode(provider["supportmode"], message) != MODE_CHAT:
                raise ValueError("Explicit skill selection requires an Agent chat turn.")
            available = {skill["reference"] for skill in self._node_skill_options(config)}
            missing = [reference for reference in references if reference not in available]
            if missing:
                raise ValueError(f"Skills are not available on this node: {', '.join(missing)}")
            unavailable = self._skill_requirements(config, path, session_id, set(references))
            if "knowledge" in unavailable:
                raise ValueError("Mount a knowledge library before selecting the Knowledge skill.")
            if "node-memory" in unavailable:
                raise ValueError("Node memory is not available for this conversation.")
        except (SessionNotFound, SessionArchived):
            raise  # The queue entry points own session error responses.
        except (ValueError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc

    def list_node_skill_choices(self, node_id: str, graph_id: str = "", session_id: str = "",
                                request: Request = None):
        from nodes.agent_node_modes import MODE_CHAT
        from src.config_loader import ConfigLoader

        self.core.access_api.require_developer(request)
        graph = self.graph_runtime._sanitize_graph_id(graph_id)
        self.core.graph_api.require_graph_visible(graph, request)
        node = self.graph_runtime._resolve_existing_node_id(graph, node_id)
        self.core.node_ops.require_node_visible(node, graph, request)
        path = self.graph_runtime._node_config_path(node, graph)
        if not path or not os.path.isfile(path):
            raise HTTPException(404, "node instance not found")
        cfg = _read_json_dict(path)
        if cfg.get("type_id") != "agent_node":
            return {"skills": []}
        if session_id and not has_owner_access(request):
            raise HTTPException(403, "node sessions require owner access")
        if session_id:
            try:
                read_session(path, session_id, active=True)
            except SessionNotFound as exc:
                raise HTTPException(404, str(exc)) from exc
            except SessionArchived as exc:
                raise HTTPException(409, str(exc)) from exc
        try:
            if not cfg.get("provider_id"):
                raise ValueError("provider_id is required")
            provider = ConfigLoader().get_provider_config(cfg["provider_id"])
            if MODE_CHAT not in provider["supportmode"]:
                return {"skills": []}
            skills = self._node_skill_options({**cfg, "graph_id": graph})
            unavailable = self._skill_requirements(cfg, path, session_id, {skill["reference"] for skill in skills})
            return {"skills": [{**skill, "unavailable": unavailable[skill["reference"]]}
                               if skill["reference"] in unavailable else skill for skill in skills]}
        except (ValueError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc
