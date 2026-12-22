"""Directory data only: the initiating browser owns the folder picker UI."""
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.workspace_directories import list_filesystem_roots, parent_directory_path


class DirectoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = ""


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


def list_directories(arguments: dict, workspace: str) -> str:
    query = DirectoryQuery.model_validate(arguments)
    raw = query.path.strip() or workspace
    if not os.path.isabs(raw):
        raise ValueError("Remote directory path must be absolute on the target machine.")
    path = Path(os.path.abspath(raw))
    if not path.is_dir():
        raise ValueError(f"Remote directory does not exist: {path}")
    entries = []
    with os.scandir(path) as children:
        for child in children:
            if child.is_dir():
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
