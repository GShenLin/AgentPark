from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from src.workspace_git import runner
from src.workspace_git.contracts import GitCommandError


GITEA_AUTH_ERROR = (
    b"remote: Failed to authenticate user\r\n"
    b"fatal: Authentication failed for 'http://gitea.example/team/project.git/'\r\n"
)


@pytest.mark.parametrize("args", [["fetch", "--prune"], ["pull"], ["push"]])
def test_git_network_retries_gitea_auth_rejection(monkeypatch, tmp_path: Path, args):
    attempts = []

    def run(command, **kwargs):
        attempts.append(command)
        assert kwargs["env"]["LC_ALL"] == "C"
        assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
        assert kwargs["env"]["GCM_INTERACTIVE"] == "never"
        if len(attempts) == 1:
            return subprocess.CompletedProcess(command, 128, b"", GITEA_AUTH_ERROR)
        return subprocess.CompletedProcess(command, 0, b"updated", b"")

    monkeypatch.setattr(runner, "_git_executable", lambda: "git")
    monkeypatch.setattr(runner.subprocess, "run", run)

    result = runner.run_git_network(tmp_path, args, timeout=20)

    assert result.stdout == "updated"
    assert len(attempts) == 2
    assert attempts[0] == attempts[1]
    assert attempts[0][-len(args):] == args


@pytest.mark.parametrize(
    ("stderr", "expected_timeouts"),
    [
        (GITEA_AUTH_ERROR, [20, 16]),
        (b"fatal: Authentication failed for 'https://other.example/repo.git/'\n", [20]),
        (b"remote: Failed to authenticate user\nfatal: Could not read from remote repository.\n", [20]),
        (b"fatal: unable to access 'http://gitea.example/team/project.git/': HTTP 403\n", [20]),
    ],
)
def test_git_network_surfaces_persistent_and_other_failures(monkeypatch, tmp_path, stderr, expected_timeouts):
    timeouts = []

    def run(command, **kwargs):
        timeouts.append(kwargs["timeout"])
        return subprocess.CompletedProcess(command, 128, b"", stderr)

    ticks = iter([100.0, 104.0])
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(runner, "_git_executable", lambda: "git")
    monkeypatch.setattr(runner.subprocess, "run", run)

    with pytest.raises(GitCommandError) as error:
        runner.run_git_network(tmp_path, ["fetch", "--prune"], timeout=20)

    assert timeouts == expected_timeouts
    assert error.value.stderr == stderr.decode()
