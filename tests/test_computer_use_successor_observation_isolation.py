"""End-to-end LivePlan + Episode.observe regressions for independent traversal successors exiting obs-dependent actions."""
from __future__ import annotations

from threading import Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.combat_observation import CombatObservationTracker
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.move_clock import GuardPlan
from src.computer_use.realtime.policy import Signal, Tuning
from tests.test_computer_use_combat_intent_and_retirement import _make_attempt
from tests.test_computer_use_combat_observation import make_meter, meter_frame
from tests.test_computer_use_combat_observation_live import _live_harness


def _run_successor_chain(source: int, origin: str, *, later: str = 'travel',
                         level: float = 0.70, glitch: int | None = None) -> dict:
    """Drive real LivePlan._review -> Attempt.commit -> Episode.observe -> DriveScheduler without hand-setting flags."""
    pub_events = {i: Event() for i in range(1, 5)}
    gate, ready, finished = Event(), Event(), Event()
    publications: list[tuple] = []
    trace: list[str] = []
    calls: list[str] = []
    invalid_seen: list[bool] = []
    held_at_218: list[list[str]] = []

    def on_publish(gen: int, patch) -> None:
        if patch is not None:
            publications.append((gen, writer.pending_source, writer.pending_obs_dependency))
            pub_events[gen].set()
            if gen == 4:
                finished.set()

    controls = ['w', 'a', 's', 'd', 'e', 'mouse_right']
    writer, edges, eng, det, view, _ = _live_harness(controls, on_publish)
    eng.token = NS(trigger=lambda *_: finished.set())
    det.viewport = det.prompt_viewport = lambda img: img
    guard = GuardPlan(control='mouse_right', hold_ms=200, earliest_ms=220, latest_ms=60, interrupt=True)
    attempt = _make_attempt(STANDARD, controls, guard)
    ep = attempt.episode = Episode((320, 160), make_meter(), (), frozenset(), controls)
    short = writer.short = ep.short
    short.standby_guard = guard
    short.record = lambda *a, **kw: None

    def prompt(frame, *a, **kw):
        attempt.last_view_ms = round((frame.captured - writer.origin) * 1000)
        return '', {}

    attempt.prompt = prompt
    attempt.resolve = lambda d, drv, *a, **kw: (drv, None)

    def decide_live(**kw):
        calls.append(kw['images'][-1][0])
        n = len(calls)
        if n == 1:
            return Decision(
                kind='drive', summary='initial', guard=guard if origin == 'combat' else None,
                drive=Drive(view='pan', keys=['a'], travel=True, review_ms=175),
            )
        if n == 2:
            return Decision(
                kind='drive', summary='defer', defer_guard=True,
                drive=Drive(
                    view='pan', keys=[], review_ms=(source - 204) * 50 - 25,
                    chunk=dict(steps=[
                        dict(control='s', duration_ms=1800),
                        dict(control='d', at_ms=750, duration_ms=100),
                    ]),
                ),
            )
        if n == 3:
            if later == 'retain':
                ready.set()
                assert gate.wait(6.0)
                invalid_seen.append(kw['cancel'].is_set())
                return Decision(
                    kind='drive', summary='maintain route',
                    drive=Drive(view='pan', keys=['a'], travel=True, review_ms=2000),
                )
            return Decision(
                kind='drive', summary='independent',
                drive=Drive(view='pan', keys=['w'], travel=True, review_ms=25),
            )
        if n == 4 and later == 'travel':
            ready.set()
            assert gate.wait(6.0)
            invalid_seen.append(kw['cancel'].is_set())
            return Decision(
                kind='drive', summary='new route',
                drive=Drive(view='pan', keys=['a'], travel=True, review_ms=2000),
            )
        return Decision(kind='blocked', summary='probe stop')

    live = LivePlan(view, NS(decide_live=decide_live), 'offline', [], budget=7, trace=trace, hud=None)
    live.attempt = attempt
    main = Thread(target=live._worker, args=(eng, det), daemon=True)
    reader = Thread(target=ep.observe, args=(eng, det), daemon=True)
    start = perf_counter() + 0.04

    def push(seq: int) -> None:
        ms = (seq - 100) * 50 if seq < 200 else 100 + (seq - 200) * 50
        t = start + ms / 1000
        img = meter_frame(level if seq < 208 else None, obscured=(seq == glitch))
        with eng.condition:
            writer.clock = lambda: t
            match = DriveMatch(
                score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0,
                generation=det.generation, offset=None,
            )
            sig = Signal(
                revision=1, seq=seq, captured=t, arrived=t,
                since=writer.origin, streak=2, match=match, controls=(),
            )
            eng.latest_frame = Frame(seq=seq, captured=t, arrived=t, pixels=img)
            eng.signal = sig
            writer.tick(sig, 1, Tuning(), lambda: False)
            eng.condition.notify_all()
        deadline = perf_counter() + 3.0
        while perf_counter() < deadline:
            with eng.condition:
                if ep.latest is not None and ep.latest.sample.frame == seq:
                    if seq == 218:
                        held_at_218.append(sorted(writer.down))
                    return
            Event().wait(0.001)
        raise AssertionError((seq, live.failure, trace))

    main.start()
    reader.start()
    try:
        push(100)
        assert pub_events[1].wait(2.0), (live.failure, trace)
        push(101)
        for seq in range(200, 223):
            push(seq)
            if seq == 203:
                assert pub_events[2].wait(2.0), (publications, live.failure, trace)
            if seq == source and later == 'travel':
                assert pub_events[3].wait(2.0), (publications, live.failure, trace)
            if seq == source + (2 if later == 'travel' else 0):
                assert ready.wait(2.0), (calls, live.failure, trace)
        assert publications[1][1] == (203, False)
        assert publications[1][2] == ((2, 203) if origin == 'combat' else None)
        if later == 'travel':
            assert publications[2] == (3, (source, False), None)
        gate.set()
        if later == 'retain':
            deadline = perf_counter() + 2.0
            while not pub_events[3].is_set() and not finished.is_set() and perf_counter() < deadline:
                finished.wait(0.005)
        else:
            assert finished.wait(2.0), (live.failure, trace)
        for seq in (223, 224, 225):
            push(seq)
        assert live.failure is None and invalid_seen
        return dict(
            loss=writer.visual.last_observation_loss,
            history=list(writer.visual.history),
            is_lost=ep.observation_validity.is_lost,
            cancelled=invalid_seen[0],
            final=sorted(writer.down),
            held_at_218=held_at_218[-1] if held_at_218 else None,
            edges=list(edges),
            guard=short.guard,
            combat=short.combat_active,
            experimenting=ep.clock.experimenting,
        )
    finally:
        gate.set()
        eng.cancel.set()
        with eng.condition:
            eng.condition.notify_all()
        reader.join(2.0)
        main.join(2.0)
        assert not reader.is_alive() and not main.is_alive()


@pytest.mark.parametrize('source,origin', [(206, 'combat'), (207, 'combat'), (209, 'combat'), (209, 'traversal')])
def test_independent_traversal_successor_is_never_polluted_or_cancelled_by_exited_obs_dep(source: int, origin: str):
    """Once G3 pure traversal replaces G2 (s released, dep=None), sustained absence neither latches loss nor cancels G4."""
    res = _run_successor_chain(source, origin, later='travel')
    assert res['loss'] == -1
    assert res['history'] == []
    assert res['is_lost'] is False
    assert res['cancelled'] is False
    assert res['final'] == ['a']
    assert ('d', True) not in res['edges']
    assert res['guard'] is None and res['combat'] is False and res['experimenting'] is False


@pytest.mark.parametrize('level', [0.70, 0.0])
def test_retained_obs_dep_still_invalidates_at_f217_for_positive_and_zero_readings(level: float):
    """When G2 stays active through f217 (including 0.0 visible anchor), loss confirms, releases s, blocks d, and cancels G3."""
    res = _run_successor_chain(209, 'combat', later='retain', level=level)
    assert res['loss'] == 217
    assert res['is_lost'] is True
    assert res['cancelled'] is True
    assert res['held_at_218'] == []
    assert res['final'] == []
    assert ('d', True) not in res['edges']
    assert len(res['history']) == 1 and res['history'][0]['policy'] == 2 and res['history'][0]['frame'] == 217
    assert res['history'][0]['urgent'] is True and res['history'][0]['refresh_review'] is True
    assert res['guard'] is None and res['combat'] is False


def test_obscured_glitch_resets_absence_and_subsequent_traversal_exit_stays_clean():
    """VFX occlusion at f214 resets absence; when G3 traversal replaces G2 at f223, f224 does not emit stale loss on G3."""
    res = _run_successor_chain(209, 'combat', later='retain', level=0.70, glitch=214)
    assert res['loss'] == -1
    assert res['history'] == []
    assert res['is_lost'] is False
    assert res['cancelled'] is False
    assert res['final'] == ['a']


def test_tracker_exits_cleanly_on_traversal_and_preserves_already_confirmed_loss_latch():
    """Exiting combat during absence clears pending absence, while an already-confirmed is_lost latch stays latched."""
    tracker = CombatObservationTracker()
    for i in range(6):
        assert tracker.observe(1 + i, 1000 + i * 50, 1, 0.7, combat_context=True) is None
    # Two absent frames still in combat, then exit to pure traversal (combat_context=False) before 450ms.
    assert tracker.observe(7, 1300, 1, None, combat_context=True) is None
    assert tracker.observe(8, 1350, 1, None, combat_context=True) is None
    for i in range(12):
        assert tracker.observe(9 + i, 1400 + i * 50, 1, None, combat_context=False) is None
    assert tracker.is_lost is False

    # Already-confirmed observation_lost MUST remain latched even if combat_context subsequently turns False.
    latched = CombatObservationTracker()
    for i in range(6):
        assert latched.observe(1 + i, 2000 + i * 50, 1, 0.0, combat_context=True) is None
    fired = [latched.observe(10 + i, 2300 + i * 50, 1, None, combat_context=True) for i in range(12)]
    assert sum(ev is not None for ev in fired) == 1 and latched.is_lost is True
    assert latched.observe(30, 2900, 1, None, combat_context=False) is None
    assert latched.is_lost is True
