"""Directory listing and creation contracts shared by runtime APIs and remote workers."""
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator


def list_filesystem_roots() -> list[dict[str, str]]:
    if os.name == "nt":
        candidates = (
            os.listdrives()
            if hasattr(os, "listdrives")
            else [f"{letter}:\\" for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]
        )
        roots = [drive for drive in candidates if os.path.isdir(drive)]
    else:
        roots = ["/"]
    return [{"name": root, "path": root, "type": "dir"} for root in roots]


def parent_directory_path(path: str | Path) -> str | None:
    resolved = Path(path)
    return str(resolved.parent) if resolved.parent != resolved else None


_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"COM{i}" for i in "123456789¹²³"), *(f"LPT{i}" for i in "123456789¹²³"),
})


def validate_single_directory_name(value: str) -> str:
    if not value.strip() or value in {".", ".."}:
        raise ValueError("请输入有效的文件夹名称")
    if any(c in value for c in '/\\<>:"|?*') or any(ord(c) < 32 for c in value):
        raise ValueError("文件夹名称不能包含路径分隔符或特殊字符")
    if value.endswith((".", " ")):
        raise ValueError("文件夹名称不能以句点或空格结尾")
    if value.split(".")[0].upper() in _WINDOWS_RESERVED_NAMES:
        raise ValueError("该文件夹名称是系统保留名称")
    return value


class CreateDirectoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    parent_path: str
    name: str

    @field_validator("parent_path")
    @classmethod
    def nonempty_parent(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("父目录不能为空")
        return value

    @field_validator("name")
    @classmethod
    def single_directory_name(cls, value: str) -> str:
        return validate_single_directory_name(value)


class CreatedDirectory(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str
    name: str
    type: Literal["dir"] = "dir"


def create_directory(request: CreateDirectoryRequest) -> CreatedDirectory:
    if not os.path.isabs(request.parent_path):
        raise ValueError("父目录必须是目标设备上的绝对路径")
    parent = Path(request.parent_path)
    if not parent.is_dir():
        raise NotADirectoryError(f"父目录不存在或不是文件夹：{parent}")
    target = parent / request.name
    # Create exactly one child. Existing entries must never be reused or replaced.
    target.mkdir()
    return CreatedDirectory(path=str(target), name=request.name)
