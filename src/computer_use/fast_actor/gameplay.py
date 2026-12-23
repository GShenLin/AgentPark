"""Verified game viewport. No window list, editor chrome, player journal or unrelated pixels go to the model."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from time import perf_counter
from typing import Literal

from pydantic import Field, model_validator

from ..contracts import ComputerUseError
from ..realtime.action_space import LIVE_ALL_CONTROLS, LiveControl, TrackerConfig
from ..realtime.cues import CueBank
from ..realtime.policy import Box, Contract
from ..timed_input import compile_timeline


class Gameplay(Contract):
    window: dict | None = None
    observation_id: str = Field(min_length=1)
    area: Box
    anchor: Box | None = None
    controls: list[LiveControl] = Field(min_length=1, max_length=len(LIVE_ALL_CONTROLS))
    threshold: float = Field(default=.78, ge=.65, le=1)
    max_ms: int | None = Field(default=None, ge=50)
    cue_id: str | None = Field(default=None, min_length=32, max_length=32)
    continuous: bool | None = None
    status_region: Box | None = None
    tracker: TrackerConfig = Field(default_factory=TrackerConfig)

    @property
    def live(self):
        return self.continuous if self.continuous is not None else (not self.cue_id)

    def exceeds_budget(self, duration_ms: int) -> bool:
        return self.max_ms is not None and duration_ms > self.max_ms

    @model_validator(mode='after')
    def check_area(self):
        box = self.anchor
        if box is not None and box.width * box.height > 1_200_000:
            raise ValueError('Use a small fixed anchor inside the target window.')
        if not self.live and box is None:
            raise ValueError('Fixed-timeline or cue gameplay requires a static anchor box.')
        if len(set(self.controls)) != len(self.controls):
            raise ValueError('Choose a distinct set of authorized gameplay controls.')
        if self.live and self.cue_id:
            raise ValueError('Continuous gameplay control cannot be combined with a calibrated cue_id.')
        if self.status_region:
            b = self.status_region
            if not self.live or not self.area.contains(b.x, b.y) or not self.area.contains(
                    b.x+b.width-1, b.y+b.height-1) or b.width*b.height > 65536:
                raise ValueError('Use a small fixed status region inside the live gameplay viewport.')
        return self


@dataclass(frozen=True)
class GameplayChoices:
    """Only crop-local, non-identifying constraints are supplied to the vision client."""
    controls: tuple[str, ...]
    cue_control: str | None = None
    cue_target: Box | None = None

    @property
    def timed(self):
        return tuple(k for k in self.controls if not self.cue_control or k not in ('e', 'f'))


def _decode(observation):
    import cv2
    import numpy as np
    pixels = cv2.imdecode(np.frombuffer(observation.reference_image, np.uint8), cv2.IMREAD_COLOR)
    if pixels is None or pixels.shape[1::-1] != (observation.image_width, observation.image_height):
        raise ComputerUseError('Invalid gameplay reference image.')
    return pixels


def _best_true_band(values, threshold: float) -> tuple[int, int]:
    best = (0, 0)
    start = None
    for idx, val in enumerate(values):
        if val >= threshold:
            if start is None:
                start = idx
        elif start is not None:
            if idx - start > best[1] - best[0]:
                best = (start, idx)
            start = None
    if start is not None and len(values) - start > best[1] - best[0]:
        best = (start, len(values))
    return best


def select_live_area(reference) -> Box:
    """Return the playable 3D viewport in screenshot pixels, auto-cropping surrounding dark editor chrome if present."""
    w, h = int(reference.image_width), int(reference.image_height)
    if w < 12 or h < 12:
        raise ComputerUseError('Reference screenshot is too small for live gameplay.')
    if getattr(reference, 'reference_image', None) and w >= 480 and h >= 270:
        import cv2
        import numpy as np
        pixels = _decode(reference)
        hsv = cv2.cvtColor(pixels, cv2.COLOR_BGR2HSV)
        is_chrome = (hsv[:, :, 2] < 65) & (hsv[:, :, 1] < 35)
        y0, y1 = _best_true_band((~is_chrome).mean(axis=1), 0.35)
        if y1 > y0:
            x0, x1 = _best_true_band((~is_chrome[y0:y1, :]).mean(axis=0), 0.55)
            if x1 > x0:
                y0, y1 = _best_true_band((~is_chrome[:, x0:x1]).mean(axis=1), 0.55)
                bw, bh = x1 - x0, y1 - y0
                ratio = (bw * bh) / float(w * h)
                if 0.15 <= ratio <= 0.85 and bw >= 320 and bh >= 180:
                    outside = np.ones((h, w), dtype=bool)
                    outside[y0:y1, x0:x1] = False
                    if float(is_chrome[outside].mean()) >= 0.78:
                        return Box(x=x0, y=y0, width=bw, height=bh)
    return Box(x=0, y=0, width=w, height=h)


def select_static_anchor(reference, area: Box) -> Box:
    """Deterministically pick a high-contrast static titlebar/toolbar anchor from reference."""
    import cv2

    pixels = _decode(reference)
    gray = cv2.cvtColor(pixels, cv2.COLOR_BGR2GRAY)
    h, w = gray.shape
    candidates: list[tuple[int, int, int, int]] = []
    # Prefer strips strictly outside the 3D gameplay area (e.g. UE5/Unity window chrome/toolbar).
    if area.y >= 16:
        strip_h = min(28, max(12, area.y - 2))
        y0 = max(0, (area.y - strip_h) // 2)
        tile_w = min(72, max(20, w // 12))
        for x0 in range(8, max(9, w - tile_w), tile_w):
            candidates.append((x0, y0, tile_w, strip_h))
    if h - (area.y + area.height) >= 16:
        rem = h - (area.y + area.height)
        strip_h = min(28, max(12, rem - 2))
        y0 = area.y + area.height + max(0, (rem - strip_h) // 2)
        tile_w = min(72, max(20, w // 12))
        for x0 in range(8, max(9, w - tile_w), tile_w):
            candidates.append((x0, y0, tile_w, strip_h))
    # Fallback when area covers full window: scan top-left titlebar/corner strip (avoiding center).
    if not candidates:
        strip_h = min(28, max(12, h // 20))
        tile_w = min(72, max(20, w // 12))
        for x0 in range(8, min(max(9, w // 3), max(9, w - tile_w)), tile_w):
            candidates.append((x0, 2, tile_w, strip_h))
        for x0 in range(max(8, w - w // 3), max(9, w - tile_w), tile_w):
            candidates.append((x0, 2, tile_w, strip_h))

    best: tuple[float, Box] | None = None
    for x0, y0, bw, bh in candidates:
        if x0 + bw > w or y0 + bh > h or bw < 12 or bh < 12:
            continue
        std = float(gray[y0 : y0 + bh, x0 : x0 + bw].std())
        if std >= 8.0 and (best is None or std > best[0]):
            best = (std, Box(x=x0, y=y0, width=bw, height=bh))
    if best is None:
        raise ComputerUseError('Could not find a static high-contrast anchor automatically; supply anchor explicitly.')
    return best[1]


class GameplayView:
    def __init__(self, scope: Gameplay, reference, *, cues: CueBank | None = None):
        from ..realtime.vision import AnchorDetector
        self.scope = scope
        self.rect = reference.rect
        self.window = reference.window
        self.profile = reference.options['image_profile']
        self.size = reference.image_width, reference.image_height
        scope.area.check(*self.size)
        self.template = None if scope.live else AnchorDetector(reference, scope.anchor).template
        self.cues = cues
        self.choices = GameplayChoices(tuple(scope.controls))
        if scope.cue_id:
            if cues is None:
                raise ComputerUseError('Gameplay calibration needs the owning cue bank.')
            cue = cues.lookup(scope.cue_id, reference)
            if (cue.control not in ('e', 'f') or cue.control not in scope.controls
                    or cue.anchor_box != scope.anchor):
                raise ComputerUseError('Use the calibrated gameplay anchor and authorize its interaction key.')
            area, box = scope.area, cue.target_box
            if not (area.contains(box.x, box.y) and area.contains(box.x+box.width-1, box.y+box.height-1)):
                raise ComputerUseError('Calibrated target outside the authorized viewport.')
            self.template = cue.anchor
            target = box.model_copy(update=dict(x=box.x-area.x, y=box.y-area.y))
            self.choices = GameplayChoices(tuple(scope.controls), cue.control, target)
        self.options = dict(image_profile=self.profile, settle_ms=0, settle_mode='none',
                            include_related=False, include_text=False, capture_mode='window')

    def _image(self, pixels):
        import cv2
        if pixels.shape[1::-1] != self.size:
            raise ComputerUseError('Gameplay image size changed.')
        box = self.scope.anchor
        if not self.scope.live and box is not None:
            anchor = cv2.cvtColor(box.crop(pixels), cv2.COLOR_BGR2GRAY)
            score = float(cv2.matchTemplate(anchor, self.template, cv2.TM_CCOEFF_NORMED)[0, 0])
            if not (self.scope.threshold <= score <= 1.):
                raise ComputerUseError(
                    f'Gameplay HUD changed (anchor={box.model_dump()} score={score:.2f} < '
                    f'threshold={self.scope.threshold:.2f}). Stopped before sharing a frame or sending input. '
                    'Pick a static HUD/toolbar patch outside the 3D scene, or omit anchor in start_desktop_task.'
                )
        area = self.scope.area
        crop = area.crop(pixels)
        ok, data = cv2.imencode('.jpg', crop, [cv2.IMWRITE_JPEG_QUALITY, 75])
        if not ok:
            raise ComputerUseError('Failed to encode the authorized viewport.')
        label = f'Gameplay viewport {area.width}x{area.height} px, local origin (0,0)'
        return label, 'image/jpeg', base64.b64encode(data).decode('ascii')

    def image(self, reference):
        if (reference.rect != self.rect or reference.options['image_profile'] != self.profile
                or any(reference.window[k] != self.window[k] for k in ('id', 'pid', 'process_started', 'app'))):
            raise ComputerUseError('Gameplay target or bounds changed. Select the viewport again.')
        return self._image(_decode(reference))

    def evidence(
        self,
        reference,
        state,
        seq,
        elapsed,
        *,
        capture_stage: Literal[
            'pre_control_observation',
            'mid_run_observation',
            'post_action_observation',
            'post_release_refresh',
        ],
    ):
        """Crop callbacks and the final tool result too. Crop coordinates confer no input authority."""
        label, mime, data = self.image(reference)
        window = {'id': self.window['id']}
        shot = dict(id=f'gameplay-{seq}', image_order=0, historical=True, window=window,
                    seq=seq, at_ms=elapsed, timebase='run_elapsed_ms',
                    capture_stage=capture_stage, mime_type=mime, base64_image=data)
        receipt = {k: state[k] for k in ('controls', 'input_events', 'input_events_truncated') if k in state}
        return (label, mime, data), dict(screenshots=[shot], window=window, observation_id=None, **receipt)

    def live_image(self, frame):
        import cv2
        pixels = frame.pixels
        left, top, right, bottom = self.rect
        if pixels.shape[1::-1] != (right-left, bottom-top):
            raise ComputerUseError('Live gameplay bounds changed. Select the viewport again.')
        if pixels.shape[1::-1] != self.size:
            pixels = cv2.resize(pixels, self.size, interpolation=cv2.INTER_LINEAR)
        return self._image(pixels)

    def live_evidence(self, frame, elapsed_ms: int) -> dict | None:
        """Build a cropped final-frame evidence payload directly from the last verified WGC frame."""
        try:
            _, mime, data = self.live_image(frame)
        except ComputerUseError:
            return None
        window = {'id': self.window['id']}
        age_ms = max(0, round((perf_counter() - frame.captured) * 1000))
        shot = dict(id=f'gameplay-live-{frame.seq}', image_order=0, historical=True, window=window,
                    seq=frame.seq, at_ms=elapsed_ms, timebase='session_ms', frame_age_ms=age_ms,
                    capture_stage='session_final_frame', mime_type=mime, base64_image=data)
        return dict(screenshots=[shot], window=window, observation_id=None)

    def prompt(self, goal, steering, trace, turn, max_steps):
        a, b = self.scope.area, self.scope.anchor
        if self.scope.live or b is None:
            anchor_note = 'Window identity and foreground focus are verified natively at 125Hz.'
        elif a.contains(b.x, b.y) and a.contains(b.x+b.width-1, b.y+b.height-1):
            anchor_note = (f'The fixed gameplay anchor is '
                           f'{dict(x=b.x-a.x, y=b.y-a.y, width=b.width, height=b.height)}. It will be checked locally.')
        else:
            anchor_note = 'A fixed window anchor outside this crop is checked locally.'
        cue = f' Total per plan: {self.scope.max_ms} ms.' if self.scope.max_ms is not None else ''
        if self.choices.cue_target:
            cue += (f' A local template is calibrated for {self.choices.cue_control}. Use reflex for this '
                   f'interaction with target={self.choices.cue_target.model_dump()} exactly, even before '
                   'the prompt appears. Select search and zone inside this view. On a clearly authorized '
                   'route add approach to move while checking for that prompt. A live match is required.')
        if any(k.startswith('mouse_') for k in self.choices.timed):
            cue += (' For an explicitly authorized game button use hold_mouse with mouse_button and '
                    'duration_ms of at least 50, no area or coordinates. The local viewport is enforced. '
                    'Overlap it with movement and steering using at_ms. Omit continuation in this batch.')
        if 'move_relative' in self.choices.timed:
            cue += (' For off-axis goals, steer while moving using move_relative with duration_ms. '
                    'During a cue approach use approach.turn={dx,dy,duration_ms,area} instead; '
                    f'area is the local viewport {{x:0,y:0,width:{a.width},height:{a.height}}}. '
                    'Use small relative motion units, not destination coordinates.')
        return (f'Goal: {goal}\nTurn: {turn}/{max_steps}\n'
                f'User steering: {steering}\nRecent decisions: {trace}\n'
                'Only the authorized game view is shown. Use coordinates inside this view. '
                'No UI actions, app switching, text input or clicks. Only timed movement, '
                'permitted interactions and cue-triggered reflexes. Use done only on visual proof. '
                f'Allowed timed controls: {list(self.choices.timed)}. '
                f'{anchor_note}{cue}')

    def bind(self, decision):
        """Validate the model's crop-local plan and translate to the authorized screenshot once."""
        scope = self.scope
        if decision.kind in ('done', 'blocked', 'needs_confirmation'):
            return decision
        if decision.reflex:
            p = decision.reflex
            p.validate_image(scope.area.width, scope.area.height)
            if self.choices.cue_target and (p.control != self.choices.cue_control
                                            or p.target != self.choices.cue_target):
                raise ComputerUseError('Reflex must use the calibrated interaction and target.')
            if p.control.startswith('mouse_') or p.control not in scope.controls or (p.approach and
                    (not set(p.approach.keys).issubset(scope.controls) or scope.exceeds_budget(p.approach.max_ms))):
                raise ComputerUseError('Reflex exceeds authorized gameplay controls or movement budget.')
            if (p.timeout_ms is not None and scope.exceeds_budget(p.timeout_ms)) or p.tuning.player_hold != 'none':
                raise ComputerUseError('Limit gameplay reflex duration and do not require a player hold.')
            def translate(box):
                return box.model_copy(update=dict(x=box.x+scope.area.x, y=box.y+scope.area.y))
            approach = p.approach
            if approach and approach.turn:
                if 'move_relative' not in scope.controls:
                    raise ComputerUseError('Camera turn outside authorized gameplay controls.')
                turn = approach.turn.model_copy(update=dict(area=translate(approach.turn.area)))
                approach = approach.model_copy(update=dict(turn=turn))
            updated = p.model_copy(update=dict(
                timeout_ms=p.timeout_ms if p.timeout_ms is not None else scope.max_ms,
                target=translate(p.target), search=translate(p.search), zone=translate(p.zone), approach=approach,
                anchor=scope.anchor, tuning=p.tuning.model_copy(update=dict(
                    threshold=max(scope.threshold, p.tuning.threshold)))))
            return decision.model_copy(update=dict(reflex=updated))
        if decision.kind != 'act_sequence' or not decision.steps:
            raise ComputerUseError('Gameplay accepts timed game controls, reflex or a terminal decision.')
        steps = []
        for step in decision.steps:
            if step.get('action') == 'hold_mouse':
                if decision.continuation or 'area' in step:
                    raise ComputerUseError('Gameplay mouse pulses use the fixed viewport without continuation.')
                step = dict(step, area=scope.area.model_dump())
            steps.append(step)
        edges = compile_timeline(steps, image_size=self.size)
        decision = decision.model_copy(update=dict(steps=steps))
        if (any((e.key or 'move_relative') not in self.choices.timed for e in edges)
                or scope.exceeds_budget(edges[-1].at_ms)):
            raise ComputerUseError('Plan exceeds authorized gameplay controls or movement budget.')
        if decision.continuation:
            c = decision.continuation
            if scope.exceeds_budget(c.max_ms) or not set(c.controls).issubset(scope.controls):
                raise ComputerUseError('Continuation exceeds authorized gameplay controls or movement budget.')
            return decision.model_copy(update=dict(continuation=c.model_copy(
                update=dict(anchor=scope.anchor, threshold=max(scope.threshold, c.threshold)))))
        return decision
