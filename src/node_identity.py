"""Node storage identity and human-readable display-name contract."""
from typing import Any


def validate_display_name(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("DisplayName must be a non-empty string")
    return value.strip()


def migrate_node_display_name(config: dict[str, Any]) -> None:
    """Convert the former name field at the config boundary."""
    if "DisplayName" not in config:
        if "name" not in config and "node_id" not in config:
            return
        config["DisplayName"] = config.get("name") or config.get("node_id")
    config["DisplayName"] = validate_display_name(config["DisplayName"])
    config.pop("name", None)
