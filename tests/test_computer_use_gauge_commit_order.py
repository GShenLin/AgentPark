"""Offline event-barrier regressions for commit-before-tick independent gauge retirement and contrasts."""
from __future__ import annotations

from threading import Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_session import LivePlan
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.gauge import GaugeDetector
from src.computer_use.realtime.gauge_session import GaugeSession
from src.computer_use.realtime.move_clock import GuardPlan
from src.computer_use.realtime.policy import Box, Signal, Tuning
from tests.test_computer_use_combat_intent_and_retirement import _make_attempt
from tests.test_computer_use_combat_observation import make_meter, meter_frame
from tests.test_computer_use_combat_observation_live import _live_harness

CONTROLS = ['w', 'a', 's', 'd', 'e', 'mouse_right', 'mouse_left']
GUARD = GuardPlan(control='mouse_right', hold_ms=200, earliest_ms=220, latest_ms=60, interrupt=True)


def _run_commit_order_case(
    order: str,
    kind: str,
    follow: str,
    *,
    switch_frame: int = 210,
    first_missing: int = 201,
    level: float = 0.70,
    restore: bool = False,
) -> dict:
    """Exercise writer, reader, and commit-before-tick orders on real LivePlan/Attempt/Episode/DriveScheduler."""
    last = 4 if follow == 'stay' else 5
    release = {i: Event() for i in range(1, last + 1)}
    called = {i: Event() for i in release}
    published = {i: Event() for i in release}
    done, snapshot_taken, read_on = Event(), Event(), Event()
    calls, pubs, invalid, edge_log = [], [], [], []
    samples: dict[int, dict] = {}
    commit_snap: dict[int, dict] = {}
    gauge = GaugeSession()

    def on_publish(gen: int, patch) -> None:
        if patch is not None:
            pubs.append((gen, writer.pending_source, writer.pending_obs_dependency))
            published[gen].set()
            if gen == last:
                done.set()

    writer, edges, eng, det, view, _ = _live_harness(CONTROLS, on_publish)
    eng.token = NS(trigger=lambda *_: done.set())
    attempt = _make_attempt(STANDARD, CONTROLS, GUARD)
    ep = attempt.episode = Episode((320, 160), make_meter(), (), frozenset(), CONTROLS)
    short = writer.short = ep.short
    short.standby_guard = GUARD
    attempt.prompt = lambda frame, *a, **kw: (setattr(attempt, 'last_view_ms', round((frame.captured - writer.origin) * 1000)), ('', {}))[1]
    det.requested = None
    det.prepare = lambda frame, drive, catalog=None: (
        setattr(det, 'requested', GaugeDetector(drive.on_gauge, 1.0, review_bgr=frame.pixels) if drive.on_gauge else None),
        drive,
    )[1]

    def make_image(seq: int):
        img = meter_frame(level if (seq < first_missing or (restore and seq >= 213)) else None)
        end = {'lost_on_switch': 208, 'lost_at_confirmation': 215, 'never': 101}.get(kind, 300)
        if 101 <= seq < end:
            img[:24, :24] = 230
        return img

    blocked = make_image(switch_frame)
    det.viewport = det.prompt_viewport = lambda img: (snapshot_taken.set(), read_on.wait(4.0), img)[2] if img is blocked else img

    def decide_live(**kw):
        calls.append(kw['images'][-1][0])
        n = len(calls)
        if n > last:
            return Decision(kind='blocked', summary='done')
        called[n].set()
        assert release[n].wait(4.0), (calls, n)
        if n == 1:
            return Decision(
                kind='drive', summary='initial', guard=GUARD,
                drive=Drive(
                    view='pan', keys=['a'], travel=True, review_ms=375,
                    on_gauge=dict(
                        region=Box(x=0, y=0, width=24, height=24),
                        release_on_loss_ms=75,
                        depletion_step=0.05 if kind == 'measuring' else None,
                        action=dict(steps=[dict(control='a', duration_ms=100)]),
                    ),
                ),
            )
        if n == 2:
            return Decision(kind='drive', summary='defer', defer_guard=True,
                            drive=Drive(view='pan', keys=['w'], travel=False, review_ms=225))
        chunk = dict(steps=[dict(control='s', duration_ms=1800), dict(control='d', at_ms=520, duration_ms=100)])
        if n == 3:
            return Decision(kind='drive', summary='third',
                            drive=Drive(view='pan', keys=['a'], travel=True, review_ms=25, chunk=chunk if follow == 'stay' else None))
        if n == 4 and last == 5:
            return Decision(
                kind='drive', summary=follow,
                guard=GUARD if follow == 'guard' else None,
                defer_guard=(follow == 'on_loss'),
                on_loss=dict(steps=[dict(control='e', duration_ms=100)]) if follow == 'on_loss' else None,
                drive=Drive(view='pan', keys=[], travel=False, review_ms=25, chunk=chunk),
            )
        invalid.append(kw['cancel'].is_set())
        return Decision(kind='drive', summary='followup', guard=GUARD,
                        drive=Drive(view='pan', keys=['a'], travel=True, review_ms=2000))

    live = LivePlan(view, NS(decide_live=decide_live), 'offline', [], budget=9, trace=[], hud=None)
    live.attempt = attempt
    main = Thread(target=live._worker, args=(eng, det), daemon=True)
    reader = Thread(target=ep.observe, args=(eng, det), daemon=True)
    start = perf_counter() + 0.05

    def allow(n: int) -> None:
        assert called[n].wait(3.0), (n, calls, live.failure)
        release[n].set()
        assert published[n].wait(3.0), (n, calls, live.failure)

    def push(seq: int) -> None:
        t = start + ((seq - 100) if seq < 200 else (seq - 194)) * 0.050
        observe_first = seq == switch_frame and order in ('reader', 'commit')
        img = blocked if observe_first else make_image(seq)
        before = len(edges)
        writer.clock = lambda: t
        reading = gauge.observe(img, t, det.generation, det.requested)
        match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=det.generation, offset=None, gauge=reading)
        with eng.condition:
            sig = Signal(revision=1, seq=seq, captured=t, arrived=t, since=writer.origin, streak=2, match=match, controls=())
            eng.latest_frame = Frame(seq=seq, captured=t, arrived=t, pixels=img)
            eng.signal = sig
            if not observe_first:
                writer.tick(sig, 1, Tuning(), lambda: False)
            eng.condition.notify_all()
        if observe_first:
            assert snapshot_taken.wait(3.0)
            if order == 'reader':
                with eng.condition:
                    writer.tick(sig, 1, Tuning(), lambda: False)
                    eng.condition.notify_all()
            read_on.set()
        deadline = perf_counter() + 3.0
        while perf_counter() < deadline:
            with eng.condition:
                if ep.latest is not None and ep.latest.sample.frame == seq:
                    if observe_first and order == 'commit':
                        commit_snap[seq] = dict(active=writer.generation, pending=writer.pending[0] if writer.pending else None)
                        writer.tick(sig, 1, Tuning(), lambda: False)
                        eng.condition.notify_all()
                    samples[seq] = dict(active=writer.generation, held=sorted(writer.down),
                                        lost=ep.observation_validity.is_lost, guard=short.guard is not None)
                    edge_log.extend((seq, k, d) for k, d in edges[before:])
                    return
            Event().wait(0.001)
        raise AssertionError((seq, calls, live.failure))

    reader.start()
    main.start()
    try:
        for seq in [*range(100, 106), *range(200, 225)]:
            push(seq)
            if seq == 100:
                allow(1)
            if seq == 203:
                allow(2)
            if seq == 209:
                allow(3)
            if seq == 211 and last == 5:
                allow(4)
            if seq == (213 if last == 5 else 211):
                assert called[last].wait(3.0), (calls, live.failure)
        release[last].set()
        assert done.wait(3.0), (calls, live.failure)
        push(225)
        assert live.failure is None and invalid
        return dict(
            obs=[e for e in writer.visual.history if e['kind'] == 'observation_lost'],
            cancelled=invalid[0], extra_d=('d', True) in edges, edges=edge_log,
            samples=samples, commit_snap=commit_snap, pubs=pubs,
            final_held=sorted(writer.down), final_guard=short.guard is not None,
        )
    finally:
        for ev in release.values():
            ev.set()
        read_on.set()
        eng.cancel.set()
        with eng.condition:
            eng.condition.notify_all()
        reader.join(2.0)
        main.join(2.0)
        assert not reader.is_alive() and not main.is_alive()


@pytest.mark.parametrize('order,kind,follow,level,restore', [
    ('commit', 'continuous', 'stay', 0.70, False),
    ('commit', 'continuous', 'stay', 0.0, False),
    ('writer', 'continuous', 'stay', 0.70, False),
    ('commit', 'measuring', 'stay', 0.70, False),
    ('commit', 'lost_on_switch', 'stay', 0.70, False),
    ('commit', 'never', 'stay', 0.70, False),
    ('commit', 'continuous', 'guard', 0.70, False),
    ('commit', 'continuous', 'guard', 0.70, True),
])
def test_commit_before_tick_retires_pending_gauge_actions_preserving_travel_and_contrasts(
    order: str, kind: str, follow: str, level: float, restore: bool,
):
    """Observation loss committed before writer.tick retires pending G3 gauge actions without dropping independent travel."""
    first_missing = 201 if follow == 'stay' else 208
    res = _run_commit_order_case(order, kind, follow, switch_frame=210, first_missing=first_missing, level=level, restore=restore)
    if order == 'commit':
        assert res['commit_snap'][210] == {'active': 2, 'pending': 3}
    due = first_missing + 9
    expect_loss = not restore and kind in ('continuous', 'measuring')
    if expect_loss:
        assert len(res['obs']) == 1 and res['obs'][0]['frame'] == due
        assert res['obs'][0]['policy'] == (3 if follow == 'stay' else 4)
        assert res['obs'][0]['urgent'] is True and res['obs'][0]['refresh_review'] is True
        assert res['extra_d'] is False and 's' not in res['samples'][due + 1]['held']
        if kind == 'measuring':
            assert not any(res['samples'][k]['held'] for k in range(due + 1, 225))
        elif follow == 'stay':
            assert all('a' in res['samples'][k]['held'] for k in range(due + 1, 225))
            if order == 'commit':
                assert not any(k == 's' and d and seq >= due for seq, k, d in res['edges'])
        if due == 210:
            assert res['pubs'][-1][1][0] == 211 and res['final_guard'] is True
    else:
        assert res['obs'] == [] and res['extra_d'] is True and res['final_held'] == ['a']
