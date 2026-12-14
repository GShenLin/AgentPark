import hashlib
import json
import subprocess
import zipfile
from types import SimpleNamespace

import pytest

from scripts import client_release as flow
from scripts.client_release_build import PUBLIC_CONFIG, stage_distribution_defaults


def test_build_uses_verified_public_defaults_without_tracked_local_config(tmp_path):
    source = tmp_path / "src"
    base = tmp_path / "release.zip"
    old_trust = 'deploy/peer-network/client-trust/AgentPark-Root-CA.crt'
    files = {old_trust: b"deployment cert", PUBLIC_CONFIG: b'{"server":{"port":8788}}'}
    with zipfile.ZipFile(base, "w") as archive:
        for name, data in files.items():
            archive.writestr(base.stem + "/" + name, data)
    release = {"files": {k: {"sha256": hashlib.sha256(v).hexdigest()} for k, v in files.items()}}
    stage_distribution_defaults(source, base, release)
    assert (source / PUBLIC_CONFIG).read_bytes() == files[PUBLIC_CONFIG]
    assert not (source / old_trust).exists()
    release["files"][PUBLIC_CONFIG]["sha256"] = "0" * 64
    with pytest.raises(ValueError, match=PUBLIC_CONFIG):
        stage_distribution_defaults(source, base, release)


def test_versions_use_commit_and_live_baseline(tmp_path):
    def git(*args):
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
                       cwd=tmp_path, check=True, capture_output=True)
    git("init")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/windows_package_update.py").write_text("WINDOWS_BUILD = 2020010101\n")
    gradle = tmp_path / "android/app/build.gradle"
    gradle.parent.mkdir(parents=True)
    gradle.write_text("    versionCode 4\n    versionName '0.3.4'\n")
    git("add", ".")
    git("commit", "-m", "fixture")
    gradle.write_text("    versionCode 99\n    versionName '9.9.9'\n")
    (tmp_path / "artifacts/android-0.3.8").mkdir(parents=True)
    plan = flow.next_plan(tmp_path, "HEAD", {"version": 2099010102}, {"versionCode": 10, "versionName": "0.3.7"})
    assert (plan["win"], plan["code"], plan["name"]) == (2099010103, 11, "0.3.9")


def test_publish_retry_reuses_both_builds_then_skips_completed_release(tmp_path, monkeypatch):
    signer = "a" * 64
    live = {"windows": b'{"version":1}', "android": b'{"versionCode":1,"versionName":"0.0.1"}'}
    monkeypatch.setattr(flow, "fetch", lambda path: SimpleNamespace(content=live[path.split("/")[0]]))
    monkeypatch.setattr(flow, "verified", lambda doc: doc)
    monkeypatch.setattr(flow, "validate_android", lambda doc: None)
    plan = {"commit": "abc", "win": 2, "base": 1, "android_base": 1, "name": "0.0.2", "code": 2}
    monkeypatch.setattr(flow, "next_plan", lambda *args: plan)
    events = []

    def build(root, state, plan, release, windows, android, updater):
        events.append("build")
        (windows / "feed").mkdir(parents=True)
        channel = android / "signers" / signer
        channel.mkdir(parents=True)
        (windows / "feed/latest.json").write_bytes(b'{"version":2}')
        (channel / "latest.json").write_text(json.dumps({"versionCode": 2, "versionName": "0.0.2", "signerSha256": signer}))

    def publish(windows, android, temp, sdk):
        events.append("publish")
        live["windows"] = (windows / "feed/latest.json").read_bytes()
        if events.count("publish") == 1:
            raise ConnectionError("interrupted between feed updates")
        live["android"] = (android / "latest.json").read_bytes()

    monkeypatch.setattr(flow, "build", build)
    monkeypatch.setattr(flow, "publish", publish)
    monkeypatch.setenv("ANDROID_HOME", str(tmp_path / "sdk"))
    args = (tmp_path, tmp_path, "abc", tmp_path / "python")
    with pytest.raises(ConnectionError):
        flow.release(*args)
    flow.release(*args)
    flow.release(*args)
    assert events == ["build", "publish", "publish"]
    assert len(json.loads((tmp_path / "runs/abc.json").read_bytes())["published"]) == 2
