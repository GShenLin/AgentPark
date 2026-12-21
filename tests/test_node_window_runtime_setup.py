"""Exercise the Windows Tauri desktop host build script without invoking real cargo."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/ensure_node_window_runtime.ps1'
pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows desktop runtime setup')


@pytest.mark.parametrize('scenario,success,builds', [
    ('up_to_date', True, False),
    ('missing_binary', True, True),
    ('stale_binary', True, True),
    ('cargo_failure', False, True),
    ('missing_output', False, True),
])
def test_tauri_host_build_is_verified_and_only_runs_when_needed(tmp_path, scenario, success, builds):
    root = tmp_path / 'workspace with spaces'
    host = root / 'desktop/tauri-host'
    (host / 'src').mkdir(parents=True)
    manifest = host / 'Cargo.toml'
    manifest.write_text('[package]\nname = "agentpark-desktop"\nversion = "0.1.0"\n', encoding='utf-8')
    src_file = host / 'src/main.rs'
    src_file.write_text('fn main() {}\n', encoding='utf-8')

    bin_path = host / 'bin/AgentParkDesktop.exe'
    if scenario in {'up_to_date', 'stale_binary'}:
        bin_path.parent.mkdir(parents=True, exist_ok=True)
        bin_path.write_bytes(b'old-exe')
        now = time.time()
        if scenario == 'up_to_date':
            os.utime(src_file, (now - 120, now - 120))
            os.utime(manifest, (now - 120, now - 120))
            os.utime(bin_path, (now - 10, now - 10))
        else:
            os.utime(bin_path, (now - 120, now - 120))
            os.utime(src_file, (now - 10, now - 10))

    binaries = tmp_path / 'bin'
    binaries.mkdir()
    fake_cargo = binaries / 'fake_cargo.py'
    fake_cargo.write_text('''import json, os, pathlib, sys
manifest = pathlib.Path(sys.argv[sys.argv.index('--manifest-path') + 1])
host = manifest.parent
(host / 'cargo-args.json').write_text(json.dumps(sys.argv[1:]), encoding='utf-8')
scenario = os.environ['RUNTIME_TEST_SCENARIO']
if scenario == 'cargo_failure':
    sys.exit(17)
if scenario == 'missing_output':
    sys.exit(0)
out = host / 'target/release/AgentParkDesktop.exe'
out.parent.mkdir(parents=True, exist_ok=True)
out.write_bytes(b'new-exe')
''', encoding='utf-8')
    (binaries / 'cargo.cmd').write_text(
        f'@echo off\n"{sys.executable}" "{fake_cargo}" %*\nexit /b %errorlevel%\n', encoding='utf-8')
    env = {
        **os.environ,
        'PATH': str(binaries) + os.pathsep + os.environ['PATH'],
        'USERPROFILE': str(tmp_path / 'no-real-cargo'),
        'RUNTIME_TEST_SCENARIO': scenario,
    }
    result = subprocess.run(
        ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
         str(SCRIPT), '-WorkspaceRoot', str(root)],
        env=env, capture_output=True, timeout=20,
    )
    assert (result.returncode == 0) is success, result.stdout + result.stderr
    invocation = host / 'cargo-args.json'
    assert invocation.exists() is builds
    if builds:
        assert json.loads(invocation.read_text(encoding='utf-8')) == [
            'build', '--release', '--manifest-path', str(manifest),
        ]
    if success and builds:
        assert bin_path.read_bytes() == b'new-exe'
