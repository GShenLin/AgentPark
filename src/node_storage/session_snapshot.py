"""Copy only the durable conversation while the caller holds its session lock."""
from pathlib import Path
from shutil import copyfile
from stat import S_ISREG

from src.conversation_context.checkpoint import FILENAME as CHECKPOINT_FILENAME
from .node_memory_paths import MEMORY_FILENAME, MESSAGES_FILENAME, iter_archive_date_dirs


def copy_history(source: Path, destination: Path) -> int:
    directories = [source, *map(Path, iter_archive_date_dirs(str(source), reverse=False))]
    message_bytes = 0
    for directory in directories:
        relative = directory.relative_to(source)
        message_bytes += copy_history_file(source, destination, relative / MESSAGES_FILENAME)
        copy_history_file(source, destination, relative / MEMORY_FILENAME)
    copy_history_file(source, destination, Path(CHECKPOINT_FILENAME))
    return message_bytes


def copy_history_file(source: Path, destination: Path, relative: Path) -> int:
    path = source / relative
    try:
        info = path.stat()
    except FileNotFoundError:
        return 0
    if not S_ISREG(info.st_mode) or path.resolve() != path:
        raise ValueError(f"Invalid session history file: {path}")
    target = destination / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    copyfile(path, target)
    return info.st_size
