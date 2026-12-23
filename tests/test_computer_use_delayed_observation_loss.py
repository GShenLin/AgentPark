"""Deterministic end-to-end tests for delayed observation-loss arrival against newer policies."""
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
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.move_clock import Forecast, GuardPlan
from src.computer_use.realtime.policy import Signal, Tuning
from tests.test_computer_use_combat_intent_and_retirement import _make_attempt
from tests.test_computer_use_combat_observation import make_meter, meter_frame
from tests.test_computer_use_combat_observation_live import _live_harness
from tests.test_computer_use_move_clock import setup_guard

CONTROLS = ['w', 'a', 's', 'd', 'mouse_right', 'mouse_left']
GUARD = GuardPlan(control='mouse_right', hold_ms=200, earliest_ms=220, latest_ms=60, interrupt=True)


@contextmanager
def _delayed_env(decide_live, *gates: Event, move=None):
    """Run real LivePlan + Attempt + Episode + DriveScheduler with deterministic f217 viewport hold."""
    pub_events = {1: Event(), 2: Event(), 3: Event()}
    publications: list[tuple[int, tuple[int, bool] | None, tuple[int, int] | None]] = []

    def on_publish(gen: int, patch) -> None:
        if patch is not None:
            publications.append((gen, writer.pending_source, writer.pending_obs_dependency))
            if gen in pub_events:
                pub_events[gen].set()

    writer, edges, engine, detector, view, _ = _live_harness(CONTROLS, on_publish)
    engine.token = NS(trigger=lambda *_: None)
    attempt = _make_attempt(STANDARD, CONTROLS, GUARD)
    ep = attempt.episode = Episode((320, 160), make_meter(), (), frozenset(), CONTROLS)
    short = writer.short = ep.short
    short.standby_guard = GUARD
    short.record = lambda *a, **kw: None
    if move is not None:
        ep.clock.moves[move.number] = move
        ep.clock.observe = (
            lambda seq, ms, *a, **kw: Forecast(move.number, seq, ms, ms + 240, 0.94, 1.0, True)
            if seq == 222 else None
        )

    def prompt(frame, *a, **kw):
        attempt.last_view_ms = round((frame.captured - writer.origin) * 1000)
        return '', {}

    attempt.prompt = prompt
    attempt.resolve = lambda d, drv, *a, **kw: (drv, None)

    delayed_img = meter_frame(None)
    seen_217, allow_217 = Event(), Event()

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

    def push(seq: int, *, wait: bool = True, level: float | None = None, override: bool = False):
        ms = (seq - 100) * 50 if seq < 200 else 100 + (seq - 200) * 50
        t = start + ms / 1000
        if seq == 217:
            img = delayed_img
        elif override:
            img = meter_frame(level)
        else:
            img = meter_frame(0.7 if (seq < 208 or seq >= 220) else None)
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
            writer=writer, edges=edges, engine=engine, detector=detector,
            ep=ep, short=short, plan=plan, publications=publications,
            pub_events=pub_events, seen_217=seen_217, allow_217=allow_217,
            push=push, wait_for_sample=wait_for_sample, main=main, reader=reader,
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


@pytest.mark.parametrize('src', [216, 217, 218])
@pytest.mark.parametrize('stage', ['pending', 'active'])
def test_delayed_observation_loss_vs_newer_explicit_guard(src: int, stage: str):
    """Older f217 loss retires src<217 policies, preserves src>=217 explicit guards, and attributes loss to Gen 1."""
    _, _, _, _, move = setup_guard()
    reviewed, submit = Event(), Event()
    calls: list[int] = []

    def decide_live(**kw):
        calls.append(kw['images'][-1][0])
        if len(calls) == 1:
            return Decision(
                kind='drive', summary='initial combat', guard=GUARD,
                drive=Drive(view='pan', keys=['w'], travel=True, review_ms=25 + (src - 200) * 50),
            )
        if len(calls) == 2:
            reviewed.set()
            assert submit.wait(4.0)
            return Decision(
                kind='drive', summary='fresh explicit defense', guard=GUARD,
                drive=Drive(view='pan', keys=['s'], travel=True, review_ms=2000),
            )
        return Decision(kind='blocked', summary='done')

    with _delayed_env(decide_live, submit, move=move) as env:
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
        assert env.publications[1][1] == (src, True)
        if stage == 'active':
            env.push(219, wait=False)
        env.allow_217.set()
        env.wait_for_sample(217)
        assert env.writer.visual.last_observation_loss == 217
        env.push(220)
        env.push(221)
        assert not env.ep.observation_validity.is_lost
        env.push(222)
        for seq in range(223, 231):
            env.push(seq)
        assert env.plan.failure is None and env.short.generation == 2
        loss_event = env.writer.visual.history[-1]
        assert loss_event['kind'] == 'observation_lost' and loss_event['frame'] == 217
        opp = env.short.opportunities[-1]
        assert opp['frame'] == 222
        if src < 217:
            assert env.writer.policy_combat is False
            assert env.short.guard is None and env.short.guard_explicit is False
            assert sorted(env.writer.down) == []
            assert opp['status'] == 'declined' and ('mouse_right', True) not in env.edges
            assert loss_event['policy'] == 2
        else:
            assert env.writer.policy_combat is True
            assert env.short.guard is not None and env.short.guard.control == 'mouse_right'
            assert env.short.guard_explicit is True and sorted(env.writer.down) == ['s']
            assert opp['status'] == 'scheduled' and ('mouse_right', True) in env.edges
            assert loss_event['policy'] == 1
            if stage == 'active':
                assert loss_event['urgent'] is False and loss_event['refresh_review'] is False


def test_delayed_loss_preserves_same_gen_inflight_cancellation():
    """In-flight Gen 2 review captured on f215 under Gen 1 is still cancelled when f217 loses observation."""
    review2_started, release_review2 = Event(), Event()
    cancel_seen: list[bool] = []
    calls = 0

    def decide_live(*, cancel, **kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            return Decision(
                kind='drive', summary='gen1 combat', guard=GUARD,
                drive=Drive(view='pan', keys=['w'], travel=True, review_ms=775),
            )
        if calls == 2:
            review2_started.set()
            assert release_review2.wait(3.0)
            cancel_seen.append(cancel.is_set())
            return Decision(
                kind='drive', summary='stale pre-loss review', guard=GUARD,
                drive=Drive(view='pan', keys=['s'], travel=True, review_ms=2000),
            )
        return Decision(kind='blocked', summary='fresh post-loss review')

    with _delayed_env(decide_live, release_review2) as env:
        env.push(100)
        assert env.pub_events[1].wait(2.0), env.plan.failure
        env.push(101)
        for seq in range(200, 217):
            env.push(seq)
        assert review2_started.wait(2.0), env.plan.failure
        env.push(217, wait=False)
        assert env.seen_217.wait(2.0)
        env.allow_217.set()
        env.wait_for_sample(217)
        release_review2.set()
        env.push(218, wait=False)
        env.push(219, wait=False)
        env.main.join(2.0)
        assert not env.main.is_alive() and env.plan.failure is None
        assert cancel_seen == [True] and env.writer.reviews_discarded >= 1
        assert env.short.guard is None and env.writer.down == set()
        loss_event = env.writer.visual.history[-1]
        assert loss_event['policy'] == 1 and loss_event['urgent'] is True and loss_event['refresh_review'] is True


def test_delayed_gen1_loss_does_not_cancel_fresh_gen3_inflight_review():
    """When fresh Gen 2 (src=218) activates on f219 and Gen 3 is in-flight from f220, delayed Gen 1 f217 does not abort Gen 3."""
    review2_ready, submit2 = Event(), Event()
    review3_started, submit3 = Event(), Event()
    gen3_cancel: list[bool] = []
    call_frames: list[str] = []
    calls = 0

    def decide_live(*, cancel, **kw):
        nonlocal calls
        calls += 1
        call_frames.append(kw['images'][-1][0])
        if calls == 1:
            return Decision(
                kind='drive', summary='gen1 combat', guard=GUARD,
                drive=Drive(view='pan', keys=['w'], travel=True, review_ms=925),
            )
        if calls == 2:
            review2_ready.set()
            assert submit2.wait(3.0)
            return Decision(
                kind='drive', summary='fresh gen2 explicit guard', guard=GUARD,
                drive=Drive(view='pan', keys=['s'], travel=True, review_ms=0),
            )
        if calls == 3:
            review3_started.set()
            assert submit3.wait(3.0)
            gen3_cancel.append(cancel.is_set())
            return Decision(
                kind='drive', summary='fresh gen3 continuation', guard=GUARD,
                drive=Drive(view='pan', keys=['d'], travel=True, review_ms=2000),
            )
        return Decision(kind='blocked', summary='done')

    with _delayed_env(decide_live, submit2, submit3) as env:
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
        assert env.short.guard is not None and env.short.guard.control == 'mouse_right'
        loss_event = env.writer.visual.history[-1]
        assert loss_event['policy'] == 1 and loss_event['urgent'] is False and loss_event['refresh_review'] is False


def test_pure_obs_dependency_never_self_rearms_or_clears_observation_loss():
    """Active defer_guard non-travel chunk (src=218) carries obs_dep only; delayed f217 loss keeps is_lost & guard=None."""
    review2_ready, submit2 = Event(), Event()
    calls = 0

    def decide_live(**kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            return Decision(
                kind='drive', summary='gen1 combat', guard=GUARD,
                drive=Drive(view='pan', keys=['w'], travel=True, review_ms=925),
            )
        if calls == 2:
            review2_ready.set()
            assert submit2.wait(3.0)
            return Decision(
                kind='drive', summary='non-combat obs-dependent chunk', defer_guard=True,
                drive=Drive(
                    view='pan', keys=[], review_ms=2000,
                    chunk=ActionChunk(steps=[ChunkAction(control='s', duration_ms=1000)]),
                ),
            )
        return Decision(kind='blocked', summary='done')

    with _delayed_env(decide_live, submit2) as env:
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
        assert env.publications[1][1] == (218, False)
        assert env.publications[1][2] == (2, 218)
        env.push(219, wait=False)
        env.allow_217.set()
        env.wait_for_sample(217)
        env.push(220, level=None, override=True)
        assert env.plan.failure is None
        assert env.writer.policy_combat is False
        assert env.writer.policy_obs_dependency == (2, 218)
        assert env.short.guard is None and env.short.combat_active is False
        assert env.ep.observation_validity.is_lost is True
        loss_event = env.writer.visual.history[-1]
        assert loss_event['policy'] == 1 and loss_event['frame'] == 217
