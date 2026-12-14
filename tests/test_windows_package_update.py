import base64
import hashlib
import json
import os
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from scripts.windows_update import install, manifest, runtime
from scripts.windows_update.source import ReleaseSource
from scripts.windows_update.server_build import stage_server


def entry(data):
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def test_rebuilding_directory_runtime_preserves_deployment_resources(tmp_path):
    build, portable = tmp_path / "build", tmp_path / "portable"
    (build / "deploy").mkdir(parents=True)
    (build / "AgentPark.exe").write_bytes(b"exe")
    (build / "deploy/base_library.zip").write_bytes(b"stdlib")
    retired = build / "deploy/old.pyd"
    retired.write_bytes(b"old extension")
    cert = portable / "deploy/peer-network/ca.crt"
    cert.parent.mkdir(parents=True)
    cert.write_bytes(b"release trust anchor")
    stage_server(build, portable)
    retired.unlink()
    stage_server(build, portable)
    assert not (portable / "deploy/old.pyd").exists()
    assert (portable / "deploy/base_library.zip").read_bytes() == b"stdlib"
    assert cert.read_bytes() == b"release trust anchor"


@pytest.fixture
def distribution(tmp_path, monkeypatch):
    root = tmp_path / "portable"
    root.mkdir()
    feed = tmp_path / "feed"
    objects = feed / "objects"
    objects.mkdir(parents=True)
    key = Ed25519PrivateKey.generate()
    monkeypatch.setattr(manifest, "PUBLIC_KEY", key.public_key().public_bytes_raw().hex())
    old = {"AgentPark.exe": b"old", ".agents/skills/test/SKILL.md": b"skill v1",
           "nodes/removed.py": b"retired", "config/config.json": b'{"version":1}'}
    new = {"AgentPark.exe": b"new", "AgentParkUpdater.exe": b"updater",
           ".agents/skills/test/SKILL.md": b"skill v2", "config/config.json": b'{"version":2}'}
    for name, data in old.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    for data in new.values():
        (objects / entry(data)["sha256"]).write_bytes(data)
    def index(table):
        return {name: entry(data) for name, data in table.items()}
    release = {"version": 2, "format": 1, "notes": "test", "files": index(new),
               "legacy": [{"version": 1, "files": index(old)}]}
    envelope = {"release": release, "signature": base64.b64encode(key.sign(manifest.encode(release))).decode()}
    manifest.atomic_json(feed / "latest.json", envelope)
    return root, ReleaseSource(feed / "latest.json"), envelope


@pytest.mark.parametrize("name", ["../a", "memories/g/n/messages.jsonl", "config/../../../secret",
                                  "config/C:settings", "config/CON.txt", "docs/a. ", "config/a\\b"])
def test_release_path_rejects_non_owned_or_ambiguous_names(name):
    with pytest.raises(ValueError):
        manifest.release_path(name)


def test_rejects_tampered_manifest_and_file(distribution, tmp_path):
    root, feed, envelope = distribution
    envelope["release"]["notes"] += "!"
    manifest.atomic_json(Path(feed.location), envelope)
    with pytest.raises(InvalidSignature):
        feed.load()
    blob = envelope["release"]["files"]["AgentPark.exe"]
    (Path(feed.location).parent / "objects" / blob["sha256"]).write_bytes(b"bad")
    cache = tmp_path / "cache"
    cache.mkdir()
    with pytest.raises(ValueError, match="SHA-256"):
        feed.download(blob, cache)
    assert (root / "AgentPark.exe").read_bytes() == b"old"
    assert not (cache / blob["sha256"]).exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows updater lock")
def test_three_way_install_retry_and_conflicts(distribution, monkeypatch):
    root, source, envelope = distribution
    skill = ".agents/skills/test/SKILL.md"
    (root / skill).write_bytes(b"locally customized")
    (root / "config/config.json").write_bytes(b'{"mine":true}')
    chat = root / "memories/g/n/messages.jsonl"
    chat.parent.mkdir(parents=True)
    chat.write_bytes(b"saved message")
    monkeypatch.setattr(runtime, "stop", lambda *a, **kw: None)
    monkeypatch.setattr(runtime, "launch", lambda *a: None)
    args = dict(when_idle=False, report=lambda text: None)
    result = install.install(root, envelope, source, **args)
    assert result["conflicts"] == [skill, "config/config.json"]
    assert (root / skill).read_bytes() == b"locally customized"
    assert (root / ".agentpark-update/conflicts/2" / skill).read_bytes() == b"skill v2"
    assert (root / "config/config.json").read_bytes() == b'{"mine":true}'
    assert chat.read_bytes() == b"saved message"
    assert not (root / "nodes/removed.py").exists()
    assert install.install(root, envelope, source, **args)["changes"] == []


@pytest.mark.skipif(os.name != "nt", reason="Windows updater lock")
def test_recovers_after_power_loss_during_main_executable_swap(distribution, monkeypatch):
    root, _, _ = distribution
    txn = root / install.STATE / "transaction"
    backup = txn / "old/AgentPark.exe"
    backup.parent.mkdir(parents=True)
    (root / "AgentPark.exe").replace(backup)
    manifest.atomic_json(txn / "journal.json", {"version":2,"listener":None,"old_health_version":None,
                       "items":[{"path":"AgentPark.exe","existed":True,"target":entry(b"new")["sha256"]},
                                {"path":"nodes/removed.py","existed":True,"target":None},
                                {"path":"deploy/not-yet-installed.dll","existed":False,"target":entry(b"dll")["sha256"]}]})
    monkeypatch.setattr(runtime, "stop", lambda root: None)
    with install.locked(root) as state:
        install.recover(root, state)
    assert (root / "AgentPark.exe").read_bytes() == b"old"
    assert (root / "nodes/removed.py").read_bytes() == b"retired"
    assert not (root / "deploy/not-yet-installed.dll").exists()
    assert not txn.exists()


def test_busy_graph_does_not_shutdown_before_idle(monkeypatch):
    listener = {"pid": -1}
    monkeypatch.setattr(runtime, "running", lambda root: listener)
    monkeypatch.setattr(runtime, "graph_busy", lambda state: True)
    import threading
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(InterruptedError):
        runtime.stop(Path("."), when_idle=True, cancel=cancel)
