"""Unit tests for the thin Computer Use Stdio MCP server and ComputerUseMcpSettings."""
from __future__ import annotations

import io
import json
from typing import Any

import pytest

from src.computer_use.mcp import (
    ComputerUseMcpRuntime,
    ComputerUseStdioMcpServer,
    build_tool_definitions,
)
from src.computer_use.realtime.contracts import InputSummary, LivePolicy
from src.computer_use.realtime.session import CapturedView
from src.computer_use_settings import ComputerUseMcpSettings, ComputerUseSettings


class FakeClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeService:
    def __init__(self) -> None:
        self.backend = object()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.windows = [
            {'id': 1, 'title': 'Notepad', 'app': 'notepad.exe', 'is_foreground': False},
            {'id': 2, 'title': 'Phantom Blade Zero', 'app': 'PBZ.exe', 'is_foreground': True},
        ]

    def call(self, method: str, owner: str, args: dict[str, Any], cancel: Any) -> dict[str, Any]:
        self.calls.append((method, dict(args)))
        if method == 'list_windows':
            return {'windows': list(self.windows)}
        if method == 'activate_window':
            target_id = args['window']['id']
            for w in self.windows:
                w['is_foreground'] = (w['id'] == target_id)
            return {'activated': True}
        if method == 'get_window_state':
            return {
                'observation_id': 'obs-1',
                'width': 960,
                'height': 540,
                'accessibility': {'elements': [{'index': 0, 'name': 'OK'}]} if args.get('include_text') else None,
                'screenshots': [{'mime_type': 'image/jpeg', 'base64_image': 'FAKEJPEG=='}],
            }
        if method == 'act_sequence':
            return {'ok': True, 'steps_run': len(args['steps']), 'screenshots': []}
        raise AssertionError(f'Unexpected service method: {method}')

    def actor_reference(self, owner: str, obs_state: dict[str, Any], cancel: Any) -> tuple[dict[str, Any], Any]:
        return self.windows[1], {'obs': obs_state['observation_id']}


class FakeLiveSession:
    def __init__(
        self,
        backend: Any,
        window: dict[str, Any],
        obs: Any,
        allowed: frozenset[str],
        cancel: Any,
        *,
        on_frame: Any = None,
        max_encode_width: int = 960,
        jpeg_quality: int = 74,
    ) -> None:
        self.window = window
        self.allowed = allowed
        self.on_frame = on_frame
        self.max_encode_width = max_encode_width
        self.jpeg_quality = jpeg_quality
        self.started = False
        self.closed = False
        self.policies: list[LivePolicy] = []
        self.seq = 0

    def start(self) -> None:
        self.started = True

    def close(self) -> None:
        self.closed = True

    def apply_policy(self, policy: LivePolicy) -> int:
        policy.check_controls(self.allowed)
        self.policies.append(policy)
        return len(self.policies)

    def wait_for_frame(self, after_seq: int = 0, timeout_sec: float = 2.0) -> CapturedView:
        self.seq = max(self.seq + 1, after_seq + 1)
        return CapturedView(
            seq=self.seq,
            at_ms=self.seq * 16,
            mime_type='image/jpeg',
            b64_data='LIVEFRAME==',
            width=self.max_encode_width,
            height=540,
            input_summary=InputSummary(
                elapsed_ms=250,
                held_move=('w',),
                dispatched=['mouse_right'],
                active_mode='burst',
                mode_switches=['enter:burst'],
            ),
        )


def _rpc(server: ComputerUseStdioMcpServer, method: str, params: dict[str, Any] | None = None, req_id: int = 1) -> dict[str, Any]:
    raw = server.handle_line(json.dumps({'jsonrpc': '2.0', 'id': req_id, 'method': method, 'params': params or {}}))
    assert raw is not None
    return json.loads(raw)


def test_mcp_settings_defaults_and_validation():
    defaults = ComputerUseSettings()
    assert defaults.mcp.server_name == 'agentpark-computer-use'
    assert defaults.mcp.default_image_profile == 'fast'
    assert defaults.mcp.max_image_width == 960
    assert defaults.mcp.jpeg_quality == 74
    assert defaults.mcp.return_screenshot_on_act is True
    assert defaults.mcp.idle_session_timeout_sec == 300
    assert defaults.mcp.default_record_fps == 30
    assert defaults.mcp.default_record_width == 1280
    assert defaults.mcp.allowed_controls == 'all'

    with pytest.raises(ValueError):
        ComputerUseMcpSettings(enabled=False)  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        ComputerUseMcpSettings(jpeg_quality=10)
    with pytest.raises(ValueError):
        ComputerUseMcpSettings(idle_session_timeout_sec=5)
    with pytest.raises(ValueError):
        ComputerUseMcpSettings(server_name='')


def test_mcp_tool_definitions_stay_ultra_compact():
    tools = build_tool_definitions()
    assert len(tools) == 6
    encoded = json.dumps(tools)
    # Keep total MCP tool manifest comfortably under ~950 tokens (< 3600 chars).
    assert len(encoded) < 3600


def test_mcp_initialize_windows_state_and_act_use_settings():
    svc = FakeService()
    cfg = ComputerUseSettings(
        mcp=ComputerUseMcpSettings(
            server_name='custom-cu-mcp',
            default_image_profile='balanced',
            return_screenshot_on_act=True,
        )
    )
    runtime = ComputerUseMcpRuntime(service=svc, settings_loader=lambda: cfg)
    server = ComputerUseStdioMcpServer(runtime)

    init = _rpc(server, 'initialize', {'protocolVersion': '2025-03-26'})
    assert init['result']['serverInfo']['name'] == 'custom-cu-mcp'
    assert init['result']['protocolVersion'] == '2025-03-26'

    listed = _rpc(server, 'tools/list')
    assert [t['name'] for t in listed['result']['tools']] == [
        'cu_windows', 'cu_state', 'cu_act', 'cu_live_start', 'cu_live_policy', 'cu_live_control',
    ]

    wins = _rpc(server, 'tools/call', {'name': 'cu_windows', 'arguments': {'filter': 'phantom'}})
    payload = json.loads(wins['result']['content'][0]['text'])
    assert payload['count'] == 1
    assert payload['windows'][0]['title'] == 'Phantom Blade Zero'

    state = _rpc(server, 'tools/call', {'name': 'cu_state', 'arguments': {'window_hint': 'notepad', 'activate': True}})
    assert state['result']['isError'] is False
    assert len(state['result']['content']) == 2
    assert state['result']['content'][1] == {'type': 'image', 'mimeType': 'image/jpeg', 'data': 'FAKEJPEG=='}
    assert any(m == 'get_window_state' and a['image_profile'] == 'balanced' for m, a in svc.calls)

    acted = _rpc(server, 'tools/call', {
        'name': 'cu_act',
        'arguments': {'window_hint': 'notepad', 'steps': [{'action': 'click', 'x': 10, 'y': 20}]},
    })
    assert acted['result']['isError'] is False
    # return_screenshot_on_act=True returns inline post-action screenshot in the same turn.
    assert len(acted['result']['content']) == 2
    assert acted['result']['content'][1]['type'] == 'image'


def test_mcp_live_lifecycle_policy_settings_idle_timeout_and_eof_cleanup():
    svc = FakeService()
    clock = FakeClock(100.0)
    created: list[FakeLiveSession] = []

    def factory(*args: Any, **kwargs: Any) -> FakeLiveSession:
        s = FakeLiveSession(*args, **kwargs)
        created.append(s)
        return s

    cfg = ComputerUseSettings(
        mcp=ComputerUseMcpSettings(
            max_image_width=1280,
            jpeg_quality=82,
            idle_session_timeout_sec=60,
            allowed_controls='keyboard_mouse_safe',
        )
    )
    runtime = ComputerUseMcpRuntime(
        service=svc,
        settings_loader=lambda: cfg,
        session_factory=factory,
        clock=clock,
    )
    server = ComputerUseStdioMcpServer(runtime)

    # Blocked control ('esc') rejected by settings.mcp.allowed_controls='keyboard_mouse_safe'.
    blocked = _rpc(server, 'tools/call', {
        'name': 'cu_live_start',
        'arguments': {'window_hint': 'phantom', 'controls': ['w', 'esc']},
    })
    assert blocked['result']['isError'] is True
    assert 'allowed_controls' in blocked['result']['content'][0]['text']

    started = _rpc(server, 'tools/call', {'name': 'cu_live_start', 'arguments': {'window_hint': 'phantom'}})
    assert started['result']['isError'] is False
    start_data = json.loads(started['result']['content'][0]['text'])
    sid = start_data['session_id']
    assert start_data['max_image_width'] == 1280
    assert start_data['jpeg_quality'] == 82
    assert len(created) == 1 and created[0].started is True
    assert 'esc' not in created[0].allowed

    # Hot-apply declarative policy with luma_below + SubPolicy mode switching.
    pol_res = _rpc(server, 'tools/call', {
        'name': 'cu_live_policy',
        'arguments': {
            'session_id': sid,
            'policy': {
                'move': ['w'],
                'actions': [{'control': 'mouse_right', 'at_ms': 0, 'duration_ms': 185}],
                'repeat': True,
                'reflexes': [{
                    'name': 'dark',
                    'region': {'x': 0, 'y': 0, 'width': 960, 'height': 540},
                    'trigger': 'luma_below',
                    'threshold': 0.1,
                    'switch_mode': 'dark_evade',
                }],
                'modes': {
                    'dark_evade': {
                        'move': ['s', 'd'],
                        'actions': [{'control': 'shift', 'at_ms': 0, 'duration_ms': 95}],
                        'repeat': True,
                        'return_when': 'luma_above',
                        'return_region': {'x': 0, 'y': 0, 'width': 960, 'height': 540},
                        'return_threshold': 0.12,
                        'return_hold_ms': 1000,
                    }
                },
            },
        },
    })
    assert pol_res['result']['isError'] is False
    pol_data = json.loads(pol_res['result']['content'][0]['text'])
    assert pol_data['policy_version'] == 1
    assert pol_data['modes'] == ['dark_evade']

    status = _rpc(server, 'tools/call', {'name': 'cu_live_control', 'arguments': {'action': 'status', 'session_id': sid}})
    assert status['result']['isError'] is False
    assert len(status['result']['content']) == 2
    assert status['result']['content'][1] == {'type': 'image', 'mimeType': 'image/jpeg', 'data': 'LIVEFRAME=='}
    st_data = json.loads(status['result']['content'][0]['text'])
    assert st_data['input_summary']['active_mode'] == 'burst'

    # Idle timeout prunes stale sessions automatically.
    clock.now = 200.0
    listed = _rpc(server, 'tools/call', {'name': 'cu_live_control', 'arguments': {'action': 'list'}})
    assert json.loads(listed['result']['content'][0]['text'])['count'] == 0
    assert created[0].closed is True

    # Starting a new session and closing stdio stream (EOF) unconditionally releases it.
    started2 = _rpc(server, 'tools/call', {'name': 'cu_live_start', 'arguments': {'window_hint': 'phantom'}})
    assert started2['result']['isError'] is False
    assert created[1].closed is False
    out = io.StringIO()
    assert server.serve(stdin=io.StringIO('{"jsonrpc":"2.0","id":9,"method":"ping"}\n'), stdout=out) == 0
    assert json.loads(out.getvalue().strip())['id'] == 9
    assert created[1].closed is True


def test_builtin_computer_use_mcp_is_exposed_by_default(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from nodes.agent_mcp_loader import (
        McpServerLoadError,
        list_available_mcp_server_options,
        load_mcp_server_definitions,
    )
    from src.mcp.harness_bridge import build_acp_mcp_servers

    monkeypatch.setenv('AGENTPARK_WORKSPACE_ROOT', str(tmp_path))
    config_dir = tmp_path / 'config'
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / 'config.json').write_text('{"mcpServers": {}}\n', encoding='utf-8')

    options = list_available_mcp_server_options()
    by_value = {opt['value']: opt for opt in options}
    assert 'agentpark-computer-use' in by_value
    assert by_value['agentpark-computer-use']['label'] == 'Computer Use (stdio)'

    defs = load_mcp_server_definitions(['agentpark-computer-use'])
    assert len(defs) == 1
    assert defs[0].config['transport'] == 'stdio'
    assert defs[0].config['args'] == ['-m', 'src.computer_use.mcp']

    req = SimpleNamespace(
        graph_id='default',
        node_instance_id='ACP1',
        cwd=str(tmp_path),
        session_id='s1',
        connect_agentpark_mcp=False,
        remote_enabled=False,
        mcp_servers=('agentpark-computer-use',),
    )
    acp_servers = build_acp_mcp_servers(req, protocol_version=2)
    assert len(acp_servers) == 1
    assert acp_servers[0]['name'] == 'agentpark-computer-use'
    assert acp_servers[0]['type'] == 'stdio'
    assert acp_servers[0]['args'] == ['-m', 'src.computer_use.mcp']

    # Custom server_name in computer-use.local.json is reflected automatically.
    (config_dir / 'computer-use.local.json').write_text(
        json.dumps({'mcp': {'server_name': 'desktop-cu'}}),
        encoding='utf-8',
    )
    custom_options = {opt['value']: opt for opt in list_available_mcp_server_options()}
    assert 'desktop-cu' in custom_options
    assert 'agentpark-computer-use' not in custom_options

    # Explicit conflict with config.json fails loudly.
    (config_dir / 'config.json').write_text(
        json.dumps({'mcpServers': {'desktop-cu': {'transport': 'stdio', 'command': 'python'}}}),
        encoding='utf-8',
    )
    with pytest.raises(McpServerLoadError, match='conflicting MCP server name'):
        list_available_mcp_server_options()


def test_mcp_unrestricted_batch_crisp_profile_obs_reuse_and_control_aliases():
    from src.computer_use import windows_input
    from src.computer_use.fast_actor.live_runner import resolve_live_controls
    from src.tool.tool_arg_validation import validate_tool_arguments

    # 1. Schema aligns with backend IMAGE_PROFILES ('fast', 'balanced', 'crisp') and allows >12 steps.
    tools = {item['name']: item for item in build_tool_definitions()}
    assert tools['cu_state']['inputSchema']['properties']['image_profile']['enum'] == ['fast', 'balanced', 'crisp']
    assert tools['cu_act']['inputSchema']['properties']['image_profile']['enum'] == ['fast', 'balanced', 'crisp']
    assert 'maxItems' not in tools['cu_act']['inputSchema']['properties']['steps']

    # 2. cu_act reuses cached observation_id from cu_state instead of taking a redundant pre-act screenshot.
    svc = FakeService()
    runtime = ComputerUseMcpRuntime(service=svc, settings_loader=lambda: ComputerUseSettings())
    server = ComputerUseStdioMcpServer(runtime)
    _rpc(server, 'tools/call', {'name': 'cu_state', 'arguments': {'window_hint': 'phantom', 'image_profile': 'crisp'}})
    before_calls = len([m for m, _ in svc.calls if m == 'get_window_state'])
    act = _rpc(server, 'tools/call', {
        'name': 'cu_act',
        'arguments': {'window_hint': 'phantom', 'steps': [{'action': 'wait', 'ms': 10}] * 16, 'return_screenshot': False},
    })
    assert act['result']['isError'] is False
    after_calls = len([m for m, _ in svc.calls if m == 'get_window_state'])
    assert after_calls == before_calls

    # 3. Natural control aliases & case-insensitive keys work cleanly.
    assert len(resolve_live_controls(['all'])) == len(resolve_live_controls('all'))
    assert 'f' in resolve_live_controls(['keyboard'])
    assert 'mouse_left' in resolve_live_controls(['mouse'])
    assert resolve_live_controls(['F', 'Escape', 'Space']) == ('f', 'esc', 'space')

    # 4. OEM punctuation keys (e.g. UE console backtick `) are supported by chord().
    orig_send = windows_input.send
    sent: list[int] = []
    windows_input.send = lambda item: sent.append(item.value.ki.wVk)
    try:
        for key in ('`', '~', '-', '=', '[', ']', '\\', ';', "'", ',', '.', '/', 'ctrl+`'):
            windows_input.chord(key, None, lambda: None)
    finally:
        windows_input.send = orig_send
    assert 0xC0 in sent

    # 5. Oversized array validation error keeps the exact limit reason instead of truncating it away.
    _, err = validate_tool_arguments(
        'cu_act',
        {'steps': [{'action': 'click', 'x': 10, 'y': 20}] * 14},
        {'type': 'object', 'properties': {'steps': {'type': 'array', 'maxItems': 12}}},
    )
    assert err is not None and 'array has 14 items, maximum is 12' in err
