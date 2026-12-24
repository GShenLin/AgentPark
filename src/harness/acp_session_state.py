"""Live and persisted ACP v1 per-session metadata (controls, commands, session info)."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

from .acp_controls import controls as parse_controls, normalize_available_commands
from .acp_tool_state import validate_terminal_ids
from .adapters.cli_session import write_json
from .registry import AGENTPARK_ACP

SESSION_META_FILENAME = "session_meta.json"
DISCOVERY_CACHE_FILENAME = "discovery_cache.json"


def normalize_pending_tools(raw_tools: object) -> dict[str, dict[str, Any]]:
    if not isinstance(raw_tools, dict):
        return {}
    normalized: dict[str, dict[str, Any]] = {}
    for raw_call_id, raw_info in raw_tools.items():
        if not isinstance(raw_call_id, str) or not raw_call_id.strip():
            continue
        if not isinstance(raw_info, dict):
            continue
        name = str(raw_info.get("name") or "").strip()
        if not name:
            continue
        entry: dict[str, Any] = {"name": name}
        if "arguments" in raw_info:
            entry["arguments"] = raw_info["arguments"]
        if raw_info.get("background") is True:
            entry["background"] = True
        if "terminal_ids" in raw_info:
            entry["terminal_ids"] = validate_terminal_ids(raw_info["terminal_ids"])
        normalized[raw_call_id.strip()] = entry
    return normalized


def load_session_meta(state_dir: Path) -> dict[str, Any]:
    path = Path(state_dir) / SESSION_META_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"ACP session metadata must be an object: {path}")
    return data


def load_discovery_cache(
    cache_dir: Path,
    target_id: str,
    selections: dict[str, Any],
) -> dict[str, Any] | None:
    path = Path(cache_dir) / DISCOVERY_CACHE_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict):
        raise ValueError(f"ACP discovery cache must be an object: {path}")
    if data.get("target_id") != target_id or data.get("selections") != selections:
        return None
    if not isinstance(data.get("controls"), list) or not isinstance(data.get("commands"), list):
        return None
    return {
        "target_id": target_id,
        "selections": dict(selections),
        "protocol_version": int(data.get("protocol_version") or 1),
        "capabilities": dict(data.get("capabilities") or {}),
        "steering_supported": data.get("steering_supported") is True,
        "controls": [dict(item) for item in data["controls"] if isinstance(item, dict)],
        "commands": normalize_available_commands(data["commands"]),
    }


def save_discovery_cache(
    cache_dir: Path,
    target_id: str,
    selections: dict[str, Any],
    discovered: dict[str, Any],
) -> dict[str, Any]:
    target_dir = Path(cache_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "target_id": target_id,
        "selections": dict(selections),
        "protocol_version": int(discovered.get("protocol_version") or 1),
        "capabilities": dict(discovered.get("capabilities") or {}),
        "steering_supported": discovered.get("steering_supported") is True,
        "controls": [dict(item) for item in (discovered.get("controls") or []) if isinstance(item, dict)],
        "commands": normalize_available_commands(discovered.get("commands")),
    }
    write_json(target_dir / DISCOVERY_CACHE_FILENAME, payload)
    return payload


@dataclass
class AcpSessionState:
    target_id: str
    session_id: str
    protocol_version: int = 1
    capabilities: dict[str, Any] = field(default_factory=dict)
    steering_supported: bool = False
    controls: list[dict[str, Any]] = field(default_factory=list)
    commands: list[dict[str, str]] = field(default_factory=list)
    session_info: dict[str, Any] = field(default_factory=dict)
    selections: dict[str, Any] = field(default_factory=dict)
    pending_tools: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Track the node's configured acp_config.selections baseline separately from
    # session selections so explicit node config edits replace stale session
    # state, while unchanged sessions preserve per-session overrides (and native
    # AgentPark sessions own their live control values).
    node_selections: dict[str, str | bool] | None = None

    def __post_init__(self) -> None:
        self._sync_selections_from_controls()

    def _sync_selections_from_controls(self) -> None:
        if self.target_id == AGENTPARK_ACP.id:
            if self.node_selections is not None:
                self.selections = {item["id"]: item["current"] for item in self.controls}
            return
        if not self.selections or not self.controls:
            return
        by_id = {item["id"]: item for item in self.controls if isinstance(item, dict) and "id" in item}
        if not by_id:
            return
        reconciled: dict[str, Any] = {}
        for key, value in self.selections.items():
            control = by_id.get(key)
            if control is None:
                continue
            reconciled[key] = control["current"] if "current" in control else value
        self.selections = reconciled

    def apply_control_result(self, controls: list[dict], config_id: str, value: object) -> None:
        self.controls = controls
        if self.target_id != AGENTPARK_ACP.id:
            self.selections[config_id] = value
        self._sync_selections_from_controls()

    def set_pending_tools(self, raw_tools: object) -> bool:
        normalized = normalize_pending_tools(raw_tools)
        if normalized == self.pending_tools:
            return False
        self.pending_tools = normalized
        return True

    def apply_update(self, kind: str, update: dict[str, Any]) -> bool:
        if kind == "config_option_update":
            parsed = parse_controls({"configOptions": update.get("configOptions", [])})
            mode_fallback = next(
                (item for item in self.controls if item.get("setter") == "set_mode" and item["id"] not in parsed),
                None,
            )
            next_controls = list(parsed.values())
            if mode_fallback is not None:
                next_controls.append(dict(mode_fallback))
            self.controls = next_controls
            self._sync_selections_from_controls()
            return True
        if kind == "current_mode_update":
            mode_id = str(update.get("currentModeId") or "").strip()
            if not mode_id:
                return False
            for control in self.controls:
                if control.get("id") == "mode" or control.get("setter") == "set_mode":
                    control["current"] = mode_id
            self.session_info["current_mode_id"] = mode_id
            self._sync_selections_from_controls()
            return True
        if kind == "available_commands_update":
            self.commands = normalize_available_commands(update.get("availableCommands"))
            return True
        if kind == "session_info_update":
            title = update.get("title")
            updated_at = update.get("updatedAt") or update.get("updated_at")
            changed = False
            if isinstance(title, str) and title.strip():
                self.session_info["title"] = title.strip()
                changed = True
            if isinstance(updated_at, str) and updated_at.strip():
                self.session_info["updated_at"] = updated_at.strip()
                changed = True
            return changed
        return False

    def persisted_dict(self) -> dict[str, Any]:
        metadata = self.to_dict()
        if self.node_selections is not None:
            metadata["node_selections"] = dict(self.node_selections)
        return metadata

    def save(self, state_dir: Path) -> None:
        state_dir.mkdir(parents=True, exist_ok=True)
        write_json(state_dir / SESSION_META_FILENAME, self.persisted_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id,
            "session_id": self.session_id,
            "protocol_version": int(self.protocol_version or 1),
            "capabilities": dict(self.capabilities),
            "steering_supported": bool(self.steering_supported),
            "controls": [dict(item) for item in self.controls],
            "commands": [dict(item) for item in self.commands],
            "session_info": dict(self.session_info),
            "selections": dict(self.selections),
            "pending_tools": normalize_pending_tools(self.pending_tools),
        }


def session_supports_steering(session_dir: str | Path, config: dict) -> bool:
    if config.get("type_id") != "acp_agent_node":
        return False
    from .acp_targets import DEFAULT_CONFIG, parse_config
    from .process_manager import HarnessProcesses
    from .session_state import peek_state_directory

    adapter = HarnessProcesses.instance().peek_adapter(str(session_dir))
    if adapter is not None and getattr(adapter, "session_state", None) is not None:
        return bool(adapter.session_state.steering_supported)

    raw_acp_config = config.get("acp_config")
    try:
        target_id, _ = parse_config(raw_acp_config if raw_acp_config is not None else DEFAULT_CONFIG)
    except ValueError:
        return False
    state_dir = peek_state_directory(Path(session_dir).resolve() / ".harness" / "acp_agent" / target_id)
    if state_dir is None:
        return False
    meta = load_session_meta(state_dir)
    return meta.get("steering_supported") is True
