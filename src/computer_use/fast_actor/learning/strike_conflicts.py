"""Order-independent detection of direct contradictions between confirmed named strikes and false alarms."""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ...realtime.impact import MAX_PREDICTION_ERROR_MS
from ...realtime.move_clock import Forecast, Move, Strike
from .recording_types import Clip, Sample
from .strike_matching import (
    ForecastKey,
    ForecastPair,
    StrikeEligibility,
    classify_strike_entries,
    compete_unique_best,
    dedupe_forecasts,
    forecast_identity_key,
    resolve_batch_contacts,
)
from .strike_timing import distinct_simultaneous_subject


@dataclass(frozen=True)
class StrikeAlarmConflict:
    """Direct contradiction between a confirmed named strike and a refuted forecast frame."""

    strike_index: int
    move: int
    forecast_frame: int
    conflicting_frames: tuple[int, ...]
    windup: int
    contact: int
    predicted_contact_ms: int
    observed_contact_ms: int
    error_ms: int
    segment: int


@dataclass(frozen=True)
class ForecastAlarmTargets:
    """Single-pass partition of forecast frames by refutability in a clip."""

    unique: dict[int, Forecast]
    ambiguous: frozenset[int]
    incomplete: frozenset[int]


def source_digest(source: str) -> str:
    prefix, sep, _ = source.partition(':')
    return prefix if sep else ''


def _segment_ends(samples: Sequence[Sample]) -> dict[int, int]:
    ends: dict[int, int] = {}
    for s in samples:
        prev = ends.get(s.segment)
        if prev is None or s.ms > prev:
            ends[s.segment] = s.ms
    return ends


def _forecast_refutable_in_clip(
    f: Forecast,
    frames: Mapping[int, Sample],
    seg_ends: Mapping[int, int],
) -> bool:
    sample = frames.get(f.frame)
    return sample is not None and f.contact_ms <= seg_ends[sample.segment]


def classify_forecast_alarms(clip: Clip) -> ForecastAlarmTargets:
    """Partition forecast frames into unique refutable targets, ambiguous frames, and incomplete/unanchored frames.

    A forecast is refutable only when its confirmation frame is present in `clip.samples` and its
    predicted contact falls within that frame's sampling segment. Exact identical refutable duplicates
    on the same frame collapse to one target; frames with >=2 distinct refutable forecasts are
    ambiguous; frames present in `clip.forecasts` with zero refutable forecasts are incomplete.
    """
    samples = clip.samples
    forecasts = clip.forecasts
    if not forecasts:
        return ForecastAlarmTargets({}, frozenset(), frozenset())
    forecast_frames = {f.frame for f in forecasts}
    if not samples:
        return ForecastAlarmTargets({}, frozenset(), frozenset(forecast_frames))
    frames = {s.frame: s for s in samples}
    seg_ends = _segment_ends(samples)
    by_frame: dict[int, dict[ForecastKey, Forecast]] = {}
    for f in forecasts:
        if not _forecast_refutable_in_clip(f, frames, seg_ends):
            continue
        bucket = by_frame.setdefault(f.frame, {})
        bucket.setdefault(forecast_identity_key(f), f)
    unique_targets: dict[int, Forecast] = {}
    ambiguous_frames: set[int] = set()
    for frame_id, items in by_frame.items():
        if len(items) == 1:
            unique_targets[frame_id] = next(iter(items.values()))
        else:
            ambiguous_frames.add(frame_id)
    incomplete_frames = forecast_frames - set(unique_targets) - ambiguous_frames
    return ForecastAlarmTargets(
        unique=unique_targets,
        ambiguous=frozenset(ambiguous_frames),
        incomplete=frozenset(incomplete_frames),
    )


def refutable_forecasts_by_frame(clip: Clip) -> tuple[dict[int, Forecast], frozenset[int]]:
    """Partition complete-interval forecasts by frame into uniquely targetable vs ambiguous frames.

    Exact identical Forecast duplicates on the same frame collapse to one target without double-crediting
    or double-refuting; any frame carrying >=2 distinct predictions is marked ambiguous.
    """
    classified = classify_forecast_alarms(clip)
    return classified.unique, classified.ambiguous


def citable_false_alarm_frames(
    clip: Clip,
    displayed_frames: set[int],
    selected_candidates: Sequence[Forecast],
) -> list[int]:
    """Return displayed candidate frames that uniquely identify a single refutable prediction in `clip`."""
    unique_targets, _ = refutable_forecasts_by_frame(clip)
    seen: set[int] = set()
    result: list[int] = []
    for f in selected_candidates:
        if f.frame in displayed_frames and f.frame in unique_targets and f.frame not in seen:
            seen.add(f.frame)
            result.append(f.frame)
    return result


def strike_false_alarm_conflicts(
    clip: Clip,
    notes: Sequence[Strike],
    false_alarms: Iterable[int],
    *,
    known_moves: Mapping[int, Move] | None = None,
    digest: str | None = None,
    eligibility: StrikeEligibility | None = None,
) -> list[StrikeAlarmConflict]:
    """Order-independently detect contradictions where confirmed named strikes and false_alarms target the same match."""
    alarm_frames = set(false_alarms)
    samples = clip.samples
    forecasts = clip.forecasts
    if not alarm_frames or not samples or not forecasts:
        return []
    unique_targets, _ = refutable_forecasts_by_frame(clip)
    alarm_frames &= set(unique_targets)
    if not alarm_frames:
        return []
    frames = {s.frame: s for s in samples}
    seg_ends = _segment_ends(samples)
    complete_forecasts = [
        f for f in dedupe_forecasts(forecasts)
        if _forecast_refutable_in_clip(f, frames, seg_ends)
    ]
    alarm_target_keys = {forecast_identity_key(unique_targets[fr]) for fr in alarm_frames}
    elig = eligibility if eligibility is not None else classify_strike_entries(frames, notes, known_moves=known_moves)
    resolutions, _, _, _ = resolve_batch_contacts(
        clip, frames, elig.eligible, conflicting_duplicate_entries=elig.conflicting_duplicate_entries,
    )
    named_entries: list[tuple[int, Strike, Sample, Sample, int]] = [
        (idx, note, a, b, resolutions[idx].contact_ms)
        for idx, note, a, b in elig.eligible
        if note.move is not None
    ]
    disputed_rep_ids: set[int] = set()
    for rep_idx, rep_note, a, b, _ in elig.outcome_disputed_groups:
        disputed_rep_ids.add(rep_idx)
        named_entries.append((rep_idx, rep_note, a, b, b.ms))
    if not named_entries:
        return []

    unrefuted_pairs: list[ForecastPair] = []
    alarm_candidates: dict[int, list[Forecast]] = {}
    for strike_index, note, a, b, contact_ms in named_entries:
        candidates = [
            f for f in complete_forecasts
            if f.move == note.move and not f.impact_key
            and f.frame in frames and frames[f.frame].segment == b.segment
            and a.ms - 300 <= f.ms < contact_ms
            and abs(contact_ms - f.contact_ms) <= MAX_PREDICTION_ERROR_MS
            and not (digest and source_digest(f.source) == digest)
            and not distinct_simultaneous_subject(clip, frames, note, a, f)
        ]
        for f in candidates:
            if forecast_identity_key(f) in alarm_target_keys:
                alarm_candidates.setdefault(strike_index, []).append(f)
            else:
                unrefuted_pairs.append(((abs(f.contact_ms - contact_ms), abs(f.ms - a.ms)), strike_index, f))

    # Also include non-outcome-disputed conflicting duplicate entries as non-consumable blockers on unrefuted
    # complete forecasts so a weaker clean strike cannot falsely treat a disputed forecast as its explanation.
    extra_blocker_ids: set[int] = set()
    seen_extra: set[tuple[int, int, int, int, int, int, int]] = {
        (b.frame, rep_note.move, rep_note.windup, rep_note.box.left, rep_note.box.top, rep_note.box.right, rep_note.box.bottom)
        for _, rep_note, _, b, _ in elig.outcome_disputed_groups
        if rep_note.move is not None
    }
    for _, note, a, b in elig.conflicting_duplicate_entries:
        if note.move is None:
            continue
        box = note.box
        sig = (b.frame, note.move, note.windup, box.left, box.top, box.right, box.bottom)
        if sig in seen_extra:
            continue
        seen_extra.add(sig)
        b_idx = -(len(extra_blocker_ids) + 1)
        extra_blocker_ids.add(b_idx)
        for f in complete_forecasts:
            if (f.move == note.move and not f.impact_key
                    and forecast_identity_key(f) not in alarm_target_keys
                    and f.frame in frames and frames[f.frame].segment == b.segment
                    and a.ms - 300 <= f.ms < b.ms
                    and abs(b.ms - f.contact_ms) <= MAX_PREDICTION_ERROR_MS
                    and not (digest and source_digest(f.source) == digest)
                    and not distinct_simultaneous_subject(clip, frames, note, a, f)):
                unrefuted_pairs.append(((abs(f.contact_ms - b.ms), abs(f.ms - a.ms)), b_idx, f))

    blocker_ids = frozenset(disputed_rep_ids | extra_blocker_ids)
    comp = compete_unique_best(unrefuted_pairs, blocker_strikes=blocker_ids)
    explained_strikes = set(comp.strike_forecasts) | (set(comp.blocker_wins) & disputed_rep_ids)
    by_index = {idx: (note, a, b, contact_ms) for idx, note, a, b, contact_ms in named_entries}
    alarm_by_strike: dict[int, list[Forecast]] = {}
    alarm_pool: dict[int, list[ForecastPair]] = {}
    for strike_index, cands in alarm_candidates.items():
        if strike_index in explained_strikes:
            continue
        _, a, _, contact_ms = by_index[strike_index]
        for f in cands:
            alarm_pool.setdefault(f.frame, []).append(
                ((abs(f.contact_ms - contact_ms), abs(f.ms - a.ms)), strike_index, f)
            )
    for items in alarm_pool.values():
        best_score = min(item[0] for item in items)
        for score, s_idx, f in items:
            if score == best_score:
                alarm_by_strike.setdefault(s_idx, []).append(f)

    conflicts: list[StrikeAlarmConflict] = []
    for strike_index, note, a, b, contact_ms in named_entries:
        cands = alarm_by_strike.get(strike_index)
        if not cands or note.move is None:
            continue
        best_alarm = min(cands, key=lambda event: (abs(event.contact_ms - contact_ms), event.frame))
        conflicts.append(
            StrikeAlarmConflict(
                strike_index=strike_index,
                move=note.move,
                forecast_frame=best_alarm.frame,
                conflicting_frames=tuple(sorted({f.frame for f in cands})),
                windup=note.windup,
                contact=note.contact,
                predicted_contact_ms=best_alarm.contact_ms,
                observed_contact_ms=contact_ms,
                error_ms=contact_ms - best_alarm.contact_ms,
                segment=b.segment,
            )
        )
    return conflicts


def has_actionable_alarm(
    alarm_set: set[int],
    unique_alarm_targets: Mapping[int, Forecast],
    conflicted_alarms: set[int],
    existing: Mapping[int, Move],
    refuted_impacts: Sequence[str],
    digest: str,
) -> bool:
    """Return True when at least one non-conflicted unique alarm can write new refutation evidence."""
    return any(
        frame_id in alarm_set and frame_id not in conflicted_alarms
        and (
            (target.impact_key and target.impact_key not in refuted_impacts)
            or (target.move in existing and not (digest and source_digest(target.source) == digest))
        )
        for frame_id, target in unique_alarm_targets.items()
    )


def conflict_rows(
    clip: Clip,
    notes: Sequence[Strike],
    conflicts: Sequence[StrikeAlarmConflict],
    eligibility: StrikeEligibility,
    *,
    ambiguous_alarms: Iterable[int] = (),
    incomplete_alarms: Iterable[int] = (),
) -> list[dict[str, Any]]:
    """Format diagnostic rows for contradiction, ambiguity, or incomplete-alarm rejections without mutating memory."""
    amb_set = set(ambiguous_alarms)
    inc_set = set(incomplete_alarms) - amb_set
    unique_targets, _ = refutable_forecasts_by_frame(clip)
    by_alarm = {frame: c for c in conflicts for frame in c.conflicting_frames}
    rows: list[dict[str, Any]] = []
    seen_nonrefutable: set[int] = set()
    for f in dedupe_forecasts(clip.forecasts):
        if f.frame in amb_set and f.frame not in seen_nonrefutable:
            seen_nonrefutable.add(f.frame)
            rows.append(dict(frame=f.frame, status='ambiguous_false_alarm'))
        elif f.frame in inc_set and f.frame not in seen_nonrefutable:
            seen_nonrefutable.add(f.frame)
            rows.append(dict(frame=f.frame, status='incomplete_false_alarm'))
        elif (f.frame in by_alarm and f.move == by_alarm[f.frame].move
              and (target := unique_targets.get(f.frame)) is not None
              and forecast_identity_key(f) == forecast_identity_key(target)):
            rows.append(dict(
                move=f.move, frame=f.frame, status='conflicting_false_alarm',
                score=f.score, conflicting_contact=by_alarm[f.frame].contact,
            ))
    reported_indices: set[int] = set()
    for c in conflicts:
        for idx in eligibility.group_members(c.strike_index):
            reported_indices.add(idx)
            note = notes[idx]
            rows.append(dict(
                name=note.name, contact=note.contact, outcome=note.outcome, evidence=note.evidence,
                move=c.move, status='conflicting_false_alarm', conflicting_frame=c.forecast_frame,
                error_ms=c.error_ms, predicted_ms=c.predicted_contact_ms, observed_ms=c.observed_contact_ms,
            ))
    for idx, note, _, _ in eligibility.conflicting_duplicate_entries:
        if idx in reported_indices:
            continue
        rows.append(dict(
            name=note.name, contact=note.contact, outcome=note.outcome, evidence=note.evidence,
            status='conflicting_duplicate_contact',
        ))
    return rows
