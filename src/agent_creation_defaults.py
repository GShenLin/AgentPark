"""Workspace defaults copied into new Agent nodes, never into existing nodes."""
from copy import deepcopy
import math

from nodes.agent_node_contract import AGENT_CONFIG_DEFAULTS, AGENT_CONFIG_SCHEMA
from nodes.base_node import BaseNode


def validate_agent_creation_defaults(settings: dict) -> dict:
    section = settings.get("agentNode", {})
    if not isinstance(section, dict):
        raise ValueError("agentNode must be an object")
    fields = section.get("creationDefaults", {})
    if not isinstance(fields, dict):
        raise ValueError("agentNode.creationDefaults must be an object")
    schema = {**AGENT_CONFIG_SCHEMA, **BaseNode.common_config_schema}
    defaults = {**AGENT_CONFIG_DEFAULTS, **BaseNode.common_config_defaults}
    for key, value in fields.items():
        label = f"agentNode.creationDefaults.{key}"
        if key not in schema:
            raise ValueError(f"{label} is not an Agent configuration field")
        kind = schema[key].get("type")
        if kind == "boolean":
            valid = isinstance(value, bool)
        elif kind == "number":
            valid = value == "" or (type(value) in (int, float) and math.isfinite(value))
            if valid and value != "":
                valid = (value >= schema[key].get("min", -math.inf)
                         and value <= schema[key].get("max", math.inf))
        elif isinstance(defaults.get(key), list):
            valid = isinstance(value, list) and all(isinstance(item, str) for item in value)
        else:
            valid = isinstance(value, str)
        if not valid:
            raise ValueError(f"{label} has an invalid value for {kind}")
        options = schema[key].get("options")
        if kind == "select" and options:
            allowed = [item.get("value") if isinstance(item, dict) else item for item in options]
            if value not in allowed:
                raise ValueError(f"{label} must be one of {allowed}")
        if key in {"thinking", "web_search"} and value not in {"enabled", "disabled"}:
            raise ValueError(f"{label} must be enabled or disabled")
    return deepcopy(fields)
