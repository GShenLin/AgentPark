"""Resolve only registered source kinds, each within its own root."""
from pathlib import Path
from .document_types import DocumentError


def document_path(store, config, row) -> Path:
    kind = row['source_kind']
    if kind == 'directory':
        root = Path(config.folder).resolve(strict=True)
    elif kind == 'application':
        root = (store.directory / 'application').resolve(strict=True)
    elif kind == 'imported':
        root = (store.directory / 'imported').resolve(strict=True)
    else:
        raise DocumentError(f"未知资料来源：{kind}")
    path = (root / row['path']).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise DocumentError("文档路径超出来源目录或不是文件")
    return path
