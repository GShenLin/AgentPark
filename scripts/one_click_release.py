"""Bootstrap the private build environments and serialize runs from the BAT launcher."""
import msvcrt
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".runtime/client-release"


def environment(name, requirements):
    folder = STATE / name
    python = folder / "Scripts/python.exe"
    if not python.is_file():
        subprocess.run(["uv", "venv", "--python", "3.11", folder], check=True)
    subprocess.run(["uv", "pip", "install", "--python", python, *requirements], check=True)
    return python


def main():
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "release.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise RuntimeError("已有一个打包发布任务正在运行。") from error
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        print(f"正在为 Git 提交 {commit[:12]} 准备发布环境。", flush=True)
        project = STATE / "pyproject.toml"
        project.write_bytes(subprocess.check_output(["git", "show", commit + ":pyproject.toml"], cwd=ROOT))
        python = environment("env", ["-r", project, "--extra", "windows-package"])
        updater = environment("updater", ["pyinstaller>=6.10,<7", "psutil>=6", "pydantic", "cryptography", "pyyaml"])
        subprocess.run([python, "-X", "utf8", "-u", "-m", "scripts.client_release", commit, updater],
                       cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
