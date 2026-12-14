"""Work completion alert preferences from workspace defaults and per-node overrides."""
from collections.abc import Mapping
from typing import Literal, TypedDict

from src import workspace_settings


CompletionSoundMode = Literal["mute", "unfocused", "always"]
CompletionPopupMode = Literal["inherit", "enabled", "disabled"]
COMPLETION_POPUP_MODES: tuple[CompletionPopupMode, ...] = ("inherit", "enabled", "disabled")


class WorkAlertSettings(TypedDict):
    completionSound: CompletionSoundMode
    completionPopup: bool


def normalize_work_alert_settings(value: object) -> WorkAlertSettings:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError("config.json field 'notifications' must be an object")
    mode = value.get("completionSound", "always")
    if not isinstance(mode, str) or mode not in {"mute", "unfocused", "always"}:
        raise ValueError("notifications.completionSound must be mute, unfocused or always")
    popup = value.get("completionPopup", True)
    if not isinstance(popup, bool):
        raise ValueError("notifications.completionPopup must be a boolean")
    return {"completionSound": mode, "completionPopup": popup}


def normalize_node_completion_popup(value: object) -> CompletionPopupMode:
    if value is None:
        return "inherit"
    if not isinstance(value, str) or value not in COMPLETION_POPUP_MODES:
        raise ValueError("completion_popup must be inherit, enabled or disabled")
    return value


def read_work_alert_settings() -> WorkAlertSettings:
    return normalize_work_alert_settings(workspace_settings.load_workspace_settings().get("notifications"))


def resolve_completion_popup_enabled(
    node_config: Mapping[str, object] | None,
    *,
    settings: WorkAlertSettings | None = None,
) -> bool:
    mode = normalize_node_completion_popup(
        node_config.get("completion_popup") if isinstance(node_config, Mapping) else None
    )
    if mode == "enabled":
        return True
    if mode == "disabled":
        return False
    effective = settings if settings is not None else read_work_alert_settings()
    return effective["completionPopup"]
