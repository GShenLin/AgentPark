"""Discover and negotiate ACP v1 session controls (configOptions and modes) against a live session."""
from __future__ import annotations

import os
from pathlib import Path
import time

from src.workspace_settings import get_workspace_root

from .acp_client import AcpClient
from .acp_protocol import (
    ACP_PROTOCOL_V1,
    build_set_config_option_params,
    negotiate_initialize,
    supports_steering_meta,
    supports_tool_call_cancel_meta,
    supports_tool_call_cancel_reason_meta,
)
from .acp_targets import TARGETS, parse_config
from .install_manager import command_argv, runtime_lease
from .node_runtime import configure_node_environment
from .registry import AGENTPARK_ACP, descriptor


def _string(obj, key):
    if not isinstance(obj, dict) or not isinstance(obj.get(key), str) or not obj[key]:
        raise ValueError(f'ACP control requires nonempty {key}.')
    return obj[key]


def normalize_available_commands(raw_commands: object) -> list[dict[str, str]]:
    if not isinstance(raw_commands, list):
        return []
    commands: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_commands:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip().lstrip("/")
        if not name or name in seen:
            continue
        seen.add(name)
        description = str(item.get("description") or "").strip()
        raw_input = item.get("input")
        input_hint = ""
        if isinstance(raw_input, dict):
            input_hint = str(raw_input.get("hint") or "").strip()
        elif isinstance(item.get("input_hint"), str):
            input_hint = item["input_hint"].strip()
        commands.append({
            "name": name,
            "description": description,
            "input_hint": input_hint,
        })
    return commands


def _parse_select_options(item: dict, key: str) -> list[dict[str, str]]:
    if not isinstance(item.get('options'), list):
        raise ValueError(f'ACP select control requires options list: {key}')
    choices: dict[str, str] = {}
    for group in item['options']:
        grouped = isinstance(group, dict) and ('group' in group or 'groupId' in group)
        entries = group.get('options') if grouped else [group]
        if not isinstance(entries, list):
            raise ValueError(f'Invalid ACP option group: {key}')
        for option in entries:
            value, name = _string(option, 'value'), _string(option, 'name')
            if value in choices:
                raise ValueError(f'Duplicate ACP option: {key}/{value}')
            choices[value] = f"{_string(group, 'name')} / {name}" if grouped else name
    current = _string(item, 'currentValue')
    if current not in choices:
        raise ValueError(f'ACP current value not offered: {key}/{current}')
    return [{'value': v, 'label': n} for v, n in choices.items()]


def _parse_modes_fallback(response: dict, existing: dict[str, dict]) -> dict | None:
    if 'mode' in existing:
        return None
    modes = response.get('modes')
    if not isinstance(modes, dict):
        return None
    raw_available = modes.get('availableModes')
    if not isinstance(raw_available, list) or not raw_available:
        return None
    options: list[dict[str, str]] = []
    seen: set[str] = set()
    for mode in raw_available:
        if not isinstance(mode, dict):
            continue
        mid, name = _string(mode, 'id'), _string(mode, 'name')
        if mid in seen:
            continue
        seen.add(mid)
        options.append({'value': mid, 'label': name})
    current = _string(modes, 'currentModeId')
    if current not in seen:
        raise ValueError(f'ACP current mode not offered: {current}')
    return {
        'id': 'mode',
        'type': 'select',
        'label': 'Mode',
        'current': current,
        'options': options,
        'setter': 'set_mode',
        'category': 'mode',
    }


def _control_id(item: dict) -> str:
    if not isinstance(item, dict):
        raise ValueError('ACP control entry must be an object.')
    if isinstance(item.get('configId'), str) and item['configId']:
        return item['configId']
    return _string(item, 'id')


def controls(response: dict) -> dict[str, dict]:
    if not isinstance(response, dict):
        raise ValueError('ACP response must be an object.')
    raw = response.get('configOptions')
    result: dict[str, dict] = {}
    if raw is not None:
        if not isinstance(raw, list):
            raise ValueError('ACP configOptions must be a list.')
        for item in raw:
            key = _control_id(item)
            if key in result:
                raise ValueError(f'Duplicate ACP control: {key}')
            label = _string(item, 'name')
            category = str(item.get('category') or '').strip()
            kind = item.get('type')
            if kind == 'select':
                options = _parse_select_options(item, key)
                entry = {
                    'id': key,
                    'type': 'select',
                    'label': label,
                    'current': item['currentValue'],
                    'options': options,
                    'setter': 'set_config_option',
                }
            elif kind == 'boolean':
                current = item.get('currentValue')
                if not isinstance(current, bool):
                    raise ValueError(f'ACP boolean control requires boolean currentValue: {key}')
                entry = {
                    'id': key,
                    'type': 'boolean',
                    'label': label,
                    'current': current,
                    'setter': 'set_config_option',
                }
            elif kind == 'text':
                current = item.get('currentValue')
                if not isinstance(current, str):
                    raise ValueError(f'ACP text control requires string currentValue: {key}')
                entry = {
                    'id': key,
                    'type': 'text',
                    'label': label,
                    'current': current,
                    'setter': 'set_config_option',
                }
            else:
                # ACP v2 allows custom/future config option variants; skip unknown kinds cleanly.
                if isinstance(kind, str) and kind.startswith('_'):
                    continue
                raise ValueError(f'Unsupported ACP control type for {key}: {kind!r}')
            if category:
                entry['category'] = category
            result[key] = entry
    mode_field = _parse_modes_fallback(response, result)
    if mode_field is not None:
        result[mode_field['id']] = mode_field
    return result


def apply_control_value(
    client,
    session_id: str,
    fields: dict[str, dict],
    config_id: str,
    value: object,
    *,
    protocol_version: int | None = None,
) -> dict[str, dict]:
    if config_id not in fields:
        raise ValueError(f'ACP option not offered: {config_id}')
    field = fields[config_id]
    kind = field.get('type', 'select')
    if kind == 'select':
        if not isinstance(value, str) or value not in {o['value'] for o in field.get('options', [])}:
            raise ValueError(f'ACP option no longer offered: {config_id}/{value}')
    elif kind == 'boolean':
        if not isinstance(value, bool):
            raise ValueError(f'ACP control {config_id} requires a boolean value.')
    elif kind == 'text':
        if not isinstance(value, str):
            raise ValueError(f'ACP control {config_id} requires a string value.')

    resolved_version = int(
        protocol_version
        if protocol_version is not None
        else getattr(client, 'protocol_version', ACP_PROTOCOL_V1)
    )
    if field.get('setter') == 'set_mode' and resolved_version < 2:
        client.request('session/set_mode', {'sessionId': session_id, 'modeId': value})
        updated = {k: dict(v) for k, v in fields.items()}
        updated[config_id] = {**field, 'current': value}
        return updated

    response = client.request(
        'session/set_config_option',
        build_set_config_option_params(
            protocol_version=resolved_version,
            session_id=session_id,
            config_id=config_id,
            value=value,
            option_kind=kind,
        ),
    )
    next_fields = controls(response)
    if not next_fields and fields:
        updated = {k: dict(v) for k, v in fields.items()}
        updated[config_id] = {**field, 'current': value}
        return updated
    if config_id == 'mode' and 'mode' not in next_fields and field.get('setter') == 'set_mode':
        next_fields['mode'] = dict(field)
    return next_fields


def configure(client, session_id, response, selections, *, protocol_version: int | None = None):
    fields = controls(response)
    pending = dict(selections)
    while pending:
        # Follow the runtime's control order. A setter can replace the entire list.
        key = next((k for k in fields if k in pending), None)
        if key is None:
            raise ValueError(f'ACP options no longer offered: {", ".join(pending)}')
        value = pending.pop(key)
        if value != fields[key]['current']:
            fields = apply_control_value(
                client,
                session_id,
                fields,
                key,
                value,
                protocol_version=protocol_version,
            )
        elif fields[key].get('type', 'select') == 'select' and value not in {o['value'] for o in fields[key]['options']}:
            raise ValueError(f'ACP option no longer offered: {key}/{value}')
    for key, value in selections.items():
        if key not in fields or fields[key]['current'] != value:
            raise ValueError(f'ACP did not apply {key}/{value}.')
    return list(fields.values())


def supports_steering(initialize_response: dict) -> bool:
    return supports_steering_meta(initialize_response)


def supports_tool_call_cancel(initialize_response: dict) -> bool:
    if not isinstance(initialize_response, dict):
        return False
    version = initialize_response.get('protocolVersion')
    if isinstance(version, int) and not isinstance(version, bool) and version >= 2:
        return True
    return supports_tool_call_cancel_meta(initialize_response)


def supports_tool_call_cancel_reason(initialize_response: dict) -> bool:
    return supports_tool_call_cancel_reason_meta(initialize_response)


def initialize(client, *, client_capabilities: dict | None = None):
    negotiated = negotiate_initialize(
        lambda params: client.request('initialize', params),
        client_capabilities=client_capabilities,
        client_name='AgentPark',
        client_version='1',
    )
    if hasattr(client, 'protocol_version'):
        client.protocol_version = negotiated.protocol_version
    if hasattr(client, 'tool_call_cancel_supported'):
        client.tool_call_cancel_supported = negotiated.tool_call_cancel_supported
    if hasattr(client, 'tool_call_cancel_reason_supported'):
        client.tool_call_cancel_reason_supported = negotiated.tool_call_cancel_reason_supported
    return negotiated.raw_response


def discover_session_state(config, change=None, *, command_settle_seconds: float = 1.0) -> dict:
    target_id, selections = parse_config(config)
    target = TARGETS[target_id]
    deadline = time.monotonic() + 30
    def check_timeout():
        if time.monotonic() >= deadline:
            raise TimeoutError('ACP option discovery timed out.')
        return False
    # Some runtimes retain a watcher on their session cwd after stdio closes.
    # Keep a stable, isolated discovery workspace; never prompt in it.
    workspace = Path(get_workspace_root()) / '.runtime' / 'acp-discovery' / target_id
    workspace.mkdir(parents=True, exist_ok=True)
    cwd = str(workspace.resolve())
    discovered_commands: list[dict[str, str]] = []
    commands_received = False

    def capture_update(params: dict) -> None:
        nonlocal discovered_commands, commands_received
        if not isinstance(params, dict):
            return
        update = params.get('update')
        if not isinstance(update, dict):
            return
        if update.get('sessionUpdate') == 'available_commands_update':
            discovered_commands = normalize_available_commands(update.get('availableCommands'))
            commands_received = True

    with runtime_lease(target.installation):
        env = os.environ.copy()
        if descriptor(target.installation).installation == "npm":
            configure_node_environment(env)
        target.configure_env(env)
        args = target.launch_args("interactive", discovery=True)
        client = AcpClient([*command_argv(target.installation), *args], cwd=cwd, env=env,
                           on_update=capture_update, cancel_source=check_timeout)
        try:
            init_info = initialize(client)
            protocol_version = int(init_info.get('protocolVersion') or ACP_PROTOCOL_V1)
            capabilities = dict(init_info.get('agentCapabilities') or {})
            steering_supported = supports_steering(init_info)
            params = {'cwd': cwd, 'mcpServers': []}
            if target_id == AGENTPARK_ACP.id:
                params['_meta'] = {'agentpark': {'selections': selections}}
            response = client.request('session/new', params)
            session_id = _string(response, 'sessionId')
            if isinstance(response.get('availableCommands'), list) and not commands_received:
                discovered_commands = normalize_available_commands(response.get('availableCommands'))
                commands_received = True
            fields = configure(client, session_id, response, selections, protocol_version=protocol_version)
            if change:
                key, value = change
                fields_by_id = {f['id']: f for f in fields}
                fields = list(apply_control_value(
                    client, session_id, fields_by_id, key, value, protocol_version=protocol_version,
                ).values())
                if not any(f['id'] == key and f['current'] == value for f in fields):
                    raise ValueError(f'ACP did not apply {key}/{value}.')
            if command_settle_seconds > 0 and not commands_received:
                client.drain_updates(
                    timeout=min(command_settle_seconds, max(0.0, deadline - time.monotonic())),
                    stop_when=lambda: commands_received,
                )
            return {
                'target_id': target_id,
                'protocol_version': protocol_version,
                'capabilities': capabilities,
                'steering_supported': steering_supported,
                'controls': fields,
                'commands': discovered_commands,
            }
        finally:
            client.close()


def discover(config, change=None):
    return discover_session_state(config, change=change, command_settle_seconds=0.0)['controls']
