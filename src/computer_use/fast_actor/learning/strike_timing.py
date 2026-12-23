"""Single-strike contact timing resolution and same-segment prior-loss conflict checks."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from ...realtime.impact import MAX_PREDICTION_ERROR_MS, TimingExperiment
from ...realtime.move_clock import Forecast, Move, Strike
from ...realtime.resource_signal import Loss
from .recording_types import Clip, Sample

LOSS_ALIGN_WINDOW_MS = 120
MIN_PREFIX_LEAD_MS = 80
MAX_PREFIX_LEAD_MS = 2000


@dataclass(frozen=True)
class StrikeContactResolution:
    """Explicit separation of visual contact observation from discrete-loss corroboration or conflict."""

    contact_ms: int
    visual_ms: int
    basis: Literal[
        'visual',
        'discrete_loss',
        'ambiguous_prior_loss',
        'ambiguous_shared_loss',
        'ambiguous_multiple_losses',
    ]
    prior_loss_frame: int | None = None
    prior_loss_ms: int | None = None
    prior_loss_confirmed_ms: int | None = None
    loss_frames: tuple[int, ...] = ()

    @property
    def uncertain(self) -> bool:
        return self.basis not in ('visual', 'discrete_loss')


def _confirm_segments(clip: Clip) -> dict[int, int]:
    return {
        s.loss.frame: s.segment
        for s in clip.samples
        if s.loss is not None
    }


def loss_segment(
    clip: Clip,
    frames: dict[int, Sample],
    loss: Loss,
    confirm_seg: dict[int, int] | None = None,
) -> int | None:
    if loss.frame in frames:
        return frames[loss.frame].segment
    mapping = _confirm_segments(clip) if confirm_seg is None else confirm_seg
    return mapping.get(loss.frame)


def same_segment_discrete_losses(clip: Clip, frames: dict[int, Sample], segment: int) -> list[Loss]:
    """Return discrete losses whose onset (or confirming sample) belongs to `segment`."""
    confirm_seg = _confirm_segments(clip)
    return [
        loss for loss in clip.discrete_losses
        if loss_segment(clip, frames, loss, confirm_seg) == segment
    ]


def distinct_simultaneous_subject(
    clip: Clip,
    frames: dict[int, Sample],
    note: Strike,
    windup: Sample,
    forecast: Forecast,
) -> bool:
    """Return True only when an actual same-segment match/decision frame observes both subjects simultaneously."""
    forecast_subject = forecast.subject if forecast.subject is not None else forecast.aligned_subject
    if forecast_subject is None:
        return False
    windup_tracks = {
        g.number
        for s in clip.samples
        if s.segment == windup.segment and abs(s.ms - windup.ms) <= 60
        for g in s.subjects
        if note.box.contains(g.x, g.y)
    }
    if not windup_tracks or forecast_subject in windup_tracks:
        return False
    evidence_frames = (forecast.peak_frame, forecast.frame)
    for frame_id in dict.fromkeys(fr for fr in evidence_frames if fr is not None):
        sample = frames.get(frame_id)
        if sample is None or sample.segment != windup.segment:
            continue
        tracks = {g.number for g in sample.subjects}
        if forecast_subject in tracks and (windup_tracks & tracks):
            return True
    return False


def resolve_strike_contact(
    clip: Clip,
    frames: dict[int, Sample],
    note: Strike,
    windup: Sample,
    contact: Sample,
    *,
    claimed_loss_frames: frozenset[int] = frozenset(),
    contested_loss_frames: frozenset[int] = frozenset(),
) -> StrikeContactResolution:
    """Resolve strike contact timing without silently ignoring contradictory same-segment losses."""
    if note.outcome != 'hit':
        return StrikeContactResolution(contact_ms=contact.ms, visual_ms=contact.ms, basis='visual')
    seg_losses = same_segment_discrete_losses(clip, frames, contact.segment)
    if not seg_losses:
        return StrikeContactResolution(contact_ms=contact.ms, visual_ms=contact.ms, basis='visual')
    unclaimed = [l for l in seg_losses if l.frame not in claimed_loss_frames]
    if not unclaimed:
        return StrikeContactResolution(contact_ms=contact.ms, visual_ms=contact.ms, basis='visual')

    exact = [
        l for l in unclaimed
        if (l.frame == contact.frame or l.at_ms == contact.ms) and l.frame not in contested_loss_frames
    ]
    if len(exact) == 1:
        loss = exact[0]
        return StrikeContactResolution(
            contact_ms=loss.at_ms,
            visual_ms=contact.ms,
            basis='discrete_loss',
            loss_frames=(loss.frame,),
        )

    matching = [l for l in unclaimed if abs(l.at_ms - contact.ms) <= LOSS_ALIGN_WINDOW_MS]
    if len(matching) == 1:
        loss = matching[0]
        if loss.frame in contested_loss_frames:
            is_prior = windup.ms <= loss.at_ms < contact.ms
            return StrikeContactResolution(
                contact_ms=contact.ms,
                visual_ms=contact.ms,
                basis='ambiguous_shared_loss',
                prior_loss_frame=loss.frame if is_prior else None,
                prior_loss_ms=loss.at_ms if is_prior else None,
                prior_loss_confirmed_ms=loss.confirmed_ms if is_prior else None,
                loss_frames=(loss.frame,),
            )
        if MIN_PREFIX_LEAD_MS <= loss.at_ms - windup.ms <= MAX_PREFIX_LEAD_MS:
            return StrikeContactResolution(
                contact_ms=loss.at_ms,
                visual_ms=contact.ms,
                basis='discrete_loss',
                loss_frames=(loss.frame,),
            )
        if windup.ms <= loss.at_ms < contact.ms:
            return StrikeContactResolution(
                contact_ms=contact.ms,
                visual_ms=contact.ms,
                basis='ambiguous_prior_loss',
                prior_loss_frame=loss.frame,
                prior_loss_ms=loss.at_ms,
                prior_loss_confirmed_ms=loss.confirmed_ms,
                loss_frames=(loss.frame,),
            )
        return StrikeContactResolution(contact_ms=contact.ms, visual_ms=contact.ms, basis='visual')

    if len(matching) > 1:
        prior = [l for l in matching if windup.ms <= l.at_ms < contact.ms]
        latest = max(prior, key=lambda l: l.at_ms) if prior else None
        return StrikeContactResolution(
            contact_ms=contact.ms,
            visual_ms=contact.ms,
            basis='ambiguous_multiple_losses',
            prior_loss_frame=latest.frame if latest else None,
            prior_loss_ms=latest.at_ms if latest else None,
            prior_loss_confirmed_ms=latest.confirmed_ms if latest else None,
            loss_frames=tuple(l.frame for l in matching),
        )

    prior_in_span = [l for l in unclaimed if windup.ms <= l.at_ms < contact.ms]
    if prior_in_span:
        latest = max(prior_in_span, key=lambda l: l.at_ms)
        return StrikeContactResolution(
            contact_ms=contact.ms,
            visual_ms=contact.ms,
            basis='ambiguous_prior_loss',
            prior_loss_frame=latest.frame,
            prior_loss_ms=latest.at_ms,
            prior_loss_confirmed_ms=latest.confirmed_ms,
            loss_frames=tuple(l.frame for l in prior_in_span),
        )
    return StrikeContactResolution(contact_ms=contact.ms, visual_ms=contact.ms, basis='visual')


def resolve_strike_contact_ms(
    clip: Clip,
    frames: dict[int, Sample],
    note: Strike,
    windup: Sample,
    contact: Sample,
) -> int:
    return resolve_strike_contact(clip, frames, note, windup, contact).contact_ms


def conflicting_prior_loss(
    clip: Clip,
    frames: dict[int, Sample],
    forecast: Forecast,
    note: Strike,
    at: int,
    windup: Sample,
    press: int,
    *,
    claimed_loss_frames: frozenset[int] = frozenset(),
) -> Loss | None:
    """Return a contradictory same-segment discrete loss preceding `press`, or None."""
    seg = getattr(windup, 'segment', None)
    if seg is None and forecast.frame in frames:
        seg = frames[forecast.frame].segment
    if seg is None:
        return None
    seg_losses = same_segment_discrete_losses(clip, frames, seg)
    if not seg_losses:
        return None
    unclaimed = [l for l in seg_losses if l.frame not in claimed_loss_frames]
    if not unclaimed:
        return None
    if note.outcome == 'hit':
        if any(l.at_ms >= press and abs(l.at_ms - at) <= LOSS_ALIGN_WINDOW_MS for l in unclaimed):
            return None
        floor_ms = min(windup.ms, forecast.ms)
        prior = [l for l in unclaimed if floor_ms <= l.at_ms <= press and l.at_ms < at]
        return max(prior, key=lambda l: l.at_ms) if prior else None

    prior = [
        l for l in unclaimed
        if forecast.ms < l.at_ms <= press and l.at_ms < at
        and abs(l.at_ms - forecast.contact_ms) <= MAX_PREDICTION_ERROR_MS
        and at - l.at_ms <= MAX_PREDICTION_ERROR_MS
    ]
    return max(prior, key=lambda l: l.at_ms) if prior else None


def forecast_prior_loss_resolution(
    clip: Clip,
    frames: dict[int, Sample],
    forecast: Forecast,
    note: Strike,
    resolution: StrikeContactResolution,
    *,
    claimed_loss_frames: frozenset[int] = frozenset(),
) -> StrikeContactResolution | None:
    """Return an ambiguous resolution if an unclaimed loss sits between an earlier `forecast.ms` and an uncorroborated hit."""
    if note.outcome != 'hit' or resolution.basis == 'discrete_loss':
        return None
    forecast_sample = frames.get(forecast.frame)
    if forecast_sample is None:
        return None
    seg_losses = same_segment_discrete_losses(clip, frames, forecast_sample.segment)
    prior = [
        l for l in seg_losses
        if l.frame not in claimed_loss_frames
        and forecast.ms <= l.at_ms < resolution.contact_ms
        and abs(l.at_ms - forecast.contact_ms) <= MAX_PREDICTION_ERROR_MS
    ]
    if not prior:
        return None
    latest = max(prior, key=lambda l: l.at_ms)
    return StrikeContactResolution(
        contact_ms=resolution.contact_ms,
        visual_ms=resolution.visual_ms,
        basis='ambiguous_prior_loss',
        prior_loss_frame=latest.frame,
        prior_loss_ms=latest.at_ms,
        prior_loss_confirmed_ms=latest.confirmed_ms,
        loss_frames=tuple(l.frame for l in prior),
    )


def timed_guard_trial_press_ms(clip: Clip, forecast: Forecast, move: Move | None) -> tuple[bool, int | None]:
    """Read-only lookup of whether `forecast` dispatched a timed_guard trial and its chord completion ms."""
    move_num = move.number if move is not None else None
    event = next(
        (
            e for e in clip.trials
            if e.get('reason') == 'timed_guard'
            and e['frame'] == forecast.frame
            and (
                (move_num is not None and e.get('move') == move_num)
                or (forecast.impact_key and e.get('impact_key') == forecast.impact_key)
            )
        ),
        None,
    )
    if event is None:
        return False, None
    if not event['presses'] or event.get('yielded') or event['state'] not in ('finished', 'interrupted'):
        return True, None
    control, companion = event['control'], event.get('companion')
    expected = {control, companion} if companion else {control}
    presses = [
        e for e in clip.inputs
        if e.prediction_frame == forecast.frame
        and e.down and not e.transferred and e.key in expected and e.policy == event['policy']
    ]
    if len(presses) != len(expected) or {e.key for e in presses} != expected:
        return True, None
    return True, max(e.ms for e in presses)


def ambiguous_contact_row(
    clip: Clip,
    resolution: StrikeContactResolution,
    move: Move | None,
    forecast: Forecast | None,
) -> dict[str, Any]:
    """Format explicit observational + uncertainty metadata without mutating Move memory."""
    info: dict[str, Any] = dict(
        status=resolution.basis,
        contact_basis=resolution.basis,
        visual_contact_ms=resolution.visual_ms,
    )
    if resolution.prior_loss_frame is not None:
        info.update(
            prior_loss_frame=resolution.prior_loss_frame,
            prior_loss_ms=resolution.prior_loss_ms,
            prior_loss_confirmed_ms=resolution.prior_loss_confirmed_ms,
        )
    if resolution.loss_frames:
        info['loss_frames'] = list(resolution.loss_frames)
    if move is not None:
        info['move'] = move.number
    if forecast is not None:
        info.update(
            forecast_frame=forecast.frame,
            predicted_ms=forecast.contact_ms,
            observed_ms=resolution.visual_ms,
            error_ms=resolution.visual_ms - forecast.contact_ms,
            calibration_skipped=resolution.basis,
        )
        has_trial, press_ms = timed_guard_trial_press_ms(clip, forecast, move)
        if not has_trial:
            info['timing_result'] = 'observation_only'
        elif press_ms is not None:
            info['trial_press_ms'] = press_ms
            if resolution.prior_loss_ms is not None and press_ms >= resolution.prior_loss_ms:
                info['press_after_prior_loss_ms'] = press_ms - resolution.prior_loss_ms
                info['timing_result'] = 'conflicting_prior_loss'
            else:
                info['timing_result'] = resolution.basis
        else:
            info['timing_result'] = resolution.basis
    return info


def link_timing(
    clip: Clip,
    contact: Sample,
    move: Move,
    row: dict[str, Any],
    resolution: StrikeContactResolution,
) -> None:
    """Resolve a damage worker's anonymous proposal only with a clear, owned discrete-loss label."""
    if resolution.uncertain or resolution.basis != 'discrete_loss' or len(resolution.loss_frames) != 1:
        row['timing_link'] = 'missing_or_ambiguous_impact'
        return
    frames = {s.frame: s for s in clip.samples}
    losses = {loss.frame for loss in clip.discrete_losses}
    owned_loss = resolution.loss_frames[0]
    candidates = [
        s for s in clip.studies
        if s.timing and s.frame == owned_loss and s.frame in losses
        and s.frame in frames and frames[s.frame].segment == contact.segment
        and abs(s.at_ms - contact.ms) <= 65
    ]
    if len(candidates) != 1:
        row['timing_link'] = 'missing_or_ambiguous_impact'
        return
    timing = candidates[0].timing
    observed = timing.evidence
    row.update(impact_key=observed.key, timing_link=timing.next_test)
    if (timing.target_lead_ms is None or not observed.response or observed.overlap
            or observed.missing_companion or any(t.key == observed.key for t in move.timing_experiments)):
        return
    move.timing_experiments.append(TimingExperiment(
        key=observed.key, response=observed.response,
        lead_ms=timing.target_lead_ms, finding=timing.finding, next_test=timing.next_test,
    ))
    row['proposed_lead_ms'] = timing.target_lead_ms
