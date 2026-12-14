"""Plan, resume and publish a release for the commit selected by the launcher."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from scripts.client_release_build import ANDROID_CODE, ANDROID_NAME, WIN_VERSION, build, version_field
from scripts.publish_clients import fetch, publish, validate_android
from scripts.windows_update.manifest import atomic_json, verified


def next_plan(root, commit, win, android):
    def show(path):
        return subprocess.check_output(["git", "show", f"{commit}:{path}"], cwd=root).decode("utf-8").replace("\r\n", "\n")

    gradle = show("android/app/build.gradle")
    source_name = tuple(map(int, version_field(gradle, ANDROID_NAME)[1].split(".")))
    live_name = tuple(map(int, android["versionName"].split(".")))
    name = source_name if source_name > live_name else (*live_name[:2], live_name[2] + 1)
    while (root / ("artifacts/android-" + ".".join(map(str, name)))).exists():
        name = (*name[:2], name[2] + 1)
    today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d")
    number = max(int(today + "01"), win["version"] + 1,
                 int(version_field(show("src/windows_package_update.py"), WIN_VERSION)[1]))
    while (root / f"dist/AgentPark-Windows-{number}").exists():
        number += 1
    title = subprocess.check_output(["git", "show", "-s", "--format=%s", commit], cwd=root).decode("utf-8").strip()
    return {"commit": commit, "base": win["version"], "android_base": android["versionCode"], "win": number,
            "name": ".".join(map(str, name)), "code": max(android["versionCode"] + 1, int(version_field(gradle, ANDROID_CODE)[1])),
            "notes": f"{title} (Git {commit})"}


def android_channel(artifacts):
    manifests = sorted((artifacts / "signers").glob("*/latest.json"))
    if len(manifests) != 1:
        raise ValueError("Expected one Android signer channel in the build output")
    manifest = manifests[0]
    metadata = json.loads(manifest.read_bytes())
    validate_android(metadata)
    if metadata.get("signerSha256") != manifest.parent.name:
        raise ValueError("Android build directory does not match the manifest signer")
    return manifest.parent


def release(root, state, commit, updater):
    record = state / "runs" / (commit + ".json")
    raw_win = fetch("windows/latest.json").content
    raw_android = fetch("android/latest.json").content
    win, android = verified(json.loads(raw_win)), json.loads(raw_android)
    validate_android(android)
    live = [hashlib.sha256(raw).hexdigest() for raw in (raw_win, raw_android)]
    plan = json.loads(record.read_bytes()) if record.exists() else None
    if plan and plan.get("published") == live:
        print(f"此提交已发布：Windows {win['version']}，Android {android['versionName']}。", flush=True)
        return
    if not plan or win["version"] not in (plan["base"], plan["win"]) or android["versionCode"] not in (plan["android_base"], plan["code"]):
        plan = next_plan(root, commit, win, android)
        atomic_json(record, plan)
    windows = root / f"dist/AgentPark-Windows-{plan['win']}"
    apk = root / ("artifacts/android-" + plan["name"])
    print(f"Windows {plan['base']} → {plan['win']}，Android → {plan['name']} ({plan['code']})", flush=True)
    if not windows.is_dir() or not apk.is_dir():
        if win["version"] != plan["base"]:
            raise ValueError("此版本已经切换到公网，但本机缺少原始成品。请恢复原始成品以完成此次发布。")
        build(root, state, plan, win, windows, apk, updater)
    print("正在校验安装包并发布到云端……", flush=True)
    sdk = Path(os.environ.get("ANDROID_HOME") or Path(os.environ["LOCALAPPDATA"]) / "Android/Sdk")
    channel = android_channel(apk)
    with tempfile.TemporaryDirectory(dir=state, prefix="publish-") as temp:
        publish(windows, channel, Path(temp), sdk / "build-tools/34.0.0")
    plan["published"] = [hashlib.sha256(path.read_bytes()).hexdigest()
                         for path in (windows / "feed/latest.json", channel / "latest.json")]
    atomic_json(record, plan)
    print("两个平台均已发布并通过公网校验。", flush=True)


if __name__ == "__main__":
    repo = Path(__file__).resolve().parents[1]
    release(repo, repo / ".runtime/client-release", sys.argv[1], Path(sys.argv[2]))
