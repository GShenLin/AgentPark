"""Line-delimited JSON-RPC 2.0 Stdio MCP server for Computer Use Complex Mode."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any, TextIO

from src.computer_use_settings import ComputerUseComplexSettings, load_computer_use_settings
from src.workspace_settings import get_workspace_root
from .runner import ComplexTaskRunner
from .schemas import build_complex_tool_definitions

SERVER_VERSION = '1.0.0'
DEFAULT_PROTOCOL_VERSION = '2024-11-05'
_PROJECT_ROOT = str(Path(__file__).resolve().parents[3])


def build_computer_use_complex_stdio_mcp_config(
    cfg: ComputerUseComplexSettings | None = None,
    *,
    workspace_root: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build the built-in AgentPark MCP server entry for Computer Use (Complex Mode)."""
    settings = cfg or load_computer_use_settings().complex
    root = str(workspace_root or get_workspace_root()).strip()
    env: dict[str, str] = {
        'AGENTPARK_WORKSPACE_ROOT': root,
        'PYTHONPATH': _PROJECT_ROOT,
        'PYTHONUTF8': '1',
        'PYTHONIOENCODING': 'utf-8',
    }
    return settings.server_name, {
        'label': 'Computer Use (Complex Mode)',
        'description': 'Goal-level autonomous Coach + 60Hz reflex/SubPolicy + FlightRecorder controller for complex PC games and workflows.',
        'transport': 'stdio',
        'command': sys.executable,
        'args': ['-m', 'src.computer_use.complex_mcp'],
        'cwd': root,
        'env': env,
    }


class ComputerUseComplexStdioMcpServer:
    """Thin 3-tool Stdio MCP server delegating autonomous closed-loop execution to ComplexTaskRunner."""

    def __init__(self, runner: ComplexTaskRunner | None = None) -> None:
        self.runner = runner or ComplexTaskRunner()
        self._tools = build_complex_tool_definitions()

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        request_id = message.get('id')
        has_id = 'id' in message and request_id is not None
        method = message.get('method')
        params = message.get('params') if isinstance(message.get('params'), dict) else {}

        if not isinstance(method, str) or not method:
            if not has_id:
                return None
            return {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': -32600, 'message': 'Invalid JSON-RPC request.'}}

        if method == 'notifications/initialized' or method.startswith('notifications/'):
            return None

        if method == 'initialize':
            cfg = self.runner.complex_settings()
            req_ver = params.get('protocolVersion')
            version = req_ver if isinstance(req_ver, str) and req_ver.strip() else DEFAULT_PROTOCOL_VERSION
            result = {
                'protocolVersion': version,
                'capabilities': {'tools': {}},
                'serverInfo': {'name': cfg.server_name, 'version': SERVER_VERSION},
                'instructions': (
                    'Goal-level Computer Use (Complex Mode) MCP server. Call cu_complex_start with a clear goal and '
                    'window_hint to launch an autonomous Coach + 60Hz reflex/SubPolicy + FlightRecorder loop. '
                    'Monitor with cu_complex_status (supports wait_sec + inline JPEG). To steer or correct tactics mid-run, '
                    'call cu_complex_start again on the same window with a new hint/goal (restart=false keeps live session and '
                    'telemetry intact). Always stop with cu_complex_stop when aborting.'
                ),
            }
            return {'jsonrpc': '2.0', 'id': request_id, 'result': result} if has_id else None

        if method == 'ping':
            return {'jsonrpc': '2.0', 'id': request_id, 'result': {}} if has_id else None

        if method == 'tools/list':
            return {'jsonrpc': '2.0', 'id': request_id, 'result': {'tools': self._tools}} if has_id else None

        if method == 'tools/call':
            tool_name = params.get('name')
            tool_args = params.get('arguments')
            if not isinstance(tool_name, str) or not tool_name.strip():
                return (
                    {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': -32602, 'message': 'tools/call requires tool name.'}}
                    if has_id else None
                )
            if tool_args is None:
                tool_args = {}
            if not isinstance(tool_args, dict):
                return (
                    {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': -32602, 'message': 'tools/call arguments must be an object.'}}
                    if has_id else None
                )
            try:
                call_result = self.runner.call_tool(tool_name.strip(), tool_args)
            except KeyError as exc:
                return (
                    {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': -32602, 'message': str(exc)}}
                    if has_id else None
                )
            except Exception as exc:
                call_result = {
                    'content': [{'type': 'text', 'text': json.dumps({'status': 'error', 'error': str(exc)}, ensure_ascii=False)}],
                    'isError': True,
                }
            return {'jsonrpc': '2.0', 'id': request_id, 'result': call_result} if has_id else None

        if not has_id:
            return None
        return {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': -32601, 'message': f'Method not found: {method}'}}

    def handle_line(self, raw_line: str) -> str | None:
        line = str(raw_line or '').strip()
        if not line:
            return None
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError as exc:
            return json.dumps({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': str(exc)}})
        if not isinstance(parsed, dict):
            return json.dumps({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'Invalid JSON-RPC payload.'}})
        reply = self.handle_message(parsed)
        return json.dumps(reply, ensure_ascii=False) if reply is not None else None

    def serve(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
        if stdin is None and hasattr(sys.stdin, 'reconfigure'):
            sys.stdin.reconfigure(encoding='utf-8')
        if stdout is None and hasattr(sys.stdout, 'reconfigure'):
            sys.stdout.reconfigure(encoding='utf-8', newline='\n')
        if stdin is None and stdout is None and hasattr(sys.stderr, 'reconfigure'):
            sys.stderr.reconfigure(encoding='utf-8', errors='backslashreplace')
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        try:
            for line in in_stream:
                reply = self.handle_line(line)
                if reply is not None:
                    out_stream.write(reply + '\n')
                    out_stream.flush()
        finally:
            self.runner.close_all()
        return 0


def main() -> int:
    return ComputerUseComplexStdioMcpServer().serve()
