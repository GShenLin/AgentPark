"""JSON-RPC order, request cancellation and process entrypoint checks."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event

import pytest

from src.acp_agent import execution
from src.acp_agent.server import AgentServer


def frames(output):
    return [json.loads(line) for line in output.getvalue().splitlines()]


def test_invalid_frames_and_notifications_do_not_poison_next_request():
    output = io.BytesIO()
    server = AgentServer(output, graph_id="default")
    server.serve(io.BytesIO(b'\xff\n{}\n'
        b'{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":true}}\n'
        b'{"jsonrpc":"2.0","id":"ok","method":"initialize","params":{"protocolVersion":9}}\n'
        b'{"jsonrpc":"2.0","method":"_unknown"}\n'
        b'{"jsonrpc":"2.0","method":"session/cancel","params":{"sessionId":"gone"}}\n'
        b'{"jsonrpc":"2.0","id":1,"method":"_unknown"}\n'))
    result = frames(output)
    assert [msg["id"] for msg in result] == [None, None, 0, "ok", 1]
    assert [msg["error"]["code"] for msg in result if "error" in msg] == [-32700, -32600, -32602, -32601]
    assert result[3]["result"]["protocolVersion"] == 1


@pytest.mark.parametrize("method", ["session/close", "$/cancel_request", "session/cancel"])
def test_cancellation_unblocks_pending_client_requests_and_releases_lease(tmp_path, monkeypatch, method):
    monkeypatch.setenv("AGENTPARK_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.delenv("AGENTPARK_CONFIG_PATH", raising=False)
    config = tmp_path / "config"
    config.mkdir()
    (config / "modelProvider.json").write_text(json.dumps({"providers": {
        "p": {"type": "openai", "model": "tiny", "supportmode": ["chat"]},
    }}), encoding="utf-8")
    (config / "agent-creation-defaults.local.json").write_text('{"provider_id":"p"}', encoding="utf-8")
    requested = Event()

    class Output(io.BytesIO):
        def write(self, data):
            count = super().write(data)
            if json.loads(data).get("method") == "session/request_permission":
                requested.set()
            return count

    output = Output()
    server = AgentServer(output, graph_id="default")
    server.dispatch(0, "initialize", {"protocolVersion": 1})
    launch = {"cwd": str(tmp_path), "mcpServers": []}
    sid = server.dispatch(1, "session/new", launch)["sessionId"]
    params = {"sessionId": sid}

    def blocked(*, request, directory, **kwargs):
        config = json.loads((directory / "config.json").read_text(encoding="utf-8"))
        assert config["collaboration_mode"] == "default"
        request("session/request_permission", params)
        pytest.fail("Pending permission should be cancelled")

    monkeypatch.setattr(execution, "run_turn", blocked)
    server.dispatch("turn", "session/prompt", {**params, "prompt": [{"type": "text", "text": "run"}]})
    worker = server.running[sid].thread
    try:
        assert requested.wait(3)
        server.dispatch(2, "session/set_mode", {**params, "modeId": "plan"})
        server.dispatch(3, "session/set_title", {**params, "title": "My title"})
        assert server.dispatch(4 if method == "session/close" else None, method,
                               {"requestId": "turn"} if method == "$/cancel_request" else params) is None
        worker.join(3)
        assert not worker.is_alive()
        replies = [msg for msg in frames(output) if "result" in msg]
        assert replies[0]["id"] == "turn" and replies[0]["result"] == {"stopReason": "cancelled"}
        if method == "session/close":
            assert replies[1]["id"] == 4 and replies[1]["result"] == {}
        saved = server.dispatch(5, "session/resume", {**params, **launch})
        assert saved["modes"]["currentModeId"] == "plan"
        assert server.dispatch(6, "session/list", {})["sessions"][0]["title"] == "My title"
    finally:
        server.serve(io.BytesIO())


@pytest.mark.skipif(os.name != "nt", reason="Win32 GUI inherited pipe handles")
def test_windowed_entry_uses_redirected_pipes_without_allocating_a_console(tmp_path):
    root = Path(__file__).resolve().parents[1]
    gui = Path(sys.executable).with_name("pythonw.exe")
    if not gui.is_file():
        pytest.skip("No GUI interpreter in this Python installation")
    script = (
        f"import sys; sys.path.insert(0, {str(root)!r}); sys.frozen=True; "
        "original=(sys.stdin,sys.stdout,sys.stderr); sys.stdin=sys.stdout=sys.stderr=None; "
        "from scripts.packaged_server import main; raise SystemExit(main())"
    )
    result = subprocess.run(
        [str(gui), "-I", "-c", script, "acp", "--workspace-root", str(tmp_path)],
        cwd=tmp_path, input=b'{"jsonrpc":"2.0","method":"initialize","id":1,"params":{"protocolVersion":1}}\n',
        capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=20,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert json.loads(result.stdout)["result"]["agentInfo"]["name"] == "agentpark"


@pytest.mark.parametrize("module_name", ["src.mcp.stdio_bridge", "src.remote_workspace.mcp_stdio_server"])
def test_packaged_mcp_stdio_entry_does_not_launch_desktop(module_name, monkeypatch):
    from importlib import import_module
    from scripts import packaged_server

    bridge = import_module(module_name)
    monkeypatch.setattr(sys, "argv", ["AgentPark.exe", "-m", module_name])
    monkeypatch.setattr(bridge, "main", lambda: 17)
    assert packaged_server.main() == 17
