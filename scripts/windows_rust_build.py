"""Check Windows Rust prerequisites before starting either native build."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
import tomllib


ROOT = Path(__file__).resolve().parents[1]
SETUP_FAILED = 2


def toolchain_problem(host: str, minimum: tuple[int, ...]) -> str | None:
    for tool in ("rustc", "cargo"):
        executable = shutil.which(tool)
        if not executable:
            return f"{tool} was not found."
        result = subprocess.run([executable, "-vV"], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=15)
        if result.returncode:
            return f"{tool} -vV failed ({result.returncode}): {result.stderr.strip()}"
        version = re.search(r"^release: (\d+)\.(\d+)\.(\d+)", result.stdout, re.MULTILINE)
        if not version:
            return f"Cannot determine the version of {executable}."
        if tuple(map(int, version.groups())) < minimum:
            return f"{tool} {version[0].removeprefix('release: ')} is too old."
        if f"host: {host}" not in result.stdout.splitlines():
            return f"{tool} does not target {host}."
    return None


def install_stable(toolchain: str) -> None:
    rustup = shutil.which("rustup")
    if not rustup:
        winget = shutil.which("winget")
        if not winget:
            raise RuntimeError("Install rustup from https://rustup.rs/ and run build_and_run.bat again.")
        subprocess.run([
            winget, "install", "--id", "Rustlang.Rustup", "-e", "--source", "winget",
            "--accept-package-agreements", "--accept-source-agreements", "--disable-interactivity",
            "--override", "-y --profile minimal --default-toolchain none",
        ], check=True)
        rustup = shutil.which("rustup")
        if not rustup:
            raise RuntimeError("WinGet completed but rustup is still unavailable.")
    subprocess.run([rustup, "toolchain", "install", toolchain, "--profile", "minimal",
                    "--no-self-update"], check=True)


def ensure_toolchain() -> None:
    platform = sysconfig.get_platform()
    arch = {"win-amd64": "x86_64", "win-arm64": "aarch64", "win32": "i686"}.get(platform)
    if not arch:
        raise RuntimeError(f"Unsupported Python platform: {platform}")
    host = f"{arch}-pc-windows-msvc"
    manifest = ROOT / "desktop/tauri-host/Cargo.toml"
    required = tomllib.loads(manifest.read_text(encoding="utf-8"))["package"]["rust-version"]
    minimum = tuple(map(int, required.split(".")))
    cargo_bin = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo")) / "bin"
    os.environ["PATH"] = str(cargo_bin) + os.pathsep + os.environ["PATH"]
    # Probing rustup proxies must not download a missing toolchain before consent.
    os.environ["RUSTUP_AUTO_INSTALL"] = "0"
    problem = toolchain_problem(host, minimum)
    if not problem:
        return
    stable = f"stable-{host}"
    # Use an already installed compatible stable toolchain without changing user defaults.
    os.environ["RUSTUP_TOOLCHAIN"] = stable
    if shutil.which("rustup") and not toolchain_problem(host, minimum):
        return
    message = f"{problem} AgentPark requires Rust and Cargo >= {required} ({host})."
    if os.environ.get("AGENTPARK_HIDDEN_LAUNCH") == "1" or os.environ.get("AGENTPARK_STARTUP_READY_FILE"):
        raise RuntimeError(f"{message} Run build_and_run.bat in a terminal to install Rust.")
    print(f"[WARN] {message}", flush=True)
    answer = input(f"Install or update Rust {stable} with rustup (WinGet if needed)? [y/N] ")
    if answer.strip().lower() != "y":
        raise RuntimeError("Rust installation declined. Startup cancelled.")
    install_stable(stable)
    problem = toolchain_problem(host, minimum)
    if problem:
        raise RuntimeError(f"Rust verification after installation failed. {problem}")


def main() -> int:
    try:
        ensure_toolchain()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, EOFError) as exc:
        message = str(exc) or "No input available. Run build_and_run.bat in a terminal."
        for stream in (sys.stdout, sys.stderr):
            print(f"[ERROR] {message}", file=stream, flush=True)
        return SETUP_FAILED

    # Both PowerShell builds inherit the checked toolchain, but the server does not.
    for script, args, description in (
        ("build_native_rust.ps1", ["-PythonExe", sys.executable], "build native Rust Computer Use extension"),
        ("ensure_node_window_runtime.ps1", [], "prepare node window runtime dependencies"),
    ):
        result = subprocess.run([
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
            ROOT / "scripts" / script, "-WorkspaceRoot", ROOT, *args,
        ], stdout=sys.stderr)
        if result.returncode:
            print(f"[ERROR] Failed to {description}.", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
