"""Exercise the Windows Tauri desktop host build script without invoking real cargo."""
import json
import os
from contextlib import contextmanager
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/ensure_node_window_runtime.ps1'
pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows desktop runtime setup')


@contextmanager
def deny_file_writes(path):
    """Hold a restrictive handle that denies both writes and rename/delete."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.CreateFileW(str(path), 0x80000000, 1, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        if not kernel32.CloseHandle(handle):
            raise ctypes.WinError(ctypes.get_last_error())


@pytest.fixture(scope='module')
def sleeping_executable(tmp_path_factory):
    """A real Windows image lock, without starting the application or a server."""
    executable = tmp_path_factory.mktemp('desktop-process') / 'host.exe'
    script = executable.with_suffix('.ps1')
    script.write_text('''param([string]$OutputPath)
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition 'public class TestHost {
    public static void Main() { System.Threading.Thread.Sleep(60000); }
}' -OutputAssembly $OutputPath -OutputType ConsoleApplication
''', encoding='utf-8')
    subprocess.run(
        ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
         str(script), '-OutputPath', str(executable)],
        check=True, capture_output=True, timeout=30,
    )
    return executable


@pytest.mark.parametrize('scenario,success,builds', [
    ('up_to_date', True, False),
    ('missing_binary', True, True),
    ('stale_binary', True, True),
    ('cargo_failure', False, True),
    ('missing_output', False, True),
    ('identical_locked', True, True),
    ('changed_locked', False, True),
    ('forced_identical_locked', True, True),
    ('changed_running', True, True),
])
def test_tauri_host_build_is_verified_and_only_runs_when_needed(
    tmp_path, scenario, success, builds, request,
):
    root = tmp_path / 'workspace with spaces'
    host = root / 'desktop/tauri-host'
    (host / 'src').mkdir(parents=True)
    manifest = host / 'Cargo.toml'
    manifest.write_text('[package]\nname = "agentpark-desktop"\nversion = "0.1.0"\n', encoding='utf-8')
    src_file = host / 'src/main.rs'
    src_file.write_text('fn main() {}\n', encoding='utf-8')

    bin_path = host / 'bin/AgentParkDesktop.exe'
    locked = scenario.endswith('_locked')
    running = scenario == 'changed_running'
    if scenario in {'up_to_date', 'stale_binary'} or locked or running:
        bin_path.parent.mkdir(parents=True, exist_ok=True)
        if running:
            shutil.copyfile(request.getfixturevalue('sleeping_executable'), bin_path)
        else:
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
out.write_bytes(b'old-exe' if 'identical' in scenario else b'new-exe')
''', encoding='utf-8')
    (binaries / 'cargo.cmd').write_text(
        f'@echo off\n"{sys.executable}" "{fake_cargo}" %*\nexit /b %errorlevel%\n', encoding='utf-8')
    env = {
        **os.environ,
        'PATH': str(binaries) + os.pathsep + os.environ['PATH'],
        'USERPROFILE': str(tmp_path / 'no-real-cargo'),
        'CARGO_HOME': str(tmp_path / 'no-real-cargo'),
        'RUNTIME_TEST_SCENARIO': scenario,
    }
    command = ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
               str(SCRIPT), '-WorkspaceRoot', str(root)]
    if scenario.startswith('forced_'):
        command.append('-ForceRebuild')
    old_bytes = bin_path.read_bytes() if bin_path.exists() else None
    if running:
        process = subprocess.Popen([str(bin_path)])
        try:
            time.sleep(0.2)
            assert process.poll() is None
            result = subprocess.run(command, env=env, capture_output=True, timeout=20)
            assert process.poll() is None, 'Deployment must preserve the running desktop'
        finally:
            process.terminate()
            process.wait(timeout=10)
    elif locked:
        with deny_file_writes(bin_path):
            result = subprocess.run(command, env=env, capture_output=True, timeout=20)
        assert bin_path.read_bytes() == b'old-exe'
    else:
        result = subprocess.run(command, env=env, capture_output=True, timeout=20)
    assert (result.returncode == 0) is success, result.stdout + result.stderr
    invocation = host / 'cargo-args.json'
    assert invocation.exists() is builds
    if builds:
        assert json.loads(invocation.read_text(encoding='utf-8')) == [
            'build', '--release', '--manifest-path', str(manifest),
        ]
    if success and builds:
        assert bin_path.read_bytes() == (b'old-exe' if 'identical' in scenario else b'new-exe')
    if success and locked:
        assert b'Desktop host runtime unchanged' in result.stdout
    assert not list(bin_path.parent.glob('*.staged.exe'))
    backups = list(bin_path.parent.glob('*.previous.exe'))
    if success and scenario in {'stale_binary', 'changed_running'}:
        assert len(backups) == 1
        assert backups[0].read_bytes() == old_bytes
    else:
        assert not backups
