"""Offline event-barrier regressions for dual-move pre-lock per-generation experiment permission continuity."""
from __future__ import annotations

import base64
from functools import lru_cache
from threading import Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.move_clock import GuardPlan
from src.computer_use.realtime.policy import Signal, Tuning
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.visual_pattern import Rectangle
from tests.test_computer_use_combat_intent_and_retirement import _make_attempt
from tests.test_computer_use_combat_observation_live import _live_harness
from tests.test_computer_use_move_clock import Clip, MotorMemory, NOTE, Sample, fingerprint

CONTROLS = ['w', 'a', 's', 'd', 'f']
GUARD = GuardPlan(control='f', hold_ms=150, earliest_ms=180, latest_ms=60, interrupt=True)


@lru_cache()
def _dual_clip(shift: int = 0) -> Clip:
    rng = np.random.default_rng(29)
    frames = []
    for i in range(40):
        img = rng.integers(0, 20, (112, 192, 3), dtype=np.uint8)
        for x, first in [(16 + shift, 9), (108 + shift, 12)]:
            if first <= i <= first + 6:
                img[22:90, x:x + 64] = rng.integers(10, 250, (68, 64, 3), dtype=np.uint8)
        frames.append(Sample(i, i * 40, 1, cv2.imencode('.jpg', img)[1].tobytes(), None, None, None, 0))
    return Clip(tuple(frames), (), (), ())


@lru_cache()
def _dual_moves() -> MotorMemory:
    raw = _dual_clip(0)
    motor = MotorMemory()
    notes = [
        NOTE.model_copy(update=dict(
            name=name, windup=windup, contact=contact,
            box=Rectangle(left=round(1000 * left / 192), top=200, right=round(1000 * (left + 64) / 192), bottom=800),
        ))
        for name, windup, contact, left in [('left', 15, 21, 16), ('right', 18, 26, 108)]
    ]
    res = motor.advance(raw, notes, fingerprint(raw))
    assert [r['status'] for r in res] == ['shadow', 'shadow']
    return motor


def _run_dual_move_prelock_case(
    order: str,
    *,
    first: bool = True,
    authorized: bool = True,
    source: int = 116,
    shift: int = -4,
) -> dict:
    """Pause the previous frame off-lock so G2 publishes before Episode.observe locks G1's frame."""
    go, stop, submitted, gate, release = Event(), Event(), Event(), Event(), Event()
    published = {1: Event(), 2: Event()}
    pubs, calls, edge_log = [], [], []
    samples: dict[int, dict] = {}
    reads: list[dict] = []

    def on_publish(gen: int, patch) -> None:
        if patch is not None:
            pubs.append((gen, writer.pending_source, writer.pending_obs_dependency))
            published[gen].set()

    writer, edges, eng, det, view, _ = _live_harness(CONTROLS, on_publish)
    eng.token = NS(trigger=lambda *_: stop.set())
    attempt = _make_attempt(STANDARD, CONTROLS, GUARD)
    moves = _dual_moves().model_copy(deep=True).moves
    ep = attempt.episode = Episode((192, 112), None, (), frozenset(), CONTROLS, moves=moves)
    short = writer.short = ep.short
    short.standby_guard = GUARD
    attempt.prompt = lambda frame, *a, **kw: (setattr(attempt, 'last_view_ms', round((frame.captured - writer.origin) * 1000)), ('', {}))[1]

    frame_map = {100 + i: s for i, s in enumerate(_dual_clip(shift).samples)}
    pixels = {f: s.decode() for f, s in frame_map.items()}
    view.live_image = lambda frame: (f'f{frame.seq}', 'image/jpeg', base64.b64encode(frame_map[frame.seq].jpeg).decode('ascii'))

    orig_trail = ep.trails.observe
    def trail(img, *a, **kw):
        res = orig_trail(img, *a, **kw)
        if img is pixels[source - 1] and order == 'pre':
            gate.set()
            assert go.wait(4.0)
        return res
    ep.trails.observe = trail

    def viewport(img):
        if img is pixels[source]:
            reads.append(dict(active=writer.generation, short=short.generation))
            if order == 'offlock':
                gate.set()
                assert go.wait(4.0)
        return img
    det.viewport = det.prompt_viewport = viewport

    def decide_live(**kw):
        calls.append(kw['images'][-1][0])
        if len(calls) == 1:
            return Decision(kind='drive', summary='first', guard=GUARD if first else None,
                            drive=Drive(view='pan', keys=['a'], travel=True, review_ms=(source - 101) * 40 - 14))
        if len(calls) == 2:
            submitted.set()
            assert release.wait(4.0)
            return Decision(kind='drive', summary='second', guard=GUARD if authorized else None,
                            drive=Drive(view='pan', keys=['w'], travel=True, review_ms=3000))
        return Decision(kind='blocked', summary='done')

    live = LivePlan(view, NS(decide_live=decide_live), 'offline', [], budget=6, trace=[], hud=None)
    live.attempt = attempt
    main = Thread(target=live._worker, args=(eng, det), daemon=True)
    reader = Thread(target=ep.observe, args=(eng, det), daemon=True)
    start = perf_counter() + 0.05
    writer.origin = eng.origin = start - 0.100

    def wait_sample(seq: int) -> None:
        deadline = perf_counter() + 3.0
        while perf_counter() < deadline:
            with eng.condition:
                if ep.latest is not None and ep.latest.sample.frame == seq:
                    samples[seq] = dict(experimenting=ep.clock.experimenting, next_probe=ep.clock.next_probe)
                    return
            Event().wait(0.001)
        raise AssertionError((seq, calls, live.failure))

    def push(seq: int, wait: bool = True) -> None:
        t = start + (seq - 100) * 0.040
        with eng.condition:
            before = len(edges)
            writer.clock = lambda: t
            match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=det.generation, offset=None)
            sig = Signal(revision=1, seq=seq, captured=t, arrived=t, since=writer.origin, streak=2, match=match, controls=())
            eng.latest_frame = Frame(seq=seq, captured=t, arrived=t, pixels=pixels[seq])
            eng.signal = sig
            writer.tick(sig, 1, Tuning(), lambda: False)
            edge_log.extend((seq, k, d) for k, d in edges[before:])
            eng.condition.notify_all()
        if wait:
            wait_sample(seq)

    def allow() -> None:
        assert submitted.wait(3.0), (calls, live.failure)
        release.set()
        assert published[2].wait(3.0), (calls, live.failure)

    reader.start()
    main.start()
    try:
        push(100)
        assert published[1].wait(3.0), (calls, live.failure)
        for seq in range(101, source):
            push(seq)
        if order == 'pre':
            assert gate.wait(3.0)
        push(source, wait=False)
        if order == 'offlock':
            assert gate.wait(3.0)
        if order != 'sample':
            allow()
        go.set()
        wait_sample(source)
        if order == 'sample':
            allow()
        for seq in range(source + 1, 132):
            push(seq)
        assert live.failure is None and pubs[1][1][0] == source
        assert reads[0]['active'] == 1 and reads[0]['short'] == (2 if order == 'pre' else 1)
        return dict(
            samples=samples, forecasts=[(f.move, f.frame, f.peak_frame) for f in ep.forecasts],
            edges=edge_log, f_pressed=any(k == 'f' and d for _, k, d in edge_log),
        )
    finally:
        go.set()
        release.set()
        eng.cancel.set()
        with eng.condition:
            eng.condition.notify_all()
        main.join(2.0)
        reader.join(2.0)
        assert not reader.is_alive() and not main.is_alive()


@pytest.mark.parametrize('order,first,authorized,source,shift,expect_f', [
    ('sample', True, True, 116, -4, False),
    ('pre', True, True, 116, -4, False),
    ('pre', True, True, 117, -4, False),
    ('pre', True, True, 116, 12, False),
    ('sample', True, False, 116, -4, False),
    ('pre', True, False, 116, -4, False),
    ('sample', False, True, 116, -4, True),
    ('pre', False, True, 116, -4, True),
    ('pre', False, False, 116, -4, False),
])
def test_prelock_dual_move_preserves_owning_generation_experiment_permission(
    order: str, first: bool, authorized: bool, source: int, shift: int, expect_f: bool,
):
    """Late lock acquisition for G1 after G2 publishes preserves G1's real experiment permission without resetting next_probe."""
    res = _run_dual_move_prelock_case(order, first=first, authorized=authorized, source=source, shift=shift)
    assert res['f_pressed'] is expect_f
    if first:
        assert res['samples'][116]['experimenting'] is True and res['samples'][116]['next_probe'] == 940
        assert res['forecasts'] == [(1, 116, 115)]
    elif authorized:
        assert res['samples'][116]['experimenting'] is False and res['samples'][117]['next_probe'] == 0
        assert res['forecasts'] == [(1, 116, 115), (2, 119, 118)]
    else:
        assert res['samples'][116]['next_probe'] == 5040 and res['samples'][117]['next_probe'] == 5040


def test_short_horizon_per_generation_permissions_disallow_zero_wildcard_and_retire_cleanly():
    """ShortHorizon preserves exact per-generation permissions, rejects gen=0 wildcards, and updates on retirement."""
    sh = ShortHorizon(frozenset(), CONTROLS, lambda *a: None)
    assert sh.policy_combat_for(0) is False and sh.policy_experiment_for(0) is False
    assert sh.policy_combat_for(1) is False and sh.policy_experiment_for(1) is False
    sh.publish(1, None, guard=GUARD, captured_ms=0)
    sh.publish(2, None, guard=None, allow_experiment=False, combat_active=False, captured_ms=640)
    assert sh.policy_combat_for(1) is True and sh.policy_experiment_for(1) is True
    assert sh.policy_combat_for(2) is False and sh.policy_experiment_for(2) is False
    assert sh.policy_combat_for(3) is False and sh.policy_experiment_for(0) is False
    sh.retire_combat_observation(1)
    assert sh.policy_combat_for(1) is False and sh.policy_experiment_for(1) is False
    sh.publish(3, None, guard=GUARD, captured_ms=900)
    sh.publish(4, None, guard=GUARD, captured_ms=950)
    sh.retire_stale_policy(3, reason='prior_terminal_view')
    assert sh.policy_combat_for(3) is False and sh.policy_experiment_for(3) is False
    assert sh.policy_combat_for(4) is True and sh.policy_experiment_for(4) is True
