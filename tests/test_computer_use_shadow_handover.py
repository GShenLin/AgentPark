"""Deterministic concurrency, handover, boundary, overflow, and failure tests for shadow validation."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from threading import Condition, Event, Thread
import threading
from time import perf_counter
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning import shadow_validation as sv
from src.computer_use.fast_actor.learning.field_trials import Candidate, DetectorBank
from src.computer_use.fast_actor.learning.incident_review import IncidentLearner
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.replay import evaluate, fingerprint, induce
from src.computer_use.realtime.action_space import ActionChunk
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.short_horizon import Trial
from src.computer_use.realtime.visual_pattern import Rectangle
from tests.test_computer_use_temporal_objects import BAR, SIZE, SPEC, fixture, scene
from tests.test_computer_use_temporal_patterns import rule_for, sequence


@contextmanager
def _hold_predictor(pred, frame: int):
    started, release = Event(), Event()
    orig = pred.observe

    def gated(seq, *args, **kwargs):
        if seq == frame:
            started.set()
            if not release.wait(8):
                raise TimeoutError('predictor gate timed out')
        return orig(seq, *args, **kwargs)

    pred.observe = gated
    try:
        yield started, release
    finally:
        release.set()
        pred.observe = orig


def _base_color_rule():
    train = fixture().clip()
    rule, score = induce(SPEC, train, 1)
    return train, rule, score


def _side_rule(base_rule, num: int, *, right: bool = False):
    box = Rectangle(left=500 if right else 0, right=1000 if right else 500, top=0, bottom=1000)
    return replace(
        base_rule,
        number=num,
        pattern=replace(base_rule.pattern, design=base_rule.pattern.design.model_copy(update=dict(search=box))),
    )


@pytest.mark.parametrize('split', [1, 2])
def test_delayed_promotion_defers_handover_and_matches_caught_up_actions(split: int):
    train, base_rule, score = _base_color_rule()
    origin = fingerprint(train)

    def run(delay: bool):
        prior = DetectorBank(candidates=[Candidate(base_rule, score, origin)], next_rule=1)
        promoted = deepcopy(prior)
        indep = fixture(rules=(base_rule,), x=140).clip()
        promoted.advance(indep, (), fingerprint(indep), None)
        assert promoted.eligible == frozenset({1})

        ep = Episode(SIZE, BAR, prior.rules, prior.eligible, ['w'])
        worker = IncidentLearner(None, Event(), 'offline')
        event = dict(first=0, last=101, status='ready')
        worker.ready = event, promoted, [], []
        epoch = Event()
        selected_actions = []
        try:
            with _hold_predictor(ep.shadow._predictors[1], 102 + split - 1 if delay else -1) as (started, go):
                for i in range(split):
                    ep.sample(102 + i, (102 + i) * 65, scene(51 + i), 1)
                if delay:
                    assert started.wait(5)
                else:
                    assert ep.shadow.wait_through(timeout=5)
                t0 = perf_counter()
                after = worker.consult(ep, Condition(), prior, 2, {})
                consult_ms = (perf_counter() - t0) * 1000.0
                if delay:
                    # Must defer immediately without blocking or falsely adopting.
                    assert consult_ms < 25.0
                    assert after is prior and not ep.short.eligible
                    assert event['status'] == 'pending_handover'
                go.set()
            assert ep.shadow.wait_through(timeout=5)
            if after.eligible != frozenset({1}):
                after = worker.consult(ep, Condition(), after, 3, {})
            assert event['status'] == 'adopted' and ep.short.eligible == frozenset({1})
            ep.short.publish(2, Trial(rule=1, response=ActionChunk(steps=[dict(control='w', duration_ms=80)])))

            live_hits = []
            for i in range(split, 5):
                st = ep.sample(102 + i, (102 + i) * 65, scene(51 + i), 2)
                for hit in st.predictions:
                    live_hits.append(hit.frame)
                    ep.short.offer(hit, 2, st.sample.ms / 1000.0, epoch)
                    runner = ChunkRunner()
                    ep.short.select(NS(seq=hit.frame, match=NS(generation=2)), epoch, runner, st.sample.ms / 1000.0 + 0.01, 0.18)
                    selected_actions.append((hit.frame, sorted(runner.active_controls(st.sample.ms / 1000.0 + 0.011)[0])))
            clip = ep.clip()
            return dict(
                live_hits=live_hits,
                all_hits=[p.frame for p in clip.predictions],
                actions=selected_actions,
                all_covered=all(1 in s.detectors for s in clip.samples),
            )
        finally:
            worker.close()
            ep.shadow.close(wait=True)

    caught_up = run(False)
    delayed = run(True)
    assert delayed == caught_up
    assert delayed['all_covered'] is True
    assert delayed['all_hits'] == [103]
    if split == 2:
        assert delayed['live_hits'] == [] and delayed['actions'] == []
    else:
        assert delayed['live_hits'] == [103] and delayed['actions'] == [(103, ['w'])]


def test_install_overlapping_inflight_sample_preserves_single_rule_version_per_frame():
    train, base_rule, score = _base_color_rule()
    origin = fingerprint(train)

    def run(where: str):
        r1 = _side_rule(base_rule, 1, right=False)
        r2 = _side_rule(base_rule, 2, right=True)
        ep = Episode(SIZE, BAR, (r1, r2), frozenset({1}), ['w'])
        next_bank = DetectorBank(
            candidates=[Candidate(r1, score, origin, validated=1), Candidate(r2, score, origin, validated=1)],
            next_rule=2,
        )
        try:
            ep.sample(10, 500, scene(51, x=150, damage=False), 1)
            assert ep.shadow.wait_through(timeout=5)
            if where == 'before':
                ep.install(next_bank, 9)
            if where == 'during':
                with _hold_predictor(ep.predictors[1], 11) as (started, go):
                    t = Thread(target=ep.sample, args=(11, 550, scene(52, x=150, damage=False), 1), daemon=True)
                    t.start()
                    assert started.wait(4)
                    ep.install(next_bank, 9)
                    go.set()
                    t.join(5)
                    assert not t.is_alive()
            else:
                ep.sample(11, 550, scene(52, x=150, damage=False), 1)
            if where == 'after':
                assert ep.shadow.wait_through(timeout=5)
                ep.install(next_bank, 9)
            ep.sample(12, 600, scene(53, x=150, damage=False), 1)
            clip = ep.clip()
            return (
                [s.detectors for s in clip.samples],
                [(p.frame, p.rule) for p in clip.predictions],
                next_bank.advance(clip, (), fingerprint(clip), None)[1]['status'],
            )
        finally:
            ep.shadow.close(wait=True)

    before = run('before')
    during = run('during')
    after = run('after')
    assert before == during == after
    assert before[0] == [(1, 2), (1, 2), (1, 2)]
    assert before[1] == [(11, 2)]
    assert before[2] == 'validation'


@pytest.mark.parametrize('method', ['pose', 'color_cluster'])
def test_discontinuity_and_new_same_hue_rule_never_borrow_stale_or_foreign_history(method: str):
    train, _, score = _base_color_rule()
    origin = fingerprint(train)
    r1 = rule_for(method)
    r2 = replace(r1, number=2)
    frames = sequence(method, offset=90)

    def run(case: str):
        ep = Episode(SIZE, None, (r1,), frozenset(), ['w'])
        try:
            for i, (im, ms, _) in enumerate(frames[:2]):
                ep.sample(10 + i, ms, im, 1)
            assert ep.shadow.wait_through(timeout=5)
            if case == 'new_same_hue':
                bank = DetectorBank(candidates=[Candidate(r1, score, origin), Candidate(r2, score, origin)], next_rule=2)
                ep.install(bank, 8)
            else:
                if case == 'reset_then_promote':
                    ep.discontinuity()
                ep.install(DetectorBank(candidates=[Candidate(r1, score, origin, validated=1)], next_rule=1), 8)
                if case == 'promote_then_reset':
                    ep.discontinuity()
            bgr, ms, _ = frames[-1]
            st = ep.sample(12, ms, bgr, 2)
            clip = ep.clip()
            return {k: v.age_ms for k, v in st.objects.items()}, [(p.rule, p.frame) for p in clip.predictions]
        finally:
            ep.shadow.close(wait=True)

    assert run('continuous') == ({1: 100}, [(1, 12)])
    assert run('promote_then_reset') == ({1: 0}, [])
    assert run('reset_then_promote') == ({1: 0}, [])
    assert run('new_same_hue') == ({}, [(1, 12)])


@pytest.mark.parametrize('shift', [-1, 0, 1])
def test_one_frame_shadow_delay_at_window_boundary_is_order_invariant(shift: int):
    train, base_rule, score = _base_color_rule()
    origin = fingerprint(train)
    hit_at = 83 + shift

    def run(style: str):
        r1 = _side_rule(base_rule, 1, right=False)
        r2 = _side_rule(base_rule, 2, right=True)
        db = DetectorBank(candidates=[Candidate(r1, score, origin, validated=1), Candidate(r2, score, origin)], next_rule=2)
        live = frozenset({1, 2}) if style == 'sync' else db.eligible
        ep = Episode(SIZE, BAR, db.rules, live, ['w'])
        try:
            target_pred = ep.shadow._predictors[2] if style == 'delayed' else None
            with (_hold_predictor(target_pred, hit_at) if target_pred is not None else _noop_ctx()) as gate:
                for i in range(150):
                    im = scene(0 if i < 91 else 70)
                    if i in (0, 1):
                        im = scene(51 + i, x=60, damage=False)
                    if i in (hit_at - 1, hit_at):
                        im = scene(52 + i - hit_at, x=155, damage=False)
                    st = ep.sample(i, i * 50, im, 1)
                    if style == 'delayed' and i == hit_at:
                        assert gate[0].wait(5)
                    elif style == 'completed' and i in (hit_at - 1, hit_at):
                        assert ep.shadow.wait_through(i, timeout=5)
                    ep.incidents.observe(ep, st, wait_shadow=False)
                    if style == 'delayed' and i == hit_at:
                        gate[1].set()
                        assert ep.shadow.wait_through(i, timeout=5)
            assert ep.flush_shadow(timeout=5)
            out = []
            for clip in ep.incidents.ready:
                clip = ep.complete_shadow_clip(clip)
                db.advance(clip, (), fingerprint(clip), None)
                out.append((clip.samples[0].frame, clip.samples[-1].frame, [(p.frame, p.rule) for p in clip.predictions]))
            return out, sorted(db.eligible)
        finally:
            ep.shadow.close(wait=True)

    sync_res = run('sync')
    comp_res = run('completed')
    delayed_res = run('delayed')
    assert sync_res == comp_res == delayed_res
    if shift <= 0:
        assert delayed_res[1] == [2]
    else:
        assert delayed_res[1] == [1]


@contextmanager
def _noop_ctx():
    yield None


def test_shadow_summary_overflow_never_evicts_live_false_alarm_and_preserves_stable_order():
    train, base_rule, score = _base_color_rule()
    origin = fingerprint(train)
    r1 = _side_rule(base_rule, 1, right=False)
    shadows = tuple(_side_rule(base_rule, k + 2, right=True) for k in range(12))
    ep = Episode(SIZE, BAR, (r1, *shadows), frozenset({1}), ['w'])
    db = DetectorBank(
        candidates=[Candidate(r1, score, origin, validated=1), *(Candidate(r, score, origin) for r in shadows)],
        next_rule=13,
    )
    try:
        live_hits = []
        for i in range(251):
            im = scene(0, damage=False)
            if i < 2:
                im = scene(51 + i, x=55, damage=False)
            if i >= 10 and i % 10 in (0, 1):
                im = scene(51 + i % 10, x=155, damage=False)
            st = ep.sample(i, 100 * i, im, 1)
            live_hits.extend(st.predictions)
        assert ep.shadow.wait_through(timeout=15)
        clip = ep.clip()
        assert [p.frame for p in live_hits] == [1]
        assert [p.frame for p in clip.predictions if p.rule == 1] == [1]
        assert len([p for p in clip.predictions if p.rule != 1]) == 288
        assert evaluate(r1, clip, clip.predictions).unmatched == (1,)
        res = db.advance(clip, (), fingerprint(clip), None)[0]
        assert res['suspended'] == 'unmatched_or_late' and not res['eligible']
    finally:
        ep.shadow.close(wait=True)

    # Late-arriving shadow hit must still sort stably before later live hit.
    ep2 = Episode(SIZE, BAR, (r1, _side_rule(base_rule, 2, right=True)), frozenset({1}), ['w'])
    try:
        with _hold_predictor(ep2.shadow._predictors[2], 1) as (started, go):
            for i in range(6):
                ep2.sample(i, 50 * i, scene(51 + i % 3, x=155 if i < 3 else 55, damage=False), 1)
                if i == 1:
                    assert started.wait(5)
        assert ep2.shadow.wait_through(timeout=5)
        clip2 = ep2.clip()
        assert [(p.frame, p.rule) for p in clip2.predictions] == [(1, 2), (4, 1)]
        assert [(p.frame, p.rule) for p in ep2.predictions] == [(1, 2), (4, 1)]
    finally:
        ep2.shadow.close(wait=True)


def test_retire_isolates_pinned_clips_from_global_trim_and_drops_unpinned_dead_segment_pixels():
    _, base_rule, _ = _base_color_rule()
    r1 = _side_rule(base_rule, 1, right=False)

    # 1. Pinned held clip retains full coverage/hits across trims without resurrecting expired global frames.
    ep = Episode(SIZE, BAR, (r1,), frozenset(), ['w'])
    try:
        with _hold_predictor(ep.shadow._predictors[1], 0) as (started, go):
            for i in range(5):
                ep.sample(i, 50 * i, scene(51 + i), 1)
            assert started.wait(5)
            held = ep.clip(through_frame=4, wait_shadow=False)
            ep.sample(5, 40_000, scene(0), 1)
        assert ep.shadow.wait_through(timeout=5)
        assert sorted(ep.shadow._covered) == [5]
        before = ep.complete_shadow_clip(held)
        ep.sample(6, 40_050, scene(0), 1)
        assert ep.shadow.wait_through(timeout=5)
        after = ep.complete_shadow_clip(held)
        assert [s.detectors for s in before.samples] == [(1,)] * 5
        assert [s.detectors for s in after.samples] == [(1,)] * 5
        assert [h.frame for h in before.predictions] == [1]
        assert [h.frame for h in after.predictions] == [1]
    finally:
        ep.shadow.close(wait=True)

    # 2. Without a pinned clip, dead-segment evicted frames are dropped from queue and their pixels freed.
    ep2 = Episode(SIZE, BAR, (r1,), frozenset(), ['w'])
    try:
        with _hold_predictor(ep2.shadow._predictors[1], 0) as (started, go):
            for i in range(5):
                ep2.sample(i, 50 * i, scene(51 + i), 1)
            assert started.wait(5)
            ep2.sample(5, 40_000, scene(0), 1)
            stats_mid = ep2.shadow.stats()
            assert stats_mid['dropped_expired'] == 4
            assert stats_mid['queued'] == 1
        assert ep2.shadow.wait_through(timeout=5)
        assert sorted(ep2.shadow._covered) == [5]
    finally:
        ep2.shadow.close(wait=True)


def test_queued_sync_job_exception_is_captured_propagated_and_blocks_silent_restart(monkeypatch):
    _, base_rule, _ = _base_color_rule()
    r1 = _side_rule(base_rule, 1, right=False)
    r2 = _side_rule(base_rule, 2, right=True)
    ep = Episode(SIZE, BAR, (r1,), frozenset(), ['w'])
    orig_pred = sv.Predictor
    uncaught = []
    orig_hook = threading.excepthook

    def failing_ctor(rule):
        if rule.number == 2:
            raise RuntimeError('sync_job_boom')
        return orig_pred(rule)

    def hook(args):
        if args.thread.name == 'shadow-rule-validator':
            uncaught.append(str(args.exc_value))
        else:
            orig_hook(args)

    monkeypatch.setattr(sv, 'Predictor', failing_ctor)
    monkeypatch.setattr(threading, 'excepthook', hook)
    try:
        with _hold_predictor(ep.shadow._predictors[1], 0) as (started, go):
            ep.sample(0, 0, scene(0), 1)
            assert started.wait(5)
            worker_thread = ep.shadow._thread
            ep.shadow.sync_rules([r2])
            ep.sample(1, 50, scene(0), 1)
        worker_thread.join(timeout=3)
        assert uncaught == []
        assert ep.shadow.stats()['error'] == 'RuntimeError: sync_job_boom'
        assert ep.shadow.stats()['queued'] == 0
        for action in (
            lambda: ep.shadow.wait_through(1, timeout=0.5),
            lambda: ep.shadow.drain_predictions(),
            lambda: ep.sample(2, 100, scene(0), 1),
            lambda: ep.clip(),
        ):
            with pytest.raises(RuntimeError, match='sync_job_boom'):
                action()
    finally:
        ep.shadow.close()
