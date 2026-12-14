"""Install verified release artifacts into the existing Linux download directories."""
import argparse
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path


def digest(path):
    with path.open("rb") as stream:
        value = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
        return value.hexdigest()


def install(stream, dest, expected):
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as out:
        tmp = Path(out.name)
    try:
        with tmp.open("wb") as out:
            shutil.copyfileobj(stream, out, 1024 * 1024)
            out.flush()
            os.fsync(out.fileno())
        if digest(tmp) != expected:
            raise ValueError(f"Content hash mismatch for {dest.name}")
        tmp.chmod(0o644)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def prepare_android_channel(stage, root, plan, action):
    item = plan["android"]
    raw = (stage / "android.json").read_bytes()
    metadata = json.loads(raw)
    signer = item["signer"]
    if (hashlib.sha256(raw).hexdigest() != item["after"] or metadata.get("signerSha256") != signer
            or not re.fullmatch(r"[0-9a-f]{64}", signer)):
        raise ValueError("Android signer manifest differs from the release plan")
    name = "AgentPark-" + metadata["versionName"] + "-debug.apk"
    android = root / "android"
    channel = android / "signers" / signer
    channel.mkdir(parents=True, exist_ok=True)
    apk = channel / name
    if name not in plan["artifacts"] or plan["artifacts"][name] != {"platform": "android", "sha256": metadata["sha256"]}:
        raise ValueError("Android channel package differs from the release plan")
    if action == "prepare" and not apk.exists():
        with (android / name).open("rb") as stream:
            install(stream, apk, metadata["sha256"])
    if digest(apk) != metadata["sha256"] or apk.stat().st_size != metadata["size"]:
        raise ValueError("Android signer channel package differs from the manifest")
    pointer = channel / "latest.json"
    if pointer.is_file() and digest(pointer) != item["after"]:
        if json.loads(pointer.read_bytes())["versionCode"] >= metadata["versionCode"]:
            raise ValueError("Android signer channel already has this version or a newer release")
    return pointer, raw


def run(stage, root, plan, action):
    artifacts = plan["artifacts"]
    with (root / "publish.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for platform in ("windows", "android"):
            current = digest(root / platform / "latest.json")
            if current not in (plan[platform]["before"], plan[platform]["after"]):
                raise RuntimeError(f"{platform} feed changed during publication")

        missing = []
        for name, item in artifacts.items():
            if Path(name).name != name or item["platform"] not in ("windows", "android"):
                raise ValueError(f"Invalid release artifact: {name}")
            dest = root / item["platform"] / name
            if dest.exists():
                if digest(dest) != item["sha256"]:
                    raise ValueError(f"Versioned artifact already has different bytes: {name}")
            elif action == "prepare":
                with (stage / name).open("rb") as stream:
                    install(stream, dest, item["sha256"])
            else:
                missing.append(name)
        if action == "inspect":
            return {"upload": missing}
        if missing:
            raise RuntimeError(f"Missing release artifacts: {missing}")
        android_channel, android_raw = prepare_android_channel(stage, root, plan, action)

        windows = root / "windows"
        with zipfile.ZipFile(windows / plan["full"]) as archive:
            prefix = Path(plan["full"]).stem + "/"
            raw = archive.read(prefix + ".agentpark-update/installed.json")
            if hashlib.sha256(raw).hexdigest() != plan["windows"]["after"]:
                raise ValueError("Full archive does not contain the verified Windows manifest")
            files = json.loads(raw)["release"]["files"]
            if action == "prepare":
                for name, item in files.items():
                    blob = windows / "objects" / item["sha256"]
                    if not blob.exists():
                        with archive.open(prefix + name) as stream:
                            install(stream, blob, item["sha256"])
                    elif blob.stat().st_size != item["size"] or digest(blob) != item["sha256"]:
                        raise ValueError(f"Corrupt existing update object: {name}")
                return {"prepared": True}

        # Save both previous manifests before updating either pointer. Each replace
        # is atomic. A retry can finish a release interrupted between platforms.
        for platform in ("windows", "android"):
            pointer = root / platform / "latest.json"
            before = plan[platform]["before"]
            if digest(pointer) == before and before != plan[platform]["after"]:
                backups = root.parent / (root.name + "-backups") / platform
                backups.mkdir(parents=True, exist_ok=True, mode=0o700)
                with pointer.open("rb") as stream:
                    install(stream, backups / (before + ".json"), before)
        updater = files["AgentParkUpdater.exe"]["sha256"]
        public_updater = windows / "AgentParkUpdater.exe"
        if not public_updater.is_file() or digest(public_updater) != updater:
            with (windows / "objects" / updater).open("rb") as stream:
                install(stream, public_updater, updater)
        android_checksum = plan["android"]["after"]
        if not android_channel.is_file() or digest(android_channel) != android_checksum:
            if android_channel.is_file():
                previous = digest(android_channel)
                backups = root.parent / (root.name + "-backups") / "android/signers" / android_channel.parent.name
                backups.mkdir(parents=True, exist_ok=True, mode=0o700)
                with android_channel.open("rb") as stream:
                    install(stream, backups / (previous + ".json"), previous)
            install(io.BytesIO(android_raw), android_channel, android_checksum)
        for platform, data in (("windows", raw), ("android", android_raw)):
            pointer = root / platform / "latest.json"
            if digest(pointer) != plan[platform]["after"]:
                install(io.BytesIO(data), pointer, plan[platform]["after"])
        return {"published": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inspect", "prepare", "promote"))
    args = parser.parse_args()
    stage = Path(__file__).resolve().parent
    print(json.dumps(run(stage, Path("/srv/agentpark-downloads"), json.loads((stage / "plan.json").read_bytes()), args.action)))
