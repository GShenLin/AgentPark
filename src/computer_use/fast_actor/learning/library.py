"""Project-scoped Computer Use records. IDs never resolve arbitrary client paths."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import Field

from src.computer_use_settings import FILENAME, load_computer_use_settings
from src.local_model_bindings import model_path
from ...realtime.phase_match import superseded_parent_keys
from ...realtime.policy import Contract
from .archive import Journal, write_record, record_lock as lock
from .archive_lock import archive_file_lock, raise_with_cleanup_error
from .bindings import Finding, Page
from .impact_store import (
    impacts_path_for,
    invalidate_index,
    parse_impact_lines,
    read_impacts_detached,
    rewrite_studies,
    sync_impacts,
)


def project_root():
    space = load_computer_use_settings().memory_space
    return model_path(FILENAME).parent.parent/'data'/'computer_use'/('space-'+space)


def digest(data):
    return sha256(data).hexdigest()


def learning_revision(path: Path, *, raw: bytes | None = None) -> str:
    data = path.read_bytes() if raw is None else raw
    impacts_path = impacts_path_for(path)
    if not impacts_path.exists():
        return digest(data)
    hasher = sha256(data)
    hasher.update(b'\x00')
    hasher.update(impacts_path.read_bytes())
    return hasher.hexdigest()


def decode(kind, raw):
    return (Page if kind == 'bindings' else Journal).model_validate_json(raw)


def describe(path, kind):
    if kind == 'learning':
        with archive_file_lock(path, create_parent=False):
            raw = path.read_bytes()
            value = decode(kind, raw)
            entry = sync_impacts(path, value.application, read_journal=lambda p: decode('learning', p.read_bytes()),
                                 journal=value)
            impacts = tuple(entry.combined.values())
            impacts_path = impacts_path_for(path)
            mtime = path.stat().st_mtime
            if impacts_path.exists():
                mtime = max(mtime, impacts_path.stat().st_mtime)
            info = dict(kind=kind, key=path.stem, revision=learning_revision(path, raw=raw), updated=int(mtime * 1000),
                        application=value.application)
        linked = {trial.key: move.number for move in value.motor.moves for trial in move.timing_experiments}
        refuted = set(value.motor.refuted_impacts)
        superseded = superseded_parent_keys(impacts, refuted=refuted)
        return dict(info, latest=value.latest, places=value.places,
                    moves=value.motor.describe(), impact_count=len(impacts),
                    impact_timings=[dict(s.timing.describe(), frame=s.frame, at_ms=s.at_ms,
                        linked_move=linked.get(s.timing.evidence.key),
                        refuted=s.timing.evidence.key in refuted, replaced=s.timing.evidence.key in superseded)
                        for s in impacts],
                    mechanics=[r.describe() for r in value.curriculum.rules],
                    cue_examples=[item.model_dump() for item in value.cue_examples],
                    entry_examples=[dict(source=item.source, bars=len(item.drive.on_gauge.regions),
                                         cues=len(item.drive.cues)) for item in value.entry_examples],
                    journeys=[x.model_dump() for x in value.journeys],
                    reviews=[r.model_dump() for r in value.reviews],
                    prerequisites=[p.model_dump() for p in value.prerequisites],
                    incidents=[i.model_dump() for i in value.incidents],
                    meter=value.meter.name if value.meter else None,
                    references=[r.model_dump() for r in value.references],
                    rules=value.rules.restore().describe() if value.rules else [],
                    tracked=value.tracked.model_dump() if value.tracked else None)
    raw = path.read_bytes()
    info = dict(kind=kind, key=path.stem, revision=digest(raw), updated=int(path.stat().st_mtime * 1000))
    if kind == 'maps':
        from .map_store import MapStore
        surfaces = MapStore.model_validate_json(raw).surfaces
        return dict(info, application=path.stem, surfaces={k: [label for label, _ in v.landmarks]
                                                        for k, v in surfaces.items()})
    value = decode(kind, raw)
    info['application'] = value.application
    return dict(info, bindings=value.model_dump()['bindings'])


def inventory():
    root = project_root()
    with lock:
        records = [describe(p, kind) for kind in ('bindings', 'learning', 'maps')
                   for p in sorted((root/kind).glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)]
    return dict(path=str(root), space=root.name.removeprefix('space-'), records=records)


class Mutation(Contract):
    kind: Literal['bindings', 'learning', 'maps']
    key: str = Field(pattern='^[0-9a-f]{64}$')
    revision: str = Field(pattern='^[0-9a-f]{64}$')
    space: str
    action: Literal['archive', 'correct', 'remove']
    index: int | None = Field(default=None, ge=0)
    meaning: str | None = Field(default=None, min_length=1, max_length=48)


def change(request: Mutation):
    with lock:
        root = project_root()
        if root.name != 'space-'+request.space:
            raise ValueError('Memory space changed. Refresh before editing.')
        path = root/request.kind/(request.key+'.json')
        if request.kind == 'learning':
            with archive_file_lock(path, create_parent=False):
                if learning_revision(path) != request.revision:
                    raise ValueError('Memory changed. Refresh before editing.')
                if request.action != 'archive':
                    raise ValueError('Select a control binding.')
                backup = root/'history'/request.kind/f'{request.key}-{uuid4().hex}.json'
                backup.parent.mkdir(parents=True, exist_ok=True)
                impacts_path = impacts_path_for(path)
                impacts_backup = backup.with_suffix('.impacts.jsonl')
                moved_impacts = False
                try:
                    if impacts_path.exists():
                        impacts_path.replace(impacts_backup)
                        moved_impacts = True
                    path.replace(backup)
                except BaseException as exc:
                    if moved_impacts:
                        try:
                            impacts_backup.replace(impacts_path)
                        except BaseException as cleanup_exc:
                            raise_with_cleanup_error(exc, cleanup_exc, 'restore archived impact log')
                    raise
                finally:
                    invalidate_index(path)
                return
        raw = path.read_bytes()
        if digest(raw) != request.revision:
            raise ValueError('Memory changed. Refresh before editing.')
        backup = root/'history'/request.kind/f'{request.key}-{uuid4().hex}.json'
        backup.parent.mkdir(parents=True, exist_ok=True)
        if request.action == 'archive':
            path.replace(backup)
            return
        if request.kind != 'bindings' or request.index is None:
            raise ValueError('Select a control binding.')
        page = Page.model_validate_json(raw)
        if request.index >= len(page.bindings):
            raise ValueError('Unknown binding.')
        items = list(page.bindings)
        entry = items.pop(request.index)
        if request.action == 'correct':
            if not request.meaning or not request.meaning.strip():
                raise ValueError('Missing meaning.')
            items.insert(request.index, Finding(**{**entry.model_dump(), 'meaning': request.meaning.strip(),
                         'direction': None, 'evidence': 'User correction: '+request.meaning.strip()}))
        backup.write_bytes(raw)
        write_record(path, Page(application=page.application, bindings=items))


def import_profile(folder: Path, root: Path):
    """Merge known semantic records. Keep the target on conflict and report every conflict."""
    result = []
    with lock:
        for kind in ('bindings', 'learning'):
            for src in sorted((folder/kind).glob('*.json')):
                incoming = decode(kind, src.read_bytes())
                name = incoming.application
                if src.stem != name or len(name) != 64 or any(c not in '0123456789abcdef' for c in name):
                    raise ValueError(f'Mismatched memory identifier: {src}')
                target = root/kind/src.name
                report = dict(source=str(src), target=str(target), conflicts=[], written=False)
                result.append(report)
                if kind == 'learning':
                    incoming_impacts = read_impacts_detached(src, incoming)
                    incoming_meta = incoming.model_copy(update=dict(impacts=[]))
                    with archive_file_lock(target, create_parent=True):
                        if target.exists():
                            existing = decode(kind, target.read_bytes())
                            existing_impacts = read_impacts_detached(target, existing)
                            existing_meta = existing.model_copy(update=dict(impacts=[]))
                            if (existing_meta, existing_impacts) != (incoming_meta, incoming_impacts):
                                report['conflicts'].append('existing learning')
                            continue
                        target_impacts = impacts_path_for(target)
                        if target_impacts.exists():
                            parse_impact_lines(target_impacts.read_bytes())
                            report['conflicts'].append('orphaned impact log')
                            continue
                        wrote_impacts = False
                        if incoming_impacts:
                            rewrite_studies(target_impacts, list(incoming_impacts))
                            wrote_impacts = True
                        try:
                            write_record(target, incoming_meta)
                        except BaseException as exc:
                            if wrote_impacts:
                                try:
                                    target_impacts.unlink(missing_ok=True)
                                except BaseException as cleanup_exc:
                                    invalidate_index(target)
                                    raise_with_cleanup_error(exc, cleanup_exc, 'remove orphaned impact log')
                            invalidate_index(target)
                            raise
                        invalidate_index(target)
                        report['written'] = True
                    continue
                if target.exists():
                    existing = decode(kind, target.read_bytes())
                    entries = list(existing.bindings)
                    for fact in incoming.bindings:
                        other = next((v for v in entries if v.slot == fact.slot and v.basis == fact.basis), None)
                        if other is None:
                            entries.append(fact)
                        elif (other.meaning, other.direction) != (fact.meaning, fact.direction):
                            report['conflicts'].append(fact.model_dump())
                    if entries == existing.bindings:
                        continue
                    incoming = Page(application=name, bindings=entries)
                write_record(target, incoming)
                report['written'] = True
    return result
