"""Time-aligned input and visual evidence from the live controller's actual device frames."""
from collections import deque
from dataclasses import dataclass
import json
from time import perf_counter

from src.runtime_cancellation import CancellationRequested
from ..realtime.drive import LIVE_FRAME_GAP_TOLERANCE
from ..realtime.player_evidence import compact_actions
from ..realtime.travel import timing_hint
from .progress import Image


@dataclass(frozen=True)
class LiveObservation:
    images: list[Image]
    motion: Image | None
    measuring: bool
    controls: list[str]


class ObservationHistory:
    def __init__(self, view):
        self.view = view
        self.capture_intervals_ms = []
        self.journal_wait_ms = []
        self.attempts = deque(maxlen=12)
        self.previous = None
        self.captured = 0.0
        self.sweep = []

    def next_frame(self, engine, previous):
        motion = None
        sweep_scope = None
        self.sweep.clear()
        with engine.condition:
            while not engine.cancel.is_set():
                frame, signal, writer = engine.latest_frame, engine.signal, engine.scheduler
                if (signal and frame and signal.seq == frame.seq
                        and writer.pending is None and writer.paused_at is None
                        and writer.reactions.status_revision == signal.match.status_revision
                        and not writer.search_settling
                        and frame.seq > max(previous, writer.applied_seq)
                        and perf_counter()-frame.captured <= LIVE_FRAME_GAP_TOLERANCE):
                    if not writer.awaiting_feedback_frame(frame.captured):
                        if writer.partner:
                            began = perf_counter()
                            covered = engine.cover_inputs(frame.captured, writer.visual.review)
                            self.journal_wait_ms.append(round((perf_counter()-began)*1000, 2))
                            # The writer and detector remain live during the probe.
                            if (not covered or engine.signal is None or writer.pending is not None
                                    or writer.paused_at is not None or writer.applied_seq >= frame.seq
                                    or writer.reactions.status_revision != signal.match.status_revision):
                                continue
                        sample = motion[1] if motion and motion[0] is writer.visual.review else None
                        if writer.visual.review is not sweep_scope:
                            self.sweep.clear()
                        return frame, writer.visual.review, writer.review_snapshot(frame.captured), sample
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

    def observe(self, frame, state, motion, sweep) -> LiveObservation:
        prev_image, prev_captured = self.previous, self.captured
        image = self.view.live_image(frame)
        images = [image]
        measuring = bool(state.get('gauge_triggered') and 'lowest_verified_fill' in state)
        pure_turn = state.get('dispatched') == ['move_relative']
        needs_temporal = bool(
            motion is not None or state.get('stuck') or state.get('watch_triggered')
            or (not measuring and not pure_turn and state.get('view') == 'pan'
                and (not state.get('held') or 'keys_remaining_ms' in state))
        )
        if prev_image is not None:
            self.capture_intervals_ms.append(round((frame.captured - prev_captured)*1000))
        if needs_temporal and prev_image is not None and 0.15 <= (frame.captured - prev_captured) <= 8.0:
            dt_s = round(frame.captured - prev_captured, 1)
            images = [(f'Previous frame (-{dt_s}s, historical)', prev_image[1], prev_image[2]), image]
        sample = None
        for dx, shot in sweep:
            label = f'Sweep sample (historical, cumulative dx={dx} counts during pan)'
            images.insert(-1, (label, *self.view.live_image(shot)[1:]))
        if motion is not None:
            age = frame.captured - motion.captured
            sample = (f'Motion sample (-{age:.2f}s, historical)', *self.view.live_image(motion)[1:])
            images.insert(-1, sample)
        self.previous, self.captured = image, frame.captured
        controls = state['dispatched']
        if controls or state.get('player_actions') or state.get('withheld'):
            self.attempts.append(dict(frame=frame.seq, controls=controls,
                                      actor_actions=state.get('actor_actions'), withheld=state.get('withheld'),
                                      policy_activation=state.get('policy_activation'),
                                      player_actions=compact_actions(state['player_actions']) if state.get('player_actions') else None,
                                      relative_counts=state['relative_counts'],
                                      counts_per_revolution=state.get('counts_per_revolution'),
                                      camera_only=controls == ['move_relative'],
                                      motion_frame=motion.seq if motion else None))
        return LiveObservation(images, sample, measuring, controls)

    def describe(self, frame, state, inference_ms):
        active = {k: v for k, v in state.items() if k in ('held', 'view', 'keys_remaining_ms')
                  or (v and k not in ('dispatched', 'relative_counts', 'tracker', 'turns', 'pulses', 'cue_sources'))}
        if state.get('player_actions'):
            active['player_actions'] = compact_actions(state['player_actions'])
        if state.get('tracking'):
            active.update(target_offset_xy=state.get('target_offset_xy'), tracker=state.get('tracker'))
        if inference_ms:
            active['last_decision_ms'] = inference_ms[-1]
            active['decision_latency'] = timing_hint(inference_ms, state.get('keys_remaining_ms'))
        recent = [(a['frame'], a['controls'], *a['relative_counts']) for a in list(self.attempts)[-5:]]
        together = [[a['frame'], [[k[0], k[2], k[4]] for k in a['player_actions']['actions']]]
                    for a in list(self.attempts)[-4:] if a['frame'] != frame.seq and a.get('player_actions')]
        prior = ('Previous player inputs [frame,[control,ms,held]]: '
                 + json.dumps(together, separators=(',', ':'))) if together else ''
        return (f'Frame {frame.seq}, live controls: {json.dumps(active, separators=(",", ":"))}. '
                f'Actual inputs [frame,controls,dx,dy]: {recent} (Actor only). {prior}')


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
