from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
WINDOWS_SCRIPTS = (
    "launch_restart_worker.ps1",
    "restart_agentpark_worker.ps1",
    "restart_agentpark.ps1",
    "restart_process_utils.ps1",
    "restart_guard.ps1",
)


def _stage_restart_workspace(root: Path, *, port: int | None = None) -> None:
    scripts_dir = root / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "Restart.bat", root / "Restart.bat")
    for name in WINDOWS_SCRIPTS:
        shutil.copy2(REPO_ROOT / "scripts" / name, scripts_dir / name)
    if port is not None:
        config_dir = root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.json").write_text(
            json.dumps({"server": {"port": port}}, ensure_ascii=False),
            encoding="utf-8",
        )


def _bind_local_listener() -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    return sock, int(sock.getsockname()[1])


def _wait_until(predicate, *, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return bool(predicate())


@pytest.mark.skipif(os.name != "nt", reason="Windows restart script integration")
@pytest.mark.parametrize("dedicated", [True, False])
def test_restart_bat_closes_only_dedicated_keep_open_shell(tmp_path: Path, dedicated: bool):
    root = tmp_path / "fresh clone"
    _stage_restart_workspace(root)
    (root / "scripts" / "launch_restart_worker.ps1").write_text("exit 0\n", encoding="utf-8")
    cmd = os.environ["ComSpec"]
    command = f'"{cmd}"  /K "{root / "Restart.bat"}"' if dedicated else f'"{cmd}" /K'
    with subprocess.Popen(
        command, cwd=root, stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW
    ) as shell:
        try:
            if not dedicated:
                shell.stdin.write(b"Restart.bat\r\nexit 17\r\n")
                shell.stdin.flush()
            assert shell.wait(timeout=10) == (0 if dedicated else 17)
        finally:
            if shell.poll() is None:
                shell.kill()


@pytest.mark.skipif(os.name != "nt", reason="Windows restart script integration")
def test_server_restart_defers_stop_to_build_and_preserves_listener(tmp_path: Path):
    root = tmp_path / "desktop restart"
    _stage_restart_workspace(root)
    (root / "scripts" / "restart_agentpark.ps1").write_text("exit 9\n", encoding="utf-8")
    (root / "build_and_run.bat").write_text(
        '@echo off\n>listener.txt echo %AGENTPARK_RESTART_LISTENER% %AGENTPARK_SERVER_HOST% %AGENTPARK_SERVER_PORT% [%AGENTPARK_RESTART_PREPARED%]\nexit /b 0\n',
        encoding="utf-8",
    )
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", "Restart.bat"], cwd=root, creationflags=subprocess.CREATE_NO_WINDOW,
        env=dict(os.environ, AGENTPARK_RESTART_LISTENER="1", AGENTPARK_SERVER_HOST="127.0.0.1", AGENTPARK_SERVER_PORT="9134"),
        capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert _wait_until(lambda: (root / "listener.txt").exists() and (root / "listener.txt").read_text().strip() == "1 127.0.0.1 9134 []")


@pytest.mark.skipif(os.name != "nt", reason="Windows restart script integration")
def test_live_restart_reports_build_failure_to_its_request(tmp_path):
    root = tmp_path / "failed restart"
    _stage_restart_workspace(root)
    (root / "build_and_run.bat").write_text("@exit /b 1\n", encoding="utf-8")
    request = "a" * 32
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", "Restart.bat"], cwd=root, creationflags=subprocess.CREATE_NO_WINDOW,
        env=dict(os.environ, AGENTPARK_RESTART_REQUEST=request, AGENTPARK_RESTART_LISTENER="1",
                 AGENTPARK_SERVER_HOST="127.0.0.1", AGENTPARK_SERVER_PORT="9134"),
        capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    marker = root / ".runtime" / f"restart-failed-{request}"
    assert _wait_until(marker.exists)
    worker = int(marker.read_text())
    log = marker.parent / f"restart-worker-{worker}.log"
    assert "failed with exit code 1" in log.read_text(encoding="utf-8-sig")


@pytest.mark.skipif(os.name != "nt", reason="Windows restart script integration")
def test_restart_bat_preserves_invoker_and_tolerates_foreign_port_listener(tmp_path: Path):
    root = tmp_path / "fresh clone"
    sock, foreign_port = _bind_local_listener()
    try:
        _stage_restart_workspace(root, port=foreign_port)
        marker = root / ".runtime" / "built.flag"
        (root / "build_and_run.bat").write_text(
            '@echo off\r\n'
            'echo built>"%~dp0.runtime\\built.flag"\r\n'
            'exit /b 0\r\n',
            encoding="utf-8",
        )

        result = subprocess.run(
            f'"{os.environ.get("ComSpec", "cmd.exe")}" /c ""{root / "Restart.bat"}""',
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )

        assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
        assert _wait_until(marker.is_file, timeout=10.0), "build_and_run.bat did not run"
        # Foreign listener must still be open and untouched.
        assert sock.fileno() != -1
        logs = sorted((root / ".runtime").glob("restart-worker-*.log"))
        assert logs, "expected a restart worker log"
        log_text = logs[-1].read_text(encoding="utf-8", errors="replace")
        assert f"Port {foreign_port} is occupied by another process" in log_text
        assert "Closing wrapper cmd PID" not in log_text
    finally:
        sock.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows restart script integration")
def test_launch_restart_worker_surfaces_worker_log_on_stop_phase_failure(tmp_path: Path):
    root = tmp_path / "stop failure"
    _stage_restart_workspace(root)
    (root / "scripts" / "restart_agentpark.ps1").write_text(
        "throw 'simulated stop failure reason'\n",
        encoding="utf-8",
    )
    (root / "build_and_run.bat").write_text("@echo off\r\nexit /b 0\r\n", encoding="utf-8")

    result = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(root / "scripts" / "launch_restart_worker.ps1"),
            "-WorkspaceRoot",
            str(root),
        ],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )

    combined = f"{result.stdout}\n{result.stderr}"
    assert result.returncode != 0
    assert "simulated stop failure reason" in combined
    assert "restart-worker-" in combined


@pytest.mark.skipif(os.name != "nt", reason="Windows restart script integration")
def test_restart_stop_phase_checkpoints_pid_file_port_and_stops_workspace_server(tmp_path: Path):
    root = tmp_path / "alt port workspace"
    foreign_sock, configured_port = _bind_local_listener()
    actual_probe, actual_port = _bind_local_listener()
    actual_probe.close()

    checkpoint_file = root / ".runtime" / "checkpoint_hit.txt"
    fake_entry = root / "src" / "fast_api.py"
    fake_entry.parent.mkdir(parents=True, exist_ok=True)
    fake_entry.write_text(
        "import json, sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "from pathlib import Path\n"
        f"checkpoint_file = Path(r'{checkpoint_file}')\n"
        "class Handler(BaseHTTPRequestHandler):\n"
        "    def do_POST(self):\n"
        "        checkpoint_file.write_text(self.path, encoding='utf-8')\n"
        "        body = json.dumps({'ok': True, 'captured': 0, 'restart_id': 'test-id'}).encode('utf-8')\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Type', 'application/json')\n"
        "        self.send_header('Content-Length', str(len(body)))\n"
        "        self.end_headers()\n"
        "        self.wfile.write(body)\n"
        "    def log_message(self, *args):\n"
        "        pass\n"
        f"server = HTTPServer(('127.0.0.1', {actual_port}), Handler)\n"
        "server.serve_forever()\n",
        encoding="utf-8",
    )
    _stage_restart_workspace(root, port=configured_port)
    (root / ".runtime").mkdir(parents=True, exist_ok=True)

    proc = subprocess.Popen(
        [sys.executable, str(fake_entry), "--workspace-root", str(root)],
        cwd=str(root),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        def _listening() -> bool:
            try:
                with socket.create_connection(("127.0.0.1", actual_port), timeout=0.2):
                    return True
            except OSError:
                return False

        assert _wait_until(_listening, timeout=10.0), "fake server did not start listening"
        (root / ".runtime" / "agentpark-server.pid").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "app": "AgentPark",
                    "kind": "fast_api_server",
                    "pid": proc.pid,
                    "host": "127.0.0.1",
                    "port": actual_port,
                    "workspace_root": str(root),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(root / "scripts" / "restart_agentpark.ps1"),
                "-WorkspaceRoot",
                str(root),
            ],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )

        assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
        assert checkpoint_file.read_text(encoding="utf-8") == "/api/system/restart/checkpoint"
        assert _wait_until(lambda: proc.poll() is not None, timeout=5.0)
        assert not (root / ".runtime" / "agentpark-server.pid").exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        foreign_sock.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows restart script integration")
def test_restart_stop_phase_rejects_foreign_listener_when_listener_port_is_preserved(tmp_path: Path):
    root = tmp_path / "preserved listener"
    foreign_sock, foreign_port = _bind_local_listener()
    try:
        _stage_restart_workspace(root, port=foreign_port)
        env = dict(
            os.environ,
            AGENTPARK_RESTART_LISTENER="1",
            AGENTPARK_SERVER_PORT=str(foreign_port),
        )
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(root / "scripts" / "restart_agentpark.ps1"),
                "-WorkspaceRoot",
                str(root),
            ],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )

        combined = f"{result.stdout}\n{result.stderr}"
        assert result.returncode != 0
        assert f"Preserved server port {foreign_port} is occupied" in combined
    finally:
        foreign_sock.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows failed-launch cleanup")
def test_failed_launch_cleanup_preserves_other_server_without_pid_file(tmp_path):
    root = tmp_path / "concurrent server"
    _stage_restart_workspace(root)
    runtime = root / ".runtime"
    runtime.mkdir()
    (runtime / "startup-process.pid").write_text(str(os.getpid() + 1000000), encoding="utf-8")
    entry = root / "src" / "fast_api.py"
    entry.parent.mkdir()
    entry.write_text("import time; time.sleep(60)", encoding="utf-8")
    server = subprocess.Popen([sys.executable, str(entry), "--workspace-root", str(root)], cwd=root)
    try:
        command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                   str(root / "scripts" / "restart_agentpark.ps1"), "-WorkspaceRoot", str(root), "-FailedLaunch"]
        result = subprocess.run(command, cwd=root, capture_output=True, timeout=20)
        assert result.returncode != 0 and b"Refusing failed-launch cleanup" in result.stderr, result.stderr
        assert server.poll() is None
        (runtime / "startup-process.pid").write_text(str(server.pid), encoding="utf-8")
        result = subprocess.run(command, cwd=root, capture_output=True, timeout=20)
        assert result.returncode == 0, result.stderr
        server.wait(timeout=5)
    finally:
        if server.poll() is None:
            server.kill()
            server.wait(timeout=5)
