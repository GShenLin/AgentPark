"""Deterministic end-to-end tests for retiring stale carried combat reflexes on delayed observation loss."""
from __future__ import annotations

from contextlib import contextmanager
from threading import Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.chunk_state import ActiveChunkState
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.move_playbook import CounterBeat, MoveCounter
from src.computer_use.realtime.policy import Signal, Tuning
from tests.test_computer_use_combat_intent_and_retirement import _make_attempt
from tests.test_computer_use_combat_observation import make_meter, meter_frame
from tests.test_computer_use_combat_observation_live import _live_harness
from tests.test_computer_use_move_clock import setup_guard

CONTROLS = ['w', 'a', 's', 'd', 'mouse_right', 'mouse_left']
GUARD_NO_INT = GuardPlan(control='mouse_right', hold_ms=200, earliest_ms=220, latest_ms=60, interrupt=False)
GUARD_INT = GuardPlan(control='mouse_right', hold_ms=200, earliest_ms=220, latest_ms=60, interrupt=True)
TWO_BEAT_COUNTER = MoveCounter(
    beats=[
        CounterBeat(control='d', at_ms=0, hold_ms=120),
        CounterBeat(control='mouse_left', at_ms=590, hold_ms=120),
    ],
    earliest_ms=220,
    latest_ms=20,
    interrupt=False,
    authorized=True,
)
TRAVEL_CHUNK = ActionChunk(steps=[ChunkAction(control='a', duration_ms=80)])


@contextmanager
def _carried_reflex_env(decide_live, *gates: Event, old: bool = True, loss: bool = True):
    """Run real LivePlan + Attempt + Episode + DriveScheduler with a two-beat Gen 1 reflex and held f217."""
    _, _, _, _, base_move = setup_guard()
    move_old = base_move.model_copy(update={'number': 1, 'name': 'two_beat_strike', 'counter': TWO_BEAT_COUNTER})
    move_new = base_move.model_copy(update={'number': 2, 'name': 'single_strike', 'counter': None})
    pub_events = {1: Event(), 2: Event(), 3: Event()}
    publications: list[tuple[int, tuple[int, bool] | None, tuple[int, int] | None]] = []

    def on_publish(gen: int, patch) -> None:
        if patch is not None:
            publications.append((gen, writer.pending_source, writer.pending_obs_dependency))
            if gen in pub_events:
                pub_events[gen].set()

    writer, edges, engine, detector, view, _ = _live_harness(CONTROLS, on_publish)
    engine.token = NS(trigger=lambda *_: None)
    attempt = _make_attempt(STANDARD, CONTROLS, GUARD_NO_INT)
    ep = attempt.episode = Episode((320, 160), make_meter(), (), frozenset(), CONTROLS)
    short = writer.short = ep.short
    short.standby_guard = GUARD_NO_INT
    short.record = lambda *a, **kw: None
    ep.clock.moves[move_old.number] = move_old
    ep.clock.moves[move_new.number] = move_new
    ep.clock.observe = lambda seq, ms, *a, **kw: (
        Forecast(move_old.number, seq, ms, ms + 240, 0.94, 1.0, True) if old and seq == 207
        else Forecast(move_new.number, seq, ms, ms + 240, 0.94, 1.0, True) if seq == 222
        else None
    )

    def prompt(frame, *a, **kw):
        attempt.last_view_ms = round((frame.captured - writer.origin) * 1000)
        return '', {}

    attempt.prompt = prompt
    attempt.resolve = lambda d, drv, *a, **kw: (drv, None)

    delayed_img = meter_frame(None)
    seen_217, allow_217 = Event(), Event()
    presses: list[tuple[int, str]] = []
    seen_edges = 0

    def viewport(img):
        if img is delayed_img:
            seen_217.set()
            assert allow_217.wait(4.0)
        return img

    detector.viewport = detector.prompt_viewport = viewport
    plan = LivePlan(view, NS(decide_live=decide_live), 'offline', [], budget=5, trace=[], hud=None)
    plan.attempt = attempt
    start = perf_counter() + 0.03

    def wait_for_sample(seq: int) -> None:
        deadline = perf_counter() + 3.0
        while perf_counter() < deadline:
            with engine.condition:
                if ep.latest is not None and ep.latest.sample.frame >= seq:
                    return
            Event().wait(0.001)
        raise AssertionError((seq, ep.latest.sample.frame if ep.latest else None, plan.failure))

    def push(seq: int, *, wait: bool = True):
        nonlocal seen_edges
        ms = (seq - 100) * 50 if seq < 200 else 100 + (seq - 200) * 50
        t = start + ms / 1000
        if seq == 217:
            img = delayed_img
        elif seq < 208 or seq >= 220 or (not loss and seq == 211):
            img = meter_frame(0.7)
        else:
            img = meter_frame(None)
        with engine.condition:
            writer.clock = lambda: t
            match = DriveMatch(
                score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0,
                generation=detector.generation, offset=None,
            )
            sig = Signal(
                revision=1, seq=seq, captured=t, arrived=t,
                since=writer.origin, streak=2, match=match, controls=(),
            )
            engine.latest_frame = Frame(seq=seq, captured=t, arrived=t, pixels=img)
            engine.signal = sig
            writer.tick(sig, 1, Tuning(), lambda: False)
            while seen_edges < len(edges):
                key, down = edges[seen_edges]
                seen_edges += 1
                if down:
                    presses.append((seq, key))
            engine.condition.notify_all()
        if wait:
            wait_for_sample(seq)
        return t

    main = Thread(target=plan._worker, args=(engine, detector), daemon=True)
    reader = Thread(target=ep.observe, args=(engine, detector), daemon=True)
    main.start()
    reader.start()
    try:
        yield NS(
            writer=writer, presses=presses, ep=ep, short=short, plan=plan,
            publications=publications, pub_events=pub_events, seen_217=seen_217,
            allow_217=allow_217, push=push, wait_for_sample=wait_for_sample,
        )
    finally:
        allow_217.set()
        for gate in gates:
            gate.set()
        engine.cancel.set()
        with engine.condition:
            engine.condition.notify_all()
        reader.join(2.0)
        main.join(2.0)
        assert not reader.is_alive() and not main.is_alive()


def _run_two_gen(gen2_decision: Decision, *, src: int, stage: str, old: bool, loss: bool):
    reviewed, submit = Event(), Event()
    calls: list[str] = []

    def decide_live(**kw):
        calls.append(kw['images'][-1][0])
        if len(calls) == 1:
            return Decision(
                kind='drive', summary='gen1 combat', guard=GUARD_NO_INT,
                drive=Drive(view='pan', keys=['w'], travel=True, review_ms=25 + (src - 200) * 50),
            )
        if len(calls) == 2:
            reviewed.set()
            assert submit.wait(4.0)
            return gen2_decision
        return Decision(kind='blocked', summary='done')

    with _carried_reflex_env(decide_live, submit, old=old, loss=loss) as env:
        env.push(100)
        assert env.pub_events[1].wait(2.0), env.plan.failure
        env.push(101)
        for seq in range(200, 217):
            env.push(seq)
            if seq == src:
                assert reviewed.wait(2.0), (calls, env.plan.failure)
        env.push(217, wait=False)
        assert env.seen_217.wait(2.0)
        if src > 217:
            env.push(218, wait=False)
        assert reviewed.wait(2.0), (calls, env.plan.failure)
        submit.set()
        assert env.pub_events[2].wait(2.0), env.plan.failure
        if stage == 'active':
            env.push(219, wait=False)
        env.allow_217.set()
        env.wait_for_sample(217)
        if stage == 'pending':
            env.push(219, wait=False)
        for seq in range(220, 231):
            env.push(seq)
        assert env.plan.failure is None and env.short.generation == 2
        return NS(
            presses=list(env.presses),
            history=list(env.short.history),
            visual=list(env.writer.visual.history),
            publications=list(env.publications),
        )


@pytest.mark.parametrize('stage', ['pending', 'active'])
@pytest.mark.parametrize('old,loss', [(True, True), (False, True), (True, False)])
def test_carried_stale_reflex_retired_under_fresh_guard(stage: str, old: bool, loss: bool):
    """Delayed Gen 1 f217 loss cancels Gen 1's carried beat-2 reflex after Gen 2 activates, preserving f211 recovery."""
    gen2 = Decision(
        kind='drive', summary='fresh gen2 non-interrupting guard', guard=GUARD_NO_INT,
        drive=Drive(view='pan', keys=['s'], travel=True, review_ms=2000),
    )
    res = _run_two_gen(gen2, src=218, stage=stage, old=old, loss=loss)
    assert bool([f for f, k in res.presses if k == 'd']) is old
    assert bool([f for f, k in res.presses if k == 'mouse_left']) is (old and not loss)
    assert bool([f for f, k in res.presses if k == 'mouse_right']) is (loss or not old)
    if old:
        old_trial = next(ev for ev in res.history if ev.get('frame') == 207)
        assert old_trial['presses'].get('d', 0) == 1
        assert old_trial['state'] == ('cancelled' if loss else 'finished')
    new_trial = next(ev for ev in res.history if ev.get('frame') == 222)
    if loss or not old:
        assert new_trial['state'] == 'finished' and new_trial.get('blocked_by_frame') is None
    else:
        assert new_trial['state'] == 'busy' and new_trial.get('blocked_by_frame') == 207
    if loss:
        loss_event = res.visual[-1]
        assert loss_event['frame'] == 217 and loss_event['policy'] == 1
        if stage == 'active':
            assert loss_event['urgent'] is False and loss_event['refresh_review'] is False


def test_carried_stale_reflex_retired_before_interrupting_gen2_guard():
    """Even when Gen 2 declares interrupt=True, stale Gen 1 beat 2 must never fire before Gen 2's guard."""
    gen2 = Decision(
        kind='drive', summary='fresh gen2 interrupting guard', guard=GUARD_INT,
        drive=Drive(view='pan', keys=['s'], travel=True, review_ms=2000),
    )
    res = _run_two_gen(gen2, src=218, stage='active', old=True, loss=True)
    assert [f for f, k in res.presses if k == 'mouse_left'] == []
    assert len([f for f, k in res.presses if k == 'mouse_right']) == 1
    old_trial = next(ev for ev in res.history if ev.get('frame') == 207)
    assert old_trial['state'] == 'cancelled' and old_trial['presses'].get('d', 0) == 1


@pytest.mark.parametrize('src', [216, 218])
@pytest.mark.parametrize('stage', ['pending', 'active'])
@pytest.mark.parametrize('old', [True, False])
def test_carried_stale_reflex_retired_without_cancelling_independent_travel_chunk(src: int, stage: str, old: bool):
    """Independent travel+chunk Gen 2 executes its base chunk once and is never marked policy=2 urgent."""
    gen2 = Decision(
        kind='drive', summary='independent traversal with attached chunk',
        drive=Drive(view='pan', keys=['w'], travel=True, chunk=TRAVEL_CHUNK, review_ms=2000),
    )
    res = _run_two_gen(gen2, src=src, stage=stage, old=old, loss=True)
    assert res.publications[1][1] == (src, False) and res.publications[1][2] is None
    assert [f for f, k in res.presses if k == 'mouse_left'] == []
    assert len([f for f, k in res.presses if k == 'a']) == 1
    assert [f for f, k in res.presses if k == 'mouse_right'] == []
    if old:
        old_trial = next(ev for ev in res.history if ev.get('frame') == 207)
        assert old_trial['state'] == 'cancelled' and old_trial['presses'].get('d', 0) == 1
    loss_event = res.visual[-1]
    assert loss_event['frame'] == 217 and loss_event['policy'] == 1
    if stage == 'active':
        assert loss_event['urgent'] is False and loss_event['refresh_review'] is False


def test_carried_stale_reflex_retirement_preserves_fresh_gen3_inflight_review():
    """Retiring a stale carried Gen 1 reflex under active Gen 2 (src=218) must not abort in-flight Gen 3 from f220."""
    review2_ready, submit2 = Event(), Event()
    review3_started, submit3 = Event(), Event()
    gen3_cancel: list[bool] = []
    call_frames: list[str] = []

    def decide_live(*, cancel, **kw):
        call_frames.append(kw['images'][-1][0])
        if len(call_frames) == 1:
            return Decision(
                kind='drive', summary='gen1 combat', guard=GUARD_NO_INT,
                drive=Drive(view='pan', keys=['w'], travel=True, review_ms=925),
            )
        if len(call_frames) == 2:
            review2_ready.set()
            assert submit2.wait(3.0)
            return Decision(
                kind='drive', summary='fresh gen2 guard', guard=GUARD_NO_INT,
                drive=Drive(view='pan', keys=['s'], travel=True, review_ms=0),
            )
        if len(call_frames) == 3:
            review3_started.set()
            assert submit3.wait(3.0)
            gen3_cancel.append(cancel.is_set())
            return Decision(
                kind='drive', summary='fresh gen3 guard', guard=GUARD_NO_INT,
                drive=Drive(view='pan', keys=['s'], travel=True, review_ms=2000),
            )
        return Decision(kind='blocked', summary='done')

    with _carried_reflex_env(decide_live, submit2, submit3, old=True, loss=True) as env:
        env.push(100)
        assert env.pub_events[1].wait(2.0), env.plan.failure
        env.push(101)
        for seq in range(200, 217):
            env.push(seq)
        env.push(217, wait=False)
        assert env.seen_217.wait(2.0)
        env.push(218, wait=False)
        assert review2_ready.wait(2.0), env.plan.failure
        submit2.set()
        assert env.pub_events[2].wait(2.0), env.plan.failure
        env.push(219, wait=False)
        env.push(220, wait=False)
        assert review3_started.wait(2.0), env.plan.failure
        env.allow_217.set()
        env.wait_for_sample(217)
        submit3.set()
        assert env.pub_events[3].wait(2.0), env.plan.failure
        assert [label.endswith(f'f{seq}') for label, seq in zip(call_frames[:3], (100, 218, 220), strict=True)] == [True, True, True]
        assert env.publications[2] == (3, (220, True), (3, 220))
        assert gen3_cancel == [False]
        old_trial = next(ev for ev in env.short.history if ev.get('frame') == 207)
        assert old_trial['state'] == 'cancelled' and env.writer.chunks.reflex is None
        loss_event = env.writer.visual.history[-1]
        assert loss_event['policy'] == 1 and loss_event['urgent'] is False and loss_event['refresh_review'] is False


def test_retire_stale_reflexes_preserves_fresh_reflex_and_stillness():
    """ChunkRunner.retire_stale_reflexes retires only non-stillness reflexes predating the loss frame."""
    runner = ChunkRunner()
    chunk = ActionChunk(steps=[ChunkAction(control='a', duration_ms=100)])
    runner.base = ActiveChunkState(chunk, 1.0, False, 'policy', generation=2)
    fresh_ev = {'frame': 219, 'policy': 2, 'state': 'active', 'presses': {}}
    stale_ev = {'frame': 207, 'policy': 1, 'state': 'suspended', 'presses': {'d': 1}}
    stale_rec = ActiveChunkState(chunk, 0.5, True, 'cue:red', event={'frame': 205, 'policy': 1})
    fresh_rec = ActiveChunkState(chunk, 1.0, True, 'cue:red', event={'frame': 218, 'policy': 2})
    runner.reflex = ActiveChunkState(chunk, 1.0, True, 'timed_guard', event=fresh_ev)
    runner._suspended = ActiveChunkState(chunk, 0.5, True, 'timed_guard', event=stale_ev)
    runner._recoveries = [stale_rec, fresh_rec]

    retired = runner.retire_stale_reflexes(217)
    assert runner.base is not None
    assert runner.reflex is not None and fresh_ev['state'] == 'active'
    assert runner._suspended is None and stale_ev['state'] == 'cancelled'
    assert runner._recoveries == [fresh_rec]
    assert len(retired) == 2

    still_ev = {'frame': 100, 'policy': 1, 'state': 'active'}
    runner.reflex = ActiveChunkState(chunk, 0.2, True, 'stillness', event=still_ev)
    assert runner.retire_stale_reflexes(217) == []
    assert runner.reflex is not None and still_ev['state'] == 'active'
