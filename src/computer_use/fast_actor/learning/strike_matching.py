"""Order-independent strike eligibility, duplicate grouping, discrete-loss matching, and forecast assignment."""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from ...realtime.move_clock import Forecast, Move, Strike
from .recording_types import Clip, Sample
from .strike_timing import (
    LOSS_ALIGN_WINDOW_MS,
    MAX_PREFIX_LEAD_MS,
    MIN_PREFIX_LEAD_MS,
    StrikeContactResolution,
    resolve_strike_contact,
    same_segment_discrete_losses,
)

StrikeEntry = tuple[int, Strike, Sample, Sample]
DisputedOutcomeGroup = tuple[int, Strike, Sample, Sample, tuple[int, ...]]
ForecastScore = tuple[int, int]
ForecastKey = tuple[
    int | None,
    int,
    int,
    int,
    float,
    float,
    bool,
    str,
    int,
    int | None,
    bool,
    tuple[int, ...] | None,
    int | None,
    tuple[int, ...] | None,
    str | None,
    int | None,
    float | None,
]
ForecastPair = tuple[ForecastScore, int, Forecast]


@dataclass(frozen=True)
class StrikeEligibility:
    """Order-independent strike validity, duplicate grouping, and same-contact conflict partition."""

    eligible: tuple[StrikeEntry, ...]
    rejected: dict[int, str]
    duplicate_groups: dict[int, tuple[int, ...]]
    conflicting_duplicate_entries: tuple[StrikeEntry, ...] = ()
    conflicting_alarm_entries: tuple[StrikeEntry, ...] = ()
    outcome_disputed_groups: tuple[DisputedOutcomeGroup, ...] = ()

    def group_members(self, rep_index: int) -> tuple[int, ...]:
        if rep_index in self.duplicate_groups:
            return self.duplicate_groups[rep_index]
        for rep_idx, _, _, _, group in self.outcome_disputed_groups:
            if rep_idx == rep_index:
                return group
        return (rep_index,)


def _strike_signature(note: Strike) -> tuple[int | None, int, str, int, int, int, int]:
    box = note.box
    return (note.move, note.windup, note.outcome, box.left, box.top, box.right, box.bottom)


def _occurrence_signature(note: Strike) -> tuple[int | None, int, int, int, int, int]:
    box = note.box
    return (note.move, note.windup, box.left, box.top, box.right, box.bottom)


def classify_strike_entries(
    frames: Mapping[int, Sample],
    notes: Sequence[Strike],
    *,
    known_moves: Mapping[int, Move] | None = None,
    excluded_strikes: frozenset[int] = frozenset(),
) -> StrikeEligibility:
    """Reject invalid entries first, group same-contact entries, then apply conflict exclusions across whole groups."""
    rejected: dict[int, str] = {}
    by_contact: dict[int, list[StrikeEntry]] = {}
    for idx, note in enumerate(notes):
        a, b = frames.get(note.windup), frames.get(note.contact)
        if not note.clear or not a or not b or a.segment != b.segment or a.ms >= b.ms:
            rejected[idx] = 'uncertain_or_outside_clip'
            continue
        if known_moves is not None and note.move is not None and note.move not in known_moves:
            rejected[idx] = 'unknown_identity'
            continue
        by_contact.setdefault(b.frame, []).append((idx, note, a, b))

    eligible: list[StrikeEntry] = []
    duplicate_groups: dict[int, tuple[int, ...]] = {}
    conflicting_dups: list[StrikeEntry] = []
    conflicting_alarms: list[StrikeEntry] = []
    outcome_disputed: list[DisputedOutcomeGroup] = []
    for entries in by_contact.values():
        if len(entries) == 1:
            item = entries[0]
            group = (item[0],)
            if item[0] in excluded_strikes:
                rejected[item[0]] = 'conflicting_false_alarm'
                conflicting_alarms.append(item)
            else:
                eligible.append(item)
                duplicate_groups[item[0]] = group
            continue
        sigs = {_strike_signature(note) for _, note, _, _ in entries}
        group = tuple(item[0] for item in entries)
        if len(sigs) == 1:
            if any(idx in excluded_strikes for idx in group):
                for idx in group:
                    rejected[idx] = 'conflicting_false_alarm'
                conflicting_alarms.append(entries[0])
            else:
                eligible.append(entries[0])
                duplicate_groups[entries[0][0]] = group
                for dup_idx in group[1:]:
                    rejected[dup_idx] = 'duplicate_contact'
        else:
            occ_sigs = {_occurrence_signature(note) for _, note, _, _ in entries}
            is_outcome_disputed = len(occ_sigs) == 1 and entries[0][1].move is not None
            if is_outcome_disputed:
                rep_idx, rep_note, a, b = entries[0]
                outcome_disputed.append((rep_idx, rep_note, a, b, group))
            alarm_hit = is_outcome_disputed and any(idx in excluded_strikes for idx in group)
            for item in entries:
                rejected[item[0]] = 'conflicting_false_alarm' if alarm_hit else 'conflicting_duplicate_contact'
                conflicting_dups.append(item)
            if alarm_hit:
                conflicting_alarms.append(entries[0])
    return StrikeEligibility(
        eligible=tuple(eligible),
        rejected=rejected,
        duplicate_groups=duplicate_groups,
        conflicting_duplicate_entries=tuple(conflicting_dups),
        conflicting_alarm_entries=tuple(conflicting_alarms),
        outcome_disputed_groups=tuple(outcome_disputed),
    )


def forecast_identity_key(f: Forecast) -> ForecastKey:
    """Hashable canonical key for a Forecast, normalizing list-typed tuple fields from serialized clips."""
    return (
        f.move,
        f.frame,
        f.ms,
        f.contact_ms,
        f.score,
        f.tempo,
        f.validated,
        f.source,
        f.correction_ms,
        f.subject,
        f.mirrored,
        tuple(f.scales) if f.scales is not None else None,
        f.peak_frame,
        tuple(f.region) if f.region is not None else None,
        f.impact_key,
        f.aligned_subject,
        f.motion_support,
    )


def dedupe_forecasts(forecasts: Iterable[Forecast]) -> list[Forecast]:
    """Return forecasts deduplicated by canonical value equality while preserving first-seen order."""
    seen: set[ForecastKey] = set()
    unique: list[Forecast] = []
    for f in forecasts:
        fk = forecast_identity_key(f)
        if fk not in seen:
            seen.add(fk)
            unique.append(f)
    return unique


@dataclass(frozen=True)
class ForecastCompetition:
    """Explicit result of order-independent forecast competition: clean owners, blocked forecasts, and unique blocker wins."""

    strike_forecasts: dict[int, Forecast]
    forecast_owners: dict[ForecastKey, int]
    blocked_forecasts: frozenset[ForecastKey]
    blocker_wins: dict[int, tuple[ForecastKey, ...]]


def compete_unique_best(
    pairs: Sequence[ForecastPair],
    *,
    blocker_strikes: frozenset[int] = frozenset(),
) -> ForecastCompetition:
    """Run order-independent greedy competition by strictly smallest `(contact_err, windup_err)`.

    Disputed entries in `blocker_strikes` are non-consumable constraints: blocking one forecast
    never consumes a disputed strike's stronger-or-tied constraint on any other forecast.
    `blocker_wins` records ONLY forecasts where a specific blocker was the strictly unique tier
    winner (no multi-strike or multi-forecast tie).
    """
    remaining: list[tuple[ForecastScore, int, Forecast, ForecastKey]] = [
        (score, idx, f, forecast_identity_key(f)) for score, idx, f in pairs
    ]
    strike_forecasts: dict[int, Forecast] = {}
    forecast_owners: dict[ForecastKey, int] = {}
    blocked_forecasts: set[ForecastKey] = set()
    blocker_wins: dict[int, list[ForecastKey]] = {}
    while remaining:
        best_score = min(item[0] for item in remaining)
        tier = [item for item in remaining if item[0] == best_score]
        strikes_by_fk: dict[ForecastKey, set[int]] = {}
        forecasts_by_s: dict[int, set[ForecastKey]] = {}
        for _, idx, _, fk in tier:
            strikes_by_fk.setdefault(fk, set()).add(idx)
            forecasts_by_s.setdefault(idx, set()).add(fk)
        assigned_s: set[int] = set()
        assigned_fk: set[ForecastKey] = set()
        for fk, s_set in strikes_by_fk.items():
            if len(s_set) > 1:
                blocked_forecasts.add(fk)
        for idx, fk_set in forecasts_by_s.items():
            if len(fk_set) > 1:
                blocked_forecasts.update(fk_set)
        for _, idx, f, fk in tier:
            if fk in blocked_forecasts:
                continue
            if idx in blocker_strikes:
                blocked_forecasts.add(fk)
                assigned_fk.add(fk)
                blocker_wins.setdefault(idx, []).append(fk)
                continue
            if len(forecasts_by_s[idx]) > 1 or idx in assigned_s or fk in assigned_fk:
                continue
            strike_forecasts[idx] = f
            forecast_owners[fk] = idx
            assigned_s.add(idx)
            assigned_fk.add(fk)
        drop_s = assigned_s | {
            idx for idx, fk_set in forecasts_by_s.items()
            if len(fk_set) > 1 and idx not in blocker_strikes
        }
        drop_fk = assigned_fk | blocked_forecasts
        remaining = [item for item in remaining if item[1] not in drop_s and item[3] not in drop_fk]
    return ForecastCompetition(
        strike_forecasts=strike_forecasts,
        forecast_owners=forecast_owners,
        blocked_forecasts=frozenset(blocked_forecasts),
        blocker_wins={idx: tuple(fks) for idx, fks in blocker_wins.items()},
    )


def assign_unique_best(
    pairs: Sequence[ForecastPair],
    *,
    blocker_strikes: frozenset[int] = frozenset(),
) -> tuple[dict[int, Forecast], dict[ForecastKey, int], frozenset[ForecastKey]]:
    """Order-independent greedy assignment by strictly smallest `(contact_err, windup_err)`."""
    comp = compete_unique_best(pairs, blocker_strikes=blocker_strikes)
    return comp.strike_forecasts, comp.forecast_owners, comp.blocked_forecasts


def resolve_batch_contacts(
    clip: Clip,
    frames: dict[int, Sample],
    eligible: Sequence[StrikeEntry],
    *,
    conflicting_duplicate_entries: Sequence[StrikeEntry] = (),
    conflicting_alarm_entries: Sequence[StrikeEntry] = (),
) -> tuple[dict[int, StrikeContactResolution], dict[int, int], dict[int, int], frozenset[int]]:
    """Order-independent discrete-loss ownership and contact resolution across eligible strikes."""
    hits_by_seg: dict[int, list[StrikeEntry]] = {}
    disputed_exact: dict[int, tuple[set[int], set[int]]] = {}
    for item in eligible:
        _, note, _, b = item
        if note.outcome == 'hit':
            hits_by_seg.setdefault(b.segment, []).append(item)
        else:
            f_set, ms_set = disputed_exact.setdefault(b.segment, (set(), set()))
            f_set.add(b.frame)
            ms_set.add(b.ms)
    for _, _, _, b in (*conflicting_duplicate_entries, *conflicting_alarm_entries):
        f_set, ms_set = disputed_exact.setdefault(b.segment, (set(), set()))
        f_set.add(b.frame)
        ms_set.add(b.ms)

    claimed: dict[int, int] = {}
    exact_claimed: dict[int, int] = {}
    contested: set[int] = set()
    for seg, hit_items in hits_by_seg.items():
        seg_losses = same_segment_discrete_losses(clip, frames, seg)
        if not seg_losses:
            continue
        taken_losses: set[int] = set()
        # Pass 1: exact frame/timestamp matches take precedence and are order-independent.
        for loss in seg_losses:
            exact_hits = [idx for idx, _, _, b in hit_items if loss.frame == b.frame or loss.at_ms == b.ms]
            if len(exact_hits) == 1 and exact_hits[0] not in claimed:
                claimed[exact_hits[0]] = loss.frame
                exact_claimed[exact_hits[0]] = loss.frame
                taken_losses.add(loss.frame)
        # Pass 2: symmetric non-exact matching; contested, non-hit-exact, or duplicate-conflicted losses stay contested.
        rem_hits = [item for item in hit_items if item[0] not in claimed]
        rem_losses = [l for l in seg_losses if l.frame not in taken_losses]
        disp_frames, disp_ms = disputed_exact.get(seg, (set(), set()))
        contenders_by_loss: dict[int, set[int]] = {l.frame: set() for l in rem_losses}
        valid_by_loss: dict[int, list[int]] = {l.frame: [] for l in rem_losses}
        valid_by_strike: dict[int, list[int]] = {item[0]: [] for item in rem_hits}
        for loss in rem_losses:
            if loss.frame in disp_frames or loss.at_ms in disp_ms:
                contested.add(loss.frame)
                continue
            for idx, _, a, b in rem_hits:
                if abs(loss.at_ms - b.ms) > LOSS_ALIGN_WINDOW_MS:
                    continue
                if MIN_PREFIX_LEAD_MS <= loss.at_ms - a.ms <= MAX_PREFIX_LEAD_MS:
                    contenders_by_loss[loss.frame].add(idx)
                    valid_by_loss[loss.frame].append(idx)
                    valid_by_strike[idx].append(loss.frame)
                elif a.ms <= loss.at_ms < b.ms:
                    contenders_by_loss[loss.frame].add(idx)
        for loss in rem_losses:
            if loss.frame in contested:
                continue
            contenders = contenders_by_loss[loss.frame]
            if len(contenders) > 1:
                contested.add(loss.frame)
            elif len(contenders) == 1 and len(valid_by_loss[loss.frame]) == 1:
                idx = valid_by_loss[loss.frame][0]
                if len(valid_by_strike[idx]) == 1:
                    claimed[idx] = loss.frame

    contested_frozen = frozenset(contested)
    resolutions = {
        idx: resolve_strike_contact(
            clip, frames, note, a, b,
            claimed_loss_frames=frozenset(lf for o_idx, lf in claimed.items() if o_idx != idx),
            contested_loss_frames=contested_frozen,
        )
        for idx, note, a, b in eligible
    }
    return resolutions, claimed, exact_claimed, contested_frozen
