"""Immutable per-commit state snapshots aligning persisted ACP session state with Broker commits."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

from .contracts import AcpStatePersistError

_SNAPSHOT_FILENAME_RE = re.compile(r"^s_(?P<pid>[A-Za-z0-9]+)_(?P<gen>\d+)_(?P<ver>\d+)\.json$")


def snapshot_id_for(process_id: str, writer_generation: int, state_version: int) -> str:
    return f"s_{process_id[:12]}_{int(writer_generation)}_{int(state_version)}"


def _snapshot_path(state_dir: Path, snapshot_id: str) -> Path:
    if not _SNAPSHOT_FILENAME_RE.match(f"{snapshot_id}.json"):
        raise ValueError(f"Invalid broker snapshot id: {snapshot_id!r}")
    return state_dir / f"{snapshot_id}.json"


def _atomic_write_short_tmp(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".s.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, str(path))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def stage_immutable_state_snapshot(
    state_dir: Path,
    *,
    process_id: str,
    writer_generation: int,
    state_version: int,
    state_dict: dict[str, Any],
) -> str:
    """Write one immutable snapshot file keyed by (process_id, writer_generation, state_version)."""
    snap_id = snapshot_id_for(process_id, writer_generation, state_version)
    path = _snapshot_path(state_dir, snap_id)
    envelope = {
        "process_id": process_id,
        "writer_generation": int(writer_generation),
        "state_version": int(state_version),
        "snapshot_id": snap_id,
        "state": dict(state_dict),
    }
    try:
        _atomic_write_short_tmp(path, json.dumps(envelope, ensure_ascii=False, indent=2) + "\n")
    except OSError as exc:
        raise AcpStatePersistError(f"Failed staging immutable snapshot {path}: {exc}") from exc
    return snap_id


def prune_obsolete_state_snapshots(
    state_dir: Path,
    *,
    process_id: str,
    committed_generation: int,
    committed_version: int,
) -> None:
    """Delete ONLY snapshots for process_id with version < committed_version AND generation <= committed_generation.

    A paused stale writer (lower generation / lower version) can NEVER delete a newer owner's committed snapshot.
    """
    if not state_dir.is_dir():
        return
    pid_prefix = process_id[:12]
    try:
        entries = list(state_dir.iterdir())
    except OSError as exc:
        print(
            f"[acp-snapshot] failed listing snapshots for process={process_id} version={committed_version}: {exc}",
            file=sys.stderr,
        )
        return
    for entry in entries:
        match = _SNAPSHOT_FILENAME_RE.match(entry.name)
        if not match or match.group("pid") != pid_prefix:
            continue
        file_gen = int(match.group("gen"))
        file_ver = int(match.group("ver"))
        if file_ver < int(committed_version) and file_gen <= int(committed_generation):
            try:
                entry.unlink(missing_ok=True)
            except OSError as exc:
                print(
                    f"[acp-snapshot] failed pruning obsolete snapshot {entry.name} "
                    f"(process={process_id} committed_v={committed_version}): {exc}",
                    file=sys.stderr,
                )


def load_committed_broker_state_snapshot(
    state_dir: Path,
    *,
    process_id: str,
    state_version: int,
    state_snapshot_id: str = "",
) -> dict[str, Any] | None:
    """Load the exact immutable snapshot committed by the Broker for (process_id, state_version, state_snapshot_id)."""
    if state_version <= 0:
        return None
    if not state_snapshot_id:
        raise RuntimeError(
            f"Cannot verify live Broker ACP process {process_id}: missing state_snapshot_id for version {state_version}."
        )
    path = _snapshot_path(state_dir, state_snapshot_id)
    if not path.is_file():
        raise RuntimeError(
            f"Cannot verify live Broker ACP process {process_id}: "
            f"missing committed snapshot {state_snapshot_id!r} for version {state_version}."
        )
    try:
        envelope = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Cannot verify live Broker ACP process {process_id}: failed reading snapshot {path}: {exc}"
        ) from exc
    if (
        not isinstance(envelope, dict)
        or envelope.get("process_id") != process_id
        or int(envelope.get("state_version") or 0) != int(state_version)
        or envelope.get("snapshot_id") != state_snapshot_id
        or not isinstance(envelope.get("state"), dict)
    ):
        raise RuntimeError(
            f"Cannot verify live Broker ACP process {process_id}: snapshot envelope mismatch in {path}."
        )
    return dict(envelope["state"])
