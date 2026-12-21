"""Merge validated Computer Use profiles. Historical evidence is read-only."""
import argparse
import base64
from hashlib import blake2b
import json
from pathlib import Path
from uuid import uuid4

import cv2
import numpy as np

from src.computer_use.fast_actor.learning.archive import Journal, write_record
from src.computer_use.fast_actor.learning.detector_store import RuleSet
from src.computer_use.fast_actor.learning.field_trials import Candidate, DetectorBank
from src.computer_use.fast_actor.learning.library import import_profile, project_root
from src.computer_use.fast_actor.learning.map_store import MapStore
from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
from src.computer_use.fast_actor.learning.replay import Score
from src.computer_use.fast_actor.learning.teaching import Curriculum
from src.computer_use.fast_actor.spatial import MapMemory, MapObservation
from src.computer_use.realtime.anticipation import Rule
from src.computer_use.realtime.visual_pattern import Pattern


def load(path):
    return json.loads(path.read_bytes())


def _dedup_tail(items, limit=None):
    seen = []
    for item in items:
        if item in seen:
            seen.remove(item)
        seen.append(item)
    return seen[-limit:] if limit is not None else seen


def merge_journals(journals: list[Journal]) -> Journal:
    """Merge chronological journals for one application into a single application archive."""
    if not journals:
        raise ValueError('No journals to merge.')
    application = journals[0].application
    if any(j.application != application for j in journals):
        raise ValueError('Cannot merge journals from different applications.')
    if len(journals) == 1:
        return journals[0]

    reviews = [r for j in journals for r in j.reviews][-10:]
    latest = max(sum(j.latest for j in journals), len(reviews))
    plan = next((j.plan for j in reversed(journals) if j.plan is not None), None)
    tracked = next((j.tracked for j in reversed(journals) if j.tracked is not None), None)
    markers = _dedup_tail([m for j in journals for m in j.markers], 12)
    places = _dedup_tail([p for j in journals for p in j.places], 24)
    journeys = _dedup_tail([t for j in journals for t in j.journeys], 14)
    prerequisites = _dedup_tail([p for j in journals for p in j.prerequisites], 12)
    incidents = _dedup_tail([i for j in journals for i in j.incidents], 8)
    refs_by_q = {}
    for j in journals:
        for ref in j.references:
            refs_by_q[ref.question] = ref
    references = list(refs_by_q.values())

    cue_examples = []
    for j in reversed(journals):
        for item in j.cue_examples:
            if not any((old.width, old.height) == (item.width, item.height)
                       and old.for_drive() == item.for_drive() for old in cue_examples):
                cue_examples.append(item)
    cue_examples = cue_examples[:16]

    entry_examples = []
    for j in reversed(journals):
        for item in j.entry_examples:
            if not any((old.width, old.height, old.drive) == (item.width, item.height, item.drive)
                       for old in entry_examples):
                entry_examples.append(item)

    meter = next((j.meter for j in reversed(journals) if j.meter is not None), None)
    rules = None
    if meter is not None:
        by_key = {}
        failures = []
        next_rule = 0
        for j in journals:
            if j.meter != meter or j.rules is None:
                continue
            bank = j.rules.restore()
            next_rule = max(next_rule, bank.next_rule)
            failures.extend(bank.failures)
            for c in bank.candidates:
                d = c.rule.pattern.design
                key = (d.subject, d.method, c.rule.condition, c.origin)
                prev = by_key.get(key)
                rank = (c.validated, len(c.tested), c.negative_ms)
                if prev is None or rank > (prev.validated, len(prev.tested), prev.negative_ms):
                    by_key[key] = c
        merged_candidates = sorted(by_key.values(), key=lambda c: (c.eligible, c.rule.number), reverse=True)
        used_numbers = set()
        unique_candidates = []
        for c in merged_candidates:
            if c.rule.number in used_numbers:
                next_rule += 1
                c = Candidate(
                    Rule(next_rule, c.rule.pattern, c.rule.condition, c.rule.threshold,
                         c.rule.cooldown_ms, c.rule.min_lead_ms, c.rule.horizon_ms),
                    c.training, c.origin, set(c.tested), c.validated, c.negative_ms, c.failed, list(c.results))
            used_numbers.add(c.rule.number)
            unique_candidates.append(c)
        merged_bank = DetectorBank(candidates=unique_candidates[:4], next_rule=next_rule)
        merged_bank.failures.extend(failures[-8:])
        rules = RuleSet.capture(merged_bank)

    pending_teachings = list(dict.fromkeys(t for j in journals for t in j.curriculum.pending_teachings))
    curriculum_rules = []
    for j in journals:
        for rule in j.curriculum.rules:
            curriculum_rules.append(rule.model_copy(update=dict(number=len(curriculum_rules)+1)))
    curriculum = Curriculum(pending_teachings=pending_teachings, rules=curriculum_rules)

    total_revision = 0
    reviewed = []
    moves = []
    move_sources = [j for j in journals if j.motor.moves]
    preserve_ids = len(move_sources) <= 1
    for j in journals:
        for digest in j.motor.reviewed:
            if digest not in reviewed:
                reviewed.append(digest)
        for move in j.motor.moves:
            number = move.number if preserve_ids else len(moves)+1
            moves.append(move.model_copy(update=dict(number=number, last_observed=move.last_observed+total_revision)))
        total_revision += j.motor.revision
    moves.sort(key=lambda m: (m.validated, m.last_observed, m.number), reverse=True)
    serial = (move_sources[0].motor.serial if preserve_ids and move_sources
              else max((m.number for m in moves), default=0))
    motor = MotorMemory(moves=moves, revision=total_revision, serial=serial, reviewed=reviewed[-64:])

    return Journal(application=application, latest=latest, plan=plan, tracked=tracked, markers=markers,
                   reviews=reviews, references=references, meter=meter, journeys=journeys,
                   prerequisites=prerequisites, incidents=incidents, rules=rules,
                   cue_examples=cue_examples, entry_examples=entry_examples, places=places,
                   curriculum=curriculum, motor=motor)


def consolidate_legacy_missions(root: Path) -> list[dict]:
    """Migrate legacy mission-keyed archives into per-application learning/<app>.json, backing up originals."""
    legacy_dir = root/'missions'
    if not legacy_dir.is_dir():
        return []
    files = sorted(legacy_dir.glob('*.json'), key=lambda p: p.stat().st_mtime_ns)
    if not files:
        return []
    grouped: dict[str, list[tuple[Path, Journal]]] = {}
    for path in files:
        raw = json.loads(path.read_bytes())
        raw.pop('mission', None)
        journal = Journal.model_validate_json(json.dumps(raw, ensure_ascii=False))
        grouped.setdefault(journal.application, []).append((path, journal))
    report = []
    backup_dir = root/'history'/'missions'
    backup_dir.mkdir(parents=True, exist_ok=True)
    for app, entries in grouped.items():
        target = root/'learning'/f'{app}.json'
        journals = []
        if target.exists():
            journals.append(Journal.model_validate_json(target.read_bytes()))
        journals.extend(j for _, j in entries)
        merged = merge_journals(journals)
        write_record(target, merged)
        backups = []
        for src, _ in entries:
            dest = backup_dir/f'{src.stem}-{uuid4().hex}.json'
            src.replace(dest)
            backups.append(str(dest))
        report.append(dict(application=app, target=str(target), merged_count=len(entries),
                           latest=merged.latest, moves=len(merged.motor.moves),
                           mechanics=len(merged.curriculum.rules),
                           pending_teachings=len(merged.curriculum.pending_teachings),
                           backups=backups))
    return report


def recover_shadow(folder, journal):
    review = load(folder/'review.json')['review']
    if not journal.reviews or review['debrief'] != journal.reviews[-1].model_dump(mode='json'):
        raise ValueError('Replay and latest learning review differ.')
    raw = (folder/'battle.frames').read_bytes()
    if blake2b(raw, digest_size=16).hexdigest() != review['source']:
        raise ValueError('Replay fingerprint mismatch.')
    samples = {}
    offset = 0
    for item in load(folder/'sampling.json'):
        end = offset+item['size']
        samples[item['frame']] = raw[offset:end]
        offset = end
    if offset != len(raw):
        raise ValueError('Invalid replay offsets.')
    bank = DetectorBank()
    for change in review['changes']:
        if change['status'] != 'shadow':
            continue
        spec = change['rule']
        if spec['condition'] == 'transition':
            raise ValueError('Temporal templates require complete motion evidence.')
        design, = [d for d in journal.reviews[-1].designs
                   if d.subject == spec['subject'] and d.method == spec['method']]
        frame = cv2.imdecode(np.frombuffer(samples[design.example], np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError('Unreadable visual example.')
        rule = Rule(spec['id'], Pattern.ground(design, frame), spec['condition'], spec['threshold'],
                    spec['cooldown_ms'], *spec['lead_window_ms'])
        training = Score(**{k: tuple(v) if isinstance(v, list) else v
                            for k, v in change['score'].items() if k != 'supported'})
        if not training.supported:
            raise ValueError('Insufficient evidence for shadow rule.')
        bank.next_rule = max(rule.number, bank.next_rule)
        bank.candidates.append(Candidate(rule, training, review['source']))
    return RuleSet.capture(bank)


def maps_from_traces(folders, destination):
    maps = MapMemory()
    if destination.exists():
        raise FileExistsError('Map already exists. Refusing to replace a newer map.')
    events = []
    for folder in folders:
        index = 0
        with (folder/'model.jsonl').open(encoding='utf-8') as log:
            for line in log:
                item = json.loads(line)
                if item['stage'] == 'observed':
                    index += 1
                if item['stage'] != 'result' or item.get('tool') != 'live_game':
                    continue
                view = item['content'].get('map_view')
                if view:
                    data = (folder/f'frame-{index}.jpg').read_bytes()
                    observation = MapObservation.model_validate(view)
                    event = maps.observe(observation, base64.b64encode(data).decode())
                    events.append(dict(path=str(folder), frame=index, status=event['status'], name=observation.surface))
    MapStore.save(destination, maps)
    return events


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('profiles', type=Path, nargs='*')
    parser.add_argument('--consolidate-missions', action='store_true')
    parser.add_argument('--learning', type=Path)
    parser.add_argument('--replay', type=Path)
    parser.add_argument('--map-trace', type=Path, action='append')
    args = parser.parse_args()
    root = project_root()
    records = []
    for folder in args.profiles:
        if not folder.is_dir():
            raise NotADirectoryError(folder)
        records.extend(import_profile(folder, root))
    report = dict(records=records)
    if args.consolidate_missions:
        report['consolidated'] = consolidate_legacy_missions(root)
    if args.replay or args.map_trace:
        if not args.learning:
            parser.error('Select the source --learning for this evidence.')
        target = root/'learning'/args.learning.name
        journal = Journal.model_validate_json(target.read_bytes())
        if args.replay:
            if journal.rules:
                raise ValueError('Target already has detector history.')
            rules = recover_shadow(args.replay, journal)
            write_record(target, journal.model_copy(update=dict(rules=rules)))
            report['shadow'] = rules.restore().describe()
        if args.map_trace:
            report['maps'] = maps_from_traces(args.map_trace, root/'maps'/(journal.application+'.json'))
    root.mkdir(parents=True, exist_ok=True)
    path = root/f'import-{uuid4().hex}.json'
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf8')
    print(path)


if __name__ == '__main__':
    main()
