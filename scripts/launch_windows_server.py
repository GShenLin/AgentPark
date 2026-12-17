"""Start the long-lived Windows server without inheriting cmd's startup lock."""
import os
from pathlib import Path
import subprocess


def main():
    env = os.environ.copy()
    env.pop("AGENTPARK_EXIT_WHEN_PID_EXITS", None)
    skip_open_workspace = env.pop("AGENTPARK_NO_OPEN_WORKSPACE", "").strip().lower() in {"1", "true", "yes"}
    root = env["AGENTPARK_WORKSPACE_ROOT"]
    cmd = [env["AGENTPARK_PYTHON_EXE"], "-m", "src.fast_api"]
    if not skip_open_workspace:
        cmd.append("--open-workspace")
    cmd.extend(["--workspace-root", root])
    with open(env["AGENTPARK_WEB_STDOUT"], "wb") as stdout, open(env["AGENTPARK_WEB_STDERR"], "wb") as stderr:
        process = subprocess.Popen(
            cmd,
            cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
            close_fds=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    Path(env["AGENTPARK_STARTED_PROCESS_FILE"]).write_text(str(process.pid), encoding="utf-8")


if __name__ == "__main__":
    main()
