"""Exercise Rust consent through the launcher's real console and log redirections."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig

import pytest


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows launcher")
ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("scenario,answer,expected", [
    ("absent", b"Y\n", 0),
    ("old", b"y\n", 0),
    ("wrong_host", b"N\n", 2),
    ("absent", b"\n", 2),
    ("absent", b"", 2),
    ("hidden", b"Y\n", 2),
    ("broken_install", b"Y\n", 2),
    ("current", b"", 0),
])
def test_rust_consent(tmp_path, scenario, answer, expected):
    root = tmp_path / "test workspace"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    desktop = root / "desktop/tauri-host"
    desktop.mkdir(parents=True)
    shutil.copyfile(ROOT / "desktop/tauri-host/Cargo.toml", desktop / "Cargo.toml")
    shutil.copyfile(ROOT / "scripts/windows_rust_build.py", scripts / "windows_rust_build.py")
    launcher = (ROOT / "build_and_run.bat").read_text(encoding="utf-8")
    (root / "build_and_run.bat").write_text(
        launcher[:launcher.index("\ncall :ensure_rg")] +
        "\nexit /b 0\n:run_companion\nexit /b 0\n:maybe_pause\nexit /b 0\n", encoding="utf-8")
    (scripts / "bootstrap_windows_toolchain.bat").write_text(
        f'@set "PYTHON_EXE={sys.executable}"\n@exit /b 0\n', encoding="utf-8")
    (scripts / "repair_startup.bat").write_text("@echo repair>repair.txt\n@exit /b 9\n")
    for name in ("build_native_rust", "ensure_node_window_runtime"):
        (scripts / f"{name}.ps1").write_text(
            "$ErrorActionPreference = 'Stop'\n"
            "Get-FileHash -LiteralPath $PSCommandPath -Algorithm SHA256 | Out-Null\n"
            f"Add-Content builds.txt '{name}'\n", encoding="utf-8")

    # Exclude the user's Rust installation and WinGet completely.
    binaries = root / "bin"
    binaries.mkdir()
    arch = {"win-amd64": "x86_64", "win-arm64": "aarch64", "win32": "i686"}[sysconfig.get_platform()]
    host = f"{arch}-pc-windows-msvc"
    current = f"@echo release: 1.100.1\n@echo host: {host}\n"
    (root / "current.cmd").write_text(current)
    if scenario in ("old", "current", "wrong_host"):
        (binaries / "rustc.cmd").write_text(current)
        (binaries / "cargo.cmd").write_text({
            "old": current.replace("1.100.1", "1.91.0"),
            "current": current,
            "wrong_host": current.replace("msvc", "gnu"),
        }[scenario])
    (root / "installer.cmd").write_text(
        "@echo %*>>rustup.txt\n@copy /y current.cmd bin\\rustc.cmd >nul\n"
        + ("" if scenario == "broken_install" else "@copy /y current.cmd bin\\cargo.cmd >nul\n"))
    if scenario == "old":
        shutil.copyfile(root / "installer.cmd", binaries / "rustup.cmd")
    (binaries / "winget.cmd").write_text(
        "@echo %*>>winget.txt\n@copy /y installer.cmd bin\\rustup.cmd >nul\n")
    system = Path(os.environ["SystemRoot"]) / "System32"
    # Simulate a parent shell whose Utility module lacks Windows PowerShell's Get-FileHash.
    utility = root / "modules/Microsoft.PowerShell.Utility"
    utility.mkdir(parents=True)
    (utility / "Microsoft.PowerShell.Utility.psm1").write_text(
        "function Get-FileHash { throw 'Incompatible parent module' }\n", encoding="utf-8")
    env = {**os.environ, "CARGO_HOME": str(root), "AGENTPARK_NO_PAUSE": "1",
           "PSMODULEPATH": os.pathsep.join(map(str, [utility.parent, system / "WindowsPowerShell/v1.0/Modules"])),
           "AGENTPARK_HIDDEN_LAUNCH": "1" if scenario == "hidden" else "0",
           "AGENTPARK_STARTUP_LOG": str(root / "startup.log"),
           "PATH": os.pathsep.join(map(str, [system, system / "WindowsPowerShell/v1.0"]))}
    env.pop("AGENTPARK_STARTUP_READY_FILE", None)
    result = subprocess.run(["cmd.exe", "/d", "/c", "build_and_run.bat"], cwd=root,
                            env=env, input=answer, capture_output=True, timeout=20)
    assert result.returncode == expected, (result.stdout, result.stderr, (root / "startup.log").read_bytes())
    assert (b"[y/N]" in result.stdout) == (scenario not in ("current", "hidden"))
    assert not (root / "repair.txt").exists()
    approved = answer.strip().lower() == b"y" and scenario != "hidden"
    assert (root / "winget.txt").exists() == (approved and scenario != "old")
    assert (root / "rustup.txt").exists() == approved
    if approved:
        assert f"toolchain install stable-{host}" in (root / "rustup.txt").read_text()
    if expected:
        assert not (root / "builds.txt").exists()
    else:
        assert (root / "builds.txt").read_text().splitlines() == ["build_native_rust", "ensure_node_window_runtime"]
