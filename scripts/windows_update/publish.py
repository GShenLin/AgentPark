"""Build the signed static feed and portable ZIP from a pristine release tree."""
import argparse
import base64
import json
import os
from pathlib import Path
import shutil
import tempfile
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from .manifest import UPDATER, atomic_json, digest, encode, fingerprint, release_path, safe_path, verified
from .server_build import stage_server


def legacy(zip_path, version, extract_to=None):
    files = {}
    with zipfile.ZipFile(zip_path) as archive:
        prefixes = set()
        for info in archive.infolist():
            if info.is_dir():
                continue
            prefix, sep, rel = info.filename.partition("/")
            if not sep:
                raise ValueError("Expected a portable archive with one root folder")
            prefixes.add(prefix)
            if rel in (".agentpark-update/installed.json", ".agentpark-update/source.json"):
                continue
            name = release_path(rel)
            if name in files:
                raise ValueError(f"Duplicate archive member: {name}")
            with archive.open(info) as stream:
                if extract_to:
                    dest = safe_path(extract_to, name)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with dest.open("xb") as f:
                        shutil.copyfileobj(stream, f)
                    value = digest(dest)
                else:
                    value = fingerprint(stream)
                files[name] = {"sha256": value, "size": info.file_size}
        if len(prefixes) != 1:
            raise ValueError("Multiple archive roots")
    return {"version": version, "files": files}


def publish(tree, output, key_path, version, notes, baseline, source_url=None, earlier=()):
    tree, output = tree.resolve(strict=True), output.resolve()
    if output.exists() or output.is_relative_to(tree) or key_path.resolve().is_relative_to(tree):
        raise ValueError("Use a fresh output directory outside the clean payload and keep the signing key separate")
    output.parent.mkdir(parents=True, exist_ok=True)
    key = Ed25519PrivateKey.from_private_bytes(key_path.read_bytes())
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        stage = Path(temp) / "release"
        feed = stage / "feed"
        objects = feed / "objects"
        objects.mkdir(parents=True)
        files = {}
        for path in sorted(tree.rglob("*")):
            if path.is_dir():
                continue
            relative = path.relative_to(tree)
            # Per-installation settings and their lock files never enter release objects.
            if relative.parent.as_posix().casefold() == "config" and relative.name.casefold().endswith((".local.json", ".local.json.lock")):
                continue
            name = release_path(relative.as_posix())
            safe_path(tree, name)
            value = digest(path)
            files[name] = {"sha256": value, "size": path.stat().st_size}
            blob = objects / value
            if not blob.exists():
                shutil.copyfile(path, blob)
        release = {"format": 1, "version": version, "notes": notes, "files": files, "legacy": [*baseline, *earlier]}
        envelope = {"release": release, "signature": base64.b64encode(key.sign(encode(release))).decode()}
        verified(envelope)
        atomic_json(feed / "latest.json", envelope)
        shutil.copyfile(tree / UPDATER, feed / UPDATER)
        name = f"AgentPark-Windows-x64-{version}"
        with zipfile.ZipFile(stage / (name + ".zip"), "x", zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
            for rel, entry in files.items():
                archive.write(objects / entry["sha256"], name + "/" + rel)
            archive.writestr(name + "/.agentpark-update/installed.json", encode(envelope))
            if source_url:
                if not source_url.startswith("https://"):
                    raise ValueError("Release URL must use HTTPS")
                archive.writestr(name + "/.agentpark-update/source.json", encode(source_url))
        # Offline kit for the requested baseline. Online object store supports skipped releases.
        if len(baseline) == 1:
            old = baseline[0]
            delta = {v["sha256"] for n, v in files.items() if old["files"].get(n) != v}
            with zipfile.ZipFile(stage / f"AgentPark-Update-{old['version']}-to-{version}.zip",
                                 "x", zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
                archive.write(feed / "latest.json", "latest.json")
                archive.write(feed / UPDATER, UPDATER)
                for value in sorted(delta):
                    archive.write(objects / value, "objects/" + value)
        os.replace(stage, output)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--payload", type=Path, help="Complete clean release tree, including external resources")
    p.add_argument("--binaries", type=Path, help="Overlay freshly built application and updater on the clean tree")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--key", type=Path, required=True)
    p.add_argument("--version", type=int, required=True)
    p.add_argument("--notes", required=True)
    p.add_argument("--baseline-zip", type=Path)
    p.add_argument("--baseline-version", type=int)
    p.add_argument("--source-url")
    args = p.parse_args()
    if bool(args.baseline_zip) != bool(args.baseline_version):
        p.error("Supply both baseline options")
    if not args.payload and not args.baseline_zip:
        p.error("Supply a clean payload or an existing portable release")
    with tempfile.TemporaryDirectory() as folder:
        tree = Path(folder)
        base = [legacy(args.baseline_zip, args.baseline_version, None if args.payload else tree)] if args.baseline_zip else []
        if args.payload:
            if args.binaries:
                shutil.copytree(args.payload, tree, dirs_exist_ok=True)
            else:
                tree = args.payload
        if args.binaries:
            stage_server(args.binaries / "AgentPark", tree)
            shutil.copyfile(args.binaries / UPDATER, tree / UPDATER)
        earlier = []
        if args.baseline_zip:
            with zipfile.ZipFile(args.baseline_zip) as archive:
                manifests = [n for n in archive.namelist() if n.endswith("/.agentpark-update/installed.json")]
                if manifests:
                    previous = verified(json.loads(archive.read(manifests[0])))
                    if previous["version"] != base[0]["version"] or previous["files"] != base[0]["files"]:
                        raise ValueError("Baseline ZIP differs from its signed release")
                    earlier = previous["legacy"]
        publish(tree, args.output, args.key, args.version, args.notes, base, args.source_url, earlier)


if __name__ == "__main__":
    main()
