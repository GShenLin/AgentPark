import json
from pathlib import Path

from src.file_transaction import atomic_write_text, run_with_interprocess_lock
from src.node_storage.profile_storage import ProfileStorageError, validate_profile_folder


def _catalog_path(directory: str) -> Path:
    return Path(directory) / ".organization" / "folders.json"


def _read_names(path: Path) -> list[str]:
    try:
        names = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(names, list):
            raise ValueError("expected a list of folder names")
        return [validate_profile_folder(name) for name in names]
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise ProfileStorageError(f"Invalid preset folder catalog {path}: {exc}") from exc


def list_profile_folders(directory: str, profiles: list[dict]) -> list[str]:
    # A standalone preset carries its folder when copied into another workspace.
    names = set(_read_names(_catalog_path(directory)))
    names.update(profile["folder"] for profile in profiles if "folder" in profile)
    return sorted(names)


def create_profile_folder(directory: str, name: object) -> str:
    name = validate_profile_folder(name)
    path = _catalog_path(directory)

    def create():
        names = _read_names(path)
        if name not in names:
            atomic_write_text(str(path), json.dumps(sorted([*names, name]), ensure_ascii=False, indent=2) + "\n")
        return name

    return run_with_interprocess_lock(str(path.with_suffix(".lock")), create)
