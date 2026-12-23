"""Offline event-barrier regressions for independent gauge continuity and same-frame exit across policy switches."""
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


def _run_gauge_switch_case(
    order: str,
    kind: str,
    follow: str,
    *,
    level: float = 0.70,
    restore: bool = False,
    switch_frame: int = 210,
    first_missing: int = 208,
) -> dict:
    """Exercise real LivePlan, Attempt.resolve/commit, GaugeDetector/GaugeSession, and Episode.observe."""
    last = 4 if follow == 'stay' else 5
    release = {i: Event() for i in range(1, last + 1)}
    called = {i: Event() for i in release}
    published = {i: Event() for i in release}
    done, snapshot_taken, read_on = Event(), Event(), Event()
    calls: list[str] = []
    pubs: list[tuple] = []
    invalid: list[bool] = []
    samples: list[dict] = []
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

    def prompt(frame, *a, **kw):
        attempt.last_view_ms = round((frame.captured - writer.origin) * 1000)
        return '', {}

    attempt.prompt = prompt
    det.requested = None

    def prepare(frame, drive, catalog=None):
        det.requested = GaugeDetector(drive.on_gauge, 1.0, review_bgr=frame.pixels) if drive.on_gauge else None
        return drive

    det.prepare = prepare

    def make_image(seq: int):
        img = meter_frame(level if (seq < first_missing or (restore and seq >= 213)) else None)
        end = {'lost_before': 204, 'lost_on_switch': 208, 'lost_at_confirmation': 215, 'never': 101}.get(kind, 300)
        if 101 <= seq < end:
            img[:24, :24] = 230
        return img

    blocked = make_image(switch_frame)

    def viewport(img):
        if img is blocked:
            snapshot_taken.set()
            assert read_on.wait(4.0)
        return img

    det.viewport = det.prompt_viewport = viewport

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
                        action=dict(steps=[dict(control='a', duration_ms=100)]),
                    ),
                ),
            )
        if n == 2:
            return Decision(
                kind='drive', summary='defer', defer_guard=True,
                drive=Drive(view='pan', keys=['w'], travel=False, review_ms=225),
            )
        chunk = dict(steps=[
            dict(control='s', duration_ms=1800),
            dict(control='d', at_ms=520, duration_ms=100),
        ])
        if n == 3:
            return Decision(
                kind='drive', summary='travel',
                drive=Drive(view='pan', keys=['a'], travel=True, review_ms=25,
                            chunk=chunk if follow == 'stay' else None),
            )
        if n == 4 and last == 5:
            return Decision(
                kind='drive', summary=follow,
                guard=GUARD if follow == 'guard' else None,
                defer_guard=(follow == 'on_loss'),
                on_loss=dict(steps=[dict(control='e', duration_ms=100)]) if follow == 'on_loss' else None,
                drive=Drive(view='pan', keys=[], travel=False, review_ms=25, chunk=chunk),
            )
        invalid.append(kw['cancel'].is_set())
        return Decision(
            kind='drive', summary='followup', guard=GUARD,
            drive=Drive(view='pan', keys=['a'], travel=True, review_ms=2000),
        )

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
        observe_first = seq == switch_frame and order == 'reader'
        img = blocked if observe_first else make_image(seq)
        writer.clock = lambda: t
        reading = gauge.observe(img, t, det.generation, det.requested)
        match = DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0,
            generation=det.generation, offset=None, gauge=reading,
        )
        with eng.condition:
            sig = Signal(revision=1, seq=seq, captured=t, arrived=t, since=writer.origin,
                         streak=2, match=match, controls=())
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
        deadline = perf_counter() + 3.0
        while perf_counter() < deadline:
            with eng.condition:
                if ep.latest is not None and ep.latest.sample.frame == seq:
                    samples.append(dict(
                        seq=seq, active=writer.generation, auth=writer.policy_combat,
                        guard=short.guard is not None, experimenting=ep.clock.experimenting,
                        lost=ep.observation_validity.is_lost,
                        gauge_fired=writer.reactions.gauge_fired,
                        gauge_lost=reading.lost if reading else False,
                    ))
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
            loss=writer.visual.last_observation_loss,
            history=list(writer.visual.history),
            is_lost=ep.observation_validity.is_lost,
            cancelled=invalid[0],
            extra_d=('d', True) in edges,
            final_held=sorted(writer.down),
            samples={s['seq']: s for s in samples},
            pubs=pubs,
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


@pytest.mark.parametrize('order,kind,follow,level,restore,expect_loss', [
    ('writer', 'continuous', 'guard', 0.70, False, True),
    ('reader', 'continuous', 'guard', 0.70, False, True),
    ('reader', 'continuous', 'on_loss', 0.70, False, True),
    ('reader', 'continuous', 'guard', 0.0, False, True),
    ('reader', 'continuous', 'guard', 0.70, True, False),
    ('reader', 'never', 'guard', 0.70, False, False),
    ('reader', 'lost_before', 'guard', 0.70, False, False),
])
def test_active_gauge_preserves_absence_across_reader_first_switch_without_granting_defense(
    order: str, kind: str, follow: str, level: float, restore: bool, expect_loss: bool,
):
    """Independent active gauge preserves absence across G3 traversal switch without giving G3 combat rights."""
    res = _run_gauge_switch_case(order, kind, follow, level=level, restore=restore)
    s210 = res['samples'][210]
    assert s210['active'] == 3 and s210['auth'] is False and s210['guard'] is False and s210['experimenting'] is False
    if expect_loss:
        assert res['loss'] == 217 and res['is_lost'] is True and res['cancelled'] is True
        assert res['extra_d'] is False and res['final_held'] == []
        assert res['history'][-1]['kind'] == 'observation_lost' and res['history'][-1]['policy'] == 4
        assert res['history'][-1]['urgent'] is True and res['history'][-1]['refresh_review'] is True
    else:
        assert res['loss'] == -1 and res['is_lost'] is False and res['cancelled'] is False
        assert res['extra_d'] is True and res['final_held'] == ['a']


@pytest.mark.parametrize('order,kind,follow,switch_frame,first_missing,expect_obs_loss', [
    ('writer', 'lost_at_confirmation', 'stay', 217, 208, False),
    ('reader', 'lost_at_confirmation', 'stay', 217, 208, False),
    ('writer', 'lost_on_switch', 'stay', 210, 201, False),
    ('reader', 'lost_on_switch', 'stay', 210, 201, False),
    ('reader', 'lost_at_confirmation', 'guard', 217, 208, True),
    ('reader', 'continuous', 'stay', 210, 201, True),
])
def test_same_frame_gauge_exit_does_not_false_trigger_traversal_observation_loss(
    order: str, kind: str, follow: str, switch_frame: int, first_missing: int, expect_obs_loss: bool,
):
    """Same-frame gauge.lost=True clears gauge dependency for traversal while preserving independent defense invalidation."""
    res = _run_gauge_switch_case(order, kind, follow, switch_frame=switch_frame, first_missing=first_missing)
    if expect_obs_loss:
        assert res['loss'] == switch_frame and res['samples'][switch_frame]['lost'] is True
        assert res['history'][-1]['kind'] == 'observation_lost'
        assert res['history'][-1]['policy'] == (4 if follow == 'guard' else 3)
        assert res['history'][-1]['urgent'] is True and res['history'][-1]['refresh_review'] is True
        if follow == 'guard':
            assert res['is_lost'] is True and res['cancelled'] is True
            assert res['extra_d'] is False and res['final_held'] == []
    else:
        assert res['loss'] == -1 and res['is_lost'] is False and res['cancelled'] is False
        assert res['extra_d'] is True and res['final_held'] == ['a']
        assert res['history'][-1]['kind'] == 'gauge_lost' and res['history'][-1]['refresh_review'] is False
