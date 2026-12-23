"""Append-only durable per-impact store with incremental indexing."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Callable
from uuid import uuid4

from ...contracts import ComputerUseError
from ...realtime.phase_match import Study
from .archive_lock import (
    archive_file_lock,
    lock_path_for,
    raise_with_cleanup_error,
    raise_with_cleanup_errors,
)

_MAX_INDEX_ENTRIES = 32


def impacts_path_for(journal_path: Path) -> Path:
    return journal_path.with_suffix('.impacts.jsonl')


def stat_sig(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def normalize_studies(studies) -> list[Study]:
    """Validate and normalize studies to retain only the anchor phase used by timing."""
    snapshots: list[Study] = []
    seen: dict[str, Study] = {}
    for study in studies:
        if not study.timing:
            raise ValueError('Impact has no timing assessment.')
        anchor = study.timing.anchor_frame
        chosen = next((v for v in study.candidates if v.anchor == anchor), None)
        if anchor is not None and chosen is None:
            raise ValueError('Impact anchor does not reference a replay phase.')
        normalized = study.model_copy(update=dict(candidates=[chosen] if chosen else []))
        key = normalized.timing.evidence.key
        if key in seen:
            if seen[key] != normalized:
                raise ValueError('Conflicting replay for an existing impact.')
            continue
        seen[key] = normalized
        snapshots.append(normalized)
    return snapshots


def parse_impact_lines(raw: bytes) -> list[Study]:
    """Strictly decode NDJSON impact records. Never silently drop truncated or corrupt lines."""
    if not raw:
        return []
    if not raw.endswith(b'\n'):
        raise ValueError('Truncated impact record in impact log.')
    parsed: list[Study] = []
    for line in raw.split(b'\n')[:-1]:
        if not line.strip():
            raise ValueError('Empty line in impact log.')
        study = Study.model_validate_json(line)
        if study.timing is None:
            raise ValueError('Impact has no timing assessment.')
        parsed.append(study)
    return parsed


def merge_studies(existing: dict[str, Study], incoming) -> dict[str, Study]:
    """Merge studies by evidence key while rejecting any conflicting definition."""
    combined = dict(existing)
    for item in incoming:
        if item.timing is None:
            raise ValueError('Impact has no timing assessment.')
        key = item.timing.evidence.key
        if key in combined and combined[key] != item:
            raise ValueError('Conflicting replay for an existing impact.')
        combined[key] = item
    return combined


@dataclass
class PathImpactIndex:
    journal_sig: tuple[int, int, int, int, int] | None = None
    journal_application: str | None = None
    legacy_impacts: dict[str, Study] = field(default_factory=dict)
    log_sig: tuple[int, int, int, int, int] | None = None
    log_offset: int = 0
    log_impacts: dict[str, Study] = field(default_factory=dict)
    combined: dict[str, Study] = field(default_factory=dict)


_INDEX_CACHE: OrderedDict[Path, PathImpactIndex] = OrderedDict()


def invalidate_index(journal_path: Path) -> None:
    _INDEX_CACHE.pop(journal_path.resolve(), None)


def _get_or_create_index(resolved: Path) -> PathImpactIndex:
    entry = _INDEX_CACHE.get(resolved)
    if entry is not None:
        _INDEX_CACHE.move_to_end(resolved)
        return entry
    entry = PathImpactIndex()
    _INDEX_CACHE[resolved] = entry
    while len(_INDEX_CACHE) > _MAX_INDEX_ENTRIES:
        _INDEX_CACHE.popitem(last=False)
    return entry


def sync_impacts(
    journal_path: Path,
    application: str | None,
    *,
    read_journal: Callable[[Path], object],
    journal: object | None = None,
) -> PathImpactIndex:
    """Incrementally synchronize legacy Journal.impacts and append-only .impacts.jsonl.

    Caller must hold record_lock and archive_file_lock(journal_path).
    Rejects orphaned .impacts.jsonl files whose main journal is missing.
    """
    resolved = journal_path.resolve()
    cached = _INDEX_CACHE.get(resolved)
    base = cached if cached is not None else PathImpactIndex()

    j_sig = stat_sig(journal_path)
    l_path = impacts_path_for(journal_path)
    l_sig = stat_sig(l_path)
    if journal is None and j_sig is None and l_sig is not None:
        raise ComputerUseError('Orphaned impact log without application journal.')

    j_app = base.journal_application
    legacy = base.legacy_impacts
    legacy_changed = False

    if journal is not None:
        if application is not None and journal.application != application:
            raise ComputerUseError('Mismatched application history.')
        if cached is None or j_sig != base.journal_sig or j_app != journal.application:
            j_app = journal.application
            legacy = merge_studies({}, journal.impacts)
            legacy_changed = True
    elif j_sig != base.journal_sig:
        if j_sig is None:
            j_app = None
            legacy = {}
        else:
            loaded = read_journal(journal_path)
            if application is not None and loaded.application != application:
                raise ComputerUseError('Mismatched application history.')
            j_app = loaded.application
            legacy = merge_studies({}, loaded.impacts)
        legacy_changed = True
    elif application is not None and j_app is not None and j_app != application:
        raise ComputerUseError('Mismatched application history.')

    l_offset = base.log_offset
    log_impacts = base.log_impacts
    log_changed = False
    delta_studies: list[Study] | None = None

    if l_sig == base.log_sig:
        pass
    elif l_sig is None:
        l_offset = 0
        log_impacts = {}
        log_changed = True
    elif (
        base.log_sig is not None
        and l_sig[0] == base.log_sig[0]
        and l_sig[1] == base.log_sig[1]
        and l_sig[2] > base.log_offset
    ):
        with l_path.open('rb') as handle:
            handle.seek(base.log_offset)
            delta = handle.read()
            new_offset = handle.tell()
        delta_studies = parse_impact_lines(delta)
        log_impacts = merge_studies(base.log_impacts, delta_studies)
        l_offset = new_offset
        log_changed = True
    else:
        raw = l_path.read_bytes()
        parsed = parse_impact_lines(raw)
        log_impacts = merge_studies({}, parsed)
        l_offset = len(raw)
        log_changed = True

    if legacy_changed or (log_changed and delta_studies is None):
        combined = merge_studies(legacy, log_impacts.values())
    elif delta_studies is not None:
        combined = merge_studies(base.combined, delta_studies)
    else:
        combined = base.combined

    entry = _get_or_create_index(resolved)
    entry.journal_sig = j_sig
    entry.journal_application = j_app
    entry.legacy_impacts = legacy
    entry.log_sig = l_sig
    entry.log_offset = l_offset
    entry.log_impacts = log_impacts
    entry.combined = combined
    return entry


def append_studies(impacts_path: Path, studies: list[Study]) -> tuple[tuple[int, int, int, int, int] | None, int, bool, int]:
    """Durably append compact NDJSON studies. Preserves both primary and rollback errors."""
    if not studies:
        sig = stat_sig(impacts_path)
        size = sig[2] if sig is not None else 0
        return sig, size, sig is not None, size

    payload = b''.join((s.model_dump_json() + '\n').encode('utf-8') for s in studies)
    impacts_path.parent.mkdir(parents=True, exist_ok=True)
    existed = impacts_path.exists()
    start_pos = 0
    end_pos = 0
    primary: BaseException | None = None
    cleanup_errors: list[tuple[str, BaseException]] = []
    with impacts_path.open('a+b') as handle:
        handle.seek(0, os.SEEK_END)
        start_pos = handle.tell()
        try:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
            end_pos = handle.tell()
        except BaseException as exc:
            primary = exc
            try:
                handle.seek(start_pos)
                handle.truncate(start_pos)
                handle.flush()
            except BaseException as rollback_exc:
                cleanup_errors.append(('truncate impact log', rollback_exc))
    if primary is not None:
        if not existed and start_pos == 0:
            try:
                impacts_path.unlink(missing_ok=True)
            except BaseException as unlink_exc:
                cleanup_errors.append(('remove empty impact log', unlink_exc))
        if cleanup_errors:
            raise_with_cleanup_errors(primary, cleanup_errors)
        raise primary
    return stat_sig(impacts_path), end_pos, existed, start_pos


def rollback_append(impacts_path: Path, *, existed: bool, start_pos: int) -> None:
    """Undo a just-appended slice if a paired operation fails immediately afterward."""
    if not existed and start_pos == 0:
        impacts_path.unlink(missing_ok=True)
        return
    if impacts_path.exists():
        with impacts_path.open('r+b') as handle:
            handle.seek(start_pos)
            handle.truncate(start_pos)
            handle.flush()
            os.fsync(handle.fileno())


def rewrite_studies(impacts_path: Path, studies: list[Study]) -> tuple[tuple[int, int, int, int, int] | None, int]:
    """Atomically rewrite the impact log (used only for one-time legacy migration or import)."""
    payload = b''.join((s.model_dump_json() + '\n').encode('utf-8') for s in studies)
    impacts_path.parent.mkdir(parents=True, exist_ok=True)
    temp = impacts_path.with_suffix(f'.{uuid4().hex}.tmp')
    primary: BaseException | None = None
    try:
        with temp.open('wb') as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, impacts_path)
    except BaseException as exc:
        primary = exc
        raise
    finally:
        try:
            temp.unlink(missing_ok=True)
        except BaseException as cleanup_exc:
            if primary is not None:
                raise_with_cleanup_error(primary, cleanup_exc, 'remove temp impact log')
            raise
    return stat_sig(impacts_path), len(payload)


def read_impacts_detached(journal_path: Path, journal) -> tuple[Study, ...]:
    """Read merged impacts without mutating cache or creating lockfiles (e.g. external import source)."""
    impacts_path = impacts_path_for(journal_path)
    legacy = merge_studies({}, journal.impacts)
    if not impacts_path.exists():
        return tuple(legacy.values())
    parsed = parse_impact_lines(impacts_path.read_bytes())
    return tuple(merge_studies(legacy, parsed).values())


__all__ = [
    'PathImpactIndex',
    'append_studies',
    'archive_file_lock',
    'impacts_path_for',
    'invalidate_index',
    'lock_path_for',
    'merge_studies',
    'normalize_studies',
    'parse_impact_lines',
    'raise_with_cleanup_error',
    'raise_with_cleanup_errors',
    'read_impacts_detached',
    'rewrite_studies',
    'rollback_append',
    'stat_sig',
    'sync_impacts',
]
