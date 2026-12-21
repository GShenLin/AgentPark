import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


def test_write_server_pid_file_records_runtime_contract(tmp_path):
    from src import server_pid_file

    pid_path = server_pid_file.write_server_pid_file("127.0.0.1", 9107, workspace_root=str(tmp_path))

    assert pid_path == os.path.join(str(tmp_path), ".runtime", "agentpark-server.pid")
    payload = json.loads((tmp_path / ".runtime" / "agentpark-server.pid").read_text(encoding="utf-8"))

    assert payload["schema_version"] == server_pid_file.PID_FILE_SCHEMA_VERSION
    assert payload["app"] == "AgentPark"
    assert payload["kind"] == "fast_api_server"
    assert payload["pid"] == os.getpid()
    assert payload["host"] == "127.0.0.1"
    assert payload["port"] == 9107
    assert payload["workspace_root"] == str(tmp_path)


def test_remove_server_pid_file_preserves_newer_owner(tmp_path):
    from src import server_pid_file

    pid_path = server_pid_file.write_server_pid_file("127.0.0.1", 9108, workspace_root=str(tmp_path))

    server_pid_file.remove_server_pid_file(pid_path, expected_pid=os.getpid() + 1)
    assert os.path.exists(pid_path)

    server_pid_file.remove_server_pid_file(pid_path, expected_pid=os.getpid())
    assert not os.path.exists(pid_path)


def test_duplicate_server_cannot_replace_or_remove_live_pid(tmp_path):
    from src.server_pid_file import server_instance_lock, write_server_pid_file

    with server_instance_lock(str(tmp_path)):
        pid_file = Path(write_server_pid_file("127.0.0.1", 8766, str(tmp_path)))
        original = pid_file.read_bytes()
        result = subprocess.run(
            [sys.executable, "-c",
             "import sys; from src import fast_api; "
             "fast_api.read_server_settings = lambda: dict(host='127.0.0.1', port=8766); "
             "fast_api._serve_workspace = lambda *_: sys.exit(42); fast_api.main([])"],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "AGENTPARK_WORKSPACE_ROOT": str(tmp_path)},
            capture_output=True, timeout=15,
        )
        assert result.returncode != 0 and b"already running" in result.stderr, result.stderr
        assert pid_file.read_bytes() == original
        with server_instance_lock(str(tmp_path / "other")):
            pass
    assert not pid_file.exists()


def test_abnormal_exit_releases_server_lock_and_stale_pid_is_replaced(tmp_path):
    from src.server_pid_file import server_instance_lock, write_server_pid_file

    script = """import os, sys
from src.server_pid_file import server_instance_lock, write_server_pid_file
with server_instance_lock(sys.argv[1]):
    write_server_pid_file("127.0.0.1", 8766, sys.argv[1])
    os._exit(3)
"""
    child = subprocess.run([sys.executable, "-c", script, str(tmp_path)],
                           cwd=Path(__file__).resolve().parents[1], timeout=10)
    assert child.returncode == 3
    with pytest.raises(RuntimeError, match="startup failed"):
        with server_instance_lock(str(tmp_path)):
            path = Path(write_server_pid_file("127.0.0.1", 8766, str(tmp_path)))
            assert json.loads(path.read_text(encoding="utf-8"))["pid"] == os.getpid()
            raise RuntimeError("startup failed")
    assert not path.exists()
