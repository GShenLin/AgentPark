"""Time-aligned input and visual evidence from the live controller's actual device frames."""
from collections import deque
from dataclasses import dataclass
import json
from time import perf_counter

import numpy as np

from src.runtime_cancellation import CancellationRequested
from ..realtime.drive import LIVE_FRAME_GAP_TOLERANCE
from ..realtime.player_evidence import compact_actions
from ..realtime.travel import timing_hint
from ..realtime.scene_expansion import matches_view
from .navigation_evidence import repeated_obstruction
from .navigation_recovery import NavigationRecovery
from .exploration import Exploration
from .progress import Image
from .stillness_evidence import (
    STILLNESS_HISTORY_WINDOW,
    extract_stillness_followup,
    format_observation_context,
    frame_diff_gt8,
    interval_withheld,
    sample_small_gray,
    stillness_key,
    stillness_record,
    summarize_movement_ms,
    update_stillness_record,
    viewport_gray,
)


@dataclass(frozen=True)
class LiveObservation:
    images: list[Image]
    motion: Image | None
    measuring: bool
    controls: list[str]


def _frame_interval(from_frame: int | None, to_frame: int) -> str:
    return f'{from_frame}->{to_frame}' if from_frame is not None else f'before->{to_frame}'


class ObservationHistory:
    def __init__(self, view):
        self.view = view
        self.capture_intervals_ms = []
        self.journal_wait_ms = []
        self.attempts = deque(maxlen=12)
        self.previous = None
        self.previous_seq = None
        self._prev_gray: np.ndarray | None = None
        self.blocked_keys: tuple[str, ...] = ()
        self.recovery = NavigationRecovery()
        self.exploration = Exploration()
        self.observed_policy = None
        self._intervals: deque[dict] = deque(maxlen=STILLNESS_HISTORY_WINDOW)
        self._stillness_by_key: dict[tuple[int | None, int], dict] = {}
        self._aligned_stillness_keys: set[tuple[int | None, int]] = set()
        self.captured = 0.0
        self.sweep = []

    def next_frame(self, engine, previous):
        motion = None
        sweep_scope = None
        self.sweep.clear()
        with engine.condition:
            if engine.scheduler is not None:
                engine.scheduler.visual.clear_review()
            while not engine.cancel.is_set():
                frame, signal, writer = engine.latest_frame, engine.signal, engine.scheduler
                if (signal and frame and signal.seq == frame.seq
                        and writer.pending is None and writer.paused_at is None
                        and writer.reactions.status_revision == signal.match.status_revision
                        and not writer.search_settling
                        and frame.seq > max(previous, writer.applied_seq)
                        and perf_counter()-frame.captured <= LIVE_FRAME_GAP_TOLERANCE):
                    if not writer.awaiting_feedback_frame(frame.captured):
                        review = writer.visual.begin_review(frame.seq)
                        accepted = False
                        try:
                            if writer.partner:
                                began = perf_counter()
                                covered = engine.cover_inputs(frame.captured, review)
                                self.journal_wait_ms.append(round((perf_counter()-began)*1000, 2))
                                # The writer and detector remain live during the probe.
                                if (not covered or engine.signal is None or writer.pending is not None
                                        or writer.paused_at is not None or writer.applied_seq >= frame.seq
                                        or writer.reactions.status_revision != signal.match.status_revision
                                        or writer.visual.review is not review):
                                    continue
                            sample = motion[1] if motion and motion[0] is review else None
                            if review is not sweep_scope:
                                self.sweep.clear()
                            snapshot = writer.review_snapshot(frame.captured)
                            if self.exploration.stack or self.exploration.pending:
                                self.observed_policy = self.exploration.observed_policy(writer, frame.captured)
                            accepted = True
                            return frame, review, snapshot, sample
                        finally:
                            if not accepted:
                                writer.visual.clear_review(review)
                    if writer.visual.review is not sweep_scope:
                        sweep_scope = writer.visual.review
                        self.sweep.clear()
                    drive = writer.drive
                    elapsed_ms = (frame.captured-writer.policy_started_at)*1000
                    if drive.survey and len(self.sweep) < 3 and elapsed_ms >= (len(self.sweep)+1)*drive.pan_ms/4:
                        self.sweep.append((writer.feedback.dx, frame))
                    if motion is None and drive.motion_sample_ms is not None and elapsed_ms >= drive.motion_sample_ms:
                        motion = writer.visual.review, frame
                engine.condition.wait(.008)
        raise CancellationRequested('Session ended.')

    def _collect_stillness(self, *, prev_seq: int | None, frame_seq: int, controls: list[str],
                           relative_counts: tuple[int, int] | list[int], state: dict,
                           diff_gt8: float | None, withheld_in_interval: bool) -> tuple[list[dict], list[dict]]:
        raw_events = state.get('stillness_updates')
        if raw_events is None:
            last = state.get('last_stillness')
            raw_events = [last] if isinstance(last, dict) and 'frame' in last else []
        interval = _frame_interval(prev_seq, frame_seq)
        new_records: list[dict] = []
        followups: list[dict] = []
        for ev in raw_events:
            if not isinstance(ev, dict) or 'frame' not in ev:
                continue
            key = stillness_key(ev)
            existing = self._stillness_by_key.get(key)
            if existing is not None:
                if ev.get('reflex_edges_aligned'):
                    self._aligned_stillness_keys.add(key)
                followup = update_stillness_record(
                    existing, ev, aligned_record=key in self._aligned_stillness_keys
                )
                if followup is not None:
                    followups.append(followup)
                continue
            ev_frame = int(ev['frame'])
            if ev_frame > frame_seq:
                continue
            if prev_seq is not None and ev_frame <= prev_seq:
                # Never re-attribute an earlier stillness event as a new stall; preserve any in-interval reflex edges.
                followup = extract_stillness_followup(ev)
                if followup is not None:
                    followups.append(followup)
                continue
            record = stillness_record(
                ev, interval=interval, controls=controls,
                relative_counts=relative_counts, state=state,
                diff_gt8=diff_gt8, withheld_in_interval=withheld_in_interval,
            )
            self._stillness_by_key[key] = record
            if ev.get('reflex_edges_aligned'):
                self._aligned_stillness_keys.add(key)
            new_records.append(record)
        return new_records, followups

    def observe(self, frame, state, motion, sweep) -> LiveObservation:
        prev_image, prev_captured, prev_seq = self.previous, self.captured, self.previous_seq
        raw_image = self.view.live_image(frame)
        measuring = bool(state.get('gauge_triggered') and 'lowest_verified_fill' in state)
        has_stillness_input = bool(
            state['stillness_updates'] if 'stillness_updates' in state else state.get('last_stillness')
        )
        if measuring and not has_stillness_input:
            curr_gray = None
            diff_gt8 = None
        else:
            curr_gray = sample_small_gray(frame, raw_image, self.view)
            diff_gt8 = frame_diff_gt8(self._prev_gray, curr_gray)
        same_background = not measuring and matches_view(self._prev_gray, curr_gray)
        self._prev_gray = curr_gray
        controls = state['dispatched']
        relative_counts = state['relative_counts']
        withheld_now = interval_withheld(state, prev_seq, frame.seq)
        new_stillness, reflex_followups = self._collect_stillness(
            prev_seq=prev_seq, frame_seq=frame.seq, controls=controls,
            relative_counts=relative_counts, state=state, diff_gt8=diff_gt8,
            withheld_in_interval=withheld_now,
        )
        current_label = (f'Current frame {frame.seq} (current): {raw_image[0]}'
                         if raw_image[0] else f'Current frame {frame.seq} (current)')
        image = (current_label, raw_image[1], raw_image[2])
        images = [image]
        pure_turn = controls == ['move_relative']
        needs_temporal = bool(
            motion is not None or state.get('stuck') or state.get('watch_triggered')
            or (not measuring and not pure_turn and bool(new_stillness))
            or (not measuring and not pure_turn and state.get('view') == 'pan'
                and (not state.get('held') or 'keys_remaining_ms' in state))
        )
        if prev_image is not None:
            self.capture_intervals_ms.append(round((frame.captured - prev_captured)*1000))
        if needs_temporal and prev_image is not None and 0.15 <= (frame.captured - prev_captured) <= 8.0:
            dt_s = round(frame.captured - prev_captured, 1)
            prev_tag = f'Previous frame {prev_seq}' if prev_seq is not None else 'Previous frame'
            images = [(f'{prev_tag} (-{dt_s}s, historical)', prev_image[1], prev_image[2]), image]
        sample = None
        for dx, shot in sweep:
            age = frame.captured - shot.captured
            label = f'Sweep sample frame {shot.seq} (-{age:.2f}s, historical, cumulative dx={dx} counts during pan)'
            images.insert(-1, (label, *self.view.live_image(shot)[1:]))
        if motion is not None:
            age = frame.captured - motion.captured
            sample = (f'Motion sample frame {motion.seq} (-{age:.2f}s, historical)', *self.view.live_image(motion)[1:])
            images.insert(-1, sample)
        self.previous, self.captured, self.previous_seq = raw_image, frame.captured, frame.seq
        feature_motion = state.get('feature_motion')
        feature_motion_px = (
            feature_motion.get('median_px_per_sample')
            if isinstance(feature_motion, dict) else None
        )
        active_reaction = state.get('active_reaction')
        move_ms = summarize_movement_ms(state.get('movement_ms'))
        self._intervals.append(dict(
            interval=_frame_interval(prev_seq, frame.seq),
            from_frame=prev_seq,
            to_frame=frame.seq,
            same_background=same_background,
            controls=list(controls),
            move_ms=move_ms,
            dx=int(relative_counts[0]),
            dy=int(relative_counts[1]),
            frame_diff_gt8=diff_gt8,
            feature_motion_px=feature_motion_px,
            stillness=new_stillness,
            stillness_reflex=reflex_followups,
            active_stillness_reflex=bool(
                isinstance(active_reaction, dict) and active_reaction.get('reason') == 'stillness'
            ),
            player_assisted=bool(state.get('player_assisted') or state.get('player_actions')),
            withheld=withheld_now,
            interrupted=state['interrupted_policy'].get('reason') if state.get('interrupted_policy') else None,
        ))
        self.blocked_keys = repeated_obstruction(self._intervals)
        self.recovery.observe(self._intervals[-1], curr_gray, raw_image,
                              combat=measuring or state.get('combat_active'), state=state)
        self.exploration.observe(self.observed_policy, self._intervals[-1], raw_image,
                                 combat=measuring or state.get('combat_active'), state=state)
        pixels = getattr(frame, 'pixels', None)
        if (not self.exploration.suspended and isinstance(pixels, np.ndarray)
                and pixels.size and (prev_seq is None or (move_ms and not same_background))):
            self.exploration.observe_passage(frame.seq, viewport_gray(pixels, self.view))
        reference = self.exploration.reference or self.recovery.reference
        if reference and not sweep and motion is None and not any(i[2] == reference[2] for i in images):
            # Keep the consecutive comparison pair intact and the current view last.
            images.insert(0, reference)
        retained_keys = {stillness_key(ev) for row in self._intervals for ev in row['stillness']}
        if len(self._stillness_by_key) > len(retained_keys):
            self._stillness_by_key = {k: v for k, v in self._stillness_by_key.items() if k in retained_keys}
            self._aligned_stillness_keys.intersection_update(retained_keys)
        if controls or state.get('player_actions') or state.get('withheld'):
            attempt = dict(
                frame=frame.seq, from_frame=prev_seq, controls=controls,
                actor_actions=state.get('actor_actions'), withheld=state.get('withheld'),
                policy_activation=state.get('policy_activation'),
                player_actions=compact_actions(state['player_actions']) if state.get('player_actions') else None,
                relative_counts=relative_counts,
                counts_per_revolution=state.get('counts_per_revolution'),
                camera_only=controls == ['move_relative'],
                motion_frame=motion.seq if motion else None,
            )
            if diff_gt8 is not None:
                attempt['frame_diff_gt8'] = diff_gt8
            if new_stillness:
                attempt['stillness'] = new_stillness
            self.attempts.append(attempt)
        return LiveObservation(images, sample, measuring, controls)

    def same_view(self, frame, *, menu_frame=None) -> bool:
        if (frame is None or perf_counter() - frame.captured > LIVE_FRAME_GAP_TOLERANCE
                or not isinstance(frame.pixels, np.ndarray)):
            return False
        # During active measurement the ordinary traversal thumbnail is absent.
        previous = (self._prev_gray if menu_frame is None
                    else sample_small_gray(menu_frame, ('', '', ''), self.view))
        current = sample_small_gray(frame, ('', '', ''), self.view)
        return matches_view(previous, current, menu=menu_frame is not None)

    def describe(self, frame, state, inference_ms):
        active = {k: v for k, v in state.items() if k in ('held', 'view', 'keys_remaining_ms')
                  or (v and k not in ('dispatched', 'relative_counts', 'tracker', 'turns', 'pulses',
                                      'cue_sources', 'stillness_updates', 'interval_blocked_controls'))}
        current_row = (
            self._intervals[-1]
            if self._intervals and self._intervals[-1]['to_frame'] == frame.seq else None
        )
        if 'last_stillness' in active and current_row is not None:
            last = active['last_stillness']
            from_frame = current_row['from_frame']
            if (isinstance(last, dict) and 'frame' in last and from_frame is not None
                    and int(last['frame']) <= from_frame and last.get('state') != 'active'):
                active.pop('last_stillness', None)
        if state.get('player_actions'):
            active['player_actions'] = compact_actions(state['player_actions'])
        if state.get('tracking'):
            active.update(target_offset_xy=state.get('target_offset_xy'), tracker=state.get('tracker'))
        if inference_ms:
            active['last_decision_ms'] = inference_ms[-1]
            active['decision_latency'] = timing_hint(inference_ms, state.get('keys_remaining_ms'))
        recent = [(_frame_interval(a.get('from_frame'), a['frame']), a['controls'], *a['relative_counts'])
                  for a in list(self.attempts)[-5:]]
        together = [[_frame_interval(a.get('from_frame'), a['frame']),
                     [[k[0], k[2], k[4]] for k in a['player_actions']['actions']]]
                    for a in list(self.attempts)[-4:] if a['frame'] != frame.seq and a.get('player_actions')]
        prior = (' Previous player inputs [from_frame->to_frame,[control,ms,held]]: '
                 + json.dumps(together, separators=(',', ':'))) if together else ''
        if recent:
            inputs_summary = (
                f'Past actual inputs [from_frame->to_frame,controls,dx,dy]: {recent} '
                f'(Actor only; already executed during each observation interval before Current frame {frame.seq}, '
                f'not a pending plan for Current frame {frame.seq}. '
                f'Verify on Current frame {frame.seq} whether any prior target is still visible).'
            )
        else:
            inputs_summary = (
                f'Past actual inputs [from_frame->to_frame,controls,dx,dy]: [] '
                f'(Actor only; none recorded before Current frame {frame.seq}).'
            )
        measuring = bool(state.get('gauge_triggered') and 'lowest_verified_fill' in state)
        stillness_summary = format_observation_context(list(self._intervals), frame.seq, measuring=measuring)
        if current_row and current_row['same_background'] and not measuring:
            if self.blocked_keys:
                stillness_summary += (
                    f' Local repeated obstruction for {list(self.blocked_keys)} with matching background. '
                    'Check for a menu first. In the world, pick a visible side opening, back out or turn. '
                    'If using if_obstructed, choose a finite directional detour for this picture. '
                    'Sector flow measures motion, not which side is clear.'
                )
            elif not self.recovery.guidance and current_row['controls'] and not current_row['player_assisted']:
                stillness_summary += (
                    ' Background still matches the prior view. Check for a menu, selection or dialog. '
                    'If visible, use one confirmed menu control and verify the next frame before travel.'
                )
        if self.recovery.guidance:
            stillness_summary += ' ' + self.recovery.guidance
        if self.exploration.hint:
            stillness_summary += ' ' + self.exploration.hint
        return (f'Current frame {frame.seq}, live controls: {json.dumps(active, separators=(",", ":"))}. '
                f'{inputs_summary}{stillness_summary}{prior}')


def _known_item(item, records, *, action=False):
    """Only refer to full definitions present in the same prompt. Indices stay local to each list."""
    for slot, record in enumerate(records):
        if action:
            if item == record.on_gauge.action:
                return dict(same_as=f'slot[{slot}].on_gauge.action')
        else:
            for index, cue in enumerate(record.cues):
                if item == cue:
                    return dict(same_as=f'slot[{slot}].cues[{index}]')
    return item.model_dump(exclude_defaults=True)


def entry_context(records, armed, reserved_cues=(), available_cues=()):
    sections = []
    if records:
        sections.append(
            'Earlier entry policies for this viewport, indexed from slot[0]. Triggered, outcome unknown. '
            'Verify every binding and scene. same_as refers to an identical definition here, never a tool argument. '
            'Example {"kind":"recall","summary":"resume","recall":{"slot":0,"phase":"approach"}}. '
            'Use recall phase=arm with a separate drive (even keys=[]) to change approach. '
            'Phase=loop omits opening inputs. Put action and add_cues inside recall to adapt. '
            + json.dumps([d.model_dump(exclude_defaults=True) for d in records], separators=(',', ':')))
    if armed is not None:
        sections.append('Entry armed. To change movement use kind=drive with keep_trigger=true. '
                        'Omit drive.cues and drive.on_gauge. Pending response '
                        + json.dumps(_known_item(armed.on_gauge.action, records, action=True), separators=(',', ':')))
    if reserved_cues or available_cues:
        name = 'reserved_cues' if reserved_cues else 'available_cues'
        cues = [_known_item(cue, records) for cue in reserved_cues or available_cues]
        sections.append(json.dumps({name: cues}, separators=(',', ':')))
    return ''.join('\n' + section for section in sections)
