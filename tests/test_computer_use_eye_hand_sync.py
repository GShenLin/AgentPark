"""Unit tests for calibrated visual aiming (aim_x / turn_deg), turn-before-walk sync, and frame diagnostics."""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.computer_use.fast_actor.live_diagnostics import LiveFrameRecorder, MAX_ROUND_DIRS
from src.computer_use.realtime.camera_motion import resolve_camera_intent
from src.computer_use.realtime.camera_servo import SensitivityCalibrator
from src.computer_use.realtime.drive import DriveMatch, DriveScheduler
from src.computer_use.realtime.drive_contracts import Drive
from src.computer_use.realtime.policy import Box, Signal, Tuning


AREA = Box(x=0, y=0, width=1280, height=720)


def test_drive_validation_for_aim_x_and_turn_deg():
    d1 = Drive(view='pan', keys=['w'], travel=True, aim_x=320)
    assert d1.aim_x == 320 and d1.turn_end_ms == 450
    assert d1.review_delay_ms == 700  # max(500, turn_end_ms + 250)

    d2 = Drive(view='pan', keys=['w'], travel=True, turn_deg=-90)
    assert d2.turn_deg == -90

    with pytest.raises(ValidationError):
        Drive(view='pan', keys=['w'], aim_x=320, turn_deg=-45)
    with pytest.raises(ValidationError):
        Drive(view='pan', keys=['w'], aim_x=320, yaw=400)
    with pytest.raises(ValidationError):
        Drive(view='search', keys=[], aim_x=320)


def test_resolve_camera_intent_calibrates_aim_x_and_turn_deg():
    # Exact optical-flow calibration: 300 counts moves edge-of-viewport to center.
    gentle = Drive(view='pan', keys=['w'], travel=True, aim_x=768)  # +0.20 half-width -> +60 counts (~9 deg)
    res_g, align_g = resolve_camera_intent(gentle, viewport_width=1280, counts_per_half=300.0, counts_per_revolution=2400)
    assert res_g.aim_x is None
    assert round(res_g.yaw * res_g.pan_ms / 1000.0) in range(56, 64)
    assert align_g == 0.0  # Gentle nudge (<25 deg) keeps W held continuously!

    # Sharp visual turn to far-left opening (x=64 -> -0.90 half-width -> -270 counts = -40.5 deg)
    sharp = Drive(view='pan', keys=['w'], travel=True, aim_x=64)
    res_s, align_s = resolve_camera_intent(sharp, viewport_width=1280, counts_per_half=300.0, counts_per_revolution=2400)
    assert round(res_s.yaw * res_s.pan_ms / 1000.0) in range(-278, -262)
    assert 0.12 <= align_s <= 0.36  # Pivots first before engaging W!

    # Off-screen angle turn (-90 deg with cpr=2080 -> -520 counts)
    offscreen = Drive(view='pan', keys=['w'], travel=True, turn_deg=-90)
    res_o, align_o = resolve_camera_intent(offscreen, viewport_width=1280, counts_per_revolution=2080)
    assert round(res_o.yaw * res_o.pan_ms / 1000.0) in range(-535, -505)
    assert 0.25 <= align_o <= 0.36


def test_drive_scheduler_pivots_before_walking_on_sharp_turn_and_glides_on_gentle_aim():
    now = [1.0]
    key_events: list[tuple[float, str, bool]] = []
    turns: list[tuple[float, int, int]] = []

    device = SimpleNamespace(
        verify_reflex=lambda *a: True,
        reflex_edge=lambda k, down: key_events.append((round(now[0], 3), k, down)),
        check=lambda: None,
        relative=lambda dx, dy: turns.append((round(now[0], 3), dx, dy)),
    )
    scheduler = DriveScheduler(
        device,
        SimpleNamespace(dispatched=lambda *a: None),
        0.0,
        SimpleNamespace(max_ms=None, area=AREA, controls=('w', 'a', 's', 'd', 'move_relative')),
        clock=lambda: now[0],
    )
    tuning = Tuning(threshold=0.78)

    def sig(seq, gen, t):
        return Signal(
            revision=1, seq=seq, captured=t, arrived=t, since=1.0, streak=2,
            match=DriveMatch(
                score=0.95, x=4, y=4, scale=1.0, anchor_score=0.95,
                generation=gen, offset=None, counts_per_revolution=2080,
            ),
            controls=(),
        )

    # 1) Sharp turn (+60 deg) + forward travel -> camera turns first, W engages only after pivot gate!
    scheduler.pending = (1, Drive(view='pan', keys=['w'], travel=True, turn_deg=60))
    scheduler.tick(sig(1, 1, 1.00), 1, tuning, lambda: False)
    now[0] = 1.04
    scheduler.tick(sig(2, 1, 1.04), 1, tuning, lambda: False)
    assert len(turns) >= 1 and turns[0][1] > 0  # Turning right!
    assert not any(k == 'w' and down for _, k, down in key_events)  # W withheld during initial pivot!

    # After pivot gate (~0.20s for 60 deg), W engages cleanly into the new heading!
    now[0] = 1.30
    scheduler.tick(sig(3, 1, 1.30), 1, tuning, lambda: False)
    assert any(k == 'w' and down for _, k, down in key_events)

    # 2) Gentle steering aim_x (720 on 1280px = +0.125 half-width ~ 6 deg) -> W stays held with 0ms pause!
    key_events.clear()
    now[0] = 1.40
    scheduler.pending = (2, Drive(view='pan', keys=['w'], travel=True, aim_x=720))
    scheduler.tick(sig(4, 2, 1.40), 1, tuning, lambda: False)
    assert not any(k == 'w' and not down for _, k, down in key_events)  # Never released W!


def test_sensitivity_calibrator_tracks_counts_per_half_and_frame_recorder_prunes(tmp_path):
    cal = SensitivityCalibrator()
    cal.record_turn(150, 1.00)
    # Mid-turn flow frames arrive with render latency; must NOT divide prematurely before settle tail!
    assert cal.observe_flow(-0.20, 1.05, counts_per_revolution=2080) is None
    assert cal.observe_flow(-0.30, 1.10, counts_per_revolution=2080) is None
    # Once >= 0.14s after last dx, full settled turn (150 / 0.50 = 300 counts/half) calibrates accurately!
    assert cal.observe_flow(0.0, 1.15, counts_per_revolution=2080) is not None
    assert cal.counts_per_half is not None
    assert 295.0 <= cal.counts_per_half <= 305.0

    # A physically impossible outlier (e.g. blocked camera giving 1000 counts/half when cpr=2080) is rejected!
    cal.record_turn(200, 2.00)
    cal.observe_flow(-0.20, 2.08, counts_per_revolution=2080)
    assert cal.observe_flow(0.0, 2.16, counts_per_revolution=2080) is None
    assert 295.0 <= cal.counts_per_half <= 305.0

    # resolve_camera_intent also clamps stale/unreasonable cph against cpr physical FOV bounds.
    clamped, _ = resolve_camera_intent(
        Drive(view='pan', keys=['w'], travel=True, aim_x=1280),
        viewport_width=1280, counts_per_half=1200.0, counts_per_revolution=2080,
    )
    assert round(clamped.yaw * clamped.pan_ms / 1000.0) <= 385

    b64 = base64.b64encode(b'\xff\xd8\xff\xd9').decode('ascii')
    last = None
    for i in range(MAX_ROUND_DIRS + 2):
        rec = LiveFrameRecorder(tmp_path, label=f'r{i}')
        rec.record(
            frame_seq=i + 1, at_ms=100, b64_jpeg=b64, decision_kind='drive',
            summary='step', state={'dispatched': ['w'], 'relative_counts': [120, 0]},
            raw_drive=Drive(view='pan', keys=['w'], travel=True, aim_x=320),
            inference_ms=1200, viewport=(1280, 720),
        )
        last = rec
    dirs = [p for p in (tmp_path / 'frames').iterdir() if p.is_dir()]
    assert len(dirs) == MAX_ROUND_DIRS
    idx = json.loads((last.dir / 'index.json').read_text(encoding='utf-8'))
    assert len(idx['frames']) == 1 and idx['frames'][0]['drive']['aim_x'] == 320


def test_traversal_disarms_key_prompt_hijack_while_combat_rearms_it():
    from src.computer_use.fast_actor.learning.attempt import Attempt
    from src.computer_use.fast_actor.live import Decision
    from src.computer_use.realtime.short_horizon import ShortHorizon
    from src.computer_use.realtime.directions import STANDARD

    attempt = Attempt.__new__(Attempt)
    attempt.current = SimpleNamespace(
        receipt=SimpleNamespace(decision=1, source=None),
        frame=1,
        player_assisted=False,
        player_actions=None,
        actor_actions=None,
        withheld=None,
        captured=0.0,
    )
    attempt.published_cues = {}
    attempt.directions = STANDARD
    attempt.last_view_ms = 0
    attempt.strategy = SimpleNamespace(default_guard=None, detectors=SimpleNamespace(motor=SimpleNamespace(install_counter=lambda *a: None)))
    attempt.pending_counters = {}
    attempt.advisor = None
    attempt.selections = []
    attempt.effects = None
    attempt.course = None
    attempt.navigator = None
    attempt.episode = SimpleNamespace(
        short=ShortHorizon(frozenset(), {'w', 'e', 'f', 'mouse_right'}, None),
        clock=SimpleNamespace(moves={}),
    )

    # 1) Non-combat travel=True -> allow_prompt MUST be False so roadside shrine [E] cannot hijack into a menu!
    travel_dec = Decision(kind='drive', summary='walk past shrine', drive=Drive(view='pan', keys=['w'], travel=True))
    attempt.commit(travel_dec, 1, None, measuring=False)
    assert attempt.episode.short.allow_prompt is False

    # 2) Combat / measuring (or non-travel) -> allow_prompt MUST be True for any combat QTE/finisher key!
    attempt.commit(travel_dec, 2, None, measuring=True)
    assert attempt.episode.short.allow_prompt is True

    combat_dec = Decision(kind='drive', summary='engage enemy', drive=Drive(view='pan', keys=['w'], travel=False))
    attempt.commit(combat_dec, 3, None, measuring=False)
    assert attempt.episode.short.allow_prompt is True


def test_macro_stillness_ignores_fast_scene_change_and_standby_guard_arms_on_measuring():
    import numpy as np
    from src.computer_use.realtime.camera_servo import CombatTelemetryAnalyzer
    from src.computer_use.realtime.move_clock import GuardPlan
    from src.computer_use.realtime.short_horizon import ShortHorizon

    # 1) Fast forward motion with repeating texture where 1.2s macro frame differs visually -> NOT stuck!
    t = [1.0]
    analyzer = CombatTelemetryAnalyzer(stuck_detection=True, clock=lambda: t[0])
    h, w = 108, 192
    # Frame 0: dark left, bright right + repeating horizontal stripes (simulating stairs)
    base = np.zeros((h, w, 3), dtype=np.uint8)
    for y in range(0, h, 8):
        base[y:y + 4, :] = 140
    base[:, w // 2:] = np.clip(base[:, w // 2:].astype(np.int16) + 50, 0, 255).astype(np.uint8)
    # Feed progressive forward zoom/scroll over 1.3s so 0.45s has real flow and 1.2s scene differs cleanly.
    for i in range(45):
        t[0] = 1.0 + i * 0.03
        # Scroll vertically + shift brightness/pattern significantly over time
        img = np.roll(base, shift=i * 3, axis=0)
        img = np.roll(img, shift=i * 2, axis=1)
        reading = analyzer.observe_frame(img, moving=True)
    assert reading.stuck is False

    # 2) ShortHorizon arms standby_guard immediately when measuring=True and allow_experiment=True.
    standby = GuardPlan(control='mouse_right', hold_ms=360, earliest_ms=280, latest_ms=60, interrupt=True)
    short = ShortHorizon(frozenset(), {'mouse_right', 'w'}, None)
    short.standby_guard = standby
    short.publish(1, None, guard=None, allow_experiment=True, measuring=True)
    assert short.guard == standby and short.measured_guard is True


def test_rapid_cue_reactions_cancel_review_at_most_once_per_policy():
    from src.computer_use.realtime.color_cues import ColorCue, CueEdge

    now = [1.0]
    key_events: list[tuple[str, bool]] = []
    device = SimpleNamespace(
        verify_reflex=lambda *a: True,
        reflex_edge=lambda k, down: key_events.append((k, down)),
        check=lambda: None,
        relative=lambda dx, dy: None,
    )
    scheduler = DriveScheduler(
        device,
        SimpleNamespace(dispatched=lambda *a: None),
        0.0,
        SimpleNamespace(max_ms=None, area=AREA, controls=('w', 'mouse_right', 'move_relative')),
        clock=lambda: now[0],
    )
    tuning = Tuning(threshold=0.78)
    cue = ColorCue(
        region=Box(x=100, y=100, width=200, height=200), hue=215, rise=0.01,
        control='mouse_right', hold_ms=120, cooldown_ms=200, priority=10, refresh_review=True,
    )
    scheduler.pending = (1, Drive(view='pan', keys=['w'], cues=[cue]))

    def make_sig(seq, t, edges=()):
        return Signal(
            revision=1, seq=seq, captured=t, arrived=t, since=1.0, streak=2,
            match=DriveMatch(score=0.95, x=4, y=4, scale=1.0, anchor_score=0.95, generation=1, offset=None, cue_edges=edges),
            controls=(),
        )

    scheduler.tick(make_sig(1, 1.00), 1, tuning, lambda: False)
    first_review = scheduler.visual.review
    assert not first_review.is_set()

    # 1st cue trigger -> fires 125Hz reflex AND refreshes review once.
    now[0] = 1.05
    scheduler.tick(make_sig(2, 1.05, edges=(CueEdge(0),)), 1, tuning, lambda: False)
    assert first_review.is_set()
    second_review = scheduler.visual.review
    assert not second_review.is_set()

    # Let 1st cue finish cleanly (hold_ms=120 -> ends at 1.17), then fire 2nd cue after cooldown (200ms).
    now[0] = 1.20
    scheduler.tick(make_sig(3, 1.20, edges=()), 1, tuning, lambda: False)
    now[0] = 1.40
    scheduler.tick(make_sig(4, 1.40, edges=(CueEdge(0),)), 1, tuning, lambda: False)
    assert not second_review.is_set()
    assert key_events.count(('mouse_right', True)) == 2


def test_track_loss_caps_sweep_and_never_drops_combat_chunk_attacks():
    from src.computer_use.realtime.action_space import ActionChunk, ChunkAction

    now = [1.0]
    key_events: list[tuple[str, bool]] = []
    turns: list[int] = []
    device = SimpleNamespace(
        verify_reflex=lambda *a: True,
        reflex_edge=lambda k, down: key_events.append((k, down)),
        check=lambda: None,
        relative=lambda dx, dy: turns.append(dx),
    )
    scheduler = DriveScheduler(
        device,
        SimpleNamespace(dispatched=lambda *a: None),
        0.0,
        SimpleNamespace(max_ms=None, area=AREA, controls=('w', 'mouse_left', 'mouse_right', 'move_relative')),
        clock=lambda: now[0],
    )
    tuning = Tuning(threshold=0.78)

    def sig(seq, gen, t, offset):
        return Signal(
            revision=1, seq=seq, captured=t, arrived=t, since=1.0, streak=2,
            match=DriveMatch(
                score=0.95, x=4, y=4, scale=1.0, anchor_score=0.95,
                generation=gen, offset=offset, counts_per_revolution=2080,
            ),
            controls=(),
        )

    # 1) Plain track loss (no combat chunk): sweep caps near search_step (~520 counts = 90 deg), never 7000 counts!
    scheduler.pending = (1, Drive(view='track', keys=[], target=Box(x=100, y=100, width=40, height=40)))
    for i in range(60):
        now[0] = 1.0 + i * 0.02
        scheduler.tick(sig(i + 1, 1, now[0], offset=None), 1, tuning, lambda: False)
    assert 400 <= abs(sum(turns)) <= 560

    # 2) Combat chunk during track with template loss (offset=None): ZERO camera helicopter spin AND mouse_left fires!
    turns.clear()
    key_events.clear()
    chunk = ActionChunk(steps=[ChunkAction(control='mouse_left', at_ms=0, duration_ms=80)])
    scheduler.pending = (2, Drive(view='track', keys=[], target=Box(x=100, y=100, width=40, height=40), chunk=chunk))
    for i in range(10):
        now[0] = 2.5 + i * 0.02
        scheduler.tick(sig(100 + i, 2, now[0], offset=None), 1, tuning, lambda: False)
    assert turns == []
    assert ('mouse_left', True) in key_events


def test_counts_per_half_persists_in_archive_and_seeds_drive_scheduler(tmp_path):
    from src.computer_use.fast_actor.learning.archive import Archive
    from src.computer_use.fast_actor.learning.strategy import Strategy

    archive = Archive(tmp_path, 'test-app')
    strategy = Strategy()
    strategy.counts_per_revolution = 2079
    strategy.counts_per_half = 365
    archive.save(strategy)

    reloaded = Strategy()
    archive.restore(reloaded)
    assert reloaded.counts_per_revolution == 2079
    assert reloaded.counts_per_half == 365

    device = SimpleNamespace(
        verify_reflex=lambda *a: True,
        reflex_edge=lambda *a: None,
        check=lambda: None,
        relative=lambda dx, dy: None,
    )
    scheduler = DriveScheduler(
        device,
        SimpleNamespace(dispatched=lambda *a: None),
        0.0,
        SimpleNamespace(max_ms=None, area=AREA, controls=('w', 'move_relative')),
        initial_counts_per_half=reloaded.counts_per_half,
    )
    assert scheduler.calibrator.counts_per_half == 365.0


def test_sharp_turn_align_withholds_sprint_shift_and_combat_skips_cph_calibration():
    from src.computer_use.realtime.action_space import ActionChunk, ChunkAction

    now = [1.0]
    key_events: list[tuple[str, bool]] = []
    device = SimpleNamespace(
        verify_reflex=lambda *a: True,
        reflex_edge=lambda k, down: key_events.append((k, down)),
        check=lambda: None,
        relative=lambda dx, dy: None,
    )
    scheduler = DriveScheduler(
        device,
        SimpleNamespace(dispatched=lambda *a: None),
        0.0,
        SimpleNamespace(max_ms=None, area=AREA, controls=('w', 'shift', 'mouse_left', 'move_relative')),
        clock=lambda: now[0],
        initial_counts_per_half=350.0,
    )
    tuning = Tuning(threshold=0.78)

    def sig(seq, gen, t, flow=0.0):
        return Signal(
            revision=1, seq=seq, captured=t, arrived=t, since=1.0, streak=2,
            match=DriveMatch(
                score=0.95, x=4, y=4, scale=1.0, anchor_score=0.95,
                generation=gen, offset=None, counts_per_revolution=2080, flow_dx_norm=flow,
            ),
            controls=(),
        )

    # 1) Sharp turn (aim_x=1180 -> ~42 deg) with keys=['w', 'shift']: MUST withhold BOTH 'w' and 'shift' while pivoting!
    scheduler.pending = (1, Drive(view='pan', keys=['w', 'shift'], travel=True, aim_x=1180))
    scheduler.tick(sig(1, 1, 1.0), 1, tuning, lambda: False)
    assert scheduler.down == set()
    assert ('shift', True) not in key_events and ('w', True) not in key_events

    # Once pivot finishes (> _turn_align_sec), BOTH 'w' and 'shift' engage cleanly.
    now[0] = 1.45
    scheduler.tick(sig(2, 1, 1.45), 1, tuning, lambda: False)
    assert scheduler.down == {'w', 'shift'}

    # 2) Combat chunk with parallax flow must NEVER corrupt calibrated counts_per_half.
    chunk = ActionChunk(steps=[ChunkAction(control='mouse_left', at_ms=0, duration_ms=80)])
    scheduler.pending = (2, Drive(view='pan', keys=['w'], travel=False, chunk=chunk))
    now[0] = 2.0
    scheduler.tick(sig(3, 2, 2.0, flow=0.45), 1, tuning, lambda: False)
    scheduler.calibrator.record_turn(100, 2.0)
    now[0] = 2.25
    scheduler.tick(sig(4, 2, 2.25, flow=0.95), 1, tuning, lambda: False)
    assert scheduler.calibrator.counts_per_half == 350.0




