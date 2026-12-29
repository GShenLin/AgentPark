"""Directory data only: the initiating browser owns the folder picker UI."""
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.workspace_directories import list_filesystem_roots, parent_directory_path
from .no_follow import SymlinkDisallowedError, is_symlink_or_reparse_point, resolve_confined_path


class DirectoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = ""
    follow_symlinks: bool = False


class DirectoryEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str
    path: str
    type: Literal["dir"] = "dir"


class DirectoryListing(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    current_path: str
    parent_path: str | None
    files: list[DirectoryEntry] = Field(max_length=10000)
    roots: list[DirectoryEntry]


def _is_within_directory(root: Path, candidate: Path) -> bool:
    try:
        common = os.path.commonpath([str(root), str(candidate)])
    except ValueError:
        return False
    return os.path.normcase(common) == os.path.normcase(str(root))


def _reject_symlink_components(raw_abs_path: str) -> Path:
    """Walk each component of an absolute path before collapsing '..' and reject symlinks."""
    raw_path = Path(raw_abs_path)
    parts = raw_path.parts
    if not parts:
        return raw_path
    cur = Path(parts[0])
    for part in parts[1:]:
        if part in ("", "."):
            continue
        if part == "..":
            cur = cur.parent
            continue
        cur = cur / part
        if is_symlink_or_reparse_point(cur):
            raise SymlinkDisallowedError(f"Symlink directory is disallowed: {cur}")
    return cur


def list_directories(arguments: dict, workspace: str) -> str:
    query = DirectoryQuery.model_validate(arguments)
    raw = query.path.strip() or workspace
    if not os.path.isabs(raw):
        raise ValueError("Remote directory path must be absolute on the target machine.")
    if not query.follow_symlinks:
        path = _reject_symlink_components(raw)
        if workspace and os.path.isdir(workspace):
            workspace_root = Path(os.path.abspath(workspace))
            if _is_within_directory(workspace_root, path):
                resolve_confined_path(workspace_root, raw, follow_symlinks=False, must_exist=False)
    else:
        path = Path(os.path.abspath(raw))
    if not path.is_dir():
        raise ValueError(f"Remote directory does not exist: {path}")
    entries = []
    with os.scandir(path) as children:
        for child in children:
            if not query.follow_symlinks and (child.is_symlink() or is_symlink_or_reparse_point(child.path)):
                continue
            if child.is_dir(follow_symlinks=query.follow_symlinks):
                entries.append(DirectoryEntry(name=child.name, path=child.path))
                if len(entries) > 10000:
                    raise ValueError("Directory contains too many subfolders; enter a more specific path.")
    listing = DirectoryListing(
        current_path=str(path),
        parent_path=parent_directory_path(path),
        files=sorted(entries, key=lambda item: item.name.casefold()),
        roots=[DirectoryEntry.model_validate(root) for root in list_filesystem_roots()],
    )
    return listing.model_dump_json()
