"""Publish a locally built Windows feed, portable ZIP, offline kit and Android APK."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

from scripts.windows_update.manifest import digest, verified
from src.providers.curl_transport import CurlHttpTransport

DEPLOY = Path(__file__).resolve().parents[1] / "deploy/peer-network"
sys.path.insert(0, str(DEPLOY))
from tls_workbench import INSTANCE, REMOTE_PYTHON, WORKBENCH

PUBLIC = "https://www.agentpark.ren/agentpark/"


def fetch(path, **options):
    response = CurlHttpTransport().request(url=PUBLIC + path, trust_env=False, **options)
    response.raise_for_status()
    return response


def validate_android(manifest):
    if (manifest["applicationId"] != "app.agentpark.mobile"
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}", manifest["versionName"])
            or not re.fullmatch(r"[0-9a-f]{64}", manifest["sha256"])
            or type(manifest["versionCode"]) is not int or manifest["versionCode"] < 1
            or type(manifest["size"]) is not int or manifest["size"] < 1):
        raise ValueError("Invalid Android update manifest")
    return "AgentPark-" + manifest["versionName"] + "-debug.apk"


def verify_download(path, target, metadata):
    response = fetch(path, output_file=target, max_response_bytes=metadata["size"], timeout_sec=900)
    if response.status_code != 200 or target.stat().st_size != metadata["size"] or digest(target) != metadata["sha256"]:
        raise ValueError(f"Downloaded package differs from its manifest: {path}")


def android_signer(apk, sdk):
    result = subprocess.check_output([str(sdk / "apksigner.bat"), "verify", "--print-certs", str(apk)])
    signers = re.findall(rb"^Signer #\d+ certificate SHA-256 digest: ([0-9a-f]{64})", result, re.M)
    if not signers:
        raise ValueError(f"No verified APK signer: {apk}")
    return sorted(signers)


def public_range(url, path, offset):
    length = path.stat().st_size
    end = min(length - 1, offset + 32767)
    response = fetch(url, headers={"Range": f"bytes={offset}-{end}"}, max_response_bytes=end - offset + 1)
    headers = {k.lower(): v for k, v in response.headers.items()}
    with path.open("rb") as stream:
        stream.seek(offset)
        if (response.status_code != 206 or headers.get("content-range") != f"bytes {offset}-{end}/{length}"
                or response.content != stream.read(end - offset + 1)):
            raise ValueError(f"Public download range differs: {url} at {offset}")


def publish(windows, android, temp, sdk):
    plan = {"artifacts": {}}
    local, live = {}, {}
    for platform, manifest in (("windows", windows / "feed/latest.json"), ("android", android / "latest.json")):
        raw = manifest.read_bytes()
        previous = fetch(platform + "/latest.json").content
        local[platform], live[platform] = json.loads(raw), json.loads(previous)
        if platform == "windows":
            new, old = verified(local[platform]), verified(live[platform])
            if new["version"] > old["version"] and {"version": old["version"], "files": old["files"]} not in new["legacy"]:
                raise ValueError("Signed Windows manifest does not cover the live baseline")
            version, current = new["version"], old["version"]
        else:
            validate_android(local[platform])
            validate_android(live[platform])
            version, current = local[platform]["versionCode"], live[platform]["versionCode"]
        if version < current or (version == current and raw != previous):
            raise ValueError(f"Refusing to replace {platform} {current} with conflicting version {version}")
        plan[platform] = {"before": hashlib.sha256(previous).hexdigest(), "after": hashlib.sha256(raw).hexdigest()}

    win = local["windows"]["release"]
    full = windows / f"AgentPark-Windows-x64-{win['version']}.zip"
    plan["full"] = full.name
    with zipfile.ZipFile(full) as archive:
        if archive.read(full.stem + "/.agentpark-update/installed.json") != (windows / "feed/latest.json").read_bytes():
            raise ValueError("Portable ZIP and signed feed disagree")
        members = {full.stem + "/" + name for name in win["files"]}
        metadata = {full.stem + "/.agentpark-update/" + name for name in ("installed.json", "source.json")}
        if len(set(archive.namelist())) != len(archive.namelist()) or set(archive.namelist()) - members - metadata:
            raise ValueError("Unexpected member in portable ZIP")
        for name, item in win["files"].items():
            with archive.open(full.stem + "/" + name) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != item["sha256"]:
                    raise ValueError(f"Portable ZIP differs from the signed index: {name}")
    kits = []
    if win["legacy"]:
        base = win["legacy"][0]
        baseline = base["version"]
        kit = windows / f"AgentPark-Update-{baseline}-to-{win['version']}.zip"
        with zipfile.ZipFile(kit) as archive:
            if archive.read("latest.json") != (windows / "feed/latest.json").read_bytes():
                raise ValueError("Offline update ZIP and signed feed disagree")
            expected = {"objects/" + item["sha256"]: item["sha256"] for name, item in win["files"].items()
                        if base["files"].get(name) != item}
            expected["AgentParkUpdater.exe"] = win["files"]["AgentParkUpdater.exe"]["sha256"]
            if sorted(archive.namelist()) != sorted([*expected, "latest.json"]):
                raise ValueError("Offline ZIP does not contain the signed update objects")
            for name, checksum in expected.items():
                with archive.open(name) as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != checksum:
                        raise ValueError(f"Offline update content mismatch: {name}")
        kits.append(kit)
    meta = local["android"]
    apk = android / validate_android(meta)
    if apk.stat().st_size != meta["size"] or digest(apk) != meta["sha256"]:
        raise ValueError("Local APK and manifest disagree")
    badging = subprocess.check_output([str(sdk / "aapt.exe"), "dump", "badging", str(apk)])
    expected = f"package: name='{meta['applicationId']}' versionCode='{meta['versionCode']}' versionName='{meta['versionName']}'"
    if not badging.startswith(expected.encode() + b" "):
        raise ValueError("APK package or version differs from Android manifest")
    old_apk = temp / "live.apk"
    verify_download("android/" + validate_android(live["android"]), old_apk, live["android"])
    signers = android_signer(apk, sdk)
    if len(signers) != 1 or signers != android_signer(old_apk, sdk):
        raise ValueError("APK signing identity differs from the currently published APK")
    signer = signers[0].decode("ascii")
    if meta.get("signerSha256") != signer:
        raise ValueError("APK signing identity differs from its update manifest")
    plan["android"]["signer"] = signer
    channel = "android/signers/" + signer + "/"

    packages = {p.name: p for p in (full, *kits, apk)}
    for name, path in packages.items():
        plan["artifacts"][name] = {"platform": "android" if path == apk else "windows", "sha256": digest(path)}
    (temp / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    cli = shutil.which("workbench") or str(WORKBENCH)

    def workbench(*args, timeout=240):
        result = subprocess.run([cli, *args, "-i", INSTANCE], capture_output=True, timeout=timeout)
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout).decode("utf-8", "replace"))
        return result.stdout.decode("utf-8").strip()

    def remote(*args):
        return workbench("exec", "-c", shlex.join(args), "--timeout", "180")

    stage = remote("mktemp", "-d", "/tmp/agentpark-clients-XXXXXXXXXX")
    if not re.fullmatch(r"/tmp/agentpark-clients-[a-zA-Z0-9]{10}", stage):
        raise ValueError("Workbench did not return the staging directory")

    def upload(path, name):
        for attempt in range(3):
            try:
                print(f"Uploading {name} (attempt {attempt + 1})", flush=True)
                workbench("upload", str(path), stage + "/" + name, "--force", timeout=1200)
                return
            except (RuntimeError, subprocess.TimeoutExpired) as error:
                if attempt == 2:
                    raise
                print(f"Upload failed: {error}", flush=True)
                time.sleep(attempt + 1)

    def install(action):
        return json.loads(remote(REMOTE_PYTHON, stage + "/install.py", action))

    try:
        upload(DEPLOY / "install_client_release.py", "install.py")
        upload(temp / "plan.json", "plan.json")
        upload(android / "latest.json", "android.json")
        for name in install("inspect")["upload"]:
            upload(packages[name], name)
        if install("prepare") != {"prepared": True}:
            raise RuntimeError("Cloud preparation did not complete")
        if meta != live["android"]:
            verify_download("android/" + apk.name, temp / "uploaded.apk", meta)
        public_range(channel + apk.name, apk, apk.stat().st_size - 32768 if apk.stat().st_size >= 32768 else 0)
        for path in (full, *kits):
            size = path.stat().st_size
            for offset in (0, size // 2, max(0, size - 32768)):
                public_range("windows/" + path.name, path, offset)
        for name in ("AgentPark.exe", "AgentParkUpdater.exe"):
            sha = win["files"][name]["sha256"]
            public_range("windows/objects/" + sha, windows / "feed/objects" / sha, 0)
        if install("promote") != {"published": True}:
            raise RuntimeError("Feed publication did not complete")
        for platform in ("windows", "android"):
            raw = fetch(platform + "/latest.json").content
            if hashlib.sha256(raw).hexdigest() != plan[platform]["after"]:
                raise RuntimeError(f"Public {platform} manifest differs after publication")
        if hashlib.sha256(fetch(channel + "latest.json").content).hexdigest() != plan["android"]["after"]:
            raise RuntimeError("Public Android signer manifest differs after publication")
        verify_download("windows/AgentParkUpdater.exe", temp / "updater.exe", win["files"]["AgentParkUpdater.exe"])
        for name, item in plan["artifacts"].items():
            print(PUBLIC + item["platform"] + "/" + name, flush=True)
    finally:
        remote(REMOTE_PYTHON, "-c", "import shutil, sys; shutil.rmtree(sys.argv[1])", stage)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--windows", required=True, type=Path)
    parser.add_argument("--android", required=True, type=Path)
    parser.add_argument("--build-tools", type=Path)
    args = parser.parse_args()
    sdk = args.build_tools
    if sdk is None:
        sdk = Path(os.environ.get("ANDROID_HOME") or Path(os.environ["LOCALAPPDATA"]) / "Android/Sdk") / "build-tools/34.0.0"
    with tempfile.TemporaryDirectory(prefix="agentpark-client-release-") as directory:
        publish(args.windows, args.android, Path(directory), sdk)
