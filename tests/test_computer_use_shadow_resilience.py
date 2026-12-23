"""Deterministic regression tests for shadow retention, zero-copy windowing, handover progress, and fault boundaries."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
import gc
from threading import Condition, Event, Thread
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.computer_use.fast_actor.learning import shadow_validation as sv, strategy
from src.computer_use.fast_actor.learning.field_trials import Candidate, DetectorBank
from src.computer_use.fast_actor.learning.incident_review import IncidentLearner
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.replay import fingerprint, induce
from src.computer_use.realtime.action_space import ActionChunk
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.drive_contracts import DriveMatch
from src.computer_use.realtime.policy import Signal, Tuning
from src.computer_use.realtime.short_horizon import Trial
from src.computer_use.realtime.visual_pattern import Rectangle
from src.runtime_cancellation import CancellationRequested, raise_if_cancel_requested
from tests.test_computer_use_clip_boundary import _make_harness
from tests.test_computer_use_move_clock import film, trained
from tests.test_computer_use_temporal_objects import BAR, SIZE, SPEC, fixture, scene


def _base_rule_and_score():
    training = fixture().clip()
    rule, score = induce(SPEC, training, 1)
    return rule, score, fingerprint(training)


def _rule_with_side(base_rule, num: int, *, right: bool = False):
    roi = Rectangle(left=500 if right else 0, right=1000 if right else 500, top=0, bottom=1000)
    return replace(
        base_rule,
        number=num,
        pattern=replace(base_rule.pattern, design=base_rule.pattern.design.model_copy(update=dict(search=roi))),
    )


@contextmanager
def _block_at(target, frame: int):
    entered, allow = Event(), Event()
    original = target.observe

    def observe(seq, *args, **kwargs):
        if seq == frame:
            entered.set()
            if not allow.wait(20):
                raise TimeoutError('test barrier timed out')
        return original(seq, *args, **kwargs)

    target.observe = observe
    try:
        yield entered, allow
    finally:
        allow.set()
        target.observe = original


def test_pending_clip_preserves_causal_prefix_across_segment_roll():
    base_rule, score, source = _base_rule_and_score()
    r = _rule_with_side(base_rule, 1)
    ep = Episode(SIZE, BAR, (r,), frozenset(), ['w'])
    try:
        with _block_at(ep.shadow._predictors[1], 0) as (entered, _):
            for i in range(203):
                shown = {1: 51, 2: 52, 25: 51, 26: 52}.get(i, 70 if i >= 29 else 0)
                ep.sample(i, 150 * i, scene(shown), 1)
                if i == 0:
                    assert entered.wait(8)
            assert ep.frames[0].frame == 2
            held = ep.clip(through_frame=202, wait_shadow=False)
            ep.sample(203, 60_301, scene(0), 1)
        assert ep.shadow.wait_through(timeout=10)
        completed = ep.complete_shadow_clip(held)
        bank = DetectorBank(candidates=[Candidate(r, score, source)], next_rule=1)
        change = bank.advance(completed, (), fingerprint(completed), None)[0]
        assert [p.frame for p in completed.predictions] == [2, 26]
        assert all(1 in s.detectors for s in completed.samples)
        assert change.get('suspended') == 'unmatched_or_late'
        assert not bank.eligible
    finally:
        ep.shadow.close(wait=True)


def test_waiting_clip_and_after_slice_survive_trim_and_gc():
    base_rule, _, _ = _base_rule_and_score()
    r = _rule_with_side(base_rule, 1)

    for mode in ('waiting', 'slice'):
        ep = Episode(SIZE, BAR, (r,), frozenset(), ['w'])
        results = []
        errors = []
        try:
            with _block_at(ep.shadow._predictors[1], 0) as (entered, _):
                for i in range(5):
                    ep.sample(i, 50 * i, scene(51 + i), 1)
                assert entered.wait(6)
                if mode == 'slice':
                    sliced = ep.clip(through_frame=4, wait_shadow=False).after(0)
                    gc.collect()
                else:
                    orig_wait = ep.shadow.wait_through
                    wait_started = Event()

                    def watching(*args, **kwargs):
                        wait_started.set()
                        return orig_wait(*args, **kwargs)

                    ep.shadow.wait_through = watching

                    def reader():
                        try:
                            results.append(ep.clip(through_frame=4))
                        except BaseException as exc:
                            errors.append(exc)

                    t = Thread(target=reader, daemon=True)
                    t.start()
                    assert wait_started.wait(6)
                ep.sample(5, 40_000, scene(0), 1)
            assert ep.shadow.wait_through(timeout=8)
            if mode == 'waiting':
                t.join(8)
                assert not t.is_alive() and not errors
                final_clip = results[0]
                assert [s.frame for s in final_clip.samples] == [0, 1, 2, 3, 4]
            else:
                final_clip = ep.complete_shadow_clip(sliced)
                assert [s.frame for s in final_clip.samples] == [1, 2, 3, 4]
            assert all(1 in s.detectors for s in final_clip.samples)
            assert [p.frame for p in final_clip.predictions] == [1]
        finally:
            ep.shadow.close(wait=True)


def test_observe_loop_delivers_terminal_window_without_speculative_clip_pressure():
    base_rule, score, source = _base_rule_and_score()
    r = _rule_with_side(base_rule, 1)

    def run_loop(kind: str, count: int, show: bool):
        ep, writer, engine, clock = _make_harness([])
        bank = DetectorBank(candidates=[Candidate(r, score, source)], next_rule=1)
        ep.install(bank, 0)
        learner = IncidentLearner(None, Event(), 'offline')
        gate = [None]
        clip_calls = []
        orig_sample, orig_clip = ep.sample, ep.clip

        def publish(i: int):
            clock[0] = 10.0 + i * 0.05
            match = DriveMatch(
                score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1,
                offset=None, status_revision=0, cue_levels=(), response_levels=(), cue_edges=(),
            )
            sig = Signal(revision=1, seq=i, captured=clock[0], arrived=clock[0], since=10.0, streak=2, match=match, controls=())
            with engine.condition:
                pixels = scene(50 + i if (show and i <= 2) else 0, damage=False)
                engine.latest_frame = SimpleNamespace(seq=i, captured=clock[0], pixels=pixels)
                engine.signal = sig
                writer.tick(sig, 1, Tuning(), lambda: False)

        def controlled_sample(i, *args, **kwargs):
            if kind == 'each' or (kind == 'burst' and i == 1):
                blocker = _block_at(ep.shadow._predictors[1], i)
                entered, allow = blocker.__enter__()
                gate[0] = (blocker, allow)
                st = orig_sample(i, *args, **kwargs)
                assert entered.wait(8)
                return st
            st = orig_sample(i, *args, **kwargs)
            if kind != 'burst':
                assert ep.shadow.wait_through(i, timeout=8)
            return st

        def counted_clip(**kwargs):
            c = orig_clip(**kwargs)
            clip_calls.append(len(c.samples))
            return c

        def release():
            if gate[0]:
                blocker, allow = gate[0]
                allow.set()
                blocker.__exit__(None, None, None)
                gate[0] = None

        def on_trail(*args, **kwargs):
            nonlocal bank
            i = engine.signal.seq
            if kind != 'burst' or i == count:
                release()
                assert ep.shadow.wait_through(i, timeout=15)
            if i < count:
                publish(i + 1)
                return
            for idx in range(1, 4):
                bank = learner.consult(ep, engine.condition, bank, idx, {})
                if learner._thread:
                    learner._thread.join(6)
                    assert not learner._thread.is_alive()
            engine.cancel.set()

        ep.sample = controlled_sample
        ep.clip = counted_clip
        ep.trails.observe = on_trail
        try:
            publish(1)
            ep.observe(engine, SimpleNamespace(viewport=lambda pixels: pixels))
            return clip_calls, [rule.number for rule in bank.rules], ep.learned_through, len(ep.shadow._ledger.pinned_clips)
        finally:
            release()
            learner.close()
            ep.shadow.close(wait=True)

    each_clips, each_remaining, each_learned, each_pins = run_loop('each', 84, True)
    assert each_clips == [84]
    assert each_remaining == []
    assert each_learned == 84
    assert each_pins == 0

    burst_clips, burst_remaining, burst_learned, burst_pins = run_loop('burst', 120, False)
    assert burst_clips == []
    assert burst_remaining == [1]
    assert burst_learned == 0
    assert burst_pins == 0


def test_clean_gap_handover_supersession_and_atomic_frame_snapshot():
    base_rule, score, source = _base_rule_and_score()
    prior = DetectorBank(candidates=[Candidate(base_rule, score, source)], next_rule=1)
    promoted = deepcopy(prior)
    ind = fixture(rules=(base_rule,), x=140).clip()
    promoted.advance(ind, (), fingerprint(ind), None)
    assert promoted.eligible == {1}

    # 1. Repeated consults during in-flight shadow still adopt via clean gaps and fire visual_trial.
    ep = Episode(SIZE, BAR, prior.rules, prior.eligible, ['w'])
    learner = IncidentLearner(None, Event(), 'offline')
    event = dict(first=0, last=101, status='ready')
    learner.ready = event, promoted, [], []
    bank = prior
    cond = Condition()
    epoch = Event()
    generation = 1
    actions = []
    try:
        for seq in range(102, 190):
            decision = (seq - 102) % 10 == 0
            pred = ep.shadow._predictors.get(1)
            gate = decision and pred is not None
            with (_block_at(pred, seq) if gate else nullcontext()) as stopped:
                st = ep.sample(seq, seq * 65, scene({182: 51, 183: 52}.get(seq, 0), damage=False), generation)
                if gate:
                    assert stopped[0].wait(6)
                else:
                    assert ep.shadow.wait_through(timeout=6)
                if decision:
                    bank = learner.consult(ep, cond, bank, seq, {})
                    if 1 in bank.eligible and 1 in ep.short.eligible and generation == 1:
                        generation = 2
                        ep.short.publish(generation, Trial(rule=1, response=ActionChunk(steps=[dict(control='w', duration_ms=80)])))
            assert ep.shadow.wait_through(timeout=6)
            for hit in st.predictions:
                ep.short.offer(hit, generation, st.sample.ms / 1000, epoch)
                runner = ChunkRunner()
                ep.short.select(SimpleNamespace(seq=seq, match=SimpleNamespace(generation=generation)),
                                epoch, runner, st.sample.ms / 1000 + 0.01, 0.18)
                if runner.reflex:
                    actions.append((seq, runner.reflex.reason))
        assert event['status'] == 'adopted'
        assert actions == [(183, 'visual_trial')]
    finally:
        learner.close()
        ep.shadow.close(wait=True)

    # 2. Newer removal supersedes staged older promotion (no rollback on subsequent sample).
    removed = DetectorBank(next_rule=1)
    for second in ('install', 'try_install'):
        ep2 = Episode(SIZE, BAR, prior.rules, prior.eligible, ['w'])
        try:
            with _block_at(ep2.shadow._predictors[1], 120) as (entered, _):
                ep2.sample(120, 7800, scene(0), 1)
                assert entered.wait(5)
                ep2.install(promoted, 101)
                assert ep2._pending_install is not None and ep2._pending_install[1] == 101
            assert ep2.shadow.wait_through(timeout=5)
            if second == 'try_install':
                assert ep2.try_install(removed, 119)
            else:
                ep2.install(removed, 119)
            ep2.sample(121, 7865, scene(51), 1)
            st = ep2.sample(122, 7930, scene(52), 2)
            assert ep2.learned_through == 119
            assert ep2.short.eligible == frozenset()
            assert st.predictions == ()
        finally:
            ep2.shadow.close(wait=True)

    # 3. Handover mid-MoveClock.observe keeps a single consistent snapshot for that frame.
    motor = trained()
    old_bank = DetectorBank(candidates=[Candidate(base_rule, score, source)], next_rule=1, motor=motor)
    new_bank = DetectorBank(candidates=[Candidate(base_rule, score, source, validated=1)], next_rule=1, motor=deepcopy(motor))
    ep3 = Episode((192, 112), None, old_bank.rules, old_bank.eligible, ['w'], old_bank.motor.moves)
    learner3 = IncidentLearner(None, Event(), 'offline')
    ev3 = dict(first=0, last=99, status='ready')
    learner3.ready = ev3, new_bank, [], []
    images = film(8).samples
    try:
        for i in range(16):
            ep3.sample(100 + i, 4000 + i * 40, images[i].decode(), 1)
        assert ep3.shadow.wait_through(timeout=8)
        before_clock = ep3.clock
        rows = []
        with _block_at(before_clock, 116) as (entered, allow):
            t = Thread(target=lambda: rows.append(ep3.sample(116, 4000 + 16 * 40, images[16].decode(), 1)), daemon=True)
            t.start()
            assert entered.wait(8)
            old_bank = learner3.consult(ep3, cond, old_bank, 1, {})
            assert ev3['status'] == 'pending_handover'
            allow.set()
            t.join(8)
            assert not t.is_alive() and rows
        assert ep3.shadow.wait_through(timeout=8)
        st116 = rows[0]
        assert st116.forecast is not None and st116.forecast.frame == 116
        assert st116.objects == {}
        assert ep3.clock.history[-1][0] == 4640
        assert ep3.clock.cooldown.get(1) == 4840
        old_bank = learner3.consult(ep3, cond, old_bank, 2, {})
        assert ev3['status'] == 'adopted'
    finally:
        learner3.close()
        ep3.shadow.close(wait=True)


def test_faults_cancellation_and_shutdown_boundaries():
    base_rule, score, source = _base_rule_and_score()
    r1 = _rule_with_side(base_rule, 1)
    r2 = _rule_with_side(base_rule, 2, right=True)

    # 1. Ledger commit error does not escape uncaught and propagates to waiters/drainers.
    ep = Episode(SIZE, BAR, (r1,), frozenset(), ['w'])
    uncaught = []
    with patch.object(ep.shadow._ledger, 'record', side_effect=RuntimeError('commit_boom')), \
         patch.object(threading, 'excepthook', lambda args: uncaught.append(args.exc_value)):
        with _block_at(ep.shadow._predictors[1], 0) as (entered, _):
            ep.sample(0, 0, scene(51), 1)
            assert entered.wait(5)
            worker_thread = ep.shadow._thread
        worker_thread.join(5)
        assert not worker_thread.is_alive()
        assert uncaught == []
        with pytest.raises(RuntimeError, match='commit_boom'):
            ep.shadow.wait_through(0, timeout=0.5)
        with pytest.raises(RuntimeError, match='commit_boom'):
            ep.shadow.drain_predictions()
        assert ep.stats()['shadow_validation']['error'] == 'RuntimeError: commit_boom'
        ep.shadow.close()

    # 2. Thread.start failure leaves zero orphaned queued frames and propagates error.
    ep_start = Episode(SIZE, BAR, (r1,), frozenset(), ['w'])
    with patch.object(sv.Thread, 'start', side_effect=RuntimeError('launch_boom')):
        with pytest.raises(RuntimeError, match='launch_boom'):
            ep_start.sample(10, 500, scene(51), 1)
    assert ep_start.shadow.stats()['queued'] == 0
    with pytest.raises(RuntimeError, match='launch_boom'):
        ep_start.shadow.wait_through(timeout=0.5)
    ep_start.shadow.close()

    # 3. Immediate sync_rules constructor failure is atomic (no learned_through advance or split-brain).
    ep_sync = Episode(SIZE, BAR, (r1,), frozenset(), ['w'])
    try:
        ep_sync.sample(10, 500, scene(51), 1)
        assert ep_sync.shadow.wait_through(timeout=5)
        orig_pred = sv.Predictor

        def fail_r2(rule):
            if rule.number == 2:
                raise RuntimeError('sync_boom')
            return orig_pred(rule)

        new_bank = DetectorBank(candidates=[Candidate(r2, score, source)], next_rule=2)
        with patch.object(sv, 'Predictor', fail_r2):
            with pytest.raises(RuntimeError, match='sync_boom'):
                ep_sync.try_install(new_bank, 9)
        assert ep_sync.learned_through == -1
        assert ep_sync.shadow.stats()['active_rules'] == [1]
        assert sorted(ep_sync.shadow._predictors) == [1]
        ep_sync.sample(11, 550, scene(52), 1)
        assert ep_sync.shadow.wait_through(timeout=5)
    finally:
        ep_sync.shadow.close(wait=True)

    # 4. Abandoning queued frames on close(wait=False) never reports complete or accepts new samples.
    ep_ab = Episode(SIZE, BAR, (r1,), frozenset(), ['w'])
    with _block_at(ep_ab.shadow._predictors[1], 0) as (entered, _):
        ep_ab.sample(0, 0, scene(51), 1)
        assert entered.wait(5)
        for j in range(1, 5):
            ep_ab.sample(j, j * 50, scene(51 + j), 1)
        held = ep_ab.clip(through_frame=4, wait_shadow=False)
        closer = Thread(target=lambda: ep_ab.shadow.close(wait=False), daemon=True)
        closer.start()
        with ep_ab.shadow._cond:
            assert ep_ab.shadow._cond.wait_for(lambda: ep_ab.shadow._closed, timeout=2)
        assert ep_ab.shadow.wait_through(4, timeout=0.1) is False
        with pytest.raises(RuntimeError, match='closed before completing'):
            ep_ab.complete_shadow_clip(held)
    closer.join(5)
    assert ep_ab.shadow.wait_through(4, timeout=0.1) is False
    with pytest.raises(RuntimeError, match='closed before completing'):
        ep_ab.complete_shadow_clip(held)
    with pytest.raises(RuntimeError, match='closed'):
        ep_ab.sample(5, 250, scene(0), 1)

    # 5. Strategy.learn forwards cancel to episode.clip and never enters review_episode on cancel.
    ep_cancel = Episode(SIZE, BAR, (r1,), frozenset(), ['w'])
    cancel = Event()
    entered_review = []
    with _block_at(ep_cancel.shadow._predictors[1], 0) as (entered, _):
        ep_cancel.sample(0, 0, scene(51), 1)
        assert entered.wait(5)
        orig_wait = ep_cancel.shadow.wait_through
        waiting = Event()

        def watch_wait(*args, **kwargs):
            assert kwargs.get('cancel') is cancel
            waiting.set()
            return orig_wait(*args, **kwargs)

        ep_cancel.shadow.wait_through = watch_wait
        outcome = []

        def run_learn():
            with patch.object(strategy, 'review_episode', lambda *a, **k: entered_review.append(True)):
                try:
                    strategy.Strategy().learn(
                        episode=ep_cancel,
                        result=SimpleNamespace(status='stalled', interrupt_reason=None),
                        assistance={},
                        options=SimpleNamespace(public_questions=[]),
                        goal='offline',
                        client=None,
                        cancel=cancel,
                    )
                except BaseException as exc:
                    outcome.append(exc)

        worker = Thread(target=run_learn, daemon=True)
        worker.start()
        assert waiting.wait(5)
        cancel.set()
        worker.join(2)
        assert not worker.is_alive()
    assert len(outcome) == 1 and isinstance(outcome[0], CancellationRequested)
    assert entered_review == []
    ep_cancel.finish_shadow(wait=False)
    assert ep_cancel.shadow.closed


def test_collect_after_play_handles_already_committed_staged_handover():
    base_rule, score, source = _base_rule_and_score()
    prior = DetectorBank(candidates=[Candidate(base_rule, score, source)], next_rule=1)
    promoted = deepcopy(prior)
    ind = fixture(rules=(base_rule,), x=140).clip()
    promoted.advance(ind, (), fingerprint(ind), None)
    ep = Episode(SIZE, BAR, prior.rules, prior.eligible, ['w'])
    learner = IncidentLearner(None, Event(), 'offline')
    event = dict(first=0, last=101, status='ready')
    learner.ready = event, promoted, [], []
    cond = Condition()
    try:
        with _block_at(ep.shadow._predictors[1], 102) as (entered, _):
            ep.sample(102, 6630, scene(51), 1)
            assert entered.wait(5)
            bank = learner.consult(ep, cond, prior, 1, {})
            assert event['status'] == 'pending_handover'
            assert bank is prior
        assert ep.shadow.wait_through(timeout=6)
        assert ep.learned_through == 101
        learner.close()
        strat = SimpleNamespace(detectors=prior, remembered=[], remember_incidents=lambda evs: strat.remembered.extend(evs))
        learner.collect_after_play(ep, strat)
        assert strat.detectors is promoted
        assert event['status'] == 'post_play'
        assert ep.learned_through == 101
    finally:
        ep.finish_shadow(wait=True)
