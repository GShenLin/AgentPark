"""Copy only the durable conversation while the caller holds its session lock."""
from dataclasses import dataclass
import json
from pathlib import Path
from shutil import copyfile
from stat import S_ISREG

from src.conversation_context.checkpoint import FILENAME as CHECKPOINT_FILENAME
from src.file_transaction import atomic_write_text
from .node_memory_paths import MEMORY_FILENAME, MESSAGES_FILENAME, iter_archive_date_dirs
from .node_memory_records import parse_record_line, write_markdown_records


class SessionMessageNotFound(ValueError):
    """Raised when a requested branch endpoint message does not exist in the session."""


@dataclass(frozen=True)
class HistorySnapshotResult:
    message_bytes: int
    truncated: bool


@dataclass(frozen=True)
class _IndexedLine:
    dir_index: int
    record_index: int
    raw_line: str
    record: dict


def copy_history(source: Path, destination: Path) -> int:
    directories = [source, *map(Path, iter_archive_date_dirs(str(source), reverse=False))]
    message_bytes = 0
    for directory in directories:
        relative = directory.relative_to(source)
        message_bytes += copy_history_file(source, destination, relative / MESSAGES_FILENAME)
        copy_history_file(source, destination, relative / MEMORY_FILENAME)
    copy_history_file(source, destination, Path(CHECKPOINT_FILENAME))
    return message_bytes


def copy_history_up_to(source: Path, destination: Path, up_to_message_id: str) -> HistorySnapshotResult:
    target_id = str(up_to_message_id or "").strip()
    if not target_id:
        raise ValueError("up_to_message_id must not be blank")

    directories = [*map(Path, iter_archive_date_dirs(str(source), reverse=False)), source]
    per_dir_entries: list[list[_IndexedLine]] = []
    all_entries: list[_IndexedLine] = []

    for dir_index, directory in enumerate(directories):
        messages_path = directory / MESSAGES_FILENAME
        entries = _read_indexed_lines(messages_path, dir_index)
        per_dir_entries.append(entries)
        all_entries.extend(entries)

    cutoff_index = next(
        (idx for idx, entry in enumerate(all_entries) if str(entry.record.get("id") or "").strip() == target_id),
        -1,
    )
    if cutoff_index < 0:
        raise SessionMessageNotFound("message not found in this session")

    end_index = cutoff_index
    while end_index + 1 < len(all_entries) and _is_metadata_for_message(all_entries[end_index + 1].record, target_id):
        end_index += 1

    truncated = (end_index + 1) < len(all_entries)
    if not truncated:
        return HistorySnapshotResult(message_bytes=copy_history(source, destination), truncated=False)

    cutoff_entry = all_entries[end_index]
    message_bytes = 0
    for dir_index in range(cutoff_entry.dir_index):
        relative = directories[dir_index].relative_to(source)
        message_bytes += copy_history_file(source, destination, relative / MESSAGES_FILENAME)
        copy_history_file(source, destination, relative / MEMORY_FILENAME)

    cutoff_dir = directories[cutoff_entry.dir_index]
    relative = cutoff_dir.relative_to(source)
    dir_entries = per_dir_entries[cutoff_entry.dir_index]
    if cutoff_entry.record_index == len(dir_entries) - 1:
        message_bytes += copy_history_file(source, destination, relative / MESSAGES_FILENAME)
        copy_history_file(source, destination, relative / MEMORY_FILENAME)
    else:
        kept_in_dir = dir_entries[:cutoff_entry.record_index + 1]
        target_messages = destination / relative / MESSAGES_FILENAME
        target_memory = destination / relative / MEMORY_FILENAME
        target_messages.parent.mkdir(parents=True, exist_ok=True)
        payload = "".join(entry.raw_line for entry in kept_in_dir)
        atomic_write_text(str(target_messages), payload, encoding="utf-8")
        write_markdown_records(str(target_memory), [entry.record for entry in kept_in_dir])
        message_bytes += target_messages.stat().st_size

    _copy_checkpoint_if_applicable(source, destination, all_entries[:end_index + 1])
    return HistorySnapshotResult(message_bytes=message_bytes, truncated=True)


def _read_indexed_lines(path: Path, dir_index: int) -> list[_IndexedLine]:
    try:
        info = path.stat()
    except FileNotFoundError:
        return []
    if not S_ISREG(info.st_mode) or path.resolve() != path:
        raise ValueError(f"Invalid session history file: {path}")
    entries: list[_IndexedLine] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            record = parse_record_line(line, line_number=line_number)
            if record is None:
                continue
            normalized_line = line if line.endswith("\n") else line + "\n"
            entries.append(_IndexedLine(dir_index, len(entries), normalized_line, record))
    return entries


def _is_metadata_for_message(record: dict, message_id: str) -> bool:
    if str(record.get("role") or "").strip().lower() != "metadata":
        return False
    parts = record.get("parts")
    if not isinstance(parts, list):
        return False
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "structured":
            continue
        data = part.get("data")
        if not isinstance(data, dict) or data.get("kind") != "response_metadata":
            continue
        target = data.get("target")
        if (
            isinstance(target, dict)
            and target.get("type") == "message"
            and str(target.get("message_id") or "").strip() == message_id
        ):
            return True
    return False


def _copy_checkpoint_if_applicable(source: Path, destination: Path, kept_entries: list[_IndexedLine]) -> None:
    checkpoint_path = source / CHECKPOINT_FILENAME
    if not checkpoint_path.exists():
        return
    try:
        data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    covered = data.get("covered") if isinstance(data, dict) else None
    if type(covered) is not int or covered < 1:
        return
    has_voice = any(entry.record.get("role") == "voice" for entry in kept_entries)
    if not has_voice:
        dialogue_count = sum(
            1
            for entry in kept_entries
            if entry.record.get("role") in {"user", "assistant"}
            and entry.record.get("context_policy") != "exclude"
        )
        if covered > dialogue_count:
            return
    copy_history_file(source, destination, Path(CHECKPOINT_FILENAME))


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
