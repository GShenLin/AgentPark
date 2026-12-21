"""One-time branch conversation context seed for native-session harnesses."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

from src.file_transaction import atomic_write_text
from src.message_protocol import envelope_text
from src.node_storage.node_memory_paths import MEMORY_FILENAME, MESSAGES_FILENAME
from src.node_storage.node_memory_store import load_recent_node_memory_records


BRANCH_SEED_FILENAME = ".branch-context-seed.json"
BRANCH_SEED_VERSION = 1
MAX_BRANCH_CONTEXT_CHARS = 80_000
_TRUNCATION_MARKER = "[... earlier messages omitted to fit context budget ...]"


def branch_seed_path(session_dir: str | Path) -> Path:
    return Path(session_dir) / BRANCH_SEED_FILENAME


def write_branch_context_seed(
    session_dir: str | Path,
    *,
    source_session_id: str,
    up_to_message_id: str,
) -> Path:
    path = branch_seed_path(session_dir)
    payload = {
        "version": BRANCH_SEED_VERSION,
        "source_session_id": str(source_session_id),
        "up_to_message_id": str(up_to_message_id),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    atomic_write_text(str(path), json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def read_branch_context_seed(session_dir: str | Path) -> dict | None:
    path = branch_seed_path(session_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or data.get("version") != BRANCH_SEED_VERSION:
        raise ValueError(f"Invalid branch context seed file: {path}")
    return data


def has_branch_context_seed(session_dir: str | Path) -> bool:
    return branch_seed_path(session_dir).is_file()


def clear_branch_context_seed(session_dir: str | Path) -> str | None:
    path = branch_seed_path(session_dir)
    if not path.exists():
        return None
    path.unlink()
    return str(path)


def build_branch_context_prompt(
    session_dir: str | Path,
    *,
    exclude_message_id: str = "",
    max_chars: int = MAX_BRANCH_CONTEXT_CHARS,
) -> str:
    seed = read_branch_context_seed(session_dir)
    if seed is None:
        return ""
    root = Path(session_dir)
    records = load_recent_node_memory_records(
        str(root / MEMORY_FILENAME),
        str(root / MESSAGES_FILENAME),
        limit=None,
    )
    excluded = str(exclude_message_id or "").strip()
    endpoint_id = str(seed.get("up_to_message_id") or "").strip()
    entries: list[str] = []
    for record in records:
        record_id = str(record.get("id") or "").strip()
        if excluded and record_id == excluded:
            break
        formatted = _format_record(record, is_endpoint=bool(endpoint_id and record_id == endpoint_id))
        if formatted:
            entries.append(formatted)
    if not entries:
        return ""
    transcript = _fit_transcript(entries, max_chars=max_chars)
    return (
        "<branched_conversation_context>\n"
        "This session was branched from an earlier message in a previous conversation.\n"
        "Treat the transcript below as the authoritative conversation history up to the branch point.\n"
        "Do not assume or reference anything that happened after the branch point; "
        "continue naturally from here to respond to the user's new message below.\n\n"
        f"{transcript}\n"
        "</branched_conversation_context>"
    )


def _format_record(record: dict, *, is_endpoint: bool) -> str:
    role = str(record.get("role") or "").strip().lower()
    is_excluded = str(record.get("context_policy") or "").strip().lower() == "exclude"
    if role in {"user", "human"}:
        if is_excluded and not is_endpoint:
            return ""
        label = "User"
    elif role in {"assistant", "agent"}:
        if is_excluded and not is_endpoint:
            return ""
        label = "Assistant"
    elif role == "voice":
        if is_excluded and not is_endpoint:
            return ""
        label = "Voice"
    elif is_endpoint and role in {"assistant_progress", "system"}:
        label = "Assistant (branch point)" if role == "assistant_progress" else "System (branch point)"
    else:
        return ""
    text = envelope_text(record).strip()
    if not text:
        return ""
    return f"[{label}]\n{text}"


def _fit_transcript(entries: list[str], *, max_chars: int) -> str:
    full = "\n\n".join(entries)
    if max_chars <= 0 or len(full) <= max_chars:
        return full
    kept_reversed: list[str] = []
    used = len(_TRUNCATION_MARKER) + 2
    for entry in reversed(entries):
        cost = len(entry) + (2 if kept_reversed else 0)
        if kept_reversed and used + cost > max_chars:
            break
        if not kept_reversed and used + len(entry) > max_chars:
            allowance = max(200, max_chars - used)
            kept_reversed.append(entry[-allowance:])
            break
        kept_reversed.append(entry)
        used += cost
    return "\n\n".join([_TRUNCATION_MARKER, *reversed(kept_reversed)])
