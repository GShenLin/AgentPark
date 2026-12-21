"""Persistent node config schema, migrations, and field validation."""
from typing import Any

from src.node_identity import migrate_node_display_name, validate_display_name
from .node_config_errors import NodeConfigFormatError


CAPABILITY_FIELDS = {
    "tools": "tool",
    "mcp_servers": "mcp",
    "skills": "skill",
    "plugins": "plugin",
}
NODE_CONFIG_SCHEMA_VERSION = 2

RESERVED_NODE_CONFIG_FIELDS = {
    "schemaVersion",
    "node_id",
    "type_id",
    "name",
    "DisplayName",
    "graph_id",
    "private",
    "state",
    "ui",
    "pending",
    "pending_count",
    "inflight",
    "inflight_sessions",
    "inflight_at",
    "_stop_requested",
    "schema",
    "last_message",
    "last_output_resources",
    "last_runtime_event",
    "runtime_events",
    "runtime_tool_calls",
    "node_event_seq",
    "last_run_at",
    "completed_requests",
    "last_completed_request",
    "input_num",
    "output_num",
}


def migrate_node_config(payload: dict[str, Any], config_path: str) -> dict[str, Any]:
    version = payload.get("schemaVersion")
    if version is None:
        version = 1
    if isinstance(version, bool) or not isinstance(version, int):
        raise NodeConfigFormatError(f"node config schemaVersion must be an integer: {config_path}")
    if version < 1:
        raise NodeConfigFormatError(f"node config schemaVersion must be >= 1: {config_path}")
    if version > NODE_CONFIG_SCHEMA_VERSION:
        raise NodeConfigFormatError(
            f"unsupported node config schemaVersion {version}; runtime supports {NODE_CONFIG_SCHEMA_VERSION}: {config_path}"
        )
    payload = dict(payload)
    # The original built-in ACP picker stored its default as a redundant
    # selection. Retire just this marker without resetting any model controls.
    acp = payload.get("acp_config")
    if payload.get("type_id") == "acp_agent_node" and isinstance(acp, dict) and acp.get("target") == "agentpark":
        selections = acp.get("selections")
        if isinstance(selections, dict) and selections.get("agent") == "new":
            payload["acp_config"] = {**acp, "selections": {k: v for k, v in selections.items() if k != "agent"}}
    if payload.get("type_id") == "acp_agent_node" and "connect_agentpark_mcp" in payload:
        legacy_connect = payload.pop("connect_agentpark_mcp")
        if legacy_connect is True:
            existing = payload.get("mcp_servers")
            merged = list(existing) if isinstance(existing, list) else []
            if "agentpark" not in merged:
                merged.insert(0, "agentpark")
            payload["mcp_servers"] = merged
    try:
        migrate_node_display_name(payload)
    except ValueError as exc:
        raise NodeConfigFormatError(f"{exc}: {config_path}") from exc
    payload["schemaVersion"] = NODE_CONFIG_SCHEMA_VERSION
    return payload


def validate_node_config_fields(config: dict[str, Any], config_path: str) -> None:
    if "DisplayName" in config:
        try:
            validate_display_name(config["DisplayName"])
        except ValueError as exc:
            raise NodeConfigFormatError(f"{exc}: {config_path}") from exc
    if "knowledge_ids" in config:
        from src.knowledge_contracts import knowledge_ids
        try:
            knowledge_ids(config["knowledge_ids"])
        except ValueError as exc:
            raise NodeConfigFormatError(f"{exc}: {config_path}") from exc
    if "completion_popup" in config:
        from src.work_alert_settings import normalize_node_completion_popup
        try:
            normalize_node_completion_popup(config["completion_popup"])
        except ValueError as exc:
            raise NodeConfigFormatError(f"{exc}: {config_path}") from exc
    for field in CAPABILITY_FIELDS:
        value = config.get(field)
        if value in (None, ""):
            continue
        if not isinstance(value, list):
            raise NodeConfigFormatError(f"node config field {field} must be a list: {config_path}")
        for item in value:
            if not isinstance(item, str):
                raise NodeConfigFormatError(
                    f"node config field {field} must contain only strings: {config_path}"
                )
