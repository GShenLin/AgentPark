"""Unified order-independent batch attribution for reviewed strikes, discrete losses, and forecasts."""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ...realtime.impact import MAX_PREDICTION_ERROR_MS
from ...realtime.move_clock import Forecast, Move, Strike
from .recording_types import Clip, Sample
from .strike_conflicts import (
    StrikeAlarmConflict,
    classify_forecast_alarms,
    conflict_rows,
    has_actionable_alarm,
    source_digest,
    strike_false_alarm_conflicts,
)
from .strike_matching import (
    ForecastKey,
    ForecastPair,
    StrikeEligibility,
    StrikeEntry,
    assign_unique_best,
    classify_strike_entries,
    dedupe_forecasts,
    forecast_identity_key,
    resolve_batch_contacts,
)
from .strike_timing import (
    StrikeContactResolution,
    ambiguous_contact_row,
    distinct_simultaneous_subject,
    forecast_prior_loss_resolution,
)


@dataclass(frozen=True)
class StrikeBatchAttribution:
    """Unified, order-independent eligibility, contact resolutions, loss ownership, and forecast assignments."""

    resolutions: dict[int, StrikeContactResolution]
    rejected: dict[int, str]
    claimed_losses: dict[int, int]
    exact_claimed_losses: dict[int, int]
    contested_losses: frozenset[int]
    strike_forecasts: dict[int, Forecast]
    forecast_owners: dict[int, int]
    contested_forecasts: frozenset[int]
    forecast_item_owners: dict[ForecastKey, int]
    contested_forecast_items: frozenset[ForecastKey]

    def claimed_by_others(self, strike_index: int) -> frozenset[int]:
        return frozenset(lf for idx, lf in self.claimed_losses.items() if idx != strike_index)

    def exact_claimed_by_others(self, strike_index: int) -> frozenset[int]:
        return frozenset(lf for idx, lf in self.exact_claimed_losses.items() if idx != strike_index)


def attribute_strike_batch(
    clip: Clip,
    frames: dict[int, Sample],
    notes: Sequence[Strike],
    *,
    known_moves: Mapping[int, Move] | None = None,
    excluded_strikes: frozenset[int] = frozenset(),
    excluded_forecasts: frozenset[int] = frozenset(),
    same_clip_moves: frozenset[int] = frozenset(),
) -> StrikeBatchAttribution:
    """Compute order-independent eligibility, loss ownership, contact resolutions, and forecast assignments."""
    eligibility = classify_strike_entries(
        frames, notes, known_moves=known_moves, excluded_strikes=excluded_strikes,
    )
    eligible = eligibility.eligible
    resolutions, claimed, exact_claimed, contested_frozen = resolve_batch_contacts(
        clip,
        frames,
        eligible,
        conflicting_duplicate_entries=eligibility.conflicting_duplicate_entries,
        conflicting_alarm_entries=eligibility.conflicting_alarm_entries,
    )
    unique_forecasts = dedupe_forecasts(clip.forecasts)
    key_to_frame = {forecast_identity_key(f): f.frame for f in unique_forecasts}

    # Deduplicate disputed named occurrences into non-consumable negative blocker indices so stronger
    # or tied disputed evidence constrains EVERY named and anonymous-impact forecast independently.
    blocker_entries: list[StrikeEntry] = []
    seen_blockers: set[tuple[int, int, int, int, int, int, int]] = set()
    for _, note, a, b in (*eligibility.conflicting_duplicate_entries, *eligibility.conflicting_alarm_entries):
        if note.move is None:
            continue
        box = note.box
        sig = (b.frame, note.move, note.windup, box.left, box.top, box.right, box.bottom)
        if sig in seen_blockers:
            continue
        seen_blockers.add(sig)
        blocker_entries.append((-(len(blocker_entries) + 1), note, a, b))
    blocker_ids = frozenset(b_idx for b_idx, _, _, _ in blocker_entries)

    named_pairs: list[ForecastPair] = []
    for idx, note, a, b in eligible:
        if note.move is None:
            continue
        contact_ms = resolutions[idx].contact_ms
        for f in unique_forecasts:
            if (f.move == note.move and f.frame not in excluded_forecasts
                    and f.frame in frames and frames[f.frame].segment == b.segment
                    and a.ms - 300 <= f.ms < contact_ms
                    and not distinct_simultaneous_subject(clip, frames, note, a, f)):
                named_pairs.append(((abs(f.contact_ms - contact_ms), abs(f.ms - a.ms)), idx, f))
    for b_idx, note, a, b in blocker_entries:
        for f in unique_forecasts:
            if (f.move == note.move and f.frame not in excluded_forecasts
                    and f.frame in frames and frames[f.frame].segment == b.segment
                    and a.ms - 300 <= f.ms < b.ms and abs(b.ms - f.contact_ms) <= MAX_PREDICTION_ERROR_MS
                    and not distinct_simultaneous_subject(clip, frames, note, a, f)):
                named_pairs.append(((abs(f.contact_ms - b.ms), abs(f.ms - a.ms)), b_idx, f))
    strike_forecasts, item_owners, blocked_named = assign_unique_best(named_pairs, blocker_strikes=blocker_ids)

    imp_pairs: list[ForecastPair] = []
    for idx, note, a, b in eligible:
        if note.move is None or idx in strike_forecasts or note.move in same_clip_moves:
            continue
        contact_ms = resolutions[idx].contact_ms
        for f in unique_forecasts:
            fk = forecast_identity_key(f)
            if (f.impact_key and f.frame not in excluded_forecasts and fk not in item_owners
                    and f.frame in frames and frames[f.frame].segment == b.segment
                    and a.ms - 300 <= f.ms < contact_ms
                    and abs(contact_ms - f.contact_ms) <= MAX_PREDICTION_ERROR_MS
                    and not distinct_simultaneous_subject(clip, frames, note, a, f)):
                imp_pairs.append(((abs(f.contact_ms - contact_ms), abs(f.ms - a.ms)), idx, f))
    for b_idx, note, a, b in blocker_entries:
        if note.move in same_clip_moves:
            continue
        for f in unique_forecasts:
            fk = forecast_identity_key(f)
            if (f.impact_key and f.frame not in excluded_forecasts and fk not in item_owners
                    and f.frame in frames and frames[f.frame].segment == b.segment
                    and a.ms - 300 <= f.ms < b.ms and abs(b.ms - f.contact_ms) <= MAX_PREDICTION_ERROR_MS
                    and not distinct_simultaneous_subject(clip, frames, note, a, f)):
                imp_pairs.append(((abs(f.contact_ms - b.ms), abs(f.ms - a.ms)), b_idx, f))
    imp_sf, imp_item_owners, blocked_imp = assign_unique_best(imp_pairs, blocker_strikes=blocker_ids)
    strike_forecasts.update(imp_sf)
    item_owners.update(imp_item_owners)

    contested_items = blocked_named | blocked_imp
    owners_by_frame: dict[int, list[int]] = {}
    for fk, idx in item_owners.items():
        owners_by_frame.setdefault(key_to_frame[fk], []).append(idx)
    forecast_owners = {fr: idxs[0] for fr, idxs in owners_by_frame.items() if len(idxs) == 1}

    return StrikeBatchAttribution(
        resolutions=resolutions,
        rejected=eligibility.rejected,
        claimed_losses=claimed,
        exact_claimed_losses=exact_claimed,
        contested_losses=contested_frozen,
        strike_forecasts=strike_forecasts,
        forecast_owners=forecast_owners,
        contested_forecasts=frozenset(key_to_frame[fk] for fk in contested_items),
        forecast_item_owners=item_owners,
        contested_forecast_items=contested_items,
    )


def quarantined_strike_resolutions(
    clip: Clip,
    frames: dict[int, Sample],
    notes: Sequence[Strike],
    batch: StrikeBatchAttribution,
    existing: Mapping[int, Move],
    same_clip_moves: frozenset[int],
    digest: str,
) -> dict[int, StrikeContactResolution]:
    """Return non-rejected strikes quarantined by uncertain or forecast-conflicting loss timing."""
    quarantined: dict[int, StrikeContactResolution] = {}
    for idx, resolution in batch.resolutions.items():
        if resolution.uncertain:
            quarantined[idx] = resolution
            continue
        note = notes[idx]
        move = existing.get(note.move) if note.move is not None else None
        f = batch.strike_forecasts.get(idx)
        if move is None or f is None or f.impact_key:
            continue
        if move.number in same_clip_moves or (digest and source_digest(f.source) == digest):
            continue
        prior_res = forecast_prior_loss_resolution(
            clip, frames, f, note, resolution, claimed_loss_frames=batch.claimed_by_others(idx),
        )
        if prior_res is not None:
            quarantined[idx] = prior_res
    return quarantined


@dataclass(frozen=True)
class AdvanceBatchPlan:
    """Pure read-only attribution, conflict, quarantine, and admission plan prior to any MotorMemory write."""

    frames: dict[int, Sample]
    alarm_frames: frozenset[int]
    unique_alarm_targets: dict[int, Forecast]
    ambiguous_alarm_frames: frozenset[int]
    incomplete_alarm_frames: frozenset[int]
    eligibility: StrikeEligibility
    conflicts: tuple[StrikeAlarmConflict, ...]
    conflicted_alarms: frozenset[int]
    conflict_by_strike: dict[int, StrikeAlarmConflict]
    conflict_by_alarm: dict[int, StrikeAlarmConflict]
    same_clip_moves: frozenset[int]
    matched_alarm_frames: frozenset[int]
    batch: StrikeBatchAttribution
    quarantined: dict[int, StrikeContactResolution]
    cited_ambiguous_alarms: frozenset[int]
    cited_incomplete_alarms: frozenset[int]
    admitted: bool


def plan_advance_batch(
    clip: Clip,
    notes: Sequence[Strike],
    existing: Mapping[int, Move],
    refuted_impacts: Sequence[str],
    digest: str,
    false_alarms: Iterable[int],
) -> AdvanceBatchPlan:
    """Compute unified attribution, timing quarantine, and admission eligibility without mutating memory."""
    alarm_frames = frozenset(false_alarms)
    frames = {s.frame: s for s in clip.samples}
    alarm_targets = classify_forecast_alarms(clip)
    unique_alarm_targets = alarm_targets.unique
    ambiguous_alarm_frames = alarm_targets.ambiguous
    incomplete_alarm_frames = alarm_targets.incomplete
    eligibility = classify_strike_entries(frames, notes, known_moves=existing)
    conflicts = tuple(
        strike_false_alarm_conflicts(
            clip, notes, alarm_frames, known_moves=existing, digest=digest, eligibility=eligibility,
        )
    )
    conflicted_strikes = {
        idx for c in conflicts for idx in eligibility.group_members(c.strike_index)
    }
    conflicted_alarms = frozenset(frame for c in conflicts for frame in c.conflicting_frames)
    conflict_by_strike = {
        idx: c for c in conflicts for idx in eligibility.group_members(c.strike_index)
    }
    conflict_by_alarm = {frame: c for c in conflicts for frame in c.conflicting_frames}
    cited_ambiguous_alarms = alarm_frames & ambiguous_alarm_frames
    cited_incomplete_alarms = alarm_frames & incomplete_alarm_frames
    same_clip_moves = frozenset(
        move_id
        for move_id, m in existing.items()
        if digest and any(source_digest(item.source) == digest for item in (*m.prefixes, *m.views))
    )
    matched_alarm_frames = frozenset(
        frame_id
        for frame_id, target in unique_alarm_targets.items()
        if frame_id in alarm_frames and (target.impact_key or target.move in existing)
    )
    batch = attribute_strike_batch(
        clip,
        frames,
        notes,
        known_moves=existing,
        excluded_strikes=frozenset(conflicted_strikes),
        excluded_forecasts=matched_alarm_frames,
        same_clip_moves=same_clip_moves,
    )
    quarantined = quarantined_strike_resolutions(
        clip, frames, notes, batch, existing, same_clip_moves, digest,
    )
    admitted = True
    if (conflicts or eligibility.conflicting_duplicate_entries
            or cited_ambiguous_alarms or cited_incomplete_alarms):
        has_learnable_strike = any(idx not in quarantined for idx in batch.resolutions)
        admitted = has_learnable_strike or has_actionable_alarm(
            set(alarm_frames), unique_alarm_targets, set(conflicted_alarms),
            existing, refuted_impacts, digest,
        )
    return AdvanceBatchPlan(
        frames=frames,
        alarm_frames=alarm_frames,
        unique_alarm_targets=unique_alarm_targets,
        ambiguous_alarm_frames=ambiguous_alarm_frames,
        incomplete_alarm_frames=incomplete_alarm_frames,
        eligibility=eligibility,
        conflicts=conflicts,
        conflicted_alarms=conflicted_alarms,
        conflict_by_strike=conflict_by_strike,
        conflict_by_alarm=conflict_by_alarm,
        same_clip_moves=same_clip_moves,
        matched_alarm_frames=matched_alarm_frames,
        batch=batch,
        quarantined=quarantined,
        cited_ambiguous_alarms=cited_ambiguous_alarms,
        cited_incomplete_alarms=cited_incomplete_alarms,
        admitted=admitted,
    )


def rejected_batch_rows(
    clip: Clip,
    notes: Sequence[Strike],
    plan: AdvanceBatchPlan,
    existing: Mapping[int, Move],
) -> list[dict[str, Any]]:
    """Format full read-only diagnostics for an un-admitted batch without mutating memory."""
    rows = conflict_rows(
        clip,
        notes,
        plan.conflicts,
        plan.eligibility,
        ambiguous_alarms=plan.cited_ambiguous_alarms,
        incomplete_alarms=plan.cited_incomplete_alarms,
    )
    for idx, note in enumerate(notes):
        q_res = plan.quarantined.get(idx)
        if q_res is None:
            continue
        move = existing.get(note.move) if note.move is not None else None
        row: dict[str, Any] = dict(name=note.name, contact=note.contact, outcome=note.outcome, evidence=note.evidence)
        row.update(ambiguous_contact_row(clip, q_res, move, plan.batch.strike_forecasts.get(idx)))
        rows.append(row)
    return rows


__all__ = [
    'AdvanceBatchPlan',
    'StrikeAlarmConflict',
    'StrikeBatchAttribution',
    'StrikeEligibility',
    'assign_unique_best',
    'attribute_strike_batch',
    'classify_strike_entries',
    'plan_advance_batch',
    'quarantined_strike_resolutions',
    'rejected_batch_rows',
    'resolve_batch_contacts',
    'source_digest',
    'strike_false_alarm_conflicts',
]
