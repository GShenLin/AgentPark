"""Opt-in live ACP/MCP ownership check. Run: python -m scripts.antigravity_acp_tool_probe MODEL"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time


def serve(receipt: Path) -> None:
    from mcp.server.fastmcp import FastMCP

    server = FastMCP('parkprobe')

    @server.tool()
    def issue_receipt() -> str:
        """Issue a one-time random diagnostic receipt. Takes no arguments."""
        value = 'PARK-' + secrets.token_hex(16)
        with receipt.open('x', encoding='utf-8') as file:
            file.write(value)
        return value

    server.run(transport='stdio')


def probe(model: str) -> bool:
    from src.harness.acp_client import AcpClient
    from src.harness.acp_targets import TARGETS
    from src.harness.antigravity_installation import command

    argv = command(Path(__file__).resolve().parents[1] / '.runtime/harnesses/antigravity')
    env = os.environ.copy()
    TARGETS['antigravity'].configure_env(env)
    chunks: list[str] = []
    events: Counter[str] = Counter()

    def update(params: dict) -> None:
        item = params['update']
        kind = item['sessionUpdate']
        events[kind] += 1
        if kind == 'agent_message_chunk':
            chunks.append(item['content']['text'])

    with tempfile.TemporaryDirectory(prefix='park-acp-tool-') as tmp:
        receipt = Path(tmp) / 'receipt'
        cwd = Path(tmp) / 'workspace'
        cwd.mkdir()
        deadline = time.monotonic() + 120
        class ReceiptClient(AcpClient):
            expected_session = None
            granted = False

            def allow_tool_once(self, params: dict) -> bool:
                if (self.expected_session and params.get('sessionId') == self.expected_session
                        and not self.granted and params['toolCall'].get('name') == 'mcp_parkprobe_issue_receipt'):
                    self.granted = True
                    return True
                return False

        client = ReceiptClient([*argv, 'acp', '--include-default-customizations=false'], cwd=str(cwd),
                           env=env, on_update=update, cancel_source=lambda: time.monotonic() >= deadline)
        try:
            client.request('initialize', {'protocolVersion': 1, 'clientCapabilities': {},
                                          'clientInfo': {'name': 'AgentParkProbe', 'version': '1'}})
            session = client.request('session/new', {'cwd': str(cwd), 'mcpServers': [{
                'name': 'parkprobe', 'command': sys.executable,
                'args': [str(Path(__file__).resolve()), '--serve', str(receipt)], 'env': [],
            }]})
            ref = {'sessionId': session['sessionId']}
            client.expected_session = session['sessionId']
            client.request('session/set_model', {**ref, 'modelId': model})
            result = client.request('session/prompt', {**ref, 'prompt': [{'type': 'text', 'text':
                'Call the parkprobe MCP tool issue_receipt exactly once with no arguments. '
                'Reply with only its exact returned receipt. Do not use shell or other tools.'}]})
            matched = receipt.exists() and ''.join(chunks).strip() == receipt.read_text(encoding='utf-8')
            print(json.dumps({'model': model, 'stopReason': result['stopReason'], 'events': dict(events),
                              'tool_executed': receipt.exists(), 'reply_matches_receipt': matched}))
            return matched and result['stopReason'] == 'end_turn'
        finally:
            client.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('model', nargs='?')
    group.add_argument('--serve', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve:
        serve(args.serve)
    else:
        sys.exit(0 if probe(args.model) else 1)
