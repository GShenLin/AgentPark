"""HTTP boundary for the shared directory creation operation."""
from fastapi import HTTPException

from src.workspace_directories import CreateDirectoryRequest, create_directory


def create_folder(payload: CreateDirectoryRequest):
    try:
        return create_directory(payload).model_dump()
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail="同名文件或文件夹已存在") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="没有权限在此目录创建文件夹") from exc
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise HTTPException(status_code=404, detail="父目录不存在或不是文件夹") from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"创建文件夹失败：{exc}") from exc
