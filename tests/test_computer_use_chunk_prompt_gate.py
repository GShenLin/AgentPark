"""Offline regression tests for explicit visual prompt preconditions (Drive.chunk_prompt)."""
from __future__ import annotations

from pathlib import Path
from threading import Condition
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest
from pydantic import ValidationError

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.learning.frame_trace_decision_format import snapshot_drive_info
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.live import live_tool
from src.computer_use.fast_actor.live_prompt import LIVE_ACTOR_INSTRUCTIONS
from src.computer_use.realtime import key_prompt, prompt_gate
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.color_cues import ColorCue, CueEdge
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.drive_vision import DriveDetector
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.prompt_gate import (
    ChunkPrompt,
    PromptGateDetector,
    PromptGateReading,
    scan_prompt_frame,
)
from tests.test_computer_use_key_prompt import keycap
from tests.test_computer_use_live_cadence import RULES, scheduler_fixture

CONTROLS = ['w', 'a', 's', 'd', 'e', 'f', 'r', 'space', 'mouse_left', 'mouse_right']
E_CHUNK = ActionChunk(steps=[ChunkAction(control='e', at_ms=0, duration_ms=100)])
F_CHUNK = ActionChunk(steps=[ChunkAction(control='f', at_ms=0, duration_ms=90)])
DELAYED_E = ActionChunk(steps=[ChunkAction(control='e', at_ms=120, duration_ms=100)])
DELAYED_TWO_STEP = ActionChunk(steps=[
    ChunkAction(control='e', at_ms=120, duration_ms=90),
    ChunkAction(control='f', at_ms=260, duration_ms=80),
])
IMMEDIATE_TWO_STEP = ActionChunk(steps=[
    ChunkAction(control='e', at_ms=0, duration_ms=90),
    ChunkAction(control='f', at_ms=200, duration_ms=80),
])
REPEATING_E = ActionChunk(steps=[ChunkAction(control='e', at_ms=0, duration_ms=90)], repeat=True)
CUES = [ColorCue(**{**RULES[0], 'hold_ms': 180, 'recovery_ms': 60, 'cooldown_ms': 50})]

REPO_ROOT = Path(__file__).resolve().parents[1]
OPTIONAL_R206_KEYFRAMES = (
    REPO_ROOT / '.runtime' / 'cu-observe-ceb3f197' / 'keyframes' / '20261223_043452_184_r206'
)


def _bgra_from_rgb(rgb: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGRA)


def _bgra_from_bgr(bgr: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(bgr, cv2.COLOR_BGR2BGRA)


def _blank_bgra(width: int = 360, height: int = 180) -> np.ndarray:
    img = np.zeros((height, width, 4), dtype=np.uint8)
    img[:, :, :3] = (74, 68, 91)
    img[:, :, 3] = 255
    return img


def _make_detector(width: int = 360, height: int = 180) -> tuple[DriveDetector, NS]:
    area = Box(x=0, y=0, width=width, height=height)
    scope = NS(
        max_ms=None,
        area=area,
        anchor=None,
        status_region=None,
        threshold=0.85,
        controls=CONTROLS,
        tracker=None,
        combat_reflex=None,
    )
    blank = _blank_bgra(width, height)
    ok, buf = cv2.imencode('.png', blank[:, :, :3])
    assert ok
    obs = NS(
        rect=(0, 0, width, height),
        image_width=width,
        image_height=height,
        reference_image=buf.tobytes(),
        pixels=blank,
    )
    return DriveDetector(obs, scope), scope


def _sig(
    seq: int,
    t: float,
    gen: int,
    *,
    prompt_gate_reading: PromptGateReading | None = None,
    cue_edges=(),
    match: DriveMatch | None = None,
) -> Signal:
    resolved_match = match if match is not None else DriveMatch(
        score=1.0,
        x=0,
        y=0,
        scale=1.0,
        anchor_score=1.0,
        generation=gen,
        offset=None,
        cue_edges=cue_edges,
        prompt_gate=prompt_gate_reading,
    )
    return Signal(
        revision=1,
        seq=seq,
        captured=t,
        arrived=t,
        since=1.0,
        streak=2,
        match=resolved_match,
        controls=(),
    )


class _PromptHarness:
    def __init__(self, *, width: int = 360, height: int = 180, with_short: bool = True) -> None:
        self.detector, self.scope = _make_detector(width, height)
        self.writer, self.edges, _ = scheduler_fixture()
        self.writer.scope = self.scope
        self.writer.detector = self.detector
        self.writer.origin = 0.0
        self.now_ms = 0
        self.writer.clock = lambda: self.now_ms / 1000.0
        self.writer.feedback.clock = self.writer.clock
        self.ep = Episode((width, height), None, (), frozenset(), CONTROLS) if with_short else None
        self.writer.short = self.ep.short if self.ep is not None else None
        self.engine = NS(condition=Condition())
        self.gen = 0

    def publish(self, drive: Drive, *, source_frame: int, observed_ms: int, source_pixels: np.ndarray) -> int:
        self.gen += 1
        drive.authorize(self.scope)
        patch = self.detector.prepare(NS(seq=source_frame, pixels=source_pixels), drive)
        if self.ep is not None:
            self.ep.short.publish(self.gen, None, captured_ms=observed_ms)
        self.writer.pending = (self.gen, drive)
        self.writer.pending_source = (source_frame, False)
        self.writer.pending_observed_ms = observed_ms
        self.detector.publish(self.gen, patch)
        return self.gen

    def step_frame(self, ms: int, *, frame: int, pixels: np.ndarray, cue: bool = False) -> Signal:
        self.now_ms = ms
        match, _ = self.detector.detect(pixels, frame_seq=frame)
        if cue:
            match = DriveMatch(**{**match.__dict__, 'cue_edges': (CueEdge(0),)})
        sig = _sig(frame, ms / 1000.0, match.generation, match=match)
        with self.engine.condition:
            self.writer.tick(sig, 1, Tuning(), lambda: False)
        return sig

    def step_signal(
        self,
        ms: int,
        *,
        frame: int,
        gen: int,
        reading: PromptGateReading | None = None,
        captured_ms: int | None = None,
        cue: bool = False,
    ) -> Signal:
        self.now_ms = ms
        cap = (ms if captured_ms is None else captured_ms) / 1000.0
        sig = _sig(
            frame,
            cap,
            gen,
            prompt_gate_reading=reading,
            cue_edges=(CueEdge(0),) if cue else (),
        )
        with self.engine.condition:
            self.writer.tick(sig, 1, Tuning(), lambda: False)
        return sig

    def downs(self) -> list[str]:
        return [e[0] for e in self.edges if len(e) == 2 and e[1] is True]

    def ups(self) -> list[str]:
        return [e[0] for e in self.edges if len(e) == 2 and e[1] is False]


def test_chunk_prompt_contract_schema_and_authorization():
    region = Box(x=100, y=50, width=120, height=80)
    valid = Drive(view='pan', keys=[], chunk=F_CHUNK, chunk_prompt=ChunkPrompt(control='f', region=region))
    assert valid.chunk_prompt is not None and valid.chunk_prompt.control == 'f'
    assert snapshot_drive_info(valid)['chunk_prompt'] == {
        'control': 'f',
        'region': {'x': 100, 'y': 50, 'width': 120, 'height': 80},
    }
    assert snapshot_drive_info(Drive(view='pan', keys=[], chunk=F_CHUNK))['chunk_prompt'] is None

    with pytest.raises(ValidationError, match='finite chunk'):
        Drive(view='pan', keys=[], chunk_prompt=ChunkPrompt(control='e'))
    with pytest.raises(ValidationError, match='finite chunk'):
        Drive(view='pan', keys=[], chunk=REPEATING_E, chunk_prompt=ChunkPrompt(control='e'))
    with pytest.raises(ValidationError, match='used by drive.chunk'):
        Drive(view='pan', keys=[], chunk=F_CHUNK, chunk_prompt=ChunkPrompt(control='e'))
    with pytest.raises(ValidationError, match='single alphanumeric keycap'):
        ChunkPrompt(control='space')
    with pytest.raises(ValidationError, match='single alphanumeric keycap'):
        ChunkPrompt(control='mouse_left')

    scope = NS(area=Box(x=0, y=0, width=360, height=180), controls=['w', 'f'])
    valid.authorize(scope)
    bad_region = Drive(
        view='pan',
        keys=[],
        chunk=F_CHUNK,
        chunk_prompt=ChunkPrompt(control='f', region=Box(x=300, y=100, width=100, height=100)),
    )
    with pytest.raises(ComputerUseError, match='Box outside'):
        bad_region.authorize(scope)

    tool = live_tool(['w', 'e', 'f', 'space', 'mouse_left', 'move_relative'], learning=True, in_combat=False)
    drive_props = tool['parameters']['properties']['drive']['properties']
    assert 'chunk_prompt' in drive_props
    control_enum = drive_props['chunk_prompt']['anyOf'][0]['properties']['control']['enum']
    assert control_enum == ['w', 'e', 'f']
    assert 'space' not in control_enum and 'mouse_left' not in control_enum

    non_alpha = live_tool(['space', 'mouse_left', 'move_relative'], learning=True, in_combat=True)
    assert 'chunk_prompt' not in non_alpha['parameters']['properties']['drive']['properties']

    cam_only = live_tool(['move_relative'], learning=True, in_combat=True)
    assert 'chunk_prompt' not in cam_only['parameters']['properties']['drive']['properties']

    for token in ('chunk_prompt', 'waiting_prompt', 'skipped_prompt_absent', 'skipped_prompt_changed'):
        assert token in LIVE_ACTOR_INSTRUCTIONS


def test_r206_synthetic_timeline_skips_stale_door_prompt_and_keeps_promptless_second_attempt():
    """Stable deterministic synthetic replay of the R206 timing sequence (no .runtime dependency)."""
    prompt_px = _bgra_from_rgb(keycap('E'))
    absent_px = _blank_bgra()
    harness = _PromptHarness()

    # Policy 10: walking forward ('w') while F3418 displays [E] — must NEVER auto-press 'e'.
    p10 = harness.publish(
        Drive(view='pan', keys=['w'], travel=True, keys_ms=1387),
        source_frame=2986,
        observed_ms=60434,
        source_pixels=absent_px,
    )
    assert p10 == 1
    harness.step_frame(68314, frame=3401, pixels=absent_px)
    harness.step_frame(68869, frame=3418, pixels=prompt_px)
    assert harness.downs() == ['w']
    assert 'e' not in harness.downs()

    # Policy 11: decided from F3418 (68869ms) with explicit visual prompt dependency on 'e',
    # arriving late at F3823 (77317ms) after the prompt vanished at F3435 (69167ms).
    p11 = harness.publish(
        Drive(
            view='pan',
            keys=[],
            chunk=E_CHUNK,
            chunk_prompt=ChunkPrompt(control='e'),
        ),
        source_frame=3418,
        observed_ms=68869,
        source_pixels=prompt_px,
    )
    assert p11 == 2

    # First fresh frame at F3823 (77317ms): single miss stays verifying, releases 'w', NEVER presses 'e'.
    harness.step_frame(77317, frame=3823, pixels=absent_px)
    assert 'w' in harness.ups()
    assert 'e' not in harness.downs()
    snap1 = harness.writer.state_snapshot()
    assert snap1['policy_timing']['chunk_outcome'] == 'waiting_prompt'
    assert snap1['policy_timing']['prompt_gate']['status'] == 'verifying'
    assert snap1['policy_timing']['prompt_gate']['checks'] == 1
    assert snap1['policy_timing']['prompt_gate']['absent_streak'] == 1
    assert snap1['policy_timing']['prompt_gate']['source_verified'] is True

    # Second distinct fresh frame at F3829 (77418ms): confirmed absent -> skip chunk & trigger re-observe.
    harness.step_frame(77418, frame=3829, pixels=absent_px)
    assert 'e' not in harness.downs()
    snap2 = harness.writer.state_snapshot()
    timing11 = snap2['policy_timing']
    assert timing11['chunk_outcome'] == 'skipped_prompt_absent'
    assert timing11['chunk_prompt_control'] == 'e'
    assert timing11['prompt_gate']['status'] == 'absent'
    assert timing11['prompt_gate']['checks'] == 2
    assert timing11['prompt_gate']['absent_streak'] == 2
    assert timing11['prompt_gate']['first_absent_frame'] == 3823
    assert timing11['prompt_gate']['first_absent_ms'] == 77317
    assert timing11['prompt_gate']['confirmed_frame'] == 3829
    assert timing11['prompt_gate']['confirmed_ms'] == 77418
    assert timing11['skipped_chunk']['reason'] == 'prompt_absent'
    assert timing11['skipped_chunk']['controls'] == ['e']
    assert snap2['chunk_waits'][-1]['state'] == 'skipped_prompt_absent'
    assert any(ev['kind'] == 'prompt_absent' and ev['urgent'] and ev['refresh_review']
               for ev in snap2['visual_events'])
    assert harness.writer.awaiting_feedback_frame(77.450) is False
    assert timing11 == harness.ep.short.receipts[p11].report()['dispatch']['timing']

    # Policy 13 (second attempt at F4191 @ 84452ms): NO visible prompt and NO chunk_prompt declaration.
    # Promptless active probe MUST press 'e' normally.
    harness.edges.clear()
    harness.publish(
        Drive(view='pan', keys=[], chunk=E_CHUNK),
        source_frame=4191,
        observed_ms=84452,
        source_pixels=absent_px,
    )
    harness.step_frame(94076, frame=4560, pixels=absent_px)
    assert harness.downs() == ['e']
    timing13 = harness.writer.state_snapshot()['policy_timing']
    assert timing13['chunk_outcome'] == 'started'
    assert timing13['first_chunk_press_ms'] == 94076
    assert 'chunk_prompt_control' not in timing13
    assert 'prompt_gate' not in timing13
    assert harness.ep.short.receipts[p11].report()['dispatch']['timing']['chunk_outcome'] == 'skipped_prompt_absent'


@pytest.mark.skipif(
    not (OPTIONAL_R206_KEYFRAMES / 'f11_seq03418.jpg').exists()
    or not (OPTIONAL_R206_KEYFRAMES / 'f12_seq03844.jpg').exists()
    or not (OPTIONAL_R206_KEYFRAMES / 'f13_seq04191.jpg').exists(),
    reason='Optional local R206 keyframes not present under repo .runtime',
)
def test_r206_optional_real_keyframes_and_simulated_post_absence_replay():
    """Optional real R206 keyframe check + explicitly simulated post-absence live stream.

    Real 1280x720 keyframes exist for F3418 (source with [E]), F3844 (post-absence door wall), and
    F4191 (promptless second attempt); full-resolution 1280x720 captures for F3823/F3829 are NOT
    stored in .runtime (only 512x288 downsampled trace frames exist), so F3844 is explicitly used
    below as a simulated 1280x720 post-absence proxy at F3823/F3829.
    """
    f11_bgr = cv2.imread(str(OPTIONAL_R206_KEYFRAMES / 'f11_seq03418.jpg'))
    f12_bgr = cv2.imread(str(OPTIONAL_R206_KEYFRAMES / 'f12_seq03844.jpg'))
    f13_bgr = cv2.imread(str(OPTIONAL_R206_KEYFRAMES / 'f13_seq04191.jpg'))
    assert f11_bgr is not None and f12_bgr is not None and f13_bgr is not None
    h, w = f11_bgr.shape[:2]
    f11_px = _bgra_from_bgr(f11_bgr)
    simulated_post_absence_px = _bgra_from_bgr(f12_bgr)
    f13_px = _bgra_from_bgr(f13_bgr)

    # Verify real F3418 duplicate contours collapse to one per-frame match at [568, 424].
    gate_check = PromptGateDetector(
        ChunkPrompt(control='e'), area_size=(w, h), source_frame=3418, source_bgr=f11_bgr,
    )
    raw = list(key_prompt.candidates(f11_bgr, gate_check._watch))
    assert len(raw) >= 2
    collapsed, _ = scan_prompt_frame(f11_bgr, gate_check._watch)
    assert collapsed is not None and collapsed[0] == (568, 424)
    assert gate_check.source_verified is True and gate_check.source_center == (568, 424)

    # Verify real F4191 has no framed prompt.
    f13_match, _ = scan_prompt_frame(f13_bgr, gate_check._watch)
    assert f13_match is None

    # Replay Policy 11 using real F3418 source + simulated 1280x720 post-absence proxy (from F3844).
    harness = _PromptHarness(width=w, height=h)
    harness.publish(
        Drive(view='pan', keys=[], chunk=E_CHUNK, chunk_prompt=ChunkPrompt(control='e')),
        source_frame=3418,
        observed_ms=68869,
        source_pixels=f11_px,
    )
    harness.step_frame(77317, frame=3823, pixels=simulated_post_absence_px)
    assert not harness.downs()
    assert harness.writer.state_snapshot()['policy_timing']['chunk_outcome'] == 'waiting_prompt'
    harness.step_frame(77418, frame=3829, pixels=simulated_post_absence_px)
    assert not harness.downs()
    assert harness.writer.state_snapshot()['policy_timing']['chunk_outcome'] == 'skipped_prompt_absent'

    # Replay Policy 13 using real F4191 without chunk_prompt -> presses 'e' normally.
    harness.publish(
        Drive(view='pan', keys=[], chunk=E_CHUNK),
        source_frame=4191,
        observed_ms=84452,
        source_pixels=f13_px,
    )
    harness.step_frame(94076, frame=4560, pixels=f13_px)
    assert harness.downs() == ['e']


def test_delayed_first_press_repro_holds_on_verifying_recovers_on_present_and_skips_on_absent():
    """Exact rework repro: admitted DELAYED_E must wait on verifying (miss/unreadable), recover, or skip."""
    e_img = _bgra_from_rgb(keycap('E'))
    blank = _blank_bgra()

    # 1. Exact repro: 3100ms F310 [E] -> directly 3220ms F320 blank -> MUST NOT press 'e' while verifying;
    #    recovering at 3250ms F321 [E] presses 'e' for its full 100ms duration and resets first_absent.
    h_rec = _PromptHarness()
    h_rec.publish(
        Drive(view='pan', keys=[], chunk=DELAYED_E, chunk_prompt=ChunkPrompt(control='e')),
        source_frame=300,
        observed_ms=3000,
        source_pixels=e_img,
    )
    h_rec.step_frame(3100, frame=310, pixels=e_img)
    assert not h_rec.downs()
    h_rec.step_frame(3220, frame=320, pixels=blank)
    assert not h_rec.downs()
    snap_verifying = h_rec.writer.state_snapshot()
    assert snap_verifying['policy_timing']['chunk_outcome'] == 'waiting_prompt'
    assert snap_verifying['policy_timing']['prompt_gate']['status'] == 'verifying'
    assert snap_verifying['policy_timing']['prompt_gate']['first_absent_frame'] == 320

    h_rec.step_frame(3250, frame=321, pixels=e_img)
    assert h_rec.downs() == ['e']
    snap_recovered = h_rec.writer.state_snapshot()
    assert snap_recovered['policy_timing']['chunk_outcome'] == 'started'
    assert snap_recovered['policy_timing']['first_chunk_press_ms'] == 3250
    assert snap_recovered['policy_timing']['prompt_gate']['status'] == 'present'
    assert 'first_absent_frame' not in snap_recovered['policy_timing']['prompt_gate']
    # Full 100ms hold preserved: still held at 3340ms, released by 3360ms.
    h_rec.step_frame(3340, frame=322, pixels=blank)
    assert 'e' in h_rec.writer.down
    h_rec.step_frame(3360, frame=323, pixels=blank)
    assert 'e' not in h_rec.writer.down
    assert h_rec.downs() == ['e']

    # 2. Same repro leading to confirmed absence on second frame -> skipped_prompt_absent + re-observe.
    h_abs = _PromptHarness()
    h_abs.publish(
        Drive(view='pan', keys=[], chunk=DELAYED_E, chunk_prompt=ChunkPrompt(control='e')),
        source_frame=300,
        observed_ms=3000,
        source_pixels=e_img,
    )
    h_abs.step_frame(3100, frame=310, pixels=e_img)
    h_abs.step_frame(3220, frame=320, pixels=blank)
    assert not h_abs.downs()
    h_abs.step_frame(3250, frame=321, pixels=blank)
    h_abs.step_frame(3280, frame=322, pixels=blank)
    assert not h_abs.downs()
    snap_abs = h_abs.writer.state_snapshot()
    assert snap_abs['policy_timing']['chunk_outcome'] == 'skipped_prompt_absent'
    assert snap_abs['policy_timing']['prompt_gate']['first_absent_frame'] == 320
    assert snap_abs['policy_timing']['prompt_gate']['confirmed_frame'] == 321
    assert any(ev['kind'] == 'prompt_absent' and ev['urgent'] and ev['refresh_review']
               for ev in snap_abs['visual_events'])
    assert h_abs.writer.awaiting_feedback_frame(3.260) is False

    # 3. Unreadable / missing reading at 3220ms F320 waits without pressing or incrementing absent_streak,
    #    then recovers on 3250ms F321 [E].
    h_unr = _PromptHarness()
    p_unr = h_unr.publish(
        Drive(view='pan', keys=[], chunk=DELAYED_E, chunk_prompt=ChunkPrompt(control='e')),
        source_frame=300,
        observed_ms=3000,
        source_pixels=e_img,
    )
    h_unr.step_frame(3100, frame=310, pixels=e_img)
    unreadable = PromptGateReading(
        generation=p_unr, control='e', status='verifying', checks=1,
        absent_streak=0, changed_streak=0, unreadable_frames=1,
    )
    h_unr.step_signal(3220, frame=320, gen=p_unr, reading=unreadable)
    assert not h_unr.downs()
    assert h_unr.writer.state_snapshot()['policy_timing']['chunk_outcome'] == 'waiting_prompt'
    assert h_unr.writer.state_snapshot()['policy_timing']['prompt_gate']['absent_streak'] == 0
    assert 'first_absent_frame' not in h_unr.writer.state_snapshot()['policy_timing']['prompt_gate']
    # Also missing reading=None on a new frame holds back without pressing.
    h_unr.step_signal(3235, frame=321, gen=p_unr, reading=None)
    assert not h_unr.downs()
    h_unr.step_frame(3250, frame=322, pixels=e_img)
    assert h_unr.downs() == ['e']

    # 4. Multi-step delayed chunk preserves relative step spacing after recovery and never replays step 1.
    h_two = _PromptHarness()
    h_two.publish(
        Drive(view='pan', keys=[], chunk=DELAYED_TWO_STEP, chunk_prompt=ChunkPrompt(control='e')),
        source_frame=300,
        observed_ms=3000,
        source_pixels=e_img,
    )
    h_two.step_frame(3100, frame=310, pixels=e_img)
    h_two.step_frame(3220, frame=320, pixels=blank)
    assert not h_two.downs()
    h_two.step_frame(3250, frame=321, pixels=e_img)
    assert h_two.downs() == ['e']
    # Prompt vanishes after step 1 already dispatched -> step 2 still fires at 3250 + 140 = 3390ms, step 1 never replays.
    h_two.step_frame(3350, frame=322, pixels=blank)
    h_two.step_frame(3390, frame=323, pixels=blank)
    assert h_two.downs() == ['e', 'f']

    # 5. Immediate multi-step chunk already started on F310 never replays step 1 or cancels step 2.
    h_imm = _PromptHarness()
    h_imm.publish(
        Drive(view='pan', keys=[], chunk=IMMEDIATE_TWO_STEP, chunk_prompt=ChunkPrompt(control='e')),
        source_frame=300,
        observed_ms=3000,
        source_pixels=e_img,
    )
    h_imm.step_frame(3100, frame=310, pixels=e_img)
    assert h_imm.downs() == ['e']
    h_imm.step_frame(3200, frame=315, pixels=blank)
    h_imm.step_frame(3305, frame=320, pixels=blank)
    assert h_imm.downs() == ['e', 'f']

    # 6. Pre-due miss recovering BEFORE first_start (3150 blank -> 3180 [E]) keeps exact 3220ms timing.
    h_pre = _PromptHarness()
    h_pre.publish(
        Drive(view='pan', keys=[], chunk=DELAYED_E, chunk_prompt=ChunkPrompt(control='e')),
        source_frame=300,
        observed_ms=3000,
        source_pixels=e_img,
    )
    h_pre.step_frame(3100, frame=310, pixels=e_img)
    h_pre.step_frame(3150, frame=315, pixels=blank)
    h_pre.step_frame(3180, frame=318, pixels=e_img)
    assert not h_pre.downs()
    h_pre.step_frame(3220, frame=320, pixels=e_img)
    assert h_pre.downs() == ['e']
    assert h_pre.writer.state_snapshot()['policy_timing']['first_chunk_press_ms'] == 3220

    # 7. chunk_wait_ms expires cleanly when admitted DELAYED_E is held in verifying past its budget.
    for budget, expire_ms in ((0, 3220), (40, 3270)):
        h_w = _PromptHarness()
        p_w = h_w.publish(
            Drive(view='pan', keys=[], chunk=DELAYED_E, chunk_prompt=ChunkPrompt(control='e'), chunk_wait_ms=budget),
            source_frame=300,
            observed_ms=3000,
            source_pixels=e_img,
        )
        h_w.step_frame(3100, frame=310, pixels=e_img)
        h_w.step_frame(3220, frame=320, pixels=blank)
        if expire_ms > 3220:
            assert not h_w.downs()
            assert h_w.writer.state_snapshot()['policy_timing']['chunk_outcome'] == 'waiting_prompt'
            unr = PromptGateReading(
                generation=p_w, control='e', status='verifying', checks=2,
                absent_streak=1, changed_streak=0, unreadable_frames=1,
            )
            h_w.step_signal(expire_ms, frame=321, gen=p_w, reading=unr)
        assert not h_w.downs()
        assert h_w.writer.state_snapshot()['chunk_waits'][-1]['state'] == 'expired'
        assert h_w.writer.state_snapshot()['policy_timing']['chunk_outcome'] == 'expired'


def test_detector_source_and_duplicate_frames_do_not_pollute_counts_and_first_absent_resets():
    """Same-source/older/duplicate frames never pollute detector counts; first_absent resets on recovery."""
    e_img = _bgra_from_rgb(keycap('E'))
    blank = _blank_bgra()

    # 1. Direct PromptGateDetector: source_frame, older frames, and duplicate frames never pollute counters.
    gate = PromptGateDetector(ChunkPrompt(control='e'), area_size=(360, 180), source_frame=100)
    for stale_frame in (99, 100):
        r = gate.observe(blank[:, :, :3], generation=1, frame=stale_frame)
        assert r.status == 'verifying' and r.checks == 0 and r.absent_streak == 0 and r.unreadable_frames == 0

    r1 = gate.observe(blank[:, :, :3], generation=1, frame=110)
    assert r1.status == 'verifying' and r1.checks == 1 and r1.absent_streak == 1
    # Duplicate and out-of-order frames must NOT escalate absent_streak to 2.
    for dup_frame in (110, 110, 109):
        r_dup = gate.observe(blank[:, :, :3], generation=1, frame=dup_frame)
        assert r_dup.status == 'verifying' and r_dup.checks == 1 and r_dup.absent_streak == 1

    # Duplicate unreadable frame only counts once.
    r_u1 = gate.observe(None, generation=1, frame=111)
    r_u2 = gate.observe(None, generation=1, frame=111)
    assert r_u1.unreadable_frames == 1 and r_u2.unreadable_frames == 1
    assert r_u2.checks == 1 and r_u2.absent_streak == 1

    # 2. End-to-end DriveDetector.detect(frame_seq=...) + first_absent reset after recovery.
    h = _PromptHarness()
    h.publish(
        Drive(view='pan', keys=[], chunk=DELAYED_E, chunk_prompt=ChunkPrompt(control='e')),
        source_frame=300,
        observed_ms=3000,
        source_pixels=e_img,
    )
    # Same-source frame (300) passed to detector must not pollute counts.
    same_match, _ = h.detector.detect(blank, frame_seq=300)
    assert same_match.prompt_gate is not None
    assert same_match.prompt_gate.checks == 0 and same_match.prompt_gate.absent_streak == 0

    # Miss at F305 -> first_absent_frame=305; recover at F310 -> first_absent_frame MUST reset!
    h.step_frame(3050, frame=305, pixels=blank)
    assert h.writer.state_snapshot()['policy_timing']['prompt_gate']['first_absent_frame'] == 305
    h.step_frame(3100, frame=310, pixels=e_img)
    assert 'first_absent_frame' not in h.writer.state_snapshot()['policy_timing']['prompt_gate']

    # Later absence streak at F320 & F321 must report first_absent_frame=320 (3220ms), NOT stale 305!
    h.step_frame(3220, frame=320, pixels=blank)
    assert not h.downs()
    assert h.writer.state_snapshot()['policy_timing']['prompt_gate']['first_absent_frame'] == 320
    h.step_frame(3250, frame=321, pixels=blank)
    assert not h.downs()
    snap = h.writer.state_snapshot()
    assert snap['policy_timing']['chunk_outcome'] == 'skipped_prompt_absent'
    assert snap['policy_timing']['prompt_gate']['first_absent_frame'] == 320
    assert snap['policy_timing']['prompt_gate']['first_absent_ms'] == 3220
    assert snap['policy_timing']['prompt_gate']['confirmed_frame'] == 321
    assert snap['policy_timing']['skipped_chunk']['first_absent_frame'] == 320


def test_prompt_still_present_and_single_blur_miss_recovers():
    """Prompt still visible fires normally; one blurry/missed frame does not falsely invalidate."""
    f_visible = _bgra_from_rgb(keycap('F'))
    f_blur = _bgra_from_rgb(cv2.GaussianBlur(keycap('F'), (15, 15), 5.0))
    blank = _blank_bgra()

    # 1. Present on first fresh frame -> starts immediately and settles detector.
    h1 = _PromptHarness()
    p1 = h1.publish(
        Drive(view='pan', keys=[], chunk=F_CHUNK, chunk_prompt=ChunkPrompt(control='f')),
        source_frame=100,
        observed_ms=1000,
        source_pixels=f_visible,
    )
    h1.step_frame(1200, frame=120, pixels=f_visible)
    assert h1.downs() == ['f']
    timing1 = h1.writer.state_snapshot()['policy_timing']
    assert timing1['chunk_outcome'] == 'started'
    assert timing1['first_chunk_press_ms'] == 1200
    assert timing1['prompt_gate']['status'] == 'present'
    assert timing1['prompt_gate']['checks'] == 1
    assert h1.detector.reference[1].prompt_gate.settled is True

    # Already-started chunk is NOT retroactively cancelled if prompt vanishes afterward.
    h1.step_frame(1230, frame=121, pixels=blank)
    h1.step_frame(1260, frame=122, pixels=blank)
    assert h1.writer.state_snapshot()['policy_timing']['chunk_outcome'] == 'started'
    assert h1.ep.short.receipts[p1].report()['dispatch']['timing']['chunk_outcome'] == 'started'

    # 2. Single blurry/missed frame followed by sharp prompt -> recovers and presses 'f'.
    h2 = _PromptHarness()
    h2.publish(
        Drive(view='pan', keys=[], chunk=F_CHUNK, chunk_prompt=ChunkPrompt(control='f')),
        source_frame=200,
        observed_ms=2000,
        source_pixels=f_visible,
    )
    h2.step_frame(2100, frame=210, pixels=f_blur)
    assert not h2.downs()
    assert h2.writer.state_snapshot()['policy_timing']['chunk_outcome'] == 'waiting_prompt'
    assert h2.writer.state_snapshot()['policy_timing']['prompt_gate']['absent_streak'] == 1

    h2.step_frame(2130, frame=211, pixels=f_visible)
    assert h2.downs() == ['f']
    timing2 = h2.writer.state_snapshot()['policy_timing']
    assert timing2['chunk_outcome'] == 'started'
    assert timing2['first_chunk_press_ms'] == 2130
    assert timing2['prompt_gate']['status'] == 'present'
    assert timing2['prompt_gate']['checks'] == 2
    assert timing2['prompt_gate']['absent_streak'] == 0
    assert 'first_absent_frame' not in timing2['prompt_gate']


def test_prompt_changed_to_different_keycap_skips_with_reobserve_receipt():
    """Target/prompt changing from [E] to [R] skips 'e', never auto-presses 'r', and requests re-observation."""
    e_img = _bgra_from_rgb(keycap('E'))
    r_img = _bgra_from_rgb(keycap('R'))

    h = _PromptHarness()
    h.publish(
        Drive(view='pan', keys=[], chunk=E_CHUNK, chunk_prompt=ChunkPrompt(control='e')),
        source_frame=100,
        observed_ms=1000,
        source_pixels=e_img,
    )
    h.step_frame(1100, frame=110, pixels=r_img)
    assert not h.downs()
    assert h.writer.state_snapshot()['policy_timing']['chunk_outcome'] == 'waiting_prompt'

    h.step_frame(1130, frame=111, pixels=r_img)
    assert not h.downs()
    snap = h.writer.state_snapshot()
    timing = snap['policy_timing']
    assert timing['chunk_outcome'] == 'skipped_prompt_changed'
    assert timing['prompt_gate']['status'] == 'changed'
    assert timing['prompt_gate']['changed_streak'] == 2
    assert timing['prompt_gate']['observed_controls'] == ['r']
    assert timing['skipped_chunk']['reason'] == 'prompt_changed'
    assert snap['chunk_waits'][-1]['state'] == 'skipped_prompt_changed'
    assert any(ev['kind'] == 'prompt_changed' and ev['urgent'] and ev['refresh_review']
               for ev in snap['visual_events'])


def test_undeclared_actions_exploration_and_movement_unaffected():
    """Undeclared chunks, exploration, and ordinary movement remain completely unaffected."""
    blank = _blank_bgra()
    e_img = _bgra_from_rgb(keycap('E'))

    h = _PromptHarness()
    # Ordinary exploration movement seeing [E] must NOT auto-press 'e'.
    h.publish(Drive(view='pan', keys=['w'], travel=True), source_frame=10, observed_ms=100, source_pixels=e_img)
    h.step_frame(200, frame=20, pixels=e_img)
    h.step_frame(230, frame=21, pixels=e_img)
    assert h.downs() == ['w']
    assert h.detector.reference[1] is None

    # Undeclared finite chunk on blank frame executes immediately with zero prompt gate.
    h.edges.clear()
    h.publish(Drive(view='pan', keys=[], chunk=E_CHUNK), source_frame=30, observed_ms=300, source_pixels=blank)
    h.step_frame(400, frame=40, pixels=blank)
    assert h.downs() == ['e']
    timing = h.writer.state_snapshot()['policy_timing']
    assert timing['chunk_outcome'] == 'started'
    assert 'prompt_gate' not in timing


def test_movement_with_stale_prompt_preserves_keys_and_triggers_reobserve():
    """Skipping a stale prompt-dependent chunk preserves policy movement keys and camera."""
    e_img = _bgra_from_rgb(keycap('E'))
    blank = _blank_bgra()

    h = _PromptHarness()
    h.publish(
        Drive(
            view='pan',
            keys=['w'],
            travel=True,
            chunk=E_CHUNK,
            chunk_prompt=ChunkPrompt(control='e'),
        ),
        source_frame=100,
        observed_ms=1000,
        source_pixels=e_img,
    )
    h.step_frame(1100, frame=110, pixels=blank)
    assert h.downs() == ['w']
    assert 'e' not in h.downs()

    h.step_frame(1130, frame=111, pixels=blank)
    assert 'w' in h.writer.down
    assert 'e' not in h.downs()
    snap = h.writer.state_snapshot()
    assert snap['policy_timing']['chunk_outcome'] == 'skipped_prompt_absent'
    assert any(ev['kind'] == 'prompt_absent' and ev['refresh_review'] for ev in snap['visual_events'])
    assert h.writer.awaiting_feedback_frame(1.140) is False


def test_missing_frames_unreadable_crops_and_duplicate_seq_never_fabricate_absence_or_press():
    """Missing frames, unreadable crops, and duplicate ticks never press blindly or fake confirmed absence."""
    e_img = _bgra_from_rgb(keycap('E'))
    blank = _blank_bgra()

    # 1. Direct PromptGateDetector: unreadable/tiny frames never increment absent_streak.
    gate = PromptGateDetector(ChunkPrompt(control='e'), area_size=(360, 180), source_frame=10)
    r1 = gate.observe(blank[:, :, :3], generation=1, frame=20)
    assert r1.status == 'verifying' and r1.checks == 1 and r1.absent_streak == 1
    r_missing = gate.observe(None, generation=1, frame=21)
    assert r_missing.status == 'verifying' and r_missing.checks == 1 and r_missing.absent_streak == 1
    assert r_missing.unreadable_frames == 1
    r_tiny = gate.observe(np.zeros((4, 4, 3), dtype=np.uint8), generation=1, frame=22)
    assert r_tiny.status == 'verifying' and r_tiny.checks == 1 and r_tiny.absent_streak == 1
    assert r_tiny.unreadable_frames == 2

    # 2. Missing prompt_gate reading (None) on scheduler ticks: stays waiting_prompt, zero press.
    h = _PromptHarness()
    p1 = h.publish(
        Drive(view='pan', keys=[], chunk=E_CHUNK, chunk_prompt=ChunkPrompt(control='e')),
        source_frame=100,
        observed_ms=1000,
        source_pixels=e_img,
    )
    h.step_signal(1100, frame=110, gen=p1, reading=None)
    h.step_signal(1110, frame=110, gen=p1, reading=None)
    h.step_signal(1130, frame=111, gen=p1, reading=None)
    assert not h.downs()
    assert h.writer.state_snapshot()['policy_timing']['chunk_outcome'] == 'waiting_prompt'

    # 3. Single absent frame + repeated 125Hz ticks on SAME signal.seq + frame gap (> LIVE_EDGE_MAX_AGE)
    #    before superseding policy -> never presses, never fakes skipped_prompt_absent.
    verifying = PromptGateReading(
        generation=p1, control='e', status='verifying', checks=1, absent_streak=1, changed_streak=0,
    )
    h.step_signal(1160, frame=112, gen=p1, reading=verifying)
    h.step_signal(1168, frame=112, gen=p1, reading=verifying)
    h.step_signal(1176, frame=112, gen=p1, reading=verifying)
    h.step_signal(1560, frame=112, gen=p1, reading=verifying, captured_ms=1160)
    assert not h.downs()
    assert h.writer.state_snapshot()['policy_timing']['chunk_outcome'] == 'waiting_prompt'

    # Superseding policy cleanly finalizes P1 as 'superseded' (not 'skipped_prompt_absent').
    p2 = h.publish(Drive(view='pan', keys=[]), source_frame=120, observed_ms=1580, source_pixels=blank)
    h.step_signal(1600, frame=125, gen=p2, reading=None)
    p1_timing = h.ep.short.receipts[p1].report()['dispatch']['timing']
    assert p1_timing['chunk_outcome'] == 'superseded'
    assert p1_timing['prompt_gate']['status'] == 'verifying'
    assert p1_timing['prompt_gate']['checks'] == 1

    # 4. chunk_wait_ms expires cleanly during missing frames without pressing.
    h2 = _PromptHarness()
    p_wait = h2.publish(
        Drive(view='pan', keys=[], chunk=E_CHUNK, chunk_prompt=ChunkPrompt(control='e'), chunk_wait_ms=50),
        source_frame=100,
        observed_ms=1000,
        source_pixels=e_img,
    )
    h2.step_signal(1100, frame=110, gen=p_wait, reading=None)
    h2.step_signal(1180, frame=115, gen=p_wait, reading=None)
    assert not h2.downs()
    assert h2.writer.state_snapshot()['chunk_waits'][-1]['state'] == 'expired'
    assert h2.writer.state_snapshot()['policy_timing']['chunk_outcome'] == 'expired'


def test_cross_generation_prompt_gate_isolation_and_receipt_immutability():
    """Readings from an older generation or <= source_frame never verify or skip a newer policy."""
    e_img = _bgra_from_rgb(keycap('E'))
    blank = _blank_bgra()

    h = _PromptHarness()
    p1 = h.publish(
        Drive(view='pan', keys=[], chunk=E_CHUNK, chunk_prompt=ChunkPrompt(control='e')),
        source_frame=100,
        observed_ms=1000,
        source_pixels=e_img,
    )
    h.step_frame(1100, frame=110, pixels=blank)
    assert h.writer.state_snapshot()['policy_timing']['chunk_outcome'] == 'waiting_prompt'
    p1_gate = h.detector.reference[1].prompt_gate

    # Publish P2 with its own prompt_gate — must NOT reuse P1's PromptGateDetector.
    p2 = h.publish(
        Drive(view='pan', keys=[], chunk=E_CHUNK, chunk_prompt=ChunkPrompt(control='e')),
        source_frame=150,
        observed_ms=1500,
        source_pixels=e_img,
    )
    assert h.detector.reference[1].prompt_gate is not p1_gate

    # Stale reading tagged with generation=p1 (even status='present' or 'absent') must be ignored by P2.
    stale_present = PromptGateReading(
        generation=p1, control='e', status='present', checks=1, absent_streak=0, changed_streak=0,
    )
    stale_absent = PromptGateReading(
        generation=p1, control='e', status='absent', checks=2, absent_streak=2, changed_streak=0,
    )
    h.step_signal(1600, frame=160, gen=p2, reading=stale_present)
    assert not h.downs()
    assert h.writer.state_snapshot()['policy_timing']['chunk_outcome'] == 'waiting_prompt'
    h.step_signal(1630, frame=161, gen=p2, reading=stale_absent)
    assert not h.downs()
    assert h.writer.state_snapshot()['policy_timing']['chunk_outcome'] == 'waiting_prompt'

    # Reading with frame <= source_frame (150) must also be ignored by P2.
    same_frame_present = PromptGateReading(
        generation=p2, control='e', status='present', checks=1, absent_streak=0, changed_streak=0,
    )
    h.step_signal(1650, frame=150, gen=p2, reading=same_frame_present)
    assert not h.downs()
    assert h.writer.state_snapshot()['policy_timing']['chunk_outcome'] == 'waiting_prompt'

    # Fresh reading for P2 on frame 165 > 150 verifies and starts P2 cleanly.
    fresh_present = PromptGateReading(
        generation=p2, control='e', status='present', checks=1, absent_streak=0, changed_streak=0,
    )
    h.step_signal(1680, frame=165, gen=p2, reading=fresh_present)
    assert h.downs() == ['e']
    assert h.writer.state_snapshot()['policy_timing']['chunk_outcome'] == 'started'

    # P1 receipt stays finalized as 'superseded' and never leaks P2's outcome.
    p1_receipt = h.ep.short.receipts[p1].report()['dispatch']['timing']
    p2_receipt = h.ep.short.receipts[p2].report()['dispatch']['timing']
    assert p1_receipt['chunk_outcome'] == 'superseded'
    assert p2_receipt['chunk_outcome'] == 'started'


def test_writer_tick_never_runs_image_work(monkeypatch):
    """Image scanning runs only on prepare/detect, never on writer.tick."""
    e_img = _bgra_from_rgb(keycap('E'))
    h = _PromptHarness()
    p1 = h.publish(
        Drive(view='pan', keys=[], chunk=E_CHUNK, chunk_prompt=ChunkPrompt(control='e')),
        source_frame=100,
        observed_ms=1000,
        source_pixels=e_img,
    )
    match, _ = h.detector.detect(e_img, frame_seq=120)
    assert match.prompt_gate is not None
    assert match.prompt_gate.checks == 1 and match.prompt_gate.status == 'present'

    def fail_on_writer(*args, **kwargs):
        raise AssertionError('Image processing must never execute on the writer thread!')

    monkeypatch.setattr(prompt_gate, 'scan_prompt_frame', fail_on_writer)
    monkeypatch.setattr(key_prompt, 'candidates', fail_on_writer)

    sig = _sig(120, 1.20, p1, match=match)
    h.now_ms = 1200
    with h.engine.condition:
        h.writer.tick(sig, 1, Tuning(), lambda: False)
    assert h.downs() == ['e']
