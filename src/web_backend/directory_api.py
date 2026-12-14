"""HTTP boundary for shared workspace directory and repository creation operations."""
from fastapi import HTTPException

from src.workspace_directories import CreateDirectoryRequest, create_directory
from src.workspace_git import (
    CloneGithubRepositoryRequest,
    GitCommandError,
    GitWorkspaceError,
    clone_github_repository,
)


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


def _format_git_clone_error(exc: GitCommandError) -> str:
    parts = [text.strip() for text in (exc.stderr, exc.stdout) if text and text.strip()]
    if parts:
        return "\n".join(parts)
    return str(exc) or f"git exited with code {exc.returncode}"


def clone_github_repo(payload: CloneGithubRepositoryRequest):
    try:
        return clone_github_repository(payload).model_dump()
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail="同名文件或文件夹已存在") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="没有权限在此目录拉取项目") from exc
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise HTTPException(status_code=404, detail="父目录不存在或不是文件夹") from exc
    except GitCommandError as exc:
        detail = _format_git_clone_error(exc)
        if exc.returncode == 124:
            raise HTTPException(status_code=504, detail=f"从 GitHub 拉取超时：{detail}") from exc
        raise HTTPException(status_code=502, detail=f"从 GitHub 拉取失败：{detail}") from exc
    except (GitWorkspaceError, OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"从 GitHub 拉取失败：{exc}") from exc
