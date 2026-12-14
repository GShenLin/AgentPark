"""Stage a PyInstaller directory build alongside portable deployment resources."""
import json
from pathlib import Path
import shutil

from .manifest import MAIN, atomic_json, release_path, safe_path


def stage_server(source: Path, destination: Path) -> None:
    runtime = source / "deploy"
    if not (source / MAIN).is_file() or not (runtime / "base_library.zip").is_file():
        raise ValueError(f"Incomplete AgentPark directory build: {source}")

    index = "deploy/agentpark-frozen-files.json"
    files = {p.relative_to(source).as_posix() for p in runtime.rglob("*") if p.is_file()}
    previous_index = safe_path(destination, index)
    previous = json.loads(previous_index.read_bytes()) if previous_index.exists() else []
    if not isinstance(previous, list):
        raise ValueError("Invalid frozen runtime file index")
    for name in (*files, *previous):
        release_path(name)
        if (not name.startswith("deploy/") or name.casefold().startswith("deploy/peer-network/")
                or name.casefold() == index):
            raise ValueError(f"Outside frozen runtime ownership: {name}")
    for name in sorted(set(previous) - files):
        safe_path(destination, name).unlink(missing_ok=True)
    for name in sorted(files):
        target = safe_path(destination, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, target)
    atomic_json(previous_index, sorted(files))
    shutil.copyfile(source / MAIN, safe_path(destination, MAIN))


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    stage_server(args.source, args.destination)
