"""Regression tests for Windows stdin-pipe + native DLL init deadlock in ACP stdio."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_computer_use_mcp_config_discovery_does_not_import_heavy_runtime():
    """Loading built-in Computer Use MCP configs must stay free of numpy/realtime imports."""
    script = (
        "import json, sys; "
        "from nodes.agent_mcp_loader import _computer_use_mcp_servers; "
        "servers = _computer_use_mcp_servers(); "
        "forbidden = [name for name in ('numpy', 'src.computer_use.realtime', 'src.computer_use.mcp', 'src.computer_use.complex_mcp') if name in sys.modules]; "
        "print(json.dumps({'servers': sorted(servers), 'forbidden': forbidden}))"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    assert payload["forbidden"] == []
    assert "agentpark-computer-use" in payload["servers"]
    assert "agentpark-computer-use-complex" in payload["servers"]


def test_detach_rpc_stdin_prevents_worker_thread_numpy_import_deadlock():
    """Detaching ACP stdin off fd 0 / STD_INPUT_HANDLE prevents Windows pipe+DLL init deadlocks."""
    script = (
        "import os, sys, threading\n"
        "from src.acp_agent.launch import _detach_rpc_stdin\n"
        "rpc_input, owns = _detach_rpc_stdin()\n"
        "assert owns is True\n"
        "def work():\n"
        "    import numpy\n"
        "    print('NUMPY_IMPORTED', numpy.__name__, file=sys.stderr, flush=True)\n"
        "    os._exit(0)\n"
        "threading.Thread(target=work, daemon=True).start()\n"
        "rpc_input.readline()\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", script],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        rc = proc.wait(timeout=10)
        stderr_text = proc.stderr.read().decode("utf-8", "replace")
        assert rc == 0, stderr_text
        assert "NUMPY_IMPORTED numpy" in stderr_text
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if proc.stdin:
            proc.stdin.close()
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()
