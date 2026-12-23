"""Tests with real isolated replay processes and synthetic motion, without desktop input."""
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
import os

import numpy as np

from src.computer_use.fast_actor.learning.damage_replay import DamageReplay
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.move_clock import Forecast, GuardPlan, Move, MoveClock
from src.computer_use.realtime.phase_match import NamedView, Phases
from src.computer_use.realtime.replay_kernel import fit
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.subject_tracks import Subject, Subjects
from src.computer_use.realtime.trajectory import Motion, Movement


def samples():
    rng = np.random.default_rng(18)
    for i in range(60):
        raw = rng.integers(0, 220, (2, 10, 10), dtype=np.uint8)
        s = Subject(1, .4, .4, i*40, .3, .1, 1., 'sustained', raw.tobytes())
        yield SimpleNamespace(frame=i, ms=i*40, segment=7, subjects=(s,))


def test_damage_process_burst_keeps_every_hit_and_throttles_start_times():
    replay = DamageReplay()
    frames = list(samples())
    for n in [48, 49, 49, 53, 55]:
        replay.submit(Loss(n, n*40, n*40+40, .8, .7), frames, 7)
    replay.finish()
    stats = replay.stats()
    assert stats['accepted'] == stats['completed'] == 4, stats
    assert [s.frame for s in replay.snapshot()] == [48, 49, 53, 55]
    assert all(s.tested and s.passes for s in replay.snapshot())
    jobs = stats['jobs']
    assert len(jobs) == 4
    assert [j['frames'] for j in jobs] == [[48], [49], [53], [55]]
    assert all(j['pid'] != os.getpid() and j['status'] == 'learned' for j in jobs)
    assert len({j['pid'] for j in jobs}) == 1
    assert jobs[0]['reused'] is False and all(j['reused'] is True for j in jobs[1:])
    assert replay.thread and not replay.thread.is_alive()


def test_disjoint_damage_processes_use_global_gate():
    frames = list(samples())
    first, second = DamageReplay(), DamageReplay()
    for worker in (first, second):
        worker.submit(Loss(55, 2200, 2240, .9, .6), frames, 7)
    first.finish()
    second.finish()
    jobs = [w.stats()['jobs'][0] for w in (first, second)]
    assert jobs[0]['pid'] != jobs[1]['pid']
    assert abs(jobs[0]['launched_ms']-jobs[1]['launched_ms']) >= 1000


def test_cross_view_match_and_attack_stage_with_segment_reset():
    frames = list(samples())
    poses = b''.join(frames[i].subjects[0].views for i in (0, 3, 6))
    view = NamedView(source='history', subject=1, anchor=6, lead_ms=360, span_ms=240,
                     poses=poses.hex(), threshold=.85, margin=.3)
    clock = MoveClock([Move(number=1, name='arc', prefixes=[], views=[view])])
    detected = []
    image = np.zeros((120, 160, 3), np.uint8)
    for frame in frames[:9]:
        s = frame.subjects[0]
        raw = np.frombuffer(s.views, np.uint8).reshape(2, 10, 10)
        subject = replace(s, views=raw[::-1, :, ::-1].tobytes())
        hit = clock.observe(frame.frame, frame.ms, 1, image, [subject])
        if hit:
            detected.append(hit)
    hit, = detected
    assert hit.mirrored and hit.scales[0] != hit.scales[1]
    assert hit.contact_ms == 600 and not hit.validated
    assert clock.phases.describe(320, [subject])[0]['hypothesis'] == 'windup'
    assert clock.phases.describe(480, [subject])[0]['hypothesis'] == 'approach'
    assert clock.phases.describe(600, [subject])[0]['hypothesis'] == 'contact_window'
    assert clock.phases.describe(730, [subject])[0]['hypothesis'] == 'recovery'
    clock.observe(12, 480, 2, image, [subject])
    assert not clock.phases.describe(480, [subject])


def test_no_synthetic_success_or_post_impact_leak():
    rows = [[s.ms, s.frame, [[1, s.subjects[0].views.hex()]]] for s in samples()]
    before = fit(dict(frame=48, at_ms=1920, samples=rows[:48]))
    assert before == fit(dict(frame=48, at_ms=1920, samples=rows))
    assert before['tested'] > 0 and before['candidates']
    assert all('verified' not in v and v['anchor'] < 48 for v in before['candidates'])


def test_texture_tracking_keeps_identity_without_motion_but_expires():
    frame = np.random.default_rng(9).integers(0, 230, (144, 256, 3), dtype=np.uint8)
    tracker = Subjects()
    motion = Motion((0., 0., 1.), (Movement(1, 20, .4, .4, .01, 0., 14, 1.),))
    initial, = tracker.observe(frame, motion, 0)
    later, = tracker.observe(frame, Motion(), 55)
    assert later.number == initial.number and later.phase == 'texture_track'
    assert not tracker.observe(frame, Motion(), 500)
    assert tracker.observe(frame, motion, 550)[0].number != initial.number


def test_successive_attacks_do_not_wait_for_another_actor_turn():
    plan = GuardPlan(control='f', earliest_ms=150, latest_ms=50, hold_ms=100)
    short = ShortHorizon(frozenset(), ['f'], None)
    short.publish(1, None, guard=plan)
    epoch, chunks = Event(), ChunkRunner()
    move = SimpleNamespace(number=3, validated=False, experiment=lambda *a, **kw: 100)
    f = Forecast(3, 1, 100, 300, .6, 1., False)
    short.offer_contact(replace(f, move=2), move, 1, 1., epoch)
    assert short.appointment is None
    short.offer_contact(f, move, 1, 1., epoch)
    signal = SimpleNamespace(captured=1.10, seq=5, match=SimpleNamespace(generation=1))
    short.select(signal, epoch, chunks, 1.11, .18)
    assert short.history[-1]['experimental'] and chunks.active_controls(1.11)[0] == {'f'}
    chunks.active_controls(1.35)
    short.offer_contact(replace(f, frame=4), move, 1, 1.5, epoch)
    assert short.appointment is not None
    signal.captured = 1.60
    short.select(signal, epoch, chunks, 1.61, .18)
    assert len(short.history) == 2 and chunks.active_controls(1.61)[0] == {'f'}
