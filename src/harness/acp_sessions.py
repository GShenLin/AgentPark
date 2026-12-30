"""Session-level ACP v1/v2 protocol helpers: workspace lookup, fork, list, and load replay."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from src.mcp.harness_bridge import build_acp_mcp_servers
from src.message_protocol import normalize_envelope
from src.remote_workspace.routing import remote_workspace_enabled
from .acp_client import AcpClient, AcpRemoteError
from .acp_content import acp_content_to_output
from .acp_controls import controls, initialize, supports_steering
from .acp_events import AcpEvents
from .acp_protocol import (
    ACP_PROTOCOL_V1,
    ACP_PROTOCOL_V2,
    extract_mcp_capabilities,
    supports_session_fork,
    supports_session_list,
    supports_session_load,
    supports_session_read_meta,
    supports_session_resume,
)
from .acp_session_state import AcpSessionState, SESSION_META_FILENAME, load_session_meta

BRANCH_SELECTIONS_FILENAME = "branch_selections.json"
from .acp_targets import DEFAULT_CONFIG, TARGETS, parse_config
from .adapters.cli_session import string_field, write_json
from .config import load_cli_request
from .contracts import HarnessContext
from .install_manager import command_argv, runtime_lease
from .node_runtime import configure_node_environment
from .registry import AGENTPARK_ACP, descriptor


class AcpSessionUnsupportedError(ValueError):
    """Raised when the configured ACP target does not advertise a session capability."""


def resolve_acp_working_directory(config_path: str, config: dict) -> str:
    """Resolve the active workspace directory for an ACP node (custom, remote placeholder, or default)."""
    raw_cwd = config.get("working_path", "")
    if not isinstance(raw_cwd, str):
        raise ValueError("Harness working_path must be a string.")
    if remote_workspace_enabled(config.get("remote_enabled", False)):
        raw_acp_config = config.get("acp_config")
        target_id, _ = parse_config(raw_acp_config if raw_acp_config is not None else DEFAULT_CONFIG)
        node_root = Path(config_path).resolve().parent
        sandbox = node_root / ".harness" / "acp_agent" / target_id / "remote_workspace"
        sandbox.mkdir(parents=True, exist_ok=True)
        return str(sandbox.resolve())
    if raw_cwd.strip():
        cwd = os.path.abspath(os.path.expanduser(raw_cwd))
        if not os.path.isdir(cwd):
            raise ValueError(f"Harness working_path does not exist: {cwd}")
        return cwd
    raw_acp_config = config.get("acp_config")
    target_id, _ = parse_config(raw_acp_config if raw_acp_config is not None else DEFAULT_CONFIG)
    node_root = Path(config_path).resolve().parent
    workspace = node_root / ".harness" / "acp_agent" / target_id / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    return str(workspace.resolve())


def _build_acp_request(config_path: str, config: dict, directory: Path) -> Any:
    return load_cli_request(
        "acp_agent",
        HarnessContext(str(config_path), str(directory), {"access_role": "developer"}),
        config_override=config,
    )


def _open_short_lived_client(req: Any, *, on_update) -> AcpClient:
    target_id, _ = req.acp_config
    target = TARGETS[target_id]
    env = os.environ.copy()
    if descriptor(target.installation).installation == "npm":
        configure_node_environment(env)
    target.configure_env(env)
    return AcpClient(
        [*command_argv(target.installation), *target.launch_args(req.approval_mode, graph_id=req.graph_id)],
        cwd=req.cwd,
        env=env,
        on_update=on_update,
    )


def _mcp_servers_for(
    req: Any,
    *,
    mcp_capabilities: dict | None = None,
    protocol_version: int = ACP_PROTOCOL_V1,
) -> list[dict]:
    return build_acp_mcp_servers(
        req,
        mcp_capabilities=mcp_capabilities,
        protocol_version=protocol_version,
    )


def load_acp_branch_selections(state_dir: Path) -> dict[str, Any]:
    path = Path(state_dir) / BRANCH_SELECTIONS_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return data if isinstance(data, dict) else {}


def prepare_acp_branched_session(config_path: str, config: dict, source_dir: Path, destination: Path) -> None:
    """Carry over per-session ACP control selections for a fresh mid-history branched session."""
    raw_acp_config = config.get("acp_config")
    if raw_acp_config is None or raw_acp_config == DEFAULT_CONFIG:
        return
    source_req = _build_acp_request(config_path, config, source_dir)
    meta = load_acp_branch_selections(source_req.state_dir) or load_session_meta(source_req.state_dir)
    selections = meta.get("selections")
    node_selections = meta.get("node_selections")
    if not isinstance(selections, dict) or not isinstance(node_selections, dict):
        return
    dest_req = _build_acp_request(config_path, config, destination)
    dest_req.state_dir.mkdir(parents=True, exist_ok=True)
    write_json(
        dest_req.state_dir / BRANCH_SELECTIONS_FILENAME,
        {"selections": dict(selections), "node_selections": dict(node_selections)},
    )


def fork_acp_session(config_path: str, config: dict, source_dir: Path, destination: Path) -> None:
    """Fork an active ACP native session into a copied AgentPark session directory."""
    raw_acp_config = config.get("acp_config")
    if raw_acp_config is None or raw_acp_config == DEFAULT_CONFIG:
        return  # An unconfigured node has no native session to fork.
    source_req = _build_acp_request(config_path, config, source_dir)
    source_state = source_req.state_dir / "session.json"
    if not source_state.exists():
        return
    dest_req = _build_acp_request(config_path, config, destination)
    record = json.loads(source_state.read_text(encoding="utf-8"))
    source_sid = string_field({"type": "session", **record}, "session_id")
    target_id, _ = source_req.acp_config
    target = TARGETS[target_id]

    with runtime_lease(target.installation):
        client = _open_short_lived_client(source_req, on_update=lambda _: None)
        try:
            info = initialize(client)
            protocol_version = int(info.get("protocolVersion") or ACP_PROTOCOL_V1)
            caps = info.get("agentCapabilities") or {}
            if not supports_session_fork(protocol_version, caps):
                raise AcpSessionUnsupportedError(f"当前 ACP 目标（{target.label}）不支持原生 session/fork 复制会话")
            mcp_caps = extract_mcp_capabilities(protocol_version, caps)
            response = client.request(
                "session/fork",
                {
                    "sessionId": source_sid,
                    "cwd": source_req.cwd,
                    "mcpServers": _mcp_servers_for(
                        source_req,
                        mcp_capabilities=mcp_caps,
                        protocol_version=protocol_version,
                    ),
                },
            )
            new_sid = string_field(response, "sessionId")
        finally:
            client.close()

    dest_req.state_dir.mkdir(parents=True, exist_ok=True)
    write_json(dest_req.state_dir / "session.json", {"session_id": new_sid, "cwd": source_req.cwd})
    meta = load_session_meta(source_req.state_dir)
    if meta:
        write_json(dest_req.state_dir / SESSION_META_FILENAME, {**meta, "session_id": new_sid})


def list_acp_sessions(config_path: str, config: dict, session_dir: Path) -> tuple[bool, str, list[dict[str, Any]]]:
    """List native sessions from an ACP target via session/list when supported."""
    req = _build_acp_request(config_path, config, session_dir)
    target_id, _ = req.acp_config
    target = TARGETS[target_id]
    active_sid = ""
    state_path = req.state_dir / "session.json"
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(state, dict) and state.get("cwd") == req.cwd:
            active_sid = str(state.get("session_id") or "").strip()

    summaries: list[dict[str, Any]] = []
    with runtime_lease(target.installation):
        client = _open_short_lived_client(req, on_update=lambda _: None)
        try:
            info = initialize(client)
            protocol_version = int(info.get("protocolVersion") or ACP_PROTOCOL_V1)
            caps = info.get("agentCapabilities") or {}
            if not supports_session_list(protocol_version, caps):
                return False, active_sid, []
            cursor: str | None = None
            for page in range(5):
                params: dict[str, Any] = {"cwd": req.cwd}
                if cursor:
                    params["cursor"] = cursor
                try:
                    response = client.request("session/list", params)
                except AcpRemoteError as exc:
                    if protocol_version >= ACP_PROTOCOL_V2 and page == 0 and exc.code == -32601:
                        return False, active_sid, []
                    raise
                raw_sessions = response.get("sessions")
                if not isinstance(raw_sessions, list):
                    break
                for item in raw_sessions:
                    if not isinstance(item, dict):
                        continue
                    sid = str(item.get("sessionId") or item.get("id") or "").strip()
                    if not sid:
                        continue
                    title = " ".join(str(item.get("title") or "").split())
                    summaries.append({
                        "id": sid,
                        "title": title or sid,
                        "preview": title,
                        "created_at": str(item.get("createdAt") or item.get("updatedAt") or ""),
                        "updated_at": str(item.get("updatedAt") or ""),
                        "cwd": str(item.get("cwd") or req.cwd),
                        "source": target_id,
                        "model_provider": "",
                    })
                    if len(summaries) >= 50:
                        break
                cursor = response.get("nextCursor") if isinstance(response.get("nextCursor"), str) else None
                if not cursor or len(summaries) >= 50:
                    break
        finally:
            client.close()
    return True, active_sid, summaries


class _ReplayRecorder:
    def __init__(self, artifacts_dir: Path | None):
        self.artifacts_dir = artifacts_dir
        self.records: list[dict[str, Any]] = []
        self._role = ""
        self._message_id: str | None = None
        self._text = ""
        self._parts: list[dict[str, Any]] = []

    def _flush_role(self) -> None:
        if not self._role:
            return
        parts: list[dict[str, Any]] = []
        if self._text:
            parts.append({"type": "text", "text": self._text})
        parts.extend(self._parts)
        if parts:
            self.records.append(normalize_envelope({"role": self._role, "parts": parts}, default_role=self._role))
        self._role = ""
        self._message_id = None
        self._text = ""
        self._parts = []

    def _append_chunk(self, role: str, content: dict, *, message_id: str | None = None) -> None:
        if (self._role and self._role != role) or (
            message_id and self._message_id and message_id != self._message_id
        ):
            self._flush_role()
        self._role = role
        if message_id:
            self._message_id = message_id
        delta_text, resource_part = acp_content_to_output(content, artifacts_dir=self.artifacts_dir)
        if delta_text:
            self._text += delta_text
        if resource_part is not None:
            self._parts.append(resource_part)

    def handle(self, params: dict) -> None:
        if not isinstance(params, dict):
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        raw_mid = update.get("messageId")
        message_id = raw_mid if isinstance(raw_mid, str) and raw_mid else None
        if kind in {"user_message", "agent_message"}:
            role = "user" if kind == "user_message" else "assistant"
            self._flush_role()
            self._role = role
            self._message_id = message_id
            blocks = update.get("content")
            if isinstance(blocks, list):
                for block in blocks:
                    if isinstance(block, dict):
                        self._append_chunk(role, block, message_id=message_id)
        elif kind == "user_message_chunk":
            content = update.get("content")
            if isinstance(content, dict):
                self._append_chunk("user", content, message_id=message_id)
        elif kind == "agent_message_chunk":
            content = update.get("content")
            if isinstance(content, dict):
                self._append_chunk("assistant", content, message_id=message_id)

    def finalize(self) -> list[dict[str, Any]]:
        self._flush_role()
        return self.records


def load_acp_session_history(
    config_path: str,
    config: dict,
    session_dir: Path,
    native_session_id: str,
) -> tuple[list[dict[str, Any]], str, AcpSessionState | None]:
    """Attach to a native ACP session via session/load, _session/read, or session/resume."""
    req = _build_acp_request(config_path, config, session_dir)
    target_id, selections = req.acp_config
    target = TARGETS[target_id]
    recorder = _ReplayRecorder(req.state_dir / "artifacts")
    state_updates = []

    def on_update(params: dict) -> None:
        recorder.handle(params)
        update = params.get("update")
        if (target_id == AGENTPARK_ACP.id and params.get("sessionId") == native_session_id
                and isinstance(update, dict) and update.get("sessionUpdate") in AcpEvents.STATE_UPDATES):
            state_updates.append(update)

    with runtime_lease(target.installation):
        client = _open_short_lived_client(req, on_update=on_update)
        try:
            info = initialize(client)
            protocol_version = int(info.get("protocolVersion") or ACP_PROTOCOL_V1)
            caps = info.get("agentCapabilities") or {}
            mcp_caps = extract_mcp_capabilities(protocol_version, caps)
            params = {
                "sessionId": native_session_id,
                "cwd": req.cwd,
                "mcpServers": _mcp_servers_for(
                    req,
                    mcp_capabilities=mcp_caps,
                    protocol_version=protocol_version,
                ),
            }
            if supports_session_load(protocol_version, caps):
                response = client.request("session/load", params)
                state = None
                if target_id == AGENTPARK_ACP.id:
                    state = AcpSessionState(
                        target_id, native_session_id, capabilities=caps,
                        steering_supported=supports_steering(info),
                        controls=list(controls(response).values()), node_selections=selections,
                    )
                    for update in state_updates:
                        state.apply_update(update["sessionUpdate"], update)
                return recorder.finalize(), req.cwd, state
            if supports_session_read_meta(info):
                client.request("_session/read", {"sessionId": native_session_id})
                return recorder.finalize(), req.cwd, None
            if supports_session_resume(protocol_version, caps):
                client.request("session/resume", params)
                return recorder.finalize(), req.cwd, None
            raise AcpSessionUnsupportedError(f"当前 ACP 目标（{target.label}）不支持恢复历史会话")
        finally:
            client.close()


def write_acp_selected_session(
    config_path: str,
    config: dict,
    session_dir: Path,
    native_session_id: str,
    cwd: str,
    state: AcpSessionState | None = None,
) -> None:
    """Persist or clear the bound native ACP session ID for this AgentPark session."""
    req = _build_acp_request(config_path, config, session_dir)
    state_path = req.state_dir / "session.json"
    meta_path = req.state_dir / SESSION_META_FILENAME
    if native_session_id:
        req.state_dir.mkdir(parents=True, exist_ok=True)
        write_json(state_path, {"session_id": native_session_id, "cwd": cwd})
        if state is not None:
            state.save(req.state_dir)
        else:
            meta_path.unlink(missing_ok=True)
    else:
        state_path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
