"""Tiered budget-aware frame selection for episode and incident reviews."""
from __future__ import annotations

from collections.abc import Callable

from ...realtime.horizon_contracts import trial_primary_pressed
from .guard_evidence import GuardEvidenceIndex
from .recording_types import Clip, Sample


_POST_LOSS_TRANSITION_SLOTS = 3


def _post_loss_transition_frames(frames: tuple[Sample, ...], last_loss, *, count: int) -> list[Sample]:
    """Pick up to `count` real interior samples spaced in time between last loss and clip end.

    Depends strictly on actual interior samples and positive span (`end_ms > start_ms`) with
    no hard duration cutoff, returning midpoint first so the strongest process anchor survives
    tight retry budgets without fabricating frames or forcing a fixed sample count.
    """
    if count <= 0 or not frames:
        return []
    start_ms = last_loss.at_ms
    end_ms = frames[-1].ms
    span_ms = end_ms - start_ms
    if span_ms <= 0:
        return []
    first_frame, last_frame = frames[0].frame, frames[-1].frame
    tail_pool = [
        s for s in frames
        if start_ms < s.ms < end_ms and s.frame != first_frame and s.frame != last_frame
    ]
    if not tail_pool:
        return []
    raw = [k / (count + 1) for k in range(1, count + 1)]
    fractions = tuple(sorted(raw, key=lambda frac: (abs(frac - 0.5), frac)))
    picked: list[Sample] = []
    seen: set[int] = set()
    for frac in fractions:
        target_ms = start_ms + round(span_ms * frac)
        sample = min(tail_pool, key=lambda s: (abs(s.ms - target_ms), s.frame))
        if sample.frame not in seen:
            seen.add(sample.frame)
            picked.append(sample)
    return picked


def _spread_pick(items: list[Sample], slots: int) -> list[Sample]:
    """Select up to `slots` samples evenly across chronological `items` without duplicates."""
    if slots <= 0 or not items:
        return []
    if len(items) <= slots:
        return list(items)
    if slots == 1:
        return [items[len(items) // 2]]
    step = (len(items) - 1) / (slots - 1)
    picked: list[Sample] = []
    seen: set[int] = set()
    for i in range(slots):
        idx = round(i * step)
        if idx not in seen:
            seen.add(idx)
            picked.append(items[idx])
    return picked


def _select_discrete_losses(losses: list, by_frame: dict[int, Sample],
                            already: set[int], slots: int) -> list[int]:
    """Choose discrete loss onset frames preserving early, late, peak-amount, and temporal spread."""
    if slots <= 0:
        return []
    unpicked = []
    seen_frames: set[int] = set()
    for loss in losses:
        fid = loss.frame
        if fid in by_frame and fid not in already and fid not in seen_frames:
            seen_frames.add(fid)
            unpicked.append(loss)
    if len(unpicked) <= slots:
        return [loss.frame for loss in unpicked]

    anchors: list[int] = []
    for candidate in (
        unpicked[0],
        unpicked[-1],
        max(unpicked, key=lambda l: (l.amount, -l.frame)),
    ):
        if candidate.frame not in anchors and len(anchors) < slots:
            anchors.append(candidate.frame)
    remaining = slots - len(anchors)
    if remaining <= 0:
        return anchors
    rest_samples = [by_frame[loss.frame] for loss in unpicked if loss.frame not in set(anchors)]
    extra = [s.frame for s in _spread_pick(rest_samples, remaining)]
    return anchors + extra


def select_review_frames(
    clip: Clip,
    *,
    max_frames: int | None = None,
    candidates_fn: Callable[..., list],
    guard_index: GuardEvidenceIndex | None = None,
) -> list[Sample]:
    """Select ordered frames from `clip.samples`, preserving core observed evidence under tight caps.

    Priority tiers under `max_frames`:
    - Tier 0: Clip endpoints (`first`, `last`).
    - Tier 1: Visible discrete loss onsets (`decline_from is None`) and verified primary-pressed
      selected candidates (always reserving at least one verified pressed candidate when present
      and `max_frames >= 3`, and keeping all endpoints + visible discrete onsets + top 2 pressed
      candidates whenever their union fits within `max_frames`).
    - Tier 2: Unissued observation candidates from `review_candidates`, then same-segment nearest
      fallbacks for discrete losses whose exact onset frame is unsampled, then post-loss transition
      anchor and cumulative decline onsets.
    - Tier 3: Immediate event context (pre-impact windup offsets, same-segment candidate contact/peak
      frames, recent primary-pressed guard trial context, same-segment pre-loss bursts).
    - Tier 4: Broader background context (wider same-segment offsets, studies, predictions, non-loss
      spread, input and player action transitions).
    """
    frames = clip.samples
    if not frames:
        raise ValueError('No recorded frames to review.')
    if max_frames is not None:
        if isinstance(max_frames, bool) or not isinstance(max_frames, int) or max_frames <= 0:
            raise ValueError(f'max_frames must be a positive int, got {max_frames!r}.')
        if max_frames == 1:
            return [frames[-1]]

    by_frame = {s.frame: s for s in frames}
    by_segment: dict[int, list[Sample]] = {}
    confirm_segment: dict[int, int] = {}
    for s in frames:
        by_segment.setdefault(s.segment, []).append(s)
        if s.loss is not None:
            confirm_segment.setdefault(s.loss.frame, s.segment)

    chosen: dict[int, Sample] = {frames[0].frame: frames[0], frames[-1].frame: frames[-1]}
    tier2_frames: set[int] = set()
    tier3_frames: set[int] = set()
    unsampled_discrete_fallbacks: list[int] = []

    def add_frame(fid: int | None, *, tier: int = 4) -> None:
        if fid is None or fid not in by_frame:
            return
        chosen[fid] = by_frame[fid]
        if tier == 2:
            tier2_frames.add(fid)
        elif tier == 3:
            tier3_frames.add(fid)

    def add_frame_in_segment(fid: int | None, segment: int | None, *, tier: int = 4) -> None:
        if fid is None or segment is None or fid not in by_frame:
            return
        if by_frame[fid].segment != segment:
            return
        add_frame(fid, tier=tier)

    def resolve_loss_segment(fid: int | None) -> int | None:
        if fid is None:
            return None
        sample = by_frame.get(fid)
        if sample is not None:
            return sample.segment
        return confirm_segment.get(fid)

    def near_in_segment(ms: int, segment: int | None, *, tier: int = 4) -> Sample | None:
        if segment is None:
            return None
        pool = by_segment.get(segment)
        if not pool:
            return None
        sample = min(pool, key=lambda s: (abs(s.ms - ms), s.frame))
        add_frame(sample.frame, tier=tier)
        return sample

    def near_any(ms: int, *, tier: int = 4) -> Sample | None:
        sample = min(frames, key=lambda s: (abs(s.ms - ms), s.frame))
        add_frame(sample.frame, tier=tier)
        return sample

    index = guard_index if guard_index is not None else GuardEvidenceIndex(clip)
    selected_candidates = candidates_fn(clip, guard_index=index)
    pressed_cands = [f for f in selected_candidates if index.pressed(f) and f.frame in by_frame]
    unissued_cands = [f for f in selected_candidates if not index.pressed(f) and f.frame in by_frame]

    # Contact is read from the first low frame, never its later confirmation.
    losses = clip.losses
    discrete_losses = clip.discrete_losses
    cumulative_losses = [l for l in losses if l.decline_from is not None]
    post_loss_anchor: int | None = None
    if losses:
        anchor_source = discrete_losses if discrete_losses else losses
        anchors = list(dict.fromkeys([
            anchor_source[0],
            anchor_source[-1],
            max(anchor_source, key=lambda l: l.amount),
        ]))
        for idx, loss in enumerate(anchors):
            seg = resolve_loss_segment(loss.frame)
            if loss.frame in by_frame:
                add_frame(loss.frame, tier=3)
            else:
                fb = near_in_segment(loss.at_ms, seg, tier=2 if loss.decline_from is None else 3)
                if fb is not None and loss.decline_from is None and fb.frame not in unsampled_discrete_fallbacks:
                    unsampled_discrete_fallbacks.append(fb.frame)
            if max_frames is not None:
                offsets = (-700, -400, -180, 250) if idx == 0 else (-400, -180)
            else:
                offsets = (-2100, -1650, -1100, -700, -400, -180, 300) if idx == 0 else (-650, -250, 350)
            for delta in offsets:
                near_in_segment(loss.at_ms + delta, seg, tier=3 if delta in (-400, -180) else 4)
        for event in discrete_losses:
            seg = resolve_loss_segment(event.frame)
            if event.frame in by_frame:
                add_frame(event.frame, tier=3)
            else:
                fb = near_in_segment(event.at_ms, seg, tier=2)
                if fb is not None and fb.frame not in unsampled_discrete_fallbacks:
                    unsampled_discrete_fallbacks.append(fb.frame)
            near_in_segment(event.at_ms - 250, seg, tier=4)
        for event in cumulative_losses:
            seg = resolve_loss_segment(event.frame)
            if event.frame in by_frame:
                add_frame(event.frame, tier=2)
            else:
                near_in_segment(event.at_ms, seg, tier=4)
            near_in_segment(event.at_ms - 250, seg, tier=4)
        # Retain real process evidence between last recorded loss and clip end across segments.
        post_loss_samples = _post_loss_transition_frames(
            frames, losses[-1], count=_POST_LOSS_TRANSITION_SLOTS,
        )
        if post_loss_samples:
            post_loss_anchor = post_loss_samples[0].frame
            add_frame(post_loss_anchor, tier=2)
            for sample in post_loss_samples[1:]:
                add_frame(sample.frame, tier=3)

    for burst in clip.bursts[-4:]:
        loss_fid = burst.get('loss_frame')
        burst_fid = burst.get('frame')
        add_frame(loss_fid, tier=3)
        if loss_fid is None:
            add_frame(burst_fid, tier=3)
        else:
            add_frame_in_segment(burst_fid, resolve_loss_segment(loss_fid), tier=3)

    pressed_guards = [t for t in clip.trials if t.get('reason') == 'timed_guard' and trial_primary_pressed(t)]
    guard_limit = 2 if max_frames is not None else 4
    for trial in pressed_guards[-guard_limit:]:
        tfid = trial.get('frame')
        seg = by_frame[tfid].segment if tfid in by_frame else None
        add_frame(tfid, tier=3)
        pred = trial.get('predicted_ms')
        if pred is not None:
            guard_offsets = (-120, 0, 120) if max_frames is not None else (-180, -60, 0, 60, 180)
            for offset in guard_offsets:
                near_in_segment(pred + offset, seg, tier=3 if offset == 0 else 4)

    for trial in clip.trials[-3:]:
        add_frame(trial.get('frame'), tier=4)
    for study in clip.studies[-3:]:
        seg = resolve_loss_segment(study.frame)
        for candidate in study.candidates[:2]:
            near_in_segment(study.at_ms - candidate.lead_ms, seg, tier=4)

    cand_limit = 2 if max_frames is not None else 4
    # Ensure every pressed candidate selected by review_candidates is present in `chosen`,
    # while bounding dense contact-window offsets to `cand_limit` candidates.
    for f in pressed_cands:
        add_frame(f.frame, tier=3)
    for f in unissued_cands:
        add_frame(f.frame, tier=2)
    for f in selected_candidates[:cand_limit]:
        seg = by_frame[f.frame].segment if f.frame in by_frame else None
        add_frame(f.frame, tier=3)
        add_frame_in_segment(f.peak_frame, seg, tier=3)
        near_in_segment(f.ms - 120, seg, tier=3)
        cand_offsets = (-120, 0, 120) if max_frames is not None else (-120, -60, -30, 0, 30, 60, 120, 240)
        for offset in cand_offsets:
            near_in_segment(f.contact_ms + offset, seg, tier=3 if offset == 0 else 4)

    if not clip.forecasts and clip.trials:
        at = by_frame.get(clip.trials[-1]['frame'])
        if at:
            for offset in (-420, -240, -100, 70, 180, 310, 550):
                near_in_segment(at.ms + offset, at.segment, tier=4)
    for hit in clip.predictions[-2:]:
        seg = by_frame[hit.frame].segment if hit.frame in by_frame else None
        near_in_segment(hit.at_ms, seg, tier=4)
        near_in_segment(hit.at_ms + 400, seg, tier=4)
    for delta in (1100, 350):
        near_in_segment(frames[-1].ms - delta, frames[-1].segment, tier=4)
    if not losses:
        for i in range(1, 7):
            near_any(frames[0].ms + round((frames[-1].ms - frames[0].ms) * i / 7), tier=4)
        transitions = [e for e in clip.inputs if e.down]
        moments = {e.ms for e in transitions[-2:]}
        for ms in sorted(moments):
            near_any(ms - 120, tier=4)
            near_any(ms + 360, tier=4)
    if clip.player_actions:
        player = [a['at_ms'] for a in clip.player_actions['actions'] if not a['continued']]
        for ms in player[-2:]:
            near_any(ms - 120, tier=4)
            near_any(ms + 360, tier=4)

    ordered = [chosen[k] for k in sorted(chosen)]
    if max_frames is None or len(ordered) <= max_frames:
        return ordered

    # Tiered budget allocation under max_frames:
    # 1) Endpoints (first & last).
    picked: set[int] = {frames[0].frame, frames[-1].frame}

    # 2) Reserve at least one verified pressed candidate when any exists (preferring one that
    #    coincides with a visible discrete loss so one slot satisfies both critical signals).
    visible_discrete_ids = {l.frame for l in discrete_losses if l.frame in by_frame}
    pressed_frames = list(dict.fromkeys(f.frame for f in pressed_cands))
    if pressed_frames and len(picked) < max_frames:
        overlapping = next((fid for fid in pressed_frames if fid in visible_discrete_ids), None)
        picked.add(overlapping if overlapping is not None else pressed_frames[0])

    # 3) If endpoints + all visible discrete losses + top 2 pressed candidates all fit, take them all;
    #    otherwise allocate remaining slots across discrete losses (first, last, max amount, spread)
    #    while preserving the reserved pressed candidate above.
    top_pressed = set(pressed_frames[:2])
    if len(picked | visible_discrete_ids | top_pressed) <= max_frames:
        picked.update(visible_discrete_ids)
        picked.update(top_pressed)
        # If additional verified pressed candidates (3rd/4th) also fit, keep them next.
        for fid in pressed_frames[2:]:
            if len(picked) >= max_frames:
                break
            picked.add(fid)
    else:
        picked.update(_select_discrete_losses(discrete_losses, by_frame, picked, max_frames - len(picked)))
        for fid in pressed_frames:
            if len(picked) >= max_frames:
                break
            picked.add(fid)

    # 4) Unissued observation candidates from review_candidates (never dropped when budget allows).
    for f in unissued_cands:
        if len(picked) >= max_frames:
            break
        picked.add(f.frame)

    # 5) Nearest same-segment fallbacks for discrete losses whose exact onset frame is unsampled.
    if unsampled_discrete_fallbacks and len(picked) < max_frames:
        slots = max_frames - len(picked)
        rem_fallbacks = [fid for fid in unsampled_discrete_fallbacks if fid not in picked]
        if len(rem_fallbacks) <= slots:
            picked.update(rem_fallbacks)
        else:
            anchor_count = min(3, slots)
            picked.update(rem_fallbacks[:anchor_count])
            left = max_frames - len(picked)
            if left > 0:
                pool = sorted((by_frame[fid] for fid in rem_fallbacks[anchor_count:] if fid not in picked),
                              key=lambda s: s.frame)
                picked.update(s.frame for s in _spread_pick(pool, left))

    # 6) Retain at least one real mid-transition frame between last loss and clip end when budget allows.
    if post_loss_anchor is not None and len(picked) < max_frames:
        picked.add(post_loss_anchor)

    # 7) Remaining Tier 2 (cumulative decline onsets, etc.), then Tier 3
    #    (outer post-loss transition anchors + immediate event context), then Tier 4 (broader spread).
    for tier_set in (tier2_frames, tier3_frames):
        slots = max_frames - len(picked)
        if slots <= 0:
            break
        pool = [s for s in ordered if s.frame in tier_set and s.frame not in picked]
        picked.update(s.frame for s in _spread_pick(pool, slots))

    slots = max_frames - len(picked)
    if slots > 0:
        rest = [s for s in ordered if s.frame not in picked]
        picked.update(s.frame for s in _spread_pick(rest, slots))

    return [s for s in ordered if s.frame in picked]
