"""Exercise the real batch recovery loop without a provider, build or live server."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.skipif(os.name != "nt", reason="Windows startup entry point")
@pytest.mark.parametrize("scenario,expected_exit,builds,repairs", [
    ("success", 0, 1, 0), ("repaired", 0, 2, 1),
    ("persistent", 42, 4, 3), ("repair_failed", 9, 1, 1),
    ("missing_dependency", 42, 1, 1),
])
def test_direct_build_launcher_owns_bounded_recovery(tmp_path, scenario, expected_exit, builds, repairs):
    root = tmp_path / "direct launch with spaces"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    canonical = (Path(__file__).resolve().parents[1] / "build_and_run.bat").read_text(encoding="utf-8")
    # Replace only the expensive preparation and interactive CLI subroutines.
    # The actual top-level recovery, logging, retry and readiness handoff run unchanged.
    start = canonical.index("\n:prepare_startup")
    end = canonical.index("\n:maybe_pause", start)
    outcome = "exit /b 0" if scenario == "success" else (
        'if exist "%~dp0repaired" exit /b 0\nexit /b 42' if scenario == "repaired" else "exit /b 42")
    prepare = (
        '\n:prepare_startup\necho build>>"%~dp0builds.txt"\n'
        'echo simulated build failure evidence\n' + outcome + '\n'
        ':run_companion\necho cli>"%~dp0cli.txt"\nexit /b 0\n'
    )
    (root / "build_and_run.bat").write_text(canonical[:start] + prepare + canonical[end:], encoding="utf-8")
    repair_exit = {"repair_failed": 9, "missing_dependency": 79}.get(scenario, 0)
    (scripts / "repair_startup.bat").write_text(
        '@echo off\nif not exist "%~1" exit /b 7\n'
        'findstr /c:"simulated build failure evidence" "%~1" >nul\nif errorlevel 1 exit /b 8\n'
        'echo repair>>"%~dp0../repairs.txt"\necho done>"%~dp0../repaired"\n'
        f'exit /b {repair_exit}\n', encoding="utf-8")
    env = {**os.environ, "AGENTPARK_NO_PAUSE": "1", "AGENTPARK_STARTUP_READY_FILE": str(root / "ready")}
    env.pop("AGENTPARK_STARTUP_LOG", None)
    result = subprocess.run(["cmd.exe", "/d", "/c", str(root / "build_and_run.bat")],
                            cwd=tmp_path, env=env, capture_output=True, timeout=15)
    assert result.returncode == expected_exit, result.stdout.decode(errors="replace") + result.stderr.decode(errors="replace")
    assert len((root / "builds.txt").read_text().splitlines()) == builds
    repair_file = root / "repairs.txt"
    assert (len(repair_file.read_text().splitlines()) if repair_file.exists() else 0) == repairs
    assert (root / "cli.txt").exists() is (expected_exit == 0)
    assert (root / "ready").exists() is (expected_exit == 0)
    transcript = next((root / ".runtime").glob("startup-*.log")).read_text()
    assert transcript.count("simulated build failure evidence") == builds
    assert transcript.count("Starting standalone Companion") == repairs


def test_repair_without_site_packages_reports_missing_module(tmp_path):
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-S", "-m", "src.startup_repair", "--workspace-root", str(root),
         "--failure-log", str(tmp_path / "startup.log")],
        cwd=root, env={**os.environ, "PYTHONPATH": ""}, capture_output=True, timeout=15,
    )
    assert result.returncode == 79, result.stderr
    assert b"No module named" in result.stdout
    assert b"Traceback" not in result.stderr


@pytest.mark.skipif(os.name != "nt", reason="Windows pip invocation")
@pytest.mark.parametrize("override", [None, "https://packages.example.org/simple"])
def test_launcher_pip_index_is_scoped_to_install(tmp_path, override):
    launcher = (Path(__file__).resolve().parents[1] / "build_and_run.bat").read_text(encoding="utf-8")
    install = launcher[launcher.index("rem Use the same index"):launcher.index("\n:launch_prepared_server")]
    update = launcher[launcher.index("\n:run_optional_dependency_update"):launcher.index("\n:start_background_server")]
    # Record the real child process environment without contacting a package server.
    (tmp_path / "pip.py").write_text(
        'import os, pathlib, sys\nassert sys.argv[1:] == ["install", "-e", "."]\n'
        'pathlib.Path("index.txt").write_text(os.environ["PIP_INDEX_URL"])\n', encoding="utf-8")
    script = tmp_path / "install.bat"
    script.write_text(
        '@echo off\nsetlocal EnableDelayedExpansion\nset "AGENTPARK_DEPENDENCY_UPDATE_FAILED=1"\n'
        'set "AGENTPARK_DEPENDENCY_UPDATE_LOG=update.log"\n' + install +
        'if not "%PIP_INDEX_URL%"=="https://blocked.example.org/simple" exit /b 2\nexit /b 0\n' + update,
        encoding="utf-8")
    env = {**os.environ, "PYTHON_EXE": sys.executable, "PIP_INDEX_URL": "https://blocked.example.org/simple"}
    env.pop("AGENTPARK_PIP_INDEX_URL", None)
    if override:
        env["AGENTPARK_PIP_INDEX_URL"] = override
    subprocess.run(["cmd.exe", "/d", "/c", str(script)], cwd=tmp_path, env=env, check=True, timeout=15)
    assert (tmp_path / "index.txt").read_text() == (override or "https://pypi.org/simple")


@pytest.mark.skipif(os.name != "nt", reason="Windows launcher handle lifetime")
def test_concurrent_launch_is_blocked_only_until_ready(tmp_path):
    source = (Path(__file__).resolve().parents[1] / "build_and_run.bat").read_text(encoding="utf-8")
    assert "sync_before_restart" not in source
    script = tmp_path / "build_and_run.bat"
    script.write_text(source[:source.index("\n:prepare_startup")] + """
:prepare_startup
call :progress "Preparing"
set /p "reply="
exit /b 0
:run_companion
echo interactive
set /p "reply="
exit /b 0
""", encoding="utf-8")
    cmd = ["cmd.exe", "/d", "/c", str(script)]
    with subprocess.Popen(cmd, cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT) as first:
        try:
            assert b"Startup transcript" in first.stdout.readline()
            assert b"s] Preparing" in first.stdout.readline()
            duplicate = subprocess.run(cmd, cwd=tmp_path, input=b"", capture_output=True, timeout=5)
            assert duplicate.returncode and b"already in progress" in duplicate.stdout
            first.stdin.write(b"continue\r\n")
            first.stdin.flush()
            assert b"interactive" in first.stdout.readline()
            later = subprocess.run(cmd, cwd=tmp_path, input=b"", capture_output=True, timeout=5)
            assert later.returncode == 0 and b"interactive" in later.stdout
        finally:
            first.communicate(b"done\r\n", timeout=5)


@pytest.mark.skipif(os.name != "nt", reason="Windows UAC elevation entry points")
def test_launchers_request_uac_elevation_by_default_and_honor_opt_out(tmp_path):
    root = Path(__file__).resolve().parents[1]
    build_src = (root / "build_and_run.bat").read_text(encoding="utf-8")
    restart_src = (root / "Restart.bat").read_text(encoding="utf-8")
    for src in (build_src, restart_src):
        assert "fltmc >nul 2>&1" in src
        assert "-Verb RunAs" in src
        assert "AGENTPARK_NO_ELEVATE" in src

    script = tmp_path / "build_and_run.bat"
    script.write_text(
        build_src[:build_src.index("\n:prepare_startup")]
        + "\n:prepare_startup\nexit /b 0\n:run_companion\necho opt_out_ok\nexit /b 0\n",
        encoding="utf-8",
    )
    env = {**os.environ, "AGENTPARK_NO_ELEVATE": "1", "AGENTPARK_NO_PAUSE": "1"}
    env.pop("PYTEST_CURRENT_TEST", None)
    result = subprocess.run(["cmd.exe", "/d", "/c", str(script)], cwd=tmp_path, env=env, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stdout.decode(errors="replace") + result.stderr.decode(errors="replace")
    assert b"opt_out_ok" in result.stdout

