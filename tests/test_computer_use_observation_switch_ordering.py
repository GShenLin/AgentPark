"""Deterministic event-barrier regressions for policy-switch snapshot ordering and last-visible combat defense."""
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

CONTROLS = ['w', 'a', 's', 'd', 'e', 'mouse_right', 'mouse_left']
GUARD = GuardPlan(control='mouse_right', hold_ms=200, earliest_ms=220, latest_ms=60, interrupt=True)


def _run_switch_case(
    middle: str,
    following: str,
    source: int,
    order: str,
    *,
    origin: str = 'combat',
    level: float = 0.70,
    restore: bool = False,
) -> dict:
    """Run real LivePlan + Attempt + Episode.observe + DriveScheduler with deterministic order barriers."""
    release_decision = {i: Event() for i in (1, 2, 3, 4)}
    called = {i: Event() for i in release_decision}
    published = {i: Event() for i in release_decision}
    done, snapshot_taken, read_on = Event(), Event(), Event()
    calls: list[str] = []
    pubs: list[tuple] = []
    invalid: list[bool] = []
    edge_log: list[tuple[int, str, bool]] = []
    held_at_218: list[list[str]] = []

    def on_publish(gen: int, patch) -> None:
        if patch is not None:
            pubs.append((gen, writer.pending_source, writer.pending_obs_dependency))
            published[gen].set()
            if gen == 4:
                done.set()

    writer, edges, eng, det, view, _ = _live_harness(CONTROLS, on_publish)
    eng.token = NS(trigger=lambda *_: done.set())
    attempt = _make_attempt(STANDARD, CONTROLS, GUARD)
    ep = attempt.episode = Episode((320, 160), make_meter(), (), frozenset(), CONTROLS)
    short = writer.short = ep.short
    short.standby_guard = GUARD
    short.record = lambda *a, **kw: None

    def prompt(frame, *a, **kw):
        attempt.last_view_ms = round((frame.captured - writer.origin) * 1000)
        return '', {}

    attempt.prompt = prompt
    attempt.resolve = lambda d, drv, *a, **kw: (drv, None)

    def make_image(seq: int):
        return meter_frame(level if (seq < 208 or (restore and seq >= 213)) else None)

    blocked = make_image(source if order == 'publish' else source + 1)

    def viewport(img):
        if img is blocked:
            snapshot_taken.set()
            assert read_on.wait(4.0)
        return img

    det.viewport = det.prompt_viewport = viewport

    def decide_live(**kw):
        calls.append(kw['images'][-1][0])
        n = len(calls)
        if n > 4:
            return Decision(kind='blocked', summary='done')
        called[n].set()
        assert release_decision[n].wait(4.0), (calls, n)
        if n == 1:
            return Decision(
                kind='drive', summary='initial', guard=GUARD if origin == 'combat' else None,
                drive=Drive(view='pan', keys=['a'], travel=True, review_ms=175),
            )
        if n == 2:
            return Decision(
                kind='drive', summary=middle, defer_guard=(middle == 'dep'),
                drive=Drive(
                    view='pan', keys=['w'], travel=(middle == 'travel'),
                    review_ms=(source - 204) * 50 - 25,
                ),
            )
        if n == 3:
            return Decision(
                kind='drive', summary=following,
                guard=GUARD if following == 'guard' else None,
                on_loss=dict(steps=[dict(control='e', duration_ms=100)]) if following == 'on_loss' else None,
                defer_guard=following in ('button', 'on_loss'),
                drive=Drive(
                    view='pan', keys=['w'] if following == 'travel' else [], travel=(following == 'travel'),
                    review_ms=25, button='mouse_left' if following == 'button' else None,
                    chunk=dict(steps=[
                        dict(control='s', duration_ms=1800),
                        dict(control='d', at_ms=600, duration_ms=100),
                    ]),
                ),
            )
        invalid.append(kw['cancel'].is_set())
        return Decision(
            kind='drive', summary='later', guard=GUARD,
            drive=Drive(view='pan', keys=['a'], travel=True, review_ms=2000),
        )

    live = LivePlan(view, NS(decide_live=decide_live), 'offline', [], budget=7, trace=[], hud=None)
    live.attempt = attempt
    main = Thread(target=live._worker, args=(eng, det), daemon=True)
    reader = Thread(target=ep.observe, args=(eng, det), daemon=True)
    start = perf_counter() + 0.04

    def allow(n: int) -> None:
        assert called[n].wait(3.0), (n, calls, live.failure)
        release_decision[n].set()
        assert published[n].wait(3.0), (n, calls, live.failure)

    def push(seq: int) -> None:
        ms = (seq - 100) * 50 if seq < 200 else 100 + (seq - 200) * 50
        t = start + ms / 1000
        observe_first = seq == source + 1 and order == 'reader'
        publish_first = seq == source and order == 'publish'
        img = blocked if (observe_first or publish_first) else make_image(seq)
        before = len(edges)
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
            if not observe_first:
                writer.tick(sig, 1, Tuning(), lambda: False)
            eng.condition.notify_all()
        if observe_first:
            assert snapshot_taken.wait(3.0)
            with eng.condition:
                writer.tick(sig, 1, Tuning(), lambda: False)
                eng.condition.notify_all()
            read_on.set()
        if publish_first:
            assert snapshot_taken.wait(3.0)
            allow(3)
            read_on.set()
        deadline = perf_counter() + 3.0
        while perf_counter() < deadline:
            with eng.condition:
                if ep.latest is not None and ep.latest.sample.frame == seq:
                    edge_log.extend((seq, key, down) for key, down in edges[before:])
                    if seq == 218:
                        held_at_218.append(sorted(writer.down))
                    return
            Event().wait(0.001)
        raise AssertionError((seq, calls, live.failure))

    reader.start()
    main.start()
    try:
        push(100)
        allow(1)
        push(101)
        for seq in range(200, 225):
            push(seq)
            if seq == 203:
                allow(2)
            if seq == source and order != 'publish':
                allow(3)
            if seq == source + 2:
                assert called[4].wait(3.0), (calls, live.failure)
        release_decision[4].set()
        assert done.wait(3.0), (calls, live.failure)
        push(225)
        assert live.failure is None and invalid
        return dict(
            loss=writer.visual.last_observation_loss,
            history=list(writer.visual.history),
            is_lost=ep.observation_validity.is_lost,
            cancelled=invalid[0],
            pubs=pubs,
            edges=edge_log,
            held_at_218=held_at_218[-1] if held_at_218 else None,
            final_held=sorted(writer.down),
            final_guard=short.guard is not None,
        )
    finally:
        for ev in release_decision.values():
            ev.set()
        read_on.set()
        eng.cancel.set()
        with eng.condition:
            eng.condition.notify_all()
        reader.join(2.0)
        main.join(2.0)
        assert not reader.is_alive() and not main.is_alive()


@pytest.mark.parametrize('following,source,order,level,restore', [
    ('on_loss', 207, 'writer', 0.70, False),
    ('on_loss', 207, 'reader', 0.70, False),
    ('on_loss', 209, 'writer', 0.70, False),
    ('on_loss', 209, 'reader', 0.70, False),
    ('button', 209, 'writer', 0.70, False),
    ('button', 209, 'reader', 0.70, False),
    ('on_loss', 209, 'reader', 0.0, False),
    ('on_loss', 209, 'reader', 0.70, True),
    ('travel', 209, 'reader', 0.70, False),
])
def test_reader_before_writer_policy_switch_preserves_observation_dependency_and_traversal_exit(
    following: str, source: int, order: str, level: float, restore: bool,
):
    """Perception taking lock before writer.tick promotes pending G3 preserves G3 dependency without polluting travel."""
    res = _run_switch_case('dep', following, source, order, level=level, restore=restore)
    if following != 'travel' and not restore:
        assert res['loss'] == 217 and res['is_lost'] is True and res['cancelled'] is True
        assert len(res['history']) == 1 and res['history'][0]['policy'] == 3
        assert res['history'][0]['urgent'] is True and res['history'][0]['refresh_review'] is True
        assert res['held_at_218'] == [] and res['final_held'] == [] and res['final_guard'] is False
        assert len(res['pubs']) == 3
        assert not any(seq >= 218 and down for seq, _, down in res['edges'])
    else:
        assert res['loss'] == -1 and res['history'] == [] and res['is_lost'] is False
        assert res['cancelled'] is False and len(res['pubs']) == 4 and res['final_held'] == ['a']
        assert any(key == 'd' and down for _, key, down in res['edges'])


@pytest.mark.parametrize('following,order,origin,level,restore', [
    ('guard', 'writer', 'combat', 0.70, False),
    ('guard', 'publish', 'combat', 0.70, False),
    ('guard', 'writer', 'combat', 0.0, False),
    ('guard', 'publish', 'combat', 0.0, False),
    ('guard', 'writer', 'traversal', 0.70, False),
    ('travel', 'writer', 'combat', 0.70, False),
    ('guard', 'writer', 'combat', 0.70, True),
])
def test_last_visible_frame_explicit_guard_invalidates_regardless_of_publish_vs_sample_order(
    following: str, order: str, origin: str, level: float, restore: bool,
):
    """G3 explicit guard from f207 after brief traversal invalidates identically before/after f207 sampling."""
    res = _run_switch_case('travel', following, 207, order, origin=origin, level=level, restore=restore)
    should_retire = origin == 'combat' and following != 'travel' and not restore
    if should_retire:
        assert res['loss'] == 217 and res['is_lost'] is True and res['cancelled'] is True
        assert len(res['history']) == 1 and res['history'][0]['policy'] == 3
        assert res['held_at_218'] == [] and res['final_held'] == [] and res['final_guard'] is False
        assert len(res['pubs']) == 3
        assert not any(seq >= 218 and down for seq, _, down in res['edges'])
    else:
        assert res['loss'] == -1 and res['history'] == [] and res['is_lost'] is False
        assert res['cancelled'] is False and len(res['pubs']) == 4 and res['final_held'] == ['a']


def test_tracker_has_combat_observation_preserved_and_sample_ignores_offlock_short_mutation():
    """has_combat_observation still requires combat at last visible frame; Episode.sample respects explicit combat_context=False."""
    tracker = CombatObservationTracker()
    for i in range(5):
        assert tracker.observe(1 + i, 1000 + i * 50, 1, 0.7, combat_context=True) is None
    assert tracker.has_combat_observation(1) is True
    assert tracker.observe(6, 1250, 1, 0.7, combat_context=False) is None
    assert tracker.has_combat_observation(1) is False
    # Subsequent combat-active absence still confirms loss because combat anchor was established in the same visible run.
    fired = [tracker.observe(7 + i, 1300 + i * 50, 1, None, combat_context=True) for i in range(12)]
    assert sum(ev is not None for ev in fired) == 1 and tracker.is_lost is True

    # Episode.sample with explicit combat_context=False must not peek at mutable short.guard mutated off-lock.
    ep = Episode((320, 160), make_meter(), (), frozenset(), CONTROLS)
    ep.short.publish(1, None, guard=GUARD, captured_ms=0)
    vis = meter_frame(0.7)
    for i in range(5):
        ep.sample(1 + i, 1000 + i * 50, vis, 1, record_trace=False, combat_context=False)
    assert ep.observation_validity.has_combat_observation(1) is False
    absent = meter_frame(None)
    for i in range(12):
        ep.sample(10 + i, 1300 + i * 50, absent, 1, record_trace=False, combat_context=True)
    assert ep.observation_validity.is_lost is False
