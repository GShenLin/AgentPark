"""Bootstrap executable and command-line entry point for portable releases."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from scripts.windows_update.install import STATE, install, locked, plan_update, recover
from scripts.windows_update.manifest import MAIN, digest, safe_path
from scripts.windows_update.source import ReleaseSource
from scripts.windows_update.job import OFFICIAL_SOURCE, run_job


def main():
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path)
    parser.add_argument("--source", help="HTTPS manifest URL or local latest.json")
    parser.add_argument("--action", choices=("check", "install", "idle"))
    parser.add_argument("--job", help=argparse.SUPPRESS)
    args = parser.parse_args()
    exe = Path(sys.executable).resolve()
    root = args.root.resolve() if args.root else (exe.parent if (exe.parent / MAIN).is_file() else None)
    if args.job:
        if not args.root:
            parser.error("--job requires an installation")
        run_job(root, args.job)
        return
    saved = safe_path(root, STATE + "/source.json") if root else None
    adjacent = exe.with_name("latest.json")
    source = args.source or (str(adjacent) if adjacent.is_file() else
                             json.loads(saved.read_bytes()) if saved and saved.exists() else OFFICIAL_SOURCE)
    installed_exe = root and exe == root / "AgentParkUpdater.exe" and getattr(sys, "frozen", False)
    if installed_exe and not args.action:
        # Leave the installed updater unlocked so the new release can replace it.
        directory = safe_path(root, STATE + "/runner")
        directory.mkdir(parents=True, exist_ok=True)
        runner = safe_path(directory, digest(exe) + ".exe")
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
            temporary = Path(f.name)
        try:
            shutil.copyfile(exe, temporary)
            if not runner.exists() or digest(runner) != digest(exe):
                os.replace(temporary, runner)
        finally:
            temporary.unlink(missing_ok=True)
        cmd = [str(runner), "--root", str(root)]
        if source:
            cmd += ["--source", source]
        subprocess.Popen(cmd, env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
                         creationflags=subprocess.CREATE_NO_WINDOW)
        return
    if not args.action:
        from scripts.windows_update.gui import show
        show(root, source)
        return
    if root is None or not source:
        parser.error("--action requires an installation and a release source")
    feed = ReleaseSource(source)
    envelope, release = feed.load()
    if installed_exe and args.action != "check" and release["files"]["AgentParkUpdater.exe"]["sha256"] != digest(exe):
        parser.error("此次升级需要替换更新器。请使用设置中的更新器窗口，或从离线包目录运行此命令。")
    if args.action == "check":
        with locked(root) as state:
            recover(root, state)
            result = plan_update(root, release).describe()
    else:
        result = install(root, envelope, feed, when_idle=args.action == "idle", report=lambda m: print(m, flush=True))
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
