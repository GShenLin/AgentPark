import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from scripts.windows_update import job, runtime
from scripts.windows_update.manifest import atomic_json
from src import windows_package_update as entry
from tests.test_windows_package_update import distribution


def test_one_click_installs_then_reports_current(distribution, monkeypatch):
    root, source, _ = distribution
    monkeypatch.setattr(job, "OFFICIAL_SOURCE", source.location)
    stops = []
    monkeypatch.setattr(runtime, "stop", lambda root, *, when_idle, cancel: stops.append(when_idle))
    monkeypatch.setattr(runtime, "launch", lambda *args: None)
    state = root / ".agentpark-update"
    identifier = "c8ebb381ae8141b8ab1b25a48b7c2cf3"
    job.run_job(root, identifier)
    status = job.status_path(state, identifier)
    assert json.loads(status.read_bytes())["phase"] == "updated"
    job.run_job(root, identifier)
    assert json.loads(status.read_bytes())["phase"] == "current"
    assert stops == [True]


def test_start_is_idempotent_and_copies_helper_before_launch(tmp_path, monkeypatch):
    (tmp_path / "AgentParkUpdater.exe").write_bytes(b"portable helper")
    monkeypatch.setattr(entry.sys, "executable", str(tmp_path / "AgentPark.exe"))
    monkeypatch.setattr(entry, "is_packaged_windows", lambda: True)
    monkeypatch.setattr(entry, "is_local_desktop_request", lambda req: True)
    monkeypatch.setattr(entry, "_alive", lambda pid: True)
    args = []
    def spawn(command, **kwargs):
        args.append(command)
        return SimpleNamespace(pid=123)
    monkeypatch.setattr(entry.subprocess, "Popen", spawn)
    first = entry.install_update(None)
    assert entry.install_update(None) == first
    assert len(args) == 1 and Path(args[0][0]).parent.name == "runner"
    assert "--job" in args[0] and "--source" not in args[0]
    assert entry.update_info(None)["job"] == first
    monkeypatch.setattr(entry, "_alive", lambda pid: False)
    assert entry.update_info(None)["job"]["phase"] == "failed"
    assert entry.install_update(None)["id"] != first["id"]


def test_remote_cannot_launch_or_read_job(monkeypatch):
    monkeypatch.setattr(entry, "is_packaged_windows", lambda: True)
    monkeypatch.setattr(entry, "is_local_desktop_request", lambda req: False)
    assert not entry.update_info(None)["available"]
    with pytest.raises(HTTPException) as caught:
        entry.install_update(None)
    assert caught.value.status_code == 403
