"""Release format, signing authority and owned paths for Windows distributions."""
import base64
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from .trust import PUBLIC_KEY

MAIN = "AgentPark.exe"
UPDATER = "AgentParkUpdater.exe"
ROOT_FILES = {MAIN, UPDATER, "AgentParkRemote.exe", "IDENTITY.md", "SOUL.md"}
TREES = {"desktop", "functions", "nodes", "plugins", "docs", "agent", "theme", "prompt", "instruction", "config", "deploy"}


def release_path(name):
    if not isinstance(name, str) or not name:
        raise ValueError("Missing release path")
    parts = name.split("/")
    if any(part in ("", ".", "..") or part.endswith((" ", ".")) or
           PureWindowsPath(part).is_reserved() or re.search(r'[\x00-\x1f<>:"\\|?*]', part) for part in parts):
        raise ValueError(f"Invalid Windows release path: {name!r}")
    if name not in ROOT_FILES and not (len(parts) >= 2 and parts[0] in TREES) and not name.startswith(".agents/skills/"):
        raise ValueError(f"Outside release ownership: {name}")
    return name


def safe_path(root, name):
    path = root
    for part in name.split("/"):
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Linked path in installation: {path}")
    return path


def fingerprint(stream):
    return hashlib.file_digest(stream, "sha256").hexdigest()


def digest(path):
    with path.open("rb") as stream:
        return fingerprint(stream)


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def atomic_json(path, value):
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(encode(value))
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def validate_index(files):
    seen = set()
    for name, entry in files.items():
        release_path(name)
        if name.casefold() in seen or not re.fullmatch("[0-9a-f]{64}", entry["sha256"]):
            raise ValueError(f"Invalid release entry: {name}")
        seen.add(name.casefold())
        if type(entry["size"]) is not int or entry["size"] < 0:
            raise ValueError(f"Invalid file size: {name}")
    if MAIN not in files:
        raise ValueError("Missing AgentPark.exe in release")


def verified(envelope):
    release = envelope["release"]
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(PUBLIC_KEY))
    key.verify(base64.b64decode(envelope["signature"], validate=True), encode(release))
    if release["format"] != 1 or type(release["version"]) is not int or not isinstance(release["notes"], str):
        raise ValueError("Unsupported Windows release manifest")
    validate_index(release["files"])
    if UPDATER not in release["files"]:
        raise ValueError("Release has no updater")
    for base in release["legacy"]:
        validate_index(base["files"])
        if type(base["version"]) is not int or base["version"] >= release["version"]:
            raise ValueError("Invalid legacy build number")
    return release
