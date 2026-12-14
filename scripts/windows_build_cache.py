"""Identify reusable WebUI builds and editable Python installations on Windows."""
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile


def file_set(root, paths):
    digest = hashlib.sha256()
    for path in sorted(paths):
        if path.is_file():
            digest.update(path.relative_to(root).as_posix().encode() + b"\0")
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


def inputs(root):
    web = root / "webui"
    paths = [root / "pyproject.toml", Path(__file__).resolve(),
             root / "build_and_run.bat", *web.glob("*"), *web.glob(".env*")]
    for folder in ("public", "src"):
        paths.extend((web / folder).rglob("*"))
    return {"source": file_set(root, set(paths)), "environment": {
        k: v for k, v in os.environ.items() if k.startswith("VITE_") or k in ("NODE_OPTIONS", "NODE_ENV")
    }}


def artifacts(root):
    web = root / "webui"
    lock = web / "node_modules/.package-lock.json"
    if not lock.is_file() or not (web / "dist/index.html").is_file():
        return None
    node = Path(shutil.which("node")).resolve()
    try:
        editable = metadata.distribution("agentpark").read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        return None
    packages = []
    for distribution in metadata.distributions():
        info = distribution.metadata
        if info["Name"]:
            packages.append((info["Name"], info["Version"]))
    return {"python": [sys.executable, sys.version], "packages": sorted(packages),
            "editable": editable,
            "node": [str(node), node.stat().st_mtime_ns],
            "outputs": file_set(root, [lock, *(web / "dist").rglob("*")])}


def main(action):
    root = Path(__file__).resolve().parents[1]
    stamp = root / ".runtime/windows-build.json"
    pending = Path(os.environ["AGENTPARK_STARTUP_LOG"] + ".inputs")
    if action == "begin":
        stamp.unlink(missing_ok=True)
        pending.write_text(json.dumps(inputs(root)), encoding="utf-8")
        return 0
    if action == "check":
        try:
            recorded = stamp.read_text(encoding="utf-8")
        except FileNotFoundError:
            return 10
    current = inputs(root)
    if action == "record":
        initial = json.loads(pending.read_bytes())
        pending.unlink()
        if initial != current:
            print("[INFO] Build inputs changed during compilation. Next restart will rebuild.")
            return 0
    outputs = artifacts(root)
    payload = json.dumps([current, outputs], sort_keys=True)
    if action == "check":
        return 0 if outputs and recorded == payload and stamp.is_file() else 10
    if action != "record":
        raise ValueError(action)
    if outputs:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=stamp.parent, delete=False) as f:
            f.write(payload)
        os.replace(f.name, stamp)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
