"""Tests for the closed-loop Analysis Engine <-> Reflex System self-diagnosis and hook adoption."""
from threading import Condition, Event
from time import monotonic, sleep
from types import SimpleNamespace as NS

import cv2
import numpy as np

from src.computer_use.fast_actor.learning.field_trials import DetectorBank
from src.computer_use.fast_actor.learning.incident_review import IncidentLearner, IncidentReview, _constrain_incident
from src.computer_use.fast_actor.learning.recording import Episode, Sample
from src.computer_use.fast_actor.learning.reflex_feedback import (
    HookProposal,
    apply_armed_hooks,
    format_reflex_diagnostics_prompt,
    register_hook_proposals,
)
from src.computer_use.fast_actor.learning.signal_discovery import discover_loss_bursts
from src.computer_use.realtime.color_cues import ColorCue, ColorOnsets
from src.computer_use.realtime.cue_diagnostics import merge_dispatch_skips
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive_contracts import Drive
from src.computer_use.realtime.policy import Box, inline_schema
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.trajectory import Motion
from tests.test_computer_use_temporal_objects import BAR, SIZE, scene


def _make_sample(frame: int, ms: int, bgr: np.ndarray, loss: Loss | None = None) -> Sample:
    ok, data = cv2.imencode('.jpg', bgr, [cv2.IMWRITE_JPEG_QUALITY, 92])
    assert ok
    return Sample(frame, ms, 1, data.tobytes(), 1.0 if loss is None else loss.after, loss,
                  Motion((0.0, 0.0, 1.0), ()), 0)


def test_cue_diagnostics_reports_gating_near_misses_and_dispatch_skips():
    cue = ColorCue(
        region=Box(x=0, y=0, width=100, height=100),
        hue=0, tolerance=20, min_saturation=120, min_value=140,
        pattern='area', rise=0.10, window_ms=200, during_gauge=True,
        control='d', hold_ms=120, cooldown_ms=500, priority=12,
    )
    onsets = ColorOnsets([cue], scale=1.0)
    dark = np.zeros((100, 100, 3), dtype=np.uint8)
    # 2 frames gated off because gauge is not visible.
    onsets.observe(dark, now=1.00, gauge_visible=False)
    onsets.observe(dark, now=1.05, gauge_visible=False)
    # Now gauge is visible: baseline dark, then a 6% red patch (near-miss: 0.06 >= 0.5*0.10 and < 0.10).
    onsets.observe(dark, now=1.10, gauge_visible=True)
    near_miss = dark.copy()
    near_miss[10:35, 10:34] = (0, 0, 230)  # 600 / 10000 = 0.06
    onsets.observe(near_miss, now=1.15, gauge_visible=True)
    # Then a 16% red patch triggers.
    big = dark.copy()
    big[10:50, 10:50] = (0, 0, 230)  # 1600 / 10000 = 0.16
    assert onsets.observe(big, now=1.20, gauge_visible=True) == 0

    diag = onsets.diagnostics()
    assert len(diag) == 1
    row = diag[0]
    assert row['frames'] == 5
    assert row['gated_gauge'] == 2
    assert row['near_misses'] == 1
    assert row['triggers'] == 1
    assert row['peak_delta'] >= 0.15

    merged = merge_dispatch_skips(diag, [
        dict(policy=1, frame=10, cue_index=0, triggered=True, state='finished'),
        dict(policy=1, frame=11, cue_index=0, triggered=False, state='cooldown'),
        dict(policy=1, frame=12, cue_index=0, triggered=False, state='lower_priority'),
        dict(policy=1, frame=13, cue_index=1, triggered=False, state='lower_priority', blocked_by_frame=10),
    ], policy=1)
    assert merged[0]['dispatched'] == 1
    assert merged[0]['blocked_cooldown'] == 1
    assert merged[0]['blocked_lower_priority'] == 1
    assert merged[0]['preempted_others'] == 1

    # Verify noisy_spam flags fire-hosing rise cues that hit repeated cooldowns and preempt other hooks.
    noisy = merge_dispatch_skips(
        (dict(index=0, hue=0, pattern='horizontal', edge='rise', threshold=0.02, control='d',
              frames=180, triggers=10),),
        [
            dict(policy=1, frame=20, cue_index=0, triggered=True, state='finished'),
            *[dict(policy=1, frame=21 + i, cue_index=0, triggered=False, state='cooldown') for i in range(5)],
            dict(policy=1, frame=28, cue_index=1, triggered=False, state='lower_priority', blocked_by_frame=20),
            dict(policy=1, frame=29, cue_index=2, triggered=False, state='lower_priority', blocked_by_frame=20),
        ],
        policy=1,
    )
    assert noisy[0]['preempted_others'] == 2
    assert noisy[0]['noisy_spam'] is True


def test_signal_discovery_finds_arbitrary_color_bursts_and_cross_checks_armed_cues():
    w, h = 320, 180
    base = np.full((h, w, 3), 30, dtype=np.uint8)
    samples = []
    # Pre-hit frames: baseline frames 1..4, bright blue-cyan burst on frames 6..7, loss on frame 10.
    for i in range(1, 11):
        img = base.copy()
        if i in (6, 7):
            # Bright blue flash in upper-center (BGR: high B, moderate G, low R -> hue ~215 deg).
            img[40:100, 110:210] = (240, 120, 20)
        loss = Loss(frame=10, at_ms=1000, confirmed_ms=1020, before=1.0, after=0.7) if i == 10 else None
        samples.append(_make_sample(i, i * 100, img, loss=loss))

    # Case 1: No armed cues -> burst reported as unmonitored (armed_match=None).
    bursts = discover_loss_bursts(samples, samples[-1].loss, viewport_size=(1280, 720), cue_diagnostics=())
    assert bursts, 'expected blue pre-loss burst to be discovered automatically'
    b = bursts[0]
    assert 195 <= b['hue'] <= 235
    assert 250 <= b['lead_ms'] <= 450
    assert b['armed_match'] is None
    assert b['rise_delta'] > 0.05

    # Case 2: Armed blue cue exists but was gated off by during_gauge=True -> diagnosis flags gated_gauge!
    armed_diag = (dict(
        index=0, hue=218, pattern='area', edge='rise', threshold=0.05, control='mouse_right',
        region=[300, 100, 680, 320], during_gauge=True, frames=50, gated_gauge=50, triggers=0, peak_delta=0.0,
    ),)
    bursts2 = discover_loss_bursts(samples, samples[-1].loss, viewport_size=(1280, 720), cue_diagnostics=armed_diag)
    assert bursts2[0]['armed_match']['cue_index'] == 0
    assert 'gated_gauge=50' in bursts2[0]['armed_match']['diagnosis']


def test_hook_proposal_registration_authorization_and_clean_replacement():
    old_red = ColorCue(
        region=Box(x=310, y=125, width=640, height=340), hue=0, rise=0.003, window_ms=120,
        during_gauge=True, control='d', hold_ms=400, cooldown_ms=900, priority=12,
    )
    hp_bar = ColorCue(
        region=Box(x=128, y=623, width=185, height=12), hue=0, tolerance=180,
        min_saturation=0, max_saturation=92, min_value=145, pattern='left_bar',
        below=0.65, control='r', hold_ms=150, cooldown_ms=1500, priority=10,
    )
    valid = HookProposal(
        action='tune', reason='red cue was gated by during_gauge', replaces_index=0,
        hue=2, tolerance=20, min_saturation=110, min_value=150, pattern='area',
        region=Box(x=280, y=110, width=700, height=360), edge='rise', threshold=0.002,
        window_ms=120, during_gauge=False, control='d', companion='shift', hold_ms=350,
        cooldown_ms=900, priority=12,
    )
    unauthorized = valid.model_copy(update=dict(control='f12'))

    signals = {}
    added = register_hook_proposals(signals, [valid, unauthorized], (1280, 720), {'w', 'a', 's', 'd', 'shift', 'r'})
    assert len(added) == 1
    sid = added[0]['signal_id']
    assert sid in signals

    base_drive = Drive(view='pan', keys=['w'], cues=[old_red, hp_bar])
    scope = NS(area=Box(x=0, y=0, width=1280, height=720), controls={'w', 'a', 's', 'd', 'shift', 'r'})
    updated = apply_armed_hooks(signals, [sid], [old_red, hp_bar], base_drive, STANDARD, scope)
    # Old gated red cue at index 0 is replaced cleanly while hp_bar is preserved.
    assert len(updated.cues) == 2
    assert updated.cues[0].during_gauge is False
    assert updated.cues[0].control == 'd'
    assert updated.cues[0].follow_up[0].control == 'shift'
    assert updated.cues[1] == hp_bar

    from collections import deque
    prompt = format_reflex_diagnostics_prompt([dict(index=0, gated_gauge=12)], deque([dict(hue=0, lead_ms=300)]), added)
    assert 'gated_gauge' in prompt and 'arm_now' in prompt and 'color bursts' in prompt


def test_incident_learner_delivers_hook_proposals_mid_fight_with_strict_schema():
    # Verify OpenAI strict schema builds cleanly with _constrain_incident.
    schema = IncidentReview.model_json_schema()
    e = Episode(SIZE, BAR, (), frozenset(), {'w', 'd', 'shift', 'mouse_right'})
    for i in range(110):
        rec = e.sample(i, i * 65, scene(i, x=60, damage=True), 1)
        e.incidents.observe(e, rec)
    # Loss at frame 60 + 1600ms (~25 frames) => incident cuts promptly before frame 110!
    assert len(e.incidents.ready) == 1
    clip = e.incidents.ready[0]
    frames = {s.frame for s in clip.samples}
    _constrain_incident(frames, clip, {'w', 'd', 'shift', 'mouse_right'})(schema)
    assert set(schema['required']) == set(schema['properties'])
    hp = schema['$defs']['HookProposal']
    assert set(hp['required']) == set(hp['properties'])
    assert hp['properties']['control']['enum'] == ['d', 'mouse_right', 'shift', 'w']

    class StubClient:
        def __init__(self):
            self.seen_context = None

        def structured_review(self, name, schema_cls, *args, **kwargs):
            self.seen_context = kwargs.get('prompt_text', '')
            return IncidentReview(
                state='danger', evidence_frame=60, evidence='red burst before hit',
                response_effect='no dodge', next_test='arm ungated red hook', verify='dodge fires',
                designs=[],
                hook_proposals=[HookProposal(
                    action='add', reason='unmonitored flash before loss',
                    hue=0, region=Box(x=10, y=10, width=80, height=60),
                    edge='rise', threshold=0.003, during_gauge=False,
                    control='d', companion='shift', hold_ms=300,
                )],
            )

        def close(self):
            pass

    client = StubClient()
    worker = IncidentLearner(lambda: client, Event(), 'defeat boss')
    cond, bank = Condition(), DetectorBank()
    worker.consult(e, cond, bank, 2, {})
    deadline = monotonic() + 3
    while monotonic() < deadline:
        with worker.lock:
            if not worker.active:
                break
        sleep(0.01)
    worker.consult(e, cond, bank, 3, {})
    assert len(worker.latest_proposals) == 1
    assert worker.latest_proposals[0].control == 'd'
    assert worker.latest_proposals[0].companion == 'shift'
    assert 'cue_diagnostics' in client.seen_context
    worker.close()


def test_compact_midfight_filmstrip_respects_max_frames_and_keeps_burst_and_loss():
    from dataclasses import replace
    from src.computer_use.fast_actor.learning.review import select_frames

    e = Episode(SIZE, BAR, (), frozenset(), {'w', 'd'})
    for i in range(110):
        rec = e.sample(i, i * 65, scene(i, x=60, damage=True), 1)
        e.incidents.observe(e, rec)
    clip = replace(e.incidents.ready[0], bursts=(dict(loss_frame=60, frame=52, lead_ms=520, hue=0),))
    picked = select_frames(clip, max_frames=10)
    picked_ids = {s.frame for s in picked}
    assert len(picked) <= 10
    assert 60 in picked_ids and 52 in picked_ids


def test_incident_close_with_grace_retains_inflight_learning_and_receipt_keeps_cue_diagnostics():
    from src.computer_use.fast_actor.learning.receipt import local_timing
    from src.computer_use.fast_actor.learning.strategy import Strategy

    assert local_timing({'cue_diagnostics': [{'index': 0, 'gated_gauge': 3}]})['cue_diagnostics'] == [
        {'index': 0, 'gated_gauge': 3}
    ]

    e = Episode(SIZE, BAR, (), frozenset(), {'w', 'd'})
    for i in range(110):
        rec = e.sample(i, i * 65, scene(i, x=60, damage=True), 1)
        e.incidents.observe(e, rec)

    class SlowClient:
        def structured_review(self, name, schema_cls, *args, **kwargs):
            sleep(0.08)
            return IncidentReview(
                state='danger', evidence_frame=60, evidence='hit',
                response_effect='none', next_test='add hook', verify='fires',
                designs=[], hook_proposals=[],
            )

        def close(self):
            pass

    worker = IncidentLearner(lambda: SlowClient(), Event(), 'goal')
    strategy = Strategy()
    worker.consult(e, Condition(), strategy.detectors, 2, {})
    events = worker.close(grace_sec=2.0)
    assert events[0]['status'] == 'undelivered'
    worker.collect_after_play(e, strategy)
    assert events[0]['status'] == 'post_play'
    assert len(strategy.incidents) == 1
