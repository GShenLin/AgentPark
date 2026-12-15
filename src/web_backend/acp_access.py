"""Protect the workspace's model catalog and native ACP sessions at the web boundary."""
from fastapi import HTTPException, Request

from src.harness.registry import AGENTPARK_ACP
from .request_access import has_owner_access


def require_acp_catalog_access(target: object, request: Request | None) -> None:
    if target == AGENTPARK_ACP.id and not has_owner_access(request):
        raise HTTPException(403, "AgentPark ACP configuration and native sessions require workspace owner access.")


def require_acp_selection_access(fields: object, request: Request | None) -> None:
    # Covers both persistent node changes and ad hoc invocation contexts.
    config = fields.get("acp_config") if isinstance(fields, dict) else None
    if isinstance(config, dict):
        require_acp_catalog_access(config.get("target"), request)


def visible_acp_config(fields: dict, request: Request | None) -> dict:
    config = fields.get("acp_config")
    if isinstance(config, dict) and config.get("target") == AGENTPARK_ACP.id and not has_owner_access(request):
        return {**fields, "acp_config": {"target": AGENTPARK_ACP.id, "selections": {}}}
    return fields
