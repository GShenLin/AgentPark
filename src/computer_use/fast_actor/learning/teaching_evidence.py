"""Unified input-evidence contract and frame selection for player teaching review."""
from __future__ import annotations

import base64
from dataclasses import dataclass, replace
from typing import Literal


@dataclass(frozen=True)
class PairedWindow:
    source: Literal['actor', 'player']
    control: str
    down_ms: int | None
    up_ms: int | None
    issues: frozenset[str] = frozenset()


@dataclass(frozen=True)
class InputAssessment:
    """Three-stage verdict: press seen -> independently attributable -> concludable."""
    press_seen: bool
    attributable: bool
    concludable: bool
    observed_press_ms: int | None
    release_ms: int | None
    issues: tuple[str, ...] = ()

    @property
    def actual_press_ms(self) -> int | None:
        return self.observed_press_ms if self.concludable else None

    @property
    def primary_reason(self) -> str | None:
        return self.issues[0] if self.issues else None


def _overlaps(a_start: int | None, a_end: int | None, start: int, end: int) -> bool:
    return (a_start is None or a_start <= end) and (a_end is None or a_end >= start)


def held_before_ms(edges, first_ms: int, *, through_ms: int | None = None) -> frozenset[str]:
    """Keys held entering first_ms, bounded by through_ms when supplied."""
    active: set[str] = set()
    held: set[str] = set()
    for e in edges:
        if e.key == 'move_relative' or (through_ms is not None and e.ms > through_ms):
            continue
        if e.ms < first_ms:
            if e.down:
                active.add(e.key)
            else:
                active.discard(e.key)
    held.update(active)
    seen_after: set[str] = set()
    for e in edges:
        if e.key == 'move_relative' or e.ms < first_ms or (through_ms is not None and e.ms > through_ms):
            continue
        if e.down:
            active.add(e.key)
            seen_after.add(e.key)
        elif e.key in active:
            active.discard(e.key)
        elif e.key not in seen_after:
            held.add(e.key)
    return frozenset(held)


def pair_actor_windows(inputs, *, held_before=frozenset(), through_ms: int | None = None) -> tuple[PairedWindow, ...]:
    """Pair all non-pointer actor edges up to through_ms into windows with explicit completeness/validity issues."""
    active: dict[str, object | None] = {key: None for key in held_before}
    duplicated: set[str] = set()
    windows: list[PairedWindow] = []

    for e in inputs:
        if e.key == 'move_relative' or (through_ms is not None and e.ms > through_ms):
            continue
        if e.down:
            if e.key in active:
                prior = active[e.key]
                issues = {'duplicate_down'}
                if prior is None:
                    issues.add('missing_down')
                else:
                    if getattr(prior, 'transferred', False):
                        issues.add('transferred_to_player')
                windows.append(PairedWindow(
                    'actor', e.key, None if prior is None else prior.ms, e.ms, frozenset(issues),
                ))
                duplicated.add(e.key)
            active[e.key] = e
        else:
            if e.key in active:
                prior = active.pop(e.key)
                issues = set()
                if e.key in duplicated:
                    duplicated.discard(e.key)
                    issues.add('duplicate_down')
                if prior is None:
                    issues.add('missing_down')
                else:
                    if e.ms <= prior.ms:
                        issues.add('ambiguous_duration')
                    if getattr(prior, 'transferred', False):
                        issues.add('transferred_to_player')
                if e.transferred:
                    issues.add('transferred_to_player')
                windows.append(PairedWindow(
                    'actor', e.key, None if prior is None else prior.ms, e.ms, frozenset(issues),
                ))
            else:
                issues = {'missing_down'}
                if e.transferred:
                    issues.add('transferred_to_player')
                windows.append(PairedWindow('actor', e.key, None, e.ms, frozenset(issues)))

    for key, prior in active.items():
        issues = {'missing_up'}
        if prior is None:
            issues.add('missing_down')
        elif getattr(prior, 'transferred', False):
            issues.add('transferred_to_player')
        if key in duplicated:
            issues.add('duplicate_down')
        windows.append(PairedWindow(
            'actor', key, None if prior is None else prior.ms, None, frozenset(issues),
        ))
    return tuple(windows)


def _has_actor_pointer_motion(inputs, start: int, end: int) -> bool:
    return any(
        e.key == 'move_relative' and start <= e.ms <= end and (e.dx != 0 or e.dy != 0)
        for e in inputs
    )


def _player_coverage_issues(player: dict | None, start: int, end: int) -> list[str]:
    if not player:
        return []
    issues: list[str] = []
    if player.get('incomplete') or player.get('from_ms', start) > start or player['through_ms'] < end:
        issues.append('player_incomplete')
    motion = player.get('pointer_motion_ms')
    if motion and motion[0] <= end and motion[1] >= start:
        issues.append('player_pointer_motion')
    return issues


def assess_input(
    clip,
    source: str,
    control: str | None,
    start: int,
    end: int,
    *,
    held_before=frozenset(),
    actor_windows: tuple[PairedWindow, ...] | None = None,
) -> InputAssessment:
    """Evaluate a cited [start, end] interval under one strict press/attribution/conclusion contract."""
    if source == 'statement' or not control:
        return InputAssessment(False, False, False, None, None, ('no_control',))
    through_ms = clip.samples[-1].ms if clip.samples else None
    windows = (
        pair_actor_windows(clip.inputs, held_before=held_before, through_ms=through_ms)
        if actor_windows is None else actor_windows
    )

    if source == 'actor':
        matching = [
            w for w in windows
            if w.control == control and w.down_ms is not None and start <= w.down_ms <= end
        ]
        if not matching:
            return InputAssessment(False, False, False, None, None, ('no_matching_press',))
        target = matching[0]
        overlapping = [w for w in windows if _overlaps(w.down_ms, w.up_ms, start, end)]
        attr_issues: list[str] = []
        if len(matching) > 1:
            attr_issues.append('multiple_presses')
        if any(w is not target for w in overlapping):
            attr_issues.append('overlapped_actor_input')
        if _has_actor_pointer_motion(clip.inputs, start, end):
            attr_issues.append('actor_pointer_motion')
        if 'transferred_to_player' in target.issues:
            attr_issues.append('transferred_to_player')
        player = clip.player_actions
        if player:
            attr_issues.extend(_player_coverage_issues(player, start, end))
            if any(a['at_ms'] <= end and a['at_ms'] + a['duration_ms'] >= start for a in player.get('actions', ())):
                attr_issues.append('player_overlap')
        conc_issues: list[str] = []
        if target.down_ms >= end:
            conc_issues.append('press_not_before_after')
        for code in ('ambiguous_duration', 'duplicate_down', 'missing_up', 'missing_down'):
            if code in target.issues:
                conc_issues.append(code)
        attributable = not attr_issues
        concludable = attributable and not conc_issues
        return InputAssessment(
            press_seen=True,
            attributable=attributable,
            concludable=concludable,
            observed_press_ms=target.down_ms,
            release_ms=target.up_ms,
            issues=tuple(dict.fromkeys([*attr_issues, *conc_issues])),
        )

    player = clip.player_actions
    if not player:
        return InputAssessment(False, False, False, None, None, ('player_incomplete',))
    actions = player.get('actions', ())
    overlapping_player = [a for a in actions if a['at_ms'] <= end and a['at_ms'] + a['duration_ms'] >= start]
    matching_player = [
        a for a in overlapping_player
        if not a.get('continued') and a['control'] == control and start <= a['at_ms'] <= end
    ]
    if not matching_player:
        return InputAssessment(False, False, False, None, None, ('no_matching_press',))
    act = matching_player[0]
    attr_issues = []
    if any(_overlaps(w.down_ms, w.up_ms, start, end) for w in windows):
        attr_issues.append('overlapped_actor_input')
    if _has_actor_pointer_motion(clip.inputs, start, end):
        attr_issues.append('actor_pointer_motion')
    attr_issues.extend(_player_coverage_issues(player, start, end))
    if len(matching_player) > 1:
        attr_issues.append('multiple_presses')
    if len(overlapping_player) > 1:
        attr_issues.append('player_overlap')
    conc_issues = []
    if act['at_ms'] >= end:
        conc_issues.append('press_not_before_after')
    if act['duration_ms'] <= 0:
        conc_issues.append('ambiguous_duration')
    if act.get('held') or (through_ms is not None and act['at_ms'] + act['duration_ms'] > through_ms):
        conc_issues.append('missing_up')
    attributable = not attr_issues
    concludable = attributable and not conc_issues
    release_ms = None if 'missing_up' in conc_issues else act['at_ms'] + act['duration_ms']
    return InputAssessment(
        press_seen=True,
        attributable=attributable,
        concludable=concludable,
        observed_press_ms=act['at_ms'],
        release_ms=release_ms,
        issues=tuple(dict.fromkeys([*attr_issues, *conc_issues])),
    )


def _bracket(displayed, ms: int):
    before = None
    for s in displayed:
        if s.ms <= ms:
            before = s
        else:
            break
    if before is None:
        return None, None
    after = next((s for s in displayed if s.ms > ms), None)
    if after is None or after.segment != before.segment:
        return None, None
    return before, after


def verifiable_inputs(
    clip, shown, controls, *, held_before=frozenset(), max_press_ms: int | None = None,
    source: Literal['actor', 'player'] | None = None,
) -> list[dict]:
    """List concludable isolated presses strictly bracketed by displayed frames under assess_input()."""
    displayed = sorted((s for s in clip.samples if s.frame in shown and not s.obscured), key=lambda s: s.ms)
    if len(displayed) < 2 or not controls:
        return []
    through_ms = clip.samples[-1].ms if clip.samples else None
    actor_windows = pair_actor_windows(clip.inputs, held_before=held_before, through_ms=through_ms)
    entries: list[dict] = []
    seen: set[tuple[str, str, int]] = set()

    def _record(item_source: str, control: str, press_ms: int):
        if source is not None and item_source != source:
            return
        if control not in controls or (max_press_ms is not None and press_ms > max_press_ms):
            return
        before, after = _bracket(displayed, press_ms)
        if before is None:
            return
        result = assess_input(
            clip, item_source, control, before.ms, after.ms,
            held_before=held_before, actor_windows=actor_windows,
        )
        if not result.concludable:
            return
        key = (item_source, control, result.actual_press_ms)
        if key not in seen:
            seen.add(key)
            entries.append(dict(
                source=item_source, control=control, press_ms=result.actual_press_ms,
                release_ms=result.release_ms, before=before.frame, after=after.frame,
            ))

    if source in (None, 'actor'):
        for w in actor_windows:
            if w.down_ms is not None:
                _record('actor', w.control, w.down_ms)

    player = clip.player_actions
    if source in (None, 'player') and player and not player.get('incomplete'):
        for act in player.get('actions', ()):
            if not act.get('continued'):
                _record('player', act['control'], act['at_ms'])

    return sorted(entries, key=lambda item: (item['press_ms'], item['source'], item['control']))


def select_teaching_frames(
    clip,
    *,
    tracked_controls=frozenset(),
    controls=None,
    held_before=frozenset(),
):
    """Metadata-only frame selection: baseline frames plus brackets for mature verifiable presses first."""
    from .review import select_frames

    base = select_frames(clip)
    chosen = {s.frame: s for s in base}
    by_frame = {s.frame: s for s in clip.samples}
    all_shown = set(by_frame)
    mature_cutoff = clip.samples[-1].ms - 350 if clip.samples else -1

    def _add_missing(target_controls, source_filter: Literal['actor', 'player'] | None = None):
        if not target_controls:
            return
        all_v = verifiable_inputs(clip, all_shown, target_controls, held_before=held_before, source=source_filter)
        if not all_v:
            return
        cur_v = verifiable_inputs(clip, set(chosen), target_controls, held_before=held_before, source=source_filter)
        present = {(v['source'], v['control'], v['press_ms']) for v in cur_v}
        missing = [v for v in all_v if (v['source'], v['control'], v['press_ms']) not in present]
        mature = [v for v in missing if v['press_ms'] <= mature_cutoff]
        pick = mature if mature else missing
        for item in pick:
            chosen[item['before']] = by_frame[item['before']]
            chosen[item['after']] = by_frame[item['after']]

    _add_missing(tracked_controls, source_filter='actor')
    if clip.player_actions:
        _add_missing(controls or tracked_controls, source_filter='player')
    return [chosen[fid] for fid in sorted(chosen)]


def build_teaching_timeline(clip, *, controls, tracked_controls=frozenset(), held_before=frozenset()):
    """Build review images, payload, and shown frames aligned with select_teaching_frames and assess_input."""
    from .review import timeline

    if clip.samples:
        end_ms = clip.samples[-1].ms
        if any(e.ms > end_ms for e in clip.inputs):
            clip = replace(clip, inputs=tuple(e for e in clip.inputs if e.ms <= end_ms))
    selected = select_teaching_frames(
        clip, tracked_controls=tracked_controls, controls=controls, held_before=held_before,
    )
    images, payload, final_shown = timeline(
        clip, controls=controls, selected_frames=selected, held_before=held_before,
    )
    payload.update(
        displayed_frames=[[s.frame, s.ms, s.segment] for s in selected],
        held_at_clip_start=sorted(held_before),
        verifiable_inputs=verifiable_inputs(clip, final_shown, controls, held_before=held_before),
    )
    return images, payload, final_shown
